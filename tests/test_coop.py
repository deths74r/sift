"""Tests for the zero-dependency `coop` package (init, closed layout, strict_layout, triage, ledger, stdlib-only rule)."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from coop.checker import run_check
from coop.cli import main as coop_main
from coop.manifest import ManifestError, load_manifest
from coop.migrate import run_migrate_layout
from coop.triage import run_triage, verify_ledger

REPO_ROOT = Path(__file__).resolve().parents[1]
COOP_SRC = REPO_ROOT / "src" / "coop"


def test_coop_uses_stdlib_only_and_no_sqlite():
    allowed_top = sys.stdlib_module_names | {"coop"}
    violations: list[str] = []
    for py_file in sorted(COOP_SRC.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top not in allowed_top or top == "sqlite3":
                        violations.append(f"{py_file.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                if top not in allowed_top or top == "sqlite3":
                    violations.append(f"{py_file.name}: from {node.module} import ...")
    assert violations == [], f"Forbidden imports in src/coop: {violations}"


def test_coop_init_creates_roadmap_strict_layout_and_respects_legacy_paths(tmp_path, capsys):
    rc = coop_main(["init", "--repo", str(tmp_path), "--with-open-questions", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert "strict_layout = true" in (tmp_path / ".coop.toml").read_text(encoding="utf-8")
    assert (tmp_path / "planning" / "Roadmap.md").is_file()
    assert "**Current roadmap:** [[Roadmap]]" in (tmp_path / "planning" / "Home.md").read_text(encoding="utf-8")
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8").strip() == "@AGENTS.md"
    assert "planning/.obsidian/workspace*.json" in (tmp_path / ".gitignore").read_text(encoding="utf-8")

    # Verify fresh init passes `coop check --full` cleanly with 0 errors
    rc_chk = coop_main(["check", "--repo", str(tmp_path), "--full", "--json"])
    assert rc_chk == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "PASS", report
    assert report["error_count"] == 0

    # Legacy manifest with custom paths: `coop init` must NOT create rival default Home.md / Roadmap.md
    legacy = tmp_path / "legacy"
    (legacy / "planning" / "03-Decisions").mkdir(parents=True)
    (legacy / ".coop.toml").write_text(
        'version = 1\nvault = "planning"\nsift = true\n\n'
        "[paths]\n"
        'home = "00-Home.md"\n'
        'roadmap = "02-Roadmap/V3-Master-Roadmap.md"\n'
        'decisions = "03-Decisions"\n'
        'decisions_index = "03-Decisions/ADR-000-Index.md"\n',
        encoding="utf-8",
    )
    rc_leg = coop_main(["init", "--repo", str(legacy), "--json"])
    assert rc_leg == 0
    _ = capsys.readouterr()
    assert not (legacy / "planning" / "Home.md").exists()
    assert not (legacy / "planning" / "Roadmap.md").exists()
    assert (legacy / "planning" / "00-Home.md").is_file()
    assert (legacy / "planning" / "02-Roadmap" / "V3-Master-Roadmap.md").is_file()


def test_manifest_rejects_auto_unknown_forbidden_and_bad_strict_layout(tmp_path):
    bad_cases = [
        'version = 2\nvault = "planning"\nsift = true\n',
        'version = 1\nvault = "planning"\nsift = "auto"\n',
        'version = 1\nvault = "planning"\nsift = true\nstrict_layout = "yes"\n',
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


def test_closed_layout_debris_yaml_status_and_strict_vs_legacy(tmp_path):
    (tmp_path / ".coop.toml").write_text(
        'version = 1\nvault = "planning"\nsift = true\nstrict_layout = true\n',
        encoding="utf-8",
    )
    vault = tmp_path / "planning"
    (vault / "decisions").mkdir(parents=True)
    (vault / "specs").mkdir(parents=True)
    (vault / "handoffs").mkdir(parents=True)
    (vault / "archive").mkdir(parents=True)
    (vault / "alpha").mkdir(parents=True)
    (vault / "beta").mkdir(parents=True)

    (vault / "Home.md").write_text(
        "# Home\n\n- **Summary:** Overview.\n- **Needs from you:** Nothing.\n"
        "- **Current roadmap:** [[Old-Plan]]\n- **As of:** 2027-01-02\n\nSee [[Old-Plan]].\n",
        encoding="utf-8",
    )
    (vault / "Roadmap.md").write_text(
        "# Roadmap\n\n- **Summary:** Active.\n- **Needs from you:** Nothing.\n- **As of:** 2027-01-02\n\n"
        "### Item 1\n- **Progress:** Verified\n- **Proof:** trust me\n",
        encoding="utf-8",
    )
    (vault / "Decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (vault / "Notes.md").write_text("pasted scratch prompt\n", encoding="utf-8")
    (vault / "Stopped-Work-2026-12-30.md").write_text(
        "---\nstatus: paused\n---\n\n# Stopped\n\n- **Progress:** Built\n- **Progress:** Planned\n",
        encoding="utf-8",
    )
    (vault / "archive" / "Old-Plan.md").write_text("# Old\n", encoding="utf-8")
    (vault / "handoffs" / "feat.md").write_text(
        "# H\n\n- **Summary:** x\n- **Needs from you:** Nothing.\n- **Progress:** Built\n"
        "- **Proof:** passed locally\n- **As of:** 2027-01-02\n",
        encoding="utf-8",
    )
    (vault / "specs" / "unlinked.md").write_text("# Unlinked spec\n", encoding="utf-8")
    (vault / "specs" / "indexed-spec.md").write_text("# Indexed spec\n", encoding="utf-8")
    (vault / "specs" / "Specs.md").write_text("# Specs\n\n- [[indexed-spec]]\n", encoding="utf-8")
    (vault / "decisions" / "one.md").write_text("---\ncanonical_role: roadmap\nstatus: accepted\n---\n# D1\n", encoding="utf-8")
    (vault / "decisions" / "two.md").write_text("---\ncanonical_role: roadmap\nstatus: accepted\n---\n# D2\n", encoding="utf-8")
    (vault / "alpha" / "Foo.md").write_text("# Foo\n", encoding="utf-8")
    (vault / "beta" / "foo.md").write_text("# foo\n", encoding="utf-8")
    (tmp_path / "PLAN.md").write_text("# Stray root plan\n", encoding="utf-8")

    strict_rep = run_check(tmp_path, full=True)
    assert strict_rep["status"] == "FAIL"
    by_code: dict[str, set[str]] = {}
    for d in strict_rep["diagnostics"]:
        by_code.setdefault(d["code"], set()).add(d["severity"])

    assert "error" in by_code["unplaced_note"]
    assert "error" in by_code["handoffs_with_sift"]
    assert "error" in by_code["unlinked_spec"]
    assert "error" in by_code["canonical_conflict"]
    assert "error" in by_code["unbacked_verified"]
    assert "error" in by_code["case_colliding_stem"]
    assert "warning" in by_code["retired_outside_archive"]
    assert "warning" in by_code["dated_snapshot_in_live"]
    assert "warning" in by_code["rival_status_tracker"]
    assert "warning" in by_code["plan_outside_vault"]
    assert "warning" in by_code["archived_link_target"]
    # `indexed-spec.md` is linked from `specs/Specs.md`, so it must NOT trigger `unlinked_spec`
    unlinked_paths = [d["path"] for d in strict_rep["diagnostics"] if d["code"] == "unlinked_spec"]
    assert unlinked_paths == ["planning/specs/unlinked.md"]

    # Same repo with strict_layout = false downgrades layout checks to warnings
    (tmp_path / ".coop.toml").write_text(
        'version = 1\nvault = "planning"\nsift = true\nstrict_layout = false\n',
        encoding="utf-8",
    )
    legacy_rep = run_check(tmp_path, full=True)
    assert {d["severity"] for d in legacy_rep["diagnostics"] if d["code"] == "unplaced_note"} == {"warning"}
    assert {d["severity"] for d in legacy_rep["diagnostics"] if d["code"] == "handoffs_with_sift"} == {"warning"}
    assert {d["severity"] for d in legacy_rep["diagnostics"] if d["code"] == "unlinked_spec"} == {"warning"}


def test_triage_extracts_git_ancestry_collisions_decision_refs_traps_and_ledger(tmp_path):
    def git(*args: str) -> str:
        res = subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True)
        return res.stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@local")
    git("config", "commit.gpgsign", "false")

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "dsp.rs").write_text("pub fn f() {}\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "initial")

    # Create an unmerged branch commit (like bc95665 on fix/m7-fedora!)
    git("checkout", "-b", "fix/unmerged")
    (tmp_path / "src" / "dsp.rs").write_text("pub fn f() { /* bow */ }\n", encoding="utf-8")
    git("add", "src/dsp.rs")
    git("commit", "-m", "bow fix on branch")
    unmerged_sha = git("rev-parse", "--short=7", "HEAD")

    # Back to main: add a reverted commit and vault debris
    git("checkout", "main")
    (tmp_path / "src" / "dsp.rs").write_text("pub fn f() { /* temp */ }\n", encoding="utf-8")
    git("add", "src/dsp.rs")
    git("commit", "-m", "temp change")
    temp_sha = git("rev-parse", "HEAD")
    git("revert", "--no-edit", temp_sha)

    (tmp_path / "planning" / "02-Roadmap").mkdir(parents=True)
    (tmp_path / "planning" / "03-Decisions").mkdir(parents=True)
    (tmp_path / "planning" / "99-Archive").mkdir(parents=True)
    (tmp_path / "planning" / "00-Home.md").write_text("# Home\n", encoding="utf-8")
    rm_a = tmp_path / "planning" / "02-Roadmap" / "Stage-5-Build-Order.md"
    rm_a.write_text("---\ntype: roadmap\nstatus: active\n---\n\n# Stage 5\n\n## Scales\n- [x] E5 scales\n", encoding="utf-8")
    rm_b = tmp_path / "planning" / "02-Roadmap" / "Architecture-Plan.md"
    rm_b.write_text(
        f"---\ntype: roadmap\nstatus: planning\n---\n\n# Arch\n\n## Synthesis\n- [x] E05 waveguide at {unmerged_sha} and {temp_sha[:7]}\n",
        encoding="utf-8",
    )
    (tmp_path / "planning" / "03-Decisions" / "ADR-025-lock.md").write_text(
        "# ADR 025\n\nIncorporates Architecture-Plan §14 rows 6-95.\n", encoding="utf-8"
    )
    (tmp_path / "AGENTS.md").write_text("Always update Active-Threads.md and Stage-5-Build-Order.md.\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "seed legacy vault")

    triage = run_triage(tmp_path, compare_ref="main")
    assert triage["ok"] is True
    assert triage["commits"][unmerged_sha]["state"] == "found"
    assert triage["commits"][unmerged_sha]["is_ancestor_of_compare"] is False
    assert "fix/unmerged" in triage["commits"][unmerged_sha]["containing_branches"]
    assert triage["commits"][temp_sha[:7]]["reverted_by"]
    # Semantic leading-zero collision between E5 and E05!
    assert any(c["variants"] == ["E05", "E5"] for c in triage["code_collisions"])
    # Decision incorporation warning!
    assert any(
        r["decision_path"].endswith("ADR-025-lock.md") and r["target_path"].endswith("Architecture-Plan.md") and "§14" in r["section_refs"]
        for r in triage["decision_incorporated_refs"]
    )
    # Instruction trap detection!
    assert any("Stage-5-Build-Order.md" in tr["matched"] for tr in triage["instruction_traps"])

    # Coverage ledger verification: missing section fails, complete + matching SHA passes, tampered archive fails
    arch_file = tmp_path / "planning" / "99-Archive" / "2027-01-02-Stage-5-Build-Order.md"
    arch_bytes = rm_a.read_bytes()
    arch_file.write_bytes(arch_bytes)
    arch_sha = hashlib.sha256(arch_bytes).hexdigest()

    ledger = tmp_path / "planning" / "99-Archive" / "2027-01-02-roadmap-ledger.md"
    rows = "\n".join(f"| {s['id']} | Keep | planning/Roadmap.md | git | Edward |" for s in triage["sections"])
    ledger.write_text(
        "# Ledger\n\n| ID | Disposition | Destination | Evidence | Decided by |\n| --- | --- | --- | --- | --- |\n"
        f"{rows}\n\n## Archived Sources\n\n| Archive Path | Original Path | SHA-256 |\n| --- | --- | --- |\n"
        f"| planning/99-Archive/2027-01-02-Stage-5-Build-Order.md | planning/02-Roadmap/Stage-5-Build-Order.md | {arch_sha} |\n",
        encoding="utf-8",
    )
    ok_res = verify_ledger(tmp_path, ledger, triage_report=triage)
    assert ok_res["status"] == "PASS", ok_res

    # Missing one section -> FAIL
    incomplete_ledger = tmp_path / "planning" / "99-Archive" / "bad-ledger.md"
    incomplete_ledger.write_text(
        "# Ledger\n\n| ID | Disposition | Destination | Evidence | Decided by |\n| --- | --- | --- | --- | --- |\n"
        f"| {triage['sections'][0]['id']} | Keep | planning/Roadmap.md | git | Edward |\n",
        encoding="utf-8",
    )
    bad_res = verify_ledger(tmp_path, incomplete_ledger, triage_report=triage)
    assert bad_res["status"] == "FAIL"
    assert len(bad_res["missing_section_ids"]) == len(triage["sections"]) - 1

    # Tampered archived file bytes -> FAIL
    arch_file.write_text("tampered\n", encoding="utf-8")
    tamper_res = verify_ledger(tmp_path, ledger, triage_report=triage)
    assert tamper_res["status"] == "FAIL"
    assert tamper_res["archive_mismatches"][0]["reason"] == "sha256_mismatch"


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
    for skill in ("coop-decide", "coop-handoff", "coop-align"):
        path = REPO_ROOT / "templates" / "coop" / "skills" / skill / "SKILL.md"
        assert path.is_file(), f"Missing {path}"
        text = path.read_text(encoding="utf-8")
        assert f"name: {skill}" in text


def test_migrate_layout_renames_strips_adr_preserves_archive_and_blocks_dirty_or_collisions(tmp_path):
    def git(*args: str) -> str:
        res = subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True)
        return res.stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@local")
    git("config", "commit.gpgsign", "false")

    (tmp_path / ".coop.toml").write_text(
        'version = 1\nvault = "planning"\nsift = true\n\n'
        "[paths]\n"
        'home = "00-Home.md"\n'
        'decisions = "03-Decisions"\n'
        'decisions_index = "03-Decisions/ADR-000-Index.md"\n'
        'archive = "99-Archive"\n',
        encoding="utf-8",
    )
    (tmp_path / "planning" / "03-Decisions").mkdir(parents=True)
    (tmp_path / "planning" / "04-Research").mkdir(parents=True)
    (tmp_path / "planning" / "99-Archive").mkdir(parents=True)

    (tmp_path / "planning" / "00-Home.md").write_text(
        "# Home\n\nSee [[ADR-000-Index]], [[ADR-014-keep-pure]], and [Research](04-Research/dsp-study.md#top).\n"
        "Per ADR-014, keep core pure.\n",
        encoding="utf-8",
    )
    (tmp_path / "planning" / "03-Decisions" / "ADR-000-Index.md").write_text(
        "# Decisions\n\n- [[ADR-014-keep-pure]]\n", encoding="utf-8"
    )
    (tmp_path / "planning" / "03-Decisions" / "ADR-014-keep-pure.md").write_text(
        "---\nstatus: accepted\n---\n\n# Keep Core Pure\n", encoding="utf-8"
    )
    (tmp_path / "planning" / "04-Research" / "dsp-study.md").write_text(
        "# DSP Study\n\nBack to [[00-Home]].\n", encoding="utf-8"
    )
    arch_orig_text = "# Old Archived\n\nDo not rewrite [[ADR-014-keep-pure]] here!\n"
    (tmp_path / "planning" / "99-Archive" / "old-plan.md").write_text(arch_orig_text, encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("Start at planning/00-Home.md and planning/03-Decisions/ADR-000-Index.md.\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "legacy layout")

    # Dirty tree must be refused on --apply
    (tmp_path / "AGENTS.md").write_text("dirty\n", encoding="utf-8")
    refused = run_migrate_layout(tmp_path, apply=True)
    assert refused["status"] == "FAIL"
    assert "dirty" in refused["error"].lower()
    git("checkout", "--", "AGENTS.md")

    # Dry-run succeeds and flags bare prose mention
    dry = run_migrate_layout(tmp_path, apply=False)
    assert dry["status"] == "PASS", dry
    assert dry["dry_run"] is True
    assert any("bare mention 'ADR-014'" in f for f in dry["bare_prose_flags"])

    # Apply performs git mv, rewrites links to [[slug|ADR-NNN]], injects YAML alias, preserves archive verbatim!
    applied = run_migrate_layout(tmp_path, apply=True)
    assert applied["status"] == "PASS", applied
    assert (tmp_path / "planning" / "Home.md").is_file()
    assert (tmp_path / "planning" / "Decisions.md").is_file()
    assert (tmp_path / "planning" / "decisions" / "keep-pure.md").is_file()
    assert (tmp_path / "planning" / "research" / "dsp-study.md").is_file()
    assert (tmp_path / "planning" / "archive" / "old-plan.md").is_file()

    home_txt = (tmp_path / "planning" / "Home.md").read_text(encoding="utf-8")
    assert "[[Decisions]]" in home_txt
    assert "[[keep-pure|ADR-014]]" in home_txt
    assert "(research/dsp-study.md#top)" in home_txt
    assert "aliases:" in (tmp_path / "planning" / "decisions" / "keep-pure.md").read_text(encoding="utf-8")
    assert "ADR-014" in (tmp_path / "planning" / "decisions" / "keep-pure.md").read_text(encoding="utf-8")
    assert "planning/Home.md" in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "planning/Decisions.md" in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    # Archived file bytes MUST remain strictly untouched!
    assert (tmp_path / "planning" / "archive" / "old-plan.md").read_text(encoding="utf-8") == arch_orig_text
    # Obsolete [paths] section dropped from .coop.toml
    assert "[paths]" not in (tmp_path / ".coop.toml").read_text(encoding="utf-8")

    # Collision check: two ADRs stripping to the same slug must fail cleanly without moving anything
    coll = tmp_path / "coll"
    coll.mkdir()
    def git_c(*args: str) -> None:
        subprocess.run(["git", *args], cwd=coll, capture_output=True, text=True, check=True)
    git_c("init", "-b", "main")
    git_c("config", "user.name", "Test")
    git_c("config", "user.email", "test@local")
    git_c("config", "commit.gpgsign", "false")
    (coll / "planning" / "03-Decisions").mkdir(parents=True)
    (coll / "planning" / "03-Decisions" / "ADR-001-same.md").write_text("# 1\n", encoding="utf-8")
    (coll / "planning" / "03-Decisions" / "ADR-002-same.md").write_text("# 2\n", encoding="utf-8")
    git_c("add", ".")
    git_c("commit", "-m", "collision")
    coll_res = run_migrate_layout(coll, apply=True)
    assert coll_res["status"] == "FAIL"
    assert coll_res["collisions"]

