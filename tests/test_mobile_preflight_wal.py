from __future__ import annotations

import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

from pocket48_summarizer.db import Database

ROOT = Path(__file__).parents[1]
MIGRATIONS = ROOT / "src" / "pocket48_summarizer" / "migrations"
PREFLIGHT = ROOT / "scripts" / "mobile-preflight.sh"


def preflight(path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(PREFLIGHT), str(path), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def migrated(tmp_path: Path, name: str = "mobile.sqlite3") -> Path:
    path = tmp_path / "data" / name
    Database(path).initialize()
    return path


def migrated_without_043(tmp_path: Path, name: str = "mobile-042.sqlite3") -> Path:
    """Build a real pre-043 schema using migrations 001 through 042 only."""
    path = tmp_path / "data" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL
            )"""
        )
        for migration in sorted(MIGRATIONS.glob("*.sql")):
            if migration.name.startswith("043"):
                continue
            connection.executescript(migration.read_text(encoding="utf-8"))
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) "
                "VALUES (?, datetime('now'))",
                (migration.name,),
            )
        connection.commit()
    finally:
        connection.close()
    return path


def _insert_columns(c, table: str) -> list[str]:
    return [row[1] for row in c.execute(f"PRAGMA table_info({table})")]


def _job(c, state="transcribing", lease=None, jid="job_1"):
    c.execute(
        """INSERT INTO mobile_jobs(id,owner_id,upload_id,source_json,audio_json,options_json,
        state,modules_json,created_ms,updated_ms,next_run_ms,lease_owner,lease_until_ms)
        VALUES(?,?,?,?,?,?,?,?,1,1,1,?,?)""",
        (
            jid,
            "u1",
            "up_" + jid,
            "{}",
            "{}",
            "{}",
            state,
            "{}",
            "w" if lease else None,
            lease,
        ),
    )


def _ledger(c, *, spent=0, reserved=0, unknown=0, guard="ok"):
    c.execute(
        """INSERT INTO mobile_budget
        (id,currency,limit_micros,spent_micros,reserved_micros,unknown_micros,
         guard_state,pricing_version,updated_ms)
        VALUES(1,'CNY',5000000,?,?,?,?,'cn-2026-12',1)""",
        (spent, reserved, unknown, guard),
    )


def _budget_call(c, state, *, reserved=100, actual=None, key="summary:j1:v1:l0:n0:c1"):
    c.execute(
        """INSERT INTO mobile_budget_calls
        (job_id,stage,call_key,state,reserved_micros,actual_micros,currency,
         pricing_version,created_ms,updated_ms)
        VALUES('job_1','summary',?,?,?,?,'CNY','cn-2026-12',1,1)""",
        (key, state, reserved, actual),
    )


def test_preflight_reads_uncheckpointed_wal_frames_without_touching_wal(tmp_path):
    path = migrated(tmp_path)
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        _job(writer, "transcribing")
        writer.commit()
        wal = Path(str(path) + "-wal")
        assert wal.exists() and wal.stat().st_size > 0
        wal_before = wal.read_bytes()

        result = preflight(path)
        assert result.returncode == 2, result.stdout + result.stderr
        assert "mobile_jobs_active=1" in result.stdout
        assert "NOT SAFE" in result.stderr
        assert wal.read_bytes() == wal_before
    finally:
        writer.close()


def test_preflight_ignores_uncommitted_wal_changes(tmp_path):
    path = migrated(tmp_path)
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("BEGIN")
        _job(writer, "summarizing")
        assert preflight(path).returncode == 0
        writer.commit()
        result = preflight(path)
        assert result.returncode == 2, result.stderr
        assert "mobile_jobs_active=1" in result.stdout
    finally:
        writer.close()


def test_preflight_reads_crash_style_wal_without_shm(tmp_path):
    path = migrated(tmp_path)
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        _job(writer, "highlighting")
        writer.commit()
        crash = tmp_path / "crash.sqlite3"
        shutil.copyfile(path, crash)
        shutil.copyfile(str(path) + "-wal", str(crash) + "-wal")
        Path(str(crash) + "-shm").unlink(missing_ok=True)
    finally:
        writer.close()
    result = preflight(crash)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "mobile_jobs_active=1" in result.stdout


def test_preflight_does_not_change_closed_database_bytes(tmp_path):
    path = migrated(tmp_path)
    Path(str(path) + "-wal").unlink(missing_ok=True)
    Path(str(path) + "-shm").unlink(missing_ok=True)
    before = path.read_bytes()
    result = preflight(path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert path.read_bytes() == before


def test_preflight_concurrent_with_writer_never_reports_safe(tmp_path):
    path = migrated(tmp_path)
    writer = sqlite3.connect(path, isolation_level=None)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        _job(writer, "transcribing")
        for _ in range(10):
            writer.execute(
                "UPDATE mobile_jobs SET revision=revision+1 WHERE id='job_1'"
            )
            result = preflight(path)
            assert result.returncode == 2, result.stdout + result.stderr
            assert "mobile_jobs_active=1" in result.stdout
    finally:
        writer.close()


def test_preflight_blocks_calling_or_unknown_budget_calls(tmp_path):
    for state, ledger_kwargs in (
        ("calling", {"reserved": 100}),
        ("unknown", {"unknown": 100}),
    ):
        path = migrated(tmp_path / state)
        connection = sqlite3.connect(path)
        try:
            _ledger(connection, **ledger_kwargs)
            _budget_call(connection, state)
            connection.commit()
        finally:
            connection.close()
        result = preflight(path)
        assert result.returncode == 2, result.stdout + result.stderr
        assert "mobile_budget_calls_calling_or_unknown=1" in result.stdout


def test_preflight_rejects_inconsistent_or_failed_closed_budget(tmp_path):
    mismatch = migrated(tmp_path / "mismatch")
    connection = sqlite3.connect(mismatch)
    try:
        _ledger(connection, reserved=0)
        _budget_call(connection, "calling", reserved=100)
        connection.commit()
    finally:
        connection.close()
    result = preflight(mismatch)
    assert result.returncode == 3
    assert "inconsistent" in result.stderr

    settled_mismatch = migrated(tmp_path / "settled")
    connection = sqlite3.connect(settled_mismatch)
    try:
        _ledger(connection, spent=0)
        _budget_call(connection, "settled", reserved=100, actual=50)
        connection.commit()
    finally:
        connection.close()
    assert preflight(settled_mismatch).returncode == 3

    missing_row = migrated(tmp_path / "missing-row")
    connection = sqlite3.connect(missing_row)
    try:
        _budget_call(connection, "calling", reserved=100)
        connection.commit()
    finally:
        connection.close()
    result = preflight(missing_row)
    assert result.returncode == 3
    assert "ledger row is missing" in result.stderr

    guard = migrated(tmp_path / "guard")
    connection = sqlite3.connect(guard)
    try:
        _ledger(connection, guard="fail_closed")
        connection.commit()
    finally:
        connection.close()
    result = preflight(guard)
    assert result.returncode == 2
    assert "fail_closed" in result.stderr


def test_preflight_blocks_database_with_only_migration_042(tmp_path):
    path = migrated_without_043(tmp_path)
    result = preflight(path)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "043" in result.stderr
    assert preflight(path, "--first-deploy").returncode == 3


def test_preflight_blocks_missing_043_without_budget_tables(tmp_path):
    path = migrated(tmp_path)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "DELETE FROM schema_migrations WHERE version = '043_mobile_budget.sql'"
        )
        connection.execute("DROP TABLE mobile_budget_calls")
        connection.execute("DROP TABLE mobile_budget")
        connection.commit()
    finally:
        connection.close()
    result = preflight(path)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "043" in result.stderr


def test_preflight_blocks_missing_043_even_if_budget_tables_exist(tmp_path):
    path = migrated(tmp_path)
    connection = sqlite3.connect(path)
    try:
        _ledger(connection)
        connection.execute(
            "DELETE FROM schema_migrations WHERE version = '043_mobile_budget.sql'"
        )
        connection.commit()
    finally:
        connection.close()
    result = preflight(path)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "043" in result.stderr


def test_preflight_blocks_043_rows_without_budget_tables(tmp_path):
    path = migrated(tmp_path)
    connection = sqlite3.connect(path)
    try:
        connection.execute("DROP TABLE mobile_budget_calls")
        connection.execute("DROP TABLE mobile_budget")
        connection.commit()
    finally:
        connection.close()
    result = preflight(path)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "missing after migration 043" in result.stderr


def test_preflight_with_043_blocks_inconsistent_ledger(tmp_path):
    path = migrated(tmp_path)
    connection = sqlite3.connect(path)
    try:
        _ledger(connection, reserved=0)
        _budget_call(connection, "calling", reserved=100)
        connection.commit()
    finally:
        connection.close()
    result = preflight(path)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "inconsistent" in result.stderr


def test_preflight_with_043_and_consistent_ledger_is_allowed(tmp_path):
    path = migrated(tmp_path)
    connection = sqlite3.connect(path)
    try:
        _ledger(connection)
        connection.commit()
    finally:
        connection.close()
    result = preflight(path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "mobile_budget_calls_calling_or_unknown=0" in result.stdout


def test_preflight_with_043_runs_existing_active_job_checks(tmp_path):
    path = migrated(tmp_path)
    connection = sqlite3.connect(path)
    try:
        _job(connection, "transcribing")
        connection.commit()
    finally:
        connection.close()
    result = preflight(path)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "mobile_jobs_active=1" in result.stdout


def test_preflight_rejects_wrong_instance_schema(tmp_path):
    wrong = tmp_path / "wrong.sqlite3"
    connection = sqlite3.connect(wrong)
    try:
        connection.execute(
            "CREATE TABLE schema_migrations(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO schema_migrations VALUES('001_initial.sql','now')"
        )
        connection.execute("CREATE TABLE unrelated(x)")
        connection.commit()
    finally:
        connection.close()
    assert preflight(wrong).returncode == 3
    assert preflight(wrong, "--first-deploy").returncode == 3


def test_preflight_locked_database_fails_closed(tmp_path):
    path = migrated(tmp_path)
    locker = sqlite3.connect(path, isolation_level=None)
    try:
        locker.execute("PRAGMA journal_mode=DELETE")
        locker.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        result = preflight(path)
        elapsed = time.monotonic() - started
        assert result.returncode == 3, result.stdout + result.stderr
        assert "NOT SAFE" in result.stderr
        assert elapsed >= 1.0
    finally:
        try:
            locker.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        locker.close()
