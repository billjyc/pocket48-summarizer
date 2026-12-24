-- AI-04 FIX-01: keep explicit creation timestamp alongside updated_at_ms.
-- Existing rows are backfilled from updated_at_ms; no AI results or budget rows
-- are modified and the table remains cascade-scoped to mobile_jobs.
BEGIN IMMEDIATE;
ALTER TABLE mobile_highlight_reviews ADD COLUMN created_ms INTEGER NOT NULL DEFAULT 0;
UPDATE mobile_highlight_reviews SET created_ms = updated_at_ms WHERE created_ms = 0;
COMMIT;
