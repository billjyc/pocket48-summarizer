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
import json
import os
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

from pocket48_summarizer import ops_monitor  # noqa: E402
from pocket48_summarizer.config import Settings  # noqa: E402
from pocket48_summarizer.db import Database  # noqa: E402
from pocket48_summarizer.mobile import budget  # noqa: E402
from pocket48_summarizer.mobile.worker import MobileWorker  # noqa: E402
import ops_restore  # noqa: E402

MIGRATIONS = ROOT / "src" / "pocket48_summarizer" / "migrations"
RELEASE = "a" * 40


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
                    self._send(200, outer.metrics_payload)
                else:
                    self._send(404, {"error": "missing"})

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                with outer.lock:
                    if outer.alert_status == 200:
                        try:
                            outer.alerts.append(json.loads(body))
                        except ValueError:
                            pass
                self._send(outer.alert_status, {"ok": True})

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
        name = "pocket48-20270101T000000Z.sqlite3"
        path = self.backup_dir / name
        path.write_bytes(b"b" * 32)
        (self.backup_dir / "last-success.json").write_text(
            json.dumps(
                {
                    "finished_ms": finished_ms,
                    "filename": name,
                    "size_bytes": 32,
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
    tmp_path.mkdir(parents=True, exist_ok=True)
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
    restored_dir = tmp_path / "backup-drill-restore"
    restored_dir.mkdir()
    target = restored_dir / "pocket48.sqlite3"
    restore_started = time.monotonic()
    restore_result = ops_restore.restore_backup(
        backup_file, target, MIGRATIONS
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
            backup_file, failed_target, MIGRATIONS, replace=True
        )
    except OSError:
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
        "removed_side_files": restore_result["removed_side_files"],
    }


def env_now() -> int:
    return time.time_ns() // 1_000_000


def _run_rollback_drill(tmp_path: Path) -> dict:
    from fastapi.testclient import TestClient

    from pocket48_summarizer.app import create_app

    started = time.monotonic()
    # Build restored data with a pending job and a stale calling budget call.
    tmp_path.mkdir(parents=True, exist_ok=True)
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
    restored_dir = tmp_path / "rollback-restored"
    restored_dir.mkdir()
    restored_db = restored_dir / "pocket48.sqlite3"
    ops_restore.restore_backup(backup, restored_db, MIGRATIONS)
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="p48-release03-drill-") as raw:
        root = Path(raw)
        server = MockServer()
        try:
            monitor_env = DrillEnv(root / "monitor", server)
            monitoring = _run_monitor_scenario(monitor_env, server)
        finally:
            server.close()
        backup_restore = _run_backup_restore_drill(root / "backup")
        rollback = _run_rollback_drill(root / "rollback")
    report = {
        "drill": "RELEASE-03 isolated ops readiness",
        "isolated": True,
        "production_access": False,
        "monitoring": monitoring,
        "backup_restore": backup_restore,
        "rollback": rollback,
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    forbidden = (
        "drill-receiver-token-secret",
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
