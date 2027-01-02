"""Zero-dependency CLI for the Human-Agent Collaboration Protocol (`coop init`, `coop check`)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

from coop.checker import run_check
from coop.manifest import validate_relative_path
from coop.templates import (
    render_agents_md,
    render_decisions_index,
    render_home,
    render_manifest,
    render_open_questions,
    render_roadmap,
)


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

    clean_vault = validate_relative_path(vault, "vault")
    today = dt.date.today().isoformat()
    project_name = root.name

    planned: dict[Path, str] = {
        root / ".coop.toml": render_manifest(vault=clean_vault, sift=sift),
        root / clean_vault / "Home.md": render_home(
            project_name=project_name,
            today=today,
            with_roadmap=with_roadmap,
            with_open_questions=with_open_questions,
        ),
        root / clean_vault / "Decisions.md": render_decisions_index(project_name=project_name),
        root / "AGENTS.md": render_agents_md(project_name=project_name, vault=clean_vault, sift=sift),
        root / "CLAUDE.md": "@AGENTS.md\n",
    }
    if with_roadmap:
        planned[root / clean_vault / "Roadmap.md"] = render_roadmap(project_name=project_name, today=today)
    if with_open_questions:
        planned[root / clean_vault / "Open-Questions.md"] = render_open_questions()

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

    decisions_dir = root / clean_vault / "decisions"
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
        "sift": sift,
        "dry_run": dry_run,
        "created": created,
        "skipped": skipped,
        "gitignore_updated": gitignore_updated,
        "gitignore_entry": ignore_entry,
    }


def _print_init_human(report: dict[str, Any]) -> None:
    prefix = "[dry-run] " if report["dry_run"] else ""
    print(f"{prefix}Initialized coop vault in {report['repo_root']} (vault={report['vault']}, sift={report['sift']})")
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
    print(f"Vault: {report['vault']}")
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
    p_init.add_argument("--with-roadmap", action="store_true", help="Also create Roadmap.md.")
    p_init.add_argument("--with-open-questions", action="store_true", help="Also create Open-Questions.md.")
    p_init.add_argument("--dry-run", action="store_true", help="Preview files without writing.")
    p_init.add_argument("--json", action="store_true", help="Output structured JSON.")

    p_check = sub.add_parser("check", help="Validate .coop.toml, vault links, readability summaries, and hygiene.")
    p_check.add_argument("--repo", type=Path, default=Path("."), help="Target repository root (default: .).")
    p_check.add_argument("--full", action="store_true", help="Also check Home reachability, worktrees, branches, and dirty files.")
    p_check.add_argument("--json", action="store_true", help="Output structured JSON.")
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
        except (FileNotFoundError, ValueError) as exc:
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
        report = run_check(args.repo, full=bool(args.full))
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            _print_check_human(report)
        return 0 if report["status"] == "PASS" else 1

    return 2
