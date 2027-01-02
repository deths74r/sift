"""Embedded starter templates kept inside `coop` (never cluttering repo vaults)."""

from __future__ import annotations


def render_manifest(*, vault: str, sift: bool) -> str:
    sift_str = "true" if sift else "false"
    return f'version = 1\nvault = "{vault}"\nsift = {sift_str}\n'


def render_home(*, project_name: str, today: str, with_roadmap: bool, with_open_questions: bool) -> str:
    links = [
        "- **[[Decisions]]** — Locked choices we don't want to keep re-debating.",
    ]
    if with_roadmap:
        links.insert(0, "- **[[Roadmap]]** — What we're building next, what's proven, and what isn't checked yet.")
    if with_open_questions:
        links.append("- **[[Open-Questions]]** — Open choices waiting on feedback or evidence.")
    links_txt = "\n".join(links)
    return (
        f"# {project_name} Planning Home\n\n"
        f"- **Summary:** Short plain-English overview of what {project_name} does and where it stands.\n"
        "- **Needs from you:** Nothing right now.\n"
        f"- **As of:** {today}\n\n"
        "## Where Everything Lives\n\n"
        f"{links_txt}\n\n"
        "## Agent details\n"
        "- Update this file only on milestones or merges to the default branch.\n"
    )


def render_decisions_index(*, project_name: str) -> str:
    return (
        "# Decisions\n\n"
        f"Short index of locked decisions for {project_name}. "
        "Add one plain-slug Markdown file per decision under `decisions/` and link it below.\n"
    )


def render_roadmap(*, project_name: str, today: str) -> str:
    return (
        f"# {project_name} Roadmap\n\n"
        f"- **Summary:** Active outcomes for {project_name} in plain English.\n"
        "- **Needs from you:** Nothing right now.\n"
        f"- **As of:** {today}\n\n"
        "## Active Outcomes\n\n"
        "### 1. First milestone\n"
        "- **What gets better:** Describe the real-world outcome for users.\n"
        "- **Progress:** Planned\n"
        "- **Proof:** Not verified (not built yet).\n\n"
        "## Agent details\n"
        "- Link from [[Home]] and [[Decisions]]. Keep live tasks and file locks in Sift when enabled.\n"
    )


def render_open_questions() -> str:
    return (
        "# Open Questions\n\n"
        "Open choices we do not want to guess on before real use or evidence settles them.\n\n"
        "## Agent details\n"
        "- Linked from [[Home]]. Move settled choices into [[Decisions]] (with one note under `decisions/`).\n"
    )


def render_agents_md(*, project_name: str, vault: str, sift: bool) -> str:
    sift_line = (
        "- **Sift coordination:** Enabled (`sift = true` in `.coop.toml`). Keep live tasks, file locks, handoffs, and second opinions in Sift—never duplicate them in `planning/`.\n"
        if sift
        else "- **Sift coordination:** Disabled (`sift = false` in `.coop.toml`). Skip Sift MCP calls even if Sift is installed globally; put branch handoffs in `planning/handoffs/<branch>.md`.\n"
    )
    return (
        f"# {project_name} (`AGENTS.md`)\n\n"
        "Shared repository instructions for all coding agents (Antigravity, Claude Code, Codex, OpenCode).\n\n"
        "## Communication\n"
        "- Lead with a concise plain-English summary. Whenever you need the human to pick between options, approve something, or answer questions, immediately invoke your client's interactive question prompt instead of listing questions in prose (fall back to short numbered choices only if your client has no question tool).\n\n"
        "## Planning & Coordination\n"
        f"- **Vault:** `{vault}/` (start at `{vault}/Home.md`; manifest: `.coop.toml`). Never put executable commands in `.coop.toml`.\n"
        f"{sift_line}"
        "- Keep `Home.md` to one screen and update it only on milestones or merges to the default branch.\n"
        "- Separate progress, blockers, and proof (always state what was *not* checked).\n\n"
        "## Build & Test Commands\n"
        "- Fill in exact setup, test, and lint commands for this repository.\n"
    )
