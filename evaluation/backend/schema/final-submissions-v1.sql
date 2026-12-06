-- Additive, shared SQLite/PostgreSQL schema. No changes to historical uploads.
CREATE TABLE IF NOT EXISTS final_submission_locks (
    competition_id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS final_submission_choices (
    competition_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    snapshot_json TEXT NOT NULL,
    PRIMARY KEY (competition_id, team_id)
);
CREATE TABLE IF NOT EXISTS final_submission_batches (
    competition_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL UNIQUE,
    frozen_at TEXT NOT NULL,
    frozen_by TEXT NOT NULL,
    started_at TEXT,
    config_json TEXT,
    roster_json TEXT NOT NULL
);
