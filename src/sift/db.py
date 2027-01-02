"""SQLite database manager with WAL, transactional migrations, retry writes, and verified backup/restore."""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import sqlite3
import time
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any, TypeVar

from sift.errors import ErrorCode, SiftError
from sift.paths import (
    atomic_write_text,
    ensure_private_dir,
    set_private_file_permissions,
)

T = TypeVar("T")

MIGRATION_FILES: tuple[tuple[int, str], ...] = (
    (1, "001_initial.sql"),
    (2, "002_model_profiles.sql"),
    (3, "003_dispatch_worker.sql"),
    (4, "004_worktree_edit_jobs.sql"),
    (5, "005_handoffs_and_edit_verification.sql"),
    (6, "006_evidence_snippets.sql"),
    (7, "007_verification_and_temporal_views.sql"),
    (8, "008_session_worktree_leases_and_handoff_human.sql"),
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class Database:
    """Thread- and multi-process-safe SQLite wrapper using WAL + BEGIN IMMEDIATE retry."""

    def __init__(
        self,
        db_path: Path,
        busy_timeout_ms: int = 5000,
        write_retry_attempts: int = 6,
        write_retry_base_ms: int = 25,
    ) -> None:
        self.db_path = db_path.expanduser().resolve()
        self.busy_timeout_ms = busy_timeout_ms
        self.write_retry_attempts = write_retry_attempts
        self.write_retry_base_ms = write_retry_base_ms

    def connect(self) -> sqlite3.Connection:
        ensure_private_dir(self.db_path.parent)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,  # Explicit transaction control
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        # Set busy_timeout FIRST so concurrent cold-start WAL negotiation waits cleanly
        conn.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)};")
        for attempt in range(self.write_retry_attempts):
            try:
                mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
                if mode != "wal":
                    conn.execute("PRAGMA journal_mode = WAL;")
                break
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    if attempt + 1 < self.write_retry_attempts:
                        time.sleep((self.write_retry_base_ms / 1000.0) * (2**attempt))
                        continue
                conn.close()
                raise
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = FULL;")
        set_private_file_permissions(self.db_path)
        return conn

    def initialize(self) -> list[str]:
        """Apply all pending SQL migrations transactionally."""
        applied_now: list[str] = []

        def _migrate(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    applied_at TEXT NOT NULL
                )
                """
            )
            rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
            applied = {int(r["version"]) for r in rows}

            pkg = resources.files("sift.migrations")
            for version, filename in MIGRATION_FILES:
                if version in applied:
                    continue
                sql = pkg.joinpath(filename).read_text(encoding="utf-8")
                # Execute statements inside current BEGIN IMMEDIATE transaction
                for stmt in _split_sql_statements(sql):
                    conn.execute(stmt)
                now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (version, filename, now),
                )
                conn.execute(f"PRAGMA user_version = {version};")
                applied_now.append(filename)

        self.run_write(_migrate)
        return applied_now

    @contextmanager
    def read_connection(self):
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def run_write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Execute a write transaction with BEGIN IMMEDIATE and jittered retry on lock contention."""
        last_exc: Exception | None = None
        for attempt in range(self.write_retry_attempts):
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                result = fn(conn)
                conn.execute("COMMIT;")
                return result
            except sqlite3.OperationalError as exc:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt + 1 < self.write_retry_attempts:
                    last_exc = exc
                    backoff = (self.write_retry_base_ms / 1000.0) * (2**attempt)
                    jitter = random.uniform(0.0, backoff * 0.5)
                    time.sleep(backoff + jitter)
                    continue
                raise SiftError(
                    ErrorCode.DATABASE_ERROR,
                    f"SQLite operational error: {exc}",
                    {"db_path": str(self.db_path)},
                ) from exc
            except SiftError:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            except Exception:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

        raise SiftError(
            ErrorCode.DATABASE_ERROR,
            f"SQLite write failed after {self.write_retry_attempts} retries: {last_exc}",
            {"db_path": str(self.db_path)},
        )

    def health_check(self) -> dict[str, Any]:
        with self.read_connection() as conn:
            integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
            journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            foreign_keys = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
            synchronous = conn.execute("PRAGMA synchronous;").fetchone()[0]
            user_version = conn.execute("PRAGMA user_version;").fetchone()[0]
            migrations = [
                dict(r)
                for r in conn.execute(
                    "SELECT version, name, applied_at FROM schema_migrations ORDER BY version ASC"
                ).fetchall()
            ]
        return {
            "db_path": str(self.db_path),
            "integrity_check": integrity,
            "journal_mode": str(journal_mode).lower(),
            "foreign_keys": bool(foreign_keys),
            "synchronous": synchronous,
            "user_version": int(user_version),
            "expected_version": MIGRATION_FILES[-1][0],
            "migrations": migrations,
            "ok": (
                integrity == "ok"
                and str(journal_mode).lower() == "wal"
                and bool(foreign_keys)
                and int(user_version) == MIGRATION_FILES[-1][0]
            ),
        }

    def backup(self, backups_dir: Path, label: str | None = None) -> dict[str, Any]:
        """Create an online SQLite backup with a verified SHA-256 manifest."""
        ensure_private_dir(backups_dir)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        suffix = f"_{label}" if label else ""
        backup_name = f"sift_backup_{stamp}{suffix}.db"
        backup_path = backups_dir / backup_name
        manifest_path = backups_dir / f"{backup_name}.manifest.json"

        src = self.connect()
        try:
            dst = sqlite3.connect(str(backup_path))
            try:
                src.backup(dst)
                integrity = dst.execute("PRAGMA integrity_check;").fetchone()[0]
                user_version = dst.execute("PRAGMA user_version;").fetchone()[0]
            finally:
                dst.close()
        finally:
            src.close()

        set_private_file_permissions(backup_path)
        sha256 = _sha256_file(backup_path)
        size_bytes = backup_path.stat().st_size
        manifest = {
            "version": 1,
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "source_db": str(self.db_path),
            "backup_file": backup_path.name,
            "sha256": sha256,
            "size_bytes": size_bytes,
            "integrity_check": integrity,
            "schema_user_version": int(user_version),
        }
        atomic_write_text(manifest_path, json.dumps(manifest, indent=2) + "\n")
        return {
            "backup_path": str(backup_path),
            "manifest_path": str(manifest_path),
            **manifest,
        }

    def restore(self, backup_path: Path, verify_manifest: bool = True) -> dict[str, Any]:
        """Verify SHA-256 manifest + SQLite integrity, then atomically restore database."""
        backup_path = backup_path.expanduser().resolve()
        if not backup_path.exists():
            raise SiftError(
                ErrorCode.NOT_FOUND,
                f"Backup file not found: {backup_path}",
                {"backup_path": str(backup_path)},
            )

        manifest_path = backup_path.with_name(f"{backup_path.name}.manifest.json")
        actual_sha = _sha256_file(backup_path)
        if verify_manifest:
            if not manifest_path.exists():
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    f"Backup manifest missing: {manifest_path}",
                    {"manifest_path": str(manifest_path)},
                )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            expected_sha = manifest.get("sha256")
            if expected_sha != actual_sha:
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    "Backup SHA-256 checksum mismatch; aborting restore.",
                    {"expected": expected_sha, "actual": actual_sha},
                )

        # Verify SQLite integrity of backup before touching live DB
        check_conn = sqlite3.connect(str(backup_path))
        try:
            integrity = check_conn.execute("PRAGMA integrity_check;").fetchone()[0]
            if integrity != "ok":
                raise SiftError(
                    ErrorCode.DATABASE_ERROR,
                    f"Backup failed integrity_check: {integrity}",
                )
        finally:
            check_conn.close()

        ensure_private_dir(self.db_path.parent)
        staged = self.db_path.with_name(f".{self.db_path.name}.restore.{os.getpid()}")
        shutil.copy2(backup_path, staged)
        set_private_file_permissions(staged)

        # Remove stale WAL/SHM sidecars before swapping in restored DB
        for ext in ("-wal", "-shm"):
            sidecar = Path(f"{self.db_path}{ext}")
            if sidecar.exists():
                try:
                    sidecar.unlink()
                except OSError:
                    pass

        os.replace(staged, self.db_path)
        set_private_file_permissions(self.db_path)
        # Re-open to re-enable WAL & verify
        health = self.health_check()
        return {
            "restored_from": str(backup_path),
            "db_path": str(self.db_path),
            "sha256": actual_sha,
            "health": health,
        }


def _split_sql_statements(sql: str) -> list[str]:
    """Split a SQL migration script into individual executable statements."""
    statements: list[str] = []
    buf: list[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        joined = "\n".join(buf)
        if sqlite3.complete_statement(joined):
            stmt = joined.strip()
            if stmt:
                statements.append(stmt)
            buf = []
    if buf:
        rem = "\n".join(buf).strip()
        if rem:
            statements.append(rem)
    return statements
