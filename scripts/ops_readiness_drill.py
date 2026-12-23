#!/usr/bin/env python3
"""Repeatable isolated RELEASE-03 drill (no production access, no paid calls).

Runs three suites in a temporary directory and prints a sanitized JSON report:
1. Monitoring/alerting fault injection with a local mock receiver.
2. Backup/restore drill on a latest-migration SQLite database with WAL data.
3. Rollback drill: old/new release health checks, startup on restored data,
   single-worker lock and frozen-calling budget recovery.
"""

from __future__ import annotations

import argparse
import contextlib
import grp
import hashlib
import json
import os
import pwd
import resource
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from pocket48_summarizer import alert_notify, ops_monitor, ops_preflight  # noqa: E402
from pocket48_summarizer.config import Settings  # noqa: E402
from pocket48_summarizer.db import Database  # noqa: E402
from pocket48_summarizer.mobile import budget  # noqa: E402
from pocket48_summarizer.mobile.worker import MobileWorker  # noqa: E402
import ops_restore  # noqa: E402

MIGRATIONS = ROOT / "src" / "pocket48_summarizer" / "migrations"
RELEASE = "a" * 40
ISOLATED_ROOT_PLACEHOLDER = "<isolated-root>"
ISOLATED_TRAVERSABLE_DIR_MODE = 0o711


def _prepare_traversable_directory(path: Path) -> Path:
    """Create a directory the service account can traverse but not enumerate.

    ``0o711`` allows execute/traverse for other users while withholding read
    (listing) access, matching the isolated restore permission contract.
    """
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(ISOLATED_TRAVERSABLE_DIR_MODE)
    return path


@contextlib.contextmanager
def _isolated_drill_root():
    """Yield the drill root with traversal-only permissions and clean up."""
    with tempfile.TemporaryDirectory(prefix="p48-release03-drill-") as raw:
        root = Path(raw)
        _prepare_traversable_directory(root)
        yield root


def _service_identity() -> tuple[int | None, int | None]:
    """Resolve the service account the same way install_mobile_ops.py does."""
    user = os.environ.get("POCKET48_SERVICE_USER", "pocket48")
    group = os.environ.get("POCKET48_SERVICE_GROUP", "pocket48")
    try:
        return pwd.getpwnam(user).pw_uid, grp.getgrnam(group).gr_gid
    except KeyError:
        return None, None


def _unresolved_isolated_identity() -> str:
    """Pick an account name that cannot resolve in the current namespace."""
    index = 0
    while True:
        suffix = "" if index == 0 else f"-{index}"
        candidate = f"pocket48-drill-isolated{suffix}"
        exists = False
        try:
            pwd.getpwnam(candidate)
            exists = True
        except KeyError:
            pass
        try:
            grp.getgrnam(candidate)
            exists = True
        except KeyError:
            pass
        if not exists:
            return candidate
        index += 1


def _installer_identity_args() -> list[str]:
    """Root runs enforce real UID/GID; non-root mapped-root runs isolate.

    The installer only enforces ownership when running as root with a
    resolvable service account. Passing an explicitly unresolved identity on
    non-root hosts keeps the mapped-root drill deterministic even when the
    host itself has a real ``pocket48`` account.
    """
    if os.geteuid() == 0:
        return []
    identity = _unresolved_isolated_identity()
    return ["--service-user", identity, "--service-group", identity]


def _prepare_isolated_env_dir(env_dir: Path) -> None:
    """Create the mapped ENV_DIR with installer-compatible permissions.

    Production requires ``root:<service-group> 0750``. A root drill applies
    that ownership/mode; non-root runs cannot chown to root, so they keep the
    safe mode and use an unresolved isolated identity.
    """
    env_dir.mkdir(parents=True, exist_ok=True)
    service_uid, service_gid = _service_identity()
    if os.geteuid() == 0 and service_uid is not None and service_gid is not None:
        os.chown(env_dir, 0, service_gid)
    env_dir.chmod(0o750)


def _parse_install_output(stdout: str | None) -> tuple[dict, str | None]:
    text = (stdout or "").strip()
    if not text:
        return {}, "empty_stdout"
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return {}, f"invalid_json: {exc.msg}"
    if not isinstance(payload, dict):
        return {}, "non_object_json"
    return payload, None


def _sanitize_install_output(
    text: str | None, roots: tuple[Path, ...]
) -> str:
    sanitized = alert_notify.redact_sensitive_text(text or "")
    replacements = sorted(
        {str(root) for root in roots if str(root)}, key=len, reverse=True
    )
    for root in replacements:
        sanitized = sanitized.replace(root, ISOLATED_ROOT_PLACEHOLDER)
    return sanitized.strip()


def _install_diagnostics(
    result: subprocess.CompletedProcess[str],
    *,
    expected_status: str,
    roots: tuple[Path, ...],
) -> dict:
    payload, parse_error = _parse_install_output(result.stdout)
    return {
        "returncode": result.returncode,
        "expected_status": expected_status,
        "actual_status": payload.get("status"),
        "stdout_json_error": parse_error,
        "ownership_enforced": payload.get("ownership_enforced"),
        "stdout": _sanitize_install_output(result.stdout, roots),
        "stderr": _sanitize_install_output(result.stderr, roots),
    }


def _parse_feishu_alert(body: bytes) -> dict:
    envelope = json.loads(body)
    if envelope.get("msg_type") != "text":
        raise ValueError("unexpected message type")
    fields: dict[str, str] = {}
    for line in envelope["content"]["text"].splitlines():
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
        "text": envelope["content"]["text"],
    }


class MockServer:
    def __init__(self) -> None:
        self.health_status = 200
        self.health_payload = {
            "status": "ok",
            "release": RELEASE,
            "worker_enabled": False,
            "missing_configuration": [],
        }
        self.health_delay = 0.0
        self.metrics_payload = None
        self.alert_status = 200
        self.alerts: list[dict] = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def _send(self, status: int, payload: dict | None) -> None:
                body = (
                    json.dumps(payload, separators=(",", ":")).encode()
                    if payload is not None
                    else b""
                )
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if body:
                        self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    return

            def do_GET(self):  # noqa: N802
                try:
                    if self.path == "/healthz":
                        if outer.health_delay:
                            time.sleep(outer.health_delay)
                        self._send(outer.health_status, outer.health_payload)
                    elif self.path == "/metrics":
                        self._send(200, outer.metrics_payload)
                    else:
                        self._send(404, {"error": "missing"})
                except (BrokenPipeError, ConnectionResetError):
                    return

            def do_POST(self):  # noqa: N802
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(length)
                except (BrokenPipeError, ConnectionResetError):
                    return
                with outer.lock:
                    if outer.alert_status == 200:
                        try:
                            outer.alerts.append(_parse_feishu_alert(body))
                        except (ValueError, KeyError, TypeError):
                            pass
                self._send(outer.alert_status, {"code": 0, "msg": "success"})

            def log_message(self, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def events(self) -> list[tuple[str, str, str]]:
        with self.lock:
            return [
                (item.get("event"), item.get("key"), item.get("severity"))
                for item in self.alerts
            ]


class DrillEnv:
    def __init__(self, root: Path, server: MockServer) -> None:
        self.root = root
        self.server = server
        self.data_dir = root / "data"
        self.run_dir = root / "run"
        self.backup_dir = root / "backups"
        self.state_dir = root / "state"
        for path in (self.data_dir, self.run_dir, self.backup_dir, self.state_dir):
            path.mkdir(parents=True)
        self.db_path = self.data_dir / "pocket48.sqlite3"
        Database(self.db_path).initialize()
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                """INSERT INTO mobile_budget
                (id,currency,limit_micros,spent_micros,reserved_micros,unknown_micros,
                 guard_state,pricing_version,updated_ms)
                VALUES(1,'CNY',5000000,0,0,0,'ok','cn-2026-12',1800000000000)"""
            )
            connection.commit()
        finally:
            connection.close()
        self.now = 1_800_000_000_000
        self.write_heartbeat(self.now)
        (self.run_dir / "worker-ready").write_text("/opt/release", encoding="utf-8")
        self.systemd_state = root / "systemd-state"
        self.systemd_state.write_text("active\n", encoding="utf-8")
        self.systemctl = root / "systemctl"
        self.systemctl.write_text(
            f"#!/bin/sh\ncat '{self.systemd_state}'\n", encoding="utf-8"
        )
        self.systemctl.chmod(0o755)
        self.write_backup(self.now)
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
            "OPS_MOBILE_WORKER_READY_FILE": str(self.run_dir / "mobile-worker-ready"),
            "OPS_MOBILE_WORKER_HEARTBEAT_FILE": str(
                self.run_dir / "mobile-worker-heartbeat"
            ),
            "OPS_SYSTEMCTL_BIN": str(self.systemctl),
            "OPS_STATE_DIR": str(self.state_dir),
            "OPS_ALERT_WEBHOOK_URL": f"{server.base_url}/alert",
            "OPS_ALERT_WEBHOOK_TOKEN": "drill-receiver-token-secret",
            "OPS_ALERT_OWNER": "drill-owner (待所有者确认)",
            "OPS_DISK_USAGE_THRESHOLD_PERCENT": "99.99",
            "OPS_DISK_MIN_FREE_BYTES": "1",
            "OPS_HTTP_TIMEOUT_SECONDS": "1",
            "OPS_WORKER_HEARTBEAT_STALE_SECONDS": "999999",
        }

    def monitor(self, **overrides):
        env = dict(self.env)
        env.update({key: str(value) for key, value in overrides.items()})
        config = ops_monitor.load_config(env)
        return ops_monitor.OpsMonitor(config, clock_ms=lambda: self.now)

    def write_heartbeat(self, updated_ms: int) -> None:
        (self.run_dir / "worker-heartbeat").write_text(
            json.dumps({"updated_ms": updated_ms, "pid": 1}), encoding="utf-8"
        )

    def write_backup(self, finished_ms: int) -> Path:
        import hashlib

        name = "pocket48-20270101T000000Z.sqlite3"
        path = self.backup_dir / name
        data = b"b" * 32
        path.write_bytes(data)
        (self.backup_dir / "last-success.json").write_text(
            json.dumps(
                {
                    "finished_ms": finished_ms,
                    "filename": name,
                    "size_bytes": 32,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "integrity": "ok",
                }
            ),
            encoding="utf-8",
        )
        return path

    def clear_state(self) -> None:
        (self.state_dir / "state.json").unlink(missing_ok=True)


def _run_monitor_scenario(env: DrillEnv, server: MockServer) -> dict:
    scenarios: dict[str, dict] = {}
    started = time.monotonic()

    # 1. Service unavailable: firing -> duplicate suppression -> recovery.
    server.health_status = 503
    server.health_payload = {"error": "down"}
    summary = env.monitor().run_once()
    first = {
        "active": summary["active"],
        "delivered": summary["delivered"],
    }
    env.now += 60_000
    repeat = env.monitor().run_once()
    env.now += 60_000
    server.health_status = 200
    server.health_payload = {
        "status": "ok",
        "release": RELEASE,
        "worker_enabled": False,
        "missing_configuration": [],
    }
    recovered = env.monitor().run_once()
    scenarios["api_unavailable"] = {
        "first_active": first["active"],
        "first_delivered": first["delivered"],
        "duplicate_delivered": repeat["delivered"],
        "recovery_events": recovered["recoveries"],
        "receiver_events": server.events(),
    }

    # 2. Timeout classification.
    env.clear_state()
    server.alerts.clear()
    server.health_delay = 0.4
    env.now += 60_000
    env.monitor(OPS_HTTP_TIMEOUT_SECONDS="0.15").run_once()
    timeout_message = (server.alerts[-1]["message"] if server.alerts else "")
    scenarios["api_timeout"] = {
        "reason_is_timeout": "reason=timeout" in timeout_message,
        "url_leaked": "http://" in timeout_message,
    }
    server.health_delay = 0.0

    # 3. Worker lost -> maintenance suppression -> recovery.
    env.clear_state()
    server.alerts.clear()
    env.systemd_state.write_text("inactive\n", encoding="utf-8")
    (env.run_dir / "worker-ready").unlink()
    (env.run_dir / "worker-heartbeat").unlink()
    env.now += 60_000
    lost = env.monitor().run_once()
    (env.run_dir / "worker-maintenance").write_text("", encoding="utf-8")
    env.now += 60_000
    suppressed = env.monitor().run_once()
    (env.run_dir / "worker-maintenance").unlink()
    env.systemd_state.write_text("active\n", encoding="utf-8")
    (env.run_dir / "worker-ready").write_text("/opt/release", encoding="utf-8")
    env.write_heartbeat(env.now)
    env.now += 60_000
    restored = env.monitor().run_once()
    scenarios["worker_lost_and_maintenance"] = {
        "lost_active": lost["active"],
        "during_maintenance_active": suppressed["active"],
        "suppressed_keys": suppressed["suppressed"],
        "recovered": restored["recoveries"],
    }

    # 4. Queue backlog + recovery.
    env.clear_state()
    server.alerts.clear()
    connection = sqlite3.connect(env.db_path)
    try:
        for index in range(25):
            connection.execute(
                """INSERT INTO jobs(id,source_url,live_id,status,stage,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?)""",
                (
                    f"q{index}",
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
    env.now += 60_000
    backlog = env.monitor().run_once()
    connection = sqlite3.connect(env.db_path)
    try:
        connection.execute("UPDATE jobs SET status='completed'")
        connection.commit()
    finally:
        connection.close()
    env.now += 60_000
    recovered = env.monitor().run_once()
    payload_text = json.dumps(server.alerts, ensure_ascii=False)
    scenarios["queue_backlog"] = {
        "active": backlog["active"],
        "recovered": recovered["recoveries"],
        "user_content_redacted": "user-secret" not in payload_text,
    }

    # 5. Stale backup + recovery.
    env.clear_state()
    server.alerts.clear()
    env.write_backup(env.now - 30 * 3_600_000)
    env.now += 60_000
    stale = env.monitor().run_once()
    env.write_backup(env.now)
    env.now += 60_000
    recovered = env.monitor().run_once()
    scenarios["backup_stale"] = {
        "active": stale["active"],
        "recovered": recovered["recoveries"],
    }

    # 6. Budget unknown / guard / usage + recovery.
    env.clear_state()
    server.alerts.clear()
    connection = sqlite3.connect(env.db_path)
    try:
        connection.execute(
            "UPDATE mobile_budget SET spent_micros=4500000, reserved_micros=0, "
            "unknown_micros=100000, guard_state='fail_closed' WHERE id=1"
        )
        connection.execute(
            """INSERT INTO mobile_budget_calls
            (job_id,stage,call_key,state,reserved_micros,actual_micros,currency,
             pricing_version,created_ms,updated_ms)
            VALUES('job1','summary','c1','settled',4500000,4500000,'CNY','cn-2026-12',?,?)""",
            (env.now, env.now),
        )
        connection.execute(
            """INSERT INTO mobile_budget_calls
            (job_id,stage,call_key,state,reserved_micros,actual_micros,currency,
             pricing_version,created_ms,updated_ms)
            VALUES('job1','summary','c2','unknown',100000,NULL,'CNY','cn-2026-12',?,?)""",
            (env.now, env.now),
        )
        connection.commit()
    finally:
        connection.close()
    env.now += 60_000
    budget_alerts = env.monitor().run_once()
    connection = sqlite3.connect(env.db_path)
    try:
        connection.execute("DELETE FROM mobile_budget_calls")
        connection.execute(
            "UPDATE mobile_budget SET spent_micros=0, reserved_micros=0, "
            "unknown_micros=0, guard_state='ok' WHERE id=1"
        )
        connection.commit()
    finally:
        connection.close()
    env.now += 60_000
    recovered = env.monitor().run_once()
    scenarios["budget"] = {
        "active": budget_alerts["active"],
        "recovered": sorted(recovered["recoveries"]),
        "unknown_alert": "budget_unknown_calls" in budget_alerts["active"],
        "guard_alert": "budget_guard" in budget_alerts["active"],
        "usage_alert": "budget_usage_high" in budget_alerts["active"],
    }

    # 7. Alert receiver outage -> retry -> delivered, no lost alert.
    env.clear_state()
    server.alerts.clear()
    server.alert_status = 500
    server.health_status = 503
    server.health_payload = {"error": "down"}
    env.now += 60_000
    failed = env.monitor(
        OPS_ALERT_RETRY_BASE_SECONDS="60", OPS_ALERT_MAX_ATTEMPTS="3"
    ).run_once()
    server.alert_status = 200
    env.now += 61_000
    retried = env.monitor(
        OPS_ALERT_RETRY_BASE_SECONDS="60", OPS_ALERT_MAX_ATTEMPTS="3"
    ).run_once()
    scenarios["receiver_outage_retry"] = {
        "failed_attempts": failed["delivery_failures"],
        "pending_after_failure": failed["pending"],
        "delivered_after_retry": retried["delivered"],
        "receiver_events": server.events(),
    }
    server.health_status = 200
    server.health_payload = {
        "status": "ok",
        "release": RELEASE,
        "worker_enabled": False,
        "missing_configuration": [],
    }

    # 8. Monitor self-interruption and redaction check.
    env.clear_state()
    server.alerts.clear()
    env.now += 60_000
    env.monitor().run_once()
    env.now += 600_000
    gap = env.monitor().run_once()
    env.now += 60_000
    recovered = env.monitor().run_once()
    all_payloads = json.dumps(server.alerts, ensure_ascii=False)
    state_text = (env.state_dir / "state.json").read_text(encoding="utf-8")
    scenarios["monitor_interruption"] = {
        "active": gap["active"],
        "recovered": recovered["recoveries"],
    }
    scenarios["redaction"] = {
        "receiver_token_in_payloads": "drill-receiver-token-secret" in all_payloads,
        "token_in_state": "drill-receiver-token-secret" in state_text,
    }
    return {
        "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
        "scenarios": scenarios,
    }


def _run_backup_restore_drill(tmp_path: Path) -> dict:
    started = time.monotonic()
    _prepare_traversable_directory(tmp_path)
    data_dir = tmp_path / "backup-drill-data"
    data_dir.mkdir()
    database = data_dir / "pocket48.sqlite3"
    Database(database).initialize()
    settings = Settings(
        _env_file=None,
        data_dir=data_dir,
        maintenance_dir=tmp_path / "backup-drill-run",
        ffmpeg_path=sys.executable,
        enable_worker=False,
    )
    settings.prepare_directories()
    budget.ensure(Database(database), settings, 1)
    writer = Database(database).connect()
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            """INSERT INTO jobs(id,source_url,live_id,status,stage,created_at,updated_at)
            VALUES('pending-job','https://example.invalid/live','live1','queued',
                   'queued','2027-01-01T00:00:00+00:00','2027-01-01T00:00:00+00:00')"""
        )
        writer.commit()
        with writer:
            writer.execute("BEGIN IMMEDIATE")
            budget.reserve(
                writer,
                settings,
                job_id="job1",
                stage="summary",
                call_key="summary:job1:v1:l0:n0:c1",
                cost_micros=2_000,
                now=env_now(),
            )
        wal = Path(str(database) + "-wal")
        wal_present = wal.exists() and wal.stat().st_size > 0
        backup_dir = tmp_path / "backup-drill-backups"
        backup_started = time.monotonic()
        backup_run = subprocess.run(
            ["bash", str(ROOT / "scripts/backup-sqlite.sh")],
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                "POCKET48_DATABASE": str(database),
                "POCKET48_BACKUP_DIR": str(backup_dir),
            },
        )
        backup_duration = round((time.monotonic() - backup_started) * 1000.0, 1)
        marker = json.loads(
            (backup_dir / "last-success.json").read_text(encoding="utf-8")
        )
        backup_file = backup_dir / marker["filename"]
    finally:
        writer.close()

    verify_started = time.monotonic()
    verification = ops_restore.verify_backup(backup_file, MIGRATIONS)
    verify_duration = round((time.monotonic() - verify_started) * 1000.0, 1)
    restored_dir = _prepare_traversable_directory(
        tmp_path / "backup-drill-restore"
    )
    target = restored_dir / "pocket48.sqlite3"
    restore_started = time.monotonic()
    restore_result = ops_restore.restore_backup(
        backup_file,
        target,
        MIGRATIONS,
        isolate=True,
        backup_dir=tmp_path / "backup-drill-preserve",
    )
    restore_duration = round((time.monotonic() - restore_started) * 1000.0, 1)

    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"corrupt")
    corrupt_rejected = False
    try:
        ops_restore.verify_backup(corrupt, MIGRATIONS)
    except ops_restore.VerifyError:
        corrupt_rejected = True
    older_migrations = tmp_path / "older-migrations"
    older_migrations.mkdir()
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        if migration.name < "045":
            shutil.copyfile(migration, older_migrations / migration.name)
    incompatible_rejected = False
    try:
        ops_restore.verify_backup(backup_file, older_migrations)
    except ops_restore.VerifyError:
        incompatible_rejected = True
    failed_target = tmp_path / "failed-target"
    failed_target.mkdir()
    restore_failure_rejected = False
    try:
        ops_restore.restore_backup(
            backup_file, failed_target, MIGRATIONS, replace=True, isolate=True
        )
    except (OSError, ops_restore.VerifyError):
        restore_failure_rejected = True
    connection = sqlite3.connect(target)
    try:
        restored_states = dict(
            connection.execute("SELECT id, status FROM jobs").fetchall()
        )
        restored_migrations = connection.execute(
            "SELECT COUNT(*) FROM schema_migrations"
        ).fetchone()[0]
    finally:
        connection.close()
    return {
        "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
        "backup_script_ok": backup_run.returncode == 0,
        "backup_duration_ms": backup_duration,
        "verify_duration_ms": verify_duration,
        "restore_duration_ms": restore_duration,
        "wal_committed_data_present": wal_present
        and verification["tasks"].get("jobs.queued") == 1,
        "integrity": verification["integrity"],
        "tables": verification["tables"],
        "migrations": verification["migrations"],
        "restored_state_matches": restored_states == {"pending-job": "queued"},
        "restored_migrations": restored_migrations,
        "corrupt_backup_rejected": corrupt_rejected,
        "migration_incompatibility_rejected": incompatible_rejected,
        "restore_failure_rejected": restore_failure_rejected,
        "preserve_dir_present": bool(restore_result.get("preserve_dir")),
        "safety_gate": restore_result.get("safety_gate"),
    }


def env_now() -> int:
    return time.time_ns() // 1_000_000


def _run_rollback_drill(tmp_path: Path) -> dict:
    from fastapi.testclient import TestClient

    from pocket48_summarizer.app import create_app

    started = time.monotonic()
    # Build restored data with a pending job and a stale calling budget call.
    _prepare_traversable_directory(tmp_path)
    data_dir = tmp_path / "rollback-data"
    data_dir.mkdir()
    settings = Settings(
        _env_file=None,
        data_dir=data_dir,
        maintenance_dir=tmp_path / "rollback-run",
        ffmpeg_path=sys.executable,
        enable_worker=False,
    )
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    budget.ensure(database, settings, 1)
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            """INSERT INTO jobs(id,source_url,live_id,status,stage,created_at,updated_at)
            VALUES('pending-job','https://example.invalid/live','live1','queued',
                   'queued','2027-01-01T00:00:00+00:00','2027-01-01T00:00:00+00:00')"""
        )
        connection.commit()
    with database.connect() as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        budget.reserve(
            connection,
            settings,
            job_id="job1",
            stage="summary",
            call_key="summary:job1:v1:l0:n0:c1",
            cost_micros=2_000,
            now=1,
        )
    backup = tmp_path / "rollback-backup.sqlite3"
    with sqlite3.connect(settings.database_path) as connection:
        with sqlite3.connect(backup) as target:
            connection.backup(target)
    restored_dir = _prepare_traversable_directory(
        tmp_path / "rollback-restored"
    )
    restored_db = restored_dir / "pocket48.sqlite3"
    ops_restore.restore_backup(
        backup,
        restored_db,
        MIGRATIONS,
        isolate=True,
        backup_dir=tmp_path / "rollback-preserve",
    )
    restored_database = Database(restored_db)
    budget.recover_after_restart(restored_database, 10)
    first_recovery = budget.snapshot(restored_database)
    budget.recover_after_restart(restored_database, 20)
    second_recovery = budget.snapshot(restored_database)

    # Single-worker flock rejects a second instance in the same maintenance dir.
    lock_settings = Settings(
        _env_file=None,
        data_dir=restored_dir,
        maintenance_dir=tmp_path / "rollback-lock-run",
        ffmpeg_path=sys.executable,
        enable_worker=False,
    )
    lock_settings.prepare_directories()
    first = SimpleNamespace(settings=lock_settings)
    second = SimpleNamespace(settings=lock_settings)
    handle = MobileWorker._acquire_instance_lock(first)
    second_rejected = False
    try:
        try:
            MobileWorker._acquire_instance_lock(second)
        except RuntimeError:
            second_rejected = True
    finally:
        handle.close()

    # New release starts on the restored DB and answers /healthz.
    new_settings = Settings(
        _env_file=None,
        data_dir=restored_dir,
        enable_worker=False,
        enable_clipper=False,
        enable_ai_covers=False,
        app_release="new-release",
        ffmpeg_path=sys.executable,
    )
    new_app = create_app(new_settings)
    with TestClient(new_app) as client:
        new_health = client.get("/healthz")
    new_startup_ok = (
        new_health.status_code == 200
        and new_health.json().get("release") == "new-release"
    )

    # Health-check failure for the new slot keeps the old slot; old slot recovers.
    new_server = MockServer()
    old_server = MockServer()
    try:
        new_server.health_status = 500
        new_server.health_payload = {"error": "new release failed"}
        old_server.health_payload["release"] = "old-release"
        new_port = new_server.base_url.rsplit(":", 1)[1]
        old_port = old_server.base_url.rsplit(":", 1)[1]

        def check_slot(port: str, release: str) -> bool:
            result = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; '
                    'POCKET48_SLOT_HEALTH_PORT="$2" health_check_slot blue "$3"',
                    "bash",
                    str(ROOT / "scripts/deploy-common.sh"),
                    port,
                    release,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            return result.returncode == 0

        new_healthy = check_slot(new_port, "new-release")
        old_healthy = check_slot(old_port, "old-release")
        rollback_choice = "old" if (not new_healthy and old_healthy) else "unexpected"

        old_app = create_app(
            Settings(
                _env_file=None,
                data_dir=restored_dir,
                enable_worker=False,
                enable_clipper=False,
                enable_ai_covers=False,
                app_release="old-release",
                ffmpeg_path=sys.executable,
            )
        )
        with TestClient(old_app) as client:
            old_health = client.get("/healthz")
        restored_health_ok = (
            old_health.status_code == 200
            and old_health.json().get("release") == "old-release"
        )
    finally:
        new_server.close()
        old_server.close()

    with sqlite3.connect(restored_db) as connection:
        pending_after = connection.execute(
            "SELECT status FROM jobs WHERE id='pending-job'"
        ).fetchone()
    return {
        "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
        "new_release_startup_ok": new_startup_ok,
        "new_slot_health_ok": new_healthy,
        "old_slot_health_ok": old_healthy,
        "rollback_choice": rollback_choice,
        "old_release_restored_startup_ok": restored_health_ok,
        "pending_task_preserved": bool(pending_after) and pending_after[0] == "queued",
        "single_worker_second_instance_rejected": second_rejected,
        "calling_budget_after_restart": {
            "reserved_micros": first_recovery["ledger"]["reserved_micros"],
            "unknown_micros": first_recovery["ledger"]["unknown_micros"],
            "states": sorted(call["state"] for call in first_recovery["calls"]),
        },
        "repeat_restart_idempotent": (
            second_recovery["ledger"]["unknown_micros"]
            == first_recovery["ledger"]["unknown_micros"]
            and second_recovery["ledger"]["spent_micros"]
            == first_recovery["ledger"]["spent_micros"]
        ),
        "schema_migrations": 45,
    }


def _write_ops_systemctl(
    path: Path,
    *,
    release: Path,
    api_state: str = "active",
    worker_state: str = "active",
    api_pid: int = 111,
    worker_pid: int = 222,
    exit_code: int = 0,
) -> Path:
    def props(state: str, pid: int, binary: str) -> str:
        if state == "active":
            exec_path = str(release / ".venv" / "bin" / binary)
            return (
                "LoadState=loaded\nActiveState=active\nSubState=running\n"
                f"MainPID={pid}\n"
                f"ExecStart={{ path={exec_path} ; argv[]={exec_path} ; }}\n"
                f"WorkingDirectory={release}\nDropInPaths=\n"
            )
        return (
            "LoadState=loaded\nActiveState=inactive\nSubState=dead\n"
            "MainPID=0\nExecStart=\nWorkingDirectory=\nDropInPaths=\n"
        )

    api = path.with_name(path.name + ".api")
    worker = path.with_name(path.name + ".worker")
    api.write_text(props(api_state, api_pid, "pocket48-summarizer"), encoding="utf-8")
    worker.write_text(props(worker_state, worker_pid, "pocket48-worker"), encoding="utf-8")
    path.write_text(
        "#!/bin/sh\n"
        f"if [ {exit_code} -ne 0 ]; then exit {exit_code}; fi\n"
        'case "$*" in\n'
        f"  *pocket48-mobile-api.service*) cat '{api}' ;;\n"
        f"  *pocket48-mobile-worker.service*) cat '{worker}' ;;\n"
        "  *) printf 'LoadState=loaded\\nActiveState=inactive\\nSubState=dead\\nMainPID=0\\n' ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _make_release(path: Path, binaries=("pocket48-summarizer", "pocket48-worker", "pocket48-ops-monitor")) -> Path:
    (path / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
    for name in binaries:
        binary = path / ".venv" / "bin" / name
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
    (path / "scripts").mkdir(exist_ok=True)
    (path / "scripts" / "ops_deadman.py").write_text("# stub\n", encoding="utf-8")
    migrations = path / "src" / "pocket48_summarizer" / "migrations"
    migrations.mkdir(parents=True, exist_ok=True)
    for migration in MIGRATIONS.glob("*.sql"):
        shutil.copyfile(migration, migrations / migration.name)
    return path


def _run_review_fix_drill(tmp_path: Path) -> dict:
    started = time.monotonic()
    tmp_path.mkdir(parents=True, exist_ok=True)
    now_ms = 1_800_000_000_000
    server = MockServer()
    try:
        root = tmp_path / "mobile"
        release = _make_release(
            root / "opt" / "pocket48-mobile" / "releases" / RELEASE
        )
        data_dir = root / "var" / "lib" / "pocket48-mobile"
        data_dir.mkdir(parents=True)
        db = data_dir / "actual.sqlite3"
        Database(db).initialize()
        with sqlite3.connect(db) as connection:
            connection.execute(
                "INSERT INTO mobile_budget(id,currency,limit_micros,spent_micros,"
                "reserved_micros,unknown_micros,guard_state,pricing_version,updated_ms)"
                " VALUES(1,'CNY',5000000,0,0,0,'ok','cn-2026-12',1)"
            )
            connection.commit()
        app_env = root / "etc" / "pocket48-mobile" / "app.env"
        app_env.parent.mkdir(parents=True)
        app_env.write_text(
            f"DATA_DIR={data_dir}\nDATABASE_NAME=actual.sqlite3\n"
            "MOBILE_ANALYSIS_ENABLED=false\nMOBILE_HIGHLIGHTS_ENABLED=false\n"
            "MOBILE_HIGHLIGHT_REANALYSIS_ENABLED=false\n"
            "MOBILE_UPLOAD_ONLY_ENABLED=true\nMOBILE_SINGLE_JOB_GATE_ENABLED=true\n",
            encoding="utf-8",
        )
        runtime = root / "run" / "pocket48-mobile"
        runtime.mkdir(parents=True)
        (runtime / "mobile-worker-heartbeat").write_text(
            json.dumps({"updated_ms": now_ms, "pid": 1}), encoding="utf-8"
        )
        (runtime / "mobile-worker-ready").write_text(str(release), encoding="utf-8")
        backup_dir = root / "var" / "backups" / "pocket48-mobile"
        backup_dir.mkdir(parents=True)
        backup_data = b"backup-bytes" * 4
        backup_name = "pocket48-20270101T000000Z.sqlite3"
        (backup_dir / backup_name).write_bytes(backup_data)
        backup_marker = {
            "finished_ms": now_ms,
            "filename": backup_name,
            "size_bytes": len(backup_data),
            "sha256": hashlib.sha256(backup_data).hexdigest(),
            "integrity": "ok",
        }
        (backup_dir / "last-success.json").write_text(
            json.dumps(backup_marker), encoding="utf-8"
        )
        meminfo = root / "meminfo"
        meminfo.write_text("MemAvailable: 4000000 kB\n", encoding="utf-8")
        vmstat = root / "vmstat"
        vmstat.write_text("oom_kill 0\n", encoding="utf-8")
        proc_root = root / "proc"
        (proc_root / "111").mkdir(parents=True)
        (proc_root / "111" / "status").write_text("VmRSS: 1000 kB\n", encoding="utf-8")
        (proc_root / "222").mkdir(parents=True)
        (proc_root / "222" / "status").write_text("VmRSS: 1000 kB\n", encoding="utf-8")
        systemctl = _write_ops_systemctl(
            root / "systemctl", release=release
        )
        server.health_payload["release"] = RELEASE
        state_dir = root / "state"
        env = {
            "OPS_DEPLOY_PROFILE": "mobile",
            "OPS_APP_ENV_FILE": str(app_env),
            "OPS_HEALTH_URL": f"{server.base_url}/healthz",
            "OPS_METRICS_URL": "",
            "OPS_API_UNIT": "pocket48-mobile-api.service",
            "OPS_WORKER_UNIT": "pocket48-mobile-worker.service",
            "OPS_SYSTEMCTL_BIN": str(systemctl),
            "OPS_RUNTIME_DIR": str(runtime),
            "OPS_BACKUP_DIR": str(backup_dir),
            "OPS_STATE_DIR": str(state_dir),
            "OPS_MEMINFO_PATH": str(meminfo),
            "OPS_VMSTAT_PATH": str(vmstat),
            "OPS_PROC_ROOT": str(proc_root),
            "OPS_MEMORY_MIN_AVAILABLE_BYTES": "10485760",
            "OPS_MEMORY_LOW_CONSECUTIVE": "2",
            "OPS_API_MEMORY_MAX_BYTES": "10485760",
            "OPS_WORKER_MEMORY_MAX_BYTES": "10485760",
            "OPS_DISK_USAGE_THRESHOLD_PERCENT": "99.99",
            "OPS_DISK_MIN_FREE_BYTES": "1",
            "OPS_BACKUP_HASH_VERIFY_INTERVAL_SECONDS": "0",
            "OPS_ALERT_WEBHOOK_URL": f"{server.base_url}/alert",
            "OPS_ALERT_WEBHOOK_TOKEN": "drill-receiver-token-secret",
        }
        config = ops_monitor.load_config(env)
        monitor = ops_monitor.OpsMonitor(config, clock_ms=lambda: now_ms)
        import tracemalloc

        tracemalloc.start()
        healthy = monitor.run_once()
        _traced_current, traced_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        db_derived = config.database_path == str(db)
        startup_ok = healthy["active"] == {}

        _write_ops_systemctl(root / "systemctl", release=release, worker_state="inactive")
        worker_stopped = monitor.run_once()
        independent_worker = set(worker_stopped["active"]) == {"worker_unhealthy"}

        _write_ops_systemctl(root / "systemctl", release=release, exit_code=1)
        unknown_state = monitor.run_once()
        service_unknown = "worker_unhealthy" in unknown_state["active"]

        _write_ops_systemctl(root / "systemctl", release=release)
        meminfo.write_text("MemAvailable: 1000 kB\n", encoding="utf-8")
        monitor.run_once()
        mem_alert = monitor.run_once()
        memory_pressure = "memory_pressure_low" in mem_alert["active"]

        cert_result = "openssl_not_available"
        cert_expiry_ok = None
        if shutil.which("openssl"):
            cert = root / "cert.pem"
            key = root / "key.pem"
            gen = subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(key), "-out", str(cert), "-days", "12",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if gen.returncode == 0:
                cert_config = ops_monitor.load_config(
                    {
                        **env,
                        "OPS_TLS_CERT_PATH": str(cert),
                        "OPS_TLS_HOSTNAME": "localhost",
                    }
                )
                cert_now = time.time_ns() // 1_000_000
                cert_monitor = ops_monitor.OpsMonitor(
                    cert_config, clock_ms=lambda: cert_now
                )
                cert_alerts = cert_monitor._collect_cert_alerts(cert_now)
                cert_keys = {item.key for item in cert_alerts}
                cert_expiry_ok = {
                    "tls_cert_expiry_30",
                    "tls_cert_expiry_14",
                } <= cert_keys and "tls_cert_expiry_7" not in cert_keys
                cert_result = "checked"
        (backup_dir / backup_name).write_bytes(b"tampered-backup-bytes"[: len(backup_data)].ljust(len(backup_data), b"x"))
        tampered = monitor.run_once()
        backup_corrupt_detected = (
            tampered["active"].get("backup_invalid") == "P1"
        )
        performance = {
            "duration_ms": tampered["duration_ms"],
            "db_query_ms": tampered["db_query_ms"],
            "network_requests": tampered["network_requests"],
            "state_bytes": tampered["state_bytes"],
            "backup_hash_bytes": tampered["backup_hash_bytes"],
            "peak_rss_kb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "monitor_peak_traced_bytes": traced_peak,
        }

        # Preflight on the same isolated mobile layout.
        (backup_dir / backup_name).write_bytes(backup_data)
        nginx_conf = root / "nginx-api.conf"
        nginx_conf.write_text(
            "server { server_name api.snh48stats.top; }\n", encoding="utf-8"
        )
        mobile_venv = root / "opt" / "pocket48-mobile" / ".venv"
        (mobile_venv / "bin").mkdir(parents=True)
        (mobile_venv / "bin" / "pocket48-summarizer").write_text(
            "#!/bin/sh\nexit 0\n", encoding="utf-8"
        )
        preflight = ops_preflight.run_checks(
            profile_name="mobile",
            app_env_file=str(app_env),
            health_url=f"{server.base_url}/healthz",
            expected_release=RELEASE,
            runtime_dir=str(runtime),
            backup_dir=str(backup_dir),
            nginx_conf=str(nginx_conf),
            systemctl_bin=str(systemctl),
            domain="api.snh48stats.top",
            venv_dir=str(mobile_venv),
            now_ms=now_ms,
        )
    finally:
        server.close()

    # Deadman check with its own receiver.
    deadman_receiver = MockServer()
    try:
        deadman_state_dir = tmp_path / "deadman"
        deadman_state_dir.mkdir(parents=True)
        monitor_state = deadman_state_dir / "state.json"
        monitor_state.write_text(
            json.dumps({"last_success_ms": time.time_ns() // 1_000_000 - 1_000_000}),
            encoding="utf-8",
        )
        deadman_env = {
            **os.environ,
            "OPS_STATE_DIR": str(deadman_state_dir),
            "OPS_MONITOR_STATE_FILE": str(monitor_state),
            "OPS_DEADMAN_STATE_FILE": str(deadman_state_dir / "deadman.json"),
            "OPS_MONITOR_STALE_SECONDS": "300",
            "OPS_ALERT_WEBHOOK_URL": f"{deadman_receiver.base_url}/alert",
            "OPS_ALERT_WEBHOOK_TOKEN": "deadman-secret",
        }
        stale_run = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "ops_deadman.py"), "--print-summary"],
            capture_output=True, text=True, env=deadman_env, check=False,
        )
        stale_payload = json.loads(stale_run.stdout)
        dedup_run = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "ops_deadman.py"), "--print-summary"],
            capture_output=True, text=True, env=deadman_env, check=False,
        )
        dedup_payload = json.loads(dedup_run.stdout)
        monitor_state.write_text(
            json.dumps({"last_success_ms": time.time_ns() // 1_000_000}),
            encoding="utf-8",
        )
        recovery_run = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "ops_deadman.py"), "--print-summary"],
            capture_output=True, text=True, env=deadman_env, check=False,
        )
        recovery_payload = json.loads(recovery_run.stdout)
        deadman = {
            "stale_detected": stale_payload.get("stale") is True,
            "first_delivered": stale_payload.get("delivered") == 1,
            "deduplicated": dedup_payload.get("delivered") == 0,
            "recovery_delivered": recovery_payload.get("delivered") == 1,
            "events": deadman_receiver.events(),
            "external_watchdog": stale_payload.get("external_watchdog"),
        }
    finally:
        deadman_receiver.close()

    # Install/rollback of mobile ops assets and application release rollback.
    install_root = tmp_path / "install-root"
    install_app = install_root / "etc" / "pocket48-mobile" / "app.env"
    _prepare_isolated_env_dir(install_app.parent)
    install_app.write_text(
        "DATA_DIR=/var/lib/pocket48-mobile\nDATABASE_NAME=pocket48.sqlite3\n",
        encoding="utf-8",
    )
    service_uid, service_gid = _service_identity()
    if os.geteuid() == 0 and service_uid is not None and service_gid is not None:
        os.chown(install_app, 0, service_gid)
    install_app.chmod(0o640)
    old_release = _make_release(
        install_root / "opt" / "pocket48-mobile" / "releases" / RELEASE,
    )
    new_release = _make_release(
        install_root / "opt" / "pocket48-mobile" / "releases" / ("b" * 40),
    )
    install_venv = install_root / "opt" / "pocket48-mobile" / ".venv"
    (install_venv / "bin").mkdir(parents=True)
    for name in ("pocket48-ops-monitor", "python"):
        binary = install_venv / "bin" / name
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
    install_systemctl = _write_ops_systemctl(
        install_root / "systemctl", release=old_release
    )
    install_cmd = [
        sys.executable,
        str(ROOT / "scripts" / "install_mobile_ops.py"),
        "--root",
        str(install_root),
        "--systemctl-bin",
        str(install_systemctl),
        "--json",
        *_installer_identity_args(),
    ]
    installed = subprocess.run(
        install_cmd, capture_output=True, text=True, check=False
    )
    installed_payload, _ = _parse_install_output(installed.stdout)
    unchanged = subprocess.run(
        install_cmd, capture_output=True, text=True, check=False
    )
    unchanged_payload, _ = _parse_install_output(unchanged.stdout)

    ready_db_dir = install_root / "var" / "lib" / "pocket48-mobile"
    # The installer already provisions this directory (0750) for the ops state.
    ready_db_dir.mkdir(parents=True, exist_ok=True)
    ready_db = ready_db_dir / "pocket48.sqlite3"
    Database(ready_db).initialize()
    with sqlite3.connect(ready_db) as connection:
        connection.execute(
            "INSERT INTO mobile_budget(id,currency,limit_micros,spent_micros,"
            "reserved_micros,unknown_micros,guard_state,pricing_version,updated_ms)"
            " VALUES(1,'CNY',5000000,100,200,300,'ok','cn-2026-12',1)"
        )
        connection.commit()
    gate = ready_db_dir / "restore-safety-gate.json"
    gate.write_text('{"reason":"drill"}', encoding="utf-8")
    db_hash = hashlib.sha256(ready_db.read_bytes()).hexdigest()
    health = MockServer()
    try:
        health.health_payload["release"] = "b" * 40
        health.health_payload["worker_enabled"] = False
        rollback_result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "rollback_mobile_release.py"),
                "--root",
                str(install_root),
                "--target-release",
                str(new_release),
                "--health-url",
                f"{health.base_url}/healthz",
                "--systemctl-bin",
                str(install_systemctl),
                "--confirm",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        rollback_payload = (
            json.loads(rollback_result.stdout) if rollback_result.stdout else {}
        )
    finally:
        health.close()
    release_rollback = {
        "install_installed": installed.returncode == 0
        and installed_payload.get("status") == "installed",
        "install_idempotent": unchanged.returncode == 0
        and unchanged_payload.get("status") == "unchanged",
        "application_rollback": rollback_payload.get("status") == "rolled_back",
        "database_unchanged": rollback_payload.get("database_unchanged") is True
        and hashlib.sha256(ready_db.read_bytes()).hexdigest() == db_hash,
        "safety_gate_unchanged": rollback_payload.get("safety_gate_unchanged") is True
        and gate.exists(),
    }
    diagnostic_roots = (
        tmp_path,
        tmp_path.resolve(),
        install_root,
        install_root.resolve(),
    )
    install_diagnostics = {
        "failed_checks": [
            key for key, passed in release_rollback.items() if not passed
        ],
        "first_install": _install_diagnostics(
            installed, expected_status="installed", roots=diagnostic_roots
        ),
        "second_install": _install_diagnostics(
            unchanged, expected_status="unchanged", roots=diagnostic_roots
        ),
    }

    return {
        "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
        "mobile_layout": {
            "monitor_startup_ok": startup_ok,
            "database_path_derived": db_derived,
            "independent_worker_identification": independent_worker,
            "service_status_unknown": service_unknown,
            "memory_pressure": memory_pressure,
            "certificate_expiry": cert_result,
            "certificate_expiry_ok": cert_expiry_ok,
            "backup_corruption_detected": backup_corrupt_detected,
            "preflight_status": preflight["status"],
            "preflight_errors": preflight["errors"],
            "performance": performance,
        },
        "deadman": deadman,
        "release_rollback": release_rollback,
        "install_diagnostics": install_diagnostics,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    with _isolated_drill_root() as root:
        server = MockServer()
        try:
            monitor_env = DrillEnv(root / "monitor", server)
            monitoring = _run_monitor_scenario(monitor_env, server)
        finally:
            server.close()
        backup_restore = _run_backup_restore_drill(root / "backup")
        rollback = _run_rollback_drill(root / "rollback")
        review_fix = _run_review_fix_drill(root / "review-fix")
    report = {
        "drill": "RELEASE-03 isolated ops readiness",
        "isolated": True,
        "production_access": False,
        "monitoring": monitoring,
        "backup_restore": backup_restore,
        "rollback": rollback,
        "review_fix_01": review_fix,
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    forbidden = (
        "drill-receiver-token-secret",
        "deadman-secret",
        "user-secret",
    )
    if any(item in text for item in forbidden):
        print("FAIL: sensitive marker leaked in report", file=sys.stderr)
        return 1
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
