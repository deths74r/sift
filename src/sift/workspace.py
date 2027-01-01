"""Workspace resolution, portable cross-OS Git identity, pinned/multi-workspace isolation, and safe path checks."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from sift.errors import ErrorCode, SiftError
from sift.subprocess_utils import hidden_subprocess_kwargs

SCP_REMOTE_RE = re.compile(r"^(?:[^@]+@)?(?P<host>[A-Za-z0-9.-]+):(?P<path>.+)$")


def canonicalize_path(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def _norm_for_compare(path: Path) -> str:
    s = str(path.resolve())
    return os.path.normcase(s)


def is_path_within(child: Path, base: Path) -> bool:
    """Case-aware containment check across POSIX and Windows."""
    child_norm = _norm_for_compare(child)
    base_norm = _norm_for_compare(base)
    if child_norm == base_norm:
        return True
    sep = os.sep
    prefix = base_norm if base_norm.endswith(sep) else base_norm + sep
    return child_norm.startswith(prefix)


def normalize_git_remote_url(raw_url: str) -> str | None:
    """Normalize SSH/HTTPS Git remote URLs into a canonical host/path string (None for local paths)."""
    url = raw_url.strip()
    if not url:
        return None
    # Reject local filesystem paths (drive letters, leading /, file://) so local-only remotes don't collide
    if url.startswith("/") or url.startswith(".") or url.startswith("file://"):
        return None
    if len(url) >= 2 and url[1] == ":" and url[0].isalpha():
        return None

    host = ""
    path_part = ""
    if "://" in url:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        path_part = parsed.path or ""
    else:
        m = SCP_REMOTE_RE.match(url)
        if not m:
            return None
        host = m.group("host").lower()
        path_part = m.group("path")

    if not host:
        return None
    cleaned_path = path_part.strip().strip("/")
    if cleaned_path.endswith(".git"):
        cleaned_path = cleaned_path[:-4]
    cleaned_path = cleaned_path.strip("/").lower()
    if not cleaned_path:
        return None
    return f"{host}/{cleaned_path}"


def compute_path_workspace_id(workspace_path: Path) -> str:
    """Legacy/non-Git workspace ID computed from canonical local filesystem path."""
    canonical = _norm_for_compare(workspace_path)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _run_git_quiet(args: list[str], cwd: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=5,
            **hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip()
    return out or None


def compute_workspace_id(workspace_path: Path) -> str:
    """Compute a deterministic, cross-OS-portable workspace_id.

    Resolution order:
    1. Explicit `.sift-workspace` file in workspace_path (optional user override)
    2. Portable Git identity (normalized `origin` remote URL, or fallback to initial root commit SHA),
       plus normalized relative POSIX subpath if workspace_path is a subdirectory of the repo
    3. Canonical local filesystem path (for non-Git directories)
    """
    resolved = workspace_path.expanduser().resolve()

    # 1. Explicit portable override file
    override_file = resolved / ".sift-workspace"
    if override_file.is_file():
        try:
            raw_override = override_file.read_text(encoding="utf-8").strip()
            if raw_override:
                return hashlib.sha256(f"explicit:{raw_override}".encode("utf-8")).hexdigest()[:16]
        except OSError:
            pass

    # 2. Portable Git identity
    if resolved.is_dir():
        top_str = _run_git_quiet(["rev-parse", "--show-toplevel"], cwd=resolved)
        if top_str:
            repo_root = Path(top_str).resolve()
            subpath = ""
            if _norm_for_compare(resolved) != _norm_for_compare(repo_root):
                try:
                    rel = resolved.relative_to(repo_root)
                    subpath = rel.as_posix().lower()
                except ValueError:
                    subpath = ""

            remote_raw = _run_git_quiet(["config", "--get", "remote.origin.url"], cwd=repo_root)
            norm_remote = normalize_git_remote_url(remote_raw) if remote_raw else None
            if norm_remote:
                key = f"git-remote:{norm_remote}"
                if subpath:
                    key = f"{key}::{subpath}"
                return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

            roots_raw = _run_git_quiet(["rev-list", "--max-parents=0", "--all"], cwd=repo_root)
            if roots_raw:
                first_root = sorted(r.strip() for r in roots_raw.splitlines() if r.strip())[0]
                key = f"git-root:{first_root}"
                if subpath:
                    key = f"{key}::{subpath}"
                return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

    # 3. Fallback for non-Git directories or empty unborn repos
    return compute_path_workspace_id(resolved)


def file_uri_to_path(uri: str) -> Path | None:
    """Convert an MCP roots file:// URI into a local Path (handles Windows & POSIX)."""
    if not uri:
        return None
    if not uri.startswith("file://"):
        return canonicalize_path(uri)
    parsed = urlparse(uri)
    path_str = unquote(parsed.path)
    if os.name == "nt":
        # file:///C:/Users/... -> /C:/Users/... -> C:/Users/...
        if len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
            path_str = path_str[1:]
        elif parsed.netloc:
            path_str = f"//{parsed.netloc}{path_str}"
    return canonicalize_path(path_str)


def normalize_relative_path(rel_path: str) -> str:
    """Validate and normalize a workspace-relative file path, rejecting traversal."""
    if not rel_path or not isinstance(rel_path, str):
        raise SiftError(
            ErrorCode.VALIDATION_ERROR,
            "File path must be a non-empty relative path.",
            {"file_path": rel_path},
        )
    if "\x00" in rel_path:
        raise SiftError(
            ErrorCode.VALIDATION_ERROR,
            "File path cannot contain NUL bytes.",
            {"file_path": rel_path},
        )
    raw = rel_path.replace("\\", "/").strip()
    if raw.startswith("/") or raw.startswith("~") or (len(raw) >= 2 and raw[1] == ":"):
        raise SiftError(
            ErrorCode.VALIDATION_ERROR,
            f"Absolute or drive-qualified file paths are not allowed: '{rel_path}'.",
            {"file_path": rel_path},
        )
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Path traversal ('..') is forbidden in workspace path: '{rel_path}'.",
                {"file_path": rel_path},
            )
        parts.append(part)
    if not parts:
        raise SiftError(
            ErrorCode.VALIDATION_ERROR,
            f"File path '{rel_path}' resolves to empty path.",
            {"file_path": rel_path},
        )
    return "/".join(parts)


@dataclass(frozen=True)
class ResolvedWorkspace:
    workspace_id: str
    workspace_path: Path
    project_name: str


class WorkspaceResolver:
    """Enforces pinned-mode or multi-workspace containment for MCP and CLI operations."""

    def __init__(
        self,
        default_workspace: Path,
        multi_workspace: bool = False,
        workspace_base: Path | None = None,
    ) -> None:
        self.default_workspace = canonicalize_path(default_workspace)
        self.multi_workspace = multi_workspace
        self.workspace_base = (
            canonicalize_path(workspace_base) if workspace_base is not None else None
        )
        if self.multi_workspace and self.workspace_base is None:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                "Multi-workspace mode requires --workspace-base to be configured.",
            )
        if self.multi_workspace and self.workspace_base is not None:
            if not is_path_within(self.default_workspace, self.workspace_base):
                # Fallback default to workspace_base if startup cwd is outside base
                self.default_workspace = self.workspace_base

    def resolve(
        self,
        requested_workspace: str | Path | None = None,
        mcp_roots: list[str] | None = None,
    ) -> ResolvedWorkspace:
        if not self.multi_workspace:
            if requested_workspace is not None:
                candidate = canonicalize_path(requested_workspace)
                if _norm_for_compare(candidate) != _norm_for_compare(self.default_workspace):
                    raise SiftError(
                        ErrorCode.WORKSPACE_ISOLATION_ERROR,
                        (
                            f"Workspace '{candidate}' is outside pinned workspace "
                            f"'{self.default_workspace}'."
                        ),
                        {
                            "requested_workspace": str(candidate),
                            "pinned_workspace": str(self.default_workspace),
                        },
                    )
            ws = self.default_workspace
            return ResolvedWorkspace(
                workspace_id=compute_workspace_id(ws),
                workspace_path=ws,
                project_name=ws.name or str(ws),
            )

        # Multi-workspace mode: (1) explicit argument, (2) MCP roots/list, (3) startup default
        assert self.workspace_base is not None
        candidate_path: Path | None = None
        if requested_workspace is not None:
            candidate_path = canonicalize_path(requested_workspace)
        elif mcp_roots:
            for uri in mcp_roots:
                parsed = file_uri_to_path(uri)
                if parsed is not None:
                    candidate_path = parsed
                    break
        if candidate_path is None:
            candidate_path = self.default_workspace

        if not is_path_within(candidate_path, self.workspace_base):
            raise SiftError(
                ErrorCode.WORKSPACE_ISOLATION_ERROR,
                (
                    f"Workspace '{candidate_path}' is outside allowed workspace base "
                    f"'{self.workspace_base}'."
                ),
                {
                    "requested_workspace": str(candidate_path),
                    "workspace_base": str(self.workspace_base),
                },
            )
        if not candidate_path.exists() or not candidate_path.is_dir():
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Workspace directory does not exist: '{candidate_path}'.",
                {"workspace": str(candidate_path)},
            )
        return ResolvedWorkspace(
            workspace_id=compute_workspace_id(candidate_path),
            workspace_path=candidate_path,
            project_name=candidate_path.name or str(candidate_path),
        )
