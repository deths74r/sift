# Sift Verification Report

- **Date (UTC):** `2026-12-31`
- **Host OS:** Windows 11 (`Microsoft Windows NT 10.0.22621.0`)
- **Python / Toolchain:** CPython `3.12.16` managed via `uv 0.14.0`, `git 2.56.1`
- **Installed CLIs Verified:**
  - Google Antigravity CLI `agy 1.6.6`
  - Anthropic Claude Code CLI `claude 2.1.356`
  - OpenAI Codex CLI `codex-cli 0.180.0`

## Automated Test Suite (`uv run pytest -v`)

**Result:** `28 passed, 3 skipped` (the 3 skipped tests are opt-in live provider tests gated by `SIFT_RUN_LIVE=1`), `0 failed`, `0 warnings` in `30.12s`.

| Test Module | Scenarios Covered | Result |
| --- | --- | --- |
| `tests/test_mcp_multiprocess.py` | 3 independent `sift-mcp` stdio processes (`antigravity`, `claude`, `codex`), 52 tools verified, IPC message -> reply -> blind review -> objection -> evidence response -> human escalation -> human CLI decision approval -> retrieval by all 3 agents -> process restart persistence | PASS |
| `tests/test_service_core.py` | Idempotent message deduplication, read vs. explicit acknowledge semantics, concurrent atomic `claim_task` race (1 winner / 1 `TASK_CLAIM_CONFLICT`), file lease conflict + path-traversal rejection + TTL expiration & stale recovery, blind review sealing across `get_review`/`read_thread`/`search_messages`/`read_inbox`, deadline auto-reveal + human early reveal, append-only decision supersession, epistemic findings | PASS |
| `tests/test_workspace_and_auth.py` | Pinned workspace isolation (`WORKSPACE_ISOLATION_ERROR`), multi-workspace containment (`--workspace-base`), MCP `roots/list` workspace resolution & DB isolation, rejection of human-admin MCP impersonation even when `config.json` is tampered, zero bytes on `stdout` | PASS |
| `tests/test_catalog.py` | Antigravity tab-separated & multi-space TTY parsing, Claude/Codex/Antigravity local discovery, researched profile preservation across re-sync, alias resolution & automatic effort inference (`gemini-4-hydrogen-low`), flag-injection blocking, `allowed_models` & `max_effort` enforcement | PASS |
| `tests/test_providers_and_worker.py` | Mock-CLI isolation across all 3 providers (`claude`, `codex`, `agy`) in both `read_only` and `workspace_edit` modes (zero shell interpolation, prompt on stdin inside `<UNTRUSTED_SIFT_INPUT>`, exact sandbox/deny settings), worker crash recovery (`completed` reconciliation, `ambiguous_review_required`, pre-subprocess requeue), discussion round limit + parallel blind-review round counting + recursive delegation guard | PASS |
| `tests/test_worktree_edits.py` | Isolated Git-worktree edit lifecycle: rejected before `--allow-edits`, rejected on non-git dirs, isolated edit leaves active checkout untouched, `get_edit_diff` returns branch/commit/patch, `merge` refuses dirty trees and cleanly aborts merge conflicts leaving zero conflict markers, clean merge updates main & cleans up worktree/branch, `discard` removes worktree/branch, empty no-op worktree auto-cleans | PASS |
| `tests/test_cli_backup_install.py` | Online SQLite backup with SHA-256 manifest, tampered checksum detection, verified atomic restore, idempotent client installers (`--dry-run` / `--apply` / `uninstall`, including Claude Desktop MSIX and Windows TOML backslash re-upsert), `systemd` + Windows Task Scheduler launcher generation, `sift inbox-brief`, Claude Code `SessionStart`/`UserPromptSubmit` hook installer, desktop notification formatting/suppression, CLI `--json`, and Markdown export | PASS |
| `tests/test_cross_os_sync.py` | Cross-OS portable Git workspace IDs (normalized SSH/HTTPS remotes, root commit fallback, monorepo subpaths, `.sift-workspace` override), seamless legacy path-ID migration, full dual-boot Windows <-> Fedora private Git sync round-trip (`init`, `status`, `push --if-changed`, `pull --if-newer`, push/pull conflict guards, pre-pull safety backups), CLI `--json` sync commands, and Linux/Windows auto-sync hook generation | PASS |
| `tests/test_live_smoke.py` | Opt-in live read-only provider smoke tests (`SIFT_RUN_LIVE=1`) across `claude`, `codex`, and `agy` | PASS (`3 passed in 23.76s` under `SIFT_RUN_LIVE=1`; skipped by default) |

## Live End-to-End Model Routing & Isolated Worktree Edit Verification

- Verified `SIFT_RUN_LIVE=1 uv run pytest tests/test_live_smoke.py -v`: **3/3 passed** across real `claude 2.1.356`, `codex-cli 0.180.0` (with Windows sandbox preserved under `--ignore-user-config`), and `agy 1.6.6` (nested `result` NDJSON envelope).
- Verified live isolated Git-worktree edit (`request_edit` -> `DispatchWorker.run_once()` -> `get_edit_diff` -> `merge_edit_job`) in a temporary Git repo: `antigravity` dispatched `target_agent="claude"`, `model="fable"`, `effort="low"` (resolved to `claude-fable-5-2`), edited `hello.py` in an isolated `sift/<job_id>` worktree while leaving `main` untouched, returned the unified diff, merged cleanly, and removed the temporary worktree and branch.
- Verified live cross-OS private Git sync (`sift sync`) auto-pushing debounced updates after MCP writes (`State: in_sync`, Generation `3` with all 19 local main model capability profiles).
- Verified live Windows Task Scheduler logon worker (`sift worker windows-task --apply --start`), native Windows 11 Toast notifications (`toast_ok: True`), and Claude Code `SessionStart` + `UserPromptSubmit` check-in hooks (`sift install-hooks --client claude --apply`).

## End-to-End 3-Agent Stdio Demo (`uv run python examples/three_agent_demo.py`)

Verified live execution of 3 concurrent `sift-mcp` stdio processes (`antigravity`, `claude`, `codex`) communicating over a shared temporary SQLite WAL database, completing a blind review, raising/responding to an objection, escalating to human admin (`<human-admin>`), approving a binding `human_approved_decision`, and verifying retrieval across all three agents.

## Rename Hygiene Verification

Scanned all source files, SQL migrations, tests, docs, templates, examples, and config files (`src/`, `tests/`, `docs/`, `templates/`, `examples/`, `README.md`, `DEVELOPMENT.md`, `pyproject.toml`) for any leftover `quorum` references: **0 matches**.
