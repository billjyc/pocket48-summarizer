BEGIN IMMEDIATE;
-- G4-B multi-batch authorization grants (policy g4b-multi-grant-v2).
-- Historical mobile_g4b_authorization (migration 044) is never modified or reset;
-- a consumed legacy row is backfilled as generation 1 for traceability.
CREATE TABLE IF NOT EXISTS mobile_authorization_grants (
    grant_id TEXT PRIMARY KEY NOT NULL CHECK(length(grant_id) BETWEEN 1 AND 128),
    policy TEXT NOT NULL CHECK(policy IN ('g4b-one-job-v1','g4b-multi-grant-v2')),
    generation INTEGER NOT NULL UNIQUE CHECK(generation > 0),
    state TEXT NOT NULL CHECK(state IN ('available','consumed','revoked','expired')),
    authorization_reference TEXT NOT NULL
        CHECK(length(authorization_reference) BETWEEN 1 AND 200),
    authorized_scope_json TEXT NOT NULL CHECK(json_valid(authorized_scope_json)),
    max_budget_micros INTEGER NOT NULL CHECK(max_budget_micros > 0),
    job_id TEXT UNIQUE,
    owner_id TEXT,
    created_ms INTEGER NOT NULL,
    claimed_ms INTEGER,
    consumed_ms INTEGER,
    expires_ms INTEGER NOT NULL,
    created_by TEXT NOT NULL CHECK(length(created_by) BETWEEN 1 AND 64),
    revoked_ms INTEGER,
    revoked_by TEXT,
    revoke_reason TEXT,
    issue_key TEXT UNIQUE,
    request_digest TEXT,
    CHECK(expires_ms > created_ms),
    CHECK(
        (state = 'available'
         AND job_id IS NULL AND owner_id IS NULL AND claimed_ms IS NULL
         AND consumed_ms IS NULL AND revoked_ms IS NULL AND revoked_by IS NULL
         AND revoke_reason IS NULL)
        OR
        (state = 'consumed'
         AND job_id IS NOT NULL AND owner_id IS NOT NULL AND claimed_ms IS NOT NULL
         AND consumed_ms IS NOT NULL AND revoked_ms IS NULL AND revoked_by IS NULL
         AND revoke_reason IS NULL)
        OR
        (state = 'revoked'
         AND job_id IS NULL AND owner_id IS NULL AND claimed_ms IS NULL
         AND consumed_ms IS NULL AND revoked_ms IS NOT NULL AND revoked_by IS NOT NULL
         AND revoke_reason IS NOT NULL)
        OR
        (state = 'expired'
         AND job_id IS NULL AND owner_id IS NULL AND claimed_ms IS NULL
         AND consumed_ms IS NULL AND revoked_ms IS NULL AND revoked_by IS NULL
         AND revoke_reason IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS mobile_authorization_grants_state
    ON mobile_authorization_grants(state, generation);
CREATE INDEX IF NOT EXISTS mobile_authorization_grants_job
    ON mobile_authorization_grants(job_id);
CREATE TRIGGER IF NOT EXISTS mobile_authorization_grants_no_delete
BEFORE DELETE ON mobile_authorization_grants
BEGIN SELECT RAISE(ABORT, 'mobile_authorization_grants is append-only'); END;
CREATE TRIGGER IF NOT EXISTS mobile_authorization_grants_terminal_immutable
BEFORE UPDATE ON mobile_authorization_grants
WHEN OLD.state IN ('consumed','revoked','expired')
BEGIN SELECT RAISE(ABORT, 'terminal authorization grants are immutable'); END;

CREATE TABLE IF NOT EXISTS mobile_authorization_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    grant_id TEXT NOT NULL,
    event TEXT NOT NULL CHECK(event IN ('issued','consumed','revoked','expired')),
    actor TEXT NOT NULL CHECK(length(actor) BETWEEN 1 AND 64),
    detail TEXT NOT NULL CHECK(length(detail) BETWEEN 1 AND 1000),
    created_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS mobile_authorization_events_grant
    ON mobile_authorization_events(grant_id, id);
CREATE TRIGGER IF NOT EXISTS mobile_authorization_events_no_update
BEFORE UPDATE ON mobile_authorization_events
BEGIN SELECT RAISE(ABORT, 'mobile_authorization_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS mobile_authorization_events_no_delete
BEFORE DELETE ON mobile_authorization_events
BEGIN SELECT RAISE(ABORT, 'mobile_authorization_events is append-only'); END;

-- Backfill only a consumed legacy authorization: a fresh database's seeded
-- 'available' row did not authorize any job and must not create a free grant.
-- Idempotent for repeated/interrupted migration retries: never duplicate a
-- grant for the same legacy job and allocate the next monotonic generation.
INSERT INTO mobile_authorization_grants(
    grant_id, policy, generation, state, authorization_reference,
    authorized_scope_json, max_budget_micros, job_id, owner_id,
    created_ms, claimed_ms, consumed_ms, expires_ms, created_by
)
SELECT
    'legacy-g4b-one-job-v1-1',
    'g4b-one-job-v1',
    (SELECT COALESCE(MAX(generation),0)+1 FROM mobile_authorization_grants),
    'consumed',
    'migration:046:mobile_g4b_authorization#1',
    '{"analysis":true,"highlight_reanalysis":false,"highlights":true}',
    5000000,
    job_id,
    owner_id,
    created_ms,
    claimed_ms,
    claimed_ms,
    CASE WHEN claimed_ms > created_ms THEN claimed_ms + 1 ELSE created_ms + 1 END,
    'migration:046'
FROM mobile_g4b_authorization
WHERE id = 1 AND policy = 'g4b-one-job-v1' AND state = 'consumed'
  AND NOT EXISTS (
      SELECT 1 FROM mobile_authorization_grants
      WHERE grant_id = 'legacy-g4b-one-job-v1-1'
         OR job_id = mobile_g4b_authorization.job_id
  );

INSERT INTO mobile_authorization_events(grant_id, event, actor, detail, created_ms)
SELECT 'legacy-g4b-one-job-v1-1', 'consumed', 'migration:046',
       'backfilled consumed legacy mobile_g4b_authorization#1', claimed_ms
FROM mobile_authorization_grants
WHERE grant_id = 'legacy-g4b-one-job-v1-1'
  AND NOT EXISTS (
      SELECT 1 FROM mobile_authorization_events
      WHERE grant_id = 'legacy-g4b-one-job-v1-1'
  );
COMMIT;
