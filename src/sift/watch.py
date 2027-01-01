"""Responsive live Rich terminal monitor (`sift watch`) for Sift multi-agent activity."""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from rich import box
from rich.console import Console, Group, RenderableType
from rich.layout import Layout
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
    tasks = [
        t
        for t in service.list_tasks(ws, limit=25)["tasks"]
        if t.status not in {"completed", "cancelled"}
    ]
    jobs = service.list_dispatch_jobs(
        ws=None if all_workspaces else ws,
        limit=20,
    )["jobs"]
    reviews = service.list_reviews(ws, actor=admin_id, status="open", limit=12)["reviews"]
    objections = service.list_objections(ws, status="open", limit=12)["objections"]
    escalations = service.list_escalations(ws, status="open", limit=12)["escalations"]
    handoffs = service.list_handoffs(ws, status="open", limit=8)["handoffs"]
    inbox = service.read_inbox(
        ws, recipient=admin_id, unacknowledged_only=True, mark_read=False, limit=10
    )["messages"]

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
        "tasks": tasks,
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


def _short_id(val: str | None, max_len: int = 16) -> str:
    if not val:
        return "-"
    return val if len(val) <= max_len else val[: max_len - 1] + "…"


def _short_job_type(job_type: str) -> str:
    return {
        "workspace_edit": "edit",
        "read_only_review": "review",
        "independent_review": "blind",
    }.get(job_type, job_type)


def _markup_line(markup: str) -> Text:
    t = Text.from_markup(markup, overflow="ellipsis")
    t.no_wrap = True
    return t


def _build_header(snap: dict[str, Any], width: int) -> Panel:
    ws_info = snap["workspace"]
    worker = snap["status"]["worker"]
    counts = snap["status"]["counts"]
    sync_info = snap["sync"]

    if worker.get("running"):
        worker_badge = f"[bold green]● RUN[/bold green] [dim]pid {worker.get('pid')}[/dim]"
    elif worker.get("enabled"):
        worker_badge = "[yellow]○ STOPPED[/yellow]"
    else:
        worker_badge = "[dim]○ OFF[/dim]"

    if sync_info.get("enabled"):
        s_state = str(sync_info.get("state", "unknown"))
        s_gen = sync_info.get("local_generation", 0)
        sc = _status_style(s_state)
        sync_badge = f"[{sc}]{s_state}[/{sc}] [dim]g{s_gen}[/dim]"
    else:
        sync_badge = "[dim]off[/dim]"

    scope = "ALL WORKSPACES" if snap["all_workspaces"] else ws_info["project_name"]

    line1 = _markup_line(
        f"[bold green]SIFT WATCH[/bold green]  "
        f"[bold white]{scope}[/bold white]  "
        f"[dim]│[/dim] Worker {worker_badge}  "
        f"[dim]│[/dim] Sync {sync_badge}  "
        f"[dim]│ {snap['captured_at']}[/dim]"
    )

    metrics = (
        f"[dim]Msgs[/dim] [bold]{counts.get('messages', 0)}[/bold]  "
        f"[dim]Tasks[/dim] [bold]{counts.get('open_tasks', 0)}[/bold]  "
        f"[dim]Reviews[/dim] [bold]{counts.get('open_reviews', 0)}[/bold]  "
        f"[dim]Obj[/dim] [bold]{counts.get('open_objections', 0)}[/bold]  "
        f"[dim]Esc[/dim] [bold]{counts.get('open_escalations', 0)}[/bold]  "
        f"[dim]Leases[/dim] [bold]{counts.get('active_leases', 0)}[/bold]"
    )
    if width >= 100:
        path_str = ws_info["workspace_path"]
        max_path = max(20, width - 62)
        if len(path_str) > max_path:
            path_str = "…" + path_str[-(max_path - 1) :]
        line2 = _markup_line(f"[dim]{path_str}[/dim]   {metrics}")
    else:
        line2 = _markup_line(metrics)

    return Panel(Group(line1, line2), box=box.ROUNDED, border_style="green", padding=(0, 1))


def _empty_state(message: str) -> Text:
    return Text(f" {message}", style="dim", overflow="ellipsis")


def _build_agents_panel(snap: dict[str, Any], max_rows: int) -> Panel:
    agents = snap["agents"][:max_rows]
    body: RenderableType
    if agents:
        table = Table(expand=True, box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, collapse_padding=True)
        table.add_column("Agent", style="bold cyan", no_wrap=True, overflow="ellipsis", ratio=2)
        table.add_column("Status", no_wrap=True, overflow="ellipsis", ratio=1)
        table.add_column("Heartbeat", style="dim", no_wrap=True, justify="right", width=10)
        for a in agents:
            st = _status_style(a.status)
            hb = a.last_heartbeat_at[11:19] + "Z" if len(a.last_heartbeat_at) >= 19 else a.last_heartbeat_at
            table.add_row(a.agent_id, f"[{st}]{a.status}[/{st}]", hb)
        body = table
    else:
        body = _empty_state("No active agents")

    return Panel(
        body,
        title=f"[bold]Active Agents[/bold] [dim]({len(snap['agents'])})[/dim]",
        title_align="left",
        box=box.ROUNDED,
        border_style="cyan",
        padding=(0, 1),
    )


def _build_leases_panel(snap: dict[str, Any], max_rows: int) -> Panel:
    leases = snap["leases"][:max_rows]
    body: RenderableType
    if leases:
        table = Table(expand=True, box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, collapse_padding=True)
        table.add_column("File", style="yellow", no_wrap=True, overflow="ellipsis", ratio=3)
        table.add_column("Owner", style="cyan", no_wrap=True, overflow="ellipsis", width=11)
        table.add_column("Expires", style="dim", no_wrap=True, justify="right", width=10)
        for le in leases:
            exp = le.expires_at[11:19] + "Z" if len(le.expires_at) >= 19 else le.expires_at
            table.add_row(le.file_path, le.owner, exp)
        body = table
    else:
        body = _empty_state("No active file leases")

    return Panel(
        body,
        title=f"[bold]File Leases[/bold] [dim]({len(snap['leases'])})[/dim]",
        title_align="left",
        box=box.ROUNDED,
        border_style="yellow",
        padding=(0, 1),
    )


def _build_tasks_panel(snap: dict[str, Any], max_rows: int) -> Panel:
    tasks = snap.get("tasks", [])[:max_rows]
    body: RenderableType
    if tasks:
        table = Table(expand=True, box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, collapse_padding=True)
        table.add_column("Owner", style="cyan", no_wrap=True, overflow="ellipsis", width=11)
        table.add_column("State", no_wrap=True, width=10)
        table.add_column("Task", no_wrap=True, overflow="ellipsis", ratio=3)
        for t in tasks:
            sc = _status_style(t.status)
            table.add_row(t.owner or "[dim]open[/dim]", f"[{sc}]{t.status}[/{sc}]", t.title)
        body = table
    else:
        body = _empty_state("No open tasks")

    return Panel(
        body,
        title=f"[bold]Open Tasks[/bold] [dim]({len(snap.get('tasks', []))})[/dim]",
        title_align="left",
        box=box.ROUNDED,
        border_style="bright_blue",
        padding=(0, 1),
    )


def _build_jobs_panel(snap: dict[str, Any], width: int, max_rows: int) -> Panel:
    jobs = snap["jobs"][:max_rows]
    body: RenderableType
    if jobs:
        compact = width < 96
        table = Table(expand=True, box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, collapse_padding=True)
        table.add_column("Job ID", style="dim", no_wrap=True, overflow="ellipsis", width=16)
        table.add_column("Agent", style="cyan", no_wrap=True, overflow="ellipsis", width=11)
        if not compact:
            table.add_column("Type", no_wrap=True, width=7)
        table.add_column("Model", no_wrap=True, overflow="ellipsis", ratio=2)
        table.add_column("Status", no_wrap=True, overflow="ellipsis", width=10)
        table.add_column("Worktree", no_wrap=True, overflow="ellipsis", ratio=1)
        table.add_column("Verify", no_wrap=True, width=7)
        if not compact:
            table.add_column("Review", style="dim", no_wrap=True, overflow="ellipsis", width=16)

        for j in jobs:
            me = f"{j.model or 'default'}/{j.effort or '-'}"
            st_col = _status_style(j.status)
            wt_col = _status_style(j.worktree_status)
            wt_label = j.worktree_status or "-"
            if wt_label == "ready_for_review":
                wt_label = "ready"
            v_txt = "-"
            if j.verify_status:
                v_col = _status_style(j.verify_status)
                v_txt = f"[{v_col}]{j.verify_status}[/{v_col}]"
            pr_txt = _short_id(j.peer_review_job_id, 15) if j.peer_review_job_id else (
                f"->{_short_id(j.reviewed_edit_job_id, 13)}" if j.reviewed_edit_job_id else "-"
            )
            row = [
                _short_id(j.id, 16),
                j.target_agent,
            ]
            if not compact:
                row.append(_short_job_type(j.job_type))
            row.extend(
                [
                    me,
                    f"[{st_col}]{j.status}[/{st_col}]",
                    f"[{wt_col}]{wt_label}[/{wt_col}]",
                    v_txt,
                ]
            )
            if not compact:
                row.append(pr_txt)
            table.add_row(*row)
        body = table
    else:
        body = _empty_state("No recent dispatch jobs")

    return Panel(
        body,
        title=f"[bold]Dispatch Jobs & Worktree Edits[/bold] [dim]({len(snap['jobs'])})[/dim]",
        title_align="left",
        box=box.ROUNDED,
        border_style="blue",
        padding=(0, 1),
    )


def _build_collab_panel(snap: dict[str, Any], max_rows: int) -> Panel:
    rows: list[tuple[str, str, str, str]] = []
    for esc in snap["escalations"]:
        rows.append(("[bold red]ESCAL[/bold red]", _short_id(esc.id, 14), esc.title, f"[red]{esc.priority}[/red]"))
    for rev in snap["reviews"]:
        vis_col = "yellow" if rev.visibility_state == "sealed" else "green"
        pending_str = f"wait:{len(rev.pending_reviewers)}" if rev.pending_reviewers else "done"
        digest_tag = ""
        if rev.digest:
            if rev.digest.get("is_split"):
                digest_tag = " [bold red]SPLIT[/bold red]"
            elif rev.digest.get("has_high_severity"):
                digest_tag = f" [red]{str(rev.digest.get('highest_severity')).upper()}[/red]"
        rows.append(
            (
                "REVIEW",
                _short_id(rev.id, 14),
                rev.title,
                f"[{vis_col}]{rev.visibility_state}[/{vis_col}] ({pending_str}){digest_tag}",
            )
        )
    for obj in snap["objections"]:
        rows.append(("OBJECT", _short_id(obj.id, 14), obj.summary, f"[yellow]{obj.severity}[/yellow]"))

    body: RenderableType
    if rows:
        table = Table(expand=True, box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, collapse_padding=True)
        table.add_column("Kind", style="bold", no_wrap=True, width=7)
        table.add_column("ID", style="dim", no_wrap=True, width=14)
        table.add_column("Summary", no_wrap=True, overflow="ellipsis", ratio=3)
        table.add_column("State", no_wrap=True, overflow="ellipsis", ratio=2)
        for r in rows[:max_rows]:
            table.add_row(*r)
        body = table
    else:
        body = _empty_state("All clear — no open reviews, objections, or escalations")

    return Panel(
        body,
        title=f"[bold]Reviews, Objections & Escalations[/bold] [dim]({len(rows)})[/dim]",
        title_align="left",
        box=box.ROUNDED,
        border_style="magenta",
        padding=(0, 1),
    )


def _build_handoffs_inbox_panel(snap: dict[str, Any], max_rows: int) -> Panel:
    rows: list[tuple[str, str, str]] = []
    for h in snap["handoffs"]:
        branch_part = f" [{h.git_branch}]" if h.git_branch else ""
        rows.append(("[green]HANDOFF[/green]", f"{h.created_by}->{h.target_agent or 'any'}", f"{h.title}{branch_part}"))
    for m in snap["admin_inbox"]:
        preview = (m.subject or m.body).replace("\n", " ").strip()
        rows.append(("INBOX", f"{m.sender}->you", preview))

    body: RenderableType
    if rows:
        table = Table(expand=True, box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, collapse_padding=True)
        table.add_column("Kind", style="bold", no_wrap=True, width=7)
        table.add_column("Route", style="cyan", no_wrap=True, overflow="ellipsis", width=16)
        table.add_column("Summary", no_wrap=True, overflow="ellipsis", ratio=3)
        for r in rows[:max_rows]:
            table.add_row(*r)
        body = table
    else:
        body = _empty_state("Quiet — no open handoffs or unread admin messages")

    return Panel(
        body,
        title=f"[bold]Handoffs & Admin Inbox[/bold] [dim]({len(rows)})[/dim]",
        title_align="left",
        box=box.ROUNDED,
        border_style="green",
        padding=(0, 1),
    )


def _build_footer(width: int) -> Text:
    if width >= 92:
        msg = " Ctrl+C exit  │  sift worker diff <id>  │  sift handoffs latest  │  sift briefing  │  sift evidence list"
    else:
        msg = " Ctrl+C exit  │  sift worker diff <id>  │  sift briefing"
    return Text(msg, style="dim", no_wrap=True, overflow="ellipsis")


def render_watch_dashboard(
    snap: dict[str, Any],
    *,
    width: int = 120,
    height: int = 34,
    fullscreen: bool = False,
) -> RenderableType:
    """Render a responsive Rich dashboard adapting smoothly to terminal width & height."""
    wide = width >= 108

    # Height-aware row caps so panels stay legible at any terminal height
    avail = max(16, height - 6)
    top_rows = max(2, min(6, avail // 5))
    job_rows = max(3, min(10, avail // 3))
    bot_rows = max(3, min(8, avail // 4))

    header = _build_header(snap, width)
    agents_panel = _build_agents_panel(snap, top_rows)
    leases_panel = _build_leases_panel(snap, top_rows)
    tasks_panel = _build_tasks_panel(snap, max(top_rows, 5))
    jobs_panel = _build_jobs_panel(snap, width, job_rows)
    collab_panel = _build_collab_panel(snap, bot_rows)
    ho_panel = _build_handoffs_inbox_panel(snap, bot_rows)
    footer = _build_footer(width)

    if fullscreen:
        root = Layout(name="root")
        if wide:
            top_row = Layout(name="top_row", ratio=3, minimum_size=6)
            if width >= 132:
                top_row.split_row(
                    Layout(agents_panel, name="agents", ratio=2),
                    Layout(leases_panel, name="leases", ratio=3),
                    Layout(tasks_panel, name="tasks", ratio=3),
                )
            else:
                left_stack = Layout(name="left_stack", ratio=1)
                left_stack.split_row(
                    Layout(agents_panel, name="agents", ratio=2),
                    Layout(leases_panel, name="leases", ratio=3),
                )
                top_row.split_row(left_stack, Layout(tasks_panel, name="tasks", ratio=1))

            bot_row = Layout(name="bot_row", ratio=3, minimum_size=6)
            bot_row.split_row(
                Layout(collab_panel, name="collab", ratio=1),
                Layout(ho_panel, name="handoffs", ratio=1),
            )
            root.split_column(
                Layout(header, name="header", size=4),
                top_row,
                Layout(jobs_panel, name="jobs", ratio=3, minimum_size=5),
                bot_row,
                Layout(footer, name="footer", size=1),
            )
        else:
            root.split_column(
                Layout(header, name="header", size=4),
                Layout(agents_panel, name="agents", ratio=2, minimum_size=4),
                Layout(leases_panel, name="leases", ratio=2, minimum_size=4),
                Layout(tasks_panel, name="tasks", ratio=3, minimum_size=5),
                Layout(jobs_panel, name="jobs", ratio=3, minimum_size=5),
                Layout(collab_panel, name="collab", ratio=2, minimum_size=4),
                Layout(ho_panel, name="handoffs", ratio=2, minimum_size=4),
                Layout(footer, name="footer", size=1),
            )
        return root

    # Static --once mode: clean sequential panels (uses Table.grid for aligned 2-col rows when wide)
    if wide:
        top_grid = Table.grid(expand=True, padding=(0, 1))
        top_grid.add_column(ratio=1)
        top_grid.add_column(ratio=1)
        top_grid.add_row(agents_panel, leases_panel)

        bot_grid = Table.grid(expand=True, padding=(0, 1))
        bot_grid.add_column(ratio=1)
        bot_grid.add_column(ratio=1)
        bot_grid.add_row(collab_panel, ho_panel)
        return Group(header, top_grid, tasks_panel, jobs_panel, bot_grid, footer)

    return Group(header, agents_panel, leases_panel, tasks_panel, jobs_panel, collab_panel, ho_panel, footer)


def _live_terminal_size(console: Console) -> tuple[int, int]:
    """Query OS terminal dimensions directly so Windows Terminal / POSIX resizes register immediately."""
    ts = shutil.get_terminal_size(fallback=(console.size.width, console.size.height))
    return max(40, ts.columns), max(16, ts.lines)


def run_watch_loop(
    service: SiftService,
    ws: ResolvedWorkspace,
    *,
    console: Console,
    interval: float = 2.0,
    once: bool = False,
    all_workspaces: bool = False,
) -> dict[str, Any]:
    """Run the fullscreen responsive Rich dashboard until Ctrl+C (with instant resize handling)."""
    refresh_sec = max(0.25, float(interval))
    snap = collect_watch_snapshot(service, ws, all_workspaces=all_workspaces)
    w, h = _live_terminal_size(console)

    if once:
        console.print(
            render_watch_dashboard(
                snap,
                width=w,
                height=h,
                fullscreen=False,
            )
        )
        return snap

    last_poll = time.monotonic()
    last_size = (w, h)

    try:
        with Live(
            render_watch_dashboard(
                snap,
                width=last_size[0],
                height=last_size[1],
                fullscreen=True,
            ),
            console=console,
            screen=True,
            auto_refresh=False,
        ) as live:
            live.refresh()
            while True:
                time.sleep(0.15)
                now = time.monotonic()
                new_size = _live_terminal_size(console)
                need_poll = (now - last_poll) >= refresh_sec
                resized = new_size != last_size

                if need_poll:
                    snap = collect_watch_snapshot(service, ws, all_workspaces=all_workspaces)
                    last_poll = now
                if need_poll or resized:
                    last_size = new_size
                    live.update(
                        render_watch_dashboard(
                            snap,
                            width=last_size[0],
                            height=last_size[1],
                            fullscreen=True,
                        ),
                        refresh=True,
                    )
    except KeyboardInterrupt:
        pass
    return snap


# =============================================================================
# Threaded Inbox Tree Data Model (for Textual Sift TreeMail TUI)
# =============================================================================


@dataclass
class TreeNodeItem:
    node_id: str
    root_id: str
    depth: int  # 0 = thread/root row, 1+ = nested child reply/event
    category: str  # needs | tasks | jobs | reviews | leases | handoffs | knowledge | messages
    kind: str  # e.g. DECIDE, SPLIT, MERGE?, EDIT, VERIFY, REVIEW, TASK, MSG, HANDOFF, LOCK, EVID, DECISION
    badge_style: str  # ok | warn | err | info | purp | muted
    actor: str
    title: str
    subtitle: str = ""
    timestamp: str = ""
    thread_id: str | None = None
    message_id: str | None = None
    job_id: str | None = None
    evidence_id: str | None = None
    cli_hint: str = ""
    needs_you: bool = False
    is_unread: bool = False
    # Structured payload used by the full-width bottom reading pane
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class TreeThreadGroup:
    root_id: str
    priority_rank: int  # 0 = NEEDS YOU, 1 = ACTIVE/RUNNING, 2 = OPEN/HANDOFF, 3 = INFO/LEASES/LEDGER
    sort_ts: str
    categories: set[str]
    root: TreeNodeItem
    children: list[TreeNodeItem] = field(default_factory=list)


def format_relative_age(iso_ts: str | None) -> str:
    """Convert UTC ISO-8601 timestamp into compact human age (12s, 4m, 2h, 3d)."""
    if not iso_ts:
        return "-"
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        delta = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    except Exception:
        return iso_ts[11:16] if len(iso_ts) >= 16 else iso_ts
    if delta < 60:
        return f"{delta}s"
    if delta < 3600:
        return f"{delta // 60}m"
    if delta < 86400:
        return f"{delta // 3600}h"
    return f"{delta // 86400}d"


def _job_node_from_record(
    j: Any,
    *,
    root_id: str,
    depth: int,
    extra_children: list[TreeNodeItem] | None = None,
) -> TreeNodeItem:
    is_edit = j.job_type == "workspace_edit"
    if j.status == "failed" or j.verify_status in {"failed", "timeout", "error"}:
        kind = "FAILED"
        style = "err"
        needs = True
    elif is_edit and j.worktree_status == "ready_for_review":
        kind = "MERGE?"
        style = "ok"
        needs = True
    elif j.status in {"queued", "running"}:
        kind = "RUNNING" if j.status == "running" else "QUEUED"
        style = "info"
        needs = False
    elif j.reviewed_edit_job_id:
        kind = "PEER REV"
        style = "ok" if j.status == "completed" else "info"
        needs = False
    else:
        kind = "EDIT" if is_edit else "JOB"
        style = "purp" if is_edit else "info"
        needs = False

    me = f"{j.model or 'default'}/{j.effort or '-'}"
    parts: list[str] = [f"{j.target_agent} ({me})"]
    if is_edit:
        if j.worktree_branch:
            parts.append(f"branch {j.worktree_branch}")
        if j.changed_files:
            parts.append(f"{len(j.changed_files)} file(s)")
        if j.verify_status:
            parts.append(f"verify:{j.verify_status.upper()}")
    else:
        parts.append(j.status)
        if j.result_summary:
            first_line = j.result_summary.strip().splitlines()[0][:70]
            parts.append(first_line)

    cli = (
        f"sift worker diff {j.id}  |  sift worker merge {j.id}"
        if (is_edit and j.worktree_status == "ready_for_review")
        else f"sift worker jobs"
    )
    return TreeNodeItem(
        node_id=f"job:{j.id}",
        root_id=root_id,
        depth=depth,
        category="jobs",
        kind=kind,
        badge_style=style,
        actor=j.target_agent,
        title=f"{j.id} · {' · '.join(parts)}",
        subtitle=j.diff_summary or (j.error_message or ""),
        timestamp=j.updated_at or j.created_at,
        thread_id=j.thread_id,
        job_id=j.id,
        cli_hint=cli,
        needs_you=needs,
        is_unread=needs,
        detail={
            "type": "job",
            "job": j,
        },
    )


def _review_node_from_record(r: Any, *, root_id: str, depth: int) -> TreeNodeItem:
    d = r.digest
    if r.visibility_state == "sealed":
        kind = "SEALED"
        style = "warn"
        needs = False
        sub = f"Blind review ({len(r.submitted_reviewers)}/{len(r.reviewers)} submitted; waiting: {', '.join(r.pending_reviewers) or 'none'})"
    elif d and d.get("is_split"):
        kind = "SPLIT"
        style = "err"
        needs = True
        hs = d.get("convergent_hotspots") or []
        hs_txt = f" · hotspot: {hs[0]['path']}" if hs else ""
        sub = f"Split verdict · worst: {str(d.get('highest_severity', 'info')).upper()}{hs_txt}"
    elif d and d.get("has_high_severity"):
        kind = str(d.get("highest_severity", "HIGH")).upper()
        style = "err"
        needs = True
        sub = f"{d.get('outcome')} · max severity {kind}"
    else:
        kind = "REVIEW"
        style = "ok"
        needs = False
        sub = d["summary_text"].splitlines()[0] if d else f"{r.visibility_state} · {len(r.submissions)} submission(s)"

    return TreeNodeItem(
        node_id=f"rev:{r.id}",
        root_id=root_id,
        depth=depth,
        category="reviews",
        kind=kind,
        badge_style=style,
        actor=r.requested_by,
        title=f"{r.title} — {sub}",
        subtitle=r.problem_statement[:120],
        timestamp=r.updated_at or r.created_at,
        thread_id=r.thread_id,
        cli_hint=f"sift reviews show {r.id}",
        needs_you=needs,
        is_unread=needs,
        detail={"type": "review", "review": r},
    )


def collect_treemail_snapshot(
    service: SiftService,
    ws: ResolvedWorkspace,
    *,
    all_workspaces: bool = False,
) -> dict[str, Any]:
    """Build a unified, read-only threaded inbox tree snapshot for Sift TreeMail."""
    cfg = service.reload_config()
    admin_id = cfg.human_admin_id
    status = service.get_project_status(ws)
    agents = service.list_active_agents(ws)["sessions"]
    leases = service.list_file_leases(ws, active_only=True)["leases"]
    tasks = [
        t
        for t in service.list_tasks(ws, limit=40)["tasks"]
        if t.status not in {"completed", "cancelled"}
    ]
    jobs = service.list_dispatch_jobs(ws=None if all_workspaces else ws, limit=30)["jobs"]
    reviews = service.list_reviews(ws, actor=admin_id, status="open", limit=20)["reviews"]
    objections = service.list_objections(ws, status="open", limit=20)["objections"]
    escalations = service.list_escalations(ws, status="open", limit=20)["escalations"]
    handoffs = service.list_handoffs(ws, status="open", limit=15)["handoffs"]
    evidence = service.list_evidence(ws, limit=25)["evidence"]
    decisions = service.list_decisions(ws, limit=15)["decisions"]
    threads = service.list_threads(ws, limit=25)["threads"]

    # Unacknowledged admin message IDs (strictly read-only!)
    unack_msgs = service.read_inbox(
        ws, recipient=admin_id, unacknowledged_only=True, mark_read=False, limit=100
    )["messages"]
    unack_ids = {m.id for m in unack_msgs}

    try:
        sync_status = GitSyncService(service.paths, service.db, cfg).status(offline=True)
    except Exception:
        sync_status = {"enabled": False, "state": "unconfigured"}

    # Index peer review jobs by their parent edit job ID so they nest directly under the edit!
    peer_reviews_by_edit: dict[str, list[Any]] = {}
    for j in jobs:
        if j.reviewed_edit_job_id:
            peer_reviews_by_edit.setdefault(j.reviewed_edit_job_id, []).append(j)

    claimed_jobs: set[str] = set()
    claimed_reviews: set[str] = set()
    claimed_objections: set[str] = set()
    claimed_escalations: set[str] = set()
    claimed_handoffs: set[str] = set()
    claimed_evidence: set[str] = set()

    groups: list[TreeThreadGroup] = []

    def _append_job_with_peer(target_list: list[TreeNodeItem], job_rec: Any, root_id: str, depth: int) -> None:
        if job_rec.id in claimed_jobs:
            return
        claimed_jobs.add(job_rec.id)
        target_list.append(_job_node_from_record(job_rec, root_id=root_id, depth=depth))
        for pr in peer_reviews_by_edit.get(job_rec.id, []):
            if pr.id not in claimed_jobs:
                claimed_jobs.add(pr.id)
                target_list.append(_job_node_from_record(pr, root_id=root_id, depth=depth + 1))

    # 1. Conversation Threads (with nested messages, linked reviews, escalations, objections, jobs, handoffs, evidence)
    for th in threads:
        tid = th["id"]
        root_id = f"thr:{tid}"
        tdata = service.read_thread(ws, actor=admin_id, thread_id=tid, limit=30)
        msgs = tdata["messages"]
        children: list[TreeNodeItem] = []
        cats: set[str] = {"messages"}
        needs_you = False
        has_unread = False
        root_kind = "THREAD"
        root_style = "info"
        root_cli = f"sift thread {tid}"
        latest_ts = th.get("updated_at") or th.get("created_at") or ""

        # Attach linked escalations first (highest urgency)
        for esc in escalations:
            if esc.thread_id == tid:
                claimed_escalations.add(esc.id)
                needs_you = True
                has_unread = True
                root_kind = "DECIDE"
                root_style = "err"
                root_cli = f'sift escalations resolve {esc.id} --resolution "..."'
                cats.add("needs")
                children.append(
                    TreeNodeItem(
                        node_id=f"esc:{esc.id}",
                        root_id=root_id,
                        depth=1,
                        category="needs",
                        kind="DECIDE",
                        badge_style="err",
                        actor=esc.escalated_by,
                        title=f"Escalation: {esc.title} ({esc.priority})",
                        subtitle=esc.summary[:120],
                        timestamp=esc.updated_at,
                        thread_id=tid,
                        cli_hint=root_cli,
                        needs_you=True,
                        is_unread=True,
                        detail={"type": "escalation", "escalation": esc},
                    )
                )

        # Linked reviews
        for rev in reviews:
            if rev.thread_id == tid:
                claimed_reviews.add(rev.id)
                rnode = _review_node_from_record(rev, root_id=root_id, depth=1)
                cats.add("reviews")
                if rnode.needs_you:
                    needs_you = True
                    has_unread = True
                    cats.add("needs")
                    if root_kind == "THREAD":
                        root_kind = rnode.kind
                        root_style = rnode.badge_style
                        root_cli = rnode.cli_hint
                elif root_kind == "THREAD":
                    root_kind = rnode.kind
                    root_style = rnode.badge_style
                    root_cli = rnode.cli_hint
                children.append(rnode)

        # Linked objections
        for obj in objections:
            if obj.thread_id == tid:
                claimed_objections.add(obj.id)
                cats.add("reviews")
                if obj.severity in {"major", "critical", "blocker"}:
                    needs_you = True
                    cats.add("needs")
                children.append(
                    TreeNodeItem(
                        node_id=f"obj:{obj.id}",
                        root_id=root_id,
                        depth=1,
                        category="reviews",
                        kind="OBJECT",
                        badge_style="warn" if obj.severity != "blocker" else "err",
                        actor=obj.raised_by,
                        title=f"Objection ({obj.severity}): {obj.summary}",
                        subtitle=obj.rationale[:120],
                        timestamp=obj.updated_at,
                        thread_id=tid,
                        cli_hint=f'sift objections resolve {obj.id} --resolution "..."',
                        needs_you=obj.severity in {"critical", "blocker"},
                        detail={"type": "objection", "objection": obj},
                    )
                )

        # Linked dispatch jobs
        for j in jobs:
            if j.thread_id == tid and not j.reviewed_edit_job_id:
                _append_job_with_peer(children, j, root_id=root_id, depth=1)
                cats.add("jobs")
                if j.worktree_status == "ready_for_review" or j.status == "failed" or j.verify_status == "failed":
                    needs_you = True
                    cats.add("needs")
                    if root_kind == "THREAD":
                        root_kind = "MERGE?" if j.worktree_status == "ready_for_review" else "FAILED"
                        root_style = "ok" if root_kind == "MERGE?" else "err"
                        root_cli = f"sift worker diff {j.id}  |  sift worker merge {j.id}"

        # Linked handoffs
        for ho in handoffs:
            if ho.thread_id == tid:
                claimed_handoffs.add(ho.id)
                cats.add("handoffs")
                children.append(
                    TreeNodeItem(
                        node_id=f"ho:{ho.id}",
                        root_id=root_id,
                        depth=1,
                        category="handoffs",
                        kind="HANDOFF",
                        badge_style="ok",
                        actor=ho.created_by,
                        title=f"Handoff → {ho.target_agent or 'any'}: {ho.title}",
                        subtitle=ho.summary[:120],
                        timestamp=ho.created_at,
                        thread_id=tid,
                        cli_hint="sift handoffs latest --pickup",
                        detail={"type": "handoff", "handoff": ho},
                    )
                )

        # Messages in chronological order
        for m in msgs:
            is_unack = m.id in unack_ids
            if is_unack:
                has_unread = True
                if m.priority in {"high", "urgent"}:
                    needs_you = True
                    cats.add("needs")
                    if root_kind == "THREAD":
                        root_kind = "INBOX"
                        root_style = "warn"
            depth = 2 if m.parent_message_id else 1
            m_kind = {
                "dispatch_result": "RESULT",
                "review_digest": "DIGEST",
                "handoff": "HANDOFF",
            }.get(m.kind, "MSG")
            m_style = "warn" if m.kind == "review_digest" else ("purp" if m.kind == "dispatch_result" else "info")
            first_line = (m.subject or m.body).replace("\n", " ").strip()[:86]
            children.append(
                TreeNodeItem(
                    node_id=f"msg:{m.id}",
                    root_id=root_id,
                    depth=depth,
                    category="messages",
                    kind=m_kind,
                    badge_style=m_style,
                    actor=m.sender,
                    title=first_line,
                    subtitle=f"→ {', '.join(m.recipients)}",
                    timestamp=m.created_at,
                    thread_id=tid,
                    message_id=m.id,
                    cli_hint=f"sift thread {tid}",
                    needs_you=is_unack and m.priority in {"high", "urgent"},
                    is_unread=is_unack,
                    detail={"type": "message", "message": m, "thread_title": th.get("title", tid)},
                )
            )
            if m.created_at > latest_ts:
                latest_ts = m.created_at

        # Linked evidence snippets
        for ev in evidence:
            if ev.thread_id == tid:
                claimed_evidence.add(ev.id)
                cats.add("knowledge")
                children.append(
                    TreeNodeItem(
                        node_id=f"ev:{ev.id}",
                        root_id=root_id,
                        depth=1,
                        category="knowledge",
                        kind="EVID",
                        badge_style="info",
                        actor=ev.author,
                        title=f"📎 {ev.id} · {ev.title} ({ev.kind}, {ev.line_count}L)",
                        timestamp=ev.created_at,
                        thread_id=tid,
                        evidence_id=ev.id,
                        cli_hint=f"sift evidence show {ev.id}",
                        detail={"type": "evidence", "evidence": ev},
                    )
                )

        if not children:
            continue

        participants = sorted({c.actor for c in children if c.actor and c.actor != "system"})
        root_node = TreeNodeItem(
            node_id=root_id,
            root_id=root_id,
            depth=0,
            category="needs" if needs_you else "messages",
            kind=root_kind,
            badge_style=root_style,
            actor=",".join(participants[:2]) or th.get("created_by", "sift"),
            title=f"{th.get('title') or tid} ({len(children)})",
            subtitle=f"Thread {tid} · participants: {', '.join(participants) or '-'}",
            timestamp=latest_ts,
            thread_id=tid,
            cli_hint=root_cli,
            needs_you=needs_you,
            is_unread=has_unread,
            detail={
                "type": "thread",
                "thread": th,
                "messages": msgs,
                "participants": participants,
            },
        )
        groups.append(
            TreeThreadGroup(
                root_id=root_id,
                priority_rank=0 if needs_you else 1,
                sort_ts=latest_ts,
                categories=cats,
                root=root_node,
                children=children,
            )
        )

    # 2. Standalone Open Escalations
    for esc in escalations:
        if esc.id in claimed_escalations:
            continue
        root_id = f"esc:{esc.id}"
        node = TreeNodeItem(
            node_id=root_id,
            root_id=root_id,
            depth=0,
            category="needs",
            kind="DECIDE",
            badge_style="err",
            actor=esc.escalated_by,
            title=f"Escalation: {esc.title}",
            subtitle=esc.summary[:120],
            timestamp=esc.updated_at,
            thread_id=esc.thread_id,
            cli_hint=f'sift escalations resolve {esc.id} --resolution "..."',
            needs_you=True,
            is_unread=True,
            detail={"type": "escalation", "escalation": esc},
        )
        groups.append(TreeThreadGroup(root_id=root_id, priority_rank=0, sort_ts=esc.updated_at, categories={"needs"}, root=node))

    # 3. Standalone Blind/Open Reviews
    for rev in reviews:
        if rev.id in claimed_reviews:
            continue
        root_id = f"rev:{rev.id}"
        node = _review_node_from_record(rev, root_id=root_id, depth=0)
        cats = {"reviews"} | ({"needs"} if node.needs_you else set())
        groups.append(
            TreeThreadGroup(
                root_id=root_id,
                priority_rank=0 if node.needs_you else 1,
                sort_ts=rev.updated_at,
                categories=cats,
                root=node,
            )
        )

    # 4. Open / Active Tasks (with any linked dispatch jobs + peer reviews nested underneath!)
    jobs_by_task: dict[str, list[Any]] = {}
    for j in jobs:
        if j.task_id and j.id not in claimed_jobs and not j.reviewed_edit_job_id:
            jobs_by_task.setdefault(j.task_id, []).append(j)

    for tk in tasks:
        root_id = f"tsk:{tk.id}"
        tk_children: list[TreeNodeItem] = []
        cats = {"tasks"}
        needs = tk.status == "blocked"
        for j in jobs_by_task.get(tk.id, []):
            _append_job_with_peer(tk_children, j, root_id=root_id, depth=1)
            cats.add("jobs")
            if j.worktree_status == "ready_for_review" or j.status == "failed" or j.verify_status == "failed":
                needs = True
                cats.add("needs")
        for ev in evidence:
            if ev.task_id == tk.id and ev.id not in claimed_evidence:
                claimed_evidence.add(ev.id)
                cats.add("knowledge")
                tk_children.append(
                    TreeNodeItem(
                        node_id=f"ev:{ev.id}",
                        root_id=root_id,
                        depth=1,
                        category="knowledge",
                        kind="EVID",
                        badge_style="info",
                        actor=ev.author,
                        title=f"📎 {ev.id} · {ev.title} ({ev.kind}, {ev.line_count}L)",
                        timestamp=ev.created_at,
                        evidence_id=ev.id,
                        cli_hint=f"sift evidence show {ev.id}",
                        detail={"type": "evidence", "evidence": ev},
                    )
                )

        if tk.status == "blocked":
            kind, style = "BLOCKED", "err"
            cats.add("needs")
        elif tk.status == "in_progress":
            kind, style = "ACTIVE", "ok"
        elif tk.status == "assigned":
            kind, style = "ASSIGNED", "info"
        else:
            kind, style = "TASK", "muted"

        prio_rank = 0 if needs else (1 if tk.status in {"in_progress", "assigned"} or tk_children else 2)
        root_node = TreeNodeItem(
            node_id=root_id,
            root_id=root_id,
            depth=0,
            category="needs" if needs else "tasks",
            kind=kind,
            badge_style=style,
            actor=tk.owner or "open",
            title=tk.title + (f" ({len(tk_children)} linked)" if tk_children else ""),
            subtitle=tk.blocked_reason or tk.description[:120],
            timestamp=tk.updated_at,
            cli_hint=f"sift tasks history {tk.id}",
            needs_you=needs,
            is_unread=needs,
            detail={"type": "task", "task": tk},
        )
        groups.append(
            TreeThreadGroup(
                root_id=root_id,
                priority_rank=prio_rank,
                sort_ts=tk.updated_at,
                categories=cats,
                root=root_node,
                children=tk_children,
            )
        )

    # 5. Standalone Dispatch Jobs (not linked to any thread or open task)
    for j in jobs:
        if j.id in claimed_jobs or j.reviewed_edit_job_id:
            continue
        root_id = f"job:{j.id}"
        claimed_jobs.add(j.id)
        root_node = _job_node_from_record(j, root_id=root_id, depth=0)
        j_children: list[TreeNodeItem] = []
        for pr in peer_reviews_by_edit.get(j.id, []):
            if pr.id not in claimed_jobs:
                claimed_jobs.add(pr.id)
                j_children.append(_job_node_from_record(pr, root_id=root_id, depth=1))
        cats = {"jobs"} | ({"needs"} if root_node.needs_you else set())
        groups.append(
            TreeThreadGroup(
                root_id=root_id,
                priority_rank=0 if root_node.needs_you else 1,
                sort_ts=j.updated_at or j.created_at,
                categories=cats,
                root=root_node,
                children=j_children,
            )
        )

    # 6. Standalone Open Handoffs
    for ho in handoffs:
        if ho.id in claimed_handoffs:
            continue
        root_id = f"ho:{ho.id}"
        node = TreeNodeItem(
            node_id=root_id,
            root_id=root_id,
            depth=0,
            category="handoffs",
            kind="HANDOFF",
            badge_style="ok",
            actor=ho.created_by,
            title=f"{ho.title} [{ho.git_branch or 'no-branch'}]",
            subtitle=f"{ho.machine_label or ho.source_os or '-'} → {ho.target_agent or 'any'}",
            timestamp=ho.created_at,
            cli_hint="sift handoffs latest --pickup",
            needs_you=False,
            detail={"type": "handoff", "handoff": ho},
        )
        groups.append(
            TreeThreadGroup(
                root_id=root_id,
                priority_rank=1,
                sort_ts=ho.created_at,
                categories={"handoffs"},
                root=node,
            )
        )

    # 7. Active File Leases Group
    if leases:
        root_id = "grp:leases"
        owners = sorted({le.owner for le in leases})
        lease_children = [
            TreeNodeItem(
                node_id=f"lse:{le.id}",
                root_id=root_id,
                depth=1,
                category="leases",
                kind="LOCK",
                badge_style="warn",
                actor=le.owner,
                title=le.file_path,
                subtitle=le.purpose or f"expires {le.expires_at}",
                timestamp=le.acquired_at,
                cli_hint="sift status",
                detail={"type": "lease", "lease": le},
            )
            for le in leases
        ]
        groups.append(
            TreeThreadGroup(
                root_id=root_id,
                priority_rank=2,
                sort_ts=leases[0].acquired_at,
                categories={"leases"},
                root=TreeNodeItem(
                    node_id=root_id,
                    root_id=root_id,
                    depth=0,
                    category="leases",
                    kind="LEASES",
                    badge_style="warn",
                    actor=",".join(owners[:2]),
                    title=f"Active File Leases ({len(leases)}) — held by {', '.join(owners)}",
                    timestamp=leases[0].acquired_at,
                    cli_hint="sift status",
                    detail={"type": "leases_summary", "leases": leases},
                ),
                children=lease_children,
            )
        )

    # 8. Decisions & Standalone Evidence Ledger Group
    standalone_ev = [ev for ev in evidence if ev.id not in claimed_evidence]
    if decisions or standalone_ev:
        root_id = "grp:knowledge"
        k_children: list[TreeNodeItem] = []
        for dec in decisions[:8]:
            k_children.append(
                TreeNodeItem(
                    node_id=f"dec:{dec.id}",
                    root_id=root_id,
                    depth=1,
                    category="knowledge",
                    kind="DECISION",
                    badge_style="purp" if dec.status == "approved" else "muted",
                    actor=dec.approved_by or dec.proposed_by,
                    title=f"{dec.title} ({dec.status})",
                    timestamp=dec.approved_at or dec.created_at,
                    cli_hint="sift decisions list",
                    detail={"type": "decision", "decision": dec},
                )
            )
        for ev in standalone_ev[:10]:
            k_children.append(
                TreeNodeItem(
                    node_id=f"ev:{ev.id}",
                    root_id=root_id,
                    depth=1,
                    category="knowledge",
                    kind="EVID",
                    badge_style="info",
                    actor=ev.author,
                    title=f"📎 {ev.id} · {ev.title} ({ev.kind}, {ev.line_count}L)",
                    timestamp=ev.created_at,
                    evidence_id=ev.id,
                    cli_hint=f"sift evidence show {ev.id}",
                    detail={"type": "evidence", "evidence": ev},
                )
            )
        latest_k = max((c.timestamp for c in k_children), default="")
        groups.append(
            TreeThreadGroup(
                root_id=root_id,
                priority_rank=3,
                sort_ts=latest_k,
                categories={"knowledge"},
                root=TreeNodeItem(
                    node_id=root_id,
                    root_id=root_id,
                    depth=0,
                    category="knowledge",
                    kind="LEDGER",
                    badge_style="purp",
                    actor="sift",
                    title=f"Decisions ({len(decisions)}) & Evidence Snippets ({len(standalone_ev)})",
                    timestamp=latest_k,
                    cli_hint="sift evidence list",
                    detail={"type": "knowledge_summary", "decisions": decisions, "evidence": standalone_ev},
                ),
                children=k_children,
            )
        )

    # Sort groups: NEEDS YOU first, then ACTIVE, then OPEN, newest updated first within each bucket
    groups.sort(key=lambda g: (g.priority_rank, g.sort_ts), reverse=False)
    # Within same priority_rank, newest sort_ts first
    groups.sort(key=lambda g: g.sort_ts, reverse=True)
    groups.sort(key=lambda g: g.priority_rank)

    # Compute lease counts per agent for header peer chips
    leases_by_owner: dict[str, int] = {}
    for le in leases:
        leases_by_owner[le.owner] = leases_by_owner.get(le.owner, 0) + 1

    return {
        "captured_at": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        "workspace": {
            "workspace_id": ws.workspace_id,
            "project_name": ws.project_name,
            "workspace_path": str(ws.workspace_path),
        },
        "all_workspaces": all_workspaces,
        "admin_id": admin_id,
        "worker": status["worker"],
        "counts": status["counts"],
        "sync": sync_status,
        "agents": agents,
        "leases_by_owner": leases_by_owner,
        "groups": groups,
        "needs_you_count": sum(1 for g in groups if "needs" in g.categories),
    }
