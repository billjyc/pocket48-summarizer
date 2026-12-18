"""Read-only safety gate for mobile AI work before restart, slot switch or deploy.

Uses a SQLite read-only connection (URI mode=ro) with a single read snapshot so
WAL content is observed consistently without checkpointing or deleting WAL
files. Any unreadable, locked, corrupt or inconsistent database fails closed.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

EXIT_SAFE = 0
EXIT_UNSAFE = 2
EXIT_BAD_DB = 3
EXIT_USAGE = 64


def unsafe(message: str) -> None:
    print(f"NOT SAFE: {message}", file=sys.stderr)
    raise SystemExit(EXIT_BAD_DB)


def parse_args(argv: list[str]) -> tuple[str, bool]:
    database = ""
    first_deploy = False
    for arg in argv:
        if arg == "--first-deploy":
            first_deploy = True
        elif arg.startswith("-"):
            print("unknown option", file=sys.stderr)
            raise SystemExit(EXIT_USAGE)
        elif not database:
            database = arg
        else:
            print("usage error", file=sys.stderr)
            raise SystemExit(EXIT_USAGE)
    database = database or os.environ.get("DATABASE_PATH", "")
    if not database:
        print(
            "usage: mobile-preflight.sh <sqlite-path> [--first-deploy]",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_USAGE)
    return database, first_deploy


def run(database_path: str, first_deploy: bool) -> None:
    path = Path(database_path)
    if not path.exists():
        if first_deploy:
            print("first deploy: no database at the expected path; nothing to drain")
            return
        unsafe(
            "database not found at the expected path (use --first-deploy only "
            "for an explicit empty first deployment)"
        )
    if not path.is_file() or not os.access(path, os.R_OK):
        unsafe("database path is not a readable file")
    try:
        size = path.stat().st_size
    except OSError:
        unsafe("database path is not a readable file")
    if size == 0:
        if first_deploy:
            print("first deploy: database file has no schema yet; nothing to drain")
            return
        unsafe("file exists but is not an initialized Pocket48 database (wrong path?)")

    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=2.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 2000")
        connection.execute("BEGIN")

        integrity_rows = connection.execute("PRAGMA quick_check").fetchall()
        if len(integrity_rows) != 1 or integrity_rows[0][0] != "ok":
            unsafe("database integrity check failed")

        def has_table(name: str) -> bool:
            row = connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            return bool(row[0])

        if not has_table("schema_migrations"):
            if first_deploy:
                print("first deploy: database file has no schema yet; nothing to drain")
                return
            unsafe(
                "file exists but is not an initialized Pocket48 database (wrong path?)"
            )
        migrations = connection.execute(
            "SELECT COUNT(*) FROM schema_migrations"
        ).fetchone()[0]
        if not migrations:
            if first_deploy:
                print("first deploy: database file has no schema yet; nothing to drain")
                return
            unsafe(
                "file exists but is not an initialized Pocket48 database (wrong path?)"
            )
        if not has_table("users"):
            unsafe(
                "file exists but is not an initialized Pocket48 database (wrong path?)"
            )
        versions = {
            str(row[0])
            for row in connection.execute("SELECT version FROM schema_migrations")
        }
        if not any(
            version == "043" or version.startswith("043_") for version in versions
        ):
            unsafe("migration 043_mobile_budget.sql has not been applied")

        now_ms = time.time_ns() // 1_000_000
        checks = (
            (
                "mobile_jobs_active",
                "mobile_jobs",
                (
                    "state IN ('queued','transcribing','normalizing',"
                    "'summarizing','highlighting','cancelling')"
                ),
                (),
            ),
            (
                "mobile_jobs_leased",
                "mobile_jobs",
                "lease_until_ms > ?",
                (now_ms,),
            ),
            (
                "mobile_stages_in_flight_or_unknown",
                "mobile_stages",
                "submit_state IN ('submitting','submitted','unknown')",
                (),
            ),
            (
                "mobile_summary_nodes_calling_or_unknown",
                "mobile_summary_nodes",
                "state IN ('calling','unknown')",
                (),
            ),
            (
                "mobile_highlight_calls_calling_or_unknown",
                "mobile_highlight_calls",
                "state IN ('calling','unknown')",
                (),
            ),
            (
                "mobile_budget_calls_calling_or_unknown",
                "mobile_budget_calls",
                "state IN ('calling','unknown')",
                (),
            ),
        )
        total = 0
        report: list[str] = []
        for name, table, where, params in checks:
            if not has_table(table):
                report.append(f"{name}=absent")
                continue
            row = connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {where}", params
            ).fetchone()
            value = int(row[0])
            report.append(f"{name}={value}")
            total += value

        budget_present = has_table("mobile_budget")
        calls_present = has_table("mobile_budget_calls")
        if not budget_present or not calls_present:
            unsafe("budget ledger tables are missing after migration 043")
        guard_blocked = False
        ledger = connection.execute(
            "SELECT * FROM mobile_budget WHERE id = 1"
        ).fetchone()
        call_count = connection.execute(
            "SELECT COUNT(*) FROM mobile_budget_calls"
        ).fetchone()[0]
        if ledger is None:
            if call_count:
                unsafe("budget ledger row is missing while calls exist")
        else:
            if (
                ledger["currency"] != "CNY"
                or ledger["limit_micros"] <= 0
                or ledger["spent_micros"] < 0
                or ledger["reserved_micros"] < 0
                or ledger["unknown_micros"] < 0
                or ledger["guard_state"] not in ("ok", "fail_closed")
            ):
                unsafe("budget ledger is invalid")
            sums = connection.execute(
                """SELECT
                coalesce(sum(CASE WHEN state='calling' THEN reserved_micros ELSE 0 END),0),
                coalesce(sum(CASE WHEN state='unknown' THEN reserved_micros ELSE 0 END),0),
                coalesce(sum(CASE WHEN state='settled' THEN actual_micros ELSE 0 END),0)
                FROM mobile_budget_calls"""
            ).fetchone()
            if (
                sums[0] != ledger["reserved_micros"]
                or sums[1] != ledger["unknown_micros"]
                or sums[2] != ledger["spent_micros"]
            ):
                unsafe("budget ledger is inconsistent with calls")
            guard_blocked = ledger["guard_state"] != "ok"

        print(" ".join(report))
        if guard_blocked:
            print(
                "NOT SAFE: budget guard is fail_closed; resolve before restart",
                file=sys.stderr,
            )
            raise SystemExit(EXIT_UNSAFE)
        if total != 0:
            print(
                "NOT SAFE: wait for drain or resolve unknown calls; "
                "do not restart or switch slots",
                file=sys.stderr,
            )
            raise SystemExit(EXIT_UNSAFE)
    except sqlite3.Error:
        unsafe("database unreadable or corrupt")
    finally:
        if connection is not None:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            connection.close()


def main() -> None:
    database, first_deploy = parse_args(sys.argv[1:])
    run(database, first_deploy)


if __name__ == "__main__":
    main()
