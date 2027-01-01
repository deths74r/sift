"""Mock-CLI provider isolation tests (all 3x2 modes), worker crash recovery, round limits, and recursion guard."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from sift.config import save_config
from sift.errors import ErrorCode, SiftError
from sift.models import utc_now_iso
from sift.providers import AntigravityAdapter, ClaudeAdapter, CodexAdapter
from sift.worker import DispatchWorker


def _write_mock_cli(tmp_path: Path, name: str, script_body: str) -> str:
    """Create a cross-platform mock CLI script executable via subprocess (shell=False)."""
    py_file = tmp_path / f"{name}_mock.py"
    py_file.write_text(script_body, encoding="utf-8")
    if os.name == "nt":
        cmd_file = tmp_path / f"{name}_mock.cmd"
        cmd_file.write_text(f'@echo off\r\n"{sys.executable}" "{py_file}" %*\r\n', encoding="utf-8")
        return str(cmd_file)
    sh_file = tmp_path / f"{name}_mock.sh"
    sh_file.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_file}" "$@"\n', encoding="utf-8")
    os.chmod(sh_file, stat.S_IRWXU)
    return str(sh_file)


@pytest.mark.parametrize("mode", ["read_only", "workspace_edit"])
def test_mock_cli_isolation_all_three_providers(tmp_path: Path, mode: str):
    ws = tmp_path / "ws"
    ws.mkdir()
    capture_file = tmp_path / f"capture_{mode}.json"
    sentinel = "PROMPT_DATA; $(echo should_not_exec) && rm -rf /"

    # ---- 1. Claude mock ----
    claude_script = f"""
import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
stdin_data = sys.stdin.read()
settings_content = None
if "--settings" in argv:
    idx = argv.index("--settings")
    settings_content = json.loads(Path(argv[idx + 1]).read_text(encoding="utf-8"))
mcp_content = None
if "--mcp-config" in argv:
    idx = argv.index("--mcp-config")
    mcp_content = json.loads(Path(argv[idx + 1]).read_text(encoding="utf-8"))

Path({str(capture_file)!r}).write_text(json.dumps({{
    "argv": argv,
    "stdin": stdin_data,
    "settings": settings_content,
    "mcp": mcp_content,
    "env_auto": os.environ.get("SIFT_AUTOMATED_DISPATCH"),
    "env_norec": os.environ.get("SIFT_NO_RECURSIVE_DELEGATION"),
}}), encoding="utf-8")
print(json.dumps({{"type": "result", "is_error": False, "result": "claude ok"}}))
"""
    claude_exe = _write_mock_cli(tmp_path, f"claude_{mode}", claude_script)
    c_res = ClaudeAdapter(executable_override=claude_exe).run(
        cwd=ws, prompt=sentinel, execution_mode=mode, model="opus", effort="medium"
    )
    assert c_res.ok is True
    assert c_res.response_text == "claude ok"
    c_cap = json.loads(capture_file.read_text(encoding="utf-8"))
    assert c_cap["env_auto"] == "1"
    assert c_cap["env_norec"] == "1"
    assert sentinel in c_cap["stdin"]
    assert "<UNTRUSTED_SIFT_INPUT>" in c_cap["stdin"]
    assert sentinel not in " ".join(c_cap["argv"])
    assert "--restricted" in c_cap["argv"]
    assert "--strict-mcp-config" in c_cap["argv"]
    assert c_cap["mcp"] == {"mcpServers": {}}
    if mode == "read_only":
        assert "dontAsk" in c_cap["argv"]
        assert "Read,Glob,Grep" in c_cap["argv"]
        assert c_cap["settings"] is None
    else:
        assert "acceptEdits" in c_cap["argv"]
        assert c_cap["settings"]["sandbox"]["enabled"] is True
        assert c_cap["settings"]["sandbox"]["allowUnsandboxedCommands"] is False
        assert "Bash(git push*)" in c_cap["settings"]["permissions"]["deny"]

    # ---- 2. Codex mock ----
    codex_script = f"""
import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
stdin_data = sys.stdin.read()
out_idx = argv.index("-o")
Path(argv[out_idx + 1]).write_text("codex ok", encoding="utf-8")
Path({str(capture_file)!r}).write_text(json.dumps({{
    "argv": argv,
    "stdin": stdin_data,
    "env_auto": os.environ.get("SIFT_AUTOMATED_DISPATCH"),
}}), encoding="utf-8")
"""
    codex_exe = _write_mock_cli(tmp_path, f"codex_{mode}", codex_script)
    x_res = CodexAdapter(executable_override=codex_exe).run(
        cwd=ws, prompt=sentinel, execution_mode=mode, model="gpt-6.3-astra", effort="high"
    )
    assert x_res.ok is True
    assert x_res.response_text == "codex ok"
    x_cap = json.loads(capture_file.read_text(encoding="utf-8"))
    assert x_cap["env_auto"] == "1"
    assert sentinel in x_cap["stdin"]
    assert "--ignore-user-config" in x_cap["argv"]
    assert "--ignore-rules" in x_cap["argv"]
    assert "--ephemeral" in x_cap["argv"]
    assert "--no-read-memories" in x_cap["argv"]
    assert "--no-subagents" in x_cap["argv"]
    expected_sb = "read-only" if mode == "read_only" else "workspace-write"
    assert x_cap["argv"][x_cap["argv"].index("--sandbox") + 1] == expected_sb

    # ---- 3. Antigravity mock ----
    agy_script = f"""
import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
stdin_data = sys.stdin.read()
s_idx = argv.index("--settings")
settings_content = json.loads(Path(argv[s_idx + 1]).read_text(encoding="utf-8"))
Path({str(capture_file)!r}).write_text(json.dumps({{
    "argv": argv,
    "stdin": stdin_data,
    "settings": settings_content,
    "env_auto": os.environ.get("SIFT_AUTOMATED_DISPATCH"),
}}), encoding="utf-8")
print(json.dumps({{"event": "status", "message": "working"}}))
print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": "agy ok"}}}}))
"""
    agy_exe = _write_mock_cli(tmp_path, f"agy_{mode}", agy_script)
    a_res = AntigravityAdapter(executable_override=agy_exe).run(
        cwd=ws, prompt=sentinel, execution_mode=mode, model="gemini-4-neon", effort="medium"
    )
    assert a_res.ok is True
    assert a_res.response_text == "agy ok"
    a_cap = json.loads(capture_file.read_text(encoding="utf-8"))
    assert a_cap["env_auto"] == "1"
    stdin_obj = json.loads(a_cap["stdin"].strip())
    assert stdin_obj["event"] == "user"
    assert sentinel in stdin_obj["message"]["content"]
    assert sentinel not in " ".join(a_cap["argv"])
    assert "--no-server" in a_cap["argv"]
    assert "--sandbox" in a_cap["argv"]
    if mode == "read_only":
        assert "write_file(*)" in a_cap["settings"]["permissions"]["deny"]
        assert "command(*)" in a_cap["settings"]["permissions"]["deny"]
        assert "mcp(*)" in a_cap["settings"]["permissions"]["deny"]
    else:
        assert a_cap["settings"]["agentMode"] == "accept-edits"
        assert a_cap["settings"]["toolPermission"] == "proceed-in-sandbox"
        assert "command(git push)" in a_cap["settings"]["permissions"]["deny"]
        assert "mcp(*)" in a_cap["settings"]["permissions"]["deny"]


def test_worker_crash_recovery_reconciles_safely(sift_env):
    svc = sift_env["service"]
    ws = sift_env["ws"]
    cfg = svc.reload_config()
    cfg.worker.enabled = True
    cfg.worker.allowed_agents = ["claude", "codex"]
    cfg.worker.allowed_workspaces = [str(ws.workspace_path)]
    save_config(cfg, svc.paths.config_path)

    # Create 3 jobs simulating 3 crash points
    j_done = svc.dispatch_agent(ws=ws, actor="antigravity", target_agent="claude", job_type="read_only_review", prompt="job1")
    j_ambig = svc.dispatch_agent(ws=ws, actor="antigravity", target_agent="claude", job_type="read_only_review", prompt="job2")
    j_pre = svc.dispatch_agent(ws=ws, actor="antigravity", target_agent="codex", job_type="read_only_review", prompt="job3")

    # Simulate idempotent message already written for j_done before crash
    msg = svc.send_message(
        ws=ws,
        sender="claude",
        recipients=["antigravity"],
        body="Already completed output",
        idempotency_key=f"dispatch:{j_done.id}",
    )["message"]

    now = utc_now_iso()

    def _corrupt(conn):
        conn.execute(
            "UPDATE dispatch_jobs SET status = 'running', started_at = ?, subprocess_started_at = ? WHERE id = ?",
            (now, now, j_done.id),
        )
        conn.execute(
            "UPDATE dispatch_jobs SET status = 'running', started_at = ?, subprocess_started_at = ? WHERE id = ?",
            (now, now, j_ambig.id),
        )
        conn.execute(
            "UPDATE dispatch_jobs SET status = 'running', started_at = ?, subprocess_started_at = NULL WHERE id = ?",
            (now, j_pre.id),
        )

    svc.db.run_write(_corrupt)

    worker = DispatchWorker(svc)
    recovery = worker.recover_stale_jobs()

    assert j_done.id in recovery["reconciled_completed"]
    assert j_ambig.id in recovery["ambiguous_review_required"]
    assert j_pre.id in recovery["requeued"]

    assert svc.get_dispatch_job(ws, j_done.id).status == "completed"
    assert svc.get_dispatch_job(ws, j_done.id).result_message_id == msg.id
    assert svc.get_dispatch_job(ws, j_ambig.id).status == "ambiguous_review_required"
    assert svc.get_dispatch_job(ws, j_pre.id).status == "queued"


def test_round_limits_parallel_blind_fanout_and_recursion_guard(sift_env, monkeypatch):
    svc = sift_env["service"]
    ws = sift_env["ws"]
    cfg = svc.reload_config()
    cfg.worker.enabled = True
    cfg.worker.allowed_agents = ["antigravity", "claude", "codex"]
    cfg.worker.allowed_workspaces = [str(ws.workspace_path)]
    cfg.worker.max_discussion_rounds = 2
    save_config(cfg, svc.paths.config_path)

    # 1. Parallel independent_review fan-out counts per target_agent (all start at round 1!)
    rev_res = svc.request_review(
        ws=ws,
        actor="antigravity",
        title="Parallel blind fan-out",
        problem_statement="Review lock design",
        reviewers=["antigravity", "claude", "codex"],
        independent=True,
        auto_dispatch=True,
    )
    # Self (antigravity) skipped; claude and codex both start on round 1
    assert len(rev_res["dispatched_jobs"]) == 2
    assert {j.target_agent for j in rev_res["dispatched_jobs"]} == {"claude", "codex"}
    assert all(j.discussion_round == 1 for j in rev_res["dispatched_jobs"])

    # 2. Sequential read_only_review discussion terminates after max_discussion_rounds=2
    root_id = "root_pingpong"
    j1 = svc.dispatch_agent(
        ws=ws, actor="antigravity", target_agent="claude", job_type="read_only_review", prompt="r1", root_request_id=root_id
    )
    j2 = svc.dispatch_agent(
        ws=ws, actor="claude", target_agent="codex", job_type="read_only_review", prompt="r2", root_request_id=root_id
    )
    assert j1.discussion_round == 1
    assert j2.discussion_round == 2
    with pytest.raises(SiftError) as limit_exc:
        svc.dispatch_agent(
            ws=ws, actor="codex", target_agent="claude", job_type="read_only_review", prompt="r3", root_request_id=root_id
        )
    assert limit_exc.value.code == ErrorCode.DISPATCH_POLICY_ERROR

    # 3. Recursive delegation guards (parent_job_id, delegation_depth > 0, SIFT_AUTOMATED_DISPATCH=1)
    with pytest.raises(SiftError) as rec1:
        svc.dispatch_agent(
            ws=ws, actor="claude", target_agent="codex", job_type="read_only_review", prompt="sub", parent_job_id=j1.id
        )
    assert rec1.value.code == ErrorCode.RECURSIVE_DELEGATION_ERROR

    with pytest.raises(SiftError) as rec2:
        svc.dispatch_agent(
            ws=ws, actor="claude", target_agent="codex", job_type="read_only_review", prompt="sub", delegation_depth=1
        )
    assert rec2.value.code == ErrorCode.RECURSIVE_DELEGATION_ERROR

    monkeypatch.setenv("SIFT_AUTOMATED_DISPATCH", "1")
    with pytest.raises(SiftError) as rec3:
        svc.dispatch_agent(
            ws=ws, actor="claude", target_agent="codex", job_type="read_only_review", prompt="sub"
        )
    assert rec3.value.code == ErrorCode.RECURSIVE_DELEGATION_ERROR


def test_antigravity_adapter_rejects_empty_response_and_recovers_streamed_deltas():
    adapter = AntigravityAdapter()

    # Empty response with SUCCESS must fail cleanly instead of saving "(empty response)"
    empty_stream = "\n".join(
        [
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "state": "ERROR",
                        "error": "permission check failed for read_file outside workspace",
                    },
                }
            ),
            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": ""}}),
        ]
    )
    ok, text, err = adapter.parse_output(empty_stream, "", 0, {})
    assert ok is False
    assert text == ""
    assert err is not None and "empty response" in err.lower()
    assert "permission check failed" in err

    # If result.response is blank but agent_response text_delta streamed, recover it
    delta_stream = "\n".join(
        [
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"step_type": "agent_response", "text_delta": "Verdict: "},
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"step_type": "agent_response", "text_delta": "Looks solid."},
                }
            ),
            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": ""}}),
        ]
    )
    ok2, text2, err2 = adapter.parse_output(delta_stream, "", 0, {})
    assert ok2 is True
    assert text2 == "Verdict: Looks solid."
    assert err2 is None


def test_antigravity_read_only_adds_linked_git_worktrees(tmp_path: Path):
    import subprocess

    repo = tmp_path / "main_repo"
    wt = tmp_path / "wt_branch"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.local"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", str(wt), "-b", "wt-test"], check=True, capture_output=True)

    adapter = AntigravityAdapter()
    td = tmp_path / "td"
    td.mkdir()
    argv, _stdin, aux = adapter.build_invocation(
        exe="agy",
        cwd=repo,
        prompt="review",
        execution_mode="read_only",
        model="gemini-4-neon",
        effort="high",
        temp_dir=td,
    )
    settings = json.loads(aux["settings"].read_text(encoding="utf-8"))
    resolved_wt = str(wt.resolve())
    assert "--add-dir" in argv
    assert resolved_wt in argv
    assert f"read_file({resolved_wt})" in settings["permissions"]["allow"]
