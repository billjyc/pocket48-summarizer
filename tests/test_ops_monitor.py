from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pocket48_summarizer import worker_cli
from pocket48_summarizer.db import Database
from pocket48_summarizer.ops_monitor import (
    OpsConfig,
    OpsMonitor,
    _default_state,
    _save_state,
    load_config,
)

ROOT = Path(__file__).parents[1]
T0 = 1_800_000_000_000
RELEASE = "a" * 40


def _parse_feishu_alert(body: bytes) -> dict:
    envelope = json.loads(body)
    assert envelope["msg_type"] == "text"
    text = envelope["content"]["text"]
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if "：" in line:
            key, value = line.split("：", 1)
            fields[key.strip()] = value
    event = {"FIRING": "firing", "RECOVERY": "recovery"}.get(
        fields.get("事件", ""), fields.get("事件", "").lower()
    )
    return {
        "event": event,
        "key": fields.get("告警键", ""),
        "severity": fields.get("级别", ""),
        "title": fields.get("标题", ""),
        "message": fields.get("详情", ""),
        "owner": fields.get("负责人", ""),
        "runbook": fields.get("Runbook", ""),
        "environment": fields.get("环境", ""),
    }


class MockOpsServer:
    def __init__(self):
        self.health_status = 200
        self.health_payload = {
            "status": "ok",
            "release": RELEASE,
            "worker_enabled": False,
            "missing_configuration": [],
            "emoji_font": "Noto Color Emoji",
        }
        self.health_delay = 0.0
        self.metrics_status = 200
        self.metrics_payload = None
        self.metrics_delay = 0.0
        self.alert_status = 200
        self.alert_payload = {"code": 0, "msg": "success"}
        self.alert_delay = 0.0
        self.alerts: list[dict] = []
        self.alert_headers: list[dict] = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _send(self, status: int, payload: dict | None) -> None:
                body = (
                    json.dumps(payload).encode()
                    if payload is not None
                    else b""
                )
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                if self.path == "/healthz":
                    if outer.health_delay:
                        time.sleep(outer.health_delay)
                    self._send(outer.health_status, outer.health_payload)
                elif self.path == "/metrics":
                    if outer.metrics_delay:
                        time.sleep(outer.metrics_delay)
                    self._send(outer.metrics_status, outer.metrics_payload)
                else:
                    self._send(404, {"error": "missing"})

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                if outer.alert_delay:
                    time.sleep(outer.alert_delay)
                with outer.lock:
                    outer.alert_headers.append(dict(self.headers))
                    if outer.alert_status == 200:
                        try:
                            outer.alerts.append(_parse_feishu_alert(body))
                        except (ValueError, KeyError, TypeError):
                            pass
                self._send(outer.alert_status, outer.alert_payload)

            def log_message(self, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def events(self) -> list[tuple[str, str, str]]:
        with self.lock:
            return [
                (item.get("event"), item.get("key"), item.get("severity"))
                for item in self.alerts
            ]

    def payloads(self) -> list[dict]:
        with self.lock:
            return list(self.alerts)


@pytest.fixture
def ops_server():
    server = MockOpsServer()
    try:
        yield server
    finally:
        server.close()


class EnvBuilder:
    def __init__(self, tmp_path: Path, server: MockOpsServer):
        self.root = tmp_path
        self.server = server
        self.data_dir = tmp_path / "data"
        self.data_dir.mkdir()
        self.run_dir = tmp_path / "run"
        self.run_dir.mkdir()
        self.backup_dir = tmp_path / "backups"
        self.backup_dir.mkdir()
        self.state_dir = tmp_path / "state"
        self.state_dir.mkdir()
        self.db_path = self.data_dir / "pocket48.sqlite3"
        Database(self.db_path).initialize()
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                """INSERT OR REPLACE INTO mobile_budget
                (id,currency,limit_micros,spent_micros,reserved_micros,unknown_micros,
                 guard_state,pricing_version,updated_ms)
                VALUES(1,'CNY',5000000,0,0,0,'ok','cn-2026-12',?)""",
                (T0,),
            )
            connection.commit()
        finally:
            connection.close()
        self.systemd_state = tmp_path / "systemd-state"
        self.systemd_state.write_text("active\n", encoding="utf-8")
        self.api_state = tmp_path / "api-state"
        self.api_state.write_text("active\n", encoding="utf-8")
        self.fake_systemctl = tmp_path / "systemctl"
        self.fake_systemctl.write_text(
            "#!/bin/sh\n"
            "case \"$*\" in\n"
            "  *pocket48-mobile-api.service*)\n"
            f"    cat '{self.api_state}' ;;\n"
            "  *)\n"
            f"    cat '{self.systemd_state}' ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        self.fake_systemctl.chmod(0o755)
        self.now = T0
        self.write_heartbeat(T0)
        (self.run_dir / "worker-ready").write_text("/opt/release", encoding="utf-8")
        self.write_backup(T0)
        self.env = {
            "OPS_HEALTH_URL": f"{server.base_url}/healthz",
            "OPS_METRICS_URL": "",
            "OPS_EXPECTED_RELEASE": RELEASE,
            "OPS_DATABASE_PATH": str(self.db_path),
            "OPS_BACKUP_DIR": str(self.backup_dir),
            "OPS_MAINTENANCE_DIR": str(self.run_dir),
            "OPS_MAINTENANCE_FILE": str(self.run_dir / "ops-maintenance"),
            "OPS_WORKER_READY_FILE": str(self.run_dir / "worker-ready"),
            "OPS_WORKER_HEARTBEAT_FILE": str(self.run_dir / "worker-heartbeat"),
            "OPS_MOBILE_WORKER_READY_FILE": str(
                self.run_dir / "mobile-worker-ready"
            ),
            "OPS_MOBILE_WORKER_HEARTBEAT_FILE": str(
                self.run_dir / "mobile-worker-heartbeat"
            ),
            "OPS_SYSTEMCTL_BIN": str(self.fake_systemctl),
            "OPS_STATE_DIR": str(self.state_dir),
            "OPS_ALERT_WEBHOOK_URL": f"{server.base_url}/alert",
            "OPS_ALERT_WEBHOOK_TOKEN": "receiver-secret-token",
            "OPS_ALERT_OWNER": "ops-owner-test",
            "OPS_DISK_USAGE_THRESHOLD_PERCENT": "99.99",
            "OPS_DISK_MIN_FREE_BYTES": "1",
            "OPS_HTTP_TIMEOUT_SECONDS": "1",
            "OPS_WORKER_HEARTBEAT_STALE_SECONDS": "999999",
        }

    def config(self, **overrides) -> OpsConfig:
        env = dict(self.env)
        env.update({key: str(value) for key, value in overrides.items()})
        return load_config(env)

    def monitor(self, **overrides) -> OpsMonitor:
        return OpsMonitor(self.config(**overrides), clock_ms=lambda: self.now)

    def write_heartbeat(self, updated_ms: int, mobile: bool = False) -> None:
        name = "mobile-worker-heartbeat" if mobile else "worker-heartbeat"
        (self.run_dir / name).write_text(
            json.dumps({"updated_ms": updated_ms, "pid": 1234}),
            encoding="utf-8",
        )

    def write_backup(
        self, finished_ms: int, *, size: int = 32, filename: str | None = None
    ) -> Path:
        name = filename or "pocket48-20261222T000000Z.sqlite3"
        path = self.backup_dir / name
        data = b"b" * size
        path.write_bytes(data)
        marker = {
            "finished_ms": finished_ms,
            "filename": name,
            "size_bytes": size,
            "sha256": hashlib.sha256(data).hexdigest(),
            "integrity": "ok",
        }
        (self.backup_dir / "last-success.json").write_text(
            json.dumps(marker), encoding="utf-8"
        )
        return path

    def clear_state(self) -> None:
        (self.state_dir / "state.json").unlink(missing_ok=True)

    def state(self) -> dict:
        return json.loads(
            (self.state_dir / "state.json").read_text(encoding="utf-8")
        )


def seed_jobs(env: EnvBuilder, count: int, status: str = "queued") -> None:
    connection = sqlite3.connect(env.db_path)
    try:
        for index in range(count):
            connection.execute(
                """INSERT INTO jobs(id,source_url,live_id,status,stage,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?)""",
                (
                    f"job{index}",
                    "https://example.invalid/secret?token=user-secret",
                    f"live{index}",
                    status,
                    "queued",
                    "2027-01-15T07:00:00+00:00",
                    "2027-01-15T07:00:00+00:00",
                ),
            )
        connection.commit()
    finally:
        connection.close()


def seed_budget(
    env: EnvBuilder,
    *,
    limit: int = 5_000_000,
    spent: int = 0,
    reserved: int = 0,
    unknown: int = 0,
    guard: str = "ok",
    calls: list[tuple[str, int, int | None]] | None = None,
    updated_ms: int = T0,
) -> None:
    connection = sqlite3.connect(env.db_path)
    try:
        calls = calls or []
        connection.execute(
            """INSERT OR REPLACE INTO mobile_budget
            (id,currency,limit_micros,spent_micros,reserved_micros,unknown_micros,
             guard_state,pricing_version,updated_ms)
            VALUES(1,'CNY',?,?,?,?,?,'cn-2026-12',?)""",
            (limit, spent, reserved, unknown, guard, updated_ms),
        )
        connection.execute("DELETE FROM mobile_budget_calls")
        for index, (state, amount, actual) in enumerate(calls):
            connection.execute(
                """INSERT INTO mobile_budget_calls
                (job_id,stage,call_key,state,reserved_micros,actual_micros,currency,
                 pricing_version,created_ms,updated_ms)
                VALUES('job_1','summary',?,?,?,?,'CNY','cn-2026-12',?,?)""",
                (
                    f"call-{index}",
                    state,
                    amount,
                    actual,
                    updated_ms,
                    updated_ms,
                ),
            )
        connection.commit()
    finally:
        connection.close()


def test_healthy_idle_run_emits_no_alerts(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    summary = env.monitor().run_once()
    assert summary["active"] == {}
    assert summary["delivered"] == 0
    assert ops_server.events() == []
    assert env.state()["last_run_ms"] == T0


def test_api_unavailable_dedup_recovery_and_timeout(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    ops_server.health_status = 503
    ops_server.health_payload = {"error": "down"}
    summary = env.monitor().run_once()
    assert summary["active"] == {"api_unavailable": "P0"}
    assert summary["delivered"] == 1
    assert ops_server.events() == [("firing", "api_unavailable", "P0")]
    payload = ops_server.payloads()[0]
    assert payload["owner"] == "ops-owner-test"
    assert "runbook" in payload

    env.now = T0 + 60_000
    summary = env.monitor().run_once()
    assert summary["active"] == {"api_unavailable": "P0"}
    assert summary["delivered"] == 0
    assert ops_server.events() == [("firing", "api_unavailable", "P0")]

    env.now = T0 + 120_000
    ops_server.health_status = 200
    ops_server.health_payload = {
        "status": "ok",
        "release": RELEASE,
        "worker_enabled": False,
        "missing_configuration": [],
    }
    summary = env.monitor().run_once()
    assert summary["active"] == {}
    assert summary["recoveries"] == ["api_unavailable"]
    assert ops_server.events()[-1] == (
        "recovery",
        "api_unavailable",
        "P0",
    )
    assert len(ops_server.events()) == 2

    # A later healthy run does not resend the recovery.
    env.now = T0 + 180_000
    env.monitor().run_once()
    assert len(ops_server.events()) == 2

    # Timeout is classified without leaking the URL.
    ops_server.health_delay = 0.5
    env.now = T0 + 240_000
    env.monitor(OPS_HTTP_TIMEOUT_SECONDS="0.2").run_once()
    timeout_payload = ops_server.payloads()[-1]
    assert timeout_payload["key"] == "api_unavailable"
    assert "reason=timeout" in timeout_payload["message"]
    assert "http://" not in timeout_payload["message"]


def test_api_tls_certificate_error_is_classified(ops_server, tmp_path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl is required for local TLS test")
    env = EnvBuilder(tmp_path, ops_server)
    cert = tmp_path / "server.crt"
    key = tmp_path / "server.key"
    generated = subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if generated.returncode != 0:
        pytest.skip("openssl certificate generation failed")

    class TlsHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = json.dumps(
                {
                    "status": "ok",
                    "release": RELEASE,
                    "worker_enabled": False,
                    "missing_configuration": [],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), TlsHandler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=str(cert), keyfile=str(key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        env.now = T0
        env.monitor(
            OPS_HEALTH_URL=f"https://127.0.0.1:{port}/healthz"
        ).run_once()
        payloads = ops_server.payloads()
        api_payloads = [p for p in payloads if p["key"] == "api_unavailable"]
        assert api_payloads
        assert "reason=tls_error" in api_payloads[-1]["message"]
        assert any(p["key"] == "tls_cert_invalid" for p in payloads)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_api_version_mismatch_and_active_slot_release(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    slots = tmp_path / "slots"
    release_dir = tmp_path / "releases" / RELEASE
    release_dir.mkdir(parents=True)
    slots.mkdir()
    (slots / "blue").symlink_to(release_dir)
    active_slot = tmp_path / "active-slot"
    active_slot.write_text("blue\n", encoding="utf-8")
    config = env.config(
        OPS_EXPECTED_RELEASE="",
        OPS_ACTIVE_SLOT_FILE=str(active_slot),
        OPS_SLOTS_DIR=str(slots),
    )
    summary = OpsMonitor(config, clock_ms=lambda: T0).run_once()
    assert summary["active"] == {}

    ops_server.health_payload["release"] = "b" * 40
    env.now = T0 + 60_000
    summary = OpsMonitor(config, clock_ms=lambda: env.now).run_once()
    assert summary["active"] == {"api_version_mismatch": "P1"}
    assert ops_server.events()[-1] == (
        "firing",
        "api_version_mismatch",
        "P1",
    )


def test_worker_states_idle_maintenance_stopped_and_stale(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    # Active shutdown/maintenance suppresses worker alerts without recovery.
    env.systemd_state.write_text("inactive\n", encoding="utf-8")
    (env.run_dir / "worker-ready").unlink()
    (env.run_dir / "worker-heartbeat").unlink()
    (env.run_dir / "worker-maintenance").write_text("", encoding="utf-8")
    summary = env.monitor().run_once()
    assert summary["active"] == {}
    assert ops_server.events() == []
    assert "worker_unhealthy" in summary["suppressed"]
    assert "queue_backlog" in summary["suppressed"]

    # Process lost without maintenance is an alert.
    (env.run_dir / "worker-maintenance").unlink()
    env.now = T0 + 60_000
    summary = env.monitor().run_once()
    assert summary["active"] == {"worker_unhealthy": "P1"}
    payload = ops_server.payloads()[-1]
    assert "reason=process_lost" in payload["message"]

    # Starting maintenance while firing suppresses recovery until it clears.
    (env.run_dir / "worker-maintenance").write_text("", encoding="utf-8")
    env.now = T0 + 120_000
    summary = env.monitor().run_once()
    assert summary["active"] == {}
    assert len(ops_server.events()) == 1

    # Returning to a healthy active worker resolves the firing alert.
    (env.run_dir / "worker-maintenance").unlink()
    env.systemd_state.write_text("active\n", encoding="utf-8")
    (env.run_dir / "worker-ready").write_text("/opt/release", encoding="utf-8")
    env.write_heartbeat(env.now)
    env.now = T0 + 180_000
    summary = env.monitor().run_once()
    assert summary["recoveries"] == ["worker_unhealthy"]
    assert ops_server.events()[-1][0] == "recovery"

    # Stale heartbeat while systemd is active indicates a hung/lost worker.
    env.write_heartbeat(env.now - 301_000)
    env.now = T0 + 240_000
    summary = env.monitor(
        OPS_WORKER_HEARTBEAT_STALE_SECONDS="120"
    ).run_once()
    assert summary["active"] == {"worker_heartbeat_stale": "P1"}

    # Fresh heartbeat with empty queue is normal idle.
    env.write_heartbeat(env.now)
    env.now = T0 + 300_000
    summary = env.monitor(
        OPS_WORKER_HEARTBEAT_STALE_SECONDS="120"
    ).run_once()
    assert summary["active"] == {}
    assert summary["recoveries"] == ["worker_heartbeat_stale"]


def test_queue_backlog_alert_and_recovery(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    # Seed 25 queued jobs relative to the mocked clock; oldest wait > threshold.
    connection = sqlite3.connect(env.db_path)
    try:
        for index in range(25):
            connection.execute(
                """INSERT INTO jobs(id,source_url,live_id,status,stage,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?)""",
                (
                    f"queued{index}",
                    "https://example.invalid/secret?token=user-secret",
                    f"liveq{index}",
                    "queued",
                    "queued",
                    "2027-01-15T07:00:00+00:00",
                    "2027-01-15T07:00:00+00:00",
                ),
            )
        connection.commit()
    finally:
        connection.close()
    summary = env.monitor().run_once()
    assert summary["active"] == {"queue_backlog": "P1"}
    payload = ops_server.payloads()[-1]
    assert "queued=25" in payload["message"]
    assert "user-secret" not in payload["message"]
    encoded = json.dumps(payload, ensure_ascii=False)
    assert "user-secret" not in encoded
    state_text = (env.state_dir / "state.json").read_text(encoding="utf-8")
    assert "user-secret" not in state_text

    connection = sqlite3.connect(env.db_path)
    try:
        connection.execute("UPDATE jobs SET status='completed'")
        connection.commit()
    finally:
        connection.close()
    env.now = T0 + 60_000
    summary = env.monitor().run_once()
    assert summary["active"] == {}
    assert summary["recoveries"] == ["queue_backlog"]
    assert ops_server.events()[-1] == ("recovery", "queue_backlog", "P1")


def test_backup_stale_invalid_and_recovery(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    env.write_backup(T0 - 30 * 3_600_000)
    summary = env.monitor().run_once()
    assert summary["active"] == {"backup_stale": "P1"}
    assert "age_hours=" in ops_server.payloads()[-1]["message"]

    env.write_backup(T0)
    env.now = T0 + 60_000
    summary = env.monitor().run_once()
    assert summary["active"] == {}
    assert summary["recoveries"] == ["backup_stale"]

    # Corrupt marker -> invalid backup.
    marker = env.backup_dir / "last-success.json"
    marker.write_text('{"finished_ms": 1}', encoding="utf-8")
    env.now = T0 + 120_000
    summary = env.monitor().run_once()
    assert summary["active"] == {"backup_invalid": "P1"}

    # Empty backup file without marker -> invalid.
    env.clear_state()
    for item in env.backup_dir.iterdir():
        item.unlink()
    (env.backup_dir / "pocket48-20261222T010000Z.sqlite3").write_bytes(b"")
    env.now = T0 + 180_000
    summary = env.monitor().run_once()
    assert summary["active"] == {"backup_invalid": "P1"}


def test_budget_unknown_guard_usage_and_spend_alerts(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    seed_budget(
        env,
        spent=6_000_000,
        unknown=100_000,
        reserved=0,
        guard="fail_closed",
        calls=[
            ("settled", 6_000_000, 6_000_000),
            ("unknown", 100_000, None),
        ],
        updated_ms=T0,
    )
    summary = env.monitor().run_once()
    assert summary["active"] == {
        "budget_guard": "P1",
        "budget_unknown_calls": "P1",
        "budget_usage_high": "P1",
        "budget_spend_anomaly": "P1",
    }
    keys = {event[1] for event in ops_server.events()}
    assert keys == {
        "budget_guard",
        "budget_unknown_calls",
        "budget_usage_high",
        "budget_spend_anomaly",
    }

    # Only settled cost remains (no unknown, guard ok, below usage threshold).
    seed_budget(
        env,
        spent=1_000_000,
        calls=[("settled", 1_000_000, 1_000_000)],
        updated_ms=T0,
    )
    env.now = T0 + 60_000
    summary = env.monitor().run_once()
    assert summary["active"] == {}
    assert set(summary["recoveries"]) == {
        "budget_guard",
        "budget_unknown_calls",
        "budget_usage_high",
        "budget_spend_anomaly",
    }


@pytest.mark.parametrize("policy", [
    "MOBILE_AUTHORIZATION_POLICY=g4b-multi-grant-v2",
    "MOBILE_SINGLE_JOB_GATE_ENABLED=false",
])
def test_budget_usage_alert_is_not_cumulative_under_per_job_policy(
    ops_server, tmp_path, policy
):
    env = EnvBuilder(tmp_path, ops_server)
    policy_file = tmp_path / "app.env"
    policy_file.write_text(
        policy + "\n", encoding="utf-8"
    )
    seed_budget(
        env,
        spent=6_000_000,
        reserved=0,
        unknown=0,
        guard="ok",
        calls=[("settled", 6_000_000, 6_000_000)],
        updated_ms=T0,
    )
    summary = env.monitor(OPS_APP_ENV_FILE=str(policy_file)).run_once()
    assert "budget_usage_high" not in summary["active"]
    assert summary["active"] == {"budget_spend_anomaly": "P1"}


def test_monitor_gap_and_corrupt_state(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    env.monitor().run_once()
    env.now = T0 + 600_000
    summary = env.monitor().run_once()
    assert summary["active"] == {"monitor_interrupted": "P1"}
    env.now = T0 + 660_000
    summary = env.monitor().run_once()
    assert summary["active"] == {}
    assert summary["recoveries"] == ["monitor_interrupted"]

    (env.state_dir / "state.json").write_text("{broken", encoding="utf-8")
    env.now = T0 + 720_000
    summary = env.monitor().run_once()
    assert summary["active"] == {"monitor_state_corrupt": "P1"}
    env.now = T0 + 780_000
    summary = env.monitor().run_once()
    assert summary["recoveries"] == ["monitor_state_corrupt"]


def test_alert_delivery_failure_retries_and_dead_letter(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    ops_server.alert_status = 500
    ops_server.health_status = 503
    ops_server.health_payload = {"error": "down"}
    summary = env.monitor(
        OPS_ALERT_RETRY_BASE_SECONDS="60",
        OPS_ALERT_MAX_ATTEMPTS="3",
    ).run_once()
    assert summary["active"] == {"api_unavailable": "P0"}
    assert summary["delivery_failures"] == 1
    assert summary["pending"] == 1
    assert ops_server.events() == []
    state = env.state()
    assert state["pending_notifications"][0]["attempts"] == 1
    assert state["pending_notifications"][0]["last_error"] == "http_status_500"

    # Before retry delay expires, no duplicate attempt is made.
    env.now = T0 + 30_000
    summary = env.monitor(
        OPS_ALERT_RETRY_BASE_SECONDS="60",
        OPS_ALERT_MAX_ATTEMPTS="3",
    ).run_once()
    assert summary["delivery_failures"] == 0
    assert summary["pending"] == 1

    # Receiver recovers; pending alert is delivered once.
    ops_server.alert_status = 200
    env.now = T0 + 61_000
    summary = env.monitor(
        OPS_ALERT_RETRY_BASE_SECONDS="60",
        OPS_ALERT_MAX_ATTEMPTS="3",
    ).run_once()
    assert summary["delivered"] == 1
    assert summary["pending"] == 0
    assert ops_server.events() == [("firing", "api_unavailable", "P0")]

    # A second scenario reaches max attempts and records a dead letter.
    env.clear_state()
    ops_server.alert_status = 500
    ops_server.alerts.clear()
    env.now = T0 + 600_000
    env.monitor(
        OPS_ALERT_RETRY_BASE_SECONDS="1",
        OPS_ALERT_MAX_ATTEMPTS="2",
    ).run_once()
    env.now = T0 + 603_000
    summary = env.monitor(
        OPS_ALERT_RETRY_BASE_SECONDS="1",
        OPS_ALERT_MAX_ATTEMPTS="2",
    ).run_once()
    assert summary["dead_letters"] == 1
    state = env.state()
    assert len(state["dead_letters"]) == 1
    assert state["dead_letters"][0]["key"] == "api_unavailable"
    assert state["dead_letters"][0]["last_error"] == "http_status_500"
    assert ops_server.events() == []


def test_metrics_window_error_rate_latency_and_recovery(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    started_ms = T0 - 1_000_000
    baseline = {
        "started_at_ms": started_ms,
        "requests_total": 100,
        "status_classes": {"2xx": 100, "3xx": 0, "4xx": 0, "5xx": 0, "other": 0},
        "latency_buckets": {
            "50": 100, "100": 0, "250": 0, "500": 0, "1000": 0,
            "2000": 0, "5000": 0, "+Inf": 0,
        },
    }
    ops_server.metrics_payload = baseline
    env.now = T0 - 300_000
    summary = env.monitor(
        OPS_METRICS_URL=f"{ops_server.base_url}/metrics",
        OPS_METRICS_TOKEN="metrics-secret-token",
        OPS_API_MIN_REQUESTS="20",
        OPS_MONITOR_MAX_GAP_SECONDS="999999",
    ).run_once()
    assert summary["active"] == {}

    current = {
        "started_at_ms": started_ms,
        "requests_total": 200,
        "status_classes": {"2xx": 160, "3xx": 0, "4xx": 30, "5xx": 10, "other": 0},
        "latency_buckets": {
            "50": 100, "100": 0, "250": 0, "500": 0, "1000": 0,
            "2000": 0, "5000": 10, "+Inf": 90,
        },
    }
    ops_server.metrics_payload = current
    env.now = T0
    summary = env.monitor(
        OPS_METRICS_URL=f"{ops_server.base_url}/metrics",
        OPS_METRICS_TOKEN="metrics-secret-token",
        OPS_API_MIN_REQUESTS="20",
        OPS_MONITOR_MAX_GAP_SECONDS="999999",
    ).run_once()
    assert summary["active"] == {
        "api_5xx_rate_high": "P0",
        "api_4xx_rate_high": "P2",
        "api_p95_latency_high": "P1",
    }
    payload_text = json.dumps(ops_server.payloads(), ensure_ascii=False)
    assert "metrics-secret-token" not in payload_text
    assert "receiver-secret-token" not in payload_text

    # Simulated process restart resets counters; alerts recover and secrets stay out.
    ops_server.metrics_payload = {
        "started_at_ms": T0 + 60_000,
        "requests_total": 10,
        "status_classes": {"2xx": 10, "3xx": 0, "4xx": 0, "5xx": 0, "other": 0},
        "latency_buckets": {
            "50": 10, "100": 0, "250": 0, "500": 0, "1000": 0,
            "2000": 0, "5000": 0, "+Inf": 0,
        },
    }
    env.now = T0 + 60_000
    summary = env.monitor(
        OPS_METRICS_URL=f"{ops_server.base_url}/metrics",
        OPS_METRICS_TOKEN="metrics-secret-token",
        OPS_MONITOR_MAX_GAP_SECONDS="999999",
    ).run_once()
    assert summary["active"] == {}
    assert set(summary["recoveries"]) == {
        "api_5xx_rate_high",
        "api_4xx_rate_high",
        "api_p95_latency_high",
    }
    state_text = (env.state_dir / "state.json").read_text(encoding="utf-8")
    assert "metrics-secret-token" not in state_text
    assert "receiver-secret-token" not in state_text


def test_metrics_endpoint_unavailable_alerts(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    ops_server.metrics_status = 404
    ops_server.metrics_payload = {"error": "not_found"}
    summary = env.monitor(
        OPS_METRICS_URL=f"{ops_server.base_url}/metrics",
        OPS_METRICS_TOKEN="metrics-secret-token",
    ).run_once()
    assert summary["active"] == {"api_metrics_unavailable": "P1"}
    payload = ops_server.payloads()[-1]
    assert "reason=http_error:404" in payload["message"]
    assert "metrics-secret-token" not in json.dumps(payload)


def test_disk_space_low_alert(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    summary = env.monitor(
        OPS_DISK_USAGE_THRESHOLD_PERCENT="0.0001",
        OPS_DISK_MIN_FREE_BYTES="1",
    ).run_once()
    assert summary["active"] == {"disk_space_low": "P1"}


@pytest.mark.asyncio
async def test_worker_heartbeat_loop_writes_and_cleans_up(tmp_path):
    heartbeat = tmp_path / "worker-heartbeat"
    stop_event = asyncio.Event()
    task = asyncio.create_task(
        worker_cli._heartbeat_loop(
            heartbeat, "/opt/release", stop_event, interval=0.05
        )
    )
    try:
        for _ in range(50):
            if heartbeat.exists():
                break
            await asyncio.sleep(0.02)
        assert heartbeat.exists()
        payload = json.loads(heartbeat.read_text(encoding="utf-8"))
        assert isinstance(payload["updated_ms"], int)
        assert payload["pid"] == os.getpid()
        assert payload["workspace"] == "/opt/release"
    finally:
        stop_event.set()
        await asyncio.wait_for(task, 2)
    assert not heartbeat.exists()


def test_memory_pressure_oom_and_process_memory_alerts(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    meminfo = tmp_path / "meminfo"
    vmstat = tmp_path / "vmstat"
    proc_root = tmp_path / "proc"
    (proc_root / "111").mkdir(parents=True)
    (proc_root / "111" / "status").write_text("VmRSS: 10000 kB\n", encoding="utf-8")
    (proc_root / "222").mkdir(parents=True)
    (proc_root / "222" / "status").write_text("VmRSS: 2000 kB\n", encoding="utf-8")
    meminfo.write_text("MemAvailable: 5000 kB\n", encoding="utf-8")
    vmstat.write_text("oom_kill 0\n", encoding="utf-8")
    env.fake_systemctl.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  *pocket48-mobile-api.service*)\n"
        "    printf 'LoadState=loaded\\nActiveState=active\\nSubState=running\\nMainPID=111\\n' ;;\n"
        "  *pocket48-mobile-worker.service*)\n"
        "    printf 'LoadState=loaded\\nActiveState=active\\nSubState=running\\nMainPID=222\\n' ;;\n"
        "  *) printf 'active\\n' ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    env.fake_systemctl.chmod(0o755)
    overrides = dict(
        OPS_MEMINFO_PATH=str(meminfo),
        OPS_VMSTAT_PATH=str(vmstat),
        OPS_PROC_ROOT=str(proc_root),
        OPS_MEMORY_MIN_AVAILABLE_BYTES="10485760",
        OPS_MEMORY_LOW_CONSECUTIVE="3",
        OPS_API_MEMORY_MAX_BYTES="1024",
        OPS_WORKER_MEMORY_MAX_BYTES="104857600",
    )
    summary = env.monitor(**overrides).run_once()
    assert "api_memory_high" in summary["active"]
    assert "worker_memory_high" not in summary["active"]
    assert "memory_pressure_low" not in summary["active"]
    env.now += 60_000
    summary = env.monitor(**overrides).run_once()
    assert "memory_pressure_low" not in summary["active"]
    env.now += 60_000
    summary = env.monitor(**overrides).run_once()
    assert "memory_pressure_low" in summary["active"]
    assert "oom_kill_detected" not in summary["active"]

    vmstat.write_text("oom_kill 1\n", encoding="utf-8")
    env.now += 60_000
    summary = env.monitor(**overrides).run_once()
    assert "oom_kill_detected" in summary["active"]
    meminfo.write_text("MemAvailable: 2000000 kB\n", encoding="utf-8")
    env.now += 60_000
    summary = env.monitor(**overrides).run_once()
    assert "memory_pressure_low" not in summary["active"]
    assert "memory_pressure_low" in summary["recoveries"]


def _make_cert(tmp_path: Path, days: int, cn: str = "localhost") -> Path:
    if shutil.which("openssl") is None:
        pytest.skip("openssl required")
    cert = tmp_path / f"cert-{days}-{cn}.pem"
    key = tmp_path / f"key-{days}-{cn}.pem"
    result = subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", str(days),
            "-subj", f"/CN={cn}", "-addext", f"subjectAltName=DNS:{cn}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip("openssl failed")
    return cert


def test_certificate_expiry_graded_alerts_and_hostname_mismatch(
    ops_server, tmp_path
):
    now_real = time.time_ns() // 1_000_000
    env = EnvBuilder(tmp_path, ops_server)
    env.now = now_real
    env.write_backup(now_real)
    env.write_heartbeat(now_real)
    certs = {days: _make_cert(tmp_path, days) for days in (5, 12, 20, 60)}
    expected = {
        5: {"tls_cert_expiry_30", "tls_cert_expiry_14", "tls_cert_expiry_7"},
        12: {"tls_cert_expiry_30", "tls_cert_expiry_14"},
        20: {"tls_cert_expiry_30"},
        60: set(),
    }
    for days, cert in certs.items():
        env.clear_state()
        summary = env.monitor(
            OPS_TLS_CERT_PATH=str(cert),
            OPS_TLS_HOSTNAME="localhost",
        ).run_once()
        cert_keys = {
            key for key in summary["active"] if key.startswith("tls_cert")
        }
        assert cert_keys == expected[days], days

    mismatch = _make_cert(tmp_path, 60, cn="other.example")
    env.clear_state()
    summary = env.monitor(
        OPS_TLS_CERT_PATH=str(mismatch),
        OPS_TLS_HOSTNAME="localhost",
    ).run_once()
    assert "tls_cert_invalid" in summary["active"]


def test_backup_sha_recheck_interval_and_tamper_detection(
    ops_server, tmp_path
):
    env = EnvBuilder(tmp_path, ops_server)
    overrides = dict(OPS_BACKUP_HASH_VERIFY_INTERVAL_SECONDS="120")
    summary = env.monitor(**overrides).run_once()
    assert summary["backup_hash_bytes"] == 32
    assert summary["active"] == {}
    state = env.state()
    first_verified = state["backup_hash_check"]["last_verified_ms"]
    assert first_verified == T0

    env.now = T0 + 60_000
    summary = env.monitor(**overrides).run_once()
    assert summary["backup_hash_bytes"] == 0
    assert env.state()["backup_hash_check"]["last_verified_ms"] == first_verified

    env.now = T0 + 180_000
    summary = env.monitor(**overrides).run_once()
    assert summary["backup_hash_bytes"] == 32
    assert env.state()["backup_hash_check"]["last_verified_ms"] == env.now

    backup_file = env.backup_dir / "pocket48-20261222T000000Z.sqlite3"
    backup_file.write_bytes(b"c" * 32)
    env.now += 180_000
    summary = env.monitor(**overrides).run_once()
    assert summary["active"] == {"backup_invalid": "P1"}
    assert "reason=hash_mismatch" in ops_server.payloads()[-1]["message"]
    assert env.state()["backup_hash_check"]["last_verified_ms"] == T0 + 180_000

    env.write_backup(env.now)
    env.now += 60_000
    summary = env.monitor(**overrides).run_once()
    assert summary["active"] == {}
    assert "backup_invalid" in summary["recoveries"]


def test_deadman_script_detects_stale_monitor_dedups_recovers_and_ping(
    ops_server, tmp_path
):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monitor_state = state_dir / "state.json"
    now_real = time.time_ns() // 1_000_000
    monitor_state.write_text(
        json.dumps({"last_success_ms": now_real - 1_000_000}), encoding="utf-8"
    )
    base_env = {
        **os.environ,
        "OPS_STATE_DIR": str(state_dir),
        "OPS_MONITOR_STATE_FILE": str(monitor_state),
        "OPS_DEADMAN_STATE_FILE": str(state_dir / "deadman.json"),
        "OPS_MONITOR_STALE_SECONDS": "300",
        "OPS_ALERT_WEBHOOK_URL": f"{ops_server.base_url}/alert",
        "OPS_ALERT_WEBHOOK_TOKEN": "deadman-token-secret",
    }
    script = ROOT / "scripts" / "ops_deadman.py"

    def run(env_overrides=None):
        result = subprocess.run(
            [sys.executable, str(script), "--print-summary"],
            capture_output=True,
            text=True,
            env={**base_env, **(env_overrides or {})},
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    first = run()
    assert first["stale"] is True
    assert first["delivered"] == 1
    assert first["external_watchdog"] == "not_configured_pending_authorization"
    assert ops_server.events() == [("firing", "monitor_stopped", "P1")]
    second = run()
    assert second["stale"] is True
    assert second["delivered"] == 0
    assert len(ops_server.events()) == 1

    monitor_state.write_text(
        json.dumps({"last_success_ms": time.time_ns() // 1_000_000}),
        encoding="utf-8",
    )
    third = run()
    assert third["stale"] is False
    assert third["delivered"] == 1
    assert ops_server.events()[-1] == ("recovery", "monitor_stopped", "P1")

    pinged = run(
        {
            "OPS_EXTERNAL_WATCHDOG_PING_URL": f"{ops_server.base_url}/healthz",
            "OPS_EXTERNAL_WATCHDOG_TOKEN": "external-secret-token",
        }
    )
    assert pinged["external_watchdog"] == "configured"
    assert pinged["external_watchdog_ping"] == "ok"
    summary_text = json.dumps(pinged)
    assert "deadman-token-secret" not in summary_text
    assert "external-secret-token" not in summary_text


def test_monitor_performance_summary_fields(ops_server, tmp_path):
    env = EnvBuilder(tmp_path, ops_server)
    summary = env.monitor().run_once()
    assert summary["duration_ms"] >= 0
    assert summary["db_query_ms"] >= 0
    assert summary["network_requests"] >= 1
    assert summary["backup_hash_bytes"] == 32
    assert summary["state_bytes"] > 0
    assert env.state()["last_success_ms"] == T0
