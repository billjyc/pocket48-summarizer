"""Persistent fail-closed gate written before a production database restore.

The gate lives beside the database (never inside it), so restoring a historical
database cannot remove it. While present, paid mobile capabilities stay off and
the worker performs no claim/cleanup/provider work until an operator completes
external reconciliation and removes the gate explicitly.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

GATE_FILENAME = "restore-safety-gate.json"


def gate_path_for_data_dir(data_dir: str | Path) -> Path:
    return Path(data_dir) / GATE_FILENAME


def restore_gate_path(settings) -> Path:
    return gate_path_for_data_dir(settings.data_dir)


def restore_gate_active(settings) -> bool:
    path = restore_gate_path(settings)
    try:
        return path.exists()
    except OSError:
        # Fail closed if the gate cannot be checked.
        return True


def restore_gate_info(settings) -> dict[str, Any] | None:
    path = restore_gate_path(settings)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return {"corrupt": True}
    return data if isinstance(data, dict) else {"corrupt": True}


def restore_gate_payload(
    *,
    created_ms: int,
    reason: str,
    authorization_reference: str,
    recovery_plan: str,
) -> dict[str, Any]:
    return {
        "version": 1,
        "created_ms": created_ms,
        "reason": reason,
        "authorization_reference": authorization_reference,
        "recovery_plan": recovery_plan,
        "paid_capabilities_disabled": True,
        "requires_reconciliation": [
            "mobile_budget",
            "mobile_budget_calls",
            "mobile_g4b_authorization",
            "mobile_authorization_grants",
            "mobile_authorization_events",
            "mobile_jobs",
            "mobile_uploads",
            "oss_objects",
            "provider_billing",
        ],
    }
