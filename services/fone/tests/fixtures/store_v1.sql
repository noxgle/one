-- Fixture: baza w schemacie v1 (przed migracją 002_idempotency.sql).
-- Używana w tests/test_store.py do weryfikacji ścieżki v1 -> v2.

CREATE TABLE schema_version (
    version INTEGER PRIMARY KEY,
    applied_at REAL NOT NULL
);

INSERT INTO schema_version(version, applied_at) VALUES (1, 0.0);

CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    name TEXT,
    cwd TEXT NOT NULL,
    session_path TEXT,
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_used_at REAL NOT NULL
);

CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    attachments_json TEXT,
    result_text TEXT,
    error_code TEXT,
    error_msg TEXT,
    question TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL
);

CREATE INDEX idx_jobs_session_created
    ON jobs(session_id, created_at);

CREATE INDEX idx_jobs_status
    ON jobs(status);

CREATE TABLE job_events (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    event_json TEXT NOT NULL,
    PRIMARY KEY (job_id, seq)
);
