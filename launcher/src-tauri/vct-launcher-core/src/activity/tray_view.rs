// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! What the tray shows for an [`ActivitySnapshot`]: the dot on the icon,
//! the tooltip, the menu label, and where the activity panel opens.
//!
//! Everything here is a pure function, so the launcher's `tray.rs` /
//! `activity_panel.rs` only ACT on these decisions (the launcher crate's
//! test binary does not run on Windows; this crate's does).

use super::{Activity, ActivitySnapshot};

/// Tooltip shown when nothing is going on.
pub const IDLE_TOOLTIP: &str = "VibeCoded Tools Launcher";
/// Windows cuts a tray tooltip at 127 characters; stay clear of it.
pub const TOOLTIP_MAX_CHARS: usize = 120;
/// A click on the tray icon this soon after the panel hid itself on losing
/// focus is the SAME click that took the focus away: it means "close".
pub const BLUR_REOPEN_GUARD_MS: i64 = 400;

/// The small dot drawn at the bottom-right of the tray icon.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TrayDot {
    /// Nothing to say: the plain icon.
    None,
    /// Something is running or queued (blue).
    Working,
    /// A failure the user has not looked at yet (red).
    Failed,
    /// Something the user should look at without hurry (amber): a run that
    /// finished with a warning and was not looked at yet, or a standing
    /// condition such as a waiting orchestrator update.
    Attention,
}

impl TrayDot {
    /// The dot's fill colour, `None` for no dot.
    pub fn rgb(self) -> Option<[u8; 3]> {
        match self {
            TrayDot::None => None,
            TrayDot::Working => Some([0x3b, 0x9b, 0xff]),
            TrayDot::Failed => Some([0xff, 0x4d, 0x5e]),
            TrayDot::Attention => Some([0xfb, 0xbf, 0x24]),
        }
    }
}

/// Which dot the icon carries. A failure nobody looked at wins over work
/// in progress (it is the one thing the user must not miss); work in
/// progress wins over amber, which is a run that finished with a warning
/// nobody looked at yet, or `attention`, a standing condition
/// (`attention` = a short text naming it, e.g. "update available").
pub fn tray_dot(snapshot: &ActivitySnapshot, attention: Option<&str>) -> TrayDot {
    if snapshot.unseen_failures > 0 {
        TrayDot::Failed
    } else if !snapshot.running.is_empty() || !snapshot.queued.is_empty() {
        TrayDot::Working
    } else if snapshot.unseen_warnings > 0 || attention.is_some() {
        TrayDot::Attention
    } else {
        TrayDot::None
    }
}

/// `1120` → `1,120`.
pub fn thousands(n: u64) -> String {
    let digits = n.to_string();
    let mut out = String::with_capacity(digits.len() + digits.len() / 3);
    for (i, c) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(c);
    }
    out
}

/// "1 running, 3 queued" / "2 running" / "3 queued"; `None` when idle.
pub fn counts_label(running: usize, queued: usize) -> Option<String> {
    match (running, queued) {
        (0, 0) => None,
        (r, 0) => Some(format!("{r} running")),
        (0, q) => Some(format!("{q} queued")),
        (r, q) => Some(format!("{r} running, {q} queued")),
    }
}

/// The tray menu item that opens the panel.
pub fn activity_menu_label(snapshot: &ActivitySnapshot) -> String {
    match &snapshot.counts_label {
        Some(counts) => format!("Activity ({counts})"),
        None => "Activity".to_string(),
    }
}

/// "Code graph VibeCoded Orchestrator" — what an activity is, in one go.
pub fn activity_name(activity: &Activity) -> String {
    match (
        activity.title.trim().is_empty(),
        activity.subject.trim().is_empty(),
    ) {
        (false, false) => format!("{} {}", activity.title.trim(), activity.subject.trim()),
        (false, true) => activity.title.trim().to_string(),
        (true, false) => activity.subject.trim().to_string(),
        (true, true) => activity.kind.clone(),
    }
}

fn cut(text: String, max: usize) -> String {
    if text.chars().count() <= max {
        return text;
    }
    let mut out: String = text.chars().take(max.saturating_sub(1)).collect();
    out.push('…');
    out
}

/// The tray tooltip, at most [`TOOLTIP_MAX_CHARS`] characters:
///   - work in progress: `VCT: 1 running, 3 queued - Code graph Transcrypt 1,120/3,310`
///   - else an unseen failure: `VCT: 1 failed - KG summary SerataPerfetta`
///   - else an unseen warning: `VCT: 1 with a warning - Module catalog`
///   - else `attention`: `VCT: update available`
///   - else [`IDLE_TOOLTIP`].
pub fn tray_tooltip(snapshot: &ActivitySnapshot, attention: Option<&str>) -> String {
    if let Some(counts) = &snapshot.counts_label {
        let mut text = format!("VCT: {counts}");
        if let Some(head) = snapshot.running.first().or(snapshot.queued.first()) {
            text.push_str(" - ");
            text.push_str(&activity_name(head));
            match (head.done, head.total) {
                (Some(done), Some(total)) => {
                    text.push_str(&format!(" {}/{}", thousands(done), thousands(total)));
                }
                (Some(done), None) => text.push_str(&format!(" {}", thousands(done))),
                _ => {}
            }
        }
        return cut(text, TOOLTIP_MAX_CHARS);
    }
    if snapshot.unseen_failures > 0 {
        let mut text = format!("VCT: {} failed", snapshot.unseen_failures);
        let last_failed = snapshot
            .recent
            .iter()
            .find(|a| a.status == super::ActivityStatus::Failed);
        if let Some(failed) = last_failed {
            text.push_str(" - ");
            text.push_str(&activity_name(failed));
        }
        return cut(text, TOOLTIP_MAX_CHARS);
    }
    if snapshot.unseen_warnings > 0 {
        let mut text = format!("VCT: {} with a warning", snapshot.unseen_warnings);
        let last_warned = snapshot
            .recent
            .iter()
            .find(|a| a.status == super::ActivityStatus::Warning);
        if let Some(warned) = last_warned {
            text.push_str(" - ");
            text.push_str(&activity_name(warned));
        }
        return cut(text, TOOLTIP_MAX_CHARS);
    }
    match attention.map(str::trim).filter(|a| !a.is_empty()) {
        Some(attention) => cut(format!("VCT: {attention}"), TOOLTIP_MAX_CHARS),
        None => IDLE_TOOLTIP.to_string(),
    }
}

// ---------------------------------------------------------------------------
// The dot, drawn into the icon's pixels
// ---------------------------------------------------------------------------

/// `rgba` (`width` x `height`, 4 bytes per pixel, straight alpha) with a
/// filled dot at the bottom-right: the fill colour inside a dark ring, so
/// the dot stays readable on a light and on a dark taskbar. Returns the
/// input unchanged when the buffer does not match the size (never panics).
pub fn draw_dot(rgba: &[u8], width: u32, height: u32, fill: [u8; 3]) -> Vec<u8> {
    let mut out = rgba.to_vec();
    let (w, h) = (width as usize, height as usize);
    if w == 0 || h == 0 || out.len() != w * h * 4 {
        return out;
    }
    const RING: [u8; 3] = [0x12, 0x16, 0x24];
    let side = w.min(h) as f32;
    // The dot covers a good third of the icon: a 16 px tray slot leaves it
    // about 6 px wide, the smallest size that still reads as a colour.
    let outer = side * 0.24;
    let inner = outer * 0.72;
    let cx = w as f32 - outer;
    let cy = h as f32 - outer;
    // 4x4 supersampling: the icon is drawn small, hard edges look broken.
    const SUB: usize = 4;
    let x0 = (cx - outer).floor().max(0.0) as usize;
    let y0 = (cy - outer).floor().max(0.0) as usize;
    for y in y0..h {
        for x in x0..w {
            let (mut in_outer, mut in_inner) = (0u32, 0u32);
            for sy in 0..SUB {
                for sx in 0..SUB {
                    let px = x as f32 + (sx as f32 + 0.5) / SUB as f32;
                    let py = y as f32 + (sy as f32 + 0.5) / SUB as f32;
                    let d2 = (px - cx).powi(2) + (py - cy).powi(2);
                    if d2 <= outer * outer {
                        in_outer += 1;
                    }
                    if d2 <= inner * inner {
                        in_inner += 1;
                    }
                }
            }
            if in_outer == 0 {
                continue;
            }
            let samples = (SUB * SUB) as f32;
            let cover = in_outer as f32 / samples;
            let fill_share = in_inner as f32 / in_outer as f32;
            let i = (y * w + x) * 4;
            let old_alpha = out[i + 3] as f32 / 255.0;
            let new_alpha = cover + old_alpha * (1.0 - cover);
            for c in 0..3 {
                let dot = fill[c] as f32 * fill_share + RING[c] as f32 * (1.0 - fill_share);
                let old = out[i + c] as f32;
                let mixed = if new_alpha > 0.0 {
                    (dot * cover + old * old_alpha * (1.0 - cover)) / new_alpha
                } else {
                    0.0
                };
                out[i + c] = mixed.round().clamp(0.0, 255.0) as u8;
            }
            out[i + 3] = (new_alpha * 255.0).round().clamp(0.0, 255.0) as u8;
        }
    }
    out
}

// ---------------------------------------------------------------------------
// The panel: where it opens, and what a click does
// ---------------------------------------------------------------------------

/// A rectangle in physical screen pixels.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ScreenRect {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

impl ScreenRect {
    fn right(self) -> i32 {
        self.x + self.width
    }
    fn bottom(self) -> i32 {
        self.y + self.height
    }
    fn center_y(self) -> i32 {
        self.y + self.height / 2
    }
}

/// The panel's top-left corner. With the tray icon's rectangle known the
/// panel is centred on the icon, above it when the icon sits in the lower
/// half of the work area (a bottom taskbar) and below it otherwise (a top
/// bar). Without one (Linux tray icons report no position) it opens in the
/// bottom-right corner. Either way it is kept inside `work_area` with a
/// `margin` to the edges.
pub fn panel_position(
    tray_icon: Option<ScreenRect>,
    work_area: ScreenRect,
    panel: (i32, i32),
    margin: i32,
) -> (i32, i32) {
    let (panel_w, panel_h) = panel;
    let (x, y) = match tray_icon {
        Some(icon) => {
            let x = icon.x + icon.width / 2 - panel_w / 2;
            let y = if icon.center_y() >= work_area.center_y() {
                icon.y - margin - panel_h
            } else {
                icon.bottom() + margin
            };
            (x, y)
        }
        None => (
            work_area.right() - panel_w - margin,
            work_area.bottom() - panel_h - margin,
        ),
    };
    let clamp = |value: i32, low: i32, high: i32| {
        // A work area smaller than the panel: keep the top-left visible.
        if high < low {
            low
        } else {
            value.clamp(low, high)
        }
    };
    (
        clamp(
            x,
            work_area.x + margin,
            work_area.right() - panel_w - margin,
        ),
        clamp(
            y,
            work_area.y + margin,
            work_area.bottom() - panel_h - margin,
        ),
    )
}

/// What a request to toggle the panel should do.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PanelToggle {
    Show,
    Hide,
    /// The panel just closed itself for this very click; leave it closed.
    Nothing,
}

/// Decision for a left click on the tray icon. `since_blur_hide_ms` is how
/// long ago the panel hid itself on losing focus (`None` = never).
///
/// Clicking the icon while the panel is open first takes the focus away
/// from the panel — which hides it — and only then delivers the click. Read
/// naively that click would reopen the panel, so it could never be closed
/// from the icon. A click within [`BLUR_REOPEN_GUARD_MS`] of that hide is
/// the closing click.
pub fn panel_toggle(visible: bool, since_blur_hide_ms: Option<i64>) -> PanelToggle {
    if visible {
        return PanelToggle::Hide;
    }
    match since_blur_hide_ms {
        Some(ms) if (0..BLUR_REOPEN_GUARD_MS).contains(&ms) => PanelToggle::Nothing,
        _ => PanelToggle::Show,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::activity::{ActivitySpec, Book, Progress};

    fn spec(id: &str, subject: &str, title: &str) -> ActivitySpec {
        ActivitySpec::new(id, "code_graph_build", subject, title)
    }

    fn mockup_snapshot() -> ActivitySnapshot {
        let mut book = Book::new();
        book.start(spec("cg", "VibeCoded Orchestrator", "Code graph"), 1_000);
        book.progress("cg", Progress::step("Code graph").of(1_120, 3_310));
        book.queue(spec("kg", "SerataPerfetta", "KG sync"), 1_000);
        book.queue(spec("ub", "Arzillibus", "Update bundle"), 1_000);
        book.queue(spec("mb", "vct-rl-reranker", "Module image build"), 1_000);
        book.snapshot(2_000)
    }

    fn failed_snapshot() -> ActivitySnapshot {
        let mut book = Book::new();
        book.start(spec("ks", "SerataPerfetta", "KG summary"), 1_000);
        book.finish("ks", Some("boom".into()), 2_000);
        book.snapshot(3_000)
    }

    // ─── the dot ────────────────────────────────────────────────────────

    #[test]
    fn idle_has_no_dot_and_work_is_blue() {
        assert_eq!(tray_dot(&ActivitySnapshot::empty(), None), TrayDot::None);
        assert_eq!(tray_dot(&mockup_snapshot(), None), TrayDot::Working);

        let mut book = Book::new();
        book.queue(spec("q", "P", "KG sync"), 1);
        assert_eq!(
            tray_dot(&book.snapshot(2), None),
            TrayDot::Working,
            "queued work alone is work"
        );
    }

    #[test]
    fn an_unseen_failure_is_red_until_it_is_seen() {
        let mut book = Book::new();
        book.start(spec("ks", "SerataPerfetta", "KG summary"), 1_000);
        book.finish("ks", Some("boom".into()), 2_000);
        assert_eq!(tray_dot(&book.snapshot(3_000), None), TrayDot::Failed);

        // Still red while other work runs: the failure must not be missed.
        book.start(spec("cg", "P", "Code graph"), 3_000);
        assert_eq!(tray_dot(&book.snapshot(3_000), None), TrayDot::Failed);

        book.mark_seen();
        assert_eq!(tray_dot(&book.snapshot(3_000), None), TrayDot::Working);
        book.finish("cg", None, 4_000);
        assert_eq!(tray_dot(&book.snapshot(4_000), None), TrayDot::None);
    }

    #[test]
    fn attention_is_amber_only_when_nothing_else_is_going_on() {
        let attention = Some("update available");
        assert_eq!(
            tray_dot(&ActivitySnapshot::empty(), attention),
            TrayDot::Attention
        );
        assert_eq!(tray_dot(&mockup_snapshot(), attention), TrayDot::Working);
        assert_eq!(tray_dot(&failed_snapshot(), attention), TrayDot::Failed);
    }

    fn warned_snapshot() -> ActivitySnapshot {
        let mut book = Book::new();
        book.start(spec("cat", "", "Module catalog"), 1_000);
        book.finish_warn("cat", "could not be refreshed".into(), 2_000);
        book.snapshot(3_000)
    }

    #[test]
    fn an_unseen_warning_is_amber_never_red_and_below_work_and_failures() {
        assert_eq!(tray_dot(&warned_snapshot(), None), TrayDot::Attention);
        assert_eq!(TrayDot::Attention.rgb(), Some([0xfb, 0xbf, 0x24]), "amber");

        let mut book = Book::new();
        book.start(spec("cat", "", "Module catalog"), 1_000);
        book.finish_warn("cat", "w".into(), 2_000);
        book.start(spec("cg", "P", "Code graph"), 2_000);
        assert_eq!(tray_dot(&book.snapshot(3_000), None), TrayDot::Working);
        book.finish("cg", Some("boom".into()), 3_000);
        assert_eq!(tray_dot(&book.snapshot(3_000), None), TrayDot::Failed);
        book.mark_seen();
        assert_eq!(
            tray_dot(&book.snapshot(3_000), None),
            TrayDot::None,
            "looking at the panel clears the warning too"
        );
    }

    #[test]
    fn the_tooltip_names_the_run_that_finished_with_a_warning() {
        assert_eq!(
            tray_tooltip(&warned_snapshot(), Some("update available")),
            "VCT: 1 with a warning - Module catalog"
        );
    }

    #[test]
    fn every_dot_but_none_has_its_own_colour() {
        assert_eq!(TrayDot::None.rgb(), None);
        let colours = [
            TrayDot::Working.rgb().unwrap(),
            TrayDot::Failed.rgb().unwrap(),
            TrayDot::Attention.rgb().unwrap(),
        ];
        assert_ne!(colours[0], colours[1]);
        assert_ne!(colours[1], colours[2]);
        assert_ne!(colours[0], colours[2]);
    }

    // ─── tooltip and menu label ─────────────────────────────────────────

    #[test]
    fn the_tooltip_matches_the_approved_wording() {
        assert_eq!(
            tray_tooltip(&mockup_snapshot(), None),
            "VCT: 1 running, 3 queued - Code graph VibeCoded Orchestrator 1,120/3,310"
        );
        assert_eq!(
            tray_tooltip(&failed_snapshot(), None),
            "VCT: 1 failed - KG summary SerataPerfetta"
        );
        assert_eq!(
            tray_tooltip(&ActivitySnapshot::empty(), Some("update available")),
            "VCT: update available"
        );
        assert_eq!(tray_tooltip(&ActivitySnapshot::empty(), None), IDLE_TOOLTIP);
        assert_eq!(
            tray_tooltip(&ActivitySnapshot::empty(), Some("  ")),
            IDLE_TOOLTIP
        );
    }

    #[test]
    fn the_tooltip_names_the_head_of_the_queue_when_nothing_runs_yet() {
        let mut book = Book::new();
        book.queue(spec("kg", "SerataPerfetta", "KG sync"), 1);
        book.queue(spec("ub", "Arzillibus", "Update bundle"), 2);
        assert_eq!(
            tray_tooltip(&book.snapshot(3), None),
            "VCT: 2 queued - KG sync SerataPerfetta"
        );
    }

    #[test]
    fn a_counter_without_a_total_shows_no_slash() {
        let mut book = Book::new();
        book.start(spec("cg", "Transcrypt", "Code graph"), 1);
        book.progress("cg", Progress::step("Indexing").count(1_120));
        assert_eq!(
            tray_tooltip(&book.snapshot(2), None),
            "VCT: 1 running - Code graph Transcrypt 1,120"
        );
    }

    #[test]
    fn work_in_progress_outranks_a_failure_in_the_tooltip_text() {
        let mut book = Book::new();
        book.start(spec("ks", "SerataPerfetta", "KG summary"), 1_000);
        book.finish("ks", Some("boom".into()), 2_000);
        book.start(spec("cg", "Transcrypt", "Code graph"), 3_000);
        assert_eq!(
            tray_tooltip(&book.snapshot(3_000), None),
            "VCT: 1 running - Code graph Transcrypt"
        );
    }

    #[test]
    fn a_long_tooltip_is_cut_below_the_windows_limit() {
        let mut book = Book::new();
        book.start(spec("cg", &"Ünïcödé ".repeat(40), "Code graph"), 1);
        let tip = tray_tooltip(&book.snapshot(2), None);
        assert_eq!(tip.chars().count(), TOOLTIP_MAX_CHARS);
        assert!(tip.ends_with('…'));
    }

    #[test]
    fn the_menu_label_carries_the_counts() {
        assert_eq!(
            activity_menu_label(&mockup_snapshot()),
            "Activity (1 running, 3 queued)"
        );
        assert_eq!(activity_menu_label(&ActivitySnapshot::empty()), "Activity");
        assert_eq!(counts_label(2, 0).as_deref(), Some("2 running"));
        assert_eq!(counts_label(0, 3).as_deref(), Some("3 queued"));
        assert_eq!(counts_label(0, 0), None);
    }

    #[test]
    fn thousands_are_grouped() {
        for (n, text) in [
            (0, "0"),
            (999, "999"),
            (1_000, "1,000"),
            (1_120, "1,120"),
            (12_345_678, "12,345,678"),
        ] {
            assert_eq!(thousands(n), text);
        }
    }

    #[test]
    fn an_activity_is_named_by_what_it_has() {
        let named = |subject: &str, title: &str| {
            let mut book = Book::new();
            book.start(spec("a", subject, title), 1);
            activity_name(book.get("a").unwrap())
        };
        assert_eq!(named("Transcrypt", "Code graph"), "Code graph Transcrypt");
        assert_eq!(named("", "Code graph"), "Code graph");
        assert_eq!(named("Transcrypt", " "), "Transcrypt");
        assert_eq!(named("", ""), "code_graph_build");
    }

    // ─── drawing the dot ────────────────────────────────────────────────

    fn pixel(buf: &[u8], width: u32, x: u32, y: u32) -> [u8; 4] {
        let i = ((y * width + x) * 4) as usize;
        [buf[i], buf[i + 1], buf[i + 2], buf[i + 3]]
    }

    #[test]
    fn the_dot_is_drawn_bottom_right_and_nowhere_else() {
        let (w, h) = (32u32, 32u32);
        let icon = vec![200u8; (w * h * 4) as usize];
        let fill = TrayDot::Working.rgb().unwrap();
        let out = draw_dot(&icon, w, h, fill);
        assert_eq!(out.len(), icon.len());

        // The centre of the dot is the fill colour, fully opaque.
        let centre = pixel(&out, w, 24, 24);
        assert_eq!(centre, [fill[0], fill[1], fill[2], 255]);
        // The other three quadrants are untouched.
        for (x, y) in [(4, 4), (27, 4), (4, 27), (15, 15)] {
            assert_eq!(pixel(&out, w, x, y), [200, 200, 200, 200], "({x},{y})");
        }
        // There is a dark ring between the fill and the icon.
        let ring = pixel(&out, w, 24, 17);
        assert!(
            ring[0] < 60 && ring[1] < 60 && ring[2] < 80,
            "expected the ring at (24,17), got {ring:?}"
        );
    }

    #[test]
    fn the_dot_is_opaque_over_a_transparent_corner() {
        let (w, h) = (16u32, 16u32);
        let icon = vec![0u8; (w * h * 4) as usize];
        let fill = TrayDot::Failed.rgb().unwrap();
        let out = draw_dot(&icon, w, h, fill);
        assert_eq!(pixel(&out, w, 12, 12), [fill[0], fill[1], fill[2], 255]);
        assert_eq!(pixel(&out, w, 2, 2), [0, 0, 0, 0]);
    }

    #[test]
    fn a_dot_is_visible_at_every_tray_size() {
        for side in [16u32, 20, 24, 32, 48, 64, 256] {
            let icon = vec![0u8; (side * side * 4) as usize];
            let out = draw_dot(&icon, side, side, [255, 0, 0]);
            let red = out
                .chunks_exact(4)
                .filter(|p| p[0] > 200 && p[1] < 40 && p[3] == 255)
                .count();
            assert!(red >= 9, "{side}px icon: only {red} fill pixels");
        }
    }

    #[test]
    fn a_buffer_that_does_not_match_its_size_is_returned_unchanged() {
        let odd = vec![7u8; 10];
        assert_eq!(draw_dot(&odd, 32, 32, [1, 2, 3]), odd);
        assert_eq!(draw_dot(&[], 0, 0, [1, 2, 3]), Vec::<u8>::new());
    }

    // ─── the panel ──────────────────────────────────────────────────────

    const WORK: ScreenRect = ScreenRect {
        x: 0,
        y: 0,
        width: 1920,
        height: 1032,
    };
    const PANEL: (i32, i32) = (380, 480);

    #[test]
    fn the_panel_opens_above_an_icon_on_a_bottom_taskbar() {
        let icon = ScreenRect {
            x: 1000,
            y: 1040,
            width: 24,
            height: 24,
        };
        let (x, y) = panel_position(Some(icon), WORK, PANEL, 8);
        assert_eq!(x, 1012 - 190, "centred on the icon");
        // Above the icon would overlap the taskbar edge: kept in the work area.
        assert_eq!(y, 1032 - 480 - 8);
    }

    #[test]
    fn the_panel_opens_below_an_icon_on_a_top_bar() {
        let work = ScreenRect {
            x: 0,
            y: 32,
            width: 1920,
            height: 1048,
        };
        let icon = ScreenRect {
            x: 1000,
            y: 4,
            width: 24,
            height: 24,
        };
        let (_, y) = panel_position(Some(icon), work, PANEL, 8);
        assert_eq!(y, 32 + 8, "just under the bar, inside the work area");
    }

    #[test]
    fn the_panel_never_leaves_the_work_area() {
        // The icon at the far right edge (the usual place on Windows).
        let icon = ScreenRect {
            x: 1890,
            y: 1040,
            width: 24,
            height: 24,
        };
        let (x, y) = panel_position(Some(icon), WORK, PANEL, 8);
        assert_eq!(x, 1920 - 380 - 8);
        assert_eq!(y, 1032 - 480 - 8);

        // A second monitor to the left has negative coordinates.
        let left = ScreenRect {
            x: -1920,
            y: 0,
            width: 1920,
            height: 1040,
        };
        let icon = ScreenRect {
            x: -1915,
            y: 1045,
            width: 24,
            height: 24,
        };
        let (x, _) = panel_position(Some(icon), left, PANEL, 8);
        assert_eq!(x, -1920 + 8);
    }

    #[test]
    fn without_an_icon_position_the_panel_opens_bottom_right() {
        assert_eq!(
            panel_position(None, WORK, PANEL, 8),
            (1920 - 380 - 8, 1032 - 480 - 8)
        );
    }

    #[test]
    fn a_work_area_smaller_than_the_panel_keeps_the_top_left_visible() {
        let tiny = ScreenRect {
            x: 10,
            y: 20,
            width: 300,
            height: 200,
        };
        assert_eq!(panel_position(None, tiny, PANEL, 8), (18, 28));
    }

    #[test]
    fn a_click_shows_a_hidden_panel_and_hides_a_visible_one() {
        assert_eq!(panel_toggle(false, None), PanelToggle::Show);
        assert_eq!(panel_toggle(true, None), PanelToggle::Hide);
        assert_eq!(panel_toggle(true, Some(10)), PanelToggle::Hide);
    }

    #[test]
    fn the_click_that_blurred_the_panel_does_not_reopen_it() {
        assert_eq!(panel_toggle(false, Some(0)), PanelToggle::Nothing);
        assert_eq!(
            panel_toggle(false, Some(BLUR_REOPEN_GUARD_MS - 1)),
            PanelToggle::Nothing
        );
        // A later click is a new intent.
        assert_eq!(
            panel_toggle(false, Some(BLUR_REOPEN_GUARD_MS)),
            PanelToggle::Show
        );
        // A clock that went backwards must not lock the panel shut.
        assert_eq!(panel_toggle(false, Some(-5)), PanelToggle::Show);
    }
}
