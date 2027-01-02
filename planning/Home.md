# Sift Planning Home

- **Summary:** Sift is a local collaboration hub for Antigravity, Claude Code, Codex, and OpenCode. Phases 1–4 plus anti-debris guards, `coop migrate-layout`, and the OpenCode V2 `Sift & Vault` panel are all merged on `main`.
- **Needs from you:** Upgrade `coop` on Windows before flipping `strict_layout = true` on TECTON-07 (after `Phonon` wraps up), and check the two untracked files (`M7-OpenCode-Handoff.md`, `planning/Notes.md`) on TECTON-07 `main` whenever ready.
- **Current roadmap:** [[Roadmap]]
- **As of:** 2027-01-02

## Where Everything Lives

- **[[Roadmap]]** — The single current roadmap (outcomes, blockers, and proof).
- **[[Decisions]]** — Locked choices we don't want to keep re-debating.
- **[[Open-Questions]]** — Open choices waiting on future feedback or evidence.
- Protocol spec: `protocol/PROTOCOL.md` (lives outside `planning/` so Obsidian stays focused on project notes).

## Current Top 3 Outcomes

1. **Reliable parallel sessions & safe vault viewing** — Per-worktree/session file locks, branch-scoped handoffs with `needs_human`, and conflict-safe `sift-watch` saves are merged on `main`. *(Built; Linux tests pass, Windows untested.)*
2. **Human-Agent Protocol & `coop` CLI** — `protocol/PROTOCOL.md`, `coop init`, `coop check`, and `coop-decide` / `coop-handoff` are merged on `main` and installed locally. *(Built; Linux tests pass, Windows untested.)*
3. **Anti-debris guards, `coop migrate-layout` & OpenCode V2 plugin** — Closed layout, `strict_layout`, read-only `--triage`, coverage ledger, `coop-align`, `coop migrate-layout`, `canonical_docs` in `get_briefing`, and live read-only `opencode-plugin/` Desktop panel merged onto `main`. *(Built; Linux tests & Desktop panel render verified, Windows untested.)*

## Agent details
- Repo root manifest: `.coop.toml` (`sift = true`, `vault = "planning"`, `strict_layout = true`).
- Live tasks, file locks, handoffs, and second opinions live in Sift—never duplicated here.
- Update this file only on milestones or merges to `main`, and never add a second roadmap file.
