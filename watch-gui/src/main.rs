#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod db;
mod dock;
mod docs;
mod fonts;
mod icons;
mod math;
mod model;
mod paths;
mod theme;
mod ui;

use std::path::PathBuf;

use clap::Parser;
use gpui::{
    App, AppContext, Bounds, TitlebarOptions, WindowBounds, WindowOptions, prelude::*, px, size,
};
use gpui_platform::application;

use crate::paths::SiftPaths;
use crate::ui::ThreadDeskView;

#[derive(Parser, Debug)]
#[command(
    name = "sift-watch",
    about = "Read-only Rust + GPUI desktop watcher for Sift (TreeMail x Thread Desk)"
)]
struct Args {
    /// Filter to a workspace by project name (e.g. my-project), workspace ID, or path.
    #[arg(short, long)]
    workspace: Option<String>,

    /// Explicit path to sift.db (defaults to standard Sift XDG/AppData path).
    #[arg(long)]
    db: Option<PathBuf>,

    /// Launch directly into rich Demo Preview mode (toggleable anytime via 'd' or Demo button).
    #[arg(long)]
    demo: bool,

    /// Optional starting Clarity theme override (e.g. ClarityDark, ClarityLight, ClarityDarkProtan).
    #[arg(long)]
    theme: Option<String>,
}

fn main() {
    let args = Args::parse();
    let paths = SiftPaths::resolve(args.db.as_deref());
    let workspace_filter = args.workspace;
    let demo_mode = args.demo;
    let theme_override = args.theme;

    application().run(move |cx: &mut App| {
        if let Err(err) = fonts::load_bundled_fonts(cx.text_system()) {
            eprintln!("Warning: failed to load bundled fonts: {err:#}");
        }

        cx.on_window_closed(|cx, _| {
            if cx.windows().is_empty() {
                cx.quit();
            }
        })
        .detach();

        let bounds = Bounds::centered(None, size(px(1360.0), px(840.0)), cx);
        let title = match (&workspace_filter, demo_mode) {
            (_, true) => "Sift Watch — TreeMail × Thread Desk (Demo · Read-Only)".to_string(),
            (Some(w), false) => format!("Sift Watch — {} (TreeMail × Thread Desk · Read-Only)", w),
            (None, false) => "Sift Watch — TreeMail × Thread Desk (Read-Only)".to_string(),
        };

        let paths_clone = paths.clone();
        let ws_clone = workspace_filter.clone();
        let theme_clone = theme_override.clone();
        cx.open_window(
            WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(bounds)),
                window_min_size: Some(size(px(960.0), px(600.0))),
                app_id: Some("sift-watch".to_string()),
                titlebar: Some(TitlebarOptions {
                    title: Some(title.into()),
                    ..Default::default()
                }),
                ..Default::default()
            },
            move |window, cx| {
                cx.new(|cx| {
                    ThreadDeskView::new(paths_clone, ws_clone, demo_mode, theme_clone, window, cx)
                })
            },
        )
        .detach_and_log_err(cx);
        cx.activate(true);
    });
}
