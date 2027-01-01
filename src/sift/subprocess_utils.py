"""Cross-platform helpers for launching background/helper subprocesses without flashing console windows on Windows."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any


def hidden_subprocess_kwargs(*, new_process_group: bool = False) -> dict[str, Any]:
    """Return Windows-only kwargs that suppress console window creation and focus stealing.

    Notes on Win32 CreateProcess flags:
    - Never combine DETACHED_PROCESS with CREATE_NO_WINDOW (Microsoft documents them as
      mutually exclusive; DETACHED_PROCESS causes child console binaries like git/claude/codex
      to allocate new visible console windows and steal focus).
    - Combine CREATE_NO_WINDOW with STARTF_USESHOWWINDOW / SW_HIDE so neither native console
      binaries nor .cmd/.bat/.ps1 wrappers ever create or show a terminal window.
    """
    if os.name != "nt":
        return {}

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if new_process_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)

    kwargs: dict[str, Any] = {"startupinfo": startupinfo}
    if flags:
        kwargs["creationflags"] = flags
    return kwargs


def resolve_windowless_python(python_exe: str | Path | None = None) -> str:
    """Return `pythonw.exe` next to the active Python interpreter on Windows when available.

    `pythonw.exe` uses the Windows GUI subsystem (IMAGE_SUBSYSTEM_WINDOWS_GUI), so
    Task Scheduler and background spawns never allocate a console window or trigger
    Windows Terminal—not even for a single millisecond.
    """
    exe = Path(python_exe) if python_exe is not None else Path(sys.executable)
    if os.name != "nt":
        return str(exe)

    if exe.name.lower() == "pythonw.exe" and exe.exists():
        return str(exe)

    candidate = exe.with_name("pythonw.exe")
    if candidate.exists():
        return str(candidate)

    # Also check sibling uv tool venv if called through a shim or editable repo venv
    appdata = os.environ.get("APPDATA")
    if appdata:
        uv_tool_pw = Path(appdata) / "uv" / "tools" / "sift" / "Scripts" / "pythonw.exe"
        if uv_tool_pw.exists():
            return str(uv_tool_pw)

    return str(exe)


def ensure_headless_stdio() -> None:
    """Guard against sys.stdout/sys.stderr being None when launched via `pythonw.exe` on Windows."""
    if os.name != "nt":
        return
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
