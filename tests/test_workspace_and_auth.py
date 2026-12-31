"""Workspace isolation, multi-workspace containment, MCP roots/list, and human-admin rejection tests."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from sift.config import load_config
from sift.errors import ErrorCode, SiftError
from sift.mcp_server import create_mcp_server
from sift.workspace import WorkspaceResolver


def test_pinned_workspace_isolation(tmp_path: Path):
    ws_a = tmp_path / "repo_a"
    ws_b = tmp_path / "repo_b"
    ws_a.mkdir()
    ws_b.mkdir()

    resolver = WorkspaceResolver(default_workspace=ws_a, multi_workspace=False)
    resolved = resolver.resolve(requested_workspace=str(ws_a))
    assert resolved.workspace_path == ws_a.resolve()

    with pytest.raises(SiftError) as exc_info:
        resolver.resolve(requested_workspace=str(ws_b))
    assert exc_info.value.code == ErrorCode.WORKSPACE_ISOLATION_ERROR


def test_multi_workspace_containment_and_roots(tmp_path: Path):
    base = tmp_path / "repos"
    repo1 = base / "proj1"
    repo2 = base / "proj2"
    outside = tmp_path / "outside"
    repo1.mkdir(parents=True)
    repo2.mkdir(parents=True)
    outside.mkdir(parents=True)

    resolver = WorkspaceResolver(
        default_workspace=base,
        multi_workspace=True,
        workspace_base=base,
    )

    # Explicit workspace inside base succeeds
    r1 = resolver.resolve(requested_workspace=str(repo1))
    assert r1.workspace_path == repo1.resolve()

    # MCP roots/list resolution succeeds when explicit workspace omitted
    uri2 = repo2.resolve().as_uri()
    r2 = resolver.resolve(requested_workspace=None, mcp_roots=[uri2])
    assert r2.workspace_path == repo2.resolve()
    assert r1.workspace_id != r2.workspace_id

    # Workspace outside base is rejected
    with pytest.raises(SiftError) as exc_info:
        resolver.resolve(requested_workspace=str(outside))
    assert exc_info.value.code == ErrorCode.WORKSPACE_ISOLATION_ERROR

    # Root URI outside base is also rejected
    with pytest.raises(SiftError) as exc_root:
        resolver.resolve(requested_workspace=None, mcp_roots=[outside.resolve().as_uri()])
    assert exc_root.value.code == ErrorCode.WORKSPACE_ISOLATION_ERROR


@pytest.mark.asyncio
async def test_multi_workspace_mcp_tool_roots_and_db_isolation(tmp_path: Path):
    base = tmp_path / "repos"
    repo1 = base / "alpha"
    repo2 = base / "beta"
    repo1.mkdir(parents=True)
    repo2.mkdir(parents=True)
    db_path = tmp_path / "sift.db"
    cfg_path = tmp_path / "config.json"

    mcp, _svc, _resolver = create_mcp_server(
        agent_id="antigravity",
        workspace=base,
        multi_workspace=True,
        workspace_base=base,
        db_path=db_path,
        config_path=cfg_path,
        home_dir=tmp_path / "home",
    )

    # Verify all 52 tools are registered
    tools = await mcp.list_tools()
    assert len(tools) == 52

    # Mock Context with roots/list pointing to repo2
    async def _list_roots():
        return SimpleNamespace(roots=[SimpleNamespace(uri=repo2.resolve().as_uri())])

    fake_ctx = SimpleNamespace(session=SimpleNamespace(list_roots=_list_roots))

    # Create a task in repo1 explicitly, and another in repo2 via roots/list
    raw1 = await mcp.call_tool(
        "create_task", {"title": "Alpha task", "workspace": str(repo1)}, context=fake_ctx
    )
    res1 = json.loads(raw1.content[0].text)
    assert res1["ok"] is True

    raw2 = await mcp.call_tool(
        "create_task", {"title": "Beta task via roots"}, context=fake_ctx
    )
    res2 = json.loads(raw2.content[0].text)
    assert res2["ok"] is True

    raw_l1 = await mcp.call_tool("list_tasks", {"workspace": str(repo1)}, context=fake_ctx)
    raw_l2 = await mcp.call_tool("list_tasks", {"workspace": str(repo2)}, context=fake_ctx)
    list1 = json.loads(raw_l1.content[0].text)
    list2 = json.loads(raw_l2.content[0].text)
    assert [t["title"] for t in list1["data"]["tasks"]] == ["Alpha task"]
    assert [t["title"] for t in list2["data"]["tasks"]] == ["Beta task via roots"]


def test_human_admin_impersonation_rejected_even_if_config_tampered(tmp_path: Path):
    ws = tmp_path / "repo"
    ws.mkdir()
    db_path = tmp_path / "sift.db"
    cfg_path = tmp_path / "config.json"

    cfg = load_config(cfg_path, create_if_missing=True)
    admin_id = cfg.human_admin_id

    # Tamper with config.json to set allow_mcp=True on human_admin
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    for p in raw["participants"]:
        if p["id"] == admin_id:
            p["allow_mcp"] = True
            p["role"] = "agent"  # Even trying to downgrade role!
    cfg_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    # Direct server creation rejects with AUTHORIZATION_ERROR
    with pytest.raises(SiftError) as exc_info:
        create_mcp_server(
            agent_id=admin_id,
            workspace=ws,
            db_path=db_path,
            config_path=cfg_path,
            home_dir=tmp_path / "home",
        )
    assert exc_info.value.code == ErrorCode.AUTHORIZATION_ERROR

    # Subprocess invocation exits non-zero with ZERO bytes on stdout
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "sift.mcp_server",
            "--agent",
            admin_id,
            "--workspace",
            str(ws),
            "--db",
            str(db_path),
            "--config",
            str(cfg_path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode != 0
    assert proc.stdout == ""
    assert "AUTHORIZATION_ERROR" in proc.stderr
