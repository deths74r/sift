<#
.SYNOPSIS
  Sift Exact-Version Installer for Windows (PowerShell 5.1+ / PowerShell 7+).

.DESCRIPTION
  Installs the exact locked version of Sift from this repository so dual-boot
  and multi-machine setups stay 100% schema- and version-compatible with `sift sync`.

.EXAMPLE
  .\scripts\install.ps1

.EXAMPLE
  .\scripts\install.ps1 -SyncRemote "git@github.com:<you>/sift-state.git" -SyncLabel "windows-11" -EnableWorker -AllowEdits -WorkspaceBase "$HOME\Documents\repos"
#>

[CmdletBinding()]
param(
  [string]$Clients = "auto",
  [ValidateSet("auto", "yes", "no")]
  [string]$Hooks = "auto",
  [string]$SyncRemote = "",
  [string]$SyncLabel = "windows-11",
  [string]$SyncBranch = "main",
  [switch]$NoAutoPush,
  [switch]$EnableWorker,
  [switch]$AllowEdits,
  [string[]]$Agent = @(),
  [int]$MaxRounds = 0,
  [string]$WorkspaceBase = "",
  [ValidateSet("auto", "yes", "no")]
  [string]$WatchGui = "auto",
  [switch]$SkipService,
  [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not (Test-Path (Join-Path $RepoRoot "pyproject.toml"))) {
  throw "pyproject.toml not found in $RepoRoot. Run this script from inside the sift repository."
}

if ($AllowEdits) {
  $EnableWorker = $true
}

function Invoke-Step {
  param(
    [string]$Executable,
    [string[]]$Arguments
  )
  if ($DryRun) {
    Write-Host ("[dry-run] {0} {1}" -f $Executable, ($Arguments -join " "))
    return
  }
  & $Executable @Arguments
  if ($LASTEXITCODE -ne 0) {
    throw "Command failed with exit code ${LASTEXITCODE}: $Executable $($Arguments -join ' ')"
  }
}

# Refresh PATH with User entries (e.g. ~/.local/bin)
$userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath) {
  $env:PATH = "$userPath;$env:PATH"
}
$localBin = Join-Path $HOME ".local\bin"
$cargoBin = Join-Path $HOME ".cargo\bin"
if ($env:PATH -notlike "*$localBin*") {
  $env:PATH = "$localBin;$env:PATH"
}
if ($env:PATH -notlike "*$cargoBin*") {
  $env:PATH = "$cargoBin;$env:PATH"
}

Write-Host "==> Installing exact Sift build from $RepoRoot"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
  Write-Host "==> 'uv' not found; installing uv via winget..."
  if ($DryRun) {
    Write-Host "[dry-run] winget install --id astral-sh.uv -e --accept-source-agreements --accept-package-agreements"
  } else {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
      winget install --id astral-sh.uv -e --accept-source-agreements --accept-package-agreements
      $userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
      if ($userPath) { $env:PATH = "$userPath;$env:PATH" }
    } else {
      throw "uv is not installed and winget was not found. Install uv from https://docs.astral.sh/uv/getting-started/installation/ and re-run."
    }
  }
}

Invoke-Step "uv" @("tool", "install", "--editable", "--force", $RepoRoot)

# Ensure ~/.local/bin is on persistent User PATH
if (-not $DryRun -and (Test-Path $localBin)) {
  $curUserPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
  if (-not $curUserPath -or ($curUserPath -split ";" -notcontains $localBin)) {
    $newUserPath = if ($curUserPath) { "$curUserPath;$localBin" } else { $localBin }
    [System.Environment]::SetEnvironmentVariable("Path", $newUserPath, "User")
    Write-Host "==> Added $localBin to your User PATH"
  }
}

$siftCmd = Get-Command sift -ErrorAction SilentlyContinue
$SiftBin = if ($siftCmd) { $siftCmd.Source } else { Join-Path $localBin "sift.exe" }

# Detect / resolve target MCP clients
$OpenCodeConfigDir = Join-Path $HOME ".config\opencode"
$SelectedClients = @()
if ($Clients -eq "none") {
  $SelectedClients = @()
} elseif ($Clients -eq "all") {
  $SelectedClients = @("antigravity", "claude", "claude-desktop", "codex", "opencode")
} elseif ($Clients -eq "auto") {
  if ((Get-Command agy -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $HOME ".gemini"))) {
    $SelectedClients += "antigravity"
  }
  if ((Get-Command claude -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $HOME ".claude.json")) -or (Test-Path (Join-Path $HOME ".claude"))) {
    $SelectedClients += "claude"
  }
  $msixClaude = Get-ChildItem -Path (Join-Path $env:LOCALAPPDATA "Packages") -Filter "Claude_*" -Directory -ErrorAction SilentlyContinue
  if ($msixClaude -or (Test-Path (Join-Path $env:APPDATA "Claude"))) {
    $SelectedClients += "claude-desktop"
  }
  if ((Get-Command codex -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $HOME ".codex"))) {
    $SelectedClients += "codex"
  }
  if (
    (Get-Command opencode -ErrorAction SilentlyContinue) -or
    (Test-Path $OpenCodeConfigDir) -or
    (Test-Path (Join-Path $HOME ".opencode")) -or
    (Test-Path (Join-Path $env:LOCALAPPDATA "OpenCode")) -or
    (Test-Path (Join-Path $env:LOCALAPPDATA "Programs\OpenCode"))
  ) {
    $SelectedClients += "opencode"
  }
} else {
  $SelectedClients = $Clients -split "," | ForEach-Object { $_.Trim() } | Where-Object { $_ }
}
$OpenCodeSelected = $SelectedClients -contains "opencode"

if ($SelectedClients.Count -gt 0) {
  Write-Host ("==> Configuring MCP clients: {0}" -f ($SelectedClients -join ", "))
  foreach ($c in $SelectedClients) {
    Invoke-Step $SiftBin @("install", "--client", $c, "--apply")
  }
} else {
  Write-Host "==> No MCP clients selected/detected (you can run 'sift install --client all --apply' later)."
}

# Claude Code auto-check hooks
$InstallClaudeHooks = ($Hooks -eq "yes") -or (
  ($Hooks -eq "auto") -and (
    (Get-Command claude -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $HOME ".claude"))
  )
)
if ($InstallClaudeHooks) {
  Write-Host "==> Installing Claude Code SessionStart & UserPromptSubmit Sift hooks"
  Invoke-Step $SiftBin @("install-hooks", "--client", "claude", "--apply")
}

# Upsert Sift collaboration rule block into global agent instruction files
# (creates if missing, appends if custom instructions exist, updates only the
#  <!-- sift:start --> ... <!-- sift:end --> block on subsequent runs).
$rulePairs = @(
  @{ Active = (Test-Path (Join-Path $HOME ".claude")); Src = (Join-Path $RepoRoot "templates\CLAUDE.md"); Dst = (Join-Path $HOME ".claude\CLAUDE.md") },
  @{ Active = (Test-Path (Join-Path $HOME ".codex"));  Src = (Join-Path $RepoRoot "templates\AGENTS.md"); Dst = (Join-Path $HOME ".codex\AGENTS.md") },
  @{ Active = (Test-Path (Join-Path $HOME ".gemini")); Src = (Join-Path $RepoRoot "templates\antigravity-sift-rule.md"); Dst = (Join-Path $HOME ".gemini\config\GEMINI.md") },
  @{ Active = ($OpenCodeSelected -or (Test-Path $OpenCodeConfigDir) -or (Test-Path (Join-Path $HOME ".opencode"))); Src = (Join-Path $RepoRoot "templates\opencode\AGENTS.md"); Dst = (Join-Path $OpenCodeConfigDir "AGENTS.md") }
)
foreach ($rp in $rulePairs) {
  if ($rp.Active -and (Test-Path $rp.Src)) {
    if ($DryRun) {
      if (Test-Path $rp.Dst) {
        Write-Host "[dry-run] upsert Sift rule block into existing $($rp.Dst) (with backup, preserving custom rules)"
      } else {
        Write-Host "[dry-run] write Sift rule block to $($rp.Dst)"
      }
      continue
    }
    Write-Host "==> Syncing Sift collaboration rules into $($rp.Dst)"
    $dstDir = Split-Path -Parent $rp.Dst
    if (-not (Test-Path $dstDir)) { New-Item -ItemType Directory -Path $dstDir -Force | Out-Null }

    $rawBody = [System.IO.File]::ReadAllText($rp.Src, [System.Text.Encoding]::UTF8) -replace "`r`n", "`n"
    $cleanBody = ([regex]::Replace($rawBody, "(?s)\A---\n.*?\n---\n+", "")).Trim()
    $block = "<!-- sift:start -->`n$cleanBody`n<!-- sift:end -->`n"

    if (-not (Test-Path $rp.Dst)) {
      [System.IO.File]::WriteAllText($rp.Dst, $block, (New-Object System.Text.UTF8Encoding($false)))
    } else {
      $existing = [System.IO.File]::ReadAllText($rp.Dst, [System.Text.Encoding]::UTF8) -replace "`r`n", "`n"
      $re = [regex]"(?s)<!-- sift:start -->.*?<!-- sift:end -->\n?"
      if ($re.IsMatch($existing)) {
        $updated = $re.Replace($existing, { param($m) $block }, 1)
      } else {
        $sep = if ($existing.Trim()) { "`n`n" } else { "" }
        $updated = $existing.TrimEnd() + $sep + $block
      }
      if ($updated -ne $existing) {
        $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
        Copy-Item -Path $rp.Dst -Destination ("$($rp.Dst).sift-backup.$stamp") -Force
        [System.IO.File]::WriteAllText($rp.Dst, $updated, (New-Object System.Text.UTF8Encoding($false)))
      }
    }
  }
}

# Sync universal coop-* lifecycle skills across all detected agent tools (no symlinks)
$coopSkills = @("coop-decide", "coop-handoff", "coop-align")
$coopTargets = @(
  @{ Active = (Test-Path (Join-Path $HOME ".claude")); Root = (Join-Path $HOME ".claude\skills") },
  @{ Active = (Test-Path (Join-Path $HOME ".codex"));  Root = (Join-Path $HOME ".codex\skills") },
  @{ Active = (Test-Path (Join-Path $HOME ".gemini")); Root = (Join-Path $HOME ".gemini\config\skills") },
  @{ Active = ($OpenCodeSelected -or (Test-Path $OpenCodeConfigDir) -or (Test-Path (Join-Path $HOME ".opencode"))); Root = (Join-Path $OpenCodeConfigDir "skills") }
)
foreach ($skillName in $coopSkills) {
  $srcSkill = Join-Path $RepoRoot "templates\coop\skills\$skillName\SKILL.md"
  if (-not (Test-Path $srcSkill)) { continue }
  foreach ($ct in $coopTargets) {
    if (-not $ct.Active) { continue }
    $dstSkill = Join-Path $ct.Root "$skillName\SKILL.md"
    if ($DryRun) {
      Write-Host "[dry-run] sync coop skill $skillName -> $dstSkill"
      continue
    }
    $srcContent = [System.IO.File]::ReadAllText($srcSkill, [System.Text.Encoding]::UTF8) -replace "`r`n", "`n"
    $needsWrite = $true
    if (Test-Path $dstSkill) {
      $dstContent = [System.IO.File]::ReadAllText($dstSkill, [System.Text.Encoding]::UTF8) -replace "`r`n", "`n"
      if ($srcContent -eq $dstContent) { $needsWrite = $false }
    }
    if ($needsWrite) {
      Write-Host "==> Syncing coop skill $skillName into $dstSkill"
      $dstParent = Split-Path -Parent $dstSkill
      if (-not (Test-Path $dstParent)) { New-Item -ItemType Directory -Path $dstParent -Force | Out-Null }
      if (Test-Path $dstSkill) {
        $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
        Copy-Item -Path $dstSkill -Destination ("$dstSkill.sift-backup.$stamp") -Force
      }
      [System.IO.File]::WriteAllText($dstSkill, $srcContent, (New-Object System.Text.UTF8Encoding($false)))
    }
  }
}

# Sync OpenCode Sift skill and slash commands when OpenCode is selected or installed
if ($OpenCodeSelected -or (Test-Path $OpenCodeConfigDir) -or (Test-Path (Join-Path $HOME ".opencode"))) {
  $ocTemplates = @(
    @{ Src = (Join-Path $RepoRoot "templates\opencode\skills\sift\SKILL.md"); Dst = (Join-Path $OpenCodeConfigDir "skills\sift\SKILL.md") }
  )
  $ocCmdDir = Join-Path $RepoRoot "templates\opencode\commands"
  if (Test-Path $ocCmdDir) {
    foreach ($cmdFile in Get-ChildItem -Path $ocCmdDir -Filter "sift-*.md" -File) {
      $ocTemplates += @{ Src = $cmdFile.FullName; Dst = (Join-Path $OpenCodeConfigDir ("commands\" + $cmdFile.Name)) }
    }
  }
  foreach ($tpl in $ocTemplates) {
    if (-not (Test-Path $tpl.Src)) { continue }
    if ($DryRun) {
      if (Test-Path $tpl.Dst) {
        Write-Host "[dry-run] sync Sift template into existing $($tpl.Dst) (with backup if changed)"
      } else {
        Write-Host "[dry-run] write Sift template to $($tpl.Dst)"
      }
      continue
    }
    $srcContent = [System.IO.File]::ReadAllText($tpl.Src, [System.Text.Encoding]::UTF8) -replace "`r`n", "`n"
    $needsWrite = $true
    if (Test-Path $tpl.Dst) {
      $dstContent = [System.IO.File]::ReadAllText($tpl.Dst, [System.Text.Encoding]::UTF8) -replace "`r`n", "`n"
      if ($srcContent -eq $dstContent) { $needsWrite = $false }
    }
    if ($needsWrite) {
      Write-Host "==> Syncing Sift template into $($tpl.Dst)"
      $dstDir = Split-Path -Parent $tpl.Dst
      if (-not (Test-Path $dstDir)) { New-Item -ItemType Directory -Path $dstDir -Force | Out-Null }
      if (Test-Path $tpl.Dst) {
        $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
        Copy-Item -Path $tpl.Dst -Destination ("$($tpl.Dst).sift-backup.$stamp") -Force
      }
      [System.IO.File]::WriteAllText($tpl.Dst, $srcContent, (New-Object System.Text.UTF8Encoding($false)))
    }
  }
  $ocPluginPkg = Join-Path $RepoRoot "opencode-plugin\package.json"
  $ocCfgPath = Join-Path $OpenCodeConfigDir "opencode.json"
  if (Test-Path $ocPluginPkg) {
    $pluginUri = ([System.Uri](Join-Path $RepoRoot "opencode-plugin")).AbsoluteUri
    if ($DryRun) {
      Write-Host "[dry-run] enable $pluginUri in $ocCfgPath"
    } elseif (Test-Path $ocCfgPath) {
      python -c "import json, shutil, sys; from datetime import datetime, timezone; from pathlib import Path; cfg=Path(sys.argv[1]); entry=sys.argv[2]; d=json.loads(cfg.read_text(encoding='utf-8')); ps=list(d.get('plugins') or []); (entry not in ps) and (shutil.copy2(cfg, cfg.with_name(cfg.name+'.sift-backup.'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))), ps.append(entry), d.__setitem__('plugins', ps), cfg.write_text(json.dumps(d, indent=2)+'\n', encoding='utf-8'))" $ocCfgPath $pluginUri
    }
  }
}

Write-Host "==> Syncing locally installed model catalogs"
Invoke-Step $SiftBin @("models", "sync")

# Optional private Git sync
if ($SyncRemote) {
  Write-Host "==> Initializing private Git sync (label=$SyncLabel, branch=$SyncBranch)"
  $syncInitArgs = @("sync", "init", "--remote", $SyncRemote, "--branch", $SyncBranch, "--label", $SyncLabel)
  if (-not $NoAutoPush) {
    $syncInitArgs += "--auto-push"
  }
  Invoke-Step $SiftBin $syncInitArgs
  Write-Host "==> Pulling latest remote Sift snapshot (if remote already has data)"
  Invoke-Step $SiftBin @("sync", "pull", "--if-newer")
  Write-Host "==> Generating Windows login/logout sync hooks"
  Invoke-Step $SiftBin @("sync", "hooks", "--apply")
}

# Optional background dispatch worker + Task Scheduler service
if ($EnableWorker) {
  if (-not $WorkspaceBase) {
    $defaultRepos = Join-Path $HOME "Documents\repos"
    $altRepos = Join-Path $HOME "repos"
    if (Test-Path $defaultRepos) {
      $WorkspaceBase = $defaultRepos
    } elseif (Test-Path $altRepos) {
      $WorkspaceBase = $altRepos
    } else {
      $WorkspaceBase = $HOME
    }
  }
  if ($Agent.Count -eq 0) {
    $detected = @()
    if (Get-Command agy -ErrorAction SilentlyContinue) { $detected += "antigravity" }
    if (Get-Command claude -ErrorAction SilentlyContinue) { $detected += "claude" }
    if (Get-Command codex -ErrorAction SilentlyContinue) { $detected += "codex" }
    if ($detected.Count -eq 0) { $detected = @("antigravity", "claude", "codex") }
    $Agent = $detected
  }

  $workerArgs = @("worker", "enable", "--allow-workspace-base", $WorkspaceBase)
  foreach ($a in $Agent) {
    $workerArgs += @("--agent", $a)
  }
  if ($AllowEdits) {
    $workerArgs += "--allow-edits"
  }
  if ($MaxRounds -gt 0) {
    $workerArgs += @("--max-rounds", "$MaxRounds")
  }
  Write-Host ("==> Enabling background dispatch worker (agents={0}, base={1}, allow_edits={2})" -f ($Agent -join ","), $WorkspaceBase, [bool]$AllowEdits)
  Invoke-Step $SiftBin $workerArgs

  if (-not $SkipService) {
    Write-Host "==> Registering and starting Windows Task Scheduler service (SiftBackgroundWorker)"
    Invoke-Step $SiftBin @("worker", "windows-task", "--apply", "--start")
  }
}

# Optional native Rust + GPUI desktop watcher (`sift-watch`)
$watchManifest = Join-Path $RepoRoot "watch-gui\Cargo.toml"
$hasCargo = [bool](Get-Command cargo -ErrorAction SilentlyContinue)
$InstallWatchGui = (Test-Path $watchManifest) -and (
  ($WatchGui -eq "yes") -or (($WatchGui -eq "auto") -and $hasCargo)
)
if ($InstallWatchGui) {
  if (-not $hasCargo) {
    Write-Warning "'cargo' not found; skipping native Rust + GPUI sift-watch build. Install Rust (https://rustup.rs) and run: cargo install --path `"$RepoRoot\watch-gui`" --locked"
  } else {
    Write-Host "==> Building & installing native Rust + GPUI desktop watcher (sift-watch)"
    Invoke-Step "cargo" @("install", "--path", (Join-Path $RepoRoot "watch-gui"), "--locked", "--force")

    $watchExe = Join-Path $cargoBin "sift-watch.exe"
    $iconPath = Join-Path $RepoRoot "assets\sift-watch.ico"
    $desktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "Sift Watch.lnk"
    if ($DryRun) {
      Write-Host "[dry-run] create Desktop shortcut $desktopLnk -> $watchExe"
    } elseif (Test-Path $watchExe) {
      try {
        $wshell = New-Object -ComObject WScript.Shell
        $sc = $wshell.CreateShortcut($desktopLnk)
        $sc.TargetPath = $watchExe
        $sc.WorkingDirectory = $HOME
        $sc.Description = "Sift Watch — Read-only multi-agent collaboration monitor"
        if (Test-Path $iconPath) { $sc.IconLocation = $iconPath }
        $sc.Save()
        Write-Host "==> Created Desktop shortcut: $desktopLnk"
      } catch {
        Write-Warning "Could not create Desktop shortcut: $_"
      }
    }
  }
}

Write-Host "==> Running sift doctor"
Invoke-Step $SiftBin @("doctor")

Write-Host ""
Write-Host "Done! Sift is installed from this exact repository ($RepoRoot)."
Write-Host ""
Write-Host "Helpful commands:"
Write-Host "  sift doctor"
Write-Host "  sift watch"
Write-Host "  sift models list"
Write-Host "  sift worker status"
Write-Host "  sift sync status"
Write-Host ""
Write-Host "Restart any open desktop apps or terminal agent sessions so they pick up the Sift MCP server."
