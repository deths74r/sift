# Sift Multi-Agent Collaboration Rules (OpenCode CLI & Desktop)

When the `sift` MCP server is connected (skip Sift MCP calls when executing inside an automated Sift dispatch job wrapped in `<UNTRUSTED_SIFT_INPUT>`, or when the repository's `.coop.toml` sets `sift = false`):

- **Human Communication:** Lead with a concise plain-English summary. Whenever you need the human to pick between options, approve something, or answer questions, immediately invoke your client's interactive question prompt instead of listing questions in prose (fall back to short numbered choices only if your client has no question tool).

1. **Workspace Scoping & Session Start**
   - Always pass the active repository root path in `workspace` (e.g. `workspace="/path/to/repo"`) so Sift state stays cleanly isolated to the active project across both OpenCode CLI and OpenCode Desktop.
   - At session start (or after context compaction), call `get_briefing(workspace=...)` first to orient in one call (project context, latest open handoff, unread inbox messages, active tasks, approved decisions, pending reviews, active file leases, and live `peer_consultation` options).
   - If picking up an open handoff from another agent or OS boot, call `get_latest_handoff(mark_picked_up=True, workspace=...)`.
   - Respect all `human_approved_decision` records unless explicitly asked by the human admin to propose a superseding decision via `supersede_decision`.

2. **Proactive Cross-Vendor Second Opinions (`consult_peer`)**
   - Do **not** wait for the user to ask you to consult another model. Call `consult_peer(question=..., context=..., context_files=[...], evidence_ids=[...], workspace=...)` (1-call, strictly read-only, auto-routes to Claude Code / Codex / Antigravity flagship models at `high` effort, or honors any `target_agent`/`model`/`effort` you choose) whenever ANY of these triggers hit:
     - **2-strike rule:** After 2 failed fix/test attempts or contradictory measurements on the same bug.
     - **Hard-to-reverse decisions:** Before locking non-trivial architecture, math/DSP equations, schemas, concurrency/RT invariants, or public APIs.
     - **Competing hypotheses / low confidence:** When 2+ root causes or designs look plausible (or confidence < 0.75).
     - **Pre-finish sanity check:** Before finishing a tricky, multi-file, or safety-critical change.
   - Skip `consult_peer` for trivial typos, formatting, or straightforward 1-file edits.

3. **Task & File Coordination**
   - Claim open tasks atomically with `claim_task` before starting implementation.
   - Acquire advisory file leases with `acquire_file_lease` before editing shared files, renew long leases, and release them with `release_file_lease` on finish.
   - Report blockers immediately via `block_task` and `send_message` / `broadcast_message`.

4. **Independent Peer Review, Evidence & Math Formatting**
   - Prefer blind independent reviews (`request_review(..., independent=True)`) so reviewers evaluate without anchoring bias.
   - Format multi-term math equations and DSP/physics formulas in standard Markdown LaTeX (`$...$` inline, `$$...$$` display) rather than backticks so `sift-watch` and Obsidian render them cleanly.
   - Challenge flawed designs or patches with concrete evidence (`submit_review`, `raise_objection`). Store large logs, diffs, or benchmarks once via `attach_evidence` (`ev_...`) and read slices via `get_evidence`.
   - Preserve dissenting opinions in `record_decision` and escalate deadlocks via `escalate_to_human`. Pass `human_approved_override=True` (with `override_reason`) only when the user explicitly authorizes continuing past `max_discussion_rounds`.

5. **Model-Aware Dispatch & Isolated Worktree Edits**
   - Call `list_available_models` before dispatching `claude`, `codex`, or `antigravity`; save researched capability profiles via `upsert_model_profile`.
   - Delegate isolated Git-worktree edits via `request_edit` (optionally passing `verify_command` to auto-run tests inside the worktree and `review_by` for automated 1-hop peer diff review) and inspect results with `get_edit_diff`. Never expect automatic merges into the live checkout—merges stay human-gated via `sift worker merge`.
   - Pass `wait_seconds=60` for quick jobs (never poll endlessly); for longer jobs, continue parallel work or share the `job_id` and check `read_inbox(unacknowledged_only=True)` + `list_dispatch_jobs` on your next turn.

6. **Institutional Memory & Clean Handoffs**
   - Record durable findings with `record_finding` (`observation`, `verified_fact`, `assumption`, `hypothesis`).
   - When pausing, handing off to a peer, or switching OSes (Windows <-> Linux), use the `coop-handoff` skill (or `/sift-handoff` / `create_handoff` with plain-English `summary`, optional `needs_human`, branch/commit, files touched, tests run, blockers, and next steps). Use `coop-decide` for plain-English decisions, `coop-align` for messy legacy vaults, and `coop check` (`coop init` for new repos) to verify `planning/` vaults. Keep one canonical `Roadmap.md` (update it in the same commit when outcomes change; never spawn rival roadmaps, dated pause snapshots, or loose scratch notes).
   - Acknowledge processed messages (`acknowledge_message`), complete tasks (`complete_task`), and release only file leases owned by **this session** before finishing.
