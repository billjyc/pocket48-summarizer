#!/usr/bin/env python3
"""Verify, audit and safely restore a SQLite backup for Pocket48.

Safety model (RELEASE-03-REVIEW-FIX-01):
- Targets are classified as confirmed production, confirmed isolated
  (``--isolate``) or unknown; unknown targets refuse destructive overwrite and
  ``--isolate`` cannot override a protected production path/alias.
- Production targets require all writer units explicitly stopped (only
  loaded/inactive/dead with MainPID 0 is accepted), no process holding the
  database, an exclusive operation lock and an explicit confirmation.
- Before switching, the current database is verified/preserved, external
  side-effect differences (budget, authorization, tasks, uploads/OSS refs) are
  audited and normal production restore is blocked when differences exist or
  the current DB cannot be read. Disaster recovery requires explicit
  authorization/plan flags and installs a persistent gate beside the database
  that keeps paid capabilities off until manual reconciliation.
- Restore runs as staged operations with ownership/access checks, WAL/SHM
  quarantine, atomic replace, post-switch verification and explicit
  pre-switch/post-switch failure outcomes.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import os
import pwd
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from pocket48_summarizer import ops_profile  # noqa: E402
from pocket48_summarizer.config import MAX_MOBILE_BUDGET_CNY  # noqa: E402
from pocket48_summarizer.mobile.safety_gate import (  # noqa: E402
    GATE_FILENAME,
    restore_gate_payload,
)

DEFAULT_PRODUCTION_DB = "/var/lib/pocket48-summarizer/pocket48.sqlite3"
BUILTIN_PROTECTED_ROOTS = (
    "/var/lib/pocket48-mobile",
    "/var/lib/pocket48-summarizer",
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
OSS_REFERENCE_TABLES = {
    "jobs": (("id",), ("oss_object_key",)),
    "video_clips": (("job_id", "timeline_index"), ("oss_object_key",)),
    "video_clip_exports": (
        ("id",),
        ("oss_object_key", "ai_cover_final_oss_object_key"),
    ),
    "ai_cover_assets": (
        ("id",),
        ("background_oss_object_key", "final_oss_object_key"),
    ),
    "room_voice_processing_jobs": (
        ("session_id",),
        ("oss_object_key",),
    ),
}


class VerifyError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        stage: str = "verify",
        outcome: str = "pre_switch_failed",
        switched: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.outcome = outcome
        self.switched = switched
        self.details = details or {}


# ---------------------------------------------------------------------------
# Backup verification
# ---------------------------------------------------------------------------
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


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row[1])
        for row in connection.execute(f"PRAGMA table_info({table})")
    }


AUTHORIZATION_GRANT_FIELDS = (
    "policy",
    "generation",
    "state",
    "authorization_reference",
    "authorized_scope_json",
    "max_budget_micros",
    "job_id",
    "owner_id",
    "created_ms",
    "claimed_ms",
    "consumed_ms",
    "expires_ms",
    "created_by",
    "revoked_ms",
    "revoked_by",
    "revoke_reason",
    "issue_key",
    "request_digest",
)
AUTHORIZATION_EVENT_FIELDS = ("grant_id", "event", "actor", "detail", "created_ms")
AUTHORIZATION_MAX_BUDGET_MICROS = int(MAX_MOBILE_BUDGET_CNY * 1_000_000)


def _authorization_snapshot(connection: sqlite3.Connection) -> dict[str, Any]:
    snapshot: dict[str, Any] = {"grants": {}, "events": {}, "errors": []}
    if not _has_table(connection, "mobile_authorization_grants"):
        return snapshot
    errors: list[str] = snapshot["errors"]
    max_budget = AUTHORIZATION_MAX_BUDGET_MICROS
    grants: dict[str, dict[str, Any]] = {}
    generations: list[int] = []
    rows = connection.execute(
        "SELECT grant_id, "
        + ", ".join(AUTHORIZATION_GRANT_FIELDS)
        + " FROM mobile_authorization_grants"
    ).fetchall()
    for row in rows:
        grant_id = row["grant_id"]
        if not isinstance(grant_id, str) or not 1 <= len(grant_id) <= 128:
            errors.append("invalid authorization grant id")
            continue
        grant = {"grant_id": grant_id}
        for field in AUTHORIZATION_GRANT_FIELDS:
            grant[field] = row[field]
        grants[grant_id] = grant
        generation = grant["generation"]
        if type(generation) is not int or generation <= 0:
            errors.append("invalid authorization grant generation")
        else:
            generations.append(generation)
        if grant["policy"] not in ("g4b-one-job-v1", "g4b-multi-grant-v2"):
            errors.append("invalid authorization grant policy")
        if grant["state"] not in ("available", "consumed", "revoked", "expired"):
            errors.append("invalid authorization grant state")
        if (
            not isinstance(grant["authorization_reference"], str)
            or not 1 <= len(grant["authorization_reference"]) <= 200
        ):
            errors.append("invalid authorization grant reference")
        if (
            not isinstance(grant["created_by"], str)
            or not 1 <= len(grant["created_by"]) <= 64
        ):
            errors.append("invalid authorization grant creator")
        budget = grant["max_budget_micros"]
        if type(budget) is not int or not 0 < budget <= max_budget:
            errors.append("invalid authorization grant budget")
        created = grant["created_ms"]
        expires = grant["expires_ms"]
        if (
            type(created) is not int
            or type(expires) is not int
            or expires <= created
        ):
            errors.append("invalid authorization grant bounds")
        try:
            scope = json.loads(grant["authorized_scope_json"])
        except (TypeError, ValueError):
            scope = None
        if (
            not isinstance(scope, dict)
            or set(scope) != {"analysis", "highlight_reanalysis", "highlights"}
            or any(type(value) is not bool for value in scope.values())
            or scope.get("analysis") is not True
            or (scope.get("highlight_reanalysis") and not scope.get("highlights"))
        ):
            errors.append("invalid authorization grant scope")
        state = grant["state"]
        populated = (
            grant["job_id"] is not None
            and grant["owner_id"] is not None
            and grant["claimed_ms"] is not None
            and grant["consumed_ms"] is not None
        )
        revoked = (
            grant["revoked_ms"] is not None
            and grant["revoked_by"] is not None
            and grant["revoke_reason"] is not None
        )
        if state == "available":
            if populated or revoked or grant["policy"] != "g4b-multi-grant-v2":
                errors.append("inconsistent authorization grant state")
        elif state == "consumed":
            if not populated or revoked:
                errors.append("inconsistent authorization grant state")
            else:
                if (
                    not isinstance(grant["job_id"], str)
                    or not grant["job_id"]
                    or not isinstance(grant["owner_id"], str)
                    or not grant["owner_id"]
                    or type(grant["claimed_ms"]) is not int
                    or type(grant["consumed_ms"]) is not int
                ):
                    errors.append("invalid consumed authorization grant")
                elif _has_table(connection, "mobile_jobs"):
                    job = connection.execute(
                        "SELECT owner_id FROM mobile_jobs WHERE id=?",
                        (grant["job_id"],),
                    ).fetchone()
                    if job is None or job["owner_id"] != grant["owner_id"]:
                        errors.append(
                            "authorization grant job or owner mismatch"
                        )
                    elif _has_table(connection, "users"):
                        owner = connection.execute(
                            "SELECT 1 FROM users WHERE id=?",
                            (grant["owner_id"],),
                        ).fetchone()
                        if owner is None:
                            errors.append("authorization grant owner missing")
                else:
                    errors.append("authorization grant job table missing")
        elif state == "revoked":
            if populated or not revoked:
                errors.append("inconsistent authorization grant state")
            elif not (
                isinstance(grant["revoked_by"], str)
                and 1 <= len(grant["revoked_by"]) <= 64
                and isinstance(grant["revoke_reason"], str)
                and 1 <= len(grant["revoke_reason"]) <= 500
            ):
                errors.append("invalid revoked authorization grant")
        elif state == "expired" and (populated or revoked):
            # terminal expired rows keep all job/owner/revocation columns NULL
            errors.append("inconsistent authorization grant state")
        issue_key = grant["issue_key"]
        digest = grant["request_digest"]
        if (issue_key is None) != (digest is None):
            errors.append("inconsistent authorization grant idempotency metadata")
        if issue_key is not None and (
            not isinstance(issue_key, str)
            or not 1 <= len(issue_key) <= 128
            or not isinstance(digest, str)
            or len(digest) != 64
            or any(ch not in "0123456789abcdef" for ch in digest)
        ):
            errors.append("invalid authorization grant idempotency metadata")
    if sorted(generations) != list(range(1, len(generations) + 1)):
        errors.append("authorization grant generations are not contiguous")
    events: dict[int, dict[str, Any]] = {}
    if not _has_table(connection, "mobile_authorization_events"):
        errors.append("authorization events table missing")
    else:
        for row in connection.execute(
            "SELECT id, "
            + ", ".join(AUTHORIZATION_EVENT_FIELDS)
            + " FROM mobile_authorization_events ORDER BY id"
        ).fetchall():
            event_id = row["id"]
            if type(event_id) is not int:
                errors.append("invalid authorization event id")
                continue
            event = {"id": event_id}
            for field in AUTHORIZATION_EVENT_FIELDS:
                event[field] = row[field]
            events[event_id] = event
            if event["grant_id"] not in grants:
                errors.append("authorization event references unknown grant")
            if event["event"] not in (
                "issued",
                "consumed",
                "revoked",
                "expired",
            ):
                errors.append("invalid authorization event kind")
            if (
                not isinstance(event["grant_id"], str)
                or not event["grant_id"]
                or not isinstance(event["actor"], str)
                or not 1 <= len(event["actor"]) <= 64
                or not isinstance(event["detail"], str)
                or not 1 <= len(event["detail"]) <= 1000
                or type(event["created_ms"]) is not int
            ):
                errors.append("invalid authorization event row")
    events_by_grant: dict[str, set[str]] = {}
    for event in events.values():
        events_by_grant.setdefault(str(event["grant_id"]), set()).add(
            str(event["event"])
        )
    for grant_id, grant in grants.items():
        kinds = events_by_grant.get(grant_id, set())
        required = {
            "available": "issued",
            "consumed": "consumed",
            "revoked": "revoked",
            "expired": "expired",
        }[grant["state"]]
        if not kinds:
            errors.append("authorization grant missing audit events")
        elif required not in kinds:
            errors.append("authorization grant missing state audit event")
    snapshot["grants"] = grants
    snapshot["events"] = events
    return snapshot


def verify_backup(backup: Path, migrations_dir: Path) -> dict[str, Any]:
    if not backup.is_file():
        raise VerifyError("backup file does not exist")
    if backup.stat().st_size <= 0:
        raise VerifyError("backup file is empty")
    if not migrations_dir.is_dir():
        raise VerifyError("migrations directory does not exist")
    expected_migrations = {path.name for path in migrations_dir.glob("*.sql")}
    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_readonly(backup)
        integrity = connection.execute("PRAGMA integrity_check").fetchall()
        if len(integrity) != 1 or integrity[0][0] != "ok":
            raise VerifyError("backup integrity_check failed")
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_keys:
            raise VerifyError("backup foreign_key_check failed")
        if not _has_table(connection, "schema_migrations"):
            raise VerifyError("backup lacks schema_migrations")
        if not _has_table(connection, "users"):
            raise VerifyError("backup is not an initialized Pocket48 database")
        migrations = {
            str(row[0])
            for row in connection.execute("SELECT version FROM schema_migrations")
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
        review_summary: dict[str, Any] | None = None
        if _has_table(connection, "mobile_highlight_reviews"):
            review_count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM mobile_highlight_reviews"
                ).fetchone()[0]
            )
            created_column = "r.created_ms" if "created_ms" in _columns(
                connection, "mobile_highlight_reviews"
            ) else "r.updated_at_ms"
            invalid_reviews = connection.execute(
                f"""SELECT COUNT(*) FROM mobile_highlight_reviews r
                JOIN mobile_jobs j ON j.id = r.job_id
                WHERE r.owner_id != j.owner_id
                   OR r.status NOT IN ('pending','adopted','rejected')
                   OR r.base_result_version <= 0 OR r.result_version <= 0
                   OR r.review_version <= 0 OR r.updated_at_ms < 0
                   OR {created_column} < 0
                   OR ((r.edited_start_ms IS NULL) != (r.edited_end_ms IS NULL))
                   OR (r.edited_start_ms IS NOT NULL AND
                       (r.edited_start_ms < 0 OR r.edited_end_ms <= r.edited_start_ms))"""
            ).fetchone()[0]
            if int(invalid_reviews) > 0:
                raise VerifyError("backup has invalid mobile highlight reviews")
            review_summary = {"count": review_count}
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
        if _has_table(connection, "mobile_authorization_grants"):
            snapshot = _authorization_snapshot(connection)
            if snapshot["errors"]:
                raise VerifyError(snapshot["errors"][0])
            available = sum(
                1
                for grant in snapshot["grants"].values()
                if grant["state"] == "available"
            )
            if available > 1:
                raise VerifyError("multiple available authorization grants")
        return {
            "backup": str(backup),
            "integrity": "ok",
            "foreign_keys": 0,
            "tables": table_count,
            "migrations": len(migrations),
            "latest_migration": max(migrations),
            "migration_names": sorted(migrations),
            "tasks": task_counts,
            "budget": budget_summary,
            "highlight_reviews": review_summary,
        }
    except sqlite3.Error as exc:
        raise VerifyError(f"backup unreadable or corrupt: {exc}") from exc
    finally:
        if connection is not None:
            with contextlib.suppress(sqlite3.Error):
                connection.execute("ROLLBACK")
            with contextlib.suppress(sqlite3.Error):
                connection.close()


# ---------------------------------------------------------------------------
# External side-effect diff audit (current vs restore point)
# ---------------------------------------------------------------------------
def _map_rows(
    connection: sqlite3.Connection,
    table: str,
    key_columns: tuple[str, ...],
    value_expression: str,
) -> dict[tuple[Any, ...], tuple[Any, ...]]:
    if not _has_table(connection, table):
        return {}
    rows = connection.execute(
        f"SELECT {', '.join(key_columns)}, {value_expression} FROM {table}"
    ).fetchall()
    result: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    key_len = len(key_columns)
    for row in rows:
        result[tuple(row[:key_len])] = tuple(row[key_len:])
    return result


def _diff_counts(current, backup) -> dict[str, int]:
    current_keys = set(current)
    backup_keys = set(backup)
    changed = {
        key
        for key in current_keys & backup_keys
        if current[key] != backup[key]
    }
    return {
        "added_in_current": len(current_keys - backup_keys),
        "removed_in_current": len(backup_keys - current_keys),
        "changed": len(changed),
    }


def _state_counts(
    rows: dict[tuple[Any, ...], tuple[Any, ...]],
    keys: set[tuple[Any, ...]],
    state_index: int,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for key in keys:
        value = rows.get(key)
        if value is None:
            continue
        state = str(value[state_index])
        counts[state] = counts.get(state, 0) + 1
    return counts


def audit_restore_diff(current_db: Path, backup_db: Path) -> dict[str, Any]:
    """Compare current DB against backup and report external side effects.

    Uses only real schema columns and never emits keys, user IDs, provider
    request IDs, object keys or transcript content.
    """
    report: dict[str, Any] = {
        "current_readable": False,
        "backup_readable": False,
        "unknown": False,
        "unknown_reason": "",
        "blocking": False,
        "diff_found": False,
        "categories": {},
        "external_unverified": [
            "provider_billing",
            "oss_object_existence",
            "in_flight_remote_calls",
        ],
        "external_reconciliation_required": True,
        "fully_verified": False,
        "summary": [],
    }
    if not current_db.exists():
        report["unknown"] = True
        report["unknown_reason"] = "current_database_missing"
        report["blocking"] = True
        report["summary"].append("current database missing: side effects unknown")
        return report
    current = None
    backup = None
    try:
        try:
            current = _connect_readonly(current_db)
            if current.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("quick_check failed")
            report["current_readable"] = True
        except (sqlite3.Error, OSError):
            report["unknown"] = True
            report["unknown_reason"] = "current_database_unreadable"
            report["blocking"] = True
            report["summary"].append(
                "current database corrupt/unreadable: side effects UNKNOWN"
            )
        backup = _connect_readonly(backup_db)
        report["backup_readable"] = True
        if not report["current_readable"]:
            return report

        categories = report["categories"]
        # Budget ledger and calls.
        ledger_expr = (
            "currency, limit_micros, spent_micros, reserved_micros, "
            "unknown_micros, guard_state, pricing_version"
        )
        ledger_current = (
            _map_rows(current, "mobile_budget", ("id",), ledger_expr)
            if _has_table(current, "mobile_budget")
            else {}
        )
        ledger_backup = (
            _map_rows(backup, "mobile_budget", ("id",), ledger_expr)
            if _has_table(backup, "mobile_budget")
            else {}
        )
        ledger_changed = {
            key
            for key in set(ledger_current) | set(ledger_backup)
            if ledger_current.get(key) != ledger_backup.get(key)
        }
        categories["budget_ledger_changed"] = bool(ledger_changed)

        calls_current = _map_rows(
            current,
            "mobile_budget_calls",
            ("call_key",),
            "state, reserved_micros, actual_micros",
        )
        calls_backup = _map_rows(
            backup,
            "mobile_budget_calls",
            ("call_key",),
            "state, reserved_micros, actual_micros",
        )
        call_diff = _diff_counts(calls_current, calls_backup)
        added_keys = set(calls_current) - set(calls_backup)
        removed_keys = set(calls_backup) - set(calls_current)
        changed_keys = {
            key
            for key in set(calls_current) & set(calls_backup)
            if calls_current[key] != calls_backup[key]
        }
        settled_delta = 0
        for key in set(calls_current) | set(calls_backup):
            cur = calls_current.get(key)
            bak = calls_backup.get(key)
            settled_delta += int((cur[2] if cur else 0) or 0)
            settled_delta -= int((bak[2] if bak else 0) or 0)
        categories["budget_calls"] = {
            "added": call_diff["added_in_current"],
            "added_by_state": _state_counts(calls_current, added_keys, 0),
            "removed_in_current": call_diff["removed_in_current"],
            "state_or_amount_changed": len(changed_keys),
            "settled_actual_delta_micros": settled_delta,
        }

        # One-shot authorization.
        auth_current = _map_rows(
            current,
            "mobile_g4b_authorization",
            ("id",),
            "state, job_id, owner_id, claimed_ms",
        )
        auth_backup = _map_rows(
            backup,
            "mobile_g4b_authorization",
            ("id",),
            "state, job_id, owner_id, claimed_ms",
        )
        auth_transitions: dict[str, int] = {}
        for key in set(auth_current) | set(auth_backup):
            cur = auth_current.get(key)
            bak = auth_backup.get(key)
            if cur != bak:
                cur_state = str(cur[0]) if cur else "absent"
                bak_state = str(bak[0]) if bak else "absent"
                label = f"{cur_state}->{bak_state}"
                auth_transitions[label] = auth_transitions.get(label, 0) + 1
        grants_snapshot_current = _authorization_snapshot(current)
        grants_snapshot_backup = _authorization_snapshot(backup)
        grants_current = grants_snapshot_current["grants"]
        grants_backup = grants_snapshot_backup["grants"]
        grant_diff = _diff_counts(grants_current, grants_backup)
        grant_transitions: dict[str, int] = {}
        grant_field_changes = 0
        for key in set(grants_current) | set(grants_backup):
            cur = grants_current.get(key)
            bak = grants_backup.get(key)
            if cur == bak:
                continue
            cur_state = str(cur["state"]) if cur else "absent"
            bak_state = str(bak["state"]) if bak else "absent"
            label = f"{cur_state}->{bak_state}"
            grant_transitions[label] = grant_transitions.get(label, 0) + 1
            if cur is not None and bak is not None:
                grant_field_changes += sum(
                    1
                    for field in AUTHORIZATION_GRANT_FIELDS
                    if cur.get(field) != bak.get(field)
                )
        events_current = grants_snapshot_current["events"]
        events_backup = grants_snapshot_backup["events"]
        event_diff = _diff_counts(events_current, events_backup)
        grant_errors = len(grants_snapshot_current["errors"])
        grants_changed = any(
            int(grant_diff[field] or 0) > 0
            for field in ("added_in_current", "removed_in_current", "changed")
        )
        events_changed = any(
            int(event_diff[field] or 0) > 0
            for field in ("added_in_current", "removed_in_current", "changed")
        )
        categories["authorization"] = {
            "changed": (
                bool(auth_transitions)
                or grants_changed
                or events_changed
                or grant_errors > 0
            ),
            "restore_transitions": auth_transitions,
            "grants_changed": grants_changed,
            "grant_restore_transitions": grant_transitions,
            "grants": {
                **grant_diff,
                "field_changes": grant_field_changes,
                "current_integrity_errors": grant_errors,
            },
            "events": {
                **event_diff,
                "changed_any": events_changed,
                "current_integrity_errors": len(
                    grants_snapshot_current["errors"]
                ),
            },
            "events_changed": events_changed,
        }

        # Jobs / stages / supplier identifiers / results.
        jobs_current = _map_rows(
            current, "mobile_jobs", ("id",), "state, result_version"
        )
        jobs_backup = _map_rows(
            backup, "mobile_jobs", ("id",), "state, result_version"
        )
        categories["jobs"] = _diff_counts(jobs_current, jobs_backup)

        stages_current = _map_rows(
            current,
            "mobile_stages",
            ("job_id", "stage", "attempt"),
            "submit_state, remote_id IS NOT NULL",
        )
        stages_backup = _map_rows(
            backup,
            "mobile_stages",
            ("job_id", "stage", "attempt"),
            "submit_state, remote_id IS NOT NULL",
        )
        categories["cloud_tasks"] = _diff_counts(
            stages_current, stages_backup
        )
        categories["cloud_tasks"]["remote_id_added"] = sum(
            1
            for key in set(stages_current) - set(stages_backup)
            if stages_current[key][1]
        )

        summary_current = _map_rows(
            current,
            "mobile_summary_nodes",
            ("job_id", "version", "level", "node_index"),
            "state",
        )
        summary_backup = _map_rows(
            backup,
            "mobile_summary_nodes",
            ("job_id", "version", "level", "node_index"),
            "state",
        )
        categories["summary_nodes"] = _diff_counts(
            summary_current, summary_backup
        )
        highlights_current = _map_rows(
            current,
            "mobile_highlight_calls",
            ("job_id", "scan_digest", "block_no", "attempt"),
            "state",
        )
        highlights_backup = _map_rows(
            backup,
            "mobile_highlight_calls",
            ("job_id", "scan_digest", "block_no", "attempt"),
            "state",
        )
        categories["highlight_calls"] = _diff_counts(
            highlights_current, highlights_backup
        )
        result_expr = (
            "created_ms, length(CAST(payload_json AS BLOB))"
            if _has_table(current, "mobile_results")
            and _has_table(backup, "mobile_results")
            else "1"
        )
        results_current = _map_rows(
            current,
            "mobile_results",
            ("job_id", "result_version"),
            result_expr,
        )
        results_backup = _map_rows(
            backup,
            "mobile_results",
            ("job_id", "result_version"),
            result_expr,
        )
        categories["results"] = _diff_counts(results_current, results_backup)
        reviews_expr = (
            "owner_id, status, edited_start_ms, edited_end_ms, "
            "base_result_version, result_version, review_version, updated_at_ms"
            if _has_table(current, "mobile_highlight_reviews")
            and _has_table(backup, "mobile_highlight_reviews")
            else "1"
        )
        reviews_current = _map_rows(
            current,
            "mobile_highlight_reviews",
            ("job_id", "highlight_id"),
            reviews_expr,
        )
        reviews_backup = _map_rows(
            backup,
            "mobile_highlight_reviews",
            ("job_id", "highlight_id"),
            reviews_expr,
        )
        categories["highlight_reviews"] = _diff_counts(
            reviews_current, reviews_backup
        )

        reconciliations_current = (
            int(
                current.execute(
                    "SELECT COUNT(*) FROM mobile_reconciliations"
                ).fetchone()[0]
            )
            if _has_table(current, "mobile_reconciliations")
            else 0
        )
        reconciliations_backup = (
            int(
                backup.execute(
                    "SELECT COUNT(*) FROM mobile_reconciliations"
                ).fetchone()[0]
            )
            if _has_table(backup, "mobile_reconciliations")
            else 0
        )
        categories["reconciliation_audit"] = {
            "current_rows": reconciliations_current,
            "backup_rows": reconciliations_backup,
            "added_in_current": max(
                0, reconciliations_current - reconciliations_backup
            ),
        }

        # Uploads / OSS references and deletion states.
        upload_columns = _columns(current, "mobile_uploads")
        upload_expr = ["state", "object_key"]
        if "cleanup_recheck" in upload_columns:
            upload_expr.append("cleanup_recheck")
        if "cleanup_after_ms" in upload_columns:
            upload_expr.append("cleanup_after_ms IS NOT NULL")
        uploads_current = _map_rows(
            current, "mobile_uploads", ("id",), ", ".join(upload_expr)
        )
        uploads_backup = _map_rows(
            backup, "mobile_uploads", ("id",), ", ".join(upload_expr)
        )
        uploads_diff = _diff_counts(uploads_current, uploads_backup)
        uploads_diff["deleted_state_added"] = sum(
            1
            for key in set(uploads_current)
            if uploads_current[key][0] in ("deleting", "deleted")
            and (
                key not in uploads_backup
                or uploads_backup[key][0] not in ("deleting", "deleted")
            )
        )
        uploads_diff["object_key_changed"] = sum(
            1
            for key in set(uploads_current) & set(uploads_backup)
            if uploads_current[key][1] != uploads_backup[key][1]
        )
        categories["uploads"] = uploads_diff

        oss_refs: dict[str, Any] = {}
        for table, (key_columns, columns) in OSS_REFERENCE_TABLES.items():
            if not _has_table(current, table) or not _has_table(backup, table):
                oss_refs[table] = {
                    "comparable": False,
                    "note": "table_missing_in_current_or_backup",
                }
                continue
            current_cols = _columns(current, table)
            backup_cols = _columns(backup, table)
            if not all(col in current_cols and col in backup_cols for col in key_columns):
                oss_refs[table] = {
                    "comparable": False,
                    "note": "key_columns_missing",
                }
                continue
            usable = [
                col
                for col in columns
                if col in current_cols and col in backup_cols
            ]
            if not usable:
                continue
            expr = ", ".join(usable)
            cur_map = _map_rows(current, table, key_columns, expr)
            bak_map = _map_rows(backup, table, key_columns, expr)
            diff = _diff_counts(cur_map, bak_map)
            if diff["removed_in_current"] or diff["changed"]:
                diff["blocking_reference_change"] = True
            oss_refs[table] = diff
        categories["oss_references"] = oss_refs

        blocking = bool(categories.get("budget_ledger_changed"))
        for key in (
            "jobs",
            "cloud_tasks",
            "summary_nodes",
            "highlight_calls",
            "results",
            "highlight_reviews",
        ):
            value = categories.get(key) or {}
            if any(
                int(value.get(field, 0) or 0) > 0
                for field in (
                    "added_in_current",
                    "removed_in_current",
                    "changed",
                )
            ):
                blocking = True
        budget_calls = categories.get("budget_calls") or {}
        if any(
            int(budget_calls.get(field, 0) or 0) > 0
            for field in (
                "added",
                "removed_in_current",
                "state_or_amount_changed",
            )
        ):
            blocking = True
        if categories.get("authorization", {}).get("changed"):
            blocking = True
        if categories.get("reconciliation_audit", {}).get(
            "added_in_current", 0
        ) > 0:
            blocking = True
        uploads_diff = categories.get("uploads") or {}
        if any(
            int(uploads_diff.get(field, 0) or 0) > 0
            for field in (
                "added_in_current",
                "removed_in_current",
                "changed",
                "deleted_state_added",
                "object_key_changed",
            )
        ):
            blocking = True
        for table_diff in oss_refs.values():
            if any(
                int(table_diff.get(field, 0) or 0) > 0
                for field in (
                    "added_in_current",
                    "removed_in_current",
                    "changed",
                )
            ):
                blocking = True
        report["blocking"] = blocking
        report["diff_found"] = blocking
        if blocking:
            report["summary"].append(
                "external side-effect differences found between current DB "
                "and restore point"
            )
        else:
            report["summary"].append(
                "no local external side-effect differences detected; "
                "provider/OSS state itself was not verified"
            )
        return report
    except sqlite3.Error as exc:
        report["unknown"] = True
        report["unknown_reason"] = "audit_unreadable"
        report["audit_error_type"] = type(exc).__name__
        report["blocking"] = True
        report["summary"].append("restore audit failed: side effects UNKNOWN")
        return report
    finally:
        for connection in (current, backup):
            if connection is not None:
                with contextlib.suppress(sqlite3.Error):
                    connection.execute("ROLLBACK")
                with contextlib.suppress(sqlite3.Error):
                    connection.close()


def _apply_restore_safety_transforms(path: Path, now_ms: int) -> dict[str, int]:
    """Freeze calling calls on the temporary restore copy (never in backup)."""
    result = {"frozen_calls": 0, "frozen_micros": 0}
    connection = sqlite3.connect(path, timeout=10)
    try:
        connection.row_factory = sqlite3.Row
        if not _has_table(connection, "mobile_budget_calls"):
            return result
        if not _has_table(connection, "mobile_budget"):
            return result
        rows = connection.execute(
            "SELECT reserved_micros FROM mobile_budget_calls "
            "WHERE state='calling'"
        ).fetchall()
        if not rows:
            return result
        total = sum(int(row[0] or 0) for row in rows)
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE mobile_budget_calls SET state='unknown', actual_micros=NULL, "
            "updated_ms=? WHERE state='calling'",
            (now_ms,),
        )
        connection.execute(
            "UPDATE mobile_budget SET reserved_micros=reserved_micros-?, "
            "unknown_micros=unknown_micros+?, updated_ms=? WHERE id=1",
            (total, total, now_ms),
        )
        connection.commit()
        result["frozen_calls"] = len(rows)
        result["frozen_micros"] = total
        return result
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Target classification, locking, process and systemd checks
# ---------------------------------------------------------------------------
@dataclass
class TargetDecision:
    kind: str
    reason: str
    profile: ops_profile.DeploymentProfile
    resolved: Path
    protected_path: str


def _discover_protected_paths(extra_protected: list[Path]) -> list[Path]:
    paths: list[Path] = [Path(item) for item in BUILTIN_PROTECTED_ROOTS]
    for profile in ops_profile.PROFILES.values():
        try:
            db_path, _source = ops_profile.resolve_database_path(profile)
            if db_path:
                paths.append(Path(db_path))
        except (OSError, ValueError):
            pass
    paths.extend(Path(item) for item in extra_protected if str(item))
    unique: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        try:
            key = str(path.resolve(strict=False))
        except OSError:
            key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _path_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except (ValueError, OSError):
        return False


def _inode_matches_protected(target: Path, protected_paths: list[Path]) -> Path | None:
    try:
        target_stat = target.stat()
    except OSError:
        return None
    candidates: list[Path] = []
    for protected in protected_paths:
        if protected.exists():
            candidates.append(protected)
        if protected.is_dir():
            with contextlib.suppress(OSError):
                candidates.extend(
                    item
                    for item in protected.iterdir()
                    if item.is_file() and item.suffix in {".sqlite3", ".db"}
                )
    for candidate in candidates:
        try:
            stat_result = candidate.stat()
        except OSError:
            continue
        if (
            stat_result.st_dev == target_stat.st_dev
            and stat_result.st_ino == target_stat.st_ino
        ):
            return candidate
    return None


def classify_target(
    target: Path,
    *,
    isolate: bool,
    profile_name: str | None,
    extra_protected: list[Path],
) -> TargetDecision:
    try:
        resolved = target.resolve(strict=False)
    except OSError:
        resolved = target.absolute()
    protected_paths = _discover_protected_paths(extra_protected)
    matched: str = ""
    for protected in protected_paths:
        if _path_inside(resolved, protected):
            matched = str(protected)
            break
    if not matched:
        alias = _inode_matches_protected(resolved, protected_paths)
        if alias is not None:
            matched = f"inode_alias_of:{alias}"
    if profile_name:
        chosen_profile = ops_profile.get_profile(profile_name)
    elif matched == "/var/lib/pocket48-mobile" or matched.startswith(
        "/var/lib/pocket48-mobile"
    ):
        chosen_profile = ops_profile.MOBILE_PROFILE
    elif matched == "/var/lib/pocket48-summarizer" or matched.startswith(
        "/var/lib/pocket48-summarizer"
    ):
        chosen_profile = ops_profile.LEGACY_PROFILE
    else:
        chosen_profile = ops_profile.MOBILE_PROFILE
    if matched:
        if isolate:
            raise VerifyError(
                "isolate flag cannot override a protected production target",
                stage="classify",
                details={"protected": matched},
            )
        return TargetDecision(
            kind="production",
            reason=f"matches protected production path ({matched})",
            profile=chosen_profile,
            resolved=resolved,
            protected_path=matched,
        )
    if not isolate:
        raise VerifyError(
            "unknown target identity; pass --isolate for a confirmed isolated "
            "target or restore to a protected production path with "
            "--confirm-production",
            stage="classify",
            outcome="pre_switch_failed",
        )
    return TargetDecision(
        kind="isolated",
        reason="explicit --isolate target outside production paths",
        profile=chosen_profile,
        resolved=resolved,
        protected_path="",
    )


def _check_writers_stopped(
    profile: ops_profile.DeploymentProfile,
    *,
    systemctl_bin: str,
    units: tuple[str, ...],
    proc_root: Path,
    target_paths: list[Path],
    self_pid: int,
) -> None:
    problems: list[dict[str, str]] = []
    for unit in units:
        info = ops_profile.systemd_show(unit, systemctl_bin=systemctl_bin)
        state = ops_profile.classify_unit(info)
        if not ops_profile.is_confirmed_stopped(info):
            problems.append(
                {
                    "unit": unit,
                    "state": state,
                    "error": str(info.get("error") or ""),
                    "active_state": str(info.get("active_state") or ""),
                    "sub_state": str(info.get("sub_state") or ""),
                    "load_state": str(info.get("load_state") or ""),
                }
            )
    if not proc_root.is_dir():
        problems.append(
            {
                "unit": "process-scan",
                "state": "unavailable",
                "error": "proc_unavailable",
            }
        )
    else:
        targets = {str(path.resolve(strict=False)) for path in target_paths}
        targets |= {f"{value}-wal" for value in targets}
        targets |= {f"{value}-shm" for value in targets}
        try:
            proc_entries = list(proc_root.iterdir())
        except OSError as exc:
            problems.append(
                {
                    "unit": "process-scan",
                    "state": "unverifiable",
                    "error": f"proc_root_{type(exc).__name__}",
                }
            )
            proc_entries = []
        for entry in proc_entries:
            if not entry.name.isdigit() or int(entry.name) == self_pid:
                continue
            fd_dir = entry / "fd"
            try:
                fds = list(fd_dir.iterdir())
            except (FileNotFoundError, NotADirectoryError):
                # Process exited or is not a normal process entry.
                continue
            except OSError as exc:
                problems.append(
                    {
                        "unit": "process-scan",
                        "state": "unverifiable",
                        "error": f"pid={entry.name}:fd_{type(exc).__name__}",
                    }
                )
                break
            for fd in fds:
                try:
                    link = os.readlink(fd)
                except OSError as exc:
                    if exc.errno in (errno.ENOENT, errno.ESRCH):
                        continue
                    problems.append(
                        {
                            "unit": "process-scan",
                            "state": "unverifiable",
                            "error": f"pid={entry.name}:link_{type(exc).__name__}",
                        }
                    )
                    break
                if link in targets or link.startswith(tuple(targets)):
                    problems.append(
                        {
                            "unit": "process-scan",
                            "state": "db_in_use",
                            "error": f"pid={entry.name}",
                        }
                    )
                    break
            if problems and problems[-1]["state"] == "unverifiable":
                break
    if problems:
        raise VerifyError(
            "writers are not confirmed stopped: "
            + ", ".join(f"{p['unit']}={p['state']}" for p in problems),
            stage="writer_check",
            outcome="pre_switch_failed",
            details={"problems": problems},
        )


def _acquire_lock(lock_path: Path):
    import fcntl

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise VerifyError(
            "another restore/deploy/backup operation holds the maintenance lock",
            stage="lock",
            outcome="pre_switch_failed",
        ) from exc
    return fd


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_json_atomic(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.chmod(temporary, mode)
    _fsync_file(temporary)
    temporary.replace(path)
    _fsync_dir(path.parent)


def _service_owner(profile: ops_profile.DeploymentProfile, target: Path) -> tuple[int, int]:
    if target.exists():
        stat_result = target.stat()
        return stat_result.st_uid, stat_result.st_gid
    try:
        entry = pwd.getpwnam("pocket48")
        return entry.pw_uid, entry.pw_gid
    except KeyError:
        stat_result = target.parent.stat()
        return stat_result.st_uid, stat_result.st_gid


def _permission_ok(path: Path, uid: int, gid: int, *, write: bool) -> bool:
    """Check traverse on ancestors and access on the file using mode bits."""
    try:
        ancestors = list(reversed(path.parent.parents)) + [path.parent]
    except OSError:
        return False
    for directory in ancestors:
        if not directory.exists():
            return False
        if not _mode_allows(directory.stat(), uid, gid, execute=True):
            return False
    try:
        stat_result = path.stat()
    except OSError:
        return False
    return _mode_allows(stat_result, uid, gid, write=write)


def _mode_allows(
    stat_result: os.stat_result, uid: int, gid: int, *, execute: bool = False, write: bool = False
) -> bool:
    mode = stat_result.st_mode
    if uid == 0:
        return True
    if stat_result.st_uid == uid:
        bits = (mode >> 6) & 0o7
    elif stat_result.st_gid == gid:
        bits = (mode >> 3) & 0o7
    else:
        bits = mode & 0o7
    if execute:
        return bool(bits & 0o1)
    if write:
        return bool(bits & 0o2)
    return bool(bits & 0o4)


def _set_ownership_and_mode(path: Path, uid: int, gid: int, mode: int) -> None:
    os.chown(path, uid, gid)
    os.chmod(path, (mode & 0o660) or 0o600)
    _fsync_file(path)


def _copy_backup_to_temp(backup: Path, temporary: Path) -> None:
    shutil.copyfile(backup, temporary)
    os.chmod(temporary, 0o600)
    _fsync_file(temporary)


def _quarantine_side_files(
    target: Path, preserve_dir: Path
) -> list[dict[str, Any]]:
    preserved: list[dict[str, Any]] = []
    for suffix in ("-wal", "-shm"):
        side = Path(str(target) + suffix)
        if not side.exists():
            continue
        copy_path = preserve_dir / f"current{side.name}"
        shutil.copy2(side, copy_path)
        os.chmod(copy_path, 0o600)
        _fsync_file(copy_path)
        preserved.append(
            {
                "name": side.name,
                "preserved": str(copy_path),
                "size": copy_path.stat().st_size,
            }
        )
        side.unlink()
    _fsync_dir(target.parent)
    return preserved


def _restore_side_files(
    target: Path, preserved: list[dict[str, Any]]
) -> bool:
    ok = True
    for item in preserved:
        source = Path(item["preserved"])
        destination = target.parent / item["name"]
        try:
            shutil.copy2(source, destination)
        except OSError:
            ok = False
    return ok


def _snapshot_current_database(
    target: Path, preserve_dir: Path
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": str(target),
        "readable": False,
        "snapshot": None,
        "raw_files": [],
        "sha256": None,
    }
    if not target.exists():
        result["missing"] = True
        return result
    raw_target = preserve_dir / "current-raw.sqlite3"
    with contextlib.suppress(OSError):
        shutil.copy2(target, raw_target)
        os.chmod(raw_target, 0o600)
        _fsync_file(raw_target)
        result["raw_files"].append(raw_target.name)
    for suffix in ("-wal", "-shm"):
        side = Path(str(target) + suffix)
        if side.exists():
            destination = preserve_dir / f"current-raw.sqlite3{suffix}"
            with contextlib.suppress(OSError):
                shutil.copy2(side, destination)
                os.chmod(destination, 0o600)
                _fsync_file(destination)
                result["raw_files"].append(destination.name)
    snapshot = preserve_dir / "current-snapshot.sqlite3"
    try:
        source = sqlite3.connect(
            target.resolve().as_uri() + "?mode=ro", uri=True, timeout=5
        )
        try:
            target_conn = sqlite3.connect(snapshot)
            try:
                source.backup(target_conn)
            finally:
                target_conn.close()
        finally:
            source.close()
        os.chmod(snapshot, 0o600)
        _fsync_file(snapshot)
        check = sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("snapshot integrity failed")
        finally:
            check.close()
        result["readable"] = True
        result["snapshot"] = str(snapshot)
        result["sha256"] = _sha256_file(snapshot)
    except (sqlite3.Error, OSError):
        with contextlib.suppress(OSError):
            snapshot.unlink(missing_ok=True)
    return result


MIGRATIONS_DIR = REPO_ROOT / "src" / "pocket48_summarizer" / "migrations"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def restore_backup(
    backup: Path,
    target: Path,
    migrations_dir: Path,
    *,
    replace: bool = False,
    confirm_production: bool = False,
    production_db: Path = Path(DEFAULT_PRODUCTION_DB),
    systemctl_bin: str = "systemctl",
    isolate: bool = False,
    profile: str | None = None,
    protected_paths: list[Path] | None = None,
    backup_dir: Path | None = None,
    runtime_dir: Path | None = None,
    proc_root: Path = Path("/proc"),
    extra_writer_units: list[str] | None = None,
    disaster_recovery: bool = False,
    authorization_reference: str = "",
    recovery_plan: str = "",
    acknowledge_interrupted: bool = False,
    service_user: str | None = None,
    external_reconciliation_confirmed: bool = False,
    external_reconciliation_reference: str = "",
) -> dict[str, Any]:
    started = time.monotonic()
    stage = "classify"
    switched = False
    preserve_dir: Path | None = None
    target_resolved = target.resolve(strict=False)
    journal_path: Path | None = None
    maintenance_marker: Path | None = None
    worker_marker: Path | None = None
    lock_fd: int | None = None
    temporary: Path | None = None
    old_side_files: list[dict[str, Any]] = []
    created_temporary_gate = False
    persistent_gate = False
    gate_file: Path | None = None
    decision: TargetDecision | None = None
    try:
        extra = list(protected_paths or [])
        extra.append(production_db)
        decision = classify_target(
            target,
            isolate=isolate,
            profile_name=profile,
            extra_protected=extra,
        )
        profile_def = decision.profile
        is_production = decision.kind == "production"
        target_resolved = decision.resolved
        if is_production and not confirm_production:
            raise VerifyError(
                "refusing production restore without --confirm-production",
                stage="authorization",
                details={"target_kind": "production"},
            )
        lock_dir = (
            runtime_dir
            if runtime_dir is not None
            else (
                Path(profile_def.default_runtime_dir)
                if is_production
                else target_resolved.parent
            )
        )
        lock_path = lock_dir / "ops-operation.lock"
        stage = "lock"
        lock_fd = _acquire_lock(lock_path)
        journal_path = lock_dir / "ops-restore-in-progress.json"
        if journal_path.exists() and not acknowledge_interrupted:
            previous = {}
            with contextlib.suppress(OSError, ValueError):
                previous = json.loads(journal_path.read_text(encoding="utf-8"))
            raise VerifyError(
                "previous restore was interrupted or failed; inspect "
                f"{journal_path} and pass --acknowledge-interrupted to continue",
                stage="journal",
                details={"previous": previous},
            )
        if journal_path.exists() and acknowledge_interrupted:
            archived = journal_path.with_name(
                f"ops-restore-previous-{int(time.time())}.json"
            )
            journal_path.replace(archived)

        def note_stage(value: str, extra: dict[str, Any] | None = None) -> None:
            nonlocal stage
            stage = value
            if value not in {
                "staging",
                "staging_copy",
                "verify_copy",
                "ownership",
                "wal_handling",
                "switching",
                "switch",
                "post_switch_verify",
            }:
                return
            payload = {
                "pid": os.getpid(),
                "stage": value,
                "target": str(target_resolved),
                "target_kind": decision.kind,
                "updated_ms": int(time.time() * 1000),
            }
            if extra:
                payload.update(extra)
            _write_json_atomic(journal_path, payload)

        note_stage("preflight")
        if is_production:
            maintenance_marker = lock_dir / "ops-restore-maintenance"
            worker_marker = lock_dir / "worker-maintenance"
            _write_json_atomic(
                maintenance_marker,
                {
                    "pid": os.getpid(),
                    "target": str(target_resolved),
                    "created_ms": int(time.time() * 1000),
                },
            )
            with contextlib.suppress(OSError):
                _write_json_atomic(
                    worker_marker,
                    {
                        "pid": os.getpid(),
                        "created_ms": int(time.time() * 1000),
                    },
                )
            writer_units = tuple(profile_def.write_units) + tuple(
                extra_writer_units or ()
            )
            stage = "writer_check"
            unit_profile = profile_def
            if service_user:
                pass
            _check_writers_stopped(
                unit_profile,
                systemctl_bin=systemctl_bin,
                units=writer_units,
                proc_root=proc_root,
                target_paths=[target_resolved],
                self_pid=os.getpid(),
            )

        stage = "backup_verify"
        verification = verify_backup(backup, migrations_dir)
        if target_resolved.exists() and not target_resolved.is_file():
            raise VerifyError(
                "target exists but is not a regular file",
                stage="preflight",
            )
        if target_resolved.exists() and not replace:
            raise VerifyError(
                "target exists; pass --replace to overwrite",
                stage="preflight",
            )

        stage = "preserve"
        preserve_root = (
            backup_dir
            if backup_dir is not None
            else (
                Path(profile_def.default_backup_dir)
                if is_production
                else target_resolved.parent
            )
        )
        preserve_root.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(preserve_root, 0o750)
        preserve_dir = preserve_root / (
            f"pre-restore-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
            f"-{uuid.uuid4().hex[:6]}"
        )
        preserve_dir.mkdir(mode=0o700)
        preserve_snapshot = _snapshot_current_database(
            target_resolved, preserve_dir
        )
        audit = audit_restore_diff(target_resolved, backup)
        audit_path = preserve_dir / "restore-audit.json"
        _write_json_atomic(audit_path, audit)

        requires_disaster = (not audit["current_readable"]) or audit["blocking"]
        if is_production and requires_disaster:
            if not (
                disaster_recovery
                and authorization_reference.strip()
                and recovery_plan.strip()
            ):
                raise VerifyError(
                    "production restore blocked: external side-effect "
                    "differences or unreadable current DB; require "
                    "--disaster-recovery --authorization-reference "
                    "--recovery-plan",
                    stage="audit",
                    outcome="pre_switch_failed",
                    details={
                        "audit": audit,
                        "preserve_dir": str(preserve_dir),
                    },
                )
        if external_reconciliation_confirmed and not external_reconciliation_reference.strip():
            raise VerifyError(
                "external reconciliation reference is required when confirming "
                "external reconciliation",
                stage="audit",
            )
        external_confirmed = bool(
            external_reconciliation_confirmed
            and external_reconciliation_reference.strip()
        )
        external_pending = bool(audit.get("external_unverified")) and not external_confirmed
        audit["external_reconciliation"] = {
            "confirmed": external_confirmed,
            "reference": external_reconciliation_reference.strip()
            if external_confirmed
            else "",
            "pending": external_pending,
        }
        audit["fully_verified"] = bool(
            audit["current_readable"] and not audit["blocking"] and not external_pending
        )
        _write_json_atomic(preserve_dir / "restore-audit.json", audit)
        if is_production and external_pending:
            audit["summary"].append(
                "external state (provider billing / OSS objects / in-flight "
                "remote calls) not verified: persistent safety gate retained"
            )
        gate_needed = is_production and (
            disaster_recovery or requires_disaster or external_pending
        )
        gate_file = target_resolved.parent / GATE_FILENAME
        preexisting_gate = gate_file.exists()
        persistent_gate = bool(gate_needed or (is_production and preexisting_gate))
        if is_production and not preexisting_gate:
            stage = "safety_gate"
            uid, gid = _resolve_owner_uid_gid(
                target_resolved, service_user, profile_def
            )
            payload = restore_gate_payload(
                created_ms=int(time.time() * 1000),
                reason=(
                    "disaster_recovery"
                    if disaster_recovery
                    else (
                        "external_side_effect_difference"
                        if requires_disaster
                        else (
                            "external_reconciliation_pending"
                            if external_pending
                            else "restore_in_progress"
                        )
                    )
                ),
                authorization_reference=authorization_reference.strip(),
                recovery_plan=recovery_plan.strip(),
            )
            _write_json_atomic(gate_file, payload)
            os.chown(gate_file, uid, gid)
            os.chmod(gate_file, 0o600)
            _fsync_file(gate_file)
            created_temporary_gate = not persistent_gate

        stage = "staging"
        note_stage("staging")
        target_resolved.parent.mkdir(parents=True, exist_ok=True)
        file_descriptor, temporary_name = tempfile.mkstemp(
            prefix=".pocket48-restore-", suffix=".tmp", dir=target_resolved.parent
        )
        os.close(file_descriptor)
        temporary = Path(temporary_name)
        _copy_backup_to_temp(backup, temporary)
        note_stage("staging_copy", {"temporary": str(temporary)})

        stage = "verify_copy"
        try:
            verify_backup(temporary, migrations_dir)
        except VerifyError as exc:
            raise VerifyError(
                f"restore copy verification failed: {exc}",
                stage="verify_copy",
                outcome="pre_switch_failed",
            ) from exc
        transforms = _apply_restore_safety_transforms(
            temporary, int(time.time() * 1000)
        )

        stage = "ownership"
        uid, gid = _resolve_owner_uid_gid(
            target_resolved, service_user, profile_def
        )
        existing_mode = (
            target_resolved.stat().st_mode & 0o777
            if target_resolved.exists()
            else 0o600
        )
        _set_ownership_and_mode(temporary, uid, gid, existing_mode)
        if service_user:
            try:
                user_entry = pwd.getpwnam(service_user)
                service_uid, service_gid = (
                    user_entry.pw_uid,
                    user_entry.pw_gid,
                )
            except KeyError as exc:
                raise VerifyError(
                    f"service user {service_user!r} does not exist",
                    stage="ownership",
                ) from exc
        else:
            service_uid, service_gid = uid, gid
        if not _permission_ok(
            temporary, service_uid, service_gid, write=True
        ):
            raise VerifyError(
                "service account cannot access restored database or parent "
                "directory permissions",
                stage="ownership",
                details={
                    "service_uid": service_uid,
                    "service_gid": service_gid,
                },
            )
        # Final copy verification after ownership/transformations.
        verify_backup(temporary, migrations_dir)

        if is_production:
            stage = "writer_recheck"
            _check_writers_stopped(
                profile_def,
                systemctl_bin=systemctl_bin,
                units=tuple(profile_def.write_units)
                + tuple(extra_writer_units or ()),
                proc_root=proc_root,
                target_paths=[target_resolved],
                self_pid=os.getpid(),
            )

        stage = "wal_handling"
        old_side_files = _quarantine_side_files(target_resolved, preserve_dir)
        note_stage("switching", {"temporary": str(temporary)})
        try:
            stage = "switch"
            os.replace(temporary, target_resolved)
            temporary = None
            switched = True
            _fsync_dir(target_resolved.parent)
        except OSError as exc:
            side_restored = _restore_side_files(
                target_resolved, old_side_files
            )
            raise VerifyError(
                "database switch failed; original database left in place"
                + ("" if side_restored else "; side-file restore FAILED"),
                stage="switch",
                outcome=(
                    "pre_switch_failed"
                    if side_restored
                    else "unknown_side_files"
                ),
                switched=False,
                details={
                    "side_files_restored": side_restored,
                    "preserve_dir": str(preserve_dir),
                },
            ) from exc

        stage = "post_switch_verify"
        post_verify = verify_backup(target_resolved, migrations_dir)
        if is_production:
            _check_writers_stopped(
                profile_def,
                systemctl_bin=systemctl_bin,
                units=tuple(profile_def.write_units)
                + tuple(extra_writer_units or ()),
                proc_root=proc_root,
                target_paths=[target_resolved],
                self_pid=os.getpid(),
            )
        if not _permission_ok(
            target_resolved, service_uid, service_gid, write=True
        ):
            raise VerifyError(
                "restored database is not accessible by service account",
                stage="post_switch_verify",
                outcome="switched_post_validation_failed",
                switched=True,
            )
        result = {
            "restored": True,
            "target": str(target_resolved),
            "target_kind": decision.kind,
            "production_target": is_production,
            "profile": profile_def.name,
            "verification": post_verify,
            "frozen_calling_calls": transforms["frozen_calls"],
            "frozen_calling_micros": transforms["frozen_micros"],
            "audit": audit,
            "external_reconciliation_pending": external_pending,
            "pre_restore_snapshot": preserve_snapshot,
            "preserve_dir": str(preserve_dir),
            "safety_gate": str(gate_file) if persistent_gate else None,
            "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
        }
        _write_json_atomic(preserve_dir / "restore-result.json", result)
        if created_temporary_gate and gate_file is not None:
            gate_file.unlink(missing_ok=True)
            _fsync_dir(gate_file.parent)
        if journal_path is not None:
            journal_path.unlink(missing_ok=True)
        if maintenance_marker is not None:
            maintenance_marker.unlink(missing_ok=True)
        if worker_marker is not None:
            worker_marker.unlink(missing_ok=True)
        return result
    except VerifyError as exc:
        details = dict(exc.details)
        details.setdefault("target", str(target_resolved))
        details.setdefault("preserve_dir", str(preserve_dir) if preserve_dir else None)
        if switched:
            # Keep services stopped and paid capabilities closed when a
            # post-switch validation fails.
            if decision is not None and decision.kind == "production":
                failed_gate = target_resolved.parent / GATE_FILENAME
                if not failed_gate.exists():
                    with contextlib.suppress(OSError):
                        uid, gid = _resolve_owner_uid_gid(
                            target_resolved, service_user, decision.profile
                        )
                        _write_json_atomic(
                            failed_gate,
                            restore_gate_payload(
                                created_ms=int(time.time() * 1000),
                                reason="post_switch_validation_failed",
                                authorization_reference=authorization_reference.strip(),
                                recovery_plan=recovery_plan.strip(),
                            ),
                        )
                        os.chown(failed_gate, uid, gid)
                        os.chmod(failed_gate, 0o600)
        elif created_temporary_gate and gate_file is not None:
            with contextlib.suppress(OSError):
                gate_file.unlink(missing_ok=True)
        if journal_path is not None and (
            switched or exc.stage not in {
                "classify",
                "authorization",
                "lock",
                "journal",
                "preflight",
                "writer_check",
                "backup_verify",
                "preserve",
                "audit",
                "safety_gate",
                "staging",
                "staging_copy",
                "verify_copy",
                "ownership",
                "writer_recheck",
                "wal_handling",
                "switch",
            }
        ):
            with contextlib.suppress(OSError):
                _write_json_atomic(
                    journal_path,
                    {
                        "pid": os.getpid(),
                        "stage": exc.stage,
                        "outcome": exc.outcome,
                        "switched": exc.switched or switched,
                        "error": str(exc),
                        "updated_ms": int(time.time() * 1000),
                    },
                )
        elif journal_path is not None and not switched:
            with contextlib.suppress(OSError):
                journal_path.unlink(missing_ok=True)
        if preserve_dir is not None:
            with contextlib.suppress(OSError):
                _write_json_atomic(
                    preserve_dir / "restore-result.json",
                    {
                        "restored": False,
                        "stage": exc.stage,
                        "outcome": exc.outcome,
                        "switched": exc.switched or switched,
                        "error": str(exc),
                        "details": details,
                    },
                )
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
        if switched and exc.outcome != "switched_post_validation_failed":
            exc.outcome = "switched_post_validation_failed"
        raise
    except OSError as exc:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
        if journal_path is not None:
            if switched:
                with contextlib.suppress(OSError):
                    _write_json_atomic(
                        journal_path,
                        {
                            "pid": os.getpid(),
                            "stage": stage,
                            "outcome": "unknown",
                            "switched": switched,
                            "error": type(exc).__name__,
                            "updated_ms": int(time.time() * 1000),
                        },
                    )
            else:
                with contextlib.suppress(OSError):
                    journal_path.unlink(missing_ok=True)
        raise VerifyError(
            f"restore failed at stage {stage}: {exc}",
            stage=stage,
            outcome="unknown" if switched else "pre_switch_failed",
            switched=switched,
            details={"error": type(exc).__name__},
        ) from exc
    finally:
        if lock_fd is not None:
            with contextlib.suppress(OSError):
                import fcntl

                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(lock_fd)


def _resolve_owner_uid_gid(
    target: Path, service_user: str | None, profile: ops_profile.DeploymentProfile
) -> tuple[int, int]:
    if target.exists():
        stat_result = target.stat()
        return stat_result.st_uid, stat_result.st_gid
    if service_user:
        try:
            entry = pwd.getpwnam(service_user)
            return entry.pw_uid, entry.pw_gid
        except KeyError as exc:
            raise VerifyError(
                f"service user {service_user!r} does not exist",
                stage="ownership",
            ) from exc
    return _service_owner(profile, target)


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
    restore.add_argument("--isolate", action="store_true")
    restore.add_argument("--confirm-production", action="store_true")
    restore.add_argument("--profile", choices=["mobile", "legacy"])
    restore.add_argument("--production-db", type=Path, action="append", default=[])
    restore.add_argument("--protected-path", type=Path, action="append", default=[])
    restore.add_argument("--backup-dir", type=Path)
    restore.add_argument("--runtime-dir", type=Path)
    restore.add_argument("--proc-root", type=Path, default=Path("/proc"))
    restore.add_argument("--extra-writer-unit", action="append", default=[])
    restore.add_argument("--disaster-recovery", action="store_true")
    restore.add_argument("--authorization-reference", default="")
    restore.add_argument("--recovery-plan", default="")
    restore.add_argument("--acknowledge-interrupted", action="store_true")
    restore.add_argument("--confirm-external-reconciliation", action="store_true")
    restore.add_argument("--external-reconciliation-reference", default="")
    restore.add_argument("--service-user")
    restore.add_argument("--systemctl-bin", default=os.environ.get("POCKET48_SYSTEMCTL_BIN", "systemctl"))
    restore.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            result = verify_backup(args.backup, args.migrations_dir)
        else:
            production_db = (
                args.production_db[-1]
                if args.production_db
                else Path(DEFAULT_PRODUCTION_DB)
            )
            result = restore_backup(
                args.backup,
                args.target,
                args.migrations_dir,
                replace=args.replace,
                confirm_production=args.confirm_production,
                production_db=production_db,
                systemctl_bin=args.systemctl_bin,
                isolate=args.isolate,
                profile=args.profile,
                protected_paths=list(args.protected_path or []),
                backup_dir=args.backup_dir,
                runtime_dir=args.runtime_dir,
                proc_root=args.proc_root,
                extra_writer_units=list(args.extra_writer_unit or []),
                disaster_recovery=args.disaster_recovery,
                authorization_reference=args.authorization_reference,
                recovery_plan=args.recovery_plan,
                acknowledge_interrupted=args.acknowledge_interrupted,
                service_user=args.service_user,
                external_reconciliation_confirmed=args.confirm_external_reconciliation,
                external_reconciliation_reference=args.external_reconciliation_reference,
            )
    except (VerifyError, OSError) as exc:
        if getattr(args, "json", False):
            payload = {
                "restored": False,
                "stage": getattr(exc, "stage", "verify"),
                "outcome": getattr(exc, "outcome", "pre_switch_failed"),
                "switched": getattr(exc, "switched", False),
                "error": str(exc),
                "details": getattr(exc, "details", {}),
            }
            print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        else:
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
