"""Tests for truthful completion gates, worker verification, shared temporal SQL views, and sync reconciliation."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from sift.cli import app
from sift.config import save_config
from sift.errors import ErrorCode, SiftError
from sift.sync import GitSyncService
from sift.worker import DispatchWorker
from sift.workspace import ResolvedWorkspace, compute_workspace_id
from tests.conftest import init_git_repo

runner = CliRunner()


def test_update_task_bypass_blocked_and_audit_changes_recorded(sift_env):
    svc = sift_env["service"]
    ws_dir = sift_env["ws_dir"]
    init_git_repo(ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    t = svc.create_task(ws, actor="codex", title="Fix DSP clamp", description="Clamp feedback")

    # Cannot bypass complete_task, block_task, or reopen_task via update_task
    for forbidden in ("completed", "blocked", "reopened", "bogus_status"):
        with pytest.raises(SiftError) as exc:
            svc.update_task(ws, actor="codex", task_id=t.id, status=forbidden)
        assert exc.value.code == ErrorCode.VALIDATION_ERROR

    # Valid update records exact old -> new values in task_events
    updated = svc.update_task(ws, actor="codex", task_id=t.id, status="in_progress", priority="high", note="Started")
    assert updated.status == "in_progress"
    assert updated.priority == "high"
    hist = svc.get_task_history(ws, t.id)["events"]
    upd_ev = [e for e in hist if e.event_type == "updated"][-1]
    assert upd_ev.details["changes"]["status"] == {"old": "open", "new": "in_progress"}
    assert upd_ev.details["changes"]["priority"] == {"old": "normal", "new": "high"}


def test_objection_cannot_be_self_resolved_and_blocks_task_completion(sift_env):
    svc = sift_env["service"]
    ws_dir = sift_env["ws_dir"]
    init_git_repo(ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    t = svc.create_task(ws, actor="codex", title="Refactor mixer", owner="codex")
    obj = svc.raise_objection(
        ws,
        actor="claude",
        target_type="task",
        target_id=t.id,
        severity="major",
        summary="Heap alloc on RT callback",
        rationale="Vec::push inside process()",
    )

    # Task owner cannot dismiss someone else's objection
    with pytest.raises(SiftError) as auth_exc:
        svc.resolve_objection(ws, actor="codex", objection_id=obj.id, resolution="Fixed trust me")
    assert auth_exc.value.code == ErrorCode.AUTHORIZATION_ERROR

    # Third-party agent also cannot resolve someone else's objection
    with pytest.raises(SiftError) as auth_exc2:
        svc.resolve_objection(ws, actor="antigravity", objection_id=obj.id, resolution="Looks ok")
    assert auth_exc2.value.code == ErrorCode.AUTHORIZATION_ERROR

    # Open major objection hard-blocks complete_task
    with pytest.raises(SiftError) as blk_exc:
        svc.complete_task(ws, actor="codex", task_id=t.id, resolution_summary="Done")
    assert blk_exc.value.code == ErrorCode.CONFLICT
    assert any(c["kind"] == "open_objection" for c in blk_exc.value.details["contradictions"])

    # Agent cannot use force=True
    with pytest.raises(SiftError) as force_exc:
        svc.complete_task(ws, actor="codex", task_id=t.id, resolution_summary="Done", force=True)
    assert force_exc.value.code == ErrorCode.AUTHORIZATION_ERROR

    # Objector CAN resolve their own objection, unblocking completion (as 'claimed' since no worker check)
    resolved = svc.resolve_objection(ws, actor="claude", objection_id=obj.id, resolution="Verified ringbuffer fix")
    assert resolved.status == "resolved"
    done = svc.complete_task(ws, actor="codex", task_id=t.id, resolution_summary="Switched to ringbuffer")
    assert done.status == "completed"
    assert done.assurance_level == "claimed"
    assert done.completed_by == "codex"
    assert done.completed_at is not None

    # Reopening clears assurance_level & completed_at
    reopened = svc.reopen_task(ws, actor="claude", task_id=t.id, reason="Edge case found", clear_owner=True)
    assert reopened.status == "reopened"
    assert reopened.assurance_level == "none"
    assert reopened.completed_at is None
    assert reopened.owner is None

    # Even human_admin completing without worker verification produces 'claimed' (prevents CLI spoofing)
    human_done = svc.complete_task(ws, actor=svc.config.human_admin_id, task_id=t.id, resolution_summary="Admin close")
    assert human_done.assurance_level == "claimed"


def test_complete_task_verify_true_worker_proof_and_tests_touched(sift_env):
    svc = sift_env["service"]
    ws_dir = sift_env["ws_dir"]
    paths = sift_env["paths"]
    init_git_repo(ws_dir)
    (ws_dir / "math_mod.py").write_text("def double(x):\n    return x * 2\n", encoding="utf-8")
    (ws_dir / "test_math_mod.py").write_text(
        "import math_mod\nassert math_mod.double(4) == 8\nprint('ALL_PASS')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "math_mod.py", "test_math_mod.py"], cwd=str(ws_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add math_mod and test"], cwd=str(ws_dir), check=True, capture_output=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(ws_dir), check=True, capture_output=True, text=True
    ).stdout.strip()
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    # Agents cannot configure the trusted workspace verify command
    with pytest.raises(SiftError) as auth_err:
        svc.set_workspace_settings(ws, actor="codex", verify_command="echo ok")
    assert auth_err.value.code == ErrorCode.AUTHORIZATION_ERROR

    # Human configures trusted verify command via CLI
    base = ["--db", str(paths.db_path), "--config", str(paths.config_path), "--workspace", str(ws_dir)]
    verify_cmd = f'"{sys.executable}" test_math_mod.py'
    r_set = runner.invoke(app, [*base, "--json", "workspace", "set-verify-command", verify_cmd])
    assert r_set.exit_code == 0, r_set.output
    assert json.loads(r_set.output)["data"]["effective_verify_command"] == verify_cmd

    # Enable worker for workspace
    cfg = svc.reload_config()
    cfg.worker.enabled = True
    cfg.worker.allowed_agents = ["antigravity", "claude", "codex"]
    cfg.worker.allowed_workspaces = [str(ws_dir)]
    cfg.worker.desktop_notifications = False
    save_config(cfg, paths.config_path)

    t = svc.create_task(ws, actor="codex", title="Verify math_mod", owner="codex")

    # Dirty checkout is rejected by complete_task(verify=True)
    (ws_dir / "math_mod.py").write_text("def double(x):\n    return x * 3\n", encoding="utf-8")
    with pytest.raises(SiftError) as dirty_err:
        svc.complete_task(ws, actor="codex", task_id=t.id, verify=True, wait_seconds=0.0)
    assert dirty_err.value.code == ErrorCode.WORKTREE_ERROR
    subprocess.run(["git", "checkout", "--", "math_mod.py"], cwd=str(ws_dir), check=True, capture_output=True)

    # Clean checkout queues workspace_verify; worker runs it and completes task as verified@head_sha
    pending = svc.complete_task(ws, actor="codex", task_id=t.id, resolution_summary="Verified fix", verify=True, wait_seconds=0.0)
    assert pending.status != "completed"
    assert pending.check_status == "pending"

    worker = DispatchWorker(svc)
    done_jobs = worker.run_once()
    assert len(done_jobs) == 1
    assert done_jobs[0].job_type == "workspace_verify"
    assert done_jobs[0].verify_status == "passed"
    assert done_jobs[0].tests_touched is True

    final_task = svc.get_task_history(ws, t.id)["task"]
    assert final_task.status == "completed"
    assert final_task.assurance_level == "verified"
    assert final_task.verified_sha == head_sha
    assert final_task.check_status == "passed"
    assert final_task.check_exit_code == 0
    assert final_task.check_tests_touched is True
    assert final_task.check_evidence_id is not None

    # Attached worker evidence snippet is marked verified_by_worker=True
    ev = svc.get_evidence(ws, final_task.check_evidence_id)["evidence"]
    assert ev.verified_by_worker is True
    assert ev.author == "worker"

    # Now commit a failing test and verify complete_task(verify=True) refuses to close the task
    (ws_dir / "test_math_mod.py").write_text("assert False, 'boom'\n", encoding="utf-8")
    subprocess.run(["git", "add", "test_math_mod.py"], cwd=str(ws_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "break test"], cwd=str(ws_dir), check=True, capture_output=True)

    t2 = svc.create_task(ws, actor="codex", title="Broken change", owner="codex")
    svc.complete_task(ws, actor="codex", task_id=t2.id, verify=True, wait_seconds=0.0)
    worker.run_once()

    t2_after = svc.get_task_history(ws, t2.id)["task"]
    assert t2_after.status != "completed"
    assert t2_after.check_status == "failed"
    assert t2_after.check_exit_code != 0

    # And now even complete_task(verify=False) is hard-blocked by the failed check contradiction!
    with pytest.raises(SiftError) as fail_blk:
        svc.complete_task(ws, actor="codex", task_id=t2.id, resolution_summary="Ignoring red test")
    assert fail_blk.value.code == ErrorCode.CONFLICT


def test_evidence_dedupe_is_scoped_by_task_and_thread(sift_env):
    svc = sift_env["service"]
    ws_dir = sift_env["ws_dir"]
    init_git_repo(ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    t1 = svc.create_task(ws, actor="claude", title="Task 1")
    t2 = svc.create_task(ws, actor="claude", title="Task 2")

    a1 = svc.attach_evidence(ws, actor="claude", kind="test_output", title="Run 1", content="42 passed\n", task_id=t1.id)
    a2 = svc.attach_evidence(ws, actor="claude", kind="test_output", title="Run 1 dup", content="42 passed\n", task_id=t1.id)
    a3 = svc.attach_evidence(ws, actor="claude", kind="test_output", title="Run 2", content="42 passed\n", task_id=t2.id)

    assert a1["deduplicated"] is False
    assert a2["deduplicated"] is True
    assert a2["evidence"].id == a1["evidence"].id
    # Different task_id MUST NOT alias to task 1's old row!
    assert a3["deduplicated"] is False
    assert a3["evidence"].id != a1["evidence"].id
    assert a3["evidence"].task_id == t2.id


def test_temporal_views_conclusion_staleness_briefing_and_off_head(sift_env):
    svc = sift_env["service"]
    ws_dir = sift_env["ws_dir"]
    init_git_repo(ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(ws_dir), check=True, capture_output=True, text=True
    ).stdout.strip()

    # Create tasks across roles & states
    t_mine = svc.create_task(ws, actor="claude", title="My active task", owner="claude")
    t_other = svc.create_task(ws, actor="codex", title="Codex active task", owner="codex")
    t_reopen = svc.create_task(ws, actor="antigravity", title="Unowned reopened task")
    svc.complete_task(ws, actor="antigravity", task_id=t_reopen.id, resolution_summary="First pass")
    svc.reopen_task(ws, actor="antigravity", task_id=t_reopen.id, reason="Needs retry", clear_owner=True)

    # Create a completed task verified on an off-HEAD SHA (simulating commit made on other OS not yet pulled)
    t_offhead = svc.create_task(ws, actor="codex", title="Other OS verified task", owner="codex")
    svc.complete_task(ws, actor="codex", task_id=t_offhead.id, resolution_summary="Verified on Linux")
    svc.db.run_write(
        lambda conn: conn.execute(
            "UPDATE tasks SET assurance_level = 'verified', verified_sha = 'deadbeefcafebabe1234567890abcdef12345678', check_status = 'passed' WHERE id = ?",
            (t_offhead.id,),
        )
    )

    # Create a stale task by backdating its updated_at > 72h behind workspace substantive activity
    t_stale = svc.create_task(ws, actor="claude", title="Forgotten old task")
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=100)).isoformat().replace("+00:00", "Z")
    svc.db.run_write(lambda conn: conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (old_ts, t_stale.id)))

    # Thread settled cleanly via kind='conclusion'
    m1 = svc.send_message(ws, sender="codex", recipients=["claude"], subject="Filter policy", body="2x or 4x?")["message"]
    svc.reply_to_message(ws, sender="claude", message_id=m1.id, body="Locked at 2x oversampling.", kind="conclusion")

    with svc.db.read_connection() as conn:
        th_row = conn.execute("SELECT * FROM v_thread_temporal WHERE id = ?", (m1.thread_id,)).fetchone()
        assert th_row["has_conclusion"] == 1
        assert th_row["temporal_bucket"] == "done"

        stale_row = conn.execute("SELECT * FROM v_task_temporal WHERE id = ?", (t_stale.id,)).fetchone()
        assert stale_row["temporal_bucket"] == "stale"
        assert stale_row["hours_behind_workspace"] >= 72.0

    # Follow-up reply re-activates the concluded thread back to 'live'
    svc.reply_to_message(ws, sender="codex", message_id=m1.id, body="Wait, what about 96kHz?")
    with svc.db.read_connection() as conn:
        th_row2 = conn.execute("SELECT * FROM v_thread_temporal WHERE id = ?", (m1.thread_id,)).fetchone()
        assert th_row2["has_conclusion"] == 0
        assert th_row2["temporal_bucket"] == "live"

    # Briefing surfaces other_agents_tasks, unowned reopened tasks, recently_completed_tasks + in_current_head, stale_tasks, workspace_pulse, and exact counts!
    brief = svc.get_briefing(ws, agent_id="claude", max_tasks=1)
    assert [t["id"] for t in brief["my_tasks"]] == [t_mine.id]
    assert [t["id"] for t in brief["other_agents_tasks"]] == [t_other.id]
    assert brief["counts"]["open_unclaimed_tasks"] == 2  # t_reopen + t_stale (true SQL count, not truncated len=1!)
    assert [t["id"] for t in brief["open_unclaimed_tasks"]] == [t_reopen.id]  # reopened prioritized first
    assert len(brief["stale_tasks"]) == 1 and brief["stale_tasks"][0]["id"] == t_stale.id
    assert len(brief["recently_completed_tasks"]) == 1
    assert brief["recently_completed_tasks"][0]["id"] == t_offhead.id
    assert brief["recently_completed_tasks"][0]["in_current_head"] is False
    assert brief["workspace_pulse"]["current_head_sha"] == head_sha
    assert brief["workspace_pulse"]["stale_after_hours"] == 72


def test_sync_pull_reconciles_cross_os_running_jobs(tmp_path):
    """Pulling a snapshot from another OS marks stale 'running' jobs as CROSS_OS_INTERRUPTED."""
    from sift.config import SiftConfig
    from sift.paths import SiftPaths
    from sift.service import SiftService

    remote_bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)

    # Machine A (Windows) creates a running job and pushes snapshot
    ws_dir = tmp_path / "proj"
    init_git_repo(ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    data_a = tmp_path / "data_a"
    paths_a = SiftPaths(
        data_dir=data_a,
        config_dir=data_a / "cfg",
        state_dir=data_a / "state",
        db_path=data_a / "sift.db",
    )
    cfg_a = SiftConfig()
    cfg_a.sync.enabled = True
    cfg_a.sync.remote_url = str(remote_bare)
    cfg_a.sync.machine_label = "windows-box"
    save_config(cfg_a, paths_a.config_path)
    svc_a = SiftService(paths=paths_a)
    svc_a.create_task(ws, actor="codex", title="Init")
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    svc_a.db.run_write(
        lambda conn: conn.execute(
            """
            INSERT INTO dispatch_jobs (
                id, workspace_id, workspace_path, requested_by, target_agent,
                job_type, status, root_request_id, prompt, created_at, started_at, updated_at
            ) VALUES (
                'job_stale_os', ?, ?, 'codex', 'claude',
                'read_only_review', 'running', 'root_1', 'Review math', ?, ?, ?
            )
            """,
            (ws.workspace_id, str(ws.workspace_path), now, now, now),
        )
    )
    sm_a = GitSyncService(paths=paths_a, db=svc_a.db, config=cfg_a)
    sm_a.init(remote_url=str(remote_bare), branch="main")
    sm_a.push()

    # Machine B (Linux) pulls snapshot
    data_b = tmp_path / "data_b"
    paths_b = SiftPaths(
        data_dir=data_b,
        config_dir=data_b / "cfg",
        state_dir=data_b / "state",
        db_path=data_b / "sift.db",
    )
    cfg_b = SiftConfig()
    cfg_b.sync.enabled = True
    cfg_b.sync.remote_url = str(remote_bare)
    cfg_b.sync.machine_label = "fedora-box"
    save_config(cfg_b, paths_b.config_path)
    svc_b = SiftService(paths=paths_b)
    sm_b = GitSyncService(paths=paths_b, db=svc_b.db, config=cfg_b)
    sm_b.init(remote_url=str(remote_bare), branch="main")
    sm_b.pull(force=True)

    job_b = svc_b.get_dispatch_job(None, "job_stale_os")
    assert job_b.status == "failed"
    assert job_b.error_code == "CROSS_OS_INTERRUPTED"
    # Sync status MUST read 'in_sync' after local post-pull reconciliation (not false 'remote_ahead')
    assert sm_b.status(offline=True)["state"] == "in_sync"


def test_merge_edit_job_trust_provenance_and_non_ff_honesty(sift_env):
    from sift.providers import ProviderAdapter, ProviderRunResult

    class _SimpleEditAdapter(ProviderAdapter):
        def __init__(self, agent_name: str, filename: str, content: str) -> None:
            self.agent_name = agent_name
            self.filename = filename
            self.content = content

        def resolve_executable(self) -> str | None:
            return "fake"

        def build_invocation(self, **kwargs):
            return []

        def parse_output(self, stdout: str, stderr: str, returncode: int, extra_files=None):
            return ProviderRunResult(ok=returncode == 0, response_text=stdout, stdout=stdout, stderr=stderr, returncode=returncode, command=[])

        def run(self, *, cwd, prompt, execution_mode, model=None, effort=None, timeout_seconds=60, cancel_event=None, on_subprocess_started=None):
            if on_subprocess_started:
                on_subprocess_started(12345)
            (cwd / self.filename).write_text(self.content, encoding="utf-8")
            return ProviderRunResult(ok=True, response_text="Applied fix cleanly.", stdout="", stderr="", returncode=0, command=[])

    svc = sift_env["service"]
    ws_dir = sift_env["ws_dir"]
    paths = sift_env["paths"]
    init_git_repo(ws_dir)
    (ws_dir / "check.py").write_text("import app\nassert app.VALUE == 42\n", encoding="utf-8")
    subprocess.run(["git", "add", "check.py"], cwd=str(ws_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add check"], cwd=str(ws_dir), check=True, capture_output=True)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    cfg = svc.reload_config()
    cfg.worker.enabled = True
    cfg.worker.allowed_agents = ["antigravity", "claude", "codex"]
    cfg.worker.allowed_workspaces = [str(ws_dir)]
    cfg.worker.allowed_job_types = ["read_only_review", "independent_review", "workspace_edit"]
    cfg.worker.desktop_notifications = False
    save_config(cfg, paths.config_path)
    svc.provider_registry["claude"] = _SimpleEditAdapter("claude", "app.py", "VALUE = 42\n")

    # 1. Agent-supplied untrusted command (e.g. `git --version`) MUST NOT earn 'verified' on merge!
    untrusted_req = svc.request_edit(
        ws=ws,
        actor="codex",
        target_agent="claude",
        title="Untrusted check edit",
        instructions="Set VALUE to 42",
        verify_command="git --version",
    )
    worker = DispatchWorker(svc)
    worker.run_once()
    untrusted_merge = svc.merge_edit_job(untrusted_req["job"].id)
    assert untrusted_merge["merged"] is True
    assert untrusted_merge["task_auto_completed"] is True
    assert untrusted_merge["task_assurance_level"] == "claimed"

    # 2. Human configures the trusted workspace verify command; FF merge earns 'verified@<sha>'
    trusted_cmd = f'"{sys.executable}" check.py'
    svc.set_workspace_settings(ws, actor=svc.config.human_admin_id, verify_command=trusted_cmd)
    svc.provider_registry["claude"] = _SimpleEditAdapter("claude", "app.py", "VALUE = 42  # trusted\n")
    req = svc.request_edit(
        ws=ws,
        actor="codex",
        target_agent="claude",
        title="Set VALUE to 42 (trusted)",
        instructions="Update app.py VALUE to 42",
        verify_command=trusted_cmd,
    )
    task_id = req["task"].id
    job_id = req["job"].id

    worker.run_once()
    with pytest.raises(SiftError) as blk:
        svc.complete_task(ws, actor="codex", task_id=task_id, resolution_summary="Trying early close")
    assert blk.value.code == ErrorCode.CONFLICT
    assert any(c["kind"] == "unmerged_edit_job" for c in blk.value.details["contradictions"])

    merged = svc.merge_edit_job(job_id)
    assert merged["merged"] is True
    assert merged["fast_forward"] is True
    assert merged["task_auto_completed"] is True
    assert merged["task_assurance_level"] == "verified"

    final_task = svc.get_task_history(ws, task_id)["task"]
    assert final_task.status == "completed"
    assert final_task.assurance_level == "verified"
    assert final_task.verified_sha == merged["head_sha"]
    assert final_task.check_status == "passed"
    assert final_task.check_tests_touched is False

    # 3. Non-FF merge creates an untested merge commit and MUST NOT stamp it 'verified'!
    svc.provider_registry["claude"] = _SimpleEditAdapter("claude", "app.py", "VALUE = 42  # non-ff\n")
    req_noff = svc.request_edit(
        ws=ws,
        actor="codex",
        target_agent="claude",
        title="Non-FF edit",
        instructions="Update app.py comment",
        verify_command=trusted_cmd,
    )
    worker.run_once()
    merged_noff = svc.merge_edit_job(req_noff["job"].id, no_ff=True)
    assert merged_noff["merged"] is True
    assert merged_noff["fast_forward"] is False
    assert merged_noff["task_assurance_level"] == "claimed"
    noff_task = svc.get_task_history(ws, req_noff["task"].id)["task"]
    assert noff_task.assurance_level == "claimed"
    assert noff_task.verified_sha is None


def test_reopen_scope_change_and_peer_verdict_security_invariants(sift_env):
    svc = sift_env["service"]
    ws_dir = sift_env["ws_dir"]
    paths = sift_env["paths"]
    init_git_repo(ws_dir)
    (ws_dir / "ok_check.py").write_text("print('OK')\n", encoding="utf-8")
    subprocess.run(["git", "add", "ok_check.py"], cwd=str(ws_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add ok_check"], cwd=str(ws_dir), check=True, capture_output=True)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    cfg = svc.reload_config()
    cfg.worker.enabled = True
    cfg.worker.allowed_agents = ["antigravity", "claude", "codex"]
    cfg.worker.allowed_workspaces = [str(ws_dir)]
    cfg.worker.desktop_notifications = False
    save_config(cfg, paths.config_path)

    svc.set_workspace_settings(ws, actor=svc.config.human_admin_id, verify_command=f'"{sys.executable}" ok_check.py')

    # Verify a task cleanly
    t = svc.create_task(ws, actor="codex", title="Epoch proof test", owner="codex")
    svc.complete_task(ws, actor="codex", task_id=t.id, verify=True, wait_seconds=0.0)
    DispatchWorker(svc).run_once()
    t_ver = svc.get_task_history(ws, t.id)["task"]
    assert t_ver.status == "completed" and t_ver.assurance_level == "verified"

    # Cannot update_task(status='open') on a completed task or re-verify a completed task
    with pytest.raises(SiftError) as upd_err:
        svc.update_task(ws, actor="codex", task_id=t.id, status="open")
    assert upd_err.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(SiftError) as rev_err:
        svc.complete_task(ws, actor="codex", task_id=t.id, verify=True, wait_seconds=0.0)
    assert rev_err.value.code == ErrorCode.VALIDATION_ERROR

    # Reopen bumps proof_epoch and wipes all proof; new unverified close MUST be 'claimed', never old 'verified'!
    t_re = svc.reopen_task(ws, actor="claude", task_id=t.id, reason="New edge case")
    assert t_re.proof_epoch == 2
    assert t_re.verified_sha is None and t_re.check_status is None
    (ws_dir / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(ws_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "untested edit"], cwd=str(ws_dir), check=True, capture_output=True)
    t_after = svc.complete_task(ws, actor="codex", task_id=t.id, resolution_summary="Done without check")
    assert t_after.assurance_level == "claimed"
    assert t_after.verified_sha is None

    # Verdict parser handles markdown backticks/bold/numbered overall and rejects quoted/fenced/conditional prose
    assert svc.parse_peer_review_verdict("**Verdict:** `REQUEST_CHANGES`") == "request_changes"
    assert svc.parse_peer_review_verdict("# Overall verdict — REJECT") == "reject"
    assert svc.parse_peer_review_verdict("1. **Overall Verdict**: REQUEST_CHANGES") == "request_changes"
    assert svc.parse_peer_review_verdict("> APPROVE\n\nVerdict: REJECT") == "reject"
    assert svc.parse_peer_review_verdict("```\nAPPROVE\n```\nVerdict: REJECT") == "reject"
    assert svc.parse_peer_review_verdict("Verdict: APPROVE only if tests pass") is None
    assert svc.parse_peer_review_verdict("Approve only if tests pass.") is None
    assert svc.parse_peer_review_verdict("APPROVE — clean change.") == "approve"

    # Terminal-state guards: cannot complete or block a cancelled task without reopening first
    t_term = svc.create_task(ws, actor="codex", title="Terminal guard test", owner="codex")
    svc.update_task(ws, actor="codex", task_id=t_term.id, status="cancelled")
    with pytest.raises(SiftError) as term_cmp:
        svc.complete_task(ws, actor="codex", task_id=t_term.id, resolution_summary="Should fail")
    assert term_cmp.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(SiftError) as term_blk:
        svc.block_task(ws, actor="codex", task_id=t_term.id, reason="Should fail")
    assert term_blk.value.code == ErrorCode.VALIDATION_ERROR

    # Scope change ALWAYS bumps proof_epoch even when no proof exists yet
    t_scope = svc.create_task(ws, actor="codex", title="Scope epoch test", description="v1")
    assert t_scope.proof_epoch == 1
    t_scope2 = svc.update_task(ws, actor="codex", task_id=t_scope.id, acceptance_criteria=["Must be lock-free"])
    assert t_scope2.proof_epoch == 2

    # Sealed review linked to a task blocks completion AND shows has_contradiction=1 in v_task_temporal
    t_rev = svc.create_task(ws, actor="codex", title="Reviewed task", owner="codex")
    rev = svc.request_review(
        ws=ws,
        actor="codex",
        title="Blind check",
        problem_statement="Audit t_rev",
        reviewers=["claude"],
        independent=True,
        references=[{"kind": "task", "value": t_rev.id}],
    )["review"]
    # Sealed dispatch job result_summary MUST be redacted for non-admin peer viewers!
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    svc.db.run_write(
        lambda conn: conn.execute(
            """
            INSERT INTO dispatch_jobs (
                id, workspace_id, workspace_path, requested_by, target_agent,
                job_type, status, review_request_id, root_request_id, prompt,
                result_summary, created_at, updated_at
            ) VALUES (
                'job_sealed_leak_test', ?, ?, 'codex', 'claude',
                'independent_review', 'completed', ?, 'root_seal', 'Audit',
                'SECRET_VERDICT_BODY', ?, ?
            )
            """,
            (ws.workspace_id, str(ws.workspace_path), rev.id, now_iso, now_iso),
        )
    )
    redacted_job = svc.get_dispatch_job(ws, "job_sealed_leak_test", viewer="codex")
    assert "SECRET_VERDICT_BODY" not in (redacted_job.result_summary or "")
    admin_job = svc.get_dispatch_job(ws, "job_sealed_leak_test", viewer=svc.config.human_admin_id)
    assert admin_job.result_summary == "SECRET_VERDICT_BODY"
    with pytest.raises(SiftError) as seal_blk:
        svc.complete_task(ws, actor="codex", task_id=t_rev.id, resolution_summary="Early close")
    assert seal_blk.value.code == ErrorCode.CONFLICT
    assert any(c["kind"] == "review_pending" for c in seal_blk.value.details["contradictions"])
    with svc.db.read_connection() as conn:
        vr = conn.execute("SELECT has_contradiction, temporal_bucket FROM v_task_temporal WHERE id = ?", (t_rev.id,)).fetchone()
        assert vr["has_contradiction"] == 1
        assert vr["temporal_bucket"] == "needs"

    # Reading get_briefing on an idle workspace MUST NOT advance v_workspace_activity.last_substantive_at
    with svc.db.read_connection() as conn:
        before_ts = conn.execute(
            "SELECT last_substantive_at FROM v_workspace_activity WHERE workspace_id = ?", (ws.workspace_id,)
        ).fetchone()[0]
    svc.get_briefing(ws, agent_id="claude")
    with svc.db.read_connection() as conn:
        after_ts = conn.execute(
            "SELECT last_substantive_at FROM v_workspace_activity WHERE workspace_id = ?", (ws.workspace_id,)
        ).fetchone()[0]
    assert after_ts == before_ts

    # Cancelling a queued/running verify job clears check_status='pending'
    t_can = svc.create_task(ws, actor="codex", title="Cancel verify test", owner="codex")
    svc.complete_task(ws, actor="codex", task_id=t_can.id, verify=True, wait_seconds=0.0)
    vjobs = svc.list_dispatch_jobs(ws, job_type="workspace_verify")["jobs"]
    target_vjob = [j for j in vjobs if j.task_id == t_can.id][0]
    svc.cancel_dispatch_job(target_vjob.id)
    assert svc.get_task_history(ws, t_can.id)["task"].check_status == "cancelled"
