// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! "Update all" as ONE activity.
//!
//! The launcher's Update all (the Projects page button and the pop-up after
//! an orchestrator update) runs the bundle update of each chosen project,
//! one after the other. Each project's update is its own activity
//! (`update_bundle:<project id>`); this module is the run AROUND them:
//!
//! - line 1: `Updating projects - 2 / 5` with a real bar (finished projects
//!   of chosen projects),
//! - line 2: the project being updated and the step it is in
//!   (`MyProject - copying files`),
//! - the end: done, done with a warning (some projects failed, others were
//!   updated) or failed (no project was updated).
//!
//! The chosen projects that have not started yet are the run's QUEUE: the
//! command registers each one's own activity as queued
//! ([`RunHandle::queue`]), the project's update turns it into a running one
//! when its turn comes, and whatever is still queued when the run passes
//! over a project or ends is withdrawn ([`RunHandle::not_run`], the end of
//! the run) — so the panel lists what is waiting and never keeps a project
//! that will not be updated.
//!
//! [`UpdateAllRun`] is the pure state; [`Tracker`] holds the one live run
//! and writes it to an activity registry. The launcher's command owns a
//! [`RunHandle`]; the per-project update reports its steps through
//! [`Tracker::step`] without knowing whether an Update all is running.
//!
//! The GUI reads the same activity: `UPDATE_ALL_ACTIVITY_ID` in
//! `launcher/src/lib/components/update-all-progress.ts` must match
//! [`ACTIVITY_ID`].

use std::sync::{Mutex, MutexGuard, OnceLock};

use super::{ActivityGuard, ActivitySpec, Progress, Registry};

/// The id of the Update all activity (one run at a time: the command is
/// single-flight).
pub const ACTIVITY_ID: &str = "update_all";
pub const ACTIVITY_KIND: &str = "update_all";
pub const ACTIVITY_TITLE: &str = "Update all";
/// The activity's subject: it works on the chosen projects as a group.
pub const ACTIVITY_SUBJECT: &str = "Projects";

/// How one project of the run ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProjectResult {
    /// Its bundle update returned Ok.
    Succeeded,
    /// Its bundle update returned an error.
    Failed,
    /// Nothing to do for it (the orchestrator root, already current).
    AlreadyCurrent,
    /// Never reached: the run stopped at an earlier failure.
    NotReached,
}

/// How the whole run ended.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RunOutcome {
    /// No project failed.
    Ok,
    /// Some projects failed and at least one was updated: the text names
    /// them.
    Warning(String),
    /// Projects failed and none was updated.
    Failed(String),
}

/// The state of one Update all run. Pure.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UpdateAllRun {
    /// The chosen projects (the bar's total).
    total: u64,
    finished: u64,
    succeeded: u64,
    not_reached: u64,
    /// Names of the projects whose update failed, in run order.
    failed: Vec<String>,
    /// `(project id, project name)` of the project being updated.
    current: Option<(String, String)>,
    /// The step that project's update is in.
    step: Option<String>,
}

impl UpdateAllRun {
    pub fn new(total: u64) -> Self {
        Self {
            total,
            finished: 0,
            succeeded: 0,
            not_reached: 0,
            failed: Vec::new(),
            current: None,
            step: None,
        }
    }

    /// The update of `project_name` begins.
    pub fn project_started(&mut self, project_id: &str, project_name: &str) {
        self.current = Some((project_id.to_string(), project_name.to_string()));
        self.step = None;
    }

    /// The project being updated reached `step`. Returns whether anything
    /// changed: a step of a project that is not the current one is ignored
    /// (a single project's "Update bundle" click during the run, or none).
    pub fn step(&mut self, project_id: &str, step: &str) -> bool {
        let is_current = self
            .current
            .as_ref()
            .is_some_and(|(id, _)| id == project_id);
        let step = step.trim();
        if !is_current || step.is_empty() || self.step.as_deref() == Some(step) {
            return false;
        }
        self.step = Some(step.to_string());
        true
    }

    /// One project of the run is over (updated, failed, or passed over).
    pub fn project_finished(&mut self, project_name: &str, result: ProjectResult) {
        self.finished = (self.finished + 1).min(self.total);
        match result {
            ProjectResult::Succeeded => self.succeeded += 1,
            ProjectResult::Failed => self.failed.push(project_name.to_string()),
            ProjectResult::AlreadyCurrent => {}
            ProjectResult::NotReached => self.not_reached += 1,
        }
        self.current = None;
        self.step = None;
    }

    /// `Updating projects - 2 / 5`.
    pub fn line1(&self) -> String {
        format!("Updating projects - {} / {}", self.finished, self.total)
    }

    /// `MyProject - copying files`; the name alone before its first step;
    /// `None` between two projects.
    pub fn line2(&self) -> Option<String> {
        let (_, name) = self.current.as_ref()?;
        Some(match &self.step {
            Some(step) => format!("{name} - {step}"),
            None => name.clone(),
        })
    }

    /// The run as an activity progress report: the two lines and the bar.
    pub fn to_activity(&self) -> Progress {
        let mut report = Progress::step(self.line1()).of(self.finished, self.total);
        if let Some(line2) = self.line2() {
            report = report.detail(line2);
        }
        report
    }

    /// How the run ended, from what its projects did.
    pub fn outcome(&self) -> RunOutcome {
        if self.failed.is_empty() {
            return RunOutcome::Ok;
        }
        let mut text = format!(
            "{} of {} {} failed: {}",
            self.failed.len(),
            self.total,
            if self.total == 1 {
                "project"
            } else {
                "projects"
            },
            self.failed.join(", ")
        );
        if self.not_reached > 0 {
            text.push_str(&format!(
                " ({} not updated: the run stopped at the first failure)",
                self.not_reached
            ));
        }
        if self.succeeded > 0 {
            RunOutcome::Warning(text)
        } else {
            RunOutcome::Failed(text)
        }
    }
}

/// The one live Update all run of a registry.
pub struct Tracker {
    registry: Registry,
    live: Mutex<Option<UpdateAllRun>>,
}

impl Tracker {
    pub fn new(registry: Registry) -> Self {
        Self {
            registry,
            live: Mutex::new(None),
        }
    }

    fn live(&self) -> MutexGuard<'_, Option<UpdateAllRun>> {
        self.live.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Begin a run over `total` chosen projects. `None` when there is
    /// nothing to show: no project, or a run is already being shown (the
    /// command is single-flight, so that second run is being refused).
    pub fn begin(&self, total: u64) -> Option<RunHandle<'_>> {
        if total == 0 {
            return None;
        }
        let guard = ActivityGuard::start_in(
            &self.registry,
            ActivitySpec::new(ACTIVITY_ID, ACTIVITY_KIND, ACTIVITY_SUBJECT, ACTIVITY_TITLE),
        );
        if !guard.owns_run() {
            return None;
        }
        let run = UpdateAllRun::new(total);
        guard.progress(run.to_activity());
        *self.live() = Some(run);
        Some(RunHandle {
            tracker: self,
            guard: Some(guard),
            queued: Mutex::new(Vec::new()),
        })
    }

    /// A project's bundle update reached `step`. A no-op unless an Update
    /// all run is live AND that project is the one it is updating.
    pub fn step(&self, project_id: &str, step: &str) -> bool {
        let report = {
            let mut live = self.live();
            let Some(run) = live.as_mut() else {
                return false;
            };
            if !run.step(project_id, step) {
                return false;
            }
            run.to_activity()
        };
        self.registry.progress(ACTIVITY_ID, report)
    }

    fn update(&self, change: impl FnOnce(&mut UpdateAllRun)) {
        let report = {
            let mut live = self.live();
            let Some(run) = live.as_mut() else { return };
            change(run);
            run.to_activity()
        };
        self.registry.progress(ACTIVITY_ID, report);
    }
}

/// The running Update all, owned by the command that runs it. Dropped
/// without [`RunHandle::finish`] (an early return, a cancelled command, a
/// panic) the activity ends as failed "interrupted".
#[must_use = "dropping the handle at once ends the Update all activity as interrupted"]
pub struct RunHandle<'a> {
    tracker: &'a Tracker,
    guard: Option<ActivityGuard>,
    /// Ids of the per-project activities this run queued.
    queued: Mutex<Vec<String>>,
}

impl RunHandle<'_> {
    /// A chosen project waits for its turn: its own activity (`spec`) is
    /// listed as queued. An id that is already queued or running (a single
    /// "Update bundle" still in progress) is left alone and is not this
    /// run's to withdraw.
    pub fn queue(&self, spec: ActivitySpec) {
        let id = spec.id.clone();
        if self.tracker.registry.queue(spec) {
            self.queued
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .push(id);
        }
    }

    /// The run passed over a project without updating it (not reached, or
    /// nothing to do): its queued activity is withdrawn.
    pub fn not_run(&self, activity_id: &str) {
        let mut queued = self.queued.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(i) = queued.iter().position(|id| id == activity_id) {
            queued.remove(i);
            self.tracker.registry.withdraw(activity_id);
        }
    }

    /// Withdraws what this run queued and never started. Only a QUEUED
    /// activity is withdrawn, so one that ran is untouched.
    fn withdraw_queued(&self) {
        let queued = std::mem::take(&mut *self.queued.lock().unwrap_or_else(|e| e.into_inner()));
        for id in queued {
            self.tracker.registry.withdraw(&id);
        }
    }

    pub fn project_started(&self, project_id: &str, project_name: &str) {
        self.tracker
            .update(|run| run.project_started(project_id, project_name));
    }

    pub fn project_finished(&self, project_name: &str, result: ProjectResult) {
        self.tracker
            .update(|run| run.project_finished(project_name, result));
    }

    /// The run is over: end the activity as done, done with a warning or
    /// failed, from what its projects did. Returns that outcome.
    pub fn finish(mut self) -> RunOutcome {
        self.withdraw_queued();
        let outcome = self
            .tracker
            .live()
            .take()
            .map(|run| run.outcome())
            .unwrap_or(RunOutcome::Ok);
        if let Some(guard) = self.guard.take() {
            match &outcome {
                RunOutcome::Ok => guard.finish_ok(),
                RunOutcome::Warning(text) => guard.finish_warn(text),
                RunOutcome::Failed(text) => guard.finish_err(text),
            };
        }
        outcome
    }
}

impl Drop for RunHandle<'_> {
    fn drop(&mut self) {
        // The guard (if `finish` did not take it) ends the activity as
        // interrupted when it drops with this handle; nothing it queued
        // stays listed as waiting for a run that is gone.
        if self.guard.is_some() {
            self.withdraw_queued();
            self.tracker.live().take();
        }
    }
}

/// The tracker of the process registry: what the launcher uses.
pub fn global() -> &'static Tracker {
    static GLOBAL: OnceLock<Tracker> = OnceLock::new();
    GLOBAL.get_or_init(|| Tracker::new(super::global().clone()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::activity::{ActivityStatus, INTERRUPTED};

    // ─── the pure run ───────────────────────────────────────────────────

    #[test]
    fn the_lines_follow_the_run() {
        let mut run = UpdateAllRun::new(3);
        assert_eq!(run.line1(), "Updating projects - 0 / 3");
        assert_eq!(run.line2(), None);

        run.project_started("p1", "Alpha");
        assert_eq!(run.line2().as_deref(), Some("Alpha"));
        assert!(run.step("p1", " copying files "));
        assert_eq!(run.line2().as_deref(), Some("Alpha - copying files"));
        assert!(
            !run.step("p1", "copying files"),
            "the same step is no change"
        );

        run.project_finished("Alpha", ProjectResult::Succeeded);
        assert_eq!(run.line1(), "Updating projects - 1 / 3");
        assert_eq!(run.line2(), None, "between two projects there is no line 2");

        run.project_started("p2", "Beta");
        assert_eq!(
            run.line2().as_deref(),
            Some("Beta"),
            "the previous project's step is not carried over"
        );
    }

    #[test]
    fn the_bar_counts_finished_projects_of_chosen_projects() {
        let mut run = UpdateAllRun::new(4);
        run.project_started("p1", "Alpha");
        let report = run.to_activity();
        assert_eq!((report.done, report.total), (Some(0), Some(4)));
        run.project_finished("Alpha", ProjectResult::Succeeded);
        run.project_finished("Root", ProjectResult::AlreadyCurrent);
        run.project_started("p3", "Gamma");
        run.step("p3", "checking collection schemas");
        let report = run.to_activity();
        assert_eq!((report.done, report.total), (Some(2), Some(4)));
        assert_eq!(report.line1.as_deref(), Some("Updating projects - 2 / 4"));
        assert_eq!(
            report.line2.as_deref(),
            Some("Gamma - checking collection schemas")
        );
        // More finishes than projects never overfill the bar.
        for _ in 0..5 {
            run.project_finished("x", ProjectResult::Succeeded);
        }
        assert_eq!(run.to_activity().done, Some(4));
    }

    #[test]
    fn a_step_of_another_project_is_ignored() {
        let mut run = UpdateAllRun::new(2);
        assert!(!run.step("p1", "copying files"), "no project is running");
        run.project_started("p1", "Alpha");
        assert!(!run.step("other", "copying files"));
        assert!(!run.step("p1", "  "));
        assert_eq!(run.line2().as_deref(), Some("Alpha"));
    }

    #[test]
    fn the_outcome_is_ok_warning_or_failed() {
        let mut ok = UpdateAllRun::new(2);
        ok.project_finished("Alpha", ProjectResult::Succeeded);
        ok.project_finished("Root", ProjectResult::AlreadyCurrent);
        assert_eq!(ok.outcome(), RunOutcome::Ok);

        let mut some = UpdateAllRun::new(3);
        some.project_finished("Alpha", ProjectResult::Succeeded);
        some.project_finished("Beta", ProjectResult::Failed);
        some.project_finished("Gamma", ProjectResult::Failed);
        assert_eq!(
            some.outcome(),
            RunOutcome::Warning("2 of 3 projects failed: Beta, Gamma".into())
        );

        let mut stopped = UpdateAllRun::new(3);
        stopped.project_finished("Alpha", ProjectResult::Failed);
        stopped.project_finished("Beta", ProjectResult::NotReached);
        stopped.project_finished("Gamma", ProjectResult::NotReached);
        assert_eq!(
            stopped.outcome(),
            RunOutcome::Failed(
                "1 of 3 projects failed: Alpha (2 not updated: the run stopped at the first \
                 failure)"
                    .into()
            )
        );

        let mut one = UpdateAllRun::new(1);
        one.project_finished("Solo", ProjectResult::Failed);
        assert_eq!(
            one.outcome(),
            RunOutcome::Failed("1 of 1 project failed: Solo".into())
        );
    }

    // ─── the tracker: the run as an activity ────────────────────────────

    fn tracker() -> (Registry, Tracker) {
        let registry = Registry::new();
        (registry.clone(), Tracker::new(registry))
    }

    #[test]
    fn a_run_is_one_running_activity_with_the_two_lines_and_the_bar() {
        let (registry, tracker) = tracker();
        let run = tracker.begin(2).expect("a run over two projects");
        let a = registry.get(ACTIVITY_ID).unwrap();
        assert_eq!(a.status, ActivityStatus::Running);
        assert_eq!(
            (a.kind.as_str(), a.title.as_str()),
            ("update_all", "Update all")
        );
        assert_eq!(a.line1.as_deref(), Some("Updating projects - 0 / 2"));
        assert_eq!((a.done, a.total), (Some(0), Some(2)));

        run.project_started("p1", "Alpha");
        assert!(tracker.step("p1", "copying files"));
        let a = registry.get(ACTIVITY_ID).unwrap();
        assert_eq!(a.line2.as_deref(), Some("Alpha - copying files"));

        run.project_finished("Alpha", ProjectResult::Succeeded);
        let a = registry.get(ACTIVITY_ID).unwrap();
        assert_eq!(a.line1.as_deref(), Some("Updating projects - 1 / 2"));
        assert_eq!((a.done, a.total, a.line2), (Some(1), Some(2), None));

        run.project_started("p2", "Beta");
        run.project_finished("Beta", ProjectResult::Succeeded);
        assert_eq!(run.finish(), RunOutcome::Ok);
        let a = registry.get(ACTIVITY_ID).unwrap();
        assert_eq!(a.status, ActivityStatus::Done);
        assert_eq!((a.done, a.total), (Some(2), Some(2)));
        assert!(!tracker.step("p2", "late"), "no run is live any more");
    }

    #[test]
    fn some_failed_projects_end_the_run_with_a_warning_and_all_failed_as_failed() {
        let (registry, tracker) = tracker();
        let run = tracker.begin(2).unwrap();
        run.project_finished("Alpha", ProjectResult::Succeeded);
        run.project_finished("Beta", ProjectResult::Failed);
        assert!(matches!(run.finish(), RunOutcome::Warning(_)));
        let a = registry.get(ACTIVITY_ID).unwrap();
        assert_eq!(a.status, ActivityStatus::Warning);
        assert_eq!(a.warning.as_deref(), Some("1 of 2 projects failed: Beta"));
        assert_eq!(registry.snapshot().unseen_failures, 0, "amber, not red");

        // A new run takes the finished one's place.
        let run = tracker.begin(1).unwrap();
        run.project_finished("Alpha", ProjectResult::Failed);
        assert!(matches!(run.finish(), RunOutcome::Failed(_)));
        let a = registry.get(ACTIVITY_ID).unwrap();
        assert_eq!(a.status, ActivityStatus::Failed);
        assert_eq!(a.error.as_deref(), Some("1 of 1 project failed: Alpha"));
    }

    fn project(id: &str, name: &str) -> ActivitySpec {
        ActivitySpec::new(
            format!("update_bundle:{id}"),
            "update_bundle",
            name,
            "Update bundle",
        )
    }

    fn queued_ids(registry: &Registry) -> Vec<String> {
        registry
            .snapshot()
            .queued
            .into_iter()
            .map(|a| a.id)
            .collect()
    }

    #[test]
    fn the_projects_not_started_yet_are_the_queue_of_the_run() {
        let (registry, tracker) = tracker();
        let run = tracker.begin(3).unwrap();
        for (id, name) in [("p1", "Alpha"), ("p2", "Beta"), ("p3", "Gamma")] {
            run.queue(project(id, name));
        }
        assert_eq!(
            queued_ids(&registry),
            ["update_bundle:p1", "update_bundle:p2", "update_bundle:p3"]
        );
        assert_eq!(
            registry.snapshot().counts_label.as_deref(),
            Some("1 running, 3 queued")
        );

        // The project's own update starts its activity: it leaves the queue.
        registry.start(project("p1", "Alpha"));
        assert_eq!(
            queued_ids(&registry),
            ["update_bundle:p2", "update_bundle:p3"]
        );
        registry.finish_ok("update_bundle:p1");

        // Passed over (already current): withdrawn, not shown as done.
        run.not_run("update_bundle:p2");
        assert_eq!(queued_ids(&registry), ["update_bundle:p3"]);
        assert!(registry.get("update_bundle:p2").is_none());

        // The run ends with a project never started: nothing stays queued,
        // and what ran keeps its result.
        run.finish();
        assert!(queued_ids(&registry).is_empty());
        assert!(registry.get("update_bundle:p3").is_none());
        assert_eq!(
            registry.get("update_bundle:p1").unwrap().status,
            ActivityStatus::Done
        );
    }

    #[test]
    fn a_dropped_run_leaves_nothing_queued() {
        let (registry, tracker) = tracker();
        {
            let run = tracker.begin(2).unwrap();
            run.queue(project("p1", "Alpha"));
            run.queue(project("p2", "Beta"));
        }
        assert!(queued_ids(&registry).is_empty());
    }

    #[test]
    fn a_project_already_being_updated_is_not_the_runs_to_queue_or_withdraw() {
        let (registry, tracker) = tracker();
        registry.start(project("p1", "Alpha"));
        let run = tracker.begin(1).unwrap();
        run.queue(project("p1", "Alpha"));
        run.not_run("update_bundle:p1");
        run.finish();
        assert_eq!(
            registry.get("update_bundle:p1").unwrap().status,
            ActivityStatus::Running
        );
    }

    #[test]
    fn a_run_without_projects_is_not_an_activity() {
        let (registry, tracker) = tracker();
        assert!(tracker.begin(0).is_none());
        assert!(registry.get(ACTIVITY_ID).is_none());
    }

    #[test]
    fn a_dropped_run_is_interrupted_and_leaves_no_live_run() {
        let (registry, tracker) = tracker();
        {
            let run = tracker.begin(3).unwrap();
            run.project_started("p1", "Alpha");
        }
        let a = registry.get(ACTIVITY_ID).unwrap();
        assert_eq!(a.status, ActivityStatus::Failed);
        assert_eq!(a.error.as_deref(), Some(INTERRUPTED));
        assert!(!tracker.step("p1", "copying files"));
        assert!(tracker.begin(1).is_some(), "the next run starts normally");
    }

    #[test]
    fn a_second_run_while_one_is_shown_changes_nothing() {
        let (registry, tracker) = tracker();
        let first = tracker.begin(2).unwrap();
        first.project_started("p1", "Alpha");
        assert!(tracker.begin(5).is_none());
        let a = registry.get(ACTIVITY_ID).unwrap();
        assert_eq!(a.status, ActivityStatus::Running);
        assert_eq!(a.total, Some(2), "the first run's state stands");
        assert!(tracker.step("p1", "copying files"));
        first.finish();
    }

    #[test]
    fn a_step_outside_an_update_all_run_is_a_no_op() {
        let (registry, tracker) = tracker();
        assert!(!tracker.step("p1", "copying files"));
        assert!(registry.get(ACTIVITY_ID).is_none());
    }
}
