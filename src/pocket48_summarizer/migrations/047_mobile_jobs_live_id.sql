-- AI-04: persist the Pocket48 live identifier on mobile analysis jobs.
-- Existing jobs keep live_id NULL; queries also fall back to the legacy
-- source_json.source_id convention for historical rows.
BEGIN IMMEDIATE;
ALTER TABLE mobile_jobs ADD COLUMN live_id TEXT
    CHECK(live_id IS NULL OR (length(live_id) BETWEEN 1 AND 128));
CREATE INDEX IF NOT EXISTS mobile_jobs_owner_live
    ON mobile_jobs(owner_id, live_id, created_ms, id);
CREATE INDEX IF NOT EXISTS mobile_jobs_owner_source_id
    ON mobile_jobs(owner_id, json_extract(source_json, '$.source_id'));
COMMIT;
