"""Audited manual resolution of exactly one unresolved remote ASR submission.

Use only when independent provider evidence shows that a specific submission was refused
before a remote task existed (no task id was ever returned). The update is conditional, runs in
one transaction and writes an append-only audit row. It never touches more than one stage row,
never resubmits, and never applies to stages that have a remote task id (those must be resolved
by querying the provider task).
"""

from __future__ import annotations

import re
from contextlib import closing
from dataclasses import dataclass

from ..db import Database
from .asr_refusals import is_definite_refusal

_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_CODE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")


class ReconcileRefused(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Evidence:
    provider_request_id: str
    provider_status: int
    provider_code: str
    note: str
    operator: str

    def validate(self) -> None:
        if not _ID.match(self.provider_request_id):
            raise ReconcileRefused("provider_request_id is required (provider-issued id)")
        if not _CODE.match(self.provider_code):
            raise ReconcileRefused("provider_code is required")
        if not is_definite_refusal(self.provider_status, self.provider_code):
            raise ReconcileRefused(
                "only a documented provider refusal proves non-acceptance"
            )
        if not 1 <= len(self.note) <= 1000 or not 1 <= len(self.operator) <= 64:
            raise ReconcileRefused("note and operator are required")


def reconcile_rejected_submission(
    db: Database, job_id: str, stage: str, attempt: int, evidence: Evidence, now_ms: int
) -> None:
    """Mark one unknown, task-less submission as failed and record why. Raises if refused."""
    evidence.validate()
    if stage != "transcribing":
        raise ReconcileRefused("only transcribing submissions are supported")
    with closing(db.connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            """SELECT s.submit_state, s.remote_id, j.state
            FROM mobile_stages s JOIN mobile_jobs j ON j.id = s.job_id
            WHERE s.job_id=? AND s.stage=? AND s.attempt=?""",
            (job_id, stage, attempt),
        ).fetchone()
        if row is None:
            raise ReconcileRefused("no such job/stage/attempt")
        submit_state, remote_id, job_state = row[0], row[1], row[2]
        if remote_id is not None:
            raise ReconcileRefused("stage has a remote task id; query the provider task instead")
        if submit_state != "unknown":
            raise ReconcileRefused(f"stage is {submit_state}, not unknown")
        if job_state not in ("failed", "cancelled", "partial_failed"):
            raise ReconcileRefused(f"job is {job_state}; only ended jobs can be reconciled")
        changed = c.execute(
            """UPDATE mobile_stages SET submit_state='failed', error_code=?,
            ended_ms=coalesce(ended_ms, ?)
            WHERE job_id=? AND stage=? AND attempt=? AND submit_state='unknown'
            AND remote_id IS NULL""",
            (
                f"reconciled:{evidence.provider_status}:{evidence.provider_code}"[:80],
                now_ms,
                job_id,
                stage,
                attempt,
            ),
        ).rowcount
        if changed != 1:
            raise ReconcileRefused("concurrent change; nothing updated")
        # The audio was retained only because the outcome was unknown; let cleanup run.
        c.execute(
            """UPDATE mobile_uploads SET cleanup_after_ms=coalesce(cleanup_after_ms, ?)
            WHERE id=(SELECT upload_id FROM mobile_jobs WHERE id=?)""",
            (now_ms, job_id),
        )
        c.execute(
            """INSERT INTO mobile_reconciliations(job_id,stage,attempt,previous_state,
            new_state,provider_request_id,provider_status,provider_code,evidence,operator,
            created_ms) VALUES(?,?,?,'unknown','failed',?,?,?,?,?,?)""",
            (
                job_id,
                stage,
                attempt,
                evidence.provider_request_id,
                evidence.provider_status,
                evidence.provider_code,
                evidence.note,
                evidence.operator,
                now_ms,
            ),
        )
