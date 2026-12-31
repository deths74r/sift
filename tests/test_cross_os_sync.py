"""Cross-OS portable workspace ID and private Git sync (`sift sync`) tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sift.cli import app
from sift.errors import ErrorCode, SiftError
from sift.paths import SiftPaths
from sift.service import SiftService
from sift.sync import GitSyncService, install_sync_hooks
from sift.workspace import (
    ResolvedWorkspace,
    compute_path_workspace_id,
    compute_workspace_id,
    normalize_git_remote_url,
)
from tests.conftest import init_git_repo

runner = CliRunner()


def test_normalize_git_remote_url_variants():
    expected = "github.com/deths74r/sift"
    for raw in (
        "git@github.com:deths74r/sift.git",
        "git@github.com:DethS74r/Sift",
        "https://github.com/deths74r/sift.git",
        "https://github.com/deths74r/sift/",
        "ssh://git@github.com/deths74r/sift.git",
    ):
        assert normalize_git_remote_url(raw) == expected

    # Local paths return None so they fall back to root commit SHA
    assert normalize_git_remote_url("/tmp/bare.git") is None
    assert normalize_git_remote_url(r"C:\repos\bare.git") is None
    assert normalize_git_remote_url("file:///tmp/bare.git") is None


def test_portable_workspace_id_identical_across_clone_paths(tmp_path: Path):
    # Create an upstream bare repo and clone it into two completely different directory layouts
    bare = tmp_path / "upstream.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)

    win_clone = tmp_path / "win_side" / "Documents" / "repos" / "my_app"
    init_git_repo(win_clone)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=str(win_clone), check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(win_clone), check=True, capture_output=True)

    fedora_clone = tmp_path / "fedora_side" / "home" / "dev" / "my_app_linux"
    subprocess.run(["git", "clone", str(bare), str(fedora_clone)], check=True, capture_output=True)

    # Without a hosted URL (local bare remote), both still match via shared root commit SHA!
    id_win = compute_workspace_id(win_clone)
    id_fed = compute_workspace_id(fedora_clone)
    assert id_win == id_fed
    assert id_win != compute_path_workspace_id(win_clone)

    # With SSH on one clone and HTTPS on the other, they STILL match!
    subprocess.run(
        ["git", "remote", "set-url", "origin", "git@github.com:example/my-app.git"],
        cwd=str(win_clone),
        check=True,
    )
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://github.com/example/my-app"],
        cwd=str(fedora_clone),
        check=True,
    )
    assert compute_workspace_id(win_clone) == compute_workspace_id(fedora_clone)

    # Subdirectories inside a monorepo stay distinct from root, yet identical across OS clones
    (win_clone / "services" / "api").mkdir(parents=True)
    (fedora_clone / "services" / "api").mkdir(parents=True)
    sub_win = compute_workspace_id(win_clone / "services" / "api")
    sub_fed = compute_workspace_id(fedora_clone / "services" / "api")
    assert sub_win == sub_fed
    assert sub_win != compute_workspace_id(win_clone)

    # Explicit .sift-workspace override works identically anywhere
    d1 = tmp_path / "non_git_a"
    d2 = tmp_path / "non_git_b"
    d1.mkdir()
    d2.mkdir()
    (d1 / ".sift-workspace").write_text("shared-custom-project\n", encoding="utf-8")
    (d2 / ".sift-workspace").write_text("shared-custom-project", encoding="utf-8")
    assert compute_workspace_id(d1) == compute_workspace_id(d2)


def test_legacy_path_workspace_id_migrates_seamlessly(sift_env):
    svc = sift_env["service"]
    tmp_path: Path = sift_env["tmp_path"]
    repo = tmp_path / "legacy_repo"
    init_git_repo(repo)

    legacy_id = compute_path_workspace_id(repo)
    portable_id = compute_workspace_id(repo)
    assert legacy_id != portable_id

    # Seed legacy workspace row + task + decision under old path-based ID
    legacy_ws = ResolvedWorkspace(legacy_id, repo, repo.name)
    t = svc.create_task(ws=legacy_ws, actor="claude", title="Legacy task before upgrade")
    d = svc.record_decision(
        ws=legacy_ws, actor="claude", title="Legacy decision", summary="s", rationale="r"
    )

    # Now access the same repo using the new portable_id -> automatic migration preserves all rows
    portable_ws = ResolvedWorkspace(portable_id, repo, repo.name)
    svc.send_message(ws=portable_ws, sender="antigravity", recipients=["claude"], body="Post-migration msg")

    tasks = svc.list_tasks(portable_ws)["tasks"]
    decisions = svc.list_decisions(portable_ws)["decisions"]
    assert [x.id for x in tasks] == [t.id]
    assert [x.id for x in decisions] == [d.id]


def _make_os_instance(base: Path, name: str) -> tuple[SiftPaths, SiftService]:
    root = base / name
    paths = SiftPaths(
        data_dir=root / "data",
        config_dir=root / "config",
        state_dir=root / "state",
        db_path=root / "data" / "sift.db",
    )
    svc = SiftService(paths=paths, home_dir=root / "home")
    return paths, svc


def test_dual_boot_private_git_sync_roundtrip_and_conflict_guards(tmp_path: Path):
    # Bare private Git sync remote
    sync_remote = tmp_path / "sift-state.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(sync_remote)], check=True, capture_output=True)

    # Two clones of the same project repo on simulated Windows & Fedora paths
    proj_bare = tmp_path / "proj.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(proj_bare)], check=True, capture_output=True)
    win_repo = tmp_path / "windows_c" / "repos" / "demo"
    init_git_repo(win_repo)
    subprocess.run(["git", "remote", "add", "origin", str(proj_bare)], cwd=str(win_repo), check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(win_repo), check=True, capture_output=True)

    fed_repo = tmp_path / "fedora_home" / "code" / "demo"
    subprocess.run(["git", "clone", str(proj_bare), str(fed_repo)], check=True, capture_output=True)

    win_ws = ResolvedWorkspace(compute_workspace_id(win_repo), win_repo, win_repo.name)
    fed_ws = ResolvedWorkspace(compute_workspace_id(fed_repo), fed_repo, fed_repo.name)
    assert win_ws.workspace_id == fed_ws.workspace_id

    win_paths, win_svc = _make_os_instance(tmp_path, "os_windows")
    fed_paths, fed_svc = _make_os_instance(tmp_path, "os_fedora")

    win_sync = GitSyncService(win_paths, win_svc.db, win_svc.config)
    fed_sync = GitSyncService(fed_paths, fed_svc.db, fed_svc.config)

    # 1. Windows initializes sync, creates state, and pushes generation 1
    init_w = win_sync.init(str(sync_remote), branch="main", machine_label="windows-11")
    assert init_w["remote_manifest"] is None

    task = win_svc.create_task(ws=win_ws, actor="antigravity", title="Test Windows build")
    win_svc.send_message(ws=win_ws, sender="antigravity", recipients=["codex"], body="Check Fedora build next")
    dec = win_svc.record_decision(
        ws=win_ws,
        actor=win_svc.config.human_admin_id,
        title="Use portable Git workspace IDs",
        summary="Hash normalized origin URL or root commit SHA.",
        rationale="Works identically on Windows 11 and Fedora 45.",
        approve_immediately=True,
    )

    p1 = win_sync.push()
    assert p1["pushed"] is True
    assert p1["generation"] == 1
    assert win_sync.status()["state"] == "in_sync"

    # --if-changed skips cleanly when nothing changed
    p_noop = win_sync.push(if_changed=True)
    assert p_noop["skipped"] is True
    assert p_noop["reason"] == "no_changes"

    # 2. Fedora initializes sync, sees remote_ahead, pulls generation 1, and reads exact same workspace!
    init_f = fed_sync.init(str(sync_remote), branch="main", machine_label="fedora-45")
    assert init_f["remote_manifest"]["sync_generation"] == 1
    assert fed_sync.status()["state"] in ("remote_ahead", "diverged")

    pull_f = fed_sync.pull()
    assert pull_f["pulled"] is True
    assert pull_f["generation"] == 1
    assert pull_f["safety_backup"] is not None
    assert fed_sync.status()["state"] == "in_sync"

    # Fedora queries its own local path (`fed_ws`) and sees Windows' task, message, and decision!
    fed_tasks = fed_svc.list_tasks(fed_ws)["tasks"]
    fed_decs = fed_svc.list_decisions(fed_ws)["decisions"]
    fed_inbox = fed_svc.read_inbox(fed_ws, recipient="codex", mark_read=False)["messages"]
    assert [t.id for t in fed_tasks] == [task.id]
    assert [d.id for d in fed_decs] == [dec.id]
    assert any("Check Fedora build next" in m.body for m in fed_inbox)

    # --if-newer skips cleanly when already up to date
    pull_noop = fed_sync.pull(if_newer=True)
    assert pull_noop["skipped"] is True
    assert pull_noop["reason"] == "up_to_date"

    # 3. Fedora adds a task and pushes generation 2
    fed_task = fed_svc.create_task(ws=fed_ws, actor="claude", title="Verify PipeWire on Fedora 45")
    p2 = fed_sync.push()
    assert p2["generation"] == 2

    # 4. Windows (still at gen 1) cannot blindly push over Fedora's gen 2!
    with pytest.raises(SiftError) as push_conflict:
        win_sync.push()
    assert push_conflict.value.code == ErrorCode.CONFLICT

    # 5. If Windows makes a local unsynced write while behind, pull refuses unless --force
    win_svc.create_task(ws=win_ws, actor="codex", title="Unsynced Windows edit")
    assert win_sync.status()["state"] == "diverged"
    with pytest.raises(SiftError) as pull_conflict:
        win_sync.pull()
    assert pull_conflict.value.code == ErrorCode.CONFLICT

    # Pull with --force saves a safety backup and brings Fedora's gen 2 cleanly
    pull_w = win_sync.pull(force=True)
    assert pull_w["pulled"] is True
    assert pull_w["generation"] == 2
    assert pull_w["safety_backup"] is not None
    win_task_ids = {t.id for t in win_svc.list_tasks(win_ws)["tasks"]}
    assert {task.id, fed_task.id} == win_task_ids


def test_sync_cli_and_hooks_generation(sift_env):
    paths = sift_env["paths"]
    ws_dir = sift_env["ws_dir"]
    tmp_path: Path = sift_env["tmp_path"]

    sync_remote = tmp_path / "cli-sync.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(sync_remote)], check=True, capture_output=True)

    base = [
        "--db",
        str(paths.db_path),
        "--config",
        str(paths.config_path),
        "--workspace",
        str(ws_dir),
        "--json",
    ]

    r_init = runner.invoke(app, [*base, "sync", "init", "--remote", str(sync_remote), "--label", "win11"])
    assert r_init.exit_code == 0, r_init.output
    assert json.loads(r_init.output)["data"]["configured"] is True

    r_push = runner.invoke(app, [*base, "sync", "push"])
    assert r_push.exit_code == 0, r_push.output
    assert json.loads(r_push.output)["data"]["generation"] == 1

    r_stat = runner.invoke(app, [*base, "sync", "status"])
    assert r_stat.exit_code == 0, r_stat.output
    assert json.loads(r_stat.output)["data"]["state"] == "in_sync"

    # Hooks dry-run for both Linux (Fedora systemd) and Windows (PowerShell)
    linux_hooks = install_sync_hooks(paths, apply=False, home_dir=sift_env["home_dir"], target_os="linux")
    linux_unit = next(iter(linux_hooks["files"].values()))
    assert "sync pull --if-newer" in linux_unit
    assert "sync push --if-changed" in linux_unit
    assert "RemainAfterExit=true" in linux_unit

    win_hooks = install_sync_hooks(paths, apply=True, home_dir=sift_env["home_dir"], target_os="windows")
    assert win_hooks["applied"] is True
    assert all(Path(p).exists() for p in win_hooks["files"])


def test_debounced_auto_push_after_durable_writes(tmp_path: Path):
    import time

    sync_remote = tmp_path / "auto-sync.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(sync_remote)], check=True, capture_output=True)

    paths, svc = _make_os_instance(tmp_path, "auto_os")
    ws_dir = tmp_path / "auto_repo"
    init_git_repo(ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)

    sync_svc = GitSyncService(paths, svc.db, svc.config)
    sync_svc.init(str(sync_remote), branch="main", machine_label="windows-11", auto_push=True, auto_push_debounce_seconds=0.3)

    # Ephemeral calls (register_session, heartbeat) should NOT touch dirty marker
    sess = svc.register_session(ws, agent_id="codex")
    svc.heartbeat(ws, agent_id="codex", session_id=sess.session_id)
    assert not paths.sync_dirty_marker_path.exists()

    # Burst of 3 durable writes returns immediately (non-blocking) and batches into background push
    t0 = time.monotonic()
    svc.create_task(ws=ws, actor="antigravity", title="Auto-pushed task")
    svc.send_message(ws=ws, sender="antigravity", recipients=["claude"], body="Auto-pushed msg")
    svc.record_finding(ws=ws, actor="claude", epistemic_type="verified_fact", title="Auto fact", content="ok")
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert paths.sync_dirty_marker_path.exists()

    # Wait up to 12s for the detached debounced pusher to complete generation 1 on remote
    deadline = time.monotonic() + 12.0
    st = {}
    while time.monotonic() < deadline:
        st = sync_svc.status()
        if st.get("remote_generation", 0) >= 1 and st.get("state") == "in_sync":
            break
        time.sleep(0.25)

    assert st.get("remote_generation", 0) >= 1
    assert st.get("state") == "in_sync"


def test_private_bootstrap_scripts_in_sync_repo(tmp_path: Path):
    sync_remote = tmp_path / "private-sift-state.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(sync_remote)], check=True, capture_output=True)

    paths, svc = _make_os_instance(tmp_path, "win11_bootstrap")
    ws_dir = tmp_path / "my_project"
    init_git_repo(ws_dir)
    ws = ResolvedWorkspace(compute_workspace_id(ws_dir), ws_dir, ws_dir.name)
    svc.create_task(ws=ws, actor="claude", title="Initial synced task")

    # Enable worker with allow-edits so bootstrap scripts inherit user preferences
    from sift.config import load_config, save_config

    cfg = load_config(paths.config_path, create_if_missing=True)
    cfg.worker.enabled = True
    cfg.worker.allowed_agents = ["antigravity", "claude", "codex"]
    cfg.worker.allowed_job_types = ["read_only_review", "independent_review", "workspace_edit"]
    save_config(cfg, paths.config_path)

    sync_svc = GitSyncService(paths, svc.db, cfg)
    sync_svc.init(str(sync_remote), branch="main", machine_label="windows-11", auto_push=True)
    p1 = sync_svc.push()
    assert p1["generation"] == 1

    # Dry-run previews without modifying remote
    preview = sync_svc.generate_bootstrap(
        apply=False,
        sift_repo_url="https://github.com/example/sift.git",
        sift_ref="deadbeef1234567890",
    )
    assert preview["dry_run"] is True
    assert preview["pushed"] is False
    assert "deadbeef1234567890" in preview["files"]["bootstrap.sh"]
    assert "--allow-edits" in preview["files"]["bootstrap.sh"]
    assert "-AllowEdits" in preview["files"]["bootstrap.ps1"] or "AllowEdits = $true" in preview["files"]["bootstrap.ps1"]
    assert "\r" not in preview["files"]["bootstrap.sh"]

    # Apply + push commits executable bootstrap.sh (100755) & bootstrap.ps1 into private sync repo
    applied = sync_svc.generate_bootstrap(
        apply=True,
        push=True,
        sift_repo_url="https://github.com/example/sift.git",
        sift_ref="deadbeef1234567890",
    )
    assert applied["applied"] is True
    assert applied["committed"] is True
    assert applied["pushed"] is True

    # Inspect remote clone to confirm executable bit, LF endings, and preserved DB snapshot
    check_clone = tmp_path / "check_clone"
    subprocess.run(["git", "clone", str(sync_remote), str(check_clone)], check=True, capture_output=True)
    ls_stage = subprocess.run(
        ["git", "ls-files", "--stage", "bootstrap.sh"],
        cwd=str(check_clone),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert ls_stage.startswith("100755 ")
    assert b"\r" not in (check_clone / "bootstrap.sh").read_bytes()
    assert (check_clone / "bootstrap.ps1").exists()
    assert (check_clone / "sift_latest.db").exists()

    # Subsequent sync push + second OS pull preserve bootstrap scripts and keep clean sync state
    assert sync_svc.status()["state"] == "in_sync"
    svc.create_task(ws=ws, actor="codex", title="After bootstrap task")
    p2 = sync_svc.push()
    assert p2["generation"] == 2

    subprocess.run(["git", "pull", "--ff-only"], cwd=str(check_clone), check=True, capture_output=True)
    assert (check_clone / "bootstrap.sh").exists()
    assert (check_clone / "bootstrap.ps1").exists()
    assert (check_clone / "sift_latest.db").exists()


