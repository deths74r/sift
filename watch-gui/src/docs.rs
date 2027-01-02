//! Workspace-confined Markdown link resolution and Obsidian-grade CommonMark/GFM parser.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::ops::Range;
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use pulldown_cmark::{Alignment, CodeBlockKind, Event, HeadingLevel, Options, Parser, Tag, TagEnd};

/// Discover linked Git worktrees for `workspace_root` (cached for 15s, silent on Windows).
fn discover_linked_worktrees(workspace_root: &Path) -> Vec<PathBuf> {
    static CACHE: OnceLock<Mutex<HashMap<PathBuf, (Instant, Vec<PathBuf>)>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    let key = fs::canonicalize(workspace_root).unwrap_or_else(|_| workspace_root.to_path_buf());

    if let Ok(guard) = cache.lock() {
        if let Some((ts, roots)) = guard.get(&key) {
            if ts.elapsed() < Duration::from_secs(15) {
                return roots.clone();
            }
        }
    }

    let mut roots: Vec<PathBuf> = Vec::new();
    if workspace_root.is_dir() {
        let mut cmd = Command::new("git");
        cmd.args(["worktree", "list", "--porcelain"])
            .current_dir(workspace_root);
        #[cfg(windows)]
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        if let Ok(out) = cmd.output() {
            if out.status.success() {
                let text = String::from_utf8_lossy(&out.stdout);
                for line in text.lines() {
                    if let Some(raw) = line.strip_prefix("worktree ") {
                        let p = PathBuf::from(raw.trim());
                        if p.is_dir() {
                            let canon = fs::canonicalize(&p).unwrap_or(p);
                            if canon != key && !roots.contains(&canon) {
                                roots.push(canon);
                            }
                        }
                    }
                }
            }
        }
    }

    if let Ok(mut guard) = cache.lock() {
        guard.insert(key, (Instant::now(), roots.clone()));
    }
    roots
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DocLink {
    pub label: String,
    pub raw_ref: String,
    pub workspace_root: PathBuf,
    pub resolved_path: Option<PathBuf>,
}

impl DocLink {
    pub fn display_short(&self) -> String {
        if let Some(ref p) = self.resolved_path {
            if let Some(name) = p.file_name().and_then(|n| n.to_str()) {
                return name.to_string();
            }
        }
        let cleaned = self.label.replace('\\', "/");
        cleaned
            .rsplit('/')
            .next()
            .unwrap_or(&self.label)
            .to_string()
    }

    pub fn display_relative(&self) -> String {
        if let Some(ref p) = self.resolved_path {
            if let Ok(rel) = p.strip_prefix(&self.workspace_root) {
                return rel.to_string_lossy().replace('\\', "/");
            }
            if let Ok(canon_ws) = fs::canonicalize(&self.workspace_root) {
                if let Ok(rel) = p.strip_prefix(&canon_ws) {
                    return rel.to_string_lossy().replace('\\', "/");
                }
            }
            for wt in discover_linked_worktrees(&self.workspace_root) {
                if let Ok(rel) = p.strip_prefix(&wt) {
                    let wt_name = wt
                        .file_name()
                        .and_then(|n| n.to_str())
                        .unwrap_or("worktree");
                    return format!("[{}] {}", wt_name, rel.to_string_lossy().replace('\\', "/"));
                }
            }
        }
        self.raw_ref.replace('\\', "/")
    }
}

fn resolve_md_in_single_root(root: &Path, rel_str: &str, candidate_path: &Path) -> Option<PathBuf> {
    let canon_root = fs::canonicalize(root).ok()?;

    // 1. Direct path check (with or without .md extension)
    let mut direct_candidates = Vec::new();
    if candidate_path.is_absolute() {
        direct_candidates.push(candidate_path.to_path_buf());
    } else if !has_parent_escape(candidate_path) {
        direct_candidates.push(root.join(candidate_path));
        if !rel_str.to_ascii_lowercase().ends_with(".md") {
            direct_candidates.push(root.join(format!("{}.md", rel_str)));
        }
    }

    for cand in direct_candidates {
        if cand.is_file() {
            if let Ok(canon) = fs::canonicalize(&cand) {
                if canon.starts_with(&canon_root) {
                    return Some(canon);
                }
            }
        }
    }

    // 2. Obsidian wikilink / bare filename search inside root (preferring planning/ and docs/)
    let target_stem = Path::new(rel_str)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or(rel_str);
    let target_lower = if target_stem.to_ascii_lowercase().ends_with(".md") {
        target_stem.to_ascii_lowercase()
    } else {
        format!("{}.md", target_stem.to_ascii_lowercase())
    };

    let search_roots = [
        root.join("planning"),
        root.join("docs"),
        root.to_path_buf(),
    ];

    for sr in &search_roots {
        if !sr.is_dir() {
            continue;
        }
        if let Some(found) = find_md_by_name(sr, &target_lower, 0, 5) {
            if let Ok(canon) = fs::canonicalize(&found) {
                if canon.starts_with(&canon_root) {
                    return Some(canon);
                }
            }
        }
    }

    None
}

/// Sanitize a candidate relative path or Obsidian wikilink and resolve it strictly inside
/// `workspace_root` or any of its registered linked Git worktrees.
pub fn resolve_md_path(workspace_root: &Path, raw_ref: &str) -> Option<PathBuf> {
    let trimmed = raw_ref
        .trim()
        .trim_matches(|c| matches!(c, '`' | '"' | '\'' | '(' | ')' | '<' | '>' | ',' | ';'));
    if trimmed.is_empty() {
        return None;
    }

    let without_anchor = trimmed.split('#').next().unwrap_or(trimmed).trim();
    let without_line = strip_line_suffix(without_anchor);
    if without_line.is_empty() || without_line.contains("://") {
        return None;
    }

    let norm = without_line.replace('\\', "/");
    let rel_str = norm.trim_start_matches("./");
    let candidate_path = Path::new(rel_str);

    // Primary check: active workspace checkout
    if let Some(found) = resolve_md_in_single_root(workspace_root, rel_str, candidate_path) {
        return Some(found);
    }

    // Secondary check: linked Git worktrees belonging to the same repository
    for wt in discover_linked_worktrees(workspace_root) {
        if let Some(found) = resolve_md_in_single_root(&wt, rel_str, candidate_path) {
            return Some(found);
        }
    }

    None
}

fn strip_line_suffix(s: &str) -> &str {
    if let Some(idx) = s.to_ascii_lowercase().find(".md:") {
        &s[..idx + 3]
    } else {
        s
    }
}

fn has_parent_escape(p: &Path) -> bool {
    let mut depth: i32 = 0;
    for comp in p.components() {
        match comp {
            Component::ParentDir => {
                depth -= 1;
                if depth < 0 {
                    return true;
                }
            }
            Component::Normal(_) => depth += 1,
            _ => {}
        }
    }
    false
}

fn is_ignored_dir(name: &str) -> bool {
    let low = name.to_ascii_lowercase();
    low.starts_with('.')
        || matches!(
            low.as_str(),
            "target" | "node_modules" | "__pycache__" | "dist" | "build"
        )
}

fn find_md_by_name(dir: &Path, target_lower: &str, depth: usize, max_depth: usize) -> Option<PathBuf> {
    if depth > max_depth {
        return None;
    }
    let entries = fs::read_dir(dir).ok()?;
    let mut files: Vec<PathBuf> = Vec::new();
    let mut live_subdirs: Vec<PathBuf> = Vec::new();
    let mut archive_subdirs: Vec<PathBuf> = Vec::new();
    for entry in entries.flatten() {
        let path = entry.path();
        let name = entry.file_name();
        let Some(name_str) = name.to_str() else {
            continue;
        };
        if path.is_file() {
            if name_str.to_ascii_lowercase() == target_lower {
                files.push(path);
            }
        } else if path.is_dir() && !is_ignored_dir(name_str) {
            let low = name_str.to_ascii_lowercase();
            if low == "archive" || low.ends_with("-archive") || low == "templates" || low.ends_with("-templates") {
                archive_subdirs.push(path);
            } else {
                live_subdirs.push(path);
            }
        }
    }
    files.sort();
    if let Some(first) = files.into_iter().next() {
        return Some(first);
    }
    live_subdirs.sort();
    archive_subdirs.sort();
    // Always search live directories before archive/templates so retired notes never shadow live ones!
    for sub in live_subdirs.into_iter().chain(archive_subdirs) {
        if let Some(found) = find_md_by_name(&sub, target_lower, depth + 1, max_depth) {
            return Some(found);
        }
    }
    None
}

pub fn looks_like_md_ref(s: &str) -> bool {
    let cleaned = s.trim();
    if cleaned.len() < 4 || cleaned.len() > 220 || cleaned.contains(' ') || cleaned.contains("://") {
        return false;
    }
    let low = cleaned.to_ascii_lowercase();
    if !(low.ends_with(".md") || low.contains(".md:") || low.contains(".md#")) {
        return false;
    }
    let stem = strip_line_suffix(cleaned.split('#').next().unwrap_or(cleaned));
    stem.len() > 3 && !stem.starts_with('.')
}

/// Extract markdown file references and Obsidian `[[wikilinks]]` from arbitrary text and structured file lists.
pub fn extract_md_links(
    texts: &[&str],
    structured_files: &[String],
    workspace_root: &Path,
) -> Vec<DocLink> {
    let mut seen: HashSet<String> = HashSet::new();
    let mut out: Vec<DocLink> = Vec::new();

    let mut push_ref = |label: String, raw_ref: String, require_resolved: bool| {
        let cleaned = raw_ref
            .trim()
            .trim_matches(|c| matches!(c, '`' | '"' | '\'' | '(' | ')' | '<' | '>' | ',' | ';' | '[' | ']'))
            .to_string();
        if cleaned.is_empty() || cleaned.contains("://") {
            return;
        }
        let resolved = resolve_md_path(workspace_root, &cleaned);
        if require_resolved && resolved.is_none() {
            return;
        }
        let dedup_key = resolved
            .as_ref()
            .map(|p| p.to_string_lossy().to_ascii_lowercase())
            .unwrap_or_else(|| cleaned.replace('\\', "/").to_ascii_lowercase());
        if seen.insert(dedup_key) {
            out.push(DocLink {
                label: if label.trim().is_empty() {
                    cleaned.clone()
                } else {
                    label.trim().to_string()
                },
                raw_ref: cleaned,
                workspace_root: workspace_root.to_path_buf(),
                resolved_path: resolved,
            });
        }
    };

    for f in structured_files {
        let low = f.trim().to_ascii_lowercase();
        if low.ends_with(".md") || low.contains(".md:") || low.contains(".md#") {
            push_ref(f.clone(), f.clone(), false);
        }
    }

    for text in texts {
        // Obsidian [[wikilinks]] — require real file on disk so logs like "Broken [[wiki-links]]: 0" aren't false links!
        let mut cursor = *text;
        while let Some(start) = cursor.find("[[") {
            let after = &cursor[start + 2..];
            if let Some(end) = after.find("]]") {
                let inner = &after[..end];
                if !inner.is_empty() && !inner.contains('\n') && inner.len() <= 140 {
                    let mut parts = inner.splitn(2, '|');
                    let target = parts.next().unwrap_or("").trim();
                    let alias = parts.next().unwrap_or(target).trim();
                    if !target.is_empty() {
                        push_ref(alias.to_string(), target.to_string(), true);
                    }
                }
                cursor = &after[end + 2..];
            } else {
                break;
            }
        }

        // Markdown links [label](target.md)
        let mut mcur = *text;
        while let Some(lb) = mcur.find('[') {
            let rest = &mcur[lb + 1..];
            if let Some(rb) = rest.find("](") {
                let label = &rest[..rb];
                let after_lp = &rest[rb + 2..];
                if let Some(rp) = after_lp.find(')') {
                    let target = &after_lp[..rp];
                    if !label.contains('\n') && !target.contains('\n') && looks_like_md_ref(target) {
                        push_ref(label.to_string(), target.to_string(), false);
                    }
                    mcur = &after_lp[rp + 1..];
                    continue;
                }
            }
            mcur = &mcur[lb + 1..];
        }

        // Bare tokens containing `.md`
        for token in text.split_whitespace() {
            let cleaned = token.trim_matches(|c: char| {
                matches!(
                    c,
                    '`' | '"' | '\'' | '(' | ')' | '[' | ']' | '<' | '>' | ',' | ';' | '.' | '*' | '_'
                )
            });
            if looks_like_md_ref(cleaned) {
                let stem = strip_line_suffix(cleaned.split('#').next().unwrap_or(cleaned));
                push_ref(stem.to_string(), stem.to_string(), false);
            }
        }
    }

    out.sort_by_key(|l| if l.resolved_path.is_some() { 0 } else { 1 });
    out
}

// =============================================================================
// Obsidian-Grade CommonMark + GFM + Wikilink + Callout AST
// =============================================================================

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LinkTarget {
    Doc(String),
    External(String),
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct RunStyle {
    pub bold: bool,
    pub italic: bool,
    pub strikethrough: bool,
    pub code: bool,
    pub highlight: bool,
    pub inline_math: bool,
    pub link: Option<LinkTarget>,
}

impl RunStyle {
    pub fn is_plain(&self) -> bool {
        !self.bold
            && !self.italic
            && !self.strikethrough
            && !self.code
            && !self.highlight
            && !self.inline_math
            && self.link.is_none()
    }
}

#[derive(Debug, Clone)]
pub struct RichRun {
    pub range: Range<usize>,
    pub style: RunStyle,
}

#[derive(Debug, Clone, Default)]
pub struct RichText {
    pub plain: String,
    pub runs: Vec<RichRun>,
}

impl RichText {
    pub fn is_empty(&self) -> bool {
        self.plain.trim().is_empty()
    }

    fn push_styled(&mut self, text: &str, style: RunStyle) {
        if text.is_empty() {
            return;
        }
        let start = self.plain.len();
        self.plain.push_str(text);
        let end = self.plain.len();
        if !style.is_plain() {
            self.runs.push(RichRun {
                range: start..end,
                style,
            });
        }
    }

    /// Push plain text while extracting Obsidian `[[wikilinks]]`, `==highlights==`, and bare `.md` paths.
    fn push_obsidian_text(&mut self, text: &str, base: &RunStyle) {
        if base.link.is_some() || base.code {
            self.push_styled(text, base.clone());
            return;
        }

        let mut i = 0;
        let bytes = text.as_bytes();
        let mut buf = String::new();

        let flush = |buf: &mut String, out: &mut RichText, st: &RunStyle| {
            if !buf.is_empty() {
                out.push_styled(buf, st.clone());
                buf.clear();
            }
        };

        while i < bytes.len() {
            let rest = &text[i..];

            // Obsidian embed ![[target#heading|alias]] (inline fallback)
            if rest.starts_with("![[") {
                if let Some(end) = rest[3..].find("]]") {
                    let inner = &rest[3..3 + end];
                    if !inner.is_empty() && !inner.contains('\n') && inner.len() <= 160 {
                        flush(&mut buf, self, base);
                        let mut parts = inner.splitn(2, '|');
                        let target = parts.next().unwrap_or("").trim();
                        let alias = parts.next().map(|s| s.trim()).filter(|s| !s.is_empty());
                        let (base_note, anchor) = split_doc_target(target);
                        let label = alias.map(|s| s.to_string()).unwrap_or_else(|| {
                            if let Some(anc) = anchor {
                                format!("{} › {}", base_note, anc)
                            } else {
                                base_note.to_string()
                            }
                        });
                        let mut st = base.clone();
                        st.link = Some(LinkTarget::Doc(target.to_string()));
                        self.push_styled(&label, st);
                        i += 3 + end + 2;
                        continue;
                    }
                }
            }

            // Obsidian [[target|alias]] or [[target#heading]]
            if rest.starts_with("[[") {
                if let Some(end) = rest[2..].find("]]") {
                    let inner = &rest[2..2 + end];
                    if !inner.is_empty() && !inner.contains('\n') && inner.len() <= 140 {
                        flush(&mut buf, self, base);
                        let mut parts = inner.splitn(2, '|');
                        let target = parts.next().unwrap_or("").trim();
                        let alias = parts.next().map(|s| s.trim()).filter(|s| !s.is_empty());
                        let (base_note, anchor) = split_doc_target(target);
                        let label = alias.map(|s| s.to_string()).unwrap_or_else(|| {
                            if let Some(anc) = anchor {
                                format!("{} › {}", base_note, anc)
                            } else {
                                base_note.to_string()
                            }
                        });
                        let mut st = base.clone();
                        st.link = Some(LinkTarget::Doc(target.to_string()));
                        self.push_styled(&label, st);
                        i += 2 + end + 2;
                        continue;
                    }
                }
            }

            // Obsidian ==highlight==
            if rest.starts_with("==") {
                if let Some(end) = rest[2..].find("==") {
                    let inner = &rest[2..2 + end];
                    if !inner.is_empty() && !inner.contains('\n') {
                        flush(&mut buf, self, base);
                        let mut st = base.clone();
                        st.highlight = true;
                        self.push_styled(inner, st);
                        i += 2 + end + 2;
                        continue;
                    }
                }
            }

            // Bare .md path at word boundary
            if i == 0
                || text[..i]
                    .ends_with(|c: char| c.is_whitespace() || matches!(c, '(' | '[' | '"' | '\''))
            {
                let tok_len = rest
                    .find(|c: char| {
                        c.is_whitespace() || matches!(c, ')' | ']' | ',' | ';' | '"' | '\'')
                    })
                    .unwrap_or(rest.len());
                let tok = &rest[..tok_len];
                if looks_like_md_ref(tok) {
                    flush(&mut buf, self, base);
                    let mut st = base.clone();
                    st.link = Some(LinkTarget::Doc(tok.to_string()));
                    self.push_styled(tok, st);
                    i += tok_len;
                    continue;
                }
            }

            let ch = rest.chars().next().unwrap();
            buf.push(ch);
            i += ch.len_utf8();
        }

        flush(&mut buf, self, base);
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CalloutKind {
    Note,
    Tip,
    Important,
    Warning,
    Caution,
    Quote,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TableAlign {
    Left,
    Center,
    Right,
}

#[derive(Debug, Clone)]
pub struct ListItemBlock {
    pub indent: usize,
    pub marker: String,
    pub checked: Option<bool>,
    pub text: RichText,
}

#[derive(Debug, Clone)]
pub enum MdBlock {
    Frontmatter(Vec<(String, String)>),
    Heading {
        level: u8,
        text: RichText,
    },
    Paragraph(RichText),
    ListItem(ListItemBlock),
    CodeBlock {
        lang: String,
        code: String,
    },
    MathBlock {
        expr: String,
    },
    Callout {
        kind: CalloutKind,
        title: String,
        blocks: Vec<MdBlock>,
    },
    Embed {
        target: String,
        anchor: Option<String>,
        alias: Option<String>,
    },
    Table {
        alignments: Vec<TableAlign>,
        headers: Vec<RichText>,
        rows: Vec<Vec<RichText>>,
    },
    Rule,
}

/// Split an Obsidian target like `Note#Section` into `("Note", Some("Section"))`.
pub fn split_doc_target(raw: &str) -> (&str, Option<&str>) {
    if let Some((base, anchor)) = raw.split_once('#') {
        let b = base.trim();
        let a = anchor.trim();
        (b, if a.is_empty() { None } else { Some(a) })
    } else {
        (raw.trim(), None)
    }
}

/// Extract all `[[wikilink]]` and `![[embed]]` target strings from raw markdown text.
pub fn extract_wikilinks(markdown: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut i = 0;
    let bytes = markdown.as_bytes();
    while i < bytes.len() {
        let rest = &markdown[i..];
        let (prefix_len, rest_inner) = if rest.starts_with("![[") {
            (3, &rest[3..])
        } else if rest.starts_with("[[") {
            (2, &rest[2..])
        } else {
            let ch = rest.chars().next().unwrap();
            i += ch.len_utf8();
            continue;
        };
        if let Some(end) = rest_inner.find("]]") {
            let inner = &rest_inner[..end];
            if !inner.is_empty() && !inner.contains('\n') && inner.len() <= 160 {
                let target = inner.splitn(2, '|').next().unwrap_or("").trim();
                if !target.is_empty() && !out.iter().any(|x| x == target) {
                    out.push(target.to_string());
                }
                i += prefix_len + end + 2;
                continue;
            }
        }
        i += prefix_len;
    }
    out
}

pub const DEFAULT_VAULT_SCAN_LIMIT: usize = 128;

/// Minimal `.coop.toml` layout metadata parsed safely with zero external dependencies.
#[derive(Debug, Clone)]
pub struct CoopConfig {
    pub present: bool,
    pub vault: String,
    pub home: String,
    pub decisions: String,
    pub decisions_index: String,
    pub archive: String,
    pub roadmap: String,
}

impl Default for CoopConfig {
    fn default() -> Self {
        Self {
            present: false,
            vault: "planning".into(),
            home: "Home.md".into(),
            decisions: "decisions".into(),
            decisions_index: "Decisions.md".into(),
            archive: "archive".into(),
            roadmap: "Roadmap.md".into(),
        }
    }
}

fn sanitize_coop_rel_path(raw: &str) -> Option<String> {
    let cleaned = raw.trim().replace('\\', "/");
    let trimmed = cleaned.trim_start_matches("./").trim_end_matches('/');
    if trimmed.is_empty() || trimmed.starts_with('/') || trimmed.contains(':') {
        return None;
    }
    if has_parent_escape(Path::new(trimmed)) {
        return None;
    }
    Some(trimmed.to_string())
}

fn strip_toml_value(raw: &str) -> Option<String> {
    let mut in_single = false;
    let mut in_double = false;
    let mut end = raw.len();
    for (idx, ch) in raw.char_indices() {
        match ch {
            '\'' if !in_double => in_single = !in_single,
            '"' if !in_single => in_double = !in_double,
            '#' if !in_single && !in_double => {
                end = idx;
                break;
            }
            _ => {}
        }
    }
    let val = raw[..end].trim();
    if val.len() >= 2
        && ((val.starts_with('"') && val.ends_with('"'))
            || (val.starts_with('\'') && val.ends_with('\'')))
    {
        return Some(val[1..val.len() - 1].to_string());
    }
    None
}

pub fn load_coop_config(workspace_root: &Path) -> CoopConfig {
    let mut cfg = CoopConfig::default();
    let manifest_path = workspace_root.join(".coop.toml");
    let Ok(text) = fs::read_to_string(&manifest_path) else {
        return cfg;
    };
    cfg.present = true;
    let mut section = String::new();
    for line in text.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        if trimmed.starts_with('[') && trimmed.ends_with(']') {
            section = trimmed[1..trimmed.len() - 1].trim().to_ascii_lowercase();
            continue;
        }
        let Some((key, rest)) = trimmed.split_once('=') else {
            continue;
        };
        let key_low = key.trim().to_ascii_lowercase();
        let Some(val) = strip_toml_value(rest).and_then(|s| sanitize_coop_rel_path(&s)) else {
            continue;
        };
        match (section.as_str(), key_low.as_str()) {
            ("", "vault") => cfg.vault = val,
            ("paths", "home") => cfg.home = val,
            ("paths", "decisions") => cfg.decisions = val,
            ("paths", "decisions_index") => cfg.decisions_index = val,
            ("paths", "archive") => cfg.archive = val,
            ("paths", "roadmap") => cfg.roadmap = val,
            _ => {}
        }
    }
    cfg
}

/// Classify a workspace-relative Markdown path AFTER stripping the vault root prefix
/// so `planning/` never causes every note inside it to be labeled as a Plan.
pub fn classify_vault_note_kind(rel_from_ws: &str, coop: &CoopConfig) -> &'static str {
    let norm = rel_from_ws.replace('\\', "/");
    let low = norm.to_ascii_lowercase();
    let vault_prefix = format!("{}/", coop.vault.trim_end_matches('/').to_ascii_lowercase());
    let vault_rel = low.strip_prefix(&vault_prefix).unwrap_or(&low);

    let file_name = vault_rel.rsplit('/').next().unwrap_or(vault_rel);
    let decisions_dir = coop.decisions.trim_end_matches('/').to_ascii_lowercase();
    let decisions_idx = coop.decisions_index.to_ascii_lowercase();
    let archive_dir = coop.archive.trim_end_matches('/').to_ascii_lowercase();
    let home_rel = coop.home.to_ascii_lowercase();
    let roadmap_rel = coop.roadmap.to_ascii_lowercase();

    if vault_rel == home_rel || file_name == home_rel {
        return "repo_doc";
    }
    if vault_rel == format!("{archive_dir}/") || vault_rel.starts_with(&format!("{archive_dir}/")) {
        return "repo_doc";
    }
    if vault_rel == decisions_idx
        || vault_rel.starts_with(&format!("{decisions_dir}/"))
        || vault_rel.contains("/decisions/")
        || vault_rel.starts_with("decisions/")
        || file_name.starts_with("adr-")
        || file_name.contains("-adr-")
    {
        return "decision";
    }
    if vault_rel.starts_with("handoffs/")
        || vault_rel.contains("/handoffs/")
        || file_name.starts_with("handoff-")
    {
        return "handoff";
    }
    if vault_rel == roadmap_rel
        || file_name == roadmap_rel
        || vault_rel.starts_with("roadmap/")
        || vault_rel.contains("/roadmap/")
        || file_name.contains("roadmap")
        || (low.starts_with(&vault_prefix) && file_name.contains("plan"))
    {
        return "plan";
    }
    "repo_doc"
}

/// Extract ordinary relative Markdown link targets `[label](path/to/note.md)` outside fenced code blocks.
pub fn extract_relative_md_links(markdown: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut in_fence = false;
    for line in markdown.lines() {
        let trimmed = line.trim_start();
        if trimmed.starts_with("```") || trimmed.starts_with("~~~") {
            in_fence = !in_fence;
            continue;
        }
        if in_fence {
            continue;
        }
        let mut rest = line;
        while let Some(open) = rest.find("](") {
            let after = &rest[open + 2..];
            let Some(close) = after.find(')') else {
                break;
            };
            let raw = after[..close].trim();
            rest = &after[close + 1..];
            if raw.is_empty()
                || raw.starts_with('#')
                || raw.contains("://")
                || raw.starts_with("mailto:")
            {
                continue;
            }
            let target = raw.split('#').next().unwrap_or(raw).trim();
            if target.to_ascii_lowercase().ends_with(".md")
                && !out.iter().any(|x| x == target)
            {
                out.push(target.to_string());
            }
        }
    }
    out
}

/// Prioritized, deterministic workspace Markdown scanner:
/// 1. Vault key docs (`Home.md`, `Decisions.md`, `Roadmap.md`, `Guide.md`, `Open-Questions.md`)
/// 2. Live vault subdirs (`decisions/`, `architecture/`, `roadmap/`, `handoffs/`, `research/`, `specs/`, etc.)
/// 3. Root docs & `docs/`
/// 4. Vault `archive/` & `templates/` (lowest priority so retired notes never crowd out live docs)
/// Skips all dot-directories (`.git`, `.agents`, `.claude`, `.codex`, `.obsidian`, ...).
pub fn scan_workspace_markdown(workspace_root: &Path, max_files: usize) -> Vec<PathBuf> {
    if !workspace_root.is_dir() || max_files == 0 {
        return Vec::new();
    }
    let coop = load_coop_config(workspace_root);
    let vault_root = workspace_root.join(&coop.vault);
    let mut tier0: Vec<PathBuf> = Vec::new();
    let mut tier1: Vec<PathBuf> = Vec::new();
    let mut tier2: Vec<PathBuf> = Vec::new();
    let mut tier3: Vec<PathBuf> = Vec::new();

    fn walk_collect(
        dir: &Path,
        ws_root: &Path,
        vault_root: &Path,
        coop: &CoopConfig,
        depth: usize,
        max_depth: usize,
        tier0: &mut Vec<PathBuf>,
        tier1: &mut Vec<PathBuf>,
        tier2: &mut Vec<PathBuf>,
        tier3: &mut Vec<PathBuf>,
    ) {
        if depth > max_depth {
            return;
        }
        let Ok(rd) = fs::read_dir(dir) else {
            return;
        };
        let mut entries: Vec<PathBuf> = rd.flatten().map(|e| e.path()).collect();
        entries.sort();
        let archive_low = coop.archive.trim_end_matches('/').to_ascii_lowercase();
        let home_low = coop.home.to_ascii_lowercase();
        let dec_idx_low = coop.decisions_index.to_ascii_lowercase();
        let roadmap_low = coop.roadmap.to_ascii_lowercase();

        for p in entries {
            let Some(name) = p.file_name().and_then(|s| s.to_str()) else {
                continue;
            };
            if p.is_dir() {
                if !is_ignored_dir(name) {
                    walk_collect(
                        &p, ws_root, vault_root, coop, depth + 1, max_depth,
                        tier0, tier1, tier2, tier3,
                    );
                }
                continue;
            }
            if !p.is_file() || !name.to_ascii_lowercase().ends_with(".md") {
                continue;
            }
            if p.starts_with(vault_root) {
                let rel_v = p
                    .strip_prefix(vault_root)
                    .map(|r| r.to_string_lossy().replace('\\', "/").to_ascii_lowercase())
                    .unwrap_or_default();
                let is_archived = rel_v == archive_low
                    || rel_v.starts_with(&format!("{archive_low}/"))
                    || rel_v.starts_with("99-archive/")
                    || rel_v.starts_with("templates/")
                    || rel_v.starts_with("05-templates/");
                let is_lobby = rel_v == home_low
                    || rel_v == dec_idx_low
                    || rel_v == roadmap_low
                    || rel_v == "guide.md"
                    || rel_v == "open-questions.md"
                    || rel_v == "00-home.md";
                if is_archived {
                    tier3.push(p);
                } else if is_lobby {
                    tier0.push(p);
                } else {
                    tier1.push(p);
                }
            } else {
                tier2.push(p);
            }
        }
    }

    walk_collect(
        workspace_root,
        workspace_root,
        &vault_root,
        &coop,
        0,
        6,
        &mut tier0,
        &mut tier1,
        &mut tier2,
        &mut tier3,
    );

    let mut seen: HashSet<PathBuf> = HashSet::new();
    let mut out: Vec<PathBuf> = Vec::new();
    for p in tier0
        .into_iter()
        .chain(tier1)
        .chain(tier2)
        .chain(tier3)
    {
        if out.len() >= max_files {
            break;
        }
        let key = fs::canonicalize(&p).unwrap_or_else(|_| p.clone());
        if seen.insert(key) {
            out.push(p);
        }
    }
    out
}

#[derive(Debug, Clone)]
pub struct LoadedMarkdownDoc {
    pub title: String,
    pub relative_path: String,
    pub full_path: PathBuf,
    pub workspace_root: PathBuf,
    pub line_count: usize,
    pub truncated: bool,
    pub blocks: Vec<MdBlock>,
    pub outgoing_links: Vec<DocLink>,
    pub error: Option<String>,
}

const MAX_DOC_BYTES: usize = 512 * 1024;

pub fn load_markdown_doc(link: &DocLink) -> LoadedMarkdownDoc {
    let resolved = link
        .resolved_path
        .clone()
        .or_else(|| resolve_md_path(&link.workspace_root, &link.raw_ref));
    let effective_link = DocLink {
        resolved_path: resolved.clone(),
        ..link.clone()
    };
    let rel = effective_link.display_relative();
    let title = effective_link.display_short();

    let Some(ref path) = resolved else {
        return LoadedMarkdownDoc {
            title,
            relative_path: rel,
            full_path: link.workspace_root.join(&link.raw_ref),
            workspace_root: link.workspace_root.clone(),
            line_count: 0,
            truncated: false,
            blocks: vec![],
            outgoing_links: vec![],
            error: Some(format!(
                "Could not locate '{}' inside workspace '{}' or its linked Git worktrees.",
                link.raw_ref,
                link.workspace_root.display()
            )),
        };
    };

    match fs::read(path) {
        Err(e) => LoadedMarkdownDoc {
            title,
            relative_path: rel,
            full_path: path.clone(),
            workspace_root: link.workspace_root.clone(),
            line_count: 0,
            truncated: false,
            blocks: vec![],
            outgoing_links: vec![],
            error: Some(format!("Failed to read {}: {}", path.display(), e)),
        },
        Ok(bytes) => {
            let truncated = bytes.len() > MAX_DOC_BYTES;
            let slice = if truncated {
                &bytes[..MAX_DOC_BYTES]
            } else {
                &bytes[..]
            };
            let text = String::from_utf8_lossy(slice).replace("\r\n", "\n");
            let line_count = text.lines().count();
            let blocks = parse_markdown(&text);
            let outgoing_links = extract_md_links(&[&text], &[], &link.workspace_root);
            LoadedMarkdownDoc {
                title,
                relative_path: rel,
                full_path: path.clone(),
                workspace_root: link.workspace_root.clone(),
                line_count,
                truncated,
                blocks,
                outgoing_links,
                error: None,
            }
        }
    }
}

fn split_yaml_frontmatter(input: &str) -> (Option<Vec<(String, String)>>, &str) {
    let norm = input.strip_prefix('\u{feff}').unwrap_or(input);
    let Some(after_open) = norm.strip_prefix("---\n").or_else(|| norm.strip_prefix("---\r\n")) else {
        return (None, input);
    };
    let mut pairs: Vec<(String, String)> = Vec::new();
    let mut cur_list_key: Option<String> = None;
    let mut cur_list_vals: Vec<String> = Vec::new();

    let flush_list = |key: &mut Option<String>, vals: &mut Vec<String>, out: &mut Vec<(String, String)>| {
        if let Some(k) = key.take() {
            if !vals.is_empty() {
                out.push((k, vals.join(", ")));
            }
            vals.clear();
        }
    };

    let mut offset = 0;
    for line in after_open.split_inclusive('\n') {
        let trimmed = line.trim();
        offset += line.len();
        if trimmed == "---" || trimmed == "..." {
            flush_list(&mut cur_list_key, &mut cur_list_vals, &mut pairs);
            let body = &after_open[offset..];
            return (if pairs.is_empty() { None } else { Some(pairs) }, body);
        }
        if let Some(item) = trimmed.strip_prefix("- ") {
            if cur_list_key.is_some() {
                let clean = item.trim().trim_matches('"').trim_matches('\'').to_string();
                if !clean.is_empty() {
                    cur_list_vals.push(clean);
                }
            }
            continue;
        }
        if let Some((k, v)) = trimmed.split_once(':') {
            flush_list(&mut cur_list_key, &mut cur_list_vals, &mut pairs);
            let k = k.trim();
            let v = v.trim();
            if !k.is_empty() {
                if v.is_empty() {
                    cur_list_key = Some(k.to_string());
                } else {
                    pairs.push((k.to_string(), v.trim_matches('"').trim_matches('\'').to_string()));
                }
            }
        }
    }
    (None, input)
}

fn detect_callout_header(first_para: &RichText) -> Option<(CalloutKind, String, Option<String>)> {
    let raw = first_para.plain.trim();
    if !raw.starts_with("[!") {
        return None;
    }
    let close = raw.find(']')?;
    let tag = raw[2..close].trim().to_ascii_uppercase();
    let kind = match tag.as_str() {
        "NOTE" | "INFO" | "TODO" => CalloutKind::Note,
        "TIP" | "HINT" | "SUCCESS" | "CHECK" | "DONE" => CalloutKind::Tip,
        "IMPORTANT" | "ABSTRACT" | "SUMMARY" | "TLDR" | "EXAMPLE" => CalloutKind::Important,
        "WARNING" | "ATTENTION" | "QUESTION" | "HELP" | "FAQ" => CalloutKind::Warning,
        "CAUTION" | "DANGER" | "ERROR" | "FAILURE" | "FAIL" | "BUG" => CalloutKind::Caution,
        _ => CalloutKind::Note,
    };
    let after = raw[close + 1..].trim_start_matches(['+', '-']);
    let mut lines = after.splitn(2, '\n');
    let title_part = lines.next().unwrap_or("").trim();
    let title = if title_part.is_empty() {
        tag
    } else {
        title_part.to_string()
    };
    let remainder = lines
        .next()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    Some((kind, title, remainder))
}

#[derive(Debug)]
struct ListState {
    next_number: Option<u64>,
}

/// Parse CommonMark + GFM (tables, strikethrough, tasklists) + Obsidian (frontmatter, wikilinks, callouts, highlights).
pub fn parse_markdown(input: &str) -> Vec<MdBlock> {
    let normalized = input.replace("\r\n", "\n");
    let (frontmatter, body) = split_yaml_frontmatter(&normalized);
    let mut out = Vec::new();
    if let Some(fm) = frontmatter {
        out.push(MdBlock::Frontmatter(fm));
    }

    let opts = Options::ENABLE_TABLES
        | Options::ENABLE_STRIKETHROUGH
        | Options::ENABLE_TASKLISTS
        | Options::ENABLE_HEADING_ATTRIBUTES
        | Options::ENABLE_WIKILINKS
        | Options::ENABLE_MATH;
    let parser = Parser::new_ext(body, opts);

    let mut style = RunStyle::default();
    let mut cur_text = RichText::default();
    let mut pending_text = String::new();
    let mut heading_level: Option<u8> = None;
    let mut in_code_block: Option<(String, String)> = None;

    let flush_pending = |pending: &mut String, rt: &mut RichText, st: &RunStyle| {
        if !pending.is_empty() {
            rt.push_obsidian_text(pending, st);
            pending.clear();
        }
    };

    // Blockquote / callout nesting buffer
    let mut quote_depth: usize = 0;
    let mut quote_blocks: Vec<MdBlock> = Vec::new();

    // List nesting state
    let mut list_stack: Vec<ListState> = Vec::new();
    let mut cur_list_item: Option<(usize, String, Option<bool>)> = None;

    // Table builder state
    let mut in_table = false;
    let mut in_table_head = false;
    let mut table_aligns: Vec<TableAlign> = Vec::new();
    let mut table_headers: Vec<RichText> = Vec::new();
    let mut table_rows: Vec<Vec<RichText>> = Vec::new();
    let mut cur_row: Vec<RichText> = Vec::new();

    let push_block = |blk: MdBlock, qd: usize, qbuf: &mut Vec<MdBlock>, top: &mut Vec<MdBlock>| {
        if qd > 0 {
            qbuf.push(blk);
        } else {
            top.push(blk);
        }
    };

    for event in parser {
        if !matches!(event, Event::Text(_)) {
            flush_pending(&mut pending_text, &mut cur_text, &style);
        }
        match event {
            Event::Start(tag) => match tag {
                Tag::Heading { level, .. } => {
                    cur_text = RichText::default();
                    heading_level = Some(match level {
                        HeadingLevel::H1 => 1,
                        HeadingLevel::H2 => 2,
                        HeadingLevel::H3 => 3,
                        HeadingLevel::H4 => 4,
                        HeadingLevel::H5 => 5,
                        HeadingLevel::H6 => 6,
                    });
                }
                Tag::Paragraph => {
                    if cur_list_item.is_none() {
                        cur_text = RichText::default();
                    }
                }
                Tag::BlockQuote(_) => {
                    quote_depth += 1;
                }
                Tag::CodeBlock(kind) => {
                    // Flush pending list item text if a code block is nested inside a list item
                    if let Some((indent, marker, checked)) = cur_list_item.take() {
                        if !cur_text.is_empty() {
                            push_block(
                                MdBlock::ListItem(ListItemBlock {
                                    indent,
                                    marker,
                                    checked,
                                    text: std::mem::take(&mut cur_text),
                                }),
                                quote_depth,
                                &mut quote_blocks,
                                &mut out,
                            );
                        }
                    }
                    let lang = match kind {
                        CodeBlockKind::Fenced(l) => l.trim().to_string(),
                        CodeBlockKind::Indented => String::new(),
                    };
                    in_code_block = Some((lang, String::new()));
                }
                Tag::List(start_num) => {
                    // Flush parent list item's text before starting nested child list
                    if let Some((indent, marker, checked)) = cur_list_item.take() {
                        if !cur_text.is_empty() {
                            push_block(
                                MdBlock::ListItem(ListItemBlock {
                                    indent,
                                    marker,
                                    checked,
                                    text: std::mem::take(&mut cur_text),
                                }),
                                quote_depth,
                                &mut quote_blocks,
                                &mut out,
                            );
                        }
                    }
                    list_stack.push(ListState {
                        next_number: start_num,
                    });
                }
                Tag::Item => {
                    let indent = list_stack.len().saturating_sub(1);
                    let marker = if let Some(top) = list_stack.last_mut() {
                        if let Some(n) = top.next_number {
                            top.next_number = Some(n + 1);
                            format!("{}.", n)
                        } else {
                            "•".to_string()
                        }
                    } else {
                        "•".to_string()
                    };
                    cur_text = RichText::default();
                    cur_list_item = Some((indent, marker, None));
                }
                Tag::Table(aligns) => {
                    in_table = true;
                    in_table_head = false;
                    table_aligns = aligns
                        .into_iter()
                        .map(|a| match a {
                            Alignment::Center => TableAlign::Center,
                            Alignment::Right => TableAlign::Right,
                            _ => TableAlign::Left,
                        })
                        .collect();
                    table_headers.clear();
                    table_rows.clear();
                }
                Tag::TableHead => {
                    in_table_head = true;
                    cur_row.clear();
                }
                Tag::TableRow => {
                    cur_row.clear();
                }
                Tag::TableCell => {
                    cur_text = RichText::default();
                }
                Tag::Strong => style.bold = true,
                Tag::Emphasis => style.italic = true,
                Tag::Strikethrough => style.strikethrough = true,
                Tag::Image { link_type, dest_url, .. } => {
                    if matches!(link_type, pulldown_cmark::LinkType::WikiLink { .. }) {
                        let dest = dest_url.to_string();
                        let (base_note, anchor) = split_doc_target(&dest);
                        push_block(
                            MdBlock::Embed {
                                target: base_note.to_string(),
                                anchor: anchor.map(|s| s.to_string()),
                                alias: None,
                            },
                            quote_depth,
                            &mut quote_blocks,
                            &mut out,
                        );
                    }
                }
                Tag::Link { dest_url, .. } => {
                    let dest = dest_url.to_string();
                    if dest.starts_with("http://") || dest.starts_with("https://") {
                        style.link = Some(LinkTarget::External(dest));
                    } else if !dest.is_empty() {
                        style.link = Some(LinkTarget::Doc(dest));
                    }
                }
                _ => {}
            },
            Event::End(tag) => match tag {
                TagEnd::Heading(_) => {
                    let level = heading_level.take().unwrap_or(2);
                    let text = std::mem::take(&mut cur_text);
                    if !text.is_empty() {
                        push_block(
                            MdBlock::Heading { level, text },
                            quote_depth,
                            &mut quote_blocks,
                            &mut out,
                        );
                    }
                }
                TagEnd::Paragraph => {
                    if cur_list_item.is_some() {
                        // Keep inside list item (insert space/newline if multiple paragraphs)
                    } else {
                        let text = std::mem::take(&mut cur_text);
                        if !text.is_empty() {
                            push_block(
                                MdBlock::Paragraph(text),
                                quote_depth,
                                &mut quote_blocks,
                                &mut out,
                            );
                        }
                    }
                }
                TagEnd::BlockQuote(_) => {
                    quote_depth = quote_depth.saturating_sub(1);
                    if quote_depth == 0 {
                        let mut blocks = std::mem::take(&mut quote_blocks);
                        if !blocks.is_empty() {
                            let callout_info = match blocks.first() {
                                Some(MdBlock::Paragraph(p)) => detect_callout_header(p),
                                _ => None,
                            };
                            if let Some((kind, title, remainder)) = callout_info {
                                blocks.remove(0);
                                if let Some(rem_txt) = remainder {
                                    let mut rt = RichText::default();
                                    rt.push_obsidian_text(&rem_txt, &RunStyle::default());
                                    blocks.insert(0, MdBlock::Paragraph(rt));
                                }
                                out.push(MdBlock::Callout {
                                    kind,
                                    title,
                                    blocks,
                                });
                            } else {
                                out.push(MdBlock::Callout {
                                    kind: CalloutKind::Quote,
                                    title: String::new(),
                                    blocks,
                                });
                            }
                        }
                    }
                }
                TagEnd::CodeBlock => {
                    if let Some((lang, code)) = in_code_block.take() {
                        let clean = code.trim_end_matches('\n').to_string();
                        if lang.eq_ignore_ascii_case("math") {
                            push_block(
                                MdBlock::MathBlock { expr: clean.trim().to_string() },
                                quote_depth,
                                &mut quote_blocks,
                                &mut out,
                            );
                        } else {
                            push_block(
                                MdBlock::CodeBlock { lang, code: clean },
                                quote_depth,
                                &mut quote_blocks,
                                &mut out,
                            );
                        }
                    }
                }
                TagEnd::List(_) => {
                    list_stack.pop();
                }
                TagEnd::Item => {
                    if let Some((indent, marker, checked)) = cur_list_item.take() {
                        let text = std::mem::take(&mut cur_text);
                        if !text.is_empty() {
                            push_block(
                                MdBlock::ListItem(ListItemBlock {
                                    indent,
                                    marker,
                                    checked,
                                    text,
                                }),
                                quote_depth,
                                &mut quote_blocks,
                                &mut out,
                            );
                        }
                    }
                }
                TagEnd::TableCell => {
                    if in_table {
                        cur_row.push(std::mem::take(&mut cur_text));
                    }
                }
                TagEnd::TableHead => {
                    in_table_head = false;
                    table_headers = std::mem::take(&mut cur_row);
                }
                TagEnd::TableRow => {
                    if !in_table_head {
                        table_rows.push(std::mem::take(&mut cur_row));
                    }
                }
                TagEnd::Table => {
                    in_table = false;
                    push_block(
                        MdBlock::Table {
                            alignments: std::mem::take(&mut table_aligns),
                            headers: std::mem::take(&mut table_headers),
                            rows: std::mem::take(&mut table_rows),
                        },
                        quote_depth,
                        &mut quote_blocks,
                        &mut out,
                    );
                }
                TagEnd::Strong => style.bold = false,
                TagEnd::Emphasis => style.italic = false,
                TagEnd::Strikethrough => style.strikethrough = false,
                TagEnd::Link => style.link = None,
                _ => {}
            },
            Event::Text(t) => {
                if let Some((_, ref mut code)) = in_code_block {
                    code.push_str(&t);
                } else {
                    pending_text.push_str(&t);
                }
            }
            Event::Code(c) => {
                let mut code_style = style.clone();
                code_style.code = true;
                if code_style.link.is_none() && looks_like_md_ref(&c) {
                    code_style.link = Some(LinkTarget::Doc(c.to_string()));
                }
                cur_text.push_styled(&c, code_style);
            }
            Event::InlineMath(tex) => {
                let mut math_style = style.clone();
                math_style.inline_math = true;
                cur_text.push_styled(tex.trim(), math_style);
            }
            Event::DisplayMath(tex) => {
                let expr = tex.trim().to_string();
                if !expr.is_empty() {
                    if cur_list_item.is_some() {
                        if let Some((indent, marker, checked)) = cur_list_item.take() {
                            if !cur_text.is_empty() {
                                push_block(
                                    MdBlock::ListItem(ListItemBlock {
                                        indent,
                                        marker,
                                        checked,
                                        text: std::mem::take(&mut cur_text),
                                    }),
                                    quote_depth,
                                    &mut quote_blocks,
                                    &mut out,
                                );
                            }
                        }
                    } else if !cur_text.is_empty() {
                        push_block(
                            MdBlock::Paragraph(std::mem::take(&mut cur_text)),
                            quote_depth,
                            &mut quote_blocks,
                            &mut out,
                        );
                    }
                    push_block(
                        MdBlock::MathBlock { expr },
                        quote_depth,
                        &mut quote_blocks,
                        &mut out,
                    );
                }
            }
            Event::SoftBreak => {
                if let Some((_, ref mut code)) = in_code_block {
                    code.push('\n');
                } else if quote_depth > 0 {
                    // Preserve callout title line break for [!NOTE] Title\nBody detection
                    cur_text.push_styled("\n", style.clone());
                } else {
                    cur_text.push_styled(" ", style.clone());
                }
            }
            Event::HardBreak => {
                cur_text.push_styled("\n", style.clone());
            }
            Event::Rule => {
                push_block(MdBlock::Rule, quote_depth, &mut quote_blocks, &mut out);
            }
            Event::TaskListMarker(checked) => {
                if let Some((_, _, ref mut ch)) = cur_list_item {
                    *ch = Some(checked);
                }
            }
            _ => {}
        }
    }

    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_md_paths_wikilinks_and_markdown_links() {
        let tmp = std::env::temp_dir().join("sift_watch_docs_test");
        let _ = fs::remove_dir_all(&tmp);
        let plan_dir = tmp.join("planning").join("06-Specs");
        fs::create_dir_all(&plan_dir).unwrap();
        let spec_file = plan_dir.join("SMI-TSP-engine-accuracy.md");
        fs::write(&spec_file, "# Spec\nSee [[Active-Threads]]").unwrap();
        let active_file = tmp.join("planning").join("Active-Threads.md");
        fs::write(&active_file, "# Active Threads").unwrap();

        let text = "Check `planning/06-Specs/SMI-TSP-engine-accuracy.md`, [[Active-Threads|Threads]], Broken [[wiki-links]]: 0, and ../escape.md";
        let links = extract_md_links(&[text], &[], &tmp);
        assert!(links.iter().any(|l| l.resolved_path.is_some() && l.display_short() == "SMI-TSP-engine-accuracy.md"));
        assert!(links.iter().any(|l| l.resolved_path.is_some() && l.display_short() == "Active-Threads.md"));
        // Non-existent wikilinks from logs (like "Broken [[wiki-links]]: 0") must not become broken chips!
        assert!(!links.iter().any(|l| l.raw_ref == "wiki-links"));
        assert!(!links.iter().any(|l| l.raw_ref.contains("escape.md") && l.resolved_path.is_some()));

        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn parses_obsidian_markdown_with_inline_runs_callouts_tables_and_tasks() {
        let md = "---\nstatus: locked\ntags: [dsp, rt]\n---\n\n# Heading One\n\nA **bold**, *italic*, ~~struck~~, ==lit== paragraph with `planning/plan.md` and [[Roadmap|V3 Plan]].\n\n- [x] Done item\n- [ ] Open item\n\n> [!WARNING] PipeWire Budget\n> Watch 1.5ms budget on Fedora 45.\n\n| Metric | Value |\n| :--- | ---: |\n| **p99** | `1.18ms` |\n\n```rust\nlet x = 1;\n```\n";
        let blocks = parse_markdown(md);
        assert!(matches!(blocks[0], MdBlock::Frontmatter(_)));
        assert!(matches!(blocks[1], MdBlock::Heading { level: 1, .. }));

        // Verify paragraph has strictly ascending, non-overlapping runs including wikilink & highlight
        let para = blocks.iter().find_map(|b| match b {
            MdBlock::Paragraph(rt) => Some(rt),
            _ => None,
        }).expect("paragraph");
        assert!(para.plain.contains("V3 Plan"));
        assert!(para.runs.iter().any(|r| r.style.bold));
        assert!(para.runs.iter().any(|r| r.style.italic));
        assert!(para.runs.iter().any(|r| r.style.strikethrough));
        assert!(para.runs.iter().any(|r| r.style.highlight));
        assert!(para.runs.iter().any(|r| matches!(r.style.link, Some(LinkTarget::Doc(_)))));
        for w in para.runs.windows(2) {
            assert!(w[0].range.end <= w[1].range.start, "runs must be sorted & non-overlapping");
        }

        // Verify callout title & body
        let callout = blocks.iter().find_map(|b| match b {
            MdBlock::Callout { kind, title, blocks } => Some((kind, title, blocks)),
            _ => None,
        }).expect("callout");
        assert_eq!(*callout.0, CalloutKind::Warning);
        assert_eq!(callout.1, "PipeWire Budget");
        assert!(!callout.2.is_empty());

        assert!(blocks.iter().any(|b| matches!(b, MdBlock::Table { .. })));
        assert!(blocks.iter().any(|b| matches!(b, MdBlock::CodeBlock { .. })));
        assert!(blocks.iter().any(|b| matches!(b, MdBlock::ListItem(ListItemBlock { checked: Some(true), .. }))));

        let math_md = "Gain is $|1 + r e^{-j2\\pi/p}|$ at fundamental.\n\n$$\n\\frac{Y}{F} = \\frac{1 + r q}{C}\n$$\n";
        let mblocks = parse_markdown(math_md);
        let mp = mblocks.iter().find_map(|b| match b {
            MdBlock::Paragraph(rt) => Some(rt),
            _ => None,
        }).expect("math paragraph");
        assert!(mp.runs.iter().any(|r| r.style.inline_math));
        assert!(mblocks.iter().any(|b| matches!(b, MdBlock::MathBlock { expr } if expr.contains(r"\frac{Y}{F}"))));
    }

    #[test]
    fn resolves_planning_docs_inside_linked_git_worktrees() {
        let base = std::env::temp_dir().join("sift_watch_wt_docs_test");
        let _ = fs::remove_dir_all(&base);
        let main_repo = base.join("repo-main");
        let wt_repo = base.join("repo-wt-feature");
        fs::create_dir_all(&main_repo).unwrap();

        let git_ok = |args: &[&str], dir: &Path| {
            Command::new("git")
                .args(args)
                .current_dir(dir)
                .output()
                .map(|o| o.status.success())
                .unwrap_or(false)
        };
        assert!(git_ok(&["init", "-b", "main"], &main_repo));
        assert!(git_ok(&["config", "user.name", "Test"], &main_repo));
        assert!(git_ok(&["config", "user.email", "test@local"], &main_repo));
        assert!(git_ok(&["config", "commit.gpgsign", "false"], &main_repo));
        fs::write(main_repo.join("README.md"), "# Main\n").unwrap();
        assert!(git_ok(&["add", "README.md"], &main_repo));
        assert!(git_ok(&["commit", "-m", "init"], &main_repo));
        assert!(git_ok(
            &["worktree", "add", "-b", "feat/research", &wt_repo.to_string_lossy()],
            &main_repo
        ));

        let wt_doc = wt_repo.join("planning").join("04-Research").join("stage-2-components.md");
        fs::create_dir_all(wt_doc.parent().unwrap()).unwrap();
        fs::write(&wt_doc, "# Stage 2 Components\nWorktree-only plan.\n").unwrap();

        let resolved = resolve_md_path(&main_repo, "planning/04-Research/stage-2-components.md")
            .expect("should resolve doc inside linked worktree");
        assert_eq!(resolved, fs::canonicalize(&wt_doc).unwrap());

        let link = DocLink {
            label: "stage-2-components.md".into(),
            raw_ref: "planning/04-Research/stage-2-components.md".into(),
            workspace_root: main_repo.clone(),
            resolved_path: Some(resolved),
        };
        let loaded = load_markdown_doc(&link);
        assert!(loaded.error.is_none());
        assert!(loaded.relative_path.starts_with("[repo-wt-feature] "));

        let _ = git_ok(&["worktree", "remove", "--force", &wt_repo.to_string_lossy()], &main_repo);
        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn extracts_wikilinks_anchors_and_embeds() {
        let md = "See [[Plan-Rev-2-ADR#Context]] and ![[M7-Stage-2-Plan|Stage 2]].\n\n![[Waveguide-Clamp#Change]]\n";
        let links = extract_wikilinks(md);
        assert_eq!(links.len(), 3);
        assert_eq!(split_doc_target("Plan-Rev-2-ADR#Context"), ("Plan-Rev-2-ADR", Some("Context")));
        let blocks = parse_markdown(md);
        assert!(
            blocks.iter().any(|b| matches!(b, MdBlock::Embed { target, anchor: Some(a), .. } if target == "Waveguide-Clamp" && a == "Change")),
            "expected standalone ![[Note#Heading]] embed block, got {blocks:?}"
        );
    }

    #[test]
    fn coop_scanner_skips_dotfiles_deprioritizes_archive_and_classifies_after_vault_prefix() {
        let tmp = std::env::temp_dir().join("sift_watch_coop_scan_test");
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(tmp.join(".agents/skills/demo")).unwrap();
        fs::write(tmp.join(".agents/skills/demo/SKILL.md"), "# Skill").unwrap();
        fs::create_dir_all(tmp.join("planning/archive")).unwrap();
        fs::write(tmp.join("planning/archive/old-note.md"), "# Old").unwrap();
        fs::create_dir_all(tmp.join("planning/decisions")).unwrap();
        fs::write(tmp.join("planning/decisions/keep-read-only.md"), "# Decision").unwrap();
        fs::create_dir_all(tmp.join("planning/research")).unwrap();
        fs::write(tmp.join("planning/research/audio.md"), "# Research").unwrap();
        fs::write(tmp.join("planning/Home.md"), "# Home\nSee [Dec](decisions/keep-read-only.md)\n```\n[Skip](bad.md)\n```\n").unwrap();
        fs::write(tmp.join("planning/Decisions.md"), "# Decisions").unwrap();
        fs::write(tmp.join("planning/Roadmap.md"), "# Roadmap").unwrap();
        fs::write(tmp.join(".coop.toml"), "version = 1\nvault = \"planning\"\nsift = true\n").unwrap();

        let coop = load_coop_config(&tmp);
        assert!(coop.present);
        assert_eq!(coop.vault, "planning");

        assert_eq!(classify_vault_note_kind("planning/Home.md", &coop), "repo_doc");
        assert_eq!(classify_vault_note_kind("planning/research/audio.md", &coop), "repo_doc");
        assert_eq!(classify_vault_note_kind("planning/decisions/keep-read-only.md", &coop), "decision");
        assert_eq!(classify_vault_note_kind("planning/Decisions.md", &coop), "decision");
        assert_eq!(classify_vault_note_kind("planning/Roadmap.md", &coop), "plan");
        assert_eq!(classify_vault_note_kind("planning/handoffs/feat.md", &coop), "handoff");

        let scanned = scan_workspace_markdown(&tmp, 5);
        let rels: Vec<String> = scanned
            .iter()
            .map(|p| p.strip_prefix(&tmp).unwrap().to_string_lossy().replace('\\', "/"))
            .collect();
        assert!(!rels.iter().any(|r| r.starts_with(".agents/")), "dotfiles must be skipped: {rels:?}");
        assert!(rels.iter().any(|r| r == "planning/Home.md"), "Home.md must be prioritized: {rels:?}");
        assert!(!rels.iter().any(|r| r.contains("archive/")), "archive/ must not crowd out live docs: {rels:?}");

        let rel_links = extract_relative_md_links(
            "See [Dec](decisions/keep-read-only.md#top) and [Web](https://example.com/a.md)\n```\n[Skip](bad.md)\n```\n",
        );
        assert_eq!(rel_links, vec!["decisions/keep-read-only.md"]);

        let _ = fs::remove_dir_all(&tmp);
    }
}
