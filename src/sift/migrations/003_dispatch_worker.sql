-- 003_dispatch_worker.sql: Background dispatch job queue and crash recovery tracking

CREATE TABLE IF NOT EXISTS dispatch_jobs (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    workspace_path TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    target_agent TEXT NOT NULL,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    thread_id TEXT REFERENCES threads(id) ON DELETE SET NULL,
    review_request_id TEXT REFERENCES review_requests(id) ON DELETE SET NULL,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    root_request_id TEXT NOT NULL,
    parent_job_id TEXT,
    delegation_depth INTEGER NOT NULL DEFAULT 0,
    discussion_round INTEGER NOT NULL DEFAULT 1,
    model TEXT,
    effort TEXT,
    selection_rationale TEXT,
    prompt TEXT NOT NULL,
    prompt_path TEXT,
    result_message_id TEXT REFERENCES messages(id) ON DELETE SET NULL,
    result_summary TEXT,
    error_code TEXT,
    error_message TEXT,
    subprocess_started_at TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dispatch_jobs_status_created
    ON dispatch_jobs(status, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_dispatch_jobs_workspace_created
    ON dispatch_jobs(workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_dispatch_jobs_root_request
    ON dispatch_jobs(root_request_id, target_agent);
