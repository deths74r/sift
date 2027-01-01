"""Isolated Git-worktree lifecycle for opt-in workspace_edit dispatch jobs."""

from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from sift.errors import ErrorCode, SiftError
from sift.paths import ensure_private_dir
from sift.subprocess_utils import hidden_subprocess_kwargs


@dataclass(frozen=True)
class GitCommitResult:
    has_changes: bool
    commit_sha: str | None
    changed_files: list[str]
    diff_summary: str
    diff_patch: str


@dataclass(frozen=True)
class WorktreeVerifyResult:
    command: str
    status: str  # passed | failed | timeout | cancelled | error
    exit_code: int | None
    output: str
    duration_seconds: float


_FORBIDDEN_SHELL_PATTERNS = ("&&", "||", ";", "|", "`", "$(", ">", "<", "\n", "\r")


def detect_git_head_info(workspace_path: Path) -> tuple[str | None, str | None]:
    """Best-effort detection of current Git branch and HEAD commit SHA (never raises)."""
    try:
        top = _run_git(["rev-parse", "--show-toplevel"], cwd=workspace_path, timeout=10)
        if top.returncode != 0:
            return None, None
        branch_res = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=workspace_path, timeout=10)
        sha_res = _run_git(["rev-parse", "HEAD"], cwd=workspace_path, timeout=10)
        branch = branch_res.stdout.strip() if branch_res.returncode == 0 else None
        sha = sha_res.stdout.strip() if sha_res.returncode == 0 else None
        return branch or None, sha or None
    except Exception:
        return None, None


def is_commit_ancestor(workspace_path: Path, commit_sha: str | None) -> bool | None:
    """Return True if commit_sha is an ancestor of HEAD, False if not, None if unavailable."""
    sha = (commit_sha or "").strip()
    if not sha or sha.startswith("-"):
        return None
    try:
        res = _run_git(["merge-base", "--is-ancestor", sha, "HEAD"], cwd=workspace_path, timeout=5)
        if res.returncode == 0:
            return True
        if res.returncode == 1:
            return False
        # Exit 128 happens when commit_sha does not exist in local object DB (e.g. unpulled commit from other OS)
        if res.returncode == 128:
            # Verify workspace is actually a git repo before returning False
            top = _run_git(["rev-parse", "--show-toplevel"], cwd=workspace_path, timeout=5)
            return False if top.returncode == 0 else None
        return None
    except Exception:
        return None


def detect_clean_git_head(workspace_path: Path) -> tuple[Path, str]:
    """Validate that workspace is a clean Git repository and return (repo_root, head_sha)."""
    repo_root, head_sha = validate_git_workspace(workspace_path, "HEAD")
    st = _run_git(["status", "--porcelain"], cwd=repo_root, check=True, timeout=15)
    if st.stdout.strip():
        raise SiftError(
            ErrorCode.WORKTREE_ERROR,
            "Working tree has uncommitted changes; commit or stash them before requesting verification.",
            {"dirty_files": st.stdout.strip().splitlines()[:30]},
        )
    return repo_root, head_sha


def changed_files_for_commit(workspace_path: Path, commit_sha: str) -> list[str]:
    """Return the list of file paths modified in commit_sha (best-effort)."""
    sha = (commit_sha or "").strip()
    if not sha or sha.startswith("-"):
        return []
    try:
        res = _run_git(["show", "--name-only", "--pretty=format:", sha], cwd=workspace_path, timeout=10)
        if res.returncode != 0:
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except Exception:
        return []


def detect_tests_touched(changed_files: list[str]) -> bool:
    """Return True if any changed file is a test suite or CI workflow file."""
    for raw in changed_files:
        norm = raw.replace("\\", "/").strip().lower()
        if not norm:
            continue
        if norm.startswith(".github/workflows/"):
            return True
        parts = [p for p in norm.split("/") if p]
        if any(seg in {"test", "tests", "__tests__", "spec", "specs"} for seg in parts[:-1]):
            return True
        name = parts[-1]
        if name == "conftest.py" or name.startswith("test_") or ".test." in name or ".spec." in name:
            return True
        stem = name.rsplit(".", 1)[0] if "." in name else name
        if stem.endswith("_test") or stem.endswith("_tests") or stem.endswith("_spec"):
            return True
    return False


def parse_and_validate_verify_command(command: str) -> list[str]:
    """Parse verify_command into argv strictly for shell=False execution, blocking shell chaining/sudo/git push."""
    raw = (command or "").strip()
    if not raw:
        raise SiftError(ErrorCode.VALIDATION_ERROR, "verify_command cannot be empty.")
    for pat in _FORBIDDEN_SHELL_PATTERNS:
        if pat in raw:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"verify_command must be a direct command without shell operator '{pat}' (shell=False enforced).",
                {"verify_command": raw},
            )
    try:
        tokens = shlex.split(raw, posix=(os.name != "nt"))
    except ValueError as exc:
        raise SiftError(
            ErrorCode.VALIDATION_ERROR,
            f"Could not parse verify_command: {exc}",
            {"verify_command": raw},
        ) from exc

    cleaned: list[str] = []
    for tok in tokens:
        if os.name == "nt" and len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)

    if not cleaned:
        raise SiftError(ErrorCode.VALIDATION_ERROR, "verify_command produced empty argv.")

    lowered = [Path(t).name.lower() if idx == 0 else t.lower() for idx, t in enumerate(cleaned)]
    if lowered[0] in {"sudo", "sudo.exe", "su", "runas", "runas.exe"}:
        raise SiftError(ErrorCode.DISPATCH_POLICY_ERROR, "verify_command cannot invoke privilege escalation.")
    if lowered[0] in {"git", "git.exe"} and "push" in lowered[1:]:
        raise SiftError(ErrorCode.DISPATCH_POLICY_ERROR, "verify_command cannot run 'git push'.")

    return cleaned


def _terminate_verify_proc(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                timeout=10,
                **hidden_subprocess_kwargs(),
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run_worktree_verify_command(
    worktree_path: Path,
    command: str,
    timeout_seconds: int = 300,
    cancel_event: threading.Event | None = None,
    max_output_bytes: int = 16384,
) -> WorktreeVerifyResult:
    """Execute a validated verify_command inside the isolated worktree with shell=False and bounded output."""
    argv = parse_and_validate_verify_command(command)
    env = dict(os.environ)
    env["SIFT_AUTOMATED_DISPATCH"] = "1"
    env["SIFT_NO_RECURSIVE_DELEGATION"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    popen_kwargs: dict[str, object] = {
        "cwd": str(worktree_path),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "shell": False,
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs.update(hidden_subprocess_kwargs(new_process_group=True))
    else:
        popen_kwargs["start_new_session"] = True

    started = time.monotonic()
    try:
        proc = subprocess.Popen(argv, **popen_kwargs)  # type: ignore[arg-type]
    except FileNotFoundError:
        return WorktreeVerifyResult(
            command=command,
            status="error",
            exit_code=127,
            output=f"Executable not found: {argv[0]}",
            duration_seconds=round(time.monotonic() - started, 3),
        )
    except OSError as exc:
        return WorktreeVerifyResult(
            command=command,
            status="error",
            exit_code=1,
            output=f"Failed to start verify_command: {exc}",
            duration_seconds=round(time.monotonic() - started, 3),
        )

    chunks: list[str] = []

    def _drain() -> None:
        if proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                chunks.append(line)
        except Exception:
            pass

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()

    deadline = started + max(1, int(timeout_seconds))
    timed_out = False
    cancelled = False
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            _terminate_verify_proc(proc)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _terminate_verify_proc(proc)
            break
        time.sleep(0.1)

    reader.join(timeout=2.0)
    duration = round(time.monotonic() - started, 3)
    raw_out = "".join(chunks)
    out_bytes = raw_out.encode("utf-8", errors="replace")
    if len(out_bytes) > max_output_bytes:
        raw_out = (
            out_bytes[:max_output_bytes].decode("utf-8", errors="ignore")
            + f"\n... [verify output truncated at {max_output_bytes} bytes] ...\n"
        )

    if cancelled:
        return WorktreeVerifyResult(command=command, status="cancelled", exit_code=proc.returncode, output=raw_out, duration_seconds=duration)
    if timed_out:
        return WorktreeVerifyResult(command=command, status="timeout", exit_code=proc.returncode, output=raw_out, duration_seconds=duration)
    rc = int(proc.returncode if proc.returncode is not None else 1)
    return WorktreeVerifyResult(
        command=command,
        status="passed" if rc == 0 else "failed",
        exit_code=rc,
        output=raw_out.strip(),
        duration_seconds=duration,
    )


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
            **hidden_subprocess_kwargs(),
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
    expected_commit_sha: str | None = None,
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

    branch_check = _run_git(["rev-parse", "--verify", f"{branch_name}^{{commit}}"], cwd=repo_root)
    if branch_check.returncode != 0:
        raise SiftError(
            ErrorCode.NOT_FOUND,
            f"Worktree branch '{branch_name}' does not exist in '{repo_root}'.",
            {"branch": branch_name},
        )
    actual_tip_sha = branch_check.stdout.strip()
    if expected_commit_sha and actual_tip_sha != expected_commit_sha.strip():
        raise SiftError(
            ErrorCode.WORKTREE_ERROR,
            (
                f"Refusing to merge '{branch_name}': branch tip {actual_tip_sha[:12]} "
                f"does not match recorded job commit {expected_commit_sha[:12]}."
            ),
            {
                "branch": branch_name,
                "expected_commit_sha": expected_commit_sha,
                "actual_tip_sha": actual_tip_sha,
            },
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
        "fast_forward": bool(expected_commit_sha and merged_head == expected_commit_sha.strip()),
        "worktree_cleaned": cleaned,
        "merge_output": proc.stdout.strip(),
    }
