---
description: Ask another frontier vendor (Claude Code, Codex, or Antigravity) for a read-only Sift second opinion via consult_peer
---
Use the `sift` MCP tool `consult_peer` (with `workspace` set to the active git repository root and `wait_seconds=90`) to get a strictly read-only cross-vendor second opinion on the topic below. Include relevant file paths in `context_files` and any key background or measurements in `context`. If the job is still running after 90s, share the `job_id` clearly and check `get_dispatch_job(job_id=..., wait_seconds=60)` once before reporting back.

Topic / question: $ARGUMENTS
