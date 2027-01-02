//! General, zero-hardcoding Live Git DAG + Sift SQLite → Transit-Loom × Obsidian Vault projection engine.
//!
//! Three-stage pipeline:
//! 1. `load_db_facts` + `load_git_facts`: Read-only SQLite + scoped fast Git history reader
//!    (never leaks sealed blind-review submissions; never pollutes the map with 60+ stale branches).
//! 2. `build_topology`: Extracts real Trunk, Merged side-branches (1 level deep from merge clasps),
//!    Active unmerged feature branches (terraced onto v2), Sift worktree spurs (with live on-disk
//!    `git diff` fallback for preserved dirty worktrees), real OS Handoff Gates, Folded commit runs,
//!    grouped Peer Consult arches, and open Escalation/Decision markers.
//! 3. `build_live_graph`: Assigns monotonic DAG-respecting horizontal coordinates (`u`) and
//!    non-overlapping Macro terrace rows (`macro_row`) + Meso lanes, builds rich interlinked
//!    Obsidian Vault notes + editable workspace Markdown docs, and computes truthful Why Focus stories.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;
#[cfg(windows)]
use std::os::windows::process::CommandExt;

use rusqlite::{Connection, OpenFlags, params};

use crate::docs::{
    DEFAULT_VAULT_SCAN_LIMIT, classify_vault_note_kind, load_coop_config, scan_workspace_markdown,
};
use crate::graph::{
    ConsultArchOverlay, EdgeKind, FoldedCommit, FoldedRunOverlay, GraphEdge, HandoffGateOverlay,
    NoteKind, PivotZoneOverlay, ProjectGraph, ProvenanceTier, ReadinessSummary, SettledStrand,
    StageColumn, Station, StationKind, Strand, StrandKind, StrandStatus, VaultNote, VoiceEntry,
    compute_bytes_fingerprint, trunc_ellipsis,
};
use crate::model::{
    ActorKey, DiffLineKind, Tone, WatchSnapshot, parse_unified_diff, short_ts,
};
use crate::paths::SiftPaths;

// ─────────────────────────────────────────────────────────────────────────────
// Stage 1: Raw Live Facts (SQLite + Scoped Git DAG)
// ─────────────────────────────────────────────────────────────────────────────

#[derive(Debug, Clone, Default)]
pub struct DbFacts {
    pub handoffs: Vec<DbHandoff>,
    pub jobs: Vec<DbJob>,
    pub tasks: Vec<DbTask>,
    pub decisions: Vec<DbDecision>,
    pub escalations: Vec<DbEscalation>,
    pub findings_count: usize,
    pub evidence_count: usize,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct DbHandoff {
    pub id: String,
    pub created_by: String,
    pub source_os: String,
    pub machine_label: String,
    pub title: String,
    pub summary: String,
    pub needs_human: Option<String>,
    pub git_branch: Option<String>,
    pub git_commit_sha: Option<String>,
    pub files_touched: Vec<String>,
    pub blockers: Vec<String>,
    pub next_steps: Vec<String>,
    pub status: String,
    pub created_at: String,
    pub ts_unix: i64,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct DbJob {
    pub id: String,
    pub requested_by: String,
    pub target_agent: String,
    pub job_type: String,
    pub status: String,
    pub task_id: Option<String>,
    pub model: Option<String>,
    pub prompt: String,
    pub result_summary: Option<String>,
    pub error_message: Option<String>,
    pub base_sha: Option<String>,
    pub worktree_path: Option<String>,
    pub worktree_branch: Option<String>,
    pub worktree_commit_sha: Option<String>,
    pub worktree_status: Option<String>,
    pub changed_files: Vec<String>,
    pub diff_summary: Option<String>,
    pub diff_patch: Option<String>,
    pub verify_status: Option<String>,
    pub machine_label: Option<String>,
    pub created_at: String,
    pub ts_unix: i64,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct DbTask {
    pub id: String,
    pub title: String,
    pub description: String,
    pub status: String,
    pub owner: Option<String>,
    pub blocked_reason: Option<String>,
    pub verified_sha: Option<String>,
    pub check_status: Option<String>,
    pub peer_verdict: Option<String>,
    pub created_at: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct DbDecision {
    pub id: String,
    pub title: String,
    pub status: String,
    pub summary: String,
    pub rationale: String,
    pub proposed_by: String,
    pub created_at: String,
    pub ts_unix: i64,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct DbEscalation {
    pub id: String,
    pub title: String,
    pub summary: String,
    pub priority: String,
    pub status: String,
    pub escalated_by: String,
    pub resolution: Option<String>,
    pub created_at: String,
    pub ts_unix: i64,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct GitCommit {
    pub sha: String,
    pub short_sha: String,
    pub parents: Vec<String>,
    pub ts_unix: i64,
    pub author: String,
    pub subject: String,
    pub refs: Vec<String>,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct GitBranchRef {
    pub name: String,
    pub sha: String,
    pub ts_unix: i64,
    pub subject: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct GitTagRef {
    pub name: String,
    pub sha: String,
    pub ts_unix: i64,
    pub subject: String,
    pub is_archive: bool,
}

#[derive(Debug, Clone, Default)]
pub struct GitFacts {
    pub available: bool,
    pub head_sha: Option<String>,
    pub head_branch: Option<String>,
    pub default_branch: Option<String>,
    pub default_tip: Option<String>,
    /// Full first-parent commit SHA list of `default_branch` ordered oldest (repo root commit) → newest (tip).
    pub mainline_shas: Vec<String>,
    pub branches: Vec<GitBranchRef>,
    pub tags: Vec<GitTagRef>,
    pub commits: HashMap<String, GitCommit>,
    pub short_to_full: HashMap<String, String>,
    pub worktree_diffs: HashMap<String, (String, String)>, // job_id -> (header, unified diff)
}

impl GitFacts {
    pub fn resolve_sha(&self, raw: &str) -> Option<String> {
        let s = raw.trim();
        if s.is_empty() {
            return None;
        }
        if self.commits.contains_key(s) {
            return Some(s.to_string());
        }
        let prefix: String = s.chars().take(7).collect();
        if let Some(full) = self.short_to_full.get(&prefix) {
            return Some(full.clone());
        }
        self.commits
            .keys()
            .find(|k| k.starts_with(s))
            .cloned()
    }
}

fn run_git(ws: &Path, args: &[&str]) -> Option<String> {
    let mut cmd = Command::new("git");
    cmd.arg("-C").arg(ws).args(args);
    #[cfg(windows)]
    {
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    let out = cmd.output().ok()?;
    if !out.status.success() {
        return None;
    }
    Some(String::from_utf8_lossy(&out.stdout).to_string())
}

fn parse_iso_unix(raw: &str) -> i64 {
    chrono::DateTime::parse_from_rfc3339(raw)
        .map(|dt| dt.timestamp())
        .or_else(|_| {
            chrono::NaiveDateTime::parse_from_str(raw, "%Y-%m-%d %H:%M:%S")
                .map(|dt| dt.and_utc().timestamp())
        })
        .unwrap_or(0)
}

fn fmt_short_date(ts_unix: i64) -> String {
    if ts_unix <= 0 {
        return String::new();
    }
    chrono::DateTime::from_timestamp(ts_unix, 0)
        .map(|dt| dt.with_timezone(&chrono::Local).format("%b %-d").to_string())
        .unwrap_or_default()
}

fn parse_git_log_lines(raw: &str, gf: &mut GitFacts) -> Vec<String> {
    let mut order = Vec::new();
    for line in raw.lines() {
        let mut it = line.split('\x1f');
        let Some(sha) = it.next() else { continue };
        let Some(short_sha) = it.next() else { continue };
        let parents_raw = it.next().unwrap_or("");
        let ts_unix = it.next().and_then(|s| s.parse::<i64>().ok()).unwrap_or(0);
        let author = it.next().unwrap_or("").to_string();
        let subject = it.next().unwrap_or("").to_string();
        let refs_raw = it.next().unwrap_or("");
        let parents = parents_raw
            .split_whitespace()
            .map(|s| s.to_string())
            .collect();
        let refs = refs_raw
            .split(',')
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();
        order.push(sha.to_string());
        gf.short_to_full
            .insert(short_sha.to_string(), sha.to_string());
        gf.commits.entry(sha.to_string()).or_insert(GitCommit {
            sha: sha.to_string(),
            short_sha: short_sha.to_string(),
            parents,
            ts_unix,
            author,
            subject,
            refs,
        });
    }
    order
}

fn parse_json_strings(raw: Option<String>) -> Vec<String> {
    let Some(s) = raw else { return Vec::new() };
    serde_json::from_str::<Vec<String>>(&s).unwrap_or_default()
}

fn actor_from_str(s: &str) -> ActorKey {
    let low = s.to_ascii_lowercase();
    if low.contains("claude") {
        ActorKey::Claude
    } else if low.contains("codex") || low.contains("openai") || low.contains("gpt") {
        ActorKey::Codex
    } else if low.contains("opencode") || low == "oc" {
        ActorKey::OpenCode
    } else if low.contains("antigravity") || low.contains("gemini") || low == "agy" {
        ActorKey::Antigravity
    } else {
        ActorKey::Other
    }
}

fn pretty_machine(source_os: &str, machine_label: &str) -> String {
    let raw = if !machine_label.trim().is_empty() {
        machine_label.trim()
    } else {
        source_os.trim()
    };
    let low = raw.to_ascii_lowercase();
    if low.contains("win") {
        if low.contains("11") {
            "Win 11".into()
        } else {
            "Windows".into()
        }
    } else if low.contains("fedora") {
        if low.contains("45") {
            "Fedora 45".into()
        } else {
            "Fedora".into()
        }
    } else if low.contains("linux") {
        "Linux".into()
    } else if low.contains("mac") || low.contains("darwin") {
        "macOS".into()
    } else if raw.is_empty() {
        "Local".into()
    } else {
        trunc_ellipsis(raw, 14)
    }
}

pub fn load_db_facts(db_path: &Path, workspace_id: &str) -> DbFacts {
    let mut facts = DbFacts::default();
    if !db_path.exists() || workspace_id.is_empty() {
        return facts;
    }
    let Ok(conn) = Connection::open_with_flags(
        db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    ) else {
        return facts;
    };
    let _ = conn.busy_timeout(Duration::from_millis(2000));

    // All handoffs (chronological) — including picked_up so OS transitions are visible!
    // Check if migration 008 `needs_human` column exists so older v7 databases remain readable.
    let has_needs_human = conn
        .prepare("PRAGMA table_info(handoffs)")
        .ok()
        .and_then(|mut s| {
            s.query_map([], |r| r.get::<_, String>(1))
                .ok()
                .map(|rows| rows.flatten().any(|col| col == "needs_human"))
        })
        .unwrap_or(false);
    let handoff_sql = if has_needs_human {
        "SELECT id, COALESCE(created_by,''), COALESCE(source_os,''), COALESCE(machine_label,''),
                COALESCE(title,''), COALESCE(summary,''), needs_human, git_branch, git_commit_sha,
                files_touched_json, blockers_json, next_steps_json, COALESCE(status,''), COALESCE(created_at,'')
         FROM handoffs
         WHERE workspace_id = ?1
         ORDER BY created_at ASC"
    } else {
        "SELECT id, COALESCE(created_by,''), COALESCE(source_os,''), COALESCE(machine_label,''),
                COALESCE(title,''), COALESCE(summary,''), NULL, git_branch, git_commit_sha,
                files_touched_json, blockers_json, next_steps_json, COALESCE(status,''), COALESCE(created_at,'')
         FROM handoffs
         WHERE workspace_id = ?1
         ORDER BY created_at ASC"
    };
    if let Ok(mut stmt) = conn.prepare(handoff_sql) {
        if let Ok(rows) = stmt.query_map(params![workspace_id], |r| {
            let created_at: String = r.get(13)?;
            Ok(DbHandoff {
                id: r.get(0)?,
                created_by: r.get(1)?,
                source_os: r.get(2)?,
                machine_label: r.get(3)?,
                title: r.get(4)?,
                summary: r.get(5)?,
                needs_human: r.get(6)?,
                git_branch: r.get(7)?,
                git_commit_sha: r.get(8)?,
                files_touched: parse_json_strings(r.get(9)?),
                blockers: parse_json_strings(r.get(10)?),
                next_steps: parse_json_strings(r.get(11)?),
                status: r.get(12)?,
                ts_unix: parse_iso_unix(&created_at),
                created_at,
            })
        }) {
            facts.handoffs = rows.flatten().collect();
        }
    }

    // All dispatch_jobs (chronological)
    if let Ok(mut stmt) = conn.prepare(
        "SELECT id, COALESCE(requested_by,''), COALESCE(target_agent,''), COALESCE(job_type,''),
                COALESCE(status,''), task_id, model, COALESCE(prompt,''), result_summary, error_message,
                base_sha, worktree_path, worktree_branch, worktree_commit_sha, worktree_status,
                changed_files_json, diff_summary, diff_patch, verify_status, machine_label, COALESCE(created_at,'')
         FROM dispatch_jobs
         WHERE workspace_id = ?1
         ORDER BY created_at ASC",
    ) {
        if let Ok(rows) = stmt.query_map(params![workspace_id], |r| {
            let created_at: String = r.get(20)?;
            Ok(DbJob {
                id: r.get(0)?,
                requested_by: r.get(1)?,
                target_agent: r.get(2)?,
                job_type: r.get(3)?,
                status: r.get(4)?,
                task_id: r.get(5)?,
                model: r.get(6)?,
                prompt: r.get(7)?,
                result_summary: r.get(8)?,
                error_message: r.get(9)?,
                base_sha: r.get(10)?,
                worktree_path: r.get(11)?,
                worktree_branch: r.get(12)?,
                worktree_commit_sha: r.get(13)?,
                worktree_status: r.get(14)?,
                changed_files: parse_json_strings(r.get(15)?),
                diff_summary: r.get(16)?,
                diff_patch: r.get(17)?,
                verify_status: r.get(18)?,
                machine_label: r.get(19)?,
                ts_unix: parse_iso_unix(&created_at),
                created_at,
            })
        }) {
            facts.jobs = rows.flatten().collect();
        }
    }

    // All tasks
    if let Ok(mut stmt) = conn.prepare(
        "SELECT id, COALESCE(title,''), COALESCE(description,''), COALESCE(status,''), owner,
                blocked_reason, verified_sha, check_status, peer_verdict, COALESCE(created_at,'')
         FROM tasks
         WHERE workspace_id = ?1
         ORDER BY created_at ASC",
    ) {
        if let Ok(rows) = stmt.query_map(params![workspace_id], |r| {
            Ok(DbTask {
                id: r.get(0)?,
                title: r.get(1)?,
                description: r.get(2)?,
                status: r.get(3)?,
                owner: r.get(4)?,
                blocked_reason: r.get(5)?,
                verified_sha: r.get(6)?,
                check_status: r.get(7)?,
                peer_verdict: r.get(8)?,
                created_at: r.get(9)?,
            })
        }) {
            facts.tasks = rows.flatten().collect();
        }
    }

    // All decisions
    if let Ok(mut stmt) = conn.prepare(
        "SELECT id, COALESCE(title,''), COALESCE(status,''), COALESCE(summary,''),
                COALESCE(rationale,''), COALESCE(proposed_by,''), COALESCE(created_at,'')
         FROM decisions
         WHERE workspace_id = ?1
         ORDER BY created_at ASC",
    ) {
        if let Ok(rows) = stmt.query_map(params![workspace_id], |r| {
            let created_at: String = r.get(6)?;
            Ok(DbDecision {
                id: r.get(0)?,
                title: r.get(1)?,
                status: r.get(2)?,
                summary: r.get(3)?,
                rationale: r.get(4)?,
                proposed_by: r.get(5)?,
                ts_unix: parse_iso_unix(&created_at),
                created_at,
            })
        }) {
            facts.decisions = rows.flatten().collect();
        }
    }

    // All escalations (open + resolved)
    if let Ok(mut stmt) = conn.prepare(
        "SELECT id, COALESCE(title,''), COALESCE(summary,''), COALESCE(priority,'normal'),
                COALESCE(status,''), COALESCE(escalated_by,''), resolution, COALESCE(created_at,'')
         FROM escalations
         WHERE workspace_id = ?1
         ORDER BY created_at ASC",
    ) {
        if let Ok(rows) = stmt.query_map(params![workspace_id], |r| {
            let created_at: String = r.get(7)?;
            Ok(DbEscalation {
                id: r.get(0)?,
                title: r.get(1)?,
                summary: r.get(2)?,
                priority: r.get(3)?,
                status: r.get(4)?,
                escalated_by: r.get(5)?,
                resolution: r.get(6)?,
                ts_unix: parse_iso_unix(&created_at),
                created_at,
            })
        }) {
            facts.escalations = rows.flatten().collect();
        }
    }

    facts.findings_count = conn
        .query_row(
            "SELECT COUNT(*) FROM findings WHERE workspace_id = ?1",
            params![workspace_id],
            |r| r.get::<_, i64>(0),
        )
        .unwrap_or(0) as usize;
    facts.evidence_count = conn
        .query_row(
            "SELECT COUNT(*) FROM evidence_snippets WHERE workspace_id = ?1",
            params![workspace_id],
            |r| r.get::<_, i64>(0),
        )
        .unwrap_or(0) as usize;

    facts
}

pub fn load_git_facts(ws: &Path, db: &DbFacts) -> GitFacts {
    let mut gf = GitFacts::default();
    if !ws.exists() {
        return gf;
    }
    if run_git(ws, &["rev-parse", "--git-dir"]).is_none() {
        return gf;
    }
    gf.available = true;
    gf.head_sha = run_git(ws, &["rev-parse", "HEAD"]).map(|s| s.trim().to_string());
    gf.head_branch = run_git(ws, &["symbolic-ref", "--short", "HEAD"]).map(|s| s.trim().to_string());

    // Local branches sorted by most recent commit
    if let Some(raw) = run_git(
        ws,
        &[
            "for-each-ref",
            "--sort=-committerdate",
            "--format=%(refname:short)\x1f%(objectname)\x1f%(committerdate:unix)\x1f%(subject)",
            "refs/heads",
        ],
    ) {
        for line in raw.lines() {
            let mut it = line.split('\x1f');
            let Some(name) = it.next() else { continue };
            let Some(sha) = it.next() else { continue };
            let ts = it.next().and_then(|s| s.parse::<i64>().ok()).unwrap_or(0);
            let subject = it.next().unwrap_or("").to_string();
            gf.branches.push(GitBranchRef {
                name: name.to_string(),
                sha: sha.to_string(),
                ts_unix: ts,
                subject,
            });
        }
    }

    // Default branch (`main`, else `master`, else current branch)
    let def_branch = gf
        .branches
        .iter()
        .find(|b| b.name == "main")
        .or_else(|| gf.branches.iter().find(|b| b.name == "master"))
        .or_else(|| {
            gf.head_branch
                .as_deref()
                .and_then(|hb| gf.branches.iter().find(|b| b.name == hb))
        })
        .or_else(|| gf.branches.first());
    if let Some(db_ref) = def_branch {
        gf.default_branch = Some(db_ref.name.clone());
        gf.default_tip = Some(db_ref.sha.clone());
    }

    // Load ALL Git tags (with peeled target commit SHAs) so release milestones appear on the full timeline!
    if let Some(raw) = run_git(
        ws,
        &[
            "for-each-ref",
            "--sort=creatordate",
            "--format=%(refname:short)\x1f%(*objectname)\x1f%(objectname)\x1f%(creatordate:unix)\x1f%(subject)",
            "refs/tags",
        ],
    ) {
        for line in raw.lines() {
            let mut it = line.split('\x1f');
            let Some(name) = it.next() else { continue };
            let peeled = it.next().unwrap_or("").trim();
            let obj = it.next().unwrap_or("").trim();
            let sha = if !peeled.is_empty() { peeled } else { obj };
            if sha.is_empty() {
                continue;
            }
            let ts = it.next().and_then(|s| s.parse::<i64>().ok()).unwrap_or(0);
            let subject = it.next().unwrap_or("").to_string();
            let is_archive = name.starts_with("archive/");
            gf.tags.push(GitTagRef {
                name: name.to_string(),
                sha: sha.to_string(),
                ts_unix: ts,
                subject,
                is_archive,
            });
        }
    }

    // 1) Load the ENTIRE first-parent history of the default branch from repo creation (root commit) to tip!
    // Fast (~20ms even on 1,000+ commit repos) and guarantees the Macro timeline always spans Day 1 -> NOW.
    if let Some(ref main_ref) = gf.default_branch.clone().or_else(|| gf.head_sha.clone()) {
        if let Some(raw) = run_git(
            ws,
            &[
                "log",
                "--first-parent",
                "--max-count=5000",
                "--format=%H\x1f%h\x1f%P\x1f%ct\x1f%an\x1f%s\x1f%D",
                main_ref.as_str(),
            ],
        ) {
            let mut shas = parse_git_log_lines(&raw, &mut gf);
            shas.reverse(); // oldest (root commit) -> newest (tip)
            gf.mainline_shas = shas;
        }
    }

    // 2) Smart active-ref scoping for active branches, Sift worktrees, and recent merge second-parents:
    // ONLY seed with HEAD, Sift-referenced branches, and recently active branches (within 36h),
    // so 60+ stale historical branches never clutter the active area.
    let newest_ts = gf.branches.first().map(|b| b.ts_unix).unwrap_or(0);
    let mut seed_refs: Vec<String> = Vec::new();
    let mut seen_refs: HashSet<String> = HashSet::new();
    let mut push_seed = |r: String| {
        if !r.is_empty() && seen_refs.insert(r.clone()) {
            seed_refs.push(r);
        }
    };

    if let Some(ref b) = gf.default_branch {
        push_seed(b.clone());
    }
    if let Some(ref h) = gf.head_branch {
        push_seed(h.clone());
    } else if let Some(ref hs) = gf.head_sha {
        push_seed(hs.clone());
    }
    let existing_branch_names: HashSet<&str> = gf.branches.iter().map(|b| b.name.as_str()).collect();
    for ho in &db.handoffs {
        if let Some(ref br) = ho.git_branch {
            if existing_branch_names.contains(br.as_str()) {
                push_seed(br.clone());
            }
        }
    }
    for job in &db.jobs {
        if let Some(ref br) = job.worktree_branch {
            if existing_branch_names.contains(br.as_str()) {
                push_seed(br.clone());
            }
        }
    }
    drop(push_seed);
    for br in &gf.branches {
        if seed_refs.len() >= 5 {
            break;
        }
        if newest_ts - br.ts_unix <= 36 * 3600 && seen_refs.insert(br.name.clone()) {
            seed_refs.push(br.name.clone());
        }
    }

    if !seed_refs.is_empty() {
        let mut args: Vec<&str> = vec![
            "log",
            "--max-count=240",
            "--topo-order",
            "--format=%H\x1f%h\x1f%P\x1f%ct\x1f%an\x1f%s\x1f%D",
        ];
        for r in &seed_refs {
            args.push(r.as_str());
        }
        if let Some(raw) = run_git(ws, &args) {
            parse_git_log_lines(&raw, &mut gf);
        }
    }

    // For preserved dirty worktrees whose DB diff_patch is empty, read live `git diff` safely (capped at 120 lines)!
    for job in &db.jobs {
        if job.job_type != "workspace_edit" {
            continue;
        }
        if job.diff_patch.as_deref().map(|s| !s.trim().is_empty()).unwrap_or(false) {
            continue;
        }
        let Some(ref wt_str) = job.worktree_path else { continue };
        let wt_path = Path::new(wt_str);
        if !wt_path.is_dir() {
            continue;
        }
        let status_summary = run_git(wt_path, &["status", "--short"]).unwrap_or_default();
        if let Some(diff_out) = run_git(wt_path, &["diff", "--unified=3"]) {
            if !diff_out.trim().is_empty() {
                let first_file = diff_out
                    .lines()
                    .find_map(|l| l.strip_prefix("+++ b/"))
                    .unwrap_or("worktree changes")
                    .to_string();
                let clipped: String = diff_out.lines().take(90).collect::<Vec<_>>().join("\n");
                gf.worktree_diffs.insert(job.id.clone(), (first_file, clipped));
                continue;
            }
        }
        if !status_summary.trim().is_empty() {
            gf.worktree_diffs
                .insert(job.id.clone(), ("worktree status".into(), status_summary));
        }
    }

    gf
}

/// Walk first-parent chain starting at `tip`, returning commits in oldest-to-newest order.
fn walk_first_parent<'a>(
    commits: &'a HashMap<String, GitCommit>,
    tip: &str,
    stop_set: &HashSet<String>,
    max_len: usize,
) -> Vec<&'a GitCommit> {
    let mut rev = Vec::new();
    let mut cur = Some(tip.to_string());
    let mut visited = HashSet::new();
    while let Some(sha) = cur {
        if rev.len() >= max_len || !visited.insert(sha.clone()) {
            break;
        }
        if stop_set.contains(&sha) && !rev.is_empty() {
            break;
        }
        let Some(c) = commits.get(&sha) else { break };
        rev.push(c);
        cur = c.parents.first().cloned();
    }
    rev.reverse();
    rev
}

/// Find the common ancestor (merge-base) of `a` and `b` within our in-memory commit map.
fn find_merge_base(commits: &HashMap<String, GitCommit>, a: &str, b: &str) -> Option<String> {
    let mut anc_a = HashSet::new();
    let mut stack = vec![a.to_string()];
    while let Some(sha) = stack.pop() {
        if !anc_a.insert(sha.clone()) {
            continue;
        }
        if let Some(c) = commits.get(&sha) {
            for p in &c.parents {
                stack.push(p.clone());
            }
        }
    }
    let mut queue = std::collections::VecDeque::new();
    let mut seen_b = HashSet::new();
    queue.push_back(b.to_string());
    while let Some(sha) = queue.pop_front() {
        if !seen_b.insert(sha.clone()) {
            continue;
        }
        if anc_a.contains(&sha) {
            return Some(sha);
        }
        if let Some(c) = commits.get(&sha) {
            for p in &c.parents {
                queue.push_back(p.clone());
            }
        }
    }
    None
}

// ─────────────────────────────────────────────────────────────────────────────
// Stage 2 & 3: General Topology & Layout Builder
// ─────────────────────────────────────────────────────────────────────────────

pub fn build_live_graph(
    paths: &SiftPaths,
    workspace_filter: Option<&str>,
    snapshot: &WatchSnapshot,
) -> ProjectGraph {
    let ws_info = snapshot
        .selected_workspace_id
        .as_deref()
        .and_then(|wid| snapshot.workspaces.iter().find(|w| w.workspace_id == wid))
        .or_else(|| {
            workspace_filter.and_then(|f| {
                snapshot.workspaces.iter().find(|w| {
                    w.workspace_id == f
                        || w.project_name.eq_ignore_ascii_case(f)
                        || w.workspace_path == f
                })
            })
        })
        .or_else(|| snapshot.workspaces.first());

    let (ws_id, project_name, ws_path) = match ws_info {
        Some(w) => (
            w.workspace_id.clone(),
            w.project_name.clone(),
            PathBuf::from(&w.workspace_path),
        ),
        None => (String::new(), "Workspace".into(), PathBuf::from(".")),
    };

    let db = load_db_facts(&paths.db_path, &ws_id);
    let git = load_git_facts(&ws_path, &db);

    build_live_graph_from_facts(project_name, ws_path, snapshot, &db, &git)
}

/// Pure, deterministic projection function (unit-testable with synthetic `DbFacts` + `GitFacts`!).
pub fn build_live_graph_from_facts(
    project_name: String,
    ws_path: PathBuf,
    snapshot: &WatchSnapshot,
    db: &DbFacts,
    git: &GitFacts,
) -> ProjectGraph {
    if !git.available || git.commits.is_empty() {
        return build_db_only_graph(project_name, ws_path, snapshot, db);
    }

    let mut strands: Vec<Strand> = Vec::new();
    let mut stations: Vec<Station> = Vec::new();
    let mut edges: Vec<GraphEdge> = Vec::new();
    let mut consult_arches: Vec<ConsultArchOverlay> = Vec::new();
    let mut folded_runs: Vec<FoldedRunOverlay> = Vec::new();
    let mut handoff_gates: Vec<HandoffGateOverlay> = Vec::new();
    let mut pivot_zones: Vec<PivotZoneOverlay> = Vec::new();
    let mut notes: Vec<VaultNote> = Vec::new();
    let mut settled_strands: Vec<SettledStrand> = Vec::new();

    // Map commit SHA -> handoffs anchored at that SHA
    let mut handoffs_by_sha: HashMap<String, Vec<&DbHandoff>> = HashMap::new();
    for ho in &db.handoffs {
        if let Some(ref raw_sha) = ho.git_commit_sha {
            if let Some(full) = git.resolve_sha(raw_sha) {
                handoffs_by_sha.entry(full).or_default().push(ho);
            }
        }
    }

    // Detect consecutive OS / machine transitions across chronological handoffs!
    struct OsTransition {
        from_machine: String,
        to_machine: String,
        at_sha: Option<String>,
        handoff_id: String,
        count_before: usize,
        count_after: usize,
    }
    let mut os_transition: Option<OsTransition> = None;
    for i in 1..db.handoffs.len() {
        let prev_m = pretty_machine(&db.handoffs[i - 1].source_os, &db.handoffs[i - 1].machine_label);
        let cur_m = pretty_machine(&db.handoffs[i].source_os, &db.handoffs[i].machine_label);
        if prev_m != cur_m {
            let at_sha = db.handoffs[i]
                .git_commit_sha
                .as_deref()
                .and_then(|s| git.resolve_sha(s))
                .or_else(|| {
                    db.handoffs[i - 1]
                        .git_commit_sha
                        .as_deref()
                        .and_then(|s| git.resolve_sha(s))
                });
            os_transition = Some(OsTransition {
                from_machine: prev_m,
                to_machine: cur_m,
                at_sha,
                handoff_id: db.handoffs[i].id.clone(),
                count_before: i,
                count_after: db.handoffs.len() - i,
            });
        }
    }

    // 1. Identify FULL Trunk spine from repository creation (Root Commit) to latest tip!
    let default_branch_name = git
        .default_branch
        .clone()
        .unwrap_or_else(|| "main".to_string());
    let trunk_tip = git
        .default_tip
        .clone()
        .or_else(|| git.head_sha.clone())
        .unwrap_or_default();

    let trunk_all: Vec<&GitCommit> = if !git.mainline_shas.is_empty() {
        git.mainline_shas
            .iter()
            .filter_map(|sha| git.commits.get(sha))
            .collect()
    } else {
        let empty_stop = HashSet::new();
        walk_first_parent(&git.commits, &trunk_tip, &empty_stop, 5000)
    };
    let trunk_sha_set: HashSet<String> = trunk_all.iter().map(|c| c.sha.clone()).collect();
    let total_trunk_commits = trunk_all.len();
    let total_trunk_merges = trunk_all.iter().filter(|c| c.parents.len() >= 2).count();

    // Map commit SHA -> primary non-archive Git tag (e.g. `v2-plugin-final`, `v0.1.0`)
    let mut primary_tag_by_sha: HashMap<String, &GitTagRef> = HashMap::new();
    for t in &git.tags {
        if !t.is_archive && trunk_sha_set.contains(&t.sha) {
            primary_tag_by_sha.entry(t.sha.clone()).or_insert(t);
        }
    }

    // Find the most recent 2-parent merge on trunk (within last 25 commits) to anchor the active era!
    let recent_merge = trunk_all
        .iter()
        .rev()
        .take(25)
        .find(|c| c.parents.len() >= 2)
        .copied();
    let merge_origin_sha = recent_merge.and_then(|m| {
        if m.parents.len() >= 2 {
            find_merge_base(&git.commits, &m.parents[0], &m.parents[1])
        } else {
            None
        }
    });

    // Determine where the Active Era begins inside the full repo history (`0 .. trunk_all.len()`):
    // - `0` means the whole repo is young enough to flow as one continuous era from Root -> NOW.
    // - `active_idx > 0` splits Macro cleanly into Historical Eras (`0..active_idx`) + Active Era (`active_idx..tip`)!
    let active_idx: usize = if let Some(ref mb) = merge_origin_sha {
        trunk_all
            .iter()
            .position(|c| &c.sha == mb)
            .filter(|&idx| idx >= 6)
            .unwrap_or(0)
    } else if let Some(idx) = trunk_all
        .iter()
        .position(|c| handoffs_by_sha.contains_key(&c.sha))
        .filter(|&idx| idx >= 8)
    {
        idx.saturating_sub(1)
    } else if trunk_all.len() > 60 {
        trunk_all.len().saturating_sub(14)
    } else {
        0
    };
    let trunk_slice: Vec<&GitCommit> = trunk_all.clone();

    // 2. Discover Active Unmerged Feature Branches (ahead of trunk, not sift/* worktrees)
    let mut active_branches: Vec<(&GitBranchRef, Vec<&GitCommit>, String)> = Vec::new();
    let mut worktree_branch_names: HashSet<String> = db
        .jobs
        .iter()
        .filter_map(|j| j.worktree_branch.clone())
        .collect();
    for br in &git.branches {
        if br.name.starts_with("sift/") {
            worktree_branch_names.insert(br.name.clone());
        }
    }

    // Score candidate branches: HEAD branch first, then branches referenced by open handoffs, then newest ahead of trunk
    let open_handoff_branches: HashSet<&str> = db
        .handoffs
        .iter()
        .filter(|h| h.status == "open")
        .filter_map(|h| h.git_branch.as_deref())
        .collect();

    let mut branch_candidates: Vec<&GitBranchRef> = git
        .branches
        .iter()
        .filter(|b| {
            b.name != default_branch_name
                && !worktree_branch_names.contains(&b.name)
                && !trunk_sha_set.contains(&b.sha)
        })
        .collect();
    branch_candidates.sort_by(|a, b| {
        let score = |x: &GitBranchRef| -> (u8, u8, i64) {
            let is_open_ho = if open_handoff_branches.contains(x.name.as_str()) { 1 } else { 0 };
            let is_head = if git.head_branch.as_deref() == Some(x.name.as_str()) { 1 } else { 0 };
            (is_open_ho, is_head, x.ts_unix)
        };
        score(b).cmp(&score(a))
    });

    for br in branch_candidates {
        if active_branches.len() >= 2 {
            break;
        }
        let chain = walk_first_parent(&git.commits, &br.sha, &trunk_sha_set, 40);
        if chain.is_empty() {
            continue;
        }
        let fork_sha = chain
            .first()
            .and_then(|first| first.parents.first())
            .filter(|p| trunk_sha_set.contains(*p))
            .cloned()
            .or_else(|| {
                find_merge_base(&git.commits, &br.sha, &trunk_tip)
                    .filter(|mb| trunk_sha_set.contains(mb))
            });
        if let Some(fsha) = fork_sha {
            active_branches.push((br, chain, fsha));
        }
    }

    // 3. Discover Merged Side-Branch (1 level deep from `recent_merge`)
    struct MergedBranch {
        fork_sha: String,
        merge_sha: String,
        commits: Vec<GitCommit>,
    }
    let merged_side_branch: Option<MergedBranch> = recent_merge.and_then(|m| {
        let p2 = m.parents.get(1)?;
        let mb = merge_origin_sha.as_ref()?;
        let mut stop = trunk_sha_set.clone();
        stop.insert(mb.clone());
        let side = walk_first_parent(&git.commits, p2, &stop, 12);
        if side.is_empty() {
            None
        } else {
            Some(MergedBranch {
                fork_sha: mb.clone(),
                merge_sha: m.sha.clone(),
                commits: side.into_iter().cloned().collect(),
            })
        }
    });

    // 4. Discover Sift Worktree Branches (`workspace_edit` jobs, preferring awaiting-merge & failed_preserved)
    let mut worktree_jobs: Vec<&DbJob> = db
        .jobs
        .iter()
        .filter(|j| j.job_type == "workspace_edit")
        .collect();
    // Most recent / needs-attention first
    worktree_jobs.sort_by(|a, b| {
        let prio = |j: &DbJob| -> (u8, i64) {
            let needs = match j.worktree_status.as_deref() {
                Some("awaiting_merge") | Some("ready_for_review") => 3,
                Some("failed_preserved") => 2,
                _ if j.status == "failed" || j.status == "running" => 2,
                _ => 1,
            };
            (needs, j.ts_unix)
        };
        prio(b).cmp(&prio(a))
    });
    worktree_jobs.truncate(2); // Keep map crisp (max 2 worktree spurs directly on canvas)

    // 5. Open Escalations (any open escalation becomes a highlighted attention marker!)
    let open_escalations: Vec<&DbEscalation> = db
        .escalations
        .iter()
        .filter(|e| e.status == "open")
        .collect();

    // ─────────────────────────────────────────────────────────────────────────
    // Assign Clean Non-Overlapping Full-Lifespan Horizontal Coordinates (`u`) & Strands!
    // Spans the ENTIRE repository history from Root Commit (Day 1) -> NOW!
    // ─────────────────────────────────────────────────────────────────────────
    let has_post_trunk_work = !active_branches.is_empty() || !worktree_jobs.is_empty();
    let trunk_u_start = 48.0_f32;
    let trunk_u_end = if has_post_trunk_work { 600.0_f32 } else { 902.0_f32 };
    let active_u_start = if active_idx > 0 {
        if has_post_trunk_work { 344.0_f32 } else { 470.0_f32 }
    } else {
        trunk_u_start
    };

    // Pick crisp, meaningful milestones spanning Root Commit -> Historical Epochs -> Active Era -> Tip:
    let mut keep_trunk_shas: HashSet<String> = HashSet::new();
    // Always keep Repo Root Commit (Day 1!) and Trunk Tip!
    if let Some(root) = trunk_slice.first() {
        keep_trunk_shas.insert(root.sha.clone());
    }
    if let Some(last) = trunk_slice.last() {
        keep_trunk_shas.insert(last.sha.clone());
    }
    if active_idx > 0 {
        if let Some(act) = trunk_slice.get(active_idx) {
            keep_trunk_shas.insert(act.sha.clone());
        }
        // Historical landmark 1: earliest non-archive release tag in `1..active_idx` (e.g. `v2-plugin-final`)
        let mut hist_tag_idx: Option<usize> = None;
        for (i, c) in trunk_slice.iter().enumerate().take(active_idx).skip(1) {
            if primary_tag_by_sha.contains_key(&c.sha) {
                keep_trunk_shas.insert(c.sha.clone());
                hist_tag_idx = Some(i);
                break;
            }
        }
        // Historical landmark 2: best descriptive major merge in the mid-history stretch
        let mid_lo = hist_tag_idx.map(|ti| ti + 5).unwrap_or(active_idx / 4);
        let mid_hi = (active_idx * 4) / 5;
        if mid_hi > mid_lo + 4 {
            let target_mid = (mid_lo + mid_hi) / 2;
            let best_hist_merge = trunk_slice[mid_lo..mid_hi]
                .iter()
                .enumerate()
                .filter(|(_, c)| {
                    c.parents.len() >= 2
                        && !c.subject.starts_with("Merge commit ")
                        && !c.subject.starts_with("Merge remote-tracking")
                })
                .min_by_key(|(offset, _)| (mid_lo + *offset).abs_diff(target_mid))
                .map(|(_, c)| c.sha.clone());
            if let Some(hm) = best_hist_merge {
                keep_trunk_shas.insert(hm);
            }
        }
    } else {
        // Young repo (`active_idx == 0`): keep up to 1 release tag (e.g. `v0.1.0`) or 1 midpoint commit!
        let mut kept_tag = false;
        for c in trunk_slice.iter().skip(1).take(trunk_slice.len().saturating_sub(2)) {
            if primary_tag_by_sha.contains_key(&c.sha) {
                keep_trunk_shas.insert(c.sha.clone());
                kept_tag = true;
                break;
            }
        }
        if !kept_tag && trunk_slice.len() >= 6 {
            let mid = trunk_slice.len() / 2;
            keep_trunk_shas.insert(trunk_slice[mid].sha.clone());
        }
    }
    if let Some(m) = recent_merge {
        keep_trunk_shas.insert(m.sha.clone());
    }
    if let Some(ref tr) = os_transition {
        if let Some(ref s) = tr.at_sha {
            if trunk_sha_set.contains(s) {
                keep_trunk_shas.insert(s.clone());
            }
        }
    }
    for (_, _, fsha) in &active_branches {
        keep_trunk_shas.insert(fsha.clone());
    }
    for wj in &worktree_jobs {
        if let Some(ref bsha) = wj.base_sha {
            if let Some(full) = git.resolve_sha(bsha) {
                if trunk_sha_set.contains(&full) {
                    keep_trunk_shas.insert(full);
                }
            }
        }
    }

    // Build Trunk strand (will be placed at lane 1 if active branch exists, else lane 0)
    let has_active_branch = !active_branches.is_empty();
    let trunk_lane = if has_active_branch { 1usize } else { 0usize };
    let trunk_strand_id = format!("trunk:{}", default_branch_name);

    let trunk_milestones: Vec<(usize, &GitCommit)> = trunk_slice
        .iter()
        .enumerate()
        .filter(|(_, c)| keep_trunk_shas.contains(&c.sha))
        .map(|(i, c)| (i, *c))
        .collect();

    // Piecewise horizontal spacing:
    // - Historical milestones (`tidx <= active_idx`) spread cleanly across `[trunk_u_start .. active_u_start]`
    // - Active-era milestones (`tidx >= active_idx`) spread cleanly across `[active_u_start .. trunk_u_end]`
    let hist_count = trunk_milestones.iter().filter(|(ti, _)| *ti <= active_idx).count();
    let active_milestone_count = trunk_milestones.iter().filter(|(ti, _)| *ti >= active_idx).count();
    let mut hist_seen = 0usize;
    let mut act_seen = 0usize;

    let mut station_id_by_sha: HashMap<String, String> = HashMap::new();
    let mut station_u_by_id: HashMap<String, f32> = HashMap::new();
    let mut prev_trunk_st_id: Option<String> = None;
    let mut prev_trunk_idx: usize = 0;

    let milestone_count = trunk_milestones.len().max(1);
    for (mi, (tidx, commit)) in trunk_milestones.iter().enumerate() {
        let u = if active_idx == 0 {
            let frac = if milestone_count == 1 {
                0.0
            } else {
                mi as f32 / (milestone_count - 1) as f32
            };
            trunk_u_start + (trunk_u_end - trunk_u_start) * frac
        } else if *tidx < active_idx {
            let denom = hist_count.saturating_sub(1).max(1) as f32;
            let val = trunk_u_start + (active_u_start - trunk_u_start) * (hist_seen as f32 / denom);
            hist_seen += 1;
            val
        } else if *tidx == active_idx {
            act_seen += 1;
            active_u_start
        } else {
            let denom = active_milestone_count.saturating_sub(1).max(1) as f32;
            let val = active_u_start + (trunk_u_end - active_u_start) * (act_seen as f32 / denom);
            act_seen += 1;
            val
        };

        let is_merge = commit.parents.len() >= 2;
        let is_first = mi == 0;
        let is_last = mi + 1 == milestone_count;
        let is_active_boundary = active_idx > 0 && *tidx == active_idx;
        let tag_ref = primary_tag_by_sha.get(&commit.sha).copied();
        let is_os_gate = os_transition
            .as_ref()
            .and_then(|t| t.at_sha.as_deref())
            == Some(commit.sha.as_str());

        let st_id = format!("c:{}", commit.short_sha);
        let note_id = format!("commit-{}", commit.short_sha);
        let kind = if is_first {
            StationKind::Shaping
        } else if tag_ref.is_some() {
            StationKind::PlanPivot
        } else if is_merge {
            StationKind::Merge
        } else if is_os_gate {
            StationKind::Handoff
        } else if is_last && !has_post_trunk_work {
            StationKind::LiveHead
        } else {
            StationKind::Commit
        };

        let date_str = fmt_short_date(commit.ts_unix);
        let label = if is_first {
            format!("Init · {}", commit.short_sha)
        } else if let Some(t) = tag_ref {
            format!("Tag {}", t.name)
        } else if is_merge && !is_last {
            // Concise readable feature/stage merge label
            let clean = commit
                .subject
                .trim_start_matches("Merge branch '")
                .trim_start_matches("Merge feat/")
                .trim_start_matches("Merge ")
                .split(':')
                .next()
                .unwrap_or(&commit.short_sha)
                .trim_end_matches('\'');
            trunc_ellipsis(clean, 22)
        } else if is_merge {
            format!("Merge {}", commit.short_sha)
        } else if is_active_boundary {
            if !db.handoffs.is_empty() || !db.tasks.is_empty() || !db.jobs.is_empty() {
                format!("Sift · {}", commit.short_sha)
            } else {
                format!("Era · {}", commit.short_sha)
            }
        } else if is_last {
            format!("{} · {}", default_branch_name, commit.short_sha)
        } else {
            commit.short_sha.clone()
        };
        let short_label = if let Some(t) = tag_ref {
            t.name.clone()
        } else {
            commit.short_sha.clone()
        };
        let sublabel = if is_first {
            if date_str.is_empty() {
                trunc_ellipsis(&commit.subject, 26)
            } else {
                format!("{date_str} · repo created")
            }
        } else if let Some(t) = tag_ref {
            if date_str.is_empty() {
                trunc_ellipsis(&t.subject, 26)
            } else {
                format!("{date_str} · {}", commit.short_sha)
            }
        } else if is_merge && is_last {
            format!("{} parents · {}", commit.parents.len(), date_str)
        } else if !date_str.is_empty() {
            format!("{date_str} · {}", commit.short_sha)
        } else {
            trunc_ellipsis(&commit.subject, 28)
        };
        let priority = if is_merge && is_last {
            95
        } else if is_first {
            92
        } else if tag_ref.is_some() {
            90
        } else if is_os_gate {
            90
        } else if is_last {
            88
        } else if is_merge || is_active_boundary {
            84
        } else {
            64
        };

        let ho_list = handoffs_by_sha.get(&commit.sha);
        let actor = ho_list
            .and_then(|v| v.first())
            .map(|h| actor_from_str(&h.created_by))
            .unwrap_or(ActorKey::Antigravity);

        stations.push(Station {
            id: st_id.clone(),
            strand_id: trunk_strand_id.clone(),
            stage_id: if active_idx > 0 && *tidx < active_idx {
                "stage0".into()
            } else if u < 560.0 {
                "stage1".into()
            } else if u < 640.0 {
                "stage2".into()
            } else {
                "stage3".into()
            },
            u,
            kind,
            label: label.clone(),
            short_label,
            sublabel: sublabel.clone(),
            priority,
            sha: Some(commit.short_sha.clone()),
            actor,
            provenance: ProvenanceTier::Recorded,
            citation: format!(
                "Recorded · {} {} · {}",
                date_str,
                commit.short_sha,
                trunc_ellipsis(&commit.subject, 48)
            ),
            note_id: note_id.clone(),
            macro_terrace: 0,
            is_new_delta: is_last && !has_post_trunk_work,
        });
        station_id_by_sha.insert(commit.sha.clone(), st_id.clone());
        station_u_by_id.insert(st_id.clone(), u);

        // Connect edge from previous trunk milestone + fold intermediate commits (with merge counts for historical epochs!)
        let mut epoch_summary_md = String::new();
        if let Some(ref prev_id) = prev_trunk_st_id {
            edges.push(GraphEdge {
                from_station_id: prev_id.clone(),
                to_station_id: st_id.clone(),
                kind: EdgeKind::Along,
                strand_id: trunk_strand_id.clone(),
                provenance: ProvenanceTier::Recorded,
            });
            let skipped = tidx.saturating_sub(prev_trunk_idx + 1);
            if skipped >= 2 {
                let span_commits = &trunk_slice[prev_trunk_idx + 1..*tidx];
                let span_merges = span_commits.iter().filter(|fc| fc.parents.len() >= 2).count();
                let folded_commits: Vec<FoldedCommit> = span_commits
                    .iter()
                    .rev()
                    .take(10)
                    .map(|fc| FoldedCommit {
                        sha: fc.short_sha.clone(),
                        summary: trunc_ellipsis(&fc.subject, 52),
                        is_worktree_edit: false,
                    })
                    .collect();
                let run_label = if active_idx > 0 && *tidx <= active_idx {
                    if span_merges > 0 {
                        format!("{skipped}c · {span_merges}m")
                    } else {
                        format!("{skipped} commits")
                    }
                } else if let Some(ref tr) = os_transition {
                    format!("{skipped} commits · {}", tr.from_machine)
                } else {
                    format!("{skipped} commits")
                };
                folded_runs.push(FoldedRunOverlay {
                    id: format!("run:{prev_id}:{st_id}"),
                    strand_id: trunk_strand_id.clone(),
                    from_station_id: prev_id.clone(),
                    to_station_id: st_id.clone(),
                    count: skipped,
                    label: run_label,
                    commits: folded_commits,
                    note_id: note_id.clone(),
                });

                // Enrich the Vault note with the real commits & merges folded into this epoch!
                epoch_summary_md.push_str(&format!(
                    "## Preceding Epoch ({skipped} commits, {span_merges} merges)\n\n"
                ));
                let notable: Vec<&GitCommit> = span_commits
                    .iter()
                    .copied()
                    .filter(|fc| fc.parents.len() >= 2 && !fc.subject.starts_with("Merge commit "))
                    .take(12)
                    .collect();
                if !notable.is_empty() {
                    for mc in notable {
                        epoch_summary_md.push_str(&format!(
                            "- `{}` ({}) — {}\n",
                            mc.short_sha,
                            fmt_short_date(mc.ts_unix),
                            mc.subject
                        ));
                    }
                } else {
                    for fc in span_commits.iter().rev().take(8) {
                        epoch_summary_md.push_str(&format!(
                            "- `{}` ({}) — {}\n",
                            fc.short_sha,
                            fmt_short_date(fc.ts_unix),
                            fc.subject
                        ));
                    }
                }
                epoch_summary_md.push('\n');
            }
        }

        // Build rich Obsidian Vault note for this milestone commit!
        let mut md = format!(
            "## {} `{}` ({})\n\n{}\n\n",
            if is_first { "Repository Created" } else if tag_ref.is_some() { "Release Tag" } else { "Commit" },
            commit.short_sha,
            date_str,
            commit.subject
        );
        if let Some(t) = tag_ref {
            md.push_str(&format!("**Tag `{}`:** {}\n\n", t.name, t.subject));
        }
        if is_merge {
            md.push_str(&format!(
                "### Merge Parents\n\nMerges {} parent commits into `{}`.\n\n",
                commit.parents.len(),
                default_branch_name
            ));
        }
        if !epoch_summary_md.is_empty() {
            md.push_str(&epoch_summary_md);
        }
        if let Some(hos) = ho_list {
            md.push_str("## Recorded Handoffs at this Commit\n\n");
            for h in hos {
                let mach = pretty_machine(&h.source_os, &h.machine_label);
                md.push_str(&format!(
                    "- **{}** (`{}` · {}): {}\n",
                    h.title,
                    mach,
                    short_ts(&h.created_at),
                    trunc_ellipsis(&h.summary, 180)
                ));
                for step in h.next_steps.iter().take(3) {
                    md.push_str(&format!("  - [ ] {}\n", step));
                }
            }
            md.push('\n');
        }
        if let Some(ref prev_id) = prev_trunk_st_id {
            if let Some(prev_sha) = prev_id.strip_prefix("c:") {
                md.push_str(&format!("Previous milestone: [[commit-{prev_sha}]]\n"));
            }
        }

        notes.push(VaultNote {
            id: note_id.clone(),
            slug: format!("Commit-{}.md", commit.short_sha),
            title: if is_first {
                format!("Init {} · {}", commit.short_sha, date_str)
            } else if let Some(t) = tag_ref {
                format!("Tag {} · {}", t.name, date_str)
            } else if is_merge {
                format!("Merge {} · {}", commit.short_sha, trunc_ellipsis(&commit.subject, 36))
            } else {
                format!("{} · {}", commit.short_sha, trunc_ellipsis(&commit.subject, 40))
            },
            short_graph_label: if is_first {
                format!("Init {}", commit.short_sha)
            } else if let Some(t) = tag_ref {
                t.name.clone()
            } else if is_merge {
                format!("Merge {}", commit.short_sha)
            } else {
                commit.short_sha.clone()
            },
            kind: if is_os_gate {
                NoteKind::Handoff
            } else if tag_ref.is_some() || is_first {
                NoteKind::Plan
            } else {
                NoteKind::Evidence
            },
            status: if is_first {
                "repo root".into()
            } else if tag_ref.is_some() {
                "release tag".into()
            } else if is_merge {
                "merged clasp".into()
            } else {
                "recorded commit".into()
            },
            status_tone: Tone::Ok,
            owner_label: commit.author.clone(),
            actors: vec![actor],
            plan_rev: default_branch_name.clone(),
            strand_id: trunk_strand_id.clone(),
            station_id: st_id.clone(),
            breadcrumb: vec![project_name.clone(), default_branch_name.clone(), format!("{}.md", commit.short_sha)],
            properties: vec![
                ("sha".into(), commit.short_sha.clone()),
                ("date".into(), date_str),
                ("branch".into(), default_branch_name.clone()),
                ("author".into(), commit.author.clone()),
                ("parents".into(), commit.parents.len().to_string()),
            ],
            callout_title: if is_first {
                Some(format!("Repository Inception · {}", commit.short_sha))
            } else if let Some(t) = tag_ref {
                Some(format!("Git Tag · {}", t.name))
            } else if is_merge {
                Some(format!("Two-Parent Merge Clasp · {}", commit.short_sha))
            } else if is_os_gate {
                os_transition.as_ref().map(|t| format!("OS Handoff · {} → {}", t.from_machine, t.to_machine))
            } else {
                None
            },
            callout_body: if is_first || tag_ref.is_some() || is_merge || is_os_gate {
                Some(commit.subject.clone())
            } else {
                None
            },
            callout_tone: if is_os_gate || tag_ref.is_some() { Tone::Info } else { Tone::Ok },
            readiness: None,
            markdown: md,
            diff_header: None,
            diff_stats: None,
            diff_lines: vec![],
            math_title: None,
            math_expr: None,
            math_caption: None,
            latency_bar: None,
            voices: vec![],
            compare_sections: vec![],
            proof_tiers: vec!["Git DAG".into(), "DB SHA".into()],
            cli_command: format!("git -C {} show --stat {}", ws_path.display(), commit.short_sha),
            disk_path: None,
            disk_fingerprint: None,
            is_writable_repo_doc: false,
            is_ghost: false,
            is_virtual_compare: false,
        });

        prev_trunk_st_id = Some(st_id);
        prev_trunk_idx = *tidx;
    }

    let trunk_primary_note = trunk_milestones
        .last()
        .map(|(_, c)| format!("commit-{}", c.short_sha))
        .unwrap_or_else(|| "overview".into());

    strands.push(Strand {
        id: trunk_strand_id.clone(),
        title: format!("{} · Mainline", default_branch_name),
        subtitle: format!(
            "{} commits · tip {}",
            trunk_slice.len(),
            trunk_slice.last().map(|c| c.short_sha.as_str()).unwrap_or("HEAD")
        ),
        kind: StrandKind::Trunk,
        owner: ActorKey::Antigravity,
        status: if has_post_trunk_work { StrandStatus::Merged } else { StrandStatus::Active },
        lane: trunk_lane,
        macro_row: 0,
        birth_u: trunk_u_start,
        death_u: trunk_u_end,
        primary_note_id: trunk_primary_note.clone(),
    });

    // Attach real OS Handoff Gate overlay if detected!
    let mut handoff_gate_u = 702.0_f32;
    if let Some(ref tr) = os_transition {
        let gate_st_id = tr
            .at_sha
            .as_ref()
            .and_then(|s| station_id_by_sha.get(s))
            .cloned()
            .or_else(|| trunk_milestones.last().map(|(_, c)| format!("c:{}", c.short_sha)));
        if let Some(gid) = gate_st_id {
            if let Some(&gu) = station_u_by_id.get(&gid) {
                handoff_gate_u = gu;
            }
            let note_id = format!("handoff-{}", tr.handoff_id);
            handoff_gates.push(HandoffGateOverlay {
                id: format!("gate:{}", tr.handoff_id),
                at_station_id: gid.clone(),
                from_machine: tr.from_machine.clone(),
                to_machine: tr.to_machine.clone(),
                label: format!("{} → {}", tr.from_machine, tr.to_machine),
                handoff_count: db.handoffs.len(),
                note_id: note_id.clone(),
            });

            // Build dedicated Handoff Transition Note!
            let mut hmd = format!(
                "## Cross-OS Transition: {} → {}\n\nRecorded {} handoffs on {} followed by {} handoffs on {}.\n\n",
                tr.from_machine, tr.to_machine, tr.count_before, tr.from_machine, tr.count_after, tr.to_machine
            );
            hmd.push_str("## Recent Handoff Chain\n\n");
            for h in db.handoffs.iter().rev().take(6) {
                let m = pretty_machine(&h.source_os, &h.machine_label);
                let sha_s = h
                    .git_commit_sha
                    .as_deref()
                    .map(|s| s.chars().take(7).collect::<String>())
                    .unwrap_or_else(|| "—".into());
                hmd.push_str(&format!(
                    "- **{}** (`{}` · `{}` · {}) — {}\n",
                    h.title,
                    m,
                    sha_s,
                    h.status,
                    trunc_ellipsis(&h.summary, 140)
                ));
                if let Some(ref nh) = h.needs_human {
                    if !nh.trim().is_empty() {
                        hmd.push_str(&format!("  - **Needs from you:** {}\n", nh.trim()));
                    }
                }
            }
            if let Some(ref at_sha) = tr.at_sha {
                if let Some(c) = git.commits.get(at_sha) {
                    hmd.push_str(&format!("\nAnchored at [[commit-{}]].\n", c.short_sha));
                }
            }
            notes.push(VaultNote {
                id: note_id,
                slug: format!("Handoff-{}-to-{}.md", tr.from_machine.replace(' ', ""), tr.to_machine.replace(' ', "")),
                title: format!("Handoff · {} → {}", tr.from_machine, tr.to_machine),
                short_graph_label: format!("{} → {}", tr.from_machine, tr.to_machine),
                kind: NoteKind::Handoff,
                status: format!("{} handoffs", db.handoffs.len()),
                status_tone: Tone::Info,
                owner_label: format!("{} → {}", tr.from_machine, tr.to_machine),
                actors: vec![ActorKey::Codex, ActorKey::Claude],
                plan_rev: default_branch_name.clone(),
                strand_id: trunk_strand_id.clone(),
                station_id: gid,
                breadcrumb: vec![project_name.clone(), "Handoffs".into(), format!("{} → {}", tr.from_machine, tr.to_machine)],
                properties: vec![
                    ("from".into(), tr.from_machine.clone()),
                    ("to".into(), tr.to_machine.clone()),
                    ("handoffs".into(), db.handoffs.len().to_string()),
                ],
                callout_title: Some(format!("Cross-OS Handoff · {} → {}", tr.from_machine, tr.to_machine)),
                callout_body: Some(format!(
                    "Derived from {} recorded Sift handoffs transitioning from {} to {}.",
                    db.handoffs.len(),
                    tr.from_machine,
                    tr.to_machine
                )),
                callout_tone: Tone::Info,
                readiness: None,
                markdown: hmd,
                diff_header: None,
                diff_stats: None,
                diff_lines: vec![],
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: None,
                voices: vec![],
                compare_sections: vec![],
                proof_tiers: vec!["DB SHA".into(), "Git DAG".into()],
                cli_command: format!("sift status --workspace {}", ws_path.display()),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            });
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 2. Merged Side-Branch (e.g. Planning Record `e559fdd` merging into `9917a64`!)
    // ─────────────────────────────────────────────────────────────────────────
    let mut next_lane = trunk_lane + 1;
    if let Some(mb) = merged_side_branch {
        if let (Some(fork_st_id), Some(merge_st_id)) = (
            station_id_by_sha.get(&mb.fork_sha).cloned(),
            station_id_by_sha.get(&mb.merge_sha).cloned(),
        ) {
            let u_fork = *station_u_by_id.get(&fork_st_id).unwrap_or(&trunk_u_start);
            let u_merge = *station_u_by_id.get(&merge_st_id).unwrap_or(&trunk_u_end);
            let tip_c = mb.commits.last().unwrap();
            let side_strand_id = format!("merged:{}", tip_c.short_sha);
            let side_st_id = format!("c:{}", tip_c.short_sha);
            let side_note_id = format!("commit-{}", tip_c.short_sha);
            let u_mid = u_fork + (u_merge - u_fork) * 0.56;

            let side_lane = next_lane;
            next_lane += 1;

            let side_title = trunc_ellipsis(&tip_c.subject, 38);
            strands.push(Strand {
                id: side_strand_id.clone(),
                title: side_title.clone(),
                subtitle: format!(
                    "Merged into {} · {} commit{}",
                    git.commits.get(&mb.merge_sha).map(|c| c.short_sha.as_str()).unwrap_or("main"),
                    mb.commits.len(),
                    if mb.commits.len() == 1 { "" } else { "s" }
                ),
                kind: StrandKind::Branch,
                owner: ActorKey::Antigravity,
                status: StrandStatus::Merged,
                lane: side_lane,
                macro_row: 1, // Arcs cleanly ABOVE trunk from merge-base into merge clasp!
                birth_u: u_fork,
                death_u: u_merge,
                primary_note_id: side_note_id.clone(),
            });

            stations.push(Station {
                id: side_st_id.clone(),
                strand_id: side_strand_id.clone(),
                stage_id: "stage2".into(),
                u: u_mid,
                kind: StationKind::PlanPivot,
                label: trunc_ellipsis(&tip_c.subject, 24),
                short_label: tip_c.short_sha.clone(),
                sublabel: format!("{} · merged parent", tip_c.short_sha),
                priority: 86,
                sha: Some(tip_c.short_sha.clone()),
                actor: ActorKey::Antigravity,
                provenance: ProvenanceTier::Recorded,
                citation: format!("Recorded · merged branch parent {} · {}", tip_c.short_sha, tip_c.subject),
                note_id: side_note_id.clone(),
                macro_terrace: 1,
                is_new_delta: false,
            });
            station_id_by_sha.insert(tip_c.sha.clone(), side_st_id.clone());
            station_u_by_id.insert(side_st_id.clone(), u_mid);

            edges.push(GraphEdge {
                from_station_id: fork_st_id.clone(),
                to_station_id: side_st_id.clone(),
                kind: EdgeKind::Fork,
                strand_id: side_strand_id.clone(),
                provenance: ProvenanceTier::Recorded,
            });
            edges.push(GraphEdge {
                from_station_id: side_st_id.clone(),
                to_station_id: merge_st_id.clone(),
                kind: EdgeKind::Merge,
                strand_id: side_strand_id.clone(),
                provenance: ProvenanceTier::Recorded,
            });

            // Highlight this merge-pivot region gently!
            pivot_zones.push(PivotZoneOverlay {
                id: format!("pivot:{}", tip_c.short_sha),
                at_station_id: merge_st_id.clone(),
                label: format!("Merge {}", git.commits.get(&mb.merge_sha).map(|c| c.short_sha.as_str()).unwrap_or("")),
                sublabel: trunc_ellipsis(&tip_c.subject, 24),
                note_id: side_note_id.clone(),
            });

            let merge_short = git
                .commits
                .get(&mb.merge_sha)
                .map(|c| c.short_sha.clone())
                .unwrap_or_default();
            let fork_short = git
                .commits
                .get(&mb.fork_sha)
                .map(|c| c.short_sha.clone())
                .unwrap_or_default();
            let mut smd = format!(
                "## Merged Branch Commit `{}`\n\n{}\n\nForked from [[commit-{fork_short}]] and merged into `{}` at [[commit-{merge_short}]].\n\n",
                tip_c.short_sha, tip_c.subject, default_branch_name
            );
            if mb.commits.len() > 1 {
                smd.push_str("### Commits on Branch\n\n");
                for c in &mb.commits {
                    smd.push_str(&format!("- `{}` — {}\n", c.short_sha, c.subject));
                }
            }
            notes.push(VaultNote {
                id: side_note_id,
                slug: format!("Branch-{}.md", tip_c.short_sha),
                title: side_title,
                short_graph_label: tip_c.short_sha.clone(),
                kind: NoteKind::Decision,
                status: format!("merged @ {merge_short}"),
                status_tone: Tone::Ok,
                owner_label: tip_c.author.clone(),
                actors: vec![ActorKey::Antigravity],
                plan_rev: format!("merged → {default_branch_name}"),
                strand_id: side_strand_id,
                station_id: side_st_id,
                breadcrumb: vec![project_name.clone(), "Merged Branch".into(), format!("{}.md", tip_c.short_sha)],
                properties: vec![
                    ("sha".into(), tip_c.short_sha.clone()),
                    ("forked_from".into(), fork_short),
                    ("merged_into".into(), merge_short),
                ],
                callout_title: Some("Merged Branch Stream".into()),
                callout_body: Some(tip_c.subject.clone()),
                callout_tone: Tone::Ok,
                readiness: None,
                markdown: smd,
                diff_header: None,
                diff_stats: None,
                diff_lines: vec![],
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: None,
                voices: vec![],
                compare_sections: vec![],
                proof_tiers: vec!["Git DAG".into()],
                cli_command: format!("git -C {} show --stat {}", ws_path.display(), tip_c.short_sha),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            });
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 3. Active Unmerged Feature Branches (Terraced UP onto v2, ending at NOW!)
    // ─────────────────────────────────────────────────────────────────────────
    let mut primary_active_strand_id: Option<String> = None;
    let mut primary_active_first_st: Option<String> = None;
    let mut primary_active_last_st: Option<String> = None;

    for (bi, (br, chain, fork_sha)) in active_branches.iter().enumerate() {
        let Some(fork_st_id) = station_id_by_sha.get(fork_sha).cloned() else {
            continue;
        };
        let u_fork = *station_u_by_id.get(&fork_st_id).unwrap_or(&trunk_u_end);
        let br_strand_id = format!("branch:{}", br.name);
        let br_lane = if bi == 0 { 0usize } else { next_lane };
        if bi > 0 {
            next_lane += 1;
        }
        let macro_row: i8 = if bi == 0 { 1 } else { 2 };
        let u_tip = if bi == 0 { 902.0_f32 } else { 854.0_f32 };

        // Pick 1 mid checkpoint (if chain >= 4) + tip commit, folding intermediate commits into a crisp FoldedRun pill!
        let mut br_milestones: Vec<(usize, &GitCommit)> = Vec::new();
        if chain.len() >= 4 {
            let mid = chain.len() / 2;
            let chosen = chain[..chain.len() - 1]
                .iter()
                .enumerate()
                .min_by_key(|(i, c)| {
                    let has_ho = if handoffs_by_sha.contains_key(&c.sha) { 0usize } else { 50usize };
                    has_ho + i.abs_diff(mid)
                })
                .map(|(i, c)| (i, *c));
            if let Some(m) = chosen {
                br_milestones.push(m);
            }
        }
        if let Some(tip_c) = chain.last() {
            let last_idx = chain.len() - 1;
            if br_milestones.last().map(|(i, _)| *i) != Some(last_idx) {
                br_milestones.push((last_idx, *tip_c));
            }
        }

        let open_ho_on_branch = db
            .handoffs
            .iter()
            .rev()
            .find(|h| h.git_branch.as_deref() == Some(br.name.as_str()));

        let mut prev_id = fork_st_id.clone();
        let mut prev_idx: Option<usize> = None;
        let tip_note_id = chain
            .last()
            .map(|c| format!("branch-{}", c.short_sha))
            .unwrap_or_else(|| format!("branch-{}", br.name));

        let m_len = br_milestones.len().max(1);
        for (mi, (cidx, commit)) in br_milestones.iter().enumerate() {
            let is_tip = mi + 1 == m_len;
            let frac = (mi + 1) as f32 / m_len as f32;
            let u = if is_tip {
                u_tip
            } else {
                u_fork + (u_tip - u_fork) * (frac * 0.85)
            };
            let st_id = format!("b:{}:{}", br.name, commit.short_sha);
            let note_id = if is_tip {
                tip_note_id.clone()
            } else {
                format!("commit-{}", commit.short_sha)
            };

            let label = if is_tip {
                format!("NOW · {}", br.name)
            } else {
                commit.short_sha.clone()
            };
            let sublabel = if is_tip {
                format!("{} · {} commits ahead", commit.short_sha, chain.len())
            } else {
                trunc_ellipsis(&commit.subject, 26)
            };

            let actor = open_ho_on_branch
                .map(|h| actor_from_str(&h.created_by))
                .unwrap_or(ActorKey::Codex);

            stations.push(Station {
                id: st_id.clone(),
                strand_id: br_strand_id.clone(),
                stage_id: "stage3".into(),
                u,
                kind: if is_tip { StationKind::LiveHead } else { StationKind::Commit },
                label,
                short_label: if is_tip {
                    format!("NOW · {}", commit.short_sha)
                } else {
                    commit.short_sha.clone()
                },
                sublabel,
                priority: if is_tip { 98 } else { 70 },
                sha: Some(commit.short_sha.clone()),
                actor,
                provenance: ProvenanceTier::Recorded,
                citation: format!(
                    "Recorded · {} @ {} ({} commits ahead)",
                    br.name, commit.short_sha, chain.len()
                ),
                note_id: note_id.clone(),
                macro_terrace: 1,
                is_new_delta: is_tip,
            });
            station_id_by_sha.insert(commit.sha.clone(), st_id.clone());
            station_u_by_id.insert(st_id.clone(), u);

            if bi == 0 && mi == 0 && br_milestones.len() > 1 {
                primary_active_first_st = Some(st_id.clone());
            } else if bi == 0 && primary_active_first_st.is_none() {
                primary_active_first_st = Some(fork_st_id.clone());
            }
            if bi == 0 && is_tip {
                primary_active_last_st = Some(st_id.clone());
            }

            edges.push(GraphEdge {
                from_station_id: prev_id.clone(),
                to_station_id: st_id.clone(),
                kind: if mi == 0 { EdgeKind::Fork } else { EdgeKind::Along },
                strand_id: br_strand_id.clone(),
                provenance: ProvenanceTier::Recorded,
            });

            // Fold intermediate commits along flat branch segments (skip pills on steep initial Fork curve)
            let start_skip = prev_idx.map(|p| p + 1).unwrap_or(0);
            let skipped = cidx.saturating_sub(start_skip);
            if skipped >= 2 && mi > 0 {
                let fcommits: Vec<FoldedCommit> = chain[start_skip..*cidx]
                    .iter()
                    .take(8)
                    .map(|fc| FoldedCommit {
                        sha: fc.short_sha.clone(),
                        summary: trunc_ellipsis(&fc.subject, 52),
                        is_worktree_edit: false,
                    })
                    .collect();
                folded_runs.push(FoldedRunOverlay {
                    id: format!("run:{prev_id}:{st_id}"),
                    strand_id: br_strand_id.clone(),
                    from_station_id: prev_id.clone(),
                    to_station_id: st_id.clone(),
                    count: skipped,
                    label: format!("{skipped} commits"),
                    commits: fcommits,
                    note_id: note_id.clone(),
                });
            }

            // Build rich Obsidian Vault note for branch tip / checkpoint
            let mut bmd = format!(
                "## Active Branch `{}` (`{}`)\n\n{} commit{} ahead of `{}`.\n\n### Recent Commits\n\n",
                br.name,
                commit.short_sha,
                chain.len(),
                if chain.len() == 1 { "" } else { "s" },
                default_branch_name
            );
            for c in chain.iter().rev().take(10) {
                bmd.push_str(&format!("- `{}` — {}\n", c.short_sha, c.subject));
            }
            if let Some(ho) = open_ho_on_branch {
                bmd.push_str(&format!(
                    "\n## Latest Handoff ({} · {})\n\n{}\n\n",
                    ho.status,
                    pretty_machine(&ho.source_os, &ho.machine_label),
                    ho.summary
                ));
                if !ho.next_steps.is_empty() {
                    bmd.push_str("### Next Steps\n\n");
                    for s in &ho.next_steps {
                        bmd.push_str(&format!("- [ ] {}\n", s));
                    }
                }
            }
            if let Some(fc) = git.commits.get(fork_sha) {
                bmd.push_str(&format!("\nForked from [[commit-{}]].\n", fc.short_sha));
            }

            notes.push(VaultNote {
                id: note_id,
                slug: format!("{}.md", br.name.replace('/', "-")),
                title: if is_tip {
                    format!("{} · {}", br.name, commit.short_sha)
                } else {
                    format!("{} · {}", commit.short_sha, trunc_ellipsis(&commit.subject, 34))
                },
                short_graph_label: trunc_ellipsis(&br.name, 15),
                kind: NoteKind::Plan,
                status: if is_tip { "active head".into() } else { "checkpoint".into() },
                status_tone: Tone::Info,
                owner_label: open_ho_on_branch
                    .map(|h| format!("{} · {}", h.created_by, pretty_machine(&h.source_os, &h.machine_label)))
                    .unwrap_or_else(|| commit.author.clone()),
                actors: vec![actor],
                plan_rev: br.name.clone(),
                strand_id: br_strand_id.clone(),
                station_id: st_id.clone(),
                breadcrumb: vec![project_name.clone(), br.name.clone(), format!("{}.md", commit.short_sha)],
                properties: vec![
                    ("branch".into(), br.name.clone()),
                    ("tip".into(), commit.short_sha.clone()),
                    ("ahead".into(), format!("{} commits", chain.len())),
                    ("status".into(), if open_ho_on_branch.map(|h| h.status == "open").unwrap_or(false) { "open handoff".into() } else { "active".into() }),
                ],
                callout_title: if is_tip {
                    open_ho_on_branch.map(|h| format!("Active Head · {}", h.title))
                } else {
                    None
                },
                callout_body: if is_tip {
                    open_ho_on_branch.map(|h| trunc_ellipsis(&h.summary, 220))
                } else {
                    None
                },
                callout_tone: Tone::Info,
                readiness: None,
                markdown: bmd,
                diff_header: None,
                diff_stats: None,
                diff_lines: vec![],
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: None,
                voices: vec![],
                compare_sections: vec![],
                proof_tiers: vec!["Git DAG".into(), "DB SHA".into()],
                cli_command: format!("git -C {} log --oneline {}..{}", ws_path.display(), default_branch_name, br.name),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            });

            prev_id = st_id;
            prev_idx = Some(*cidx);
        }

        let br_sub = open_ho_on_branch
            .map(|h| format!("{} · {} commits ahead", pretty_machine(&h.source_os, &h.machine_label), chain.len()))
            .unwrap_or_else(|| format!("{} commits ahead of {}", chain.len(), default_branch_name));
        strands.push(Strand {
            id: br_strand_id.clone(),
            title: br.name.clone(),
            subtitle: br_sub,
            kind: StrandKind::Branch,
            owner: open_ho_on_branch.map(|h| actor_from_str(&h.created_by)).unwrap_or(ActorKey::Codex),
            status: StrandStatus::Active,
            lane: br_lane,
            macro_row,
            birth_u: u_fork,
            death_u: u_tip,
            primary_note_id: tip_note_id,
        });
        if bi == 0 {
            primary_active_strand_id = Some(br_strand_id);
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 4. Sift Worktree Branches (`workspace_edit` jobs — peel cleanly BELOW mainline!)
    // ─────────────────────────────────────────────────────────────────────────
    let mut needs_you_count = 0usize;
    let mut needs_you_note_id = String::new();
    let task_by_id: HashMap<&str, &DbTask> = db.tasks.iter().map(|t| (t.id.as_str(), t)).collect();

    for (wi, job) in worktree_jobs.iter().enumerate() {
        let base_full = job
            .base_sha
            .as_deref()
            .and_then(|s| git.resolve_sha(s))
            .filter(|s| station_id_by_sha.contains_key(s))
            .unwrap_or_else(|| trunk_tip.clone());
        let Some(fork_st_id) = station_id_by_sha.get(&base_full).cloned() else {
            continue;
        };
        let u_fork = *station_u_by_id.get(&fork_st_id).unwrap_or(&trunk_u_end);
        // Stagger worktree endpoints cleanly left of NOW (918) so labels never compete!
        let u_end = (u_fork + 230.0 - (wi as f32) * 58.0).clamp(u_fork + 95.0, 868.0);
        let wt_lane = next_lane;
        next_lane += 1;
        let macro_row: i8 = -((wi as i8) + 1);

        let wt_strand_id = format!("wt:{}", job.id);
        let wt_st_id = format!("st:{}", job.id);
        let wt_note_id = format!("worktree-{}", job.id);

        let linked_task = job.task_id.as_deref().and_then(|tid| task_by_id.get(tid).copied());
        let short_title = linked_task
            .map(|t| trunc_ellipsis(&t.title, 34))
            .or_else(|| job.worktree_branch.clone())
            .unwrap_or_else(|| job.id.clone());
        let short_badge_lbl = job
            .worktree_branch
            .as_deref()
            .and_then(|b| b.strip_prefix("sift/"))
            .unwrap_or(&job.id)
            .to_string();

        let is_awaiting = matches!(
            job.worktree_status.as_deref(),
            Some("awaiting_merge") | Some("ready_for_review")
        );
        let is_failed = job.status == "failed" || job.worktree_status.as_deref() == Some("failed_preserved");
        let needs_you = is_awaiting || is_failed;
        if needs_you {
            needs_you_count += 1;
            if needs_you_note_id.is_empty() {
                needs_you_note_id = wt_note_id.clone();
            }
        }

        let status_label = if is_awaiting {
            "awaiting merge"
        } else if is_failed {
            "preserved · failed"
        } else {
            job.status.as_str()
        };

        strands.push(Strand {
            id: wt_strand_id.clone(),
            title: short_title.clone(),
            subtitle: format!("{} · {} ({})", job.target_agent, status_label, short_badge_lbl),
            kind: StrandKind::Worktree,
            owner: actor_from_str(&job.target_agent),
            status: if needs_you { StrandStatus::NeedsMerge } else { StrandStatus::Active },
            lane: wt_lane,
            macro_row,
            birth_u: u_fork,
            death_u: u_end,
            primary_note_id: wt_note_id.clone(),
        });

        stations.push(Station {
            id: wt_st_id.clone(),
            strand_id: wt_strand_id.clone(),
            stage_id: "stage3".into(),
            u: u_end,
            kind: StationKind::NeedsMerge,
            label: trunc_ellipsis(&short_title, 26),
            short_label: trunc_ellipsis(&short_badge_lbl, 16),
            sublabel: format!("{} · {}", job.target_agent, status_label),
            priority: if is_awaiting { 100 } else { 95 - (wi as u8) },
            sha: job.worktree_commit_sha.clone().or_else(|| Some(short_badge_lbl.clone())),
            actor: actor_from_str(&job.target_agent),
            provenance: ProvenanceTier::Recorded,
            citation: format!("Recorded · dispatch_jobs {} ({})", job.id, status_label),
            note_id: wt_note_id.clone(),
            macro_terrace: 1,
            is_new_delta: needs_you,
        });
        station_u_by_id.insert(wt_st_id.clone(), u_end);

        edges.push(GraphEdge {
            from_station_id: fork_st_id.clone(),
            to_station_id: wt_st_id.clone(),
            kind: EdgeKind::Fork,
            strand_id: wt_strand_id.clone(),
            provenance: ProvenanceTier::Recorded,
        });

        // Build REAL worktree Vault note (including real on-disk `git diff` if DB diff_patch was empty!)
        let (diff_header, diff_lines) = if let Some(ref patch) = job.diff_patch {
            if !patch.trim().is_empty() {
                let (parsed_hdr, lines) = parse_unified_diff(patch, 90);
                let hdr = parsed_hdr
                    .or_else(|| job.changed_files.first().cloned())
                    .unwrap_or_else(|| short_badge_lbl.clone());
                (Some(hdr), lines)
            } else {
                (None, vec![])
            }
        } else if let Some((hdr, patch)) = git.worktree_diffs.get(&job.id) {
            let (parsed_hdr, lines) = parse_unified_diff(patch, 90);
            (Some(parsed_hdr.unwrap_or_else(|| hdr.clone())), lines)
        } else {
            (None, vec![])
        };
        let diff_stats = if diff_lines.is_empty() {
            None
        } else {
            let adds = diff_lines.iter().filter(|l| l.kind == DiffLineKind::Add).count();
            let dels = diff_lines.iter().filter(|l| l.kind == DiffLineKind::Del).count();
            Some((adds, dels))
        };

        let base_short = git
            .commits
            .get(&base_full)
            .map(|c| c.short_sha.clone())
            .unwrap_or_else(|| "base".into());
        let mut wmd = format!("## Worktree `{}`\n\n", short_badge_lbl);
        if let Some(t) = linked_task {
            wmd.push_str(&format!("**Task:** {}\n\n", t.title));
        }
        if let Some(ref err) = job.error_message {
            if !err.trim().is_empty() {
                wmd.push_str(&format!("### Error / Diagnostic\n\n```\n{}\n```\n\n", trunc_ellipsis(err, 420)));
            }
        }
        if let Some(ref sum) = job.result_summary {
            if !sum.trim().is_empty() {
                wmd.push_str(&format!("### Result Summary\n\n{}\n\n", trunc_ellipsis(sum, 600)));
            }
        }
        if let Some(ref wt_p) = job.worktree_path {
            wmd.push_str(&format!("- Preserved worktree path: `{}`\n", wt_p));
        }
        wmd.push_str(&format!("- Base commit: [[commit-{}]]\n", base_short));

        let cli_cmd = if is_awaiting {
            format!("sift edit merge {} --workspace {}", job.id, ws_path.display())
        } else {
            format!("sift edit diff {} --workspace {}", job.id, ws_path.display())
        };
        notes.push(VaultNote {
            id: wt_note_id,
            slug: format!("Worktree-{}.md", job.id),
            title: short_title,
            short_graph_label: trunc_ellipsis(&short_badge_lbl, 14),
            kind: NoteKind::Worktree,
            status: status_label.into(),
            status_tone: if is_failed { Tone::Err } else { Tone::Warn },
            owner_label: format!("{} → {}", job.requested_by, job.target_agent),
            actors: vec![actor_from_str(&job.requested_by), actor_from_str(&job.target_agent)],
            plan_rev: job.worktree_branch.clone().unwrap_or_else(|| default_branch_name.clone()),
            strand_id: wt_strand_id,
            station_id: wt_st_id,
            breadcrumb: vec![project_name.clone(), "Worktrees".into(), format!("{}.md", job.id)],
            properties: vec![
                ("status".into(), status_label.into()),
                ("agent".into(), job.target_agent.clone()),
                ("base".into(), base_short.clone()),
                ("branch".into(), job.worktree_branch.clone().unwrap_or_else(|| job.id.clone())),
            ],
            callout_title: Some(if is_awaiting {
                "Needs your merge".into()
            } else {
                "Preserved worktree · inspect changes".into()
            }),
            callout_body: Some(
                job.error_message
                    .clone()
                    .or_else(|| job.diff_summary.clone())
                    .unwrap_or_else(|| format!("Isolated worktree `{}` forked from `{}`.", job.id, base_short)),
            ),
            callout_tone: if is_failed { Tone::Err } else { Tone::Warn },
            readiness: Some(ReadinessSummary {
                execution: job.status.clone(),
                tests: job.verify_status.clone().unwrap_or_else(|| "not run".into()),
                review: linked_task
                    .and_then(|t| t.peer_verdict.clone())
                    .unwrap_or_else(|| "pending".into()),
                merge: if is_awaiting { "awaiting you".into() } else { status_label.into() },
                cli_command: cli_cmd.clone(),
            }),
            markdown: wmd,
            diff_header,
            diff_stats,
            diff_lines,
            math_title: None,
            math_expr: None,
            math_caption: None,
            latency_bar: None,
            voices: vec![],
            compare_sections: vec![],
            proof_tiers: vec!["DB SHA".into(), "Git DAG".into()],
            cli_command: cli_cmd,
            disk_path: None,
            disk_fingerprint: None,
            is_writable_repo_doc: false,
            is_ghost: false,
            is_virtual_compare: false,
        });
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 5. Open Escalations (placed cleanly below mainline on their own spur — never inside a folded-run pill!)
    // ─────────────────────────────────────────────────────────────────────────
    for esc in open_escalations.iter().take(1) {
        needs_you_count += 1;
        let esc_note_id = format!("escalation-{}", esc.id);
        if needs_you_note_id.is_empty() {
            needs_you_note_id = esc_note_id.clone();
        }
        // Fork cleanly from the active-era origin (so the escalation sits chronologically in the active era!)
        let anchor_st_id = trunk_milestones
            .iter()
            .find(|(ti, _)| *ti >= active_idx)
            .or_else(|| trunk_milestones.first())
            .map(|(_, c)| format!("c:{}", c.short_sha));
        let u_anchor = anchor_st_id
            .as_deref()
            .and_then(|id| station_u_by_id.get(id).copied())
            .unwrap_or(active_u_start);
        let u_esc = (u_anchor + 98.0).min(trunk_u_end - 72.0).max(active_u_start + 64.0);
        let esc_strand_id = format!("esc-strand:{}", esc.id);
        let esc_st_id = format!("esc:{}", esc.id);
        let esc_lane = next_lane;
        next_lane += 1;

        strands.push(Strand {
            id: esc_strand_id.clone(),
            title: trunc_ellipsis(&esc.title, 40),
            subtitle: format!("Escalation ({}) · awaiting decision", esc.priority),
            kind: StrandKind::Worktree,
            owner: actor_from_str(&esc.escalated_by),
            status: StrandStatus::NeedsMerge,
            lane: esc_lane,
            macro_row: -1,
            birth_u: u_anchor,
            death_u: u_esc,
            primary_note_id: esc_note_id.clone(),
        });

        stations.push(Station {
            id: esc_st_id.clone(),
            strand_id: esc_strand_id.clone(),
            stage_id: "stage2".into(),
            u: u_esc,
            kind: StationKind::BlindReview,
            label: trunc_ellipsis(&esc.title, 26),
            short_label: "Escalation".into(),
            sublabel: format!("{} · open decision", esc.priority),
            priority: 92,
            sha: None,
            actor: actor_from_str(&esc.escalated_by),
            provenance: ProvenanceTier::Recorded,
            citation: format!("Recorded · escalations {} ({})", esc.id, esc.priority),
            note_id: esc_note_id.clone(),
            macro_terrace: 0,
            is_new_delta: true,
        });
        station_u_by_id.insert(esc_st_id.clone(), u_esc);
        if let Some(anc) = anchor_st_id {
            edges.push(GraphEdge {
                from_station_id: anc,
                to_station_id: esc_st_id.clone(),
                kind: EdgeKind::Fork,
                strand_id: esc_strand_id.clone(),
                provenance: ProvenanceTier::Recorded,
            });
        }

        let emd = format!(
            "## Escalation: {}\n\n{}\n\n- Escalated by: `{}`\n- Priority: `{}`\n- Status: `{}`\n\nRelated mainline milestone: [[{}]].\n",
            esc.title, esc.summary, esc.escalated_by, esc.priority, esc.status, trunk_primary_note
        );
        notes.push(VaultNote {
            id: esc_note_id,
            slug: format!("Escalation-{}.md", esc.id),
            title: trunc_ellipsis(&esc.title, 52),
            short_graph_label: "Escalation".into(),
            kind: NoteKind::Decision,
            status: "open escalation".into(),
            status_tone: Tone::Warn,
            owner_label: esc.escalated_by.clone(),
            actors: vec![actor_from_str(&esc.escalated_by)],
            plan_rev: default_branch_name.clone(),
            strand_id: esc_strand_id,
            station_id: esc_st_id,
            breadcrumb: vec![project_name.clone(), "Escalations".into(), format!("{}.md", esc.id)],
            properties: vec![
                ("status".into(), esc.status.clone()),
                ("priority".into(), esc.priority.clone()),
                ("escalated_by".into(), esc.escalated_by.clone()),
            ],
            callout_title: Some("Escalated for your decision".into()),
            callout_body: Some(trunc_ellipsis(&esc.summary, 240)),
            callout_tone: Tone::Warn,
            readiness: None,
            markdown: emd,
            diff_header: None,
            diff_stats: None,
            diff_lines: vec![],
            math_title: None,
            math_expr: None,
            math_caption: None,
            latency_bar: None,
            voices: vec![],
            compare_sections: vec![],
            proof_tiers: vec!["DB SHA".into()],
            cli_command: format!("sift status --workspace {}", ws_path.display()),
            disk_path: None,
            disk_fingerprint: None,
            is_writable_repo_doc: false,
            is_ghost: false,
            is_virtual_compare: false,
        });
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 6. Group Peer Consults (`read_only_review` / `independent_review`) into Sleek Arches!
    // ─────────────────────────────────────────────────────────────────────────
    let consult_jobs: Vec<&DbJob> = db
        .jobs
        .iter()
        .filter(|j| j.job_type == "read_only_review" || j.job_type == "independent_review")
        .collect();
    if !consult_jobs.is_empty() {
        // Split consults cleanly between Trunk interval (pre-branch) and Active Branch interval (post-fork)!
        let fork_ts = trunk_slice.last().map(|c| c.ts_unix).unwrap_or(0);
        let mut pre_consults: Vec<&DbJob> = Vec::new();
        let mut post_consults: Vec<&DbJob> = Vec::new();
        for cj in &consult_jobs {
            if primary_active_strand_id.is_some() && cj.ts_unix >= fork_ts && fork_ts > 0 {
                post_consults.push(*cj);
            } else {
                pre_consults.push(*cj);
            }
        }
        // If ALL consults landed in pre_consults while an active branch exists (e.g. `sift` where consults spanned both),
        // split by recency so active branch gets the latest batch if timestamp >= branch first commit!
        if post_consults.is_empty() && primary_active_strand_id.is_some() && pre_consults.len() >= 4 {
            let split_at = pre_consults.len() * 2 / 3;
            post_consults = pre_consults.split_off(split_at);
        }

        let mut add_consult_group = |group_id: &str,
                                     strand_id: &str,
                                     from_st: &str,
                                     to_st: &str,
                                     items: &[&DbJob]| {
            if items.is_empty() {
                return;
            }
            let failed_count = items.iter().filter(|j| j.status == "failed").count();
            let live = items.iter().any(|j| j.status == "running" || j.status == "queued");
            let first = items.last().unwrap();
            let caller = actor_from_str(&first.requested_by);
            let peer = actor_from_str(&first.target_agent);
            let peers: BTreeMap<&str, usize> = items.iter().fold(BTreeMap::new(), |mut m, j| {
                *m.entry(j.target_agent.as_str()).or_insert(0) += 1;
                m
            });
            let peer_summary = if peers.len() == 1 {
                format!("{} → {}", capitalize(&first.requested_by), capitalize(&first.target_agent))
            } else {
                "Peer consults".into()
            };
            let label = if items.len() == 1 {
                format!("{peer_summary} · 1 consult")
            } else {
                format!("{peer_summary} · {} consults", items.len())
            };
            let note_id = format!("consults-{group_id}");
            consult_arches.push(ConsultArchOverlay {
                id: format!("arch:{group_id}"),
                strand_id: strand_id.to_string(),
                from_station_id: from_st.to_string(),
                to_station_id: to_st.to_string(),
                caller,
                peer,
                count: items.len(),
                failed_count,
                live,
                label: label.clone(),
                note_id: note_id.clone(),
            });

            // Build Consult Digest Vault note with real structured Agent Voices!
            let mut voices = Vec::new();
            let mut cmd_md = format!(
                "## Peer Consultation Digest ({} recorded)\n\nGrouped read-only second opinions along `{}`.\n\n",
                items.len(),
                strand_id
            );
            for j in items.iter().rev().take(6) {
                let sum = j
                    .result_summary
                    .as_deref()
                    .filter(|s| !s.trim().is_empty())
                    .or(j.error_message.as_deref())
                    .unwrap_or("Completed read-only review.");
                voices.push(VoiceEntry {
                    actor: actor_from_str(&j.target_agent),
                    role_label: format!("{} · {}", capitalize(&j.target_agent), j.job_type.replace('_', " ")),
                    stamp: j.status.to_ascii_uppercase(),
                    stamp_tone: if j.status == "completed" { Tone::Ok } else { Tone::Warn },
                    summary: trunc_ellipsis(sum, 210),
                    evidence_chip: j.model.clone(),
                });
                cmd_md.push_str(&format!(
                    "- `{}` ({} → {}, `{}`): {}\n",
                    j.id,
                    j.requested_by,
                    j.target_agent,
                    j.status,
                    trunc_ellipsis(sum, 150)
                ));
            }
            cmd_md.push_str(&format!("\nAnchored near [[{}]].\n", trunk_primary_note));

            notes.push(VaultNote {
                id: note_id,
                slug: format!("Consults-{group_id}.md"),
                title: label,
                short_graph_label: format!("{} consults", items.len()),
                kind: NoteKind::Consult,
                status: if live { "live".into() } else { format!("{} completed", items.len() - failed_count) },
                status_tone: if failed_count > 0 { Tone::Warn } else { Tone::Ok },
                owner_label: peer_summary,
                actors: vec![caller, peer],
                plan_rev: default_branch_name.clone(),
                strand_id: strand_id.to_string(),
                station_id: to_st.to_string(),
                breadcrumb: vec![project_name.clone(), "Consults".into(), format!("Consults-{group_id}.md")],
                properties: vec![
                    ("consults".into(), items.len().to_string()),
                    ("failed".into(), failed_count.to_string()),
                    ("type".into(), "read-only peer review".into()),
                ],
                callout_title: Some(format!("{} Read-Only Peer Consultations", items.len())),
                callout_body: Some("Folded onto a single dotted consult arch to keep the project map calm and readable.".into()),
                callout_tone: Tone::Info,
                readiness: None,
                markdown: cmd_md,
                diff_header: None,
                diff_stats: None,
                diff_lines: vec![],
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: None,
                voices,
                compare_sections: vec![],
                proof_tiers: vec!["DB SHA".into()],
                cli_command: format!("sift status --workspace {}", ws_path.display()),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            });
        };

        let active_trunk_start_st = trunk_milestones
            .iter()
            .find(|(ti, _)| *ti >= active_idx)
            .or_else(|| trunk_milestones.first())
            .map(|(_, c)| format!("c:{}", c.short_sha));
        if let (Some(first_t), Some(last_t)) = (
            active_trunk_start_st,
            trunk_milestones.last().map(|(_, c)| format!("c:{}", c.short_sha)),
        ) {
            if first_t != last_t {
                add_consult_group("mainline", &trunk_strand_id, &first_t, &last_t, &pre_consults);
            }
        }
        if let (Some(sid), Some(fst), Some(lst)) = (
            &primary_active_strand_id,
            &primary_active_first_st,
            &primary_active_last_st,
        ) {
            add_consult_group("active", sid, fst, lst, &post_consults);
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 7. Settled Items & Real Workspace Markdown Docs (Editable via Ctrl+E!)
    // ─────────────────────────────────────────────────────────────────────────
    for t in db.tasks.iter().filter(|t| t.status == "completed").rev().take(12) {
        settled_strands.push(SettledStrand {
            id: t.id.clone(),
            title: trunc_ellipsis(&t.title, 42),
            outcome: t.status.clone(),
            sha: t.verified_sha.clone().unwrap_or_else(|| "done".into()),
        });
    }
    let completed_total = db.tasks.iter().filter(|t| t.status == "completed").count();
    let older_branches = git.branches.len().saturating_sub(1 + active_branches.len() + worktree_jobs.len());
    let settled_group_label = if completed_total > 0 && older_branches > 0 {
        format!("+{completed_total} settled tasks · {older_branches} older branches")
    } else if completed_total > 0 {
        format!("+{completed_total} settled tasks")
    } else if older_branches > 0 {
        format!("+{older_branches} older branches")
    } else {
        String::new()
    };

    // Index real workspace Markdown docs prioritized by `.coop.toml` / `planning/` (live docs before archive/).
    let coop = load_coop_config(&ws_path);
    let repo_docs = scan_workspace_markdown(&ws_path, DEFAULT_VAULT_SCAN_LIMIT);
    let fallback_strand = strands.first().map(|s| s.id.clone()).unwrap_or_default();
    let fallback_station = stations.first().map(|s| s.id.clone()).unwrap_or_default();
    let mut coop_home_note_id: Option<String> = None;
    let expected_home_rel = format!(
        "{}/{}",
        coop.vault.trim_end_matches('/'),
        coop.home.trim_start_matches('/')
    )
    .to_ascii_lowercase();
    for p in repo_docs {
        let Ok(raw_text) = fs::read_to_string(&p) else {
            continue;
        };
        let rel = p
            .strip_prefix(&ws_path)
            .map(|r| r.to_string_lossy().replace('\\', "/"))
            .unwrap_or_else(|_| p.to_string_lossy().to_string());
        let file_name = p
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("doc.md")
            .to_string();
        let stem = file_name.trim_end_matches(".md").to_string();
        let id = format!("doc:{rel}");
        if coop.present && rel.to_ascii_lowercase() == expected_home_rel {
            coop_home_note_id = Some(id.clone());
        }
        let title = raw_text
            .lines()
            .find_map(|l| l.strip_prefix("# ").map(|h| h.trim().to_string()))
            .filter(|h| !h.is_empty())
            .unwrap_or_else(|| stem.clone());
        let kind = match classify_vault_note_kind(&rel, &coop) {
            "plan" => NoteKind::Plan,
            "decision" => NoteKind::Decision,
            "handoff" => NoteKind::Handoff,
            _ => NoteKind::RepoDoc,
        };
        let disk_fp = compute_bytes_fingerprint(raw_text.as_bytes());
        notes.push(VaultNote {
            id,
            slug: file_name,
            title,
            short_graph_label: trunc_ellipsis(&stem, 15),
            kind,
            status: "repo doc · editable".into(),
            status_tone: Tone::Info,
            owner_label: "Workspace Markdown".into(),
            actors: vec![],
            plan_rev: "workspace".into(),
            strand_id: fallback_strand.clone(),
            station_id: fallback_station.clone(),
            breadcrumb: vec![project_name.clone(), rel.clone()],
            properties: vec![
                ("file".into(), rel),
                ("mode".into(), "Reading View (Ctrl+E to edit)".into()),
            ],
            callout_title: None,
            callout_body: None,
            callout_tone: Tone::Info,
            readiness: None,
            markdown: raw_text,
            diff_header: None,
            diff_stats: None,
            diff_lines: vec![],
            math_title: None,
            math_expr: None,
            math_caption: None,
            latency_bar: None,
            voices: vec![],
            compare_sections: vec![],
            proof_tiers: vec!["Markdown Ref".into()],
            cli_command: format!("$EDITOR {}", p.display()),
            disk_path: Some(p),
            disk_fingerprint: Some(disk_fp),
            is_writable_repo_doc: true,
            is_ghost: false,
            is_virtual_compare: false,
        });
    }

    // Sort strands by Meso lane order so the left commitment rail matches the canvas top-to-bottom!
    strands.sort_by_key(|s| s.lane);
    for (idx, st) in strands.iter_mut().enumerate() {
        st.lane = idx;
    }

    // Dynamic Stage Columns spanning the ENTIRE repository lifespan (Repo Creation -> Historical Epochs -> Active Era -> NOW)!
    let root_date = trunk_slice
        .first()
        .map(|c| fmt_short_date(c.ts_unix))
        .unwrap_or_default();
    let active_date = trunk_slice
        .get(active_idx)
        .map(|c| fmt_short_date(c.ts_unix))
        .unwrap_or_else(|| root_date.clone());
    let latest_ts = active_branches
        .first()
        .and_then(|(_, ch, _)| ch.last().map(|c| c.ts_unix))
        .or_else(|| trunk_slice.last().map(|c| c.ts_unix))
        .unwrap_or(0);
    let latest_date = fmt_short_date(latest_ts);
    let primary_tag_name = git
        .tags
        .iter()
        .find(|t| !t.is_archive && trunk_sha_set.contains(&t.sha))
        .map(|t| t.name.as_str());

    let hist_commits = active_idx;
    let hist_merges = trunk_slice[..active_idx]
        .iter()
        .filter(|c| c.parents.len() >= 2)
        .count();
    let active_trunk_commits = trunk_slice.len().saturating_sub(active_idx);

    let stages = if active_idx > 0 && os_transition.is_some() {
        let tr = os_transition.as_ref().unwrap();
        vec![
            StageColumn {
                id: "stage0".into(),
                header: format!("{}–{} · REPO HISTORY", root_date.to_ascii_uppercase(), active_date.to_ascii_uppercase()),
                caption: if let Some(tag) = primary_tag_name {
                    format!("{hist_commits} commits · {hist_merges} merges · {tag}")
                } else {
                    format!("{hist_commits} commits · {hist_merges} merges")
                },
                u_start: 30.0,
                u_end: active_u_start,
                is_pivot_event: false,
            },
            StageColumn {
                id: "stage1".into(),
                header: format!("{} · ACTIVE ERA", tr.from_machine.to_ascii_uppercase()),
                caption: format!("{active_trunk_commits} commits · {} handoffs", tr.count_before),
                u_start: active_u_start,
                u_end: (handoff_gate_u - 42.0).max(active_u_start + 120.0),
                is_pivot_event: false,
            },
            StageColumn {
                id: "stage2".into(),
                header: "MERGE & HANDOFF".into(),
                caption: String::new(),
                u_start: (handoff_gate_u - 42.0).max(active_u_start + 120.0),
                u_end: (handoff_gate_u + 52.0).min(680.0),
                is_pivot_event: true,
            },
            StageColumn {
                id: "stage3".into(),
                header: format!("{} · NOW ({})", tr.to_machine.to_ascii_uppercase(), latest_date.to_ascii_uppercase()),
                caption: format!(
                    "{} branch{} · {} consults",
                    active_branches.len().max(1),
                    if active_branches.len() == 1 { "" } else { "es" },
                    consult_jobs.len()
                ),
                u_start: (handoff_gate_u + 52.0).min(680.0),
                u_end: 966.0,
                is_pivot_event: false,
            },
        ]
    } else if active_idx > 0 {
        vec![
            StageColumn {
                id: "stage0".into(),
                header: format!("{}–{} · REPO HISTORY", root_date.to_ascii_uppercase(), active_date.to_ascii_uppercase()),
                caption: format!("{hist_commits} commits · {hist_merges} merges"),
                u_start: 30.0,
                u_end: active_u_start,
                is_pivot_event: false,
            },
            StageColumn {
                id: "stage1".into(),
                header: format!("{} · RECENT MAINLINE", default_branch_name.to_ascii_uppercase()),
                caption: format!("{active_trunk_commits} commits · tip {}", trunk_slice.last().map(|c| c.short_sha.as_str()).unwrap_or("")),
                u_start: active_u_start,
                u_end: trunk_u_end,
                is_pivot_event: false,
            },
            StageColumn {
                id: "stage3".into(),
                header: format!("ACTIVE & NOW ({})", latest_date.to_ascii_uppercase()),
                caption: format!("{} active · {} consults", active_branches.len() + worktree_jobs.len(), consult_jobs.len()),
                u_start: trunk_u_end,
                u_end: 966.0,
                is_pivot_event: false,
            },
        ]
    } else if has_post_trunk_work {
        vec![
            StageColumn {
                id: "stage1".into(),
                header: format!("{}–{} · {} (FULL HISTORY)", root_date.to_ascii_uppercase(), latest_date.to_ascii_uppercase(), default_branch_name.to_ascii_uppercase()),
                caption: if let Some(tag) = primary_tag_name {
                    format!("{total_trunk_commits} commits · {tag} · tip {}", trunk_slice.last().map(|c| c.short_sha.as_str()).unwrap_or(""))
                } else {
                    format!("{total_trunk_commits} commits · tip {}", trunk_slice.last().map(|c| c.short_sha.as_str()).unwrap_or(""))
                },
                u_start: 30.0,
                u_end: trunk_u_end,
                is_pivot_event: false,
            },
            StageColumn {
                id: "stage3".into(),
                header: format!("ACTIVE BRANCHES · NOW ({})", latest_date.to_ascii_uppercase()),
                caption: format!("{} active · {} consults", active_branches.len() + worktree_jobs.len(), consult_jobs.len()),
                u_start: trunk_u_end,
                u_end: 966.0,
                is_pivot_event: false,
            },
        ]
    } else {
        vec![
            StageColumn {
                id: "stage1".into(),
                header: format!("{}–{} · {} (FULL HISTORY)", root_date.to_ascii_uppercase(), latest_date.to_ascii_uppercase(), default_branch_name.to_ascii_uppercase()),
                caption: format!("{total_trunk_commits} commits · {total_trunk_merges} merges"),
                u_start: 30.0,
                u_end: 520.0,
                is_pivot_event: false,
            },
            StageColumn {
                id: "stage3".into(),
                header: "RECENT & NOW".into(),
                caption: format!("{} consults · {} tasks", consult_jobs.len(), db.tasks.len()),
                u_start: 520.0,
                u_end: 966.0,
                is_pivot_event: false,
            },
        ]
    };

    // Human-readable Macro Project Arc sentence spanning Day 1 -> NOW!
    let macro_story = build_macro_story(
        &project_name,
        &default_branch_name,
        &root_date,
        &latest_date,
        total_trunk_commits,
        total_trunk_merges,
        primary_tag_name,
        recent_merge.map(|c| c.short_sha.as_str()),
        os_transition.as_ref().map(|t| (t.from_machine.as_str(), t.to_machine.as_str())),
        active_branches.first().map(|(b, ch, _)| (b.name.as_str(), ch.len())),
        worktree_jobs.len(),
        consult_jobs.len(),
        needs_you_count,
    );

    let default_note_id = if let Some(home_id) = coop_home_note_id {
        home_id
    } else if !needs_you_note_id.is_empty() {
        needs_you_note_id.clone()
    } else if let Some(s) = strands.first() {
        s.primary_note_id.clone()
    } else {
        notes.first().map(|n| n.id.clone()).unwrap_or_else(|| "empty".into())
    };

    let mut g = ProjectGraph {
        project_name,
        milestone_label: format!("Live Git + Sift · {}", snapshot.captured_at),
        plan_summary: format!(
            "{} tasks · {} handoffs · {} consults",
            db.tasks.len(),
            db.handoffs.len(),
            consult_jobs.len()
        ),
        macro_story,
        needs_merge_count: needs_you_count,
        needs_merge_note_id: needs_you_note_id,
        delta_badge: if snapshot.pulse.live_count > 0 {
            Some(format!("{} live", snapshot.pulse.live_count))
        } else {
            None
        },
        is_demo: false,
        stages,
        strands,
        settled_group_label,
        settled_strands,
        folded_run_commits: vec![],
        stations,
        edges,
        consult_arches,
        folded_runs,
        handoff_gates,
        pivot_zones,
        notes,
        backlinks_by_note: HashMap::new(),
        outgoing_by_note: HashMap::new(),
        default_note_id,
        workspace_path: Some(ws_path),
        pivot_weir_u: trunk_u_end,
        handoff_gate_u,
        now_u: 918.0,
    };
    g.rebuild_link_index();
    g
}

#[allow(clippy::too_many_arguments)]
fn build_macro_story(
    project: &str,
    default_branch: &str,
    root_date: &str,
    latest_date: &str,
    trunk_commits: usize,
    trunk_merges: usize,
    primary_tag: Option<&str>,
    merge_sha: Option<&str>,
    os_hop: Option<(&str, &str)>,
    active_br: Option<(&str, usize)>,
    wt_count: usize,
    consult_count: usize,
    needs_you: usize,
) -> String {
    let mut parts: Vec<String> = Vec::new();
    let span = if !root_date.is_empty() && !latest_date.is_empty() {
        format!("{root_date} → {latest_date} · ")
    } else {
        String::new()
    };
    let mut hist = format!("{project} on {default_branch} ({span}{trunk_commits} mainline commits");
    if trunk_merges > 0 {
        hist.push_str(&format!(", {trunk_merges} merges"));
    }
    if let Some(tag) = primary_tag {
        hist.push_str(&format!(", tag {tag}"));
    }
    hist.push(')');
    parts.push(hist);
    if let Some(m) = merge_sha {
        parts.push(format!("merged at {m}"));
    }
    if let Some((from, to)) = os_hop {
        parts.push(format!("handed off {from} → {to}"));
    }
    if let Some((br, n)) = active_br {
        parts.push(format!("active on {br} (+{n} commit{})", if n == 1 { "" } else { "s" }));
    }
    if consult_count > 0 {
        parts.push(format!("{consult_count} peer consults"));
    }
    let mut story = parts.join(" → ");
    if wt_count > 0 || needs_you > 0 {
        story.push_str(&format!(
            ". Needs your eyes: {} item{} ({} worktree{}).",
            needs_you.max(wt_count),
            if needs_you.max(wt_count) == 1 { "" } else { "s" },
            wt_count,
            if wt_count == 1 { "" } else { "s" }
        ));
    } else {
        story.push('.');
    }
    story
}

/// Truthful fallback when the workspace Git directory is not on this machine (e.g., Windows-only path on Linux)
/// or has zero Git commits yet — NEVER silently substitutes the tecton07 demo!
fn build_db_only_graph(
    project_name: String,
    ws_path: PathBuf,
    snapshot: &WatchSnapshot,
    db: &DbFacts,
) -> ProjectGraph {
    if snapshot.strips.is_empty() && db.tasks.is_empty() && db.jobs.is_empty() && db.handoffs.is_empty() {
        let note_id = "workspace-empty".to_string();
        let note = VaultNote {
            id: note_id.clone(),
            slug: "Workspace-Status.md".into(),
            title: format!("{project_name} · Ready for Sift"),
            short_graph_label: project_name.clone(),
            kind: NoteKind::Plan,
            status: "no recorded activity yet".into(),
            status_tone: Tone::Info,
            owner_label: "Sift Watch".into(),
            actors: vec![],
            plan_rev: "empty".into(),
            strand_id: "trunk".into(),
            station_id: "origin".into(),
            breadcrumb: vec![project_name.clone(), "Workspace-Status.md".into()],
            properties: vec![
                ("workspace".into(), ws_path.display().to_string()),
                ("git_available".into(), ws_path.exists().to_string()),
            ],
            callout_title: Some("No Git history or Sift events found on this machine".into()),
            callout_body: Some(format!(
                "Workspace path `{}` has no local Git repository or Sift activity yet. Click `Demo · M7` in the top bar to preview the full walkthrough.",
                ws_path.display()
            )),
            callout_tone: Tone::Info,
            readiness: None,
            markdown: "Start a task, consult, or handoff via Sift MCP tools and this map will populate automatically.".into(),
            diff_header: None,
            diff_stats: None,
            diff_lines: vec![],
            math_title: None,
            math_expr: None,
            math_caption: None,
            latency_bar: None,
            voices: vec![],
            compare_sections: vec![],
            proof_tiers: vec!["DB SHA".into()],
            cli_command: format!("sift status --workspace {}", ws_path.display()),
            disk_path: None,
            disk_fingerprint: None,
            is_writable_repo_doc: false,
            is_ghost: false,
            is_virtual_compare: false,
        };
        return ProjectGraph {
            project_name: project_name.clone(),
            milestone_label: "No local Git or Sift activity yet".into(),
            plan_summary: "0 tasks · 0 consults".into(),
            macro_story: format!(
                "{} has no local Git repository or Sift activity on this machine yet (path: {}).",
                project_name,
                ws_path.display()
            ),
            needs_merge_count: 0,
            needs_merge_note_id: String::new(),
            delta_badge: None,
            is_demo: false,
            stages: vec![StageColumn {
                id: "stage1".into(),
                header: "WORKSPACE".into(),
                caption: "Waiting for first commit or Sift event".into(),
                u_start: 40.0,
                u_end: 940.0,
                is_pivot_event: false,
            }],
            strands: vec![Strand {
                id: "trunk".into(),
                title: project_name.clone(),
                subtitle: "No local commits or Sift events yet".into(),
                kind: StrandKind::Trunk,
                owner: ActorKey::Antigravity,
                status: StrandStatus::Active,
                lane: 0,
                macro_row: 0,
                birth_u: 120.0,
                death_u: 880.0,
                primary_note_id: note_id.clone(),
            }],
            settled_group_label: String::new(),
            settled_strands: vec![],
            folded_run_commits: vec![],
            stations: vec![Station {
                id: "origin".into(),
                strand_id: "trunk".into(),
                stage_id: "stage1".into(),
                u: 500.0,
                kind: StationKind::LiveHead,
                label: project_name,
                short_label: "Start".into(),
                sublabel: "No local Git / Sift activity yet".into(),
                priority: 90,
                sha: None,
                actor: ActorKey::Antigravity,
                provenance: ProvenanceTier::Recorded,
                citation: "Workspace registered in sift.db".into(),
                note_id: note_id.clone(),
                macro_terrace: 0,
                is_new_delta: false,
            }],
            edges: vec![],
            consult_arches: vec![],
            folded_runs: vec![],
            handoff_gates: vec![],
            pivot_zones: vec![],
            notes: vec![note],
            backlinks_by_note: HashMap::new(),
            outgoing_by_note: HashMap::new(),
            default_note_id: note_id,
            workspace_path: Some(ws_path),
            pivot_weir_u: 500.0,
            handoff_gate_u: 500.0,
            now_u: 500.0,
        };
    }

    // DB records exist even though local Git checkout isn't on this machine: use snapshot projection with terraced rows!
    let mut g = ProjectGraph::from_snapshot(snapshot);
    g.workspace_path = Some(ws_path);
    g
}

fn capitalize(s: &str) -> String {
    let mut ch = s.chars();
    match ch.next() {
        None => String::new(),
        Some(f) => f.to_uppercase().collect::<String>() + ch.as_str(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::demo_snapshot;

    fn make_commit(sha: &str, parents: &[&str], ts: i64, subject: &str) -> GitCommit {
        GitCommit {
            sha: sha.into(),
            short_sha: sha.chars().take(7).collect(),
            parents: parents.iter().map(|s| (*s).into()).collect(),
            ts_unix: ts,
            author: "Edward".into(),
            subject: subject.into(),
            refs: vec![],
        }
    }

    #[test]
    fn rich_multi_branch_with_merge_handoff_worktrees_and_consults_projects_cleanly() {
        let mut git = GitFacts::default();
        git.available = true;
        git.default_branch = Some("main".into());
        git.default_tip = Some("9917a64000".into());
        git.head_branch = Some("main".into());
        git.head_sha = Some("9917a64000".into());

        let commits = [
            make_commit("8d99b3c000", &[], 1000, "Base M7 planning"),
            make_commit("f71cc0c000", &["8d99b3c000"], 1100, "Windows proof 1"),
            make_commit("4cb4f85000", &["f71cc0c000"], 1200, "Windows proof 2"),
            make_commit("ef62a29000", &["4cb4f85000"], 1300, "Windows proof 3"),
            make_commit("d9a6ec1000", &["ef62a29000"], 1400, "Windows regressions"),
            make_commit("e559fdd000", &["8d99b3c000"], 1405, "Approved M7 plan & specs"),
            make_commit("9917a64000", &["d9a6ec1000", "e559fdd000"], 1500, "Merge plan with implementation"),
            make_commit("c4b94b5000", &["9917a64000"], 1600, "Fedora fix 1"),
            make_commit("449b600000", &["c4b94b5000"], 1700, "Fedora fix 2"),
            make_commit("c12395b000", &["449b600000"], 1800, "Fedora benchmark"),
            make_commit("f9b03ad000", &["c12395b000"], 1900, "Fedora Stage 2 measurements"),
        ];
        for c in commits {
            git.short_to_full.insert(c.short_sha.clone(), c.sha.clone());
            git.commits.insert(c.sha.clone(), c);
        }
        git.branches = vec![
            GitBranchRef { name: "fix/m7-fedora".into(), sha: "f9b03ad000".into(), ts_unix: 1900, subject: "Fedora Stage 2".into() },
            GitBranchRef { name: "main".into(), sha: "9917a64000".into(), ts_unix: 1500, subject: "Merge".into() },
        ];

        let mut db = DbFacts::default();
        db.handoffs = vec![
            DbHandoff {
                id: "ho1".into(), created_by: "codex".into(), source_os: "windows".into(), machine_label: "windows-11".into(),
                title: "Win 11 checkpoint".into(), summary: "Done on Win 11".into(), needs_human: None, git_branch: Some("main".into()),
                git_commit_sha: Some("9917a64000".into()), files_touched: vec![], blockers: vec![], next_steps: vec![],
                status: "picked_up".into(), created_at: "2027-01-01T20:00:00Z".into(), ts_unix: 1500,
            },
            DbHandoff {
                id: "ho2".into(), created_by: "codex".into(), source_os: "linux".into(), machine_label: "fedora-45".into(),
                title: "Fedora pickup".into(), summary: "Validating on Fedora".into(), needs_human: None, git_branch: Some("fix/m7-fedora".into()),
                git_commit_sha: Some("9917a64000".into()), files_touched: vec![], blockers: vec![], next_steps: vec!["Run soak".into()],
                status: "open".into(), created_at: "2027-01-01T22:00:00Z".into(), ts_unix: 1600,
            },
        ];
        db.jobs = vec![
            DbJob {
                id: "job_wt1".into(), requested_by: "codex".into(), target_agent: "claude".into(),
                job_type: "workspace_edit".into(), status: "failed".into(), task_id: None, model: None,
                prompt: "Fix DSP".into(), result_summary: None, error_message: Some("exit 1".into()),
                base_sha: Some("9917a64000".into()), worktree_path: None, worktree_branch: Some("sift/job_wt1".into()),
                worktree_commit_sha: None, worktree_status: Some("failed_preserved".into()), changed_files: vec![],
                diff_summary: None, diff_patch: None, verify_status: None, machine_label: Some("fedora-45".into()),
                created_at: "2027-01-01T22:18:00Z".into(), ts_unix: 1650,
            },
            DbJob {
                id: "job_c1".into(), requested_by: "codex".into(), target_agent: "claude".into(),
                job_type: "read_only_review".into(), status: "completed".into(), task_id: None, model: Some("claude-opus".into()),
                prompt: "Check".into(), result_summary: Some("Looks solid".into()), error_message: None,
                base_sha: None, worktree_path: None, worktree_branch: None, worktree_commit_sha: None, worktree_status: None,
                changed_files: vec![], diff_summary: None, diff_patch: None, verify_status: None, machine_label: Some("fedora-45".into()),
                created_at: "2027-01-01T23:00:00Z".into(), ts_unix: 1750,
            },
        ];

        let snap = demo_snapshot();
        let g = build_live_graph_from_facts("tecton07-plugin".into(), PathBuf::from("/tmp/nonexistent"), &snap, &db, &git);

        assert!(!g.is_demo);
        assert!(g.strands.len() >= 4, "expected Trunk + Merged branch + Active branch + Worktree, got {}", g.strands.len());
        assert!(!g.edges.is_empty(), "expected real Fork/Merge/Along DAG edges");
        assert_eq!(g.handoff_gates.len(), 1, "expected 1 real Win 11 -> Fedora 45 OS handoff gate");
        assert!(!g.consult_arches.is_empty(), "expected grouped peer consult arch");
        // Verify all edges move strictly forward in u!
        let u_map: HashMap<&str, f32> = g.stations.iter().map(|s| (s.id.as_str(), s.u)).collect();
        for e in &g.edges {
            let uf = u_map[e.from_station_id.as_str()];
            let ut = u_map[e.to_station_id.as_str()];
            assert!(ut > uf, "edge {} -> {} did not advance horizontally ({uf} -> {ut})", e.from_station_id, e.to_station_id);
        }
        // Verify Macro rows are NOT collapsed onto a single flat row!
        let distinct_rows: HashSet<i8> = g.strands.iter().map(|s| s.macro_row).collect();
        assert!(distinct_rows.len() >= 3, "expected >=3 distinct macro terrace rows, got {distinct_rows:?}");
    }

    #[test]
    fn fresh_empty_workspace_never_falls_back_to_tecton07_demo() {
        let mut snap = demo_snapshot();
        snap.is_demo = false;
        snap.strips.clear();
        let db = DbFacts::default();
        let git = GitFacts::default();
        let g = build_live_graph_from_facts("fresh-app".into(), PathBuf::from("/tmp/fresh-app"), &snap, &db, &git);
        assert!(!g.is_demo);
        assert_eq!(g.project_name, "fresh-app");
        assert_eq!(g.strands.len(), 1);
    }

    #[test]
    fn full_lifespan_macro_always_spans_root_commit_to_now_with_tags() {
        let mut git = GitFacts::default();
        git.available = true;
        git.default_branch = Some("main".into());
        let mut prev: Option<String> = None;
        for i in 0..120usize {
            let sha = format!("{:07x}000", 0x1000000 + i);
            let parents: Vec<String> = prev.iter().cloned().collect();
            let c = GitCommit {
                sha: sha.clone(),
                short_sha: sha.chars().take(7).collect(),
                parents,
                ts_unix: 1_797_800_000 + (i as i64) * 3600,
                author: "Edward".into(),
                subject: if i == 0 { "Initial repo commit".into() } else { format!("Commit {i}") },
                refs: vec![],
            };
            git.mainline_shas.push(sha.clone());
            git.short_to_full.insert(c.short_sha.clone(), sha.clone());
            git.commits.insert(sha.clone(), c);
            prev = Some(sha);
        }
        let tip = git.mainline_shas.last().unwrap().clone();
        git.default_tip = Some(tip.clone());
        git.head_branch = Some("main".into());
        git.head_sha = Some(tip.clone());
        let tag_sha = git.mainline_shas[18].clone();
        git.tags.push(GitTagRef {
            name: "v1.0.0".into(),
            sha: tag_sha,
            ts_unix: 1_797_800_000 + 18 * 3600,
            subject: "First release".into(),
            is_archive: false,
        });
        git.branches.push(GitBranchRef {
            name: "main".into(),
            sha: tip,
            ts_unix: 1_797_800_000 + 120 * 3600,
            subject: "Latest".into(),
        });

        let snap = demo_snapshot();
        let db = DbFacts::default();
        let g = build_live_graph_from_facts("full-span".into(), PathBuf::from("/tmp/none"), &snap, &db, &git);

        let root_short = git.mainline_shas[0].chars().take(7).collect::<String>();
        assert!(
            g.stations.iter().any(|s| s.sha.as_deref() == Some(root_short.as_str()) && s.label.starts_with("Init")),
            "Macro timeline MUST begin at the repo root commit {root_short}!"
        );
        assert!(
            g.stations.iter().any(|s| s.label == "Tag v1.0.0"),
            "Release tag v1.0.0 should appear as a milestone landmark on the full timeline!"
        );
        assert!(g.macro_story.contains("120 mainline commits"), "macro story should report full 120 commits, got: {}", g.macro_story);
    }

    #[test]
    fn actor_from_str_recognizes_opencode() {
        assert_eq!(actor_from_str("opencode"), ActorKey::OpenCode);
        assert_eq!(actor_from_str("OpenCode CLI"), ActorKey::OpenCode);
        assert_eq!(actor_from_str("oc"), ActorKey::OpenCode);
        assert_eq!(actor_from_str("agy"), ActorKey::Antigravity);
    }
}
