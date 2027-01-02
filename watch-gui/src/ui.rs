use std::cell::RefCell;
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::time::Duration;

use gpui::{
    AnyElement, ClipboardItem, Context, FontStyle, FontWeight, HighlightStyle, Hsla,
    InteractiveText, IntoElement, KeyDownEvent, MouseButton, MouseMoveEvent, MouseUpEvent,
    ParentElement, Pixels, Render, SharedString, StrikethroughStyle, Styled, StyledText, Svg,
    UnderlineStyle, Window, div, prelude::*, px, relative, svg,
};

use crate::db::load_snapshot;
use crate::dock::{DockCell, DockEdge, DockState, DragKind, DropZone, FloatFrame, PanelId, SortKey};
use crate::docs::{
    CalloutKind, DocLink, LinkTarget, LoadedMarkdownDoc, MdBlock, RichText, TableAlign,
    load_markdown_doc, looks_like_md_ref, parse_markdown, resolve_md_path,
};
use crate::fonts::{FONT_MONO, FONT_SANS, turned_line};
use crate::icons::{Icon, icon};
use crate::model::{
    ActorKey, DiffLineKind, FilterKind, StageState, ThreadStrip, Tone, TreeNode, WatchSnapshot,
    demo_snapshot,
};
use crate::paths::SiftPaths;
use crate::theme::{ThemeId, ThemePalette, hex, tint};

const TOP_BAR_H: f32 = 48.0;
const BOTTOM_BAR_H: f32 = 32.0;
const SIDE_STRIP_W: f32 = 36.0;
const TITLE_ROW_H: f32 = 30.0;

fn panel_icon(panel: PanelId) -> Icon {
    match panel {
        PanelId::Reader => Icon::Eye,
        PanelId::DocViewer => Icon::Doc,
        PanelId::Facts => Icon::Facts,
    }
}

fn tone_color(t: Tone, pal: &ThemePalette) -> u32 {
    match t {
        Tone::Ok => pal.green,
        Tone::Warn => pal.amber,
        Tone::Err => pal.alert,
        Tone::Info => pal.cyan,
        Tone::Purp => pal.violet,
        Tone::Muted => pal.dim,
        Tone::Accent => pal.amber,
    }
}

fn actor_color(k: ActorKey, pal: &ThemePalette) -> u32 {
    match k {
        ActorKey::Antigravity => pal.cyan,
        ActorKey::Claude => pal.copper,
        ActorKey::Codex => pal.violet,
        ActorKey::OpenCode => pal.magenta,
        ActorKey::Worker => pal.green,
        ActorKey::System => pal.amber,
        ActorKey::Other => pal.teal,
    }
}

fn stage_colors(state: StageState, pal: &ThemePalette) -> (Hsla, u32, u32) {
    // Returns (bg, fg_hex, border_hex)
    match state {
        StageState::Ok => (pal.tinted(pal.green, 0x22).into(), pal.ink(pal.green), pal.green),
        StageState::Warn => (pal.tinted(pal.amber, 0x24).into(), pal.ink(pal.amber), pal.amber),
        StageState::Err => (pal.tinted(pal.alert, 0x24).into(), pal.ink(pal.alert), pal.alert),
        StageState::Action => (hex(pal.amber).into(), pal.on_accent, pal.amber),
        StageState::Done => (hex(pal.btn_bg).into(), pal.fg, pal.border),
        StageState::Skip => (hex(pal.well).into(), pal.dim, pal.border_dim),
    }
}

fn turned_tab_name(text: &'static str, scale: f32, color: u32, upward: bool) -> (Svg, f32) {
    type Drawn = HashMap<(&'static str, u32, bool), (Vec<u8>, f32)>;
    thread_local!(static DRAWN: RefCell<Drawn> = RefCell::default());
    let across = 16.0 * scale;
    DRAWN.with_borrow_mut(|drawn| {
        let (source, length) = drawn
            .entry((text, scale.to_bits(), upward))
            .or_insert_with(|| {
                let (path, length) = turned_line(text, 11.5 * scale, 0.55 * scale, across, upward);
                let source = format!(
                    r##"<svg xmlns="http://www.w3.org/2000/svg" width="{across}" height="{length}" viewBox="0 0 {across} {length}"><path d="{path}" fill="#fff"/></svg>"##
                );
                (source.into_bytes(), length)
            });
        let name = svg()
            .data(source)
            .flex_none()
            .w(px(across))
            .h(px(*length))
            .text_color(hex(color));
        (name, *length)
    })
}

fn render_pill(label: &str, tone: Tone, pal: &ThemePalette, s: f32) -> AnyElement {
    let raw = tone_color(tone, pal);
    let ink = pal.ink(raw);
    let bg = pal.tinted(raw, if pal.strong() { 0x28 } else { 0x24 });
    div()
        .px(px(6.0 * s))
        .py(px(1.0 * s))
        .rounded(px(4.0 * s))
        .bg(bg)
        .border_1()
        .border_color(tint(raw, if pal.strong() { 0xAA } else { 0x77 }))
        .text_color(hex(ink))
        .text_size(px(10.0 * s))
        .font_weight(FontWeight::BOLD)
        .whitespace_nowrap()
        .child(SharedString::from(label.to_string()))
        .into_any_element()
}

pub struct ThreadDeskView {
    paths: SiftPaths,
    workspace_filter: Option<String>,
    snapshot: WatchSnapshot,
    filter: FilterKind,
    folded_strips: HashSet<String>,
    selected_node_id: Option<String>,
    open_doc: Option<LoadedMarkdownDoc>,
    doc_history: Vec<LoadedMarkdownDoc>,
    dock: DockState,
    drag: Option<DragKind>,
    theme_menu_open: bool,
    sort_menu_open: bool,
    last_win_size: (f32, f32),
    last_fingerprint: String,
    demo_mode: bool,
    toast: Option<String>,
    focus_handle: gpui::FocusHandle,
}

impl ThreadDeskView {
    pub fn new(
        paths: SiftPaths,
        workspace_filter: Option<String>,
        demo_mode: bool,
        theme_override: Option<String>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let focus_handle = cx.focus_handle();
        focus_handle.focus(window, cx);

        let mut dock = DockState::load_or_default(&paths.watch_ui_state_path());
        if let Some(ref th) = theme_override {
            dock.theme = ThemeId::from_id_str(th);
        }
        let last_fingerprint = paths.poll_fingerprint();
        let snapshot = if demo_mode {
            demo_snapshot()
        } else {
            load_snapshot(&paths, workspace_filter.as_deref())
        };

        let mut view = Self {
            paths,
            workspace_filter,
            snapshot,
            filter: FilterKind::All,
            folded_strips: HashSet::new(),
            selected_node_id: None,
            open_doc: None,
            doc_history: Vec::new(),
            dock,
            drag: None,
            theme_menu_open: false,
            sort_menu_open: false,
            last_win_size: (1360.0, 840.0),
            last_fingerprint,
            demo_mode,
            toast: None,
            focus_handle,
        };
        view.seed_initial_selection();
        view.start_polling(cx);
        view
    }

    fn u(&self, v: f32) -> Pixels {
        px(v * self.dock.ui_scale)
    }

    fn s(&self) -> f32 {
        self.dock.ui_scale
    }

    fn save_dock(&self) {
        self.dock.save(&self.paths.watch_ui_state_path());
    }

    fn seed_initial_selection(&mut self) {
        self.folded_strips.clear();
        for st in &self.snapshot.strips {
            if st.is_done || st.is_stale {
                self.folded_strips.insert(st.id.clone());
            }
        }
        if self.demo_mode {
            self.selected_node_id = Some("w4".into());
            return;
        }
        self.selected_node_id = self
            .snapshot
            .strips
            .first()
            .and_then(|s| s.nodes.first())
            .map(|n| n.id.clone());
    }

    fn start_polling(&self, cx: &mut Context<Self>) {
        cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor()
                    .timer(Duration::from_millis(250))
                    .await;

                let poll_info = this.update(cx, |view, _| {
                    if view.demo_mode {
                        return None;
                    }
                    let fp = view.paths.poll_fingerprint();
                    if fp != view.last_fingerprint {
                        Some((view.paths.clone(), view.workspace_filter.clone(), fp))
                    } else {
                        None
                    }
                });

                let Ok(maybe_refresh) = poll_info else {
                    break;
                };

                if let Some((paths, ws_filter, new_fp)) = maybe_refresh {
                    let snap = cx
                        .background_executor()
                        .spawn(async move { load_snapshot(&paths, ws_filter.as_deref()) })
                        .await;

                    let res = this.update(cx, |view, cx| {
                        if !view.demo_mode {
                            view.last_fingerprint = new_fp;
                            view.snapshot = snap;
                            view.ensure_valid_selection();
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

    fn ensure_valid_selection(&mut self) {
        // Automatically unfold any strip that transitioned into needs_you so urgent items are never hidden!
        for st in &self.snapshot.strips {
            if st.needs_you {
                self.folded_strips.remove(&st.id);
            }
        }
        let valid: HashSet<&str> = self
            .snapshot
            .strips
            .iter()
            .flat_map(|s| s.nodes.iter().map(|n| n.id.as_str()))
            .collect();
        let keep = self
            .selected_node_id
            .as_deref()
            .map(|id| valid.contains(id))
            .unwrap_or(false);
        if !keep {
            self.selected_node_id = self
                .snapshot
                .strips
                .first()
                .and_then(|s| s.nodes.first())
                .map(|n| n.id.clone());
        }
    }

    fn flash_toast(&mut self, msg: String, cx: &mut Context<Self>) {
        self.toast = Some(msg.clone());
        cx.notify();
        cx.spawn(async move |this, cx| {
            cx.background_executor().timer(Duration::from_secs(2)).await;
            let _ = this.update(cx, |view, cx| {
                if view.toast.as_deref() == Some(msg.as_str()) {
                    view.toast = None;
                    cx.notify();
                }
            });
        })
        .detach();
    }

    fn refresh_now(&mut self, cx: &mut Context<Self>) {
        if self.demo_mode {
            self.snapshot = demo_snapshot();
            self.flash_toast("Demo data refreshed".into(), cx);
            return;
        }
        self.last_fingerprint = self.paths.poll_fingerprint();
        self.snapshot = load_snapshot(&self.paths, self.workspace_filter.as_deref());
        self.ensure_valid_selection();
        self.flash_toast(format!("Refreshed ({})", self.snapshot.captured_at), cx);
    }

    fn set_workspace(&mut self, ws_filter: Option<String>, cx: &mut Context<Self>) {
        self.demo_mode = false;
        self.workspace_filter = ws_filter;
        self.folded_strips.clear();
        self.last_fingerprint = self.paths.poll_fingerprint();
        self.snapshot = load_snapshot(&self.paths, self.workspace_filter.as_deref());
        self.seed_initial_selection();
        cx.notify();
    }

    fn set_theme(&mut self, theme: ThemeId, cx: &mut Context<Self>) {
        self.dock.theme = theme;
        self.theme_menu_open = false;
        self.save_dock();
        self.flash_toast(format!("Theme: {}", theme.name()), cx);
    }

    fn toggle_demo(&mut self, cx: &mut Context<Self>) {
        self.demo_mode = !self.demo_mode;
        self.folded_strips.clear();
        self.snapshot = if self.demo_mode {
            demo_snapshot()
        } else {
            self.last_fingerprint = self.paths.poll_fingerprint();
            load_snapshot(&self.paths, self.workspace_filter.as_deref())
        };
        self.seed_initial_selection();
        let mode_str = if self.demo_mode {
            "Demo Preview"
        } else {
            "Live sift.db"
        };
        self.flash_toast(format!("Switched to {}", mode_str), cx);
    }

    fn toggle_fold_strip(&mut self, strip_id: &str, cx: &mut Context<Self>) {
        if !self.folded_strips.remove(strip_id) {
            self.folded_strips.insert(strip_id.to_string());
        }
        cx.notify();
    }

    fn select_node(&mut self, node_id: &str, cx: &mut Context<Self>) {
        self.selected_node_id = Some(node_id.to_string());
        self.dock.reveal_panel(PanelId::Reader);
        cx.notify();
    }

    fn copy_text(&mut self, text: &str, cx: &mut Context<Self>) {
        cx.write_to_clipboard(ClipboardItem::new_string(text.to_string()));
        self.flash_toast(format!("Copied: {}", text), cx);
    }

    fn open_doc_link(&mut self, link: &DocLink, push_history: bool, cx: &mut Context<Self>) {
        if push_history {
            if let Some(prev) = self.open_doc.take() {
                self.doc_history.push(prev);
            }
        } else {
            self.doc_history.clear();
        }
        let loaded = load_markdown_doc(link);
        self.open_doc = Some(loaded);
        self.dock.reveal_panel(PanelId::DocViewer);
        self.save_dock();
        cx.notify();
    }

    fn open_doc_ref_in_workspace(
        &mut self,
        workspace_root: PathBuf,
        raw_ref: String,
        label: String,
        push_history: bool,
        cx: &mut Context<Self>,
    ) {
        let resolved_path = resolve_md_path(&workspace_root, &raw_ref);
        let link = DocLink {
            label,
            raw_ref,
            workspace_root,
            resolved_path,
        };
        self.open_doc_link(&link, push_history, cx);
    }

    fn doc_go_back(&mut self, cx: &mut Context<Self>) {
        if let Some(prev) = self.doc_history.pop() {
            self.open_doc = Some(prev);
            self.dock.reveal_panel(PanelId::DocViewer);
            cx.notify();
        }
    }

    fn set_sort_key(&mut self, key: SortKey, cx: &mut Context<Self>) {
        if self.dock.sort_key == key {
            self.dock.sort_desc = !self.dock.sort_desc;
        } else {
            self.dock.sort_key = key;
            // Sensible default direction: newest/most urgent/most active first; A-Z for text keys
            self.dock.sort_desc = matches!(key, SortKey::Time | SortKey::Priority | SortKey::Activity);
        }
        self.sort_menu_open = false;
        self.save_dock();
        let dir = if self.dock.sort_desc { "↓" } else { "↑" };
        self.flash_toast(format!("Sorted by {} {}", key.label(), dir), cx);
    }

    fn toggle_sort_dir(&mut self, cx: &mut Context<Self>) {
        self.dock.sort_desc = !self.dock.sort_desc;
        self.save_dock();
        let dir = if self.dock.sort_desc { "↓" } else { "↑" };
        self.flash_toast(format!("Sort order: {} {}", self.dock.sort_key.label(), dir), cx);
    }

    fn ordered_nodes<'a>(&self, strip: &'a ThreadStrip) -> Vec<&'a TreeNode> {
        if self.dock.nodes_newest_first {
            strip.nodes.iter().rev().collect()
        } else {
            strip.nodes.iter().collect()
        }
    }

    fn visible_strips(&self) -> Vec<&ThreadStrip> {
        let mut out: Vec<&ThreadStrip> = self
            .snapshot
            .strips
            .iter()
            .filter(|s| self.filter.matches(s))
            .collect();
        sort_strips(&mut out, self.dock.sort_key, self.dock.sort_desc);
        out
    }

    fn flat_visible_node_ids(&self) -> Vec<(String, String)> {
        let mut out = Vec::new();
        for strip in self.visible_strips() {
            if self.folded_strips.contains(&strip.id) {
                continue;
            }
            for node in self.ordered_nodes(strip) {
                out.push((strip.id.clone(), node.id.clone()));
            }
        }
        out
    }

    fn find_node(&self, node_id: &str) -> Option<(&ThreadStrip, &TreeNode)> {
        for strip in &self.snapshot.strips {
            for node in &strip.nodes {
                if node.id == node_id {
                    return Some((strip, node));
                }
            }
        }
        None
    }

    fn current_selection(&self) -> Option<(&ThreadStrip, &TreeNode)> {
        if let Some(ref id) = self.selected_node_id {
            if let Some(found) = self.find_node(id) {
                return Some(found);
            }
        }
        self.visible_strips()
            .first()
            .and_then(|s| s.nodes.first().map(|n| (*s, n)))
    }

    fn drop_zone_for(&self, x: f32, y: f32) -> DropZone {
        let (ww, wh) = self.last_win_size;
        let top = TOP_BAR_H * self.s();
        let bot = wh - BOTTOM_BAR_H * self.s();
        let work_h = (bot - top).max(200.0);
        let rel_y = y - top;

        if x < SIDE_STRIP_W * self.s() + 220.0 {
            DropZone::Left
        } else if rel_y > work_h - 170.0 {
            DropZone::Bottom
        } else if x > ww - SIDE_STRIP_W * self.s() - 260.0 {
            if rel_y > work_h * 0.55 && !self.dock.edges[DockEdge::Right.index()].is_empty() {
                DropZone::RightSplit
            } else {
                DropZone::Right
            }
        } else {
            DropZone::Float
        }
    }

    fn handle_mouse_move(&mut self, ev: &MouseMoveEvent, _window: &mut Window, cx: &mut Context<Self>) {
        let Some(drag) = self.drag else {
            return;
        };
        let mx: f32 = ev.position.x.into();
        let my: f32 = ev.position.y.into();

        match drag {
            DragKind::ResizeEdge {
                edge,
                start_px,
                start_size,
            } => {
                let delta = match edge {
                    DockEdge::Left => mx - start_px,
                    DockEdge::Right => start_px - mx,
                    DockEdge::Bottom => start_px - my,
                };
                let (min_s, max_s) = match edge {
                    DockEdge::Left => (220.0, (self.last_win_size.0 * 0.42).max(280.0)),
                    DockEdge::Right => (300.0, (self.last_win_size.0 * 0.62).max(400.0)),
                    DockEdge::Bottom => (170.0, (self.last_win_size.1 * 0.55).max(240.0)),
                };
                self.dock.edge_sizes[edge.index()] = (start_size + delta).clamp(min_s, max_s);
                cx.notify();
            }
            DragKind::ResizeSplit {
                edge,
                cell_idx,
                start_px,
                start_a,
                start_b,
            } => {
                let axis_delta = match edge {
                    DockEdge::Bottom => mx - start_px,
                    DockEdge::Left | DockEdge::Right => my - start_px,
                };
                let total_px = match edge {
                    DockEdge::Bottom => (self.last_win_size.0 - 2.0 * SIDE_STRIP_W).max(300.0),
                    DockEdge::Left | DockEdge::Right => {
                        (self.last_win_size.1 - TOP_BAR_H - BOTTOM_BAR_H).max(300.0)
                    }
                };
                let sum = (start_a + start_b).max(0.2);
                let delta_share = (axis_delta / total_px) * sum;
                let new_a = (start_a + delta_share).clamp(0.18 * sum, 0.82 * sum);
                let new_b = (sum - new_a).max(0.18 * sum);
                let cells = &mut self.dock.edges[edge.index()];
                if cell_idx + 1 < cells.len() {
                    cells[cell_idx].share = new_a;
                    cells[cell_idx + 1].share = new_b;
                    cx.notify();
                }
            }
            DragKind::CarryPanel {
                panel,
                start_x,
                start_y,
                moving,
                ..
            } => {
                let dist = (mx - start_x).hypot(my - start_y);
                let now_moving = moving || dist >= 7.0;
                self.drag = Some(DragKind::CarryPanel {
                    panel,
                    start_x,
                    start_y,
                    cur_x: mx,
                    cur_y: my,
                    moving: now_moving,
                });
                if now_moving {
                    cx.notify();
                }
            }
            DragKind::MoveFloat {
                panel,
                start_x,
                start_y,
                orig_x,
                orig_y,
            } => {
                if let Some(f) = self.dock.floats.iter_mut().find(|f| f.panel == panel) {
                    let max_x = (self.last_win_size.0 - 2.0 * SIDE_STRIP_W - f.w).max(0.0);
                    let max_y = (self.last_win_size.1 - TOP_BAR_H - BOTTOM_BAR_H - f.h).max(0.0);
                    f.x = (orig_x + (mx - start_x)).clamp(0.0, max_x);
                    f.y = (orig_y + (my - start_y)).clamp(0.0, max_y);
                    cx.notify();
                }
            }
            DragKind::ResizeFloat {
                panel,
                start_x,
                start_y,
                orig_w,
                orig_h,
            } => {
                if let Some(f) = self.dock.floats.iter_mut().find(|f| f.panel == panel) {
                    f.w = (orig_w + (mx - start_x)).clamp(320.0, (self.last_win_size.0 - 100.0).max(400.0));
                    f.h = (orig_h + (my - start_y)).clamp(220.0, (self.last_win_size.1 - 120.0).max(300.0));
                    cx.notify();
                }
            }
        }
    }

    fn handle_mouse_up(&mut self, _ev: &MouseUpEvent, _window: &mut Window, cx: &mut Context<Self>) {
        let Some(drag) = self.drag.take() else {
            return;
        };
        match drag {
            DragKind::CarryPanel {
                panel,
                cur_x,
                cur_y,
                moving: true,
                ..
            } => {
                let zone = self.drop_zone_for(cur_x, cur_y);
                match zone {
                    DropZone::Left => {
                        self.dock.dock_to_edge(panel, DockEdge::Left, false);
                        self.flash_toast(format!("{} docked left", panel.title()), cx);
                    }
                    DropZone::Right => {
                        self.dock.dock_to_edge(panel, DockEdge::Right, false);
                        self.flash_toast(format!("{} docked right", panel.title()), cx);
                    }
                    DropZone::RightSplit => {
                        self.dock.dock_to_edge(panel, DockEdge::Right, true);
                        self.flash_toast(format!("{} split on right", panel.title()), cx);
                    }
                    DropZone::Bottom => {
                        self.dock.dock_to_edge(panel, DockEdge::Bottom, false);
                        self.flash_toast(format!("{} docked at bottom", panel.title()), cx);
                    }
                    DropZone::Float => {
                        self.dock.remove_panel(panel);
                        let fx = (cur_x - SIDE_STRIP_W * self.s() - 120.0).max(20.0);
                        let fy = (cur_y - TOP_BAR_H * self.s() - 15.0).max(16.0);
                        self.dock.floats.push(FloatFrame {
                            panel,
                            x: fx,
                            y: fy,
                            w: 660.0,
                            h: 500.0,
                        });
                        self.flash_toast(format!("{} floating", panel.title()), cx);
                    }
                }
                self.save_dock();
            }
            DragKind::ResizeEdge { .. }
            | DragKind::ResizeSplit { .. }
            | DragKind::MoveFloat { .. }
            | DragKind::ResizeFloat { .. } => {
                self.save_dock();
                cx.notify();
            }
            DragKind::CarryPanel { moving: false, .. } => {
                cx.notify();
            }
        }
    }

    fn handle_key_down(&mut self, event: &KeyDownEvent, _window: &mut Window, cx: &mut Context<Self>) {
        let key = event.keystroke.key.as_str();
        if (self.theme_menu_open || self.sort_menu_open) && key == "escape" {
            self.theme_menu_open = false;
            self.sort_menu_open = false;
            cx.notify();
            return;
        }
        match key {
            "j" | "down" => {
                let flat = self.flat_visible_node_ids();
                if flat.is_empty() {
                    return;
                }
                let next_idx = self
                    .selected_node_id
                    .as_deref()
                    .and_then(|cur| flat.iter().position(|(_, id)| id == cur))
                    .map(|i| (i + 1).min(flat.len() - 1))
                    .unwrap_or(0);
                self.selected_node_id = Some(flat[next_idx].1.clone());
                self.dock.reveal_panel(PanelId::Reader);
                cx.notify();
            }
            "k" | "up" => {
                let flat = self.flat_visible_node_ids();
                if flat.is_empty() {
                    return;
                }
                let prev_idx = self
                    .selected_node_id
                    .as_deref()
                    .and_then(|cur| flat.iter().position(|(_, id)| id == cur))
                    .map(|i| i.saturating_sub(1))
                    .unwrap_or(0);
                self.selected_node_id = Some(flat[prev_idx].1.clone());
                self.dock.reveal_panel(PanelId::Reader);
                cx.notify();
            }
            "enter" => {
                if let Some((_, node)) = self.current_selection() {
                    if let Some(first_doc) = node.doc_links.first().cloned() {
                        self.open_doc_link(&first_doc, false, cx);
                    }
                }
            }
            "tab" => {
                if self.dock.is_panel_visible(PanelId::DocViewer) {
                    self.dock.reveal_panel(PanelId::Reader);
                } else {
                    self.dock.reveal_panel(PanelId::DocViewer);
                }
                cx.notify();
            }
            "escape" => {
                if self.drag.is_some() {
                    self.drag = None;
                    cx.notify();
                } else if self.dock.maximised.is_some() {
                    self.dock.maximised = None;
                    self.save_dock();
                    cx.notify();
                }
            }
            "backspace" => {
                if self.dock.is_panel_visible(PanelId::DocViewer) {
                    self.doc_go_back(cx);
                }
            }
            "c" | "f" => {
                if let Some((strip, _)) = self.current_selection() {
                    let sid = strip.id.clone();
                    self.toggle_fold_strip(&sid, cx);
                }
            }
            "t" => {
                let next = self.dock.theme.next();
                self.set_theme(next, cx);
            }
            "s" => {
                let next = self.dock.sort_key.next();
                self.set_sort_key(next, cx);
            }
            "o" => {
                self.toggle_sort_dir(cx);
            }
            "y" => {
                if self.dock.is_panel_visible(PanelId::DocViewer)
                    && !self.dock.is_panel_visible(PanelId::Reader)
                {
                    if let Some(ref doc) = self.open_doc {
                        let p = doc.full_path.to_string_lossy().to_string();
                        self.copy_text(&p, cx);
                    }
                } else if let Some((_, node)) = self.current_selection() {
                    let cli = node.cli_hint.clone();
                    self.copy_text(&cli, cx);
                }
            }
            "r" => self.refresh_now(cx),
            "d" => self.toggle_demo(cx),
            "1" => {
                self.filter = FilterKind::Live;
                cx.notify();
            }
            "2" => {
                self.filter = FilterKind::NeedsYou;
                cx.notify();
            }
            "3" => {
                self.filter = FilterKind::Disputed;
                cx.notify();
            }
            "4" => {
                self.filter = FilterKind::Done;
                cx.notify();
            }
            "5" => {
                self.filter = FilterKind::Stale;
                cx.notify();
            }
            "6" => {
                self.filter = FilterKind::Handoffs;
                cx.notify();
            }
            "7" => {
                self.filter = FilterKind::All;
                cx.notify();
            }
            _ => {}
        }
    }

    // =========================================================================
    // CHROME: TOP BAR, SIDE STRIPS, PANEL TITLE ROWS, BOTTOM BAR
    // =========================================================================

    fn render_top_bar(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let s = self.s();

        // Split wordmark: SIFT-WATCH
        let logo = div()
            .flex()
            .items_center()
            .gap(self.u(5.0))
            .child(icon(Icon::Sift, 16.0 * s, pal.ink(pal.amber)))
            .child(
                div()
                    .flex()
                    .items_center()
                    .text_size(self.u(14.5))
                    .font_weight(FontWeight::BOLD)
                    .child(div().text_color(hex(pal.fg)).child("SIFT"))
                    .child(div().text_color(hex(pal.ink(pal.amber))).child("-WATCH")),
            );

        // Segmented workspace control well
        let is_all = self.snapshot.selected_workspace_id.is_none() && !self.demo_mode;
        let mut ws_seg = div()
            .flex()
            .items_center()
            .h(self.u(30.0))
            .p(px(2.0))
            .rounded(self.u(5.0))
            .bg(hex(pal.well))
            .border_1()
            .border_color(hex(pal.border))
            .gap(px(2.0))
            .child(
                div()
                    .id("ws-all")
                    .cursor_pointer()
                    .h_full()
                    .px(self.u(8.0))
                    .rounded(self.u(3.5))
                    .flex()
                    .items_center()
                    .text_size(self.u(11.0))
                    .bg(if is_all {
                        if pal.strong() { hex(pal.amber) } else { pal.tinted(pal.amber, 0x2e) }
                    } else {
                        hex(pal.well)
                    })
                    .text_color(if is_all {
                        hex(if pal.strong() { pal.on_accent } else { pal.ink(pal.amber) })
                    } else {
                        hex(pal.dim)
                    })
                    .font_weight(if is_all { FontWeight::BOLD } else { FontWeight::MEDIUM })
                    .hover(|h| h.bg(hex(pal.btn_hover)))
                    .on_click(cx.listener(|this, _, _, cx| this.set_workspace(None, cx)))
                    .child("ALL"),
            );

        for (i, ws) in self.snapshot.workspaces.iter().take(4).enumerate() {
            let active = !self.demo_mode
                && self.snapshot.selected_workspace_id.as_deref() == Some(ws.workspace_id.as_str());
            let ws_id = ws.workspace_id.clone();
            ws_seg = ws_seg.child(
                div()
                    .id(("ws-btn", i))
                    .cursor_pointer()
                    .h_full()
                    .px(self.u(8.0))
                    .rounded(self.u(3.5))
                    .flex()
                    .items_center()
                    .text_size(self.u(11.0))
                    .bg(if active {
                        if pal.strong() { hex(pal.amber) } else { pal.tinted(pal.amber, 0x2e) }
                    } else {
                        hex(pal.well)
                    })
                    .text_color(if active {
                        hex(if pal.strong() { pal.on_accent } else { pal.ink(pal.amber) })
                    } else {
                        hex(pal.fg)
                    })
                    .font_weight(if active { FontWeight::BOLD } else { FontWeight::MEDIUM })
                    .hover(|h| h.bg(hex(pal.btn_hover)))
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.set_workspace(Some(ws_id.clone()), cx);
                    }))
                    .child(ws.project_name.clone()),
            );
        }

        // Segmented filter control (true temporal buckets from shared SQL views)
        let filters = [
            (FilterKind::Live, "Live"),
            (FilterKind::NeedsYou, "Needs"),
            (FilterKind::Disputed, "Disputed"),
            (FilterKind::Done, "Done"),
            (FilterKind::Stale, "Stale"),
            (FilterKind::Handoffs, "Handoffs"),
            (FilterKind::All, "All"),
        ];
        let mut flt_seg = div()
            .flex()
            .items_center()
            .h(self.u(30.0))
            .p(px(2.0))
            .rounded(self.u(5.0))
            .bg(hex(pal.well))
            .border_1()
            .border_color(hex(pal.border))
            .gap(px(2.0));

        for (i, (fk, short_lbl)) in filters.into_iter().enumerate() {
            let count = self.snapshot.strips.iter().filter(|st| fk.matches(st)).count();
            let active = self.filter == fk;
            flt_seg = flt_seg.child(
                div()
                    .id(("flt-btn", i))
                    .cursor_pointer()
                    .h_full()
                    .px(self.u(7.0))
                    .rounded(self.u(3.5))
                    .flex()
                    .items_center()
                    .text_size(self.u(10.5))
                    .bg(if active {
                        hex(pal.btn_hover)
                    } else {
                        hex(pal.well)
                    })
                    .border_1()
                    .border_color(if active { hex(pal.border_hi) } else { hex(pal.well) })
                    .text_color(if active { hex(pal.fg) } else { hex(pal.dim) })
                    .font_weight(if active { FontWeight::BOLD } else { FontWeight::MEDIUM })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.filter = fk;
                        cx.notify();
                    }))
                    .child(format!("{} {}", short_lbl, count)),
            );
        }

        // Right telemetry + Theme picker + Demo + Refresh
        let worker_pill = if self.snapshot.worker_alive {
            let pid = self
                .snapshot
                .worker_pid
                .map(|p| format!("● :{}", p))
                .unwrap_or_else(|| "● run".into());
            div()
                .px(self.u(6.0))
                .py(self.u(2.0))
                .rounded(self.u(4.0))
                .bg(pal.tinted(pal.green, 0x22))
                .text_color(hex(pal.ink(pal.green)))
                .font_family(FONT_MONO)
                .text_size(self.u(10.5))
                .font_weight(FontWeight::BOLD)
                .child(pid)
        } else {
            div()
                .px(self.u(6.0))
                .py(self.u(2.0))
                .rounded(self.u(4.0))
                .bg(hex(pal.well))
                .text_color(hex(pal.dim))
                .font_family(FONT_MONO)
                .text_size(self.u(10.5))
                .child("○ off")
        };

        let sync_pill = self.snapshot.sync_gen.map(|g| {
            div()
                .flex()
                .items_center()
                .gap(self.u(3.0))
                .text_color(hex(pal.dim))
                .font_family(FONT_MONO)
                .text_size(self.u(10.5))
                .child(icon(Icon::Sync, 12.0 * s, pal.dim))
                .child(format!("g{}", g))
        });

        let theme_btn = div()
            .id("btn-theme-menu")
            .cursor_pointer()
            .h(self.u(30.0))
            .px(self.u(9.0))
            .rounded(self.u(5.0))
            .bg(if self.theme_menu_open { hex(pal.btn_hover) } else { hex(pal.btn_bg) })
            .border_1()
            .border_color(if self.theme_menu_open { hex(pal.amber) } else { hex(pal.border) })
            .hover(|h| h.bg(hex(pal.btn_hover)))
            .flex()
            .items_center()
            .gap(self.u(6.0))
            .text_size(self.u(11.0))
            .font_weight(FontWeight::SEMIBOLD)
            .text_color(hex(pal.fg))
            .on_click(cx.listener(|this, _, _, cx| {
                this.theme_menu_open = !this.theme_menu_open;
                cx.notify();
            }))
            .child(icon(Icon::Palette, 13.0 * s, pal.ink(pal.amber)))
            .child(self.dock.theme.name())
            .child(icon(Icon::ChevDown, 11.0 * s, pal.dim));

        let demo_btn = div()
            .id("btn-demo")
            .cursor_pointer()
            .h(self.u(30.0))
            .px(self.u(8.0))
            .rounded(self.u(5.0))
            .bg(if self.demo_mode {
                pal.tinted(pal.violet, 0x33)
            } else {
                hex(pal.btn_bg)
            })
            .border_1()
            .border_color(if self.demo_mode { hex(pal.violet) } else { hex(pal.border) })
            .hover(|h| h.bg(hex(pal.btn_hover)))
            .flex()
            .items_center()
            .gap(self.u(4.0))
            .text_size(self.u(11.0))
            .font_weight(FontWeight::SEMIBOLD)
            .text_color(hex(if self.demo_mode { pal.ink(pal.violet) } else { pal.dim }))
            .on_click(cx.listener(|this, _, _, cx| this.toggle_demo(cx)))
            .child(icon(Icon::Spark, 12.0 * s, if self.demo_mode { pal.ink(pal.violet) } else { pal.dim }))
            .child("Demo");

        let refresh_btn = div()
            .id("btn-refresh")
            .cursor_pointer()
            .h(self.u(30.0))
            .w(self.u(30.0))
            .rounded(self.u(5.0))
            .bg(hex(pal.btn_bg))
            .border_1()
            .border_color(hex(pal.border))
            .hover(|h| h.bg(hex(pal.btn_hover)))
            .flex()
            .items_center()
            .justify_center()
            .on_click(cx.listener(|this, _, _, cx| this.refresh_now(cx)))
            .child(icon(Icon::Refresh, 13.0 * s, pal.fg));

        let vdiv = || {
            div()
                .flex_none()
                .w(px(1.0))
                .h(self.u(24.0))
                .bg(hex(pal.border))
        };

        div()
            .flex_none()
            .h(self.u(TOP_BAR_H))
            .px(self.u(10.0))
            .bg(hex(pal.panel))
            .border_b_1()
            .border_color(hex(pal.border))
            .flex()
            .items_center()
            .justify_between()
            .gap(self.u(8.0))
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(self.u(8.0))
                    .child(logo)
                    .child(vdiv())
                    .child(ws_seg)
                    .child(vdiv())
                    .child(flt_seg),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(self.u(7.0))
                    .child(worker_pill)
                    .children(sync_pill)
                    .child(vdiv())
                    .child(theme_btn)
                    .child(demo_btn)
                    .child(refresh_btn),
            )
            .into_any_element()
    }

    fn render_side_strip(&self, edge: DockEdge, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let s = self.s();
        let panels = self.dock.edge_panels(edge);
        let is_left = edge == DockEdge::Left;
        let folded = self.dock.folded[edge.index()];
        let strip_h = (self.last_win_size.1 - (TOP_BAR_H + BOTTOM_BAR_H) * s).max(160.0);

        const TAB_PAD: f32 = 11.0;
        const TAB_ICON: f32 = 16.0;
        const TAB_GAP: f32 = 8.0;

        let names_h: f32 = panels
            .iter()
            .map(|p| turned_tab_name(p.title(), s, 0, is_left).1 + TAB_GAP * s)
            .sum();
        let named = names_h + panels.len() as f32 * ((2.0 * TAB_PAD + TAB_ICON) * s + 1.0) <= strip_h;

        let mut strip = div()
            .flex_none()
            .w(self.u(SIDE_STRIP_W))
            .h_full()
            .bg(hex(pal.panel))
            .when(is_left, |d| d.border_r_1().border_color(hex(pal.border)))
            .when(!is_left, |d| d.border_l_1().border_color(hex(pal.border)))
            .flex()
            .flex_col()
            .items_center()
            .overflow_hidden();

        for (idx, panel) in panels.into_iter().enumerate() {
            let showing = !folded && self.dock.is_panel_visible(panel);
            let ink = if showing { pal.ink(pal.amber) } else { pal.dim };
            let bg = if showing {
                pal.tinted(pal.amber, 0x24)
            } else {
                hex(pal.panel)
            };

            let mark = {
                let mark_col = if showing {
                    Some(hex(pal.amber))
                } else {
                    Some(tint(pal.amber, 0x99))
                };
                mark_col.map(|col| {
                    let m = div()
                        .absolute()
                        .top_0()
                        .bottom_0()
                        .w(px(2.0 * s))
                        .bg(col);
                    if is_left { m.left_0() } else { m.right_0() }
                })
            };

            strip = strip.child(
                div()
                    .id(("side-tab", edge.index() * 16 + idx))
                    .cursor_pointer()
                    .relative()
                    .w_full()
                    .py(self.u(TAB_PAD))
                    .border_b_1()
                    .border_color(hex(pal.border_dim))
                    .bg(bg)
                    .hover(|h| h.bg(hex(pal.btn_bg)))
                    .flex()
                    .flex_col()
                    .items_center()
                    .gap(self.u(TAB_GAP))
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.dock.click_strip_tab(panel);
                        this.save_dock();
                        cx.notify();
                    }))
                    .child(icon(panel_icon(panel), TAB_ICON * s, ink))
                    .children(named.then(|| turned_tab_name(panel.title(), s, ink, is_left).0))
                    .children(mark),
            );
        }

        strip.into_any_element()
    }

    fn render_bottom_bar(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let s = self.s();
        let bot_panels = self.dock.edge_panels(DockEdge::Bottom);
        let bot_folded = self.dock.folded[DockEdge::Bottom.index()];

        let mut bot_tabs = div()
            .flex_none()
            .h_full()
            .pl(self.u(SIDE_STRIP_W))
            .flex()
            .items_center();

        for (idx, panel) in bot_panels.into_iter().enumerate() {
            let showing = !bot_folded && self.dock.is_panel_visible(panel);
            let ink = if showing { pal.ink(pal.amber) } else { pal.dim };
            bot_tabs = bot_tabs.child(
                div()
                    .id(("bot-tab", idx))
                    .cursor_pointer()
                    .relative()
                    .h_full()
                    .px(self.u(10.0))
                    .border_r_1()
                    .border_color(hex(pal.border_dim))
                    .bg(if showing { pal.tinted(pal.amber, 0x22) } else { hex(pal.panel) })
                    .hover(|h| h.bg(hex(pal.btn_bg)))
                    .flex()
                    .items_center()
                    .gap(self.u(5.0))
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.dock.click_strip_tab(panel);
                        this.save_dock();
                        cx.notify();
                    }))
                    .when(showing, |d| {
                        d.child(
                            div()
                                .absolute()
                                .top_0()
                                .left_0()
                                .right_0()
                                .h(px(2.0))
                                .bg(hex(pal.amber)),
                        )
                    })
                    .child(icon(panel_icon(panel), 13.0 * s, ink))
                    .child(
                        div()
                            .text_size(self.u(10.5))
                            .font_weight(FontWeight::BOLD)
                            .text_color(hex(ink))
                            .child(panel.title()),
                    ),
            );
        }

        let center_hint = if let Some(ref msg) = self.toast {
            div()
                .flex()
                .items_center()
                .gap(self.u(5.0))
                .text_color(hex(pal.ink(pal.green)))
                .font_weight(FontWeight::BOLD)
                .child(icon(Icon::Check, 12.0 * s, pal.ink(pal.green)))
                .child(msg.clone())
        } else if let Some(DragKind::CarryPanel { panel, cur_x, cur_y, moving: true, .. }) = self.drag {
            let zone = self.drop_zone_for(cur_x, cur_y);
            div()
                .text_color(hex(pal.ink(pal.amber)))
                .font_weight(FontWeight::SEMIBOLD)
                .child(format!("Release to {}: {}", zone.label(), panel.title()))
        } else {
            div()
                .text_color(hex(pal.dim))
                .truncate()
                .child("Drag any panel title to dock/float · Drag borders to resize · T theme · Tab switch · ↑↓ walk · Y copy")
        };

        div()
            .flex_none()
            .h(self.u(BOTTOM_BAR_H))
            .bg(hex(pal.panel))
            .border_t_1()
            .border_color(hex(pal.border))
            .flex()
            .items_center()
            .justify_between()
            .text_size(self.u(11.0))
            .child(bot_tabs)
            .child(
                div()
                    .flex_1()
                    .min_w_0()
                    .px(self.u(12.0))
                    .overflow_hidden()
                    .child(center_hint),
            )
            .child(
                div()
                    .flex_none()
                    .pr(self.u(12.0))
                    .flex()
                    .items_center()
                    .gap(self.u(10.0))
                    .text_color(hex(pal.dim))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(self.u(4.0))
                            .child(icon(Icon::Eye, 11.0 * s, pal.dim))
                            .child(format!(
                                "{} leases · {} tasks · {} evid",
                                self.snapshot.total_leases,
                                self.snapshot.total_tasks,
                                self.snapshot.total_evidence
                            )),
                    )
                    .child(
                        div()
                            .id("btn-ui-scale")
                            .cursor_pointer()
                            .px(self.u(6.0))
                            .py(self.u(1.5))
                            .rounded(self.u(4.0))
                            .bg(hex(pal.btn_bg))
                            .border_1()
                            .border_color(hex(pal.border))
                            .hover(|h| h.bg(hex(pal.btn_hover)))
                            .flex()
                            .items_center()
                            .gap(self.u(4.0))
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.dock.cycle_ui_scale();
                                this.save_dock();
                                let lbl = this.dock.scale_label();
                                this.flash_toast(format!("UI scale: {}", lbl), cx);
                            }))
                            .child(div().text_size(self.u(9.5)).text_color(hex(pal.dim)).child("UI"))
                            .child(
                                div()
                                    .font_family(FONT_MONO)
                                    .text_size(self.u(10.5))
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(hex(pal.fg))
                                    .child(self.dock.scale_label()),
                            ),
                    )
                    .child(
                        div()
                            .font_family(FONT_MONO)
                            .text_size(self.u(10.5))
                            .child(self.snapshot.captured_at.clone()),
                    ),
            )
            .into_any_element()
    }

    /// 30px Panel Title Row: tabs + drag handle + Split / Move Edge / Float / Max / Close tools.
    fn render_panel_title_row(
        &self,
        tabs: &[PanelId],
        active: PanelId,
        pal: &ThemePalette,
        is_float: bool,
        float_origin: Option<(f32, f32)>,
        id_salt: usize,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let s = self.s();
        let can_split = tabs.len() > 1 && !is_float;
        let is_max = self.dock.maximised == Some(active);

        let mut tabs_row = div().h_full().flex_1().min_w_0().flex().items_center().overflow_hidden();
        for (t_idx, &p) in tabs.iter().enumerate() {
            let on = p == active;
            let fg = if on { pal.fg } else { pal.dim };
            let tab_el = div()
                .id(("ptitle-tab", id_salt * 16 + t_idx))
                .cursor_pointer()
                .relative()
                .h_full()
                .px(self.u(10.0))
                .border_r_1()
                .border_color(hex(pal.border))
                .bg(if on { hex(pal.panel) } else { hex(pal.chassis) })
                .when(!on, |d| d.hover(|h| h.bg(hex(pal.btn_bg))))
                .flex()
                .items_center()
                .gap(self.u(6.0))
                .when(on, |d| {
                    d.child(
                        div()
                            .absolute()
                            .top_0()
                            .left_0()
                            .right_0()
                            .h(px(2.0))
                            .bg(hex(pal.amber)),
                    )
                })
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(move |this, ev: &gpui::MouseDownEvent, _, cx| {
                        cx.stop_propagation();
                        if ev.click_count >= 2 && on {
                            this.dock.toggle_maximise(p);
                            this.save_dock();
                            cx.notify();
                            return;
                        }
                        if !on {
                            this.dock.reveal_panel(p);
                            this.save_dock();
                            cx.notify();
                            return;
                        }
                        let mx: f32 = ev.position.x.into();
                        let my: f32 = ev.position.y.into();
                        if let Some((ox, oy)) = float_origin {
                            this.drag = Some(DragKind::MoveFloat {
                                panel: p,
                                start_x: mx,
                                start_y: my,
                                orig_x: ox,
                                orig_y: oy,
                            });
                        } else {
                            this.drag = Some(DragKind::CarryPanel {
                                panel: p,
                                start_x: mx,
                                start_y: my,
                                cur_x: mx,
                                cur_y: my,
                                moving: false,
                            });
                        }
                    }),
                )
                .child(icon(panel_icon(p), 13.0 * s, if on { pal.ink(pal.amber) } else { pal.dim }))
                .child(
                    div()
                        .text_size(self.u(11.0))
                        .font_weight(FontWeight::BOLD)
                        .text_color(hex(fg))
                        .whitespace_nowrap()
                        .child(if p == PanelId::DocViewer {
                            self.open_doc
                                .as_ref()
                                .map(|d| format!("PLAN: {}", d.title))
                                .unwrap_or_else(|| p.title().to_string())
                        } else {
                            p.title().to_string()
                        }),
                );
            tabs_row = tabs_row.child(tab_el);
        }

        let tool_btn = |btn_id: (&'static str, usize),
                        ic: Icon,
                        lit: bool,
                        enabled: bool,
                        on_press: Box<dyn Fn(&mut Self, &mut Context<Self>) + 'static>| {
            let fg = if !enabled {
                pal.faint
            } else if lit {
                if pal.strong() { pal.on_accent } else { pal.ink(pal.amber) }
            } else {
                pal.dim
            };
            let bg = if lit {
                if pal.strong() { hex(pal.amber) } else { pal.tinted(pal.amber, 0x2e) }
            } else {
                hex(pal.btn_bg)
            };
            div()
                .id(btn_id)
                .when(enabled, |d| d.cursor_pointer().hover(|h| h.bg(hex(pal.btn_hover))))
                .w(self.u(23.0))
                .h(self.u(20.0))
                .rounded(self.u(3.5))
                .bg(bg)
                .border_1()
                .border_color(hex(if lit { pal.amber } else { pal.border_dim }))
                .flex()
                .items_center()
                .justify_center()
                .on_mouse_down(MouseButton::Left, cx.listener(|_, _, _, cx| cx.stop_propagation()))
                .when(enabled, |d| {
                    d.on_click(cx.listener(move |this, _, _, cx| {
                        cx.stop_propagation();
                        on_press(this, cx);
                    }))
                })
                .child(icon(ic, 12.0 * s, fg))
        };

        let tools = div()
            .flex_none()
            .pr(self.u(6.0))
            .flex()
            .items_center()
            .gap(self.u(3.0))
            .child(tool_btn(
                ("t-split", id_salt),
                Icon::Splitv,
                false,
                can_split,
                Box::new(move |this, cx| {
                    if this.dock.split_panel(active) {
                        this.save_dock();
                        this.flash_toast(format!("Split {} into its own panel", active.title()), cx);
                    }
                }),
            ))
            .child(tool_btn(
                ("t-move", id_salt),
                Icon::MoveEdge,
                false,
                !is_float && !is_max,
                Box::new(move |this, cx| {
                    this.dock.cycle_edge(active);
                    this.save_dock();
                    if let Some((e, _)) = this.dock.find_panel_edge(active) {
                        this.flash_toast(format!("Moved {} to {}", active.title(), e.label()), cx);
                    }
                }),
            ))
            .child(tool_btn(
                ("t-float", id_salt),
                Icon::Float,
                is_float,
                true,
                Box::new(move |this, cx| {
                    this.dock.toggle_float(active);
                    this.save_dock();
                    cx.notify();
                }),
            ))
            .child(tool_btn(
                ("t-max", id_salt),
                Icon::Max,
                is_max,
                true,
                Box::new(move |this, cx| {
                    this.dock.toggle_maximise(active);
                    this.save_dock();
                    cx.notify();
                }),
            ))
            .child(tool_btn(
                ("t-close", id_salt),
                Icon::Close,
                false,
                true,
                Box::new(move |this, cx| {
                    this.dock.fold_or_close(active);
                    this.save_dock();
                    cx.notify();
                }),
            ));

        div()
            .flex_none()
            .w_full()
            .h(self.u(TITLE_ROW_H))
            .bg(hex(pal.chassis))
            .border_b_1()
            .border_color(hex(pal.border))
            .flex()
            .items_center()
            .justify_between()
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(move |this, ev: &gpui::MouseDownEvent, _, cx| {
                    if ev.click_count >= 2 {
                        this.dock.toggle_maximise(active);
                        this.save_dock();
                        cx.notify();
                        return;
                    }
                    let mx: f32 = ev.position.x.into();
                    let my: f32 = ev.position.y.into();
                    if let Some((ox, oy)) = float_origin {
                        this.drag = Some(DragKind::MoveFloat {
                            panel: active,
                            start_x: mx,
                            start_y: my,
                            orig_x: ox,
                            orig_y: oy,
                        });
                    } else {
                        this.drag = Some(DragKind::CarryPanel {
                            panel: active,
                            start_x: mx,
                            start_y: my,
                            cur_x: mx,
                            cur_y: my,
                            moving: false,
                        });
                    }
                }),
            )
            .child(tabs_row)
            .child(tools)
            .into_any_element()
    }

    fn render_edge_pane(
        &self,
        edge: DockEdge,
        pal: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> Option<AnyElement> {
        let ei = edge.index();
        if self.dock.folded[ei] || self.dock.edges[ei].is_empty() {
            return None;
        }
        let cells = &self.dock.edges[ei];
        let is_horizontal = edge == DockEdge::Bottom;
        let size_px = self.dock.edge_sizes[ei];

        let mut container = div()
            .flex_none()
            .when(is_horizontal, |d| {
                d.w_full()
                    .h(px(size_px))
                    .border_t_1()
                    .border_color(hex(pal.border))
                    .flex()
                    .flex_row()
            })
            .when(!is_horizontal, |d| {
                d.w(px(size_px))
                    .h_full()
                    .when(edge == DockEdge::Left, |x| x.border_r_1().border_color(hex(pal.border)))
                    .when(edge == DockEdge::Right, |x| x.border_l_1().border_color(hex(pal.border)))
                    .flex()
                    .flex_col()
            })
            .bg(hex(pal.panel))
            .overflow_hidden();

        for (c_idx, cell) in cells.iter().enumerate() {
            if c_idx > 0 {
                let prev_share = cells[c_idx - 1].share;
                let cur_share = cell.share;
                let split_handle = div()
                    .id(("split-handle", ei * 16 + c_idx))
                    .flex_none()
                    .bg(hex(pal.border))
                    .hover(|h| h.bg(hex(pal.amber)))
                    .when(is_horizontal, |d| d.w(px(4.0)).h_full().cursor_col_resize())
                    .when(!is_horizontal, |d| d.h(px(4.0)).w_full().cursor_row_resize())
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(move |this, ev: &gpui::MouseDownEvent, _, _| {
                            let pos = if is_horizontal {
                                f32::from(ev.position.x)
                            } else {
                                f32::from(ev.position.y)
                            };
                            this.drag = Some(DragKind::ResizeSplit {
                                edge,
                                cell_idx: c_idx - 1,
                                start_px: pos,
                                start_a: prev_share,
                                start_b: cur_share,
                            });
                        }),
                    );
                container = container.child(split_handle);
            }

            let cell_el = self.render_dock_cell(cell, pal, ei * 100 + c_idx, cx);
            container = container.child(cell_el);
        }

        Some(container.into_any_element())
    }

    fn render_dock_cell(
        &self,
        cell: &DockCell,
        pal: &ThemePalette,
        id_salt: usize,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let mut cell_div = div()
            .flex_grow(cell.share.max(0.1))
            .flex_shrink(1.0)
            .min_w_0()
            .min_h_0()
            .bg(hex(pal.panel))
            .flex()
            .flex_col()
            .overflow_hidden()
            .child(self.render_panel_title_row(
                &cell.tabs,
                cell.active,
                pal,
                false,
                None,
                id_salt,
                cx,
            ))
            .child(self.render_panel_body(cell.active, pal, cx));

        cell_div.style().flex_basis = Some(px(0.0).into());
        cell_div.into_any_element()
    }

    fn render_edge_resize_handle(
        &self,
        edge: DockEdge,
        pal: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> Option<AnyElement> {
        let ei = edge.index();
        if self.dock.folded[ei] || self.dock.edges[ei].is_empty() {
            return None;
        }
        let is_horizontal = edge == DockEdge::Bottom;
        let cur_size = self.dock.edge_sizes[ei];
        Some(
            div()
                .id(("edge-resize", ei))
                .flex_none()
                .bg(hex(pal.border_dim))
                .hover(|h| h.bg(hex(pal.amber)))
                .when(is_horizontal, |d| d.h(px(4.0)).w_full().cursor_row_resize())
                .when(!is_horizontal, |d| d.w(px(4.0)).h_full().cursor_col_resize())
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(move |this, ev: &gpui::MouseDownEvent, _, cx| {
                        if ev.click_count >= 2 {
                            this.dock.folded[ei] = true;
                            this.save_dock();
                            this.flash_toast(
                                format!("Folded {} edge — click its tab to reopen", edge.label()),
                                cx,
                            );
                            return;
                        }
                        let start_px = if is_horizontal {
                            f32::from(ev.position.y)
                        } else {
                            f32::from(ev.position.x)
                        };
                        this.drag = Some(DragKind::ResizeEdge {
                            edge,
                            start_px,
                            start_size: cur_size,
                        });
                    }),
                )
                .into_any_element(),
        )
    }

    fn render_panel_body(&self, panel: PanelId, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        match panel {
            PanelId::Reader => self.render_reader_panel(pal, cx),
            PanelId::DocViewer => self.render_doc_panel(pal, cx),
            PanelId::Facts => self.render_facts_panel(pal, cx),
        }
    }

    // =========================================================================
    // CENTRE PANEL: TREEMAIL x THREAD DESK
    // =========================================================================

    fn render_stage_pipeline(&self, strip: &ThreadStrip, pal: &ThemePalette, compact: bool) -> AnyElement {
        let s = self.s();
        let mut stages_row = div().flex().items_center().gap(self.u(3.5));
        for (idx, st) in strip.stages.iter().enumerate() {
            let (bg, fg, border) = stage_colors(st.state, pal);
            let txt = if compact {
                format!("{}: {}", st.key, st.label)
            } else {
                format!("{} · {}", st.key, st.label)
            };
            stages_row = stages_row.child(
                div()
                    .px(self.u(6.0))
                    .py(self.u(1.5))
                    .rounded(px(999.0))
                    .bg(bg)
                    .border_1()
                    .border_color(hex(border))
                    .text_color(hex(fg))
                    .text_size(px(9.5 * s))
                    .font_weight(FontWeight::BOLD)
                    .whitespace_nowrap()
                    .child(txt),
            );
            if idx + 1 < strip.stages.len() {
                stages_row = stages_row.child(
                    div()
                        .text_size(px(9.5 * s))
                        .text_color(hex(pal.faint))
                        .child("→"),
                );
            }
        }
        stages_row.into_any_element()
    }

    fn render_strip(
        &self,
        strip: &ThreadStrip,
        strip_idx: usize,
        pal: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let s = self.s();
        let folded = self.folded_strips.contains(&strip.id);
        let strip_id_toggle = strip.id.clone();
        let tone_c = pal.ink(tone_color(strip.status_tone, pal));
        let show_project = self.snapshot.selected_workspace_id.is_none() && !self.demo_mode;

        let mut markers = div()
            .flex_shrink_0()
            .flex()
            .items_center()
            .justify_end()
            .gap(self.u(5.0));

        if let Some(first_doc) = strip.doc_links.first() {
            let doc_clone = first_doc.clone();
            let doc_count = strip.doc_links.len();
            let lbl = if doc_count == 1 {
                first_doc.display_short()
            } else {
                format!("{} docs", doc_count)
            };
            let ink = pal.ink(pal.cyan);
            markers = markers.child(
                div()
                    .id(("strip-doc", strip_idx))
                    .cursor_pointer()
                    .px(self.u(6.0))
                    .py(self.u(1.0))
                    .rounded(self.u(4.0))
                    .bg(pal.tinted(pal.cyan, 0x24))
                    .border_1()
                    .border_color(tint(pal.cyan, 0x80))
                    .flex()
                    .items_center()
                    .gap(self.u(4.0))
                    .text_color(hex(ink))
                    .text_size(self.u(10.0))
                    .font_weight(FontWeight::SEMIBOLD)
                    .hover(|h| h.bg(pal.tinted(pal.cyan, 0x42)).underline())
                    .on_click(cx.listener(move |this, _, _, cx| {
                        cx.stop_propagation();
                        this.open_doc_link(&doc_clone, false, cx);
                    }))
                    .max_w(self.u(150.0))
                    .child(icon(Icon::Doc, 11.0 * s, ink))
                    .child(div().truncate().child(lbl)),
            );
        }

        if strip.lease_count > 0 {
            let ink = pal.ink(pal.amber);
            markers = markers.child(
                div()
                    .px(self.u(6.0))
                    .py(self.u(1.0))
                    .rounded(self.u(4.0))
                    .bg(pal.tinted(pal.amber, 0x24))
                    .flex()
                    .items_center()
                    .gap(self.u(3.0))
                    .text_color(hex(ink))
                    .text_size(self.u(10.0))
                    .font_weight(FontWeight::BOLD)
                    .child(icon(Icon::Lock, 11.0 * s, ink))
                    .child(format!("{}", strip.lease_count)),
            );
        }

        if let Some(ref hb) = strip.handoff_badge {
            let ink = pal.ink(pal.teal);
            markers = markers.child(
                div()
                    .px(self.u(6.0))
                    .py(self.u(1.0))
                    .rounded(self.u(4.0))
                    .bg(pal.tinted(pal.teal, 0x24))
                    .flex()
                    .items_center()
                    .gap(self.u(3.0))
                    .text_color(hex(ink))
                    .text_size(self.u(10.0))
                    .font_weight(FontWeight::SEMIBOLD)
                    .child(icon(Icon::Branch, 11.0 * s, ink))
                    .child(hb.clone()),
            );
        }

        let header = div()
            .id(("strip-hdr", strip_idx))
            .cursor_pointer()
            .px(self.u(12.0))
            .py(self.u(7.0))
            .bg(hex(pal.panel))
            .hover(|h| h.bg(hex(pal.btn_bg)))
            .flex()
            .flex_col()
            .gap(self.u(5.0))
            .on_click(cx.listener(move |this, _, _, cx| {
                this.toggle_fold_strip(&strip_id_toggle, cx);
            }))
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap(self.u(8.0))
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .flex()
                            .items_center()
                            .gap(self.u(6.0))
                            .child(icon(
                                if folded { Icon::ChevRight } else { Icon::ChevDown },
                                13.0 * s,
                                pal.ink(pal.amber),
                            ))
                            .child(
                                div()
                                    .font_weight(FontWeight::BOLD)
                                    .text_size(self.u(12.5))
                                    .text_color(hex(pal.fg))
                                    .truncate()
                                    .child(strip.title.clone()),
                            )
                            .when(show_project, |el| {
                                el.child(
                                    div()
                                        .px(self.u(5.0))
                                        .py(self.u(0.5))
                                        .rounded(self.u(3.0))
                                        .bg(hex(pal.well))
                                        .border_1()
                                        .border_color(hex(pal.border_dim))
                                        .text_size(self.u(9.5))
                                        .text_color(hex(pal.dim))
                                        .whitespace_nowrap()
                                        .child(strip.project_name.clone()),
                                )
                            }),
                    )
                    .child(markers),
            )
            .child(
                div()
                    .pl(self.u(19.0))
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .justify_between()
                    .gap(self.u(6.0))
                    .child(
                        div()
                            .text_size(self.u(11.0))
                            .font_weight(FontWeight::MEDIUM)
                            .text_color(hex(tone_c))
                            .truncate()
                            .child(strip.plain_status.clone()),
                    )
                    .child(self.render_stage_pipeline(strip, pal, true)),
            );

        let mut container = div()
            .flex()
            .flex_col()
            .border_b_1()
            .border_color(hex(pal.border))
            .child(header);

        if !folded {
            let mut tree_well = div().flex().flex_col().bg(hex(pal.well)).py(self.u(4.0));
            let ordered = self.ordered_nodes(strip);
            let total_nodes = ordered.len();
            let depths: Vec<usize> = ordered
                .iter()
                .enumerate()
                .map(|(i, n)| {
                    if i == 0 {
                        0
                    } else {
                        (n.depth as usize).max(1).min(4)
                    }
                })
                .collect();

            let row_h = 26.0 * s;
            let col_w = 16.0 * s;
            let half_h = row_h * 0.5;
            let rail_x = 7.0 * s;
            let rail_col = hex(pal.border_hi);

            for (n_idx, node) in ordered.into_iter().enumerate() {
                let selected = self.selected_node_id.as_deref() == Some(node.id.as_str());
                let node_id_click = node.id.clone();
                let d = depths[n_idx];
                let has_child_below = n_idx + 1 < total_nodes && depths[n_idx + 1] > d;

                // Build seamless vector tree gutter (zero Unicode glyphs, zero gaps between rows)
                let mut gutter = div()
                    .flex_none()
                    .h_full()
                    .flex()
                    .items_center();

                if n_idx == 0 {
                    // Root node dot + downward stem if children follow
                    let dot_col = hex(pal.ink(pal.cyan));
                    gutter = gutter.child(
                        div()
                            .relative()
                            .w(px(col_w))
                            .h_full()
                            .when(total_nodes > 1, |el| {
                                el.child(
                                    div()
                                        .absolute()
                                        .left(px(rail_x))
                                        .top(px(half_h))
                                        .bottom_0()
                                        .w(px(1.0))
                                        .bg(rail_col),
                                )
                            })
                            .child(
                                div()
                                    .absolute()
                                    .left(px(rail_x - 3.0 * s))
                                    .top(px(half_h - 3.5 * s))
                                    .w(px(7.0 * s))
                                    .h(px(7.0 * s))
                                    .rounded(px(99.0))
                                    .bg(dot_col),
                            ),
                    );
                } else {
                    // Ancestor pass-through vertical rails for columns 0..(d - 1)
                    for col in 0..d.saturating_sub(1) {
                        let target_d = col + 1;
                        let mut continues = false;
                        for &fut_d in &depths[n_idx + 1..] {
                            if fut_d < target_d {
                                break;
                            }
                            if fut_d == target_d {
                                continues = true;
                                break;
                            }
                        }
                        gutter = gutter.child(
                            div()
                                .relative()
                                .w(px(col_w))
                                .h_full()
                                .when(continues, |el| {
                                    el.child(
                                        div()
                                            .absolute()
                                            .left(px(rail_x))
                                            .top_0()
                                            .bottom_0()
                                            .w(px(1.0))
                                            .bg(rail_col),
                                    )
                                }),
                        );
                    }

                    // Own connector column (rounded elbow for last sibling, clean T-junction for middle siblings)
                    let mut has_next_sibling = false;
                    for &fut_d in &depths[n_idx + 1..] {
                        if fut_d < d {
                            break;
                        }
                        if fut_d == d {
                            has_next_sibling = true;
                            break;
                        }
                    }

                    let elbow_col = div()
                        .relative()
                        .w(px(col_w + 4.0 * s))
                        .h_full()
                        .when(has_next_sibling, |el| {
                            // Continuous vertical stem + crisp horizontal branch
                            el.child(
                                div()
                                    .absolute()
                                    .left(px(rail_x))
                                    .top_0()
                                    .bottom_0()
                                    .w(px(1.0))
                                    .bg(rail_col),
                            )
                            .child(
                                div()
                                    .absolute()
                                    .left(px(rail_x))
                                    .top(px(half_h - 0.5))
                                    .w(px(col_w - rail_x + 2.0 * s))
                                    .h(px(1.0))
                                    .bg(rail_col),
                            )
                        })
                        .when(!has_next_sibling, |el| {
                            // Smooth rounded L-elbow connecting top rail into horizontal branch
                            el.child(
                                div()
                                    .absolute()
                                    .left(px(rail_x))
                                    .top_0()
                                    .w(px(col_w - rail_x + 2.0 * s))
                                    .h(px(half_h + 0.5))
                                    .border_l_1()
                                    .border_b_1()
                                    .border_color(rail_col)
                                    .rounded_bl(px(5.0 * s)),
                            )
                        });
                    gutter = gutter.child(elbow_col);

                    // Subtle child-branch stub if this node itself has nested children below
                    if has_child_below {
                        gutter = gutter.child(
                            div()
                                .relative()
                                .w(px(8.0 * s))
                                .h_full()
                                .child(
                                    div()
                                        .absolute()
                                        .left(px(2.5 * s))
                                        .top(px(half_h))
                                        .bottom_0()
                                        .w(px(1.0))
                                        .bg(rail_col),
                                )
                                .child(
                                    div()
                                        .absolute()
                                        .left(px(0.5 * s))
                                        .top(px(half_h - 2.5 * s))
                                        .w(px(5.0 * s))
                                        .h(px(5.0 * s))
                                        .rounded(px(99.0))
                                        .bg(rail_col),
                                ),
                        );
                    }
                }

                let a_col = pal.ink(actor_color(node.actor_key, pal));
                let row_id = (strip_idx << 12) | n_idx;

                tree_well = tree_well.child(
                    div()
                        .id(("tree-row", row_id))
                        .cursor_pointer()
                        .h(px(row_h))
                        .px(self.u(12.0))
                        .bg(if selected { pal.selected_bg() } else { hex(pal.well) })
                        .border_l_2()
                        .border_color(if selected { hex(pal.amber) } else { hex(pal.well) })
                        .hover(|h| h.bg(pal.selected_bg()))
                        .flex()
                        .items_center()
                        .justify_between()
                        .gap(self.u(8.0))
                        .font_family(FONT_MONO)
                        .text_size(self.u(11.5))
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.select_node(&node_id_click, cx);
                        }))
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .h_full()
                                .flex()
                                .items_center()
                                .gap(self.u(6.0))
                                .overflow_hidden()
                                .child(gutter)
                                .child(
                                    div()
                                        .w(self.u(86.0))
                                        .flex_shrink_0()
                                        .font_weight(FontWeight::BOLD)
                                        .text_color(hex(a_col))
                                        .truncate()
                                        .child(node.actor.clone()),
                                )
                                .child(render_pill(&node.kind, node.tone, pal, s))
                                .child(
                                    div()
                                        .flex_1()
                                        .min_w_0()
                                        .text_color(hex(pal.fg))
                                        .truncate()
                                        .child(node.headline.clone()),
                                ),
                        )
                        .child({
                            let mut right_el = div()
                                .flex_shrink_0()
                                .flex()
                                .items_center()
                                .gap(self.u(6.0))
                                .text_size(self.u(10.5));

                            if let Some(dl) = node.doc_links.first() {
                                let dl_clone = dl.clone();
                                let exists = dl.resolved_path.is_some();
                                let ink = if exists { pal.ink(pal.cyan) } else { pal.dim };
                                right_el = right_el.child(
                                    div()
                                        .id(("row-doc", row_id))
                                        .cursor_pointer()
                                        .px(self.u(5.0))
                                        .py(self.u(1.0))
                                        .rounded(self.u(4.0))
                                        .bg(pal.tinted(pal.cyan, if exists { 0x22 } else { 0x10 }))
                                        .border_1()
                                        .border_color(tint(pal.cyan, if exists { 0x70 } else { 0x35 }))
                                        .flex()
                                        .items_center()
                                        .gap(self.u(3.0))
                                        .text_color(hex(ink))
                                        .hover(|h| h.bg(pal.tinted(pal.cyan, 0x40)).underline())
                                        .on_click(cx.listener(move |this, _, _, cx| {
                                            cx.stop_propagation();
                                            this.open_doc_link(&dl_clone, false, cx);
                                        }))
                                        .max_w(self.u(140.0))
                                        .child(icon(Icon::Doc, 11.0 * s, ink))
                                        .child(div().truncate().child(dl.display_short())),
                                );
                            }

                            right_el.child(
                                div()
                                    .min_w(self.u(64.0))
                                    .whitespace_nowrap()
                                    .flex()
                                    .justify_end()
                                    .text_color(hex(pal.dim))
                                    .child(node.ts.clone()),
                            )
                        }),
                );
            }
            container = container.child(tree_well);
        }

        container.into_any_element()
    }

    fn render_centre(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        if let Some(max_panel) = self.dock.maximised {
            return div()
                .flex_1()
                .min_w_0()
                .h_full()
                .bg(hex(pal.panel))
                .flex()
                .flex_col()
                .overflow_hidden()
                .child(self.render_panel_title_row(&[max_panel], max_panel, pal, false, None, 900, cx))
                .child(self.render_panel_body(max_panel, pal, cx))
                .into_any_element();
        }

        let visible = self.visible_strips();
        let s = self.s();
        let all_folded = !visible.is_empty() && visible.iter().all(|st| self.folded_strips.contains(&st.id));
        let all_ids: Vec<String> = visible.iter().map(|st| st.id.clone()).collect();

        // 30px aligned Thread Desk title & sort toolbar (matches docked panel title rows!)
        let desk_bar = div()
            .flex_none()
            .h(self.u(TITLE_ROW_H))
            .px(self.u(10.0))
            .bg(hex(pal.chassis))
            .border_b_1()
            .border_color(hex(pal.border))
            .flex()
            .items_center()
            .justify_between()
            .gap(self.u(8.0))
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(self.u(6.0))
                    .child(icon(Icon::Sift, 12.5 * s, pal.ink(pal.amber)))
                    .child(
                        div()
                            .text_size(self.u(11.0))
                            .font_weight(FontWeight::BOLD)
                            .text_color(hex(pal.fg))
                            .child("THREAD DESK"),
                    )
                    .child(
                        div()
                            .px(self.u(5.0))
                            .py(px(1.0))
                            .rounded(self.u(3.5))
                            .bg(hex(pal.well))
                            .border_1()
                            .border_color(hex(pal.border_dim))
                            .font_family(FONT_MONO)
                            .text_size(self.u(9.5))
                            .text_color(hex(pal.dim))
                            .child(format!("{}", visible.len())),
                    ),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(self.u(4.0))
                    .child(
                        div()
                            .id("btn-sort-menu")
                            .cursor_pointer()
                            .h(self.u(21.0))
                            .px(self.u(7.0))
                            .rounded(self.u(4.0))
                            .bg(if self.sort_menu_open { hex(pal.btn_hover) } else { hex(pal.btn_bg) })
                            .border_1()
                            .border_color(hex(if self.sort_menu_open { pal.amber } else { pal.border_dim }))
                            .hover(|h| h.bg(hex(pal.btn_hover)))
                            .flex()
                            .items_center()
                            .gap(self.u(4.0))
                            .text_size(self.u(10.5))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(hex(pal.fg))
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.theme_menu_open = false;
                                this.sort_menu_open = !this.sort_menu_open;
                                cx.notify();
                            }))
                            .child(icon(Icon::Sort, 11.5 * s, pal.ink(pal.amber)))
                            .child(format!("Sort: {}", self.dock.sort_key.label()))
                            .child(icon(Icon::ChevDown, 10.0 * s, pal.dim)),
                    )
                    .child(
                        div()
                            .id("btn-sort-dir")
                            .cursor_pointer()
                            .h(self.u(21.0))
                            .w(self.u(23.0))
                            .rounded(self.u(4.0))
                            .bg(hex(pal.btn_bg))
                            .border_1()
                            .border_color(hex(pal.border_dim))
                            .hover(|h| h.bg(hex(pal.btn_hover)).border_color(hex(pal.amber)))
                            .flex()
                            .items_center()
                            .justify_center()
                            .on_click(cx.listener(|this, _, _, cx| this.toggle_sort_dir(cx)))
                            .child(icon(
                                if self.dock.sort_desc { Icon::ArrowDown } else { Icon::ArrowUp },
                                12.0 * s,
                                pal.ink(pal.amber),
                            )),
                    )
                    .child(
                        div()
                            .id("btn-fold-all")
                            .cursor_pointer()
                            .h(self.u(21.0))
                            .px(self.u(6.0))
                            .rounded(self.u(4.0))
                            .bg(hex(pal.btn_bg))
                            .border_1()
                            .border_color(hex(pal.border_dim))
                            .hover(|h| h.bg(hex(pal.btn_hover)))
                            .flex()
                            .items_center()
                            .gap(self.u(3.0))
                            .text_size(self.u(10.0))
                            .text_color(hex(pal.dim))
                            .on_click(cx.listener(move |this, _, _, cx| {
                                if all_folded {
                                    this.folded_strips.clear();
                                } else {
                                    for id in &all_ids {
                                        this.folded_strips.insert(id.clone());
                                    }
                                }
                                cx.notify();
                            }))
                            .child(icon(
                                if all_folded { Icon::ChevDown } else { Icon::ChevRight },
                                11.0 * s,
                                pal.dim,
                            ))
                            .child(if all_folded { "Expand" } else { "Fold" }),
                    ),
            );

        let mut board = div()
            .id("desk-board")
            .flex_1()
            .min_w_0()
            .min_h_0()
            .bg(hex(pal.well))
            .overflow_y_scroll()
            .flex()
            .flex_col();

        if let Some(ref err) = self.snapshot.db_error {
            board = board.child(
                div()
                    .m(self.u(16.0))
                    .p(self.u(14.0))
                    .rounded(self.u(6.0))
                    .bg(pal.tinted(pal.alert, 0x22))
                    .border_1()
                    .border_color(hex(pal.alert))
                    .text_color(hex(pal.ink(pal.alert)))
                    .text_size(self.u(12.0))
                    .child(format!("Read-only DB error: {}", err)),
            );
        } else if visible.is_empty() {
            board = board.child(
                div()
                    .flex_1()
                    .p(self.u(28.0))
                    .flex()
                    .flex_col()
                    .items_center()
                    .justify_center()
                    .gap(self.u(8.0))
                    .text_color(hex(pal.dim))
                    .child(
                        div()
                            .text_size(self.u(13.0))
                            .font_weight(FontWeight::SEMIBOLD)
                            .child("No matching threads in this view."),
                    )
                    .child(
                        div()
                            .text_size(self.u(11.5))
                            .child("Switch workspace, pick 'All', or click 'Demo' in the top bar."),
                    ),
            );
        } else {
            for (idx, strip) in visible.iter().enumerate() {
                board = board.child(self.render_strip(strip, idx, pal, cx));
            }
        }

        div()
            .flex_1()
            .min_w_0()
            .min_h_0()
            .flex()
            .flex_col()
            .overflow_hidden()
            .child(desk_bar)
            .child(board)
            .into_any_element()
    }

    // =========================================================================
    // DOCKABLE PANEL 1: THREAD READER
    // =========================================================================

    fn render_reader_panel(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let s = self.s();
        let Some((strip, node)) = self.current_selection() else {
            return div()
                .flex_1()
                .flex()
                .items_center()
                .justify_center()
                .p(self.u(24.0))
                .text_size(self.u(12.0))
                .text_color(hex(pal.dim))
                .child("Select any thread row in the Thread Desk to inspect it here.")
                .into_any_element();
        };

        let cli_copy = node.cli_hint.clone();

        let diff_el = if !node.diff_lines.is_empty() {
            let mut box_el = div()
                .rounded(self.u(6.0))
                .bg(hex(pal.well))
                .border_1()
                .border_color(hex(pal.border))
                .overflow_hidden()
                .flex()
                .flex_col()
                .font_family(FONT_MONO)
                .text_size(self.u(11.0));

            if let Some(ref hdr) = node.diff_header {
                box_el = box_el.child(
                    div()
                        .px(self.u(10.0))
                        .py(self.u(5.0))
                        .bg(hex(pal.drawer))
                        .border_b_1()
                        .border_color(hex(pal.border))
                        .text_color(hex(pal.dim))
                        .font_weight(FontWeight::SEMIBOLD)
                        .truncate()
                        .child(hdr.clone()),
                );
            }

            let mut lines_box = div().p(self.u(8.0)).flex().flex_col().gap(px(1.5));
            for dl in &node.diff_lines {
                let (fg, bg) = match dl.kind {
                    DiffLineKind::Add => (hex(pal.ink(pal.green)), pal.tinted(pal.green, 0x20)),
                    DiffLineKind::Del => (hex(pal.ink(pal.alert)), pal.tinted(pal.alert, 0x20)),
                    DiffLineKind::Hunk => (hex(pal.ink(pal.cyan)), hex(pal.well)),
                    DiffLineKind::Context => (hex(pal.dim), hex(pal.well)),
                };
                lines_box = lines_box.child(
                    div()
                        .px(self.u(4.0))
                        .py(px(1.0))
                        .rounded(px(2.0))
                        .bg(bg)
                        .text_color(fg)
                        .child(dl.text.clone()),
                );
            }
            Some(box_el.child(lines_box))
        } else {
            None
        };

        let digest_el = node.digest.as_ref().map(|dig| {
            let hdr_col = if dig.is_split { pal.ink(pal.alert) } else { pal.ink(pal.green) };
            let mut dbox = div()
                .rounded(self.u(6.0))
                .bg(hex(pal.drawer))
                .border_1()
                .border_color(hex(if dig.is_split { pal.alert } else { pal.border }))
                .p(self.u(11.0))
                .flex()
                .flex_col()
                .gap(self.u(8.0))
                .text_size(self.u(11.5));

            dbox = dbox.child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .font_weight(FontWeight::BOLD)
                            .text_color(hex(hdr_col))
                            .child(format!("DISAGREEMENT DIGEST · {}", dig.outcome)),
                    )
                    .child(div().text_color(hex(pal.dim)).child(dig.spread.clone())),
            );

            if let Some(ref hs) = dig.hotspot {
                dbox = dbox.child(
                    div()
                        .px(self.u(8.0))
                        .py(self.u(4.0))
                        .rounded(self.u(4.0))
                        .bg(pal.tinted(pal.amber, 0x20))
                        .text_color(hex(pal.ink(pal.amber)))
                        .font_family(FONT_MONO)
                        .text_size(self.u(11.0))
                        .child(format!("Convergent hotspot: {}", hs)),
                );
            }

            for r in &dig.rows {
                let is_blocker = r.severity.eq_ignore_ascii_case("blocker")
                    || r.severity.eq_ignore_ascii_case("critical")
                    || r.verdict.contains("changes")
                    || r.verdict.contains("reject");
                let v_col = if is_blocker { pal.ink(pal.alert) } else { pal.ink(pal.green) };
                dbox = dbox.child(
                    div()
                        .p(self.u(8.0))
                        .rounded(self.u(5.0))
                        .bg(hex(pal.well))
                        .border_1()
                        .border_color(hex(pal.border_dim))
                        .flex()
                        .flex_col()
                        .gap(self.u(3.0))
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .justify_between()
                                .child(
                                    div()
                                        .text_color(hex(pal.ink(actor_color(r.actor_key, pal))))
                                        .font_weight(FontWeight::BOLD)
                                        .child(r.reviewer.clone()),
                                )
                                .child(
                                    div()
                                        .text_color(hex(v_col))
                                        .font_weight(FontWeight::BOLD)
                                        .child(format!(
                                            "{} ({} · {:.0}%)",
                                            r.verdict,
                                            r.severity,
                                            r.confidence * 100.0
                                        )),
                                ),
                        )
                        .when(!r.note.is_empty(), |el| {
                            el.child(
                                div()
                                    .text_size(self.u(11.0))
                                    .text_color(hex(pal.dim))
                                    .child(r.note.clone()),
                            )
                        }),
                );
            }
            dbox
        });

        let ev_el = node.evidence.as_ref().map(|ev| {
            let acc = pal.ink(pal.amber);
            div()
                .rounded(self.u(6.0))
                .bg(hex(pal.well))
                .border_1()
                .border_color(hex(pal.border))
                .overflow_hidden()
                .flex()
                .flex_col()
                .child(
                    div()
                        .px(self.u(10.0))
                        .py(self.u(6.0))
                        .bg(hex(pal.drawer))
                        .border_b_1()
                        .border_color(hex(pal.border))
                        .flex()
                        .items_center()
                        .justify_between()
                        .text_size(self.u(11.0))
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .gap(self.u(5.0))
                                .text_color(hex(acc))
                                .font_weight(FontWeight::BOLD)
                                .truncate()
                                .child(icon(Icon::Paperclip, 12.0 * s, acc))
                                .child(format!("{} · {}", ev.id, ev.title)),
                        )
                        .child(
                            div()
                                .font_family(FONT_MONO)
                                .text_size(self.u(10.5))
                                .text_color(hex(pal.dim))
                                .whitespace_nowrap()
                                .child(format!("{} · {}L", ev.os, ev.line_count)),
                        ),
                )
                .child(
                    div()
                        .p(self.u(10.0))
                        .font_family(FONT_MONO)
                        .text_size(self.u(11.0))
                        .text_color(hex(pal.fg))
                        .child(ev.content_preview.clone()),
                )
        });

        let mut combined_docs: Vec<DocLink> = node.doc_links.clone();
        for dl in &strip.doc_links {
            if !combined_docs
                .iter()
                .any(|x| x.raw_ref.eq_ignore_ascii_case(&dl.raw_ref))
            {
                combined_docs.push(dl.clone());
            }
        }

        let body_blocks = parse_markdown(&node.body);

        // Read-only Proof & Timeline card (assurance, worker check, peer review, contradictions)
        let proof_el = strip.proof.as_ref().map(|p| {
            let has_contra = !p.contradictions.is_empty();
            let border_col = if has_contra {
                pal.alert
            } else if p.assurance_level == "verified" && p.in_current_head != Some(false) {
                pal.green
            } else if p.assurance_level == "claimed" || p.in_current_head == Some(false) {
                pal.amber
            } else {
                pal.border
            };

            let (assure_lbl, assure_tone) = if p.assurance_level == "verified" {
                let sha_short = p
                    .verified_sha
                    .as_deref()
                    .map(|sh| sh.chars().take(7).collect::<String>())
                    .unwrap_or_else(|| "sha".into());
                if p.in_current_head == Some(false) {
                    (format!("VERIFIED @{} (off-HEAD)", sha_short), Tone::Warn)
                } else if p.in_current_head.is_none() {
                    (format!("VERIFIED @{} · HEAD?", sha_short), Tone::Info)
                } else {
                    (format!("VERIFIED @{}", sha_short), Tone::Ok)
                }
            } else if p.assurance_level == "claimed" {
                ("CLAIMED (unverified)".into(), Tone::Warn)
            } else if has_contra {
                ("BLOCKED BY CONTRADICTION".into(), Tone::Err)
            } else {
                (p.temporal_bucket.to_ascii_uppercase(), Tone::Muted)
            };

            let mut pbox = div()
                .w_full()
                .min_w_0()
                .p(self.u(10.0))
                .rounded(self.u(6.0))
                .bg(hex(pal.drawer))
                .border_1()
                .border_color(hex(border_col))
                .flex()
                .flex_col()
                .gap(self.u(6.0))
                .text_size(self.u(11.0));

            let mut top_row = div()
                .flex()
                .flex_wrap()
                .items_center()
                .justify_between()
                .gap(self.u(6.0))
                .child(
                    div()
                        .flex()
                        .items_center()
                        .gap(self.u(6.0))
                        .child(
                            div()
                                .text_size(self.u(10.0))
                                .font_weight(FontWeight::BOLD)
                                .text_color(hex(pal.dim))
                                .child("PROOF & TIMELINE"),
                        )
                        .child(render_pill(&assure_lbl, assure_tone, pal, s)),
                );

            let meta_right = if let Some(ref who) = p.claimed_by {
                if let Some(ref when) = p.completed_at {
                    format!("{} · {}", who, when)
                } else {
                    format!("owner: {}", who)
                }
            } else if p.hours_behind >= 1.0 {
                format!("{:.0}h behind workspace", p.hours_behind)
            } else {
                format!("bucket: {}", p.temporal_bucket)
            };
            top_row = top_row.child(
                div()
                    .font_family(FONT_MONO)
                    .text_size(self.u(10.0))
                    .text_color(hex(pal.dim))
                    .child(meta_right),
            );
            pbox = pbox.child(top_row);

            // Automated check row
            let check_text = match p.check_status.as_deref() {
                Some(st) => {
                    let cmd = p.check_command.as_deref().unwrap_or("worker check");
                    let ec = p.check_exit_code.map(|c| format!(" · exit {}", c)).unwrap_or_default();
                    let head_tag = match p.in_current_head {
                        Some(true) => " · in HEAD",
                        Some(false) => " · NOT in current HEAD",
                        None => " · HEAD unknown",
                    };
                    let tests_tag = if p.tests_touched { " · ⚠ tests modified in diff" } else { "" };
                    format!("{}{} · `{}`{}{}", st.to_ascii_uppercase(), ec, cmd, head_tag, tests_tag)
                }
                None => "None (no worker verification run)".into(),
            };
            let check_col = match p.check_status.as_deref() {
                Some("passed") if p.in_current_head != Some(false) && !p.tests_touched => pal.ink(pal.green),
                Some("passed") => pal.ink(pal.amber),
                Some("failed") | Some("timeout") | Some("error") => pal.ink(pal.alert),
                _ => pal.dim,
            };
            pbox = pbox.child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap(self.u(5.0))
                    .child(div().font_weight(FontWeight::SEMIBOLD).text_color(hex(pal.dim)).child("Check:"))
                    .child(div().font_family(FONT_MONO).text_size(self.u(10.5)).text_color(hex(check_col)).child(check_text)),
            );

            // Orthogonal independent peer review row
            let peer_text = match p.peer_verdict.as_deref() {
                Some(v) => format!(
                    "{} by {}",
                    v.to_ascii_uppercase(),
                    p.peer_reviewer.as_deref().unwrap_or("peer")
                ),
                None => "None".into(),
            };
            let peer_col = match p.peer_verdict.as_deref() {
                Some("approve") | Some("approve_with_comments") => pal.ink(pal.green),
                Some("request_changes") | Some("reject") => pal.ink(pal.alert),
                _ => pal.dim,
            };
            pbox = pbox.child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap(self.u(5.0))
                    .child(div().font_weight(FontWeight::SEMIBOLD).text_color(hex(pal.dim)).child("Peer review:"))
                    .child(div().font_family(FONT_MONO).text_size(self.u(10.5)).text_color(hex(peer_col)).child(peer_text)),
            );

            if has_contra {
                let mut cbox = div()
                    .p(self.u(7.0))
                    .rounded(self.u(4.0))
                    .bg(pal.tinted(pal.alert, 0x20))
                    .border_1()
                    .border_color(tint(pal.alert, 0x88))
                    .flex()
                    .flex_col()
                    .gap(self.u(3.0))
                    .child(
                        div()
                            .text_size(self.u(10.0))
                            .font_weight(FontWeight::BOLD)
                            .text_color(hex(pal.ink(pal.alert)))
                            .child("ACTIVE CONTRADICTIONS (BLOCKS CLOSURE)"),
                    );
                for c in &p.contradictions {
                    cbox = cbox.child(
                        div()
                            .text_size(self.u(10.5))
                            .text_color(hex(pal.fg))
                            .child(format!("• {}", c)),
                    );
                }
                pbox = pbox.child(cbox);
            }

            pbox
        });

        div()
            .flex_1()
            .min_w_0()
            .min_h_0()
            .bg(hex(pal.panel))
            .flex()
            .flex_col()
            .child(
                div()
                    .id("inspector-scroll")
                    .flex_1()
                    .w_full()
                    .min_w_0()
                    .min_h_0()
                    .overflow_y_scroll()
                    .overflow_x_hidden()
                    .px(self.u(18.0))
                    .py(self.u(14.0))
                    .child(
                        div()
                            .w_full()
                            .min_w_0()
                            .flex()
                            .flex_col()
                            .gap(self.u(12.0))
                            .child(
                                div()
                                    .w_full()
                                    .min_w_0()
                                    .flex()
                                    .flex_col()
                                    .gap(self.u(6.0))
                                    .pb(self.u(9.0))
                                    .border_b_1()
                                    .border_color(hex(pal.border))
                                    .child(
                                        div()
                                            .w_full()
                                            .min_w_0()
                                            .flex()
                                            .items_center()
                                            .justify_between()
                                            .gap(self.u(8.0))
                                            .child(
                                                div()
                                                    .flex_1()
                                                    .min_w_0()
                                                    .flex()
                                                    .items_center()
                                                    .gap(self.u(6.0))
                                                    .overflow_hidden()
                                                    .child(render_pill(&node.kind, node.tone, pal, s))
                                                    .child(
                                                        div()
                                                            .flex_shrink_0()
                                                            .font_weight(FontWeight::BOLD)
                                                            .text_size(self.u(12.0))
                                                            .text_color(hex(pal.ink(actor_color(node.actor_key, pal))))
                                                            .child(node.actor.clone()),
                                                    )
                                                    .child(div().flex_shrink_0().text_size(self.u(11.0)).text_color(hex(pal.dim)).child("in"))
                                                    .child(
                                                        div()
                                                            .flex_1()
                                                            .min_w_0()
                                                            .font_weight(FontWeight::SEMIBOLD)
                                                            .text_size(self.u(12.0))
                                                            .text_color(hex(pal.fg))
                                                            .truncate()
                                                            .child(strip.title.clone()),
                                                    ),
                                            )
                                            .child(
                                                div()
                                                    .flex_shrink_0()
                                                    .font_family(FONT_MONO)
                                                    .text_size(self.u(10.5))
                                                    .text_color(hex(pal.dim))
                                                    .whitespace_nowrap()
                                                    .child(node.ts.clone()),
                                            ),
                                    )
                                    .child(
                                        div()
                                            .w_full()
                                            .min_w_0()
                                            .flex()
                                            .flex_wrap()
                                            .items_center()
                                            .justify_between()
                                            .gap(self.u(6.0))
                                            .child(self.render_stage_pipeline(strip, pal, false))
                                            .when_some(strip.branch.clone(), |el, br| {
                                                el.child(
                                                    div()
                                                        .px(self.u(6.0))
                                                        .py(self.u(1.5))
                                                        .rounded(self.u(4.0))
                                                        .bg(hex(pal.well))
                                                        .border_1()
                                                        .border_color(hex(pal.border_dim))
                                                        .flex()
                                                        .items_center()
                                                        .gap(self.u(4.0))
                                                        .font_family(FONT_MONO)
                                                        .text_size(self.u(10.0))
                                                        .text_color(hex(pal.dim))
                                                        .child(icon(Icon::Branch, 11.0 * s, pal.dim))
                                                        .child(br),
                                                )
                                            }),
                                    ),
                            )
                            .child(
                                div()
                                    .w_full()
                                    .min_w_0()
                                    .text_size(self.u(14.0))
                                    .line_height(relative(1.35))
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(hex(pal.fg))
                                    .child(node.headline.clone()),
                            )
                            .children(proof_el)
                            .child(self.render_markdown_blocks(
                                &body_blocks,
                                &strip.workspace_path,
                                pal,
                                50_000,
                                false,
                                cx,
                            ))
                            .when(!combined_docs.is_empty(), |el| {
                                let doc_box = div()
                                    .w_full()
                                    .min_w_0()
                                    .p(self.u(10.0))
                                    .rounded(self.u(6.0))
                                    .bg(hex(pal.drawer))
                                    .border_1()
                                    .border_color(hex(pal.border))
                                    .flex()
                                    .flex_col()
                                    .gap(self.u(6.0))
                                    .child(
                                        div()
                                            .text_size(self.u(10.0))
                                            .font_weight(FontWeight::BOLD)
                                            .text_color(hex(pal.dim))
                                            .child("REFERENCED PLANNING & MARKDOWN DOCS"),
                                    );
                                let mut chips = div().flex().flex_wrap().gap(self.u(6.0));
                                for (d_idx, dl) in combined_docs.iter().take(8).enumerate() {
                                    let dl_clone = dl.clone();
                                    let exists = dl.resolved_path.is_some();
                                    let ink = if exists { pal.ink(pal.cyan) } else { pal.dim };
                                    chips = chips.child(
                                        div()
                                            .id(("insp-doc", d_idx))
                                            .cursor_pointer()
                                            .px(self.u(8.0))
                                            .py(self.u(3.0))
                                            .rounded(self.u(4.0))
                                            .bg(pal.tinted(pal.cyan, if exists { 0x24 } else { 0x10 }))
                                            .border_1()
                                            .border_color(tint(pal.cyan, if exists { 0x77 } else { 0x35 }))
                                            .flex()
                                            .items_center()
                                            .gap(self.u(5.0))
                                            .text_color(hex(ink))
                                            .text_size(self.u(11.0))
                                            .font_weight(FontWeight::SEMIBOLD)
                                            .hover(|h| h.bg(pal.tinted(pal.cyan, 0x42)).underline())
                                            .on_click(cx.listener(move |this, _, _, cx| {
                                                this.open_doc_link(&dl_clone, false, cx);
                                            }))
                                            .child(icon(Icon::Doc, 12.0 * s, ink))
                                            .child(dl.display_relative()),
                                    );
                                }
                                el.child(doc_box.child(chips))
                            })
                            .children(diff_el)
                            .children(digest_el)
                            .children(ev_el),
                    ),
            )
            .child(
                div()
                    .px(self.u(14.0))
                    .py(self.u(8.0))
                    .bg(hex(pal.drawer))
                    .border_t_1()
                    .border_color(hex(pal.border))
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap(self.u(10.0))
                    .child(
                        div()
                            .id("insp-copy-cli")
                            .cursor_pointer()
                            .flex_shrink_0()
                            .px(self.u(9.0))
                            .py(self.u(3.0))
                            .rounded(self.u(4.0))
                            .bg(pal.tinted(pal.amber, 0x28))
                            .border_1()
                            .border_color(tint(pal.amber, 0x80))
                            .flex()
                            .items_center()
                            .gap(self.u(5.0))
                            .text_size(self.u(11.0))
                            .font_weight(FontWeight::BOLD)
                            .text_color(hex(pal.ink(pal.amber)))
                            .hover(|h| h.bg(pal.tinted(pal.amber, 0x44)))
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.copy_text(&cli_copy, cx);
                            }))
                            .child(icon(Icon::Copy, 12.0 * s, pal.ink(pal.amber)))
                            .child("Copy CLI [Y]"),
                    )
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .font_family(FONT_MONO)
                            .text_size(self.u(10.5))
                            .text_color(hex(pal.dim))
                            .truncate()
                            .child(node.cli_hint.clone()),
                    ),
            )
            .into_any_element()
    }

    // =========================================================================
    // DOCKABLE PANEL 2: PLAN / MARKDOWN VIEWER
    // =========================================================================

    fn render_doc_panel(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let s = self.s();
        let Some(ref doc) = self.open_doc else {
            // Show a helpful picker of all docs referenced across current threads!
            let mut all_docs: Vec<DocLink> = Vec::new();
            let mut seen: HashSet<String> = HashSet::new();
            for st in &self.snapshot.strips {
                for dl in &st.doc_links {
                    let k = dl.raw_ref.to_ascii_lowercase();
                    if seen.insert(k) {
                        all_docs.push(dl.clone());
                    }
                }
            }
            let mut list = div()
                .flex_1()
                .p(self.u(18.0))
                .bg(hex(pal.panel))
                .flex()
                .flex_col()
                .gap(self.u(10.0))
                .child(
                    div()
                        .text_size(self.u(12.5))
                        .font_weight(FontWeight::BOLD)
                        .text_color(hex(pal.fg))
                        .child("No planning document open yet"),
                )
                .child(
                    div()
                        .text_size(self.u(11.5))
                        .text_color(hex(pal.dim))
                        .child("Click any doc badge in the Thread Desk, or choose one referenced below:"),
                );
            for (idx, dl) in all_docs.iter().take(12).enumerate() {
                let dl_clone = dl.clone();
                let ink = pal.ink(pal.cyan);
                list = list.child(
                    div()
                        .id(("empty-doc", idx))
                        .cursor_pointer()
                        .px(self.u(10.0))
                        .py(self.u(6.0))
                        .rounded(self.u(5.0))
                        .bg(hex(pal.drawer))
                        .border_1()
                        .border_color(hex(pal.border))
                        .hover(|h| h.bg(hex(pal.btn_hover)).border_color(hex(pal.cyan)))
                        .flex()
                        .items_center()
                        .gap(self.u(6.0))
                        .text_size(self.u(11.5))
                        .text_color(hex(ink))
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.open_doc_link(&dl_clone, false, cx);
                        }))
                        .child(icon(Icon::Doc, 13.0 * s, ink))
                        .child(dl.display_relative()),
                );
            }
            return list.into_any_element();
        };

        let full_path_str = doc.full_path.to_string_lossy().to_string();
        let can_go_back = !self.doc_history.is_empty();

        let doc_header = div()
            .px(self.u(14.0))
            .py(self.u(7.0))
            .bg(hex(pal.drawer))
            .border_b_1()
            .border_color(hex(pal.border))
            .flex()
            .items_center()
            .justify_between()
            .gap(self.u(8.0))
            .child(
                div()
                    .flex_1()
                    .min_w_0()
                    .flex()
                    .items_center()
                    .gap(self.u(8.0))
                    .when(can_go_back, |el| {
                        el.child(
                            div()
                                .id("doc-back")
                                .cursor_pointer()
                                .flex_shrink_0()
                                .px(self.u(7.0))
                                .py(self.u(2.0))
                                .rounded(self.u(4.0))
                                .bg(hex(pal.btn_bg))
                                .border_1()
                                .border_color(hex(pal.border))
                                .hover(|h| h.border_color(hex(pal.amber)))
                                .flex()
                                .items_center()
                                .gap(self.u(4.0))
                                .text_size(self.u(10.5))
                                .text_color(hex(pal.fg))
                                .on_click(cx.listener(|this, _, _, cx| this.doc_go_back(cx)))
                                .child(icon(Icon::Back, 11.0 * s, pal.fg))
                                .child("Back"),
                        )
                    })
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .font_family(FONT_MONO)
                            .text_size(self.u(10.5))
                            .text_color(hex(pal.dim))
                            .truncate()
                            .child(format!("{} · {} lines", doc.relative_path, doc.line_count)),
                    ),
            )
            .child(
                div()
                    .id("doc-copy-path")
                    .cursor_pointer()
                    .flex_shrink_0()
                    .px(self.u(7.0))
                    .py(self.u(2.0))
                    .rounded(self.u(4.0))
                    .bg(pal.tinted(pal.amber, 0x24))
                    .border_1()
                    .border_color(tint(pal.amber, 0x77))
                    .hover(|h| h.bg(pal.tinted(pal.amber, 0x42)))
                    .flex()
                    .items_center()
                    .gap(self.u(4.0))
                    .text_size(self.u(10.5))
                    .font_weight(FontWeight::BOLD)
                    .text_color(hex(pal.ink(pal.amber)))
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.copy_text(&full_path_str, cx);
                    }))
                    .child(icon(Icon::Copy, 11.0 * s, pal.ink(pal.amber)))
                    .child("Copy Path"),
            );

        let outgoing_bar = if !doc.outgoing_links.is_empty() {
            let mut bar = div()
                .px(self.u(14.0))
                .py(self.u(6.0))
                .bg(hex(pal.well))
                .border_b_1()
                .border_color(hex(pal.border))
                .flex()
                .flex_wrap()
                .items_center()
                .gap(self.u(5.0))
                .child(
                    div()
                        .text_size(self.u(9.5))
                        .font_weight(FontWeight::BOLD)
                        .text_color(hex(pal.dim))
                        .child("LINKED:"),
                );
            for (idx, link) in doc.outgoing_links.iter().take(10).enumerate() {
                let link_clone = link.clone();
                let exists = link.resolved_path.is_some();
                let ink = if exists { pal.ink(pal.cyan) } else { pal.dim };
                bar = bar.child(
                    div()
                        .id(("doc-out-link", idx))
                        .cursor_pointer()
                        .px(self.u(6.0))
                        .py(self.u(1.5))
                        .rounded(self.u(4.0))
                        .bg(pal.tinted(pal.cyan, if exists { 0x22 } else { 0x10 }))
                        .border_1()
                        .border_color(tint(pal.cyan, if exists { 0x70 } else { 0x35 }))
                        .flex()
                        .items_center()
                        .gap(self.u(3.0))
                        .text_size(self.u(10.0))
                        .text_color(hex(ink))
                        .hover(|h| h.bg(pal.tinted(pal.cyan, 0x42)).underline())
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.open_doc_link(&link_clone, true, cx);
                        }))
                        .child(icon(Icon::LinkOut, 10.0 * s, ink))
                        .child(link.display_short()),
                );
            }
            Some(bar)
        } else {
            None
        };

        let scroll_inner = if let Some(ref err) = doc.error {
            div()
                .w_full()
                .min_w_0()
                .p(self.u(12.0))
                .rounded(self.u(6.0))
                .bg(pal.tinted(pal.alert, 0x22))
                .border_1()
                .border_color(hex(pal.alert))
                .text_color(hex(pal.ink(pal.alert)))
                .text_size(self.u(12.0))
                .child(err.clone())
                .into_any_element()
        } else {
            let body = self.render_markdown_blocks(
                &doc.blocks,
                &doc.workspace_root,
                pal,
                100_000,
                true,
                cx,
            );
            div()
                .w_full()
                .min_w_0()
                .flex()
                .flex_col()
                .gap(self.u(12.0))
                .child(body)
                .when(doc.truncated, |el| {
                    el.child(
                        div()
                            .w_full()
                            .p(self.u(10.0))
                            .rounded(self.u(5.0))
                            .bg(pal.tinted(pal.amber, 0x22))
                            .border_1()
                            .border_color(hex(pal.amber))
                            .text_size(self.u(11.0))
                            .text_color(hex(pal.ink(pal.amber)))
                            .child("Document truncated at 512 KiB for fast read-only rendering."),
                    )
                })
                .into_any_element()
        };

        let content = div()
            .id("md-viewer-scroll")
            .flex_1()
            .w_full()
            .min_w_0()
            .min_h_0()
            .overflow_y_scroll()
            .overflow_x_hidden()
            .px(self.u(22.0))
            .py(self.u(16.0))
            .bg(hex(pal.panel))
            .child(scroll_inner);

        div()
            .flex_1()
            .w_full()
            .min_w_0()
            .min_h_0()
            .flex()
            .flex_col()
            .child(doc_header)
            .children(outgoing_bar)
            .child(content)
            .into_any_element()
    }

    // =========================================================================
    // DOCKABLE PANEL 3: WORKSPACE FACTS (Agents, Docs Index, Leases, Reset)
    // =========================================================================

    fn render_facts_panel(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> AnyElement {
        let s = self.s();
        let mut all_docs: Vec<DocLink> = Vec::new();
        let mut seen: HashSet<String> = HashSet::new();
        for st in &self.snapshot.strips {
            for dl in &st.doc_links {
                let k = dl.raw_ref.to_ascii_lowercase();
                if seen.insert(k) {
                    all_docs.push(dl.clone());
                }
            }
        }

        let section_hdr = |label: &str| {
            div()
                .text_size(self.u(10.0))
                .font_weight(FontWeight::BOLD)
                .text_color(hex(pal.dim))
                .pb(self.u(4.0))
                .border_b_1()
                .border_color(hex(pal.border_dim))
                .child(label.to_string())
        };

        let mut agents_box = div().flex().flex_col().gap(self.u(5.0)).child(section_hdr("ACTIVE AGENTS"));
        if self.snapshot.active_agents.is_empty() {
            agents_box = agents_box.child(div().text_size(self.u(11.0)).text_color(hex(pal.faint)).child("No active sessions"));
        } else {
            for a in &self.snapshot.active_agents {
                let col = pal.ink(actor_color(a.actor_key, pal));
                agents_box = agents_box.child(
                    div()
                        .px(self.u(8.0))
                        .py(self.u(5.0))
                        .rounded(self.u(5.0))
                        .bg(hex(pal.drawer))
                        .border_1()
                        .border_color(hex(pal.border_dim))
                        .flex()
                        .items_center()
                        .justify_between()
                        .text_size(self.u(11.0))
                        .child(div().font_weight(FontWeight::BOLD).text_color(hex(col)).child(a.agent_id.clone()))
                        .child(
                            div()
                                .font_family(FONT_MONO)
                                .text_size(self.u(10.0))
                                .text_color(hex(pal.dim))
                                .child(a.last_heartbeat.clone()),
                        ),
                );
            }
        }

        if self.dock.docs_sort_alpha {
            all_docs.sort_by(|a, b| {
                a.display_relative()
                    .to_ascii_lowercase()
                    .cmp(&b.display_relative().to_ascii_lowercase())
            });
        }

        let docs_hdr = div()
            .pb(self.u(4.0))
            .border_b_1()
            .border_color(hex(pal.border_dim))
            .flex()
            .items_center()
            .justify_between()
            .child(
                div()
                    .text_size(self.u(10.0))
                    .font_weight(FontWeight::BOLD)
                    .text_color(hex(pal.dim))
                    .child("REFERENCED PLANS & DOCS"),
            )
            .child(
                div()
                    .id("facts-docs-sort")
                    .cursor_pointer()
                    .px(self.u(5.0))
                    .py(px(1.0))
                    .rounded(self.u(3.0))
                    .bg(hex(pal.btn_bg))
                    .border_1()
                    .border_color(hex(pal.border_dim))
                    .hover(|h| h.bg(hex(pal.btn_hover)))
                    .text_size(self.u(9.5))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(hex(pal.ink(pal.amber)))
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.dock.docs_sort_alpha = !this.dock.docs_sort_alpha;
                        this.save_dock();
                        cx.notify();
                    }))
                    .child(if self.dock.docs_sort_alpha { "A–Z" } else { "Recent" }),
            );

        let mut docs_box = div().flex().flex_col().gap(self.u(5.0)).child(docs_hdr);
        if all_docs.is_empty() {
            docs_box = docs_box.child(div().text_size(self.u(11.0)).text_color(hex(pal.faint)).child("No .md files mentioned yet"));
        } else {
            for (idx, dl) in all_docs.iter().take(15).enumerate() {
                let dl_clone = dl.clone();
                let exists = dl.resolved_path.is_some();
                let ink = if exists { pal.ink(pal.cyan) } else { pal.dim };
                docs_box = docs_box.child(
                    div()
                        .id(("facts-doc", idx))
                        .cursor_pointer()
                        .px(self.u(8.0))
                        .py(self.u(5.0))
                        .rounded(self.u(5.0))
                        .bg(hex(pal.drawer))
                        .border_1()
                        .border_color(hex(pal.border_dim))
                        .hover(|h| h.bg(hex(pal.btn_hover)).border_color(hex(pal.cyan)))
                        .flex()
                        .items_center()
                        .gap(self.u(5.0))
                        .text_size(self.u(11.0))
                        .text_color(hex(ink))
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.open_doc_link(&dl_clone, false, cx);
                        }))
                        .child(icon(Icon::Doc, 12.0 * s, ink))
                        .child(div().truncate().child(dl.display_relative())),
                );
            }
        }

        let reset_btn = div()
            .id("btn-reset-dock")
            .cursor_pointer()
            .px(self.u(10.0))
            .py(self.u(5.0))
            .rounded(self.u(5.0))
            .bg(hex(pal.btn_bg))
            .border_1()
            .border_color(hex(pal.border))
            .hover(|h| h.bg(hex(pal.btn_hover)))
            .text_size(self.u(11.0))
            .font_weight(FontWeight::SEMIBOLD)
            .text_color(hex(pal.fg))
            .flex()
            .items_center()
            .justify_center()
            .on_click(cx.listener(|this, _, _, cx| {
                let keep_theme = this.dock.theme;
                this.dock = DockState::default();
                this.dock.theme = keep_theme;
                this.save_dock();
                this.flash_toast("Dock layout reset to default".into(), cx);
            }))
            .child("Reset Dock Layout");

        let pulse = &self.snapshot.pulse;
        let pulse_box = div()
            .flex()
            .flex_col()
            .gap(self.u(6.0))
            .child(section_hdr("WORKSPACE PULSE"))
            .child(
                div()
                    .p(self.u(8.0))
                    .rounded(self.u(5.0))
                    .bg(hex(pal.drawer))
                    .border_1()
                    .border_color(hex(pal.border_dim))
                    .flex()
                    .flex_col()
                    .gap(self.u(5.0))
                    .text_size(self.u(10.5))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(div().text_color(hex(pal.dim)).child("Last activity"))
                            .child(
                                div()
                                    .font_family(FONT_MONO)
                                    .text_color(hex(pal.fg))
                                    .child(pulse.last_substantive_at.clone().unwrap_or_else(|| "—".into())),
                            ),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .gap(self.u(6.0))
                            .child(div().flex_shrink_0().text_color(hex(pal.dim)).child("Verify cmd"))
                            .child(
                                div()
                                    .font_family(FONT_MONO)
                                    .text_color(hex(if pulse.verify_command.is_some() {
                                        pal.ink(pal.green)
                                    } else {
                                        pal.dim
                                    }))
                                    .truncate()
                                    .child(pulse.verify_command.clone().unwrap_or_else(|| "not configured".into())),
                            ),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(div().text_color(hex(pal.dim)).child("Stale window"))
                            .child(
                                div()
                                    .font_family(FONT_MONO)
                                    .text_color(hex(pal.dim))
                                    .child(format!("{}h (workspace clock)", pulse.stale_after_hours)),
                            ),
                    )
                    .child(
                        div()
                            .flex()
                            .flex_wrap()
                            .items_center()
                            .gap(self.u(5.0))
                            .pt(self.u(2.0))
                            .border_t_1()
                            .border_color(hex(pal.border_dim))
                            .font_family(FONT_MONO)
                            .text_size(self.u(10.0))
                            .child(div().text_color(hex(pal.ink(pal.cyan))).child(format!("Live {}", pulse.live_count)))
                            .child(div().text_color(hex(pal.dim)).child("·"))
                            .child(div().text_color(hex(pal.ink(pal.amber))).child(format!("Needs {}", pulse.needs_count)))
                            .child(div().text_color(hex(pal.dim)).child("·"))
                            .child(div().text_color(hex(pal.ink(pal.green))).child(format!("Done {}", pulse.done_count)))
                            .child(div().text_color(hex(pal.dim)).child("·"))
                            .child(div().text_color(hex(pal.dim)).child(format!("Stale {}", pulse.stale_count))),
                    ),
            );

        div()
            .id("facts-scroll")
            .flex_1()
            .min_h_0()
            .overflow_y_scroll()
            .p(self.u(12.0))
            .bg(hex(pal.panel))
            .flex()
            .flex_col()
            .gap(self.u(14.0))
            .child(pulse_box)
            .child(agents_box)
            .child(docs_box)
            .child(reset_btn)
            .into_any_element()
    }

    // =========================================================================
    // OBSIDIAN-GRADE NATIVE GPUI MARKDOWN RENDERER (StyledText + InteractiveText)
    // =========================================================================

    fn render_rich_text(
        &self,
        rt: &RichText,
        workspace_root: &PathBuf,
        pal: &ThemePalette,
        id_seed: usize,
        push_history: bool,
        text_size: Pixels,
        base_color: Hsla,
        force_muted_strike: bool,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        if rt.runs.iter().any(|r| r.style.inline_math) {
            return self.render_rich_text_with_inline_math(
                rt,
                workspace_root,
                pal,
                id_seed,
                push_history,
                text_size,
                base_color,
                force_muted_strike,
                cx,
            );
        }
        let mut highlights = Vec::new();
        let mut mono_ranges: Vec<(std::ops::Range<usize>, SharedString)> = Vec::new();
        let mut link_ranges: Vec<std::ops::Range<usize>> = Vec::new();
        let mut link_targets: Vec<(LinkTarget, String)> = Vec::new();

        for run in &rt.runs {
            let mut hs = HighlightStyle::default();
            if run.style.bold {
                hs.font_weight = Some(FontWeight::BOLD);
            }
            if run.style.italic {
                hs.font_style = Some(FontStyle::Italic);
            }
            if run.style.strikethrough || force_muted_strike {
                hs.strikethrough = Some(StrikethroughStyle {
                    thickness: px(1.0),
                    color: Some(hex(pal.dim).into()),
                });
            }
            if run.style.highlight {
                hs.background_color = Some(pal.tinted(pal.amber, 0x44).into());
                hs.color = Some(hex(pal.fg).into());
            }
            if run.style.code {
                hs.background_color = Some(hex(pal.well).into());
                hs.color = Some(hex(pal.ink(pal.amber)).into());
                mono_ranges.push((run.range.clone(), SharedString::from(FONT_MONO)));
            }
            if let Some(ref target) = run.style.link {
                // Only make wikilinks clickable if they actually resolve to a note inside the workspace,
                // so log lines like "Broken [[wiki-links]]: 0" aren't rendered as broken hyperlinks.
                let clickable = match target {
                    LinkTarget::External(_) => true,
                    LinkTarget::Doc(raw_ref) => {
                        looks_like_md_ref(raw_ref) || resolve_md_path(workspace_root, raw_ref).is_some()
                    }
                };
                if clickable {
                    let link_ink = pal.ink(pal.cyan);
                    hs.color = Some(hex(link_ink).into());
                    hs.underline = Some(UnderlineStyle {
                        thickness: px(1.0),
                        color: Some(hex(link_ink).into()),
                        wavy: false,
                    });
                    let label = rt.plain[run.range.clone()].to_string();
                    link_ranges.push(run.range.clone());
                    link_targets.push((target.clone(), label));
                }
            }
            highlights.push((run.range.clone(), hs));
        }

        if force_muted_strike && highlights.is_empty() && !rt.plain.is_empty() {
            highlights.push((
                0..rt.plain.len(),
                HighlightStyle {
                    color: Some(hex(pal.dim).into()),
                    strikethrough: Some(StrikethroughStyle {
                        thickness: px(1.0),
                        color: Some(hex(pal.dim).into()),
                    }),
                    ..Default::default()
                },
            ));
        }

        let mut styled = StyledText::new(SharedString::from(rt.plain.clone()));
        if !highlights.is_empty() {
            styled = styled.with_highlights(highlights);
        }
        if !mono_ranges.is_empty() {
            styled = styled.with_font_family_overrides(mono_ranges);
        }

        let text_el: AnyElement = if !link_ranges.is_empty() {
            let weak_view = cx.entity().downgrade();
            let ws_root = workspace_root.clone();
            InteractiveText::new(("md-rt", id_seed), styled)
                .on_click(link_ranges, move |range_idx, _window, cx| {
                    if let Some((target, label)) = link_targets.get(range_idx).cloned() {
                        let ws = ws_root.clone();
                        let _ = weak_view.update(cx, |this, cx| match target {
                            LinkTarget::Doc(raw_ref) => {
                                this.open_doc_ref_in_workspace(ws, raw_ref, label, push_history, cx);
                            }
                            LinkTarget::External(url) => {
                                this.copy_text(&url, cx);
                            }
                        });
                    }
                })
                .into_any_element()
        } else {
            styled.into_any_element()
        };

        div()
            .w_full()
            .min_w_0()
            .text_size(text_size)
            .line_height(relative(1.55))
            .text_color(if force_muted_strike { hex(pal.dim).into() } else { base_color })
            .child(text_el)
            .into_any_element()
    }

    fn render_rich_text_with_inline_math(
        &self,
        rt: &RichText,
        workspace_root: &PathBuf,
        pal: &ThemePalette,
        id_seed: usize,
        push_history: bool,
        text_size: Pixels,
        base_color: Hsla,
        force_muted_strike: bool,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let s = self.s();
        let text_px: f32 = text_size.into();
        let math_pt = (text_px * 0.84).clamp(8.5, 22.0);
        let effective_color: Hsla = if force_muted_strike {
            hex(pal.dim).into()
        } else {
            base_color
        };

        // Partition `rt.plain` into ordered inline segments preserving styles and inline math
        let mut flow = div()
            .w_full()
            .min_w_0()
            .flex()
            .flex_wrap()
            .items_center()
            .gap_y(self.u(3.0))
            .text_size(text_size)
            .line_height(relative(1.55))
            .text_color(effective_color);

        let mut cursor = 0usize;
        let mut span_idx = 0usize;

        let push_text_chunk = |flow: gpui::Div,
                               chunk: &str,
                               style: &crate::docs::RunStyle,
                               ws_root: &PathBuf,
                               pal: &ThemePalette,
                               seed: usize,
                               push_hist: bool,
                               force_strike: bool,
                               cx: &mut Context<Self>|
         -> gpui::Div {
            if chunk.is_empty() {
                return flow;
            }
            // Split into word tokens (keeping trailing space) so wrapping matches prose naturally
            let mut out = flow;
            let mut pos = 0usize;
            let mut tok_idx = 0usize;
            while pos < chunk.len() {
                let rest = &chunk[pos..];
                let next_ws = rest.find(char::is_whitespace);
                let end_rel = match next_ws {
                    Some(0) => {
                        let non_ws = rest.find(|c: char| !c.is_whitespace()).unwrap_or(rest.len());
                        non_ws
                    }
                    Some(w) => {
                        let after = &rest[w..];
                        let ws_len = after.find(|c: char| !c.is_whitespace()).unwrap_or(after.len());
                        w + ws_len
                    }
                    None => rest.len(),
                };
                let piece = &rest[..end_rel];
                pos += end_rel;
                tok_idx += 1;

                let el = div()
                    .whitespace_nowrap()
                    .when(style.bold, |d| d.font_weight(FontWeight::BOLD))
                    .when(style.italic, |d| d.italic())
                    .when(style.code, |d| {
                        d.px(px(3.0 * s))
                            .rounded(px(3.0 * s))
                            .bg(hex(pal.well))
                            .text_color(hex(pal.ink(pal.amber)))
                            .font_family(FONT_MONO)
                            .text_size(px(text_px * 0.9))
                    })
                    .when(style.highlight, |d| {
                        d.px(px(2.0 * s))
                            .rounded(px(3.0 * s))
                            .bg(pal.tinted(pal.amber, 0x44))
                            .text_color(hex(pal.fg))
                    })
                    .when(style.strikethrough || force_strike, |d| d.line_through());

                if let Some(ref target) = style.link {
                    let clickable = match target {
                        LinkTarget::External(_) => true,
                        LinkTarget::Doc(raw_ref) => {
                            looks_like_md_ref(raw_ref) || resolve_md_path(ws_root, raw_ref).is_some()
                        }
                    };
                    if clickable {
                        let link_ink = pal.ink(pal.cyan);
                        let target_c = target.clone();
                        let label_c = piece.trim().to_string();
                        let ws_c = ws_root.clone();
                        let click_el = el
                            .id(("md-im-lnk", seed * 1000 + tok_idx))
                            .cursor_pointer()
                            .text_color(hex(link_ink))
                            .underline()
                            .on_click(cx.listener(move |this, _, _, cx| match &target_c {
                                LinkTarget::Doc(raw_ref) => {
                                    this.open_doc_ref_in_workspace(
                                        ws_c.clone(),
                                        raw_ref.clone(),
                                        label_c.clone(),
                                        push_hist,
                                        cx,
                                    );
                                }
                                LinkTarget::External(url) => {
                                    this.copy_text(url, cx);
                                }
                            }))
                            .child(SharedString::from(piece.to_string()));
                        out = out.child(click_el);
                        continue;
                    }
                }

                out = out.child(el.child(SharedString::from(piece.to_string())));
            }
            out
        };

        let plain_style = crate::docs::RunStyle::default();
        for run in &rt.runs {
            if run.range.start > cursor {
                span_idx += 1;
                flow = push_text_chunk(
                    flow,
                    &rt.plain[cursor..run.range.start],
                    &plain_style,
                    workspace_root,
                    pal,
                    id_seed + span_idx,
                    push_history,
                    force_muted_strike,
                    cx,
                );
            }
            let slice = &rt.plain[run.range.clone()];
            if run.style.inline_math {
                if let Some(rm) = crate::math::render_latex_svg(slice, false, math_pt) {
                    let math_el = div()
                        .mx(self.u(2.0))
                        .px(self.u(2.0))
                        .flex_none()
                        .flex()
                        .items_center()
                        .child(
                            svg()
                                .data(&rm.svg_bytes)
                                .flex_none()
                                .w(px(rm.width_px))
                                .h(px(rm.height_px))
                                .text_color(effective_color),
                        );
                    flow = flow.child(math_el);
                } else {
                    flow = flow.child(
                        div()
                            .mx(self.u(2.0))
                            .px(self.u(4.0))
                            .rounded(self.u(3.0))
                            .bg(hex(pal.well))
                            .font_family(FONT_MONO)
                            .text_size(px(text_px * 0.88))
                            .text_color(hex(pal.ink(pal.cyan)))
                            .child(SharedString::from(slice.to_string())),
                    );
                }
            } else {
                span_idx += 1;
                flow = push_text_chunk(
                    flow,
                    slice,
                    &run.style,
                    workspace_root,
                    pal,
                    id_seed + span_idx,
                    push_history,
                    force_muted_strike,
                    cx,
                );
            }
            cursor = run.range.end;
        }
        if cursor < rt.plain.len() {
            span_idx += 1;
            flow = push_text_chunk(
                flow,
                &rt.plain[cursor..],
                &plain_style,
                workspace_root,
                pal,
                id_seed + span_idx,
                push_history,
                force_muted_strike,
                cx,
            );
        }

        flow.into_any_element()
    }

    fn render_markdown_blocks(
        &self,
        blocks: &[MdBlock],
        workspace_root: &PathBuf,
        pal: &ThemePalette,
        id_base: usize,
        push_history: bool,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let s = self.s();
        let mut col = div()
            .w_full()
            .min_w_0()
            .flex()
            .flex_col()
            .gap(self.u(10.0));

        for (b_idx, block) in blocks.iter().enumerate() {
            let bid = id_base + b_idx * 100;
            match block {
                MdBlock::Frontmatter(pairs) => {
                    let mut prop_rows = div()
                        .w_full()
                        .min_w_0()
                        .flex()
                        .flex_col()
                        .gap(self.u(4.0));
                    for (p_idx, (k, v)) in pairs.iter().take(12).enumerate() {
                        let val_el: AnyElement = if v.contains("[[") || v.contains(".md") {
                            let parsed = parse_markdown(v);
                            if let Some(MdBlock::Paragraph(rt)) = parsed.into_iter().next() {
                                self.render_rich_text(
                                    &rt,
                                    workspace_root,
                                    pal,
                                    bid + 1 + p_idx,
                                    push_history,
                                    self.u(10.5),
                                    hex(pal.fg).into(),
                                    false,
                                    cx,
                                )
                            } else {
                                div()
                                    .font_family(FONT_MONO)
                                    .text_size(self.u(10.5))
                                    .text_color(hex(pal.fg))
                                    .child(v.clone())
                                    .into_any_element()
                            }
                        } else {
                            div()
                                .font_family(FONT_MONO)
                                .text_size(self.u(10.5))
                                .text_color(hex(pal.fg))
                                .child(v.clone())
                                .into_any_element()
                        };
                        prop_rows = prop_rows.child(
                            div()
                                .w_full()
                                .min_w_0()
                                .flex()
                                .items_start()
                                .gap(self.u(8.0))
                                .text_size(self.u(11.0))
                                .child(
                                    div()
                                        .w(self.u(100.0))
                                        .flex_shrink_0()
                                        .font_weight(FontWeight::SEMIBOLD)
                                        .text_color(hex(pal.dim))
                                        .truncate()
                                        .child(k.clone()),
                                )
                                .child(div().flex_1().min_w_0().child(val_el)),
                        );
                    }
                    col = col.child(
                        div()
                            .w_full()
                            .min_w_0()
                            .rounded(self.u(6.0))
                            .bg(hex(pal.drawer))
                            .border_1()
                            .border_color(hex(pal.border))
                            .overflow_hidden()
                            .child(
                                div()
                                    .px(self.u(10.0))
                                    .py(self.u(4.0))
                                    .bg(hex(pal.well))
                                    .border_b_1()
                                    .border_color(hex(pal.border_dim))
                                    .text_size(self.u(9.5))
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(hex(pal.dim))
                                    .child("PROPERTIES"),
                            )
                            .child(div().p(self.u(9.0)).child(prop_rows)),
                    );
                }
                MdBlock::Heading { level, text } => {
                    let (sz, col_hex, divider, pt) = match level {
                        1 => (self.u(20.0), pal.ink(pal.amber), true, self.u(6.0)),
                        2 => (self.u(16.0), pal.ink(pal.cyan), true, self.u(8.0)),
                        3 => (self.u(14.0), pal.fg, false, self.u(5.0)),
                        4 => (self.u(12.5), pal.fg, false, self.u(3.0)),
                        _ => (self.u(12.0), pal.dim, false, self.u(2.0)),
                    };
                    col = col.child(
                        div()
                            .w_full()
                            .min_w_0()
                            .pt(pt)
                            .pb(if divider { self.u(4.0) } else { px(0.0) })
                            .when(divider, |el| el.border_b_1().border_color(hex(pal.border)))
                            .font_weight(FontWeight::BOLD)
                            .child(self.render_rich_text(
                                text,
                                workspace_root,
                                pal,
                                bid,
                                push_history,
                                sz,
                                hex(col_hex).into(),
                                false,
                                cx,
                            )),
                    );
                }
                MdBlock::Paragraph(rt) => {
                    col = col.child(self.render_rich_text(
                        rt,
                        workspace_root,
                        pal,
                        bid,
                        push_history,
                        self.u(12.5),
                        hex(pal.fg).into(),
                        false,
                        cx,
                    ));
                }
                MdBlock::ListItem(item) => {
                    let pad_l = self.u(4.0 + (item.indent as f32) * 18.0);
                    let done = item.checked == Some(true);
                    let prefix_el: AnyElement = match item.checked {
                        Some(true) => div()
                            .mt(self.u(3.0))
                            .flex_shrink_0()
                            .child(icon(Icon::CheckBox, 13.5 * s, pal.ink(pal.green)))
                            .into_any_element(),
                        Some(false) => div()
                            .mt(self.u(3.0))
                            .flex_shrink_0()
                            .child(icon(Icon::Square, 13.5 * s, pal.dim))
                            .into_any_element(),
                        None => div()
                            .mt(self.u(1.0))
                            .min_w(self.u(14.0))
                            .flex_shrink_0()
                            .text_size(self.u(12.0))
                            .font_weight(FontWeight::BOLD)
                            .text_color(hex(pal.ink(pal.amber)))
                            .child(item.marker.clone())
                            .into_any_element(),
                    };
                    col = col.child(
                        div()
                            .w_full()
                            .min_w_0()
                            .pl(pad_l)
                            .flex()
                            .items_start()
                            .gap(self.u(7.0))
                            .child(prefix_el)
                            .child(div().flex_1().min_w_0().child(self.render_rich_text(
                                &item.text,
                                workspace_root,
                                pal,
                                bid,
                                push_history,
                                self.u(12.5),
                                hex(pal.fg).into(),
                                done,
                                cx,
                            ))),
                    );
                }
                MdBlock::CodeBlock { lang, code } => {
                    let code_copy = code.clone();
                    col = col.child(
                        div()
                            .w_full()
                            .min_w_0()
                            .rounded(self.u(6.0))
                            .bg(hex(pal.well))
                            .border_1()
                            .border_color(hex(pal.border))
                            .overflow_hidden()
                            .flex()
                            .flex_col()
                            .child(
                                div()
                                    .px(self.u(10.0))
                                    .py(self.u(4.0))
                                    .bg(hex(pal.drawer))
                                    .border_b_1()
                                    .border_color(hex(pal.border))
                                    .flex()
                                    .items_center()
                                    .justify_between()
                                    .child(
                                        div()
                                            .font_family(FONT_MONO)
                                            .text_size(self.u(10.0))
                                            .font_weight(FontWeight::BOLD)
                                            .text_color(hex(pal.dim))
                                            .child(if lang.is_empty() { "code" } else { lang.as_str() }.to_string()),
                                    )
                                    .child(
                                        div()
                                            .id(("md-code-copy", bid))
                                            .cursor_pointer()
                                            .px(self.u(6.0))
                                            .py(px(1.0))
                                            .rounded(self.u(3.5))
                                            .bg(hex(pal.btn_bg))
                                            .border_1()
                                            .border_color(hex(pal.border_dim))
                                            .hover(|h| h.bg(hex(pal.btn_hover)))
                                            .flex()
                                            .items_center()
                                            .gap(self.u(3.0))
                                            .text_size(self.u(9.5))
                                            .text_color(hex(pal.dim))
                                            .on_click(cx.listener(move |this, _, _, cx| {
                                                this.copy_text(&code_copy, cx);
                                            }))
                                            .child(icon(Icon::Copy, 10.0 * s, pal.dim))
                                            .child("Copy"),
                                    ),
                            )
                            .child(
                                div()
                                    .id(("md-code-scroll", bid))
                                    .w_full()
                                    .overflow_x_scroll()
                                    .p(self.u(11.0))
                                    .font_family(FONT_MONO)
                                    .text_size(self.u(11.0))
                                    .line_height(relative(1.45))
                                    .text_color(hex(pal.fg))
                                    .whitespace_nowrap()
                                    .child(code.clone()),
                            ),
                    );
                }
                MdBlock::MathBlock { expr } => {
                    let tex_copy = expr.clone();
                    let rendered = crate::math::render_latex_svg(expr, true, 13.5 * s);
                    let body_el: AnyElement = if let Some(rm) = rendered {
                        div()
                            .id(("md-math-scroll", bid))
                            .w_full()
                            .min_w_0()
                            .overflow_x_scroll()
                            .px(self.u(12.0))
                            .py(self.u(10.0))
                            .flex()
                            .justify_center()
                            .items_center()
                            .child(
                                svg()
                                    .data(&rm.svg_bytes)
                                    .flex_none()
                                    .w(px(rm.width_px))
                                    .h(px(rm.height_px))
                                    .text_color(hex(pal.fg)),
                            )
                            .into_any_element()
                    } else {
                        div()
                            .id(("md-math-fallback", bid))
                            .w_full()
                            .min_w_0()
                            .overflow_x_scroll()
                            .px(self.u(12.0))
                            .py(self.u(10.0))
                            .font_family(FONT_MONO)
                            .text_size(self.u(11.5))
                            .text_color(hex(pal.ink(pal.cyan)))
                            .child(SharedString::from(expr.clone()))
                            .into_any_element()
                    };
                    col = col.child(
                        div()
                            .w_full()
                            .min_w_0()
                            .rounded(self.u(6.0))
                            .bg(hex(pal.drawer))
                            .border_1()
                            .border_color(hex(pal.border))
                            .overflow_hidden()
                            .flex()
                            .flex_col()
                            .child(
                                div()
                                    .px(self.u(10.0))
                                    .py(self.u(3.0))
                                    .bg(hex(pal.well))
                                    .border_b_1()
                                    .border_color(hex(pal.border_dim))
                                    .flex()
                                    .items_center()
                                    .justify_between()
                                    .child(
                                        div()
                                            .font_family(FONT_MONO)
                                            .text_size(self.u(9.0))
                                            .font_weight(FontWeight::BOLD)
                                            .text_color(hex(pal.dim))
                                            .child("MATH"),
                                    )
                                    .child(
                                        div()
                                            .id(("copy-math-blk", bid))
                                            .cursor_pointer()
                                            .px(self.u(6.0))
                                            .py(self.u(1.0))
                                            .rounded(self.u(4.0))
                                            .border_1()
                                            .border_color(hex(pal.border))
                                            .bg(hex(pal.btn_bg))
                                            .text_size(self.u(9.5))
                                            .text_color(hex(pal.dim))
                                            .hover(move |st| st.bg(hex(pal.btn_hover)).text_color(hex(pal.fg)))
                                            .on_click(cx.listener(move |this, _, _, cx| {
                                                this.copy_text(&tex_copy, cx);
                                            }))
                                            .child("Copy TeX"),
                                    ),
                            )
                            .child(body_el),
                    );
                }
                MdBlock::Callout {
                    kind,
                    title,
                    blocks: inner,
                } => {
                    let (accent, ic) = match kind {
                        CalloutKind::Note => (pal.cyan, Icon::Doc),
                        CalloutKind::Tip => (pal.green, Icon::Spark),
                        CalloutKind::Important => (pal.violet, Icon::Alert),
                        CalloutKind::Warning => (pal.amber, Icon::Alert),
                        CalloutKind::Caution => (pal.alert, Icon::Alert),
                        CalloutKind::Quote => (pal.dim, Icon::Doc),
                    };
                    let mut cbox = div()
                        .w_full()
                        .min_w_0()
                        .rounded(self.u(6.0))
                        .bg(if *kind == CalloutKind::Quote {
                            hex(pal.drawer)
                        } else {
                            pal.tinted(accent, 0x16)
                        })
                        .border_1()
                        .border_color(if *kind == CalloutKind::Quote {
                            hex(pal.border_dim)
                        } else {
                            tint(accent, 0x55)
                        })
                        .border_l_4()
                        .border_color(hex(accent))
                        .px(self.u(12.0))
                        .py(self.u(9.0))
                        .flex()
                        .flex_col()
                        .gap(self.u(6.0));
                    if !title.is_empty() {
                        cbox = cbox.child(
                            div()
                                .flex()
                                .items_center()
                                .gap(self.u(5.0))
                                .text_size(self.u(11.5))
                                .font_weight(FontWeight::BOLD)
                                .text_color(hex(pal.ink(accent)))
                                .child(icon(ic, 12.5 * s, pal.ink(accent)))
                                .child(title.clone()),
                        );
                    }
                    cbox = cbox.child(self.render_markdown_blocks(
                        inner,
                        workspace_root,
                        pal,
                        bid + 50,
                        push_history,
                        cx,
                    ));
                    col = col.child(cbox);
                }
                MdBlock::Table {
                    alignments,
                    headers,
                    rows,
                } => {
                    let mut tbl = div()
                        .w_full()
                        .min_w_0()
                        .rounded(self.u(6.0))
                        .border_1()
                        .border_color(hex(pal.border))
                        .overflow_hidden()
                        .flex()
                        .flex_col();

                    if !headers.is_empty() {
                        let mut hrow = div()
                            .w_full()
                            .min_w_0()
                            .flex()
                            .bg(hex(pal.btn_bg))
                            .border_b_1()
                            .border_color(hex(pal.border))
                            .font_weight(FontWeight::BOLD);
                        for (c_idx, h) in headers.iter().enumerate() {
                            let align = alignments.get(c_idx).copied().unwrap_or(TableAlign::Left);
                            hrow = hrow.child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .px(self.u(8.0))
                                    .py(self.u(6.0))
                                    .when(c_idx > 0, |d| d.border_l_1().border_color(hex(pal.border_dim)))
                                    .when(align == TableAlign::Center, |d| d.text_center())
                                    .when(align == TableAlign::Right, |d| d.text_right())
                                    .child(self.render_rich_text(
                                        h,
                                        workspace_root,
                                        pal,
                                        bid + 10 + c_idx,
                                        push_history,
                                        self.u(11.0),
                                        hex(pal.ink(pal.amber)).into(),
                                        false,
                                        cx,
                                    )),
                            );
                        }
                        tbl = tbl.child(hrow);
                    }

                    for (r_idx, r) in rows.iter().enumerate() {
                        let bg = if r_idx % 2 == 0 {
                            hex(pal.panel)
                        } else {
                            hex(pal.drawer)
                        };
                        let mut trow = div()
                            .w_full()
                            .min_w_0()
                            .flex()
                            .bg(bg)
                            .border_b_1()
                            .border_color(hex(pal.border_dim));
                        for (c_idx, cell) in r.iter().enumerate() {
                            let align = alignments.get(c_idx).copied().unwrap_or(TableAlign::Left);
                            trow = trow.child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .px(self.u(8.0))
                                    .py(self.u(5.0))
                                    .when(c_idx > 0, |d| d.border_l_1().border_color(hex(pal.border_dim)))
                                    .when(align == TableAlign::Center, |d| d.text_center())
                                    .when(align == TableAlign::Right, |d| d.text_right())
                                    .child(self.render_rich_text(
                                        cell,
                                        workspace_root,
                                        pal,
                                        bid + 30 + r_idx * 16 + c_idx,
                                        push_history,
                                        self.u(11.0),
                                        hex(pal.fg).into(),
                                        false,
                                        cx,
                                    )),
                            );
                        }
                        tbl = tbl.child(trow);
                    }
                    col = col.child(tbl);
                }
                MdBlock::Rule => {
                    col = col.child(
                        div()
                            .w_full()
                            .h(px(1.0))
                            .bg(hex(pal.border))
                            .my(self.u(6.0)),
                    );
                }
                MdBlock::Embed { target, anchor, alias } => {
                    let display = alias.clone().unwrap_or_else(|| {
                        if let Some(a) = anchor {
                            format!("{target} › {a}")
                        } else {
                            target.clone()
                        }
                    });
                    col = col.child(
                        div()
                            .flex()
                            .items_center()
                            .gap(self.u(6.0))
                            .pl(self.u(10.0))
                            .pr(self.u(8.0))
                            .py(self.u(5.0))
                            .border_l_2()
                            .border_color(hex(pal.teal))
                            .bg(hex(pal.map_roles().embed_bg))
                            .rounded_r(self.u(4.0))
                            .text_size(self.u(11.5))
                            .text_color(hex(pal.dim))
                            .child(icon(Icon::Doc, 12.0 * s, pal.ink(pal.teal)))
                            .child(SharedString::from(display)),
                    );
                }
            }
        }

        col.into_any_element()
    }

    fn render_theme_menu(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> Option<AnyElement> {
        if !self.theme_menu_open {
            return None;
        }
        let s = self.s();
        let mut menu_list = div()
            .id("theme-menu-scroll")
            .max_h(self.u(520.0))
            .overflow_y_scroll()
            .p(self.u(6.0))
            .flex()
            .flex_col()
            .gap(self.u(3.0));

        for (idx, tid) in ThemeId::ALL.into_iter().enumerate() {
            if idx == 0 {
                menu_list = menu_list.child(
                    div()
                        .px(self.u(8.0))
                        .pt(self.u(2.0))
                        .pb(self.u(3.0))
                        .text_size(self.u(9.5))
                        .font_weight(FontWeight::BOLD)
                        .text_color(hex(pal.ink(pal.amber)))
                        .child("CLARITY · ALL COLOUR VISION"),
                );
            } else if idx == 2 {
                menu_list = menu_list.child(
                    div()
                        .px(self.u(8.0))
                        .pt(self.u(8.0))
                        .pb(self.u(3.0))
                        .border_t_1()
                        .border_color(hex(pal.border_dim))
                        .text_size(self.u(9.5))
                        .font_weight(FontWeight::BOLD)
                        .text_color(hex(pal.dim))
                        .child("CLARITY · PER-TYPE VARIANTS"),
                );
            }

            let tp = tid.palette();
            let active = tid == self.dock.theme;
            let mut swatches = div().flex().items_center().gap(px(3.0));
            for sw in tp.swatches() {
                swatches = swatches.child(
                    div()
                        .w(self.u(9.0))
                        .h(self.u(9.0))
                        .rounded(px(99.0))
                        .bg(hex(sw))
                        .border_1()
                        .border_color(hex(pal.border)),
                );
            }

            menu_list = menu_list.child(
                div()
                    .id(("theme-opt", idx))
                    .cursor_pointer()
                    .px(self.u(9.0))
                    .py(self.u(6.0))
                    .rounded(self.u(5.0))
                    .bg(if active { pal.tinted(pal.amber, 0x28) } else { hex(pal.panel) })
                    .border_1()
                    .border_color(hex(if active { pal.amber } else { pal.panel }))
                    .hover(|h| h.bg(hex(pal.btn_hover)))
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap(self.u(10.0))
                    .on_click(cx.listener(move |this, _, _, cx| {
                        cx.stop_propagation();
                        this.set_theme(tid, cx);
                    }))
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap(px(1.0))
                            .child(
                                div()
                                    .flex()
                                    .items_center()
                                    .gap(self.u(5.0))
                                    .text_size(self.u(11.5))
                                    .font_weight(if active { FontWeight::BOLD } else { FontWeight::SEMIBOLD })
                                    .text_color(hex(if active { pal.ink(pal.amber) } else { pal.fg }))
                                    .when(active, |d| d.child(icon(Icon::Check, 11.0 * s, pal.ink(pal.amber))))
                                    .child(tid.name()),
                            )
                            .child(
                                div()
                                    .text_size(self.u(10.0))
                                    .text_color(hex(pal.dim))
                                    .child(tid.remark()),
                            ),
                    )
                    .child(swatches),
            );
        }

        Some(
            div()
                .id("theme-backdrop")
                .absolute()
                .inset_0()
                .on_click(cx.listener(|this, _, _, cx| {
                    this.theme_menu_open = false;
                    cx.notify();
                }))
                .child(
                    div()
                        .id("theme-dropdown")
                        .absolute()
                        .top(self.u(TOP_BAR_H + 4.0))
                        .right(self.u(96.0))
                        .w(self.u(330.0))
                        .rounded(self.u(8.0))
                        .bg(hex(pal.panel))
                        .border_1()
                        .border_color(hex(pal.border_hi))
                        .shadow_lg()
                        .on_click(cx.listener(|_, _, _, cx| cx.stop_propagation()))
                        .child(menu_list),
                )
                .into_any_element(),
        )
    }

    fn render_floating_panels(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> Vec<AnyElement> {
        let mut out = Vec::new();
        for (idx, fl) in self.dock.floats.iter().enumerate() {
            let panel = fl.panel;
            let (ox, oy, ow, oh) = (fl.x, fl.y, fl.w, fl.h);
            let frame = div()
                .id(("float-panel", idx))
                .absolute()
                .left(px(ox))
                .top(px(oy))
                .w(px(ow))
                .h(px(oh))
                .rounded(self.u(7.0))
                .bg(hex(pal.panel))
                .border_1()
                .border_color(hex(pal.amber))
                .shadow_lg()
                .overflow_hidden()
                .flex()
                .flex_col()
                .child(self.render_panel_title_row(
                    &[panel],
                    panel,
                    pal,
                    true,
                    Some((ox, oy)),
                    700 + idx,
                    cx,
                ))
                .child(self.render_panel_body(panel, pal, cx))
                // Bottom-right resize grip
                .child(
                    div()
                        .id(("float-resize", idx))
                        .absolute()
                        .right_0()
                        .bottom_0()
                        .w(px(14.0))
                        .h(px(14.0))
                        .cursor_nwse_resize()
                        .bg(tint(pal.amber, 0x44))
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(move |this, ev: &gpui::MouseDownEvent, _, cx| {
                                cx.stop_propagation();
                                this.drag = Some(DragKind::ResizeFloat {
                                    panel,
                                    start_x: ev.position.x.into(),
                                    start_y: ev.position.y.into(),
                                    orig_w: ow,
                                    orig_h: oh,
                                });
                            }),
                        ),
                );
            out.push(frame.into_any_element());
        }
        out
    }

    fn render_sort_menu(&self, pal: &ThemePalette, cx: &mut Context<Self>) -> Option<AnyElement> {
        if !self.sort_menu_open {
            return None;
        }
        let s = self.s();
        let left_offset = SIDE_STRIP_W * s
            + if !self.dock.folded[DockEdge::Left.index()] && !self.dock.edges[DockEdge::Left.index()].is_empty() {
                self.dock.edge_sizes[DockEdge::Left.index()] + 4.0
            } else {
                0.0
            };

        let mut list = div()
            .p(self.u(6.0))
            .flex()
            .flex_col()
            .gap(self.u(3.0))
            .child(
                div()
                    .px(self.u(8.0))
                    .pt(self.u(2.0))
                    .pb(self.u(3.0))
                    .text_size(self.u(9.5))
                    .font_weight(FontWeight::BOLD)
                    .text_color(hex(pal.dim))
                    .child("SORT THREADS BY"),
            );

        for (idx, key) in SortKey::ALL.into_iter().enumerate() {
            let active = self.dock.sort_key == key;
            list = list.child(
                div()
                    .id(("sort-opt", idx))
                    .cursor_pointer()
                    .px(self.u(8.0))
                    .py(self.u(5.5))
                    .rounded(self.u(5.0))
                    .bg(if active { pal.tinted(pal.amber, 0x26) } else { hex(pal.panel) })
                    .border_1()
                    .border_color(hex(if active { pal.amber } else { pal.panel }))
                    .hover(|h| h.bg(hex(pal.btn_hover)))
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap(self.u(8.0))
                    .on_click(cx.listener(move |this, _, _, cx| {
                        cx.stop_propagation();
                        this.set_sort_key(key, cx);
                    }))
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap(px(1.0))
                            .child(
                                div()
                                    .flex()
                                    .items_center()
                                    .gap(self.u(5.0))
                                    .text_size(self.u(11.5))
                                    .font_weight(if active { FontWeight::BOLD } else { FontWeight::SEMIBOLD })
                                    .text_color(hex(if active { pal.ink(pal.amber) } else { pal.fg }))
                                    .when(active, |d| d.child(icon(Icon::Check, 11.0 * s, pal.ink(pal.amber))))
                                    .child(key.label()),
                            )
                            .child(
                                div()
                                    .text_size(self.u(9.5))
                                    .text_color(hex(pal.dim))
                                    .child(key.hint()),
                            ),
                    )
                    .when(active, |d| {
                        d.child(icon(
                            if self.dock.sort_desc { Icon::ArrowDown } else { Icon::ArrowUp },
                            12.0 * s,
                            pal.ink(pal.amber),
                        ))
                    }),
            );
        }

        // Toggle event order inside each thread
        list = list
            .child(
                div()
                    .px(self.u(8.0))
                    .pt(self.u(8.0))
                    .pb(self.u(3.0))
                    .border_t_1()
                    .border_color(hex(pal.border_dim))
                    .text_size(self.u(9.5))
                    .font_weight(FontWeight::BOLD)
                    .text_color(hex(pal.dim))
                    .child("EVENTS INSIDE THREADS"),
            )
            .child(
                div()
                    .id("sort-node-order")
                    .cursor_pointer()
                    .px(self.u(8.0))
                    .py(self.u(5.5))
                    .rounded(self.u(5.0))
                    .bg(hex(pal.drawer))
                    .border_1()
                    .border_color(hex(pal.border_dim))
                    .hover(|h| h.bg(hex(pal.btn_hover)))
                    .flex()
                    .items_center()
                    .justify_between()
                    .text_size(self.u(11.0))
                    .on_click(cx.listener(|this, _, _, cx| {
                        cx.stop_propagation();
                        this.dock.nodes_newest_first = !this.dock.nodes_newest_first;
                        this.sort_menu_open = false;
                        this.save_dock();
                        let lbl = if this.dock.nodes_newest_first {
                            "Thread events: Newest first"
                        } else {
                            "Thread events: Chronological"
                        };
                        this.flash_toast(lbl.into(), cx);
                    }))
                    .child(div().text_color(hex(pal.fg)).child(if self.dock.nodes_newest_first {
                        "Newest first"
                    } else {
                        "Chronological (oldest → newest)"
                    }))
                    .child(
                        div()
                            .text_size(self.u(10.0))
                            .font_weight(FontWeight::BOLD)
                            .text_color(hex(pal.ink(pal.amber)))
                            .child("Flip"),
                    ),
            );

        Some(
            div()
                .id("sort-backdrop")
                .absolute()
                .inset_0()
                .on_click(cx.listener(|this, _, _, cx| {
                    this.sort_menu_open = false;
                    cx.notify();
                }))
                .child(
                    div()
                        .id("sort-dropdown")
                        .absolute()
                        .top(self.u(TOP_BAR_H + TITLE_ROW_H + 4.0))
                        .left(px(left_offset + 120.0))
                        .w(self.u(290.0))
                        .rounded(self.u(8.0))
                        .bg(hex(pal.panel))
                        .border_1()
                        .border_color(hex(pal.border_hi))
                        .shadow_lg()
                        .on_click(cx.listener(|_, _, _, cx| cx.stop_propagation()))
                        .child(list),
                )
                .into_any_element(),
        )
    }

    fn render_drag_overlay(&self, pal: &ThemePalette) -> Option<AnyElement> {
        let DragKind::CarryPanel {
            panel,
            cur_x,
            cur_y,
            moving: true,
            ..
        } = self.drag?
        else {
            return None;
        };
        let s = self.s();
        let zone = self.drop_zone_for(cur_x, cur_y);
        let (ww, wh) = self.last_win_size;
        let top = TOP_BAR_H * s;
        let work_w = (ww - 2.0 * SIDE_STRIP_W * s).max(200.0);
        let work_h = (wh - TOP_BAR_H * s - BOTTOM_BAR_H * s).max(200.0);

        let (zx, zy, zw, zh) = match zone {
            DropZone::Left => (0.0, 0.0, 260.0, work_h),
            DropZone::Right => (work_w - 360.0, 0.0, 360.0, work_h),
            DropZone::RightSplit => (work_w - 360.0, work_h * 0.5, 360.0, work_h * 0.5),
            DropZone::Bottom => (0.0, work_h - 220.0, work_w, 220.0),
            DropZone::Float => (
                (cur_x - SIDE_STRIP_W * s - 120.0).clamp(12.0, (work_w - 300.0).max(12.0)),
                (cur_y - top - 16.0).clamp(12.0, (work_h - 200.0).max(12.0)),
                320.0,
                220.0,
            ),
        };

        let card_x = (cur_x - SIDE_STRIP_W * s - 70.0).clamp(0.0, (work_w - 180.0).max(0.0));
        let card_y = (cur_y - top - 14.0).clamp(0.0, (work_h - 32.0).max(0.0));

        Some(
            div()
                .absolute()
                .inset_0()
                .child(
                    div()
                        .absolute()
                        .left(px(zx))
                        .top(px(zy))
                        .w(px(zw.max(40.0)))
                        .h(px(zh.max(40.0)))
                        .bg(tint(pal.amber, 0x38))
                        .border_2()
                        .border_color(hex(pal.amber))
                        .flex()
                        .items_center()
                        .justify_center()
                        .child(
                            div()
                                .px(self.u(10.0))
                                .py(self.u(4.0))
                                .rounded(self.u(4.0))
                                .bg(hex(pal.panel))
                                .border_1()
                                .border_color(hex(pal.amber))
                                .text_size(self.u(12.0))
                                .font_weight(FontWeight::BOLD)
                                .text_color(hex(pal.ink(pal.amber)))
                                .child(zone.label()),
                        ),
                )
                .child(
                    div()
                        .absolute()
                        .left(px(card_x))
                        .top(px(card_y))
                        .h(self.u(28.0))
                        .px(self.u(10.0))
                        .rounded(self.u(5.0))
                        .bg(hex(pal.panel))
                        .border_1()
                        .border_color(hex(pal.amber))
                        .shadow_lg()
                        .flex()
                        .items_center()
                        .gap(self.u(6.0))
                        .child(icon(panel_icon(panel), 13.0 * s, pal.ink(pal.amber)))
                        .child(
                            div()
                                .text_size(self.u(11.5))
                                .font_weight(FontWeight::BOLD)
                                .text_color(hex(pal.fg))
                                .child(panel.title()),
                        ),
                )
                .into_any_element(),
        )
    }
}

impl Render for ThreadDeskView {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let vp = window.viewport_size();
        self.last_win_size = (f32::from(vp.width).max(640.0), f32::from(vp.height).max(480.0));
        let pal = self.dock.theme.palette();

        let left_pane = self.render_edge_pane(DockEdge::Left, &pal, cx);
        let left_handle = self.render_edge_resize_handle(DockEdge::Left, &pal, cx);
        let right_handle = self.render_edge_resize_handle(DockEdge::Right, &pal, cx);
        let right_pane = self.render_edge_pane(DockEdge::Right, &pal, cx);
        let bot_handle = self.render_edge_resize_handle(DockEdge::Bottom, &pal, cx);
        let bot_pane = self.render_edge_pane(DockEdge::Bottom, &pal, cx);

        let centre_and_bottom = div()
            .flex_1()
            .min_w_0()
            .h_full()
            .flex()
            .flex_col()
            .overflow_hidden()
            .child(self.render_centre(&pal, cx))
            .children(bot_handle)
            .children(bot_pane);

        let work_area = div()
            .relative()
            .flex_1()
            .min_w_0()
            .h_full()
            .flex()
            .flex_row()
            .overflow_hidden()
            .children(left_pane)
            .children(left_handle)
            .child(centre_and_bottom)
            .children(right_handle)
            .children(right_pane)
            .children(self.render_floating_panels(&pal, cx))
            .children(self.render_drag_overlay(&pal));

        div()
            .track_focus(&self.focus_handle)
            .on_key_down(cx.listener(Self::handle_key_down))
            .on_mouse_move(cx.listener(Self::handle_mouse_move))
            .on_mouse_up(MouseButton::Left, cx.listener(Self::handle_mouse_up))
            .font_family(FONT_SANS)
            .relative()
            .size_full()
            .bg(hex(pal.chassis))
            .text_color(hex(pal.fg))
            .flex()
            .flex_col()
            .overflow_hidden()
            .child(self.render_top_bar(&pal, cx))
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .w_full()
                    .flex()
                    .flex_row()
                    .overflow_hidden()
                    .child(self.render_side_strip(DockEdge::Left, &pal, cx))
                    .child(work_area)
                    .child(self.render_side_strip(DockEdge::Right, &pal, cx)),
            )
            .child(self.render_bottom_bar(&pal, cx))
            .children(self.render_theme_menu(&pal, cx))
            .children(self.render_sort_menu(&pal, cx))
    }
}

fn sort_strips(strips: &mut [&ThreadStrip], key: SortKey, desc: bool) {
    strips.sort_by(|a, b| {
        let ord = match key {
            SortKey::Time => a.sort_ts.cmp(&b.sort_ts),
            SortKey::Priority => {
                // Lower sort_rank = higher urgency, so flip rank when sorting descending (most urgent first)
                let rank_ord = b.sort_rank.cmp(&a.sort_rank);
                if rank_ord != std::cmp::Ordering::Equal {
                    rank_ord
                } else {
                    a.sort_ts.cmp(&b.sort_ts)
                }
            }
            SortKey::Activity => a
                .nodes
                .len()
                .cmp(&b.nodes.len())
                .then_with(|| a.sort_ts.cmp(&b.sort_ts)),
            SortKey::Status => a
                .status_badge
                .cmp(&b.status_badge)
                .then_with(|| b.sort_ts.cmp(&a.sort_ts)),
            SortKey::Project => a
                .project_name
                .to_ascii_lowercase()
                .cmp(&b.project_name.to_ascii_lowercase())
                .then_with(|| b.sort_ts.cmp(&a.sort_ts)),
            SortKey::Title => a
                .title
                .to_ascii_lowercase()
                .cmp(&b.title.to_ascii_lowercase()),
        };
        if desc { ord.reverse() } else { ord }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sorts_strips_by_time_activity_and_title() {
        let snap = demo_snapshot();
        let mut by_time_desc: Vec<&ThreadStrip> = snap.strips.iter().collect();
        sort_strips(&mut by_time_desc, SortKey::Time, true);
        assert_eq!(by_time_desc[0].id, "thr_waveguide"); // 19:50
        assert_eq!(by_time_desc[2].id, "thr_oversample"); // 19:33

        let mut by_time_asc: Vec<&ThreadStrip> = snap.strips.iter().collect();
        sort_strips(&mut by_time_asc, SortKey::Time, false);
        assert_eq!(by_time_asc[0].id, "tsk_verified_demo"); // oldest first (19:22)

        let mut by_title: Vec<&ThreadStrip> = snap.strips.iter().collect();
        sort_strips(&mut by_title, SortKey::Title, false);
        assert_eq!(by_title[0].id, "thr_audio"); // "Audio..."
        assert_eq!(by_title[1].id, "tsk_verified_demo"); // "DC blocker..."
        assert_eq!(by_title[3].id, "thr_waveguide"); // "Waveguide..."

        let mut by_activity: Vec<&ThreadStrip> = snap.strips.iter().collect();
        sort_strips(&mut by_activity, SortKey::Activity, false);
        assert_eq!(by_activity[0].id, "tsk_verified_demo"); // 1 node vs 2 vs 4
    }
}
