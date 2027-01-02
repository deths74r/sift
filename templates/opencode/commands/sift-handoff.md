---
description: Create a structured Sift handoff packet, acknowledge processed messages, and release file leases
---
Inspect the current git branch, latest commit SHA, modified files, and test status, then call the `sift` MCP tool `create_handoff` (with `workspace` set to the active git repository root) to leave a complete structured handoff packet for the next session or OS boot. Also check and release any active file leases held by `opencode` via `list_file_leases` / `release_file_lease`, and acknowledge processed inbox messages.

Additional handoff notes: $ARGUMENTS
