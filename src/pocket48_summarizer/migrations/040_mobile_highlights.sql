BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS mobile_highlight_runs (
    job_id TEXT NOT NULL REFERENCES mobile_jobs(id) ON DELETE CASCADE,
    run_no INTEGER NOT NULL,
    base_version INTEGER NOT NULL,
    published_version INTEGER,
    scan_digest TEXT NOT NULL,
    rank_digest TEXT NOT NULL,
    config_json TEXT NOT NULL CHECK(json_valid(config_json)),
    preferences_json TEXT NOT NULL CHECK(json_valid(preferences_json)),
    comments_json TEXT NOT NULL CHECK(json_valid(comments_json)),
    paid INTEGER NOT NULL CHECK(paid IN (0,1)),
    created_ms INTEGER NOT NULL,
    PRIMARY KEY(job_id,run_no),
    UNIQUE(job_id,published_version)
);
CREATE TABLE IF NOT EXISTS mobile_highlight_blocks (
    job_id TEXT NOT NULL REFERENCES mobile_jobs(id) ON DELETE CASCADE,
    scan_digest TEXT NOT NULL,
    block_no INTEGER NOT NULL,
    input_digest TEXT NOT NULL,
    payload_json TEXT CHECK(payload_json IS NULL OR json_valid(payload_json)),
    PRIMARY KEY(job_id,scan_digest,block_no)
);
CREATE TABLE IF NOT EXISTS mobile_highlight_calls (
    job_id TEXT NOT NULL,
    scan_digest TEXT NOT NULL,
    block_no INTEGER NOT NULL,
    attempt INTEGER NOT NULL CHECK(attempt IN (1,2)),
    run_no INTEGER NOT NULL,
    epoch INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('calling','done','failed','unknown')),
    reserved INTEGER NOT NULL,
    started_ms INTEGER NOT NULL,
    ended_ms INTEGER,
    usage_json TEXT,
    PRIMARY KEY(job_id,scan_digest,block_no,attempt),
    FOREIGN KEY(job_id,run_no) REFERENCES mobile_highlight_runs(job_id,run_no) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS mobile_highlight_actions (
    job_id TEXT NOT NULL REFERENCES mobile_jobs(id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    expires_ms INTEGER NOT NULL,
    PRIMARY KEY(owner_id,request_key)
);
COMMIT;
