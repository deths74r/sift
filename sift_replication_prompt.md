# Project: sift

> **Already built Sift on another OS or machine?** Do **not** re-run this prompt on your second machine—regenerating the codebase from scratch can introduce subtle schema, migration, or `workspace_id` differences that break `sift sync`. Instead, clone your **private** `sift-state` sync repo and run `./bootstrap.sh` (Linux/macOS) or `.\bootstrap.ps1` (Windows)—or clone your existing `sift` repo and run `./scripts/install.sh` / `.\scripts\install.ps1`—so every OS runs the exact same pinned build.

Build a production-quality, local-first, vendor-independent Model Context Protocol (MCP) collaboration service called **`sift`** that enables multiple AI coding agents—**Google Antigravity** (desktop app + `agy` CLI), **Anthropic Claude Code CLI** (`claude`), and **OpenAI Codex CLI** (`codex`)—to communicate, coordinate development, independently review each other's work without anchoring bias, maintain persistent institutional memory, select the optimal local model for each job, wake each other automatically for read-only reviews, and optionally delegate isolated Git-worktree code edits with sandboxed test execution—all under human direction.

Build the complete working application. You are responsible for architecture, implementation, database migrations, automated tests, documentation, local client integrations, and end-to-end verification.

---

## 1. Environment Inspection & Portability

Before making implementation decisions, inspect my local machine to determine:

- Operating system (Linux, macOS, or Windows), shell, username (use my actual username or `<admin-id>` as the human administrator identity—never hardcode someone else's name or home directory)
- Installed Python version (`>=3.12`), `uv`, `git`, and service/scheduler manager (`systemd --user` on Linux, `launchd` on macOS, or Task Scheduler on Windows)
- Installed coding CLIs and desktop apps, versions, binary paths, MCP config locations, and local model catalog locations:
  - Google Antigravity desktop app and/or Antigravity CLI (`agy`)
  - Anthropic Claude Desktop and Claude Code CLI (`claude`)
  - OpenAI ChatGPT/Codex desktop app and Codex CLI (`codex`)

Consult current official documentation for each installed client and CLI before finalizing flags and config formats.

- Reuse the existing authentication mechanisms already configured in each CLI.
- Never extract, read, copy, or store credentials/tokens from `~/.claude`, `~/.codex`, or `~/.gemini`.
- Never introduce extra API key dependencies or assume automated invocations are covered by subscriptions.
- If `agy` is not installed yet, ask before installing it via the official installer (`curl -fsSL https://antigravity.google/cli/install.sh | bash` on macOS/Linux, or `winget` on Windows) or leave the `antigravity` auto-dispatch adapter disabled until installed.
- The Sift service itself must operate strictly locally with zero telemetry and zero outbound network calls (the only opt-in network actions are user-initiated/configured `sift sync` Git push/pull to the user's own private Git repository and on-demand `sift models sync` calling `agy models`).

---

## 2. Design Philosophy

Create a collaborative engineering environment where multiple independent AI agents work together as peers under human arbitration:

- Independent reasoning and technical disagreement
- Evidence-based decision making (file/line refs, reproduction steps, test output)
- Blind peer review that minimizes anchoring bias and groupthink
- Persistent, append-only project knowledge and architectural decisions
- Asynchronous communication with explicit read vs. acknowledge semantics
- Atomic task ownership and advisory file leases
- Explicit human arbitration as the final authority
- Reproducible development history

Do not design a system that rewards agreement. An agent finding a genuine flaw in another agent's design or patch is a successful outcome. Preserve dissenting opinions even after decisions are made. Treat no agent or model as inherently more authoritative because of its vendor or role.

---

## 3. Architecture & Storage

Create a standalone repository named **`sift`** with two installed Python console entry points (`sift` for the human admin CLI and `sift-mcp` for the stdio MCP server, installable globally via `uv tool install --editable <repo>`) plus an optional native Rust + GPUI read-only desktop monitor (`watch-gui/` -> `sift-watch`, detailed in Section 8b).

### Preferred Stack

- Python 3.12+
- Official MCP Python SDK (`mcp` 2.x `MCPServer` from `mcp.server.mcpserver`, with graceful fallback to `FastMCP` from `mcp.server.fastmcp` on `mcp<2`)
- SQLite (stdlib `sqlite3`)
- Pydantic v2
- Typer + Rich for the CLI
- pytest + pytest-asyncio
- `uv` for dependency management (`pyproject.toml`, `uv.lock`, `.python-version`)

Keep dependencies minimal. Strictly decouple core domain logic (`SiftService`) from the MCP stdio transport, the CLI, and the background dispatch worker so a local web UI or other frontends can be added later without rewriting business logic.

### Storage & Concurrency Requirements

Each MCP client launches its own lightweight `sift-mcp` stdio server process. All processes share one persistent local SQLite database outside individual git repositories:

- Cross-platform storage locations (honoring `SIFT_DATA_DIR`, `SIFT_CONFIG_DIR`, `SIFT_STATE_DIR`, `SIFT_DB`, `XDG_*_HOME`, and scoping `data_dir`/`state_dir` cleanly when `--db` is overridden):
  - POSIX (XDG): `~/.local/share/sift/` (`sift.db`, `backups/`, `dispatch_prompts/`, `worktrees/`, `sync_repo/`), `~/.config/sift/config.json`, `~/.local/state/sift/` (`sift.log`, `worker.pid`, `sync_state.json`)
  - Windows: `%LOCALAPPDATA%\sift\` (data & state) and `%APPDATA%\sift\` (config)
- Restrictive permissions enforced everywhere: `0700` directories and `0600` files on POSIX (per-user profile NTFS ACLs on Windows), with jittered `PermissionError` retry on atomic `os.replace` writes for Windows multi-process concurrency
- SQLite `PRAGMA busy_timeout` (default `5000ms`, always set **before** `PRAGMA journal_mode = WAL` with retry so concurrent cold-start processes never fail with `database is locked`), `PRAGMA journal_mode = WAL`, `PRAGMA foreign_keys = ON`, `PRAGMA synchronous = FULL`, and transactional `BEGIN IMMEDIATE` writes with jittered retry on lock contention
- Versioned, transactional SQL schema migrations (`001_initial.sql` through `007_verification_and_temporal_views.sql`, tracking `schema_migrations`, `PRAGMA user_version`, per-workspace `workspace_settings`, proof/assurance columns, and read-time temporal SQL views `v_workspace_activity`, `v_task_temporal`, and `v_thread_temporal`)
- Online SQLite backup with SHA-256 manifest + verified atomic restore
- Structured JSON logging strictly to `stderr` and/or log files — **never** write non-JSON-RPC output to `stdout` in `sift-mcp`
- No Docker, Redis, PostgreSQL, cloud infrastructure, or network listener required

### Workspace Isolation & Multi-Workspace Mode

Support two explicit workspace modes in `sift-mcp`:

1. **Pinned mode (default)** (`--workspace <dir>` or process `cwd`): locked strictly to one canonical resolved workspace root (ideal for per-repo CLI clients like Claude Code and Codex CLI). Passing any other workspace path raises `WORKSPACE_ISOLATION_ERROR`.
2. **Multi-workspace mode** (`--multi-workspace --workspace-base <base_dir>`): intended for global desktop MCP clients (such as Google Antigravity) that launch a single MCP server process from `$HOME` across multiple open repositories. Resolve workspace per tool call from (1) explicit `workspace` argument, (2) MCP `roots/list` if supported by the client, or (3) startup default, while strictly enforcing directory containment inside `--workspace-base` and maintaining separate per-workspace sessions and isolated DB records.

Every MCP tool accepts an optional `workspace: str | None = None` parameter.

### Cross-OS Portable Workspace Identity & Private Git Sync (`sift sync`)

Support dual-boot and multi-machine workflows (e.g., Windows 11 + Linux/Fedora or macOS) seamlessly:

- **Portable `workspace_id`**: Derive `workspace_id` deterministically across operating systems using: (1) optional `.sift-workspace` override file in the workspace root, (2) normalized Git `origin` remote URL (treating SSH and HTTPS variants identically) or fallback to the repo's initial root commit SHA (`git rev-list --max-parents=0 --all`) plus relative POSIX subpath for monorepo subdirectories, or (3) canonical local path for non-Git directories. Automatically migrate any legacy path-hashed workspace row to the portable ID in `ensure_workspace` without data loss.
- **Private Git Sync (`sift sync`)**: Sync Sift's local SQLite state across OS boots/machines through a user-owned private Git repository (`<data_dir>/sync_repo/`), keeping OS-specific files (`config.json`, `worker.pid`, `sift.log`, `worktrees/`, `antigravity_models_cache.json`) strictly local per OS:
  - Always checkpoint WAL (`PRAGMA wal_checkpoint(TRUNCATE)`) and export a clean single-file SQLite snapshot (`sift_latest.db`, `journal_mode = DELETE`, zero `-wal`/`-shm` files committed) alongside a SHA-256 + `sync_generation` manifest (`sift_latest.db.manifest.json`).
  - Enforce generation/SHA conflict guards so neither OS silently overwrites newer remote commits or unsynced local changes (requiring explicit `--force`, with an automatic local `pre-sync-pull` backup before restoring).
  - Support idempotent `--if-changed` (push) and `--if-newer` (pull) flags, opt-in non-blocking debounced auto-push after durable local writes (`sync.auto_push`, default 5s quiet window, serialized via cross-process lockfile and skipping noisy heartbeats/reads so MCP calls stay zero-latency and offline-safe), `sift sync hooks [--dry-run | --apply]` generating Linux `systemd --user` login-pull / shutdown-push units and Windows PowerShell/Task Scheduler scripts, and `sift sync bootstrap [--dry-run | --apply]` generating personal `bootstrap.sh` (LF, executable `100755`) and `bootstrap.ps1` scripts directly inside the user's **private** `sift-state` repo (pinned to the user's exact `sift` repo URL + commit SHA and personal sync/worker flags, preserved untouched across all subsequent `sift sync push` / `pull` runs so personal setup never enters any public `sift` repo).

---

## 4. Agent Identities & Trust Model

- Default participants: `antigravity`, `claude`, `codex`, and `<human-admin>` (configurable and extensible in `config.json`).
- Bind originating agent identity strictly to `sift-mcp --agent <id>` startup arguments rather than accepting arbitrary sender identities in tool calls.
- Support multiple concurrent sessions per agent, distinguishing agent identity, session identity, workspace ID, and project name.
- `<human-admin>` is the human administrator and final decision maker (`role = "human_admin"`, `allow_mcp = false`). Reject any attempt to launch `sift-mcp --agent <human-admin>` with `AUTHORIZATION_ERROR` (even if config is tampered with).
- Clearly document same-OS-user trust limitations and clearly distinguish local message persistence from external cloud AI inference when providers process prompts.

---

## 5. Complete MCP Tool Surface (60 Tools)

Implement all MCP tools with Pydantic-validated inputs, clear descriptions, accurate MCP `ToolAnnotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint` — marking read-only tools `readOnlyHint=true, destructiveHint=false, openWorldHint=false`, local DB writes `destructiveHint=false, openWorldHint=false`, and external dispatch tools `openWorldHint=true` so clients like Codex/ChatGPT Desktop and Claude don't treat local Sift tools as destructive/external), consistent JSON envelopes (`{"ok": true, "data": ...}` with optional contextual `peer_consultation_hint` / `{"ok": false, "error": {"code", "message", "details"}}` with recursive Pydantic-to-JSON serialization), predictable domain error codes, and pagination where applicable.

### Messaging (8)
- `send_message`, `read_inbox`, `read_thread`, `reply_to_message`, `acknowledge_message`, `broadcast_message`, `search_messages`, `wait_for_message`
- Support direct/group messages, threads, priorities, read vs. explicit acknowledgment status (reading never acknowledges or deletes), UTC ISO-8601 timestamps, correlation IDs, idempotency keys (duplicate submission returns the single logical message), bounded timeout waiting, and references to files, commits, issues, and tasks.

### Task Management (9)
- `create_task`, `assign_task`, `claim_task`, `update_task`, `list_tasks`, `complete_task`, `block_task`, `reopen_task`, `get_task_history`
- Support dependencies, acceptance criteria, priorities, explicit ownership, proof epochs, and complete audit history.
- `claim_task` must be **atomic** in SQLite (`BEGIN IMMEDIATE`): two concurrent agents attempting to claim the same task must never both succeed.
- **Truthful completion & temporal orientation**: `update_task` cannot jump into `completed`/`blocked`/`reopened` or mutate terminal tasks, and materially editing scope bumps `proof_epoch` and wipes stale proof; `resolve_objection` restricts resolution to `raised_by` or `human_admin`; `complete_task` hard-blocks on unresolved contradictions (open objections, failed checks, or `request_changes` reviews in the current `proof_epoch`), labels self-closed work `claimed`, and supports `verify=True` (enqueuing a worker `workspace_verify` job using a human-configured trusted command from `sift workspace set-verify-command` that atomically marks `verified@<sha>` only if HEAD stays clean before and after the run). `reopen_task` bumps `proof_epoch` and clears old proof. Read-time SQL views (`v_workspace_activity`, `v_task_temporal`, `v_thread_temporal`) power `get_briefing` (`other_agents_tasks`, `recently_completed_tasks` with `in_current_head`, `stale_tasks`, `workspace_pulse`) and `sift-watch` without background sweeper writes.

### Engineering Review, Objections, Consensus & Escalation (12)
- `request_review`, `submit_review`, `get_review`, `list_reviews`
- `raise_objection`, `respond_to_objection`, `resolve_objection`, `list_objections`
- `request_consensus`, `submit_vote`, `get_consensus_status`
- `escalate_to_human`
- Reviews support verdict, severity, supporting evidence, file/line references, reproduction steps, alternative implementations, confidence, and unresolved concerns. Preserve dissenting opinions permanently.
- **Blind Independent Review Protocol**: When `request_review(..., independent=true)` is used:
  1. Reviewers receive the identical problem statement.
  2. Submitted assessments remain sealed (`visibility_state = 'sealed'`) until **all** requested reviewers submit, a `reveal_deadline` expires, or the human admin reveals early.
  3. Prevent premature disclosure across **all** MCP retrieval tools (`get_review`, `read_thread`, `search_messages`, etc.) while sealed.
  4. Once revealed, compute a deterministic **Disagreement Digest** (attached to `get_review` / `sift reviews show` and posted as an idempotent `review_digest` thread message — strictly `None` while sealed so zero data leaks): verdict agreement vs. `split_verdict`, reviewer matrix, convergent file hotspots flagged independently by 2+ reviewers vs. solo catches, highest severity & confidence spread, and rolled-up `unresolved_concerns` + `alternative_implementations`. Fire a best-effort desktop notification on `split_verdict` or `critical`/`blocker` severity (without auto-creating human escalations, keeping `escalate_to_human` explicit and high-signal).
- `request_review` also supports optional `auto_dispatch: bool = False` and per-agent `model_selections: dict[str, dict[str, str]]` (e.g. `{"claude": {"model": "...", "effort": "...", "rationale": "..."}}`) to automatically enqueue background review jobs for allowlisted peer reviewers (skipping self).

### Persistent Knowledge & Reusable Evidence (11)
- `record_decision`, `get_decision`, `list_decisions`, `supersede_decision`
- `record_finding`, `search_knowledge`
- `get_project_context`, `update_project_context`
- `attach_evidence`, `get_evidence`, `list_evidence` (reusable text evidence snippets `ev_...` in SQLite for `log` | `stack_trace` | `diff` | `benchmark` | `test_output` | `command_output` | `code_excerpt` | `note`; 128 KiB UTF-8 cap, CRLF/LF normalized SHA-256 deduplication per workspace, auto-tagged with `source_os` + `machine_label` so `sift sync` carries them seamlessly across OSes, and line-windowed + substring-filtered reads via `get_evidence(id, start_line, max_lines, query)` so agents never dump huge logs into context)
- Decisions capture rationale, alternatives, tradeoffs, evidence, participants, dissenting opinions, and date; never silently overwrite historical decisions (append-only supersession). Only the human admin approves binding `human_approved_decision` records via CLI.
- Findings explicitly distinguish `observation`, `verified_fact`, `assumption`, and `hypothesis`.

### Coordination, Briefings & Structured Handoffs (12)
- `register_session`, `heartbeat`, `list_active_agents`
- `acquire_file_lease`, `renew_file_lease`, `release_file_lease`, `list_file_leases`
- `get_project_status`
- `get_briefing` (one-call orientation returning project context, latest open handoff, unacknowledged inbox messages honoring sealed-review rules, assigned/open tasks, approved decisions, pending reviews, active file leases, notable dispatch jobs, and a live `peer_consultation` block listing ready cross-vendor flagship models/efforts and triggers)
- `create_handoff`, `get_latest_handoff`, `list_handoffs` (structured cross-agent & cross-OS handoff packets auto-capturing Git branch/commit, OS/machine label, files touched, test results, blockers, next steps, recommended model/effort, automatic supersession, optional inbox notification, and `mark_picked_up=True` pickup)
- File leases use DB-enforced mutual exclusion for active leases, TTL expiration, ownership checks, path-traversal rejection, and stale lease recovery. Document clearly that they are advisory locks for cooperating agents.

### Model Discovery, Capability Profiling, Second Opinions & Automated Dispatch (8)
- `consult_peer` (1-call, strictly read-only cross-vendor second opinion: takes `question`, optional `context`, `target_agent`, `model`, `effort`, `context_files`, `evidence_ids`, `thread_id`, `task_id`, `wait_seconds=90`, and optional `human_approved_override: bool = False` + `override_reason`. Auto-routes to a **different vendor's** highest-ranked flagship model at `high` effort—respecting `worker.allowed_agents`, `worker.allowed_models`, and `worker.max_effort`—or infers `target_agent` if only `model` is passed; creates a dedicated `Second Opinion: ...` thread scoped to its own round counter while still linking `task_id`, attaches compact excerpts of cited `evidence_ids`, enforces recursion/rate/round limits, waits inline up to `wait_seconds`, and returns the peer's full `response` directly in one tool call)
- `list_available_models` (returns locally installed models across `antigravity`, `claude`, `codex`, stored capability profiles, `unprofiled_main_models`, provider adapter probe status, and live worker status/allowlists)
- `upsert_model_profile` (persists researched summary, strengths, weaknesses, recommended tasks, speed/cost tiers, effort-by-task guidance, and source URLs into SQLite)
- `dispatch_agent` (supports `target_agent` in `antigravity | claude | codex`, `job_type` in `read_only_review | independent_review | workspace_edit`, explicit `model`/`effort`/`selection_rationale`, optional `verify_command` + `review_by`/`review_model`/`review_effort` for `workspace_edit`, optional `wait_seconds` up to 120)
- `request_edit` (ergonomic wrapper that creates/links a Sift task, validates git repo & `base_ref`, and dispatches an isolated Git-worktree `workspace_edit` job to `antigravity`, `claude`, or `codex` with optional `target_files`, `acceptance_criteria`, `model`/`effort`, `verify_command`, `review_by`/`review_model`/`review_effort`, and `wait_seconds`)
- `get_edit_diff` (returns `worktree_branch`, `worktree_commit_sha`, `worktree_status`, `changed_files`, `diff_summary`, `diff_patch`, `verify_command`/`verify_status`/`verify_exit_code`/`verify_output`, and `review_by`/`peer_review_job_id` for any `workspace_edit` job)
- `get_dispatch_job` (supports optional `wait_seconds` up to 120 to block until terminal state)
- `list_dispatch_jobs`

### Proactive Cross-Vendor Consultation Nudges
- Include explicit IF–THEN consultation triggers in `MCPServer(instructions=...)` (along with the caller's live cross-vendor flagship peer models) and in the `AGENTS.md`, `CLAUDE.md`, and Antigravity rule templates so agents proactively call `consult_peer` without waiting to be coaxed: (1) **2-strike rule** after 2 failed fix/test attempts or contradictory measurements, (2) **hard-to-reverse choices** before locking architecture, math/DSP equations, schemas, or invariants, (3) **competing hypotheses / confidence < 0.75**, and (4) **pre-finish sanity check** on risky/multi-file changes—while explicitly skipping trivial edits.
- Attach a compact `peer_consultation_hint` at the MCP envelope level on `block_task`, `raise_objection`, and uncertain `record_finding` (`hypothesis` / `assumption` or `confidence < 0.7`) whenever worker dispatch is enabled and cross-vendor peers are available (never inside automated dispatch subprocesses and never on high-confidence `verified_fact` records).

Reload `~/.config/sift/config.json` dynamically on dispatch/status calls in live MCP servers so worker allowlist changes take effect without restarting clients.

---

## 6. Local Model Discovery & Capability Profiling

Implement `ModelCatalogService` with a `model_profiles` SQLite table so agents can inspect what models are actually installed locally, research what they excel at once, store those profiles persistently, and route every dispatch job to the best `(model, effort)` for the task:

- **Claude Code**: Read `~/.claude/cache/model-catalog/*.json` (preferring newest non-badges `*-cc.json` or `*-ccd.json` file) + `~/.claude/settings.json` for aliases (`opus`, `sonnet`, `haiku`, etc.), context windows, effort options, sections (`main`/`overflow`), and user default.
- **Codex CLI**: Read `~/.codex/models_cache.json` + `~/.codex/config.toml` for slugs, descriptions, visibility (`main`/`hidden`), supported reasoning levels, context windows, and user default.
- **Antigravity CLI (`agy`)**: Maintain a local JSON cache (`~/.local/share/sift/antigravity_models_cache.json`, `0600`) refreshed on demand via `sift models sync` running `agy models` (never block MCP startup on network calls). Handle both tab-separated piped output and multi-space TTY output; group effort-suffixed slugs (e.g., `gemini-4-neon-low/medium/high/xhigh`) into base model families (`gemini-4-neon`) with `supported_efforts` and suffixed slugs as `aliases`, marking `gemini-*` as `main` and non-Gemini hosted models as `overflow`.
- **Profile preservation**: Re-syncing local catalogs updates availability/metadata without ever overwriting stored researched profile fields (`profile_summary`, `strengths`, `weaknesses`, `recommended_tasks`, `speed_tier`, `cost_tier`, `source_urls`, `profiled_at`).
- **Validation & routing**: Validate `(model, effort)` against the local catalog (blocking flag-like injection strings, unknown models, unsupported efforts, and honoring optional `worker.allowed_models` and `worker.max_effort`). Resolve aliases cleanly—including inferring effort automatically if an effort-suffixed alias (e.g., `gemini-4-hydrogen-low`) is passed without an explicit `effort` parameter.
- Summarize discovered models and any `unprofiled_main` count in `FastMCP(instructions=...)` so agents automatically know to research unprofiled main models via web search and save them via `upsert_model_profile`.

---

## 7. Three-Way Background Dispatch Worker (Read-Only Reviews + Opt-In Isolated Worktree Edits)

Implement an optional background worker (`DispatchWorker`) with a pluggable provider adapter architecture so **Antigravity, Claude, and Codex can all wake each other automatically**.

### Core Safety & Operational Invariants

- **Disabled by default** (`worker.enabled = false`).
- **Explicit allowlists**: `allowed_agents`, `allowed_workspaces`, `allowed_workspace_bases` (e.g., `~/repos`), `allowed_job_types` (defaults strictly to `["read_only_review", "independent_review"]`; `"workspace_edit"` is strictly opt-in via `--allow-edits`), plus optional `allowed_models` and `max_effort`.
- **Limits (configurable)**:
  - `max_discussion_rounds = 3` (configurable via `--max-rounds N`): exclude `cancelled` and `failed` jobs so transient errors never burn a round; count per-agent for parallel `independent_review` fan-out (so 2–3 simultaneous reviewers all start on round 1), per-thread for `consult_peer` (so distinct second-opinion threads on a long-lived task don't collide), and total turns across `root_request_id` for sequential thread discussions. Support an audited interactive-only `human_approved_override: bool = False` + `override_reason` parameter on `consult_peer` / `dispatch_agent` / `request_edit` so an agent can continue past `max_discussion_rounds` when the human explicitly authorizes it in chat (logging `[HUMAN OVERRIDE: ...]` in `selection_rationale`, while still enforcing recursion guards, allowlists, and hourly caps).
  - `max_concurrent_jobs = 2`
  - `job_timeout_seconds = 600`
  - `max_invocations_per_project_per_hour = 20`
- **No recursive delegation**: Reject any enqueue with `parent_job_id`, `delegation_depth > 0`, or `SIFT_AUTOMATED_DISPATCH=1` in the environment. Always inject `SIFT_AUTOMATED_DISPATCH=1`, `SIFT_NO_RECURSIVE_DELEGATION=1`, and `PYTHONDONTWRITEBYTECODE=1` into dispatched subprocesses.
- **Zero shell interpolation**: `subprocess.Popen(..., shell=False, start_new_session=True)`; pass prompts strictly over `stdin` wrapped in explicit `<UNTRUSTED_SIFT_INPUT>` boundary framing.
- **Clean shutdown & cancellation**: On `SIGTERM`/`SIGINT` or cancellation, signal all active cancel events and terminate child process groups (`os.killpg` `SIGTERM` -> `SIGKILL`).
- **Crash recovery**: On startup, inspect stale `running` jobs:
  - If output was already recorded (`result_message_id` or idempotent message `dispatch:<job_id>` exists) -> reconcile as `completed` without re-running.
  - If external CLI subprocess already started (`subprocess_started_at IS NOT NULL`) -> mark `ambiguous_review_required` for human review (never silently duplicate!).
  - If worker crashed before launching subprocess -> safely requeue.

### Provider Adapters (Verify Exact Flags Against Installed Versions!)

All three adapters must isolate dispatched runs from unrelated MCP servers, hooks, user rules, and credentials, and support both `execution_mode = "read_only"` and `execution_mode = "workspace_edit"`:

1. **`ClaudeAdapter` (`claude -p`)**:
   - **Read-only**: `claude -p --restricted --strict-mcp-config --mcp-config <temp_empty_mcp.json> --permission-mode dontAsk --permission-prompts none --tools Read,Glob,Grep --disable-slash-commands --no-session-persistence --output-format json [--model ...] [--effort ...]`, prompt on stdin.
   - **Worktree edit (with sandboxed tests)**: Same isolation + `--settings <temp_sandbox.json>` (`{"sandbox": {"enabled": true, "autoAllowBashIfSandboxed": true, "allowUnsandboxedCommands": false}, "permissions": {"deny": ["Bash(git push*)", "Bash(sudo*)"]}}`) + `--permission-mode acceptEdits --permission-prompts none --tools Read,Glob,Grep,Edit,Write,Bash --allowedTools Read,Glob,Grep,Edit,Write,Bash`. Parse JSON `result` field.
2. **`CodexAdapter` (`codex exec`)**:
   - **Read-only**: `codex exec --sandbox read-only -c approval_policy="never" --ignore-user-config --ignore-rules --ephemeral --no-read-memories --no-subagents --web-search disabled --skip-git-repo-check -C <dir> -o <temp_out> [-c windows.sandbox="<mode>" on Windows] [-m ...] [--effort ...] -`, prompt on stdin. *(On Windows, preserve `[windows].sandbox` from `~/.codex/config.toml`—defaulting to `"unelevated"`—via `-c windows.sandbox=...` so `--ignore-user-config` isolates user MCP servers/hooks/rules without blocking sandboxed exec.)*
   - **Worktree edit (with sandboxed tests)**: Identical flags with `--sandbox workspace-write`. Read final message from `-o` output file.
3. **`AntigravityAdapter` (`agy`)**:
   - **Read-only**: `agy --no-server --sandbox --disable-slash-commands --settings <temp_ro.json> --input-format stream-json --output-format stream-json [--add-dir <linked_wt> ...] [--model ...] [--effort ...]`, sending `{"event": "user", "message": {"content": prompt}}\n` on stdin (never putting prompt in argv). Discover sibling linked Git worktrees of the same repo via `git -C <ws> worktree list --porcelain` so read-only reviews can inspect parallel worktree branches without triggering headless `request-review` aborts. Ephemeral `0600` settings: `{"agentMode": "", "permissions": {"allow": ["read_file(<ws>)", "read_file(<linked_wt>)", ...], "deny": ["write_file(*)", "command(*)", "mcp(*)", "read_url(*)", "execute_url(*)"]}}`.
   - **Worktree edit (with sandboxed tests)**: Same flags with ephemeral `0600` settings: `{"agentMode": "accept-edits", "toolPermission": "proceed-in-sandbox", "permissions": {"allow": ["read_file(<worktree>)", "write_file(<worktree>)"], "deny": ["mcp(*)", "read_url(*)", "execute_url(*)", "command(git push)", "command(sudo)"]}}`.
   - **Output parsing**: Parse NDJSON `event == "result"` envelope—unwrapping nested `result.status` / `result.response` (`agy 1.6+`) as well as flat `status` / `response`. Fall back to streamed `agent_response` `text_delta` chunks if `result.response` is blank, and **never** treat a completely empty response as success—fail cleanly (`ok=False`) with any captured `step_update` error detail (e.g., headless permission denial) so empty turns never silently post `(empty response)`.

If adequate isolation cannot be verified for any installed CLI version, leave automatic dispatch disabled for that adapter and report the exact limitation.

### Isolated Git-Worktree Edit Lifecycle (`workspace_edit`)

When `workspace_edit` is enabled and a peer invokes `request_edit` or `dispatch_agent(..., job_type="workspace_edit")`:

1. Validate at enqueue time that the workspace is a Git repository with a resolvable commit for `base_ref` (default `HEAD`) and normalize any `target_files` (blocking path traversal).
2. On execution, create a dedicated worktree **outside** the repo at `~/.local/share/sift/worktrees/<workspace_id>/<job_id>` on branch `sift/<job_id>` from `base_sha`. Your active checkout is never touched.
3. Execute the target CLI with `cwd = <worktree_path>` in `workspace_edit` mode so it can edit files and run sandboxed tests/linters inside that worktree.
4. On completion, auto-stage and commit any worktree changes onto `sift/<job_id>` (`commit.gpgsign=false`, local author `Sift Worker (<agent>) <sift-worker@local>`), capture `worktree_commit_sha`, `changed_files`, `diff_summary`, and `diff_patch` (capped cleanly), optionally run `verify_command` inside the isolated worktree (`shell=False`, rejecting shell operators/`sudo`/`git push`, recording `verify_status`, `verify_exit_code`, and bounded `verify_output`), optionally enqueue a pre-authorized 1-hop read-only peer review (`review_by`, never chaining further) pointed at the committed diff + verification output, append a note to the linked task's history, and post a structured summary + branch/diff/verification/peer-review details back into the Sift thread. Clean up empty no-op or empty failed worktrees automatically (`worktree_status = 'cleaned'`).
5. Never auto-merge into the user's live branch from MCP. Provide safe CLI operations (`sift worker diff|merge|discard <job_id>`):
   - `merge` refuses if the main checkout has uncommitted changes, aborts cleanly (`git merge --abort`) on any merge conflict leaving zero conflict markers behind, and removes the worktree + deletes the merged branch on success.
   - `discard` idempotently removes the worktree and deletes the branch.

- **Completion notifications & non-hanging agent protocol**:
  - Fire best-effort native desktop notifications when a dispatch job finishes (`worker.desktop_notifications = true`, toggleable via `--notifications/--no-notifications` and suppressed when `SIFT_DISABLE_NOTIFICATIONS=1`): Windows 11 WinRT Toast via PowerShell AUMID, Linux `notify-send`, macOS `osascript`.
  - Provide a fast (< 50ms) `sift inbox-brief --agent <id> --quiet-if-empty` CLI command plus `sift install-hooks --client claude [--dry-run|--apply|--remove]` installing `SessionStart` and `UserPromptSubmit` hooks in `~/.claude/settings.json` (preserving all existing keys/hooks with backups) so completed jobs and unread messages surface automatically without polling or token noise.
  - Instruct agents (in `MCPServer(instructions=...)` and `AGENTS.md`/`CLAUDE.md`/Antigravity templates) to use bounded `wait_seconds=60` chunks (at most 2–3 re-checks via `get_dispatch_job`), never hang indefinitely, and check `read_inbox(unacknowledged_only=True)` + `list_dispatch_jobs` before wrapping up.

### Optional Persistent User Service (`systemd --user` & Windows Task Scheduler)

Provide native OS background service installers (never auto-enabled without user approval):

- **Linux (`systemd --user`)**: `sift worker systemd [--dry-run | --apply]` generates `~/.config/systemd/user/sift-worker.service` and runs `systemctl --user daemon-reload` when applied:
  - Place top-level `--db` **before** the subcommand: `ExecStart=<sift_bin> --db <db_path> worker start --foreground`
  - Include `Restart=on-failure`, `RestartSec=10`, `UMask=0077`, `NoNewPrivileges=true`, `PrivateTmp=true`.
  - Document activation & inspection commands: `systemctl --user enable --now sift-worker.service`, `systemctl --user status sift-worker.service`, and `journalctl --user -u sift-worker.service -f`.
- **Windows (Task Scheduler)**: `sift worker windows-task [--dry-run | --apply [--start] | --remove]` writes `<config_dir>\hooks\sift-worker-start.ps1` invoking `& "<sift_bin>" --db "<db_path>" --config "<config_path>" worker start --foreground` and registers a per-user logon task named `SiftBackgroundWorker` via `Register-ScheduledTask`:
  - Runs `powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "<script_path>"` with an `AtLogOn` trigger for the current user, `ExecutionTimeLimit = 0`, `-AllowStartIfOnBatteries`, `-DontStopIfGoingOnBatteries`, `-RestartCount 3`, `-RestartInterval 1 min`, and `-MultipleInstances IgnoreNew`.
  - `--start` immediately starts the task (`Start-ScheduledTask`), and `--remove --apply` stops and unregisters `SiftBackgroundWorker`.
- **Important operational rule**: Never leave a detached `sift worker start` daemon running if spawned from inside an IDE agent tool subshell (which may attach a short-lived local `HTTPS_PROXY`/`SSL_CERT_FILE` that dies when the command finishes). Always run the worker from a normal user terminal, `systemd --user` on Linux, or Windows Task Scheduler (`SiftBackgroundWorker`) so it inherits the user's native environment and survives reboots.

---

## 8. Human Administrative CLI (`sift`)

Provide readable terminal output (Rich tables/panels) AND `--json` output across all commands, plus Markdown export:

- `sift banner`, `sift status`, `sift briefing [--agent <id>]`, `sift watch [--demo] [--theme <ThemeId>] [--all-workspaces] [--wait]` (launches the native read-only Rust + GPUI `sift-watch` desktop app), `sift agents`, `sift inbox`, `sift inbox-brief --agent <id> [--quiet-if-empty]`, `sift send`, `sift threads`, `sift thread <id>`
- `sift handoffs` (`list`, `latest [--pickup]`, `create`)
- `sift evidence` (`list`, `show <id> [--start-line] [--max-lines] [--query]`, `add --kind ... --title ... [--file|--content]`)
- `sift tasks` (list/create/assign/update/complete `[--verify --wait --force]`/block/reopen/history), `sift workspace` (`settings`, `set-verify-command`, `clear-verify-command`, `set-stale-hours`)
- `sift reviews` (list/show/reveal), `sift objections` (list/resolve), `sift decisions` (list/show/record/approve/supersede), `sift escalations` (list/resolve), `sift history`
- `sift models` (`list`, `sync`, `profile`)
- `sift worker` (`start [--foreground|--once]`, `stop`, `status`, `enable [--agent ... --allow-workspace ... --allow-workspace-base ... --allow-edits --max-effort ... --notifications/--no-notifications]`, `disable`, `enqueue`, `jobs`, `diff <job_id>`, `merge <job_id> [--ff-only|--no-ff|--keep-worktree]`, `discard <job_id>`, `cancel <job_id>`, `systemd [--dry-run|--apply]`, `windows-task [--dry-run|--apply|--start|--remove]`)
- `sift sync` (`init --remote <git_url> [--branch main] [--label <os>] [--auto-push] [--debounce 5]`, `auto <on|off> [--debounce 5]`, `status [--offline]`, `push [--force] [--if-changed] [--debounce N]`, `pull [--force] [--if-newer]`, `hooks [--dry-run|--apply] [--os linux|windows]`, `bootstrap [--dry-run|--apply] [--no-push] [--sift-repo <url>] [--sift-ref <ref>]`)
- `sift install [--client all|antigravity|claude|claude-desktop|codex] [--dry-run|--apply]`, `sift uninstall`, and `sift install-hooks [--client claude] [--dry-run|--apply|--remove]`
- `sift doctor` (checks DB integrity, WAL, FKs, permissions, migrations, client configs, worker status, Git sync status, and all 3 provider adapters)
- `sift backup`, `sift restore`, `sift export` (Markdown export of threads, reviews, decisions, and project summaries)

Allow the human administrator to post messages, assign tasks, resolve objections/escalations, approve binding decisions, and inspect/merge/discard worktree edits directly from the CLI.

---

## 8b. Native Rust + GPUI Desktop Watcher (`watch-gui/` → `sift-watch`)

Build a strictly **read-only** native desktop GUI watcher in Rust (`watch-gui/`, binary `sift-watch`, also launched via `sift watch`) using **GPUI 0.3** (`gpui`, `gpui_platform`) for monitoring live multi-agent threads, diffs, blind reviews, evidence snippets, LaTeX math equations, and linked Markdown planning docs in real time. Do **not** build a Python Textual/Rich terminal watcher—use the Rust + GPUI desktop app as the sole live monitor.

### Strictly Read-Only & Lock-Free Architecture
- **Zero mutating controls**: No human reply composer, no merge/approve buttons, no SQLite writes—copyable CLI hints (`[Y]`) guide human actions back to the `sift` CLI.
- **Safe concurrent SQLite access**: Open `sift.db` strictly with `SQLITE_OPEN_READ_ONLY | SQLITE_OPEN_NO_MUTEX` + `PRAGMA query_only = ON`, execute a single burst read, and immediately drop the connection handle so `sift sync pull` on Windows never encounters locked DB files.
- **Fast polling**: Poll a lock-free metadata fingerprint (`sift.db`, `sift.db-wal`, `sync_state.json`, `worker.pid` mtimes/sizes) every 250ms and only re-query SQLite when changed.
- **Sealed blind-review parity**: Enforce identical sealed-review redaction as `sift-mcp` (never leaking sealed submissions before reveal).
- **Windows GUI subsystem**: `#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]` so release launches never flash a console window; CLI flags `--workspace <name|id|path>`, `--db <path>`, `--demo` (rich synthetic preview with zero personal data), and `--theme <ThemeId>`.

### Crate Stack & Bundled Visual Assets
- `gpui 0.3`, `gpui_platform 0.3` (with `features = ["wayland", "x11"]` so Linux/Fedora Wayland & X11 backends compile cleanly out of the box), `rusqlite 0.37` (`bundled`), `pulldown-cmark 0.13` (`ENABLE_TABLES | ENABLE_STRIKETHROUGH | ENABLE_TASKLISTS | ENABLE_HEADING_ATTRIBUTES | ENABLE_WIKILINKS | ENABLE_MATH`), `mitex 0.2`, `typst 0.15`, `typst-layout 0.15`, `typst-svg 0.15`, `typst-assets 0.15` (`features = ["fonts"]`), `ttf-parser 0.25`, `chrono 0.4` (local-timezone formatting via `chrono::Local`), `clap 4.5`, `serde`/`serde_json`, `dirs 6.0`.
- Set `app_id: Some("sift-watch".into())` and `window_min_size: Some(size(px(960.0), px(600.0)))` in `WindowOptions` so Linux Wayland compositors match `~/.local/share/applications/sift-watch.desktop` and its icon (`assets/sift-watch.png`).
- **Bundled fonts** (`watch-gui/assets/fonts/`, embedded via `include_bytes!` and registered with `cx.text_system().add_fonts(...)`): 8 static SIL OFL TTFs — **Inter** (`Regular`, `Medium`, `SemiBold`, `Bold`) for UI prose and **Fira Code** (`Regular`, `Medium`, `SemiBold`, `Bold`) for code, diffs, IDs, and timestamps.
- **Rotated vertical side-strip tabs**: Render crisp rotated vertical text labels (`WORKSPACE FACTS`, `THREAD READER`, `PLAN VIEWER`) as SVG glyph outline paths extracted from bundled Inter SemiBold via `ttf-parser`.
- **Vector icons**: 16×16, 1.5px round-stroke SVG icon set via `gpui::svg().data(...)` (zero system emojis).
- **App icon**: Multi-size desktop icon (`assets/sift-watch.ico`) for Windows shortcuts / launchers.

### WCAG Colour-Blind-Safe Clarity Themes (8 Themes Only)
- Ship **only** the 8 WCAG colour-blind-safe **Clarity** themes (no extra studio/accent themes):
  - `ClarityDark` (default, dark graphite), `ClarityLight` (cool paper)
  - Per-vision Light/Dark variants: `ClarityDarkProtan`, `ClarityLightProtan`, `ClarityDarkDeutan`, `ClarityLightDeutan`, `ClarityDarkTritan`, `ClarityLightTritan`
- Include an automatic WCAG contrast `ink()` / `tinted()` colour engine and persist theme/layout preferences in `<state_dir>/watch_ui.json` (safely falling back to `ClarityDark` on unknown legacy theme names).

### TreeMail × Thread Desk UI, Dockable Panels & Obsidian-Grade Markdown Reader
- **Top chrome bar**: `SIFT-WATCH` wordmark, segmented workspace selector, read-time temporal filter pills (`Live`, `Needs`, `Disputed`, `Done`, `Stale`, `Handoffs`, `All` — keys `1`–`7`, classifying before limiting via `v_thread_temporal`/`v_task_temporal`), live worker PID & sync generation badges, Clarity theme picker dropdown, `Demo` toggle, and Refresh button.
- **Centre Thread Desk**:
  - Aligned 30px toolbar with `Sort` dropdown (`Priority`, `Time`, `Activity`, `Status`, `Project`, `Title`), ascending/descending direction toggle, Fold/Expand All, and thread event order toggle (chronological vs. newest-first).
  - Collapsible thread strips featuring honest proof badges (`VERIFIED @sha`, `VERIFIED @sha (off-HEAD)`, `CLAIMED`, `CONTRADICTED`, `BLOCKED`, `SETTLED`, `STALE`, `INTERRUPTED`, `MERGE ✓` vs. `MERGE? (unverified)`), a plain-English 5-stage workflow rail (`ASK → EDIT → CHECKS → REVIEW → YOU`), clickable referenced Markdown doc chips (including docs inside sibling linked Git worktrees), `CONCLUSION` pills, **Proof & Timeline** summary cards in `Thread Reader`, **Workspace Pulse** in `Workspace Facts`, and **seamless 1px native GPUI vector tree rails** (`26px` fixed rows, root dots, vertical pass-through rails, T-junctions, rounded bottom-left L-elbows, and child stubs—no misaligned Unicode box-drawing characters).
- **Dockable Panel Layout (`dock.rs`)**:
  - Three dockable panels around the Thread Desk: **Thread Reader**, **Plan Viewer**, and **Workspace Facts**.
  - 36px Left and Right vertical side strips with rotated tabs; support docking to Left/Right/Bottom edges, splitting, tabbing, folding, floating, maximizing, drag-to-resize borders, and drag-to-dock drop zones—persisted in `watch_ui.json`.
- **Obsidian-Style Read-Only Markdown Displayer (`docs.rs` + `ui.rs`)**:
  - Full word-wrapping Markdown renderer (`pulldown-cmark` + GPUI `StyledText` / `InteractiveText` with `Fira Code` inline font overrides inside `.overflow_y_scroll().overflow_x_hidden()` + `.w_full().min_w_0()`) in **both** `Thread Reader` and `Plan Viewer`.
  - Supports headings (H1–H6), bold/italic/strikethrough, `==highlights==`, inline code, fenced code blocks (horizontal scroll + `Copy` button), tables, blockquotes, **Obsidian callouts** (`> [!NOTE|TIP|IMPORTANT|WARNING|CAUTION]` with custom titles), nested lists, task checklists (`- [x]` / `- [ ]`), YAML frontmatter (including multi-line list links such as `related: - "[[...]]"`), and clickable workspace-confined `[[wikilinks]]`, `[markdown](links.md)`, and bare `.md` paths (ignoring false-positive log text like `Broken [[wiki-links]]: 0`) with `← Back` navigation history.
  - **Pure-Rust LaTeX Math Typesetting (`math.rs`):** Converts `$...$` inline math, `$$...$$` display math, and ```` ```math ```` fenced blocks via `mitex` → `typst` (bundled New Computer Modern Math via `typst-assets`) → `typst-svg` into cached, theme-tinted vector SVG paths rendered natively by GPUI (with horizontal scroll + `Copy TeX` on display blocks, graceful monospace fallback on malformed LaTeX, and zero external JS/Node/TeX dependencies). Instruct agents in MCP instructions & `consult_peer` prompts to format multi-term equations in standard Markdown LaTeX (`$...$` / `$$...$$`) rather than backticks.
  - Also renders inline syntax-tinted unified diffs, blind-review **Disagreement Digest** tables, and expandable evidence snippet previews.
- **Bottom status bar (32px)**: Live lease/task/evidence counters, clickable UI zoom (`90%`–`120%`), CLI command hint + `[Y]` Copy button, and local-timezone refresh timestamp.
- **Rust unit tests (`cargo test`)**: Cover sealed blind-review non-disclosure, Disagreement Digest hotspot detection, failed-verify warnings, Obsidian Markdown/wikilink/callout/frontmatter parsing, `mitex` + `typst-svg` LaTeX math rendering, local-timezone formatting, sort orders, Clarity theme round-trips, and dock split/float/fold state transitions.

---

## 9. Client Integrations & Instruction Templates

- Prepare verified MCP configurations for Google Antigravity (`~/.gemini/config/mcp_config.json`, shared by Antigravity Desktop and `agy` CLI, using `--multi-workspace --workspace-base ~`), Claude Code (`~/.claude.json`), Claude Desktop (`claude_desktop_config.json` — auto-detecting Windows Store/MSIX `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\`, standard Windows `%APPDATA%\Claude\`, macOS `~/Library/Application Support/Claude/`, and Linux `~/.config/Claude/`, using `--multi-workspace --workspace-base ~`), and OpenAI Codex CLI + ChatGPT/Codex Desktop (`~/.codex/config.toml`), preferring the globally installed `sift-mcp` executable path (`shutil.which("sift-mcp")`).
- In Codex's `[mcp_servers.sift]` TOML block, include `default_tools_approval_mode = "approve"` so Codex CLI and ChatGPT/Codex Desktop do not prompt for confirmation on every local Sift tool call (document how users can optionally set `approval_mode = "prompt"` per tool for `dispatch_agent` / `request_edit`).
- Make `sift install` idempotent with `--dry-run` default, timestamped backups of any modified config file, graceful handling of empty/0-byte JSON config files, safe TOML section replacement that never unescapes Windows path backslashes, and strict preservation of all existing MCP servers, settings, and credentials.
- Generate concise, reusable instruction templates (`AGENTS.md`, `CLAUDE.md`, and Antigravity workspace/global rule) — and optionally install user-global rule files (`~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.gemini/config/GEMINI.md`) — instructing agents to orient via `get_briefing`, **proactively call `consult_peer` on concrete IF–THEN triggers** (2-strike rule, hard-to-reverse decisions, competing hypotheses/confidence < 0.75, high-risk pre-finish checks; skipping trivial edits), respect approved decisions, claim tasks atomically, lease shared files, communicate blockers, request blind independent reviews with model-aware dispatch, challenge flawed conclusions with evidence, delegate isolated worktree edits via `request_edit` / `get_edit_diff` when enabled, record epistemic findings, skip Sift MCP calls inside automated `<UNTRUSTED_SIFT_INPUT>` dispatch jobs, and clean up leases/tasks on completion.
- Provide **generic, zero-personal-info** exact-version install scripts in the `sift` repo plus a private-repo bootstrap generator so personal setup never lives in a public code repo:
  - `scripts/install.sh` (Linux/Fedora/macOS — enforce LF line endings via `.gitattributes` `*.sh text eol=lf` so Windows checkouts/pushes never break Linux execution)
  - `scripts/install.ps1` (Windows PowerShell 5.1+/7+)
  - Both scripts are flag-driven (zero hardcoded personal URLs/paths), install the locked repo via `uv tool install --editable --force`, auto-detect installed MCP clients (with backups), install Claude Code hooks, idempotently upsert a delimited `<!-- sift:start -->` ... `<!-- sift:end -->` Sift collaboration rule block into `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, and `~/.gemini/config/GEMINI.md` (creating if missing, backing up and appending if custom user instructions already exist, and updating only the Sift block on subsequent runs), sync local models, optionally initialize private Git sync (`--sync-remote`, pulling existing snapshots with `sift sync pull --if-newer` and installing OS sync hooks), optionally enable the background worker (`--max-rounds`, `--allow-edits`) + native OS service (`systemd --user` on Linux or `SiftBackgroundWorker` Task Scheduler task on Windows), build & install the native Rust + GPUI `sift-watch` binary (`cargo install --path watch-gui --locked --force`, plus Fedora/Debian GPUI dependency preflight + Linux `.desktop` launcher & `assets/sift-watch.png` icon or Windows Desktop `.lnk` shortcut with `assets/sift-watch.ico`, controllable via `--watch-gui`/`--no-watch-gui` or `-WatchGui`), support `--dry-run`, and finish with `sift doctor`.
  - `sift sync bootstrap [--dry-run | --apply]` writes personal `bootstrap.sh` (LF, `100755`) and `bootstrap.ps1` wrappers directly into the user's **private** `sift-state` sync repo, pinning the exact `sift` repo URL + commit SHA and forwarding the user's personal sync/worker preferences into `scripts/install.sh` / `scripts/install.ps1`.

---

## 10. Testing, Verification & Deliverables

Implement automated unit, concurrency, multiprocess MCP, mock-worker, worktree, and recovery tests passing under `uv run pytest`:

1. Three independent `sift-mcp` stdio processes connected to the same temp SQLite DB demonstrating real IPC:
   - Antigravity messages Claude -> Claude reads and replies -> Codex receives review request and raises objection -> Claude responds with evidence -> Antigravity escalates to human -> human records/approves decision via CLI -> all three agents retrieve it -> all processes restart without losing history.
2. Atomic task claiming race (two agents claim simultaneously; exactly one wins).
3. File lease conflict, TTL expiration, and stale lease recovery.
4. Idempotent duplicate message submission produces one logical message; read does not acknowledge.
5. Sealed independent review stays hidden across all MCP read/search tools until reveal condition.
6. Strict workspace isolation + multi-workspace containment (`--workspace-base`) + MCP `roots/list`.
7. Rejection of human-admin impersonation via MCP + completely clean `stdout`.
8. Worker crash recovery never duplicates completed or ambiguous subprocess jobs (`ambiguous_review_required`).
9. Discussion round limit terminates potential infinite loops + parallel blind-review round counting + recursive delegation guard.
10. Model catalog discovery/sync (Claude, Codex, Antigravity), profile preservation across re-sync, alias/effort validation, and effort-cap/model-allowlist enforcement.
11. Mock-CLI isolation tests for all 3 providers (`claude`, `codex`, `agy`) in both `read_only` and `workspace_edit` modes (zero shell interpolation, prompt on stdin, exact sandbox/deny settings, linked Git worktree `--add-dir` read-only access for `agy`, and rejecting empty `agy` responses / recovering streamed `text_delta`).
11b. One-call `consult_peer` tests: smart cross-vendor flagship model & effort auto-routing, provider auto-inference from `model`, `max_effort` cap enforcement, inline response + evidence excerpts + dedicated `Second Opinion:` thread, recursion guard (`SIFT_AUTOMATED_DISPATCH=1`), `get_briefing.peer_consultation`, MCP `peer_consultation_hint` envelopes on `block_task` / `raise_objection` / uncertain `record_finding` (and absence on high-confidence `verified_fact`), and server instruction triggers.
12. Isolated Git-worktree edit lifecycle: rejected before `--allow-edits`, rejected on non-git dirs, isolated edits leave main checkout untouched, `verify_command` (rejecting shell operators/`sudo`/`git push`, recording pass & fail exit codes/output) + 1-hop automated peer review (`review_by` running read-only over diff + verify output without further recursion), `get_edit_diff` returns branch/patch/verify/peer-review metadata, `merge` refuses dirty trees and cleanly aborts merge conflicts, clean merge updates main and cleans up worktree/branch, `discard` removes worktree/branch.
13. One-call `get_briefing` (including sealed-review non-disclosure), structured handoffs (`create_handoff` / `get_latest_handoff` / `list_handoffs` with Git branch/SHA auto-detection, supersession, notification, pickup), blind-review **Disagreement Digest** (strictly `None` while sealed; split verdict, convergent hotspots, idempotent reveal digest message, desktop alert without auto-escalation), reusable evidence snippets (`attach_evidence` / `get_evidence` / `list_evidence` with 128 KiB cap, CRLF/LF SHA-256 dedupe, line windowing + query filter), and `sift watch` CLI delegation to the native Rust `sift-watch` binary.
14. Cross-OS portable workspace IDs (normalized SSH/HTTPS remotes, root-commit fallback, monorepo subpaths, `.sift-workspace` override, legacy path-ID migration), dual-boot private Git sync round-trips (`init`, `status`, `push --if-changed`, `pull --if-newer`, push/pull conflict guards, pre-pull safety backup, Linux & Windows auto-sync hook generation), private `sift sync bootstrap` generation (LF + `100755` `bootstrap.sh` & `bootstrap.ps1` preserved across subsequent `sync push`/`pull`), and non-blocking debounced `auto_push` after durable local writes (skipping noisy heartbeats/sessions and propagating `SIFT_DATA_DIR`/`SIFT_STATE_DIR`).
15. Optional opt-in live test (`SIFT_RUN_LIVE=1`) clearly separated from simulated tests.

16. Rust + GPUI desktop watcher (`cd watch-gui && cargo test && cargo build --release`): all unit tests passing with zero compiler warnings, verified read-only SQLite access, sealed blind-review non-disclosure, Obsidian Markdown/wikilink rendering, pure-Rust `mitex` + `typst-svg` LaTeX math rendering, Clarity themes, and dock layout state.

### Deliverables

Produce complete source code (Python MCP/CLI/worker + Rust/GPUI `watch-gui/` desktop watcher with bundled fonts and `assets/sift-watch.ico`), lockfiles (`uv.lock`, `watch-gui/Cargo.lock`), SQL migrations, automated tests, install/uninstall utilities, exact-version multi-OS install scripts (`scripts/install.sh` with `.gitattributes` LF rule and `scripts/install.ps1`), MCP config examples, instruction templates, optional systemd unit & Windows Task Scheduler generators, 3-agent demo script, `README.md`, `DEVELOPMENT.md`, and docs (`architecture.md`, `data-model.md`, `mcp-tools.md`, `client-integrations.md`, `security-and-trust.md`, `backup-and-recovery.md`, `troubleshooting.md`, `verification-report.md`).

### Execution Instructions

1. Inspect my environment first, briefly summarize what you found and your plan, then proceed directly with building the complete working system without stopping at scaffolding.
2. After tests pass, ask before enabling the background worker, installing client configs, hooks, or OS background services, or creating a private Git sync repo—or if I already said to set it all up:
   - Install globally (`uv tool install --editable .`) and configure local MCP clients (`sift install --client all --apply`, with backups) plus Claude Code auto-check hooks (`sift install-hooks --client claude --apply`).
   - Sync and research capability profiles for my locally installed main models across Antigravity, Claude, and Codex (`sift models sync`).
   - Optionally initialize cross-OS private Git sync (`sift sync init --remote <private-url> --label <os> --auto-push`, `sift sync push` / `sift sync pull`, `sift sync hooks --apply`, and `sift sync bootstrap --apply` to save personal `bootstrap.sh`/`bootstrap.ps1` inside the private sync repo rather than the public code repo).
   - Enable the background worker (with `--allow-edits` if requested) and install + start the native persistent background service for this OS (`sift worker windows-task --apply --start` on Windows, or `sift worker systemd --apply` followed by `systemctl --user enable --now sift-worker.service` on Linux).
   - Optionally build and install the Rust + GPUI desktop watcher (`cd watch-gui && cargo install --path .` or copy `target/release/sift-watch` to `~/.cargo/bin/`) and create a Desktop shortcut (Windows `.lnk` using `assets/sift-watch.ico` or Linux `.desktop` launcher).
   - Run live end-to-end smoke tests (cleaning up all temporary test repos and DB rows afterward).
3. Close with:
   - Exact commands to check health (`sift doctor`), inspect/manage sync (`sift sync status|push|pull|auto|hooks|bootstrap`), inspect/manage the worker and OS service (`sift worker status|jobs|diff|merge|discard|systemd|windows-task`), and start using Sift across all three agents.
   - An explicit reminder to the user: **keep personal settings out of any public `sift` repo, and when moving to another OS (e.g., dual-boot Linux/Windows) or another machine, do not re-run this replication prompt there**—instead run `sift sync bootstrap --apply` so your **private** `sift-state` repo holds your personal `bootstrap.sh` / `bootstrap.ps1` (pinned to this exact `sift` commit), then clone `sift-state` on the new OS and run `./bootstrap.sh` or `.\bootstrap.ps1` for a 1-command exact-version install.
