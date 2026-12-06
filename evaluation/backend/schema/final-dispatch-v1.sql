-- Additive outbox; use the SAME database/transaction as final choices.
CREATE TABLE IF NOT EXISTS final_dispatch_plans (
    competition_id TEXT PRIMARY KEY,
    configuration_digest TEXT NOT NULL,
    configuration_json TEXT NOT NULL,
    executor_policy TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS final_dispatch_outbox (
    competition_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    submission_sha256 TEXT NOT NULL,
    confirmation_revision INTEGER NOT NULL CHECK (confirmation_revision > 0),
    confirmation_digest TEXT NOT NULL,
    confirmation_json TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('pending', 'dispatched', 'blocked')),
    configuration_digest TEXT NOT NULL,
    configuration_json TEXT NOT NULL,
    evaluation_id TEXT UNIQUE REFERENCES full_evaluations(evaluation_id) ON DELETE RESTRICT,
    reason_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    dispatched_at TEXT,
    PRIMARY KEY (competition_id, team_id),
    CHECK ((state = 'dispatched' AND evaluation_id IS NOT NULL
            AND configuration_digest IS NOT NULL AND dispatched_at IS NOT NULL)
           OR (state <> 'dispatched' AND evaluation_id IS NULL))
);

CREATE INDEX IF NOT EXISTS final_dispatch_pending
ON final_dispatch_outbox(competition_id, state, created_at, team_id);
