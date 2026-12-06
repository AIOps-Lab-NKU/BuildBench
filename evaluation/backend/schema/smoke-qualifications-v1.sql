-- Additive receipt ledger. A terminal run is never overwritten by a rerun.
CREATE TABLE IF NOT EXISTS smoke_qualification_runs (
    run_id TEXT PRIMARY KEY,
    competition_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    archive_sha256 TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    contract_id TEXT NOT NULL,
    environment_id TEXT NOT NULL,
    model_mode TEXT NOT NULL,
    status TEXT NOT NULL,
    queued_at TEXT NOT NULL,
    finished_at TEXT,
    receipt_json TEXT,
    legacy_snapshot_json TEXT,
    UNIQUE (competition_id, submission_id, attempt_no)
);
CREATE INDEX IF NOT EXISTS smoke_qualification_submission_idx
ON smoke_qualification_runs (competition_id, submission_id, attempt_no);
