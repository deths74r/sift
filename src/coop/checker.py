"""Deterministic, read-only vault, closed-layout, readability, budget, and Git hygiene checker."""

from __future__ import annotations

import re
import subprocess
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from coop.manifest import CoopManifest, ManifestError, load_manifest

WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
BULLET_FIELD_RE = re.compile(r"^\s*[-*]\s+\*\*([^*]+?):\*\*\s*(.*)$")
PROGRESS_BULLET_RE = re.compile(r"^\s*[-*]\s+\*\*Progress:\*\*", re.IGNORECASE)
COMMIT_HEX_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
DATED_FILENAME_RE = re.compile(r"(?<!\d)20\d{2}-\d{2}-\d{2}(?!\d)")
PLAN_OUTSIDE_RE = re.compile(r"(?:^|[-_\s])(plan|roadmap)(?:[-_\s.]|$)", re.IGNORECASE)

VALID_DECISION_STATUSES = frozenset({"proposed", "accepted", "replaced", "superseded"})
VALID_PROGRESS_VALUES = frozenset({"idea", "planned", "in progress", "built", "dropped"})
RETIRED_STATUSES = frozenset({"replaced", "superseded", "stopped", "archived", "paused", "retired"})
VACUOUS_PROOFS = frozenset(
    {"", "none", "n/a", "na", "tbd", "todo", "trust me", "looks good", "lgtm", "done", "ok", "yes"}
)
IGNORED_DIRS = frozenset({".git", "target", "node_modules", ".venv", "__pycache__", "dist", "build"})
KNOWN_LIVE_FOLDERS = frozenset({"decisions", "specs", "research", "architecture", "assets", "archive"})


@dataclass(frozen=True)
class Diagnostic:
    code: str
    severity: str  # "error" | "warning"
    path: str
    message: str


def run_git_checked(args: list[str], cwd: Path) -> tuple[bool, str, str]:
    """Run a fixed Git argument list, separating success from failure/unavailability."""
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return False, "", str(exc)
    return res.returncode == 0, res.stdout.strip(), res.stderr.strip()


def _run_git(args: list[str], cwd: Path) -> str:
    ok, out, _ = run_git_checked(args, cwd)
    return out if ok else ""


def strip_fences_preserve_lines(text: str) -> str:
    """Blank out fenced code blocks while keeping 1-based line numbers intact."""
    lines: list[str] = []
    in_fence = False
    fence_char = ""
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            ch = stripped[0]
            if not in_fence:
                in_fence = True
                fence_char = ch
            elif ch == fence_char:
                in_fence = False
            lines.append("")
            continue
        lines.append("" if in_fence else line)
    return "\n".join(lines)


def parse_frontmatter(raw_text: str) -> tuple[dict[str, Any], int, list[str]]:
    """Parse a small safe YAML frontmatter subset; return (fields, body_start_line_1based, warnings)."""
    norm = raw_text.replace("\r\n", "\n")
    if not norm.startswith("---\n"):
        return {}, 1, []
    end = norm.find("\n---\n", 4)
    if end == -1:
        return {}, 1, ["Unterminated YAML frontmatter"]
    fm_block = norm[4:end]
    body_start_line = norm[: end + 5].count("\n") + 1
    fields: dict[str, Any] = {}
    warnings: list[str] = []
    cur_list_key: str | None = None

    for raw_line in fm_block.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        list_m = re.match(r"^\s+-\s+(.*)$", raw_line)
        if list_m and cur_list_key is not None:
            val = list_m.group(1).strip().strip("\"'")
            existing = fields.get(cur_list_key)
            if isinstance(existing, list):
                existing.append(val)
            else:
                fields[cur_list_key] = [val]
            continue
        if raw_line[0].isspace():
            warnings.append(f"Unsupported indented YAML construct: {raw_line.strip()[:40]}")
            cur_list_key = None
            continue
        if ":" not in raw_line:
            warnings.append(f"Unsupported YAML line: {raw_line.strip()[:40]}")
            cur_list_key = None
            continue
        key, rest = raw_line.split(":", 1)
        key_clean = key.strip().lower()
        val_raw = rest.strip()
        # Strip trailing unquoted comment
        if val_raw and not val_raw.startswith(("'", '"')) and " #" in val_raw:
            val_raw = val_raw.split(" #", 1)[0].strip()
        if not val_raw:
            fields[key_clean] = []
            cur_list_key = key_clean
            continue
        cur_list_key = None
        if val_raw in (">", ">-", "|", "|-"):
            warnings.append(f"Multiline YAML block for '{key_clean}' not fully parsed")
            fields[key_clean] = ""
        elif val_raw.startswith("[") and val_raw.endswith("]"):
            inner = val_raw[1:-1].strip()
            fields[key_clean] = [p.strip().strip("\"'") for p in inner.split(",") if p.strip()] if inner else []
        else:
            fields[key_clean] = val_raw.strip("\"'")
    return fields, body_start_line, warnings


INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


def strip_inline_code(line: str) -> str:
    """Replace inline backtick spans with spaces of equal length (keeps column/line count intact)."""
    return INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), line)


def _body_without_frontmatter_preserve_lines(raw_text: str) -> tuple[dict[str, Any], str]:
    fm, body_start, _ = parse_frontmatter(raw_text)
    norm = raw_text.replace("\r\n", "\n")
    lines = norm.splitlines()
    if body_start > 1:
        body_lines = [""] * (body_start - 1) + lines[body_start - 1 :]
    else:
        body_lines = lines
    return fm, strip_fences_preserve_lines("\n".join(body_lines))


def _top_section_before_details(body: str) -> str:
    parts = re.split(r"(?im)^##\s+agent\s+details\s*$", body, maxsplit=1)
    return parts[0]


def _extract_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        m = BULLET_FIELD_RE.match(line)
        if m:
            fields[m.group(1).strip().lower()] = m.group(2).strip()
    return fields


def _is_under_dir(rel_posix: str, folder: str) -> bool:
    f = folder.strip("/").lower()
    low = rel_posix.lower()
    return bool(f) and (low == f or low.startswith(f + "/"))


def _is_archive_path(rel_vault: str, manifest: CoopManifest) -> bool:
    return _is_under_dir(rel_vault, manifest.paths.archive) or _is_under_dir(rel_vault, "99-Archive")


def _detect_default_branch(repo_root: Path) -> str:
    ok, sym, _ = run_git_checked(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], repo_root)
    if ok and sym and "/" in sym:
        return sym.split("/", 1)[1]
    for cand in ("main", "master", "trunk"):
        ok_c, _, _ = run_git_checked(["rev-parse", "--verify", f"refs/heads/{cand}"], repo_root)
        if ok_c:
            return cand
    return _run_git(["branch", "--show-current"], repo_root) or "main"


def _parse_worktrees(repo_root: Path) -> list[dict[str, Any]]:
    raw = _run_git(["worktree", "list", "--porcelain"], repo_root)
    entries: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for line in raw.splitlines():
        if not line.strip():
            if cur:
                entries.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD ") :].strip()[:7]
        elif line.startswith("branch "):
            cur["branch"] = line[len("branch ") :].strip().removeprefix("refs/heads/")
        elif line == "detached":
            cur["detached"] = True
        elif line.startswith("prunable"):
            cur["prunable"] = True
    if cur:
        entries.append(cur)
    return entries


def _classify_worktree(path_str: str, repo_root: Path, cache_patterns: tuple[str, ...]) -> str:
    p = Path(path_str).resolve()
    if p == repo_root.resolve():
        return "current"
    norm = path_str.replace("\\", "/")
    if ".local/share/sift/worktrees" in norm or "/sift/worktrees/" in norm:
        return "sift"
    for pat in cache_patterns:
        if pat.replace("\\", "/") in norm:
            return "cache"
    return "dev"


def _collect_md_files(vault_root: Path) -> list[Path]:
    found: list[Path] = []
    if not vault_root.is_dir():
        return found
    for p in sorted(vault_root.rglob("*.md")):
        rel_parts = p.relative_to(vault_root).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        found.append(p)
    return found


def _collect_agents_files(repo_root: Path) -> list[Path]:
    results: list[Path] = []
    for p in sorted(repo_root.rglob("AGENTS.md")):
        rel_parts = p.relative_to(repo_root).parts
        if any(
            part in IGNORED_DIRS or part == "templates" or (part.startswith(".") and part != ".agents")
            for part in rel_parts
        ):
            continue
        results.append(p)
    return results


def _is_vacuous_proof(raw_proof: str) -> bool:
    cleaned = re.sub(r"[*_`().]+", "", raw_proof).strip().lower()
    if not cleaned:
        return True
    if cleaned in VACUOUS_PROOFS or cleaned.startswith("not verified"):
        return True
    if cleaned.startswith("<") and cleaned.endswith(">"):
        return True
    return len(cleaned.split()) < 3


def _status_word(raw_val: Any) -> str:
    if not isinstance(raw_val, str):
        return ""
    return raw_val.split("(", 1)[0].split("—", 1)[0].strip().lower()


def _audit_readability_and_debris(
    rel_ws: str,
    rel_vault: str,
    raw_text: str,
    manifest: CoopManifest,
    diags: list[Diagnostic],
    *,
    strict_sev: str,
) -> tuple[dict[str, Any], str]:
    fm, body = _body_without_frontmatter_preserve_lines(raw_text)
    top = _top_section_before_details(body)
    fields = _extract_fields(top)

    # Setext H2 footgun: bare `---` directly under non-blank text (outside frontmatter)
    prev_nonblank = False
    for idx, line in enumerate(body.splitlines(), start=1):
        s = line.strip()
        if s == "---" and prev_nonblank:
            diags.append(
                Diagnostic(
                    code="setext_hr_trap",
                    severity="warning",
                    path=rel_ws,
                    message=f"Line {idx}: '---' directly below text renders as a heading in CommonMark. Add a blank line or use '## Agent details'.",
                )
            )
            break
        prev_nonblank = bool(s) and not s.startswith("#") and not s.startswith(">")

    is_home = rel_vault.lower() == manifest.paths.home.lower()
    is_roadmap = rel_vault.lower() == manifest.paths.roadmap.lower()
    is_handoff = _is_under_dir(rel_vault, "handoffs")
    is_decision_index = rel_vault.lower() == manifest.paths.decisions_index.lower()
    is_decision = _is_under_dir(rel_vault, manifest.paths.decisions) and not is_decision_index

    if is_home or is_roadmap:
        for req in ("summary", "needs from you", "as of"):
            if req not in fields:
                diags.append(
                    Diagnostic(
                        code="missing_summary_field",
                        severity="error",
                        path=rel_ws,
                        message=f"Dashboard missing required bullet '- **{req.title()}:** ...' above '## Agent details'.",
                    )
                )
        as_of = fields.get("as of", "")
        if as_of and COMMIT_HEX_RE.search(as_of):
            diags.append(
                Diagnostic(
                    code="commit_in_as_of",
                    severity="warning",
                    path=rel_ws,
                    message="Keep commit hashes out of 'As of:' in Git-tracked dashboards (put SHAs in Proof lines or handoffs).",
                )
            )
    elif is_handoff:
        for req in ("summary", "needs from you", "progress", "proof", "as of"):
            if req not in fields:
                diags.append(
                    Diagnostic(
                        code="missing_summary_field",
                        severity="error",
                        path=rel_ws,
                        message=f"Handoff note missing required bullet '- **{req.title()}:** ...' above '## Agent details'.",
                    )
                )
    elif is_decision:
        raw_status = fields.get("status", "") or (fm.get("status", "") if isinstance(fm.get("status"), str) else "")
        sw = _status_word(raw_status)
        if not raw_status:
            diags.append(
                Diagnostic(
                    code="invalid_decision_status",
                    severity="error",
                    path=rel_ws,
                    message="Decision note missing '- **Status:** Proposed | Accepted | Replaced'.",
                )
            )
        elif sw not in VALID_DECISION_STATUSES:
            diags.append(
                Diagnostic(
                    code="invalid_decision_status",
                    severity="error",
                    path=rel_ws,
                    message=f"Decision status {raw_status!r} must be Proposed, Accepted, Replaced, or Superseded.",
                )
            )

    summary_val = fields.get("summary", "")
    if summary_val and len(summary_val.split()) > 60:
        diags.append(
            Diagnostic(
                code="long_summary",
                severity="warning",
                path=rel_ws,
                message=f"Summary is {len(summary_val.split())} words (target <= 60 words for a 10-15 second read).",
            )
        )

    # Rival status tracker heuristic (2+ Progress bullets outside Home/Roadmap)
    if not is_home and not is_roadmap and not is_handoff:
        prog_count = sum(1 for ln in top.splitlines() if PROGRESS_BULLET_RE.match(ln))
        if prog_count >= 2:
            diags.append(
                Diagnostic(
                    code="rival_status_tracker",
                    severity="warning",
                    path=rel_ws,
                    message=f"Found {prog_count} 'Progress:' bullets outside Home/Roadmap; keep active progress in the single Roadmap.",
                )
            )

    # Retired status outside archive (reading BOTH bullets and YAML frontmatter, excluding decisions/)
    if not is_decision and not is_decision_index:
        fm_sw = _status_word(fm.get("status", ""))
        body_sw = _status_word(fields.get("status", ""))
        retired_val = fm_sw if fm_sw in RETIRED_STATUSES else (body_sw if body_sw in RETIRED_STATUSES else "")
        if retired_val:
            diags.append(
                Diagnostic(
                    code="retired_outside_archive",
                    severity="warning",
                    path=rel_ws,
                    message=f"Live note has retired status '{retired_val}' outside '{manifest.paths.archive}/'.",
                )
            )

    # Dated snapshot outside archive/, decisions/, handoffs/
    if (
        not is_decision
        and not is_handoff
        and DATED_FILENAME_RE.search(Path(rel_vault).name)
    ):
        diags.append(
            Diagnostic(
                code="dated_snapshot_in_live",
                severity="warning",
                path=rel_ws,
                message="Dated snapshot file in live vault; use Sift handoffs (or handoffs/ when sift = false) or move to archive/.",
            )
        )

    # Progress / Proof honesty in handoffs and per-item roadmap sections
    if is_handoff or is_roadmap:
        sections = re.split(r"(?m)^###\s+", top)[1:] if is_roadmap else [top]
        for sec in sections:
            sec_fields = _extract_fields(sec)
            prog = sec_fields.get("progress", "")
            proof_raw = sec_fields.get("proof", "")
            if not prog:
                if is_roadmap:
                    heading = sec.splitlines()[0].strip() if sec.splitlines() else "section"
                    diags.append(
                        Diagnostic(
                            code="missing_item_progress",
                            severity="warning",
                            path=rel_ws,
                            message=f"Roadmap item '{heading[:50]}' is missing '- **Progress:** ...'.",
                        )
                    )
                continue
            prog_key = _status_word(prog)
            if prog_key == "verified":
                if _is_vacuous_proof(proof_raw):
                    diags.append(
                        Diagnostic(
                            code="unbacked_verified",
                            severity="error",
                            path=rel_ws,
                            message="Item marked 'Verified' without concrete supporting evidence in '**Proof:**'.",
                        )
                    )
                else:
                    diags.append(
                        Diagnostic(
                            code="verified_in_progress_field",
                            severity="warning",
                            path=rel_ws,
                            message="Use 'Progress: Built' and record verification scope/commit under '**Proof:**'.",
                        )
                    )
            elif prog_key not in VALID_PROGRESS_VALUES:
                diags.append(
                    Diagnostic(
                        code="invalid_progress_value",
                        severity="warning",
                        path=rel_ws,
                        message=f"Progress value {prog!r} is not in Idea | Planned | In progress | Built | Dropped.",
                    )
                )
            elif prog_key == "built" and not proof_raw:
                diags.append(
                    Diagnostic(
                        code="built_without_proof",
                        severity="warning",
                        path=rel_ws,
                        message="Item marked 'Built' should include a '**Proof:**' line stating what passed and what was not checked.",
                    )
                )

    return fm, body


def _scan_plans_outside_vault(root: Path, vault_root: Path, diags: list[Diagnostic]) -> None:
    """Warn on stray PLAN.md / roadmap.md files sitting at repo root or under docs/."""
    candidates: list[Path] = []
    for p in sorted(root.glob("*.md")):
        candidates.append(p)
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        for p in sorted(docs_dir.rglob("*.md")):
            if p.is_relative_to(vault_root):
                continue
            candidates.append(p)
    for p in candidates:
        if p.name in ("README.md", "AGENTS.md", "CLAUDE.md", "DEVELOPMENT.md", "LICENSE.md"):
            continue
        if PLAN_OUTSIDE_RE.search(p.stem):
            diags.append(
                Diagnostic(
                    code="plan_outside_vault",
                    severity="warning",
                    path=p.relative_to(root).as_posix(),
                    message=f"Plan/roadmap-like note outside '{vault_root.relative_to(root).as_posix()}/' can confuse orienting agents.",
                )
            )


def run_check(repo_root: Path, *, full: bool = False) -> dict[str, Any]:
    root = repo_root.expanduser().resolve()
    diags: list[Diagnostic] = []

    try:
        manifest = load_manifest(root)
    except ManifestError as exc:
        diags.append(
            Diagnostic(
                code="manifest_invalid",
                severity="error",
                path=".coop.toml",
                message=str(exc),
            )
        )
        return _finalize(root, CoopManifest(present=False), diags, notes_checked=0, full_info=None)

    if not manifest.present:
        diags.append(
            Diagnostic(
                code="manifest_missing",
                severity="warning",
                path=".coop.toml",
                message="No .coop.toml found; using default layout (planning/, Home.md, Roadmap.md, Decisions.md, decisions/, archive/).",
            )
        )

    strict_sev = "error" if manifest.strict_layout else "warning"
    vault_root = root / manifest.vault
    md_files = _collect_md_files(vault_root)
    if not vault_root.is_dir():
        diags.append(
            Diagnostic(
                code="vault_missing",
                severity="error",
                path=manifest.vault,
                message=f"Vault directory '{manifest.vault}' does not exist.",
            )
        )
        return _finalize(root, manifest, diags, notes_checked=0, full_info=None)

    # Canonical slot path integrity checks
    canonical_slots = {
        "home": manifest.paths.home,
        "guide": manifest.paths.guide,
        "roadmap": manifest.paths.roadmap,
        "decisions_index": manifest.paths.decisions_index,
        "open_questions": manifest.paths.open_questions,
    }
    seen_slot_paths: dict[str, str] = {}
    for slot_name, slot_rel in canonical_slots.items():
        low_rel = slot_rel.lower()
        if _is_archive_path(slot_rel, manifest):
            diags.append(
                Diagnostic(
                    code="canonical_conflict",
                    severity="error",
                    path=f"{manifest.vault}/{slot_rel}",
                    message=f"Canonical slot '{slot_name}' cannot live inside archive '{manifest.paths.archive}/'.",
                )
            )
        if low_rel in seen_slot_paths:
            diags.append(
                Diagnostic(
                    code="canonical_conflict",
                    severity="error",
                    path=f"{manifest.vault}/{slot_rel}",
                    message=f"Canonical slots '{seen_slot_paths[low_rel]}' and '{slot_name}' point to the same path.",
                )
            )
        seen_slot_paths[low_rel] = slot_name
        full_slot_path = vault_root / slot_rel
        must_exist = slot_name == "home" or slot_name in manifest.explicit_path_keys
        if manifest.present and must_exist and not full_slot_path.exists():
            diags.append(
                Diagnostic(
                    code="canonical_missing",
                    severity="error",
                    path=f"{manifest.vault}/{slot_rel}",
                    message=f"Canonical '{slot_name}' file '{slot_rel}' is missing.",
                )
            )

    # Index exact stems, lower-case stems, and archive membership
    exact_stem_map: dict[str, list[Path]] = {}
    lower_stem_map: dict[str, list[Path]] = {}
    exact_name_by_dir: dict[tuple[Path, str], list[Path]] = {}
    rel_vault_map: dict[Path, str] = {}
    rel_ws_map: dict[Path, str] = {}
    live_files: list[Path] = []
    archived_stems: set[str] = set()

    for p in md_files:
        rel_v = p.relative_to(vault_root).as_posix()
        rel_w = p.relative_to(root).as_posix()
        rel_vault_map[p] = rel_v
        rel_ws_map[p] = rel_w
        if _is_archive_path(rel_v, manifest):
            archived_stems.add(p.stem)
        else:
            live_files.append(p)
            exact_stem_map.setdefault(p.stem, []).append(p)
            lower_stem_map.setdefault(p.stem.lower(), []).append(p)
        exact_name_by_dir.setdefault((p.parent, p.name.lower()), []).append(p)

    for (parent, _low_name), paths in sorted(exact_name_by_dir.items(), key=lambda x: str(x[0][0])):
        if len(paths) > 1:
            names = ", ".join(p.name for p in paths)
            diags.append(
                Diagnostic(
                    code="case_colliding_name",
                    severity="error",
                    path=parent.relative_to(root).as_posix(),
                    message=f"Case-colliding filenames break Windows/Linux dual-boot: {names}",
                )
            )

    for stem, paths in sorted(exact_stem_map.items()):
        if len(paths) > 1:
            locs = ", ".join(rel_vault_map[p] for p in paths)
            diags.append(
                Diagnostic(
                    code="duplicate_stem",
                    severity="error",
                    path=rel_ws_map[paths[0]],
                    message=f"Duplicate live note stem '{stem}': {locs}",
                )
            )

    # Cross-folder case-colliding stems (fixes previously unused lower_stem_map!)
    for low_stem, paths in sorted(lower_stem_map.items()):
        distinct_cases = {p.stem for p in paths}
        if len(distinct_cases) > 1:
            locs = ", ".join(rel_vault_map[p] for p in paths)
            diags.append(
                Diagnostic(
                    code="case_colliding_stem",
                    severity="error",
                    path=rel_ws_map[paths[0]],
                    message=f"Live note stems differ only by case (breaks cross-OS wikilinks): {locs}",
                )
            )

    all_exact_stems: dict[str, list[Path]] = {}
    all_lower_stems: dict[str, list[Path]] = {}
    for p in md_files:
        all_exact_stems.setdefault(p.stem, []).append(p)
        all_lower_stems.setdefault(p.stem.lower(), []).append(p)

    slot_rel_lows = {v.lower() for v in canonical_slots.values()}
    adj: dict[str, set[str]] = {p.stem: set() for p in live_files}
    inbound_refs: dict[str, int] = {p.stem: 0 for p in live_files}
    decisions_index_targets: set[str] = set()
    roadmap_targets: set[str] = set()
    specs_index_targets: set[str] = set()
    roadmap_claimants: list[str] = []
    dec_index_rel_low = manifest.paths.decisions_index.lower()
    roadmap_rel_low = manifest.paths.roadmap.lower()
    home_rel_low = manifest.paths.home.lower()
    roadmap_exists = (vault_root / manifest.paths.roadmap).is_file()
    specs_index_rel_low = "specs/specs.md"

    for p in live_files:
        rel_v = rel_vault_map[p]
        rel_w = rel_ws_map[p]
        raw_text = p.read_text(encoding="utf-8")
        fm, cleaned = _audit_readability_and_debris(
            rel_w, rel_v, raw_text, manifest, diags, strict_sev=strict_sev
        )

        # Explicit canonical_role: roadmap conflict check anywhere in live vault
        if str(fm.get("canonical_role", "")).strip().lower() == "roadmap":
            roadmap_claimants.append(rel_w)

        # Closed-layout membership check (only when manifest is present, or always as warning)
        in_known_folder = any(
            _is_under_dir(rel_v, folder)
            for folder in (
                manifest.paths.decisions,
                "decisions",
                "specs",
                "research",
                "architecture",
                "assets",
            )
        )
        in_handoffs = _is_under_dir(rel_v, "handoffs")
        is_slot = rel_v.lower() in slot_rel_lows
        if in_handoffs and manifest.sift is True:
            diags.append(
                Diagnostic(
                    code="handoffs_with_sift",
                    severity=strict_sev,
                    path=rel_w,
                    message="Vault 'handoffs/' notes should not exist when sift = true; use Sift handoffs instead.",
                )
            )
        elif not is_slot and not in_known_folder and not (in_handoffs and manifest.sift is not True):
            diags.append(
                Diagnostic(
                    code="unplaced_note",
                    severity=strict_sev,
                    path=rel_w,
                    message=(
                        "Live note is outside the canonical slot files and allowed folders "
                        "(decisions/, specs/, research/, architecture/, assets/, archive/)."
                    ),
                )
            )

        # Home.md `- **Current roadmap:** [[...]]` validation
        if rel_v.lower() == home_rel_low:
            home_fields = _extract_fields(_top_section_before_details(cleaned))
            cur_rm_raw = home_fields.get("current roadmap", "")
            if roadmap_exists and not cur_rm_raw:
                diags.append(
                    Diagnostic(
                        code="canonical_conflict",
                        severity=strict_sev,
                        path=rel_w,
                        message=f"Home is missing '- **Current roadmap:** [[{Path(manifest.paths.roadmap).stem}]]'.",
                    )
                )
            elif cur_rm_raw:
                wm = WIKILINK_RE.search(cur_rm_raw)
                expected_stem = Path(manifest.paths.roadmap).stem
                if wm is None:
                    diags.append(
                        Diagnostic(
                            code="canonical_conflict",
                            severity="error",
                            path=rel_w,
                            message="Home 'Current roadmap:' must link the canonical roadmap with [[...]].",
                        )
                    )
                else:
                    pointed = Path(wm.group(1).strip()).stem
                    if pointed != expected_stem or pointed in archived_stems:
                        diags.append(
                            Diagnostic(
                                code="canonical_conflict",
                                severity="error",
                                path=rel_w,
                                message=f"Home 'Current roadmap:' points to [[{pointed}]], expected live canonical [[{expected_stem}]].",
                            )
                        )

        # Wikilinks (skip inline code spans so doc examples like `[[plain-slug|ADR-NNN]]` are not errors)
        cleaned_for_links = "\n".join(strip_inline_code(ln) for ln in cleaned.splitlines())
        for m in WIKILINK_RE.finditer(cleaned_for_links):
            raw_target = m.group(1).strip()
            if not raw_target:
                continue
            target_stem = Path(raw_target).stem if "/" in raw_target or raw_target.lower().endswith(".md") else raw_target
            if target_stem in all_exact_stems:
                target_paths = all_exact_stems[target_stem]
                if all(_is_archive_path(rel_vault_map[tp], manifest) for tp in target_paths):
                    diags.append(
                        Diagnostic(
                            code="archived_link_target",
                            severity="warning",
                            path=rel_w,
                            message=f"Live note links to archived note [[{raw_target}]].",
                        )
                    )
                if rel_v.lower() == dec_index_rel_low:
                    decisions_index_targets.add(target_stem)
                if rel_v.lower() == roadmap_rel_low:
                    roadmap_targets.add(target_stem)
                if rel_v.lower() == specs_index_rel_low:
                    specs_index_targets.add(target_stem)
                if target_stem in adj and target_stem != p.stem:
                    adj[p.stem].add(target_stem)
                    inbound_refs[target_stem] += 1
            elif target_stem.lower() in all_lower_stems:
                actual = all_lower_stems[target_stem.lower()][0].stem
                diags.append(
                    Diagnostic(
                        code="case_mismatch_link",
                        severity="error",
                        path=rel_w,
                        message=f"Link [[{raw_target}]] differs in case from '{actual}.md' (breaks on Linux).",
                    )
                )
            else:
                diags.append(
                    Diagnostic(
                        code="broken_wikilink",
                        severity="error",
                        path=rel_w,
                        message=f"Broken wikilink [[{raw_target}]].",
                    )
                )

        # Relative Markdown links
        for m in MD_LINK_RE.finditer(cleaned_for_links):
            href = m.group(1).strip()
            if not href or href.startswith(("http://", "https://", "obsidian://", "file://", "mailto:", "#")):
                continue
            href_no_anchor = href.split("#", 1)[0].strip()
            if not href_no_anchor:
                continue
            resolved = (p.parent / href_no_anchor).resolve()
            if not resolved.exists():
                diags.append(
                    Diagnostic(
                        code="broken_rel_link",
                        severity="error",
                        path=rel_w,
                        message=f"Broken relative link ({href}).",
                    )
                )
                continue
            expected_name = Path(href_no_anchor).name
            if expected_name and expected_name not in (".", ".."):
                try:
                    actual_names = {entry.name for entry in resolved.parent.iterdir()}
                except OSError:
                    actual_names = set()
                if actual_names and expected_name not in actual_names:
                    diags.append(
                        Diagnostic(
                            code="case_mismatch_link",
                            severity="error",
                            path=rel_w,
                            message=f"Relative link ({href}) differs in case from disk filename '{resolved.name}'.",
                        )
                    )
            if resolved.suffix == ".md" and resolved.is_relative_to(vault_root):
                dst_rel_v = resolved.relative_to(vault_root).as_posix()
                if _is_archive_path(dst_rel_v, manifest):
                    diags.append(
                        Diagnostic(
                            code="archived_link_target",
                            severity="warning",
                            path=rel_w,
                            message=f"Live note links to archived note ({href}).",
                        )
                    )
                dst_stem = resolved.stem
                if rel_v.lower() == dec_index_rel_low:
                    decisions_index_targets.add(dst_stem)
                if rel_v.lower() == roadmap_rel_low:
                    roadmap_targets.add(dst_stem)
                if rel_v.lower() == specs_index_rel_low:
                    specs_index_targets.add(dst_stem)
                if dst_stem in adj and dst_stem != p.stem:
                    adj[p.stem].add(dst_stem)
                    inbound_refs[dst_stem] += 1

    if len(roadmap_claimants) > 1:
        diags.append(
            Diagnostic(
                code="canonical_conflict",
                severity="error",
                path=roadmap_claimants[0],
                message=f"Multiple live notes claim 'canonical_role: roadmap': {', '.join(roadmap_claimants)}.",
            )
        )

    # Ensure every decision note under decisions/ is listed in Decisions.md
    for p in live_files:
        rel_v = rel_vault_map[p]
        if _is_under_dir(rel_v, manifest.paths.decisions) and rel_v.lower() != dec_index_rel_low:
            if p.stem not in decisions_index_targets:
                diags.append(
                    Diagnostic(
                        code="unindexed_decision",
                        severity="error",
                        path=rel_ws_map[p],
                        message=f"Decision '{p.name}' is not linked from '{manifest.paths.decisions_index}'.",
                    )
                )

    # Active specs linked from Roadmap.md (or from specs/Specs.md index for large repos)
    specs_linked = roadmap_targets | specs_index_targets
    for p in live_files:
        rel_v = rel_vault_map[p]
        if _is_under_dir(rel_v, "specs") and rel_v.lower() != specs_index_rel_low:
            if p.stem not in specs_linked:
                diags.append(
                    Diagnostic(
                        code="unlinked_spec",
                        severity=strict_sev,
                        path=rel_ws_map[p],
                        message=(
                            f"Live spec '{p.name}' is not linked from '{manifest.paths.roadmap}' "
                            "or 'specs/Specs.md'. Link active specs or archive finished ones."
                        ),
                    )
                )

    _scan_plans_outside_vault(root, vault_root, diags)

    # AGENTS.md byte budget audit
    agents_report: list[dict[str, Any]] = []
    for af in _collect_agents_files(root):
        rel_af = af.relative_to(root).as_posix()
        size = af.stat().st_size
        target = (
            manifest.budgets.root_agents_bytes
            if rel_af == "AGENTS.md"
            else manifest.budgets.subdir_agents_bytes
        )
        status = "ok"
        if size > manifest.budgets.hard_cap_bytes:
            status = "over_hard_cap"
            diags.append(
                Diagnostic(
                    code="agents_over_hard_cap",
                    severity="error",
                    path=rel_af,
                    message=f"{rel_af} is {size:,} B (hard cap {manifest.budgets.hard_cap_bytes:,} B).",
                )
            )
        elif size > target:
            status = "above_target"
            diags.append(
                Diagnostic(
                    code="agents_above_target",
                    severity="warning",
                    path=rel_af,
                    message=f"{rel_af} is {size:,} B (target <= {target:,} B).",
                )
            )
        agents_report.append({"path": rel_af, "bytes": size, "target": target, "status": status})

    full_info: dict[str, Any] | None = None
    if full:
        home_stem = Path(manifest.paths.home).stem
        reachable: set[str] = set()
        if home_stem in adj:
            q: deque[str] = deque([home_stem])
            reachable.add(home_stem)
            while q:
                cur = q.popleft()
                for nxt in adj.get(cur, ()):
                    if nxt not in reachable:
                        reachable.add(nxt)
                        q.append(nxt)

        zero_inbound = sorted(
            rel_ws_map[p]
            for p in live_files
            if inbound_refs[p.stem] == 0 and p.stem != home_stem
        )
        unreachable = sorted(
            rel_ws_map[p]
            for p in live_files
            if p.stem not in reachable and p.stem != home_stem
        )
        for o in zero_inbound:
            diags.append(
                Diagnostic(
                    code="zero_inbound",
                    severity="warning",
                    path=o,
                    message="Note has 0 inbound links from live vault notes.",
                )
            )
        for u in unreachable:
            if u not in zero_inbound:
                diags.append(
                    Diagnostic(
                        code="unreachable_from_home",
                        severity="warning",
                        path=u,
                        message=f"Note is not reachable from '{manifest.paths.home}'.",
                    )
                )

        default_branch = _detect_default_branch(root)
        worktrees = _parse_worktrees(root)
        grouped: dict[str, list[dict[str, Any]]] = {"current": [], "dev": [], "sift": [], "cache": []}
        for wt in worktrees:
            cat = _classify_worktree(str(wt.get("path", "")), root, manifest.cache_worktrees)
            wt_copy = dict(wt)
            wt_path = Path(str(wt.get("path", "")))
            wt_branch = str(wt.get("branch", ""))
            if not wt.get("prunable") and not wt.get("detached") and wt_branch and wt_branch != default_branch:
                ok_a, ahead, _ = run_git_checked(["rev-list", "--count", f"{default_branch}..{wt_branch}"], root)
                if ok_a and ahead.isdigit():
                    wt_copy["ahead"] = int(ahead)
            if wt_path.is_dir() and not wt.get("prunable"):
                ok_d, dirty_out, _ = run_git_checked(["status", "--short"], wt_path)
                wt_copy["dirty_count"] = (
                    len([ln for ln in dirty_out.splitlines() if ln.strip()]) if ok_d else None
                )
            grouped[cat].append(wt_copy)

        branches_raw = _run_git(["for-each-ref", "--format=%(refname:short)", "refs/heads/"], root)
        merged_branches: list[str] = []
        unmerged_branches: list[dict[str, Any]] = []
        for b in branches_raw.splitlines():
            if not b or b == default_branch:
                continue
            ok_a, ahead, _ = run_git_checked(["rev-list", "--count", f"{default_branch}..{b}"], root)
            if ok_a and ahead == "0":
                merged_branches.append(b)
            elif ok_a and ahead.isdigit():
                unmerged_branches.append({"branch": b, "ahead": int(ahead)})

        ok_ad, all_dirty_out, _ = run_git_checked(["status", "--short"], root)
        all_dirty = [ln for ln in all_dirty_out.splitlines() if ln.strip()] if ok_ad else []
        ok_vd, vault_dirty_out, _ = run_git_checked(["status", "--short", manifest.vault], root)
        vault_dirty = [ln for ln in vault_dirty_out.splitlines() if ln.strip()] if ok_vd else []
        full_info = {
            "agents": agents_report,
            "zero_inbound": zero_inbound,
            "unreachable_from_home": unreachable,
            "default_branch": default_branch,
            "worktrees": grouped,
            "unmerged_branches": unmerged_branches,
            "merged_branches": merged_branches,
            "dirty_total": len(all_dirty) if ok_ad else None,
            "dirty_vault": len(vault_dirty) if ok_vd else None,
        }

    return _finalize(
        root,
        manifest,
        diags,
        notes_checked=len(live_files),
        full_info=full_info,
        agents_report=agents_report,
    )


def _finalize(
    root: Path,
    manifest: CoopManifest,
    diags: list[Diagnostic],
    *,
    notes_checked: int,
    full_info: dict[str, Any] | None,
    agents_report: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    errors = [d for d in diags if d.severity == "error"]
    warnings = [d for d in diags if d.severity == "warning"]
    payload: dict[str, Any] = {
        "status": "FAIL" if errors else "PASS",
        "repo_root": str(root),
        "vault": str(root / manifest.vault),
        "manifest_present": manifest.present,
        "sift_enabled": manifest.sift,
        "strict_layout": manifest.strict_layout,
        "notes_checked": notes_checked,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "diagnostics": [asdict(d) for d in diags],
    }
    if agents_report is not None:
        payload["agents"] = agents_report
    if full_info is not None:
        payload["full"] = full_info
    return payload
