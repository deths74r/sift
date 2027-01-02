# Human-Agent Collaboration Protocol v0.1 Choices

- **Status:** Accepted
- **Approved by:** Edward (2027-01-02)
- **Question:** How should we organize and package the reusable Human-Agent Collaboration Protocol generalized from TECTON-07?
- **Decision:** Keep the protocol spec and future zero-dependency `coop` CLI decoupled inside `sift` (`protocol/` and eventually `src/coop/`). Use an unnumbered `planning/` folder opened standalone in Obsidian, with `Decisions.md` beside `Home.md`, plain-slug decision filenames, `Open-Questions.md`, `Roadmap.md` at the vault root, and templates stored outside repo vaults. Standardize on 2 event-driven skills (`coop-decide`, `coop-handoff`), plain in-repo Markdown domain checklists linked from `AGENTS.md`, per-worktree Sift file locks, and pinning `Home.md` as the default `sift-watch` note when `.coop.toml` is present. Always lead human conversations with a plain-English summary and immediately prompt when choices are needed.
- **Trade-offs & non-goals:**
  - *Trade-off:* Staying inside `sift` means one cross-OS install and version pin now, with a small packaging boundary to keep clean if we ever split `src/coop/` into its own standalone repo.
  - *Trade-off:* Plain-slug decision files avoid duplicate numbers across parallel branches, though you cite them by short title instead of a number like "ADR-004".
  - *Out of scope for now:* `opencode.jsonc` comment-preserving edits, `ruff`/`clippy` CI gates, and building the `coop` CLI before the manual pilot confirms the format works.

## Agent details
- Full spec: `protocol/PROTOCOL.md`.
- Backed by two independent Sift consultation rounds across `claude:claude-opus-5-6`, `codex:gpt-6.3-astra`, and `antigravity:gemini-4-neon`.
- Phase 1 prerequisite fixes landed on `feat/transit-loom-vault` @ `fba9162`.
