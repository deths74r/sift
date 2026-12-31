-- 004_worktree_edit_jobs.sql: Isolated Git-worktree edit job metadata and diffs

ALTER TABLE dispatch_jobs ADD COLUMN base_ref TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN base_sha TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN target_files_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE dispatch_jobs ADD COLUMN acceptance_criteria_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE dispatch_jobs ADD COLUMN worktree_path TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN worktree_branch TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN worktree_commit_sha TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN worktree_status TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN changed_files_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE dispatch_jobs ADD COLUMN diff_summary TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN diff_patch TEXT;

CREATE INDEX IF NOT EXISTS idx_dispatch_jobs_worktree_status
    ON dispatch_jobs(workspace_id, worktree_status);
