//! Sift Watch — Terraced Transit-Loom × Obsidian Vault (`gpui 0.3` + `gpui-component` + `gpui-markdown-editor`).
//!
//! Hosts:
//! - Level 1: Macro (Terraced Swiss Transit Line)
//! - Level 2: Meso (Commitment Loom with smooth animated morph, Focus Mode, folded runs & settled strands)
//! - Level 3: Authentic Obsidian Vault under a 3-detent Transit Strip, with Vault Explorer,
//!   Local Star Graph, Split Mode, 1-click Compare Plan v1 ↔ v2, Ctrl+O Quick Switcher,
//!   and Ctrl+E Obsidian Live Preview Markdown editing powered by `gpui-markdown-editor`.
//! - 1-click `Classic Desk` toggle to jump back into the legacy `ThreadDeskView` anytime.

use std::cell::RefCell;
use std::collections::BTreeMap;
use std::rc::Rc;
use std::sync::Arc;
use std::time::Duration;

use gpui::{
    AnyElement, ClipboardItem, Context, Entity, FocusHandle, Focusable, FontStyle, FontWeight,
    HighlightStyle, InteractiveText, IntoElement, KeyDownEvent, MouseButton, MouseMoveEvent,
    ParentElement, Pixels, Point, Render, ScrollEvent, ScrollHandle, SharedString, Styled,
    StyledText, Window, div, prelude::*, px, svg,
};
use gpui_component::resizable::{h_resizable, resizable_panel};
use gpui_component::{Theme as ComponentTheme, ThemeMode};
use gpui_markdown_editor::{EditorOptions, MarkdownEditor, MarkdownTheme};

use crate::db::load_snapshot;
use crate::dock::DockState;
use crate::docs::{CalloutKind, LinkTarget, MdBlock, RichText, TableAlign, parse_markdown};
use crate::fonts::{FONT_MONO, FONT_SANS};
use crate::graph::{
    BacklinkEntry, BacklinkRelation, FocusTarget, NoteKind, ProjectGraph, VaultNote,
    save_repo_markdown,
};
use crate::icons::{Icon, icon};
use crate::live_graph::build_live_graph;
use crate::loom_canvas::{
    MapRenderParams, SharedHitTargets, SharedStarTargets, StripDetent, StripRenderParams,
    render_main_map_canvas, render_star_graph_canvas, render_transit_strip_canvas,
};
use crate::math::render_latex_svg;
use crate::model::{ActorKey, DiffLineKind, Tone, WatchSnapshot, demo_snapshot};
use crate::paths::SiftPaths;
use crate::theme::{ThemeId, ThemePalette, hex, tint};
use crate::ui::ThreadDeskView;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ZoomLevel {
    Macro,
    Meso,
    Vault,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ExplorerTab {
    Files,
    Outline,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum SplitBacklinksPane {
    PaneA,
    PaneB,
}

#[derive(Debug, Clone)]
struct SwitcherItem {
    group: &'static str,
    title: String,
    subtitle: String,
    note_id: String,
    is_station: bool,
    status_tone: Tone,
    actors: Vec<ActorKey>,
}

pub struct TransitLoomApp {
    paths: SiftPaths,
    workspace_filter: Option<String>,
    snapshot: WatchSnapshot,
    graph: Arc<ProjectGraph>,
    dock: DockState,
    demo_mode: bool,
    classic_mode: bool,
    classic_view: Option<Entity<ThreadDeskView>>,
    last_fingerprint: String,

    // Semantic zoom & animated morph state
    level: ZoomLevel,
    morph_t: f32,
    morph_target: f32,
    pan_x: f32,
    zoom_x: f32,

    // Map interactivity
    focus: FocusTarget,
    hovered_station: Option<String>,
    hovered_citation: Option<(String, String)>,
    run_expanded: bool,
    settled_expanded: bool,
    key_popover_open: bool,
    ws_menu_open: bool,
    map_hits: SharedHitTargets,

    // Vault & Obsidian state
    strip_detent: StripDetent,
    strip_hits: SharedHitTargets,
    star_hits: SharedStarTargets,
    tabs: Vec<String>,
    active_note_id: String,
    split_note_id: Option<String>,
    compare_mode: bool,
    compare_show_unchanged: bool,
    props_expanded: bool,
    in_doc_backlinks_open: bool,
    explorer_open: bool,
    explorer_tab: ExplorerTab,
    backlinks_visible: bool,
    split_backlinks_open: bool,
    split_backlinks_pane: SplitBacklinksPane,
    strip_hover_station: Option<String>,
    hovered_star_neighbor: Option<String>,
    hovered_bl_relation: Option<BacklinkRelation>,
    history: Vec<String>,
    history_idx: usize,
    scroll_a: ScrollHandle,
    scroll_b: ScrollHandle,

    // Live Preview Markdown Editor (Ctrl+E via gpui-markdown-editor)
    edit_mode: bool,
    edit_dirty: bool,
    md_editor: Entity<MarkdownEditor>,

    // Quick Switcher (Ctrl+O / Ctrl+K)
    switcher_open: bool,
    switcher_query: String,
    switcher_selected: usize,

    // Toast & focus
    toast: Option<String>,
    focus_handle: FocusHandle,
}

impl TransitLoomApp {
    pub fn new(
        paths: SiftPaths,
        workspace_filter: Option<String>,
        demo_mode: bool,
        classic_mode: bool,
        theme_override: Option<String>,
        initial_view: Option<String>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let focus_handle = cx.focus_handle();
        focus_handle.focus(window, cx);

        let mut dock = DockState::load_or_default(&paths.watch_ui_state_path());
        if let Some(ref th) = theme_override {
            dock.theme = ThemeId::from_id_str(th);
        }
        let snapshot = if demo_mode {
            demo_snapshot()
        } else {
            load_snapshot(&paths, workspace_filter.as_deref())
        };
        let graph = if demo_mode {
            Arc::new(ProjectGraph::demo_tecton07())
        } else {
            Arc::new(build_live_graph(&paths, workspace_filter.as_deref(), &snapshot))
        };
        let last_fingerprint = paths.poll_fingerprint_for(graph.workspace_path.as_deref());

        let active_note_id = graph.default_note_id.clone();
        let initial_tabs = if graph.is_demo {
            vec![
                "V3-Master-Roadmap".into(),
                "Waveguide-Clamp".into(),
                "M7-Stage-2-Evidence".into(),
                "Plan-Rev-2-ADR".into(),
            ]
        } else {
            graph.notes.iter().take(4).map(|n| n.id.clone()).collect()
        };
        let initial_md = graph
            .note(&active_note_id)
            .map(|n| n.markdown.clone())
            .unwrap_or_default();

        let pal = dock.theme.palette();
        ComponentTheme::change(
            if pal.is_light { ThemeMode::Light } else { ThemeMode::Dark },
            Some(window),
            cx,
        );
        let md_theme = clarity_markdown_theme(&pal);
        let md_editor = cx.new(|cx| {
            MarkdownEditor::new(initial_md, cx)
                .with_theme(md_theme)
                .with_options(EditorOptions {
                    show_line_numbers: false,
                    highlight_active_line: true,
                    read_only: false,
                })
        });

        let classic_view = if classic_mode {
            let p = paths.clone();
            let ws = workspace_filter.clone();
            let th = theme_override.clone();
            Some(cx.new(|cx| ThreadDeskView::new(p, ws, demo_mode, th, window, cx)))
        } else {
            None
        };

        let mut view = Self {
            paths,
            workspace_filter,
            snapshot,
            graph,
            dock,
            demo_mode,
            classic_mode,
            classic_view,
            last_fingerprint,
            level: ZoomLevel::Macro,
            morph_t: 0.0,
            morph_target: 0.0,
            pan_x: 0.0,
            zoom_x: 1.0,
            focus: FocusTarget::None,
            hovered_station: None,
            hovered_citation: None,
            run_expanded: false,
            settled_expanded: false,
            key_popover_open: false,
            ws_menu_open: false,
            map_hits: Rc::new(RefCell::new(Vec::new())),
            strip_detent: StripDetent::Standard,
            strip_hits: Rc::new(RefCell::new(Vec::new())),
            star_hits: Rc::new(RefCell::new(Vec::new())),
            tabs: initial_tabs,
            active_note_id: active_note_id.clone(),
            split_note_id: None,
            compare_mode: false,
            compare_show_unchanged: false,
            props_expanded: false,
            in_doc_backlinks_open: false,
            explorer_open: false,
            explorer_tab: ExplorerTab::Files,
            backlinks_visible: true,
            split_backlinks_open: false,
            split_backlinks_pane: SplitBacklinksPane::PaneA,
            strip_hover_station: None,
            hovered_star_neighbor: None,
            hovered_bl_relation: None,
            history: vec![active_note_id],
            history_idx: 0,
            scroll_a: ScrollHandle::new(),
            scroll_b: ScrollHandle::new(),
            edit_mode: false,
            edit_dirty: false,
            md_editor,
            switcher_open: false,
            switcher_query: String::new(),
            switcher_selected: 0,
            toast: None,
            focus_handle,
        };
        if let Some(ref preset) = initial_view {
            match preset.to_ascii_lowercase().as_str() {
                "meso" => {
                    view.level = ZoomLevel::Meso;
                    view.morph_t = 1.0;
                    view.morph_target = 1.0;
                }
                "focus" => {
                    view.level = ZoomLevel::Meso;
                    view.morph_t = 1.0;
                    view.morph_target = 1.0;
                    view.focus = FocusTarget::NeedsYou;
                }
                "vault" => {
                    view.level = ZoomLevel::Vault;
                    view.morph_t = 1.0;
                    view.morph_target = 1.0;
                }
                "adr" => {
                    view.level = ZoomLevel::Vault;
                    view.morph_t = 1.0;
                    view.morph_target = 1.0;
                    if view.graph.note("Plan-Rev-2-ADR").is_some() {
                        view.active_note_id = "Plan-Rev-2-ADR".into();
                    }
                }
                "compare" => {
                    view.level = ZoomLevel::Vault;
                    view.morph_t = 1.0;
                    view.morph_target = 1.0;
                    view.compare_mode = true;
                    view.active_note_id = "V3-Master-Roadmap".into();
                    view.split_note_id = Some("V3-Master-Roadmap".into());
                }
                "explorer" => {
                    view.level = ZoomLevel::Vault;
                    view.morph_t = 1.0;
                    view.morph_target = 1.0;
                    view.explorer_open = true;
                }
                "strip" => {
                    view.level = ZoomLevel::Vault;
                    view.morph_t = 1.0;
                    view.morph_target = 1.0;
                    view.strip_detent = StripDetent::Expanded;
                }
                "edit" => {
                    view.level = ZoomLevel::Vault;
                    view.morph_t = 1.0;
                    view.morph_target = 1.0;
                    view.edit_mode = true;
                    let ed_focus = view.md_editor.read(cx).focus_handle(cx);
                    ed_focus.focus(window, cx);
                }
                "switcher" => {
                    view.level = ZoomLevel::Vault;
                    view.morph_t = 1.0;
                    view.morph_target = 1.0;
                    view.switcher_open = true;
                    view.switcher_query = "hand".into();
                }
                _ => {}
            }
        }
        view.start_polling(cx);
        view
    }

    fn start_polling(&self, cx: &mut Context<Self>) {
        cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor()
                    .timer(Duration::from_millis(400))
                    .await;
                let poll = this.update(cx, |view, _| {
                    if view.demo_mode || view.classic_mode || view.edit_mode {
                        return None;
                    }
                    let fp = view.paths.poll_fingerprint_for(view.graph.workspace_path.as_deref());
                    if fp != view.last_fingerprint {
                        Some((view.paths.clone(), view.workspace_filter.clone(), fp))
                    } else {
                        None
                    }
                });
                let Ok(maybe) = poll else { break };
                if let Some((paths, ws, new_fp)) = maybe {
                    let (snap, new_graph) = cx
                        .background_executor()
                        .spawn(async move {
                            let snap = load_snapshot(&paths, ws.as_deref());
                            let g = Arc::new(build_live_graph(&paths, ws.as_deref(), &snap));
                            (snap, g)
                        })
                        .await;
                    let res = this.update(cx, |view, cx| {
                        if !view.demo_mode {
                            view.last_fingerprint = new_fp;
                            view.snapshot = snap;
                            view.graph = new_graph;
                            if view.graph.note(&view.active_note_id).is_none() {
                                view.active_note_id = view.graph.default_note_id.clone();
                            }
                            cx.notify();
                        }
                    });
                    if res.is_err() {
                        break;
                    }
                }
            }
        })
        .detach();
    }

    fn set_level(&mut self, target: ZoomLevel, cx: &mut Context<Self>) {
        self.key_popover_open = false;
        self.ws_menu_open = false;
        self.level = target;
        match target {
            ZoomLevel::Macro => self.animate_morph_to(0.0, cx),
            ZoomLevel::Meso => self.animate_morph_to(1.0, cx),
            ZoomLevel::Vault => {
                self.morph_t = 1.0;
                self.morph_target = 1.0;
                self.sync_editor_from_active(cx);
                cx.notify();
            }
        }
    }

    fn animate_morph_to(&mut self, target: f32, cx: &mut Context<Self>) {
        self.morph_target = target;
        if (self.morph_t - target).abs() < 0.01 {
            self.morph_t = target;
            cx.notify();
            return;
        }
        cx.spawn(async move |this, cx| {
            for _ in 0..18 {
                cx.background_executor()
                    .timer(Duration::from_millis(16))
                    .await;
                let keep_going = this.update(cx, |view, cx| {
                    let diff = view.morph_target - view.morph_t;
                    if diff.abs() < 0.02 {
                        view.morph_t = view.morph_target;
                        cx.notify();
                        false
                    } else {
                        view.morph_t += diff * 0.28;
                        cx.notify();
                        true
                    }
                });
                match keep_going {
                    Ok(true) => {}
                    _ => break,
                }
            }
        })
        .detach();
    }

    fn open_note(&mut self, note_id: &str, in_split: bool, cx: &mut Context<Self>) {
        let Some(resolved) = self
            .graph
            .note(note_id)
            .map(|n| n.id.clone())
            .or_else(|| self.graph.resolve_note_id(note_id))
        else {
            self.show_toast(format!("Note '{note_id}' is not created yet"), cx);
            return;
        };
        if self.graph.note(&resolved).map(|n| n.is_ghost).unwrap_or(false) {
            self.show_toast(format!("{resolved} — linked, not created yet"), cx);
            return;
        }

        self.switcher_open = false;
        self.key_popover_open = false;
        self.level = ZoomLevel::Vault;

        if in_split {
            self.compare_mode = false;
            self.split_note_id = Some(resolved);
            self.split_backlinks_open = false;
            cx.notify();
            return;
        }

        if self.compare_mode {
            self.compare_mode = false;
            self.split_note_id = None;
        }
        if !self.tabs.iter().any(|t| t == &resolved) {
            self.tabs.push(resolved.clone());
            if self.tabs.len() > 6 {
                self.tabs.remove(0);
            }
        }
        if self.active_note_id != resolved {
            self.history.truncate(self.history_idx + 1);
            self.history.push(resolved.clone());
            self.history_idx = self.history.len() - 1;
        }
        self.active_note_id = resolved;
        self.edit_mode = false;
        self.edit_dirty = false;
        self.sync_editor_from_active(cx);
        cx.notify();
    }

    fn open_compare_v1_v2(&mut self, cx: &mut Context<Self>) {
        self.level = ZoomLevel::Vault;
        self.compare_mode = true;
        self.edit_mode = false;
        self.active_note_id = "V3-Master-Roadmap".into();
        self.split_note_id = Some("V3-Master-Roadmap".into());
        self.split_backlinks_open = false;
        self.compare_show_unchanged = false;
        cx.notify();
    }

    fn close_split(&mut self, cx: &mut Context<Self>) {
        let was_compare = self.compare_mode;
        self.compare_mode = false;
        self.split_note_id = None;
        self.split_backlinks_open = false;
        if was_compare && self.graph.note("Plan-Rev-2-ADR").is_some() {
            self.active_note_id = "Plan-Rev-2-ADR".into();
        }
        cx.notify();
    }

    fn nav_history(&mut self, delta: isize, cx: &mut Context<Self>) {
        let next = self.history_idx as isize + delta;
        if next >= 0 && (next as usize) < self.history.len() {
            self.history_idx = next as usize;
            self.active_note_id = self.history[self.history_idx].clone();
            self.compare_mode = false;
            self.edit_mode = false;
            self.sync_editor_from_active(cx);
            cx.notify();
        }
    }

    fn sync_editor_from_active(&mut self, cx: &mut Context<Self>) {
        let text = self
            .graph
            .note(&self.active_note_id)
            .map(|n| n.markdown.clone())
            .unwrap_or_default();
        let theme = clarity_markdown_theme(&self.dock.theme.palette());
        self.md_editor.update(cx, |ed, cx| {
            ed.set_theme(theme, cx);
            ed.set_text(text, cx);
        });
    }

    fn toggle_edit_mode(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.level != ZoomLevel::Vault || self.compare_mode {
            return;
        }
        if self.edit_mode {
            // Pull edits back into memory before returning to Reading View
            let updated = self.md_editor.read(cx).text();
            let g_mut = Arc::make_mut(&mut self.graph);
            if let Some(n) = g_mut.note_mut(&self.active_note_id) {
                if n.markdown != updated {
                    n.markdown = updated;
                    self.edit_dirty = true;
                }
            }
            g_mut.rebuild_link_index();
            self.edit_mode = false;
            self.focus_handle.focus(window, cx);
            cx.notify();
        } else {
            self.sync_editor_from_active(cx);
            self.edit_mode = true;
            let ed_focus = self.md_editor.read(cx).focus_handle(cx);
            ed_focus.focus(window, cx);
            cx.notify();
        }
    }

    fn save_active_note(&mut self, cx: &mut Context<Self>) {
        let updated = if self.edit_mode {
            self.md_editor.read(cx).text()
        } else {
            self.graph
                .note(&self.active_note_id)
                .map(|n| n.markdown.clone())
                .unwrap_or_default()
        };
        let disk_info = self.graph.note(&self.active_note_id).map(|n| {
            (
                n.is_writable_repo_doc,
                n.disk_path.clone(),
                n.disk_fingerprint,
                n.slug.clone(),
            )
        });

        match disk_info {
            Some((true, Some(path), expected_fp, slug)) => {
                match save_repo_markdown(&path, &updated, expected_fp) {
                    Ok(new_fp) => {
                        let g_mut = Arc::make_mut(&mut self.graph);
                        if let Some(n) = g_mut.note_mut(&self.active_note_id) {
                            n.markdown = updated;
                            n.disk_fingerprint = Some(new_fp);
                        }
                        g_mut.rebuild_link_index();
                        self.edit_dirty = false;
                        self.show_toast(format!("Saved {slug}"), cx);
                    }
                    Err(err) => {
                        // Keep edit_dirty = true and do not overwrite in-memory/disk state on conflict!
                        self.show_toast(err, cx);
                    }
                }
            }
            _ => {
                let g_mut = Arc::make_mut(&mut self.graph);
                if let Some(n) = g_mut.note_mut(&self.active_note_id) {
                    n.markdown = updated;
                }
                g_mut.rebuild_link_index();
                self.edit_dirty = false;
                self.show_toast(
                    "Updated in scratchpad preview (Sift records stay read-only)".into(),
                    cx,
                );
            }
        }
    }

    fn cycle_theme(&mut self, cx: &mut Context<Self>) {
        self.dock.theme = self.dock.theme.next();
        self.dock.save(&self.paths.watch_ui_state_path());
        let pal = self.dock.theme.palette();
        ComponentTheme::change(
            if pal.is_light { ThemeMode::Light } else { ThemeMode::Dark },
            None,
            cx,
        );
        let theme = clarity_markdown_theme(&pal);
        self.md_editor.update(cx, |ed, cx| ed.set_theme(theme, cx));
        cx.notify();
    }

    fn toggle_demo_mode(&mut self, cx: &mut Context<Self>) {
        self.demo_mode = !self.demo_mode;
        self.focus = FocusTarget::None;
        self.compare_mode = false;
        self.split_note_id = None;
        self.edit_mode = false;
        if self.demo_mode {
            self.snapshot = demo_snapshot();
            self.graph = Arc::new(ProjectGraph::demo_tecton07());
        } else {
            self.snapshot = load_snapshot(&self.paths, self.workspace_filter.as_deref());
            self.graph = Arc::new(build_live_graph(&self.paths, self.workspace_filter.as_deref(), &self.snapshot));
            self.last_fingerprint = self.paths.poll_fingerprint_for(self.graph.workspace_path.as_deref());
        }
        self.active_note_id = self.graph.default_note_id.clone();
        self.tabs = if self.graph.is_demo {
            vec![
                "V3-Master-Roadmap".into(),
                "Waveguide-Clamp".into(),
                "M7-Stage-2-Evidence".into(),
                "Plan-Rev-2-ADR".into(),
            ]
        } else {
            self.graph.notes.iter().take(4).map(|n| n.id.clone()).collect()
        };
        self.history = vec![self.active_note_id.clone()];
        self.history_idx = 0;
        self.sync_editor_from_active(cx);
        self.show_toast(
            if self.demo_mode {
                "Demo mode · tecton07-plugin M7".into()
            } else {
                format!("Live sift.db · {}", self.graph.project_name)
            },
            cx,
        );
        cx.notify();
    }

    fn select_workspace(&mut self, ws_id: Option<String>, cx: &mut Context<Self>) {
        self.ws_menu_open = false;
        self.demo_mode = false;
        self.workspace_filter = ws_id;
        self.snapshot = load_snapshot(&self.paths, self.workspace_filter.as_deref());
        self.graph = Arc::new(build_live_graph(&self.paths, self.workspace_filter.as_deref(), &self.snapshot));
        self.last_fingerprint = self.paths.poll_fingerprint_for(self.graph.workspace_path.as_deref());
        self.active_note_id = self.graph.default_note_id.clone();
        self.tabs = self.graph.notes.iter().take(4).map(|n| n.id.clone()).collect();
        self.sync_editor_from_active(cx);
        cx.notify();
    }

    fn copy_text(&mut self, text: String, label: &str, cx: &mut Context<Self>) {
        cx.write_to_clipboard(ClipboardItem::new_string(text));
        self.show_toast(format!("Copied {label}"), cx);
    }

    fn show_toast(&mut self, msg: String, cx: &mut Context<Self>) {
        self.toast = Some(msg.clone());
        cx.notify();
        cx.spawn(async move |this, cx| {
            cx.background_executor()
                .timer(Duration::from_millis(2400))
                .await;
            let _ = this.update(cx, |view, cx| {
                if view.toast.as_deref() == Some(msg.as_str()) {
                    view.toast = None;
                    cx.notify();
                }
            });
        })
        .detach();
    }

    fn switcher_items(&self) -> Vec<SwitcherItem> {
        let q = self.switcher_query.trim().to_ascii_lowercase();
        let mut out = Vec::new();
        for note in &self.graph.notes {
            if note.is_ghost || note.is_virtual_compare {
                continue;
            }
            let hay = format!("{} {} {}", note.title, note.slug, note.owner_label).to_ascii_lowercase();
            if !q.is_empty() && !hay.contains(&q) {
                continue;
            }
            let group = match note.kind {
                NoteKind::Decision | NoteKind::Review | NoteKind::Consult => "DECISIONS & REVIEWS",
                _ => "NOTES",
            };
            out.push(SwitcherItem {
                group,
                title: note.title.clone(),
                subtitle: self
                    .graph
                    .strand(&note.strand_id)
                    .map(|s| s.title.clone())
                    .unwrap_or_else(|| note.kind.short_badge().into()),
                note_id: note.id.clone(),
                is_station: false,
                status_tone: note.status_tone,
                actors: note.actors.clone(),
            });
        }
        // Add distinct map stations not already matching a note title verbatim
        for st in &self.graph.stations {
            let hay = format!("{} {} {}", st.label, st.sublabel, st.citation).to_ascii_lowercase();
            if !q.is_empty() && !hay.contains(&q) {
                continue;
            }
            if out.iter().any(|x| x.note_id == st.note_id && x.title.to_ascii_lowercase().contains(&st.label.to_ascii_lowercase())) {
                continue;
            }
            out.push(SwitcherItem {
                group: "MAP STATIONS",
                title: st.label.clone(),
                subtitle: st.sublabel.clone(),
                note_id: st.note_id.clone(),
                is_station: true,
                status_tone: Tone::Info,
                actors: vec![st.actor],
            });
        }
        out.sort_by_key(|x| match x.group {
            "NOTES" => 0,
            "DECISIONS & REVIEWS" => 1,
            _ => 2,
        });
        out.truncate(12);
        out
    }

    fn handle_key_down(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let key = ev.keystroke.key.as_str();
        let ctrl = ev.keystroke.modifiers.control || ev.keystroke.modifiers.platform;
        let alt = ev.keystroke.modifiers.alt;

        // Global shortcuts that work even while editing / switching
        if ctrl && (key == "o" || key == "k") {
            self.switcher_open = !self.switcher_open;
            self.switcher_query.clear();
            self.switcher_selected = 0;
            cx.notify();
            return;
        }
        if ctrl && key == "e" && self.level == ZoomLevel::Vault {
            self.toggle_edit_mode(window, cx);
            return;
        }
        if ctrl && key == "s" && self.level == ZoomLevel::Vault {
            self.save_active_note(cx);
            return;
        }
        if alt && key == "left" && self.level == ZoomLevel::Vault {
            self.nav_history(-1, cx);
            return;
        }
        if alt && key == "right" && self.level == ZoomLevel::Vault {
            self.nav_history(1, cx);
            return;
        }

        // Quick Switcher input handling (bare 1/2/3/T/Y NEVER leak when Switcher is open!)
        if self.switcher_open {
            match key {
                "escape" => {
                    self.switcher_open = false;
                    cx.notify();
                }
                "backspace" => {
                    self.switcher_query.pop();
                    self.switcher_selected = 0;
                    cx.notify();
                }
                "down" => {
                    let max = self.switcher_items().len().saturating_sub(1);
                    self.switcher_selected = (self.switcher_selected + 1).min(max);
                    cx.notify();
                }
                "up" => {
                    self.switcher_selected = self.switcher_selected.saturating_sub(1);
                    cx.notify();
                }
                "enter" => {
                    let items = self.switcher_items();
                    if let Some(item) = items.get(self.switcher_selected) {
                        let nid = item.note_id.clone();
                        self.open_note(&nid, false, cx);
                    }
                }
                _ => {
                    if let Some(ref ch) = ev.keystroke.key_char {
                        if !ctrl && !alt && ch.chars().all(|c| !c.is_control()) {
                            self.switcher_query.push_str(ch);
                            self.switcher_selected = 0;
                            cx.notify();
                        }
                    }
                }
            }
            return;
        }

        // When Live Markdown Editor is active, ignore bare single-key shortcuts so typing works naturally!
        if self.edit_mode {
            if key == "escape" {
                self.toggle_edit_mode(window, cx);
            }
            return;
        }

        match key {
            "1" => self.set_level(ZoomLevel::Macro, cx),
            "2" => self.set_level(ZoomLevel::Meso, cx),
            "3" => self.set_level(ZoomLevel::Vault, cx),
            "=" | "+" => {
                self.zoom_x = (self.zoom_x * 1.25).clamp(1.0, 3.5);
                cx.notify();
            }
            "-" => {
                self.zoom_x = (self.zoom_x / 1.25).clamp(1.0, 3.5);
                if self.zoom_x <= 1.02 {
                    self.zoom_x = 1.0;
                    self.pan_x = 0.0;
                }
                cx.notify();
            }
            "0" => {
                self.zoom_x = 1.0;
                self.pan_x = 0.0;
                cx.notify();
            }
            "t" => self.cycle_theme(cx),
            "y" => {
                if let Some(n) = self.graph.note(&self.active_note_id) {
                    let cli = n.cli_command.clone();
                    self.copy_text(cli, "CLI command", cx);
                }
            }
            "escape" => {
                if self.key_popover_open {
                    self.key_popover_open = false;
                } else if self.ws_menu_open {
                    self.ws_menu_open = false;
                } else if self.split_backlinks_open {
                    self.split_backlinks_open = false;
                } else if self.focus != FocusTarget::None {
                    self.focus = FocusTarget::None;
                } else if self.level == ZoomLevel::Vault {
                    self.set_level(ZoomLevel::Meso, cx);
                    return;
                } else if self.level == ZoomLevel::Meso {
                    self.set_level(ZoomLevel::Macro, cx);
                    return;
                }
                cx.notify();
            }
            _ => {}
        }
    }

    fn hit_test_targets(targets: &SharedHitTargets, pos: Point<Pixels>) -> Option<crate::loom_canvas::HitTarget> {
        let px_x = f32::from(pos.x);
        let px_y = f32::from(pos.y);
        let list = targets.borrow();
        let mut best: Option<(f32, crate::loom_canvas::HitTarget)> = None;
        for t in list.iter() {
            let dx = px_x - f32::from(t.center.x);
            let dy = px_y - f32::from(t.center.y);
            let d = (dx * dx + dy * dy).sqrt();
            if d <= t.radius + 6.0 && best.as_ref().map(|b| d < b.0).unwrap_or(true) {
                best = Some((d, t.clone()));
            }
        }
        best.map(|b| b.1)
    }

    fn render_topbar(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let roles = pal.map_roles();
        let btn_style = |active: bool| {
            let mut d = div()
                .h(px(30.0))
                .px(px(10.0))
                .rounded(px(6.0))
                .flex()
                .items_center()
                .gap(px(5.0))
                .text_size(px(12.0))
                .cursor_pointer()
                .border_1();
            if active {
                d = d
                    .bg(pal.tinted(roles.now, 0x22))
                    .border_color(hex(roles.now))
                    .text_color(hex(pal.fg))
                    .font_weight(FontWeight::SEMIBOLD);
            } else {
                d = d
                    .bg(hex(pal.btn_bg))
                    .border_color(hex(pal.border))
                    .text_color(hex(pal.dim));
            }
            d
        };

        let mut bar = div()
            .w_full()
            .h(px(46.0))
            .px(px(14.0))
            .bg(hex(pal.panel))
            .border_b_1()
            .border_color(hex(pal.border))
            .flex()
            .items_center()
            .justify_between()
            .gap(px(10.0));

        // Left: Brand + Workspace selector
        let ws_label = format!("· {} · {}", self.graph.project_name, self.graph.milestone_label);
        let left = div()
            .flex()
            .items_center()
            .gap(px(8.0))
            .min_w_0()
            .child(icon(Icon::Branch, 16.0, pal.ink(roles.now)))
            .child(
                div()
                    .text_size(px(13.5))
                    .font_weight(FontWeight::BOLD)
                    .text_color(hex(pal.fg))
                    .whitespace_nowrap()
                    .child("Sift Watch"),
            )
            .child(
                div()
                    .id("ws-picker")
                    .cursor_pointer()
                    .px(px(6.0))
                    .py(px(3.0))
                    .rounded(px(5.0))
                    .text_size(px(12.5))
                    .text_color(hex(pal.dim))
                    .whitespace_nowrap()
                    .overflow_hidden()
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.ws_menu_open = !this.ws_menu_open;
                        cx.notify();
                    }))
                    .child(SharedString::from(ws_label)),
            );

        // Center-Right controls (uniform 30px height!)
        let mut right = div().flex().items_center().gap(px(7.0)).flex_none();

        // Segmented 1 Macro | 2 Meso | 3 Vault
        let seg = div()
            .h(px(30.0))
            .rounded(px(6.0))
            .bg(hex(pal.well))
            .border_1()
            .border_color(hex(pal.border))
            .flex()
            .items_center()
            .p(px(2.0))
            .gap(px(2.0))
            .child(
                div()
                    .id("lvl-macro")
                    .cursor_pointer()
                    .h(px(24.0))
                    .px(px(9.0))
                    .rounded(px(4.0))
                    .flex()
                    .items_center()
                    .text_size(px(12.0))
                    .when(self.level == ZoomLevel::Macro, |d| {
                        d.bg(hex(pal.panel))
                            .border_b_2()
                            .border_color(hex(roles.now))
                            .text_color(hex(pal.fg))
                            .font_weight(FontWeight::SEMIBOLD)
                    })
                    .when(self.level != ZoomLevel::Macro, |d| d.text_color(hex(pal.dim)))
                    .on_click(cx.listener(|this, _, _, cx| this.set_level(ZoomLevel::Macro, cx)))
                    .child("1 Macro"),
            )
            .child(
                div()
                    .id("lvl-meso")
                    .cursor_pointer()
                    .h(px(24.0))
                    .px(px(9.0))
                    .rounded(px(4.0))
                    .flex()
                    .items_center()
                    .text_size(px(12.0))
                    .when(self.level == ZoomLevel::Meso, |d| {
                        d.bg(hex(pal.panel))
                            .border_b_2()
                            .border_color(hex(roles.now))
                            .text_color(hex(pal.fg))
                            .font_weight(FontWeight::SEMIBOLD)
                    })
                    .when(self.level != ZoomLevel::Meso, |d| d.text_color(hex(pal.dim)))
                    .on_click(cx.listener(|this, _, _, cx| this.set_level(ZoomLevel::Meso, cx)))
                    .child("2 Meso"),
            )
            .child(
                div()
                    .id("lvl-vault")
                    .cursor_pointer()
                    .h(px(24.0))
                    .px(px(9.0))
                    .rounded(px(4.0))
                    .flex()
                    .items_center()
                    .text_size(px(12.0))
                    .when(self.level == ZoomLevel::Vault, |d| {
                        d.bg(hex(pal.panel))
                            .border_b_2()
                            .border_color(hex(roles.now))
                            .text_color(hex(pal.fg))
                            .font_weight(FontWeight::SEMIBOLD)
                    })
                    .when(self.level != ZoomLevel::Vault, |d| d.text_color(hex(pal.dim)))
                    .on_click(cx.listener(|this, _, _, cx| this.set_level(ZoomLevel::Vault, cx)))
                    .child("3 Vault"),
            );
        right = right.child(seg);

        // Needs Merge / Needs You pill (only when >0)
        if self.graph.needs_merge_count > 0 {
            let lbl = if self.demo_mode {
                format!("◇ {} Needs Merge", self.graph.needs_merge_count)
            } else {
                format!("◇ {} Needs You", self.graph.needs_merge_count)
            };
            right = right.child(
                div()
                    .id("btn-needs-merge")
                    .h(px(30.0))
                    .px(px(11.0))
                    .rounded(px(15.0))
                    .bg(pal.tinted(roles.needs_you, 0x22))
                    .border_1()
                    .border_color(hex(roles.needs_you))
                    .text_color(hex(pal.ink(roles.needs_you)))
                    .text_size(px(12.0))
                    .font_weight(FontWeight::SEMIBOLD)
                    .flex()
                    .items_center()
                    .cursor_pointer()
                    .on_click(cx.listener(|this, _, _, cx| {
                        if this.level == ZoomLevel::Vault {
                            let target = this.graph.needs_merge_note_id.clone();
                            this.open_note(&target, false, cx);
                        } else {
                            this.focus = if this.focus == FocusTarget::NeedsYou {
                                FocusTarget::None
                            } else {
                                FocusTarget::NeedsYou
                            };
                            if this.level == ZoomLevel::Macro {
                                this.set_level(ZoomLevel::Meso, cx);
                            } else {
                                cx.notify();
                            }
                        }
                    }))
                    .child(SharedString::from(lbl)),
            );
        }

        // Ctrl+O Switcher
        right = right.child(
            btn_style(self.switcher_open)
                .id("btn-switcher")
                .on_click(cx.listener(|this, _, _, cx| {
                    this.switcher_open = !this.switcher_open;
                    this.switcher_query.clear();
                    this.switcher_selected = 0;
                    cx.notify();
                }))
                .child("Ctrl+O Switcher"),
        );

        // Demo / Live toggle
        right = right.child(
            btn_style(self.demo_mode)
                .id("btn-demo-toggle")
                .on_click(cx.listener(|this, _, _, cx| this.toggle_demo_mode(cx)))
                .child(if self.demo_mode { "Demo · M7" } else { "Live DB" }),
        );

        // Theme cycle
        right = right.child(
            btn_style(false)
                .id("btn-theme")
                .on_click(cx.listener(|this, _, _, cx| this.cycle_theme(cx)))
                .child(icon(Icon::Palette, 13.0, pal.dim))
                .child(SharedString::from(self.dock.theme.name())),
        );

        // Classic Desk toggle
        right = right.child(
            btn_style(self.classic_mode)
                .id("btn-classic")
                .on_click(cx.listener(|this, _, window, cx| {
                    if this.classic_view.is_none() {
                        let paths = this.paths.clone();
                        let ws = this.workspace_filter.clone();
                        let demo = this.demo_mode;
                        let th = Some(this.dock.theme.id_str().to_string());
                        let view = cx.new(|cx| ThreadDeskView::new(paths, ws, demo, th, window, cx));
                        this.classic_view = Some(view);
                    }
                    this.classic_mode = !this.classic_mode;
                    cx.notify();
                }))
                .child(if self.classic_mode { "← Transit-Loom" } else { "Classic Desk" }),
        );

        bar = bar.child(left).child(right);
        bar.into_any_element()
    }

    fn render_map_screen(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let roles = pal.map_roles();
        let show_rail = self.level == ZoomLevel::Meso || self.morph_t > 0.5;

        let mut root = div()
            .flex_1()
            .w_full()
            .min_h_0()
            .flex()
            .flex_col()
            .bg(hex(pal.chassis))
            .relative();

        // Macro narrative header banner
        if self.level == ZoomLevel::Macro && self.morph_t < 0.35 {
            root = root.child(
                div()
                    .w_full()
                    .px(px(22.0))
                    .pt(px(12.0))
                    .pb(px(4.0))
                    .flex()
                    .flex_col()
                    .gap(px(3.0))
                    .child(
                        div()
                            .text_size(px(12.0))
                            .font_weight(FontWeight::BOLD)
                            .text_color(hex(pal.ink(roles.now)))
                            .child("MACRO · PROJECT ARC"),
                    )
                    .child(
                        div()
                            .text_size(px(13.0))
                            .text_color(hex(pal.fg))
                            .child(SharedString::from(self.graph.macro_story.clone())),
                    ),
            );
        }

        // Main map row: optional Meso Left Commitment Rail + Interactive GPU Map Canvas
        let mut mid = div().flex_1().w_full().min_h_0().flex().relative();

        if show_rail {
            let mut rail = div()
                .id("meso-rail-scroll")
                .w(px(244.0))
                .h_full()
                .flex_none()
                .overflow_y_scroll()
                .bg(hex(pal.drawer))
                .border_r_1()
                .border_color(hex(pal.border))
                .px(px(14.0))
                .py(px(14.0))
                .flex()
                .flex_col()
                .gap(px(8.0))
                .child(
                    div()
                        .flex()
                        .flex_col()
                        .gap(px(2.0))
                        .mb(px(4.0))
                        .child(
                            div()
                                .text_size(px(12.0))
                                .font_weight(FontWeight::BOLD)
                                .text_color(hex(pal.dim))
                                .child(SharedString::from(format!(
                                    "{} ACTIVE COMMITMENTS",
                                    self.graph.strands.len()
                                ))),
                        )
                        .child(
                            div()
                                .text_size(px(12.0))
                                .text_color(hex(pal.faint))
                                .font_family(FONT_MONO)
                                .child(SharedString::from(self.graph.plan_summary.clone())),
                        ),
                );

            if self.focus != FocusTarget::None {
                rail = rail.child(
                    div()
                        .id("clear-focus-chip")
                        .cursor_pointer()
                        .px(px(9.0))
                        .py(px(4.0))
                        .rounded(px(12.0))
                        .bg(pal.tinted(roles.now, 0x24))
                        .border_1()
                        .border_color(hex(roles.now))
                        .text_size(px(12.0))
                        .text_color(hex(pal.ink(roles.now)))
                        .font_weight(FontWeight::SEMIBOLD)
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.focus = FocusTarget::None;
                            cx.notify();
                        }))
                        .child("Focus active · Clear ×"),
                );
            }

            for strand in &self.graph.strands {
                let sid = strand.id.clone();
                let nid = strand.primary_note_id.clone();
                let is_focused = matches!(&self.focus, FocusTarget::Strand(x) if x == &sid)
                    || (self.focus == FocusTarget::NeedsYou && strand.status == crate::graph::StrandStatus::NeedsMerge);
                let (accent, glyph) = match strand.status {
                    crate::graph::StrandStatus::NeedsMerge => (roles.needs_you, "◇"),
                    crate::graph::StrandStatus::Active => (roles.now, "◉"),
                    crate::graph::StrandStatus::Merged => (roles.mainline, "◆"),
                    crate::graph::StrandStatus::Settled => (roles.mainline, "✓"),
                    crate::graph::StrandStatus::Retired => (roles.retired, "⊣"),
                };
                rail = rail.child(
                    div()
                        .id(SharedString::from(format!("rail-{}", strand.id)))
                        .cursor_pointer()
                        .px(px(8.0))
                        .py(px(8.0))
                        .rounded(px(6.0))
                        .border_l_2()
                        .border_color(if is_focused { hex(accent) } else { tint(accent, 0x88) })
                        .when(is_focused, |d| d.bg(pal.tinted(accent, 0x1A)))
                        .flex()
                        .items_start()
                        .justify_between()
                        .gap(px(6.0))
                        .on_click(cx.listener(move |this, ev: &gpui::ClickEvent, _, cx| {
                            if ev.click_count() >= 2 {
                                this.open_note(&nid, false, cx);
                            } else {
                                let tgt = FocusTarget::Strand(sid.clone());
                                this.focus = if this.focus == tgt { FocusTarget::None } else { tgt };
                                cx.notify();
                            }
                        }))
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .flex()
                                .flex_col()
                                .gap(px(2.0))
                                .child(
                                    div()
                                        .text_size(px(12.5))
                                        .font_weight(FontWeight::SEMIBOLD)
                                        .text_color(hex(if strand.status == crate::graph::StrandStatus::Retired {
                                            pal.faint
                                        } else {
                                            pal.fg
                                        }))
                                        .child(SharedString::from(strand.title.clone())),
                                )
                                .child(
                                    div()
                                        .text_size(px(12.0))
                                        .text_color(hex(pal.dim))
                                        .child(SharedString::from(strand.subtitle.clone())),
                                ),
                        )
                        .child(
                            div()
                                .text_size(px(13.0))
                                .font_weight(FontWeight::BOLD)
                                .text_color(hex(pal.ink(accent)))
                                .child(glyph),
                        ),
                );
            }

            // Expandable settled strands (+4 settled strands · M6 Audio Engine)
            if !self.graph.settled_strands.is_empty() {
                let chev = if self.settled_expanded { "▾" } else { "▸" };
                rail = rail.child(
                    div()
                        .id("settled-toggle")
                        .cursor_pointer()
                        .mt(px(4.0))
                        .px(px(8.0))
                        .py(px(6.0))
                        .rounded(px(6.0))
                        .bg(hex(pal.btn_bg))
                        .text_size(px(12.0))
                        .text_color(hex(pal.dim))
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.settled_expanded = !this.settled_expanded;
                            cx.notify();
                        }))
                        .child(SharedString::from(format!("{chev} {}", self.graph.settled_group_label))),
                );
                if self.settled_expanded {
                    for s_item in &self.graph.settled_strands {
                        rail = rail.child(
                            div()
                                .pl(px(12.0))
                                .py(px(3.0))
                                .flex()
                                .flex_col()
                                .child(
                                    div()
                                        .text_size(px(12.0))
                                        .text_color(hex(pal.dim))
                                        .child(SharedString::from(format!("✓ {}", s_item.title))),
                                )
                                .child(
                                    div()
                                        .text_size(px(11.5))
                                        .text_color(hex(pal.faint))
                                        .child(SharedString::from(format!("{} · {}", s_item.outcome, s_item.sha))),
                                ),
                        );
                    }
                }
            }

            mid = mid.child(rail);
        }

        // GPU Canvas container with pointer hover, click & wheel zoom
        let canvas_el = render_main_map_canvas(MapRenderParams {
            graph: Arc::clone(&self.graph),
            pal: *pal,
            morph_t: self.morph_t,
            pan_x: self.pan_x,
            zoom_x: self.zoom_x,
            hovered_station: self.hovered_station.clone(),
            selected_station: self.graph.note(&self.active_note_id).map(|n| n.station_id.clone()),
            focus: self.focus.clone(),
            run_expanded: self.run_expanded,
            hits: self.map_hits.clone(),
        });

        let map_host = div()
            .id("map-canvas-host")
            .flex_1()
            .h_full()
            .min_w_0()
            .relative()
            .cursor_pointer()
            .on_mouse_move(cx.listener(|this, ev: &MouseMoveEvent, _, cx| {
                let hit = Self::hit_test_targets(&this.map_hits, ev.position);
                let new_id = hit.as_ref().map(|h| h.id.clone());
                if new_id != this.hovered_station {
                    this.hovered_station = new_id;
                    this.hovered_citation = hit.map(|h| (h.label, h.citation));
                    cx.notify();
                }
            }))
            .on_mouse_down(MouseButton::Left, cx.listener(|this, ev: &gpui::MouseDownEvent, _, cx| {
                this.key_popover_open = false;
                this.ws_menu_open = false;
                if let Some(hit) = Self::hit_test_targets(&this.map_hits, ev.position) {
                    if hit.is_folded_run {
                        this.run_expanded = !this.run_expanded;
                        cx.notify();
                    } else if this.level == ZoomLevel::Macro
                        && ev.click_count < 2
                        && hit.id != "weir"
                        && hit.id != "wg"
                        && !hit.id.starts_with("run:")
                        && !hit.id.starts_with("arch:")
                        && !hit.id.starts_with("st:")
                        && !hit.id.starts_with("esc:")
                    {
                        this.set_level(ZoomLevel::Meso, cx);
                    } else {
                        this.open_note(&hit.note_id, false, cx);
                    }
                } else if this.focus != FocusTarget::None {
                    this.focus = FocusTarget::None;
                    cx.notify();
                }
            }))
            .on_scroll(cx.listener(|this, ev: &ScrollEvent, _, cx| {
                let delta = ev.delta.pixel_delta(px(20.0));
                if ev.modifiers.control || ev.modifiers.platform {
                    let dy = f32::from(delta.y);
                    let factor = if dy > 0.0 { 1.12 } else { 1.0 / 1.12 };
                    this.zoom_x = (this.zoom_x * factor).clamp(1.0, 3.5);
                    if this.zoom_x <= 1.02 {
                        this.zoom_x = 1.0;
                        this.pan_x = 0.0;
                    }
                    cx.notify();
                } else if ev.modifiers.shift || f32::from(delta.x).abs() > f32::from(delta.y).abs() {
                    let max_pan = (1100.0 * (this.zoom_x - 1.0)).max(240.0);
                    this.pan_x = (this.pan_x + f32::from(delta.y) * 0.8 + f32::from(delta.x) * 0.8)
                        .clamp(-max_pan, 240.0);
                    cx.notify();
                } else {
                    let dy = f32::from(delta.y);
                    if dy > 6.0 {
                        match this.level {
                            ZoomLevel::Macro => this.set_level(ZoomLevel::Meso, cx),
                            ZoomLevel::Meso => this.set_level(ZoomLevel::Vault, cx),
                            ZoomLevel::Vault => {}
                        }
                    } else if dy < -6.0 {
                        if this.level == ZoomLevel::Meso {
                            this.set_level(ZoomLevel::Macro, cx);
                        }
                    }
                }
            }))
            .child(canvas_el);

        // Floating provenance tooltip on station hover
        let mut map_host = map_host;
        if let Some((ref title, ref cit)) = self.hovered_citation {
            map_host = map_host.child(
                div()
                    .absolute()
                    .top(px(10.0))
                    .right(px(14.0))
                    .px(px(12.0))
                    .py(px(7.0))
                    .rounded(px(7.0))
                    .bg(hex(pal.panel))
                    .border_1()
                    .border_color(hex(pal.border_hi))
                    .flex()
                    .flex_col()
                    .gap(px(2.0))
                    .child(
                        div()
                            .text_size(px(12.5))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(hex(pal.fg))
                            .child(SharedString::from(title.clone())),
                    )
                    .child(
                        div()
                            .text_size(px(12.0))
                            .text_color(hex(pal.dim))
                            .child(SharedString::from(format!("{cit} · Click to open"))),
                    ),
            );
        }

        // Floating 3-Step "Why" Focus Story Card (bottom-left of canvas)
        if let Some(story) = self.graph.why_story_for(&self.focus) {
            let target_note = story.primary_note_id.clone();
            let mut card = div()
                .absolute()
                .left(px(18.0))
                .bottom(px(14.0))
                .w(px(430.0))
                .p(px(14.0))
                .rounded(px(10.0))
                .bg(hex(pal.panel))
                .border_1()
                .border_color(hex(roles.needs_you))
                .flex()
                .flex_col()
                .gap(px(6.0))
                .child(
                    div()
                        .text_size(px(12.0))
                        .font_weight(FontWeight::BOLD)
                        .text_color(hex(pal.ink(roles.needs_you)))
                        .child(SharedString::from(story.badge)),
                )
                .child(
                    div()
                        .text_size(px(14.0))
                        .font_weight(FontWeight::BOLD)
                        .text_color(hex(pal.fg))
                        .child(SharedString::from(story.title)),
                );
            for (idx, step) in story.steps.iter().enumerate() {
                card = card.child(
                    div()
                        .flex()
                        .items_start()
                        .gap(px(7.0))
                        .text_size(px(12.0))
                        .text_color(hex(pal.dim))
                        .child(
                            div()
                                .w(px(18.0))
                                .h(px(18.0))
                                .rounded(px(9.0))
                                .bg(hex(pal.btn_bg))
                                .text_color(hex(pal.fg))
                                .font_weight(FontWeight::BOLD)
                                .flex()
                                .items_center()
                                .justify_center()
                                .flex_none()
                                .child(SharedString::from(format!("{}", idx + 1))),
                        )
                        .child(div().flex_1().min_w_0().child(SharedString::from(step.clone()))),
                );
            }
            card = card.child(
                div()
                    .mt(px(4.0))
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(8.0))
                            .child(
                                div()
                                    .id("why-open-note")
                                    .cursor_pointer()
                                    .px(px(10.0))
                                    .py(px(4.0))
                                    .rounded(px(6.0))
                                    .bg(pal.tinted(roles.needs_you, 0x26))
                                    .border_1()
                                    .border_color(hex(roles.needs_you))
                                    .text_size(px(12.0))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(hex(pal.ink(roles.needs_you)))
                                    .on_click(cx.listener(move |this, _, _, cx| {
                                        this.open_note(&target_note, false, cx);
                                    }))
                                    .child("Open Note →"),
                            )
                            .child(
                                div()
                                    .id("why-clear")
                                    .cursor_pointer()
                                    .px(px(9.0))
                                    .py(px(4.0))
                                    .rounded(px(6.0))
                                    .bg(hex(pal.btn_bg))
                                    .border_1()
                                    .border_color(hex(pal.border))
                                    .text_size(px(12.0))
                                    .text_color(hex(pal.dim))
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.focus = FocusTarget::None;
                                        cx.notify();
                                    }))
                                    .child("Clear · Esc"),
                            ),
                    )
                    .child(
                        div()
                            .text_size(px(12.0))
                            .text_color(hex(pal.faint))
                            .child(SharedString::from(story.strand_label)),
                    ),
            );
            map_host = map_host.child(card);
        }

        mid = mid.child(map_host);
        root = root.child(mid);

        // Calm Swiss Footer: Focus chips left, subtle hint + Key popover trigger right!
        let focus_chip = |id: &'static str, label: &'static str, target: FocusTarget, accent: u32, cx: &mut Context<Self>| {
            let active = self.focus == target;
            div()
                .id(id)
                .cursor_pointer()
                .h(px(26.0))
                .px(px(10.0))
                .rounded(px(13.0))
                .border_1()
                .border_color(if active { hex(accent) } else { hex(pal.border) })
                .bg(if active { pal.tinted(accent, 0x24) } else { hex(pal.btn_bg) })
                .text_size(px(12.0))
                .text_color(hex(if active { pal.ink(accent) } else { pal.dim }))
                .font_weight(if active { FontWeight::SEMIBOLD } else { FontWeight::NORMAL })
                .flex()
                .items_center()
                .on_click(cx.listener(move |this, _, _, cx| {
                    this.focus = if this.focus == target {
                        FocusTarget::None
                    } else {
                        target.clone()
                    };
                    cx.notify();
                }))
                .child(label)
        };

        let has_actor = |target: ActorKey| {
            self.graph.strands.iter().any(|st| st.owner == target)
                || self.graph.stations.iter().any(|s| s.actor == target)
        };
        let mut focus_bar = div()
            .flex()
            .items_center()
            .gap(px(8.0))
            .child(div().text_size(px(12.0)).text_color(hex(pal.faint)).child("Focus"))
            .child(focus_chip("fc-cl", "Cl  Claude", FocusTarget::Agent(ActorKey::Claude), pal.fg, cx))
            .child(focus_chip("fc-cx", "Cx  Codex", FocusTarget::Agent(ActorKey::Codex), pal.fg, cx));
        if !self.graph.is_demo && has_actor(ActorKey::Antigravity) {
            focus_bar = focus_bar.child(focus_chip(
                "fc-an",
                "An  Antigravity",
                FocusTarget::Agent(ActorKey::Antigravity),
                pal.cyan,
                cx,
            ));
        }
        if has_actor(ActorKey::OpenCode) {
            focus_bar = focus_bar.child(focus_chip(
                "fc-oc",
                "Oc  OpenCode",
                FocusTarget::Agent(ActorKey::OpenCode),
                pal.magenta,
                cx,
            ));
        }
        focus_bar = focus_bar.child(focus_chip(
            "fc-ny",
            "◇  Needs You",
            FocusTarget::NeedsYou,
            roles.needs_you,
            cx,
        ));

        let footer = div()
            .w_full()
            .h(px(38.0))
            .px(px(16.0))
            .bg(hex(pal.panel))
            .border_t_1()
            .border_color(hex(pal.border))
            .flex()
            .items_center()
            .justify_between()
            .child(focus_bar)
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(10.0))
                    .child(
                        div()
                            .text_size(px(12.0))
                            .text_color(hex(pal.faint))
                            .child(if self.level == ZoomLevel::Macro {
                                "Click station · scroll or 1 2 3 · Esc"
                            } else {
                                "Click row = why · double-click = note · 1 2 3 · Esc"
                            }),
                    )
                    .child(
                        div()
                            .id("btn-key-pop")
                            .cursor_pointer()
                            .h(px(26.0))
                            .px(px(10.0))
                            .rounded(px(6.0))
                            .bg(if self.key_popover_open {
                                pal.tinted(roles.now, 0x22)
                            } else {
                                hex(pal.btn_bg)
                            })
                            .border_1()
                            .border_color(if self.key_popover_open { hex(roles.now) } else { hex(pal.border) })
                            .text_size(px(12.0))
                            .text_color(hex(pal.fg))
                            .flex()
                            .items_center()
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.key_popover_open = !this.key_popover_open;
                                cx.notify();
                            }))
                            .child("ⓘ Key"),
                    ),
            );
        root = root.child(footer);

        // Floating Key Popover (when open)
        if self.key_popover_open {
            let key_row = |swatch: &'static str, color: u32, name: &'static str, desc: &'static str| {
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap(px(12.0))
                    .text_size(px(12.0))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(6.0))
                            .child(div().text_color(hex(pal.ink(color))).font_weight(FontWeight::BOLD).child(swatch))
                            .child(div().text_color(hex(pal.fg)).child(name)),
                    )
                    .child(div().text_color(hex(pal.faint)).child(desc))
            };
            root = root.child(
                div()
                    .absolute()
                    .right(px(16.0))
                    .bottom(px(46.0))
                    .w(px(430.0))
                    .p(px(14.0))
                    .rounded(px(10.0))
                    .bg(hex(pal.panel))
                    .border_1()
                    .border_color(hex(pal.border_hi))
                    .flex()
                    .flex_col()
                    .gap(px(10.0))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(
                                div()
                                    .text_size(px(12.0))
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(hex(pal.dim))
                                    .child("MAP & PROVENANCE KEY"),
                            )
                            .child(
                                div()
                                    .id("key-close")
                                    .cursor_pointer()
                                    .text_size(px(13.0))
                                    .text_color(hex(pal.faint))
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.key_popover_open = false;
                                        cx.notify();
                                    }))
                                    .child("×"),
                            ),
                    )
                    .child(
                        div()
                            .flex()
                            .gap(px(18.0))
                            .child(
                                div()
                                    .flex_1()
                                    .flex()
                                    .flex_col()
                                    .gap(px(5.0))
                                    .child(div().text_size(px(12.0)).text_color(hex(pal.faint)).child("Certainty & Line Style"))
                                    .child(key_row("━━", roles.mainline, "Recorded", "Git · Sift DB"))
                                    .child(key_row("━○", roles.mainline, "Derived", "parent / rollup"))
                                    .child(key_row("╌╌", roles.pivot, "Inferred", "co-triggered"))
                                    .child(key_row("┄┄", roles.forecast, "Forecast", "post-NOW")),
                            )
                            .child(
                                div()
                                    .flex_1()
                                    .flex()
                                    .flex_col()
                                    .gap(px(5.0))
                                    .child(div().text_size(px(12.0)).text_color(hex(pal.faint)).child("Semantic Accents"))
                                    .child(key_row("◇", roles.needs_you, "Needs You", "awaiting merge"))
                                    .child(key_row("╱", roles.pivot, "Plan Rev 2", "scope pivot"))
                                    .child(key_row("●", roles.now, "NOW", "active QA"))
                                    .child(key_row("╰─", roles.worktree, "Worktree", "isolated edit"))
                                    .child(key_row("⌒", roles.consult, "Consult", "read-only")),
                            ),
                    ),
            );
        }

        root.into_any_element()
    }

    fn render_vault_screen(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let roles = pal.map_roles();
        let active_note = self
            .graph
            .note(&self.active_note_id)
            .or_else(|| self.graph.notes.first());
        let active_station_id = active_note
            .map(|n| n.station_id.clone())
            .unwrap_or_else(|| "wg".into());
        let split_b_station_id = if self.compare_mode {
            Some("weir".into())
        } else {
            self.split_note_id
                .as_deref()
                .and_then(|id| self.graph.note(id))
                .map(|n| n.station_id.clone())
        };

        let mut root = div()
            .flex_1()
            .w_full()
            .min_h_0()
            .flex()
            .flex_col()
            .bg(hex(pal.panel))
            .relative();

        // 1. Top Docked 3-Detent Transit Strip
        let strip_canvas = render_transit_strip_canvas(StripRenderParams {
            graph: Arc::clone(&self.graph),
            pal: *pal,
            detent: self.strip_detent,
            active_station_id: active_station_id.clone(),
            split_b_station_id,
            highlight_station_id: self.strip_hover_station.clone(),
            hits: self.strip_hits.clone(),
        });

        let readout_label = if self.compare_mode {
            "A ○ V3-Master-Roadmap @ v1 (8d99b3c) ↔ B ✦ V3-Master-Roadmap @ v2 (e559fdd)".into()
        } else if let Some(ref b_id) = self.split_note_id {
            let a_t = active_note.map(|n| n.title.as_str()).unwrap_or("Pane A");
            let b_t = self.graph.note(b_id).map(|n| n.title.as_str()).unwrap_or("Pane B");
            format!("A  {a_t}  ↔  B  {b_t}")
        } else if let Some(n) = active_note {
            format!("◇ {} · {} · {}", n.title, n.status, n.plan_rev)
        } else {
            "Vault".into()
        };

        let strip_wrap = div()
            .id("vault-strip")
            .w_full()
            .relative()
            .border_b_1()
            .border_color(hex(pal.border))
            .cursor_pointer()
            .on_mouse_down(MouseButton::Left, cx.listener(|this, ev: &gpui::MouseDownEvent, _, cx| {
                if let Some(hit) = Self::hit_test_targets(&this.strip_hits, ev.position) {
                    this.open_note(&hit.note_id, false, cx);
                }
            }))
            .child(strip_canvas)
            .when(self.strip_detent != StripDetent::Expanded, |d| {
                d.child(
                    div()
                        .absolute()
                        .top(px(5.0))
                        .left(px(14.0))
                        .px(px(9.0))
                        .py(px(2.0))
                        .rounded(px(5.0))
                        .bg(hex(pal.panel))
                        .border_1()
                        .border_color(hex(pal.border))
                        .text_size(px(12.0))
                        .text_color(hex(pal.dim))
                        .child(SharedString::from(readout_label)),
                )
            })
            .child(
                div()
                    .id("strip-detent-handle")
                    .cursor_pointer()
                    .absolute()
                    .bottom(px(3.0))
                    .left(px(0.0))
                    .right(px(0.0))
                    .flex()
                    .justify_center()
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.strip_detent = this.strip_detent.next();
                        cx.notify();
                    }))
                    .child(
                        div()
                            .w(px(44.0))
                            .h(px(4.0))
                            .rounded(px(2.0))
                            .bg(hex(pal.border_hi)),
                    ),
            );
        root = root.child(strip_wrap);

        // 2. Obsidian Tab & Sub-Bar
        let bl_count = self.graph.backlinks_for(&self.active_note_id).len();
        let sub_btn = |id: &'static str, label: String, active: bool| {
            div()
                .id(id)
                .cursor_pointer()
                .h(px(26.0))
                .px(px(8.0))
                .rounded(px(5.0))
                .flex()
                .items_center()
                .gap(px(4.0))
                .text_size(px(12.0))
                .when(active, |d| {
                    d.bg(pal.tinted(roles.now, 0x22))
                        .text_color(hex(pal.ink(roles.now)))
                        .font_weight(FontWeight::SEMIBOLD)
                })
                .when(!active, |d| d.text_color(hex(pal.dim)))
                .child(SharedString::from(label))
        };

        let mut tab_strip = div().flex_1().min_w_0().flex().items_center().gap(px(2.0)).overflow_hidden();
        for tid in &self.tabs {
            let is_cur = !self.compare_mode && tid == &self.active_note_id;
            let title = self
                .graph
                .note(tid)
                .map(|n| crate::graph::trunc_ellipsis(&n.title, 26))
                .unwrap_or_else(|| crate::graph::trunc_ellipsis(tid, 26));
            let open_id = tid.clone();
            let close_id = tid.clone();
            tab_strip = tab_strip.child(
                div()
                    .id(SharedString::from(format!("tab-{tid}")))
                    .cursor_pointer()
                    .h(px(34.0))
                    .px(px(11.0))
                    .flex()
                    .items_center()
                    .gap(px(7.0))
                    .border_b_2()
                    .border_color(if is_cur { hex(roles.now) } else { tint(pal.panel, 0) })
                    .bg(if is_cur { hex(pal.panel) } else { hex(pal.drawer) })
                    .text_size(px(12.0))
                    .text_color(hex(if is_cur { pal.fg } else { pal.dim }))
                    .font_weight(if is_cur { FontWeight::SEMIBOLD } else { FontWeight::NORMAL })
                    .on_click(cx.listener(move |this, _, _, cx| this.open_note(&open_id, false, cx)))
                    .child(SharedString::from(title))
                    .child(
                        div()
                            .id(SharedString::from(format!("tab-x-{tid}")))
                            .text_size(px(12.0))
                            .text_color(hex(pal.faint))
                            .on_click(cx.listener(move |this, _, _, cx| {
                                cx.stop_propagation();
                                if this.tabs.len() > 1 {
                                    this.tabs.retain(|x| x != &close_id);
                                    if this.active_note_id == close_id {
                                        if let Some(first) = this.tabs.first().cloned() {
                                            this.open_note(&first, false, cx);
                                        }
                                    }
                                    cx.notify();
                                }
                            }))
                            .child("×"),
                    ),
            );
        }
        if self.compare_mode {
            tab_strip = tab_strip.child(
                div()
                    .h(px(34.0))
                    .px(px(11.0))
                    .flex()
                    .items_center()
                    .gap(px(6.0))
                    .border_b_2()
                    .border_color(hex(roles.pivot))
                    .bg(hex(pal.panel))
                    .text_size(px(12.0))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(hex(pal.fg))
                    .child("Roadmap · v1 ↔ v2"),
            );
        }

        let mut right_actions = div().flex().items_center().gap(px(6.0)).flex_none();
        if self.compare_mode {
            right_actions = right_actions.child(
                div()
                    .px(px(8.0))
                    .py(px(3.0))
                    .rounded(px(5.0))
                    .bg(pal.tinted(roles.pivot, 0x22))
                    .text_size(px(12.0))
                    .text_color(hex(pal.ink(roles.pivot)))
                    .child("v1 → v2 · 3 sections revised · 2 rationale notes"),
            );
        } else {
            let edit_lbl = if self.edit_mode {
                if self.edit_dirty { "Done · Ctrl+E •" } else { "Reading · Ctrl+E" }
            } else {
                "Edit · Ctrl+E"
            };
            right_actions = right_actions.child(
                sub_btn("btn-edit-md", edit_lbl.into(), self.edit_mode)
                    .on_click(cx.listener(|this, _, window, cx| this.toggle_edit_mode(window, cx))),
            );
            if self.edit_mode {
                right_actions = right_actions.child(
                    sub_btn("btn-save-md", "Save · Ctrl+S".into(), true)
                        .on_click(cx.listener(|this, _, _, cx| this.save_active_note(cx))),
                );
            }
        }

        let in_split = self.split_note_id.is_some() || self.compare_mode;
        right_actions = right_actions
            .child(
                sub_btn("btn-split", if in_split { "Close Split".into() } else { "Split".into() }, in_split)
                    .on_click(cx.listener(|this, _, _, cx| {
                        if this.split_note_id.is_some() || this.compare_mode {
                            this.close_split(cx);
                        } else {
                            let companion = if this.active_note_id == "Waveguide-Clamp" {
                                "M7-Stage-2-Plan".to_string()
                            } else {
                                this.graph
                                    .outgoing_for(&this.active_note_id)
                                    .first()
                                    .map(|n| n.id.clone())
                                    .unwrap_or_else(|| this.graph.default_note_id.clone())
                            };
                            this.open_note(&companion, true, cx);
                        }
                    })),
            )
            .child(
                sub_btn(
                    "btn-backlinks",
                    format!("Backlinks · {bl_count}"),
                    if in_split { self.split_backlinks_open } else { self.backlinks_visible },
                )
                .on_click(cx.listener(|this, _, _, cx| {
                    if this.split_note_id.is_some() || this.compare_mode {
                        this.split_backlinks_open = !this.split_backlinks_open;
                    } else {
                        this.backlinks_visible = !this.backlinks_visible;
                    }
                    cx.notify();
                })),
            )
            .child(
                sub_btn("btn-back-map", "Map · Esc".into(), false)
                    .on_click(cx.listener(|this, _, _, cx| this.set_level(ZoomLevel::Meso, cx))),
            );

        let subbar = div()
            .w_full()
            .h(px(36.0))
            .px(px(10.0))
            .bg(hex(pal.drawer))
            .border_b_1()
            .border_color(hex(pal.border))
            .flex()
            .items_center()
            .gap(px(6.0))
            .child(
                sub_btn("nav-back", "←".into(), false)
                    .on_click(cx.listener(|this, _, _, cx| this.nav_history(-1, cx))),
            )
            .child(
                sub_btn("nav-fwd", "→".into(), false)
                    .on_click(cx.listener(|this, _, _, cx| this.nav_history(1, cx))),
            )
            .child(
                sub_btn("btn-explorer", "☰ Vault".into(), self.explorer_open)
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.explorer_open = !this.explorer_open;
                        cx.notify();
                    })),
            )
            .child(tab_strip)
            .child(right_actions);
        root = root.child(subbar);

        // 3. Vault Body: Optional Left Explorer + Center Reading/Edit/Split Pane + Right Backlinks Rail
        let mut body = div().flex_1().w_full().min_h_0().flex().relative();

        if self.explorer_open {
            body = body.child(self.render_vault_explorer(pal, cx));
        }

        if self.compare_mode {
            body = body.child(self.render_compare_split(pal, cx));
        } else if let Some(ref b_id) = self.split_note_id {
            let pane_a = active_note
                .map(|n| self.render_note_pane(n, true, Some("A"), &self.scroll_a, pal, cx))
                .unwrap_or_else(|| div().flex_1().into_any_element());
            let pane_b = self
                .graph
                .note(b_id)
                .map(|n| self.render_note_pane(n, false, Some("B"), &self.scroll_b, pal, cx))
                .unwrap_or_else(|| div().flex_1().into_any_element());
            body = body.child(
                div()
                    .flex_1()
                    .min_w_0()
                    .h_full()
                    .child(
                        h_resizable("vault-split-group")
                            .child(resizable_panel().child(pane_a))
                            .child(resizable_panel().child(pane_b)),
                    ),
            );
        } else if let Some(n) = active_note {
            body = body.child(self.render_note_pane(n, true, None, &self.scroll_a, pal, cx));
        }

        // Right Backlinks rail (auto-hidden in Split Mode unless slide-over drawer is toggled)
        if !in_split && self.backlinks_visible {
            if let Some(n) = active_note {
                body = body.child(self.render_backlinks_rail(n, false, pal, cx));
            }
        } else if in_split && self.split_backlinks_open {
            let target_note = match self.split_backlinks_pane {
                SplitBacklinksPane::PaneA => active_note,
                SplitBacklinksPane::PaneB => self.split_note_id.as_deref().and_then(|id| self.graph.note(id)).or(active_note),
            };
            if let Some(n) = target_note {
                body = body.child(
                    div()
                        .absolute()
                        .top(px(0.0))
                        .right(px(0.0))
                        .bottom(px(0.0))
                        .child(self.render_backlinks_rail(n, true, pal, cx)),
                );
            }
        }

        root = root.child(body);

        // 4. Calm Obsidian Status Bar
        let (tiers_txt, cli_txt, mode_txt) = active_note
            .map(|n| {
                (
                    n.proof_tiers
                        .iter()
                        .map(|t| format!("# {t}"))
                        .collect::<Vec<_>>()
                        .join("  ·  "),
                    n.cli_command.clone(),
                    if n.is_writable_repo_doc { "editable · Ctrl+E" } else { "read-only" },
                )
            })
            .unwrap_or_else(|| ("# Git DAG".into(), "sift status".into(), "read-only"));
        let cli_copy = cli_txt.clone();
        let status_bar = div()
            .w_full()
            .h(px(30.0))
            .px(px(14.0))
            .bg(hex(pal.drawer))
            .border_t_1()
            .border_color(hex(pal.border))
            .flex()
            .items_center()
            .justify_between()
            .text_size(px(12.0))
            .child(div().text_color(hex(pal.faint)).child(SharedString::from(tiers_txt)))
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(10.0))
                    .child(
                        div()
                            .font_family(FONT_MONO)
                            .text_color(hex(pal.dim))
                            .child(SharedString::from(format!("$ {cli_txt}"))),
                    )
                    .child(div().text_color(hex(pal.ink(pal.green))).child(mode_txt))
                    .child(
                        div()
                            .id("btn-copy-cli")
                            .cursor_pointer()
                            .px(px(8.0))
                            .py(px(2.0))
                            .rounded(px(4.0))
                            .bg(hex(pal.btn_bg))
                            .border_1()
                            .border_color(hex(pal.border))
                            .text_color(hex(pal.fg))
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.copy_text(cli_copy.clone(), "CLI command", cx);
                            }))
                            .child("Copy CLI  Y"),
                    ),
            );
        root = root.child(status_bar);

        root.into_any_element()
    }

    fn render_vault_explorer(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let roles = pal.map_roles();
        let mut col = div()
            .w(px(236.0))
            .h_full()
            .flex_none()
            .bg(hex(pal.drawer))
            .border_r_1()
            .border_color(hex(pal.border))
            .flex()
            .flex_col();

        // Files | Outline tabs
        col = col.child(
            div()
                .h(px(34.0))
                .px(px(8.0))
                .border_b_1()
                .border_color(hex(pal.border))
                .flex()
                .items_center()
                .gap(px(6.0))
                .child(
                    div()
                        .id("exp-files")
                        .cursor_pointer()
                        .flex_1()
                        .h(px(26.0))
                        .flex()
                        .items_center()
                        .justify_center()
                        .border_b_2()
                        .border_color(if self.explorer_tab == ExplorerTab::Files { hex(roles.now) } else { tint(pal.drawer, 0) })
                        .text_size(px(12.0))
                        .text_color(hex(if self.explorer_tab == ExplorerTab::Files { pal.fg } else { pal.dim }))
                        .font_weight(FontWeight::SEMIBOLD)
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.explorer_tab = ExplorerTab::Files;
                            cx.notify();
                        }))
                        .child("Files"),
                )
                .child(
                    div()
                        .id("exp-outline")
                        .cursor_pointer()
                        .flex_1()
                        .h(px(26.0))
                        .flex()
                        .items_center()
                        .justify_center()
                        .border_b_2()
                        .border_color(if self.explorer_tab == ExplorerTab::Outline { hex(roles.now) } else { tint(pal.drawer, 0) })
                        .text_size(px(12.0))
                        .text_color(hex(if self.explorer_tab == ExplorerTab::Outline { pal.fg } else { pal.dim }))
                        .font_weight(FontWeight::SEMIBOLD)
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.explorer_tab = ExplorerTab::Outline;
                            cx.notify();
                        }))
                        .child("Outline"),
                ),
        );

        let mut list = div()
            .id("explorer-scroll")
            .flex_1()
            .min_h_0()
            .overflow_y_scroll()
            .p(px(10.0))
            .flex()
            .flex_col()
            .gap(px(10.0));

        match self.explorer_tab {
            ExplorerTab::Files => {
                for (group_name, group_notes) in self.graph.explorer_groups() {
                    let mut sec = div()
                        .flex()
                        .flex_col()
                        .gap(px(3.0))
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .justify_between()
                                .px(px(4.0))
                                .text_size(px(11.5))
                                .font_weight(FontWeight::BOLD)
                                .text_color(hex(pal.faint))
                                .child(group_name)
                                .child(SharedString::from(format!("{}", group_notes.len()))),
                        );
                    for n in group_notes {
                        let nid = n.id.clone();
                        let active = n.id == self.active_note_id;
                        let dot_col = tone_hex(n.status_tone, pal);
                        sec = sec.child(
                            div()
                                .id(SharedString::from(format!("exp-n-{}", n.id)))
                                .cursor_pointer()
                                .px(px(7.0))
                                .py(px(5.0))
                                .rounded(px(5.0))
                                .when(active, |d| {
                                    d.bg(pal.tinted(roles.now, 0x22))
                                        .border_l_2()
                                        .border_color(hex(roles.now))
                                })
                                .flex()
                                .items_center()
                                .justify_between()
                                .gap(px(6.0))
                                .on_click(cx.listener(move |this, ev: &gpui::ClickEvent, _, cx| {
                                    let split = ev.modifiers().control || ev.modifiers().platform;
                                    this.open_note(&nid, split, cx);
                                }))
                                .child(
                                    div()
                                        .flex_1()
                                        .min_w_0()
                                        .text_size(px(12.0))
                                        .text_color(hex(if n.is_ghost { pal.faint } else if active { pal.fg } else { pal.dim }))
                                        .when(n.is_ghost, |d| d.italic())
                                        .overflow_hidden()
                                        .whitespace_nowrap()
                                        .child(SharedString::from(n.slug.clone())),
                                )
                                .when(!n.is_ghost, |d| {
                                    d.child(div().w(px(6.0)).h(px(6.0)).rounded(px(3.0)).bg(hex(dot_col)).flex_none())
                                }),
                        );
                    }
                    list = list.child(sec);
                }
                list = list.child(
                    div()
                        .mt(px(8.0))
                        .px(px(4.0))
                        .text_size(px(11.5))
                        .text_color(hex(pal.faint))
                        .child("Ctrl+click opens in Split · dimmed italics = linked, not created yet"),
                );
            }
            ExplorerTab::Outline => {
                if let Some(n) = self.graph.note(&self.active_note_id) {
                    let blocks = parse_markdown(&n.markdown);
                    let mut count = 0usize;
                    for blk in blocks {
                        if let MdBlock::Heading { level, text } = blk {
                            count += 1;
                            let indent = (level.saturating_sub(1) as f32) * 10.0;
                            list = list.child(
                                div()
                                    .pl(px(6.0 + indent))
                                    .py(px(3.0))
                                    .text_size(px(12.0))
                                    .text_color(hex(pal.dim))
                                    .child(SharedString::from(text.plain)),
                            );
                        }
                    }
                    if count == 0 {
                        list = list.child(div().text_size(px(12.0)).text_color(hex(pal.faint)).child("No headings in this note."));
                    }
                }
            }
        }

        col.child(list).into_any_element()
    }

    fn render_note_pane(
        &self,
        note: &VaultNote,
        is_primary: bool,
        split_badge: Option<&'static str>,
        scroll: &ScrollHandle,
        pal: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let roles = pal.map_roles();
        let mut pane = div().flex_1().min_w_0().h_full().flex().flex_col().bg(hex(pal.panel));

        // Symmetrical 34px Split Pane Header (ensures exact H1 baseline alignment!)
        if let Some(badge) = split_badge {
            let strand_name = self
                .graph
                .strand(&note.strand_id)
                .map(|s| s.title.clone())
                .unwrap_or_else(|| note.kind.short_badge().into());
            pane = pane.child(
                div()
                    .w_full()
                    .h(px(34.0))
                    .px(px(14.0))
                    .bg(hex(pal.drawer))
                    .border_b_1()
                    .border_color(hex(pal.border))
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(8.0))
                            .child(
                                div()
                                    .px(px(6.0))
                                    .py(px(1.0))
                                    .rounded(px(4.0))
                                    .border_1()
                                    .border_color(hex(if is_primary { roles.mainline } else { pal.border_hi }))
                                    .text_size(px(12.0))
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(hex(if is_primary { pal.ink(roles.mainline) } else { pal.fg }))
                                    .child(badge),
                            )
                            .child(
                                div()
                                    .text_size(px(12.5))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(hex(pal.fg))
                                    .child(SharedString::from(note.title.clone())),
                            )
                            .child(
                                div()
                                    .text_size(px(12.0))
                                    .text_color(hex(pal.faint))
                                    .child(SharedString::from(format!("· {strand_name}"))),
                            ),
                    )
                    .when(!is_primary, |d| {
                        d.child(
                            div()
                                .id("close-split-b")
                                .cursor_pointer()
                                .text_size(px(14.0))
                                .text_color(hex(pal.faint))
                                .on_click(cx.listener(|this, _, _, cx| this.close_split(cx)))
                                .child("×"),
                        )
                    }),
            );
        }

        // If Live Preview Markdown Editing (`Ctrl+E`) is active on the primary pane, mount `gpui-markdown-editor`!
        if is_primary && self.edit_mode {
            let banner_txt = if note.is_writable_repo_doc {
                format!("Obsidian Live Preview Editor · {} · Ctrl+S to save · Esc to return", note.slug)
            } else {
                format!("Obsidian Live Preview Scratchpad · {} (Sift records stay read-only) · Esc to return", note.slug)
            };
            return pane
                .child(
                    div()
                        .w_full()
                        .px(px(28.0))
                        .py(px(8.0))
                        .bg(pal.tinted(roles.now, 0x16))
                        .border_b_1()
                        .border_color(hex(pal.border))
                        .text_size(px(12.0))
                        .text_color(hex(pal.ink(roles.now)))
                        .child(SharedString::from(banner_txt)),
                )
                .child(
                    div()
                        .flex_1()
                        .w_full()
                        .min_h_0()
                        .max_w(px(820.0))
                        .mx_auto()
                        .child(self.md_editor.clone()),
                )
                .into_any_element();
        }

        // Reading View (max ~740px column, 18px top pad so Rust diff sits cleanly above the fold!)
        let mut inner = div()
            .w_full()
            .max_w(px(760.0))
            .mx_auto()
            .px(px(28.0))
            .pt(px(18.0))
            .pb(px(56.0))
            .flex()
            .flex_col();

        // Clickable Obsidian path breadcrumb
        let mut bc = div().flex().items_center().gap(px(6.0)).mb(px(6.0)).text_size(px(12.0)).text_color(hex(pal.faint));
        for (i, seg) in note.breadcrumb.iter().enumerate() {
            if i > 0 {
                bc = bc.child("›");
            }
            if i == 1 {
                let sid = note.strand_id.clone();
                bc = bc.child(
                    div()
                        .id(SharedString::from(format!("bc-{}-{}", note.id, i)))
                        .cursor_pointer()
                        .text_color(hex(pal.dim))
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.focus = FocusTarget::Strand(sid.clone());
                            this.set_level(ZoomLevel::Meso, cx);
                        }))
                        .child(SharedString::from(seg.clone())),
                );
            } else {
                bc = bc.child(SharedString::from(seg.clone()));
            }
        }
        inner = inner.child(bc);

        // H1 Note Title
        inner = inner.child(
            div()
                .text_size(px(24.0))
                .font_weight(FontWeight::BOLD)
                .text_color(hex(pal.fg))
                .mb(px(6.0))
                .child(SharedString::from(note.title.clone())),
        );

        // Single-line collapsible Properties summary (never clips; expands into 2-col Obsidian grid!)
        let status_col = tone_hex(note.status_tone, pal);
        let summary_tail: String = note
            .properties
            .iter()
            .skip(1)
            .take(3)
            .map(|(_, v)| v.as_str())
            .collect::<Vec<_>>()
            .join("  ·  ");
        let extra_cnt = note.properties.len().saturating_sub(4);
        let mut props_bar = div()
            .id(SharedString::from(format!("props-{}", note.id)))
            .cursor_pointer()
            .pb(px(10.0))
            .mb(px(12.0))
            .border_b_1()
            .border_color(hex(pal.border_dim))
            .flex()
            .items_center()
            .gap(px(8.0))
            .flex_wrap()
            .text_size(px(12.0))
            .on_click(cx.listener(|this, _, _, cx| {
                this.props_expanded = !this.props_expanded;
                cx.notify();
            }))
            .child(div().text_color(hex(pal.faint)).child(if self.props_expanded { "Properties ▾" } else { "Properties ▸" }))
            .child(div().text_color(hex(pal.ink(status_col))).font_weight(FontWeight::SEMIBOLD).child(SharedString::from(note.status.clone())))
            .child(div().text_color(hex(pal.dim)).child(SharedString::from(format!("·  {summary_tail}"))));
        if extra_cnt > 0 && !self.props_expanded {
            props_bar = props_bar.child(div().text_color(hex(pal.faint)).child(SharedString::from(format!("·  +{extra_cnt}"))));
        }
        inner = inner.child(props_bar);

        if self.props_expanded {
            let mut grid = div()
                .mb(px(14.0))
                .p(px(10.0))
                .rounded(px(6.0))
                .bg(hex(roles.embed_bg))
                .border_1()
                .border_color(hex(pal.border_dim))
                .flex()
                .flex_col()
                .gap(px(4.0));
            for (k, v) in &note.properties {
                grid = grid.child(
                    div()
                        .flex()
                        .items_center()
                        .gap(px(12.0))
                        .text_size(px(12.0))
                        .child(div().w(px(120.0)).text_color(hex(pal.faint)).child(SharedString::from(k.clone())))
                        .child(div().flex_1().text_color(hex(pal.fg)).font_family(FONT_MONO).child(SharedString::from(v.clone()))),
                );
            }
            inner = inner.child(grid);
        }

        // Top Callout (with single-row Readiness + flush-right Copy merge CLI OR Compare Plan v1 ↔ v2 button!)
        if let (Some(ct), Some(cb)) = (&note.callout_title, &note.callout_body) {
            let ca = tone_hex(note.callout_tone, pal);
            let mut co = div()
                .mb(px(16.0))
                .px(px(14.0))
                .py(px(11.0))
                .rounded(px(8.0))
                .bg(pal.tinted(ca, if pal.is_light { 0x16 } else { 0x1C }))
                .border_l_2()
                .border_color(hex(ca))
                .flex()
                .flex_col()
                .gap(px(6.0))
                .child(
                    div()
                        .text_size(px(13.0))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(hex(pal.ink(ca)))
                        .child(SharedString::from(format!("◇ {ct}"))),
                )
                .child(
                    div()
                        .text_size(px(13.0))
                        .text_color(hex(pal.fg))
                        .child(SharedString::from(cb.replace("[[", "").replace("]]", "").replace("**", ""))),
                );

            if let Some(ref rd) = note.readiness {
                let merge_cli = rd.cli_command.clone();
                co = co.child(
                    div()
                        .mt(px(4.0))
                        .pt(px(8.0))
                        .border_t_1()
                        .border_color(tint(ca, 0x44))
                        .flex()
                        .items_center()
                        .justify_between()
                        .gap(px(10.0))
                        .flex_wrap()
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .gap(px(8.0))
                                .flex_wrap()
                                .text_size(px(12.0))
                                .child(div().text_color(hex(pal.dim)).child(SharedString::from(format!("Execution: {}", rd.execution))))
                                .child(div().text_color(hex(pal.ink(roles.mainline))).font_weight(FontWeight::SEMIBOLD).child(SharedString::from(format!("·  Tests: {}", rd.tests))))
                                .child(div().text_color(hex(pal.ink(roles.mainline))).child(SharedString::from(format!("·  Peer Review: {}", rd.review))))
                                .child(div().text_color(hex(pal.ink(roles.needs_you))).font_weight(FontWeight::SEMIBOLD).child(SharedString::from(format!("·  Merge: {}", rd.merge)))),
                        )
                        .child(
                            div()
                                .id("btn-copy-merge-cli")
                                .cursor_pointer()
                                .px(px(10.0))
                                .py(px(4.0))
                                .rounded(px(6.0))
                                .bg(pal.tinted(roles.needs_you, 0x26))
                                .border_1()
                                .border_color(hex(roles.needs_you))
                                .text_size(px(12.0))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(hex(pal.ink(roles.needs_you)))
                                .on_click(cx.listener(move |this, _, _, cx| {
                                    this.copy_text(merge_cli.clone(), "merge CLI", cx);
                                }))
                                .child("Copy merge CLI"),
                        ),
                );
            } else if !note.compare_sections.is_empty() {
                co = co.child(
                    div()
                        .mt(px(4.0))
                        .flex()
                        .items_center()
                        .child(
                            div()
                                .id(SharedString::from(format!("btn-cmp-{}", note.id)))
                                .cursor_pointer()
                                .px(px(11.0))
                                .py(px(5.0))
                                .rounded(px(6.0))
                                .bg(pal.tinted(roles.pivot, 0x24))
                                .border_1()
                                .border_color(hex(roles.pivot))
                                .text_size(px(12.0))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(hex(pal.ink(roles.pivot)))
                                .on_click(cx.listener(|this, _, _, cx| this.open_compare_v1_v2(cx)))
                                .child("⇄ Compare Plan v1 ↔ v2"),
                        ),
                );
            }
            inner = inner.child(co);
        }

        // Authentic Rust Code Diff Embed (sits cleanly above the fold on Waveguide-Clamp!)
        if let Some(ref dh) = note.diff_header {
            let (adds, dels) = note.diff_stats.unwrap_or((0, 0));
            let diff_txt = note.diff_lines.iter().map(|l| l.text.as_str()).collect::<Vec<_>>().join("\n");
            let mut diff_card = div()
                .mb(px(16.0))
                .border_l_2()
                .border_color(hex(roles.worktree))
                .bg(hex(roles.code_bg))
                .rounded_r(px(8.0))
                .overflow_hidden()
                .child(
                    div()
                        .px(px(12.0))
                        .py(px(7.0))
                        .bg(hex(roles.code_gutter))
                        .border_b_1()
                        .border_color(hex(pal.border_dim))
                        .flex()
                        .items_center()
                        .justify_between()
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .gap(px(8.0))
                                .font_family(FONT_MONO)
                                .text_size(px(12.0))
                                .child(div().text_color(hex(pal.fg)).font_weight(FontWeight::SEMIBOLD).child(SharedString::from(dh.clone())))
                                .child(div().text_color(hex(pal.ink(pal.green))).child(SharedString::from(format!("+{adds}"))))
                                .child(div().text_color(hex(pal.ink(pal.alert))).child(SharedString::from(format!("-{dels}")))),
                        )
                        .child(
                            div()
                                .id("btn-copy-diff")
                                .cursor_pointer()
                                .px(px(8.0))
                                .py(px(2.0))
                                .rounded(px(4.0))
                                .bg(hex(pal.btn_bg))
                                .border_1()
                                .border_color(hex(pal.border))
                                .text_size(px(12.0))
                                .text_color(hex(pal.dim))
                                .on_click(cx.listener(move |this, _, _, cx| {
                                    this.copy_text(diff_txt.clone(), "diff patch", cx);
                                }))
                                .child("Copy diff"),
                        ),
                );
            let mut old_ln = 38usize;
            let mut new_ln = 38usize;
            for line in &note.diff_lines {
                let (bg, fg, g_old, g_new) = match line.kind {
                    DiffLineKind::Add => {
                        let n = new_ln;
                        new_ln += 1;
                        (hex(roles.diff_add_bg), hex(pal.ink(pal.green)), String::new(), n.to_string())
                    }
                    DiffLineKind::Del => {
                        let o = old_ln;
                        old_ln += 1;
                        (hex(roles.diff_del_bg), hex(pal.ink(pal.alert)), o.to_string(), String::new())
                    }
                    DiffLineKind::Hunk => (hex(roles.diff_hunk_bg), hex(pal.ink(roles.consult)), String::new(), String::new()),
                    DiffLineKind::Context => {
                        if line.text.starts_with("---") || line.text.starts_with("+++") {
                            (hex(roles.code_bg), hex(pal.faint), String::new(), String::new())
                        } else {
                            let (o, n) = (old_ln, new_ln);
                            old_ln += 1;
                            new_ln += 1;
                            (hex(roles.code_bg), hex(pal.fg), o.to_string(), n.to_string())
                        }
                    }
                };
                diff_card = diff_card.child(
                    div()
                        .w_full()
                        .bg(bg)
                        .px(px(8.0))
                        .py(px(1.5))
                        .flex()
                        .items_center()
                        .font_family(FONT_MONO)
                        .text_size(px(12.0))
                        .child(div().w(px(28.0)).text_color(hex(pal.faint)).child(SharedString::from(g_old)))
                        .child(div().w(px(28.0)).text_color(hex(pal.faint)).child(SharedString::from(g_new)))
                        .child(div().flex_1().min_w_0().text_color(fg).child(SharedString::from(line.text.clone()))),
                );
            }
            inner = inner.child(diff_card);
        }

        // Visual p99 Callback Latency Evidence Bar (Plan Rev 2 ADR / Blind Review)
        if let Some(ref lb) = note.latency_bar {
            let max_ms = (lb.fail_ms * 1.18).max(2.0);
            let pass_pct = (lb.pass_ms / max_ms * 100.0).clamp(10.0, 92.0);
            let ceil_pct = (lb.ceiling_ms / max_ms * 100.0).clamp(15.0, 92.0);
            let fail_pct = (lb.fail_ms / max_ms * 100.0).clamp(20.0, 96.0);
            let mut lcard = div()
                .mb(px(16.0))
                .p(px(14.0))
                .border_l_2()
                .border_color(hex(roles.pivot))
                .bg(hex(roles.embed_bg))
                .rounded_r(px(8.0))
                .flex()
                .flex_col()
                .gap(px(10.0));
            let mut hdr = div().flex().items_center().justify_between().child(
                div().text_size(px(12.5)).font_weight(FontWeight::SEMIBOLD).text_color(hex(pal.fg)).child(SharedString::from(lb.title.clone())),
            );
            if let Some(ref ln) = lb.link_note_id {
                let target = ln.clone();
                hdr = hdr.child(
                    div()
                        .id("lb-link")
                        .cursor_pointer()
                        .text_size(px(12.0))
                        .text_color(hex(pal.ink(roles.consult)))
                        .on_click(cx.listener(move |this, _, _, cx| this.open_note(&target, false, cx)))
                        .child("Open source ↗"),
                );
            }
            lcard = lcard
                .child(hdr)
                .child(
                    div()
                        .w_full()
                        .h(px(36.0))
                        .relative()
                        .child(
                            div()
                                .absolute()
                                .left(px(0.0))
                                .right(px(0.0))
                                .top(px(14.0))
                                .h(px(8.0))
                                .rounded(px(4.0))
                                .bg(hex(pal.well)),
                        )
                        .child(
                            div()
                                .absolute()
                                .left(px(0.0))
                                .w(gpui::relative(pass_pct / 100.0))
                                .top(px(14.0))
                                .h(px(8.0))
                                .rounded(px(4.0))
                                .bg(hex(pal.green)),
                        )
                        .child(
                            div()
                                .absolute()
                                .left(gpui::relative(ceil_pct / 100.0))
                                .top(px(6.0))
                                .w(px(2.0))
                                .h(px(24.0))
                                .bg(hex(roles.pivot)),
                        )
                        .child(
                            div()
                                .absolute()
                                .left(gpui::relative(fail_pct / 100.0))
                                .top(px(8.0))
                                .w(px(3.0))
                                .h(px(20.0))
                                .bg(hex(pal.alert)),
                        ),
                )
                .child(
                    div()
                        .flex()
                        .items_center()
                        .justify_between()
                        .text_size(px(12.0))
                        .child(div().text_color(hex(pal.ink(pal.green))).font_weight(FontWeight::SEMIBOLD).child(SharedString::from(lb.pass_label.clone())))
                        .child(div().text_color(hex(pal.ink(roles.pivot))).child(SharedString::from(format!("ceiling {:.2} ms", lb.ceiling_ms))))
                        .child(div().text_color(hex(pal.ink(pal.alert))).font_weight(FontWeight::SEMIBOLD).child(SharedString::from(lb.fail_label.clone()))),
                )
                .child(div().text_size(px(12.0)).text_color(hex(pal.dim)).child(SharedString::from(lb.caption.clone())));
            inner = inner.child(lcard);
        }

        // Pure-Rust LaTeX Math Embed via our bundled `mitex + typst-svg` renderer!
        if let (Some(mt), Some(expr)) = (&note.math_title, &note.math_expr) {
            let tex_copy = expr.clone();
            let mut mcard = div()
                .mb(px(16.0))
                .p(px(14.0))
                .border_l_2()
                .border_color(hex(roles.mainline))
                .bg(hex(roles.embed_bg))
                .rounded_r(px(8.0))
                .flex()
                .flex_col()
                .gap(px(10.0))
                .child(
                    div()
                        .flex()
                        .items_center()
                        .justify_between()
                        .child(div().text_size(px(12.5)).font_weight(FontWeight::SEMIBOLD).text_color(hex(pal.fg)).child(SharedString::from(format!("Σ  {mt}"))))
                        .child(
                            div()
                                .id("btn-copy-tex")
                                .cursor_pointer()
                                .px(px(8.0))
                                .py(px(2.0))
                                .rounded(px(4.0))
                                .bg(hex(pal.btn_bg))
                                .border_1()
                                .border_color(hex(pal.border))
                                .text_size(px(12.0))
                                .text_color(hex(pal.dim))
                                .on_click(cx.listener(move |this, _, _, cx| {
                                    this.copy_text(tex_copy.clone(), "TeX", cx);
                                }))
                                .child("Copy TeX"),
                        ),
                );
            if let Some(rendered) = render_latex_svg(expr, true, 15.0) {
                mcard = mcard.child(
                    div()
                        .w_full()
                        .py(px(6.0))
                        .flex()
                        .justify_center()
                        .child(
                            svg()
                                .data(rendered.svg_bytes.as_slice())
                                .w(px(rendered.width_px))
                                .h(px(rendered.height_px))
                                .text_color(hex(pal.fg)),
                        ),
                );
            } else {
                mcard = mcard.child(div().font_family(FONT_MONO).text_size(px(13.0)).text_color(hex(pal.fg)).child(SharedString::from(expr.clone())));
            }
            if let Some(ref cap) = note.math_caption {
                mcard = mcard.child(div().text_size(px(12.0)).text_color(hex(pal.faint)).child(SharedString::from(cap.clone())));
            }
            inner = inner.child(mcard);
        }

        // Structured Independent Agent Voices (Reviews & Consults)
        if !note.voices.is_empty() {
            let mut vcol = div().mb(px(16.0)).flex().flex_col().gap(px(8.0)).child(
                div().text_size(px(15.0)).font_weight(FontWeight::BOLD).text_color(hex(pal.fg)).child("Independent Agent Voices"),
            );
            for v in &note.voices {
                let st_col = tone_hex(v.stamp_tone, pal);
                vcol = vcol.child(
                    div()
                        .p(px(11.0))
                        .rounded(px(8.0))
                        .bg(hex(roles.embed_bg))
                        .border_1()
                        .border_color(hex(pal.border_dim))
                        .flex()
                        .flex_col()
                        .gap(px(5.0))
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .justify_between()
                                .child(
                                    div()
                                        .flex()
                                        .items_center()
                                        .gap(px(7.0))
                                        .child(
                                            div()
                                                .px(px(6.0))
                                                .py(px(1.0))
                                                .rounded(px(4.0))
                                                .border_1()
                                                .border_color(hex(pal.border_hi))
                                                .text_size(px(11.5))
                                                .font_weight(FontWeight::BOLD)
                                                .text_color(hex(pal.fg))
                                                .child(SharedString::from(v.actor.short_label("Ag"))),
                                        )
                                        .child(div().text_size(px(12.5)).font_weight(FontWeight::SEMIBOLD).text_color(hex(pal.fg)).child(SharedString::from(v.role_label.clone()))),
                                )
                                .child(
                                    div()
                                        .flex()
                                        .items_center()
                                        .gap(px(6.0))
                                        .when_some(v.evidence_chip.clone(), |d, chip| {
                                            d.child(
                                                div()
                                                    .px(px(6.0))
                                                    .py(px(1.0))
                                                    .rounded(px(4.0))
                                                    .bg(hex(pal.btn_bg))
                                                    .font_family(FONT_MONO)
                                                    .text_size(px(11.0))
                                                    .text_color(hex(pal.dim))
                                                    .child(SharedString::from(chip)),
                                            )
                                        })
                                        .child(
                                            div()
                                                .px(px(7.0))
                                                .py(px(1.0))
                                                .rounded(px(4.0))
                                                .bg(pal.tinted(st_col, 0x22))
                                                .text_size(px(11.5))
                                                .font_weight(FontWeight::BOLD)
                                                .text_color(hex(pal.ink(st_col)))
                                                .child(SharedString::from(v.stamp.clone())),
                                        ),
                                ),
                        )
                        .child(div().text_size(px(13.0)).text_color(hex(pal.dim)).child(SharedString::from(v.summary.clone()))),
                );
            }
            inner = inner.child(vcol);
        }

        // Parsed Obsidian Markdown body
        let blocks = parse_markdown(&note.markdown);
        inner = inner.child(self.render_md_blocks(&blocks, pal, cx));

        // Collapsible In-Document Backlinks footer (authentic Obsidian!)
        let bls = self.graph.backlinks_for(&note.id);
        if !bls.is_empty() {
            let mut bl_box = div()
                .mt(px(22.0))
                .pt(px(12.0))
                .border_t_1()
                .border_color(hex(pal.border_dim))
                .flex()
                .flex_col()
                .gap(px(6.0))
                .child(
                    div()
                        .id(SharedString::from(format!("indoc-bl-{}", note.id)))
                        .cursor_pointer()
                        .text_size(px(12.5))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(hex(pal.dim))
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.in_doc_backlinks_open = !this.in_doc_backlinks_open;
                            cx.notify();
                        }))
                        .child(SharedString::from(format!(
                            "{} Backlinks in document ({})",
                            if self.in_doc_backlinks_open { "▾" } else { "▸" },
                            bls.len()
                        ))),
                );
            if self.in_doc_backlinks_open {
                for b in bls {
                    let src = b.source_note_id.clone();
                    bl_box = bl_box.child(
                        div()
                            .id(SharedString::from(format!("indoc-item-{}-{}", note.id, b.source_note_id)))
                            .cursor_pointer()
                            .pl(px(12.0))
                            .py(px(4.0))
                            .flex()
                            .flex_col()
                            .on_click(cx.listener(move |this, _, _, cx| this.open_note(&src, false, cx)))
                            .child(div().text_size(px(12.5)).text_color(hex(pal.ink(roles.consult))).child(SharedString::from(b.source_title.clone())))
                            .child(div().text_size(px(12.0)).text_color(hex(pal.faint)).child(SharedString::from(b.snippet.clone()))),
                    );
                }
            }
            inner = inner.child(bl_box);
        }

        pane.child(
            div()
                .id(SharedString::from(format!("note-scroll-{}-{}", note.id, is_primary)))
                .flex_1()
                .w_full()
                .min_h_0()
                .overflow_y_scroll()
                .track_scroll(scroll)
                .child(inner),
        )
        .into_any_element()
    }

    fn render_compare_split(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let roles = pal.map_roles();
        let sections = self
            .graph
            .note("Plan-Rev-2-ADR")
            .map(|n| n.compare_sections.clone())
            .unwrap_or_default();

        let render_side = |is_v2: bool, cx: &mut Context<Self>| {
            let mut pane = div().flex_1().min_w_0().h_full().flex().flex_col().bg(hex(pal.panel));
            pane = pane.child(
                div()
                    .w_full()
                    .h(px(34.0))
                    .px(px(14.0))
                    .bg(hex(pal.drawer))
                    .border_b_1()
                    .border_color(hex(pal.border))
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(8.0))
                            .child(
                                div()
                                    .px(px(6.0))
                                    .py(px(1.0))
                                    .rounded(px(4.0))
                                    .border_1()
                                    .border_color(hex(if is_v2 { pal.border_hi } else { roles.mainline }))
                                    .text_size(px(12.0))
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(hex(pal.fg))
                                    .child(if is_v2 { "B" } else { "A" }),
                            )
                            .child(
                                div()
                                    .text_size(px(12.5))
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(hex(pal.fg))
                                    .child(if is_v2 {
                                        "V3-Master-Roadmap @ v2 (e559fdd)"
                                    } else {
                                        "V3-Master-Roadmap @ v1 (8d99b3c)"
                                    }),
                            )
                            .child(
                                div()
                                    .text_size(px(12.0))
                                    .text_color(hex(pal.faint))
                                    .child(if is_v2 { "· plan of record" } else { "· superseded" }),
                            ),
                    )
                    .child(if is_v2 {
                        div()
                            .id("cmp-close")
                            .cursor_pointer()
                            .text_size(px(14.0))
                            .text_color(hex(pal.faint))
                            .on_click(cx.listener(|this, _, _, cx| this.close_split(cx)))
                            .child("×")
                            .into_any_element()
                    } else {
                        div()
                            .px(px(8.0))
                            .py(px(2.0))
                            .rounded(px(4.0))
                            .border_1()
                            .border_color(hex(roles.mainline))
                            .text_size(px(11.5))
                            .text_color(hex(pal.ink(roles.mainline)))
                            .child("Synced")
                            .into_any_element()
                    }),
            );

            let mut col = div().p(px(20.0)).flex().flex_col().gap(px(10.0));
            col = col.child(
                div()
                    .text_size(px(20.0))
                    .font_weight(FontWeight::BOLD)
                    .text_color(hex(pal.fg))
                    .child(if is_v2 {
                        "V3-Master-Roadmap @ v2 (e559fdd)"
                    } else {
                        "V3-Master-Roadmap @ v1 (8d99b3c)"
                    }),
            );
            for (idx, sec) in sections.iter().enumerate() {
                let accent = if is_v2 { pal.green } else { pal.alert };
                let lines = if is_v2 { &sec.v2_lines } else { &sec.v1_lines };
                let mut card = div()
                    .p(px(12.0))
                    .border_l_2()
                    .border_color(hex(accent))
                    .bg(pal.tinted(accent, if pal.is_light { 0x10 } else { 0x16 }))
                    .rounded_r(px(7.0))
                    .flex()
                    .flex_col()
                    .gap(px(5.0))
                    .child(
                        div()
                            .text_size(px(16.0))
                            .font_weight(FontWeight::BOLD)
                            .text_color(hex(pal.fg))
                            .child(SharedString::from(sec.heading.clone())),
                    );
                let mut badge_row = div().flex().items_center().gap(px(8.0)).flex_wrap().child(
                    div()
                        .text_size(px(11.5))
                        .font_weight(FontWeight::BOLD)
                        .text_color(hex(pal.ink(accent)))
                        .child(SharedString::from(if is_v2 { sec.v2_badge.clone() } else { sec.v1_badge.clone() })),
                );
                if is_v2 {
                    let rn = sec.rationale_note_id.clone();
                    badge_row = badge_row.child(
                        div()
                            .id(SharedString::from(format!("cmp-why-{idx}")))
                            .cursor_pointer()
                            .px(px(8.0))
                            .py(px(1.5))
                            .rounded(px(10.0))
                            .bg(pal.tinted(roles.consult, 0x22))
                            .border_1()
                            .border_color(hex(roles.consult))
                            .text_size(px(11.5))
                            .text_color(hex(pal.ink(roles.consult)))
                            .on_click(cx.listener(move |this, _, _, cx| this.open_note(&rn, false, cx)))
                            .child(SharedString::from(sec.rationale_label.clone())),
                    );
                }
                card = card.child(badge_row);
                for l in lines {
                    card = card.child(
                        div()
                            .text_size(px(13.0))
                            .text_color(hex(pal.fg))
                            .child(SharedString::from(l.replace('`', "").replace("~~", ""))),
                    );
                }
                col = col.child(card);
            }
            col = col.child(
                div()
                    .id(SharedString::from(format!("cmp-unch-{is_v2}")))
                    .cursor_pointer()
                    .mx_auto()
                    .px(px(12.0))
                    .py(px(4.0))
                    .rounded(px(12.0))
                    .bg(hex(pal.btn_bg))
                    .border_1()
                    .border_color(hex(pal.border))
                    .text_size(px(12.0))
                    .text_color(hex(pal.dim))
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.compare_show_unchanged = !this.compare_show_unchanged;
                        cx.notify();
                    }))
                    .child(if self.compare_show_unchanged {
                        "Hide unchanged sections"
                    } else {
                        "2 unchanged sections · Show"
                    }),
            );
            if self.compare_show_unchanged {
                col = col.child(
                    div()
                        .p(px(10.0))
                        .rounded(px(6.0))
                        .bg(hex(roles.embed_bg))
                        .text_size(px(12.0))
                        .text_color(hex(pal.faint))
                        .child("Unchanged in v1 & v2: Audio Thread Invariants (zero heap allocations, lock-free ring buffer) · Preset Schema v3 Compatibility."),
                );
            }
            pane.child(
                div()
                    .id(SharedString::from(format!("cmp-scroll-{is_v2}")))
                    .flex_1()
                    .min_h_0()
                    .overflow_y_scroll()
                    .child(col),
            )
        };

        div()
            .flex_1()
            .min_w_0()
            .h_full()
            .child(
                h_resizable("compare-split-group")
                    .child(resizable_panel().child(render_side(false, cx)))
                    .child(resizable_panel().child(render_side(true, cx))),
            )
            .into_any_element()
    }

    fn render_backlinks_rail(
        &self,
        note: &VaultNote,
        is_drawer: bool,
        pal: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let roles = pal.map_roles();
        let bls = self.graph.backlinks_for(&note.id);
        let neighbors = self.graph.star_neighbors(&note.id);
        let outgoing = self.graph.outgoing_for(&note.id);

        let mut rail = div()
            .w(px(274.0))
            .h_full()
            .flex_none()
            .bg(hex(pal.drawer))
            .border_l_1()
            .border_color(hex(pal.border))
            .flex()
            .flex_col();

        // Header (shows Pane A | B switcher when open as drawer in Split Mode!)
        let mut hdr = div()
            .h(px(36.0))
            .px(px(12.0))
            .border_b_1()
            .border_color(hex(pal.border))
            .flex()
            .items_center()
            .justify_between()
            .child(
                div()
                    .text_size(px(12.0))
                    .font_weight(FontWeight::BOLD)
                    .text_color(hex(pal.dim))
                    .child(SharedString::from(if is_drawer {
                        format!(
                            "BACKLINKS · PANE {} · {}",
                            if self.split_backlinks_pane == SplitBacklinksPane::PaneA { "A" } else { "B" },
                            bls.len()
                        )
                    } else {
                        format!("BACKLINKS · {}", bls.len())
                    })),
            );
        if is_drawer {
            hdr = hdr.child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(4.0))
                    .child(
                        div()
                            .id("bl-pane-a")
                            .cursor_pointer()
                            .px(px(6.0))
                            .py(px(1.0))
                            .rounded(px(4.0))
                            .bg(if self.split_backlinks_pane == SplitBacklinksPane::PaneA {
                                pal.tinted(roles.now, 0x24)
                            } else {
                                hex(pal.btn_bg)
                            })
                            .text_size(px(11.5))
                            .text_color(hex(pal.fg))
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.split_backlinks_pane = SplitBacklinksPane::PaneA;
                                cx.notify();
                            }))
                            .child("A"),
                    )
                    .child(
                        div()
                            .id("bl-pane-b")
                            .cursor_pointer()
                            .px(px(6.0))
                            .py(px(1.0))
                            .rounded(px(4.0))
                            .bg(if self.split_backlinks_pane == SplitBacklinksPane::PaneB {
                                pal.tinted(roles.now, 0x24)
                            } else {
                                hex(pal.btn_bg)
                            })
                            .text_size(px(11.5))
                            .text_color(hex(pal.fg))
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.split_backlinks_pane = SplitBacklinksPane::PaneB;
                                cx.notify();
                            }))
                            .child("B"),
                    )
                    .child(
                        div()
                            .id("bl-drawer-close")
                            .cursor_pointer()
                            .pl(px(4.0))
                            .text_size(px(14.0))
                            .text_color(hex(pal.faint))
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.split_backlinks_open = false;
                                cx.notify();
                            }))
                            .child("×"),
                    ),
            );
        }
        rail = rail.child(hdr);

        let mut scroll = div()
            .id("bl-scroll")
            .flex_1()
            .min_h_0()
            .overflow_y_scroll()
            .p(px(12.0))
            .flex()
            .flex_col()
            .gap(px(12.0));

        // 1-hop GPU Local Star Graph (zero redundant legend below!)
        if !neighbors.is_empty() {
            let star_el = render_star_graph_canvas(
                note.short_graph_label.clone(),
                neighbors.clone(),
                *pal,
                self.hovered_star_neighbor.clone(),
                self.hovered_bl_relation,
                self.star_hits.clone(),
            );
            scroll = scroll.child(
                div()
                    .flex_none()
                    .rounded(px(8.0))
                    .overflow_hidden()
                    .border_1()
                    .border_color(hex(pal.border_dim))
                    .flex()
                    .flex_col()
                    .child(
                        div()
                            .px(px(10.0))
                            .py(px(5.0))
                            .bg(hex(pal.panel))
                            .border_b_1()
                            .border_color(hex(pal.border_dim))
                            .flex()
                            .items_center()
                            .justify_between()
                            .text_size(px(11.5))
                            .text_color(hex(pal.faint))
                            .child("Local graph · 1 hop")
                            .child(SharedString::from(format!("{} linked", neighbors.len()))),
                    )
                    .child(
                        div()
                            .id("star-graph-host")
                            .w_full()
                            .h(px(144.0))
                            .flex_none()
                            .cursor_pointer()
                            .on_mouse_move(cx.listener(|this, ev: &MouseMoveEvent, _, cx| {
                                let px_x = f32::from(ev.position.x);
                                let px_y = f32::from(ev.position.y);
                                let hit = this.star_hits.borrow().iter().find(|t| {
                                    let dx = px_x - f32::from(t.center.x);
                                    let dy = px_y - f32::from(t.center.y);
                                    (dx * dx + dy * dy).sqrt() <= t.radius + 6.0
                                }).cloned();
                                let new_nb = hit.as_ref().map(|h| h.note_id.clone());
                                if new_nb != this.hovered_star_neighbor {
                                    this.hovered_star_neighbor = new_nb;
                                    this.strip_hover_station = hit.map(|h| h.station_id);
                                    cx.notify();
                                }
                            }))
                            .on_mouse_down(MouseButton::Left, cx.listener(|this, ev: &gpui::MouseDownEvent, _, cx| {
                                let px_x = f32::from(ev.position.x);
                                let px_y = f32::from(ev.position.y);
                                let hit = this.star_hits.borrow().iter().find(|t| {
                                    let dx = px_x - f32::from(t.center.x);
                                    let dy = px_y - f32::from(t.center.y);
                                    (dx * dx + dy * dy).sqrt() <= t.radius + 6.0
                                }).cloned();
                                if let Some(h) = hit {
                                    this.open_note(&h.note_id, false, cx);
                                }
                            }))
                            .child(star_el),
                    ),
            );
        }

        // Grouped causal Backlinks (hovering group header highlights matching Star Graph edges!)
        let mut grouped: BTreeMap<u8, (BacklinkRelation, Vec<&BacklinkEntry>)> = BTreeMap::new();
        for b in bls {
            grouped
                .entry(b.relation.sort_order())
                .or_insert_with(|| (b.relation, Vec::new()))
                .1
                .push(b);
        }
        for (_, (rel, items)) in grouped {
            let mut gbox = div().flex_none().flex().flex_col().gap(px(6.0)).child(
                div()
                    .id(SharedString::from(format!("bl-grp-{:?}", rel)))
                    .flex()
                    .items_center()
                    .justify_between()
                    .text_size(px(12.0))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(hex(pal.fg))
                    .on_hover(cx.listener(move |this, hovering: &bool, _, cx| {
                        this.hovered_bl_relation = if *hovering { Some(rel) } else { None };
                        cx.notify();
                    }))
                    .child(rel.label())
                    .child(div().text_color(hex(pal.faint)).child(SharedString::from(format!("{}", items.len())))),
            );
            for b in items {
                let src = b.source_note_id.clone();
                let st_id = b.target_station_id.clone();
                gbox = gbox.child(
                    div()
                        .id(SharedString::from(format!("bl-i-{}-{}", rel.sort_order(), b.source_note_id)))
                        .cursor_pointer()
                        .py(px(3.0))
                        .flex()
                        .flex_col()
                        .gap(px(2.0))
                        .on_hover(cx.listener(move |this, hovering: &bool, _, cx| {
                            this.strip_hover_station = if *hovering { Some(st_id.clone()) } else { None };
                            cx.notify();
                        }))
                        .on_click(cx.listener(move |this, ev: &gpui::ClickEvent, _, cx| {
                            let split = ev.modifiers().control || ev.modifiers().platform;
                            this.open_note(&src, split, cx);
                        }))
                        .child(
                            div()
                                .text_size(px(12.5))
                                .font_weight(FontWeight::MEDIUM)
                                .text_color(hex(pal.ink(roles.consult)))
                                .child(SharedString::from(b.source_title.clone())),
                        )
                        .child(
                            div()
                                .text_size(px(12.0))
                                .text_color(hex(pal.faint))
                                .child(SharedString::from(b.snippet.clone())),
                        ),
                );
            }
            scroll = scroll.child(gbox);
        }

        // 1-Line Clipped Outgoing Links
        if !outgoing.is_empty() {
            let mut obox = div()
                .flex_none()
                .pt(px(8.0))
                .border_t_1()
                .border_color(hex(pal.border_dim))
                .flex()
                .flex_col()
                .gap(px(5.0))
                .child(
                    div()
                        .text_size(px(11.5))
                        .font_weight(FontWeight::BOLD)
                        .text_color(hex(pal.faint))
                        .child(SharedString::from(format!("OUTGOING LINKS · {}", outgoing.len()))),
                );
            for out in outgoing {
                let oid = out.id.clone();
                let st_id = out.station_id.clone();
                obox = obox.child(
                    div()
                        .id(SharedString::from(format!("og-{}", out.id)))
                        .cursor_pointer()
                        .flex()
                        .items_center()
                        .justify_between()
                        .gap(px(6.0))
                        .text_size(px(12.0))
                        .on_hover(cx.listener(move |this, hovering: &bool, _, cx| {
                            this.strip_hover_station = if *hovering { Some(st_id.clone()) } else { None };
                            cx.notify();
                        }))
                        .on_click(cx.listener(move |this, ev: &gpui::ClickEvent, _, cx| {
                            let split = ev.modifiers().control || ev.modifiers().platform;
                            this.open_note(&oid, split, cx);
                        }))
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .overflow_hidden()
                                .whitespace_nowrap()
                                .text_color(hex(pal.ink(roles.consult)))
                                .child(SharedString::from(out.title.clone())),
                        )
                        .child(
                            div()
                                .flex_none()
                                .text_color(hex(pal.faint))
                                .child(out.kind.short_badge()),
                        ),
                );
            }
            scroll = scroll.child(obox);
        }

        rail.child(scroll).into_any_element()
    }

    fn render_md_blocks(&self, blocks: &[MdBlock], pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let roles = pal.map_roles();
        let mut col = div().flex().flex_col().gap(px(8.0));

        for (bi, blk) in blocks.iter().enumerate() {
            match blk {
                MdBlock::Frontmatter(_) => {}
                MdBlock::Heading { level, text } => {
                    let sz = match level {
                        1 => 20.0,
                        2 => 16.5,
                        3 => 14.5,
                        _ => 13.5,
                    };
                    col = col.child(
                        div()
                            .mt(px(if *level <= 2 { 12.0 } else { 6.0 }))
                            .text_size(px(sz))
                            .font_weight(FontWeight::BOLD)
                            .text_color(hex(pal.fg))
                            .child(self.render_rich_text(bi, text, pal, false, cx)),
                    );
                }
                MdBlock::Paragraph(rt) => {
                    col = col.child(
                        div()
                            .text_size(px(13.5))
                            .text_color(hex(pal.fg))
                            .child(self.render_rich_text(bi, rt, pal, false, cx)),
                    );
                }
                MdBlock::ListItem(item) => {
                    let indent = (item.indent as f32) * 16.0;
                    // Non-strikethrough teal checkboxes (keeps math like |Loss| <= 1 crystal-clear!)
                    let is_checked = item.checked == Some(true);
                    let marker_el: AnyElement = match item.checked {
                        Some(true) => div()
                            .w(px(15.0))
                            .h(px(15.0))
                            .mt(px(2.0))
                            .rounded(px(3.5))
                            .bg(hex(roles.mainline))
                            .text_color(hex(pal.on_accent))
                            .text_size(px(11.0))
                            .font_weight(FontWeight::BOLD)
                            .flex()
                            .items_center()
                            .justify_center()
                            .flex_none()
                            .child("✓")
                            .into_any_element(),
                        Some(false) => div()
                            .w(px(15.0))
                            .h(px(15.0))
                            .mt(px(2.0))
                            .rounded(px(3.5))
                            .border_1()
                            .border_color(hex(pal.border_hi))
                            .flex_none()
                            .into_any_element(),
                        None => div()
                            .w(px(14.0))
                            .text_size(px(13.0))
                            .text_color(hex(pal.faint))
                            .flex_none()
                            .child(SharedString::from(item.marker.clone()))
                            .into_any_element(),
                    };
                    col = col.child(
                        div()
                            .pl(px(indent))
                            .flex()
                            .items_start()
                            .gap(px(8.0))
                            .text_size(px(13.5))
                            .text_color(hex(if is_checked { pal.dim } else { pal.fg }))
                            .child(marker_el)
                            .child(div().flex_1().min_w_0().child(self.render_rich_text(bi, &item.text, pal, is_checked, cx))),
                    );
                }
                MdBlock::CodeBlock { lang, code } => {
                    col = col.child(
                        div()
                            .p(px(10.0))
                            .rounded(px(6.0))
                            .bg(hex(roles.code_bg))
                            .border_1()
                            .border_color(hex(pal.border_dim))
                            .font_family(FONT_MONO)
                            .text_size(px(12.0))
                            .text_color(hex(pal.fg))
                            .flex()
                            .flex_col()
                            .gap(px(4.0))
                            .when(!lang.is_empty(), |d| {
                                d.child(div().text_size(px(11.0)).text_color(hex(pal.faint)).child(SharedString::from(lang.clone())))
                            })
                            .child(SharedString::from(code.clone())),
                    );
                }
                MdBlock::MathBlock { expr } => {
                    if let Some(rendered) = render_latex_svg(expr, true, 14.5) {
                        col = col.child(
                            div()
                                .py(px(6.0))
                                .flex()
                                .justify_center()
                                .child(
                                    svg()
                                        .data(rendered.svg_bytes.as_slice())
                                        .w(px(rendered.width_px))
                                        .h(px(rendered.height_px))
                                        .text_color(hex(pal.fg)),
                                ),
                        );
                    }
                }
                MdBlock::Callout { kind, title, blocks: inner_blocks } => {
                    let accent = match kind {
                        CalloutKind::Warning => pal.amber,
                        CalloutKind::Caution => pal.alert,
                        CalloutKind::Tip => pal.green,
                        CalloutKind::Important => pal.violet,
                        _ => pal.cyan,
                    };
                    col = col.child(
                        div()
                            .px(px(12.0))
                            .py(px(9.0))
                            .border_l_2()
                            .border_color(hex(accent))
                            .bg(pal.tinted(accent, 0x16))
                            .rounded_r(px(6.0))
                            .flex()
                            .flex_col()
                            .gap(px(5.0))
                            .child(div().text_size(px(12.5)).font_weight(FontWeight::SEMIBOLD).text_color(hex(pal.ink(accent))).child(SharedString::from(title.clone())))
                            .child(self.render_md_blocks(inner_blocks, pal, cx)),
                    );
                }
                MdBlock::Embed { target, anchor, alias } => {
                    let t_clone = target.clone();
                    let title = alias.clone().unwrap_or_else(|| {
                        if let Some(a) = anchor { format!("{target} › {a}") } else { target.clone() }
                    });
                    col = col.child(
                        div()
                            .id(SharedString::from(format!("emb-{bi}")))
                            .cursor_pointer()
                            .px(px(12.0))
                            .py(px(8.0))
                            .border_l_2()
                            .border_color(hex(roles.mainline))
                            .bg(hex(roles.embed_bg))
                            .rounded_r(px(6.0))
                            .flex()
                            .items_center()
                            .justify_between()
                            .text_size(px(12.5))
                            .on_click(cx.listener(move |this, _, _, cx| this.open_note(&t_clone, false, cx)))
                            .child(div().text_color(hex(pal.fg)).font_weight(FontWeight::MEDIUM).child(SharedString::from(title)))
                            .child(div().text_color(hex(pal.ink(roles.consult))).child("Open transclusion ↗")),
                    );
                }
                MdBlock::Table { alignments, headers, rows } => {
                    let mut tbl = div()
                        .w_full()
                        .rounded(px(6.0))
                        .border_1()
                        .border_color(hex(pal.border_dim))
                        .overflow_hidden()
                        .flex()
                        .flex_col();
                    let mut hrow = div().w_full().bg(hex(roles.code_gutter)).flex().border_b_1().border_color(hex(pal.border_dim));
                    for (ci, h) in headers.iter().enumerate() {
                        let mut cell = div().flex_1().px(px(10.0)).py(px(6.0)).text_size(px(12.0)).font_weight(FontWeight::SEMIBOLD).text_color(hex(pal.fg));
                        if matches!(alignments.get(ci), Some(TableAlign::Center)) {
                            cell = cell.flex().justify_center();
                        }
                        hrow = hrow.child(cell.child(SharedString::from(h.plain.clone())));
                    }
                    tbl = tbl.child(hrow);
                    for r in rows {
                        let mut drow = div().w_full().flex().border_b_1().border_color(hex(pal.border_dim));
                        for (ci, c) in r.iter().enumerate() {
                            let mut cell = div().flex_1().px(px(10.0)).py(px(6.0)).text_size(px(12.0)).text_color(hex(pal.dim));
                            if matches!(alignments.get(ci), Some(TableAlign::Center)) {
                                cell = cell.flex().justify_center();
                            }
                            drow = drow.child(cell.child(SharedString::from(c.plain.clone())));
                        }
                        tbl = tbl.child(drow);
                    }
                    col = col.child(tbl);
                }
                MdBlock::Rule => {
                    col = col.child(div().w_full().h(px(1.0)).bg(hex(pal.border_dim)).my(px(4.0)));
                }
            }
        }
        col.into_any_element()
    }

    fn render_rich_text(
        &self,
        block_idx: usize,
        rt: &RichText,
        pal: &ThemePalette,
        muted: bool,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let roles = pal.map_roles();
        let mut highlights = Vec::new();
        let mut click_ranges = Vec::new();
        let mut click_targets: Vec<LinkTarget> = Vec::new();

        for run in &rt.runs {
            let mut hs = HighlightStyle::default();
            if run.style.bold {
                hs.font_weight = Some(FontWeight::BOLD);
            }
            if run.style.italic {
                hs.font_style = Some(FontStyle::Italic);
            }
            if run.style.code {
                hs.background_color = Some(hex(pal.btn_bg).into());
                hs.color = Some(hex(pal.fg).into());
            }
            if run.style.highlight {
                hs.background_color = Some(hex(roles.highlight_bg).into());
                hs.color = Some(hex(roles.highlight_fg).into());
            }
            if let Some(ref target) = run.style.link {
                let is_ghost = match target {
                    LinkTarget::Doc(raw) => self
                        .graph
                        .resolve_note_id(raw)
                        .and_then(|id| self.graph.note(&id))
                        .map(|n| n.is_ghost)
                        .unwrap_or(true),
                    LinkTarget::External(_) => false,
                };
                hs.color = Some(hex(if is_ghost { pal.faint } else { pal.ink(roles.consult) }).into());
                hs.underline = Some(gpui::UnderlineStyle {
                    thickness: px(1.0),
                    color: Some(hex(if is_ghost { pal.faint } else { pal.ink(roles.consult) }).into()),
                    wavy: is_ghost,
                });
                click_ranges.push(run.range.clone());
                click_targets.push(target.clone());
            } else if muted && !run.style.highlight {
                hs.color = Some(hex(pal.dim).into());
            }
            highlights.push((run.range.clone(), hs));
        }

        let styled = StyledText::new(SharedString::from(rt.plain.clone())).with_highlights(highlights);
        if click_ranges.is_empty() {
            return styled.into_any_element();
        }
        let view = cx.entity().downgrade();
        InteractiveText::new(SharedString::from(format!("rt-{block_idx}")), styled)
            .on_click(click_ranges, move |hit_idx, _window, cx| {
                if let Some(target) = click_targets.get(hit_idx) {
                    if let LinkTarget::Doc(raw) = target {
                        let raw_s = raw.clone();
                        let _ = view.update(cx, |this, cx| this.open_note(&raw_s, false, cx));
                    }
                }
            })
            .into_any_element()
    }

    fn render_switcher_modal(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let roles = pal.map_roles();
        let items = self.switcher_items();
        let mut list = div().max_h(px(360.0)).flex().flex_col().py(px(6.0));
        let mut last_group: Option<&str> = None;

        for (idx, item) in items.iter().enumerate() {
            if last_group != Some(item.group) {
                last_group = Some(item.group);
                list = list.child(
                    div()
                        .px(px(14.0))
                        .pt(px(8.0))
                        .pb(px(4.0))
                        .text_size(px(11.5))
                        .font_weight(FontWeight::BOLD)
                        .text_color(hex(pal.faint))
                        .child(item.group),
                );
            }
            let selected = idx == self.switcher_selected;
            let nid = item.note_id.clone();
            let dot_col = tone_hex(item.status_tone, pal);
            let mut row = div()
                .id(SharedString::from(format!("sw-item-{idx}")))
                .cursor_pointer()
                .px(px(14.0))
                .py(px(7.0))
                .flex()
                .items_center()
                .justify_between()
                .gap(px(10.0))
                .when(selected, |d| {
                    d.bg(pal.tinted(roles.now, 0x22))
                        .border_l_2()
                        .border_color(hex(roles.now))
                })
                .on_click(cx.listener(move |this, _, _, cx| this.open_note(&nid, false, cx)))
                .child(
                    div()
                        .flex()
                        .items_center()
                        .gap(px(8.0))
                        .min_w_0()
                        .child(div().text_size(px(12.5)).font_weight(FontWeight::SEMIBOLD).text_color(hex(pal.fg)).child(SharedString::from(item.title.clone())))
                        .child(div().text_size(px(12.0)).text_color(hex(pal.faint)).child(SharedString::from(item.subtitle.clone()))),
                );
            let mut badges = div().flex().items_center().gap(px(5.0)).flex_none();
            badges = badges.child(div().w(px(6.0)).h(px(6.0)).rounded(px(3.0)).bg(hex(dot_col)));
            for a in item.actors.iter().take(2) {
                badges = badges.child(
                    div()
                        .px(px(5.0))
                        .py(px(1.0))
                        .rounded(px(4.0))
                        .border_1()
                        .border_color(hex(pal.border))
                        .text_size(px(11.0))
                        .text_color(hex(if selected { pal.fg } else { pal.faint }))
                        .child(SharedString::from(a.short_label("Ag"))),
                );
            }
            if item.is_station {
                badges = badges.child(
                    div()
                        .px(px(6.0))
                        .py(px(1.0))
                        .rounded(px(4.0))
                        .bg(hex(pal.btn_bg))
                        .text_size(px(11.0))
                        .text_color(hex(pal.dim))
                        .child("Station"),
                );
            }
            row = row.child(badges);
            list = list.child(row);
        }

        if items.is_empty() {
            list = list.child(
                div()
                    .px(px(16.0))
                    .py(px(18.0))
                    .text_size(px(12.5))
                    .text_color(hex(pal.faint))
                    .child("No matching notes or map stations."),
            );
        }

        div()
            .id("switcher-scrim")
            .absolute()
            .inset_0()
            .bg(tint(if pal.is_light { 0x0F172A } else { 0x06090E }, if pal.is_light { 0x52 } else { 0xA8 }))
            .flex()
            .justify_center()
            .items_start()
            .pt(px(96.0))
            .on_click(cx.listener(|this, _, _, cx| {
                this.switcher_open = false;
                cx.notify();
            }))
            .child(
                div()
                    .id("switcher-box")
                    .w(px(560.0))
                    .rounded(px(10.0))
                    .bg(hex(pal.panel))
                    .border_1()
                    .border_color(hex(pal.border_hi))
                    .overflow_hidden()
                    .on_click(|_, _, cx| cx.stop_propagation())
                    .flex()
                    .flex_col()
                    .child(
                        div()
                            .h(px(44.0))
                            .px(px(14.0))
                            .border_b_1()
                            .border_color(hex(pal.border))
                            .flex()
                            .items_center()
                            .gap(px(8.0))
                            .text_size(px(14.0))
                            .child(div().text_color(hex(pal.faint)).child("⌕"))
                            .child(div().text_color(hex(if self.switcher_query.is_empty() { pal.faint } else { pal.fg })).child(SharedString::from(
                                if self.switcher_query.is_empty() {
                                    "Jump to any note, ADR, review, or map station…".into()
                                } else {
                                    format!("{}▍", self.switcher_query)
                                },
                            ))),
                    )
                    .child(list)
                    .child(
                        div()
                            .h(px(30.0))
                            .px(px(14.0))
                            .bg(hex(pal.drawer))
                            .border_t_1()
                            .border_color(hex(pal.border))
                            .flex()
                            .items_center()
                            .gap(px(12.0))
                            .text_size(px(11.5))
                            .text_color(hex(pal.faint))
                            .child("↑ ↓ navigate   ↵ open   Esc close"),
                    ),
            )
            .into_any_element()
    }
}

impl Render for TransitLoomApp {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let pal = self.dock.theme.palette();

        let mut app = div()
            .id("transit-loom-root")
            .track_focus(&self.focus_handle)
            .key_context("TransitLoomApp")
            .size_full()
            .bg(hex(pal.chassis))
            .text_color(hex(pal.fg))
            .font_family(FONT_SANS)
            .flex()
            .flex_col()
            .relative()
            .on_key_down(cx.listener(Self::handle_key_down))
            .child(self.render_topbar(&pal, cx));

        if self.classic_mode {
            if let Some(ref classic) = self.classic_view {
                app = app.child(div().flex_1().min_h_0().w_full().child(classic.clone()));
            }
        } else {
            match self.level {
                ZoomLevel::Macro | ZoomLevel::Meso => {
                    app = app.child(self.render_map_screen(&pal, cx));
                }
                ZoomLevel::Vault => {
                    app = app.child(self.render_vault_screen(&pal, cx));
                }
            }
        }

        // Workspace switcher dropdown
        if self.ws_menu_open {
            let mut menu = div()
                .absolute()
                .top(px(44.0))
                .left(px(128.0))
                .w(px(280.0))
                .p(px(6.0))
                .rounded(px(8.0))
                .bg(hex(pal.panel))
                .border_1()
                .border_color(hex(pal.border_hi))
                .flex()
                .flex_col()
                .gap(px(3.0))
                .child(
                    div()
                        .id("ws-demo")
                        .cursor_pointer()
                        .px(px(10.0))
                        .py(px(6.0))
                        .rounded(px(5.0))
                        .bg(if self.demo_mode { pal.tinted(pal.cyan, 0x22) } else { hex(pal.panel) })
                        .text_size(px(12.0))
                        .text_color(hex(pal.fg))
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.ws_menu_open = false;
                            if !this.demo_mode {
                                this.toggle_demo_mode(cx);
                            } else {
                                cx.notify();
                            }
                        }))
                        .child("Demo · tecton07-plugin (M7)"),
                );
            for ws in &self.snapshot.workspaces {
                let wid = ws.workspace_id.clone();
                let label = format!("Live · {}", ws.project_name);
                menu = menu.child(
                    div()
                        .id(SharedString::from(format!("ws-{}", ws.workspace_id)))
                        .cursor_pointer()
                        .px(px(10.0))
                        .py(px(6.0))
                        .rounded(px(5.0))
                        .text_size(px(12.0))
                        .text_color(hex(pal.dim))
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.select_workspace(Some(wid.clone()), cx);
                        }))
                        .child(SharedString::from(label)),
                );
            }
            app = app.child(menu);
        }

        // Quick Switcher overlay
        if self.switcher_open {
            app = app.child(self.render_switcher_modal(&pal, cx));
        }

        // Non-blocking bottom-right Copy / Save Toast
        if let Some(ref msg) = self.toast {
            app = app.child(
                div()
                    .absolute()
                    .right(px(18.0))
                    .bottom(px(42.0))
                    .px(px(12.0))
                    .py(px(7.0))
                    .rounded(px(7.0))
                    .bg(hex(pal.panel))
                    .border_1()
                    .border_color(hex(pal.teal))
                    .text_size(px(12.0))
                    .font_weight(FontWeight::MEDIUM)
                    .text_color(hex(pal.fg))
                    .child(SharedString::from(format!("✓ {msg}"))),
            );
        }

        app
    }
}

fn tone_hex(t: Tone, pal: &ThemePalette) -> u32 {
    match t {
        Tone::Ok => pal.green,
        Tone::Warn | Tone::Accent => pal.amber,
        Tone::Err => pal.alert,
        Tone::Info => pal.cyan,
        Tone::Purp => pal.violet,
        Tone::Muted => pal.faint,
    }
}

/// Derive an Obsidian Live Preview `MarkdownTheme` matching our active WCAG Clarity palette.
fn clarity_markdown_theme(pal: &ThemePalette) -> MarkdownTheme {
    let roles = pal.map_roles();
    let mut t = if pal.is_light {
        MarkdownTheme::light()
    } else {
        MarkdownTheme::dark()
    };
    t.background = hex(pal.panel).into();
    t.text = hex(pal.fg).into();
    t.muted_text = hex(pal.dim).into();
    t.syntax_marker = hex(pal.faint).into();
    t.caret = hex(roles.now).into();
    t.selection = tint(roles.now, 0x38).into();
    t.active_line_bg = tint(pal.border_dim, 0x45).into();
    t.link = hex(pal.ink(roles.consult)).into();
    t.inline_code_text = hex(pal.fg).into();
    t.inline_code_bg = hex(pal.btn_bg).into();
    t.code_block_bg = hex(roles.code_bg).into();
    t.code_block_border = hex(pal.border_dim).into();
    t.blockquote_bar = hex(roles.mainline).into();
    t.checkbox_fill = hex(roles.mainline).into();
    t.is_dark = !pal.is_light;
    t.font_family = SharedString::from(FONT_SANS);
    t.mono_font_family = SharedString::from(FONT_MONO);
    t.base_font_size = px(14.0);
    t.padding_x = px(28.0);
    t.padding_y = px(20.0);
    t
}
