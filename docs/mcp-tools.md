# Sift MCP Tool Reference (60 Tools)

Every `sift-mcp` tool accepts an optional `workspace: str | None = None` parameter and returns a uniform JSON envelope:

- Success: `{"ok": true, "data": ...}` (with optional contextual `peer_consultation_hint` on blockers, objections, or uncertain findings when cross-vendor dispatch is enabled)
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
- `request_review` (supports `independent=True` blind sealing, `reveal_deadline`, `auto_dispatch=True`, and per-agent `model_selections`), `submit_review`, `get_review` (includes deterministic **Disagreement Digest** once revealed: agreement vs. split verdict, reviewer matrix, convergent file hotspots, confidence spread, unresolved concerns, and alternative implementations), `list_reviews`.
- `raise_objection`, `respond_to_objection`, `resolve_objection`, `list_objections`.
- `request_consensus`, `submit_vote`, `get_consensus_status`.
- `escalate_to_human`.

## 4. Persistent Knowledge & Reusable Evidence (11)
- `record_decision`, `get_decision`, `list_decisions`, `supersede_decision` (append-only).
- `record_finding` (`observation` | `verified_fact` | `assumption` | `hypothesis`), `search_knowledge`.
- `get_project_context`, `update_project_context`.
- `attach_evidence`: Store reusable text evidence (`log`, `stack_trace`, `diff`, `benchmark`, `test_output`, `command_output`, `code_excerpt`, `note`; up to 128 KiB, cross-OS CRLF/LF normalized SHA-256 deduplication, auto-tagged with `source_os` and `machine_label`) and cite by `ev_...` ID.
- `get_evidence`: Read an evidence snippet with line windowing (`start_line`, `max_lines`) and optional substring `query` filter.
- `list_evidence`: List evidence snippet metadata filtered by `kind`, `author`, `tag`, `thread_id`, `review_request_id`, `task_id`, or `query`.

## 5. Coordination, Briefings & Structured Handoffs (12)
- `register_session`, `heartbeat`, `list_active_agents`.
- `acquire_file_lease`, `renew_file_lease`, `release_file_lease`, `list_file_leases` (advisory locks for cooperating agents).
- `get_project_status`.
- `get_briefing`: One-call orientation briefing returning project context, latest open handoff, unacknowledged messages, assigned/open tasks, approved decisions, pending reviews, active leases, notable dispatch jobs, and live `peer_consultation` options.
- `create_handoff`: Create a structured handoff packet (auto-detecting Git branch/commit, OS/machine label, files touched, tests run, blockers, next steps, recommended model/effort) and optionally notify the target agent.
- `get_latest_handoff`: Fetch the latest open handoff addressed to this agent (or broadcast), optionally marking it `picked_up`.
- `list_handoffs`: List handoff history for the workspace.

## 6. Model Discovery, Capability Profiling, Second Opinions & Automated Dispatch (8)
- `consult_peer`: 1-call, strictly read-only cross-vendor second opinion (`question`, optional `context`, `target_agent`, `model`, `effort`, `context_files`, `evidence_ids`, `thread_id`, `task_id`, `wait_seconds=90`, `human_approved_override`, `override_reason`). Auto-selects a different vendor's flagship model at `high` effort (or infers `target_agent` from `model`), creates a `Second Opinion: ...` thread, includes compact excerpts of `evidence_ids`, and returns the peer's full `response` inline when completed within `wait_seconds`.
- `list_available_models`: Local catalogs across Antigravity/Claude/Codex, stored profiles, `unprofiled_main_models`, provider probe status, and live worker status/allowlists.
- `upsert_model_profile`: Save researched capability metadata into SQLite (preserved across re-syncs).
- `dispatch_agent`: Enqueue `read_only_review`, `independent_review`, or `workspace_edit` job with explicit model/effort validation, optional `verify_command` / `review_by` (for `workspace_edit`), and optional `wait_seconds` (<= 120s).
- `request_edit`: Create/link task, validate git `base_ref` and `target_files`, and enqueue an isolated Git-worktree `workspace_edit` job with optional post-edit `verify_command` (runs inside the worktree with `shell=False`) and automated 1-hop read-only peer review (`review_by`, `review_model`, `review_effort`).
- `get_edit_diff`: Retrieve `worktree_branch`, `worktree_commit_sha`, `worktree_status`, `changed_files`, `diff_summary`, `diff_patch`, `verify_status`/`verify_output`, and `peer_review_job_id`.
- `get_dispatch_job`: Fetch job status/result with optional `wait_seconds` (<= 120s).
- `list_dispatch_jobs`: List dispatch jobs for the workspace.
