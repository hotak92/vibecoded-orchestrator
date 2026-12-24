// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! The knowledge graph's two background jobs in the activity registry (tray,
//! panel): "Re-sync KG" (`kg_sync.rs`) and "Re-build KG summaries"
//! (`kg_summary.rs`).
//!
//! Both tasks have many exits, and each exit records its result in the job's
//! own row (`kg_syncs`, `kg_summaries`). So the row is what ends the
//! activity, as for a code-graph build; the guard ends it as interrupted when
//! the task is dropped or panics before that. The words are here, pure, so
//! they are tested without an app.

use std::time::Duration;

use vct_launcher_core::activity::{ActivityGuard, ActivitySpec, Progress};

/// How long a job may wait for the embed lane before it is listed as queued:
/// a lane that is free is taken at once and must not flicker.
pub(crate) const QUEUED_AFTER: Duration = Duration::from_millis(300);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum KnowledgeJob {
    Sync,
    Summaries,
}

impl KnowledgeJob {
    pub(crate) fn activity_id(self, project_id: &str) -> String {
        match self {
            Self::Sync => format!("kg_sync:{project_id}"),
            Self::Summaries => format!("kg_summaries:{project_id}"),
        }
    }

    pub(crate) fn start(self, project_id: &str, project_name: &str) -> ActivityGuard {
        let (kind, title) = match self {
            Self::Sync => ("kg_sync", "Knowledge sync"),
            Self::Summaries => ("kg_summaries", "Knowledge summaries"),
        };
        ActivityGuard::start(ActivitySpec::new(
            self.activity_id(project_id),
            kind,
            project_name,
            title,
        ))
    }
}

/// The two lines and the bar of a running sync. `done` counts the files
/// dealt with (written, failed or left as they are); no file found yet means
/// no total and no bar.
pub(crate) fn sync_progress(phase: &str, note: Option<&str>, done: u32, total: u32) -> Progress {
    let step = match phase {
        "scan" => "Knowledge sync: looking for notes and docs",
        "queued" => "Knowledge sync: waiting for other indexing to finish",
        "docs" => "Knowledge sync: storing docs",
        "finalize" => "Knowledge sync: updating the summaries",
        _ => "Knowledge sync: storing notes",
    };
    with_counter(Progress::step(step), note, done, total)
}

pub(crate) fn summaries_progress(phase: &str, done: u32, total: u32) -> Progress {
    let step = match phase {
        "scan" => "Knowledge summaries: looking for notes",
        _ => "Knowledge summaries: writing summaries",
    };
    with_counter(Progress::step(step), None, done, total)
}

fn with_counter(p: Progress, note: Option<&str>, done: u32, total: u32) -> Progress {
    let p = match note {
        Some(n) => p.detail(n),
        None => p,
    };
    if total == 0 {
        return p;
    }
    p.of(u64::from(done.min(total)), u64::from(total))
}

/// The note or doc a line of `sync_knowledge_graph.py` says it is storing:
/// `🔄 Syncing node: <title> (<type>)`, `🔄 Syncing doc: <title>`.
pub(crate) fn title_from_line(line: &str) -> Option<String> {
    let title = if let Some((_, rest)) = line.split_once("🔄 Syncing node:") {
        rest.rsplit_once(" (").map_or(rest, |(title, _)| title)
    } else {
        line.split_once("🔄 Syncing doc:")?.1
    };
    let title = title.trim();
    (!title.is_empty()).then(|| title.to_string())
}

/// How a job ended, for the panel.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum JobEnd {
    Done,
    /// Usable, with something the user should know.
    Warned(String),
    Failed(String),
}

impl JobEnd {
    pub(crate) fn finish(self, job: ActivityGuard) {
        match self {
            Self::Done => job.finish_ok(),
            Self::Warned(w) => job.finish_warn(w),
            Self::Failed(e) => job.finish_err(e),
        };
    }
}

fn first_text(error: Option<&str>, fallback: &str) -> String {
    error
        .map(str::trim)
        .filter(|e| !e.is_empty())
        .unwrap_or(fallback)
        .to_string()
}

/// From the row's status, its error and the number of files that failed. A
/// run that stored some files and not others is "Synced with errors" on the
/// project page, so it is a warning here too. No row: the project was
/// removed meanwhile.
pub(crate) fn sync_end(row: Option<(&str, Option<&str>, u32)>) -> JobEnd {
    use crate::db::kg_syncs::status;
    match row {
        Some((s, error, _)) if s == status::FAILED => {
            JobEnd::Failed(first_text(error, "the knowledge sync failed"))
        }
        Some((s, _, failed)) if s == status::SUCCESS && failed > 0 => JobEnd::Warned(format!(
            "{failed} {} not synced",
            if failed == 1 {
                "file was"
            } else {
                "files were"
            }
        )),
        _ => JobEnd::Done,
    }
}

/// From the row's status, its error, and the notes that failed / were left
/// out. A run that left notes out found no summary service to write them
/// with: a warning with its reason. One with no notes at all is just done.
pub(crate) fn summaries_end(row: Option<(&str, Option<&str>, u32, u32)>) -> JobEnd {
    use crate::db::kg_summaries::status;
    match row {
        Some((s, error, _, _)) if s == status::FAILED => {
            JobEnd::Failed(first_text(error, "the knowledge summaries failed"))
        }
        Some((s, error, _, left_out)) if s == status::SKIPPED && left_out > 0 => {
            JobEnd::Warned(first_text(error, "no summary was written"))
        }
        Some((s, _, failed, _)) if s == status::SUCCESS && failed > 0 => JobEnd::Warned(format!(
            "{failed} {} no summary",
            if failed == 1 {
                "note has"
            } else {
                "notes have"
            }
        )),
        _ => JobEnd::Done,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_sync_shows_the_step_the_note_and_a_real_bar() {
        let p = sync_progress("knowledge", Some("Cart keeps items"), 3, 10);
        assert_eq!(p.line1.as_deref(), Some("Knowledge sync: storing notes"));
        assert_eq!(p.line2.as_deref(), Some("Cart keeps items"));
        assert_eq!((p.done, p.total), (Some(3), Some(10)));
    }

    #[test]
    fn no_files_found_yet_means_no_bar() {
        let p = sync_progress("scan", None, 0, 0);
        assert_eq!((p.done, p.total), (None, None));
        assert_eq!(p.line2, None);
        // The script leaves files out of its own total: never past the end.
        let p = summaries_progress("summarise", 12, 10);
        assert_eq!((p.done, p.total), (Some(10), Some(10)));
    }

    #[test]
    fn the_title_is_read_from_the_scripts_own_lines() {
        assert_eq!(
            title_from_line("🔄 Syncing node: Cart (server side) rules (concept)").as_deref(),
            Some("Cart (server side) rules")
        );
        assert_eq!(
            title_from_line("🔄 Syncing doc: Release notes (2026)").as_deref(),
            Some("Release notes (2026)")
        );
        assert_eq!(title_from_line("📊 KG: 1 succeeded, 0 failed"), None);
        assert_eq!(title_from_line("🔄 Syncing doc: "), None);
    }

    #[test]
    fn a_sync_ends_as_its_row_says() {
        assert_eq!(sync_end(Some(("success", None, 0))), JobEnd::Done);
        assert_eq!(
            sync_end(Some(("skipped", Some("nothing"), 0))),
            JobEnd::Done
        );
        assert_eq!(sync_end(None), JobEnd::Done);
        assert_eq!(
            sync_end(Some(("success", None, 1))),
            JobEnd::Warned("1 file was not synced".into())
        );
        assert_eq!(
            sync_end(Some(("failed", Some(" boom "), 0))),
            JobEnd::Failed("boom".into())
        );
        assert_eq!(
            sync_end(Some(("failed", None, 0))),
            JobEnd::Failed("the knowledge sync failed".into())
        );
    }

    #[test]
    fn summaries_that_found_no_service_end_with_the_reason() {
        assert_eq!(
            summaries_end(Some(("skipped", Some("no service"), 0, 7))),
            JobEnd::Warned("no service".into())
        );
        // An empty project skips too, with nothing left out.
        assert_eq!(
            summaries_end(Some(("skipped", Some("no notes"), 0, 0))),
            JobEnd::Done
        );
        assert_eq!(
            summaries_end(Some(("success", None, 2, 0))),
            JobEnd::Warned("2 notes have no summary".into())
        );
        assert_eq!(
            summaries_end(Some(("failed", Some("x"), 0, 0))),
            JobEnd::Failed("x".into())
        );
    }

    /// Field report 2026-12-23: "Re-sync KG" ran and the panel stayed idle,
    /// because neither task had ever been wired. Both tasks must hold the
    /// activity and end it from their row.
    #[test]
    fn both_tasks_hold_an_activity_from_start_to_row() {
        for (src, job, end) in [
            (
                include_str!("kg_sync.rs"),
                "KnowledgeJob::Sync.start(",
                "sync_end(",
            ),
            (
                include_str!("kg_summary.rs"),
                "KnowledgeJob::Summaries.start(",
                "summaries_end(",
            ),
        ] {
            let start = src.find(job).unwrap_or_else(|| panic!("{job} missing"));
            assert!(src[start..].contains(end), "{end} missing after {job}");
        }
    }
}
