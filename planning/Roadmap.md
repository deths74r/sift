# Sift & Protocol Roadmap

- **Summary:** Phases 1–4 plus Batches 1–2 (anti-debris guards, `coop check --triage`, `coop migrate-layout`, `canonical_docs`, and the OpenCode V2 `Sift & Vault` panel) are merged on `main`. Only Windows verification and aligning TECTON-07 remain.
- **Needs from you:** Upgrade `coop` on Windows before flipping `strict_layout = true` on TECTON-07 (after `Phonon` wraps up).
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
- **Proof:** Merged on `main` (`35d7ed2`..`74d2c06`); Linux Python tests passed (62 passed, 3 live smoke skipped), `coop check --full` passed (0 errors, 0 warnings, `strict_layout = true`), and read-only `--triage` verified on TECTON-07 (caught 3 competing plans, 9 `E01..E09`/`E1..E9` collisions, 21 decision refs, 4 `AGENTS.md` traps, 80 sections, 85 commits). Not checked yet: Windows `install.ps1` / `coop` upgrade.

### 4. Safe mechanical rename, `canonical_docs` & OpenCode V2 plugin (Batch 2)
- **What gets better:** Adds `coop migrate-layout` (reconcile/archive first, rename folders and strip `ADR-NNN-` second), returns `canonical_docs` in `get_briefing`, and adds a read-only OpenCode Desktop side panel (active locks, worker status, diagnostics, clickable wikilinks) + cache-friendly auto-brief hook in `opencode-plugin/`.
- **Progress:** Built
- **Proof:** Merged on `main` (`5e41457`, `74d2c06`, `96bbbe9`); Linux tests passed (63 passed, 3 live smoke skipped), live OpenCode Desktop panel verified on Fedora across both `sift` and `tecton07-plugin / Phonon` (handoff, active locks, worker status, diagnostics, and native `ui.markdown`), and wired into `scripts/install.sh` / `scripts/install.ps1`. Not checked yet: Windows run of `install.ps1` / `coop`.

### 5. Align TECTON-07 planning vault (Batch 3)
- **What gets better:** Replaces TECTON-07's overlapping `02-Roadmap/` docs with one canonical `planning/Roadmap.md`, verbatim archives, retired `Active-Threads.md` (live ownership now in Sift), `specs/Specs.md` index, and clean unnumbered folders (`Home.md`, `Decisions.md`, `decisions/<slug>.md`, `architecture/`, `research/`, `specs/`, `archive/`).
- **Progress:** Built
- **Blocked by:** Only flipping `strict_layout = true` remains, waiting on upgrading `coop` on Windows.
- **Proof:** Merged onto TECTON-07 `main` (`9ad3982e`, `de0e274f`) and pushed; §14 preserved byte-identical (`9afd01d9864725e1`), `Active-Threads.md` archived verbatim (`100%`), `check-vault.py --full` passed (0 broken links; only untracked `Notes.md` unreferenced), `coop check --full` passed (0 errors, 0 `unlinked_spec`, 0 tracked `unplaced_note`), `tools/test-skills.py` passed (14/14), and all 7 `tecton-*` skills synced across 4 agents. Not checked yet: Windows run and flipping `strict_layout = true`.

## Agent details
- See [[Home]], [[Decisions]], and [[Open-Questions]]. Live task ownership and worktree jobs live in Sift.
