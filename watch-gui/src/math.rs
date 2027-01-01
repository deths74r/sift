//! Pure-Rust LaTeX math typesetting engine (`mitex` -> `typst` -> `typst-svg`).
//!
//! Converts `$...$` inline math and `$$...$$` display math into crisp vector SVG byte buffers
//! sized in logical pixels, cached in memory so GPUI scrolling stays smooth.

use std::collections::HashMap;
use std::sync::{Arc, Mutex, OnceLock};

use typst::diag::{FileError, FileResult};
use typst::foundations::{Bytes, Datetime, Duration};
use typst::syntax::{FileId, RootedPath, Source, VirtualPath, VirtualRoot};
use typst::text::{Font, FontBook};
use typst::utils::LazyHash;
use typst::{Library, LibraryExt, World};
use typst_layout::PagedDocument;
use typst_svg::SvgOptions;

#[derive(Debug, Clone)]
pub struct RenderedMath {
    pub svg_bytes: Arc<Vec<u8>>,
    pub width_px: f32,
    pub height_px: f32,
}

struct TypstStaticEnv {
    library: LazyHash<Library>,
    book: LazyHash<FontBook>,
    fonts: Vec<Font>,
}

fn typst_env() -> &'static TypstStaticEnv {
    static ENV: OnceLock<TypstStaticEnv> = OnceLock::new();
    ENV.get_or_init(|| {
        let mut book = FontBook::new();
        let mut fonts = Vec::new();
        for data in typst_assets::fonts() {
            let buffer = Bytes::new(data);
            for font in Font::iter(buffer) {
                book.push(font.info().clone());
                fonts.push(font);
            }
        }
        TypstStaticEnv {
            library: LazyHash::new(Library::default()),
            book: LazyHash::new(book),
            fonts,
        }
    })
}

struct MathWorld {
    env: &'static TypstStaticEnv,
    source: Source,
}

impl MathWorld {
    fn new(typst_src: String) -> Self {
        let vpath = VirtualPath::new("math.typ").expect("valid virtual path");
        let id = FileId::new(RootedPath::new(VirtualRoot::Project, vpath));
        Self {
            env: typst_env(),
            source: Source::new(id, typst_src),
        }
    }
}

impl World for MathWorld {
    fn library(&self) -> &LazyHash<Library> {
        &self.env.library
    }

    fn book(&self) -> &LazyHash<FontBook> {
        &self.env.book
    }

    fn main(&self) -> FileId {
        self.source.id()
    }

    fn source(&self, id: FileId) -> FileResult<Source> {
        if id == self.source.id() {
            Ok(self.source.clone())
        } else {
            Err(FileError::NotFound(id.vpath().get_without_slash().into()))
        }
    }

    fn file(&self, id: FileId) -> FileResult<Bytes> {
        Err(FileError::NotFound(id.vpath().get_without_slash().into()))
    }

    fn font(&self, index: usize) -> Option<Font> {
        self.env.fonts.get(index).cloned()
    }

    fn today(&self, _offset: Option<Duration>) -> Option<Datetime> {
        None
    }
}

/// Complete Typst shims for all helper identifiers emitted by `mitex::convert_math`.
const MITEX_PREAMBLE: &str = r#"
#let zws = sym.zws
#let imath = sym.dotless.i
#let jmath = sym.dotless.j
#let textmath(x) = [#x]
#let textbf(x) = strong(x)
#let textit(x) = emph(x)
#let textrm(x) = [#x]
#let texttt(x) = raw(repr(x))
#let mitexsqrt(..args) = {
  let pos = args.pos()
  if pos.len() == 1 {
    math.sqrt(pos.at(0))
  } else if pos.len() >= 2 {
    math.root(pos.at(0), pos.at(1))
  } else {
    math.sqrt[]
  }
}
#let mitexdisplay(x) = math.display(x)
#let mitexinline(x) = math.inline(x)
#let mitexscript(x) = math.script(x)
#let mitexsscript(x) = math.sscript(x)
#let mitexbold(x) = math.bold(x)
#let mitexmathbf(x) = math.bold(math.upright(x))
#let mitexupright(x) = math.upright(x)
#let mitexitalic(x) = math.italic(x)
#let mitexcal(x) = math.cal(x)
#let mitexfrak(x) = math.frak(x)
#let mitexbb(x) = math.bb(x)
#let mitexsans(x) = math.sans(x)
#let mitexmono(x) = math.mono(x)
#let mitexoverbrace(..args) = math.overbrace(..args)
#let mitexunderbrace(..args) = math.underbrace(..args)
#let mitexoverbracket(..args) = math.overbracket(..args)
#let mitexunderbracket(..args) = math.underbracket(..args)
#let mitexphantom(x) = hide(x)
#let mitexbox(x) = box(x)
#let mitexcolor(c, x) = x
#let mitexoperatorname(x) = math.op(x)
#let mitexlimits(x) = math.limits(x)
#let mitexnolimits(x) = math.scripts(x)
#let mitexoverset(a, b) = math.attach(b, t: a)
#let mitexunderset(a, b) = math.attach(b, b: a)
#let mitexstackrel(a, b) = math.attach(b, t: a)
#let mitexarray(..args) = math.mat(delim: none, ..args)
#let mitexmatrix(..args) = math.mat(..args)
#let mitexpmatrix(..args) = math.mat(delim: "(", ..args)
#let mitexbmatrix(..args) = math.mat(delim: "[", ..args)
#let mitexBmatrix(..args) = math.mat(delim: "{", ..args)
#let mitexvmatrix(..args) = math.mat(delim: "|", ..args)
#let mitexVmatrix(..args) = math.mat(delim: "‖", ..args)
#let mitexcases(..args) = math.cases(..args)
#let mitexaligned(..args) = args.pos().join()
#let substack(x) = x
"#;

fn parse_svg_pt_attr(svg: &str, attr: &str) -> Option<f32> {
    let needle = format!(r#"{attr}=""#);
    let start = svg.find(&needle)? + needle.len();
    let rest = &svg[start..];
    let end = rest.find('"')?;
    let val = rest[..end].trim();
    if let Some(pt) = val.strip_suffix("pt") {
        pt.trim().parse::<f32>().ok().map(|v| v * (96.0 / 72.0))
    } else if let Some(px) = val.strip_suffix("px") {
        px.trim().parse::<f32>().ok()
    } else {
        val.parse::<f32>().ok()
    }
}

fn compile_typst_math(typst_math: &str, display: bool, font_size_pt: f32) -> Option<RenderedMath> {
    let margin = if display { "3pt" } else { "1pt" };
    let body = if display {
        format!("$ {typst_math} $")
    } else {
        format!("${typst_math}$")
    };
    let doc_src = format!(
        "#set page(width: auto, height: auto, margin: {margin}, fill: none)\n\
         #set text(size: {font_size_pt:.2}pt, fill: rgb(\"#000000\"))\n\
         {MITEX_PREAMBLE}\n\
         {body}\n"
    );

    let world = MathWorld::new(doc_src);
    let warned = typst::compile::<PagedDocument>(&world);
    let doc = warned.output.ok()?;
    let page = doc.pages().first()?;
    let svg = typst_svg::svg(page, &SvgOptions::default());
    let width_px = parse_svg_pt_attr(&svg, "width").unwrap_or(48.0).max(4.0);
    let height_px = parse_svg_pt_attr(&svg, "height").unwrap_or(16.0).max(8.0);

    Some(RenderedMath {
        svg_bytes: Arc::new(svg.into_bytes()),
        width_px,
        height_px,
    })
}

/// Render a LaTeX math expression to a cached vector SVG sized for GPUI.
/// Returns `None` on malformed or unsupported expressions so the caller can fall back cleanly.
pub fn render_latex_svg(latex: &str, display: bool, font_size_pt: f32) -> Option<RenderedMath> {
    let trimmed = latex.trim();
    if trimmed.is_empty() || trimmed.len() > 4096 {
        return None;
    }

    let size_key = (font_size_pt.clamp(6.0, 48.0) * 10.0).round() as u16;
    let cache_key = (trimmed.to_string(), display, size_key);

    static CACHE: OnceLock<Mutex<HashMap<(String, bool, u16), Option<RenderedMath>>>> =
        OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));

    if let Ok(guard) = cache.lock() {
        if let Some(hit) = guard.get(&cache_key) {
            return hit.clone();
        }
    }

    let rendered = match mitex::convert_math(trimmed, None) {
        Ok(typst_math) => compile_typst_math(&typst_math, display, font_size_pt),
        Err(_) => None,
    };

    if let Ok(mut guard) = cache.lock() {
        if guard.len() > 512 {
            guard.clear();
        }
        guard.insert(cache_key, rendered.clone());
    }

    rendered
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn renders_dsp_and_physics_latex_to_svg() {
        let cases = [
            (r"\frac{Y}{F} = \frac{1 + r q}{C}", true),
            (r"\frac{Y(z)}{F(z)} = \frac{1 + r z^{-1}}{C(z)}, \quad \lvert \text{Loss}(e^{j\omega}) \rvert \le 1", true),
            (r"|1 + r \cdot e^{-j 2 \pi / p}|", false),
            (r"r \cdot \frac{|T(q_0)|}{|1 + r q_0|}", false),
            (r"\sum_{k=0}^{N-1} x[k] e^{-j 2\pi k n / N}", true),
            (r"\sqrt{1 - g^2} + \sqrt[3]{x}", false),
            (r"\mathbf{A} \in \mathbb{R}^{n \times n}, \quad \mathrm{RMS} \ge -60\,\text{dB}", true),
            (r"\begin{cases} 1 & x \ge 0 \\ 0 & x < 0 \end{cases}", true),
        ];
        for (expr, display) in cases {
            let converted = mitex::convert_math(expr, None).unwrap_or_else(|e| panic!("mitex err for {expr}: {e}"));
            let res = render_latex_svg(expr, display, if display { 13.5 } else { 11.0 });
            if res.is_none() {
                let doc_src = format!(
                    "#set page(width: auto, height: auto, margin: 2pt, fill: none)\n\
                     #set text(size: 12pt, fill: rgb(\"#000000\"))\n\
                     {MITEX_PREAMBLE}\n\
                     $ {converted} $\n"
                );
                let world = MathWorld::new(doc_src);
                let warned = typst::compile::<PagedDocument>(&world);
                panic!("typst failed for `{expr}`\nmitex -> `{converted}`\ndiags -> {:?}", warned.output.err());
            }
            let res = res.unwrap();
            let svg = std::str::from_utf8(&res.svg_bytes).expect("utf8 svg");
            assert!(svg.starts_with("<svg"), "expected svg for {expr}");
            assert!(res.width_px > 6.0 && res.height_px > 6.0);
        }
    }
}
