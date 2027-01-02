# Human-Agent Collaboration Protocol v0.1 Choices

- **Status:** Accepted
- **Approved by:** Edward (2027-01-02)
- **Question:** How should we organize and package the reusable Human-Agent Collaboration Protocol generalized from TECTON-07?
- **Decision:** Keep the protocol spec and zero-dependency `coop` CLI decoupled inside `sift` (`protocol/` and `src/coop/`). Use an unnumbered `planning/` folder opened standalone in Obsidian, with `Decisions.md` beside `Home.md`, plain-slug decision filenames, `Open-Questions.md`, `Roadmap.md` at the vault root, and templates stored outside repo vaults. Standardize on plain in-repo Markdown domain checklists linked from `AGENTS.md`, per-worktree Sift file locks, and always leading human conversations with a plain-English summary plus immediately invoking interactive question prompts when choices are needed.
- **Trade-offs & non-goals:**
  - *Trade-off:* Staying inside `sift` means one cross-OS install and version pin now, with a small packaging boundary to keep clean if we ever split `src/coop/` into its own standalone repo.
  - *Trade-off:* Plain-slug decision files avoid duplicate numbers across parallel branches, though you cite them by short title instead of a number like "ADR-004".
  - *Out of scope for now:* `opencode.jsonc` comment-preserving edits and `ruff`/`clippy` CI gates.

## Amendments (2027-01-02)
- **Built Phase 4 immediately:** By Edward's choice on 2027-01-02, `src/coop/` (`coop init`, `coop check`) and the universal skills were built and merged immediately rather than waiting for the ~10-session pilot.
- **Added anti-debris rules, `strict_layout`, and 3rd skill `coop-align`:** Strictly one live `Roadmap.md` (no allowlist); new repos default to `strict_layout = true`, legacy repos warn until aligned via a 2-commit reconcile-then-rename pass (`coop check --triage` + coverage ledger, then `coop migrate-layout` stripping `ADR-NNN-` prefixes with `[[plain-slug|ADR-NNN]]` + `aliases`). Legacy `05-Templates/` folders are archived during alignment; active specs link from `Roadmap.md` and finished specs are archived (or indexed under `specs/Specs.md`).
- **Froze `watch-gui/` & planned `opencode-plugin/`:** Rust GPUI `sift-watch` is frozen as-is (no new badge work). Planned a lightweight OpenCode V2 plugin inside `sift/opencode-plugin/` with a cache-friendly auto-brief hook and a strictly read-only experimental Desktop side panel.

## Agent details
- Full spec: `protocol/PROTOCOL.md`.
- Backed by independent Sift consultation rounds across `claude:claude-opus-5-6`, `codex:gpt-6.3-astra`, and `antigravity:gemini-4-neon`.
- Merged foundations: `fba9162` (Phase 1), `7d9f021` (Phase 2), `6f8c053` (Phase 4), `297765e` (rule/skill pointers).
