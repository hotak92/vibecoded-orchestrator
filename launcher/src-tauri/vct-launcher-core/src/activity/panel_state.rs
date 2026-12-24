// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! When the tray's activity panel window is shown and hidden.
//!
//! The window is a webview: it exists before its page has drawn anything,
//! and on Windows its focus moves around while the webview starts. Shown at
//! that moment it is a blank rectangle that the first focus change hides
//! again. So the panel is shown only once its page has reported itself
//! loaded, a focus loss right after a show is checked again before it
//! closes anything, and the second click of a double click never closes
//! what the first one opened.
//!
//! [`PanelState`] holds those rules as a pure state machine: the launcher's
//! `activity_panel.rs` feeds it the events with the current time and only
//! ACTS on the [`PanelAction`] it returns (the launcher crate's test binary
//! does not run on Windows; this crate's does).

use super::tray_view::{panel_toggle, PanelToggle};

/// A second click on the tray icon this soon after the click that opened
/// the panel is the second half of a double click (Windows' default
/// double-click time is 500 ms): the panel stays open.
pub const DOUBLE_CLICK_GUARD_MS: i64 = 500;

/// A focus loss this soon after the panel was shown is not yet "the user
/// clicked elsewhere": the focus is still settling on the new window. It is
/// checked again once this time has passed since the show.
pub const SHOW_SETTLE_MS: i64 = 300;

/// How long a requested show waits for the page to report itself loaded
/// before the panel is shown as it is.
pub const READY_TIMEOUT_MS: i64 = 3_000;

/// What the launcher must do with the panel window.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PanelAction {
    Nothing,
    /// Place the panel at the tray icon, show it and give it the focus.
    /// Also sent for a panel that is already visible (it comes forward).
    Show,
    Hide,
    /// The page is not loaded yet: make sure the window exists, and call
    /// [`PanelState::ready_timeout`] after [`READY_TIMEOUT_MS`]. The show
    /// itself follows from [`PanelState::page_ready`].
    ShowWhenReady,
    /// Call [`PanelState::focus_recheck`] in this many milliseconds.
    RecheckFocusIn(i64),
}

/// The panel's show/hide state. Times are unix milliseconds.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct PanelState {
    /// The page has reported itself loaded (or was given up waiting for).
    page_ready: bool,
    /// A show was requested before the page was loaded.
    show_pending: bool,
    /// When the panel was last shown.
    shown_at_ms: Option<i64>,
    /// When a tray click last opened the panel.
    opened_by_click_at_ms: Option<i64>,
    /// When the panel last hid itself on losing focus.
    blur_hide_at_ms: Option<i64>,
    /// The panel window has the focus, as its own focus events say. (The
    /// window cannot be asked: on Windows the focus is inside its webview,
    /// and the window itself answers "no".)
    focused: bool,
}

impl PanelState {
    pub const fn new() -> Self {
        Self {
            page_ready: false,
            show_pending: false,
            shown_at_ms: None,
            opened_by_click_at_ms: None,
            blur_hide_at_ms: None,
            focused: false,
        }
    }

    /// How long after `at_ms` it is, when that is less than `window_ms`. A
    /// clock that went backwards is "not within", so it can never lock the
    /// panel.
    fn within(at_ms: Option<i64>, now_ms: i64, window_ms: i64) -> Option<i64> {
        let since = now_ms.saturating_sub(at_ms?);
        (0..window_ms).contains(&since).then_some(since)
    }

    fn show(&mut self, now_ms: i64) -> PanelAction {
        if !self.page_ready {
            self.show_pending = true;
            return PanelAction::ShowWhenReady;
        }
        self.show_pending = false;
        self.shown_at_ms = Some(now_ms);
        PanelAction::Show
    }

    /// A left click on the tray icon. `visible` is whether the panel window
    /// is on screen now.
    pub fn tray_click(&mut self, now_ms: i64, visible: bool) -> PanelAction {
        // The second click of a double click: whatever happened to the
        // panel in between (the click took the focus away, so it may have
        // hidden itself), it ends up open.
        if Self::within(self.opened_by_click_at_ms, now_ms, DOUBLE_CLICK_GUARD_MS).is_some() {
            return self.show(now_ms);
        }
        let since_blur_hide = self.blur_hide_at_ms.map(|at| now_ms.saturating_sub(at));
        match panel_toggle(visible, since_blur_hide) {
            PanelToggle::Show => {
                self.opened_by_click_at_ms = Some(now_ms);
                self.show(now_ms)
            }
            PanelToggle::Hide => {
                self.show_pending = false;
                PanelAction::Hide
            }
            PanelToggle::Nothing => PanelAction::Nothing,
        }
    }

    /// The tray menu's "Activity" item: always opens the panel.
    pub fn menu_open(&mut self, now_ms: i64) -> PanelAction {
        self.show(now_ms)
    }

    /// The panel's page has loaded and drawn itself.
    pub fn page_ready(&mut self, now_ms: i64) -> PanelAction {
        self.page_ready = true;
        if self.show_pending {
            self.show(now_ms)
        } else {
            PanelAction::Nothing
        }
    }

    /// [`READY_TIMEOUT_MS`] after a [`PanelAction::ShowWhenReady`]: a page
    /// that still has not reported is shown as it is (and no later show
    /// waits for it again), so a click is never lost to a missing report.
    pub fn ready_timeout(&mut self, now_ms: i64) -> PanelAction {
        if !self.show_pending {
            return PanelAction::Nothing;
        }
        self.page_ready = true;
        self.show(now_ms)
    }

    /// The panel window got the focus.
    pub fn focus_gained(&mut self) {
        self.focused = true;
    }

    /// The panel window lost the focus. `visible` as in [`Self::tray_click`].
    pub fn blurred(&mut self, now_ms: i64, visible: bool) -> PanelAction {
        self.focused = false;
        if !visible {
            return PanelAction::Nothing;
        }
        if let Some(since_show) = Self::within(self.shown_at_ms, now_ms, SHOW_SETTLE_MS) {
            return PanelAction::RecheckFocusIn(SHOW_SETTLE_MS - since_show);
        }
        self.blur_hide_at_ms = Some(now_ms);
        PanelAction::Hide
    }

    /// The time of a [`PanelAction::RecheckFocusIn`] has come: a panel that
    /// is still on screen and did not get the focus back closes, as on any
    /// focus loss.
    pub fn focus_recheck(&mut self, now_ms: i64, visible: bool) -> PanelAction {
        if !visible || self.focused {
            return PanelAction::Nothing;
        }
        // A newer show is still settling (the second click of a double
        // click brought the panel forward again): ask again once it has.
        if let Some(since_show) = Self::within(self.shown_at_ms, now_ms, SHOW_SETTLE_MS) {
            return PanelAction::RecheckFocusIn(SHOW_SETTLE_MS - since_show);
        }
        self.blur_hide_at_ms = Some(now_ms);
        PanelAction::Hide
    }
}

#[cfg(test)]
mod tests {
    use super::super::tray_view::BLUR_REOPEN_GUARD_MS;
    use super::*;

    const T0: i64 = 1_000_000;

    fn ready() -> PanelState {
        let mut state = PanelState::new();
        assert_eq!(state.page_ready(T0 - 10_000), PanelAction::Nothing);
        state
    }

    /// The owner's report: the first click after the launcher starts.
    #[test]
    fn a_click_before_the_page_is_loaded_waits_for_it() {
        let mut state = PanelState::new();
        assert_eq!(state.tray_click(T0, false), PanelAction::ShowWhenReady);
        // The window exists but is still hidden: its focus changes while
        // the webview starts close nothing and are not remembered.
        assert_eq!(state.blurred(T0 + 50, false), PanelAction::Nothing);
        assert_eq!(state.page_ready(T0 + 400), PanelAction::Show);
        // Shown once: a second report (a page reload) does not show again.
        assert_eq!(state.page_ready(T0 + 900), PanelAction::Nothing);
    }

    #[test]
    fn a_loaded_page_is_shown_at_once() {
        let mut state = ready();
        assert_eq!(state.tray_click(T0, false), PanelAction::Show);
        let mut state = ready();
        assert_eq!(state.menu_open(T0), PanelAction::Show);
    }

    #[test]
    fn the_menu_item_waits_for_the_page_too() {
        let mut state = PanelState::new();
        assert_eq!(state.menu_open(T0), PanelAction::ShowWhenReady);
        assert_eq!(state.page_ready(T0 + 200), PanelAction::Show);
    }

    #[test]
    fn a_page_that_never_reports_is_shown_after_the_timeout() {
        let mut state = PanelState::new();
        assert_eq!(state.tray_click(T0, false), PanelAction::ShowWhenReady);
        assert_eq!(
            state.ready_timeout(T0 + READY_TIMEOUT_MS),
            PanelAction::Show
        );
        // From then on a click does not wait again.
        assert_eq!(
            state.blurred(T0 + READY_TIMEOUT_MS + 5_000, true),
            PanelAction::Hide
        );
        assert_eq!(
            state.tray_click(T0 + READY_TIMEOUT_MS + 10_000, false),
            PanelAction::Show
        );
    }

    /// Leave-alone legs of the timeout: nothing is shown that was not asked
    /// for, or that was shown or cancelled meanwhile.
    #[test]
    fn the_timeout_shows_nothing_that_is_not_pending() {
        let mut state = PanelState::new();
        assert_eq!(state.ready_timeout(T0), PanelAction::Nothing);

        let mut state = PanelState::new();
        assert_eq!(state.tray_click(T0, false), PanelAction::ShowWhenReady);
        assert_eq!(state.page_ready(T0 + 100), PanelAction::Show);
        assert_eq!(
            state.ready_timeout(T0 + READY_TIMEOUT_MS),
            PanelAction::Nothing
        );
    }

    #[test]
    fn a_focus_loss_right_after_the_show_is_checked_again_not_obeyed() {
        let mut state = ready();
        assert_eq!(state.tray_click(T0, false), PanelAction::Show);
        assert_eq!(
            state.blurred(T0 + 100, true),
            PanelAction::RecheckFocusIn(SHOW_SETTLE_MS - 100)
        );
        // The focus settled on the panel: it stays.
        state.focus_gained();
        assert_eq!(
            state.focus_recheck(T0 + SHOW_SETTLE_MS, true),
            PanelAction::Nothing
        );
        // A later focus loss is the user clicking elsewhere.
        assert_eq!(state.blurred(T0 + 5_000, true), PanelAction::Hide);
    }

    #[test]
    fn a_panel_left_without_the_focus_closes_at_the_recheck() {
        let mut state = ready();
        assert_eq!(state.tray_click(T0, false), PanelAction::Show);
        assert_eq!(
            state.blurred(T0 + 100, true),
            PanelAction::RecheckFocusIn(SHOW_SETTLE_MS - 100)
        );
        assert_eq!(
            state.focus_recheck(T0 + SHOW_SETTLE_MS, true),
            PanelAction::Hide
        );
        // Already hidden by something else: nothing to do.
        let mut state = ready();
        state.tray_click(T0, false);
        assert_eq!(
            state.focus_recheck(T0 + SHOW_SETTLE_MS, false),
            PanelAction::Nothing
        );
    }

    #[test]
    fn a_focus_loss_closes_a_visible_panel_and_only_a_visible_one() {
        let mut state = ready();
        assert_eq!(state.tray_click(T0, false), PanelAction::Show);
        assert_eq!(state.blurred(T0 + SHOW_SETTLE_MS, true), PanelAction::Hide);
        assert_eq!(
            state.blurred(T0 + SHOW_SETTLE_MS + 1, false),
            PanelAction::Nothing
        );
    }

    /// A fast double click: the second click arrives while the panel is
    /// still open.
    #[test]
    fn the_second_click_of_a_double_click_does_not_close_the_panel() {
        let mut state = ready();
        assert_eq!(state.tray_click(T0, false), PanelAction::Show);
        // Its mouse-down took the focus away...
        assert_eq!(
            state.blurred(T0 + 120, true),
            PanelAction::RecheckFocusIn(SHOW_SETTLE_MS - 120)
        );
        // ...and the click itself brings the panel forward again.
        assert_eq!(state.tray_click(T0 + 180, true), PanelAction::Show);
        // The recheck of the first show falls inside the second show's
        // settling time: it closes nothing, and asks again after it.
        assert_eq!(
            state.focus_recheck(T0 + SHOW_SETTLE_MS, true),
            PanelAction::RecheckFocusIn(180)
        );
        state.focus_gained();
        assert_eq!(
            state.focus_recheck(T0 + 180 + SHOW_SETTLE_MS, true),
            PanelAction::Nothing
        );
    }

    /// A slow double click: the second click's mouse-down already hid the
    /// panel, and the click would otherwise be read as "the closing click".
    #[test]
    fn a_double_click_reopens_a_panel_its_own_second_click_hid() {
        let mut state = ready();
        assert_eq!(state.tray_click(T0, false), PanelAction::Show);
        assert_eq!(state.blurred(T0 + 350, true), PanelAction::Hide);
        assert_eq!(state.tray_click(T0 + 420, false), PanelAction::Show);
    }

    #[test]
    fn a_click_after_the_double_click_time_closes_the_panel() {
        let mut state = ready();
        assert_eq!(state.tray_click(T0, false), PanelAction::Show);
        // On a platform where the click does not take the focus away.
        assert_eq!(
            state.tray_click(T0 + DOUBLE_CLICK_GUARD_MS, true),
            PanelAction::Hide
        );
        // The usual Windows order: the mouse-down hides it, and the click
        // that follows is that same closing click.
        let mut state = ready();
        assert_eq!(state.tray_click(T0, false), PanelAction::Show);
        assert_eq!(state.blurred(T0 + 2_000, true), PanelAction::Hide);
        assert_eq!(state.tray_click(T0 + 2_080, false), PanelAction::Nothing);
        // A later click is a new intent.
        assert_eq!(
            state.tray_click(T0 + 2_000 + BLUR_REOPEN_GUARD_MS, false),
            PanelAction::Show
        );
    }

    #[test]
    fn a_double_click_guard_is_measured_from_the_opening_click() {
        // Three quick clicks: the third is outside the guard of the first
        // and closes the panel, so clicking cannot hold it open forever.
        let mut state = ready();
        assert_eq!(state.tray_click(T0, false), PanelAction::Show);
        assert_eq!(state.tray_click(T0 + 200, true), PanelAction::Show);
        assert_eq!(
            state.tray_click(T0 + DOUBLE_CLICK_GUARD_MS + 50, true),
            PanelAction::Hide
        );
    }

    #[test]
    fn closing_a_panel_that_is_still_waiting_cancels_the_show() {
        // The window is reported visible by a platform that showed it
        // itself: the click closes it and the pending show goes with it.
        let mut state = PanelState::new();
        assert_eq!(state.menu_open(T0), PanelAction::ShowWhenReady);
        assert_eq!(state.tray_click(T0 + 1_000, true), PanelAction::Hide);
        assert_eq!(state.page_ready(T0 + 1_500), PanelAction::Nothing);
    }

    #[test]
    fn a_clock_that_went_backwards_does_not_lock_the_panel() {
        let mut state = ready();
        assert_eq!(state.tray_click(T0, false), PanelAction::Show);
        // Not read as "inside the double-click time": a plain toggle.
        assert_eq!(state.tray_click(T0 - 50, true), PanelAction::Hide);
        // Not read as "still settling": the focus loss closes it.
        let mut state = ready();
        assert_eq!(state.tray_click(T0, false), PanelAction::Show);
        assert_eq!(state.blurred(T0 - 50, true), PanelAction::Hide);
    }
}
