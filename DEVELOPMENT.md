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
- `src/sift/db.py` + `src/sift/migrations/`: Transactional SQLite migrations (`001_initial.sql` through `004_worktree_edit_jobs.sql`).
- `src/sift/mcp_server.py`: Thin FastMCP stdio transport binding `--agent` and workspace resolution. Never write non-JSON-RPC output to `stdout`.
- `src/sift/cli.py`: Human admin CLI (`sift`) with Rich rendering and `--json` output.
- `src/sift/worker.py` + `src/sift/providers.py` + `src/sift/worktree.py`: Background dispatch worker, isolated provider adapters, and Git worktree lifecycle.

## Running Optional Live Smoke Tests

Simulated tests run by default with zero network/provider side effects:

```bash
uv run pytest
```

Live end-to-end provider smoke tests are strictly opt-in:

```bash
SIFT_RUN_LIVE=1 uv run pytest tests/test_live_smoke.py
```
