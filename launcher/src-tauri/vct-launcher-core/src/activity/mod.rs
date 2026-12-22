// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The activity registry: the ONE place every long-running operation
//! reports into, so the tray icon, the tray panel and any page can show
//! what the launcher is doing right now.
//!
//! An operation is one [`Activity`]: `queued` → `running` → `done` /
//! `failed`. A running activity shows two lines — `line1` is the STEP
//! ("Building image - step 18/34"), `line2` is what is really happening
//! now, taken from live output ("Downloading torch-2.11.0 (2.4 GB)") — and
//! an optional `done` / `total` pair for a real bar. A caller never invents
//! a total, and never writes elapsed time into its text: the display
//! computes the minutes from `started_at_ms`.
//!
//! Callers use the free functions at the bottom of this file
//! ([`start`], [`queue`], [`progress`], [`finish`], ...): they act on the
//! process-wide registry ([`global`]) and need no `AppHandle`, so code deep
//! in the installer or in a core service can report. The launcher installs
//! one emitter at setup ([`set_emitter`]) that turns every change into the
//! `activity://changed` event and the tray icon state; with no emitter set
//! (the hub, unit tests) the registry still records and can be read with
//! [`snapshot`].
//!
//! Layout: [`Book`] is the state machine and [`Throttle`] the emit limiter
//! — both pure, with the clock passed in, so they are unit-tested without
//! sleeping. [`Registry`] wraps them in a lock and owns the emitter.
//! [`tray_view`] holds the pure decisions the tray makes from a snapshot.
//!
//! How to wire an operation: `launcher/docs/ACTIVITY.md`.

pub mod tray_view;

use std::sync::{Arc, Mutex, MutexGuard, OnceLock, RwLock};
use std::time::Duration;

/// How long a finished activity stays in the "recent" list.
pub const RECENT_TTL_MS: i64 = 60 * 60 * 1000;
/// Upper bound on kept finished activities (oldest go first), so a loop
/// that finishes thousands of items in an hour cannot grow the snapshot.
pub const RECENT_MAX: usize = 50;
/// Minimum time between two emitted snapshots: at most 4 per second.
pub const EMIT_MIN_INTERVAL_MS: i64 = 250;
/// Longest error text kept on a failed activity (characters).
pub const ERROR_MAX_CHARS: usize = 2000;

/// Where an activity is in its life.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ActivityStatus {
    Queued,
    Running,
    Done,
    Failed,
}

impl ActivityStatus {
    fn is_finished(self) -> bool {
        matches!(self, ActivityStatus::Done | ActivityStatus::Failed)
    }
}

/// One long-running operation, as the GUI receives it.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct Activity {
    /// Caller-chosen, stable for the operation (`"module:<project>:<id>"`).
    /// Reusing the id of a finished activity starts a new run in its place.
    pub id: String,
    /// Machine name of the operation type: `code_graph_build`,
    /// `module_install`, `module_update`, `image_pull`, `kg_sync`,
    /// `update_bundle`, `install_step`, `model_download`, ...
    pub kind: String,
    /// The project or module the operation works on, as the user knows it.
    pub subject: String,
    /// What the operation is, in a few words ("Code graph", "Module update").
    pub title: String,
    pub status: ActivityStatus,
    /// The step (the purple line). `None` until the first progress report.
    pub line1: Option<String>,
    /// What is happening now, from live output. Never carries elapsed time.
    pub line2: Option<String>,
    /// Units finished. With `total` it draws a bar; alone it is a counter.
    pub done: Option<u64>,
    /// Real total of `done`'s units. Never an estimate; never zero.
    pub total: Option<u64>,
    pub queued_at_ms: i64,
    pub started_at_ms: Option<i64>,
    pub finished_at_ms: Option<i64>,
    /// Set on `failed` only.
    pub error: Option<String>,
}

/// What a caller says about an operation when it queues or starts it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActivitySpec {
    pub id: String,
    pub kind: String,
    pub subject: String,
    pub title: String,
}

impl ActivitySpec {
    pub fn new(
        id: impl Into<String>,
        kind: impl Into<String>,
        subject: impl Into<String>,
        title: impl Into<String>,
    ) -> Self {
        Self {
            id: id.into(),
            kind: kind.into(),
            subject: subject.into(),
            title: title.into(),
        }
    }
}

/// One progress report. It REPLACES the previous one whole: a report
/// without `line2` or without `done` / `total` clears them, so a stale
/// detail or bar never outlives the step it belonged to.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Progress {
    pub line1: Option<String>,
    pub line2: Option<String>,
    pub done: Option<u64>,
    pub total: Option<u64>,
}

impl Progress {
    /// A report that names the step.
    pub fn step(line1: impl Into<String>) -> Self {
        Self {
            line1: non_empty(line1.into()),
            ..Self::default()
        }
    }

    /// Adds what is happening now (a line of live output).
    pub fn detail(mut self, line2: impl Into<String>) -> Self {
        self.line2 = non_empty(line2.into());
        self
    }

    /// Adds a counter with its real total (draws a bar).
    pub fn of(mut self, done: u64, total: u64) -> Self {
        self.done = Some(done);
        self.total = Some(total);
        self
    }

    /// Adds a counter whose total is not known (no bar).
    pub fn count(mut self, done: u64) -> Self {
        self.done = Some(done);
        self.total = None;
        self
    }
}

fn non_empty(text: String) -> Option<String> {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        None
    } else if trimmed.len() == text.len() {
        Some(text)
    } else {
        Some(trimmed.to_string())
    }
}

/// `(done, total)` as stored: a zero total is no total, and `done` never
/// exceeds `total`.
fn normalize_counts(done: Option<u64>, total: Option<u64>) -> (Option<u64>, Option<u64>) {
    let total = total.filter(|t| *t > 0);
    let done = match (done, total) {
        (Some(d), Some(t)) => Some(d.min(t)),
        (d, _) => d,
    };
    (done, total)
}

/// Everything the GUI needs to draw the tray and the panel.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct ActivitySnapshot {
    /// Grows with every emitted or fetched snapshot; a consumer that holds
    /// two can tell which is newer.
    pub seq: u64,
    pub generated_at_ms: i64,
    /// Oldest start first.
    pub running: Vec<Activity>,
    /// In the order they will start (the order they were queued).
    pub queued: Vec<Activity>,
    /// Finished in the last hour, most recent first.
    pub recent: Vec<Activity>,
    /// Failures since the panel was last opened.
    pub unseen_failures: u32,
    /// "1 running, 3 queued", `None` when idle. Carried in the snapshot so
    /// the tray menu, the tooltip and the panel header show ONE wording
    /// (the GUI displays it; it does not rebuild it).
    pub counts_label: Option<String>,
}

impl ActivitySnapshot {
    /// The snapshot of a registry nothing has reported into.
    pub fn empty() -> Self {
        Self {
            seq: 0,
            generated_at_ms: 0,
            running: Vec::new(),
            queued: Vec::new(),
            recent: Vec::new(),
            unseen_failures: 0,
            counts_label: None,
        }
    }
}

// ---------------------------------------------------------------------------
// The state machine (pure: the clock is an argument)
// ---------------------------------------------------------------------------

/// The activities and their transitions. Every method returns whether it
/// changed anything, which is what decides whether a snapshot is emitted.
#[derive(Debug, Default)]
pub struct Book {
    /// In the order the activities were first queued or started.
    items: Vec<Activity>,
    unseen_failures: u32,
    seq: u64,
}

impl Book {
    pub fn new() -> Self {
        Self::default()
    }

    fn position(&self, id: &str) -> Option<usize> {
        self.items.iter().position(|a| a.id == id)
    }

    fn fresh(spec: ActivitySpec, status: ActivityStatus, now_ms: i64) -> Activity {
        Activity {
            id: spec.id,
            kind: spec.kind,
            subject: spec.subject,
            title: spec.title,
            status,
            line1: None,
            line2: None,
            done: None,
            total: None,
            queued_at_ms: now_ms,
            started_at_ms: (status == ActivityStatus::Running).then_some(now_ms),
            finished_at_ms: None,
            error: None,
        }
    }

    /// Registers an operation that is waiting to start. An id that is
    /// already queued or running is left alone (it keeps its place and its
    /// state); an id that finished earlier is queued again as a new run.
    pub fn queue(&mut self, spec: ActivitySpec, now_ms: i64) -> bool {
        match self.position(&spec.id) {
            Some(i) if !self.items[i].status.is_finished() => false,
            Some(i) => {
                self.items.remove(i);
                self.items
                    .push(Self::fresh(spec, ActivityStatus::Queued, now_ms));
                true
            }
            None => {
                self.items
                    .push(Self::fresh(spec, ActivityStatus::Queued, now_ms));
                true
            }
        }
    }

    /// Marks an operation running: a queued one starts now, an unknown or
    /// finished id becomes a new running activity. An id that is already
    /// running keeps its start time and its progress.
    pub fn start(&mut self, spec: ActivitySpec, now_ms: i64) -> bool {
        match self.position(&spec.id) {
            Some(i) if self.items[i].status == ActivityStatus::Running => false,
            Some(i) if self.items[i].status == ActivityStatus::Queued => {
                let item = &mut self.items[i];
                item.kind = spec.kind;
                item.subject = spec.subject;
                item.title = spec.title;
                item.status = ActivityStatus::Running;
                item.started_at_ms = Some(now_ms);
                true
            }
            Some(i) => {
                self.items.remove(i);
                self.items
                    .push(Self::fresh(spec, ActivityStatus::Running, now_ms));
                true
            }
            None => {
                self.items
                    .push(Self::fresh(spec, ActivityStatus::Running, now_ms));
                true
            }
        }
    }

    /// Replaces the progress of a RUNNING activity. A report for an id that
    /// is unknown, still queued or already finished is ignored: progress
    /// never starts or revives an operation.
    pub fn progress(&mut self, id: &str, progress: Progress) -> bool {
        let Some(i) = self.position(id) else {
            return false;
        };
        let item = &mut self.items[i];
        if item.status != ActivityStatus::Running {
            return false;
        }
        let (done, total) = normalize_counts(progress.done, progress.total);
        let line1 = progress.line1.and_then(non_empty);
        let line2 = progress.line2.and_then(non_empty);
        if item.line1 == line1 && item.line2 == line2 && item.done == done && item.total == total {
            return false;
        }
        item.line1 = line1;
        item.line2 = line2;
        item.done = done;
        item.total = total;
        true
    }

    /// Ends a queued or running activity: `None` = done, `Some(text)` =
    /// failed with that error. An id that is unknown or already finished is
    /// ignored (the first result stands).
    pub fn finish(&mut self, id: &str, error: Option<String>, now_ms: i64) -> bool {
        let Some(i) = self.position(id) else {
            return false;
        };
        let item = &mut self.items[i];
        if item.status.is_finished() {
            return false;
        }
        item.finished_at_ms = Some(now_ms);
        match error {
            None => {
                item.status = ActivityStatus::Done;
                item.error = None;
                // A finished bar is a full bar.
                if let Some(total) = item.total {
                    item.done = Some(total);
                }
            }
            Some(text) => {
                item.status = ActivityStatus::Failed;
                let text = text.trim();
                item.error = Some(if text.is_empty() {
                    "failed without an error message".to_string()
                } else if text.chars().count() > ERROR_MAX_CHARS {
                    let cut: String = text.chars().take(ERROR_MAX_CHARS).collect();
                    format!("{cut}…")
                } else {
                    text.to_string()
                });
                self.unseen_failures = self.unseen_failures.saturating_add(1);
            }
        }
        self.prune(now_ms);
        true
    }

    /// The user looked at the panel: failures are no longer "unseen".
    pub fn mark_seen(&mut self) -> bool {
        if self.unseen_failures == 0 {
            return false;
        }
        self.unseen_failures = 0;
        true
    }

    /// Drops finished activities older than [`RECENT_TTL_MS`], and the
    /// oldest ones beyond [`RECENT_MAX`]. Queued and running ones stay.
    pub fn prune(&mut self, now_ms: i64) -> bool {
        let before = self.items.len();
        self.items.retain(|a| match a.finished_at_ms {
            Some(at) if a.status.is_finished() => now_ms.saturating_sub(at) < RECENT_TTL_MS,
            _ => true,
        });
        let mut finished: Vec<i64> = self
            .items
            .iter()
            .filter(|a| a.status.is_finished())
            .filter_map(|a| a.finished_at_ms)
            .collect();
        if finished.len() > RECENT_MAX {
            finished.sort_unstable();
            // Everything finished before this instant goes; ties at the
            // cut-off are dropped oldest-inserted first.
            let cutoff = finished[finished.len() - RECENT_MAX];
            let mut extra = finished.len() - RECENT_MAX;
            self.items.retain(|a| {
                if !a.status.is_finished() || extra == 0 {
                    return true;
                }
                match a.finished_at_ms {
                    Some(at) if at <= cutoff => {
                        extra -= 1;
                        false
                    }
                    _ => true,
                }
            });
        }
        self.items.len() != before
    }

    /// The current state, expired items already dropped.
    pub fn snapshot(&mut self, now_ms: i64) -> ActivitySnapshot {
        self.prune(now_ms);
        self.seq += 1;
        let pick = |status: ActivityStatus| -> Vec<Activity> {
            self.items
                .iter()
                .filter(|a| a.status == status)
                .cloned()
                .collect()
        };
        let mut running = pick(ActivityStatus::Running);
        running.sort_by_key(|a| a.started_at_ms);
        let queued = pick(ActivityStatus::Queued);
        let mut recent: Vec<Activity> = self
            .items
            .iter()
            .filter(|a| a.status.is_finished())
            .cloned()
            .collect();
        recent.sort_by_key(|a| std::cmp::Reverse(a.finished_at_ms));
        ActivitySnapshot {
            seq: self.seq,
            generated_at_ms: now_ms,
            counts_label: tray_view::counts_label(running.len(), queued.len()),
            running,
            queued,
            recent,
            unseen_failures: self.unseen_failures,
        }
    }

    /// One activity by id, whatever its state.
    pub fn get(&self, id: &str) -> Option<&Activity> {
        self.position(id).map(|i| &self.items[i])
    }
}

/// What to do about a change, given when a snapshot was last emitted.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EmitDecision {
    /// Emit a snapshot now.
    Now,
    /// Too soon: emit once, this many milliseconds from now.
    Later(u64),
    /// A later emit is already scheduled and will carry this change too.
    AlreadyScheduled,
}

/// Limits emitted snapshots to one per [`EMIT_MIN_INTERVAL_MS`] without
/// ever losing the last change: a change that arrives too soon schedules
/// exactly one trailing emit. Pure.
#[derive(Debug, Default)]
pub struct Throttle {
    last_emit_ms: Option<i64>,
    scheduled: bool,
}

impl Throttle {
    /// A change happened at `now_ms`.
    pub fn on_change(&mut self, now_ms: i64) -> EmitDecision {
        if self.scheduled {
            return EmitDecision::AlreadyScheduled;
        }
        let since = match self.last_emit_ms {
            None => return self.emit_now(now_ms),
            // A clock that went backwards counts as "long ago".
            Some(last) if now_ms < last => return self.emit_now(now_ms),
            Some(last) => now_ms - last,
        };
        if since >= EMIT_MIN_INTERVAL_MS {
            return self.emit_now(now_ms);
        }
        self.scheduled = true;
        EmitDecision::Later((EMIT_MIN_INTERVAL_MS - since) as u64)
    }

    fn emit_now(&mut self, now_ms: i64) -> EmitDecision {
        self.last_emit_ms = Some(now_ms);
        EmitDecision::Now
    }

    /// The scheduled emit is happening at `now_ms`.
    pub fn on_scheduled_emit(&mut self, now_ms: i64) {
        self.scheduled = false;
        self.last_emit_ms = Some(now_ms);
    }
}

// ---------------------------------------------------------------------------
// The thread-safe registry
// ---------------------------------------------------------------------------

/// Receives every emitted snapshot. It must return quickly and must not
/// call back into the registry (hand the snapshot to a channel or a task).
pub type Emitter = Arc<dyn Fn(&ActivitySnapshot) + Send + Sync>;

struct Inner {
    book: Book,
    throttle: Throttle,
}

struct Shared {
    inner: Mutex<Inner>,
    emitter: RwLock<Option<Emitter>>,
    /// Held while a snapshot is taken AND handed to the emitter, so two
    /// threads can never deliver snapshots out of order.
    emit_gate: Mutex<()>,
}

/// The lock around a [`Book`], plus the emitter. Cheap to clone (a handle).
#[derive(Clone)]
pub struct Registry {
    shared: Arc<Shared>,
}

impl Default for Registry {
    fn default() -> Self {
        Self::new()
    }
}

fn now_ms() -> i64 {
    chrono::Utc::now().timestamp_millis()
}

impl Registry {
    pub fn new() -> Self {
        Self {
            shared: Arc::new(Shared {
                inner: Mutex::new(Inner {
                    book: Book::new(),
                    throttle: Throttle::default(),
                }),
                emitter: RwLock::new(None),
                emit_gate: Mutex::new(()),
            }),
        }
    }

    /// A thread that panicked while holding the lock must not take progress
    /// reporting down with it: the state is plain data, so a poisoned lock
    /// is simply used.
    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.shared
            .inner
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// Installs the one receiver of emitted snapshots (replacing any
    /// earlier one) and hands it the current state at once.
    pub fn set_emitter(&self, emitter: Emitter) {
        *self
            .shared
            .emitter
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(emitter);
        self.deliver();
    }

    /// Hands the current state to the emitter (named `deliver`, not
    /// `emit`: the GUI's event census reads every `.emit(` as a Tauri event).
    fn deliver(&self) {
        let emitter = self
            .shared
            .emitter
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clone();
        let Some(emitter) = emitter else { return };
        let _gate = self
            .shared
            .emit_gate
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let snapshot = self.lock().book.snapshot(now_ms());
        emitter(&snapshot);
    }

    /// Applies one transition and, if it changed anything, emits a
    /// snapshot now or schedules the one trailing emit.
    fn apply(&self, change: impl FnOnce(&mut Book, i64) -> bool) -> bool {
        let now = now_ms();
        let decision = {
            let mut inner = self.lock();
            if !change(&mut inner.book, now) {
                return false;
            }
            inner.throttle.on_change(now)
        };
        match decision {
            EmitDecision::Now => self.deliver(),
            EmitDecision::AlreadyScheduled => {}
            EmitDecision::Later(ms) => {
                let registry = self.clone();
                let spawned = std::thread::Builder::new()
                    .name("vct-activity-emit".to_string())
                    .spawn(move || {
                        std::thread::sleep(Duration::from_millis(ms));
                        registry.lock().throttle.on_scheduled_emit(now_ms());
                        registry.deliver();
                    });
                if let Err(e) = spawned {
                    // No thread to wait on: emit late rather than never.
                    tracing::warn!("[activity] could not schedule the trailing emit: {}", e);
                    self.lock().throttle.on_scheduled_emit(now_ms());
                    self.deliver();
                }
            }
        }
        true
    }

    /// See [`Book::queue`].
    pub fn queue(&self, spec: ActivitySpec) -> bool {
        self.apply(|book, now| book.queue(spec, now))
    }

    /// See [`Book::start`].
    pub fn start(&self, spec: ActivitySpec) -> bool {
        self.apply(|book, now| book.start(spec, now))
    }

    /// See [`Book::progress`].
    pub fn progress(&self, id: &str, progress: Progress) -> bool {
        self.apply(|book, _| book.progress(id, progress))
    }

    /// Ends the activity as done.
    pub fn finish_ok(&self, id: &str) -> bool {
        self.apply(|book, now| book.finish(id, None, now))
    }

    /// Ends the activity as failed with `error`.
    pub fn finish_err(&self, id: &str, error: impl std::fmt::Display) -> bool {
        let text = error.to_string();
        self.apply(|book, now| book.finish(id, Some(text), now))
    }

    /// Ends the activity from an operation's own `Result`.
    pub fn finish<T, E: std::fmt::Display>(&self, id: &str, result: &Result<T, E>) -> bool {
        match result {
            Ok(_) => self.finish_ok(id),
            Err(e) => self.finish_err(id, e),
        }
    }

    /// See [`Book::mark_seen`].
    pub fn mark_seen(&self) -> bool {
        self.apply(|book, _| book.mark_seen())
    }

    /// The current state (expired recent items dropped).
    pub fn snapshot(&self) -> ActivitySnapshot {
        self.lock().book.snapshot(now_ms())
    }

    /// One activity by id, or `None` when it is unknown or has expired.
    pub fn get(&self, id: &str) -> Option<Activity> {
        self.lock().book.get(id).cloned()
    }
}

// ---------------------------------------------------------------------------
// The process-wide registry: what callers use
// ---------------------------------------------------------------------------

/// The registry of this process.
pub fn global() -> &'static Registry {
    static GLOBAL: OnceLock<Registry> = OnceLock::new();
    GLOBAL.get_or_init(Registry::new)
}

/// Installs the receiver of emitted snapshots on the process registry.
pub fn set_emitter(emitter: impl Fn(&ActivitySnapshot) + Send + Sync + 'static) {
    global().set_emitter(Arc::new(emitter));
}

/// Registers an operation that waits for its turn. See [`Book::queue`].
pub fn queue(spec: ActivitySpec) -> bool {
    global().queue(spec)
}

/// Marks an operation running (queued before or not). See [`Book::start`].
pub fn start(spec: ActivitySpec) -> bool {
    global().start(spec)
}

/// Replaces a running operation's progress. See [`Book::progress`].
pub fn progress(id: &str, progress: Progress) -> bool {
    global().progress(id, progress)
}

/// Ends an operation as done.
pub fn finish_ok(id: &str) -> bool {
    global().finish_ok(id)
}

/// Ends an operation as failed with `error`.
pub fn finish_err(id: &str, error: impl std::fmt::Display) -> bool {
    global().finish_err(id, error)
}

/// Ends an operation from its own `Result`.
pub fn finish<T, E: std::fmt::Display>(id: &str, result: &Result<T, E>) -> bool {
    global().finish(id, result)
}

/// The current state of the process registry.
pub fn snapshot() -> ActivitySnapshot {
    global().snapshot()
}

/// One activity of the process registry by id.
pub fn get(id: &str) -> Option<Activity> {
    global().get(id)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    fn spec(id: &str) -> ActivitySpec {
        ActivitySpec::new(id, "code_graph_build", "Transcrypt", "Code graph")
    }

    fn status_of(book: &Book, id: &str) -> Option<ActivityStatus> {
        book.get(id).map(|a| a.status)
    }

    // ─── the state machine ──────────────────────────────────────────────

    #[test]
    fn queued_then_running_then_done() {
        let mut book = Book::new();
        assert!(book.queue(spec("a"), 1_000));
        let a = book.get("a").unwrap();
        assert_eq!(a.status, ActivityStatus::Queued);
        assert_eq!((a.queued_at_ms, a.started_at_ms), (1_000, None));

        assert!(book.start(spec("a"), 5_000));
        let a = book.get("a").unwrap();
        assert_eq!(a.status, ActivityStatus::Running);
        assert_eq!((a.queued_at_ms, a.started_at_ms), (1_000, Some(5_000)));

        assert!(book.finish("a", None, 9_000));
        let a = book.get("a").unwrap();
        assert_eq!(a.status, ActivityStatus::Done);
        assert_eq!(a.finished_at_ms, Some(9_000));
        assert_eq!(a.error, None);
    }

    #[test]
    fn running_then_failed_keeps_the_error_and_counts_it_unseen() {
        let mut book = Book::new();
        assert!(book.start(spec("a"), 1_000));
        assert!(book.finish("a", Some("  pull failed: 401  ".into()), 2_000));
        let a = book.get("a").unwrap();
        assert_eq!(a.status, ActivityStatus::Failed);
        assert_eq!(a.error.as_deref(), Some("pull failed: 401"));
        assert_eq!(book.snapshot(2_000).unseen_failures, 1);

        assert!(book.mark_seen());
        assert!(!book.mark_seen(), "nothing left to mark");
        assert_eq!(book.snapshot(2_000).unseen_failures, 0);
    }

    #[test]
    fn a_queued_item_can_fail_without_ever_starting() {
        let mut book = Book::new();
        book.queue(spec("a"), 1_000);
        assert!(book.finish("a", Some("cancelled".into()), 2_000));
        let a = book.get("a").unwrap();
        assert_eq!(a.status, ActivityStatus::Failed);
        assert_eq!(a.started_at_ms, None);
    }

    #[test]
    fn the_first_result_stands() {
        let mut book = Book::new();
        book.start(spec("a"), 1_000);
        assert!(book.finish("a", None, 2_000));
        assert!(!book.finish("a", Some("late error".into()), 3_000));
        assert_eq!(status_of(&book, "a"), Some(ActivityStatus::Done));
        assert_eq!(book.snapshot(3_000).unseen_failures, 0);
    }

    #[test]
    fn unknown_ids_change_nothing() {
        let mut book = Book::new();
        assert!(!book.progress("nope", Progress::step("x")));
        assert!(!book.finish("nope", None, 1));
        assert!(book.snapshot(1).running.is_empty());
    }

    #[test]
    fn progress_is_only_for_a_running_activity() {
        let mut book = Book::new();
        book.queue(spec("a"), 1_000);
        assert!(!book.progress("a", Progress::step("too early")));
        assert_eq!(book.get("a").unwrap().line1, None);

        book.start(spec("a"), 2_000);
        assert!(book.progress("a", Progress::step("Indexing")));
        book.finish("a", None, 3_000);
        assert!(!book.progress("a", Progress::step("too late")));
        assert_eq!(book.get("a").unwrap().line1.as_deref(), Some("Indexing"));
        assert_eq!(status_of(&book, "a"), Some(ActivityStatus::Done));
    }

    #[test]
    fn a_progress_report_replaces_the_previous_one_whole() {
        let mut book = Book::new();
        book.start(spec("a"), 1_000);
        assert!(book.progress(
            "a",
            Progress::step("Building image - step 3/9")
                .detail("Downloading torch")
                .of(3, 9)
        ));
        assert!(book.progress("a", Progress::step("Running setup step 1/2")));
        let a = book.get("a").unwrap();
        assert_eq!(a.line1.as_deref(), Some("Running setup step 1/2"));
        assert_eq!(a.line2, None, "the old detail must not outlive its step");
        assert_eq!((a.done, a.total), (None, None));
    }

    #[test]
    fn an_identical_report_is_not_a_change() {
        let mut book = Book::new();
        book.start(spec("a"), 1_000);
        let report = || Progress::step("Indexing").detail("src/a.rs").of(1, 10);
        assert!(book.progress("a", report()));
        assert!(!book.progress("a", report()));
    }

    #[test]
    fn done_never_exceeds_total_and_a_zero_total_is_no_total() {
        let mut book = Book::new();
        book.start(spec("a"), 1_000);
        book.progress("a", Progress::step("Indexing").of(12, 10));
        let a = book.get("a").unwrap();
        assert_eq!((a.done, a.total), (Some(10), Some(10)));

        book.progress("a", Progress::step("Indexing").of(7, 0));
        let a = book.get("a").unwrap();
        assert_eq!(
            (a.done, a.total),
            (Some(7), None),
            "a zero total draws no bar"
        );

        book.progress("a", Progress::step("Indexing").count(1_120));
        let a = book.get("a").unwrap();
        assert_eq!((a.done, a.total), (Some(1_120), None));
    }

    #[test]
    fn finishing_ok_fills_the_bar_and_failing_leaves_it_where_it_was() {
        let mut book = Book::new();
        book.start(spec("ok"), 1_000);
        book.progress("ok", Progress::step("Indexing").of(3, 10));
        book.finish("ok", None, 2_000);
        let a = book.get("ok").unwrap();
        assert_eq!((a.done, a.total), (Some(10), Some(10)));

        book.start(spec("ko"), 1_000);
        book.progress("ko", Progress::step("Indexing").of(3, 10));
        book.finish("ko", Some("boom".into()), 2_000);
        let a = book.get("ko").unwrap();
        assert_eq!((a.done, a.total), (Some(3), Some(10)));
    }

    #[test]
    fn empty_lines_are_stored_as_absent() {
        let mut book = Book::new();
        book.start(spec("a"), 1_000);
        book.progress("a", Progress::step("  ").detail(""));
        let a = book.get("a").unwrap();
        assert_eq!((a.line1.clone(), a.line2.clone()), (None, None));
    }

    #[test]
    fn queueing_or_starting_a_live_id_again_keeps_its_state() {
        let mut book = Book::new();
        book.start(spec("a"), 1_000);
        book.progress("a", Progress::step("Indexing").of(3, 10));
        assert!(!book.queue(spec("a"), 2_000), "running: not re-queued");
        assert!(
            !book.start(spec("a"), 3_000),
            "running: start time not reset"
        );
        let a = book.get("a").unwrap();
        assert_eq!(a.status, ActivityStatus::Running);
        assert_eq!(a.started_at_ms, Some(1_000));
        assert_eq!(a.done, Some(3));

        book.queue(spec("b"), 1_000);
        assert!(!book.queue(spec("b"), 2_000), "queued: keeps its place");
        assert_eq!(book.get("b").unwrap().queued_at_ms, 1_000);
    }

    #[test]
    fn a_finished_id_starts_a_new_run_in_place_of_the_old_one() {
        let mut book = Book::new();
        book.start(spec("a"), 1_000);
        book.progress("a", Progress::step("Indexing").of(3, 10));
        book.finish("a", Some("boom".into()), 2_000);

        assert!(book.start(spec("a"), 3_000));
        let snap = book.snapshot(3_000);
        assert_eq!(snap.running.len(), 1);
        assert!(
            snap.recent.is_empty(),
            "the old run is replaced, not duplicated"
        );
        let a = &snap.running[0];
        assert_eq!(a.started_at_ms, Some(3_000));
        assert_eq!(
            (a.line1.clone(), a.done, a.error.clone()),
            (None, None, None)
        );
    }

    #[test]
    fn a_long_error_is_cut() {
        let mut book = Book::new();
        book.start(spec("a"), 1_000);
        book.finish("a", Some("é".repeat(ERROR_MAX_CHARS + 50)), 2_000);
        let error = book.get("a").unwrap().error.clone().unwrap();
        assert_eq!(error.chars().count(), ERROR_MAX_CHARS + 1);
        assert!(error.ends_with('…'));

        book.start(spec("b"), 1_000);
        book.finish("b", Some("   ".into()), 2_000);
        assert_eq!(
            book.get("b").unwrap().error.as_deref(),
            Some("failed without an error message")
        );
    }

    // ─── the snapshot: order and expiry ─────────────────────────────────

    #[test]
    fn the_snapshot_sorts_each_list_the_way_the_panel_shows_it() {
        let mut book = Book::new();
        book.queue(spec("q1"), 100);
        book.queue(spec("q2"), 200);
        book.queue(spec("r-late"), 300);
        book.queue(spec("r-early"), 400);
        book.start(spec("r-early"), 1_000);
        book.start(spec("r-late"), 2_000);
        book.start(spec("old"), 500);
        book.finish("old", None, 3_000);
        book.start(spec("new"), 600);
        book.finish("new", Some("boom".into()), 4_000);

        let snap = book.snapshot(5_000);
        let ids = |list: &[Activity]| list.iter().map(|a| a.id.clone()).collect::<Vec<_>>();
        assert_eq!(ids(&snap.running), ["r-early", "r-late"]);
        assert_eq!(ids(&snap.queued), ["q1", "q2"]);
        assert_eq!(ids(&snap.recent), ["new", "old"]);
        assert_eq!(snap.generated_at_ms, 5_000);
        assert_eq!(snap.counts_label.as_deref(), Some("2 running, 2 queued"));
        assert_eq!(Book::new().snapshot(1).counts_label, None, "idle");
    }

    #[test]
    fn the_sequence_number_grows_with_every_snapshot() {
        let mut book = Book::new();
        let first = book.snapshot(1).seq;
        assert!(book.snapshot(2).seq > first);
    }

    #[test]
    fn finished_items_expire_after_an_hour_and_live_ones_never_do() {
        let mut book = Book::new();
        book.queue(spec("queued"), 0);
        book.start(spec("running"), 0);
        book.start(spec("done"), 0);
        book.finish("done", None, 10_000);
        book.start(spec("failed"), 0);
        book.finish("failed", Some("boom".into()), 20_000);

        let snap = book.snapshot(10_000 + RECENT_TTL_MS - 1);
        assert_eq!(snap.recent.len(), 2, "one millisecond before the hour");

        let snap = book.snapshot(10_000 + RECENT_TTL_MS);
        assert_eq!(snap.recent.len(), 1, "`done` is an hour old");
        assert_eq!(snap.recent[0].id, "failed");

        let snap = book.snapshot(20_000 + RECENT_TTL_MS * 10);
        assert!(snap.recent.is_empty());
        assert_eq!(snap.queued.len(), 1, "a queued item does not expire");
        assert_eq!(snap.running.len(), 1, "a running item does not expire");
        assert_eq!(
            snap.unseen_failures, 1,
            "an expired failure the user never looked at is still unseen"
        );
    }

    #[test]
    fn only_the_newest_finished_items_are_kept() {
        let mut book = Book::new();
        book.start(spec("live"), 0);
        for i in 0..(RECENT_MAX as i64 + 7) {
            let id = format!("job-{i}");
            book.start(spec(&id), i);
            book.finish(&id, None, 1_000 + i);
        }
        let snap = book.snapshot(2_000);
        assert_eq!(snap.recent.len(), RECENT_MAX);
        assert_eq!(snap.recent[0].id, format!("job-{}", RECENT_MAX + 6));
        assert_eq!(snap.recent.last().unwrap().id, "job-7");
        assert_eq!(snap.running.len(), 1);
    }

    #[test]
    fn items_finished_in_the_same_millisecond_are_still_capped() {
        let mut book = Book::new();
        for i in 0..(RECENT_MAX + 5) {
            let id = format!("job-{i}");
            book.start(spec(&id), 0);
            book.finish(&id, None, 1_000);
        }
        assert_eq!(book.snapshot(1_000).recent.len(), RECENT_MAX);
    }

    // ─── the throttle ───────────────────────────────────────────────────

    #[test]
    fn the_first_change_is_emitted_at_once() {
        let mut t = Throttle::default();
        assert_eq!(t.on_change(1_000), EmitDecision::Now);
    }

    #[test]
    fn a_burst_emits_once_now_and_once_later() {
        let mut t = Throttle::default();
        assert_eq!(t.on_change(1_000), EmitDecision::Now);
        assert_eq!(t.on_change(1_010), EmitDecision::Later(240));
        for now in [1_020, 1_100, 1_249] {
            assert_eq!(t.on_change(now), EmitDecision::AlreadyScheduled);
        }
        t.on_scheduled_emit(1_250);
        assert_eq!(t.on_change(1_260), EmitDecision::Later(240));
    }

    #[test]
    fn a_change_after_the_interval_is_emitted_at_once() {
        let mut t = Throttle::default();
        t.on_change(1_000);
        assert_eq!(t.on_change(1_000 + EMIT_MIN_INTERVAL_MS), EmitDecision::Now);
        assert_eq!(
            t.on_change(1_000 + EMIT_MIN_INTERVAL_MS + 1),
            EmitDecision::Later((EMIT_MIN_INTERVAL_MS - 1) as u64)
        );
    }

    #[test]
    fn at_most_four_emits_in_any_second_of_constant_changes() {
        let mut t = Throttle::default();
        let mut emits: Vec<i64> = Vec::new();
        let mut due: Option<i64> = None;
        // One change per millisecond for three seconds.
        for now in 0..3_000i64 {
            if due == Some(now) {
                t.on_scheduled_emit(now);
                emits.push(now);
                due = None;
            }
            match t.on_change(now) {
                EmitDecision::Now => emits.push(now),
                EmitDecision::Later(ms) => due = Some(now + ms as i64),
                EmitDecision::AlreadyScheduled => {}
            }
        }
        for window_start in 0..2_000i64 {
            let in_window = emits
                .iter()
                .filter(|at| **at >= window_start && **at < window_start + 1_000)
                .count();
            assert!(in_window <= 4, "{in_window} emits from {window_start} ms");
        }
        assert!(
            emits.len() >= 11,
            "the limit must not starve the stream: {emits:?}"
        );
    }

    #[test]
    fn a_clock_that_goes_backwards_does_not_block_emits() {
        let mut t = Throttle::default();
        t.on_change(10_000);
        assert_eq!(t.on_change(2_000), EmitDecision::Now);
    }

    // ─── the registry: lock + emitter ───────────────────────────────────

    fn counting_registry() -> (
        Registry,
        Arc<AtomicUsize>,
        Arc<Mutex<Option<ActivitySnapshot>>>,
    ) {
        let registry = Registry::new();
        let count = Arc::new(AtomicUsize::new(0));
        let last = Arc::new(Mutex::new(None));
        let (c, l) = (count.clone(), last.clone());
        registry.set_emitter(Arc::new(move |snap: &ActivitySnapshot| {
            c.fetch_add(1, Ordering::SeqCst);
            *l.lock().unwrap() = Some(snap.clone());
        }));
        (registry, count, last)
    }

    #[test]
    fn installing_the_emitter_delivers_the_current_state() {
        let registry = Registry::new();
        registry.start(spec("a"));
        let last = Arc::new(Mutex::new(None));
        let l = last.clone();
        registry.set_emitter(Arc::new(move |snap: &ActivitySnapshot| {
            *l.lock().unwrap() = Some(snap.clone());
        }));
        let snap = last.lock().unwrap().clone().expect("emitted on install");
        assert_eq!(snap.running.len(), 1);
    }

    #[test]
    fn a_burst_reaches_the_emitter_a_few_times_and_the_last_state_arrives() {
        let (registry, count, last) = counting_registry();
        registry.start(spec("a"));
        for i in 0..200u64 {
            registry.progress("a", Progress::step("Indexing").of(i, 200));
        }
        registry.finish_ok("a");
        // The trailing emit is due within one interval.
        std::thread::sleep(Duration::from_millis(3 * EMIT_MIN_INTERVAL_MS as u64));
        let emitted = count.load(Ordering::SeqCst);
        assert!(
            emitted <= 6,
            "202 changes must not produce {emitted} events"
        );
        let snap = last.lock().unwrap().clone().expect("something was emitted");
        assert!(snap.running.is_empty(), "the final state must be delivered");
        assert_eq!(snap.recent.len(), 1);
        assert_eq!(snap.recent[0].status, ActivityStatus::Done);
    }

    #[test]
    fn a_call_that_changes_nothing_emits_nothing() {
        let (registry, count, _last) = counting_registry();
        let before = count.load(Ordering::SeqCst);
        assert!(!registry.progress("unknown", Progress::step("x")));
        assert!(!registry.finish_ok("unknown"));
        assert!(!registry.mark_seen());
        std::thread::sleep(Duration::from_millis(2 * EMIT_MIN_INTERVAL_MS as u64));
        assert_eq!(count.load(Ordering::SeqCst), before);
    }

    #[test]
    fn finish_reads_an_operations_own_result() {
        let registry = Registry::new();
        registry.start(spec("ok"));
        registry.start(spec("ko"));
        assert!(registry.finish("ok", &Ok::<(), String>(())));
        assert!(registry.finish("ko", &Err::<(), String>("exit 1".into())));
        assert_eq!(registry.get("ok").unwrap().status, ActivityStatus::Done);
        let ko = registry.get("ko").unwrap();
        assert_eq!(ko.status, ActivityStatus::Failed);
        assert_eq!(ko.error.as_deref(), Some("exit 1"));
    }

    #[test]
    fn a_poisoned_lock_does_not_stop_reporting() {
        let registry = Registry::new();
        registry.start(spec("a"));
        let poisoner = registry.clone();
        let _ = std::thread::spawn(move || {
            let _guard = poisoner.shared.inner.lock().unwrap();
            panic!("poison the registry lock");
        })
        .join();
        assert!(registry.shared.inner.is_poisoned());

        assert!(registry.progress("a", Progress::step("still reporting")));
        assert!(registry.finish_ok("a"));
        assert_eq!(registry.snapshot().recent.len(), 1);
    }

    #[test]
    fn the_snapshot_serialises_to_the_gui_shape() {
        let mut book = Book::new();
        book.start(spec("a"), 1_000);
        book.progress("a", Progress::step("Indexing").detail("src/a.rs").of(1, 10));
        let json = serde_json::to_value(book.snapshot(2_000)).unwrap();
        assert_eq!(
            json["running"][0],
            serde_json::json!({
                "id": "a",
                "kind": "code_graph_build",
                "subject": "Transcrypt",
                "title": "Code graph",
                "status": "running",
                "line1": "Indexing",
                "line2": "src/a.rs",
                "done": 1,
                "total": 10,
                "queued_at_ms": 1_000,
                "started_at_ms": 1_000,
                "finished_at_ms": null,
                "error": null,
            })
        );
        assert_eq!(json["unseen_failures"], 0);
        assert_eq!(json["counts_label"], "1 running");
        assert_eq!(json["generated_at_ms"], 2_000);
        assert!(json["queued"].as_array().unwrap().is_empty());
        assert!(json["recent"].as_array().unwrap().is_empty());
    }
}
