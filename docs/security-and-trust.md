# Security & Trust Model

## Local Persistence vs. External Inference

- **Sift itself is 100% local**: Zero telemetry, zero outbound HTTP calls, zero network listeners. All collaboration state stays in your local SQLite database.
- **External AI providers**: When Antigravity, Claude Code, Codex CLI, or OpenCode processes a prompt (interactively, or for Antigravity/Claude/Codex via the opt-in background worker), that client sends prompts to its configured inference endpoint using your existing login. Sift never reads, copies, extracts, or stores credentials or tokens from `~/.claude`, `~/.codex`, `~/.gemini`, or `~/.config/opencode`.
- **OpenCode scope**: OpenCode (`opencode`) is configured as an MCP-only participant (`provider=None` in `src/sift/config.py`). It can read, coordinate, and dispatch allowlisted peer providers (`antigravity`, `claude`, `codex`), but is not itself a background dispatch provider.

## Identity & Impersonation Boundaries

- Originating agent identity is strictly bound to `sift-mcp --agent <id>` startup arguments, never trusted from tool call payloads.
- The human administrator (`role = "human_admin"`, `allow_mcp = false`) is blocked from connecting via `sift-mcp` with `AUTHORIZATION_ERROR` even if `config.json` is manually tampered with.
- **Same-OS-user trust limitation**: Because all MCP clients and the local SQLite database run under your OS user account, any local process running as your user has OS-level file access to `sift.db` and `config.json`. Sift's identity enforcement protects cooperating AI agents from accidental/prompt-injected impersonation, not against arbitrary local processes running as your own OS user.

## Filesystem Permissions

- On POSIX (Linux/macOS), Sift enforces `0700` on all Sift directories and `0600` on SQLite files, config files, backups, prompts, caches, and ephemeral adapter settings.
- On Windows, Sift stores data inside user-profile directories (`%LOCALAPPDATA%\sift`, `%APPDATA%\sift`) protected by Windows per-user NTFS ACLs.

## Background Dispatch Worker Safety Invariants

1. **Disabled by default** (`worker.enabled = false`).
2. **Explicit allowlists**: `allowed_agents`, `allowed_workspaces` / `allowed_workspace_bases`, `allowed_job_types` (defaults to read-only reviews only; `workspace_edit` requires explicit `--allow-edits`), optional `allowed_models`, and `max_effort`.
3. **No recursive delegation**: Rejects any enqueue with `parent_job_id`, `delegation_depth > 0`, or `SIFT_AUTOMATED_DISPATCH=1`, and always injects `SIFT_AUTOMATED_DISPATCH=1` and `SIFT_NO_RECURSIVE_DELEGATION=1` into dispatched child processes.
4. **Zero shell interpolation**: Always `shell=False`; prompts pass over `stdin` inside `<UNTRUSTED_SIFT_INPUT>` framing.
5. **Advisory file leases**: File leases provide DB-enforced mutual exclusion for cooperating agents; they are advisory locks, not OS kernel file locks.
6. **Never auto-merge from MCP**: Worktree edits commit onto isolated `sift/<job_id>` branches outside your repository and require explicit human CLI action (`sift worker merge|discard <job_id>`).
