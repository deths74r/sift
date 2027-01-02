"""Tests for 1-call `consult_peer`, smart cross-vendor model routing, and live peer hints."""

from __future__ import annotations

import json
import threading
import time

import pytest

from sift.config import save_config
from sift.errors import ErrorCode, SiftError
from sift.mcp_server import _build_server_instructions, create_mcp_server
from sift.providers import ProviderRunResult
from sift.worker import DispatchWorker
from sift.workspace import ResolvedWorkspace, compute_workspace_id


class _FakeConsultAdapter:
    def __init__(self, provider_id: str, reply_text: str) -> None:
        self.provider_id = provider_id
        self.reply_text = reply_text
        self.calls: list[dict] = []

    def resolve_executable(self) -> str:
        return f"/fake/bin/{self.provider_id}"

    def probe(self) -> dict:
        return {
            "provider": self.provider_id,
            "installed": True,
            "path": self.resolve_executable(),
        }

    def run(
        self,
        cwd,
        prompt,
        execution_mode,
        model=None,
        effort=None,
        timeout_seconds=600,
        cancel_event=None,
        on_subprocess_started=None,
    ) -> ProviderRunResult:
        self.calls.append(
            {
                "cwd": str(cwd),
                "prompt": prompt,
                "execution_mode": execution_mode,
                "model": model,
                "effort": effort,
            }
        )
        if on_subprocess_started:
            on_subprocess_started(12345)
        return ProviderRunResult(
            ok=True,
            response_text=self.reply_text,
            stdout=self.reply_text,
            stderr="",
            returncode=0,
            command=[self.provider_id, "--fake"],
        )


def _seed_multi_vendor_catalog(home_dir) -> None:
    """Seed local Claude, Codex, and Antigravity model caches without touching real home."""
    claude_dir = home_dir / ".claude" / "cache" / "model-catalog"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "catalog-cc.json").write_text(
        json.dumps(
            {
                "catalog": {
                    "config": {
                        "models": [
                            {
                                "id": "claude-haiku-5-5",
                                "name": "Claude Haiku 5.5",
                                "section": "main",
                                "runtime": {
                                    "effort_levels": ["low", "medium", "high"],
                                    "default_effort": "medium",
                                },
                            },
                            {
                                "id": "claude-opus-5-6",
                                "name": "Claude Opus 5.6",
                                "section": "main",
                                "runtime": {
                                    "effort_levels": ["low", "medium", "high", "xhigh", "max"],
                                    "default_effort": "medium",
                                },
                            },
                            {
                                "id": "claude-sonnet-5-6",
                                "name": "Claude Sonnet 5.6",
                                "section": "main",
                                "runtime": {
                                    "effort_levels": ["low", "medium", "high", "xhigh"],
                                    "default_effort": "medium",
                                },
                            },
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    codex_dir = home_dir / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-6-mini",
                        "display_name": "GPT 6 Mini",
                        "visibility": "list",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}],
                        "default_reasoning_level": "medium",
                    },
                    {
                        "slug": "gpt-6.3-astra",
                        "display_name": "GPT 6.3 Astra",
                        "visibility": "list",
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "medium"},
                            {"effort": "high"},
                            {"effort": "xhigh"},
                            {"effort": "max"},
                        ],
                        "default_reasoning_level": "medium",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )


def _enable_worker(svc, paths, ws_dir, max_effort=None) -> None:
    cfg = svc.reload_config()
    cfg.worker.enabled = True
    cfg.worker.allowed_agents = ["antigravity", "claude", "codex"]
    cfg.worker.allowed_workspaces = [str(ws_dir)]
    cfg.worker.allowed_job_types = ["read_only_review", "independent_review"]
    cfg.worker.max_effort = max_effort
    save_config(cfg, paths.config_path)


def test_smart_cross_vendor_model_selection_and_model_inference(sift_env):
    svc = sift_env["service"]
    paths = sift_env["paths"]
    ws_dir = sift_env["ws_dir"]
    _seed_multi_vendor_catalog(sift_env["home_dir"])
    _enable_worker(svc, paths, ws_dir)
    cfg = svc.reload_config()

    # Codex asking with no args -> cross-vendor Claude flagship Opus at high effort
    agent, model, effort, rationale = svc.catalog.resolve_consult_target(
        caller_agent="codex", worker_cfg=cfg.worker
    )
    assert agent == "claude"
    assert model == "claude-opus-5-6"
    assert effort == "high"
    assert "auto-routed cross-vendor" in rationale

    # Claude asking with no args -> cross-vendor Codex flagship Astra at high effort
    agent2, model2, effort2, _ = svc.catalog.resolve_consult_target(
        caller_agent="claude", worker_cfg=cfg.worker
    )
    assert agent2 == "codex"
    assert model2 == "gpt-6.3-astra"
    assert effort2 == "high"

    # Passing only `model="gpt-6.3-astra"` infers target_agent="codex"
    agent3, model3, effort3, _ = svc.catalog.resolve_consult_target(
        caller_agent="antigravity", worker_cfg=cfg.worker, model="gpt-6.3-astra", effort="xhigh"
    )
    assert agent3 == "codex"
    assert model3 == "gpt-6.3-astra"
    assert effort3 == "xhigh"

    # max_effort cap respected automatically
    _enable_worker(svc, paths, ws_dir, max_effort="medium")
    cfg_capped = svc.reload_config()
    _, model4, effort4, _ = svc.catalog.resolve_consult_target(
        caller_agent="codex", worker_cfg=cfg_capped.worker
    )
    assert model4 == "claude-opus-5-6"
    assert effort4 == "medium"


def test_consult_peer_end_to_end_inline_response_and_evidence(sift_env):
    svc = sift_env["service"]
    paths = sift_env["paths"]
    ws_dir = sift_env["ws_dir"]
    _seed_multi_vendor_catalog(sift_env["home_dir"])
    _enable_worker(svc, paths, ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    fake_claude = _FakeConsultAdapter(
        "claude",
        "Verdict: Clamp the feedback coefficient to < 0.995.\nConfidence: 0.92.",
    )
    svc.provider_registry["claude"] = fake_claude
    svc.provider_registry["codex"] = _FakeConsultAdapter("codex", "unused")

    ev = svc.attach_evidence(
        ws=ws,
        actor="codex",
        kind="test_output",
        title="Waveguide instability trace",
        content="peak_db=+18.4 at C6\nfeedback=1.002",
    )["evidence"]

    # Run a short background worker thread so consult_peer completes inline within wait_seconds
    worker = DispatchWorker(svc)

    def _run_worker_briefly() -> None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if worker.run_once():
                return
            time.sleep(0.05)

    t = threading.Thread(target=_run_worker_briefly, daemon=True)
    t.start()
    try:
        res = svc.consult_peer(
            ws=ws,
            actor="codex",
            question="Why does the waveguide diverge above C5?",
            context="Feedback loop gain measured at 1.002.",
            context_files=["src/waveguide.rs"],
            evidence_ids=[ev.id],
            wait_seconds=10.0,
        )
    finally:
        t.join(timeout=5.0)

    assert res["status"] == "completed"
    assert res["consulted_agent"] == "claude"
    assert res["model"] == "claude-opus-5-6"
    assert res["effort"] == "high"
    assert "Clamp the feedback coefficient" in (res["response"] or "")
    assert res["thread_id"] is not None
    assert res["result_message_id"] is not None

    # Strictly read-only execution mode, evidence + file path included in prompt
    assert len(fake_claude.calls) == 1
    assert fake_claude.calls[0]["execution_mode"] == "read_only"
    assert "src/waveguide.rs" in fake_claude.calls[0]["prompt"]
    assert "peak_db=+18.4" in fake_claude.calls[0]["prompt"]


def test_consult_peer_blocks_recursive_automated_dispatch(sift_env, monkeypatch):
    svc = sift_env["service"]
    paths = sift_env["paths"]
    ws_dir = sift_env["ws_dir"]
    _seed_multi_vendor_catalog(sift_env["home_dir"])
    _enable_worker(svc, paths, ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    monkeypatch.setenv("SIFT_AUTOMATED_DISPATCH", "1")
    with pytest.raises(SiftError) as exc_info:
        svc.consult_peer(
            ws=ws,
            actor="codex",
            question="Should fail recursively even with override",
            wait_seconds=0.0,
            human_approved_override=True,
            override_reason="cannot bypass recursion guard",
        )
    assert exc_info.value.code == ErrorCode.RECURSIVE_DELEGATION_ERROR


def test_human_approved_override_failed_rounds_and_thread_scoping(sift_env):
    svc = sift_env["service"]
    paths = sift_env["paths"]
    ws_dir = sift_env["ws_dir"]
    _seed_multi_vendor_catalog(sift_env["home_dir"])
    _enable_worker(svc, paths, ws_dir)
    cfg = svc.reload_config()
    cfg.worker.max_discussion_rounds = 2
    save_config(cfg, paths.config_path)

    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)
    task = svc.create_task(ws=ws, actor="codex", title="Long DSP verification task")

    # 1. Three independent consult_peer calls on the same task_id (distinct threads) all succeed!
    r1 = svc.consult_peer(ws=ws, actor="codex", question="Question A", task_id=task.id, wait_seconds=0.0)
    r2 = svc.consult_peer(ws=ws, actor="codex", question="Question B", task_id=task.id, wait_seconds=0.0)
    r3 = svc.consult_peer(ws=ws, actor="codex", question="Question C", task_id=task.id, wait_seconds=0.0)
    assert r1["thread_id"] != r2["thread_id"] != r3["thread_id"]

    # 2. Continuing on the SAME thread hits max_discussion_rounds=2 on round 3
    same_tid = r1["thread_id"]
    svc.consult_peer(ws=ws, actor="codex", question="Follow-up 2", thread_id=same_tid, wait_seconds=0.0)

    with pytest.raises(SiftError) as exc_limit:
        svc.consult_peer(ws=ws, actor="codex", question="Follow-up 3", thread_id=same_tid, wait_seconds=0.0)
    assert exc_limit.value.code == ErrorCode.DISPATCH_POLICY_ERROR
    assert exc_limit.value.details.get("can_override_with_human_approval") is True

    # 3. With explicit human_approved_override=True, round 3 succeeds and audits the reason
    r_override = svc.consult_peer(
        ws=ws,
        actor="codex",
        question="Follow-up 3 approved",
        thread_id=same_tid,
        wait_seconds=0.0,
        human_approved_override=True,
        override_reason="Human gave go-ahead in chat",
    )
    assert r_override["job"].discussion_round == 3
    assert "HUMAN OVERRIDE: Human gave go-ahead in chat" in (r_override["selection_rationale"] or "")

    # 4. Failed jobs do not consume round limits
    failed_tid = r2["thread_id"]
    j_fail = svc.consult_peer(ws=ws, actor="codex", question="Will fail", thread_id=failed_tid, wait_seconds=0.0)["job"]
    svc.db.run_write(lambda conn: conn.execute("UPDATE dispatch_jobs SET status = 'failed' WHERE id = ?", (j_fail.id,)))
    # Now failed_tid only has 1 non-failed job (r2), so another follow-up stays at round 2 without needing override!
    r_after_fail = svc.consult_peer(ws=ws, actor="codex", question="Retry after fail", thread_id=failed_tid, wait_seconds=0.0)
    assert r_after_fail["job"].discussion_round == 2


async def test_mcp_live_peer_hints_briefing_and_server_instructions(sift_env):
    paths = sift_env["paths"]
    ws_dir = sift_env["ws_dir"]
    _seed_multi_vendor_catalog(sift_env["home_dir"])
    _enable_worker(sift_env["service"], paths, ws_dir)

    mcp, svc, _resolver = create_mcp_server(
        agent_id="codex",
        workspace=ws_dir,
        db_path=paths.db_path,
        config_path=paths.config_path,
        home_dir=sift_env["home_dir"],
    )

    # 1. Server instructions include proactive IF-THEN triggers and cross-vendor peer names
    instructions = _build_server_instructions(svc, "codex")
    assert "consult_peer" in instructions
    assert "2-strike rule" in instructions
    assert "claude-opus-5-6" in instructions
    assert "interactive question prompt" in instructions

    # 2. get_briefing includes live peer_consultation block
    brief_raw = await mcp.call_tool("get_briefing", {})
    brief = json.loads(brief_raw.content[0].text)
    assert brief["ok"] is True
    pc = brief["data"]["peer_consultation"]
    assert pc["dispatch_enabled"] is True
    assert pc["recommended_default"]["target_agent"] == "claude"
    assert pc["recommended_default"]["model"] == "claude-opus-5-6"

    # 3. block_task attaches peer_consultation_hint at MCP envelope level
    tsk_raw = await mcp.call_tool("create_task", {"title": "Debug octave drift"})
    tsk_id = json.loads(tsk_raw.content[0].text)["data"]["id"]
    blk_raw = await mcp.call_tool("block_task", {"task_id": tsk_id, "reason": "Still failing after 2 tries"})
    blk = json.loads(blk_raw.content[0].text)
    assert blk["ok"] is True
    assert blk["peer_consultation_hint"]["trigger"] == "blocked_task"
    assert blk["peer_consultation_hint"]["tool"] == "consult_peer"

    # 4. raise_objection attaches peer_consultation_hint
    obj_raw = await mcp.call_tool(
        "raise_objection",
        {
            "target_type": "task",
            "target_id": tsk_id,
            "summary": "Oversampling budget exceeded",
            "rationale": "4x oversampling blows 1.5ms budget",
        },
    )
    obj = json.loads(obj_raw.content[0].text)
    assert obj["ok"] is True
    assert obj["peer_consultation_hint"]["trigger"] == "objection_raised"

    # 5. Uncertain finding (hypothesis or low confidence) gets hint; high-confidence verified_fact does NOT
    hyp_raw = await mcp.call_tool(
        "record_finding",
        {
            "epistemic_type": "hypothesis",
            "title": "Possible phase wrap bug",
            "content": "Could be u32 wrap at high sample rate",
            "confidence": 0.55,
        },
    )
    hyp = json.loads(hyp_raw.content[0].text)
    assert hyp["ok"] is True
    assert hyp["peer_consultation_hint"]["trigger"] == "uncertain_finding"

    fact_raw = await mcp.call_tool(
        "record_finding",
        {
            "epistemic_type": "verified_fact",
            "title": "Unit test confirmed clamp",
            "content": "Verified with cargo test",
            "confidence": 0.95,
        },
    )
    fact = json.loads(fact_raw.content[0].text)
    assert fact["ok"] is True
    assert "peer_consultation_hint" not in fact
