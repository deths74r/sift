"""Stdio MCP server (`sift-mcp`) exposing all 60 Sift tools with strict identity & workspace isolation."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Any

try:
    from mcp.server.mcpserver import Context, MCPServer
except ImportError:  # pragma: no cover - fallback for mcp<2
    from mcp.server.fastmcp import Context, FastMCP as MCPServer  # type: ignore[no-redef]
from mcp.types import ToolAnnotations

from sift.config import load_config
from sift.errors import ErrorCode, SiftError
from sift.logging_utils import configure_logging, log_event
from sift.models import error_envelope, ok_envelope
from sift.paths import resolve_paths
from sift.service import SiftService
from sift.workspace import ResolvedWorkspace, WorkspaceResolver

logger = logging.getLogger("sift.mcp")


def _build_server_instructions(service: SiftService, agent_id: str) -> str:
    models = service.catalog.list_models(include_unavailable=False, sync_passive=True)
    by_provider: dict[str, list[str]] = {}
    unprofiled_main = 0
    for m in models:
        by_provider.setdefault(m.provider, []).append(m.model_id)
        if m.section == "main" and not m.profile_summary:
            unprofiled_main += 1

    model_summary = ", ".join(
        f"{p}: {len(ids)} ({', '.join(ids[:4])}{'...' if len(ids) > 4 else ''})"
        for p, ids in sorted(by_provider.items())
    ) or "none discovered yet (run `sift models sync`)"

    peer_info = service.build_peer_consultation_info(agent_id)
    peer_parts: list[str] = []
    for peer in peer_info.get("available_peers", []):
        top_ids = [m["model_id"] for m in peer.get("top_models", [])[:2]]
        if top_ids:
            peer_parts.append(f"{peer['agent']} ({', '.join(top_ids)})")
        else:
            peer_parts.append(peer["agent"])
    peer_summary = ", ".join(peer_parts) if peer_parts else "none currently allowlisted"
    rec = peer_info.get("recommended_default") or {}
    rec_label = (
        f"{rec.get('target_agent')}:{rec.get('model')} ({rec.get('effort') or 'default'} effort)"
        if rec.get("target_agent") and rec.get("model")
        else (rec.get("target_agent") or "auto cross-vendor peer")
    )

    lines = [
        f"You are connected to Sift as agent `{agent_id}`.",
        "Sift is a local-first peer collaboration server shared across Google Antigravity, Claude Code, OpenAI Codex, and OpenCode (MCP-only) under human direction.",
        "Human Communication: Lead with a concise plain-English summary. Whenever you need the human to pick between options, approve something, or answer questions, immediately invoke your client's interactive question prompt instead of listing questions in prose (fall back to short numbered choices only if your client has no question tool).",
        "Proactive Cross-Vendor Second Opinions (`consult_peer`) — DO NOT wait for the user to remind you:",
        f"- You have 1-call strictly read-only access to other frontier vendors via `consult_peer(question=..., context=..., context_files=[...], evidence_ids=[...])` (default peer for you: `{rec_label}`; available cross-vendor peers: {peer_summary}). You can also specify any `target_agent`, `model`, and `effort`.",
        "- PROACTIVELY call `consult_peer` on your own whenever ANY of these triggers hit:",
        "  1. **2-strike rule**: You hit 2 failed fix/test attempts or contradictory measurements on the same bug.",
        "  2. **Hard-to-reverse choices**: Before locking non-trivial architecture, math/DSP equations, schemas, concurrency/RT invariants, or public APIs.",
        "  3. **Competing hypotheses / low confidence**: Two explanations or designs look plausible, or your confidence is < 0.75.",
        "  4. **High-risk pre-finish sanity check**: Before declaring a tricky, multi-file, or safety-critical change complete.",
        "- Do NOT spam `consult_peer` for trivial typos, formatting, or straightforward 1-file edits.",
        "Core Workflow Guidelines:",
        "- Start or resume work with one call to `get_briefing` (returns project context, open handoff, unacknowledged inbox messages, tasks, approved decisions, pending reviews, file leases, notable jobs, and live `peer_consultation` options).",
        "- Use `create_handoff` with a plain-English `summary` and optional `needs_human` when pausing, handing off, or switching OSes (branch-scoped; use `coop-handoff` skill when available), and `get_latest_handoff(handoff_id=..., mark_picked_up=True)` when taking over (check `other_open_handoffs_count` in `get_briefing`).",
        "- Claim tasks atomically via `claim_task` and acquire per-worktree, session-owned leases via `acquire_file_lease` before editing shared files; release only leases owned by your current session.",
        "- In repos with `.coop.toml` (or using `planning/`), keep ONE canonical `Roadmap.md`—never create rival roadmaps, dated pause snapshots, or loose scratch notes; update `Roadmap.md` / `Home.md` / `Open-Questions.md` in the same commit when outcomes change. Use `coop-decide` for decisions, `coop-handoff` for wrap-ups, `coop-align` to triage messy legacy vaults, and `coop check` (`coop init` for new repos) to verify health. Skip Sift MCP calls when `.coop.toml` sets `sift = false`.",
        "- Prefer blind independent reviews (`request_review(..., independent=True)`) and evidence-based disagreement; never optimize for agreement.",
        "- Store large logs, stack traces, diffs, or benchmarks once via `attach_evidence` (up to 128 KiB, SHA-256 deduplicated, synced across OSes) and cite the `ev_...` ID in messages/reviews/consults; use `get_evidence(id, start_line=..., max_lines=..., query=...)` to read only the lines you need.",
        "- When writing multi-term equations or DSP/math formulas in Sift messages, reviews, or consultations, use standard Markdown LaTeX (`$...$` inline, `$$...$$` display) rather than backticks so `sift-watch` and Obsidian typeset them cleanly.",
        "- When delegating code edits with `request_edit`, optionally pass `verify_command` (auto-run tests inside the isolated worktree) and `review_by` (auto-dispatch a peer agent to review the resulting diff).",
        "- Escalate deadlocks or binding architecture choices to the human admin via `escalate_to_human`. If a thread hits `max_discussion_rounds` and the human user explicitly gives you the go-ahead in chat to continue, retry `consult_peer` / `dispatch_agent` / `request_edit` with `human_approved_override=True` and a brief `override_reason` (never set this without explicit human go-ahead).",
        "- Non-hanging dispatch protocol: `consult_peer` waits up to `wait_seconds=90` inline and returns `response` directly when finished; for `dispatch_agent` / `request_edit`, pass `wait_seconds=60` for quick jobs; if still `queued`/`running`, re-check with `get_dispatch_job(job_id, wait_seconds=60)` at most 2-3 times (never hang indefinitely). For longer jobs, report the `job_id` to the user or continue parallel work, and check `read_inbox(unacknowledged_only=True)` + `list_dispatch_jobs` before wrapping up.",
        f"- Locally discovered models: {model_summary}.",
    ]
    if unprofiled_main > 0:
        lines.append(
            f"- Model profiling reminder: {unprofiled_main} main model(s) currently have no capability profile. "
            "Call `list_available_models`, research their strengths/weaknesses/effort tiers, and save them via `upsert_model_profile`."
        )
    return "\n".join(lines)


def create_mcp_server(
    agent_id: str,
    workspace: Path | None = None,
    multi_workspace: bool = False,
    workspace_base: Path | None = None,
    db_path: Path | None = None,
    config_path: Path | None = None,
    home_dir: Path | None = None,
) -> tuple[MCPServer, SiftService, WorkspaceResolver]:
    """Build and validate an MCPServer bound strictly to `agent_id`."""
    paths = resolve_paths(db_override=db_path, config_override=config_path)
    paths.ensure_all()
    cfg = load_config(paths.config_path, create_if_missing=True)

    # Strictly validate startup identity (blocks human_admin even if config tampered)
    cfg.assert_mcp_agent_allowed(agent_id)

    service = SiftService(paths=paths, config=cfg, home_dir=home_dir)
    default_ws = (workspace or Path.cwd()).expanduser().resolve()
    resolver = WorkspaceResolver(
        default_workspace=default_ws,
        multi_workspace=multi_workspace,
        workspace_base=workspace_base,
    )

    # Maintain per-workspace session IDs for multi-workspace mode
    session_ids: dict[str, str] = {}

    def _ensure_session(ws: ResolvedWorkspace) -> str:
        sid = session_ids.get(ws.workspace_id)
        if sid is None:
            rec = service.register_session(ws, agent_id=agent_id, pid=os.getpid())
            sid = rec.session_id
            session_ids[ws.workspace_id] = sid
        return sid

    async def _resolve_ws(
        requested_workspace: str | None,
        ctx: Context | None = None,
    ) -> ResolvedWorkspace:
        mcp_roots: list[str] | None = None
        if resolver.multi_workspace and requested_workspace is None and ctx is not None:
            try:
                roots_res = await ctx.session.list_roots()
                if roots_res and getattr(roots_res, "roots", None):
                    mcp_roots = [str(r.uri) for r in roots_res.roots]
            except Exception:
                mcp_roots = None
        ws = resolver.resolve(requested_workspace=requested_workspace, mcp_roots=mcp_roots)
        _ensure_session(ws)
        return ws

    def _wrap_call(fn, *args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return ok_envelope(fn(*args, **kwargs))
        except SiftError as exc:
            return error_envelope(exc.code, exc.message, exc.details)
        except Exception as exc:
            log_event(logger, logging.ERROR, "Unhandled MCP tool error", error=str(exc))
            return error_envelope(ErrorCode.INTERNAL_ERROR, str(exc))

    async def _run_tool(
        workspace_arg: str | None,
        ctx: Context | None,
        fn,
        hint_factory=None,
    ) -> dict[str, Any]:
        try:
            ws = await _resolve_ws(workspace_arg, ctx)
            result = fn(ws)
            hint = hint_factory(ws, result) if hint_factory is not None else None
            return ok_envelope(result, hint=hint)
        except SiftError as exc:
            return error_envelope(exc.code, exc.message, exc.details)
        except Exception as exc:
            log_event(logger, logging.ERROR, "Unhandled MCP tool error", error=str(exc))
            return error_envelope(ErrorCode.INTERNAL_ERROR, str(exc))

    instructions = _build_server_instructions(service, agent_id)
    mcp = MCPServer(name="sift", instructions=instructions)

    read_only_tools = {
        "read_inbox",
        "read_thread",
        "search_messages",
        "wait_for_message",
        "list_tasks",
        "get_task_history",
        "get_review",
        "list_reviews",
        "list_objections",
        "get_consensus_status",
        "get_decision",
        "list_decisions",
        "search_knowledge",
        "get_project_context",
        "get_evidence",
        "list_evidence",
        "list_active_agents",
        "list_file_leases",
        "get_project_status",
        "get_briefing",
        "list_handoffs",
        "list_available_models",
        "get_edit_diff",
        "get_dispatch_job",
        "list_dispatch_jobs",
    }
    dispatch_tools = {"dispatch_agent", "request_edit", "consult_peer"}

    def _make_annotations(
        *,
        read_only: bool,
        destructive: bool,
        idempotent: bool,
        open_world: bool,
    ) -> ToolAnnotations:
        if "read_only_hint" in ToolAnnotations.model_fields:
            return ToolAnnotations(
                read_only_hint=read_only,
                destructive_hint=destructive,
                idempotent_hint=idempotent,
                open_world_hint=open_world,
            )
        return ToolAnnotations(  # pragma: no cover - mcp 1.x fallback
            readOnlyHint=read_only,
            destructiveHint=destructive,
            idempotentHint=idempotent,
            openWorldHint=open_world,
        )

    def _sift_tool():
        def _decorator(fn):
            if fn.__name__ in read_only_tools:
                ann = _make_annotations(
                    read_only=True, destructive=False, idempotent=True, open_world=False
                )
            elif fn.__name__ in dispatch_tools:
                ann = _make_annotations(
                    read_only=False, destructive=False, idempotent=False, open_world=True
                )
            else:
                ann = _make_annotations(
                    read_only=False, destructive=False, idempotent=False, open_world=False
                )
            return mcp.tool(annotations=ann)(fn)

        return _decorator

    # =========================================================================
    # 1. MESSAGING (8 tools)
    # =========================================================================

    @_sift_tool()
    async def send_message(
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
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Send a direct or group message to one or more participants in a workspace. Set kind='conclusion' to cleanly settle a discussion thread."""
        if kind not in {"direct", "conclusion"}:
            return error_envelope(
                ErrorCode.VALIDATION_ERROR,
                f"Invalid message kind '{kind}'. Allowed: ['direct', 'conclusion'].",
            )
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.send_message(
                ws=ws,
                sender=agent_id,
                recipients=recipients,
                body=body,
                subject=subject,
                thread_id=thread_id,
                parent_message_id=parent_message_id,
                priority=priority,
                kind=kind,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                references=references,
                sender_session_id=session_ids.get(ws.workspace_id),
            ),
        )

    @_sift_tool()
    async def read_inbox(
        unread_only: bool = False,
        unacknowledged_only: bool = False,
        mark_read: bool = True,
        limit: int = 50,
        offset: int = 0,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Read messages addressed to this agent. Reading never acknowledges or deletes messages."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.read_inbox(
                ws=ws,
                recipient=agent_id,
                unread_only=unread_only,
                unacknowledged_only=unacknowledged_only,
                mark_read=mark_read,
                limit=limit,
                offset=offset,
            ),
        )

    @_sift_tool()
    async def read_thread(
        thread_id: str,
        limit: int = 100,
        offset: int = 0,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Read all visible messages in a thread (sealed blind-review submissions remain hidden until reveal)."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.read_thread(
                ws=ws, actor=agent_id, thread_id=thread_id, limit=limit, offset=offset
            ),
        )

    @_sift_tool()
    async def reply_to_message(
        message_id: str,
        body: str,
        recipients: list[str] | None = None,
        priority: str = "normal",
        kind: str = "reply",
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        references: list[dict[str, Any]] | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Reply to an existing message within its thread. Set kind='conclusion' to settle the thread cleanly."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.reply_to_message(
                ws=ws,
                sender=agent_id,
                message_id=message_id,
                body=body,
                recipients=recipients,
                priority=priority,
                kind=kind,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                references=references,
                sender_session_id=session_ids.get(ws.workspace_id),
            ),
        )

    @_sift_tool()
    async def acknowledge_message(
        message_id: str,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Explicitly acknowledge receipt/processing of a message in your inbox."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.acknowledge_message(ws=ws, actor=agent_id, message_id=message_id),
        )

    @_sift_tool()
    async def broadcast_message(
        body: str,
        subject: str | None = None,
        thread_id: str | None = None,
        priority: str = "normal",
        kind: str = "broadcast",
        include_human: bool = True,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        references: list[dict[str, Any]] | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Broadcast a message to all other participants in the workspace. Set kind='conclusion' to settle a thread."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.broadcast_message(
                ws=ws,
                sender=agent_id,
                body=body,
                subject=subject,
                thread_id=thread_id,
                priority=priority,
                kind=kind,
                include_human=include_human,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                references=references,
                sender_session_id=session_ids.get(ws.workspace_id),
            ),
        )

    @_sift_tool()
    async def search_messages(
        query: str,
        sender: str | None = None,
        thread_id: str | None = None,
        priority: str | None = None,
        limit: int = 50,
        offset: int = 0,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Search visible messages in the workspace by text, sender, thread, or priority."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.search_messages(
                ws=ws,
                actor=agent_id,
                query=query,
                sender=sender,
                thread_id=thread_id,
                priority=priority,
                limit=limit,
                offset=offset,
            ),
        )

    @_sift_tool()
    async def wait_for_message(
        timeout_seconds: float = 30.0,
        thread_id: str | None = None,
        since: str | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Wait (up to 120s) for a new unacknowledged message addressed to this agent."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.wait_for_message(
                ws=ws,
                recipient=agent_id,
                timeout_seconds=timeout_seconds,
                thread_id=thread_id,
                since=since,
            ),
        )

    # =========================================================================
    # 2. TASK MANAGEMENT (9 tools)
    # =========================================================================

    @_sift_tool()
    async def create_task(
        title: str,
        description: str = "",
        priority: str = "normal",
        owner: str | None = None,
        dependencies: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Create a tracked task with optional owner, dependencies, and acceptance criteria."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.create_task(
                ws=ws,
                actor=agent_id,
                title=title,
                description=description,
                priority=priority,
                owner=owner,
                dependencies=dependencies,
                acceptance_criteria=acceptance_criteria,
            ),
        )

    @_sift_tool()
    async def assign_task(
        task_id: str,
        assignee: str,
        note: str | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Assign an existing task to a participant."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.assign_task(
                ws=ws, actor=agent_id, task_id=task_id, assignee=assignee, note=note
            ),
        )

    @_sift_tool()
    async def claim_task(
        task_id: str,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Atomically claim ownership of an open/reopened task (fails with TASK_CLAIM_CONFLICT if raced)."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.claim_task(ws=ws, actor=agent_id, task_id=task_id),
        )

    @_sift_tool()
    async def update_task(
        task_id: str,
        title: str | None = None,
        description: str | None = None,
        priority: str | None = None,
        status: str | None = None,
        dependencies: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        note: str | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Update task fields and record an audit event."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.update_task(
                ws=ws,
                actor=agent_id,
                task_id=task_id,
                title=title,
                description=description,
                priority=priority,
                status=status,
                dependencies=dependencies,
                acceptance_criteria=acceptance_criteria,
                note=note,
            ),
        )

    @_sift_tool()
    async def list_tasks(
        status: str | None = None,
        owner: str | None = None,
        priority: str | None = None,
        limit: int = 100,
        offset: int = 0,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List tasks in the workspace filtered by status, owner, or priority."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.list_tasks(
                ws=ws, status=status, owner=owner, priority=priority, limit=limit, offset=offset
            ),
        )

    @_sift_tool()
    async def complete_task(
        task_id: str,
        resolution_summary: str = "",
        verify: bool = False,
        wait_seconds: float = 60.0,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Mark a task completed. Blocks on active contradictions (open major+ objections, failed checks, request_changes reviews, unmerged edits). Pass verify=True to run the human-configured workspace verify command on a clean Git HEAD for verified@<sha> assurance; otherwise closes as 'claimed' (unless worker proof already exists)."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.complete_task(
                ws=ws,
                actor=agent_id,
                task_id=task_id,
                resolution_summary=resolution_summary,
                verify=verify,
                wait_seconds=wait_seconds,
            ),
        )

    @_sift_tool()
    async def block_task(
        task_id: str,
        reason: str,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Mark a task blocked with an explicit blocking reason."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.block_task(ws=ws, actor=agent_id, task_id=task_id, reason=reason),
            hint_factory=lambda _ws, _res: service.build_peer_consultation_hint(
                agent_id, trigger="blocked_task", detail=f"task={task_id}"
            ),
        )

    @_sift_tool()
    async def reopen_task(
        task_id: str,
        reason: str = "",
        clear_owner: bool = False,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Reopen a completed or blocked task."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.reopen_task(
                ws=ws, actor=agent_id, task_id=task_id, reason=reason, clear_owner=clear_owner
            ),
        )

    @_sift_tool()
    async def get_task_history(
        task_id: str,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Retrieve a task and its full chronological audit trail."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.get_task_history(ws=ws, task_id=task_id),
        )

    # =========================================================================
    # 3. ENGINEERING REVIEW, OBJECTIONS, CONSENSUS & ESCALATION (12 tools)
    # =========================================================================

    @_sift_tool()
    async def request_review(
        title: str,
        problem_statement: str,
        reviewers: list[str],
        independent: bool = True,
        reveal_deadline: str | None = None,
        thread_id: str | None = None,
        references: list[dict[str, Any]] | None = None,
        auto_dispatch: bool = False,
        model_selections: dict[str, dict[str, str]] | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Request peer review (blind/sealed by default) with optional model-aware auto-dispatch."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.request_review(
                ws=ws,
                actor=agent_id,
                title=title,
                problem_statement=problem_statement,
                reviewers=reviewers,
                independent=independent,
                reveal_deadline=reveal_deadline,
                thread_id=thread_id,
                references=references,
                auto_dispatch=auto_dispatch,
                model_selections=model_selections,
            ),
        )

    @_sift_tool()
    async def submit_review(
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
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Submit an evidence-based review assessment. Blind reviews remain sealed until all reviewers submit."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.submit_review(
                ws=ws,
                reviewer=agent_id,
                review_request_id=review_request_id,
                verdict=verdict,
                summary=summary,
                severity=severity,
                evidence=evidence,
                file_refs=file_refs,
                reproduction_steps=reproduction_steps,
                alternative_implementations=alternative_implementations,
                confidence=confidence,
                unresolved_concerns=unresolved_concerns,
            ),
        )

    @_sift_tool()
    async def get_review(
        review_request_id: str,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Fetch a review request and any unsealed submissions (other reviewers' sealed submissions stay hidden)."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.get_review(ws=ws, actor=agent_id, review_request_id=review_request_id),
        )

    @_sift_tool()
    async def list_reviews(
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List review requests in the workspace."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.list_reviews(
                ws=ws, actor=agent_id, status=status, limit=limit, offset=offset
            ),
        )

    @_sift_tool()
    async def raise_objection(
        target_type: str,
        target_id: str,
        summary: str,
        rationale: str,
        severity: str = "major",
        evidence: list[str] | None = None,
        thread_id: str | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Raise an evidence-backed technical objection against a design, patch, review, or decision."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.raise_objection(
                ws=ws,
                actor=agent_id,
                target_type=target_type,
                target_id=target_id,
                summary=summary,
                rationale=rationale,
                severity=severity,
                evidence=evidence,
                thread_id=thread_id,
            ),
            hint_factory=lambda _ws, _res: service.build_peer_consultation_hint(
                agent_id, trigger="objection_raised", detail=f"severity={severity}"
            ),
        )

    @_sift_tool()
    async def respond_to_objection(
        objection_id: str,
        response: str,
        evidence: list[str] | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Append an evidence-backed response to an open objection."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.respond_to_objection(
                ws=ws, actor=agent_id, objection_id=objection_id, response=response, evidence=evidence
            ),
        )

    @_sift_tool()
    async def resolve_objection(
        objection_id: str,
        resolution: str,
        status: str = "resolved",
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Resolve or withdraw an objection with a recorded resolution explanation."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.resolve_objection(
                ws=ws, actor=agent_id, objection_id=objection_id, resolution=resolution, status=status
            ),
        )

    @_sift_tool()
    async def list_objections(
        status: str | None = None,
        target_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List technical objections in the workspace."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.list_objections(
                ws=ws, status=status, target_id=target_id, limit=limit, offset=offset
            ),
        )

    @_sift_tool()
    async def request_consensus(
        topic: str,
        proposal: str,
        participants: list[str],
        thread_id: str | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Open a formal multi-agent consensus poll on a technical proposal."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.request_consensus(
                ws=ws,
                actor=agent_id,
                topic=topic,
                proposal=proposal,
                participants=participants,
                thread_id=thread_id,
            ),
        )

    @_sift_tool()
    async def submit_vote(
        consensus_id: str,
        vote: str,
        rationale: str,
        conditions: list[str] | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Submit a vote (approve | reject | abstain | approve_with_conditions) with rationale."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.submit_vote(
                ws=ws,
                voter=agent_id,
                consensus_id=consensus_id,
                vote=vote,
                rationale=rationale,
                conditions=conditions,
            ),
        )

    @_sift_tool()
    async def get_consensus_status(
        consensus_id: str,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Get current votes, pending voters, and deadlock/reached status of a consensus request."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.get_consensus_status(ws=ws, consensus_id=consensus_id),
        )

    @_sift_tool()
    async def escalate_to_human(
        title: str,
        summary: str,
        options: list[str] | None = None,
        positions: dict[str, Any] | None = None,
        priority: str = "high",
        thread_id: str | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Escalate a deadlock, risk, or binding architectural choice to the human administrator."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.escalate_to_human(
                ws=ws,
                actor=agent_id,
                title=title,
                summary=summary,
                options=options,
                positions=positions,
                priority=priority,
                thread_id=thread_id,
            ),
        )

    # =========================================================================
    # 4. PERSISTENT KNOWLEDGE (8 tools)
    # =========================================================================

    @_sift_tool()
    async def record_decision(
        title: str,
        summary: str,
        rationale: str,
        alternatives: list[str] | None = None,
        tradeoffs: list[str] | None = None,
        evidence: list[str] | None = None,
        participants: list[str] | None = None,
        dissenting_opinions: list[dict[str, Any]] | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Record a proposed architectural decision (including dissenting opinions). Only the human admin approves binding decisions via CLI."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.record_decision(
                ws=ws,
                actor=agent_id,
                title=title,
                summary=summary,
                rationale=rationale,
                alternatives=alternatives,
                tradeoffs=tradeoffs,
                evidence=evidence,
                participants=participants,
                dissenting_opinions=dissenting_opinions,
                approve_immediately=False,
            ),
        )

    @_sift_tool()
    async def get_decision(
        decision_id: str,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Retrieve a specific architectural decision record."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.get_decision(ws=ws, decision_id=decision_id),
        )

    @_sift_tool()
    async def list_decisions(
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List architectural decisions in the workspace."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.list_decisions(ws=ws, status=status, limit=limit, offset=offset),
        )

    @_sift_tool()
    async def supersede_decision(
        old_decision_id: str,
        title: str,
        summary: str,
        rationale: str,
        alternatives: list[str] | None = None,
        tradeoffs: list[str] | None = None,
        evidence: list[str] | None = None,
        participants: list[str] | None = None,
        dissenting_opinions: list[dict[str, Any]] | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Append-only supersession of an existing decision without overwriting historical records."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.supersede_decision(
                ws=ws,
                actor=agent_id,
                old_decision_id=old_decision_id,
                title=title,
                summary=summary,
                rationale=rationale,
                alternatives=alternatives,
                tradeoffs=tradeoffs,
                evidence=evidence,
                participants=participants,
                dissenting_opinions=dissenting_opinions,
                approve_immediately=False,
            ),
        )

    @_sift_tool()
    async def record_finding(
        epistemic_type: str,
        title: str,
        content: str,
        evidence: list[str] | None = None,
        file_refs: list[dict[str, Any]] | None = None,
        tags: list[str] | None = None,
        confidence: float = 0.7,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Record persistent project knowledge typed as observation, verified_fact, assumption, or hypothesis."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.record_finding(
                ws=ws,
                actor=agent_id,
                epistemic_type=epistemic_type,
                title=title,
                content=content,
                evidence=evidence,
                file_refs=file_refs,
                tags=tags,
                confidence=confidence,
            ),
            hint_factory=lambda _ws, _res: (
                service.build_peer_consultation_hint(
                    agent_id,
                    trigger="uncertain_finding",
                    detail=f"type={epistemic_type}, confidence={confidence:.2f}",
                )
                if (epistemic_type in {"hypothesis", "assumption"} or float(confidence) < 0.7)
                else None
            ),
        )

    @_sift_tool()
    async def search_knowledge(
        query: str,
        epistemic_type: str | None = None,
        include_decisions: bool = True,
        include_findings: bool = True,
        limit: int = 50,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Search persistent decisions and epistemic findings in the workspace."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.search_knowledge(
                ws=ws,
                query=query,
                epistemic_type=epistemic_type,
                include_decisions=include_decisions,
                include_findings=include_findings,
                limit=limit,
            ),
        )

    @_sift_tool()
    async def get_project_context(
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Fetch the shared project context (summary, architecture notes, conventions, active priorities)."""
        return await _run_tool(workspace, ctx, lambda ws: service.get_project_context(ws=ws))

    @_sift_tool()
    async def update_project_context(
        summary: str | None = None,
        architecture_notes: str | None = None,
        conventions: list[str] | None = None,
        active_priorities: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Update shared project context fields for the workspace."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.update_project_context(
                ws=ws,
                actor=agent_id,
                summary=summary,
                architecture_notes=architecture_notes,
                conventions=conventions,
                active_priorities=active_priorities,
                metadata=metadata,
            ),
        )

    @_sift_tool()
    async def attach_evidence(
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
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Attach a reusable text evidence snippet (log, stack_trace, diff, benchmark, test_output, command_output, code_excerpt, note; up to 128 KiB, SHA-256 deduplicated, synced across OSes)."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.attach_evidence(
                ws=ws,
                actor=agent_id,
                kind=kind,
                title=title,
                content=content,
                command=command,
                exit_code=exit_code,
                file_refs=file_refs,
                tags=tags,
                thread_id=thread_id,
                review_request_id=review_request_id,
                task_id=task_id,
                deduplicate=deduplicate,
            ),
        )

    @_sift_tool()
    async def get_evidence(
        evidence_id: str,
        start_line: int = 1,
        max_lines: int = 200,
        query: str | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Read a reusable evidence snippet by ID with optional line windowing (start_line, max_lines) and substring query filter."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.get_evidence(
                ws=ws,
                evidence_id=evidence_id,
                start_line=start_line,
                max_lines=max_lines,
                query=query,
            ),
        )

    @_sift_tool()
    async def list_evidence(
        kind: str | None = None,
        author: str | None = None,
        tag: str | None = None,
        thread_id: str | None = None,
        review_request_id: str | None = None,
        task_id: str | None = None,
        query: str | None = None,
        limit: int = 30,
        offset: int = 0,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List reusable evidence snippet metadata (without full content blobs) for this workspace."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.list_evidence(
                ws=ws,
                kind=kind,
                author=author,
                tag=tag,
                thread_id=thread_id,
                review_request_id=review_request_id,
                task_id=task_id,
                query=query,
                limit=limit,
                offset=offset,
            ),
        )

    # =========================================================================
    # 5. COORDINATION (8 tools)
    # =========================================================================

    @_sift_tool()
    async def register_session(
        client_info: dict[str, Any] | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Register or refresh this agent's active session in the workspace."""
        def _do(ws: ResolvedWorkspace):
            rec = service.register_session(
                ws=ws,
                agent_id=agent_id,
                session_id=session_ids.get(ws.workspace_id),
                pid=os.getpid(),
                client_info=client_info,
            )
            session_ids[ws.workspace_id] = rec.session_id
            return rec

        return await _run_tool(workspace, ctx, _do)

    @_sift_tool()
    async def heartbeat(
        status: str = "active",
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Update session heartbeat timestamp and status."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.heartbeat(
                ws=ws,
                agent_id=agent_id,
                session_id=_ensure_session(ws),
                status=status,
            ),
        )

    @_sift_tool()
    async def list_active_agents(
        stale_after_seconds: int = 300,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List currently active agent sessions in the workspace."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.list_active_agents(ws=ws, stale_after_seconds=stale_after_seconds),
        )

    @_sift_tool()
    async def acquire_file_lease(
        file_path: str,
        ttl_seconds: int = 300,
        purpose: str = "",
        worktree_path: str | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Acquire a DB-enforced advisory exclusive lease on a relative file path within the active worktree."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.acquire_file_lease(
                ws=ws,
                owner=agent_id,
                file_path=file_path,
                ttl_seconds=ttl_seconds,
                purpose=purpose,
                session_id=_ensure_session(ws),
                worktree_path=worktree_path,
            ),
        )

    @_sift_tool()
    async def renew_file_lease(
        file_path: str,
        ttl_seconds: int = 300,
        worktree_path: str | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Extend the TTL on an active advisory file lease owned by this session."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.renew_file_lease(
                ws=ws,
                owner=agent_id,
                file_path=file_path,
                ttl_seconds=ttl_seconds,
                session_id=_ensure_session(ws),
                worktree_path=worktree_path,
            ),
        )

    @_sift_tool()
    async def release_file_lease(
        file_path: str,
        worktree_path: str | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Release an active advisory file lease owned by this session."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.release_file_lease(
                ws=ws,
                owner=agent_id,
                file_path=file_path,
                session_id=_ensure_session(ws),
                worktree_path=worktree_path,
            ),
        )

    @_sift_tool()
    async def list_file_leases(
        active_only: bool = True,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List advisory file leases in the workspace."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.list_file_leases(ws=ws, active_only=active_only),
        )

    @_sift_tool()
    async def get_project_status(
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Summarize workspace activity counts and live background worker configuration."""
        return await _run_tool(workspace, ctx, lambda ws: service.get_project_status(ws=ws))

    @_sift_tool()
    async def get_briefing(
        max_messages: int = 10,
        max_tasks: int = 15,
        max_decisions: int = 10,
        max_jobs: int = 10,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """One-call orientation briefing: returns project context, latest open handoff, unacknowledged messages, your/open tasks, approved decisions, pending reviews, active file leases, and notable dispatch jobs."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.get_briefing(
                ws=ws,
                agent_id=agent_id,
                session_id=session_ids.get(ws.workspace_id),
                max_messages=max_messages,
                max_tasks=max_tasks,
                max_decisions=max_decisions,
                max_jobs=max_jobs,
            ),
        )

    @_sift_tool()
    async def create_handoff(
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
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Create a structured handoff packet with a plain-English summary, optional needs_human decision/action, and technical details for another agent or OS boot."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.create_handoff(
                ws=ws,
                actor=agent_id,
                title=title,
                summary=summary,
                needs_human=needs_human,
                target_agent=target_agent,
                git_branch=git_branch,
                git_commit_sha=git_commit_sha,
                files_touched=files_touched,
                tests_run=tests_run,
                blockers=blockers,
                next_steps=next_steps,
                recommended_model=recommended_model,
                recommended_effort=recommended_effort,
                task_ids=task_ids,
                thread_id=thread_id,
                supersede_previous=supersede_previous,
                notify=notify,
            ),
        )

    @_sift_tool()
    async def get_latest_handoff(
        target_agent: str | None = None,
        handoff_id: str | None = None,
        git_branch: str | None = None,
        include_picked_up: bool = False,
        mark_picked_up: bool = False,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Fetch an open handoff (preferring exact target and current git branch, or exact handoff_id), optionally marking it picked up."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.get_latest_handoff(
                ws=ws,
                actor=agent_id,
                target_agent=target_agent,
                handoff_id=handoff_id,
                git_branch=git_branch,
                include_picked_up=include_picked_up,
                mark_picked_up=mark_picked_up,
            ),
        )

    @_sift_tool()
    async def list_handoffs(
        status: str | None = None,
        target_agent: str | None = None,
        limit: int = 20,
        offset: int = 0,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List structured handoff packets in the workspace."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.list_handoffs(
                ws=ws, status=status, target_agent=target_agent, limit=limit, offset=offset
            ),
        )

    # =========================================================================
    # 6. MODEL DISCOVERY, PROFILING & AUTOMATED DISPATCH (8 tools)
    # =========================================================================

    @_sift_tool()
    async def consult_peer(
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
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Get a 1-call, strictly read-only second opinion from a different-vendor frontier model (auto-selects a cross-vendor flagship model at high effort if omitted, or honors any target_agent/model/effort you choose). Call proactively after 2 failed attempts, before locking non-trivial math/DSP/architecture/API choices, when hypotheses compete, or before finishing a risky change. Pass `human_approved_override=True` (with `override_reason`) ONLY when the human user explicitly authorizes continuing past `max_discussion_rounds`."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.consult_peer(
                ws=ws,
                actor=agent_id,
                question=question,
                context=context,
                target_agent=target_agent,
                model=model,
                effort=effort,
                context_files=context_files,
                evidence_ids=evidence_ids,
                thread_id=thread_id,
                task_id=task_id,
                wait_seconds=wait_seconds,
                human_approved_override=human_approved_override,
                override_reason=override_reason,
            ),
        )

    @_sift_tool()
    async def list_available_models(
        provider: str | None = None,
        include_unavailable: bool = False,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List locally discovered models across Antigravity/Claude/Codex, capability profiles, unprofiled main models, adapter probes, and worker status."""
        return await _run_tool(
            workspace,
            ctx,
            lambda _ws: service.list_available_models(
                provider=provider, include_unavailable=include_unavailable
            ),
        )

    @_sift_tool()
    async def upsert_model_profile(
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
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Persist researched model capability profiles into SQLite (preserved across catalog re-syncs)."""
        return await _run_tool(
            workspace,
            ctx,
            lambda _ws: service.upsert_model_profile(
                actor=agent_id,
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
            ),
        )

    @_sift_tool()
    async def dispatch_agent(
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
        wait_seconds: float | None = None,
        human_approved_override: bool = False,
        override_reason: str | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Enqueue a background job for antigravity, claude, or codex (read_only_review | independent_review | workspace_edit). Pass `human_approved_override=True` only when the human user explicitly approves continuing past `max_discussion_rounds`."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.dispatch_agent(
                ws=ws,
                actor=agent_id,
                target_agent=target_agent,
                job_type=job_type,
                prompt=prompt,
                thread_id=thread_id,
                review_request_id=review_request_id,
                task_id=task_id,
                root_request_id=root_request_id,
                parent_job_id=parent_job_id,
                delegation_depth=delegation_depth,
                model=model,
                effort=effort,
                selection_rationale=selection_rationale,
                base_ref=base_ref,
                target_files=target_files,
                acceptance_criteria=acceptance_criteria,
                verify_command=verify_command,
                review_by=review_by,
                review_model=review_model,
                review_effort=review_effort,
                wait_seconds=wait_seconds,
                human_approved_override=human_approved_override,
                override_reason=override_reason,
            ),
        )

    @_sift_tool()
    async def request_edit(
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
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Create/link a task, validate git base_ref, and dispatch an isolated Git-worktree workspace_edit job with optional post-edit verify_command and automated peer review_by."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.request_edit(
                ws=ws,
                actor=agent_id,
                target_agent=target_agent,
                title=title,
                instructions=instructions,
                base_ref=base_ref,
                target_files=target_files,
                acceptance_criteria=acceptance_criteria,
                task_id=task_id,
                thread_id=thread_id,
                model=model,
                effort=effort,
                selection_rationale=selection_rationale,
                verify_command=verify_command,
                review_by=review_by,
                review_model=review_model,
                review_effort=review_effort,
                wait_seconds=wait_seconds,
                human_approved_override=human_approved_override,
                override_reason=override_reason,
            ),
        )

    @_sift_tool()
    async def get_edit_diff(
        job_id: str,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Return worktree branch, commit SHA, status, changed files, diff summary, and patch for a workspace_edit job."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.get_edit_diff(ws=ws, job_id=job_id),
        )

    @_sift_tool()
    async def get_dispatch_job(
        job_id: str,
        wait_seconds: float | None = None,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Get dispatch job status and result, optionally waiting up to 120s for a terminal state."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.get_dispatch_job(
                ws=ws, job_id=job_id, wait_seconds=wait_seconds, viewer=agent_id
            ),
        )

    @_sift_tool()
    async def list_dispatch_jobs(
        status: str | None = None,
        target_agent: str | None = None,
        job_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
        workspace: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List dispatch jobs for this workspace."""
        return await _run_tool(
            workspace,
            ctx,
            lambda ws: service.list_dispatch_jobs(
                ws=ws,
                status=status,
                target_agent=target_agent,
                job_type=job_type,
                limit=limit,
                offset=offset,
                viewer=agent_id,
            ),
        )

    return mcp, service, resolver


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="sift-mcp",
        description="Sift stdio Model Context Protocol server",
    )
    parser.add_argument("--agent", required=True, help="Originating agent identity (antigravity|claude|codex|opencode)")
    parser.add_argument("--workspace", default=None, help="Pinned workspace root (defaults to current directory)")
    parser.add_argument(
        "--multi-workspace",
        action="store_true",
        help="Allow resolving workspace per tool call within --workspace-base",
    )
    parser.add_argument(
        "--workspace-base",
        default=None,
        help="Required containment base directory for --multi-workspace mode",
    )
    parser.add_argument("--db", default=None, help="Override path to sift.db")
    parser.add_argument("--config", default=None, help="Override path to config.json")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    paths = resolve_paths(db_override=args.db, config_override=args.config)
    configure_logging(log_file=paths.log_path, stderr=True)

    try:
        mcp, _service, _resolver = create_mcp_server(
            agent_id=args.agent,
            workspace=Path(args.workspace) if args.workspace else None,
            multi_workspace=bool(args.multi_workspace),
            workspace_base=Path(args.workspace_base) if args.workspace_base else None,
            db_path=Path(args.db) if args.db else None,
            config_path=Path(args.config) if args.config else None,
        )
    except SiftError as exc:
        # Write structured JSON error strictly to stderr and exit non-zero
        sys.stderr.write(f"{exc.code}: {exc.message}\n")
        sys.stderr.flush()
        raise SystemExit(2) from exc

    log_event(
        logger,
        logging.INFO,
        "Starting sift-mcp stdio server",
        agent=args.agent,
        multi_workspace=args.multi_workspace,
    )
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
