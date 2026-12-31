# Sift MCP Tool Reference (52 Tools)

Every `sift-mcp` tool accepts an optional `workspace: str | None = None` parameter and returns a uniform JSON envelope:

- Success: `{"ok": true, "data": ...}`
- Error: `{"ok": false, "error": {"code": "...", "message": "...", "details": {...}}}`

## 1. Messaging (8)
- `send_message`: Send direct or group message with priority, thread, correlation ID, idempotency key, and references.
- `read_inbox`: Read messages for this agent (reading sets `read_at` only; never acknowledges or deletes).
- `read_thread`: Read visible messages in a thread (sealed blind-review messages remain hidden until reveal).
- `reply_to_message`: Reply to an existing message within its thread.
- `acknowledge_message`: Explicitly acknowledge receipt/processing of a message.
- `broadcast_message`: Send a message to all other participants in the workspace.
- `search_messages`: Full-text search across visible messages filtered by sender, thread, or priority.
- `wait_for_message`: Block up to 120s waiting for new unacknowledged messages.

## 2. Task Management (9)
- `create_task`, `assign_task`, `claim_task` (atomic), `update_task`, `list_tasks`, `complete_task`, `block_task`, `reopen_task`, `get_task_history`.

## 3. Engineering Review, Objections, Consensus & Escalation (12)
- `request_review` (supports `independent=True` blind sealing, `reveal_deadline`, `auto_dispatch=True`, and per-agent `model_selections`), `submit_review`, `get_review`, `list_reviews`.
- `raise_objection`, `respond_to_objection`, `resolve_objection`, `list_objections`.
- `request_consensus`, `submit_vote`, `get_consensus_status`.
- `escalate_to_human`.

## 4. Persistent Knowledge (8)
- `record_decision`, `get_decision`, `list_decisions`, `supersede_decision` (append-only).
- `record_finding` (`observation` | `verified_fact` | `assumption` | `hypothesis`), `search_knowledge`.
- `get_project_context`, `update_project_context`.

## 5. Coordination (8)
- `register_session`, `heartbeat`, `list_active_agents`.
- `acquire_file_lease`, `renew_file_lease`, `release_file_lease`, `list_file_leases` (advisory locks for cooperating agents).
- `get_project_status`.

## 6. Model Discovery, Capability Profiling & Automated Dispatch (7)
- `list_available_models`: Local catalogs across Antigravity/Claude/Codex, stored profiles, `unprofiled_main_models`, provider probe status, and live worker status/allowlists.
- `upsert_model_profile`: Save researched capability metadata into SQLite (preserved across re-syncs).
- `dispatch_agent`: Enqueue `read_only_review`, `independent_review`, or `workspace_edit` job with explicit model/effort validation and optional `wait_seconds` (<= 120s).
- `request_edit`: Create/link task, validate git `base_ref` and `target_files`, and enqueue an isolated Git-worktree `workspace_edit` job.
- `get_edit_diff`: Retrieve `worktree_branch`, `worktree_commit_sha`, `worktree_status`, `changed_files`, `diff_summary`, and `diff_patch`.
- `get_dispatch_job`: Fetch job status/result with optional `wait_seconds` (<= 120s).
- `list_dispatch_jobs`: List dispatch jobs for the workspace.
