"""End-to-end 3-agent stdio MCP demo using Antigravity, Claude, and Codex processes."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from sift.paths import resolve_paths
from sift.service import SiftService
from sift.workspace import ResolvedWorkspace, compute_workspace_id


async def _call(session: ClientSession, tool: str, args: dict) -> dict:
    res = await session.call_tool(tool, args)
    text = res.content[0].text
    payload = json.loads(text)
    if not payload.get("ok"):
        raise RuntimeError(f"Tool {tool} failed: {payload}")
    return payload["data"]


async def run_demo() -> None:
    with tempfile.TemporaryDirectory(prefix="sift_demo_") as tmp:
        root = Path(tmp)
        ws = root / "demo_repo"
        ws.mkdir()
        db_path = root / "sift.db"
        cfg_path = root / "config.json"

        def _params(agent: str) -> StdioServerParameters:
            return StdioServerParameters(
                command=sys.executable,
                args=[
                    "-m",
                    "sift.mcp_server",
                    "--agent",
                    agent,
                    "--workspace",
                    str(ws),
                    "--db",
                    str(db_path),
                    "--config",
                    str(cfg_path),
                ],
            )

        async with (
            stdio_client(_params("antigravity")) as (ag_r, ag_w),
            stdio_client(_params("claude")) as (cl_r, cl_w),
            stdio_client(_params("codex")) as (cx_r, cx_w),
        ):
            async with (
                ClientSession(ag_r, ag_w) as ag,
                ClientSession(cl_r, cl_w) as cl,
                ClientSession(cx_r, cx_w) as cx,
            ):
                await ag.initialize()
                await cl.initialize()
                await cx.initialize()

                # 1. Antigravity messages Claude
                sent = await _call(
                    ag,
                    "send_message",
                    {
                        "recipients": ["claude"],
                        "subject": "Cache invalidation design",
                        "body": "Proposed write-through LRU cache in cache.py; please check concurrency.",
                    },
                )
                msg_id = sent["message"]["id"]
                thread_id = sent["message"]["thread_id"]
                print(f"[antigravity -> claude] Sent {msg_id} in {thread_id}")

                # 2. Claude reads inbox & replies
                inbox = await _call(cl, "read_inbox", {"unread_only": True})
                print(f"[claude] Read {len(inbox['messages'])} message(s)")
                await _call(
                    cl,
                    "reply_to_message",
                    {
                        "message_id": msg_id,
                        "body": "Looks promising, requesting blind independent review from codex and claude.",
                    },
                )

                # 3. Blind independent review requested
                rev = await _call(
                    ag,
                    "request_review",
                    {
                        "title": "Review cache invalidation lock order",
                        "problem_statement": "Does acquiring lease before DB write risk deadlock?",
                        "reviewers": ["claude", "codex"],
                        "independent": True,
                        "thread_id": thread_id,
                    },
                )
                review_id = rev["review"]["id"]
                print(f"[antigravity] Opened blind review {review_id}")

                # 4. Codex submits & raises an objection
                await _call(
                    cx,
                    "submit_review",
                    {
                        "review_request_id": review_id,
                        "verdict": "request_changes",
                        "severity": "major",
                        "summary": "Potential lock-order inversion under concurrent invalidation.",
                        "evidence": ["cache.py:42 acquires mutex before SQLite write"],
                    },
                )
                obj = await _call(
                    cx,
                    "raise_objection",
                    {
                        "target_type": "review",
                        "target_id": review_id,
                        "summary": "Lock-order inversion risk",
                        "rationale": "Hold SQLite BEGIN IMMEDIATE only; drop in-memory lock before commit.",
                        "thread_id": thread_id,
                    },
                )
                print(f"[codex] Raised objection {obj['id']}")

                # 5. Claude responds with evidence and submits review -> reveals blind review
                await _call(
                    cl,
                    "respond_to_objection",
                    {
                        "objection_id": obj["id"],
                        "response": "Confirmed via stress test; switching to lock-free snapshot swap.",
                        "evidence": ["pytest tests/test_cache.py::test_lock_order"],
                    },
                )
                sub_cl = await _call(
                    cl,
                    "submit_review",
                    {
                        "review_request_id": review_id,
                        "verdict": "approve_with_comments",
                        "severity": "minor",
                        "summary": "Agree with codex; snapshot swap removes mutex contention.",
                    },
                )
                print(f"[claude] Submitted review; revealed_now={sub_cl['revealed_now']}")

                # 6. Antigravity escalates to human; human approves binding decision
                esc = await _call(
                    ag,
                    "escalate_to_human",
                    {
                        "title": "Approve lock-free snapshot cache design",
                        "summary": "Codex and Claude converged on snapshot swap; requesting binding approval.",
                        "thread_id": thread_id,
                    },
                )
                print(f"[antigravity] Escalated {esc['id']} to human admin")

                svc = SiftService(resolve_paths(db_override=db_path, config_override=cfg_path))
                rws = ResolvedWorkspace(compute_workspace_id(ws), ws, ws.name)
                dec = svc.record_decision(
                    ws=rws,
                    actor=svc.config.human_admin_id,
                    title="Use lock-free snapshot cache",
                    summary="Eliminate mutex around SQLite writes via copy-on-write snapshot.",
                    rationale="Avoids lock-order inversion raised by codex and confirmed by claude.",
                    approve_immediately=True,
                )
                print(f"[{svc.config.human_admin_id}] Approved binding decision {dec.id}")

                # 7. All three agents retrieve the approved decision
                for name, sess in (("antigravity", ag), ("claude", cl), ("codex", cx)):
                    got = await _call(sess, "get_decision", {"decision_id": dec.id})
                    assert got["decision_type"] == "human_approved_decision"
                    print(f"[{name}] Verified decision {got['id']} ({got['status']})")


if __name__ == "__main__":
    asyncio.run(run_demo())
