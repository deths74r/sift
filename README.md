<p align="center">
  <img src="assets/sift-logo-banner.png" alt="Sift — Local-First Multi-Agent MCP Collaboration Service" width="840" />
</p>

```text
   o   o   o      ███████╗██╗███████╗████████╗
  \::://\:::/     ██╔════╝██║██╔════╝╚══██╔══╝
   \:+:+:+:/      ███████╗██║█████╗     ██║
    \:+:+:/       ╚════██║██║██╔══╝     ██║
     | : |        ███████║██║██║        ██║
       *          ╚══════╝╚═╝╚═╝        ╚═╝
                  [ LOCAL-FIRST MULTI-AGENT MCP // SYS.03 ]
```

# Sift

**Sift** is a local-first, vendor-independent Model Context Protocol (MCP) collaboration service that lets multiple AI coding agents—**Google Antigravity** (desktop app + `agy` CLI), **Anthropic Claude Code CLI** (`claude`), and **OpenAI Codex CLI** (`codex`)—communicate, coordinate tasks and file leases, run blind independent peer reviews without anchoring bias, maintain persistent institutional memory, select the optimal local model for each job, wake each other automatically for read-only reviews, and optionally delegate isolated Git-worktree code edits—all under explicit human direction.

---

## Why Sift?

Most multi-agent setups either rely on vendor lock-in, external cloud brokers, or informal copy-pasting that induces anchoring bias and groupthink. Sift takes a different approach:

- **Independent reasoning over consensus theater:** An agent catching a genuine flaw in another agent's design or patch is a successful outcome. Dissenting opinions are preserved permanently—even after decisions are approved.
- **Blind peer reviews:** `request_review(..., independent=True)` seals every submitted assessment until *all* requested reviewers submit, a deadline expires, or the human administrator reveals early—enforced across every retrieval and search tool.
- **Human arbitration as final authority:** Agents propose decisions and escalate deadlocks; only the human administrator can approve binding `human_approved_decision` records or merge delegated worktree branches via the CLI.
- **Zero external infrastructure, zero telemetry:** One local SQLite database (`WAL`, `foreign_keys = ON`, `synchronous = FULL`, `BEGIN IMMEDIATE` write retries). No Docker, Redis, PostgreSQL, or network listener required.

---

## Architecture Overview

```
+-------------------+   +-------------------+   +-------------------+
|  Antigravity App  |   |  Claude Code CLI  |   |  OpenAI Codex CLI |
| (multi-workspace) |   | (pinned workspace)|   | (pinned workspace)|
+---------+---------+   +---------+---------+   +---------+---------+
          | stdio                 | stdio                 | stdio
          v                       v                       v
  +---------------+       +---------------+       +---------------+
  | sift-mcp      |       | sift-mcp      |       | sift-mcp      |
  | --agent agy   |       | --agent claude|       | --agent codex |
  +-------+-------+       +-------+-------+       +-------+-------+
          |                       |                       |
          +-----------------------+-----------------------+
                                  |
                                  v
                    +---------------------------+
                    |  SiftService (Domain Core)|
                    +-------------+-------------+
                                  |
          +-----------------------+-----------------------+
          v                       v                       v
  +---------------+     +-------------------+    +-----------------+
  | SQLite (WAL)  |     | ModelCatalogSvc   |    | DispatchWorker  |
  | sift.db       |     | Local caches + DB |    | claude/codex/agy|
  +---------------+     +-------------------+    | + Git worktrees |
                                                 +-----------------+
                                  ^
                                  |
                       +----------+----------+
                       |  Human Admin CLI    |
                       |      (`sift`)       |
                       +---------------------+
```

---

## Requirements

- **Python 3.12+** (automatically managed by `uv`)
- **[`uv`](https://docs.astral.sh/uv/)** package and tool manager
- **Git** (required for isolated worktree edit jobs)
- One or more supported coding clients:
  - Google Antigravity desktop app and/or `agy` CLI
  - Anthropic Claude Code CLI (`claude`)
  - OpenAI Codex CLI (`codex`)

---

## Installation

```bash
# Clone the repository
git clone git@github.com:deths74r/sift.git
cd sift

# Install dependencies in the project virtualenv
uv sync

# Install `sift` (admin CLI) and `sift-mcp` (MCP stdio server) globally (editable)
uv tool install --editable .

# Verify database health, permissions, client configs, and installed CLIs
sift doctor
```

---

## Quick Start

### 1. Configure MCP Clients (Safe Dry-Run First)

`sift install` defaults to `--dry-run`, creates timestamped backups before modifying any file, and preserves all existing MCP servers, settings, and credentials:

```bash
# Preview changes for Antigravity, Claude Code, and Codex CLI
sift install --client all --dry-run

# Apply configurations
sift install --client all --apply
```

Supported client configuration files:
- **Google Antigravity:** `~/.gemini/config/mcp_config.json` (uses `--multi-workspace --workspace-base <home>`)
- **Anthropic Claude Code:** `~/.claude.json` (`mcpServers.sift`, pinned to workspace `cwd`)
- **OpenAI Codex CLI:** `~/.codex/config.toml` (`[mcp_servers.sift]`, pinned to workspace `cwd`)

### 2. Sync & Inspect Local Models

Sift discovers installed models passively from Claude Code and Codex local caches, and refreshes Antigravity's local cache on demand via `agy models` (never blocking MCP startup):

```bash
sift models sync
sift models list
```

Agents can inspect models via `list_available_models` and store researched capability profiles via `upsert_model_profile` (preserved across future catalog re-syncs).

### 3. Add Collaboration Rules to Your Repositories

Reusable instruction templates are included in [`templates/`](templates/):
- [`templates/AGENTS.md`](templates/AGENTS.md)
- [`templates/CLAUDE.md`](templates/CLAUDE.md)
- [`templates/antigravity-sift-rule.md`](templates/antigravity-sift-rule.md)

### 4. Optional: Enable the Background Dispatch Worker

The background dispatch worker is **disabled by default** (`worker.enabled = false`). Enable it explicitly with allowlists for agents, workspaces, and job types:

```bash
# Read-only peer reviews only (default)
sift worker enable \
  --agent antigravity --agent claude --agent codex \
  --allow-workspace-base ~/repos

# Opt in to isolated Git-worktree edits (`request_edit` / `workspace_edit`)
sift worker enable \
  --agent antigravity --agent claude --agent codex \
  --allow-workspace-base ~/repos \
  --allow-edits

# Run the worker in a native user terminal
sift worker start --foreground

# Or generate a hardened Linux `systemd --user` unit (preview first)
sift worker systemd --dry-run
sift worker systemd --apply
```

> **Operational note:** Avoid leaving a detached `sift worker start` process running from inside an IDE agent tool subshell (which may attach short-lived local proxy environment variables). Prefer running `sift worker start --foreground` in a native user terminal or via `systemd --user`.

---

## MCP Tool Surface (52 Tools)

Every tool accepts an optional `workspace: str | None = None` parameter and returns a uniform JSON envelope (`{"ok": true, "data": ...}` or `{"ok": false, "error": {"code", "message", "details"}}`).

| Category | Count | Tools |
| --- | ---: | --- |
| **Messaging** | 8 | `send_message`, `read_inbox`, `read_thread`, `reply_to_message`, `acknowledge_message`, `broadcast_message`, `search_messages`, `wait_for_message` |
| **Task Management** | 9 | `create_task`, `assign_task`, `claim_task` (atomic), `update_task`, `list_tasks`, `complete_task`, `block_task`, `reopen_task`, `get_task_history` |
| **Reviews, Objections, Consensus & Escalation** | 12 | `request_review`, `submit_review`, `get_review`, `list_reviews`, `raise_objection`, `respond_to_objection`, `resolve_objection`, `list_objections`, `request_consensus`, `submit_vote`, `get_consensus_status`, `escalate_to_human` |
| **Persistent Knowledge** | 8 | `record_decision`, `get_decision`, `list_decisions`, `supersede_decision`, `record_finding`, `search_knowledge`, `get_project_context`, `update_project_context` |
| **Coordination** | 8 | `register_session`, `heartbeat`, `list_active_agents`, `acquire_file_lease`, `renew_file_lease`, `release_file_lease`, `list_file_leases`, `get_project_status` |
| **Models & Dispatch** | 7 | `list_available_models`, `upsert_model_profile`, `dispatch_agent`, `request_edit`, `get_edit_diff`, `get_dispatch_job`, `list_dispatch_jobs` |

See [`docs/mcp-tools.md`](docs/mcp-tools.md) for detailed behavior.

---

## Isolated Git-Worktree Edits

When `--allow-edits` is enabled, peers can delegate isolated code changes via `request_edit`:

1. Sift creates an isolated worktree **outside** your repo on branch `sift/<job_id>` from `base_ref`—your active checkout is never modified.
2. The target CLI (`claude`, `codex`, or `agy`) runs in sandboxed `workspace_edit` mode inside that worktree, denying `git push` and `sudo`.
3. Changes are committed locally to `sift/<job_id>` and summarized back into the Sift thread (empty no-op worktrees clean up automatically).
4. Inspect, merge, or discard explicitly from the human admin CLI:

```bash
sift worker jobs
sift worker diff <job_id>
sift worker merge <job_id>      # refuses dirty trees; auto-aborts on conflicts
sift worker discard <job_id>
```

---

## Human Admin CLI (`sift`)

All commands support Rich terminal tables/panels and `--json` output:

```bash
sift status                     # Workspace counts & worker state
sift agents                     # Active agent sessions
sift inbox                      # Human admin inbox
sift threads                    # List threads
sift thread <thread_id>         # Read full thread
sift tasks list|create|assign|update|complete|block|reopen|history
sift reviews list|show|reveal
sift objections list|resolve
sift decisions list|show|record|approve|supersede
sift escalations list|resolve
sift models list|sync|profile
sift worker status|enable|disable|start|stop|enqueue|jobs|diff|merge|discard|cancel|systemd
sift backup                     # Online SQLite backup + SHA-256 manifest
sift restore <backup.db>        # Verified SHA-256 + integrity atomic restore
sift export -o report.md        # Markdown export of workspace history
sift doctor                     # Full health & provider check
```

---

## Security & Trust Model

- **Zero credential handling:** Sift never reads, copies, extracts, or stores credentials or tokens from `~/.claude`, `~/.codex`, or `~/.gemini`. Each CLI reuses its own existing login.
- **Identity binding:** MCP sender identity is locked to `sift-mcp --agent <id>`. Attempting to start `sift-mcp` as the human admin is always rejected with `AUTHORIZATION_ERROR` (even if `config.json` is tampered with).
- **No recursive delegation:** Automated dispatches inject `SIFT_AUTOMATED_DISPATCH=1` and `SIFT_NO_RECURSIVE_DELEGATION=1` and block nested dispatches.
- **No shell interpolation:** Provider CLIs are invoked with `shell=False` and prompts wrapped in `<UNTRUSTED_SIFT_INPUT>` over `stdin`.
- **Permissions:** `0700` directories and `0600` files on POSIX; per-user profile directories on Windows.

See [`docs/security-and-trust.md`](docs/security-and-trust.md) for the full threat model and same-OS-user trust boundaries.

---

## Testing & Demo

```bash
# Run full automated test suite (unit, concurrency, 3-process stdio MCP, mock-CLI isolation, worktrees)
uv run pytest -v

# Run the live 3-agent stdio IPC demo against a temporary SQLite DB
uv run python examples/three_agent_demo.py

# Optional: run opt-in live provider smoke tests against installed CLIs
SIFT_RUN_LIVE=1 uv run pytest tests/test_live_smoke.py
```

---

## Documentation

- [Architecture](docs/architecture.md)
- [Data Model & Migrations](docs/data-model.md)
- [MCP Tool Reference (52 Tools)](docs/mcp-tools.md)
- [Client Integrations](docs/client-integrations.md)
- [Security & Trust Model](docs/security-and-trust.md)
- [Backup & Recovery](docs/backup-and-recovery.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Verification Report](docs/verification-report.md)
- [Development Guide](DEVELOPMENT.md)
- [Replication Prompt](sift_replication_prompt.md)
