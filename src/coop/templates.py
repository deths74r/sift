"""Embedded starter templates kept inside `coop` (never cluttering repo vaults)."""

from __future__ import annotations


def render_manifest(*, vault: str, sift: bool, strict_layout: bool = True) -> str:
    sift_str = "true" if sift else "false"
    strict_str = "true" if strict_layout else "false"
    return f'version = 1\nvault = "{vault}"\nsift = {sift_str}\nstrict_layout = {strict_str}\n'


def render_home(
    *,
    project_name: str,
    today: str,
    roadmap_stem: str | None,
    decisions_stem: str,
    open_questions_stem: str | None,
) -> str:
    links: list[str] = []
    if roadmap_stem:
        links.append(
            f"- **[[{roadmap_stem}]]** — The single current roadmap (outcomes, blockers, and proof)."
        )
    links.append(
        f"- **[[{decisions_stem}]]** — Locked choices we don't want to keep re-debating."
    )
    if open_questions_stem:
        links.append(
            f"- **[[{open_questions_stem}]]** — Open choices waiting on feedback or evidence."
        )
    roadmap_line = f"- **Current roadmap:** [[{roadmap_stem}]]\n" if roadmap_stem else ""
    links_txt = "\n".join(links)
    return (
        f"# {project_name} Planning Home\n\n"
        f"- **Summary:** Short plain-English overview of what {project_name} does and where it stands.\n"
        "- **Needs from you:** Nothing right now.\n"
        f"{roadmap_line}"
        f"- **As of:** {today}\n\n"
        "## Where Everything Lives\n\n"
        f"{links_txt}\n\n"
        "## Agent details\n"
        "- Update this file only on milestones or merges to the default branch, and never add a second roadmap file.\n"
    )


def render_decisions_index(*, project_name: str) -> str:
    return (
        "# Decisions\n\n"
        f"Short index of locked decisions for {project_name}. "
        "Add one plain-slug Markdown file per decision under `decisions/` and link it below.\n"
    )


def render_roadmap(*, project_name: str, today: str, home_stem: str, decisions_stem: str) -> str:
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
        f"- Linked from [[{home_stem}]] and [[{decisions_stem}]]. Edit this file in place—never spawn a rival roadmap.\n"
    )


def render_open_questions(*, home_stem: str, decisions_stem: str) -> str:
    return (
        "# Open Questions\n\n"
        "Open choices we do not want to guess on before real use or evidence settles them.\n\n"
        "## Agent details\n"
        f"- Linked from [[{home_stem}]]. Move settled choices into [[{decisions_stem}]] (with one note under `decisions/`).\n"
    )


def render_agents_md(*, project_name: str, vault: str, sift: bool, home_rel: str, roadmap_rel: str) -> str:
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
        f"- **Vault:** `{vault}/` (start at `{vault}/{home_rel}`; manifest: `.coop.toml`). Never put executable commands in `.coop.toml`.\n"
        f"- **One canonical roadmap:** `{vault}/{roadmap_rel}` is the only current plan. Edit it in place and update it in the same commit when work changes an outcome or settles a question—never spawn rival roadmaps, dated pause snapshots, or loose scratch notes.\n"
        f"{sift_line}"
        "- Keep `Home.md` to one screen and separate progress, blockers, and proof (always state what was *not* checked).\n\n"
        "## Build & Test Commands\n"
        "- Fill in exact setup, test, and lint commands for this repository.\n"
    )
