import plugin from "@opencode/plugin"
import ui from "@opencode/ui"

type JsonRecord = Record<string, unknown>

const WIKILINK_RE = /\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]/g

/** Convert Obsidian `[[target|Label]]` wikilinks into normal links handled by `ui.markdown`'s `onLink`. */
export function preprocessWikilinks(markdown: string): string {
  return markdown.replace(WIKILINK_RE, (_m, target: string, alias?: string) => {
    const cleanTarget = target.trim()
    const label = (alias ?? cleanTarget).trim()
    return `[${label}](coop-wiki://${encodeURIComponent(cleanTarget)})`
  })
}

async function runReadOnlyJson(
  Process: { Run?: (cmd: string, args: string[], opts?: JsonRecord) => Promise<{ stdout?: string }> },
  cmd: string,
  args: string[],
  cwd: string,
): Promise<JsonRecord | null> {
  if (!Process?.Run) return null
  try {
    const res = await Process.Run(cmd, args, { cwd })
    if (!res?.stdout) return null
    return JSON.parse(res.stdout) as JsonRecord
  } catch {
    return null
  }
}

export default plugin.defineWindow((ctx) => {
  const Layout = ctx.GetService("Layout")
  const Process = ctx.GetService("Process")
  const Workspace = ctx.GetService("Workspace")
  const Toast = ctx.GetService("Toast")

  let activeNotePath: string | null = null
  let activeNoteTitle = "Home"
  let activeNoteMarkdown = ""
  let lastBrief: JsonRecord | null = null
  let lastCheck: JsonRecord | null = null

  async function refresh(cwd: string): Promise<void> {
    const [brief, check] = await Promise.all([
      runReadOnlyJson(Process, "sift", ["--workspace", cwd, "--json", "briefing", "--agent", "opencode"], cwd),
      runReadOnlyJson(Process, "coop", ["check", "--repo", cwd, "--json"], cwd),
    ])
    lastBrief = brief?.ok === true ? (brief.data as JsonRecord) : null
    lastCheck = check
  }

  async function openNote(cwd: string, relPath: string): Promise<void> {
    const fullPath = relPath.startsWith("/") ? relPath : `${cwd}/${relPath}`
    try {
      const content = await Workspace.ReadFile?.(fullPath)
      if (typeof content === "string") {
        activeNotePath = fullPath
        activeNoteTitle = relPath.split("/").pop() ?? relPath
        activeNoteMarkdown = content
        return
      }
    } catch {
      // Fall through to native OpenDocument
    }
    try {
      await Workspace.OpenDocument?.(fullPath)
    } catch {
      Toast?.Show?.({ message: `Could not open ${relPath}`, variant: "error" })
    }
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
    render: (_view, props) => {
      const cwd = (props as JsonRecord & { directory?: string }).directory ?? ""
      const canonical = (lastBrief?.canonical_docs as JsonRecord | undefined) ?? {}
      const latestHo = lastBrief?.latest_handoff as JsonRecord | null | undefined
      const errCount = Number(lastCheck?.error_count ?? 0)
      const warnCount = Number(lastCheck?.warning_count ?? 0)
      const children: unknown[] = []

      children.push(
        ui.button({
          label: "Refresh (read-only)",
          onClick: () => {
            if (cwd) void refresh(cwd)
          },
        }),
      )

      if (latestHo) {
        children.push(
          ui.text(`Handoff: ${String(latestHo.title ?? "")}`, { weight: "semibold" }),
          ui.text(String(latestHo.summary ?? ""), { color: "text-weak" }),
        )
        if (latestHo.needs_human) {
          children.push(ui.text(`Needs from you: ${String(latestHo.needs_human)}`, { color: "status-warning" }))
        }
      } else {
        children.push(ui.text("No open handoff.", { color: "text-weak" }))
      }

      if (lastCheck) {
        children.push(
          ui.text(`Vault health: ${String(lastCheck.status ?? "?")} (${errCount} err, ${warnCount} warn)`, {
            color: errCount > 0 ? "status-danger" : warnCount > 0 ? "status-warning" : "status-success",
          }),
        )
      }

      for (const slot of ["home", "roadmap", "decisions_index", "open_questions"]) {
        const entry = canonical[slot] as { path?: string; exists?: boolean } | undefined
        if (entry?.path && entry.exists) {
          const p = entry.path
          children.push(
            ui.button({
              label: `Open ${p}`,
              onClick: () => {
                if (cwd) void openNote(cwd, p)
              },
            }),
          )
        }
      }

      if (activeNotePath && activeNoteMarkdown) {
        children.push(
          ui.text(activeNoteTitle, { weight: "semibold" }),
          ui.markdown({
            content: preprocessWikilinks(activeNoteMarkdown),
            selectable: true,
            onLink: (href: string) => {
              if (!cwd) return
              if (href.startsWith("coop-wiki://")) {
                const rawTarget = decodeURIComponent(href.slice("coop-wiki://".length))
                const vault = String(canonical.vault ?? "planning")
                const guess = rawTarget.endsWith(".md") ? `${vault}/${rawTarget}` : `${vault}/${rawTarget}.md`
                void openNote(cwd, guess)
              } else if (!href.includes("://")) {
                const baseDir = activeNotePath ? activeNotePath.split("/").slice(0, -1).join("/") : cwd
                void openNote(baseDir, href.split("#")[0])
              }
            },
          }),
        )
      }

      return ui.column({ gap: 8, children })
    },
  })
})
