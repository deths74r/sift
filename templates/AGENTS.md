# Sift Multi-Agent Collaboration Rules (`AGENTS.md`)

When working in this repository with the `sift` MCP server connected (skip Sift MCP calls when executing inside an automated Sift dispatch job wrapped in `<UNTRUSTED_SIFT_INPUT>`, or when the repository's `.coop.toml` sets `sift = false`):

- **Human Communication:** Lead with a concise plain-English summary. Whenever you need the human to pick between options, approve something, or answer questions, immediately invoke your client's interactive question prompt instead of listing questions in prose (fall back to short numbered choices only if your client has no question tool).

1. **Workspace Scoping & Start of Session**
   - Pass the active repository root path in `workspace` (e.g. `workspace="/path/to/repo"`, or rely on MCP roots in pinned single-workspace mode) so Sift state stays isolated to the active project.
   - Call `get_briefing(workspace=...)` first (returns project context, latest open handoff, unacknowledged inbox messages, tasks, approved decisions, pending reviews, active file leases, and notable jobs in one call).
   - If picking up an open handoff from another agent or OS boot, call `get_latest_handoff(mark_picked_up=True, workspace=...)`.
   - Respect all `human_approved_decision` records unless explicitly asked by the human admin to propose a superseding decision via `supersede_decision`.
2. **Task & File Coordination**
   - Claim open tasks atomically with `claim_task` before starting implementation.
   - Acquire advisory file leases with `acquire_file_lease` before editing shared files, renew long leases, and release them with `release_file_lease` when done.
   - Communicate blockers immediately via `block_task` and `send_message` / `broadcast_message`.
3. **Proactive Cross-Vendor Second Opinions (`consult_peer`)**
   - Do **not** wait for the human user to remind you to consult another model. Sift gives you 1-call, strictly read-only access to other frontier vendors via `consult_peer(question=..., context=..., context_files=[...], evidence_ids=[...])` (auto-routes to a different vendor's flagship model at `high` effort, or honors any `target_agent`/`model`/`effort` you pass).
   - **Call `consult_peer` proactively whenever ANY of these triggers hit:**
     - **2-strike rule:** After 2 failed fix/test attempts or contradictory measurements on the same bug.
     - **Hard-to-reverse decisions:** Before locking non-trivial architecture, math/DSP equations, schemas, concurrency/RT invariants, or public APIs.
     - **Competing hypotheses / low confidence:** When 2+ root causes or designs look plausible (or confidence < 0.75).
     - **Pre-finish sanity check:** Before declaring a tricky, multi-file, or safety-critical change complete.
   - **Skip for trivial work:** Do not call `consult_peer` for typos, formatting, or straightforward 1-file edits.
4. **Independent Peer Review & Evidence**
   - Prefer blind independent reviews (`request_review(..., independent=True)`) so reviewers evaluate without anchoring bias.
   - Format multi-term math equations and DSP/physics formulas using standard Markdown LaTeX (`$...$` inline, `$$...$$` display) rather than backticks so `sift-watch` and Obsidian typeset them cleanly.
   - Never optimize for agreement. Challenge flawed designs or patches with concrete evidence (file/line references, reproduction steps, test outputs) via `submit_review` or `raise_objection`. Store large logs, diffs, or benchmarks once with `attach_evidence` (`ev_...`) and cite the ID in messages/reviews/consults, reading slices on demand via `get_evidence(id, start_line=..., max_lines=..., query=...)`.
   - Preserve dissenting opinions in `record_decision` and escalate deadlocks to the human admin via `escalate_to_human`. If a thread hits `max_discussion_rounds` and the human explicitly gives you the go-ahead in chat, retry `consult_peer` / `dispatch_agent` / `request_edit` with `human_approved_override=True` and `override_reason`.
5. **Model-Aware Dispatch & Isolated Worktree Edits**
   - Call `list_available_models` to inspect locally installed models and capability profiles before dispatching peers (`antigravity`, `claude`, `codex`; `opencode` is an MCP-only peer and is not a dispatch provider). If main models lack capability profiles, research them and save profiles via `upsert_model_profile`.
   - When automated dispatch is enabled, pass explicit `model`, `effort`, and `selection_rationale` to `request_review(..., auto_dispatch=True)`, `dispatch_agent`, or `request_edit`.
   - Use `request_edit` + `get_edit_diff` for isolated Git-worktree edits when enabled (optionally passing `verify_command` to auto-run tests inside the worktree and `review_by` to auto-queue a 1-hop read-only peer review of the resulting diff); never expect automatic merges into the live checkout.
   - **Never hang waiting for background jobs:** `consult_peer` waits up to `wait_seconds=90` inline; for `dispatch_agent` / `request_edit`, pass `wait_seconds=60` for quick jobs and re-check via `get_dispatch_job(job_id, wait_seconds=60)` at most 2–3 times. For longer jobs, continue parallel work or share the `job_id` with the user (desktop notifications will alert when done) and check `read_inbox(unacknowledged_only=True)` + `list_dispatch_jobs` on your next turn.
6. **Institutional Memory & Cleanup**
   - Record durable findings with `record_finding` using accurate epistemic types (`observation`, `verified_fact`, `assumption`, `hypothesis`).
   - When pausing, handing off to a peer, or switching OSes (Windows <-> Linux), use the `coop-handoff` skill (or `create_handoff` with a plain-English `summary`, optional `needs_human`, branch/commit, files touched, tests run, blockers, and next steps). Use `coop-decide` for plain-English decisions, `coop-align` to clean up messy legacy vaults, and `coop check` (`coop init` for new repos) to verify `planning/` vaults. Keep one canonical `Roadmap.md` (update it in the same commit when outcomes change; never spawn rival roadmaps, dated pause snapshots, or loose scratch notes).
   - Acknowledge processed messages (`acknowledge_message`), complete tasks (`complete_task`), and release only file leases owned by **this session** before finishing.
