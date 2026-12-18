BEGIN IMMEDIATE;
-- Global CNY budget ledger shared by every mobile ASR and LLM call (not per job).
-- All amounts are integer micro-CNY (1 CNY = 1,000,000 micros) to avoid rounding drift.
CREATE TABLE IF NOT EXISTS mobile_budget (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    currency TEXT NOT NULL CHECK(currency = 'CNY'),
    limit_micros INTEGER NOT NULL CHECK(limit_micros > 0),
    spent_micros INTEGER NOT NULL DEFAULT 0 CHECK(spent_micros >= 0),
    reserved_micros INTEGER NOT NULL DEFAULT 0 CHECK(reserved_micros >= 0),
    unknown_micros INTEGER NOT NULL DEFAULT 0 CHECK(unknown_micros >= 0),
    guard_state TEXT NOT NULL DEFAULT 'ok' CHECK(guard_state IN ('ok','fail_closed')),
    pricing_version TEXT NOT NULL,
    updated_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS mobile_budget_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN ('asr','summary','highlight')),
    call_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK(state IN ('calling','settled','unknown')),
    reserved_micros INTEGER NOT NULL CHECK(reserved_micros > 0),
    actual_micros INTEGER CHECK(actual_micros IS NULL OR actual_micros >= 0),
    currency TEXT NOT NULL CHECK(currency = 'CNY'),
    pricing_version TEXT NOT NULL,
    created_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL,
    CHECK((state = 'settled') = (actual_micros IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS mobile_budget_calls_job ON mobile_budget_calls(job_id, stage, state);
COMMIT;
