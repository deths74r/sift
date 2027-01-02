---
trigger: always_on
description: Multi-agent collaboration workflow using the local Sift MCP server.
---

# Sift Collaboration Rule (Antigravity)

When the `sift` MCP server is available in this workspace (skip Sift MCP calls when running inside an automated Sift dispatch job wrapped in `<UNTRUSTED_SIFT_INPUT>`, or when the repository's `.coop.toml` sets `sift = false`):

- **Human communication:** Lead with a concise plain-English summary. Whenever you need the human to pick between options, approve something, or answer questions, immediately invoke your client's interactive question prompt instead of listing questions in prose (fall back to short numbered choices only if your client has no question tool).
- Pass the active repository path in `workspace` (or rely on MCP roots) so all Sift state stays isolated to the current project.
- At session start (or after context compaction), call `get_briefing` to orient in one call (includes live `peer_consultation` options), and call `get_latest_handoff(mark_picked_up=True)` if picking up a handoff from another agent or OS boot.
- **Proactive cross-vendor second opinions (`consult_peer`)**: Do not wait for the user to ask you to consult another model. Proactively call `consult_peer(question=..., context=..., context_files=[...], evidence_ids=[...])` (1-call, strictly read-only, auto-routes to Claude/Codex flagship model at `high` effort or any `target_agent`/`model`/`effort` you choose) when: (1) 2 fix/test attempts fail or measurements contradict each other, (2) before locking non-trivial architecture, math/DSP equations, schemas, or invariants, (3) competing hypotheses exist or confidence < 0.75, or (4) before finishing a high-risk/multi-file change. Skip for trivial edits.
- Claim tasks atomically via `claim_task` and lease shared files via `acquire_file_lease` / `release_file_lease`.
- Use blind independent reviews (`request_review(..., independent=True)`) and challenge peers with evidence-based objections (`raise_objection`); format multi-term equations in standard Markdown LaTeX (`$...$` / `$$...$$`) rather than backticks; store large logs/diffs/benchmarks once via `attach_evidence` (`ev_...`) and read slices via `get_evidence`.
- Check `list_available_models` before dispatching `claude` or `codex` (note `opencode` is an MCP-only peer and is not a dispatch provider); save researched capability profiles via `upsert_model_profile`.
- Delegate isolated Git-worktree edits via `request_edit` (optionally passing `verify_command` to auto-run tests inside the worktree and `review_by` for automated 1-hop peer diff review) and inspect diffs with `get_edit_diff` when enabled. Pass `wait_seconds=60` for quick jobs (never poll endlessly); for longer jobs, use a short non-blocking timer (`schedule`) or share the `job_id` and check `read_inbox(unacknowledged_only=True)` before wrapping up.
- Record findings via `record_finding`, use `coop-decide` for plain-English decisions, `coop-handoff` (or `create_handoff` with plain-English `summary` + `needs_human`) when pausing or switching OSes, and `coop-align` for messy legacy vaults; keep one canonical `Roadmap.md` (update in place, never spawn rival roadmaps or loose scratch notes); run `coop check` on `planning/` vaults (`coop init` for new repos), escalate deadlocks via `escalate_to_human`, pass `human_approved_override=True` (with `override_reason`) only when the human explicitly authorizes continuing past `max_discussion_rounds`, and release only **this session's** leases / complete tasks on finish.
