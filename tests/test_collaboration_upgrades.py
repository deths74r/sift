"""Tests for one-call briefing, structured handoffs, verified worktree edits + peer review, and sift watch."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from sift.cli import app
from sift.config import save_config
from sift.errors import ErrorCode, SiftError
from sift.mcp_server import create_mcp_server
from sift.providers import ExecutionMode, ProviderAdapter, ProviderRunResult
from sift.worker import DispatchWorker
from sift.workspace import ResolvedWorkspace, compute_workspace_id
from tests.conftest import init_git_repo

runner = CliRunner()


class _FakeEditAdapter(ProviderAdapter):
    def __init__(self, provider_name: str, file_name: str, file_content: str) -> None:
        self.provider_name = provider_name
        self.file_name = file_name
        self.file_content = file_content

    def probe(self) -> dict[str, Any]:
        return {"provider": self.provider_name, "installed": True, "binary": f"fake-{self.provider_name}"}

    def build_invocation(self, cwd, prompt, execution_mode, model=None, effort=None):
        raise NotImplementedError

    def parse_output(self, stdout, stderr, returncode, extra_files):
        return ProviderRunResult(ok=True, response_text=stdout, stdout=stdout, stderr=stderr, returncode=returncode, command=[])

    def run(
        self,
        cwd: Path,
        prompt: str,
        execution_mode: ExecutionMode,
        model: str | None = None,
        effort: str | None = None,
        timeout_seconds: int = 60,
        cancel_event=None,
        on_subprocess_started=None,
    ) -> ProviderRunResult:
        if on_subprocess_started:
            on_subprocess_started(12345)
        if execution_mode == "workspace_edit":
            (cwd / self.file_name).write_text(self.file_content, encoding="utf-8")
            return ProviderRunResult(ok=True, response_text=f"Updated {self.file_name} cleanly.", stdout="", stderr="", returncode=0, command=[])
        return ProviderRunResult(ok=True, response_text="APPROVE: Diff and tests look solid.", stdout="", stderr="", returncode=0, command=[])


class _CapturingReviewAdapter(ProviderAdapter):
    def __init__(self, provider_name: str) -> None:
        self.provider_name = provider_name
        self.captured_prompts: list[str] = []

    def probe(self) -> dict[str, Any]:
        return {"provider": self.provider_name, "installed": True, "binary": f"fake-{self.provider_name}"}

    def build_invocation(self, cwd, prompt, execution_mode, model=None, effort=None):
        raise NotImplementedError

    def parse_output(self, stdout, stderr, returncode, extra_files):
        return ProviderRunResult(ok=True, response_text=stdout, stdout=stdout, stderr=stderr, returncode=returncode, command=[])

    def run(
        self,
        cwd: Path,
        prompt: str,
        execution_mode: ExecutionMode,
        model: str | None = None,
        effort: str | None = None,
        timeout_seconds: int = 60,
        cancel_event=None,
        on_subprocess_started=None,
    ) -> ProviderRunResult:
        if on_subprocess_started:
            on_subprocess_started(23456)
        self.captured_prompts.append(prompt)
        assert execution_mode == "read_only"
        return ProviderRunResult(
            ok=True,
            response_text="APPROVE: Verified patch and test output; no regressions spotted.",
            stdout="",
            stderr="",
            returncode=0,
            command=[],
        )


def test_structured_handoffs_lifecycle_and_briefing(sift_env):
    svc = sift_env["service"]
    ws_dir = sift_env["ws_dir"]
    paths = sift_env["paths"]
    init_git_repo(ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    # Seed context, decision, tasks, lease, blind review, and broadcast + targeted handoffs
    svc.update_project_context(ws, actor="antigravity", summary="Core DSP engine", active_priorities=["Fix audio click"])
    dec = svc.record_decision(
        ws,
        actor=svc.config.human_admin_id,
        title="Use zero-alloc ringbuffer",
        summary="Keep audio callback lock-free",
        rationale="Avoid PipeWire xruns",
        approve_immediately=True,
    )
    t_mine = svc.create_task(ws, actor="antigravity", title="Audit Linux build", owner="claude")
    t_open = svc.create_task(ws, actor="antigravity", title="Update README")
    svc.acquire_file_lease(ws, owner="codex", file_path="src/audio.rs", purpose="refactoring")

    # Sealed blind review: claude shouldn't see codex's sealed submission in briefing!
    rev = svc.request_review(
        ws,
        actor="antigravity",
        title="Blind DSP Review",
        problem_statement="Check lock-free bounds",
        reviewers=["claude", "codex"],
        independent=True,
    )["review"]
    svc.submit_review(ws, reviewer="codex", review_request_id=rev.id, verdict="request_changes", summary="SECRET_SEALED_TEXT")
    svc.send_message(
        ws,
        sender="codex",
        recipients=["claude"],
        body="SECRET_SEALED_MSG",
        visibility_state="sealed",
        review_request_id=rev.id,
    )

    # Broadcast handoff first, then targeted handoff to claude (targeted should win!)
    h_any = svc.create_handoff(
        ws,
        actor="antigravity",
        target_agent="any",
        title="General status",
        summary="Repo builds on Windows",
        files_touched=["README.md"],
        next_steps=["Check Fedora build"],
    )
    assert h_any.git_branch is not None
    assert h_any.git_commit_sha is not None

    h_claude_old = svc.create_handoff(
        ws,
        actor="antigravity",
        target_agent="claude",
        title="Old claude handoff",
        summary="Initial notes",
    )
    h_claude = svc.create_handoff(
        ws,
        actor="antigravity",
        target_agent="claude",
        title="Pick up Fedora PipeWire check",
        summary="Windows tests green; verify Fedora 45 audio",
        files_touched=["src/audio.rs"],
        tests_run=[{"command": "pytest -q", "status": "passed"}],
        blockers=["Need Fedora hardware check"],
        next_steps=["Run cargo test on Fedora 45"],
        recommended_model="sonnet",
        recommended_effort="high",
        task_ids=[t_mine.id],
    )

    # Old targeted handoff superseded automatically
    all_ho = svc.list_handoffs(ws)["handoffs"]
    by_id = {h.id: h for h in all_ho}
    assert by_id[h_claude_old.id].status == "superseded"
    assert by_id[h_claude.id].status == "open"

    # One-call briefing for claude
    brief = svc.get_briefing(ws, agent_id="claude")
    assert brief["project_context"]["summary"] == "Core DSP engine"
    assert brief["latest_handoff"].id == h_claude.id
    assert [d["id"] for d in brief["approved_decisions"]] == [dec.id]
    assert [t["id"] for t in brief["my_tasks"]] == [t_mine.id]
    assert [t["id"] for t in brief["open_unclaimed_tasks"]] == [t_open.id]
    assert len(brief["active_file_leases"]) == 1
    assert len(brief["pending_reviews"]) == 1
    # Notification from create_handoff(notify=True) appears, sealed message does NOT!
    msg_bodies = " ".join(m["body"] for m in brief["unacknowledged_messages"])
    assert h_claude.id in msg_bodies
    assert "SECRET_SEALED_MSG" not in msg_bodies

    # Mark picked up via get_latest_handoff
    picked = svc.get_latest_handoff(ws, actor="claude", mark_picked_up=True)
    assert picked is not None and picked.id == h_claude.id
    assert picked.status == "picked_up"
    assert picked.picked_up_by == "claude"
    # Now next open handoff falls back to broadcast h_any
    fallback = svc.get_latest_handoff(ws, actor="claude", mark_picked_up=False)
    assert fallback is not None and fallback.id == h_any.id

    # CLI briefing + handoffs + watch --once
    base = ["--db", str(paths.db_path), "--config", str(paths.config_path), "--workspace", str(ws_dir)]
    r_brief = runner.invoke(app, [*base, "--json", "briefing", "--agent", "claude"])
    assert r_brief.exit_code == 0, r_brief.output
    assert json.loads(r_brief.output)["data"]["counts"]["my_tasks"] == 1

    r_ho = runner.invoke(app, [*base, "--json", "handoffs", "list"])
    assert r_ho.exit_code == 0, r_ho.output
    assert len(json.loads(r_ho.output)["data"]["handoffs"]) == 3


def test_handoff_branch_scoping_needs_human_and_explicit_pickup(sift_env):
    svc = sift_env["service"]
    ws = sift_env["ws"]

    h_feat_a_old = svc.create_handoff(
        ws,
        actor="claude",
        target_agent="opencode",
        git_branch="feat/alpha",
        title="Alpha v1",
        summary="Started alpha.",
    )
    h_feat_b = svc.create_handoff(
        ws,
        actor="codex",
        target_agent="opencode",
        git_branch="feat/beta",
        title="Beta ready",
        summary="Beta builds on Linux; Windows not checked yet.",
        needs_human="Confirm whether to ship beta without Windows audio test.",
    )
    h_feat_a_new = svc.create_handoff(
        ws,
        actor="claude",
        target_agent="opencode",
        git_branch="feat/alpha",
        title="Alpha v2",
        summary="Alpha tests pass locally.",
        needs_human="Review the proposed menu layout.",
    )

    # Superseding only affects the same branch and target; feat/beta stays open!
    by_id = {h.id: h for h in svc.list_handoffs(ws)["handoffs"]}
    assert by_id[h_feat_a_old.id].status == "superseded"
    assert by_id[h_feat_a_new.id].status == "open"
    assert by_id[h_feat_b.id].status == "open"
    assert by_id[h_feat_b.id].needs_human == "Confirm whether to ship beta without Windows audio test."

    # Branch-scoped lookup prefers feat/beta when requested
    picked_beta = svc.get_latest_handoff(
        ws, actor="opencode", git_branch="feat/beta", mark_picked_up=False
    )
    assert picked_beta is not None and picked_beta.id == h_feat_b.id

    # Briefing counts report the other open handoff so none are silently hidden
    brief = svc.get_briefing(ws, agent_id="opencode")
    assert brief["counts"]["has_open_handoff"] is True
    assert brief["counts"]["other_open_handoffs_count"] == 1
    assert "canonical_docs" in brief
    assert brief["canonical_docs"]["home"]["path"] == "planning/Home.md"

    # Explicit handoff_id pickup only marks the targeted handoff picked_up
    picked_exact = svc.get_latest_handoff(
        ws, actor="opencode", handoff_id=h_feat_b.id, mark_picked_up=True
    )
    assert picked_exact is not None and picked_exact.id == h_feat_b.id
    assert picked_exact.status == "picked_up"
    after = {h.id: h for h in svc.list_handoffs(ws)["handoffs"]}
    assert after[h_feat_a_new.id].status == "open"


def test_verified_worktree_edit_and_automated_peer_review(sift_env):
    svc = sift_env["service"]
    ws_dir = sift_env["ws_dir"]
    paths = sift_env["paths"]
    init_git_repo(ws_dir)
    (ws_dir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (ws_dir / "test_calc.py").write_text(
        "import calc\nassert calc.add(2, 3) == 5, 'expected 5'\nprint('VERIFY_OK')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "calc.py", "test_calc.py"], cwd=str(ws_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add buggy calc"], cwd=str(ws_dir), check=True, capture_output=True)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    # Enable worker with allow-edits + fake adapters
    cfg = svc.reload_config()
    cfg.worker.enabled = True
    cfg.worker.allowed_agents = ["antigravity", "claude", "codex"]
    cfg.worker.allowed_workspaces = [str(ws_dir)]
    cfg.worker.allowed_job_types = ["read_only_review", "independent_review", "workspace_edit"]
    cfg.worker.desktop_notifications = False
    save_config(cfg, paths.config_path)

    codex_fake = _FakeEditAdapter("codex", "calc.py", "def add(a, b):\n    return a + b\n")
    claude_fake = _CapturingReviewAdapter("claude")
    svc.provider_registry["codex"] = codex_fake
    svc.provider_registry["claude"] = claude_fake

    # Security validations: block shell operators, sudo, git push, self-review
    with pytest.raises(SiftError) as bad_shell:
        svc.request_edit(
            ws, actor="antigravity", target_agent="codex", title="Bad", instructions="fix",
            verify_command="pytest && echo pwned",
        )
    assert bad_shell.value.code == ErrorCode.VALIDATION_ERROR

    with pytest.raises(SiftError) as bad_self:
        svc.request_edit(
            ws, actor="antigravity", target_agent="codex", title="Bad", instructions="fix",
            review_by="codex",
        )
    assert bad_self.value.code == ErrorCode.VALIDATION_ERROR

    # Valid edit request with passing verify_command + automated peer review by claude
    verify_cmd = f'"{sys.executable}" test_calc.py'
    res = svc.request_edit(
        ws=ws,
        actor="antigravity",
        target_agent="codex",
        title="Fix add() bug",
        instructions="Fix subtraction typo in calc.py",
        target_files=["calc.py"],
        verify_command=verify_cmd,
        review_by="claude",
    )
    edit_job = res["job"]
    assert edit_job.verify_command == verify_cmd
    assert edit_job.review_by == "claude"

    worker = DispatchWorker(svc)
    # First pass runs the edit job -> runs verify_command -> auto-enqueues claude peer review!
    # Because worker.run_once() loops until queue is empty, both edit + 1-hop peer review finish!
    ran = worker.run_once()
    assert len(ran) == 2

    updated_edit = svc.get_dispatch_job(ws, edit_job.id)
    assert updated_edit.status == "completed"
    assert updated_edit.worktree_status == "ready_for_review"
    assert updated_edit.verify_status == "passed"
    assert updated_edit.verify_exit_code == 0
    assert "VERIFY_OK" in (updated_edit.verify_output or "")
    assert updated_edit.peer_review_job_id is not None

    # Main checkout remains untouched until human merges
    assert "return a - b" in (ws_dir / "calc.py").read_text(encoding="utf-8")

    # Peer review job ran in read-only mode with diff + verification output and did NOT chain further
    pr_job = svc.get_dispatch_job(ws, updated_edit.peer_review_job_id)
    assert pr_job.status == "completed"
    assert pr_job.target_agent == "claude"
    assert pr_job.job_type == "read_only_review"
    assert pr_job.reviewed_edit_job_id == edit_job.id
    assert pr_job.peer_review_job_id is None
    assert len(claude_fake.captured_prompts) == 1
    assert "VERIFY_OK" in claude_fake.captured_prompts[0]
    assert "return a + b" in claude_fake.captured_prompts[0]

    # get_edit_diff & CLI worker diff expose verify + peer review metadata
    diff_data = svc.get_edit_diff(ws, edit_job.id)
    assert diff_data["verify_status"] == "passed"
    assert diff_data["peer_review_job_id"] == pr_job.id

    # Requesting agent inbox received both edit result and peer review verdict
    inbox = svc.read_inbox(ws, recipient="antigravity")["messages"]
    combined = "\n".join(m.body for m in inbox)
    assert "Verification" in combined
    assert "APPROVE: Verified patch" in combined

    # Test failing verify_command is clearly recorded as failed
    codex_bad = _FakeEditAdapter("codex", "calc.py", "def add(a, b):\n    return 999\n")
    svc.provider_registry["codex"] = codex_bad
    res_fail = svc.request_edit(
        ws=ws,
        actor="antigravity",
        target_agent="codex",
        title="Broken edit",
        instructions="Return wrong value",
        verify_command=verify_cmd,
    )
    worker.run_once()
    failed_verify_job = svc.get_dispatch_job(ws, res_fail["job"].id)
    assert failed_verify_job.status == "completed"
    assert failed_verify_job.verify_status == "failed"
    assert failed_verify_job.verify_exit_code != 0


def test_mcp_server_exposes_60_tools_including_consult_peer_briefing_handoffs_and_evidence(sift_env):
    paths = sift_env["paths"]
    ws_dir = sift_env["ws_dir"]
    mcp, _svc, _resolver = create_mcp_server(
        agent_id="claude",
        workspace=ws_dir,
        db_path=paths.db_path,
        config_path=paths.config_path,
        home_dir=sift_env["home_dir"],
    )
    tools = mcp._tool_manager.list_tools()
    names = {t.name for t in tools}
    assert len(names) == 60
    assert {
        "consult_peer",
        "get_briefing",
        "create_handoff",
        "get_latest_handoff",
        "list_handoffs",
        "attach_evidence",
        "get_evidence",
        "list_evidence",
    }.issubset(names)


def test_cli_watch_delegates_to_native_sift_watch(sift_env, monkeypatch):
    from types import SimpleNamespace
    import sift.cli as cli_mod

    paths = sift_env["paths"]
    ws_dir = sift_env["ws_dir"]
    base = ["--db", str(paths.db_path), "--config", str(paths.config_path), "--workspace", str(ws_dir)]

    # Missing binary prints clear install guidance and exits non-zero
    monkeypatch.setattr(cli_mod, "_resolve_sift_watch_binary", lambda: None)
    r_missing = runner.invoke(app, [*base, "watch"])
    assert r_missing.exit_code == 1
    assert "cargo install --path ." in r_missing.output

    # Present binary launches native sift-watch with expected args
    captured: dict = {}
    real_popen = subprocess.Popen

    def _fake_popen(argv, **kwargs):
        if argv and str(argv[0]) == "/usr/local/bin/sift-watch":
            captured["argv"] = argv
            return SimpleNamespace(pid=4242)
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(cli_mod, "_resolve_sift_watch_binary", lambda: "/usr/local/bin/sift-watch")
    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    r_ok = runner.invoke(app, [*base, "--json", "watch", "--demo", "--theme", "ClarityDark"])
    assert r_ok.exit_code == 0, r_ok.output
    payload = json.loads(r_ok.output)["data"]
    assert payload["launched"] is True
    assert payload["pid"] == 4242
    assert "--demo" in captured["argv"]
    assert "--theme" in captured["argv"]
    assert "ClarityDark" in captured["argv"]

