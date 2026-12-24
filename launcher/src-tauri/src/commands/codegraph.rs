//! Codegraph access matrix + query proxy.
//!
//! Each project's code graph is normally private to that project. The matrix
//! lets a user explicitly grant another project read access — useful when
//! an agent in project A needs to understand the structure of project B
//! (cross-project intelligence without sharing the whole KG).
//!
//! Grant semantics (must match the spec in LAUNCHER_BACKEND_API.md §4.6):
//!   - Grantor = project that OWNS the codegraph (the callee)
//!   - Grantee = project that WANTS to read it (the caller)
//!   - Self-access (grantor == grantee) is always "read"
//!   - No row OR access_level == "none" => deny
//!   - Only the user can grant; an agent calling the API cannot elevate
//!     itself because agents don't have a UI-level confirmation gesture.

use serde::{Deserialize, Serialize};
use tauri::{command, AppHandle, Emitter, Manager, State};

use crate::commands::installer::resolve_orchestrator_root;
use crate::db::code_graph_builds::{status as build_status, CodeGraphBuildRow};
use crate::db::Db;
use vct_launcher_core::process::CommandExt as _;

#[derive(Debug, Serialize)]
pub struct ProjectRef {
    pub id: String,
    pub name: String,
}

#[derive(Debug, Serialize)]
pub struct CodegraphAccessMatrix {
    pub project_id: String,
    pub can_read_from: Vec<ProjectRef>, // others whose codegraph I can read
    pub readable_by: Vec<ProjectRef>,   // others who can read MY codegraph
}

#[command]
pub async fn codegraph_list_access(
    project_id: String,
    db: State<'_, Db>,
) -> Result<CodegraphAccessMatrix, String> {
    let grants_to = db.codegraph_list_grants_to(&project_id)?; // rows where I am grantee
    let grants_from = db.codegraph_list_grants_from(&project_id)?; // rows where I am grantor

    let resolve = |ids: Vec<(String, String)>| -> Result<Vec<ProjectRef>, String> {
        let mut out = Vec::new();
        for (other_id, level) in ids {
            if level != "read" {
                continue;
            }
            let Some(p) = db.get_project(&other_id)? else {
                continue;
            };
            out.push(ProjectRef {
                id: p.id,
                name: p.name,
            });
        }
        Ok(out)
    };

    Ok(CodegraphAccessMatrix {
        project_id: project_id.clone(),
        can_read_from: resolve(grants_to)?,
        readable_by: resolve(grants_from)?,
    })
}

#[derive(Debug, Deserialize)]
pub struct CodegraphGrantReq {
    pub grantor_project_id: String,
    pub grantee_project_id: String,
    pub access_level: String, // "read" | "none"
}

#[command]
pub async fn codegraph_grant_access(
    req: CodegraphGrantReq,
    app: tauri::AppHandle,
    db: State<'_, Db>,
) -> Result<(), String> {
    // Both projects must exist.
    db.get_project(&req.grantor_project_id)?
        .ok_or_else(|| format!("grantor project {} not found", req.grantor_project_id))?;
    db.get_project(&req.grantee_project_id)?
        .ok_or_else(|| format!("grantee project {} not found", req.grantee_project_id))?;

    if req.grantor_project_id == req.grantee_project_id {
        return Err(
            "a project always has read access to its own codegraph — grant is a no-op".into(),
        );
    }

    db.codegraph_grant(
        &req.grantor_project_id,
        &req.grantee_project_id,
        &req.access_level,
    )?;
    db.audit(
        "codegraph_grant",
        Some(&req.grantor_project_id),
        None,
        &serde_json::json!({
            "grantee": req.grantee_project_id,
            "access_level": req.access_level,
        }),
    )?;
    // P1-D (2026-05-08): refresh the GRANTEE's env files (the access list
    // is keyed on grantee → which projects this grantee can read), so a
    // running Claude Code session in the grantee's terminal picks up
    // VCT_CODE_GRAPH_ACCESS_LIST without a restart. Soft-fail.
    //
    // F3: the re-projection is a Python subprocess (300 s cap), so it runs
    // on the blocking pool, not a tokio worker. A join failure is soft-fail
    // too — the grant row above already committed.
    let grantee_id = req.grantee_project_id.clone();
    if let Err(e) = crate::commands::blocking::run_with_db_on_blocking_pool(
        app,
        "codegraph_grant_access env re-projection",
        move |db| {
            let _ = crate::commands::projects_v2::refresh_project_env_with_db(db, &grantee_id);
        },
    )
    .await
    {
        tracing::warn!(
            "[vct] warning: codegraph_grant_access: {} (grant already committed)",
            e
        );
    }
    Ok(())
}

// ─── Gap 2: initial code-graph build on project create ────────────────────
//
// When a user creates a project we kick off `code-graph-analyze` in the
// background so `search_code_graph` returns useful results out of the
// box (rather than the user having to drop into a terminal). The build
// status is persisted in `code_graph_builds` and live progress is
// emitted on the `code-graph-build-progress` Tauri event.
//
// Behaviour:
//   1. `create_project_v2` calls `spawn_build` AFTER the project
//      row is inserted. The spawn is fire-and-forget — project create
//      returns immediately to the user.
//   2. Pre-check: if the project folder has no supported source files
//      within depth 3, we record status='skipped' and stop. This avoids
//      a needless multi-second analyzer startup for empty / asset-only
//      folders.
//   3. Otherwise: shell out to `<orchestrator>/.claude/scripts/code-graph-analyze`
//      capturing stdout+stderr. Tail last 4 KiB into log_tail. Parse
//      "Files analyzed: N" from stdout.
//
// Failure isolation: ANY failure of this background task (analyzer not
// found, Weaviate down, subprocess crash) is recorded in the row's
// `error_message` and emitted as a terminal `failed` event. It is NEVER
// propagated to the create_project_v2 caller — the user has already
// gotten their `ProjectView` back by the time this runs.

const BUILD_EVENT: &str = "code-graph-build-progress";

/// Tauri-event payload + DTO for `get_code_graph_build_status`.
///
/// Mirrors `CodeGraphBuildRow` but in a public-API shape: timestamps in
/// ISO 8601 (so the GUI doesn't have to convert epoch-ms), explicit
/// optionals, and a `current_phase` string for live progress events.
#[derive(Debug, Clone, Serialize)]
pub struct CodeGraphBuildView {
    pub project_id: String,
    pub status: String,
    pub started_at_iso: Option<String>,
    pub finished_at_iso: Option<String>,
    pub duration_ms: Option<i64>,
    pub files_analyzed: u32,
    pub languages: Vec<String>,
    /// DEPRECATED (v0.2.73 CG-3): Joern CFG/PDG extraction was removed (zero
    /// readers of `cfg_summary` / `data_flow_vars`), so this is CONSTANT FALSE.
    /// The field + its DB column are RETAINED (dropping the column needs a
    /// schema bump / migration); a future schema migration removes both. Do NOT
    /// wire new logic to it — it will never be true.
    pub joern_used: bool,
    pub error_message: Option<String>,
    pub log_tail: Option<String>,
    /// Live phase indicator. Only populated on `running` events emitted
    /// during the build, in this order: `"scan"`, `"analyze"` (resolving
    /// the analyzer), optionally `"migrate-identity"`, `"queued"` (waiting
    /// for the embed-admission lane), then — from the analyzer's own
    /// `--json-progress` stream — the language of the file being analysed
    /// (`"python"`, `"typescript"`, …) and finally `"cross-references"`
    /// (`vct_launcher_core::analyzer_progress::PHASE_CROSS_REFERENCES`).
    /// Always None for stored rows fetched via `get_code_graph_build_status`.
    pub current_phase: Option<String>,
    /// Files the analyzer dispatched this walk — the real total behind
    /// `files_analyzed` on a `running` event (which then counts the files
    /// finished so far). None before the analyzer reports it, on terminal
    /// events, and for an analyzer that predates the counters.
    pub files_total: Option<u32>,
    /// What the analyzer is doing right now, in its own words
    /// (`"Analyzing src/foo.py"`). Only on `running` events.
    pub current_detail: Option<String>,
}

impl CodeGraphBuildView {
    fn from_row(row: CodeGraphBuildRow) -> Self {
        Self {
            project_id: row.project_id,
            status: row.status,
            started_at_iso: row.started_at.and_then(epoch_ms_to_iso),
            finished_at_iso: row.finished_at.and_then(epoch_ms_to_iso),
            duration_ms: row.duration_ms,
            files_analyzed: row.files_analyzed,
            languages: row.languages.unwrap_or_default(),
            joern_used: row.joern_used,
            error_message: row.error_message,
            log_tail: row.log_tail,
            current_phase: None,
            files_total: None,
            current_detail: None,
        }
    }
}

fn epoch_ms_to_iso(ms: i64) -> Option<String> {
    chrono::DateTime::<chrono::Utc>::from_timestamp_millis(ms).map(|dt| dt.to_rfc3339())
}

#[command]
pub async fn get_code_graph_build_status(
    project_id: String,
    db: State<'_, Db>,
) -> Result<Option<CodeGraphBuildView>, String> {
    let row = db.get_code_graph_build(&project_id)?;

    // BUG 2 (v0.2.89) read-time guard — sibling of the one in
    // `kg_sync::get_kg_sync_status`. Only LAUNCHER-spawned rows
    // (pid IS NULL) are heartbeat-governed: a detached walk (install.py
    // resync) has no launcher ticker and is death-detected by the boot
    // pid-aliveness sweep instead, so judging it by heartbeat would
    // false-fail every live detached walk. The targeted mark re-checks
    // status + pid + staleness in its own WHERE clause (race-safe).
    if let Some(ref r) = row {
        if r.status == build_status::RUNNING && r.pid.is_none() {
            let stale_secs = crate::commands::kg_sync::heartbeat_stale_secs();
            let now_ms = chrono::Utc::now().timestamp_millis();
            if crate::db::kg_syncs::heartbeat_is_stale(
                r.heartbeat_at,
                r.started_at,
                now_ms,
                stale_secs,
            ) {
                db.mark_stale_running_code_graph_builds_failed(
                    stale_secs,
                    crate::commands::kg_sync::CODE_GRAPH_STALE_ERROR,
                    Some(&project_id),
                )?;
                return Ok(db
                    .get_code_graph_build(&project_id)?
                    .map(CodeGraphBuildView::from_row));
            }
        }
    }

    Ok(row.map(|r| view_with_detached_progress(&db, r)))
}

/// A stored row as the GUI reads it. For a RUNNING DETACHED walk the view
/// also carries the walk's latest report (`files_total`, `current_phase`,
/// `current_detail`) — the row is the only channel such a walk has, and a
/// page opened mid-walk must not wait for the next watcher event to show
/// where it is. Every other row is `from_row` unchanged.
fn view_with_detached_progress(db: &Db, row: CodeGraphBuildRow) -> CodeGraphBuildView {
    let detached_running = row.status == build_status::RUNNING && row.pid.is_some();
    let project_id = row.project_id.clone();
    let view = CodeGraphBuildView::from_row(row);
    if !detached_running {
        return view;
    }
    match db.detached_code_graph_build_progress(&project_id) {
        Ok(Some(progress)) => with_walk(
            view,
            &crate::commands::codegraph_detached_watch::walk_of(&progress),
        ),
        _ => view,
    }
}

/// Pure: `view` with the live fields of `walk` (the same three a `running`
/// event carries — see [`walk_event_payload`]).
fn with_walk(
    mut view: CodeGraphBuildView,
    walk: &vct_launcher_core::analyzer_progress::WalkProgress,
) -> CodeGraphBuildView {
    let live = walk_event_payload(&view.project_id, walk);
    if live.files_total.is_some() {
        view.files_analyzed = live.files_analyzed;
    }
    view.files_total = live.files_total;
    view.current_phase = live.current_phase;
    view.current_detail = live.current_detail;
    view
}

/// Re-trigger a code-graph build for an existing project. Marks the row
/// as `pending` and re-spawns the background task. Safe to call while
/// a previous build is still running — the new spawn will overwrite the
/// row when it transitions, and the old subprocess (if any) keeps going
/// until it finishes; whichever finishes last wins. Re-builds are rare
/// enough in practice that we don't bother with cancellation.
#[command]
pub async fn rebuild_code_graph(
    project_id: String,
    // W1+W3 wire-up / v0.2.16 (plan 1.4 — addendum H): track which
    // UUIDs the analyzer visits this run, then delete any per-project
    // code-graph object the analyzer DIDN'T visit. Handles the case
    // where source files have been deleted since the previous
    // analyze — without this, stale rows accumulate forever because
    // _dedup_insert's replace() only upserts visited UUIDs.
    //
    // Default: `true` when omitted (matches plan: "wizard checkbox
    // checked by default"). The frontend's Re-analyze button passes
    // the wizard checkbox value; legacy frontends that don't yet
    // pass the field still get the cleaning behaviour by default.
    // Pass `Some(false)` explicitly to opt out (advanced users only).
    prune_stale: Option<bool>,
    db: State<'_, Db>,
    app: AppHandle,
) -> Result<(), String> {
    let prune_stale = prune_stale.unwrap_or(true);

    let project = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;

    // Audit N-1 (v0.2.107): read the stored pass shape BEFORE the PENDING
    // write below clears it. A row the boot sweep failed after
    // MAX_BOOT_REQUEUES still carries the owed shape, so this Retry runs an
    // owed forced walk as a forced walk ([`retry_build_mode`]). A read error
    // degrades to the plain re-analyse this command always ran.
    let stored = match db.code_graph_build_pending_mode(&project.id) {
        Ok(raw) => decode_pending_mode(raw.as_deref()),
        Err(e) => {
            tracing::warn!(
                "[vct] warning: could not read the stored pass shape for {}: {}; \
                 re-analysing without --force-rewalk",
                project.id,
                e
            );
            None
        }
    };
    let mode = retry_build_mode(prune_stale, stored.as_ref());

    db.upsert_code_graph_build(
        &project.id,
        build_status::PENDING,
        Some(chrono::Utc::now().timestamp_millis()),
        None,
        None,
        0,
        None,
        false,
        None,
        None,
    )?;
    db.audit(
        "code_graph_rebuild",
        Some(&project.id),
        None,
        &serde_json::json!({
            "name": project.name,
            "prune_stale": prune_stale,
            "force_rewalk": matches!(mode, BuildMode::Full { force_rewalk: true, .. }),
        }),
    )?;

    // W3 / v0.2.16 (plan 0.9): re-analyzing a project is the most common
    // cause of new orphan generations appearing in Weaviate (the analyzer
    // may write to a different prefix after a project rename or
    // sanitizer-version bump). Reset the legacy-collections wizard's
    // dismissal flag so the next launcher boot can re-detect cleanly —
    // otherwise a user who dismissed the wizard once is stuck never
    // seeing it again even when fresh orphans appear. Soft-fail: a
    // hiccup writing to app_state must NOT block the rebuild.
    if let Err(e) = db.app_state_set_bool("legacy_codegraph_notice_dismissed", false) {
        tracing::warn!(
            "[vct] warning: failed to reset legacy_codegraph_notice_dismissed \
             after rebuild_code_graph for {}: {}. Wizard re-detection on the \
             next launcher boot may be suppressed until the user clicks \
             'Re-check for legacy collections' in Preferences.",
            project.id,
            e
        );
    }

    spawn_build(app, project.id, project.name, project.folder_path, mode);
    Ok(())
}

/// The one entry point that starts a code-graph build (project create, the
/// rebuild command, the post-bundle path, boot resume). Spawns a background
/// task and never blocks; the caller has already written the build row.
/// v0.2.107 (UPDATE-ALL): it takes an explicit [`BuildMode`] — the
/// post-bundle path runs whatever [`decide_post_bundle_codegraph_pass`]
/// decided (incremental since the recorded commit, or a forced full walk).
pub(crate) fn spawn_build(
    app: AppHandle,
    project_id: String,
    project_name: String,
    folder_path: String,
    mode: BuildMode,
) {
    // async_runtime::spawn, not tokio::spawn — sync fn, also called from
    // setup()/main thread via the boot-resume sweep (no reactor context).
    tauri::async_runtime::spawn(async move {
        run_build_task(app, project_id, project_name, folder_path, mode).await;
    });
}

/// v0.2.107 (U-1): boot-resume of a queued build with the shape its row
/// stored (`code_graph_builds.pending_mode`). The git probe runs only for a
/// stored incremental pass, inside the task (boot never waits on git); the
/// shape itself is [`resumed_build_mode`]'s.
pub(crate) fn spawn_resumed_build(
    app: AppHandle,
    project_id: String,
    project_name: String,
    folder_path: String,
    stored: Option<BuildMode>,
) {
    tauri::async_runtime::spawn(async move {
        let git = match &stored {
            Some(BuildMode::Incremental { since_commit }) => {
                probe_git_facts(
                    std::path::Path::new(&folder_path),
                    Some(since_commit.as_str()),
                )
                .await
            }
            _ => GitFacts::default(),
        };
        let mode = resumed_build_mode(stored, &git);
        tracing::info!("[vct] code-graph boot-resume of {}: {:?}", project_id, mode);
        run_build_task(app, project_id, project_name, folder_path, mode).await;
    });
}

/// Launcher-boot resume sweep (2026-05-12). Runs in two phases, after a
/// v0.2.107 (U-1) phase 0:
///
/// 0. **Requeue interrupted decided passes.** A launcher-run 'running' row
///    that still carries the pass shape a post-bundle decision stored
///    (`pending_mode`) goes back to 'pending' and is resumed in phase 2
///    with that shape — the exception to phase 1's "no silent re-spawn":
///    the pass is owed by the update, not a user action to re-confirm.
///    Bounded (audit N-1): at most `MAX_BOOT_REQUEUES` (3) boots per owed
///    pass, counted in the row (`pending_requeues`); after that the row
///    falls to phase 1 like any other and waits for the user's Retry, which
///    still runs an owed forced walk as one ([`retry_build_mode`]).
///
/// 1. **Mark stale-running rows as failed.** A 'running' row left over
///    from a previous launcher process is a stale ghost — its subprocess
///    died with the launcher. We don't silently re-spawn (per
///    `list_pending_code_graph_builds`'s long-standing contract): the
///    crash should be visible to the user as a failed banner with a
///    Retry button so they know their work was interrupted.
///
/// 2. **Re-spawn pending rows.** A 'pending' row means the previous
///    `create_project_v2` / `rebuild_code_graph` inserted the row but
///    crashed before `spawn_build` actually ran (or phase 0 put it
///    back). Re-spawn here so the build picks up on next boot, with its
///    stored shape when it has one ([`resumed_build_mode`]).
///
/// Soft-fail everywhere: a DB lookup hiccup or a missing project FK
/// must NOT block launcher boot. Each failure is logged + continued
/// past. Returns counts for the boot-log line.
///
/// Defect B (v0.2.68) — F6 boot-resume gate: `skip` is the set of project
/// IDs whose `project_setups` row is NOT terminal (the heavy create-phase
/// never finished). Those projects are RE-SPAWNED by
/// `project_setup::resume_pending_setups` (which re-runs bundle +
/// post-bundle and re-queues this build as `pending`), so resuming a build
/// against them HERE would race the bundle back onto disk — the very
/// 2026-05-06 spawn-before-bundle bug. We skip them; the resumed setup
/// re-queues + re-spawns the build in the correct order.
///
/// Called from `lib.rs::setup()` after migrations have run.
pub fn resume_pending_builds(
    app: &AppHandle,
    skip: &std::collections::HashSet<String>,
) -> (usize, usize) {
    let db = app.state::<Db>();

    // Phase 0 (v0.2.107 U-1): a launcher-run `running` row that still carries
    // the pass shape a post-bundle decision queued is a pass the launcher
    // owed and lost to its own restart (most never left the admission queue,
    // where the row reads `running`). Put it back to `pending` so phase 2
    // resumes it with that shape; failing it would turn an owed forced walk
    // into a Retry without `--force-rewalk`. Shapeless rows are untouched and
    // swept below exactly as before. Audit N-1: a row already requeued
    // MAX_BOOT_REQUEUES times (or whose count is unreadable) is NOT requeued
    // — a walk that takes the launcher down must not re-run at every start;
    // the sweep below fails it and Retry is the user's call.
    match db.requeue_interrupted_decided_code_graph_builds() {
        Ok(ids) if !ids.is_empty() => tracing::info!(
            "[vct] code-graph boot-resume: requeued {} interrupted decided pass(es) \
             (project ids: {:?})",
            ids.len(),
            ids
        ),
        Ok(_) => {}
        Err(e) => tracing::warn!(
            "[vct] warning: code-graph requeue of interrupted decided passes failed: {}. \
             Those rows are swept to failed below; the next update decides again.",
            e
        ),
    }

    // Phase 1: stale-running sweep — pid-aliveness-aware since R-4
    // (v0.2.73). Two row classes:
    //   * pid IS NULL — launcher-spawned build; its subprocess died with
    //     the previous launcher → stale ghost → failed (as always).
    //   * pid IS NOT NULL — DETACHED analyzer registered via the hub's
    //     codegraph-build endpoint (install.py's post-update resync). It
    //     legitimately survives launcher restarts: only a POSITIVELY dead
    //     pid flips the row to failed (making RT-5's silent mid-walk
    //     death visible with a Retry); alive/unknown pids are left alone.
    let mut swept = match db.mark_orphaned_running_code_graph_builds_failed(
        "launcher crashed mid-run; click Retry to re-run",
    ) {
        Ok(n) => n,
        Err(e) => {
            tracing::warn!(
                "[vct] warning: code-graph stale-running sweep failed: {}. \
                 Stale rows (if any) will appear as 'running' indefinitely; \
                 user can click Re-build code graph to recover.",
                e
            );
            0
        }
    };
    match db.sweep_dead_detached_code_graph_builds(crate::pid_is_alive) {
        Ok(failed) => {
            if !failed.is_empty() {
                tracing::warn!(
                    "[vct] code-graph sweep: {} detached walk(s) died mid-run \
                     (project ids: {:?}); rows flipped to failed",
                    failed.len(),
                    failed
                );
            }
            swept += failed.len();
        }
        Err(e) => {
            tracing::warn!(
                "[vct] warning: dead-detached code-graph sweep failed: {}. \
                 Detached 'running' rows (if any) keep their pill until the \
                 next boot; user can click Re-build code graph to recover.",
                e
            );
        }
    }

    // Phase 2: respawn pending. We resolve project name/folder per id
    // because `spawn_resumed_build` needs both. Drop projects that no
    // longer exist (cascade-delete should already have removed their
    // build row, but defend against missed-cascades just in case).
    let pending_ids = match db.list_pending_code_graph_builds() {
        Ok(v) => v,
        Err(e) => {
            tracing::warn!(
                "[vct] warning: code-graph pending-list lookup failed: {}. \
                 Queued builds (if any) will not auto-resume this boot.",
                e
            );
            return (swept, 0);
        }
    };

    let mut respawned = 0usize;
    for pid in &pending_ids {
        // F6 gate: a project whose async setup is still incomplete is being
        // re-driven by `resume_pending_setups`; skip it here so we don't
        // spawn a build before the resumed setup re-lands the bundle.
        if skip.contains(pid) {
            continue;
        }
        let project = match db.get_project(pid) {
            Ok(Some(p)) => p,
            Ok(None) => {
                tracing::warn!(
                    "[vct] warning: pending code-graph build references missing project {}; skipping",
                    pid
                );
                continue;
            }
            Err(e) => {
                tracing::warn!(
                    "[vct] warning: lookup for pending code-graph build {}: {}; skipping",
                    pid,
                    e
                );
                continue;
            }
        };
        // v0.2.82 (WP-3 C4): orchestrator-ROOT boot-resume skip. A legacy /
        // stale PENDING row whose folder canonicalizes to the orchestrator root
        // would, on resume, re-spawn the analyzer under the DISPLAY-name
        // identity and resurrect the dual-writer the P2 update-path skip closed
        // for the update flow (prune=false on resume, so no wipe risk — but a
        // dupe-minting risk). We REUSE the SAME pure decision helper as the
        // update path (`projects_v2::update_should_skip_root_autobuild`) rather
        // than a diverging copy, with `is_initial_create = false` (a resume is
        // never an initial create). Root is resolved DB-first via the canonical
        // resolver (portability: no literal paths); unresolvable → fail-open
        // (helper returns false → we respawn as before). On a positive match we
        // SKIP the respawn AND clear the PENDING row (mark SKIPPED) so it does
        // not resurrect on every subsequent boot.
        let orchestrator_root = crate::services::vco_lib_bridge::resolve_orchestrator_root(&db);
        let is_root = crate::commands::projects_v2::update_should_skip_root_autobuild(
            std::path::Path::new(&project.folder_path),
            orchestrator_root,
            false,
        );
        if is_root {
            // v0.2.84 (D4/P1): this boot-resume skip stays SWEEP-FREE by
            // design. Boot must stay fast — the identity sweep is owned by the
            // UPDATE flows (install.py --update via
            // `_trigger_codegraph_identity_sweep`, and the launcher update-path
            // root-skip's fire-and-forget in projects_v2.rs), NOT by boot. A
            // stale root identity is healed at the next update, not on every
            // launcher start. (Non-root boot-resume respawns run the normal
            // `spawn_resumed_build` → `migrate_stale_identities_for_build`
            // sweep as part of their build; only the root skip is sweep-free.)
            tracing::warn!(
                "[vct] code-graph boot-resume: skipping + clearing PENDING build \
                 for orchestrator-root project {} ({}). The root's code graph is \
                 rebuilt by the install.py resync (single-writer identity); \
                 respawning here would mint duplicate rows under the display-name \
                 identity.",
                project.id,
                project.folder_path
            );
            if let Err(e) = db.upsert_code_graph_build(
                &project.id,
                build_status::SKIPPED,
                Some(chrono::Utc::now().timestamp_millis()),
                Some(chrono::Utc::now().timestamp_millis()),
                Some(0),
                0,
                None,
                false,
                Some("boot-resume skipped: orchestrator root is rebuilt by install.py resync"),
                None,
            ) {
                tracing::warn!(
                    "[vct] warning: could not clear root PENDING code-graph build for {}: {}. \
                     It may re-appear as pending on the next boot (harmless — it will be \
                     skipped again).",
                    project.id,
                    e
                );
            }
            continue;
        }

        // Boot-resume of a pending row. v0.2.107 (U-1): a row queued by the
        // post-bundle decision stored its pass shape and resumes with it
        // (`resumed_build_mode`: a forced walk keeps --force-rewalk, an
        // incremental pass keeps its since-commit while that is still an
        // ancestor of HEAD). A row without a stored shape (first build, user
        // re-analyse) resumes as before: we don't know whether the original
        // rebuild_code_graph asked for prune_stale, and a resumed build is
        // more conservative than an explicit user re-analyze action, so
        // `prune_stale: false`.
        let stored = match db.code_graph_build_pending_mode(&project.id) {
            Ok(raw) => {
                let decoded = decode_pending_mode(raw.as_deref());
                if raw.is_some() && decoded.is_none() {
                    tracing::warn!(
                        "[vct] warning: unreadable stored pass shape for {} ({:?}); \
                         resuming as a plain full pass",
                        project.id,
                        raw
                    );
                }
                decoded
            }
            Err(e) => {
                tracing::warn!(
                    "[vct] warning: could not read the stored pass shape for {}: {}; \
                     resuming as a plain full pass",
                    project.id,
                    e
                );
                None
            }
        };
        spawn_resumed_build(
            app.clone(),
            project.id,
            project.name,
            project.folder_path,
            stored,
        );
        respawned += 1;
    }
    (swept, respawned)
}

/// True when the project still exists in the launcher DB. Used by
/// `run_build_task` to short-circuit if the user unregistered the
/// project mid-build (follow-up #11): we want neither an
/// `eprintln!` warning when the upsert hits a missing FK nor a
/// stray `code-graph-build-progress` event for a project the GUI
/// no longer renders. Any DB error is treated as "still exists" —
/// we'd rather emit a misleading event than swallow a real failure.
fn project_still_exists(app: &AppHandle, project_id: &str) -> bool {
    app.state::<Db>()
        .get_project(project_id)
        .map(|opt| opt.is_some())
        .unwrap_or(true)
}

/// Body of the spawned task. Errors here are recorded in the build row,
/// never propagated. Each transition emits a `code-graph-build-progress`
/// event so the GUI updates live.
///
// v0.2.72 (P5): the `.claude/` gate is resolved in `run_build_task` via
// T-GUI-DB's `codegraph_settings::resolve_codegraph_index_dot_claude`
// (explicit per-project row → host-based default). The pre-merge compile-safe
// path-based fallback (`resolve_index_dot_claude_fallback`) was removed by the
// integrator once T-GUI-DB's resolver became available — the resolver owns the
// decision, so a second heuristic here would be dead code + a drift risk.
// The Python-side default still lives in `analyze_code_graph.py`
// (`_looks_like_orchestrator_root`) for bare-CLI runs with no DB.

/// Mid-build unregister race (follow-up #11): if the user calls
/// `delete_project_v2` while this task is in flight, the DB row vanishes
/// and any subsequent upsert hits an FK violation that prints a
/// `[vct] warning: ...` to stderr. We check `project_still_exists`
/// before each major transition and exit silently if the project is
/// gone — the build's partial work doesn't matter (codegraph rows are
/// scoped to a project that's been deleted) and the user has already
/// seen the "Unregistered ..." toast.
async fn run_build_task(
    app: AppHandle,
    project_id: String,
    project_name: String,
    folder_path: String,
    mode: BuildMode,
) {
    use crate::commands::codegraph_build_progress as build_progress;
    use vct_launcher_core::activity;

    // The build is ONE activity from its first step to its result (tray,
    // panel, the banner's two lines). The task below has many exits and
    // each records its result in the build row, so the row is what ends the
    // activity; the guard ends it as interrupted when the task is dropped
    // or panics before that — no exit can leave it "running". A guard that
    // does not own the run (a detached walk of this project already holds
    // the id) ends nothing: that walk's watcher does.
    let job = activity::ActivityGuard::start(
        build_progress::WalkEntry::Build.spec(&project_id, &project_name),
    );
    run_build_task_reporting(
        app.clone(),
        project_id.clone(),
        project_name,
        folder_path,
        mode,
    )
    .await;
    let row = app
        .state::<Db>()
        .get_code_graph_build(&project_id)
        .ok()
        .flatten();
    job.finish(&build_progress::outcome_from_row(
        row.as_ref().map(|r| r.status.as_str()),
        row.as_ref().and_then(|r| r.error_message.as_deref()),
    ));
}

/// The build itself (see [`run_build_task`], which wraps it in the activity).
async fn run_build_task_reporting(
    app: AppHandle,
    project_id: String,
    project_name: String,
    folder_path: String,
    // W1+W3 wire-up / v0.2.16 (plan 1.4): a `Full { prune_stale: true }`
    // run invokes the analyzer with --prune-stale and deletes any
    // per-project code-graph object it did NOT visit this run (re-analyses
    // clean up rows for deleted source files; first builds pass false).
    // v0.2.107: `Incremental` never prunes by visit — see `build_mode_args`.
    mode: BuildMode,
) {
    let started_at = chrono::Utc::now().timestamp_millis();

    // Race check #0 (defensive): the spawn could be enqueued and the
    // user could unregister before the task picks up. Bail before any
    // DB write or event emit.
    if !project_still_exists(&app, &project_id) {
        return;
    }

    // 1. Mark RUNNING + emit. We deliberately recompute the languages
    //    pre-check here so the user sees a "scanning…" pill the moment
    //    project create returns.
    upsert_quiet(
        &app,
        &project_id,
        build_status::RUNNING,
        Some(started_at),
        None,
        None,
        0,
        None,
        false,
        None,
        None,
    );
    emit_build(
        &app,
        &project_id,
        build_status::RUNNING,
        0,
        Some("scan"),
        None,
    );

    // BUG 2 (v0.2.89): heartbeat ticker — sibling of the one in
    // `kg_sync::run_sync_task`. Bound for the whole task scope so it
    // keeps ticking through the admission-queue wait below; the RAII
    // guard aborts it on every exit path incl. panic unwind. The DB stamp
    // is status- AND pid-guarded (a detached walk re-registering the row
    // mid-build takes it out of this ticker's reach).
    let _heartbeat = crate::commands::kg_sync::spawn_heartbeat_ticker(
        app.clone(),
        project_id.clone(),
        Db::touch_code_graph_build_heartbeat,
        "code-graph build",
    );

    // 2. Pre-check: any supported source files at all?
    let detected = match detect_supported_languages(std::path::Path::new(&folder_path), 3) {
        Ok(set) => set,
        Err(e) => {
            // Race check: skip the finalize if the project's been
            // unregistered (follow-up #11). The folder-scan error is
            // expected when the user just deleted the install — no
            // need for a confusing "scan folder failed" toast on top
            // of "Unregistered ...".
            if !project_still_exists(&app, &project_id) {
                return;
            }
            finalize_failed(
                &app,
                &project_id,
                started_at,
                format!("scan folder failed: {}", e),
                None,
            );
            return;
        }
    };

    if detected.is_empty() {
        // Race check (follow-up #11): user unregistered while we were
        // scanning. Skip the SKIPPED-status write — project's gone.
        if !project_still_exists(&app, &project_id) {
            return;
        }
        let finished_at = chrono::Utc::now().timestamp_millis();
        upsert_quiet(
            &app,
            &project_id,
            build_status::SKIPPED,
            Some(started_at),
            Some(finished_at),
            Some(finished_at - started_at),
            0,
            None,
            false,
            Some("no supported source files found within depth 3"),
            None,
        );
        emit_build(
            &app,
            &project_id,
            build_status::SKIPPED,
            0,
            None,
            Some("no supported source files found within depth 3"),
        );
        return;
    }

    let langs_vec: Vec<String> = detected.iter().cloned().collect();
    emit_build(
        &app,
        &project_id,
        build_status::RUNNING,
        0,
        Some("analyze"),
        None,
    );

    // 3. Resolve the analyzer wrapper. Convention: the script lives at
    //    `<orchestrator-root>/.claude/scripts/code-graph-analyze`. We
    //    try the project's own folder first, then the launcher's repo
    //    root (one of the worktrees may be running us during dev), then
    //    fall back to the system PATH.
    let script = match resolve_analyzer_script(std::path::Path::new(&folder_path)) {
        Some(p) => p,
        None => {
            // Race check (follow-up #11): the unregister policy purges
            // .claude/scripts/, so post-unregister this branch is the
            // most likely failure path. Skip the toast if the project
            // is gone.
            if !project_still_exists(&app, &project_id) {
                return;
            }
            finalize_failed(
                &app,
                &project_id,
                started_at,
                "code-graph-analyze script not found (looked in project, launcher install, $PATH)"
                    .to_string(),
                None,
            );
            return;
        }
    };

    // 4. Build args. First runs and user re-builds (rebuild_code_graph →
    //    spawn_build) are full passes. v0.2.107 (UPDATE-ALL): the
    //    post-bundle path passes the mode `decide_post_bundle_codegraph_pass`
    //    chose from the recorded commit and HEAD — an `--incremental
    //    --since-commit <recorded>` pass when HEAD moved, a forced full walk
    //    only when one is owed, and no build at all when nothing changed.
    //
    // v0.2.72 (P7): this full pass automatically RESPECTS the code-graph
    // embedding-revision gate. The gate lives in the analyzer's single
    // `_write_one_object` choke-point (analyze_code_graph.py), so every
    // entity written by this rebuild is revision-checked: rows whose stored
    // `embed_revision` != CODEGRAPH_EMBED_REVISION are FORCED to re-embed
    // (the ~7-9% of over-budget Function/Class rows P3 chunking invalidated),
    // while already-current rows hash-skip. No Rust-side flag is needed —
    // keeping the gate Python-side avoids forking the logic across languages.
    // v0.2.82 (WP-3 G3 task 1): resolve the CANONICAL code-graph identity via
    // the ONE SSOT helper (binding prefix → sanitized display name → raw name
    // + WARN). `project_name` here is the DISPLAY name every caller passed
    // (rebuild / create-update / boot-resume). Feeding it raw to `--project`
    // was the dual-writer bug: the HEAD catch-up stamps the binding prefix, so
    // the launcher must too. From here on `canonical_identity` is what we feed
    // the analyzer AND what we use for the post-build backfill / provenance.
    let canonical_identity = {
        let db = app.state::<Db>();
        resolve_codegraph_identity(&db, &project_id, &project_name)
    };

    // v0.2.82 (WP-3 G3 task 2) → v0.2.84 (D4/P1): pre-build identity SWEEP.
    // Rows may already exist under a STALE `project` property (an old display
    // name the launcher used to stamp, or a pre-rename identity) from earlier
    // launcher runs. Migrate them into the canonical identity BEFORE this build
    // so the build's `--prune-stale` doesn't reap the old-identity rows (and so
    // we don't keep two writers). Behaviour-preserving extraction (was inlined
    // here at v0.2.82): probe → migrate → soft-fail-proceed, same log/emit
    // shapes. GENERALIZED to a sweep (v0.2.84): the v0.2.82 form only migrated
    // the CURRENT display name, missing rows left under a PRIOR name after a
    // rename — the sweep discovers every stale identity (R1). Runs even when
    // the display name already equals the canonical identity (a prior-name
    // remnant can persist under a now-matching display name).
    migrate_stale_identities_for_build(&app, &project_id, &canonical_identity).await;

    // v0.2.102 W6-B2 (owner ruling 2026-10-10): the v0.2.82 "configured
    // profile changed → --force-recreate (drop + re-embed every collection)"
    // branch is SUPERSEDED by the additive fill in `vco_lib.code_embed_model`:
    // the analyzer itself sees a selected model that differs from the graph's
    // recorded one, adds its named vector beside the old one and embeds only
    // the rows that lack it; searches move when the new slot is complete.
    // Nothing is dropped, so no build here passes --force-recreate for it.

    let mut args: Vec<String> = vec![
        folder_path.clone(),
        "--project".to_string(),
        canonical_identity.clone(),
    ];
    // v0.2.73 (CG-3): Joern CFG/PDG extraction removed (zero readers of
    // cfg_summary/data_flow_vars) — no `--cfg`/`--pdg` are passed. The analyzer
    // no longer accepts those flags.
    // W1+W3 wire-up / v0.2.16 (plan 1.4 — addendum H): pass through
    // the --prune-stale flag. The analyzer tracks UUIDs it visits and
    // deletes any per-project code-graph object it did NOT visit
    // (cleans up stale rows for source files deleted since the
    // previous analyze). Default is `true` for rebuild_code_graph
    // (user-driven re-analyses); false for first-time create and
    // boot-resume to preserve conservative semantics on those paths.
    // v0.2.107 (UPDATE-ALL): the pass shape (full / forced / incremental)
    // comes from ONE pure builder, unit-tested for every mode.
    args.extend(build_mode_args(&mode));
    // Per-file progress on stdout (one JSON line per file, read below while
    // the analyzer runs). The human-readable lines the end-of-run parsers
    // need are printed with or without it.
    args.push(crate::commands::codegraph_build_progress::JSON_PROGRESS_FLAG.to_string());

    // v0.2.72 (P5): `.claude/` gate. For a user project `.claude/` is
    // orchestrator-GENERATED tooling (bundled agents/skills/hooks/scripts),
    // not first-party source; indexing it injects that tooling as retrieval
    // "context" noise. For the orchestrator clone itself `.claude/` IS
    // first-party source under active development, so it should be indexed.
    //
    // The per-project bool lives in `module_settings`
    // (`codegraph_index_dot_claude`, default: root→true, else→false) and is
    // resolved by T-GUI-DB's `codegraph_settings::
    // resolve_codegraph_index_dot_claude(&db, &project_id)`.
    //
    // v0.2.72 integrator (T-GUI-DB merged): resolve the per-project bool from
    // `module_settings` via T-GUI-DB's resolver. It honours a user's explicit
    // per-project opt-in toggle AND applies the host-based default (orchestrator
    // root → index; other projects → exclude). v0.2.111 H4: through the ONE
    // helper every launcher spawn uses; on a DB error NO flag is passed (the
    // analyzer autodetects, and its walk-end orphan reconcile then keeps
    // `.claude` rows — an explicit `--no-…` guess would delete them).
    if let Some(flag) =
        crate::commands::codegraph_settings::index_dot_claude_arg(&app.state::<Db>(), &project_id)
    {
        args.push(flag.to_string());
    }

    // Resolve VCT_INSTALL_ROOT: the directory of the orchestrator
    // install (where install.py created `.venv` with weaviate-client).
    // The analyzer wrapper probes this when the project itself has
    // no venv (e.g. a project registered against an existing folder
    // via the launcher's Browse flow). We pass it as an env var
    // rather than hard-coding a path in the script so the same
    // script works across multiple installs.
    //
    // Derivation:
    //   1. If the resolved analyzer script lives under an install
    //      root that has a .venv, use the script's grandparent
    //      (script_dir → .claude → install_root). This is the case
    //      when find_analyzer_script picked the launcher's own
    //      .claude/scripts/ rather than the project's.
    //   2. Otherwise (script is in the project's .claude/scripts/
    //      and the project has no venv), walk up from the launcher
    //      binary itself: `<install_root>/launcher/dist/<arch>/
    //      vct-launcher`. We hop 4 levels up to reach <install_root>.
    //      This is the FIX for the bug reported 2026-04-28: a project
    //      had a project-local analyzer script, so step 1 set
    //      VCT_INSTALL_ROOT=/some-project/Code (no venv) and the wrapper
    //      fell through to system python with no weaviate-client.
    let from_script = script
        .parent() // .claude/scripts/
        .and_then(|p| p.parent()) // .claude/
        .and_then(|p| p.parent()) // <install_root>/
        .map(|p| p.to_path_buf());

    fn looks_like_install_root(p: &std::path::Path) -> bool {
        // POSIX venv layout: .venv/bin/python(3)
        p.join(".venv").join("bin").join("python").is_file()
            || p.join(".venv").join("bin").join("python3").is_file()
            || p.join("claude_mcp_servers").join(".venv").join("bin").join("python").is_file()
            // Windows venv layout: .venv/Scripts/python.exe — without this,
            // launcher-managed Windows installs fall through to the
            // launcher-binary fallback path even when a venv exists right
            // next to the analyzer script. Verified against the OSS install
            // layout's Windows shape (.venv at install root, see install.ps1).
            || p.join(".venv").join("Scripts").join("python.exe").is_file()
            || p.join("claude_mcp_servers")
                .join(".venv")
                .join("Scripts")
                .join("python.exe")
                .is_file()
    }

    // v0.2.61: resolve the orchestrator install root via the SAME
    // DB-cached, marker-based resolver KG sync uses
    // (`resolve_orchestrator_root` → app_state `launcher.install_path`,
    // then a walk for the `vct-module.json` / `install.py`+`CLAUDE.md`
    // markers). This is the FIRST source, before the two legacy
    // filesystem heuristics below.
    //
    // Why this is the durable fix (codegraph-vco-lib-bootstrap-env-mismatch
    // KG node): the legacy heuristics both depend on a `.venv` sitting at
    // an exact relative depth — `from_script` needs the project to have a
    // venv at `script_dir/../..` (FALSE for a project-local analyzer
    // script in a venv-less user project), and the launcher-binary walk
    // needs a fixed hop count that breaks on dev-layout (`target/release/`) and
    // any non-matching bundle layout. When BOTH miss, `install_root` was
    // `None` → `VCT_INSTALL_ROOT` unset → the analyzer's vco_lib bootstrap
    // found nothing → `ModuleNotFoundError: No module named 'vco_lib'`.
    // The marker-based resolver doesn't care about venv placement or hop
    // count, and its DB cache is the install path written at install time,
    // so a correctly-installed orchestrator always resolves — matching
    // why KG "just works" per project (it already uses this channel).
    let install_root = resolve_orchestrator_root(&app.state::<Db>())
        // `.or_else` so the legacy heuristics run ONLY when the
        // marker/DB resolver misses (e.g. running entirely outside any
        // orchestrator clone). On success, the fallbacks never evaluate.
        .or_else(|| match from_script {
            Some(p) if looks_like_install_root(&p) => Some(p),
            _ => {
                // Legacy fallback: the launcher binary's own location.
                std::env::current_exe().ok().and_then(|exe| {
                    // launcher/dist/<arch>/vct-launcher → walk up 4 hops
                    // to reach the orchestrator install root. Try a few
                    // hop counts since dev-build (`target/release/`) and
                    // bundled (`launcher/dist/<arch>/`) layouts differ.
                    let parent = exe.parent()?.to_path_buf();
                    for hops in [3, 4, 5] {
                        let mut cur = parent.clone();
                        let mut ok = true;
                        for _ in 0..hops {
                            match cur.parent() {
                                Some(p) => cur = p.to_path_buf(),
                                None => {
                                    ok = false;
                                    break;
                                }
                            }
                        }
                        if ok && looks_like_install_root(&cur) {
                            return Some(cur);
                        }
                    }
                    None
                })
            }
        });

    // 5. Run it. We capture stdout+stderr; they're combined into one
    //    log buffer (interleaving is fine for human debugging).
    // v0.2.77 5c task 3: machine-global update-all admission gate. Acquire a
    // permit from the ONE shared embed-admission semaphore (sized from the
    // hardware-derived `embedding.update_all_max_parallel`) BEFORE spawning the
    // analyzer. When "update all" fans out N codegraph builds + N kg-syncs,
    // only `update_all_max_parallel` projects' worth of embed work runs at a
    // time; the rest park here on `.await`. Acquired INSIDE this spawned task
    // (not in `update_project_v2`) so the outer loop stays non-blocking — tasks
    // queue on the semaphore while the loop keeps advancing. The permit is
    // bound for the rest of the function scope; its `Drop` releases the slot
    // when `run_build_task` returns (RAII, incl. the early-return/panic paths),
    // so it is held across the entire analyzer subprocess lifetime below.
    //
    // A queued task's DB row stays RUNNING with a "queued" phase (piggybacks
    // the existing status rows — no new state). This gate covers the
    // boot-resume path too (`resume_pending_builds` → `spawn_resumed_build` →
    // here), which can also fire N tasks at launcher boot.
    emit_build(
        &app,
        &project_id,
        build_status::RUNNING,
        0,
        Some("queued"),
        None,
    );
    let _admission = {
        let db = app.state::<Db>();
        // While the build really waits for the lane it is listed as QUEUED
        // (panel, tray count); a permit that is free at once changes nothing.
        vct_launcher_core::activity::queued_while(
            &crate::commands::codegraph_build_progress::activity_id(&project_id),
            crate::commands::codegraph_build_progress::QUEUED_AFTER,
            crate::commands::embed_admission::acquire_update_all_admission(&db),
        )
        .await
    };

    // v0.2.89 BUG 1 (Windows field audit): route the spawn through
    // the shared `script_invocation::invocation_for` helper. This was the
    // ONE bundled-wrapper spawn site that never gained the Windows branch:
    // `Command::new(<code-graph-analyze.ps1>)` cannot CreateProcess a
    // `.ps1` (not a PE image) → os error 193 → 10/10 failed Windows
    // builds. On Windows the helper yields `powershell.exe` + the
    // `-NoProfile -ExecutionPolicy Bypass -File <script>` prefix; on POSIX
    // it yields the script itself with no prefix. Everything else in this
    // spawn block (admission permit above, env, cwd, stdin-null) stays.
    let (program, prefix_args) = crate::commands::script_invocation::invocation_for(&script);
    let mut cmd = tokio::process::Command::new(&program).silent();
    cmd.args(&prefix_args)
        .args(&args)
        // Don't inherit the launcher's working dir; the analyzer is
        // path-aware and we don't want it picking up an unrelated cwd.
        .current_dir(std::env::temp_dir())
        // Don't leak Tauri's pipe to a long-running subprocess that
        // might hang on stdin: explicitly close it.
        .stdin(std::process::Stdio::null());
    if let Some(ref root) = install_root {
        cmd.env("VCT_INSTALL_ROOT", root);
        // v0.2.57 NOTE: we intentionally do NOT also set
        // VCT_ORCHESTRATOR_ROOT here. The analyzer's vco_lib sys.path
        // bootstrap was historically split (one site read
        // VCT_INSTALL_ROOT, another read VCT_ORCHESTRATOR_ROOT); the fix
        // unified both onto one validated helper that honors
        // VCT_INSTALL_ROOT (which we DO set), so the codegraph build no
        // longer needs the orchestrator-root name. A first cut also
        // exported VCT_ORCHESTRATOR_ROOT as "belt-and-suspenders" — but
        // analyze_code_graph.py ALSO reads VCT_ORCHESTRATOR_ROOT to pick
        // the soft-fail deferral-write root; setting it to the install
        // root would relocate a user project's no-embedding-backend
        // UPDATE_DEFERRED.md entry out of the project and into the
        // orchestrator clone. The helper fix alone closes the bug, so we
        // leave VCT_ORCHESTRATOR_ROOT unset and preserve that behavior.
    }
    // The analyzer's per-file progress (`--json-progress`, added to `args`
    // above) is read line by line while it runs: every report goes to the
    // activity registry, and a bounded number of them to the GUI as
    // `running` events. stderr is drained concurrently; the exit status,
    // the human stdout and the whole stderr come back as `.output()` gave
    // them (the JSON lines are not part of that stdout).
    let output = {
        use crate::commands::codegraph_build_progress as build_progress;
        let activity_id = build_progress::activity_id(&project_id);
        let mut throttle = build_progress::EmitThrottle::default();
        build_progress::run_streaming(cmd, |walk| {
            vct_launcher_core::activity::progress(&activity_id, walk.to_activity());
            if throttle.should_emit(std::time::Instant::now(), walk.current_phase()) {
                emit_walk_progress(&app, &project_id, walk);
            }
        })
        .await
    };

    let finished_at = chrono::Utc::now().timestamp_millis();

    // v0.2.82 (WP-3 G6 task 4): the success arm also parses the analyzer's
    // machine-readable `CODEGRAPH_PROVENANCE` line so we can persist the
    // embedding model/dim + analyzed commit into the binding below. Carried out
    // of the match as the 6th tuple element — `Some` only on a successful run
    // that emitted a well-formed line; `None` on failure OR a parse miss (an
    // older analyzer / crash — absent provenance is honest, we write nothing).
    let (status_str, files_analyzed, error_msg, log_tail, joern_used, provenance) = match output {
        Ok(out) => {
            let stdout_str = out.stdout;
            let stderr_str = out.stderr;
            let combined = format!("{}{}", stdout_str, stderr_str);
            let tail = tail_log(&combined);

            if out.status.success() {
                let count = parse_files_analyzed(&stdout_str).unwrap_or(0);
                // v0.2.73 C-11 / RT-3: exit 0 but stale-row prune failed
                // (`PRUNE_FAILURES=N`, N>0) → PARTIAL. Inserts SUCCEEDED,
                // so `count` (files_analyzed) MUST survive — the analyzer
                // deliberately keeps exit 0 for this case precisely so the
                // reader doesn't fall into the non-zero → FAILED / count=0
                // branch below and discard a correct insert's file count.
                // A missing line (older analyzer / prune disabled) → SUCCESS.
                let prune_failures = parse_prune_failures(&stdout_str);
                let status = success_or_partial_status(prune_failures);
                let error_msg = match prune_failures {
                    Some(n) if n > 0 => Some(format!(
                        "{} stale row(s) could not be pruned; inserts succeeded",
                        n
                    )),
                    _ => None,
                };
                let prov = parse_codegraph_provenance(&stdout_str);
                (
                    status.to_string(),
                    count,
                    error_msg,
                    Some(tail),
                    false, // joern_used: v0.2.73 CG-3 removed Joern CFG/PDG (zero readers)
                    prov,
                )
            } else if vct_launcher_core::process::is_walk_already_running(&out.status) {
                // v0.2.103: the walk wrapper (`code-graph-analyze` →
                // `python -m vco_lib.codegraph_walk`) REFUSED a twin — another
                // walk of this project holds the single-flight claim. Nothing
                // ran, so this is a SKIPPED outcome with an explanation the
                // toast can show, never a FAILED one (a red "failed" for a
                // healthy running walk is exactly what made users click the
                // button twice). The already-running walk's own terminal
                // write carries the real result when it finishes.
                (
                    build_status::SKIPPED.to_string(),
                    0,
                    Some(vct_launcher_core::process::walk_already_running_message()),
                    Some(tail),
                    false, // joern_used: v0.2.73 CG-3 removed Joern CFG/PDG (zero readers)
                    None,
                )
            } else {
                (
                    build_status::FAILED.to_string(),
                    0,
                    Some(format!(
                        "code-graph-analyze failed: {}",
                        vct_launcher_core::process::failure_evidence(
                            &out.status,
                            &stderr_str,
                            vct_launcher_core::process::StderrKeep::FirstLine,
                        )
                    )),
                    Some(tail),
                    false, // joern_used: v0.2.73 CG-3 removed Joern CFG/PDG (zero readers)
                    None,
                )
            }
        }
        Err(e) => (
            build_status::FAILED.to_string(),
            0,
            Some(format!("could not spawn code-graph-analyze: {}", e)),
            None,
            false,
            None,
        ),
    };

    // 6. Persist + emit terminal event.
    //    Race check (follow-up #11): if the user unregistered while
    //    code-graph-analyze was running, the project row is gone.
    //    Writing the build row would print an FK warning to stderr and
    //    the GUI would receive a `code-graph-build-progress` for a
    //    project it no longer renders. Skip both quietly.
    if !project_still_exists(&app, &project_id) {
        return;
    }
    upsert_quiet(
        &app,
        &project_id,
        &status_str,
        Some(started_at),
        Some(finished_at),
        Some(finished_at - started_at),
        files_analyzed,
        Some(&langs_vec),
        joern_used,
        error_msg.as_deref(),
        log_tail.as_deref(),
    );
    emit_build(
        &app,
        &project_id,
        &status_str,
        files_analyzed,
        None,
        error_msg.as_deref(),
    );

    // v0.2.82 (WP-3): post-build riders. Only on a build whose inserts
    // succeeded (SUCCESS or PARTIAL — PARTIAL still wrote rows; only the stale
    // prune was incomplete). A FAILED / SKIPPED build wrote nothing to persist
    // provenance for or backfill.
    let inserts_succeeded =
        status_str == build_status::SUCCESS || status_str == build_status::PARTIAL;
    if inserts_succeeded {
        // ── Task 4: persist the build's commit/timestamp ──
        // v0.2.102 W6-B2: the code-model RECORD (embedding_model/dim) is owned
        // by `vco_lib.code_embed_model` (stamped when a slot is complete); the
        // v0.2.82 live-tier "WarnDrift" classification is superseded — the
        // model is resolved deterministically (no silent tier fallback since
        // v0.2.100) and a model change is a tracked fill, not drift.
        if let Some(prov) = provenance.as_ref() {
            let db = app.state::<Db>();
            persist_codegraph_provenance(
                &db,
                &project_id,
                &canonical_identity,
                prov,
                finished_at,
                status_str == build_status::SUCCESS,
            );
        }

        // ── Task 6: non-root metadata backfill rider ──
        // After a successful NON-root build, top up is_test/doc metadata for
        // rows the launcher build path never backfilled. The orchestrator ROOT
        // gets its backfill through the install.py resync path, so skip it here
        // to avoid a redundant detached run.
        let db = app.state::<Db>();
        let is_non_root = db
            .get_project(&project_id)
            .ok()
            .flatten()
            .map(|p| {
                !matches!(
                    p.host,
                    vct_launcher_core::db::models::ProjectHost::OrchestratorRoot
                )
            })
            .unwrap_or(true);
        if is_non_root {
            spawn_metadata_backfill(&db, canonical_identity.clone());
        }
    }
}

/// Helper: resolve the launcher Db from the AppHandle and write a row.
/// We swallow errors here because the alternative (panicking the
/// background task) would lose the whole build status. Errors are
/// logged to stderr.
#[allow(clippy::too_many_arguments)]
fn upsert_quiet(
    app: &AppHandle,
    project_id: &str,
    status: &str,
    started_at: Option<i64>,
    finished_at: Option<i64>,
    duration_ms: Option<i64>,
    files_analyzed: u32,
    languages: Option<&[String]>,
    joern_used: bool,
    error_message: Option<&str>,
    log_tail: Option<&str>,
) {
    let db = app.state::<Db>();
    if let Err(e) = db.upsert_code_graph_build(
        project_id,
        status,
        started_at,
        finished_at,
        duration_ms,
        files_analyzed,
        languages,
        joern_used,
        error_message,
        log_tail,
    ) {
        tracing::warn!(
            "[vct] warning: code_graph_builds upsert failed for {}: {}",
            project_id,
            e
        );
    }
}

/// Failed-state convenience helper. Keeps `run_build_task` readable.
fn finalize_failed(
    app: &AppHandle,
    project_id: &str,
    started_at: i64,
    error: String,
    log_tail: Option<String>,
) {
    let finished_at = chrono::Utc::now().timestamp_millis();
    upsert_quiet(
        app,
        project_id,
        build_status::FAILED,
        Some(started_at),
        Some(finished_at),
        Some(finished_at - started_at),
        0,
        None,
        false,
        Some(&error),
        log_tail.as_deref(),
    );
    emit_build(app, project_id, build_status::FAILED, 0, None, Some(&error));
}

fn emit_build(
    app: &AppHandle,
    project_id: &str,
    status: &str,
    files_analyzed: u32,
    current_phase: Option<&str>,
    error: Option<&str>,
) {
    let payload = CodeGraphBuildView {
        project_id: project_id.to_string(),
        status: status.to_string(),
        started_at_iso: None,
        finished_at_iso: None,
        duration_ms: None,
        files_analyzed,
        languages: vec![],
        joern_used: false,
        error_message: error.map(|s| s.to_string()),
        log_tail: None,
        current_phase: current_phase.map(|s| s.to_string()),
        files_total: None,
        current_detail: None,
    };
    // A phase that comes before the analyzer's own progress is the
    // activity's step too (the registry ignores it once the build ended).
    if status == build_status::RUNNING {
        if let Some(phase) = current_phase {
            use crate::commands::codegraph_build_progress as build_progress;
            vct_launcher_core::activity::progress(
                &build_progress::activity_id(project_id),
                vct_launcher_core::activity::Progress::step(build_progress::phase_step(phase)),
            );
        }
    }
    let _ = app.emit(BUILD_EVENT, payload);
}

/// The `running` event of a walk that is reporting: files finished /
/// dispatched, the live phase and what the analyzer is doing. Sent for a
/// launcher-run build (from the analyzer's pipe) and for a detached walk
/// (`commands::codegraph_detached_watch`, from the row the hub writes).
pub(crate) fn emit_walk_progress(
    app: &AppHandle,
    project_id: &str,
    walk: &vct_launcher_core::analyzer_progress::WalkProgress,
) {
    let _ = app.emit(BUILD_EVENT, walk_event_payload(project_id, walk));
}

/// The terminal event of a walk the launcher did not run itself (a detached
/// walk whose row left `running`): the same payload shape a launcher-run
/// build ends with, so every listener reloads and clears as usual.
pub(crate) fn emit_build_terminal(
    app: &AppHandle,
    project_id: &str,
    status: &str,
    files_analyzed: u32,
    error: Option<&str>,
) {
    emit_build(app, project_id, status, files_analyzed, None, error);
}

/// Pure: the payload [`emit_walk_progress`] sends. `files_analyzed` is the
/// files finished so far and `files_total` their real total — both only
/// when the analyzer sent its counters.
fn walk_event_payload(
    project_id: &str,
    walk: &vct_launcher_core::analyzer_progress::WalkProgress,
) -> CodeGraphBuildView {
    let narrow = |n: u64| u32::try_from(n).unwrap_or(u32::MAX);
    let counter = walk.counter();
    CodeGraphBuildView {
        project_id: project_id.to_string(),
        status: build_status::RUNNING.to_string(),
        started_at_iso: None,
        finished_at_iso: None,
        duration_ms: None,
        files_analyzed: counter.map(|(seen, _)| narrow(seen)).unwrap_or(0),
        languages: vec![],
        joern_used: false,
        error_message: None,
        log_tail: None,
        current_phase: walk.current_phase().map(str::to_string),
        files_total: counter.map(|(_, total)| narrow(total)),
        current_detail: walk.line2(),
    }
}

/// File-extension set the analyzer can handle. This is a MIRROR of
/// `vco_lib.inject_intent.EXT_TO_LANG` (itself parity-pinned to the
/// analyzer's `_EXT_TO_DISPATCH_NAME`): the detector runs BEFORE any
/// Python subprocess and must stay pure Rust, so it cannot call the
/// table's home directly — the parity test
/// `TestExtLangOneHome::test_rust_prebuild_detector_matches_the_python_table`
/// (tests/test_v02101_structure_hook_format.py) turns red the moment the
/// two tables drift. A language missing here is never built from the
/// launcher (a PowerShell-only project stays SKIPPED); `zsh` was dropped
/// because the analyzer ignores it.
fn supported_extensions() -> &'static [&'static str] {
    &[
        // Python
        "py", // TypeScript / JavaScript (+ Svelte single-file components)
        "ts", "tsx", "js", "jsx", "mjs", "svelte", // Compiled
        "go", "rs", "java", "cs", // Native / scripting
        "cpp", "cc", "cxx", "c", "h", "hpp", "lua", "rb", "sh", "bash", // PowerShell
        "ps1", "psm1", // RPC / schemas
        "proto",
    ]
}

/// Directory names we always skip when scanning. Matches the analyzer's
/// own ignore lists (vendor / build / venv / vcs).
fn ignored_dirs() -> &'static [&'static str] {
    &[
        ".git",
        ".svn",
        ".hg",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".venv",
        "venv",
        "env",
        ".tox",
        "site-packages",
        "virtualenv",
        "build",
        "dist",
        "target",
        "out",
        ".next",
        ".nuxt",
        "coverage",
        ".gradle",
        // Third-party source kept in the tree (hidden ones are skipped below).
        "vendored",
        "third_party",
        "third-party",
        "thirdparty",
        "ThirdParty",
        "3rdparty",
        "3rd_party",
        "bower_components",
        "jspm_packages",
        "Carthage",
        "vcpkg_installed",
        ".idea",
        ".vscode",
        ".claude", // launcher-managed config, not user code
    ]
}

/// Walk `root` up to `max_depth` levels deep. Return the set of file
/// extensions found that match `supported_extensions()`. Returns an
/// empty set if no supported files are present (caller treats this as
/// "skip the build").
///
/// We DON'T do a full rglob here because the user's project might be a
/// big monorepo and we just need a fast yes/no. Three levels is plenty
/// to find at least one source file in any sane layout.
pub(crate) fn detect_supported_languages(
    root: &std::path::Path,
    max_depth: usize,
) -> Result<std::collections::HashSet<String>, std::io::Error> {
    let mut found: std::collections::HashSet<String> = std::collections::HashSet::new();
    let exts = supported_extensions();
    // A `!` line of the project's `.vcoignore` can bring a default-excluded
    // folder back, and this answer decides whether the analyzer runs at all.
    // The rules live in `vco_lib.codegraph_ignore_file`; here such a line only
    // means "look everywhere": over-detection costs one analyzer run.
    let ignored: &[&str] = if ignore_file_brings_back(root) {
        &[".git", ".svn", ".hg"]
    } else {
        ignored_dirs()
    };
    walk(root, 0, max_depth, exts, ignored, &mut found)?;
    Ok(found)
}

fn ignore_file_brings_back(root: &std::path::Path) -> bool {
    std::fs::read_to_string(root.join(".vcoignore"))
        .map(|text| text.lines().any(|l| l.starts_with('!')))
        .unwrap_or(false)
}

fn walk(
    dir: &std::path::Path,
    depth: usize,
    max_depth: usize,
    exts: &[&str],
    ignored: &[&str],
    found: &mut std::collections::HashSet<String>,
) -> Result<(), std::io::Error> {
    if depth > max_depth {
        return Ok(());
    }
    let entries = match std::fs::read_dir(dir) {
        Ok(e) => e,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::PermissionDenied => return Ok(()),
        Err(e) => return Err(e),
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let name = entry.file_name();
        let name_str = name.to_string_lossy();
        // Hidden + ignored dirs (don't descend, don't sample).
        if path.is_dir() {
            if name_str.starts_with('.') && name_str.as_ref() != "." && name_str.as_ref() != ".." {
                // .git/.venv/.claude already in ignored; this blanket-skips
                // any other hidden dir (e.g. .cache, .terraform) — those
                // are never user source.
                continue;
            }
            if ignored.iter().any(|i| *i == name_str.as_ref()) {
                continue;
            }
            walk(&path, depth + 1, max_depth, exts, ignored, found)?;
        } else if let Some(ext) = path.extension().and_then(|e| e.to_str()) {
            let lower = ext.to_ascii_lowercase();
            if exts.iter().any(|e| *e == lower) {
                found.insert(lower);
                // Early-exit: if every supported ext is already in the
                // set we can stop walking. Tiny optimisation; matters
                // only on huge monorepos.
                if found.len() == exts.len() {
                    return Ok(());
                }
            }
        }
    }
    Ok(())
}

/// Tail the last N bytes of analyzer output. We slice on a char
/// boundary so non-ASCII output (rare in this analyzer's logs but
/// possible on Windows file paths) doesn't panic the format step.
fn tail_log(s: &str) -> String {
    // v0.2.54 Track J: delegates to the shared char-boundary-safe
    // capping helper (was one of three near-identical copies across
    // the codegraph / kg_sync / kg_summary command modules).
    crate::db::log_tail::cap_log_tail(s)
}

/// Parse "Files analyzed: N" from analyzer stdout. Falls back to 0 if
/// the line isn't present (older script versions).
pub(crate) fn parse_files_analyzed(stdout: &str) -> Option<u32> {
    for line in stdout.lines() {
        let trimmed = line.trim();
        // Match "Files analyzed: 42" with or without leading emoji.
        if let Some(idx) = trimmed.find("Files analyzed:") {
            let tail = &trimmed[idx + "Files analyzed:".len()..];
            if let Some(num) = tail.split_whitespace().next() {
                if let Ok(n) = num.parse::<u32>() {
                    return Some(n);
                }
            }
        }
    }
    None
}

/// Parse the machine-readable `PRUNE_FAILURES=N` line from analyzer
/// stdout (v0.2.73 C-11 / RT-3). The analyzer emits this line (exactly,
/// no emoji/prefix) whenever `--prune-stale` is active, so:
///   * `Some(0)` — prune ran clean, no stale rows left behind.
///   * `Some(N)`, N>0 — inserts succeeded but N stale-row DELETEs failed
///     → the build is PARTIAL, not a hard failure (files_analyzed is
///     still meaningful and must survive).
///   * `None` — no such line (prune disabled, or an OLDER analyzer that
///     predates the contract). Treated by callers as "unknown, not
///     partial" — we NEVER fabricate a partial from a missing line.
///
/// Strict shape: a fully-trimmed line matching `PRUNE_FAILURES=<digits>`
/// with nothing else. Mirrors the Python-side regex asserted by
/// `test_prune_failures_line_regex_parseable` (`^PRUNE_FAILURES=(\d+)$`).
///
// must match analyze_code_graph.py PRUNE_FAILURES= emit (C-11)
pub(crate) fn parse_prune_failures(stdout: &str) -> Option<u32> {
    const PREFIX: &str = "PRUNE_FAILURES=";
    for line in stdout.lines() {
        let trimmed = line.trim();
        if let Some(digits) = trimmed.strip_prefix(PREFIX) {
            // Strict: the remainder must be non-empty and ALL ASCII
            // digits — reject `PRUNE_FAILURES=abc`, `PRUNE_FAILURES=`,
            // trailing junk, etc. `u32::from_str_radix(_, 10)` already
            // rejects signs, whitespace and non-digits.
            if !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit()) {
                if let Ok(n) = digits.parse::<u32>() {
                    return Some(n);
                }
            }
        }
    }
    None
}

/// Select the terminal build status for a subprocess that exited 0.
///
/// A pure helper (no I/O, no subprocess) so the success→partial decision
/// is unit-testable without spawning the analyzer. Given the parsed
/// prune-failure count (from [`parse_prune_failures`]):
///   * `Some(n)` with n>0 → `partial` (inserts succeeded, stale prune
///     incomplete — file count preserved by the caller).
///   * `Some(0)` / `None`  → `success` (clean prune, or an older analyzer
///     that didn't emit the line — unknown is treated as not-partial).
///
// must match analyze_code_graph.py PRUNE_FAILURES= emit (C-11)
pub(crate) fn success_or_partial_status(prune_failures: Option<u32>) -> &'static str {
    if prune_failures.unwrap_or(0) > 0 {
        build_status::PARTIAL
    } else {
        build_status::SUCCESS
    }
}

// ═══════════════════════════════════════════════════════════════════════
// v0.2.82 (WP-3 / G3+G6): code-graph identity SSOT, provenance parsing,
// embedding-space change classification.
//
// The analyzer stamps every row's `project` PROPERTY with the raw `--project`
// value it was given (`CodeGraphAnalyzer.project_name`), NOT the sanitized
// collection prefix. The HEAD catch-up passes `--project` the hub's
// `code_graph_collection_prefix` (= the binding's `collection_prefix`, the
// value `--from-resolver` also resolves), so a catch-up row lands with
// `project = "VibeCodedOrchestrator"`. When the
// launcher spawned the analyzer with the DISPLAY name ("VibeCoded
// Orchestrator") the launcher-driven rows landed with a DIFFERENT `project`
// property in the SAME collection — every spaced-name project accumulated
// duplicate UUIDs, and each run's `--prune-stale` reaped the OTHER writer's
// rows. The identity SSOT below makes every launcher spawn surface stamp the
// SAME identity the catch-up does (the binding prefix), closing the dual-writer.
// ═══════════════════════════════════════════════════════════════════════

/// Where a resolved code-graph identity came from — surfaced in the WARN log
/// so a misconfigured project is diagnosable without re-deriving the chain.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum IdentitySource {
    /// The project's `project_codegraph_bindings.collection_prefix` (canonical
    /// — matches what the HEAD catch-up stamps, and what `--from-resolver` resolves).
    BindingPrefix,
    /// No non-empty binding prefix; derived from the display name via the same
    /// Rust sanitizer that produces the KG-collection basename (fixture-locked
    /// to the analyzer's `_canonical_class_prefix`, so the derived value equals
    /// what the analyzer would itself compute from this display name).
    SanitizedName,
    /// Sanitizing the display name produced nothing usable (all-non-alnum /
    /// empty) and even the sanitizer's `"vct"` sentinel would be misleading —
    /// last resort is the raw display name, logged at WARN.
    RawNameFallback,
}

/// Pure identity picker (act + leave-alone unit-tested). Given the binding's
/// stored `collection_prefix` (if any) and the project display name, return the
/// canonical code-graph identity to feed `--project` PLUS its provenance.
///
/// Precedence (plan §WP-3 task 1):
///   1. non-empty binding `collection_prefix` → use verbatim (canonical).
///   2. else `sanitize_kg_collection(display_name)` — unless that sanitizer hit
///      its `"vct"` sentinel on a name that itself contains NO alphanumerics
///      (a genuinely unusable name), in which case
///   3. the raw display name, flagged `RawNameFallback` so the caller WARNs.
///
/// Note: `sanitize_kg_collection` returns `"vct"` both for empty/all-symbol
/// input AND for a leading-digit result. We only treat the FORMER as the
/// last-resort case; a leading-digit name still sanitizes to a usable `"vct"`
/// class (Weaviate-legal) and is NOT downgraded to the raw name.
pub(crate) fn pick_codegraph_identity(
    binding_prefix: Option<&str>,
    display_name: &str,
) -> (String, IdentitySource) {
    if let Some(prefix) = binding_prefix {
        let trimmed = prefix.trim();
        if !trimmed.is_empty() {
            return (trimmed.to_string(), IdentitySource::BindingPrefix);
        }
    }
    let sanitized = crate::commands::projects_v2::sanitize_kg_collection(display_name);
    // The sanitizer fell back to its "vct" sentinel. Distinguish "the name had
    // usable alnum but started with a digit" (keep the sentinel — it's a real,
    // Weaviate-legal class) from "the name had NO usable alnum at all" (raw
    // fallback so the WARN names the real display string).
    let has_alnum = display_name.chars().any(|c| c.is_ascii_alphanumeric());
    if sanitized == "vct" && !has_alnum {
        return (display_name.to_string(), IdentitySource::RawNameFallback);
    }
    (sanitized, IdentitySource::SanitizedName)
}

/// Identity SSOT — the ONE home every launcher spawn surface calls to resolve
/// the `--project` argument (no per-site copies; plan §WP-3 task 1). Reads the
/// project's codegraph binding, delegates the DECISION to the pure
/// [`pick_codegraph_identity`], and emits a WARN on the raw-name last resort.
pub(crate) fn resolve_codegraph_identity(db: &Db, project_id: &str, display_name: &str) -> String {
    let binding = db.get_project_codegraph_binding(project_id).ok().flatten();
    let (identity, source) = pick_codegraph_identity(
        binding.as_ref().map(|b| b.collection_prefix.as_str()),
        display_name,
    );
    if source == IdentitySource::RawNameFallback {
        tracing::warn!(
            "[vct] warning: code-graph identity for project {} could not be \
             derived from a binding prefix or a sanitizable display name \
             ('{}'); falling back to the raw display name. Rows may not match \
             the HEAD catch-up's identity — set a code-graph collection prefix \
             in the launcher's Identity tab.",
            project_id,
            display_name
        );
    }
    identity
}

/// Machine-readable code-graph provenance parsed from the analyzer's stdout
/// (v0.2.82 G6). Built by `vco_lib.codegraph_guards.provenance_line`; the
/// NORMATIVE format is one line, fixed token order, single spaces:
///   `CODEGRAPH_PROVENANCE model=<model> dim=<dim> embed_revision=<int> analyzed_commit=<sha|none>`
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct CodegraphProvenance {
    pub model: String,
    pub dim: i64,
    pub embed_revision: i64,
    /// `Some(sha)` on a git tree; `None` when the analyzer printed the literal
    /// `none` (non-git tree / git absent). Distinguished so we never persist
    /// the string "none" as a commit sha.
    pub analyzed_commit: Option<String>,
    /// v0.2.102 W6-B2 (review F3): the optional `filling=1` token — this run
    /// embedded a target whose slot is still being filled, so `model` is not
    /// a complete slot and must never become the record. Absent → false.
    pub filling: bool,
}

/// Parse the LAST `CODEGRAPH_PROVENANCE` line from analyzer stdout.
///
/// Conservative (plan DO NOT "no silent fallback"): returns `None` on ANY
/// shape violation — no line, missing token, non-integer dim/revision. A miss
/// means the caller writes NOTHING (absent provenance is honest; an older
/// analyzer that never printed the line must not clobber a good binding).
///
/// Keyed by `key=value` tokens rather than positional split so a future token
/// re-order in `provenance_line` doesn't silently misparse; `model` is read as
/// the single whitespace-delimited token after `model=` (code model ids never
/// contain spaces — `codesage-large-v2`, `qwen3-embedding:0.6b`).
pub(crate) fn parse_codegraph_provenance(stdout: &str) -> Option<CodegraphProvenance> {
    // Scan bottom-up: the LAST occurrence wins (one line per successful run,
    // but a re-run's stdout could carry an earlier stale line in a combined
    // buffer — the freshest line is authoritative).
    for line in stdout.lines().rev() {
        let trimmed = line.trim();
        let Some(rest) = trimmed.strip_prefix("CODEGRAPH_PROVENANCE ") else {
            continue;
        };
        let mut model: Option<String> = None;
        let mut dim: Option<i64> = None;
        let mut rev: Option<i64> = None;
        let mut commit: Option<Option<String>> = None;
        let mut filling = false;
        for tok in rest.split_whitespace() {
            let Some((k, v)) = tok.split_once('=') else {
                continue;
            };
            match k {
                "model" => model = Some(v.to_string()),
                "dim" => dim = v.parse::<i64>().ok(),
                "embed_revision" => rev = v.parse::<i64>().ok(),
                "analyzed_commit" => {
                    commit = Some(if v == "none" {
                        None
                    } else {
                        Some(v.to_string())
                    })
                }
                "filling" => filling = v == "1",
                _ => {}
            }
        }
        // Strict: every token must be present AND well-formed. Any miss →
        // treat the whole line as garbled and keep scanning older lines.
        match (model, dim, rev, commit) {
            (Some(model), Some(dim), Some(embed_revision), Some(analyzed_commit)) => {
                return Some(CodegraphProvenance {
                    model,
                    dim,
                    embed_revision,
                    analyzed_commit,
                    filling,
                });
            }
            _ => continue,
        }
    }
    None
}

/// Parsed counts from WP-2's identity-migration CLI summary line
/// `IDENTITY_MIGRATION moved=N deduped=N left=N failures=N`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(crate) struct IdentityMigrationSummary {
    pub moved: u64,
    pub deduped: u64,
    pub left: u64,
    pub failures: u64,
}

/// Parse the LAST `IDENTITY_MIGRATION` summary line from the WP-2 CLI's stdout.
/// Conservative: returns `None` unless every one of the four `key=value`
/// integer tokens is present and well-formed.
pub(crate) fn parse_identity_migration_summary(stdout: &str) -> Option<IdentityMigrationSummary> {
    for line in stdout.lines().rev() {
        let trimmed = line.trim();
        let Some(rest) = trimmed.strip_prefix("IDENTITY_MIGRATION ") else {
            continue;
        };
        let (mut moved, mut deduped, mut left, mut failures) = (None, None, None, None);
        for tok in rest.split_whitespace() {
            let Some((k, v)) = tok.split_once('=') else {
                continue;
            };
            match k {
                "moved" => moved = v.parse::<u64>().ok(),
                "deduped" => deduped = v.parse::<u64>().ok(),
                "left" => left = v.parse::<u64>().ok(),
                "failures" => failures = v.parse::<u64>().ok(),
                _ => {}
            }
        }
        if let (Some(moved), Some(deduped), Some(left), Some(failures)) =
            (moved, deduped, left, failures)
        {
            return Some(IdentityMigrationSummary {
                moved,
                deduped,
                left,
                failures,
            });
        }
    }
    None
}

/// Resolve the python interpreter + orchestrator root for a
/// `python -m vco_lib.<module>` spawn, and configure a tokio `Command` to run
/// from the DB-backed orchestrator root (so the `vco_lib` implicit-namespace
/// package resolves by CWD) with `VCT_INSTALL_ROOT` set explicitly.
///
/// PORTABILITY (user directive 2026-07-15): never assume a machine-specific
/// layout. The root comes from `services::vco_lib_bridge::resolve_orchestrator_root`
/// (DB cache → walk-up from `current_exe`, the SAME canonical resolver the
/// analyzer spawn + config-projection apply use). The interpreter comes from the
/// shared RT-4 ladder `python_resolve::resolve_python_for_vco_lib` (VCT_VENV →
/// `<root>/.venv` → `<root>/claude_mcp_servers/.venv` → system). Returns `Err`
/// when either is unresolvable (fresh machine / no clone on disk) so the caller
/// fail-opens with a log and skips the spawn — never guesses a path, never
/// panics.
fn configure_vco_lib_command(db: &Db, module: &str) -> Result<tokio::process::Command, String> {
    let python =
        vct_launcher_core::python_resolve::resolve_python_for_vco_lib().ok_or_else(|| {
            "no vco_lib-capable python interpreter resolved (VCT_VENV / \
             <root>/.venv / <root>/claude_mcp_servers/.venv / system python3)"
                .to_string()
        })?;
    let root = crate::services::vco_lib_bridge::resolve_orchestrator_root(db).ok_or_else(|| {
        "orchestrator root unresolvable (no DB-cached install path and no clone \
         discoverable by walking up from the launcher binary) — cannot locate \
         the vco_lib package"
            .to_string()
    })?;
    let mut cmd = tokio::process::Command::new(&python).silent();
    cmd.arg("-m")
        .arg(module)
        // Run from the orchestrator root so `-m vco_lib.<module>` resolves the
        // implicit-namespace package by CWD (vco_lib is NOT pip-installed),
        // mirroring `projects_v2::build_migrate_command`'s `.current_dir(root)`.
        .current_dir(&root)
        // Belt-and-suspenders: also export VCT_INSTALL_ROOT so any downstream
        // `vco_lib` sys.path bootstrap that reads the env (not just CWD)
        // resolves too — matches the analyzer spawn's explicit env set.
        .env("VCT_INSTALL_ROOT", &root)
        .stdin(std::process::Stdio::null());
    Ok(cmd)
}

// ─── WP-2 identity-migration CLI invocation (ISOLATED — see contract note) ───
//
// The SOLE place that shells out to `vco_lib.codegraph_vector_copy`. Two
// shapes, both emitting the same machine-readable summary line:
//
//   # pinned single old→new identity (from_identity = Some):
//   python -m vco_lib.codegraph_vector_copy --migrate-identity \
//       --prefix <collection_prefix> --from <old_identity> --to <canonical> [--dry-run]
//
//   # v0.2.84 (D4/P1) SWEEP — discover every stale identity (from_identity = None):
//   python -m vco_lib.codegraph_vector_copy --migrate-identity \
//       --prefix <collection_prefix> --to <canonical> --sweep [--dry-run]
//   → stdout: one `IDENTITY_MIGRATION ...` line per stale identity, then a
//     FINAL aggregate `IDENTITY_MIGRATION moved=N deduped=N left=N failures=N`
//     line — the parser keys on the LAST occurrence.
//
// Semantics: `--prefix` is the collection prefix (== `to` for the identity
// migration); `--from` (single mode) is the OLD `project` property value; `--to`
// is the canonical identity. Per the standing rule there is NO global timeout —
// WP-2's per-row soft-fail is its guard.
//
/// Run the WP-2 identity migration synchronously and return its parsed summary.
/// `from_identity = Some(old)` pins one old→new migration; `from_identity = None`
/// requests the v0.2.84 SWEEP (`--sweep`) that discovers + migrates EVERY stale
/// identity under the prefix (covers a root / renamed non-root whose old
/// identities are not known a priori). `dry_run` requests a count-only probe.
/// Soft-fail: any spawn / interpreter / root / non-zero-exit / unparseable
/// condition returns `Err`; the caller logs it honestly and PROCEEDS under the
/// canonical identity (never aborts, never falls back to an old identity).
async fn run_wp2_identity_migration(
    db: &Db,
    collection_prefix: &str,
    from_identity: Option<&str>,
    to_identity: &str,
    dry_run: bool,
) -> Result<IdentityMigrationSummary, String> {
    let mut cmd = configure_vco_lib_command(db, "vco_lib.codegraph_vector_copy")?;
    cmd.arg("--migrate-identity")
        .arg("--prefix")
        .arg(collection_prefix)
        .arg("--to")
        .arg(to_identity);
    match from_identity {
        Some(old) => {
            cmd.arg("--from").arg(old);
        }
        None => {
            cmd.arg("--sweep");
        }
    }
    if dry_run {
        cmd.arg("--dry-run");
    }
    let out = cmd
        .output()
        .await
        .map_err(|e| format!("spawn codegraph_vector_copy: {}", e))?;
    let stdout = String::from_utf8_lossy(&out.stdout);
    if !out.status.success() {
        let stderr = String::from_utf8_lossy(&out.stderr);
        let head = stderr
            .lines()
            .chain(stdout.lines())
            .find(|l| !l.trim().is_empty())
            .unwrap_or("no output");
        return Err(format!(
            "codegraph_vector_copy exited {}: {}",
            out.status.code().unwrap_or(-1),
            head.chars().take(200).collect::<String>()
        ));
    }
    parse_identity_migration_summary(&stdout).ok_or_else(|| {
        "codegraph_vector_copy produced no parseable IDENTITY_MIGRATION line".to_string()
    })
}

/// v0.2.84 (D4/P1): pre-build stale-identity SWEEP — extracted (behaviour-
/// preserving) from `run_build_task`'s v0.2.82 inline block and generalized
/// from the single display-name→canonical migration to a full sweep that
/// discovers EVERY stale `project` identity under the prefix (covers rows left
/// under a PRIOR name after a rename — the v0.2.82 form only checked the
/// current display name; R1). Same discipline as the inline block: a cheap
/// dry-run probe first, run the real migration only when the probe reports
/// pending rows, and SOFT-FAIL — a probe/migration error is logged and the
/// build PROCEEDS under the canonical identity (never aborts, never falls back
/// to an old identity — that would mint fresh dupes). Same log/emit shapes as
/// before (`[vct] code-graph identity migration ...` + a `migrate-identity`
/// RUNNING emit on a real migration).
///
/// The prefix is the canonical identity itself (code-graph classes are keyed
/// `<canonical>_<Base>`; the analyzer stamps `project == <canonical>`), so a
/// separate prefix argument would be redundant.
async fn migrate_stale_identities_for_build(
    app: &AppHandle,
    project_id: &str,
    canonical_identity: &str,
) {
    // The db handle resolves the interpreter + orchestrator root inside
    // `configure_vco_lib_command`. `from_identity = None` selects the sweep.
    let db = app.state::<Db>();
    match run_wp2_identity_migration(
        &db,
        canonical_identity,
        None, // sweep: discover every stale identity
        canonical_identity,
        true, // dry_run: probe
    )
    .await
    {
        Ok(probe) if probe.moved + probe.deduped + probe.left > 0 => {
            // Stale-identity rows exist → run the real sweep.
            match run_wp2_identity_migration(
                &db,
                canonical_identity,
                None,
                canonical_identity,
                false,
            )
            .await
            {
                Ok(s) => {
                    let detail = format!(
                        "identity migration (sweep) → '{}': moved={} deduped={} left={} failures={}",
                        canonical_identity, s.moved, s.deduped, s.left, s.failures,
                    );
                    tracing::info!("[vct] code-graph {}", detail);
                    emit_build(
                        app,
                        project_id,
                        build_status::RUNNING,
                        0,
                        Some("migrate-identity"),
                        None,
                    );
                }
                Err(e) => {
                    tracing::warn!(
                        "[vct] warning: code-graph identity sweep → '{}' failed: {} \
                         — proceeding with the build under the canonical identity \
                         (old-identity rows, if any, will be pruned when their files \
                         next change, not silently duplicated).",
                        canonical_identity,
                        e
                    );
                }
            }
        }
        Ok(_) => {
            // No stale-identity rows — nothing to migrate.
        }
        Err(e) => {
            tracing::warn!(
                "[vct] warning: code-graph identity sweep probe for '{}' \
                 failed: {} — proceeding with the build under the canonical identity.",
                canonical_identity,
                e
            );
        }
    }
}

/// Fire-and-forget the non-root metadata backfill (plan §WP-3 task 6, C2).
/// After a successful non-root build, spawn
/// `python -m vco_lib.codegraph_resync --backfill-metadata --project <canonical>`
/// DETACHED (mirrors the launcher's other detached `python -m` idioms —
/// `.silent()` + null stdin, no `.await` on completion). Soft-fail throughout:
/// a missing interpreter / unresolvable root / spawn error is logged and
/// swallowed — the backfill is a best-effort metadata top-up (`is_test`/`doc`),
/// never a build gate.
fn spawn_metadata_backfill(db: &Db, canonical_identity: String) {
    let mut cmd = match configure_vco_lib_command(db, "vco_lib.codegraph_resync") {
        Ok(c) => c,
        Err(e) => {
            tracing::warn!(
                "[vct] warning: metadata backfill for '{}' skipped — {}. \
                 is_test/doc flags will be topped up on the next backfill run.",
                canonical_identity,
                e
            );
            return;
        }
    };
    cmd.arg("--backfill-metadata")
        .arg("--project")
        .arg(&canonical_identity);
    // async_runtime::spawn, not tokio::spawn — sync fn; keeps the no-bare-
    // tokio::spawn-in-sync-fns invariant (safe from any calling context).
    tauri::async_runtime::spawn(async move {
        let mut cmd = cmd;
        match cmd.output().await {
            Ok(out) if out.status.success() => {}
            Ok(out) => {
                tracing::warn!(
                    "[vct] warning: metadata backfill for '{}' failed: {}",
                    canonical_identity,
                    vct_launcher_core::process::failure_evidence(
                        &out.status,
                        &String::from_utf8_lossy(&out.stderr),
                        vct_launcher_core::process::StderrKeep::FirstLine
                    )
                );
            }
            Err(e) => {
                tracing::warn!(
                    "[vct] warning: metadata backfill for '{}' failed to spawn: {}",
                    canonical_identity,
                    e
                );
            }
        }
    });
}

// ═══════════════════════════════════════════════════════════════════════════
// v0.2.107 (UPDATE-ALL, audits A-016 / CGWRITE-03) — what a bundle update owes
// the code graph, and the ONE launcher-side decision that starts it
// ═══════════════════════════════════════════════════════════════════════════
//
// Before: every bundle update queued a full analyzer pass with prune for every
// non-root project, unconditionally — and, when an extractor generation was
// owed, the Python bundle step ALSO spawned a detached forced walk, so one
// release owed every project two whole-repo walks (23–274 min each without a
// GPU, field report). Owner ruling: the code graph tracks the committed code of
// the main checkout and is updated when HEAD moves; simple and cheap beats
// fresh.
//
// Now one decision, [`decide_post_bundle_codegraph_pass`], reads:
//   * what the bundle step said about the Python-decided axes
//     ([`BundleCodegraphWalk`]: a detached driver is already walking / a forced
//     walk is owed and handed to us / nothing owed);
//   * the project's last build row;
//   * the commit the last build recorded and the checkout's HEAD.
// and returns at most ONE pass. Pure; the git probe ([`probe_git_facts`]) and
// the spawn live at the edges.

use crate::commands::projects_v2::BundleCodegraphWalk;

/// The shape of one analyzer run the launcher starts.
///
/// Serialized (v0.2.107 U-1) into `code_graph_builds.pending_mode` so a
/// queued pass resumes with the shape it was decided with — see
/// [`encode_pending_mode`] / [`decode_pending_mode`].
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(crate) enum BuildMode {
    /// Whole-repo walk. `prune_stale` reaps rows of files that no longer exist
    /// (guarded by the analyzer's discovered-vs-walked preserve set);
    /// `force_rewalk` bypasses the per-file gate and lets the run write the
    /// extractor-generation stamp (`stamp_after_walk`).
    Full {
        prune_stale: bool,
        force_rewalk: bool,
    },
    /// `--incremental --since-commit <since>`: re-walks the files changed in
    /// `<since>..HEAD` (plus the analyzer's stale-row union) and removes the
    /// rows of files deleted/renamed in that range. NEVER `--prune-stale`: an
    /// incremental pass visits only the changed files, so a visit-based prune
    /// would judge every file it skipped.
    Incremental { since_commit: String },
}

/// Analyzer argv fragment for `mode` (appended after `<folder> --project <id>`).
pub(crate) fn build_mode_args(mode: &BuildMode) -> Vec<String> {
    match mode {
        BuildMode::Full {
            prune_stale,
            force_rewalk,
        } => {
            let mut a = Vec::new();
            if *prune_stale {
                a.push("--prune-stale".to_string());
            }
            if *force_rewalk {
                a.push("--force-rewalk".to_string());
            }
            a
        }
        BuildMode::Incremental { since_commit } => vec![
            "--incremental".to_string(),
            "--since-commit".to_string(),
            since_commit.clone(),
        ],
    }
}

/// The stored form of a decided pass shape (`code_graph_builds.pending_mode`,
/// migration 052). JSON, e.g. `{"kind":"full","prune_stale":true,
/// "force_rewalk":true}` or `{"kind":"incremental","since_commit":"<sha>"}`.
pub(crate) fn encode_pending_mode(mode: &BuildMode) -> String {
    // A two-variant enum of bools and a String cannot fail to serialize.
    serde_json::to_string(mode).unwrap_or_default()
}

/// Read a stored pass shape back. `None` for no value or one this build
/// cannot read (a row written by a newer launcher) — the caller then
/// resumes the row as a plain pass, which is what it did before U-1.
pub(crate) fn decode_pending_mode(stored: Option<&str>) -> Option<BuildMode> {
    serde_json::from_str(stored?).ok()
}

/// PURE (v0.2.107 U-1): the shape a RESUMED build runs with, from the shape
/// its row stored and — for an incremental pass only — what git says now.
///
/// * no stored shape → `Full { prune_stale: false, force_rewalk: false }`,
///   the boot-resume default since 2026-05-12 (first builds, re-analyses);
/// * a stored full pass → exactly that pass, so an owed forced walk keeps
///   `--force-rewalk` and writes its generation stamp;
/// * a stored incremental pass → the same `--since-commit` while that commit
///   is still HEAD or an ancestor of it (`<since>..HEAD` still names every
///   committed change since the last build); otherwise — history rewritten
///   while the launcher was down, git not runnable, no HEAD — one full pass
///   with prune, which is what the decision itself chooses when the recorded
///   commit is not an ancestor of HEAD.
pub(crate) fn resumed_build_mode(stored: Option<BuildMode>, git: &GitFacts) -> BuildMode {
    match stored {
        None => BuildMode::Full {
            prune_stale: false,
            force_rewalk: false,
        },
        Some(full @ BuildMode::Full { .. }) => full,
        Some(BuildMode::Incremental { since_commit }) => {
            let still_valid = git.head.as_deref() == Some(since_commit.as_str())
                || git.recorded_is_ancestor == Some(true);
            if still_valid {
                BuildMode::Incremental { since_commit }
            } else {
                BuildMode::Full {
                    prune_stale: true,
                    force_rewalk: false,
                }
            }
        }
    }
}

/// PURE (v0.2.107 audit N-1): the shape a user Retry / Re-analyse
/// (`rebuild_code_graph`) runs. Always a full pass with the caller's
/// `prune_stale`; `--force-rewalk` is added when the row still stores an owed
/// forced walk — a decided pass the boot sweep failed after
/// `MAX_BOOT_REQUEUES`, or one still queued — so the Retry the failure
/// message asks for writes the generation stamp that walk owed. A stored
/// incremental pass is covered by the full pass and adds nothing.
pub(crate) fn retry_build_mode(prune_stale: bool, stored: Option<&BuildMode>) -> BuildMode {
    let force_rewalk = matches!(
        stored,
        Some(BuildMode::Full {
            force_rewalk: true,
            ..
        })
    );
    BuildMode::Full {
        prune_stale,
        force_rewalk,
    }
}

/// How the project's `code_graph_builds` row reads for this decision.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum LastBuild {
    /// No row, or a `skipped` one: nothing has been indexed by a build yet.
    Absent,
    /// `success` or `partial` (a completed walk; partial = some rows failed —
    /// re-walking everything would not fix a row Weaviate keeps refusing).
    Completed,
    /// `failed`, an abandoned `running` row, or an unknown status.
    Failed { status: String },
    /// A live `pending` / `running` build: something is already walking.
    InFlight { status: String },
}

/// Classify the build row. A launcher-run `running` row (pid NULL) is live
/// only while its heartbeat is fresh — the same read-time guard
/// `get_code_graph_build_status` applies, through the same
/// `heartbeat_is_stale`. A detached (pid-bearing) row is judged by the boot
/// pid sweep, not here, so it reads as in flight.
pub(crate) fn classify_last_build(
    row: Option<&CodeGraphBuildRow>,
    now_ms: i64,
    stale_secs: u64,
) -> LastBuild {
    let Some(r) = row else {
        return LastBuild::Absent;
    };
    match r.status.as_str() {
        build_status::SUCCESS | build_status::PARTIAL => LastBuild::Completed,
        build_status::SKIPPED => LastBuild::Absent,
        build_status::FAILED => LastBuild::Failed {
            status: r.status.clone(),
        },
        build_status::PENDING | build_status::RUNNING => {
            if r.pid.is_none()
                && r.status == build_status::RUNNING
                && crate::db::kg_syncs::heartbeat_is_stale(
                    r.heartbeat_at,
                    r.started_at,
                    now_ms,
                    stale_secs,
                )
            {
                LastBuild::Failed {
                    status: format!("{} (abandoned)", r.status),
                }
            } else {
                LastBuild::InFlight {
                    status: r.status.clone(),
                }
            }
        }
        other => LastBuild::Failed {
            status: other.to_string(),
        },
    }
}

/// What git says about the main checkout. `None` = could not tell.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct GitFacts {
    /// Full SHA of HEAD (`rev-parse --verify HEAD`).
    pub head: Option<String>,
    /// Is the recorded commit an ancestor of HEAD? Asked only when the two differ.
    pub recorded_is_ancestor: Option<bool>,
    /// v0.2.107 (U-4): `git` itself could not be run (not on the launcher's
    /// PATH, spawn error) — distinct from a `rev-parse` that ran and found no
    /// HEAD (`head: None` with this `false`).
    pub git_unavailable: bool,
}

/// The decision's answer: at most one pass, always with a reason the user sees.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum CodegraphPass {
    Nothing { reason: String },
    Run { mode: BuildMode, reason: String },
}

fn short_sha(sha: &str) -> &str {
    &sha[..sha.len().min(12)]
}

/// THE post-bundle code-graph decision. Pure. Order, and why:
///
/// 1. a first create always builds (no prune: nothing can be stale yet);
/// 2. a detached driver the bundle step started IS this update's walk;
/// 3. a live build already walks the project — never a second one (an owed
///    forced walk stays owed: no stamp is written, the next update asks again);
/// 4. an owed forced walk handed to us → ONE full `--force-rewalk` pass;
/// 5. no completed build, or a failed one → one full pass;
/// 6. git could not be run at all → one full pass, as before v0.2.107 (the
///    launcher cannot tell whether HEAD moved; a short GUI PATH must not
///    silently stop every re-index);
/// 6b. no git HEAD (a `rev-parse` that ran and failed: not a repository, no
///    commit yet) → nothing (the graph follows commits; Re-analyze is the
///    user's full pass);
/// 7. no recorded commit → one full pass (the baseline is re-proven);
/// 8. HEAD equals the recorded commit → nothing. A dirty tree does not change
///    that: the analyzer indexes committed content (`<since>..HEAD`), and
///    uncommitted edits are never indexed (the graph follows commits);
/// 9. HEAD moved and the recorded commit is its ancestor → incremental since
///    the recorded commit;
/// 10. otherwise (rewritten history, unknown object) → one full pass.
pub(crate) fn decide_post_bundle_codegraph_pass(
    is_initial_create: bool,
    walk: &BundleCodegraphWalk,
    walk_reason: Option<&str>,
    last: &LastBuild,
    recorded_commit: Option<&str>,
    git: &GitFacts,
) -> CodegraphPass {
    let full = |prune_stale: bool, force_rewalk: bool, reason: String| CodegraphPass::Run {
        mode: BuildMode::Full {
            prune_stale,
            force_rewalk,
        },
        reason,
    };
    if is_initial_create {
        return full(false, false, "first build of this project".to_string());
    }
    if *walk == BundleCodegraphWalk::Background {
        return CodegraphPass::Nothing {
            reason: format!(
                "the bundle update started a background re-index ({}); it is this \
                 update's one walk",
                walk_reason.unwrap_or("owed work")
            ),
        };
    }
    if let LastBuild::InFlight { status } = last {
        return CodegraphPass::Nothing {
            reason: format!("a code-graph build is already {}", status),
        };
    }
    if *walk == BundleCodegraphWalk::Forced {
        return full(
            true,
            true,
            format!(
                "a full re-walk is owed ({})",
                walk_reason.unwrap_or("extractor generation changed")
            ),
        );
    }
    match last {
        LastBuild::Absent => {
            return full(true, false, "no completed build is recorded".to_string())
        }
        LastBuild::Failed { status } => {
            return full(
                true,
                false,
                format!("the last build did not complete ({})", status),
            )
        }
        LastBuild::Completed | LastBuild::InFlight { .. } => {}
    }
    if git.git_unavailable {
        return full(
            true,
            false,
            "git could not be run by the launcher, so whether HEAD moved is unknown".to_string(),
        );
    }
    let Some(head) = git.head.as_deref() else {
        return CodegraphPass::Nothing {
            reason: "no git HEAD in the project folder — the code graph follows \
                     commits; use Re-analyze for a full pass"
                .to_string(),
        };
    };
    let Some(recorded) = recorded_commit.filter(|c| !c.trim().is_empty()) else {
        return full(true, false, "no analyzed commit is recorded".to_string());
    };
    if recorded == head {
        return CodegraphPass::Nothing {
            reason: format!("HEAD {} is unchanged since the last build", short_sha(head)),
        };
    }
    if git.recorded_is_ancestor == Some(true) {
        return CodegraphPass::Run {
            mode: BuildMode::Incremental {
                since_commit: recorded.to_string(),
            },
            reason: format!(
                "HEAD moved {}..{} — only the changed files are re-walked",
                short_sha(recorded),
                short_sha(head)
            ),
        };
    }
    full(
        true,
        false,
        format!(
            "the recorded commit {} is not an ancestor of HEAD {}",
            short_sha(recorded),
            short_sha(head)
        ),
    )
}

/// The user-facing notice for a decision ("what was queued and why, or that
/// nothing was needed").
pub(crate) fn codegraph_pass_notice(pass: &CodegraphPass) -> String {
    match pass {
        CodegraphPass::Nothing { reason } => format!("Code graph: nothing queued — {}.", reason),
        CodegraphPass::Run {
            mode: BuildMode::Incremental { .. },
            reason,
        } => {
            format!("Code graph: incremental pass queued — {}.", reason)
        }
        CodegraphPass::Run {
            mode: BuildMode::Full { .. },
            reason,
        } => {
            format!("Code graph: full pass queued — {}.", reason)
        }
    }
}

/// The I/O half: HEAD of `folder` and, when it differs from `recorded`,
/// whether `recorded` is its ancestor. Soft-fail to `None` everywhere; a
/// `git` that could not be spawned at all is reported as `git_unavailable`
/// (U-4), never as "no HEAD".
pub(crate) async fn probe_git_facts(folder: &std::path::Path, recorded: Option<&str>) -> GitFacts {
    async fn git(folder: &std::path::Path, args: &[&str]) -> Option<std::process::Output> {
        tokio::process::Command::new("git")
            .silent()
            .arg("-C")
            .arg(folder)
            .args(args)
            .stdin(std::process::Stdio::null())
            .output()
            .await
            .ok()
    }
    let Some(rev_parse) = git(folder, &["rev-parse", "--verify", "--quiet", "HEAD"]).await else {
        return GitFacts {
            git_unavailable: true,
            ..GitFacts::default()
        };
    };
    let head = Some(rev_parse)
        .filter(|o| o.status.success())
        .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string())
        .filter(|s| !s.is_empty());
    let recorded_is_ancestor = match (head.as_deref(), recorded) {
        (Some(h), Some(r)) if !r.trim().is_empty() && r != h => {
            git(folder, &["merge-base", "--is-ancestor", r, h])
                .await
                .and_then(|o| match o.status.code() {
                    Some(0) => Some(true),
                    Some(1) => Some(false),
                    _ => None,
                })
        }
        _ => None,
    };
    GitFacts {
        head,
        recorded_is_ancestor,
        git_unavailable: false,
    }
}

/// Persist code-graph provenance into the project's binding after a successful
/// build (plan §WP-3 task 4): `last_analyzed_commit` / `last_analyzed_at`,
/// preserving `collection_prefix` / `enabled` / `config` and the model RECORD
/// (`embedding_model` / `embedding_dim`), which `vco_lib.code_embed_model`
/// owns since v0.2.102 W6-B2 — it stamps a model only once its slot is
/// complete, so a build that is still filling a new model's slot must not
/// overwrite it here (the analyzer has already written the row when this
/// runs). One exception (re-review LOW-10): a binding that never had a real
/// build (`last_analyzed_at` NULL — the hardcoded codesage/2048 seed) takes
/// THIS build's provenance as its first record, so a soft-failed Python stamp
/// can never leave the seed looking like a record (the timestamp below would
/// otherwise turn it into one).
///
/// W6-B2 final round (review F3 — confirmed real): that promotion happens
/// ONLY when this build's model is provably a complete slot: a SUCCESS build
/// (`build_complete`; a PARTIAL one is not), not a fill run (`prov.filling`),
/// and no fill toward that model recorded in `config_json.code_model_fill`.
/// Otherwise a seed is stamped with NO model (the placeholder never becomes a
/// record; the next run reads the record off the live data). Soft-fail: a DB
/// hiccup is logged, never propagated.
fn persist_codegraph_provenance(
    db: &Db,
    project_id: &str,
    canonical_identity: &str,
    prov: &CodegraphProvenance,
    analyzed_at: i64,
    build_complete: bool,
) {
    let existing = db.get_project_codegraph_binding(project_id).ok().flatten();
    let collection_prefix = existing
        .as_ref()
        .map(|b| b.collection_prefix.clone())
        .unwrap_or_else(|| canonical_identity.to_string());
    let enabled = existing.as_ref().map(|b| b.enabled).unwrap_or(true);
    let config = existing
        .as_ref()
        .map(|b| b.config.clone())
        .unwrap_or(serde_json::Value::Null);
    let seeded = existing
        .as_ref()
        .is_none_or(|b| b.last_analyzed_at.is_none());
    let fill_toward_model = config
        .get("code_model_fill")
        .and_then(|f| f.get("target"))
        .and_then(|t| t.as_str())
        .is_some_and(|t| t.eq_ignore_ascii_case(&prov.model));
    let promotable = build_complete && !prov.filling && !fill_toward_model;
    let (embedding_model, embedding_dim) = if seeded && promotable {
        (Some(prov.model.clone()), Some(prov.dim))
    } else if seeded {
        (None, None)
    } else {
        (
            existing.as_ref().and_then(|b| b.embedding_model.clone()),
            existing.as_ref().and_then(|b| b.embedding_dim),
        )
    };
    if let Err(e) = db.set_project_codegraph_binding(
        project_id,
        &collection_prefix,
        embedding_model.as_deref(),
        embedding_dim,
        prov.analyzed_commit.as_deref(),
        Some(analyzed_at),
        enabled,
        &config,
    ) {
        tracing::warn!(
            "[vct] warning: could not persist code-graph provenance for {}: {}",
            project_id,
            e
        );
    }
}

/// Look for `code-graph-analyze` in (in order):
///   1. `<project>/.claude/scripts/code-graph-analyze` — projects that
///      shipped with their own copy.
///   2. `$VCT_LAUNCHER_SCRIPTS_DIR/code-graph-analyze` — env override
///      used by tests + by install.py to point the launcher at the
///      orchestrator install dir.
///   3. `<exe>/../.claude/scripts/code-graph-analyze` — when the launcher
///      runs from a built bundle alongside the orchestrator install.
///   4. `code-graph-analyze` on PATH — system-wide install.
///
/// Returns `None` if nothing resolves; caller records this as a build
/// failure with a clear "script not found" message.
pub(crate) fn resolve_analyzer_script(
    project_folder: &std::path::Path,
) -> Option<std::path::PathBuf> {
    let bin = if cfg!(windows) {
        "code-graph-analyze.ps1"
    } else {
        "code-graph-analyze"
    };
    resolve_bundled_script(project_folder, bin)
}

/// Generic resolver for a bundled `.claude/scripts/<bin>` wrapper, shared by
/// `resolve_analyzer_script` (code-graph-analyze) and
/// `orchestrator_core::build_script_command` (kg-sync, kg-duplicates,
/// code-graph-analyze), `kg_sync::resolve_kg_sync_script` and
/// `kg_summary::resolve_summary_script`. One home for the stale-guard so a fix
/// here reaches every wrapper; the candidate LADDER itself is
/// `vct_launcher_core::paths` (tier 1's path + tiers 2-4), never a copy here.
///
/// Order:
///   1. Project-local `<project>/.claude/scripts/<bin>` — but for wrappers
///      that ship the resilient (RT-4-era) interpreter ladder, ONLY if the
///      copy on disk still carries the ladder marker. A stale pre-RT-4 copy
///      (or an unreadable file) is skipped: WARN once, emit a best-effort
///      per-project deferral, and fall through to the orchestrator copy.
///   2-4. Orchestrator copy via `$VCT_LAUNCHER_SCRIPTS_DIR`, sibling-of-exe,
///      then PATH — `vct_launcher_core::paths::resolve_orchestrator_script`,
///      the shared ladder's own tiers.
///
/// Returns `None` if nothing resolves.
pub(crate) fn resolve_bundled_script(
    project_folder: &std::path::Path,
    bin: &str,
) -> Option<std::path::PathBuf> {
    // 1. Project-local — the shared ladder's tier-1 path, vetted here.
    let p1 = vct_launcher_core::paths::project_script_path(project_folder, bin);
    if p1.is_file() {
        // Live bug (2026-07-10 dogfood): a project shipped a stale 2026-02
        // (pre-RT-4) `code-graph-analyze` that hardcoded an absolute venv
        // path; the launcher preferred it on MERE EXISTENCE and the build
        // exited 127. For wrappers that ship the resilient ladder, require
        // the marker before trusting the project-local copy. Wrappers that
        // never carried the marker (e.g. kg-duplicates) skip the check —
        // marker-checking them would flag every healthy copy as stale.
        //
        // v0.2.92: WHICH wrappers those are is no longer a hand-written list
        // (it named 2 stems and a field project carried 5 stale wrappers).
        // The SHIPPED template decides — see `wrapper_requires_resilience_marker`.
        if !wrapper_requires_resilience_marker(bin) || analyzer_wrapper_is_resilient(&p1) {
            return Some(p1);
        }
        let fallback = vct_launcher_core::paths::resolve_orchestrator_script(bin);
        tracing::warn!(
            "[codegraph] WARN: project-local wrapper {} is stale \
             (pre-RT-4: no resilient interpreter-discovery marker); \
             orchestrator fallback: {}",
            p1.display(),
            fallback
                .as_ref()
                .map(|p| p.display().to_string())
                .unwrap_or_else(|| "NONE — this operation will fail".to_string())
        );
        emit_stale_wrapper_deferral(project_folder, bin, &p1, fallback.as_deref());
        return fallback;
    }

    vct_launcher_core::paths::resolve_orchestrator_script(bin)
}

/// The string a healthy (RT-4+) wrapper must still contain.
///
/// MUST MATCH `vco_lib/wrapper_health.py::RESILIENT_WRAPPER_MARKER` — the
/// Python side answers the same question at bundle-install time. The literal
/// is pinned by `tests/test_v0292_wrapper_health.py::MarkerParityTests`.
pub(crate) const RESILIENT_WRAPPER_MARKER: &str = "VCT_INSTALL_ROOT";

/// The SECOND way a wrapper can honour the ladder, since v0.2.94: by SOURCING
/// it (`templates/scripts/vct_venv_ladder.{sh,ps1}`, which carries
/// `$VCT_INSTALL_ROOT` itself) instead of inlining it.
///
/// Without this, the v0.2.94 extraction would have silently retired the
/// staleness check for every wrapper it touched — a migrated shipped template
/// no longer contains the first marker, so `wrapper_requires_resilience_marker`
/// would return `false` and the pre-VCO copies the 2026-09-05 field project
/// carried (kg-sync, kg-search, kg-info, code-graph-query, code-graph-analyze,
/// all pointing at another checkout's venv) would stop being detected.
///
/// MUST MATCH `vco_lib/wrapper_health.py::LADDER_DELEGATION_MARKER`. The
/// literal is pinned by `tests/test_v0292_stale_wrapper_first_install.py`.
pub(crate) const LADDER_DELEGATION_MARKER: &str = "vct_venv_ladder";

/// Do these wrapper bytes honour the resilient ladder, either shape?
/// MUST MATCH `vco_lib/wrapper_health.py::bytes_are_resilient`.
fn contents_are_resilient(contents: &str) -> bool {
    contents.contains(RESILIENT_WRAPPER_MARKER) || contents.contains(LADDER_DELEGATION_MARKER)
}

/// Does `<bin>` ship the resilient (`$VCT_INSTALL_ROOT`) ladder, and therefore
/// need its project-local copy stale-checked?
///
/// v0.2.92 — DERIVED, not hand-listed. This used to be
/// `matches!(stem, "code-graph-analyze" | "kg-sync")`, and the Python probe
/// carried a parallel 4-entry tuple. A field project (2026-09-05) held FIVE
/// pre-VCO wrappers — `kg-sync`, `kg-search`, `kg-info`, `code-graph-query`,
/// `code-graph-analyze` — all pointing at another checkout's venv and another
/// project's `KG_COLLECTION` default; exactly one of them was noticed.
///
/// The enumeration now reads the SHIPPED TEMPLATE: `<repo>/templates/scripts/<bin>`
/// is the same file `vco_lib.wrapper_health` reads, so both sides cover the
/// identical set and a wrapper added in a future release is covered the day it
/// ships. It also DERIVES the exclusions the old list spelled out by hand —
/// `kg-duplicates` and `generate-kg-summary.py` carry no marker in their
/// shipped form, so they are still never marker-checked.
///
/// Conservative when the shipped template cannot be read (no repo root,
/// missing file): returns `false` ⇒ the project-local copy is trusted. An
/// undecidable case must not condemn a healthy file.
fn wrapper_requires_resilience_marker(bin: &str) -> bool {
    let Ok(repo_root) = crate::commands::installer::find_local_repo_root() else {
        return false;
    };
    let shipped = repo_root.join("templates").join("scripts").join(bin);
    match std::fs::read_to_string(&shipped) {
        Ok(contents) => contents_are_resilient(&contents),
        Err(_) => false,
    }
}

/// Every project-local wrapper under `<project>/.claude/scripts` that is
/// marker-bearing upstream but stale on disk. Used by the deferral emitter so
/// the entry names ALL of them, not just whichever one happened to be resolved
/// first (the deferral writer dedups by `condition_id`, so the old per-`bin`
/// emit named exactly one wrapper however many were broken).
fn stale_project_wrappers(project_folder: &std::path::Path) -> Vec<String> {
    let Ok(repo_root) = crate::commands::installer::find_local_repo_root() else {
        return Vec::new();
    };
    let shipped_dir = repo_root.join("templates").join("scripts");
    let scripts_dir = project_folder.join(".claude").join("scripts");
    let Ok(entries) = std::fs::read_dir(&shipped_dir) else {
        return Vec::new();
    };
    let mut out: Vec<String> = entries
        .filter_map(|e| e.ok())
        .filter(|e| e.path().is_file())
        .filter(|e| {
            std::fs::read_to_string(e.path())
                .map(|c| contents_are_resilient(&c))
                .unwrap_or(false)
        })
        .map(|e| e.file_name().to_string_lossy().to_string())
        .filter(|name| {
            let installed = scripts_dir.join(name);
            installed.is_file() && !analyzer_wrapper_is_resilient(&installed)
        })
        .collect();
    out.sort();
    out
}

/// Health-check a project-local `code-graph-analyze` / `.ps1` wrapper: does
/// it carry the RESILIENT interpreter-discovery ladder shipped since RT-4
/// (2026-06-27)?
///
/// Marker: `VCT_INSTALL_ROOT`. It appears in BOTH the shipped `.sh` and
/// `.ps1` templates as the canonical orchestrator-clone-root venv tier, and
/// is ABSENT from the pre-RT-4 2026-02 wrapper that hardcoded an absolute
/// venv path (the wrapper this guard exists to reject). We deliberately DO
/// NOT add a fresh marker line to the templates — we detect a string that is
/// already shipped, so the check stays true no matter how the templates are
/// re-worded, as long as they keep honouring `$VCT_INSTALL_ROOT`.
///
/// Conservative default: an unreadable file returns `false` (treated as
/// stale). Falling through to the orchestrator copy is always safe — that
/// candidate is healthy by definition of the ladder.
fn analyzer_wrapper_is_resilient(path: &std::path::Path) -> bool {
    match std::fs::read_to_string(path) {
        Ok(contents) => contents_are_resilient(&contents),
        Err(_) => false,
    }
}

/// The `Detected:` prose for `stale_codegraph_wrapper_pending`. Pure, so the
/// honesty of the claim can be tested without spawning the emitter.
///
/// v0.2.92: this text used to assert "The launcher is currently falling back
/// to the healthy orchestrator copy, so builds still work" — unconditionally,
/// with no reference to whether a fallback had in fact resolved. On the
/// 2026-09-05 field report it had NOT: the code-graph build died with "script
/// not found", and the KG sync never consulted this guard at all, ran the
/// stale wrapper, and failed 329/329. A mechanism must not be credited by a
/// sentence; report what actually resolved.
fn stale_wrapper_detected_text(
    all_stale: &[String],
    stale_wrapper: &std::path::Path,
    fallback: Option<&std::path::Path>,
) -> String {
    let stale_list = all_stale
        .iter()
        .map(|n| format!("\n  - .claude/scripts/{}", n))
        .collect::<String>();
    let consequence = match fallback {
        Some(p) => format!(
            "For THIS operation the launcher fell back to the orchestrator \
             copy at {} — but that fallback is per-call and is not guaranteed \
             to resolve (it depends on $VCT_LAUNCHER_SCRIPTS_DIR / the \
             launcher binary's location / $PATH).",
            p.display()
        ),
        None => "NO orchestrator fallback resolved for this wrapper \
             ($VCT_LAUNCHER_SCRIPTS_DIR unset, no sibling-of-exe copy, not on \
             $PATH), so the operation that needed it FAILED with \
             \"script not found\". This is not cosmetic."
            .to_string(),
    };
    format!(
        "One or more project-local VCO wrappers under .claude/scripts are \
         pre-RT-4 (2026-02-era) or pre-VCO copies: they lack the resilient \
         $VCT_INSTALL_ROOT interpreter-discovery ladder that the shipped \
         version carries, so they hard-code a venv path from another checkout \
         (exit 127 / ModuleNotFoundError) and the pre-VCO generation also \
         defaults KG_COLLECTION to a FOREIGN collection name — running one \
         can write another project's knowledge graph.\n\
         Stale wrapper(s) detected:{}\n\
         (resolution that tripped this: {})\n\
         {}",
        stale_list,
        stale_wrapper.display(),
        consequence
    )
}

/// Best-effort: append a per-project `stale_codegraph_wrapper_pending`
/// deferral entry to `<project>/.claude/context/UPDATE_DEFERRED.md`,
/// suggesting a single-file `--force` refresh of the stale wrapper.
///
/// Reuses the sanctioned `vco_lib.deferral_report.{DeferralEntry,
/// DeferralReport}` machinery via a `-c` snippet — the same subprocess-into-
/// Python pattern as `binding_reconcile`'s deferral emits and
/// `storage_ux::emit_deferral` (mirror-don't-fork: these deferral emitters
/// are deliberately kept as thin local mirrors of the one Python writer).
/// Idempotent at the Python layer (`add_entry` dedups by `condition_id`), so
/// repeated resolutions don't pile up duplicate rows. Soft-fails at every
/// gate (no repo root, no python, subprocess error) — a deferral is an FYI,
/// never a blocker for the resolution it annotates.
fn emit_stale_wrapper_deferral(
    project_folder: &std::path::Path,
    bin: &str,
    stale_wrapper: &std::path::Path,
    fallback: Option<&std::path::Path>,
) {
    let repo_root = match crate::commands::installer::find_local_repo_root() {
        Ok(r) => r,
        Err(_) => return,
    };

    // v0.2.92: name EVERY stale wrapper, not just the one being resolved.
    // The deferral writer dedups by `condition_id`, so the previous per-`bin`
    // emit produced a single entry naming a single file — a field project with
    // five stale wrappers got one of them mentioned and the other four went
    // unreported.
    let mut all_stale = stale_project_wrappers(project_folder);
    let this_one = stale_wrapper
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| bin.to_string());
    if !all_stale.iter().any(|n| *n == this_one) {
        all_stale.push(this_one);
        all_stale.sort();
    }
    let detected = stale_wrapper_detected_text(&all_stale, stale_wrapper, fallback);
    // POSIX single-quote the folder for the emitted shell command (paths may
    // contain spaces; embedded single quotes use the standard '\'' escape).
    let folder_sh = format!(
        "'{}'",
        project_folder.display().to_string().replace('\'', r"'\''")
    );
    // install-bundle has NO single-file flag (verified against its argparse:
    // --folder/--update/--force/--dry-run only — no `--only`). Emitting an
    // invented flag would be argparse-rejected (the C-10 lesson). Give TWO
    // valid remediations: a targeted one-file copy from the bundle template,
    // or the full manifest-driven refresh (--force overwrites the stale copy).
    let copy_lines = all_stale
        .iter()
        .map(|n| {
            format!(
                "cp {root}/templates/scripts/{name} {folder}/.claude/scripts/{name}\n",
                root = repo_root.display(),
                name = n,
                folder = folder_sh
            )
        })
        .collect::<String>();
    let command_to_apply = format!(
        "# Option A — refresh JUST the stale wrapper(s) by copying the bundle \
         template(s) from this install's orchestrator root:\n\
         {copy_lines}\
         \n\
         # Option B — full manifest-driven bundle refresh. Since v0.2.92 a \
         plain --update already ADOPTS a wrapper that is provably a stale \
         shipped artifact (your bytes are backed up under \
         .claude/backups/bundle-adoptions/<ts>/ first), so --force is only \
         needed for files VCO could NOT prove were stale:\n\
         python -m vco_lib.project_init install-bundle --update \
         --folder {folder}",
        copy_lines = copy_lines,
        folder = folder_sh
    );

    // v0.2.77 (Part 7c task 4): interpreter resolution + the injection-safe
    // `-c` snippet + spawn now live in the shared deferral writer. The
    // deferral lands in the project's folder (`report_folder = project_folder`)
    // while importing `vco_lib` from the orchestrator clone
    // (`sys_path_root = repo_root`). Best-effort — a failure must not break
    // the analyzer fallback that already succeeded.
    let why_deferred = "Overwriting a wrapper without consent could clobber \
        local edits, so VCO does not do it from the launcher's resolution \
        path. This is NOT cosmetic: until the wrapper is refreshed, any \
        operation that resolves it may fail outright, or write into another \
        project's collection. Run one of the commands below.";
    let fields = crate::services::deferral::DeferralEntryFields {
        condition_id: "stale_codegraph_wrapper_pending",
        title: "Stale project-local VCO script wrapper(s)",
        detected: &detected,
        why_deferred,
        command_to_apply: &command_to_apply,
        // v0.2.92: was "info", which read as cosmetic next to a registry
        // class of `action_required`. A wrapper in this state can fail a
        // build outright or write a FOREIGN collection — that is a warning.
        severity: "warning",
    };
    if let Err(e) =
        crate::services::deferral::emit_deferral_entry(&repo_root, project_folder, &fields)
    {
        tracing::warn!("[codegraph] stale-wrapper deferral emit failed: {}", e);
    }
}

#[cfg(test)]
mod build_tests {
    use super::*;
    use std::fs;

    fn tmpdir(label: &str) -> std::path::PathBuf {
        let p = std::env::temp_dir().join(format!(
            "vct-cgbuild-{}-{}",
            label,
            uuid::Uuid::new_v4().simple()
        ));
        fs::create_dir_all(&p).unwrap();
        p
    }

    #[test]
    fn detect_finds_python_at_root() {
        let d = tmpdir("py");
        fs::write(d.join("hello.py"), b"print('hi')").unwrap();
        let langs = detect_supported_languages(&d, 3).unwrap();
        assert!(langs.contains("py"));
        fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn detect_skips_node_modules_and_venv() {
        let d = tmpdir("ignored");
        fs::create_dir_all(d.join("node_modules/lodash")).unwrap();
        fs::write(d.join("node_modules/lodash/index.js"), b"// vendor").unwrap();
        fs::create_dir_all(d.join(".venv/lib")).unwrap();
        fs::write(d.join(".venv/lib/m.py"), b"# vendor").unwrap();
        // No user source at the root.
        let langs = detect_supported_languages(&d, 3).unwrap();
        assert!(langs.is_empty(), "expected empty; got {:?}", langs);
        fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn detect_looks_into_folders_the_ignore_file_brings_back() {
        let d = tmpdir("vcoignore");
        fs::create_dir_all(d.join("vendor/ours")).unwrap();
        fs::write(d.join("vendor/ours/m.py"), b"x = 1").unwrap();
        fs::create_dir_all(d.join("third_party")).unwrap();
        fs::write(d.join("third_party/m.rs"), b"fn main() {}").unwrap();
        fs::write(d.join(".vcoignore"), b"vendor/theirs/\n").unwrap();
        let without = detect_supported_languages(&d, 3).unwrap();
        assert!(!without.contains("rs"), "{:?}", without);
        fs::write(d.join(".vcoignore"), b"!vendor/ours/\n").unwrap();
        assert!(detect_supported_languages(&d, 3).unwrap().contains("py"));
        fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn detect_walks_to_max_depth_only() {
        let d = tmpdir("depth");
        // depth 4 > max_depth 3 → must NOT be detected
        fs::create_dir_all(d.join("a/b/c/d")).unwrap();
        fs::write(d.join("a/b/c/d/deep.rs"), b"fn main() {}").unwrap();
        let langs = detect_supported_languages(&d, 3).unwrap();
        assert!(!langs.contains("rs"), "should not descend past depth 3");
        // depth 3 should be reachable
        fs::write(d.join("a/b/c/ok.rs"), b"fn main() {}").unwrap();
        let langs2 = detect_supported_languages(&d, 3).unwrap();
        assert!(langs2.contains("rs"));
        fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn detect_handles_empty_dir() {
        let d = tmpdir("empty");
        let langs = detect_supported_languages(&d, 3).unwrap();
        assert!(langs.is_empty());
        fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn detect_handles_missing_dir() {
        let bogus = std::env::temp_dir().join(format!("definitely-not-{}", uuid::Uuid::new_v4()));
        // Should not error out; should return empty set.
        let langs = detect_supported_languages(&bogus, 3).unwrap();
        assert!(langs.is_empty());
    }

    #[test]
    fn detect_picks_up_powershell_svelte_and_proto() {
        // v0.2.102 fix round: the analyzer indexes ps1/psm1/svelte, so a
        // PowerShell-only or Svelte-only project must NOT be SKIPPED by the
        // pre-build detector. The table mirrors inject_intent.EXT_TO_LANG
        // (parity test: TestExtLangOneHome in
        // tests/test_v02101_structure_hook_format.py).
        let d = tmpdir("ps1svelte");
        fs::write(d.join("tool.ps1"), b"function F {}").unwrap();
        fs::write(d.join("mod.psm1"), b"function G {}").unwrap();
        fs::write(d.join("App.svelte"), b"<script>let x = 1;</script>").unwrap();
        fs::write(d.join("svc.proto"), b"syntax = \"proto3\";").unwrap();
        let langs = detect_supported_languages(&d, 3).unwrap();
        for ext in ["ps1", "psm1", "svelte", "proto"] {
            assert!(langs.contains(ext), "missing {} in {:?}", ext, langs);
        }
        fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn detect_picks_up_typescript() {
        let d = tmpdir("ts");
        fs::write(d.join("a.ts"), b"export const x = 1;").unwrap();
        fs::write(d.join("b.tsx"), b"export const y = 2;").unwrap();
        let langs = detect_supported_languages(&d, 3).unwrap();
        assert!(langs.contains("ts"));
        assert!(langs.contains("tsx"));
        fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn parse_files_analyzed_extracts_count() {
        let stdout = "🔍 Analyzing codebase...\n\
                      📂 Found 5 python files to analyze\n\
                      \n============================================================\n\
                      ✅ Code Graph Analysis Complete\n\
                      ============================================================\n\
                      📊 Statistics:\n\
                         Modules: 5\n\
                         Classes: 3\n\
                         Functions: 12\n\
                         APIs: 0\n\
                         Files analyzed: 5\n\
                         Files skipped: 0\n";
        assert_eq!(parse_files_analyzed(stdout), Some(5));
    }

    #[test]
    fn parse_files_analyzed_returns_none_when_missing() {
        assert_eq!(parse_files_analyzed("nothing to see here"), None);
    }

    // --- v0.2.73 C-11 / RT-3: PRUNE_FAILURES= parsing + partial status ---

    #[test]
    fn parse_prune_failures_zero_is_some_zero() {
        // A clean prune positively confirms N=0 (absence-of-line is NOT
        // confirmation — that's the `None` case below).
        assert_eq!(parse_prune_failures("PRUNE_FAILURES=0"), Some(0));
    }

    #[test]
    fn parse_prune_failures_nonzero_extracts_count() {
        assert_eq!(parse_prune_failures("PRUNE_FAILURES=7"), Some(7));
    }

    #[test]
    fn parse_prune_failures_finds_line_among_other_output() {
        let stdout = "🔍 Analyzing codebase...\n\
                      📊 Statistics:\n\
                         Files analyzed: 5\n\
                      PRUNE_FAILURES=3\n\
                      done\n";
        assert_eq!(parse_prune_failures(stdout), Some(3));
    }

    #[test]
    fn parse_prune_failures_absent_is_none() {
        // Older analyzer / prune disabled — no line at all.
        assert_eq!(parse_prune_failures("Files analyzed: 5\n"), None);
        assert_eq!(parse_prune_failures(""), None);
    }

    #[test]
    fn parse_prune_failures_rejects_malformed() {
        // Non-digit payload, empty payload, and signed values must NOT
        // parse — they'd desync from the Python `^PRUNE_FAILURES=(\d+)$`
        // contract. A malformed line reads as "unknown" (None), never a
        // fabricated partial.
        assert_eq!(parse_prune_failures("PRUNE_FAILURES=abc"), None);
        assert_eq!(parse_prune_failures("PRUNE_FAILURES="), None);
        assert_eq!(parse_prune_failures("PRUNE_FAILURES=-1"), None);
        assert_eq!(parse_prune_failures("PRUNE_FAILURES=3.5"), None);
        assert_eq!(parse_prune_failures("PRUNE_FAILURES=3 extra"), None);
        // A near-miss prefix must not match.
        assert_eq!(parse_prune_failures("PRUNE_FAILURE=3"), None);
    }

    #[test]
    fn parse_prune_failures_tolerates_surrounding_whitespace() {
        // The line is fully trimmed before matching, so leading/trailing
        // whitespace (and a trailing CR from CRLF pipes) is fine.
        assert_eq!(parse_prune_failures("   PRUNE_FAILURES=4   "), Some(4));
        assert_eq!(parse_prune_failures("PRUNE_FAILURES=9\r"), Some(9));
    }

    #[test]
    fn success_or_partial_status_selects_partial_only_when_positive() {
        // N>0 → partial; N=0, absent, all → success. This is the exact
        // status-selection the exit-0 reader branch wires.
        assert_eq!(success_or_partial_status(Some(1)), build_status::PARTIAL);
        assert_eq!(success_or_partial_status(Some(42)), build_status::PARTIAL);
        assert_eq!(success_or_partial_status(Some(0)), build_status::SUCCESS);
        assert_eq!(success_or_partial_status(None), build_status::SUCCESS);
    }

    #[test]
    fn partial_path_preserves_files_analyzed() {
        // Regression guard for the whole point of C-11: a build that
        // inserted 5 files but had 3 prune failures is PARTIAL, and the
        // file count (5) MUST survive — it must NOT collapse to the
        // failed-branch's count=0.
        let stdout = "Files analyzed: 5\nPRUNE_FAILURES=3\n";
        let count = parse_files_analyzed(stdout).unwrap_or(0);
        let status = success_or_partial_status(parse_prune_failures(stdout));
        assert_eq!(status, build_status::PARTIAL);
        assert_eq!(count, 5, "files_analyzed must survive a partial build");
    }

    #[test]
    fn clean_prune_is_success_with_count() {
        let stdout = "Files analyzed: 8\nPRUNE_FAILURES=0\n";
        let count = parse_files_analyzed(stdout).unwrap_or(0);
        let status = success_or_partial_status(parse_prune_failures(stdout));
        assert_eq!(status, build_status::SUCCESS);
        assert_eq!(count, 8);
    }

    #[test]
    fn tail_log_truncates_long_output() {
        let big = "a".repeat(10_000);
        let tail = tail_log(&big);
        assert!(tail.len() < 5_000);
        assert!(tail.starts_with('…'));
    }

    #[test]
    fn tail_log_passes_through_short_output() {
        let small = "all good";
        assert_eq!(tail_log(small), "all good");
    }

    /// A HEALTHY (RT-4-era) project-local wrapper — one carrying the
    /// `VCT_INSTALL_ROOT` resilient-discovery marker — still wins on mere
    /// existence.
    #[test]
    fn resolve_analyzer_finds_project_local_copy() {
        let d = tmpdir("resolve");
        let scripts = d.join(".claude").join("scripts");
        fs::create_dir_all(&scripts).unwrap();
        let bin = if cfg!(windows) {
            "code-graph-analyze.ps1"
        } else {
            "code-graph-analyze"
        };
        let p = scripts.join(bin);
        // Include the RT-4 resilient-ladder marker so the health-check
        // (analyzer_wrapper_is_resilient) treats it as healthy.
        fs::write(
            &p,
            b"#!/usr/bin/env bash\n# CANDIDATES use $VCT_INSTALL_ROOT\necho ok\n",
        )
        .unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mut perms = fs::metadata(&p).unwrap().permissions();
            perms.set_mode(0o755);
            fs::set_permissions(&p, perms).unwrap();
        }

        let resolved = resolve_analyzer_script(&d).expect("must resolve");
        assert_eq!(resolved, p);
        fs::remove_dir_all(&d).ok();
    }

    /// v0.2.92: the marker-bearing set is DERIVED from `templates/scripts/`,
    /// not hand-listed. The old `matches!(stem, "code-graph-analyze" |
    /// "kg-sync")` covered 2 of the shipped wrappers; a field project
    /// (2026-09-05) carried FIVE stale ones and exactly one was noticed.
    ///
    /// Asserted against the REAL shipped templates so a wrapper that gains or
    /// loses the ladder changes this test's inputs automatically.
    ///
    /// Mutation check: restore the hardcoded `matches!` and the `kg-search` /
    /// `code-graph-query` / `kg-info` assertions fail.
    /// v0.2.92 (defect 4 of the 2026-09-05 field report): the deferral's
    /// prose must not credit a fallback that did not resolve.
    ///
    /// Mutation check: restore the old unconditional sentence ("The launcher
    /// is currently falling back to the healthy orchestrator copy, so builds
    /// still work") and the no-fallback assertions fail.
    #[test]
    fn detected_text_reports_the_fallback_that_actually_resolved() {
        let stale = std::path::Path::new("/p/.claude/scripts/kg-sync");
        let names = vec!["code-graph-analyze".to_string(), "kg-sync".to_string()];

        // No fallback resolved — the field case. The text must say so.
        let none = stale_wrapper_detected_text(&names, stale, None);
        assert!(
            none.contains("NO orchestrator fallback resolved"),
            "must state that nothing resolved; got:\n{none}"
        );
        assert!(
            !none.contains("builds still work"),
            "must not credit a fallback that did not fire; got:\n{none}"
        );

        // A fallback DID resolve — name it, and still do not promise it always
        // will (it is per-call and env-dependent).
        let some = stale_wrapper_detected_text(
            &names,
            stale,
            Some(std::path::Path::new("/orch/.claude/scripts/kg-sync")),
        );
        assert!(some.contains("/orch/.claude/scripts/kg-sync"));
        assert!(!some.contains("builds still work"));
        assert!(some.contains("not guaranteed"));

        // Both forms enumerate EVERY stale wrapper, not just the resolved one.
        for text in [&none, &some] {
            assert!(text.contains(".claude/scripts/kg-sync"));
            assert!(
                text.contains(".claude/scripts/code-graph-analyze"),
                "every stale wrapper must be named; got:\n{text}"
            );
        }
        // And the cross-project consequence is stated, not implied.
        assert!(none.contains("FOREIGN collection"));
    }

    #[test]
    fn wrapper_marker_requirement_is_derived_from_the_shipped_templates() {
        let repo_root = crate::commands::installer::find_local_repo_root()
            .expect("cargo test runs inside the checkout, so the root must resolve");
        let shipped = repo_root.join("templates").join("scripts");
        assert!(
            shipped.join("kg-search").is_file(),
            "fixture precondition: templates/scripts/kg-search must ship"
        );

        // Marker-bearing upstream — NONE of these were in the old hardcoded
        // 2-stem list, and all three were among the field project's stale set.
        for bin in ["kg-search", "kg-info", "code-graph-query"] {
            assert!(
                wrapper_requires_resilience_marker(bin),
                "{bin} ships the $VCT_INSTALL_ROOT ladder, so its project-local \
                 copy must be marker-checked"
            );
        }
        // Still covered (regression guard for the two the old list named).
        assert!(wrapper_requires_resilience_marker("code-graph-analyze"));
        assert!(wrapper_requires_resilience_marker("kg-sync"));

        // v0.2.94: these joined the marker-bearing set by SOURCING the shared
        // ladder (`LADDER_DELEGATION_MARKER`) instead of inlining it.
        // `kg-duplicates` in particular had NO ladder at all before, which is
        // why it used to be excluded here; a stale copy of it is now as
        // dangerous as a stale kg-sync. The two ladder libs are included for
        // the same reason: a stale copy of the lib breaks every wrapper that
        // sources it.
        for bin in [
            "kg-duplicates",
            "kg-dedup",
            "kg-migrate",
            "vct_venv_ladder.sh",
            "vct_venv_ladder.ps1",
        ] {
            assert!(
                wrapper_requires_resilience_marker(bin),
                "{bin} honours the ladder (inlined or sourced), so its \
                 project-local copy must be marker-checked"
            );
        }

        // NOT marker-bearing upstream — the exclusions the old list spelled
        // out by hand are now derived. Marker-checking these would flag every
        // healthy copy as stale.
        assert!(!wrapper_requires_resilience_marker(
            "generate-kg-summary.py"
        ));
        // A file VCO does not ship at all is never condemned.
        assert!(!wrapper_requires_resilience_marker("not-a-vco-script"));
    }

    /// The deferral names EVERY stale wrapper, not just the resolved one.
    /// The deferral writer dedups by `condition_id`, so a per-`bin` emit
    /// produced one entry naming one file however many were broken.
    #[test]
    fn stale_project_wrappers_lists_every_broken_copy() {
        let proj = tmpdir("stale-many");
        let scripts = proj.join(".claude").join("scripts");
        fs::create_dir_all(&scripts).unwrap();
        // Three stale (pre-VCO shape: another checkout's venv, foreign
        // collection default), one healthy, one VCO does not ship.
        for bin in ["kg-sync", "kg-search", "code-graph-query"] {
            fs::write(
                scripts.join(bin),
                b"#!/bin/bash\nsource /other/checkout/.venv/bin/activate\n",
            )
            .unwrap();
        }
        fs::write(
            scripts.join("kg-info"),
            b"#!/bin/bash\n: \"${VCT_INSTALL_ROOT:-}\"\n",
        )
        .unwrap();
        fs::write(scripts.join("my-own-tool"), b"#!/bin/bash\necho hi\n").unwrap();

        let found = stale_project_wrappers(&proj);
        assert_eq!(
            found,
            vec![
                "code-graph-query".to_string(),
                "kg-search".to_string(),
                "kg-sync".to_string()
            ],
            "every stale marker-bearing wrapper must be listed; healthy and \
             non-shipped files must not be"
        );
        fs::remove_dir_all(&proj).ok();
    }

    #[test]
    fn analyzer_wrapper_is_resilient_marker_check() {
        let d = tmpdir("marker");
        let healthy = d.join("healthy");
        let stale = d.join("stale");
        // Healthy wrapper, shape 1 (pre-v0.2.94): the tier is INLINED.
        fs::write(
            &healthy,
            b"#!/bin/bash\nCANDIDATES=( \"${VCT_INSTALL_ROOT:-}/.venv\" )\n",
        )
        .unwrap();
        // Stale pre-RT-4 wrapper: hardcoded absolute path, no ladder marker.
        fs::write(
            &stale,
            b"#!/bin/bash\nsource /home/user/.venv/bin/activate\n",
        )
        .unwrap();
        // Healthy wrapper, shape 2 (v0.2.94+): the tier is SOURCED from the
        // shared ladder. Without `LADDER_DELEGATION_MARKER` this reads as
        // stale, and every freshly-installed wrapper would be condemned.
        let delegating = d.join("delegating");
        fs::write(
            &delegating,
            b"#!/bin/bash\n. \"$SCRIPT_DIR/vct_venv_ladder.sh\"\n",
        )
        .unwrap();

        assert!(analyzer_wrapper_is_resilient(&healthy));
        assert!(analyzer_wrapper_is_resilient(&delegating));
        assert!(!analyzer_wrapper_is_resilient(&stale));
        // Unreadable / missing path → conservative default: stale.
        assert!(!analyzer_wrapper_is_resilient(&d.join("does-not-exist")));
        fs::remove_dir_all(&d).ok();
    }

    /// A STALE project-local wrapper (no RT-4 marker) is SKIPPED; the
    /// orchestrator copy (resolved via `$VCT_LAUNCHER_SCRIPTS_DIR`, candidate
    /// 2) wins instead — and a per-project deferral is emitted.
    #[test]
    fn resolve_analyzer_skips_stale_project_local_and_falls_back() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        let bin = if cfg!(windows) {
            "code-graph-analyze.ps1"
        } else {
            "code-graph-analyze"
        };

        // Project with a STALE project-local wrapper (no ladder marker).
        let proj = tmpdir("stale-proj");
        let scripts = proj.join(".claude").join("scripts");
        fs::create_dir_all(&scripts).unwrap();
        let stale_p = scripts.join(bin);
        fs::write(
            &stale_p,
            b"#!/bin/bash\nsource /nonexistent/.venv/bin/activate\n",
        )
        .unwrap();

        // Orchestrator copy reachable via VCT_LAUNCHER_SCRIPTS_DIR (candidate 2).
        let orch = tmpdir("orch-scripts");
        let orch_p = orch.join(bin);
        fs::write(
            &orch_p,
            b"#!/bin/bash\n# $VCT_INSTALL_ROOT ladder\necho ok\n",
        )
        .unwrap();

        // SAFETY: crate tests run single-threaded by default (see the note in
        // resolve_analyzer_returns_none_when_nothing_found).
        let saved_override = std::env::var_os("VCT_LAUNCHER_SCRIPTS_DIR");
        unsafe {
            std::env::set_var("VCT_LAUNCHER_SCRIPTS_DIR", &orch);
        }

        let resolved = resolve_analyzer_script(&proj).expect("must resolve to orchestrator copy");

        unsafe {
            match saved_override {
                Some(v) => std::env::set_var("VCT_LAUNCHER_SCRIPTS_DIR", v),
                None => std::env::remove_var("VCT_LAUNCHER_SCRIPTS_DIR"),
            }
        }

        // The stale project-local copy must NOT have been picked.
        assert_ne!(
            resolved, stale_p,
            "stale project-local wrapper must be skipped"
        );
        assert_eq!(resolved, orch_p, "orchestrator copy (candidate 2) must win");

        // Best-effort deferral: when python is on PATH + a repo root resolves,
        // the entry lands in the project's UPDATE_DEFERRED.md. We assert the
        // condition_id only if the file was written (the emit soft-fails in
        // sandboxes without python / repo root — that's by design).
        let deferral = proj
            .join(".claude")
            .join("context")
            .join("UPDATE_DEFERRED.md");
        if deferral.is_file() {
            let body = fs::read_to_string(&deferral).unwrap();
            assert!(
                body.contains("stale_codegraph_wrapper_pending"),
                "deferral body must carry the stale-wrapper condition_id; got:\n{}",
                body
            );
        }

        fs::remove_dir_all(&proj).ok();
        fs::remove_dir_all(&orch).ok();
    }

    #[test]
    fn resolve_analyzer_returns_none_when_nothing_found() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        // Empty project + cleared env override + emptied PATH.
        let d = tmpdir("resolve-none");

        // SAFETY: tests in this crate are single-threaded by default
        // (consistent with launch_returns_not_found_when_editor_missing
        // pattern in projects_v2). If parallelism is ever enabled we'd
        // need a Mutex around env vars.
        let saved_override = std::env::var_os("VCT_LAUNCHER_SCRIPTS_DIR");
        unsafe {
            std::env::remove_var("VCT_LAUNCHER_SCRIPTS_DIR");
        }

        // An empty PATH for THIS thread's lookups only (review R6).
        let resolved =
            vct_launcher_core::paths::with_lookup_path(Some(std::ffi::OsStr::new("")), || {
                resolve_analyzer_script(&d)
            });

        if let Some(p) = saved_override {
            unsafe {
                std::env::set_var("VCT_LAUNCHER_SCRIPTS_DIR", p);
            }
        }

        // The current_exe lookup may still find the test binary's parent
        // having a `.claude/scripts/...` somehow during dev, but in CI
        // sandboxes it generally doesn't. We accept either outcome but
        // check that the project-local path was definitely not picked
        // (it doesn't exist).
        if let Some(p) = resolved {
            // If something was found via current_exe traversal, it must
            // not be inside our temp project dir.
            assert!(
                !p.starts_with(&d),
                "must not find a non-existent project-local copy"
            );
        }
        fs::remove_dir_all(&d).ok();
    }

    /// Race-fix regression test (2026-05-06): codifies the invariant that
    /// `create_project_v2` must establish before `spawn_build`
    /// runs. Pre-fix the spawn was issued BEFORE `run_install_bundle`
    /// dropped `.claude/scripts/code-graph-analyze`; the background
    /// build task therefore raced ahead, found nothing, and failed with
    /// "code-graph-analyze script not found".
    ///
    /// This test simulates BOTH states of a fresh project folder:
    ///   1. Empty (just `.claude/`) — analyzer absent, project-local
    ///      lookup MUST return None (or fall through to a non-project
    ///      hit found via $PATH / $VCT_LAUNCHER_SCRIPTS_DIR — but never
    ///      a project-local hit). This is the broken state the spawn
    ///      task previously observed.
    ///   2. Bundle-installed (script present at the expected path) —
    ///      project-local lookup MUST resolve to the dropped script.
    ///      This is the state the spawn task now observes after the
    ///      ordering fix.
    ///
    /// If `create_project_v2` ever regresses and the spawn block migrates
    /// back above `run_install_bundle`, the production effect becomes
    /// "state 1" rather than "state 2" — and the build immediately
    /// reports "code-graph-analyze script not found", just as before
    /// the fix. We can't directly trap `create_project_v2`'s ordering
    /// in a unit test (it requires a Tauri AppHandle + real subprocess
    /// + populate DB), but we CAN trap the side-effect difference: a
    /// project-local hit is impossible without a prior bundle install.
    #[test]
    fn resolve_analyzer_requires_bundle_install_before_project_local_hit() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        let d = tmpdir("race-invariant");
        let scripts = d.join(".claude").join("scripts");
        let bin = if cfg!(windows) {
            "code-graph-analyze.ps1"
        } else {
            "code-graph-analyze"
        };
        let script = scripts.join(bin);

        // Isolate from a polluted dev environment: the test machine may
        // have $PATH / $VCT_LAUNCHER_SCRIPTS_DIR / sibling-of-exe hits
        // that would mask the project-local-only assertion. Save & wipe
        // env-derived lookup paths so steps 2-4 of `resolve_analyzer_script`
        // can't smuggle in a hit. (Step 3 — `current_exe` traversal — we
        // can't control; we explicitly tolerate a non-project-local hit
        // there and only assert the project-local lookup itself.)
        // SAFETY: cargo test runs this crate single-threaded by default.
        let saved_override = std::env::var_os("VCT_LAUNCHER_SCRIPTS_DIR");
        unsafe {
            std::env::remove_var("VCT_LAUNCHER_SCRIPTS_DIR");
        }
        // PATH is emptied for THIS thread's lookups only (review R6) — the
        // whole body below runs inside `with_lookup_path`.
        vct_launcher_core::paths::with_lookup_path(Some(std::ffi::OsStr::new("")), || {
            // STATE 1: pre-bundle (the buggy pre-fix order). The folder has
            // a `.claude/` from `populate_project_state_from_filesystem` but
            // NO scripts dir yet — bundle hasn't run. Project-local lookup
            // must NOT find a script under `<d>/.claude/scripts/`.
            fs::create_dir_all(d.join(".claude")).unwrap();
            let pre_resolved = resolve_analyzer_script(&d);
            assert!(
                pre_resolved.as_ref().map_or(true, |p| !p.starts_with(&d)),
                "pre-bundle: project-local hit IMPOSSIBLE — got {:?}",
                pre_resolved,
            );

            // STATE 2: post-bundle (the fixed order). `run_install_bundle`
            // has dropped the analyzer wrapper; project-local lookup MUST
            // find it now and prefer it (step 1 of the resolve order is
            // strictly highest priority). The bundle ships the RESILIENT
            // (RT-4-era) wrapper, so include the `VCT_INSTALL_ROOT` marker the
            // stale-wrapper health-check (v0.2.77) looks for.
            fs::create_dir_all(&scripts).unwrap();
            fs::write(
                &script,
                b"#!/usr/bin/env bash\n# CANDIDATES honour $VCT_INSTALL_ROOT\necho ok\n",
            )
            .unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let mut perms = fs::metadata(&script).unwrap().permissions();
                perms.set_mode(0o755);
                fs::set_permissions(&script, perms).unwrap();
            }
            let post_resolved = resolve_analyzer_script(&d).expect(
                "post-bundle: project-local script MUST resolve — \
             this is the invariant the create_project_v2 ordering fix establishes",
            );
            assert_eq!(
                post_resolved, script,
                "post-bundle: must prefer project-local script over fallbacks"
            );
        });

        // Restore env to avoid polluting later tests in the same process.
        if let Some(p) = saved_override {
            unsafe {
                std::env::set_var("VCT_LAUNCHER_SCRIPTS_DIR", p);
            }
        }

        fs::remove_dir_all(&d).ok();
    }

    /// v0.2.97 (lane T): the orchestrator-copy tiers of the bundled-script
    /// ladder — `$VCT_LAUNCHER_SCRIPTS_DIR`, sibling-of-exe, PATH — are the
    /// SHARED ladder, `vct_launcher_core::paths::resolve_orchestrator_script`.
    /// `resolve_bundled_script` used to walk its own copy of those tiers, so a
    /// fix to the shared ladder never reached a code-graph, kg-sync or
    /// kg-summary spawn (all three resolve through here).
    ///
    /// Mutation check: break tier 2 or tier 4 in the shared helper and this
    /// test fails. Against the old in-module copy it stayed green, which is
    /// the duplication this pins shut.
    #[test]
    fn bundled_script_fallback_tiers_are_the_shared_ladder() {
        let proj = tmpdir("shared-ladder-proj");
        let orch = tmpdir("shared-ladder-orch");
        // A name no sibling-of-exe clone can carry, so tier 3 never answers.
        let bin = "vct-lane-t-shared-ladder-probe";
        fs::write(orch.join(bin), b"#!/bin/sh\n").unwrap();
        let orch_dir = orch.to_string_lossy().into_owned();
        let empty_path = std::ffi::OsStr::new("");

        // Tier 2: the env override, with an empty lookup PATH.
        let mut via_env = None;
        vct_launcher_core::test_env::with_env_vars(
            &[("VCT_LAUNCHER_SCRIPTS_DIR", Some(orch_dir.as_str()))],
            || {
                via_env = vct_launcher_core::paths::with_lookup_path(Some(empty_path), || {
                    resolve_bundled_script(&proj, bin)
                });
            },
        );
        // Tier 4: PATH (injected for this thread only), with no env override.
        let mut via_path = None;
        let mut shared = None;
        vct_launcher_core::test_env::with_env_vars(&[("VCT_LAUNCHER_SCRIPTS_DIR", None)], || {
            vct_launcher_core::paths::with_lookup_path(Some(orch.as_os_str()), || {
                via_path = resolve_bundled_script(&proj, bin);
                shared = vct_launcher_core::paths::resolve_installed_script(&proj, bin);
            });
        });

        assert_eq!(
            via_env,
            Some(orch.join(bin)),
            "tier 2 ($VCT_LAUNCHER_SCRIPTS_DIR)"
        );
        assert_eq!(via_path, Some(orch.join(bin)), "tier 4 (PATH)");
        assert_eq!(
            via_path, shared,
            "codegraph and the shared ladder give one answer"
        );

        fs::remove_dir_all(&proj).ok();
        fs::remove_dir_all(&orch).ok();
    }

    // ═══════════════════════════════════════════════════════════════════
    // v0.2.82 (WP-3): identity SSOT, provenance parsing, embedding-change
    // classification, resume root-skip decision.
    // ═══════════════════════════════════════════════════════════════════

    use vct_launcher_core::db::models::ProjectHost;
    use vct_launcher_core::db::Db;

    // ─── T14: identity matrix (pure `pick_codegraph_identity`) ───────────

    #[test]
    fn identity_prefers_binding_prefix_verbatim() {
        let (id, src) =
            pick_codegraph_identity(Some("VibeCodedOrchestrator"), "VibeCoded Orchestrator");
        assert_eq!(id, "VibeCodedOrchestrator");
        assert_eq!(src, IdentitySource::BindingPrefix);
    }

    #[test]
    fn identity_trims_binding_prefix() {
        let (id, src) = pick_codegraph_identity(Some("  MyProj  "), "My Proj");
        assert_eq!(id, "MyProj");
        assert_eq!(src, IdentitySource::BindingPrefix);
    }

    #[test]
    fn identity_falls_back_to_sanitized_name_when_no_binding() {
        // No binding prefix → sanitize the spaced display name (== analyzer's
        // canonical class prefix, fixture-locked).
        let (id, src) = pick_codegraph_identity(None, "VibeCoded Orchestrator");
        assert_eq!(id, "VibeCodedOrchestrator");
        assert_eq!(src, IdentitySource::SanitizedName);
    }

    #[test]
    fn identity_falls_back_to_sanitized_name_when_binding_empty() {
        // Empty / whitespace-only binding prefix is treated as absent.
        let (id, src) = pick_codegraph_identity(Some("   "), "Acme App");
        assert_eq!(id, "AcmeApp");
        assert_eq!(src, IdentitySource::SanitizedName);
    }

    #[test]
    fn identity_leading_digit_name_keeps_sentinel_not_raw() {
        // "123 Go" sanitizes to the Weaviate-legal "vct" sentinel (leading
        // digit) — a usable class, NOT the raw-name last resort.
        let (id, src) = pick_codegraph_identity(None, "123 Go");
        assert_eq!(id, "vct");
        assert_eq!(src, IdentitySource::SanitizedName);
    }

    #[test]
    fn identity_last_resort_raw_name_when_unsanitizable() {
        // A name with NO alphanumerics can't sanitize to anything meaningful →
        // raw fallback so the WARN names the real display string.
        let (id, src) = pick_codegraph_identity(None, "***");
        assert_eq!(id, "***");
        assert_eq!(src, IdentitySource::RawNameFallback);
    }

    // ─── T14: SSOT wiring against a real Db (binding present / absent) ───

    #[test]
    fn resolve_identity_reads_binding_prefix_from_db() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(
            &pid,
            "Spaced Name",
            "/tmp/spaced",
            ProjectHost::Base,
            "spaced",
        )
        .unwrap();
        db.set_project_codegraph_binding(
            &pid,
            "CanonicalPrefix",
            Some("codesage-large-v2"),
            Some(2048),
            None,
            None,
            true,
            &serde_json::Value::Null,
        )
        .unwrap();
        // Even though the display name is "Spaced Name", the binding prefix wins.
        assert_eq!(
            resolve_codegraph_identity(&db, &pid, "Spaced Name"),
            "CanonicalPrefix"
        );
    }

    #[test]
    fn resolve_identity_sanitizes_when_no_binding_row() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(
            &pid,
            "Spaced Name",
            "/tmp/spaced2",
            ProjectHost::Base,
            "spaced2",
        )
        .unwrap();
        // No codegraph binding → sanitized display name.
        assert_eq!(
            resolve_codegraph_identity(&db, &pid, "Spaced Name"),
            "SpacedName"
        );
    }

    // ─── T16: provenance parser (well-formed → parsed / garbled → None) ──

    #[test]
    fn provenance_parses_well_formed_line() {
        let stdout = "some log\n\
            CODEGRAPH_PROVENANCE model=codesage-large-v2 dim=2048 embed_revision=3 analyzed_commit=abc123\n\
            Files analyzed: 42\n";
        let prov = parse_codegraph_provenance(stdout).expect("should parse");
        assert_eq!(prov.model, "codesage-large-v2");
        assert_eq!(prov.dim, 2048);
        assert_eq!(prov.embed_revision, 3);
        assert_eq!(prov.analyzed_commit.as_deref(), Some("abc123"));
    }

    #[test]
    fn provenance_none_commit_becomes_option_none() {
        let stdout =
            "CODEGRAPH_PROVENANCE model=qwen3-embedding:0.6b dim=1024 embed_revision=2 analyzed_commit=none\n";
        let prov = parse_codegraph_provenance(stdout).expect("should parse");
        assert_eq!(prov.model, "qwen3-embedding:0.6b");
        assert_eq!(prov.dim, 1024);
        assert_eq!(prov.analyzed_commit, None);
    }

    #[test]
    fn provenance_last_occurrence_wins() {
        let stdout =
            "CODEGRAPH_PROVENANCE model=old dim=768 embed_revision=1 analyzed_commit=aaa\n\
            CODEGRAPH_PROVENANCE model=new dim=2048 embed_revision=3 analyzed_commit=bbb\n";
        let prov = parse_codegraph_provenance(stdout).expect("should parse");
        assert_eq!(prov.model, "new");
        assert_eq!(prov.dim, 2048);
        assert_eq!(prov.analyzed_commit.as_deref(), Some("bbb"));
    }

    #[test]
    fn provenance_missing_line_returns_none() {
        assert!(parse_codegraph_provenance("just some\nnormal output\n").is_none());
    }

    #[test]
    fn provenance_garbled_line_returns_none() {
        // Non-integer dim → the whole line is rejected (conservative).
        let stdout =
            "CODEGRAPH_PROVENANCE model=x dim=notanumber embed_revision=3 analyzed_commit=abc\n";
        assert!(parse_codegraph_provenance(stdout).is_none());
    }

    #[test]
    fn provenance_missing_token_returns_none() {
        // No `analyzed_commit` token at all → rejected.
        let stdout = "CODEGRAPH_PROVENANCE model=x dim=2048 embed_revision=3\n";
        assert!(parse_codegraph_provenance(stdout).is_none());
    }

    // ─── IDENTITY_MIGRATION summary parser (WP-2 contract) ──────────────

    #[test]
    fn identity_migration_summary_parses_all_tokens() {
        let s = parse_identity_migration_summary(
            "noise\nIDENTITY_MIGRATION moved=5 deduped=2 left=1 failures=0\ntrailing\n",
        )
        .expect("should parse");
        assert_eq!(s.moved, 5);
        assert_eq!(s.deduped, 2);
        assert_eq!(s.left, 1);
        assert_eq!(s.failures, 0);
    }

    #[test]
    fn identity_migration_summary_none_on_missing_token() {
        assert!(
            parse_identity_migration_summary("IDENTITY_MIGRATION moved=5 deduped=2 left=1\n")
                .is_none()
        );
        assert!(parse_identity_migration_summary("no summary here\n").is_none());
    }

    // v0.2.84 (D4/P1): the `--sweep` CLI emits ONE IDENTITY_MIGRATION line per
    // discovered stale identity, then a FINAL aggregate line — the parser keys
    // on the LAST occurrence (the aggregate) so the launcher reads the summed
    // counts. This pins that Rust↔Python sweep contract.
    #[test]
    fn identity_migration_summary_sweep_uses_last_aggregate_line() {
        let sweep_stdout = concat!(
            "INFO ...: identity sweep: P — 2 identities to migrate\n",
            "IDENTITY_MIGRATION moved=2 deduped=100 left=0 failures=0\n",
            "IDENTITY_MIGRATION moved=3 deduped=200 left=1 failures=0\n",
            "IDENTITY_MIGRATION moved=5 deduped=300 left=1 failures=0\n", // aggregate
        );
        let s = parse_identity_migration_summary(sweep_stdout).expect("should parse");
        // The aggregate (last line) — NOT a per-identity line.
        assert_eq!(s.moved, 5);
        assert_eq!(s.deduped, 300);
        assert_eq!(s.left, 1);
        assert_eq!(s.failures, 0);
    }

    // v0.2.84 (D4/P1): a converged sweep (no stale identities) emits a single
    // all-zero aggregate line — the launcher's `probe.moved + deduped + left
    // == 0` gate then correctly skips the real migration (leave-alone).
    #[test]
    fn identity_migration_summary_sweep_all_zero_is_converged() {
        let s = parse_identity_migration_summary(
            "IDENTITY_MIGRATION moved=0 deduped=0 left=0 failures=0\n",
        )
        .expect("should parse");
        assert_eq!(s.moved + s.deduped + s.left, 0);
    }

    // ─── T15: resume root-skip decision (act + leave-alone + fail-open) ──
    //
    // The full `resume_pending_builds` needs an AppHandle we can't cheaply
    // build in a unit test; the GATING DECISION is the reused pure helper
    // `projects_v2::update_should_skip_root_autobuild`, exercised here at the
    // exact call shape codegraph.rs uses (is_initial_create = false) so a
    // regression in how WP-3 wires it is caught.

    #[test]
    fn resume_skip_acts_on_root_folder() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().to_path_buf();
        // Root folder == resolved orchestrator root, resume path → SKIP.
        assert!(
            crate::commands::projects_v2::update_should_skip_root_autobuild(
                &root,
                Some(root.clone()),
                false,
            )
        );
    }

    #[test]
    fn resume_skip_leaves_non_root_alone() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("orchestrator");
        let project = tmp.path().join("user-project");
        std::fs::create_dir_all(&root).unwrap();
        std::fs::create_dir_all(&project).unwrap();
        // A normal user project → respawn (no skip).
        assert!(
            !crate::commands::projects_v2::update_should_skip_root_autobuild(
                &project,
                Some(root),
                false,
            )
        );
    }

    #[test]
    fn resume_skip_fails_open_when_root_unresolvable() {
        // Fresh machine / no DB row → root unresolvable → fail-open (respawn as
        // before, never panic, never guess a path).
        let tmp = tempfile::tempdir().unwrap();
        assert!(
            !crate::commands::projects_v2::update_should_skip_root_autobuild(
                tmp.path(),
                None,
                false,
            )
        );
    }

    // ─── provenance persist: commit/timestamp only; the record is Python's ──

    #[test]
    fn persist_provenance_advances_commit_and_keeps_record_and_config() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Proj", "/tmp/pp", ProjectHost::Base, "pp")
            .unwrap();
        // The analyzer stamped the record + a fill in progress before exiting.
        db.set_project_codegraph_binding(
            &pid,
            "Proj",
            Some("codesage-large-v2"),
            Some(2048),
            None,
            Some(1_600_000_000_000),
            true,
            &serde_json::json!({"code_model_fill": {"target": "qwen3-embedding:0.6b"}, "keep": "me"}),
        )
        .unwrap();
        // This run embedded the TARGET (still filling) — it must not become the record.
        let prov = CodegraphProvenance {
            model: "qwen3-embedding:0.6b".to_string(),
            dim: 1024,
            embed_revision: 3,
            analyzed_commit: Some("deadbeef".to_string()),
            filling: true,
        };
        persist_codegraph_provenance(&db, &pid, "Proj", &prov, 1_700_000_000_000, true);
        let b = db.get_project_codegraph_binding(&pid).unwrap().unwrap();
        assert_eq!(b.embedding_model.as_deref(), Some("codesage-large-v2"));
        assert_eq!(b.embedding_dim, Some(2048));
        assert_eq!(b.last_analyzed_commit.as_deref(), Some("deadbeef"));
        assert_eq!(b.last_analyzed_at, Some(1_700_000_000_000));
        assert_eq!(b.config["keep"], serde_json::json!("me"));
        assert_eq!(
            b.config["code_model_fill"]["target"],
            serde_json::json!("qwen3-embedding:0.6b")
        );
        assert_eq!(b.collection_prefix, "Proj");
    }

    /// Re-review LOW-10: a never-built SEED (last_analyzed_at NULL, the
    /// hardcoded codesage/2048) takes this build's provenance as its first
    /// record instead of being stamped "analyzed" with the seed's model.
    #[test]
    fn persist_provenance_turns_a_seed_into_the_builds_record() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Seed", "/tmp/ps", ProjectHost::Base, "ps")
            .unwrap();
        db.set_project_codegraph_binding(
            &pid,
            "Seed",
            Some("codesage-large-v2"),
            Some(2048),
            None,
            None,
            true,
            &serde_json::Value::Null,
        )
        .unwrap();
        let prov = CodegraphProvenance {
            model: "qwen3-embedding:0.6b".to_string(),
            dim: 1024,
            embed_revision: 1,
            analyzed_commit: Some("c0ffee".to_string()),
            filling: false,
        };
        persist_codegraph_provenance(&db, &pid, "Seed", &prov, 1_700_000_000_000, true);
        let b = db.get_project_codegraph_binding(&pid).unwrap().unwrap();
        assert_eq!(b.embedding_model.as_deref(), Some("qwen3-embedding:0.6b"));
        assert_eq!(b.embedding_dim, Some(1024));
        assert_eq!(b.last_analyzed_at, Some(1_700_000_000_000));
    }

    /// Review F3 (W6-B2 final round): a seed is NEVER handed a half-filled
    /// target — not from a fill run, not from a recorded fill toward that
    /// model, not from a PARTIAL build. It gets no model (the placeholder
    /// never becomes a record either). Red before: all three promoted
    /// `prov.model`.
    #[test]
    fn persist_provenance_never_promotes_a_half_filled_target_onto_a_seed() {
        let cases: [(bool, bool, serde_json::Value); 3] = [
            (true, true, serde_json::Value::Null), // a fill run
            (
                true,
                false,
                serde_json::json!({"code_model_fill": {"target": "qwen3-embedding:0.6b"}}),
            ),
            (false, false, serde_json::Value::Null), // PARTIAL build
        ];
        for (i, (complete, filling, config)) in cases.into_iter().enumerate() {
            let db = Db::open_in_memory().unwrap();
            let pid = uuid::Uuid::new_v4().to_string();
            db.insert_project(&pid, "Seed", "/tmp/pf", ProjectHost::Base, "pf")
                .unwrap();
            db.set_project_codegraph_binding(
                &pid,
                "Seed",
                Some("codesage-large-v2"),
                Some(2048),
                None,
                None,
                true,
                &config,
            )
            .unwrap();
            let prov = CodegraphProvenance {
                model: "qwen3-embedding:0.6b".to_string(),
                dim: 1024,
                embed_revision: 1,
                analyzed_commit: None,
                filling,
            };
            persist_codegraph_provenance(&db, &pid, "Seed", &prov, 1_700_000_000_000, complete);
            let b = db.get_project_codegraph_binding(&pid).unwrap().unwrap();
            assert_eq!(b.embedding_model, None, "case {i}");
            assert_eq!(b.embedding_dim, None, "case {i}");
            assert_eq!(b.last_analyzed_at, Some(1_700_000_000_000), "case {i}");
        }
    }

    #[test]
    fn provenance_parser_reads_the_optional_filling_token() {
        let p = parse_codegraph_provenance(
            "CODEGRAPH_PROVENANCE model=m dim=8 embed_revision=1 analyzed_commit=none filling=1\n",
        )
        .unwrap();
        assert!(p.filling);
        let q = parse_codegraph_provenance(
            "CODEGRAPH_PROVENANCE model=m dim=8 embed_revision=1 analyzed_commit=none\n",
        )
        .unwrap();
        assert!(!q.filling);
    }
}

#[cfg(test)]
mod v02107_post_bundle_pass_tests {
    use super::*;

    const HEAD: &str = "1111111111111111111111111111111111111111";
    const OLD: &str = "0000000000000000000000000000000000000000";

    fn git(head: Option<&str>, ancestor: Option<bool>) -> GitFacts {
        GitFacts {
            head: head.map(str::to_string),
            recorded_is_ancestor: ancestor,
            git_unavailable: false,
        }
    }

    fn decide(
        walk: BundleCodegraphWalk,
        last: LastBuild,
        recorded: Option<&str>,
        g: GitFacts,
    ) -> CodegraphPass {
        decide_post_bundle_codegraph_pass(false, &walk, Some("rung r"), &last, recorded, &g)
    }

    /// A-016 leave-alone: HEAD equals the recorded commit, nothing owed → no pass.
    #[test]
    fn head_equal_to_the_recorded_commit_runs_nothing() {
        let p = decide(
            BundleCodegraphWalk::NotOwed,
            LastBuild::Completed,
            Some(HEAD),
            git(Some(HEAD), None),
        );
        assert!(
            matches!(&p, CodegraphPass::Nothing { reason } if reason.contains("unchanged")),
            "{p:?}"
        );
    }

    /// A-016 act: HEAD moved, recorded commit is an ancestor → incremental since it.
    #[test]
    fn head_moved_runs_an_incremental_pass_since_the_recorded_commit() {
        let p = decide(
            BundleCodegraphWalk::NotOwed,
            LastBuild::Completed,
            Some(OLD),
            git(Some(HEAD), Some(true)),
        );
        assert!(
            matches!(
                &p,
                CodegraphPass::Run { mode: BuildMode::Incremental { since_commit }, .. }
                    if since_commit == OLD
            ),
            "{p:?}"
        );
    }

    /// Owed forced walk handed to the launcher → ONE full pass with --force-rewalk,
    /// even when HEAD did not move.
    #[test]
    fn an_owed_walk_runs_one_forced_full_pass() {
        let p = decide(
            BundleCodegraphWalk::Forced,
            LastBuild::Completed,
            Some(HEAD),
            git(Some(HEAD), None),
        );
        match &p {
            CodegraphPass::Run {
                mode:
                    BuildMode::Full {
                        prune_stale: true,
                        force_rewalk: true,
                    },
                reason,
            } => {
                assert!(reason.contains("rung r"), "{reason}")
            }
            other => panic!("expected a forced full pass, got {other:?}"),
        }
    }

    /// CGWRITE-03: a detached driver the bundle step started is the one walk.
    #[test]
    fn a_background_driver_means_no_launcher_pass() {
        for last in [
            LastBuild::Completed,
            LastBuild::Absent,
            LastBuild::Failed {
                status: "failed".into(),
            },
        ] {
            let p = decide(
                BundleCodegraphWalk::Background,
                last,
                Some(OLD),
                git(Some(HEAD), Some(true)),
            );
            assert!(matches!(p, CodegraphPass::Nothing { .. }), "{p:?}");
        }
    }

    #[test]
    fn a_live_build_is_never_doubled() {
        let p = decide(
            BundleCodegraphWalk::Forced,
            LastBuild::InFlight {
                status: "running".into(),
            },
            Some(OLD),
            git(Some(HEAD), Some(true)),
        );
        assert!(matches!(p, CodegraphPass::Nothing { .. }), "{p:?}");
    }

    #[test]
    fn missing_baselines_run_one_full_pass() {
        for (last, recorded, g) in [
            (LastBuild::Absent, Some(HEAD), git(Some(HEAD), None)),
            (
                LastBuild::Failed {
                    status: "failed".into(),
                },
                Some(HEAD),
                git(Some(HEAD), None),
            ),
            (LastBuild::Completed, None, git(Some(HEAD), None)),
            (
                LastBuild::Completed,
                Some(OLD),
                git(Some(HEAD), Some(false)),
            ),
            (LastBuild::Completed, Some(OLD), git(Some(HEAD), None)),
        ] {
            let p = decide(BundleCodegraphWalk::NotOwed, last.clone(), recorded, g);
            assert!(
                matches!(
                    p,
                    CodegraphPass::Run {
                        mode: BuildMode::Full {
                            prune_stale: true,
                            force_rewalk: false
                        },
                        ..
                    }
                ),
                "{last:?} {recorded:?} → {p:?}"
            );
        }
    }

    #[test]
    fn no_git_head_runs_nothing_once_a_build_completed() {
        let p = decide(
            BundleCodegraphWalk::NotOwed,
            LastBuild::Completed,
            Some(HEAD),
            git(None, None),
        );
        assert!(matches!(p, CodegraphPass::Nothing { .. }), "{p:?}");
    }

    /// U-4: git that could not be RUN is not "no HEAD" — one full pass with
    /// prune (the pre-v0.2.107 pass), with a reason that names git, not the
    /// folder. Leave-alone: a rev-parse that ran and found no HEAD still
    /// queues nothing.
    #[test]
    fn git_that_cannot_run_queues_a_full_pass_not_nothing() {
        let unavailable = GitFacts {
            git_unavailable: true,
            ..GitFacts::default()
        };
        let p = decide(
            BundleCodegraphWalk::NotOwed,
            LastBuild::Completed,
            Some(HEAD),
            unavailable,
        );
        assert!(
            matches!(
                &p,
                CodegraphPass::Run { mode: BuildMode::Full { prune_stale: true, force_rewalk: false }, reason }
                    if reason.contains("git could not be run")
            ),
            "{p:?}"
        );
        let p = decide(
            BundleCodegraphWalk::NotOwed,
            LastBuild::Completed,
            Some(HEAD),
            git(None, None),
        );
        assert!(
            matches!(&p, CodegraphPass::Nothing { reason } if reason.contains("no git HEAD")),
            "{p:?}"
        );
    }

    /// U-4, the I/O half: a folder where git runs but there is no repository
    /// reads as "ran, no HEAD", not as "git unavailable".
    #[tokio::test]
    async fn probe_tells_no_repository_from_no_git() {
        if std::process::Command::new("git")
            .arg("--version")
            .output()
            .is_err()
        {
            return; // no git on this machine: nothing to tell apart
        }
        let td = tempfile::tempdir().expect("tempdir");
        // (head is not asserted: a TMPDIR inside some repository has one)
        let facts = probe_git_facts(td.path(), Some(OLD)).await;
        assert!(!facts.git_unavailable, "{facts:?}");
    }

    #[test]
    fn a_first_create_always_builds_without_prune() {
        let p = decide_post_bundle_codegraph_pass(
            true,
            &BundleCodegraphWalk::NotOwed,
            None,
            &LastBuild::Absent,
            None,
            &GitFacts::default(),
        );
        assert!(matches!(
            p,
            CodegraphPass::Run {
                mode: BuildMode::Full {
                    prune_stale: false,
                    force_rewalk: false
                },
                ..
            }
        ));
    }

    /// Prune semantics under --incremental: the incremental shape never carries
    /// --prune-stale (a visit-based prune would judge every unchanged file the
    /// pass skipped); deletions in the range are removed by --since-commit.
    #[test]
    fn incremental_args_never_carry_a_visit_based_prune() {
        let a = build_mode_args(&BuildMode::Incremental {
            since_commit: OLD.into(),
        });
        assert_eq!(a, vec!["--incremental", "--since-commit", OLD]);
        assert!(!a
            .iter()
            .any(|x| x == "--prune-stale" || x == "--force-rewalk"));
        assert_eq!(
            build_mode_args(&BuildMode::Full {
                prune_stale: true,
                force_rewalk: true
            }),
            vec!["--prune-stale", "--force-rewalk"]
        );
        assert!(build_mode_args(&BuildMode::Full {
            prune_stale: false,
            force_rewalk: false
        })
        .is_empty());
    }

    fn row(status: &str, pid: Option<i64>, beat_age_secs: Option<i64>) -> CodeGraphBuildRow {
        let now = 1_700_000_000_000i64;
        CodeGraphBuildRow {
            project_id: "p".into(),
            status: status.into(),
            started_at: Some(now - 10_000_000),
            finished_at: None,
            duration_ms: None,
            files_analyzed: 0,
            languages: None,
            joern_used: false,
            error_message: None,
            log_tail: None,
            pid,
            heartbeat_at: beat_age_secs.map(|s| now - s * 1000),
        }
    }

    #[test]
    fn build_rows_classify_for_the_decision() {
        let now = 1_700_000_000_000i64;
        assert_eq!(classify_last_build(None, now, 600), LastBuild::Absent);
        assert_eq!(
            classify_last_build(Some(&row("success", None, None)), now, 600),
            LastBuild::Completed
        );
        assert_eq!(
            classify_last_build(Some(&row("partial", None, None)), now, 600),
            LastBuild::Completed
        );
        assert_eq!(
            classify_last_build(Some(&row("skipped", None, None)), now, 600),
            LastBuild::Absent
        );
        assert!(matches!(
            classify_last_build(Some(&row("failed", None, None)), now, 600),
            LastBuild::Failed { .. }
        ));
        assert!(matches!(
            classify_last_build(Some(&row("running", None, Some(5))), now, 600),
            LastBuild::InFlight { .. }
        ));
        assert!(matches!(
            classify_last_build(Some(&row("running", None, Some(6000))), now, 600),
            LastBuild::Failed { .. }
        ));
        assert!(matches!(
            classify_last_build(Some(&row("running", Some(42), None)), now, 600),
            LastBuild::InFlight { .. }
        ));
        assert!(matches!(
            classify_last_build(Some(&row("pending", None, None)), now, 600),
            LastBuild::InFlight { .. }
        ));
    }

    // ─── U-1: the decided shape survives a launcher restart ────────────

    /// The stored form round-trips every shape the decision can produce, and
    /// an absent / unreadable value decodes to "no stored shape".
    #[test]
    fn pending_mode_round_trips_every_decided_shape() {
        for mode in [
            BuildMode::Full {
                prune_stale: true,
                force_rewalk: true,
            },
            BuildMode::Full {
                prune_stale: true,
                force_rewalk: false,
            },
            BuildMode::Full {
                prune_stale: false,
                force_rewalk: false,
            },
            BuildMode::Incremental {
                since_commit: OLD.into(),
            },
        ] {
            let stored = encode_pending_mode(&mode);
            assert_eq!(
                decode_pending_mode(Some(stored.as_str())),
                Some(mode),
                "{stored}"
            );
        }
        assert_eq!(
            encode_pending_mode(&BuildMode::Full {
                prune_stale: true,
                force_rewalk: true
            }),
            r#"{"kind":"full","prune_stale":true,"force_rewalk":true}"#
        );
        assert_eq!(decode_pending_mode(None), None);
        assert_eq!(
            decode_pending_mode(Some("{\"kind\":\"from-the-future\"}")),
            None
        );
    }

    /// N-1: the Retry after the boot cap runs an owed forced walk as a forced
    /// walk; every other stored shape (or none) gives the plain re-analyse,
    /// with the caller's prune either way.
    #[test]
    fn retry_after_the_boot_cap_keeps_an_owed_forced_walk() {
        let forced = BuildMode::Full {
            prune_stale: true,
            force_rewalk: true,
        };
        assert_eq!(
            retry_build_mode(true, Some(&forced)),
            BuildMode::Full {
                prune_stale: true,
                force_rewalk: true
            }
        );
        assert_eq!(
            retry_build_mode(false, Some(&forced)),
            BuildMode::Full {
                prune_stale: false,
                force_rewalk: true
            }
        );
        for other in [
            None,
            Some(BuildMode::Full {
                prune_stale: true,
                force_rewalk: false,
            }),
            Some(BuildMode::Incremental {
                since_commit: OLD.into(),
            }),
        ] {
            assert_eq!(
                retry_build_mode(true, other.as_ref()),
                BuildMode::Full {
                    prune_stale: true,
                    force_rewalk: false
                },
                "{other:?}"
            );
        }
    }

    /// U-1 act: a pending FORCED walk, launcher restarted → the resumed run's
    /// argv carries --force-rewalk (and the decided prune), so the analyzer
    /// writes its generation stamp. Git is not consulted for a full pass.
    #[test]
    fn a_resumed_forced_walk_keeps_force_rewalk() {
        let decided = decide(
            BundleCodegraphWalk::Forced,
            LastBuild::Completed,
            Some(HEAD),
            git(Some(HEAD), None),
        );
        let CodegraphPass::Run { mode, .. } = decided else {
            panic!("expected a pass")
        };
        let stored = decode_pending_mode(Some(encode_pending_mode(&mode).as_str()));
        for g in [GitFacts::default(), git(Some(HEAD), Some(false))] {
            let resumed = resumed_build_mode(stored.clone(), &g);
            assert_eq!(
                build_mode_args(&resumed),
                vec!["--prune-stale", "--force-rewalk"]
            );
        }
    }

    /// Leave-alone: a row with no stored shape (first build, user re-analyse,
    /// a pre-052 row) resumes exactly as before — plain full, no prune, no force.
    #[test]
    fn a_resumed_row_without_a_shape_runs_the_old_plain_pass() {
        let resumed = resumed_build_mode(None, &git(Some(HEAD), Some(true)));
        assert_eq!(
            resumed,
            BuildMode::Full {
                prune_stale: false,
                force_rewalk: false
            }
        );
        assert!(build_mode_args(&resumed).is_empty());
    }

    /// U-1 incremental rule: the stored since-commit is kept while it is HEAD
    /// or an ancestor of HEAD; once it cannot be trusted (rewritten history,
    /// git could not tell, no HEAD) the resume is one full pass with prune —
    /// what the decision itself picks for a non-ancestor recorded commit.
    #[test]
    fn a_resumed_incremental_pass_keeps_its_since_commit_only_while_it_is_trusted() {
        let stored = Some(BuildMode::Incremental {
            since_commit: OLD.into(),
        });
        let incremental = BuildMode::Incremental {
            since_commit: OLD.into(),
        };
        assert_eq!(
            resumed_build_mode(stored.clone(), &git(Some(HEAD), Some(true))),
            incremental
        );
        assert_eq!(
            resumed_build_mode(stored.clone(), &git(Some(OLD), None)),
            incremental
        );
        for g in [
            git(Some(HEAD), Some(false)),
            git(Some(HEAD), None),
            git(None, None),
            GitFacts::default(),
        ] {
            assert_eq!(
                resumed_build_mode(stored.clone(), &g),
                BuildMode::Full {
                    prune_stale: true,
                    force_rewalk: false
                },
                "{g:?}"
            );
        }
    }

    #[test]
    fn every_decision_has_a_user_notice() {
        let n = codegraph_pass_notice(&CodegraphPass::Nothing {
            reason: "HEAD x is unchanged".into(),
        });
        assert!(
            n.contains("nothing queued") && n.contains("unchanged"),
            "{n}"
        );
        let n = codegraph_pass_notice(&CodegraphPass::Run {
            mode: BuildMode::Incremental {
                since_commit: OLD.into(),
            },
            reason: "HEAD moved".into(),
        });
        assert!(n.contains("incremental pass queued"), "{n}");
    }
}

#[cfg(test)]
mod build_progress_event_tests {
    use super::*;
    use vct_launcher_core::analyzer_progress::{
        parse_line, AnalyzerLine, WalkProgress, PHASE_CROSS_REFERENCES,
    };

    fn feed(line: &str, walk: &mut WalkProgress) {
        match parse_line(line) {
            AnalyzerLine::Progress(p) => walk.apply(&p),
            other => panic!("{other:?}"),
        }
    }

    /// The `running` event of a reporting build carries the analyzer's real
    /// counters, its live phase and its own words — what the field doc of
    /// `CodeGraphBuildView::current_phase` promises.
    #[test]
    fn a_walk_event_carries_real_counters_the_phase_and_the_detail() {
        let mut walk = WalkProgress::default();
        feed(
            r#"{"progress": 0.3, "message": "Analyzing a/b.py", "file": "a/b.py", "lang": "python", "seen": 1120, "total": 3310}"#,
            &mut walk,
        );
        let v = walk_event_payload("p-1", &walk);
        assert_eq!(v.project_id, "p-1");
        assert_eq!(v.status, build_status::RUNNING);
        assert_eq!(v.files_analyzed, 1120);
        assert_eq!(v.files_total, Some(3310));
        assert_eq!(v.current_phase.as_deref(), Some("python"));
        assert_eq!(v.current_detail.as_deref(), Some("Analyzing a/b.py"));

        feed(
            r#"{"progress": 1.0, "message": "Linking cross-references", "file": "", "lang": "", "phase": "cross-references"}"#,
            &mut walk,
        );
        let v = walk_event_payload("p-1", &walk);
        assert_eq!(v.current_phase.as_deref(), Some(PHASE_CROSS_REFERENCES));
        assert_eq!((v.files_analyzed, v.files_total), (3310, Some(3310)));
    }

    /// A stored row of a running detached walk gains the walk's live fields
    /// and nothing else; the stored timestamps and status stay.
    #[test]
    fn a_stored_view_gains_only_the_live_fields_of_a_walk() {
        let row = CodeGraphBuildRow {
            project_id: "p".into(),
            status: build_status::RUNNING.into(),
            started_at: Some(1_000),
            finished_at: None,
            duration_ms: None,
            files_analyzed: 7,
            languages: None,
            joern_used: false,
            error_message: None,
            log_tail: None,
            pid: Some(42),
            heartbeat_at: None,
        };
        let walk = WalkProgress::from_counters(1120, 3310, Some("Analyzing a.py"));
        let v = with_walk(CodeGraphBuildView::from_row(row.clone()), &walk);
        assert_eq!((v.files_analyzed, v.files_total), (1120, Some(3310)));
        assert_eq!(v.current_detail.as_deref(), Some("Analyzing a.py"));
        assert_eq!(v.status, build_status::RUNNING);
        assert!(v.started_at_iso.is_some());
        // A walk with no counter yet leaves the stored count as it is.
        let v = with_walk(CodeGraphBuildView::from_row(row), &WalkProgress::default());
        assert_eq!((v.files_analyzed, v.files_total), (7, None));
    }

    /// An analyzer that predates the counters: no total is invented.
    #[test]
    fn a_walk_event_without_counters_has_no_total() {
        let mut walk = WalkProgress::default();
        feed(
            r#"{"progress": 0.5, "message": "Analyzing x.go", "file": "x.go", "lang": "go"}"#,
            &mut walk,
        );
        let v = walk_event_payload("p", &walk);
        assert_eq!((v.files_analyzed, v.files_total), (0, None));
        assert_eq!(v.current_phase.as_deref(), Some("go"));
    }

    /// The build asks the analyzer for progress and reads it while it runs.
    #[test]
    fn the_build_task_passes_the_json_progress_flag_and_streams() {
        let src = include_str!("codegraph.rs");
        let body = &src[src.find("async fn run_build_task_reporting(").unwrap()
            ..src.find("fn upsert_quiet(").unwrap()];
        assert!(body
            .contains("args.push(crate::commands::codegraph_build_progress::JSON_PROGRESS_FLAG"));
        assert!(body.contains("build_progress::run_streaming(cmd"));
        assert!(!body.contains("cmd.output()"));
        assert_eq!(
            crate::commands::codegraph_build_progress::JSON_PROGRESS_FLAG,
            "--json-progress"
        );
    }
}
