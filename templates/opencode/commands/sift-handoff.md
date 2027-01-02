---
description: Create a plain-English Sift handoff packet, acknowledge processed messages, and release only this session's file leases
---
Wrap up cleanly using the `sift` MCP tool `create_handoff` (with `workspace` set to the active git repository root):

- **`summary` (plain English first, no naked internal IDs):** 1–2 sentences explaining what changed for the user, what is proven vs. not yet verified, and any real blocker.
- **`needs_human`:** One concrete decision or action needed from the human (or omit / `"Nothing"` if none).
- **Technical details:** Inspect and populate `git_branch`, `git_commit_sha`, `files_touched`, `tests_run` (exact pass/fail/untested gaps), `blockers`, and `next_steps`. Note that `supersede_previous` is scoped to the same branch and target, so parallel branches keep their own open handoffs.

After creating the handoff:
- Release **only** the file leases acquired by **this session** (never blindly release every lease owned by `opencode`, because another concurrent OpenCode session may hold active leases).
- Acknowledge processed inbox messages addressed to this work.

Additional handoff notes: $ARGUMENTS
