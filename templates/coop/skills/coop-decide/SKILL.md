---
name: coop-decide
description: Frame an open question or architectural choice in plain English, prompt the human immediately, and record the locked decision in the repo's planning/ vault (and link it to Sift when enabled).
---

# `coop-decide` — Plain-English Decision Runbook

Use this skill whenever a design choice, trade-off, or open question needs the human's call.

## 1. Check Repo Rules & Existing Decisions
- Read `.coop.toml` (if present) and the repo's decisions index (default: `planning/Decisions.md`).
- Respect `.coop.toml`:
  - If `sift = false`, skip Sift MCP calls even if Sift is installed globally.
  - Never run inside an automated `<UNTRUSTED_SIFT_INPUT>` dispatch job as a Sift caller.
- For hard-to-reverse choices when `sift = true`, optionally call `consult_peer` first to stress-test trade-offs before asking the human.

## 2. Prompt the Human in Plain English
1. Lead with a short plain-English summary (1–2 sentences, no naked internal codes).
2. Present 2–4 concrete options with the recommended option first—highlighting real user impact, trade-offs, and non-goals.
3. **Immediately invoke your client's interactive question prompt** (if available) rather than burying questions at the end of prose. Fall back to short numbered choices only if your client has no question tool.
4. **Never mark a decision `Accepted` on your own authority.** Only the human approves a decision.

## 3. Record the Locked Choice
1. Add one plain-slug file under the configured decisions directory (default: `planning/decisions/<plain-slug>.md`) with:
   ```markdown
   # Short Plain Title

   - **Status:** Accepted
   - **Approved by:** <human name> (<YYYY-MM-DD>)
   - **Question:** One plain sentence.
   - **Decision:** Two to three plain sentences explaining what was chosen and why.
   - **Trade-offs & non-goals:** What was given up and what stays out of scope.

   ## Agent details
   Related files, Sift decision/evidence IDs, and links.
   ```
   *(If replacing an older decision, keep the old file and mark its Status `Replaced` pointing to the new file—never delete history.)*
2. Add a 1-line link in `planning/Decisions.md` (and remove the resolved item from `planning/Open-Questions.md` and update `planning/Roadmap.md` / `planning/Home.md` **in the same commit** if the decision changes an active outcome).
3. If `sift = true`, record/link the Sift decision pointing to the vault note (Sift holds the binding human approval ruling; the vault note holds the full rationale).

## 4. Verify
Run `coop check --full` (or `python -m coop check --full`) and confirm `STATUS: PASS`.
