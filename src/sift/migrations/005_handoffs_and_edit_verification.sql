-- 005_handoffs_and_edit_verification.sql: Structured handoffs + worktree verify_command & peer review links

CREATE TABLE IF NOT EXISTS handoffs (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    created_by TEXT NOT NULL,
    target_agent TEXT,
    source_os TEXT,
    machine_label TEXT,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    git_branch TEXT,
    git_commit_sha TEXT,
    files_touched_json TEXT NOT NULL DEFAULT '[]',
    tests_run_json TEXT NOT NULL DEFAULT '[]',
    blockers_json TEXT NOT NULL DEFAULT '[]',
    next_steps_json TEXT NOT NULL DEFAULT '[]',
    recommended_model TEXT,
    recommended_effort TEXT,
    task_ids_json TEXT NOT NULL DEFAULT '[]',
    thread_id TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    picked_up_by TEXT,
    picked_up_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_handoffs_workspace_created
    ON handoffs(workspace_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_handoffs_workspace_status
    ON handoffs(workspace_id, status, target_agent);

ALTER TABLE dispatch_jobs ADD COLUMN verify_command TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN verify_exit_code INTEGER;
ALTER TABLE dispatch_jobs ADD COLUMN verify_status TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN verify_output TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN review_by TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN review_model TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN review_effort TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN peer_review_job_id TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN reviewed_edit_job_id TEXT;
