# Developing Sift

## Prerequisites

- Python 3.12+ (managed automatically via `uv`)
- `uv` (`>=0.5`)
- `git`

## Local Setup

```bash
uv sync
uv run pytest
```

## Architecture Boundaries

- `src/sift/service.py` (`SiftService`): All core domain rules. Must remain independent of `mcp`, `typer`, and `rich`.
- `src/sift/db.py` + `src/sift/migrations/`: Transactional SQLite migrations (`001_initial.sql` through `008_session_worktree_leases_and_handoff_human.sql`).
- `src/sift/mcp_server.py`: Thin FastMCP stdio transport (60 tools) binding `--agent` and workspace resolution. Never write non-JSON-RPC output to `stdout`.
- `src/sift/cli.py`: Human admin CLI (`sift`) with Rich rendering and `--json` output.
- `src/sift/catalog.py` + `src/sift/sync.py` + `src/sift/installers.py`: Local model catalog discovery, cross-OS private Git snapshot sync, and idempotent MCP client installers (`antigravity`, `claude`, `claude-desktop`, `codex`, `opencode`).
- `src/sift/worker.py` + `src/sift/providers.py` + `src/sift/worktree.py`: Background dispatch worker, isolated provider adapters (`claude`, `codex`, `antigravity`), and Git worktree lifecycle.
- `watch-gui/`: Strictly read-only native Rust + GPUI desktop monitor (`sift-watch`, Rust edition 2024, `gpui = "=0.3.0"`).

## Verification & CI Commands

Simulated tests run by default with zero network/provider side effects (matches `.github/workflows/ci.yml`):

```bash
uv sync --frozen
SIFT_DISABLE_NOTIFICATIONS=1 uv run pytest -v
bash -n scripts/install.sh
```

Rust `sift-watch` tests and release build (run from `watch-gui/`):

```bash
cargo test --locked
cargo build --release --locked
```

Live end-to-end provider smoke tests are strictly opt-in:

```bash
SIFT_RUN_LIVE=1 uv run pytest tests/test_live_smoke.py
```

No linter or typechecker is currently configured in `pyproject.toml`, `watch-gui/Cargo.toml`, or `.github/workflows/ci.yml`.
