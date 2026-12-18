// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Per-project read-only filesystem paths contributing to a project's
//! codegraph collection (v0.2.47, migration 026).
//!
//! Use case: index a sibling clone (e.g. `vibecoded-orchestrator/`) into
//! the active project's codegraph without making it a launcher project.
//! Files under enabled extra paths flow into the SAME
//! `<prefix>_CodeFunction / _CodeClass / _CodeAPI / _CodeModule /
//! _CodeInteraction` collections that the project's own repo populates,
//! so `search_code_graph()` queries against the project return entries
//! from both sources interleaved.
//!
//! Schema: `migrations/026_project_codegraph_extra_paths.sql`.
//! Tauri command surface: `commands::project_codegraph_extras` in the
//! launcher crate (validation, audit, analyzer dispatch). The hub
//! resolver reads enabled rows via `list_codegraph_extras` to populate
//! the additive `code_graph_extra_paths` field on the
//! `/api/v1/projects/{id}/config` response so hooks + the bash/ps1/
//! python resolver clients don't talk to SQLite directly.
//!
//! This file is pure DB — canonicalisation, audit logging, and analyzer
//! invocation live one layer up. Path strings here are taken verbatim
//! (the Tauri command boundary is responsible for ensuring they're
//! already absolute + canonicalised + cross-platform-normalised).
//!
//! Design notes:
//!   * Rows are keyed by (project_id, path) — a path can be an extra
//!     for multiple projects, but each (project, path) pair appears at
//!     most once. The PRIMARY KEY enforces this.
//!   * `enabled = 0` keeps only the launcher row (label + display history);
//!     the command layer PURGES that root's code-graph objects. Re-enable
//!     re-indexes from scratch because disable clears `last_indexed_commit`.
//!   * `last_indexed_at` / `last_indexed_commit` are updated by the
//!     Tauri analyzer-dispatch flow (single dedicated mutator
//!     `update_last_indexed`). Pure-DB readers (`list_extras`) return
//!     them verbatim; callers decide whether to display "never" for
//!     `None`.
//!   * No `last_indexed_at DESC` sort — the canonical list order is
//!     `added_at DESC` (newest extras first) so the UI's stable row
//!     ordering matches the user's add sequence.

use chrono::Utc;
use rusqlite::{params, OptionalExtension};
use serde::{Deserialize, Serialize};

use super::Db;

// ─── Row type ─────────────────────────────────────────────────────────────

/// One row in `project_codegraph_extra_paths`. Mirrors the migration-026
/// schema. Serialised over Tauri IPC as-is; the launcher GUI's Identity
/// tab "Extra codegraph paths" panel renders the fields.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct CodegraphExtraPathRow {
    /// FK to projects(id). Owns the row via ON DELETE CASCADE.
    pub project_id: String,
    /// Absolute, canonicalised at add time. Cross-platform storage form:
    /// forward slashes throughout (Windows backslashes converted to `/`
    /// before INSERT). No trailing separator.
    pub path: String,
    /// Optional UI label. NULL → frontend falls back to file basename.
    pub label: Option<String>,
    /// Unix epoch millis when the row was first inserted.
    pub added_at: i64,
    /// Unix epoch millis at the most recent successful analyze pass.
    /// `None` until the first sync runs.
    pub last_indexed_at: Option<i64>,
    /// Git SHA at the most recent analyze pass. `None` when the extra
    /// path is not a git repo OR no analyze has run yet. Used by
    /// `--since-commit` for incremental analyze of this single path.
    pub last_indexed_commit: Option<String>,
    /// `true` = active (resolver includes it, hooks match against it).
    /// `false` = not in the graph (its objects were purged; re-enable re-indexes).
    pub enabled: bool,
}

// ═══════════════════════════════════════════════════════════════════════
// CRUD
// ═══════════════════════════════════════════════════════════════════════

impl Db {
    /// Invalidate every file-based cost gate after an extras membership change.
    /// Best-effort by design: a stamp left behind can only delay a later sweep;
    /// the mutation itself has already committed and is returned to the caller.
    fn invalidate_codegraph_reconcile_stamps(&self, project_id: &str) {
        let folder = match self.get_project(project_id) {
            Ok(Some(project)) => project.folder_path,
            _ => return,
        };
        let state = std::path::Path::new(&folder).join(".claude/state");
        let entries = match std::fs::read_dir(state) {
            Ok(entries) => entries,
            Err(_) => return,
        };
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            let is_stamp = (name.starts_with("codegraph_extra_keep_") && name.ends_with(".json"))
                || (name.starts_with("codegraph_extra_refresh_") && name.ends_with(".ts"))
                || (name.starts_with("codegraph_extra_nongit_") && name.ends_with(".json"))
                || (name.starts_with("codegraph_path_reconcile") && name.ends_with(".ts"));
            if is_stamp
                && entry
                    .file_type()
                    .map(|kind| kind.is_file())
                    .unwrap_or(false)
            {
                let _ = std::fs::remove_file(entry.path());
            }
        }
    }

    /// List every extra-path row for a project, newest-first by `added_at`.
    /// Returns ALL rows (enabled + disabled) — filtering disabled is the
    /// caller's responsibility because (a) the GUI wants to show disabled
    /// rows so the user can re-enable them and (b) the hub resolver
    /// applies its own enabled-only filter before responding.
    pub fn list_codegraph_extras(
        &self,
        project_id: &str,
    ) -> Result<Vec<CodegraphExtraPathRow>, String> {
        let guard = self.lock();
        let mut stmt = guard
            .prepare(
                "SELECT project_id, path, label, added_at,
                        last_indexed_at, last_indexed_commit, enabled
                 FROM project_codegraph_extra_paths
                 WHERE project_id = ?1
                 ORDER BY added_at DESC, path ASC",
            )
            .map_err(|e| format!("prepare list_codegraph_extras: {}", e))?;
        let rows = stmt
            .query_map(params![project_id], row_to_extra)
            .map_err(|e| format!("query list_codegraph_extras: {}", e))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("collect list_codegraph_extras: {}", e))
    }

    /// List ONLY enabled extras for a project. Used by the hub resolver
    /// and the reindex-after-extras-change sweep. Same order as the
    /// general list (`added_at DESC`).
    pub fn list_enabled_codegraph_extras(
        &self,
        project_id: &str,
    ) -> Result<Vec<CodegraphExtraPathRow>, String> {
        let guard = self.lock();
        let mut stmt = guard
            .prepare(
                "SELECT project_id, path, label, added_at,
                        last_indexed_at, last_indexed_commit, enabled
                 FROM project_codegraph_extra_paths
                 WHERE project_id = ?1 AND enabled = 1
                 ORDER BY added_at DESC, path ASC",
            )
            .map_err(|e| format!("prepare list_enabled_codegraph_extras: {}", e))?;
        let rows = stmt
            .query_map(params![project_id], row_to_extra)
            .map_err(|e| format!("query list_enabled_codegraph_extras: {}", e))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("collect list_enabled_codegraph_extras: {}", e))
    }

    /// v0.2.105 — the extra paths the owner POSITIVELY took out of this
    /// project's code graph, sorted: every DISABLED row, plus every path with
    /// a `codegraph_extra_path_removed` audit entry for this project that has
    /// no row any more (a re-added path is live again, so it is not gone).
    ///
    /// The removed-extras purge (`vco_lib.codegraph_source_purge`) deletes
    /// rows ONLY for a path listed here — so a read failure is an `Err`
    /// (the hub then serves the field as `null`, "unknown"), never an empty
    /// list that would read as "nothing removed" or, worse, be confused with
    /// "everything removed". A removal whose audit write failed is not
    /// listed: without the trail there is no positive knowledge, and the
    /// rows are kept.
    pub fn list_gone_codegraph_extras(&self, project_id: &str) -> Result<Vec<String>, String> {
        let rows = self.list_codegraph_extras(project_id)?;
        let present: std::collections::HashSet<&str> =
            rows.iter().map(|r| r.path.as_str()).collect();
        let mut gone: std::collections::BTreeSet<String> = rows
            .iter()
            .filter(|r| !r.enabled)
            .map(|r| r.path.clone())
            .collect();
        let details: Vec<String> = {
            let guard = self.lock();
            let mut stmt = guard
                .prepare(
                    "SELECT detail FROM audit_log
                     WHERE operation = 'codegraph_extra_path_removed' AND project_id = ?1",
                )
                .map_err(|e| format!("prepare list_gone_codegraph_extras: {}", e))?;
            let it = stmt
                .query_map(params![project_id], |r| r.get::<_, String>(0))
                .map_err(|e| format!("query list_gone_codegraph_extras: {}", e))?;
            it.collect::<Result<Vec<_>, _>>()
                .map_err(|e| format!("collect list_gone_codegraph_extras: {}", e))?
        };
        for detail in details {
            // An unparseable detail is not positive knowledge: skip it.
            let Ok(v) = serde_json::from_str::<serde_json::Value>(&detail) else {
                continue;
            };
            if let Some(path) = v.get("path").and_then(serde_json::Value::as_str) {
                if !path.is_empty() && !present.contains(path) {
                    gone.insert(path.to_string());
                }
            }
        }
        Ok(gone.into_iter().collect())
    }

    /// Get a single extra-path row by (project_id, path). Returns
    /// `None` if the row is absent. Used by the toggle/remove/sync
    /// commands to confirm the row exists before mutating.
    pub fn get_codegraph_extra(
        &self,
        project_id: &str,
        path: &str,
    ) -> Result<Option<CodegraphExtraPathRow>, String> {
        let guard = self.lock();
        guard
            .query_row(
                "SELECT project_id, path, label, added_at,
                        last_indexed_at, last_indexed_commit, enabled
                 FROM project_codegraph_extra_paths
                 WHERE project_id = ?1 AND path = ?2",
                params![project_id, path],
                row_to_extra,
            )
            .optional()
            .map_err(|e| format!("get_codegraph_extra: {}", e))
    }

    /// Insert a new extra-path row. Returns the canonical row (so the
    /// caller doesn't need a follow-up SELECT to get `added_at`).
    ///
    /// Caller MUST canonicalise `path` BEFORE calling this — absolute,
    /// canonicalised via `Path::canonicalize`, forward-slash form,
    /// trailing separator stripped. This module performs NO path
    /// validation; SQL would silently store any string.
    ///
    /// Returns an error if a row with the same (project_id, path)
    /// already exists (PRIMARY KEY constraint). The Tauri command
    /// layer maps the "UNIQUE constraint failed" message to a
    /// friendly "duplicate path" error before surfacing.
    pub fn add_codegraph_extra(
        &self,
        project_id: &str,
        path: &str,
        label: Option<&str>,
    ) -> Result<CodegraphExtraPathRow, String> {
        let now = Utc::now().timestamp_millis();
        {
            let guard = self.lock();
            guard
                .execute(
                    "INSERT INTO project_codegraph_extra_paths
                     (project_id, path, label, added_at, enabled)
                     VALUES (?1, ?2, ?3, ?4, 1)",
                    params![project_id, path, label, now],
                )
                .map_err(|e| format!("add_codegraph_extra: {}", e))?;
        }
        self.invalidate_codegraph_reconcile_stamps(project_id);
        Ok(CodegraphExtraPathRow {
            project_id: project_id.to_string(),
            path: path.to_string(),
            label: label.map(str::to_string),
            added_at: now,
            last_indexed_at: None,
            last_indexed_commit: None,
            enabled: true,
        })
    }

    /// Remove an extra-path row. Returns the number of rows deleted
    /// (0 = the row didn't exist; 1 = removed). The caller decides
    /// whether 0 is an error.
    pub fn remove_codegraph_extra(&self, project_id: &str, path: &str) -> Result<usize, String> {
        let guard = self.lock();
        let removed = guard
            .execute(
                "DELETE FROM project_codegraph_extra_paths
                 WHERE project_id = ?1 AND path = ?2",
                params![project_id, path],
            )
            .map_err(|e| format!("remove_codegraph_extra: {}", e))?;
        drop(guard);
        if removed > 0 {
            self.invalidate_codegraph_reconcile_stamps(project_id);
        }
        Ok(removed)
    }

    /// Toggle a row's `enabled` flag. Returns the number of rows
    /// updated (0 = row absent; 1 = flipped). The caller maps 0 to
    /// "row not found" at the command layer.
    ///
    /// `last_indexed_at` is display history. Disable clears
    /// `last_indexed_commit`: the objects were purged, so re-enabling must
    /// rebuild from a full walk rather than diff against an empty graph.
    pub fn set_codegraph_extra_enabled(
        &self,
        project_id: &str,
        path: &str,
        enabled: bool,
    ) -> Result<usize, String> {
        let guard = self.lock();
        let updated = guard
            .execute(
                "UPDATE project_codegraph_extra_paths
                 SET enabled = ?1,
                     last_indexed_commit = CASE
                         WHEN ?1 = 0 THEN NULL ELSE last_indexed_commit END
                 WHERE project_id = ?2 AND path = ?3",
                params![enabled as i32, project_id, path],
            )
            .map_err(|e| format!("set_codegraph_extra_enabled: {}", e))?;
        drop(guard);
        if updated > 0 {
            self.invalidate_codegraph_reconcile_stamps(project_id);
        }
        Ok(updated)
    }

    /// Record a successful analyze pass for a single extra path.
    /// Updates `last_indexed_at` (always) and `last_indexed_commit`
    /// (when the caller resolved a SHA for the path's git HEAD;
    /// non-git roots pass `None` and the column stays NULL or its
    /// prior value — we explicitly set NULL on a non-git pass so a
    /// repo that loses its `.git` between analyzes doesn't carry a
    /// stale SHA).
    ///
    /// Returns the number of rows updated. 0 means the (project,
    /// path) row vanished between the analyzer invocation and this
    /// post-write — the caller should treat that as the row having
    /// been removed mid-analyze and skip the timestamp write rather
    /// than re-inserting (the analyze was speculative; we don't want
    /// to resurrect a deleted row).
    pub fn update_codegraph_extra_last_indexed(
        &self,
        project_id: &str,
        path: &str,
        last_indexed_at: i64,
        last_indexed_commit: Option<&str>,
    ) -> Result<usize, String> {
        let guard = self.lock();
        guard
            .execute(
                "UPDATE project_codegraph_extra_paths
                 SET last_indexed_at = ?1, last_indexed_commit = ?2
                 WHERE project_id = ?3 AND path = ?4",
                params![last_indexed_at, last_indexed_commit, project_id, path,],
            )
            .map_err(|e| format!("update_codegraph_extra_last_indexed: {}", e))
    }
}

// ─── One home: "sync ONE extra path" (v0.2.100 W5R-04) ────────────────────

/// Analyzer argv (everything AFTER `analyze_code_graph.py`) for syncing ONE
/// extra path into the project's own code-graph collections.
///
/// The single source of the shape used by BOTH triggers: the panel's manual
/// Sync button (`commands::project_codegraph_extras::sync_project_codegraph_
/// extra_path`) and the automatic Stop-drain refresh
/// (`vco_lib/codegraph_extras_refresh.py::build_extra_sync_argv`, which MUST
/// MATCH this fn — both sides assert the committed table
/// `tests/fixtures/codegraph_extra_sync_argv.json`).
///
/// `--since-commit` is emitted only for an incremental run that knows the
/// last indexed commit; without one an incremental run would diff only
/// `HEAD~1`, so callers without a commit should run a full pass.
///
/// `primary_root` (the project's own folder) adds `--primary-root`, so the
/// analyzer refuses an extra path that overlaps the project (v0.2.102 W6-CGD,
/// the rule in `vco_lib/codegraph_extra_overlap.py`).
pub fn extra_path_sync_args(
    path: &str,
    prefix: &str,
    incremental: bool,
    since_commit: Option<&str>,
    primary_root: Option<&str>,
) -> Vec<String> {
    let mut args = vec![
        path.to_string(),
        "--project".to_string(),
        prefix.to_string(),
        "--json-progress".to_string(),
        // v0.2.100: `path` is analyzed AS the repo root here, so the
        // analyzer must never delete a row it cannot prove is this path's
        // (a legacy row with an empty `project_source` is the primary's).
        "--as-extra-path".to_string(),
        // v0.2.111 H4: an extra never indexes its own `.claude/` — explicit,
        // so the analyzer's orchestrator-clone autodetect cannot add rows the
        // multi-root walk and the daily sweep (both `.claude` OFF) delete.
        "--no-index-dot-claude".to_string(),
    ];
    if let Some(root) = primary_root.filter(|r| !r.is_empty()) {
        args.push("--primary-root".to_string());
        args.push(root.to_string());
    }
    if incremental {
        args.push("--incremental".to_string());
        if let Some(sha) = since_commit.map(str::trim).filter(|s| !s.is_empty()) {
            args.push("--since-commit".to_string());
            args.push(sha.to_string());
        }
    }
    args
}

/// Does an extra path need a re-index? True iff its repo HEAD is known and
/// differs from `last_indexed_commit` (a never-indexed git path is stale; a
/// non-git path — no HEAD — never is). The ONE rule behind both the panel's
/// "stale" badge and the automatic Stop-drain refresh; MUST MATCH
/// `vco_lib/codegraph_extras_refresh.py::extra_path_is_stale` (both assert
/// `stale_cases` in `tests/fixtures/codegraph_extra_sync_argv.json`).
pub fn extra_path_is_stale(head: Option<&str>, last_indexed_commit: Option<&str>) -> bool {
    match head.map(str::trim).filter(|h| !h.is_empty()) {
        None => false,
        Some(h) => last_indexed_commit.map(str::trim) != Some(h),
    }
}

/// Outcome of one successful single-extra-path analyzer run, as recorded by
/// [`Db::record_codegraph_extra_indexed`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExtraPathIndexedRun<'a> {
    /// Repo HEAD the run indexed (`None` for a non-git extra path).
    pub commit: Option<&'a str>,
    pub files_analyzed: u64,
    pub entities_indexed: u64,
    pub duration_ms: u64,
    /// Which trigger ran it: `"manual_sync"` (panel button) or
    /// `"stop_drain"` (automatic, via the hub route).
    pub trigger: &'a str,
}

impl Db {
    /// Record a successful sync of ONE extra path — the single writer path
    /// shared by the panel's Sync button and the hub route
    /// `POST /api/v1/projects/{id}/codegraph/extras/indexed` (v0.2.100
    /// W5R-04). Three effects, in order:
    ///   1. `last_indexed_at` / `last_indexed_commit` on the row (Err when no
    ///      row matches — the row was removed mid-run; nothing is resurrected);
    ///   2. the `code_graph_builds` upsert (V52-Z — so "last successful build"
    ///      reflects extra-path activity; best-effort, warned on failure);
    ///   3. the `codegraph_extra_path_synced` audit row (best-effort).
    pub fn record_codegraph_extra_indexed(
        &self,
        project_id: &str,
        path: &str,
        run: &ExtraPathIndexedRun<'_>,
    ) -> Result<(), String> {
        let now = Utc::now().timestamp_millis();
        let n = self.update_codegraph_extra_last_indexed(project_id, path, now, run.commit)?;
        if n == 0 {
            return Err(format!(
                "no extra-path row at '{}' for project {}",
                path, project_id
            ));
        }
        let duration_ms = run.duration_ms as i64;
        if let Err(e) = self.upsert_code_graph_build(
            project_id,
            "success",
            Some(now - duration_ms),
            Some(now),
            Some(duration_ms),
            u32::try_from(run.files_analyzed).unwrap_or(u32::MAX),
            None,
            false,
            None,
            None,
        ) {
            tracing::warn!(
                "[vct] warning: V52-Z code_graph_builds upsert failed for project {}: {}",
                project_id,
                e
            );
        }
        let _ = self.audit(
            "codegraph_extra_path_synced",
            Some(project_id),
            None,
            &serde_json::json!({
                "path": path,
                "commit": run.commit,
                "files_scanned": run.files_analyzed,
                "entities_indexed": run.entities_indexed,
                "duration_ms": run.duration_ms,
                "prune_stale": false,
                "trigger": run.trigger,
            }),
        );
        Ok(())
    }
}

// ─── Row mapping ──────────────────────────────────────────────────────────

fn row_to_extra(r: &rusqlite::Row) -> rusqlite::Result<CodegraphExtraPathRow> {
    let enabled_i: i32 = r.get(6)?;
    Ok(CodegraphExtraPathRow {
        project_id: r.get(0)?,
        path: r.get(1)?,
        label: r.get(2)?,
        added_at: r.get(3)?,
        last_indexed_at: r.get(4)?,
        last_indexed_commit: r.get(5)?,
        enabled: enabled_i != 0,
    })
}

// ═══════════════════════════════════════════════════════════════════════
// Tests
// ═══════════════════════════════════════════════════════════════════════

#[cfg(test)]
mod tests {
    use super::*;
    use crate::db::models::ProjectHost;

    fn make_db_with_project(project_id: &str, name: &str) -> Db {
        let db = Db::open_in_memory().expect("in-memory db");
        let slug = db.generate_unique_slug(name).unwrap();
        let folder = if cfg!(windows) {
            format!(r"C:\tmp\{}", project_id)
        } else {
            format!("/tmp/{}", project_id)
        };
        db.insert_project(project_id, name, &folder, ProjectHost::Base, &slug)
            .unwrap();
        db
    }

    // ─── v0.2.100 W5R-04: argv one-home + record writer ─────────────────

    /// Both argv builders (this fn and the Python Stop-drain refresh) assert
    /// the same committed table, so the two triggers cannot drift.
    #[test]
    fn extra_path_sync_args_matches_shared_fixture() {
        let raw = std::fs::read_to_string(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../../tests/fixtures/codegraph_extra_sync_argv.json"
        ))
        .expect("shared argv fixture");
        let v: serde_json::Value = serde_json::from_str(&raw).unwrap();
        let cases = v["cases"].as_array().unwrap();
        assert!(cases.len() >= 4);
        for c in cases {
            let got = extra_path_sync_args(
                c["path"].as_str().unwrap(),
                c["prefix"].as_str().unwrap(),
                c["incremental"].as_bool().unwrap(),
                c["since_commit"].as_str(),
                c["primary_root"].as_str(),
            );
            let want: Vec<String> = c["argv"]
                .as_array()
                .unwrap()
                .iter()
                .map(|x| x.as_str().unwrap().to_string())
                .collect();
            assert_eq!(got, want, "case {}", c["name"]);
        }
    }

    #[test]
    fn extra_path_is_stale_matches_shared_fixture() {
        let raw = std::fs::read_to_string(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../../tests/fixtures/codegraph_extra_sync_argv.json"
        ))
        .unwrap();
        let v: serde_json::Value = serde_json::from_str(&raw).unwrap();
        for c in v["stale_cases"].as_array().unwrap() {
            assert_eq!(
                extra_path_is_stale(c["head"].as_str(), c["last"].as_str()),
                c["stale"].as_bool().unwrap(),
                "{c}"
            );
        }
    }

    #[test]
    fn record_codegraph_extra_indexed_updates_row_build_and_audit() {
        let db = make_db_with_project("p1", "Acme");
        db.add_codegraph_extra("p1", "/opt/clone", None).unwrap();
        db.record_codegraph_extra_indexed(
            "p1",
            "/opt/clone",
            &ExtraPathIndexedRun {
                commit: Some("deadbeef"),
                files_analyzed: 3,
                entities_indexed: 9,
                duration_ms: 50,
                trigger: "stop_drain",
            },
        )
        .unwrap();
        let row = db.get_codegraph_extra("p1", "/opt/clone").unwrap().unwrap();
        assert_eq!(row.last_indexed_commit.as_deref(), Some("deadbeef"));
        assert!(row.last_indexed_at.is_some());
        let trig: String = db
            .lock()
            .query_row(
                "SELECT detail FROM audit_log WHERE operation = 'codegraph_extra_path_synced'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert!(trig.contains("stop_drain"), "{trig}");
    }

    #[test]
    fn record_codegraph_extra_indexed_refuses_missing_row() {
        let db = make_db_with_project("p1", "Acme");
        let err = db
            .record_codegraph_extra_indexed(
                "p1",
                "/opt/never-added",
                &ExtraPathIndexedRun {
                    commit: Some("x"),
                    files_analyzed: 0,
                    entities_indexed: 0,
                    duration_ms: 0,
                    trigger: "stop_drain",
                },
            )
            .unwrap_err();
        assert!(err.contains("no extra-path row"), "{err}");
        assert!(db.list_codegraph_extras("p1").unwrap().is_empty());
    }

    // ─── Add / list ─────────────────────────────────────────────────────

    #[test]
    fn add_and_list_round_trip() {
        let db = make_db_with_project("p1", "Acme");
        let row = db
            .add_codegraph_extra("p1", "/opt/sibling-repo", Some("sibling"))
            .expect("add");
        assert_eq!(row.project_id, "p1");
        assert_eq!(row.path, "/opt/sibling-repo");
        assert_eq!(row.label.as_deref(), Some("sibling"));
        assert!(row.enabled);
        assert!(row.last_indexed_at.is_none());
        assert!(row.last_indexed_commit.is_none());
        assert!(row.added_at > 0);

        let listed = db.list_codegraph_extras("p1").unwrap();
        assert_eq!(listed.len(), 1);
        assert_eq!(listed[0].path, "/opt/sibling-repo");
        assert_eq!(listed[0].label.as_deref(), Some("sibling"));
    }

    #[test]
    fn add_without_label_returns_none_label() {
        let db = make_db_with_project("p1", "Acme");
        let row = db.add_codegraph_extra("p1", "/opt/no-label", None).unwrap();
        assert!(row.label.is_none());
        let listed = db.list_codegraph_extras("p1").unwrap();
        assert!(listed[0].label.is_none());
    }

    #[test]
    fn add_duplicate_returns_unique_error() {
        let db = make_db_with_project("p1", "Acme");
        db.add_codegraph_extra("p1", "/opt/dup", None).unwrap();
        let err = db
            .add_codegraph_extra("p1", "/opt/dup", Some("retry"))
            .unwrap_err();
        // SQLite's "UNIQUE constraint failed" — the Tauri command maps
        // this to a friendly message; the DB-level test just asserts
        // the surface is recognisable.
        assert!(
            err.to_lowercase().contains("unique") || err.to_lowercase().contains("constraint"),
            "expected UNIQUE constraint error, got: {}",
            err
        );
    }

    #[test]
    fn list_orders_newest_first_by_added_at() {
        let db = make_db_with_project("p1", "Acme");
        // Insert with monotonically increasing added_at by virtue of
        // wall-clock; cheat the test with explicit timestamps so the
        // ordering is deterministic regardless of clock granularity.
        let guard = db.lock();
        guard
            .execute(
                "INSERT INTO project_codegraph_extra_paths
                 (project_id, path, label, added_at, enabled)
                 VALUES ('p1', '/opt/oldest', NULL, 100, 1),
                        ('p1', '/opt/middle', NULL, 200, 1),
                        ('p1', '/opt/newest', NULL, 300, 1)",
                [],
            )
            .unwrap();
        drop(guard);

        let listed = db.list_codegraph_extras("p1").unwrap();
        assert_eq!(listed.len(), 3);
        assert_eq!(listed[0].path, "/opt/newest");
        assert_eq!(listed[1].path, "/opt/middle");
        assert_eq!(listed[2].path, "/opt/oldest");
    }

    #[test]
    fn list_empty_for_unknown_project() {
        let db = make_db_with_project("p1", "Acme");
        let listed = db.list_codegraph_extras("nonexistent").unwrap();
        assert!(listed.is_empty());
    }

    // ─── get_codegraph_extra ────────────────────────────────────────────

    #[test]
    fn get_returns_existing_row() {
        let db = make_db_with_project("p1", "Acme");
        db.add_codegraph_extra("p1", "/opt/x", Some("xname"))
            .unwrap();
        let row = db
            .get_codegraph_extra("p1", "/opt/x")
            .unwrap()
            .expect("row exists");
        assert_eq!(row.path, "/opt/x");
        assert_eq!(row.label.as_deref(), Some("xname"));
    }

    #[test]
    fn get_returns_none_for_missing_row() {
        let db = make_db_with_project("p1", "Acme");
        let row = db.get_codegraph_extra("p1", "/opt/ghost").unwrap();
        assert!(row.is_none());
    }

    // ─── Enabled toggle ─────────────────────────────────────────────────

    #[test]
    fn set_enabled_flips_flag() {
        let db = make_db_with_project("p1", "Acme");
        db.add_codegraph_extra("p1", "/opt/x", None).unwrap();
        assert!(
            db.get_codegraph_extra("p1", "/opt/x")
                .unwrap()
                .unwrap()
                .enabled
        );

        let n = db
            .set_codegraph_extra_enabled("p1", "/opt/x", false)
            .unwrap();
        assert_eq!(n, 1);
        assert!(
            !db.get_codegraph_extra("p1", "/opt/x")
                .unwrap()
                .unwrap()
                .enabled
        );

        let n = db
            .set_codegraph_extra_enabled("p1", "/opt/x", true)
            .unwrap();
        assert_eq!(n, 1);
        assert!(
            db.get_codegraph_extra("p1", "/opt/x")
                .unwrap()
                .unwrap()
                .enabled
        );
    }

    #[test]
    fn set_enabled_returns_zero_for_missing_row() {
        let db = make_db_with_project("p1", "Acme");
        let n = db
            .set_codegraph_extra_enabled("p1", "/opt/ghost", false)
            .unwrap();
        assert_eq!(n, 0);
    }

    #[test]
    fn list_enabled_filters_out_disabled() {
        let db = make_db_with_project("p1", "Acme");
        db.add_codegraph_extra("p1", "/opt/a", None).unwrap();
        db.add_codegraph_extra("p1", "/opt/b", None).unwrap();
        db.add_codegraph_extra("p1", "/opt/c", None).unwrap();
        db.set_codegraph_extra_enabled("p1", "/opt/b", false)
            .unwrap();

        let all = db.list_codegraph_extras("p1").unwrap();
        assert_eq!(all.len(), 3);
        let enabled = db.list_enabled_codegraph_extras("p1").unwrap();
        assert_eq!(enabled.len(), 2);
        let paths: Vec<&str> = enabled.iter().map(|r| r.path.as_str()).collect();
        assert!(paths.contains(&"/opt/a"));
        assert!(paths.contains(&"/opt/c"));
        assert!(!paths.contains(&"/opt/b"));
    }

    #[test]
    fn disable_clears_the_commit_baseline_for_a_full_reindex() {
        let db = make_db_with_project("p1", "Acme");
        db.add_codegraph_extra("p1", "/opt/x", None).unwrap();
        db.update_codegraph_extra_last_indexed("p1", "/opt/x", 1_700_000_000_000, Some("abc123"))
            .unwrap();

        // The timestamp is display history, but the commit cannot survive a
        // purge: re-enable must not incrementally diff from a graph that is empty.
        db.set_codegraph_extra_enabled("p1", "/opt/x", false)
            .unwrap();
        let row = db.get_codegraph_extra("p1", "/opt/x").unwrap().unwrap();
        assert!(!row.enabled);
        assert_eq!(row.last_indexed_at, Some(1_700_000_000_000));
        assert_eq!(row.last_indexed_commit, None);

        db.set_codegraph_extra_enabled("p1", "/opt/x", true)
            .unwrap();
        let row = db.get_codegraph_extra("p1", "/opt/x").unwrap().unwrap();
        assert!(row.enabled);
        assert_eq!(row.last_indexed_at, Some(1_700_000_000_000));
        assert_eq!(row.last_indexed_commit, None);
    }

    #[test]
    fn every_mutation_invalidates_the_reconcile_and_purge_stamps() {
        let temp = tempfile::tempdir().unwrap();
        let db = Db::open_in_memory().unwrap();
        let slug = db.generate_unique_slug("Acme").unwrap();
        db.insert_project(
            "p1",
            "Acme",
            &temp.path().to_string_lossy(),
            ProjectHost::Base,
            &slug,
        )
        .unwrap();
        let state = temp.path().join(".claude/state");
        std::fs::create_dir_all(&state).unwrap();
        let names = [
            "codegraph_extra_keep_hash.json",
            "codegraph_extra_refresh_hash.ts",
            "codegraph_extra_nongit_hash.json",
            "codegraph_path_reconcile.ts",
            "codegraph_path_reconcile_hash.ts",
        ];
        let plant = || {
            for name in names {
                std::fs::write(state.join(name), "owed").unwrap();
            }
        };
        let assert_cleared = || {
            for name in names {
                assert!(!state.join(name).exists(), "{name} survived a mutation");
            }
        };

        plant();
        db.add_codegraph_extra("p1", "/opt/x", None).unwrap();
        assert_cleared();
        plant();
        db.set_codegraph_extra_enabled("p1", "/opt/x", false)
            .unwrap();
        assert_cleared();
        plant();
        db.set_codegraph_extra_enabled("p1", "/opt/x", true)
            .unwrap();
        assert_cleared();
        plant();
        db.remove_codegraph_extra("p1", "/opt/x").unwrap();
        assert_cleared();
    }

    // ─── Remove ─────────────────────────────────────────────────────────

    #[test]
    fn remove_deletes_row() {
        let db = make_db_with_project("p1", "Acme");
        db.add_codegraph_extra("p1", "/opt/x", None).unwrap();
        let n = db.remove_codegraph_extra("p1", "/opt/x").unwrap();
        assert_eq!(n, 1);
        assert!(db.list_codegraph_extras("p1").unwrap().is_empty());
    }

    #[test]
    fn remove_returns_zero_for_missing_row() {
        let db = make_db_with_project("p1", "Acme");
        let n = db.remove_codegraph_extra("p1", "/opt/ghost").unwrap();
        assert_eq!(n, 0);
    }

    // ─── last_indexed_at / _commit ──────────────────────────────────────

    #[test]
    fn update_last_indexed_records_both_columns() {
        let db = make_db_with_project("p1", "Acme");
        db.add_codegraph_extra("p1", "/opt/x", None).unwrap();
        let n = db
            .update_codegraph_extra_last_indexed(
                "p1",
                "/opt/x",
                1_700_000_000_000,
                Some("deadbeef"),
            )
            .unwrap();
        assert_eq!(n, 1);
        let row = db.get_codegraph_extra("p1", "/opt/x").unwrap().unwrap();
        assert_eq!(row.last_indexed_at, Some(1_700_000_000_000));
        assert_eq!(row.last_indexed_commit.as_deref(), Some("deadbeef"));
    }

    #[test]
    fn update_last_indexed_with_none_commit_clears_prior_sha() {
        let db = make_db_with_project("p1", "Acme");
        db.add_codegraph_extra("p1", "/opt/x", None).unwrap();
        db.update_codegraph_extra_last_indexed("p1", "/opt/x", 1, Some("old-sha"))
            .unwrap();
        // Subsequent analyze on a non-git path: commit becomes NULL.
        db.update_codegraph_extra_last_indexed("p1", "/opt/x", 2, None)
            .unwrap();
        let row = db.get_codegraph_extra("p1", "/opt/x").unwrap().unwrap();
        assert_eq!(row.last_indexed_at, Some(2));
        assert!(
            row.last_indexed_commit.is_none(),
            "non-git follow-up analyze must clear the SHA so we don't \
             carry a stale value"
        );
    }

    #[test]
    fn update_last_indexed_returns_zero_for_missing_row() {
        let db = make_db_with_project("p1", "Acme");
        let n = db
            .update_codegraph_extra_last_indexed("p1", "/opt/ghost", 1, None)
            .unwrap();
        assert_eq!(n, 0);
    }

    // ─── Cascade on project delete ──────────────────────────────────────

    #[test]
    fn cascade_deletes_extras_when_project_dropped() {
        let db = make_db_with_project("pA", "A");
        let slug = db.generate_unique_slug("B").unwrap();
        db.insert_project(
            "pB",
            "B",
            if cfg!(windows) {
                r"C:\tmp\pB-cas-ext"
            } else {
                "/tmp/pB-cas-ext"
            },
            ProjectHost::Base,
            &slug,
        )
        .unwrap();

        db.add_codegraph_extra("pA", "/opt/x", None).unwrap();
        db.add_codegraph_extra("pA", "/opt/y", Some("ylabel"))
            .unwrap();
        db.add_codegraph_extra("pB", "/opt/z", None).unwrap();

        // Delete project A — its 2 extras die; B's row survives.
        {
            let guard = db.lock();
            guard
                .execute("DELETE FROM projects WHERE id = ?1", params!["pA"])
                .unwrap();
        }
        assert!(db.list_codegraph_extras("pA").unwrap().is_empty());
        assert_eq!(db.list_codegraph_extras("pB").unwrap().len(), 1);
    }

    #[test]
    fn cascade_leaves_no_dangling_fks() {
        let db = make_db_with_project("pA", "A");
        db.add_codegraph_extra("pA", "/opt/x", None).unwrap();
        db.add_codegraph_extra("pA", "/opt/y", None).unwrap();

        {
            let guard = db.lock();
            guard
                .execute("DELETE FROM projects WHERE id = ?1", params!["pA"])
                .unwrap();
        }

        let guard = db.lock();
        let mut stmt = guard.prepare("PRAGMA foreign_key_check").unwrap();
        let orphans: Vec<String> = stmt
            .query_map([], |r| {
                let t: String = r.get(0)?;
                Ok(t)
            })
            .unwrap()
            .filter_map(|r| r.ok())
            .collect();
        assert!(
            orphans.is_empty(),
            "PRAGMA foreign_key_check found dangling refs after \
             project delete: {:?}",
            orphans
        );
    }

    // ─── Per-project isolation ──────────────────────────────────────────

    #[test]
    fn extras_are_isolated_per_project() {
        let db = make_db_with_project("pA", "A");
        let slug = db.generate_unique_slug("B").unwrap();
        db.insert_project(
            "pB",
            "B",
            if cfg!(windows) {
                r"C:\tmp\pB-iso-ext"
            } else {
                "/tmp/pB-iso-ext"
            },
            ProjectHost::Base,
            &slug,
        )
        .unwrap();

        // Same path can be an extra for BOTH projects (PK is composite).
        db.add_codegraph_extra("pA", "/opt/shared-sibling", None)
            .unwrap();
        db.add_codegraph_extra("pB", "/opt/shared-sibling", Some("from-B"))
            .unwrap();

        let a = db.list_codegraph_extras("pA").unwrap();
        let b = db.list_codegraph_extras("pB").unwrap();
        assert_eq!(a.len(), 1);
        assert_eq!(b.len(), 1);
        assert!(a[0].label.is_none());
        assert_eq!(b[0].label.as_deref(), Some("from-B"));
    }

    // ─── Migration accepts the rows ─────────────────────────────────────

    #[test]
    fn migration_026_creates_the_table() {
        let db = Db::open_in_memory().expect("in-memory db");
        let guard = db.lock();
        let exists: i64 = guard
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master
                 WHERE type = 'table' AND name = 'project_codegraph_extra_paths'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(exists, 1, "migration 026 must create the table");

        let max_v: u32 = guard
            .query_row(
                "SELECT COALESCE(MAX(version), 0) FROM _schema_migrations",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert!(max_v >= 26, "expected at least version 26, got {}", max_v);
    }

    // ─── v0.2.105: positive knowledge of a removed / disabled extra ─────

    /// ACT: a disabled row and a removed row WITH its audit entry are gone;
    /// LEAVE-ALONE: an enabled row, a removal without an audit trail, a
    /// re-added path, another project's removal, and a malformed detail.
    #[test]
    fn list_gone_codegraph_extras_is_positive_knowledge_only() {
        let db = make_db_with_project("pA", "Acme");
        let slug_b = db.generate_unique_slug("Beta").unwrap();
        db.insert_project("pB", "Beta", "/tmp/pB", ProjectHost::Base, &slug_b)
            .unwrap();
        db.add_codegraph_extra("pA", "/opt/enabled", None).unwrap();
        db.add_codegraph_extra("pA", "/opt/disabled", None).unwrap();
        db.set_codegraph_extra_enabled("pA", "/opt/disabled", false)
            .unwrap();
        db.add_codegraph_extra("pA", "/opt/readded", None).unwrap();
        let removed = |pid: &str, path: &str| {
            db.audit(
                "codegraph_extra_path_removed",
                Some(pid),
                None,
                &serde_json::json!({ "path": path }),
            )
            .unwrap();
        };
        removed("pA", "/opt/removed");
        removed("pA", "/opt/readded"); // removed earlier, row is back now
        removed("pB", "/opt/other-project");
        db.audit(
            "codegraph_extra_path_removed",
            Some("pA"),
            None,
            &serde_json::json!({ "not_a_path": 1 }),
        )
        .unwrap();
        // A removal with no audit trail: the row is just gone.
        db.add_codegraph_extra("pA", "/opt/silent", None).unwrap();
        db.remove_codegraph_extra("pA", "/opt/silent").unwrap();

        let gone = db.list_gone_codegraph_extras("pA").unwrap();
        assert_eq!(
            gone,
            vec!["/opt/disabled".to_string(), "/opt/removed".to_string()]
        );
        assert!(
            db.list_gone_codegraph_extras("pB").unwrap() == vec!["/opt/other-project".to_string()]
        );
    }

    /// A read that cannot run is an `Err` — never an empty "nothing gone".
    #[test]
    fn list_gone_codegraph_extras_read_failure_is_an_error() {
        let db = make_db_with_project("pA", "Acme");
        db.lock()
            .execute_batch("DROP TABLE project_codegraph_extra_paths")
            .unwrap();
        assert!(db.list_gone_codegraph_extras("pA").is_err());
    }
}
