"""Isolated Git-worktree lifecycle for opt-in workspace_edit dispatch jobs."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from sift.errors import ErrorCode, SiftError
from sift.paths import ensure_private_dir


@dataclass(frozen=True)
class GitCommitResult:
    has_changes: bool
    commit_sha: str | None
    changed_files: list[str]
    diff_summary: str
    diff_patch: str


def _run_git(
    args: list[str],
    cwd: Path,
    check: bool = False,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise SiftError(ErrorCode.WORKTREE_ERROR, "git executable not found on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise SiftError(
            ErrorCode.WORKTREE_ERROR,
            f"git {' '.join(args)} timed out after {timeout}s.",
        ) from exc

    if check and proc.returncode != 0:
        raise SiftError(
            ErrorCode.WORKTREE_ERROR,
            f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()}",
            {"returncode": proc.returncode, "stderr": proc.stderr.strip()},
        )
    return proc


def validate_git_workspace(workspace_path: Path, base_ref: str = "HEAD") -> tuple[Path, str]:
    """Verify workspace is a Git repository and base_ref resolves to a commit SHA."""
    if not base_ref or base_ref.startswith("-"):
        raise SiftError(
            ErrorCode.VALIDATION_ERROR,
            f"Invalid git base_ref: '{base_ref}'.",
            {"base_ref": base_ref},
        )
    top = _run_git(["rev-parse", "--show-toplevel"], cwd=workspace_path)
    if top.returncode != 0:
        raise SiftError(
            ErrorCode.WORKTREE_ERROR,
            f"Workspace '{workspace_path}' is not a Git repository.",
            {"workspace_path": str(workspace_path)},
        )
    repo_root = Path(top.stdout.strip()).resolve()
    rev = _run_git(["rev-parse", "--verify", f"{base_ref}^{{commit}}"], cwd=repo_root)
    if rev.returncode != 0:
        raise SiftError(
            ErrorCode.WORKTREE_ERROR,
            f"Could not resolve git base_ref '{base_ref}' to a commit in '{repo_root}'.",
            {"base_ref": base_ref, "stderr": rev.stderr.strip()},
        )
    return repo_root, rev.stdout.strip()


def worktree_branch_name(job_id: str) -> str:
    return f"sift/{job_id}"


def create_job_worktree(
    repo_root: Path,
    worktrees_dir: Path,
    workspace_id: str,
    job_id: str,
    base_sha: str,
) -> tuple[Path, str]:
    """Create an isolated worktree outside the repo on branch sift/<job_id>."""
    ws_wt_root = ensure_private_dir(worktrees_dir / workspace_id)
    wt_path = (ws_wt_root / job_id).resolve()
    branch = worktree_branch_name(job_id)

    if wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
        _run_git(["worktree", "prune"], cwd=repo_root)

    # Remove stale branch if retrying an unstarted job
    _run_git(["branch", "-D", branch], cwd=repo_root)

    _run_git(
        ["worktree", "add", "-b", branch, str(wt_path), base_sha],
        cwd=repo_root,
        check=True,
    )
    return wt_path, branch


def finalize_job_worktree(
    worktree_path: Path,
    base_sha: str,
    agent_id: str,
    job_id: str,
    max_diff_patch_bytes: int = 65536,
) -> GitCommitResult:
    """Stage & commit any changes in the worktree (gpgsign disabled) and capture diff metadata."""
    # Check both unstaged/untracked changes AND any commits the agent already made on the branch
    status = _run_git(["status", "--porcelain"], cwd=worktree_path, check=True)
    dirty = bool(status.stdout.strip())

    if dirty:
        _run_git(["add", "-A"], cwd=worktree_path, check=True)
        author = f"Sift Worker ({agent_id}) <sift-worker@local>"
        commit_msg = f"sift({agent_id}): automated worktree edit for job {job_id}"
        _run_git(
            [
                "-c",
                "commit.gpgsign=false",
                "-c",
                f"user.name=Sift Worker ({agent_id})",
                "-c",
                "user.email=sift-worker@local",
                "commit",
                "--author",
                author,
                "-m",
                commit_msg,
            ],
            cwd=worktree_path,
            check=True,
        )

    head_sha = _run_git(["rev-parse", "HEAD"], cwd=worktree_path, check=True).stdout.strip()
    if head_sha == base_sha:
        return GitCommitResult(
            has_changes=False,
            commit_sha=None,
            changed_files=[],
            diff_summary="No changes produced.",
            diff_patch="",
        )

    names = _run_git(
        ["diff", "--name-only", f"{base_sha}..{head_sha}"],
        cwd=worktree_path,
        check=True,
    )
    changed_files = [line.strip() for line in names.stdout.splitlines() if line.strip()]

    stat = _run_git(
        ["diff", "--stat", f"{base_sha}..{head_sha}"],
        cwd=worktree_path,
        check=True,
    ).stdout.strip()

    patch = _run_git(
        ["diff", f"{base_sha}..{head_sha}"],
        cwd=worktree_path,
        check=True,
    ).stdout

    patch_bytes = patch.encode("utf-8", errors="replace")
    if len(patch_bytes) > max_diff_patch_bytes:
        truncated = patch_bytes[:max_diff_patch_bytes].decode("utf-8", errors="ignore")
        patch = f"{truncated}\n\n... [diff truncated at {max_diff_patch_bytes} bytes] ...\n"

    return GitCommitResult(
        has_changes=True,
        commit_sha=head_sha,
        changed_files=changed_files,
        diff_summary=stat,
        diff_patch=patch,
    )


def remove_job_worktree(
    repo_root: Path,
    worktree_path: Path | None,
    branch_name: str | None,
    delete_branch: bool = True,
) -> None:
    """Idempotently remove a worktree directory and optionally delete its branch."""
    if worktree_path is not None:
        if worktree_path.exists():
            res = _run_git(["worktree", "remove", "--force", str(worktree_path)], cwd=repo_root)
            if res.returncode != 0 and worktree_path.exists():
                shutil.rmtree(worktree_path, ignore_errors=True)
        _run_git(["worktree", "prune"], cwd=repo_root)
    if delete_branch and branch_name:
        _run_git(["branch", "-D", branch_name], cwd=repo_root)


def merge_job_branch(
    repo_root: Path,
    branch_name: str,
    worktree_path: Path | None,
    ff_only: bool = False,
    no_ff: bool = False,
    keep_worktree: bool = False,
) -> dict[str, object]:
    """Safely merge a completed worktree branch into the repo's active checkout."""
    if ff_only and no_ff:
        raise SiftError(
            ErrorCode.VALIDATION_ERROR,
            "Cannot specify both --ff-only and --no-ff.",
        )

    # Refuse if active checkout has uncommitted changes
    status = _run_git(["status", "--porcelain"], cwd=repo_root, check=True)
    if status.stdout.strip():
        raise SiftError(
            ErrorCode.WORKTREE_ERROR,
            "Refusing to merge: active checkout has uncommitted changes. Commit or stash them first.",
            {"dirty_files": status.stdout.strip().splitlines()},
        )

    branch_check = _run_git(["rev-parse", "--verify", branch_name], cwd=repo_root)
    if branch_check.returncode != 0:
        raise SiftError(
            ErrorCode.NOT_FOUND,
            f"Worktree branch '{branch_name}' does not exist in '{repo_root}'.",
            {"branch": branch_name},
        )

    merge_args = ["merge"]
    if ff_only:
        merge_args.append("--ff-only")
    elif no_ff:
        merge_args.append("--no-ff")
    merge_args.append(branch_name)

    proc = _run_git(merge_args, cwd=repo_root, check=False)
    if proc.returncode != 0:
        # Abort any in-progress merge so zero conflict markers remain
        _run_git(["merge", "--abort"], cwd=repo_root, check=False)
        raise SiftError(
            ErrorCode.WORKTREE_ERROR,
            f"Merge of '{branch_name}' failed and was cleanly aborted: {(proc.stderr or proc.stdout).strip()}",
            {
                "branch": branch_name,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
                "aborted": True,
            },
        )

    merged_head = _run_git(["rev-parse", "HEAD"], cwd=repo_root, check=True).stdout.strip()
    cleaned = False
    if not keep_worktree:
        remove_job_worktree(repo_root, worktree_path, branch_name, delete_branch=True)
        cleaned = True

    return {
        "merged": True,
        "branch": branch_name,
        "head_sha": merged_head,
        "worktree_cleaned": cleaned,
        "merge_output": proc.stdout.strip(),
    }
