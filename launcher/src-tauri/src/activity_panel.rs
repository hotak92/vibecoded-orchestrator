// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The launcher side of the activity registry
//! (`vct_launcher_core::activity`): the bridge that turns registry changes
//! into the `activity://changed` event and the tray state, the Tauri
//! commands the GUI reads it with, and the small panel window a left click
//! on the tray icon opens.
//!
//! This file only ACTS. Every decision — which dot, which tooltip, where
//! the panel goes — is a pure function in
//! `vct_launcher_core::activity::tray_view`, and when the panel shows and
//! hides is the state machine in `vct_launcher_core::activity::panel_state`;
//! both are unit-tested there (this crate's test binary does not run on
//! Windows).
//!
//! One consumer task owns every tray update: the registry's emitter and
//! [`refresh`] only hand the latest snapshot to a `watch` channel, so a
//! caller deep in the installer never waits on the main thread and two
//! updates can never be applied out of order.

use std::sync::{Mutex, OnceLock};
use std::time::Duration;

use tauri::{AppHandle, Emitter, Manager, Runtime, WebviewUrl, WebviewWindow};
use tokio::sync::watch;
use vct_launcher_core::activity::panel_state::{PanelAction, PanelState, READY_TIMEOUT_MS};
use vct_launcher_core::activity::tray_view::{panel_position, ScreenRect};
use vct_launcher_core::activity::{self, ActivitySnapshot};

/// The ONE registry → GUI event: the full snapshot, at most 4 per second.
/// Must match `ACTIVITY_EVENT` in `launcher/src/lib/stores/activity.ts`
/// (locked by `activity_event_name_matches_the_gui_listener`).
pub(crate) const ACTIVITY_EVENT: &str = "activity://changed";

/// Label of the panel window. `capabilities/activity.json` grants it the
/// event permissions it needs; the window-state plugin is told to leave it
/// alone (`lib.rs`), because its place is computed at every opening.
pub(crate) const PANEL_LABEL: &str = "activity";

/// The SvelteKit route the panel shows (`launcher/src/routes/activity`).
const PANEL_ROUTE: &str = "activity";

/// Panel size in logical pixels (the mockup's 372 px card plus its border).
const PANEL_WIDTH: f64 = 380.0;
const PANEL_HEIGHT: f64 = 480.0;
/// Gap between the panel and the tray icon / the work-area edges (logical).
const PANEL_MARGIN: f64 = 8.0;

/// What the window shows before its page has drawn: the page's own
/// background (`--color-bg3` in `launcher/src/app.css`, locked by
/// `the_panel_background_matches_the_page`), never the webview's white.
const PANEL_BACKGROUND: tauri::utils::config::Color = tauri::utils::config::Color(13, 23, 53, 255);

/// How long after the launcher starts the panel window is created (hidden)
/// on Windows, so the first click finds its page loaded.
const PREWARM_DELAY: Duration = Duration::from_secs(4);

/// When the panel shows and hides (see `panel_state`).
static PANEL: Mutex<PanelState> = Mutex::new(PanelState::new());

fn with_panel<T>(f: impl FnOnce(&mut PanelState) -> T) -> T {
    f(&mut PANEL
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner()))
}

/// Where the tray icon was when it last reported an event. Kept so the
/// tray MENU item can open the panel at the icon too (a menu event carries
/// no position).
static LAST_TRAY_RECT: Mutex<Option<ScreenRect>> = Mutex::new(None);

/// The sending half of the snapshot channel (set once by [`init`]).
static SNAPSHOTS: OnceLock<watch::Sender<ActivitySnapshot>> = OnceLock::new();

fn now_ms() -> i64 {
    chrono::Utc::now().timestamp_millis()
}

/// Connects the process activity registry to this app: from here on every
/// change reaches the GUI as [`ACTIVITY_EVENT`] and the tray as its dot,
/// tooltip and menu label. Call once, after the tray is built.
pub(crate) fn init<R: Runtime>(app: &AppHandle<R>) {
    let (tx, rx) = watch::channel(ActivitySnapshot::empty());
    if SNAPSHOTS.set(tx).is_err() {
        tracing::warn!("[vct] activity: init called twice; keeping the first bridge");
        return;
    }
    tauri::async_runtime::spawn(deliver_snapshots(app.clone(), rx));
    // Installing the emitter delivers the current state at once, so work
    // that started before the tray existed shows up immediately.
    activity::set_emitter(|snapshot| {
        if let Some(tx) = SNAPSHOTS.get() {
            tx.send_replace(snapshot.clone());
        }
    });
    // Windows only: there the left click on the tray icon opens the panel,
    // and a click should find it ready. Elsewhere the window is created the
    // first time the menu item asks for it.
    if cfg!(windows) {
        let app = app.clone();
        std::thread::spawn(move || {
            std::thread::sleep(PREWARM_DELAY);
            if let Err(e) = panel_window(&app) {
                // Not fatal: the first click creates it (or reports why not).
                tracing::warn!("[vct] activity: panel not created ahead of use: {}", e);
            }
        });
    }
}

/// Re-applies the current state to the tray. For changes that do not come
/// from the registry (the update-available signal changes the dot).
pub(crate) fn refresh() {
    if let Some(tx) = SNAPSHOTS.get() {
        tx.send_replace(activity::snapshot());
    }
}

/// The one consumer: every snapshot goes to the GUI and to the tray, in
/// the order it was produced.
async fn deliver_snapshots<R: Runtime>(
    app: AppHandle<R>,
    mut rx: watch::Receiver<ActivitySnapshot>,
) {
    loop {
        let snapshot = rx.borrow_and_update().clone();
        if let Err(e) = app.emit(ACTIVITY_EVENT, &snapshot) {
            tracing::warn!("[vct] activity: emit {} failed: {}", ACTIVITY_EVENT, e);
        }
        crate::tray::apply_activity(&app, &snapshot);
        if rx.changed().await.is_err() {
            return;
        }
    }
}

// ---------------------------------------------------------------------------
// Commands
// ---------------------------------------------------------------------------

/// The current activity state. The GUI calls it once when a view mounts
/// (and when the panel regains focus) and follows [`ACTIVITY_EVENT`] after.
#[tauri::command]
pub async fn activity_snapshot() -> ActivitySnapshot {
    activity::snapshot()
}

/// "Open Launcher" / "Details" in the panel: bring the main window forward
/// and put the panel away.
#[tauri::command]
pub async fn activity_open_launcher(app: AppHandle) -> Result<(), String> {
    crate::tray::show_main_window(&app);
    hide_panel(&app);
    Ok(())
}

/// The event the main window gets when a row of the panel is clicked. Must
/// match `ACTIVITY_OPEN_EVENT` in `launcher/src/lib/activity/minimized-runs.ts`.
pub(crate) const ACTIVITY_OPEN_EVENT: &str = "vct-activity-open";

/// Payload of [`ACTIVITY_OPEN_EVENT`]: the activity whose dialog to show.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub(crate) struct OpenItem {
    pub id: String,
}

/// Longest activity id the panel may ask for (ids are
/// `<kind>:<project id>[:<what>]`).
const OPEN_ITEM_ID_MAX_CHARS: usize = 200;

/// What a click on the row of activity `id` sends to the main window, or
/// `None` for an id that cannot be one (empty, oversized, with a control
/// character). Whether that activity HAS a dialog is the GUI's decision
/// (`reopenableRun`); an id without one opens the launcher and nothing
/// else. Pure.
pub(crate) fn open_item_payload(id: &str) -> Option<OpenItem> {
    let id = id.trim();
    let valid = !id.is_empty()
        && id.chars().count() <= OPEN_ITEM_ID_MAX_CHARS
        && !id.chars().any(char::is_control);
    valid.then(|| OpenItem { id: id.to_string() })
}

/// "Show" / "Details" on a row whose operation has a dialog that can be put
/// away (Update all, Re-analyze): bring the main window forward, put the
/// panel away, and tell the main window which activity's dialog to show.
#[tauri::command]
pub async fn activity_open_item(app: AppHandle, id: String) -> Result<(), String> {
    let payload = open_item_payload(&id).ok_or_else(|| "not an activity id".to_string())?;
    crate::tray::show_main_window(&app);
    hide_panel(&app);
    app.emit_to("main", ACTIVITY_OPEN_EVENT, &payload)
        .map_err(|e| format!("emit {ACTIVITY_OPEN_EVENT}: {e}"))
}

/// Esc in the panel.
#[tauri::command]
pub async fn activity_panel_hide(app: AppHandle) -> Result<(), String> {
    hide_panel(&app);
    Ok(())
}

/// The panel's page has mounted: from here on the window can be shown
/// without a blank frame, and a show that was waiting for it happens now.
/// Only the panel window's own report counts.
#[tauri::command]
pub async fn activity_panel_ready(window: tauri::Window) -> Result<(), String> {
    if window.label() != PANEL_LABEL {
        return Err("only the activity panel reports itself ready".to_string());
    }
    let app = window.app_handle();
    let action = with_panel(|panel| panel.page_ready(now_ms()));
    act(app, action);
    Ok(())
}

// ---------------------------------------------------------------------------
// The panel window
// ---------------------------------------------------------------------------

fn to_screen_rect(rect: &tauri::Rect) -> ScreenRect {
    // The tray reports physical pixels on Windows and macOS; a logical
    // value (no platform sends one today) is read at scale 1.
    let position = rect.position.to_physical::<i32>(1.0);
    let size = rect.size.to_physical::<u32>(1.0);
    ScreenRect {
        x: position.x,
        y: position.y,
        width: size.width as i32,
        height: size.height as i32,
    }
}

/// Remembers where the tray icon is (called for every tray icon event).
pub(crate) fn note_tray_rect(rect: &tauri::Rect) {
    let rect = to_screen_rect(rect);
    // A zero-sized rectangle is "unknown", not a position.
    if rect.width <= 0 || rect.height <= 0 {
        return;
    }
    *LAST_TRAY_RECT
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(rect);
}

fn known_tray_rect<R: Runtime>(app: &AppHandle<R>) -> Option<ScreenRect> {
    let remembered = *LAST_TRAY_RECT
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    remembered.or_else(|| {
        let tray = app.tray_by_id(crate::tray::TRAY_ID)?;
        let rect = tray.rect().ok().flatten()?;
        let rect = to_screen_rect(&rect);
        (rect.width > 0 && rect.height > 0).then_some(rect)
    })
}

/// The panel window, created on first use. It copies the main window's
/// webview settings (data directory, browser arguments): on Windows two
/// webviews that share a data directory must be created with the same
/// options, or the second one fails to start.
fn panel_window<R: Runtime>(app: &AppHandle<R>) -> Result<WebviewWindow<R>, String> {
    if let Some(window) = app.get_webview_window(PANEL_LABEL) {
        return Ok(window);
    }
    let windows = &app.config().app.windows;
    let mut config = windows
        .iter()
        .find(|w| w.label == "main")
        .or_else(|| windows.first())
        .cloned()
        .ok_or_else(|| "no window is configured to copy the webview settings from".to_string())?;
    config.label = PANEL_LABEL.to_string();
    config.url = WebviewUrl::App(PANEL_ROUTE.into());
    config.title = "VibeCoded Tools - Activity".to_string();
    config.create = true;
    config.width = PANEL_WIDTH;
    config.height = PANEL_HEIGHT;
    config.min_width = None;
    config.min_height = None;
    config.max_width = None;
    config.max_height = None;
    config.x = None;
    config.y = None;
    config.center = false;
    config.maximized = false;
    config.fullscreen = false;
    config.resizable = false;
    config.maximizable = false;
    config.minimizable = false;
    config.decorations = false;
    config.always_on_top = true;
    config.skip_taskbar = true;
    // Shown only once its page has loaded and it has been moved to its
    // place; it takes the focus then (`show_panel`), not at creation, when
    // it would take it from the window the user is working in.
    config.visible = false;
    config.focus = false;
    config.background_color = Some(PANEL_BACKGROUND);
    tauri::WebviewWindowBuilder::from_config(app, &config)
        .and_then(|builder| builder.build())
        .map_err(|e| format!("create the activity panel window: {e}"))
}

/// Moves the panel next to the tray icon, inside the work area of the
/// monitor the icon is on.
fn place_panel<R: Runtime>(
    app: &AppHandle<R>,
    window: &WebviewWindow<R>,
    tray_rect: Option<ScreenRect>,
) {
    let monitor = tray_rect
        .and_then(|icon| {
            let x = f64::from(icon.x + icon.width / 2);
            let y = f64::from(icon.y + icon.height / 2);
            app.monitor_from_point(x, y).ok().flatten()
        })
        .or_else(|| app.primary_monitor().ok().flatten());
    let Some(monitor) = monitor else {
        // No monitor information: the window opens where the OS puts it.
        tracing::warn!("[vct] activity: no monitor found to place the panel on");
        return;
    };
    let scale = monitor.scale_factor();
    let area = monitor.work_area();
    let work_area = ScreenRect {
        x: area.position.x,
        y: area.position.y,
        width: area.size.width as i32,
        height: area.size.height as i32,
    };
    let panel = (
        (PANEL_WIDTH * scale).round() as i32,
        (PANEL_HEIGHT * scale).round() as i32,
    );
    let margin = (PANEL_MARGIN * scale).round() as i32;
    let (x, y) = panel_position(tray_rect, work_area, panel, margin);
    if let Err(e) = window.set_position(tauri::PhysicalPosition::new(x, y)) {
        tracing::warn!("[vct] activity: could not place the panel: {}", e);
    }
}

fn show_panel<R: Runtime>(app: &AppHandle<R>) {
    let window = match panel_window(app) {
        Ok(window) => window,
        Err(e) => {
            // The panel is a view of the launcher: with no panel the user
            // still gets the launcher itself, and the reason is logged.
            tracing::error!("[vct] activity: {}", e);
            crate::tray::show_main_window(app);
            return;
        }
    };
    place_panel(app, &window, known_tray_rect(app));
    let _ = window.show();
    let _ = window.set_focus();
    // Opening the panel is "seeing" the failures: the red dot goes.
    activity::global().mark_seen();
}

fn hide_panel<R: Runtime>(app: &AppHandle<R>) {
    if let Some(window) = app.get_webview_window(PANEL_LABEL) {
        let _ = window.hide();
    }
}

fn panel_is_visible<R: Runtime>(app: &AppHandle<R>) -> bool {
    app.get_webview_window(PANEL_LABEL)
        .and_then(|w| w.is_visible().ok())
        .unwrap_or(false)
}

/// Runs `then` on its own thread after `delay_ms`.
fn after<R: Runtime>(
    app: &AppHandle<R>,
    delay_ms: i64,
    then: impl FnOnce(&AppHandle<R>) + Send + 'static,
) {
    let app = app.clone();
    let delay = Duration::from_millis(u64::try_from(delay_ms).unwrap_or(0));
    std::thread::spawn(move || {
        std::thread::sleep(delay);
        then(&app);
    });
}

/// Does what the panel state machine decided. Safe on any thread: the two
/// legs that can create the window run off the calling one (tray and menu
/// events arrive on the main thread, and creating a webview window from
/// there deadlocks on Windows).
fn act<R: Runtime>(app: &AppHandle<R>, action: PanelAction) {
    match action {
        PanelAction::Nothing => {}
        PanelAction::Hide => hide_panel(app),
        PanelAction::Show => {
            let app = app.clone();
            tauri::async_runtime::spawn_blocking(move || show_panel(&app));
        }
        PanelAction::ShowWhenReady => {
            let creator = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                if let Err(e) = panel_window(&creator) {
                    // No window, so no page will ever report: stop waiting.
                    // `show_panel` then fails the same way and falls back
                    // to the launcher window.
                    tracing::error!("[vct] activity: {}", e);
                    let action = with_panel(|panel| panel.ready_timeout(now_ms()));
                    act(&creator, action);
                }
            });
            after(app, READY_TIMEOUT_MS, |app| {
                let action = with_panel(|panel| panel.ready_timeout(now_ms()));
                if action == PanelAction::Show {
                    tracing::warn!(
                        "[vct] activity: the panel page did not report itself loaded in {} ms; showing it as it is",
                        READY_TIMEOUT_MS
                    );
                }
                act(app, action);
            });
        }
        PanelAction::RecheckFocusIn(delay_ms) => after(app, delay_ms, |app| {
            let visible = panel_is_visible(app);
            let action = with_panel(|panel| panel.focus_recheck(now_ms(), visible));
            act(app, action);
        }),
    }
}

/// Left click on the tray icon: open the panel, or close it if it is open
/// (or was just closed by this very click). The second click of a double
/// click leaves it open — see `PanelState::tray_click`.
pub(crate) fn toggle_from_tray_click<R: Runtime>(app: &AppHandle<R>) {
    let visible = panel_is_visible(app);
    let action = with_panel(|panel| panel.tray_click(now_ms(), visible));
    act(app, action);
}

/// The tray menu's "Activity" item: always opens the panel.
pub(crate) fn open_from_menu<R: Runtime>(app: &AppHandle<R>) {
    let action = with_panel(|panel| panel.menu_open(now_ms()));
    act(app, action);
}

/// Window events of the panel: it closes itself when it loses focus (a
/// click anywhere else), and its close button equivalent (Alt+F4) hides it
/// instead of destroying it, so the next opening is instant.
pub(crate) fn on_window_event<R: Runtime>(window: &tauri::Window<R>, event: &tauri::WindowEvent) {
    match event {
        tauri::WindowEvent::Focused(true) => with_panel(PanelState::focus_gained),
        tauri::WindowEvent::Focused(false) => {
            let visible = window.is_visible().unwrap_or(false);
            let action = with_panel(|panel| panel.blurred(now_ms(), visible));
            act(window.app_handle(), action);
        }
        tauri::WindowEvent::CloseRequested { api, .. } => {
            api.prevent_close();
            let _ = window.hide();
        }
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn minimized_runs_ts() -> String {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("src")
            .join("lib")
            .join("activity")
            .join("minimized-runs.ts");
        std::fs::read_to_string(&path).expect("read activity/minimized-runs.ts")
    }

    /// C-mirror lock: the open event, and the kinds and ids of the two
    /// operations whose dialog the panel can show again.
    #[test]
    fn the_open_event_and_the_reopenable_kinds_match_the_gui() {
        use crate::commands::codegraph_build_progress::WalkEntry;
        use vct_launcher_core::activity::update_all;
        let ts = minimized_runs_ts();
        for needle in [
            format!("export const ACTIVITY_OPEN_EVENT = '{ACTIVITY_OPEN_EVENT}';"),
            format!(
                "export const KIND_UPDATE_ALL = '{}';",
                update_all::ACTIVITY_KIND
            ),
            format!(
                "export const KIND_REANALYZE = '{}';",
                WalkEntry::Reanalyze.kind()
            ),
        ] {
            assert!(
                ts.contains(&needle),
                "minimized-runs.ts must declare {needle}"
            );
        }
        // `reanalyzeActivityId` builds `${KIND_REANALYZE}:${projectId}`.
        assert_eq!(
            WalkEntry::Reanalyze.activity_id("p-1"),
            format!("{}:p-1", WalkEntry::Reanalyze.kind())
        );
        assert!(ts.contains("return `${KIND_REANALYZE}:${projectId}`;"));
    }

    #[test]
    fn a_row_click_carries_its_activity_id_to_the_main_window() {
        assert_eq!(
            open_item_payload(" update_all "),
            Some(OpenItem {
                id: "update_all".to_string()
            })
        );
        assert_eq!(
            open_item_payload("code_graph_reanalyze:p-1")
                .map(|p| p.id)
                .as_deref(),
            Some("code_graph_reanalyze:p-1")
        );
    }

    /// Leave-alone legs: nothing is sent for an id that cannot be one.
    #[test]
    fn an_impossible_activity_id_opens_nothing() {
        assert_eq!(open_item_payload(""), None);
        assert_eq!(open_item_payload("   "), None);
        assert_eq!(open_item_payload("a\nb"), None);
        assert_eq!(
            open_item_payload(&"x".repeat(OPEN_ITEM_ID_MAX_CHARS + 1)),
            None
        );
        assert!(open_item_payload(&"x".repeat(OPEN_ITEM_ID_MAX_CHARS)).is_some());
    }

    /// C-mirror lock: the event name is declared once per language.
    #[test]
    fn activity_event_name_matches_the_gui_listener() {
        let store_ts = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("src")
            .join("lib")
            .join("stores")
            .join("activity.ts");
        let text = std::fs::read_to_string(&store_ts).expect("read stores/activity.ts");
        let needle = format!("export const ACTIVITY_EVENT = '{}';", ACTIVITY_EVENT);
        assert!(text.contains(&needle), "activity.ts must declare {needle}");
    }

    /// The panel window may listen to events and nothing else: its
    /// capability file names exactly this label.
    #[test]
    fn the_panel_window_has_its_own_capability() {
        let capability = include_str!("../capabilities/activity.json");
        let json: serde_json::Value = serde_json::from_str(capability).expect("valid JSON");
        assert_eq!(json["windows"], serde_json::json!([PANEL_LABEL]));
        let main = include_str!("../capabilities/default.json");
        let main: serde_json::Value = serde_json::from_str(main).expect("valid JSON");
        assert_eq!(
            main["windows"],
            serde_json::json!(["main"]),
            "the main window's permissions are not widened to the panel"
        );
    }

    /// The panel's place is computed at every opening, so the window-state
    /// plugin must not save or restore it.
    #[test]
    fn the_window_state_plugin_leaves_the_panel_alone() {
        let lib_rs = include_str!("lib.rs");
        assert!(
            lib_rs.contains(".with_denylist(&[activity_panel::PANEL_LABEL])"),
            "lib.rs must exclude the activity panel from tauri-plugin-window-state"
        );
    }

    /// The window's colour before the page draws is the page's own
    /// background token, so the two cannot drift apart.
    #[test]
    fn the_panel_background_matches_the_page() {
        let css = include_str!("../../src/app.css");
        let hex = format!(
            "--color-bg3: #{:02X}{:02X}{:02X};",
            PANEL_BACKGROUND.0, PANEL_BACKGROUND.1, PANEL_BACKGROUND.2
        );
        assert!(css.contains(&hex), "app.css must declare {hex}");
        assert_eq!(PANEL_BACKGROUND.3, 255, "opaque");
        let page = include_str!("../../src/routes/activity/+page.svelte");
        assert!(page.contains("background: var(--color-bg3);"));
    }

    /// The show waits for the page's report, so the page must send it and
    /// the command must be registered.
    #[test]
    fn the_panel_page_reports_itself_ready() {
        let page = include_str!("../../src/routes/activity/+page.svelte");
        assert!(page.contains("invoke('activity_panel_ready')"));
        let lib_rs = include_str!("lib.rs");
        assert!(lib_rs.contains("activity_panel::activity_panel_ready,"));
    }

    #[test]
    fn a_zero_sized_tray_rect_is_not_remembered() {
        *LAST_TRAY_RECT.lock().unwrap() = None;
        note_tray_rect(&tauri::Rect {
            position: tauri::PhysicalPosition::new(10, 20).into(),
            size: tauri::PhysicalSize::new(0u32, 0u32).into(),
        });
        assert_eq!(*LAST_TRAY_RECT.lock().unwrap(), None);
        note_tray_rect(&tauri::Rect {
            position: tauri::PhysicalPosition::new(10, 20).into(),
            size: tauri::PhysicalSize::new(24u32, 24u32).into(),
        });
        assert_eq!(
            *LAST_TRAY_RECT.lock().unwrap(),
            Some(ScreenRect {
                x: 10,
                y: 20,
                width: 24,
                height: 24
            })
        );
    }
}
