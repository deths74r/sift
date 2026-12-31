# Backup & Recovery

## Online Verified Backups

Create a consistent online backup (safe while `sift-mcp` servers and the worker are active in WAL mode):

```bash
sift backup
sift backup --label pre-upgrade --output-dir /path/to/backups
```

Each backup produces:
1. `sift_backup_<UTC_TIMESTAMP>[_<label>].db` (created via SQLite online `backup()` API)
2. `sift_backup_<UTC_TIMESTAMP>[_<label>].db.manifest.json` containing SHA-256 checksum, byte size, `PRAGMA integrity_check`, and `PRAGMA user_version`.

## Verified Atomic Restore

```bash
sift restore /path/to/sift_backup_20261231T080000Z.db
```

Before touching the live database, `sift restore`:
1. Verifies the backup file's SHA-256 hash matches its `.manifest.json`.
2. Runs `PRAGMA integrity_check` against the backup file.
3. Copies the backup to a staged temp file, removes stale `-wal`/`-shm` sidecars, and atomically replaces `sift.db` via `os.replace`.
4. Re-verifies WAL mode and database health.

## Worker Crash Recovery

When `DispatchWorker` starts, it automatically inspects any jobs left in `status = 'running'`:
- **Output already recorded** (`result_message_id` or idempotent message `dispatch:<job_id>` exists): reconciled to `completed` without re-running.
- **External CLI already started** (`subprocess_started_at IS NOT NULL`): marked `ambiguous_review_required` for human inspection (never silently duplicated).
- **Crashed before launching subprocess**: safely requeued to `queued`.
