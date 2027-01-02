import { execFile } from "node:child_process"
import { readFile } from "node:fs/promises"
import { join } from "node:path"
import { promisify } from "node:util"
import { Plugin } from "@opencode/plugin"

const execFileAsync = promisify(execFile)
const ENTRY_KEY = "sift-coop-live-brief"
const CMD_TIMEOUT_MS = 4_000

async function readCoopSiftEnabled(directory: string): Promise<boolean | null> {
  try {
    const raw = await readFile(join(directory, ".coop.toml"), "utf8")
    const match = raw.match(/^\s*sift\s*=\s*(true|false)\s*(?:#.*)?$/m)
    if (!match) return null
    return match[1] === "true"
  } catch {
    return null
  }
}

async function runJsonCommand(cmd: string, args: string[], cwd: string): Promise<Record<string, unknown> | null> {
  try {
    const { stdout } = await execFileAsync(cmd, args, {
      cwd,
      timeout: CMD_TIMEOUT_MS,
      maxBuffer: 512 * 1024,
      windowsHide: true,
    })
    return JSON.parse(stdout) as Record<string, unknown>
  } catch {
    return null
  }
}

async function buildLiveBrief(directory: string): Promise<Record<string, unknown> | null> {
  const coopSift = await readCoopSiftEnabled(directory)
  const payload: Record<string, unknown> = {}

  if (coopSift !== false) {
    const briefRes = await runJsonCommand(
      "sift",
      ["--workspace", directory, "--json", "briefing", "--agent", "opencode"],
      directory,
    )
    const data = briefRes?.ok === true ? (briefRes.data as Record<string, unknown> | undefined) : undefined
    const counts = data?.counts as Record<string, number> | undefined
    const latestHo = data?.latest_handoff as Record<string, unknown> | null | undefined

    if (counts) {
      const interesting =
        (counts.unacknowledged_messages ?? 0) > 0 ||
        (counts.ready_edit_jobs ?? 0) > 0 ||
        (counts.open_escalations ?? 0) > 0 ||
        Boolean(latestHo)
      if (interesting) {
        payload.sift = {
          unacknowledged_messages: counts.unacknowledged_messages ?? 0,
          other_open_handoffs_count: counts.other_open_handoffs_count ?? 0,
          ready_edit_jobs: counts.ready_edit_jobs ?? 0,
          open_escalations: counts.open_escalations ?? 0,
          latest_handoff: latestHo
            ? {
                id: latestHo.id,
                title: latestHo.title,
                summary: latestHo.summary,
                needs_human: latestHo.needs_human ?? null,
                git_branch: latestHo.git_branch ?? null,
              }
            : null,
        }
      }
    }
  }

  const coopRes = await runJsonCommand("coop", ["check", "--repo", directory, "--json"], directory)
  if (coopRes && ((coopRes.error_count as number) > 0 || (coopRes.warning_count as number) > 0)) {
    payload.coop_check = {
      status: coopRes.status,
      error_count: coopRes.error_count,
      warning_count: coopRes.warning_count,
      top_diagnostics: Array.isArray(coopRes.diagnostics) ? coopRes.diagnostics.slice(0, 5) : [],
    }
  }

  return Object.keys(payload).length > 0 ? payload : null
}

export default Plugin.define({
  id: "sift-coop",
  async setup(ctx) {
    const lastDigestBySession = new Map<string, string>()

    const registration = await ctx.session.hook("prompt", async ({ sessionID }) => {
      const directory = ctx.location?.directory
      if (!directory || !sessionID) return
      const brief = await buildLiveBrief(directory)
      const digest = brief ? JSON.stringify(brief) : ""
      if (lastDigestBySession.get(sessionID) === digest) return
      lastDigestBySession.set(sessionID, digest)

      if (brief) {
        await ctx.session.instructions.entry.put({
          sessionID,
          key: ENTRY_KEY,
          value: brief,
        })
      } else {
        await ctx.session.instructions.entry.remove({
          sessionID,
          key: ENTRY_KEY,
        })
      }
    })

    return () => registration.dispose()
  },
})
