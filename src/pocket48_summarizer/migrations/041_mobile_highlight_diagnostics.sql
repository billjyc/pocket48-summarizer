BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS mobile_highlight_diagnostics (
    job_id TEXT NOT NULL,
    scan_digest TEXT NOT NULL,
    block_no INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    http_status INTEGER,
    provider_request_id TEXT,
    failure_code TEXT,
    PRIMARY KEY(job_id,scan_digest,block_no,attempt),
    FOREIGN KEY(job_id,scan_digest,block_no,attempt)
        REFERENCES mobile_highlight_calls(job_id,scan_digest,block_no,attempt)
        ON DELETE CASCADE
);
COMMIT;
