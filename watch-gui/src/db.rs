use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::path::{Path, PathBuf};

use chrono::{Local, Utc};
use rusqlite::{Connection, OpenFlags};

use crate::docs::{DocLink, extract_md_links};
use crate::model::{
    ActorKey, AgentPresence, DigestRow, EvidencePreview, ReviewDigest, Stage, StageState,
    ThreadStrip, Tone, TreeNode, WatchSnapshot, WorkspaceInfo, full_local_ts, parse_unified_diff,
    short_ts,
};
use crate::paths::{SiftPaths, read_sync_state, read_worker_status};

#[derive(Debug, Clone)]
struct RawThread {
    id: String,
    workspace_id: String,
    title: String,
    created_by: String,
    updated_at: String,
}

#[derive(Debug, Clone)]
struct RawMessage {
    id: String,
    thread_id: String,
    parent_message_id: Option<String>,
    sender: String,
    subject: Option<String>,
    body: String,
    priority: String,
    kind: String,
    created_at: String,
}

#[derive(Debug, Clone)]
struct RawTask {
    id: String,
    workspace_id: String,
    title: String,
    description: String,
    status: String,
    priority: String,
    created_by: String,
    owner: Option<String>,
    blocked_reason: Option<String>,
    updated_at: String,
}

#[derive(Debug, Clone)]
struct RawJob {
    id: String,
    workspace_id: String,
    requested_by: String,
    target_agent: String,
    job_type: String,
    status: String,
    thread_id: Option<String>,
    task_id: Option<String>,
    model: Option<String>,
    effort: Option<String>,
    prompt: String,
    result_summary: Option<String>,
    error_message: Option<String>,
    worktree_branch: Option<String>,
    worktree_status: Option<String>,
    changed_files: Vec<String>,
    diff_summary: Option<String>,
    diff_patch: Option<String>,
    verify_command: Option<String>,
    verify_exit_code: Option<i64>,
    verify_status: Option<String>,
    verify_output: Option<String>,
    reviewed_edit_job_id: Option<String>,
    updated_at: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
struct RawReview {
    id: String,
    workspace_id: String,
    thread_id: String,
    requested_by: String,
    title: String,
    problem_statement: String,
    reviewers: Vec<String>,
    visibility_state: String,
    status: String,
    updated_at: String,
}

#[derive(Debug, Clone)]
struct RawSubmission {
    review_request_id: String,
    reviewer: String,
    verdict: String,
    severity: String,
    summary: String,
    file_refs: Vec<String>,
    confidence: f64,
    updated_at: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
struct RawObjection {
    id: String,
    workspace_id: String,
    thread_id: String,
    raised_by: String,
    severity: String,
    summary: String,
    rationale: String,
    status: String,
    updated_at: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
struct RawEscalation {
    id: String,
    workspace_id: String,
    thread_id: String,
    escalated_by: String,
    title: String,
    summary: String,
    priority: String,
    status: String,
    updated_at: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
struct RawHandoff {
    id: String,
    workspace_id: String,
    created_by: String,
    target_agent: Option<String>,
    source_os: Option<String>,
    machine_label: Option<String>,
    title: String,
    summary: String,
    git_branch: Option<String>,
    thread_id: Option<String>,
    status: String,
    created_at: String,
}

#[derive(Debug, Clone)]
struct RawLease {
    id: String,
    workspace_id: String,
    file_path: String,
    owner: String,
    purpose: String,
    acquired_at: String,
    expires_at: String,
}

#[derive(Debug, Clone)]
struct RawDecision {
    id: String,
    workspace_id: String,
    title: String,
    status: String,
    summary: String,
    rationale: String,
    proposed_by: String,
    approved_by: Option<String>,
    created_at: String,
}

#[derive(Debug, Clone)]
struct RawEvidence {
    id: String,
    workspace_id: String,
    author: String,
    kind: String,
    title: String,
    content: String,
    line_count: i64,
    source_os: Option<String>,
    machine_label: Option<String>,
    thread_id: Option<String>,
    task_id: Option<String>,
    created_at: String,
}

fn parse_json_strings(raw: &str) -> Vec<String> {
    serde_json::from_str::<Vec<serde_json::Value>>(raw)
        .unwrap_or_default()
        .into_iter()
        .filter_map(|v| {
            if let Some(s) = v.as_str() {
                Some(s.to_string())
            } else if let Some(obj) = v.as_object() {
                obj.get("path")
                    .and_then(|p| p.as_str())
                    .map(|s| s.to_string())
            } else {
                None
            }
        })
        .collect()
}

fn truncate_str(s: &str, max_chars: usize) -> String {
    let clean = s.replace('\r', "").replace('\n', " ");
    let trimmed = clean.trim();
    if trimmed.chars().count() <= max_chars {
        trimmed.to_string()
    } else {
        let mut out: String = trimmed.chars().take(max_chars.saturating_sub(1)).collect();
        out.push('…');
        out
    }
}

fn preview_lines(content: &str, max_lines: usize, max_chars: usize) -> String {
    let mut out = String::new();
    for (idx, line) in content.lines().take(max_lines).enumerate() {
        if idx > 0 {
            out.push('\n');
        }
        if out.len() + line.len() > max_chars {
            let rem = max_chars.saturating_sub(out.len());
            out.extend(line.chars().take(rem));
            out.push('…');
            break;
        }
        out.push_str(line);
    }
    out
}

fn short_os_badge(source_os: Option<&str>, machine_label: Option<&str>) -> Option<String> {
    let src = machine_label
        .or(source_os)
        .unwrap_or("")
        .to_ascii_lowercase();
    if src.is_empty() {
        return Some("Handoff".into());
    }
    let src_tag = if src.contains("fedora") || src.contains("linux") {
        "Lin"
    } else if src.contains("win") {
        "Win"
    } else if src.contains("darwin") || src.contains("mac") {
        "Mac"
    } else {
        "OS"
    };
    let cur_tag = if cfg!(windows) {
        "Win"
    } else if cfg!(target_os = "macos") {
        "Mac"
    } else {
        "Lin"
    };
    if src_tag != cur_tag {
        Some(format!("{}→{}", src_tag, cur_tag))
    } else {
        Some(format!("{} Handoff", src_tag))
    }
}

fn sev_rank(sev: &str) -> u8 {
    match sev.to_ascii_lowercase().as_str() {
        "blocker" => 4,
        "critical" => 3,
        "major" => 2,
        "minor" => 1,
        _ => 0,
    }
}

fn compute_digest(subs: &[RawSubmission]) -> Option<ReviewDigest> {
    if subs.is_empty() {
        return None;
    }
    let mut non_abstain = Vec::new();
    let mut conf_min = 1.0_f64;
    let mut conf_max = 0.0_f64;
    let mut path_reviewers: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut rows = Vec::with_capacity(subs.len());

    for s in subs {
        if s.verdict != "abstain" {
            non_abstain.push(s.verdict.as_str());
        }
        conf_min = conf_min.min(s.confidence);
        conf_max = conf_max.max(s.confidence);
        for f in &s.file_refs {
            let norm = f.replace('\\', "/").trim().to_string();
            if !norm.is_empty() {
                path_reviewers
                    .entry(norm)
                    .or_default()
                    .insert(s.reviewer.clone());
            }
        }
        rows.push(DigestRow {
            reviewer: s.reviewer.clone(),
            actor_key: ActorKey::from_actor(&s.reviewer),
            verdict: s.verdict.clone(),
            severity: s.severity.clone(),
            confidence: s.confidence,
            note: truncate_str(&s.summary, 90),
        });
    }

    let approve_set = ["approve", "approve_with_comments"];
    let change_set = ["request_changes", "reject"];
    let (outcome, is_split) = if subs.len() == 1 {
        ("SINGLE SUBMISSION", false)
    } else if non_abstain.is_empty() {
        ("ABSTAINED", false)
    } else if non_abstain.iter().all(|v| approve_set.contains(v)) {
        ("UNANIMOUS APPROVE", false)
    } else if non_abstain.iter().all(|v| change_set.contains(v)) {
        ("UNANIMOUS CHANGES", false)
    } else if non_abstain.iter().all(|v| *v == "needs_discussion") {
        ("NEEDS DISCUSSION", false)
    } else {
        ("SPLIT VERDICT", true)
    };

    let hotspot = path_reviewers
        .into_iter()
        .filter(|(_, revs)| revs.len() >= 2)
        .max_by_key(|(_, revs)| revs.len())
        .map(|(path, _)| path);

    let spread_pts = ((conf_max - conf_min) * 100.0).round() as i64;
    let spread = format!(
        "{} pts ({:.0}%-{:.0}%)",
        spread_pts,
        conf_min * 100.0,
        conf_max * 100.0
    );

    Some(ReviewDigest {
        outcome: outcome.to_string(),
        is_split,
        hotspot,
        spread,
        rows,
    })
}

fn plain_job_status(job: &RawJob, peer: Option<&RawJob>) -> (String, String, Tone, Stage, Stage, Stage, bool) {
    let edit_stage = if job.job_type == "workspace_edit" {
        match job.status.as_str() {
            "running" | "queued" => Stage::new(
                "EDIT",
                StageState::Warn,
                format!("{} · {}", ActorKey::from_actor(&job.target_agent).short_label(&job.target_agent), job.status),
            ),
            "failed" => Stage::new("EDIT", StageState::Err, "Failed"),
            _ => {
                let n = job.changed_files.len();
                let lbl = if n > 0 {
                    format!(
                        "{} · {} file{}",
                        ActorKey::from_actor(&job.target_agent).short_label(&job.target_agent),
                        n,
                        if n == 1 { "" } else { "s" }
                    )
                } else {
                    format!(
                        "{} · done",
                        ActorKey::from_actor(&job.target_agent).short_label(&job.target_agent)
                    )
                };
                Stage::new("EDIT", StageState::Done, lbl)
            }
        }
    } else {
        Stage::new("EDIT", StageState::Skip, "—")
    };

    let checks_stage = match job.verify_status.as_deref() {
        Some("passed") => Stage::new("CHECKS", StageState::Ok, "✓ passed"),
        Some("failed") => Stage::new("CHECKS", StageState::Err, "✗ failed"),
        Some("running") => Stage::new("CHECKS", StageState::Warn, "Running"),
        _ if job.verify_command.is_some() => Stage::new("CHECKS", StageState::Warn, "Pending"),
        _ => Stage::new("CHECKS", StageState::Skip, "—"),
    };

    let review_stage = if let Some(pr) = peer {
        let short = ActorKey::from_actor(&pr.target_agent).short_label(&pr.target_agent);
        let summary_up = pr.result_summary.as_deref().unwrap_or("").to_ascii_uppercase();
        if pr.status == "running" || pr.status == "queued" {
            Stage::new("REVIEW", StageState::Warn, format!("{} · {}", short, pr.status))
        } else if pr.status == "failed" || summary_up.contains("REQUEST_CHANGES") || summary_up.contains("REJECT") {
            Stage::new("REVIEW", StageState::Err, format!("{} · Changes", short))
        } else if summary_up.contains("APPROVE") {
            Stage::new("REVIEW", StageState::Ok, format!("{} · Approve", short))
        } else {
            Stage::new("REVIEW", StageState::Done, format!("{} · Done", short))
        }
    } else {
        Stage::new("REVIEW", StageState::Skip, "—")
    };

    // Crucial Opus nuance: worktree_status == "ready_for_review" is set even if verify failed!
    let wt = job.worktree_status.as_deref().unwrap_or("");
    let verify_failed = job.verify_status.as_deref() == Some("failed");
    let verify_passed = job.verify_status.as_deref() == Some("passed");

    if job.status == "failed" {
        (
            "Job failed — inspect error".into(),
            "FAILED".into(),
            Tone::Err,
            edit_stage,
            checks_stage,
            review_stage,
            true,
        )
    } else if wt == "ready_for_review" && verify_failed {
        (
            "Checks failed — do not merge yet".into(),
            "CHK FAIL".into(),
            Tone::Err,
            edit_stage,
            checks_stage,
            review_stage,
            true,
        )
    } else if wt == "ready_for_review" && verify_passed {
        (
            "Ready for your decision".into(),
            "MERGE?".into(),
            Tone::Ok,
            edit_stage,
            checks_stage,
            review_stage,
            true,
        )
    } else if wt == "ready_for_review" {
        (
            "Ready for review (unverified)".into(),
            "MERGE?".into(),
            Tone::Warn,
            edit_stage,
            checks_stage,
            review_stage,
            true,
        )
    } else if wt == "merged" {
        (
            "Merged to workspace".into(),
            "MERGED".into(),
            Tone::Ok,
            edit_stage,
            checks_stage,
            review_stage,
            false,
        )
    } else if job.status == "running" {
        (
            format!("{} is actively running", job.target_agent),
            "RUN".into(),
            Tone::Info,
            edit_stage,
            checks_stage,
            review_stage,
            false,
        )
    } else if job.status == "queued" {
        (
            format!("Queued for {}", job.target_agent),
            "QUEUED".into(),
            Tone::Muted,
            edit_stage,
            checks_stage,
            review_stage,
            false,
        )
    } else {
        (
            format!("Completed by {}", job.target_agent),
            "DONE".into(),
            Tone::Ok,
            edit_stage,
            checks_stage,
            review_stage,
            false,
        )
    }
}

fn job_to_nodes(job: &RawJob, base_depth: u8, peer: Option<&RawJob>) -> Vec<TreeNode> {
    let mut nodes = Vec::new();
    let is_edit = job.job_type == "workspace_edit";
    let (diff_header, diff_lines) = job
        .diff_patch
        .as_deref()
        .map(|p| parse_unified_diff(p, 18))
        .unwrap_or((None, vec![]));

    let kind = if is_edit {
        "EDIT"
    } else if job.reviewed_edit_job_id.is_some() {
        "REVIEW"
    } else {
        "JOB"
    };
    let tone = match job.status.as_str() {
        "failed" => Tone::Err,
        "running" | "queued" => Tone::Info,
        _ if is_edit => Tone::Purp,
        _ => Tone::Ok,
    };

    let headline = if is_edit {
        let br = job.worktree_branch.as_deref().unwrap_or(&job.id);
        let files_txt = if !job.changed_files.is_empty() {
            format!("{} file(s) on {}", job.changed_files.len(), br)
        } else {
            format!("{} ({})", br, job.status)
        };
        if let Some(ds) = &job.diff_summary {
            format!("{} — {}", files_txt, truncate_str(ds, 65))
        } else {
            files_txt
        }
    } else {
        truncate_str(
            job.result_summary
                .as_deref()
                .or(job.error_message.as_deref())
                .unwrap_or(&job.prompt),
            92,
        )
    };

    let mut body = String::new();
    if let Some(m) = &job.model {
        body.push_str(&format!(
            "Model: {}{}\n",
            m,
            job.effort
                .as_deref()
                .map(|e| format!(" ({})", e))
                .unwrap_or_default()
        ));
    }
    if let Some(sum) = &job.result_summary {
        body.push_str(sum);
    } else if let Some(err) = &job.error_message {
        body.push_str(err);
    } else {
        body.push_str(&truncate_str(&job.prompt, 260));
    }

    let cli_hint = if is_edit && job.worktree_status.as_deref() == Some("ready_for_review") {
        format!("sift worker diff {} ; sift worker merge {}", job.id, job.id)
    } else {
        format!("sift worker jobs --status {}", job.status)
    };

    nodes.push(TreeNode {
        id: format!("job:{}", job.id),
        depth: base_depth,
        ts: short_ts(&job.updated_at),
        actor: job.target_agent.clone(),
        actor_key: ActorKey::from_actor(&job.target_agent),
        kind: kind.to_string(),
        tone,
        headline,
        body,
        cli_hint: cli_hint.clone(),
        diff_header,
        diff_lines,
        digest: None,
        evidence: None,
        doc_links: vec![],
        is_unread: job.worktree_status.as_deref() == Some("ready_for_review") || job.status == "failed",
    });

    // Verification child node if verify_command was run
    if let Some(vstat) = &job.verify_status {
        let vtone = match vstat.as_str() {
            "passed" => Tone::Ok,
            "failed" => Tone::Err,
            _ => Tone::Warn,
        };
        let vcmd = job.verify_command.as_deref().unwrap_or("verify_command");
        let exit_str = job
            .verify_exit_code
            .map(|c| format!("exit {}", c))
            .unwrap_or_else(|| vstat.clone());
        let ev = job.verify_output.as_deref().filter(|s| !s.trim().is_empty()).map(|out| {
            EvidencePreview {
                id: format!("verify:{}", &job.id.chars().take(10).collect::<String>()),
                title: truncate_str(vcmd, 42),
                kind: "verify_output".into(),
                os: "worktree".into(),
                line_count: out.lines().count() as i64,
                content_preview: preview_lines(out, 10, 520),
            }
        });
        nodes.push(TreeNode {
            id: format!("verify:{}", job.id),
            depth: base_depth.saturating_add(1),
            ts: short_ts(&job.updated_at),
            actor: "worker".into(),
            actor_key: ActorKey::Worker,
            kind: "VERIFY".into(),
            tone: vtone,
            headline: format!("Verification {} ({}) — {}", vstat.to_uppercase(), exit_str, truncate_str(vcmd, 56)),
            body: format!("Command: {}\nStatus: {} ({})", vcmd, vstat, exit_str),
            cli_hint: cli_hint.clone(),
            diff_header: None,
            diff_lines: vec![],
            digest: None,
            evidence: ev,
            doc_links: vec![],
            is_unread: vstat == "failed",
        });
    }

    // Automated 1-hop peer review child node
    if let Some(pr) = peer {
        let pr_sum = pr
            .result_summary
            .as_deref()
            .or(pr.error_message.as_deref())
            .unwrap_or("Peer review pending");
        let pr_up = pr_sum.to_ascii_uppercase();
        let pr_tone = if pr.status == "failed" || pr_up.contains("REQUEST_CHANGES") || pr_up.contains("REJECT") {
            Tone::Err
        } else if pr.status == "running" || pr.status == "queued" {
            Tone::Info
        } else {
            Tone::Ok
        };
        nodes.push(TreeNode {
            id: format!("job:{}", pr.id),
            depth: base_depth.saturating_add(1),
            ts: short_ts(&pr.updated_at),
            actor: pr.target_agent.clone(),
            actor_key: ActorKey::from_actor(&pr.target_agent),
            kind: "REVIEW".into(),
            tone: pr_tone,
            headline: format!("Automated peer review → {}", truncate_str(pr_sum, 72)),
            body: pr_sum.to_string(),
            cli_hint,
            diff_header: None,
            diff_lines: vec![],
            digest: None,
            evidence: None,
            doc_links: vec![],
            is_unread: pr.status == "completed",
        });
    }

    nodes
}

/// Open `sift.db` strictly read-only, query everything in a single fast burst, and drop the handle immediately.
pub fn load_snapshot(paths: &SiftPaths, selected_workspace_filter: Option<&str>) -> WatchSnapshot {
    let captured_at = Local::now().format("%-I:%M:%S %p").to_string();
    let (worker_pid, worker_alive) = read_worker_status(&paths.worker_pid_path());
    let sync = read_sync_state(&paths.sync_state_path());

    if !paths.db_path.exists() {
        return WatchSnapshot {
            captured_at,
            worker_pid,
            worker_alive,
            sync_gen: sync.generation,
            sync_action: sync.last_action,
            db_error: Some(format!("Database not found: {}", paths.db_path.display())),
            ..Default::default()
        };
    }

    let raw_result = query_raw_tables(&paths.db_path, selected_workspace_filter);
    match raw_result {
        Err(err) => WatchSnapshot {
            captured_at,
            worker_pid,
            worker_alive,
            sync_gen: sync.generation,
            sync_action: sync.last_action,
            db_error: Some(err),
            ..Default::default()
        },
        Ok(raw) => build_snapshot(raw, captured_at, worker_pid, worker_alive, sync.generation, sync.last_action),
    }
}

struct RawDatabaseDump {
    workspaces: Vec<WorkspaceInfo>,
    selected_workspace_id: Option<String>,
    active_agents: Vec<AgentPresence>,
    threads: Vec<RawThread>,
    messages: Vec<RawMessage>,
    tasks: Vec<RawTask>,
    jobs: Vec<RawJob>,
    reviews: Vec<RawReview>,
    submissions: Vec<RawSubmission>,
    objections: Vec<RawObjection>,
    escalations: Vec<RawEscalation>,
    handoffs: Vec<RawHandoff>,
    leases: Vec<RawLease>,
    decisions: Vec<RawDecision>,
    evidence: Vec<RawEvidence>,
}

fn resolve_workspace_id_from_list(workspaces: &[WorkspaceInfo], filter: Option<&str>) -> Option<String> {
    let f = filter?.trim();
    if f.is_empty() || f.eq_ignore_ascii_case("all") {
        return None;
    }
    let f_lower = f.to_ascii_lowercase();
    // Exact ID match
    if let Some(ws) = workspaces.iter().find(|w| w.workspace_id == f) {
        return Some(ws.workspace_id.clone());
    }
    // Exact project name match (case-insensitive)
    if let Some(ws) = workspaces.iter().find(|w| w.project_name.to_ascii_lowercase() == f_lower) {
        return Some(ws.workspace_id.clone());
    }
    // Canonical path match or suffix match
    let norm_f = f.replace('\\', "/").trim_end_matches('/').to_ascii_lowercase();
    if let Some(ws) = workspaces.iter().find(|w| {
        let wp = w.workspace_path.replace('\\', "/").trim_end_matches('/').to_ascii_lowercase();
        wp == norm_f || wp.ends_with(&format!("/{}", norm_f))
    }) {
        return Some(ws.workspace_id.clone());
    }
    None
}

fn query_raw_tables(db_path: &Path, selected_workspace_filter: Option<&str>) -> Result<RawDatabaseDump, String> {
    // Strictly read-only handle; dropped immediately when this function returns!
    let conn = Connection::open_with_flags(
        db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .map_err(|e| format!("Failed to open {} read-only: {}", db_path.display(), e))?;

    let _ = conn.execute_batch("PRAGMA query_only = ON; PRAGMA busy_timeout = 1000;");

    let mut workspaces = Vec::new();
    {
        let mut stmt = conn
            .prepare("SELECT workspace_id, project_name, workspace_path FROM workspaces ORDER BY updated_at DESC")
            .map_err(|e| format!("Query workspaces failed: {}", e))?;
        let rows = stmt
            .query_map([], |r| {
                Ok(WorkspaceInfo {
                    workspace_id: r.get(0)?,
                    project_name: r.get(1)?,
                    workspace_path: r.get(2)?,
                })
            })
            .map_err(|e| e.to_string())?;
        for r in rows.flatten() {
            workspaces.push(r);
        }
    }

    let selected_workspace_id = resolve_workspace_id_from_list(&workspaces, selected_workspace_filter);
    let ws_clause = |col: &str| -> String {
        if selected_workspace_id.is_some() {
            format!("WHERE {} = ?1", col)
        } else {
            String::new()
        }
    };

    // Active agents (latest heartbeat per agent_id)
    let mut active_agents = Vec::new();
    let mut seen_agents = HashSet::new();
    {
        let sql = format!(
            "SELECT agent_id, status, last_heartbeat_at FROM agent_sessions {} ORDER BY last_heartbeat_at DESC LIMIT 30",
            ws_clause("workspace_id")
        );
        if let Ok(mut stmt) = conn.prepare(&sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<AgentPresence> {
                let agent_id: String = r.get(0)?;
                Ok(AgentPresence {
                    actor_key: ActorKey::from_actor(&agent_id),
                    agent_id,
                    status: r.get(1)?,
                    last_heartbeat: short_ts(&r.get::<_, String>(2)?),
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                for a in rows.flatten() {
                    if seen_agents.insert(a.agent_id.clone()) {
                        active_agents.push(a);
                    }
                }
            }
        }
    }

    // Threads
    let mut threads = Vec::new();
    {
        let sql = format!(
            "SELECT id, workspace_id, title, created_by, updated_at FROM threads {} ORDER BY updated_at DESC LIMIT 40",
            ws_clause("workspace_id")
        );
        if let Ok(mut stmt) = conn.prepare(&sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawThread> {
                Ok(RawThread {
                    id: r.get(0)?,
                    workspace_id: r.get(1)?,
                    title: r.get(2)?,
                    created_by: r.get(3)?,
                    updated_at: r.get(4)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                threads.extend(rows.flatten());
            }
        }
    }

    // Messages (only visible messages; never leak sealed blind-review submission messages!)
    let mut messages = Vec::new();
    {
        let sql = if selected_workspace_id.is_some() {
            "SELECT id, thread_id, parent_message_id, sender, subject, body, priority, kind, created_at \
             FROM messages WHERE workspace_id = ?1 AND visibility_state = 'visible' ORDER BY created_at ASC LIMIT 250"
        } else {
            "SELECT id, thread_id, parent_message_id, sender, subject, body, priority, kind, created_at \
             FROM messages WHERE visibility_state = 'visible' ORDER BY created_at ASC LIMIT 250"
        };
        if let Ok(mut stmt) = conn.prepare(sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawMessage> {
                Ok(RawMessage {
                    id: r.get(0)?,
                    thread_id: r.get(1)?,
                    parent_message_id: r.get(2)?,
                    sender: r.get(3)?,
                    subject: r.get(4)?,
                    body: r.get(5)?,
                    priority: r.get(6)?,
                    kind: r.get(7)?,
                    created_at: r.get(8)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                messages.extend(rows.flatten());
            }
        }
    }

    // Open / active tasks
    let mut tasks = Vec::new();
    {
        let sql = if selected_workspace_id.is_some() {
            "SELECT id, workspace_id, title, description, status, priority, created_by, owner, blocked_reason, updated_at \
             FROM tasks WHERE workspace_id = ?1 AND status NOT IN ('completed', 'cancelled') ORDER BY updated_at DESC LIMIT 40"
        } else {
            "SELECT id, workspace_id, title, description, status, priority, created_by, owner, blocked_reason, updated_at \
             FROM tasks WHERE status NOT IN ('completed', 'cancelled') ORDER BY updated_at DESC LIMIT 40"
        };
        if let Ok(mut stmt) = conn.prepare(sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawTask> {
                Ok(RawTask {
                    id: r.get(0)?,
                    workspace_id: r.get(1)?,
                    title: r.get(2)?,
                    description: r.get(3)?,
                    status: r.get(4)?,
                    priority: r.get(5)?,
                    created_by: r.get(6)?,
                    owner: r.get(7)?,
                    blocked_reason: r.get(8)?,
                    updated_at: r.get(9)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                tasks.extend(rows.flatten());
            }
        }
    }

    // Dispatch jobs (tolerant if older DB lacks v5 columns)
    let mut jobs = Vec::new();
    {
        let sql = format!(
            "SELECT id, workspace_id, requested_by, target_agent, job_type, status, thread_id, task_id, \
             model, effort, prompt, result_summary, error_message, worktree_branch, worktree_status, \
             changed_files_json, diff_summary, diff_patch, verify_command, verify_exit_code, verify_status, \
             verify_output, reviewed_edit_job_id, updated_at \
             FROM dispatch_jobs {} ORDER BY updated_at DESC LIMIT 40",
            ws_clause("workspace_id")
        );
        if let Ok(mut stmt) = conn.prepare(&sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawJob> {
                let changed_json: String = r.get::<_, Option<String>>(15)?.unwrap_or_else(|| "[]".into());
                Ok(RawJob {
                    id: r.get(0)?,
                    workspace_id: r.get(1)?,
                    requested_by: r.get(2)?,
                    target_agent: r.get(3)?,
                    job_type: r.get(4)?,
                    status: r.get(5)?,
                    thread_id: r.get(6)?,
                    task_id: r.get(7)?,
                    model: r.get(8)?,
                    effort: r.get(9)?,
                    prompt: r.get(10)?,
                    result_summary: r.get(11)?,
                    error_message: r.get(12)?,
                    worktree_branch: r.get(13)?,
                    worktree_status: r.get(14)?,
                    changed_files: parse_json_strings(&changed_json),
                    diff_summary: r.get(16)?,
                    diff_patch: r.get(17)?,
                    verify_command: r.get(18)?,
                    verify_exit_code: r.get(19)?,
                    verify_status: r.get(20)?,
                    verify_output: r.get(21)?,
                    reviewed_edit_job_id: r.get(22)?,
                    updated_at: r.get(23)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                jobs.extend(rows.flatten());
            }
        }
    }

    // Review requests
    let mut reviews = Vec::new();
    {
        let sql = format!(
            "SELECT id, workspace_id, thread_id, requested_by, title, problem_statement, reviewers_json, \
             visibility_state, status, updated_at FROM review_requests {} ORDER BY updated_at DESC LIMIT 30",
            ws_clause("workspace_id")
        );
        if let Ok(mut stmt) = conn.prepare(&sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawReview> {
                let rev_json: String = r.get(6)?;
                Ok(RawReview {
                    id: r.get(0)?,
                    workspace_id: r.get(1)?,
                    thread_id: r.get(2)?,
                    requested_by: r.get(3)?,
                    title: r.get(4)?,
                    problem_statement: r.get(5)?,
                    reviewers: parse_json_strings(&rev_json),
                    visibility_state: r.get(7)?,
                    status: r.get(8)?,
                    updated_at: r.get(9)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                reviews.extend(rows.flatten());
            }
        }
    }

    // Review submissions (redaction happens strictly when building UI nodes if review is sealed!)
    let mut submissions = Vec::new();
    {
        let sql = format!(
            "SELECT review_request_id, reviewer, verdict, severity, summary, file_refs_json, confidence, updated_at \
             FROM review_submissions {} ORDER BY updated_at ASC LIMIT 100",
            ws_clause("workspace_id")
        );
        if let Ok(mut stmt) = conn.prepare(&sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawSubmission> {
                let fjson: String = r.get(5)?;
                Ok(RawSubmission {
                    review_request_id: r.get(0)?,
                    reviewer: r.get(1)?,
                    verdict: r.get(2)?,
                    severity: r.get(3)?,
                    summary: r.get(4)?,
                    file_refs: parse_json_strings(&fjson),
                    confidence: r.get(6)?,
                    updated_at: r.get(7)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                submissions.extend(rows.flatten());
            }
        }
    }

    // Open objections
    let mut objections = Vec::new();
    {
        let sql = if selected_workspace_id.is_some() {
            "SELECT id, workspace_id, thread_id, raised_by, severity, summary, rationale, status, updated_at \
             FROM objections WHERE workspace_id = ?1 AND status = 'open' ORDER BY updated_at DESC LIMIT 30"
        } else {
            "SELECT id, workspace_id, thread_id, raised_by, severity, summary, rationale, status, updated_at \
             FROM objections WHERE status = 'open' ORDER BY updated_at DESC LIMIT 30"
        };
        if let Ok(mut stmt) = conn.prepare(sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawObjection> {
                Ok(RawObjection {
                    id: r.get(0)?,
                    workspace_id: r.get(1)?,
                    thread_id: r.get(2)?,
                    raised_by: r.get(3)?,
                    severity: r.get(4)?,
                    summary: r.get(5)?,
                    rationale: r.get(6)?,
                    status: r.get(7)?,
                    updated_at: r.get(8)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                objections.extend(rows.flatten());
            }
        }
    }

    // Open escalations
    let mut escalations = Vec::new();
    {
        let sql = if selected_workspace_id.is_some() {
            "SELECT id, workspace_id, thread_id, escalated_by, title, summary, priority, status, updated_at \
             FROM escalations WHERE workspace_id = ?1 AND status = 'open' ORDER BY updated_at DESC LIMIT 30"
        } else {
            "SELECT id, workspace_id, thread_id, escalated_by, title, summary, priority, status, updated_at \
             FROM escalations WHERE status = 'open' ORDER BY updated_at DESC LIMIT 30"
        };
        if let Ok(mut stmt) = conn.prepare(sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawEscalation> {
                Ok(RawEscalation {
                    id: r.get(0)?,
                    workspace_id: r.get(1)?,
                    thread_id: r.get(2)?,
                    escalated_by: r.get(3)?,
                    title: r.get(4)?,
                    summary: r.get(5)?,
                    priority: r.get(6)?,
                    status: r.get(7)?,
                    updated_at: r.get(8)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                escalations.extend(rows.flatten());
            }
        }
    }

    // Open handoffs (table added in v5)
    let mut handoffs = Vec::new();
    {
        let sql = if selected_workspace_id.is_some() {
            "SELECT id, workspace_id, created_by, target_agent, source_os, machine_label, title, summary, git_branch, thread_id, status, created_at \
             FROM handoffs WHERE workspace_id = ?1 AND status = 'open' ORDER BY created_at DESC LIMIT 20"
        } else {
            "SELECT id, workspace_id, created_by, target_agent, source_os, machine_label, title, summary, git_branch, thread_id, status, created_at \
             FROM handoffs WHERE status = 'open' ORDER BY created_at DESC LIMIT 20"
        };
        if let Ok(mut stmt) = conn.prepare(sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawHandoff> {
                Ok(RawHandoff {
                    id: r.get(0)?,
                    workspace_id: r.get(1)?,
                    created_by: r.get(2)?,
                    target_agent: r.get(3)?,
                    source_os: r.get(4)?,
                    machine_label: r.get(5)?,
                    title: r.get(6)?,
                    summary: r.get(7)?,
                    git_branch: r.get(8)?,
                    thread_id: r.get(9)?,
                    status: r.get(10)?,
                    created_at: r.get(11)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                handoffs.extend(rows.flatten());
            }
        }
    }

    // Active, non-expired file leases
    let mut leases = Vec::new();
    let now_iso = Utc::now().format("%Y-%m-%dT%H:%M:%SZ").to_string();
    {
        let sql = if selected_workspace_id.is_some() {
            "SELECT id, workspace_id, file_path, owner, purpose, acquired_at, expires_at \
             FROM file_leases WHERE workspace_id = ?1 AND status = 'active' AND expires_at > ?2 ORDER BY acquired_at DESC LIMIT 50"
        } else {
            "SELECT id, workspace_id, file_path, owner, purpose, acquired_at, expires_at \
             FROM file_leases WHERE status = 'active' AND expires_at > ?1 ORDER BY acquired_at DESC LIMIT 50"
        };
        if let Ok(mut stmt) = conn.prepare(sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawLease> {
                Ok(RawLease {
                    id: r.get(0)?,
                    workspace_id: r.get(1)?,
                    file_path: r.get(2)?,
                    owner: r.get(3)?,
                    purpose: r.get(4)?,
                    acquired_at: r.get(5)?,
                    expires_at: r.get(6)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid.as_str(), now_iso.as_str()], map_row)
            } else {
                stmt.query_map([now_iso.as_str()], map_row)
            };
            if let Ok(rows) = iter {
                leases.extend(rows.flatten());
            }
        }
    }

    // Decisions
    let mut decisions = Vec::new();
    {
        let sql = format!(
            "SELECT id, workspace_id, title, status, summary, rationale, proposed_by, approved_by, created_at \
             FROM decisions {} ORDER BY created_at DESC LIMIT 15",
            ws_clause("workspace_id")
        );
        if let Ok(mut stmt) = conn.prepare(&sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawDecision> {
                Ok(RawDecision {
                    id: r.get(0)?,
                    workspace_id: r.get(1)?,
                    title: r.get(2)?,
                    status: r.get(3)?,
                    summary: r.get(4)?,
                    rationale: r.get(5)?,
                    proposed_by: r.get(6)?,
                    approved_by: r.get(7)?,
                    created_at: r.get(8)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                decisions.extend(rows.flatten());
            }
        }
    }

    // Evidence snippets (table added in v6)
    let mut evidence = Vec::new();
    {
        let sql = format!(
            "SELECT id, workspace_id, author, kind, title, content, line_count, source_os, machine_label, thread_id, task_id, created_at \
             FROM evidence_snippets {} ORDER BY created_at DESC LIMIT 25",
            ws_clause("workspace_id")
        );
        if let Ok(mut stmt) = conn.prepare(&sql) {
            let map_row = |r: &rusqlite::Row<'_>| -> rusqlite::Result<RawEvidence> {
                Ok(RawEvidence {
                    id: r.get(0)?,
                    workspace_id: r.get(1)?,
                    author: r.get(2)?,
                    kind: r.get(3)?,
                    title: r.get(4)?,
                    content: r.get(5)?,
                    line_count: r.get(6)?,
                    source_os: r.get(7)?,
                    machine_label: r.get(8)?,
                    thread_id: r.get(9)?,
                    task_id: r.get(10)?,
                    created_at: r.get(11)?,
                })
            };
            let iter = if let Some(ref wid) = selected_workspace_id {
                stmt.query_map([wid], map_row)
            } else {
                stmt.query_map([], map_row)
            };
            if let Ok(rows) = iter {
                evidence.extend(rows.flatten());
            }
        }
    }

    // Explicit drop guarantees the SQLite handle is closed before snapshot assembly.
    drop(conn);

    Ok(RawDatabaseDump {
        workspaces,
        selected_workspace_id,
        active_agents,
        threads,
        messages,
        tasks,
        jobs,
        reviews,
        submissions,
        objections,
        escalations,
        handoffs,
        leases,
        decisions,
        evidence,
    })
}

fn build_snapshot(
    raw: RawDatabaseDump,
    captured_at: String,
    worker_pid: Option<u32>,
    worker_alive: bool,
    sync_gen: Option<i64>,
    sync_action: Option<String>,
) -> WatchSnapshot {
    let ws_names: HashMap<String, String> = raw
        .workspaces
        .iter()
        .map(|w| (w.workspace_id.clone(), w.project_name.clone()))
        .collect();
    let ws_paths: HashMap<String, PathBuf> = raw
        .workspaces
        .iter()
        .map(|w| (w.workspace_id.clone(), PathBuf::from(&w.workspace_path)))
        .collect();
    let project_name = |wid: &str| -> String {
        ws_names
            .get(wid)
            .cloned()
            .unwrap_or_else(|| wid.chars().take(8).collect())
    };
    let workspace_path_for = |wid: &str| -> PathBuf {
        ws_paths
            .get(wid)
            .cloned()
            .unwrap_or_else(|| PathBuf::from("."))
    };

    // Index peer review jobs by parent edit job ID
    let mut peer_by_edit: HashMap<String, RawJob> = HashMap::new();
    for j in &raw.jobs {
        if let Some(ref parent_id) = j.reviewed_edit_job_id {
            peer_by_edit.insert(parent_id.clone(), j.clone());
        }
    }

    // Index submissions by review_request_id
    let mut subs_by_review: HashMap<String, Vec<RawSubmission>> = HashMap::new();
    for s in &raw.submissions {
        subs_by_review
            .entry(s.review_request_id.clone())
            .or_default()
            .push(s.clone());
    }

    let mut claimed_jobs: HashSet<String> = HashSet::new();
    let mut claimed_reviews: HashSet<String> = HashSet::new();
    let mut claimed_objections: HashSet<String> = HashSet::new();
    let mut claimed_escalations: HashSet<String> = HashSet::new();
    let mut claimed_handoffs: HashSet<String> = HashSet::new();
    let mut claimed_evidence: HashSet<String> = HashSet::new();

    let mut strips: Vec<ThreadStrip> = Vec::new();

    // 1. Conversation Threads (with linked escalations, reviews, objections, jobs, handoffs, messages, evidence)
    for th in &raw.threads {
        let mut nodes: Vec<TreeNode> = Vec::new();
        let mut needs_you = false;
        let mut has_dispute = false;
        let mut is_handoff = false;
        let mut handoff_badge: Option<String> = None;
        let mut branch: Option<String> = None;
        let mut plain_status = "Active discussion thread".to_string();
        let mut status_badge = "THREAD".to_string();
        let mut status_tone = Tone::Info;
        let mut cli_hint = format!("sift thread {}", th.id);
        let mut latest_ts = th.updated_at.clone();

        let ask_stage = Stage::new(
            "ASK",
            StageState::Done,
            ActorKey::from_actor(&th.created_by).short_label(&th.created_by),
        );
        let mut edit_stage = Stage::new("EDIT", StageState::Skip, "—");
        let mut checks_stage = Stage::new("CHECKS", StageState::Skip, "—");
        let mut review_stage = Stage::new("REVIEW", StageState::Skip, "—");
        let mut you_stage = Stage::new("YOU", StageState::Skip, "Watch");

        // Linked escalations
        for esc in raw.escalations.iter().filter(|e| e.thread_id == th.id) {
            claimed_escalations.insert(esc.id.clone());
            needs_you = true;
            has_dispute = true;
            plain_status = "Escalated for human decision".into();
            status_badge = "DECIDE".into();
            status_tone = Tone::Err;
            cli_hint = format!("sift escalations resolve {} --resolution \"...\"", esc.id);
            you_stage = Stage::new("YOU", StageState::Action, "Decide");
            if esc.updated_at > latest_ts {
                latest_ts = esc.updated_at.clone();
            }
            nodes.push(TreeNode {
                id: format!("esc:{}", esc.id),
                depth: 0,
                ts: short_ts(&esc.updated_at),
                actor: esc.escalated_by.clone(),
                actor_key: ActorKey::from_actor(&esc.escalated_by),
                kind: "DECIDE".into(),
                tone: Tone::Err,
                headline: format!("Escalation ({}): {}", esc.priority, esc.title),
                body: esc.summary.clone(),
                cli_hint: cli_hint.clone(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: None,
                doc_links: vec![],
                is_unread: true,
            });
        }

        // Linked reviews (with strict sealed redaction!)
        for rev in raw.reviews.iter().filter(|r| r.thread_id == th.id) {
            claimed_reviews.insert(rev.id.clone());
            let subs = subs_by_review.get(&rev.id).cloned().unwrap_or_default();
            let sealed = rev.visibility_state == "sealed";
            if rev.updated_at > latest_ts {
                latest_ts = rev.updated_at.clone();
            }
            let r_cli = format!("sift reviews show {}", rev.id);
            if sealed {
                let submitted_count = subs.len();
                let total = rev.reviewers.len().max(submitted_count);
                review_stage = Stage::new(
                    "REVIEW",
                    StageState::Warn,
                    format!("Sealed {}/{}", submitted_count, total),
                );
                if status_badge == "THREAD" {
                    status_badge = "SEALED".into();
                    status_tone = Tone::Warn;
                    plain_status = format!("Blind review sealed ({}/{} submitted)", submitted_count, total);
                    cli_hint = r_cli.clone();
                }
                nodes.push(TreeNode {
                    id: format!("rev:{}", rev.id),
                    depth: 0,
                    ts: short_ts(&rev.updated_at),
                    actor: rev.requested_by.clone(),
                    actor_key: ActorKey::from_actor(&rev.requested_by),
                    kind: "SEALED".into(),
                    tone: Tone::Warn,
                    headline: format!(
                        "{} — Sealed blind review ({}/{} submitted; verdicts hidden)",
                        rev.title, submitted_count, total
                    ),
                    body: format!(
                        "Problem: {}\nReviewers: {}\nSubmissions are strictly hidden until revealed.",
                        rev.problem_statement,
                        rev.reviewers.join(", ")
                    ),
                    cli_hint: r_cli,
                    diff_header: None,
                    diff_lines: vec![],
                    digest: None,
                    evidence: None,
                    doc_links: vec![],
                    is_unread: false,
                });
            } else {
                let digest = compute_digest(&subs);
                let is_split = digest.as_ref().map(|d| d.is_split).unwrap_or(false);
                if is_split {
                    needs_you = true;
                    has_dispute = true;
                    status_badge = "SPLIT".into();
                    status_tone = Tone::Err;
                    plain_status = match digest.as_ref().and_then(|d| d.hotspot.as_ref()) {
                        Some(hs) => format!("Reviewers disagree · hotspot {}", hs),
                        None => "Reviewers disagree — split verdict".into(),
                    };
                    cli_hint = r_cli.clone();
                    review_stage = Stage::new("REVIEW", StageState::Err, format!("Split {}/{}", subs.len(), rev.reviewers.len().max(subs.len())));
                    you_stage = Stage::new("YOU", StageState::Action, "Review");
                } else {
                    let lbl = digest
                        .as_ref()
                        .map(|d| d.outcome.clone())
                        .unwrap_or_else(|| "Revealed".into());
                    review_stage = Stage::new(
                        "REVIEW",
                        if lbl.contains("APPROVE") { StageState::Ok } else { StageState::Warn },
                        truncate_str(&lbl, 14),
                    );
                    if status_badge == "THREAD" {
                        status_badge = "REVIEW".into();
                        status_tone = Tone::Ok;
                        plain_status = format!("Review revealed: {}", lbl);
                        cli_hint = r_cli.clone();
                    }
                }

                nodes.push(TreeNode {
                    id: format!("rev:{}", rev.id),
                    depth: 0,
                    ts: short_ts(&rev.updated_at),
                    actor: rev.requested_by.clone(),
                    actor_key: ActorKey::from_actor(&rev.requested_by),
                    kind: if is_split { "SPLIT" } else { "REVIEW" }.into(),
                    tone: if is_split { Tone::Err } else { Tone::Ok },
                    headline: format!("{} ({})", rev.title, rev.reviewers.join(", ")),
                    body: rev.problem_statement.clone(),
                    cli_hint: r_cli.clone(),
                    diff_header: None,
                    diff_lines: vec![],
                    digest: None,
                    evidence: None,
                    doc_links: vec![],
                    is_unread: is_split,
                });

                for s in &subs {
                    let st_tone = if s.verdict.contains("approve") && sev_rank(&s.severity) < 3 {
                        Tone::Ok
                    } else {
                        Tone::Err
                    };
                    nodes.push(TreeNode {
                        id: format!("sub:{}:{}", rev.id, s.reviewer),
                        depth: 1,
                        ts: short_ts(&s.updated_at),
                        actor: s.reviewer.clone(),
                        actor_key: ActorKey::from_actor(&s.reviewer),
                        kind: "SUBMIT".into(),
                        tone: st_tone,
                        headline: format!("{} ({} · conf {:.2}) — {}", s.verdict, s.severity, s.confidence, truncate_str(&s.summary, 64)),
                        body: s.summary.clone(),
                        cli_hint: r_cli.clone(),
                        diff_header: None,
                        diff_lines: vec![],
                        digest: None,
                        evidence: None,
                        doc_links: vec![],
                        is_unread: false,
                    });
                }

                if let Some(dig) = digest {
                    nodes.push(TreeNode {
                        id: format!("dig:{}", rev.id),
                        depth: 1,
                        ts: short_ts(&rev.updated_at),
                        actor: "system".into(),
                        actor_key: ActorKey::System,
                        kind: "DIGEST".into(),
                        tone: if dig.is_split { Tone::Warn } else { Tone::Ok },
                        headline: format!(
                            "Disagreement digest -> {}{}",
                            dig.outcome,
                            dig.hotspot
                                .as_deref()
                                .map(|h| format!(" · hotspot {}", h))
                                .unwrap_or_default()
                        ),
                        body: format!("Confidence spread: {}", dig.spread),
                        cli_hint: r_cli,
                        diff_header: None,
                        diff_lines: vec![],
                        digest: Some(dig),
                        evidence: None,
                        doc_links: vec![],
                        is_unread: is_split,
                    });
                }
            }
        }

        // Linked objections
        for obj in raw.objections.iter().filter(|o| o.thread_id == th.id) {
            claimed_objections.insert(obj.id.clone());
            has_dispute = true;
            if sev_rank(&obj.severity) >= 2 {
                needs_you = true;
                you_stage = Stage::new("YOU", StageState::Action, "Decide");
            }
            if review_stage.state == StageState::Skip {
                review_stage = Stage::new("REVIEW", StageState::Warn, "Objection");
            }
            if status_badge == "THREAD" {
                status_badge = "OBJECT".into();
                status_tone = if sev_rank(&obj.severity) >= 3 { Tone::Err } else { Tone::Warn };
                plain_status = format!("Open {} objection by {}", obj.severity, obj.raised_by);
                cli_hint = format!("sift objections resolve {} --resolution \"...\"", obj.id);
            }
            nodes.push(TreeNode {
                id: format!("obj:{}", obj.id),
                depth: 1,
                ts: short_ts(&obj.updated_at),
                actor: obj.raised_by.clone(),
                actor_key: ActorKey::from_actor(&obj.raised_by),
                kind: "OBJECTION".into(),
                tone: if sev_rank(&obj.severity) >= 3 { Tone::Err } else { Tone::Warn },
                headline: format!("Raised {} objection: {}", obj.severity.to_uppercase(), obj.summary),
                body: obj.rationale.clone(),
                cli_hint: format!("sift objections resolve {} --resolution \"...\"", obj.id),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: None,
                doc_links: vec![],
                is_unread: true,
            });
        }

        // Linked dispatch jobs
        for j in raw.jobs.iter().filter(|j| j.thread_id.as_deref() == Some(th.id.as_str()) && j.reviewed_edit_job_id.is_none()) {
            claimed_jobs.insert(j.id.clone());
            let peer = peer_by_edit.get(&j.id);
            if let Some(pr) = peer {
                claimed_jobs.insert(pr.id.clone());
            }
            if branch.is_none() {
                branch = j.worktree_branch.clone();
            }
            let (p_stat, badge, tone, e_st, c_st, r_st, j_needs) = plain_job_status(j, peer);
            edit_stage = e_st;
            checks_stage = c_st;
            if r_st.state != StageState::Skip {
                review_stage = r_st;
            }
            if j_needs {
                needs_you = true;
                you_stage = Stage::new(
                    "YOU",
                    if tone == Tone::Err { StageState::Err } else { StageState::Action },
                    if badge == "MERGE?" { "Ready" } else { "Inspect" },
                );
            }
            if status_badge == "THREAD" {
                status_badge = badge;
                status_tone = tone;
                plain_status = p_stat;
                if j.worktree_status.as_deref() == Some("ready_for_review") {
                    cli_hint = format!("sift worker diff {} ; sift worker merge {}", j.id, j.id);
                }
            }
            nodes.extend(job_to_nodes(j, 1, peer));
        }

        // Linked handoffs
        for ho in raw.handoffs.iter().filter(|h| h.thread_id.as_deref() == Some(th.id.as_str())) {
            claimed_handoffs.insert(ho.id.clone());
            is_handoff = true;
            handoff_badge = short_os_badge(ho.source_os.as_deref(), ho.machine_label.as_deref());
            if branch.is_none() {
                branch = ho.git_branch.clone();
            }
            nodes.push(TreeNode {
                id: format!("ho:{}", ho.id),
                depth: 1,
                ts: short_ts(&ho.created_at),
                actor: ho.created_by.clone(),
                actor_key: ActorKey::from_actor(&ho.created_by),
                kind: "HANDOFF".into(),
                tone: Tone::Ok,
                headline: format!("Handoff → {}: {}", ho.target_agent.as_deref().unwrap_or("any"), ho.title),
                body: ho.summary.clone(),
                cli_hint: "sift handoffs latest --pickup".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: None,
                doc_links: vec![],
                is_unread: false,
            });
        }

        // Thread messages
        for m in raw.messages.iter().filter(|m| m.thread_id == th.id) {
            if m.created_at > latest_ts {
                latest_ts = m.created_at.clone();
            }
            let depth = if m.parent_message_id.is_some() { 2 } else if nodes.is_empty() { 0 } else { 1 };
            let (mkind, mtone) = match m.kind.as_str() {
                "dispatch_result" => ("RESULT", Tone::Purp),
                "review_digest" => ("DIGEST", Tone::Warn),
                "handoff" => ("HANDOFF", Tone::Ok),
                _ => ("MSG", Tone::Info),
            };
            let headline = truncate_str(m.subject.as_deref().filter(|s| !s.trim().is_empty()).unwrap_or(&m.body), 90);
            nodes.push(TreeNode {
                id: format!("msg:{}", m.id),
                depth,
                ts: short_ts(&m.created_at),
                actor: m.sender.clone(),
                actor_key: ActorKey::from_actor(&m.sender),
                kind: mkind.into(),
                tone: mtone,
                headline,
                body: m.body.clone(),
                cli_hint: format!("sift thread {}", th.id),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: None,
                doc_links: vec![],
                is_unread: m.priority == "high" || m.priority == "urgent",
            });
        }

        // Linked evidence snippets
        for ev in raw.evidence.iter().filter(|e| e.thread_id.as_deref() == Some(th.id.as_str())) {
            claimed_evidence.insert(ev.id.clone());
            if checks_stage.state == StageState::Skip {
                checks_stage = Stage::new("CHECKS", StageState::Done, ev.id.chars().take(8).collect::<String>());
            }
            nodes.push(TreeNode {
                id: format!("ev:{}", ev.id),
                depth: 1,
                ts: short_ts(&ev.created_at),
                actor: ev.author.clone(),
                actor_key: ActorKey::from_actor(&ev.author),
                kind: "EVID".into(),
                tone: Tone::Info,
                headline: format!("{} · {} ({}, {}L)", ev.id, ev.title, ev.kind, ev.line_count),
                body: format!("Evidence snippet {} ({} lines)", ev.id, ev.line_count),
                cli_hint: format!("sift evidence show {}", ev.id),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: Some(EvidencePreview {
                    id: ev.id.clone(),
                    title: ev.title.clone(),
                    kind: ev.kind.clone(),
                    os: ev.machine_label.clone().or_else(|| ev.source_os.clone()).unwrap_or_else(|| "local".into()),
                    line_count: ev.line_count,
                    content_preview: preview_lines(&ev.content, 10, 520),
                }),
                doc_links: vec![],
                is_unread: false,
            });
        }

        if nodes.is_empty() {
            continue;
        }
        // Ensure first node has depth 0
        nodes[0].depth = 0;

        strips.push(ThreadStrip {
            id: format!("thr:{}", th.id),
            workspace_id: th.workspace_id.clone(),
            workspace_path: workspace_path_for(&th.workspace_id),
            project_name: project_name(&th.workspace_id),
            title: th.title.clone(),
            plain_status,
            status_badge,
            status_tone,
            branch,
            cli_hint,
            stages: [ask_stage, edit_stage, checks_stage, review_stage, you_stage],
            lease_count: 0,
            lease_files: vec![],
            handoff_badge,
            doc_links: vec![],
            needs_you,
            has_dispute,
            is_active: true,
            is_handoff,
            sort_rank: if needs_you { 0 } else { 1 },
            sort_ts: latest_ts,
            nodes,
        });
    }

    // 2. Open / Active Tasks (with linked jobs & evidence nested underneath)
    for tk in &raw.tasks {
        let mut nodes = Vec::new();
        let mut needs_you = tk.status == "blocked";
        let mut edit_stage = Stage::new("EDIT", StageState::Skip, "—");
        let mut checks_stage = Stage::new("CHECKS", StageState::Skip, "—");
        let mut review_stage = Stage::new("REVIEW", StageState::Skip, "—");
        let mut you_stage = if tk.status == "blocked" {
            Stage::new("YOU", StageState::Action, "Unblock")
        } else {
            Stage::new("YOU", StageState::Skip, "Watch")
        };
        let mut plain_status = match tk.status.as_str() {
            "blocked" => tk
                .blocked_reason
                .as_deref()
                .map(|r| format!("Blocked: {}", truncate_str(r, 48)))
                .unwrap_or_else(|| "Task blocked — needs attention".into()),
            "in_progress" => format!("In progress ({})", tk.owner.as_deref().unwrap_or("unassigned")),
            "assigned" => format!("Assigned to {}", tk.owner.as_deref().unwrap_or("agent")),
            _ => format!("Open task ({})", tk.priority),
        };
        let mut status_badge = match tk.status.as_str() {
            "blocked" => "BLOCKED",
            "in_progress" => "ACTIVE",
            "assigned" => "ASSIGNED",
            _ => "TASK",
        }
        .to_string();
        let mut status_tone = match tk.status.as_str() {
            "blocked" => Tone::Err,
            "in_progress" => Tone::Ok,
            "assigned" => Tone::Info,
            _ => Tone::Muted,
        };
        let mut cli_hint = format!("sift tasks history {}", tk.id);
        let mut branch: Option<String> = None;

        nodes.push(TreeNode {
            id: format!("tsk:{}", tk.id),
            depth: 0,
            ts: short_ts(&tk.updated_at),
            actor: tk.owner.clone().unwrap_or_else(|| tk.created_by.clone()),
            actor_key: ActorKey::from_actor(tk.owner.as_deref().unwrap_or(&tk.created_by)),
            kind: status_badge.clone(),
            tone: status_tone,
            headline: truncate_str(&tk.description, 92),
            body: if let Some(ref br) = tk.blocked_reason {
                format!("{}\n\nBlocked reason: {}", tk.description, br)
            } else {
                tk.description.clone()
            },
            cli_hint: cli_hint.clone(),
            diff_header: None,
            diff_lines: vec![],
            digest: None,
            evidence: None,
            doc_links: vec![],
            is_unread: tk.status == "blocked",
        });

        for j in &raw.jobs {
            if j.task_id.as_deref() != Some(tk.id.as_str())
                || claimed_jobs.contains(&j.id)
                || j.reviewed_edit_job_id.is_some()
            {
                continue;
            }
            claimed_jobs.insert(j.id.clone());
            let peer = peer_by_edit.get(&j.id);
            if let Some(pr) = peer {
                claimed_jobs.insert(pr.id.clone());
            }
            if branch.is_none() {
                branch = j.worktree_branch.clone();
            }
            let (p_stat, badge, tone, e_st, c_st, r_st, j_needs) = plain_job_status(j, peer);
            edit_stage = e_st;
            checks_stage = c_st;
            if r_st.state != StageState::Skip {
                review_stage = r_st;
            }
            if j_needs {
                needs_you = true;
                plain_status = p_stat;
                status_badge = badge;
                status_tone = tone;
                you_stage = Stage::new("YOU", if tone == Tone::Err { StageState::Err } else { StageState::Action }, "Ready");
                cli_hint = format!("sift worker diff {} ; sift worker merge {}", j.id, j.id);
            }
            nodes.extend(job_to_nodes(j, 1, peer));
        }

        for ev in &raw.evidence {
            if ev.task_id.as_deref() != Some(tk.id.as_str()) || claimed_evidence.contains(&ev.id) {
                continue;
            }
            claimed_evidence.insert(ev.id.clone());
            if checks_stage.state == StageState::Skip {
                checks_stage = Stage::new("CHECKS", StageState::Done, ev.id.chars().take(8).collect::<String>());
            }
            nodes.push(TreeNode {
                id: format!("ev:{}", ev.id),
                depth: 1,
                ts: short_ts(&ev.created_at),
                actor: ev.author.clone(),
                actor_key: ActorKey::from_actor(&ev.author),
                kind: "EVID".into(),
                tone: Tone::Info,
                headline: format!("{} · {} ({}, {}L)", ev.id, ev.title, ev.kind, ev.line_count),
                body: format!("Evidence snippet {} ({} lines)", ev.id, ev.line_count),
                cli_hint: format!("sift evidence show {}", ev.id),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: Some(EvidencePreview {
                    id: ev.id.clone(),
                    title: ev.title.clone(),
                    kind: ev.kind.clone(),
                    os: ev.machine_label.clone().or_else(|| ev.source_os.clone()).unwrap_or_else(|| "local".into()),
                    line_count: ev.line_count,
                    content_preview: preview_lines(&ev.content, 10, 520),
                }),
                doc_links: vec![],
                is_unread: false,
            });
        }

        strips.push(ThreadStrip {
            id: format!("tsk:{}", tk.id),
            workspace_id: tk.workspace_id.clone(),
            workspace_path: workspace_path_for(&tk.workspace_id),
            project_name: project_name(&tk.workspace_id),
            title: tk.title.clone(),
            plain_status,
            status_badge,
            status_tone,
            branch,
            cli_hint,
            stages: [
                Stage::new("ASK", StageState::Done, ActorKey::from_actor(&tk.created_by).short_label(&tk.created_by)),
                edit_stage,
                checks_stage,
                review_stage,
                you_stage,
            ],
            lease_count: 0,
            lease_files: vec![],
            handoff_badge: None,
            doc_links: vec![],
            needs_you,
            has_dispute: false,
            is_active: tk.status == "in_progress" || tk.status == "assigned",
            is_handoff: false,
            sort_rank: if needs_you { 0 } else if tk.status == "in_progress" { 1 } else { 2 },
            sort_ts: tk.updated_at.clone(),
            nodes,
        });
    }

    // 3. Standalone Dispatch Jobs
    for j in &raw.jobs {
        if claimed_jobs.contains(&j.id) || j.reviewed_edit_job_id.is_some() {
            continue;
        }
        claimed_jobs.insert(j.id.clone());
        let peer = peer_by_edit.get(&j.id);
        if let Some(pr) = peer {
            claimed_jobs.insert(pr.id.clone());
        }
        let (p_stat, badge, tone, e_st, c_st, r_st, j_needs) = plain_job_status(j, peer);
        let you_st = if j_needs {
            Stage::new("YOU", if tone == Tone::Err { StageState::Err } else { StageState::Action }, if badge == "MERGE?" { "Ready" } else { "Inspect" })
        } else {
            Stage::new("YOU", StageState::Skip, "Done")
        };
        let nodes = job_to_nodes(j, 0, peer);
        let cli_hint = nodes.first().map(|n| n.cli_hint.clone()).unwrap_or_else(|| "sift worker jobs".into());
        strips.push(ThreadStrip {
            id: format!("job:{}", j.id),
            workspace_id: j.workspace_id.clone(),
            workspace_path: workspace_path_for(&j.workspace_id),
            project_name: project_name(&j.workspace_id),
            title: format!("{} · {}", j.target_agent, truncate_str(&j.prompt, 54)),
            plain_status: p_stat,
            status_badge: badge,
            status_tone: tone,
            branch: j.worktree_branch.clone(),
            cli_hint,
            stages: [
                Stage::new("ASK", StageState::Done, ActorKey::from_actor(&j.requested_by).short_label(&j.requested_by)),
                e_st,
                c_st,
                r_st,
                you_st,
            ],
            lease_count: 0,
            lease_files: vec![],
            handoff_badge: None,
            doc_links: vec![],
            needs_you: j_needs,
            has_dispute: false,
            is_active: j.status == "running" || j.status == "queued" || j_needs,
            is_handoff: false,
            sort_rank: if j_needs { 0 } else { 1 },
            sort_ts: j.updated_at.clone(),
            nodes,
        });
    }

    // 4. Standalone Handoffs
    for ho in raw.handoffs.iter().filter(|h| !claimed_handoffs.contains(&h.id)) {
        let badge = short_os_badge(ho.source_os.as_deref(), ho.machine_label.as_deref());
        let node = TreeNode {
            id: format!("ho:{}", ho.id),
            depth: 0,
            ts: short_ts(&ho.created_at),
            actor: ho.created_by.clone(),
            actor_key: ActorKey::from_actor(&ho.created_by),
            kind: "HANDOFF".into(),
            tone: Tone::Ok,
            headline: format!(
                "{} → {} [{}]",
                ho.machine_label.as_deref().or(ho.source_os.as_deref()).unwrap_or("local"),
                ho.target_agent.as_deref().unwrap_or("any"),
                ho.git_branch.as_deref().unwrap_or("no-branch")
            ),
            body: ho.summary.clone(),
            cli_hint: "sift handoffs latest --pickup".into(),
            diff_header: None,
            diff_lines: vec![],
            digest: None,
            evidence: None,
            doc_links: vec![],
            is_unread: false,
        };
        strips.push(ThreadStrip {
            id: format!("ho:{}", ho.id),
            workspace_id: ho.workspace_id.clone(),
            workspace_path: workspace_path_for(&ho.workspace_id),
            project_name: project_name(&ho.workspace_id),
            title: ho.title.clone(),
            plain_status: format!("Handoff waiting for {}", ho.target_agent.as_deref().unwrap_or("next agent")),
            status_badge: "HANDOFF".into(),
            status_tone: Tone::Ok,
            branch: ho.git_branch.clone(),
            cli_hint: "sift handoffs latest --pickup".into(),
            stages: [
                Stage::new("ASK", StageState::Done, ActorKey::from_actor(&ho.created_by).short_label(&ho.created_by)),
                Stage::new("EDIT", StageState::Skip, "—"),
                Stage::new("CHECKS", StageState::Skip, "—"),
                Stage::new("REVIEW", StageState::Skip, "—"),
                Stage::new("YOU", StageState::Done, "Handoff"),
            ],
            lease_count: 0,
            lease_files: vec![],
            handoff_badge: badge,
            doc_links: vec![],
            needs_you: false,
            has_dispute: false,
            is_active: true,
            is_handoff: true,
            sort_rank: 1,
            sort_ts: ho.created_at.clone(),
            nodes: vec![node],
        });
    }

    // 5. Active File Leases Group Strip
    if !raw.leases.is_empty() {
        let owners: BTreeSet<String> = raw.leases.iter().map(|l| l.owner.clone()).collect();
        let owners_list: Vec<String> = owners.into_iter().collect();
        let mut lease_nodes = Vec::with_capacity(raw.leases.len());
        for (idx, le) in raw.leases.iter().take(12).enumerate() {
            lease_nodes.push(TreeNode {
                id: format!("lse:{}", le.id),
                depth: if idx == 0 { 0 } else { 1 },
                ts: short_ts(&le.acquired_at),
                actor: le.owner.clone(),
                actor_key: ActorKey::from_actor(&le.owner),
                kind: "LOCK".into(),
                tone: Tone::Warn,
                headline: format!("{} (expires {})", le.file_path, short_ts(&le.expires_at)),
                body: if le.purpose.is_empty() {
                    format!("Active lease held by {} until {}", le.owner, full_local_ts(&le.expires_at))
                } else {
                    format!("Purpose: {}\nExpires: {}", le.purpose, full_local_ts(&le.expires_at))
                },
                cli_hint: "sift status".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: None,
                doc_links: vec![],
                is_unread: false,
            });
        }
        strips.push(ThreadStrip {
            id: "grp:leases".into(),
            workspace_id: raw.leases[0].workspace_id.clone(),
            workspace_path: workspace_path_for(&raw.leases[0].workspace_id),
            project_name: project_name(&raw.leases[0].workspace_id),
            title: format!("Active File Leases ({})", raw.leases.len()),
            plain_status: format!("Held by {}", owners_list.join(", ")),
            status_badge: "LEASES".into(),
            status_tone: Tone::Warn,
            branch: None,
            cli_hint: "sift status".into(),
            stages: [
                Stage::new("ASK", StageState::Done, "Agents"),
                Stage::new("EDIT", StageState::Warn, format!("🔒 {}", raw.leases.len())),
                Stage::new("CHECKS", StageState::Skip, "—"),
                Stage::new("REVIEW", StageState::Skip, "—"),
                Stage::new("YOU", StageState::Skip, "Info"),
            ],
            lease_count: raw.leases.len(),
            lease_files: raw.leases.iter().map(|l| l.file_path.clone()).collect(),
            handoff_badge: None,
            doc_links: vec![],
            needs_you: false,
            has_dispute: false,
            is_active: true,
            is_handoff: false,
            sort_rank: 2,
            sort_ts: raw.leases[0].acquired_at.clone(),
            nodes: lease_nodes,
        });
    }

    // 6. Decisions & Recent Standalone Evidence Ledger Strip
    let standalone_ev: Vec<&RawEvidence> = raw
        .evidence
        .iter()
        .filter(|e| !claimed_evidence.contains(&e.id))
        .take(10)
        .collect();
    if !raw.decisions.is_empty() || !standalone_ev.is_empty() {
        let mut ledger_nodes = Vec::new();
        for dec in raw.decisions.iter().take(6) {
            let actor = dec.approved_by.clone().unwrap_or_else(|| dec.proposed_by.clone());
            ledger_nodes.push(TreeNode {
                id: format!("dec:{}", dec.id),
                depth: if ledger_nodes.is_empty() { 0 } else { 1 },
                ts: short_ts(&dec.created_at),
                actor: actor.clone(),
                actor_key: ActorKey::from_actor(&actor),
                kind: "DECISION".into(),
                tone: if dec.status == "approved" { Tone::Purp } else { Tone::Warn },
                headline: format!("{} ({})", dec.title, dec.status),
                body: format!("{}\n\nRationale: {}", dec.summary, dec.rationale),
                cli_hint: "sift decisions list".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: None,
                doc_links: vec![],
                is_unread: false,
            });
        }
        for ev in &standalone_ev {
            ledger_nodes.push(TreeNode {
                id: format!("ev:{}", ev.id),
                depth: if ledger_nodes.is_empty() { 0 } else { 1 },
                ts: short_ts(&ev.created_at),
                actor: ev.author.clone(),
                actor_key: ActorKey::from_actor(&ev.author),
                kind: "EVID".into(),
                tone: Tone::Info,
                headline: format!("{} · {} ({}, {}L)", ev.id, ev.title, ev.kind, ev.line_count),
                body: format!("Evidence snippet {} ({} lines)", ev.id, ev.line_count),
                cli_hint: format!("sift evidence show {}", ev.id),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: Some(EvidencePreview {
                    id: ev.id.clone(),
                    title: ev.title.clone(),
                    kind: ev.kind.clone(),
                    os: ev.machine_label.clone().or_else(|| ev.source_os.clone()).unwrap_or_else(|| "local".into()),
                    line_count: ev.line_count,
                    content_preview: preview_lines(&ev.content, 10, 520),
                }),
                doc_links: vec![],
                is_unread: false,
            });
        }
        let wid = raw
            .decisions
            .first()
            .map(|d| d.workspace_id.clone())
            .or_else(|| standalone_ev.first().map(|e| e.workspace_id.clone()))
            .unwrap_or_default();
        let ts = raw
            .decisions
            .first()
            .map(|d| d.created_at.clone())
            .or_else(|| standalone_ev.first().map(|e| e.created_at.clone()))
            .unwrap_or_default();
        strips.push(ThreadStrip {
            id: "grp:ledger".into(),
            workspace_id: wid.clone(),
            workspace_path: workspace_path_for(&wid),
            project_name: project_name(&wid),
            title: format!("Decisions ({}) & Evidence Snippets ({})", raw.decisions.len(), standalone_ev.len()),
            plain_status: "Shared project memory & attached logs".into(),
            status_badge: "LEDGER".into(),
            status_tone: Tone::Purp,
            branch: None,
            cli_hint: "sift evidence list".into(),
            stages: [
                Stage::new("ASK", StageState::Done, "Team"),
                Stage::new("EDIT", StageState::Skip, "—"),
                Stage::new("CHECKS", StageState::Done, format!("{} ev", standalone_ev.len())),
                Stage::new("REVIEW", StageState::Done, format!("{} dec", raw.decisions.len())),
                Stage::new("YOU", StageState::Skip, "Ref"),
            ],
            lease_count: 0,
            lease_files: vec![],
            handoff_badge: None,
            doc_links: vec![],
            needs_you: false,
            has_dispute: false,
            is_active: false,
            is_handoff: false,
            sort_rank: 3,
            sort_ts: ts,
            nodes: ledger_nodes,
        });
    }

    // Enrich all nodes & strips with clickable Markdown / planning document hyperlinks
    let mut job_files_by_node: HashMap<String, Vec<String>> = HashMap::new();
    for j in &raw.jobs {
        if !j.changed_files.is_empty() {
            job_files_by_node.insert(format!("job:{}", j.id), j.changed_files.clone());
        }
    }
    for strip in &mut strips {
        let mut strip_seen: HashSet<String> = HashSet::new();
        let mut strip_links: Vec<DocLink> = Vec::new();
        let title_links = extract_md_links(&[&strip.title], &strip.lease_files, &strip.workspace_path);
        for dl in title_links {
            let key = dl
                .resolved_path
                .as_ref()
                .map(|p| p.to_string_lossy().to_ascii_lowercase())
                .unwrap_or_else(|| dl.raw_ref.to_ascii_lowercase());
            if strip_seen.insert(key) {
                strip_links.push(dl);
            }
        }
        for node in &mut strip.nodes {
            let extra = job_files_by_node
                .get(&node.id)
                .cloned()
                .unwrap_or_default();
            let ev_text = node
                .evidence
                .as_ref()
                .map(|e| e.content_preview.as_str())
                .unwrap_or("");
            let links = extract_md_links(
                &[&node.headline, &node.body, ev_text],
                &extra,
                &strip.workspace_path,
            );
            for dl in &links {
                let key = dl
                    .resolved_path
                    .as_ref()
                    .map(|p| p.to_string_lossy().to_ascii_lowercase())
                    .unwrap_or_else(|| dl.raw_ref.to_ascii_lowercase());
                if strip_seen.insert(key) {
                    strip_links.push(dl.clone());
                }
            }
            node.doc_links = links;
        }
        strip.doc_links = strip_links;
    }

    // Sort strips: rank ascending (Needs You first), then newest timestamp first
    strips.sort_by(|a, b| a.sort_rank.cmp(&b.sort_rank).then_with(|| b.sort_ts.cmp(&a.sort_ts)));

    WatchSnapshot {
        captured_at,
        workspaces: raw.workspaces,
        selected_workspace_id: raw.selected_workspace_id,
        worker_pid,
        worker_alive,
        sync_gen,
        sync_action,
        active_agents: raw.active_agents,
        strips,
        total_leases: raw.leases.len(),
        total_tasks: raw.tasks.len(),
        total_evidence: raw.evidence.len(),
        db_error: None,
        is_demo: false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sealed_review_never_leaks_verdicts() {
        let raw = RawDatabaseDump {
            workspaces: vec![WorkspaceInfo {
                workspace_id: "ws1".into(),
                project_name: "demo".into(),
                workspace_path: "/demo".into(),
            }],
            selected_workspace_id: Some("ws1".into()),
            active_agents: vec![],
            threads: vec![RawThread {
                id: "th1".into(),
                workspace_id: "ws1".into(),
                title: "Secret Blind Review".into(),
                created_by: "antigravity".into(),
                updated_at: "2026-12-31T19:00:00Z".into(),
            }],
            messages: vec![],
            tasks: vec![],
            jobs: vec![],
            reviews: vec![RawReview {
                id: "rev_1".into(),
                workspace_id: "ws1".into(),
                thread_id: "th1".into(),
                requested_by: "antigravity".into(),
                title: "Lock Audit".into(),
                problem_statement: "Check allocations".into(),
                reviewers: vec!["claude".into(), "codex".into()],
                visibility_state: "sealed".into(),
                status: "open".into(),
                updated_at: "2026-12-31T19:01:00Z".into(),
            }],
            submissions: vec![RawSubmission {
                review_request_id: "rev_1".into(),
                reviewer: "codex".into(),
                verdict: "request_changes".into(),
                severity: "blocker".into(),
                summary: "SECRET_SHOULD_NOT_APPEAR".into(),
                file_refs: vec!["src/audio.rs".into()],
                confidence: 0.95,
                updated_at: "2026-12-31T19:02:00Z".into(),
            }],
            objections: vec![],
            escalations: vec![],
            handoffs: vec![],
            leases: vec![],
            decisions: vec![],
            evidence: vec![],
        };

        let snap = build_snapshot(raw, "19:05".into(), None, false, None, None);
        assert_eq!(snap.strips.len(), 1);
        let strip = &snap.strips[0];
        assert_eq!(strip.status_badge, "SEALED");
        assert!(strip.plain_status.contains("1/2"));
        for node in &strip.nodes {
            assert!(!node.headline.contains("SECRET_SHOULD_NOT_APPEAR"));
            assert!(!node.body.contains("SECRET_SHOULD_NOT_APPEAR"));
            assert!(node.digest.is_none());
        }
    }

    #[test]
    fn ready_for_review_with_failed_verify_shows_warning() {
        let job = RawJob {
            id: "job_1".into(),
            workspace_id: "ws1".into(),
            requested_by: "antigravity".into(),
            target_agent: "claude".into(),
            job_type: "workspace_edit".into(),
            status: "completed".into(),
            thread_id: None,
            task_id: None,
            model: Some("haiku".into()),
            effort: Some("low".into()),
            prompt: "Fix bug".into(),
            result_summary: Some("Done".into()),
            error_message: None,
            worktree_branch: Some("sift/job_1".into()),
            worktree_status: Some("ready_for_review".into()),
            changed_files: vec!["a.rs".into()],
            diff_summary: Some("1 file changed".into()),
            diff_patch: None,
            verify_command: Some("cargo test".into()),
            verify_exit_code: Some(1),
            verify_status: Some("failed".into()),
            verify_output: Some("test failed".into()),
            reviewed_edit_job_id: None,
            updated_at: "2026-12-31T19:00:00Z".into(),
        };
        let (plain, badge, tone, _, _, _, needs) = plain_job_status(&job, None);
        assert!(plain.contains("Checks failed"));
        assert_eq!(badge, "CHK FAIL");
        assert_eq!(tone, Tone::Err);
        assert!(needs);
    }

    #[test]
    fn digest_detects_split_verdict_and_convergent_hotspot() {
        let subs = vec![
            RawSubmission {
                review_request_id: "r1".into(),
                reviewer: "claude".into(),
                verdict: "approve_with_comments".into(),
                severity: "minor".into(),
                summary: "Looks good".into(),
                file_refs: vec!["src/audio.rs".into()],
                confidence: 0.85,
                updated_at: "2026-12-31T19:01:00Z".into(),
            },
            RawSubmission {
                review_request_id: "r1".into(),
                reviewer: "codex".into(),
                verdict: "request_changes".into(),
                severity: "blocker".into(),
                summary: "Alloc on RT thread".into(),
                file_refs: vec!["src\\audio.rs".into()],
                confidence: 0.95,
                updated_at: "2026-12-31T19:02:00Z".into(),
            },
        ];
        let dig = compute_digest(&subs).expect("digest");
        assert!(dig.is_split);
        assert_eq!(dig.outcome, "SPLIT VERDICT");
        assert_eq!(dig.hotspot.as_deref(), Some("src/audio.rs"));
    }
}
