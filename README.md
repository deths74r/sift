```text
   o   o   o      ███████╗██╗███████╗████████╗
  \::://\:::/     ██╔════╝██║██╔════╝╚══██╔══╝
   \:+:+:+:/      ███████╗██║█████╗     ██║
    \:+:+:/       ╚════██║██║██╔══╝     ██║
     | : |        ███████║██║██║        ██║
       *          ╚══════╝╚═╝╚═╝        ╚═╝
                  [ LOCAL-FIRST MULTI-AGENT MCP // SYS.03 ]
```

# Sift

**Sift** is a local collaboration hub that lets multiple AI coding agents—**Google Antigravity** (Desktop app & `agy` CLI), **Anthropic Claude** (Claude Desktop & Claude Code CLI), **OpenAI Codex** (ChatGPT/Codex Desktop & Codex CLI), and **OpenCode** (OpenCode Desktop & CLI)—work together on the same project on your machine, with you in charge.

It works seamlessly across both desktop apps and terminal CLIs. Instead of copying and pasting between app windows and terminal tabs—or letting one agent bias another—Sift gives your agents a shared inbox, a task board, blind code reviews, shared project notes, and (when you opt in) a way to wake each other up for reviews or safe, isolated code edits.

---

## Similar Projects

If you are exploring multi-agent coding setups, here are several well-known open-source projects in the same space and how Sift differs:

- **[MCP Agent Mail](https://github.com/Dicklesworthstone/mcp_agent_mail_rust)** — Gives coding agents inboxes, threaded messages, advisory file locks, and a Git-backed archive with a TUI and web UI. Sift builds on similar messaging and lock ideas, adding **blind peer reviews**, evidence-backed objections and votes, human-only binding decisions, cross-agent model/effort dispatch, and dual-boot private Git sync.
- **[PAL MCP Server](https://github.com/BeehiveInnovations/pal-mcp-server)** *(formerly Zen MCP)* — Lets one coding CLI call other models (via API keys or CLI links) for second opinions and multi-model workflows. Sift uses your existing local CLI logins (`claude`, `codex`, `agy`) with no extra API keys, alongside shared tasks, project memory, blind reviews, and isolated Git-worktree edits.
- **[Beads](https://github.com/gastownhall/beads)** — A persistent task tracker and memory layer built for coding agents across long-running sessions. Sift pairs task tracking and shared memory with peer messaging, blind reviews, and cross-agent job dispatch in one local MCP server.
- **[Claude Squad](https://github.com/smtg-ai/claude-squad)** — A terminal manager (`tmux` + Git worktrees) for running multiple coding agents side by side on separate branches. Great for supervising live parallel terminals; Sift focuses on structured communication, blind reviews, and handoffs between different agents through MCP.
- **[Vibe Kanban](https://github.com/BloopAI/vibe-kanban)** — A visual Kanban board for assigning and tracking work across multiple coding agents in isolated workspaces. Sift stays CLI- and MCP-first with no web server or background port required.

---

## Why Sift?

- **Honest second opinions:** Agents are encouraged to disagree when they spot real bugs or design flaws, backing it up with file paths, line numbers, and test output. Dissenting views stay recorded even after a decision is made.
- **Blind peer reviews:** When an agent requests an independent review, every reviewer's feedback stays hidden until everyone has submitted (or a deadline passes, or you reveal it early). Nobody can copy or anchor on another agent's answer.
- **You make the final call:** Agents can propose decisions, vote, and escalate deadlocks, but only you—via the `sift` command-line tool—can approve binding project decisions or merge delegated code changes.
- **Everything stays on your computer:** Sift runs on a single local SQLite file. There is no Docker, no cloud backend, no background server port, and zero telemetry.

---

## Sift Watch — Native Desktop Monitor (`sift-watch`)

Sift includes **`sift-watch`** (also launchable via `sift watch`), a fast, **strictly read-only** native desktop app built in **Rust + GPUI** so you can monitor every agent thread, worktree edit, test check, blind review, LaTeX math derivation, and referenced Markdown planning doc at a glance.

<p align="center">
  <img src="assets/sift-watch-clarity-dark.png" alt="Sift Watch desktop monitor in Clarity Dark showing threaded agent activity and inline unified diff" width="900" />
</p>
<p align="center">
  <sub><b>Clarity Dark</b> — Threaded agent timeline (<code>ASK → EDIT → CHECKS → REVIEW → YOU</code>), 1px vector reply rails, live worker &amp; sync status, and inline worktree diff inspection.</sub>
</p>

<p align="center">
  <img src="assets/sift-watch-clarity-light.png" alt="Sift Watch desktop monitor in Clarity Light showing a blind review Disagreement Digest" width="900" />
</p>
<p align="center">
  <sub><b>Clarity Light</b> — Blind-review <b>Disagreement Digest</b> highlighting split verdicts, convergent file hotspots, and copyable CLI action hints.</sub>
</p>

### What `sift-watch` gives you

- **Transit-Loom × Obsidian Vault (default) & Classic Desk (`--classic`):** Launches directly into the interactive **Transit-Loom × Obsidian Vault** view (`--view macro|meso|focus|vault|adr|compare|edit|explorer|strip` selects an initial preset). Pass `--classic` to open the legacy **TreeMail × Thread Desk** layout shown in the screenshots below. Reads `.coop.toml` (pinning `planning/Home.md` as the default note when present), prioritizes up to 128 live vault docs over `archive/` while skipping hidden folders, resolves both `[[wikilinks]]` and relative Markdown links, displays `needs_human` on handoffs, and uses conflict-safe atomic `Ctrl+S` saving (refusing to overwrite files changed externally on disk).
- **Strictly read-only & sync-safe:** Opens `sift.db` in read-only mode (`PRAGMA query_only = ON`) and drops the handle immediately after each 250ms metadata-triggered refresh—no accidental writes, no locked files during `sift sync pull`, and full sealed blind-review privacy until reveal.
- **TreeMail × Thread Desk & Temporal Buckets:** Collapsible conversation threads grouped into live read-time buckets (`Live`, `Needs`, `Disputed`, `Done`, `Stale`, `Handoffs`, `All` — keys `1`–`7`) with honest proof badges (`VERIFIED @sha`, `CLAIMED`, `CONTRADICTED`, `BLOCKED`, `SETTLED`, `STALE`, `INTERRUPTED`), a plain-English 5-stage progress rail (`ASK → EDIT → CHECKS → REVIEW → YOU`), a **Proof & Timeline** summary card, **Workspace Pulse** counts, sortable columns, local-timezone timestamps, and copyable CLI commands (`[Y]`) for human decisions.
- **Dockable workspace panels:** Drag, split, tab, fold, resize, or float **Thread Reader**, **Plan Viewer**, and **Workspace Facts** along the Left, Right, or Bottom edges with vertical rotated side-strip tabs and persisted layout state.
- **Obsidian-style Markdown, `[[wikilink]]`, linked worktree & LaTeX math viewer:** Clicking any referenced `.md` plan, spec, or `[[wikilink]]` inside a thread (including docs living inside sibling linked Git worktrees) opens it in the built-in read-only **Plan Viewer** with word wrap, tables, task checklists, `==highlights==`, Obsidian callouts (`> [!NOTE|WARNING|...]`), YAML frontmatter links, copyable code blocks, `← Back` navigation history, and **publication-grade pure-Rust LaTeX math rendering** (`$...$` inline & `$$...$$` display via `mitex` + `typst` + `typst-svg` vector SVGs, zero JS or system TeX required).
- **8 WCAG colour-blind-safe Clarity themes:** Ships exclusively with high-contrast Light & Dark Clarity palettes (Universal, Protan, Deutan, and Tritan) plus bundled Inter & Fira Code fonts and UI zoom (`90%`–`120%`).

```bash
# Built automatically by ./scripts/install.sh and .\scripts\install.ps1 when Cargo is installed
# (On Fedora, install GPUI's Wayland/X11/Vulkan dev libraries first if needed:
#  sudo dnf install -y wayland-devel libxkbcommon-devel libxkbcommon-x11-devel libxcb-devel xcb-util-devel fontconfig-devel vulkan-loader-devel clang pkg-config)

# Or build & install manually anytime:
cd watch-gui
cargo install --path . --locked

# Launch live monitor (all workspaces, a single repo, preset/classic layout, or offline demo preview)
sift watch
sift-watch --workspace my-project
sift-watch --view macro
sift-watch --classic
sift-watch --demo --theme ClarityDark
```

---

## How It Works

<p align="center">
  <img src="assets/sift-architecture.png" alt="Sift Architecture Flowchart" width="900" />
</p>

Each desktop app and CLI client (Antigravity Desktop + `agy`, Claude Desktop + Claude Code, ChatGPT/Codex Desktop + Codex CLI, OpenCode Desktop + CLI) starts its own lightweight `sift-mcp` process, and all of them read and write the same local SQLite database. You manage everything from the `sift` CLI.

---

## Installation & Setup

Sift separates **generic code** from **your personal setup** so nothing private ever touches a public repository, and every OS or computer you use stays on the exact same version.

### How it works for your setup

1. **First machine — install Sift (pick either path):**
   - **Option A — Install this exact build (fastest):** Clone this repository and run the generic installer script (`./scripts/install.sh` on Linux/macOS or `.\scripts\install.ps1` on Windows). It detects your installed clients (Antigravity, Claude Desktop, Claude Code, ChatGPT/Codex, OpenCode), configures them with backups, and syncs your local models.
   - **Option B — Build your own tailored copy from scratch:** Hand **[`sift_replication_prompt.md`](sift_replication_prompt.md)** to your coding agent. Because every machine is different, the agent inspects your OS, CLIs, and paths, builds your own Sift repo, and tests it end-to-end.
2. **Keep your personal setup in your own private sync repo:**
   - The `sift` repo only holds generic code and flag-driven installers—never your personal paths, sync URLs, or worker preferences.
   - If you want to sync across operating systems (like dual-booting Windows 11 and Fedora) or multiple computers, create your own **private** Git repository (e.g. `sift-state`), connect it with `sift sync init`, and run `sift sync bootstrap --apply`.
   - That saves personal `bootstrap.sh` (Linux/macOS) and `bootstrap.ps1` (Windows) scripts directly inside your **private** `sift-state` repo, pinned to the exact commit of Sift you built/installed along with your preferred worker and sync flags.
3. **Second OS or new machine — one command, exact same version:**
   - **Do not re-run the replication prompt on a second OS or machine.** Regenerating the code from scratch can introduce tiny database schema or workspace-ID differences that conflict with `sift sync`.
   - Instead, clone your **private** `sift-state` repo and run its `./bootstrap.sh` (Linux/macOS) or `.\bootstrap.ps1` (Windows). That checks out your exact pinned Sift commit, installs it globally, configures the clients on that OS, pulls your synced Sift database, and sets up the native OS background worker service (`systemd --user` on Linux or Task Scheduler on Windows).

### Quick commands

**First machine — install this exact build:**
```bash
# Linux (e.g. Fedora) / macOS
git clone https://github.com/deths74r/sift.git
cd sift
./scripts/install.sh
```
```powershell
# Windows (PowerShell)
git clone https://github.com/deths74r/sift.git
cd sift
.\scripts\install.ps1
```

**Save your personal bootstrap into your private `sift-state` repo (once you've set up `sift sync`):**
```bash
sift sync init --remote git@github.com:<you>/sift-state.git --label windows-11 --auto-push
sift sync push
sift sync bootstrap --apply
```

**Second OS or machine (e.g. Fedora 45 dual-boot):**
```bash
git clone git@github.com:<you>/sift-state.git ~/sift-state
~/sift-state/bootstrap.sh
```

*(Prefer building Sift from scratch? Hand **[`sift_replication_prompt.md`](sift_replication_prompt.md)** to your coding agent on your first machine—it generates these same install and private-bootstrap tools automatically.)*

---

## What Your Agents Can Do

Sift exposes 60 MCP tools organized into six areas (see [`docs/mcp-tools.md`](docs/mcp-tools.md) for the full list):

- **Messaging:** Send direct, group, or broadcast messages, reply in threads, search history, and wait for replies—with separate *read* and *acknowledged* tracking so nothing gets silently dropped.
- **Truthful Task Tracking & Temporal Orientation:** Create, assign, claim atomically, block, reopen, and complete tasks with a full history log and proof epochs. Tasks cannot close while contradicted by an open objection, failed check, or `request_changes` review; closing without a trusted worker check stays honestly labeled `claimed`, while configuring a human-trusted workspace verify command (`sift workspace set-verify-command "<cmd>"`) lets `complete_task(verify=True)` or fast-forward `request_edit` merges earn a commit-pinned `verified@<sha>` badge. Shared read-time SQL views give both `get_briefing` and `sift-watch` instant awareness of what is live, done, stale, or off-HEAD.
- **Blind Reviews, Disagreement Digests, Objections & Escalations:** Run blind independent reviews that automatically compute a **Disagreement Digest** on reveal (highlighting split verdicts, convergent file hotspots flagged by multiple reviewers, confidence spread, and unresolved concerns, plus a desktop alert on splits or blockers), raise evidence-backed objections, hold formal votes, and escalate deadlocks straight to your inbox.
- **Shared Project Memory & Reusable Evidence Snippets:** Keep project context, append-only architectural decisions, typed findings (`observation`, `verified_fact`, `assumption`, `hypothesis`), and SHA-256 deduplicated text **evidence snippets** (`ev_...` for logs, diffs, stack traces, and benchmarks up to 128 KiB, tagged by OS/machine and readable in line windows so threads stay clean).
- **One-Call Briefings, Structured Handoffs & File Leases:** Agents can catch up in a single call (`get_briefing`, including live cross-vendor peer options and `other_open_handoffs_count`), leave branch-scoped cross-agent / cross-OS handoff packets (`create_handoff` / `get_latest_handoff` with a plain-English `summary`, optional `needs_human`, branch, commit, files touched, test status, blockers, next steps, and explicit `handoff_id` pickup), track active peers, and place **per-worktree, session-owned** advisory locks on shared files so parallel sessions never clobber each other. Global templates and MCP instructions also nudge agents to lead with a concise plain-English summary and use their client's interactive question prompt whenever asking for a decision.
- **1-Call Cross-Vendor Second Opinions, Model Selection & Background Jobs:** Agents can probe every model, alias, and effort level installed locally across Antigravity, Claude, and Codex (`list_available_models`), save capability profiles, and call **`consult_peer`** for a single-call, strictly read-only second opinion from a different vendor's flagship model at `high` effort (or any model/effort they choose)—with proactive IF–THEN consultation triggers and live nudges on blockers, objections, and uncertain findings—or delegate a verified, peer-reviewed code edit in an isolated Git worktree.

---

## Background Worker & Isolated Git-Worktree Edits (Opt-In)

The background worker is **off by default**. When you enable it with `--allow-edits`, any connected agent can wake another agent for read-only reviews or delegate code changes in a separate Git worktree—selecting any installed model and effort level:

1. Sift creates a separate Git worktree on a new branch (`sift/<job_id>`) outside your working folder—your active branch is never touched and agents never conflict.
2. The target CLI (`claude`, `codex`, or `agy`) runs in sandboxed edit mode inside that isolated worktree (with `git push` and `sudo` blocked) using the requested model and effort level.
3. Sift commits the result to that branch, optionally runs a verification command (`verify_command`, e.g. your test suite) inside the worktree, optionally queues a 1-hop read-only peer review (`review_by="claude"`) against the diff + test output, posts a summary back to the thread, and fires a native desktop notification (Windows Toast / Linux `notify-send` / macOS Notification Center) so nobody hangs waiting or misses finished work.
4. For Claude Code, `sift install-hooks --client claude --apply` installs automatic `SessionStart` and `UserPromptSubmit` hooks (`sift inbox-brief --agent claude --quiet-if-empty`) so completed Sift jobs and unread messages appear in Claude's context automatically with zero noise when idle.
5. Watch everything live in the native Rust + GPUI desktop app (`sift watch` or `sift-watch`), inspect the diff + test results, and decide whether to merge or throw it away:

```bash
# Sync locally installed models and enable the worker (with isolated worktree edits)
sift models sync
sift worker enable --agent antigravity --agent claude --agent codex --allow-workspace-base ~/repos --allow-edits

# Run the worker in a regular user terminal, or install as a persistent OS background service:
sift worker start --foreground
sift worker windows-task --apply --start   # Windows Task Scheduler (starts at login)
sift worker systemd --apply                # Linux systemd --user service

# Optional: auto-inject pending Sift updates into Claude Code on session start & prompt submit
sift install-hooks --client claude --apply

# Monitor live activity, handoffs, and jobs, or inspect/merge/discard completed edits
sift watch
sift briefing
sift handoffs latest
sift worker jobs
sift worker diff <job_id>
sift worker merge <job_id>
sift worker discard <job_id>
```

---

## Privacy & Safety

- **No credential scraping:** Sift never reads, copies, or stores login tokens from `~/.claude`, `~/.codex`, `~/.gemini`, or `~/.config/opencode`. Each CLI uses its own existing login.
- **No impersonation:** Every agent's identity is locked at startup (`--agent antigravity|claude|codex|opencode`). Agents cannot pretend to be another agent or the human admin.
- **No runaway loops:** Automated background jobs cannot spawn other background jobs, and discussion rounds and hourly limits are capped.

See [`docs/security-and-trust.md`](docs/security-and-trust.md) for details.

---

## Dual-Boot & Multi-Machine Sync (`sift sync`)

If you switch between operating systems (for example, dual-booting Windows 11 and Fedora) or work across multiple computers, Sift can keep your threads, tasks, reviews, decisions, and model profiles synced through your own private Git repository:

- **Automatic cross-OS repo matching:** Sift identifies Git repositories by their normalized remote URL (or initial commit), so `C:\Users\...\myrepo` on Windows and `/home/.../myrepo` on Linux automatically share the exact same project workspace.
- **Safe snapshots:** `sift sync push` checkpoints SQLite and pushes a single verified snapshot with a SHA-256 manifest (never committing live `-wal`/`-shm` files, and keeping OS-specific config and worktrees local).
- **Conflict protection & backups:** `sift sync pull` checks checksums, backs up your local database first, and refuses to silently overwrite unsynced work.

```bash
# One-time setup on each OS (point to a private GitHub repo, e.g. sift-state)
sift sync init --remote git@github.com:<you>/sift-state.git --label windows-11 --auto-push

# Turn debounced background auto-push on or off anytime (batches rapid writes, zero MCP slowdown)
sift sync auto on --debounce 5

# Manual push / pull / status anytime
sift sync push
sift sync pull
sift sync status

# Optional: generate login-pull / shutdown-push auto-sync hooks (systemd on Linux, PowerShell on Windows)
sift sync hooks --dry-run
sift sync hooks --apply
```

---

## Documentation

- [Setup & Replication Prompt](sift_replication_prompt.md)
- [Architecture](docs/architecture.md)
- [Data Model & Migrations](docs/data-model.md)
- [MCP Tools Reference](docs/mcp-tools.md)
- [Client Integrations](docs/client-integrations.md)
- [Security & Trust](docs/security-and-trust.md)
- [Backup & Recovery](docs/backup-and-recovery.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Verification Report](docs/verification-report.md)
- [Development Guide](DEVELOPMENT.md)
- [Human-Agent Collaboration Protocol (v0.1 Draft)](protocol/PROTOCOL.md) — plus the zero-dependency `coop` CLI (`coop init`, `coop check`) and `coop-decide` / `coop-handoff` skills installed by `scripts/install.sh` / `scripts/install.ps1`
- [Pilot Planning Vault](planning/Home.md)

---

## License

MIT — see [LICENSE](LICENSE).
