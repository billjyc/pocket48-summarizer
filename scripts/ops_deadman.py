#!/usr/bin/env python3
"""Independent dead-man check for the ops monitor timer.

Runs from a separate timer so a stopped/failed main monitor timer is still
detected on the same host. If the whole host is offline, only an external
watchdog (configured via OPS_EXTERNAL_WATCHDOG_PING_URL) can detect it; when no
external URL is configured the summary explicitly reports
``external_watchdog=not_configured_pending_authorization``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from pocket48_summarizer import alert_notify, alert_outbox, logsafe  # noqa: E402

log = logging.getLogger("pocket48_summarizer.ops_deadman")


def _load_state(path: Path, default: dict) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            merged = dict(default)
            merged.update(data)
            return merged
    except (OSError, ValueError):
        pass
    return dict(default)


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def _send_webhook(
    url: str, header: str, token: str, payload: dict, timeout: float
) -> tuple[bool, str]:
    return alert_notify.send_feishu_alert(
        url,
        payload,
        timeout,
        header=header,
        token=token,
        user_agent="pocket48-ops-deadman/1",
    )


def _main_locked(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--print-summary", action="store_true")
    parser.add_argument(
        "--requeue-dead-letters",
        action="store_true",
        help=(
            "safely requeue recoverable dead-letter deadman events before "
            "dispatching; ordering/idempotency rules still apply"
        ),
    )
    args = parser.parse_args(argv)
    logsafe.install()
    now_ms = time.time_ns() // 1_000_000
    env = os.environ
    state_dir = Path(env.get("OPS_STATE_DIR", "/var/lib/pocket48-mobile/ops-monitor"))
    monitor_state_file = Path(
        env.get("OPS_MONITOR_STATE_FILE", str(state_dir / "state.json"))
    )
    stale_seconds = int(env.get("OPS_MONITOR_STALE_SECONDS", "300"))
    webhook_url = env.get("OPS_ALERT_WEBHOOK_URL", "")
    webhook_header = env.get("OPS_ALERT_WEBHOOK_HEADER", "Authorization")
    webhook_token = env.get("OPS_ALERT_WEBHOOK_TOKEN", "")
    alert_owner = env.get("OPS_ALERT_OWNER", "unassigned (待所有者确认)")
    timeout = float(env.get("OPS_ALERT_TIMEOUT_SECONDS", "5"))
    max_attempts = int(env.get("OPS_DEADMAN_MAX_ATTEMPTS", "3"))
    retry_base = int(env.get("OPS_DEADMAN_RETRY_BASE_SECONDS", "60"))
    retry_max = int(env.get("OPS_DEADMAN_RETRY_MAX_SECONDS", "900"))
    dead_letter_retry = int(
        env.get(
            "OPS_DEADMAN_DEAD_LETTER_RETRY_SECONDS",
            env.get("OPS_ALERT_DEAD_LETTER_RETRY_SECONDS", "3600"),
        )
    )
    deadman_state_file = Path(
        env.get("OPS_DEADMAN_STATE_FILE", str(state_dir / "deadman-state.json"))
    )
    state = _load_state(
        deadman_state_file,
        {
            "last_notified_ms": None,
            "status": "unknown",
            "pending": [],
            "dead_letters": [],
            "outbox_sequences": {},
            "outbox_version": alert_outbox.OUTBOX_VERSION,
        },
    )
    alert_outbox.normalize_outbox(
        state, "pending", "dead_letters", now_ms
    )
    monitor_state = _load_state(monitor_state_file, {})
    last_success = monitor_state.get("last_success_ms") or monitor_state.get(
        "last_run_ms"
    )
    if not isinstance(last_success, int) or last_success <= 0:
        stale = True
        age_seconds = -1
        reason = "monitor_state_missing"
    else:
        age_seconds = max(0, (now_ms - last_success) // 1000)
        stale = age_seconds > stale_seconds
        reason = "monitor_state_stale" if stale else "ok"
    summary = {
        "stale": stale,
        "reason": reason,
        "monitor_age_seconds": age_seconds,
        "delivered": 0,
        "delivery_failures": 0,
        "not_configured": 0,
        "pending": 0,
        "dead_letters": 0,
        "requeued_dead_letters": 0,
        "outbox_states": {},
        "external_watchdog": "not_configured_pending_authorization",
    }

    def enqueue(event: str, key: str, message: str) -> None:
        if alert_outbox.has_unresolved_event(
            state["pending"], state["dead_letters"], key, event
        ):
            return
        payload = {
            "version": 1,
            "event": event,
            "key": key,
            "severity": "P1",
            "title": (
                "主监控 timer 停止或状态过期"
                if event == "firing"
                else "主监控状态恢复"
            ),
            "message": logsafe.scrub(message),
            "timestamp_ms": now_ms,
            "owner": logsafe.scrub(alert_owner),
            "source": "pocket48-ops-deadman",
        }
        state["pending"].append(
            alert_outbox.create_event(
                state,
                key=key,
                event=event,
                payload=payload,
                now_ms=now_ms,
                extra={"message": logsafe.scrub(message)},
            )
        )

    if stale:
        if state.get("status") != "stale":
            state["status"] = "stale"
            enqueue(
                "firing",
                "monitor_stopped",
                "main ops monitor timer stopped or state stale: "
                f"reason={reason} age_seconds={age_seconds} "
                f"threshold_seconds={stale_seconds}",
            )
        elif state.get("last_notified_ms") is not None and now_ms - int(
            state["last_notified_ms"]
        ) >= 3_600_000:
            enqueue(
                "firing",
                "monitor_stopped",
                "main ops monitor still stale: "
                f"reason={reason} age_seconds={age_seconds}",
            )
    else:
        if state.get("status") == "stale":
            enqueue(
                "recovery",
                "monitor_stopped",
                "main ops monitor state recovered: "
                f"age_seconds={age_seconds}",
            )
        state["status"] = "ok"

    def on_not_configured(item: dict) -> None:
        summary["not_configured"] += 1
        log.warning(
            "ALERT not_configured key=%s event=%s "
            "reason=OPS_ALERT_WEBHOOK_URL_missing",
            item.get("key"),
            item.get("event"),
        )

    def on_failure(
        item: dict, error: str, attempts: int, dead_lettered: bool
    ) -> None:
        summary["delivery_failures"] += 1
        log.warning(
            "ALERT delivery failed key=%s event=%s attempt=%s error=%s",
            item.get("key"),
            item.get("event"),
            attempts,
            error,
        )
        if dead_lettered:
            summary["dead_letters"] += 1

    def on_delivered(item: dict, delivered_ms: int) -> None:
        summary["delivered"] += 1
        if item.get("event") == "firing":
            state["last_notified_ms"] = delivered_ms
        elif item.get("event") == "recovery":
            state["last_recovery_ms"] = delivered_ms

    try:
        result = alert_outbox.dispatch_outbox(
            state["pending"],
            state["dead_letters"],
            now_ms=now_ms,
            sender=lambda payload: _send_webhook(
                webhook_url,
                webhook_header,
                webhook_token,
                payload,
                timeout,
            ),
            persist=lambda: _save_state(deadman_state_file, state),
            max_attempts=max_attempts,
            retry_base_seconds=retry_base,
            retry_max_seconds=retry_max,
            dead_letter_retry_seconds=dead_letter_retry,
            webhook_configured=bool(webhook_url),
            dry_run=False,
            requeue_dead_letters=args.requeue_dead_letters,
            on_delivered=on_delivered,
            on_failure=on_failure,
            on_not_configured=on_not_configured,
        )
    except OSError:
        log.error("deadman alert state persistence failed; delivery skipped")
        summary["state_error"] = "persistence_failed"
        if args.print_summary:
            print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        else:
            print("deadman state_error=persistence_failed")
        return 1
    summary["pending"] = len(state["pending"])
    summary["requeued_dead_letters"] = result[
        "requeued_dead_letters"
    ]
    summary["outbox_states"] = result["outbox_states"]
    state["last_run_ms"] = now_ms
    state["last_external_watchdog"] = summary["external_watchdog"]

    ping_url = env.get("OPS_EXTERNAL_WATCHDOG_PING_URL", "")
    if ping_url:
        summary["external_watchdog"] = "configured"
        try:
            headers = {}
            token = env.get("OPS_EXTERNAL_WATCHDOG_TOKEN", "")
            if token:
                headers["Authorization"] = (
                    token if token.lower().startswith("bearer ") else f"Bearer {token}"
                )
            request = urllib.request.Request(ping_url, headers=headers, method="GET")
            with urllib.request.urlopen(request, timeout=timeout) as response:
                summary["external_watchdog_ping"] = (
                    "ok" if 200 <= int(response.status) < 300 else "failed"
                )
        except Exception:
            summary["external_watchdog_ping"] = "failed"
    else:
        summary["external_watchdog_ping"] = "not_configured"

    try:
        _save_state(deadman_state_file, state)
    except OSError:
        log.error("deadman state persistence failed at run completion")
        summary["state_error"] = "persistence_failed"
        if args.print_summary:
            print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        else:
            print("deadman state_error=persistence_failed")
        return 1
    if args.print_summary:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    else:
        print(
            "deadman stale=%s delivered=%s pending=%s external_watchdog=%s"
            % (
                summary["stale"],
                summary["delivered"],
                summary["pending"],
                summary["external_watchdog"],
            )
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    env = os.environ
    state_dir = Path(
        env.get("OPS_STATE_DIR", "/var/lib/pocket48-mobile/ops-monitor")
    )
    deadman_state_file = Path(
        env.get("OPS_DEADMAN_STATE_FILE", str(state_dir / "deadman-state.json"))
    )
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    print_summary = "--print-summary" in raw_argv
    try:
        with alert_outbox.state_lock(deadman_state_file):
            return _main_locked(argv)
    except OSError:
        log.error("deadman alert state lock failed; delivery skipped")
        summary = {
            "state_error": "persistence_failed",
            "delivered": 0,
            "pending": 0,
            "dead_letters": 0,
            "external_watchdog": "not_configured_pending_authorization",
        }
        if print_summary:
            print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        else:
            print("deadman state_error=persistence_failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
