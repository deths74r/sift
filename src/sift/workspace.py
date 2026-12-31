"""Workspace resolution, pinned/multi-workspace isolation, and safe relative path checks."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from sift.errors import ErrorCode, SiftError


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


def compute_workspace_id(workspace_path: Path) -> str:
    canonical = _norm_for_compare(workspace_path)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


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
