//! GPU-accelerated curved Transit-Loom Map, 3-Detent Vault Transit Strip, and Obsidian Local Star Graph.
//!
//! Built directly on `gpui 0.3.0`'s native `canvas`, `PathBuilder` (`cubic_bezier_to`, `stroke`, `fill`,
//! `dash_array`), `linear_gradient`, and `ShapedLine` text painting — zero CPU SVG rasterization.

use std::cell::RefCell;
use std::collections::HashMap;
use std::f32::consts::PI;
use std::rc::Rc;
use std::sync::Arc;

use gpui::{
    AnyElement, App, Bounds, Font, FontStyle, FontWeight, Hsla, PathBuilder, Pixels, Point,
    SharedString, TextAlign, TextRun, Window, canvas, fill, linear_color_stop, linear_gradient,
    point, prelude::*, px, size,
};

use crate::fonts::{FONT_MONO, FONT_SANS};
use crate::graph::{
    BacklinkRelation, EdgeKind, FocusTarget, ProjectGraph, StarNeighbor, StationKind, StrandStatus,
};
use crate::theme::{MapRoles, ThemePalette, hex, tint};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StripDetent {
    Compact,  // 34px
    Standard, // 82px
    Expanded, // 168px (5-lane mini-Meso)
}

impl StripDetent {
    pub const fn height_px(self) -> f32 {
        match self {
            Self::Compact => 34.0,
            Self::Standard => 82.0,
            Self::Expanded => 168.0,
        }
    }

    pub const fn next(self) -> Self {
        match self {
            Self::Compact => Self::Standard,
            Self::Standard => Self::Expanded,
            Self::Expanded => Self::Compact,
        }
    }
}

#[derive(Debug, Clone)]
pub struct HitTarget {
    pub id: String,
    pub note_id: String,
    pub label: String,
    pub citation: String,
    pub center: Point<Pixels>,
    pub radius: f32,
    pub is_folded_run: bool,
}

#[derive(Debug, Clone)]
pub struct StarHitTarget {
    pub note_id: String,
    pub station_id: String,
    pub center: Point<Pixels>,
    pub radius: f32,
}

pub type SharedHitTargets = Rc<RefCell<Vec<HitTarget>>>;
pub type SharedStarTargets = Rc<RefCell<Vec<StarHitTarget>>>;

/// Smoothstep $s(t) = 3t^2 - 2t^3$ for monotone Macro ↔ Meso morphing.
#[inline]
pub fn smoothstep(t: f32) -> f32 {
    let u = t.clamp(0.0, 1.0);
    u * u * (3.0 - 2.0 * u)
}

/// Linear interpolation bounded strictly between `a` and `b`.
#[inline]
pub fn lerp(a: f32, b: f32, t: f32) -> f32 {
    a + (b - a) * t
}

/// Exact maximum slope of horizontal cubic Hermite $y(x) = y_0 + \Delta y (3u^2 - 2u^3)$: $1.5 |\Delta y| / |\Delta x|$.
#[inline]
#[allow(dead_code)]
pub fn max_hermite_slope(dx: f32, dy: f32) -> f32 {
    if dx.abs() < 1e-3 {
        f32::INFINITY
    } else {
        1.5 * dy.abs() / dx.abs()
    }
}

/// Build a horizontal monotone cubic Hermite curve (zero slope at both endpoints) using exact cubic Bezier control points.
fn push_hermite(b: &mut PathBuilder, x0: f32, y0: f32, x1: f32, y1: f32) {
    let dx = (x1 - x0) * 0.5;
    b.move_to(point(px(x0), px(y0)));
    b.cubic_bezier_to(
        point(px(x1), px(y1)),
        point(px(x0 + dx), px(y0)),
        point(px(x1 - dx), px(y1)),
    );
}

fn paint_hermite_stroke(
    window: &mut Window,
    x0: f32,
    y0: f32,
    x1: f32,
    y1: f32,
    width: f32,
    color: Hsla,
    dash: Option<&[f32]>,
) {
    let mut builder = PathBuilder::stroke(px(width));
    if let Some(d) = dash {
        let arr: Vec<Pixels> = d.iter().map(|v| px(*v)).collect();
        builder = builder.dash_array(&arr);
    }
    push_hermite(&mut builder, x0, y0, x1, y1);
    if let Ok(path) = builder.build() {
        window.paint_path(path, color);
    }
}

fn paint_line_stroke(
    window: &mut Window,
    x0: f32,
    y0: f32,
    x1: f32,
    y1: f32,
    width: f32,
    color: Hsla,
    dash: Option<&[f32]>,
) {
    let mut builder = PathBuilder::stroke(px(width));
    if let Some(d) = dash {
        let arr: Vec<Pixels> = d.iter().map(|v| px(*v)).collect();
        builder = builder.dash_array(&arr);
    }
    builder.move_to(point(px(x0), px(y0)));
    builder.line_to(point(px(x1), px(y1)));
    if let Ok(path) = builder.build() {
        window.paint_path(path, color);
    }
}

fn paint_arch(
    window: &mut Window,
    x0: f32,
    y0: f32,
    x1: f32,
    y1: f32,
    lift_y: f32,
    width: f32,
    color: Hsla,
    dash: Option<&[f32]>,
) {
    let mut builder = PathBuilder::stroke(px(width));
    if let Some(d) = dash {
        let arr: Vec<Pixels> = d.iter().map(|v| px(*v)).collect();
        builder = builder.dash_array(&arr);
    }
    let mid_x = (x0 + x1) * 0.5;
    let ctrl_y = y0.min(y1) + lift_y;
    builder.move_to(point(px(x0), px(y0)));
    builder.curve_to(point(px(x1), px(y1)), point(px(mid_x), px(ctrl_y)));
    if let Ok(path) = builder.build() {
        window.paint_path(path, color);
    }
}

fn paint_circle(
    window: &mut Window,
    cx_p: f32,
    cy_p: f32,
    radius: f32,
    fill_color: Option<Hsla>,
    stroke_color: Option<(Hsla, f32)>,
) {
    let steps = 24;
    if let Some(fc) = fill_color {
        let mut b = PathBuilder::fill();
        for i in 0..=steps {
            let a = (i as f32 / steps as f32) * 2.0 * PI;
            let p = point(px(cx_p + radius * a.cos()), px(cy_p + radius * a.sin()));
            if i == 0 {
                b.move_to(p);
            } else {
                b.line_to(p);
            }
        }
        b.close();
        if let Ok(path) = b.build() {
            window.paint_path(path, fc);
        }
    }
    if let Some((sc, sw)) = stroke_color {
        let mut b = PathBuilder::stroke(px(sw));
        for i in 0..=steps {
            let a = (i as f32 / steps as f32) * 2.0 * PI;
            let p = point(px(cx_p + radius * a.cos()), px(cy_p + radius * a.sin()));
            if i == 0 {
                b.move_to(p);
            } else {
                b.line_to(p);
            }
        }
        b.close();
        if let Ok(path) = b.build() {
            window.paint_path(path, sc);
        }
    }
}

fn paint_diamond(
    window: &mut Window,
    cx_p: f32,
    cy_p: f32,
    radius: f32,
    fill_color: Option<Hsla>,
    stroke_color: Option<(Hsla, f32)>,
) {
    let pts = [
        point(px(cx_p), px(cy_p - radius)),
        point(px(cx_p + radius), px(cy_p)),
        point(px(cx_p), px(cy_p + radius)),
        point(px(cx_p - radius), px(cy_p)),
    ];
    if let Some(fc) = fill_color {
        let mut b = PathBuilder::fill();
        b.move_to(pts[0]);
        for p in &pts[1..] {
            b.line_to(*p);
        }
        b.close();
        if let Ok(path) = b.build() {
            window.paint_path(path, fc);
        }
    }
    if let Some((sc, sw)) = stroke_color {
        let mut b = PathBuilder::stroke(px(sw));
        b.move_to(pts[0]);
        for p in &pts[1..] {
            b.line_to(*p);
        }
        b.close();
        if let Ok(path) = b.build() {
            window.paint_path(path, sc);
        }
    }
}

fn paint_star_seed(window: &mut Window, cx_p: f32, cy_p: f32, r_outer: f32, color: Hsla) {
    let r_inner = r_outer * 0.38;
    let mut b = PathBuilder::fill();
    for i in 0..8 {
        let angle = (i as f32) * (PI / 4.0) - PI / 2.0;
        let r = if i % 2 == 0 { r_outer } else { r_inner };
        let p = point(px(cx_p + r * angle.cos()), px(cy_p + r * angle.sin()));
        if i == 0 {
            b.move_to(p);
        } else {
            b.line_to(p);
        }
    }
    b.close();
    if let Ok(path) = b.build() {
        window.paint_path(path, color);
    }
}

fn paint_label(
    window: &mut Window,
    cx: &mut App,
    text: &str,
    x: f32,
    y: f32,
    size_px: f32,
    color: Hsla,
    weight: FontWeight,
    mono: bool,
    align: TextAlign,
) {
    if text.is_empty() {
        return;
    }
    let clean = text.replace('\n', " ");
    let family = if mono { FONT_MONO } else { FONT_SANS };
    let font = Font {
        family: SharedString::from(family),
        features: Default::default(),
        fallbacks: None,
        weight,
        style: FontStyle::Normal,
    };
    let run = TextRun {
        len: clean.len(),
        font,
        color,
        background_color: None,
        underline: None,
        strikethrough: None,
    };
    let shaped = window.text_system().shape_line(
        SharedString::from(clean),
        px(size_px),
        &[run],
        None,
    );
    let w = f32::from(shaped.width);
    let draw_x = match align {
        TextAlign::Left => x,
        TextAlign::Center => x - w * 0.5,
        TextAlign::Right => x - w,
    };
    let _ = shaped.paint(
        point(px(draw_x), px(y)),
        px(size_px * 1.25),
        TextAlign::Left,
        None,
        window,
        cx,
    );
}

#[inline]
fn with_alpha(c: u32, a: f32) -> Hsla {
    let byte = (a.clamp(0.0, 1.0) * 255.0).round() as u8;
    tint(c, byte).into()
}

fn measure_label_width(
    window: &mut Window,
    text: &str,
    size_px: f32,
    weight: FontWeight,
    mono: bool,
) -> f32 {
    if text.is_empty() {
        return 0.0;
    }
    let clean = text.replace('\n', " ");
    let family = if mono { FONT_MONO } else { FONT_SANS };
    let font = Font {
        family: SharedString::from(family),
        features: Default::default(),
        fallbacks: None,
        weight,
        style: FontStyle::Normal,
    };
    let run = TextRun {
        len: clean.len(),
        font,
        color: Hsla::transparent_black(),
        background_color: None,
        underline: None,
        strikethrough: None,
    };
    let shaped = window.text_system().shape_line(
        SharedString::from(clean),
        px(size_px),
        &[run],
        None,
    );
    f32::from(shaped.width)
}

#[derive(Debug, Clone, Copy)]
pub struct Rect2D {
    pub x0: f32,
    pub y0: f32,
    pub x1: f32,
    pub y1: f32,
}

impl Rect2D {
    pub fn new(x0: f32, y0: f32, x1: f32, y1: f32) -> Self {
        Self { x0, y0, x1, y1 }
    }

    pub fn intersects(&self, other: &Rect2D, margin: f32) -> bool {
        !(self.x1 + margin <= other.x0
            || other.x1 + margin <= self.x0
            || self.y1 + margin <= other.y0
            || other.y1 + margin <= self.y0)
    }

    pub fn inside(&self, bounds: &Rect2D) -> bool {
        self.x0 >= bounds.x0 && self.x1 <= bounds.x1 && self.y0 >= bounds.y0 && self.y1 <= bounds.y1
    }
}

/// Deterministic collision-free label placer: reserves occupied rectangles for glyphs/pills/labels
/// and places candidate labels in priority order across `(below, above, right, left)` slots.
pub struct LabelPlacer {
    bounds: Rect2D,
    occupied: Vec<Rect2D>,
    margin: f32,
}

impl LabelPlacer {
    pub fn new(bounds: Rect2D, margin: f32) -> Self {
        Self {
            bounds,
            occupied: Vec::new(),
            margin,
        }
    }

    pub fn reserve(&mut self, r: Rect2D) {
        self.occupied.push(r);
    }

    pub fn try_place(&mut self, r: Rect2D) -> bool {
        if !r.inside(&self.bounds) {
            return false;
        }
        if self.occupied.iter().any(|o| o.intersects(&r, self.margin)) {
            return false;
        }
        self.occupied.push(r);
        true
    }

    /// Try clean non-midline slots around `(ax, ay)`.
    /// `allow_side`: only true for terminal endpoints (`NeedsMerge`, `LiveHead`) so labels NEVER sit on top of horizontal lines!
    pub fn place_around(&mut self, ax: f32, ay: f32, w: f32, h: f32, gap: f32, allow_side: bool) -> Option<(f32, f32)> {
        let mut candidates = vec![
            // Below centered
            (ax - w * 0.5, ay + gap),
            // Above centered
            (ax - w * 0.5, ay - gap - h),
            // Above right-aligned (great for NOW on the far right!)
            (ax - w + 12.0, ay - gap - h),
            // Below right-aligned
            (ax - w + 12.0, ay + gap),
            // Below left-aligned (great near left edge)
            (ax - 10.0, ay + gap),
            // Above left-aligned
            (ax - 10.0, ay - gap - h),
        ];
        if allow_side {
            // Terminal endpoints (worktree diamonds, NOW) can sit neatly to the right
            candidates.insert(0, (ax + gap + 4.0, ay - h * 0.5));
            candidates.push((ax - gap - 4.0 - w, ay - h * 0.5));
        }
        for (x, y) in candidates {
            let rect = Rect2D::new(x, y, x + w, y + h);
            if self.try_place(rect) {
                return Some((x, y));
            }
        }
        None
    }
}

#[allow(dead_code)]
pub struct MapRenderParams {
    pub graph: Arc<ProjectGraph>,
    pub pal: ThemePalette,
    pub morph_t: f32,
    pub pan_x: f32,
    pub zoom_x: f32,
    pub hovered_station: Option<String>,
    pub selected_station: Option<String>,
    pub focus: FocusTarget,
    pub run_expanded: bool,
    pub hits: SharedHitTargets,
}

/// Paint the Macro ↔ Meso interactive GPU Transit-Loom Canvas.
pub fn render_main_map_canvas(params: MapRenderParams) -> AnyElement {
    canvas(
        |bounds, _window, _cx| bounds,
        move |bounds, _, window, cx| {
            let mut hit_list = Vec::<HitTarget>::new();
            let ox = f32::from(bounds.origin.x);
            let oy = f32::from(bounds.origin.y);
            let w = f32::from(bounds.size.width).max(320.0);
            let h = f32::from(bounds.size.height).max(260.0);

            let roles = params.pal.map_roles();
            let s = smoothstep(params.morph_t);
            let pal = params.pal;

            // Background canvas fill
            window.paint_quad(fill(bounds, hex(pal.chassis)));

            let pad_l = 44.0_f32;
            let pad_r = 46.0_f32;
            let span_w = (w - pad_l - pad_r).max(200.0);
            let ux = |u: f32| -> f32 {
                ox + pad_l + ((u / 1000.0) * span_w * params.zoom_x) + params.pan_x
            };

            let focus_story = params.graph.why_story_for(&params.focus);
            let is_station_lit = |sid: &str, strand_id: &str| -> f32 {
                if let Some(ref st) = focus_story {
                    if st.lit_stations.iter().any(|x| x == sid)
                        || st.lit_strands.iter().any(|x| x == strand_id)
                    {
                        1.0
                    } else {
                        0.22
                    }
                } else {
                    1.0
                }
            };

            if params.graph.is_demo {
                paint_demo_transit_loom(
                    window,
                    cx,
                    ox,
                    oy,
                    w,
                    h,
                    s,
                    &ux,
                    &params,
                    &roles,
                    &is_station_lit,
                    &mut hit_list,
                );
            } else {
                paint_live_transit_loom(
                    window,
                    cx,
                    ox,
                    oy,
                    w,
                    h,
                    s,
                    &ux,
                    &params,
                    &roles,
                    &is_station_lit,
                    &mut hit_list,
                );
            }

            // Store hit targets for mouse hover/click dispatch
            *params.hits.borrow_mut() = hit_list;
        },
    )
    .size_full()
    .into_any_element()
}

#[allow(clippy::too_many_arguments)]
fn paint_demo_transit_loom(
    window: &mut Window,
    cx: &mut App,
    ox: f32,
    oy: f32,
    w: f32,
    h: f32,
    s: f32,
    ux: &dyn Fn(f32) -> f32,
    params: &MapRenderParams,
    roles: &MapRoles,
    is_lit: &dyn Fn(&str, &str) -> f32,
    hits: &mut Vec<HitTarget>,
) {
    let pal = params.pal;
    let g = &params.graph;

    // Macro vertical anchors (v1 terrace lower, v2 terrace upper)
    let macro_v1 = oy + h * 0.62;
    let macro_v2 = oy + h * 0.44;

    // Meso 5-lane Y anchors (0 = Waveguide Clamp, 1 = Core DSP, 2 = 2x RT Lock, 3 = Audio QA, 4 = 4x Retired)
    let meso_top = oy + 114.0;
    let lane_gap = ((h - 190.0) / 4.2).clamp(64.0, 114.0);
    let meso_y = |lane: usize| -> f32 { meso_top + (lane as f32) * lane_gap };

    // Monotone interpolated lane Y positions between Macro and Meso
    let y_wg = lerp(macro_v2 + 44.0, meso_y(0), s);
    let y_core = lerp(macro_v1, meso_y(1), s);
    let y_rt2x = lerp(macro_v2, meso_y(2), s);
    let y_qa = lerp(macro_v2, meso_y(3), s);
    let y_os4x = lerp(macro_v1, meso_y(4), s);

    // Key horizontal coordinates
    let x_shape = ux(46.0);
    let x_simd0 = ux(138.0);
    let x_simd1 = ux(178.0);
    let x_run_l = ux(202.0);
    let x_run_r = ux(296.0);
    let x_4cb = ux(324.0);
    let x_ef62 = ux(346.0);
    let x_rev = ux(402.0);
    let x_d9a6 = ux(442.0);
    let x_weir_l = ux(462.0);
    let x_weir_c = ux(520.0);
    let x_weir_r = ux(578.0);
    let x_e559 = ux(600.0);
    let x_clasp = ux(642.0);
    let x_gate = ux(758.0);
    let x_now = ux(918.0);
    let x_tag = ux(974.0);

    // 1. Subtle vertical stage zone guides + shared top stage headers
    let macro_alpha = ((0.35 - params.morph_t) / 0.35).clamp(0.0, 1.0);
    let meso_alpha = ((params.morph_t - 0.65) / 0.35).clamp(0.0, 1.0);

    for stg in &g.stages {
        let sx0 = ux(stg.u_start);
        let sx1 = ux(stg.u_end);
        let smid = (sx0 + sx1) * 0.5;
        paint_line_stroke(
            window,
            sx0,
            oy + 18.0,
            sx0,
            oy + h - 22.0,
            1.0,
            with_alpha(pal.border_dim, 0.38),
            Some(&[2.0, 5.0]),
        );
        // Shared stage column header (never doubles during morph!)
        paint_label(
            window,
            cx,
            &stg.header,
            smid,
            oy + 18.0,
            12.0,
            with_alpha(pal.faint, 0.92),
            FontWeight::SEMIBOLD,
            false,
            TextAlign::Center,
        );
        // Single-baseline Macro captions (zero zig-zag, Plan Rev 2 excluded)
        if macro_alpha > 0.02 && !stg.caption.is_empty() && !stg.is_pivot_event {
            paint_label(
                window,
                cx,
                &stg.caption,
                smid,
                oy + 38.0,
                12.0,
                with_alpha(pal.dim, 0.85 * macro_alpha),
                FontWeight::NORMAL,
                false,
                TextAlign::Center,
            );
        }
    }

    // Meso Swiss column landmark headers (borderless, NOW colored only)
    if meso_alpha > 0.02 {
        let hy = oy + 48.0;
        paint_label(window, cx, "SHAPING · 8D99B3C", x_shape, hy, 12.0, with_alpha(pal.dim, 0.9 * meso_alpha), FontWeight::SEMIBOLD, false, TextAlign::Left);
        paint_label(window, cx, "PLAN REV 2", x_weir_c, hy, 12.0, with_alpha(pal.dim, 0.95 * meso_alpha), FontWeight::SEMIBOLD, false, TextAlign::Center);
        paint_label(window, cx, "» WIN 11 → FEDORA 45 · 14m ago", x_gate, hy, 12.0, with_alpha(pal.dim, 0.9 * meso_alpha), FontWeight::SEMIBOLD, false, TextAlign::Center);
        paint_label(window, cx, "● NOW", x_now, hy, 12.0, with_alpha(pal.ink(roles.now), meso_alpha), FontWeight::BOLD, false, TextAlign::Center);
    }

    // Macro terrace guide rails (v1 / v2)
    if macro_alpha > 0.02 {
        paint_line_stroke(window, ox + 30.0, macro_v1, ox + w - 24.0, macro_v1, 1.0, with_alpha(pal.border_dim, 0.35 * macro_alpha), Some(&[2.0, 6.0]));
        paint_line_stroke(window, ox + 30.0, macro_v2, ox + w - 24.0, macro_v2, 1.0, with_alpha(pal.border_dim, 0.35 * macro_alpha), Some(&[2.0, 6.0]));
        paint_label(window, cx, "v1", ox + 14.0, macro_v1 - 8.0, 12.0, with_alpha(pal.faint, macro_alpha), FontWeight::MEDIUM, true, TextAlign::Left);
        paint_label(window, cx, "v2", ox + 14.0, macro_v2 - 8.0, 12.0, with_alpha(pal.faint, macro_alpha), FontWeight::MEDIUM, true, TextAlign::Left);
    }

    // Meso subtle lane guide hairlines
    if meso_alpha > 0.02 {
        for lane in 0..5 {
            let ly = meso_y(lane);
            paint_line_stroke(
                window,
                ox + 8.0,
                ly,
                ox + w - 20.0,
                ly,
                1.0,
                with_alpha(pal.border_dim, 0.25 * meso_alpha),
                None,
            );
        }
    }

    // 2. Translucent Amber Plan Rev 2 Refraction Zone (morphs single rectangle smoothly!)
    let weir_hover = params.hovered_station.as_deref() == Some("weir")
        || matches!(params.focus, FocusTarget::NeedsYou | FocusTarget::Stage(_));
    let weir_wash_alpha = if weir_hover {
        if pal.is_light { 0.20 } else { 0.22 }
    } else {
        if pal.is_light { 0.11 } else { 0.13 }
    };
    let weir_top = lerp(macro_v2 - 36.0, meso_y(0) - 34.0, s);
    let weir_bot = lerp(macro_v1 + 42.0, meso_y(4) + 34.0, s);
    let weir_h = (weir_bot - weir_top).max(40.0);
    let half_w = (x_weir_r - x_weir_l) * 0.5;
    window.paint_quad(fill(
        Bounds::new(point(px(x_weir_l), px(weir_top)), size(px(half_w), px(weir_h))),
        linear_gradient(
            90.0,
            linear_color_stop(with_alpha(roles.pivot, 0.0), 0.0),
            linear_color_stop(with_alpha(roles.pivot, weir_wash_alpha), 1.0),
        ),
    ));
    window.paint_quad(fill(
        Bounds::new(point(px(x_weir_c), px(weir_top)), size(px(half_w), px(weir_h))),
        linear_gradient(
            90.0,
            linear_color_stop(with_alpha(roles.pivot, weir_wash_alpha), 0.0),
            linear_color_stop(with_alpha(roles.pivot, 0.0), 1.0),
        ),
    ));
    // Crisp 1px amber center hairline (stops cleanly clear of Macro "Plan Rev 2" text)
    let hairline_bot = if s < 0.3 { macro_v1 + 14.0 } else { weir_bot };
    paint_line_stroke(
        window,
        x_weir_c,
        weir_top,
        x_weir_c,
        hairline_bot,
        1.0,
        with_alpha(roles.pivot, if weir_hover { 0.85 } else { 0.55 }),
        None,
    );

    // Full-height dashed Win 11 -> Fedora 45 OS handoff vertical axis break (Meso) & NOW hairline
    if meso_alpha > 0.05 {
        paint_line_stroke(
            window,
            x_gate,
            oy + 68.0,
            x_gate,
            weir_bot,
            1.2,
            with_alpha(roles.mainline, 0.52 * meso_alpha),
            Some(&[4.0, 5.0]),
        );
        paint_line_stroke(
            window,
            x_now,
            oy + 68.0,
            x_now,
            weir_bot,
            1.0,
            with_alpha(roles.now, 0.42 * meso_alpha),
            None,
        );
    }

    // 3. Core DSP Foundation mainline + early consult arch + SIMD worktree siding + <=45° Hermite merge to 9917a64
    let a_core = is_lit("d9a6", "core");
    paint_line_stroke(window, x_shape, y_core, x_d9a6, y_core, 2.6, with_alpha(roles.mainline, a_core), None);
    // Early consult arch (above)
    paint_arch(window, x_shape + 22.0, y_core - 3.0, x_simd0 - 4.0, y_core - 3.0, -34.0, 1.6, with_alpha(roles.consult, a_core * 0.9), Some(&[3.0, 4.0]));
    paint_circle(window, (x_shape + 22.0 + x_simd0 - 4.0) * 0.5, y_core - 20.0, 3.0, Some(with_alpha(roles.consult, a_core)), None);
    // SIMD worktree siding (below)
    {
        let mut b = PathBuilder::stroke(px(2.0));
        b.move_to(point(px(x_simd0), px(y_core)));
        b.line_to(point(px(x_simd0 + 10.0), px(y_core + 18.0)));
        b.line_to(point(px(x_simd1 - 10.0), px(y_core + 18.0)));
        b.line_to(point(px(x_simd1), px(y_core)));
        if let Ok(p) = b.build() {
            window.paint_path(p, with_alpha(roles.worktree, a_core));
        }
    }
    // Smooth <=45° monotone Hermite merge from d9a6ec1 into ◆ 9917a64!
    paint_hermite_stroke(window, x_d9a6, y_core, x_clasp, y_rt2x, 2.6, with_alpha(roles.mainline, a_core.max(is_lit("clasp", "rt2x") * 0.7)), None);

    // Folded 14-commit run capsule on Core DSP (in Meso)
    if meso_alpha > 0.2 {
        let cap_h = 22.0;
        let cap_w = (x_run_r - x_run_l).max(96.0);
        let cap_bounds = Bounds::new(
            point(px(x_run_l), px(y_core - cap_h * 0.5)),
            size(px(cap_w), px(cap_h)),
        );
        window.paint_quad(fill(cap_bounds, hex(pal.panel)));
        // Capsule border
        let mut cb = PathBuilder::stroke(px(1.5));
        cb.move_to(point(px(x_run_l + 8.0), px(y_core - cap_h * 0.5)));
        cb.line_to(point(px(x_run_l + cap_w - 8.0), px(y_core - cap_h * 0.5)));
        cb.line_to(point(px(x_run_l + cap_w), px(y_core)));
        cb.line_to(point(px(x_run_l + cap_w - 8.0), px(y_core + cap_h * 0.5)));
        cb.line_to(point(px(x_run_l + 8.0), px(y_core + cap_h * 0.5)));
        cb.line_to(point(px(x_run_l), px(y_core)));
        cb.close();
        if let Ok(path) = cb.build() {
            window.paint_path(path, with_alpha(roles.mainline, a_core));
        }
        paint_label(
            window,
            cx,
            if params.run_expanded { "14 commits · ▴" } else { "14 commits · 3d" },
            x_run_l + cap_w * 0.5,
            y_core - 7.5,
            12.0,
            with_alpha(pal.ink(roles.mainline), a_core),
            FontWeight::MEDIUM,
            false,
            TextAlign::Center,
        );
        hits.push(HitTarget {
            id: "run14".into(),
            note_id: "Stage-1-Core-DSP".into(),
            label: "14 commits · 3d (click to fold/unfold)".into(),
            citation: "Derived · git log f71cc0c..4cb4f85".into(),
            center: point(px(x_run_l + cap_w * 0.5), px(y_core)),
            radius: cap_w * 0.45,
            is_folded_run: true,
        });

        // If expanded, render crisp inline bead tray right below Core DSP!
        if params.run_expanded {
            let tray_y = y_core + 26.0;
            let tray_w = (cap_w + 110.0).min(340.0);
            let tray_x = (x_run_l - 24.0).max(ox + 16.0);
            window.paint_quad(fill(
                Bounds::new(point(px(tray_x), px(tray_y)), size(px(tray_w), px(34.0))),
                hex(pal.panel),
            ));
            paint_line_stroke(window, tray_x + 12.0, tray_y + 16.0, tray_x + tray_w - 12.0, tray_y + 16.0, 1.5, with_alpha(roles.mainline, 0.7), None);
            let n = g.folded_run_commits.len().max(1);
            for (i, c) in g.folded_run_commits.iter().enumerate() {
                let bx = tray_x + 22.0 + (i as f32 / (n - 1).max(1) as f32) * (tray_w - 92.0);
                let col = if c.is_worktree_edit { roles.worktree } else { roles.mainline };
                paint_circle(window, bx, tray_y + 16.0, 4.0, Some(hex(col).into()), None);
                if i == 0 || i == 2 || i + 1 == n {
                    paint_label(window, cx, &c.sha, bx, tray_y + 20.0, 11.5, with_alpha(pal.dim, 0.9), FontWeight::NORMAL, true, TextAlign::Center);
                }
            }
            paint_label(window, cx, "▴ Fold", tray_x + tray_w - 10.0, tray_y + 8.0, 12.0, with_alpha(pal.faint, 0.9), FontWeight::MEDIUM, false, TextAlign::Right);
        }
    }

    // 4. 4× Oversampling Path (retired at Plan Rev 2) + Blind Review Cl × Cx lens + discarded proto siding
    let a_4x = is_lit("rev148", "os4x");
    paint_line_stroke(window, x_ef62, y_os4x, x_weir_l, y_os4x, 2.5, with_alpha(roles.mainline, a_4x), None);
    // Discarded 4x proto siding below
    {
        let mut b = PathBuilder::stroke(px(1.8));
        b.move_to(point(px(x_ef62 + 8.0), px(y_os4x)));
        b.line_to(point(px(x_ef62 + 20.0), px(y_os4x + 18.0)));
        b.line_to(point(px(x_ef62 + 44.0), px(y_os4x + 18.0)));
        if let Ok(p) = b.build() {
            window.paint_path(p, with_alpha(roles.worktree, a_4x));
        }
        // Flat discard end-cap
        paint_line_stroke(window, x_ef62 + 44.0, y_os4x + 13.0, x_ef62 + 44.0, y_os4x + 23.0, 2.0, with_alpha(roles.worktree, a_4x), None);
    }
    // Blind Review Cl × Cx lens above
    paint_arch(window, x_rev - 28.0, y_os4x - 22.0, x_rev + 28.0, y_os4x - 22.0, -14.0, 1.5, with_alpha(roles.consult, a_4x), None);
    paint_arch(window, x_rev - 28.0, y_os4x - 22.0, x_rev + 28.0, y_os4x - 22.0, 14.0, 1.5, with_alpha(roles.consult, a_4x), None);
    paint_line_stroke(window, x_rev - 22.0, y_os4x - 16.0, x_rev - 18.0, y_os4x - 2.0, 1.2, with_alpha(roles.consult, a_4x * 0.7), Some(&[2.0, 3.0]));
    paint_line_stroke(window, x_rev + 22.0, y_os4x - 16.0, x_rev + 18.0, y_os4x - 2.0, 1.2, with_alpha(roles.consult, a_4x * 0.7), Some(&[2.0, 3.0]));
    paint_label(window, cx, "Cl × Cx", x_rev, y_os4x - 29.0, 12.0, with_alpha(pal.ink(roles.consult), a_4x), FontWeight::SEMIBOLD, false, TextAlign::Center);
    paint_label(window, cx, "1.94 ms > 1.50 ms", x_rev - 26.0, y_os4x - 52.0, 12.0, with_alpha(pal.ink(pal.alert), a_4x), FontWeight::SEMIBOLD, false, TextAlign::Center);
    // Flat retirement end-cap on left edge of Weir + dotted deferred post-M7 ghost tail
    paint_line_stroke(window, x_weir_l, y_os4x - 7.0, x_weir_l, y_os4x + 7.0, 2.2, with_alpha(roles.pivot, a_4x), None);
    paint_line_stroke(window, x_weir_l + 6.0, y_os4x, x_e559 + 24.0, y_os4x, 1.4, with_alpha(roles.retired, a_4x * 0.7), Some(&[3.0, 5.0]));
    paint_circle(window, x_e559 + 24.0, y_os4x, 4.5, None, Some((with_alpha(roles.retired, a_4x * 0.75), 1.4)));
    paint_label(
        window,
        cx,
        if s < 0.5 { "4× Oversampling (v1) · retired" } else { "deferred post-M7" },
        x_e559 + 24.0,
        y_os4x + 12.0,
        12.0,
        with_alpha(pal.faint, a_4x * 0.85),
        FontWeight::NORMAL,
        false,
        TextAlign::Center,
    );

    // 5. Golden Plan Rev 2 Refraction Ribbon (4× end-cap → 2× RT Lock ✦ seed) + Upward Inferred Arc to Waveguide Clamp
    let a_pivot = is_lit("weir", "rt2x");
    // Translucent outer glow ribbon + crisp inner golden Hermite spine
    paint_hermite_stroke(window, x_weir_l, y_os4x, x_weir_r, y_rt2x, 8.5, with_alpha(roles.pivot, a_pivot * 0.25), None);
    paint_hermite_stroke(window, x_weir_l, y_os4x, x_weir_r, y_rt2x, 2.8, with_alpha(roles.pivot, a_pivot), None);
    paint_star_seed(window, x_weir_r, y_rt2x, 6.0, with_alpha(roles.pivot, a_pivot));

    // Upward Inferred dashed amber arc from Plan Rev 2 Weir axis up into Waveguide Clamp ✧ (Meso)
    let a_wg = is_lit("wg", "wg");
    if s > 0.25 {
        let inf_y0 = y_wg + 28.0;
        let inf_alpha = if weir_hover || matches!(params.focus, FocusTarget::NeedsYou) {
            0.95 * s
        } else {
            0.58 * s
        } * a_wg;
        paint_hermite_stroke(window, x_weir_c, inf_y0, x_weir_r, y_wg, 1.5, with_alpha(roles.pivot, inf_alpha), Some(&[4.0, 4.0]));
        paint_circle(window, x_weir_c, inf_y0, 2.5, Some(with_alpha(roles.pivot, inf_alpha)), None);
        paint_star_seed(window, x_weir_r, y_wg, 5.2, with_alpha(roles.pivot, inf_alpha));
        // Subtle planned guide line from ✧ to ◇
        paint_line_stroke(window, x_weir_r + 8.0, y_wg, x_now - 10.0, y_wg, 1.0, with_alpha(pal.border, 0.35 * s * a_wg), Some(&[2.0, 6.0]));
    }

    // 6. 2× Real-Time Lock mainline (✦ → e559fdd → ◆ 9917a64 → » Win 11 → Fedora 45)
    paint_line_stroke(window, x_weir_r, y_rt2x, x_gate, y_rt2x, 2.8, with_alpha(roles.mainline, a_pivot), None);

    // 7. True Git Worktree Fork: Waveguide Clamp (±0.98) forks in SOLID COPPER off ◆ 9917a64 → ◇ awaiting merge!
    if s < 0.35 {
        // Macro clean lower siding off 9917a64 terminating at its own ◇ (cleanly left of NOW!)
        let x_wg_macro = x_now - 96.0;
        let mut b = PathBuilder::stroke(px(2.4));
        b.move_to(point(px(x_clasp), px(y_rt2x)));
        b.line_to(point(px(x_clasp + 30.0), px(y_wg)));
        b.line_to(point(px(x_wg_macro - 8.0), px(y_wg)));
        if let Ok(p) = b.build() {
            window.paint_path(p, with_alpha(roles.worktree, a_wg));
        }
        paint_diamond(window, x_wg_macro, y_wg, 7.5, Some(hex(pal.chassis).into()), Some((with_alpha(roles.needs_you, a_wg), 2.2)));
        paint_diamond(window, x_wg_macro, y_wg, 3.0, Some(with_alpha(roles.needs_you, a_wg)), None);
        paint_label(window, cx, "Waveguide Clamp", x_wg_macro - 8.0, y_wg + 14.0, 12.5, with_alpha(pal.fg, a_wg), FontWeight::SEMIBOLD, false, TextAlign::Right);
        paint_label(window, cx, "Claude awaiting merge · 42/42", x_wg_macro - 8.0, y_wg + 30.0, 12.0, with_alpha(pal.ink(roles.needs_you), a_wg), FontWeight::MEDIUM, false, TextAlign::Right);
        hits.push(HitTarget {
            id: "wg".into(),
            note_id: "Waveguide-Clamp".into(),
            label: "Waveguide Clamp (±0.98) · awaiting merge".into(),
            citation: "Recorded · dispatch_jobs job_d385d261 @ 9917a64".into(),
            center: point(px(x_wg_macro), px(y_wg)),
            radius: 18.0,
            is_folded_run: false,
        });
    } else {
        // Meso smooth monotone copper Hermite curve sweeping cleanly up from ◆ 9917a64 to ◇ at NOW!
        paint_hermite_stroke(window, x_clasp, y_rt2x, x_now, y_wg, 2.5, with_alpha(roles.worktree, a_wg), None);
        paint_diamond(window, x_now, y_wg, 8.5, Some(hex(pal.chassis).into()), Some((with_alpha(roles.needs_you, a_wg), 2.4)));
        paint_diamond(window, x_now, y_wg, 3.2, Some(with_alpha(roles.needs_you, a_wg)), None);
        // Anchored cleanly close to ◇ with calm muted subtitle
        paint_label(window, cx, "Claude awaiting your merge", x_now - 14.0, y_wg - 34.0, 12.5, with_alpha(pal.ink(roles.needs_you), a_wg), FontWeight::SEMIBOLD, false, TextAlign::Right);
        paint_label(window, cx, "42/42 pass · Codex approved", x_now - 14.0, y_wg - 18.0, 12.0, with_alpha(pal.dim, a_wg), FontWeight::NORMAL, false, TextAlign::Right);
        hits.push(HitTarget {
            id: "wg".into(),
            note_id: "Waveguide-Clamp".into(),
            label: "Waveguide Clamp (±0.98) · awaiting merge".into(),
            citation: "Recorded · dispatch_jobs job_d385d261 @ 9917a64".into(),
            center: point(px(x_now), px(y_wg)),
            radius: 18.0,
            is_folded_run: false,
        });
    }

    // 8. Post-merge v2 Mainline continuing through Win 11 → Fedora 45 into cyan Audio QA → ◉ NOW → Stage 3 forecast!
    let a_qa = is_lit("now", "qa");
    if s < 0.35 {
        paint_line_stroke(window, x_gate, y_qa, x_now, y_qa, 2.8, with_alpha(roles.now, a_qa), None);
    } else {
        paint_hermite_stroke(window, x_gate, y_rt2x, x_now - 56.0, y_qa, 2.8, with_alpha(roles.now, a_qa), None);
        paint_line_stroke(window, x_now - 56.0, y_qa, x_now, y_qa, 2.8, with_alpha(roles.now, a_qa), None);
    }
    // Live consult arch (Codex → Claude · 38s) above Audio QA
    let c0 = x_now - 64.0;
    let c1 = x_now - 8.0;
    paint_arch(window, c0, y_qa - 4.0, c1, y_qa - 4.0, -34.0, 1.6, with_alpha(roles.consult, a_qa), Some(&[3.0, 4.0]));
    let cmid = (c0 + c1) * 0.5;
    paint_circle(window, cmid, y_qa - 20.0, 8.0, Some(hex(pal.chassis).into()), Some((with_alpha(roles.consult, a_qa), 1.5)));
    paint_label(window, cx, "?", cmid, y_qa - 27.5, 12.0, with_alpha(pal.ink(roles.consult), a_qa), FontWeight::BOLD, false, TextAlign::Center);
    if s < 0.35 {
        paint_label(window, cx, "Codex → Claude · 38s", cmid, y_qa - 44.0, 12.0, with_alpha(pal.ink(roles.consult), a_qa), FontWeight::MEDIUM, false, TextAlign::Center);
    } else {
        paint_label(window, cx, "Codex qualifying Fedora QA · r-123", x_now, y_qa + 16.0, 12.0, with_alpha(pal.ink(roles.now), a_qa), FontWeight::MEDIUM, false, TextAlign::Right);
        paint_label(window, cx, "Codex → Claude · 38s", x_now, y_qa + 33.0, 12.0, with_alpha(pal.ink(roles.consult), a_qa), FontWeight::NORMAL, false, TextAlign::Right);
        // Calm "2 new · 14m" delta cue
        let dx = x_now - 235.0;
        if dx > x_gate + 16.0 {
            paint_label(window, cx, "● 2 new · 14m", dx, y_qa + 16.0, 12.0, with_alpha(pal.ink(roles.now), a_qa * 0.85), FontWeight::MEDIUM, false, TextAlign::Left);
        }
    }

    // Stage 3 forecast dotted tail past NOW
    paint_line_stroke(window, x_now + 9.0, y_qa, x_tag - 6.0, y_qa, 1.5, with_alpha(roles.forecast, a_qa * 0.55), Some(&[3.0, 5.0]));
    paint_circle(window, x_tag, y_qa, 5.0, None, Some((with_alpha(roles.forecast, a_qa * 0.65), 1.4)));
    if s < 0.35 {
        paint_label(window, cx, "Stage 3 · M7 Tag", x_tag - 18.0, y_qa - 28.0, 12.0, with_alpha(pal.fg, a_qa * 0.85), FontWeight::MEDIUM, false, TextAlign::Center);
        paint_label(window, cx, "NOW · Fedora QA", x_now + 6.0, y_qa + 16.0, 12.0, with_alpha(pal.ink(roles.now), a_qa), FontWeight::SEMIBOLD, false, TextAlign::Center);
        paint_label(window, cx, "Codex qualifying", x_now + 6.0, y_qa + 32.0, 12.0, with_alpha(pal.dim, a_qa), FontWeight::NORMAL, false, TextAlign::Center);
    }

    // 9. Station Glyphs & Labels + Hit Registration
    // Shaping ○
    paint_circle(window, x_shape, y_core, 6.0, Some(hex(pal.chassis).into()), Some((with_alpha(roles.mainline, a_core), 2.4)));
    if s < 0.5 {
        paint_label(window, cx, "Shaping", x_shape, y_core + 12.0, 12.0, with_alpha(pal.fg, a_core), FontWeight::SEMIBOLD, false, TextAlign::Left);
        paint_label(window, cx, "8d99b3c", x_shape, y_core + 28.0, 12.0, with_alpha(pal.faint, a_core), FontWeight::NORMAL, true, TextAlign::Left);
    } else {
        paint_label(window, cx, "f71cc0c", x_shape, y_core + 12.0, 12.0, with_alpha(pal.dim, a_core), FontWeight::NORMAL, true, TextAlign::Left);
    }
    paint_label(window, cx, "2 consults", (x_shape + x_simd0) * 0.5, y_core - 38.0, 12.0, with_alpha(pal.ink(roles.consult), a_core), FontWeight::MEDIUM, false, TextAlign::Center);
    paint_label(window, cx, "SIMD filter · 18/18", (x_simd0 + x_simd1) * 0.5 + 16.0, y_core + 24.0, 12.0, with_alpha(pal.ink(roles.worktree), a_core), FontWeight::MEDIUM, false, TextAlign::Center);
    hits.push(HitTarget { id: "shape".into(), note_id: "V3-Master-Roadmap".into(), label: "Shaping · 8d99b3c".into(), citation: "Recorded · plan v1 locked".into(), center: point(px(x_shape), px(y_core)), radius: 16.0, is_folded_run: false });

    // 4cb4f85 & d9a6ec1
    paint_circle(window, x_4cb, y_core, 4.0, Some(with_alpha(roles.mainline, a_core)), None);
    paint_circle(window, x_d9a6, y_core, 4.5, Some(hex(pal.chassis).into()), Some((with_alpha(roles.mainline, a_core), 2.0)));
    if meso_alpha > 0.2 {
        paint_label(window, cx, "4cb4f85", x_4cb, y_core + 12.0, 12.0, with_alpha(pal.dim, a_core * meso_alpha), FontWeight::NORMAL, true, TextAlign::Center);
        paint_label(window, cx, "d9a6ec1", x_d9a6 - 6.0, y_core - 22.0, 12.0, with_alpha(pal.dim, a_core * meso_alpha), FontWeight::NORMAL, true, TextAlign::Right);
    }
    hits.push(HitTarget { id: "d9a6".into(), note_id: "Stage-1-Core-DSP".into(), label: "Core DSP · d9a6ec1".into(), citation: "Recorded · git commit d9a6ec1".into(), center: point(px(x_d9a6), px(y_core)), radius: 16.0, is_folded_run: false });

    // ef62a29 & Blind review hit
    paint_circle(window, x_ef62, y_os4x, 4.5, Some(with_alpha(roles.mainline, a_4x)), None);
    if meso_alpha > 0.2 {
        paint_label(window, cx, "ef62a29", x_ef62 - 6.0, y_os4x - 20.0, 12.0, with_alpha(pal.dim, a_4x * meso_alpha), FontWeight::NORMAL, true, TextAlign::Right);
    }
    paint_label(window, cx, "4× proto discarded", x_ef62 + 30.0, y_os4x + 28.0, 12.0, with_alpha(pal.ink(roles.worktree), a_4x), FontWeight::NORMAL, false, TextAlign::Center);
    hits.push(HitTarget { id: "rev148".into(), note_id: "Blind-Review-audio-rs-148".into(), label: "Blind Review · audio-rs#148 (1.94 ms)".into(), citation: "Recorded · independent blind review".into(), center: point(px(x_rev), px(y_os4x - 16.0)), radius: 22.0, is_folded_run: false });

    // Plan Rev 2 Weir click target
    if s < 0.35 {
        paint_diamond(window, x_weir_l, y_os4x, 6.0, Some(with_alpha(roles.pivot, a_pivot)), None);
        paint_label(window, cx, "Plan Rev 2", x_weir_c, macro_v1 + 20.0, 12.5, with_alpha(pal.ink(roles.pivot), a_pivot), FontWeight::SEMIBOLD, false, TextAlign::Center);
        paint_label(window, cx, "Stage 2 refraction", x_weir_c, macro_v1 + 36.0, 12.0, with_alpha(pal.faint, a_pivot), FontWeight::NORMAL, false, TextAlign::Center);
    }
    hits.push(HitTarget { id: "weir".into(), note_id: "Plan-Rev-2-ADR".into(), label: "Plan Rev 2 · ADR (refraction pivot)".into(), citation: "Recorded · decisions dec_rev2_2x_lock".into(), center: point(px(x_weir_c), px((y_os4x + y_rt2x) * 0.5)), radius: 28.0, is_folded_run: false });

    // e559fdd & Merge ◆ 9917a64
    paint_circle(window, x_e559, y_rt2x, 4.0, Some(with_alpha(roles.mainline, a_pivot)), None);
    paint_diamond(window, x_clasp, y_rt2x, 6.5, Some(with_alpha(roles.mainline, a_pivot)), None);
    if s < 0.35 {
        paint_label(window, cx, "Merge 9917a64", x_clasp, y_rt2x - 36.0, 12.5, with_alpha(pal.fg, a_pivot), FontWeight::SEMIBOLD, false, TextAlign::Center);
        paint_label(window, cx, "2 parents", x_clasp, y_rt2x - 20.0, 12.0, with_alpha(pal.faint, a_pivot), FontWeight::NORMAL, false, TextAlign::Center);
    } else {
        paint_label(window, cx, "e559fdd", x_e559, y_rt2x + 14.0, 12.0, with_alpha(pal.dim, a_pivot), FontWeight::NORMAL, true, TextAlign::Center);
        paint_label(window, cx, "1.18 ms · 0 xruns", x_e559, y_rt2x + 30.0, 12.0, with_alpha(pal.ink(pal.green), a_pivot), FontWeight::MEDIUM, false, TextAlign::Center);
        paint_label(window, cx, "9917a64", x_clasp + 14.0, y_rt2x + 14.0, 12.0, with_alpha(pal.ink(roles.mainline), a_pivot), FontWeight::SEMIBOLD, true, TextAlign::Left);
    }
    hits.push(HitTarget { id: "clasp".into(), note_id: "M7-Stage-2-Plan".into(), label: "Merge 9917a64 · 2× Real-Time Lock".into(), citation: "Recorded · edit_merged · 2 parents".into(), center: point(px(x_clasp), px(y_rt2x)), radius: 18.0, is_folded_run: false });

    // OS Handoff chevron ≫
    paint_label(window, cx, "»", x_gate, y_rt2x - 9.0, 16.0, with_alpha(pal.ink(roles.mainline), a_qa), FontWeight::BOLD, false, TextAlign::Center);
    if s < 0.35 {
        paint_label(window, cx, "Win 11 → Fedora 45", x_gate + 6.0, y_rt2x - 36.0, 12.5, with_alpha(pal.fg, a_qa), FontWeight::SEMIBOLD, false, TextAlign::Center);
        paint_label(window, cx, "OS handoff · 14m ago", x_gate + 6.0, y_rt2x - 20.0, 12.0, with_alpha(pal.faint, a_qa), FontWeight::NORMAL, false, TextAlign::Center);
    }
    hits.push(HitTarget { id: "handoff".into(), note_id: "Handoff-Win11-Fedora45".into(), label: "Handoff · Win 11 → Fedora 45".into(), citation: "Recorded · handoffs hnd_win11_f45".into(), center: point(px(x_gate), px(y_rt2x)), radius: 18.0, is_folded_run: false });

    // Live NOW node ◉
    paint_circle(window, x_now, y_qa, 11.5, Some(with_alpha(roles.now, a_qa * 0.22)), None);
    paint_circle(window, x_now, y_qa, 6.5, Some(hex(pal.chassis).into()), Some((with_alpha(roles.now, a_qa), 2.5)));
    paint_circle(window, x_now, y_qa, 3.0, Some(with_alpha(roles.now, a_qa)), None);
    hits.push(HitTarget { id: "now".into(), note_id: "Live-Consult-Jitter-38s".into(), label: "NOW · Codex qualifying Fedora QA".into(), citation: "Recorded · live consult 38s".into(), center: point(px(x_now), px(y_qa)), radius: 18.0, is_folded_run: false });
    hits.push(HitTarget { id: "m7tag".into(), note_id: "M7-Stage-2-Evidence".into(), label: "Stage 3 · M7 Tag (forecast)".into(), citation: "Forecast · post-QA release tag".into(), center: point(px(x_tag), px(y_qa)), radius: 16.0, is_folded_run: false });

    // Hover ring highlight on hovered station
    if let Some(ref hid) = params.hovered_station {
        if let Some(ht) = hits.iter().find(|x| &x.id == hid) {
            paint_circle(
                window,
                f32::from(ht.center.x),
                f32::from(ht.center.y),
                14.0,
                None,
                Some((with_alpha(roles.now, 0.9), 1.8)),
            );
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn paint_live_transit_loom(
    window: &mut Window,
    cx: &mut App,
    ox: f32,
    oy: f32,
    w: f32,
    h: f32,
    s: f32,
    ux: &dyn Fn(f32) -> f32,
    params: &MapRenderParams,
    roles: &MapRoles,
    is_lit: &dyn Fn(&str, &str) -> f32,
    hits: &mut Vec<HitTarget>,
) {
    let pal = params.pal;
    let g = &params.graph;

    // Clean label cross-fade: Macro labels fade out by t=0.22, Meso labels fade in over 0.78..1.0!
    let macro_alpha = ((0.22 - params.morph_t) / 0.22).clamp(0.0, 1.0);
    let meso_alpha = ((params.morph_t - 0.78) / 0.22).clamp(0.0, 1.0);

    // 1. Stage columns & headers
    for stg in &g.stages {
        let sx0 = ux(stg.u_start);
        let sx1 = ux(stg.u_end);
        let smid = (sx0 + sx1) * 0.5;
        paint_line_stroke(
            window,
            sx0,
            oy + 18.0,
            sx0,
            oy + h - 22.0,
            1.0,
            with_alpha(pal.border_dim, 0.36),
            Some(&[2.0, 5.0]),
        );
        paint_label(
            window,
            cx,
            &stg.header,
            smid,
            oy + 16.0,
            12.0,
            with_alpha(pal.faint, 0.92),
            FontWeight::SEMIBOLD,
            false,
            TextAlign::Center,
        );
        if macro_alpha > 0.02 && !stg.caption.is_empty() {
            paint_label(
                window,
                cx,
                &stg.caption,
                smid,
                oy + 35.0,
                12.0,
                with_alpha(pal.dim, 0.85 * macro_alpha),
                FontWeight::NORMAL,
                false,
                TextAlign::Center,
            );
        }
    }

    // 2. Terraced Macro Y & Multi-lane Meso Y coordinate maps!
    // Macro: Trunk sits at v1 (`oy + h * 0.56`), active branch/merged arc terraces UP to v2 (`v1 - row_step`),
    // worktrees peel cleanly BELOW mainline (`v1 + row_step`, `v1 + 2*row_step`) — NEVER a single flat line!
    let row_step = ((h - 170.0) / 4.2).clamp(52.0, 86.0);
    let macro_v1 = (oy + h * 0.56).clamp(oy + 140.0, oy + h - 120.0);
    let macro_row_y = |row: i8| -> f32 {
        (macro_v1 - (row as f32) * row_step).clamp(oy + 88.0, oy + h - 54.0)
    };

    let n_lanes = g.strands.len().max(1);
    let meso_top = oy + 96.0;
    let lane_gap = if n_lanes <= 1 {
        0.0
    } else {
        ((h - 164.0) / (n_lanes as f32 - 1.0)).clamp(62.0, 128.0)
    };
    let meso_lane_y = |lane: usize| -> f32 {
        if n_lanes == 1 {
            oy + h * 0.52
        } else {
            meso_top + (lane as f32) * lane_gap
        }
    };

    let strand_y = |strand_id: &str| -> f32 {
        if let Some(st) = g.strand(strand_id) {
            lerp(macro_row_y(st.macro_row), meso_lane_y(st.lane), s)
        } else {
            macro_v1
        }
    };
    let strand_color = |strand_id: &str| -> u32 {
        match g.strand(strand_id).map(|st| (st.kind, st.status)) {
            Some((crate::graph::StrandKind::Worktree, _)) | Some((_, StrandStatus::NeedsMerge)) => roles.worktree,
            Some((crate::graph::StrandKind::Branch, StrandStatus::Active)) | Some((_, StrandStatus::Active)) => roles.now,
            Some((crate::graph::StrandKind::Branch, StrandStatus::Merged)) => roles.pivot,
            Some((_, StrandStatus::Retired)) => roles.retired,
            _ => roles.mainline,
        }
    };

    // Subtle Macro terrace guide hairlines (`v1` / `v2`) when >= 2 terrace rows exist
    let has_upper_terrace = g.strands.iter().any(|st| st.macro_row >= 1);
    if macro_alpha > 0.02 && has_upper_terrace {
        let y_v1 = macro_row_y(0);
        let y_v2 = macro_row_y(1);
        paint_line_stroke(window, ox + 30.0, y_v1, ox + w - 24.0, y_v1, 1.0, with_alpha(pal.border_dim, 0.34 * macro_alpha), Some(&[2.0, 6.0]));
        paint_line_stroke(window, ox + 30.0, y_v2, ox + w - 24.0, y_v2, 1.0, with_alpha(pal.border_dim, 0.34 * macro_alpha), Some(&[2.0, 6.0]));
        paint_label(window, cx, "main", ox + 8.0, y_v1 - 8.0, 11.5, with_alpha(pal.faint, macro_alpha), FontWeight::MEDIUM, true, TextAlign::Left);
        paint_label(window, cx, "next", ox + 8.0, y_v2 - 8.0, 11.5, with_alpha(pal.faint, macro_alpha), FontWeight::MEDIUM, true, TextAlign::Left);
    }

    // Meso subtle lane guide hairlines
    if meso_alpha > 0.02 {
        for lane in 0..n_lanes {
            let ly = meso_lane_y(lane);
            paint_line_stroke(
                window,
                ox + 8.0,
                ly,
                ox + w - 20.0,
                ly,
                1.0,
                with_alpha(pal.border_dim, 0.24 * meso_alpha),
                None,
            );
        }
    }

    // Build exact station screen positions `(sx, sy)`
    let mut pos_by_id: HashMap<&str, (f32, f32)> = HashMap::new();
    for st in &g.stations {
        let sx = ux(st.u);
        let sy = strand_y(&st.strand_id);
        pos_by_id.insert(st.id.as_str(), (sx, sy));
    }

    // 3. Pivot Zone amber refraction wash (e.g., 2-parent merge clasp or accepted plan pivot)
    for pv in &g.pivot_zones {
        if let Some(&(px_c, _)) = pos_by_id.get(pv.at_station_id.as_str()) {
            let half_w = 42.0_f32;
            let top = oy + 62.0;
            let bot = oy + h - 34.0;
            let zh = (bot - top).max(40.0);
            let wash_a = if pal.is_light { 0.10 } else { 0.13 };
            window.paint_quad(fill(
                Bounds::new(point(px(px_c - half_w), px(top)), size(px(half_w), px(zh))),
                linear_gradient(
                    90.0,
                    linear_color_stop(with_alpha(roles.pivot, 0.0), 0.0),
                    linear_color_stop(with_alpha(roles.pivot, wash_a), 1.0),
                ),
            ));
            window.paint_quad(fill(
                Bounds::new(point(px(px_c), px(top)), size(px(half_w), px(zh))),
                linear_gradient(
                    90.0,
                    linear_color_stop(with_alpha(roles.pivot, wash_a), 0.0),
                    linear_color_stop(with_alpha(roles.pivot, 0.0), 1.0),
                ),
            ));
            paint_line_stroke(window, px_c, top, px_c, bot, 1.0, with_alpha(roles.pivot, 0.48), None);
        }
    }

    // 4. Real OS Handoff Gate dashed vertical axis breaks (e.g. `» WIN 11 → FEDORA 45`)
    for gate in &g.handoff_gates {
        if let Some(&(gx, _)) = pos_by_id.get(gate.at_station_id.as_str()) {
            paint_line_stroke(
                window,
                gx,
                oy + 60.0,
                gx,
                oy + h - 28.0,
                1.3,
                with_alpha(roles.mainline, 0.56),
                Some(&[4.0, 5.0]),
            );
            paint_label(
                window,
                cx,
                &format!("» {} · {} handoffs", gate.label, gate.handoff_count),
                gx,
                oy + 48.0,
                11.5,
                with_alpha(pal.ink(roles.mainline), 0.92),
                FontWeight::SEMIBOLD,
                false,
                TextAlign::Center,
            );
        }
    }

    // Vertical NOW hairline on active head
    if let Some(live_st) = g.stations.iter().find(|st| st.kind == StationKind::LiveHead) {
        if let Some(&(nx, _)) = pos_by_id.get(live_st.id.as_str()) {
            paint_line_stroke(
                window,
                nx,
                oy + 62.0,
                nx,
                oy + h - 28.0,
                1.0,
                with_alpha(roles.now, 0.34),
                None,
            );
            if meso_alpha > 0.05 {
                paint_label(
                    window,
                    cx,
                    "● NOW",
                    nx,
                    oy + 46.0,
                    12.0,
                    with_alpha(pal.ink(roles.now), meso_alpha),
                    FontWeight::BOLD,
                    false,
                    TextAlign::Center,
                );
            }
        }
    }

    // 5. Paint real DAG Edges (smooth Hermite Fork/Merge curves & crisp Along spans!)
    if !g.edges.is_empty() {
        for edge in &g.edges {
            let (Some(&(x0, y0)), Some(&(x1, y1))) = (
                pos_by_id.get(edge.from_station_id.as_str()),
                pos_by_id.get(edge.to_station_id.as_str()),
            ) else {
                continue;
            };
            let col = strand_color(&edge.strand_id);
            let alpha = is_lit(&edge.to_station_id, &edge.strand_id);
            let dash = match edge.kind {
                EdgeKind::Forecast => Some(&[4.0_f32, 4.0][..]),
                _ => None,
            };
            let sw = if matches!(edge.kind, EdgeKind::Fork | EdgeKind::Merge) { 2.6 } else { 2.5 };
            if (y1 - y0).abs() > 2.0 {
                paint_hermite_stroke(window, x0, y0, x1, y1, sw, with_alpha(col, alpha), dash);
            } else {
                paint_line_stroke(window, x0, y0, x1, y1, sw, with_alpha(col, alpha), dash);
            }
        }
    } else {
        // Fallback for DB-only graphs without Git edges: draw each strand on its own terraced row/lane
        for strand in &g.strands {
            let ly = strand_y(&strand.id);
            let x0 = ux(strand.birth_u);
            let x1 = ux(strand.death_u);
            let col = strand_color(&strand.id);
            let alpha = is_lit("", &strand.id);
            paint_line_stroke(window, x0, ly, x1, ly, 2.5, with_alpha(col, alpha), None);
        }
    }

    // Initialize deterministic collision-free LabelPlacer!
    let mut placer = LabelPlacer::new(
        Rect2D::new(ox + 10.0, oy + 62.0, ox + w - 12.0, oy + h - 14.0),
        4.0,
    );

    // Reserve all station glyph bounding circles (radius 8px + 4px margin = 12px < 15px label gap!)
    for st in &g.stations {
        if let Some(&(sx, sy)) = pos_by_id.get(st.id.as_str()) {
            placer.reserve(Rect2D::new(sx - 8.0, sy - 8.0, sx + 8.0, sy + 8.0));
        }
    }

    // 6. Paint Folded Commit Run Pills (`22 commits · Win 11`, `7 commits · Fedora`)
    for run in &g.folded_runs {
        let (Some(&(x0, y0)), Some(&(x1, y1))) = (
            pos_by_id.get(run.from_station_id.as_str()),
            pos_by_id.get(run.to_station_id.as_str()),
        ) else {
            continue;
        };
        if (x1 - x0).abs() < 70.0 {
            continue;
        }
        let mx = (x0 + x1) * 0.5;
        let my = (y0 + y1) * 0.5;
        let tw = measure_label_width(window, &run.label, 11.5, FontWeight::MEDIUM, true);
        let avail = (x1 - x0).abs() - 28.0;
        let (lbl_txt, pw) = if tw + 18.0 <= avail {
            (run.label.clone(), tw + 18.0)
        } else {
            let short = format!("{}c", run.count);
            let sw = measure_label_width(window, &short, 11.5, FontWeight::MEDIUM, true);
            if sw + 14.0 <= avail {
                (short, sw + 14.0)
            } else {
                continue;
            }
        };
        let ph = 20.0_f32;
        let pill_rect = Rect2D::new(mx - pw * 0.5, my - ph * 0.5, mx + pw * 0.5, my + ph * 0.5);
        let col = strand_color(&run.strand_id);
        let alpha = is_lit("", &run.strand_id);

        window.paint_quad(fill(
            Bounds::new(point(px(pill_rect.x0), px(pill_rect.y0)), size(px(pw), px(ph))),
            hex(pal.panel),
        ));
        {
            let mut b = PathBuilder::stroke(px(1.2));
            b.move_to(point(px(pill_rect.x0), px(pill_rect.y0)));
            b.line_to(point(px(pill_rect.x1), px(pill_rect.y0)));
            b.line_to(point(px(pill_rect.x1), px(pill_rect.y1)));
            b.line_to(point(px(pill_rect.x0), px(pill_rect.y1)));
            b.close();
            if let Ok(path) = b.build() {
                window.paint_path(path, with_alpha(col, alpha * 0.85));
            }
        }
        paint_label(
            window,
            cx,
            &lbl_txt,
            mx,
            my - 7.5,
            11.5,
            with_alpha(pal.ink(col), alpha),
            FontWeight::MEDIUM,
            true,
            TextAlign::Center,
        );
        placer.reserve(pill_rect);
        hits.push(HitTarget {
            id: run.id.clone(),
            note_id: run.note_id.clone(),
            label: run.label.clone(),
            citation: format!("Derived · {} commits folded along branch", run.count),
            center: point(px(mx), px(my)),
            radius: pw * 0.45,
            is_folded_run: false,
        });
    }

    // 7. Paint Grouped Peer Consult Arches (`Codex → Claude · 38 consults`)
    for arch in &g.consult_arches {
        let (Some(&(x0, y0)), Some(&(x1, y1))) = (
            pos_by_id.get(arch.from_station_id.as_str()),
            pos_by_id.get(arch.to_station_id.as_str()),
        ) else {
            continue;
        };
        if (x1 - x0).abs() < 48.0 {
            continue;
        }
        let span = (x1 - x0).abs();
        let ax0 = x0 + (span * 0.10).min(24.0);
        let ax1 = x1 - (span * 0.10).min(24.0);
        let ay0 = y0 - 8.0;
        let ay1 = y1 - 8.0;
        let lift = -((span * 0.22).clamp(32.0, 56.0));
        let alpha = is_lit("", &arch.strand_id);
        paint_arch(
            window,
            ax0,
            ay0,
            ax1,
            ay1,
            lift,
            1.6,
            with_alpha(roles.consult, alpha * 0.9),
            Some(&[3.0, 3.0]),
        );
        let mx = (ax0 + ax1) * 0.5;
        let apex_y = ay0.min(ay1) + lift * 0.72;
        paint_circle(
            window,
            mx,
            apex_y,
            4.0,
            Some(with_alpha(roles.consult, alpha)),
            None,
        );
        let tw = measure_label_width(window, &arch.label, 11.5, FontWeight::SEMIBOLD, false);
        let lbl_rect = Rect2D::new(mx - tw * 0.5 - 4.0, apex_y - 21.0, mx + tw * 0.5 + 4.0, apex_y - 4.0);
        if placer.try_place(lbl_rect) {
            paint_label(
                window,
                cx,
                &arch.label,
                mx,
                apex_y - 19.0,
                11.5,
                with_alpha(pal.ink(roles.consult), alpha),
                FontWeight::SEMIBOLD,
                false,
                TextAlign::Center,
            );
        }
        hits.push(HitTarget {
            id: arch.id.clone(),
            note_id: arch.note_id.clone(),
            label: arch.label.clone(),
            citation: format!("Recorded · {} read-only peer consultations", arch.count),
            center: point(px(mx), px(apex_y)),
            radius: 18.0,
            is_folded_run: false,
        });
    }

    // 8. Paint Station Glyphs & Register Hit Targets
    for st in &g.stations {
        let Some(&(sx, sy)) = pos_by_id.get(st.id.as_str()) else {
            continue;
        };
        let alpha = is_lit(&st.id, &st.strand_id);
        let hovered = params.hovered_station.as_deref() == Some(st.id.as_str());
        let selected = params.selected_station.as_deref() == Some(st.id.as_str());
        let col = strand_color(&st.strand_id);

        if hovered || selected {
            paint_circle(
                window,
                sx,
                sy,
                13.5,
                Some(with_alpha(roles.now, 0.16)),
                Some((with_alpha(roles.now, 0.72), 1.4)),
            );
        }

        match st.kind {
            StationKind::Shaping => {
                paint_circle(window, sx, sy, 6.2, Some(hex(pal.chassis).into()), Some((with_alpha(roles.mainline, alpha), 2.3)));
            }
            StationKind::Merge => {
                paint_diamond(window, sx, sy, 7.2, Some(with_alpha(roles.mainline, alpha)), Some((hex(pal.chassis).into(), 1.6)));
            }
            StationKind::PlanPivot => {
                paint_star_seed(window, sx, sy, 8.0, with_alpha(roles.pivot, alpha));
            }
            StationKind::NeedsMerge => {
                paint_diamond(window, sx, sy, 10.5, Some(with_alpha(roles.needs_you, alpha * 0.16)), None);
                paint_diamond(window, sx, sy, 7.8, Some(hex(pal.chassis).into()), Some((with_alpha(roles.needs_you, alpha), 2.4)));
                paint_diamond(window, sx, sy, 2.6, Some(with_alpha(roles.needs_you, alpha)), None);
            }
            StationKind::LiveHead => {
                paint_circle(window, sx, sy, 11.5, Some(with_alpha(roles.now, alpha * 0.22)), None);
                paint_circle(window, sx, sy, 6.5, Some(hex(pal.chassis).into()), Some((with_alpha(roles.now, alpha), 2.5)));
                paint_circle(window, sx, sy, 2.8, Some(with_alpha(roles.now, alpha)), None);
            }
            StationKind::BlindReview => {
                paint_diamond(window, sx, sy, 6.8, Some(hex(pal.chassis).into()), Some((with_alpha(roles.consult, alpha), 2.2)));
            }
            StationKind::Handoff => {
                paint_circle(window, sx, sy, 6.0, Some(with_alpha(roles.mainline, alpha)), Some((hex(pal.chassis).into(), 1.5)));
            }
            _ => {
                paint_circle(window, sx, sy, 4.8, Some(with_alpha(col, alpha)), None);
            }
        }

        hits.push(HitTarget {
            id: st.id.clone(),
            note_id: st.note_id.clone(),
            label: st.label.clone(),
            citation: st.citation.clone(),
            center: point(px(sx), px(sy)),
            radius: 16.0,
            is_folded_run: false,
        });
    }

    // 9. Collision-Free Priority-Ordered Station Labels (ZERO overlaps guaranteed by LabelPlacer!)
    let label_alpha = macro_alpha.max(meso_alpha);
    if label_alpha > 0.04 {
        let mut sorted: Vec<&crate::graph::Station> = g.stations.iter().collect();
        sorted.sort_by(|a, b| {
            b.priority
                .cmp(&a.priority)
                .then_with(|| a.u.total_cmp(&b.u))
                .then_with(|| a.id.cmp(&b.id))
        });

        for st in sorted {
            let Some(&(sx, sy)) = pos_by_id.get(st.id.as_str()) else {
                continue;
            };
            let alpha = is_lit(&st.id, &st.strand_id) * label_alpha;
            let primary_weight = if st.priority >= 90 { FontWeight::BOLD } else { FontWeight::SEMIBOLD };
            let primary_col = match st.kind {
                StationKind::NeedsMerge => pal.ink(roles.needs_you),
                StationKind::LiveHead => pal.ink(roles.now),
                StationKind::PlanPivot => pal.ink(roles.pivot),
                StationKind::BlindReview => pal.ink(roles.consult),
                _ => pal.fg,
            };

            let w_full = measure_label_width(window, &st.label, 12.0, primary_weight, false);
            let sub_text = if st.priority >= 82 { st.sublabel.as_str() } else { "" };
            let w_sub = if sub_text.is_empty() {
                0.0
            } else {
                measure_label_width(window, sub_text, 11.0, FontWeight::NORMAL, false)
            };
            let box_w = w_full.max(w_sub);
            let box_h = if sub_text.is_empty() { 16.0 } else { 31.0 };

            let allow_side = matches!(st.kind, StationKind::NeedsMerge);
            if let Some((lx, ly)) = placer.place_around(sx, sy, box_w, box_h, 15.0, allow_side) {
                paint_label(
                    window,
                    cx,
                    &st.label,
                    lx,
                    ly,
                    12.0,
                    with_alpha(primary_col, alpha),
                    primary_weight,
                    false,
                    TextAlign::Left,
                );
                if !sub_text.is_empty() {
                    paint_label(
                        window,
                        cx,
                        sub_text,
                        lx,
                        ly + 15.0,
                        11.0,
                        with_alpha(pal.dim, alpha * 0.9),
                        FontWeight::NORMAL,
                        false,
                        TextAlign::Left,
                    );
                }
            } else if !st.short_label.is_empty() {
                let sw = measure_label_width(window, &st.short_label, 11.5, FontWeight::MEDIUM, true);
                if let Some((lx, ly)) = placer.place_around(sx, sy, sw, 15.0, 14.0, allow_side) {
                    paint_label(
                        window,
                        cx,
                        &st.short_label,
                        lx,
                        ly,
                        11.5,
                        with_alpha(pal.dim, alpha),
                        FontWeight::MEDIUM,
                        true,
                        TextAlign::Left,
                    );
                }
            }
        }
    }
}

pub struct StripRenderParams {
    pub graph: Arc<ProjectGraph>,
    pub pal: ThemePalette,
    pub detent: StripDetent,
    pub active_station_id: String,
    pub split_b_station_id: Option<String>,
    pub highlight_station_id: Option<String>,
    pub hits: SharedHitTargets,
}

/// Compute honest unstacked coordinates for `NOW` and `Waveguide Clamp ◇` on the Vault Transit Strip.
/// Guarantees $\sqrt{\Delta x^2 + \Delta y^2} \ge 17\text{px}$ at 82px and $\ge 11\text{px}$ at 34px.
pub fn strip_wg_now_coords(detent: StripDetent, x_now: f32) -> ((f32, f32), (f32, f32)) {
    match detent {
        StripDetent::Compact => ((x_now, 10.0), (x_now - 8.0, 24.0)),
        StripDetent::Standard => ((x_now, 28.0), (x_now - 8.0, 54.0)),
        StripDetent::Expanded => ((x_now, 114.0), (x_now, 36.0)),
    }
}

/// Paint the docked 3-detent (`34px` / `82px` / `168px`) interactive Vault Transit Strip.
pub fn render_transit_strip_canvas(params: StripRenderParams) -> AnyElement {
    let h_px = params.detent.height_px();
    canvas(
        |bounds, _window, _cx| bounds,
        move |bounds, _, window, cx| {
            let mut hit_list = Vec::<HitTarget>::new();
            let ox = f32::from(bounds.origin.x);
            let oy = f32::from(bounds.origin.y);
            let w = f32::from(bounds.size.width).max(320.0);
            let h = f32::from(bounds.size.height).max(30.0);
            let pal = params.pal;
            let roles = pal.map_roles();

            window.paint_quad(fill(bounds, hex(pal.chassis)));

            let pad_l = if params.detent == StripDetent::Expanded { 148.0 } else { 32.0 };
            let pad_r = 38.0;
            let span = (w - pad_l - pad_r).max(160.0);
            let ux = |u: f32| -> f32 { ox + pad_l + (u / 1000.0) * span };

            if !params.graph.is_demo {
                // Honest live-workspace Vault Transit Strip (34px / 82px terraced ribbon OR 168px multi-lane mini-Meso)
                let g = &params.graph;
                let is_expanded = params.detent == StripDetent::Expanded;
                let is_compact = params.detent == StripDetent::Compact;

                let lane_count = g.strands.len().max(1);
                let lane_step = if lane_count <= 1 {
                    0.0
                } else {
                    ((h - 54.0) / (lane_count as f32 - 1.0)).clamp(18.0, 28.0)
                };
                let exp_lane_y = |l: usize| -> f32 {
                    if lane_count == 1 { oy + h * 0.54 } else { oy + 36.0 + (l as f32) * lane_step }
                };
                let row_y = |row: i8| -> f32 {
                    let base = oy + if is_compact { 18.0 } else { 44.0 };
                    let step = if is_compact { 8.0 } else { 15.0 };
                    (base - (row as f32) * step).clamp(oy + 9.0, oy + h - 10.0)
                };
                let st_y = |strand_id: &str| -> f32 {
                    if let Some(st) = g.strand(strand_id) {
                        if is_expanded { exp_lane_y(st.lane) } else { row_y(st.macro_row) }
                    } else {
                        oy + h * 0.5
                    }
                };
                let strand_col = |strand_id: &str| -> u32 {
                    match g.strand(strand_id).map(|st| (st.kind, st.status)) {
                        Some((crate::graph::StrandKind::Worktree, _)) | Some((_, StrandStatus::NeedsMerge)) => roles.worktree,
                        Some((crate::graph::StrandKind::Branch, StrandStatus::Active)) | Some((_, StrandStatus::Active)) => roles.now,
                        Some((crate::graph::StrandKind::Branch, StrandStatus::Merged)) => roles.pivot,
                        Some((_, StrandStatus::Retired)) => roles.retired,
                        _ => roles.mainline,
                    }
                };

                if is_expanded {
                    let active_lane = g
                        .station(&params.active_station_id)
                        .and_then(|st| g.strand(&st.strand_id))
                        .map(|s| s.lane)
                        .unwrap_or(0);
                    window.paint_quad(fill(
                        Bounds::new(point(px(ox), px(exp_lane_y(active_lane) - 11.0)), size(px(w), px(22.0))),
                        with_alpha(roles.now, if pal.is_light { 0.08 } else { 0.11 }),
                    ));
                    paint_label(window, cx, "COMMITMENTS", ox + 12.0, oy + 5.0, 11.5, with_alpha(pal.faint, 0.9), FontWeight::BOLD, false, TextAlign::Left);
                    for st in &g.strands {
                        let is_act = st.lane == active_lane;
                        let lbl = crate::graph::trunc_ellipsis(&st.title, 18);
                        paint_label(
                            window,
                            cx,
                            &lbl,
                            ox + 12.0,
                            exp_lane_y(st.lane) - 7.0,
                            11.5,
                            if is_act { hex(pal.ink(roles.now)).into() } else { with_alpha(pal.dim, 0.85) },
                            if is_act { FontWeight::SEMIBOLD } else { FontWeight::NORMAL },
                            false,
                            TextAlign::Left,
                        );
                    }
                }

                let mut pos_by_id = HashMap::<String, (f32, f32)>::new();
                for st in &g.stations {
                    let sx = ux(st.u);
                    let sy = st_y(&st.strand_id);
                    pos_by_id.insert(st.id.clone(), (sx, sy));
                }

                // Handoff gate vertical guide on live strip
                for gate in &g.handoff_gates {
                    if let Some(&(gx, _)) = pos_by_id.get(&gate.at_station_id) {
                        paint_line_stroke(window, gx, oy + 14.0, gx, oy + h - 8.0, 1.0, with_alpha(roles.mainline, 0.45), Some(&[3.0, 4.0]));
                        if is_expanded {
                            paint_label(window, cx, &gate.label, gx, oy + 5.0, 11.5, with_alpha(pal.faint, 0.9), FontWeight::SEMIBOLD, false, TextAlign::Center);
                        }
                    }
                }

                // Paint real live DAG edges on strip
                if !g.edges.is_empty() {
                    for edge in &g.edges {
                        let (Some(&(x0, y0)), Some(&(x1, y1))) = (
                            pos_by_id.get(&edge.from_station_id),
                            pos_by_id.get(&edge.to_station_id),
                        ) else {
                            continue;
                        };
                        let col = strand_col(&edge.strand_id);
                        if (y1 - y0).abs() > 2.0 {
                            paint_hermite_stroke(window, x0, y0, x1, y1, 2.0, hex(col).into(), None);
                        } else {
                            paint_line_stroke(window, x0, y0, x1, y1, 2.0, hex(col).into(), None);
                        }
                    }
                } else {
                    for st in &g.strands {
                        let sy = st_y(&st.id);
                        paint_line_stroke(window, ux(st.birth_u), sy, ux(st.death_u), sy, 2.0, hex(strand_col(&st.id)).into(), None);
                    }
                }

                // Consult arches on non-compact live strip
                if !is_compact {
                    for arch in &g.consult_arches {
                        if let (Some(&(x0, y0)), Some(&(x1, y1))) = (
                            pos_by_id.get(&arch.from_station_id),
                            pos_by_id.get(&arch.to_station_id),
                        ) {
                            paint_arch(window, x0 + 6.0, y0 - 2.0, x1 - 6.0, y1 - 2.0, -14.0, 1.2, with_alpha(roles.consult, 0.78), Some(&[2.0, 3.0]));
                        }
                    }
                }

                // Live station markers & hit targets
                for st in &g.stations {
                    let Some(&(sx, sy)) = pos_by_id.get(&st.id) else { continue };
                    paint_strip_station_marker(
                        window,
                        pal,
                        roles,
                        st.kind,
                        sx,
                        sy,
                        st.id == params.active_station_id,
                        params.highlight_station_id.as_deref() == Some(st.id.as_str()),
                    );
                    hit_list.push(HitTarget {
                        id: st.id.clone(),
                        note_id: st.note_id.clone(),
                        label: st.label.clone(),
                        citation: st.citation.clone(),
                        center: point(px(sx), px(sy)),
                        radius: 13.0,
                        is_folded_run: false,
                    });
                }

                // Hover wikilink / backlink route arc
                if let (Some(hi), Some(&(ax, ay))) = (
                    params.highlight_station_id.as_deref(),
                    pos_by_id.get(&params.active_station_id),
                ) {
                    if hi != params.active_station_id {
                        if let Some(&(bx, by)) = pos_by_id.get(hi) {
                            paint_arch(window, ax, ay, bx, by, -16.0, 1.5, with_alpha(roles.now, 0.85), Some(&[3.0, 3.0]));
                        }
                    }
                }
            } else if params.detent == StripDetent::Expanded && params.graph.is_demo {
                // 168px expanded 5-lane mini-Meso neighbourhood right above the Obsidian note!
                let lane_y = |l: usize| -> f32 { oy + 36.0 + (l as f32) * 26.0 };
                let labels = ["Waveguide Clamp", "Core DSP", "2× RT Lock", "Audio QA", "4× Retired"];
                let active_lane = params
                    .graph
                    .station(&params.active_station_id)
                    .and_then(|st| params.graph.strand(&st.strand_id))
                    .map(|s| s.lane)
                    .unwrap_or(0);

                // Subtle active strand band
                window.paint_quad(fill(
                    Bounds::new(point(px(ox), px(lane_y(active_lane) - 12.0)), size(px(w), px(24.0))),
                    with_alpha(roles.now, if pal.is_light { 0.08 } else { 0.11 }),
                ));

                // Mini column headers
                paint_label(window, cx, "COMMITMENTS", ox + 12.0, oy + 5.0, 11.5, with_alpha(pal.faint, 0.9), FontWeight::BOLD, false, TextAlign::Left);
                paint_label(window, cx, "PLAN REV 2", ux(520.0), oy + 5.0, 12.0, with_alpha(pal.ink(roles.pivot), 0.9), FontWeight::SEMIBOLD, false, TextAlign::Center);
                paint_label(window, cx, "WIN 11 → FEDORA 45", ux(706.0), oy + 5.0, 12.0, with_alpha(pal.faint, 0.9), FontWeight::SEMIBOLD, false, TextAlign::Center);
                paint_label(window, cx, "NOW", ux(918.0), oy + 5.0, 12.0, with_alpha(pal.ink(roles.now), 0.95), FontWeight::BOLD, false, TextAlign::Center);

                // Mini amber Weir band
                window.paint_quad(fill(
                    Bounds::new(point(px(ux(460.0)), px(oy + 22.0)), size(px(ux(580.0) - ux(460.0)), px(h - 28.0))),
                    with_alpha(roles.pivot, if pal.is_light { 0.10 } else { 0.12 }),
                ));
                paint_line_stroke(window, ux(520.0), oy + 22.0, ux(520.0), oy + h - 6.0, 1.0, with_alpha(roles.pivot, 0.55), None);
                paint_line_stroke(window, ux(706.0), oy + 22.0, ux(706.0), oy + h - 6.0, 1.0, with_alpha(roles.mainline, 0.45), Some(&[3.0, 4.0]));

                for (i, lbl) in labels.iter().enumerate() {
                    let is_act = i == active_lane;
                    paint_label(
                        window,
                        cx,
                        lbl,
                        ox + 12.0,
                        lane_y(i) - 7.5,
                        12.0,
                        if is_act { hex(pal.ink(roles.now)).into() } else { with_alpha(pal.dim, 0.8) },
                        if is_act { FontWeight::SEMIBOLD } else { FontWeight::NORMAL },
                        false,
                        TextAlign::Left,
                    );
                }

                // True 5-lane curves
                paint_line_stroke(window, ux(46.0), lane_y(1), ux(440.0), lane_y(1), 2.0, hex(roles.mainline).into(), None);
                paint_hermite_stroke(window, ux(440.0), lane_y(1), ux(650.0), lane_y(2), 2.0, hex(roles.mainline).into(), None);
                paint_line_stroke(window, ux(342.0), lane_y(4), ux(460.0), lane_y(4), 2.0, hex(roles.mainline).into(), None);
                paint_hermite_stroke(window, ux(460.0), lane_y(4), ux(580.0), lane_y(2), 2.4, hex(roles.pivot).into(), None);
                paint_line_stroke(window, ux(580.0), lane_y(2), ux(706.0), lane_y(2), 2.2, hex(roles.mainline).into(), None);
                paint_hermite_stroke(window, ux(650.0), lane_y(2), ux(918.0), lane_y(0), 2.0, hex(roles.worktree).into(), None);
                paint_hermite_stroke(window, ux(706.0), lane_y(2), ux(864.0), lane_y(3), 2.2, hex(roles.now).into(), None);
                paint_line_stroke(window, ux(864.0), lane_y(3), ux(918.0), lane_y(3), 2.2, hex(roles.now).into(), None);
                paint_line_stroke(window, ux(918.0), lane_y(3), ux(974.0), lane_y(3), 1.3, with_alpha(roles.forecast, 0.55), Some(&[3.0, 4.0]));
                paint_hermite_stroke(window, ux(520.0), lane_y(0) + 12.0, ux(580.0), lane_y(0), 1.2, with_alpha(roles.pivot, 0.65), Some(&[3.0, 3.0]));
                paint_arch(window, ux(854.0), lane_y(3) - 3.0, ux(912.0), lane_y(3) - 3.0, -16.0, 1.3, hex(roles.consult).into(), Some(&[2.0, 3.0]));

                for st in &params.graph.stations {
                    let lane = params.graph.strand(&st.strand_id).map(|s| s.lane).unwrap_or(1);
                    let sx = ux(st.u);
                    let sy = lane_y(lane);
                    paint_strip_station_marker(window, pal, roles, st.kind, sx, sy, st.id == params.active_station_id, params.highlight_station_id.as_deref() == Some(st.id.as_str()));
                    hit_list.push(HitTarget {
                        id: st.id.clone(),
                        note_id: st.note_id.clone(),
                        label: st.label.clone(),
                        citation: st.citation.clone(),
                        center: point(px(sx), px(sy)),
                        radius: 13.0,
                        is_folded_run: false,
                    });
                }
            } else {
                // Compact (34px) or Standard (82px) single-spine Transit Ribbon with honest unstacked ◇ worktree lane BELOW!
                let is_compact = params.detent == StripDetent::Compact;
                let y1 = oy + if is_compact { 19.0 } else { 44.0 };
                let y2 = oy + if is_compact { 10.0 } else { 28.0 };
                let ((now_x, now_y_rel), (wg_x, wg_y_rel)) = strip_wg_now_coords(params.detent, ux(918.0));
                let now_y = oy + now_y_rel;
                let wg_y = oy + wg_y_rel;

                // Subtle Plan Rev 2 amber box on ribbon
                if !is_compact {
                    window.paint_quad(fill(
                        Bounds::new(point(px(ux(460.0)), px(oy + 12.0)), size(px(ux(580.0) - ux(460.0)), px(h - 24.0))),
                        with_alpha(roles.pivot, if pal.is_light { 0.12 } else { 0.14 }),
                    ));
                    paint_line_stroke(window, ux(520.0), oy + 12.0, ux(520.0), oy + h - 12.0, 1.0, with_alpha(roles.pivot, 0.55), None);
                }

                // v1 spine + golden Plan Rev 2 riser + v2 spine
                paint_line_stroke(window, ux(46.0), y1, ux(460.0), y1, 2.0, hex(roles.mainline).into(), None);
                paint_hermite_stroke(window, ux(460.0), y1, ux(580.0), y2, 2.4, hex(roles.pivot).into(), None);
                paint_hermite_stroke(window, ux(460.0), y1, ux(650.0), y2, 1.8, with_alpha(roles.mainline, 0.8), None);
                paint_line_stroke(window, ux(580.0), y2, ux(706.0), y2, 2.2, hex(roles.mainline).into(), None);
                paint_line_stroke(window, ux(706.0), y2, now_x, now_y, 2.2, hex(roles.now).into(), None);
                paint_line_stroke(window, now_x + 6.0, now_y, ux(974.0), now_y, 1.2, with_alpha(roles.forecast, 0.55), Some(&[3.0, 4.0]));
                // Retired 4x ghost spur
                paint_line_stroke(window, ux(465.0), y1, ux(620.0), y1, 1.2, with_alpha(roles.retired, 0.55), Some(&[3.0, 4.0]));
                // Unstacked copper Waveguide Clamp fork BELOW mainline!
                {
                    let mut b = PathBuilder::stroke(px(1.9));
                    b.move_to(point(px(ux(650.0)), px(y2)));
                    b.line_to(point(px(ux(672.0)), px(wg_y)));
                    b.line_to(point(px(wg_x - 6.0), px(wg_y)));
                    if let Ok(p) = b.build() {
                        window.paint_path(p, hex(roles.worktree));
                    }
                }
                if !is_compact {
                    paint_arch(window, ux(854.0), now_y - 3.0, now_x - 6.0, now_y - 3.0, -14.0, 1.3, hex(roles.consult).into(), Some(&[2.0, 3.0]));
                }

                // Compute station coordinates for strip markers + A/B split bracket + hover route arc
                let mut pos_by_id = std::collections::HashMap::<String, (f32, f32)>::new();
                for st in &params.graph.stations {
                    let (sx, sy) = if st.id == "wg" {
                        (wg_x, wg_y)
                    } else if st.id == "now" {
                        (now_x, now_y)
                    } else if st.id == "weir" {
                        (ux(520.0), (y1 + y2) * 0.5)
                    } else if st.macro_terrace == 0 {
                        (ux(st.u), y1)
                    } else {
                        (ux(st.u), y2)
                    };
                    pos_by_id.insert(st.id.clone(), (sx, sy));
                    paint_strip_station_marker(
                        window,
                        pal,
                        roles,
                        st.kind,
                        sx,
                        sy,
                        st.id == params.active_station_id,
                        params.highlight_station_id.as_deref() == Some(st.id.as_str()),
                    );
                    hit_list.push(HitTarget {
                        id: st.id.clone(),
                        note_id: st.note_id.clone(),
                        label: st.label.clone(),
                        citation: st.citation.clone(),
                        center: point(px(sx), px(sy)),
                        radius: 13.0,
                        is_folded_run: false,
                    });
                }

                // Hover wikilink / backlink route arc from active station -> highlighted target station
                if let (Some(hi), Some(&(ax, ay))) = (
                    params.highlight_station_id.as_deref(),
                    pos_by_id.get(&params.active_station_id),
                ) {
                    if hi != params.active_station_id {
                        if let Some(&(bx, by)) = pos_by_id.get(hi) {
                            paint_arch(window, ax, ay, bx, by, -18.0, 1.5, with_alpha(roles.now, 0.85), Some(&[3.0, 3.0]));
                        }
                    }
                }

                // Split Mode dual A ↔ B markers + lower bracket arc (never crosses top consult arch!)
                if let Some(ref b_id) = params.split_b_station_id {
                    if let (Some(&(ax, ay)), Some(&(bx, by))) = (
                        pos_by_id.get(&params.active_station_id),
                        pos_by_id.get(b_id),
                    ) {
                        paint_arch(window, ax, ay + 4.0, bx, by + 4.0, 18.0, 1.4, with_alpha(roles.mainline, 0.85), Some(&[4.0, 4.0]));
                        paint_circle(window, bx, by, 7.5, None, Some((hex(pal.fg).into(), 1.8)));
                        if !is_compact {
                            paint_label(window, cx, "A", ax, ay + 12.0, 12.0, hex(pal.ink(roles.mainline)).into(), FontWeight::BOLD, false, TextAlign::Center);
                            paint_label(window, cx, "B", bx, by - 22.0, 12.0, hex(pal.fg).into(), FontWeight::BOLD, false, TextAlign::Center);
                        }
                    }
                }
            }

            *params.hits.borrow_mut() = hit_list;
        },
    )
    .w_full()
    .h(px(h_px))
    .into_any_element()
}

fn paint_strip_station_marker(
    window: &mut Window,
    pal: ThemePalette,
    roles: MapRoles,
    kind: StationKind,
    sx: f32,
    sy: f32,
    is_active: bool,
    is_highlighted: bool,
) {
    if is_active || is_highlighted {
        paint_circle(
            window,
            sx,
            sy,
            9.0,
            Some(with_alpha(if is_highlighted { roles.now } else { roles.needs_you }, 0.18)),
            Some((hex(if is_highlighted { roles.now } else { roles.needs_you }).into(), 1.6)),
        );
    }
    match kind {
        StationKind::NeedsMerge => {
            paint_diamond(window, sx, sy, 5.5, Some(hex(pal.chassis).into()), Some((hex(roles.needs_you).into(), 2.0)));
        }
        StationKind::LiveHead => {
            paint_circle(window, sx, sy, 5.0, Some(hex(pal.chassis).into()), Some((hex(roles.now).into(), 2.0)));
            paint_circle(window, sx, sy, 2.2, Some(hex(roles.now).into()), None);
        }
        StationKind::Merge => {
            paint_diamond(window, sx, sy, 4.5, Some(hex(roles.mainline).into()), None);
        }
        StationKind::PlanPivot => {
            paint_diamond(window, sx, sy, 5.0, Some(hex(roles.pivot).into()), None);
        }
        StationKind::Forecast => {
            paint_circle(window, sx, sy, 3.5, None, Some((with_alpha(roles.forecast, 0.7), 1.3)));
        }
        _ => {
            paint_circle(window, sx, sy, 3.5, Some(hex(roles.mainline).into()), None);
        }
    }
}

/// Paint the compact `144px` Obsidian 1-hop Local Star Graph atop the right Backlinks rail.
pub fn render_star_graph_canvas(
    center_label: String,
    neighbors: Vec<StarNeighbor>,
    pal: ThemePalette,
    hovered_neighbor: Option<String>,
    hovered_relation: Option<BacklinkRelation>,
    hits: SharedStarTargets,
) -> AnyElement {
    canvas(
        |bounds, _window, _cx| bounds,
        move |bounds, _, window, cx| {
            let mut out = Vec::<StarHitTarget>::new();
            let ox = f32::from(bounds.origin.x);
            let oy = f32::from(bounds.origin.y);
            let w = f32::from(bounds.size.width).max(160.0);
            let h = f32::from(bounds.size.height).max(110.0);
            let roles = pal.map_roles();

            window.paint_quad(fill(bounds, hex(pal.well)));

            let cx_p = ox + w * 0.5;
            let cy_p = oy + h * 0.50;
            let rx = (w * 0.31).min(76.0);
            let ry = (h * 0.31).min(40.0);
            let n = neighbors.len();

            for (i, nb) in neighbors.iter().enumerate() {
                let angle = -PI / 2.0 + (i as f32 / n.max(1) as f32) * 2.0 * PI;
                let nx = cx_p + rx * angle.cos();
                let ny = cy_p + ry * angle.sin();
                let edge_col = match nb.relation {
                    BacklinkRelation::Spawned | BacklinkRelation::MotivatedBy => roles.pivot,
                    BacklinkRelation::ChallengedBy => roles.consult,
                    BacklinkRelation::HandedOff => roles.mainline,
                    BacklinkRelation::MentionedIn => pal.faint,
                };
                let is_hi = hovered_neighbor.as_deref() == Some(nb.note_id.as_str())
                    || hovered_relation == Some(nb.relation);
                let alpha = if hovered_neighbor.is_some() || hovered_relation.is_some() {
                    if is_hi { 1.0 } else { 0.25 }
                } else {
                    0.82
                };
                paint_line_stroke(
                    window,
                    cx_p,
                    cy_p,
                    nx,
                    ny,
                    if is_hi { 2.0 } else { 1.3 },
                    with_alpha(edge_col, alpha),
                    if nb.relation == BacklinkRelation::MentionedIn { Some(&[3.0, 3.0]) } else { None },
                );
                paint_circle(
                    window,
                    nx,
                    ny,
                    if is_hi { 5.5 } else { 4.2 },
                    Some(hex(pal.panel).into()),
                    Some((with_alpha(edge_col, alpha), 1.8)),
                );
                // Centered orbit label (never off-center or clipped!)
                let ly = if angle.sin() > 0.35 { ny + 7.0 } else { ny - 18.0 };
                let clamped_x = nx.clamp(ox + 44.0, ox + w - 44.0);
                paint_label(
                    window,
                    cx,
                    &nb.short_label,
                    clamped_x,
                    ly,
                    12.0,
                    with_alpha(if is_hi { pal.fg } else { pal.dim }, alpha),
                    if is_hi { FontWeight::SEMIBOLD } else { FontWeight::NORMAL },
                    false,
                    TextAlign::Center,
                );
                out.push(StarHitTarget {
                    note_id: nb.note_id.clone(),
                    station_id: nb.station_id.clone(),
                    center: point(px(nx), px(ny)),
                    radius: 16.0,
                });
            }

            // Center active note node
            paint_circle(window, cx_p, cy_p, 8.5, Some(with_alpha(roles.now, 0.20)), None);
            paint_circle(window, cx_p, cy_p, 5.2, Some(hex(roles.now).into()), None);
            paint_label(
                window,
                cx,
                &center_label,
                cx_p,
                cy_p + 8.0,
                12.0,
                hex(pal.fg).into(),
                FontWeight::SEMIBOLD,
                false,
                TextAlign::Center,
            );

            *hits.borrow_mut() = out;
        },
    )
    .w_full()
    .h(px(144.0))
    .into_any_element()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hermite_merge_slope_is_bounded_and_morph_is_monotone() {
        // Core DSP (u=440) -> Merge 9917a64 (u=650) across ~110px lane drop at 1100px width (~210px dx)
        assert!(max_hermite_slope(210.0, 110.0) <= 1.0);
        assert_eq!(smoothstep(0.0), 0.0);
        assert_eq!(smoothstep(1.0), 1.0);
        let mid = smoothstep(0.5);
        assert!((mid - 0.5).abs() < 1e-6);
        let y_mid = lerp(400.0, 200.0, mid);
        assert!((200.0..=400.0).contains(&y_mid));
    }

    #[test]
    fn vault_strip_unstacked_wg_and_now_meet_clearance() {
        for (detent, min_dist) in [(StripDetent::Standard, 17.0_f32), (StripDetent::Compact, 11.0_f32)] {
            let ((nx, ny), (wx, wy)) = strip_wg_now_coords(detent, 900.0);
            let dist = ((nx - wx).powi(2) + (ny - wy).powi(2)).sqrt();
            assert!(dist >= min_dist, "{detent:?} distance {dist} < {min_dist}");
        }
    }

    #[test]
    fn label_placer_guarantees_zero_overlapping_rectangles() {
        let mut placer = LabelPlacer::new(Rect2D::new(0.0, 0.0, 800.0, 400.0), 4.0);
        // Simulate 6 stations crowded around the exact same point (400, 200)
        let mut placed = Vec::new();
        for _ in 0..6 {
            if let Some((x, y)) = placer.place_around(400.0, 200.0, 110.0, 18.0, 12.0, false) {
                placed.push(Rect2D::new(x, y, x + 110.0, y + 18.0));
            }
        }
        assert!(placed.len() >= 2, "should place at least below and above");
        for i in 0..placed.len() {
            for j in (i + 1)..placed.len() {
                assert!(
                    !placed[i].intersects(&placed[j], 3.5),
                    "labels {i} and {j} overlapped: {:?} vs {:?}",
                    placed[i],
                    placed[j]
                );
            }
        }
    }

    #[test]
    fn label_placer_clears_own_reserved_glyph_for_below_and_above_slots() {
        let mut placer = LabelPlacer::new(Rect2D::new(0.0, 0.0, 1200.0, 600.0), 4.0);
        placer.reserve(Rect2D::new(600.0 - 8.0, 300.0 - 8.0, 600.0 + 8.0, 300.0 + 8.0));
        let first = placer.place_around(600.0, 300.0, 140.0, 30.0, 15.0, false);
        assert!(first.is_some(), "below slot must clear own reserved glyph!");
        let second = placer.place_around(600.0, 300.0, 140.0, 30.0, 15.0, false);
        assert!(second.is_some(), "above slot must also clear own reserved glyph!");
    }
}
