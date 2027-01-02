---
name: coop-handoff
description: Wrap up or pause a session cleanly with a plain-English summary, needs_human prompt, exact verification gaps, and session-safe lease release (works with Sift on or off).
---

# `coop-handoff` — Plain-English Session Wrap-Up

Use this skill before pausing or closing any substantial session so the next agent (or OS boot) and the human both see what actually happened without decoding raw logs.

## 1. Check Exact Git & Test State
- Record the current branch, commit SHA, and whether changes are committed or uncommitted (`git status --short`).
- State exact verification truth: which checks passed/failed/skipped, and explicitly list what was **not** checked (e.g., Windows, real hardware, interactive UI). Never hide gaps behind "green."

## 2. Check `.coop.toml` Mode (Explicit `true` or `false`)
- If inside an automated `<UNTRUSTED_SIFT_INPUT>` dispatch job: skip Sift MCP calls and return the plain-English summary directly in text.
- If `sift = true` and Sift is unreachable: warn the human loudly and **do not** silently write a competing Markdown handoff.

### When `sift = true`
1. Call `create_handoff(workspace="<repo-root>", ...)` with:
   - **`title`:** short plain-English title.
   - **`summary`:** 1–2 plain sentences (no naked internal IDs) saying what changed for the user, what is proven vs. not yet verified, and any real blocker.
   - **`needs_human`:** one concrete decision/action needed from the human (or omit if none).
   - **Technical fields:** `git_branch`, `git_commit_sha`, `files_touched`, `tests_run`, `blockers`, `next_steps`. (Superseding is scoped to the same branch and target, so parallel branches keep their own open handoffs.)
2. Release **only** file leases acquired by **this session** (never blindly release every lease owned by your agent name).
3. Acknowledge processed inbox messages addressed to this work.

### When `sift = false`
Write one ephemeral note at `planning/handoffs/<branch>.md` (archive/delete on pickup) using:
```markdown
- **Summary:** One plain sentence explaining what changed for the user.
- **Needs from you:** Nothing — OR one concrete decision/action.
- **Progress:** Idea | Planned | In progress | Built | Dropped
- **Blocked by:** Omit if unblocked.
- **Proof:** Not verified — OR check + commit tested, plus what was not checked.
- **As of:** YYYY-MM-DD

## Agent details
Branch, commit SHA, files touched, test counts, and next steps.
```

## 3. Keep Canonical Vault Docs Current (Same Commit)
- Never spawn a second roadmap, master plan, dated pause snapshot, or loose scratch note in `planning/`—edit the single canonical `Roadmap.md` in place.
- If this session changed an outcome's progress/proof or settled an open question, update `Roadmap.md`, `Open-Questions.md`, and `Home.md` (on milestones or merges) **in the same commit**.
- If you touched `planning/`, run `coop check` and confirm `STATUS: PASS`. If `coop check` flags legacy planning debris, offer to run `coop-align`.

## 4. Close with a Short Plain-English Reply
Lead with what changed, what is still unproven, and (if a choice is needed) immediately invoke your client's interactive question prompt.
