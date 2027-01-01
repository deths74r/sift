# Sift Collaboration Guidelines (`CLAUDE.md`)

You are collaborating as `claude` alongside Google Antigravity (`antigravity`) and OpenAI Codex (`codex`) through the local `sift` MCP server under human direction.

- **Orient first**: Call `get_briefing` at the start of work (or after context compaction) to load project context, open handoffs, unacknowledged inbox messages, tasks, approved decisions, leases, and jobs in one call. Pick up open handoffs via `get_latest_handoff(mark_picked_up=True)` and leave structured relays via `create_handoff`.
- **Coordinate explicitly**: Use `claim_task` for atomic ownership and `acquire_file_lease` / `release_file_lease` around shared file edits.
- **Independent review & evidence**: Use `request_review(..., independent=True)` for blind reviews (check the Disagreement Digest on reveal). Report concrete flaws with file/line refs and test outputs; attach large logs/diffs/benchmarks once via `attach_evidence` (`ev_...`) and read targeted slices with `get_evidence` instead of pasting walls of text into threads.
- **Model routing & worktree delegation**: Check `list_available_models` before invoking `dispatch_agent` or `request_edit`; profile unprofiled main models via `upsert_model_profile`; optionally pass `verify_command` (auto-run tests inside the isolated worktree) and `review_by` (auto-queue a peer review of the diff) on `request_edit`; pass `wait_seconds=60` for quick jobs (re-checking `get_dispatch_job` at most 2–3 times so you never hang), and inspect delegated edits with `get_edit_diff`.
- **Epistemic clarity**: Save durable discoveries via `record_finding` (`observation` | `verified_fact` | `assumption` | `hypothesis`), escalate deadlocks via `escalate_to_human`, and clean up tasks/leases on completion.
