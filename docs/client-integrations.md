# Client Integrations

Sift prefers the globally installed `sift-mcp` executable (`uv tool install --editable <repo>`).

## Preview & Apply with `sift install`

Always preview first (dry-run is the default):

```bash
sift install --client all --dry-run
sift install --client all --apply
```

`sift install` creates a timestamped backup (`*.sift-backup.<timestamp>`) before modifying any file and strictly preserves all existing MCP servers, settings, and credentials.

## Client Config Locations

| Client | Config File | Workspace Mode |
| --- | --- | --- |
| **Google Antigravity (Desktop + `agy` CLI)** | `~/.gemini/config/mcp_config.json` | `--agent antigravity --multi-workspace --workspace-base <home>` |
| **Anthropic Claude Code CLI** | `~/.claude.json` (`mcpServers.sift`) | `--agent claude` (pinned to repo `cwd`) |
| **Claude Desktop** | Windows MSIX `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\claude_desktop_config.json`, `%APPDATA%\Claude\`, macOS `~/Library/Application Support/Claude/`, Linux `~/.config/Claude/` | `--agent claude --multi-workspace --workspace-base <home>` |
| **OpenAI Codex CLI + ChatGPT/Codex Desktop** | `~/.codex/config.toml` (`[mcp_servers.sift]`, with `default_tools_approval_mode = "approve"`) | `--agent codex` (pinned to repo `cwd`) |
| **OpenCode CLI + OpenCode Desktop** | `~/.config/opencode/opencode.json` (or `$XDG_CONFIG_HOME/opencode/opencode.json`, `mcp.servers.sift` in native OpenCode V2 schema; plain JSON only — `opencode.jsonc` with comments is not currently supported) | `--agent opencode --multi-workspace --workspace-base <home>` |

### OpenCode CLI & Desktop Tooling

`sift install --client opencode --apply` configures the global `mcp.servers.sift` server entry (shared by both OpenCode CLI and OpenCode Desktop via the local background service) and ensures `opencode` is registered as an authorized MCP-only participant (`provider=None`) in `~/.config/sift/config.json`. It reads and writes plain JSON (`opencode.json`); if you use `opencode.jsonc` with comments or trailing commas, configure `mcp.servers.sift` manually.

Running `./scripts/install.sh` (Linux/macOS) or `.\scripts\install.ps1` (Windows) also installs the global OpenCode collaboration templates into `~/.config/opencode/`:
- `templates/opencode/AGENTS.md` -> `~/.config/opencode/AGENTS.md` (upserted cleanly between `<!-- sift:start -->` and `<!-- sift:end -->` markers)
- `templates/opencode/skills/sift/SKILL.md` -> `~/.config/opencode/skills/sift/SKILL.md`
- `templates/opencode/commands/sift-*.md` -> `~/.config/opencode/commands/` (`/sift-brief`, `/sift-consult`, `/sift-review`, `/sift-handoff`)

### Codex / ChatGPT Desktop Tool Approvals

`sift install --client codex --apply` sets `default_tools_approval_mode = "approve"` under `[mcp_servers.sift]` so Codex and ChatGPT Desktop do not prompt on every local Sift tool call. If you want interactive confirmation specifically for background dispatch tools, add per-tool overrides to `~/.codex/config.toml`:

```toml
[mcp_servers.sift.tools.dispatch_agent]
approval_mode = "prompt"

[mcp_servers.sift.tools.request_edit]
approval_mode = "prompt"
```

## Verified Provider Dispatch Flags

### Claude Code (`claude` 2.1.x)
- **Read-only**: `claude -p --restricted --strict-mcp-config --mcp-config <empty.json> --permission-mode dontAsk --permission-prompts none --tools Read,Glob,Grep --disable-slash-commands --no-session-persistence --output-format json` (prompt on `stdin`).
- **Worktree edit**: Adds ephemeral `--settings <sandbox.json>` (`sandbox.enabled=true`, `autoAllowBashIfSandboxed=true`, `allowUnsandboxedCommands=false`, denying `Bash(git push*)` and `Bash(sudo*)`) with `--permission-mode acceptEdits --tools Read,Glob,Grep,Edit,Write,Bash --allowedTools Read,Glob,Grep,Edit,Write,Bash`.

### OpenAI Codex CLI (`codex` 0.180.x)
- **Read-only**: `codex exec --sandbox read-only -c approval_policy="never" --ignore-user-config --ignore-rules --ephemeral --no-read-memories --no-subagents --web-search disabled --skip-git-repo-check -C <dir> -o <out.txt> -` (prompt on `stdin`).
- **Worktree edit**: Same flags with `--sandbox workspace-write`.

### Google Antigravity CLI (`agy` 1.6.x)
- **Read-only**: `agy --no-server --sandbox --disable-slash-commands --settings <ro.json> --input-format stream-json --output-format stream-json`, sending `{"event": "user", "message": {"content": prompt}}\n` on `stdin`.
- **Worktree edit**: Same flags with ephemeral `accept-edits` + `proceed-in-sandbox` settings scoped to `<worktree>` and denying `mcp(*)`, `read_url(*)`, `execute_url(*)`, `command(git push)`, and `command(sudo)`.

## Instruction Templates & Auto-Check Hooks

Copy the user-facing templates from `templates/` into your target repositories (note that Sift's own repo-root `AGENTS.md` governs developing Sift itself):
- `templates/AGENTS.md` -> `<repo>/AGENTS.md`
- `templates/CLAUDE.md` -> `<repo>/CLAUDE.md`
- `templates/antigravity-sift-rule.md` -> `<repo>/.agents/rules/sift.md`

For Claude Code, you can also install automatic `SessionStart` and `UserPromptSubmit` check-in hooks (`sift inbox-brief --agent claude --quiet-if-empty`) so completed Sift jobs and unread messages surface automatically without polling:

```bash
sift install-hooks --client claude --dry-run
sift install-hooks --client claude --apply
```
