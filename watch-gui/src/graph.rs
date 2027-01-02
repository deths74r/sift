//! Canonical ProjectGraph model for Sift Watch's Transit-Loom × Obsidian Vault.
//!
//! Supports both:
//! 1. `ProjectGraph::from_snapshot(&WatchSnapshot)` — live projection from `sift.db` + real repo Markdown files.
//! 2. `ProjectGraph::demo_tecton07()` — authentic `tecton07-plugin` M7 dataset matching the v4 flagship prototype.

use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::path::{Path, PathBuf};

use crate::docs::{
    DEFAULT_VAULT_SCAN_LIMIT, classify_vault_note_kind, extract_relative_md_links,
    extract_wikilinks, load_coop_config, scan_workspace_markdown, split_doc_target,
};
use crate::model::{ActorKey, DiffLine, DiffLineKind, Tone, WatchSnapshot};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[allow(dead_code)]
pub enum ProvenanceTier {
    Recorded,
    Derived,
    Inferred,
    Forecast,
}

#[allow(dead_code)]
impl ProvenanceTier {
    pub const fn label(self) -> &'static str {
        match self {
            Self::Recorded => "Recorded",
            Self::Derived => "Derived",
            Self::Inferred => "Inferred",
            Self::Forecast => "Forecast",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum StrandStatus {
    NeedsMerge,
    Active,
    Merged,
    Settled,
    Retired,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[allow(dead_code)]
pub enum StrandKind {
    Trunk,
    Branch,
    Worktree,
    ConsultStream,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[allow(dead_code)]
pub enum EdgeKind {
    Along,
    Fork,
    Merge,
    FastForward,
    Forecast,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct GraphEdge {
    pub from_station_id: String,
    pub to_station_id: String,
    pub kind: EdgeKind,
    pub strand_id: String,
    pub provenance: ProvenanceTier,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct ConsultArchOverlay {
    pub id: String,
    pub strand_id: String,
    pub from_station_id: String,
    pub to_station_id: String,
    pub caller: ActorKey,
    pub peer: ActorKey,
    pub count: usize,
    pub failed_count: usize,
    pub live: bool,
    pub label: String,
    pub note_id: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct FoldedRunOverlay {
    pub id: String,
    pub strand_id: String,
    pub from_station_id: String,
    pub to_station_id: String,
    pub count: usize,
    pub label: String,
    pub commits: Vec<FoldedCommit>,
    pub note_id: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct HandoffGateOverlay {
    pub id: String,
    pub at_station_id: String,
    pub from_machine: String,
    pub to_machine: String,
    pub label: String,
    pub handoff_count: usize,
    pub note_id: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct PivotZoneOverlay {
    pub id: String,
    pub at_station_id: String,
    pub label: String,
    pub sublabel: String,
    pub note_id: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[allow(dead_code)]
pub enum StationKind {
    Shaping,
    Commit,
    FoldedRun,
    Merge,
    WorktreeFork,
    NeedsMerge,
    Handoff,
    Consult,
    BlindReview,
    PlanPivot,
    LiveHead,
    Forecast,
    RetiredCap,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum NoteKind {
    Plan,
    Decision,
    Review,
    Consult,
    Worktree,
    Handoff,
    Evidence,
    RepoDoc,
}

impl NoteKind {
    pub const fn group_label(self) -> &'static str {
        match self {
            Self::Plan => "PLANS",
            Self::Decision => "DECISIONS",
            Self::Review | Self::Consult => "REVIEWS & CONSULTS",
            Self::Worktree => "WORKTREES",
            Self::Handoff => "HANDOFFS",
            Self::Evidence => "EVIDENCE",
            Self::RepoDoc => "WORKSPACE DOCS",
        }
    }

    pub const fn short_badge(self) -> &'static str {
        match self {
            Self::Plan => "Plan",
            Self::Decision => "Decision",
            Self::Review => "Review",
            Self::Consult => "Consult",
            Self::Worktree => "Sift Worktree",
            Self::Handoff => "Handoff",
            Self::Evidence => "Evidence",
            Self::RepoDoc => "Repo Doc",
        }
    }

    pub const fn sort_order(self) -> u8 {
        match self {
            Self::Plan => 0,
            Self::Decision => 1,
            Self::Review | Self::Consult => 2,
            Self::Worktree => 3,
            Self::Handoff => 4,
            Self::Evidence => 5,
            Self::RepoDoc => 6,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum BacklinkRelation {
    MotivatedBy,
    Spawned,
    ChallengedBy,
    HandedOff,
    MentionedIn,
}

impl BacklinkRelation {
    pub const fn label(self) -> &'static str {
        match self {
            Self::MotivatedBy => "Motivated by",
            Self::Spawned => "Spawned",
            Self::ChallengedBy => "Challenged by",
            Self::HandedOff => "Handed off",
            Self::MentionedIn => "Mentioned in",
        }
    }

    pub const fn sort_order(self) -> u8 {
        match self {
            Self::MotivatedBy => 0,
            Self::Spawned => 1,
            Self::ChallengedBy => 2,
            Self::HandedOff => 3,
            Self::MentionedIn => 4,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
#[allow(dead_code)]
pub enum FocusTarget {
    None,
    NeedsYou,
    Agent(ActorKey),
    Strand(String),
    Stage(String),
}

#[derive(Debug, Clone)]
pub struct StageColumn {
    pub id: String,
    pub header: String,
    pub caption: String,
    pub u_start: f32,
    pub u_end: f32,
    pub is_pivot_event: bool,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct FoldedCommit {
    pub sha: String,
    pub summary: String,
    pub is_worktree_edit: bool,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct SettledStrand {
    pub id: String,
    pub title: String,
    pub outcome: String,
    pub sha: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct Strand {
    pub id: String,
    pub title: String,
    pub subtitle: String,
    pub kind: StrandKind,
    pub owner: ActorKey,
    pub status: StrandStatus,
    pub lane: usize,
    /// Terraced vertical row in Macro view (`0` = v1 baseline, `1` = v2 upper terrace, `-1`/`-2` = lower spurs, `2` = upper branch).
    pub macro_row: i8,
    pub birth_u: f32,
    pub death_u: f32,
    pub primary_note_id: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct Station {
    pub id: String,
    pub strand_id: String,
    pub stage_id: String,
    pub u: f32,
    pub kind: StationKind,
    pub label: String,
    pub short_label: String,
    pub sublabel: String,
    pub priority: u8,
    pub sha: Option<String>,
    pub actor: ActorKey,
    pub provenance: ProvenanceTier,
    pub citation: String,
    pub note_id: String,
    pub macro_terrace: u8, // 0 = v1, 1 = v2
    pub is_new_delta: bool,
}

#[derive(Debug, Clone)]
pub struct WhyStory {
    pub badge: String,
    pub title: String,
    pub steps: Vec<String>,
    pub primary_note_id: String,
    pub strand_label: String,
    pub lit_strands: Vec<String>,
    pub lit_stations: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct LatencyBar {
    pub title: String,
    pub ceiling_ms: f32,
    pub pass_label: String,
    pub pass_ms: f32,
    pub fail_label: String,
    pub fail_ms: f32,
    pub caption: String,
    pub link_note_id: Option<String>,
}

#[derive(Debug, Clone)]
pub struct VoiceEntry {
    pub actor: ActorKey,
    pub role_label: String,
    pub stamp: String,
    pub stamp_tone: Tone,
    pub summary: String,
    pub evidence_chip: Option<String>,
}

#[derive(Debug, Clone)]
pub struct CompareSection {
    pub heading: String,
    pub v1_badge: String,
    pub v2_badge: String,
    pub rationale_note_id: String,
    pub rationale_label: String,
    pub v1_lines: Vec<String>,
    pub v2_lines: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct ReadinessSummary {
    pub execution: String,
    pub tests: String,
    pub review: String,
    pub merge: String,
    pub cli_command: String,
}

#[derive(Debug, Clone)]
pub struct VaultNote {
    pub id: String,
    pub slug: String,
    pub title: String,
    pub short_graph_label: String,
    pub kind: NoteKind,
    pub status: String,
    pub status_tone: Tone,
    pub owner_label: String,
    pub actors: Vec<ActorKey>,
    pub plan_rev: String,
    pub strand_id: String,
    pub station_id: String,
    pub breadcrumb: Vec<String>,
    pub properties: Vec<(String, String)>,
    pub callout_title: Option<String>,
    pub callout_body: Option<String>,
    pub callout_tone: Tone,
    pub readiness: Option<ReadinessSummary>,
    pub markdown: String,
    pub diff_header: Option<String>,
    pub diff_stats: Option<(usize, usize)>,
    pub diff_lines: Vec<DiffLine>,
    pub math_title: Option<String>,
    pub math_expr: Option<String>,
    pub math_caption: Option<String>,
    pub latency_bar: Option<LatencyBar>,
    pub voices: Vec<VoiceEntry>,
    pub compare_sections: Vec<CompareSection>,
    pub proof_tiers: Vec<String>,
    pub cli_command: String,
    pub disk_path: Option<PathBuf>,
    pub disk_fingerprint: Option<(u64, u64)>,
    pub is_writable_repo_doc: bool,
    pub is_ghost: bool,
    pub is_virtual_compare: bool,
}

#[derive(Debug, Clone)]
pub struct BacklinkEntry {
    pub source_note_id: String,
    pub source_title: String,
    pub snippet: String,
    pub relation: BacklinkRelation,
    pub target_station_id: String,
}

#[derive(Debug, Clone)]
pub struct StarNeighbor {
    pub note_id: String,
    pub short_label: String,
    pub relation: BacklinkRelation,
    pub station_id: String,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub struct ProjectGraph {
    pub project_name: String,
    pub milestone_label: String,
    pub plan_summary: String,
    pub macro_story: String,
    pub needs_merge_count: usize,
    pub needs_merge_note_id: String,
    pub delta_badge: Option<String>,
    pub is_demo: bool,
    pub stages: Vec<StageColumn>,
    pub strands: Vec<Strand>,
    pub settled_group_label: String,
    pub settled_strands: Vec<SettledStrand>,
    pub folded_run_commits: Vec<FoldedCommit>,
    pub stations: Vec<Station>,
    pub edges: Vec<GraphEdge>,
    pub consult_arches: Vec<ConsultArchOverlay>,
    pub folded_runs: Vec<FoldedRunOverlay>,
    pub handoff_gates: Vec<HandoffGateOverlay>,
    pub pivot_zones: Vec<PivotZoneOverlay>,
    pub notes: Vec<VaultNote>,
    pub backlinks_by_note: HashMap<String, Vec<BacklinkEntry>>,
    pub outgoing_by_note: HashMap<String, Vec<String>>,
    pub default_note_id: String,
    pub workspace_path: Option<PathBuf>,
    pub pivot_weir_u: f32,
    pub handoff_gate_u: f32,
    pub now_u: f32,
}

impl ProjectGraph {
    pub fn note(&self, id: &str) -> Option<&VaultNote> {
        self.notes.iter().find(|n| n.id == id)
    }

    pub fn note_mut(&mut self, id: &str) -> Option<&mut VaultNote> {
        self.notes.iter_mut().find(|n| n.id == id)
    }

    pub fn station(&self, id: &str) -> Option<&Station> {
        self.stations.iter().find(|s| s.id == id)
    }

    pub fn strand(&self, id: &str) -> Option<&Strand> {
        self.strands.iter().find(|s| s.id == id)
    }

    pub fn resolve_note_id(&self, raw: &str) -> Option<String> {
        let (base, _) = split_doc_target(raw);
        let needle = base.trim().trim_end_matches(".md").to_ascii_lowercase();
        if needle.is_empty() {
            return None;
        }
        self.notes
            .iter()
            .find(|n| {
                n.id.to_ascii_lowercase() == needle
                    || n.slug.trim_end_matches(".md").to_ascii_lowercase() == needle
                    || n.title.to_ascii_lowercase() == needle
                    || n.id
                        .replace('-', " ")
                        .to_ascii_lowercase()
                        == needle.replace('-', " ")
            })
            .map(|n| n.id.clone())
    }

    pub fn backlinks_for(&self, note_id: &str) -> &[BacklinkEntry] {
        let resolved = self
            .note(note_id)
            .filter(|n| n.is_virtual_compare)
            .map(|_| "V3-Master-Roadmap")
            .unwrap_or(note_id);
        self.backlinks_by_note
            .get(resolved)
            .map(|v| v.as_slice())
            .unwrap_or(&[])
    }

    pub fn outgoing_for(&self, note_id: &str) -> Vec<&VaultNote> {
        let Some(ids) = self.outgoing_by_note.get(note_id) else {
            return Vec::new();
        };
        ids.iter().filter_map(|id| self.note(id)).collect()
    }

    pub fn star_neighbors(&self, note_id: &str) -> Vec<StarNeighbor> {
        let mut seen = HashMap::<String, StarNeighbor>::new();
        for bl in self.backlinks_for(note_id) {
            if bl.source_note_id == note_id {
                continue;
            }
            if let Some(n) = self.note(&bl.source_note_id) {
                seen.entry(n.id.clone()).or_insert_with(|| StarNeighbor {
                    note_id: n.id.clone(),
                    short_label: n.short_graph_label.clone(),
                    relation: bl.relation,
                    station_id: n.station_id.clone(),
                });
            }
        }
        for out in self.outgoing_for(note_id) {
            if out.id == note_id || out.is_ghost {
                continue;
            }
            seen.entry(out.id.clone()).or_insert_with(|| StarNeighbor {
                note_id: out.id.clone(),
                short_label: out.short_graph_label.clone(),
                relation: BacklinkRelation::MentionedIn,
                station_id: out.station_id.clone(),
            });
        }
        let mut list: Vec<StarNeighbor> = seen.into_values().collect();
        list.sort_by(|a, b| {
            a.relation
                .sort_order()
                .cmp(&b.relation.sort_order())
                .then_with(|| a.short_label.cmp(&b.short_label))
        });
        list.truncate(6);
        list
    }

    pub fn why_story_for(&self, focus: &FocusTarget) -> Option<WhyStory> {
        match focus {
            FocusTarget::None => None,
            FocusTarget::NeedsYou => {
                if self.is_demo {
                    Some(WhyStory {
                        badge: "WHY FOCUS · NEEDS YOU".into(),
                        title: "Why Waveguide Clamp needs you".into(),
                        steps: vec![
                            "Blind review flagged 4× at 1.94 ms (ceiling 1.50 ms)".into(),
                            "Plan Rev 2 pivoted to 2× Real-Time Lock + ±0.98 clamp".into(),
                            "Claude wrote worktree @ 9917a64, Codex approved, 42/42 pass".into(),
                        ],
                        primary_note_id: "Waveguide-Clamp".into(),
                        strand_label: "Waveguide Clamp (±0.98)".into(),
                        lit_strands: vec!["wg".into(), "rt2x".into(), "os4x".into()],
                        lit_stations: vec![
                            "rev148".into(),
                            "weir".into(),
                            "e559".into(),
                            "clasp".into(),
                            "wg".into(),
                        ],
                    })
                } else {
                    let target = self
                        .notes
                        .iter()
                        .find(|n| n.id == self.needs_merge_note_id)
                        .or_else(|| self.notes.first())?;
                    Some(WhyStory {
                        badge: "WHY FOCUS · NEEDS YOU".into(),
                        title: format!("Why {} needs attention", target.title),
                        steps: vec![
                            format!("Status: {} · owner {}", target.status, target.owner_label),
                            target
                                .callout_body
                                .clone()
                                .unwrap_or_else(|| "Review evidence and verify before merging.".into()),
                            format!("Open {} for full context and CLI actions", target.title),
                        ],
                        primary_note_id: target.id.clone(),
                        strand_label: target.title.clone(),
                        lit_strands: vec![target.strand_id.clone()],
                        lit_stations: vec![target.station_id.clone()],
                    })
                }
            }
            FocusTarget::Agent(actor) => {
                let name = match actor {
                    ActorKey::Claude => "Claude",
                    ActorKey::Codex => "Codex",
                    ActorKey::Antigravity => "Antigravity",
                    ActorKey::OpenCode => "OpenCode",
                    _ => "Agent",
                };
                let lit_stations: Vec<String> = self
                    .stations
                    .iter()
                    .filter(|s| s.actor == *actor)
                    .map(|s| s.id.clone())
                    .collect();
                let lit_strands: Vec<String> = self
                    .strands
                    .iter()
                    .filter(|st| {
                        st.owner == *actor
                            || self
                                .stations
                                .iter()
                                .any(|s| s.strand_id == st.id && s.actor == *actor)
                    })
                    .map(|st| st.id.clone())
                    .collect();
                let primary_note_id = if self.is_demo && *actor == ActorKey::Codex {
                    "Live-Consult-Jitter-38s".into()
                } else if self.is_demo && *actor == ActorKey::Claude {
                    "Waveguide-Clamp".into()
                } else {
                    self.stations
                        .iter()
                        .find(|s| s.actor == *actor)
                        .map(|s| s.note_id.clone())
                        .unwrap_or_else(|| self.default_note_id.clone())
                };
                let steps = if self.is_demo && *actor == ActorKey::Codex {
                    vec![
                        "Co-reviewed 4× oversampling in Blind Review audio-rs#148 (1.94 ms)".into(),
                        "Picked up Win 11 → Fedora 45 handoff 14m ago for Linux PipeWire QA".into(),
                        "Currently qualifying Fedora QA (r-123) and consulting Claude (38s)".into(),
                    ]
                } else if self.is_demo && *actor == ActorKey::Claude {
                    vec![
                        "Landed 2× Real-Time Lock (1.18 ms p99 · 0 xruns) into merge 9917a64".into(),
                        "Forked isolated worktree job_d385d261 @ 9917a64 for Waveguide Clamp".into(),
                        "All 42/42 DSP tests green and peer-reviewed by Codex — awaiting merge".into(),
                    ]
                } else {
                    vec![
                        format!("{name} is associated with {} station(s) on this map", lit_stations.len()),
                        format!("Active across {} commitment strand(s)", lit_strands.len()),
                        "Click Open Note to inspect the latest artifact or transcript".into(),
                    ]
                };
                Some(WhyStory {
                    badge: format!("WHY FOCUS · {}", name.to_ascii_uppercase()),
                    title: format!("What {name} is doing & why"),
                    steps,
                    primary_note_id,
                    strand_label: format!("{name} activity"),
                    lit_strands,
                    lit_stations,
                })
            }
            FocusTarget::Strand(sid) => {
                let st = self.strand(sid)?;
                let lit_stations: Vec<String> = self
                    .stations
                    .iter()
                    .filter(|s| s.strand_id == st.id)
                    .map(|s| s.id.clone())
                    .collect();
                Some(WhyStory {
                    badge: "WHY FOCUS · COMMITMENT".into(),
                    title: st.title.clone(),
                    steps: vec![
                        st.subtitle.clone(),
                        format!(
                            "Spans {} recorded station(s) on the commitment loom",
                            lit_stations.len().max(1)
                        ),
                        format!("Click Open Note to read {}", st.primary_note_id),
                    ],
                    primary_note_id: st.primary_note_id.clone(),
                    strand_label: st.title.clone(),
                    lit_strands: vec![st.id.clone()],
                    lit_stations,
                })
            }
            FocusTarget::Stage(stage_id) => {
                let stage = self.stages.iter().find(|s| s.id == *stage_id)?;
                let lit_stations: Vec<String> = self
                    .stations
                    .iter()
                    .filter(|s| s.stage_id == stage.id)
                    .map(|s| s.id.clone())
                    .collect();
                let lit_strands: Vec<String> = self
                    .stations
                    .iter()
                    .filter(|s| s.stage_id == stage.id)
                    .map(|s| s.strand_id.clone())
                    .collect();
                let primary_note_id = lit_stations
                    .first()
                    .and_then(|sid| self.station(sid))
                    .map(|s| s.note_id.clone())
                    .unwrap_or_else(|| self.default_note_id.clone());
                Some(WhyStory {
                    badge: format!("WHY FOCUS · {}", stage.header),
                    title: if stage.caption.is_empty() {
                        stage.header.clone()
                    } else {
                        stage.caption.clone()
                    },
                    steps: vec![
                        format!("Stage interval spans {} map station(s)", lit_stations.len()),
                        "Related commitments highlighted; unrelated strands dimmed".into(),
                        "Press Esc or click empty canvas to clear focus".into(),
                    ],
                    primary_note_id,
                    strand_label: stage.header.clone(),
                    lit_strands,
                    lit_stations,
                })
            }
        }
    }

    /// Rich authentic `tecton07-plugin` M7 Audio Qualification dataset matching Iteration 4 (v4).
    pub fn demo_tecton07() -> Self {
        let stages = vec![
            StageColumn {
                id: "stage1".into(),
                header: "STAGE 1 · CORE DSP".into(),
                caption: "Locked v1 · 14 commits".into(),
                u_start: 35.0,
                u_end: 340.0,
                is_pivot_event: false,
            },
            StageColumn {
                id: "stage2v1".into(),
                header: "STAGE 2 · V1".into(),
                caption: "4× hit 1.94 ms".into(),
                u_start: 340.0,
                u_end: 455.0,
                is_pivot_event: false,
            },
            StageColumn {
                id: "rev2".into(),
                header: "PLAN REV 2".into(),
                caption: String::new(),
                u_start: 455.0,
                u_end: 585.0,
                is_pivot_event: true,
            },
            StageColumn {
                id: "stage2v2".into(),
                header: "STAGE 2 · V2 · PHYSICAL MODES".into(),
                caption: "1.18 ms merged · Win 11 → Fedora".into(),
                u_start: 585.0,
                u_end: 918.0,
                is_pivot_event: false,
            },
            StageColumn {
                id: "stage3".into(),
                header: "STAGE 3".into(),
                caption: "M7 release tag".into(),
                u_start: 918.0,
                u_end: 990.0,
                is_pivot_event: false,
            },
        ];

        let strands = vec![
            Strand {
                id: "wg".into(),
                title: "Waveguide Clamp (±0.98)".into(),
                subtitle: "Claude → Codex approved · awaiting your merge".into(),
                kind: StrandKind::Worktree,
                owner: ActorKey::Claude,
                status: StrandStatus::NeedsMerge,
                lane: 0,
                macro_row: -1,
                birth_u: 580.0,
                death_u: 918.0,
                primary_note_id: "Waveguide-Clamp".into(),
            },
            Strand {
                id: "core".into(),
                title: "Core DSP Foundation".into(),
                subtitle: "Shared · 14 commits · settled".into(),
                kind: StrandKind::Trunk,
                owner: ActorKey::Antigravity,
                status: StrandStatus::Settled,
                lane: 1,
                macro_row: 0,
                birth_u: 46.0,
                death_u: 642.0,
                primary_note_id: "Stage-1-Core-DSP".into(),
            },
            Strand {
                id: "rt2x".into(),
                title: "2× Real-Time Lock".into(),
                subtitle: "Claude · merged 9917a64 → v2 mainline".into(),
                kind: StrandKind::Branch,
                owner: ActorKey::Claude,
                status: StrandStatus::Merged,
                lane: 2,
                macro_row: 1,
                birth_u: 580.0,
                death_u: 702.0,
                primary_note_id: "M7-Stage-2-Plan".into(),
            },
            Strand {
                id: "qa".into(),
                title: "Audio QA & Linux Handoff".into(),
                subtitle: "Codex · qualifying Fedora 45".into(),
                kind: StrandKind::Branch,
                owner: ActorKey::Codex,
                status: StrandStatus::Active,
                lane: 3,
                macro_row: 1,
                birth_u: 702.0,
                death_u: 978.0,
                primary_note_id: "M7-Stage-2-Evidence".into(),
            },
            Strand {
                id: "os4x".into(),
                title: "4× Oversampling Path".into(),
                subtitle: "Retired at Plan Rev 2 · 1.94 ms".into(),
                kind: StrandKind::Branch,
                owner: ActorKey::Claude,
                status: StrandStatus::Retired,
                lane: 4,
                macro_row: 0,
                birth_u: 342.0,
                death_u: 460.0,
                primary_note_id: "Blind-Review-audio-rs-148".into(),
            },
        ];

        let settled_strands = vec![
            SettledStrand {
                id: "m6_io".into(),
                title: "Sampler Streaming I/O".into(),
                outcome: "async disk streamer · merged @ Shaping".into(),
                sha: "3a1f0c2".into(),
            },
            SettledStrand {
                id: "m6_modal".into(),
                title: "Modal Resonator Bank v1".into(),
                outcome: "64-mode SIMD resonator · merged @ Shaping".into(),
                sha: "7be42d9".into(),
            },
            SettledStrand {
                id: "m6_preset".into(),
                title: "Preset Schema v3".into(),
                outcome: "versioned preset schema · merged @ Shaping".into(),
                sha: "c05e1a4".into(),
            },
            SettledStrand {
                id: "m6_clap".into(),
                title: "CLAP / VST3 Host Shim".into(),
                outcome: "zero-alloc host event bridge · merged @ Shaping".into(),
                sha: "91d7f30".into(),
            },
        ];

        let folded_run_commits = vec![
            FoldedCommit { sha: "f71cc0c".into(), summary: "Lock-free ring buffer init".into(), is_worktree_edit: false },
            FoldedCommit { sha: "81b20e4".into(), summary: "Biquad state-space topology".into(), is_worktree_edit: false },
            FoldedCommit { sha: "a3e19d2".into(), summary: "SIMD filter kernel · 18/18 green".into(), is_worktree_edit: true },
            FoldedCommit { sha: "d04f81a".into(), summary: "Denormal flush & FTZ guard".into(), is_worktree_edit: false },
            FoldedCommit { sha: "4cb4f85".into(), summary: "Core DSP Stage 1 tag".into(), is_worktree_edit: false },
        ];

        let stations = vec![
            Station {
                id: "shape".into(),
                strand_id: "core".into(),
                stage_id: "stage1".into(),
                u: 46.0,
                kind: StationKind::Shaping,
                label: "Shaping · v1".into(),
                short_label: "8d99b3c".into(),
                sublabel: "8d99b3c".into(),
                priority: 80,
                sha: Some("8d99b3c".into()),
                actor: ActorKey::Antigravity,
                provenance: ProvenanceTier::Recorded,
                citation: "Recorded · plan commit 8d99b3c".into(),
                note_id: "V3-Master-Roadmap".into(),
                macro_terrace: 0,
                is_new_delta: false,
            },
            Station {
                id: "run14".into(),
                strand_id: "core".into(),
                stage_id: "stage1".into(),
                u: 215.0,
                kind: StationKind::FoldedRun,
                label: "14 commits · 3d".into(),
                short_label: "14 commits".into(),
                sublabel: "SIMD filter · 18/18".into(),
                priority: 65,
                sha: Some("4cb4f85".into()),
                actor: ActorKey::Claude,
                provenance: ProvenanceTier::Derived,
                citation: "Derived · git log f71cc0c..4cb4f85".into(),
                note_id: "Stage-1-Core-DSP".into(),
                macro_terrace: 0,
                is_new_delta: false,
            },
            Station {
                id: "d9a6".into(),
                strand_id: "core".into(),
                stage_id: "stage2v1".into(),
                u: 440.0,
                kind: StationKind::Commit,
                label: "d9a6ec1".into(),
                short_label: "d9a6ec1".into(),
                sublabel: "Core DSP parent".into(),
                priority: 45,
                sha: Some("d9a6ec1".into()),
                actor: ActorKey::Claude,
                provenance: ProvenanceTier::Recorded,
                citation: "Recorded · git commit d9a6ec1".into(),
                note_id: "Stage-1-Core-DSP".into(),
                macro_terrace: 0,
                is_new_delta: false,
            },
            Station {
                id: "rev148".into(),
                strand_id: "os4x".into(),
                stage_id: "stage2v1".into(),
                u: 398.0,
                kind: StationKind::BlindReview,
                label: "1.94 ms > 1.50 ms".into(),
                short_label: "1.94 ms".into(),
                sublabel: "Blind review · Cl × Cx".into(),
                priority: 85,
                sha: Some("ef62a29".into()),
                actor: ActorKey::Codex,
                provenance: ProvenanceTier::Recorded,
                citation: "Recorded · review_requests audio-rs#148".into(),
                note_id: "Blind-Review-audio-rs-148".into(),
                macro_terrace: 0,
                is_new_delta: false,
            },
            Station {
                id: "weir".into(),
                strand_id: "os4x".into(),
                stage_id: "rev2".into(),
                u: 520.0,
                kind: StationKind::PlanPivot,
                label: "Plan Rev 2".into(),
                short_label: "Rev 2".into(),
                sublabel: "Stage 2 refraction".into(),
                priority: 95,
                sha: Some("e559fdd".into()),
                actor: ActorKey::Antigravity,
                provenance: ProvenanceTier::Recorded,
                citation: "Recorded · decisions dec_rev2_2x_lock".into(),
                note_id: "Plan-Rev-2-ADR".into(),
                macro_terrace: 0,
                is_new_delta: false,
            },
            Station {
                id: "e559".into(),
                strand_id: "rt2x".into(),
                stage_id: "stage2v2".into(),
                u: 584.0,
                kind: StationKind::Commit,
                label: "e559fdd".into(),
                short_label: "e559fdd".into(),
                sublabel: "1.18 ms · 0 xruns".into(),
                priority: 60,
                sha: Some("e559fdd".into()),
                actor: ActorKey::Claude,
                provenance: ProvenanceTier::Recorded,
                citation: "Recorded · git commit e559fdd".into(),
                note_id: "M7-Stage-2-Plan".into(),
                macro_terrace: 1,
                is_new_delta: false,
            },
            Station {
                id: "clasp".into(),
                strand_id: "rt2x".into(),
                stage_id: "stage2v2".into(),
                u: 642.0,
                kind: StationKind::Merge,
                label: "Merge 9917a64".into(),
                short_label: "9917a64".into(),
                sublabel: "2 parents".into(),
                priority: 90,
                sha: Some("9917a64".into()),
                actor: ActorKey::Claude,
                provenance: ProvenanceTier::Recorded,
                citation: "Recorded · edit_merged · 9917a64".into(),
                note_id: "M7-Stage-2-Plan".into(),
                macro_terrace: 1,
                is_new_delta: false,
            },
            Station {
                id: "handoff".into(),
                strand_id: "qa".into(),
                stage_id: "stage2v2".into(),
                u: 702.0,
                kind: StationKind::Handoff,
                label: "Win 11 → Fedora 45".into(),
                short_label: "Win 11 → F45".into(),
                sublabel: "OS handoff · 14m ago".into(),
                priority: 88,
                sha: Some("9917a64".into()),
                actor: ActorKey::Codex,
                provenance: ProvenanceTier::Recorded,
                citation: "Recorded · handoffs hnd_win11_f45".into(),
                note_id: "Handoff-Win11-Fedora45".into(),
                macro_terrace: 1,
                is_new_delta: true,
            },
            Station {
                id: "wg".into(),
                strand_id: "wg".into(),
                stage_id: "stage2v2".into(),
                u: 918.0,
                kind: StationKind::NeedsMerge,
                label: "Waveguide Clamp".into(),
                short_label: "Clamp ◇".into(),
                sublabel: "Claude awaiting merge · 42/42".into(),
                priority: 100,
                sha: Some("job_d385d261".into()),
                actor: ActorKey::Claude,
                provenance: ProvenanceTier::Recorded,
                citation: "Recorded · dispatch_jobs job_d385d261 @ 9917a64".into(),
                note_id: "Waveguide-Clamp".into(),
                macro_terrace: 1,
                is_new_delta: false,
            },
            Station {
                id: "now".into(),
                strand_id: "qa".into(),
                stage_id: "stage2v2".into(),
                u: 918.0,
                kind: StationKind::LiveHead,
                label: "NOW · Fedora QA".into(),
                short_label: "NOW".into(),
                sublabel: "Codex qualifying · r-123".into(),
                priority: 98,
                sha: None,
                actor: ActorKey::Codex,
                provenance: ProvenanceTier::Recorded,
                citation: "Recorded · live consult Codex → Claude · 38s".into(),
                note_id: "Live-Consult-Jitter-38s".into(),
                macro_terrace: 1,
                is_new_delta: true,
            },
            Station {
                id: "m7tag".into(),
                strand_id: "qa".into(),
                stage_id: "stage3".into(),
                u: 978.0,
                kind: StationKind::Forecast,
                label: "Stage 3 · M7 Tag".into(),
                short_label: "M7 Tag".into(),
                sublabel: "forecast".into(),
                priority: 55,
                sha: None,
                actor: ActorKey::Antigravity,
                provenance: ProvenanceTier::Forecast,
                citation: "Forecast · planned post-QA release tag".into(),
                note_id: "M7-Stage-2-Evidence".into(),
                macro_terrace: 1,
                is_new_delta: false,
            },
        ];

        let wg_diff = vec![
            DiffLine { kind: DiffLineKind::Context, text: "--- a/crates/dsp/src/waveguide.rs".into() },
            DiffLine { kind: DiffLineKind::Context, text: "+++ b/crates/dsp/src/waveguide.rs".into() },
            DiffLine { kind: DiffLineKind::Hunk, text: "@@ -38,14 +38,25 @@ impl Waveguide {".into() },
            DiffLine { kind: DiffLineKind::Add, text: "+ /// Maximum reflection magnitude; keeps loop gain strictly below unity.".into() },
            DiffLine { kind: DiffLineKind::Add, text: "+ pub const R_MAX: f32 = 0.98;".into() },
            DiffLine { kind: DiffLineKind::Add, text: "+".into() },
            DiffLine { kind: DiffLineKind::Context, text: "  pub fn set_reflection(&mut self, r: f32) {".into() },
            DiffLine { kind: DiffLineKind::Del, text: "-     self.r = r;".into() },
            DiffLine { kind: DiffLineKind::Add, text: "+     self.r = clamp_reflection(r);".into() },
            DiffLine { kind: DiffLineKind::Context, text: "  }".into() },
            DiffLine { kind: DiffLineKind::Add, text: "+ #[inline]".into() },
            DiffLine { kind: DiffLineKind::Add, text: "+ pub fn clamp_reflection(r: f32) -> f32 {".into() },
            DiffLine { kind: DiffLineKind::Add, text: "+     if !r.is_finite() { return 0.0; }".into() },
            DiffLine { kind: DiffLineKind::Add, text: "+     r.clamp(-R_MAX, R_MAX)".into() },
            DiffLine { kind: DiffLineKind::Add, text: "+ }".into() },
        ];

        let compare_sections = vec![
            CompareSection {
                heading: "Plan of record".into(),
                v1_badge: "RETIRED OR CHANGED IN V2".into(),
                v2_badge: "REVISED IN V2".into(),
                rationale_note_id: "Plan-Rev-2-ADR".into(),
                rationale_label: "WHY? PLAN REV 2 ADR ↗".into(),
                v1_lines: vec![
                    "Shaped at `8d99b3c`. No revisions. Stage 2 rests entirely on the 4× oversampling path.".into(),
                ],
                v2_lines: vec![
                    "Shaped at `8d99b3c`, revised once at Plan Rev 2 → `e559fdd`. Stage 2 rests on 2× Real-Time Lock plus a feedback clamp.".into(),
                ],
            },
            CompareSection {
                heading: "Commitments".into(),
                v1_badge: "RETIRED OR CHANGED IN V2".into(),
                v2_badge: "REVISED IN V2".into(),
                rationale_note_id: "Blind-Review-audio-rs-148".into(),
                rationale_label: "WHY? BLIND REVIEW AUDIO-RS#148 ↗".into(),
                v1_lines: vec![
                    "• Core DSP Foundation — 14 commits".into(),
                    "• 4× Oversampling Path — p99 ≤ 1.50 ms at 4×".into(),
                    "• Stage 2 exit: 4× polyphase on all physical voices".into(),
                    "• Audio QA & Linux Handoff".into(),
                ],
                v2_lines: vec![
                    "• Core DSP Foundation — 14 commits".into(),
                    "• ~~4× Oversampling Path~~ — retired at Rev 2 (1.94 ms p99)".into(),
                    "• 2× Real-Time Lock — 2× + locked RT budget".into(),
                    "• Waveguide Clamp (±0.98) — bound loop gain below unity".into(),
                    "• Stage 2 exit: 1.18 ms p99 · 0 xruns on Win 11 + Fedora 45".into(),
                    "• Audio QA & Linux Handoff".into(),
                ],
            },
            CompareSection {
                heading: "Milestones".into(),
                v1_badge: "RETIRED OR CHANGED IN V2".into(),
                v2_badge: "REVISED IN V2".into(),
                rationale_note_id: "Blind-Review-audio-rs-148".into(),
                rationale_label: "WHY? BLIND REVIEW AUDIO-RS#148 ↗".into(),
                v1_lines: vec![
                    "Stage 2 · v1 — 4× oversampling · exit when p99 ≤ 1.50 ms.".into(),
                ],
                v2_lines: vec![
                    "Stage 2 · v2 — 2× RT Lock + Waveguide Clamp · exit at 1.18 ms p99 · 0 xruns · 1 merge pending.".into(),
                ],
            },
        ];

        let notes = vec![
            VaultNote {
                id: "Waveguide-Clamp".into(),
                slug: "Waveguide-Clamp.md".into(),
                title: "Waveguide Clamp (±0.98)".into(),
                short_graph_label: "Clamp".into(),
                kind: NoteKind::Worktree,
                status: "awaiting merge".into(),
                status_tone: Tone::Warn,
                owner_label: "Claude → Codex".into(),
                actors: vec![ActorKey::Claude, ActorKey::Codex],
                plan_rev: "plan v2".into(),
                strand_id: "wg".into(),
                station_id: "wg".into(),
                breadcrumb: vec!["tecton07-plugin".into(), "Waveguide Clamp (±0.98)".into(), "Waveguide-Clamp.md".into()],
                properties: vec![
                    ("status".into(), "awaiting merge".into()),
                    ("owner".into(), "Claude → Codex".into()),
                    ("plan_rev".into(), "plan v2".into()),
                    ("worktree".into(), "job_d385d261 @ 9917a64".into()),
                    ("execution".into(), "green".into()),
                    ("tests".into(), "42/42 @ 9917a64".into()),
                    ("peer_review".into(), "Codex approved".into()),
                    ("kind".into(), "Sift Worktree".into()),
                ],
                callout_title: Some("Needs your merge".into()),
                callout_body: Some(
                    "Written by Claude in isolated worktree `job_d385d261` (base `9917a64`), peer-reviewed by Codex. Passing branch tests are not a merge — nothing merges without you.".into(),
                ),
                callout_tone: Tone::Warn,
                readiness: Some(ReadinessSummary {
                    execution: "green".into(),
                    tests: "42/42 @ 9917a64".into(),
                    review: "Codex approved".into(),
                    merge: "awaiting you".into(),
                    cli_command: "sift edit merge job_d385d261 --workspace ~/repos/tecton07-plugin".into(),
                }),
                markdown: "## Change\n\nClamp the waveguide reflection coefficient to `|r| ≤ 0.98` so loop gain can never exceed unity under extreme drive.\n\n## Tests\n\n- [x] `waveguide::clamp_bounds` — `r` saturates cleanly at ±0.98 and guards NaN\n- [x] `waveguide::passive_sweep` — `|Loss| ≤ 1` across `0…π` at 48 kHz\n- [x] 40 existing DSP tests unchanged and passing on base `9917a64`\n- [ ] Fedora PipeWire `q256` soak after merge — tracked in [[M7-Stage-2-Evidence]]\n\n## Context\n\nCo-triggered at [[Plan-Rev-2-ADR]] alongside [[M7-Stage-2-Plan]]. Forked cleanly from merge clasp `9917a64` on Windows before [[Handoff-Win11-Fedora45]] and referenced in [[Live-Consult-Jitter-38s]].".into(),
                diff_header: Some("crates/dsp/src/waveguide.rs".into()),
                diff_stats: Some((14, 3)),
                diff_lines: wg_diff,
                math_title: Some("Passivity Invariant".into()),
                math_expr: Some(r"\frac{Y(z)}{F(z)} = \frac{1 + r z^{-1}}{C(z)}, \qquad |\mathrm{Loss}(e^{j\omega})| \le 1,\; |r| \le 0.98".into()),
                math_caption: Some("filtered reflection · passive loss · clamped coefficient".into()),
                latency_bar: None,
                voices: vec![],
                compare_sections: vec![],
                proof_tiers: vec!["DB SHA".into(), "Git DAG".into()],
                cli_command: "sift edit diff job_d385d261 --workspace ~/repos/tecton07-plugin".into(),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            },
            VaultNote {
                id: "Plan-Rev-2-ADR".into(),
                slug: "Plan-Rev-2-ADR.md".into(),
                title: "Plan Rev 2 · ADR".into(),
                short_graph_label: "Rev 2 ADR".into(),
                kind: NoteKind::Decision,
                status: "accepted".into(),
                status_tone: Tone::Ok,
                owner_label: "Claude + Codex (independent)".into(),
                actors: vec![ActorKey::Claude, ActorKey::Codex, ActorKey::Antigravity],
                plan_rev: "plan v1 → v2".into(),
                strand_id: "os4x".into(),
                station_id: "weir".into(),
                breadcrumb: vec!["tecton07-plugin".into(), "Plan & Roadmap".into(), "Plan-Rev-2-ADR.md".into()],
                properties: vec![
                    ("status".into(), "accepted".into()),
                    ("reviewers".into(), "Claude + Codex (independent)".into()),
                    ("transition".into(), "plan v1 → v2".into()),
                    ("commits".into(), "8d99b3c → e559fdd".into()),
                    ("decision_id".into(), "dec_rev2_2x_lock".into()),
                ],
                callout_title: Some("Decision · retire 4×, adopt 2× Real-Time Lock + Waveguide Clamp".into()),
                callout_body: Some(
                    "Accepted at `e559fdd` after two agents reviewed audio-rs#148 independently. Plan v1 → v2 in one revision.".into(),
                ),
                callout_tone: Tone::Warn,
                readiness: None,
                markdown: "## Context\n\nStage 2 of [[V3-Master-Roadmap]] committed to 4× polyphase oversampling for all physical-mode voices, inside a hard **1.50 ms p99** callback ceiling at 48 kHz / 128 frames. The prototype at `ef62a29` was measured before any more work was stacked on it.\n\n## Options Considered\n\n1. **Tune 4× polyphase** — rejected: filter bank alone consumes 1.62 ms before waveguide modulation.\n2. **2× Real-Time Lock + Waveguide Clamp** — accepted: lands at **1.18 ms p99 · 0 xruns** while bounding high-frequency loop gain.\n3. **Hybrid dynamic oversampling** — deferred post-M7 due to phase discontinuity on voice steal.\n\n## Consequences\n\n- Retired `4× Oversampling Path` (deferred post-M7).\n- Spawned [[M7-Stage-2-Plan]] (`2× Real-Time Lock`, merged in `9917a64`).\n- Co-triggered [[Waveguide-Clamp]] (inferred rationale link; Git worktree forked from `9917a64`).".into(),
                diff_header: None,
                diff_stats: None,
                diff_lines: vec![],
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: Some(LatencyBar {
                    title: "Evidence · p99 callback latency".into(),
                    ceiling_ms: 1.50,
                    pass_label: "2× = 1.18 ms".into(),
                    pass_ms: 1.18,
                    fail_label: "4× = 1.94 ms".into(),
                    fail_ms: 1.94,
                    caption: "4× missed the ceiling by 0.44 ms (filter-bound, r-114). 2× with a locked RT thread measured 1.18 ms on Win 11 (r-118).".into(),
                    link_note_id: Some("Blind-Review-audio-rs-148".into()),
                }),
                voices: vec![
                    VoiceEntry {
                        actor: ActorKey::Claude,
                        role_label: "Claude · independent review".into(),
                        stamp: "ADOPTED".into(),
                        stamp_tone: Tone::Ok,
                        summary: "4× oversampling is polyphase filter-bound at 1.94 ms p99; drop to 2× with pre-allocated voice pool and explicit waveguide clamp.".into(),
                        evidence_chip: Some("ev_r114 · 1.94 ms".into()),
                    },
                    VoiceEntry {
                        actor: ActorKey::Codex,
                        role_label: "Codex · independent review".into(),
                        stamp: "ADOPTED".into(),
                        stamp_tone: Tone::Ok,
                        summary: "Confirmed filter bottleneck independently. Verify |r| ≤ 0.98 passivity sweep across Nyquist at 2× before M7 tag.".into(),
                        evidence_chip: Some("audio-rs#148".into()),
                    },
                ],
                compare_sections: compare_sections.clone(),
                proof_tiers: vec!["Markdown Ref".into(), "DB SHA".into()],
                cli_command: "sift inspect plan --diff 8d99b3c..e559fdd --workspace ~/repos/tecton07-plugin".into(),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            },
            VaultNote {
                id: "V3-Master-Roadmap".into(),
                slug: "V3-Master-Roadmap.md".into(),
                title: "V3 Master Roadmap".into(),
                short_graph_label: "Roadmap".into(),
                kind: NoteKind::Plan,
                status: "active · v2".into(),
                status_tone: Tone::Info,
                owner_label: "Shared · plan of record".into(),
                actors: vec![ActorKey::Antigravity, ActorKey::Claude, ActorKey::Codex],
                plan_rev: "plan v2".into(),
                strand_id: "core".into(),
                station_id: "shape".into(),
                breadcrumb: vec!["tecton07-plugin".into(), "Plan & Roadmap".into(), "V3-Master-Roadmap.md".into()],
                properties: vec![
                    ("status".into(), "active · v2".into()),
                    ("shaped_at".into(), "8d99b3c".into()),
                    ("revised_at".into(), "e559fdd (Plan Rev 2)".into()),
                    ("ceiling".into(), "1.50 ms p99 @ 48 kHz / 128".into()),
                ],
                callout_title: Some("Plan of record · Revision 2".into()),
                callout_body: Some(
                    "Shaped at `8d99b3c`, revised once at [[Plan-Rev-2-ADR]] (`e559fdd`). Stage 2 rests on 2× Real-Time Lock plus a bounded waveguide clamp.".into(),
                ),
                callout_tone: Tone::Info,
                readiness: None,
                markdown: "## Commitments\n\n- **Core DSP Foundation** — 14 commits settled in [[Stage-1-Core-DSP]].\n- ~~4× Oversampling Path~~ — retired at [[Plan-Rev-2-ADR]] after [[Blind-Review-audio-rs-148]] measured `1.94 ms p99`.\n- **2× Real-Time Lock** — [[M7-Stage-2-Plan]] merged as two-parent clasp `9917a64` (==1.18 ms p99 · 0 xruns==).\n- **Waveguide Clamp (±0.98)** — [[Waveguide-Clamp]] worktree green @ `9917a64`, waiting on your merge.\n- **Audio QA & Linux Handoff** — [[Handoff-Win11-Fedora45]] picked up by Codex; evidence tracked in [[M7-Stage-2-Evidence]].\n\n## Stage 3 Forecast\n\nAfter [[Waveguide-Clamp]] merges and Fedora PipeWire soak passes, draft [[M7-Release-Notes]] and tag `v0.7.0-m7`.".into(),
                diff_header: None,
                diff_stats: None,
                diff_lines: vec![],
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: None,
                voices: vec![],
                compare_sections: compare_sections.clone(),
                proof_tiers: vec!["Git DAG".into(), "Markdown Ref".into()],
                cli_command: "sift inspect doc planning/V3-Master-Roadmap.md --workspace ~/repos/tecton07-plugin".into(),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            },
            VaultNote {
                id: "M7-Stage-2-Plan".into(),
                slug: "M7-Stage-2-Plan.md".into(),
                title: "M7 Stage 2 Plan".into(),
                short_graph_label: "Stage 2 Plan".into(),
                kind: NoteKind::Plan,
                status: "merged".into(),
                status_tone: Tone::Ok,
                owner_label: "Claude".into(),
                actors: vec![ActorKey::Claude],
                plan_rev: "plan v2".into(),
                strand_id: "rt2x".into(),
                station_id: "clasp".into(),
                breadcrumb: vec!["tecton07-plugin".into(), "2× Real-Time Lock".into(), "M7-Stage-2-Plan.md".into()],
                properties: vec![
                    ("status".into(), "merged".into()),
                    ("owner".into(), "Claude".into()),
                    ("plan_rev".into(), "plan v2".into()),
                    ("merge_sha".into(), "9917a64".into()),
                ],
                callout_title: Some("Outcome".into()),
                callout_body: Some(
                    "2× oversampling with a locked real-time budget hit **1.18 ms p99 · 0 xruns** on Win 11 and merged as the two-parent clasp `9917a64` — which became the v2 mainline handed off to Fedora 45.".into(),
                ),
                callout_tone: Tone::Ok,
                readiness: None,
                markdown: "## Goal\n\nDeliver physical-mode voices inside the ==1.50 ms p99 ceiling== set in [[V3-Master-Roadmap]], replacing the retired 4× path per [[Plan-Rev-2-ADR]].\n\n## Approach\n\n1. Run the sampler and modal bank at 2× with a half-band decimator.\n2. Lock the audio thread: no allocation, no locks, pre-sized voice pool.\n3. Bound waveguide feedback separately — co-triggered as [[Waveguide-Clamp]].\n\n## Merge Clasp\n\nThe Core DSP line from [[Stage-1-Core-DSP]] (`d9a6ec1`) and the RT Lock line (`e559fdd`) were joined in one merge commit `9917a64`. The [[Waveguide-Clamp]] worktree later forked from this exact commit.".into(),
                diff_header: None,
                diff_stats: None,
                diff_lines: vec![],
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: None,
                voices: vec![],
                compare_sections: vec![],
                proof_tiers: vec!["Git DAG".into(), "Markdown Ref".into()],
                cli_command: "git show --stat 9917a64".into(),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            },
            VaultNote {
                id: "Blind-Review-audio-rs-148".into(),
                slug: "Blind-Review-audio-rs-148.md".into(),
                title: "Blind Review · audio-rs#148".into(),
                short_graph_label: "Blind Review".into(),
                kind: NoteKind::Review,
                status: "revealed · consensus".into(),
                status_tone: Tone::Purp,
                owner_label: "Claude × Codex (blind)".into(),
                actors: vec![ActorKey::Claude, ActorKey::Codex],
                plan_rev: "plan v1 → v2".into(),
                strand_id: "os4x".into(),
                station_id: "rev148".into(),
                breadcrumb: vec!["tecton07-plugin".into(), "Reviews & Consults".into(), "Blind-Review-audio-rs-148.md".into()],
                properties: vec![
                    ("status".into(), "revealed · consensus".into()),
                    ("mode".into(), "independent blind review".into()),
                    ("target".into(), "ef62a29 (4× prototype)".into()),
                    ("outcome".into(), "triggered Plan Rev 2".into()),
                ],
                callout_title: Some("TL;DR Consensus · both agents: filter-bound → retire 4×".into()),
                callout_body: Some(
                    "Both Claude and Codex independently measured 4× oversampling over the 1.50 ms p99 budget (1.94 ms) and recommended pivoting to 2× + bounded waveguide feedback.".into(),
                ),
                callout_tone: Tone::Purp,
                readiness: None,
                markdown: "## Scope\n\nBlind two-vendor audit of `ef62a29` (`4× polyphase oversampling`). Submissions were sealed until both completed so neither model anchored the other.\n\n## Downstream Effect\n\nDirectly motivated [[Plan-Rev-2-ADR]], spawned [[M7-Stage-2-Plan]], and co-triggered [[Waveguide-Clamp]].".into(),
                diff_header: None,
                diff_stats: None,
                diff_lines: vec![],
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: Some(LatencyBar {
                    title: "Measured callback p99 · ef62a29 vs 2× replacement".into(),
                    ceiling_ms: 1.50,
                    pass_label: "2× = 1.18 ms".into(),
                    pass_ms: 1.18,
                    fail_label: "4× = 1.94 ms".into(),
                    fail_ms: 1.94,
                    caption: "Measured at 48 kHz / 128-frame buffer across 16 simultaneous voices.".into(),
                    link_note_id: Some("Plan-Rev-2-ADR".into()),
                }),
                voices: vec![
                    VoiceEntry {
                        actor: ActorKey::Claude,
                        role_label: "Claude · sealed verdict: request_changes".into(),
                        stamp: "CONVERGENT".into(),
                        stamp_tone: Tone::Ok,
                        summary: "Polyphase upsample/downsample filters take 1.62 ms alone; total p99 hits 1.94 ms (> 1.50 ms ceiling). Switch to 2× and clamp waveguide reflection.".into(),
                        evidence_chip: Some("1.94 ms p99".into()),
                    },
                    VoiceEntry {
                        actor: ActorKey::Codex,
                        role_label: "Codex · sealed verdict: request_changes".into(),
                        stamp: "CONVERGENT".into(),
                        stamp_tone: Tone::Ok,
                        summary: "Hotspot confirmed in `crates/dsp/src/oversample.rs`. Moving to 2× recovers ~0.75 ms headroom; add passivity test on |r| ≤ 0.98.".into(),
                        evidence_chip: Some("oversample.rs:148".into()),
                    },
                ],
                compare_sections: vec![],
                proof_tiers: vec!["DB SHA".into()],
                cli_command: "sift review show audio-rs#148 --workspace ~/repos/tecton07-plugin".into(),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            },
            VaultNote {
                id: "Live-Consult-Jitter-38s".into(),
                slug: "Consult-Live-Jitter-38s.md".into(),
                title: "Live Consult · Jitter 38s".into(),
                short_graph_label: "Live Consult".into(),
                kind: NoteKind::Consult,
                status: "active · 38s".into(),
                status_tone: Tone::Info,
                owner_label: "Codex → Claude".into(),
                actors: vec![ActorKey::Codex, ActorKey::Claude],
                plan_rev: "plan v2".into(),
                strand_id: "qa".into(),
                station_id: "now".into(),
                breadcrumb: vec!["tecton07-plugin".into(), "Audio QA & Linux Handoff".into(), "Consult-Live-Jitter-38s.md".into()],
                properties: vec![
                    ("status".into(), "active · 38s".into()),
                    ("caller".into(), "Codex (Fedora 45)".into()),
                    ("peer".into(), "Claude".into()),
                    ("run".into(), "r-123 · PipeWire q256".into()),
                ],
                callout_title: Some("Live Consultation · Codex asking Claude (38s)".into()),
                callout_body: Some(
                    "Codex spotted a periodic jitter spike on Fedora 45 PipeWire soak `r-123` and asked Claude whether unmerged Waveguide Clamp explains the resonance.".into(),
                ),
                callout_tone: Tone::Info,
                readiness: None,
                markdown: "## Question\n\nDuring the Fedora 45 PipeWire `q256` soak (`r-123`) picked up from [[Handoff-Win11-Fedora45]], callback jitter shows a periodic bump matching the waveguide delay length.\n\n## Hypothesis\n\nThe spike pattern is periodic with the waveguide delay length, which points directly to testing again once [[Waveguide-Clamp]] merges. Findings are being logged to [[M7-Stage-2-Evidence]].".into(),
                diff_header: None,
                diff_stats: None,
                diff_lines: vec![],
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: None,
                voices: vec![
                    VoiceEntry {
                        actor: ActorKey::Codex,
                        role_label: "Codex · question (38s ago)".into(),
                        stamp: "LIVE".into(),
                        stamp_tone: Tone::Info,
                        summary: "Seeing periodic +0.18 ms jitter peaks every delay period under high drive on Fedora 45. Does clamping |r| ≤ 0.98 eliminate the sub-normal tail?".into(),
                        evidence_chip: Some("r-123 · PipeWire".into()),
                    },
                    VoiceEntry {
                        actor: ActorKey::Claude,
                        role_label: "Claude · responding…".into(),
                        stamp: "OPEN".into(),
                        stamp_tone: Tone::Purp,
                        summary: "Checking denormal flush path in waveguide feedback loop against job_d385d261 before human merge.".into(),
                        evidence_chip: Some("job_d385d261".into()),
                    },
                ],
                compare_sections: vec![],
                proof_tiers: vec!["DB SHA".into()],
                cli_command: "sift thread show thr_jitter_r123 --workspace ~/repos/tecton07-plugin".into(),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            },
            VaultNote {
                id: "Handoff-Win11-Fedora45".into(),
                slug: "Handoff-Win11-Fedora45.md".into(),
                title: "Handoff · Win 11 → Fedora 45".into(),
                short_graph_label: "Handoff".into(),
                kind: NoteKind::Handoff,
                status: "picked up · 14m ago".into(),
                status_tone: Tone::Ok,
                owner_label: "Claude (Win 11) → Codex (Fedora 45)".into(),
                actors: vec![ActorKey::Claude, ActorKey::Codex],
                plan_rev: "plan v2".into(),
                strand_id: "qa".into(),
                station_id: "handoff".into(),
                breadcrumb: vec!["tecton07-plugin".into(), "Audio QA & Linux Handoff".into(), "Handoff-Win11-Fedora45.md".into()],
                properties: vec![
                    ("status".into(), "picked up · 14m ago".into()),
                    ("from".into(), "Win 11 · Claude".into()),
                    ("to".into(), "Fedora 45 · Codex".into()),
                    ("base_commit".into(), "9917a64".into()),
                ],
                callout_title: Some("Cross-OS Relay · Win 11 → Fedora 45".into()),
                callout_body: Some(
                    "Created on Windows 11 after merging `9917a64` and preparing the Waveguide Clamp worktree; picked up on Fedora 45 14m ago for PipeWire audio qualification.".into(),
                ),
                callout_tone: Tone::Ok,
                readiness: None,
                markdown: "## State at Handoff\n\n- **Last merged commit:** `9917a64` ([[M7-Stage-2-Plan]] — 1.18 ms p99 · 0 xruns on Win 11).\n- **Pending human merge:** [[Waveguide-Clamp]] worktree (`job_d385d261`), green 42/42, awaiting human merge.\n\n## Next Steps on Fedora 45\n\n- Run PipeWire `q256` soak test (`r-123`) and append results to [[M7-Stage-2-Evidence]].\n- Investigate any Linux jitter deltas in [[Live-Consult-Jitter-38s]].".into(),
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
                cli_command: "sift handoff latest --workspace ~/repos/tecton07-plugin".into(),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            },
            VaultNote {
                id: "M7-Stage-2-Evidence".into(),
                slug: "M7-Stage-2-Evidence.md".into(),
                title: "M7 Stage 2 Evidence".into(),
                short_graph_label: "QA Evidence".into(),
                kind: NoteKind::Evidence,
                status: "collecting · Fedora".into(),
                status_tone: Tone::Info,
                owner_label: "Codex".into(),
                actors: vec![ActorKey::Codex],
                plan_rev: "plan v2".into(),
                strand_id: "qa".into(),
                station_id: "m7tag".into(),
                breadcrumb: vec!["tecton07-plugin".into(), "Evidence".into(), "M7-Stage-2-Evidence.md".into()],
                properties: vec![
                    ("status".into(), "collecting · Fedora".into()),
                    ("owner".into(), "Codex".into()),
                    ("win11_p99".into(), "1.18 ms · 0 xruns".into()),
                    ("fedora_run".into(), "r-123 · in progress".into()),
                ],
                callout_title: Some("Qualification Log · M7 Audio Engine".into()),
                callout_body: Some(
                    "Windows 11 baseline passed (`1.18 ms p99 · 0 xruns`). Fedora 45 PipeWire soak (`r-123`) is running now; re-run queued after [[Waveguide-Clamp]] merges.".into(),
                ),
                callout_tone: Tone::Info,
                readiness: None,
                markdown: "## Qualification Matrix\n\n| Platform | Config | p99 Callback | Xruns | Status |\n| :--- | :--- | :---: | :---: | :--- |\n| Win 11 WASAPI | 48 kHz / 128 | `1.18 ms` | `0` | Passed (`9917a64`) |\n| Fedora 45 PipeWire | 48 kHz / 256 | `1.24 ms` | `0` | Qualifying (`r-123`) |\n\n## Follow-Up\n\n- Re-run Fedora soak with [[Waveguide-Clamp]] worktree merged.\n- Resolve jitter question in [[Live-Consult-Jitter-38s]].\n- Link final report into [[V3-Master-Roadmap]].".into(),
                diff_header: None,
                diff_stats: None,
                diff_lines: vec![],
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: None,
                voices: vec![],
                compare_sections: vec![],
                proof_tiers: vec!["Markdown Ref".into(), "DB SHA".into()],
                cli_command: "sift evidence list --workspace ~/repos/tecton07-plugin".into(),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            },
            VaultNote {
                id: "Stage-1-Core-DSP".into(),
                slug: "Stage-1-Core-DSP.md".into(),
                title: "Stage 1 · Core DSP Foundation".into(),
                short_graph_label: "Core DSP".into(),
                kind: NoteKind::Evidence,
                status: "settled · 14 commits".into(),
                status_tone: Tone::Ok,
                owner_label: "Shared".into(),
                actors: vec![ActorKey::Claude, ActorKey::Antigravity],
                plan_rev: "plan v1".into(),
                strand_id: "core".into(),
                station_id: "run14".into(),
                breadcrumb: vec!["tecton07-plugin".into(), "Core DSP Foundation".into(), "Stage-1-Core-DSP.md".into()],
                properties: vec![
                    ("status".into(), "settled · 14 commits".into()),
                    ("range".into(), "f71cc0c..d9a6ec1".into()),
                    ("tests".into(), "18/18 SIMD filter green".into()),
                ],
                callout_title: Some("Settled Foundation · 14 commits across 3 days".into()),
                callout_body: Some(
                    "Two early consults adopted; SIMD filter worktree merged cleanly (`18/18` tests green). Merged into v2 mainline at `9917a64`.".into(),
                ),
                callout_tone: Tone::Ok,
                readiness: None,
                markdown: "## Summary\n\nEstablished the lock-free audio ring buffer, denormal guards, and SIMD biquad filter bank (`a3e19d2`) governed by [[V3-Master-Roadmap]]. Merged cleanly with [[M7-Stage-2-Plan]] at clasp `9917a64`.".into(),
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
                cli_command: "git log --oneline f71cc0c..d9a6ec1".into(),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            },
            VaultNote {
                id: "M7-Release-Notes".into(),
                slug: "M7-Release-Notes.md".into(),
                title: "M7 Release Notes".into(),
                short_graph_label: "M7 Release".into(),
                kind: NoteKind::Plan,
                status: "not created yet".into(),
                status_tone: Tone::Muted,
                owner_label: "Stage 3 forecast".into(),
                actors: vec![],
                plan_rev: "plan v2".into(),
                strand_id: "qa".into(),
                station_id: "m7tag".into(),
                breadcrumb: vec!["tecton07-plugin".into(), "Stage 3".into(), "M7-Release-Notes.md".into()],
                properties: vec![("status".into(), "not created yet".into())],
                callout_title: None,
                callout_body: None,
                callout_tone: Tone::Muted,
                readiness: None,
                markdown: "Planned Stage 3 note linked from [[V3-Master-Roadmap]] — not created yet.".into(),
                diff_header: None,
                diff_stats: None,
                diff_lines: vec![],
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: None,
                voices: vec![],
                compare_sections: vec![],
                proof_tiers: vec!["Forecast".into()],
                cli_command: "sift status --workspace ~/repos/tecton07-plugin".into(),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: true,
                is_virtual_compare: false,
            },
        ];

        let mut g = Self {
            project_name: "tecton07-plugin".into(),
            milestone_label: "M7 Audio Qualification".into(),
            plan_summary: "plan v2 · e559fdd".into(),
            macro_story: "Shaped the plan → settled Core DSP (14 commits) → tried 4× → blind review triggered Plan Rev 2 → 2× RT Lock merged at 9917a64 → handed off to Fedora 45 where Codex qualifies QA now. Waiting on you: merge Waveguide Clamp.".into(),
            needs_merge_count: 1,
            needs_merge_note_id: "Waveguide-Clamp".into(),
            delta_badge: Some("2 new · 14m".into()),
            is_demo: true,
            stages,
            strands,
            settled_group_label: "+4 settled strands · M6 Audio Engine".into(),
            settled_strands,
            folded_run_commits,
            stations,
            edges: vec![],
            consult_arches: vec![],
            folded_runs: vec![],
            handoff_gates: vec![],
            pivot_zones: vec![],
            notes,
            backlinks_by_note: HashMap::new(),
            outgoing_by_note: HashMap::new(),
            default_note_id: "Waveguide-Clamp".into(),
            workspace_path: None,
            pivot_weir_u: 520.0,
            handoff_gate_u: 702.0,
            now_u: 918.0,
        };
        g.rebuild_link_index();
        g
    }

    /// Build a live `ProjectGraph` directly from a real `WatchSnapshot` (`sift.db` + workspace `.md` files).
    pub fn from_snapshot(snap: &WatchSnapshot) -> Self {
        if snap.is_demo || snap.strips.is_empty() {
            let mut demo = Self::demo_tecton07();
            if !snap.is_demo {
                demo.project_name = snap
                    .workspaces
                    .first()
                    .map(|w| w.project_name.clone())
                    .unwrap_or_else(|| "sift".into());
                demo.milestone_label = "No live Sift records yet — showing sample map".into();
            }
            return demo;
        }

        let project_name = snap
            .selected_workspace_id
            .as_deref()
            .and_then(|wid| snap.workspaces.iter().find(|w| w.workspace_id == wid))
            .or_else(|| snap.workspaces.first())
            .map(|w| w.project_name.clone())
            .unwrap_or_else(|| "Workspace".into());
        let workspace_root = snap
            .selected_workspace_id
            .as_deref()
            .and_then(|wid| snap.workspaces.iter().find(|w| w.workspace_id == wid))
            .or_else(|| snap.workspaces.first())
            .map(|w| PathBuf::from(&w.workspace_path))
            .unwrap_or_else(|| PathBuf::from("."));

        let mut active_strips = Vec::new();
        let mut settled_strands = Vec::new();
        for st in &snap.strips {
            if active_strips.len() < 5 && (!st.is_done && !st.is_stale || active_strips.len() < 2) {
                active_strips.push(st);
            } else {
                settled_strands.push(SettledStrand {
                    id: st.id.clone(),
                    title: st.title.clone(),
                    outcome: st.plain_status.clone(),
                    sha: st.status_badge.clone(),
                });
            }
        }
        if active_strips.is_empty() {
            for st in snap.strips.iter().take(5) {
                active_strips.push(st);
            }
        }

        let mut strands = Vec::new();
        let mut stations = Vec::new();
        let mut notes = Vec::new();
        let mut needs_merge_count = 0usize;
        let mut needs_merge_note_id = String::new();

        for (lane, st) in active_strips.iter().enumerate() {
            if st.needs_you {
                needs_merge_count += 1;
                if needs_merge_note_id.is_empty() {
                    needs_merge_note_id = st.id.clone();
                }
            }
            let owner = st
                .nodes
                .first()
                .map(|n| n.actor_key)
                .unwrap_or(ActorKey::Antigravity);
            let status = if st.needs_you {
                StrandStatus::NeedsMerge
            } else if st.is_active {
                StrandStatus::Active
            } else if st.is_done {
                StrandStatus::Settled
            } else {
                StrandStatus::Merged
            };
            let birth_u = 80.0 + (lane as f32 * 55.0).min(240.0);
            let death_u = if st.is_active || st.needs_you { 918.0 } else { 720.0 };

            strands.push(Strand {
                id: st.id.clone(),
                title: trunc_ellipsis(&st.title, 54),
                subtitle: trunc_ellipsis(&format!("{} · {}", st.status_badge, st.plain_status), 48),
                kind: if lane == 0 { StrandKind::Trunk } else if st.needs_you { StrandKind::Worktree } else { StrandKind::Branch },
                owner,
                status,
                lane,
                macro_row: match lane {
                    0 => 0,
                    1 => 1,
                    2 => -1,
                    3 => 2,
                    _ => -2,
                },
                birth_u,
                death_u,
                primary_note_id: st.id.clone(),
            });

            let node_count = st.nodes.len().clamp(1, 4);
            for (ni, node) in st.nodes.iter().take(node_count).enumerate() {
                let frac = if node_count == 1 {
                    1.0
                } else {
                    ni as f32 / (node_count - 1) as f32
                };
                let u = birth_u + (death_u - birth_u) * frac;
                let kind = if st.needs_you && ni + 1 == node_count {
                    StationKind::NeedsMerge
                } else if st.is_handoff && ni == 0 {
                    StationKind::Handoff
                } else if node.kind.contains("REVIEW") {
                    StationKind::BlindReview
                } else if node.kind.contains("DECISION") {
                    StationKind::PlanPivot
                } else if st.is_active && ni + 1 == node_count {
                    StationKind::LiveHead
                } else {
                    StationKind::Commit
                };
                stations.push(Station {
                    id: format!("{}_{}", st.id, ni),
                    strand_id: st.id.clone(),
                    stage_id: if u < 360.0 {
                        "stage1".into()
                    } else if u < 620.0 {
                        "stage2v1".into()
                    } else {
                        "stage2v2".into()
                    },
                    u,
                    kind,
                    label: trunc_ellipsis(&node.headline, 24),
                    short_label: trunc_ellipsis(&node.headline, 14),
                    sublabel: format!("{} · {}", node.actor, node.ts),
                    priority: if st.needs_you && ni + 1 == node_count { 95 } else if ni + 1 == node_count { 80 } else { 55 },
                    sha: None,
                    actor: node.actor_key,
                    provenance: ProvenanceTier::Recorded,
                    citation: format!("Recorded · {} · {}", node.kind, node.id),
                    note_id: st.id.clone(),
                    macro_terrace: if u >= 520.0 { 1 } else { 0 },
                    is_new_delta: node.is_unread,
                });
            }

            let mut md = String::new();
            let mut diff_header = None;
            let mut diff_lines = Vec::new();
            let mut voices = Vec::new();
            for node in &st.nodes {
                md.push_str(&format!("## {} ({} · {})\n\n{}\n\n", node.headline, node.actor, node.ts, node.body));
                if diff_lines.is_empty() && !node.diff_lines.is_empty() {
                    diff_header = node.diff_header.clone();
                    diff_lines = node.diff_lines.clone();
                }
                if let Some(ref dig) = node.digest {
                    for row in &dig.rows {
                        voices.push(VoiceEntry {
                            actor: row.actor_key,
                            role_label: format!("{} · {}", row.reviewer, row.verdict),
                            stamp: row.severity.to_ascii_uppercase(),
                            stamp_tone: if row.verdict.contains("approve") {
                                Tone::Ok
                            } else {
                                Tone::Warn
                            },
                            summary: row.note.clone(),
                            evidence_chip: Some(format!("{:.0}%", row.confidence * 100.0)),
                        });
                    }
                }
            }
            for dl in &st.doc_links {
                md.push_str(&format!("- Linked doc: [[{}]]\n", dl.display_short().trim_end_matches(".md")));
            }

            let note_kind = if st.is_handoff {
                NoteKind::Handoff
            } else if !diff_lines.is_empty() {
                NoteKind::Worktree
            } else if !voices.is_empty() {
                NoteKind::Review
            } else if st.id.starts_with("dec:") {
                NoteKind::Decision
            } else if st.id.starts_with("tsk:") {
                NoteKind::Plan
            } else {
                NoteKind::Consult
            };

            let short_graph_label: String = st.title.chars().take(16).collect();
            let first_station = format!("{}_0", st.id);
            notes.push(VaultNote {
                id: st.id.clone(),
                slug: format!("{}.md", st.id.replace(':', "_")),
                title: st.title.clone(),
                short_graph_label,
                kind: note_kind,
                status: st.status_badge.clone(),
                status_tone: st.status_tone,
                owner_label: st
                    .nodes
                    .first()
                    .map(|n| n.actor.clone())
                    .unwrap_or_else(|| "Sift".into()),
                actors: st.nodes.iter().map(|n| n.actor_key).collect(),
                plan_rev: st.temporal_bucket.clone(),
                strand_id: st.id.clone(),
                station_id: first_station,
                breadcrumb: vec![project_name.clone(), st.title.clone()],
                properties: vec![
                    ("status".into(), st.status_badge.clone()),
                    ("bucket".into(), st.temporal_bucket.clone()),
                    ("branch".into(), st.branch.clone().unwrap_or_else(|| "main".into())),
                    ("events".into(), st.nodes.len().to_string()),
                ],
                callout_title: Some(st.status_badge.clone()),
                callout_body: Some(st.plain_status.clone()),
                callout_tone: st.status_tone,
                readiness: if st.needs_you {
                    Some(ReadinessSummary {
                        execution: "recorded".into(),
                        tests: st
                            .proof
                            .as_ref()
                            .and_then(|p| p.check_status.clone())
                            .unwrap_or_else(|| "check db".into()),
                        review: st
                            .proof
                            .as_ref()
                            .and_then(|p| p.peer_verdict.clone())
                            .unwrap_or_else(|| "review pending".into()),
                        merge: "awaiting you".into(),
                        cli_command: st.cli_hint.clone(),
                    })
                } else {
                    None
                },
                markdown: md,
                diff_header,
                diff_stats: if diff_lines.is_empty() {
                    None
                } else {
                    let adds = diff_lines.iter().filter(|l| l.kind == DiffLineKind::Add).count();
                    let dels = diff_lines.iter().filter(|l| l.kind == DiffLineKind::Del).count();
                    Some((adds, dels))
                },
                diff_lines,
                math_title: None,
                math_expr: None,
                math_caption: None,
                latency_bar: None,
                voices,
                compare_sections: vec![],
                proof_tiers: vec!["DB SHA".into(), "Git DAG".into()],
                cli_command: st.cli_hint.clone(),
                disk_path: None,
                disk_fingerprint: None,
                is_writable_repo_doc: false,
                is_ghost: false,
                is_virtual_compare: false,
            });
        }

        // Also index real workspace Markdown files so Edward can browse & live-edit them (`Ctrl+E`)!
        let coop = load_coop_config(&workspace_root);
        let repo_docs = scan_workspace_markdown(&workspace_root, DEFAULT_VAULT_SCAN_LIMIT);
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
                .strip_prefix(&workspace_root)
                .map(|r| r.to_string_lossy().replace('\\', "/"))
                .unwrap_or_else(|_| p.to_string_lossy().to_string());
            let file_name = p
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("doc.md")
                .to_string();
            let stem = file_name.trim_end_matches(".md").to_string();
            let id = format!("doc:{}", rel);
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
            let short_graph_label: String = stem.chars().take(16).collect();
            let disk_fp = compute_bytes_fingerprint(raw_text.as_bytes());
            notes.push(VaultNote {
                id,
                slug: file_name.clone(),
                title,
                short_graph_label,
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
                    ("file".into(), rel.clone()),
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

        let default_note_id = if let Some(home_id) = coop_home_note_id {
            home_id
        } else if !needs_merge_note_id.is_empty() {
            needs_merge_note_id.clone()
        } else {
            notes
                .first()
                .map(|n| n.id.clone())
                .unwrap_or_else(|| "empty".into())
        };

        let stages = vec![
            StageColumn {
                id: "stage1".into(),
                header: "EARLIER HISTORY".into(),
                caption: format!("{} recorded streams", strands.len()),
                u_start: 40.0,
                u_end: 360.0,
                is_pivot_event: false,
            },
            StageColumn {
                id: "stage2v1".into(),
                header: "ACTIVE WORK".into(),
                caption: format!("{} live · {} needs you", snap.pulse.live_count, needs_merge_count),
                u_start: 360.0,
                u_end: 640.0,
                is_pivot_event: false,
            },
            StageColumn {
                id: "stage2v2".into(),
                header: "RECENT & NOW".into(),
                caption: format!("{} done · {} active agents", snap.pulse.done_count, snap.active_agents.len()),
                u_start: 640.0,
                u_end: 940.0,
                is_pivot_event: false,
            },
        ];

        let settled_count = settled_strands.len();
        let macro_story = format!(
            "Live Sift workspace {} — {} active commitment(s), {} settled, {} awaiting your review.",
            project_name,
            strands.len(),
            settled_count,
            needs_merge_count
        );

        let mut g = Self {
            project_name,
            milestone_label: format!("Live Sift · {}", snap.captured_at),
            plan_summary: format!("{} tasks · {} evidence", snap.total_tasks, snap.total_evidence),
            macro_story,
            needs_merge_count,
            needs_merge_note_id,
            delta_badge: if snap.pulse.live_count > 0 {
                Some(format!("{} live", snap.pulse.live_count))
            } else {
                None
            },
            is_demo: false,
            stages,
            strands,
            settled_group_label: format!("+{settled_count} settled items"),
            settled_strands,
            folded_run_commits: vec![],
            stations,
            edges: vec![],
            consult_arches: vec![],
            folded_runs: vec![],
            handoff_gates: vec![],
            pivot_zones: vec![],
            notes,
            backlinks_by_note: HashMap::new(),
            outgoing_by_note: HashMap::new(),
            default_note_id,
            workspace_path: Some(workspace_root),
            pivot_weir_u: 520.0,
            handoff_gate_u: 702.0,
            now_u: 918.0,
        };
        g.rebuild_link_index();
        g
    }

    /// Recompute outgoing links and typed causal backlinks across all notes.
    pub fn rebuild_link_index(&mut self) {
        self.outgoing_by_note.clear();
        self.backlinks_by_note.clear();

        let note_meta: Vec<(String, String, NoteKind, String, String, String)> = self
            .notes
            .iter()
            .map(|n| {
                let mut combined = n.markdown.clone();
                if let Some(ref b) = n.callout_body {
                    combined.push('\n');
                    combined.push_str(b);
                }
                (
                    n.id.clone(),
                    n.title.clone(),
                    n.kind,
                    n.station_id.clone(),
                    combined,
                    n.slug.clone(),
                )
            })
            .collect();

        for (src_id, src_title, src_kind, src_station, text, _) in &note_meta {
            let mut links = extract_wikilinks(text);
            for rel_target in extract_relative_md_links(text) {
                if !links.iter().any(|x| x == &rel_target) {
                    links.push(rel_target);
                }
            }
            let mut out_ids = Vec::new();
            for raw_target in links {
                let dst_id = self
                    .resolve_note_id(&raw_target)
                    .or_else(|| {
                        Path::new(&raw_target)
                            .file_name()
                            .and_then(|s| s.to_str())
                            .and_then(|fname| self.resolve_note_id(fname))
                    });
                let Some(dst_id) = dst_id else {
                    continue;
                };
                if dst_id == *src_id {
                    continue;
                }
                if !out_ids.contains(&dst_id) {
                    out_ids.push(dst_id.clone());
                }
                let snippet = extract_snippet_for_target(text, &raw_target);
                let relation = classify_relation(*src_kind, &snippet);
                self.backlinks_by_note
                    .entry(dst_id)
                    .or_default()
                    .push(BacklinkEntry {
                        source_note_id: src_id.clone(),
                        source_title: src_title.clone(),
                        snippet,
                        relation,
                        target_station_id: src_station.clone(),
                    });
            }
            self.outgoing_by_note.insert(src_id.clone(), out_ids);
        }

        for entries in self.backlinks_by_note.values_mut() {
            entries.sort_by(|a, b| {
                a.relation
                    .sort_order()
                    .cmp(&b.relation.sort_order())
                    .then_with(|| a.source_title.cmp(&b.source_title))
            });
        }
    }

    /// Group all Vault notes by kind for the collapsible Obsidian Vault Explorer (`Files`).
    pub fn explorer_groups(&self) -> Vec<(&'static str, Vec<&VaultNote>)> {
        let mut by_order: BTreeMap<u8, (&'static str, Vec<&VaultNote>)> = BTreeMap::new();
        for note in &self.notes {
            if note.is_virtual_compare {
                continue;
            }
            let ord = note.kind.sort_order();
            let entry = by_order
                .entry(ord)
                .or_insert_with(|| (note.kind.group_label(), Vec::new()));
            entry.1.push(note);
        }
        by_order.into_values().collect()
    }
}

pub(crate) fn trunc_ellipsis(s: &str, max_chars: usize) -> String {
    let trimmed = s.trim();
    if trimmed.chars().count() <= max_chars {
        trimmed.to_string()
    } else {
        let take = max_chars.saturating_sub(1);
        let prefix: String = trimmed.chars().take(take).collect();
        format!("{}…", prefix.trim_end())
    }
}

fn extract_snippet_for_target(text: &str, raw_target: &str) -> String {
    let needle = format!("[[{}", raw_target);
    for line in text.lines() {
        if line.contains(&needle) {
            let cleaned = line
                .trim()
                .trim_start_matches(['-', '*', '>', '#'])
                .trim()
                .replace("[[", "")
                .replace("]]", "")
                .replace("==", "")
                .replace("**", "");
            if cleaned.chars().count() > 96 {
                let s: String = cleaned.chars().take(95).collect();
                return format!("{s}…");
            }
            return cleaned;
        }
    }
    "Referenced in note".into()
}

fn classify_relation(src_kind: NoteKind, snippet: &str) -> BacklinkRelation {
    let low = snippet.to_ascii_lowercase();
    if src_kind == NoteKind::Handoff || low.contains("handoff") || low.contains("handed off") {
        BacklinkRelation::HandedOff
    } else if low.contains("spawn") || low.contains("co-trigger") {
        BacklinkRelation::Spawned
    } else if src_kind == NoteKind::Review
        || src_kind == NoteKind::Decision
        || low.contains("motivat")
        || low.contains("trigger")
    {
        BacklinkRelation::MotivatedBy
    } else if src_kind == NoteKind::Consult || low.contains("challeng") || low.contains("object") {
        BacklinkRelation::ChallengedBy
    } else {
        BacklinkRelation::MentionedIn
    }
}

/// Pure zero-dependency content fingerprint `(byte_len, fnv1a_64)` for conflict-safe saves.
pub fn compute_bytes_fingerprint(bytes: &[u8]) -> (u64, u64) {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for &b in bytes {
        hash ^= b as u64;
        hash = hash.wrapping_mul(0x0100_0000_01b3);
    }
    (bytes.len() as u64, hash)
}

/// Write updated Markdown content back to a workspace-confined file atomically,
/// refusing to overwrite if the file changed on disk since it was loaded.
pub fn save_repo_markdown(
    path: &Path,
    content: &str,
    expected_fingerprint: Option<(u64, u64)>,
) -> Result<(u64, u64), String> {
    if let Some(expected) = expected_fingerprint {
        if path.exists() {
            let disk_bytes = fs::read(path)
                .map_err(|e| format!("Failed to check {} before saving: {e}", path.display()))?;
            let current = compute_bytes_fingerprint(&disk_bytes);
            if current != expected {
                return Err(format!(
                    "Refused to save {}: file changed on disk since it was loaded (by Obsidian or an agent). Reload before saving.",
                    path.file_name().and_then(|s| s.to_str()).unwrap_or("file")
                ));
            }
        }
    }
    let parent = path
        .parent()
        .ok_or_else(|| format!("Invalid target path {}", path.display()))?;
    let file_name = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("note.md");
    let tmp_path = parent.join(format!(".{file_name}.sift-tmp.{}", std::process::id()));
    let bytes = content.as_bytes();
    {
        use std::io::Write;
        let mut f = fs::File::create(&tmp_path)
            .map_err(|e| format!("Failed to stage {}: {e}", path.display()))?;
        f.write_all(bytes)
            .and_then(|()| f.sync_all())
            .map_err(|e| {
                let _ = fs::remove_file(&tmp_path);
                format!("Failed to write {}: {e}", path.display())
            })?;
    }
    if let Err(e) = fs::rename(&tmp_path, path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("Failed to save {}: {e}", path.display()));
    }
    Ok(compute_bytes_fingerprint(bytes))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn demo_graph_has_complete_topology_and_backlinks() {
        let g = ProjectGraph::demo_tecton07();
        assert_eq!(g.strands.len(), 5);
        assert_eq!(g.settled_strands.len(), 4);
        assert_eq!(g.folded_run_commits.len(), 5);
        assert!(g.note("Waveguide-Clamp").is_some());
        assert!(g.note("Plan-Rev-2-ADR").is_some());
        assert!(g.note("M7-Release-Notes").unwrap().is_ghost);

        let wg_bl = g.backlinks_for("Waveguide-Clamp");
        assert!(wg_bl.len() >= 5, "Waveguide-Clamp should have >=5 backlinks, got {}", wg_bl.len());
        let neighbors = g.star_neighbors("Waveguide-Clamp");
        assert!(neighbors.len() >= 4, "Local star graph should have >=4 neighbors");
    }

    #[test]
    fn live_snapshot_projects_into_graph_cleanly() {
        let snap = crate::model::demo_snapshot();
        let g = ProjectGraph::from_snapshot(&snap);
        assert!(!g.strands.is_empty());
        assert!(!g.notes.is_empty());
    }

    #[test]
    fn save_repo_markdown_refuses_stale_overwrite_and_writes_atomically() {
        let tmp = std::env::temp_dir().join("sift_watch_save_conflict_test");
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();
        let note = tmp.join("Home.md");
        fs::write(&note, "# Home\nInitial\n").unwrap();

        let fp = compute_bytes_fingerprint(b"# Home\nInitial\n");
        let new_fp = save_repo_markdown(&note, "# Home\nUpdated\n", Some(fp)).unwrap();
        assert_eq!(fs::read_to_string(&note).unwrap(), "# Home\nUpdated\n");

        // Simulate external edit (e.g., Obsidian or another agent)
        fs::write(&note, "# Home\nExternal edit\n").unwrap();
        let err = save_repo_markdown(&note, "# Home\nStale save\n", Some(new_fp))
            .expect_err("stale save must be refused");
        assert!(err.contains("changed on disk"), "unexpected error: {err}");
        assert_eq!(fs::read_to_string(&note).unwrap(), "# Home\nExternal edit\n");

        let _ = fs::remove_dir_all(&tmp);
    }
}
