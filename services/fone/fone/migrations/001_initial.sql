-- Faza 4, wersja 1: sesje, joby i transkrypty.
-- Uwaga: runner dzieli plik na instrukcje po średnikach (bez średników
-- wewnątrz literałów/triggerów). Każda migracja jest stosowana atomowo.

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    name TEXT,
    cwd TEXT NOT NULL,
    session_path TEXT,
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_used_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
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

CREATE INDEX IF NOT EXISTS idx_jobs_session_created
    ON jobs(session_id, created_at);

CREATE INDEX IF NOT EXISTS idx_jobs_status
    ON jobs(status);

CREATE TABLE IF NOT EXISTS job_events (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    event_json TEXT NOT NULL,
    PRIMARY KEY (job_id, seq)
);
