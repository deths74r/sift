//! Dockable, resizable, tabbable, foldable & floatable panel layout for Sift Watch.
//!
//! Panels live on Left, Right, or Bottom edges (either stacked as split cells or tabbed together),
//! can fold away to the 36px side strips / 32px bottom strip, fill the centre (maximise), or
//! float inside the work area. Layout & theme persist to `state_dir/watch_ui.json`.

use std::fs;
use std::path::Path;

use serde::{Deserialize, Serialize};

use crate::theme::ThemeId;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum PanelId {
    Reader,
    DocViewer,
    Facts,
}

impl PanelId {
    pub const ALL: [Self; 3] = [Self::Reader, Self::DocViewer, Self::Facts];

    pub const fn title(self) -> &'static str {
        match self {
            Self::Reader => "THREAD READER",
            Self::DocViewer => "PLAN VIEWER",
            Self::Facts => "WORKSPACE FACTS",
        }
    }

    #[allow(dead_code)]
    pub const fn short(self) -> &'static str {
        match self {
            Self::Reader => "READER",
            Self::DocViewer => "PLANS",
            Self::Facts => "FACTS",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum DockEdge {
    Left,
    Right,
    Bottom,
}

impl DockEdge {
    pub const ALL: [Self; 3] = [Self::Left, Self::Right, Self::Bottom];

    pub const fn index(self) -> usize {
        match self {
            Self::Left => 0,
            Self::Right => 1,
            Self::Bottom => 2,
        }
    }

    pub const fn label(self) -> &'static str {
        match self {
            Self::Left => "LEFT",
            Self::Right => "RIGHT",
            Self::Bottom => "BOTTOM",
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DockCell {
    pub tabs: Vec<PanelId>,
    pub active: PanelId,
    /// Relative share when multiple cells are split along the same edge.
    pub share: f32,
}

impl DockCell {
    pub fn single(panel: PanelId) -> Self {
        Self {
            tabs: vec![panel],
            active: panel,
            share: 1.0,
        }
    }

    pub fn tabbed(tabs: Vec<PanelId>, active: PanelId) -> Self {
        Self {
            tabs,
            active,
            share: 1.0,
        }
    }
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
pub struct FloatFrame {
    pub panel: PanelId,
    pub x: f32,
    pub y: f32,
    pub w: f32,
    pub h: f32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default, Serialize, Deserialize)]
pub enum SortKey {
    #[default]
    Priority,
    Time,
    Activity,
    Status,
    Project,
    Title,
}

impl SortKey {
    pub const ALL: [Self; 6] = [
        Self::Time,
        Self::Priority,
        Self::Activity,
        Self::Status,
        Self::Project,
        Self::Title,
    ];

    pub const fn label(self) -> &'static str {
        match self {
            Self::Priority => "Priority",
            Self::Time => "Time",
            Self::Activity => "Activity",
            Self::Status => "Status",
            Self::Project => "Project",
            Self::Title => "Title",
        }
    }

    pub const fn hint(self) -> &'static str {
        match self {
            Self::Priority => "Needs You & disputed first, then newest",
            Self::Time => "Pure chronological order by latest update",
            Self::Activity => "Number of events / messages in thread",
            Self::Status => "Grouped by status badge (MERGE?, SPLIT, TASK…)",
            Self::Project => "Grouped by workspace / project name",
            Self::Title => "Alphabetical by thread title",
        }
    }

    pub fn next(self) -> Self {
        let at = Self::ALL.iter().position(|k| *k == self).unwrap_or(0);
        Self::ALL[(at + 1) % Self::ALL.len()]
    }
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DockState {
    pub theme: ThemeId,
    pub ui_scale: f32,
    #[serde(default)]
    pub sort_key: SortKey,
    #[serde(default = "default_true")]
    pub sort_desc: bool,
    #[serde(default)]
    pub nodes_newest_first: bool,
    #[serde(default)]
    pub docs_sort_alpha: bool,
    /// Cells docked on Left (0), Right (1), Bottom (2).
    pub edges: [Vec<DockCell>; 3],
    /// Pixel sizes of Left width, Right width, Bottom height.
    pub edge_sizes: [f32; 3],
    /// Folded state of Left (0), Right (1), Bottom (2).
    pub folded: [bool; 3],
    /// Optional floating panels over the work area.
    pub floats: Vec<FloatFrame>,
    /// Optional panel maximised into the centre area.
    pub maximised: Option<PanelId>,
}

impl Default for DockState {
    fn default() -> Self {
        Self {
            theme: ThemeId::ClarityDark,
            ui_scale: 1.0,
            sort_key: SortKey::Priority,
            sort_desc: true,
            nodes_newest_first: false,
            docs_sort_alpha: false,
            edges: [
                // Left edge: Workspace Facts (folded by default so side strip stays crisp & spacious)
                vec![DockCell::single(PanelId::Facts)],
                // Right edge: Thread Reader & Plan Viewer tabbed together (click Split to stack them!)
                vec![DockCell::tabbed(
                    vec![PanelId::Reader, PanelId::DocViewer],
                    PanelId::Reader,
                )],
                // Bottom edge: empty by default (drag any panel down to dock bottom!)
                vec![],
            ],
            edge_sizes: [290.0, 560.0, 260.0],
            folded: [true, false, true],
            floats: Vec::new(),
            maximised: None,
        }
    }
}

impl DockState {
    pub fn load_or_default(path: &Path) -> Self {
        let Ok(raw) = fs::read_to_string(path) else {
            return Self::default();
        };
        let Ok(mut state) = serde_json::from_str::<Self>(&raw) else {
            return Self::default();
        };
        state.sanitize();
        state
    }

    pub fn save(&self, path: &Path) {
        if let Some(parent) = path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        if let Ok(json) = serde_json::to_string_pretty(self) {
            let _ = fs::write(path, json);
        }
    }

    fn sanitize(&mut self) {
        self.ui_scale = self.ui_scale.clamp(0.85, 1.35);
        self.edge_sizes[0] = self.edge_sizes[0].clamp(220.0, 560.0);
        self.edge_sizes[1] = self.edge_sizes[1].clamp(300.0, 920.0);
        self.edge_sizes[2] = self.edge_sizes[2].clamp(180.0, 540.0);
        // Ensure every PanelId exists somewhere
        for p in PanelId::ALL {
            if self.find_panel_edge(p).is_none() && !self.is_floating(p) {
                self.edges[DockEdge::Right.index()].push(DockCell::single(p));
            }
        }
    }

    pub fn find_panel_edge(&self, panel: PanelId) -> Option<(DockEdge, usize)> {
        for edge in DockEdge::ALL {
            for (idx, cell) in self.edges[edge.index()].iter().enumerate() {
                if cell.tabs.contains(&panel) {
                    return Some((edge, idx));
                }
            }
        }
        None
    }

    pub fn is_floating(&self, panel: PanelId) -> bool {
        self.floats.iter().any(|f| f.panel == panel)
    }

    pub fn is_panel_visible(&self, panel: PanelId) -> bool {
        if self.maximised == Some(panel) || self.is_floating(panel) {
            return true;
        }
        if let Some((edge, idx)) = self.find_panel_edge(panel) {
            return !self.folded[edge.index()] && self.edges[edge.index()][idx].active == panel;
        }
        false
    }

    pub fn edge_panels(&self, edge: DockEdge) -> Vec<PanelId> {
        let mut out = Vec::new();
        for cell in &self.edges[edge.index()] {
            for &p in &cell.tabs {
                out.push(p);
            }
        }
        out
    }

    pub fn remove_panel(&mut self, panel: PanelId) {
        for edge in DockEdge::ALL {
            let cells = &mut self.edges[edge.index()];
            for cell in cells.iter_mut() {
                cell.tabs.retain(|&p| p != panel);
                if cell.active == panel {
                    if let Some(&first) = cell.tabs.first() {
                        cell.active = first;
                    }
                }
            }
            cells.retain(|c| !c.tabs.is_empty());
        }
        self.floats.retain(|f| f.panel != panel);
        if self.maximised == Some(panel) {
            self.maximised = None;
        }
    }

    /// Bring a panel into view wherever it lives (unfolding its edge and selecting its tab).
    pub fn reveal_panel(&mut self, panel: PanelId) {
        if self.maximised.is_some() && self.maximised != Some(panel) {
            self.maximised = None;
        }
        if self.is_floating(panel) {
            // Bring to front
            if let Some(pos) = self.floats.iter().position(|f| f.panel == panel) {
                let f = self.floats.remove(pos);
                self.floats.push(f);
            }
            return;
        }
        if let Some((edge, idx)) = self.find_panel_edge(panel) {
            self.folded[edge.index()] = false;
            self.edges[edge.index()][idx].active = panel;
        } else {
            self.dock_to_edge(panel, DockEdge::Right, false);
        }
    }

    /// Side-strip tab click behavior:
    /// - If showing on that edge -> fold the edge away.
    /// - If folded -> unfold with this panel active.
    /// - If behind another tab -> switch to this tab.
    pub fn click_strip_tab(&mut self, panel: PanelId) {
        if self.maximised == Some(panel) {
            self.maximised = None;
            return;
        }
        if let Some((edge, idx)) = self.find_panel_edge(panel) {
            let ei = edge.index();
            if self.folded[ei] {
                self.folded[ei] = false;
                self.edges[ei][idx].active = panel;
            } else if self.edges[ei][idx].active == panel {
                self.folded[ei] = true;
            } else {
                self.edges[ei][idx].active = panel;
            }
        } else {
            self.reveal_panel(panel);
        }
    }

    /// Dock a panel onto an edge (either tabbed into the first cell, or as its own split cell).
    pub fn dock_to_edge(&mut self, panel: PanelId, edge: DockEdge, split_new_cell: bool) {
        self.remove_panel(panel);
        let ei = edge.index();
        if split_new_cell || self.edges[ei].is_empty() {
            self.edges[ei].push(DockCell::single(panel));
        } else {
            let cell = &mut self.edges[ei][0];
            if !cell.tabs.contains(&panel) {
                cell.tabs.push(panel);
            }
            cell.active = panel;
        }
        self.folded[ei] = false;
    }

    /// Dock a panel directly into a specific cell as a tab.
    #[allow(dead_code)]
    pub fn tab_with(&mut self, panel: PanelId, target_edge: DockEdge, target_cell: usize) {
        if let Some((e, c)) = self.find_panel_edge(panel) {
            if e == target_edge && c == target_cell {
                self.edges[e.index()][c].active = panel;
                self.folded[e.index()] = false;
                return;
            }
        }
        self.remove_panel(panel);
        let ei = target_edge.index();
        if let Some(cell) = self.edges[ei].get_mut(target_cell) {
            if !cell.tabs.contains(&panel) {
                cell.tabs.push(panel);
            }
            cell.active = panel;
        } else {
            self.edges[ei].push(DockCell::single(panel));
        }
        self.folded[ei] = false;
    }

    /// Split a panel out of a shared tabbed cell into its own split cell on the same edge!
    pub fn split_panel(&mut self, panel: PanelId) -> bool {
        let Some((edge, idx)) = self.find_panel_edge(panel) else {
            return false;
        };
        let ei = edge.index();
        if self.edges[ei][idx].tabs.len() <= 1 {
            return false;
        }
        self.edges[ei][idx].tabs.retain(|&p| p != panel);
        if self.edges[ei][idx].active == panel {
            if let Some(&first) = self.edges[ei][idx].tabs.first() {
                self.edges[ei][idx].active = first;
            }
        }
        self.edges[ei].insert(idx + 1, DockCell::single(panel));
        self.folded[ei] = false;
        true
    }

    /// Toggle floating overlay window for a panel.
    pub fn toggle_float(&mut self, panel: PanelId) {
        if self.is_floating(panel) {
            self.dock_to_edge(panel, DockEdge::Right, false);
        } else {
            self.remove_panel(panel);
            self.floats.push(FloatFrame {
                panel,
                x: 160.0,
                y: 80.0,
                w: 680.0,
                h: 520.0,
            });
        }
    }

    /// Toggle maximising a panel into the centre area.
    pub fn toggle_maximise(&mut self, panel: PanelId) {
        if self.maximised == Some(panel) {
            self.maximised = None;
        } else {
            self.maximised = Some(panel);
        }
    }

    /// Fold the panel's edge away (or close floating / unmaximise).
    pub fn fold_or_close(&mut self, panel: PanelId) {
        if self.maximised == Some(panel) {
            self.maximised = None;
            return;
        }
        if self.is_floating(panel) {
            self.dock_to_edge(panel, DockEdge::Right, false);
            self.folded[DockEdge::Right.index()] = true;
            return;
        }
        if let Some((edge, _)) = self.find_panel_edge(panel) {
            self.folded[edge.index()] = true;
        }
    }

    /// Cycle a panel's dock edge (Right -> Bottom -> Left -> Right).
    pub fn cycle_edge(&mut self, panel: PanelId) {
        let next = match self.find_panel_edge(panel).map(|(e, _)| e) {
            Some(DockEdge::Right) => DockEdge::Bottom,
            Some(DockEdge::Bottom) => DockEdge::Left,
            Some(DockEdge::Left) | None => DockEdge::Right,
        };
        self.dock_to_edge(panel, next, false);
    }

    pub fn cycle_ui_scale(&mut self) {
        self.ui_scale = if self.ui_scale < 0.95 {
            1.0
        } else if self.ui_scale < 1.05 {
            1.1
        } else if self.ui_scale < 1.18 {
            1.2
        } else {
            0.9
        };
    }

    pub fn scale_label(&self) -> String {
        format!("{}%", (self.ui_scale * 100.0).round() as i32)
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum DragKind {
    ResizeEdge {
        edge: DockEdge,
        start_px: f32,
        start_size: f32,
    },
    ResizeSplit {
        edge: DockEdge,
        cell_idx: usize,
        start_px: f32,
        start_a: f32,
        start_b: f32,
    },
    CarryPanel {
        panel: PanelId,
        start_x: f32,
        start_y: f32,
        cur_x: f32,
        cur_y: f32,
        moving: bool,
    },
    MoveFloat {
        panel: PanelId,
        start_x: f32,
        start_y: f32,
        orig_x: f32,
        orig_y: f32,
    },
    ResizeFloat {
        panel: PanelId,
        start_x: f32,
        start_y: f32,
        orig_w: f32,
        orig_h: f32,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DropZone {
    Left,
    Right,
    RightSplit,
    Bottom,
    Float,
}

impl DropZone {
    pub const fn label(self) -> &'static str {
        match self {
            Self::Left => "DOCK LEFT",
            Self::Right => "DOCK RIGHT",
            Self::RightSplit => "SPLIT RIGHT",
            Self::Bottom => "DOCK BOTTOM",
            Self::Float => "FLOAT HERE",
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn split_and_dock_roundtrip() {
        let mut dock = DockState::default();
        assert!(dock.split_panel(PanelId::DocViewer));
        assert_eq!(dock.edges[DockEdge::Right.index()].len(), 2);

        dock.dock_to_edge(PanelId::DocViewer, DockEdge::Bottom, false);
        assert_eq!(dock.find_panel_edge(PanelId::DocViewer), Some((DockEdge::Bottom, 0)));
        assert!(!dock.folded[DockEdge::Bottom.index()]);

        dock.toggle_float(PanelId::DocViewer);
        assert!(dock.is_floating(PanelId::DocViewer));

        dock.toggle_float(PanelId::DocViewer);
        assert!(!dock.is_floating(PanelId::DocViewer));
        assert_eq!(dock.find_panel_edge(PanelId::DocViewer).map(|(e, _)| e), Some(DockEdge::Right));
    }
}
