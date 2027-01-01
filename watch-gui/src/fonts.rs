//! Embedded static TTF typography for `sift-watch` (Inter UI + Fira Code monospace)
//! plus rotated SVG glyph path rendering for vertical side-strip tabs.

use std::borrow::Cow;
use std::fmt::Write;
use std::sync::LazyLock;

use gpui::TextSystem;
use ttf_parser::{Face, OutlineBuilder};

pub const FONT_SANS: &str = "Inter";
pub const FONT_MONO: &str = "Fira Code";

static INTER_REGULAR: &[u8] = include_bytes!("../assets/fonts/Inter-Regular.ttf");
static INTER_MEDIUM: &[u8] = include_bytes!("../assets/fonts/Inter-Medium.ttf");
static INTER_SEMIBOLD: &[u8] = include_bytes!("../assets/fonts/Inter-SemiBold.ttf");
static INTER_BOLD: &[u8] = include_bytes!("../assets/fonts/Inter-Bold.ttf");

static FIRA_REGULAR: &[u8] = include_bytes!("../assets/fonts/FiraCode-Regular.ttf");
static FIRA_MEDIUM: &[u8] = include_bytes!("../assets/fonts/FiraCode-Medium.ttf");
static FIRA_SEMIBOLD: &[u8] = include_bytes!("../assets/fonts/FiraCode-SemiBold.ttf");
static FIRA_BOLD: &[u8] = include_bytes!("../assets/fonts/FiraCode-Bold.ttf");

/// Register all 8 bundled static TTF font faces (Inter + Fira Code) into GPUI's `TextSystem`.
pub fn load_bundled_fonts(text_system: &TextSystem) -> gpui::Result<usize> {
    let blobs: Vec<Cow<'static, [u8]>> = vec![
        Cow::Borrowed(INTER_REGULAR),
        Cow::Borrowed(INTER_MEDIUM),
        Cow::Borrowed(INTER_SEMIBOLD),
        Cow::Borrowed(INTER_BOLD),
        Cow::Borrowed(FIRA_REGULAR),
        Cow::Borrowed(FIRA_MEDIUM),
        Cow::Borrowed(FIRA_SEMIBOLD),
        Cow::Borrowed(FIRA_BOLD),
    ];
    let count = blobs.len();
    text_system.add_fonts(blobs)?;
    Ok(count)
}

static INTER_SB_FACE: LazyLock<Face<'static>> =
    LazyLock::new(|| Face::parse(INTER_SEMIBOLD, 0).expect("bundled Inter SemiBold is valid TTF"));

/// Outline of one line of Inter SemiBold as SVG path data, rotated 90 degrees to run along a
/// side strip: down the right edge (`upward = false`) or up the left edge (`upward = true`).
pub fn turned_line(text: &str, size: f32, tracking: f32, across: f32, upward: bool) -> (String, f32) {
    let k = size / f32::from(INTER_SB_FACE.units_per_em());
    let glyphs: Vec<_> = text
        .chars()
        .filter_map(|c| INTER_SB_FACE.glyph_index(c))
        .collect();
    if glyphs.is_empty() {
        return (String::new(), 0.0);
    }
    let advance = |g| f32::from(INTER_SB_FACE.glyph_hor_advance(g).unwrap_or(0)) * k + tracking;
    let length = (glyphs.iter().map(|g| advance(*g)).sum::<f32>() - tracking).max(1.0);
    let caps = f32::from(INTER_SB_FACE.capital_height().unwrap_or(INTER_SB_FACE.ascender())) * k;
    let mut pen = Turned {
        out: String::new(),
        k,
        x: 0.0,
        base: (across - caps) / 2.0,
        across,
        length,
        upward,
    };
    for g in glyphs {
        INTER_SB_FACE.outline_glyph(g, &mut pen);
        pen.x += advance(g);
    }
    (pen.out, length)
}

struct Turned {
    out: String,
    k: f32,
    x: f32,
    base: f32,
    across: f32,
    length: f32,
    upward: bool,
}

impl Turned {
    fn put(&mut self, command: char, points: &[(f32, f32)]) {
        self.out.push(command);
        for &(x, y) in points {
            let (along, up) = (self.x + x * self.k, self.base + y * self.k);
            let (sx, sy) = if self.upward {
                (self.across - up, self.length - along)
            } else {
                (up, along)
            };
            let _ = write!(self.out, "{sx:.2} {sy:.2} ");
        }
    }
}

impl OutlineBuilder for Turned {
    fn move_to(&mut self, x: f32, y: f32) {
        self.put('M', &[(x, y)]);
    }
    fn line_to(&mut self, x: f32, y: f32) {
        self.put('L', &[(x, y)]);
    }
    fn quad_to(&mut self, x1: f32, y1: f32, x: f32, y: f32) {
        self.put('Q', &[(x1, y1), (x, y)]);
    }
    fn curve_to(&mut self, x1: f32, y1: f32, x2: f32, y2: f32, x: f32, y: f32) {
        self.put('C', &[(x1, y1), (x2, y2), (x, y)]);
    }
    fn close(&mut self) {
        self.out.push('Z');
    }
}
