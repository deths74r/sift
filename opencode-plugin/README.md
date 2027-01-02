# Sift & Coop OpenCode V2 Plugin (`opencode-plugin/`)

Option B integration for OpenCode V2 (zero compile step required on Desktop):

1. **Server auto-brief hook (`src/index.ts`)**: Runs read-only `sift --json briefing` (skipped when `.coop.toml` sets `sift = false`) and `coop check --json` on prompt admission, updating the keyed instruction entry `sift-coop-live-brief` via `ctx.session.instructions.entry` so prompt caching stays intact. Quiet (removed) when nothing is pending.
2. **Experimental Desktop side panel (`gui/plugin.toml`, `gui/init.ts`, contract `1.22`)**: Strictly **read-only** (`capabilities = ["process"]` only — no `workspace-write`, no `server-write`, no `network`). Adds a `Sift` titlebar pill, `/sift-panel` toggle, open handoff + `needs_human` summary, vault health counts, canonical doc links, and native `ui.markdown` rendering with `[[wikilink]]` → `onLink` navigation.

## Enable in OpenCode

Add the local directory to `plugins` in `~/.config/opencode/opencode.json`:

```json
{
  "plugins": [
    "file:///home/edward/repos/sift/opencode-plugin"
  ]
}
```

OpenCode Desktop will prompt once to approve the plugin and its `process` capability before loading.
*(Note: Verified live inside OpenCode Desktop on Fedora Linux on 2027-01-02; the GUI contract `1.22` remains experimental in OpenCode V2, and Windows has not yet been tested.)*
