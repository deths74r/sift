use std::path::PathBuf;

use chrono::{DateTime, Local, NaiveDateTime, Utc};

use crate::docs::DocLink;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[allow(dead_code)]
pub enum Tone {
    Ok,
    Warn,
    Err,
    Info,
    Purp,
    Muted,
    Accent,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActorKey {
    Antigravity,
    Claude,
    Codex,
    Worker,
    System,
    Other,
}

impl ActorKey {
    pub fn from_actor(actor: &str) -> Self {
        let lower = actor.to_ascii_lowercase();
        if lower.contains("antigravity") || lower == "agy" {
            Self::Antigravity
        } else if lower.contains("claude") {
            Self::Claude
        } else if lower.contains("codex") || lower.contains("openai") || lower.contains("gpt") {
            Self::Codex
        } else if lower.contains("worker") {
            Self::Worker
        } else if lower.contains("system") || lower == "sift" {
            Self::System
        } else {
            Self::Other
        }
    }

    pub fn short_label(&self, fallback: &str) -> String {
        match self {
            Self::Antigravity => "An".to_string(),
            Self::Claude => "Cl".to_string(),
            Self::Codex => "Cx".to_string(),
            Self::Worker => "Wk".to_string(),
            Self::System => "Sy".to_string(),
            Self::Other => {
                let s: String = fallback.chars().take(2).collect();
                if s.is_empty() { "??".to_string() } else { s }
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StageState {
    Done,
    Ok,
    Warn,
    Err,
    Action,
    Skip,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct Stage {
    pub key: &'static str,
    pub state: StageState,
    pub label: String,
}

impl Stage {
    pub fn new(key: &'static str, state: StageState, label: impl Into<String>) -> Self {
        Self {
            key,
            state,
            label: label.into(),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DiffLineKind {
    Context,
    Add,
    Del,
    Hunk,
}

#[derive(Debug, Clone)]
pub struct DiffLine {
    pub kind: DiffLineKind,
    pub text: String,
}

#[derive(Debug, Clone)]
pub struct DigestRow {
    pub reviewer: String,
    pub actor_key: ActorKey,
    pub verdict: String,
    pub severity: String,
    pub confidence: f64,
    pub note: String,
}

#[derive(Debug, Clone)]
pub struct ReviewDigest {
    pub outcome: String,
    pub is_split: bool,
    pub hotspot: Option<String>,
    pub spread: String,
    pub rows: Vec<DigestRow>,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct EvidencePreview {
    pub id: String,
    pub title: String,
    pub kind: String,
    pub os: String,
    pub line_count: i64,
    pub content_preview: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct TreeNode {
    pub id: String,
    pub depth: u8,
    pub ts: String,
    pub actor: String,
    pub actor_key: ActorKey,
    pub kind: String,
    pub tone: Tone,
    pub headline: String,
    pub body: String,
    pub cli_hint: String,
    pub diff_header: Option<String>,
    pub diff_lines: Vec<DiffLine>,
    pub digest: Option<ReviewDigest>,
    pub evidence: Option<EvidencePreview>,
    pub doc_links: Vec<DocLink>,
    pub is_unread: bool,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct ThreadStrip {
    pub id: String,
    pub workspace_id: String,
    pub workspace_path: PathBuf,
    pub project_name: String,
    pub title: String,
    pub plain_status: String,
    pub status_badge: String,
    pub status_tone: Tone,
    pub branch: Option<String>,
    pub cli_hint: String,
    pub stages: [Stage; 5],
    pub lease_count: usize,
    pub lease_files: Vec<String>,
    pub handoff_badge: Option<String>,
    pub doc_links: Vec<DocLink>,
    pub needs_you: bool,
    pub has_dispute: bool,
    pub is_active: bool,
    pub is_handoff: bool,
    pub sort_rank: u8,
    pub sort_ts: String,
    pub nodes: Vec<TreeNode>,
}

#[derive(Debug, Clone)]
pub struct WorkspaceInfo {
    pub workspace_id: String,
    pub project_name: String,
    pub workspace_path: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct AgentPresence {
    pub agent_id: String,
    pub actor_key: ActorKey,
    pub status: String,
    pub last_heartbeat: String,
}

#[derive(Debug, Clone, Default)]
#[allow(dead_code)]
pub struct WatchSnapshot {
    pub captured_at: String,
    pub workspaces: Vec<WorkspaceInfo>,
    pub selected_workspace_id: Option<String>,
    pub worker_pid: Option<u32>,
    pub worker_alive: bool,
    pub sync_gen: Option<i64>,
    pub sync_action: Option<String>,
    pub active_agents: Vec<AgentPresence>,
    pub strips: Vec<ThreadStrip>,
    pub total_leases: usize,
    pub total_tasks: usize,
    pub total_evidence: usize,
    pub db_error: Option<String>,
    pub is_demo: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FilterKind {
    All,
    NeedsYou,
    Disputed,
    Active,
    Handoffs,
}

impl FilterKind {
    #[allow(dead_code)]
    pub fn label(&self) -> &'static str {
        match self {
            Self::All => "All",
            Self::NeedsYou => "Needs You",
            Self::Disputed => "Disputed",
            Self::Active => "Active",
            Self::Handoffs => "Handoffs",
        }
    }

    pub fn matches(&self, strip: &ThreadStrip) -> bool {
        match self {
            Self::All => true,
            Self::NeedsYou => strip.needs_you,
            Self::Disputed => strip.has_dispute,
            Self::Active => strip.is_active,
            Self::Handoffs => strip.is_handoff,
        }
    }
}

/// Parse a UTC ISO-8601 / SQLite timestamp and format it in the machine's local timezone.
pub fn short_ts(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return String::new();
    }

    let parsed_utc: Option<DateTime<Utc>> = DateTime::parse_from_rfc3339(trimmed)
        .map(|dt| dt.with_timezone(&Utc))
        .ok()
        .or_else(|| {
            // Handle SQLite "YYYY-MM-DD HH:MM:SS" or fractional without trailing Z
            let normalized = trimmed.replace(' ', "T");
            let with_z = if normalized.ends_with('Z') || normalized.contains('+') {
                normalized
            } else {
                format!("{}Z", normalized)
            };
            DateTime::parse_from_rfc3339(&with_z)
                .map(|dt| dt.with_timezone(&Utc))
                .ok()
        })
        .or_else(|| {
            NaiveDateTime::parse_from_str(trimmed, "%Y-%m-%d %H:%M:%S")
                .map(|ndt| ndt.and_utc())
                .ok()
        });

    let Some(utc_dt) = parsed_utc else {
        return trimmed.chars().take(12).collect();
    };

    let local_dt = utc_dt.with_timezone(&Local);
    let today = Local::now().date_naive();
    if local_dt.date_naive() == today {
        local_dt.format("%-I:%M %p").to_string()
    } else {
        local_dt.format("%b %-d %-I:%M %p").to_string()
    }
}

/// Format a UTC ISO-8601 timestamp in full local date + time (for detail bodies).
pub fn full_local_ts(raw: &str) -> String {
    let trimmed = raw.trim();
    if let Ok(dt) = DateTime::parse_from_rfc3339(trimmed) {
        return dt
            .with_timezone(&Local)
            .format("%b %-d, %Y %-I:%M:%S %p")
            .to_string();
    }
    short_ts(trimmed)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn converts_utc_iso_to_local_time() {
        let now_utc = Utc::now().to_rfc3339();
        let expected_today = Local::now().format("%-I:%M %p").to_string();
        assert_eq!(short_ts(&now_utc), expected_today);

        // Earlier date includes month & day in local timezone
        let old = short_ts("2025-06-15T18:30:00Z");
        assert!(old.contains("Jun"), "got: {old}");
        assert!(old.ends_with("AM") || old.ends_with("PM"), "got: {old}");
    }
}

pub fn parse_unified_diff(patch: &str, max_lines: usize) -> (Option<String>, Vec<DiffLine>) {
    let mut header: Option<String> = None;
    let mut lines = Vec::new();
    for raw in patch.lines() {
        if raw.starts_with("+++ b/") {
            header = Some(raw.trim_start_matches("+++ b/").to_string());
            continue;
        }
        if raw.starts_with("diff --git") || raw.starts_with("index ") || raw.starts_with("--- ") {
            continue;
        }
        let kind = if raw.starts_with("@@") {
            DiffLineKind::Hunk
        } else if raw.starts_with('+') {
            DiffLineKind::Add
        } else if raw.starts_with('-') {
            DiffLineKind::Del
        } else {
            DiffLineKind::Context
        };
        lines.push(DiffLine {
            kind,
            text: raw.to_string(),
        });
        if lines.len() >= max_lines {
            break;
        }
    }
    (header, lines)
}

pub fn demo_snapshot() -> WatchSnapshot {
    let ws = WorkspaceInfo {
        workspace_id: "demo_audio_engine".to_string(),
        project_name: "audio-engine".to_string(),
        workspace_path: "demo://audio-engine".to_string(),
    };

    let cwd_root = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let demo_readme = crate::docs::extract_md_links(&["README.md"], &[], &cwd_root);

    let strip1 = ThreadStrip {
        id: "thr_waveguide".into(),
        workspace_id: ws.workspace_id.clone(),
        workspace_path: cwd_root.clone(),
        project_name: "audio-engine".into(),
        title: "Waveguide feedback clamp (E05)".into(),
        plain_status: "Ready for your decision".into(),
        status_badge: "MERGE?".into(),
        status_tone: Tone::Ok,
        branch: Some("sift/job_d385d261".into()),
        cli_hint: "sift worker diff job_d385d261 ; sift worker merge job_d385d261".into(),
        stages: [
            Stage::new("ASK", StageState::Done, "An"),
            Stage::new("EDIT", StageState::Done, "Cl · 1 file"),
            Stage::new("CHECKS", StageState::Ok, "✓ 42 passed"),
            Stage::new("REVIEW", StageState::Ok, "Cx · Approve"),
            Stage::new("YOU", StageState::Action, "Ready"),
        ],
        lease_count: 1,
        lease_files: vec!["crates/audio-core/src/dsp/waveguide.rs".into()],
        handoff_badge: None,
        doc_links: demo_readme.clone(),
        needs_you: true,
        has_dispute: false,
        is_active: true,
        is_handoff: false,
        sort_rank: 0,
        sort_ts: "2026-12-31T19:50:00Z".into(),
        nodes: vec![
            TreeNode {
                id: "w1".into(),
                depth: 0,
                ts: "19:44".into(),
                actor: "antigravity".into(),
                actor_key: ActorKey::Antigravity,
                kind: "MERGE?".into(),
                tone: Tone::Ok,
                headline: "Opened task & requested isolated worktree edit from claude (sonnet/high)".into(),
                body: "Created `tsk_81a` and dispatched an isolated worktree edit with `verify_command=\"cargo test -p audio-core\"` and `review_by=\"codex\"`.\n\n- **Goal:** Keep resonant waveguide feedback strictly bounded inside `±0.98`.\n- **Reference:** See [README.md](README.md) for Sift worktree verification rules.".into(),
                cli_hint: "sift worker diff job_d385d261".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: None,
                doc_links: demo_readme.clone(),
                is_unread: false,
            },
            TreeNode {
                id: "w2".into(),
                depth: 1,
                ts: "19:47".into(),
                actor: "claude".into(),
                actor_key: ActorKey::Claude,
                kind: "EDIT".into(),
                tone: Tone::Purp,
                headline: "Committed 1 file to sift/job_d385d261 (+14 -3)".into(),
                body: "Clamped feedback gain in `waveguide.rs:84` so the loop transfer function stays strictly bounded inside $\\pm 0.98$ with fundamental gain $|1 + r \\cdot e^{-j 2\\pi / p}|$:\n\n$$\n\\frac{Y(z)}{F(z)} = \\frac{1 + r z^{-1}}{C(z)}, \\quad \\lvert \\text{Loss}(e^{j\\omega}) \\rvert \\le 1\n$$".into(),
                cli_hint: "sift worker diff job_d385d261".into(),
                diff_header: Some("crates/audio-core/src/dsp/waveguide.rs".into()),
                diff_lines: vec![
                    DiffLine { kind: DiffLineKind::Hunk, text: "@@ -82,4 +82,4 @@".into() },
                    DiffLine { kind: DiffLineKind::Del, text: "- let fb = sample * self.feedback_gain;".into() },
                    DiffLine { kind: DiffLineKind::Add, text: "+ let fb = (sample * self.feedback_gain).clamp(-0.98, 0.98);".into() },
                    DiffLine { kind: DiffLineKind::Context, text: "  self.delay_line.push(fb);".into() },
                ],
                digest: None,
                evidence: None,
                doc_links: vec![],
                is_unread: false,
            },
            TreeNode {
                id: "w3".into(),
                depth: 2,
                ts: "19:48".into(),
                actor: "worker".into(),
                actor_key: ActorKey::Worker,
                kind: "VERIFY".into(),
                tone: Tone::Ok,
                headline: "Verification PASSED (exit 0 · 0.81s) — 42/42 tests green".into(),
                body: "Ran `cargo test -p audio-core` inside isolated worktree. Main checkout untouched.".into(),
                cli_hint: "sift evidence show ev_11c4".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: Some(EvidencePreview {
                    id: "ev_11c4".into(),
                    title: "cargo test output".into(),
                    kind: "test_output".into(),
                    os: "windows-11".into(),
                    line_count: 18,
                    content_preview: "running 42 tests\ntest dsp::waveguide::test_clamp_bounds ... ok\ntest dsp::waveguide::test_dc_blocker ... ok\ntest result: ok. 42 passed; 0 failed; finished in 0.81s".into(),
                }),
                doc_links: vec![],
                is_unread: false,
            },
            TreeNode {
                id: "w4".into(),
                depth: 2,
                ts: "19:50".into(),
                actor: "codex".into(),
                actor_key: ActorKey::Codex,
                kind: "REVIEW".into(),
                tone: Tone::Ok,
                headline: "Automated peer review -> APPROVE (no regressions spotted)".into(),
                body: "APPROVE — Change is strictly bounded to waveguide.rs:83, zero heap allocations introduced, and all 42 verification tests passed cleanly.".into(),
                cli_hint: "sift worker merge job_d385d261".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: None,
                doc_links: demo_readme,
                is_unread: true,
            },
        ],
    };

    let strip2 = ThreadStrip {
        id: "thr_audio".into(),
        workspace_id: ws.workspace_id.clone(),
        workspace_path: cwd_root.clone(),
        project_name: "audio-engine".into(),
        title: "Audio Callback Lock Audit (Blind Review)".into(),
        plain_status: "Reviewers disagree · 1 hotspot".into(),
        status_badge: "SPLIT".into(),
        status_tone: Tone::Err,
        branch: Some("main".into()),
        cli_hint: "sift reviews show rev_91ab".into(),
        stages: [
            Stage::new("ASK", StageState::Done, "An"),
            Stage::new("EDIT", StageState::Skip, "—"),
            Stage::new("CHECKS", StageState::Skip, "—"),
            Stage::new("REVIEW", StageState::Err, "Split 2/2"),
            Stage::new("YOU", StageState::Action, "Review"),
        ],
        lease_count: 1,
        lease_files: vec!["crates/audio-core/src/audio.rs".into()],
        handoff_badge: Some("Linux→Win".into()),
        doc_links: vec![],
        needs_you: true,
        has_dispute: true,
        is_active: true,
        is_handoff: true,
        sort_rank: 0,
        sort_ts: "2026-12-31T19:45:00Z".into(),
        nodes: vec![
            TreeNode {
                id: "a1".into(),
                depth: 0,
                ts: "19:38".into(),
                actor: "antigravity".into(),
                actor_key: ActorKey::Antigravity,
                kind: "SPLIT".into(),
                tone: Tone::Err,
                headline: "Requested blind independent review from claude & codex".into(),
                body: "Verify zero heap allocations and lock-free invariants across the RT audio callback.".into(),
                cli_hint: "sift reviews show rev_91ab".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: None,
                doc_links: vec![],
                is_unread: false,
            },
            TreeNode {
                id: "a2".into(),
                depth: 1,
                ts: "19:41".into(),
                actor: "claude".into(),
                actor_key: ActorKey::Claude,
                kind: "SUBMIT".into(),
                tone: Tone::Ok,
                headline: "approve_with_comments (minor · conf 0.85)".into(),
                body: "Callback structure looks clean; double-check buffer wrap around src/audio.rs:140-155.".into(),
                cli_hint: "sift reviews show rev_91ab".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: None,
                doc_links: vec![],
                is_unread: false,
            },
            TreeNode {
                id: "a3".into(),
                depth: 1,
                ts: "19:45".into(),
                actor: "codex".into(),
                actor_key: ActorKey::Codex,
                kind: "SUBMIT".into(),
                tone: Tone::Err,
                headline: "request_changes (BLOCKER · conf 0.95)".into(),
                body: "Vec::push allocates on the RT audio thread at src/audio.rs:148. Alternative: pre-allocate fixed ringbuffer on init.".into(),
                cli_hint: "sift evidence show ev_91b2".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: Some(EvidencePreview {
                    id: "ev_91b2".into(),
                    title: "src/audio.rs:146-150 excerpt".into(),
                    kind: "code_excerpt".into(),
                    os: "windows-11".into(),
                    line_count: 5,
                    content_preview: "146: pub fn process(&mut self, buf: &mut [f32]) {\n147:     for s in buf.iter_mut() {\n148:         self.scratch.push(*s); // HEAP ALLOC!\n149:     }\n150: }".into(),
                }),
                doc_links: vec![],
                is_unread: false,
            },
            TreeNode {
                id: "a4".into(),
                depth: 0,
                ts: "19:45".into(),
                actor: "system".into(),
                actor_key: ActorKey::System,
                kind: "DIGEST".into(),
                tone: Tone::Warn,
                headline: "Blind review auto-revealed -> SPLIT VERDICT · 1 convergent hotspot".into(),
                body: "Both reviewers independently cited src/audio.rs:148 with a minor-vs-BLOCKER severity gap.".into(),
                cli_hint: "sift reviews show rev_91ab".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: Some(ReviewDigest {
                    outcome: "SPLIT VERDICT".into(),
                    is_split: true,
                    hotspot: Some("src/audio.rs:148".into()),
                    spread: "10 pts (.85-.95)".into(),
                    rows: vec![
                        DigestRow {
                            reviewer: "claude".into(),
                            actor_key: ActorKey::Claude,
                            verdict: "approve_with_comments".into(),
                            severity: "minor".into(),
                            confidence: 0.85,
                            note: "Looks clean; check buffer wrap.".into(),
                        },
                        DigestRow {
                            reviewer: "codex".into(),
                            actor_key: ActorKey::Codex,
                            verdict: "request_changes".into(),
                            severity: "blocker".into(),
                            confidence: 0.95,
                            note: "Vec::push allocates on RT thread.".into(),
                        },
                    ],
                }),
                evidence: None,
                doc_links: vec![],
                is_unread: true,
            },
        ],
    };

    let strip3 = ThreadStrip {
        id: "thr_oversample".into(),
        workspace_id: ws.workspace_id.clone(),
        workspace_path: cwd_root,
        project_name: "audio-engine".into(),
        title: "Oversampling policy: 2x vs 4x DSP lock".into(),
        plain_status: "Escalated for human decision".into(),
        status_badge: "DECIDE".into(),
        status_tone: Tone::Warn,
        branch: Some("main".into()),
        cli_hint: "sift escalations list".into(),
        stages: [
            Stage::new("ASK", StageState::Done, "Cx"),
            Stage::new("EDIT", StageState::Skip, "—"),
            Stage::new("CHECKS", StageState::Warn, "ev_4a9c"),
            Stage::new("REVIEW", StageState::Warn, "Objection"),
            Stage::new("YOU", StageState::Action, "Decide"),
        ],
        lease_count: 0,
        lease_files: vec![],
        handoff_badge: Some("Linux→Win".into()),
        doc_links: vec![],
        needs_you: true,
        has_dispute: true,
        is_active: true,
        is_handoff: true,
        sort_rank: 0,
        sort_ts: "2026-12-31T19:33:00Z".into(),
        nodes: vec![
            TreeNode {
                id: "o1".into(),
                depth: 0,
                ts: "19:30".into(),
                actor: "codex".into(),
                actor_key: ActorKey::Codex,
                kind: "DECIDE".into(),
                tone: Tone::Warn,
                headline: "Proposed 4x oversampling for cleaner upper harmonics".into(),
                body: "Reduces aliasing above 16kHz on resonant filter sweeps.".into(),
                cli_hint: "sift escalations list".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: None,
                doc_links: vec![],
                is_unread: false,
            },
            TreeNode {
                id: "o2".into(),
                depth: 1,
                ts: "19:33".into(),
                actor: "claude".into(),
                actor_key: ActorKey::Claude,
                kind: "OBJECTION".into(),
                tone: Tone::Warn,
                headline: "Raised MAJOR objection: 4x exceeds 1.5ms PipeWire budget on Linux".into(),
                body: "Benchmarked on Linux (PipeWire 64-frame buffer): 4x hits 1.94ms p99 with 2 xruns; 2x runs at 1.18ms with 0 xruns.".into(),
                cli_hint: "sift evidence show ev_4a9c".into(),
                diff_header: None,
                diff_lines: vec![],
                digest: None,
                evidence: Some(EvidencePreview {
                    id: "ev_4a9c".into(),
                    title: "PipeWire 64f benchmark".into(),
                    kind: "benchmark".into(),
                    os: "linux".into(),
                    line_count: 14,
                    content_preview: "2x OS: p99=1.18ms  xruns=0  RT_CPU=14%\n4x OS: p99=1.94ms  xruns=2  RT_CPU=32% (exceeds 1.5ms budget)".into(),
                }),
                doc_links: vec![],
                is_unread: true,
            },
        ],
    };

    WatchSnapshot {
        captured_at: "DEMO".into(),
        workspaces: vec![ws],
        selected_workspace_id: Some("demo_audio_engine".into()),
        worker_pid: Some(3340),
        worker_alive: true,
        sync_gen: Some(69),
        sync_action: Some("push".into()),
        active_agents: vec![
            AgentPresence {
                agent_id: "antigravity".into(),
                actor_key: ActorKey::Antigravity,
                status: "active".into(),
                last_heartbeat: "19:50".into(),
            },
            AgentPresence {
                agent_id: "claude".into(),
                actor_key: ActorKey::Claude,
                status: "active".into(),
                last_heartbeat: "19:47".into(),
            },
            AgentPresence {
                agent_id: "codex".into(),
                actor_key: ActorKey::Codex,
                status: "active".into(),
                last_heartbeat: "19:50".into(),
            },
        ],
        strips: vec![strip1, strip2, strip3],
        total_leases: 2,
        total_tasks: 3,
        total_evidence: 3,
        db_error: None,
        is_demo: true,
    }
}
