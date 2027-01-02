# Sift & Protocol Roadmap

- **Summary:** Phase 1 safety and readability fixes are built and passing on Linux. We are now piloting the plain-English `planning/` format before writing the `coop` CLI.
- **Needs from you:** Nothing right now—try reading `sift-watch` and new handoffs over the next ~10 sessions and note anything that still feels cryptic or noisy.
- **As of:** 2027-01-02

## Active Outcomes

### 1. Safe parallel sessions & trustworthy `sift-watch` editing (Phase 1)
- **What gets better:** Two agents on separate branches or sessions no longer overwrite each other's handoffs or file locks; `sift-watch` refuses stale `Ctrl+S` overwrites and indexes `planning/` accurately.
- **Progress:** Built
- **Proof:** `SIFT_DISABLE_NOTIFICATIONS=1 uv run pytest -v` passed (55 passed, 3 live smoke skipped) and `cargo test --locked` passed (29 passed) on Linux at `fba9162`. Not checked yet: Windows test run and live interactive UI smoke check.

### 2. Human-Agent Protocol v0.1 spec & real-world pilot (Phases 2–3)
- **What gets better:** Plans, roadmaps, decisions, and handoffs stay readable in 10–15 seconds without decoding internal IDs, and decisions are prompted cleanly instead of buried in prose.
- **Progress:** In progress
- **Proof:** `protocol/PROTOCOL.md` drafted and pilot vault created in `sift`. Still needs ~10 real handoffs across `sift` and TECTON-07 to prove readability holds up in daily use.

### 3. Tiny `coop` CLI & 2 skills (Phase 4)
- **What gets better:** One zero-dependency command (`coop init`, `coop check`) to scaffold and check any repo's `planning/` vault, plus `coop-decide` and `coop-handoff` skills installed across all four AI tools.
- **Progress:** Built
- **Proof:** Verified locally on Linux via `pytest` (including stdlib-only import audit, legacy TECTON-style `[paths]` test, and live check on `sift`). Not checked yet: Windows run of `install.ps1` and the ~10-session usability pilot.

### 4. Land `feat/transit-loom-vault` onto `main`
- **What gets better:** Makes the Transit-Loom × Obsidian Vault monitor, OpenCode support, and Phase 1 fixes the default Sift build.
- **Progress:** Built
- **Proof:** Fast-forward merged onto `main` with Linux Python tests (55 passed, 3 live smoke skipped) and Rust `watch-gui` tests (29 passed) passing. Not checked yet: Windows test run and live interactive visual check.

## Agent details
- See [[Home]] and [[Decisions]]. Live task ownership and worktree jobs live in Sift.
