---
trigger: always_on
description: Multi-agent collaboration workflow using the local Sift MCP server.
---

# Sift Collaboration Rule (Antigravity)

When the `sift` MCP server is available in this workspace:

- Pass the active repository path in `workspace` (or rely on MCP roots) so all Sift state stays isolated to the current project.
- At session start (or after context compaction), call `get_briefing` to orient in one call, and call `get_latest_handoff(mark_picked_up=True)` if picking up a handoff from another agent or OS boot.
- Claim tasks atomically via `claim_task` and lease shared files via `acquire_file_lease` / `release_file_lease`.
- Use blind independent reviews (`request_review(..., independent=True)`) and challenge peers with evidence-based objections (`raise_objection`); store large logs/diffs/benchmarks once via `attach_evidence` (`ev_...`) and read slices via `get_evidence`.
- Check `list_available_models` before dispatching `claude` or `codex`; save researched capability profiles via `upsert_model_profile`.
- Delegate isolated Git-worktree edits via `request_edit` (optionally passing `verify_command` to auto-run tests inside the worktree and `review_by` for automated 1-hop peer diff review) and inspect diffs with `get_edit_diff` when enabled. Pass `wait_seconds=60` for quick jobs (never poll endlessly); for longer jobs, use a short non-blocking timer (`schedule`) or share the `job_id` and check `read_inbox(unacknowledged_only=True)` before wrapping up.
- Record findings via `record_finding`, leave structured relays via `create_handoff` when pausing or switching OSes, escalate deadlocks via `escalate_to_human`, and release leases / complete tasks on finish.
