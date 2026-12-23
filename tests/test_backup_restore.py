from __future__ import annotations

import json
import os
import pwd
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from pocket48_summarizer.db import Database

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import ops_restore  # noqa: E402

ROOT = Path(__file__).parents[1]
MIGRATIONS = ROOT / "src" / "pocket48_summarizer" / "migrations"
BACKUP_SCRIPT = ROOT / "scripts" / "backup-sqlite.sh"


def run_backup(database: Path, backup_dir: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(BACKUP_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "POCKET48_DATABASE": str(database),
            "POCKET48_BACKUP_DIR": str(backup_dir),
            "POCKET48_BACKUP_RETENTION_DAYS": "14",
        },
    )


def seed_db(path: Path) -> Path:
    Database(path).initialize()
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            """INSERT INTO jobs(id,source_url,live_id,status,stage,created_at,updated_at)
            VALUES('job1','https://example.invalid/live','live1','queued','queued',
                   '2027-01-01T00:00:00+00:00','2027-01-01T00:00:00+00:00')"""
        )
        connection.execute(
            """INSERT INTO mobile_budget
            (id,currency,limit_micros,spent_micros,reserved_micros,unknown_micros,
             guard_state,pricing_version,updated_ms)
            VALUES(1,'CNY',5000000,120000,30000,0,'ok','cn-2026-12',1000)"""
        )
        connection.execute(
            """INSERT INTO mobile_budget_calls
            (job_id,stage,call_key,state,reserved_micros,actual_micros,currency,
             pricing_version,created_ms,updated_ms)
            VALUES('job1','summary','call-settled','settled',200000,120000,'CNY',
                   'cn-2026-12',1000,1000)"""
        )
        connection.execute(
            """INSERT INTO mobile_budget_calls
            (job_id,stage,call_key,state,reserved_micros,actual_micros,currency,
             pricing_version,created_ms,updated_ms)
            VALUES('job1','asr','call-calling','calling',30000,NULL,'CNY',
                   'cn-2026-12',1000,1000)"""
        )
        connection.commit()
    finally:
        connection.close()
    return path


def test_backup_includes_committed_wal_frames_and_verifies(
    isolated_traversable_tmp,
    local_test_identity,
):
    tmp_path = isolated_traversable_tmp
    database = seed_db(tmp_path / "data" / "pocket48.sqlite3")
    writer = sqlite3.connect(database)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            """INSERT INTO jobs(id,source_url,live_id,status,stage,created_at,updated_at)
            VALUES('wal-job','https://example.invalid/live','live-wal','queued',
                   'queued','2027-01-02T00:00:00+00:00','2027-01-02T00:00:00+00:00')"""
        )
        writer.commit()
        wal = Path(str(database) + "-wal")
        assert wal.exists() and wal.stat().st_size > 0
        backup_dir = tmp_path / "backups"
        result = run_backup(database, backup_dir)
        assert result.returncode == 0, result.stderr
        marker = json.loads(
            (backup_dir / "last-success.json").read_text(encoding="utf-8")
        )
        backup = backup_dir / marker["filename"]
        assert backup.exists()
        assert backup.stat().st_mode & 0o777 == 0o600
        assert marker["integrity"] == "ok"
        assert marker["size_bytes"] == backup.stat().st_size
        assert len(marker["sha256"]) == 64
    finally:
        writer.close()
    summary = ops_restore.verify_backup(backup, MIGRATIONS)
    assert summary["integrity"] == "ok"
    assert summary["tasks"]["jobs.queued"] == 2
    assert summary["budget"] == {
        "limit_micros": 5_000_000,
        "spent_micros": 120_000,
        "reserved_micros": 30_000,
        "unknown_micros": 0,
        "guard_state": "ok",
        "calls": 2,
    }
    restored_dir = tmp_path / "restore"
    restored_dir.mkdir()
    restored_dir.chmod(0o711)
    restored = restored_dir / "pocket48.sqlite3"
    result = ops_restore.restore_backup(
        backup,
        restored,
        MIGRATIONS,
        isolate=True,
        backup_dir=tmp_path / "preserve",
        service_user=local_test_identity,
    )
    assert result["restored"] is True
    assert result["production_target"] is False
    identity = pwd.getpwnam(local_test_identity)
    restored_stat = restored.stat()
    assert (restored_stat.st_uid, restored_stat.st_gid) == (
        identity.pw_uid,
        identity.pw_gid,
    )
    assert restored_stat.st_mode & 0o777 == 0o600
    assert restored.parent.stat().st_mode & 0o777 == 0o711
    assert ops_restore._permission_ok(
        restored, identity.pw_uid, identity.pw_gid, write=True
    )
    connection = sqlite3.connect(restored)
    try:
        states = dict(connection.execute("SELECT id, status FROM jobs"))
        assert states == {"job1": "queued", "wal-job": "queued"}
        assert connection.execute(
            "SELECT COUNT(*) FROM schema_migrations"
        ).fetchone()[0] == 45
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()


def test_corrupt_backup_is_rejected_and_target_is_untouched(tmp_path):
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"not a sqlite database")
    with pytest.raises(ops_restore.VerifyError):
        ops_restore.verify_backup(corrupt, MIGRATIONS)
    existing = tmp_path / "target.sqlite3"
    existing.write_bytes(b"original-target")
    with pytest.raises(ops_restore.VerifyError):
        ops_restore.restore_backup(
            corrupt, existing, MIGRATIONS, replace=True
        )
    assert existing.read_bytes() == b"original-target"


def test_existing_target_requires_replace(tmp_path):
    database = seed_db(tmp_path / "data" / "pocket48.sqlite3")
    backup_dir = tmp_path / "backups"
    assert run_backup(database, backup_dir).returncode == 0
    marker = json.loads(
        (backup_dir / "last-success.json").read_text(encoding="utf-8")
    )
    backup = backup_dir / marker["filename"]
    target = tmp_path / "target.sqlite3"
    target.write_bytes(b"keep")
    with pytest.raises(ops_restore.VerifyError, match="--replace"):
        ops_restore.restore_backup(backup, target, MIGRATIONS, isolate=True)
    assert target.read_bytes() == b"keep"


def test_migration_incompatibility_is_rejected(tmp_path):
    database = seed_db(tmp_path / "data" / "pocket48.sqlite3")
    backup_dir = tmp_path / "backups"
    assert run_backup(database, backup_dir).returncode == 0
    marker = json.loads(
        (backup_dir / "last-success.json").read_text(encoding="utf-8")
    )
    backup = backup_dir / marker["filename"]
    older_migrations = tmp_path / "older-migrations"
    older_migrations.mkdir()
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        if migration.name < "045":
            shutil.copyfile(migration, older_migrations / migration.name)
    with pytest.raises(ops_restore.VerifyError, match="incompatible"):
        ops_restore.verify_backup(backup, older_migrations)

    connection = sqlite3.connect(backup)
    try:
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES('999_future.sql', datetime('now'))"
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(ops_restore.VerifyError, match="999_future.sql"):
        ops_restore.verify_backup(backup, MIGRATIONS)


def test_inconsistent_budget_ledger_and_failed_restore_leave_target(tmp_path):
    database = seed_db(tmp_path / "data" / "pocket48.sqlite3")
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "UPDATE mobile_budget SET spent_micros=999999 WHERE id=1"
        )
        connection.commit()
    finally:
        connection.close()
    inconsistent = tmp_path / "inconsistent.sqlite3"
    shutil.copyfile(database, inconsistent)
    with pytest.raises(ops_restore.VerifyError, match="budget ledger"):
        ops_restore.verify_backup(inconsistent, MIGRATIONS)

    good_db = seed_db(tmp_path / "good" / "pocket48.sqlite3")
    backup_dir = tmp_path / "good-backups"
    assert run_backup(good_db, backup_dir).returncode == 0
    marker = json.loads(
        (backup_dir / "last-success.json").read_text(encoding="utf-8")
    )
    backup = backup_dir / marker["filename"]
    target_dir = tmp_path / "target-is-directory"
    target_dir.mkdir()
    with pytest.raises(ops_restore.VerifyError):
        ops_restore.restore_backup(
            backup, target_dir, MIGRATIONS, replace=True, isolate=True
        )
    assert target_dir.is_dir()
    assert not list(tmp_path.glob(".pocket48-restore-*.tmp"))
    # No stray restore temp files left next to the target directory either.
    assert not list(tmp_path.parent.glob(".pocket48-restore-*.tmp"))


def _systemctl_props_script(path: Path, active_state: str, sub_state: str, pid: int = 0) -> Path:
    path.write_text(
        "#!/bin/sh\n"
        "cat <<EOF\n"
        "LoadState=loaded\n"
        f"ActiveState={active_state}\n"
        f"SubState={sub_state}\n"
        f"MainPID={pid}\n"
        "ExecStart=\n"
        "WorkingDirectory=\n"
        "DropInPaths=\n"
        "EOF\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_production_restore_guard_requires_confirmation_and_stopped_services(
    tmp_path,
):
    database = seed_db(tmp_path / "data" / "pocket48.sqlite3")
    backup_dir = tmp_path / "backups"
    assert run_backup(database, backup_dir).returncode == 0
    marker = json.loads(
        (backup_dir / "last-success.json").read_text(encoding="utf-8")
    )
    backup = backup_dir / marker["filename"]
    production_db = tmp_path / "prod" / "pocket48.sqlite3"
    production_db.parent.mkdir()
    shutil.copyfile(database, production_db)
    original_bytes = production_db.read_bytes()
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    runtime_dir = tmp_path / "runtime"
    preserve_root = tmp_path / "preserve"
    common = dict(
        replace=True,
        production_db=production_db,
        protected_paths=[production_db.parent],
        backup_dir=preserve_root,
        runtime_dir=runtime_dir,
        proc_root=proc_root,
    )

    with pytest.raises(ops_restore.VerifyError, match="confirm-production"):
        ops_restore.restore_backup(backup, production_db, MIGRATIONS, **common)
    assert production_db.read_bytes() == original_bytes

    active_script = _systemctl_props_script(
        tmp_path / "systemctl-active", "active", "running", 1234
    )
    with pytest.raises(ops_restore.VerifyError, match="not confirmed stopped"):
        ops_restore.restore_backup(
            backup, production_db, MIGRATIONS,
            confirm_production=True,
            systemctl_bin=str(active_script),
            **common,
        )
    assert production_db.read_bytes() == original_bytes

    with pytest.raises(ops_restore.VerifyError, match="not confirmed stopped"):
        ops_restore.restore_backup(
            backup, production_db, MIGRATIONS,
            confirm_production=True,
            systemctl_bin="/nonexistent/systemctl",
            **common,
        )

    stopped_script = _systemctl_props_script(
        tmp_path / "systemctl-stopped", "inactive", "dead", 0
    )
    result = ops_restore.restore_backup(
        backup, production_db, MIGRATIONS,
        confirm_production=True,
        systemctl_bin=str(stopped_script),
        **common,
    )
    assert result["production_target"] is True
    assert result["target_kind"] == "production"
    assert ops_restore.verify_backup(production_db, MIGRATIONS)["integrity"] == "ok"
    assert not (runtime_dir / "ops-restore-maintenance").exists()


def test_corrupt_source_backup_fails_without_marker(tmp_path):
    bad_database = tmp_path / "data" / "pocket48.sqlite3"
    bad_database.parent.mkdir(parents=True)
    bad_database.write_bytes(b"not sqlite")
    backup_dir = tmp_path / "backups"
    result = run_backup(bad_database, backup_dir)
    assert result.returncode != 0
    assert not (backup_dir / "last-success.json").exists()
    assert not list(backup_dir.glob(".pocket48-*.tmp"))
