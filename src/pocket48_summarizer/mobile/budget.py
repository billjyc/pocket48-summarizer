"""Global, persistent, fail-closed CNY budget ledger for mobile ASR and LLM calls.

Amounts are integer micro-CNY (1 CNY = 1,000,000 micros).
Every real paid call must reserve its conservative single-call maximum in the same
database transaction that marks the intent to send. Unknown outcomes keep the
reserved amount frozen; they are never released automatically.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from decimal import ROUND_CEILING, Decimal

from ..config import MAX_MOBILE_BUDGET_CNY, MOBILE_GRANT_POLICY, MOBILE_LEGACY_POLICY
from .schemas import MAX_MS

MICROS_PER_CNY = Decimal(1_000_000)
MAX_SINGLE_TASK_MICROS = int(MAX_MOBILE_BUDGET_CNY * 1_000_000)
# Role markers, JSON request envelope and response schema overhead are not in the
# prompt strings passed in, so add a fixed byte allowance. Tokens never exceed UTF-8
# bytes for the prompt text, so byte length is a conservative prompt-token bound.
LLM_INPUT_OVERHEAD_BYTES = 8192
# Upload/Create schemas cap declared durations at MAX_MS; reserve the protocol maximum.
MAX_ASR_BILLABLE_MS = MAX_MS
# Model Studio OpenAI-compatible Chat docs (qwen3.7-plus): max_completion_tokens
# caps chain-of-thought + answer, and actual output can exceed the requested value
# by at most 10 tokens. Reserve that provider tolerance in every single-call quote.
LLM_PROVIDER_OUTPUT_TOLERANCE_TOKENS = 10


def _fail(code: str):
    # Lazy import avoids a module cycle with worker.StageFailure.
    from .worker import StageFailure

    raise StageFailure(False, code=code)


def _ceil_micros(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def budget_limit_micros(settings) -> int:
    return _ceil_micros(Decimal(str(settings.mobile_budget_cny)) * MICROS_PER_CNY)


def _asr_micros_per_second(settings) -> Decimal:
    # CNY per second * 1,000,000 micros per CNY
    return Decimal(str(settings.mobile_asr_price_cny_per_second)) * MICROS_PER_CNY


def asr_quote_micros(settings) -> int:
    price = _asr_micros_per_second(settings)
    cost = Decimal(MAX_ASR_BILLABLE_MS) * price / Decimal(1000)
    if cost <= 0:
        _fail("budget_call_unbounded")
    return _ceil_micros(cost)


def asr_actual_micros(settings, duration_ms: int) -> int:
    duration = max(0, int(duration_ms))
    price = _asr_micros_per_second(settings)
    return _ceil_micros(Decimal(duration) * price / Decimal(1000))


def _llm_input_price_per_token(settings) -> Decimal:
    # CNY per 1,000,000 tokens == micro-CNY per token
    return Decimal(str(settings.mobile_llm_input_price_cny_per_million_tokens))


def _llm_output_price_per_token(settings) -> Decimal:
    return Decimal(str(settings.mobile_llm_output_price_cny_per_million_tokens))


def llm_quote_micros(settings, system_prompt: str, user_prompt: str) -> int:
    request_limit = settings.llm_max_output_tokens
    if (
        settings.llm_token_limit_field != "max_completion_tokens"
        or settings.external_retry_attempts != 1
        or type(request_limit) is not int
        or request_limit <= 0
        or request_limit + LLM_PROVIDER_OUTPUT_TOLERANCE_TOKENS
        > settings.mobile_llm_max_billable_output_tokens
    ):
        # A provider-enforced combined output limit is required; max_tokens only caps
        # the answer and leaves reasoning tokens uncapped.
        _fail("budget_call_unbounded")
    billable_output = request_limit + LLM_PROVIDER_OUTPUT_TOLERANCE_TOKENS
    input_bytes = (
        len(system_prompt.encode("utf-8"))
        + len(user_prompt.encode("utf-8"))
        + LLM_INPUT_OVERHEAD_BYTES
    )
    input_cost = Decimal(input_bytes) * _llm_input_price_per_token(settings)
    output_cost = Decimal(billable_output) * _llm_output_price_per_token(settings)
    cost = _ceil_micros(input_cost + output_cost)
    if cost <= 0:
        _fail("budget_call_unbounded")
    return cost


def usage_actual_micros(settings, usage: dict | None) -> int | None:
    """Actual cost from provider usage, or None when the provider did not report both fields."""
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if (
        type(prompt) is not int
        or type(completion) is not int
        or prompt < 0
        or completion < 0
    ):
        return None
    cost = (
        Decimal(prompt) * _llm_input_price_per_token(settings)
        + Decimal(completion) * _llm_output_price_per_token(settings)
    )
    return _ceil_micros(cost)


def _budget_row(c):
    return c.execute("SELECT * FROM mobile_budget WHERE id = 1").fetchone()


def _check_integrity(c, row, settings=None, require_ok: bool = True):
    if row is None:
        _fail("budget_guard_unavailable")
    if row["currency"] != "CNY":
        _fail("budget_guard_unavailable")
    if settings is not None:
        if row["pricing_version"] != settings.mobile_budget_pricing_version:
            _fail("budget_guard_unavailable")
        if row["limit_micros"] != budget_limit_micros(settings):
            _fail("budget_guard_unavailable")
    if require_ok and row["guard_state"] != "ok":
        _fail("budget_guard_unavailable")
    sums = c.execute(
        """SELECT
            coalesce(sum(CASE WHEN state='calling' THEN reserved_micros ELSE 0 END),0),
            coalesce(sum(CASE WHEN state='unknown' THEN reserved_micros ELSE 0 END),0),
            coalesce(sum(CASE WHEN state='settled' THEN actual_micros ELSE 0 END),0)
        FROM mobile_budget_calls"""
    ).fetchone()
    if (
        sums[0] != row["reserved_micros"]
        or sums[1] != row["unknown_micros"]
        or sums[2] != row["spent_micros"]
    ):
        _fail("budget_guard_unavailable")
    return row


def _budget_stage_feature(stage: str | None) -> str | None:
    if stage in (None, "asr", "summary", "transcribing", "normalizing", "summarizing"):
        return "analysis"
    if stage in ("highlight", "highlighting"):
        return "highlights"
    return None


def _grant_budget_cap(
    c,
    job_id: str,
    ledger,
    *,
    settings=None,
    stage: str | None = None,
) -> int | None:
    """Resolve and validate the single-task authorization budget cap.

    In multi-grant mode a missing or abnormal grant never silently falls back to
    the historical cumulative ledger path.
    """
    try:
        present = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='mobile_authorization_grants'"
        ).fetchone()
        grant = None
        if present:
            grant = c.execute(
                "SELECT * FROM mobile_authorization_grants WHERE job_id=?",
                (job_id,),
            ).fetchone()
        legacy = None
        legacy_present = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='mobile_g4b_authorization'"
        ).fetchone()
        if legacy_present:
            legacy = c.execute(
                "SELECT * FROM mobile_g4b_authorization WHERE id=1"
            ).fetchone()
        job = c.execute(
            "SELECT owner_id FROM mobile_jobs WHERE id=?", (job_id,)
        ).fetchone()
    except sqlite3.Error:
        _fail("budget_guard_unavailable")
    enforce_v2 = bool(
        settings is not None
        and settings.mobile_single_job_gate_enabled
        and settings.mobile_authorization_policy == MOBILE_GRANT_POLICY
    )
    if grant is not None:
        cap = grant["max_budget_micros"]
        if (
            grant["policy"] not in (MOBILE_LEGACY_POLICY, MOBILE_GRANT_POLICY)
            or grant["state"] != "consumed"
            or type(cap) is not int
            or not 0 < cap <= MAX_SINGLE_TASK_MICROS
            or cap > ledger["limit_micros"]
            or job is None
            or grant["owner_id"] != job["owner_id"]
        ):
            _fail("authorization_gate_unavailable")
        try:
            scope = json.loads(grant["authorized_scope_json"])
        except (TypeError, ValueError):
            _fail("authorization_gate_unavailable")
        if (
            not isinstance(scope, dict)
            or set(scope) != {"analysis", "highlight_reanalysis", "highlights"}
            or any(type(value) is not bool for value in scope.values())
            or scope.get("analysis") is not True
            or (scope.get("highlight_reanalysis") and not scope.get("highlights"))
        ):
            _fail("authorization_gate_unavailable")
        feature = _budget_stage_feature(stage)
        if feature is None or scope.get(feature) is not True:
            _fail("authorization_scope_mismatch")
        return cap
    if enforce_v2:
        if (
            legacy is not None
            and legacy["policy"] == MOBILE_LEGACY_POLICY
            and legacy["state"] == "consumed"
            and legacy["job_id"] == job_id
            and job is not None
            and legacy["owner_id"] == job["owner_id"]
        ):
            feature = _budget_stage_feature(stage)
            if feature in (None, "highlight_reanalysis"):
                _fail("authorization_scope_mismatch")
            return min(ledger["limit_micros"], MAX_SINGLE_TASK_MICROS)
        _fail("authorization_gate_unavailable")
    return None


def _job_committed(c, job_id: str, exclude_call_id: int | None = None) -> int:
    total = 0
    for row in c.execute(
        "SELECT id,state,reserved_micros,actual_micros FROM mobile_budget_calls "
        "WHERE job_id=?",
        (job_id,),
    ):
        if exclude_call_id is not None and row["id"] == exclude_call_id:
            continue
        if row["state"] in ("calling", "unknown"):
            total += row["reserved_micros"]
        elif row["state"] == "settled":
            total += row["actual_micros"] or 0
    return total


def submission_gate(c, settings) -> str | None:
    """Fail-closed ledger check before accepting a new paid job submission.

    Returns None only when the ledger is intact, matches settings, is guard_state
    'ok', and has no frozen unknown cost awaiting reconciliation.
    """
    from .worker import StageFailure

    try:
        row = _check_integrity(c, _budget_row(c), settings)
    except StageFailure as exc:
        return exc.code or "budget_guard_unavailable"
    except sqlite3.Error:
        return "budget_guard_unavailable"
    if row["unknown_micros"] != 0:
        return "budget_unknown_present"
    return None


def ensure(database, settings, now: int) -> None:
    """Create or verify the singleton ledger row. Any mismatch fails closed."""
    try:
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            row = _budget_row(c)
            if row is None:
                limit = budget_limit_micros(settings)
                if limit <= 0:
                    _fail("budget_call_unbounded")
                c.execute(
                    """INSERT INTO mobile_budget
                    (id,currency,limit_micros,spent_micros,reserved_micros,unknown_micros,
                     guard_state,pricing_version,updated_ms)
                    VALUES(1,'CNY',?,0,0,0,'ok',?,?)""",
                    (limit, settings.mobile_budget_pricing_version, now),
                )
                _check_integrity(c, _budget_row(c), settings)
            else:
                _check_integrity(c, row, settings)
    except sqlite3.Error:
        _fail("budget_guard_unavailable")


def reserve(
    c,
    settings,
    *,
    job_id: str,
    stage: str,
    call_key: str,
    cost_micros: int,
    now: int,
) -> None:
    """Atomically reserve a conservative single-call maximum in the caller's transaction."""
    if type(cost_micros) is not int or cost_micros <= 0:
        _fail("budget_call_unbounded")
    try:
        row = _check_integrity(c, _budget_row(c), settings)
        if c.execute(
            "SELECT 1 FROM mobile_budget_calls WHERE call_key = ?", (call_key,)
        ).fetchone():
            _fail("budget_duplicate_call")
        cap = _grant_budget_cap(c, job_id, row, settings=settings, stage=stage)
        if cap is not None:
            # Granted jobs enforce the single-task grant cap, not cumulative spend.
            if _job_committed(c, job_id) + cost_micros > cap:
                _fail("budget_exceeded")
        elif (
            row["spent_micros"] + row["reserved_micros"] + row["unknown_micros"]
            + cost_micros
            > row["limit_micros"]
        ):
            _fail("budget_exceeded")
        c.execute(
            """INSERT INTO mobile_budget_calls
            (job_id,stage,call_key,state,reserved_micros,actual_micros,currency,
             pricing_version,created_ms,updated_ms)
            VALUES(?,?,?,'calling',?,NULL,'CNY',?,?,?)""",
            (
                job_id,
                stage,
                call_key,
                cost_micros,
                settings.mobile_budget_pricing_version,
                now,
                now,
            ),
        )
        updated = c.execute(
            """UPDATE mobile_budget SET reserved_micros = reserved_micros + ?,
            updated_ms = ? WHERE id = 1 AND guard_state = 'ok'""",
            (cost_micros, now),
        )
        if updated.rowcount != 1:
            _fail("budget_guard_unavailable")
    except sqlite3.Error:
        _fail("budget_guard_unavailable")


def settle_key(
    c,
    call_key: str,
    actual_micros: int,
    now: int,
    settings=None,
) -> None:
    """Charge the provider's actual/known cost and release unused reservation."""
    if type(actual_micros) is not int or actual_micros < 0:
        _fail("budget_guard_unavailable")
    try:
        call = c.execute(
            "SELECT * FROM mobile_budget_calls WHERE call_key = ?", (call_key,)
        ).fetchone()
        if call is None:
            _fail("budget_guard_unavailable")
        if call["state"] != "calling":
            # Idempotent for replay; an already frozen unknown stays frozen.
            row = _check_integrity(c, _budget_row(c), require_ok=False)
            _grant_budget_cap(
                c,
                call["job_id"],
                row,
                settings=settings,
                stage=call["stage"],
            )
            return
        row = _check_integrity(c, _budget_row(c), require_ok=False)
        reserved = call["reserved_micros"]
        new_spent = row["spent_micros"] + actual_micros
        new_reserved = row["reserved_micros"] - reserved
        if new_reserved < 0:
            _fail("budget_guard_unavailable")
        cap = _grant_budget_cap(
            c,
            call["job_id"],
            row,
            settings=settings,
            stage=call["stage"],
        )
        if cap is not None:
            job_after = (
                _job_committed(c, call["job_id"], exclude_call_id=call["id"])
                + actual_micros
            )
            overrun = actual_micros > reserved or job_after > cap
        else:
            overrun = (
                actual_micros > reserved
                or new_spent + new_reserved + row["unknown_micros"]
                > row["limit_micros"]
            )
        guard_state = "fail_closed" if overrun or row["guard_state"] != "ok" else "ok"
        c.execute(
            """UPDATE mobile_budget_calls SET state='settled', actual_micros=?,
            updated_ms=? WHERE id=? AND state='calling'""",
            (actual_micros, now, call["id"]),
        )
        c.execute(
            """UPDATE mobile_budget SET spent_micros=?, reserved_micros=?,
            guard_state=?, updated_ms=? WHERE id=1""",
            (new_spent, new_reserved, guard_state, now),
        )
    except sqlite3.Error:
        _fail("budget_guard_unavailable")


def freeze_key(c, call_key: str, now: int) -> None:
    """Keep the full reservation frozen when the outcome or usage is unknown."""
    try:
        call = c.execute(
            "SELECT * FROM mobile_budget_calls WHERE call_key = ?", (call_key,)
        ).fetchone()
        if call is None or call["state"] != "calling":
            return
        row = _check_integrity(c, _budget_row(c), require_ok=False)
        reserved = call["reserved_micros"]
        new_reserved = row["reserved_micros"] - reserved
        if new_reserved < 0:
            _fail("budget_guard_unavailable")
        c.execute(
            "UPDATE mobile_budget_calls SET state='unknown', updated_ms=? WHERE id=? AND state='calling'",
            (now, call["id"]),
        )
        c.execute(
            """UPDATE mobile_budget SET reserved_micros=?, unknown_micros=unknown_micros+?,
            updated_ms=? WHERE id=1""",
            (new_reserved, reserved, now),
        )
    except sqlite3.Error:
        _fail("budget_guard_unavailable")


def freeze_stage(c, job_id: str, stage: str, now: int) -> None:
    """Freeze any calls of this job/stage still marked calling when the stage ends."""
    try:
        rows = c.execute(
            """SELECT id, reserved_micros FROM mobile_budget_calls
            WHERE job_id=? AND stage=? AND state='calling'""",
            (job_id, stage),
        ).fetchall()
        if not rows:
            return
        row = _check_integrity(c, _budget_row(c), require_ok=False)
        total = sum(r["reserved_micros"] for r in rows)
        new_reserved = row["reserved_micros"] - total
        if new_reserved < 0:
            _fail("budget_guard_unavailable")
        c.executemany(
            "UPDATE mobile_budget_calls SET state='unknown', updated_ms=? WHERE id=? AND state='calling'",
            [(now, r["id"]) for r in rows],
        )
        c.execute(
            """UPDATE mobile_budget SET reserved_micros=?, unknown_micros=unknown_micros+?,
            updated_ms=? WHERE id=1""",
            (new_reserved, total, now),
        )
    except sqlite3.Error:
        _fail("budget_guard_unavailable")


def recover_after_restart(database, now: int) -> None:
    """Freeze orphaned in-flight calls after a worker interruption.

    A submitted ASR call with a remote id may still be resumed and settled by the
    next worker, so its reservation remains in reserved. Everything else is frozen.
    """
    try:
        with closing(database.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            row = _check_integrity(c, _budget_row(c), require_ok=False)
            calls = c.execute(
                "SELECT * FROM mobile_budget_calls WHERE state='calling'"
            ).fetchall()
            frozen = []
            for call in calls:
                keep = False
                if call["stage"] == "asr":
                    parts = call["call_key"].split(":")
                    if len(parts) == 4 and parts[0] == "asr" and parts[2] == "transcribing":
                        try:
                            attempt = int(parts[3])
                        except ValueError:
                            attempt = -1
                        stage = None
                        if attempt > 0:
                            stage = c.execute(
                                """SELECT submit_state, remote_id FROM mobile_stages
                                WHERE job_id=? AND stage='transcribing' AND attempt=?""",
                                (parts[1], attempt),
                            ).fetchone()
                        if (
                            stage is not None
                            and stage["submit_state"] == "submitted"
                            and stage["remote_id"]
                        ):
                            keep = True
                if not keep:
                    frozen.append(call)
            if frozen:
                total = sum(x["reserved_micros"] for x in frozen)
                new_reserved = row["reserved_micros"] - total
                if new_reserved < 0:
                    _fail("budget_guard_unavailable")
                c.executemany(
                    """UPDATE mobile_budget_calls SET state='unknown', updated_ms=?
                    WHERE id=? AND state='calling'""",
                    [(now, x["id"]) for x in frozen],
                )
                c.execute(
                    """UPDATE mobile_budget SET reserved_micros=?,
                    unknown_micros=unknown_micros+?, updated_ms=? WHERE id=1""",
                    (new_reserved, total, now),
                )
            _check_integrity(c, _budget_row(c), require_ok=False)
    except sqlite3.Error:
        _fail("budget_guard_unavailable")


def snapshot(database) -> dict:
    """Read-only view for tests and operational evidence."""
    with closing(database.connect()) as c:
        row = _budget_row(c)
        calls = [
            dict(r)
            for r in c.execute(
                "SELECT stage,call_key,state,reserved_micros,actual_micros FROM mobile_budget_calls ORDER BY id"
            )
        ]
    return {
        "ledger": dict(row) if row else None,
        "calls": calls,
        "available_micros": (
            row["limit_micros"]
            - row["spent_micros"]
            - row["reserved_micros"]
            - row["unknown_micros"]
            if row
            else 0
        ),
    }
