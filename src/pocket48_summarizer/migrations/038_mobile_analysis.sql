BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS mobile_tokens (
    token_digest TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE CHECK(owner_id <> 'local'),
    created_ms INTEGER NOT NULL,
    expires_ms INTEGER NOT NULL CHECK(expires_ms > created_ms),
    revoked_ms INTEGER
);
CREATE INDEX IF NOT EXISTS mobile_tokens_owner ON mobile_tokens(owner_id);
CREATE INDEX IF NOT EXISTS mobile_tokens_expiry ON mobile_tokens(expires_ms);

CREATE TABLE IF NOT EXISTS mobile_uploads (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES users(id) CHECK(owner_id <> 'local'),
    object_key TEXT NOT NULL UNIQUE CHECK(object_key GLOB 'mobile/v1/audio/?*'),
    declaration_json TEXT NOT NULL CHECK(json_valid(declaration_json)),
    size_bytes INTEGER NOT NULL CHECK(size_bytes BETWEEN 1 AND 268435456),
    actual_bytes INTEGER CHECK(actual_bytes >= 0),
    etag TEXT,
    crc64 TEXT,
    state TEXT NOT NULL CHECK(state IN ('issued','verified','bound','rejected','deleting','deleted')),
    revision INTEGER NOT NULL DEFAULT 0,
    created_ms INTEGER NOT NULL,
    grant_until_ms INTEGER NOT NULL,
    reserve_until_ms INTEGER NOT NULL CHECK(reserve_until_ms >= grant_until_ms),
    verified_ms INTEGER,
    retain_until_ms INTEGER,
    cleanup_after_ms INTEGER,
    grant_count INTEGER NOT NULL DEFAULT 1,
    delete_attempts INTEGER NOT NULL DEFAULT 0,
    UNIQUE(owner_id,id),
    CHECK(state NOT IN ('verified','bound') OR
          (verified_ms IS NOT NULL AND actual_bytes IS NOT NULL AND actual_bytes = size_bytes))
);
CREATE INDEX IF NOT EXISTS mobile_uploads_cleanup ON mobile_uploads(state,cleanup_after_ms);
CREATE INDEX IF NOT EXISTS mobile_uploads_quota ON mobile_uploads(owner_id,created_ms);

CREATE TABLE IF NOT EXISTS mobile_jobs (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES users(id),
    upload_id TEXT NOT NULL UNIQUE,
    source_json TEXT NOT NULL CHECK(json_valid(source_json)),
    audio_json TEXT NOT NULL CHECK(json_valid(audio_json)),
    options_json TEXT NOT NULL CHECK(json_valid(options_json)),
    danmaku_offset_ms INTEGER NOT NULL DEFAULT 0 CHECK(abs(danmaku_offset_ms) <= 18000000),
    state TEXT NOT NULL CHECK(state IN ('queued','transcribing','normalizing','summarizing',
        'highlighting','completed','failed','partial_failed','cancelling','cancelled')),
    failed_stage TEXT,
    modules_json TEXT NOT NULL CHECK(json_valid(modules_json)),
    error_json TEXT CHECK(error_json IS NULL OR json_valid(error_json)),
    warnings_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(warnings_json)),
    revision INTEGER NOT NULL DEFAULT 0,
    result_version INTEGER NOT NULL DEFAULT 0 CHECK(result_version >= 0),
    created_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL,
    next_run_ms INTEGER NOT NULL,
    lease_owner TEXT,
    lease_until_ms INTEGER,
    epoch INTEGER NOT NULL DEFAULT 0,
    CHECK((lease_owner IS NULL) = (lease_until_ms IS NULL)),
    FOREIGN KEY(owner_id,upload_id) REFERENCES mobile_uploads(owner_id,id)
);
CREATE INDEX IF NOT EXISTS mobile_jobs_ready ON mobile_jobs(state,next_run_ms,created_ms,id);
CREATE INDEX IF NOT EXISTS mobile_jobs_owner ON mobile_jobs(owner_id,created_ms);

CREATE TABLE IF NOT EXISTS mobile_actions (
    owner_id TEXT NOT NULL REFERENCES users(id),
    operation TEXT NOT NULL CHECK(operation IN ('grant','create','retry','cancel')),
    key TEXT NOT NULL CHECK(length(key) BETWEEN 1 AND 128),
    request_digest TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    created_ms INTEGER NOT NULL,
    expires_ms INTEGER NOT NULL CHECK(expires_ms > created_ms),
    PRIMARY KEY(owner_id,operation,key)
);
CREATE INDEX IF NOT EXISTS mobile_actions_expiry ON mobile_actions(expires_ms);

CREATE TABLE IF NOT EXISTS mobile_danmaku (
    job_id TEXT NOT NULL REFERENCES mobile_jobs(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    time_ms INTEGER NOT NULL CHECK(time_ms >= 0),
    nickname TEXT NOT NULL CHECK(length(nickname) <= 64),
    text TEXT NOT NULL CHECK(length(text) BETWEEN 1 AND 512),
    PRIMARY KEY(job_id,seq),
    UNIQUE(job_id,item_id)
);

CREATE TABLE IF NOT EXISTS mobile_stages (
    job_id TEXT NOT NULL REFERENCES mobile_jobs(id) ON DELETE CASCADE,
    stage TEXT NOT NULL CHECK(stage IN ('transcribing','normalizing','summarizing','highlighting')),
    attempt INTEGER NOT NULL CHECK(attempt > 0),
    input_digest TEXT NOT NULL,
    adapter_version TEXT NOT NULL,
    submit_state TEXT NOT NULL CHECK(submit_state IN
        ('pending','submitting','unknown','submitted','completed','failed','cancelled')),
    remote_id TEXT,
    remote_read_until_ms INTEGER,
    checkpoint TEXT,
    error_code TEXT,
    started_ms INTEGER NOT NULL,
    ended_ms INTEGER,
    PRIMARY KEY(job_id,stage,attempt)
);
CREATE INDEX IF NOT EXISTS mobile_stages_remote ON mobile_stages(submit_state,remote_read_until_ms);

CREATE TABLE IF NOT EXISTS mobile_artifacts (
    job_id TEXT NOT NULL REFERENCES mobile_jobs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    version INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    digest TEXT NOT NULL,
    PRIMARY KEY(job_id,kind,version,seq)
);

CREATE TABLE IF NOT EXISTS mobile_results (
    job_id TEXT NOT NULL REFERENCES mobile_jobs(id) ON DELETE CASCADE,
    result_version INTEGER NOT NULL CHECK(result_version > 0),
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)
        AND length(CAST(payload_json AS BLOB)) <= 262144),
    created_ms INTEGER NOT NULL,
    PRIMARY KEY(job_id,result_version)
);

CREATE TABLE IF NOT EXISTS mobile_slots (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    job_id TEXT UNIQUE REFERENCES mobile_jobs(id),
    epoch INTEGER NOT NULL DEFAULT 0,
    lease_until_ms INTEGER,
    CHECK((job_id IS NULL) = (lease_until_ms IS NULL))
);
INSERT OR IGNORE INTO mobile_slots(id) VALUES (1);
CREATE TABLE IF NOT EXISTS mobile_limits (
    scope TEXT NOT NULL,
    at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS mobile_limits_scope ON mobile_limits(scope,at_ms);
CREATE INDEX IF NOT EXISTS mobile_limits_time ON mobile_limits(at_ms);
COMMIT;
