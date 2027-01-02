# Sift & Protocol Roadmap

- **Summary:** Phases 1–4 (Sift session/handoff fixes, protocol spec, starter vault, and `coop` CLI) are merged on `main`. Anti-debris guards and safe legacy vault alignment are now in progress.
- **Needs from you:** Review the read-only TECTON-07 triage output once Batch 1 lands before starting Batch 2 (`coop migrate-layout`, `canonical_docs`, and the OpenCode V2 plugin).
- **As of:** 2027-01-02

## Active Outcomes

### 1. Safe parallel sessions & frozen `sift-watch` (Phase 1)
- **What gets better:** Separate branches and sessions no longer overwrite each other's handoffs or file locks; `sift-watch` refuses stale `Ctrl+S` overwrites and scans `planning/` accurately. `watch-gui/` is now frozen while we build the lighter OpenCode V2 plugin.
- **Progress:** Built
- **Proof:** Merged on `main`; Linux Python tests passed (55 passed, 3 live smoke skipped at `fba9162`) and Rust `watch-gui` tests passed (29 passed). Not checked yet: Windows test run and live interactive UI smoke check.

### 2. Human-Agent Protocol v0.1, `coop` CLI & universal skills (Phases 2 & 4)
- **What gets better:** One zero-dependency CLI (`coop init`, `coop check`) plus universal skills synced across all four AI apps keep plans readable and decisions interactive.
- **Progress:** Built
- **Proof:** Merged on `main` (`6f8c053` / `297765e`); Linux Python tests passed (61 passed, 3 live smoke skipped), `coop check --full` passed (0 errors, 0 warnings), and global binaries/skills verified on Fedora. Not checked yet: Windows `install.ps1` run and ~10-session usability pilot.

### 3. Anti-debris guards, triage & `coop-align` (Batch 1)
- **What gets better:** Stops agents from spawning competing roadmaps, dated pause snapshots, or loose scratch notes, and extracts Git/section facts plus a coverage-ledger check so messy legacy vaults can be safely reconciled without dropping commitments.
- **Progress:** Built
- **Proof:** Committed and pushed on `feat/coop-anti-debris` (`35d7ed2`); Linux Python tests passed (62 passed, 3 live smoke skipped), `coop check --full` passed (0 errors, 0 warnings, `strict_layout = true`), and read-only `--triage` verified on TECTON-07 (caught 3 competing plans, 9 `E01..E09`/`E1..E9` collisions, 21 decision refs, 4 `AGENTS.md` traps, 80 sections, 85 commits). Not checked yet: Windows `install.ps1` / `coop` upgrade.

### 4. Safe mechanical rename, `canonical_docs` & OpenCode V2 plugin (Batch 2)
- **What gets better:** Adds `coop migrate-layout` (reconcile/archive first, rename folders and strip `ADR-NNN-` second), returns `canonical_docs` in `get_briefing`, and adds a read-only OpenCode Desktop side panel (active locks, worker status, diagnostics, clickable wikilinks) + cache-friendly auto-brief hook in `opencode-plugin/`.
- **Progress:** Built
- **Proof:** Verified on Linux via `pytest` (63 passed, 3 live smoke skipped), live render inside OpenCode Desktop on Fedora (`Vault health: PASS`, canonical doc buttons, native `ui.markdown`), and wired into `scripts/install.sh` / `scripts/install.ps1`. Not checked yet: Windows run of `install.ps1` / `coop` and live OpenCode Desktop test of the new diagnostics/locks section after reload.

### 5. Align TECTON-07 planning vault (Batch 3)
- **What gets better:** Replaces TECTON-07's 237 KB of overlapping `02-Roadmap/` docs with one plain-English `Roadmap.md` while archiving every original byte-for-byte with a full coverage ledger.
- **Progress:** Planned
- **Blocked by:** Waiting on Batches 1–2, Windows `coop` upgrade, and a clean worktree (never touching the 56 unstaged M7 mirror files).
- **Proof:** Not verified (not started yet).

## Agent details
- See [[Home]], [[Decisions]], and [[Open-Questions]]. Live task ownership and worktree jobs live in Sift.
