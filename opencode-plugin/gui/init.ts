import plugin from "@opencode/plugin"
import ui from "@opencode/ui"

type JsonRecord = Record<string, unknown>

interface ProcessOutput {
  ok: boolean
  code?: number
  stdout: string
  stderr: string
  error?: string
  timedOut: boolean
}

const WIKILINK_RE = /\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]/g
const VAULT_SUBDIRS = ["", "decisions/", "specs/", "research/", "architecture/", "handoffs/", "archive/"]

/** Strip leading YAML frontmatter and convert Obsidian `[[target|Label]]` wikilinks for `ui.markdown`. */
export function preprocessWikilinks(markdown: string): string {
  const norm = markdown.replace(/\r\n/g, "\n")
  const body = norm.startsWith("---\n")
    ? (() => {
        const end = norm.indexOf("\n---\n", 4)
        return end !== -1 ? norm.slice(end + 5) : norm
      })()
    : norm
  return body.replace(WIKILINK_RE, (_m, target: string, alias?: string) => {
    const cleanTarget = target.trim()
    const label = (alias ?? cleanTarget).trim()
    return `[${label}](coop-wiki://${encodeURIComponent(cleanTarget)})`
  })
}

async function runReadOnlyJson(
  Process: { RunAsync: (spec: JsonRecord) => Promise<ProcessOutput> },
  program: string,
  args: string[],
  cwd: string,
): Promise<{ data: JsonRecord | null; err: string | null }> {
  try {
    const res = await Process.RunAsync({ program, args, cwd, timeout: 6 })
    if (res.timedOut) return { data: null, err: `${program} timed out` }
    if (!res.ok) {
      return { data: null, err: `${program}: ${res.error ?? (res.stderr.trim() || `exit ${res.code}`)}` }
    }
    if (!res.stdout.trim()) return { data: null, err: `${program} returned empty output` }
    return { data: JSON.parse(res.stdout) as JsonRecord, err: null }
  } catch (e) {
    return { data: null, err: `${program}: ${String(e)}` }
  }
}

export default plugin.defineWindow((ctx) => {
  const Layout = ctx.GetService("Layout")
  const Process = ctx.GetService("Process")
  const Workspace = ctx.GetService("Workspace")
  const changed = ctx.CreateSignal()

  let lastCwd = ""
  let activeNotePath: string | null = null
  let activeNoteTitle = ""
  let activeNoteMarkdown = ""
  let lastBrief: JsonRecord | null = null
  let lastCheck: JsonRecord | null = null
  let statusLine = "Click Refresh to load live Sift status and vault health."
  let loading = false

  async function refresh(cwd: string): Promise<void> {
    if (!cwd || loading) return
    if (cwd !== lastCwd) {
      activeNotePath = null
      activeNoteTitle = ""
      activeNoteMarkdown = ""
      lastBrief = null
      lastCheck = null
    }
    lastCwd = cwd
    loading = true
    statusLine = "Refreshing…"
    changed.Fire()
    try {
      const [briefRes, checkRes] = await Promise.all([
        runReadOnlyJson(Process, "sift", ["--workspace", cwd, "--json", "briefing", "--agent", "opencode"], cwd),
        runReadOnlyJson(Process, "coop", ["check", "--repo", cwd, "--json"], cwd),
      ])
      if (cwd !== lastCwd) return
      lastBrief = briefRes.data?.ok === true ? (briefRes.data.data as JsonRecord) : null
      lastCheck = checkRes.data
      const errs = [briefRes.err, checkRes.err].filter(Boolean)
      statusLine = errs.length > 0 ? errs.join(" · ") : `Updated ${new Date().toLocaleTimeString()}`
    } finally {
      loading = false
      changed.Fire()
    }
  }

  async function readFirstMatch(cwd: string, candidates: string[]): Promise<{ path: string; text: string } | null> {
    for (const rel of candidates) {
      const fullPath = rel.startsWith("/") ? rel : `${cwd}/${rel}`
      try {
        const res = await Workspace.ReadFileAsync(fullPath)
        if (typeof res?.text === "string") {
          return { path: fullPath, text: res.text }
        }
      } catch {
        // Try next candidate
      }
    }
    return null
  }

  async function openNote(cwd: string, sessionId: string, relOrStem: string, isWiki = false): Promise<void> {
    const canonical = (lastBrief?.canonical_docs as JsonRecord | undefined) ?? {}
    const vault = String(canonical.vault ?? "planning")
    const candidates: string[] = []
    if (isWiki && !relOrStem.includes("/")) {
      const file = relOrStem.endsWith(".md") ? relOrStem : `${relOrStem}.md`
      for (const sub of VAULT_SUBDIRS) {
        candidates.push(`${vault}/${sub}${file}`)
      }
    } else {
      candidates.push(relOrStem)
    }

    const found = await readFirstMatch(cwd, candidates)
    if (cwd !== lastCwd) return
    if (found) {
      activeNotePath = found.path
      activeNoteTitle = found.path.split("/").pop() ?? found.path
      activeNoteMarkdown = found.text
      changed.Fire()
      return
    }

    const fallback = candidates[0] ?? relOrStem
    statusLine = `Could not read ${fallback}`
    if (sessionId && typeof Workspace.OpenFile === "function") {
      try {
        const abs = fallback.startsWith("/") ? fallback : `${cwd}/${fallback}`
        Workspace.OpenFile(sessionId, abs)
      } catch {
        // Leave statusLine message visible
      }
    }
    changed.Fire()
  }

  ctx.AddCommand({
    id: "open",
    title: "Sift & Coop: Toggle panel",
    slash: { name: "sift-panel" },
    run: () => Layout.TogglePanel("main"),
  })

  ctx.AddTitlebarItem({
    id: "status-pill",
    alwaysInTitlebar: true,
    show: () => {
      const counts = (lastBrief?.counts as JsonRecord | undefined) ?? {}
      const needs =
        Number(counts.open_escalations ?? 0) +
        Number(counts.ready_edit_jobs ?? 0) +
        (lastBrief?.latest_handoff ? 1 : 0)
      return {
        label: needs > 0 ? `Sift · ${needs}` : "Sift",
      }
    },
    run: () => Layout.TogglePanel("main"),
  })

  ctx.AddPanel({
    id: "main",
    title: "Sift & Vault",
    render: (view, props) => {
      const sessionId = String((props as JsonRecord)?.sessionId ?? "")
      const cwd = String((props as JsonRecord)?.directory ?? "")
      if (cwd && cwd !== lastCwd && !loading) {
        void refresh(cwd)
      }
      const key = `${sessionId}:${cwd}:${changed.Version()}`

      return view.Memo("sift-vault-panel", key, () => {
        const canonical = (lastBrief?.canonical_docs as JsonRecord | undefined) ?? {}
        const latestHo = lastBrief?.latest_handoff as JsonRecord | null | undefined
        const leases = Array.isArray(lastBrief?.active_file_leases)
          ? (lastBrief.active_file_leases as JsonRecord[])
          : []
        const worker = (lastBrief?.worker as JsonRecord | undefined) ?? {}
        const diags = Array.isArray(lastCheck?.diagnostics)
          ? (lastCheck.diagnostics as JsonRecord[])
          : []
        const errCount = Number(lastCheck?.error_count ?? 0)
        const warnCount = Number(lastCheck?.warning_count ?? 0)
        const children: unknown[] = []

        children.push(
          ui.row({ w: "full", gap: 8 }, [
            ui.button({
              text: loading ? "Refreshing…" : "Refresh (read-only)",
              size: "small",
              disabled: loading || !cwd,
              onPress: view.Handler(() => {
                if (cwd) void refresh(cwd)
              }),
            }),
            ui.text(statusLine, { size: 12, color: "text-weak" }),
          ]),
        )

        if (latestHo) {
          const hoChildren: unknown[] = [
            ui.text(`Handoff: ${String(latestHo.title ?? "")}`, { weight: "semibold", wrap: true, w: "full" }),
            ui.text(String(latestHo.summary ?? ""), { size: 12, color: "text-weak", wrap: true, w: "full" }),
          ]
          if (latestHo.needs_human) {
            hoChildren.push(
              ui.text(`Needs from you: ${String(latestHo.needs_human)}`, {
                size: 12,
                color: "status-warning",
                wrap: true,
                w: "full",
              }),
            )
          }
          children.push(
            ui.frame(
              { direction: "col", w: "full", px: 10, py: 8, fill: "surface-1", border: "border-weak", borderWidth: 1 },
              hoChildren,
            ),
          )
        } else {
          children.push(ui.text("No open handoff.", { size: 12, color: "text-weak" }))
        }

        // Active locks & worker status
        const workerLabel = worker.running ? `worker running` : worker.enabled ? `worker stopped` : `worker off`
        const activeLines: unknown[] = [
          ui.text(`Active locks: ${leases.length} · ${workerLabel}`, { size: 12, color: "text-weak" }),
        ]
        for (const le of leases.slice(0, 6)) {
          activeLines.push(
            ui.text(`• ${String(le.owner ?? "?")} — ${String(le.file_path ?? "")}`, {
              size: 12,
              color: "text-weak",
            }),
          )
        }
        if (leases.length > 6) {
          activeLines.push(ui.text(`  +${leases.length - 6} more`, { size: 12, color: "text-weak" }))
        }
        children.push(ui.col({ w: "full", gap: 2 }, activeLines))

        // Vault health & top diagnostics
        if (lastCheck) {
          const color =
            errCount > 0 ? "status-danger" : warnCount > 0 ? "status-warning" : "status-success"
          const healthChildren: unknown[] = [
            ui.text(`Vault health: ${String(lastCheck.status ?? "?")} (${errCount} err, ${warnCount} warn)`, {
              size: 12,
              color,
            }),
          ]
          for (const d of diags.slice(0, 5)) {
            const sevColor = d.severity === "error" ? "status-danger" : "status-warning"
            healthChildren.push(
              ui.text(`• [${String(d.code ?? "")}] ${String(d.path ?? "")}: ${String(d.message ?? "")}`, {
                size: 12,
                color: sevColor,
              }),
            )
          }
          if (diags.length > 5) {
            healthChildren.push(
              ui.text(`  +${diags.length - 5} more (run coop check --full)`, { size: 12, color: "text-weak" }),
            )
          }
          children.push(ui.col({ w: "full", gap: 2 }, healthChildren))
        }

        const docButtons: unknown[] = []
        for (const slot of ["home", "roadmap", "decisions_index", "open_questions"]) {
          const entry = canonical[slot] as { path?: string; exists?: boolean } | undefined
          if (entry?.path && entry.exists) {
            const targetPath = entry.path
            docButtons.push(
              ui.button({
                text: targetPath.split("/").pop() ?? targetPath,
                size: "small",
                onPress: view.Handler(() => {
                  if (cwd) void openNote(cwd, sessionId, targetPath)
                }),
              }),
            )
          }
        }
        if (docButtons.length > 0) {
          children.push(ui.row({ w: "full", gap: 6, wrap: true }, docButtons))
        } else if (lastBrief && canonical.manifest_present === false) {
          children.push(
            ui.text("No .coop.toml in this repo yet — run coop init or coop-align to pin canonical docs.", {
              size: 12,
              color: "text-weak",
            }),
          )
        }

        if (activeNotePath && activeNoteMarkdown) {
          children.push(
            ui.frame(
              { direction: "col", w: "full", px: 12, py: 10, fill: "surface-1", border: "border-weak", borderWidth: 1 },
              [
                ui.text(activeNoteTitle, { weight: "semibold" }),
                ui.markdown({
                  source: preprocessWikilinks(activeNoteMarkdown),
                  size: "small",
                  selectable: true,
                  onLink: view.Handler((ev: { href?: string; url?: string; value?: string } | string) => {
                    if (!cwd) return
                    const href =
                      typeof ev === "string" ? ev : (ev?.href ?? ev?.url ?? ev?.value ?? "")
                    if (!href) return
                    if (href.startsWith("coop-wiki://")) {
                      const rawTarget = decodeURIComponent(href.slice("coop-wiki://".length))
                      void openNote(cwd, sessionId, rawTarget, true)
                    } else if (!href.includes("://")) {
                      const baseDir = activeNotePath ? activeNotePath.split("/").slice(0, -1).join("/") : cwd
                      void openNote(baseDir, sessionId, href.split("#")[0])
                    }
                  }),
                }),
              ],
            ),
          )
        }

        return ui.col(
          { w: "full", h: "full", grow: 1, minH: 0, scrollY: true, pad: 14, gap: 10, fill: "bg-base" },
          children,
        )
      })
    },
  })
})
