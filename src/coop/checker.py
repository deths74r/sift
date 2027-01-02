"""Deterministic, read-only vault, readability, budget, and Git hygiene checker."""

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
COMMIT_HEX_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
VALID_DECISION_STATUSES = frozenset({"proposed", "accepted", "replaced", "superseded"})
VALID_PROGRESS_VALUES = frozenset({"idea", "planned", "in progress", "built", "dropped", "verified"})
IGNORED_DIRS = frozenset({".git", "target", "node_modules", ".venv", "__pycache__", "dist", "build"})


@dataclass(frozen=True)
class Diagnostic:
    code: str
    severity: str  # "error" | "warning"
    path: str
    message: str


def _run_git(args: list[str], cwd: Path) -> str:
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def _strip_fences(text: str) -> str:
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
            continue
        if not in_fence:
            lines.append(line)
    return "\n".join(lines)


def _strip_frontmatter(text: str) -> str:
    norm = text.replace("\r\n", "\n")
    if norm.startswith("---\n"):
        end = norm.find("\n---\n", 4)
        if end != -1:
            return norm[end + 5 :]
    return norm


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


def _detect_default_branch(repo_root: Path) -> str:
    sym = _run_git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], repo_root)
    if sym and "/" in sym:
        return sym.split("/", 1)[1]
    for cand in ("main", "master", "trunk"):
        if _run_git(["rev-parse", "--verify", f"refs/heads/{cand}"], repo_root):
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


def _audit_readability(
    rel_ws: str,
    rel_vault: str,
    raw_text: str,
    manifest: CoopManifest,
    diags: list[Diagnostic],
) -> None:
    body = _strip_fences(_strip_frontmatter(raw_text))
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
    is_decision = (
        _is_under_dir(rel_vault, manifest.paths.decisions) and not is_decision_index
    )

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
        raw_status = fields.get("status", "")
        status_word = raw_status.split("(", 1)[0].strip().lower()
        if not raw_status:
            diags.append(
                Diagnostic(
                    code="invalid_decision_status",
                    severity="error",
                    path=rel_ws,
                    message="Decision note missing '- **Status:** Proposed | Accepted | Replaced'.",
                )
            )
        elif status_word not in VALID_DECISION_STATUSES:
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

    # Check Progress / Proof honesty in handoffs and per-item roadmap sections
    if is_handoff or is_roadmap:
        sections = re.split(r"(?m)^###\s+", top) if is_roadmap else [top]
        for sec in sections:
            sec_fields = _extract_fields(sec)
            prog = sec_fields.get("progress", "")
            if prog:
                prog_key = prog.split("(", 1)[0].strip().lower()
                if prog_key not in VALID_PROGRESS_VALUES:
                    diags.append(
                        Diagnostic(
                            code="invalid_progress_value",
                            severity="warning",
                            path=rel_ws,
                            message=f"Progress value {prog!r} is not in Idea | Planned | In progress | Built | Dropped.",
                        )
                    )
                proof = sec_fields.get("proof", "").strip().lower()
                if prog_key == "verified" and (not proof or proof.startswith("not verified")):
                    diags.append(
                        Diagnostic(
                            code="unbacked_verified",
                            severity="error",
                            path=rel_ws,
                            message="Item marked 'Verified' without supporting evidence in '**Proof:**'.",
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
                message="No .coop.toml found; using default layout (planning/, Home.md, Decisions.md, decisions/, archive/).",
            )
        )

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

    # Index exact stems and lower-case stems for duplicate & case-collision detection
    exact_stem_map: dict[str, list[Path]] = {}
    lower_stem_map: dict[str, list[Path]] = {}
    exact_name_by_dir: dict[tuple[Path, str], list[Path]] = {}
    rel_vault_map: dict[Path, str] = {}
    rel_ws_map: dict[Path, str] = {}
    live_files: list[Path] = []

    for p in md_files:
        rel_v = p.relative_to(vault_root).as_posix()
        rel_w = p.relative_to(root).as_posix()
        rel_vault_map[p] = rel_v
        rel_ws_map[p] = rel_w
        is_arch = _is_under_dir(rel_v, manifest.paths.archive) or _is_under_dir(rel_v, "99-Archive")
        if not is_arch:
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

    # Also include archived stems as fallback for link resolution (while warning on live collisions)
    all_exact_stems: dict[str, list[Path]] = {}
    all_lower_stems: dict[str, list[Path]] = {}
    for p in md_files:
        all_exact_stems.setdefault(p.stem, []).append(p)
        all_lower_stems.setdefault(p.stem.lower(), []).append(p)

    adj: dict[str, set[str]] = {p.stem: set() for p in live_files}
    inbound_refs: dict[str, int] = {p.stem: 0 for p in live_files}
    decisions_index_targets: set[str] = set()
    dec_index_rel_low = manifest.paths.decisions_index.lower()

    for p in live_files:
        rel_v = rel_vault_map[p]
        rel_w = rel_ws_map[p]
        raw_text = p.read_text(encoding="utf-8")
        cleaned = _strip_fences(_strip_frontmatter(raw_text))

        _audit_readability(rel_w, rel_v, raw_text, manifest, diags)

        # Wikilinks
        for m in WIKILINK_RE.finditer(cleaned):
            raw_target = m.group(1).strip()
            if not raw_target:
                continue
            target_stem = Path(raw_target).stem if "/" in raw_target or raw_target.lower().endswith(".md") else raw_target
            if target_stem in all_exact_stems:
                if rel_v.lower() == dec_index_rel_low:
                    decisions_index_targets.add(target_stem)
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
        for m in MD_LINK_RE.finditer(cleaned):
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
            # Check exact filename casing against actual directory listing (catches mismatches on Windows)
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
                dst_stem = resolved.stem
                if rel_v.lower() == dec_index_rel_low:
                    decisions_index_targets.add(dst_stem)
                if dst_stem in adj and dst_stem != p.stem:
                    adj[p.stem].add(dst_stem)
                    inbound_refs[dst_stem] += 1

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
                ahead = _run_git(["rev-list", "--count", f"{default_branch}..{wt_branch}"], root)
                if ahead.isdigit():
                    wt_copy["ahead"] = int(ahead)
            if wt_path.is_dir() and not wt.get("prunable"):
                dirty = [ln for ln in _run_git(["status", "--short"], wt_path).splitlines() if ln.strip()]
                wt_copy["dirty_count"] = len(dirty)
            grouped[cat].append(wt_copy)

        branches_raw = _run_git(["for-each-ref", "--format=%(refname:short)", "refs/heads/"], root)
        merged_branches: list[str] = []
        unmerged_branches: list[dict[str, Any]] = []
        for b in branches_raw.splitlines():
            if not b or b == default_branch:
                continue
            ahead = _run_git(["rev-list", "--count", f"{default_branch}..{b}"], root)
            if ahead == "0":
                merged_branches.append(b)
            elif ahead.isdigit():
                unmerged_branches.append({"branch": b, "ahead": int(ahead)})

        all_dirty = [ln for ln in _run_git(["status", "--short"], root).splitlines() if ln.strip()]
        vault_dirty = [
            ln for ln in _run_git(["status", "--short", manifest.vault], root).splitlines() if ln.strip()
        ]
        full_info = {
            "agents": agents_report,
            "zero_inbound": zero_inbound,
            "unreachable_from_home": unreachable,
            "default_branch": default_branch,
            "worktrees": grouped,
            "unmerged_branches": unmerged_branches,
            "merged_branches": merged_branches,
            "dirty_total": len(all_dirty),
            "dirty_vault": len(vault_dirty),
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
