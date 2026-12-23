// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! Live progress of the launcher-run code-graph build (audit #1).
//!
//! `commands::codegraph::run_build_task` used to run the analyzer with
//! `.output()`: nothing reached the GUI between "indexing…" and the result,
//! for up to ~90 minutes on a large repository. This module is the part that
//! changed — kept out of `codegraph.rs` (already ~4,500 lines) so the build
//! task there only calls it:
//!
//! - [`run_streaming`] (`vct_launcher_core::analyzer_progress`, the ONE
//!   reader of the analyzer's stream) runs the analyzer with
//!   `--json-progress` and reads its stdout line by line while stderr is
//!   drained concurrently, so neither pipe can fill and block the analyzer;
//! - [`phase_step`] / [`activity_id`] / [`outcome_from_row`] are what the
//!   build reports to the activity registry (tray, panel, banner);
//! - [`EmitThrottle`] bounds the `code-graph-build-progress` events (the
//!   analyzer emits one line per file — thousands on a large repository).
//!
//! The decisions are pure functions: the launcher crate's test binary does
//! not start on Windows, and CI runs them on Linux.

use std::time::{Duration, Instant};

pub(crate) use vct_launcher_core::analyzer_progress::run_streaming;

/// Flag that makes the analyzer print its per-file JSON progress on stdout.
pub(crate) const JSON_PROGRESS_FLAG: &str = "--json-progress";

/// Activity-registry id of a project's code-graph build — the launcher-run
/// build and a detached walk of the same project share it: to the user it is
/// one operation. Must match `codeGraphActivityId` in
/// `launcher/src/lib/components/codegraph-build-banner-logic.ts`.
pub(crate) fn activity_id(project_id: &str) -> String {
    format!("code_graph:{project_id}")
}

/// Activity `kind` of a code-graph build (see launcher/docs/ACTIVITY.md).
pub(crate) const ACTIVITY_KIND: &str = "code_graph_build";
/// Activity title.
pub(crate) const ACTIVITY_TITLE: &str = "Code graph";

/// How long a build may wait for the embed-admission lane before it is
/// listed as queued instead of running: a lane that is free is taken at
/// once, and that must not flicker through "queued".
pub(crate) const QUEUED_AFTER: Duration = Duration::from_millis(300);

/// Line 1 for a build phase that comes BEFORE the analyzer's own progress
/// (`current_phase` of the `running` events `run_build_task` emits).
pub(crate) fn phase_step(phase: &str) -> String {
    match phase {
        "scan" => "Code graph: scanning source files".to_string(),
        "analyze" => "Code graph: preparing the analyzer".to_string(),
        "migrate-identity" => "Code graph: moving rows to the project's current name".to_string(),
        "queued" => "Code graph: waiting for other indexing to finish".to_string(),
        other => format!("Code graph: {other}"),
    }
}

/// How the build ended, read from the row its terminal write left: the build
/// task has many exits, and every one of them records its result there.
/// `failed` ends the activity as failed with the row's error; every other
/// state (success, partial, skipped, or no row because the project was
/// unregistered mid-build) ends it as done.
pub(crate) fn outcome_from_row(status: Option<&str>, error: Option<&str>) -> Result<(), String> {
    match status {
        Some(s) if s == crate::db::code_graph_builds::status::FAILED => Err(error
            .map(str::trim)
            .filter(|e| !e.is_empty())
            .unwrap_or("the code-graph build failed")
            .to_string()),
        _ => Ok(()),
    }
}

/// Decides which progress reports become a `code-graph-build-progress`
/// event: the first one, every change of phase (language, cross-references),
/// and otherwise at most one per [`EmitThrottle::INTERVAL`]. The activity
/// registry is told about every report (it throttles its own emit).
#[derive(Debug, Default)]
pub(crate) struct EmitThrottle {
    last_emit: Option<Instant>,
    last_phase: Option<String>,
}

impl EmitThrottle {
    pub(crate) const INTERVAL: Duration = Duration::from_millis(500);

    pub(crate) fn should_emit(&mut self, now: Instant, phase: Option<&str>) -> bool {
        let phase_changed = self.last_phase.as_deref() != phase;
        let due = match self.last_emit {
            None => true,
            Some(at) => now.saturating_duration_since(at) >= Self::INTERVAL,
        };
        if phase_changed || due {
            self.last_emit = Some(now);
            self.last_phase = phase.map(str::to_string);
            true
        } else {
            false
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_activity_id_is_per_project() {
        assert_eq!(activity_id("p-1"), "code_graph:p-1");
        assert_ne!(activity_id("p-1"), activity_id("p-2"));
    }

    #[test]
    fn every_pre_analyzer_phase_has_a_step_without_elapsed_time() {
        for phase in [
            "scan",
            "analyze",
            "migrate-identity",
            "queued",
            "something-new",
        ] {
            let step = phase_step(phase);
            assert!(step.starts_with("Code graph: "), "{step}");
            assert!(!step.contains("min"), "{step}");
        }
        assert_eq!(phase_step("something-new"), "Code graph: something-new");
    }

    #[test]
    fn only_a_failed_row_ends_the_activity_as_failed() {
        use crate::db::code_graph_builds::status;
        assert_eq!(
            outcome_from_row(Some(status::FAILED), Some("analyzer exited 4")),
            Err("analyzer exited 4".to_string())
        );
        assert!(outcome_from_row(Some(status::FAILED), None).is_err());
        assert!(outcome_from_row(Some(status::FAILED), Some("  ")).is_err());
        for s in [status::SUCCESS, status::PARTIAL, status::SKIPPED] {
            assert_eq!(outcome_from_row(Some(s), Some("a note")), Ok(()));
        }
        // The project was unregistered while the build ran: nothing to report.
        assert_eq!(outcome_from_row(None, None), Ok(()));
    }

    #[test]
    fn the_throttle_lets_the_first_report_phase_changes_and_one_per_interval_through() {
        let mut t = EmitThrottle::default();
        let t0 = Instant::now();
        assert!(t.should_emit(t0, Some("python")));
        // Same phase, inside the interval: dropped.
        assert!(!t.should_emit(t0 + Duration::from_millis(100), Some("python")));
        assert!(!t.should_emit(t0 + Duration::from_millis(499), Some("python")));
        // A new language is a phase change: through at once.
        assert!(t.should_emit(t0 + Duration::from_millis(120), Some("typescript")));
        // The interval restarts from the last emit.
        assert!(!t.should_emit(t0 + Duration::from_millis(400), Some("typescript")));
        assert!(t.should_emit(t0 + Duration::from_millis(620), Some("typescript")));
        assert!(t.should_emit(t0 + Duration::from_millis(630), Some("cross-references")));
    }
}
