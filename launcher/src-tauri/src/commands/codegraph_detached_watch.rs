// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! Follows DETACHED code-graph walks (audit #2).
//!
//! A walk the launcher did not start — the install resync, the owed-work
//! worker — registers itself on the project's `code_graph_builds` row through
//! the hub, and relays "files n / N" to that row while it runs
//! (`Db::record_detached_code_graph_build_progress`). The hub is another
//! process: nothing told the launcher's GUI that the row moved, so a walk of
//! an hour showed "building code graph…" and no count.
//!
//! This watcher reads those rows every [`POLL_INTERVAL`] and turns what it
//! sees into the SAME two signals a launcher-run build sends:
//!
//! - the activity registry (`code_graph:<project_id>` — tray, panel, the
//!   banner's two lines), and
//! - the `code-graph-build-progress` event (banner, Update all, the
//!   background-work pill),
//!
//! so no view needs to know which kind of walk it is looking at. What changed
//! between two polls is decided by [`plan`], a pure function.

use std::collections::BTreeMap;
use std::time::Duration;

use tauri::{AppHandle, Manager};

use crate::commands::codegraph_build_progress as build_progress;
use crate::db::code_graph_builds::{status as build_status, DetachedWalkProgress};
use crate::db::Db;
use vct_launcher_core::analyzer_progress::WalkProgress;

/// How often the rows are read. Two indexed single-table reads per poll; the
/// walk itself reports every ~15 s.
pub(crate) const POLL_INTERVAL: Duration = Duration::from_secs(5);

/// A running detached walk as one poll saw it.
#[derive(Debug, Clone, PartialEq)]
pub(crate) struct Observed {
    pub project_id: String,
    pub project_name: String,
    /// When the walk began (the row's `started_at`, unix ms), when the row
    /// has it.
    pub started_at_ms: Option<i64>,
    /// The walk's latest report, when it has sent one.
    pub progress: Option<DetachedWalkProgress>,
}

/// What the watcher does about one project after a poll.
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum Action {
    /// A walk appeared: it becomes a running activity that began when the
    /// WALK began (`started_at_ms`), not when this watcher first saw it — a
    /// walk found an hour in (the launcher was opened late) shows its hour.
    /// `None` (a row without a start time) = it starts now.
    Start {
        project_id: String,
        project_name: String,
        started_at_ms: Option<i64>,
    },
    /// Its report changed: new lines, new event.
    Progress {
        project_id: String,
        progress: DetachedWalkProgress,
    },
    /// It is no longer a running detached walk: the row says how it ended.
    Finish { project_id: String },
}

/// What the previous poll saw: project id → the report already shown.
pub(crate) type Tracked = BTreeMap<String, Option<DetachedWalkProgress>>;

/// PURE: the actions that take `tracked` to `observed`, and the new state.
/// A walk seen for the first time is started (and its report, if it already
/// has one, shown at once); an unchanged report is nothing; a walk that is
/// gone is finished. Order: finishes first, then by project id.
pub(crate) fn plan(tracked: &Tracked, observed: &[Observed]) -> (Vec<Action>, Tracked) {
    let mut actions = Vec::new();
    let mut next = Tracked::new();
    for gone in tracked
        .keys()
        .filter(|id| !observed.iter().any(|o| &o.project_id == *id))
    {
        actions.push(Action::Finish {
            project_id: gone.clone(),
        });
    }
    let mut sorted: Vec<&Observed> = observed.iter().collect();
    sorted.sort_by(|a, b| a.project_id.cmp(&b.project_id));
    for o in sorted {
        let known = tracked.get(&o.project_id);
        if known.is_none() {
            actions.push(Action::Start {
                project_id: o.project_id.clone(),
                project_name: o.project_name.clone(),
                started_at_ms: o.started_at_ms,
            });
        }
        let shown = known.cloned().flatten();
        if o.progress.is_some() && o.progress != shown {
            actions.push(Action::Progress {
                project_id: o.project_id.clone(),
                progress: o.progress.clone().expect("checked above"),
            });
        }
        next.insert(o.project_id.clone(), o.progress.clone());
    }
    (actions, next)
}

/// PURE: the two-line state of a stored report — the same [`WalkProgress`]
/// a launcher-run build folds from the analyzer's pipe, so both read alike.
pub(crate) fn walk_of(progress: &DetachedWalkProgress) -> WalkProgress {
    let mut walk =
        WalkProgress::from_counters(progress.seen, progress.total, progress.detail.as_deref());
    walk.phase = progress.phase.clone();
    walk
}

fn observe(db: &Db) -> Result<Vec<Observed>, String> {
    let mut out = Vec::new();
    for project_id in db.list_running_detached_code_graph_builds()? {
        // A row whose project is gone (unregistered mid-walk) is not shown.
        let Some(project) = db.get_project(&project_id)? else {
            continue;
        };
        out.push(Observed {
            progress: db.detached_code_graph_build_progress(&project_id)?,
            started_at_ms: db
                .get_code_graph_build(&project_id)?
                .and_then(|row| row.started_at),
            project_id,
            project_name: project.name,
        });
    }
    Ok(out)
}

fn apply(app: &AppHandle, action: Action) {
    use vct_launcher_core::activity;
    match action {
        Action::Start {
            project_id,
            project_name,
            started_at_ms,
        } => {
            let id = build_progress::activity_id(&project_id);
            let spec = activity::ActivitySpec::new(
                id.clone(),
                build_progress::ACTIVITY_KIND,
                project_name,
                build_progress::ACTIVITY_TITLE,
            );
            match started_at_ms {
                Some(at) => activity::start_at(spec, at),
                None => activity::start(spec),
            };
            let walk = WalkProgress::default();
            activity::progress(&id, walk.to_activity());
            crate::commands::codegraph::emit_walk_progress(app, &project_id, &walk);
        }
        Action::Progress {
            project_id,
            progress,
        } => {
            let walk = walk_of(&progress);
            activity::progress(
                &build_progress::activity_id(&project_id),
                walk.to_activity(),
            );
            crate::commands::codegraph::emit_walk_progress(app, &project_id, &walk);
        }
        Action::Finish { project_id } => {
            let row = app
                .state::<Db>()
                .get_code_graph_build(&project_id)
                .ok()
                .flatten();
            // Still running without a pid = a launcher-run build took the
            // row over: its own task owns the activity and the events now.
            if row
                .as_ref()
                .is_some_and(|r| r.status == build_status::RUNNING)
            {
                return;
            }
            activity::finish(
                &build_progress::activity_id(&project_id),
                &build_progress::outcome_from_row(
                    row.as_ref().map(|r| r.status.as_str()),
                    row.as_ref().and_then(|r| r.error_message.as_deref()),
                ),
            );
            if let Some(r) = row {
                crate::commands::codegraph::emit_build_terminal(
                    app,
                    &project_id,
                    &r.status,
                    r.files_analyzed,
                    r.error_message.as_deref(),
                );
            }
        }
    }
}

/// Start the watcher (once, at launcher setup). A failed read is logged at
/// debug and retried at the next poll — it never ends the loop.
pub fn spawn(app: AppHandle) {
    tauri::async_runtime::spawn(async move {
        let mut tracked = Tracked::new();
        let mut ticker = tokio::time::interval(POLL_INTERVAL);
        ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            ticker.tick().await;
            let observed = match observe(&app.state::<Db>()) {
                Ok(o) => o,
                Err(e) => {
                    tracing::debug!("[vct] detached code-graph watch: read failed: {}", e);
                    continue;
                }
            };
            let (actions, next) = plan(&tracked, &observed);
            tracked = next;
            for action in actions {
                apply(&app, action);
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn report(seen: u64, total: u64) -> DetachedWalkProgress {
        DetachedWalkProgress {
            pid: 7,
            seen,
            total,
            detail: Some(format!("Analyzing f{seen}")),
            phase: None,
            at: 1,
        }
    }

    fn seen(id: &str, progress: Option<DetachedWalkProgress>) -> Observed {
        Observed {
            project_id: id.to_string(),
            project_name: format!("Project {id}"),
            started_at_ms: Some(1_000),
            progress,
        }
    }

    #[test]
    fn a_walk_found_already_running_starts_at_its_own_start_time() {
        let found = Observed {
            started_at_ms: Some(1_700_000_000_000),
            ..seen("a", None)
        };
        let (actions, _) = plan(&Tracked::new(), &[found]);
        assert_eq!(
            actions,
            vec![Action::Start {
                project_id: "a".into(),
                project_name: "Project a".into(),
                started_at_ms: Some(1_700_000_000_000),
            }]
        );
        // A row without a start time: the activity starts when it is seen.
        let unknown = Observed {
            started_at_ms: None,
            ..seen("b", None)
        };
        let (actions, _) = plan(&Tracked::new(), &[unknown]);
        assert!(matches!(
            &actions[0],
            Action::Start {
                started_at_ms: None,
                ..
            }
        ));
    }

    #[test]
    fn a_new_walk_is_started_and_its_first_report_shown_at_once() {
        let (actions, next) = plan(&Tracked::new(), &[seen("a", Some(report(3, 9)))]);
        assert_eq!(
            actions,
            vec![
                Action::Start {
                    project_id: "a".into(),
                    project_name: "Project a".into(),
                    started_at_ms: Some(1_000),
                },
                Action::Progress {
                    project_id: "a".into(),
                    progress: report(3, 9)
                },
            ]
        );
        assert_eq!(next.get("a"), Some(&Some(report(3, 9))));
    }

    #[test]
    fn a_walk_without_a_report_yet_is_started_and_nothing_more() {
        let (actions, next) = plan(&Tracked::new(), &[seen("a", None)]);
        assert_eq!(
            actions,
            vec![Action::Start {
                project_id: "a".into(),
                project_name: "Project a".into(),
                started_at_ms: Some(1_000),
            }]
        );
        // Unchanged at the next poll: nothing to do (no repeated start).
        let (actions, _) = plan(&next, &[seen("a", None)]);
        assert!(actions.is_empty());
    }

    #[test]
    fn only_a_changed_report_is_shown_again() {
        let (_, tracked) = plan(&Tracked::new(), &[seen("a", Some(report(3, 9)))]);
        let (same, tracked) = plan(&tracked, &[seen("a", Some(report(3, 9)))]);
        assert!(same.is_empty());
        let (moved, _) = plan(&tracked, &[seen("a", Some(report(4, 9)))]);
        assert_eq!(
            moved,
            vec![Action::Progress {
                project_id: "a".into(),
                progress: report(4, 9)
            }]
        );
    }

    #[test]
    fn a_walk_that_is_gone_is_finished_and_forgotten() {
        let (_, tracked) = plan(
            &Tracked::new(),
            &[seen("a", Some(report(3, 9))), seen("b", None)],
        );
        let (actions, next) = plan(&tracked, &[seen("b", None)]);
        assert_eq!(
            actions,
            vec![Action::Finish {
                project_id: "a".into()
            }]
        );
        assert!(!next.contains_key("a") && next.contains_key("b"));
        // Leave-alone: nothing tracked and nothing observed is no action.
        assert!(plan(&Tracked::new(), &[]).0.is_empty());
    }

    #[test]
    fn a_stored_report_reads_like_a_piped_one() {
        let walk = walk_of(&report(1120, 3310));
        assert_eq!(walk.line1(), "Code graph: 1,120 / 3,310 files");
        assert_eq!(walk.line2().as_deref(), Some("Analyzing f1120"));
        assert_eq!(walk.counter(), Some((1120, 3310)));
        let xref = walk_of(&DetachedWalkProgress {
            phase: Some("cross-references".into()),
            ..report(10, 10)
        });
        assert_eq!(xref.current_phase(), Some("cross-references"));
        assert_eq!(xref.to_activity().total, None);
    }
}
