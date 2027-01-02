"""Zero-dependency CLI for the Human-Agent Collaboration Protocol (`coop init`, `coop check`)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

from coop.checker import run_check
from coop.manifest import ManifestError, load_manifest, validate_relative_path
from coop.migrate import run_migrate_layout
from coop.templates import (
    render_agents_md,
    render_decisions_index,
    render_home,
    render_manifest,
    render_open_questions,
    render_roadmap,
)
from coop.triage import run_triage, verify_ledger


def _init_repo(
    repo_root: Path,
    *,
    vault: str,
    sift: bool,
    with_roadmap: bool,
    with_open_questions: bool,
    dry_run: bool,
) -> dict[str, Any]:
    root = repo_root.expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {root}")

    existing_manifest = None
    if (root / ".coop.toml").exists():
        existing_manifest = load_manifest(root)

    clean_vault = existing_manifest.vault if existing_manifest else validate_relative_path(vault, "vault")
    effective_sift = bool(existing_manifest.sift) if existing_manifest and existing_manifest.sift is not None else sift
    home_rel = existing_manifest.paths.home if existing_manifest else "Home.md"
    roadmap_rel = existing_manifest.paths.roadmap if existing_manifest else "Roadmap.md"
    decisions_idx_rel = existing_manifest.paths.decisions_index if existing_manifest else "Decisions.md"
    decisions_dir_rel = existing_manifest.paths.decisions if existing_manifest else "decisions"
    open_q_rel = existing_manifest.paths.open_questions if existing_manifest else "Open-Questions.md"

    today = dt.date.today().isoformat()
    project_name = root.name
    home_stem = Path(home_rel).stem
    roadmap_stem = Path(roadmap_rel).stem if with_roadmap else None
    decisions_stem = Path(decisions_idx_rel).stem
    open_q_stem = Path(open_q_rel).stem if with_open_questions else None

    planned: dict[Path, str] = {
        root / ".coop.toml": render_manifest(vault=clean_vault, sift=effective_sift, strict_layout=True),
        root / clean_vault / home_rel: render_home(
            project_name=project_name,
            today=today,
            roadmap_stem=roadmap_stem,
            decisions_stem=decisions_stem,
            open_questions_stem=open_q_stem,
        ),
        root / clean_vault / decisions_idx_rel: render_decisions_index(project_name=project_name),
        root / "AGENTS.md": render_agents_md(
            project_name=project_name,
            vault=clean_vault,
            sift=effective_sift,
            home_rel=home_rel,
            roadmap_rel=roadmap_rel,
        ),
        root / "CLAUDE.md": "@AGENTS.md\n",
    }
    if with_roadmap:
        planned[root / clean_vault / roadmap_rel] = render_roadmap(
            project_name=project_name,
            today=today,
            home_stem=home_stem,
            decisions_stem=decisions_stem,
        )
    if with_open_questions:
        planned[root / clean_vault / open_q_rel] = render_open_questions(
            home_stem=home_stem,
            decisions_stem=decisions_stem,
        )

    created: list[str] = []
    skipped: list[str] = []
    for target, content in planned.items():
        rel = target.relative_to(root).as_posix()
        if target.exists():
            skipped.append(rel)
            continue
        created.append(rel)
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")

    decisions_dir = root / clean_vault / decisions_dir_rel
    if not dry_run:
        decisions_dir.mkdir(parents=True, exist_ok=True)

    # Ensure Obsidian workspace state is ignored without disturbing existing entries
    ignore_entry = f"{clean_vault}/.obsidian/workspace*.json"
    gitignore = root / ".gitignore"
    gitignore_updated = False
    if gitignore.exists():
        existing_ignore = gitignore.read_text(encoding="utf-8")
        if ignore_entry not in existing_ignore.splitlines():
            gitignore_updated = True
            if not dry_run:
                sep = "" if (not existing_ignore or existing_ignore.endswith("\n")) else "\n"
                gitignore.write_text(f"{existing_ignore}{sep}{ignore_entry}\n", encoding="utf-8", newline="\n")
    else:
        gitignore_updated = True
        if not dry_run:
            gitignore.write_text(f"{ignore_entry}\n", encoding="utf-8", newline="\n")

    return {
        "repo_root": str(root),
        "vault": clean_vault,
        "sift": effective_sift,
        "strict_layout": existing_manifest.strict_layout if existing_manifest else True,
        "dry_run": dry_run,
        "created": created,
        "skipped": skipped,
        "gitignore_updated": gitignore_updated,
        "gitignore_entry": ignore_entry,
    }


def _print_init_human(report: dict[str, Any]) -> None:
    prefix = "[dry-run] " if report["dry_run"] else ""
    print(f"{prefix}Initialized coop vault in {report['repo_root']} (vault={report['vault']}, sift={report['sift']}, strict_layout={report['strict_layout']})")
    if report["created"]:
        print("Created:")
        for rel in report["created"]:
            print(f"  + {rel}")
    if report["skipped"]:
        print("Skipped (already exist):")
        for rel in report["skipped"]:
            print(f"  = {rel}")
    if report["gitignore_updated"]:
        print(f"Gitignore: ensured '{report['gitignore_entry']}'")


def _print_check_human(report: dict[str, Any]) -> None:
    print(f"Vault: {report['vault']} (strict_layout={report.get('strict_layout', False)})")
    print(f"Live Markdown notes checked: {report['notes_checked']}")
    print(f"Errors: {report['error_count']} | Warnings: {report['warning_count']}")

    for d in report["diagnostics"]:
        tag = "ERROR" if d["severity"] == "error" else "WARN "
        print(f"  [{tag}] {d['code']} ({d['path']}): {d['message']}")

    full = report.get("full")
    if full:
        print("\nAGENTS.md sizes:")
        for a in full["agents"]:
            print(f"  - {a['path']}: {a['bytes']:,} B (target <= {a['target']:,} B) [{a['status']}]")
        wt = full["worktrees"]
        print(
            f"\nGit worktrees (default={full['default_branch']}): "
            f"dev={len(wt['dev'])}, sift={len(wt['sift'])}, cache={len(wt['cache'])}"
        )
        print(
            f"Branches: {len(full['unmerged_branches'])} unmerged, "
            f"{len(full['merged_branches'])} merged"
        )
        print(f"Uncommitted files: {full['dirty_total']} total ({full['dirty_vault']} in vault)")

    print(f"\nSTATUS: {report['status']}")


def _print_triage_human(report: dict[str, Any]) -> None:
    if not report.get("ok"):
        print(f"ERROR: {report.get('error')}", file=sys.stderr)
        return
    r = report["repo"]
    print(
        f"Triage: {r['root']} (branch={r['current_branch']}, compare={r['compare_ref']}, "
        f"dirty={r['dirty_count']}, untracked={r['untracked_count']}, shallow={r['is_shallow']})"
    )
    by_bucket: dict[str, list[dict[str, Any]]] = {}
    for doc in report["documents"]:
        by_bucket.setdefault(doc["bucket"], []).append(doc)
    for bucket in (
        "competing_plan",
        "coordination_board",
        "snapshot",
        "loose_root",
        "retired_live",
        "plan_outside_vault",
        "template_dir",
        "canonical_candidate",
    ):
        items = by_bucket.get(bucket, [])
        if not items:
            continue
        print(f"\n{bucket} ({len(items)}):")
        for d in items:
            print(
                f"  - {d['path']} ({d['bytes']:,} B, {d['git_state']}, last={d['last_commit_date']}, "
                f"inbound={len(d['inbound_links'])}) -> {d['suggested_destination']}"
            )
    if report["code_collisions"]:
        print(f"\nCode collisions ({len(report['code_collisions'])}):")
        for cc in report["code_collisions"][:20]:
            print(f"  - {cc['variants']} across {cc['doc_count']} docs: {cc['warning']}")
    if report["decision_incorporated_refs"]:
        print(f"\nDecision-incorporated refs ({len(report['decision_incorporated_refs'])}):")
        for ref in report["decision_incorporated_refs"][:15]:
            print(f"  - {ref['decision_path']}:{ref['line']} -> {ref['target_path']} {ref['section_refs']}")
    if report["instruction_traps"]:
        print(f"\nInstruction traps ({len(report['instruction_traps'])}):")
        for tr in report["instruction_traps"][:15]:
            print(f"  - {tr['path']}:{tr['line']} references {tr['matched']}")
    print(f"\nSections inventoried: {len(report['sections'])} | Cited commits looked up: {len(report['commits'])}")


def _print_ledger_human(report: dict[str, Any]) -> None:
    if report.get("error"):
        print(f"ERROR: {report['error']}", file=sys.stderr)
        return
    print(f"Ledger: {report['ledger_path']}")
    print(f"Source sections: {report['source_section_count']} | Ledger rows: {report['ledger_row_count']}")
    print(f"Missing sections: {len(report['missing_section_ids'])}")
    for mid in report["missing_section_ids"][:25]:
        print(f"  - MISSING: {mid}")
    if report["invalid_dispositions"]:
        print(f"Invalid dispositions: {len(report['invalid_dispositions'])}")
        for bad in report["invalid_dispositions"]:
            print(f"  - {bad['id']}: {bad['disposition']}")
    print(f"Archived files checked: {report['archive_files_checked']} | Mismatches: {len(report['archive_mismatches'])}")
    for mm in report["archive_mismatches"]:
        print(f"  - {mm['archive_path']}: {mm['reason']}")
    print(f"\nSTATUS: {report['status']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coop",
        description="Zero-dependency CLI for the Human-Agent Collaboration Protocol (init + check).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create .coop.toml and starter unnumbered planning/ vault.")
    p_init.add_argument("--repo", type=Path, default=Path("."), help="Target repository root (default: .).")
    p_init.add_argument("--vault", default="planning", help="Relative vault folder name (default: planning).")
    sift_grp = p_init.add_mutually_exclusive_group()
    sift_grp.add_argument("--sift", dest="sift", action="store_true", help="Set sift = true (default).")
    sift_grp.add_argument("--no-sift", dest="sift", action="store_false", help="Set sift = false.")
    p_init.set_defaults(sift=True)
    rm_grp = p_init.add_mutually_exclusive_group()
    rm_grp.add_argument("--with-roadmap", dest="with_roadmap", action="store_true", help="Create Roadmap.md (default).")
    rm_grp.add_argument("--no-roadmap", dest="with_roadmap", action="store_false", help="Skip creating Roadmap.md.")
    p_init.set_defaults(with_roadmap=True)
    p_init.add_argument("--with-open-questions", action="store_true", help="Also create Open-Questions.md.")
    p_init.add_argument("--dry-run", action="store_true", help="Preview files without writing.")
    p_init.add_argument("--json", action="store_true", help="Output structured JSON.")

    p_check = sub.add_parser("check", help="Validate .coop.toml, closed layout, vault links, triage facts, or coverage ledger.")
    p_check.add_argument("--repo", type=Path, default=Path("."), help="Target repository root (default: .).")
    p_check.add_argument("--full", action="store_true", help="Also check Home reachability, worktrees, branches, and dirty files.")
    p_check.add_argument("--triage", action="store_true", help="Read-only deterministic triage inventory (docs, sections, SHAs, collisions, traps).")
    p_check.add_argument("--compare-ref", default=None, help="Git ref for ancestry comparison in --triage (default: repo default branch).")
    p_check.add_argument("--verify-ledger", type=Path, default=None, help="Validate a roadmap reconciliation ledger and archived SHA-256 digests.")
    p_check.add_argument("--triage-json", type=Path, default=None, help="Optional saved --triage --json snapshot to check --verify-ledger against.")
    p_check.add_argument("--json", action="store_true", help="Output structured JSON.")

    p_mig = sub.add_parser(
        "migrate-layout",
        help="Mechanically rename legacy numbered folders and strip ADR-NNN- prefixes (dry-run by default).",
    )
    p_mig.add_argument("--repo", type=Path, default=Path("."), help="Target repository root (default: .).")
    mode_grp = p_mig.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", dest="apply", action="store_false", help="Preview moves and link rewrites (default).")
    mode_grp.add_argument("--apply", dest="apply", action="store_true", help="Apply git mv renames and link rewrites on a clean checkout.")
    p_mig.set_defaults(apply=False)
    p_mig.add_argument("--json", action="store_true", help="Output structured JSON.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.command == "init":
        try:
            report = _init_repo(
                args.repo,
                vault=args.vault,
                sift=bool(args.sift),
                with_roadmap=bool(args.with_roadmap),
                with_open_questions=bool(args.with_open_questions),
                dry_run=bool(args.dry_run),
            )
        except (FileNotFoundError, ValueError, ManifestError) as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps({"ok": True, "data": report}, indent=2))
        else:
            _print_init_human(report)
        return 0

    if args.command == "check":
        if args.verify_ledger is not None:
            saved_triage = None
            if args.triage_json is not None:
                try:
                    saved_triage = json.loads(args.triage_json.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    print(f"ERROR: Failed to read --triage-json: {exc}", file=sys.stderr)
                    return 2
            report = verify_ledger(args.repo, args.verify_ledger, triage_report=saved_triage)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                _print_ledger_human(report)
            return 0 if report["status"] == "PASS" else 1

        if args.triage:
            report = run_triage(args.repo, compare_ref=args.compare_ref)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                _print_triage_human(report)
            return 0 if report.get("ok") else 1

        report = run_check(args.repo, full=bool(args.full))
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            _print_check_human(report)
        return 0 if report["status"] == "PASS" else 1

    if args.command == "migrate-layout":
        report = run_migrate_layout(args.repo, apply=bool(args.apply))
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            prefix = "[dry-run] " if report.get("dry_run") else ""
            if report.get("error"):
                print(f"ERROR: {report['error']}", file=sys.stderr)
            print(f"{prefix}migrate-layout: {len(report.get('moves', []))} move(s), {len(report.get('rewrites', []))} rewrite(s)")
            for mv in report.get("moves", []):
                tag = f" [strip {mv['stripped_adr_id']}]" if mv["stripped_adr_id"] else ""
                print(f"  {mv['old_path']} -> {mv['new_path']}{tag}")
            if report.get("deferred"):
                print("Deferred (handle in Commit A first):")
                for df in report["deferred"]:
                    print(f"  - {df}")
            if report.get("other_worktrees_warning"):
                print(f"Warning: {len(report['other_worktrees_warning'])} other worktree(s) exist — merge or isolate first.")
            print(f"\nSTATUS: {report['status']}")
        return 0 if report["status"] == "PASS" else 1

    return 2
