"""CLI, --json output, online backup/restore, Markdown export, client installers, and systemd unit tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sift.cli import app
from sift.errors import ErrorCode, SiftError
from sift.installers import (
    install_claude_code_hooks,
    install_client_config,
    install_systemd_unit,
    install_windows_worker_task,
    uninstall_client_config,
)
from sift.notifications import format_job_notification, send_desktop_notification

runner = CliRunner()


def test_backup_tamper_detection_and_atomic_restore(sift_env):
    svc = sift_env["service"]
    ws = sift_env["ws"]

    t1 = svc.create_task(ws=ws, actor="antigravity", title="Pre-backup task")
    backup_info = svc.db.backup(svc.paths.backups_dir, label="unit")
    backup_file = Path(backup_info["backup_path"])
    assert backup_file.exists()

    # Mutate DB after backup
    svc.create_task(ws=ws, actor="claude", title="Post-backup task")
    assert len(svc.list_tasks(ws)["tasks"]) == 2

    # Tampered manifest SHA must fail restore
    manifest_file = Path(backup_info["manifest_path"])
    orig_manifest = manifest_file.read_text(encoding="utf-8")
    tampered = json.loads(orig_manifest)
    tampered["sha256"] = "0" * 64
    manifest_file.write_text(json.dumps(tampered), encoding="utf-8")

    with pytest.raises(SiftError) as sha_err:
        svc.db.restore(backup_file, verify_manifest=True)
    assert sha_err.value.code == ErrorCode.VALIDATION_ERROR

    # Restore valid manifest -> atomic restore reverts DB cleanly to pre-backup state
    manifest_file.write_text(orig_manifest, encoding="utf-8")
    res = svc.db.restore(backup_file, verify_manifest=True)
    assert res["health"]["ok"] is True
    tasks_after = svc.list_tasks(ws)["tasks"]
    assert [t.id for t in tasks_after] == [t1.id]


def test_client_installers_preserve_existing_configs_and_systemd_unit(sift_env):
    home: Path = sift_env["home_dir"]
    paths = sift_env["paths"]

    # Pre-populate existing MCP servers/settings across all 3 clients
    ag_cfg = home / ".gemini" / "config" / "mcp_config.json"
    ag_cfg.parent.mkdir(parents=True)
    ag_cfg.write_text(
        json.dumps({"mcpServers": {"existing-tool": {"command": "foo", "args": []}}}),
        encoding="utf-8",
    )
    cc_cfg = home / ".claude.json"
    cc_cfg.write_text(
        json.dumps({"userId": "keep-me", "mcpServers": {"other": {"command": "bar"}}}),
        encoding="utf-8",
    )
    cx_cfg = home / ".codex" / "config.toml"
    cx_cfg.parent.mkdir(parents=True)
    cx_cfg.write_text('model = "gpt-6.3-astra"\n\n[mcp_servers.other]\ncommand = "baz"\n', encoding="utf-8")

    # Dry-run makes zero changes
    for client in ("antigravity", "claude", "claude-desktop", "codex"):
        dr = install_client_config(client, apply=False, mcp_bin="/usr/local/bin/sift-mcp", home_dir=home)
        assert dr["dry_run"] is True
        assert dr["applied"] is False

    # Apply installs idempotently with backups and preserves all existing keys
    for client in ("antigravity", "claude", "claude-desktop", "codex"):
        r1 = install_client_config(client, apply=True, mcp_bin="/usr/local/bin/sift-mcp", home_dir=home)
        assert r1["applied"] is True
        if client != "claude-desktop":
            assert r1["backup_path"] is not None
            assert Path(r1["backup_path"]).exists()
        # Second apply is a no-op
        r2 = install_client_config(client, apply=True, mcp_bin="/usr/local/bin/sift-mcp", home_dir=home)
        assert r2["already_configured"] is True
        assert r2["applied"] is False

    ag_after = json.loads(ag_cfg.read_text(encoding="utf-8"))
    assert "existing-tool" in ag_after["mcpServers"]
    assert "sift" in ag_after["mcpServers"]
    assert "--multi-workspace" in ag_after["mcpServers"]["sift"]["args"]

    cc_after = json.loads(cc_cfg.read_text(encoding="utf-8"))
    assert cc_after["userId"] == "keep-me"
    assert "other" in cc_after["mcpServers"]
    assert "sift" in cc_after["mcpServers"]

    cx_after = cx_cfg.read_text(encoding="utf-8")
    assert 'model = "gpt-6.3-astra"' in cx_after
    assert "[mcp_servers.other]" in cx_after
    assert "[mcp_servers.sift]" in cx_after
    assert 'default_tools_approval_mode = "approve"' in cx_after

    # Regression check: updating an existing [mcp_servers.sift] with Windows backslashes stays valid TOML
    import tomllib

    win_bin = r"C:\Users\test\.local\bin\sift-mcp.exe"
    install_client_config("codex", apply=True, mcp_bin=win_bin, home_dir=home)
    parsed_toml = tomllib.loads(cx_cfg.read_text(encoding="utf-8"))
    assert parsed_toml["mcp_servers"]["sift"]["command"] == win_bin
    assert parsed_toml["mcp_servers"]["sift"]["default_tools_approval_mode"] == "approve"

    # Uninstall removes only sift and leaves existing servers intact
    for client in ("antigravity", "claude", "codex"):
        ur = uninstall_client_config(client, apply=True, home_dir=home)
        assert ur["removed"] is True

    assert "existing-tool" in json.loads(ag_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert "sift" not in json.loads(ag_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert "[mcp_servers.other]" in cx_cfg.read_text(encoding="utf-8")
    assert "[mcp_servers.sift]" not in cx_cfg.read_text(encoding="utf-8")

    # Systemd unit places top-level --db BEFORE `worker start --foreground`
    unit = install_systemd_unit(paths, apply=False, sift_bin="/usr/local/bin/sift", home_dir=home)
    content = unit["content"]
    assert '--db "' in content
    assert content.index("--db") < content.index("worker start --foreground")
    assert "Restart=on-failure" in content
    assert "UMask=0077" in content
    assert "NoNewPrivileges=true" in content
    assert "PrivateTmp=true" in content

    # Windows Task Scheduler launcher dry-run places --db before `worker start --foreground`
    wt = install_windows_worker_task(paths, apply=False, sift_bin=r"C:\Users\test\.local\bin\sift.exe")
    assert wt["dry_run"] is True
    assert wt["content"].index("--db") < wt["content"].index("worker start --foreground")


def test_cli_json_commands_and_export(sift_env):
    paths = sift_env["paths"]
    ws_dir = sift_env["ws_dir"]
    base = [
        "--db",
        str(paths.db_path),
        "--config",
        str(paths.config_path),
        "--workspace",
        str(ws_dir),
        "--json",
    ]

    r_doc = runner.invoke(app, [*base, "doctor"])
    assert r_doc.exit_code == 0, r_doc.output
    doc_data = json.loads(r_doc.output)
    assert doc_data["ok"] is True
    assert doc_data["data"]["database"]["ok"] is True

    r_task = runner.invoke(app, [*base, "tasks", "create", "CLI created task", "--priority", "high"])
    assert r_task.exit_code == 0, r_task.output
    assert json.loads(r_task.output)["data"]["title"] == "CLI created task"

    r_dec = runner.invoke(
        app,
        [
            *base,
            "decisions",
            "record",
            "--title",
            "CLI Decision",
            "--summary",
            "Summary",
            "--rationale",
            "Rationale",
            "--approve",
        ],
    )
    assert r_dec.exit_code == 0, r_dec.output
    assert json.loads(r_dec.output)["data"]["decision_type"] == "human_approved_decision"

    r_exp = runner.invoke(app, [*base, "export"])
    assert r_exp.exit_code == 0, r_exp.output
    md = json.loads(r_exp.output)["data"]["markdown"]
    assert "CLI Decision" in md


def test_inbox_brief_claude_hooks_and_notifications(sift_env):
    svc = sift_env["service"]
    ws = sift_env["ws"]
    paths = sift_env["paths"]
    home = sift_env["home_dir"]

    # Notifications suppressed by autouse SIFT_DISABLE_NOTIFICATIONS=1
    assert send_desktop_notification("Test", "Body") is False

    # Empty inbox-brief prints nothing when --quiet-if-empty
    base = [
        "--db",
        str(paths.db_path),
        "--config",
        str(paths.config_path),
        "--workspace",
        str(ws.workspace_path),
    ]
    r_empty = runner.invoke(app, [*base, "inbox-brief", "--agent", "claude", "--quiet-if-empty"])
    assert r_empty.exit_code == 0
    assert r_empty.output.strip() == ""

    # After a message arrives, inbox-brief prints concise notification
    svc.send_message(ws=ws, sender="antigravity", recipients=["claude"], subject="Diff ready", body="Check branch")
    r_nonempty = runner.invoke(app, [*base, "inbox-brief", "--agent", "claude", "--quiet-if-empty"])
    assert r_nonempty.exit_code == 0
    assert "1 unacknowledged message(s)" in r_nonempty.output
    assert "Diff ready" in r_nonempty.output

    # Claude Code hook installer preserves existing settings & other hooks, and uninstalls cleanly
    settings_path = home / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps(
            {
                "agentPushNotifEnabled": True,
                "hooks": {
                    "SessionStart": [
                        {"matcher": "", "hooks": [{"type": "command", "command": "echo existing"}]}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    dr = install_claude_code_hooks(apply=False, sift_bin="/usr/local/bin/sift", home_dir=home)
    assert dr["dry_run"] is True
    assert dr["applied"] is False

    r1 = install_claude_code_hooks(apply=True, sift_bin="/usr/local/bin/sift", home_dir=home)
    assert r1["applied"] is True
    assert r1["backup_path"] is not None

    # Idempotent second apply
    r2 = install_claude_code_hooks(apply=True, sift_bin="/usr/local/bin/sift", home_dir=home)
    assert r2["already_matching"] is True
    assert r2["applied"] is False

    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved["agentPushNotifEnabled"] is True
    assert len(saved["hooks"]["SessionStart"]) == 2
    assert len(saved["hooks"]["UserPromptSubmit"]) == 1

    # Remove leaves existing hook intact
    rem = install_claude_code_hooks(apply=True, remove=True, sift_bin="/usr/local/bin/sift", home_dir=home)
    assert rem["applied"] is True
    after_rem = json.loads(settings_path.read_text(encoding="utf-8"))
    assert len(after_rem["hooks"]["SessionStart"]) == 1
    assert "UserPromptSubmit" not in after_rem["hooks"]

    # Job notification formatting smoke check
    cfg = svc.reload_config()
    cfg.worker.enabled = True
    cfg.worker.allowed_agents = ["claude"]
    cfg.worker.allowed_workspaces = [str(ws.workspace_path)]
    from sift.config import save_config

    save_config(cfg, paths.config_path)
    job = svc.dispatch_agent(ws=ws, actor="antigravity", target_agent="claude", job_type="read_only_review", prompt="check")
    title, body = format_job_notification(job)
    assert "claude" in title and job.id in body


def test_windowless_subprocess_and_windows_worker_task(sift_env):
    import os
    import subprocess

    from sift.subprocess_utils import hidden_subprocess_kwargs, resolve_windowless_python

    paths = sift_env["paths"]
    kwargs = hidden_subprocess_kwargs(new_process_group=True)
    if os.name == "nt":
        flags = kwargs.get("creationflags", 0)
        assert flags & subprocess.CREATE_NO_WINDOW
        assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
        # DETACHED_PROCESS must never be combined with CREATE_NO_WINDOW
        assert not (flags & subprocess.DETACHED_PROCESS)
        si = kwargs.get("startupinfo")
        assert si is not None
        assert si.dwFlags & subprocess.STARTF_USESHOWWINDOW
        assert si.wShowWindow == subprocess.SW_HIDE
    else:
        assert kwargs == {}

    # Default dry-run never launches powershell.exe directly (uses pythonw.exe or wscript.exe fallback)
    wt_default = install_windows_worker_task(paths, apply=False)
    assert wt_default["windowless"] is True
    assert "powershell" not in wt_default["launcher_execute"].lower()
    if os.name == "nt":
        pyw = resolve_windowless_python()
        if pyw.lower().endswith("pythonw.exe"):
            assert wt_default["launcher_execute"].lower().endswith("pythonw.exe")
            assert "-m sift" in wt_default["launcher_arguments"]
            assert wt_default["launcher_arguments"].index("--db") < wt_default["launcher_arguments"].index(
                "worker start --foreground"
            )

    # Explicit custom sift_bin falls back to hidden wscript.exe launcher instead of powershell.exe
    wt_custom = install_windows_worker_task(paths, apply=False, sift_bin=r"C:\Users\test\.local\bin\sift.exe")
    assert wt_custom["windowless"] is True
    assert wt_custom["launcher_execute"].lower() == "wscript.exe"
    assert "//B //Nologo" in wt_custom["launcher_arguments"]


def test_resolve_paths_preserves_state_dir_for_default_db_override(tmp_path, monkeypatch):
    from sift.paths import resolve_paths

    for var in ("SIFT_DATA_DIR", "SIFT_CONFIG_DIR", "SIFT_STATE_DIR", "SIFT_DB", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(var, raising=False)

    base_paths = resolve_paths()
    same_db_paths = resolve_paths(db_override=base_paths.db_path)
    assert same_db_paths.db_path == base_paths.db_path
    assert same_db_paths.data_dir == base_paths.data_dir
    assert same_db_paths.state_dir == base_paths.state_dir
    assert same_db_paths.worker_pid_path == base_paths.worker_pid_path
    assert same_db_paths.sync_state_path == base_paths.sync_state_path

    # Explicit non-default DB still isolates data_dir and state_dir alongside the custom DB
    custom_db = tmp_path / "isolated" / "sift.db"
    custom_paths = resolve_paths(db_override=custom_db)
    assert custom_paths.db_path == custom_db.resolve()
    assert custom_paths.data_dir == custom_db.parent.resolve()
    assert custom_paths.state_dir == custom_db.parent.resolve()


def test_opencode_client_installer_v2_schema_and_participant_upgrade(sift_env):
    from sift.config import ParticipantConfig, load_config, save_config
    from sift.installers import inspect_client_configs

    home: Path = sift_env["home_dir"]
    paths = sift_env["paths"]

    # Fresh default config includes opencode out of the box
    fresh_cfg = load_config(paths.config_path)
    assert fresh_cfg.get_participant("opencode") is not None
    assert fresh_cfg.assert_mcp_agent_allowed("opencode").id == "opencode"

    # Simulate an older pre-OpenCode config.json lacking the opencode participant
    fresh_cfg.participants = [p for p in fresh_cfg.participants if p.id != "opencode"]
    save_config(fresh_cfg, paths.config_path)
    assert load_config(paths.config_path).get_participant("opencode") is None

    # Pre-populate OpenCode config with unrelated keys, another MCP server, and a legacy V1 mcp.sift entry
    oc_cfg = home / ".config" / "opencode" / "opencode.json"
    oc_cfg.parent.mkdir(parents=True)
    oc_cfg.write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "model": "anthropic/claude-sonnet-4-5",
                "mcp": {
                    "sift": {"type": "local", "command": ["old-sift-mcp"]},
                    "servers": {
                        "context7": {"type": "remote", "url": "https://mcp.context7.com/mcp"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    # Dry-run leaves both opencode.json and config.json untouched
    dr = install_client_config(
        "opencode",
        apply=False,
        mcp_bin="/usr/local/bin/sift-mcp",
        home_dir=home,
        config_path=paths.config_path,
    )
    assert dr["dry_run"] is True
    assert dr["applied"] is False
    assert dr["participant"]["would_register"] is True
    assert load_config(paths.config_path).get_participant("opencode") is None

    # Apply writes native V2 mcp.servers.sift, cleans legacy mcp.sift, preserves siblings, and registers participant
    r1 = install_client_config(
        "opencode",
        apply=True,
        mcp_bin="/usr/local/bin/sift-mcp",
        home_dir=home,
        config_path=paths.config_path,
    )
    assert r1["applied"] is True
    assert r1["backup_path"] is not None and Path(r1["backup_path"]).exists()
    assert r1["participant"]["registered"] is True
    assert r1["participant"]["backup_path"] is not None and Path(r1["participant"]["backup_path"]).exists()

    saved_oc = json.loads(oc_cfg.read_text(encoding="utf-8"))
    assert saved_oc["model"] == "anthropic/claude-sonnet-4-5"
    assert "sift" not in saved_oc["mcp"]
    assert "context7" in saved_oc["mcp"]["servers"]
    assert saved_oc["mcp"]["servers"]["sift"]["type"] == "local"
    assert saved_oc["mcp"]["servers"]["sift"]["command"][:3] == [
        "/usr/local/bin/sift-mcp",
        "--agent",
        "opencode",
    ]
    assert "--multi-workspace" in saved_oc["mcp"]["servers"]["sift"]["command"]

    upgraded_cfg = load_config(paths.config_path)
    oc_part = upgraded_cfg.get_participant("opencode")
    assert isinstance(oc_part, ParticipantConfig)
    assert oc_part.role == "agent" and oc_part.allow_mcp is True and oc_part.provider is None

    # Inspect detects opencode as configured
    inspected = inspect_client_configs(home_dir=home)
    assert inspected["opencode"]["sift_configured"] is True

    # Idempotent second apply is a no-op
    r2 = install_client_config(
        "opencode",
        apply=True,
        mcp_bin="/usr/local/bin/sift-mcp",
        home_dir=home,
        config_path=paths.config_path,
    )
    assert r2["already_configured"] is True
    assert r2["applied"] is False
    assert r2["participant"]["already_registered"] is True

    # Uninstall removes only sift and leaves context7 and top-level config intact
    ur = uninstall_client_config("opencode", apply=True, home_dir=home)
    assert ur["removed"] is True
    after_un = json.loads(oc_cfg.read_text(encoding="utf-8"))
    assert after_un["model"] == "anthropic/claude-sonnet-4-5"
    assert "context7" in after_un["mcp"]["servers"]
    assert "sift" not in after_un["mcp"]["servers"]
    assert inspect_client_configs(home_dir=home)["opencode"]["sift_configured"] is False
