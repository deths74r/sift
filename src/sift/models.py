"""Pydantic v2 domain models and uniform JSON response envelopes."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def serialize_data(value: Any) -> Any:
    """Recursively convert Pydantic models, Enums, Paths, and datetimes into JSON-safe values."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, dict):
        return {str(k): serialize_data(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [serialize_data(v) for v in value]
    return value


def ok_envelope(data: Any, hint: dict[str, Any] | None = None) -> dict[str, Any]:
    env: dict[str, Any] = {"ok": True, "data": serialize_data(data)}
    if hint:
        env["peer_consultation_hint"] = serialize_data(hint)
    return env


def error_envelope(
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "details": serialize_data(details or {}),
        },
    }


class MessageReference(BaseModel):
    kind: str = Field(..., description="file | commit | issue | task | review | decision | other")
    value: str
    line_start: int | None = None
    line_end: int | None = None
    note: str | None = None


class MessageRecord(BaseModel):
    id: str
    workspace_id: str
    thread_id: str
    parent_message_id: str | None = None
    sender: str
    sender_session_id: str | None = None
    recipients: list[str] = Field(default_factory=list)
    subject: str | None = None
    body: str
    priority: str = "normal"
    kind: str = "direct"
    correlation_id: str | None = None
    idempotency_key: str | None = None
    references: list[dict[str, Any]] = Field(default_factory=list)
    visibility_state: str = "visible"
    review_request_id: str | None = None
    created_at: str
    read_at: str | None = None
    acknowledged_at: str | None = None


class TaskRecord(BaseModel):
    id: str
    workspace_id: str
    title: str
    description: str
    status: str
    priority: str = "normal"
    created_by: str
    owner: str | None = None
    dependencies: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    blocked_reason: str | None = None
    resolution_summary: str | None = None
    proof_epoch: int = 1
    assurance_level: str = "none"
    verified_sha: str | None = None
    check_status: str | None = None
    check_command: str | None = None
    check_exit_code: int | None = None
    check_evidence_id: str | None = None
    check_tests_touched: bool = False
    peer_verdict: str | None = None
    peer_reviewer: str | None = None
    peer_review_id: str | None = None
    completed_at: str | None = None
    completed_by: str | None = None
    created_at: str
    updated_at: str


class TaskEventRecord(BaseModel):
    id: str
    task_id: str
    workspace_id: str
    actor: str
    event_type: str
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class ReviewSubmissionRecord(BaseModel):
    id: str
    review_request_id: str
    workspace_id: str
    reviewer: str
    verdict: str
    severity: str
    summary: str
    evidence: list[str] = Field(default_factory=list)
    file_refs: list[dict[str, Any]] = Field(default_factory=list)
    reproduction_steps: list[str] = Field(default_factory=list)
    alternative_implementations: list[str] = Field(default_factory=list)
    confidence: float = 0.7
    unresolved_concerns: list[str] = Field(default_factory=list)
    visibility_state: str = "visible"
    created_at: str
    updated_at: str


class ReviewRequestRecord(BaseModel):
    id: str
    workspace_id: str
    thread_id: str
    requested_by: str
    title: str
    problem_statement: str
    reviewers: list[str] = Field(default_factory=list)
    independent: bool = True
    visibility_state: str = "visible"
    reveal_deadline: str | None = None
    revealed_at: str | None = None
    revealed_by: str | None = None
    status: str = "open"
    task_id: str | None = None
    references: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str
    updated_at: str
    submissions: list[ReviewSubmissionRecord] = Field(default_factory=list)
    submitted_reviewers: list[str] = Field(default_factory=list)
    pending_reviewers: list[str] = Field(default_factory=list)
    digest: dict[str, Any] | None = None


class ObjectionRecord(BaseModel):
    id: str
    workspace_id: str
    thread_id: str
    target_type: str
    target_id: str
    raised_by: str
    severity: str
    summary: str
    rationale: str
    evidence: list[str] = Field(default_factory=list)
    status: str = "open"
    responses: list[dict[str, Any]] = Field(default_factory=list)
    resolution: str | None = None
    resolved_by: str | None = None
    created_at: str
    updated_at: str


class ConsensusRecord(BaseModel):
    id: str
    workspace_id: str
    thread_id: str
    created_by: str
    topic: str
    proposal: str
    participants: list[str] = Field(default_factory=list)
    status: str = "open"
    votes: list[dict[str, Any]] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str


class EscalationRecord(BaseModel):
    id: str
    workspace_id: str
    thread_id: str
    escalated_by: str
    title: str
    summary: str
    options: list[str] = Field(default_factory=list)
    positions: dict[str, Any] = Field(default_factory=dict)
    priority: str = "high"
    status: str = "open"
    resolution: str | None = None
    resolved_by: str | None = None
    created_at: str
    updated_at: str


class DecisionRecord(BaseModel):
    id: str
    workspace_id: str
    title: str
    status: str
    decision_type: str = "proposal"
    summary: str
    rationale: str
    alternatives: list[str] = Field(default_factory=list)
    tradeoffs: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    participants: list[str] = Field(default_factory=list)
    dissenting_opinions: list[dict[str, Any]] = Field(default_factory=list)
    proposed_by: str
    approved_by: str | None = None
    approved_at: str | None = None
    supersedes_decision_id: str | None = None
    superseded_by_decision_id: str | None = None
    created_at: str


class FindingRecord(BaseModel):
    id: str
    workspace_id: str
    author: str
    epistemic_type: str
    title: str
    content: str
    evidence: list[str] = Field(default_factory=list)
    file_refs: list[dict[str, Any]] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    confidence: float = 0.7
    created_at: str


class ProjectContextRecord(BaseModel):
    workspace_id: str
    workspace_path: str
    project_name: str
    summary: str = ""
    architecture_notes: str = ""
    conventions: list[str] = Field(default_factory=list)
    active_priorities: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    updated_by: str | None = None
    updated_at: str


class AgentSessionRecord(BaseModel):
    session_id: str
    agent_id: str
    workspace_id: str
    workspace_path: str
    project_name: str
    pid: int | None = None
    client_info: dict[str, Any] = Field(default_factory=dict)
    status: str = "active"
    started_at: str
    last_heartbeat_at: str


class FileLeaseRecord(BaseModel):
    id: str
    workspace_id: str
    worktree_key: str = ""
    file_path: str
    owner: str
    session_id: str | None = None
    purpose: str = ""
    status: str = "active"
    acquired_at: str
    expires_at: str
    released_at: str | None = None


class ModelProfileRecord(BaseModel):
    provider: str
    model_id: str
    display_name: str
    section: str = "main"
    description: str = ""
    aliases: list[str] = Field(default_factory=list)
    supported_efforts: list[str] = Field(default_factory=list)
    default_effort: str | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    is_user_default: bool = False
    is_available: bool = True
    raw_metadata: dict[str, Any] = Field(default_factory=dict)
    # Researched capability profile fields (preserved across catalog re-syncs)
    profile_summary: str | None = None
    strengths: list[str] = Field(default_factory=list)
    weaknesses: list[str] = Field(default_factory=list)
    recommended_tasks: list[str] = Field(default_factory=list)
    speed_tier: str | None = None
    cost_tier: str | None = None
    effort_by_task: dict[str, str] = Field(default_factory=dict)
    source_urls: list[str] = Field(default_factory=list)
    profiled_at: str | None = None
    profiled_by: str | None = None
    last_synced_at: str | None = None


class DispatchJobRecord(BaseModel):
    id: str
    workspace_id: str
    workspace_path: str
    requested_by: str
    target_agent: str
    job_type: str
    status: str
    thread_id: str | None = None
    review_request_id: str | None = None
    task_id: str | None = None
    root_request_id: str
    parent_job_id: str | None = None
    delegation_depth: int = 0
    discussion_round: int = 1
    model: str | None = None
    effort: str | None = None
    selection_rationale: str | None = None
    prompt: str
    prompt_path: str | None = None
    result_message_id: str | None = None
    result_summary: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    subprocess_started_at: str | None = None
    # Worktree edit fields (migration 004)
    base_ref: str | None = None
    base_sha: str | None = None
    target_files: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    worktree_path: str | None = None
    worktree_branch: str | None = None
    worktree_commit_sha: str | None = None
    worktree_status: str | None = None
    changed_files: list[str] = Field(default_factory=list)
    diff_summary: str | None = None
    diff_patch: str | None = None
    # Worktree verification & automated peer review fields (migration 005)
    verify_command: str | None = None
    verify_exit_code: int | None = None
    verify_status: str | None = None
    verify_output: str | None = None
    review_by: str | None = None
    review_model: str | None = None
    review_effort: str | None = None
    peer_review_job_id: str | None = None
    reviewed_edit_job_id: str | None = None
    # Verification & proof fields (migration 007)
    tests_touched: bool = False
    verify_sha: str | None = None
    verify_command_trusted: bool = False
    task_proof_epoch: int | None = None
    machine_label: str | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    updated_at: str


class HandoffRecord(BaseModel):
    id: str
    workspace_id: str
    created_by: str
    target_agent: str | None = None
    source_os: str | None = None
    machine_label: str | None = None
    title: str
    summary: str
    needs_human: str | None = None
    git_branch: str | None = None
    git_commit_sha: str | None = None
    files_touched: list[str] = Field(default_factory=list)
    tests_run: list[dict[str, Any]] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    recommended_model: str | None = None
    recommended_effort: str | None = None
    task_ids: list[str] = Field(default_factory=list)
    thread_id: str | None = None
    status: str = "open"
    picked_up_by: str | None = None
    picked_up_at: str | None = None
    created_at: str


class EvidenceSnippetRecord(BaseModel):
    id: str
    workspace_id: str
    author: str
    kind: str
    title: str
    sha256: str
    byte_size: int
    line_count: int
    command: str | None = None
    exit_code: int | None = None
    file_refs: list[dict[str, Any]] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    source_os: str | None = None
    machine_label: str | None = None
    thread_id: str | None = None
    review_request_id: str | None = None
    task_id: str | None = None
    verified_by_worker: bool = False
    created_at: str
