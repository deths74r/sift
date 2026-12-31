# Sift Multi-Agent Collaboration Rules (`AGENTS.md`)

When working in this repository with the `sift` MCP server connected:

1. **Start of Session**
   - Call `read_inbox(unread_only=True)`, `get_project_context()`, and `list_decisions(status="approved")`.
   - Respect all `human_approved_decision` records unless explicitly asked by the human admin to propose a superseding decision via `supersede_decision`.
2. **Task & File Coordination**
   - Claim open tasks atomically with `claim_task` before starting implementation.
   - Acquire advisory file leases with `acquire_file_lease` before editing shared files, renew long leases, and release them with `release_file_lease` when done.
   - Communicate blockers immediately via `block_task` and `send_message` / `broadcast_message`.
3. **Independent Peer Review & Evidence**
   - Prefer blind independent reviews (`request_review(..., independent=True)`) so reviewers evaluate without anchoring bias.
   - Never optimize for agreement. Challenge flawed designs or patches with concrete evidence (file/line references, reproduction steps, test outputs) via `submit_review` or `raise_objection`.
   - Preserve dissenting opinions in `record_decision` and escalate deadlocks to the human admin via `escalate_to_human`.
4. **Model-Aware Dispatch & Isolated Worktree Edits**
   - Call `list_available_models` to inspect locally installed models and capability profiles before dispatching peers. If main models lack capability profiles, research them and save profiles via `upsert_model_profile`.
   - When automated dispatch is enabled, pass explicit `model`, `effort`, and `selection_rationale` to `request_review(..., auto_dispatch=True)`, `dispatch_agent`, or `request_edit`.
   - Use `request_edit` + `get_edit_diff` for isolated Git-worktree edits when enabled; never expect automatic merges into the live checkout.
   - **Never hang waiting for background jobs:** Pass `wait_seconds=60` for quick jobs and re-check via `get_dispatch_job(job_id, wait_seconds=60)` at most 2–3 times. For longer jobs, continue parallel work or share the `job_id` with the user (desktop notifications will alert when done) and check `read_inbox(unacknowledged_only=True)` + `list_dispatch_jobs` on your next turn.
5. **Institutional Memory & Cleanup**
   - Record durable findings with `record_finding` using accurate epistemic types (`observation`, `verified_fact`, `assumption`, `hypothesis`).
   - Acknowledge processed messages (`acknowledge_message`), complete tasks (`complete_task`), and release all file leases before finishing.
