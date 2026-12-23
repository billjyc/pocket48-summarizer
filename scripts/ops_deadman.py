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

from pocket48_summarizer import alert_notify, logsafe  # noqa: E402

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--print-summary", action="store_true")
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
        },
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
        "not_configured": 0,
        "pending": 0,
        "dead_letters": 0,
        "external_watchdog": "not_configured_pending_authorization",
    }

    def enqueue(event: str, key: str, message: str) -> None:
        for item in state["pending"]:
            if item.get("event") == event and item.get("key") == key:
                return
        state["pending"].append(
            {
                "key": key,
                "event": event,
                "message": logsafe.scrub(message),
                "attempts": 0,
                "next_attempt_ms": now_ms,
                "payload": {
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
                },
            }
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

    remaining = []
    for item in state["pending"]:
        if int(item.get("next_attempt_ms", 0)) > now_ms:
            remaining.append(item)
            continue
        if not webhook_url:
            item["not_configured"] = True
            summary["not_configured"] += 1
            log.warning(
                "ALERT not_configured key=%s event=%s "
                "reason=OPS_ALERT_WEBHOOK_URL_missing",
                item.get("key"),
                item.get("event"),
            )
            remaining.append(item)
            continue
        ok, error = _send_webhook(
            webhook_url,
            webhook_header,
            webhook_token,
            item["payload"],
            timeout,
        )
        if ok:
            summary["delivered"] += 1
            if item.get("event") == "firing":
                state["last_notified_ms"] = now_ms
            continue
        item["attempts"] = int(item.get("attempts", 0)) + 1
        item["last_error"] = error
        if item["attempts"] >= max_attempts:
            state.setdefault("dead_letters", []).append(
                {
                    "key": item.get("key"),
                    "event": item.get("event"),
                    "attempts": item["attempts"],
                    "last_error": error,
                    "failed_at_ms": now_ms,
                }
            )
            summary["dead_letters"] += 1
            continue
        item["next_attempt_ms"] = now_ms + retry_base * 1000 * (
            2 ** (item["attempts"] - 1)
        )
        remaining.append(item)
    state["pending"] = remaining
    summary["pending"] = len(remaining)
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

    _save_state(deadman_state_file, state)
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


if __name__ == "__main__":
    raise SystemExit(main())
