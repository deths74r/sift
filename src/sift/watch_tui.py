"""Interactive Textual TUI (`Sift TreeMail`) — nested thread tree over a full-width diff/message reader."""

from __future__ import annotations

from typing import Any

from rich import box
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Footer, Input, OptionList, Static
from textual.widgets.option_list import Option

from sift.service import SiftService
from sift.watch import (
    TreeNodeItem,
    TreeThreadGroup,
    collect_treemail_snapshot,
    format_relative_age,
)
from sift.workspace import ResolvedWorkspace

_BADGE_COLORS = {
    "ok": "#3FB950",
    "warn": "#E3B341",
    "err": "#FF6B6B",
    "info": "#58A6FF",
    "purp": "#BC8CFF",
    "muted": "#8B949E",
}

_FILTERS: tuple[tuple[str, str, str], ...] = (
    ("all", "1", "All"),
    ("needs", "2", "Needs You"),
    ("tasks", "3", "Tasks"),
    ("jobs", "4", "Jobs/PRs"),
    ("reviews", "5", "Reviews"),
    ("leases", "6", "Leases"),
)


class LegendModal(ModalScreen[None]):
    """Plain-English status badge and keybinding glossary modal."""

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
        Binding("question_mark", "dismiss", "Close"),
        Binding("q", "dismiss", "Close"),
    ]

    CSS = """
    LegendModal {
        align: center middle;
        background: rgba(5, 8, 13, 0.78);
    }
    #legend-card {
        width: 78;
        max-width: 94%;
        height: auto;
        max-height: 85%;
        background: #161B22;
        border: round #58A6FF;
        padding: 1 2;
    }
    """

    def compose(self) -> ComposeResult:
        t = Table(title="Sift TreeMail — Status Legend & Keys", box=box.SIMPLE_HEAD, expand=True)
        t.add_column("Badge", width=11, style="bold")
        t.add_column("Plain-English Meaning")
        rows = [
            ("[bold #FF6B6B]DECIDE[/]", "An agent escalated a deadlock or decision to you."),
            ("[bold #FF6B6B]SPLIT[/]", "Revealed blind reviewers disagreed; check convergent hotspots."),
            ("[bold #3FB950]MERGE?[/]", "Isolated worktree edit is ready to diff & merge."),
            ("[bold #FF6B6B]FAILED[/]", "Dispatch job or post-edit verify_command failed."),
            ("[bold #FF6B6B]BLOCKED[/]", "Task cannot proceed; blocker reason shown in reader."),
            ("[bold #58A6FF]RUNNING[/]", "Background agent or worker job is actively executing."),
            ("[bold #E3B341]SEALED[/]", "Blind review hidden until all submit or deadline passes."),
            ("[bold #3FB950]HANDOFF[/]", "Structured cross-agent / cross-OS relay waiting for pickup."),
            ("[bold #E3B341]LOCK[/]", "Advisory file lease held by an active agent."),
            ("[bold #58A6FF]EVID[/]", "Reusable text evidence snippet (ev_...); previewed inline."),
            ("[bold #BC8CFF]DECISION[/]", "Append-only architectural decision record."),
        ]
        for b, desc in rows:
            t.add_row(b, desc)

        keys = Text.from_markup(
            "\n[bold #58A6FF]Keys:[/]  "
            "[bold]j/k[/] or [bold]↑/↓[/] walk tree  ·  "
            "[bold]Space[/] fold/unfold thread  ·  "
            "[bold]Tab[/] focus reader to scroll\n"
            "       [bold]1-6[/] filter view  ·  "
            "[bold]r[/] reply as admin  ·  "
            "[bold]e[/] ack message  ·  "
            "[bold]a[/] all-workspaces  ·  "
            "[bold]R[/] refresh  ·  "
            "[bold]q[/] quit\n\n"
            "[dim]Press Esc or ? to close[/]"
        )
        yield Vertical(Static(Group(t, keys)), id="legend-card")


class SiftTreeMailApp(App[None]):
    """Sift TreeMail: nested thread tree (top) + full-width diff/message reader (bottom)."""

    TITLE = "Sift TreeMail"
    CSS = """
    Screen {
        background: #0D1117;
        color: #E6EDF3;
    }
    #top-bar {
        dock: top;
        height: 2;
        background: #161B22;
        border-bottom: solid #30363D;
        padding: 0 1;
    }
    #tree-pane {
        height: 44%;
        min-height: 7;
        background: #0B0E14;
        border-bottom: heavy #30363D;
    }
    #tree-list {
        height: 1fr;
        background: #0B0E14;
        border: none;
        padding: 0 1;
    }
    #tree-list:focus {
        border: none;
    }
    #tree-list > .option-list--option-highlighted {
        background: #1F3A5F;
        color: #FFFFFF;
    }
    #reader-scroll {
        height: 1fr;
        background: #0D1117;
        padding: 1 2;
    }
    #reader-scroll:focus {
        border-left: solid #58A6FF;
    }
    #reply-bar {
        dock: bottom;
        height: 3;
        background: #161B22;
        border-top: solid #58A6FF;
        padding: 0 1;
        display: none;
    }
    #reply-bar.visible {
        display: block;
    }
    #reply-input {
        background: #0D1117;
        border: none;
        color: #E6EDF3;
    }
    Footer {
        background: #161B22;
        color: #8B949E;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("space", "toggle_fold", "Fold/Unfold"),
        Binding("tab", "toggle_focus", "Pane"),
        Binding("r", "start_reply", "Reply"),
        Binding("e", "ack_selected", "Ack"),
        Binding("1", "filter_1", "All", show=False),
        Binding("2", "filter_2", "Needs You"),
        Binding("3", "filter_3", "Tasks", show=False),
        Binding("4", "filter_4", "Jobs", show=False),
        Binding("5", "filter_5", "Reviews", show=False),
        Binding("6", "filter_6", "Leases", show=False),
        Binding("a", "toggle_all_ws", "All-WS"),
        Binding("R", "force_refresh", "Refresh"),
        Binding("question_mark", "show_legend", "Legend"),
    ]

    def __init__(
        self,
        service: SiftService,
        ws: ResolvedWorkspace,
        *,
        interval: float = 2.0,
        all_workspaces: bool = False,
    ) -> None:
        super().__init__()
        self.service = service
        self.ws = ws
        self.interval = max(0.5, float(interval))
        self.all_workspaces = all_workspaces
        self.active_filter = "all"
        self.snapshot: dict[str, Any] | None = None
        self.collapsed_roots: set[str] = {"grp:leases", "grp:knowledge"}
        self.visible_nodes: list[TreeNodeItem] = []
        self.selected_node_id: str | None = None
        self._reply_target_thread: str | None = None
        self._status_flash: str = ""

    def compose(self) -> ComposeResult:
        yield Static("", id="top-bar")
        with Vertical(id="tree-pane"):
            yield OptionList(id="tree-list")
        with VerticalScroll(id="reader-scroll"):
            yield Static("Loading Sift workspace...", id="reader-content")
        with Vertical(id="reply-bar"):
            yield Input(placeholder="Reply to thread as human admin (Enter to send, Esc to cancel)...", id="reply-input")
        yield Footer()

    def on_mount(self) -> None:
        self._poll_snapshot()
        self.set_interval(self.interval, self._poll_snapshot)
        self.query_one("#tree-list", OptionList).focus()

    @work(thread=True, exclusive=True)
    def _poll_snapshot(self) -> None:
        try:
            snap = collect_treemail_snapshot(
                self.service, self.ws, all_workspaces=self.all_workspaces
            )
            self.call_from_thread(self._apply_snapshot, snap)
        except Exception as exc:
            self.call_from_thread(self._show_error, str(exc))

    def _show_error(self, message: str) -> None:
        self._status_flash = f"Poll error: {message[:80]}"
        self._render_top_bar()

    def _apply_snapshot(self, snap: dict[str, Any]) -> None:
        self.snapshot = snap
        self._render_top_bar()
        self._rebuild_tree()

    def _render_top_bar(self) -> None:
        bar = self.query_one("#top-bar", Static)
        if not self.snapshot:
            bar.update("[bold #E3B341]SIFT TREEMAIL[/] · loading...")
            return
        snap = self.snapshot
        ws_name = snap["workspace"]["project_name"]
        scope = f"{ws_name} [dim](+all jobs)[/]" if self.all_workspaces else ws_name
        w = snap["worker"]
        w_str = (
            f"[bold #3FB950]● RUN[/] [dim]{w.get('pid')}[/]"
            if w.get("running")
            else ("[yellow]○ STOPPED[/]" if w.get("enabled") else "[dim]○ OFF[/]")
        )
        s = snap["sync"]
        if s.get("enabled"):
            s_state = str(s.get("state", ""))
            s_col = "#3FB950" if s_state == "in_sync" else ("#E3B341" if s_state == "local_ahead" else "#FF6B6B")
            s_str = f"[{s_col}]{s_state}[/] [dim]g{s.get('local_generation', 0)}[/]"
        else:
            s_str = "[dim]off[/]"

        leases_by_owner = snap.get("leases_by_owner", {})
        if snap["agents"]:
            peer_chips = " ".join(
                f"[#3FB950]●[/][bold]{a.agent_id}[/]"
                + (f"[#E3B341]({leases_by_owner[a.agent_id]}L)[/]" if leases_by_owner.get(a.agent_id) else "")
                for a in snap["agents"]
            )
        else:
            peer_chips = "[dim]no active peers[/]"

        line1 = (
            f"[bold #E3B341]SIFT TREEMAIL[/]  [bold #FFFFFF]{scope}[/]  "
            f"[dim]│[/] Worker {w_str}  "
            f"[dim]│[/] Sync {s_str}  "
            f"[dim]│[/] Peers: {peer_chips}  "
            f"[dim]│ {snap['captured_at']}[/]"
        )

        # Filter pills on line 2
        groups: list[TreeThreadGroup] = snap["groups"]
        counts = {
            "all": len(groups),
            "needs": sum(1 for g in groups if "needs" in g.categories),
            "tasks": sum(1 for g in groups if "tasks" in g.categories),
            "jobs": sum(1 for g in groups if "jobs" in g.categories),
            "reviews": sum(1 for g in groups if "reviews" in g.categories),
            "leases": sum(1 for g in groups if "leases" in g.categories),
        }
        pills: list[str] = []
        for key, shortcut, label in _FILTERS:
            cnt = counts.get(key, 0)
            if key == self.active_filter:
                pills.append(f"[bold #FFFFFF on #1F6FEB] {shortcut} {label}({cnt}) [/]")
            else:
                col = "#FF6B6B" if (key == "needs" and cnt > 0) else "#8B949E"
                pills.append(f"[{col}]\\[{shortcut}] {label}({cnt})[/]")

        flash = f"   [bold #3FB950]✓ {self._status_flash}[/]" if self._status_flash else ""
        line2 = "  ".join(pills) + flash
        bar.update(Text.from_markup(f"{line1}\n{line2}", overflow="ellipsis"))

    def _filtered_groups(self) -> list[TreeThreadGroup]:
        if not self.snapshot:
            return []
        groups: list[TreeThreadGroup] = self.snapshot["groups"]
        if self.active_filter == "all":
            return groups
        return [g for g in groups if self.active_filter in g.categories]

    def _format_tree_option(self, item: TreeNodeItem, *, is_last_child: bool, has_children: bool, is_collapsed: bool) -> Text:
        color = _BADGE_COLORS.get(item.badge_style, "#8B949E")
        t = Text(no_wrap=True, overflow="ellipsis")
        if item.depth == 0:
            if has_children:
                fold = "▸ " if is_collapsed else "▾ "
                t.append(fold, style="#58A6FF")
            else:
                t.append("● ", style=color if item.needs_you else "#58A6FF")
        else:
            indent = "  " * max(0, item.depth - 1)
            branch = "└─► " if is_last_child else "├─► "
            t.append(indent + branch, style="#484F58")

        t.append(f"{item.kind:<8}", style=f"bold {color}")
        t.append(" ")
        actor = item.actor[:11]
        t.append(f"{actor:<11}", style="#79C0FF" if item.depth == 0 else "#8B949E")
        t.append(" ")

        title_style = "bold #FFFFFF" if (item.depth == 0 and (item.needs_you or item.is_unread)) else (
            "#E6EDF3" if item.depth == 0 else "#C9D1D9"
        )
        t.append(item.title, style=title_style)

        age = format_relative_age(item.timestamp)
        if age and age != "-":
            t.append(f"  ({age})", style="#6E7681")
        return t

    def _rebuild_tree(self) -> None:
        olist = self.query_one("#tree-list", OptionList)
        groups = self._filtered_groups()
        flat: list[TreeNodeItem] = []
        options: list[Option] = []

        # Auto-expand leases/knowledge if the user specifically filtered to that category
        auto_expand_leases = self.active_filter == "leases"

        for g in groups:
            has_kids = bool(g.children)
            collapsed = (
                g.root_id in self.collapsed_roots
                and not (auto_expand_leases and g.root_id == "grp:leases")
            )
            flat.append(g.root)
            options.append(
                Option(
                    self._format_tree_option(
                        g.root,
                        is_last_child=False,
                        has_children=has_kids,
                        is_collapsed=collapsed,
                    ),
                    id=g.root.node_id,
                )
            )
            if has_kids and not collapsed:
                for idx, ch in enumerate(g.children):
                    flat.append(ch)
                    options.append(
                        Option(
                            self._format_tree_option(
                                ch,
                                is_last_child=(idx == len(g.children) - 1),
                                has_children=False,
                                is_collapsed=False,
                            ),
                            id=ch.node_id,
                        )
                    )

        self.visible_nodes = flat
        prev_id = self.selected_node_id

        olist.clear_options()
        if not options:
            olist.add_option(Option(Text("  ✓ Nothing matching this filter — all clear!", style="#3FB950"), id="__empty__"))
            self.selected_node_id = None
            self._render_reader(None)
            return

        olist.add_options(options)

        target_idx = 0
        if prev_id is not None:
            for i, node in enumerate(flat):
                if node.node_id == prev_id:
                    target_idx = i
                    break
        olist.highlighted = target_idx
        self.selected_node_id = flat[target_idx].node_id
        self._render_reader(flat[target_idx])

    def _current_node(self) -> TreeNodeItem | None:
        if not self.selected_node_id:
            return None
        for n in self.visible_nodes:
            if n.node_id == self.selected_node_id:
                return n
        return None

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        oid = event.option.id
        if not oid or oid == "__empty__":
            return
        self.selected_node_id = oid
        self._render_reader(self._current_node())

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        # Clicking/pressing Enter on a root node toggles its fold state cleanly
        node = self._current_node()
        if node and node.depth == 0:
            self.action_toggle_fold()

    # ---- Full-Width Bottom Reader Rendering ----

    def _render_reader(self, node: TreeNodeItem | None) -> None:
        reader = self.query_one("#reader-content", Static)
        if node is None:
            reader.update(
                Panel(
                    "[bold #3FB950]All clear![/]\n\n"
                    "No open items in this filter. Press [bold]1[/] for All, [bold]a[/] to toggle all workspaces, or [bold]?[/] for the badge legend.",
                    title="Sift Reader",
                    border_style="#30363D",
                    box=box.ROUNDED,
                )
            )
            return

        detail = node.detail
        dtype = detail.get("type")
        color = _BADGE_COLORS.get(node.badge_style, "#58A6FF")

        header_line = Text.from_markup(
            f"[bold {color}]\\[{node.kind}][/]  [bold #FFFFFF]{node.title}[/]\n"
            f"[dim]Actor:[/] [#79C0FF]{node.actor}[/]  [dim]│ Age:[/] {format_relative_age(node.timestamp)}  "
            + (f"[dim]│ Thread:[/] {node.thread_id}  " if node.thread_id else "")
            + (f"[dim]│ Next CLI:[/] [bold #E3B341]{node.cli_hint}[/]" if node.cli_hint else "")
        )
        parts: list[RenderableType] = [Panel(header_line, border_style=color, box=box.ROUNDED, padding=(0, 1))]

        if dtype == "job":
            j = detail["job"]
            meta = Table.grid(padding=(0, 2))
            meta.add_column(style="dim", width=16)
            meta.add_column()
            meta.add_row("Job ID", f"{j.id} ({j.job_type}, status={j.status})")
            meta.add_row("Target / Model", f"{j.target_agent}  ·  {j.model or 'default'} / {j.effort or '-'}")
            if j.worktree_branch:
                meta.add_row("Worktree Branch", f"[#79C0FF]{j.worktree_branch}[/]  (status={j.worktree_status}, commit={(j.worktree_commit_sha or '')[:12] or '-'})")
            if j.changed_files:
                meta.add_row("Changed Files", ", ".join(j.changed_files))
            if j.verify_command:
                vc = "#3FB950" if j.verify_status == "passed" else "#FF6B6B"
                meta.add_row("Verification", f"[bold {vc}]{(j.verify_status or 'pending').upper()}[/] (exit={j.verify_exit_code}) · `{j.verify_command}`")
            if j.peer_review_job_id:
                meta.add_row("Peer Review", f"{j.review_by} → {j.peer_review_job_id}")
            if j.reviewed_edit_job_id:
                meta.add_row("Reviewed Edit", j.reviewed_edit_job_id)
            if j.error_message:
                meta.add_row("Error", f"[bold #FF6B6B]{j.error_code}: {j.error_message}[/]")
            parts.append(Panel(meta, title="Job Metadata", border_style="#30363D", box=box.ROUNDED))

            if j.verify_output:
                parts.append(Panel(Text(j.verify_output[:3000]), title="Verification Output", border_style="#3FB950" if j.verify_status == "passed" else "#FF6B6B", box=box.ROUNDED))
            if j.diff_patch:
                parts.append(Panel(Syntax(j.diff_patch[:12000], "diff", theme="monokai", word_wrap=False), title=f"Git Diff ({j.worktree_branch})", border_style="#58A6FF", box=box.ROUNDED))
            elif j.result_summary:
                parts.append(Panel(Text(j.result_summary[:4000]), title="Agent Response", border_style="#30363D", box=box.ROUNDED))

        elif dtype == "review":
            r = detail["review"]
            parts.append(Panel(Text(r.problem_statement), title=f"Problem Statement ({r.id})", border_style="#30363D", box=box.ROUNDED))
            if r.digest:
                d = r.digest
                mat = Table(box=box.SIMPLE_HEAD, expand=True)
                mat.add_column("Reviewer", style="bold #79C0FF")
                mat.add_column("Verdict")
                mat.add_column("Severity")
                mat.add_column("Confidence", justify="right")
                for row in d.get("reviewer_matrix", []):
                    vc = "#3FB950" if "approve" in row["verdict"] else "#FF6B6B"
                    mat.add_row(row["reviewer"], f"[{vc}]{row['verdict']}[/]", row["severity"], f"{row['confidence']:.2f}")
                digest_items: list[RenderableType] = [
                    Text.from_markup(
                        f"Outcome: [bold {'#FF6B6B' if d.get('is_split') else '#3FB950'}]{d.get('outcome')}[/]  ·  "
                        f"Max severity: [bold]{d.get('highest_severity')}[/]  ·  "
                        f"Confidence spread: {d.get('confidence_spread', 0.0):.2f}"
                    ),
                    mat,
                ]
                if d.get("convergent_hotspots"):
                    hs_lines = [
                        f"  • [#E3B341]{h['path']}[/] (independently flagged by {', '.join(h['reviewers'])})"
                        for h in d["convergent_hotspots"]
                    ]
                    digest_items.append(Text.from_markup("[bold #E3B341]Convergent Hotspots (2+ reviewers):[/]\n" + "\n".join(hs_lines)))
                if d.get("unresolved_concerns"):
                    c_lines = [f"  • [{c['reviewer']}] {c['concern']}" for c in d["unresolved_concerns"]]
                    digest_items.append(Text.from_markup("[bold]Unresolved Concerns:[/]\n" + "\n".join(c_lines)))
                parts.append(Panel(Group(*digest_items), title="Disagreement Digest", border_style="#FF6B6B" if d.get("is_split") else "#3FB950", box=box.ROUNDED))
            for sub in r.submissions:
                parts.append(
                    Panel(
                        Text(sub.summary),
                        title=f"Submission: {sub.reviewer} ({sub.verdict}, {sub.severity}, conf={sub.confidence:.2f})",
                        border_style="#30363D",
                        box=box.ROUNDED,
                    )
                )

        elif dtype == "escalation":
            esc = detail["escalation"]
            lines = [f"[bold]{esc.title}[/] (priority={esc.priority}, status={esc.status})", "", esc.summary]
            if esc.options:
                lines.append("\n[bold #E3B341]Options:[/]")
                for idx, opt in enumerate(esc.options, 1):
                    lines.append(f"  {idx}. {opt}")
            if esc.positions:
                lines.append("\n[bold #58A6FF]Agent Positions:[/]")
                for k, v in esc.positions.items():
                    lines.append(f"  • {k}: {v}")
            parts.append(Panel(Text.from_markup("\n".join(lines)), title=f"Escalation {esc.id}", border_style="#FF6B6B", box=box.ROUNDED))

        elif dtype == "objection":
            obj = detail["objection"]
            txt = f"Target: {obj.target_type}:{obj.target_id}  ·  Severity: {obj.severity}  ·  Status: {obj.status}\n\n{obj.rationale}"
            if obj.evidence:
                txt += "\n\nEvidence:\n" + "\n".join(f"  - {e}" for e in obj.evidence)
            parts.append(Panel(Text(txt), title=f"Objection {obj.id}", border_style="#E3B341", box=box.ROUNDED))

        elif dtype == "task":
            tk = detail["task"]
            meta = Table.grid(padding=(0, 2))
            meta.add_column(style="dim", width=16)
            meta.add_column()
            meta.add_row("Task ID", f"{tk.id}  (status={tk.status}, priority={tk.priority})")
            meta.add_row("Owner", tk.owner or "unclaimed (open)")
            if tk.blocked_reason:
                meta.add_row("Blocked Reason", f"[bold #FF6B6B]{tk.blocked_reason}[/]")
            if tk.dependencies:
                meta.add_row("Dependencies", ", ".join(tk.dependencies))
            if tk.acceptance_criteria:
                meta.add_row("Criteria", "\n".join(f"• {c}" for c in tk.acceptance_criteria))
            parts.append(Panel(meta, title="Task Details", border_style="#30363D", box=box.ROUNDED))
            if tk.description:
                parts.append(Panel(Text(tk.description[:4000]), title="Description", border_style="#30363D", box=box.ROUNDED))

        elif dtype == "handoff":
            ho = detail["handoff"]
            lines = [
                f"From: [bold #79C0FF]{ho.created_by}[/] → [bold #79C0FF]{ho.target_agent or 'any'}[/]  ·  Origin: {ho.machine_label or ho.source_os or '-'}",
                f"Git: [bold]{ho.git_branch or '-'}[/] @ {(ho.git_commit_sha or '')[:12] or '-'}",
                "",
                ho.summary,
            ]
            if ho.next_steps:
                lines.append("\n[bold #3FB950]Next Steps:[/]")
                lines.extend(f"  • {s}" for s in ho.next_steps)
            if ho.blockers:
                lines.append("\n[bold #E3B341]Blockers:[/]")
                lines.extend(f"  • {b}" for b in ho.blockers)
            if ho.files_touched:
                lines.append("\n[dim]Files touched:[/] " + ", ".join(ho.files_touched))
            parts.append(Panel(Text.from_markup("\n".join(lines)), title=f"Structured Handoff {ho.id}", border_style="#3FB950", box=box.ROUNDED))

        elif dtype == "evidence":
            ev = detail["evidence"]
            try:
                ev_data = self.service.get_evidence(self.ws, evidence_id=ev.id, start_line=1, max_lines=150)
                sl = ev_data["slice"]
                meta_txt = (
                    f"Kind: {ev.kind}  ·  Lines: {sl['start_line']}-{sl['end_line']} of {sl['total_lines']}  ·  "
                    f"Origin: {ev.machine_label or ev.source_os or '-'}  ·  SHA-256: {ev.sha256[:12]}"
                )
                if ev.command:
                    meta_txt += f"\nCommand: {ev.command} (exit={ev.exit_code})"
                parts.append(Panel(Text(meta_txt), title=f"Evidence {ev.id}", border_style="#58A6FF", box=box.ROUNDED))
                lexer = "diff" if ev.kind == "diff" else "text"
                parts.append(Panel(Syntax(sl["content"], lexer, theme="monokai", line_numbers=True, start_line=sl["start_line"]), title=ev.title, border_style="#30363D", box=box.ROUNDED))
            except Exception as exc:
                parts.append(Panel(Text(f"Could not load evidence: {exc}"), border_style="#FF6B6B"))

        elif dtype == "message":
            m = detail["message"]
            head = f"From: {m.sender} → {', '.join(m.recipients)}  ·  Kind: {m.kind}  ·  Priority: {m.priority}\nSubject: {m.subject or '(no subject)'}"
            parts.append(Panel(Text(head), border_style="#30363D", box=box.ROUNDED))
            parts.append(Panel(Text(m.body[:6000]), title=f"Message {m.id}", border_style="#58A6FF", box=box.ROUNDED))

        elif dtype == "thread":
            msgs = detail.get("messages", [])
            for m in msgs[-10:]:
                parts.append(
                    Panel(
                        Text(m.body[:2000]),
                        title=f"{m.sender} → {', '.join(m.recipients)} ({format_relative_age(m.created_at)} ago · {m.kind})",
                        border_style="#30363D",
                        box=box.ROUNDED,
                    )
                )

        elif dtype == "lease":
            le = detail["lease"]
            parts.append(
                Panel(
                    Text(f"File: {le.file_path}\nOwner: {le.owner}\nPurpose: {le.purpose or '-'}\nExpires: {le.expires_at}"),
                    title=f"Advisory File Lease {le.id}",
                    border_style="#E3B341",
                    box=box.ROUNDED,
                )
            )

        elif dtype == "leases_summary":
            lt = Table(box=box.SIMPLE_HEAD, expand=True)
            lt.add_column("File", style="#E3B341")
            lt.add_column("Owner", style="#79C0FF")
            lt.add_column("Purpose", style="dim")
            lt.add_column("Expires", justify="right", style="dim")
            for le in detail["leases"]:
                lt.add_row(le.file_path, le.owner, le.purpose or "-", le.expires_at[11:19] + "Z")
            parts.append(Panel(lt, title="All Active File Leases", border_style="#E3B341", box=box.ROUNDED))

        elif dtype == "decision":
            dec = detail["decision"]
            txt = f"Status: {dec.status} ({dec.decision_type})\nProposed by: {dec.proposed_by}  ·  Approved by: {dec.approved_by or 'pending'}\n\nSummary:\n{dec.summary}\n\nRationale:\n{dec.rationale}"
            parts.append(Panel(Text(txt), title=f"Decision {dec.id}", border_style="#BC8CFF", box=box.ROUNDED))

        elif dtype == "knowledge_summary":
            kt = Table(box=box.SIMPLE_HEAD, expand=True)
            kt.add_column("Type", style="bold")
            kt.add_column("ID", style="dim")
            kt.add_column("Title")
            for dec in detail.get("decisions", [])[:8]:
                kt.add_row("[#BC8CFF]DECISION[/]", dec.id, f"{dec.title} ({dec.status})")
            for ev in detail.get("evidence", [])[:10]:
                kt.add_row("[#58A6FF]EVIDENCE[/]", ev.id, f"{ev.title} ({ev.kind}, {ev.line_count}L)")
            parts.append(Panel(kt, title="Decisions & Evidence Ledger", border_style="#BC8CFF", box=box.ROUNDED))

        reader.update(Group(*parts))
        self.query_one("#reader-scroll", VerticalScroll).scroll_home(animate=False)

    # ---- Interactive Actions ----

    def _set_filter(self, key: str) -> None:
        self.active_filter = key
        self._status_flash = ""
        self._render_top_bar()
        self._rebuild_tree()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Never let single-key App shortcuts hijack typing inside the inline reply Input."""
        if isinstance(self.focused, Input):
            return False
        return True

    def action_filter_1(self) -> None: self._set_filter("all")
    def action_filter_2(self) -> None: self._set_filter("needs")
    def action_filter_3(self) -> None: self._set_filter("tasks")
    def action_filter_4(self) -> None: self._set_filter("jobs")
    def action_filter_5(self) -> None: self._set_filter("reviews")
    def action_filter_6(self) -> None: self._set_filter("leases")

    def action_cursor_down(self) -> None:
        olist = self.query_one("#tree-list", OptionList)
        if olist.has_focus:
            olist.action_cursor_down()
        else:
            self.query_one("#reader-scroll", VerticalScroll).scroll_down(animate=False)

    def action_cursor_up(self) -> None:
        olist = self.query_one("#tree-list", OptionList)
        if olist.has_focus:
            olist.action_cursor_up()
        else:
            self.query_one("#reader-scroll", VerticalScroll).scroll_up(animate=False)

    def action_toggle_focus(self) -> None:
        olist = self.query_one("#tree-list", OptionList)
        rscroll = self.query_one("#reader-scroll", VerticalScroll)
        if olist.has_focus:
            rscroll.focus()
        else:
            olist.focus()

    def action_toggle_fold(self) -> None:
        node = self._current_node()
        if not node:
            return
        rid = node.root_id
        if rid in self.collapsed_roots:
            self.collapsed_roots.remove(rid)
        else:
            self.collapsed_roots.add(rid)
            self.selected_node_id = rid
        self._rebuild_tree()

    def action_toggle_all_ws(self) -> None:
        self.all_workspaces = not self.all_workspaces
        self._status_flash = "Showing all workspaces' jobs" if self.all_workspaces else f"Scoped to {self.ws.project_name}"
        self._poll_snapshot()

    def action_force_refresh(self) -> None:
        self._status_flash = "Refreshed"
        self._poll_snapshot()

    def action_show_legend(self) -> None:
        self.push_screen(LegendModal())

    def action_ack_selected(self) -> None:
        node = self._current_node()
        if not node or not node.message_id:
            self._status_flash = "Select a message node to acknowledge"
            self._render_top_bar()
            return
        try:
            admin_id = self.service.reload_config().human_admin_id
            self.service.acknowledge_message(self.ws, actor=admin_id, message_id=node.message_id)
            self._status_flash = f"Acknowledged {node.message_id}"
            self._poll_snapshot()
        except Exception as exc:
            self._status_flash = f"Ack failed: {exc}"
            self._render_top_bar()

    def action_start_reply(self) -> None:
        node = self._current_node()
        self._reply_target_thread = node.thread_id if node else None
        bar = self.query_one("#reply-bar", Vertical)
        inp = self.query_one("#reply-input", Input)
        target_desc = self._reply_target_thread or "new broadcast thread"
        inp.placeholder = f"Reply to {target_desc} as admin (Enter to send, Esc to cancel)..."
        inp.value = ""
        bar.add_class("visible")
        inp.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "reply-input":
            return
        body = event.value.strip()
        bar = self.query_one("#reply-bar", Vertical)
        bar.remove_class("visible")
        self.query_one("#tree-list", OptionList).focus()
        if not body:
            return
        try:
            cfg = self.service.reload_config()
            admin_id = cfg.human_admin_id
            recipients = [p.id for p in cfg.participants if p.id != admin_id]
            self.service.send_message(
                ws=self.ws,
                sender=admin_id,
                recipients=recipients,
                body=body,
                thread_id=self._reply_target_thread,
            )
            self._status_flash = "Sent admin reply"
            self._poll_snapshot()
        except Exception as exc:
            self._status_flash = f"Reply failed: {exc}"
            self._render_top_bar()

    def on_key(self, event: Any) -> None:
        if event.key == "escape":
            bar = self.query_one("#reply-bar", Vertical)
            if bar.has_class("visible"):
                bar.remove_class("visible")
                self.query_one("#tree-list", OptionList).focus()


def run_treemail_tui(
    service: SiftService,
    ws: ResolvedWorkspace,
    *,
    interval: float = 2.0,
    all_workspaces: bool = False,
) -> None:
    """Launch the interactive Textual Sift TreeMail TUI."""
    app = SiftTreeMailApp(
        service=service,
        ws=ws,
        interval=interval,
        all_workspaces=all_workspaces,
    )
    app.run()
