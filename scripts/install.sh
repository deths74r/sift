#!/usr/bin/env bash
# Sift Exact-Version Installer for Linux (e.g. Fedora) and macOS
#
# Installs the exact locked version of Sift from this repository so dual-boot
# and multi-machine setups stay 100% schema- and version-compatible with `sift sync`.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"

CLIENTS="auto"
INSTALL_HOOKS="auto"
SYNC_REMOTE=""
SYNC_BRANCH="main"
SYNC_LABEL=""
SYNC_AUTO_PUSH="1"
ENABLE_WORKER="0"
ALLOW_EDITS="0"
MAX_ROUNDS=""
WORKSPACE_BASE=""
SKIP_SERVICE="0"
INSTALL_WATCH_GUI="auto"
DRY_RUN="0"
WORKER_AGENTS=()

usage() {
  cat <<'EOF'
Usage: ./scripts/install.sh [OPTIONS]

Installs the exact version of Sift from this repository, configures detected
local AI coding clients (with backups), syncs installed models, and optionally
connects cross-OS private Git sync and the background dispatch worker.

Options:
  --clients <mode>          Clients to configure: auto (default), all, none, or
                            comma-separated list (antigravity,claude,claude-desktop,codex,opencode)
  --hooks / --no-hooks      Install or skip Claude Code auto-check hooks (default: auto)
  --sync-remote <git_url>   Initialize private Git sync and pull existing state if present
  --sync-label <label>      OS/machine label for sync (default: auto-detected e.g. fedora-45)
  --sync-branch <branch>    Git branch for sync repo (default: main)
  --no-auto-push            Disable debounced background auto-push during sync init
  --enable-worker           Enable the background dispatch worker and OS service (systemd --user)
  --allow-edits             Opt in to isolated Git-worktree edits (implies --enable-worker)
  --agent <id>              Allowlisted worker agent (repeatable: antigravity|claude|codex)
  --max-rounds <N>          Max discussion rounds per thread before human override/escalation
  --workspace-base <dir>    Allowed base directory for worker jobs (default: ~/repos or ~)
  --skip-service            Configure worker without enabling/starting systemd --user service
  --watch-gui               Build & install native Rust + GPUI `sift-watch` desktop app + launcher (default: auto when cargo is present)
  --no-watch-gui            Skip building/installing the native Rust + GPUI `sift-watch` desktop app
  --dry-run                 Preview actions without making changes
  -h, --help                Show this help message

Examples:
  # Standard install (auto-detect clients, sync models)
  ./scripts/install.sh

  # Dual-boot Fedora install matching an existing Windows Sift setup
  ./scripts/install.sh \
    --sync-remote git@github.com:<you>/sift-state.git \
    --sync-label fedora-45 \
    --enable-worker --allow-edits --workspace-base ~/repos
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --clients)
      CLIENTS="${2:?Missing value for --clients}"
      shift 2
      ;;
    --hooks)
      INSTALL_HOOKS="yes"
      shift
      ;;
    --no-hooks)
      INSTALL_HOOKS="no"
      shift
      ;;
    --sync-remote)
      SYNC_REMOTE="${2:?Missing value for --sync-remote}"
      shift 2
      ;;
    --sync-label)
      SYNC_LABEL="${2:?Missing value for --sync-label}"
      shift 2
      ;;
    --sync-branch)
      SYNC_BRANCH="${2:?Missing value for --sync-branch}"
      shift 2
      ;;
    --no-auto-push)
      SYNC_AUTO_PUSH="0"
      shift
      ;;
    --enable-worker)
      ENABLE_WORKER="1"
      shift
      ;;
    --allow-edits)
      ENABLE_WORKER="1"
      ALLOW_EDITS="1"
      shift
      ;;
    --agent)
      WORKER_AGENTS+=("${2:?Missing value for --agent}")
      shift 2
      ;;
    --max-rounds)
      MAX_ROUNDS="${2:?Missing value for --max-rounds}"
      shift 2
      ;;
    --workspace-base)
      WORKSPACE_BASE="${2:?Missing value for --workspace-base}"
      shift 2
      ;;
    --skip-service)
      SKIP_SERVICE="1"
      shift
      ;;
    --watch-gui)
      INSTALL_WATCH_GUI="yes"
      shift
      ;;
    --no-watch-gui)
      INSTALL_WATCH_GUI="no"
      shift
      ;;
    --dry-run)
      DRY_RUN="1"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: Unknown option '$1'" >&2
      usage >&2
      exit 1
      ;;
  esac
done

run_cmd() {
  if [[ "$DRY_RUN" == "1" ]]; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

detect_os_label() {
  if [[ -r /etc/os-release ]]; then
    local id version_id
    id="$(. /etc/os-release && printf '%s' "${ID:-linux}")"
    version_id="$(. /etc/os-release && printf '%s' "${VERSION_ID:-}")"
    if [[ -n "$version_id" ]]; then
      printf '%s-%s' "$id" "$version_id"
      return
    fi
    printf '%s' "$id"
    return
  fi
  uname -s | tr '[:upper:]' '[:lower:]'
}

if [[ ! -f "$REPO_ROOT/pyproject.toml" ]]; then
  echo "Error: pyproject.toml not found in $REPO_ROOT. Run this script from inside the sift repository." >&2
  exit 1
fi

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

echo "==> Installing exact Sift build from $REPO_ROOT"

if ! command -v uv >/dev/null 2>&1; then
  echo "==> 'uv' not found; installing uv via official Astral installer..."
  if [[ "$DRY_RUN" == "1" ]]; then
    echo "[dry-run] curl -LsSf https://astral.sh/uv/install.sh | sh"
  else
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  fi
fi

run_cmd uv tool install --editable --force "$REPO_ROOT"

SIFT_BIN="$(command -v sift || printf '%s' "$HOME/.local/bin/sift")"

# Determine which MCP clients to configure
OPENCODE_CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/opencode"
SELECTED_CLIENTS=()
if [[ "$CLIENTS" == "none" ]]; then
  SELECTED_CLIENTS=()
elif [[ "$CLIENTS" == "all" ]]; then
  SELECTED_CLIENTS=(antigravity claude claude-desktop codex opencode)
elif [[ "$CLIENTS" == "auto" ]]; then
  if command -v agy >/dev/null 2>&1 || [[ -d "$HOME/.gemini" ]]; then
    SELECTED_CLIENTS+=(antigravity)
  fi
  if command -v claude >/dev/null 2>&1 || [[ -f "$HOME/.claude.json" ]] || [[ -d "$HOME/.claude" ]]; then
    SELECTED_CLIENTS+=(claude)
  fi
  if [[ -d "$HOME/.config/Claude" ]] || [[ -d "$HOME/Library/Application Support/Claude" ]]; then
    SELECTED_CLIENTS+=(claude-desktop)
  fi
  if command -v codex >/dev/null 2>&1 || [[ -d "$HOME/.codex" ]]; then
    SELECTED_CLIENTS+=(codex)
  fi
  if command -v opencode >/dev/null 2>&1 || [[ -d "$OPENCODE_CONFIG_DIR" ]] || [[ -d "$HOME/.opencode" ]] || [[ -d "/opt/OpenCode" ]] || [[ -d "/Applications/OpenCode.app" ]]; then
    SELECTED_CLIENTS+=(opencode)
  fi
else
  IFS=',' read -r -a SELECTED_CLIENTS <<< "$CLIENTS"
fi

OPENCODE_SELECTED="0"
if [[ ${#SELECTED_CLIENTS[@]} -gt 0 ]]; then
  for _c in "${SELECTED_CLIENTS[@]}"; do
    _c="$(printf '%s' "$_c" | tr -d '[:space:]')"
    if [[ "$_c" == "opencode" ]]; then
      OPENCODE_SELECTED="1"
    fi
  done
fi

if [[ ${#SELECTED_CLIENTS[@]} -gt 0 ]]; then
  echo "==> Configuring MCP clients: ${SELECTED_CLIENTS[*]}"
  for client in "${SELECTED_CLIENTS[@]}"; do
    client="$(printf '%s' "$client" | tr -d '[:space:]')"
    [[ -z "$client" ]] && continue
    run_cmd "$SIFT_BIN" install --client "$client" --apply
  done
else
  echo "==> No MCP clients selected/detected (you can run 'sift install --client all --apply' later)."
fi

# Claude Code auto-check hooks
SHOULD_INSTALL_HOOKS="0"
if [[ "$INSTALL_HOOKS" == "yes" ]]; then
  SHOULD_INSTALL_HOOKS="1"
elif [[ "$INSTALL_HOOKS" == "auto" ]]; then
  if command -v claude >/dev/null 2>&1 || [[ -d "$HOME/.claude" ]]; then
    SHOULD_INSTALL_HOOKS="1"
  fi
fi

if [[ "$SHOULD_INSTALL_HOOKS" == "1" ]]; then
  echo "==> Installing Claude Code SessionStart & UserPromptSubmit Sift hooks"
  run_cmd "$SIFT_BIN" install-hooks --client claude --apply
fi

# Upsert Sift collaboration rule block into global agent instruction files
# (creates if missing, appends if custom instructions exist, updates only the
#  <!-- sift:start --> ... <!-- sift:end --> block on subsequent runs).
upsert_sift_rule() {
  local src="$1" dst="$2"
  [[ -f "$src" ]] || return 0
  if [[ "$DRY_RUN" == "1" ]]; then
    if [[ -f "$dst" ]]; then
      echo "[dry-run] upsert Sift rule block into existing $dst (with backup, preserving custom rules)"
    else
      echo "[dry-run] write Sift rule block to $dst"
    fi
    return 0
  fi
  echo "==> Syncing Sift collaboration rules into $dst"
  mkdir -p "$(dirname "$dst")"
  python3 - "$src" "$dst" <<'PYEOF'
import re, shutil, sys
from datetime import datetime, timezone
from pathlib import Path

src, dst = Path(sys.argv[1]), Path(sys.argv[2])
body = src.read_text(encoding="utf-8").replace("\r\n", "\n")
# Strip optional YAML frontmatter so appending into an existing file stays valid Markdown
body = re.sub(r"\A---\n.*?\n---\n+", "", body, count=1, flags=re.S).strip()
block = f"<!-- sift:start -->\n{body}\n<!-- sift:end -->\n"

if not dst.exists():
    dst.write_text(block, encoding="utf-8", newline="\n")
    sys.exit(0)

existing = dst.read_text(encoding="utf-8").replace("\r\n", "\n")
pattern = re.compile(r"<!-- sift:start -->.*?<!-- sift:end -->\n?", re.S)
if pattern.search(existing):
    updated = pattern.sub(lambda _m: block, existing, count=1)
else:
    sep = "\n\n" if existing.strip() else ""
    updated = existing.rstrip() + sep + block

if updated != existing:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    shutil.copy2(dst, dst.with_name(f"{dst.name}.sift-backup.{stamp}"))
    dst.write_text(updated, encoding="utf-8", newline="\n")
PYEOF
}
sync_template_file() {
  local src="$1" dst="$2"
  [[ -f "$src" ]] || return 0
  if [[ "$DRY_RUN" == "1" ]]; then
    if [[ -f "$dst" ]]; then
      echo "[dry-run] sync Sift template into existing $dst (with backup if changed)"
    else
      echo "[dry-run] write Sift template to $dst"
    fi
    return 0
  fi
  mkdir -p "$(dirname "$dst")"
  if [[ -f "$dst" ]] && cmp -s "$src" "$dst"; then
    return 0
  fi
  echo "==> Syncing Sift template into $dst"
  if [[ -f "$dst" ]]; then
    local stamp
    stamp="$(date -u +%Y%m%dT%H%M%SZ)"
    cp -p "$dst" "${dst}.sift-backup.${stamp}"
  fi
  cp "$src" "$dst"
}

[[ -d "$HOME/.claude" ]] && upsert_sift_rule "$REPO_ROOT/templates/CLAUDE.md" "$HOME/.claude/CLAUDE.md"
[[ -d "$HOME/.codex" ]] && upsert_sift_rule "$REPO_ROOT/templates/AGENTS.md" "$HOME/.codex/AGENTS.md"
[[ -d "$HOME/.gemini" ]] && upsert_sift_rule "$REPO_ROOT/templates/antigravity-sift-rule.md" "$HOME/.gemini/config/GEMINI.md"

# Sync universal coop-* lifecycle skills across all detected agent tools (no symlinks)
for coop_skill in coop-decide coop-handoff coop-align; do
  src_skill="$REPO_ROOT/templates/coop/skills/$coop_skill/SKILL.md"
  [[ -f "$src_skill" ]] || continue
  [[ -d "$HOME/.claude" ]] && sync_template_file "$src_skill" "$HOME/.claude/skills/$coop_skill/SKILL.md"
  [[ -d "$HOME/.codex" ]] && sync_template_file "$src_skill" "$HOME/.codex/skills/$coop_skill/SKILL.md"
  [[ -d "$HOME/.gemini" ]] && sync_template_file "$src_skill" "$HOME/.gemini/config/skills/$coop_skill/SKILL.md"
  if [[ "$OPENCODE_SELECTED" == "1" ]] || [[ -d "$OPENCODE_CONFIG_DIR" ]] || [[ -d "$HOME/.opencode" ]]; then
    sync_template_file "$src_skill" "$OPENCODE_CONFIG_DIR/skills/$coop_skill/SKILL.md"
  fi
done
if [[ "$OPENCODE_SELECTED" == "1" ]] || [[ -d "$OPENCODE_CONFIG_DIR" ]] || [[ -d "$HOME/.opencode" ]]; then
  upsert_sift_rule "$REPO_ROOT/templates/opencode/AGENTS.md" "$OPENCODE_CONFIG_DIR/AGENTS.md"
  sync_template_file "$REPO_ROOT/templates/opencode/skills/sift/SKILL.md" "$OPENCODE_CONFIG_DIR/skills/sift/SKILL.md"
  for cmd_file in "$REPO_ROOT"/templates/opencode/commands/sift-*.md; do
    [[ -f "$cmd_file" ]] || continue
    sync_template_file "$cmd_file" "$OPENCODE_CONFIG_DIR/commands/$(basename "$cmd_file")"
  done
  if [[ -f "$REPO_ROOT/opencode-plugin/package.json" ]]; then
    if [[ "$DRY_RUN" == "1" ]]; then
      echo "[dry-run] enable file://$REPO_ROOT/opencode-plugin in $OPENCODE_CONFIG_DIR/opencode.json"
    elif [[ -f "$OPENCODE_CONFIG_DIR/opencode.json" ]]; then
      python3 - "$OPENCODE_CONFIG_DIR/opencode.json" "file://$REPO_ROOT/opencode-plugin" <<'PYEOF'
import json, shutil, sys
from datetime import datetime, timezone
from pathlib import Path

cfg = Path(sys.argv[1])
entry = sys.argv[2]
data = json.loads(cfg.read_text(encoding="utf-8"))
plugins = list(data.get("plugins") or [])
if entry not in plugins:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    shutil.copy2(cfg, cfg.with_name(f"{cfg.name}.sift-backup.{stamp}"))
    plugins.append(entry)
    data["plugins"] = plugins
    cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PYEOF
    fi
  fi
fi

echo "==> Syncing locally installed model catalogs"
run_cmd "$SIFT_BIN" models sync

# Optional private Git sync
if [[ -n "$SYNC_REMOTE" ]]; then
  if [[ -z "$SYNC_LABEL" ]]; then
    SYNC_LABEL="$(detect_os_label)"
  fi
  echo "==> Initializing private Git sync (label=$SYNC_LABEL, branch=$SYNC_BRANCH)"
  SYNC_INIT_ARGS=(sync init --remote "$SYNC_REMOTE" --branch "$SYNC_BRANCH" --label "$SYNC_LABEL")
  if [[ "$SYNC_AUTO_PUSH" == "1" ]]; then
    SYNC_INIT_ARGS+=(--auto-push)
  fi
  run_cmd "$SIFT_BIN" "${SYNC_INIT_ARGS[@]}"
  echo "==> Pulling latest remote Sift snapshot (if remote already has data)"
  run_cmd "$SIFT_BIN" sync pull --if-newer
  echo "==> Installing OS login-pull / shutdown-push sync hooks"
  run_cmd "$SIFT_BIN" sync hooks --apply
  if [[ "$(uname -s)" == "Linux" ]] && command -v systemctl >/dev/null 2>&1; then
    echo "==> Enabling systemd --user sift-sync.service"
    if [[ "$DRY_RUN" == "1" ]]; then
      echo "[dry-run] systemctl --user enable --now sift-sync.service"
    else
      systemctl --user daemon-reload || true
      systemctl --user enable --now sift-sync.service || echo "Note: Could not enable systemd --user unit in this session; run 'systemctl --user enable --now sift-sync.service' from a normal desktop/login shell."
    fi
  fi
fi

# Optional background dispatch worker
if [[ "$ENABLE_WORKER" == "1" ]]; then
  if [[ -z "$WORKSPACE_BASE" ]]; then
    if [[ -d "$HOME/repos" ]]; then
      WORKSPACE_BASE="$HOME/repos"
    else
      WORKSPACE_BASE="$HOME"
    fi
  fi
  if [[ ${#WORKER_AGENTS[@]} -eq 0 ]]; then
    command -v agy >/dev/null 2>&1 && WORKER_AGENTS+=(antigravity)
    command -v claude >/dev/null 2>&1 && WORKER_AGENTS+=(claude)
    command -v codex >/dev/null 2>&1 && WORKER_AGENTS+=(codex)
    if [[ ${#WORKER_AGENTS[@]} -eq 0 ]]; then
      WORKER_AGENTS=(antigravity claude codex)
    fi
  fi
  WORKER_ARGS=(worker enable --allow-workspace-base "$WORKSPACE_BASE")
  for agent in "${WORKER_AGENTS[@]}"; do
    WORKER_ARGS+=(--agent "$agent")
  done
  if [[ "$ALLOW_EDITS" == "1" ]]; then
    WORKER_ARGS+=(--allow-edits)
  fi
  if [[ -n "$MAX_ROUNDS" ]]; then
    WORKER_ARGS+=(--max-rounds "$MAX_ROUNDS")
  fi
  echo "==> Enabling background dispatch worker (agents=${WORKER_AGENTS[*]}, base=$WORKSPACE_BASE, allow_edits=$ALLOW_EDITS)"
  run_cmd "$SIFT_BIN" "${WORKER_ARGS[@]}"

  if [[ "$SKIP_SERVICE" != "1" ]] && [[ "$(uname -s)" == "Linux" ]]; then
    echo "==> Installing systemd --user background worker service"
    run_cmd "$SIFT_BIN" worker systemd --apply
    if command -v systemctl >/dev/null 2>&1; then
      if [[ "$DRY_RUN" == "1" ]]; then
        echo "[dry-run] systemctl --user enable --now sift-worker.service"
      else
        systemctl --user daemon-reload || true
        systemctl --user enable --now sift-worker.service || echo "Note: Run 'systemctl --user enable --now sift-worker.service' in a normal login shell to start the worker."
      fi
    fi
  fi
fi

# Optional native Rust + GPUI desktop watcher (`sift-watch`)
SHOULD_INSTALL_WATCH="0"
if [[ "$INSTALL_WATCH_GUI" == "yes" ]]; then
  SHOULD_INSTALL_WATCH="1"
elif [[ "$INSTALL_WATCH_GUI" == "auto" ]] && [[ -f "$REPO_ROOT/watch-gui/Cargo.toml" ]] && command -v cargo >/dev/null 2>&1; then
  SHOULD_INSTALL_WATCH="1"
fi

if [[ "$SHOULD_INSTALL_WATCH" == "1" ]] && [[ -f "$REPO_ROOT/watch-gui/Cargo.toml" ]]; then
  if ! command -v cargo >/dev/null 2>&1; then
    echo "Warning: 'cargo' not found; skipping native Rust + GPUI sift-watch build. Install Rust (https://rustup.rs) and run: cd \"$REPO_ROOT/watch-gui\" && cargo install --path . --locked" >&2
  else
    if [[ "$(uname -s)" == "Linux" ]] && command -v pkg-config >/dev/null 2>&1; then
      MISSING_PC=()
      for pc in wayland-client xkbcommon xkbcommon-x11 xcb fontconfig vulkan; do
        pkg-config --exists "$pc" 2>/dev/null || MISSING_PC+=("$pc")
      done
      if [[ ${#MISSING_PC[@]} -gt 0 ]]; then
        echo "Warning: Missing Linux GPUI build libraries (${MISSING_PC[*]})." >&2
        if command -v dnf >/dev/null 2>&1; then
          echo "  Fedora: sudo dnf install -y wayland-devel libxkbcommon-devel libxkbcommon-x11-devel libxcb-devel xcb-util-devel fontconfig-devel vulkan-loader-devel clang pkg-config" >&2
        elif command -v apt-get >/dev/null 2>&1; then
          echo "  Debian/Ubuntu: sudo apt-get install -y libwayland-dev libxkbcommon-dev libxkbcommon-x11-dev libxcb1-dev libfontconfig1-dev libvulkan-dev clang pkg-config" >&2
        fi
      fi
    fi

    echo "==> Building & installing native Rust + GPUI desktop watcher (sift-watch)"
    run_cmd cargo install --path "$REPO_ROOT/watch-gui" --locked --force

    if [[ "$(uname -s)" == "Linux" ]]; then
      WATCH_BIN="$(command -v sift-watch || printf '%s' "$HOME/.cargo/bin/sift-watch")"
      ICON_DIR="$HOME/.local/share/icons/hicolor/256x256/apps"
      APP_DIR="$HOME/.local/share/applications"
      DESKTOP_FILE="$APP_DIR/sift-watch.desktop"
      echo "==> Installing Linux desktop launcher ($DESKTOP_FILE)"
      if [[ "$DRY_RUN" == "1" ]]; then
        echo "[dry-run] install $REPO_ROOT/assets/sift-watch.png -> $ICON_DIR/sift-watch.png"
        echo "[dry-run] write $DESKTOP_FILE (Exec=$WATCH_BIN)"
      else
        mkdir -p "$ICON_DIR" "$APP_DIR"
        if [[ -f "$REPO_ROOT/assets/sift-watch.png" ]]; then
          cp "$REPO_ROOT/assets/sift-watch.png" "$ICON_DIR/sift-watch.png"
        fi
        cat > "$DESKTOP_FILE" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Sift Watch
Comment=Read-only multi-agent collaboration monitor for Sift
Exec=$WATCH_BIN
Icon=sift-watch
Terminal=false
Categories=Development;Utility;
StartupWMClass=sift-watch
DESKTOP
        chmod 644 "$DESKTOP_FILE"
        command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APP_DIR" >/dev/null 2>&1 || true
        command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q -t "$HOME/.local/share/icons/hicolor" >/dev/null 2>&1 || true
      fi
    fi
  fi
fi

echo "==> Running sift doctor"
run_cmd "$SIFT_BIN" doctor

cat <<EOF

Done! Sift is installed from this exact repository ($REPO_ROOT).

Helpful commands:
  sift doctor
  sift watch
  sift models list
  sift worker status
  sift sync status

Note: Make sure "$HOME/.local/bin" and "$HOME/.cargo/bin" are in your shell PATH, then restart any open
desktop apps or terminal agent sessions so they pick up the Sift MCP server.
EOF
