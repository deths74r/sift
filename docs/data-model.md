# Sift Data Model & Migrations

Sift stores all state in a single local SQLite database (`sift.db`) managed by transactional, versioned migrations recorded in both `schema_migrations` and `PRAGMA user_version`.

## Migrations

1. **`001_initial.sql`** (v1): Core collaboration tables:
   - `workspaces`: Canonical workspace root paths and deterministic 16-hex SHA-256 `workspace_id`.
   - `threads`, `messages`, `message_recipients`: Direct/group/broadcast/reply messages with unique `(workspace_id, sender, idempotency_key)` deduplication and independent `read_at` vs. `acknowledged_at` timestamps per recipient.
   - `tasks`, `task_events`: Atomic task claiming (`owner`, `status`) and immutable chronological audit history.
   - `review_requests`, `review_submissions`: Peer reviews and blind independent reviews (`visibility_state = 'sealed' | 'visible'`, `reveal_deadline`, `revealed_at`).
   - `objections`, `consensus_requests`, `consensus_votes`, `escalations`: Structured disagreement, formal voting, and human escalation queue.
   - `decisions`: Append-only architectural decisions (`proposal` -> `human_approved_decision` -> `superseded`, preserving `dissenting_opinions_json` and `supersedes_decision_id` / `superseded_by_decision_id`).
   - `findings`: Epistemic project findings (`observation`, `verified_fact`, `assumption`, `hypothesis`).
   - `project_context`: Per-workspace summary, architecture notes, conventions, and active priorities.
   - `agent_sessions`, `file_leases`: Multi-session agent tracking and DB-enforced mutually exclusive advisory file leases via partial unique index `idx_file_leases_active_unique` (`WHERE status = 'active'`).
2. **`002_model_profiles.sql`** (v2): `model_profiles` table storing locally discovered models alongside persistent researched capability fields (`profile_summary`, `strengths_json`, `weaknesses_json`, `recommended_tasks_json`, `speed_tier`, `cost_tier`, `effort_by_task_json`, `source_urls_json`, `profiled_at`).
3. **`003_dispatch_worker.sql`** (v3): `dispatch_jobs` queue with `root_request_id`, `parent_job_id`, `delegation_depth`, `discussion_round`, `model`, `effort`, `selection_rationale`, `subprocess_started_at`, and `result_message_id` for crash-safe reconciliation.
4. **`004_worktree_edit_jobs.sql`** (v4): Extends `dispatch_jobs` with `base_ref`, `base_sha`, `target_files_json`, `acceptance_criteria_json`, `worktree_path`, `worktree_branch`, `worktree_commit_sha`, `worktree_status`, `changed_files_json`, `diff_summary`, and `diff_patch`.

## Concurrency Guarantees

- `PRAGMA journal_mode = WAL` allows concurrent readers across multiple `sift-mcp` processes and the CLI without blocking.
- `PRAGMA foreign_keys = ON` and `PRAGMA synchronous = FULL` preserve relational integrity and crash durability.
- All writes run in `BEGIN IMMEDIATE` transactions with exponential backoff + jitter on `SQLITE_BUSY`/`locked`.
- `claim_task` performs a single atomic conditional `UPDATE` checking `owner IS NULL` and `status IN ('open', 'reopened', 'assigned')`.
- `acquire_file_lease` expires stale leases inside the write transaction and enforces active exclusivity with a partial unique index.
