BEGIN IMMEDIATE;
-- Append-only audit for manual resolution of one unresolved remote call (job, stage, attempt).
CREATE TABLE IF NOT EXISTS mobile_reconciliations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- No foreign key: the audit must outlive job retention deletes.
    job_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    previous_state TEXT NOT NULL,
    new_state TEXT NOT NULL,
    provider_request_id TEXT NOT NULL CHECK(length(provider_request_id) BETWEEN 1 AND 128),
    provider_status INTEGER NOT NULL CHECK(provider_status BETWEEN 100 AND 599),
    provider_code TEXT NOT NULL CHECK(length(provider_code) BETWEEN 1 AND 80),
    evidence TEXT NOT NULL CHECK(length(evidence) BETWEEN 1 AND 1000),
    operator TEXT NOT NULL CHECK(length(operator) BETWEEN 1 AND 64),
    created_ms INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS mobile_reconciliations_no_update
BEFORE UPDATE ON mobile_reconciliations
BEGIN SELECT RAISE(ABORT, 'mobile_reconciliations is append-only'); END;
CREATE TRIGGER IF NOT EXISTS mobile_reconciliations_no_delete
BEFORE DELETE ON mobile_reconciliations
BEGIN SELECT RAISE(ABORT, 'mobile_reconciliations is append-only'); END;
-- Provider-reported token usage for each summary node (NULL when the provider sent none).
ALTER TABLE mobile_summary_nodes ADD COLUMN usage_json TEXT
    CHECK(usage_json IS NULL OR json_valid(usage_json));
COMMIT;
