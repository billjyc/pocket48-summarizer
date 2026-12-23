-- AI-04 Review Fix 01: account-isolated per-highlight human review persistence.
-- Human review data is stored separately from mobile_results so AI snapshots
-- are never overwritten; rows cascade when the owning job is cleaned up.
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS mobile_highlight_reviews (
    job_id TEXT NOT NULL REFERENCES mobile_jobs(id) ON DELETE CASCADE,
    highlight_id TEXT NOT NULL CHECK(length(highlight_id) BETWEEN 1 AND 128),
    owner_id TEXT NOT NULL REFERENCES users(id),
    status TEXT NOT NULL CHECK(status IN ('pending','adopted','rejected')),
    edited_start_ms INTEGER CHECK(edited_start_ms IS NULL OR edited_start_ms >= 0),
    edited_end_ms INTEGER,
    base_result_version INTEGER NOT NULL CHECK(base_result_version > 0),
    result_version INTEGER NOT NULL CHECK(result_version > 0),
    review_version INTEGER NOT NULL CHECK(review_version > 0),
    updated_at_ms INTEGER NOT NULL CHECK(updated_at_ms >= 0),
    last_request_id TEXT
        CHECK(last_request_id IS NULL OR length(last_request_id) BETWEEN 1 AND 128),
    last_request_digest TEXT,
    PRIMARY KEY(job_id, highlight_id),
    CHECK(
        (edited_start_ms IS NULL AND edited_end_ms IS NULL)
        OR (edited_start_ms IS NOT NULL AND edited_end_ms IS NOT NULL
            AND edited_end_ms > edited_start_ms)
    )
);
CREATE INDEX IF NOT EXISTS mobile_highlight_reviews_owner
    ON mobile_highlight_reviews(owner_id, job_id, highlight_id);
COMMIT;
