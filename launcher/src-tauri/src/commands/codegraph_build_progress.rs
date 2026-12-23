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

/// Every way the launcher walks (or follows a walk of) a project's code
/// graph. Each one is an activity; this is where its id, kind and title are
/// decided, so no entry point can be left out of the tray and the panel.
///
/// | Entry | Reached from |
/// |---|---|
/// | [`Build`](Self::Build) | `run_build_task`: the "Re-build code graph" button and the banner's "Retry build" (`rebuild_code_graph`), project create, the build an Update all / Update bundle queues (`projects_v2` → `spawn_build`), boot resume of pending builds (`spawn_resumed_build`) |
/// | [`DetachedWalk`](Self::DetachedWalk) | `codegraph_detached_watch`: a walk another process runs (install resync, owed-work worker) |
/// | [`Reanalyze`](Self::Reanalyze) | `reanalyze_code_graph`: the "Re-analyze code graph" button and its modal |
/// | [`ExtrasSync`](Self::ExtrasSync) | `sync_project_codegraph_extra_path` / `reindex_project_codegraph_after_extras_change`: "Sync" on an extra code folder, and the re-index after a folder is added, removed or toggled |
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum WalkEntry {
    Build,
    DetachedWalk,
    Reanalyze,
    ExtrasSync,
}

impl WalkEntry {
    #[cfg(test)]
    pub(crate) const ALL: [Self; 4] = [
        Self::Build,
        Self::DetachedWalk,
        Self::Reanalyze,
        Self::ExtrasSync,
    ];

    /// Activity `kind`. MUST MATCH `KIND_REANALYZE` in
    /// `launcher/src/lib/activity/minimized-runs.ts` (the kinds whose dialog
    /// the panel can show again).
    pub(crate) fn kind(self) -> &'static str {
        match self {
            Self::Build | Self::DetachedWalk => ACTIVITY_KIND,
            Self::Reanalyze => "code_graph_reanalyze",
            Self::ExtrasSync => "code_graph_extras",
        }
    }

    pub(crate) fn title(self) -> &'static str {
        match self {
            Self::Build | Self::DetachedWalk => ACTIVITY_TITLE,
            Self::Reanalyze => "Code graph re-analyze",
            Self::ExtrasSync => "Extra code folders",
        }
    }

    /// The activity id. A launcher-run build and a detached walk of one
    /// project share theirs (to the user it is one operation, and the walk
    /// claim lets only one of them run); Re-analyze and the extras sync
    /// have their own, because their dialogs follow them by id.
    pub(crate) fn activity_id(self, project_id: &str) -> String {
        match self {
            Self::Build | Self::DetachedWalk => activity_id(project_id),
            Self::Reanalyze => format!("code_graph_reanalyze:{project_id}"),
            Self::ExtrasSync => format!("code_graph_extras:{project_id}"),
        }
    }

    pub(crate) fn spec(
        self,
        project_id: &str,
        project_name: &str,
    ) -> vct_launcher_core::activity::ActivitySpec {
        vct_launcher_core::activity::ActivitySpec::new(
            self.activity_id(project_id),
            self.kind(),
            project_name,
            self.title(),
        )
    }
}

/// A walk the launcher runs and waits for (Re-analyze, the extras sync) as
/// an activity: the same two lines and bar as the build (one
/// [`WalkProgress`](vct_launcher_core::analyzer_progress::WalkProgress)
/// folds the analyzer's lines), held by a guard so a dropped command or a
/// panic ends it as interrupted.
pub(crate) struct WalkActivity {
    job: vct_launcher_core::activity::ActivityGuard,
    walk: vct_launcher_core::analyzer_progress::WalkProgress,
}

impl WalkActivity {
    pub(crate) fn begin(entry: WalkEntry, project_id: &str, project_name: &str) -> Self {
        Self::begin_in(
            vct_launcher_core::activity::global(),
            entry,
            project_id,
            project_name,
        )
    }

    pub(crate) fn begin_in(
        registry: &vct_launcher_core::activity::Registry,
        entry: WalkEntry,
        project_id: &str,
        project_name: &str,
    ) -> Self {
        let job = vct_launcher_core::activity::ActivityGuard::start_in(
            registry,
            entry.spec(project_id, project_name),
        );
        let walk = vct_launcher_core::analyzer_progress::WalkProgress::default();
        job.progress(walk.to_activity());
        Self { job, walk }
    }

    /// One progress line of the analyzer.
    pub(crate) fn line(&mut self, p: &vct_launcher_core::analyzer_progress::AnalyzerProgress) {
        self.walk.apply(p);
        self.job.progress(self.walk.to_activity());
    }

    /// The walk ended. A refusal because the project's code graph is
    /// already being walked is not a failure: it ends with a warning.
    pub(crate) fn finish<T>(self, result: &Result<T, String>) {
        match result {
            Ok(_) => self.job.finish_ok(),
            Err(e) if *e == vct_launcher_core::process::walk_already_running_message() => {
                self.job.finish_warn(e)
            }
            Err(e) => self.job.finish_err(e),
        };
    }
}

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

    /// Every entry point has an activity of its own project, with a kind
    /// and a title; only the build and the detached walk share an id.
    #[test]
    fn every_code_graph_entry_point_has_an_activity_spec() {
        for entry in WalkEntry::ALL {
            let spec = entry.spec("p-1", "MyProject");
            assert_eq!(spec.id, entry.activity_id("p-1"));
            assert!(spec.id.ends_with(":p-1"), "{entry:?}: {}", spec.id);
            assert_ne!(spec.id, entry.activity_id("p-2"), "{entry:?}");
            assert_eq!(spec.subject, "MyProject");
            assert!(!spec.kind.is_empty() && !spec.title.is_empty(), "{entry:?}");
        }
        assert_eq!(WalkEntry::Build.activity_id("p"), "code_graph:p");
        assert_eq!(
            WalkEntry::DetachedWalk.spec("p", "n"),
            WalkEntry::Build.spec("p", "n"),
            "one operation to the user"
        );
        assert_eq!(
            WalkEntry::Reanalyze.activity_id("p"),
            "code_graph_reanalyze:p"
        );
        assert_eq!(WalkEntry::Reanalyze.kind(), "code_graph_reanalyze");
        assert_eq!(
            WalkEntry::ExtrasSync.activity_id("p"),
            "code_graph_extras:p"
        );
        assert_eq!(WalkEntry::ExtrasSync.kind(), "code_graph_extras");
    }

    /// The body of `fn <name>` in `src` (to its closing brace at column 0).
    fn body_of<'a>(src: &'a str, name: &str) -> &'a str {
        let start = src
            .find(&format!("fn {name}("))
            .unwrap_or_else(|| panic!("fn {name} not found"));
        let end = src[start..]
            .find("\n}\n")
            .unwrap_or_else(|| panic!("end of fn {name}"));
        &src[start..start + end]
    }

    /// Every button and background path that walks a code graph reaches the
    /// activity registry. Source gates (none of these files is this one, so
    /// a needle cannot match its own test): the entry points are Tauri
    /// commands and spawned tasks that cannot be driven from a unit test.
    #[test]
    fn every_code_graph_entry_point_reaches_the_activity_registry() {
        let codegraph = include_str!("codegraph.rs");
        // The one task every launcher-run build goes through starts the
        // activity before anything else...
        let task = body_of(codegraph, "run_build_task");
        let started = task
            .find("ActivityGuard::start(")
            .expect("run_build_task holds a guard");
        assert!(task[started..].contains("WalkEntry::Build.spec(&project_id, &project_name)"));
        assert!(started < task.find("run_build_task_reporting(").unwrap());
        // ...and each way in ends there: the "Re-build code graph" button
        // and the banner's "Retry build" (rebuild_code_graph -> spawn_build),
        // project create and the build an Update all / Update bundle queues
        // (projects_v2 -> spawn_build), boot resume (spawn_resumed_build).
        assert!(body_of(codegraph, "spawn_build").contains("run_build_task(app, project_id"));
        assert!(
            body_of(codegraph, "spawn_resumed_build").contains("run_build_task(app, project_id")
        );
        assert!(body_of(codegraph, "rebuild_code_graph").contains("spawn_build(app, project.id"));
        assert!(body_of(codegraph, "resume_pending_builds").contains("spawn_resumed_build("));
        assert!(include_str!("projects_v2.rs").contains("codegraph::spawn_build("));

        // Re-analyze (the "Re-analyze code graph" button and its modal).
        let reanalyze = include_str!("codegraph_reanalyze.rs");
        let command = body_of(reanalyze, "reanalyze_code_graph");
        let begun = command
            .find("WalkEntry::Reanalyze")
            .expect("Re-analyze begins its activity");
        let run = command.find("run_reanalysis_with_stream(").unwrap();
        assert!(begun < run, "the activity starts before the analyzer");
        assert!(command[run..].contains("activity.finish(&result);"));
        assert!(body_of(reanalyze, "handle_stdout_line").contains("activity.line(&p);"));

        // Extra code folders: "Sync" on one folder, and the re-index after
        // a folder is added, removed or toggled.
        let extras = include_str!("project_codegraph_extras.rs");
        for command in [
            "sync_project_codegraph_extra_path",
            "reindex_project_codegraph_after_extras_change",
        ] {
            assert!(
                body_of(extras, command).contains("run_analyzer_with_stream("),
                "{command}"
            );
        }
        let wrapper = body_of(extras, "run_analyzer_with_stream");
        assert!(wrapper.contains("WalkEntry::ExtrasSync"));
        assert!(wrapper.contains("activity.finish(&result);"));
        assert!(body_of(extras, "handle_analyzer_line").contains("activity.line(&p);"));

        // A walk another process runs: followed from its database row.
        assert!(include_str!("codegraph_detached_watch.rs")
            .contains("WalkEntry::DetachedWalk.spec(&project_id, &project_name)"));
    }

    fn progress_line(json: &str) -> vct_launcher_core::analyzer_progress::AnalyzerProgress {
        use vct_launcher_core::analyzer_progress::{parse_line, AnalyzerLine};
        match parse_line(json) {
            AnalyzerLine::Progress(p) => p,
            other => panic!("not a progress line: {other:?}"),
        }
    }

    /// Re-analyze as the registry sees it: running from the first moment,
    /// the build's two lines and bar while files tick, no bar during the
    /// cross-reference pass, done at the end.
    #[test]
    fn a_reanalysis_is_a_running_activity_with_the_walks_two_lines() {
        use vct_launcher_core::activity::{ActivityStatus, Registry};
        let registry = Registry::new();
        let id = WalkEntry::Reanalyze.activity_id("p-1");
        let mut walk = WalkActivity::begin_in(&registry, WalkEntry::Reanalyze, "p-1", "MyProject");
        let a = registry.get(&id).expect("listed before the first line");
        assert_eq!(a.status, ActivityStatus::Running);
        assert_eq!(
            (a.kind.as_str(), a.title.as_str(), a.subject.as_str()),
            ("code_graph_reanalyze", "Code graph re-analyze", "MyProject")
        );
        assert_eq!(a.line1.as_deref(), Some("Code graph: analysing files"));

        walk.line(&progress_line(
            r#"{"progress": 0.5, "message": "Analyzing src/a.py", "file": "src/a.py", "lang": "python", "seen": 33, "total": 67}"#,
        ));
        let a = registry.get(&id).unwrap();
        assert_eq!(a.line1.as_deref(), Some("Code graph: 33 / 67 files"));
        assert_eq!(a.line2.as_deref(), Some("Analyzing src/a.py"));
        assert_eq!((a.done, a.total), (Some(33), Some(67)));

        walk.line(&progress_line(
            r#"{"progress": 0.98, "message": "Linking cross-references", "file": "", "lang": "", "phase": "cross-references"}"#,
        ));
        let a = registry.get(&id).unwrap();
        assert_eq!(a.line2.as_deref(), Some("Linking cross-references"));
        assert_eq!((a.done, a.total), (None, None), "no bar in that pass");

        walk.finish(&Ok::<(), String>(()));
        assert_eq!(registry.get(&id).unwrap().status, ActivityStatus::Done);
    }

    #[test]
    fn a_walk_ends_failed_refused_or_interrupted() {
        use vct_launcher_core::activity::{ActivityStatus, Registry, INTERRUPTED};
        let registry = Registry::new();
        let id = WalkEntry::ExtrasSync.activity_id("p-1");

        let walk = WalkActivity::begin_in(&registry, WalkEntry::ExtrasSync, "p-1", "MyProject");
        walk.finish(&Err::<(), _>("analyzer exit status: 4".to_string()));
        let a = registry.get(&id).unwrap();
        assert_eq!(a.status, ActivityStatus::Failed);
        assert_eq!(a.error.as_deref(), Some("analyzer exit status: 4"));

        // The project's code graph is already being walked: amber, not red.
        let walk = WalkActivity::begin_in(&registry, WalkEntry::ExtrasSync, "p-1", "MyProject");
        walk.finish(&Err::<(), _>(
            vct_launcher_core::process::walk_already_running_message(),
        ));
        assert_eq!(registry.get(&id).unwrap().status, ActivityStatus::Warning);

        // The command was dropped (the window closed, a panic).
        drop(WalkActivity::begin_in(
            &registry,
            WalkEntry::ExtrasSync,
            "p-1",
            "MyProject",
        ));
        let a = registry.get(&id).unwrap();
        assert_eq!(a.status, ActivityStatus::Failed);
        assert_eq!(a.error.as_deref(), Some(INTERRUPTED));
    }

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
