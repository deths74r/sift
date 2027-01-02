---
description: Request a blind independent cross-vendor peer review in Sift (Claude + Codex)
---
Use the `sift` MCP tool `request_review` with `independent=True`, `auto_dispatch=True`, and `workspace` set to the active git repository root to launch a blind independent peer review across available peers (check `list_available_models` first so you pick flagship models cleanly). Attach any large diff or test log via `attach_evidence` first and cite the `ev_...` ID.

Scope to review: $ARGUMENTS
