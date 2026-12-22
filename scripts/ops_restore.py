#!/usr/bin/env python3
"""Verify and safely restore a SQLite backup for the Pocket48 backend.

Verification is read-only: integrity, foreign keys, schema compatibility with
the target release migrations, task state sanity and budget ledger consistency.
Restore copies to a temporary file next to the target, re-verifies it, then
atomically replaces the target and removes stale WAL/SHM side files. The live
production database path is refused unless explicitly confirmed and all
services are stopped.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_PRODUCTION_DB = "/var/lib/pocket48-summarizer/pocket48.sqlite3"
SERVICE_UNITS = (
    "pocket48-web@blue.service",
    "pocket48-web@green.service",
    "pocket48-worker.service",
    "pocket48-voice-monitor.service",
)
MOBILE_JOB_STATES = {
    "queued",
    "transcribing",
    "normalizing",
    "summarizing",
    "highlighting",
    "completed",
    "failed",
    "partial_failed",
    "cancelling",
    "cancelled",
}


class VerifyError(RuntimeError):
    pass


def _connect_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=5.0,
        isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("BEGIN")
    return connection


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return bool(row and row[0])


def verify_backup(backup: Path, migrations_dir: Path) -> dict[str, Any]:
    if not backup.is_file():
        raise VerifyError("backup file does not exist")
    if backup.stat().st_size <= 0:
        raise VerifyError("backup file is empty")
    if not migrations_dir.is_dir():
        raise VerifyError("migrations directory does not exist")
    expected_migrations = {
        path.name for path in migrations_dir.glob("*.sql")
    }
    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_readonly(backup)
        integrity = connection.execute("PRAGMA integrity_check").fetchall()
        if len(integrity) != 1 or integrity[0][0] != "ok":
            raise VerifyError("backup integrity_check failed")
        foreign_keys = connection.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()
        if foreign_keys:
            raise VerifyError("backup foreign_key_check failed")
        if not _has_table(connection, "schema_migrations"):
            raise VerifyError("backup lacks schema_migrations")
        if not _has_table(connection, "users"):
            raise VerifyError("backup is not an initialized Pocket48 database")
        migrations = {
            str(row[0])
            for row in connection.execute(
                "SELECT version FROM schema_migrations"
            )
        }
        if not migrations:
            raise VerifyError("backup has no applied migrations")
        missing_in_target = sorted(
            name for name in migrations if name not in expected_migrations
        )
        if missing_in_target:
            raise VerifyError(
                "backup schema is newer or incompatible with target release "
                f"migrations: {missing_in_target[0]}"
            )
        table_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()[0]
        )
        task_counts: dict[str, int] = {}
        if _has_table(connection, "jobs"):
            for row in connection.execute(
                "SELECT status, COUNT(*) FROM jobs GROUP BY status"
            ):
                task_counts[f"jobs.{row[0]}"] = int(row[1])
        if _has_table(connection, "mobile_jobs"):
            for row in connection.execute(
                "SELECT state, COUNT(*) FROM mobile_jobs GROUP BY state"
            ):
                state = str(row[0])
                if state not in MOBILE_JOB_STATES:
                    raise VerifyError("backup has invalid mobile job state")
                task_counts[f"mobile_jobs.{state}"] = int(row[1])
            invalid_leases = connection.execute(
                "SELECT COUNT(*) FROM mobile_jobs WHERE "
                "(lease_owner IS NULL) != (lease_until_ms IS NULL)"
            ).fetchone()[0]
            if invalid_leases:
                raise VerifyError("backup has inconsistent mobile job leases")
        budget_summary: dict[str, Any] | None = None
        if _has_table(connection, "mobile_budget"):
            ledger = connection.execute(
                "SELECT currency, limit_micros, spent_micros, "
                "reserved_micros, unknown_micros, guard_state "
                "FROM mobile_budget WHERE id = 1"
            ).fetchone()
            calls_table = _has_table(connection, "mobile_budget_calls")
            call_count = (
                int(
                    connection.execute(
                        "SELECT COUNT(*) FROM mobile_budget_calls"
                    ).fetchone()[0]
                )
                if calls_table
                else 0
            )
            if ledger is None:
                if call_count:
                    raise VerifyError(
                        "budget ledger row is missing while calls exist"
                    )
            else:
                if (
                    ledger["currency"] != "CNY"
                    or int(ledger["limit_micros"]) <= 0
                    or int(ledger["spent_micros"]) < 0
                    or int(ledger["reserved_micros"]) < 0
                    or int(ledger["unknown_micros"]) < 0
                    or ledger["guard_state"] not in ("ok", "fail_closed")
                ):
                    raise VerifyError("budget ledger row is invalid")
                if calls_table:
                    sums = connection.execute(
                        """SELECT
                        coalesce(sum(CASE WHEN state='calling' THEN reserved_micros ELSE 0 END),0),
                        coalesce(sum(CASE WHEN state='unknown' THEN reserved_micros ELSE 0 END),0),
                        coalesce(sum(CASE WHEN state='settled' THEN actual_micros ELSE 0 END),0)
                        FROM mobile_budget_calls"""
                    ).fetchone()
                    if (
                        int(sums[0]) != int(ledger["reserved_micros"])
                        or int(sums[1]) != int(ledger["unknown_micros"])
                        or int(sums[2]) != int(ledger["spent_micros"])
                    ):
                        raise VerifyError(
                            "budget ledger is inconsistent with calls"
                        )
                budget_summary = {
                    "limit_micros": int(ledger["limit_micros"]),
                    "spent_micros": int(ledger["spent_micros"]),
                    "reserved_micros": int(ledger["reserved_micros"]),
                    "unknown_micros": int(ledger["unknown_micros"]),
                    "guard_state": str(ledger["guard_state"]),
                    "calls": call_count,
                }
        if _has_table(connection, "mobile_g4b_authorization"):
            row = connection.execute(
                "SELECT state, job_id, owner_id, claimed_ms "
                "FROM mobile_g4b_authorization WHERE id = 1"
            ).fetchone()
            if row is not None:
                if row["state"] not in ("available", "consumed"):
                    raise VerifyError("invalid one-shot authorization state")
                populated = (
                    row["job_id"] is not None
                    and row["owner_id"] is not None
                    and row["claimed_ms"] is not None
                )
                if row["state"] == "available" and populated:
                    raise VerifyError(
                        "inconsistent one-shot authorization state"
                    )
                if row["state"] == "consumed" and not populated:
                    raise VerifyError(
                        "inconsistent one-shot authorization state"
                    )
        return {
            "backup": str(backup),
            "integrity": "ok",
            "foreign_keys": 0,
            "tables": table_count,
            "migrations": len(migrations),
            "latest_migration": max(migrations),
            "tasks": task_counts,
            "budget": budget_summary,
        }
    except sqlite3.Error as exc:
        raise VerifyError(f"backup unreadable or corrupt: {exc}") from exc
    finally:
        if connection is not None:
            with contextlib.suppress(sqlite3.Error):
                connection.execute("ROLLBACK")
            with contextlib.suppress(sqlite3.Error):
                connection.close()


def _systemctl_active(unit: str, systemctl_bin: str) -> bool | None:
    resolved = (
        systemctl_bin
        if os.path.sep in systemctl_bin
        else shutil.which(systemctl_bin)
    )
    if not resolved or not Path(resolved).exists():
        return None
    try:
        result = subprocess.run(
            [resolved, "is-active", "--quiet", unit],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.returncode == 0


def restore_backup(
    backup: Path,
    target: Path,
    migrations_dir: Path,
    *,
    replace: bool = False,
    confirm_production: bool = False,
    production_db: Path = Path(DEFAULT_PRODUCTION_DB),
    systemctl_bin: str = "systemctl",
) -> dict[str, Any]:
    started = time.monotonic()
    verification = verify_backup(backup, migrations_dir)
    target_resolved = target.resolve(strict=False)
    production_resolved = production_db.resolve(strict=False)
    is_production = target_resolved == production_resolved
    if is_production:
        if not confirm_production:
            raise VerifyError(
                "refusing to restore over the production database without "
                "--confirm-production"
            )
        active_units: list[str] = []
        unknown_units: list[str] = []
        for unit in SERVICE_UNITS:
            active = _systemctl_active(unit, systemctl_bin)
            if active is None:
                unknown_units.append(unit)
            elif active:
                active_units.append(unit)
        if active_units:
            raise VerifyError(
                "refusing to overwrite a running production database; stop "
                "services first: " + ", ".join(active_units)
            )
        if unknown_units:
            raise VerifyError(
                "cannot confirm production services are stopped: "
                + ", ".join(unknown_units)
            )
    if target.exists() and not replace:
        raise VerifyError("target exists; pass --replace to overwrite")
    target.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=".pocket48-restore-", suffix=".tmp", dir=target.parent
    )
    os.close(file_descriptor)
    temporary = Path(temporary_name)
    removed_side_files: list[str] = []
    try:
        shutil.copyfile(backup, temporary)
        os.chmod(temporary, 0o600)
        # Verify the copied file again before touching the target.
        verify_backup(temporary, migrations_dir)
        os.replace(temporary, target)
        os.chmod(target, 0o600)
        for suffix in ("-wal", "-shm"):
            side = Path(str(target) + suffix)
            if side.exists():
                side.unlink()
                removed_side_files.append(side.name)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise
    return {
        "restored": True,
        "target": str(target),
        "production_target": is_production,
        "removed_side_files": removed_side_files,
        "verification": verification,
        "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    verify = subparsers.add_parser("verify")
    verify.add_argument("--backup", type=Path, required=True)
    verify.add_argument("--migrations-dir", type=Path, required=True)
    verify.add_argument("--json", action="store_true")
    restore = subparsers.add_parser("restore")
    restore.add_argument("--backup", type=Path, required=True)
    restore.add_argument("--target", type=Path, required=True)
    restore.add_argument("--migrations-dir", type=Path, required=True)
    restore.add_argument("--replace", action="store_true")
    restore.add_argument("--confirm-production", action="store_true")
    restore.add_argument(
        "--production-db",
        type=Path,
        default=Path(DEFAULT_PRODUCTION_DB),
    )
    restore.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            result = verify_backup(args.backup, args.migrations_dir)
        else:
            result = restore_backup(
                args.backup,
                args.target,
                args.migrations_dir,
                replace=args.replace,
                confirm_production=args.confirm_production,
                production_db=args.production_db,
                systemctl_bin=os.environ.get(
                    "POCKET48_SYSTEMCTL_BIN", "systemctl"
                ),
            )
    except (VerifyError, OSError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print(
            "OK: backup verified"
            if args.command == "verify"
            else f"OK: restored {result['target']} in {result['duration_ms']} ms"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
