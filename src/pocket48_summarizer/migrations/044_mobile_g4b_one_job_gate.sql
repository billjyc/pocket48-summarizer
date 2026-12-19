BEGIN IMMEDIATE;
-- G4-B one-shot authorization record, independent of mobile_jobs lifecycle.
-- One row per database; consumed once and never reset by deleting a job,
-- changing a job id, or resetting idempotency keys.
CREATE TABLE IF NOT EXISTS mobile_g4b_authorization (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    policy TEXT NOT NULL CHECK(policy = 'g4b-one-job-v1'),
    state TEXT NOT NULL CHECK(state IN ('available','consumed')),
    job_id TEXT,
    owner_id TEXT,
    claimed_ms INTEGER,
    created_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL,
    CHECK (
        (state = 'available'
         AND job_id IS NULL AND owner_id IS NULL AND claimed_ms IS NULL)
        OR
        (state = 'consumed'
         AND job_id IS NOT NULL AND owner_id IS NOT NULL AND claimed_ms IS NOT NULL)
    )
);

INSERT OR IGNORE INTO mobile_g4b_authorization
(id, policy, state, job_id, owner_id, claimed_ms, created_ms, updated_ms)
VALUES (1, 'g4b-one-job-v1', 'available', NULL, NULL, NULL, 0, 0);
COMMIT;
