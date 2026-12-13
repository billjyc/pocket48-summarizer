-- Design candidate. Not loaded by Database.initialize().
-- Apply only to disposable databases with migration 038.
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS mobile_analysis_plans (
    job_id TEXT PRIMARY KEY NOT NULL REFERENCES mobile_jobs(id) ON DELETE CASCADE,
    config_json TEXT NOT NULL CHECK(json_valid(config_json)),
    asr_digest TEXT NOT NULL,
    mapping_digest TEXT NOT NULL,
    summary_digest TEXT NOT NULL,
    deadline_ms INTEGER NOT NULL,
    raw_version INTEGER CHECK(raw_version > 0),
    transcript_version INTEGER CHECK(transcript_version > 0),
    segment_count INTEGER CHECK(segment_count >= 0),
    reserved_calls INTEGER NOT NULL DEFAULT 0 CHECK(reserved_calls >= 0),
    reserved_tokens INTEGER NOT NULL DEFAULT 0 CHECK(reserved_tokens >= 0),
    CHECK ((transcript_version IS NULL) = (segment_count IS NULL)),
    CHECK (transcript_version IS NULL OR raw_version IS NOT NULL)
);

-- Write in bounded batches. Publish by changing transcript_version on the plan.
CREATE TABLE IF NOT EXISTS mobile_segments (
    job_id TEXT NOT NULL REFERENCES mobile_analysis_plans(job_id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK(version > 0),
    segment_id TEXT NOT NULL,
    channel_id INTEGER NOT NULL CHECK(channel_id >= 0),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    audio_start_ms INTEGER NOT NULL CHECK(audio_start_ms >= 0),
    audio_end_ms INTEGER NOT NULL CHECK(audio_end_ms > audio_start_ms),
    start_ms INTEGER NOT NULL CHECK(start_ms >= 0),
    end_ms INTEGER NOT NULL CHECK(end_ms > start_ms),
    text TEXT NOT NULL CHECK(length(text) > 0),
    speaker TEXT,
    words_json TEXT CHECK(words_json IS NULL OR
        (json_valid(words_json) AND json_type(words_json) = 'array')),
    PRIMARY KEY(job_id,version,segment_id),
    UNIQUE(job_id,version,channel_id,ordinal)
);
CREATE INDEX IF NOT EXISTS mobile_segments_scan
    ON mobile_segments(job_id,version,start_ms,channel_id,ordinal);

-- Level 0 summarizes primary windows. Parent inputs name ordered child digests.
CREATE TABLE IF NOT EXISTS mobile_summary_nodes (
    job_id TEXT NOT NULL REFERENCES mobile_analysis_plans(job_id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK(version > 0),
    level INTEGER NOT NULL CHECK(level >= 0),
    node_index INTEGER NOT NULL CHECK(node_index >= 0),
    input_digest TEXT NOT NULL,
    start_ms INTEGER NOT NULL CHECK(start_ms >= 0),
    end_ms INTEGER NOT NULL CHECK(end_ms > start_ms),
    state TEXT NOT NULL CHECK(state IN ('pending','calling','unknown','failed','done')),
    calls INTEGER NOT NULL DEFAULT 0 CHECK(calls >= 0),
    payload_json TEXT CHECK(payload_json IS NULL OR
        (json_valid(payload_json) AND length(CAST(payload_json AS BLOB)) <= 65536)),
    error_code TEXT,
    PRIMARY KEY(job_id,version,level,node_index),
    CHECK((state='done') = (payload_json IS NOT NULL))
);
COMMIT;
