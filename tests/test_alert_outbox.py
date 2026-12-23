from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pocket48_summarizer import alert_notify, alert_outbox
from pocket48_summarizer.ops_monitor import Alert, OpsConfig, OpsMonitor, _save_state

ROOT = Path(__file__).parents[1]
T0 = 1_800_000_000_000


class MockReceiver:
    def __init__(self) -> None:
        self.status = 200
        self.body = json.dumps({"code": 0, "msg": "success"}).encode()
        self.delay = 0.0
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                with outer.lock:
                    outer.requests.append(
                        {
                            "payload": json.loads(raw),
                            "response_status": outer.status,
                            "response_body": outer.body,
                        }
                    )
                if outer.delay:
                    time.sleep(outer.delay)
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                if outer.body:
                    self.wfile.write(outer.body)

            def log_message(self, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hook"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def events(self) -> list[tuple[str, str]]:
        with self.lock:
            result = []
            for record in self.requests:
                try:
                    response = json.loads(record["response_body"])
                except (TypeError, ValueError):
                    continue
                if response.get("code") != 0:
                    continue
                text = record["payload"]["content"]["text"]
                fields = {}
                for line in text.splitlines():
                    if "：" in line:
                        key, value = line.split("：", 1)
                        fields[key] = value
                event = {"FIRING": "firing", "RECOVERY": "recovery"}.get(
                    fields.get("事件", ""), ""
                )
                result.append((event, fields.get("告警键", "")))
            return result


@pytest.fixture
def receiver():
    server = MockReceiver()
    try:
        yield server
    finally:
        server.close()


def _state() -> dict:
    state: dict = {}
    alert_outbox.normalize_outbox(state, "pending", "dead_letters", T0)
    return state


def _event(state, key, event, **payload_overrides):
    payload = {
        "version": 1,
        "event": event,
        "key": key,
        "severity": "P1",
        "title": "标题",
        "message": "详情",
        "timestamp_ms": T0,
        "owner": "owner",
    }
    payload.update(payload_overrides)
    return alert_outbox.create_event(
        state,
        key=key,
        event=event,
        payload=payload,
        now_ms=T0,
        first_seen_ms=T0,
    )


def test_outbox_orders_firing_before_recovery_and_marks_states():
    state = _state()
    pending = state["pending"]
    dead = state["dead_letters"]
    firing = _event(state, "api_unavailable", "firing")
    pending.append(firing)
    sent: list[str] = []

    def fail(_payload):
        return False, "http_status_500"

    result = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0,
        sender=fail,
        persist=None,
        max_attempts=2,
        retry_base_seconds=60,
        retry_max_seconds=900,
    )
    assert result["delivery_failures"] == 1
    assert pending[0]["status"] == alert_outbox.STATE_RETRY_WAIT
    assert result["outbox_states"][alert_outbox.STATE_RETRY_WAIT] == 1

    recovery = _event(state, "api_unavailable", "recovery")
    pending.append(recovery)

    def record(payload):
        sent.append(payload["event"])
        return True, ""

    # Firing is in its backoff window: recovery must not overtake it.
    blocked = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0 + 30_000,
        sender=record,
        persist=None,
        max_attempts=2,
        retry_base_seconds=60,
        retry_max_seconds=900,
    )
    assert blocked["delivered"] == []
    assert sent == []
    assert [item["event"] for item in pending] == ["firing", "recovery"]

    delivered = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0 + 60_000,
        sender=record,
        persist=None,
        max_attempts=2,
        retry_base_seconds=60,
        retry_max_seconds=900,
    )
    assert sent == ["firing", "recovery"]
    assert [item["event"] for item in delivered["delivered"]] == [
        "firing",
        "recovery",
    ]
    assert pending == []
    assert delivered["outbox_states"][alert_outbox.STATE_DELIVERED] == 2


def test_outbox_dead_letter_is_recoverable_and_requeue_is_idempotent():
    state = _state()
    pending = state["pending"]
    dead = state["dead_letters"]
    event = _event(state, "monitor_stopped", "firing")
    pending.append(event)

    def fail(_payload):
        return False, "feishu_code_11232"

    alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0,
        sender=fail,
        persist=None,
        max_attempts=2,
        retry_base_seconds=0,
        retry_max_seconds=900,
    )
    result = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0 + 1,
        sender=fail,
        persist=None,
        max_attempts=2,
        retry_base_seconds=0,
        retry_max_seconds=900,
    )
    assert result["dead_letters"] == 1
    assert pending == []
    assert len(dead) == 1
    dead_entry = dead[0]
    assert dead_entry["status"] == alert_outbox.STATE_DEAD_LETTER
    assert dead_entry["recoverable"] is True
    assert dead_entry["payload"]["key"] == "monitor_stopped"
    assert dead_entry["last_error"] == "feishu_code_11232"
    assert dead_entry["attempts"] == 2

    sent = []

    def record(payload):
        sent.append(payload)
        return True, ""

    # Default cooldown prevents immediate high-speed dead-letter retry.
    blocked = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0 + 2,
        sender=record,
        persist=None,
        max_attempts=2,
        retry_base_seconds=0,
        retry_max_seconds=900,
        dead_letter_retry_seconds=3600,
    )
    assert blocked["delivered"] == [] and sent == []
    assert len(dead) == 1

    recovered = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0 + 3,
        sender=record,
        persist=None,
        max_attempts=2,
        retry_base_seconds=0,
        retry_max_seconds=900,
        requeue_dead_letters=True,
    )
    assert recovered["requeued_dead_letters"] == 1
    assert recovered["delivered"][0]["event"] == "firing"
    assert sent[0]["key"] == "monitor_stopped"
    assert dead == []
    assert pending == []

    again = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0 + 4,
        sender=record,
        persist=None,
        max_attempts=2,
        retry_base_seconds=0,
        retry_max_seconds=900,
        requeue_dead_letters=True,
    )
    assert again["requeued_dead_letters"] == 0
    assert again["delivered"] == []
    assert len(sent) == 1


def test_outbox_dead_letter_auto_requeues_after_cooldown():
    state = _state()
    pending = state["pending"]
    dead = state["dead_letters"]
    pending.append(_event(state, "monitor_stopped", "firing"))

    def fail(_payload):
        return False, "timeout"

    alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0,
        sender=fail,
        persist=None,
        max_attempts=1,
        retry_base_seconds=60,
        retry_max_seconds=900,
        dead_letter_retry_seconds=60,
    )
    assert len(dead) == 1
    sent = []

    def record(payload):
        sent.append(payload)
        return True, ""

    before = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0 + 59_999,
        sender=record,
        persist=None,
        max_attempts=1,
        retry_base_seconds=60,
        retry_max_seconds=900,
        dead_letter_retry_seconds=60,
    )
    assert before["delivered"] == []
    due = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0 + 60_000,
        sender=record,
        persist=None,
        max_attempts=1,
        retry_base_seconds=60,
        retry_max_seconds=900,
        dead_letter_retry_seconds=60,
    )
    assert due["requeued_dead_letters"] == 1
    assert due["delivered"][0]["event"] == "firing"
    assert len(sent) == 1 and dead == []


def test_outbox_persists_sending_before_network_and_recovers_after_kill():
    state = _state()
    pending = state["pending"]
    dead = state["dead_letters"]
    pending.append(_event(state, "api_unavailable", "firing"))
    snapshots: list[str] = []

    def persist():
        snapshots.append(
            json.dumps(
                {"pending": pending, "dead_letters": dead},
                sort_keys=True,
            )
        )

    def killed(_payload):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        alert_outbox.dispatch_outbox(
            pending,
            dead,
            now_ms=T0,
            sender=killed,
            persist=persist,
            max_attempts=3,
            retry_base_seconds=60,
            retry_max_seconds=900,
        )
    assert snapshots
    persisted = json.loads(snapshots[-1])
    assert persisted["pending"][0]["status"] == alert_outbox.STATE_SENDING
    assert persisted["pending"][0]["attempts"] == 1
    assert persisted["pending"][0]["payload"]["key"] == "api_unavailable"

    restarted = copy.deepcopy(persisted)
    alert_outbox.normalize_outbox(
        restarted, "pending", "dead_letters", T0 + 60_000
    )
    assert restarted["pending"][0]["status"] == alert_outbox.STATE_RETRY_WAIT
    sent = []

    def ok(payload):
        sent.append(payload)
        return True, ""

    result = alert_outbox.dispatch_outbox(
        restarted["pending"],
        restarted["dead_letters"],
        now_ms=T0 + 60_000,
        sender=ok,
        persist=None,
        max_attempts=3,
        retry_base_seconds=60,
        retry_max_seconds=900,
    )
    assert result["delivered"][0]["event"] == "firing"
    assert len(sent) == 1
    assert restarted["pending"] == []


def test_outbox_persist_failure_skips_send_and_restores_item():
    state = _state()
    pending = state["pending"]
    dead = state["dead_letters"]
    pending.append(_event(state, "api_unavailable", "firing"))
    calls = []

    def broken_persist():
        raise OSError("state disk full")

    with pytest.raises(OSError):
        alert_outbox.dispatch_outbox(
            pending,
            dead,
            now_ms=T0,
            sender=lambda payload: calls.append(payload) or (True, ""),
            persist=broken_persist,
            max_attempts=3,
            retry_base_seconds=60,
            retry_max_seconds=900,
        )
    assert calls == []
    assert len(pending) == 1
    assert pending[0]["status"] == alert_outbox.STATE_PENDING
    assert pending[0]["attempts"] == 0


def test_legacy_dead_letter_state_is_preserved_and_does_not_block_new_events():
    state = {
        "pending": [],
        "dead_letters": [
            {
                "key": "api_unavailable",
                "event": "firing",
                "first_seen_ms": T0,
                "attempts": 5,
                "last_error": "http_status_500",
                "failed_at_ms": T0,
            }
        ],
    }
    alert_outbox.normalize_outbox(
        state, "pending", "dead_letters", T0 + 1000
    )
    legacy = state["dead_letters"][0]
    assert legacy["status"] == "dead_letter"
    assert legacy["recoverable"] is False
    assert legacy["last_error"] == "http_status_500"
    assert legacy["key"] == "api_unavailable"

    recovery = _event(state, "api_unavailable", "recovery")
    state["pending"].append(recovery)
    sent = []

    def ok(payload):
        sent.append(payload["event"])
        return True, ""

    result = alert_outbox.dispatch_outbox(
        state["pending"],
        state["dead_letters"],
        now_ms=T0 + 1000,
        sender=ok,
        persist=None,
        max_attempts=3,
        retry_base_seconds=60,
        retry_max_seconds=900,
    )
    assert sent == ["recovery"]
    assert result["delivered"][0]["event"] == "recovery"
    assert state["dead_letters"] == [legacy]


def test_outbox_keys_are_independent_and_ordered_individually():
    state = _state()
    pending = state["pending"]
    dead = state["dead_letters"]
    first = _event(state, "key_a", "firing")
    second = _event(state, "key_b", "firing")
    pending.extend([first, second])
    sent = []

    def selective(payload):
        sent.append(payload["key"])
        if payload["key"] == "key_a":
            return False, "http_status_500"
        return True, ""

    result = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0,
        sender=selective,
        persist=None,
        max_attempts=2,
        retry_base_seconds=60,
        retry_max_seconds=900,
    )
    assert sent == ["key_a", "key_b"]
    assert [item["event"] for item in result["delivered"]] == ["firing"]
    assert len(pending) == 1 and pending[0]["key"] == "key_a"
    assert pending[0]["status"] == alert_outbox.STATE_RETRY_WAIT

    sent.clear()

    def ok(payload):
        sent.append(payload["key"])
        return True, ""

    result = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0 + 60_000,
        sender=ok,
        persist=None,
        max_attempts=2,
        retry_base_seconds=60,
        retry_max_seconds=900,
    )
    assert sent == ["key_a"]
    assert pending == []
    assert len(result["delivered"]) == 1


def _monitor(tmp_path: Path, sender, **overrides) -> OpsMonitor:
    config = OpsConfig(
        state_dir=str(tmp_path / "state"),
        webhook_url="http://127.0.0.1:1/alert",
        webhook_token="",
        alert_owner="ops-owner-test",
        alert_max_attempts=overrides.pop("alert_max_attempts", 2),
        alert_retry_base_seconds=overrides.pop("alert_retry_base_seconds", 60),
        alert_retry_max_seconds=overrides.pop("alert_retry_max_seconds", 900),
        alert_dead_letter_retry_seconds=overrides.pop(
            "alert_dead_letter_retry_seconds", 3600
        ),
        **overrides,
    )
    return OpsMonitor(config, clock_ms=lambda: clock[0], sender=sender)


clock = [T0]


def _wire(monitor: OpsMonitor, active: list[bool], key="api_unavailable"):
    def collect(*_args):
        if not active[0]:
            return []
        return [
            Alert(
                key=key,
                severity="P1",
                title="API 服务异常",
                message="reason=timeout",
            )
        ]

    monitor._collect_all = collect


def test_monitor_dead_letter_not_delivered_then_requeue_and_deliver(tmp_path):
    active = [True]
    calls = []

    def sender(payload):
        calls.append(payload["event"])
        return False, "feishu_code_11232"

    clock[0] = T0
    monitor = _monitor(tmp_path, sender)
    _wire(monitor, active)
    first = monitor.run_once()
    assert first["pending"] == 1
    state = json.loads(
        (Path(tmp_path) / "state" / "state.json").read_text(encoding="utf-8")
    )
    assert state["pending_notifications"][0]["status"] == "retry_wait"
    assert state["pending_notifications"][0]["attempts"] == 1

    clock[0] = T0 + 60_000
    second = monitor.run_once()
    assert second["dead_letters"] == 1
    assert second["delivered"] == 0
    state = json.loads(
        (Path(tmp_path) / "state" / "state.json").read_text(encoding="utf-8")
    )
    entry = state["alerts"]["api_unavailable"]
    assert entry["delivery_state"] == "dead_letter"
    assert entry["last_notified_ms"] is None
    assert state["dead_letters"][0]["status"] == "dead_letter"
    assert state["dead_letters"][0]["recoverable"] is True
    assert len(calls) == 2

    # Receiver recovers, but dead letter is not silently treated as delivered
    # and default cooldown prevents high-speed retries.
    def ok(payload):
        calls.append(payload["event"])
        return True, ""

    clock[0] = T0 + 120_000
    monitor._sender = ok
    third = monitor.run_once()
    assert third["delivered"] == 0
    assert third["pending"] == 0
    assert len(calls) == 2

    fourth = monitor.run_once(requeue_dead_letters=True)
    assert fourth["requeued_dead_letters"] == 1
    assert fourth["delivered"] == 1
    assert calls[-1] == "firing"
    state = json.loads(
        (Path(tmp_path) / "state" / "state.json").read_text(encoding="utf-8")
    )
    entry = state["alerts"]["api_unavailable"]
    assert entry["delivery_state"] == "delivered"
    assert entry["last_notified_ms"] == clock[0]
    assert state["dead_letters"] == []

    fifth = monitor.run_once()
    assert fifth["delivered"] == 0
    assert len(calls) == 3


def test_monitor_firing_recovery_order_and_new_episode_does_not_get_overwritten(
    tmp_path,
):
    active = [True]
    calls = []

    def sender(payload):
        calls.append(payload["event"])
        return False, "http_status_500"

    clock[0] = T0
    monitor = _monitor(tmp_path, sender, alert_retry_base_seconds=60)
    _wire(monitor, active)
    monitor.run_once()
    assert calls == ["firing"]

    # Alert recovers while firing is still in retry wait.
    active[0] = False
    clock[0] = T0 + 30_000
    monitor.run_once()
    state = json.loads(
        (Path(tmp_path) / "state" / "state.json").read_text(encoding="utf-8")
    )
    assert [
        (item["event"], item["sequence"], item["status"])
        for item in state["pending_notifications"]
    ] == [
        ("firing", 1, "retry_wait"),
        ("recovery", 2, "pending"),
    ]

    # A new episode starts before the old events are delivered.
    active[0] = True
    clock[0] = T0 + 40_000
    monitor.run_once()
    state = json.loads(
        (Path(tmp_path) / "state" / "state.json").read_text(encoding="utf-8")
    )
    assert state["alerts"]["api_unavailable"]["active"] is True
    assert state["alerts"]["api_unavailable"]["firing_sequence"] == 3

    def ok(payload):
        calls.append(payload["event"])
        return True, ""

    monitor._sender = ok
    clock[0] = T0 + 60_000
    summary = monitor.run_once()
    assert calls == ["firing", "firing", "recovery", "firing"]
    assert [item["event"] for item in summary["events"]] == [
        "firing",
        "recovery",
        "firing",
    ]
    state = json.loads(
        (Path(tmp_path) / "state" / "state.json").read_text(encoding="utf-8")
    )
    entry = state["alerts"]["api_unavailable"]
    assert entry["last_notified_ms"] == clock[0]
    assert entry["delivery_state"] == "delivered"
    assert entry["firing_sequence"] == 3
    assert state["pending_notifications"] == []


def test_monitor_recovery_dead_letter_retries_and_is_idempotent(tmp_path):
    active = [True]
    calls = []

    def first_sender(payload):
        calls.append(payload["event"])
        return True, ""

    clock[0] = T0
    monitor = _monitor(tmp_path, first_sender)
    _wire(monitor, active)
    assert monitor.run_once()["delivered"] == 1

    active[0] = False

    def fail(payload):
        calls.append(("failed", payload["event"]))
        return False, "timeout"

    monitor._sender = fail
    clock[0] = T0 + 60_000
    monitor.run_once()
    clock[0] = T0 + 120_000
    summary = monitor.run_once()
    assert summary["dead_letters"] == 1
    state = json.loads(
        (Path(tmp_path) / "state" / "state.json").read_text(encoding="utf-8")
    )
    entry = state["alerts"]["api_unavailable"]
    assert entry["recovery_delivery_state"] == "dead_letter"
    assert entry["resolved_notified_ms"] is None
    assert state["dead_letters"][0]["event"] == "recovery"

    # Repeated runs do not duplicate or lose the recovery dead letter.
    monitor.run_once()
    assert len(state["dead_letters"]) == 1

    delivered = []

    def ok(payload):
        delivered.append(payload["event"])
        return True, ""

    monitor._sender = ok
    clock[0] = T0 + 180_000
    result = monitor.run_once(requeue_dead_letters=True)
    assert result["requeued_dead_letters"] == 1
    assert result["delivered"] == 1
    assert delivered == ["recovery"]
    again = monitor.run_once(requeue_dead_letters=True)
    assert again["delivered"] == 0
    assert delivered == ["recovery"]
    state = json.loads(
        (Path(tmp_path) / "state" / "state.json").read_text(encoding="utf-8")
    )
    entry = state["alerts"]["api_unavailable"]
    assert entry["recovery_delivery_state"] == "delivered"
    assert entry["resolved_notified_ms"] == clock[0]


def test_monitor_state_persistence_failure_does_not_send(
    tmp_path, monkeypatch
):
    clock[0] = T0
    calls = []

    def sender(payload):
        calls.append(payload)
        return True, ""

    monitor = _monitor(tmp_path, sender)
    _wire(monitor, [True])

    def broken_save(*_args, **_kwargs):
        raise OSError("state write failed")

    monkeypatch.setattr(
        "pocket48_summarizer.ops_monitor._save_state", broken_save
    )
    with pytest.raises(OSError):
        monitor.run_once()
    assert calls == []
    assert not (Path(tmp_path) / "state" / "state.json").exists()


def _run_deadman(
    env: dict[str, str], *extra_args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "ops_deadman.py"),
            "--print-summary",
            *extra_args,
        ],
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        check=False,
    )


def _deadman_env(tmp_path: Path, receiver: MockReceiver, **overrides):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monitor_state = state_dir / "state.json"
    monitor_state.write_text(
        json.dumps({"last_success_ms": 1}), encoding="utf-8"
    )
    env = {
        "OPS_STATE_DIR": str(state_dir),
        "OPS_MONITOR_STATE_FILE": str(monitor_state),
        "OPS_DEADMAN_STATE_FILE": str(state_dir / "deadman.json"),
        "OPS_MONITOR_STALE_SECONDS": "300",
        "OPS_ALERT_WEBHOOK_URL": receiver.url,
        "OPS_ALERT_WEBHOOK_TOKEN": "",
        "OPS_ALERT_OWNER": "ops-owner-test",
        "OPS_DEADMAN_MAX_ATTEMPTS": "2",
        "OPS_DEADMAN_RETRY_BASE_SECONDS": "0",
        "OPS_DEADMAN_RETRY_MAX_SECONDS": "900",
        "OPS_DEADMAN_DEAD_LETTER_RETRY_SECONDS": "3600",
    }
    env.update(overrides)
    return env, monitor_state


def test_deadman_dead_letter_survives_restart_and_recovers_after_requeue(
    tmp_path, receiver
):
    env, _monitor_state = _deadman_env(tmp_path, receiver)
    receiver.body = json.dumps({"code": 11232, "msg": "frequency limited"}).encode()

    first = _run_deadman(env)
    assert first.returncode == 0
    summary = json.loads(first.stdout)
    assert summary["pending"] == 1
    state_path = Path(env["OPS_DEADMAN_STATE_FILE"])
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["pending"][0]["status"] == "retry_wait"
    assert state["pending"][0]["last_error"] == "feishu_code_11232"

    second = _run_deadman(env)
    assert second.returncode == 0
    summary = json.loads(second.stdout)
    assert summary["dead_letters"] == 1
    assert summary["pending"] == 0
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["status"] == "stale"
    assert state["last_notified_ms"] is None
    dead = state["dead_letters"][0]
    assert dead["status"] == "dead_letter"
    assert dead["recoverable"] is True
    assert dead["payload"]["key"] == "monitor_stopped"
    assert dead["last_error"] == "feishu_code_11232"

    # Receiver recovers; state survives restart and cooldown prevents an
    # immediate high-speed retry without explicit requeue.
    receiver.body = json.dumps({"code": 0}).encode()
    third = _run_deadman(env)
    assert third.returncode == 0
    assert json.loads(third.stdout)["delivered"] == 0
    assert len(receiver.events()) == 0
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert len(state["dead_letters"]) == 1

    fourth = _run_deadman(env, "--requeue-dead-letters")
    assert fourth.returncode == 0
    summary = json.loads(fourth.stdout)
    assert summary["requeued_dead_letters"] == 1
    assert summary["delivered"] == 1
    assert receiver.events() == [("firing", "monitor_stopped")]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["dead_letters"] == []
    assert state["pending"] == []
    assert state["last_notified_ms"] is not None

    fifth = _run_deadman(env)
    assert json.loads(fifth.stdout)["delivered"] == 0
    assert len(receiver.events()) == 1


def test_deadman_dead_letter_auto_requeues_when_cooldown_due(
    tmp_path, receiver
):
    env, _ = _deadman_env(
        tmp_path,
        receiver,
        OPS_DEADMAN_MAX_ATTEMPTS="1",
        OPS_DEADMAN_DEAD_LETTER_RETRY_SECONDS="0",
    )
    receiver.body = json.dumps({"code": 11232}).encode()
    assert _run_deadman(env).returncode == 0
    state_path = Path(env["OPS_DEADMAN_STATE_FILE"])
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert len(state["dead_letters"]) == 1

    receiver.body = json.dumps({"code": 0}).encode()
    result = _run_deadman(env)
    assert result.returncode == 0
    summary = json.loads(result.stdout)
    assert summary["requeued_dead_letters"] == 1
    assert summary["delivered"] == 1
    assert receiver.events() == [("firing", "monitor_stopped")]


def test_deadman_firing_then_recovery_order_across_restart(
    tmp_path, receiver
):
    env, monitor_state = _deadman_env(tmp_path, receiver)
    receiver.body = json.dumps({"code": 500}).encode()
    assert _run_deadman(env).returncode == 0
    state_path = Path(env["OPS_DEADMAN_STATE_FILE"])
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert len(state["pending"]) == 1
    assert state["pending"][0]["event"] == "firing"
    # Simulate a long backoff / restart window.
    future = 4_000_000_000_000
    state["pending"][0]["next_attempt_ms"] = future
    state_path.write_text(json.dumps(state), encoding="utf-8")

    monitor_state.write_text(
        json.dumps({"last_success_ms": future}), encoding="utf-8"
    )
    receiver.body = json.dumps({"code": 0}).encode()
    blocked = _run_deadman(env)
    assert blocked.returncode == 0
    assert json.loads(blocked.stdout)["delivered"] == 0
    assert receiver.events() == []
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert [
        (item["event"], item["sequence"]) for item in state["pending"]
    ] == [("firing", 1), ("recovery", 2)]

    for item in state["pending"]:
        item["next_attempt_ms"] = 0
    state_path.write_text(json.dumps(state), encoding="utf-8")
    monkey_state_path = monitor_state
    monkey_state_path.write_text(
        json.dumps({"last_success_ms": future}), encoding="utf-8"
    )
    # Keep monitor fresh relative to real clock too.
    import time

    monkey_state_path.write_text(
        json.dumps({"last_success_ms": time.time_ns() // 1_000_000}),
        encoding="utf-8",
    )
    delivered = _run_deadman(env)
    assert delivered.returncode == 0
    summary = json.loads(delivered.stdout)
    assert summary["delivered"] == 2
    assert receiver.events() == [
        ("firing", "monitor_stopped"),
        ("recovery", "monitor_stopped"),
    ]


def test_dead_letter_exceeding_old_limit_is_never_dropped():
    state = _state()
    pending = state["pending"]
    dead = state["dead_letters"]
    for index in range(60):
        pending.append(_event(state, f"key_{index:02d}", "firing"))

    def fail(payload):
        return False, f"error_{payload['key']}"

    result = alert_outbox.dispatch_outbox(
        pending,
        dead,
        now_ms=T0,
        sender=fail,
        persist=None,
        max_attempts=1,
        retry_base_seconds=0,
        retry_max_seconds=900,
    )
    assert result["dead_letters"] == 60
    assert pending == []
    assert len(dead) == 60
    keys = {item["key"] for item in dead}
    assert keys == {f"key_{index:02d}" for index in range(60)}
    for item in dead:
        assert item["status"] == alert_outbox.STATE_DEAD_LETTER
        assert item["recoverable"] is True
        assert item["payload"]["key"] == item["key"]
        assert item["payload"]["event_id"] == item["event_id"]
        assert isinstance(item["sequence"], int) and item["sequence"] > 0
        assert item["attempts"] == 1
        assert item["last_error"].startswith("error_")
        assert isinstance(item["failed_at_ms"], int)
        assert isinstance(item["dead_lettered_ms"], int)


def test_monitor_keeps_all_dead_letters_beyond_50(tmp_path):
    clock[0] = T0
    dead_keys = [f"key_{index:02d}" for index in range(55)]

    def sender(payload):
        return False, f"error_{payload['key']}"

    monitor = _monitor(tmp_path, sender, alert_max_attempts=1)
    monitor._collect_all = lambda *_args: [
        Alert(
            key=key,
            severity="P1",
            title="告警",
            message="down",
        )
        for key in dead_keys
    ]
    summary = monitor.run_once()
    assert summary["dead_letters"] == 55
    state = json.loads(
        (Path(tmp_path) / "state" / "state.json").read_text(encoding="utf-8")
    )
    assert len(state["dead_letters"]) == 55
    assert {item["key"] for item in state["dead_letters"]} == set(dead_keys)


def test_state_lock_is_cross_process_and_releases_after_crash(tmp_path):
    state_file = tmp_path / "state.json"
    marker = tmp_path / "locked"
    hold_script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
        "from pocket48_summarizer import alert_outbox\n"
        f"with alert_outbox.state_lock(Path({str(state_file)!r})):\n"
        f"    Path({str(marker)!r}).write_text('locked', encoding='utf-8')\n"
        "    time.sleep(0.6)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", hold_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 5
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.01)
    assert marker.exists()
    started = time.monotonic()
    with alert_outbox.state_lock(state_file):
        elapsed = time.monotonic() - started
    child.wait(timeout=5)
    assert child.returncode == 0
    assert elapsed >= 0.3
    lock_file = state_file.with_name(state_file.name + ".lock")
    assert lock_file.exists()
    assert lock_file.stat().st_mode & 0o777 == 0o600

    crash_script = (
        "import os, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
        "from pocket48_summarizer import alert_outbox\n"
        f"with alert_outbox.state_lock(Path({str(state_file)!r})):\n"
        "    os._exit(77)\n"
    )
    crashed = subprocess.run(
        [sys.executable, "-c", crash_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert crashed.returncode == 77
    with alert_outbox.state_lock(state_file):
        pass


def _deadman_command(env: dict[str, str], *extra_args: str) -> list[str]:
    return [
        sys.executable,
        str(ROOT / "scripts" / "ops_deadman.py"),
        "--print-summary",
        *extra_args,
    ]


def test_deadman_concurrent_timer_and_manual_requeue_no_duplicate(
    tmp_path, receiver
):
    env, _ = _deadman_env(tmp_path, receiver)
    receiver.body = json.dumps({"code": 19001}).encode()
    assert _run_deadman(env).returncode == 0
    assert _run_deadman(env).returncode == 0
    state_path = Path(env["OPS_DEADMAN_STATE_FILE"])
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert len(state["dead_letters"]) == 1

    env = {**env, "OPS_DEADMAN_DEAD_LETTER_RETRY_SECONDS": "0"}
    receiver.body = json.dumps({"code": 0}).encode()
    receiver.delay = 0.4
    proc_timer = subprocess.Popen(
        _deadman_command(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, **env},
    )
    proc_manual = subprocess.Popen(
        _deadman_command(env, "--requeue-dead-letters"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, **env},
    )
    timer_out, timer_err = proc_timer.communicate(timeout=15)
    manual_out, manual_err = proc_manual.communicate(timeout=15)
    assert proc_timer.returncode == 0, timer_err
    assert proc_manual.returncode == 0, manual_err
    delivered = json.loads(timer_out)["delivered"] + json.loads(
        manual_out
    )["delivered"]
    assert delivered == 1
    assert receiver.events() == [("firing", "monitor_stopped")]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["pending"] == []
    assert state["dead_letters"] == []
    assert state["outbox_sequences"]["monitor_stopped"] >= 1
    assert state["last_notified_ms"] is not None


def test_monitor_concurrent_processes_do_not_duplicate_or_regress_state(
    tmp_path,
):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    count_file = tmp_path / "deliveries.txt"
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
        "from pocket48_summarizer.ops_monitor import Alert, OpsConfig, OpsMonitor\n"
        f"state_dir = {str(state_dir)!r}\n"
        f"count_file = {str(count_file)!r}\n"
        f"clock = {T0!r}\n"
        "monitor = OpsMonitor(\n"
        "    OpsConfig(state_dir=state_dir, webhook_url='http://127.0.0.1:1/hook'),\n"
        "    clock_ms=lambda: clock,\n"
        ")\n"
        "monitor._collect_all = lambda *_a: [Alert(key='api_unavailable', "
        "severity='P1', title='API', message='down')]\n"
        "def sender(payload):\n"
        "    with open(count_file, 'a', encoding='utf-8') as handle:\n"
        "        handle.write(payload['event_id'] + '\\n')\n"
        "    time.sleep(0.4)\n"
        "    return True, ''\n"
        "monitor._sender = sender\n"
        "monitor.run_once()\n"
    )
    first = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    second = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _, first_err = first.communicate(timeout=15)
    _, second_err = second.communicate(timeout=15)
    assert first.returncode == 0, first_err
    assert second.returncode == 0, second_err
    lines = count_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    state = json.loads(
        (state_dir / "state.json").read_text(encoding="utf-8")
    )
    assert state["pending_notifications"] == []
    entry = state["alerts"]["api_unavailable"]
    assert entry["delivery_state"] == "delivered"
    assert entry["firing_sequence"] == 1
    assert state["outbox_sequences"]["api_unavailable"] == 1


def test_outbox_crash_after_success_before_delivered_is_at_least_once():
    state = _state()
    pending = state["pending"]
    dead = state["dead_letters"]
    pending.append(_event(state, "api_unavailable", "firing"))
    disk: dict = {}
    save_calls = 0
    sent: list[dict] = []

    def persist():
        nonlocal save_calls
        save_calls += 1
        if save_calls == 2:
            raise KeyboardInterrupt
        disk.clear()
        disk.update(
            json.loads(
                json.dumps(
                    {"pending": pending, "dead_letters": dead}
                )
            )
        )

    def ok(payload):
        sent.append(payload)
        return True, ""

    with pytest.raises(KeyboardInterrupt):
        alert_outbox.dispatch_outbox(
            pending,
            dead,
            now_ms=T0,
            sender=ok,
            persist=persist,
            max_attempts=3,
            retry_base_seconds=60,
            retry_max_seconds=900,
        )
    assert len(sent) == 1
    assert disk["pending"][0]["status"] == alert_outbox.STATE_SENDING
    first_event_id = sent[0]["event_id"]
    assert first_event_id

    # The receiver succeeded, but delivered was not persisted: restart is
    # At-least-once and resends the same stable event_id (no data loss).
    restart = copy.deepcopy(disk)
    alert_outbox.normalize_outbox(
        restart, "pending", "dead_letters", T0 + 60_000
    )
    assert restart["pending"][0]["status"] == alert_outbox.STATE_RETRY_WAIT
    resent: list[dict] = []

    def ok_again(payload):
        resent.append(payload)
        return True, ""

    result = alert_outbox.dispatch_outbox(
        restart["pending"],
        restart["dead_letters"],
        now_ms=T0 + 60_000,
        sender=ok_again,
        persist=None,
        max_attempts=3,
        retry_base_seconds=60,
        retry_max_seconds=900,
    )
    assert result["delivered"][0]["event"] == "firing"
    assert len(resent) == 1
    assert resent[0]["event_id"] == first_event_id
    assert restart["pending"] == []


def test_outbox_pending_event_survives_crash_before_send():
    state = _state()
    state["pending"].append(_event(state, "api_unavailable", "recovery"))
    disk = json.loads(json.dumps(state))
    # Restart before any network attempt: pending event must remain sendable.
    alert_outbox.normalize_outbox(disk, "pending", "dead_letters", T0 + 10)
    sent = []

    def ok(payload):
        sent.append(payload)
        return True, ""

    result = alert_outbox.dispatch_outbox(
        disk["pending"],
        disk["dead_letters"],
        now_ms=T0 + 10,
        sender=ok,
        persist=None,
        max_attempts=3,
        retry_base_seconds=60,
        retry_max_seconds=900,
    )
    assert result["delivered"][0]["event"] == "recovery"
    assert len(sent) == 1
    assert sent[0]["event_id"].endswith(":recovery")


def test_feishu_message_includes_event_id_for_duplicate_triage():
    text = alert_notify.format_feishu_text(
        _event(
            _state(), "api_unavailable", "firing"
        )["payload"]
    )
    assert "Pocket48" in text
    assert "事件ID：api_unavailable:1:firing" in text


def test_deadman_state_persistence_failure_does_not_send(tmp_path, receiver):
    env, _monitor_state = _deadman_env(tmp_path, receiver)
    state_dir = Path(env["OPS_STATE_DIR"])
    state_dir.chmod(0o500)
    try:
        result = _run_deadman(env)
    finally:
        state_dir.chmod(0o700)
    assert result.returncode == 1
    summary = json.loads(result.stdout)
    assert summary["state_error"] == "persistence_failed"
    assert receiver.requests == []
    assert not Path(env["OPS_DEADMAN_STATE_FILE"]).exists()


def test_deadman_recovery_dead_letter_requeue_without_inversion(
    tmp_path, receiver
):
    env, monitor_state = _deadman_env(tmp_path, receiver)
    env["OPS_DEADMAN_MAX_ATTEMPTS"] = "2"
    receiver.body = json.dumps({"code": 0}).encode()
    assert _run_deadman(env).returncode == 0
    assert receiver.events() == [("firing", "monitor_stopped")]

    import time

    monitor_state.write_text(
        json.dumps({"last_success_ms": time.time_ns() // 1_000_000}),
        encoding="utf-8",
    )
    receiver.body = json.dumps({"code": 19001}).encode()
    assert _run_deadman(env).returncode == 0
    second = _run_deadman(env)
    assert json.loads(second.stdout)["dead_letters"] == 1
    state_path = Path(env["OPS_DEADMAN_STATE_FILE"])
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["dead_letters"][0]["event"] == "recovery"

    receiver.body = json.dumps({"code": 0}).encode()
    recovered = _run_deadman(env, "--requeue-dead-letters")
    assert recovered.returncode == 0
    summary = json.loads(recovered.stdout)
    assert summary["requeued_dead_letters"] == 1
    assert summary["delivered"] == 1
    assert receiver.events()[-1] == ("recovery", "monitor_stopped")
    again = _run_deadman(env, "--requeue-dead-letters")
    assert json.loads(again.stdout)["delivered"] == 0
    assert len(receiver.events()) == 2
