"""Shared fixtures for Sift test suites."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sift.paths import SiftPaths
from sift.service import SiftService
from sift.workspace import ResolvedWorkspace, compute_workspace_id


@pytest.fixture(autouse=True)
def _disable_desktop_notifications_in_tests(monkeypatch):
    monkeypatch.setenv("SIFT_DISABLE_NOTIFICATIONS", "1")


@pytest.fixture()
def sift_env(tmp_path: Path):
    """Create isolated SiftPaths, workspace directory, fake home, and SiftService."""
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    state_dir = tmp_path / "state"
    ws_dir = tmp_path / "repo"
    home_dir = tmp_path / "home"
    ws_dir.mkdir()
    home_dir.mkdir()

    paths = SiftPaths(
        data_dir=data_dir,
        config_dir=config_dir,
        state_dir=state_dir,
        db_path=data_dir / "sift.db",
    )
    service = SiftService(paths=paths, home_dir=home_dir)
    ws = ResolvedWorkspace(
        workspace_id=compute_workspace_id(ws_dir),
        workspace_path=ws_dir.resolve(),
        project_name=ws_dir.name,
    )
    return {
        "paths": paths,
        "service": service,
        "ws": ws,
        "ws_dir": ws_dir.resolve(),
        "home_dir": home_dir.resolve(),
        "tmp_path": tmp_path,
    }


def init_git_repo(repo_dir: Path) -> str:
    """Initialize a git repo with one initial commit and return HEAD SHA."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=str(repo_dir), check=True)
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(repo_dir), check=True, capture_output=True)
    out = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    )
    return out.stdout.strip()
