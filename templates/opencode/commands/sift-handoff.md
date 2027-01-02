---
description: Wrap up a session using the unified coop-handoff plain-English workflow (Sift summary + needs_human + session-safe lease release)
---
Follow the **`coop-handoff`** workflow (with `workspace` set to the active git repository root):

1. Write a plain-English `summary` (no naked internal IDs: what changed for the user, what is proven vs. not verified, and any blocker) plus `needs_human` if anything waits on the human.
2. Populate `git_branch`, `git_commit_sha`, `files_touched`, `tests_run` (exact pass/fail/untested gaps), `blockers`, and `next_steps` in `create_handoff`.
3. Release **only** file leases acquired by **this session** (never blindly release every lease held by `opencode`), and acknowledge processed inbox messages.
4. Respect `.coop.toml`: if `sift = false`, write `planning/handoffs/<branch>.md` instead of calling Sift; if `sift = true` and Sift is unreachable, warn loudly instead of silently falling back.

Additional handoff notes: $ARGUMENTS
