CREATE TABLE IF NOT EXISTS platform_schema_versions (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_schema_versions (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    email_normalized TEXT NOT NULL,
    institutional_email TEXT NOT NULL,
    institutional_email_normalized TEXT NOT NULL,
    institution TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'participant'
        CHECK (role IN ('participant', 'admin')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'disabled')),
    email_verified_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CONSTRAINT users_email_normalized_unique UNIQUE (email_normalized),
    CONSTRAINT users_school_email_normalized_unique
        UNIQUE (institutional_email_normalized)
);

CREATE TABLE IF NOT EXISTS teams (
    team_id TEXT PRIMARY KEY,
    competition_id TEXT NOT NULL,
    name TEXT NOT NULL,
    name_normalized TEXT NOT NULL,
    captain_user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'disabled', 'disqualified')),
    members_locked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CONSTRAINT teams_competition_name_unique
        UNIQUE (competition_id, name_normalized),
    CONSTRAINT teams_competition_captain_unique
        UNIQUE (competition_id, captain_user_id)
);

CREATE TABLE IF NOT EXISTS team_members (
    member_id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL REFERENCES teams(team_id) ON DELETE CASCADE,
    competition_id TEXT NOT NULL,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    email_normalized TEXT NOT NULL,
    institutional_email TEXT NOT NULL,
    institutional_email_normalized TEXT NOT NULL,
    institution TEXT NOT NULL,
    is_captain INTEGER NOT NULL DEFAULT 0 CHECK (is_captain IN (0, 1)),
    display_order INTEGER NOT NULL CHECK (display_order BETWEEN 1 AND 5),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CONSTRAINT team_members_team_email_unique UNIQUE (team_id, email_normalized),
    CONSTRAINT team_members_team_order_unique UNIQUE (team_id, display_order),
    CONSTRAINT team_members_competition_email_unique
        UNIQUE (competition_id, email_normalized),
    CONSTRAINT team_members_competition_school_email_unique
        UNIQUE (competition_id, institutional_email_normalized)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_captain_member_per_team
ON team_members(team_id) WHERE is_captain = 1;

CREATE TABLE IF NOT EXISTS competition_registrations (
    registration_id TEXT PRIMARY KEY,
    competition_id TEXT NOT NULL,
    team_id TEXT NOT NULL REFERENCES teams(team_id) ON DELETE CASCADE,
    accepted_rules_at TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    UNIQUE (competition_id, team_id)
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL,
    idle_expires_at TEXT NOT NULL,
    absolute_expires_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE INDEX IF NOT EXISTS sessions_user_active
ON sessions(user_id, revoked_at, absolute_expires_at);

CREATE TABLE IF NOT EXISTS account_audit_events (
    audit_id BIGSERIAL PRIMARY KEY,
    actor_user_id TEXT,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS account_audit_target
ON account_audit_events(target_type, target_id, audit_id);

CREATE TABLE IF NOT EXISTS registration_failure_events (
    failure_id TEXT PRIMARY KEY,
    competition_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    http_status INTEGER NOT NULL CHECK (http_status BETWEEN 400 AND 599),
    error_category TEXT NOT NULL,
    error_message TEXT NOT NULL,
    request_id TEXT NOT NULL UNIQUE,
    team_name TEXT NOT NULL DEFAULT '',
    email_hint TEXT NOT NULL DEFAULT '',
    client_fingerprint TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS registration_failure_competition_time
ON registration_failure_events(competition_id, occurred_at DESC);

CREATE TABLE IF NOT EXISTS auth_tokens (
    token_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    purpose TEXT NOT NULL CHECK (purpose IN ('email_verification', 'password_reset')),
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT
);

CREATE INDEX IF NOT EXISTS auth_tokens_user_purpose
ON auth_tokens(user_id, purpose, consumed_at, expires_at);

CREATE TABLE IF NOT EXISTS mail_outbox (
    mail_id TEXT PRIMARY KEY,
    recipient TEXT NOT NULL,
    template TEXT NOT NULL,
    subject TEXT NOT NULL,
    body_text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sent', 'failed')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT
);

CREATE INDEX IF NOT EXISTS mail_outbox_pending
ON mail_outbox(status, created_at);

CREATE TABLE IF NOT EXISTS submissions (
    submission_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    archive_path TEXT NOT NULL,
    size_bytes BIGINT NOT NULL CHECK (size_bytes >= 0),
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    agent_name TEXT,
    agent_version TEXT,
    record_json JSONB NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS submissions_team_created
ON submissions(team_id, created_at DESC);

CREATE TABLE IF NOT EXISTS evaluation_schema_versions (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS full_evaluations (
    evaluation_id TEXT PRIMARY KEY,
    submission_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'official' CHECK (kind = 'official'),
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'preparing', 'evaluating', 'finalizing',
        'completed', 'cancelled', 'system_error'
    )),
    submission_sha256 TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    agent_version TEXT NOT NULL,
    case_set_version TEXT NOT NULL,
    case_set_digest TEXT NOT NULL,
    runtime_image_digest TEXT NOT NULL,
    validator_image_digest TEXT NOT NULL,
    protocol_version TEXT NOT NULL,
    protocol_config_hash TEXT NOT NULL,
    feedback_policy TEXT NOT NULL CHECK (feedback_policy IN ('public_validation', 'hidden')),
    total_cases INTEGER NOT NULL CHECK (total_cases > 0),
    completed_cases INTEGER NOT NULL DEFAULT 0 CHECK (completed_cases >= 0 AND completed_cases <= total_cases),
    successful_cases INTEGER NOT NULL DEFAULT 0 CHECK (successful_cases >= 0 AND successful_cases <= total_cases),
    running_cases INTEGER NOT NULL DEFAULT 0 CHECK (running_cases >= 0 AND running_cases <= total_cases),
    infrastructure_retries INTEGER NOT NULL DEFAULT 0 CHECK (infrastructure_retries >= 0),
    score DOUBLE PRECISION,
    system_message TEXT,
    queued_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (submission_id, kind),
    UNIQUE (owner_id, idempotency_key),
    CHECK ((status = 'completed' AND score IS NOT NULL AND finished_at IS NOT NULL)
        OR (status <> 'completed' AND score IS NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_full_evaluation_per_owner
ON full_evaluations(owner_id)
WHERE status IN ('queued', 'preparing', 'evaluating', 'finalizing');

CREATE INDEX IF NOT EXISTS full_evaluations_owner_created
ON full_evaluations(owner_id, created_at DESC);

CREATE TABLE IF NOT EXISTS evaluation_case_runs (
    case_run_id TEXT PRIMARY KEY,
    evaluation_id TEXT NOT NULL REFERENCES full_evaluations(evaluation_id) ON DELETE CASCADE,
    case_snapshot_id TEXT NOT NULL,
    case_ordinal INTEGER NOT NULL CHECK (case_ordinal > 0),
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'agent_running', 'canonicalizing', 'final_validating',
        'succeeded', 'failed', 'unresolvable', 'timeout', 'no_fix',
        'agent_error', 'invalid_patch', 'infrastructure_error'
    )),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    agent_status TEXT,
    validator_status TEXT,
    duration_seconds INTEGER CHECK (duration_seconds IS NULL OR duration_seconds >= 0),
    agent_duration_seconds INTEGER CHECK (agent_duration_seconds IS NULL OR agent_duration_seconds >= 0),
    build_duration_seconds INTEGER CHECK (build_duration_seconds IS NULL OR build_duration_seconds >= 0),
    build_attempts INTEGER CHECK (build_attempts IS NULL OR build_attempts >= 0),
    repair_size_bytes INTEGER CHECK (repair_size_bytes IS NULL OR repair_size_bytes >= 0),
    modified_files INTEGER CHECK (modified_files IS NULL OR modified_files >= 0),
    result_internal_path TEXT,
    message_internal TEXT,
    lease_owner TEXT,
    lease_until TEXT,
    heartbeat_at TEXT,
    retry_after TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (evaluation_id, case_snapshot_id),
    UNIQUE (evaluation_id, case_ordinal)
);

CREATE INDEX IF NOT EXISTS case_runs_claimable
ON evaluation_case_runs(status, lease_until, created_at);
CREATE INDEX IF NOT EXISTS case_runs_evaluation
ON evaluation_case_runs(evaluation_id, case_ordinal);

CREATE TABLE IF NOT EXISTS evaluation_workers (
    worker_id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('online', 'stopped')),
    concurrency INTEGER NOT NULL CHECK (concurrency > 0),
    case_set_version TEXT NOT NULL,
    case_set_digest TEXT NOT NULL,
    runtime_image_digest TEXT NOT NULL,
    validator_image_digest TEXT NOT NULL,
    protocol_version TEXT NOT NULL,
    protocol_config_hash TEXT NOT NULL,
    isolation_mode TEXT NOT NULL,
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    stopped_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS evaluation_workers_compatibility
ON evaluation_workers(status, case_set_version, case_set_digest,
    runtime_image_digest, validator_image_digest, protocol_version,
    protocol_config_hash, heartbeat_at);

CREATE TABLE IF NOT EXISTS evaluation_events (
    event_id BIGSERIAL PRIMARY KEY,
    evaluation_id TEXT NOT NULL REFERENCES full_evaluations(evaluation_id) ON DELETE CASCADE,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'snapshot', 'phase', 'progress', 'heartbeat', 'completed', 'system_error'
    )),
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS evaluation_events_stream
ON evaluation_events(evaluation_id, event_id);

CREATE TABLE IF NOT EXISTS evaluation_audit_events (
    audit_id BIGSERIAL PRIMARY KEY,
    actor_id TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS evaluation_audit_target
ON evaluation_audit_events(target_type, target_id, audit_id);

CREATE TABLE IF NOT EXISTS leaderboard_entries (
    entry_id TEXT PRIMARY KEY,
    evaluation_id TEXT NOT NULL UNIQUE REFERENCES full_evaluations(evaluation_id) ON DELETE RESTRICT,
    owner_id TEXT NOT NULL,
    team_name TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    agent_version TEXT NOT NULL,
    score DOUBLE PRECISION NOT NULL CHECK (score >= 0.0 AND score <= 1.0),
    successful_cases INTEGER NOT NULL CHECK (successful_cases >= 0),
    total_cases INTEGER NOT NULL CHECK (total_cases > 0),
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds >= 0),
    case_set_version TEXT NOT NULL,
    case_set_digest TEXT NOT NULL,
    protocol_version TEXT NOT NULL,
    protocol_config_hash TEXT NOT NULL,
    published_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE INDEX IF NOT EXISTS leaderboard_version_rank
ON leaderboard_entries(case_set_version, protocol_version, revoked_at,
    score DESC, successful_cases DESC, duration_seconds ASC, published_at ASC);

INSERT INTO platform_schema_versions(version, applied_at)
VALUES (1, to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'))
ON CONFLICT (version) DO NOTHING;
INSERT INTO account_schema_versions(version, applied_at)
VALUES (3, to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'))
ON CONFLICT (version) DO NOTHING;
INSERT INTO account_schema_versions(version, applied_at)
VALUES (5, to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'))
ON CONFLICT (version) DO NOTHING;
INSERT INTO evaluation_schema_versions(version, applied_at)
VALUES (5, to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'))
ON CONFLICT (version) DO NOTHING;
