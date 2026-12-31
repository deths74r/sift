-- 001_initial.sql: Core collaboration schema for Sift

CREATE TABLE IF NOT EXISTS workspaces (
    workspace_id TEXT PRIMARY KEY,
    workspace_path TEXT NOT NULL UNIQUE,
    project_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_threads_workspace_updated ON threads(workspace_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS review_requests (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    requested_by TEXT NOT NULL,
    title TEXT NOT NULL,
    problem_statement TEXT NOT NULL,
    reviewers_json TEXT NOT NULL,
    independent INTEGER NOT NULL DEFAULT 1,
    visibility_state TEXT NOT NULL DEFAULT 'visible',
    reveal_deadline TEXT,
    revealed_at TEXT,
    revealed_by TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    references_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_review_requests_workspace ON review_requests(workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_review_requests_thread ON review_requests(thread_id);

CREATE TABLE IF NOT EXISTS review_submissions (
    id TEXT PRIMARY KEY,
    review_request_id TEXT NOT NULL REFERENCES review_requests(id) ON DELETE CASCADE,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    reviewer TEXT NOT NULL,
    verdict TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    summary TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    file_refs_json TEXT NOT NULL DEFAULT '[]',
    reproduction_steps_json TEXT NOT NULL DEFAULT '[]',
    alternative_implementations_json TEXT NOT NULL DEFAULT '[]',
    confidence REAL NOT NULL DEFAULT 0.7,
    unresolved_concerns_json TEXT NOT NULL DEFAULT '[]',
    visibility_state TEXT NOT NULL DEFAULT 'visible',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(review_request_id, reviewer)
);
CREATE INDEX IF NOT EXISTS idx_review_submissions_request ON review_submissions(review_request_id);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    parent_message_id TEXT REFERENCES messages(id) ON DELETE SET NULL,
    sender TEXT NOT NULL,
    sender_session_id TEXT,
    subject TEXT,
    body TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal',
    kind TEXT NOT NULL DEFAULT 'direct',
    correlation_id TEXT,
    idempotency_key TEXT,
    references_json TEXT NOT NULL DEFAULT '[]',
    visibility_state TEXT NOT NULL DEFAULT 'visible',
    review_request_id TEXT REFERENCES review_requests(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_idempotency
    ON messages(workspace_id, sender, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_messages_thread_created ON messages(thread_id, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_messages_workspace_created ON messages(workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_review_request ON messages(review_request_id);

CREATE TABLE IF NOT EXISTS message_recipients (
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    recipient TEXT NOT NULL,
    read_at TEXT,
    acknowledged_at TEXT,
    PRIMARY KEY (message_id, recipient)
);
CREATE INDEX IF NOT EXISTS idx_message_recipients_inbox
    ON message_recipients(recipient, acknowledged_at, read_at);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    priority TEXT NOT NULL DEFAULT 'normal',
    created_by TEXT NOT NULL,
    owner TEXT,
    dependencies_json TEXT NOT NULL DEFAULT '[]',
    acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
    blocked_reason TEXT,
    resolution_summary TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_workspace_status ON tasks(workspace_id, status, priority);

CREATE TABLE IF NOT EXISTS task_events (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    actor TEXT NOT NULL,
    event_type TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_events_task_created ON task_events(task_id, created_at ASC);

CREATE TABLE IF NOT EXISTS objections (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    raised_by TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'major',
    summary TEXT NOT NULL,
    rationale TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open',
    responses_json TEXT NOT NULL DEFAULT '[]',
    resolution TEXT,
    resolved_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_objections_workspace_status ON objections(workspace_id, status);

CREATE TABLE IF NOT EXISTS consensus_requests (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    created_by TEXT NOT NULL,
    topic TEXT NOT NULL,
    proposal TEXT NOT NULL,
    participants_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_consensus_workspace ON consensus_requests(workspace_id, status);

CREATE TABLE IF NOT EXISTS consensus_votes (
    id TEXT PRIMARY KEY,
    consensus_id TEXT NOT NULL REFERENCES consensus_requests(id) ON DELETE CASCADE,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    voter TEXT NOT NULL,
    vote TEXT NOT NULL,
    rationale TEXT NOT NULL,
    conditions_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(consensus_id, voter)
);

CREATE TABLE IF NOT EXISTS escalations (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    escalated_by TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    options_json TEXT NOT NULL DEFAULT '[]',
    positions_json TEXT NOT NULL DEFAULT '{}',
    priority TEXT NOT NULL DEFAULT 'high',
    status TEXT NOT NULL DEFAULT 'open',
    resolution TEXT,
    resolved_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_escalations_workspace_status ON escalations(workspace_id, status);

CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed',
    decision_type TEXT NOT NULL DEFAULT 'proposal',
    summary TEXT NOT NULL,
    rationale TEXT NOT NULL,
    alternatives_json TEXT NOT NULL DEFAULT '[]',
    tradeoffs_json TEXT NOT NULL DEFAULT '[]',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    participants_json TEXT NOT NULL DEFAULT '[]',
    dissenting_opinions_json TEXT NOT NULL DEFAULT '[]',
    proposed_by TEXT NOT NULL,
    approved_by TEXT,
    approved_at TEXT,
    supersedes_decision_id TEXT REFERENCES decisions(id) ON DELETE SET NULL,
    superseded_by_decision_id TEXT REFERENCES decisions(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_workspace_status ON decisions(workspace_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS findings (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    epistemic_type TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    file_refs_json TEXT NOT NULL DEFAULT '[]',
    tags_json TEXT NOT NULL DEFAULT '[]',
    confidence REAL NOT NULL DEFAULT 0.7,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_findings_workspace_type ON findings(workspace_id, epistemic_type, created_at DESC);

CREATE TABLE IF NOT EXISTS project_context (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    summary TEXT NOT NULL DEFAULT '',
    architecture_notes TEXT NOT NULL DEFAULT '',
    conventions_json TEXT NOT NULL DEFAULT '[]',
    active_priorities_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    updated_by TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_sessions (
    session_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    pid INTEGER,
    client_info_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active',
    started_at TEXT NOT NULL,
    last_heartbeat_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_sessions_workspace_heartbeat
    ON agent_sessions(workspace_id, last_heartbeat_at DESC);

CREATE TABLE IF NOT EXISTS file_leases (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    file_path TEXT NOT NULL,
    owner TEXT NOT NULL,
    session_id TEXT,
    purpose TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    released_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_file_leases_active_unique
    ON file_leases(workspace_id, file_path)
    WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_file_leases_workspace_expires
    ON file_leases(workspace_id, status, expires_at);
