"""Real 3-process stdio MCP integration test demonstrating full IPC and restart persistence."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def _call_tool(session: ClientSession, name: str, args: dict) -> dict:
    res = await session.call_tool(name, args)
    payload = json.loads(res.content[0].text)
    return payload


@pytest.mark.asyncio
async def test_three_agent_multiprocess_ipc_and_restart_persistence(tmp_path: Path):
    ws = tmp_path / "shared_repo"
    ws.mkdir()
    db_path = tmp_path / "sift.db"
    cfg_path = tmp_path / "config.json"

    def _server_params(agent: str) -> StdioServerParameters:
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

    decision_id: str
    thread_id: str

    async with (
        stdio_client(_server_params("antigravity")) as (ag_r, ag_w),
        stdio_client(_server_params("claude")) as (cl_r, cl_w),
        stdio_client(_server_params("codex")) as (cx_r, cx_w),
    ):
        async with (
            ClientSession(ag_r, ag_w) as ag,
            ClientSession(cl_r, cl_w) as cl,
            ClientSession(cx_r, cx_w) as cx,
        ):
            await ag.initialize()
            await cl.initialize()
            await cx.initialize()

            # Verify 60 tools advertised over real MCP stdio
            listed = await ag.list_tools()
            assert len(listed.tools) == 60

            # 1. Antigravity messages Claude
            m1 = await _call_tool(
                ag,
                "send_message",
                {
                    "recipients": ["claude"],
                    "subject": "Queue lock ordering",
                    "body": "Proposed lock strategy in queue.py",
                },
            )
            assert m1["ok"] is True
            msg_id = m1["data"]["message"]["id"]
            thread_id = m1["data"]["message"]["thread_id"]

            # 2. Claude reads and replies
            inbox_cl = await _call_tool(cl, "read_inbox", {"unread_only": True})
            assert inbox_cl["ok"] is True
            assert len(inbox_cl["data"]["messages"]) == 1
            rep = await _call_tool(
                cl,
                "reply_to_message",
                {"message_id": msg_id, "body": "Requesting Codex review too."},
            )
            assert rep["ok"] is True

            # 3. Antigravity opens review request including Codex; Codex raises objection
            rev = await _call_tool(
                ag,
                "request_review",
                {
                    "title": "Queue lock review",
                    "problem_statement": "Check deadlock potential in queue.py",
                    "reviewers": ["claude", "codex"],
                    "independent": True,
                    "thread_id": thread_id,
                },
            )
            assert rev["ok"] is True
            review_id = rev["data"]["review"]["id"]

            inbox_cx = await _call_tool(cx, "read_inbox", {"unread_only": True})
            assert any(review_id in m["body"] for m in inbox_cx["data"]["messages"])

            obj = await _call_tool(
                cx,
                "raise_objection",
                {
                    "target_type": "review",
                    "target_id": review_id,
                    "summary": "Potential starvation under high contention",
                    "rationale": "FIFO ordering needed",
                    "evidence": ["queue.py:55"],
                    "thread_id": thread_id,
                },
            )
            assert obj["ok"] is True
            obj_id = obj["data"]["id"]

            # 4. Claude responds with evidence
            resp = await _call_tool(
                cl,
                "respond_to_objection",
                {
                    "objection_id": obj_id,
                    "response": "Added monotonic timestamp ordering to prevent starvation.",
                    "evidence": ["pytest tests/test_queue.py::test_fifo"],
                },
            )
            assert resp["ok"] is True
            assert len(resp["data"]["responses"]) == 1

            # 5. Antigravity escalates to human
            esc = await _call_tool(
                ag,
                "escalate_to_human",
                {
                    "title": "Approve FIFO queue ordering",
                    "summary": "Both peers agree on monotonic FIFO ordering; requesting human approval.",
                    "thread_id": thread_id,
                },
            )
            assert esc["ok"] is True

            # 6. Human records and approves binding decision via CLI
            cli_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "sift",
                    "--db",
                    str(db_path),
                    "--config",
                    str(cfg_path),
                    "--workspace",
                    str(ws),
                    "--json",
                    "decisions",
                    "record",
                    "--title",
                    "Enforce FIFO queue ordering",
                    "--summary",
                    "Order dispatch queue strictly by created_at ASC.",
                    "--rationale",
                    "Prevents starvation identified by Codex.",
                    "--approve",
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=20,
            )
            cli_payload = json.loads(cli_proc.stdout)
            assert cli_payload["ok"] is True
            decision_id = cli_payload["data"]["id"]
            assert cli_payload["data"]["decision_type"] == "human_approved_decision"

            # 7. All three agents retrieve the human-approved decision
            for sess in (ag, cl, cx):
                got = await _call_tool(sess, "get_decision", {"decision_id": decision_id})
                assert got["ok"] is True
                assert got["data"]["status"] == "approved"
                assert got["data"]["decision_type"] == "human_approved_decision"

    # 8. Restart fresh processes and verify zero data loss
    async with stdio_client(_server_params("codex")) as (cx2_r, cx2_w):
        async with ClientSession(cx2_r, cx2_w) as cx2:
            await cx2.initialize()
            got_after = await _call_tool(cx2, "get_decision", {"decision_id": decision_id})
            assert got_after["ok"] is True
            assert got_after["data"]["title"] == "Enforce FIFO queue ordering"
            thr_after = await _call_tool(cx2, "read_thread", {"thread_id": thread_id})
            assert thr_after["ok"] is True
            assert len(thr_after["data"]["messages"]) >= 3
