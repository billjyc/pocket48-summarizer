from __future__ import annotations

import asyncio
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from pocket48_summarizer import worker_cli
from pocket48_summarizer.config import Settings
from pocket48_summarizer.db import Database
from pocket48_summarizer.errors import ConfigurationError
from pocket48_summarizer.mobile import budget
from pocket48_summarizer.mobile.api import create_mobile_service
from pocket48_summarizer.mobile.worker import MobileWorker
from pocket48_summarizer.repository import JobRepository
from pocket48_summarizer.services import ApplicationServices

ROOT = Path(__file__).parents[1]


def _mobile_settings(tmp_path, **overrides):
    values = {
        "_env_file": None,
        "data_dir": tmp_path / "data",
        "maintenance_dir": tmp_path / "run",
        "ffmpeg_path": sys.executable,
        "enable_worker": False,
        "worker_mode": "mobile",
        "mobile_api_enabled": True,
        "auth_required": True,
        "session_cookie_secure": True,
        "mobile_oss_verified": True,
        "mobile_oss_region": "cn-beijing",
        "aliyun_access_key_id": "test-id",
        "aliyun_access_key_secret": "test-secret",
        "aliyun_oss_endpoint": "https://oss-cn-beijing.aliyuncs.com",
        "aliyun_oss_public_endpoint": "https://oss-cn-beijing.aliyuncs.com",
        "aliyun_oss_bucket": "test-bucket",
        "mobile_analysis_enabled": False,
        "mobile_highlights_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


def _database(settings):
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    return database


def test_mobile_service_uses_same_config_and_database_as_api(tmp_path):
    settings = _mobile_settings(tmp_path)
    database = _database(settings)
    service = create_mobile_service(settings, database)
    assert isinstance(service.worker, MobileWorker)
    assert service.store is not None
    assert service.worker.adapter is None
    self_check = service.worker.repo.db.path
    assert self_check == database.path == settings.database_path

    services = ApplicationServices(repository=JobRepository(database))
    services.configure_mobile(settings)
    assert services.mobile is not None
    assert services.mobile.settings == settings
    assert services.mobile.repo.db.path == database.path
    snap = budget.snapshot(database)
    assert snap["ledger"]["currency"] == "CNY"
    assert snap["ledger"]["limit_micros"] == 5_000_000
    assert snap["ledger"]["spent_micros"] == 0
    assert snap["calls"] == []


@pytest.mark.asyncio
async def test_upload_only_worker_cleans_expired_objects_without_model_credentials(tmp_path):
    from pocket48_summarizer.auth import AuthRepository

    settings = _mobile_settings(tmp_path)
    assert settings.dashscope_api_key is None and settings.llm_api_key is None
    database = _database(settings)
    service = create_mobile_service(settings, database)
    worker = service.worker
    assert worker is not None and worker.adapter is None

    user = AuthRepository(database).create_user("uploadonly", "uploadonly", "x", is_admin=False)
    key = "mobile/v1/audio/expired-object"
    now = worker.repo.clock()
    with database.connect() as c, c:
        c.execute(
            """INSERT INTO mobile_uploads(id,owner_id,object_key,declaration_json,size_bytes,
               state,created_ms,grant_until_ms,reserve_until_ms,cleanup_after_ms)
               VALUES(?,?,?,?,?,'issued',?,?,?,?)""",
            ("up_expired", user.id, key, "{}", 1024, now - 7_200_000, now - 3_600_000, now - 3_000_000, now - 1_000),
        )

    deleted = []

    async def delete(object_key):
        deleted.append(object_key)

    service.store.delete = delete
    await worker.cleanup()
    assert deleted == [key]
    with database.connect() as c:
        assert c.execute("SELECT state FROM mobile_uploads WHERE id='up_expired'").fetchone()[0] == "deleted"


@pytest.mark.asyncio
async def test_mobile_worker_start_is_idempotent_and_single_instance(tmp_path):
    settings = _mobile_settings(tmp_path)
    database = _database(settings)
    service = create_mobile_service(settings, database)
    worker = service.worker
    assert worker is not None

    await worker.start()
    tasks = list(worker.tasks)
    assert len(tasks) == 1
    assert settings.mobile_worker_lock_path.exists()
    await worker.start()
    assert worker.tasks == tasks

    second_service = create_mobile_service(settings, database)
    second = second_service.worker
    assert second is not None
    with pytest.raises(RuntimeError, match="already running"):
        await second.start()
    assert not second.tasks

    await worker.stop()
    assert not worker.tasks
    # The lock is released, so a replacement instance can start.
    await second.start()
    assert second.tasks
    await second.stop()
    assert not second.tasks


@pytest.mark.asyncio
async def test_mobile_worker_wait_surfaces_unexpected_exit(tmp_path):
    settings = _mobile_settings(tmp_path)
    database = _database(settings)
    service = create_mobile_service(settings, database)
    worker = service.worker
    assert worker is not None
    await worker.start()
    worker.tasks[0].cancel()
    with pytest.raises(RuntimeError, match="unexpectedly"):
        await asyncio.wait_for(worker.wait(), 2)
    await worker.stop()


@pytest.mark.asyncio
async def test_mobile_worker_startup_failures_publish_no_ready_marker(tmp_path):
    disabled = _mobile_settings(tmp_path / "disabled", mobile_api_enabled=False)
    with pytest.raises(ConfigurationError, match="MOBILE_API_ENABLED"):
        await worker_cli.run_worker(disabled, mode="mobile")
    assert not disabled.mobile_worker_ready_path.exists()

    unverified = _mobile_settings(tmp_path / "unverified", mobile_oss_verified=False)
    with pytest.raises(ConfigurationError, match="MOBILE_OSS_VERIFIED"):
        await worker_cli.run_worker(unverified, mode="mobile")
    assert not unverified.mobile_worker_ready_path.exists()

    broken = _mobile_settings(tmp_path / "broken", aliyun_oss_bucket=None)
    with pytest.raises(ConfigurationError, match="Invalid mobile worker"):
        await worker_cli.run_worker(broken, mode="mobile")
    assert not broken.mobile_worker_ready_path.exists()


@pytest.mark.asyncio
async def test_mobile_worker_unexpected_exit_removes_ready_marker(
    tmp_path, monkeypatch
):
    settings = _mobile_settings(tmp_path)

    class FailingWorker:
        def __init__(self):
            self.started = False
            self.stopped = False
            self.tasks = []

        async def start(self):
            self.started = True

        async def stop(self):
            self.stopped = True

        async def wait(self):
            raise RuntimeError("mobile task died")

    fake = FailingWorker()
    monkeypatch.setattr(
        worker_cli,
        "create_mobile_service",
        lambda settings, database: SimpleNamespace(worker=fake),
    )
    with pytest.raises(RuntimeError, match="mobile task died"):
        await worker_cli.run_worker(settings, mode="mobile")
    assert fake.started and fake.stopped
    assert not settings.mobile_worker_ready_path.exists()


def _write_profile(root: Path) -> dict[str, str]:
    values = {
        "APP_HOST": "127.0.0.1",
        "APP_PORT": "18765",
        "ENABLE_WORKER": "false",
        "WORKER_MODE": "mobile",
        "DATA_DIR": str(root / "data"),
        "DATABASE_NAME": "mobile.sqlite3",
        "MAINTENANCE_DIR": str(root / "run"),
        "AUTH_REQUIRED": "true",
        "SESSION_COOKIE_SECURE": "true",
        "MOBILE_API_ENABLED": "true",
        "MOBILE_OSS_VERIFIED": "true",
        "MOBILE_OSS_REGION": "cn-beijing",
        "ALIYUN_ACCESS_KEY_ID": "test-id",
        "ALIYUN_ACCESS_KEY_SECRET": "test-secret",
        "ALIYUN_OSS_ENDPOINT": "https://oss-cn-beijing.aliyuncs.com",
        "ALIYUN_OSS_PUBLIC_ENDPOINT": "https://oss-cn-beijing.aliyuncs.com",
        "ALIYUN_OSS_BUCKET": "test-bucket",
    }
    (root / ".env").write_text(
        "\n".join(f"{key}={value}" for key, value in values.items()) + "\n",
        encoding="utf-8",
    )
    return values


def _process_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONUNBUFFERED": "1",
    }


def _wait_ready(path: Path, process: subprocess.Popen, timeout=15) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return path.read_text(encoding="utf-8")
        if process.poll() is not None:
            output = process.stdout.read() if process.stdout else ""
            raise AssertionError(
                f"worker exited early rc={process.returncode}: {output}"
            )
        time.sleep(0.05)
    process.terminate()
    output = process.communicate(timeout=5)[0]
    raise AssertionError(f"ready marker timeout: {output}")


def test_mobile_worker_process_ready_signals_restart_and_lock(tmp_path):
    root = tmp_path / "instance"
    root.mkdir()
    values = _write_profile(root)
    data_dir = Path(values["DATA_DIR"])
    run_dir = Path(values["MAINTENANCE_DIR"])
    ready = run_dir / "mobile-worker-ready"
    lock = run_dir / "mobile-worker-instance.lock"
    env = _process_env()

    first = subprocess.Popen(
        [sys.executable, "-m", "pocket48_summarizer.worker_cli"],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert _wait_ready(ready, first) == str(root.resolve())
        assert first.poll() is None
        assert lock.exists()

        second = subprocess.Popen(
            [sys.executable, "-m", "pocket48_summarizer.worker_cli"],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        second_output, _ = second.communicate(timeout=15)
        assert second.returncode != 0
        assert "already running" in second_output
        assert first.poll() is None
        assert ready.read_text(encoding="utf-8") == str(root.resolve())

        with sqlite3.connect(data_dir / "mobile.sqlite3") as c:
            assert (
                c.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 48
            )
            assert c.execute("SELECT COUNT(*) FROM mobile_budget").fetchone()[0] == 1

        first.terminate()
        output, _ = first.communicate(timeout=15)
        assert first.returncode == 0, output
        assert not ready.exists()

        # Seed an orphaned in-flight budget call; a restarted worker must freeze
        # it instead of issuing a new paid request.
        with sqlite3.connect(data_dir / "mobile.sqlite3") as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("UPDATE mobile_budget SET reserved_micros=100 WHERE id=1")
            c.execute(
                """INSERT INTO mobile_budget_calls
                (job_id,stage,call_key,state,reserved_micros,actual_micros,
                 currency,pricing_version,created_ms,updated_ms)
                VALUES('job_recover','summary','summary:job_recover:v1:l0:n0:c1',
                       'calling',100,NULL,'CNY','cn-2026-12',1,1)"""
            )
            c.commit()

        third = subprocess.Popen(
            [sys.executable, "-m", "pocket48_summarizer.worker_cli"],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            assert _wait_ready(ready, third) == str(root.resolve())
            with sqlite3.connect(data_dir / "mobile.sqlite3") as c:
                rows = c.execute(
                    "SELECT state,actual_micros FROM mobile_budget_calls"
                ).fetchall()
                ledger = c.execute(
                    "SELECT reserved_micros,unknown_micros,spent_micros "
                    "FROM mobile_budget WHERE id=1"
                ).fetchone()
            assert rows == [("unknown", None)]
            assert ledger == (0, 100, 0)
            third.send_signal(signal.SIGINT)
            output, _ = third.communicate(timeout=15)
            assert third.returncode == 0, output
            assert not ready.exists()
        finally:
            if third.poll() is None:
                third.kill()
                third.communicate(timeout=5)
    finally:
        if first.poll() is None:
            first.kill()
            first.communicate(timeout=5)
