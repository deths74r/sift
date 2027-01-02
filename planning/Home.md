# Sift Planning Home

- **Summary:** Sift is a local collaboration hub for Antigravity, Claude Code, Codex, and OpenCode. We are piloting our plain-English Human-Agent Collaboration Protocol right here on `sift` alongside TECTON-07.
- **Needs from you:** Use the new `planning/` layout and plain-English handoffs for ~10 real sessions, then decide whether we're ready to build the tiny `coop` checker CLI.
- **As of:** 2027-01-02

## Where Everything Lives

- **[[Roadmap]]** — What we're building next, what's proven, and what isn't checked yet.
- **[[Decisions]]** — Locked choices we don't want to keep re-debating.
- **[[Open-Questions]]** — Open choices waiting on future feedback or evidence.
- Protocol spec: `protocol/PROTOCOL.md` (lives outside `planning/` so Obsidian stays focused on project notes).

## Current Top 3 Outcomes

1. **Reliable parallel sessions & safe vault viewing** — Parallel agents no longer overwrite each other's handoffs or file locks, and `sift-watch` refuses stale saves and scans `planning/` properly. *(Built; Linux tests pass, Windows untested.)*
2. **Readable Human-Agent Protocol (`v0.1`) & `coop` CLI** — `protocol/PROTOCOL.md`, zero-dependency `coop init` / `coop check`, and `coop-decide` / `coop-handoff` skills are built. *(Built; Linux tests pass, ~10-session usability pilot in progress.)*
3. **Transit-Loom × Obsidian Vault desktop monitor** — Merged to `main`; live graph + Markdown vault on the default view (with `--classic` for the legacy desk). *(Built; Linux tests pass, Windows untested.)*

## Agent details
- Repo root manifest: `.coop.toml` (`sift = true`, `vault = "planning"`).
- Live tasks, file locks, handoffs, and second opinions live in Sift—never duplicated here.
- Update this file only on milestones or merges to `main`.
