"""Private Git sync engine (`sift sync`) for cross-OS dual-boot & multi-machine state sync."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sift.config import SiftConfig, load_config, save_config
from sift.db import Database
from sift.errors import ErrorCode, SiftError
from sift.installers import resolve_sift_executable
from sift.logging_utils import log_event
from sift.models import utc_now_iso
from sift.paths import (
    SiftPaths,
    atomic_write_text,
    ensure_private_dir,
    set_private_file_permissions,
)
from sift.subprocess_utils import hidden_subprocess_kwargs, resolve_windowless_python

logger = logging.getLogger("sift.sync")
SNAPSHOT_FILENAME = "sift_latest.db"
MANIFEST_FILENAME = "sift_latest.db.manifest.json"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _run_git(
    args: list[str],
    cwd: Path,
    check: bool = False,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout,
            **hidden_subprocess_kwargs(),
        )
    except FileNotFoundError as exc:
        raise SiftError(ErrorCode.VALIDATION_ERROR, "git executable not found on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise SiftError(
            ErrorCode.INTERNAL_ERROR,
            f"git {' '.join(args)} timed out after {timeout}s.",
        ) from exc

    if check and proc.returncode != 0:
        raise SiftError(
            ErrorCode.INTERNAL_ERROR,
            f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()}",
            {"returncode": proc.returncode, "stderr": proc.stderr.strip()},
        )
    return proc


def _export_clean_snapshot(db: Database, target_path: Path) -> dict[str, Any]:
    """Checkpoint WAL and export a clean single-file SQLite snapshot (zero WAL/SHM sidecars)."""
    ensure_private_dir(target_path.parent)
    tmp_path = target_path.with_name(f".{target_path.name}.tmp.{os.getpid()}")
    src = db.connect()
    try:
        # Flush any pending WAL frames into the main DB cleanly before online backup
        src.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        dst = sqlite3.connect(str(tmp_path))
        try:
            src.backup(dst)
            # Switch snapshot journal_mode to DELETE so the committed file is 100% self-contained
            dst.execute("PRAGMA journal_mode = DELETE;")
            integrity = dst.execute("PRAGMA integrity_check;").fetchone()[0]
            user_version = int(dst.execute("PRAGMA user_version;").fetchone()[0])
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()

    if integrity != "ok":
        tmp_path.unlink(missing_ok=True)
        raise SiftError(
            ErrorCode.DATABASE_ERROR,
            f"Exported snapshot failed SQLite integrity_check: {integrity}",
        )

    os.replace(tmp_path, target_path)
    set_private_file_permissions(target_path)
    return {
        "sha256": _sha256_file(target_path),
        "size_bytes": target_path.stat().st_size,
        "integrity_check": integrity,
        "schema_user_version": user_version,
    }


def _compute_local_db_snapshot_sha(db: Database) -> str:
    """Compute a deterministic SHA-256 of the local DB's clean exported snapshot."""
    with tempfile.TemporaryDirectory(prefix="sift_sync_hash_") as td:
        snap = Path(td) / SNAPSHOT_FILENAME
        info = _export_clean_snapshot(db, snap)
        return str(info["sha256"])


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


@contextmanager
def _sync_process_lock(lock_path: Path, timeout_seconds: float = 30.0):
    """Cross-process exclusive lock file so concurrent sync pushes never collide on git."""
    ensure_private_dir(lock_path.parent)
    deadline = time.monotonic() + timeout_seconds
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.close(fd)
            fd = None
            set_private_file_permissions(lock_path)
            break
        except FileExistsError:
            # Reclaim stale lock if owning PID is dead
            try:
                owner_pid = int(lock_path.read_text(encoding="utf-8").strip())
                if not _is_pid_running(owner_pid):
                    lock_path.unlink(missing_ok=True)
                    continue
            except Exception:
                # Stale or half-written lock older than 60s
                try:
                    if time.time() - lock_path.stat().st_mtime > 60:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
            if time.monotonic() >= deadline:
                raise SiftError(
                    ErrorCode.CONFLICT,
                    "Timed out waiting for another sift sync operation to finish.",
                )
            time.sleep(0.1)
    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def schedule_auto_push(paths: SiftPaths, config: SiftConfig) -> bool:
    """Non-blocking debounced auto-push trigger safe to call after local DB writes.

    Touches a tiny dirty marker (~0.1ms) and spawns at most one detached one-shot pusher
    process that waits for writes to settle before running `sift sync push --if-changed`.
    """
    if not config.sync.enabled or not config.sync.auto_push or not config.sync.remote_url:
        return False
    if os.environ.get("SIFT_DISABLE_AUTO_PUSH") == "1":
        return False

    try:
        ensure_private_dir(paths.state_dir)
        atomic_write_text(paths.sync_dirty_marker_path, f"{time.time():.6f}\n")

        # If a debounced pusher process is already alive, touching the marker is enough!
        if paths.sync_push_pid_path.exists():
            try:
                pid = int(paths.sync_push_pid_path.read_text(encoding="utf-8").strip())
                if _is_pid_running(pid):
                    return True
            except Exception:
                pass

        debounce = float(config.sync.auto_push_debounce_seconds)
        cmd = [
            resolve_windowless_python(),
            "-m",
            "sift",
            "--db",
            str(paths.db_path),
            "--config",
            str(paths.config_path),
            "sync",
            "push",
            "--if-changed",
            "--debounce",
            str(debounce),
        ]
        env = dict(os.environ)
        env["SIFT_DISABLE_AUTO_PUSH"] = "1"
        env["SIFT_DATA_DIR"] = str(paths.data_dir)
        env["SIFT_STATE_DIR"] = str(paths.state_dir)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "env": env,
        }
        if os.name == "nt":
            popen_kwargs.update(hidden_subprocess_kwargs(new_process_group=True))
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **popen_kwargs)
        atomic_write_text(paths.sync_push_pid_path, f"{proc.pid}\n")
        return True
    except Exception as exc:
        log_event(logger, logging.WARNING, "Failed to schedule auto-push", error=str(exc))
        return False


def wait_for_debounce(marker_path: Path, debounce_seconds: float, max_wait_seconds: float = 30.0) -> None:
    """Wait until marker_path has remained quiet for debounce_seconds (capped at max_wait_seconds)."""
    if debounce_seconds <= 0:
        return
    start = time.monotonic()
    while True:
        now_wall = time.time()
        elapsed = time.monotonic() - start
        if elapsed >= max_wait_seconds:
            return
        try:
            last_touch = float(marker_path.read_text(encoding="utf-8").strip())
        except Exception:
            try:
                last_touch = marker_path.stat().st_mtime
            except OSError:
                return
        quiet_for = now_wall - last_touch
        if quiet_for >= debounce_seconds:
            return
        remaining = min(debounce_seconds - quiet_for, max_wait_seconds - elapsed)
        time.sleep(max(0.05, min(0.25, remaining)))


class GitSyncService:
    """Synchronizes Sift's local SQLite database across OS boots/machines via a private Git repo."""

    def __init__(self, paths: SiftPaths, db: Database, config: SiftConfig) -> None:
        self.paths = paths
        self.db = db
        self.config = config

    def _load_local_state(self) -> dict[str, Any]:
        if not self.paths.sync_state_path.exists():
            return {}
        try:
            return json.loads(self.paths.sync_state_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_local_state(self, state: dict[str, Any]) -> None:
        atomic_write_text(
            self.paths.sync_state_path,
            json.dumps(state, indent=2) + "\n",
        )

    def _require_configured(self) -> tuple[str, str]:
        cfg = load_config(self.paths.config_path, create_if_missing=True)
        self.config = cfg
        if not cfg.sync.enabled or not cfg.sync.remote_url:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                "Git sync is not configured. Run `sift sync init --remote <private-git-url>` first.",
            )
        return cfg.sync.remote_url, cfg.sync.branch

    def _ensure_local_mirror(self, remote_url: str, branch: str) -> Path:
        repo = self.paths.sync_repo_dir
        ensure_private_dir(repo.parent)
        if not (repo / ".git").exists():
            ensure_private_dir(repo)
            _run_git(["init", "-b", branch], cwd=repo, check=True)
            _run_git(["remote", "add", "origin", remote_url], cwd=repo, check=True)
        else:
            cur = _run_git(["remote", "get-url", "origin"], cwd=repo)
            if cur.returncode != 0:
                _run_git(["remote", "add", "origin", remote_url], cwd=repo, check=True)
            elif cur.stdout.strip() != remote_url:
                _run_git(["remote", "set-url", "origin", remote_url], cwd=repo, check=True)
        return repo

    def _fetch_remote_manifest(self, repo: Path, branch: str) -> tuple[bool, dict[str, Any] | None, str | None]:
        """Fetch origin/<branch> and read its manifest without mutating local sift.db."""
        fetch = _run_git(["fetch", "origin", branch], cwd=repo, check=False)
        if fetch.returncode != 0:
            # Handle brand-new empty remote repo cleanly
            err = (fetch.stderr or fetch.stdout).lower()
            if "couldn't find remote ref" in err or "does not appear" in err:
                return False, None, None
            # Check if remote exists at all with ls-remote
            ls = _run_git(["ls-remote", "--heads", "origin", branch], cwd=repo, check=False)
            if ls.returncode == 0 and not ls.stdout.strip():
                return False, None, None
            raise SiftError(
                ErrorCode.INTERNAL_ERROR,
                f"Failed to fetch sync remote: {(fetch.stderr or fetch.stdout).strip()}",
            )

        rev = _run_git(["rev-parse", "--verify", f"origin/{branch}"], cwd=repo, check=False)
        if rev.returncode != 0:
            return False, None, None
        commit_sha = rev.stdout.strip()

        show = _run_git(["show", f"origin/{branch}:{MANIFEST_FILENAME}"], cwd=repo, check=False)
        if show.returncode != 0:
            return True, None, commit_sha
        try:
            manifest = json.loads(show.stdout)
        except json.JSONDecodeError:
            manifest = None
        return True, manifest, commit_sha

    # ---- Public Operations ----

    def init(
        self,
        remote_url: str,
        branch: str = "main",
        machine_label: str | None = None,
        auto_push: bool | None = None,
        auto_push_debounce_seconds: float | None = None,
    ) -> dict[str, Any]:
        if not remote_url or not remote_url.strip():
            raise SiftError(ErrorCode.VALIDATION_ERROR, "remote_url is required.")
        cfg = load_config(self.paths.config_path, create_if_missing=True)
        cfg.sync.enabled = True
        cfg.sync.remote_url = remote_url.strip()
        cfg.sync.branch = branch.strip() or "main"
        if machine_label:
            cfg.sync.machine_label = machine_label.strip()
        if auto_push is not None:
            cfg.sync.auto_push = bool(auto_push)
        if auto_push_debounce_seconds is not None:
            cfg.sync.auto_push_debounce_seconds = float(auto_push_debounce_seconds)
        save_config(cfg, self.paths.config_path)
        self.config = cfg

        repo = self._ensure_local_mirror(cfg.sync.remote_url, cfg.sync.branch)
        remote_has_branch, remote_manifest, commit_sha = self._fetch_remote_manifest(
            repo, cfg.sync.branch
        )

        next_action = (
            "Remote already contains a Sift snapshot. Run `sift sync pull` to load it locally."
            if remote_manifest is not None
            else "Remote is empty. Run `sift sync push` to publish your initial Sift snapshot."
        )
        return {
            "configured": True,
            "remote_url": cfg.sync.remote_url,
            "branch": cfg.sync.branch,
            "machine_label": cfg.sync.machine_label,
            "sync_repo_dir": str(repo),
            "remote_has_branch": remote_has_branch,
            "remote_commit": commit_sha,
            "remote_manifest": remote_manifest,
            "next_action": next_action,
        }

    def status(self, offline: bool = False) -> dict[str, Any]:
        cfg = load_config(self.paths.config_path, create_if_missing=True)
        self.config = cfg
        local_state = self._load_local_state()
        if not cfg.sync.enabled or not cfg.sync.remote_url:
            return {
                "enabled": False,
                "state": "disabled",
                "remote_url": None,
                "branch": cfg.sync.branch,
                "machine_label": cfg.sync.machine_label,
                "local_state": local_state,
            }

        repo = self._ensure_local_mirror(cfg.sync.remote_url, cfg.sync.branch)
        remote_manifest = None
        remote_commit = None
        remote_has_branch = False

        if not offline:
            remote_has_branch, remote_manifest, remote_commit = self._fetch_remote_manifest(
                repo, cfg.sync.branch
            )
        else:
            rev = _run_git(["rev-parse", "--verify", f"origin/{cfg.sync.branch}"], cwd=repo)
            if rev.returncode == 0:
                remote_has_branch = True
                remote_commit = rev.stdout.strip()
                show = _run_git(["show", f"origin/{cfg.sync.branch}:{MANIFEST_FILENAME}"], cwd=repo)
                if show.returncode == 0:
                    try:
                        remote_manifest = json.loads(show.stdout)
                    except json.JSONDecodeError:
                        pass

        local_sha = _compute_local_db_snapshot_sha(self.db)
        last_sha = local_state.get("last_synced_sha256")
        last_remote_sha = local_state.get("last_remote_sha256") or last_sha
        local_gen = int(local_state.get("last_synced_generation") or 0)
        remote_gen = int((remote_manifest or {}).get("sync_generation") or 0)
        remote_sha = (remote_manifest or {}).get("sha256")

        local_changed = last_sha is None or local_sha != last_sha
        remote_ahead = remote_manifest is not None and (
            remote_gen > local_gen
            or (remote_sha is not None and remote_sha != last_remote_sha and remote_gen >= local_gen)
        )

        if remote_manifest is None:
            sync_state = "remote_empty"
        elif not local_changed and not remote_ahead:
            sync_state = "in_sync"
        elif local_changed and not remote_ahead:
            sync_state = "local_ahead"
        elif not local_changed and remote_ahead:
            sync_state = "remote_ahead"
        else:
            sync_state = "diverged"

        return {
            "enabled": True,
            "state": sync_state,
            "remote_url": cfg.sync.remote_url,
            "branch": cfg.sync.branch,
            "machine_label": cfg.sync.machine_label,
            "auto_push": cfg.sync.auto_push,
            "auto_push_debounce_seconds": cfg.sync.auto_push_debounce_seconds,
            "local_db_sha256": local_sha,
            "local_generation": local_gen,
            "remote_generation": remote_gen,
            "remote_has_branch": remote_has_branch,
            "remote_commit": remote_commit,
            "remote_manifest": remote_manifest,
            "local_state": local_state,
        }

    def push(
        self,
        force: bool = False,
        if_changed: bool = False,
        debounce_seconds: float = 0.0,
    ) -> dict[str, Any]:
        if debounce_seconds > 0:
            wait_for_debounce(self.paths.sync_dirty_marker_path, debounce_seconds)

        with _sync_process_lock(self.paths.sync_lock_path):
            try:
                return self._push_locked(force=force, if_changed=if_changed)
            finally:
                # Clear our PID marker if we were the debounced helper
                if self.paths.sync_push_pid_path.exists():
                    try:
                        if self.paths.sync_push_pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                            self.paths.sync_push_pid_path.unlink(missing_ok=True)
                    except OSError:
                        pass

    def _push_locked(self, force: bool = False, if_changed: bool = False) -> dict[str, Any]:
        remote_url, branch = self._require_configured()
        repo = self._ensure_local_mirror(remote_url, branch)
        local_state = self._load_local_state()

        remote_has_branch, remote_manifest, _ = self._fetch_remote_manifest(repo, branch)
        local_gen = int(local_state.get("last_synced_generation") or 0)
        remote_gen = int((remote_manifest or {}).get("sync_generation") or 0)

        if remote_manifest is not None and remote_gen > local_gen and not force:
            raise SiftError(
                ErrorCode.CONFLICT,
                (
                    f"Sync conflict: remote is at generation {remote_gen} "
                    f"(pushed by {remote_manifest.get('source_machine_label')} at {remote_manifest.get('pushed_at')}), "
                    f"while this OS last synced generation {local_gen}. "
                    "Run `sift sync pull` first or re-run with `--force` to overwrite remote."
                ),
                {
                    "local_generation": local_gen,
                    "remote_generation": remote_gen,
                    "remote_manifest": remote_manifest,
                },
            )

        # Align local mirror branch to remote (or start fresh orphan/initial branch)
        if remote_has_branch:
            _run_git(["checkout", "-B", branch, f"origin/{branch}"], cwd=repo, check=True)
        else:
            _run_git(["checkout", "-B", branch], cwd=repo, check=True)

        snap_path = repo / SNAPSHOT_FILENAME
        manifest_path = repo / MANIFEST_FILENAME
        gitignore_path = repo / ".gitignore"

        export_info = _export_clean_snapshot(self.db, snap_path)
        new_sha = str(export_info["sha256"])

        if (
            if_changed
            and remote_manifest is not None
            and remote_manifest.get("sha256") == new_sha
            and local_state.get("last_synced_sha256") == new_sha
        ):
            return {
                "pushed": False,
                "skipped": True,
                "reason": "no_changes",
                "generation": remote_gen,
                "sha256": new_sha,
            }

        next_gen = max(local_gen, remote_gen) + 1
        now = utc_now_iso()
        manifest = {
            "version": 1,
            "sync_generation": next_gen,
            "pushed_at": now,
            "source_os": platform.system().lower(),
            "source_host": platform.node(),
            "source_machine_label": self.config.sync.machine_label,
            "snapshot_file": SNAPSHOT_FILENAME,
            "sha256": new_sha,
            "parent_sha256": (remote_manifest or {}).get("sha256"),
            "size_bytes": export_info["size_bytes"],
            "integrity_check": export_info["integrity_check"],
            "schema_user_version": export_info["schema_user_version"],
        }
        atomic_write_text(manifest_path, json.dumps(manifest, indent=2) + "\n")
        atomic_write_text(gitignore_path, "*.db-wal\n*.db-shm\n*.tmp\n")

        _run_git(["add", SNAPSHOT_FILENAME, MANIFEST_FILENAME, ".gitignore"], cwd=repo, check=True)
        msg = f"sift sync gen {next_gen} from {self.config.sync.machine_label} ({now})"
        _run_git(
            [
                "-c",
                "commit.gpgsign=false",
                "-c",
                f"user.name=Sift Sync ({self.config.sync.machine_label})",
                "-c",
                "user.email=sift-sync@local",
                "commit",
                "-m",
                msg,
            ],
            cwd=repo,
            check=True,
        )

        push_args = ["push", "-u", "origin", branch]
        if force:
            push_args.insert(1, "--force-with-lease")
        _run_git(push_args, cwd=repo, check=True)
        commit_sha = _run_git(["rev-parse", "HEAD"], cwd=repo, check=True).stdout.strip()

        self._save_local_state(
            {
                "last_synced_sha256": new_sha,
                "last_synced_generation": next_gen,
                "last_commit_sha": commit_sha,
                "last_action": "push",
                "last_synced_at": now,
                "machine_label": self.config.sync.machine_label,
            }
        )
        return {
            "pushed": True,
            "skipped": False,
            "generation": next_gen,
            "commit_sha": commit_sha,
            "sha256": new_sha,
            "size_bytes": export_info["size_bytes"],
            "machine_label": self.config.sync.machine_label,
            "remote_url": remote_url,
            "branch": branch,
        }

    def pull(self, force: bool = False, if_newer: bool = False) -> dict[str, Any]:
        with _sync_process_lock(self.paths.sync_lock_path):
            return self._pull_locked(force=force, if_newer=if_newer)

    def _pull_locked(self, force: bool = False, if_newer: bool = False) -> dict[str, Any]:
        remote_url, branch = self._require_configured()
        repo = self._ensure_local_mirror(remote_url, branch)
        local_state = self._load_local_state()

        remote_has_branch, remote_manifest, commit_sha = self._fetch_remote_manifest(repo, branch)
        if not remote_has_branch or remote_manifest is None:
            if if_newer:
                return {
                    "pulled": False,
                    "skipped": True,
                    "reason": "remote_empty",
                }
            raise SiftError(
                ErrorCode.NOT_FOUND,
                f"Remote '{remote_url}' branch '{branch}' does not contain a Sift snapshot yet.",
            )

        local_gen = int(local_state.get("last_synced_generation") or 0)
        remote_gen = int(remote_manifest.get("sync_generation") or 0)
        remote_sha = str(remote_manifest.get("sha256") or "")

        if if_newer and remote_gen <= local_gen and self.paths.db_path.exists():
            return {
                "pulled": False,
                "skipped": True,
                "reason": "up_to_date",
                "local_generation": local_gen,
                "remote_generation": remote_gen,
            }

        # Check for local unsynced changes before overwriting
        last_sha = local_state.get("last_synced_sha256")
        if not force and last_sha is not None and self.paths.db_path.exists():
            current_local_sha = _compute_local_db_snapshot_sha(self.db)
            if current_local_sha != last_sha and current_local_sha != remote_sha:
                raise SiftError(
                    ErrorCode.CONFLICT,
                    (
                        "Local Sift database has unsynced changes since last sync. "
                        "Run `sift sync push` first or re-run `sift sync pull --force` "
                        "(a local safety backup is always saved before overwriting)."
                    ),
                    {
                        "local_sha256": current_local_sha,
                        "last_synced_sha256": last_sha,
                        "remote_sha256": remote_sha,
                    },
                )

        _run_git(["checkout", "-B", branch, f"origin/{branch}"], cwd=repo, check=True)
        snap_path = repo / SNAPSHOT_FILENAME
        manifest_path = repo / MANIFEST_FILENAME
        if not snap_path.exists() or not manifest_path.exists():
            raise SiftError(
                ErrorCode.NOT_FOUND,
                "Sync snapshot or manifest missing from fetched branch.",
            )

        # Verify SHA-256 + integrity BEFORE touching live local DB
        actual_sha = _sha256_file(snap_path)
        if actual_sha != remote_sha:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                "Sync snapshot SHA-256 mismatch; aborting pull.",
                {"expected": remote_sha, "actual": actual_sha},
            )

        safety_backup = None
        if self.config.sync.auto_backup_before_pull and self.paths.db_path.exists():
            safety_backup = self.db.backup(self.paths.backups_dir, label="pre-sync-pull")

        # Atomically restore into local sift.db
        restore_info = self.db.restore(snap_path, verify_manifest=True)
        # Ensure local schema is up-to-date, deactivate stale sessions, and reconcile foreign-machine running/queued jobs
        self.db.initialize()
        reconcile_now = utc_now_iso()
        local_machine = self.config.sync.machine_label

        def _post_pull_reconcile(conn: Any) -> None:
            conn.execute(
                "UPDATE agent_sessions SET status = 'inactive' WHERE status = 'active'"
            )
            # Reconcile jobs that were running on another machine/OS (or legacy rows without machine_label)
            interrupted_rows = conn.execute(
                """
                SELECT id, task_id, job_type
                FROM dispatch_jobs
                WHERE status = 'running'
                  AND (machine_label IS NULL OR machine_label != ?)
                """,
                (local_machine,),
            ).fetchall()
            conn.execute(
                """
                UPDATE dispatch_jobs
                SET status = 'failed',
                    error_code = 'CROSS_OS_INTERRUPTED',
                    error_message = 'Job was still running on another OS/machine when state was synced.',
                    finished_at = COALESCE(finished_at, ?),
                    updated_at = ?
                WHERE status = 'running'
                  AND (machine_label IS NULL OR machine_label != ?)
                """,
                (reconcile_now, reconcile_now, local_machine),
            )
            # Also mark foreign-machine queued workspace_verify jobs interrupted so this OS doesn't run them against foreign paths
            foreign_verify_rows = conn.execute(
                """
                SELECT id, task_id
                FROM dispatch_jobs
                WHERE status = 'queued'
                  AND job_type = 'workspace_verify'
                  AND machine_label IS NOT NULL AND machine_label != ?
                """,
                (local_machine,),
            ).fetchall()
            conn.execute(
                """
                UPDATE dispatch_jobs
                SET status = 'failed',
                    error_code = 'CROSS_OS_INTERRUPTED',
                    error_message = 'Verification job was queued on another OS/machine before sync.',
                    finished_at = COALESCE(finished_at, ?),
                    updated_at = ?
                WHERE status = 'queued'
                  AND job_type = 'workspace_verify'
                  AND machine_label IS NOT NULL AND machine_label != ?
                """,
                (reconcile_now, reconcile_now, local_machine),
            )
            # Clear stale 'pending' check_status on tasks whose verify job was just interrupted
            affected_task_ids = {
                r["task_id"]
                for r in [*interrupted_rows, *foreign_verify_rows]
                if r["task_id"] is not None
            }
            for tid in affected_task_ids:
                conn.execute(
                    """
                    UPDATE tasks
                    SET check_status = 'interrupted', updated_at = ?
                    WHERE id = ? AND check_status = 'pending'
                    """,
                    (reconcile_now, tid),
                )

        self.db.run_write(_post_pull_reconcile)

        # Record post-restore deterministic snapshot SHA so `sift sync status` immediately reads `in_sync`
        post_pull_sha = _compute_local_db_snapshot_sha(self.db)
        now = utc_now_iso()
        self._save_local_state(
            {
                "last_synced_sha256": post_pull_sha,
                "last_remote_sha256": remote_sha,
                "last_synced_generation": remote_gen,
                "last_commit_sha": commit_sha,
                "last_action": "pull",
                "last_synced_at": now,
                "pulled_from_machine": remote_manifest.get("source_machine_label"),
            }
        )
        return {
            "pulled": True,
            "skipped": False,
            "generation": remote_gen,
            "commit_sha": commit_sha,
            "sha256": remote_sha,
            "pulled_from": remote_manifest.get("source_machine_label"),
            "safety_backup": safety_backup["backup_path"] if safety_backup else None,
            "health": restore_info["health"],
        }

    def generate_bootstrap(
        self,
        *,
        apply: bool = False,
        push: bool = True,
        sift_repo_url: str | None = None,
        sift_ref: str | None = None,
        linux_install_dir: str = "$HOME/repos/sift",
        windows_install_dir: str = "$HOME\\Documents\\repos\\sift",
    ) -> dict[str, Any]:
        """Generate (and optionally commit + push) personal bootstrap.sh / bootstrap.ps1 into the private sync repo."""
        remote_url, branch = self._require_configured()
        detected = detect_sift_repo_source()
        resolved_repo_url = (sift_repo_url or detected.get("repo_url") or "").strip()
        if not resolved_repo_url:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                "Could not auto-detect the Sift git repository URL. Pass --sift-repo <git_url>.",
            )
        resolved_ref = (sift_ref or detected.get("commit_sha") or "main").strip()

        cfg = load_config(self.paths.config_path, create_if_missing=True)
        has_watch_gui = bool(
            shutil.which("sift-watch")
            or (Path.home() / ".cargo" / "bin" / ("sift-watch.exe" if os.name == "nt" else "sift-watch")).is_file()
        )
        sh_content = render_private_bootstrap_sh(
            sift_repo_url=resolved_repo_url,
            sift_ref=resolved_ref,
            sync_remote_url=remote_url,
            sync_branch=branch,
            sync_auto_push=cfg.sync.auto_push,
            worker_enabled=cfg.worker.enabled,
            allow_edits="workspace_edit" in cfg.worker.allowed_job_types,
            worker_agents=list(cfg.worker.allowed_agents),
            max_discussion_rounds=cfg.worker.max_discussion_rounds,
            install_watch_gui=has_watch_gui,
            install_dir=linux_install_dir,
        )
        ps1_content = render_private_bootstrap_ps1(
            sift_repo_url=resolved_repo_url,
            sift_ref=resolved_ref,
            sync_remote_url=remote_url,
            sync_branch=branch,
            sync_auto_push=cfg.sync.auto_push,
            worker_enabled=cfg.worker.enabled,
            allow_edits="workspace_edit" in cfg.worker.allowed_job_types,
            worker_agents=list(cfg.worker.allowed_agents),
            max_discussion_rounds=cfg.worker.max_discussion_rounds,
            install_watch_gui=has_watch_gui,
            install_dir=windows_install_dir,
        )

        committed = False
        pushed = False
        commit_sha: str | None = None

        if apply:
            with _sync_process_lock(self.paths.sync_lock_path):
                repo = self._ensure_local_mirror(remote_url, branch)
                remote_has_branch, _, _ = self._fetch_remote_manifest(repo, branch)
                if remote_has_branch:
                    _run_git(["checkout", "-B", branch, f"origin/{branch}"], cwd=repo, check=True)
                else:
                    _run_git(["checkout", "-B", branch], cwd=repo, check=True)

                sh_path = repo / "bootstrap.sh"
                ps1_path = repo / "bootstrap.ps1"
                gitattributes_path = repo / ".gitattributes"

                # Write bootstrap.sh strictly with LF line endings
                with sh_path.open("w", encoding="utf-8", newline="\n") as f:
                    f.write(sh_content)
                set_private_file_permissions(sh_path)
                atomic_write_text(ps1_path, ps1_content)

                existing_attr = (
                    gitattributes_path.read_text(encoding="utf-8") if gitattributes_path.exists() else ""
                )
                attr_lines = [ln for ln in existing_attr.splitlines() if ln.strip()]
                if "*.sh text eol=lf" not in attr_lines:
                    attr_lines.append("*.sh text eol=lf")
                with gitattributes_path.open("w", encoding="utf-8", newline="\n") as f:
                    f.write("\n".join(attr_lines) + "\n")

                _run_git(["add", "bootstrap.sh", "bootstrap.ps1", ".gitattributes"], cwd=repo, check=True)
                _run_git(["update-index", "--chmod=+x", "bootstrap.sh"], cwd=repo, check=True)

                diff_check = _run_git(["diff", "--cached", "--quiet"], cwd=repo, check=False)
                if diff_check.returncode != 0:
                    now = utc_now_iso()
                    msg = f"sift bootstrap update (pin {resolved_ref[:12]}) from {cfg.sync.machine_label} ({now})"
                    _run_git(
                        [
                            "-c",
                            "commit.gpgsign=false",
                            "-c",
                            f"user.name=Sift Sync ({cfg.sync.machine_label})",
                            "-c",
                            "user.email=sift-sync@local",
                            "commit",
                            "-m",
                            msg,
                        ],
                        cwd=repo,
                        check=True,
                    )
                    committed = True
                commit_sha = _run_git(["rev-parse", "HEAD"], cwd=repo, check=False).stdout.strip() or None

                if push and (committed or not remote_has_branch):
                    _run_git(["push", "-u", "origin", branch], cwd=repo, check=True)
                    pushed = True

        return {
            "applied": bool(apply),
            "dry_run": not apply,
            "committed": committed,
            "pushed": pushed,
            "commit_sha": commit_sha,
            "remote_url": remote_url,
            "branch": branch,
            "sift_repo_url": resolved_repo_url,
            "sift_ref": resolved_ref,
            "files": {
                "bootstrap.sh": sh_content,
                "bootstrap.ps1": ps1_content,
            },
            "next_steps": [
                f"Linux/macOS (e.g. Fedora): git clone {remote_url} ~/sift-state && ~/sift-state/bootstrap.sh",
                f"Windows (PowerShell): git clone {remote_url} $HOME\\sift-state; & $HOME\\sift-state\\bootstrap.ps1",
            ],
        }


def detect_sift_repo_source() -> dict[str, str | None]:
    """Detect the Git remote URL and current HEAD commit SHA of the installed Sift repository."""
    candidate = Path(__file__).resolve().parents[2]
    if not (candidate / ".git").exists():
        return {"repo_root": None, "repo_url": None, "commit_sha": None, "branch": None}
    url_proc = _run_git(["remote", "get-url", "origin"], cwd=candidate, check=False)
    sha_proc = _run_git(["rev-parse", "HEAD"], cwd=candidate, check=False)
    br_proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=candidate, check=False)
    return {
        "repo_root": str(candidate),
        "repo_url": url_proc.stdout.strip() if url_proc.returncode == 0 else None,
        "commit_sha": sha_proc.stdout.strip() if sha_proc.returncode == 0 else None,
        "branch": br_proc.stdout.strip() if br_proc.returncode == 0 else None,
    }


def _sh_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def render_private_bootstrap_sh(
    *,
    sift_repo_url: str,
    sift_ref: str,
    sync_remote_url: str,
    sync_branch: str,
    sync_auto_push: bool,
    worker_enabled: bool,
    allow_edits: bool,
    worker_agents: list[str],
    max_discussion_rounds: int = 3,
    install_watch_gui: bool = True,
    install_dir: str = "$HOME/repos/sift",
) -> str:
    """Render a personal Linux/macOS bootstrap script stored inside the user's private sync repo."""
    lines = [
        "#!/usr/bin/env bash",
        "# Personal Sift Bootstrap Script (stored in your PRIVATE sift-state repo)",
        "# Installs the exact pinned Sift build and connects this OS to your private sync repo.",
        "# Extra flags passed to ./bootstrap.sh are forwarded directly to scripts/install.sh.",
        "",
        "set -euo pipefail",
        "",
        f"SIFT_REPO_URL=\"${{SIFT_REPO_URL:-{sift_repo_url}}}\"",
        f"SIFT_REF=\"${{SIFT_REF:-{sift_ref}}}\"",
        f"SIFT_INSTALL_DIR=\"${{SIFT_INSTALL_DIR:-{install_dir}}}\"",
        f"SIFT_SYNC_REMOTE=\"${{SIFT_SYNC_REMOTE:-{sync_remote_url}}}\"",
        f"SIFT_SYNC_BRANCH=\"${{SIFT_SYNC_BRANCH:-{sync_branch}}}\"",
        "",
        "if [[ -z \"${SIFT_WORKSPACE_BASE:-}\" ]]; then",
        "  if [[ -d \"$HOME/repos\" ]]; then",
        "    SIFT_WORKSPACE_BASE=\"$HOME/repos\"",
        "  else",
        "    SIFT_WORKSPACE_BASE=\"$HOME\"",
        "  fi",
        "fi",
        "",
        "mkdir -p \"$(dirname \"$SIFT_INSTALL_DIR\")\"",
        "if [[ ! -d \"$SIFT_INSTALL_DIR/.git\" ]]; then",
        "  echo \"==> Cloning exact Sift repository into $SIFT_INSTALL_DIR\"",
        "  git clone \"$SIFT_REPO_URL\" \"$SIFT_INSTALL_DIR\"",
        "else",
        "  echo \"==> Fetching latest refs in $SIFT_INSTALL_DIR\"",
        "  git -C \"$SIFT_INSTALL_DIR\" fetch --all --tags",
        "fi",
        "",
        "if [[ -n \"$(git -C \"$SIFT_INSTALL_DIR\" status --porcelain)\" ]]; then",
        "  echo \"Warning: $SIFT_INSTALL_DIR has local uncommitted changes; skipping checkout of $SIFT_REF.\" >&2",
        "else",
        "  echo \"==> Checking out pinned Sift ref: $SIFT_REF\"",
        "  git -C \"$SIFT_INSTALL_DIR\" checkout \"$SIFT_REF\"",
        "fi",
        "",
        "INSTALL_ARGS=(",
        "  --sync-remote \"$SIFT_SYNC_REMOTE\"",
        "  --sync-branch \"$SIFT_SYNC_BRANCH\"",
    ]
    if not sync_auto_push:
        lines.append("  --no-auto-push")
    if worker_enabled:
        lines.append("  --enable-worker")
        if allow_edits:
            lines.append("  --allow-edits")
        for agent in worker_agents:
            lines.append(f"  --agent {_sh_single_quote(agent)}")
        if max_discussion_rounds > 0:
            lines.append(f"  --max-rounds {int(max_discussion_rounds)}")
        lines.append("  --workspace-base \"$SIFT_WORKSPACE_BASE\"")
    if install_watch_gui:
        lines.append("  --watch-gui")
    lines.extend(
        [
            ")",
            "",
            "exec bash \"$SIFT_INSTALL_DIR/scripts/install.sh\" \"${INSTALL_ARGS[@]}\" \"$@\"",
            "",
        ]
    )
    return "\n".join(lines)


def render_private_bootstrap_ps1(
    *,
    sift_repo_url: str,
    sift_ref: str,
    sync_remote_url: str,
    sync_branch: str,
    sync_auto_push: bool,
    worker_enabled: bool,
    allow_edits: bool,
    worker_agents: list[str],
    max_discussion_rounds: int = 3,
    install_watch_gui: bool = True,
    install_dir: str = "$HOME\\Documents\\repos\\sift",
) -> str:
    """Render a personal Windows PowerShell bootstrap script stored inside the user's private sync repo."""
    lines = [
        "# Personal Sift Bootstrap Script (stored in your PRIVATE sift-state repo)",
        "# Installs the exact pinned Sift build and connects Windows to your private sync repo.",
        "",
        "[CmdletBinding()]",
        "param(",
        f"  [string]$SiftRepoUrl = {_ps_single_quote(sift_repo_url)},",
        f"  [string]$SiftRef = {_ps_single_quote(sift_ref)},",
        f"  [string]$InstallDir = \"{install_dir}\",",
        f"  [string]$SyncRemote = {_ps_single_quote(sync_remote_url)},",
        f"  [string]$SyncBranch = {_ps_single_quote(sync_branch)},",
        "  [string]$SyncLabel = 'windows-11',",
        "  [string]$WorkspaceBase = '',",
        "  [switch]$DryRun",
        ")",
        "",
        "Set-StrictMode -Version Latest",
        "$ErrorActionPreference = 'Stop'",
        "",
        "if (-not $WorkspaceBase) {",
        "  $defaultRepos = Join-Path $HOME 'Documents\\repos'",
        "  $WorkspaceBase = if (Test-Path $defaultRepos) { $defaultRepos } else { $HOME }",
        "}",
        "",
        "$parentDir = Split-Path -Parent $InstallDir",
        "if ($parentDir -and -not (Test-Path $parentDir)) {",
        "  New-Item -ItemType Directory -Path $parentDir -Force | Out-Null",
        "}",
        "",
        "if (-not (Test-Path (Join-Path $InstallDir '.git'))) {",
        "  Write-Host \"==> Cloning exact Sift repository into $InstallDir\"",
        "  git clone $SiftRepoUrl $InstallDir",
        "  if ($LASTEXITCODE -ne 0) { throw 'git clone failed.' }",
        "} else {",
        "  Write-Host \"==> Fetching latest refs in $InstallDir\"",
        "  git -C $InstallDir fetch --all --tags",
        "  if ($LASTEXITCODE -ne 0) { throw 'git fetch failed.' }",
        "}",
        "",
        "$dirty = git -C $InstallDir status --porcelain",
        "if ($dirty) {",
        "  Write-Warning \"$InstallDir has local uncommitted changes; skipping checkout of $SiftRef.\"",
        "} else {",
        "  Write-Host \"==> Checking out pinned Sift ref: $SiftRef\"",
        "  git -C $InstallDir checkout $SiftRef",
        "  if ($LASTEXITCODE -ne 0) { throw \"git checkout $SiftRef failed.\" }",
        "}",
        "",
        "$installParams = @{",
        "  SyncRemote = $SyncRemote",
        "  SyncBranch = $SyncBranch",
        "  SyncLabel  = $SyncLabel",
    ]
    if not sync_auto_push:
        lines.append("  NoAutoPush = $true")
    if worker_enabled:
        lines.append("  EnableWorker = $true")
        if allow_edits:
            lines.append("  AllowEdits = $true")
        if worker_agents:
            agents_ps = ", ".join(_ps_single_quote(a) for a in worker_agents)
            lines.append(f"  Agent = @({agents_ps})")
        if max_discussion_rounds > 0:
            lines.append(f"  MaxRounds = {int(max_discussion_rounds)}")
        lines.append("  WorkspaceBase = $WorkspaceBase")
    if install_watch_gui:
        lines.append("  WatchGui = 'yes'")
    lines.extend(
        [
            "}",
            "if ($DryRun) { $installParams['DryRun'] = $true }",
            "",
            "& (Join-Path $InstallDir 'scripts\\install.ps1') @installParams",
            "",
        ]
    )
    return "\n".join(lines)


# ---- Cross-Platform OS Auto-Sync Hook Generators (Fedora systemd + Windows PowerShell/Task Scheduler) ----


def render_linux_sync_systemd_unit(paths: SiftPaths, sift_bin: str | None = None) -> str:
    exe = sift_bin or resolve_sift_executable()
    return (
        "[Unit]\n"
        "Description=Sift Automatic Login Pull / Shutdown Push Git Sync\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=true\n"
        f'ExecStart="{exe}" --db "{paths.db_path}" --config "{paths.config_path}" sync pull --if-newer\n'
        f'ExecStop="{exe}" --db "{paths.db_path}" --config "{paths.config_path}" sync push --if-changed\n'
        "UMask=0077\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def render_windows_sync_scripts(paths: SiftPaths, sift_bin: str | None = None) -> dict[str, str]:
    exe = sift_bin or resolve_sift_executable()
    login_ps1 = (
        "# Sift Windows Logon Sync Hook — pulls latest Sift state from private Git sync repo\n"
        f'& "{exe}" --db "{paths.db_path}" --config "{paths.config_path}" sync pull --if-newer\n'
    )
    logout_ps1 = (
        "# Sift Windows Shutdown/Logoff Sync Hook — pushes local Sift changes before reboot\n"
        f'& "{exe}" --db "{paths.db_path}" --config "{paths.config_path}" sync push --if-changed\n'
    )
    return {"login": login_ps1, "logout": logout_ps1}


def install_sync_hooks(
    paths: SiftPaths,
    apply: bool = False,
    sift_bin: str | None = None,
    home_dir: Path | None = None,
    target_os: str | None = None,
) -> dict[str, Any]:
    """Generate (and optionally write) OS-appropriate login/shutdown auto-sync hooks."""
    resolved_os = (target_os or ("windows" if os.name == "nt" else "linux")).lower()
    home = (home_dir or Path.home()).expanduser().resolve()

    if resolved_os == "linux":
        unit_path = home / ".config" / "systemd" / "user" / "sift-sync.service"
        content = render_linux_sync_systemd_unit(paths, sift_bin=sift_bin)
        daemon_reloaded = False
        if apply:
            ensure_private_dir(unit_path.parent)
            atomic_write_text(unit_path, content)
            if os.name == "posix" and shutil.which("systemctl"):
                res = subprocess.run(
                    ["systemctl", "--user", "daemon-reload"],
                    capture_output=True,
                    check=False,
                )
                daemon_reloaded = res.returncode == 0
        return {
            "platform": "linux",
            "applied": bool(apply),
            "dry_run": not apply,
            "files": {str(unit_path): content},
            "daemon_reloaded": daemon_reloaded,
            "next_steps": [
                "systemctl --user enable --now sift-sync.service",
                "systemctl --user status sift-sync.service",
            ],
        }

    hooks_dir = paths.config_dir / "hooks"
    scripts = render_windows_sync_scripts(paths, sift_bin=sift_bin)
    login_path = hooks_dir / "sift-sync-login.ps1"
    logout_path = hooks_dir / "sift-sync-logout.ps1"
    if apply:
        ensure_private_dir(hooks_dir)
        atomic_write_text(login_path, scripts["login"])
        atomic_write_text(logout_path, scripts["logout"])
    pyw = resolve_windowless_python()
    if Path(pyw).name.lower() == "pythonw.exe":
        logon_tr = f'\\"{pyw}\\" -m sift --db \\"{paths.db_path}\\" --config \\"{paths.config_path}\\" sync pull --if-newer'
    else:
        logon_tr = f'powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File \\"{login_path}\\"'
    return {
        "platform": "windows",
        "applied": bool(apply),
        "dry_run": not apply,
        "files": {
            str(login_path): scripts["login"],
            str(logout_path): scripts["logout"],
        },
        "next_steps": [
            f'schtasks /Create /TN "SiftSyncOnLogon" /SC ONLOGON /RL LIMITED /F /TR "{logon_tr}"',
            f'Run before rebooting into Fedora: powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{logout_path}" (or `sift sync push`)',
        ],
    }
