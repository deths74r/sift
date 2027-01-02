"""Read-only deterministic triage fact extractor and coverage-ledger validator (`src/coop/`).

Never mutates files, never calls LLMs, never touches Sift's SQLite database, and never guesses statuses.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path
from typing import Any

from coop.checker import (
    DATED_FILENAME_RE,
    MD_LINK_RE,
    PLAN_OUTSIDE_RE,
    RETIRED_STATUSES,
    WIKILINK_RE,
    _collect_agents_files,
    _collect_md_files,
    _detect_default_branch,
    _is_archive_path,
    _is_under_dir,
    _parse_worktrees,
    _status_word,
    parse_frontmatter,
    run_git_checked,
    strip_fences_preserve_lines,
)
from coop.manifest import CoopManifest, ManifestError, load_manifest

# Literal identifier patterns — NEVER normalize leading zeros (`E5` and `E05` stay distinct!).
CODE_RE = re.compile(r"\b(?:ADR-\d{3}|C-\d{2}|E\d{1,2}|S\d{1,2}|T\d{1,2}|U\d{1,2}|A\d{2}|P\d{2})\b")
SHA_RE = re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")
SIFT_ID_RE = re.compile(r"\b(?:tsk|ev|fnd|ho|dec|rev|esc|job|thr|lse)_[0-9a-f]{6,}\b")
REPO_PATH_RE = re.compile(r"\b(?:src|crates|planning|docs|tools|scripts|tests|watch-gui)/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+")
SECTION_REF_RE = re.compile(r"(§\s*\d+(?:\.\d+)*)")
HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
CHECKBOX_CHECKED_RE = re.compile(r"^\s*[-*]\s+\[[xX]\]\s+")
CHECKBOX_UNCHECKED_RE = re.compile(r"^\s*[-*]\s+\[\s\]\s+")

VALID_DISPOSITIONS = frozenset({"keep", "merge", "superseded", "preserve", "drop", "unclear"})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _detect_vault_root_fallback(repo_root: Path, manifest: CoopManifest) -> tuple[Path, str]:
    vault_root = repo_root / manifest.vault
    return vault_root, manifest.vault


def _code_base_key(code: str) -> str:
    """Group leading-zero variants solely for flagging semantic collision candidates."""
    m = re.match(r"^([A-Z-]+)0*(\d+)$", code)
    if not m:
        return code
    return f"{m.group(1)}{m.group(2)}"


def _extract_sections(
    doc_key: str,
    rel_ws: str,
    raw_text: str,
) -> list[dict[str, Any]]:
    norm = raw_text.replace("\r\n", "\n")
    fm, body_start_line, _ = parse_frontmatter(norm)
    _ = fm
    raw_lines = norm.splitlines()
    if body_start_line > 1:
        body_lines = [""] * (body_start_line - 1) + raw_lines[body_start_line - 1 :]
    else:
        body_lines = raw_lines
    cleaned_lines = strip_fences_preserve_lines("\n".join(body_lines)).splitlines()

    sections: list[dict[str, Any]] = []
    heading_stack: list[tuple[int, str]] = []
    cur_start = body_start_line
    cur_path = "(top)"
    sec_idx = 0

    def _flush(end_line: int) -> None:
        nonlocal sec_idx
        if end_line < cur_start:
            return
        slice_raw = "\n".join(raw_lines[cur_start - 1 : end_line])
        slice_clean = "\n".join(cleaned_lines[cur_start - 1 : end_line])
        if not slice_clean.strip() and cur_path == "(top)":
            return
        sec_idx += 1
        checked = sum(1 for ln in slice_clean.splitlines() if CHECKBOX_CHECKED_RE.match(ln))
        unchecked = sum(1 for ln in slice_clean.splitlines() if CHECKBOX_UNCHECKED_RE.match(ln))
        codes = sorted(set(CODE_RE.findall(slice_clean)))
        shas = sorted(set(SHA_RE.findall(slice_clean)))
        paths = sorted(set(REPO_PATH_RE.findall(slice_clean)))
        sift_ids = sorted(set(SIFT_ID_RE.findall(slice_clean)))
        sections.append(
            {
                "id": f"{doc_key}#{sec_idx:03d}",
                "doc_path": rel_ws,
                "heading_path": cur_path,
                "start_line": cur_start,
                "end_line": end_line,
                "content_sha256": _sha256_bytes(slice_raw.encode("utf-8")),
                "checked_boxes": checked,
                "unchecked_boxes": unchecked,
                "codes": codes,
                "cited_shas": shas,
                "cited_paths": paths,
                "sift_ids": sift_ids,
            }
        )

    for line_no in range(body_start_line, len(cleaned_lines) + 1):
        hm = HEADING_RE.match(cleaned_lines[line_no - 1])
        if hm:
            _flush(line_no - 1)
            level = len(hm.group(1))
            title = hm.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            cur_path = " > ".join(t for _, t in heading_stack)
            cur_start = line_no
    _flush(len(raw_lines))
    return sections


def _batch_git_lookup_shas(
    repo_root: Path,
    shas: list[str],
    head_sha: str,
    compare_ref: str,
) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    if not shas:
        return results

    # Check if repository has readable history at all
    ok_git, _, _ = run_git_checked(["rev-parse", "--git-dir"], repo_root)
    if not ok_git:
        for s in shas:
            results[s] = {"state": "unknown", "reason": "not_a_git_repo"}
        return results

    # Single batched `git cat-file --batch-check` call
    try:
        proc = subprocess.run(
            ["git", "cat-file", "--batch-check"],
            cwd=repo_root,
            input="\n".join(shas) + "\n",
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        for s in shas:
            results[s] = {"state": "unknown", "reason": str(exc)}
        return results

    if proc.returncode != 0:
        for s in shas:
            results[s] = {"state": "unknown", "reason": proc.stderr.strip() or "cat_file_failed"}
        return results

    # Build bounded revert-commit lookup once
    ok_rev, rev_out, _ = run_git_checked(
        ["log", "--all", "-n", "1000", "--grep=This reverts commit", "--format=%H\t%B\x1e"],
        repo_root,
    )
    reverts_by_prefix: dict[str, list[str]] = {}
    if ok_rev and rev_out:
        for rec in rev_out.split("\x1e"):
            rec = rec.strip()
            if not rec or "\t" not in rec:
                continue
            r_sha, body = rec.split("\t", 1)
            for m in re.finditer(r"This reverts commit ([0-9a-f]{7,40})", body):
                reverts_by_prefix.setdefault(m.group(1)[:7], []).append(r_sha[:12])

    lines = proc.stdout.splitlines()
    for raw_q, out_line in zip(shas, lines):
        parts = out_line.split()
        if len(parts) >= 2 and parts[1] == "missing":
            results[raw_q] = {"state": "not_found"}
            continue
        if len(parts) >= 2 and parts[1] == "ambiguous":
            results[raw_q] = {"state": "ambiguous"}
            continue
        if len(parts) < 2 or parts[1] != "commit":
            results[raw_q] = {"state": "not_found", "object_type": parts[1] if len(parts) >= 2 else "unknown"}
            continue

        full_sha = parts[0]
        ok_meta, meta_out, _ = run_git_checked(
            ["show", "-s", "--format=%cs\t%s", full_sha], repo_root
        )
        commit_date, subject = (meta_out.split("\t", 1) if ok_meta and "\t" in meta_out else ("unknown", "unknown"))

        # Ancestry vs HEAD and compare_ref
        ok_ah, _, _ = run_git_checked(["merge-base", "--is-ancestor", full_sha, head_sha], repo_root)
        anc_head: bool | str = True if ok_ah else (False if head_sha else "unknown")
        ok_ac, _, _ = run_git_checked(["merge-base", "--is-ancestor", full_sha, compare_ref], repo_root)
        anc_compare: bool | str = True if ok_ac else (False if compare_ref else "unknown")

        ok_br, br_out, _ = run_git_checked(
            ["branch", "--contains", full_sha, "--format=%(refname:short)"], repo_root
        )
        branches = [b for b in br_out.splitlines() if b.strip()] if ok_br else []

        ok_files, files_out, _ = run_git_checked(
            ["diff-tree", "-m", "--first-parent", "--no-commit-id", "--name-only", "-r", full_sha], repo_root
        )
        changed = [f for f in files_out.splitlines() if f.strip()] if ok_files else []
        touches_docs = any(f.endswith(".md") or f.startswith(("planning/", "docs/")) for f in changed)
        touches_tests = any("test" in f.lower() for f in changed)
        touches_code = any(
            not f.endswith(".md") and not f.startswith(("planning/", "docs/")) for f in changed
        )

        later_commits: int | str = "unknown"
        if changed and anc_head is True:
            ok_lat, lat_out, _ = run_git_checked(
                ["rev-list", "--count", f"{full_sha}..{head_sha}", "--", *changed[:20]],
                repo_root,
            )
            if ok_lat and lat_out.isdigit():
                later_commits = int(lat_out)

        results[raw_q] = {
            "state": "found",
            "full_sha": full_sha,
            "date": commit_date,
            "subject": subject,
            "is_ancestor_of_head": anc_head,
            "is_ancestor_of_compare": anc_compare,
            "containing_branches": branches,
            "changed_files_count": len(changed),
            "touches_code": touches_code,
            "touches_tests": touches_tests,
            "touches_docs": touches_docs,
            "reverted_by": reverts_by_prefix.get(full_sha[:7], []),
            "later_commits_on_same_files": later_commits,
        }
    return results


def _classify_triage_bucket(rel_v: str, manifest: CoopManifest, fm: dict[str, Any]) -> str:
    low = rel_v.lower()
    file_name = Path(rel_v).name
    if _is_archive_path(rel_v, manifest):
        return "archive"
    if _is_under_dir(rel_v, manifest.paths.decisions) or _is_under_dir(rel_v, "decisions") or _is_under_dir(rel_v, "03-Decisions"):
        return "decision"
    if _is_under_dir(rel_v, "templates") or _is_under_dir(rel_v, "05-Templates"):
        return "template_dir"
    if _is_under_dir(rel_v, "handoffs"):
        return "handoff"
    if _is_under_dir(rel_v, "research") or _is_under_dir(rel_v, "04-Research"):
        return "research_or_spec"
    if _is_under_dir(rel_v, "specs") or _is_under_dir(rel_v, "06-Specs"):
        return "research_or_spec"
    if _is_under_dir(rel_v, "architecture") or _is_under_dir(rel_v, "01-Architecture"):
        return "architecture"
    if _is_under_dir(rel_v, "assets"):
        return "asset_note"

    fm_type = str(fm.get("type", "")).strip().lower()
    fm_status = _status_word(fm.get("status", ""))
    if low in (
        manifest.paths.home.lower(),
        manifest.paths.decisions_index.lower(),
        manifest.paths.open_questions.lower(),
        manifest.paths.guide.lower(),
        "00-home.md",
        "00-how-to-use-this-vault.md",
    ):
        return "canonical_candidate"
    if fm_type == "coordination" or "active-threads" in low:
        return "coordination_board"
    if DATED_FILENAME_RE.search(file_name) or fm_type == "thread-brief":
        return "snapshot"
    if fm_type == "roadmap" or "roadmap" in low or "build-order" in low or "architecture-plan" in low:
        return "competing_plan"
    if fm_status in RETIRED_STATUSES:
        return "retired_live"
    if "/" not in rel_v:
        return "loose_root"
    return "unclassified"


def run_triage(repo_root: Path, *, compare_ref: str | None = None) -> dict[str, Any]:
    root = repo_root.expanduser().resolve()
    try:
        manifest = load_manifest(root)
    except ManifestError as exc:
        return {"ok": False, "error": str(exc), "repo_root": str(root)}

    vault_root, vault_rel = _detect_vault_root_fallback(root, manifest)
    default_branch = _detect_default_branch(root)
    cmp_ref = (compare_ref or default_branch).strip()

    ok_br, cur_branch, _ = run_git_checked(["branch", "--show-current"], root)
    ok_hd, head_sha, _ = run_git_checked(["rev-parse", "HEAD"], root)
    ok_cmp, cmp_sha, _ = run_git_checked(["rev-parse", cmp_ref], root)
    ok_sh, shallow_out, _ = run_git_checked(["rev-parse", "--is-shallow-repository"], root)
    ok_up, up_out, _ = run_git_checked(["rev-list", "--left-right", "--count", "@{upstream}...HEAD"], root)
    upstream_div: dict[str, int] | str = "unknown"
    if ok_up and len(up_out.split()) == 2:
        behind_s, ahead_s = up_out.split()
        if behind_s.isdigit() and ahead_s.isdigit():
            upstream_div = {"behind": int(behind_s), "ahead": int(ahead_s)}

    ok_st, st_out, _ = run_git_checked(["status", "--porcelain"], root)
    dirty_paths: list[str] = []
    untracked_paths: list[str] = []
    dirty_set: set[str] = set()
    untracked_set: set[str] = set()
    if ok_st:
        for ln in st_out.splitlines():
            if len(ln) < 4:
                continue
            code = ln[:2]
            rel_p = ln[3:].strip().replace("\\", "/")
            if " -> " in rel_p:
                rel_p = rel_p.split(" -> ", 1)[1]
            if code == "??":
                untracked_paths.append(rel_p)
                untracked_set.add(rel_p)
            else:
                dirty_paths.append(rel_p)
                dirty_set.add(rel_p)

    md_files = _collect_md_files(vault_root)
    # Also scan stray plan/roadmap notes at repo root or docs/
    stray_outside: list[Path] = []
    for p in sorted(root.glob("*.md")):
        if p.name not in ("README.md", "AGENTS.md", "CLAUDE.md", "DEVELOPMENT.md", "LICENSE.md") and PLAN_OUTSIDE_RE.search(p.stem):
            stray_outside.append(p)
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        for p in sorted(docs_dir.rglob("*.md")):
            if not p.is_relative_to(vault_root) and PLAN_OUTSIDE_RE.search(p.stem):
                stray_outside.append(p)

    documents: list[dict[str, Any]] = []
    inbound_map: dict[str, list[dict[str, Any]]] = {}
    all_raw_by_path: dict[str, str] = {}
    sections: list[dict[str, Any]] = []
    all_cited_shas: set[str] = set()
    code_locations: dict[str, list[dict[str, str]]] = {}
    decision_docs: list[tuple[str, str]] = []
    reconcile_buckets = frozenset({"competing_plan", "coordination_board", "snapshot", "loose_root", "retired_live"})

    # Pass 1: collect metadata and raw links
    stem_to_rel_ws: dict[str, list[str]] = {}
    for p in md_files:
        rel_w = p.relative_to(root).as_posix()
        stem_to_rel_ws.setdefault(p.stem, []).append(rel_w)

    for p in [*md_files, *stray_outside]:
        rel_w = p.relative_to(root).as_posix()
        rel_v = p.relative_to(vault_root).as_posix() if p.is_relative_to(vault_root) else rel_w
        raw_bytes = p.read_bytes()
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        all_raw_by_path[rel_w] = raw_text
        fm, _, fm_warnings = parse_frontmatter(raw_text)
        bucket = (
            "plan_outside_vault"
            if p in stray_outside
            else _classify_triage_bucket(rel_v, manifest, fm)
        )

        # Git per-file state
        ok_blob, blob_sha, _ = run_git_checked(["rev-parse", f"HEAD:{rel_w}"], root)
        ok_last, last_out, _ = run_git_checked(["log", "-n", "1", "--format=%H\t%cs", "--", rel_w], root)
        last_sha, last_date = (last_out.split("\t", 1) if ok_last and "\t" in last_out else ("unknown", "unknown"))
        if rel_w in untracked_set:
            g_state = "untracked"
        elif rel_w in dirty_set:
            g_state = "tracked_dirty"
        elif ok_blob:
            g_state = "tracked_clean"
        else:
            g_state = "unknown"

        doc_entry = {
            "path": rel_w,
            "vault_rel": rel_v,
            "bucket": bucket,
            "bytes": len(raw_bytes),
            "sha256": _sha256_bytes(raw_bytes),
            "git_blob_sha": blob_sha if ok_blob else None,
            "git_state": g_state,
            "last_commit_sha": last_sha,
            "last_commit_date": last_date,
            "frontmatter": fm,
            "frontmatter_warnings": fm_warnings,
            "suggested_destination": _suggest_destination(bucket, rel_v),
        }
        documents.append(doc_entry)

        if bucket == "decision":
            decision_docs.append((rel_w, raw_text))

        # Collect inbound links with exact 1-based line numbers
        cleaned = strip_fences_preserve_lines(raw_text)
        for line_no, line in enumerate(cleaned.splitlines(), start=1):
            for wm in WIKILINK_RE.finditer(line):
                tgt = Path(wm.group(1).strip()).stem
                for dst in stem_to_rel_ws.get(tgt, []):
                    inbound_map.setdefault(dst, []).append(
                        {"source": rel_w, "line": line_no, "raw": wm.group(0)}
                    )
            for mm in MD_LINK_RE.finditer(line):
                href = mm.group(1).strip()
                if href.startswith(("http://", "https://", "obsidian://", "file://", "mailto:", "#")):
                    continue
                href_no_anchor = href.split("#", 1)[0].strip()
                if not href_no_anchor:
                    continue
                resolved = (p.parent / href_no_anchor).resolve()
                if resolved.exists() and resolved.is_relative_to(root):
                    dst = resolved.relative_to(root).as_posix()
                    inbound_map.setdefault(dst, []).append(
                        {"source": rel_w, "line": line_no, "raw": href}
                    )

        # Extract line-ranged sections for competing / triage-relevant documents
        if bucket in reconcile_buckets or bucket == "plan_outside_vault":
            doc_key = p.stem
            doc_secs = _extract_sections(doc_key, rel_w, raw_text)
            sections.extend(doc_secs)
            for s in doc_secs:
                all_cited_shas.update(s["cited_shas"])
                for code in s["codes"]:
                    code_locations.setdefault(code, []).append(
                        {"section_id": s["id"], "doc_path": rel_w, "heading": s["heading_path"]}
                    )

    for doc in documents:
        doc["inbound_links"] = inbound_map.get(doc["path"], [])

    # Detect semantic code collisions (skip routine ADR-* citations; sort leading-zero variants first!)
    by_base_key: dict[str, set[str]] = {}
    for code in code_locations:
        if code.startswith("ADR-"):
            continue
        by_base_key.setdefault(_code_base_key(code), set()).add(code)
    code_collisions: list[dict[str, Any]] = []
    for base_k, variants in sorted(by_base_key.items()):
        docs_for_key = {
            loc["doc_path"] for v in variants for loc in code_locations.get(v, [])
        }
        if len(variants) > 1 or len(docs_for_key) > 1:
            code_collisions.append(
                {
                    "base_key": base_k,
                    "variants": sorted(variants),
                    "doc_count": len(docs_for_key),
                    "docs": sorted(docs_for_key),
                    "warning": (
                        "Leading-zero variants share a base number — verify meaning before merging."
                        if len(variants) > 1
                        else "Literal identifier appears across multiple competing docs — compare meanings."
                    ),
                }
            )
    code_collisions.sort(key=lambda c: (0 if len(c["variants"]) > 1 else 1, c["base_key"]))

    # Detect decision documents that incorporate sections of competing roadmaps by reference!
    reconcile_stems = {
        Path(d["path"]).stem: d["path"]
        for d in documents
        if d["bucket"] in reconcile_buckets
    }
    decision_incorporated_refs: list[dict[str, Any]] = []
    for dec_path, dec_text in decision_docs:
        cleaned = strip_fences_preserve_lines(dec_text)
        for line_no, line in enumerate(cleaned.splitlines(), start=1):
            for stem, target_path in reconcile_stems.items():
                if stem in line:
                    sec_refs = SECTION_REF_RE.findall(line)
                    decision_incorporated_refs.append(
                        {
                            "decision_path": dec_path,
                            "line": line_no,
                            "target_path": target_path,
                            "section_refs": sec_refs,
                            "excerpt": line.strip()[:180],
                        }
                    )

    # Detect AGENTS.md / CLAUDE.md instruction traps referencing legacy/competing docs
    watch_names = sorted(
        {
            Path(d["path"]).name
            for d in documents
            if d["bucket"] in {"competing_plan", "coordination_board", "snapshot", "loose_root"}
        }
        | {
            Path(d["path"]).stem
            for d in documents
            if d["bucket"] in {"competing_plan", "coordination_board", "snapshot"}
        }
    )
    instruction_traps: list[dict[str, Any]] = []
    inst_files = list(_collect_agents_files(root))
    claude_md = root / "CLAUDE.md"
    if claude_md.is_file():
        inst_files.append(claude_md)
    for af in inst_files:
        rel_af = af.relative_to(root).as_posix()
        txt = af.read_text(encoding="utf-8", errors="replace")
        for line_no, line in enumerate(txt.splitlines(), start=1):
            matched = [nm for nm in watch_names if nm and nm in line]
            if matched:
                instruction_traps.append(
                    {
                        "path": rel_af,
                        "line": line_no,
                        "matched": matched,
                        "text": line.strip()[:180],
                    }
                )

    commits = _batch_git_lookup_shas(
        root,
        sorted(all_cited_shas),
        head_sha if ok_hd else "",
        cmp_ref if ok_cmp else "",
    )

    return {
        "schema": "coop-triage-v1",
        "ok": True,
        "repo": {
            "root": str(root),
            "vault": vault_rel,
            "manifest_present": manifest.present,
            "sift_enabled": manifest.sift,
            "strict_layout": manifest.strict_layout,
            "current_branch": cur_branch if ok_br else "unknown",
            "head_sha": head_sha if ok_hd else "unknown",
            "compare_ref": cmp_ref,
            "compare_sha": cmp_sha if ok_cmp else "unknown",
            "is_shallow": (shallow_out == "true") if ok_sh else "unknown",
            "upstream_divergence": upstream_div,
            "dirty_count": len(dirty_paths),
            "untracked_count": len(untracked_paths),
            "dirty_paths": dirty_paths,
            "untracked_paths": untracked_paths,
            "worktrees": _parse_worktrees(root),
        },
        "documents": documents,
        "sections": sections,
        "commits": commits,
        "code_collisions": code_collisions,
        "decision_incorporated_refs": decision_incorporated_refs,
        "instruction_traps": instruction_traps,
    }


def _suggest_destination(bucket: str, rel_v: str) -> str:
    if bucket == "competing_plan":
        return "keep_one_roadmap_or_move_to_specs_or_archive"
    if bucket == "coordination_board":
        return "retire_to_sift_then_archive"
    if bucket == "snapshot":
        return "extract_open_blockers_then_archive"
    if bucket == "loose_root":
        return "treat_as_untrusted_data_salvage_or_archive"
    if bucket == "template_dir":
        return "archive_templates_out_of_vault"
    if bucket == "retired_live":
        return "move_to_archive"
    if bucket == "plan_outside_vault":
        return "consolidate_into_canonical_roadmap_or_archive"
    return "keep"


def verify_ledger(
    repo_root: Path,
    ledger_path: Path,
    *,
    triage_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify every source section ID is accounted for in the ledger and archived digests match verbatim."""
    root = repo_root.expanduser().resolve()
    lp = ledger_path if ledger_path.is_absolute() else (root / ledger_path)
    if not lp.is_file():
        return {"status": "FAIL", "error": f"Ledger file not found: {lp}"}

    text = lp.read_text(encoding="utf-8", errors="replace")
    ledger_rows: dict[str, dict[str, str]] = {}
    invalid_dispositions: list[dict[str, str]] = []
    archive_checks: list[dict[str, Any]] = []
    archive_mismatches: list[dict[str, str]] = []

    in_archive_section = False
    for line in text.splitlines():
        s = line.strip()
        if s.lower().startswith("## archived sources"):
            in_archive_section = True
            continue
        if s.startswith("## ") and not s.lower().startswith("## archived sources"):
            in_archive_section = False
            continue
        if not (s.startswith("|") and s.endswith("|")):
            continue
        cols = [c.strip().strip("`") for c in s[1:-1].split("|")]
        if len(cols) < 3 or all(set(c) <= {"-", ":", " "} for c in cols):
            continue
        if in_archive_section:
            if cols[0].lower() in ("archive path", "archived path"):
                continue
            arch_rel, orig_rel, expected_sha = cols[0], cols[1], cols[2].lower()
            arch_file = root / arch_rel
            if not arch_file.is_file():
                archive_mismatches.append(
                    {"archive_path": arch_rel, "reason": "archived_file_missing"}
                )
                continue
            actual_sha = _sha256_bytes(arch_file.read_bytes()).lower()
            ok = actual_sha == expected_sha
            archive_checks.append(
                {"archive_path": arch_rel, "original_path": orig_rel, "ok": ok, "actual_sha256": actual_sha}
            )
            if not ok:
                archive_mismatches.append(
                    {
                        "archive_path": arch_rel,
                        "reason": "sha256_mismatch",
                        "expected": expected_sha,
                        "actual": actual_sha,
                    }
                )
            continue

        if cols[0].lower() in ("id", "section id", "source id"):
            continue
        sec_id = cols[0]
        disp = cols[1].lower()
        ledger_rows[sec_id] = {
            "disposition": disp,
            "destination": cols[2] if len(cols) > 2 else "",
            "evidence": cols[3] if len(cols) > 3 else "",
            "decided_by": cols[4] if len(cols) > 4 else "",
        }
        disp_word = disp.split("(", 1)[0].split(" ", 1)[0].strip()
        if disp_word not in VALID_DISPOSITIONS:
            invalid_dispositions.append({"id": sec_id, "disposition": cols[1]})

    report = triage_report if triage_report is not None else run_triage(root)
    source_ids = [s["id"] for s in report.get("sections", [])]
    missing_ids = [sid for sid in source_ids if sid not in ledger_rows]

    ok = not missing_ids and not invalid_dispositions and not archive_mismatches
    return {
        "status": "PASS" if ok else "FAIL",
        "ledger_path": str(lp),
        "source_section_count": len(source_ids),
        "ledger_row_count": len(ledger_rows),
        "missing_section_ids": missing_ids,
        "invalid_dispositions": invalid_dispositions,
        "archive_files_checked": len(archive_checks),
        "archive_mismatches": archive_mismatches,
    }
