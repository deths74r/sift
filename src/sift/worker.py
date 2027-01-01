"""Background dispatch worker with crash recovery, concurrency bounds, and isolated worktree edits."""

from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from sift.errors import SiftError
from sift.logging_utils import log_event
from sift.models import DispatchJobRecord, utc_now_iso
from sift.notifications import notify_dispatch_job_finished
from sift.paths import atomic_write_text
from sift.providers import ExecutionMode, get_provider_adapter
from sift.service import SiftService
from sift.workspace import ResolvedWorkspace, compute_workspace_id
from sift.worktree import (
    changed_files_for_commit,
    create_job_worktree,
    detect_clean_git_head,
    detect_tests_touched,
    finalize_job_worktree,
    remove_job_worktree,
    run_worktree_verify_command,
    validate_git_workspace,
)

logger = logging.getLogger("sift.worker")


class DispatchWorker:
    """Executes queued Sift dispatch jobs safely using isolated provider adapters."""

    def __init__(self, service: SiftService) -> None:
        self.service = service
        self._stop_event = threading.Event()
        self._active_lock = threading.Lock()
        self._active_cancels: dict[str, threading.Event] = {}

    def request_stop(self) -> None:
        self._stop_event.set()
        with self._active_lock:
            for ev in self._active_cancels.values():
                ev.set()

    def cancel_active_job(self, job_id: str) -> None:
        with self._active_lock:
            ev = self._active_cancels.get(job_id)
            if ev is not None:
                ev.set()

    # ---- Startup Crash Recovery ----

    def recover_stale_jobs(self) -> dict[str, list[str]]:
        """Reconcile stale 'running' jobs safely without ever duplicating subprocess runs."""
        reconciled: list[str] = []
        ambiguous: list[str] = []
        requeued: list[str] = []

        def _tx(conn: sqlite3.Connection) -> None:
            now = utc_now_iso()
            running_rows = conn.execute(
                "SELECT * FROM dispatch_jobs WHERE status = 'running'"
            ).fetchall()
            for row in running_rows:
                job_id = row["id"]
                existing_msg_id = row["result_message_id"]
                if not existing_msg_id:
                    msg_row = conn.execute(
                        """
                        SELECT id FROM messages
                        WHERE workspace_id = ? AND idempotency_key = ?
                        """,
                        (row["workspace_id"], f"dispatch:{job_id}"),
                    ).fetchone()
                    if msg_row is not None:
                        existing_msg_id = msg_row["id"]

                if existing_msg_id:
                    conn.execute(
                        """
                        UPDATE dispatch_jobs
                        SET status = 'completed',
                            result_message_id = ?,
                            finished_at = COALESCE(finished_at, ?),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (existing_msg_id, now, now, job_id),
                    )
                    reconciled.append(job_id)
                elif row["subprocess_started_at"] is not None:
                    conn.execute(
                        """
                        UPDATE dispatch_jobs
                        SET status = 'ambiguous_review_required',
                            error_code = 'CRASH_RECOVERY_AMBIGUOUS',
                            error_message = 'Worker crashed after launching external CLI subprocess; human review required before retrying.',
                            finished_at = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, now, job_id),
                    )
                    if row["job_type"] == "workspace_verify" and row["task_id"]:
                        conn.execute(
                            "UPDATE tasks SET check_status = 'interrupted', updated_at = ? WHERE id = ? AND check_status = 'pending'",
                            (now, row["task_id"]),
                        )
                    ambiguous.append(job_id)
                else:
                    conn.execute(
                        """
                        UPDATE dispatch_jobs
                        SET status = 'queued',
                            started_at = NULL,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, job_id),
                    )
                    requeued.append(job_id)

        self.service.db.run_write(_tx)
        result = {
            "reconciled_completed": reconciled,
            "ambiguous_review_required": ambiguous,
            "requeued": requeued,
        }
        if any(result.values()):
            log_event(logger, logging.WARNING, "Recovered stale dispatch jobs", **result)
        return result

    # ---- Job Claiming & Execution ----

    def _claim_next_jobs(self, max_count: int) -> list[DispatchJobRecord]:
        if max_count <= 0:
            return []

        local_machine = self.service.reload_config().sync.machine_label

        def _tx(conn: sqlite3.Connection) -> list[DispatchJobRecord]:
            rows = conn.execute(
                """
                SELECT * FROM dispatch_jobs
                WHERE status = 'queued'
                  AND (
                      job_type != 'workspace_verify'
                      OR machine_label IS NULL
                      OR machine_label = ?
                  )
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (local_machine, max_count),
            ).fetchall()
            claimed: list[DispatchJobRecord] = []
            now = utc_now_iso()
            for r in rows:
                cur = conn.execute(
                    """
                    UPDATE dispatch_jobs
                    SET status = 'running',
                        machine_label = COALESCE(machine_label, ?),
                        started_at = ?,
                        updated_at = ?
                    WHERE id = ? AND status = 'queued'
                    """,
                    (local_machine, now, now, r["id"]),
                )
                if cur.rowcount == 1:
                    updated = conn.execute(
                        "SELECT * FROM dispatch_jobs WHERE id = ?", (r["id"],)
                    ).fetchone()
                    claimed.append(self.service._row_to_job(updated))
            return claimed

        return self.service.db.run_write(_tx)

    def _mark_subprocess_started(self, job_id: str) -> None:
        now = utc_now_iso()
        self.service.db.run_write(
            lambda conn: conn.execute(
                "UPDATE dispatch_jobs SET subprocess_started_at = ?, updated_at = ? WHERE id = ?",
                (now, now, job_id),
            )
        )

    def _check_cancelled_in_db(self, job_id: str) -> bool:
        with self.service.db.read_connection() as conn:
            row = conn.execute(
                "SELECT status FROM dispatch_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return row is not None and row["status"] == "cancelled"

    def execute_job(self, job: DispatchJobRecord) -> DispatchJobRecord:
        """Run a single claimed job end-to-end."""
        cfg = self.service.reload_config()
        cancel_ev = threading.Event()
        with self._active_lock:
            self._active_cancels[job.id] = cancel_ev

        ws_path = Path(job.workspace_path).resolve()
        ws = ResolvedWorkspace(
            workspace_id=job.workspace_id or compute_workspace_id(ws_path),
            workspace_path=ws_path,
            project_name=ws_path.name or str(ws_path),
        )

        execution_mode: ExecutionMode = (
            "workspace_edit" if job.job_type == "workspace_edit" else "read_only"
        )
        run_cwd = ws_path
        repo_root: Path | None = None
        wt_path: Path | None = None
        wt_branch: str | None = None
        base_sha = job.base_sha

        try:
            if self._check_cancelled_in_db(job.id):
                final_job = self.service.get_dispatch_job(None, job.id)
                notify_dispatch_job_finished(final_job, enabled=cfg.worker.desktop_notifications)
                return final_job

            if job.job_type == "workspace_verify":
                watcher_stop = threading.Event()

                def _verify_cancel_poller() -> None:
                    while not watcher_stop.is_set() and not cancel_ev.is_set():
                        if self._stop_event.is_set() or self._check_cancelled_in_db(job.id):
                            cancel_ev.set()
                            return
                        watcher_stop.wait(0.25)

                v_watcher = threading.Thread(target=_verify_cancel_poller, daemon=True)
                v_watcher.start()
                try:
                    return self._execute_workspace_verify_job(job, ws, ws_path, cfg, cancel_ev)
                finally:
                    watcher_stop.set()
                    v_watcher.join(timeout=1.0)

            # Setup isolated Git worktree for workspace_edit jobs
            if execution_mode == "workspace_edit":
                repo_root, resolved_sha = validate_git_workspace(ws_path, job.base_ref or "HEAD")
                base_sha = base_sha or resolved_sha
                wt_path, wt_branch = create_job_worktree(
                    repo_root=repo_root,
                    worktrees_dir=self.service.paths.worktrees_dir,
                    workspace_id=ws.workspace_id,
                    job_id=job.id,
                    base_sha=base_sha,
                )
                run_cwd = wt_path
                now = utc_now_iso()
                self.service.db.run_write(
                    lambda conn: conn.execute(
                        """
                        UPDATE dispatch_jobs
                        SET base_sha = ?, worktree_path = ?, worktree_branch = ?,
                            worktree_status = 'active', updated_at = ?
                        WHERE id = ?
                        """,
                        (base_sha, str(wt_path), wt_branch, now, job.id),
                    )
                )

            adapter = get_provider_adapter(job.target_agent, self.service.provider_registry)

            # Background watcher to honor DB-level cancellation requests
            watcher_stop = threading.Event()

            def _cancel_poller() -> None:
                while not watcher_stop.is_set() and not cancel_ev.is_set():
                    if self._stop_event.is_set() or self._check_cancelled_in_db(job.id):
                        cancel_ev.set()
                        return
                    watcher_stop.wait(0.25)

            watcher = threading.Thread(target=_cancel_poller, daemon=True)
            watcher.start()
            try:
                run_res = adapter.run(
                    cwd=run_cwd,
                    prompt=job.prompt,
                    execution_mode=execution_mode,
                    model=job.model,
                    effort=job.effort,
                    timeout_seconds=cfg.worker.job_timeout_seconds,
                    cancel_event=cancel_ev,
                    on_subprocess_started=lambda _pid: self._mark_subprocess_started(job.id),
                )

                if not run_res.ok or cancel_ev.is_set() or self._check_cancelled_in_db(job.id):
                    # Auto-clean empty failed/cancelled worktree
                    wt_status = None
                    if execution_mode == "workspace_edit" and repo_root and wt_path:
                        wt_status = self._cleanup_if_empty_worktree(
                            repo_root, wt_path, wt_branch, base_sha
                        )
                    final_status = (
                        "cancelled"
                        if (run_res.error_code == "CANCELLED" or cancel_ev.is_set() or self._check_cancelled_in_db(job.id))
                        else "failed"
                    )
                    now = utc_now_iso()
                    self.service.db.run_write(
                        lambda conn: conn.execute(
                            """
                            UPDATE dispatch_jobs
                            SET status = ?, error_code = ?, error_message = ?,
                                worktree_status = COALESCE(?, worktree_status),
                                finished_at = ?, updated_at = ?
                            WHERE id = ? AND status = 'running'
                            """,
                            (
                                final_status,
                                run_res.error_code or ("CANCELLED" if final_status == "cancelled" else "PROVIDER_ERROR"),
                                run_res.error_message or ("Dispatch cancelled." if final_status == "cancelled" else "Dispatch failed."),
                                wt_status,
                                now,
                                now,
                                job.id,
                            ),
                        )
                    )
                    final_job = self.service.get_dispatch_job(None, job.id)
                    notify_dispatch_job_finished(final_job, enabled=cfg.worker.desktop_notifications)
                    return final_job

                # Finalize worktree if workspace_edit (watcher stays active through verification!)
                wt_commit_sha = None
                changed_files: list[str] = []
                diff_summary = None
                diff_patch = None
                wt_status = None
                verify_status = None
                verify_exit_code = None
                verify_output = None
                peer_review_job_id = None
                tests_touched = False
                verify_sha = None

                if execution_mode == "workspace_edit" and repo_root and wt_path and base_sha:
                    commit_res = finalize_job_worktree(
                        worktree_path=wt_path,
                        base_sha=base_sha,
                        agent_id=job.target_agent,
                        job_id=job.id,
                        max_diff_patch_bytes=cfg.worker.max_diff_patch_bytes,
                    )
                    if commit_res.has_changes:
                        wt_commit_sha = commit_res.commit_sha
                        changed_files = commit_res.changed_files
                        diff_summary = commit_res.diff_summary
                        diff_patch = commit_res.diff_patch
                        wt_status = "ready_for_review"
                        tests_touched = detect_tests_touched(changed_files)
                        verify_sha = wt_commit_sha

                        # Optional post-edit verification command inside the isolated worktree
                        if job.verify_command:
                            vres = run_worktree_verify_command(
                                worktree_path=wt_path,
                                command=job.verify_command,
                                timeout_seconds=min(cfg.worker.job_timeout_seconds, 300),
                                cancel_event=cancel_ev,
                            )
                            verify_status = vres.status
                            verify_exit_code = vres.exit_code
                            verify_output = vres.output
                            # Re-verify worktree stayed clean & at exact wt_commit_sha after running verify_command!
                            if verify_status == "passed" and wt_commit_sha:
                                try:
                                    _, post_wt_sha = detect_clean_git_head(wt_path)
                                    if post_wt_sha != wt_commit_sha:
                                        verify_status = "error"
                                        verify_exit_code = None
                                        verify_output = (
                                            f"{verify_output}\n\n[sift] Worktree HEAD changed during verification "
                                            f"({wt_commit_sha[:12]} -> {post_wt_sha[:12]})."
                                        ).strip()
                                except SiftError as wt_exc:
                                    verify_status = "error"
                                    verify_exit_code = None
                                    verify_output = (
                                        f"{verify_output}\n\n[sift] Worktree became dirty during verification: {wt_exc.message}"
                                    ).strip()

                        if cancel_ev.is_set() or self._check_cancelled_in_db(job.id):
                            final_job = self.service.get_dispatch_job(None, job.id)
                            notify_dispatch_job_finished(final_job, enabled=cfg.worker.desktop_notifications)
                            return final_job

                        # Optional pre-authorized 1-hop read-only peer review of the committed diff
                        if job.review_by:
                            try:
                                enriched_job = job.model_copy(
                                    update={
                                        "worktree_branch": wt_branch,
                                        "worktree_commit_sha": wt_commit_sha,
                                        "worktree_status": wt_status,
                                        "changed_files": changed_files,
                                        "diff_summary": diff_summary,
                                        "diff_patch": diff_patch,
                                    }
                                )
                                pr_job = self.service.enqueue_peer_review_for_edit_job(
                                    ws=ws,
                                    edit_job=enriched_job,
                                    diff_summary=diff_summary,
                                    diff_patch=diff_patch,
                                    changed_files=changed_files,
                                    verify_status=verify_status,
                                    verify_exit_code=verify_exit_code,
                                    verify_output=verify_output,
                                )
                                if pr_job is not None:
                                    peer_review_job_id = pr_job.id
                            except SiftError as pr_exc:
                                log_event(
                                    logger,
                                    logging.WARNING,
                                    "Auto peer review enqueue failed",
                                    job_id=job.id,
                                    review_by=job.review_by,
                                    error=str(pr_exc),
                                )
                    else:
                        # Clean up empty no-op worktree automatically
                        remove_job_worktree(repo_root, wt_path, wt_branch, delete_branch=True)
                        diff_summary = commit_res.diff_summary
                        diff_patch = ""
                        wt_status = "cleaned"
                        if job.verify_command:
                            verify_status = "skipped"

                    # Append note to linked task history
                    if job.task_id:
                        self._append_task_edit_event(
                            ws=ws,
                            task_id=job.task_id,
                            actor=job.target_agent,
                            job_id=job.id,
                            branch=wt_branch,
                            commit_sha=wt_commit_sha,
                            changed_files=changed_files,
                            worktree_status=wt_status,
                            verify_status=verify_status,
                            verify_exit_code=verify_exit_code,
                            peer_review_job_id=peer_review_job_id,
                        )
            finally:
                watcher_stop.set()
                watcher.join(timeout=1.0)

            if cancel_ev.is_set() or self._check_cancelled_in_db(job.id):
                final_job = self.service.get_dispatch_job(None, job.id)
                notify_dispatch_job_finished(final_job, enabled=cfg.worker.desktop_notifications)
                return final_job

            # Post result back to Sift with idempotency key `dispatch:<job.id>`
            result_msg_id = self._record_job_result(
                ws=ws,
                job=job,
                response_text=run_res.response_text,
                wt_branch=wt_branch,
                wt_commit_sha=wt_commit_sha,
                changed_files=changed_files,
                diff_summary=diff_summary,
                wt_status=wt_status,
                verify_status=verify_status,
                verify_exit_code=verify_exit_code,
                verify_output=verify_output,
                peer_review_job_id=peer_review_job_id,
            )

            now = utc_now_iso()

            def _complete_job_tx(conn: sqlite3.Connection) -> None:
                cur = conn.execute(
                    """
                    UPDATE dispatch_jobs
                    SET status = 'completed',
                        result_message_id = ?,
                        result_summary = ?,
                        worktree_commit_sha = ?,
                        worktree_status = COALESCE(?, worktree_status),
                        changed_files_json = ?,
                        diff_summary = ?,
                        diff_patch = ?,
                        verify_status = ?,
                        verify_exit_code = ?,
                        verify_output = ?,
                        peer_review_job_id = ?,
                        tests_touched = ?,
                        verify_sha = ?,
                        finished_at = ?,
                        updated_at = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (
                        result_msg_id,
                        run_res.response_text[:4000],
                        wt_commit_sha,
                        wt_status,
                        json.dumps(changed_files),
                        diff_summary,
                        diff_patch,
                        verify_status,
                        verify_exit_code,
                        verify_output,
                        peer_review_job_id,
                        1 if tests_touched else 0,
                        verify_sha,
                        now,
                        now,
                        job.id,
                    ),
                )
                # Guarded peer verdict propagation: check job transitioned cleanly, edit not discarded, epoch matches, & reviewer independent!
                if cur.rowcount == 1 and job.reviewed_edit_job_id and job.task_id:
                    parsed_verdict = self.service.parse_peer_review_verdict(run_res.response_text)
                    if parsed_verdict:
                        ej = conn.execute(
                            "SELECT target_agent, worktree_status, task_proof_epoch FROM dispatch_jobs WHERE id = ?",
                            (job.reviewed_edit_job_id,),
                        ).fetchone()
                        tr = conn.execute(
                            "SELECT status, owner, created_by, proof_epoch FROM tasks WHERE id = ? AND workspace_id = ?",
                            (job.task_id, ws.workspace_id),
                        ).fetchone()
                        if ej is not None and tr is not None:
                            wt_ok = str(ej["worktree_status"] or "") not in {"discarded", "cleaned"}
                            ej_epoch = ej["task_proof_epoch"] if ej["task_proof_epoch"] is not None else job.task_proof_epoch
                            epoch_ok = ej_epoch is None or int(ej_epoch) == int(tr["proof_epoch"] or 1)
                            excluded = {x for x in (tr["owner"], tr["created_by"], ej["target_agent"]) if x}
                            independent_ok = parsed_verdict in {"request_changes", "reject"} or job.target_agent not in excluded
                            if wt_ok and epoch_ok and independent_ok and tr["status"] != "cancelled":
                                conn.execute(
                                    """
                                    UPDATE tasks
                                    SET peer_verdict = ?, peer_reviewer = ?, peer_review_id = ?, updated_at = ?
                                    WHERE id = ? AND workspace_id = ?
                                    """,
                                    (parsed_verdict, job.target_agent, job.id, now, job.task_id, ws.workspace_id),
                                )

            self.service.db.run_write(_complete_job_tx)
            completed_job = self.service.get_dispatch_job(None, job.id)
            notify_dispatch_job_finished(completed_job, enabled=cfg.worker.desktop_notifications)
            return completed_job

        except Exception as exc:
            log_event(logger, logging.ERROR, "Dispatch job raised exception", job_id=job.id, error=str(exc))
            wt_status = None
            if execution_mode == "workspace_edit" and repo_root and wt_path:
                wt_status = self._cleanup_if_empty_worktree(repo_root, wt_path, wt_branch, base_sha)
            now = utc_now_iso()
            err_code = exc.code if isinstance(exc, SiftError) else "WORKER_EXCEPTION"
            err_msg = exc.message if isinstance(exc, SiftError) else str(exc)
            self.service.db.run_write(
                lambda conn: (
                    conn.execute(
                        """
                        UPDATE dispatch_jobs
                        SET status = 'failed', error_code = ?, error_message = ?,
                            worktree_status = COALESCE(?, worktree_status),
                            finished_at = ?, updated_at = ?
                        WHERE id = ? AND status = 'running'
                        """,
                        (err_code, err_msg, wt_status, now, now, job.id),
                    ),
                    conn.execute(
                        """
                        UPDATE tasks SET check_status = 'error', updated_at = ?
                        WHERE id = ? AND check_status = 'pending'
                          AND (? IS NULL OR proof_epoch = ?)
                          AND NOT EXISTS (
                              SELECT 1 FROM dispatch_jobs
                              WHERE task_id = ? AND job_type = 'workspace_verify'
                                AND id != ? AND status IN ('queued', 'running')
                          )
                        """,
                        (now, job.task_id, job.task_proof_epoch, job.task_proof_epoch, job.task_id, job.id),
                    )
                    if job.job_type == "workspace_verify" and job.task_id
                    else None,
                )
            )
            return self.service.get_dispatch_job(None, job.id)
        finally:
            with self._active_lock:
                self._active_cancels.pop(job.id, None)

    def _execute_workspace_verify_job(
        self,
        job: DispatchJobRecord,
        ws: ResolvedWorkspace,
        ws_path: Path,
        cfg: Any,
        cancel_ev: threading.Event,
    ) -> DispatchJobRecord:
        """Execute a trusted, human-configured verification command on a clean Git commit SHA atomically."""
        expected_sha = (job.verify_sha or job.base_sha or "").strip()
        verify_cmd = (job.verify_command or "").strip()
        if not verify_cmd:
            raise SiftError("VALIDATION_ERROR", "workspace_verify job has no verify_command.")

        # Re-validate live workspace authorization and configured trusted command at execution time!
        if not cfg.worker.enabled or not self.service._is_workspace_allowlisted_for_worker(ws_path, cfg):
            msg = f"Workspace '{ws_path}' is no longer authorized for worker verification."
            self.service.finalize_workspace_verify_atomic(
                ws=ws,
                job_id=job.id,
                task_id=job.task_id,
                requested_by=job.requested_by,
                verify_sha=None,
                verify_command=verify_cmd,
                verify_status="error",
                verify_exit_code=None,
                verify_output=msg,
                result_summary=msg,
                check_evidence_id=None,
                tests_touched=False,
                touched_files=[],
                resolution_summary=job.prompt,
                error_code="DISPATCH_POLICY_ERROR",
                error_message=msg,
            )
            return self.service.get_dispatch_job(None, job.id)

        current_trusted_cmd = self.service.resolve_workspace_verify_command(ws)
        if not current_trusted_cmd or current_trusted_cmd != verify_cmd:
            msg = "Configured workspace verify command changed or was cleared before verification ran."
            self.service.finalize_workspace_verify_atomic(
                ws=ws,
                job_id=job.id,
                task_id=job.task_id,
                requested_by=job.requested_by,
                verify_sha=None,
                verify_command=verify_cmd,
                verify_status="superseded",
                verify_exit_code=None,
                verify_output=msg,
                result_summary=msg,
                check_evidence_id=None,
                tests_touched=False,
                touched_files=[],
                resolution_summary=job.prompt,
                error_code="VERIFY_COMMAND_CHANGED",
                error_message=msg,
            )
            return self.service.get_dispatch_job(None, job.id)

        # Confirm working tree is still clean and HEAD still matches the exact SHA requested
        try:
            _, actual_head_sha = detect_clean_git_head(ws_path)
            if expected_sha and actual_head_sha != expected_sha:
                msg = f"HEAD moved from {expected_sha[:12]} to {actual_head_sha[:12]} before verification ran."
                self.service.finalize_workspace_verify_atomic(
                    ws=ws,
                    job_id=job.id,
                    task_id=job.task_id,
                    requested_by=job.requested_by,
                    verify_sha=None,
                    verify_command=verify_cmd,
                    verify_status="superseded",
                    verify_exit_code=None,
                    verify_output=msg,
                    result_summary=msg,
                    check_evidence_id=None,
                    tests_touched=False,
                    touched_files=[],
                    resolution_summary=job.prompt,
                    error_code="HEAD_MOVED",
                    error_message=msg,
                )
                return self.service.get_dispatch_job(None, job.id)
            verify_sha = actual_head_sha
        except SiftError as exc:
            self.service.finalize_workspace_verify_atomic(
                ws=ws,
                job_id=job.id,
                task_id=job.task_id,
                requested_by=job.requested_by,
                verify_sha=None,
                verify_command=verify_cmd,
                verify_status="error",
                verify_exit_code=None,
                verify_output=exc.message,
                result_summary=exc.message,
                check_evidence_id=None,
                tests_touched=False,
                touched_files=[],
                resolution_summary=job.prompt,
                error_code=exc.code,
                error_message=exc.message,
            )
            return self.service.get_dispatch_job(None, job.id)

        touched_files = changed_files_for_commit(ws_path, verify_sha)
        tests_touched = detect_tests_touched(touched_files)

        self._mark_subprocess_started(job.id)
        vres = run_worktree_verify_command(
            worktree_path=ws_path,
            command=verify_cmd,
            timeout_seconds=min(cfg.worker.job_timeout_seconds, 300),
            cancel_event=cancel_ev,
        )

        # Re-verify checkout cleanliness and HEAD SHA AFTER command execution so mid-run mutations never earn verified@sha!
        final_status = vres.status
        final_exit_code = vres.exit_code
        final_output = vres.output
        final_err_code: str | None = None
        final_err_msg: str | None = None
        if final_status == "passed":
            try:
                _, post_head_sha = detect_clean_git_head(ws_path)
                if post_head_sha != verify_sha:
                    final_status = "error"
                    final_exit_code = None
                    final_err_code = "CHECKOUT_MUTATED_DURING_VERIFY"
                    final_err_msg = f"HEAD changed during verification ({verify_sha[:12]} -> {post_head_sha[:12]})."
                    final_output = f"{final_output}\n\n[sift] {final_err_msg}".strip()
            except SiftError as post_exc:
                final_status = "error"
                final_exit_code = None
                final_err_code = "CHECKOUT_MUTATED_DURING_VERIFY"
                final_err_msg = f"Working tree became dirty during verification: {post_exc.message}"
                final_output = f"{final_output}\n\n[sift] {final_err_msg}".strip()

        # Attach immutable worker-verified evidence snippet
        ev_id: str | None = None
        ev_content = final_output.strip() or f"(no output; exit_code={final_exit_code}, status={final_status})"
        try:
            att = self.service.attach_evidence(
                ws=ws,
                actor="worker",
                kind="test_output",
                title=f"Worker verify ({final_status}) @{verify_sha[:7]}: {verify_cmd[:60]}",
                content=ev_content,
                command=verify_cmd,
                exit_code=final_exit_code,
                tags=["worker-verify", final_status, f"sha:{verify_sha[:12]}"],
                task_id=job.task_id,
                thread_id=job.thread_id,
                deduplicate=False,
                verified_by_worker=True,
            )
            ev_id = att["evidence"].id
        except Exception as ev_exc:
            log_event(logger, logging.WARNING, "Failed to attach worker verify evidence", job_id=job.id, error=str(ev_exc))

        summary = (
            f"Worker verification {final_status.upper()} (exit={final_exit_code}, {vres.duration_seconds}s) "
            f"at {verify_sha[:12]} via `{verify_cmd}`"
            + (" [tests touched]" if tests_touched else "")
        )
        self.service.finalize_workspace_verify_atomic(
            ws=ws,
            job_id=job.id,
            task_id=job.task_id,
            requested_by=job.requested_by,
            verify_sha=verify_sha if final_status == "passed" else None,
            verify_command=verify_cmd,
            verify_status=final_status,
            verify_exit_code=final_exit_code,
            verify_output=final_output,
            result_summary=summary,
            check_evidence_id=ev_id,
            tests_touched=tests_touched,
            touched_files=touched_files,
            resolution_summary=job.prompt,
            error_code=final_err_code,
            error_message=final_err_msg,
        )

        completed_job = self.service.get_dispatch_job(None, job.id)
        notify_dispatch_job_finished(completed_job, enabled=cfg.worker.desktop_notifications)
        return completed_job

    def _cleanup_if_empty_worktree(
        self,
        repo_root: Path,
        wt_path: Path,
        wt_branch: str | None,
        base_sha: str | None,
    ) -> str:
        try:
            if wt_path.exists() and base_sha:
                from sift.worktree import _run_git

                st = _run_git(["status", "--porcelain"], cwd=wt_path)
                hd = _run_git(["rev-parse", "HEAD"], cwd=wt_path)
                if not st.stdout.strip() and hd.stdout.strip() == base_sha:
                    remove_job_worktree(repo_root, wt_path, wt_branch, delete_branch=True)
                    return "cleaned"
        except Exception:
            pass
        return "failed_preserved"

    def _append_task_edit_event(
        self,
        ws: ResolvedWorkspace,
        task_id: str,
        actor: str,
        job_id: str,
        branch: str | None,
        commit_sha: str | None,
        changed_files: list[str],
        worktree_status: str,
        verify_status: str | None = None,
        verify_exit_code: int | None = None,
        peer_review_job_id: str | None = None,
    ) -> None:
        self.service.db.run_write(
            lambda conn: self.service._record_task_event(
                conn,
                task_id,
                ws.workspace_id,
                actor,
                "worktree_edit_completed",
                {
                    "job_id": job_id,
                    "worktree_branch": branch,
                    "worktree_commit_sha": commit_sha,
                    "changed_files": changed_files,
                    "worktree_status": worktree_status,
                    "verify_status": verify_status,
                    "verify_exit_code": verify_exit_code,
                    "peer_review_job_id": peer_review_job_id,
                },
            )
        )

    def _record_job_result(
        self,
        ws: ResolvedWorkspace,
        job: DispatchJobRecord,
        response_text: str,
        wt_branch: str | None,
        wt_commit_sha: str | None,
        changed_files: list[str],
        diff_summary: str | None,
        wt_status: str | None,
        verify_status: str | None = None,
        verify_exit_code: int | None = None,
        verify_output: str | None = None,
        peer_review_job_id: str | None = None,
    ) -> str:
        idemp_key = f"dispatch:{job.id}"

        # If linked to a sealed independent review, keep visibility sealed on message too!
        vis_state = "visible"
        if job.review_request_id:
            with self.service.db.read_connection() as conn:
                rrow = conn.execute(
                    "SELECT visibility_state FROM review_requests WHERE id = ?",
                    (job.review_request_id,),
                ).fetchone()
                if rrow is not None and rrow["visibility_state"] == "sealed":
                    vis_state = "sealed"

            # Record formal review submission for independent_review jobs when applicable
            if job.job_type == "independent_review":
                try:
                    parsed_verdict = self.service.parse_peer_review_verdict(response_text) or "needs_discussion"
                    parsed_sev = "major" if parsed_verdict in {"request_changes", "reject"} else "info"
                    self.service.submit_review(
                        ws=ws,
                        reviewer=job.target_agent,
                        review_request_id=job.review_request_id,
                        verdict=parsed_verdict,
                        summary=response_text,
                        severity=parsed_sev,
                        confidence=0.7,
                    )
                    # Re-check visibility in case submitting revealed the review
                    with self.service.db.read_connection() as conn:
                        rrow2 = conn.execute(
                            "SELECT visibility_state FROM review_requests WHERE id = ?",
                            (job.review_request_id,),
                        ).fetchone()
                        if rrow2 is not None:
                            vis_state = rrow2["visibility_state"]
                except SiftError:
                    pass

        body_parts = [response_text.strip() or "(empty response)"]
        if job.job_type == "workspace_edit":
            meta_lines = [
                "",
                "---",
                f"Worktree Edit Job: `{job.id}` ({wt_status})",
            ]
            if wt_branch and wt_commit_sha:
                meta_lines.extend(
                    [
                        f"- Branch: `{wt_branch}`",
                        f"- Commit: `{wt_commit_sha}`",
                        f"- Changed files ({len(changed_files)}): {', '.join(changed_files)}",
                    ]
                )
                if job.verify_command:
                    meta_lines.append(
                        f"- Verification (`{job.verify_command}`): **{verify_status}** (exit={verify_exit_code})"
                    )
                    if verify_output:
                        snippet = verify_output.strip().splitlines()[-8:]
                        meta_lines.append("  ```text\n  " + "\n  ".join(snippet) + "\n  ```")
                if peer_review_job_id:
                    meta_lines.append(
                        f"- Automated peer review queued: `{peer_review_job_id}` (reviewer: `{job.review_by}`)"
                    )
                meta_lines.extend(
                    [
                        f"- Inspect diff: `sift worker diff {job.id}`",
                        f"- Merge safely: `sift worker merge {job.id}`",
                        f"- Discard: `sift worker discard {job.id}`",
                    ]
                )
            elif diff_summary:
                meta_lines.append(f"- Result: {diff_summary}")
            body_parts.append("\n".join(meta_lines))
        elif job.reviewed_edit_job_id:
            body_parts.append(
                f"\n---\nPeer review of edit job `{job.reviewed_edit_job_id}` "
                f"(inspect diff: `sift worker diff {job.reviewed_edit_job_id}`, "
                f"merge: `sift worker merge {job.reviewed_edit_job_id}`)"
            )

        msg_res = self.service.send_message(
            ws=ws,
            sender=job.target_agent,
            recipients=[job.requested_by],
            body="\n".join(body_parts),
            subject=f"Dispatch result ({job.job_type}): {job.id}",
            thread_id=job.thread_id,
            kind="dispatch_result",
            correlation_id=job.root_request_id,
            idempotency_key=idemp_key,
            visibility_state=vis_state,
            review_request_id=job.review_request_id,
        )
        return msg_res["message"].id

    # ---- Worker Run Modes ----

    def run_once(self) -> list[DispatchJobRecord]:
        """Run recovery then drain all currently queued jobs once (bounded concurrency)."""
        self.recover_stale_jobs()
        cfg = self.service.reload_config()
        completed: list[DispatchJobRecord] = []
        with ThreadPoolExecutor(max_workers=cfg.worker.max_concurrent_jobs) as pool:
            while not self._stop_event.is_set():
                claimed = self._claim_next_jobs(cfg.worker.max_concurrent_jobs)
                if not claimed:
                    break
                futures = [pool.submit(self.execute_job, j) for j in claimed]
                for fut in futures:
                    completed.append(fut.result())
        return completed

    def run_forever(self, write_pid: bool = True) -> None:
        """Run the background polling loop until SIGTERM/SIGINT."""
        if write_pid:
            atomic_write_text(self.service.paths.worker_pid_path, f"{os.getpid()}\n")

        prev_handlers: dict[int, Any] = {}

        def _handle_signal(signum: int, _frame: Any) -> None:
            log_event(logger, logging.INFO, "Worker received shutdown signal", signum=signum)
            self.request_stop()

        if threading.current_thread() is threading.main_thread():
            for sig_name in ("SIGINT", "SIGTERM"):
                sig = getattr(signal, sig_name, None)
                if sig is not None:
                    try:
                        prev_handlers[sig] = signal.getsignal(sig)
                        signal.signal(sig, _handle_signal)
                    except (ValueError, OSError):
                        pass

        try:
            self.recover_stale_jobs()
            cfg = self.service.reload_config()
            log_event(
                logger,
                logging.INFO,
                "Sift dispatch worker started",
                pid=os.getpid(),
                max_concurrent_jobs=cfg.worker.max_concurrent_jobs,
            )
            in_flight: dict[Future[DispatchJobRecord], str] = {}
            with ThreadPoolExecutor(max_workers=cfg.worker.max_concurrent_jobs) as pool:
                while not self._stop_event.is_set():
                    cfg = self.service.reload_config()
                    # Reap completed futures
                    done_futs = [f for f in in_flight if f.done()]
                    for f in done_futs:
                        jid = in_flight.pop(f)
                        try:
                            f.result()
                        except Exception as exc:
                            log_event(logger, logging.ERROR, "Job future failed", job_id=jid, error=str(exc))

                    slots = max(0, cfg.worker.max_concurrent_jobs - len(in_flight))
                    if slots > 0 and cfg.worker.enabled:
                        claimed = self._claim_next_jobs(slots)
                        for job in claimed:
                            in_flight[pool.submit(self.execute_job, job)] = job.id

                    self._stop_event.wait(cfg.worker.poll_interval_seconds)

                # Wait briefly for cancelled tasks to terminate cleanly
                for f in list(in_flight):
                    try:
                        f.result(timeout=10.0)
                    except Exception:
                        pass
        finally:
            if write_pid and self.service.paths.worker_pid_path.exists():
                try:
                    pid_txt = self.service.paths.worker_pid_path.read_text(encoding="utf-8").strip()
                    if pid_txt == str(os.getpid()):
                        self.service.paths.worker_pid_path.unlink()
                except OSError:
                    pass
            for sig, handler in prev_handlers.items():
                try:
                    signal.signal(sig, handler)
                except (ValueError, OSError):
                    pass
