"""Core domain logic for Sift, strictly decoupled from MCP stdio, CLI, and background worker."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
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
    changed_files_for_commit,
    detect_clean_git_head,
    detect_git_head_info,
    detect_tests_touched,
    is_commit_ancestor,
    merge_job_branch,
    parse_and_validate_verify_command,
    remove_job_worktree,
    validate_git_workspace,
)

VALID_PRIORITIES = {"low", "normal", "high", "urgent"}
VALID_UPDATE_TASK_STATUSES = {"open", "assigned", "in_progress", "cancelled"}
VALID_USER_MESSAGE_KINDS = {"direct", "reply", "broadcast", "conclusion"}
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
                "handoffs",
                "evidence_snippets",
            ):
                conn.execute(
                    f"UPDATE {table} SET workspace_id = ? WHERE workspace_id = ?",
                    (ws.workspace_id, old_id),
                )
            # Handle 1:1 tables where workspace_id is PRIMARY KEY
            for pk_table in ("project_context", "workspace_settings"):
                has_new = conn.execute(
                    f"SELECT 1 FROM {pk_table} WHERE workspace_id = ?", (ws.workspace_id,)
                ).fetchone()
                if has_new is None:
                    conn.execute(
                        f"UPDATE {pk_table} SET workspace_id = ? WHERE workspace_id = ?",
                        (ws.workspace_id, old_id),
                    )
                else:
                    conn.execute(f"DELETE FROM {pk_table} WHERE workspace_id = ?", (old_id,))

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
        kind: str = "broadcast",
        include_human: bool = True,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        references: list[dict[str, Any]] | None = None,
        sender_session_id: str | None = None,
    ) -> dict[str, Any]:
        if kind not in {"broadcast", "conclusion"}:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Invalid broadcast message kind '{kind}'. Allowed: ['broadcast', 'conclusion'].",
            )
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
            kind=kind,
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
        kind: str = "reply",
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        references: list[dict[str, Any]] | None = None,
        sender_session_id: str | None = None,
    ) -> dict[str, Any]:
        if kind not in {"reply", "conclusion"}:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                f"Invalid reply message kind '{kind}'. Allowed: ['reply', 'conclusion'].",
            )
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
            kind=kind,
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

    # ---- Workspace Settings (human-configured verify command & staleness threshold) ----

    def resolve_workspace_verify_command(self, ws: ResolvedWorkspace) -> str | None:
        """Resolve the human-configured verify command (local OS config override first, then synced DB setting)."""
        cfg = self.reload_config()
        overrides = cfg.worker.workspace_verify_commands or {}
        for key in (str(ws.workspace_path), ws.workspace_id, ws.project_name):
            val = overrides.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT verify_command FROM workspace_settings WHERE workspace_id = ?",
                (ws.workspace_id,),
            ).fetchone()
            if row is not None and row["verify_command"] and str(row["verify_command"]).strip():
                return str(row["verify_command"]).strip()
        return None

    def get_workspace_settings(self, ws: ResolvedWorkspace) -> dict[str, Any]:
        cfg = self.reload_config()
        overrides = cfg.worker.workspace_verify_commands or {}
        local_override: str | None = None
        for key in (str(ws.workspace_path), ws.workspace_id, ws.project_name):
            val = overrides.get(key)
            if isinstance(val, str) and val.strip():
                local_override = val.strip()
                break
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM workspace_settings WHERE workspace_id = ?",
                (ws.workspace_id,),
            ).fetchone()
        db_cmd = str(row["verify_command"]).strip() if row is not None and row["verify_command"] else None
        stale_hours = int(row["stale_after_hours"]) if row is not None and row["stale_after_hours"] is not None else 72
        return {
            "workspace_id": ws.workspace_id,
            "project_name": ws.project_name,
            "workspace_path": str(ws.workspace_path),
            "verify_command": db_cmd,
            "local_override_verify_command": local_override,
            "effective_verify_command": local_override or db_cmd,
            "stale_after_hours": stale_hours,
            "updated_by": row["updated_by"] if row is not None else None,
            "updated_at": row["updated_at"] if row is not None else None,
        }

    def set_workspace_settings(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        verify_command: str | None = None,
        clear_verify_command: bool = False,
        stale_after_hours: int | None = None,
    ) -> dict[str, Any]:
        if not self.reload_config().is_human_admin(actor):
            raise SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                "Only the human administrator can configure trusted workspace verification settings.",
                {"actor": actor},
            )
        if clear_verify_command and verify_command is not None:
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                "Cannot both set and clear verify_command in the same call.",
            )
        norm_cmd: str | None = None
        if verify_command is not None:
            parse_and_validate_verify_command(verify_command)
            norm_cmd = verify_command.strip()
        if stale_after_hours is not None and (stale_after_hours < 1 or stale_after_hours > 8760):
            raise SiftError(
                ErrorCode.VALIDATION_ERROR,
                "stale_after_hours must be between 1 and 8760.",
            )

        def _tx(conn: sqlite3.Connection) -> None:
            self.ensure_workspace(conn, ws)
            existing = conn.execute(
                "SELECT * FROM workspace_settings WHERE workspace_id = ?",
                (ws.workspace_id,),
            ).fetchone()
            now = utc_now_iso()
            next_cmd = (
                None
                if clear_verify_command
                else (norm_cmd if verify_command is not None else (existing["verify_command"] if existing else None))
            )
            next_stale = (
                int(stale_after_hours)
                if stale_after_hours is not None
                else (int(existing["stale_after_hours"]) if existing else 72)
            )
            conn.execute(
                """
                INSERT INTO workspace_settings (workspace_id, verify_command, stale_after_hours, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id) DO UPDATE SET
                    verify_command = excluded.verify_command,
                    stale_after_hours = excluded.stale_after_hours,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (ws.workspace_id, next_cmd, next_stale, actor, now),
            )

        self._run_durable_write(_tx)
        return self.get_workspace_settings(ws)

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
        norm_status: str | None = None
        if status is not None:
            norm_status = status.strip().lower()
            if norm_status == "completed":
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    "Cannot mark a task completed via update_task; use complete_task instead so completion gates and assurance levels are recorded.",
                    {"task_id": task_id},
                )
            if norm_status == "blocked":
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    "Cannot mark a task blocked via update_task; use block_task(reason=...) instead.",
                    {"task_id": task_id},
                )
            if norm_status == "reopened":
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    "Cannot reopen a task via update_task; use reopen_task instead.",
                    {"task_id": task_id},
                )
            if norm_status not in VALID_UPDATE_TASK_STATUSES:
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    f"Invalid task status '{status}'. Allowed in update_task: {sorted(VALID_UPDATE_TASK_STATUSES)}.",
                    {"task_id": task_id, "status": status},
                )

        def _tx(conn: sqlite3.Connection) -> TaskRecord:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                (task_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Task '{task_id}' not found.")
            if norm_status is not None and row["status"] in {"completed", "cancelled"} and norm_status != row["status"]:
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    f"Cannot transition task '{task_id}' out of '{row['status']}' via update_task; use reopen_task instead.",
                    {"task_id": task_id, "current_status": row["status"], "requested_status": norm_status},
                )
            now = utc_now_iso()
            updates: dict[str, Any] = {}
            changes: dict[str, dict[str, Any]] = {}
            scope_changed = False
            if title is not None:
                clean_title = title.strip()
                if clean_title != row["title"]:
                    updates["title"] = clean_title
                    changes["title"] = {"old": row["title"], "new": clean_title}
            if description is not None and description != row["description"]:
                updates["description"] = description
                changes["description"] = {"old": row["description"], "new": description}
                scope_changed = True
            if priority is not None and priority != row["priority"]:
                updates["priority"] = priority
                changes["priority"] = {"old": row["priority"], "new": priority}
            if norm_status is not None and norm_status != row["status"]:
                updates["status"] = norm_status
                changes["status"] = {"old": row["status"], "new": norm_status}
            if dependencies is not None:
                old_deps = json.loads(row["dependencies_json"] or "[]")
                if dependencies != old_deps:
                    updates["dependencies_json"] = json.dumps(dependencies)
                    changes["dependencies"] = {"old": old_deps, "new": dependencies}
            if acceptance_criteria is not None:
                old_ac = json.loads(row["acceptance_criteria_json"] or "[]")
                if acceptance_criteria != old_ac:
                    updates["acceptance_criteria_json"] = json.dumps(acceptance_criteria)
                    changes["acceptance_criteria"] = {"old": old_ac, "new": acceptance_criteria}
                    scope_changed = True

            # Material scope change ALWAYS bumps proof_epoch and invalidates any existing/in-flight proof
            if scope_changed:
                next_epoch = int(row["proof_epoch"] or 1) + 1
                updates["proof_epoch"] = next_epoch
                if (
                    row["assurance_level"] == "verified"
                    or row["check_status"] is not None
                    or row["verified_sha"] is not None
                    or row["peer_verdict"] is not None
                ):
                    updates["assurance_level"] = "claimed" if row["status"] == "completed" else "none"
                    updates["verified_sha"] = None
                    updates["check_status"] = None
                    updates["check_command"] = None
                    updates["check_exit_code"] = None
                    updates["check_evidence_id"] = None
                    updates["check_tests_touched"] = 0
                    updates["peer_verdict"] = None
                    updates["peer_reviewer"] = None
                    updates["peer_review_id"] = None
                changes["proof_invalidated"] = {"reason": "material_scope_change", "new_proof_epoch": next_epoch}

            if updates:
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(
                    f"UPDATE tasks SET {set_clause}, updated_at = ? WHERE id = ?",
                    [*updates.values(), now, task_id],
                )
            elif note and note.strip():
                conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task_id))
            # Note: an empty no-op update_task does NOT bump updated_at (prevents stale-clock gaming)

            if updates or (note and note.strip()):
                self._record_task_event(
                    conn,
                    task_id,
                    ws.workspace_id,
                    actor,
                    "updated",
                    {"fields": list(updates.keys()), "changes": changes, "note": note},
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

    @staticmethod
    def parse_peer_review_verdict(text: str | None) -> str | None:
        """Strictly extract an explicit peer review verdict token, skipping fenced blocks/quotes and rejecting conditional prose."""
        if not text:
            return None
        # Require explicit verdict token to end the line or be followed immediately by punctuation (rejecting "Verdict: APPROVE only if...")
        verdict_line_pat = re.compile(
            r"^(?:overall\s+)?verdict\s*[:\-\u2013\u2014]\s*(APPROVE_WITH_COMMENTS|REQUEST_CHANGES|APPROVE|REJECT)(?:\s*(?:[:\-\u2013\u2014.!,(]|$))",
            re.IGNORECASE,
        )
        standalone_pat = re.compile(
            r"^(APPROVE_WITH_COMMENTS|REQUEST_CHANGES|APPROVE|REJECT)(?:\s*(?:[:\-\u2013\u2014.!,(]|$))",
            re.IGNORECASE,
        )
        in_fence = False
        for raw_line in text.splitlines()[:50]:
            stripped = raw_line.strip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                in_fence = not in_fence
                continue
            if in_fence or not stripped or stripped.startswith(">"):
                continue
            # Strip headings, bullets, numbered list prefixes ("1. ", "2) "), bold, and backticks
            cleaned = re.sub(r"^(?:[#*\-\s]+|\d+[.)]\s+)+", "", stripped)
            cleaned = cleaned.replace("`", "").replace("**", "").replace("__", "").strip()
            m = verdict_line_pat.match(cleaned)
            if m:
                return m.group(1).lower()
            m2 = standalone_pat.match(cleaned)
            if m2:
                return m2.group(1).lower()
        return None

    def _collect_task_contradictions(
        self,
        conn: sqlite3.Connection,
        ws: ResolvedWorkspace,
        task_row: sqlite3.Row,
        *,
        ignore_stale_check_failure: bool = False,
    ) -> list[dict[str, Any]]:
        # Auto-reveal any expired blind reviews before evaluating contradictions
        self._auto_reveal_expired_reviews(conn, ws.workspace_id)
        task_id = str(task_row["id"])
        task_epoch = int(task_row["proof_epoch"] or 1)
        contradictions: list[dict[str, Any]] = []

        # 1. Open major/critical/blocker objections directly targeting this task (case-insensitive target_type)
        obj_rows = conn.execute(
            """
            SELECT id, raised_by, severity, summary
            FROM objections
            WHERE workspace_id = ? AND status = 'open'
              AND LOWER(target_type) = 'task' AND target_id = ?
              AND severity IN ('major', 'critical', 'blocker')
            ORDER BY created_at DESC
            """,
            (ws.workspace_id, task_id),
        ).fetchall()
        for o in obj_rows:
            contradictions.append(
                {
                    "kind": "open_objection",
                    "objection_id": o["id"],
                    "raised_by": o["raised_by"],
                    "severity": o["severity"],
                    "summary": o["summary"],
                }
            )

        # 2. Active/unmerged edit jobs (keep ready_for_review visible across epochs!), active verify/peer jobs, and failed checks in this proof_epoch
        job_rows = conn.execute(
            """
            SELECT id, job_type, status, worktree_status, verify_status, verify_exit_code,
                   verify_command_trusted, worktree_branch, reviewed_edit_job_id,
                   task_proof_epoch,
                   COALESCE(finished_at, updated_at) AS completed_ts
            FROM dispatch_jobs
            WHERE workspace_id = ? AND task_id = ?
              AND (
                  COALESCE(task_proof_epoch, ?) = ?
                  OR (job_type = 'workspace_edit' AND worktree_status = 'ready_for_review')
              )
            ORDER BY COALESCE(finished_at, updated_at) DESC
            """,
            (ws.workspace_id, task_id, task_epoch, task_epoch),
        ).fetchall()
        latest_any_pass_ts: str | None = None
        latest_trusted_pass_ts: str | None = None
        for j in job_rows:
            if (
                j["status"] == "completed"
                and j["verify_status"] == "passed"
                and str(j["worktree_status"] or "") not in {"discarded", "cleaned"}
            ):
                ts = str(j["completed_ts"])
                if latest_any_pass_ts is None or ts > latest_any_pass_ts:
                    latest_any_pass_ts = ts
                if int(j["verify_command_trusted"] or 0) == 1:
                    if latest_trusted_pass_ts is None or ts > latest_trusted_pass_ts:
                        latest_trusted_pass_ts = ts

        for j in job_rows:
            jtype = str(j["job_type"])
            jstat = str(j["status"])
            wt_stat = str(j["worktree_status"] or "")
            if jtype == "workspace_edit":
                if jstat in {"queued", "running", "ambiguous_review_required"}:
                    contradictions.append(
                        {
                            "kind": "active_edit_job",
                            "job_id": j["id"],
                            "status": jstat,
                            "branch": j["worktree_branch"],
                        }
                    )
                elif wt_stat == "ready_for_review":
                    contradictions.append(
                        {
                            "kind": "unmerged_edit_job",
                            "job_id": j["id"],
                            "branch": j["worktree_branch"],
                            "worktree_status": wt_stat,
                        }
                    )
            elif jtype == "workspace_verify" and jstat in {"queued", "running", "ambiguous_review_required"}:
                contradictions.append(
                    {
                        "kind": "active_verify_job",
                        "job_id": j["id"],
                        "status": jstat,
                    }
                )
            elif j["reviewed_edit_job_id"] and jstat in {"queued", "running"}:
                contradictions.append(
                    {
                        "kind": "active_peer_review",
                        "job_id": j["id"],
                        "reviewed_edit_job_id": j["reviewed_edit_job_id"],
                        "status": jstat,
                    }
                )

            if (
                not ignore_stale_check_failure
                and jstat == "completed"
                and j["verify_status"] in {"failed", "timeout", "error"}
                and wt_stat not in {"discarded", "cleaned"}
            ):
                is_trusted_fail = int(j["verify_command_trusted"] or 0) == 1
                superseding_ts = latest_trusted_pass_ts if is_trusted_fail else latest_any_pass_ts
                if superseding_ts is None or str(j["completed_ts"]) >= superseding_ts:
                    contradictions.append(
                        {
                            "kind": "failed_verification_job",
                            "job_id": j["id"],
                            "verify_status": j["verify_status"],
                            "verify_exit_code": j["verify_exit_code"],
                            "trusted": is_trusted_fail,
                        }
                    )

        # 3. Task-level failed check or rejecting peer verdict
        if not ignore_stale_check_failure and task_row["check_status"] in {"failed", "timeout", "error"}:
            if not any(c["kind"] == "failed_verification_job" for c in contradictions):
                contradictions.append(
                    {
                        "kind": "failed_task_check",
                        "check_status": task_row["check_status"],
                        "check_exit_code": task_row["check_exit_code"],
                        "check_command": task_row["check_command"],
                    }
                )

        if task_row["peer_verdict"] in CHANGE_VERDICTS:
            contradictions.append(
                {
                    "kind": "peer_rejected",
                    "peer_verdict": task_row["peer_verdict"],
                    "peer_reviewer": task_row["peer_reviewer"],
                    "peer_review_id": task_row["peer_review_id"],
                }
            )

        # 4. Linked formal review_requests (via typed task_id + proof_epoch): block on pending sealed reviews OR visible request_changes/reject
        rev_rows = conn.execute(
            """
            SELECT id, title, visibility_state
            FROM review_requests
            WHERE workspace_id = ? AND task_id = ?
              AND COALESCE(task_proof_epoch, ?) = ?
            ORDER BY updated_at DESC
            """,
            (ws.workspace_id, task_id, task_epoch, task_epoch),
        ).fetchall()
        for rev in rev_rows:
            if rev["visibility_state"] == "sealed":
                contradictions.append(
                    {
                        "kind": "review_pending",
                        "review_request_id": rev["id"],
                        "title": rev["title"],
                    }
                )
                continue
            subs = conn.execute(
                """
                SELECT reviewer, verdict, severity, summary, updated_at
                FROM review_submissions
                WHERE review_request_id = ? AND visibility_state = 'visible'
                ORDER BY updated_at DESC
                """,
                (rev["id"],),
            ).fetchall()
            for sub in subs:
                if sub["verdict"] in CHANGE_VERDICTS:
                    contradictions.append(
                        {
                            "kind": "review_request_changes",
                            "review_request_id": rev["id"],
                            "reviewer": sub["reviewer"],
                            "verdict": sub["verdict"],
                            "severity": sub["severity"],
                            "summary": str(sub["summary"])[:200],
                        }
                    )

        return contradictions

    def _collect_task_proof(
        self,
        conn: sqlite3.Connection,
        ws: ResolvedWorkspace,
        task_row: sqlite3.Row,
        actor: str,
    ) -> dict[str, Any]:
        task_id = str(task_row["id"])
        task_epoch = int(task_row["proof_epoch"] or 1)
        check_status = task_row["check_status"]
        check_command = task_row["check_command"]
        check_exit_code = task_row["check_exit_code"]
        check_evidence_id = task_row["check_evidence_id"]
        check_tests_touched = bool(task_row["check_tests_touched"])
        verified_sha = task_row["verified_sha"]
        check_trusted = False

        # Verify whether existing task-level check_status came from a trusted job in the current proof_epoch
        if check_status == "passed" and verified_sha:
            trusted_row = conn.execute(
                """
                SELECT 1 FROM dispatch_jobs
                WHERE workspace_id = ? AND task_id = ?
                  AND COALESCE(task_proof_epoch, ?) = ?
                  AND status = 'completed'
                  AND verify_status = 'passed'
                  AND verify_command_trusted = 1
                  AND COALESCE(worktree_status, '') NOT IN ('discarded', 'cleaned')
                  AND (verify_sha = ? OR worktree_commit_sha = ?)
                LIMIT 1
                """,
                (ws.workspace_id, task_id, task_epoch, task_epoch, verified_sha, verified_sha),
            ).fetchone()
            check_trusted = trusted_row is not None

        # Recover trusted worker verification ONLY from current proof_epoch jobs (never across reopen/scope changes!)
        if not check_trusted:
            vjob = conn.execute(
                """
                SELECT id, job_type, worktree_commit_sha, verify_sha, verify_status,
                       verify_command, verify_exit_code, tests_touched, worktree_status
                FROM dispatch_jobs
                WHERE workspace_id = ? AND task_id = ?
                  AND COALESCE(task_proof_epoch, ?) = ?
                  AND status = 'completed'
                  AND verify_status = 'passed'
                  AND verify_command_trusted = 1
                  AND (
                      job_type = 'workspace_verify'
                      OR (job_type = 'workspace_edit' AND worktree_status IN ('merged', 'merged_kept'))
                  )
                ORDER BY COALESCE(finished_at, updated_at) DESC
                LIMIT 1
                """,
                (ws.workspace_id, task_id, task_epoch, task_epoch),
            ).fetchone()
            if vjob is not None:
                sha = vjob["verify_sha"] or vjob["worktree_commit_sha"]
                if sha:
                    check_status = "passed"
                    check_command = vjob["verify_command"]
                    check_exit_code = vjob["verify_exit_code"]
                    check_tests_touched = bool(vjob["tests_touched"])
                    verified_sha = sha
                    check_trusted = True

        # Orthogonal independent peer review proof: exclude ALL implementers/owners/completers (prevent self-approval!)
        excluded_authors: set[str] = {actor}
        if task_row["owner"]:
            excluded_authors.add(str(task_row["owner"]))
        if task_row["created_by"]:
            excluded_authors.add(str(task_row["created_by"]))
        for erow in conn.execute(
            """
            SELECT DISTINCT target_agent FROM dispatch_jobs
            WHERE workspace_id = ? AND task_id = ? AND job_type = 'workspace_edit'
              AND COALESCE(task_proof_epoch, ?) = ?
            """,
            (ws.workspace_id, task_id, task_epoch, task_epoch),
        ).fetchall():
            if erow["target_agent"]:
                excluded_authors.add(str(erow["target_agent"]))

        peer_verdict = task_row["peer_verdict"]
        peer_reviewer = task_row["peer_reviewer"]
        peer_review_id = task_row["peer_review_id"]
        if peer_reviewer and peer_reviewer in excluded_authors and peer_verdict in APPROVE_VERDICTS:
            peer_verdict = None
            peer_reviewer = None
            peer_review_id = None

        if not peer_verdict:
            rev_rows = conn.execute(
                """
                SELECT id
                FROM review_requests
                WHERE workspace_id = ? AND task_id = ?
                  AND COALESCE(task_proof_epoch, ?) = ?
                  AND visibility_state = 'visible'
                ORDER BY updated_at DESC
                """,
                (ws.workspace_id, task_id, task_epoch, task_epoch),
            ).fetchall()
            for rev in rev_rows:
                subs = conn.execute(
                    """
                    SELECT reviewer, verdict
                    FROM review_submissions
                    WHERE review_request_id = ? AND visibility_state = 'visible'
                    ORDER BY updated_at DESC
                    """,
                    (rev["id"],),
                ).fetchall()
                if any(s["verdict"] in CHANGE_VERDICTS for s in subs):
                    continue
                for sub in subs:
                    if sub["reviewer"] not in excluded_authors and sub["verdict"] in APPROVE_VERDICTS:
                        peer_verdict = sub["verdict"]
                        peer_reviewer = sub["reviewer"]
                        peer_review_id = rev["id"]
                        break
                if peer_verdict:
                    break

        return {
            "verified_sha": verified_sha,
            "check_status": check_status,
            "check_command": check_command,
            "check_exit_code": check_exit_code,
            "check_evidence_id": check_evidence_id,
            "check_tests_touched": check_tests_touched,
            "check_trusted": check_trusted,
            "peer_verdict": peer_verdict,
            "peer_reviewer": peer_reviewer,
            "peer_review_id": peer_review_id,
        }

    def finalize_workspace_verify_atomic(
        self,
        ws: ResolvedWorkspace,
        job_id: str,
        task_id: str | None,
        requested_by: str,
        verify_sha: str | None,
        verify_command: str,
        verify_status: str,
        verify_exit_code: int | None,
        verify_output: str,
        result_summary: str,
        check_evidence_id: str | None,
        tests_touched: bool,
        touched_files: list[str],
        resolution_summary: str = "",
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        """Atomically commit workspace_verify job outcome + task proof/completion in ONE SQLite transaction."""
        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            now = utc_now_iso()
            jrow = conn.execute(
                "SELECT * FROM dispatch_jobs WHERE id = ? AND workspace_id = ?",
                (job_id, ws.workspace_id),
            ).fetchone()
            if jrow is None or jrow["job_type"] != "workspace_verify":
                raise SiftError(ErrorCode.NOT_FOUND, f"workspace_verify job '{job_id}' not found.")

            # Guard against cancellation/race: only finalize if the job is still 'running'
            if jrow["status"] != "running":
                if task_id:
                    job_ep = jrow["task_proof_epoch"]
                    other_active = conn.execute(
                        """
                        SELECT 1 FROM dispatch_jobs
                        WHERE task_id = ? AND job_type = 'workspace_verify'
                          AND id != ? AND status IN ('queued', 'running')
                        LIMIT 1
                        """,
                        (task_id, job_id),
                    ).fetchone()
                    if other_active is None:
                        conn.execute(
                            """
                            UPDATE tasks SET check_status = 'cancelled', updated_at = ?
                            WHERE id = ? AND check_status = 'pending'
                              AND (? IS NULL OR proof_epoch = ?)
                            """,
                            (now, task_id, job_ep, job_ep),
                        )
                return {"finalized": False, "reason": f"job_status_{jrow['status']}"}

            final_job_status = "cancelled" if verify_status == "cancelled" else "completed"
            cur = conn.execute(
                """
                UPDATE dispatch_jobs
                SET status = ?,
                    result_summary = ?,
                    verify_status = ?,
                    verify_exit_code = ?,
                    verify_output = ?,
                    tests_touched = ?,
                    verify_sha = COALESCE(?, verify_sha),
                    changed_files_json = ?,
                    error_code = ?,
                    error_message = ?,
                    finished_at = ?,
                    updated_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (
                    final_job_status,
                    result_summary,
                    verify_status,
                    verify_exit_code,
                    verify_output,
                    1 if tests_touched else 0,
                    verify_sha,
                    json.dumps(touched_files[:100]),
                    error_code,
                    error_message,
                    now,
                    now,
                    job_id,
                ),
            )
            if cur.rowcount != 1:
                return {"finalized": False, "reason": "concurrent_status_change"}

            if not task_id or jrow["task_id"] != task_id:
                return {"finalized": True, "task_completed": False}

            trow = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                (task_id, ws.workspace_id),
            ).fetchone()
            if trow is None:
                return {"finalized": True, "task_completed": False}

            # Reject stale verification if task was reopened/edited or already closed/cancelled/blocked
            job_epoch = jrow["task_proof_epoch"]
            task_epoch = int(trow["proof_epoch"] or 1)
            if job_epoch is not None and int(job_epoch) != task_epoch:
                # Never overwrite a newer epoch's pending check!
                return {"finalized": True, "task_completed": False, "reason": "stale_proof_epoch"}

            if trow["status"] in {"completed", "cancelled", "blocked"}:
                other_active = conn.execute(
                    """
                    SELECT 1 FROM dispatch_jobs
                    WHERE task_id = ? AND job_type = 'workspace_verify'
                      AND id != ? AND status IN ('queued', 'running')
                    LIMIT 1
                    """,
                    (task_id, job_id),
                ).fetchone()
                if other_active is None:
                    conn.execute(
                        "UPDATE tasks SET check_status = NULL, updated_at = ? WHERE id = ? AND check_status = 'pending'",
                        (now, task_id),
                    )
                return {"finalized": True, "task_completed": False, "reason": f"task_status_{trow['status']}"}

            if verify_status == "passed" and verify_sha:
                conn.execute(
                    """
                    UPDATE tasks
                    SET verified_sha = ?,
                        check_status = 'passed',
                        check_command = ?,
                        check_exit_code = ?,
                        check_evidence_id = ?,
                        check_tests_touched = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        verify_sha,
                        verify_command,
                        verify_exit_code,
                        check_evidence_id,
                        1 if tests_touched else 0,
                        now,
                        task_id,
                    ),
                )
                refreshed = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                contradictions = self._collect_task_contradictions(
                    conn, ws, refreshed, ignore_stale_check_failure=True
                )
                if not contradictions:
                    proof = self._collect_task_proof(conn, ws, refreshed, requested_by)
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status = 'completed',
                            resolution_summary = ?,
                            blocked_reason = NULL,
                            assurance_level = 'verified',
                            peer_verdict = ?,
                            peer_reviewer = ?,
                            peer_review_id = ?,
                            completed_at = ?,
                            completed_by = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            resolution_summary or refreshed["resolution_summary"] or "",
                            proof["peer_verdict"],
                            proof["peer_reviewer"],
                            proof["peer_review_id"],
                            now,
                            requested_by,
                            now,
                            task_id,
                        ),
                    )
                    self._record_task_event(
                        conn,
                        task_id,
                        ws.workspace_id,
                        "worker",
                        "completed",
                        {
                            "requested_by": requested_by,
                            "assurance_level": "verified",
                            "verified_sha": verify_sha,
                            "check_status": verify_status,
                            "check_command": verify_command,
                            "check_exit_code": verify_exit_code,
                            "check_evidence_id": check_evidence_id,
                            "tests_touched": tests_touched,
                            "job_id": job_id,
                            "resolution_summary": resolution_summary,
                        },
                    )
                    return {"finalized": True, "task_completed": True}
                self._record_task_event(
                    conn,
                    task_id,
                    ws.workspace_id,
                    "worker",
                    "verification_passed_but_blocked",
                    {
                        "job_id": job_id,
                        "verified_sha": verify_sha,
                        "contradictions": contradictions,
                    },
                )
                return {"finalized": True, "task_completed": False, "contradictions": contradictions}

            # Verification failed, cancelled, superseded, or errored: NEVER set verified_sha or complete!
            conn.execute(
                """
                UPDATE tasks
                SET check_status = ?,
                    check_command = ?,
                    check_exit_code = ?,
                    check_evidence_id = ?,
                    check_tests_touched = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    verify_status,
                    verify_command,
                    verify_exit_code,
                    check_evidence_id,
                    1 if tests_touched else 0,
                    now,
                    task_id,
                ),
            )
            self._record_task_event(
                conn,
                task_id,
                ws.workspace_id,
                "worker",
                "verification_failed",
                {
                    "job_id": job_id,
                    "requested_sha": verify_sha,
                    "check_status": verify_status,
                    "check_command": verify_command,
                    "check_exit_code": verify_exit_code,
                    "check_evidence_id": check_evidence_id,
                    "tests_touched": tests_touched,
                    "error_message": error_message,
                },
            )
            return {"finalized": True, "task_completed": False}

        return self._run_durable_write(_tx)

    def complete_task(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        task_id: str,
        resolution_summary: str = "",
        verify: bool = False,
        wait_seconds: float = 60.0,
        force: bool = False,
    ) -> TaskRecord:
        cfg = self.reload_config()
        is_admin = cfg.is_human_admin(actor)
        if force and not is_admin:
            raise SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                "Only the human administrator can force-complete a task with active contradictions.",
                {"actor": actor, "task_id": task_id},
            )

        if verify:
            if os.environ.get("SIFT_AUTOMATED_DISPATCH") == "1" or os.environ.get("SIFT_NO_RECURSIVE_DELEGATION") == "1":
                raise SiftError(
                    ErrorCode.DISPATCH_POLICY_ERROR,
                    "Automated dispatch subprocesses cannot enqueue workspace_verify jobs.",
                    {"task_id": task_id},
                )
            verify_cmd = self.resolve_workspace_verify_command(ws)
            if not verify_cmd:
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    (
                        "No trusted workspace verify command is configured. Ask the human admin to run "
                        "`sift workspace set-verify-command \"<cmd>\"` or call complete_task(verify=False) "
                        "to close as claimed."
                    ),
                    {"task_id": task_id},
                )
            if not cfg.worker.enabled:
                raise SiftError(
                    ErrorCode.DISPATCH_DISABLED,
                    "Background dispatch worker is disabled; enable it via `sift worker enable` or call complete_task(verify=False) to close as claimed.",
                    {"task_id": task_id},
                )
            if not self._is_workspace_allowlisted_for_worker(ws.workspace_path, cfg):
                raise SiftError(
                    ErrorCode.DISPATCH_POLICY_ERROR,
                    f"Workspace '{ws.workspace_path}' is not in worker allowlists.",
                    {"workspace": str(ws.workspace_path)},
                )
            _, head_sha = detect_clean_git_head(ws.workspace_path)

            def _enqueue_verify(conn: sqlite3.Connection) -> str:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                    (task_id, ws.workspace_id),
                ).fetchone()
                if row is None:
                    raise SiftError(ErrorCode.NOT_FOUND, f"Task '{task_id}' not found.")
                if row["status"] in {"completed", "cancelled"}:
                    raise SiftError(
                        ErrorCode.VALIDATION_ERROR,
                        f"Task '{task_id}' is already '{row['status']}'. Call reopen_task before re-verifying.",
                        {"task_id": task_id, "status": row["status"]},
                    )
                # Enforce hourly rate limit consistently with dispatch_agent
                hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
                recent_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM dispatch_jobs WHERE workspace_id = ? AND created_at >= ?",
                        (ws.workspace_id, hour_ago),
                    ).fetchone()[0]
                )
                if recent_count >= cfg.worker.max_invocations_per_project_per_hour:
                    raise SiftError(
                        ErrorCode.RATE_LIMIT_ERROR,
                        f"Project dispatch rate limit exceeded ({cfg.worker.max_invocations_per_project_per_hour}/hour).",
                        {"recent_count": recent_count},
                    )
                if not force:
                    contradictions = self._collect_task_contradictions(
                        conn, ws, row, ignore_stale_check_failure=True
                    )
                    if contradictions:
                        raise SiftError(
                            ErrorCode.CONFLICT,
                            f"Cannot verify/complete task '{task_id}' while {len(contradictions)} contradiction(s) remain unresolved.",
                            {"task_id": task_id, "contradictions": contradictions},
                        )
                now = utc_now_iso()
                jid = _new_id("job")
                prompt_text = (resolution_summary or f"Verify task {task_id} at {head_sha}").strip()
                task_epoch = int(row["proof_epoch"] or 1)
                conn.execute(
                    """
                    INSERT INTO dispatch_jobs (
                        id, workspace_id, workspace_path, requested_by, target_agent,
                        job_type, status, task_id, root_request_id, delegation_depth,
                        discussion_round, prompt, base_ref, base_sha,
                        verify_command, verify_sha, verify_command_trusted,
                        task_proof_epoch, machine_label, created_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, 'worker',
                        'workspace_verify', 'queued', ?, ?, 0,
                        1, ?, 'HEAD', ?,
                        ?, ?, 1,
                        ?, ?, ?, ?
                    )
                    """,
                    (
                        jid,
                        ws.workspace_id,
                        str(ws.workspace_path),
                        actor,
                        task_id,
                        task_id,
                        prompt_text,
                        head_sha,
                        verify_cmd,
                        head_sha,
                        task_epoch,
                        cfg.sync.machine_label,
                        now,
                        now,
                    ),
                )
                # Do NOT set tasks.verified_sha until verification actually passes!
                conn.execute(
                    """
                    UPDATE tasks
                    SET check_status = 'pending',
                        check_command = ?,
                        resolution_summary = CASE WHEN ? != '' THEN ? ELSE resolution_summary END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (verify_cmd, resolution_summary, resolution_summary, now, task_id),
                )
                self._record_task_event(
                    conn,
                    task_id,
                    ws.workspace_id,
                    actor,
                    "verification_requested",
                    {"job_id": jid, "verify_command": verify_cmd, "requested_sha": head_sha, "proof_epoch": task_epoch},
                )
                return jid

            job_id = self._run_durable_write(_enqueue_verify)
            clamped_wait = max(0.0, min(float(wait_seconds or 0.0), 120.0))
            if clamped_wait > 0:
                job = self.get_dispatch_job(ws, job_id, wait_seconds=clamped_wait)
                if job.status in TERMINAL_JOB_STATUSES and job.verify_status != "passed":
                    raise SiftError(
                        ErrorCode.CONFLICT,
                        (
                            f"Verification {job.verify_status or job.status} "
                            f"(exit_code={job.verify_exit_code}); task '{task_id}' was NOT marked completed."
                        ),
                        {
                            "task_id": task_id,
                            "job_id": job.id,
                            "verify_status": job.verify_status,
                            "verify_exit_code": job.verify_exit_code,
                            "verify_output": (job.verify_output or "")[:2000],
                            "error_message": job.error_message,
                        },
                    )
            with self.db.read_connection() as conn:
                trow = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                return self._row_to_task(trow)

        def _tx(conn: sqlite3.Connection) -> TaskRecord:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                (task_id, ws.workspace_id),
            ).fetchone()
            if row is None:
                raise SiftError(ErrorCode.NOT_FOUND, f"Task '{task_id}' not found.")
            if row["status"] in {"completed", "cancelled"}:
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    f"Task '{task_id}' is already '{row['status']}'. Call reopen_task first before completing again.",
                    {"task_id": task_id, "status": row["status"]},
                )
            contradictions = self._collect_task_contradictions(conn, ws, row)
            if contradictions and not force:
                raise SiftError(
                    ErrorCode.CONFLICT,
                    f"Cannot complete task '{task_id}' while {len(contradictions)} contradiction(s) remain unresolved.",
                    {"task_id": task_id, "contradictions": contradictions},
                )

            proof = self._collect_task_proof(conn, ws, row, actor)
            # Only grant 'verified' on verify=False if trusted proof matches the current clean Git HEAD!
            verified_matches_head = False
            if proof["check_status"] == "passed" and proof["check_trusted"] and proof["verified_sha"]:
                try:
                    _, clean_head = detect_clean_git_head(ws.workspace_path)
                    verified_matches_head = clean_head == proof["verified_sha"]
                except SiftError:
                    verified_matches_head = False

            assurance_level = "verified" if verified_matches_head else "claimed"
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE tasks
                SET status = 'completed',
                    resolution_summary = ?,
                    blocked_reason = NULL,
                    assurance_level = ?,
                    verified_sha = ?,
                    check_status = ?,
                    check_command = ?,
                    check_exit_code = ?,
                    check_evidence_id = ?,
                    check_tests_touched = ?,
                    peer_verdict = ?,
                    peer_reviewer = ?,
                    peer_review_id = ?,
                    completed_at = ?,
                    completed_by = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    resolution_summary,
                    assurance_level,
                    proof["verified_sha"] if verified_matches_head else None,
                    proof["check_status"] if verified_matches_head else None,
                    proof["check_command"] if verified_matches_head else None,
                    proof["check_exit_code"] if verified_matches_head else None,
                    proof["check_evidence_id"] if verified_matches_head else None,
                    1 if (verified_matches_head and proof["check_tests_touched"]) else 0,
                    proof["peer_verdict"],
                    proof["peer_reviewer"],
                    proof["peer_review_id"],
                    now,
                    actor,
                    now,
                    task_id,
                ),
            )
            self._record_task_event(
                conn,
                task_id,
                ws.workspace_id,
                actor,
                "completed",
                {
                    "resolution_summary": resolution_summary,
                    "assurance_level": assurance_level,
                    "verified_sha": proof["verified_sha"] if verified_matches_head else None,
                    "check_status": proof["check_status"] if verified_matches_head else None,
                    "peer_verdict": proof["peer_verdict"],
                    "forced": force,
                    "overridden_contradictions": contradictions if force else [],
                },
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
            if row["status"] in {"completed", "cancelled"}:
                raise SiftError(
                    ErrorCode.VALIDATION_ERROR,
                    f"Cannot block task '{task_id}' while status is '{row['status']}'; call reopen_task first.",
                    {"task_id": task_id, "status": row["status"]},
                )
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
            next_epoch = int(row["proof_epoch"] or 1) + 1
            conn.execute(
                """
                UPDATE tasks
                SET status = 'reopened',
                    owner = ?,
                    blocked_reason = NULL,
                    proof_epoch = ?,
                    assurance_level = 'none',
                    verified_sha = NULL,
                    check_status = NULL,
                    check_command = NULL,
                    check_exit_code = NULL,
                    check_evidence_id = NULL,
                    check_tests_touched = 0,
                    peer_verdict = NULL,
                    peer_reviewer = NULL,
                    peer_review_id = NULL,
                    completed_at = NULL,
                    completed_by = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_owner, next_epoch, now, task_id),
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
        keys = set(row.keys())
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
            proof_epoch=int(row["proof_epoch"] or 1) if "proof_epoch" in keys else 1,
            assurance_level=row["assurance_level"] if "assurance_level" in keys else "none",
            verified_sha=row["verified_sha"] if "verified_sha" in keys else None,
            check_status=row["check_status"] if "check_status" in keys else None,
            check_command=row["check_command"] if "check_command" in keys else None,
            check_exit_code=row["check_exit_code"] if "check_exit_code" in keys else None,
            check_evidence_id=row["check_evidence_id"] if "check_evidence_id" in keys else None,
            check_tests_touched=bool(row["check_tests_touched"]) if "check_tests_touched" in keys else False,
            peer_verdict=row["peer_verdict"] if "peer_verdict" in keys else None,
            peer_reviewer=row["peer_reviewer"] if "peer_reviewer" in keys else None,
            peer_review_id=row["peer_review_id"] if "peer_review_id" in keys else None,
            completed_at=row["completed_at"] if "completed_at" in keys else None,
            completed_by=row["completed_by"] if "completed_by" in keys else None,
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
        task_id: str | None = None,
    ) -> dict[str, Any]:
        clean_reviewers = sorted({r.strip() for r in reviewers if r and r.strip()})
        if not clean_reviewers:
            raise SiftError(ErrorCode.VALIDATION_ERROR, "At least one reviewer is required.")

        # Extract typed task_id either from explicit parameter or from references[{kind: 'task', value: 'tsk_...'}]
        resolved_task_id = task_id.strip() if isinstance(task_id, str) and task_id.strip() else None
        if resolved_task_id is None and references:
            for ref in references:
                if isinstance(ref, dict) and str(ref.get("kind", "")).strip().lower() == "task":
                    val = str(ref.get("value", "")).strip()
                    if val:
                        resolved_task_id = val
                        break

        def _tx(conn: sqlite3.Connection) -> ReviewRequestRecord:
            self.ensure_workspace(conn, ws)
            tid = self._ensure_thread(conn, ws, thread_id, f"Review: {title}", actor)
            rid = _new_id("rev")
            now = utc_now_iso()
            vis = "sealed" if independent else "visible"
            rev_task_epoch: int | None = None
            if resolved_task_id:
                t_ep = conn.execute(
                    "SELECT proof_epoch FROM tasks WHERE id = ? AND workspace_id = ?",
                    (resolved_task_id, ws.workspace_id),
                ).fetchone()
                if t_ep is not None:
                    rev_task_epoch = int(t_ep["proof_epoch"] or 1)
            conn.execute(
                """
                INSERT INTO review_requests (
                    id, workspace_id, thread_id, requested_by, title, problem_statement,
                    reviewers_json, independent, visibility_state, reveal_deadline,
                    status, task_id, task_proof_epoch, references_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)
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
                    resolved_task_id,
                    rev_task_epoch,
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
            is_admin = self.reload_config().is_human_admin(actor)
            if not is_admin and actor != row["raised_by"]:
                raise SiftError(
                    ErrorCode.AUTHORIZATION_ERROR,
                    (
                        f"Only the objector ('{row['raised_by']}') or the human administrator can resolve "
                        f"objection '{objection_id}'. Use respond_to_objection to submit counter-evidence."
                    ),
                    {
                        "objection_id": objection_id,
                        "raised_by": row["raised_by"],
                        "actor": actor,
                    },
                )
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

    @staticmethod
    def _normalize_worktree_key(ws: ResolvedWorkspace, worktree_path: str | None = None) -> str:
        target = (
            Path(worktree_path).expanduser()
            if worktree_path is not None and worktree_path.strip()
            else ws.workspace_path
        )
        return os.path.normcase(str(target.resolve())).replace("\\", "/")

    def acquire_file_lease(
        self,
        ws: ResolvedWorkspace,
        owner: str,
        file_path: str,
        ttl_seconds: int = 300,
        purpose: str = "",
        session_id: str | None = None,
        worktree_path: str | None = None,
    ) -> FileLeaseRecord:
        norm_path = normalize_relative_path(file_path)
        wt_key = self._normalize_worktree_key(ws, worktree_path)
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
                WHERE workspace_id = ? AND worktree_key = ? AND file_path = ? AND status = 'active'
                """,
                (ws.workspace_id, wt_key, norm_path),
            ).fetchone()
            if existing is not None:
                if existing["owner"] == owner:
                    existing_sid = existing["session_id"]
                    if existing_sid is not None and existing_sid != session_id:
                        raise SiftError(
                            ErrorCode.LEASE_CONFLICT,
                            f"File '{norm_path}' in this worktree is currently leased by another '{owner}' session ('{existing_sid}') until {existing['expires_at']}.",
                            {
                                "file_path": norm_path,
                                "worktree_key": wt_key,
                                "current_owner": existing["owner"],
                                "current_session_id": existing_sid,
                                "expires_at": existing["expires_at"],
                                "lease_id": existing["id"],
                            },
                        )
                    conn.execute(
                        """
                        UPDATE file_leases
                        SET expires_at = ?, purpose = ?, session_id = COALESCE(session_id, ?)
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
                        "worktree_key": wt_key,
                        "current_owner": existing["owner"],
                        "current_session_id": existing["session_id"],
                        "expires_at": existing["expires_at"],
                        "lease_id": existing["id"],
                    },
                )

            lid = _new_id("lse")
            try:
                conn.execute(
                    """
                    INSERT INTO file_leases (
                        id, workspace_id, worktree_key, file_path, owner, session_id,
                        purpose, status, acquired_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (lid, ws.workspace_id, wt_key, norm_path, owner, session_id, purpose, now, expires_at),
                )
            except sqlite3.IntegrityError as exc:
                raise SiftError(
                    ErrorCode.LEASE_CONFLICT,
                    f"Concurrent lease acquisition conflict for '{norm_path}'.",
                    {"file_path": norm_path, "worktree_key": wt_key},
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
        session_id: str | None = None,
        worktree_path: str | None = None,
    ) -> FileLeaseRecord:
        norm_path = normalize_relative_path(file_path)
        wt_key = self._normalize_worktree_key(ws, worktree_path)
        if ttl_seconds < 1 or ttl_seconds > 86400:
            raise SiftError(ErrorCode.VALIDATION_ERROR, "ttl_seconds must be between 1 and 86400.")

        def _tx(conn: sqlite3.Connection) -> FileLeaseRecord:
            self._expire_stale_leases(conn, ws.workspace_id)
            row = conn.execute(
                """
                SELECT * FROM file_leases
                WHERE workspace_id = ? AND worktree_key = ? AND file_path = ? AND status = 'active'
                """,
                (ws.workspace_id, wt_key, norm_path),
            ).fetchone()
            if row is None:
                raise SiftError(
                    ErrorCode.NOT_FOUND, f"No active lease found for '{norm_path}' in this worktree."
                )
            if not self.reload_config().is_human_admin(owner):
                if row["owner"] != owner:
                    raise SiftError(
                        ErrorCode.AUTHORIZATION_ERROR,
                        f"Lease for '{norm_path}' is owned by '{row['owner']}', not '{owner}'.",
                    )
                if row["session_id"] is not None and row["session_id"] != session_id:
                    raise SiftError(
                        ErrorCode.AUTHORIZATION_ERROR,
                        f"Lease for '{norm_path}' is owned by session '{row['session_id']}', not this session.",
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
        session_id: str | None = None,
        worktree_path: str | None = None,
    ) -> dict[str, Any]:
        norm_path = normalize_relative_path(file_path)
        wt_key = self._normalize_worktree_key(ws, worktree_path)

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            self._expire_stale_leases(conn, ws.workspace_id)
            row = conn.execute(
                """
                SELECT * FROM file_leases
                WHERE workspace_id = ? AND worktree_key = ? AND file_path = ? AND status = 'active'
                """,
                (ws.workspace_id, wt_key, norm_path),
            ).fetchone()
            if row is None:
                return {"released": False, "file_path": norm_path, "worktree_key": wt_key, "reason": "no_active_lease"}
            if not self.reload_config().is_human_admin(owner):
                if row["owner"] != owner:
                    raise SiftError(
                        ErrorCode.AUTHORIZATION_ERROR,
                        f"Cannot release lease owned by '{row['owner']}'.",
                    )
                if row["session_id"] is not None and row["session_id"] != session_id:
                    raise SiftError(
                        ErrorCode.AUTHORIZATION_ERROR,
                        f"Cannot release lease owned by session '{row['session_id']}'.",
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
            worktree_key=row["worktree_key"] if "worktree_key" in row.keys() else "",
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
        verified_by_worker: bool = False,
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
                      AND verified_by_worker = ?
                      AND COALESCE(task_id, '') = COALESCE(?, '')
                      AND COALESCE(thread_id, '') = COALESCE(?, '')
                      AND COALESCE(review_request_id, '') = COALESCE(?, '')
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (
                        ws.workspace_id,
                        digest_hex,
                        1 if verified_by_worker else 0,
                        task_id,
                        thread_id,
                        review_request_id,
                    ),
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
                    review_request_id, task_id, verified_by_worker, created_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?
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
                    1 if verified_by_worker else 0,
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
            verified_by_worker=bool(row["verified_by_worker"]) if "verified_by_worker" in row.keys() else False,
            created_at=row["created_at"],
        )

    # ---- Structured Handoffs & One-Call Briefing ----

    def create_handoff(
        self,
        ws: ResolvedWorkspace,
        actor: str,
        title: str,
        summary: str,
        needs_human: str | None = None,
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
        clean_needs_human = (needs_human.strip() or None) if needs_human is not None else None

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
        branch_key = resolved_branch or ""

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
                          AND COALESCE(git_branch, '') = ?
                        """,
                        (ws.workspace_id, branch_key),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE handoffs
                        SET status = 'superseded'
                        WHERE workspace_id = ? AND status = 'open'
                          AND target_agent = ?
                          AND COALESCE(git_branch, '') = ?
                        """,
                        (ws.workspace_id, norm_target, branch_key),
                    )

            hid = _new_id("ho")
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO handoffs (
                    id, workspace_id, created_by, target_agent, source_os, machine_label,
                    title, summary, needs_human, git_branch, git_commit_sha,
                    files_touched_json, tests_run_json, blockers_json, next_steps_json,
                    recommended_model, recommended_effort, task_ids_json, thread_id,
                    status, created_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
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
                    clean_needs_human,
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
            needs_line = f"- **Needs from human:** {rec.needs_human}\n" if rec.needs_human else ""
            body = (
                f"{rec.summary}\n"
                f"{needs_line}"
                f"- Handoff `{rec.id}` from `{actor}` ({rec.machine_label or rec.source_os}) on `{rec.git_branch or 'n/a'}` @ `{(rec.git_commit_sha or '')[:12] or 'n/a'}`\n"
                + (f"- Next steps:\n{steps_txt}\n" if steps_txt else "")
                + f"Call `get_latest_handoff(handoff_id='{rec.id}', mark_picked_up=True)` or `get_briefing` to pick up full details."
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
        handoff_id: str | None = None,
        git_branch: str | None = None,
        include_picked_up: bool = False,
        mark_picked_up: bool = False,
    ) -> HandoffRecord | None:
        effective_target = (target_agent or actor).strip()
        if handoff_id is not None and handoff_id.strip():
            exact_id = handoff_id.strip()

            def _find_exact(conn: sqlite3.Connection) -> sqlite3.Row | None:
                return conn.execute(
                    "SELECT * FROM handoffs WHERE workspace_id = ? AND id = ?",
                    (ws.workspace_id, exact_id),
                ).fetchone()

            if not mark_picked_up:
                with self.db.read_connection() as conn:
                    row = _find_exact(conn)
                return self._row_to_handoff(row) if row is not None else None

            def _tx_exact(conn: sqlite3.Connection) -> HandoffRecord | None:
                row = _find_exact(conn)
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

            return self._run_durable_write(_tx_exact)

        branch_hint = (git_branch or "").strip() or (detect_git_head_info(ws.workspace_path)[0] or "")

        def _find(conn: sqlite3.Connection) -> sqlite3.Row | None:
            status_clause = (
                "status IN ('open', 'picked_up')" if include_picked_up else "status = 'open'"
            )
            # Prefer exact target + current branch, then exact target, then broadcast + branch, then broadcast
            row = conn.execute(
                f"""
                SELECT * FROM handoffs
                WHERE workspace_id = ? AND {status_clause}
                  AND (target_agent = ? OR target_agent IS NULL OR target_agent = 'any')
                ORDER BY
                    CASE
                        WHEN target_agent = ? AND COALESCE(git_branch, '') = ? THEN 0
                        WHEN target_agent = ? THEN 1
                        WHEN COALESCE(git_branch, '') = ? THEN 2
                        ELSE 3
                    END ASC,
                    created_at DESC
                LIMIT 1
                """,
                (
                    ws.workspace_id,
                    effective_target,
                    effective_target,
                    branch_hint,
                    effective_target,
                    branch_hint,
                ),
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
            needs_human=row["needs_human"] if "needs_human" in row.keys() else None,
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

    @staticmethod
    def _resolve_canonical_docs(ws: ResolvedWorkspace) -> dict[str, Any]:
        """Read optional `.coop.toml` via stdlib `tomllib` to expose canonical vault doc paths in `get_briefing`."""
        manifest_path = ws.workspace_path / ".coop.toml"
        vault_rel = "planning"
        home_rel = "Home.md"
        roadmap_rel = "Roadmap.md"
        dec_idx_rel = "Decisions.md"
        dec_dir_rel = "decisions"
        open_q_rel = "Open-Questions.md"
        sift_cfg: bool | None = None
        strict_layout = False
        present = False

        if manifest_path.is_file():
            present = True
            try:
                import tomllib

                data = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    if isinstance(data.get("vault"), str) and data["vault"].strip():
                        vault_rel = data["vault"].strip().replace("\\", "/").rstrip("/")
                    if isinstance(data.get("sift"), bool):
                        sift_cfg = data["sift"]
                    if isinstance(data.get("strict_layout"), bool):
                        strict_layout = data["strict_layout"]
                    paths_raw = data.get("paths")
                    if isinstance(paths_raw, dict):
                        if isinstance(paths_raw.get("home"), str) and paths_raw["home"].strip():
                            home_rel = paths_raw["home"].strip().replace("\\", "/").lstrip("./")
                        if isinstance(paths_raw.get("roadmap"), str) and paths_raw["roadmap"].strip():
                            roadmap_rel = paths_raw["roadmap"].strip().replace("\\", "/").lstrip("./")
                        if isinstance(paths_raw.get("decisions_index"), str) and paths_raw["decisions_index"].strip():
                            dec_idx_rel = paths_raw["decisions_index"].strip().replace("\\", "/").lstrip("./")
                        if isinstance(paths_raw.get("decisions"), str) and paths_raw["decisions"].strip():
                            dec_dir_rel = paths_raw["decisions"].strip().replace("\\", "/").rstrip("/")
                        if isinstance(paths_raw.get("open_questions"), str) and paths_raw["open_questions"].strip():
                            open_q_rel = paths_raw["open_questions"].strip().replace("\\", "/").lstrip("./")
            except Exception:
                present = False

        def _entry(rel_in_vault: str) -> dict[str, Any]:
            full_rel = f"{vault_rel}/{rel_in_vault}"
            target = ws.workspace_path / full_rel
            return {"path": full_rel, "exists": target.exists()}

        return {
            "manifest_present": present,
            "vault": vault_rel,
            "sift": sift_cfg,
            "strict_layout": strict_layout,
            "home": _entry(home_rel),
            "roadmap": _entry(roadmap_rel),
            "decisions_index": _entry(dec_idx_rel),
            "decisions_dir": _entry(dec_dir_rel),
            "open_questions": _entry(open_q_rel),
        }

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
        current_branch, current_head_sha = detect_git_head_info(ws.workspace_path)
        latest_handoff = self.get_latest_handoff(
            ws,
            actor=agent_id,
            target_agent=agent_id,
            git_branch=current_branch,
            include_picked_up=False,
            mark_picked_up=False,
        )
        active_agents = self.list_active_agents(ws)["sessions"]
        leases = self.list_file_leases(ws, active_only=True)["leases"]

        # Unacknowledged inbox messages (honoring sealed-review visibility)
        with self.db.read_connection() as conn:
            open_handoffs_total = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM handoffs
                    WHERE workspace_id = ? AND status = 'open'
                      AND (target_agent = ? OR target_agent IS NULL OR target_agent = 'any')
                    """,
                    (ws.workspace_id, agent_id),
                ).fetchone()[0]
            )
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

            unack_total = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*)
                    FROM messages m
                    JOIN message_recipients mr ON mr.message_id = m.id
                    WHERE {' AND '.join(msg_clauses)}
                    """,
                    msg_params,
                ).fetchone()[0]
            )

            my_task_rows = conn.execute(
                """
                SELECT id, title, status, priority, owner, temporal_bucket,
                       has_contradiction, check_status, peer_verdict, updated_at
                FROM v_task_temporal
                WHERE workspace_id = ? AND owner = ? AND status NOT IN ('completed', 'cancelled')
                ORDER BY CASE temporal_bucket WHEN 'needs' THEN 0 WHEN 'live' THEN 1 ELSE 2 END, updated_at DESC
                LIMIT ?
                """,
                (ws.workspace_id, agent_id, max_tasks),
            ).fetchall()
            my_tasks_total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE workspace_id = ? AND owner = ? AND status NOT IN ('completed', 'cancelled')",
                    (ws.workspace_id, agent_id),
                ).fetchone()[0]
            )

            other_task_rows = conn.execute(
                """
                SELECT id, title, status, priority, owner, temporal_bucket,
                       has_contradiction, check_status, peer_verdict, updated_at
                FROM v_task_temporal
                WHERE workspace_id = ? AND owner IS NOT NULL AND owner != '' AND owner != ?
                  AND status NOT IN ('completed', 'cancelled')
                ORDER BY CASE temporal_bucket WHEN 'needs' THEN 0 WHEN 'live' THEN 1 ELSE 2 END, updated_at DESC
                LIMIT ?
                """,
                (ws.workspace_id, agent_id, max_tasks),
            ).fetchall()
            other_tasks_total = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM tasks
                    WHERE workspace_id = ? AND owner IS NOT NULL AND owner != '' AND owner != ?
                      AND status NOT IN ('completed', 'cancelled')
                    """,
                    (ws.workspace_id, agent_id),
                ).fetchone()[0]
            )

            open_task_rows = conn.execute(
                """
                SELECT id, title, status, priority, owner, temporal_bucket, updated_at
                FROM v_task_temporal
                WHERE workspace_id = ? AND (owner IS NULL OR owner = '') AND status IN ('open', 'reopened')
                ORDER BY CASE status WHEN 'reopened' THEN 0 ELSE 1 END, updated_at DESC
                LIMIT ?
                """,
                (ws.workspace_id, max_tasks),
            ).fetchall()
            open_tasks_total = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM tasks
                    WHERE workspace_id = ? AND (owner IS NULL OR owner = '') AND status IN ('open', 'reopened')
                    """,
                    (ws.workspace_id,),
                ).fetchone()[0]
            )

            recent_done_rows = conn.execute(
                """
                SELECT id, title, status, owner, assurance_level, verified_sha,
                       check_status, check_command, check_exit_code, check_tests_touched,
                       peer_verdict, peer_reviewer, has_contradiction, resolution_summary,
                       completed_at, completed_by, updated_at
                FROM v_task_temporal
                WHERE workspace_id = ? AND status = 'completed'
                ORDER BY COALESCE(completed_at, updated_at) DESC
                LIMIT ?
                """,
                (ws.workspace_id, max_tasks),
            ).fetchall()
            completed_tasks_total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE workspace_id = ? AND status = 'completed'",
                    (ws.workspace_id,),
                ).fetchone()[0]
            )
            contradicted_completed_total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM v_task_temporal WHERE workspace_id = ? AND status = 'completed' AND has_contradiction = 1",
                    (ws.workspace_id,),
                ).fetchone()[0]
            )

            stale_task_rows = conn.execute(
                """
                SELECT id, title, status, priority, owner, hours_behind_workspace, updated_at
                FROM v_task_temporal
                WHERE workspace_id = ? AND temporal_bucket = 'stale'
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
            dec_total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM decisions WHERE workspace_id = ? AND status = 'approved'",
                    (ws.workspace_id,),
                ).fetchone()[0]
            )

            job_rows = conn.execute(
                """
                SELECT id, requested_by, target_agent, job_type, status, model, effort,
                       worktree_branch, worktree_status, verify_status, verify_exit_code,
                       tests_touched, verify_sha, error_code,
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
            ready_edit_total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM dispatch_jobs WHERE workspace_id = ? AND worktree_status = 'ready_for_review'",
                    (ws.workspace_id,),
                ).fetchone()[0]
            )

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

            wa_row = conn.execute(
                "SELECT last_substantive_at, stale_after_hours, verify_command FROM v_workspace_activity WHERE workspace_id = ?",
                (ws.workspace_id,),
            ).fetchone()
            task_bucket_rows = conn.execute(
                "SELECT temporal_bucket, COUNT(*) AS c FROM v_task_temporal WHERE workspace_id = ? GROUP BY temporal_bucket",
                (ws.workspace_id,),
            ).fetchall()
            thread_bucket_rows = conn.execute(
                "SELECT temporal_bucket, COUNT(*) AS c FROM v_thread_temporal WHERE workspace_id = ? GROUP BY temporal_bucket",
                (ws.workspace_id,),
            ).fetchall()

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
        other_agents_tasks = [dict(r) for r in other_task_rows]
        open_tasks = [dict(r) for r in open_task_rows]
        stale_tasks = [
            {
                **dict(r),
                "hours_behind_workspace": round(float(r["hours_behind_workspace"] or 0.0), 1),
            }
            for r in stale_task_rows
        ]

        # Check HEAD ancestry for recently completed tasks with a verified_sha (cached per unique SHA)
        ancestry_cache: dict[str, bool | None] = {}
        recently_completed_tasks: list[dict[str, Any]] = []
        for r in recent_done_rows:
            item = dict(r)
            item["check_tests_touched"] = bool(item.get("check_tests_touched"))
            vsha = item.get("verified_sha")
            if vsha:
                if vsha not in ancestry_cache:
                    ancestry_cache[vsha] = is_commit_ancestor(ws.workspace_path, vsha)
                item["in_current_head"] = ancestry_cache[vsha]
            else:
                item["in_current_head"] = None
            recently_completed_tasks.append(item)

        approved_decisions = [dict(r) for r in dec_rows]
        notable_jobs = [dict(r) for r in job_rows]

        task_buckets = {"live": 0, "needs": 0, "done": 0, "stale": 0}
        for br in task_bucket_rows:
            if br["temporal_bucket"] in task_buckets:
                task_buckets[br["temporal_bucket"]] = int(br["c"])
        thread_buckets = {"live": 0, "needs": 0, "done": 0, "stale": 0}
        for br in thread_bucket_rows:
            if br["temporal_bucket"] in thread_buckets:
                thread_buckets[br["temporal_bucket"]] = int(br["c"])

        effective_verify_cmd = self.resolve_workspace_verify_command(ws)
        workspace_pulse = {
            "last_substantive_at": wa_row["last_substantive_at"] if wa_row is not None else None,
            "stale_after_hours": int(wa_row["stale_after_hours"]) if wa_row is not None else 72,
            "verify_command": effective_verify_cmd,
            "current_head_sha": current_head_sha,
            "tasks": task_buckets,
            "threads": thread_buckets,
        }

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
            "workspace_pulse": workspace_pulse,
            "canonical_docs": self._resolve_canonical_docs(ws),
            "latest_handoff": latest_handoff,
            "unacknowledged_messages": unack_messages,
            "my_tasks": my_tasks,
            "other_agents_tasks": other_agents_tasks,
            "open_unclaimed_tasks": open_tasks,
            "recently_completed_tasks": recently_completed_tasks,
            "stale_tasks": stale_tasks,
            "approved_decisions": approved_decisions,
            "pending_reviews": pending_reviews,
            "active_file_leases": [
                {
                    "file_path": le.file_path,
                    "worktree_key": le.worktree_key,
                    "owner": le.owner,
                    "session_id": le.session_id,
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
                "unacknowledged_messages": unack_total,
                "my_tasks": my_tasks_total,
                "other_agents_tasks": other_tasks_total,
                "open_unclaimed_tasks": open_tasks_total,
                "recently_completed_tasks": completed_tasks_total,
                "contradicted_completed_tasks": contradicted_completed_total,
                "stale_tasks": task_buckets["stale"],
                "stale_threads": thread_buckets["stale"],
                "approved_decisions": dec_total,
                "pending_reviews": len(pending_reviews),
                "open_objections": open_objections,
                "open_escalations": open_escalations,
                "active_file_leases": len(leases),
                "ready_edit_jobs": ready_edit_total,
                "has_open_handoff": latest_handoff is not None,
                "other_open_handoffs_count": max(
                    0, open_handoffs_total - (1 if latest_handoff is not None else 0)
                ),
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

            # A verify_command on workspace_edit is trusted ONLY if it matches the human-configured workspace verify command or was requested by human_admin
            trusted_verify = 0
            if norm_verify_cmd:
                configured_cmd = self.resolve_workspace_verify_command(ws)
                if cfg.is_human_admin(actor) or (configured_cmd and norm_verify_cmd == configured_cmd):
                    trusted_verify = 1

            job_task_epoch: int | None = None
            if reviewed_edit_job_id:
                ej_ep = conn.execute(
                    "SELECT task_proof_epoch FROM dispatch_jobs WHERE id = ?",
                    (reviewed_edit_job_id,),
                ).fetchone()
                if ej_ep is not None and ej_ep["task_proof_epoch"] is not None:
                    job_task_epoch = int(ej_ep["task_proof_epoch"])
            if job_task_epoch is None and task_id:
                t_ep_row = conn.execute("SELECT proof_epoch FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if t_ep_row is not None:
                    job_task_epoch = int(t_ep_row["proof_epoch"] or 1)

            conn.execute(
                """
                INSERT INTO dispatch_jobs (
                    id, workspace_id, workspace_path, requested_by, target_agent,
                    job_type, status, thread_id, review_request_id, task_id,
                    root_request_id, parent_job_id, delegation_depth, discussion_round,
                    model, effort, selection_rationale, prompt, prompt_path,
                    base_ref, base_sha, target_files_json, acceptance_criteria_json,
                    verify_command, verify_command_trusted, task_proof_epoch, machine_label,
                    review_by, review_model, review_effort, reviewed_edit_job_id,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, 'queued', ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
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
                    trusted_verify,
                    job_task_epoch,
                    cfg.sync.machine_label,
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

    def _redact_sealed_job_for_viewer(
        self,
        conn: sqlite3.Connection,
        job: DispatchJobRecord,
        viewer: str | None,
    ) -> DispatchJobRecord:
        """Redact result_summary when a non-admin viewer reads a dispatch job belonging to a sealed blind review."""
        if viewer is None or not job.review_request_id:
            return job
        if self.reload_config().is_human_admin(viewer) or viewer == job.target_agent:
            return job
        rrow = conn.execute(
            "SELECT visibility_state FROM review_requests WHERE id = ?",
            (job.review_request_id,),
        ).fetchone()
        if rrow is not None and rrow["visibility_state"] == "sealed":
            return job.model_copy(
                update={"result_summary": "[sealed blind-review submission — hidden until reveal]"}
            )
        return job

    def get_dispatch_job(
        self,
        ws: ResolvedWorkspace | None,
        job_id: str,
        wait_seconds: float | None = None,
        viewer: str | None = None,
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
                job = self._redact_sealed_job_for_viewer(conn, self._row_to_job(row), viewer)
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
        viewer: str | None = None,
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
            jobs = [self._redact_sealed_job_for_viewer(conn, self._row_to_job(r), viewer) for r in rows]
        return {
            "jobs": jobs,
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
            if row["job_type"] == "workspace_verify" and row["task_id"]:
                job_ep = row["task_proof_epoch"]
                other_active = conn.execute(
                    """
                    SELECT 1 FROM dispatch_jobs
                    WHERE task_id = ? AND job_type = 'workspace_verify'
                      AND id != ? AND status IN ('queued', 'running')
                    LIMIT 1
                    """,
                    (row["task_id"], job_id),
                ).fetchone()
                if other_active is None:
                    conn.execute(
                        """
                        UPDATE tasks
                        SET check_status = 'cancelled', updated_at = ?
                        WHERE id = ? AND check_status = 'pending'
                          AND (? IS NULL OR proof_epoch = ?)
                        """,
                        (now, row["task_id"], job_ep, job_ep),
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
        if job.worktree_status != "ready_for_review":
            raise SiftError(
                ErrorCode.CONFLICT,
                f"Job '{job_id}' is not ready_for_review (current worktree_status='{job.worktree_status}').",
                {"job_id": job_id, "worktree_status": job.worktree_status},
            )
        if not job.worktree_branch or not job.worktree_commit_sha:
            raise SiftError(
                ErrorCode.WORKTREE_ERROR,
                f"Job '{job_id}' has no committed worktree branch to merge.",
            )
        repo_root, _ = validate_git_workspace(Path(job.workspace_path), "HEAD")
        # Defer worktree/branch deletion until AFTER the database commit succeeds (crash-safe!)
        res = merge_job_branch(
            repo_root=repo_root,
            branch_name=job.worktree_branch,
            worktree_path=Path(job.worktree_path) if job.worktree_path else None,
            ff_only=ff_only,
            no_ff=no_ff,
            keep_worktree=True,
            expected_commit_sha=job.worktree_commit_sha,
        )
        new_wt_status = "merged" if not keep_worktree else "merged_kept"
        merged_head_sha = str(res.get("head_sha") or job.worktree_commit_sha)
        is_ff = bool(res.get("fast_forward"))
        # Only a fast-forward merge of the exact verified commit with a TRUSTED verify command earns 'verified'!
        can_credit_verified = bool(
            is_ff
            and job.verify_status == "passed"
            and job.verify_command_trusted
            and job.verify_sha == job.worktree_commit_sha
            and merged_head_sha == job.verify_sha
        )
        admin_id = self.reload_config().human_admin_id
        task_ws = ResolvedWorkspace(
            workspace_id=job.workspace_id,
            workspace_path=Path(job.workspace_path),
            project_name=Path(job.workspace_path).name or job.workspace_id,
        )

        def _post_merge(conn: sqlite3.Connection) -> dict[str, Any]:
            now = utc_now_iso()
            conn.execute(
                "UPDATE dispatch_jobs SET worktree_status = ?, updated_at = ? WHERE id = ?",
                (new_wt_status, now, job_id),
            )
            info: dict[str, Any] = {
                "task_id": job.task_id,
                "task_auto_completed": False,
                "task_assurance_level": None,
                "task_contradictions": [],
            }
            if not job.task_id:
                return info

            trow = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND workspace_id = ?",
                (job.task_id, job.workspace_id),
            ).fetchone()
            if trow is None:
                return info

            # Guard against stale-epoch or terminal-task merges: record audit event ONLY, never overwrite proof or auto-complete!
            task_epoch = int(trow["proof_epoch"] or 1)
            epoch_matches = job.task_proof_epoch is None or int(job.task_proof_epoch) == task_epoch
            tests_touched = bool(job.tests_touched) or detect_tests_touched(job.changed_files)
            if not epoch_matches or trow["status"] in {"completed", "cancelled"}:
                self._record_task_event(
                    conn,
                    job.task_id,
                    job.workspace_id,
                    admin_id,
                    "edit_merged",
                    {
                        "job_id": job_id,
                        "branch": job.worktree_branch,
                        "head_sha": merged_head_sha,
                        "fast_forward": is_ff,
                        "verify_status": job.verify_status,
                        "verify_command_trusted": job.verify_command_trusted,
                        "tests_touched": tests_touched,
                        "epoch_matched": epoch_matches,
                        "task_status": trow["status"],
                        "proof_applied": False,
                    },
                )
                return info

            # Apply strict independence exclusion list before crediting peer approval
            excluded_reviewers: set[str] = {job.target_agent}
            if trow["owner"]:
                excluded_reviewers.add(str(trow["owner"]))
            if trow["created_by"]:
                excluded_reviewers.add(str(trow["created_by"]))

            peer_verdict: str | None = None
            peer_reviewer: str | None = None
            peer_review_id: str | None = None
            if job.peer_review_job_id:
                pr = conn.execute(
                    "SELECT id, target_agent, status, result_summary FROM dispatch_jobs WHERE id = ?",
                    (job.peer_review_job_id,),
                ).fetchone()
                if pr is not None and pr["status"] == "completed":
                    parsed = self.parse_peer_review_verdict(pr["result_summary"])
                    if parsed:
                        if parsed in CHANGE_VERDICTS or pr["target_agent"] not in excluded_reviewers:
                            peer_verdict = parsed
                            peer_reviewer = pr["target_agent"]
                            peer_review_id = pr["id"]

            # Overwrite check, evidence, & peer fields cleanly (NEVER leave stale check_evidence_id or COALESCE old proof!)
            conn.execute(
                """
                UPDATE tasks
                SET verified_sha = ?,
                    check_status = ?,
                    check_command = ?,
                    check_exit_code = ?,
                    check_evidence_id = NULL,
                    check_tests_touched = ?,
                    peer_verdict = ?,
                    peer_reviewer = ?,
                    peer_review_id = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    merged_head_sha if can_credit_verified else None,
                    job.verify_status if is_ff else None,
                    job.verify_command if is_ff else None,
                    job.verify_exit_code if is_ff else None,
                    1 if tests_touched else 0,
                    peer_verdict,
                    peer_reviewer,
                    peer_review_id,
                    now,
                    job.task_id,
                ),
            )
            self._record_task_event(
                conn,
                job.task_id,
                job.workspace_id,
                admin_id,
                "edit_merged",
                {
                    "job_id": job_id,
                    "branch": job.worktree_branch,
                    "head_sha": merged_head_sha,
                    "fast_forward": is_ff,
                    "verify_status": job.verify_status,
                    "verify_command_trusted": job.verify_command_trusted,
                    "tests_touched": tests_touched,
                    "peer_verdict": peer_verdict,
                },
            )
            refreshed = conn.execute("SELECT * FROM tasks WHERE id = ?", (job.task_id,)).fetchone()
            contradictions = self._collect_task_contradictions(conn, task_ws, refreshed)
            info["task_contradictions"] = contradictions
            if not contradictions and refreshed["status"] not in {"completed", "cancelled", "blocked"}:
                assurance = "verified" if can_credit_verified else "claimed"
                summary_text = (
                    refreshed["resolution_summary"]
                    or f"Merged worktree branch {job.worktree_branch} ({merged_head_sha[:12]})."
                )
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'completed',
                        resolution_summary = ?,
                        blocked_reason = NULL,
                        assurance_level = ?,
                        completed_at = ?,
                        completed_by = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (summary_text, assurance, now, admin_id, now, job.task_id),
                )
                self._record_task_event(
                    conn,
                    job.task_id,
                    job.workspace_id,
                    admin_id,
                    "completed",
                    {
                        "source": "merge_edit_job",
                        "job_id": job_id,
                        "assurance_level": assurance,
                        "verified_sha": merged_head_sha if can_credit_verified else None,
                        "fast_forward": is_ff,
                        "verify_status": job.verify_status,
                        "verify_command_trusted": job.verify_command_trusted,
                        "peer_verdict": peer_verdict,
                    },
                )
                info["task_auto_completed"] = True
                info["task_assurance_level"] = assurance
            return info

        merge_task_info = self._run_durable_write(_post_merge)
        # Perform worktree & branch cleanup ONLY AFTER the DB commit succeeded!
        if not keep_worktree:
            remove_job_worktree(
                repo_root=repo_root,
                worktree_path=Path(job.worktree_path) if job.worktree_path else None,
                branch_name=job.worktree_branch,
                delete_branch=True,
            )
            res["worktree_cleaned"] = True
        return {"job_id": job_id, "worktree_status": new_wt_status, **res, **merge_task_info}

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

        def _discard_tx(conn: sqlite3.Connection) -> None:
            now = utc_now_iso()
            conn.execute(
                "UPDATE dispatch_jobs SET worktree_status = 'discarded', updated_at = ? WHERE id = ?",
                (now, job_id),
            )
            # Clear stale peer verdict on linked task if it came from this discarded edit's peer review
            if job.task_id and job.peer_review_job_id:
                conn.execute(
                    """
                    UPDATE tasks
                    SET peer_verdict = NULL, peer_reviewer = NULL, peer_review_id = NULL, updated_at = ?
                    WHERE id = ? AND peer_review_id = ?
                    """,
                    (now, job.task_id, job.peer_review_job_id),
                )

        self._run_durable_write(_discard_tx)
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
            tests_touched=bool(row["tests_touched"]) if "tests_touched" in row.keys() else False,
            verify_sha=row["verify_sha"] if "verify_sha" in row.keys() else None,
            verify_command_trusted=bool(row["verify_command_trusted"]) if "verify_command_trusted" in row.keys() else False,
            task_proof_epoch=row["task_proof_epoch"] if "task_proof_epoch" in row.keys() else None,
            machine_label=row["machine_label"] if "machine_label" in row.keys() else None,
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
