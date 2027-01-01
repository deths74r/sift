"""Live Rich terminal monitor (`sift watch`) for multi-agent activity, jobs, reviews, leases, and handoffs."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from rich.columns import Columns
from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from sift.service import SiftService
from sift.sync import GitSyncService
from sift.workspace import ResolvedWorkspace


def collect_watch_snapshot(
    service: SiftService,
    ws: ResolvedWorkspace,
    *,
    all_workspaces: bool = False,
) -> dict[str, Any]:
    """Gather a consistent read-only snapshot for rendering the live monitor."""
    cfg = service.reload_config()
    admin_id = cfg.human_admin_id
    status = service.get_project_status(ws)
    agents = service.list_active_agents(ws)["sessions"]
    leases = service.list_file_leases(ws, active_only=True)["leases"]
    jobs = service.list_dispatch_jobs(
        ws=None if all_workspaces else ws,
        limit=12,
    )["jobs"]
    reviews = service.list_reviews(ws, actor=admin_id, status="open", limit=8)["reviews"]
    objections = service.list_objections(ws, status="open", limit=8)["objections"]
    escalations = service.list_escalations(ws, status="open", limit=8)["escalations"]
    handoffs = service.list_handoffs(ws, status="open", limit=5)["handoffs"]
    inbox = service.read_inbox(ws, recipient=admin_id, unacknowledged_only=True, limit=6)["messages"]

    try:
        sync_status = GitSyncService(service.paths, service.db, cfg).status(offline=True)
    except Exception:
        sync_status = {"enabled": False, "state": "unconfigured"}

    return {
        "captured_at": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        "workspace": {
            "workspace_id": ws.workspace_id,
            "project_name": ws.project_name,
            "workspace_path": str(ws.workspace_path),
        },
        "all_workspaces": all_workspaces,
        "status": status,
        "sync": sync_status,
        "agents": agents,
        "leases": leases,
        "jobs": jobs,
        "reviews": reviews,
        "objections": objections,
        "escalations": escalations,
        "handoffs": handoffs,
        "admin_inbox": inbox,
    }


def _status_style(status: str | None) -> str:
    val = (status or "").lower()
    if val in {"completed", "passed", "in_sync", "active", "ready_for_review", "merged"}:
        return "green"
    if val in {"running", "queued", "local_ahead", "sealed", "open"}:
        return "cyan"
    if val in {"failed", "timeout", "diverged", "ambiguous_review_required", "error"}:
        return "bold red"
    if val in {"cancelled", "discarded", "skipped"}:
        return "yellow"
    return "white"


def render_watch_dashboard(snap: dict[str, Any]) -> RenderableType:
    """Render a compact, zero-flicker Rich dashboard for a single watch snapshot."""
    ws_info = snap["workspace"]
    worker = snap["status"]["worker"]
    counts = snap["status"]["counts"]
    sync_info = snap["sync"]

    # 1. Header bar
    worker_state = (
        f"[green]RUNNING (pid={worker.get('pid')})[/green]"
        if worker.get("running")
        else ("[yellow]ENABLED (stopped)[/yellow]" if worker.get("enabled") else "[dim]DISABLED[/dim]")
    )
    if sync_info.get("enabled"):
        s_state = sync_info.get("state", "unknown")
        s_gen = sync_info.get("local_generation", 0)
        sync_badge = f"[{_status_style(s_state)}]{s_state} (gen {s_gen})[/{_status_style(s_state)}]"
    else:
        sync_badge = "[dim]off[/dim]"

    scope = "ALL WORKSPACES (jobs)" if snap["all_workspaces"] else ws_info["project_name"]
    header_text = Text.from_markup(
        f"[bold green]SIFT WATCH[/bold green]  |  "
        f"Project: [bold]{scope}[/bold]  |  "
        f"Worker: {worker_state}  |  "
        f"Sync: {sync_badge}  |  "
        f"[dim]{snap['captured_at']}[/dim]\n"
        f"[dim]{ws_info['workspace_path']}[/dim]  "
        f"Msgs: {counts.get('messages', 0)}  Tasks: {counts.get('open_tasks', 0)} open  "
        f"Reviews: {counts.get('open_reviews', 0)}  Objections: {counts.get('open_objections', 0)}  "
        f"Escalations: {counts.get('open_escalations', 0)}  Leases: {counts.get('active_leases', 0)}"
    )
    header = Panel(header_text, border_style="green", padding=(0, 1))

    # 2. Agents & Leases table
    agents_table = Table(title="Active Agents", expand=True, box=None, pad_edge=False)
    agents_table.add_column("Agent", style="bold cyan")
    agents_table.add_column("Status")
    agents_table.add_column("Last Heartbeat", style="dim")
    if snap["agents"]:
        for a in snap["agents"]:
            agents_table.add_row(a.agent_id, f"[{_status_style(a.status)}]{a.status}[/{_status_style(a.status)}]", a.last_heartbeat_at[11:19] + "Z")
    else:
        agents_table.add_row("[dim]none active[/dim]", "", "")

    leases_table = Table(title="Active File Leases", expand=True, box=None, pad_edge=False)
    leases_table.add_column("File", style="yellow")
    leases_table.add_column("Owner", style="cyan")
    leases_table.add_column("Expires", style="dim")
    if snap["leases"]:
        for le in snap["leases"]:
            leases_table.add_row(le.file_path, le.owner, le.expires_at[11:19] + "Z")
    else:
        leases_table.add_row("[dim]no active leases[/dim]", "", "")

    top_row = Columns(
        [
            Panel(agents_table, border_style="cyan", padding=(0, 1)),
            Panel(leases_table, border_style="yellow", padding=(0, 1)),
        ],
        equal=True,
        expand=True,
    )

    # 3. Background Dispatch & Worktree Jobs table
    jobs_table = Table(expand=True, box=None, pad_edge=False)
    jobs_table.add_column("Job ID", style="dim")
    jobs_table.add_column("Agent", style="cyan")
    jobs_table.add_column("Type")
    jobs_table.add_column("Model / Effort")
    jobs_table.add_column("Status")
    jobs_table.add_column("Worktree")
    jobs_table.add_column("Verify")
    jobs_table.add_column("Peer Review", style="dim")
    if snap["jobs"]:
        for j in snap["jobs"]:
            me = f"{j.model or 'default'}/{j.effort or '-'}"
            st_col = _status_style(j.status)
            wt_col = _status_style(j.worktree_status)
            v_txt = "-"
            if j.verify_status:
                v_col = _status_style(j.verify_status)
                v_txt = f"[{v_col}]{j.verify_status}[/{v_col}]"
            pr_txt = j.peer_review_job_id or (f"-> {j.reviewed_edit_job_id}" if j.reviewed_edit_job_id else "-")
            jobs_table.add_row(
                j.id,
                j.target_agent,
                j.job_type,
                me,
                f"[{st_col}]{j.status}[/{st_col}]",
                f"[{wt_col}]{j.worktree_status or '-'}[/{wt_col}]",
                v_txt,
                pr_txt,
            )
    else:
        jobs_table.add_row("[dim]no recent dispatch jobs[/dim]", "", "", "", "", "", "", "")
    jobs_panel = Panel(jobs_table, title="Dispatch Jobs & Worktree Edits", border_style="blue", padding=(0, 1))

    # 4. Reviews / Escalations / Handoffs / Admin Inbox
    collab_table = Table(title="Reviews, Escalations & Objections", expand=True, box=None, pad_edge=False)
    collab_table.add_column("Kind", style="bold")
    collab_table.add_column("ID", style="dim")
    collab_table.add_column("Summary")
    collab_table.add_column("State")
    has_collab = False
    for esc in snap["escalations"]:
        has_collab = True
        collab_table.add_row("[red]ESCALATION[/red]", esc.id, esc.title[:48], f"[red]{esc.priority}[/red]")
    for rev in snap["reviews"]:
        has_collab = True
        vis_col = "yellow" if rev.visibility_state == "sealed" else "green"
        pending_str = f"pending:{','.join(rev.pending_reviewers)}" if rev.pending_reviewers else "all in"
        digest_tag = ""
        if rev.digest:
            if rev.digest.get("is_split"):
                digest_tag = " [bold red]SPLIT[/bold red]"
            elif rev.digest.get("has_high_severity"):
                digest_tag = f" [red]{str(rev.digest.get('highest_severity')).upper()}[/red]"
        collab_table.add_row(
            "REVIEW",
            rev.id,
            rev.title[:48],
            f"[{vis_col}]{rev.visibility_state}[/{vis_col}] ({pending_str}){digest_tag}",
        )
    for obj in snap["objections"]:
        has_collab = True
        collab_table.add_row("OBJECTION", obj.id, obj.summary[:48], f"[yellow]{obj.severity}[/yellow]")
    if not has_collab:
        collab_table.add_row("[dim]all clear[/dim]", "", "[dim]no open reviews, objections, or escalations[/dim]", "")

    ho_table = Table(title="Open Handoffs & Admin Inbox", expand=True, box=None, pad_edge=False)
    ho_table.add_column("Kind", style="bold")
    ho_table.add_column("From -> To", style="cyan")
    ho_table.add_column("Summary")
    has_ho = False
    for h in snap["handoffs"]:
        has_ho = True
        branch_part = f" [{h.git_branch}]" if h.git_branch else ""
        ho_table.add_row("[green]HANDOFF[/green]", f"{h.created_by}->{h.target_agent or 'any'}", f"{h.title[:42]}{branch_part}")
    for m in snap["admin_inbox"]:
        has_ho = True
        preview = (m.subject or m.body).replace("\n", " ").strip()[:46]
        ho_table.add_row("INBOX", f"{m.sender}->you", preview)
    if not has_ho:
        ho_table.add_row("[dim]quiet[/dim]", "", "[dim]no open handoffs or unread admin messages[/dim]")

    bottom_row = Columns(
        [
            Panel(collab_table, border_style="magenta", padding=(0, 1)),
            Panel(ho_table, border_style="green", padding=(0, 1)),
        ],
        equal=True,
        expand=True,
    )

    footer = Text("Press Ctrl+C to exit  •  Commands: sift worker diff <id> | sift handoffs latest | sift briefing", style="dim")
    return Group(header, top_row, jobs_panel, bottom_row, footer)


def run_watch_loop(
    service: SiftService,
    ws: ResolvedWorkspace,
    *,
    console: Console,
    interval: float = 2.0,
    once: bool = False,
    all_workspaces: bool = False,
) -> dict[str, Any]:
    """Run the live Rich terminal dashboard until Ctrl+C (or render once when once=True)."""
    refresh_sec = max(0.25, float(interval))
    snap = collect_watch_snapshot(service, ws, all_workspaces=all_workspaces)
    if once:
        console.print(render_watch_dashboard(snap))
        return snap

    try:
        with Live(
            render_watch_dashboard(snap),
            console=console,
            refresh_per_second=4,
            screen=False,
        ) as live:
            while True:
                time.sleep(refresh_sec)
                snap = collect_watch_snapshot(service, ws, all_workspaces=all_workspaces)
                live.update(render_watch_dashboard(snap))
    except KeyboardInterrupt:
        pass
    return snap
