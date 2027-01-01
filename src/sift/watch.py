"""Responsive live Rich terminal monitor (`sift watch`) for Sift multi-agent activity."""

from __future__ import annotations

import shutil
import time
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
    inbox = service.read_inbox(ws, recipient=admin_id, unacknowledged_only=True, limit=10)["messages"]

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
