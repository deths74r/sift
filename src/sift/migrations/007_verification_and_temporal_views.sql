-- 007_verification_and_temporal_views.sql: Truthful completion proofs, workspace verify settings, and shared read-time temporal views

ALTER TABLE tasks ADD COLUMN proof_epoch INTEGER NOT NULL DEFAULT 1;
ALTER TABLE tasks ADD COLUMN assurance_level TEXT NOT NULL DEFAULT 'none';
ALTER TABLE tasks ADD COLUMN verified_sha TEXT;
ALTER TABLE tasks ADD COLUMN check_status TEXT;
ALTER TABLE tasks ADD COLUMN check_command TEXT;
ALTER TABLE tasks ADD COLUMN check_exit_code INTEGER;
ALTER TABLE tasks ADD COLUMN check_evidence_id TEXT;
ALTER TABLE tasks ADD COLUMN check_tests_touched INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN peer_verdict TEXT;
ALTER TABLE tasks ADD COLUMN peer_reviewer TEXT;
ALTER TABLE tasks ADD COLUMN peer_review_id TEXT;
ALTER TABLE tasks ADD COLUMN completed_at TEXT;
ALTER TABLE tasks ADD COLUMN completed_by TEXT;

UPDATE tasks
SET assurance_level = 'claimed',
    completed_at = COALESCE(completed_at, updated_at)
WHERE status = 'completed' AND assurance_level = 'none';

ALTER TABLE dispatch_jobs ADD COLUMN tests_touched INTEGER NOT NULL DEFAULT 0;
ALTER TABLE dispatch_jobs ADD COLUMN verify_sha TEXT;
ALTER TABLE dispatch_jobs ADD COLUMN verify_command_trusted INTEGER NOT NULL DEFAULT 0;
ALTER TABLE dispatch_jobs ADD COLUMN task_proof_epoch INTEGER;
ALTER TABLE dispatch_jobs ADD COLUMN machine_label TEXT;

ALTER TABLE review_requests ADD COLUMN task_id TEXT;
ALTER TABLE review_requests ADD COLUMN task_proof_epoch INTEGER;

ALTER TABLE evidence_snippets ADD COLUMN verified_by_worker INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS workspace_settings (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    verify_command TEXT,
    stale_after_hours INTEGER NOT NULL DEFAULT 72,
    updated_by TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_workspace_completed
    ON tasks(workspace_id, status, completed_at DESC);

CREATE INDEX IF NOT EXISTS idx_objections_target_status
    ON objections(workspace_id, target_type, target_id, status);

CREATE INDEX IF NOT EXISTS idx_objections_thread
    ON objections(workspace_id, thread_id, status);

CREATE INDEX IF NOT EXISTS idx_escalations_thread
    ON escalations(workspace_id, thread_id, status);

CREATE INDEX IF NOT EXISTS idx_evidence_thread
    ON evidence_snippets(workspace_id, thread_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_handoffs_thread
    ON handoffs(workspace_id, thread_id, status);

CREATE INDEX IF NOT EXISTS idx_review_requests_task
    ON review_requests(workspace_id, task_id, status);

CREATE INDEX IF NOT EXISTS idx_dispatch_jobs_task_status
    ON dispatch_jobs(workspace_id, task_id, status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_dispatch_jobs_thread_status
    ON dispatch_jobs(workspace_id, thread_id, status, updated_at DESC);

-- Shared workspace-relative substantive activity clock (uses w.created_at floor so briefing/heartbeats never advance it)
DROP VIEW IF EXISTS v_workspace_activity;
CREATE VIEW v_workspace_activity AS
SELECT
    w.workspace_id,
    w.project_name,
    w.workspace_path,
    COALESCE(ws.stale_after_hours, 72) AS stale_after_hours,
    ws.verify_command,
    MAX(
        w.created_at,
        COALESCE((SELECT MAX(created_at) FROM messages WHERE workspace_id = w.workspace_id), ''),
        COALESCE((SELECT MAX(updated_at) FROM tasks WHERE workspace_id = w.workspace_id), ''),
        COALESCE((SELECT MAX(updated_at) FROM dispatch_jobs WHERE workspace_id = w.workspace_id), ''),
        COALESCE((SELECT MAX(created_at) FROM evidence_snippets WHERE workspace_id = w.workspace_id), ''),
        COALESCE((SELECT MAX(updated_at) FROM objections WHERE workspace_id = w.workspace_id), ''),
        COALESCE((SELECT MAX(updated_at) FROM review_requests WHERE workspace_id = w.workspace_id), ''),
        COALESCE((SELECT MAX(created_at) FROM handoffs WHERE workspace_id = w.workspace_id), ''),
        COALESCE((SELECT MAX(created_at) FROM decisions WHERE workspace_id = w.workspace_id), ''),
        COALESCE((SELECT MAX(updated_at) FROM escalations WHERE workspace_id = w.workspace_id), '')
    ) AS last_substantive_at
FROM workspaces w
LEFT JOIN workspace_settings ws ON ws.workspace_id = w.workspace_id;

-- Shared read-time temporal & contradiction view for tasks (consumed by both Python get_briefing and Rust sift-watch)
DROP VIEW IF EXISTS v_task_temporal;
CREATE VIEW v_task_temporal AS
WITH task_stats AS (
    SELECT
        t.id,
        t.workspace_id,
        t.title,
        t.description,
        t.status,
        t.priority,
        t.created_by,
        t.owner,
        t.blocked_reason,
        t.resolution_summary,
        t.created_at,
        t.updated_at,
        t.proof_epoch,
        t.assurance_level,
        t.verified_sha,
        t.check_status,
        t.check_command,
        t.check_exit_code,
        t.check_evidence_id,
        t.check_tests_touched,
        t.peer_verdict,
        t.peer_reviewer,
        t.peer_review_id,
        t.completed_at,
        t.completed_by,
        wa.last_substantive_at AS workspace_last_substantive_at,
        wa.stale_after_hours,
        (
            SELECT COUNT(*)
            FROM objections o
            WHERE o.workspace_id = t.workspace_id
              AND o.status = 'open'
              AND LOWER(o.target_type) = 'task'
              AND o.target_id = t.id
              AND o.severity IN ('major', 'critical', 'blocker')
        ) AS open_major_objections,
        (
            SELECT COUNT(*)
            FROM dispatch_jobs j
            WHERE j.workspace_id = t.workspace_id
              AND j.task_id = t.id
              AND j.job_type = 'workspace_edit'
              AND (
                  (
                      COALESCE(j.task_proof_epoch, t.proof_epoch) = t.proof_epoch
                      AND j.status IN ('queued', 'running', 'ambiguous_review_required')
                  )
                  OR j.worktree_status = 'ready_for_review'
              )
        ) AS active_edit_jobs,
        (
            SELECT COUNT(*)
            FROM dispatch_jobs j
            WHERE j.workspace_id = t.workspace_id
              AND j.task_id = t.id
              AND COALESCE(j.task_proof_epoch, t.proof_epoch) = t.proof_epoch
              AND j.job_type = 'workspace_verify'
              AND j.status IN ('queued', 'running', 'ambiguous_review_required')
        ) AS active_verify_jobs,
        (
            SELECT COUNT(*)
            FROM dispatch_jobs j
            WHERE j.workspace_id = t.workspace_id
              AND j.task_id = t.id
              AND COALESCE(j.task_proof_epoch, t.proof_epoch) = t.proof_epoch
              AND j.reviewed_edit_job_id IS NOT NULL
              AND j.status IN ('queued', 'running')
        ) AS active_peer_review_jobs,
        (
            SELECT COUNT(*)
            FROM dispatch_jobs j
            WHERE j.workspace_id = t.workspace_id
              AND j.task_id = t.id
              AND COALESCE(j.task_proof_epoch, t.proof_epoch) = t.proof_epoch
              AND j.status = 'completed'
              AND j.verify_status IN ('failed', 'timeout', 'error')
              AND COALESCE(j.worktree_status, '') NOT IN ('discarded', 'cleaned')
              AND NOT EXISTS (
                  SELECT 1
                  FROM dispatch_jobs j2
                  WHERE j2.workspace_id = t.workspace_id
                    AND j2.task_id = t.id
                    AND COALESCE(j2.task_proof_epoch, t.proof_epoch) = t.proof_epoch
                    AND j2.status = 'completed'
                    AND j2.verify_status = 'passed'
                    AND COALESCE(j2.worktree_status, '') NOT IN ('discarded', 'cleaned')
                    AND (j.verify_command_trusted = 0 OR j2.verify_command_trusted = 1)
                    AND COALESCE(j2.finished_at, j2.updated_at) > COALESCE(j.finished_at, j.updated_at)
              )
        ) AS failed_verify_jobs,
        (
            SELECT COUNT(*)
            FROM review_requests r
            WHERE r.workspace_id = t.workspace_id
              AND r.task_id = t.id
              AND COALESCE(r.task_proof_epoch, t.proof_epoch) = t.proof_epoch
              AND (
                  r.visibility_state = 'sealed'
                  OR EXISTS (
                      SELECT 1
                      FROM review_submissions rs
                      WHERE rs.review_request_id = r.id
                        AND rs.visibility_state = 'visible'
                        AND rs.verdict IN ('request_changes', 'reject')
                  )
              )
        ) AS blocking_reviews,
        COALESCE(MAX(0.0, (julianday(wa.last_substantive_at) - julianday(t.updated_at)) * 24.0), 0.0) AS hours_behind_workspace,
        CAST(ROUND(COALESCE(MAX(0.0, (julianday(wa.last_substantive_at) - julianday(t.updated_at)) * 86400.0), 0.0)) AS INTEGER) AS seconds_behind_workspace
    FROM tasks t
    JOIN v_workspace_activity wa ON wa.workspace_id = t.workspace_id
)
SELECT
    ts.*,
    CASE
        WHEN ts.open_major_objections > 0
          OR ts.active_edit_jobs > 0
          OR ts.active_peer_review_jobs > 0
          OR ts.failed_verify_jobs > 0
          OR ts.blocking_reviews > 0
          OR COALESCE(ts.check_status, '') IN ('failed', 'timeout', 'error')
          OR COALESCE(ts.peer_verdict, '') IN ('request_changes', 'reject')
        THEN 1
        ELSE 0
    END AS has_contradiction,
    CASE
        WHEN ts.status = 'cancelled' THEN 'done'
        WHEN ts.open_major_objections > 0
          OR ts.active_edit_jobs > 0
          OR ts.active_peer_review_jobs > 0
          OR ts.failed_verify_jobs > 0
          OR ts.blocking_reviews > 0
          OR COALESCE(ts.check_status, '') IN ('failed', 'timeout', 'error')
          OR COALESCE(ts.peer_verdict, '') IN ('request_changes', 'reject')
          OR ts.status = 'blocked'
        THEN 'needs'
        WHEN ts.status = 'completed' THEN 'done'
        WHEN ts.active_verify_jobs > 0 THEN 'live'
        WHEN ts.seconds_behind_workspace >= ts.stale_after_hours * 3600 THEN 'stale'
        ELSE 'live'
    END AS temporal_bucket
FROM task_stats ts;

-- Shared read-time temporal view for discussion threads
DROP VIEW IF EXISTS v_thread_temporal;
CREATE VIEW v_thread_temporal AS
WITH thread_base AS (
    SELECT
        th.id,
        th.workspace_id,
        th.title,
        th.created_by,
        th.created_at,
        th.updated_at,
        wa.last_substantive_at AS workspace_last_substantive_at,
        wa.stale_after_hours,
        MAX(
            th.updated_at,
            COALESCE((SELECT MAX(m.created_at) FROM messages m WHERE m.workspace_id = th.workspace_id AND m.thread_id = th.id AND m.visibility_state = 'visible'), ''),
            COALESCE((SELECT MAX(j.updated_at) FROM dispatch_jobs j WHERE j.workspace_id = th.workspace_id AND j.thread_id = th.id), ''),
            COALESCE((SELECT MAX(o.updated_at) FROM objections o WHERE o.workspace_id = th.workspace_id AND o.thread_id = th.id), ''),
            COALESCE((SELECT MAX(e.updated_at) FROM escalations e WHERE e.workspace_id = th.workspace_id AND e.thread_id = th.id), ''),
            COALESCE((SELECT MAX(r.updated_at) FROM review_requests r WHERE r.workspace_id = th.workspace_id AND r.thread_id = th.id), ''),
            COALESCE((SELECT MAX(ev.created_at) FROM evidence_snippets ev WHERE ev.workspace_id = th.workspace_id AND ev.thread_id = th.id), ''),
            COALESCE((SELECT MAX(h.created_at) FROM handoffs h WHERE h.workspace_id = th.workspace_id AND h.thread_id = th.id), '')
        ) AS last_substantive_at,
        (
            SELECT COUNT(*)
            FROM escalations e
            WHERE e.workspace_id = th.workspace_id AND e.thread_id = th.id AND e.status = 'open'
        ) AS open_escalations,
        (
            SELECT COUNT(*)
            FROM objections o
            WHERE o.workspace_id = th.workspace_id AND o.thread_id = th.id AND o.status = 'open'
        ) AS open_objections,
        (
            SELECT COUNT(*)
            FROM objections o
            WHERE o.workspace_id = th.workspace_id AND o.thread_id = th.id AND o.status = 'open'
              AND o.severity IN ('major', 'critical', 'blocker')
        ) AS open_major_objections,
        (
            SELECT COUNT(*)
            FROM review_requests r
            WHERE r.workspace_id = th.workspace_id AND r.thread_id = th.id AND r.status = 'open'
              AND (
                  r.visibility_state = 'sealed'
                  OR (
                      SELECT COUNT(*)
                      FROM review_submissions rs
                      WHERE rs.review_request_id = r.id
                  ) < COALESCE(json_array_length(r.reviewers_json), 1)
              )
        ) AS open_reviews,
        (
            SELECT COUNT(*)
            FROM dispatch_jobs j
            WHERE j.workspace_id = th.workspace_id AND j.thread_id = th.id
              AND j.status IN ('queued', 'running')
        ) AS running_jobs,
        (
            SELECT COUNT(*)
            FROM dispatch_jobs j
            WHERE j.workspace_id = th.workspace_id AND j.thread_id = th.id
              AND (j.status = 'ambiguous_review_required' OR j.worktree_status = 'ready_for_review')
        ) AS needs_jobs,
        (
            SELECT COUNT(*)
            FROM handoffs h
            WHERE h.workspace_id = th.workspace_id AND h.thread_id = th.id AND h.status = 'open'
        ) AS open_handoffs,
        (
            SELECT m.kind
            FROM messages m
            WHERE m.workspace_id = th.workspace_id AND m.thread_id = th.id AND m.visibility_state = 'visible'
            ORDER BY m.created_at DESC, m.rowid DESC
            LIMIT 1
        ) AS latest_msg_kind,
        (
            SELECT COUNT(*)
            FROM dispatch_jobs j
            WHERE j.workspace_id = th.workspace_id AND j.thread_id = th.id
              AND j.job_type IN ('read_only_review', 'independent_review')
              AND j.status = 'completed'
        ) AS completed_consult_jobs,
        (
            SELECT COUNT(*)
            FROM dispatch_jobs j
            WHERE j.workspace_id = th.workspace_id AND j.thread_id = th.id
              AND j.job_type = 'workspace_edit'
        ) AS edit_jobs_total
    FROM threads th
    JOIN v_workspace_activity wa ON wa.workspace_id = th.workspace_id
),
thread_flags AS (
    SELECT
        tb.*,
        COALESCE(MAX(0.0, (julianday(tb.workspace_last_substantive_at) - julianday(tb.last_substantive_at)) * 24.0), 0.0) AS hours_behind_workspace,
        CAST(ROUND(COALESCE(MAX(0.0, (julianday(tb.workspace_last_substantive_at) - julianday(tb.last_substantive_at)) * 86400.0), 0.0)) AS INTEGER) AS seconds_behind_workspace,
        CASE
            WHEN tb.latest_msg_kind = 'conclusion'
              AND tb.running_jobs = 0
              AND tb.needs_jobs = 0
              AND tb.open_escalations = 0
              AND tb.open_objections = 0
              AND tb.open_reviews = 0
              AND tb.open_handoffs = 0
            THEN 1
            ELSE 0
        END AS has_conclusion,
        CASE
            WHEN tb.latest_msg_kind = 'dispatch_result'
              AND tb.completed_consult_jobs > 0
              AND tb.edit_jobs_total = 0
              AND tb.running_jobs = 0
              AND tb.needs_jobs = 0
              AND tb.open_escalations = 0
              AND tb.open_objections = 0
              AND tb.open_reviews = 0
              AND tb.open_handoffs = 0
            THEN 1
            ELSE 0
        END AS is_settled_consult
    FROM thread_base tb
)
SELECT
    tf.*,
    CASE
        WHEN tf.open_escalations > 0 OR tf.open_major_objections > 0 OR tf.needs_jobs > 0 THEN 'needs'
        WHEN tf.running_jobs > 0 OR tf.open_reviews > 0 OR tf.open_objections > 0 OR tf.open_handoffs > 0 THEN 'live'
        WHEN tf.has_conclusion = 1 OR tf.is_settled_consult = 1 THEN 'done'
        WHEN tf.seconds_behind_workspace >= tf.stale_after_hours * 3600 THEN 'stale'
        ELSE 'live'
    END AS temporal_bucket
FROM thread_flags tf;
