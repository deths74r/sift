-- 008_session_worktree_leases_and_handoff_human.sql: Per-worktree/session file leases + plain-English needs_human on handoffs

ALTER TABLE file_leases ADD COLUMN worktree_key TEXT NOT NULL DEFAULT '';

DROP INDEX IF EXISTS idx_file_leases_active_unique;
CREATE UNIQUE INDEX idx_file_leases_active_unique
    ON file_leases(workspace_id, worktree_key, file_path)
    WHERE status = 'active';

ALTER TABLE handoffs ADD COLUMN needs_human TEXT;
