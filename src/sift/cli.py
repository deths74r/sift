"""Human Administrator CLI (`sift`) powered by Typer and Rich with full --json output support."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from sift.config import ALLOWED_PROVIDERS, load_config, save_config
from sift.errors import ErrorCode, SiftError
from sift.installers import (
    SUPPORTED_CLIENTS,
    inspect_client_configs,
    install_claude_code_hooks,
    install_client_config,
    install_systemd_unit,
    install_windows_worker_task,
    uninstall_client_config,
)
from sift.logging_utils import configure_logging
from sift.models import error_envelope, ok_envelope, serialize_data
from sift.paths import check_private_permissions, resolve_paths
from sift.service import SiftService, is_pid_alive
from sift.subprocess_utils import (
    ensure_headless_stdio,
    hidden_subprocess_kwargs,
    resolve_windowless_python,
)
from sift.sync import GitSyncService, install_sync_hooks
from sift.worker import DispatchWorker
from sift.workspace import ResolvedWorkspace, canonicalize_path, compute_workspace_id

ensure_headless_stdio()

console = Console()
err_console = Console(stderr=True)

SIFT_ASCII_BANNER = (
    "   o   o   o      ███████╗██╗███████╗████████╗\n"
    "  \\::://\\:::/     ██╔════╝██║██╔════╝╚══██╔══╝\n"
    "   \\:+:+:+:/      ███████╗██║█████╗     ██║\n"
    "    \\:+:+:/       ╚════██║██║██╔══╝     ██║\n"
    "     | : |        ███████║██║██║        ██║\n"
    "       *          ╚══════╝╚═╝╚═╝        ╚═╝\n"
    "                  [ LOCAL-FIRST MULTI-AGENT MCP // SYS.03 ]"
)

app = typer.Typer(
    name="sift",
    help="Sift: local-first, vendor-independent multi-agent MCP collaboration CLI.",
    no_args_is_help=True,
)
tasks_app = typer.Typer(help="Manage tasks and audit history.")
reviews_app = typer.Typer(help="Inspect and reveal peer reviews.")
objections_app = typer.Typer(help="Inspect and resolve technical objections.")
decisions_app = typer.Typer(help="Inspect, record, approve, and supersede architectural decisions.")
escalations_app = typer.Typer(help="Inspect and resolve human escalations.")
models_app = typer.Typer(help="Discover, sync, and profile local models across providers.")
worker_app = typer.Typer(help="Manage the background dispatch worker and isolated worktree edits.")
sync_app = typer.Typer(help="Sync Sift SQLite state across OS boots or machines via a private Git repo.")
handoffs_app = typer.Typer(help="Create, inspect, and pick up structured cross-agent / cross-OS handoffs.")
evidence_app = typer.Typer(help="Attach, list, and inspect reusable text evidence snippets (logs, diffs, benchmarks).")
workspace_app = typer.Typer(help="Configure trusted per-workspace verification and staleness settings (human-admin only).")

app.add_typer(tasks_app, name="tasks")
app.add_typer(reviews_app, name="reviews")
app.add_typer(objections_app, name="objections")
app.add_typer(decisions_app, name="decisions")
app.add_typer(escalations_app, name="escalations")
app.add_typer(models_app, name="models")
app.add_typer(worker_app, name="worker")
app.add_typer(sync_app, name="sync")
app.add_typer(handoffs_app, name="handoffs")
app.add_typer(evidence_app, name="evidence")
app.add_typer(workspace_app, name="workspace")


@dataclass
class CLIContext:
    db_override: Path | None
    config_override: Path | None
    workspace_path: Path
    json_output: bool

    def make_service(self) -> SiftService:
        paths = resolve_paths(db_override=self.db_override, config_override=self.config_override)
        configure_logging(log_file=paths.log_path, stderr=False)
        return SiftService(paths=paths)

    def resolved_workspace(self) -> ResolvedWorkspace:
        ws = canonicalize_path(self.workspace_path)
        return ResolvedWorkspace(
            workspace_id=compute_workspace_id(ws),
            workspace_path=ws,
            project_name=ws.name or str(ws),
        )


def _get_cli_ctx(ctx: typer.Context) -> CLIContext:
    obj = ctx.obj
    if isinstance(obj, CLIContext):
        return obj
    return CLIContext(None, None, Path.cwd(), False)


def _emit(cli: CLIContext, data: Any, rich_render=None) -> None:
    if cli.json_output:
        typer.echo(json.dumps(ok_envelope(data), indent=2, ensure_ascii=False))
    elif rich_render is not None:
        rich_render(data)
    else:
        typer.echo(json.dumps(serialize_data(data), indent=2, ensure_ascii=False))


def _handle_error(cli: CLIContext, exc: SiftError) -> None:
    if cli.json_output:
        typer.echo(json.dumps(error_envelope(exc.code, exc.message, exc.details), indent=2))
    else:
        err_console.print(f"[bold red]{exc.code}[/bold red]: {exc.message}")
    raise typer.Exit(code=1)


@app.callback()
def main_callback(
    ctx: typer.Context,
    db: Path | None = typer.Option(None, "--db", help="Override SQLite database path."),
    config: Path | None = typer.Option(None, "--config", help="Override config.json path."),
    workspace: Path | None = typer.Option(None, "--workspace", "-w", help="Workspace directory."),
    json_out: bool = typer.Option(False, "--json", help="Emit structured JSON output."),
) -> None:
    ctx.obj = CLIContext(
        db_override=db,
        config_override=config,
        workspace_path=(workspace or Path.cwd()).expanduser().resolve(),
        json_output=json_out,
    )


# =============================================================================
# Core Status, Agents, Inbox & Threads
# =============================================================================


@app.command("banner")
def cmd_banner(ctx: typer.Context) -> None:
    """Display the Sift phosphor-green ASCII terminal banner."""
    cli = _get_cli_ctx(ctx)
    _emit(cli, {"banner": SIFT_ASCII_BANNER}, lambda _: console.print(f"[bold #00FF66]{SIFT_ASCII_BANNER}[/bold #00FF66]"))


@app.command("status")
def cmd_status(ctx: typer.Context) -> None:
    """Show workspace collaboration status and worker state."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.get_project_status(cli.resolved_workspace())
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title=f"Sift Status — {d['project_name']}")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="bold")
        for k, v in d["counts"].items():
            table.add_row(k, str(v))
        table.add_row("worker_enabled", str(d["worker"]["enabled"]))
        table.add_row("worker_running", str(d["worker"]["running"]))
        console.print(table)

    _emit(cli, data, _render)


@app.command("briefing")
def cmd_briefing(
    ctx: typer.Context,
    agent: str | None = typer.Option(None, "--agent", "-a", help="Agent identity (defaults to human admin)."),
) -> None:
    """Show a one-call orientation briefing (context, open handoff, inbox, tasks, decisions, leases, jobs)."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        target = agent or svc.config.human_admin_id
        data = svc.get_briefing(cli.resolved_workspace(), agent_id=target)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        c = d["counts"]
        lines = [
            f"Agent: [cyan]{d['agent_id']}[/cyan] | Project: [bold]{d['workspace']['project_name']}[/bold]",
            f"Unread msgs: {c['unacknowledged_messages']} | My tasks: {c['my_tasks']} | Open tasks: {c['open_unclaimed_tasks']} | Pending reviews: {c['pending_reviews']} | Ready edits: {c['ready_edit_jobs']} | Active leases: {c['active_file_leases']}",
        ]
        ho = d.get("latest_handoff")
        if ho is not None:
            extra = c.get("other_open_handoffs_count", 0)
            extra_s = f" (+{extra} other open)" if extra else ""
            lines.append(
                f"Latest handoff: [green]{ho.id}[/green] — {ho.title} (from {ho.created_by}, branch={ho.git_branch or 'n/a'}){extra_s}"
            )
            if getattr(ho, "needs_human", None):
                lines.append(f"  [yellow]Needs from you:[/yellow] {ho.needs_human}")
        if d["project_context"].get("summary"):
            lines.append(f"Context: {d['project_context']['summary'][:160]}")
        console.print(Panel("\n".join(lines), title="Sift Briefing"))
        if d["unacknowledged_messages"]:
            t = Table(title="Unacknowledged Messages")
            t.add_column("ID", style="dim")
            t.add_column("From", style="cyan")
            t.add_column("Summary")
            for m in d["unacknowledged_messages"]:
                t.add_row(m["id"], m["sender"], (m["subject"] or m["body"]).replace("\n", " ")[:90])
            console.print(t)
        if d["notable_jobs"]:
            jt = Table(title="Notable Dispatch Jobs")
            jt.add_column("ID", style="dim")
            jt.add_column("Agent", style="cyan")
            jt.add_column("Status")
            jt.add_column("Worktree")
            jt.add_column("Verify")
            jt.add_column("Peer Review")
            for j in d["notable_jobs"]:
                jt.add_row(
                    j["id"],
                    j["target_agent"],
                    j["status"],
                    j.get("worktree_status") or "-",
                    j.get("verify_status") or "-",
                    j.get("peer_review_job_id") or "-",
                )
            console.print(jt)

    _emit(cli, data, _render)


def _resolve_sift_watch_binary() -> str | None:
    """Locate the native Rust + GPUI `sift-watch` executable on PATH, in ~/.cargo/bin, or local build."""
    import shutil

    found = shutil.which("sift-watch")
    if found:
        return str(Path(found).resolve())

    exe_name = "sift-watch.exe" if os.name == "nt" else "sift-watch"
    candidates = [
        Path.home() / ".cargo" / "bin" / exe_name,
        Path(__file__).resolve().parents[2] / "watch-gui" / "target" / "release" / exe_name,
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand.resolve())
    return None


@app.command("watch")
def cmd_watch(
    ctx: typer.Context,
    demo: bool = typer.Option(False, "--demo", help="Launch Sift Watch in offline Demo Preview mode."),
    theme: str | None = typer.Option(
        None,
        "--theme",
        help="Optional starting Clarity theme (ClarityDark, ClarityLight, ClarityDarkProtan, etc.).",
    ),
    all_workspaces: bool = typer.Option(
        False,
        "--all-workspaces",
        help="Show all workspaces instead of filtering to the current --workspace.",
    ),
    wait: bool = typer.Option(False, "--wait", help="Wait for the Sift Watch window to close before returning."),
) -> None:
    """Launch the read-only Rust + GPUI desktop watcher (`sift-watch`)."""
    import subprocess

    cli = _get_cli_ctx(ctx)
    binary = _resolve_sift_watch_binary()
    if not binary:
        msg = (
            "Native `sift-watch` desktop binary was not found on PATH or in ~/.cargo/bin. "
            "Build and install it with: cd watch-gui && cargo install --path ."
        )
        if cli.json_output:
            _emit(cli, {"launched": False, "binary": None, "error": msg})
        else:
            console.print(f"[red]Error:[/red] {msg}")
        raise typer.Exit(code=1)

    argv: list[str] = [binary]
    if cli.db_override:
        argv.extend(["--db", str(Path(cli.db_override).expanduser().resolve())])
    if not all_workspaces and cli.workspace_path:
        argv.extend(["--workspace", str(cli.resolved_workspace().workspace_path)])
    if demo:
        argv.append("--demo")
    if theme:
        argv.extend(["--theme", theme])

    if wait:
        proc = subprocess.run(argv, check=False)
        if cli.json_output:
            _emit(cli, {"launched": True, "binary": binary, "argv": argv, "exit_code": proc.returncode})
        raise typer.Exit(code=proc.returncode)

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(argv, **popen_kwargs)
    if cli.json_output:
        _emit(cli, {"launched": True, "binary": binary, "pid": proc.pid, "argv": argv})
    else:
        console.print(f"[green]Launched Sift Watch[/green] (pid {proc.pid}): {binary}")


@handoffs_app.command("list")
def cmd_handoffs_list(
    ctx: typer.Context,
    status: str | None = typer.Option(None, "--status", help="open | picked_up | superseded"),
    target: str | None = typer.Option(None, "--target", help="Filter by target agent."),
    limit: int = typer.Option(20, "--limit"),
) -> None:
    """List structured handoff packets in this workspace."""
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    data = svc.list_handoffs(cli.resolved_workspace(), status=status, target_agent=target, limit=limit)

    def _render(d: dict[str, Any]) -> None:
        t = Table(title="Structured Handoffs")
        t.add_column("ID", style="dim")
        t.add_column("From -> To", style="cyan")
        t.add_column("OS / Label")
        t.add_column("Branch")
        t.add_column("Status")
        t.add_column("Title")
        for h in d["handoffs"]:
            t.add_row(
                h.id,
                f"{h.created_by} -> {h.target_agent or 'any'}",
                h.machine_label or h.source_os or "-",
                h.git_branch or "-",
                h.status,
                h.title,
            )
        console.print(t)

    _emit(cli, data, _render)


@handoffs_app.command("latest")
def cmd_handoffs_latest(
    ctx: typer.Context,
    target: str | None = typer.Option(None, "--target", help="Target agent (defaults to human admin)."),
    handoff_id: str | None = typer.Option(None, "--id", help="Fetch a specific handoff ID."),
    branch: str | None = typer.Option(None, "--branch", help="Prefer open handoffs from this git branch."),
    include_picked_up: bool = typer.Option(False, "--include-picked-up"),
    pickup: bool = typer.Option(False, "--pickup", help="Mark the handoff as picked up."),
) -> None:
    """Show the latest open handoff packet for this workspace."""
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    actor = target or svc.config.human_admin_id
    ho = svc.get_latest_handoff(
        cli.resolved_workspace(),
        actor=actor,
        target_agent=actor,
        handoff_id=handoff_id,
        git_branch=branch,
        include_picked_up=include_picked_up,
        mark_picked_up=pickup,
    )

    def _render(h: Any) -> None:
        if h is None:
            console.print("[dim]No matching handoff found.[/dim]")
            return
        lines = [
            f"From: [cyan]{h.created_by}[/cyan] -> [cyan]{h.target_agent or 'any'}[/cyan] | Status: {h.status}",
            f"Origin: {h.machine_label or h.source_os or '-'} | Branch: {h.git_branch or '-'} @ {(h.git_commit_sha or '')[:12] or '-'}",
            "",
            h.summary,
        ]
        if h.needs_human:
            lines.append(f"\n[yellow]Needs from you:[/yellow] {h.needs_human}")
        if h.files_touched:
            lines.append("\nFiles touched: " + ", ".join(h.files_touched))
        if h.blockers:
            lines.append("\nBlockers:\n" + "\n".join(f"- {b}" for b in h.blockers))
        if h.next_steps:
            lines.append("\nNext steps:\n" + "\n".join(f"- {s}" for s in h.next_steps))
        console.print(Panel("\n".join(lines), title=f"Handoff {h.id} — {h.title}"))

    _emit(cli, ho, _render)


@handoffs_app.command("create")
def cmd_handoffs_create(
    ctx: typer.Context,
    title: str = typer.Option(..., "--title", "-t"),
    summary: str = typer.Option(..., "--summary", "-s", help="Plain-English outcome summary (no naked IDs)."),
    needs_human: str | None = typer.Option(None, "--needs-human", help="One concrete decision or action needed from the human."),
    target: str | None = typer.Option(None, "--target", help="Target agent (antigravity|claude|codex|opencode|any)."),
    next_step: list[str] = typer.Option([], "--next-step", help="Repeatable next step."),
    blocker: list[str] = typer.Option([], "--blocker", help="Repeatable blocker."),
    file_touched: list[str] = typer.Option([], "--file", help="Repeatable touched file path."),
) -> None:
    """Create a structured handoff packet for another agent or OS boot."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        ho = svc.create_handoff(
            ws=cli.resolved_workspace(),
            actor=svc.config.human_admin_id,
            title=title,
            summary=summary,
            needs_human=needs_human,
            target_agent=target,
            files_touched=file_touched or None,
            blockers=blocker or None,
            next_steps=next_step or None,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, ho, lambda h: console.print(f"[green]Created handoff[/green] {h.id} ({h.title})"))


@evidence_app.command("list")
def cmd_evidence_list(
    ctx: typer.Context,
    kind: str | None = typer.Option(None, "--kind", help="log|stack_trace|diff|benchmark|test_output|command_output|code_excerpt|note"),
    tag: str | None = typer.Option(None, "--tag"),
    query: str | None = typer.Option(None, "--query", "-q"),
    limit: int = typer.Option(30, "--limit"),
) -> None:
    """List reusable evidence snippets in this workspace."""
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    data = svc.list_evidence(cli.resolved_workspace(), kind=kind, tag=tag, query=query, limit=limit)

    def _render(d: dict[str, Any]) -> None:
        t = Table(title="Evidence Snippets")
        t.add_column("ID", style="dim")
        t.add_column("Kind", style="cyan")
        t.add_column("Author")
        t.add_column("OS / Label")
        t.add_column("Lines / Size")
        t.add_column("Title")
        for ev in d["evidence"]:
            t.add_row(
                ev.id,
                ev.kind,
                ev.author,
                ev.machine_label or ev.source_os or "-",
                f"{ev.line_count}L / {ev.byte_size}B",
                ev.title,
            )
        console.print(t)

    _emit(cli, data, _render)


@evidence_app.command("show")
def cmd_evidence_show(
    ctx: typer.Context,
    evidence_id: str,
    start_line: int = typer.Option(1, "--start-line"),
    max_lines: int = typer.Option(200, "--max-lines"),
    query: str | None = typer.Option(None, "--query", "-q"),
) -> None:
    """Inspect a reusable evidence snippet (with optional line range or substring filter)."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.get_evidence(
            cli.resolved_workspace(),
            evidence_id=evidence_id,
            start_line=start_line,
            max_lines=max_lines,
            query=query,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        ev = d["evidence"]
        sl = d["slice"]
        meta = (
            f"Kind: [cyan]{ev.kind}[/cyan] | Author: {ev.author} | Origin: {ev.machine_label or ev.source_os or '-'}\n"
            f"Lines: {sl['start_line']}-{sl['end_line']} of {sl['total_lines']} (truncated={sl['truncated']}) | SHA-256: {ev.sha256[:12]}"
        )
        if ev.command:
            meta += f"\nCommand: `{ev.command}` (exit={ev.exit_code})"
        if ev.tags:
            meta += f"\nTags: {', '.join(ev.tags)}"
        console.print(Panel(meta, title=f"Evidence {ev.id} — {ev.title}"))
        if sl["content"]:
            typer.echo(sl["content"])

    _emit(cli, data, _render)


@evidence_app.command("add")
def cmd_evidence_add(
    ctx: typer.Context,
    kind: str = typer.Option("log", "--kind", "-k"),
    title: str = typer.Option(..., "--title", "-t"),
    content: str | None = typer.Option(None, "--content", "-c", help="Inline text content."),
    file: Path | None = typer.Option(None, "--file", "-f", help="Read snippet content from a local text file."),
    command: str | None = typer.Option(None, "--command"),
    exit_code: int | None = typer.Option(None, "--exit-code"),
    tag: list[str] = typer.Option([], "--tag", help="Repeatable tag."),
) -> None:
    """Attach a reusable text evidence snippet (up to 128 KiB, SHA-256 deduplicated)."""
    cli = _get_cli_ctx(ctx)
    try:
        if file is not None:
            raw_content = file.expanduser().read_text(encoding="utf-8", errors="replace")
        elif content is not None:
            raw_content = content
        else:
            raise SiftError(ErrorCode.VALIDATION_ERROR, "Provide either --content or --file.")
        svc = cli.make_service()
        data = svc.attach_evidence(
            ws=cli.resolved_workspace(),
            actor=svc.config.human_admin_id,
            kind=kind,
            title=title,
            content=raw_content,
            command=command,
            exit_code=exit_code,
            tags=tag or None,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(
        cli,
        data,
        lambda d: console.print(
            f"[green]{'Deduplicated' if d['deduplicated'] else 'Attached'} evidence[/green] "
            f"{d['evidence'].id} ({d['evidence'].line_count}L / {d['evidence'].byte_size}B)"
        ),
    )


@app.command("agents")
def cmd_agents(
    ctx: typer.Context,
    stale_after: int = typer.Option(300, "--stale-after", help="Active window in seconds."),
) -> None:
    """List active agent sessions in this workspace."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.list_active_agents(cli.resolved_workspace(), stale_after_seconds=stale_after)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title=f"Active Agents — {d['project_name']}")
        table.add_column("Agent")
        table.add_column("Session")
        table.add_column("Status")
        table.add_column("PID")
        table.add_column("Last Heartbeat")
        for s in d["sessions"]:
            table.add_row(s.agent_id, s.session_id, s.status, str(s.pid or "-"), s.last_heartbeat_at)
        console.print(table)

    _emit(cli, data, _render)


@app.command("inbox")
def cmd_inbox(
    ctx: typer.Context,
    recipient: str | None = typer.Option(None, "--recipient", "-r", help="Recipient (defaults to human admin)."),
    unread_only: bool = typer.Option(False, "--unread-only"),
    unacked_only: bool = typer.Option(False, "--unacknowledged-only"),
    limit: int = typer.Option(50, "--limit"),
) -> None:
    """Read inbox messages."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        target = recipient or svc.config.human_admin_id
        data = svc.read_inbox(
            cli.resolved_workspace(),
            recipient=target,
            unread_only=unread_only,
            unacknowledged_only=unacked_only,
            mark_read=False,
            limit=limit,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title=f"Inbox for {d['recipient']} ({d['total']} total)")
        table.add_column("ID", style="dim")
        table.add_column("Thread")
        table.add_column("From", style="cyan")
        table.add_column("Priority")
        table.add_column("Subject / Body")
        table.add_column("Ack")
        for m in d["messages"]:
            preview = (m.subject or m.body).replace("\n", " ")[:70]
            table.add_row(m.id, m.thread_id, m.sender, m.priority, preview, "yes" if m.acknowledged_at else "no")
        console.print(table)

    _emit(cli, data, _render)


@app.command("inbox-brief")
def cmd_inbox_brief(
    ctx: typer.Context,
    agent: str = typer.Option(..., "--agent", "-a", help="Agent identity to check (antigravity | claude | codex | opencode)."),
    quiet_if_empty: bool = typer.Option(
        True,
        "--quiet-if-empty/--show-empty",
        help="Emit zero output when no unacknowledged messages or notable jobs exist (ideal for hooks).",
    ),
) -> None:
    """Fast check of unacknowledged Sift messages and pending/ready dispatch jobs for client hooks."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.get_inbox_brief(cli.resolved_workspace(), agent_id=agent)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    if cli.json_output:
        _emit(cli, data)
        return

    if not data["has_updates"]:
        if not quiet_if_empty:
            typer.echo(f"[Sift] No pending messages or dispatch updates for {agent}.")
        return

    lines = [
        f"[Sift] Pending updates for `{agent}` in `{data['project_name']}` "
        f"({len(data['unacknowledged_messages'])} unacknowledged message(s), "
        f"{len(data['notable_jobs'])} active/ready job(s)):"
    ]
    for m in data["unacknowledged_messages"]:
        lines.append(f"  - {m['id']} from {m['sender']} ({m['priority']}): {m['preview']}")
    for j in data["notable_jobs"]:
        me = f"{j['model'] or 'default'}/{j['effort'] or '-'}"
        wt = f" [{j['worktree_status']} on {j['worktree_branch']}]" if j.get("worktree_status") else ""
        lines.append(f"  - {j['id']} ({j['target_agent']} {me}, {j['job_type']}): {j['status']}{wt}")
    lines.append(
        "Call `read_inbox(unacknowledged_only=True)`, `get_dispatch_job(job_id)`, or `get_edit_diff(job_id)` to review."
    )
    typer.echo("\n".join(lines))


@app.command("install-hooks")
def cmd_install_hooks(
    ctx: typer.Context,
    client: str = typer.Option("claude", "--client", help="Client to configure auto-check hooks for (claude)."),
    apply: bool = typer.Option(False, "--apply", help="Apply hook changes (creates backup). Defaults to dry-run."),
    remove: bool = typer.Option(False, "--remove", help="Remove Sift hooks."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview changes without writing."),
) -> None:
    """Install automatic Sift inbox/job check-in hooks (e.g. Claude Code SessionStart & UserPromptSubmit)."""
    cli = _get_cli_ctx(ctx)
    if client != "claude":
        _handle_error(cli, SiftError(ErrorCode.VALIDATION_ERROR, "Currently supported hook client: claude"))
        return
    do_apply = apply and not dry_run
    try:
        data = install_claude_code_hooks(apply=do_apply, remove=remove)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(
        cli,
        data,
        lambda d: console.print(
            f"[green]Claude Code hooks ({d['action']})[/green]: "
            f"{'applied' if d['applied'] else ('already configured' if d['already_matching'] else 'would update (dry-run)')} "
            f"-> {d['settings_path']} (events={d['events']})"
        ),
    )


@app.command("send")
def cmd_send(
    ctx: typer.Context,
    to: list[str] = typer.Option(..., "--to", help="Recipient agent ID (repeatable)."),
    body: str = typer.Option(..., "--body", "-b", help="Message body."),
    subject: str | None = typer.Option(None, "--subject", "-s"),
    thread_id: str | None = typer.Option(None, "--thread"),
    priority: str = typer.Option("normal", "--priority"),
) -> None:
    """Send a message as the human administrator."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.send_message(
            ws=cli.resolved_workspace(),
            sender=svc.config.human_admin_id,
            recipients=to,
            body=body,
            subject=subject,
            thread_id=thread_id,
            priority=priority,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"[green]Sent[/green] {d['message'].id} in thread {d['message'].thread_id}"))


@app.command("threads")
def cmd_threads(ctx: typer.Context, limit: int = typer.Option(50, "--limit")) -> None:
    """List discussion threads in this workspace."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.list_threads(cli.resolved_workspace(), limit=limit)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title="Threads")
        table.add_column("ID")
        table.add_column("Title")
        table.add_column("By")
        table.add_column("Msgs")
        table.add_column("Updated")
        for t in d["threads"]:
            table.add_row(t["id"], t["title"], t["created_by"], str(t["message_count"]), t["updated_at"])
        console.print(table)

    _emit(cli, data, _render)


@app.command("thread")
def cmd_thread(ctx: typer.Context, thread_id: str) -> None:
    """Display all messages in a thread."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.read_thread(cli.resolved_workspace(), actor=svc.config.human_admin_id, thread_id=thread_id)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        console.print(Panel(f"[bold]{d['thread']['title']}[/bold] ({d['thread']['id']})"))
        for m in d["messages"]:
            console.print(f"[cyan]{m.sender}[/cyan] -> {', '.join(m.recipients)} [{m.created_at}] ({m.id})")
            console.print(m.body)
            console.print("---")

    _emit(cli, data, _render)


@app.command("history")
def cmd_history(ctx: typer.Context, limit: int = typer.Option(50, "--limit")) -> None:
    """Show recent workspace decisions, reviews, and threads."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        ws = cli.resolved_workspace()
        data = {
            "decisions": svc.list_decisions(ws, limit=limit)["decisions"],
            "reviews": svc.list_reviews(ws, actor=svc.config.human_admin_id, limit=limit)["reviews"],
            "threads": svc.list_threads(ws, limit=limit)["threads"],
        }
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        console.print(f"[bold]Decisions:[/bold] {len(d['decisions'])} | [bold]Reviews:[/bold] {len(d['reviews'])} | [bold]Threads:[/bold] {len(d['threads'])}")

    _emit(cli, data, _render)


# =============================================================================
# Tasks
# =============================================================================


@tasks_app.command("list")
def cmd_tasks_list(
    ctx: typer.Context,
    status: str | None = typer.Option(None, "--status"),
    owner: str | None = typer.Option(None, "--owner"),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.list_tasks(cli.resolved_workspace(), status=status, owner=owner)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title="Tasks")
        table.add_column("ID")
        table.add_column("Status")
        table.add_column("Assurance")
        table.add_column("Priority")
        table.add_column("Owner")
        table.add_column("Title")
        for t in d["tasks"]:
            if t.assurance_level == "verified" and t.verified_sha:
                assure = f"verified@{t.verified_sha[:7]}" + (" *" if t.check_tests_touched else "")
            elif t.assurance_level and t.assurance_level != "none":
                assure = t.assurance_level
            elif t.check_status:
                assure = f"check:{t.check_status}"
            else:
                assure = "-"
            table.add_row(t.id, t.status, assure, t.priority, t.owner or "-", t.title)
        console.print(table)

    _emit(cli, data, _render)


@tasks_app.command("create")
def cmd_tasks_create(
    ctx: typer.Context,
    title: str = typer.Argument(...),
    description: str = typer.Option("", "--description", "-d"),
    priority: str = typer.Option("normal", "--priority", "-p"),
    owner: str | None = typer.Option(None, "--owner"),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.create_task(
            cli.resolved_workspace(),
            actor=svc.config.human_admin_id,
            title=title,
            description=description,
            priority=priority,
            owner=owner,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda t: console.print(f"[green]Created task[/green] {t.id}: {t.title}"))


@tasks_app.command("assign")
def cmd_tasks_assign(ctx: typer.Context, task_id: str, assignee: str, note: str | None = typer.Option(None, "--note")) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.assign_task(cli.resolved_workspace(), svc.config.human_admin_id, task_id, assignee, note=note)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda t: console.print(f"Assigned {t.id} to {t.owner}"))


@tasks_app.command("update")
def cmd_tasks_update(
    ctx: typer.Context,
    task_id: str,
    title: str | None = typer.Option(None, "--title"),
    description: str | None = typer.Option(None, "--description"),
    priority: str | None = typer.Option(None, "--priority"),
    status: str | None = typer.Option(None, "--status"),
    note: str | None = typer.Option(None, "--note"),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.update_task(
            cli.resolved_workspace(),
            svc.config.human_admin_id,
            task_id,
            title=title,
            description=description,
            priority=priority,
            status=status,
            note=note,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda t: console.print(f"Updated {t.id} ({t.status})"))


def _reject_automated_dispatch_admin_cli(cli: CLIContext, action: str) -> None:
    if os.environ.get("SIFT_AUTOMATED_DISPATCH") == "1":
        _handle_error(
            cli,
            SiftError(
                ErrorCode.AUTHORIZATION_ERROR,
                f"Automated dispatch subprocesses cannot run privileged admin CLI command '{action}'.",
                {"action": action},
            ),
        )


@tasks_app.command("complete")
def cmd_tasks_complete(
    ctx: typer.Context,
    task_id: str,
    summary: str = typer.Option("", "--summary"),
    verify: bool = typer.Option(False, "--verify", help="Run the configured workspace verify command via the worker on clean HEAD."),
    wait: float = typer.Option(60.0, "--wait", help="Seconds to wait for verification when --verify is set."),
    force: bool = typer.Option(False, "--force", help="Human-admin override to close despite active contradictions."),
) -> None:
    cli = _get_cli_ctx(ctx)
    if force:
        _reject_automated_dispatch_admin_cli(cli, "tasks complete --force")
    try:
        svc = cli.make_service()
        data = svc.complete_task(
            cli.resolved_workspace(),
            svc.config.human_admin_id,
            task_id,
            resolution_summary=summary,
            verify=verify,
            wait_seconds=wait,
            force=force,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(t: Any) -> None:
        if t.status == "completed":
            badge = (
                f"verified@{t.verified_sha[:7]}"
                if t.assurance_level == "verified" and t.verified_sha
                else t.assurance_level
            )
            console.print(f"[green]Completed[/green] {t.id} ([bold]{badge}[/bold])")
        else:
            console.print(f"[yellow]Verification pending[/yellow] for {t.id} (status={t.status}, check={t.check_status})")

    _emit(cli, data, _render)


# =============================================================================
# Workspace Trusted Verification & Staleness Settings (Human Admin Only)
# =============================================================================


@workspace_app.command("settings")
def cmd_workspace_settings(ctx: typer.Context) -> None:
    """Show trusted verification command and staleness settings for this workspace."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.get_workspace_settings(cli.resolved_workspace())
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        body = (
            f"Workspace: [bold]{d['project_name']}[/bold] ({d['workspace_id']})\n"
            f"Path: {d['workspace_path']}\n"
            f"Synced verify command: {d['verify_command'] or '(not configured)'}\n"
            f"Local OS override: {d['local_override_verify_command'] or '(none)'}\n"
            f"Effective verify command: [bold]{d['effective_verify_command'] or '(not configured)'}[/bold]\n"
            f"Stale threshold: {d['stale_after_hours']}h (workspace-relative substantive clock)"
        )
        console.print(Panel(body, title="Workspace Settings"))

    _emit(cli, data, _render)


@workspace_app.command("set-verify-command")
def cmd_workspace_set_verify_command(
    ctx: typer.Context,
    command: str = typer.Argument(..., help="Direct shell=False verification command (e.g. 'cargo test' or 'pytest -q')."),
) -> None:
    """Set the trusted verification command used by complete_task(verify=True)."""
    cli = _get_cli_ctx(ctx)
    _reject_automated_dispatch_admin_cli(cli, "workspace set-verify-command")
    try:
        svc = cli.make_service()
        data = svc.set_workspace_settings(
            cli.resolved_workspace(),
            actor=svc.config.human_admin_id,
            verify_command=command,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"[green]Configured verify command[/green] for {d['project_name']}: {d['effective_verify_command']}"))


@workspace_app.command("clear-verify-command")
def cmd_workspace_clear_verify_command(ctx: typer.Context) -> None:
    """Clear the synced workspace verification command."""
    cli = _get_cli_ctx(ctx)
    _reject_automated_dispatch_admin_cli(cli, "workspace clear-verify-command")
    try:
        svc = cli.make_service()
        data = svc.set_workspace_settings(
            cli.resolved_workspace(),
            actor=svc.config.human_admin_id,
            clear_verify_command=True,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"[yellow]Cleared verify command[/yellow] for {d['project_name']}"))


@workspace_app.command("set-stale-hours")
def cmd_workspace_set_stale_hours(
    ctx: typer.Context,
    hours: int = typer.Argument(..., help="Workspace-relative hours of substantive activity before open items fade to stale."),
) -> None:
    """Set the workspace-relative staleness window in hours (default 72)."""
    cli = _get_cli_ctx(ctx)
    _reject_automated_dispatch_admin_cli(cli, "workspace set-stale-hours")
    try:
        svc = cli.make_service()
        data = svc.set_workspace_settings(
            cli.resolved_workspace(),
            actor=svc.config.human_admin_id,
            stale_after_hours=hours,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"[green]Set stale threshold[/green] for {d['project_name']} to {d['stale_after_hours']}h"))


@tasks_app.command("block")
def cmd_tasks_block(ctx: typer.Context, task_id: str, reason: str = typer.Option(..., "--reason")) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.block_task(cli.resolved_workspace(), svc.config.human_admin_id, task_id, reason=reason)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda t: console.print(f"[yellow]Blocked[/yellow] {t.id}: {t.blocked_reason}"))


@tasks_app.command("reopen")
def cmd_tasks_reopen(
    ctx: typer.Context,
    task_id: str,
    reason: str = typer.Option("", "--reason"),
    clear_owner: bool = typer.Option(False, "--clear-owner"),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.reopen_task(cli.resolved_workspace(), svc.config.human_admin_id, task_id, reason=reason, clear_owner=clear_owner)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda t: console.print(f"Reopened {t.id}"))


@tasks_app.command("history")
def cmd_tasks_history(ctx: typer.Context, task_id: str) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.get_task_history(cli.resolved_workspace(), task_id)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title=f"History for {d['task'].id} — {d['task'].title}")
        table.add_column("Time")
        table.add_column("Actor")
        table.add_column("Event")
        table.add_column("Details")
        for ev in d["events"]:
            table.add_row(ev.created_at, ev.actor, ev.event_type, json.dumps(ev.details))
        console.print(table)

    _emit(cli, data, _render)


# =============================================================================
# Reviews, Objections, Decisions, Escalations
# =============================================================================


@reviews_app.command("list")
def cmd_reviews_list(ctx: typer.Context, status: str | None = typer.Option(None, "--status")) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.list_reviews(cli.resolved_workspace(), actor=svc.config.human_admin_id, status=status)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title="Reviews")
        table.add_column("ID")
        table.add_column("Visibility")
        table.add_column("Reviewers")
        table.add_column("Submitted")
        table.add_column("Title")
        for r in d["reviews"]:
            table.add_row(r.id, r.visibility_state, ", ".join(r.reviewers), ", ".join(r.submitted_reviewers), r.title)
        console.print(table)

    _emit(cli, data, _render)


@reviews_app.command("show")
def cmd_reviews_show(ctx: typer.Context, review_id: str) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.get_review(cli.resolved_workspace(), actor=svc.config.human_admin_id, review_request_id=review_id)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(r: Any) -> None:
        header = (
            f"Title: [bold]{r.title}[/bold]\n"
            f"Requested by: [cyan]{r.requested_by}[/cyan] | Independent: {r.independent} | "
            f"Visibility: {r.visibility_state} | Status: {r.status}\n"
            f"Submitted: {', '.join(r.submitted_reviewers) or 'none'} | Pending: {', '.join(r.pending_reviewers) or 'none'}"
        )
        console.print(Panel(header, title=f"Review {r.id}"))
        if r.digest:
            d = r.digest
            badge = "[bold red]SPLIT VERDICT[/bold red]" if d["is_split"] else f"[green]{d['outcome']}[/green]"
            d_lines = [
                f"Outcome: {badge} | Max severity: {d['highest_severity']} | Confidence spread: {d['confidence_spread']:.2f}",
            ]
            for m in d["reviewer_matrix"]:
                d_lines.append(
                    f"  - [cyan]{m['reviewer']}[/cyan]: {m['verdict']} (severity={m['severity']}, conf={m['confidence']:.2f})"
                )
            if d["convergent_hotspots"]:
                d_lines.append("Convergent hotspots (2+ reviewers):")
                for h in d["convergent_hotspots"]:
                    lines_str = f" [{', '.join(h['lines'])}]" if h.get("lines") else ""
                    d_lines.append(f"  - [yellow]{h['path']}[/yellow] ({', '.join(h['reviewers'])}){lines_str}")
            if d["unresolved_concerns"]:
                d_lines.append("Unresolved concerns:")
                for c in d["unresolved_concerns"]:
                    d_lines.append(f"  - [{c['reviewer']}] {c['concern']}")
            console.print(Panel("\n".join(d_lines), title="Disagreement Digest", border_style="yellow" if d["is_split"] else "cyan"))
        for sub in r.submissions:
            console.print(
                Panel(
                    f"Verdict: [bold]{sub.verdict}[/bold] | Severity: {sub.severity} | Confidence: {sub.confidence:.2f}\n\n{sub.summary}",
                    title=f"Submission by {sub.reviewer} ({sub.id})",
                )
            )

    _emit(cli, data, _render)


@reviews_app.command("reveal")
def cmd_reviews_reveal(ctx: typer.Context, review_id: str) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.reveal_review(cli.resolved_workspace(), actor=svc.config.human_admin_id, review_request_id=review_id)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda r: console.print(f"[green]Revealed[/green] {r.id}"))


@objections_app.command("list")
def cmd_objections_list(ctx: typer.Context, status: str | None = typer.Option(None, "--status")) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.list_objections(cli.resolved_workspace(), status=status)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title="Objections")
        table.add_column("ID")
        table.add_column("Status")
        table.add_column("Severity")
        table.add_column("By")
        table.add_column("Summary")
        for o in d["objections"]:
            table.add_row(o.id, o.status, o.severity, o.raised_by, o.summary)
        console.print(table)

    _emit(cli, data, _render)


@objections_app.command("resolve")
def cmd_objections_resolve(
    ctx: typer.Context,
    objection_id: str,
    resolution: str = typer.Option(..., "--resolution"),
    status: str = typer.Option("resolved", "--status"),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.resolve_objection(
            cli.resolved_workspace(),
            actor=svc.config.human_admin_id,
            objection_id=objection_id,
            resolution=resolution,
            status=status,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda o: console.print(f"[green]Resolved[/green] {o.id} ({o.status})"))


@decisions_app.command("list")
def cmd_decisions_list(ctx: typer.Context, status: str | None = typer.Option(None, "--status")) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.list_decisions(cli.resolved_workspace(), status=status)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title="Decisions")
        table.add_column("ID")
        table.add_column("Status")
        table.add_column("Type")
        table.add_column("Approved By")
        table.add_column("Title")
        for dec in d["decisions"]:
            table.add_row(dec.id, dec.status, dec.decision_type, dec.approved_by or "-", dec.title)
        console.print(table)

    _emit(cli, data, _render)


@decisions_app.command("show")
def cmd_decisions_show(ctx: typer.Context, decision_id: str) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.get_decision(cli.resolved_workspace(), decision_id)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data)


@decisions_app.command("record")
def cmd_decisions_record(
    ctx: typer.Context,
    title: str = typer.Option(..., "--title"),
    summary: str = typer.Option(..., "--summary"),
    rationale: str = typer.Option(..., "--rationale"),
    approve: bool = typer.Option(False, "--approve", help="Approve immediately as human_approved_decision."),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.record_decision(
            cli.resolved_workspace(),
            actor=svc.config.human_admin_id,
            title=title,
            summary=summary,
            rationale=rationale,
            approve_immediately=approve,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"[green]Recorded[/green] {d.id} ({d.status}/{d.decision_type})"))


@decisions_app.command("approve")
def cmd_decisions_approve(ctx: typer.Context, decision_id: str) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.approve_decision(cli.resolved_workspace(), actor=svc.config.human_admin_id, decision_id=decision_id)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"[green]Approved[/green] {d.id} as binding human_approved_decision"))


@decisions_app.command("supersede")
def cmd_decisions_supersede(
    ctx: typer.Context,
    old_decision_id: str,
    title: str = typer.Option(..., "--title"),
    summary: str = typer.Option(..., "--summary"),
    rationale: str = typer.Option(..., "--rationale"),
    approve: bool = typer.Option(False, "--approve"),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.supersede_decision(
            cli.resolved_workspace(),
            actor=svc.config.human_admin_id,
            old_decision_id=old_decision_id,
            title=title,
            summary=summary,
            rationale=rationale,
            approve_immediately=approve,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"Superseded {old_decision_id} -> {d['new_decision'].id}"))


@escalations_app.command("list")
def cmd_escalations_list(ctx: typer.Context, status: str | None = typer.Option(None, "--status")) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.list_escalations(cli.resolved_workspace(), status=status)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title="Escalations")
        table.add_column("ID")
        table.add_column("Status")
        table.add_column("Priority")
        table.add_column("By")
        table.add_column("Title")
        for e in d["escalations"]:
            table.add_row(e.id, e.status, e.priority, e.escalated_by, e.title)
        console.print(table)

    _emit(cli, data, _render)


@escalations_app.command("resolve")
def cmd_escalations_resolve(
    ctx: typer.Context,
    escalation_id: str,
    resolution: str = typer.Option(..., "--resolution"),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.resolve_escalation(
            cli.resolved_workspace(),
            actor=svc.config.human_admin_id,
            escalation_id=escalation_id,
            resolution=resolution,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda e: console.print(f"[green]Resolved escalation[/green] {e.id}"))


# =============================================================================
# Models
# =============================================================================


@models_app.command("list")
def cmd_models_list(
    ctx: typer.Context,
    provider: str | None = typer.Option(None, "--provider"),
    include_unavailable: bool = typer.Option(False, "--all"),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.list_available_models(provider=provider, include_unavailable=include_unavailable)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title="Available Local Models")
        table.add_column("Provider", style="cyan")
        table.add_column("Model ID", style="bold")
        table.add_column("Section")
        table.add_column("Efforts")
        table.add_column("Profiled")
        for m in d["models"]:
            table.add_row(
                m.provider,
                m.model_id,
                m.section,
                ", ".join(m.supported_efforts) or "-",
                "yes" if m.profile_summary else "no",
            )
        console.print(table)

    _emit(cli, data, _render)


@models_app.command("sync")
def cmd_models_sync(
    ctx: typer.Context,
    no_antigravity_refresh: bool = typer.Option(False, "--no-antigravity-refresh"),
) -> None:
    """Sync local model catalogs (Claude, Codex, and on-demand `agy models`)."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.catalog.sync_local_catalogs(refresh_antigravity=not no_antigravity_refresh)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"[green]Synced model catalogs:[/green] {d['providers']}"))


@models_app.command("profile")
def cmd_models_profile(
    ctx: typer.Context,
    provider: str = typer.Argument(...),
    model_id: str = typer.Argument(...),
    summary: str = typer.Option(..., "--summary"),
    strength: list[str] = typer.Option([], "--strength"),
    weakness: list[str] = typer.Option([], "--weakness"),
    task: list[str] = typer.Option([], "--task"),
    speed_tier: str | None = typer.Option(None, "--speed-tier"),
    cost_tier: str | None = typer.Option(None, "--cost-tier"),
    source_url: list[str] = typer.Option([], "--source-url"),
) -> None:
    """Save or update a researched model capability profile."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.upsert_model_profile(
            actor=svc.config.human_admin_id,
            provider=provider,
            model_id=model_id,
            profile_summary=summary,
            strengths=list(strength),
            weaknesses=list(weakness),
            recommended_tasks=list(task),
            speed_tier=speed_tier,
            cost_tier=cost_tier,
            source_urls=list(source_url),
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda m: console.print(f"[green]Saved profile[/green] {m.provider}:{m.model_id}"))


# =============================================================================
# Worker
# =============================================================================


@worker_app.command("status")
def cmd_worker_status(ctx: typer.Context) -> None:
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    data = svc.worker_status_summary()
    _emit(cli, data)


@worker_app.command("enable")
def cmd_worker_enable(
    ctx: typer.Context,
    agent: list[str] = typer.Option([], "--agent", help="Allowlisted agent (repeatable)."),
    allow_workspace: list[str] = typer.Option([], "--allow-workspace", help="Allowlisted workspace path."),
    allow_workspace_base: list[str] = typer.Option([], "--allow-workspace-base", help="Allowlisted workspace base directory."),
    allow_edits: bool = typer.Option(False, "--allow-edits", help="Opt in to isolated Git-worktree workspace_edit jobs."),
    max_effort: str | None = typer.Option(None, "--max-effort"),
    max_rounds: int | None = typer.Option(None, "--max-rounds"),
    notifications: bool | None = typer.Option(
        None,
        "--notifications/--no-notifications",
        help="Enable/disable OS desktop notifications when dispatch jobs finish.",
    ),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        cfg = load_config(svc.paths.config_path, create_if_missing=True)
        cfg.worker.enabled = True
        if agent:
            for a in agent:
                if a not in ALLOWED_PROVIDERS:
                    raise SiftError(ErrorCode.VALIDATION_ERROR, f"Unknown provider '{a}'.")
            cfg.worker.allowed_agents = sorted(set(agent))
        elif not cfg.worker.allowed_agents:
            cfg.worker.allowed_agents = list(ALLOWED_PROVIDERS)

        if allow_workspace:
            cfg.worker.allowed_workspaces = [str(canonicalize_path(w)) for w in allow_workspace]
        if allow_workspace_base:
            cfg.worker.allowed_workspace_bases = [str(canonicalize_path(b)) for b in allow_workspace_base]
        if not cfg.worker.allowed_workspaces and not cfg.worker.allowed_workspace_bases:
            cfg.worker.allowed_workspaces = [str(cli.resolved_workspace().workspace_path)]

        job_types = ["read_only_review", "independent_review"]
        if allow_edits:
            job_types.append("workspace_edit")
        cfg.worker.allowed_job_types = job_types
        if max_effort is not None:
            cfg.worker.max_effort = max_effort
        if max_rounds is not None:
            cfg.worker.max_discussion_rounds = max_rounds
        if notifications is not None:
            cfg.worker.desktop_notifications = notifications

        save_config(cfg, svc.paths.config_path)
        data = svc.worker_status_summary()
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"[green]Worker enabled[/green] (agents={d['allowed_agents']}, job_types={d['allowed_job_types']})"))


@worker_app.command("disable")
def cmd_worker_disable(ctx: typer.Context) -> None:
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    cfg = load_config(svc.paths.config_path, create_if_missing=True)
    cfg.worker.enabled = False
    save_config(cfg, svc.paths.config_path)
    _emit(cli, svc.worker_status_summary(), lambda _: console.print("[yellow]Worker disabled.[/yellow]"))


@worker_app.command("start")
def cmd_worker_start(
    ctx: typer.Context,
    foreground: bool = typer.Option(False, "--foreground", help="Run polling loop in foreground."),
    once: bool = typer.Option(False, "--once", help="Recover stale jobs, drain queued jobs once, and exit."),
) -> None:
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    worker = DispatchWorker(svc)
    if once:
        jobs = worker.run_once()
        _emit(cli, {"processed": len(jobs), "jobs": jobs}, lambda d: console.print(f"Processed {d['processed']} job(s)."))
        return
    if foreground:
        worker.run_forever(write_pid=True)
        return

    # Spawn windowless detached background worker process
    cmd = [resolve_windowless_python(), "-m", "sift", "--db", str(svc.paths.db_path), "--config", str(svc.paths.config_path), "worker", "start", "--foreground"]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs.update(hidden_subprocess_kwargs(new_process_group=True))
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    _emit(
        cli,
        {"started": True, "pid": proc.pid, "note": "Prefer --foreground in a native user terminal or systemd --user to avoid short-lived IDE proxy env."},
        lambda d: console.print(f"[green]Started background worker[/green] PID {d['pid']}"),
    )


@worker_app.command("stop")
def cmd_worker_stop(ctx: typer.Context) -> None:
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    pid_path = svc.paths.worker_pid_path
    if not pid_path.exists():
        _emit(cli, {"stopped": False, "reason": "no_pid_file"}, lambda _: console.print("No running worker PID file found."))
        return
    pid = int(pid_path.read_text(encoding="utf-8").strip())
    if not is_pid_alive(pid):
        pid_path.unlink(missing_ok=True)
        _emit(cli, {"stopped": False, "reason": "stale_pid_removed", "pid": pid})
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, check=False, **hidden_subprocess_kwargs())
    else:
        os.kill(pid, signal.SIGTERM)
    _emit(cli, {"stopped": True, "pid": pid}, lambda d: console.print(f"Sent stop signal to worker PID {d['pid']}."))


@worker_app.command("enqueue")
def cmd_worker_enqueue(
    ctx: typer.Context,
    agent: str = typer.Option(..., "--agent"),
    job_type: str = typer.Option("read_only_review", "--job-type"),
    prompt: str = typer.Option(..., "--prompt"),
    model: str | None = typer.Option(None, "--model"),
    effort: str | None = typer.Option(None, "--effort"),
    base_ref: str | None = typer.Option(None, "--base-ref"),
    verify_command: str | None = typer.Option(None, "--verify-command", help="Optional test command to run in the isolated worktree after edits."),
    review_by: str | None = typer.Option(None, "--review-by", help="Optional peer agent to auto-review the committed edit diff."),
    review_model: str | None = typer.Option(None, "--review-model"),
    review_effort: str | None = typer.Option(None, "--review-effort"),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.dispatch_agent(
            ws=cli.resolved_workspace(),
            actor=svc.config.human_admin_id,
            target_agent=agent,
            job_type=job_type,
            prompt=prompt,
            model=model,
            effort=effort,
            base_ref=base_ref,
            verify_command=verify_command,
            review_by=review_by,
            review_model=review_model,
            review_effort=review_effort,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda j: console.print(f"[green]Enqueued[/green] {j.id} ({j.target_agent} / {j.job_type})"))


@worker_app.command("jobs")
def cmd_worker_jobs(
    ctx: typer.Context,
    status: str | None = typer.Option(None, "--status"),
    all_workspaces: bool = typer.Option(False, "--all-workspaces"),
    limit: int = typer.Option(50, "--limit"),
) -> None:
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    ws = None if all_workspaces else cli.resolved_workspace()
    data = svc.list_dispatch_jobs(ws=ws, status=status, limit=limit)

    def _render(d: dict[str, Any]) -> None:
        table = Table(title="Dispatch Jobs")
        table.add_column("ID")
        table.add_column("Agent")
        table.add_column("Type")
        table.add_column("Status")
        table.add_column("Model/Effort")
        table.add_column("Worktree")
        table.add_column("Verify")
        table.add_column("Peer Review")
        for j in d["jobs"]:
            me = f"{j.model or 'default'}/{j.effort or '-'}"
            pr = j.peer_review_job_id or (f"-> {j.reviewed_edit_job_id}" if j.reviewed_edit_job_id else "-")
            table.add_row(j.id, j.target_agent, j.job_type, j.status, me, j.worktree_status or "-", j.verify_status or "-", pr)
        console.print(table)

    _emit(cli, data, _render)


@worker_app.command("diff")
def cmd_worker_diff(ctx: typer.Context, job_id: str) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.get_edit_diff(None, job_id)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        extra: list[str] = []
        if d.get("verify_command"):
            extra.append(
                f"Verify (`{d['verify_command']}`): {d.get('verify_status') or 'pending'} (exit={d.get('verify_exit_code')})"
            )
        if d.get("peer_review_job_id"):
            extra.append(f"Peer review ({d.get('review_by')}): {d['peer_review_job_id']}")
        extra_block = ("\n" + "\n".join(extra)) if extra else ""
        console.print(
            Panel(
                f"Branch: [cyan]{d['worktree_branch']}[/cyan]\n"
                f"Commit: {d['worktree_commit_sha']}\n"
                f"Status: {d['worktree_status']}\n"
                f"Changed files: {', '.join(d['changed_files'])}"
                f"{extra_block}\n\n"
                f"{d['diff_summary'] or ''}",
                title=f"Edit Diff — {d['job_id']}",
            )
        )
        if d.get("verify_output"):
            console.print(Panel(d["verify_output"][:2000], title="Verification Output"))
        if d["diff_patch"]:
            typer.echo(d["diff_patch"])

    _emit(cli, data, _render)


@worker_app.command("merge")
def cmd_worker_merge(
    ctx: typer.Context,
    job_id: str,
    ff_only: bool = typer.Option(False, "--ff-only"),
    no_ff: bool = typer.Option(False, "--no-ff"),
    keep_worktree: bool = typer.Option(False, "--keep-worktree"),
) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.merge_edit_job(job_id, ff_only=ff_only, no_ff=no_ff, keep_worktree=keep_worktree)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"[green]Merged[/green] {d['branch']} -> {d['head_sha']}"))


@worker_app.command("discard")
def cmd_worker_discard(ctx: typer.Context, job_id: str) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.discard_edit_job(job_id)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"[yellow]Discarded[/yellow] {d['job_id']} ({d['worktree_branch']})"))


@worker_app.command("cancel")
def cmd_worker_cancel(ctx: typer.Context, job_id: str) -> None:
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.cancel_dispatch_job(job_id)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda j: console.print(f"Job {j.id} status: {j.status}"))


@worker_app.command("systemd")
def cmd_worker_systemd(
    ctx: typer.Context,
    apply: bool = typer.Option(False, "--apply", help="Write unit file to ~/.config/systemd/user/sift-worker.service."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview unit file without writing (default)."),
) -> None:
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    do_apply = apply and not dry_run
    data = install_systemd_unit(svc.paths, apply=do_apply)

    def _render(d: dict[str, Any]) -> None:
        console.print(Panel(d["content"], title=f"systemd unit ({'WRITTEN' if d['applied'] else 'DRY-RUN'}) -> {d['unit_path']}"))
        for step in d["next_steps"]:
            console.print(f"  - {step}")

    _emit(cli, data, _render)


@worker_app.command("windows-task")
def cmd_worker_windows_task(
    ctx: typer.Context,
    apply: bool = typer.Option(False, "--apply", help="Write launcher script and register Windows Task Scheduler logon task."),
    start: bool = typer.Option(False, "--start", help="Start the registered Scheduled Task immediately (requires --apply)."),
    remove: bool = typer.Option(False, "--remove", help="Stop and unregister the Scheduled Task (requires --apply)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview launcher script without registering (default)."),
) -> None:
    """Register a Windows Task Scheduler logon task so the worker runs automatically in your native user session."""
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    do_apply = apply and not dry_run
    try:
        data = install_windows_worker_task(
            svc.paths,
            apply=do_apply,
            start_now=start,
            remove=remove,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        if remove:
            console.print(f"Task {d['task_name']}: {'removed' if d['removed'] else 'would remove (dry-run)'}")
            return
        state = "REGISTERED" if d["registered"] else ("WRITTEN" if d["applied"] else "DRY-RUN")
        console.print(Panel(d["content"], title=f"Windows Task '{d['task_name']}' ({state}) -> {d['script_path']}"))
        if d.get("started"):
            console.print(f"[green]Started Scheduled Task '{d['task_name']}' in native Windows session.[/green]")
        for step in d["next_steps"]:
            console.print(f"  - {step}")

    _emit(cli, data, _render)


# =============================================================================
# Cross-OS Private Git Sync (`sift sync`)
# =============================================================================


@sync_app.command("init")
def cmd_sync_init(
    ctx: typer.Context,
    remote: str = typer.Option(..., "--remote", "-r", help="Private Git remote URL (e.g. git@github.com:<user>/sift-state.git)."),
    branch: str = typer.Option("main", "--branch", "-b", help="Sync branch name."),
    label: str | None = typer.Option(None, "--label", help="Machine/OS label (e.g. windows-11 or fedora-45)."),
    auto_push: bool = typer.Option(False, "--auto-push", help="Automatically push debounced snapshots after local writes."),
    debounce: float = typer.Option(5.0, "--debounce", help="Debounce quiet window in seconds for auto-push."),
) -> None:
    """Initialize private Git sync for dual-boot or multi-machine Sift state."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        sync_svc = GitSyncService(svc.paths, svc.db, svc.config)
        data = sync_svc.init(
            remote_url=remote,
            branch=branch,
            machine_label=label,
            auto_push=auto_push,
            auto_push_debounce_seconds=debounce,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(
        cli,
        data,
        lambda d: console.print(
            f"[green]Sync initialized[/green] -> {d['remote_url']} ({d['branch']}, label={d['machine_label']})\n"
            f"Next: {d['next_action']}"
        ),
    )


@sync_app.command("auto")
def cmd_sync_auto(
    ctx: typer.Context,
    mode: str = typer.Argument(..., help="on | off"),
    debounce: float | None = typer.Option(None, "--debounce", help="Debounce quiet window in seconds (default 5.0)."),
) -> None:
    """Enable or disable non-blocking debounced auto-push after local Sift writes."""
    cli = _get_cli_ctx(ctx)
    norm = mode.strip().lower()
    if norm not in ("on", "off", "true", "false"):
        _handle_error(cli, SiftError(ErrorCode.VALIDATION_ERROR, "Specify `on` or `off`."))
        return
    svc = cli.make_service()
    cfg = load_config(svc.paths.config_path, create_if_missing=True)
    cfg.sync.auto_push = norm in ("on", "true")
    if debounce is not None:
        cfg.sync.auto_push_debounce_seconds = float(debounce)
    save_config(cfg, svc.paths.config_path)
    data = {
        "auto_push": cfg.sync.auto_push,
        "auto_push_debounce_seconds": cfg.sync.auto_push_debounce_seconds,
        "enabled": cfg.sync.enabled,
        "remote_url": cfg.sync.remote_url,
    }
    _emit(
        cli,
        data,
        lambda d: console.print(
            f"[green]Auto-push {'enabled' if d['auto_push'] else 'disabled'}[/green] "
            f"(debounce={d['auto_push_debounce_seconds']}s)"
        ),
    )


@sync_app.command("status")
def cmd_sync_status(
    ctx: typer.Context,
    offline: bool = typer.Option(False, "--offline", help="Skip git fetch and use cached remote metadata."),
) -> None:
    """Check whether local Sift state is in_sync, local_ahead, remote_ahead, or diverged."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        sync_svc = GitSyncService(svc.paths, svc.db, svc.config)
        data = sync_svc.status(offline=offline)
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        table = Table(title="Sift Sync Status")
        table.add_column("Field", style="cyan")
        table.add_column("Value")
        table.add_row("Enabled", str(d["enabled"]))
        table.add_row("State", str(d["state"]))
        table.add_row("Remote", str(d.get("remote_url") or "-"))
        table.add_row("Branch", str(d.get("branch") or "-"))
        table.add_row("Machine Label", str(d.get("machine_label") or "-"))
        if d["enabled"]:
            table.add_row(
                "Auto-Push",
                f"{d.get('auto_push', False)} (debounce={d.get('auto_push_debounce_seconds', 5.0)}s)",
            )
            table.add_row("Local Generation", str(d.get("local_generation", 0)))
            table.add_row("Remote Generation", str(d.get("remote_generation", 0)))
            rm = d.get("remote_manifest") or {}
            if rm:
                table.add_row(
                    "Last Remote Push",
                    f"{rm.get('source_machine_label')} at {rm.get('pushed_at')}",
                )
        console.print(table)

    _emit(cli, data, _render)


@sync_app.command("push")
def cmd_sync_push(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", help="Overwrite remote even if remote is ahead."),
    if_changed: bool = typer.Option(False, "--if-changed", help="Skip commit/push if local DB matches last synced snapshot."),
    debounce: float = typer.Option(0.0, "--debounce", help="Wait until local writes stay quiet for N seconds before pushing."),
) -> None:
    """Checkpoint local SQLite DB and push a verified snapshot to the private Git sync repo."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        sync_svc = GitSyncService(svc.paths, svc.db, svc.config)
        data = sync_svc.push(force=force, if_changed=if_changed, debounce_seconds=debounce)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(
        cli,
        data,
        lambda d: console.print(
            "[dim]Sync push skipped (no changes).[/dim]"
            if d.get("skipped")
            else f"[green]Pushed generation {d['generation']}[/green] ({d['sha256'][:12]}...) to {d['remote_url']}"
        ),
    )


@sync_app.command("pull")
def cmd_sync_pull(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", help="Overwrite unsynced local changes (local backup still taken first)."),
    if_newer: bool = typer.Option(False, "--if-newer", help="Skip restore if local generation is already up-to-date."),
) -> None:
    """Fetch, verify SHA-256 + integrity, back up local DB, and atomically restore latest remote snapshot."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        sync_svc = GitSyncService(svc.paths, svc.db, svc.config)
        data = sync_svc.pull(force=force, if_newer=if_newer)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(
        cli,
        data,
        lambda d: console.print(
            f"[dim]Sync pull skipped ({d.get('reason')}).[/dim]"
            if d.get("skipped")
            else f"[green]Pulled generation {d['generation']}[/green] from {d.get('pulled_from')} (backup: {d.get('safety_backup') or 'none'})"
        ),
    )


@sync_app.command("hooks")
def cmd_sync_hooks(
    ctx: typer.Context,
    apply: bool = typer.Option(False, "--apply", help="Write OS login/logout sync hook files."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview hook files without writing (default)."),
    target_os: str | None = typer.Option(None, "--os", help="Override target OS (linux | windows)."),
) -> None:
    """Generate login-pull / shutdown-push auto-sync hooks for Fedora (systemd --user) or Windows."""
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    do_apply = apply and not dry_run
    data = install_sync_hooks(svc.paths, apply=do_apply, target_os=target_os)

    def _render(d: dict[str, Any]) -> None:
        for path, content in d["files"].items():
            console.print(Panel(content, title=f"{d['platform']} hook ({'WRITTEN' if d['applied'] else 'DRY-RUN'}) -> {path}"))
        for step in d["next_steps"]:
            console.print(f"  - {step}")

    _emit(cli, data, _render)


@sync_app.command("bootstrap")
def cmd_sync_bootstrap(
    ctx: typer.Context,
    apply: bool = typer.Option(False, "--apply", help="Write, commit, and push personal bootstrap scripts into your private sync repo."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview generated bootstrap scripts without writing (default)."),
    no_push: bool = typer.Option(False, "--no-push", help="Commit to local sync mirror without pushing to remote."),
    sift_repo: str | None = typer.Option(None, "--sift-repo", help="Override Sift Git repo URL (default: auto-detected origin)."),
    sift_ref: str | None = typer.Option(None, "--sift-ref", help="Pin specific commit SHA, tag, or branch (default: current HEAD commit)."),
) -> None:
    """Generate personal bootstrap.sh / bootstrap.ps1 inside your private sift-state repo for 1-command multi-OS setup."""
    cli = _get_cli_ctx(ctx)
    do_apply = apply and not dry_run
    try:
        svc = cli.make_service()
        sync_svc = GitSyncService(svc.paths, svc.db, svc.config)
        data = sync_svc.generate_bootstrap(
            apply=do_apply,
            push=not no_push,
            sift_repo_url=sift_repo,
            sift_ref=sift_ref,
        )
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(d: dict[str, Any]) -> None:
        status_label = "PUSHED" if d["pushed"] else ("COMMITTED" if d["committed"] else ("UP-TO-DATE" if d["applied"] else "DRY-RUN"))
        console.print(
            f"[green]Private bootstrap scripts ({status_label})[/green] -> {d['remote_url']} "
            f"(pinned to {d['sift_repo_url']} @ {d['sift_ref'][:12]})"
        )
        if not d["applied"]:
            for name, content in d["files"].items():
                console.print(Panel(content, title=f"Preview: {name}"))
        for step in d["next_steps"]:
            console.print(f"  - {step}")

    _emit(cli, data, _render)


# =============================================================================
# Install, Uninstall, Doctor, Backup, Restore, Export
# =============================================================================


@app.command("install")
def cmd_install(
    ctx: typer.Context,
    client: str = typer.Option("all", "--client", help="all | antigravity | claude | claude-desktop | codex | opencode"),
    apply: bool = typer.Option(False, "--apply", help="Apply changes (with backups). Defaults to dry-run."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview changes without writing."),
    workspace_base: Path | None = typer.Option(
        None,
        "--workspace-base",
        help="Base directory for multi-workspace clients (antigravity, claude-desktop, opencode).",
    ),
) -> None:
    cli = _get_cli_ctx(ctx)
    do_apply = apply and not dry_run
    targets = list(SUPPORTED_CLIENTS) if client == "all" else [client]
    paths = resolve_paths(db_override=cli.db_override, config_override=cli.config_override)
    try:
        results = [
            install_client_config(
                c,
                apply=do_apply,
                workspace_base=workspace_base,
                db_path=cli.db_override,
                config_path=paths.config_path,
            )
            for c in targets
        ]
    except SiftError as exc:
        _handle_error(cli, exc)
        return

    def _render(rs: list[dict[str, Any]]) -> None:
        table = Table(title=f"Sift Client Install ({'APPLY' if do_apply else 'DRY-RUN'})")
        table.add_column("Client")
        table.add_column("Config Path")
        table.add_column("Status")
        table.add_column("Backup")
        for r in rs:
            st = "already configured" if r["already_configured"] else ("applied" if r["applied"] else "would update")
            table.add_row(r["client"], r["config_path"], st, r["backup_path"] or "-")
        console.print(table)

    _emit(cli, results, _render)


@app.command("uninstall")
def cmd_uninstall(
    ctx: typer.Context,
    client: str = typer.Option("all", "--client", help="all | antigravity | claude | claude-desktop | codex | opencode"),
    apply: bool = typer.Option(False, "--apply"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    cli = _get_cli_ctx(ctx)
    do_apply = apply and not dry_run
    targets = list(SUPPORTED_CLIENTS) if client == "all" else [client]
    try:
        results = [uninstall_client_config(c, apply=do_apply) for c in targets]
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, results)


@app.command("doctor")
def cmd_doctor(ctx: typer.Context) -> None:
    """Verify DB integrity, WAL, foreign keys, permissions, migrations, client configs, worker, and providers."""
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    db_health = svc.db.health_check()
    perms = {
        "data_dir": check_private_permissions(svc.paths.data_dir, is_dir=True),
        "config_dir": check_private_permissions(svc.paths.config_dir, is_dir=True),
        "state_dir": check_private_permissions(svc.paths.state_dir, is_dir=True),
        "db_file": check_private_permissions(svc.paths.db_path, is_dir=False),
        "config_file": check_private_permissions(svc.paths.config_path, is_dir=False),
    }
    clients = inspect_client_configs()
    providers = {name: adapter.probe() for name, adapter in svc.provider_registry.items()}
    worker = svc.worker_status_summary()
    sync_cfg = svc.reload_config().sync
    sync_state = {}
    if svc.paths.sync_state_path.exists():
        try:
            sync_state = json.loads(svc.paths.sync_state_path.read_text(encoding="utf-8"))
        except Exception:
            sync_state = {}
    sync_info = {
        "enabled": sync_cfg.enabled,
        "remote_url": sync_cfg.remote_url,
        "branch": sync_cfg.branch,
        "machine_label": sync_cfg.machine_label,
        "auto_push": sync_cfg.auto_push,
        "auto_push_debounce_seconds": sync_cfg.auto_push_debounce_seconds,
        "last_synced_generation": sync_state.get("last_synced_generation"),
        "last_synced_at": sync_state.get("last_synced_at"),
    }
    overall_ok = db_health["ok"] and all(p["ok"] for p in perms.values())
    data = {
        "ok": overall_ok,
        "human_admin_id": svc.config.human_admin_id,
        "database": db_health,
        "permissions": perms,
        "clients": clients,
        "providers": providers,
        "worker": worker,
        "sync": sync_info,
    }

    def _render(d: dict[str, Any]) -> None:
        console.print(f"[bold #00FF66]{SIFT_ASCII_BANNER}[/bold #00FF66]\n")
        table = Table(title="Sift Doctor")
        table.add_column("Check", style="cyan")
        table.add_column("Status")
        table.add_column("Details")
        table.add_row(
            "Database",
            "[green]OK[/green]" if d["database"]["ok"] else "[red]FAIL[/red]",
            f"integrity={d['database']['integrity_check']}, wal={d['database']['journal_mode']}, fk={d['database']['foreign_keys']}, schema=v{d['database']['user_version']}",
        )
        for k, v in d["permissions"].items():
            table.add_row(f"Perm: {k}", "[green]OK[/green]" if v["ok"] else "[yellow]WARN[/yellow]", f"{v['mode']} ({v['path']})")
        for c, cv in d["clients"].items():
            table.add_row(f"Client: {c}", "[green]CONFIGURED[/green]" if cv["sift_configured"] else "[dim]not configured[/dim]", cv["config_path"])
        for p, pv in d["providers"].items():
            table.add_row(
                f"Provider: {p}",
                "[green]READY[/green]" if pv["installed"] else "[yellow]MISSING[/yellow]",
                f"{pv['version'] or '-'} ({pv['path'] or 'not found'})",
            )
        table.add_row(
            "Worker",
            "[green]ENABLED[/green]" if d["worker"]["enabled"] else "[dim]disabled[/dim]",
            f"running={d['worker']['running']}, agents={d['worker']['allowed_agents']}, job_types={d['worker']['allowed_job_types']}",
        )
        table.add_row(
            "Git Sync",
            "[green]CONFIGURED[/green]" if d["sync"]["enabled"] else "[dim]disabled[/dim]",
            f"remote={d['sync']['remote_url'] or '-'}, gen={d['sync']['last_synced_generation'] or 0}, auto_push={d['sync']['auto_push']}, label={d['sync']['machine_label']}",
        )
        console.print(table)

    _emit(cli, data, _render)


@app.command("backup")
def cmd_backup(
    ctx: typer.Context,
    output_dir: Path | None = typer.Option(None, "--output-dir"),
    label: str | None = typer.Option(None, "--label"),
) -> None:
    """Create a verified online SQLite backup with SHA-256 manifest."""
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    target_dir = output_dir.expanduser().resolve() if output_dir else svc.paths.backups_dir
    data = svc.db.backup(target_dir, label=label)
    _emit(cli, data, lambda d: console.print(f"[green]Backup created:[/green] {d['backup_path']} (sha256={d['sha256'][:12]}...)"))


@app.command("restore")
def cmd_restore(
    ctx: typer.Context,
    backup_path: Path = typer.Argument(...),
    skip_manifest: bool = typer.Option(False, "--skip-manifest"),
) -> None:
    """Verify SHA-256 manifest and integrity, then atomically restore SQLite database."""
    cli = _get_cli_ctx(ctx)
    try:
        svc = cli.make_service()
        data = svc.db.restore(backup_path, verify_manifest=not skip_manifest)
    except SiftError as exc:
        _handle_error(cli, exc)
        return
    _emit(cli, data, lambda d: console.print(f"[green]Restored[/green] {d['db_path']} from {d['restored_from']}"))


@app.command("export")
def cmd_export(
    ctx: typer.Context,
    output: Path | None = typer.Option(None, "--output", "-o", help="Write Markdown report to file."),
) -> None:
    """Export workspace threads, reviews, decisions, and summary as Markdown."""
    cli = _get_cli_ctx(ctx)
    svc = cli.make_service()
    md = svc.export_workspace_markdown(cli.resolved_workspace())
    if output is not None:
        output.expanduser().resolve().write_text(md, encoding="utf-8")
        _emit(cli, {"exported": True, "output": str(output.expanduser().resolve()), "bytes": len(md.encode("utf-8"))})
    elif cli.json_output:
        _emit(cli, {"markdown": md})
    else:
        typer.echo(md)
