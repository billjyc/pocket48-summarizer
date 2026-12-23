from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pocket48_summarizer.config import Settings
from pocket48_summarizer.db import Database
from pocket48_summarizer.mobile import budget
from pocket48_summarizer.mobile.worker import MobileWorker

ROOT = Path(__file__).parents[1]
MIGRATIONS = ROOT / "src" / "pocket48_summarizer" / "migrations"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        maintenance_dir=tmp_path / "run",
        ffmpeg_path=sys.executable,
        enable_worker=False,
        mobile_api_enabled=True,
        auth_required=True,
        session_cookie_secure=True,
        mobile_oss_verified=True,
        mobile_oss_region="cn-beijing",
        aliyun_access_key_id="test-id",
        aliyun_access_key_secret="test-secret",
        aliyun_oss_endpoint="https://oss-cn-beijing.aliyuncs.com",
        aliyun_oss_public_endpoint="https://oss-cn-beijing.aliyuncs.com",
        aliyun_oss_bucket="test-bucket",
        mobile_analysis_enabled=False,
        mobile_highlights_enabled=False,
    )


def test_schema_045_keeps_old_release_queries_compatible(tmp_path):
    database = tmp_path / "data" / "pocket48.sqlite3"
    Database(database).initialize()
    connection = sqlite3.connect(database)
    try:
        columns = [
            row[1] for row in connection.execute("PRAGMA table_info(mobile_uploads)")
        ]
        assert columns[-1] == "cleanup_recheck"
        assert connection.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version='045_mobile_upload_cleanup_recheck.sql'"
        ).fetchone()[0] == 1
        # Pre-045 release insert/select/update statements keep working.
        connection.execute(
            """INSERT INTO users(id,username,username_normalized,password_hash,
               is_admin,is_active,failed_login_count,created_at)
               VALUES('u1','u1','u1','',0,1,0,datetime('now'))"""
        )
        connection.execute(
            """INSERT INTO mobile_uploads(
                id,owner_id,object_key,declaration_json,size_bytes,state,
                created_ms,grant_until_ms,reserve_until_ms
            ) VALUES(
                'old-up','u1','mobile/v1/audio/old-up','{}',10,'issued',1,2,3
            )"""
        )
        row = connection.execute(
            """SELECT id,state,size_bytes FROM mobile_uploads WHERE id='old-up'"""
        ).fetchone()
        assert row == ("old-up", "issued", 10)
        connection.execute(
            "UPDATE mobile_uploads SET state='verified', verified_ms=1, actual_bytes=10 WHERE id='old-up'"
        )
        connection.commit()
    finally:
        connection.close()
    # Re-running startup initialization on the migrated schema is idempotent.
    Database(database).initialize()
    connection = sqlite3.connect(database)
    try:
        assert connection.execute(
            "SELECT COUNT(*) FROM schema_migrations"
        ).fetchone()[0] == 48
    finally:
        connection.close()


def test_pending_calling_budget_freezes_once_after_restore_without_double_charge(
    tmp_path,
):
    settings = _settings(tmp_path)
    settings.prepare_directories()
    source = Database(settings.database_path)
    source.initialize()
    budget.ensure(source, settings, 1)
    with source.connect() as connection, connection:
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
    backup = tmp_path / "backup.sqlite3"
    source_path = settings.database_path
    with sqlite3.connect(source_path) as connection:
        with sqlite3.connect(backup) as target:
            connection.backup(target)

    restore_settings = _settings(tmp_path / "restore")
    restore_settings.prepare_directories()
    with sqlite3.connect(backup) as connection:
        with sqlite3.connect(restore_settings.database_path) as target:
            connection.backup(target)
    restored = Database(restore_settings.database_path)
    budget.recover_after_restart(restored, 10)
    snapshot = budget.snapshot(restored)
    assert snapshot["ledger"]["reserved_micros"] == 0
    assert snapshot["ledger"]["unknown_micros"] == 2_000
    assert snapshot["ledger"]["spent_micros"] == 0
    assert [call["state"] for call in snapshot["calls"]] == ["unknown"]
    # Repeated restarts are idempotent and never release or double-add.
    budget.recover_after_restart(restored, 20)
    again = budget.snapshot(restored, job_id="job1")
    assert again["ledger"]["unknown_micros"] == 2_000
    assert again["ledger"]["reserved_micros"] == 0
    assert again["available_micros"] == 5_000_000 - 2_000


def test_single_mobile_worker_lock_rejects_second_instance(tmp_path):
    settings = _settings(tmp_path)
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    first = SimpleNamespace(settings=settings)
    second = SimpleNamespace(settings=settings)
    handle = MobileWorker._acquire_instance_lock(first)
    try:
        with pytest.raises(RuntimeError, match="already running"):
            MobileWorker._acquire_instance_lock(second)
    finally:
        handle.close()
    # After the first instance stops, a replacement can acquire the lock.
    replacement = MobileWorker._acquire_instance_lock(second)
    replacement.close()


def test_rollback_restores_queued_tasks_and_healthz_starts(
    tmp_path, monkeypatch
):
    from fastapi.testclient import TestClient

    from pocket48_summarizer.app import create_app

    source_dir = tmp_path / "old-release-data"
    source_dir.mkdir()
    source = Database(source_dir / "pocket48.sqlite3")
    source.initialize()
    with sqlite3.connect(source_dir / "pocket48.sqlite3") as connection:
        connection.execute(
            """INSERT INTO jobs(id,source_url,live_id,status,stage,created_at,updated_at)
            VALUES('queued-job','https://example.invalid/live','live1','queued',
                   'queued','2027-01-01T00:00:00+00:00','2027-01-01T00:00:00+00:00')"""
        )
        connection.commit()
    backup = tmp_path / "backup.sqlite3"
    with sqlite3.connect(source_dir / "pocket48.sqlite3") as connection:
        with sqlite3.connect(backup) as target:
            connection.backup(target)
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "ops_restore.py"),
            "restore",
            "--backup",
            str(backup),
            "--target",
            str(source_dir / "pocket48.sqlite3"),
            "--migrations-dir",
            str(MIGRATIONS),
            "--replace",
            "--isolate",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["verification"]["tasks"]["jobs.queued"] == 1

    settings = Settings(
        _env_file=None,
        data_dir=source_dir,
        enable_worker=False,
        enable_clipper=False,
        enable_ai_covers=False,
        app_release="previous-release",
        ffmpeg_path=sys.executable,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["release"] == "previous-release"
    with sqlite3.connect(source_dir / "pocket48.sqlite3") as connection:
        assert connection.execute(
            "SELECT status FROM jobs WHERE id='queued-job'"
        ).fetchone()[0] == "queued"
        assert connection.execute(
            "SELECT COUNT(*) FROM schema_migrations"
        ).fetchone()[0] == 48
