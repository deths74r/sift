# Developing Sift (`AGENTS.md`)

Shared repository instructions for all coding agents (Codex, Claude Code, Antigravity, OpenCode).

## Repo Layout & Template Distinction
- `src/sift/`: Python 3.12+ package (`SiftService`, SQLite DB/migrations, FastMCP stdio server, CLI, dispatch worker, sync, installers).
- `src/coop/`: Zero-dependency Python stdlib CLI (`coop init`, `coop check`) for the Human-Agent Collaboration Protocol (`protocol/PROTOCOL.md`). Must import stdlib only.
- `watch-gui/`: Native read-only desktop monitor (`sift-watch`, Rust edition 2024, pinned `gpui = "=0.3.0"`).
- `tests/`: Pytest suite (simulated by default; zero network/provider side effects).
- `templates/`: **User-facing** starter templates copied into target repos/global configs—not development rules for this repository itself.

## Architecture Invariants
- `src/sift/service.py` (`SiftService`): Core domain logic. Keep it decoupled from `mcp`, `typer`, and `rich`.
- `src/sift/mcp_server.py`: Thin FastMCP stdio adapter (60 `@_sift_tool()` tools). Return uniform `{"ok": true, "data": ...}` / `{"ok": false, "error": ...}` envelopes and never write non-JSON-RPC output to `stdout` (log to `stderr` / log file).
- `src/sift/db.py` + `src/sift/migrations/`: Versioned transactional SQLite migrations (`001_initial.sql` through `008_session_worktree_leases_and_handoff_human.sql`). Preserve WAL mode, `PRAGMA foreign_keys = ON`, `PRAGMA synchronous = FULL`, and `BEGIN IMMEDIATE` write retries.
- **Participants vs. dispatch providers:** `antigravity`, `claude`, and `codex` are both MCP participants and background dispatch providers (`src/sift/providers.py`). `opencode` is an MCP-only participant (`provider=None` in `src/sift/config.py`).
- **Worker safety:** Subprocess execution uses `shell=False`, passes prompts on `stdin` wrapped in `<UNTRUSTED_SIFT_INPUT>`, blocks recursive delegation, and never auto-merges edits from MCP (merges stay human-gated via `sift worker merge`).
- **`watch-gui/`:** Strictly read-only SQLite access (`PRAGMA query_only = ON`). Default view is `TransitLoomApp`; `--classic` launches the legacy `ThreadDeskView` layout and `--view <preset>` selects an initial preset.
- **Client installers:** `src/sift/installers.py` writes plain JSON for `~/.config/opencode/opencode.json` (not `opencode.jsonc`). Always create backups and preserve unrelated config keys.

## Setup, Build & Verification Commands
Run from repo root unless noted:

```bash
# Python setup (CI uses --frozen)
uv sync --frozen

# Python test suite (CI command; pytest addopts = "-q", asyncio_mode = "auto")
SIFT_DISABLE_NOTIFICATIONS=1 uv run pytest -v

# Optional opt-in live provider smoke tests
SIFT_RUN_LIVE=1 uv run pytest tests/test_live_smoke.py

# Linux installer syntax check (run in CI)
bash -n scripts/install.sh

# Rust watch-gui tests and release build (from watch-gui/)
cargo test --locked
cargo build --release --locked
```

No linter or typechecker is currently configured in `pyproject.toml`, `watch-gui/Cargo.toml`, or `.github/workflows/ci.yml`.

## Editing & Collaboration Notes
- **Human-Agent Protocol:** Read `.coop.toml` and `planning/Home.md` (format spec: `protocol/PROTOCOL.md`). Lead human replies with a concise plain-English summary, immediately invoke your client's structured question prompt when choices are needed, and never put executable commands in `.coop.toml`.
- When working with the `sift` MCP server connected, pass `workspace` explicitly and skip Sift MCP calls when running inside an automated `<UNTRUSTED_SIFT_INPUT>` dispatch job or when `.coop.toml` sets `sift = false`.
- Keep `docs/` (`architecture.md`, `data-model.md`, `mcp-tools.md`, `client-integrations.md`, `security-and-trust.md`) and `DEVELOPMENT.md` aligned when adding migrations, MCP tools, clients, or CLI flags.
- Treat `watch-gui/` and in-flight feature branches carefully; prefer targeted edits matching surrounding style.
