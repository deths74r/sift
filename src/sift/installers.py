"""Idempotent MCP client installers/uninstallers and systemd --user unit generator."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sift.config import ParticipantConfig, ensure_participant_registered
from sift.errors import ErrorCode, SiftError
from sift.paths import SiftPaths, atomic_write_text, ensure_private_dir, set_private_file_permissions
from sift.subprocess_utils import hidden_subprocess_kwargs, resolve_windowless_python

SUPPORTED_CLIENTS = ("antigravity", "claude", "claude-desktop", "codex", "opencode")


def resolve_sift_mcp_executable() -> str:
    found = shutil.which("sift-mcp")
    if found:
        return str(Path(found).resolve())
    return "sift-mcp"


def resolve_sift_executable() -> str:
    found = shutil.which("sift")
    if found:
        return str(Path(found).resolve())
    return "sift"


def _backup_file(path: Path) -> Path | None:
    if not path.exists():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.sift-backup.{stamp}")
    shutil.copy2(path, backup)
    set_private_file_permissions(backup)
    return backup


def _toml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _build_codex_toml_block(command: str, args: list[str]) -> str:
    args_str = ", ".join(_toml_quote(a) for a in args)
    return (
        "[mcp_servers.sift]\n"
        f"command = {_toml_quote(command)}\n"
        f"args = [{args_str}]\n"
        'default_tools_approval_mode = "approve"\n'
    )


def _upsert_codex_toml_section(content: str, block: str) -> str:
    """Replace existing [mcp_servers.sift] section or append cleanly, preserving all other content."""
    pattern = re.compile(
        r"(?ms)^\[mcp_servers\.sift\]\s*\n.*?(?=^\[|\Z)"
    )
    if pattern.search(content):
        # Use lambda replacement so backslashes in Windows paths are never unescaped by re.sub
        updated = pattern.sub(lambda _m: block + "\n", content, count=1)
        return updated.rstrip() + "\n"
    base = content.rstrip()
    if not base:
        return block
    return base + "\n\n" + block


def _remove_codex_toml_section(content: str) -> tuple[str, bool]:
    pattern = re.compile(
        r"(?ms)\n?^\[mcp_servers\.sift\]\s*\n.*?(?=^\[|\Z)"
    )
    if not pattern.search(content):
        return content, False
    updated = pattern.sub("\n", content).strip()
    return (updated + "\n" if updated else ""), True


def _detect_claude_desktop_config_path(home: Path) -> Path:
    if os.name == "nt":
        # Prefer installed Windows Store / MSIX Claude package path if present
        local_app = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        packages_dir = local_app / "Packages"
        if packages_dir.exists():
            msix_matches = sorted(packages_dir.glob("Claude_*"))
            for pkg in msix_matches:
                roaming_claude = pkg / "LocalCache" / "Roaming" / "Claude"
                if roaming_claude.exists():
                    return roaming_claude / "claude_desktop_config.json"
        roaming = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
        return roaming / "Claude" / "claude_desktop_config.json"
    if os.uname().sysname == "Darwin":  # type: ignore[attr-defined]
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    return home / ".config" / "Claude" / "claude_desktop_config.json"


def _detect_opencode_config_path(home: Path) -> Path:
    if os.name != "nt":
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg:
            return Path(xdg).expanduser().resolve() / "opencode" / "opencode.json"
    return home / ".config" / "opencode" / "opencode.json"


def client_config_path(client: str, home_dir: Path | None = None) -> Path:
    home = (home_dir or Path.home()).expanduser().resolve()
    if client == "antigravity":
        return home / ".gemini" / "config" / "mcp_config.json"
    if client == "claude":
        return home / ".claude.json"
    if client == "claude-desktop":
        if home_dir is not None:
            # Deterministic path when home_dir is explicitly injected in tests
            return home / ".config" / "Claude" / "claude_desktop_config.json"
        return _detect_claude_desktop_config_path(home)
    if client == "codex":
        return home / ".codex" / "config.toml"
    if client == "opencode":
        if home_dir is not None:
            # Deterministic path when home_dir is explicitly injected in tests
            return home / ".config" / "opencode" / "opencode.json"
        return _detect_opencode_config_path(home)
    raise SiftError(ErrorCode.VALIDATION_ERROR, f"Unknown client '{client}'.")


def build_client_entry(
    client: str,
    mcp_bin: str | None = None,
    workspace_base: Path | None = None,
    db_path: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    exe = mcp_bin or resolve_sift_mcp_executable()
    home = (home_dir or Path.home()).expanduser().resolve()
    ws_base = (workspace_base or home).expanduser().resolve()

    if client == "antigravity":
        args = [
            "--agent",
            "antigravity",
            "--multi-workspace",
            "--workspace-base",
            str(ws_base),
        ]
    elif client == "claude":
        args = ["--agent", "claude"]
    elif client == "claude-desktop":
        args = [
            "--agent",
            "claude",
            "--multi-workspace",
            "--workspace-base",
            str(ws_base),
        ]
    elif client == "codex":
        args = ["--agent", "codex"]
    elif client == "opencode":
        args = [
            "--agent",
            "opencode",
            "--multi-workspace",
            "--workspace-base",
            str(ws_base),
        ]
        if db_path is not None:
            args.extend(["--db", str(db_path.expanduser().resolve())])
        return {"type": "local", "command": [exe, *args]}
    else:
        raise SiftError(ErrorCode.VALIDATION_ERROR, f"Unknown client '{client}'.")

    if db_path is not None:
        args.extend(["--db", str(db_path.expanduser().resolve())])

    return {"command": exe, "args": args}


def install_client_config(
    client: str,
    apply: bool = False,
    mcp_bin: str | None = None,
    workspace_base: Path | None = None,
    db_path: Path | None = None,
    home_dir: Path | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Idempotently install Sift MCP server into a client's config file (dry-run by default)."""
    if client not in SUPPORTED_CLIENTS:
        raise SiftError(ErrorCode.VALIDATION_ERROR, f"Unsupported client '{client}'.")

    cfg_path = client_config_path(client, home_dir=home_dir)
    entry = build_client_entry(
        client=client,
        mcp_bin=mcp_bin,
        workspace_base=workspace_base,
        db_path=db_path,
        home_dir=home_dir,
    )

    if client in ("antigravity", "claude", "claude-desktop"):
        existing_data: dict[str, Any] = {}
        if cfg_path.exists():
            raw_text = cfg_path.read_text(encoding="utf-8").strip()
            if raw_text:
                try:
                    existing_data = json.loads(raw_text)
                except json.JSONDecodeError as exc:
                    raise SiftError(
                        ErrorCode.VALIDATION_ERROR,
                        f"Existing config {cfg_path} is not valid JSON: {exc}",
                    ) from exc
        if not isinstance(existing_data, dict):
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Existing config {cfg_path} root must be a JSON object.",
            )

        mcp_servers = dict(existing_data.get("mcpServers") or {})
        already_matching = mcp_servers.get("sift") == entry
        mcp_servers["sift"] = entry
        new_data = dict(existing_data)
        new_data["mcpServers"] = mcp_servers
        rendered = json.dumps(new_data, indent=2) + "\n"

        backup_path = None
        if apply and not already_matching:
            ensure_private_dir(cfg_path.parent)
            backup_path = _backup_file(cfg_path)
            atomic_write_text(cfg_path, rendered)

        return {
            "client": client,
            "config_path": str(cfg_path),
            "applied": bool(apply and not already_matching),
            "dry_run": not apply,
            "already_configured": already_matching,
            "backup_path": str(backup_path) if backup_path else None,
            "entry": entry,
        }

    if client == "opencode":
        existing_data = {}
        if cfg_path.exists():
            raw_text = cfg_path.read_text(encoding="utf-8").strip()
            if raw_text:
                try:
                    existing_data = json.loads(raw_text)
                except json.JSONDecodeError as exc:
                    raise SiftError(
                        ErrorCode.VALIDATION_ERROR,
                        f"Existing config {cfg_path} is not valid JSON: {exc}",
                    ) from exc
        if not isinstance(existing_data, dict):
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Existing config {cfg_path} root must be a JSON object.",
            )

        raw_mcp = existing_data.get("mcp")
        if raw_mcp is not None and not isinstance(raw_mcp, dict):
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Existing config {cfg_path} key 'mcp' must be a JSON object.",
            )
        mcp_root = dict(raw_mcp or {})
        raw_servers = mcp_root.get("servers")
        if raw_servers is not None and not isinstance(raw_servers, dict):
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Existing config {cfg_path} key 'mcp.servers' must be a JSON object.",
            )
        servers = dict(raw_servers or {})
        had_legacy_v1 = isinstance(mcp_root.get("sift"), dict)
        already_matching = servers.get("sift") == entry and not had_legacy_v1
        servers["sift"] = entry
        if had_legacy_v1:
            mcp_root.pop("sift", None)
        mcp_root["servers"] = servers
        new_data = dict(existing_data)
        new_data["mcp"] = mcp_root
        rendered = json.dumps(new_data, indent=2) + "\n"

        backup_path = None
        if apply and not already_matching:
            ensure_private_dir(cfg_path.parent)
            backup_path = _backup_file(cfg_path)
            atomic_write_text(cfg_path, rendered)

        participant_info = None
        if config_path is not None:
            participant_info = ensure_participant_registered(
                config_path,
                ParticipantConfig(
                    id="opencode",
                    display_name="OpenCode CLI / Desktop",
                    role="agent",
                    provider=None,
                    allow_mcp=True,
                ),
                apply=apply,
            )

        return {
            "client": client,
            "config_path": str(cfg_path),
            "applied": bool(apply and not already_matching),
            "dry_run": not apply,
            "already_configured": already_matching,
            "backup_path": str(backup_path) if backup_path else None,
            "entry": entry,
            "participant": participant_info,
        }

    # Codex TOML
    existing_text = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    block = _build_codex_toml_block(entry["command"], entry["args"])
    new_text = _upsert_codex_toml_section(existing_text, block)
    already_matching = new_text == existing_text

    backup_path = None
    if apply and not already_matching:
        ensure_private_dir(cfg_path.parent)
        backup_path = _backup_file(cfg_path)
        atomic_write_text(cfg_path, new_text)

    return {
        "client": client,
        "config_path": str(cfg_path),
        "applied": bool(apply and not already_matching),
        "dry_run": not apply,
        "already_configured": already_matching,
        "backup_path": str(backup_path) if backup_path else None,
        "entry": entry,
        "toml_block": block,
    }


def uninstall_client_config(
    client: str,
    apply: bool = False,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    if client not in SUPPORTED_CLIENTS:
        raise SiftError(ErrorCode.VALIDATION_ERROR, f"Unsupported client '{client}'.")

    cfg_path = client_config_path(client, home_dir=home_dir)
    if not cfg_path.exists():
        return {
            "client": client,
            "config_path": str(cfg_path),
            "removed": False,
            "dry_run": not apply,
            "reason": "config_not_found",
        }

    if client in ("antigravity", "claude", "claude-desktop"):
        raw_text = cfg_path.read_text(encoding="utf-8").strip()
        data = json.loads(raw_text) if raw_text else {}
        servers = dict(data.get("mcpServers") or {})
        if "sift" not in servers:
            return {
                "client": client,
                "config_path": str(cfg_path),
                "removed": False,
                "dry_run": not apply,
                "reason": "sift_not_configured",
            }
        del servers["sift"]
        data["mcpServers"] = servers
        backup_path = None
        if apply:
            backup_path = _backup_file(cfg_path)
            atomic_write_text(cfg_path, json.dumps(data, indent=2) + "\n")
        return {
            "client": client,
            "config_path": str(cfg_path),
            "removed": bool(apply),
            "would_remove": True,
            "dry_run": not apply,
            "backup_path": str(backup_path) if backup_path else None,
        }

    if client == "opencode":
        raw_text = cfg_path.read_text(encoding="utf-8").strip()
        data = json.loads(raw_text) if raw_text else {}
        mcp_root = dict(data.get("mcp") or {}) if isinstance(data.get("mcp"), dict) else {}
        servers = dict(mcp_root.get("servers") or {}) if isinstance(mcp_root.get("servers"), dict) else {}
        found_v2 = "sift" in servers
        found_v1 = isinstance(mcp_root.get("sift"), dict)
        if not found_v2 and not found_v1:
            return {
                "client": client,
                "config_path": str(cfg_path),
                "removed": False,
                "dry_run": not apply,
                "reason": "sift_not_configured",
            }
        if found_v2:
            del servers["sift"]
            mcp_root["servers"] = servers
        if found_v1:
            del mcp_root["sift"]
        data["mcp"] = mcp_root
        backup_path = None
        if apply:
            backup_path = _backup_file(cfg_path)
            atomic_write_text(cfg_path, json.dumps(data, indent=2) + "\n")
        return {
            "client": client,
            "config_path": str(cfg_path),
            "removed": bool(apply),
            "would_remove": True,
            "dry_run": not apply,
            "backup_path": str(backup_path) if backup_path else None,
        }

    existing_text = cfg_path.read_text(encoding="utf-8")
    new_text, found = _remove_codex_toml_section(existing_text)
    backup_path = None
    if apply and found:
        backup_path = _backup_file(cfg_path)
        atomic_write_text(cfg_path, new_text)
    return {
        "client": client,
        "config_path": str(cfg_path),
        "removed": bool(apply and found),
        "would_remove": found,
        "dry_run": not apply,
        "backup_path": str(backup_path) if backup_path else None,
    }


def inspect_client_configs(home_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    status: dict[str, dict[str, Any]] = {}
    for client in SUPPORTED_CLIENTS:
        cfg_path = client_config_path(client, home_dir=home_dir)
        configured = False
        exists = cfg_path.exists()
        if exists:
            try:
                text = cfg_path.read_text(encoding="utf-8")
                if client in ("antigravity", "claude", "claude-desktop"):
                    data = json.loads(text) if text.strip() else {}
                    configured = isinstance(data, dict) and "sift" in (data.get("mcpServers") or {})
                elif client == "opencode":
                    data = json.loads(text) if text.strip() else {}
                    mcp_root = data.get("mcp") if isinstance(data, dict) else None
                    servers = mcp_root.get("servers") if isinstance(mcp_root, dict) else None
                    configured = (
                        (isinstance(servers, dict) and "sift" in servers)
                        or (isinstance(mcp_root, dict) and isinstance(mcp_root.get("sift"), dict))
                    )
                else:
                    configured = "[mcp_servers.sift]" in text
            except Exception:
                configured = False
        status[client] = {
            "config_path": str(cfg_path),
            "exists": exists,
            "sift_configured": configured,
        }
    return status


def render_systemd_unit(
    paths: SiftPaths,
    sift_bin: str | None = None,
) -> str:
    """Render ~/.config/systemd/user/sift-worker.service with --db placed BEFORE subcommand."""
    exe = sift_bin or resolve_sift_executable()
    db_path = str(paths.db_path)
    return (
        "[Unit]\n"
        "Description=Sift Multi-Agent Background Dispatch Worker\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f'ExecStart="{exe}" --db "{db_path}" worker start --foreground\n'
        "Restart=on-failure\n"
        "RestartSec=10\n"
        "UMask=0077\n"
        "NoNewPrivileges=true\n"
        "PrivateTmp=true\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def install_systemd_unit(
    paths: SiftPaths,
    apply: bool = False,
    sift_bin: str | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    home = (home_dir or Path.home()).expanduser().resolve()
    unit_path = home / ".config" / "systemd" / "user" / "sift-worker.service"
    content = render_systemd_unit(paths, sift_bin=sift_bin)

    written = False
    daemon_reloaded = False
    if apply:
        ensure_private_dir(unit_path.parent)
        atomic_write_text(unit_path, content)
        written = True
        if os.name == "posix" and shutil.which("systemctl"):
            res = subprocess.run(
                ["systemctl", "--user", "daemon-reload"],
                capture_output=True,
                check=False,
            )
            daemon_reloaded = res.returncode == 0

    return {
        "unit_path": str(unit_path),
        "applied": written,
        "dry_run": not apply,
        "daemon_reloaded": daemon_reloaded,
        "platform": os.name,
        "content": content,
        "next_steps": [
            "systemctl --user enable --now sift-worker.service",
            "systemctl --user status sift-worker.service",
            "journalctl --user -u sift-worker.service -f",
        ]
        if os.name == "posix"
        else [
            "Windows detected: use `sift worker windows-task --apply` to register a native Windows Task Scheduler logon task."
        ],
    }


def render_windows_worker_launcher(
    paths: SiftPaths,
    sift_bin: str | None = None,
) -> str:
    """Render PowerShell launcher script invoked by Windows Task Scheduler."""
    exe = sift_bin or resolve_sift_executable()
    return (
        "# Sift Background Dispatch Worker — launched in native Windows user session\n"
        "$ErrorActionPreference = 'Stop'\n"
        f'& "{exe}" --db "{paths.db_path}" --config "{paths.config_path}" worker start --foreground\n'
    )


def render_windows_worker_vbs_launcher(
    paths: SiftPaths,
    sift_bin: str | None = None,
) -> str:
    """Render a windowless VBScript fallback launcher (wscript.exe, WindowStyle=0)."""
    exe = (sift_bin or resolve_sift_executable()).replace('"', '""')
    db = str(paths.db_path).replace('"', '""')
    cfg = str(paths.config_path).replace('"', '""')
    cmd = f'""{exe}"" --db ""{db}"" --config ""{cfg}"" worker start --foreground'
    return (
        "' Sift Background Dispatch Worker — windowless Windows fallback launcher\n"
        'Set sh = CreateObject("WScript.Shell")\n'
        f'sh.Run "{cmd}", 0, True\n'
    )


def install_windows_worker_task(
    paths: SiftPaths,
    apply: bool = False,
    start_now: bool = False,
    remove: bool = False,
    task_name: str = "SiftBackgroundWorker",
    sift_bin: str | None = None,
) -> dict[str, Any]:
    """Generate and optionally register/start/remove a windowless Windows Task Scheduler logon task for sift worker."""
    hooks_dir = paths.config_dir / "hooks"
    script_path = hooks_dir / "sift-worker-start.ps1"
    vbs_path = hooks_dir / "sift-worker-start.vbs"
    content = render_windows_worker_launcher(paths, sift_bin=sift_bin)

    # Prefer pythonw.exe (Windows GUI subsystem -> zero console window, zero Windows Terminal popup,
    # direct process tracking by Task Scheduler). Fall back to wscript.exe + hidden .vbs launcher.
    pyw_candidate = resolve_windowless_python() if sift_bin is None else ""
    use_pythonw = bool(
        pyw_candidate
        and Path(pyw_candidate).name.lower() == "pythonw.exe"
        and Path(pyw_candidate).exists()
    )

    if remove:
        removed = False
        if apply and os.name == "nt":
            subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    f"Stop-ScheduledTask -TaskName '{task_name}' -ErrorAction SilentlyContinue; "
                    f"Unregister-ScheduledTask -TaskName '{task_name}' -Confirm:$false -ErrorAction SilentlyContinue",
                ],
                capture_output=True,
                check=False,
                **hidden_subprocess_kwargs(),
            )
            removed = True
        return {
            "task_name": task_name,
            "script_path": str(script_path),
            "removed": removed,
            "dry_run": not apply,
        }

    if use_pythonw:
        action_execute = pyw_candidate
        action_arguments = (
            f'-m sift --db "{paths.db_path}" --config "{paths.config_path}" worker start --foreground'
        )
    else:
        action_execute = "wscript.exe"
        action_arguments = f'//B //Nologo "{vbs_path}"'

    registered = False
    started = False
    register_stderr = ""
    if apply:
        ensure_private_dir(hooks_dir)
        atomic_write_text(script_path, content)
        if not use_pythonw:
            atomic_write_text(vbs_path, render_windows_worker_vbs_launcher(paths, sift_bin=sift_bin))
        if os.name == "nt":
            ps_exec = action_execute.replace("'", "''")
            ps_args = action_arguments.replace("'", "''")
            ps_register = (
                "$ErrorActionPreference = 'Stop'; "
                f"$action = New-ScheduledTaskAction -Execute '{ps_exec}' "
                f"-Argument '{ps_args}'; "
                "$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; "
                "$settings = New-ScheduledTaskSettingsSet "
                "-ExecutionTimeLimit ([TimeSpan]::Zero) "
                "-AllowStartIfOnBatteries "
                "-DontStopIfGoingOnBatteries "
                "-RestartCount 3 "
                "-RestartInterval (New-TimeSpan -Minutes 1) "
                "-MultipleInstances IgnoreNew; "
                f"Register-ScheduledTask -TaskName '{task_name}' -Action $action -Trigger $trigger "
                "-Settings $settings -Description 'Sift Multi-Agent Background Dispatch Worker' -Force | Out-Null"
            )
            res = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", ps_register],
                capture_output=True,
                text=True,
                check=False,
                **hidden_subprocess_kwargs(),
            )
            if res.returncode != 0:
                register_stderr = (res.stderr or res.stdout).strip()
                raise SiftError(
                    ErrorCode.INTERNAL_ERROR,
                    f"Failed to register Windows Scheduled Task '{task_name}': {register_stderr}",
                )
            registered = True
            if start_now:
                st = subprocess.run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-Command",
                        f"Start-ScheduledTask -TaskName '{task_name}'",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    **hidden_subprocess_kwargs(),
                )
                started = st.returncode == 0

    return {
        "task_name": task_name,
        "script_path": str(script_path),
        "launcher_execute": action_execute,
        "launcher_arguments": action_arguments,
        "windowless": True,
        "applied": bool(apply),
        "dry_run": not apply,
        "registered": registered,
        "started": started,
        "content": content,
        "next_steps": [
            f"Start now: Start-ScheduledTask -TaskName '{task_name}'",
            f"Check task: Get-ScheduledTask -TaskName '{task_name}' | Get-ScheduledTaskInfo",
            f"Stop task: Stop-ScheduledTask -TaskName '{task_name}'",
            "Check worker: sift worker status",
        ],
    }


_CLAUDE_HOOK_MARKER = "inbox-brief --agent claude"


def install_claude_code_hooks(
    apply: bool = False,
    remove: bool = False,
    sift_bin: str | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Idempotently install/remove Sift auto-check SessionStart & UserPromptSubmit hooks in ~/.claude/settings.json."""
    home = (home_dir or Path.home()).expanduser().resolve()
    settings_path = home / ".claude" / "settings.json"
    exe = sift_bin or resolve_sift_executable()
    cmd = f'"{exe}" inbox-brief --agent claude --quiet-if-empty'

    existing: dict[str, Any] = {}
    if settings_path.exists():
        raw_text = settings_path.read_text(encoding="utf-8").strip()
        if raw_text:
            try:
                existing = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    f"Existing {settings_path} is not valid JSON: {exc}",
                ) from exc
    if not isinstance(existing, dict):
        raise SiftError(ErrorCode.VALIDATION_ERROR, f"{settings_path} must be a JSON object.")

    hooks_root = dict(existing.get("hooks") or {})
    changed = False

    def _is_sift_group(group: Any) -> bool:
        if not isinstance(group, dict):
            return False
        for h in group.get("hooks") or []:
            if isinstance(h, dict) and _CLAUDE_HOOK_MARKER in str(h.get("command") or ""):
                return True
        return False

    desired_group = {
        "matcher": "",
        "hooks": [{"type": "command", "command": cmd}],
    }

    for event_name in ("SessionStart", "UserPromptSubmit"):
        groups = list(hooks_root.get(event_name) or [])
        filtered = [g for g in groups if not _is_sift_group(g)]
        if remove:
            if len(filtered) != len(groups):
                changed = True
            if filtered:
                hooks_root[event_name] = filtered
            else:
                hooks_root.pop(event_name, None)
        else:
            existing_sift = [g for g in groups if _is_sift_group(g)]
            if existing_sift != [desired_group]:
                changed = True
            hooks_root[event_name] = [*filtered, desired_group]

    new_data = dict(existing)
    if hooks_root:
        new_data["hooks"] = hooks_root
    else:
        new_data.pop("hooks", None)

    backup_path = None
    if apply and changed:
        ensure_private_dir(settings_path.parent)
        backup_path = _backup_file(settings_path)
        atomic_write_text(settings_path, json.dumps(new_data, indent=2) + "\n")

    return {
        "client": "claude",
        "settings_path": str(settings_path),
        "command": cmd,
        "events": ["SessionStart", "UserPromptSubmit"],
        "action": "remove" if remove else "install",
        "applied": bool(apply and changed),
        "already_matching": not changed,
        "dry_run": not apply,
        "backup_path": str(backup_path) if backup_path else None,
    }
