"""Tests for the zero-dependency `coop` package (`init`, `check`, manifest validation, stdlib-only rule)."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

from coop.checker import run_check
from coop.cli import main as coop_main
from coop.manifest import ManifestError, load_manifest

REPO_ROOT = Path(__file__).resolve().parents[1]
COOP_SRC = REPO_ROOT / "src" / "coop"


def test_coop_uses_stdlib_only_imports():
    allowed_top = sys.stdlib_module_names | {"coop"}
    violations: list[str] = []
    for py_file in sorted(COOP_SRC.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top not in allowed_top:
                        violations.append(f"{py_file.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                if top not in allowed_top:
                    violations.append(f"{py_file.name}: from {node.module} import ...")
    assert violations == [], f"Non-stdlib imports in src/coop: {violations}"


def test_coop_init_and_check_clean_repo(tmp_path, capsys):
    rc = coop_main(["init", "--repo", str(tmp_path), "--with-roadmap", "--with-open-questions", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert (tmp_path / ".coop.toml").is_file()
    assert (tmp_path / "planning" / "Home.md").is_file()
    assert (tmp_path / "planning" / "Decisions.md").is_file()
    assert (tmp_path / "planning" / "Roadmap.md").is_file()
    assert (tmp_path / "planning" / "Open-Questions.md").is_file()
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8").strip() == "@AGENTS.md"
    assert "planning/.obsidian/workspace*.json" in (tmp_path / ".gitignore").read_text(encoding="utf-8")

    # Re-running init never overwrites existing files
    (tmp_path / "planning" / "Home.md").write_text("# Custom\n", encoding="utf-8")
    rc2 = coop_main(["init", "--repo", str(tmp_path), "--json"])
    assert rc2 == 0
    p2 = json.loads(capsys.readouterr().out)
    assert "planning/Home.md" in p2["data"]["skipped"]
    assert (tmp_path / "planning" / "Home.md").read_text(encoding="utf-8") == "# Custom\n"

    # Restore valid Home.md and verify `coop check --full` passes with zero errors
    (tmp_path / "planning" / "Home.md").write_text(
        "# Demo\n\n- **Summary:** Short overview.\n- **Needs from you:** Nothing.\n- **As of:** 2027-01-02\n\n"
        "See [[Decisions]], [[Roadmap]], [[Open-Questions]].\n",
        encoding="utf-8",
    )
    rc_chk = coop_main(["check", "--repo", str(tmp_path), "--full", "--json"])
    assert rc_chk == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "PASS", report
    assert report["error_count"] == 0


def test_manifest_rejects_auto_unknown_forbidden_and_traversal(tmp_path):
    bad_cases = [
        'version = 2\nvault = "planning"\nsift = true\n',
        'version = 1\nvault = "planning"\nsift = "auto"\n',
        'version = 1\nvault = "planning"\nsift = true\nverify_command = "pytest"\n',
        'version = 1\nvault = "../escape"\nsift = false\n',
        'version = 1\nvault = "planning"\nsift = false\nunknown_key = 1\n',
    ]
    for raw in bad_cases:
        (tmp_path / ".coop.toml").write_text(raw, encoding="utf-8")
        try:
            load_manifest(tmp_path)
            raise AssertionError(f"Expected ManifestError for: {raw!r}")
        except ManifestError:
            pass


def test_check_catches_links_case_duplicates_decisions_readability_and_budgets(tmp_path):
    (tmp_path / ".coop.toml").write_text('version = 1\nvault = "planning"\nsift = false\n', encoding="utf-8")
    dec_dir = tmp_path / "planning" / "decisions"
    dec_dir.mkdir(parents=True)
    ho_dir = tmp_path / "planning" / "handoffs"
    ho_dir.mkdir(parents=True)
    (tmp_path / "planning" / "Home.md").write_text(
        "# Home\n\nSummary without bullet format\n---\n\nSee [[Missing]] and [[decisions-note]] and [Broken](nope.md).\n",
        encoding="utf-8",
    )
    (tmp_path / "planning" / "Decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (dec_dir / "unlisted-choice.md").write_text("# Choice\n\n- **Status:** Maybe\n", encoding="utf-8")
    (dec_dir / "Decisions-Note.md").write_text("# Dec\n\n- **Status:** Accepted\n", encoding="utf-8")
    (ho_dir / "feat.md").write_text(
        "# Handoff\n\n- **Summary:** Built feature.\n- **Needs from you:** Nothing.\n- **Progress:** Verified\n"
        "- **Proof:** Not verified\n- **As of:** 2027-01-02\n",
        encoding="utf-8",
    )
    (tmp_path / "AGENTS.md").write_text("x" * 25_000, encoding="utf-8")

    report = run_check(tmp_path, full=True)
    assert report["status"] == "FAIL"
    codes = {d["code"] for d in report["diagnostics"]}
    assert "missing_summary_field" in codes
    assert "setext_hr_trap" in codes
    assert "broken_wikilink" in codes
    assert "broken_rel_link" in codes
    assert "case_mismatch_link" in codes
    assert "unindexed_decision" in codes
    assert "invalid_decision_status" in codes
    assert "unbacked_verified" in codes
    assert "agents_over_hard_cap" in codes


def test_check_passes_on_sift_repo_and_legacy_override_layout(tmp_path):
    sift_report = run_check(REPO_ROOT, full=True)
    assert sift_report["status"] == "PASS", sift_report
    assert sift_report["error_count"] == 0
    assert sift_report["warning_count"] == 0, sift_report

    # Simulate TECTON-07-style legacy numbered layout mapped via [paths]
    (tmp_path / ".coop.toml").write_text(
        'version = 1\nvault = "planning"\nsift = true\n\n'
        "[paths]\n"
        'home = "00-Home.md"\n'
        'decisions = "03-Decisions"\n'
        'decisions_index = "03-Decisions/ADR-000-Index.md"\n'
        'archive = "99-Archive"\n',
        encoding="utf-8",
    )
    dec_dir = tmp_path / "planning" / "03-Decisions"
    dec_dir.mkdir(parents=True)
    arch_dir = tmp_path / "planning" / "99-Archive"
    arch_dir.mkdir(parents=True)
    (tmp_path / "planning" / "00-Home.md").write_text(
        "# Legacy Home\n\n- **Summary:** Legacy repo mapped cleanly.\n- **Needs from you:** Nothing.\n"
        "- **As of:** 2027-01-02\n\nSee [[ADR-000-Index]].\n",
        encoding="utf-8",
    )
    (dec_dir / "ADR-000-Index.md").write_text("# Index\n\n- [[ADR-001-sample]]\n", encoding="utf-8")
    (dec_dir / "ADR-001-sample.md").write_text("# ADR 1\n\n- **Status:** Accepted\n", encoding="utf-8")
    (arch_dir / "old-note.md").write_text("# Archived\n", encoding="utf-8")

    legacy_report = run_check(tmp_path, full=True)
    assert legacy_report["status"] == "PASS", legacy_report
    assert legacy_report["error_count"] == 0
    assert legacy_report["full"]["unreachable_from_home"] == []


def test_universal_coop_skill_templates_exist():
    for skill in ("coop-decide", "coop-handoff"):
        path = REPO_ROOT / "templates" / "coop" / "skills" / skill / "SKILL.md"
        assert path.is_file(), f"Missing {path}"
        text = path.read_text(encoding="utf-8")
        assert f"name: {skill}" in text
