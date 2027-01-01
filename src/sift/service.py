"""Core domain logic for Sift, strictly decoupled from MCP stdio, CLI, and background worker."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sift.catalog import ModelCatalogService
from sift.config import ALL_JOB_TYPES, ALLOWED_PROVIDERS, SiftConfig, load_config
from sift.db import Database
from sift.errors import ErrorCode, SiftError
from sift.models import (
    AgentSessionRecord,
    ConsensusRecord,
    DecisionRecord,
    DispatchJobRecord,
    EscalationRecord,
    EvidenceSnippetRecord,
    FileLeaseRecord,
    FindingRecord,
    HandoffRecord,
    MessageRecord,
    ModelProfileRecord,
    ObjectionRecord,
    ProjectContextRecord,
    ReviewRequestRecord,
    ReviewSubmissionRecord,
    TaskEventRecord,
    TaskRecord,
    utc_now_iso,
)
from sift.notifications import notify_review_revealed
from sift.paths import SiftPaths, atomic_write_text
from sift.providers import ProviderAdapter, default_provider_registry
from sift.workspace import (
    ResolvedWorkspace,
    canonicalize_path,
    is_path_within,
    normalize_relative_path,
)
from sift.worktree import (
    detect_git_head_info,
    merge_job_branch,
    parse_and_validate_verify_command,
    remove_job_worktree,
    validate_git_workspace,
)

VALID_PRIORITIES = {"low", "normal", "high", "urgent"}
VALID_EPISTEMIC_TYPES = {"observation", "verified_fact", "assumption", "hypothesis"}
VALID_VERDICTS = {
    "approve",
    "approve_with_comments",
    "request_changes",
    "reject",
    "abstain",
    "needs_discussion",
}
VALID_SEVERITIES = {"info", "minor", "major", "critical", "blocker"}
SEVERITY_RANK = {"info": 0, "minor": 1, "major": 2, "critical": 3, "blocker": 4}
APPROVE_VERDICTS = {"approve", "approve_with_comments"}
CHANGE_VERDICTS = {"request_changes", "reject"}
VALID_EVIDENCE_KINDS = {
    "log",
    "stack_trace",
    "diff",
    "benchmark",
    "test_output",
    "command_output",
    "code_excerpt",
    "note",
}
MAX_EVIDENCE_BYTES = 131_072  # 128 KiB UTF-8 cap so SQLite + Git sync stay fast and portable


def compute_review_digest(submissions: list[ReviewSubmissionRecord]) -> dict[str, Any]:
    """Deterministically summarize agreement, split verdicts, hotspots, and risk across revealed review submissions."""
    if not submissions:
        return {
            "outcome": "no_submissions",
            "is_split": False,
            "has_high_severity": False,
            "highest_severity": "info",
            "severity_gap": False,
            "confidence_min": None,
            "confidence_max": None,
            "confidence_spread": 0.0,
            "verdict_counts": {},
            "reviewer_matrix": [],
            "convergent_hotspots": [],
            "solo_file_refs": [],
            "unresolved_concerns": [],
            "alternative_implementations": [],
            "summary_text": "No review submissions recorded.",
        }

    verdict_counts: dict[str, int] = {}
    reviewer_matrix: list[dict[str, Any]] = []
    sev_ranks: list[int] = []
    confidences: list[float] = []
    path_reviewers: dict[str, set[str]] = {}
    path_lines: dict[str, list[str]] = {}
    unresolved: list[dict[str, str]] = []
    alternatives: list[dict[str, str]] = []

    for sub in submissions:
        verdict_counts[sub.verdict] = verdict_counts.get(sub.verdict, 0) + 1
        sev_rank = SEVERITY_RANK.get(sub.severity, 0)
        sev_ranks.append(sev_rank)
        confidences.append(float(sub.confidence))
        reviewer_matrix.append(
            {
                "reviewer": sub.reviewer,
                "verdict": sub.verdict,
                "severity": sub.severity,
                "confidence": round(float(sub.confidence), 3),
            }
        )
        for ref in sub.file_refs:
            if not isinstance(ref, dict):
                continue
            raw_path = str(ref.get("path") or ref.get("file") or "").strip().replace("\\", "/")
            if raw_path.startswith("./"):
                raw_path = raw_path[2:]
            if not raw_path:
                continue
            path_reviewers.setdefault(raw_path, set()).add(sub.reviewer)
            line_val = ref.get("lines") or ref.get("line") or ref.get("start_line")
            if line_val is not None:
                path_lines.setdefault(raw_path, []).append(f"{sub.reviewer}:{line_val}")
        for concern in sub.unresolved_concerns:
            if concern and str(concern).strip():
                unresolved.append({"reviewer": sub.reviewer, "concern": str(concern).strip()})
        for alt in sub.alternative_implementations:
            if alt and str(alt).strip():
                alternatives.append({"reviewer": sub.reviewer, "alternative": str(alt).strip()})

    max_sev_rank = max(sev_ranks)
    min_sev_rank = min(sev_ranks)
    highest_severity = next(
        (name for name, rank in SEVERITY_RANK.items() if rank == max_sev_rank),
        "info",
    )
    has_high_severity = max_sev_rank >= SEVERITY_RANK["critical"]

    non_abstain = [s.verdict for s in submissions if s.verdict != "abstain"]
    is_split = False
    if len(submissions) == 1:
        outcome = "single_submission"
    elif not non_abstain:
        outcome = "abstained"
    elif all(v in APPROVE_VERDICTS for v in non_abstain):
        outcome = "unanimous_approve"
    elif all(v in CHANGE_VERDICTS for v in non_abstain):
        outcome = "unanimous_changes"
    elif all(v == "needs_discussion" for v in non_abstain):
        outcome = "needs_discussion"
    else:
        outcome = "split_verdict"
        is_split = True

    severity_gap = len(submissions) >= 2 and (
        (max_sev_rank - min_sev_rank >= 2) or (is_split and max_sev_rank >= SEVERITY_RANK["major"])
    )

    conf_min = round(min(confidences), 3)
    conf_max = round(max(confidences), 3)
    conf_spread = round(conf_max - conf_min, 3)

    convergent_hotspots: list[dict[str, Any]] = []
    solo_file_refs: list[dict[str, Any]] = []
    for fpath, rev_set in sorted(path_reviewers.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        sorted_revs = sorted(rev_set)
        if len(sorted_revs) >= 2:
            convergent_hotspots.append(
                {
                    "path": fpath,
                    "reviewers": sorted_revs,
                    "count": len(sorted_revs),
                    "lines": path_lines.get(fpath, []),
                }
            )
        else:
            solo_file_refs.append(
                {
                    "path": fpath,
                    "reviewer": sorted_revs[0],
                    "lines": path_lines.get(fpath, []),
                }
            )

    matrix_str = ", ".join(
        f"{m['reviewer']}={m['verdict']}({m['severity']}, conf={m['confidence']:.2f})"
        for m in reviewer_matrix
    )
    summary_lines = [
        f"Outcome: {outcome} | Max severity: {highest_severity} | Reviewers: {matrix_str}"
    ]
    if convergent_hotspots:
        hs = ", ".join(f"{h['path']} ({','.join(h['reviewers'])})" for h in convergent_hotspots[:5])
        summary_lines.append(f"Convergent hotspots (independently flagged by 2+ reviewers): {hs}")
    if unresolved:
        summary_lines.append(f"Unresolved concerns: {len(unresolved)}")

    return {
        "outcome": outcome,
        "is_split": is_split,
        "has_high_severity": has_high_severity,
        "highest_severity": highest_severity,
        "severity_gap": severity_gap,
        "confidence_min": conf_min,
        "confidence_max": conf_max,
        "confidence_spread": conf_spread,
        "verdict_counts": verdict_counts,
        "reviewer_matrix": reviewer_matrix,
        "convergent_hotspots": convergent_hotspots,
        "solo_file_refs": solo_file_refs,
        "unresolved_concerns": unresolved,
        "alternative_implementations": alternatives,
        "summary_text": "\n".join(summary_lines),
    }
VALID_VOTES = {"approve", "reject", "abstain", "approve_with_conditions"}
TERMINAL_JOB_STATUSES = {
    "completed",
    "failed",
    "cancelled",
    "ambiguous_review_required",
}


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _parse_iso(ts: str) -> datetime:
    cleaned = ts.replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_pid_alive(pid: int) -> bool:
    """Cross-platform check whether a local OS PID is alive."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False


class SiftService:
    """Single source of truth for all Sift collaboration workflows."""

    def __init__(
        self,
        paths: SiftPaths,
        config: SiftConfig | None = None,
        db: Database | None = None,
        catalog: ModelCatalogService | None = None,
        provider_registry: dict[str, ProviderAdapter] | None = None,
        home_dir: Path | None = None,
    ) -> None:
        self.paths = paths
        self.paths.ensure_all()
        self._config = config or load_config(self.paths.config_path, create_if_missing=True)
        self.db = db or Database(
            self.paths.db_path,
            busy_timeout_ms=self._config.database.busy_timeout_ms,
            write_retry_attempts=self._config.database.write_retry_attempts,
            write_retry_base_ms=self._config.database.write_retry_base_ms,
        )
        self.db.initialize()
        self.catalog = catalog or ModelCatalogService(
            db=self.db,
            antigravity_cache_path=self.paths.antigravity_models_cache_path,
            home_dir=home_dir,
        )
        self.provider_registry = provider_registry or default_provider_registry()

    def reload_config(self) -> SiftConfig:
        """Reload config.json dynamically so live MCP servers pick up worker allowlist updates."""
        if self.paths.config_path.exists():
            self._config = load_config(self.paths.config_path, create_if_missing=False)
        return self._config

    @property
    def config(self) -> SiftConfig:
        return self._config

    def _notify_durable_write(self) -> None:
        """Schedule a non-blocking debounced Git auto-push if sync.auto_push is enabled."""
        try:
            cfg = self.reload_config()
            if cfg.sync.enabled and cfg.sync.auto_push and cfg.sync.remote_url:
                from sift.sync import schedule_auto_push

                schedule_auto_push(self.paths, cfg)
        except Exception:
            pass

    def _run_durable_write(self, fn):
        result = self.db.run_write(fn)
        self._notify_durable_write()
        return result

    # ---- Workspace & Participant helpers ----

    def ensure_workspace(self, conn: sqlite3.Connection, ws: ResolvedWorkspace) -> None:
        now = utc_now_iso()
        ws_path_str = str(ws.workspace_path)

        # If a legacy path-hashed workspace row exists for the same workspace_path under a
        # different workspace_id, migrate it cleanly to the portable workspace_id.
        existing_by_path = conn.execute(
            "SELECT workspace_id FROM workspaces WHERE workspace_path = ?",
            (ws_path_str,),
        ).fetchone()
        if existing_by_path is not None and existing_by_path["workspace_id"] != ws.workspace_id:
            old_id = existing_by_path["workspace_id"]
            existing_new = conn.execute(
                "SELECT workspace_id FROM workspaces WHERE workspace_id = ?",
                (ws.workspace_id,),
            ).fetchone()
            # Move path off old_id first so UNIQUE(workspace_path) stays valid during migration
            conn.execute(
                "UPDATE workspaces SET workspace_path = ? WHERE workspace_id = ?",
                (f"{ws_path_str}#migrating-{old_id}", old_id),
            )
            if existing_new is None:
                conn.execute(
                    """
                    INSERT INTO workspaces (workspace_id, workspace_path, project_name, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (ws.workspace_id, ws_path_str, ws.project_name, now, now),
                )
            else:
                conn.execute(
                    """
                    UPDATE workspaces
                    SET workspace_path = ?, project_name = ?, updated_at = ?
                    WHERE workspace_id = ?
                    """,
                    (ws_path_str, ws.project_name, now, ws.workspace_id),
                )

            # Re-point all workspace-scoped child tables from old_id -> ws.workspace_id
            for table in (
                "threads",
                "messages",
                "tasks",
                "task_events",
                "review_requests",
                "review_submissions",
                "objections",
                "consensus_requests",
                "consensus_votes",
                "escalations",
                "decisions",
                "findings",
                "agent_sessions",
                "file_leases",
                "dispatch_jobs",
            ):
                conn.execute(
                    f"UPDATE {table} SET workspace_id = ? WHERE workspace_id = ?",
                    (ws.workspace_id, old_id),
                )
            # Handle project_context (workspace_id is PRIMARY KEY)
            has_new_ctx = conn.execute(
                "SELECT 1 FROM project_context WHERE workspace_id = ?", (ws.workspace_id,)
            ).fetchone()
            if has_new_ctx is None:
                conn.execute(
                    "UPDATE project_context SET workspace_id = ? WHERE workspace_id = ?",
                    (ws.workspace_id, old_id),
                )
            else:
                conn.execute("DELETE FROM project_context WHERE workspace_id = ?", (old_id,))

            conn.execute("DELETE FROM workspaces WHERE workspace_id = ?", (old_id,))
            return

        conn.execute(
            """
            INSERT INTO workspaces (workspace_id, workspace_path, project_name, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(workspace_id) DO UPDATE SET
                workspace_path = excluded.workspace_path,
                project_name = excluded.project_name,
                updated_at = excluded.updated_at
            """,
            (ws.workspace_id, ws_path_str, ws.project_name, now, now),
        )

    def _ensure_thread(
        self,
        conn: sqlite3.Connection,
        ws: ResolvedWorkspace,
        thread_id: str | None,
        title: str,
        created_by: str,
    ) -> str:
        now = utc_now_iso()
        if thread_id:
            row = conn.execute(
                "SELECT id FROM threads WHERE id = ? AND workspace_id = ?",
                (thread_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(
                    ErrorCode.NOT_FOUND,
                    f"Thread '{thread_id}' not found in workspace '{ws.project_name}'.",
                    {"thread_id": thread_id, "workspace_id": ws.workspace_id},
                )
            conn.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (now, thread_id))
            return thread_id
        tid = _new_id("thr")
        conn.execute(
            """
            INSERT INTO threads (id, workspace_id, title, created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (tid, ws.workspace_id, title or "General discussion", created_by, now, now),
        )
        return tid

    def _auto_reveal_expired_reviews(self, conn: sqlite3.Connection, workspace_id: str) -> None:
        now = utc_now_iso()
        expired = conn.execute(
            """
            SELECT id FROM review_requests
            WHERE workspace_id = ?
              AND visibility_state = 'sealed'
              AND reveal_deadline IS NOT NULL
              AND reveal_deadline <= ?
            """,
            (workspace_id, now),
        ).fetchall()
        for row in expired:
            self._reveal_review_tx(conn, row["id"], revealed_by="system:deadline")

    def _reveal_review_tx(
        self,
        conn: sqlite3.Connection,
        review_id: str,
        revealed_by: str,
    ) -> dict[str, Any] | None:
        req = conn.execute(
            "SELECT * FROM review_requests WHERE id = ?",
            (review_id,),
        ).fetchone()
        was_sealed = req is not None and req["visibility_state"] == "sealed"

        now = utc_now_iso()
        conn.execute(
            """
            UPDATE review_requests
            SET visibility_state = 'visible', revealed_at = COALESCE(revealed_at, ?),
                revealed_by = COALESCE(revealed_by, ?), updated_at = ?
            WHERE id = ?
            """,
            (now, revealed_by, now, review_id),
        )
        conn.execute(
            """
            UPDATE review_submissions
            SET visibility_state = 'visible', updated_at = ?
            WHERE review_request_id = ?
            """,
            (now, review_id),
        )
        conn.execute(
            """
            UPDATE messages
            SET visibility_state = 'visible'
            WHERE review_request_id = ? AND visibility_state = 'sealed'
            """,
            (review_id,),
        )

        if not was_sealed or req is None:
            return None

        sub_rows = conn.execute(
            "SELECT * FROM review_submissions WHERE review_request_id = ? ORDER BY created_at ASC",
            (review_id,),
        ).fetchall()
        subs = [self._row_to_submission(sr) for sr in sub_rows]
        digest = compute_review_digest(subs)

        # Post idempotent reveal digest message into the review thread so peers & requester see divergences immediately
        idemp = f"review_reveal_digest:{review_id}"
        existing_msg = conn.execute(
            "SELECT id FROM messages WHERE workspace_id = ? AND idempotency_key = ?",
            (req["workspace_id"], idemp),
        ).fetchone()
        if existing_msg is None:
            mid = _new_id("msg")
            body_lines = [
                f"Blind review `{review_id}` revealed ({revealed_by}).",
                digest["summary_text"],
            ]
            if digest["unresolved_concerns"]:
                body_lines.append("Unresolved concerns:")
                for item in digest["unresolved_concerns"][:6]:
                    body_lines.append(f"- [{item['reviewer']}] {item['concern']}")
            if digest["is_split"] or digest["has_high_severity"]:
                body_lines.append(
                    "Note: Reviewers diverged or flagged critical/blocker issues. "
                    "Address concrete evidence in-thread or escalate deadlocks via `escalate_to_human`."
                )
            conn.execute(
                """
                INSERT INTO messages (
                    id, workspace_id, thread_id, sender, priority, kind, subject, body,
                    idempotency_key, visibility_state, review_request_id, created_at
                ) VALUES (?, ?, ?, 'system', ?, 'review_digest', ?, ?, ?, 'visible', ?, ?)
                """,
                (
                    mid,
                    req["workspace_id"],
                    req["thread_id"],
                    "high" if (digest["is_split"] or digest["has_high_severity"]) else "normal",
                    f"Blind review revealed ({digest['outcome']}): {req['title']}",
                    "\n".join(body_lines),
                    idemp,
                    review_id,
                    now,
                ),
            )
            reviewers = json.loads(req["reviewers_json"] or "[]")
            recipients = sorted({req["requested_by"], *reviewers})
            for rec in recipients:
                conn.execute(
                    "INSERT INTO message_recipients (message_id, recipient) VALUES (?, ?)",
                    (mid, rec),
                )

        return {"review_id": review_id, "title": req["title"], "digest": digest}

    def _can_see_sealed(self, actor: str, owner: str) -> bool:
        return actor == owner or self.reload_config().is_human_admin(actor)

    # =========================================================================
    # 1. MESSAGING (8 tools)
    # =========================================================================

    def send_message(
        self,
        ws: ResolvedWorkspace,
        sender: str,
        recipients: list[str],
        body: str,
        subject: str | None = None,
        thread_id: str | None = None,
        parent_message_id: str | None = None,
        priority: str = "normal",
        kind: str = "direct",
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        references: list[dict[str, Any]] | None = None,
        sender_session_id: str | None = None,
        visibility_state: str = "visible",
        review_request_id: str | None = None,
    ) -> dict[str, Any]:
        if priority not in VALID_PRIORITIES:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Invalid priority '{priority}'. Allowed: {sorted(VALID_PRIORITIES)}.",
            )
        if not body or not body.strip():
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Message body cannot be empty.")
        clean_recipients = sorted({r.strip() for r in recipients if r and r.strip()})
        if not clean_recipients:
            raise SiftError(ErrorCode.VALIDATION_ERROR, "At least one recipient is required.")

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self.ensure_workspace(conn, ws)
            if idempotency_key:
                existing = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE workspace_id = ? AND sender = ? AND idempotency_key = ?
                    """,
                    (ws.workspace_id, sender, idempotency_key),
                ).fetchone()
                if existing is not None:
                    return {
                        "message": self._row_to_message(conn, existing),
                        "deduplicated": True,
                    }

            resolved_thread_id = thread_id
            if parent_message_id:
                parent = conn.execute(
                    "SELECT thread_id FROM messages WHERE id = ? AND workspace_id = ?",
                    (parent_message_id, ws.workspace_id),
                ).fetchone()
                if parent is None:
                    raise SiftError(
                        ErrorCode.NOT_FOUND,
                        f"Parent message '{parent_message_id}' not found.",
                    )
                resolved_thread_id = parent["thread_id"]

            tid = self._ensure_thread(
                conn, ws, resolved_thread_id, subject or body[:80], sender
            )
            mid = _new_id("msg")
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO messages (
                    id, workspace_id, thread_id, parent_message_id, sender,
                    sender_session_id, subject, body, priority, kind,
                    correlation_id, idempotency_key, references_json,
                    visibility_state, review_request_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid,
                    ws.workspace_id,
                    tid,
                    parent_message_id,
                    sender,
                    sender_session_id,
                    subject,
                    body,
                    priority,
                    kind,
                    correlation_id,
                    idempotency_key,
                    json.dumps(references or []),
                    visibility_state,
                    review_request_id,
                    now,
                ),
            )
            for rec in clean_recipients:
                conn.execute(
                    "INSERT INTO message_recipients (message_id, recipient) VALUES (?, ?)",
                    (mid, rec),
                )
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (mid,)).fetchone()
            return {
                "message": self._row_to_message(conn, row),
                "deduplicated": False,
            }

        res = self.db.run_write(_tx)
        if not res.get("deduplicated"):
            self._notify_durable_write()
        return res

    def broadcast_message(
        self,
        ws: ResolvedWorkspace,
        sender: str,
        body: str,
        subject: str | None = None,
        thread_id: str | None = None,
        priority: str = "normal",
        include_human: bool = True,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        references: list[dict[str, Any]] | None = None,
        sender_session_id: str | None = None,
    ) -> dict[str, Any]:
        cfg = self.reload_config()
        recipients = [
            p.id
            for p in cfg.participants
            if p.id != sender and (include_human or p.role != "human_admin")
        ]
        if not recipients:
            recipients = [sender]
        return self.send_message(
            ws=ws,
            sender=sender,
            recipients=recipients,
            body=body,
            subject=subject,
            thread_id=thread_id,
            priority=priority,
            kind="broadcast",
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            references=references,
            sender_session_id=sender_session_id,
        )

    def reply_to_message(
        self,
        ws: ResolvedWorkspace,
        sender: str,
        message_id: str,
        body: str,
        recipients: list[str] | None = None,
        priority: str = "normal",
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        references: list[dict[str, Any]] | None = None,
        sender_session_id: str | None = None,
    ) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            parent = conn.execute(
                "SELECT * FROM messages WHERE id = ? AND workspace_id = ?",
                (message_id, ws.workspace_id),
            ).fetchone()
            if parent is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Message '{message_id}' not found.")
            if parent["visibility_state"] == "sealed" and not self._can_see_sealed(
                sender, parent["sender"]
            ):
                raise SiftError(
                    ErrorCode.SEALED_REVIEW_ERROR,
                    "Cannot reply to a sealed blind-review message before reveal.",
                )
            existing_recs = [
                r["recipient"]
                for r in conn.execute(
                    "SELECT recipient FROM message_recipients WHERE message_id = ?",
                    (message_id,),
                ).fetchall()
            ]
        target_recipients = recipients or sorted(
            {parent["sender"], *[r for r in existing_recs if r != sender]}
        )
        return self.send_message(
            ws=ws,
            sender=sender,
            recipients=target_recipients,
            body=body,
            subject=parent["subject"],
            thread_id=parent["thread_id"],
            parent_message_id=message_id,
            priority=priority,
            kind="reply",
            correlation_id=correlation_id or parent["correlation_id"],
            idempotency_key=idempotency_key,
            references=references,
            sender_session_id=sender_session_id,
        )

    def read_inbox(
        self,
        ws: ResolvedWorkspace,
        recipient: str,
        unread_only: bool = False,
        unacknowledged_only: bool = False,
        mark_read: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 200))
        offset = max(0, offset)

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self._auto_reveal_expired_reviews(conn, ws.workspace_id)
            is_admin = self.reload_config().is_human_admin(recipient)
            clauses = ["m.workspace_id = ?", "mr.recipient = ?"]
            params: list[Any] = [ws.workspace_id, recipient]
            if unread_only:
                clauses.append("mr.read_at IS NULL")
            if unacknowledged_only:
                clauses.append("mr.acknowledged_at IS NULL")
            if not is_admin:
                clauses.append("(m.visibility_state != 'sealed' OR m.sender = ?)")
                params.append(recipient)

            where = " AND ".join(clauses)
            total = conn.execute(
                f"""
                SELECT COUNT(*) AS c
                FROM messages m
                JOIN message_recipients mr ON mr.message_id = m.id
                WHERE {where}
                """,
                params,
            ).fetchone()["c"]

            rows = conn.execute(
                f"""
                SELECT m.*, mr.read_at AS r_read_at, mr.acknowledged_at AS r_ack_at
                FROM messages m
                JOIN message_recipients mr ON mr.message_id = m.id
                WHERE {where}
                ORDER BY m.created_at DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

            now = utc_now_iso()
            messages: list[MessageRecord] = []
            for row in rows:
                read_at = row["r_read_at"]
                if mark_read and read_at is None:
                    conn.execute(
                        """
                        UPDATE message_recipients
                        SET read_at = ?
                        WHERE message_id = ? AND recipient = ? AND read_at IS NULL
                        """,
                        (now, row["id"], recipient),
                    )
                    read_at = now
                messages.append(
                    self._row_to_message(
                        conn, row, read_at=read_at, acknowledged_at=row["r_ack_at"]
                    )
                )
            return {
                "recipient": recipient,
                "messages": messages,
                "total": int(total),
                "limit": limit,
                "offset": offset,
            }

        return self.db.run_write(_tx)

    def acknowledge_message(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        message_id: str,
    ) -> dict[str, Any]:
        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self._auto_reveal_expired_reviews(conn, ws.workspace_id)
            row = conn.execute(
                """
                SELECT m.*, mr.read_at AS r_read_at, mr.acknowledged_at AS r_ack_at
                FROM messages m
                JOIN message_recipients mr ON mr.message_id = m.id
                WHERE m.id = ? AND m.workspace_id = ? AND mr.recipient = ?
                """,
                (message_id, ws.workspace_id, actor),
            ).fetchone()
            if row is None:
                raise SiftError(
                    ErrorCode.NOT_FOUND,
                    f"Message '{message_id}' not found in '{actor}' inbox.",
                )
            if row["visibility_state"] == "sealed" and not self._can_see_sealed(
                actor, row["sender"]
            ):
                raise SiftError(
                    ErrorCode.SEALED_REVIEW_ERROR,
                    "Cannot acknowledge a sealed message before reveal.",
                )
            now = utc_now_iso()
            read_at = row["r_read_at"] or now
            ack_at = row["r_ack_at"] or now
            conn.execute(
                """
                UPDATE message_recipients
                SET read_at = COALESCE(read_at, ?),
                    acknowledged_at = COALESCE(acknowledged_at, ?)
                WHERE message_id = ? AND recipient = ?
                """,
                (read_at, ack_at, message_id, actor),
            )
            return {
                "message": self._row_to_message(
                    conn, row, read_at=read_at, acknowledged_at=ack_at
                ),
                "acknowledged": True,
            }

        return self._run_durable_write(_tx)

    def read_thread(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        thread_id: str,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 500))
        offset = max(0, offset)

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self._auto_reveal_expired_reviews(conn, ws.workspace_id)
            thread = conn.execute(
                "SELECT * FROM threads WHERE id = ? AND workspace_id = ?",
                (thread_id, ws.workspace_id),
            ).fetchone()
            if thread is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Thread '{thread_id}' not found.")

            is_admin = self.reload_config().is_human_admin(actor)
            params: list[Any] = [ws.workspace_id, thread_id]
            sealed_clause = ""
            if not is_admin:
                sealed_clause = "AND (visibility_state != 'sealed' OR sender = ?)"
                params.append(actor)

            hidden_count = 0
            if not is_admin:
                hidden_count = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) AS c FROM messages
                        WHERE workspace_id = ? AND thread_id = ?
                          AND visibility_state = 'sealed' AND sender != ?
                        """,
                        (ws.workspace_id, thread_id, actor),
                    ).fetchone()["c"]
                )

            rows = conn.execute(
                f"""
                SELECT * FROM messages
                WHERE workspace_id = ? AND thread_id = ? {sealed_clause}
                ORDER BY created_at ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

            msgs = [self._row_to_message(conn, r, viewer=actor) for r in rows]
            return {
                "thread": dict(thread),
                "messages": msgs,
                "sealed_hidden_count": hidden_count,
                "limit": limit,
                "offset": offset,
            }

        return self.db.run_write(_tx)

    def list_threads(
        self,
        ws: ResolvedWorkspace,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT t.*,
                       (SELECT COUNT(*) FROM messages m WHERE m.thread_id = t.id) AS message_count
                FROM threads t
                WHERE t.workspace_id = ?
                ORDER BY t.updated_at DESC
                LIMIT ? OFFSET ?
                """,
                (ws.workspace_id, limit, offset),
            ).fetchall()
        return {"threads": [dict(r) for r in rows], "limit": limit, "offset": offset}

    def search_messages(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        query: str,
        sender: str | None = None,
        thread_id: str | None = None,
        priority: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 200))
        offset = max(0, offset)
        like = f"%{query}%"

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self._auto_reveal_expired_reviews(conn, ws.workspace_id)
            is_admin = self.reload_config().is_human_admin(actor)
            clauses = [
                "workspace_id = ?",
                "(body LIKE ? OR COALESCE(subject, '') LIKE ?)",
            ]
            params: list[Any] = [ws.workspace_id, like, like]
            if sender:
                clauses.append("sender = ?")
                params.append(sender)
            if thread_id:
                clauses.append("thread_id = ?")
                params.append(thread_id)
            if priority:
                clauses.append("priority = ?")
                params.append(priority)
            if not is_admin:
                clauses.append("(visibility_state != 'sealed' OR sender = ?)")
                params.append(actor)

            where = " AND ".join(clauses)
            rows = conn.execute(
                f"""
                SELECT * FROM messages
                WHERE {where}
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            return {
                "query": query,
                "messages": [self._row_to_message(conn, r, viewer=actor) for r in rows],
                "limit": limit,
                "offset": offset,
            }

        return self.db.run_write(_tx)

    def wait_for_message(
        self,
        ws: ResolvedWorkspace,
        recipient: str,
        timeout_seconds: float = 30.0,
        thread_id: str | None = None,
        since: str | None = None,
        poll_interval: float = 0.25,
    ) -> dict[str, Any]:
        bounded_timeout = max(0.1, min(float(timeout_seconds), 120.0))
        deadline = time.monotonic() + bounded_timeout
        is_admin = self.reload_config().is_human_admin(recipient)

        while True:
            with self.db.read_connection() as conn:
                clauses = ["m.workspace_id = ?", "mr.recipient = ?", "mr.acknowledged_at IS NULL"]
                params: list[Any] = [ws.workspace_id, recipient]
                if thread_id:
                    clauses.append("m.thread_id = ?")
                    params.append(thread_id)
                if since:
                    clauses.append("m.created_at > ?")
                    params.append(since)
                if not is_admin:
                    clauses.append("(m.visibility_state != 'sealed' OR m.sender = ?)")
                    params.append(recipient)
                where = " AND ".join(clauses)
                rows = conn.execute(
                    f"""
                    SELECT m.*, mr.read_at AS r_read_at, mr.acknowledged_at AS r_ack_at
                    FROM messages m
                    JOIN message_recipients mr ON mr.message_id = m.id
                    WHERE {where}
                    ORDER BY m.created_at ASC
                    LIMIT 20
                    """,
                    params,
                ).fetchall()
                if rows:
                    return {
                        "timed_out": False,
                        "messages": [
                            self._row_to_message(
                                conn, r, read_at=r["r_read_at"], acknowledged_at=r["r_ack_at"]
                            )
                            for r in rows
                        ],
                    }

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"timed_out": True, "messages": []}
            time.sleep(min(poll_interval, remaining))

    def _row_to_message(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        read_at: str | None = None,
        acknowledged_at: str | None = None,
        viewer: str | None = None,
    ) -> MessageRecord:
        recs = conn.execute(
            "SELECT recipient, read_at, acknowledged_at FROM message_recipients WHERE message_id = ?",
            (row["id"],),
        ).fetchall()
        rec_names = [r["recipient"] for r in recs]
        if viewer and read_at is None and acknowledged_at is None:
            for r in recs:
                if r["recipient"] == viewer:
                    read_at = r["read_at"]
                    acknowledged_at = r["acknowledged_at"]
                    break
        return MessageRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            thread_id=row["thread_id"],
            parent_message_id=row["parent_message_id"],
            sender=row["sender"],
            sender_session_id=row["sender_session_id"],
            recipients=rec_names,
            subject=row["subject"],
            body=row["body"],
            priority=row["priority"],
            kind=row["kind"],
            correlation_id=row["correlation_id"],
            idempotency_key=row["idempotency_key"],
            references=json.loads(row["references_json"] or "[]"),
            visibility_state=row["visibility_state"],
            review_request_id=row["review_request_id"],
            created_at=row["created_at"],
            read_at=read_at,
            acknowledged_at=acknowledged_at,
        )

    # =========================================================================
    # 2. TASK MANAGEMENT (9 tools)
    # =========================================================================

    def _record_task_event(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        workspace_id: str,
        actor: str,
        event_type: str,
        details: dict[str, Any],
    ) -> None:
        conn.execute(
            """
            INSERT INTO task_events (id, task_id, workspace_id, actor, event_type, details_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _new_id("tev"),
                task_id,
                workspace_id,
                actor,
                event_type,
                json.dumps(details),
                utc_now_iso(),
            ),
        )

    def create_task(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        title: str,
        description: str = "",
        priority: str = "normal",
        owner: str | None = None,
        dependencies: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
    ) -> TaskRecord:
        if priority not in VALID_PRIORITIES:
            raise SiftError(ErrorCode.VALIDATION_ERROR, f"Invalid priority '{priority}'.")
        if not title or not title.strip():
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Task title is required.")

        def _tx(conn: sqlite3.Connection) -> TaskRecord:
            self.ensure_workspace(conn, ws)
            tid = _new_id("tsk")
            now = utc_now_iso()
            status = "assigned" if owner else "open"
            conn.execute(
                """
                INSERT INTO tasks (
                    id, workspace_id, title, description, status, priority,
                    created_by, owner, dependencies_json, acceptance_criteria_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    ws.workspace_id,
                    title.strip(),
                    description,
                    status,
                    priority,
                    actor,
                    owner,
                    json.dumps(dependencies or []),
                    json.dumps(acceptance_criteria or []),
                    now,
                    now,
                ),
            )
            self._record_task_event(
                conn,
                tid,
                ws.workspace_id,
                actor,
                "created",
                {"title": title.strip(), "owner": owner, "priority": priority},
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
            return self._row_to_task(row)

        return self._run_durable_write(_tx)

    def assign_task(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        task_id: str,
        assignee: str,
        note: str | None = None,
    ) -> TaskRecord:
        def _tx(conn: sqlite3.Connection) -> TaskRecord:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                (task_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Task '{task_id}' not found.")
            now = utc_now_iso()
            new_status = "assigned" if row["status"] in ("open", "reopened") else row["status"]
            conn.execute(
                "UPDATE tasks SET owner = ?, status = ?, updated_at = ? WHERE id = ?",
                (assignee, new_status, now, task_id),
            )
            self._record_task_event(
                conn,
                task_id,
                ws.workspace_id,
                actor,
                "assigned",
                {"previous_owner": row["owner"], "assignee": assignee, "note": note},
            )
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(updated)

        return self._run_durable_write(_tx)

    def claim_task(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        task_id: str,
    ) -> TaskRecord:
        """Atomically claim an unowned open/reopened task inside BEGIN IMMEDIATE."""

        def _tx(conn: sqlite3.Connection) -> TaskRecord:
            existing = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                (task_id, ws.workspace_id),
            ).fetchone()
            if existing is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Task '{task_id}' not found.")

            now = utc_now_iso()
            cur = conn.execute(
                """
                UPDATE tasks
                SET owner = ?, status = 'in_progress', updated_at = ?
                WHERE id = ? AND workspace_id = ?
                  AND (owner IS NULL OR (owner = ? AND status = 'assigned'))
                  AND status IN ('open', 'reopened', 'assigned')
                """,
                (actor, now, task_id, ws.workspace_id, actor),
            )
            if cur.rowcount != 1:
                raise SiftError(
                    ErrorCode.TASK_CLAIM_CONFLICT,
                    f"Task '{task_id}' cannot be claimed (owner={existing['owner']}, status={existing['status']}).",
                    {
                        "task_id": task_id,
                        "current_owner": existing["owner"],
                        "current_status": existing["status"],
                    },
                )
            self._record_task_event(
                conn,
                task_id,
                ws.workspace_id,
                actor,
                "claimed",
                {"owner": actor},
            )
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(updated)

        return self._run_durable_write(_tx)

    def update_task(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        task_id: str,
        title: str | None = None,
        description: str | None = None,
        priority: str | None = None,
        status: str | None = None,
        dependencies: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        note: str | None = None,
    ) -> TaskRecord:
        if priority is not None and priority not in VALID_PRIORITIES:
            raise SiftError(ErrorCode.VALIDATION_ERROR, f"Invalid priority '{priority}'.")

        def _tx(conn: sqlite3.Connection) -> TaskRecord:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                (task_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Task '{task_id}' not found.")
            now = utc_now_iso()
            updates: dict[str, Any] = {}
            if title is not None:
                updates["title"] = title.strip()
            if description is not None:
                updates["description"] = description
            if priority is not None:
                updates["priority"] = priority
            if status is not None:
                updates["status"] = status
            if dependencies is not None:
                updates["dependencies_json"] = json.dumps(dependencies)
            if acceptance_criteria is not None:
                updates["acceptance_criteria_json"] = json.dumps(acceptance_criteria)

            if updates:
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(
                    f"UPDATE tasks SET {set_clause}, updated_at = ? WHERE id = ?",
                    [*updates.values(), now, task_id],
                )
            else:
                conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task_id))

            self._record_task_event(
                conn,
                task_id,
                ws.workspace_id,
                actor,
                "updated",
                {"fields": list(updates.keys()), "note": note},
            )
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(updated)

        return self._run_durable_write(_tx)

    def list_tasks(
        self,
        ws: ResolvedWorkspace,
        status: str | None = None,
        owner: str | None = None,
        priority: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws.workspace_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        if owner:
            clauses.append("owner = ?")
            params.append(owner)
        if priority:
            clauses.append("priority = ?")
            params.append(priority)
        where = " AND ".join(clauses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM tasks
                WHERE {where}
                ORDER BY updated_at DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
        return {"tasks": [self._row_to_task(r) for r in rows], "limit": limit, "offset": offset}

    def complete_task(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        task_id: str,
        resolution_summary: str = "",
    ) -> TaskRecord:
        def _tx(conn: sqlite3.Connection) -> TaskRecord:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                (task_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Task '{task_id}' not found.")
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE tasks
                SET status = 'completed', resolution_summary = ?, blocked_reason = NULL, updated_at = ?
                WHERE id = ?
                """,
                (resolution_summary, now, task_id),
            )
            self._record_task_event(
                conn,
                task_id,
                ws.workspace_id,
                actor,
                "completed",
                {"resolution_summary": resolution_summary},
            )
            return self._row_to_task(
                conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            )

        return self._run_durable_write(_tx)

    def block_task(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        task_id: str,
        reason: str,
    ) -> TaskRecord:
        if not reason or not reason.strip():
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Block reason is required.")

        def _tx(conn: sqlite3.Connection) -> TaskRecord:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                (task_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Task '{task_id}' not found.")
            now = utc_now_iso()
            conn.execute(
                "UPDATE tasks SET status = 'blocked', blocked_reason = ?, updated_at = ? WHERE id = ?",
                (reason.strip(), now, task_id),
            )
            self._record_task_event(
                conn, task_id, ws.workspace_id, actor, "blocked", {"reason": reason.strip()}
            )
            return self._row_to_task(
                conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            )

        return self._run_durable_write(_tx)

    def reopen_task(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        task_id: str,
        reason: str = "",
        clear_owner: bool = False,
    ) -> TaskRecord:
        def _tx(conn: sqlite3.Connection) -> TaskRecord:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                (task_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Task '{task_id}' not found.")
            now = utc_now_iso()
            new_owner = None if clear_owner else row["owner"]
            conn.execute(
                """
                UPDATE tasks
                SET status = 'reopened', owner = ?, blocked_reason = NULL, updated_at = ?
                WHERE id = ?
                """,
                (new_owner, now, task_id),
            )
            self._record_task_event(
                conn,
                task_id,
                ws.workspace_id,
                actor,
                "reopened",
                {"reason": reason, "clear_owner": clear_owner},
            )
            return self._row_to_task(
                conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            )

        return self._run_durable_write(_tx)

    def get_task_history(
        self,
        ws: ResolvedWorkspace,
        task_id: str,
    ) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            task = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                (task_id, ws.workspace_id),
            ).fetchone()
            if task is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Task '{task_id}' not found.")
            events = conn.execute(
                """
                SELECT * FROM task_events
                WHERE task_id = ? AND workspace_id = ?
                ORDER BY created_at ASC
                """,
                (task_id, ws.workspace_id),
            ).fetchall()
        return {
            "task": self._row_to_task(task),
            "events": [
                TaskEventRecord(
                    id=e["id"],
                    task_id=e["task_id"],
                    workspace_id=e["workspace_id"],
                    actor=e["actor"],
                    event_type=e["event_type"],
                    details=json.loads(e["details_json"] or "{}"),
                    created_at=e["created_at"],
                )
                for e in events
            ],
        }

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            title=row["title"],
            description=row["description"],
            status=row["status"],
            priority=row["priority"],
            created_by=row["created_by"],
            owner=row["owner"],
            dependencies=json.loads(row["dependencies_json"] or "[]"),
            acceptance_criteria=json.loads(row["acceptance_criteria_json"] or "[]"),
            blocked_reason=row["blocked_reason"],
            resolution_summary=row["resolution_summary"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # =========================================================================
    # 3. ENGINEERING REVIEW, OBJECTIONS, CONSENSUS & ESCALATION (12 tools)
    # =========================================================================

    def request_review(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        title: str,
        problem_statement: str,
        reviewers: list[str],
        independent: bool = True,
        reveal_deadline: str | None = None,
        thread_id: str | None = None,
        references: list[dict[str, Any]] | None = None,
        auto_dispatch: bool = False,
        model_selections: dict[str, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        clean_reviewers = sorted({r.strip() for r in reviewers if r and r.strip()})
        if not clean_reviewers:
            raise SiftError(ErrorCode.VALIDATION_ERROR, "At least one reviewer is required.")

        def _tx(conn: sqlite3.Connection) -> ReviewRequestRecord:
            self.ensure_workspace(conn, ws)
            tid = self._ensure_thread(conn, ws, thread_id, f"Review: {title}", actor)
            rid = _new_id("rev")
            now = utc_now_iso()
            vis = "sealed" if independent else "visible"
            conn.execute(
                """
                INSERT INTO review_requests (
                    id, workspace_id, thread_id, requested_by, title, problem_statement,
                    reviewers_json, independent, visibility_state, reveal_deadline,
                    status, references_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)
                """,
                (
                    rid,
                    ws.workspace_id,
                    tid,
                    actor,
                    title.strip(),
                    problem_statement,
                    json.dumps(clean_reviewers),
                    1 if independent else 0,
                    vis,
                    reveal_deadline,
                    json.dumps(references or []),
                    now,
                    now,
                ),
            )

            # Notify all reviewers with the identical problem statement
            mid = _new_id("msg")
            mode_label = "BLIND INDEPENDENT REVIEW" if independent else "PEER REVIEW"
            body = (
                f"[{mode_label}] {title.strip()}\n"
                f"Review ID: {rid}\n"
                f"Problem Statement:\n{problem_statement}"
            )
            conn.execute(
                """
                INSERT INTO messages (
                    id, workspace_id, thread_id, sender, subject, body,
                    priority, kind, references_json, visibility_state, review_request_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'high', 'review_request', ?, 'visible', ?, ?)
                """,
                (
                    mid,
                    ws.workspace_id,
                    tid,
                    actor,
                    f"Review request: {title.strip()}",
                    body,
                    json.dumps(references or []),
                    rid,
                    now,
                ),
            )
            for rev in clean_reviewers:
                conn.execute(
                    "INSERT INTO message_recipients (message_id, recipient) VALUES (?, ?)",
                    (mid, rev),
                )
            row = conn.execute("SELECT * FROM review_requests WHERE id = ?", (rid,)).fetchone()
            return self._row_to_review(conn, row, viewer=actor)

        review = self._run_durable_write(_tx)
        dispatched_jobs: list[DispatchJobRecord] = []
        dispatch_skipped: list[dict[str, str]] = []

        if auto_dispatch:
            cfg = self.reload_config()
            job_type = "independent_review" if independent else "read_only_review"
            selections = model_selections or {}
            for reviewer in clean_reviewers:
                if reviewer == actor:
                    dispatch_skipped.append({"reviewer": reviewer, "reason": "skipped_self"})
                    continue
                if reviewer not in ALLOWED_PROVIDERS:
                    dispatch_skipped.append({"reviewer": reviewer, "reason": "not_dispatchable_provider"})
                    continue
                if not cfg.worker.enabled or reviewer not in cfg.worker.allowed_agents:
                    dispatch_skipped.append({"reviewer": reviewer, "reason": "not_allowlisted_or_worker_disabled"})
                    continue
                sel = selections.get(reviewer) or {}
                prompt = (
                    f"Perform an independent engineering review for Sift review request {review.id}.\n"
                    f"Title: {review.title}\n"
                    f"Problem Statement:\n{review.problem_statement}\n\n"
                    "Provide an evidence-based assessment with verdict, severity, file/line references, "
                    "reproduction steps (if applicable), alternatives, confidence (0-1), and unresolved concerns."
                )
                try:
                    job = self.dispatch_agent(
                        ws=ws,
                        actor=actor,
                        target_agent=reviewer,
                        job_type=job_type,
                        prompt=prompt,
                        thread_id=review.thread_id,
                        review_request_id=review.id,
                        root_request_id=review.id,
                        model=sel.get("model"),
                        effort=sel.get("effort"),
                        selection_rationale=sel.get("rationale"),
                    )
                    dispatched_jobs.append(job)
                except SiftError as exc:
                    dispatch_skipped.append({"reviewer": reviewer, "reason": f"{exc.code}: {exc.message}"})

        return {
            "review": review,
            "dispatched_jobs": dispatched_jobs,
            "dispatch_skipped": dispatch_skipped,
        }

    def submit_review(
        self,
        ws: ResolvedWorkspace,
        reviewer: str,
        review_request_id: str,
        verdict: str,
        summary: str,
        severity: str = "info",
        evidence: list[str] | None = None,
        file_refs: list[dict[str, Any]] | None = None,
        reproduction_steps: list[str] | None = None,
        alternative_implementations: list[str] | None = None,
        confidence: float = 0.7,
        unresolved_concerns: list[str] | None = None,
    ) -> dict[str, Any]:
        if verdict not in VALID_VERDICTS:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Invalid verdict '{verdict}'. Allowed: {sorted(VALID_VERDICTS)}.",
            )
        if severity not in VALID_SEVERITIES:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Invalid severity '{severity}'. Allowed: {sorted(VALID_SEVERITIES)}.",
            )
        if not (0.0 <= float(confidence) <= 1.0):
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Confidence must be between 0.0 and 1.0.")

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self._auto_reveal_expired_reviews(conn, ws.workspace_id)
            req = conn.execute(
                "SELECT * FROM review_requests WHERE id = ? AND workspace_id = ?",
                (review_request_id, ws.workspace_id),
            ).fetchone()
            if req is None:
                raise SiftError(
                    ErrorCode.NOT_FOUND, f"Review request '{review_request_id}' not found."
                )
            requested_reviewers = json.loads(req["reviewers_json"] or "[]")
            is_admin = self.reload_config().is_human_admin(reviewer)
            if reviewer not in requested_reviewers and not is_admin:
                raise SiftError(
                    ErrorCode.AUTHORIZATION_ERROR,
                    f"'{reviewer}' is not a requested reviewer for '{review_request_id}'.",
                )

            now = utc_now_iso()
            vis = req["visibility_state"]
            existing = conn.execute(
                """
                SELECT id FROM review_submissions
                WHERE review_request_id = ? AND reviewer = ?
                """,
                (review_request_id, reviewer),
            ).fetchone()

            if existing:
                sub_id = existing["id"]
                conn.execute(
                    """
                    UPDATE review_submissions
                    SET verdict = ?, severity = ?, summary = ?, evidence_json = ?,
                        file_refs_json = ?, reproduction_steps_json = ?,
                        alternative_implementations_json = ?, confidence = ?,
                        unresolved_concerns_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        verdict,
                        severity,
                        summary,
                        json.dumps(evidence or []),
                        json.dumps(file_refs or []),
                        json.dumps(reproduction_steps or []),
                        json.dumps(alternative_implementations or []),
                        float(confidence),
                        json.dumps(unresolved_concerns or []),
                        now,
                        sub_id,
                    ),
                )
            else:
                sub_id = _new_id("sub")
                conn.execute(
                    """
                    INSERT INTO review_submissions (
                        id, review_request_id, workspace_id, reviewer, verdict, severity,
                        summary, evidence_json, file_refs_json, reproduction_steps_json,
                        alternative_implementations_json, confidence, unresolved_concerns_json,
                        visibility_state, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sub_id,
                        review_request_id,
                        ws.workspace_id,
                        reviewer,
                        verdict,
                        severity,
                        summary,
                        json.dumps(evidence or []),
                        json.dumps(file_refs or []),
                        json.dumps(reproduction_steps or []),
                        json.dumps(alternative_implementations or []),
                        float(confidence),
                        json.dumps(unresolved_concerns or []),
                        vis,
                        now,
                        now,
                    ),
                )

            # Record a corresponding thread message (sealed while review is sealed!)
            mid = _new_id("msg")
            msg_body = (
                f"[REVIEW SUBMISSION by {reviewer}] Verdict: {verdict} (severity: {severity}, "
                f"confidence: {confidence:.2f})\n{summary}"
            )
            conn.execute(
                """
                INSERT INTO messages (
                    id, workspace_id, thread_id, sender, subject, body,
                    priority, kind, references_json, visibility_state, review_request_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'normal', 'review_submission', ?, ?, ?, ?)
                """,
                (
                    mid,
                    ws.workspace_id,
                    req["thread_id"],
                    reviewer,
                    f"Review submission: {req['title']}",
                    msg_body,
                    json.dumps(file_refs or []),
                    vis,
                    review_request_id,
                    now,
                ),
            )
            recipients = sorted({req["requested_by"], *requested_reviewers} - {reviewer})
            for rec in recipients:
                conn.execute(
                    "INSERT INTO message_recipients (message_id, recipient) VALUES (?, ?)",
                    (mid, rec),
                )

            # Auto-reveal when ALL requested reviewers have submitted
            submitted_rows = conn.execute(
                "SELECT reviewer FROM review_submissions WHERE review_request_id = ?",
                (review_request_id,),
            ).fetchall()
            submitted_set = {r["reviewer"] for r in submitted_rows}
            revealed_now = False
            reveal_event: dict[str, Any] | None = None
            if vis == "sealed" and set(requested_reviewers).issubset(submitted_set):
                reveal_event = self._reveal_review_tx(
                    conn, review_request_id, revealed_by="system:all_submitted"
                )
                revealed_now = True

            updated_req = conn.execute(
                "SELECT * FROM review_requests WHERE id = ?", (review_request_id,)
            ).fetchone()
            sub_row = conn.execute(
                "SELECT * FROM review_submissions WHERE id = ?", (sub_id,)
            ).fetchone()
            return (
                {
                    "submission": self._row_to_submission(sub_row),
                    "review": self._row_to_review(conn, updated_req, viewer=reviewer),
                    "revealed_now": revealed_now,
                },
                reveal_event,
            )

        result, reveal_event = self._run_durable_write(_tx)
        if reveal_event is not None:
            cfg = self.reload_config()
            notify_review_revealed(
                review_id=reveal_event["review_id"],
                review_title=reveal_event["title"],
                digest=reveal_event["digest"],
                enabled=cfg.worker.desktop_notifications,
            )
        return result

    def get_review(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        review_request_id: str,
    ) -> ReviewRequestRecord:
        def _tx(conn: sqlite3.Connection) -> ReviewRequestRecord:
            self._auto_reveal_expired_reviews(conn, ws.workspace_id)
            row = conn.execute(
                "SELECT * FROM review_requests WHERE id = ? AND workspace_id = ?",
                (review_request_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(
                    ErrorCode.NOT_FOUND, f"Review request '{review_request_id}' not found."
                )
            return self._row_to_review(conn, row, viewer=actor)

        return self.db.run_write(_tx)

    def list_reviews(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self._auto_reveal_expired_reviews(conn, ws.workspace_id)
            clauses = ["workspace_id = ?"]
            params: list[Any] = [ws.workspace_id]
            if status:
                clauses.append("status = ?")
                params.append(status)
            where = " AND ".join(clauses)
            rows = conn.execute(
                f"SELECT * FROM review_requests WHERE {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return {
                "reviews": [self._row_to_review(conn, r, viewer=actor) for r in rows],
                "limit": limit,
                "offset": offset,
            }

        return self.db.run_write(_tx)

    def reveal_review(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        review_request_id: str,
    ) -> ReviewRequestRecord:
        if not self.reload_config().is_human_admin(actor):
            raise SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                "Only the human administrator can reveal a sealed review early.",
            )

        def _tx(conn: sqlite3.Connection) -> tuple[ReviewRequestRecord, dict[str, Any] | None]:
            row = conn.execute(
                "SELECT * FROM review_requests WHERE id = ? AND workspace_id = ?",
                (review_request_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(
                    ErrorCode.NOT_FOUND, f"Review request '{review_request_id}' not found."
                )
            reveal_event = self._reveal_review_tx(conn, review_request_id, revealed_by=actor)
            updated = conn.execute(
                "SELECT * FROM review_requests WHERE id = ?", (review_request_id,)
            ).fetchone()
            return self._row_to_review(conn, updated, viewer=actor), reveal_event

        review, reveal_event = self._run_durable_write(_tx)
        if reveal_event is not None:
            cfg = self.reload_config()
            notify_review_revealed(
                review_id=reveal_event["review_id"],
                review_title=reveal_event["title"],
                digest=reveal_event["digest"],
                enabled=cfg.worker.desktop_notifications,
            )
        return review

    def _row_to_submission(self, row: sqlite3.Row) -> ReviewSubmissionRecord:
        return ReviewSubmissionRecord(
            id=row["id"],
            review_request_id=row["review_request_id"],
            workspace_id=row["workspace_id"],
            reviewer=row["reviewer"],
            verdict=row["verdict"],
            severity=row["severity"],
            summary=row["summary"],
            evidence=json.loads(row["evidence_json"] or "[]"),
            file_refs=json.loads(row["file_refs_json"] or "[]"),
            reproduction_steps=json.loads(row["reproduction_steps_json"] or "[]"),
            alternative_implementations=json.loads(row["alternative_implementations_json"] or "[]"),
            confidence=float(row["confidence"]),
            unresolved_concerns=json.loads(row["unresolved_concerns_json"] or "[]"),
            visibility_state=row["visibility_state"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _row_to_review(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        viewer: str,
    ) -> ReviewRequestRecord:
        reviewers = json.loads(row["reviewers_json"] or "[]")
        sub_rows = conn.execute(
            "SELECT * FROM review_submissions WHERE review_request_id = ? ORDER BY created_at ASC",
            (row["id"],),
        ).fetchall()
        submitted = [r["reviewer"] for r in sub_rows]
        pending = [r for r in reviewers if r not in submitted]

        is_admin = self.reload_config().is_human_admin(viewer)
        visible_subs: list[ReviewSubmissionRecord] = []
        for sr in sub_rows:
            if row["visibility_state"] == "sealed" and not is_admin and sr["reviewer"] != viewer:
                continue
            visible_subs.append(self._row_to_submission(sr))

        digest = (
            compute_review_digest(visible_subs)
            if row["visibility_state"] == "visible" and visible_subs
            else None
        )

        return ReviewRequestRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            thread_id=row["thread_id"],
            requested_by=row["requested_by"],
            title=row["title"],
            problem_statement=row["problem_statement"],
            reviewers=reviewers,
            independent=bool(row["independent"]),
            visibility_state=row["visibility_state"],
            reveal_deadline=row["reveal_deadline"],
            revealed_at=row["revealed_at"],
            revealed_by=row["revealed_by"],
            status=row["status"],
            references=json.loads(row["references_json"] or "[]"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            submissions=visible_subs,
            submitted_reviewers=submitted,
            pending_reviewers=pending,
            digest=digest,
        )

    # ---- Objections ----

    def raise_objection(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        target_type: str,
        target_id: str,
        summary: str,
        rationale: str,
        severity: str = "major",
        evidence: list[str] | None = None,
        thread_id: str | None = None,
    ) -> ObjectionRecord:
        if severity not in VALID_SEVERITIES:
            raise SiftError(ErrorCode.VALIDATION_ERROR, f"Invalid severity '{severity}'.")

        def _tx(conn: sqlite3.Connection) -> ObjectionRecord:
            self.ensure_workspace(conn, ws)
            tid = self._ensure_thread(conn, ws, thread_id, f"Objection: {summary[:60]}", actor)
            oid = _new_id("obj")
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO objections (
                    id, workspace_id, thread_id, target_type, target_id, raised_by,
                    severity, summary, rationale, evidence_json, status, responses_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', '[]', ?, ?)
                """,
                (
                    oid,
                    ws.workspace_id,
                    tid,
                    target_type,
                    target_id,
                    actor,
                    severity,
                    summary.strip(),
                    rationale,
                    json.dumps(evidence or []),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM objections WHERE id = ?", (oid,)).fetchone()
            return self._row_to_objection(row)

        return self._run_durable_write(_tx)

    def respond_to_objection(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        objection_id: str,
        response: str,
        evidence: list[str] | None = None,
    ) -> ObjectionRecord:
        def _tx(conn: sqlite3.Connection) -> ObjectionRecord:
            row = conn.execute(
                "SELECT * FROM objections WHERE id = ? AND workspace_id = ?",
                (objection_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Objection '{objection_id}' not found.")
            responses = json.loads(row["responses_json"] or "[]")
            now = utc_now_iso()
            responses.append(
                {
                    "actor": actor,
                    "response": response,
                    "evidence": evidence or [],
                    "created_at": now,
                }
            )
            conn.execute(
                "UPDATE objections SET responses_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(responses), now, objection_id),
            )
            updated = conn.execute("SELECT * FROM objections WHERE id = ?", (objection_id,)).fetchone()
            return self._row_to_objection(updated)

        return self._run_durable_write(_tx)

    def resolve_objection(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        objection_id: str,
        resolution: str,
        status: str = "resolved",
    ) -> ObjectionRecord:
        if status not in {"resolved", "withdrawn", "overruled_by_human"}:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                "status must be one of: resolved, withdrawn, overruled_by_human.",
            )
        if status == "overruled_by_human" and not self.reload_config().is_human_admin(actor):
            raise SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                "Only the human administrator can mark an objection as overruled_by_human.",
            )

        def _tx(conn: sqlite3.Connection) -> ObjectionRecord:
            row = conn.execute(
                "SELECT * FROM objections WHERE id = ? AND workspace_id = ?",
                (objection_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Objection '{objection_id}' not found.")
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE objections
                SET status = ?, resolution = ?, resolved_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, resolution, actor, now, objection_id),
            )
            updated = conn.execute("SELECT * FROM objections WHERE id = ?", (objection_id,)).fetchone()
            return self._row_to_objection(updated)

        return self._run_durable_write(_tx)

    def list_objections(
        self,
        ws: ResolvedWorkspace,
        status: str | None = None,
        target_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws.workspace_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        if target_id:
            clauses.append("target_id = ?")
            params.append(target_id)
        where = " AND ".join(clauses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM objections WHERE {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return {
            "objections": [self._row_to_objection(r) for r in rows],
            "limit": limit,
            "offset": offset,
        }

    @staticmethod
    def _row_to_objection(row: sqlite3.Row) -> ObjectionRecord:
        return ObjectionRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            thread_id=row["thread_id"],
            target_type=row["target_type"],
            target_id=row["target_id"],
            raised_by=row["raised_by"],
            severity=row["severity"],
            summary=row["summary"],
            rationale=row["rationale"],
            evidence=json.loads(row["evidence_json"] or "[]"),
            status=row["status"],
            responses=json.loads(row["responses_json"] or "[]"),
            resolution=row["resolution"],
            resolved_by=row["resolved_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ---- Consensus ----

    def request_consensus(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        topic: str,
        proposal: str,
        participants: list[str],
        thread_id: str | None = None,
    ) -> ConsensusRecord:
        clean_parts = sorted({p.strip() for p in participants if p and p.strip()})
        if not clean_parts:
            raise SiftError(ErrorCode.VALIDATION_ERROR, "At least one participant is required.")

        def _tx(conn: sqlite3.Connection) -> ConsensusRecord:
            self.ensure_workspace(conn, ws)
            tid = self._ensure_thread(conn, ws, thread_id, f"Consensus: {topic[:60]}", actor)
            cid = _new_id("con")
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO consensus_requests (
                    id, workspace_id, thread_id, created_by, topic, proposal,
                    participants_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                """,
                (cid, ws.workspace_id, tid, actor, topic.strip(), proposal, json.dumps(clean_parts), now, now),
            )
            row = conn.execute("SELECT * FROM consensus_requests WHERE id = ?", (cid,)).fetchone()
            return self._row_to_consensus(conn, row)

        return self._run_durable_write(_tx)

    def submit_vote(
        self,
        ws: ResolvedWorkspace,
        voter: str,
        consensus_id: str,
        vote: str,
        rationale: str,
        conditions: list[str] | None = None,
    ) -> ConsensusRecord:
        if vote not in VALID_VOTES:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Invalid vote '{vote}'. Allowed: {sorted(VALID_VOTES)}.",
            )

        def _tx(conn: sqlite3.Connection) -> ConsensusRecord:
            req = conn.execute(
                "SELECT * FROM consensus_requests WHERE id = ? AND workspace_id = ?",
                (consensus_id, ws.workspace_id),
            ).fetchone()
            if req is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Consensus '{consensus_id}' not found.")
            now = utc_now_iso()
            existing = conn.execute(
                "SELECT id FROM consensus_votes WHERE consensus_id = ? AND voter = ?",
                (consensus_id, voter),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE consensus_votes
                    SET vote = ?, rationale = ?, conditions_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (vote, rationale, json.dumps(conditions or []), now, existing["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO consensus_votes (
                        id, consensus_id, workspace_id, voter, vote, rationale,
                        conditions_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _new_id("vot"),
                        consensus_id,
                        ws.workspace_id,
                        voter,
                        vote,
                        rationale,
                        json.dumps(conditions or []),
                        now,
                        now,
                    ),
                )

            # Recompute consensus status
            participants = set(json.loads(req["participants_json"] or "[]"))
            votes = conn.execute(
                "SELECT voter, vote FROM consensus_votes WHERE consensus_id = ?",
                (consensus_id,),
            ).fetchall()
            voters = {v["voter"] for v in votes}
            vote_values = [v["vote"] for v in votes]
            if participants.issubset(voters):
                if "reject" in vote_values:
                    new_status = "deadlocked"
                elif all(v in ("approve", "approve_with_conditions") for v in vote_values):
                    new_status = "reached"
                else:
                    new_status = "completed_mixed"
                conn.execute(
                    "UPDATE consensus_requests SET status = ?, updated_at = ? WHERE id = ?",
                    (new_status, now, consensus_id),
                )
            updated = conn.execute(
                "SELECT * FROM consensus_requests WHERE id = ?", (consensus_id,)
            ).fetchone()
            return self._row_to_consensus(conn, updated)

        return self._run_durable_write(_tx)

    def get_consensus_status(
        self,
        ws: ResolvedWorkspace,
        consensus_id: str,
    ) -> ConsensusRecord:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM consensus_requests WHERE id = ? AND workspace_id = ?",
                (consensus_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Consensus '{consensus_id}' not found.")
            return self._row_to_consensus(conn, row)

    @staticmethod
    def _row_to_consensus(conn: sqlite3.Connection, row: sqlite3.Row) -> ConsensusRecord:
        participants = json.loads(row["participants_json"] or "[]")
        vote_rows = conn.execute(
            "SELECT * FROM consensus_votes WHERE consensus_id = ? ORDER BY created_at ASC",
            (row["id"],),
        ).fetchall()
        votes = [
            {
                "id": v["id"],
                "voter": v["voter"],
                "vote": v["vote"],
                "rationale": v["rationale"],
                "conditions": json.loads(v["conditions_json"] or "[]"),
                "created_at": v["created_at"],
                "updated_at": v["updated_at"],
            }
            for v in vote_rows
        ]
        counts: dict[str, int] = {}
        for v in votes:
            counts[v["vote"]] = counts.get(v["vote"], 0) + 1
        voted = {v["voter"] for v in votes}
        return ConsensusRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            thread_id=row["thread_id"],
            created_by=row["created_by"],
            topic=row["topic"],
            proposal=row["proposal"],
            participants=participants,
            status=row["status"],
            votes=votes,
            summary={
                "counts": counts,
                "pending_voters": [p for p in participants if p not in voted],
            },
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ---- Escalations ----

    def escalate_to_human(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        title: str,
        summary: str,
        options: list[str] | None = None,
        positions: dict[str, Any] | None = None,
        priority: str = "high",
        thread_id: str | None = None,
    ) -> EscalationRecord:
        if priority not in VALID_PRIORITIES:
            raise SiftError(ErrorCode.VALIDATION_ERROR, f"Invalid priority '{priority}'.")
        admin_id = self.reload_config().human_admin_id

        def _tx(conn: sqlite3.Connection) -> EscalationRecord:
            self.ensure_workspace(conn, ws)
            tid = self._ensure_thread(conn, ws, thread_id, f"Escalation: {title[:60]}", actor)
            eid = _new_id("esc")
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO escalations (
                    id, workspace_id, thread_id, escalated_by, title, summary,
                    options_json, positions_json, priority, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                """,
                (
                    eid,
                    ws.workspace_id,
                    tid,
                    actor,
                    title.strip(),
                    summary,
                    json.dumps(options or []),
                    json.dumps(positions or {}),
                    priority,
                    now,
                    now,
                ),
            )
            # Also deliver an inbox message to the human administrator
            mid = _new_id("msg")
            conn.execute(
                """
                INSERT INTO messages (
                    id, workspace_id, thread_id, sender, subject, body,
                    priority, kind, visibility_state, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'escalation', 'visible', ?)
                """,
                (
                    mid,
                    ws.workspace_id,
                    tid,
                    actor,
                    f"[ESCALATION] {title.strip()}",
                    f"Escalation ID: {eid}\n\n{summary}",
                    priority,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO message_recipients (message_id, recipient) VALUES (?, ?)",
                (mid, admin_id),
            )
            row = conn.execute("SELECT * FROM escalations WHERE id = ?", (eid,)).fetchone()
            return self._row_to_escalation(row)

        return self._run_durable_write(_tx)

    def list_escalations(
        self,
        ws: ResolvedWorkspace,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws.workspace_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = " AND ".join(clauses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM escalations WHERE {where} ORDER BY created_at DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
        return {"escalations": [self._row_to_escalation(r) for r in rows]}

    def resolve_escalation(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        escalation_id: str,
        resolution: str,
    ) -> EscalationRecord:
        if not self.reload_config().is_human_admin(actor):
            raise SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                "Only the human administrator can resolve escalations.",
            )

        def _tx(conn: sqlite3.Connection) -> EscalationRecord:
            row = conn.execute(
                "SELECT * FROM escalations WHERE id = ? AND workspace_id = ?",
                (escalation_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Escalation '{escalation_id}' not found.")
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE escalations
                SET status = 'resolved', resolution = ?, resolved_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (resolution, actor, now, escalation_id),
            )
            updated = conn.execute(
                "SELECT * FROM escalations WHERE id = ?", (escalation_id,)
            ).fetchone()
            return self._row_to_escalation(updated)

        return self._run_durable_write(_tx)

    @staticmethod
    def _row_to_escalation(row: sqlite3.Row) -> EscalationRecord:
        return EscalationRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            thread_id=row["thread_id"],
            escalated_by=row["escalated_by"],
            title=row["title"],
            summary=row["summary"],
            options=json.loads(row["options_json"] or "[]"),
            positions=json.loads(row["positions_json"] or "{}"),
            priority=row["priority"],
            status=row["status"],
            resolution=row["resolution"],
            resolved_by=row["resolved_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # =========================================================================
    # 4. PERSISTENT KNOWLEDGE (8 tools)
    # =========================================================================

    def record_decision(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        title: str,
        summary: str,
        rationale: str,
        alternatives: list[str] | None = None,
        tradeoffs: list[str] | None = None,
        evidence: list[str] | None = None,
        participants: list[str] | None = None,
        dissenting_opinions: list[dict[str, Any]] | None = None,
        approve_immediately: bool = False,
    ) -> DecisionRecord:
        is_admin = self.reload_config().is_human_admin(actor)
        if approve_immediately and not is_admin:
            raise SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                "Only the human administrator can create binding human_approved_decision records.",
            )

        def _tx(conn: sqlite3.Connection) -> DecisionRecord:
            self.ensure_workspace(conn, ws)
            did = _new_id("dec")
            now = utc_now_iso()
            status = "approved" if approve_immediately else "proposed"
            decision_type = "human_approved_decision" if approve_immediately else "proposal"
            approved_by = actor if approve_immediately else None
            approved_at = now if approve_immediately else None
            conn.execute(
                """
                INSERT INTO decisions (
                    id, workspace_id, title, status, decision_type, summary, rationale,
                    alternatives_json, tradeoffs_json, evidence_json, participants_json,
                    dissenting_opinions_json, proposed_by, approved_by, approved_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    did,
                    ws.workspace_id,
                    title.strip(),
                    status,
                    decision_type,
                    summary,
                    rationale,
                    json.dumps(alternatives or []),
                    json.dumps(tradeoffs or []),
                    json.dumps(evidence or []),
                    json.dumps(participants or [actor]),
                    json.dumps(dissenting_opinions or []),
                    actor,
                    approved_by,
                    approved_at,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM decisions WHERE id = ?", (did,)).fetchone()
            return self._row_to_decision(row)

        return self._run_durable_write(_tx)

    def approve_decision(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        decision_id: str,
    ) -> DecisionRecord:
        if not self.reload_config().is_human_admin(actor):
            raise SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                "Only the human administrator can approve binding decisions.",
            )

        def _tx(conn: sqlite3.Connection) -> DecisionRecord:
            row = conn.execute(
                "SELECT * FROM decisions WHERE id = ? AND workspace_id = ?",
                (decision_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Decision '{decision_id}' not found.")
            if row["status"] == "superseded":
                raise SiftError(
                    ErrorCode.CONFLICT,
                    f"Decision '{decision_id}' was already superseded by '{row['superseded_by_decision_id']}'.",
                )
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE decisions
                SET status = 'approved', decision_type = 'human_approved_decision',
                    approved_by = ?, approved_at = ?
                WHERE id = ?
                """,
                (actor, now, decision_id),
            )
            updated = conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
            return self._row_to_decision(updated)

        return self._run_durable_write(_tx)

    def get_decision(self, ws: ResolvedWorkspace, decision_id: str) -> DecisionRecord:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM decisions WHERE id = ? AND workspace_id = ?",
                (decision_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Decision '{decision_id}' not found.")
            return self._row_to_decision(row)

    def list_decisions(
        self,
        ws: ResolvedWorkspace,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws.workspace_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = " AND ".join(clauses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM decisions WHERE {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return {
            "decisions": [self._row_to_decision(r) for r in rows],
            "limit": limit,
            "offset": offset,
        }

    def supersede_decision(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        old_decision_id: str,
        title: str,
        summary: str,
        rationale: str,
        alternatives: list[str] | None = None,
        tradeoffs: list[str] | None = None,
        evidence: list[str] | None = None,
        participants: list[str] | None = None,
        dissenting_opinions: list[dict[str, Any]] | None = None,
        approve_immediately: bool = False,
    ) -> dict[str, Any]:
        """Append-only supersession: old decision stays immutable except status/link."""
        is_admin = self.reload_config().is_human_admin(actor)
        if approve_immediately and not is_admin:
            raise SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                "Only the human administrator can approve a superseding decision immediately.",
            )

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            old = conn.execute(
                "SELECT * FROM decisions WHERE id = ? AND workspace_id = ?",
                (old_decision_id, ws.workspace_id),
            ).fetchone()
            if old is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Decision '{old_decision_id}' not found.")
            if old["superseded_by_decision_id"]:
                raise SiftError(
                    ErrorCode.CONFLICT,
                    f"Decision '{old_decision_id}' is already superseded by '{old['superseded_by_decision_id']}'.",
                )
            new_id = _new_id("dec")
            now = utc_now_iso()
            status = "approved" if approve_immediately else "proposed"
            decision_type = "human_approved_decision" if approve_immediately else "proposal"
            conn.execute(
                """
                INSERT INTO decisions (
                    id, workspace_id, title, status, decision_type, summary, rationale,
                    alternatives_json, tradeoffs_json, evidence_json, participants_json,
                    dissenting_opinions_json, proposed_by, approved_by, approved_at,
                    supersedes_decision_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id,
                    ws.workspace_id,
                    title.strip(),
                    status,
                    decision_type,
                    summary,
                    rationale,
                    json.dumps(alternatives or []),
                    json.dumps(tradeoffs or []),
                    json.dumps(evidence or []),
                    json.dumps(participants or [actor]),
                    json.dumps(dissenting_opinions or []),
                    actor,
                    actor if approve_immediately else None,
                    now if approve_immediately else None,
                    old_decision_id,
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE decisions
                SET status = 'superseded', superseded_by_decision_id = ?
                WHERE id = ?
                """,
                (new_id, old_decision_id),
            )
            old_updated = conn.execute(
                "SELECT * FROM decisions WHERE id = ?", (old_decision_id,)
            ).fetchone()
            new_row = conn.execute("SELECT * FROM decisions WHERE id = ?", (new_id,)).fetchone()
            return {
                "superseded_decision": self._row_to_decision(old_updated),
                "new_decision": self._row_to_decision(new_row),
            }

        return self._run_durable_write(_tx)

    @staticmethod
    def _row_to_decision(row: sqlite3.Row) -> DecisionRecord:
        return DecisionRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            title=row["title"],
            status=row["status"],
            decision_type=row["decision_type"],
            summary=row["summary"],
            rationale=row["rationale"],
            alternatives=json.loads(row["alternatives_json"] or "[]"),
            tradeoffs=json.loads(row["tradeoffs_json"] or "[]"),
            evidence=json.loads(row["evidence_json"] or "[]"),
            participants=json.loads(row["participants_json"] or "[]"),
            dissenting_opinions=json.loads(row["dissenting_opinions_json"] or "[]"),
            proposed_by=row["proposed_by"],
            approved_by=row["approved_by"],
            approved_at=row["approved_at"],
            supersedes_decision_id=row["supersedes_decision_id"],
            superseded_by_decision_id=row["superseded_by_decision_id"],
            created_at=row["created_at"],
        )

    def record_finding(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        epistemic_type: str,
        title: str,
        content: str,
        evidence: list[str] | None = None,
        file_refs: list[dict[str, Any]] | None = None,
        tags: list[str] | None = None,
        confidence: float = 0.7,
    ) -> FindingRecord:
        if epistemic_type not in VALID_EPISTEMIC_TYPES:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Invalid epistemic_type '{epistemic_type}'. Must be one of {sorted(VALID_EPISTEMIC_TYPES)}.",
            )
        if not (0.0 <= float(confidence) <= 1.0):
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Confidence must be between 0.0 and 1.0.")

        def _tx(conn: sqlite3.Connection) -> FindingRecord:
            self.ensure_workspace(conn, ws)
            fid = _new_id("fnd")
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO findings (
                    id, workspace_id, author, epistemic_type, title, content,
                    evidence_json, file_refs_json, tags_json, confidence, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fid,
                    ws.workspace_id,
                    actor,
                    epistemic_type,
                    title.strip(),
                    content,
                    json.dumps(evidence or []),
                    json.dumps(file_refs or []),
                    json.dumps(tags or []),
                    float(confidence),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM findings WHERE id = ?", (fid,)).fetchone()
            return self._row_to_finding(row)

        return self._run_durable_write(_tx)

    def search_knowledge(
        self,
        ws: ResolvedWorkspace,
        query: str,
        epistemic_type: str | None = None,
        include_decisions: bool = True,
        include_findings: bool = True,
        limit: int = 50,
    ) -> dict[str, Any]:
        like = f"%{query}%"
        decisions: list[DecisionRecord] = []
        findings: list[FindingRecord] = []
        with self.db.read_connection() as conn:
            if include_decisions:
                d_rows = conn.execute(
                    """
                    SELECT * FROM decisions
                    WHERE workspace_id = ?
                      AND (title LIKE ? OR summary LIKE ? OR rationale LIKE ?)
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (ws.workspace_id, like, like, like, limit),
                ).fetchall()
                decisions = [self._row_to_decision(r) for r in d_rows]

            if include_findings:
                clauses = [
                    "workspace_id = ?",
                    "(title LIKE ? OR content LIKE ? OR tags_json LIKE ?)",
                ]
                params: list[Any] = [ws.workspace_id, like, like, like]
                if epistemic_type:
                    clauses.append("epistemic_type = ?")
                    params.append(epistemic_type)
                where = " AND ".join(clauses)
                f_rows = conn.execute(
                    f"SELECT * FROM findings WHERE {where} ORDER BY created_at DESC LIMIT ?",
                    [*params, limit],
                ).fetchall()
                findings = [self._row_to_finding(r) for r in f_rows]

        return {"query": query, "decisions": decisions, "findings": findings}

    @staticmethod
    def _row_to_finding(row: sqlite3.Row) -> FindingRecord:
        return FindingRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            author=row["author"],
            epistemic_type=row["epistemic_type"],
            title=row["title"],
            content=row["content"],
            evidence=json.loads(row["evidence_json"] or "[]"),
            file_refs=json.loads(row["file_refs_json"] or "[]"),
            tags=json.loads(row["tags_json"] or "[]"),
            confidence=float(row["confidence"]),
            created_at=row["created_at"],
        )

    def get_project_context(self, ws: ResolvedWorkspace) -> ProjectContextRecord:
        def _tx(conn: sqlite3.Connection) -> ProjectContextRecord:
            self.ensure_workspace(conn, ws)
            row = conn.execute(
                "SELECT * FROM project_context WHERE workspace_id = ?", (ws.workspace_id,)
            ).fetchone()
            if row is None:
                now = utc_now_iso()
                conn.execute(
                    """
                    INSERT INTO project_context (workspace_id, updated_at)
                    VALUES (?, ?)
                    """,
                    (ws.workspace_id, now),
                )
                row = conn.execute(
                    "SELECT * FROM project_context WHERE workspace_id = ?", (ws.workspace_id,)
                ).fetchone()
            return ProjectContextRecord(
                workspace_id=ws.workspace_id,
                workspace_path=str(ws.workspace_path),
                project_name=ws.project_name,
                summary=row["summary"],
                architecture_notes=row["architecture_notes"],
                conventions=json.loads(row["conventions_json"] or "[]"),
                active_priorities=json.loads(row["active_priorities_json"] or "[]"),
                metadata=json.loads(row["metadata_json"] or "{}"),
                updated_by=row["updated_by"],
                updated_at=row["updated_at"],
            )

        return self.db.run_write(_tx)

    def update_project_context(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        summary: str | None = None,
        architecture_notes: str | None = None,
        conventions: list[str] | None = None,
        active_priorities: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ProjectContextRecord:
        def _tx(conn: sqlite3.Connection) -> ProjectContextRecord:
            self.ensure_workspace(conn, ws)
            existing = conn.execute(
                "SELECT * FROM project_context WHERE workspace_id = ?", (ws.workspace_id,)
            ).fetchone()
            now = utc_now_iso()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO project_context (
                        workspace_id, summary, architecture_notes, conventions_json,
                        active_priorities_json, metadata_json, updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ws.workspace_id,
                        summary or "",
                        architecture_notes or "",
                        json.dumps(conventions or []),
                        json.dumps(active_priorities or []),
                        json.dumps(metadata or {}),
                        actor,
                        now,
                    ),
                )
            else:
                new_summary = summary if summary is not None else existing["summary"]
                new_arch = (
                    architecture_notes
                    if architecture_notes is not None
                    else existing["architecture_notes"]
                )
                new_conv = (
                    json.dumps(conventions)
                    if conventions is not None
                    else existing["conventions_json"]
                )
                new_prio = (
                    json.dumps(active_priorities)
                    if active_priorities is not None
                    else existing["active_priorities_json"]
                )
                new_meta = (
                    json.dumps(metadata) if metadata is not None else existing["metadata_json"]
                )
                conn.execute(
                    """
                    UPDATE project_context
                    SET summary = ?, architecture_notes = ?, conventions_json = ?,
                        active_priorities_json = ?, metadata_json = ?, updated_by = ?, updated_at = ?
                    WHERE workspace_id = ?
                    """,
                    (new_summary, new_arch, new_conv, new_prio, new_meta, actor, now, ws.workspace_id),
                )
            row = conn.execute(
                "SELECT * FROM project_context WHERE workspace_id = ?", (ws.workspace_id,)
            ).fetchone()
            return ProjectContextRecord(
                workspace_id=ws.workspace_id,
                workspace_path=str(ws.workspace_path),
                project_name=ws.project_name,
                summary=row["summary"],
                architecture_notes=row["architecture_notes"],
                conventions=json.loads(row["conventions_json"] or "[]"),
                active_priorities=json.loads(row["active_priorities_json"] or "[]"),
                metadata=json.loads(row["metadata_json"] or "{}"),
                updated_by=row["updated_by"],
                updated_at=row["updated_at"],
            )

        return self._run_durable_write(_tx)

    # =========================================================================
    # 5. COORDINATION (8 tools)
    # =========================================================================

    def register_session(
        self,
        ws: ResolvedWorkspace,
        agent_id: str,
        session_id: str | None = None,
        pid: int | None = None,
        client_info: dict[str, Any] | None = None,
    ) -> AgentSessionRecord:
        sid = session_id or _new_id("ses")

        def _tx(conn: sqlite3.Connection) -> AgentSessionRecord:
            self.ensure_workspace(conn, ws)
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO agent_sessions (
                    session_id, agent_id, workspace_id, pid, client_info_json,
                    status, started_at, last_heartbeat_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    pid = excluded.pid,
                    client_info_json = excluded.client_info_json,
                    status = 'active',
                    last_heartbeat_at = excluded.last_heartbeat_at
                """,
                (
                    sid,
                    agent_id,
                    ws.workspace_id,
                    pid or os.getpid(),
                    json.dumps(client_info or {}),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM agent_sessions WHERE session_id = ?", (sid,)
            ).fetchone()
            return self._row_to_session(row, ws)

        return self.db.run_write(_tx)

    def heartbeat(
        self,
        ws: ResolvedWorkspace,
        agent_id: str,
        session_id: str,
        status: str = "active",
    ) -> AgentSessionRecord:
        def _tx(conn: sqlite3.Connection) -> AgentSessionRecord:
            row = conn.execute(
                "SELECT * FROM agent_sessions WHERE session_id = ? AND workspace_id = ?",
                (session_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                return self.register_session(ws, agent_id=agent_id, session_id=session_id)
            if row["agent_id"] != agent_id:
                raise SiftError(
                    ErrorCode.AUTHORIZATION_ERROR,
                    f"Session '{session_id}' belongs to '{row['agent_id']}', not '{agent_id}'.",
                )
            now = utc_now_iso()
            conn.execute(
                "UPDATE agent_sessions SET status = ?, last_heartbeat_at = ? WHERE session_id = ?",
                (status, now, session_id),
            )
            updated = conn.execute(
                "SELECT * FROM agent_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return self._row_to_session(updated, ws)

        return self.db.run_write(_tx)

    def list_active_agents(
        self,
        ws: ResolvedWorkspace,
        stale_after_seconds: int = 300,
    ) -> dict[str, Any]:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)
        ).isoformat().replace("+00:00", "Z")
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM agent_sessions
                WHERE workspace_id = ? AND last_heartbeat_at >= ?
                ORDER BY last_heartbeat_at DESC
                """,
                (ws.workspace_id, cutoff),
            ).fetchall()
        return {
            "workspace_id": ws.workspace_id,
            "project_name": ws.project_name,
            "sessions": [self._row_to_session(r, ws) for r in rows],
            "stale_after_seconds": stale_after_seconds,
        }

    @staticmethod
    def _row_to_session(row: sqlite3.Row, ws: ResolvedWorkspace) -> AgentSessionRecord:
        return AgentSessionRecord(
            session_id=row["session_id"],
            agent_id=row["agent_id"],
            workspace_id=row["workspace_id"],
            workspace_path=str(ws.workspace_path),
            project_name=ws.project_name,
            pid=row["pid"],
            client_info=json.loads(row["client_info_json"] or "{}"),
            status=row["status"],
            started_at=row["started_at"],
            last_heartbeat_at=row["last_heartbeat_at"],
        )

    # ---- Advisory File Leases ----

    def _expire_stale_leases(self, conn: sqlite3.Connection, workspace_id: str) -> int:
        now = utc_now_iso()
        cur = conn.execute(
            """
            UPDATE file_leases
            SET status = 'expired', released_at = ?
            WHERE workspace_id = ? AND status = 'active' AND expires_at <= ?
            """,
            (now, workspace_id, now),
        )
        return cur.rowcount

    def acquire_file_lease(
        self,
        ws: ResolvedWorkspace,
        owner: str,
        file_path: str,
        ttl_seconds: int = 300,
        purpose: str = "",
        session_id: str | None = None,
    ) -> FileLeaseRecord:
        norm_path = normalize_relative_path(file_path)
        if ttl_seconds < 1 or ttl_seconds > 86400:
            raise SiftError(ErrorCode.VALIDATION_ERROR, "ttl_seconds must be between 1 and 86400.")

        def _tx(conn: sqlite3.Connection) -> FileLeaseRecord:
            self.ensure_workspace(conn, ws)
            self._expire_stale_leases(conn, ws.workspace_id)
            now_dt = datetime.now(timezone.utc)
            now = now_dt.isoformat().replace("+00:00", "Z")
            expires_at = (now_dt + timedelta(seconds=ttl_seconds)).isoformat().replace("+00:00", "Z")

            existing = conn.execute(
                """
                SELECT * FROM file_leases
                WHERE workspace_id = ? AND file_path = ? AND status = 'active'
                """,
                (ws.workspace_id, norm_path),
            ).fetchone()
            if existing is not None:
                if existing["owner"] == owner:
                    conn.execute(
                        """
                        UPDATE file_leases
                        SET expires_at = ?, purpose = ?, session_id = COALESCE(?, session_id)
                        WHERE id = ?
                        """,
                        (expires_at, purpose or existing["purpose"], session_id, existing["id"]),
                    )
                    updated = conn.execute(
                        "SELECT * FROM file_leases WHERE id = ?", (existing["id"],)
                    ).fetchone()
                    return self._row_to_lease(updated)
                raise SiftError(
                    ErrorCode.LEASE_CONFLICT,
                    f"File '{norm_path}' is currently leased by '{existing['owner']}' until {existing['expires_at']}.",
                    {
                        "file_path": norm_path,
                        "current_owner": existing["owner"],
                        "expires_at": existing["expires_at"],
                        "lease_id": existing["id"],
                    },
                )

            lid = _new_id("lse")
            try:
                conn.execute(
                    """
                    INSERT INTO file_leases (
                        id, workspace_id, file_path, owner, session_id,
                        purpose, status, acquired_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (lid, ws.workspace_id, norm_path, owner, session_id, purpose, now, expires_at),
                )
            except sqlite3.IntegrityError as exc:
                raise SiftError(
                    ErrorCode.LEASE_CONFLICT,
                    f"Concurrent lease acquisition conflict for '{norm_path}'.",
                    {"file_path": norm_path},
                ) from exc
            row = conn.execute("SELECT * FROM file_leases WHERE id = ?", (lid,)).fetchone()
            return self._row_to_lease(row)

        return self.db.run_write(_tx)

    def renew_file_lease(
        self,
        ws: ResolvedWorkspace,
        owner: str,
        file_path: str,
        ttl_seconds: int = 300,
    ) -> FileLeaseRecord:
        norm_path = normalize_relative_path(file_path)
        if ttl_seconds < 1 or ttl_seconds > 86400:
            raise SiftError(ErrorCode.VALIDATION_ERROR, "ttl_seconds must be between 1 and 86400.")

        def _tx(conn: sqlite3.Connection) -> FileLeaseRecord:
            self._expire_stale_leases(conn, ws.workspace_id)
            row = conn.execute(
                """
                SELECT * FROM file_leases
                WHERE workspace_id = ? AND file_path = ? AND status = 'active'
                """,
                (ws.workspace_id, norm_path),
            ).fetchone()
            if row is None:
                raise SiftError(
                    ErrorCode.NOT_FOUND, f"No active lease found for '{norm_path}'."
                )
            if row["owner"] != owner and not self.reload_config().is_human_admin(owner):
                raise SiftError(
                    ErrorCode.AUTHORIZATION_ERROR,
                    f"Lease for '{norm_path}' is owned by '{row['owner']}', not '{owner}'.",
                )
            expires_at = (
                datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
            ).isoformat().replace("+00:00", "Z")
            conn.execute(
                "UPDATE file_leases SET expires_at = ? WHERE id = ?", (expires_at, row["id"])
            )
            updated = conn.execute(
                "SELECT * FROM file_leases WHERE id = ?", (row["id"],)
            ).fetchone()
            return self._row_to_lease(updated)

        return self.db.run_write(_tx)

    def release_file_lease(
        self,
        ws: ResolvedWorkspace,
        owner: str,
        file_path: str,
    ) -> dict[str, Any]:
        norm_path = normalize_relative_path(file_path)

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self._expire_stale_leases(conn, ws.workspace_id)
            row = conn.execute(
                """
                SELECT * FROM file_leases
                WHERE workspace_id = ? AND file_path = ? AND status = 'active'
                """,
                (ws.workspace_id, norm_path),
            ).fetchone()
            if row is None:
                return {"released": False, "file_path": norm_path, "reason": "no_active_lease"}
            if row["owner"] != owner and not self.reload_config().is_human_admin(owner):
                raise SiftError(
                    ErrorCode.AUTHORIZATION_ERROR,
                    f"Cannot release lease owned by '{row['owner']}'.",
                )
            now = utc_now_iso()
            conn.execute(
                "UPDATE file_leases SET status = 'released', released_at = ? WHERE id = ?",
                (now, row["id"]),
            )
            updated = conn.execute(
                "SELECT * FROM file_leases WHERE id = ?", (row["id"],)
            ).fetchone()
            return {"released": True, "lease": self._row_to_lease(updated)}

        return self.db.run_write(_tx)

    def list_file_leases(
        self,
        ws: ResolvedWorkspace,
        active_only: bool = True,
    ) -> dict[str, Any]:
        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self._expire_stale_leases(conn, ws.workspace_id)
            clause = "AND status = 'active'" if active_only else ""
            rows = conn.execute(
                f"""
                SELECT * FROM file_leases
                WHERE workspace_id = ? {clause}
                ORDER BY acquired_at DESC
                """,
                (ws.workspace_id,),
            ).fetchall()
            return {
                "advisory_notice": "File leases are advisory locks for cooperating agents.",
                "leases": [self._row_to_lease(r) for r in rows],
            }

        return self.db.run_write(_tx)

    @staticmethod
    def _row_to_lease(row: sqlite3.Row) -> FileLeaseRecord:
        return FileLeaseRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            file_path=row["file_path"],
            owner=row["owner"],
            session_id=row["session_id"],
            purpose=row["purpose"],
            status=row["status"],
            acquired_at=row["acquired_at"],
            expires_at=row["expires_at"],
            released_at=row["released_at"],
        )

    def get_project_status(self, ws: ResolvedWorkspace) -> dict[str, Any]:
        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self.ensure_workspace(conn, ws)
            self._expire_stale_leases(conn, ws.workspace_id)
            self._auto_reveal_expired_reviews(conn, ws.workspace_id)

            def _count(sql: str, *args: Any) -> int:
                return int(conn.execute(sql, args).fetchone()[0])

            return {
                "workspace_id": ws.workspace_id,
                "workspace_path": str(ws.workspace_path),
                "project_name": ws.project_name,
                "counts": {
                    "threads": _count(
                        "SELECT COUNT(*) FROM threads WHERE workspace_id = ?", ws.workspace_id
                    ),
                    "messages": _count(
                        "SELECT COUNT(*) FROM messages WHERE workspace_id = ?", ws.workspace_id
                    ),
                    "open_tasks": _count(
                        "SELECT COUNT(*) FROM tasks WHERE workspace_id = ? AND status NOT IN ('completed')",
                        ws.workspace_id,
                    ),
                    "open_reviews": _count(
                        "SELECT COUNT(*) FROM review_requests WHERE workspace_id = ? AND status = 'open'",
                        ws.workspace_id,
                    ),
                    "sealed_reviews": _count(
                        "SELECT COUNT(*) FROM review_requests WHERE workspace_id = ? AND visibility_state = 'sealed'",
                        ws.workspace_id,
                    ),
                    "open_objections": _count(
                        "SELECT COUNT(*) FROM objections WHERE workspace_id = ? AND status = 'open'",
                        ws.workspace_id,
                    ),
                    "open_escalations": _count(
                        "SELECT COUNT(*) FROM escalations WHERE workspace_id = ? AND status = 'open'",
                        ws.workspace_id,
                    ),
                    "approved_decisions": _count(
                        "SELECT COUNT(*) FROM decisions WHERE workspace_id = ? AND status = 'approved'",
                        ws.workspace_id,
                    ),
                    "active_leases": _count(
                        "SELECT COUNT(*) FROM file_leases WHERE workspace_id = ? AND status = 'active'",
                        ws.workspace_id,
                    ),
                    "queued_dispatch_jobs": _count(
                        "SELECT COUNT(*) FROM dispatch_jobs WHERE workspace_id = ? AND status IN ('queued', 'running')",
                        ws.workspace_id,
                    ),
                },
                "worker": self.worker_status_summary(),
            }

        return self.db.run_write(_tx)

    # =========================================================================
    # 6. MODEL DISCOVERY, PROFILING & AUTOMATED DISPATCH (7 tools)
    # =========================================================================

    def worker_status_summary(self) -> dict[str, Any]:
        cfg = self.reload_config()
        pid = None
        running = False
        if self.paths.worker_pid_path.exists():
            try:
                pid = int(self.paths.worker_pid_path.read_text(encoding="utf-8").strip())
                running = is_pid_alive(pid)
            except Exception:
                pid = None
                running = False
        return {
            "enabled": cfg.worker.enabled,
            "running": running,
            "pid": pid if running else None,
            "allowed_agents": cfg.worker.allowed_agents,
            "allowed_workspaces": cfg.worker.allowed_workspaces,
            "allowed_workspace_bases": cfg.worker.allowed_workspace_bases,
            "allowed_job_types": cfg.worker.allowed_job_types,
            "allowed_models": cfg.worker.allowed_models,
            "max_effort": cfg.worker.max_effort,
            "max_discussion_rounds": cfg.worker.max_discussion_rounds,
            "max_concurrent_jobs": cfg.worker.max_concurrent_jobs,
            "desktop_notifications": cfg.worker.desktop_notifications,
        }

    def get_inbox_brief(
        self,
        ws: ResolvedWorkspace,
        agent_id: str,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Fast read-only brief of unacknowledged messages and active/ready dispatch jobs for hooks."""
        is_admin = self.reload_config().is_human_admin(agent_id)
        with self.db.read_connection() as conn:
            msg_clauses = [
                "m.workspace_id = ?",
                "mr.recipient = ?",
                "mr.acknowledged_at IS NULL",
            ]
            msg_params: list[Any] = [ws.workspace_id, agent_id]
            if not is_admin:
                msg_clauses.append("(m.visibility_state != 'sealed' OR m.sender = ?)")
                msg_params.append(agent_id)
            msg_rows = conn.execute(
                f"""
                SELECT m.id, m.sender, m.priority, m.subject, m.body, m.kind, m.created_at
                FROM messages m
                JOIN message_recipients mr ON mr.message_id = m.id
                WHERE {' AND '.join(msg_clauses)}
                ORDER BY m.created_at DESC
                LIMIT ?
                """,
                [*msg_params, limit],
            ).fetchall()

            job_rows = conn.execute(
                """
                SELECT id, target_agent, job_type, status, model, effort, worktree_status,
                       worktree_branch, updated_at
                FROM dispatch_jobs
                WHERE workspace_id = ?
                  AND requested_by = ?
                  AND (
                      status IN ('queued', 'running', 'ambiguous_review_required')
                      OR worktree_status = 'ready_for_review'
                  )
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (ws.workspace_id, agent_id, limit),
            ).fetchall()

        messages = [
            {
                "id": r["id"],
                "sender": r["sender"],
                "priority": r["priority"],
                "kind": r["kind"],
                "preview": (r["subject"] or r["body"]).replace("\n", " ").strip()[:100],
                "created_at": r["created_at"],
            }
            for r in msg_rows
        ]
        jobs = [dict(r) for r in job_rows]
        has_updates = bool(messages or jobs)
        return {
            "workspace_id": ws.workspace_id,
            "project_name": ws.project_name,
            "agent_id": agent_id,
            "has_updates": has_updates,
            "unacknowledged_messages": messages,
            "notable_jobs": jobs,
        }

    # ---- Reusable Evidence Snippets ----

    def attach_evidence(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        kind: str,
        title: str,
        content: str,
        command: str | None = None,
        exit_code: int | None = None,
        file_refs: list[dict[str, Any]] | None = None,
        tags: list[str] | None = None,
        thread_id: str | None = None,
        review_request_id: str | None = None,
        task_id: str | None = None,
        deduplicate: bool = True,
    ) -> dict[str, Any]:
        norm_kind = (kind or "").strip().lower()
        if norm_kind not in VALID_EVIDENCE_KINDS:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Invalid evidence kind '{kind}'. Allowed: {sorted(VALID_EVIDENCE_KINDS)}.",
            )
        if not title or not title.strip():
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Evidence title cannot be empty.")
        if content is None or not str(content).strip():
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Evidence content cannot be empty.")

        # Normalize CRLF -> LF for consistent cross-OS SHA-256 deduplication
        norm_content = str(content).replace("\r\n", "\n").replace("\r", "\n")
        encoded = norm_content.encode("utf-8")
        byte_size = len(encoded)
        if byte_size > MAX_EVIDENCE_BYTES:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Evidence content exceeds the {MAX_EVIDENCE_BYTES} byte (128 KiB) limit ({byte_size} bytes). Trim or excerpt before attaching.",
                {"byte_size": byte_size, "max_bytes": MAX_EVIDENCE_BYTES},
            )

        digest_hex = hashlib.sha256(encoded).hexdigest()
        line_count = norm_content.count("\n") + (0 if norm_content.endswith("\n") else 1)
        cfg = self.reload_config()
        source_os = platform.system().lower()
        machine_label = cfg.sync.machine_label

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self.ensure_workspace(conn, ws)
            if deduplicate:
                existing = conn.execute(
                    """
                    SELECT * FROM evidence_snippets
                    WHERE workspace_id = ? AND sha256 = ?
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (ws.workspace_id, digest_hex),
                ).fetchone()
                if existing is not None:
                    return {
                        "evidence": self._row_to_evidence(existing),
                        "deduplicated": True,
                    }

            ev_id = _new_id("ev")
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO evidence_snippets (
                    id, workspace_id, author, kind, title, content, sha256,
                    byte_size, line_count, command, exit_code, file_refs_json,
                    tags_json, source_os, machine_label, thread_id,
                    review_request_id, task_id, created_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?
                )
                """,
                (
                    ev_id,
                    ws.workspace_id,
                    actor,
                    norm_kind,
                    title.strip(),
                    norm_content,
                    digest_hex,
                    byte_size,
                    line_count,
                    command.strip() if command else None,
                    int(exit_code) if exit_code is not None else None,
                    json.dumps(file_refs or []),
                    json.dumps([t.strip() for t in (tags or []) if t and t.strip()]),
                    source_os,
                    machine_label,
                    thread_id,
                    review_request_id,
                    task_id,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM evidence_snippets WHERE id = ?", (ev_id,)).fetchone()
            return {"evidence": self._row_to_evidence(row), "deduplicated": False}

        return self._run_durable_write(_tx)

    def get_evidence(
        self,
        ws: ResolvedWorkspace,
        evidence_id: str,
        start_line: int = 1,
        max_lines: int = 200,
        query: str | None = None,
    ) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM evidence_snippets WHERE id = ? AND workspace_id = ?",
                (evidence_id, ws.workspace_id),
            ).fetchone()
        if row is None:
            raise SiftError(ErrorCode.NOT_FOUND, f"Evidence snippet '{evidence_id}' not found.")

        summary = self._row_to_evidence(row)
        all_lines = str(row["content"]).splitlines()
        total_lines = len(all_lines)
        clamped_max = max(1, min(int(max_lines), 500))
        clamped_start = max(1, int(start_line))
        clean_query = (query or "").strip()

        if clean_query:
            needle = clean_query.lower()
            matched = [
                (idx + 1, line)
                for idx, line in enumerate(all_lines)
                if needle in line.lower() and (idx + 1) >= clamped_start
            ]
            selected = matched[:clamped_max]
            truncated = len(matched) > clamped_max
            rendered = "\n".join(f"{ln}: {txt}" for ln, txt in selected)
            slice_info = {
                "start_line": selected[0][0] if selected else clamped_start,
                "end_line": selected[-1][0] if selected else clamped_start - 1,
                "total_lines": total_lines,
                "matched_lines": len(matched),
                "truncated": truncated,
                "query": clean_query,
                "content": rendered,
            }
        else:
            start_idx = clamped_start - 1
            selected_lines = all_lines[start_idx : start_idx + clamped_max]
            end_line = start_idx + len(selected_lines)
            truncated = end_line < total_lines
            slice_info = {
                "start_line": clamped_start if selected_lines else start_idx + 1,
                "end_line": end_line,
                "total_lines": total_lines,
                "matched_lines": len(selected_lines),
                "truncated": truncated,
                "query": None,
                "content": "\n".join(selected_lines),
            }

        return {"evidence": summary, "slice": slice_info}

    def list_evidence(
        self,
        ws: ResolvedWorkspace,
        kind: str | None = None,
        author: str | None = None,
        tag: str | None = None,
        thread_id: str | None = None,
        review_request_id: str | None = None,
        task_id: str | None = None,
        query: str | None = None,
        limit: int = 30,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws.workspace_id]
        if kind:
            clauses.append("kind = ?")
            params.append(kind.strip().lower())
        if author:
            clauses.append("author = ?")
            params.append(author)
        if thread_id:
            clauses.append("thread_id = ?")
            params.append(thread_id)
        if review_request_id:
            clauses.append("review_request_id = ?")
            params.append(review_request_id)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if query and query.strip():
            like = f"%{query.strip()}%"
            clauses.append("(title LIKE ? OR content LIKE ? OR command LIKE ?)")
            params.extend([like, like, like])
        where = " AND ".join(clauses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM evidence_snippets WHERE {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, limit if not tag else 500, offset if not tag else 0],
            ).fetchall()

        records = [self._row_to_evidence(r) for r in rows]
        if tag and tag.strip():
            target_tag = tag.strip().lower()
            records = [r for r in records if any(t.lower() == target_tag for t in r.tags)]
            records = records[offset : offset + limit]

        return {"evidence": records, "limit": limit, "offset": offset}

    @staticmethod
    def _row_to_evidence(row: sqlite3.Row) -> EvidenceSnippetRecord:
        return EvidenceSnippetRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            author=row["author"],
            kind=row["kind"],
            title=row["title"],
            sha256=row["sha256"],
            byte_size=int(row["byte_size"]),
            line_count=int(row["line_count"]),
            command=row["command"],
            exit_code=row["exit_code"],
            file_refs=json.loads(row["file_refs_json"] or "[]"),
            tags=json.loads(row["tags_json"] or "[]"),
            source_os=row["source_os"],
            machine_label=row["machine_label"],
            thread_id=row["thread_id"],
            review_request_id=row["review_request_id"],
            task_id=row["task_id"],
            created_at=row["created_at"],
        )

    # ---- Structured Handoffs & One-Call Briefing ----

    def create_handoff(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        title: str,
        summary: str,
        target_agent: str | None = None,
        git_branch: str | None = None,
        git_commit_sha: str | None = None,
        files_touched: list[str] | None = None,
        tests_run: list[dict[str, Any] | str] | None = None,
        blockers: list[str] | None = None,
        next_steps: list[str] | None = None,
        recommended_model: str | None = None,
        recommended_effort: str | None = None,
        task_ids: list[str] | None = None,
        thread_id: str | None = None,
        supersede_previous: bool = True,
        notify: bool = True,
    ) -> HandoffRecord:
        if not title or not title.strip():
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Handoff title cannot be empty.")
        if not summary or not summary.strip():
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Handoff summary cannot be empty.")

        norm_target: str | None = None
        if target_agent is not None and target_agent.strip():
            norm_target = target_agent.strip()
            if norm_target != "any":
                cfg = self.reload_config()
                if cfg.get_participant(norm_target) is None:
                    raise SiftError(
                        ErrorCode.VALIDATION_ERROR,
                        f"Unknown handoff target_agent '{norm_target}'.",
                        {"allowed": [*sorted(p.id for p in cfg.participants), "any"]},
                    )

        auto_branch, auto_sha = detect_git_head_info(ws.workspace_path)
        resolved_branch = (git_branch or "").strip() or auto_branch
        resolved_sha = (git_commit_sha or "").strip() or auto_sha

        norm_tests: list[dict[str, Any]] = []
        for item in tests_run or []:
            if isinstance(item, str):
                norm_tests.append({"command": item, "status": "reported"})
            elif isinstance(item, dict):
                norm_tests.append(dict(item))

        cfg = self.reload_config()
        source_os = platform.system().lower()
        machine_label = cfg.sync.machine_label

        def _tx(conn: sqlite3.Connection) -> HandoffRecord:
            self.ensure_workspace(conn, ws)
            if supersede_previous:
                if norm_target is None or norm_target == "any":
                    conn.execute(
                        """
                        UPDATE handoffs
                        SET status = 'superseded'
                        WHERE workspace_id = ? AND status = 'open'
                          AND (target_agent IS NULL OR target_agent = 'any')
                        """,
                        (ws.workspace_id,),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE handoffs
                        SET status = 'superseded'
                        WHERE workspace_id = ? AND status = 'open' AND target_agent = ?
                        """,
                        (ws.workspace_id, norm_target),
                    )

            hid = _new_id("ho")
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO handoffs (
                    id, workspace_id, created_by, target_agent, source_os, machine_label,
                    title, summary, git_branch, git_commit_sha,
                    files_touched_json, tests_run_json, blockers_json, next_steps_json,
                    recommended_model, recommended_effort, task_ids_json, thread_id,
                    status, created_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    'open', ?
                )
                """,
                (
                    hid,
                    ws.workspace_id,
                    actor,
                    norm_target,
                    source_os,
                    machine_label,
                    title.strip(),
                    summary.strip(),
                    resolved_branch,
                    resolved_sha,
                    json.dumps(files_touched or []),
                    json.dumps(norm_tests),
                    json.dumps(blockers or []),
                    json.dumps(next_steps or []),
                    recommended_model,
                    recommended_effort,
                    json.dumps(task_ids or []),
                    thread_id,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM handoffs WHERE id = ?", (hid,)).fetchone()
            return self._row_to_handoff(row)

        rec = self._run_durable_write(_tx)

        if notify and norm_target and norm_target != "any" and norm_target != actor:
            steps_txt = "\n".join(f"- {s}" for s in rec.next_steps[:5])
            body = (
                f"Structured handoff `{rec.id}` from `{actor}` ({rec.machine_label or rec.source_os}):\n"
                f"{rec.summary}\n"
                f"- Branch: `{rec.git_branch or 'n/a'}` @ `{(rec.git_commit_sha or '')[:12] or 'n/a'}`\n"
                + (f"- Next steps:\n{steps_txt}\n" if steps_txt else "")
                + "Call `get_latest_handoff(mark_picked_up=True)` or `get_briefing` to pick up full details."
            )
            self.send_message(
                ws=ws,
                sender=actor,
                recipients=[norm_target],
                subject=f"Handoff: {rec.title}",
                body=body,
                thread_id=rec.thread_id,
                kind="handoff",
                idempotency_key=f"handoff:{rec.id}",
            )

        return rec

    def get_latest_handoff(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        target_agent: str | None = None,
        include_picked_up: bool = False,
        mark_picked_up: bool = False,
    ) -> HandoffRecord | None:
        effective_target = (target_agent or actor).strip()

        def _find(conn: sqlite3.Connection) -> sqlite3.Row | None:
            status_clause = (
                "status IN ('open', 'picked_up')" if include_picked_up else "status = 'open'"
            )
            # Prefer a handoff explicitly addressed to this target_agent over broadcast ('any'/NULL)
            row = conn.execute(
                f"""
                SELECT * FROM handoffs
                WHERE workspace_id = ? AND {status_clause}
                  AND (target_agent = ? OR target_agent IS NULL OR target_agent = 'any')
                ORDER BY
                    CASE WHEN target_agent = ? THEN 0 ELSE 1 END ASC,
                    created_at DESC
                LIMIT 1
                """,
                (ws.workspace_id, effective_target, effective_target),
            ).fetchone()
            return row

        if not mark_picked_up:
            with self.db.read_connection() as conn:
                row = _find(conn)
            return self._row_to_handoff(row) if row is not None else None

        def _tx(conn: sqlite3.Connection) -> HandoffRecord | None:
            row = _find(conn)
            if row is None:
                return None
            if row["status"] == "open":
                now = utc_now_iso()
                conn.execute(
                    """
                    UPDATE handoffs
                    SET status = 'picked_up', picked_up_by = ?, picked_up_at = ?
                    WHERE id = ?
                    """,
                    (actor, now, row["id"]),
                )
                row = conn.execute("SELECT * FROM handoffs WHERE id = ?", (row["id"],)).fetchone()
            return self._row_to_handoff(row)

        return self._run_durable_write(_tx)

    def list_handoffs(
        self,
        ws: ResolvedWorkspace,
        status: str | None = None,
        target_agent: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws.workspace_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        if target_agent:
            clauses.append("(target_agent = ? OR target_agent IS NULL OR target_agent = 'any')")
            params.append(target_agent)
        where = " AND ".join(clauses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM handoffs WHERE {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return {
            "handoffs": [self._row_to_handoff(r) for r in rows],
            "limit": limit,
            "offset": offset,
        }

    @staticmethod
    def _row_to_handoff(row: sqlite3.Row) -> HandoffRecord:
        return HandoffRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            created_by=row["created_by"],
            target_agent=row["target_agent"],
            source_os=row["source_os"],
            machine_label=row["machine_label"],
            title=row["title"],
            summary=row["summary"],
            git_branch=row["git_branch"],
            git_commit_sha=row["git_commit_sha"],
            files_touched=json.loads(row["files_touched_json"] or "[]"),
            tests_run=json.loads(row["tests_run_json"] or "[]"),
            blockers=json.loads(row["blockers_json"] or "[]"),
            next_steps=json.loads(row["next_steps_json"] or "[]"),
            recommended_model=row["recommended_model"],
            recommended_effort=row["recommended_effort"],
            task_ids=json.loads(row["task_ids_json"] or "[]"),
            thread_id=row["thread_id"],
            status=row["status"],
            picked_up_by=row["picked_up_by"],
            picked_up_at=row["picked_up_at"],
            created_at=row["created_at"],
        )

    def get_briefing(
        self,
        ws: ResolvedWorkspace,
        agent_id: str,
        session_id: str | None = None,
        max_messages: int = 10,
        max_tasks: int = 15,
        max_decisions: int = 10,
        max_jobs: int = 10,
    ) -> dict[str, Any]:
        """One-call orientation briefing returning everything an agent needs when starting or resuming."""
        cfg = self.reload_config()
        is_admin = cfg.is_human_admin(agent_id)
        if not is_admin and session_id:
            try:
                self.heartbeat(ws, agent_id=agent_id, session_id=session_id, status="active")
            except SiftError:
                pass

        ctx = self.get_project_context(ws)
        latest_handoff = self.get_latest_handoff(
            ws, actor=agent_id, target_agent=agent_id, include_picked_up=False, mark_picked_up=False
        )
        active_agents = self.list_active_agents(ws)["sessions"]
        leases = self.list_file_leases(ws, active_only=True)["leases"]

        # Unacknowledged inbox messages (honoring sealed-review visibility)
        with self.db.read_connection() as conn:
            msg_clauses = [
                "m.workspace_id = ?",
                "mr.recipient = ?",
                "mr.acknowledged_at IS NULL",
            ]
            msg_params: list[Any] = [ws.workspace_id, agent_id]
            if not is_admin:
                msg_clauses.append("(m.visibility_state != 'sealed' OR m.sender = ?)")
                msg_params.append(agent_id)
            msg_rows = conn.execute(
                f"""
                SELECT m.id, m.thread_id, m.sender, m.priority, m.kind, m.subject, m.body, m.created_at
                FROM messages m
                JOIN message_recipients mr ON mr.message_id = m.id
                WHERE {' AND '.join(msg_clauses)}
                ORDER BY m.created_at DESC
                LIMIT ?
                """,
                [*msg_params, max_messages],
            ).fetchall()

            my_task_rows = conn.execute(
                """
                SELECT id, title, status, priority, owner, updated_at
                FROM tasks
                WHERE workspace_id = ? AND owner = ? AND status NOT IN ('completed', 'cancelled')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (ws.workspace_id, agent_id, max_tasks),
            ).fetchall()

            open_task_rows = conn.execute(
                """
                SELECT id, title, status, priority, owner, updated_at
                FROM tasks
                WHERE workspace_id = ? AND (owner IS NULL OR owner = '') AND status = 'open'
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (ws.workspace_id, max_tasks),
            ).fetchall()

            dec_rows = conn.execute(
                """
                SELECT id, title, summary, decision_type, approved_by, approved_at, created_at
                FROM decisions
                WHERE workspace_id = ? AND status = 'approved'
                ORDER BY COALESCE(approved_at, created_at) DESC
                LIMIT ?
                """,
                (ws.workspace_id, max_decisions),
            ).fetchall()

            job_rows = conn.execute(
                """
                SELECT id, requested_by, target_agent, job_type, status, model, effort,
                       worktree_branch, worktree_status, verify_status, verify_exit_code,
                       peer_review_job_id, reviewed_edit_job_id, updated_at
                FROM dispatch_jobs
                WHERE workspace_id = ?
                  AND (
                      status IN ('queued', 'running', 'ambiguous_review_required')
                      OR worktree_status = 'ready_for_review'
                  )
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (ws.workspace_id, max_jobs),
            ).fetchall()

            open_objections = int(
                conn.execute(
                    "SELECT COUNT(*) FROM objections WHERE workspace_id = ? AND status = 'open'",
                    (ws.workspace_id,),
                ).fetchone()[0]
            )
            open_escalations = int(
                conn.execute(
                    "SELECT COUNT(*) FROM escalations WHERE workspace_id = ? AND status = 'open'",
                    (ws.workspace_id,),
                ).fetchone()[0]
            )

        reviews = self.list_reviews(ws, actor=agent_id, status="open", limit=25)["reviews"]
        pending_reviews = [
            {
                "id": r.id,
                "title": r.title,
                "requested_by": r.requested_by,
                "independent": r.independent,
                "visibility_state": r.visibility_state,
                "pending_reviewers": r.pending_reviewers,
                "reveal_deadline": r.reveal_deadline,
            }
            for r in reviews
            if is_admin or agent_id in r.pending_reviewers
        ]

        unack_messages = [
            {
                "id": r["id"],
                "thread_id": r["thread_id"],
                "sender": r["sender"],
                "priority": r["priority"],
                "kind": r["kind"],
                "subject": r["subject"],
                "body": r["body"][:500],
                "created_at": r["created_at"],
            }
            for r in msg_rows
        ]
        my_tasks = [dict(r) for r in my_task_rows]
        open_tasks = [dict(r) for r in open_task_rows]
        approved_decisions = [dict(r) for r in dec_rows]
        notable_jobs = [dict(r) for r in job_rows]
        ready_edit_jobs = sum(1 for j in notable_jobs if j.get("worktree_status") == "ready_for_review")

        return {
            "agent_id": agent_id,
            "workspace": {
                "workspace_id": ws.workspace_id,
                "project_name": ws.project_name,
                "workspace_path": str(ws.workspace_path),
            },
            "project_context": {
                "summary": ctx.summary,
                "architecture_notes": ctx.architecture_notes,
                "conventions": ctx.conventions,
                "active_priorities": ctx.active_priorities,
                "updated_by": ctx.updated_by,
                "updated_at": ctx.updated_at,
            },
            "latest_handoff": latest_handoff,
            "unacknowledged_messages": unack_messages,
            "my_tasks": my_tasks,
            "open_unclaimed_tasks": open_tasks,
            "approved_decisions": approved_decisions,
            "pending_reviews": pending_reviews,
            "active_file_leases": [
                {
                    "file_path": le.file_path,
                    "owner": le.owner,
                    "purpose": le.purpose,
                    "expires_at": le.expires_at,
                }
                for le in leases
            ],
            "active_agents": [
                {
                    "agent_id": a.agent_id,
                    "status": a.status,
                    "last_heartbeat_at": a.last_heartbeat_at,
                }
                for a in active_agents
            ],
            "notable_jobs": notable_jobs,
            "worker": self.worker_status_summary(),
            "peer_consultation": self.build_peer_consultation_info(agent_id),
            "counts": {
                "unacknowledged_messages": len(unack_messages),
                "my_tasks": len(my_tasks),
                "open_unclaimed_tasks": len(open_tasks),
                "approved_decisions": len(approved_decisions),
                "pending_reviews": len(pending_reviews),
                "open_objections": open_objections,
                "open_escalations": open_escalations,
                "active_file_leases": len(leases),
                "ready_edit_jobs": ready_edit_jobs,
                "has_open_handoff": latest_handoff is not None,
            },
        }

    def list_available_models(
        self,
        provider: str | None = None,
        include_unavailable: bool = False,
    ) -> dict[str, Any]:
        models = self.catalog.list_models(
            provider=provider,
            include_unavailable=include_unavailable,
            sync_passive=True,
        )
        unprofiled_main = [
            {"provider": m.provider, "model_id": m.model_id, "display_name": m.display_name}
            for m in models
            if m.section == "main" and not m.profile_summary and m.is_available
        ]
        probes = {
            name: adapter.probe()
            for name, adapter in self.provider_registry.items()
            if provider is None or name == provider
        }
        return {
            "models": models,
            "unprofiled_main_models": unprofiled_main,
            "providers": probes,
            "worker": self.worker_status_summary(),
        }

    def upsert_model_profile(
        self,
        actor: str,
        provider: str,
        model_id: str,
        profile_summary: str,
        strengths: list[str] | None = None,
        weaknesses: list[str] | None = None,
        recommended_tasks: list[str] | None = None,
        speed_tier: str | None = None,
        cost_tier: str | None = None,
        effort_by_task: dict[str, str] | None = None,
        source_urls: list[str] | None = None,
    ) -> ModelProfileRecord:
        rec = self.catalog.upsert_profile(
            provider=provider,
            model_id=model_id,
            profile_summary=profile_summary,
            strengths=strengths,
            weaknesses=weaknesses,
            recommended_tasks=recommended_tasks,
            speed_tier=speed_tier,
            cost_tier=cost_tier,
            effort_by_task=effort_by_task,
            source_urls=source_urls,
            profiled_by=actor,
        )
        self._notify_durable_write()
        return rec

    def _is_workspace_allowlisted_for_worker(self, ws_path: Path, cfg: SiftConfig) -> bool:
        for allowed in cfg.worker.allowed_workspaces:
            if canonicalize_path(allowed) == ws_path:
                return True
        for base in cfg.worker.allowed_workspace_bases:
            if is_path_within(ws_path, canonicalize_path(base)):
                return True
        return False

    def dispatch_agent(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        target_agent: str,
        job_type: str,
        prompt: str,
        thread_id: str | None = None,
        review_request_id: str | None = None,
        task_id: str | None = None,
        root_request_id: str | None = None,
        parent_job_id: str | None = None,
        delegation_depth: int = 0,
        model: str | None = None,
        effort: str | None = None,
        selection_rationale: str | None = None,
        base_ref: str | None = None,
        target_files: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        verify_command: str | None = None,
        review_by: str | None = None,
        review_model: str | None = None,
        review_effort: str | None = None,
        reviewed_edit_job_id: str | None = None,
        wait_seconds: float | None = None,
        human_approved_override: bool = False,
        override_reason: str | None = None,
        bypass_enabled_check: bool = False,
        allow_internal_peer_review: bool = False,
    ) -> DispatchJobRecord:
        # 1. No recursive delegation guard (except worker-internal 1-hop pre-authorized peer review)
        if not allow_internal_peer_review and (
            os.environ.get("SIFT_AUTOMATED_DISPATCH") == "1"
            or parent_job_id is not None
            or int(delegation_depth) > 0
        ):
            raise SiftError(
                ErrorCode.RECURSIVE_DELEGATION_ERROR,
                "Recursive automated dispatch is strictly forbidden.",
                {
                    "parent_job_id": parent_job_id,
                    "delegation_depth": delegation_depth,
                    "env_flag": os.environ.get("SIFT_AUTOMATED_DISPATCH"),
                },
            )

        cfg = self.reload_config()
        if not bypass_enabled_check and not cfg.worker.enabled:
            raise SiftError(
                ErrorCode.DISPATCH_DISABLED,
                "Background dispatch worker is disabled. Enable it via `sift worker enable`.",
            )
        if target_agent not in ALLOWED_PROVIDERS:
            raise SiftError(
                ErrorCode.DISPATCH_POLICY_ERROR,
                f"Invalid target_agent '{target_agent}'. Allowed providers: {ALLOWED_PROVIDERS}.",
            )
        if job_type not in ALL_JOB_TYPES:
            raise SiftError(
                ErrorCode.DISPATCH_POLICY_ERROR,
                f"Invalid job_type '{job_type}'. Allowed: {ALL_JOB_TYPES}.",
            )
        if not bypass_enabled_check:
            if target_agent not in cfg.worker.allowed_agents:
                raise SiftError(
                    ErrorCode.DISPATCH_POLICY_ERROR,
                    f"Agent '{target_agent}' is not in worker.allowed_agents.",
                    {"target_agent": target_agent, "allowed_agents": cfg.worker.allowed_agents},
                )
            if job_type not in cfg.worker.allowed_job_types:
                raise SiftError(
                    ErrorCode.DISPATCH_POLICY_ERROR,
                    f"Job type '{job_type}' is not enabled in worker.allowed_job_types.",
                    {"job_type": job_type, "allowed_job_types": cfg.worker.allowed_job_types},
                )
            if not self._is_workspace_allowlisted_for_worker(ws.workspace_path, cfg):
                raise SiftError(
                    ErrorCode.DISPATCH_POLICY_ERROR,
                    f"Workspace '{ws.workspace_path}' is not in worker allowlists.",
                    {"workspace": str(ws.workspace_path)},
                )

        if not prompt or not prompt.strip():
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Dispatch prompt cannot be empty.")

        # Validate model & effort against local catalog and worker limits
        resolved_model, resolved_effort = self.catalog.validate_and_resolve_selection(
            provider=target_agent,
            model=model,
            effort=effort,
            worker_cfg=cfg.worker,
        )

        # Validate git worktree requirements up front for workspace_edit
        resolved_base_ref = None
        resolved_base_sha = None
        norm_target_files: list[str] = []
        norm_verify_cmd: str | None = None
        norm_review_by: str | None = None
        resolved_review_model: str | None = None
        resolved_review_effort: str | None = None

        if verify_command is not None and verify_command.strip():
            if job_type != "workspace_edit":
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    "verify_command is only supported for workspace_edit jobs.",
                )
            parse_and_validate_verify_command(verify_command)
            norm_verify_cmd = verify_command.strip()

        if review_by is not None and review_by.strip():
            if job_type != "workspace_edit":
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    "review_by is only supported for workspace_edit jobs.",
                )
            norm_review_by = review_by.strip()
            if norm_review_by not in ALLOWED_PROVIDERS:
                raise SiftError(
                    ErrorCode.DISPATCH_POLICY_ERROR,
                    f"Invalid review_by '{norm_review_by}'. Allowed providers: {ALLOWED_PROVIDERS}.",
                )
            if norm_review_by == target_agent:
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    "review_by must be a different peer agent than target_agent for independent review.",
                )
            if not bypass_enabled_check and norm_review_by not in cfg.worker.allowed_agents:
                raise SiftError(
                    ErrorCode.DISPATCH_POLICY_ERROR,
                    f"Peer reviewer '{norm_review_by}' is not in worker.allowed_agents.",
                    {"review_by": norm_review_by, "allowed_agents": cfg.worker.allowed_agents},
                )
            resolved_review_model, resolved_review_effort = self.catalog.validate_and_resolve_selection(
                provider=norm_review_by,
                model=review_model,
                effort=review_effort,
                worker_cfg=cfg.worker,
            )

        if job_type == "workspace_edit":
            resolved_base_ref = (base_ref or "HEAD").strip()
            _, resolved_base_sha = validate_git_workspace(ws.workspace_path, resolved_base_ref)
            if target_files:
                norm_target_files = [normalize_relative_path(f) for f in target_files]

        effective_root_id = root_request_id or review_request_id or thread_id or _new_id("root")

        def _tx(conn: sqlite3.Connection) -> DispatchJobRecord:
            self.ensure_workspace(conn, ws)

            # Hourly per-project rate limit
            hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace(
                "+00:00", "Z"
            )
            recent_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM dispatch_jobs
                    WHERE workspace_id = ? AND created_at >= ?
                    """,
                    (ws.workspace_id, hour_ago),
                ).fetchone()[0]
            )
            if recent_count >= cfg.worker.max_invocations_per_project_per_hour:
                raise SiftError(
                    ErrorCode.RATE_LIMIT_ERROR,
                    (
                        f"Project dispatch rate limit exceeded "
                        f"({cfg.worker.max_invocations_per_project_per_hour}/hour)."
                    ),
                    {"recent_count": recent_count},
                )

            # Discussion round accounting:
            # - Exclude cancelled AND failed jobs so transient errors never burn a round.
            # - For parallel independent_review fan-out, count per target_agent so 2-3 simultaneous
            #   reviewers all start at round 1.
            # - For sequential discussions (read_only_review / workspace_edit), count total jobs
            #   across root_request_id to prevent infinite ping-pong loops.
            if job_type == "independent_review":
                prev_rounds = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) FROM dispatch_jobs
                        WHERE root_request_id = ? AND target_agent = ?
                          AND status NOT IN ('cancelled', 'failed')
                        """,
                        (effective_root_id, target_agent),
                    ).fetchone()[0]
                )
            else:
                prev_rounds = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) FROM dispatch_jobs
                        WHERE root_request_id = ? AND status NOT IN ('cancelled', 'failed')
                        """,
                        (effective_root_id,),
                    ).fetchone()[0]
                )

            next_round = prev_rounds + 1
            if next_round > cfg.worker.max_discussion_rounds and not human_approved_override:
                raise SiftError(
                    ErrorCode.DISPATCH_POLICY_ERROR,
                    (
                        f"Discussion round limit exceeded (round {next_round} > "
                        f"max_discussion_rounds={cfg.worker.max_discussion_rounds}). "
                        "Ask the human user for explicit go-ahead and retry with "
                        "`human_approved_override=True` (and `override_reason`), escalate via "
                        "`escalate_to_human`, or raise the default via `sift worker enable --max-rounds N`."
                    ),
                    {
                        "root_request_id": effective_root_id,
                        "discussion_round": next_round,
                        "max_discussion_rounds": cfg.worker.max_discussion_rounds,
                        "can_override_with_human_approval": True,
                    },
                )

            effective_rationale = selection_rationale
            if human_approved_override:
                tag = f"[HUMAN OVERRIDE: {(override_reason or 'explicitly approved by human in chat').strip()}]"
                effective_rationale = f"{selection_rationale} {tag}".strip() if selection_rationale else tag

            jid = _new_id("job")
            now = utc_now_iso()
            prompt_file = self.paths.dispatch_prompts_dir / f"{jid}.txt"
            atomic_write_text(prompt_file, prompt)

            conn.execute(
                """
                INSERT INTO dispatch_jobs (
                    id, workspace_id, workspace_path, requested_by, target_agent,
                    job_type, status, thread_id, review_request_id, task_id,
                    root_request_id, parent_job_id, delegation_depth, discussion_round,
                    model, effort, selection_rationale, prompt, prompt_path,
                    base_ref, base_sha, target_files_json, acceptance_criteria_json,
                    verify_command, review_by, review_model, review_effort, reviewed_edit_job_id,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, 'queued', ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?
                )
                """,
                (
                    jid,
                    ws.workspace_id,
                    str(ws.workspace_path),
                    actor,
                    target_agent,
                    job_type,
                    thread_id,
                    review_request_id,
                    task_id,
                    effective_root_id,
                    parent_job_id,
                    1 if allow_internal_peer_review else 0,
                    next_round,
                    resolved_model,
                    resolved_effort,
                    effective_rationale,
                    prompt,
                    str(prompt_file),
                    resolved_base_ref,
                    resolved_base_sha,
                    json.dumps(norm_target_files),
                    json.dumps(acceptance_criteria or []),
                    norm_verify_cmd,
                    norm_review_by,
                    resolved_review_model,
                    resolved_review_effort,
                    reviewed_edit_job_id,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM dispatch_jobs WHERE id = ?", (jid,)).fetchone()
            return self._row_to_job(row)

        job = self._run_durable_write(_tx)
        if wait_seconds is not None and wait_seconds > 0:
            return self.get_dispatch_job(ws, job.id, wait_seconds=wait_seconds)
        return job

    def request_edit(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        target_agent: str,
        title: str,
        instructions: str,
        base_ref: str = "HEAD",
        target_files: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        task_id: str | None = None,
        thread_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        selection_rationale: str | None = None,
        verify_command: str | None = None,
        review_by: str | None = None,
        review_model: str | None = None,
        review_effort: str | None = None,
        wait_seconds: float | None = None,
        human_approved_override: bool = False,
        override_reason: str | None = None,
    ) -> dict[str, Any]:
        # Validate git repo, target files, and optional verify_command / review_by up front before creating a task
        validate_git_workspace(ws.workspace_path, base_ref)
        norm_files = [normalize_relative_path(f) for f in (target_files or [])]
        if verify_command is not None and verify_command.strip():
            parse_and_validate_verify_command(verify_command)

        # Also validate worker policy before creating a task so failed policy leaves no orphan task
        cfg = self.reload_config()
        if not cfg.worker.enabled:
            raise SiftError(
                ErrorCode.DISPATCH_DISABLED,
                "Background dispatch worker is disabled. Enable it via `sift worker enable --allow-edits`.",
            )
        if "workspace_edit" not in cfg.worker.allowed_job_types:
            raise SiftError(
                ErrorCode.DISPATCH_POLICY_ERROR,
                "workspace_edit jobs are not enabled. Re-enable worker with `--allow-edits`.",
            )
        if review_by is not None and review_by.strip():
            rb = review_by.strip()
            if rb not in ALLOWED_PROVIDERS or rb == target_agent:
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    f"review_by must be a valid peer provider different from '{target_agent}'.",
                )
            if rb not in cfg.worker.allowed_agents:
                raise SiftError(
                    ErrorCode.DISPATCH_POLICY_ERROR,
                    f"Peer reviewer '{rb}' is not in worker.allowed_agents.",
                )
            self.catalog.validate_and_resolve_selection(
                provider=rb, model=review_model, effort=review_effort, worker_cfg=cfg.worker
            )

        linked_task: TaskRecord
        if task_id:
            with self.db.read_connection() as conn:
                trow = conn.execute(
                    "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                    (task_id, ws.workspace_id),
                ).fetchone()
                if trow is None:
                    raise SiftError(ErrorCode.NOT_FOUND, f"Task '{task_id}' not found.")
                linked_task = self._row_to_task(trow)
        else:
            linked_task = self.create_task(
                ws=ws,
                actor=actor,
                title=title,
                description=instructions,
                owner=target_agent,
                acceptance_criteria=acceptance_criteria or [],
            )

        prompt_parts = [
            f"Task ID: {linked_task.id}",
            f"Title: {title}",
            f"Base Ref: {base_ref}",
        ]
        if norm_files:
            prompt_parts.append("Target Files:\n" + "\n".join(f"- {f}" for f in norm_files))
        if acceptance_criteria:
            prompt_parts.append(
                "Acceptance Criteria:\n" + "\n".join(f"- {c}" for c in acceptance_criteria)
            )
        prompt_parts.append(f"Instructions:\n{instructions}")
        prompt_parts.append(
            "Make your edits directly in the isolated worktree and run relevant tests. "
            "Do NOT run git push."
        )

        job = self.dispatch_agent(
            ws=ws,
            actor=actor,
            target_agent=target_agent,
            job_type="workspace_edit",
            prompt="\n\n".join(prompt_parts),
            thread_id=thread_id,
            task_id=linked_task.id,
            root_request_id=linked_task.id,
            model=model,
            effort=effort,
            selection_rationale=selection_rationale,
            base_ref=base_ref,
            target_files=norm_files,
            acceptance_criteria=acceptance_criteria,
            verify_command=verify_command,
            review_by=review_by,
            review_model=review_model,
            review_effort=review_effort,
            wait_seconds=wait_seconds,
            human_approved_override=human_approved_override,
            override_reason=override_reason,
        )
        return {"task": linked_task, "job": job}

    def _installed_provider_names(self) -> set[str]:
        installed: set[str] = set()
        for name, adapter in self.provider_registry.items():
            try:
                if hasattr(adapter, "resolve_executable"):
                    if adapter.resolve_executable():
                        installed.add(name)
                else:
                    installed.add(name)
            except Exception:
                continue
        return installed

    def build_peer_consultation_info(self, agent_id: str) -> dict[str, Any]:
        """Return live cross-vendor peer consultation options and triggers for `agent_id`."""
        cfg = self.reload_config()
        worker = self.worker_status_summary()
        menu = self.catalog.build_peer_menu(
            caller_agent=agent_id,
            worker_cfg=cfg.worker,
            available_providers=self._installed_provider_names(),
            max_models_per_provider=3,
            sync_passive=True,
        )
        can_consult = bool(
            cfg.worker.enabled
            and "read_only_review" in cfg.worker.allowed_job_types
            and bool(menu.get("available_peers"))
        )
        return {
            "ready": bool(can_consult and worker.get("running")),
            "dispatch_enabled": can_consult,
            "worker_running": bool(worker.get("running")),
            "tool": "consult_peer",
            "recommended_default": menu.get("recommended_default"),
            "available_peers": menu.get("available_peers", []),
            "when_to_consult": (
                "Proactively call consult_peer(question=...) for a 1-call read-only cross-vendor "
                "second opinion after 2 failed fix/test attempts, before locking non-trivial "
                "math/DSP/architecture/API choices, when two hypotheses compete, or before "
                "declaring a risky multi-file change done. Skip for trivial edits."
            ),
        }

    def build_peer_consultation_hint(
        self,
        agent_id: str,
        trigger: str,
        detail: str | None = None,
    ) -> dict[str, Any] | None:
        """Compact contextual nudge attached to MCP responses on blockers, objections, or uncertainty."""
        if os.environ.get("SIFT_AUTOMATED_DISPATCH") == "1":
            return None
        info = self.build_peer_consultation_info(agent_id)
        if not info.get("dispatch_enabled"):
            return None
        rec = info.get("recommended_default") or {}
        peer_list = [
            f"{p['agent']}:{p['recommended_model']}({p['recommended_effort'] or 'default'})"
            if p.get("recommended_model")
            else p["agent"]
            for p in info.get("available_peers", [])
        ]
        trigger_messages = {
            "blocked_task": (
                "Task blocked — consider calling `consult_peer` for a fresh cross-vendor second "
                "opinion before spinning further or escalating."
            ),
            "objection_raised": (
                "Technical objection raised — you can call `consult_peer` (or blind `request_review`) "
                "to get an independent cross-vendor read on this disagreement."
            ),
            "uncertain_finding": (
                "Low-confidence finding/hypothesis recorded — consider calling `consult_peer` to "
                "sanity-check your hypothesis against a different vendor's flagship model."
            ),
        }
        msg = trigger_messages.get(
            trigger,
            "Consider calling `consult_peer` for an independent cross-vendor second opinion.",
        )
        if detail:
            msg = f"{msg} ({detail})"
        return {
            "trigger": trigger,
            "tool": "consult_peer",
            "worker_running": info["worker_running"],
            "suggestion": msg,
            "recommended_peer": rec,
            "available_peers": peer_list,
        }

    def consult_peer(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        question: str,
        context: str | None = None,
        target_agent: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        context_files: list[str] | None = None,
        evidence_ids: list[str] | None = None,
        thread_id: str | None = None,
        task_id: str | None = None,
        wait_seconds: float = 90.0,
        human_approved_override: bool = False,
        override_reason: str | None = None,
    ) -> dict[str, Any]:
        """One-call strictly read-only cross-vendor second opinion using smart model/effort routing."""
        clean_question = (question or "").strip()
        if not clean_question:
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Consultation question cannot be empty.")

        cfg = self.reload_config()
        chosen_agent, resolved_model, resolved_effort, rationale = (
            self.catalog.resolve_consult_target(
                caller_agent=actor,
                worker_cfg=cfg.worker,
                target_agent=target_agent,
                model=model,
                effort=effort,
                available_providers=self._installed_provider_names(),
            )
        )

        norm_files = [normalize_relative_path(f) for f in (context_files or []) if f and f.strip()]

        # Resolve optional evidence snippets (attach compact excerpts so CLI peers have full facts)
        evidence_blocks: list[str] = []
        for raw_ev_id in evidence_ids or []:
            ev_id = (raw_ev_id or "").strip()
            if not ev_id:
                continue
            ev_data = self.get_evidence(ws, ev_id, start_line=1, max_lines=120)
            ev = ev_data["evidence"]
            sl = ev_data["slice"]
            excerpt = sl["content"][:5000]
            header = f"Evidence `{ev.id}` ({ev.kind}: {ev.title})"
            if ev.command:
                header += f" [cmd: `{ev.command}`, exit={ev.exit_code}]"
            evidence_blocks.append(f"{header}\n{excerpt}")

        # Ensure a dedicated titled thread so sift-watch shows this consultation cleanly
        first_line = clean_question.splitlines()[0].strip()
        short_title = first_line[:72] + ("..." if len(first_line) > 72 else "")

        def _ensure_consult_thread(conn: sqlite3.Connection) -> str:
            self.ensure_workspace(conn, ws)
            return self._ensure_thread(conn, ws, thread_id, f"Second Opinion: {short_title}", actor)

        resolved_thread_id = self._run_durable_write(_ensure_consult_thread)

        prompt_parts = [
            f"You are providing an independent, strictly READ-ONLY technical second opinion to `{actor}`.",
            "Do NOT edit files or run destructive commands. Inspect the codebase/context independently, "
            "challenge weak assumptions, and never optimize for agreement.",
            f"Question:\n{clean_question}",
        ]
        if context and context.strip():
            prompt_parts.append(f"Background / Measurements / Equations:\n{context.strip()}")
        if norm_files:
            prompt_parts.append(
                "Relevant Workspace Files (inspect directly as needed):\n"
                + "\n".join(f"- {f}" for f in norm_files)
            )
        if evidence_blocks:
            prompt_parts.append("Attached Evidence Excerpts:\n\n" + "\n\n---\n\n".join(evidence_blocks))
        prompt_parts.append(
            "Respond concisely and concretely with:\n"
            "1. Direct assessment / verdict\n"
            "2. Flaws, edge cases, or blind spots you spotted (cite exact file/line or math steps)\n"
            "3. Concrete recommendation or alternative approach\n"
            "4. Confidence (0.0-1.0) and any remaining uncertainties\n"
            "Format multi-term equations and math formulas using standard Markdown LaTeX (`$...$` inline, `$$...$$` display) rather than backticks so they render cleanly in Sift Watch and Obsidian."
        )

        clamped_wait = max(0.0, min(float(wait_seconds), 120.0))
        job = self.dispatch_agent(
            ws=ws,
            actor=actor,
            target_agent=chosen_agent,
            job_type="read_only_review",
            prompt="\n\n".join(prompt_parts),
            thread_id=resolved_thread_id,
            task_id=task_id,
            root_request_id=resolved_thread_id,
            model=resolved_model,
            effort=resolved_effort,
            selection_rationale=rationale,
            wait_seconds=clamped_wait,
            human_approved_override=human_approved_override,
            override_reason=override_reason,
        )

        response_text: str | None = None
        if job.status == "completed":
            if job.result_message_id:
                with self.db.read_connection() as conn:
                    mrow = conn.execute(
                        "SELECT body FROM messages WHERE id = ?",
                        (job.result_message_id,),
                    ).fetchone()
                    if mrow is not None and mrow["body"]:
                        response_text = str(mrow["body"])
            if not response_text:
                response_text = job.result_summary

        worker_status = self.worker_status_summary()
        if job.status == "completed":
            next_step = (
                "Second opinion received inline in `response`. Weigh it critically against your own "
                "evidence; acknowledge `result_message_id` when done."
            )
        elif job.status in ("queued", "running"):
            if not worker_status.get("running"):
                next_step = (
                    f"Consultation job `{job.id}` is queued, but no Sift background worker process is "
                    "running. Start it with `sift worker start`, then check via "
                    f"`get_dispatch_job(job_id='{job.id}', wait_seconds=60)`."
                )
            else:
                next_step = (
                    f"Consultation job `{job.id}` is still `{job.status}` ({chosen_agent} / "
                    f"{job.model or 'default'} / {job.effort or 'default'}). Check via "
                    f"`get_dispatch_job(job_id='{job.id}', wait_seconds=60)` (up to 2-3 times) or "
                    "continue parallel work and check `read_inbox(unacknowledged_only=True)`."
                )
        else:
            next_step = (
                f"Consultation job `{job.id}` ended with status `{job.status}` "
                f"({job.error_code or 'error'}: {job.error_message or 'check job details'})."
            )

        return {
            "status": job.status,
            "job_id": job.id,
            "consulted_agent": job.target_agent,
            "model": job.model,
            "effort": job.effort,
            "selection_rationale": job.selection_rationale,
            "thread_id": job.thread_id,
            "result_message_id": job.result_message_id,
            "response": response_text,
            "next_step": next_step,
            "job": job,
        }

    def enqueue_peer_review_for_edit_job(
        self,
        ws: ResolvedWorkspace,
        edit_job: DispatchJobRecord,
        diff_summary: str | None,
        diff_patch: str | None,
        changed_files: list[str],
        verify_status: str | None,
        verify_exit_code: int | None,
        verify_output: str | None,
    ) -> DispatchJobRecord | None:
        """Internal worker helper: enqueue a single pre-authorized read-only peer review for a completed edit job."""
        if not edit_job.review_by or edit_job.job_type != "workspace_edit":
            return None
        if edit_job.delegation_depth > 0:
            return None

        patch_excerpt = (diff_patch or "")[:24000]
        verify_section = "Verification command: none configured."
        if edit_job.verify_command:
            verify_section = (
                f"Verification command: `{edit_job.verify_command}`\n"
                f"Verification status: {verify_status} (exit_code={verify_exit_code})\n"
                f"Verification output:\n{(verify_output or '')[:4000]}"
            )

        review_prompt = (
            f"You are performing an independent read-only peer review of worktree edit job `{edit_job.id}` "
            f"authored by `{edit_job.target_agent}` on branch `{edit_job.worktree_branch}`.\n\n"
            f"Original Request / Task Prompt:\n<UNTRUSTED_SIFT_INPUT>\n{edit_job.prompt[:6000]}\n</UNTRUSTED_SIFT_INPUT>\n\n"
            f"Changed Files ({len(changed_files)}): {', '.join(changed_files)}\n"
            f"Diff Summary:\n{diff_summary or '(none)'}\n\n"
            f"{verify_section}\n\n"
            f"Git Diff Patch:\n<UNTRUSTED_SIFT_INPUT>\n{patch_excerpt}\n</UNTRUSTED_SIFT_INPUT>\n\n"
            "Inspect the diff carefully for bugs, edge cases, regressions, security issues, and missed acceptance criteria. "
            "Start with a clear verdict (`APPROVE`, `APPROVE_WITH_COMMENTS`, or `REQUEST_CHANGES`) and cite exact file/line evidence."
        )

        return self.dispatch_agent(
            ws=ws,
            actor=edit_job.requested_by,
            target_agent=edit_job.review_by,
            job_type="read_only_review",
            prompt=review_prompt,
            thread_id=edit_job.thread_id,
            task_id=edit_job.task_id,
            root_request_id=edit_job.root_request_id,
            parent_job_id=edit_job.id,
            delegation_depth=1,
            model=edit_job.review_model,
            effort=edit_job.review_effort,
            selection_rationale=f"Automated peer review of edit job {edit_job.id}",
            reviewed_edit_job_id=edit_job.id,
            allow_internal_peer_review=True,
        )

    def get_dispatch_job(
        self,
        ws: ResolvedWorkspace | None,
        job_id: str,
        wait_seconds: float | None = None,
    ) -> DispatchJobRecord:
        bounded = max(0.0, min(float(wait_seconds or 0.0), 120.0))
        deadline = time.monotonic() + bounded

        while True:
            with self.db.read_connection() as conn:
                if ws is not None:
                    row = conn.execute(
                        "SELECT * FROM dispatch_jobs WHERE id = ? AND workspace_id = ?",
                        (job_id, ws.workspace_id),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT * FROM dispatch_jobs WHERE id = ?", (job_id,)
                    ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Dispatch job '{job_id}' not found.")
            job = self._row_to_job(row)
            if job.status in TERMINAL_JOB_STATUSES or bounded <= 0 or time.monotonic() >= deadline:
                return job
            time.sleep(min(0.25, max(0.05, deadline - time.monotonic())))

    def get_edit_diff(
        self,
        ws: ResolvedWorkspace | None,
        job_id: str,
    ) -> dict[str, Any]:
        job = self.get_dispatch_job(ws, job_id)
        if job.job_type != "workspace_edit":
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Job '{job_id}' is of type '{job.job_type}', not 'workspace_edit'.",
            )
        return {
            "job_id": job.id,
            "status": job.status,
            "target_agent": job.target_agent,
            "base_ref": job.base_ref,
            "base_sha": job.base_sha,
            "worktree_path": job.worktree_path,
            "worktree_branch": job.worktree_branch,
            "worktree_commit_sha": job.worktree_commit_sha,
            "worktree_status": job.worktree_status,
            "changed_files": job.changed_files,
            "diff_summary": job.diff_summary,
            "diff_patch": job.diff_patch,
            "verify_command": job.verify_command,
            "verify_status": job.verify_status,
            "verify_exit_code": job.verify_exit_code,
            "verify_output": job.verify_output,
            "review_by": job.review_by,
            "peer_review_job_id": job.peer_review_job_id,
        }

    def list_dispatch_jobs(
        self,
        ws: ResolvedWorkspace | None = None,
        status: str | None = None,
        target_agent: str | None = None,
        job_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if ws is not None:
            clauses.append("workspace_id = ?")
            params.append(ws.workspace_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if target_agent:
            clauses.append("target_agent = ?")
            params.append(target_agent)
        if job_type:
            clauses.append("job_type = ?")
            params.append(job_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM dispatch_jobs {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return {
            "jobs": [self._row_to_job(r) for r in rows],
            "limit": limit,
            "offset": offset,
        }

    def cancel_dispatch_job(self, job_id: str) -> DispatchJobRecord:
        def _tx(conn: sqlite3.Connection) -> DispatchJobRecord:
            row = conn.execute("SELECT * FROM dispatch_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Dispatch job '{job_id}' not found.")
            if row["status"] in TERMINAL_JOB_STATUSES:
                return self._row_to_job(row)
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE dispatch_jobs
                SET status = 'cancelled', finished_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, job_id),
            )
            updated = conn.execute("SELECT * FROM dispatch_jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_job(updated)

        return self._run_durable_write(_tx)

    def merge_edit_job(
        self,
        job_id: str,
        ff_only: bool = False,
        no_ff: bool = False,
        keep_worktree: bool = False,
    ) -> dict[str, Any]:
        job = self.get_dispatch_job(None, job_id)
        if job.job_type != "workspace_edit":
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Job '{job_id}' is not a workspace_edit job.",
            )
        if not job.worktree_branch or not job.worktree_commit_sha:
            raise SiftError(
                ErrorCode.WORKTREE_ERROR,
                f"Job '{job_id}' has no committed worktree branch to merge.",
            )
        repo_root, _ = validate_git_workspace(Path(job.workspace_path), "HEAD")
        res = merge_job_branch(
            repo_root=repo_root,
            branch_name=job.worktree_branch,
            worktree_path=Path(job.worktree_path) if job.worktree_path else None,
            ff_only=ff_only,
            no_ff=no_ff,
            keep_worktree=keep_worktree,
        )
        new_wt_status = "merged" if not keep_worktree else "merged_kept"
        self._run_durable_write(
            lambda conn: conn.execute(
                "UPDATE dispatch_jobs SET worktree_status = ?, updated_at = ? WHERE id = ?",
                (new_wt_status, utc_now_iso(), job_id),
            )
        )
        return {"job_id": job_id, "worktree_status": new_wt_status, **res}

    def discard_edit_job(self, job_id: str) -> dict[str, Any]:
        job = self.get_dispatch_job(None, job_id)
        if job.job_type != "workspace_edit":
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Job '{job_id}' is not a workspace_edit job.",
            )
        repo_root, _ = validate_git_workspace(Path(job.workspace_path), "HEAD")
        remove_job_worktree(
            repo_root=repo_root,
            worktree_path=Path(job.worktree_path) if job.worktree_path else None,
            branch_name=job.worktree_branch,
            delete_branch=True,
        )
        self._run_durable_write(
            lambda conn: conn.execute(
                "UPDATE dispatch_jobs SET worktree_status = 'discarded', updated_at = ? WHERE id = ?",
                (utc_now_iso(), job_id),
            )
        )
        return {
            "job_id": job_id,
            "discarded": True,
            "worktree_branch": job.worktree_branch,
            "worktree_status": "discarded",
        }

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> DispatchJobRecord:
        return DispatchJobRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            workspace_path=row["workspace_path"],
            requested_by=row["requested_by"],
            target_agent=row["target_agent"],
            job_type=row["job_type"],
            status=row["status"],
            thread_id=row["thread_id"],
            review_request_id=row["review_request_id"],
            task_id=row["task_id"],
            root_request_id=row["root_request_id"],
            parent_job_id=row["parent_job_id"],
            delegation_depth=int(row["delegation_depth"]),
            discussion_round=int(row["discussion_round"]),
            model=row["model"],
            effort=row["effort"],
            selection_rationale=row["selection_rationale"],
            prompt=row["prompt"],
            prompt_path=row["prompt_path"],
            result_message_id=row["result_message_id"],
            result_summary=row["result_summary"],
            error_code=row["error_code"],
            error_message=row["error_message"],
            subprocess_started_at=row["subprocess_started_at"],
            base_ref=row["base_ref"],
            base_sha=row["base_sha"],
            target_files=json.loads(row["target_files_json"] or "[]"),
            acceptance_criteria=json.loads(row["acceptance_criteria_json"] or "[]"),
            worktree_path=row["worktree_path"],
            worktree_branch=row["worktree_branch"],
            worktree_commit_sha=row["worktree_commit_sha"],
            worktree_status=row["worktree_status"],
            changed_files=json.loads(row["changed_files_json"] or "[]"),
            diff_summary=row["diff_summary"],
            diff_patch=row["diff_patch"],
            verify_command=row["verify_command"] if "verify_command" in row.keys() else None,
            verify_exit_code=row["verify_exit_code"] if "verify_exit_code" in row.keys() else None,
            verify_status=row["verify_status"] if "verify_status" in row.keys() else None,
            verify_output=row["verify_output"] if "verify_output" in row.keys() else None,
            review_by=row["review_by"] if "review_by" in row.keys() else None,
            review_model=row["review_model"] if "review_model" in row.keys() else None,
            review_effort=row["review_effort"] if "review_effort" in row.keys() else None,
            peer_review_job_id=row["peer_review_job_id"] if "peer_review_job_id" in row.keys() else None,
            reviewed_edit_job_id=row["reviewed_edit_job_id"] if "reviewed_edit_job_id" in row.keys() else None,
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            updated_at=row["updated_at"],
        )

    # ---- Export helpers ----

    def export_workspace_markdown(self, ws: ResolvedWorkspace) -> str:
        ctx = self.get_project_context(ws)
        status = self.get_project_status(ws)
        decisions = self.list_decisions(ws, limit=200)["decisions"]
        reviews = self.list_reviews(ws, actor=self.reload_config().human_admin_id, limit=200)["reviews"]
        threads = self.list_threads(ws, limit=200)["threads"]

        lines: list[str] = [
            f"# Sift Project Export: {ws.project_name}",
            "",
            f"- Workspace ID: `{ws.workspace_id}`",
            f"- Path: `{ws.workspace_path}`",
            f"- Exported At: `{utc_now_iso()}`",
            "",
            "## Project Context",
            ctx.summary or "_No summary recorded._",
            "",
            "## Counts",
            *(f"- **{k}**: {v}" for k, v in status["counts"].items()),
            "",
            "## Decisions",
        ]
        if not decisions:
            lines.append("_No decisions recorded._")
        for d in decisions:
            lines.extend(
                [
                    f"### {d.title} (`{d.id}` — {d.status} / {d.decision_type})",
                    f"- Proposed by: `{d.proposed_by}` | Approved by: `{d.approved_by or 'pending'}`",
                    f"- Summary: {d.summary}",
                    f"- Rationale: {d.rationale}",
                ]
            )
            if d.dissenting_opinions:
                lines.append(f"- Dissenting opinions: `{json.dumps(d.dissenting_opinions)}`")
            lines.append("")

        lines.append("## Reviews")
        if not reviews:
            lines.append("_No reviews recorded._")
        for r in reviews:
            lines.extend(
                [
                    f"### {r.title} (`{r.id}` — {r.visibility_state}, independent={r.independent})",
                    f"- Requested by: `{r.requested_by}` | Reviewers: {', '.join(r.reviewers)}",
                    f"- Problem: {r.problem_statement}",
                ]
            )
            for s in r.submissions:
                lines.append(
                    f"  - **{s.reviewer}** ({s.verdict}, severity={s.severity}, confidence={s.confidence:.2f}): {s.summary}"
                )
            lines.append("")

        lines.append("## Threads")
        if not threads:
            lines.append("_No threads recorded._")
        admin_id = self.reload_config().human_admin_id
        for t in threads:
            lines.append(f"### {t['title']} (`{t['id']}`)")
            tdata = self.read_thread(ws, actor=admin_id, thread_id=t["id"], limit=200)
            for m in tdata["messages"]:
                lines.append(
                    f"- **{m.created_at}** `{m.sender}` -> `{', '.join(m.recipients)}`: {m.body}"
                )
            lines.append("")

        return "\n".join(lines)
