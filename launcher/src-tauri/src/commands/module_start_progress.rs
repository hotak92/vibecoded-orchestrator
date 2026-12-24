// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// module_start_progress — what a module START tells the user while it runs.
//
// A start (the automatic one after an install, or the tile's Start button)
// goes through a few moments that are known before it begins: bring vct-hub
// up, wait for it, start the container, download the default weights. Which
// of them a given start has depends on the module (global or per-project,
// with or without default weights), so the count on line 1 is the count of
// THIS start's steps — never a fixed number that includes steps that will
// not run.
//
// The start code in `module_service` only says what it is doing
// ([`StartEvent`]); the text is decided here ([`start_event_lines`], pure)
// and sent through the ONE exit of module progress
// (`installer_engine::emit_progress_lines`: activity registry + the
// `module://install-progress` event the tile draws).
//
// Kept out of `module_service.rs` / `installer_engine.rs` on purpose: both
// are past the size where new logic gets its own module.

use tauri::AppHandle;

use crate::installer_engine::{emit_progress_lines, ImageProgress, InstallStage, ProgressLines};

/// One moment of a module start.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum StartStep {
    /// vct-hub is brought up for the module. `restarting`: a running hub
    /// bound to loopback is stopped and started again so the container can
    /// reach it; otherwise the hub is only checked / started.
    Hub { restarting: bool },
    /// Polling the hub's health route until it listens.
    WaitForHub,
    /// The container is created and started (per-project: by the launcher;
    /// global: by the hub, which answers when the container is up).
    Container,
    /// The module's default weights are being downloaded.
    Weights,
}

impl StartStep {
    /// Line 2: what the start is doing in this step.
    pub(crate) fn label(self) -> &'static str {
        match self {
            StartStep::Hub { restarting: true } => "Restarting vct-hub",
            StartStep::Hub { restarting: false } => "Checking vct-hub",
            StartStep::WaitForHub => "Waiting for vct-hub to answer",
            StartStep::Container => "Starting container",
            StartStep::Weights => "Downloading default weights",
        }
    }

    /// The step's place in a plan, whatever its flags say.
    fn slot(self) -> u8 {
        match self {
            StartStep::Hub { .. } => 0,
            StartStep::WaitForHub => 1,
            StartStep::Container => 2,
            StartStep::Weights => 3,
        }
    }
}

/// The steps one start goes through, in order. Known before it begins.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct StartPlan {
    steps: Vec<StartStep>,
}

impl StartPlan {
    /// * `global` — the container is started by vct-hub (a global-scope
    ///   module), so the hub is brought up and awaited first.
    /// * `downloads_weights` — the default-weights download follows the
    ///   start.
    pub(crate) fn new(global: bool, downloads_weights: bool) -> Self {
        let mut steps = Vec::new();
        if global {
            steps.push(StartStep::Hub { restarting: false });
            steps.push(StartStep::WaitForHub);
        }
        steps.push(StartStep::Container);
        if downloads_weights {
            steps.push(StartStep::Weights);
        }
        StartPlan { steps }
    }

    /// `(n, total)` for a step of this plan (1-based), `None` for a step
    /// the plan does not have.
    pub(crate) fn position(&self, step: StartStep) -> Option<(u64, u64)> {
        let index = self.steps.iter().position(|s| s.slot() == step.slot())?;
        Some((index as u64 + 1, self.steps.len() as u64))
    }
}

/// What a running start reports.
#[derive(Debug, Clone, Copy)]
pub(crate) enum StartEvent<'a> {
    /// The start entered this step.
    Step(StartStep),
    /// The start is bringing the module's image onto the machine first (a
    /// pull of an image that left the local store, a rebuild of a missing
    /// bundled image): the image work's own report.
    Image(ImageProgress<'a>),
}

/// Receives a start's events. `&silent` when nobody is listening.
pub(crate) type StartReporter<'a> = &'a (dyn Fn(StartEvent<'_>) + Send + Sync);

/// The reporter of a start nobody watches (resume at boot, auto-retry).
pub(crate) fn silent(_: StartEvent<'_>) {}

/// One start report in the two-line shape, with the stage the tile gets.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct StartLines {
    pub line1: String,
    pub line2: Option<String>,
    pub done: Option<u64>,
    pub total: Option<u64>,
}

/// The text of one start STEP. Pure.
///
/// A step of a plan with several steps: `Starting module - step 2/4` on
/// line 1, the step on line 2, `2/4` as the bar. A plan with one step has
/// nothing to count: `Starting module` and no bar. A step the plan does not
/// have (a caller error) is shown without a count rather than with a wrong
/// one.
pub(crate) fn start_step_lines(plan: &StartPlan, step: StartStep) -> StartLines {
    match plan.position(step) {
        Some((n, total)) if total > 1 => StartLines {
            line1: format!("Starting module - step {n}/{total}"),
            line2: Some(step.label().to_string()),
            done: Some(n),
            total: Some(total),
        },
        _ => StartLines {
            line1: "Starting module".to_string(),
            line2: Some(step.label().to_string()),
            done: None,
            total: None,
        },
    }
}

/// Register a module start as a running activity and return its guard. The
/// id is the module's own (`installer_engine::module_activity_id`), so a
/// start that follows an install continues in the same row of the activity
/// panel. The caller ends it with the guard's `finish*`; a guard dropped
/// without one (a cancelled task, a panic) ends it as interrupted.
#[must_use = "dropping the guard at once ends the start as interrupted"]
pub(crate) fn begin_activity(
    project_id: &str,
    module_id: &str,
    module_name: &str,
) -> vct_launcher_core::activity::ActivityGuard {
    use vct_launcher_core::activity;
    activity::ActivityGuard::start(activity::ActivitySpec::new(
        crate::installer_engine::module_activity_id(project_id, module_id),
        "module_start",
        module_name,
        "Module start",
    ))
}

/// Send one start event to the activity registry and to the module tile.
/// The activity `module:<project_id>:<module_id>` must be running (the
/// caller starts and finishes it around the start).
pub(crate) fn report_start_event(
    app: &AppHandle,
    project_id: &str,
    module_id: &str,
    plan: &StartPlan,
    event: StartEvent<'_>,
) {
    // step_index / step_total feed the install's coarse percent, which a
    // start does not have: 0/0 keeps it out of the label.
    match event {
        StartEvent::Step(step) => {
            let lines = start_step_lines(plan, step);
            emit_progress_lines(
                app,
                project_id,
                module_id,
                InstallStage::Starting,
                0,
                0,
                ProgressLines {
                    message: &lines.line1,
                    detail: lines.line2.as_deref(),
                    done: lines.done,
                    total: lines.total,
                },
            );
        }
        // The image work speaks for itself ("Pulling image - 7/12 layers",
        // "Building image - step 9/28"), with its own stage.
        StartEvent::Image(progress) => {
            crate::installer_engine::emit_image_progress(
                app, project_id, module_id, 0, 0, progress,
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn lines(plan: &StartPlan, step: StartStep) -> StartLines {
        start_step_lines(plan, step)
    }

    #[test]
    fn global_start_with_weights_counts_four_steps_in_order() {
        let plan = StartPlan::new(true, true);
        let got: Vec<(String, Option<String>, Option<u64>, Option<u64>)> = [
            StartStep::Hub { restarting: true },
            StartStep::WaitForHub,
            StartStep::Container,
            StartStep::Weights,
        ]
        .into_iter()
        .map(|s| {
            let l = lines(&plan, s);
            (l.line1, l.line2, l.done, l.total)
        })
        .collect();
        assert_eq!(
            got,
            vec![
                (
                    "Starting module - step 1/4".to_string(),
                    Some("Restarting vct-hub".to_string()),
                    Some(1),
                    Some(4)
                ),
                (
                    "Starting module - step 2/4".to_string(),
                    Some("Waiting for vct-hub to answer".to_string()),
                    Some(2),
                    Some(4)
                ),
                (
                    "Starting module - step 3/4".to_string(),
                    Some("Starting container".to_string()),
                    Some(3),
                    Some(4)
                ),
                (
                    "Starting module - step 4/4".to_string(),
                    Some("Downloading default weights".to_string()),
                    Some(4),
                    Some(4)
                ),
            ]
        );
    }

    #[test]
    fn hub_step_keeps_its_place_whether_it_restarts_or_not() {
        let plan = StartPlan::new(true, false);
        let checked = lines(&plan, StartStep::Hub { restarting: false });
        assert_eq!(checked.line1, "Starting module - step 1/3");
        assert_eq!(checked.line2.as_deref(), Some("Checking vct-hub"));
        let restarted = lines(&plan, StartStep::Hub { restarting: true });
        assert_eq!(restarted.line1, "Starting module - step 1/3");
        assert_eq!(restarted.line2.as_deref(), Some("Restarting vct-hub"));
    }

    #[test]
    fn total_is_the_number_of_steps_this_start_has() {
        // Per-project with weights: container, then weights.
        let plan = StartPlan::new(false, true);
        assert_eq!(plan.position(StartStep::Container), Some((1, 2)));
        assert_eq!(plan.position(StartStep::Weights), Some((2, 2)));
        // The hub steps are not part of a per-project start.
        assert_eq!(plan.position(StartStep::WaitForHub), None);
    }

    #[test]
    fn a_single_step_start_shows_no_count_and_no_bar() {
        let plan = StartPlan::new(false, false);
        let l = lines(&plan, StartStep::Container);
        assert_eq!(l.line1, "Starting module");
        assert_eq!(l.line2.as_deref(), Some("Starting container"));
        assert_eq!((l.done, l.total), (None, None));
    }

    #[test]
    fn a_step_outside_the_plan_is_shown_without_a_count() {
        let plan = StartPlan::new(false, true);
        let l = lines(&plan, StartStep::WaitForHub);
        assert_eq!(l.line1, "Starting module");
        assert_eq!((l.done, l.total), (None, None));
    }
}
