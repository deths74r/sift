"""Cross-platform XDG/Windows path resolution and restrictive permission helpers."""

from __future__ import annotations

import os
import random
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path


def is_posix() -> bool:
    return os.name == "posix"


def ensure_private_dir(path: Path) -> Path:
    """Create directory if needed and apply 0700 permissions on POSIX."""
    path.mkdir(parents=True, exist_ok=True)
    if is_posix():
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def set_private_file_permissions(path: Path) -> None:
    """Apply 0600 permissions on POSIX."""
    if is_posix() and path.exists():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def check_private_permissions(path: Path, is_dir: bool) -> dict[str, object]:
    """Check whether path has restrictive permissions on POSIX or user-profile storage on Windows."""
    if not path.exists():
        return {"path": str(path), "exists": False, "ok": False, "mode": None}
    if not is_posix():
        return {
            "path": str(path),
            "exists": True,
            "ok": True,
            "mode": "windows-user-acl",
        }
    mode = stat.S_IMODE(path.stat().st_mode)
    expected = 0o700 if is_dir else 0o600
    # Reject any group or world bits
    ok = (mode & 0o077) == 0 and (mode & expected) == expected
    return {
        "path": str(path),
        "exists": True,
        "ok": ok,
        "mode": oct(mode),
        "expected": oct(expected),
    }


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Atomically write text to a private (0600) file with Windows concurrent-replace retry."""
    ensure_private_dir(path.parent)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    tmp_path.write_text(content, encoding=encoding)
    set_private_file_permissions(tmp_path)
    last_exc: OSError | None = None
    try:
        for attempt in range(8):
            try:
                os.replace(tmp_path, path)
                set_private_file_permissions(path)
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt + 1 < 8:
                    time.sleep(0.015 * (attempt + 1) + random.uniform(0.0, 0.015))
                    continue
                raise
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        if last_exc is not None:
            raise last_exc
        raise


@dataclass(frozen=True)
class SiftPaths:
    data_dir: Path
    config_dir: Path
    state_dir: Path
    db_path: Path

    @property
    def config_path(self) -> Path:
        return self.config_dir / "config.json"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def dispatch_prompts_dir(self) -> Path:
        return self.data_dir / "dispatch_prompts"

    @property
    def worktrees_dir(self) -> Path:
        return self.data_dir / "worktrees"

    @property
    def antigravity_models_cache_path(self) -> Path:
        return self.data_dir / "antigravity_models_cache.json"

    @property
    def sync_repo_dir(self) -> Path:
        return self.data_dir / "sync_repo"

    @property
    def log_path(self) -> Path:
        return self.state_dir / "sift.log"

    @property
    def worker_pid_path(self) -> Path:
        return self.state_dir / "worker.pid"

    @property
    def sync_state_path(self) -> Path:
        return self.state_dir / "sync_state.json"

    @property
    def sync_dirty_marker_path(self) -> Path:
        return self.state_dir / "sync_dirty.marker"

    @property
    def sync_push_pid_path(self) -> Path:
        return self.state_dir / "sync_push.pid"

    @property
    def sync_lock_path(self) -> Path:
        return self.state_dir / "sync_push.lock"

    def ensure_all(self) -> None:
        ensure_private_dir(self.data_dir)
        ensure_private_dir(self.config_dir)
        ensure_private_dir(self.state_dir)
        ensure_private_dir(self.backups_dir)
        ensure_private_dir(self.dispatch_prompts_dir)
        ensure_private_dir(self.worktrees_dir)
        ensure_private_dir(self.db_path.parent)


def resolve_paths(
    db_override: str | Path | None = None,
    config_override: str | Path | None = None,
) -> SiftPaths:
    """Resolve XDG-compliant paths on POSIX and standard/XDG-overridable paths on Windows."""
    home = Path.home()

    def _dir(sift_env: str, xdg_env: str, posix_rel: str, win_env: str) -> Path:
        if os.environ.get(sift_env):
            return Path(os.environ[sift_env]).expanduser().resolve()
        if os.environ.get(xdg_env):
            return (Path(os.environ[xdg_env]).expanduser() / "sift").resolve()
        if os.name == "nt":
            base = os.environ.get(win_env)
            if base:
                return (Path(base) / "sift").resolve()
        return (home / posix_rel / "sift").resolve()

    data_dir = _dir("SIFT_DATA_DIR", "XDG_DATA_HOME", ".local/share", "LOCALAPPDATA")
    config_dir = _dir("SIFT_CONFIG_DIR", "XDG_CONFIG_HOME", ".config", "APPDATA")
    state_dir = _dir("SIFT_STATE_DIR", "XDG_STATE_HOME", ".local/state", "LOCALAPPDATA")

    if config_override is not None:
        cfg_p = Path(config_override).expanduser().resolve()
        config_dir = cfg_p.parent if cfg_p.suffix == ".json" else cfg_p

    default_db_path = (data_dir / "sift.db").resolve()
    if db_override is not None:
        db_path = Path(db_override).expanduser().resolve()
        if os.path.normcase(str(db_path)) != os.path.normcase(str(default_db_path)):
            if not os.environ.get("SIFT_DATA_DIR") and not os.environ.get("XDG_DATA_HOME"):
                data_dir = db_path.parent
            if not os.environ.get("SIFT_STATE_DIR") and not os.environ.get("XDG_STATE_HOME"):
                state_dir = db_path.parent
    elif os.environ.get("SIFT_DB"):
        db_path = Path(os.environ["SIFT_DB"]).expanduser().resolve()
    else:
        db_path = default_db_path

    return SiftPaths(
        data_dir=data_dir,
        config_dir=config_dir,
        state_dir=state_dir,
        db_path=db_path,
    )
