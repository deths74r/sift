# Human-Agent Collaboration Protocol (v0.1 Draft)

A lightweight, plain-English way for a human and multiple AI coding agents (Antigravity, Claude Code, Codex, OpenCode) to share a project across machines without drowning the human in cryptic notes or losing track of what is actually verified.

- **Summary:** Keep long-term project thinking in a clean, unnumbered `planning/` Markdown folder tracked in Git, keep fast live coordination in Sift (when enabled), and write every human-facing summary in plain English first—with technical details tucked below a heading.
- **Needs from you:** Pilot this format by hand on `sift` and TECTON-07 for ~10 real handoffs, then decide what belongs in the tiny `coop` checker CLI.
- **Progress:** In progress (draft v0.1)
- **Proof:** Design reviewed independently in two rounds by Claude (`claude-opus-5-6`), Codex (`gpt-6.3-astra`), and Antigravity (`gemini-4-neon`). Manual pilot not complete yet.
- **As of:** 2027-01-02

## 1. Plain-English Interaction Rules (Most Important)

1. **Always start with a plain-English summary.** Write so the human can understand what changed, what is true, and what is waiting on them in 10–15 seconds—without decoding internal IDs, commit hashes, or branch names.
2. **Prompt immediately for decisions.** Whenever you need the human to choose an option or answer questions, immediately invoke your client's structured question prompt (if available) instead of burying questions at the end of a long message.
3. **No naked internal codes.** Put plain words first and tuck codes in parentheses only if helpful as links.
   - *Instead of:* `A35 fixed, E05 blocked on 64 driven records (ev_2f3582c89d4d).`
   - *Write:* `Exporting multiple audio files can no longer overwrite existing ones (verified). Bowed-string tuning still fails when pushed hard (blocked).`
4. **Separate progress, blockers, and proof.** Never hide uncertainty behind vague words like "done" or "green." A change can be built, verified on Linux, and still untested on Windows—say all three clearly.
5. **Readable ≠ true.** Every summary carries an **As of** date (never a self-referencing commit hash in Git-tracked vault docs; put commit SHAs only in **Proof** lines and handoffs). Always list what was *not* tested.

## 2. Standard Summary Shapes

Use bullet points (never bare consecutive lines, which Markdown viewers merge into one paragraph) and separate technical details with a real `## Agent details` heading (never `---` directly under text, which Markdown turns into a heading).

### Single item or handoff

```markdown
- **Summary:** One plain sentence explaining what changed for the user.
- **Needs from you:** Nothing — OR one concrete decision/action with trade-offs and a recommendation.
- **Progress:** Idea | Planned | In progress | Built | Dropped
- **Blocked by:** Omit when nothing is blocking; otherwise state the blocker plainly.
- **Proof:** Not verified — OR what check passed (and at which commit) plus what was not checked.
- **As of:** YYYY-MM-DD

## Agent details
Branch, commit SHA, files touched, test logs, Sift IDs, raw metrics.
```

### Dashboards (`Home.md`, `Roadmap.md`)

A single `Progress:` field makes no sense on a page tracking multiple goals. Use a short top header, then give each outcome its own Progress, Blocker, and Proof:

```markdown
- **Summary:** One plain sentence on where the project stands overall.
- **Needs from you:** The single most important decision or action waiting on you (or "Nothing").
- **As of:** YYYY-MM-DD
```

### Decisions (`decisions/<plain-slug>.md`)

```markdown
- **Status:** Proposed | Accepted | Replaced
- **Approved by:** Human name and date (agents never mark their own proposals Accepted)
- **Question:** One plain sentence explaining the choice.
- **Decision:** Two to three plain sentences explaining what we chose and why.
- **Trade-offs & non-goals:** What we gave up and what stays out of scope.
```

*Research notes, deep dives, technical specs, and archived files do not need the top summary block—requiring it everywhere only creates boilerplate.*

## 3. Clean, Unnumbered `planning/` Vault Layout

Every new repo starts small—no `00-`, `01-`, `03-`, or `99-` folder prefixes:

```text
planning/
├── Home.md            # 1-screen dashboard (pin this in Obsidian)
├── Decisions.md       # Short index table of all decisions, beside Home.md
├── decisions/         # One plain-slug note per decision (e.g., keep-watch-read-only.md)
└── archive/           # Created on first use (Git ignores empty folders)
```

Add optional plain folders only when a project outgrows the starter core:

- `Roadmap.md` (at `planning/Roadmap.md` until multiple roadmap docs justify a folder)
- `Open-Questions.md` (open design disagreements—avoids sounding like Git merge conflicts)
- `Guide.md` (short project-specific onboarding notes)
- `architecture/` (hard invariants once they outgrow `AGENTS.md`)
- `research/` (deep dives and benchmarks; frozen once complete)
- `specs/` (detailed build specs for large projects)
- `assets/` (screenshots, diagrams, mockups)
- `handoffs/` (used **only** when `sift = false`: one note per branch, archived on pickup)

Starter templates live inside the protocol/tool rather than inside every repo's `planning/` folder so Obsidian search stays clean. Open `<repo>/planning/` directly in Obsidian, ignore `planning/.obsidian/workspace*.json` in Git, keep note stems unique and **case-exact** (Fedora ↔ Windows safe), and update `Home.md` only on milestones or merges to `main` to avoid branch merge conflicts.

## 4. One Home for Every Fact (Sift On vs. Sift Off)

> **Rule of thumb:** If it could be wrong in an hour, it does not belong in the vault. If it will matter in a month, it cannot live only in Sift.

| Information | `sift = true` | `sift = false` |
| :--- | :--- | :--- |
| Outcomes, roadmap, invariants, open questions | Vault (`planning/`) | Vault (`planning/`) |
| Approved decisions | Sift holds the binding approval ruling; vault decision note holds full rationale linked to it | Vault decision note (human-approved) |
| Who is working on what, file locks, jobs | Sift only (session- and worktree-scoped) | Branch is the claim |
| Live session handoffs | Sift (`create_handoff` / `get_latest_handoff`) | `planning/handoffs/<branch>.md` |
| Test logs & raw evidence | Sift (`ev_...`) or CI artifacts | Repo docs / CI artifacts |

**No `auto` mode:** Set `sift = true` or `sift = false` explicitly in `.coop.toml`.
- If `sift = false`, agents must skip Sift MCP calls even if Sift is installed globally.
- If `sift = true` and Sift is unreachable, warn the human and stop writing coordination state—do not silently create a competing Markdown handoff.
- Automated Sift dispatch jobs wrapped in `<UNTRUSTED_SIFT_INPUT>` always skip Sift calls and return their result directly as text.

## 5. Minimal Repo Manifest (`.coop.toml`)

Keep `.coop.toml` at the repo root and committed to Git:

```toml
version = 1
vault = "planning"
sift = true

# Optional — only for existing repos using custom/legacy names (e.g. TECTON-07)
[paths]
home = "00-Home.md"
decisions = "03-Decisions"
decisions_index = "03-Decisions/ADR-000-Index.md"
archive = "99-Archive"
```

Never put executable shell commands (such as `verify_command`) inside `.coop.toml`—human-gated verification belongs in Sift's protected `workspace_settings` or CI.

## 6. Lightweight Skills & Domain Checklists

- **Startup rules** live directly in repo-root `AGENTS.md` (with a 1-line `CLAUDE.md` containing `@AGENTS.md` and an Antigravity workspace rule pointing to it).
- **Project-specific domain checklists** (e.g., DSP safety or standalone QA runbooks) stay as plain Markdown files inside the repo and are linked by relative path from `AGENTS.md`—so every harness (including isolated background workers) can read them without relying on vendor-specific skill directories.
- **Two universal event-driven skills** (planned after the manual pilot):
  - `coop-decide`: frame an open question in plain English, prompt the human for a call, and record the outcome cleanly.
  - `coop-handoff`: wrap up with plain-English `summary` + `needs_human`, session-safe lease release, and exact verification gaps (unified with `/sift-handoff`).
- **Mechanical hygiene** belongs in the future zero-dependency `coop` CLI (`src/coop/`): `coop init` and `coop check [--full] [--json]`, verifying links, case-exact unique stems, unindexed decisions, missing top summaries, `Verified` claims without proof, and `AGENTS.md` byte budgets.

## Agent details
- Pilot repos: `/home/edward/repos/sift` (default unnumbered layout) and `/home/edward/repos/tecton07-plugin` (legacy `[paths]` override, no forced renames).
- Prerequisite Sift / `sift-watch` fixes landed on `feat/transit-loom-vault` @ `fba9162` (migration `008`, session/worktree leases, branch-scoped handoffs + `needs_human`, conflict-safe atomic `Ctrl+S`, prioritized 128-file vault scanner, vault-relative note classification, relative Markdown backlinks, `Home.md` pinning, and root `CLAUDE.md`).
- Parked until after pilot: `src/coop/` CLI implementation, `coop-decide` / `coop-handoff` skill files, `opencode.jsonc` parsing, and repo-wide `ruff` / `clippy` CI gates.
