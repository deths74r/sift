# Troubleshooting

## `sift doctor` First

Run `sift doctor` (or `sift --json doctor`) to check database integrity, WAL mode, foreign keys, schema version, permissions, client configs, provider binaries, and worker status.

## Common Issues

### 1. Detached Worker Inheriting IDE Proxy Env
Never leave a detached `sift worker start` daemon running if it was spawned from inside an IDE agent tool subshell, because IDE subshells can inject short-lived local `HTTPS_PROXY` / `SSL_CERT_FILE` environment variables that expire when the command exits.
- **Fix**: Run `sift worker start --foreground` from a normal user terminal, or on Linux install the persistent `systemd --user` unit (`sift worker systemd --apply`).

### 2. `WORKSPACE_ISOLATION_ERROR`
- In **pinned mode** (Claude/Codex default), `sift-mcp` only accepts calls for its startup workspace root.
- In **multi-workspace mode** (Antigravity default), the resolved workspace must be inside `--workspace-base`. Update `--workspace-base` in `~/.gemini/config/mcp_config.json` if your repos live elsewhere.

### 3. `DISPATCH_DISABLED` or `DISPATCH_POLICY_ERROR`
- The dispatch worker is disabled by default. Enable it explicitly:
  ```bash
  sift worker enable --agent antigravity --agent claude --agent codex --allow-workspace-base ~/repos
  ```
- For isolated worktree edits (`request_edit` / `workspace_edit`), add `--allow-edits`.
- Live `sift-mcp` servers dynamically reload `config.json`, so allowlist updates take effect immediately without restarting clients.

### 4. `ambiguous_review_required` Job Status
- A previous worker crashed after launching an external provider CLI. Inspect `sift worker jobs` and any worktree branch (`sift worker diff <job_id>`), then discard or re-enqueue manually if appropriate.

### 5. Merge Refused or Conflicted (`sift worker merge`)
- `sift worker merge` refuses to run on a dirty working tree. Commit or stash local changes first.
- If a merge conflict occurs, Sift automatically runs `git merge --abort` so zero conflict markers are left in your working checkout. Inspect `sift worker diff <job_id>` or merge manually from branch `sift/<job_id>`.

### 6. Antigravity Model List Empty
- `sift-mcp` never blocks startup on network calls. Run `sift models sync` once to refresh `antigravity_models_cache.json` via `agy models`.
