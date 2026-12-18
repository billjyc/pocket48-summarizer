#!/usr/bin/env python3
"""Resolve exactly one unknown ASR submission with provider evidence (audited, one row).

Run from the instance directory so Settings reads its .env:
  python scripts/mobile_reconcile_unknown.py --job JOB --attempt N \
      --provider-request-id ID --provider-status 403 --provider-code AllocationQuota.FreeTierOnly \
      --note "console shows request refused, no task created" --operator NAME [--confirm]

Without --confirm it only prints what would change. Never prints credentials or object keys.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time

from pocket48_summarizer.config import Settings
from pocket48_summarizer.db import Database
from pocket48_summarizer.mobile.reconcile import (
    Evidence,
    ReconcileRefused,
    reconcile_rejected_submission,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", required=True)
    ap.add_argument("--stage", default="transcribing")
    ap.add_argument("--attempt", type=int, required=True)
    ap.add_argument("--provider-request-id", required=True)
    ap.add_argument("--provider-status", type=int, required=True)
    ap.add_argument("--provider-code", required=True)
    ap.add_argument("--note", required=True)
    ap.add_argument("--operator", required=True)
    ap.add_argument("--confirm", action="store_true")
    a = ap.parse_args()
    settings = Settings()
    evidence = Evidence(a.provider_request_id, a.provider_status, a.provider_code, a.note, a.operator)
    ro = sqlite3.connect(f"file:{settings.database_path}?mode=ro", uri=True)
    row = ro.execute(
        """SELECT s.submit_state, s.remote_id IS NOT NULL, j.state FROM mobile_stages s
        JOIN mobile_jobs j ON j.id=s.job_id WHERE s.job_id=? AND s.stage=? AND s.attempt=?""",
        (a.job, a.stage, a.attempt),
    ).fetchone()
    ro.close()
    print(f"target stage_state={row and row[0]} has_remote_id={row and bool(row[1])} job_state={row and row[2]}")
    if not a.confirm:
        try:
            evidence.validate()
        except ReconcileRefused as exc:
            print(f"REFUSED: {exc}")
            return 2
        print("dry run; pass --confirm to apply")
        return 0
    try:
        reconcile_rejected_submission(
            Database(settings.database_path), a.job, a.stage, a.attempt, evidence,
            int(time.time() * 1000),
        )
    except ReconcileRefused as exc:
        print(f"REFUSED: {exc}")
        return 2
    print("reconciled 1 stage; audit row written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
