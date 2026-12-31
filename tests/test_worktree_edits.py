"""Full isolated Git-worktree edit lifecycle tests."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from sift.config import save_config
from sift.errors import ErrorCode, SiftError
from sift.providers import CodexAdapter
from sift.worker import DispatchWorker
from sift.workspace import ResolvedWorkspace, compute_workspace_id
from tests.conftest import init_git_repo


def _make_edit_mock_codex(tmp_path: Path, name: str, new_value: str | None) -> str:
    body = f"""
import sys
from pathlib import Path

argv = sys.argv[1:]
out_path = Path(argv[argv.index("-o") + 1])
if {new_value!r} is not None:
    Path("app.py").write_text({new_value!r}, encoding="utf-8")
out_path.write_text("Applied worktree edit and verified tests.", encoding="utf-8")
"""
    py = tmp_path / f"{name}.py"
    py.write_text(body, encoding="utf-8")
    if os.name == "nt":
        cmd = tmp_path / f"{name}.cmd"
        cmd.write_text(f'@echo off\r\n"{sys.executable}" "{py}" %*\r\n', encoding="utf-8")
        return str(cmd)
    sh = tmp_path / f"{name}.sh"
    sh.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py}" "$@"\n', encoding="utf-8")
    os.chmod(sh, stat.S_IRWXU)
    return str(sh)


def test_worktree_edit_lifecycle_merge_conflict_and_discard(sift_env):
    svc = sift_env["service"]
    tmp_path: Path = sift_env["tmp_path"]

    # 1. Non-git directory is rejected
    non_git = tmp_path / "not_a_repo"
    non_git.mkdir()
    non_git_ws = ResolvedWorkspace(compute_workspace_id(non_git), non_git, non_git.name)

    cfg = svc.reload_config()
    cfg.worker.enabled = True
    cfg.worker.allowed_agents = ["codex"]
    cfg.worker.allowed_workspace_bases = [str(tmp_path)]
    # Notice: workspace_edit NOT enabled yet!
    save_config(cfg, svc.paths.config_path)

    repo_dir = tmp_path / "git_repo"
    init_git_repo(repo_dir)
    repo_ws = ResolvedWorkspace(compute_workspace_id(repo_dir), repo_dir, repo_dir.name)

    # Rejected before --allow-edits
    with pytest.raises(SiftError) as disabled_exc:
        svc.request_edit(
            ws=repo_ws,
            actor="antigravity",
            target_agent="codex",
            title="Update value",
            instructions="Set VALUE = 2",
        )
    assert disabled_exc.value.code == ErrorCode.DISPATCH_POLICY_ERROR

    # Enable workspace_edit
    cfg.worker.allowed_job_types = ["read_only_review", "independent_review", "workspace_edit"]
    save_config(cfg, svc.paths.config_path)

    # Non-git directory rejected
    with pytest.raises(SiftError) as nongit_exc:
        svc.request_edit(
            ws=non_git_ws,
            actor="antigravity",
            target_agent="codex",
            title="Fail on non-git",
            instructions="Should fail",
        )
    assert nongit_exc.value.code == ErrorCode.WORKTREE_ERROR

    # 2. Isolated edit leaves main checkout untouched, produces branch + commit + diff
    svc.provider_registry["codex"] = CodexAdapter(
        executable_override=_make_edit_mock_codex(tmp_path, "edit_v2", "VALUE = 2\n")
    )
    req1 = svc.request_edit(
        ws=repo_ws,
        actor="antigravity",
        target_agent="codex",
        title="Bump VALUE to 2",
        instructions="Change VALUE to 2 in app.py",
        target_files=["app.py"],
        acceptance_criteria=["VALUE == 2"],
    )
    job1_id = req1["job"].id
    task1_id = req1["task"].id

    worker = DispatchWorker(svc)
    done = worker.run_once()
    assert len(done) == 1
    assert done[0].status == "completed"
    assert done[0].worktree_status == "ready_for_review"

    # Active main checkout MUST remain untouched!
    assert (repo_dir / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    diff = svc.get_edit_diff(repo_ws, job1_id)
    assert diff["worktree_branch"] == f"sift/{job1_id}"
    assert diff["worktree_commit_sha"] is not None
    assert "app.py" in diff["changed_files"]
    assert "+VALUE = 2" in (diff["diff_patch"] or "")

    # Task history records the worktree edit completion
    hist = svc.get_task_history(repo_ws, task1_id)
    assert any(e.event_type == "worktree_edit_completed" for e in hist["events"])

    # 3. Merge refuses dirty working tree
    (repo_dir / "untracked.tmp").write_text("dirty", encoding="utf-8")
    with pytest.raises(SiftError) as dirty_exc:
        svc.merge_edit_job(job1_id)
    assert dirty_exc.value.code == ErrorCode.WORKTREE_ERROR
    (repo_dir / "untracked.tmp").unlink()

    # 4. Clean merge updates main and cleans up worktree & branch
    merge_res = svc.merge_edit_job(job1_id)
    assert merge_res["merged"] is True
    assert merge_res["worktree_cleaned"] is True
    assert (repo_dir / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert not Path(diff["worktree_path"]).exists()

    # 5. Merge conflict cleanly aborts leaving zero conflict markers behind
    svc.provider_registry["codex"] = CodexAdapter(
        executable_override=_make_edit_mock_codex(tmp_path, "edit_conflict", "VALUE = 999\n")
    )
    job2_id = svc.request_edit(
        ws=repo_ws,
        actor="antigravity",
        target_agent="codex",
        title="Conflicting edit",
        instructions="Set VALUE = 999",
    )["job"].id
    worker.run_once()

    # Advance main with a conflicting change on the same line
    (repo_dir / "app.py").write_text("VALUE = 500\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-m", "main change"], cwd=str(repo_dir), check=True, capture_output=True)

    with pytest.raises(SiftError) as conflict_exc:
        svc.merge_edit_job(job2_id)
    assert conflict_exc.value.code == ErrorCode.WORKTREE_ERROR
    assert conflict_exc.value.details.get("aborted") is True
    # Zero conflict markers left behind
    content_after_abort = (repo_dir / "app.py").read_text(encoding="utf-8")
    assert "<<<<<<<" not in content_after_abort
    assert content_after_abort == "VALUE = 500\n"

    # 6. Discard cleans up worktree and deletes branch idempotently
    disc = svc.discard_edit_job(job2_id)
    assert disc["discarded"] is True
    branch_check = subprocess.run(
        ["git", "rev-parse", "--verify", f"sift/{job2_id}"],
        cwd=str(repo_dir),
        capture_output=True,
    )
    assert branch_check.returncode != 0

    # 7. Empty no-op edit automatically cleans up worktree -> worktree_status == 'cleaned'
    svc.provider_registry["codex"] = CodexAdapter(
        executable_override=_make_edit_mock_codex(tmp_path, "edit_noop", None)
    )
    job3_id = svc.request_edit(
        ws=repo_ws,
        actor="antigravity",
        target_agent="codex",
        title="No-op edit",
        instructions="Do nothing",
    )["job"].id
    done3 = worker.run_once()
    assert done3[0].status == "completed"
    assert done3[0].worktree_status == "cleaned"
    assert not Path(done3[0].worktree_path).exists()
