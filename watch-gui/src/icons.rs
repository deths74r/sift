//! Crisp 16x16, 1.5px round-stroke vector icons for Sift Watch.

use gpui::{Svg, prelude::*, px, rgb, svg};

macro_rules! icons {
    ($( $id:ident: $stroke:literal, $fill:literal; )*) => {
        #[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
        #[allow(dead_code)]
        pub enum Icon { $($id,)* }

        impl Icon {
            pub const fn source(self) -> &'static [u8] {
                match self {
                    $(Self::$id => concat!(
                        r##"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><path d=""##,
                        $stroke,
                        r##"" fill="none" stroke="#000" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/><path d=""##,
                        $fill,
                        r##"" fill="#000"/></svg>"##
                    ).as_bytes(),)*
                }
            }
        }
    };
}

icons! {
    // Sift tree-filter emblem
    Sift:       "M2.5 3h11l-4.2 5v4.5l-2.6 1.2V8z", "M0 0";
    // Read-only observer eye
    Eye:        "M1.8 8c1.7-2.7 3.8-4 6.2-4s4.5 1.3 6.2 4c-1.7 2.7-3.8 4-6.2 4S3.5 10.7 1.8 8z", "M8 6.3a1.7 1.7 0 1 0 0 3.4 1.7 1.7 0 0 0 0-3.4z";
    // Markdown / planning document
    Doc:        "M4 2h5.2L12.5 5.3V14H4zM9 2v3.5h3.5M6 8h4M6 10.5h3", "M0 0";
    // Outgoing cross-link arrow
    LinkOut:    "M6.5 3.5h6v6M12.5 3.5 6 10M4 6.5v6h6", "M0 0";
    // Pin / Pinned card
    Pin:        "M6 2.5h4l-.6 4 2.1 2.5h-7l2.1-2.5zM8 9v4.8", "M0 0";
    PinFilled:  "M8 9v4.8", "M5.5 2.2h5l-.7 4.1 2.2 2.7H4l2.2-2.7z";
    // File lease lock
    Lock:       "M5.4 7V5.2a2.6 2.6 0 0 1 5.2 0V7", "M3.6 7h8.8v6.4H3.6z";
    // Evidence paperclip
    Paperclip:  "M11.2 5.2 6.1 10.3a1.6 1.6 0 0 0 2.3 2.3l5.1-5.1a3.1 3.1 0 0 0-4.4-4.4L3.8 8.4a4.5 4.5 0 0 0 6.4 6.4l4-4", "M0 0";
    // Refresh circular arrow
    Refresh:    "M13 8a5 5 0 1 1-1.5-3.6M13 2.5v2.8h-2.8", "M0 0";
    // Copy to clipboard
    Copy:       "M5.5 5.5h7.5v8H5.5zM3 10.5V3h7.5", "M0 0";
    // Close X
    Close:      "M4 4l8 8M12 4l-8 8", "M0 0";
    // Back arrow
    Back:       "M12.5 8H3.8M7.5 4.2 3.8 8l3.7 3.8", "M0 0";
    // Chevrons
    ChevDown:   "M4 6l4 4 4-4", "M0 0";
    ChevRight:  "M6 4l4 4-4 4", "M0 0";
    // Check / Checkbox / Empty box
    Check:      "M3.5 8.4 6.6 11.4 12.5 4.8", "M0 0";
    CheckBox:   "M3 3h10v10H3zM5.5 8.2 7.2 10 10.8 6", "M0 0";
    Square:     "M3 3h10v10H3z", "M0 0";
    // Sync arrows
    Sync:       "M3 7.2V6a2 2 0 0 1 2-2h7M10.2 2l2 2-2 2M13 8.8V10a2 2 0 0 1-2 2H4M5.8 14l-2-2 2-2", "M0 0";
    // Demo / Sparkle
    Spark:      "M8 2l1.4 4.1L13.5 7.5l-4.1 1.4L8 13l-1.4-4.1L2.5 7.5l4.1-1.4z", "M0 0";
    // Git branch / Handoff route
    Branch:     "M4.5 3.5v9M4.5 10c0-2 7-1.5 7-4.5", "M3.2 2.2a1.3 1.3 0 1 0 2.6 0 1.3 1.3 0 0 0-2.6 0zM10.2 4.2a1.3 1.3 0 1 0 2.6 0 1.3 1.3 0 0 0-2.6 0zM3.2 11.8a1.3 1.3 0 1 0 2.6 0 1.3 1.3 0 0 0-2.6 0z";
    // Alert / Dispute triangle
    Alert:      "M8 2.4 13.8 13H2.2zM8 6.5v3", "M7.2 10.6h1.6v1.6H7.2z";
    // Clear / Trash
    Clear:      "M3.5 4.5h9M6 4.5V3h4v1.5M4.8 4.5l.6 8.5h5.2l.6-8.5", "M0 0";
    // Terminal / CLI
    Terminal:   "M2.5 3.5h11v9h-11zM5 6.8 7 8.4 5 10M8.2 10h2.8", "M0 0";
    // Dock & window chrome icons
    Splitv:     "M2.5 3h11v10h-11zM8 3v10", "M0 0";
    Float:      "M7 3h6v6M13 3 7.8 8.2M10 10.5V13H3V6h2.5", "M0 0";
    Max:        "M3 3h10v10H3zM3 5.8h10", "M0 0";
    Palette:    "M8 2.3a5.7 5.7 0 1 0 0 11.4c1.1 0 1.6-.6 1.6-1.3 0-.6-.4-1-.4-1.4 0-.6.5-1 1.2-1h1.3a2 2 0 0 0 2-2A5.7 5.7 0 0 0 8 2.3z", "M5.4 6.4a.9.9 0 1 0 0 1.8.9.9 0 0 0 0-1.8zM8 4.8a.9.9 0 1 0 0 1.8.9.9 0 0 0 0-1.8zM10.6 6.4a.9.9 0 1 0 0 1.8.9.9 0 0 0 0-1.8z";
    Facts:      "M3 3.5h10v9H3zM6.5 3.5v9M8.5 6.5h2.5M8.5 9h2.5", "M0 0";
    MoveEdge:   "M2.5 4h11v8h-11zM9.5 4v8M5.2 8h2.6M6.6 6.6 8 8 6.6 9.4", "M0 0";
    Sort:       "M3 4.5h10M4.5 8h7M6.5 11.5h3", "M0 0";
    ArrowUp:    "M8 12.5V3.5M4.5 7 8 3.5 11.5 7", "M0 0";
    ArrowDown:  "M8 3.5v9M4.5 9 8 12.5 11.5 9", "M0 0";
}

/// Render a crisp vector SVG icon at `size` px in `color`.
pub fn icon(kind: Icon, size: f32, color: u32) -> Svg {
    svg()
        .data(kind.source())
        .flex_none()
        .w(px(size))
        .h(px(size))
        .text_color(rgb(color))
}
