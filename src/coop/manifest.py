"""Safe `.coop.toml` manifest parsing and validation using Python stdlib only."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

MANIFEST_FILENAME = ".coop.toml"

ALLOWED_TOP_KEYS = frozenset(
    {"version", "vault", "sift", "strict_layout", "paths", "budgets", "cache_worktrees"}
)
ALLOWED_PATH_KEYS = frozenset(
    {"home", "guide", "decisions", "decisions_index", "archive", "roadmap", "open_questions"}
)
ALLOWED_BUDGET_KEYS = frozenset({"root_agents_bytes", "subdir_agents_bytes", "hard_cap_bytes"})
FORBIDDEN_KEYS = frozenset({"verify_command", "command", "cmd", "exec", "shell", "script"})


class ManifestError(ValueError):
    """Raised when `.coop.toml` fails validation."""


@dataclass(frozen=True)
class CoopPaths:
    home: str = "Home.md"
    guide: str = "Guide.md"
    decisions: str = "decisions"
    decisions_index: str = "Decisions.md"
    archive: str = "archive"
    roadmap: str = "Roadmap.md"
    open_questions: str = "Open-Questions.md"


@dataclass(frozen=True)
class CoopBudgets:
    root_agents_bytes: int = 6_000
    subdir_agents_bytes: int = 4_000
    hard_cap_bytes: int = 24_000


@dataclass(frozen=True)
class CoopManifest:
    present: bool = False
    version: int = 1
    vault: str = "planning"
    sift: bool | None = None
    strict_layout: bool = False
    paths: CoopPaths = field(default_factory=CoopPaths)
    explicit_path_keys: frozenset[str] = field(default_factory=frozenset)
    budgets: CoopBudgets = field(default_factory=CoopBudgets)
    cache_worktrees: tuple[str, ...] = ()

    @property
    def vault_dir_name(self) -> str:
        return self.vault.rstrip("/")


def validate_relative_path(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str):
        raise ManifestError(f"'{field_name}' must be a string path.")
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        raise ManifestError(f"'{field_name}' cannot be empty.")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha()):
        raise ManifestError(f"'{field_name}' must be a relative path (got {raw!r}).")
    norm = cleaned[2:] if cleaned.startswith("./") else cleaned
    norm = norm.rstrip("/")
    if not norm:
        raise ManifestError(f"'{field_name}' must point to a relative path inside the repository.")
    parts = PurePosixPath(norm).parts
    if any(p == ".." for p in parts):
        raise ManifestError(f"'{field_name}' cannot escape using '..' (got {raw!r}).")
    return norm


def _check_no_forbidden_keys(mapping: dict[str, Any], scope: str) -> None:
    for key in mapping:
        if key.lower() in FORBIDDEN_KEYS:
            raise ManifestError(
                f"Forbidden executable key '{scope}{key}' in {MANIFEST_FILENAME}. "
                "Keep verification commands in Sift workspace_settings or CI, never in .coop.toml."
            )


def load_manifest(repo_root: Path) -> CoopManifest:
    manifest_path = repo_root / MANIFEST_FILENAME
    if not manifest_path.exists():
        return CoopManifest(present=False)

    try:
        raw_bytes = manifest_path.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ManifestError(f"Failed to parse {MANIFEST_FILENAME}: {exc}") from exc

    if not isinstance(data, dict):
        raise ManifestError(f"{MANIFEST_FILENAME} root must be a TOML table.")

    _check_no_forbidden_keys(data, "")
    unknown_top = sorted(set(data) - ALLOWED_TOP_KEYS)
    if unknown_top:
        raise ManifestError(
            f"Unknown top-level key(s) in {MANIFEST_FILENAME}: {', '.join(unknown_top)}."
        )

    version = data.get("version")
    if isinstance(version, bool) or version != 1:
        raise ManifestError(f"{MANIFEST_FILENAME} requires integer 'version = 1' (got {version!r}).")

    vault = validate_relative_path(data.get("vault", "planning"), "vault")

    if "sift" not in data:
        raise ManifestError(f"{MANIFEST_FILENAME} requires explicit 'sift = true' or 'sift = false'.")
    sift_val = data["sift"]
    if not isinstance(sift_val, bool):
        raise ManifestError(
            f"'sift' must be explicit boolean true or false (no 'auto' mode; got {sift_val!r})."
        )

    strict_val = data.get("strict_layout", False)
    if not isinstance(strict_val, bool):
        raise ManifestError(
            f"'strict_layout' must be a boolean true or false (got {strict_val!r})."
        )

    paths_raw = data.get("paths", {})
    if not isinstance(paths_raw, dict):
        raise ManifestError("[paths] must be a TOML table.")
    _check_no_forbidden_keys(paths_raw, "paths.")
    unknown_paths = sorted(set(paths_raw) - ALLOWED_PATH_KEYS)
    if unknown_paths:
        raise ManifestError(f"Unknown [paths] key(s): {', '.join(unknown_paths)}.")
    defaults_p = CoopPaths()
    paths = CoopPaths(
        home=validate_relative_path(paths_raw["home"], "paths.home") if "home" in paths_raw else defaults_p.home,
        guide=validate_relative_path(paths_raw["guide"], "paths.guide") if "guide" in paths_raw else defaults_p.guide,
        decisions=validate_relative_path(paths_raw["decisions"], "paths.decisions")
        if "decisions" in paths_raw
        else defaults_p.decisions,
        decisions_index=validate_relative_path(paths_raw["decisions_index"], "paths.decisions_index")
        if "decisions_index" in paths_raw
        else defaults_p.decisions_index,
        archive=validate_relative_path(paths_raw["archive"], "paths.archive")
        if "archive" in paths_raw
        else defaults_p.archive,
        roadmap=validate_relative_path(paths_raw["roadmap"], "paths.roadmap")
        if "roadmap" in paths_raw
        else defaults_p.roadmap,
        open_questions=validate_relative_path(paths_raw["open_questions"], "paths.open_questions")
        if "open_questions" in paths_raw
        else defaults_p.open_questions,
    )

    budgets_raw = data.get("budgets", {})
    if not isinstance(budgets_raw, dict):
        raise ManifestError("[budgets] must be a TOML table.")
    _check_no_forbidden_keys(budgets_raw, "budgets.")
    unknown_budgets = sorted(set(budgets_raw) - ALLOWED_BUDGET_KEYS)
    if unknown_budgets:
        raise ManifestError(f"Unknown [budgets] key(s): {', '.join(unknown_budgets)}.")
    defaults_b = CoopBudgets()

    def _pos_int(name: str, fallback: int) -> int:
        if name not in budgets_raw:
            return fallback
        val = budgets_raw[name]
        if isinstance(val, bool) or not isinstance(val, int) or val < 100:
            raise ManifestError(f"'budgets.{name}' must be an integer >= 100 (got {val!r}).")
        return val

    budgets = CoopBudgets(
        root_agents_bytes=_pos_int("root_agents_bytes", defaults_b.root_agents_bytes),
        subdir_agents_bytes=_pos_int("subdir_agents_bytes", defaults_b.subdir_agents_bytes),
        hard_cap_bytes=_pos_int("hard_cap_bytes", defaults_b.hard_cap_bytes),
    )

    cache_raw = data.get("cache_worktrees", [])
    if not isinstance(cache_raw, list) or not all(isinstance(x, str) and x.strip() for x in cache_raw):
        raise ManifestError("'cache_worktrees' must be a list of non-empty path substrings.")

    return CoopManifest(
        present=True,
        version=version,
        vault=vault,
        sift=sift_val,
        strict_layout=strict_val,
        paths=paths,
        explicit_path_keys=frozenset(paths_raw.keys()),
        budgets=budgets,
        cache_worktrees=tuple(x.strip() for x in cache_raw),
    )
