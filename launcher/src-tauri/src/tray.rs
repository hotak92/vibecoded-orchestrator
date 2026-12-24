//! System tray: icon, tooltip and menu (v1.1).
//!
//! The icon itself reports what the launcher is doing: a small dot at its
//! bottom-right (blue = work running or queued, red = a failure not looked
//! at yet, amber = an update is waiting) and a one-line tooltip, both fed
//! by the activity registry (`vct_launcher_core::activity`, applied by
//! [`apply_activity`]). A LEFT click opens the activity panel
//! (`crate::activity_panel`); a right click opens the menu.
//!
//! Menu:
//!   - Open Launcher
//!   - Activity (N running, M queued)  (opens the activity panel; live)
//!   - Services: <live status>  (label, non-clickable; see [`REFRESH_INTERVAL`])
//!   - Recent projects (sub-menu, top 5)
//!   - Check for updates
//!   - About
//!   - Quit
//!
//! v0.2.100 (WP-08, L2-F05 / L3-F04): "Check for updates", "About" and the
//! recent-project items reach the GUI through ONE Tauri event,
//! [`TRAY_ACTION_EVENT`] (`{kind, project_id}`), handled by one listener in
//! the root layout (`launcher/src/lib/stores/ui.ts::routeTrayAction`). They
//! used to `eval` JavaScript that dispatched DOM events nothing listened for
//! and set `location.hash` under a path router — the items only focused the
//! window. No JavaScript is built from strings here any more (the project id
//! used to be interpolated unescaped into eval'd source).
//!
//! The services label is updated in place via [`MenuItem::set_text`]. Tauri
//! routes the call through the OS-specific menu backend (muda), so on macOS
//! the underlying `NSMenu` reapplies the item text on the main thread and on
//! Linux/Windows the text is patched directly. No full menu rebuild is
//! required; the same code path works on all three platforms as of
//! tauri 2.10.

use std::sync::Mutex;
use std::time::Duration;

use tauri::{
    image::Image,
    menu::{Menu, MenuItem, PredefinedMenuItem, Submenu},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    AppHandle, Emitter, Listener, Manager, Runtime,
};

/// The image the tray shows. `TrayIconBuilder` has no fallback of its own:
/// without `.icon(..)` the Windows tray shows its slot over an EMPTY square.
/// The bundled default window icon is the normal source (icon.ico on Windows,
/// the first bundled PNG on Linux/macOS, both from `bundle.icon` in
/// tauri.conf.json); a build where it is absent still gets the launcher's
/// 32x32 PNG, decoded at compile time, so the tray is never blank on any OS.
fn tray_icon_image(default_window_icon: Option<&Image<'_>>) -> Image<'static> {
    match default_window_icon {
        Some(icon) => icon.clone().to_owned(),
        None => {
            tracing::warn!(
                "[vct] tray: no default window icon is bundled; using the embedded 32x32 launcher icon"
            );
            tauri::include_image!("icons/32x32.png")
        }
    }
}

use crate::commands::self_update::{self, UpdateStatus};
use crate::db::Db;
use vct_launcher_core::activity::tray_view::{
    activity_menu_label, draw_dot, tray_dot, tray_tooltip, TrayDot, IDLE_TOOLTIP,
};
use vct_launcher_core::activity::ActivitySnapshot;
use vct_launcher_core::db::service_endpoints::ServiceEndpointRow;
use vct_launcher_core::services::service_endpoints::{machine_rows, CoreService};

/// Per-probe timeout for the tray refresh loop. The wizard probes use 2s
/// because they only fire once during onboarding; the tray fires again and
/// again and must not stall on a slow service.
const PROBE_TIMEOUT: Duration = Duration::from_millis(500);

/// Tray refresh cadence. The labels are seen only while the menu is open.
/// Windows and macOS say when the pointer reaches the icon, and that refreshes
/// them at once ([`TrayRefresh`]), so between two openings a slow tick is
/// enough. Linux (appindicator) reports no icon event at all: the only way to
/// have a fresh label there is to keep it fresh, so it keeps the short tick.
const REFRESH_INTERVAL: Duration = if cfg!(target_os = "linux") {
    Duration::from_secs(5)
} else {
    Duration::from_secs(30)
};

/// Pointer events come in bursts (enter, button down, button up): a refresh
/// this recent answers the whole burst.
const REFRESH_MIN_GAP: Duration = Duration::from_secs(1);

/// "Refresh the labels now", from the tray icon's events to the refresh loop.
/// Requests made while a refresh runs collapse into one.
#[derive(Clone, Default)]
struct TrayRefresh(std::sync::Arc<tokio::sync::Notify>);

impl TrayRefresh {
    fn now(&self) {
        self.0.notify_one();
    }

    /// Wait for the next tick or request; a request within
    /// [`REFRESH_MIN_GAP`] of the `last` refresh is already answered.
    async fn next(&self, ticker: &mut tokio::time::Interval, last: tokio::time::Instant) {
        loop {
            tokio::select! {
                _ = ticker.tick() => return,
                _ = self.0.notified() => {
                    if last.elapsed() >= REFRESH_MIN_GAP {
                        return;
                    }
                }
            }
        }
    }
}

/// Does this icon event mean the menu may be about to open? The pointer
/// arriving on the icon comes first; the press covers a touch screen.
fn announces_menu(event: &TrayIconEvent) -> bool {
    matches!(
        event,
        TrayIconEvent::Enter { .. }
            | TrayIconEvent::Click {
                button_state: MouseButtonState::Down,
                ..
            }
    )
}

// ---------------------------------------------------------------------------
// v0.2.100 (WP-08) — tray menu → GUI action event
// ---------------------------------------------------------------------------

/// The ONE tray → GUI event name. Must match `TRAY_ACTION_EVENT` in
/// `launcher/src/lib/stores/ui.ts` (locked by
/// `tray_action_event_name_matches_the_gui_listener`).
pub(crate) const TRAY_ACTION_EVENT: &str = "vct-tray-action";

/// Payload of [`TRAY_ACTION_EVENT`]. `kind` is one of `check_updates`,
/// `about`, `open_project`; `project_id` is set only for `open_project`.
/// Mirrors `TrayAction` in `launcher/src/lib/stores/ui.ts`.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub(crate) struct TrayActionPayload {
    pub kind: &'static str,
    pub project_id: Option<String>,
}

/// Which GUI action a tray menu item id asks for. `None` for the items the
/// tray handles itself (open / quit / hub stop) and for anything unknown.
pub(crate) fn tray_action_for_menu_id(id: &str) -> Option<TrayActionPayload> {
    match id {
        "check_updates" => Some(TrayActionPayload {
            kind: "check_updates",
            project_id: None,
        }),
        "about" => Some(TrayActionPayload {
            kind: "about",
            project_id: None,
        }),
        other => {
            let project_id = other.strip_prefix("project_")?;
            if project_id.is_empty() {
                return None;
            }
            Some(TrayActionPayload {
                kind: "open_project",
                project_id: Some(project_id.to_string()),
            })
        }
    }
}

/// Id of the tray icon (the handle is looked up by it to change the icon
/// and the tooltip after setup).
pub(crate) const TRAY_ID: &str = "vct-tray";

/// Bring the main window forward: shown, un-minimized, focused.
///
/// v0.2.91 WP-F2: the minimize→tray path hides an ALREADY-minimized
/// window; it calls `unminimize()` right after `hide()` so a restore lands
/// un-minimized. `unminimize()` is kept here too as insurance for any path
/// that hid the window while minimized without that pairing.
pub(crate) fn show_main_window<R: Runtime>(app: &AppHandle<R>) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.show();
        let _ = w.unminimize();
        let _ = w.set_focus();
    }
}

/// Bring the main window forward and hand the action to the GUI.
fn show_main_and_emit<R: Runtime>(app: &AppHandle<R>, action: &TrayActionPayload) {
    show_main_window(app);
    if let Err(e) = app.emit(TRAY_ACTION_EVENT, action) {
        tracing::warn!("[vct] tray: emit {} failed: {}", TRAY_ACTION_EVENT, e);
    }
}

// ---------------------------------------------------------------------------
// Tray click policy (v0.2.91 WP-F1; the left click now opens the activity panel)
// ---------------------------------------------------------------------------

/// Whether the tray MENU opens on a left click.
///
/// `false`: the left click belongs to the ICON (it opens the activity
/// panel), the right click opens the menu — the Windows convention.
/// Pre-v0.2.91 this was `true` AND the icon-event handler acted on
/// `TrayIconEvent::Click { .. }` — a pattern that matches EVERY button and
/// BOTH button states, so a single left click both opened the menu and
/// fired the icon action twice.
///
/// The same constant feeds the builder flag and [`tray_click_action`], so the
/// two can never drift apart.
pub(crate) const TRAY_MENU_ON_LEFT_CLICK: bool = false;

/// Ids of the menu items the tray acts on itself. The menu is built with
/// these constants and [`menu_action`] decides from them, so an item and
/// its action cannot drift apart.
const MENU_ID_OPEN: &str = "open";
const MENU_ID_ACTIVITY: &str = "activity";
const MENU_ID_QUIT: &str = "quit";
const MENU_ID_HUB_STOP: &str = "hub_stop";

/// What a click on a tray menu item does.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum MenuAction<'a> {
    /// Show the launcher's main window.
    OpenLauncher,
    /// Open the activity panel — on Linux, where the tray icon reports no
    /// clicks, the only way to it.
    OpenActivityPanel,
    Quit,
    StopHub,
    /// Any other id: forwarded to the GUI when [`tray_action_for_menu_id`]
    /// knows it, otherwise nothing.
    Other(&'a str),
}

/// The action of the menu item `id`. Pure.
fn menu_action(id: &str) -> MenuAction<'_> {
    match id {
        MENU_ID_OPEN => MenuAction::OpenLauncher,
        MENU_ID_ACTIVITY => MenuAction::OpenActivityPanel,
        MENU_ID_QUIT => MenuAction::Quit,
        MENU_ID_HUB_STOP => MenuAction::StopHub,
        other => MenuAction::Other(other),
    }
}

/// What a tray ICON event should do. Deliberately tiny — the menu path
/// ("Open Launcher" and "Activity" items) is unaffected and stays the
/// load-bearing route on Linux, where appindicator emits no icon events at
/// all.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum TrayClickAction {
    /// Open the activity panel, or close it if it is open
    /// (`activity_panel::toggle_from_tray_click`).
    ///
    /// Owner decision 2026-12-22 (mockup option B): a left click answers
    /// "what is VCO doing?" in one step. Before, it restored the main
    /// window (v0.2.91 decision #1); the launcher is now one click
    /// further, on the panel's "Open Launcher" button and in the menu.
    ToggleActivityPanel,
    /// Do nothing — the OS/menu owns this click.
    None,
}

/// Pure decision for a tray icon click.
///
/// Takes the button + state rather than the `TrayIconEvent` itself because
/// `TrayIconEvent` is `#[non_exhaustive]` upstream (tests in this crate cannot
/// construct its variants); the caller destructures and passes the two fields
/// that carry the decision.
///
/// Rules:
///   - `menu_on_left == true` → the left click belongs to the MENU; never
///     act from an icon event (that is the pre-v0.2.91 double-fire).
///   - Only `Left` + `Up` toggles the panel. `Down` is half of the same
///     physical click, so acting on it would open and close it at once.
///   - `Right` / `Middle` never act — right click is the menu.
fn tray_click_action(
    button: MouseButton,
    button_state: MouseButtonState,
    menu_on_left: bool,
) -> TrayClickAction {
    if menu_on_left {
        return TrayClickAction::None;
    }
    match (button, button_state) {
        (MouseButton::Left, MouseButtonState::Up) => TrayClickAction::ToggleActivityPanel,
        _ => TrayClickAction::None,
    }
}

// ---------------------------------------------------------------------------
// Activity → tray (dot on the icon, tooltip, "Activity" menu label)
// ---------------------------------------------------------------------------

/// The amber dot's source: an orchestrator update that is known to be
/// waiting. An UNKNOWN check is not "an update is waiting" (the menu's
/// "Couldn't check for updates" label already says what is wrong), so it
/// draws no dot.
///
/// To make another condition draw the amber dot, return its short text
/// from here (it is also the tooltip: "VCT: <text>").
fn update_attention(status: &UpdateStatus) -> Option<&'static str> {
    if status.remote_check.is_unknown() || !status.available || status.commit_count == 0 {
        return None;
    }
    Some("update available")
}

/// What the tray currently shows, so an unchanged value is not set again
/// (a snapshot arrives up to 4 times a second while work runs).
struct TrayShown {
    dot: TrayDot,
    tooltip: String,
    menu_label: String,
}

/// Everything [`apply_activity`] needs after setup.
struct TrayActivityState<R: Runtime> {
    /// The "Activity (…)" menu item.
    menu_item: MenuItem<R>,
    /// The tray image without a dot: RGBA pixels, width, height.
    base_icon: (Vec<u8>, u32, u32),
    /// See [`update_attention`].
    attention: Mutex<Option<&'static str>>,
    shown: Mutex<TrayShown>,
}

fn lock_or_recover<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

/// Shows `snapshot` on the tray: the dot, the tooltip and the "Activity"
/// menu label. The decisions are `vct_launcher_core::activity::tray_view`'s;
/// this only sets what changed. Called by the one snapshot consumer in
/// `activity_panel` — never directly, so updates cannot interleave.
pub(crate) fn apply_activity<R: Runtime>(app: &AppHandle<R>, snapshot: &ActivitySnapshot) {
    let Some(state) = app.try_state::<TrayActivityState<R>>() else {
        return; // the tray failed to build; nothing to update
    };
    let attention = *lock_or_recover(&state.attention);
    let dot = tray_dot(snapshot, attention);
    let tooltip = tray_tooltip(snapshot, attention);
    let menu_label = activity_menu_label(snapshot);

    // Decide under the lock, act after releasing it: the setters below wait
    // for the main thread.
    let (set_dot, set_tooltip, set_label) = {
        let mut shown = lock_or_recover(&state.shown);
        let changed = (
            shown.dot != dot,
            shown.tooltip != tooltip,
            shown.menu_label != menu_label,
        );
        shown.dot = dot;
        shown.tooltip = tooltip.clone();
        shown.menu_label = menu_label.clone();
        changed
    };
    if set_label {
        let _ = state.menu_item.set_text(&menu_label);
    }
    if !set_dot && !set_tooltip {
        return;
    }
    let Some(tray) = app.tray_by_id(TRAY_ID) else {
        return;
    };
    if set_tooltip {
        let _ = tray.set_tooltip(Some(&tooltip));
    }
    if set_dot {
        let (rgba, width, height) = &state.base_icon;
        let pixels = match dot.rgb() {
            Some(fill) => draw_dot(rgba, *width, *height, fill),
            None => rgba.clone(),
        };
        if let Err(e) = tray.set_icon(Some(Image::new_owned(pixels, *width, *height))) {
            tracing::warn!("[vct] tray: could not update the icon: {}", e);
        }
    }
}

/// The one refresh loop of the tray's live labels: the services label, the hub
/// label and the "Stop background hub" item. One read of the service rows per
/// refresh and the same HTTP clients for the life of the loop.
///
/// A named async fn rather than an inline async block inside `setup` —
/// the blocking probes inside must run on the runtime, and the
/// no-bare-tokio-spawn-in-sync-fns source scan requires that context to
/// be explicit (v0.2.90).
async fn refresh_loop<R: Runtime>(
    app: AppHandle<R>,
    refresh: TrayRefresh,
    services_label: MenuItem<R>,
    hub_label: MenuItem<R>,
    hub_stop: MenuItem<R>,
) {
    let mut prober = ServiceProber::default();
    let mut ticker = tokio::time::interval(REFRESH_INTERVAL);
    // The first tick fires at once, so real state shows shortly after the
    // tray appears; a refresh that ran late is not made up for.
    ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    ticker.tick().await;
    loop {
        let started = tokio::time::Instant::now();
        // Side by side, so a slow service never holds the hub label back.
        let services = async {
            let rows = read_service_rows(&app).await;
            let snapshot = prober.probe(rows).await;
            let _ = services_label.set_text(format_label(&snapshot, prober.externally_managed()));
        };
        let hub = async {
            // Lockfile + `kill(pid, 0)`: no HTTP call.
            let s = tokio::task::spawn_blocking(crate::hub_status::probe)
                .await
                .unwrap_or(crate::hub_status::HubStatus::NotRunning);
            let _ = hub_label.set_text(crate::hub_status::label(s));
            let _ = hub_stop.set_enabled(matches!(s, crate::hub_status::HubStatus::Running { .. }));
        };
        tokio::join!(services, hub);
        refresh.next(&mut ticker, started).await;
    }
}

pub fn setup<R: Runtime>(app: &AppHandle<R>) -> tauri::Result<()> {
    let open_item = MenuItem::with_id(app, MENU_ID_OPEN, "Open Launcher", true, None::<&str>)?;
    // Opens the activity panel (the same one a left click on the icon
    // opens — and the only route to it on Linux, where the tray icon
    // reports no clicks). `apply_activity` keeps the counts in its label.
    let idle = ActivitySnapshot::empty();
    let activity_item = MenuItem::with_id(
        app,
        MENU_ID_ACTIVITY,
        activity_menu_label(&idle),
        true,
        None::<&str>,
    )?;
    // Initial text is a placeholder; the background task overwrites it at
    // once — the user sees real data shortly after the tray appears.
    let services_label = MenuItem::with_id(
        app,
        "services_status",
        "Checking services…",
        false, // disabled (label only — not clickable)
        None::<&str>,
    )?;

    // v0.2.21 Step 13: vct-hub status + Stop control. Mirrors the
    // services pill above — initial probe label is a placeholder
    // overwritten by the same background poller on first tick.
    let hub_label = MenuItem::with_id(app, "hub_status", "Hub: probing…", false, None::<&str>)?;
    // "Stop background hub" item is initially DISABLED. The hub-status
    // poller flips it enabled when the hub is detected running, and
    // back to disabled when not-running/stale. We don't render the
    // item conditionally because Tauri's tray-menu rebuild path is
    // heavier than a set_enabled flip; matches the pattern used by
    // `services_label`'s in-place updates.
    let hub_stop = MenuItem::with_id(
        app,
        MENU_ID_HUB_STOP,
        "Stop background hub",
        false, // disabled until poller detects running hub
        None::<&str>,
    )?;

    // Recent projects sub-menu (populated on each open via menu rebuild).
    let recent = recent_projects_submenu(app)?;

    // Initial label uses cached state from ~/.vct/launcher-update-state.json
    // so a known-pending update from a previous session shows up immediately
    // (before the first daily-check tick runs). The label flips to
    // "⚠ Update available (N commits behind)" via a Listener on the
    // `vct-launcher-update-available` event below.
    let cached = self_update::get_cached_update_status();
    let updates = MenuItem::with_id(
        app,
        "check_updates",
        &format_update_label(&cached),
        true,
        None::<&str>,
    )?;
    let about = MenuItem::with_id(app, "about", "About VibeCoded Tools", true, None::<&str>)?;
    let sep = PredefinedMenuItem::separator(app)?;
    let quit = MenuItem::with_id(app, MENU_ID_QUIT, "Quit", true, None::<&str>)?;

    let menu = Menu::with_items(
        app,
        &[
            &open_item,
            &activity_item,
            &services_label,
            &hub_label,
            &hub_stop,
            &recent,
            &sep,
            &updates,
            &about,
            &sep,
            &quit,
        ],
    )?;

    // Without an explicit icon the Windows tray shows its slot (and the
    // tooltip) over an EMPTY square: `TrayIconBuilder` does not fall back to
    // the window icon by itself. See `tray_icon_image`.
    let icon = tray_icon_image(app.default_window_icon());
    let attention = update_attention(&cached);
    app.manage(TrayActivityState::<R> {
        menu_item: activity_item.clone(),
        base_icon: (icon.rgba().to_vec(), icon.width(), icon.height()),
        attention: Mutex::new(attention),
        shown: Mutex::new(TrayShown {
            dot: TrayDot::None,
            tooltip: IDLE_TOOLTIP.to_string(),
            menu_label: activity_menu_label(&idle),
        }),
    });
    let refresh = TrayRefresh::default();
    let refresh_after_stop = refresh.clone();
    let refresh_on_icon = refresh.clone();
    let _tray = TrayIconBuilder::with_id(TRAY_ID)
        .icon(icon)
        .tooltip(IDLE_TOOLTIP)
        .menu(&menu)
        .show_menu_on_left_click(TRAY_MENU_ON_LEFT_CLICK)
        .on_menu_event(move |app, event| match menu_action(event.id.as_ref()) {
            MenuAction::OpenLauncher => show_main_window(app),
            MenuAction::OpenActivityPanel => crate::activity_panel::open_from_menu(app),
            MenuAction::Quit => crate::quit_dialog::confirm_and_quit(app),
            MenuAction::StopHub => {
                // v0.2.21 Step 13: ask the detached vct-hub to stop.
                // Spawn on a blocking task because `hub_status::stop()`
                // synchronously waits up to
                // `native_lifecycle_timing::HUB_STOP_TIMEOUT` (the hub's
                // graceful shutdown on every OS: an in-flight native local
                // model server action, then the final child stop). The
                // refresh asked for below flips the label back to "not
                // running" and disables this menu item.
                let app_handle = app.clone();
                let refresh = refresh_after_stop.clone();
                tauri::async_runtime::spawn_blocking(move || {
                    let outcome = crate::hub_status::stop();
                    refresh.now();
                    match outcome {
                        crate::hub_status::StopOutcome::Stopped
                        | crate::hub_status::StopOutcome::AlreadyStopped => {
                            // Best-effort UI nudge: emit an event so
                            // any open GUI page that watches hub
                            // status can refresh immediately rather
                            // than wait for its own next poll.
                            let _ = app_handle.emit("vct-hub-stopped", serde_json::json!({}));
                        }
                        crate::hub_status::StopOutcome::BinaryNotFound => {
                            tracing::error!(
                                "[vct] tray: cannot stop hub — vct-hub binary not found"
                            );
                        }
                        crate::hub_status::StopOutcome::Failed(msg) => {
                            tracing::error!("[vct] tray: hub stop failed: {}", msg);
                        }
                    }
                });
            }
            // v0.2.100 (WP-08): check_updates / about / project_<id> — one
            // event, one GUI listener (see TRAY_ACTION_EVENT).
            MenuAction::Other(id) => {
                if let Some(action) = tray_action_for_menu_id(id) {
                    show_main_and_emit(app, &action);
                }
            }
        })
        .on_tray_icon_event(move |tray, event| {
            if announces_menu(&event) {
                refresh_on_icon.now();
            }
            // v0.2.91 WP-F1: the closure only ACTS; the decision is the pure
            // `tray_click_action` above (unit-tested matrix). Every non-Click
            // event (Enter / Move / Leave / DoubleClick) is a no-op: the
            // Click{Left,Up} pairs inside a double click already toggle the
            // panel, so handling DoubleClick too would just re-fire.
            let action = match event {
                TrayIconEvent::Click {
                    button,
                    button_state,
                    rect,
                    ..
                } => {
                    // Where the icon is, so the panel opens next to it (the
                    // menu's "Activity" item reuses the last known place).
                    crate::activity_panel::note_tray_rect(&rect);
                    tray_click_action(button, button_state, TRAY_MENU_ON_LEFT_CLICK)
                }
                _ => TrayClickAction::None,
            };
            if action == TrayClickAction::ToggleActivityPanel {
                crate::activity_panel::toggle_from_tray_click(tray.app_handle());
            }
        })
        .build(app)?;

    // Listen for self-update events emitted by the daily background check
    // and by user-triggered checks. We update the "Check for updates"
    // menu item label in place — same pattern as the services pill below,
    // so we don't have to coordinate a full menu rebuild with the
    // services-status background task. Both writers target distinct
    // MenuItems, so there's no contention.
    let updates_for_listener = updates.clone();
    let app_for_listener = app.clone();
    app.listen("vct-launcher-update-available", move |evt| {
        if let Ok(status) = serde_json::from_str::<UpdateStatus>(evt.payload()) {
            let _ = updates_for_listener.set_text(format_update_label(&status));
            // The same signal drives the amber dot on the icon.
            if let Some(state) = app_for_listener.try_state::<TrayActivityState<R>>() {
                *lock_or_recover(&state.attention) = update_attention(&status);
            }
            crate::activity_panel::refresh();
        }
    });

    // `MenuItem<R>` is internally `Arc`-wrapped and cheap to clone, so the
    // task gets its own handles. Failures (set_text errors, probe timeouts)
    // are swallowed — the next refresh retries. Cancelled implicitly when
    // the runtime shuts down at app exit.
    tauri::async_runtime::spawn(refresh_loop(
        app.clone(),
        refresh,
        services_label.clone(),
        hub_label.clone(),
        hub_stop.clone(),
    ));

    Ok(())
}

fn recent_projects_submenu<R: Runtime>(app: &AppHandle<R>) -> tauri::Result<Submenu<R>> {
    let mut items: Vec<MenuItem<R>> = Vec::new();
    if let Some(db) = app.try_state::<Db>() {
        if let Ok(projects) = db.list_projects() {
            // Top 5 most recently updated
            let mut sorted = projects;
            sorted.sort_by_key(|p| std::cmp::Reverse(p.updated_at));
            for p in sorted.into_iter().take(5) {
                let id = format!("project_{}", p.id);
                if let Ok(item) = MenuItem::with_id(app, &id, &p.name, true, None::<&str>) {
                    items.push(item);
                }
            }
        }
    }

    let submenu = Submenu::with_id(app, "recent_projects", "Recent projects", true)?;
    if items.is_empty() {
        let placeholder = MenuItem::new(app, "(none yet)", false, None::<&str>)?;
        submenu.append(&placeholder)?;
    } else {
        for it in items.iter() {
            submenu.append(it)?;
        }
    }
    Ok(submenu)
}

// ---------------------------------------------------------------------------
// Live status detection
// ---------------------------------------------------------------------------

/// Snapshot of the three shared services we care about. Mirrors the
/// shape of `installer::ServicesStatus` but with display names attached
/// so the formatter can render "Weaviate, Local models" without re-deriving
/// them from URLs.
struct ServiceSnapshot {
    services: Vec<(&'static str, bool)>,
}

impl ServiceSnapshot {
    fn running_count(&self) -> usize {
        self.services.iter().filter(|(_, up)| *up).count()
    }
    fn total(&self) -> usize {
        self.services.len()
    }
    fn running_names(&self) -> Vec<&'static str> {
        self.services
            .iter()
            .filter_map(|(name, up)| if *up { Some(*name) } else { None })
            .collect()
    }
}

/// One core service and its `service_endpoints` row.
type ServiceRows = Vec<(CoreService, Option<ServiceEndpointRow>)>;

/// The three rows through the managed connection, or `None` when it cannot
/// answer (no state yet, or the update window, when `launcher.db` is closed on
/// purpose). Off the runtime's workers: the lock may be contended.
async fn read_service_rows<R: Runtime>(app: &AppHandle<R>) -> Option<ServiceRows> {
    let app = app.clone();
    tokio::task::spawn_blocking(move || {
        let db = app.try_state::<Db>()?;
        db.ensure_live().ok().map(machine_rows)
    })
    .await
    .ok()
    .flatten()
}

/// The tray's service probe, kept for the life of the refresh loop: its HTTP
/// clients (one that uses no proxy, for this machine; one that does, for an
/// adopted service on another) keep their connections, and the last rows read
/// stand in while the database cannot be read.
#[derive(Default)]
struct ServiceProber {
    rows: ServiceRows,
    loopback: Option<reqwest::Client>,
    remote: Option<reqwest::Client>,
}

impl ServiceProber {
    fn client(&mut self, url: &str) -> Option<reqwest::Client> {
        use vct_launcher_core::services::loopback_http::{client_for, is_loopback_url};
        let slot = if is_loopback_url(url) {
            &mut self.loopback
        } else {
            &mut self.remote
        };
        if slot.is_none() {
            *slot = client_for(url, PROBE_TIMEOUT).ok();
        }
        slot.clone()
    }

    /// Probe every service at its row — host AND port (an adopted server on
    /// another machine is probed there, not on a local port). All at once:
    /// bounded by `PROBE_TIMEOUT`, not by the sum. `None` keeps the rows of
    /// the refresh before.
    async fn probe(&mut self, rows: Option<ServiceRows>) -> ServiceSnapshot {
        use vct_launcher_core::services::service_status::health_url;
        if let Some(rows) = rows {
            self.rows = rows;
        } else if self.rows.is_empty() {
            // Nothing was ever read: the compiled defaults.
            self.rows = CoreService::ALL.into_iter().map(|s| (s, None)).collect();
        }
        let targets: Vec<(&'static str, String)> = self
            .rows
            .iter()
            .map(|(s, row)| (display_name(*s), health_url(*s, row.as_ref())))
            .collect();
        let clients: Vec<Option<reqwest::Client>> =
            targets.iter().map(|(_, url)| self.client(url)).collect();
        let local_models = self
            .rows
            .iter()
            .find(|(s, _)| *s == CoreService::LocalModels)
            .and_then(|(_, row)| row.as_ref());
        let up = futures::future::join_all(targets.iter().zip(clients).map(
            |((_, url), client)| async move {
                match client {
                    Some(client) => probe_one(&client, url, local_models).await,
                    None => false,
                }
            },
        ))
        .await;
        ServiceSnapshot {
            services: targets.iter().map(|(name, _)| *name).zip(up).collect(),
        }
    }

    /// "Services: managed externally" — true when NO core service is VCO's
    /// own (every row adopted). From the rows, not from "everything was
    /// already up when the tray started".
    fn externally_managed(&self) -> bool {
        use vct_launcher_core::db::service_endpoints::EndpointMode;
        use vct_launcher_core::services::service_endpoints::mode_of;
        self.rows
            .iter()
            .all(|(_, row)| mode_of(row.as_ref()) != EndpointMode::VcoManaged)
    }
}

fn display_name(service: CoreService) -> &'static str {
    match service {
        CoreService::Weaviate => "Weaviate",
        CoreService::LocalModels => "Local models",
        CoreService::CodeEmbed => "code-embed",
    }
}

/// Fast HTTP probe: short-timeout GET, a 2xx is up; a redirect is never
/// followed (`vct_launcher_core::services::probe_http`). Returns `false` on
/// timeout, connection refused, DNS error, etc. The local model server's
/// listing carries its key.
async fn probe_one(
    client: &reqwest::Client,
    url: &str,
    local_models: Option<&ServiceEndpointRow>,
) -> bool {
    use vct_launcher_core::services::probe_http;
    let Ok(request) = probe_http::get_for_row(client, url, local_models) else {
        return false;
    };
    matches!(request.send().await, Ok(r) if probe_http::answered(r.status()))
}

/// Render the user-facing label. Rules per the v1.1 spec:
///   - 0 running               → "No services running"
///   - all running, externally → "Services: managed externally"
///   - all running             → "Services: N/N running"
///   - some running            → "Services: K/N (Name1, Name2)"
fn format_label(snap: &ServiceSnapshot, externally_managed: bool) -> String {
    let running = snap.running_count();
    let total = snap.total();

    if running == 0 {
        return "No services running".to_string();
    }
    if running == total && externally_managed {
        return "Services: managed externally".to_string();
    }
    if running == total {
        return format!("Services: {}/{} running", running, total);
    }
    let names = snap.running_names().join(", ");
    format!("Services: {}/{} ({})", running, total, names)
}

/// Render the "Check for updates" menu item. Rules:
///   - error / !available          → "Check for updates"
///   - available, count == 1       → "⚠ Update available (1 commit behind)"
///   - available, count >  1       → "⚠ Update available (N commits behind)"
fn format_update_label(status: &UpdateStatus) -> String {
    // v0.2.92 WP-13: THREE labels, not two.
    //
    // Pre-fix, "an update is waiting" and "I could not find out whether an
    // update is waiting" both rendered as the neutral "Check for updates" —
    // an invitation, not a warning — so the tray gave a user in a broken
    // state exactly the same affordance as a user in a healthy one. During
    // the five-week outage this menu item said "Check for updates" every
    // single day, and clicking it changed nothing, because the check
    // underneath could not succeed.
    if status.remote_check.is_unknown() {
        return "⚠ Couldn't check for updates".to_string();
    }
    if !status.available || status.commit_count == 0 {
        return "Check for updates".to_string();
    }
    if status.commit_count == 1 {
        return "⚠ Update available (1 commit behind)".to_string();
    }
    format!(
        "⚠ Update available ({} commits behind)",
        status.commit_count
    )
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    // v0.2.100 (WP-08): tray menu ids → the GUI action event.
    #[test]
    fn check_updates_and_about_map_to_their_actions() {
        assert_eq!(
            tray_action_for_menu_id("check_updates"),
            Some(TrayActionPayload {
                kind: "check_updates",
                project_id: None
            })
        );
        assert_eq!(
            tray_action_for_menu_id("about"),
            Some(TrayActionPayload {
                kind: "about",
                project_id: None
            })
        );
    }

    #[test]
    fn a_recent_project_item_carries_its_id_verbatim() {
        // The id travels as DATA (JSON), never interpolated into script.
        let a = tray_action_for_menu_id("project_ab'c);alert(1)//").expect("project item");
        assert_eq!(a.kind, "open_project");
        assert_eq!(a.project_id.as_deref(), Some("ab'c);alert(1)//"));
        let json = serde_json::to_value(&a).unwrap();
        assert_eq!(json["kind"], "open_project");
        assert_eq!(json["project_id"], "ab'c);alert(1)//");
    }

    #[test]
    fn tray_handled_and_unknown_ids_emit_nothing() {
        for id in [
            "open",
            "activity",
            "quit",
            "hub_stop",
            "services_status",
            "project_",
            "",
            "nope",
        ] {
            assert_eq!(tray_action_for_menu_id(id), None, "{id:?}");
        }
    }

    #[test]
    fn tray_action_payload_serialises_to_the_gui_shape() {
        let json = serde_json::to_value(tray_action_for_menu_id("about").unwrap()).unwrap();
        assert_eq!(
            json,
            serde_json::json!({ "kind": "about", "project_id": null })
        );
    }

    /// C-mirror lock: the event name is declared once per language.
    #[test]
    fn tray_action_event_name_matches_the_gui_listener() {
        let ui_ts = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("src")
            .join("lib")
            .join("stores")
            .join("ui.ts");
        let text = std::fs::read_to_string(&ui_ts).expect("read ui.ts");
        let needle = format!("export const TRAY_ACTION_EVENT = '{}';", TRAY_ACTION_EVENT);
        assert!(text.contains(&needle), "ui.ts must declare {needle}");
    }

    /// A test-owned HTTP server: 200 to every request, over connections it
    /// keeps open. Returns its port, the requests and the connections seen.
    fn counting_server() -> (u16, std::sync::Arc<[std::sync::atomic::AtomicUsize; 2]>) {
        use std::io::{Read, Write};
        use std::sync::atomic::{AtomicUsize, Ordering};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let seen = std::sync::Arc::new([AtomicUsize::new(0), AtomicUsize::new(0)]);
        let counts = seen.clone();
        std::thread::spawn(move || {
            for mut stream in listener.incoming().flatten() {
                counts[1].fetch_add(1, Ordering::SeqCst);
                let counts = counts.clone();
                std::thread::spawn(move || {
                    let mut buf = [0u8; 4096];
                    while matches!(stream.read(&mut buf), Ok(n) if n > 0) {
                        counts[0].fetch_add(1, Ordering::SeqCst);
                        if stream
                            .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                            .is_err()
                        {
                            break;
                        }
                    }
                });
            }
        });
        (port, seen)
    }

    fn row(service: CoreService, port: u16) -> ServiceEndpointRow {
        let mut row = ServiceEndpointRow::new(
            service.name(),
            vct_launcher_core::db::service_endpoints::EndpointMode::VcoManaged,
            "127.0.0.1",
            port,
        );
        if service == CoreService::Weaviate {
            row.grpc_port = Some(50052);
        }
        row
    }

    /// A-050: every refresh probes the rows it was handed, with the clients of
    /// the refresh before — the connection stays open instead of a new client
    /// and a new connection per service per tick.
    #[tokio::test]
    async fn refreshes_share_their_clients_and_follow_the_rows() {
        use std::sync::atomic::Ordering;
        let (port, seen) = counting_server();
        let mut prober = ServiceProber::default();
        // code-embed only: the key-carrying local-models probe has its own tests.
        let rows = vec![(
            CoreService::CodeEmbed,
            Some(row(CoreService::CodeEmbed, port)),
        )];
        for _ in 0..4 {
            let snap = prober.probe(Some(rows.clone())).await;
            assert_eq!(snap.running_names(), vec!["code-embed"]);
        }
        assert_eq!(seen[0].load(Ordering::SeqCst), 4, "one request per refresh");
        assert_eq!(seen[1].load(Ordering::SeqCst), 1, "one connection for all");
        assert!(!prober.externally_managed());

        // The database could not be read (an update runs): the last rows stand.
        assert_eq!(prober.probe(None).await.running_count(), 1);
        // The service moved: the next refresh asks at its new port.
        let moved = vec![(CoreService::CodeEmbed, Some(row(CoreService::CodeEmbed, 9)))];
        assert_eq!(prober.probe(Some(moved)).await.running_count(), 0);
    }

    /// The rows come from the managed connection the launcher already holds:
    /// changing the row is seen, and no other connection is opened.
    #[test]
    fn the_rows_are_read_through_the_managed_connection() {
        let db = Db::open_in_memory().unwrap();
        db.service_endpoint_seed_for_tests(&row(CoreService::Weaviate, 18081))
            .unwrap();
        let rows = machine_rows(&db);
        let (_, weaviate) = &rows[0];
        assert_eq!(weaviate.as_ref().map(|r| r.port), Some(18081));
    }

    /// A request answers at once; one right after a refresh is already
    /// answered by it (the enter / down pair of one right click).
    #[tokio::test(start_paused = true)]
    async fn opening_the_menu_refreshes_at_once_and_a_burst_only_once() {
        let refresh = TrayRefresh::default();
        let mut ticker = tokio::time::interval(Duration::from_secs(30));
        ticker.tick().await;
        let start = tokio::time::Instant::now();

        tokio::time::advance(Duration::from_secs(10)).await;
        refresh.now();
        refresh.next(&mut ticker, start).await;
        assert_eq!(
            start.elapsed(),
            Duration::from_secs(10),
            "no wait for a tick"
        );

        let last = tokio::time::Instant::now();
        refresh.now();
        refresh.next(&mut ticker, last).await;
        assert_eq!(
            start.elapsed(),
            Duration::from_secs(30),
            "the burst waits for the tick"
        );
    }

    #[test]
    fn the_pointer_reaching_the_icon_announces_the_menu() {
        use tauri::tray::TrayIconId;
        let id = || TrayIconId::new("vct-tray");
        let at = tauri::PhysicalPosition::new(0.0, 0.0);
        let click = |button_state| TrayIconEvent::Click {
            id: id(),
            position: at,
            rect: tauri::Rect::default(),
            button: MouseButton::Right,
            button_state,
        };
        assert!(announces_menu(&TrayIconEvent::Enter {
            id: id(),
            position: at,
            rect: tauri::Rect::default(),
        }));
        assert!(announces_menu(&click(MouseButtonState::Down)));
        assert!(!announces_menu(&click(MouseButtonState::Up)));
        assert!(!announces_menu(&TrayIconEvent::Leave {
            id: id(),
            position: at,
            rect: tauri::Rect::default(),
        }));
    }

    fn snap(states: &[(&'static str, bool)]) -> ServiceSnapshot {
        ServiceSnapshot {
            services: states.to_vec(),
        }
    }

    #[test]
    fn label_none_running() {
        let s = snap(&[
            ("Weaviate", false),
            ("Local models", false),
            ("code-embed", false),
        ]);
        assert_eq!(format_label(&s, false), "No services running");
        // externally_managed is irrelevant when nothing is up
        assert_eq!(format_label(&s, true), "No services running");
    }

    #[test]
    fn label_all_running_owned() {
        let s = snap(&[
            ("Weaviate", true),
            ("Local models", true),
            ("code-embed", true),
        ]);
        assert_eq!(format_label(&s, false), "Services: 3/3 running");
    }

    #[test]
    fn label_all_running_externally_managed() {
        let s = snap(&[
            ("Weaviate", true),
            ("Local models", true),
            ("code-embed", true),
        ]);
        assert_eq!(format_label(&s, true), "Services: managed externally");
    }

    #[test]
    fn label_partial_running_lists_names() {
        let s = snap(&[
            ("Weaviate", true),
            ("Local models", true),
            ("code-embed", false),
        ]);
        // Even if startup snapshot was "all up", a later partial state is
        // never "managed externally" — it's a real partial outage.
        assert_eq!(
            format_label(&s, true),
            "Services: 2/3 (Weaviate, Local models)"
        );
        assert_eq!(
            format_label(&s, false),
            "Services: 2/3 (Weaviate, Local models)"
        );
    }

    #[test]
    fn label_single_running() {
        let s = snap(&[
            ("Weaviate", false),
            ("Local models", true),
            ("code-embed", false),
        ]);
        assert_eq!(format_label(&s, false), "Services: 1/3 (Local models)");
    }

    /// A status whose remote check SUCCEEDED — so `available` / `count` are
    /// a verdict the label may act on.
    fn upd(available: bool, count: u32) -> UpdateStatus {
        UpdateStatus {
            available,
            current_sha: None,
            remote_sha: None,
            commit_count: count,
            branch: String::new(),
            head_detached: false,
            remote_check: vct_launcher_core::check_state::CheckState::Ok,
            latest_source_release_check: vct_launcher_core::check_state::CheckState::Ok,
            last_checked: None,
            error: None,
        }
    }

    /// A status whose remote check could NOT complete — the state the tray
    /// spent five weeks rendering as a neutral invitation.
    fn upd_unknown() -> UpdateStatus {
        UpdateStatus {
            remote_check: vct_launcher_core::check_state::CheckState::unknown(
                "rev-list: fatal: ambiguous argument",
            ),
            ..upd(false, 0)
        }
    }

    #[test]
    fn update_label_no_update() {
        assert_eq!(format_update_label(&upd(false, 0)), "Check for updates");
        assert_eq!(format_update_label(&upd(true, 0)), "Check for updates");
    }

    /// v0.2.92 WP-13: "couldn't check" must be its OWN label, visibly
    /// different from "up to date". Pre-fix both rendered "Check for
    /// updates".
    #[test]
    fn update_label_unknown_is_distinct_from_up_to_date() {
        let unknown = format_update_label(&upd_unknown());
        let up_to_date = format_update_label(&upd(false, 0));
        assert_eq!(unknown, "⚠ Couldn't check for updates");
        assert_ne!(
            unknown, up_to_date,
            "an undetermined check must not render as the healthy label"
        );
    }

    /// An UNKNOWN check outranks a stale cached count: we do not know that
    /// the count still holds, and claiming a specific number we could not
    /// verify is the more confident of the two lies.
    #[test]
    fn update_label_unknown_wins_over_a_stale_count() {
        let mut s = upd(true, 7);
        s.remote_check = vct_launcher_core::check_state::CheckState::unknown("network unreachable");
        assert_eq!(format_update_label(&s), "⚠ Couldn't check for updates");
    }

    #[test]
    fn update_label_singular() {
        assert_eq!(
            format_update_label(&upd(true, 1)),
            "⚠ Update available (1 commit behind)"
        );
    }

    #[test]
    fn update_label_plural() {
        assert_eq!(
            format_update_label(&upd(true, 7)),
            "⚠ Update available (7 commits behind)"
        );
    }

    // -----------------------------------------------------------------
    // Tray click policy matrix (v0.2.91 WP-F1; the left click now opens
    // the activity panel instead of restoring the window).
    //
    // Pre-v0.2.91 the closure matched `TrayIconEvent::Click { .. }`, i.e.
    // every button in both states, so this whole block fails: Left+Down,
    // Right+Up and Right+Down all acted, and the menu-on-left builder flag
    // meant one physical left click did BOTH.
    // -----------------------------------------------------------------

    /// The menu is a RIGHT-click surface; the left click is the icon's.
    #[test]
    fn tray_menu_is_not_on_left_click() {
        assert!(
            !TRAY_MENU_ON_LEFT_CLICK,
            "left click opens the activity panel, right click opens the menu",
        );
    }

    /// Owner decision 2026-12-22 (option B): the left click opens the
    /// activity panel. `Restore` — the action it replaced — is gone from
    /// the enum, so this cannot silently go back to restoring the window.
    #[test]
    fn left_up_toggles_the_activity_panel() {
        assert_eq!(
            tray_click_action(MouseButton::Left, MouseButtonState::Up, false),
            TrayClickAction::ToggleActivityPanel,
        );
    }

    /// The double-fire killer: `Down` is the first half of the same physical
    /// click that later emits `Up`. Acting on both would open the panel and
    /// close it again.
    #[test]
    fn left_down_never_acts() {
        assert_eq!(
            tray_click_action(MouseButton::Left, MouseButtonState::Down, false),
            TrayClickAction::None,
        );
    }

    /// Regression pin (Windows): the tray builder was created without
    /// `.icon(..)`, so the tray slot showed the tooltip over an EMPTY square.
    /// The tray image is the bundled default window icon when there is one,
    /// and the embedded launcher PNG when there is not: never nothing.
    #[test]
    fn tray_icon_image_is_never_empty() {
        let bundled = Image::new_owned(vec![1, 2, 3, 4], 1, 1);
        let picked = tray_icon_image(Some(&bundled));
        assert_eq!((picked.width(), picked.height()), (1, 1));
        assert_eq!(picked.rgba(), &[1, 2, 3, 4]);

        let fallback = tray_icon_image(None);
        assert_eq!((fallback.width(), fallback.height()), (32, 32));
        assert_eq!(fallback.rgba().len(), 32 * 32 * 4);
        assert!(
            fallback.rgba().iter().any(|b| *b != 0),
            "the fallback tray image must not be fully transparent",
        );
        let conf = include_str!("../tauri.conf.json");
        assert!(
            conf.contains("icons/icon.ico") && conf.contains("icons/32x32.png"),
            "tauri.conf.json must bundle icon.ico (Windows default window icon) and \
             32x32.png (the Linux/macOS default window icon and the tray fallback)",
        );
    }

    #[test]
    fn right_click_is_the_menus_job_in_both_states() {
        assert_eq!(
            tray_click_action(MouseButton::Right, MouseButtonState::Down, false),
            TrayClickAction::None,
        );
        assert_eq!(
            tray_click_action(MouseButton::Right, MouseButtonState::Up, false),
            TrayClickAction::None,
        );
    }

    #[test]
    fn middle_click_never_acts() {
        assert_eq!(
            tray_click_action(MouseButton::Middle, MouseButtonState::Down, false),
            TrayClickAction::None,
        );
        assert_eq!(
            tray_click_action(MouseButton::Middle, MouseButtonState::Up, false),
            TrayClickAction::None,
        );
    }

    /// Leave-alone leg: if the menu is ever put back on left click, the icon
    /// event must NOT also act — that combination is the original bug.
    #[test]
    fn menu_on_left_disables_the_icon_action_entirely() {
        for state in [MouseButtonState::Down, MouseButtonState::Up] {
            for button in [MouseButton::Left, MouseButton::Right, MouseButton::Middle] {
                assert_eq!(
                    tray_click_action(button, state, true),
                    TrayClickAction::None,
                    "menu_on_left=true must never act from an icon event \
                     (button={button:?}, state={state:?})",
                );
            }
        }
    }

    /// One physical left click emits exactly one Down and one Up. Under the
    /// shipped constant that must toggle the panel exactly ONCE.
    #[test]
    fn one_physical_left_click_toggles_the_panel_exactly_once() {
        let toggles = [
            tray_click_action(
                MouseButton::Left,
                MouseButtonState::Down,
                TRAY_MENU_ON_LEFT_CLICK,
            ),
            tray_click_action(
                MouseButton::Left,
                MouseButtonState::Up,
                TRAY_MENU_ON_LEFT_CLICK,
            ),
        ]
        .into_iter()
        .filter(|a| *a == TrayClickAction::ToggleActivityPanel)
        .count();
        assert_eq!(toggles, 1, "a single left click must toggle exactly once");
    }

    // -----------------------------------------------------------------
    // The amber dot's source.
    // -----------------------------------------------------------------

    #[test]
    fn a_waiting_update_asks_for_attention() {
        assert_eq!(update_attention(&upd(true, 3)), Some("update available"));
    }

    /// Leave-alone legs: no update, a zero count, and a check that could
    /// not complete (we do not know that an update is waiting) draw no dot.
    #[test]
    fn no_known_update_draws_no_amber_dot() {
        assert_eq!(update_attention(&upd(false, 0)), None);
        assert_eq!(update_attention(&upd(true, 0)), None);
        assert_eq!(update_attention(&upd_unknown()), None);
        let mut stale = upd(true, 7);
        stale.remote_check = vct_launcher_core::check_state::CheckState::unknown("offline");
        assert_eq!(update_attention(&stale), None);
    }

    /// The menu must offer the panel: on Linux the tray icon reports no
    /// clicks, so the item is the only way to it.
    #[test]
    fn the_activity_menu_item_opens_the_panel() {
        assert_eq!(menu_action(MENU_ID_ACTIVITY), MenuAction::OpenActivityPanel);
        // Not the launcher window, and not confused with its neighbours.
        assert_eq!(menu_action(MENU_ID_OPEN), MenuAction::OpenLauncher);
        assert_eq!(menu_action(MENU_ID_QUIT), MenuAction::Quit);
        assert_eq!(menu_action(MENU_ID_HUB_STOP), MenuAction::StopHub);
    }

    /// Leave-alone leg: an id the tray does not act on itself is handed on
    /// unchanged (the GUI-forwarded ones) and never opens the panel.
    #[test]
    fn other_menu_ids_are_not_tray_actions() {
        for id in [
            "check_updates",
            "about",
            "project_p-1",
            "Activity",
            "",
            "services_status",
        ] {
            assert_eq!(menu_action(id), MenuAction::Other(id), "{id:?}");
        }
    }

    /// The menu is built with the activity item, under the id the decision
    /// knows. Only the code BEFORE the test module is searched, so this
    /// cannot match its own text.
    #[test]
    fn the_menu_is_built_with_the_activity_item() {
        let src = include_str!("tray.rs");
        let code = &src[..src.find("#[cfg(test)]").expect("the test module")];
        let item = code
            .find("let activity_item = MenuItem::with_id(")
            .expect("the activity item is created");
        assert!(code[item..item + 200].contains("MENU_ID_ACTIVITY,"));
        let menu = code.find("Menu::with_items(").expect("the menu is built");
        let end = menu + code[menu..].find(")?;").expect("end of the menu");
        assert!(code[menu..end].contains("&activity_item,"));
    }
}
