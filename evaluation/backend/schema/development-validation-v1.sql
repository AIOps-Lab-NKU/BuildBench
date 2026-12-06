PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS development_validation_runs (
    run_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'checking', 'queued', 'preparing', 'running', 'cancelling',
        'completed', 'cancelled', 'system_error'
    )),
    suite_id TEXT NOT NULL,
    suite_name TEXT NOT NULL,
    suite_version TEXT NOT NULL,
    suite_digest TEXT NOT NULL,
    suite_snapshot_json TEXT NOT NULL,
    bundle_filename TEXT NOT NULL,
    bundle_size_bytes INTEGER NOT NULL CHECK (bundle_size_bytes >= 0),
    bundle_sha256 TEXT NOT NULL,
    bundle_path TEXT NOT NULL,
    agent_name TEXT,
    agent_version TEXT,
    total_cases INTEGER NOT NULL CHECK (total_cases > 0),
    completed_cases INTEGER NOT NULL DEFAULT 0,
    queued_cases INTEGER NOT NULL DEFAULT 0,
    running_cases INTEGER NOT NULL DEFAULT 0,
    succeeded_cases INTEGER NOT NULL DEFAULT 0,
    failed_cases INTEGER NOT NULL DEFAULT 0,
    timeout_cases INTEGER NOT NULL DEFAULT 0,
    infrastructure_error_cases INTEGER NOT NULL DEFAULT 0,
    scorable_completed_cases INTEGER NOT NULL DEFAULT 0,
    cancellation_requested INTEGER NOT NULL DEFAULT 0,
    system_message TEXT,
    queued_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (owner_id, idempotency_key)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_development_validation_per_owner
ON development_validation_runs(owner_id)
WHERE status IN ('checking', 'queued', 'preparing', 'running', 'cancelling');

CREATE INDEX IF NOT EXISTS development_validation_runs_owner_created
ON development_validation_runs(owner_id, created_at DESC, run_id DESC);

CREATE TABLE IF NOT EXISTS development_validation_cases (
    run_id TEXT NOT NULL
        REFERENCES development_validation_runs(run_id) ON DELETE CASCADE,
    case_id TEXT NOT NULL,
    case_ordinal INTEGER NOT NULL CHECK (case_ordinal > 0),
    package_name TEXT NOT NULL,
    package_version TEXT,
    source_arch TEXT NOT NULL,
    target_arch TEXT NOT NULL,
    direction TEXT NOT NULL,
    baseline_path TEXT NOT NULL,
    source_sha256 TEXT,
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'preparing', 'canonicalizing', 'building',
        'succeeded', 'failed', 'invalid_worktree', 'invalid_patch',
        'timeout', 'infrastructure_error', 'cancelled'
    )),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    duration_seconds INTEGER,
    repair_size_bytes INTEGER,
    modified_files INTEGER,
    validator_status TEXT,
    message_internal TEXT,
    steps_json TEXT NOT NULL DEFAULT '[]',
    result_path TEXT,
    log_path TEXT,
    patch_path TEXT,
    lease_owner TEXT,
    lease_until TEXT,
    heartbeat_at TEXT,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, case_id),
    UNIQUE (run_id, case_ordinal)
);

CREATE INDEX IF NOT EXISTS development_validation_cases_claimable
ON development_validation_cases(status, lease_until, created_at);

CREATE INDEX IF NOT EXISTS development_validation_cases_run_ordinal
ON development_validation_cases(run_id, case_ordinal);

CREATE TABLE IF NOT EXISTS development_validation_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL
        REFERENCES development_validation_runs(run_id) ON DELETE CASCADE,
    case_id TEXT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    event_nonce TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS development_validation_events_run_stream
ON development_validation_events(run_id, case_id, event_id);

CREATE TABLE IF NOT EXISTS development_validation_workers (
    worker_id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('online', 'stopped')),
    concurrency INTEGER NOT NULL CHECK (concurrency > 0),
    worker_mode TEXT NOT NULL,
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    stopped_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS development_validation_workers_readiness
ON development_validation_workers(status, heartbeat_at);
