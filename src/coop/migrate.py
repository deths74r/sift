"""Safe mechanical layout migration (`coop migrate-layout`) using Python stdlib only.

Renames legacy numbered folders to plain unnumbered names and strips `ADR-NNN-` decision prefixes:
- Collision-checked before moving a single file
- Uses `git mv` (with two-step temp hop for case-only renames on Windows/macOS)
- Rewrites live `[[wikilinks]]`, relative Markdown links (preserving `#anchors`), and exact repo-relative path strings
- Adds `aliases: ["ADR-NNN"]` in YAML frontmatter (preserving existing aliases) and `"Old number"` in `Decisions.md`
- Leaves archived file bytes strictly untouched!
- Flags bare prose citations (e.g. `per ADR-025`) and external refs for manual follow-up
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath
from typing import Any

from coop.checker import (
    _is_archive_path,
    _parse_worktrees,
    parse_frontmatter,
    run_git_checked,
    strip_fences_preserve_lines,
)
from coop.manifest import ManifestError, load_manifest

LEGACY_ROOT_FILE_MAP = {
    "00-Home.md": "Home.md",
    "00-How-To-Use-This-Vault.md": "Guide.md",
}

LEGACY_DIR_MAP = {
    "01-Architecture": "architecture",
    "03-Decisions": "decisions",
    "04-Research": "research",
    "06-Specs": "specs",
    "99-Archive": "archive",
}

TEXT_EXTENSIONS = frozenset(
    {".md", ".toml", ".py", ".rs", ".sh", ".ps1", ".yml", ".yaml", ".json", ".txt", ".ts", ".tsx", ".js", ".jsx"}
)
ADR_FILE_RE = re.compile(r"^(ADR-\d{3})-(.+)\.md$", re.IGNORECASE)
BARE_ADR_RE = re.compile(r"\bADR-\d{3}\b")
WIKILINK_FULL_RE = re.compile(r"\[\[([^\]|#]+)(#[^\]|]*)?(\|[^\]]*)?\]\]")
MD_LINK_FULL_RE = re.compile(r"(!?\[[^\]]*\]\()([^)]+)(\))")


def _build_move_plan(
    root: Path,
    vault_rel: str,
    manifest_archive: str,
) -> tuple[list[dict[str, str]], list[str], list[str]]:
    """Build deterministic old_ws_rel -> new_ws_rel move list plus collisions and deferred warnings."""
    vault_root = root / vault_rel
    moves: list[dict[str, str]] = []
    collisions: list[str] = []
    deferred: list[str] = []

    if not vault_root.is_dir():
        return moves, ["Vault directory does not exist."], deferred

    ok_ls, ls_out, _ = run_git_checked(["ls-files", "--", vault_rel], root)
    tracked_files = [ln.strip().replace("\\", "/") for ln in ls_out.splitlines() if ln.strip()] if ok_ls else []

    seen_dest_low: dict[str, str] = {}
    existing_stems_low: dict[str, str] = {}

    for rel_w in tracked_files:
        p = Path(rel_w)
        if not p.as_posix().startswith(vault_rel + "/"):
            continue
        rel_v = rel_w[len(vault_rel) + 1 :]
        parts = PurePosixPath(rel_v).parts
        if not parts:
            continue

        top = parts[0]
        if top in ("02-Roadmap", "05-Templates"):
            deferred.append(f"{rel_w}: reconcile/archive in Commit A before running migrate-layout.")
            continue

        new_rel_v = rel_v
        stripped_adr_id: str | None = None

        if len(parts) == 1 and top in LEGACY_ROOT_FILE_MAP:
            new_rel_v = LEGACY_ROOT_FILE_MAP[top]
        elif top in LEGACY_DIR_MAP:
            new_top = LEGACY_DIR_MAP[top]
            rest = parts[1:]
            if top == "03-Decisions" and len(rest) == 1:
                fname = rest[0]
                if fname.lower() == "adr-000-index.md":
                    new_rel_v = "Decisions.md"
                    stripped_adr_id = "ADR-000"
                else:
                    am = ADR_FILE_RE.match(fname)
                    if am:
                        stripped_adr_id = am.group(1).upper()
                        new_rel_v = f"{new_top}/{am.group(2)}.md"
                    else:
                        new_rel_v = "/".join((new_top, *rest))
            else:
                new_rel_v = "/".join((new_top, *rest))
        elif top == "decisions" and len(parts) == 2:
            am = ADR_FILE_RE.match(parts[1])
            if am:
                stripped_adr_id = am.group(1).upper()
                new_rel_v = f"decisions/{am.group(2)}.md"

        new_rel_w = f"{vault_rel}/{new_rel_v}"
        if new_rel_w != rel_w:
            low_dst = new_rel_w.lower()
            if low_dst in seen_dest_low:
                collisions.append(f"Target collision: {rel_w} and {seen_dest_low[low_dst]} -> {new_rel_w}")
                continue
            dest_abs = root / new_rel_w
            if dest_abs.exists() and dest_abs.resolve() != (root / rel_w).resolve():
                collisions.append(f"Target already exists: {rel_w} -> {new_rel_w}")
                continue
            seen_dest_low[low_dst] = rel_w

            # Also check live stem uniqueness when stripping ADR-NNN- prefixes
            if stripped_adr_id and not _is_archive_path_raw(new_rel_v, manifest_archive):
                new_stem_low = Path(new_rel_v).stem.lower()
                if new_stem_low in existing_stems_low:
                    collisions.append(
                        f"Stem collision after stripping {stripped_adr_id}: "
                        f"{rel_w} and {existing_stems_low[new_stem_low]} -> stem '{Path(new_rel_v).stem}'"
                    )
                    continue
                existing_stems_low[new_stem_low] = rel_w

            moves.append(
                {
                    "old_path": rel_w,
                    "new_path": new_rel_w,
                    "old_stem": Path(rel_w).stem,
                    "new_stem": Path(new_rel_w).stem,
                    "stripped_adr_id": stripped_adr_id or "",
                    "case_only": "true" if rel_w.lower() == new_rel_w.lower() else "false",
                }
            )
    return moves, collisions, deferred


def _is_archive_path_raw(rel_v: str, archive_dir: str) -> bool:
    low = rel_v.lower()
    arch = archive_dir.strip("/").lower()
    return low.startswith("archive/") or low.startswith("99-archive/") or (bool(arch) and low.startswith(arch + "/"))


def _inject_yaml_alias(raw_text: str, alias: str) -> str:
    """Add `alias` to YAML frontmatter `aliases:` list without duplicating or destroying existing metadata."""
    eol = "\r\n" if "\r\n" in raw_text else "\n"
    norm = raw_text.replace("\r\n", "\n")
    fm, _, _ = parse_frontmatter(norm)
    existing_aliases = fm.get("aliases")
    if isinstance(existing_aliases, list) and alias in existing_aliases:
        return raw_text
    if isinstance(existing_aliases, str) and existing_aliases == alias:
        return raw_text

    if not norm.startswith("---\n"):
        updated = f"---\naliases:\n  - {alias}\n---\n\n{norm}"
        return updated.replace("\n", eol)

    end = norm.find("\n---\n", 4)
    if end == -1:
        return raw_text
    fm_body = norm[4:end]
    rest = norm[end:]

    lines = fm_body.splitlines()
    for idx, line in enumerate(lines):
        if re.match(r"^aliases\s*:", line, re.IGNORECASE):
            val = line.split(":", 1)[1].strip()
            if val.startswith("[") and val.endswith("]"):
                inner = val[1:-1].strip()
                items = [x.strip().strip("\"'") for x in inner.split(",") if x.strip()] if inner else []
                if alias not in items:
                    items.append(alias)
                lines[idx] = "aliases: [" + ", ".join(f'"{x}"' for x in items) + "]"
            else:
                lines.insert(idx + 1, f'  - "{alias}"')
            updated = "---\n" + "\n".join(lines) + rest
            return updated.replace("\n", eol)

    lines.append("aliases:")
    lines.append(f'  - "{alias}"')
    updated = "---\n" + "\n".join(lines) + rest
    return updated.replace("\n", eol)


def _rewrite_file_contents(
    text: str,
    *,
    file_old_path: str,
    file_new_path: str,
    moves: list[dict[str, str]],
    stem_map: dict[str, tuple[str, str]],
    old_to_new_exact: list[tuple[str, str]],
    dir_prefix_map: list[tuple[str, str]],
) -> tuple[str, int, list[str]]:
    """Rewrite wikilinks, relative links, and exact repo-relative path strings; flag bare prose ADR refs."""
    eol = "\r\n" if "\r\n" in text else "\n"
    norm = text.replace("\r\n", "\n")
    changes = 0
    is_md = file_old_path.lower().endswith(".md")
    prose_flags: list[str] = []

    if is_md:
        # 1. Wikilinks: [[ADR-014-foo]] -> [[foo|ADR-014]], [[00-Home]] -> [[Home]], [[04-Research/x]] -> [[x]]
        def _repl_wiki(m: re.Match[str]) -> str:
            nonlocal changes
            raw_target = m.group(1).strip()
            anchor = m.group(2) or ""
            label = m.group(3) or ""
            old_stem = Path(raw_target).stem
            if old_stem in stem_map:
                new_stem, stripped_id = stem_map[old_stem]
                new_label = label if label else (f"|{stripped_id}" if stripped_id else "")
                new_tok = f"[[{new_stem}{anchor}{new_label}]]"
                if new_tok != m.group(0):
                    changes += 1
                return new_tok
            if "/" in raw_target:
                for old_p, new_p in dir_prefix_map:
                    if raw_target.startswith(old_p):
                        new_tgt = new_p + raw_target[len(old_p) :]
                        if new_tgt != raw_target:
                            changes += 1
                            return f"[[{new_tgt}{anchor}{label}]]"
            return m.group(0)

        norm = WIKILINK_FULL_RE.sub(_repl_wiki, norm)

        # 2. Relative Markdown links recomputed from file_new_path parent to destination new path
        move_by_old_abs = {m["old_path"]: m["new_path"] for m in moves}

        def _repl_md(m: re.Match[str]) -> str:
            nonlocal changes
            prefix, href, suffix = m.group(1), m.group(2), m.group(3)
            raw_href = href.strip()
            if not raw_href or raw_href.startswith(("http://", "https://", "obsidian://", "file://", "mailto:", "#")):
                return m.group(0)
            if "#" in raw_href:
                path_part, anchor_part = raw_href.split("#", 1)
                anchor_s = "#" + anchor_part
            else:
                path_part, anchor_s = raw_href, ""
            if not path_part:
                return m.group(0)
            old_parent = PurePosixPath(file_old_path).parent
            resolved_old = os.path.normpath(str(old_parent / path_part)).replace("\\", "/")
            new_target = move_by_old_abs.get(resolved_old)
            if new_target is None:
                for old_p, new_p in dir_prefix_map:
                    if resolved_old.startswith(old_p):
                        new_target = new_p + resolved_old[len(old_p) :]
                        break
            if new_target is not None:
                new_parent = PurePosixPath(file_new_path).parent
                recomputed = os.path.relpath(new_target, str(new_parent)).replace("\\", "/")
                new_href = f"{recomputed}{anchor_s}"
                if new_href != raw_href:
                    changes += 1
                    return f"{prefix}{new_href}{suffix}"
            return m.group(0)

        norm = MD_LINK_FULL_RE.sub(_repl_md, norm)

        # Flag bare prose ADR-NNN mentions (never blindly rewritten!)
        stripped_ids = {m["stripped_adr_id"] for m in moves if m["stripped_adr_id"]}
        if stripped_ids:
            cleaned = strip_fences_preserve_lines(norm)
            for idx, ln in enumerate(cleaned.splitlines(), start=1):
                without_links = WIKILINK_FULL_RE.sub("", MD_LINK_FULL_RE.sub("", ln))
                for bm in BARE_ADR_RE.findall(without_links):
                    if bm in stripped_ids:
                        prose_flags.append(f"{file_new_path}:{idx}: bare mention '{bm}'")

    # 3. Exact repo-relative path strings (longest prefix first)
    for old_str, new_str in old_to_new_exact:
        if old_str in norm:
            count = norm.count(old_str)
            norm = norm.replace(old_str, new_str)
            changes += count

    return norm.replace("\n", eol), changes, prose_flags


def _strip_obsolete_manifest_paths(manifest_text: str, vault_rel: str, moved_paths: set[str]) -> str:
    """Remove `[paths]` entries that now match protocol defaults after migration."""
    defaults = {
        "home": f"{vault_rel}/Home.md",
        "guide": f"{vault_rel}/Guide.md",
        "decisions": f"{vault_rel}/decisions",
        "decisions_index": f"{vault_rel}/Decisions.md",
        "archive": f"{vault_rel}/archive",
    }
    eol = "\r\n" if "\r\n" in manifest_text else "\n"
    norm = manifest_text.replace("\r\n", "\n")
    in_paths = False
    out_lines: list[str] = []
    for line in norm.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            in_paths = s.lower() == "[paths]"
            out_lines.append(line)
            continue
        if in_paths and "=" in line:
            k, _ = line.split("=", 1)
            k_low = k.strip().lower()
            if k_low in defaults and defaults[k_low] in moved_paths:
                continue
        out_lines.append(line)
    # Remove empty [paths] header if no entries remain beneath it
    final_lines: list[str] = []
    i = 0
    while i < len(out_lines):
        if out_lines[i].strip().lower() == "[paths]":
            j = i + 1
            while j < len(out_lines) and not out_lines[j].strip():
                j += 1
            if j >= len(out_lines) or out_lines[j].strip().startswith("["):
                i = j
                continue
        final_lines.append(out_lines[i])
        i += 1
    return ("\n".join(final_lines).rstrip() + "\n").replace("\n", eol)


def _git_mv_safe(root: Path, old_rel: str, new_rel: str) -> tuple[bool, str]:
    dst = root / new_rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    if old_rel.lower() == new_rel.lower() and old_rel != new_rel:
        tmp_rel = f"{old_rel}.coop-case-tmp"
        ok1, _, err1 = run_git_checked(["mv", old_rel, tmp_rel], root)
        if not ok1:
            return False, err1
        ok2, _, err2 = run_git_checked(["mv", tmp_rel, new_rel], root)
        if not ok2:
            run_git_checked(["mv", tmp_rel, old_rel], root)
            return False, err2
        return True, ""
    ok, _, err = run_git_checked(["mv", old_rel, new_rel], root)
    return ok, err


def run_migrate_layout(repo_root: Path, *, apply: bool = False) -> dict[str, Any]:
    root = repo_root.expanduser().resolve()
    try:
        manifest = load_manifest(root)
    except ManifestError as exc:
        return {"status": "FAIL", "error": str(exc)}

    vault_rel = manifest.vault
    ok_st, st_out, _ = run_git_checked(["status", "--porcelain"], root)
    dirty_files = [ln.strip() for ln in st_out.splitlines() if ln.strip()] if ok_st else []
    worktrees = _parse_worktrees(root)
    other_worktrees = [wt["path"] for wt in worktrees if Path(str(wt.get("path", ""))).resolve() != root]

    moves, collisions, deferred = _build_move_plan(root, vault_rel, manifest.paths.archive)
    if apply and dirty_files:
        return {
            "status": "FAIL",
            "applied": False,
            "error": "Working tree is dirty. Run migrate-layout only from a clean branch or dedicated worktree.",
            "dirty_count": len(dirty_files),
            "moves": moves,
        }
    if collisions:
        return {
            "status": "FAIL",
            "applied": False,
            "error": "Name/stem collisions detected; refusing to move any files.",
            "collisions": collisions,
            "moves": moves,
            "deferred": deferred,
        }

    # Build rewrite maps
    stem_map: dict[str, tuple[str, str]] = {}
    old_to_new_exact: list[tuple[str, str]] = []
    for mv in moves:
        label_id = "" if mv["stripped_adr_id"] == "ADR-000" else mv["stripped_adr_id"]
        stem_map[mv["old_stem"]] = (mv["new_stem"], label_id)
        old_to_new_exact.append((mv["old_path"], mv["new_path"]))
    for old_d, new_d in LEGACY_DIR_MAP.items():
        old_to_new_exact.append((f"{vault_rel}/{old_d}/", f"{vault_rel}/{new_d}/"))
    old_to_new_exact.sort(key=lambda pair: len(pair[0]), reverse=True)

    dir_prefix_map = sorted(
        [(f"{vault_rel}/{old_d}/", f"{vault_rel}/{new_d}/") for old_d, new_d in LEGACY_DIR_MAP.items()],
        key=lambda pair: len(pair[0]),
        reverse=True,
    )

    move_map = {mv["old_path"]: mv["new_path"] for mv in moves}
    stripped_by_new = {mv["new_path"]: mv["stripped_adr_id"] for mv in moves if mv["stripped_adr_id"]}

    ok_ls, ls_out, _ = run_git_checked(["ls-files"], root)
    all_tracked = [ln.strip().replace("\\", "/") for ln in ls_out.splitlines() if ln.strip()] if ok_ls else []

    rewrites: list[dict[str, Any]] = []
    bare_prose_flags: list[str] = []
    aliases_to_add: list[dict[str, str]] = []

    for rel_w in all_tracked:
        # Never mutate archived files so verbatim history stays untouched!
        if rel_w.startswith(f"{vault_rel}/"):
            rel_v = rel_w[len(vault_rel) + 1 :]
            if _is_archive_path_raw(rel_v, manifest.paths.archive):
                continue
        if Path(rel_w).suffix.lower() not in TEXT_EXTENSIONS:
            continue
        fp = root / rel_w
        if not fp.is_file():
            continue
        try:
            raw_text = fp.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        new_rel_w = move_map.get(rel_w, rel_w)
        updated, count, prose_flags = _rewrite_file_contents(
            raw_text,
            file_old_path=rel_w,
            file_new_path=new_rel_w,
            moves=moves,
            stem_map=stem_map,
            old_to_new_exact=old_to_new_exact,
            dir_prefix_map=dir_prefix_map,
        )
        if count > 0:
            rewrites.append({"path": new_rel_w, "old_path": rel_w, "replacements": count})
        bare_prose_flags.extend(prose_flags)
        adr_id = stripped_by_new.get(new_rel_w, "")
        if adr_id and adr_id != "ADR-000":
            aliases_to_add.append({"path": new_rel_w, "alias": adr_id})

    applied_moves = 0
    errors: list[str] = []
    if apply:
        for mv in moves:
            ok_mv, err_mv = _git_mv_safe(root, mv["old_path"], mv["new_path"])
            if not ok_mv:
                errors.append(f"git mv failed for {mv['old_path']} -> {mv['new_path']}: {err_mv}")
            else:
                applied_moves += 1

        if not errors:
            for rw in rewrites:
                fp = root / rw["path"]
                txt = fp.read_text(encoding="utf-8")
                updated, _, _ = _rewrite_file_contents(
                    txt,
                    file_old_path=rw["old_path"],
                    file_new_path=rw["path"],
                    moves=moves,
                    stem_map=stem_map,
                    old_to_new_exact=old_to_new_exact,
                    dir_prefix_map=dir_prefix_map,
                )
                fp.write_text(updated, encoding="utf-8", newline="")

            for al in aliases_to_add:
                fp = root / al["path"]
                if fp.is_file():
                    fp.write_text(
                        _inject_yaml_alias(fp.read_text(encoding="utf-8"), al["alias"]),
                        encoding="utf-8",
                        newline="",
                    )

            manifest_file = root / ".coop.toml"
            if manifest_file.is_file():
                moved_new_paths = {mv["new_path"] for mv in moves}
                moved_new_paths.update(
                    f"{vault_rel}/{LEGACY_DIR_MAP[d]}"
                    for d in LEGACY_DIR_MAP
                    if (root / vault_rel / LEGACY_DIR_MAP[d]).is_dir()
                )
                manifest_file.write_text(
                    _strip_obsolete_manifest_paths(
                        manifest_file.read_text(encoding="utf-8"), vault_rel, moved_new_paths
                    ),
                    encoding="utf-8",
                    newline="",
                )

    return {
        "status": "PASS" if not errors else "FAIL",
        "applied": bool(apply and not errors),
        "dry_run": not apply,
        "moves": moves,
        "applied_moves": applied_moves,
        "rewrites": rewrites,
        "aliases_to_add": aliases_to_add,
        "deferred": deferred,
        "bare_prose_flags": bare_prose_flags[:50],
        "other_worktrees_warning": other_worktrees,
        "manual_follow_ups": [
            "Update any Sift project_context, open Sift handoffs, or global skill references outside Git.",
            "Review bare prose ADR citations listed in bare_prose_flags before deleting old aliases.",
        ]
        if moves
        else [],
        "errors": errors,
    }
