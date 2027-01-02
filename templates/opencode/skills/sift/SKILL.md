---
name: sift
description: Collaborate across Claude Code, Codex, Antigravity, and OpenCode using the Sift MCP server and CLI (briefings, cross-vendor second opinions via consult_peer, blind reviews, isolated Git-worktree edits, evidence attachments, cross-OS handoffs, and sift-watch).
---

# Sift Multi-Agent Collaboration & Tooling

You are connected to the local Sift collaboration bus (`sift` MCP server) as agent `opencode` in multi-workspace mode.

Always pass `workspace="/path/to/repo"` on Sift MCP tool calls so records stay scoped to the active repository.

## Core Workflows

### 1. Orient at Session Start
```
get_briefing(workspace="<repo_root>")
```
Returns project context, latest open handoff, unacknowledged inbox messages, open tasks, human-approved decisions, open reviews, active file leases, recent jobs, and live `peer_consultation` defaults in one call. If picking up a handoff from another agent or OS boot:
```
get_latest_handoff(mark_picked_up=True, workspace="<repo_root>")
```

### 2. Cross-Vendor Second Opinion (`consult_peer`)
Strictly read-only 1-call consultation against Claude Code, Codex, or Antigravity:
```
consult_peer(
  question="...",
  context="...",
  context_files=["path/to/file.rs"],
  evidence_ids=["ev_..."],
  workspace="<repo_root>",
  wait_seconds=90
)
```
Leave `target_agent`/`model`/`effort` omitted for automatic cross-vendor flagship routing, or specify `target_agent="claude" | "codex" | "antigravity"` after checking `list_available_models(workspace="<repo_root>")`.

### 3. Blind Independent Peer Review
```
request_review(
  title="...",
  problem_statement="...",
  reviewers=["claude", "codex"],
  independent=True,
  auto_dispatch=True,
  workspace="<repo_root>"
)
```
Sealed review submissions remain hidden until all reviewers submit (or reveal deadline passes) to eliminate anchoring bias.

### 4. Isolated Git-Worktree Edits (`request_edit`)
Delegate edits safely into an isolated Git worktree (never mutating the live checkout):
```
request_edit(
  target_agent="claude",
  prompt="...",
  target_files=["src/..."],
  verify_command="cargo test",
  review_by="codex",
  wait_seconds=60,
  workspace="<repo_root>"
)
```
Inspect results with `get_edit_diff(job_id="...", workspace="<repo_root>")`. Human admin reviews and merges via CLI:
```bash
sift --workspace <repo_root> worker diff <job_id>
sift --workspace <repo_root> worker merge <job_id>
```

### 5. Evidence, Findings, Tasks & File Leases
- Store large logs/diffs/benchmarks once: `attach_evidence(kind="log", title="...", content="...", workspace=...)` -> cite `ev_...` and inspect slices with `get_evidence(evidence_id=..., start_line=1, max_lines=120)`.
- Claim tasks atomically: `claim_task(task_id=..., workspace=...)`, finish with `complete_task(...)`.
- Coordinate shared files: `acquire_file_lease(file_path=..., purpose=..., workspace=...)` and `release_file_lease(...)` on exit.
- Record durable findings: `record_finding(epistemic_type="verified_fact"|"observation"|"hypothesis"|"assumption", title="...", content=..., workspace=...)`.

### 6. Structured Cross-OS / Session Handoff (`coop-handoff` / `/sift-handoff`)
Use the `coop-handoff` skill for plain-English wrap-ups (and `coop-decide` for decisions, `coop-align` for messy legacy vaults, `coop init` / `coop check` for `planning/` vaults). Keep one canonical `Roadmap.md` and never spawn rival roadmaps, dated snapshots, or loose scratch notes.
```
create_handoff(
  title="...",
  summary="Plain-English outcome summary (no naked internal IDs)...",
  needs_human="One concrete decision or action needed (or omit)...",
  git_branch="...",
  git_commit_sha="...",
  files_touched=[...],
  tests_run=[...],
  blockers=[...],
  next_steps=[...],
  workspace="<repo_root>"
)
```
Handoff superseding is scoped to the same branch and target; pick up a specific relay via `get_latest_handoff(handoff_id="ho_...", mark_picked_up=True, workspace="<repo_root>")` and release only **this session's** file leases.

## Useful Local Sift CLI & GUI Commands

- `sift --workspace <repo> status` — workspace summary (tasks, handoffs, jobs, active agents)
- `sift --workspace <repo> inbox-brief --agent opencode` — quick unread inbox & open job summary
- `sift worker status` — check background dispatch worker health
- `sift sync status` / `sift sync pull --if-newer` / `sift sync push` — cross-OS Git state sync
- `sift watch` / `sift-watch --workspace <project>` — native Rust + GPUI desktop watcher
