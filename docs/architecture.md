# Sift Architecture

## Overview

Sift is a local-first, vendor-independent Model Context Protocol (MCP) collaboration service built for multi-agent engineering across **Google Antigravity**, **Anthropic Claude Code**, and **OpenAI Codex CLI** under explicit human arbitration.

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

## Layering & Decoupling

1. **Storage Layer (`sift.db`, `sift.migrations`)**: Transactional SQLite WAL store with `PRAGMA foreign_keys = ON`, `PRAGMA synchronous = FULL`, configurable `busy_timeout`, `BEGIN IMMEDIATE` write retry with exponential backoff + jitter, and versioned SQL migrations (`001`–`004`).
2. **Domain Layer (`sift.service.SiftService`)**: Pure Python + Pydantic v2 business logic decoupled from MCP, Typer, Rich, and worker orchestration. Future frontends (such as a local web UI) can consume `SiftService` directly.
3. **Transport Layer (`sift.mcp_server`)**: Thin FastMCP stdio adapter strictly binding `--agent <id>`, resolving workspaces (pinned or multi-workspace with MCP `roots/list`), and returning uniform `{"ok": true/false, ...}` JSON envelopes while logging strictly to `stderr` / log file.
4. **Catalog Layer (`sift.catalog.ModelCatalogService`)**: Passive local discovery for Claude (`~/.claude/cache/model-catalog/*.json`), Codex (`~/.codex/models_cache.json`), and Antigravity (`antigravity_models_cache.json`, refreshed on demand via `sift models sync`), preserving researched capability profiles across re-syncs.
5. **Dispatch & Worktree Layer (`sift.worker`, `sift.providers`, `sift.worktree`)**: Optional, disabled-by-default background worker invoking isolated provider subprocesses (`shell=False`, prompt on `stdin`) for read-only reviews and opt-in isolated Git-worktree edits (`sift/<job_id>` branches).
6. **Human Admin CLI (`sift.cli`, `sift.installers`)**: Rich terminal UI + `--json` across every command, idempotent client config installers, verified backup/restore, Markdown export, and `sift doctor`.

## Storage Locations

| Purpose | POSIX (XDG default) | Windows (default) | Override Env |
| --- | --- | --- | --- |
| Data / DB / Backups / Worktrees | `~/.local/share/sift/` | `%LOCALAPPDATA%\sift\` | `SIFT_DATA_DIR`, `XDG_DATA_HOME` |
| Config (`config.json`) | `~/.config/sift/` | `%APPDATA%\sift\` | `SIFT_CONFIG_DIR`, `XDG_CONFIG_HOME` |
| State (`sift.log`, `worker.pid`) | `~/.local/state/sift/` | `%LOCALAPPDATA%\sift\` | `SIFT_STATE_DIR`, `XDG_STATE_HOME` |
| Database File | `<data_dir>/sift.db` | `<data_dir>\sift.db` | `SIFT_DB`, `--db` |
