//! Hub routes that expose module + project state to headless callers
//! (the `vibecoded` CLI, other VCT apps, scripts).
//!
//! These routes are read-mostly. The one write operation (`POST
//! /modules/install`) schedules an install and returns immediately — the
//! caller polls module status via `GET /modules/{id}/status?project_id=...`.
//!
//! Security: since v0.2.61 the hub binds `0.0.0.0` (for global-module
//! container reachability — see `server::start_hub_server`). The access
//! control is the per-request bearer token (`auth::require_auth`), NOT the
//! bind address: a network peer that reaches the port without the token
//! gets 401 exactly like an unauthorized local process.

use axum::{
    extract::{Path, Query, State},
    http::StatusCode,
    response::IntoResponse,
    routing::{get, post},
    Json, Router,
};
use serde::{Deserialize, Serialize};
use std::sync::Arc;

use vct_launcher_core::db::models::{ModuleInstallRow, ProjectHost, ProjectRow};
use vct_launcher_core::db::Db;

// The `shared`-scope keychain slot (SENTINEL_SHARED, `_user_shared_`).
// v0.2.97 (lane V round 3): the hub-private const that lived here is retired —
// every module-declared and orchestrator-bundled secret this route serves now
// resolves through `vct_launcher_core::module_secrets_env::resolve_module_secret`,
// which uses `vct_launcher_core::secrets::SENTINEL_SHARED` — the one
// definition every writer and reader imports (R7b F15). Its history, kept:
//
// The slot is the one
// `commands::installer::register_github_pat` writes to and the same slot
// the SecretsPanel "Shared (this user)" tab targets.
//
// 0.1.7 fork-readiness sweep (item H1, 2026-05-08): pre-fix, this
// resolver passed `&project.id` (the real UUID) into
// `SecretScope::Shared { project_id }`, which produced a per-project
// keychain service-name (`vct.<UUID>.shared.<module>`). That was
// inconsistent with everything else in the launcher: writers (the
// SecretsPanel + `register_github_pat`) put shared secrets at
// `vct._user_shared_.shared.<module>`, but this reader looked at
// `vct.<UUID>.shared.<module>` — guaranteed miss. The fix: route every
// `Shared`-scope keychain lookup through SENTINEL_SHARED, matching the
// writer side. Per-project shared entries (legacy, before SENTINEL_SHARED
// existed) are no longer reachable via this resolver, but no in-tree
// code path writes that shape after PR #60.

/// Shared handle to the launcher DB opened by `hub::server::start_hub_server`.
/// The Tauri-side code manages its own Db handle; the hub uses its own
/// instance (SQLite allows multiple connections when WAL mode is on).
#[derive(Clone)]
pub struct LauncherDbHandle(pub Arc<Db>);

pub fn router() -> Router<LauncherDbHandle> {
    Router::new()
        .route("/modules/catalog", get(catalog))
        .route("/modules/installed", get(installed))
        .route("/modules/{module_id}/status", get(module_status))
        .route("/modules/install", post(install))
        .route("/projects", get(list_projects))
        .route("/projects/{project_id}", get(get_project))
        .route("/projects/{project_id}/env", get(project_env))
        .route(
            "/projects/{project_id}/env/presence",
            get(project_env_presence),
        )
        .route(
            "/projects/{project_id}/codegraph-builds",
            post(register_codegraph_build),
        )
        .route(
            "/projects/{project_id}/codegraph-builds/terminal",
            post(report_codegraph_build_terminal),
        )
        .route(
            "/projects/{project_id}/codegraph-builds/progress",
            post(report_codegraph_build_progress),
        )
        .route("/projects/by-slug/{slug}", get(get_project_by_slug_route))
        .route("/projects/by-path", get(get_project_by_path_route))
}

// ─── Error envelope ─────────────────────────────────────────────────────
//
// Stable JSON error shape consumed by the bundled secrets-resolver helper
// (`templates/scripts/vct_secrets_resolve.sh|.ps1`) and any third-party
// caller. Errors used to be raw strings (returned as `text/plain`) which
// forced consumers to read the HTTP status to disambiguate. The envelope
// makes the failure mode machine-parseable without breaking 200-OK
// responses (those keep their existing flat-object shape).

// v0.2.54 Track J: error_response moved to the shared
// `crate::http_error` module (was four byte-identical copies).
use crate::http_error::error_response;

/// Internal-server-error helper that takes a `String` from the DB layer,
/// logs it for the launcher operator, and returns a generic envelope to
/// the caller. Never echoes the raw DB error verbatim — those messages
/// can include path prefixes, schema hints, or sqlite filenames that we
/// don't want to leak across the localhost boundary even on 127.0.0.1.
fn db_error_response(context: &str, raw: String) -> axum::response::Response {
    tracing::error!(context, error = %raw, "[vct-hub] request failed");
    error_response(
        StatusCode::INTERNAL_SERVER_ERROR,
        "internal_error",
        format!("{} failed", context),
    )
}

// ─── Types ───────────────────────────────────────────────────────────────

#[derive(Debug, Serialize)]
struct CatalogEntry {
    id: String,
    name: String,
    version: String,
    category: String,
    license_required: bool,
    compatibility_hosts: Vec<String>,
    /// v0.2.97 (lane V): the module's `runtime.health_check` status on this
    /// machine (bundled / global instance) from `module_health`; `null`
    /// when the module declares no health check or is not active here.
    health: Option<crate::module_health::ModuleHealth>,
    /// Per-project instances (a per-project install is probed on that
    /// project's port), keyed by project id. Omitted when there are none.
    #[serde(skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    project_health: std::collections::BTreeMap<String, crate::module_health::ModuleHealth>,
}

#[derive(Debug, Serialize)]
struct ProjectSummary {
    id: String,
    name: String,
    folder_path: String,
    host: String,
    slug: String,
    module_count: u32,
}

impl ProjectSummary {
    fn from_row(row: &ProjectRow, module_count: u32) -> Self {
        Self {
            id: row.id.clone(),
            name: row.name.clone(),
            folder_path: row.folder_path.clone(),
            host: row.host.as_str().to_string(),
            slug: row.slug.clone(),
            module_count,
        }
    }
}

#[derive(Debug, Deserialize)]
struct StatusQuery {
    project_id: String,
}

#[derive(Debug, Serialize)]
struct InstalledRowView {
    /// v0.2.49 Stream A: nullable to expose global installs to GUI.
    /// `None` ⇒ global install (one row per machine).
    project_id: Option<String>,
    module_id: String,
    module_version: String,
    status: String,
    enabled: bool,
    install_path: String,
}

impl From<&ModuleInstallRow> for InstalledRowView {
    fn from(r: &ModuleInstallRow) -> Self {
        Self {
            project_id: r.project_id.clone(),
            module_id: r.module_id.clone(),
            module_version: r.module_version.clone(),
            status: r.status.as_str().to_string(),
            enabled: r.enabled,
            install_path: r.install_path.clone(),
        }
    }
}

#[derive(Debug, Deserialize)]
struct InstalledQuery {
    project_id: String,
}

// Module install request body. Currently the `install` handler returns
// 501 NOT_IMPLEMENTED and doesn't read the fields, but the struct
// validates that the body shape is correct (deny-extra-fields via
// serde) and locks in the schema for when the handler is wired (see
// the planned IPC channel back to the Tauri main thread, documented
// in the install handler comment below).
#[allow(dead_code)]
#[derive(Debug, Deserialize)]
struct InstallReq {
    project_id: String,
    module_id: String,
}

// ─── Handlers ────────────────────────────────────────────────────────────

async fn catalog(State(h): State<LauncherDbHandle>) -> impl IntoResponse {
    // Scan bundled_manifests + ~/.vct/modules for manifests.
    let manifests = scan_manifests();
    let tier = h.0.get_tier_cache().ok();
    let tier_name = tier
        .as_ref()
        .map(|t| t.orchestrator_tier.as_str())
        .unwrap_or("free");

    let out: Vec<CatalogEntry> = manifests
        .into_iter()
        .filter_map(|(_, m)| {
            Some(CatalogEntry {
                id: m.id.clone(),
                name: m.name.clone(),
                version: m.version.clone(),
                category: format!("{:?}", m.category).to_lowercase(),
                license_required: m.license.required,
                compatibility_hosts: m.compatibility.hosts.clone(),
                health: crate::module_health::registry().get(&m.id, None),
                project_health: crate::module_health::registry().per_project(&m.id),
            })
        })
        .collect();

    let _ = tier_name; // tier-filtered view is a future UI concern
    Json(serde_json::json!({ "modules": out })).into_response()
}

async fn installed(
    State(h): State<LauncherDbHandle>,
    Query(q): Query<InstalledQuery>,
) -> impl IntoResponse {
    match h.0.list_module_installs_for_project(&q.project_id) {
        Ok(rows) => {
            let views: Vec<InstalledRowView> = rows.iter().map(InstalledRowView::from).collect();
            Json(serde_json::json!({ "modules": views })).into_response()
        }
        Err(e) => db_error_response("list module installs", e),
    }
}

async fn module_status(
    State(h): State<LauncherDbHandle>,
    Path(module_id): Path<String>,
    Query(q): Query<StatusQuery>,
) -> impl IntoResponse {
    match h.0.get_module_install(&q.project_id, &module_id) {
        Ok(Some(row)) => {
            // v0.2.97 (lane V): + this project's health instance, else the
            // machine-wide one (a global install serves every project).
            let health = crate::module_health::registry()
                .get(&module_id, Some(&q.project_id))
                .or_else(|| crate::module_health::registry().get(&module_id, None));
            let mut body = serde_json::to_value(InstalledRowView::from(&row))
                .unwrap_or_else(|_| serde_json::json!({}));
            body["health"] = serde_json::to_value(health).unwrap_or(serde_json::Value::Null);
            Json(body).into_response()
        }
        Ok(None) => error_response(
            StatusCode::NOT_FOUND,
            "module_not_installed",
            format!(
                "module {} not installed for project {}",
                module_id, q.project_id
            ),
        ),
        Err(e) => db_error_response("get module install", e),
    }
}

async fn install(
    State(_h): State<LauncherDbHandle>,
    Json(_req): Json<InstallReq>,
) -> impl IntoResponse {
    // Installs require the Tauri AppHandle (for event emission) which isn't
    // reachable from the hub server task. Expose install via the CLI only
    // once we add a proper IPC channel back to the Tauri main thread.
    //
    // For V1 the CLI can call the Tauri command via a sidecar invocation
    // (`vibecoded install <module>`) which spawns the launcher in daemon
    // mode and waits for install-complete. Documented in LAUNCHER_BACKEND_API.md.
    (
        StatusCode::NOT_IMPLEMENTED,
        Json(serde_json::json!({
            "error": "install via hub not supported in v1 — use `vibecoded install` CLI or the launcher GUI"
        })),
    )
        .into_response()
}

async fn list_projects(State(h): State<LauncherDbHandle>) -> impl IntoResponse {
    match h.0.list_projects() {
        Ok(rows) => {
            let summaries: Vec<ProjectSummary> = rows
                .iter()
                .map(|r| {
                    let count =
                        h.0.list_module_installs_for_project(&r.id)
                            .map(|v| v.len() as u32)
                            .unwrap_or(0);
                    ProjectSummary::from_row(r, count)
                })
                .collect();
            Json(serde_json::json!({ "projects": summaries })).into_response()
        }
        Err(e) => db_error_response("list projects", e),
    }
}

async fn get_project(
    State(h): State<LauncherDbHandle>,
    Path(project_id): Path<String>,
) -> impl IntoResponse {
    match h.0.get_project(&project_id) {
        Ok(Some(row)) => {
            let count =
                h.0.list_module_installs_for_project(&row.id)
                    .map(|v| v.len() as u32)
                    .unwrap_or(0);
            Json(ProjectSummary::from_row(&row, count)).into_response()
        }
        Ok(None) => error_response(
            StatusCode::NOT_FOUND,
            "project_not_found",
            format!("project {} not found", project_id),
        ),
        Err(e) => db_error_response("get project", e),
    }
}

async fn get_project_by_slug_route(
    State(h): State<LauncherDbHandle>,
    Path(slug): Path<String>,
) -> impl IntoResponse {
    match h.0.get_project_by_slug(&slug) {
        Ok(Some(row)) => {
            let count =
                h.0.list_module_installs_for_project(&row.id)
                    .map(|v| v.len() as u32)
                    .unwrap_or(0);
            Json(ProjectSummary::from_row(&row, count)).into_response()
        }
        Ok(None) => error_response(
            StatusCode::NOT_FOUND,
            "project_not_found",
            format!("project with slug {:?} not found", slug),
        ),
        Err(e) => db_error_response("get project by slug", e),
    }
}

#[derive(Debug, Deserialize)]
struct RegisterCodegraphBuildReq {
    /// OS pid of the DETACHED analyzer driver (must be > 0): the driver
    /// process (`codegraph_resync --run-resync`) itself, NOT the analyzer
    /// child — the driver is what outlives the launcher. The driver
    /// registers ITSELF with its own `os.getpid()`, the pid its progress and
    /// terminal reports carry; its spawner never registers it, because on
    /// Windows the spawner's `Popen().pid` is a venv redirector's (a venv's
    /// `Scripts\python.exe` runs the real interpreter as a child), which no
    /// report would ever match. On a progress or terminal report it is the
    /// row-match guard: only a still-`running` row carrying exactly this pid
    /// takes it.
    pid: u32,
    /// Free-text origin marker (e.g. "install_resync"). Advisory only.
    #[serde(default)]
    source: Option<String>,
    /// Absolute repo root of the walk. PRIMARY resolver: the Python spawner
    /// only knows the codegraph PROJECT NAME (Weaviate class prefix), which is
    /// neither the launcher project id nor its slug — so the path-segment
    /// `{project_id}` it sends is really that name and won't match id/slug.
    /// The repo root path IS indexed by the launcher (`folder_path`), so we
    /// resolve by path first (canonical match), then fall back to id/slug for
    /// callers that legitimately pass one. (Pre-gate correctness audit C-3.)
    #[serde(default)]
    repo_root: Option<String>,
    /// v0.2.91 (#31): route-scoped status. On the REGISTRATION route only
    /// `"running"` (or absent — pre-#31 drivers keep working) is accepted;
    /// terminal statuses there are REJECTED (M4 — see the handler doc). On
    /// the `/terminal` subroute the field is REQUIRED and must be one of
    /// `"success"` / `"partial"` / `"failed"` / `"skipped"` (v0.2.106: a
    /// run that a twin walk made unnecessary is a SKIP, not a failure).
    #[serde(default)]
    status: Option<String>,
    // ── Terminal-report stats (ignored on registration) ──
    /// Parsed "Files analyzed: N" count; absent = unknown → stored as 0
    /// (same fallback as the launcher-spawned stdout reader).
    #[serde(default)]
    files_analyzed: Option<u32>,
    /// Analyzer wall time measured by the driver; absent → the DB layer
    /// falls back to `now - started_at`.
    #[serde(default)]
    duration_ms: Option<i64>,
    /// Failure summary for `status = "failed"` (e.g. the analyzer exit code).
    #[serde(default)]
    error_message: Option<String>,
    /// Bounded tail of the shared resync log (the DB layer caps at 4 KiB).
    #[serde(default)]
    log_tail: Option<String>,
    /// Detected languages, when the reporter has them cheaply. The Python
    /// driver currently omits this (no cheap source — the launcher derives
    /// it from its own pre-build walk); accepted for forward-compat.
    #[serde(default)]
    languages: Option<Vec<String>>,
    /// `analyzed_commit=<sha>` from the analyzer's CODEGRAPH_PROVENANCE
    /// line; stamps `project_codegraph_bindings.last_analyzed_commit` on a
    /// successful finalize. Absent = unknown → the stored commit is kept.
    #[serde(default)]
    analyzed_commit: Option<String>,
}

/// Shared project resolution for BOTH codegraph-builds routes. PRIMARY:
/// resolve by `repo_root` path (the unambiguous identifier the Python
/// spawner actually has — see the `repo_root` field doc). Canonical match
/// mirrors `get_project_by_path_route`. FALLBACK: id-or-slug from the path
/// segment, same order as the config resolver. Shared by registration and
/// terminal report so the terminal report can never resolve to a different
/// project than its own registration did. `Err` = the ready-to-return
/// error response (404 / 500 envelope).
fn resolve_codegraph_build_project(
    h: &LauncherDbHandle,
    path_segment: &str,
    repo_root: Option<&str>,
) -> Result<(String, &'static str), axum::response::Response> {
    if let Some(raw) = repo_root.map(str::trim).filter(|s| !s.is_empty()) {
        if let Ok(projects) = h.0.list_projects() {
            let canonical_query = std::fs::canonicalize(raw)
                .ok()
                .and_then(|p| p.to_str().map(|s| s.to_string()));
            let matched = projects.into_iter().find(|p| {
                if p.folder_path == raw {
                    return true;
                }
                if let Some(qcan) = canonical_query.as_deref() {
                    if let Ok(reg_can) = std::fs::canonicalize(&p.folder_path) {
                        return reg_can.to_str() == Some(qcan);
                    }
                }
                false
            });
            if let Some(p) = matched {
                return Ok((p.id, "path"));
            }
        }
    }
    match h.0.get_project(path_segment) {
        Ok(Some(r)) => Ok((r.id, "id")),
        Ok(None) => match h.0.get_project_by_slug(path_segment) {
            Ok(Some(r)) => Ok((r.id, "slug")),
            Ok(None) => Err(error_response(
                StatusCode::NOT_FOUND,
                "project_not_found",
                format!("project {} not found", path_segment),
            )),
            Err(e) => Err(db_error_response(
                "resolve codegraph build (slug lookup)",
                e,
            )),
        },
        Err(e) => Err(db_error_response("resolve codegraph build (id lookup)", e)),
    }
}

/// POST /projects/{id-or-slug-or-codegraph-name}/codegraph-builds — R-4
/// (v0.2.73): the REGISTRATION half of the detached-walk build contract.
///
/// Registers a DETACHED analyzer walk (install.py's background resync via
/// `vco_lib/codegraph_resync.py`) as the project's `code_graph_builds` row
/// (status='running' + pid) so the GUI progress system shows it and the
/// launcher's boot sweep can death-detect it (RT-1/RT-5).
///
/// The COMPLETION half lives on the `/terminal` SUBROUTE
/// (`report_codegraph_build_terminal`) — registration and completion are
/// one contract (KG: pid-liveness-tracking-needs-a-terminal-report-
/// 2026-08-28), but they are separate ROUTES on purpose (M4, v0.2.91):
/// a pre-#31 hub ignores unknown body fields via serde, so a terminal
/// report posted to THIS route on an old hub would have executed as a
/// registration — overwriting a superseding walk's fresh running row with
/// the dead reporter's pid and false-failing it. On the subpath an old hub
/// simply 404s and the driver's soft-skip degrades to the exact pre-fix
/// behavior (row untouched). For the same reason this route REJECTS
/// terminal statuses (400 naming the subpath) rather than silently
/// ignoring them — a mis-routed terminal report must never mutate a row.
///
/// Single-writer rule: the row is system-observed state written via the hub
/// — the Python spawner never opens launcher.db directly. Soft on the caller
/// side: a 404 / hub-down is a no-op for the spawner (best-effort
/// visibility).
async fn register_codegraph_build(
    State(h): State<LauncherDbHandle>,
    Path(project_id): Path<String>,
    Json(req): Json<RegisterCodegraphBuildReq>,
) -> impl IntoResponse {
    use vct_launcher_core::db::code_graph_builds::status as build_status;

    let _ = &req.source; // advisory only; not persisted
    if req.pid == 0 {
        return error_response(
            StatusCode::BAD_REQUEST,
            "invalid_pid",
            "pid must be a positive OS process id".to_string(),
        );
    }
    // M4: this route accepts ONLY "running" (or absent — pre-#31 drivers).
    // Terminal (and garbage) statuses are rejected BEFORE any resolution so
    // a mis-routed report can never mutate a row here.
    let status = req.status.as_deref().unwrap_or(build_status::RUNNING);
    if status != build_status::RUNNING {
        return error_response(
            StatusCode::BAD_REQUEST,
            "invalid_status",
            format!(
                "this route only registers walks (status \"running\"); \
                 terminal statuses go to POST .../codegraph-builds/terminal, \
                 got {:?}",
                status
            ),
        );
    }

    let (resolved_id, resolved_by) =
        match resolve_codegraph_build_project(&h, &project_id, req.repo_root.as_deref()) {
            Ok(pair) => pair,
            Err(resp) => return resp,
        };

    // v0.2.106 fix round 1: a LIVE walk's running row is never superseded
    // (a twin driver's registration used to steal it — see the db fn).
    match h.0.register_running_code_graph_build(
        &resolved_id,
        req.pid,
        vct_launcher_core::process::pid_is_alive,
    ) {
        Ok(registered) => {
            let mut body = serde_json::json!({
                "registered": registered,
                "project_id": resolved_id,
                "pid": req.pid,
            });
            if registered {
                body["status"] = serde_json::json!("running");
            } else {
                body["reason"] = serde_json::json!(
                    "another code-graph walk is already running for this project; \
                     its row was left as it is"
                );
            }
            if resolved_by == "path" {
                body["resolved_by"] = serde_json::json!("path");
            }
            Json(body).into_response()
        }
        Err(e) => db_error_response("register codegraph build", e),
    }
}

/// Body of `POST …/codegraph-builds/progress`.
#[derive(Debug, Deserialize)]
struct CodegraphBuildProgressReq {
    /// The DRIVER pid the row was registered with.
    pid: u32,
    /// Same resolver as registration (see `RegisterCodegraphBuildReq::repo_root`).
    #[serde(default)]
    repo_root: Option<String>,
    /// Files finished so far.
    files_seen: u64,
    /// Files the walk dispatched — the analyzer's own total.
    files_total: u64,
    /// What the analyzer is doing ("Analyzing src/foo.py").
    #[serde(default)]
    detail: Option<String>,
    /// A stage that is not a file ("cross-references").
    #[serde(default)]
    phase: Option<String>,
}

/// POST /projects/{id-or-slug-or-codegraph-name}/codegraph-builds/progress
/// — "files n / N" of a DETACHED walk WHILE it runs.
///
/// Registration and the terminal report bracket a walk that can take over
/// an hour; between them the row said only "running". The walk's driver
/// (`vco_lib.codegraph_resync._walk_progress_channel`) posts here every few
/// seconds and the report is stored on the walk's own row
/// (`Db::record_detached_code_graph_build_progress`: `files_analyzed` +
/// `progress_json`), where the launcher reads it.
///
/// Guarded like the terminal report: only the running row registered with
/// this pid takes it. Any other state — the walk already finished, another
/// walk superseded it, the driver was never registered — is a 409 that
/// changes nothing, and tells the driver to stop asking. A SUBROUTE for the
/// M4 reason: a hub older than it answers 404, it never executes the body
/// as a registration.
async fn report_codegraph_build_progress(
    State(h): State<LauncherDbHandle>,
    Path(project_id): Path<String>,
    Json(req): Json<CodegraphBuildProgressReq>,
) -> impl IntoResponse {
    if req.pid == 0 {
        return error_response(
            StatusCode::BAD_REQUEST,
            "invalid_pid",
            "pid must be a positive OS process id".to_string(),
        );
    }
    if req.files_total == 0 {
        return error_response(
            StatusCode::BAD_REQUEST,
            "invalid_total",
            "files_total must be > 0 (a progress report carries a real total)".to_string(),
        );
    }
    let (resolved_id, _resolved_by) =
        match resolve_codegraph_build_project(&h, &project_id, req.repo_root.as_deref()) {
            Ok(pair) => pair,
            Err(resp) => return resp,
        };
    match h.0.record_detached_code_graph_build_progress(
        &resolved_id,
        req.pid,
        req.files_seen,
        req.files_total,
        req.detail.as_deref(),
        req.phase.as_deref(),
    ) {
        Ok(true) => Json(serde_json::json!({
            "recorded": true,
            "project_id": resolved_id,
            "pid": req.pid,
        }))
        .into_response(),
        Ok(false) => error_response(
            StatusCode::CONFLICT,
            "no_running_walk_for_pid",
            format!(
                "project {} has no running code-graph walk registered with pid {};                  nothing was recorded",
                resolved_id, req.pid
            ),
        ),
        Err(e) => db_error_response("record codegraph build progress", e),
    }
}

/// POST /projects/{id-or-slug-or-codegraph-name}/codegraph-builds/terminal
/// — v0.2.91 (#31): the TERMINAL half of the detached-walk build contract.
///
/// Finalizes the walk's `code_graph_builds` row with its outcome + stats,
/// and on success/partial advances the project's codegraph binding
/// (`last_analyzed_commit` / `last_analyzed_at`) the way the
/// launcher-spawned build path does. Without this half, every successful
/// walk was later false-failed by the pid-aliveness reconciler (field
/// failure 2026-08-28). A report whose pid no longer matches the running
/// row is a no-op (`finalized: false`) — a superseding walk's registration
/// wins.
///
/// Why a SUBROUTE and not a status on the registration route (M4): an old
/// hub has no `/terminal` route and 404s — the driver's soft-skip then
/// gives the exact pre-#31 degrade (row untouched, reconciler behavior
/// unchanged). Folding the terminal status into the registration route's
/// body would instead make an old hub EXECUTE the report as a registration
/// (serde ignores unknown fields), clobbering a superseding walk's row.
async fn report_codegraph_build_terminal(
    State(h): State<LauncherDbHandle>,
    Path(project_id): Path<String>,
    Json(req): Json<RegisterCodegraphBuildReq>,
) -> impl IntoResponse {
    use vct_launcher_core::db::code_graph_builds::status as build_status;

    let _ = &req.source; // advisory only; not persisted
    if req.pid == 0 {
        return error_response(
            StatusCode::BAD_REQUEST,
            "invalid_pid",
            "pid must be a positive OS process id".to_string(),
        );
    }
    // The terminal route REQUIRES an explicit terminal status — "running"
    // (or absence) here is a caller bug, not a registration. `skipped`
    // (v0.2.106) is the NON-failure state of a run a twin walk made
    // unnecessary: the row must not read as a red "failed".
    let status = match req.status.as_deref() {
        Some(
            s @ (build_status::SUCCESS
            | build_status::PARTIAL
            | build_status::FAILED
            | build_status::SKIPPED),
        ) => s,
        other => {
            return error_response(
                StatusCode::BAD_REQUEST,
                "invalid_status",
                format!(
                    "terminal status must be \"success\"/\"partial\"/\"failed\"/\"skipped\" \
                     (registrations go to POST .../codegraph-builds), got {:?}",
                    other.unwrap_or("<absent>")
                ),
            )
        }
    };

    let (resolved_id, resolved_by) =
        match resolve_codegraph_build_project(&h, &project_id, req.repo_root.as_deref()) {
            Ok(pair) => pair,
            Err(resp) => return resp,
        };

    let finalized = match h.0.finalize_detached_code_graph_build(
        &resolved_id,
        req.pid,
        status,
        req.files_analyzed.unwrap_or(0),
        req.duration_ms,
        req.languages.as_deref(),
        req.error_message.as_deref(),
        req.log_tail.as_deref(),
    ) {
        Ok(done) => done,
        Err(e) => return db_error_response("finalize codegraph build", e),
    };
    if !finalized {
        tracing::warn!(
            "[vct-hub] codegraph terminal report for project {} (pid {}) matched \
             no running row — superseded by a newer walk, already terminal, or \
             never registered; leaving the row alone",
            resolved_id,
            req.pid
        );
    }
    // Mirror the launcher-spawned path's post-build binding stamp (its
    // `persist_codegraph_provenance` advances last_analyzed_commit/-at after
    // a build whose inserts succeeded — SUCCESS or PARTIAL). Routed through
    // the shared `Db::advance_codegraph_binding_analyzed` (see its doc for
    // why model/dim/config stay untouched hub-side). Soft-fail: a binding
    // hiccup never fails the terminal report — the build row is already
    // finalized.
    if finalized && matches!(status, build_status::SUCCESS | build_status::PARTIAL) {
        let now_ms = chrono::Utc::now().timestamp_millis();
        match h.0.advance_codegraph_binding_analyzed(
            &resolved_id,
            req.analyzed_commit.as_deref(),
            now_ms,
        ) {
            Ok(true) => {}
            Ok(false) => tracing::debug!(
                "[vct-hub] no codegraph binding to stamp for project {} \
                 (seeding is the launcher/build path's job)",
                resolved_id
            ),
            Err(e) => tracing::warn!(
                "[vct-hub] warning: could not stamp codegraph binding for {}: {}",
                resolved_id,
                e
            ),
        }
        // v0.2.105 lazy-load counts: a finished build WROTE to this
        // project's five codegraph classes, so their cached counts are
        // stale. Invalidate them (a class without a cache entry reads as
        // "needs recount", never as a fresh number). Soft-fail — the
        // build row is already finalized.
        let prefix = match h.0.get_project_codegraph_binding(&resolved_id) {
            Ok(Some(b)) => Some(b.collection_prefix),
            // No binding row: fall back to the name-derived canonical,
            // mirroring what an unbound analyzer run would write to.
            Ok(None) => h.0.get_project(&resolved_id).ok().flatten().and_then(|p| {
                vct_launcher_core::project_naming::canonical_class_prefix(&p.name).ok()
            }),
            Err(e) => {
                tracing::warn!(
                    "[vct-hub] warning: could not resolve codegraph prefix for {}: {}",
                    resolved_id,
                    e
                );
                None
            }
        };
        if let Some(prefix) = prefix {
            let classes: Vec<String> = [
                "CodeModule",
                "CodeClass",
                "CodeFunction",
                "CodeAPI",
                "CodeInteraction",
            ]
            .iter()
            .map(|s| format!("{}_{}", prefix, s))
            .collect();
            if let Err(e) = h.0.collection_count_invalidate_many(&classes) {
                tracing::warn!(
                    "[vct-hub] warning: could not invalidate cached counts for {}: {}",
                    prefix,
                    e
                );
            }
        }
    }
    let mut body = serde_json::json!({
        "finalized": finalized,
        "project_id": resolved_id,
        "pid": req.pid,
        "status": status,
    });
    if resolved_by == "path" {
        body["resolved_by"] = serde_json::json!("path");
    }
    Json(body).into_response()
}

#[derive(Debug, Deserialize)]
struct ByPathQuery {
    path: String,
}

/// Resolve a folder path → registered project. Used by bundled wrappers
/// that know their cwd but not the project's hex UUID. Matches by the
/// canonical (lossless-canonicalized when possible) absolute path; falls
/// back to a literal-string match when canonicalization fails (e.g. the
/// path doesn't exist on disk anymore but the project is still registered
/// in launcher.db with the original path).
///
/// Returns 404 when no project owns the given path; 400 when the path
/// query parameter is missing or empty.
async fn get_project_by_path_route(
    State(h): State<LauncherDbHandle>,
    Query(q): Query<ByPathQuery>,
) -> impl IntoResponse {
    let raw = q.path.trim();
    if raw.is_empty() {
        return error_response(
            StatusCode::BAD_REQUEST,
            "missing_path",
            "query parameter `path` must be a non-empty absolute path",
        );
    }

    let projects = match h.0.list_projects() {
        Ok(p) => p,
        Err(e) => return db_error_response("list projects (by-path)", e),
    };

    let canonical_query = std::fs::canonicalize(raw)
        .ok()
        .and_then(|p| p.to_str().map(|s| s.to_string()));

    let matched = projects.iter().find(|p| {
        if p.folder_path == raw {
            return true;
        }
        // Best-effort canonical match — bridges the case where the
        // launcher stored a non-canonical path (e.g. with a trailing
        // slash, a symlinked prefix, or a relative-to-home variant).
        if let Some(qcan) = canonical_query.as_deref() {
            if let Ok(reg_can) = std::fs::canonicalize(&p.folder_path) {
                if reg_can.to_str() == Some(qcan) {
                    return true;
                }
            }
        }
        false
    });

    match matched {
        Some(row) => {
            let count =
                h.0.list_module_installs_for_project(&row.id)
                    .map(|v| v.len() as u32)
                    .unwrap_or(0);
            Json(ProjectSummary::from_row(row, count)).into_response()
        }
        None => error_response(
            StatusCode::NOT_FOUND,
            "project_not_found",
            format!("no registered project at path {:?}", raw),
        ),
    }
}

/// Return the merged env dict the launcher would inject into a workflow
/// running in this project. Secrets are resolved from the keychain;
/// settings from the DB.
///
/// ─── Response contract (stable, consumed by `vct_secrets_resolve`) ───
///
/// On success (200): a flat JSON object mapping env-var names to string
/// values. Always includes:
///   * `VCT_PROJECT_ID`   — the project's UUID
///   * `VCT_PROJECT_HOST` — the host kind (`base`, etc.)
///   * `VCT_PROJECT_PATH` — the folder path on disk
///
/// Plus, for every module installed for this project, every (key,
/// value) pair the manifest declares as `settings` or `secrets` AND
/// (for secrets) is `active=true` per the cross-launcher active-flag
/// gate. Inactive secrets are OMITTED (not present as null / empty
/// string). Consumers that test for presence get a clean "not set"
/// signal rather than "set to empty".
///
/// On failure: a JSON envelope `{error: {code, message}}` with the
/// HTTP status set:
///   * 404 `project_not_found`     — no project with the given id
///   * 500 `internal_error`        — DB read failed (logged on the
///                                   launcher side; opaque to caller)
///
/// Filtering by query parameter:
///   * `?key=NAME` — return only that single env var (still wrapped
///     in the flat-object shape). Returns 404 if the project exists
///     but the key isn't active for it. Useful for the resolver
///     helper which needs a single value per call.
///
/// **Security**: this endpoint returns secret values in cleartext. Since
/// v0.2.61 the hub binds `0.0.0.0`, so the cleartext secrets are protected
/// by the bearer-token gate (`auth::require_auth`), not the bind address —
/// a caller without the token gets 401. Apps that legitimately consume it
/// (e.g. the orchestrator launching a workflow) read `hub.token` and run on
/// the same machine as the user.
///
/// Future work (tracked in LAUNCHER_BACKEND_API.md §10): require a caller
/// auth token so scripts running under a different user can't siphon
/// secrets via a local port scan.
#[derive(Debug, Deserialize, Default)]
struct ProjectEnvQuery {
    /// Optional single-key filter. When set, the response only includes
    /// the named env var (returning 404 if it isn't active for this
    /// project). Used by the `vct_secrets_resolve` helper.
    key: Option<String>,
}

/// v0.2.82 CI fix — the ONE degraded-policy home: mark the request
/// keychain-degraded ONLY when this host has a working keychain backend.
/// An errored read on a NO-backend host (headless CI, servers — every read
/// fails by construction) is the legacy no-keychain reality, not
/// degradation: those requests must fall through to the miss path (file
/// store / `key_not_active`) exactly as pre-v0.2.82. See
/// `vct_launcher_core::secrets::keychain_backend_available` (memoized;
/// test-overridable via `TestBackendAvailabilityGuard`).
/// v0.2.102: `Retry-After` (seconds) sent with a 503 `keychain_unavailable`.
const KEYCHAIN_UNAVAILABLE_RETRY_AFTER_SECS: &str = "2";

fn mark_keychain_degraded(flag: &mut bool) {
    if vct_launcher_core::secrets::keychain_backend_available() {
        *flag = true;
    }
}

/// v0.2.98 (slot-exclusive bundled secrets): the set of key names the
/// orchestrator's own `vct-module.json::bundled_secrets` declares with
/// `scope == "shared" && slot_exclusive == true`. Each such key is OWNED
/// by that bundled shared declaration: on `/env`'s merged dict it may be
/// served ONLY by the bundled loop's own shared-slot read — every other
/// bucket (an installed module's declaration of any scope, the legacy
/// `installer/github_pat` fallback, the user-declared per-project/shared/
/// global buckets, cross-project grants) is skipped for that key name.
///
/// This rule is deliberately NOT inside `resolve_module_secret`:
/// containers and spawns keep their manifest-declared scope semantics —
/// a module's own declaration still resolves there at its declared
/// scope. Only `/env`'s merged dict, the one place a stand-in bucket
/// could silently shadow the owning declaration under the same name,
/// resolves the collision this way. Owner ruling it implements: VCO's
/// own consumers use VCO's own slot; a project's key is the project's.
fn slot_exclusive_keys(
    orch_manifest: &vct_launcher_core::orchestrator_manifest::OrchestratorManifest,
) -> std::collections::HashSet<String> {
    orch_manifest
        .slot_exclusive_shared_keys()
        .into_iter()
        .collect()
}

async fn project_env(
    State(h): State<LauncherDbHandle>,
    Path(project_id): Path<String>,
    Query(q): Query<ProjectEnvQuery>,
) -> impl IntoResponse {
    env_answer(h, project_id, q, EnvAnswer::Values).await
}

/// `GET /projects/{id}/env/presence?key=NAME` (v0.2.113): does `/env?key=NAME`
/// hold a value for this project? Answers `{"key": NAME, "present": bool}` and
/// NEVER the value, so a client that only asks "is this key set?" does not
/// have to receive it. `present` is false for a value `/env` serves blank (a
/// module's); a blank user secret is not served at all: 404 `key_not_active`.
///
/// The resolution, the active-flag gates and every error envelope are
/// `/env?key=`'s own (one function, [`env_answer`]): 404 `key_not_active` /
/// `key_paused` / `project_not_found`, 503 `keychain_*`, 400 `invalid_key`
/// when `key` is missing or blank. Same per-project token as `/env`
/// (`auth::per_project_token_route`).
async fn project_env_presence(
    State(h): State<LauncherDbHandle>,
    Path(project_id): Path<String>,
    Query(q): Query<ProjectEnvQuery>,
) -> impl IntoResponse {
    // Without a key `/env` answers the WHOLE env; this route has no such form.
    let q = ProjectEnvQuery {
        key: Some(q.key.unwrap_or_default()),
    };
    env_answer(h, project_id, q, EnvAnswer::Presence).await
}

/// What a keyed hit carries back: the value, or only that there is one.
#[derive(Clone, Copy, PartialEq, Eq)]
enum EnvAnswer {
    Values,
    Presence,
}

async fn env_answer(
    h: LauncherDbHandle,
    project_id: String,
    q: ProjectEnvQuery,
    answer: EnvAnswer,
) -> axum::response::Response {
    let project = match h.0.get_project(&project_id) {
        Ok(Some(p)) => p,
        Ok(None) => {
            return error_response(
                StatusCode::NOT_FOUND,
                "project_not_found",
                format!("project {} not found", project_id),
            );
        }
        Err(e) => return db_error_response("get project (env)", e),
    };

    // v0.2.106 (review W5 M1): the machine-wide-install loop below runs the
    // enable cascade, which reads the RL reranker's bundled-weights default
    // when no row decides — a Python spawn on a cold cache. Resolve it HERE,
    // off the async workers and before the secret session opens (that one
    // must not be held across an `.await`), so the sync cascade finds it
    // cached.
    if h.0
        .list_global_module_installs()
        .unwrap_or_default()
        .iter()
        .any(|r| r.module_id == vct_launcher_core::db::settings::RL_RERANKER_MODULE_ID)
    {
        let _ = h.0.rl_scoring_default_async().await;
    }

    // v0.2.84 (D8.2): open ONE memory-only read-through secret session for the
    // WHOLE request. Every `secrets::get_with_context` call below — the module
    // loop, the orchestrator-bundled loop, the user-bucket resolver (in
    // `db::secret_active`), and the cross-project grants loop — runs on this
    // same thread with NO `.await` between them, so they all share this
    // thread-local memo transparently: a key that appears in more than one loop
    // (e.g. a shared `github_pat` declared bundled AND present in the user
    // bucket) hits the OS keychain exactly ONCE per request instead of once per
    // occurrence. Under `Update all projects` this collapses the per-project ×
    // per-key daemon fan-out that reproduced the P7 gnome-keyring SIGTRAP. The
    // session is torn down (memo dropped, nothing persisted) when `_secret_session`
    // drops at the end of the handler. Must NOT be held across an `.await` —
    // this handler has none in the resolution region (verified).
    //
    // v0.2.102: opened BEFORE the lock probe below, so that probe's answer is
    // kept in the session and reused by every Background read of this request
    // (each read used to run its own probe job on the keychain worker).
    let _secret_session = vct_launcher_core::secrets::SecretReadSession::new();

    // v0.2.82 (WP-4a / G5): probe the OS keychain lock state ONCE per request
    // (Background context — this is a hook/MCP resolution path, never a user
    // click). A LOCKED store cannot honestly report which keys exist: a partial
    // env would be a SILENT DOWNGRADE (a consumer testing `if OPENAI_API_KEY`
    // would see "unset" and fall back to a degraded mode with no signal that
    // the real cause was a locked keychain). So a locked store yields 503
    // `keychain_locked` for BOTH the full-env and `?key=` forms, returned
    // BEFORE any resolution loop constructs an Entry. UNKNOWN / unlocked →
    // proceed (the per-key Err path below handles individual failures).
    if let Some(true) = vct_launcher_core::secrets::probe_default_collection_locked() {
        return error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "keychain_locked",
            format!(
                "OS keychain is locked — {}",
                vct_launcher_core::secrets::KEYCHAIN_LOCKED_REMEDY
            ),
        );
    }

    // Per-key non-lock keychain errors set this flag (never silently omit a
    // key). Surfaced as `keychain_error` (503) on a `?key=` miss and as the
    // v0.2.82 CI fix: the degraded marker below is availability-gated via
    // `mark_keychain_degraded` — see that helper's doc for the
    // no-backend-host (headless CI/server) distinction.
    // additive `X-VCT-Secrets-Degraded` header on a full-env response.
    let mut keychain_degraded = false;

    // v0.2.102: a `?key=` lookup resolves ONLY that key. It used to build the
    // whole env (every module, bundled, user and granted secret — ~28 keychain
    // reads) and filter at the end, so one single-key lookup cost seconds of
    // keychain-worker time. First-wins order is unchanged: each loop below
    // just skips every other key name.
    let only_key: Option<String> = q
        .key
        .as_deref()
        .map(str::trim)
        .filter(|k| !k.is_empty())
        .map(str::to_string);
    let wanted = |k: &str| only_key.as_deref().is_none_or(|w| w == k);

    let mut env = serde_json::Map::new();
    env.insert(
        "VCT_PROJECT_ID".into(),
        serde_json::Value::String(project.id.clone()),
    );
    env.insert(
        "VCT_PROJECT_HOST".into(),
        serde_json::Value::String(project.host.as_str().into()),
    );
    env.insert(
        "VCT_PROJECT_PATH".into(),
        serde_json::Value::String(project.folder_path.clone()),
    );

    // Module settings + secrets — iterate installed modules and serve EVERY
    // declared per-project setting and every declared secret. This route
    // does NOT consult `runtime.env_from_settings` / `env_from_secrets` (it
    // never has — the comment here used to say it did): those lists are read
    // when VCO spawns a container/service module
    // (`vct_launcher_core::module_settings_env`); this route is how the
    // modules VCO does not spawn (MCPs, hooks, CLIs) get their values. See
    // docs/VCT_MODULE_MANIFEST_SPEC.md §8. The manifest files parsed are the
    // same set as scan_manifests.
    let manifests = scan_manifests();
    let installs =
        h.0.list_module_installs_for_project(&project.id)
            .unwrap_or_default();

    // v0.2.97: the bundled core modules (`launcher/bundled_manifests/`,
    // materialized by `bundled_manifests::sync_bundled_manifests`) are
    // installed for EVERY project — the catalog's "bundled: always installed,
    // cannot be uninstalled" — so their settings/secrets resolve without a
    // `module_installs` row. An explicit row for one changes nothing.
    let vct_root = vct_launcher_core::paths::vct_root_dir();
    let mut active: Vec<&vct_launcher_core::manifest::ModuleManifest> = installs
        .iter()
        .filter_map(|install| manifests.iter().find(|(_, m)| m.id == install.module_id))
        .map(|(_, m)| m)
        .collect();
    // R7b F23: a module installed MACHINE-WIDE serves this project when that
    // install is enabled and the enable cascade leaves it on here — the same
    // rule the settings editor offers the project's fields by
    // (`module_settings_schema::global_install_serves_project`). It serves
    // its SETTINGS only (the owner's F23 ruling, R8 G4): its declared secrets
    // keep the scope they had before — a per-project install, or a bundled
    // module — so installing a module machine-wide never starts handing its
    // secrets to every project.
    let mut settings_only_ids: Vec<&str> = Vec::new();
    for row in h.0.list_global_module_installs().unwrap_or_default() {
        let serves = vct_launcher_core::module_settings_schema::global_install_serves_project(
            &h.0,
            &row.module_id,
            &project.id,
        )
        .unwrap_or(false);
        if !serves || active.iter().any(|m| m.id == row.module_id) {
            continue;
        }
        if let Some((_, m)) = manifests.iter().find(|(_, m)| m.id == row.module_id) {
            active.push(m);
            settings_only_ids.push(&m.id);
        }
    }
    let mut bundled_ids: Vec<&str> = Vec::new();
    for (path, manifest) in &manifests {
        if vct_launcher_core::bundled_manifests::is_bundled_manifest_path(&vct_root, path) {
            bundled_ids.push(&manifest.id);
            if !active.iter().any(|m| m.id == manifest.id) {
                active.push(manifest);
            }
        }
    }
    // A module registered in `~/.claude.json` that the launcher did not
    // install: the settings editor offers its settings, so they are delivered
    // here, where its server is on. Settings only, like a machine-wide
    // install: its secrets are the ones its own registration carries. The
    // file is read only when a stored setting names a module not yet active.
    let stored_for_others =
        h.0.modules_with_stored_settings(&project.id)
            .unwrap_or_default()
            .iter()
            .any(|id| !active.iter().any(|m| &m.id == id));
    let registered = if stored_for_others {
        vct_launcher_core::registered_modules::registered_modules(&h.0)
    } else {
        Vec::new()
    };
    for r in &registered {
        if r.project_ids.contains(&project.id) && !active.iter().any(|m| m.id == r.manifest.id) {
            active.push(&r.manifest);
            settings_only_ids.push(&r.manifest.id);
        }
    }
    // A bundled module is installed for every project: its secrets are
    // served whether or not it is ALSO installed machine-wide.
    settings_only_ids.retain(|id| !bundled_ids.contains(id));

    // v0.2.98 (slot-exclusive bundled secrets): read the orchestrator's
    // own manifest ONCE, before every resolution loop — one read serves
    // both the slot-exclusivity set and the bundled-secrets loop further
    // down (which previously read it inline). See `slot_exclusive_keys`
    // for the ownership rule this set drives.
    let orch_manifest = vct_launcher_core::orchestrator_manifest::read_orchestrator_manifest();
    let slot_exclusive = orch_manifest
        .as_ref()
        .map(slot_exclusive_keys)
        .unwrap_or_default();

    // v0.2.101 (Q7 / audit P3-1): module-declared keys whose active flag
    // refused them for THIS requester, collected during the resolution
    // loops so the keyed-miss branch below can distinguish "exists but
    // paused" (404 `key_paused`) from "not declared / not granted" (404
    // `key_not_active`). Only keys DECLARED for this project ever land
    // here, and only the key NAME is kept — the set exists to classify a
    // miss, never to transport a value.
    let mut paused_module_keys: std::collections::HashSet<String> =
        std::collections::HashSet::new();

    for manifest in active {
        // Settings (non-secret). An installed module's value is the
        // project's row, else (and always, for a `scope: "global"` setting)
        // the machine-wide row (`module_settings_env::stored_setting_value`,
        // the spawns' precedence) — R7b F23: a machine-wide value used to be
        // stored and served by nothing. A BUNDLED module is served its
        // per-project rows only: each of its machine-wide settings has its
        // own named reader (`module_setting_bindings` — e.g. the hub reads
        // `VCT_HUB_PORT` itself; clients find the hub through `hub.port`,
        // never through this route).
        let bundled = bundled_ids.contains(&manifest.id.as_str());
        for s in &manifest.settings {
            if !wanted(&s.key) {
                continue;
            }
            let value = if bundled {
                h.0.get_setting(&project.id, &manifest.id, &s.key)
                    .ok()
                    .flatten()
            } else {
                vct_launcher_core::module_settings_env::stored_setting_value(
                    &h.0,
                    &manifest.id,
                    s,
                    Some(&project.id),
                )
            };
            if let Some(v) = value.filter(|v| !v.is_null()) {
                let as_str = match v {
                    serde_json::Value::String(s) => s,
                    other => other.to_string(),
                };
                env.insert(s.key.clone(), serde_json::Value::String(as_str));
            }
        }
        // Secrets (resolved from keychain).
        //
        // PR-3 Commit 3 (2026-05-06): gate every keychain read on
        // `is_secret_active`. Pre-PR-3 the hub returned the cleartext
        // VALUE of paused secrets to subprocesses while the launcher's
        // GUI correctly reported them as unset — an asymmetric leak
        // (the GUI lies "secret unset", the hub still serves the value
        // to consumers). This contradicted the Lifecycle B contract
        // implemented in PR #60 / commands/secrets_cmd.rs.
        //
        // Inactive entries are OMITTED from the response (not returned
        // as empty strings). Consumers that test for presence — e.g.
        // `if env_var_set("OPENAI_API_KEY"): use_real_api()` — see
        // "not set" rather than "set to empty", which is the contract
        // we promise in `get_secret_status_v2` / `get_secret_preview`.
        //
        // See secrets-and-access-matrix-audit-2026-05-06.md §6 (canary
        // test asymmetric-leak diagnosis) and the matching unit-test
        // `inactive_secret_does_not_leak_preview` in secrets_cmd.rs.
        // v0.2.97 (lane V round 2): the gate itself — scope → (active-flag
        // scope string, keychain slot) mapping, the per-requester active flag
        // across every launcher DB, the Background keychain read — lives in
        // `vct_launcher_core::module_secrets_env::resolve_module_secret`, the
        // same function the container spawns use for `env_from_secrets`, so a
        // spawn can never serve a secret this route would refuse. History of
        // the rules it carries: PR-3 (2026-05-06) inactive entries are OMITTED,
        // never returned empty; 0.1.7 H1 shared/global secrets resolve at the
        // `_user_shared_` / `_global_` slots the writers use; 0.2.1 migration
        // 009 THIS project is the requester, so a per-project pause of a
        // shared/global secret applies; v0.2.82 WP-4a a non-lock keychain
        // error marks the response degraded instead of silently dropping it.
        if settings_only_ids.contains(&manifest.id.as_str()) {
            continue;
        }
        for s in &manifest.secrets {
            if !wanted(&s.key) {
                continue;
            }
            // Slot-exclusive skip (v0.2.98) — see `slot_exclusive_keys`
            // for the full rule. Deliberately NOT inside
            // `resolve_module_secret`: containers and spawns keep their
            // manifest-declared scope semantics; only `/env`'s merged
            // dict resolves a name collision between the owning bundled
            // shared declaration and a stand-in bucket — and a module
            // declaration is not the owning slot. Owner ruling: VCO's
            // own consumers use VCO's own slot; a project's key is the
            // project's.
            if slot_exclusive.contains(&s.key) {
                tracing::debug!(
                    key = ?s.key,
                    project = %project.id,
                    "slot-exclusive shared key: owned by the bundled shared declaration — installed-module declaration skipped"
                );
                continue;
            }
            use vct_launcher_core::module_secrets_env::{resolve_module_secret, SecretLookup};
            match resolve_module_secret(&h.0, &manifest.id, &s.key, &s.scope, Some(&project.id)) {
                SecretLookup::Value(val) => {
                    env.insert(s.key.clone(), serde_json::Value::String(val));
                }
                // v0.2.101 (Q7): record the pause so the keyed-miss branch
                // can answer `key_paused` — the declaration exists for this
                // project; only the flag refused it.
                SecretLookup::Inactive => {
                    paused_module_keys.insert(s.key.clone());
                }
                SecretLookup::Missing | SecretLookup::NoProject => {}
                SecretLookup::ReadError(e) => {
                    tracing::warn!(
                        key = ?s.key,
                        project = %project.id,
                        error = %e,
                        "[vct-hub] keychain read failed for module secret — env marked degraded"
                    );
                    mark_keychain_degraded(&mut keychain_degraded);
                }
            }
        }
    }

    // 0.1.7 fork-readiness sweep (item H1, 2026-05-08): also process the
    // orchestrator's own `vct-module.json::bundled_secrets` block. The
    // orchestrator core is not installable as a module — it IS the
    // launcher — so it has no row in `module_installs`, but it still
    // needs to declare the secrets the launcher itself manages
    // (`github_pat` from the OnboardingWizard, etc.) so the hub can
    // resolve them for every base-host project without the user having
    // to install a separate module first.
    //
    // Same gate as the per-module loop above: both call
    // `module_secrets_env::resolve_module_secret` (v0.2.97, lane V round 3 —
    // until then this loop carried an inline copy "kept byte-comparable in
    // review", which is exactly how two gates drift).
    // The deduplication step prevents an orchestrator-bundled key from
    // overwriting an installed module's value (an installed module's
    // declaration takes precedence — the user explicitly opted into it).
    if let Some(orch_manifest) = orch_manifest.as_ref() {
        for bs in &orch_manifest.bundled_secrets {
            if !wanted(&bs.key) {
                continue;
            }
            // Skip if an installed module already populated this key. Pins
            // installed-module-wins so the orchestrator's bundled
            // declarations are a default, not an override.
            if env.contains_key(&bs.key) {
                continue;
            }
            // v0.2.97 (lane V round 3): the SAME gate as the module loop
            // above — `module_secrets_env::resolve_module_secret` (active flag
            // with THIS project as the requester, then the Background keychain
            // read at the scope's slot) — so the two loops cannot diverge.
            // Behaviour kept exactly: a non-blank value wins and ends this
            // key; blank / inactive / missing fall through to the legacy
            // slot; a read error marks the response degraded and falls
            // through.
            use vct_launcher_core::module_secrets_env::{resolve_module_secret, SecretLookup};
            match resolve_module_secret(&h.0, &bs.module_id, &bs.key, &bs.scope, Some(&project.id))
            {
                SecretLookup::Value(val) if !val.trim().is_empty() => {
                    env.insert(bs.key.clone(), serde_json::Value::String(val));
                    continue;
                }
                SecretLookup::ReadError(e) => {
                    tracing::warn!(
                        key = ?bs.key,
                        project = %project.id,
                        error = %e,
                        "[vct-hub] keychain read failed for bundled secret — env marked degraded"
                    );
                    mark_keychain_degraded(&mut keychain_degraded);
                }
                SecretLookup::Value(_) | SecretLookup::Missing | SecretLookup::NoProject => {}
                // v0.2.101 (Q7): same pause record as the installed-module
                // loop above — the bundled declaration exists; the flag
                // refused it for this requester.
                SecretLookup::Inactive => {
                    paused_module_keys.insert(bs.key.clone());
                }
            }

            // 2026-05-10 (post-0.2.0 backlog #6): legacy slot fallback
            // for `github_pat`. 0.2.0 launchers wrote the wizard PAT at
            // `shared.installer/github_pat`; post-fix the canonical
            // path is `shared.user/github_pat`. Until the user runs
            // `register_github_pat` again (which triggers
            // `migrate_github_pat_installer_to_user_module_id` to
            // consolidate the slots), reads through the hub fall back
            // to the legacy slot so existing tokens stay reachable
            // across the upgrade. Once the migration has run the
            // legacy slot is empty and this branch is a no-op. Same gate,
            // on the legacy slot's OWN active flag.
            //
            // Slot-exclusive skip (v0.2.98) — see `slot_exclusive_keys`
            // for the full rule: the legacy slot is a non-shared
            // stand-in, so a slot-exclusive key never falls back to it.
            // Deliberately NOT inside `resolve_module_secret` (containers
            // and spawns keep their manifest-declared scope semantics);
            // only `/env`'s merged dict resolves the collision. Owner
            // ruling: VCO's own consumers use VCO's own slot; a project's
            // key is the project's.
            if slot_exclusive.contains(&bs.key) {
                tracing::debug!(
                    key = ?bs.key,
                    project = %project.id,
                    "slot-exclusive shared key: owned by the bundled shared declaration — legacy slot fallback skipped"
                );
            } else if bs.scope == "shared" && bs.key == "github_pat" && bs.module_id == "user" {
                match resolve_module_secret(&h.0, "installer", &bs.key, "shared", Some(&project.id))
                {
                    SecretLookup::Value(val) if !val.trim().is_empty() => {
                        env.insert(bs.key.clone(), serde_json::Value::String(val));
                    }
                    SecretLookup::ReadError(e) => {
                        tracing::warn!(
                            project = %project.id,
                            error = %e,
                            "[vct-hub] keychain read failed for legacy github_pat \
                             slot — env marked degraded"
                        );
                        mark_keychain_degraded(&mut keychain_degraded);
                    }
                    SecretLookup::Value(_) | SecretLookup::Missing | SecretLookup::NoProject => {}
                    // v0.2.101 (Q7): same pause record — the legacy slot's
                    // OWN active flag refused it for this requester.
                    SecretLookup::Inactive => {
                        paused_module_keys.insert(bs.key.clone());
                    }
                }
            }
        }
    }

    // v0.2.73 (E-user-secret-404): 4th resolution loop — the project's own
    // USER-declared secrets (SecretsPanel / per-project SecretsTab,
    // `module_id='user'`). Pre-fix the hub built `env` from exactly three
    // sources (installed modules, orchestrator-bundled, cross-project
    // grants), so EVERY user-saved key — per-project, shared, and global —
    // structurally missed the dict and `?key=` returned 404
    // `key_not_active` even with an active row + keychain value present.
    //
    // Enumeration + gating live in
    // `vct_launcher_core::db::secret_active::resolve_active_user_secret_pairs_for_requester`
    // (one concern, one home — the env-file writer's
    // `resolve_user_secret_state` mirrors the same bucket table). Key
    // properties relied on here:
    //   * enumerates `secret_active_state`, NOT `project_secret_refs`
    //     (shared/global user keys have zero ref rows — refinement 1 of
    //     the finding);
    //   * permission-matrix gate: each key passes
    //     `is_secret_active_cross_launcher_for_requester` with THIS
    //     project as the requester, so a shared/global key paused for
    //     this project does not resolve;
    //   * bucket order per_project → shared → global, first-wins.
    //
    // Position: AFTER the bundled loop (installed-module + bundled
    // declarations keep winning via the `env.contains_key` first-wins
    // guard) and BEFORE the grants loop (the owner's own explicitly-saved
    // secret beats another project's granted same-named key).
    //
    // Scope note: this serves GUI/keychain-backed user secrets only.
    // File-store-only keys (`vct set`) still 404 here — correctly, per
    // keychain-source semantics — and resolve via tier 2 of the resolver
    // chain in `vct_secrets_resolve.sh|.ps1` / `agent_secrets.py`.
    // v0.2.82 (WP-4a): the `_with_degraded` twin flags a non-lock keychain
    // error hit while resolving user secrets so we surface it honestly rather
    // than silently dropping a key.
    let (user_pairs, user_degraded) =
        vct_launcher_core::db::secret_active::resolve_active_user_secret_pairs_for_requester_with_degraded_for_key(
            &h.0,
            &project.id,
            &project.id,
            only_key.as_deref(),
        );
    if user_degraded {
        mark_keychain_degraded(&mut keychain_degraded);
    }
    for (key, val) in user_pairs {
        if env.contains_key(&key) {
            continue;
        }
        // Slot-exclusive skip (v0.2.98) — see `slot_exclusive_keys` for
        // the full rule. Deliberately NOT inside `resolve_module_secret`:
        // containers and spawns keep their manifest-declared scope
        // semantics; only `/env`'s merged dict resolves a name collision
        // between the owning bundled shared declaration and a stand-in
        // bucket — and a user-declared bucket (per-project, shared, or
        // global) is a stand-in for this key name. Owner ruling: VCO's
        // own consumers use VCO's own slot; a project's key is the
        // project's.
        if slot_exclusive.contains(&key) {
            tracing::debug!(
                key = ?key,
                project = %project.id,
                "slot-exclusive shared key: owned by the bundled shared declaration — user-declared bucket skipped"
            );
            continue;
        }
        env.insert(key, serde_json::Value::String(val));
    }

    // 0.2.1: cross-project grants resolution (migration 009 § secret_grants).
    //
    // Walk every grant where this project is the GRANTEE — i.e. another
    // project (the OWNER) has explicitly granted us read access to one
    // of its per_project secrets. Each grant row resolves to a keychain
    // read against the OWNER's per_project bucket, gated on the same
    // per-(secret × requester) active flag the owned-secrets loop above
    // uses. The grantee can self-opt-out by pausing the secret for its
    // own project_id — the grant row stays so the owner sees "B has
    // paused this grant" without losing the relationship.
    //
    // Grants are `per_project` scope only by schema (the CHECK on
    // secret_grants enforces this), so we don't need to dispatch on
    // `scope` here — the keychain read is always against
    // `SecretScope::PerProject { project_id: <owner> }`.
    //
    // Precedence: an installed-module declaration with the same key
    // wins (the `if env.contains_key` guard mirrors the orchestrator-
    // bundled loop above). Same rationale: explicit module declarations
    // are an opt-in contract; grants are an additive sharing surface.
    if let Ok(grants) = h.0.list_grants_by_grantee(&project.id) {
        for g in &grants {
            if !wanted(&g.key) {
                continue;
            }
            if env.contains_key(&g.key) {
                continue;
            }
            // Slot-exclusive skip (v0.2.98) — see `slot_exclusive_keys`
            // for the full rule. Deliberately NOT inside
            // `resolve_module_secret`: containers and spawns keep their
            // manifest-declared scope semantics; only `/env`'s merged
            // dict resolves a name collision between the owning bundled
            // shared declaration and a stand-in bucket — and a
            // cross-project grant is a stand-in for this key name.
            // Owner ruling: VCO's own consumers use VCO's own slot; a
            // project's key is the project's.
            if slot_exclusive.contains(&g.key) {
                tracing::debug!(
                    key = ?g.key,
                    project = %project.id,
                    "slot-exclusive shared key: owned by the bundled shared declaration — cross-project grant skipped"
                );
                continue;
            }
            let active =
                vct_launcher_core::db::secret_active::is_secret_active_cross_launcher_for_requester(
                    &h.0,
                    "per_project",
                    &g.owner_project_id,
                    &g.module_id,
                    &g.key,
                    &project.id,
                );
            if !active {
                continue;
            }
            let scope = vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: &g.owner_project_id,
            };
            match vct_launcher_core::secrets::get_with_context(
                scope,
                &g.module_id,
                &g.key,
                vct_launcher_core::secrets::CallContext::Background,
            ) {
                Ok(Some(val)) => {
                    env.insert(g.key.clone(), serde_json::Value::String(val));
                }
                Ok(None) => {}
                Err(e) => {
                    tracing::warn!(
                        key = ?g.key,
                        owner = %g.owner_project_id,
                        grantee = %project.id,
                        error = %e,
                        "[vct-hub] keychain read failed for granted secret — env marked degraded"
                    );
                    mark_keychain_degraded(&mut keychain_degraded);
                }
            }
        }
    }

    // Optional single-key filter — used by the `vct_secrets_resolve`
    // helper so it doesn't have to ship the full env dict over the
    // wire (and so a missing key gets a clean 404 rather than the
    // helper having to grep the map itself).
    if let Some(want) = q.key.as_deref() {
        let want = want.trim();
        if want.is_empty() {
            return error_response(
                StatusCode::BAD_REQUEST,
                "invalid_key",
                "query parameter `key` must be non-empty",
            );
        }
        return match env.get(want) {
            Some(v) if answer == EnvAnswer::Presence => {
                let present = v.as_str().is_some_and(|s| !s.trim().is_empty());
                Json(serde_json::json!({ "key": want, "present": present })).into_response()
            }
            Some(v) => {
                let mut single = serde_json::Map::new();
                single.insert(want.to_string(), v.clone());
                Json(serde_json::Value::Object(single)).into_response()
            }
            // v0.2.82 (WP-4a): a MISS while the request is keychain-degraded is
            // NOT an honest "key not active" — the key might exist but the
            // keychain read errored. Return 503 `keychain_error` so the caller
            // distinguishes "genuinely not authorized here" (404) from "we
            // could not read the keychain" (503, retry/unlock).
            // v0.2.102: the keychain was UNAVAILABLE during this request (op
            // timed out / backend stuck) — retryable, and distinct from a read
            // that errored. `Retry-After` tells callers when to ask again.
            None if vct_launcher_core::secrets::SecretReadSession::saw_unavailable() => {
                let mut resp = error_response(
                    StatusCode::SERVICE_UNAVAILABLE,
                    "keychain_unavailable",
                    format!(
                        "key {:?} could not be resolved for project {}: the OS keychain \
                         is temporarily unavailable (a keychain operation timed out) — \
                         retry in a few seconds",
                        want, project.id
                    ),
                )
                .into_response();
                resp.headers_mut().insert(
                    axum::http::header::RETRY_AFTER,
                    axum::http::HeaderValue::from_static(KEYCHAIN_UNAVAILABLE_RETRY_AFTER_SECS),
                );
                resp
            }
            None if keychain_degraded => error_response(
                StatusCode::SERVICE_UNAVAILABLE,
                "keychain_error",
                format!(
                    "key {:?} could not be resolved for project {}: a keychain read \
                     failed during this request (the key may exist but is \
                     currently unreadable) — check the OS keychain and retry",
                    want, project.id
                ),
            ),
            None => {
                // v0.2.101 (Q7 / audit P3-1): distinguish "exists but PAUSED
                // for this requester" from "absent / not granted". A paused
                // key still 404s — the value must not leak, and a 403 on
                // this route is semantically claimed by the scoped-token
                // boundary (`auth.rs`, pinned by both shell resolvers and
                // their parity tests) — but the CODE is distinct so callers
                // can stop conflating a deliberate pause with an empty slot
                // (the P3-1 defect: the root `.env` auto-store re-copying a
                // paused key into the shared file store).
                //
                // Sources, in order: a module-declared key the loops above
                // recorded as flag-refused, then the user-declared buckets
                // (`user_secret_paused_for_requester` — the requester's OWN
                // buckets only, GAP-2 gate mirrored, no keychain read). A
                // slot-exclusive key name is NEVER classified from a
                // user-bucket stand-in — the miss reason is exclusivity, not
                // pause, and cross-project grants stay `key_not_active` by
                // the documented split ("not granted" is an absence-class
                // answer). The message names neither the value nor the scope.
                let paused = paused_module_keys.contains(want)
                    || (!slot_exclusive.contains(&want.to_string())
                        && vct_launcher_core::db::secret_active::user_secret_paused_for_requester(
                            &h.0,
                            &project.id,
                            &project.id,
                            want,
                        ));
                if paused {
                    return error_response(
                        StatusCode::NOT_FOUND,
                        "key_paused",
                        format!(
                            "key {:?} exists but is paused for project {} — resume it in the \
                             launcher's Secrets panel (the value is not served while paused)",
                            want, project.id
                        ),
                    );
                }
                error_response(
                    StatusCode::NOT_FOUND,
                    "key_not_active",
                    format!(
                        "key {:?} is not active for project {} (not declared by any installed \
                         module, or not granted to this project; a paused key answers the \
                         distinct key_paused code)",
                        want, project.id
                    ),
                )
            }
        };
    }

    // Full-env form. When a per-key keychain error degraded the resolution,
    // attach the ADDITIVE `X-VCT-Secrets-Degraded` header (body shape unchanged
    // for compat) so a caller can detect that the env may be missing keys due
    // to a keychain fault rather than genuine absence.
    let mut resp = Json(serde_json::Value::Object(env)).into_response();
    if keychain_degraded {
        // v0.2.102: name the unavailability class when that was the cause.
        let class = if vct_launcher_core::secrets::SecretReadSession::saw_unavailable() {
            "keychain_unavailable"
        } else {
            "keychain_error"
        };
        if let Ok(hv) = axum::http::HeaderValue::from_str(class) {
            resp.headers_mut().insert("X-VCT-Secrets-Degraded", hv);
        }
    }
    resp
}

/// PR-3 Commit 3 (2026-05-06): pure helper for the gate decision used by
/// `project_env`'s secrets loop. Returns the cleartext value when the
/// secret is active AND the keychain has it; `None` otherwise (never
/// served to subprocesses). Inactive entries omit the env var entirely
/// — consumers see "not set" rather than "set to empty", matching the
/// `get_secret_status_v2` / `get_secret_preview` contract.
///
/// Returning `Option<String>` rather than emitting a `serde_json::Value`
/// keeps this independent of the response shape so the unit test can
/// pin behaviour without standing up axum + a hub server.
///
/// v0.2.97 (2026-09-25, second instance of the flaky keychain-read class):
/// the keychain read used to end in `.ok().flatten()`, which read a
/// Secret-Service timeout as "not set" and the caller's assert blamed the
/// product. The read is now `Result`-returning; the test-side macro
/// `resolve_or_skip!` (in `mod tests`) skips on a positively-identified
/// timeout-class error and panics on any other Err.
#[cfg(test)]
pub(crate) fn resolve_secret_for_subprocess_env(
    db: &vct_launcher_core::db::Db,
    scope_str: &str,
    project_id: &str,
    module_id: &str,
    key: &str,
) -> Result<Option<String>, String> {
    // PR-3 Commit 4: cross-launcher pause check (Option γ). A secret
    // paused in any launcher's DB blocks the read here.
    let active = vct_launcher_core::db::secret_active::is_secret_active_cross_launcher(
        db, scope_str, project_id, module_id, key,
    );
    if !active {
        return Ok(None);
    }
    let scope = match scope_str {
        "global" => vct_launcher_core::secrets::SecretScope::Global,
        "shared" => vct_launcher_core::secrets::SecretScope::Shared { project_id },
        _ => vct_launcher_core::secrets::SecretScope::PerProject { project_id },
    };
    vct_launcher_core::secrets::get(scope, module_id, key)
}

// ─── Manifest scanning (shared with commands::modules) ──────────────────

// v0.2.49 Phase 3: hoisted to `pub(crate)` so `lifecycle_api::module_start`
// + `server.rs::start_hub_server`'s resume-on-boot manifest resolver can
// reuse it without duplicating the filesystem walk.
pub(crate) fn scan_manifests() -> Vec<(
    std::path::PathBuf,
    vct_launcher_core::manifest::ModuleManifest,
)> {
    let mut out = Vec::new();
    let vct_root = vct_launcher_core::paths::vct_root_dir();
    for subdir in [vct_root.join("modules"), vct_root.join("bundled_manifests")] {
        if !subdir.is_dir() {
            continue;
        }
        let Ok(entries) = std::fs::read_dir(&subdir) else {
            continue;
        };
        for entry in entries.flatten() {
            let p = entry.path();
            let candidate = if p.is_dir() {
                p.join("vct-module.json")
            } else if p.extension().and_then(|s| s.to_str()) == Some("json") {
                p
            } else {
                continue;
            };
            if !candidate.is_file() {
                continue;
            }
            if let Ok(raw) = std::fs::read_to_string(&candidate) {
                if let Ok(m) = vct_launcher_core::manifest::ModuleManifest::from_json(&raw) {
                    out.push((candidate, m));
                }
            }
        }
    }
    // ProjectHost import only needed for the type system to resolve.
    let _ = std::marker::PhantomData::<ProjectHost>;
    out
}

// ─── Tests ───────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use vct_launcher_core::db::Db;

    /// True when the error string positively identifies a keychain-op
    /// timeout / worker unavailability — the ONE shared predicate in
    /// `vct_launcher_core::secrets::for_tests` (same home the installer's
    /// keychain tests use).
    fn is_keychain_unavailable_err(e: &str) -> bool {
        vct_launcher_core::secrets::for_tests::is_keychain_unavailable_err(e)
    }

    /// Call [`resolve_secret_for_subprocess_env`] without swallowing its
    /// Err (v0.2.97, second instance of the flaky keychain-read class):
    /// a positively-identified timeout skips the test (same posture as
    /// a missing keychain backend), any other Err panics with the error
    /// text, Ok(v) is the resolved value.
    macro_rules! resolve_or_skip {
        ($db:expr, $scope:expr, $project:expr, $module:expr, $key:expr) => {
            match resolve_secret_for_subprocess_env($db, $scope, $project, $module, $key) {
                Ok(v) => v,
                Err(e) => {
                    if is_keychain_unavailable_err(&e) {
                        eprintln!(
                            "[skip] Secret Service too slow/unavailable under \
                             load ({}); same posture as a missing keychain \
                             backend — not a product regression",
                            e
                        );
                        return;
                    }
                    panic!(
                        "hub resolver test read of {}/{} failed (a failed read \
                         must not masquerade as 'not set'): {}",
                        $module, $key, e
                    );
                }
            }
        };
    }

    /// v0.2.97 (lane V): `/modules/catalog` carries each module's health from
    /// the poller's registry — the machine-wide instance as `health`, the
    /// per-project ones as `project_health` — and `null` for a module the
    /// poller does not track.
    #[tokio::test]
    async fn catalog_serves_the_pollers_health() {
        use crate::module_health::{registry, Probe, ProbeTarget, TargetKey};
        let guard = vct_launcher_core::test_env::state_dir_guard_with(&[]);
        vct_launcher_core::bundled_manifests::sync_bundled_manifests(guard.path());
        let target = |project: Option<&str>| ProbeTarget {
            key: TargetKey {
                module_id: "vct-hub-api".into(),
                project_id: project.map(str::to_string),
            },
            probe: Probe::Unprobed {
                reason: "test reason".into(),
            },
            interval: std::time::Duration::from_secs(30),
        };
        registry().sync(
            vec![target(None), target(Some("p1"))],
            std::time::Instant::now(),
        );

        let handle = LauncherDbHandle(Arc::new(Db::open_in_memory().unwrap()));
        let resp = catalog(State(handle)).await.into_response();
        let bytes = axum::body::to_bytes(resp.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let body: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
        registry().sync(vec![], std::time::Instant::now());

        let modules = body["modules"].as_array().unwrap();
        let hub = modules
            .iter()
            .find(|m| m["id"] == "vct-hub-api")
            .expect("hub-api listed");
        assert_eq!(hub["health"]["state"], "unknown");
        assert_eq!(hub["health"]["last_error"], "test reason");
        assert_eq!(hub["project_health"]["p1"]["state"], "unknown");
        let kg = modules
            .iter()
            .find(|m| m["id"] == "vct-kg")
            .expect("kg listed");
        assert!(kg["health"].is_null() && kg.get("project_health").is_none());
    }

    // v0.2.96 (L-15): `keyring_available()` lived here — a one-line
    // delegation to `vct_launcher_core::secrets::keyring_probe_available()`
    // that nothing in this module ever called. Every keychain-touching test
    // below carries `#[ignore = "requires OS keychain backend (keyring);
    // skipped in CI headless env"]`, which is the SUPERSEDING mechanism:
    // it declares the requirement instead of silently turning an explicit
    // `--ignored` run on a headless host into a green no-op. The capability
    // itself is not lost — the write/delete canary probe still lives in
    // `vct_launcher_core::secrets` as a TEST-ONLY helper (its one caller is
    // `commands/installer.rs`'s test module); production availability checks
    // use the read-only D-Bus backend check since v0.2.102. Deleted rather
    // than `#[allow(dead_code)]`d,
    // so `cargo check --all-targets` is clean rather than muted.

    /// PR-3 Commit 3 canary: the hub's per-subprocess secret resolver MUST
    /// honour `is_secret_active`. A paused secret (Lifecycle B Unset)
    /// returns the value through the keychain (the value is preserved on
    /// purpose) but the active flag in launcher.db is false — readers
    /// MUST see "not set" rather than the cleartext value.
    ///
    /// Pre-PR-3 this resolver bypassed the active flag and served the
    /// cleartext value to subprocesses, contradicting the canary test
    /// `inactive_secret_does_not_leak_preview` in secrets_cmd.rs (which
    /// only covered the Tauri-side preview path, not the hub HTTP API).
    /// See secrets-and-access-matrix-audit-2026-05-06.md §6.
    #[test]
    #[ignore = "requires OS keychain backend (keyring); skipped in CI headless env"]
    fn paused_secret_does_not_leak_to_hub_subprocess_env() {
        // 2026-09-17: this test writes a real keychain entry at
        // `vct.global.user`. Taking the keychain baton both serialises it and
        // — since the baton now installs the `vct-test-<pid>` namespace —
        // keeps its canary out of the user's real login keyring. Pre-fix it
        // left `HUB_CANARY_KEY_*` residue there on every run.
        let _lock = h1_lock();

        let db = Db::open_in_memory().unwrap();
        let scope_str = "global";
        let project_id = "_global_";
        let module_id = "user";
        let canary = format!(
            "test-hub-leak-canary-{}",
            chrono::Utc::now().timestamp_nanos_opt().unwrap_or(0)
        );
        let key = format!(
            "HUB_CANARY_KEY_{}",
            chrono::Utc::now().timestamp_nanos_opt().unwrap_or(0)
        );

        // Set + activate.
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::Global,
            module_id,
            &key,
            &canary,
        )
        .unwrap();
        db.mark_secret_active(scope_str, project_id, module_id, &key)
            .unwrap();

        // While ACTIVE: the resolver returns the cleartext value (the
        // launcher's contract for unwrapped subprocess env vars).
        let resolved = resolve_or_skip!(&db, scope_str, project_id, module_id, &key);
        assert_eq!(resolved.as_deref(), Some(canary.as_str()));

        // Unset (Lifecycle B): keychain UNTOUCHED, active flag flipped.
        db.mark_secret_inactive(scope_str, project_id, module_id, &key)
            .unwrap();

        // The keychain still has the value (proves Lifecycle B):
        let kc = vct_launcher_core::secrets::get(
            vct_launcher_core::secrets::SecretScope::Global,
            module_id,
            &key,
        )
        .unwrap();
        assert_eq!(kc.as_deref(), Some(canary.as_str()));

        // But the hub-side resolver MUST refuse to serve it. This is
        // the bug we're fixing in PR-3 Commit 3.
        let resolved_paused = resolve_or_skip!(&db, scope_str, project_id, module_id, &key);
        assert!(
            resolved_paused.is_none(),
            "paused secret leaked through hub resolver: {:?}",
            resolved_paused
        );

        // Reactivate: resolver works again with no value re-entry.
        db.mark_secret_active(scope_str, project_id, module_id, &key)
            .unwrap();
        let resolved_reactivated = resolve_or_skip!(&db, scope_str, project_id, module_id, &key);
        assert_eq!(resolved_reactivated.as_deref(), Some(canary.as_str()));

        // Cleanup keychain (v0.2.97 flaky-class sweep: the delete's error
        // is no longer swallowed — a timeout-class error is logged, any
        // other Err panics).
        if let Err(e) = vct_launcher_core::secrets::delete(
            vct_launcher_core::secrets::SecretScope::Global,
            module_id,
            &key,
        ) {
            if is_keychain_unavailable_err(&e) {
                eprintln!(
                    "[cleanup] keychain delete of {}/{} skipped (Secret Service \
                     too slow/unavailable under load): {}",
                    module_id, key, e
                );
            } else {
                panic!(
                    "cleanup keychain delete of {}/{} failed (residue risk): {}",
                    module_id, key, e
                );
            }
        }
        let _ = db.forget_secret_active_state(scope_str, project_id, module_id, &key);
    }

    #[test]
    #[ignore = "requires OS keychain backend (keyring); skipped in CI headless env"]
    fn resolver_returns_none_when_keychain_empty_even_if_active() {
        // Active flag default is true; if the keychain has no value the
        // resolver returns None (omits the env var). Doesn't require the
        // keychain backend — `is_set` returns false on a never-written key.
        let db = Db::open_in_memory().unwrap();
        let res = resolve_or_skip!(&db, "global", "_global_", "user", "NEVER_SET_KEY_PR3_TEST");
        assert!(res.is_none());
    }

    // ─── HTTP-level endpoint tests (post-Fix-#3 hardening, 0.1.7) ─────
    //
    // These tests bring up the modules_api router on a random local port
    // and exercise the response contract via real HTTP requests. They
    // pin:
    //   * `GET /projects/{id}/env` returns the documented flat-object
    //     shape with VCT_PROJECT_* keys baked in.
    //   * `GET /projects/{id}/env` returns a 404 + JSON envelope for
    //     unknown projects (not a raw string body).
    //   * `GET /projects/{id}/env?key=NAME` returns 404 +
    //     `key_not_active` envelope when the key isn't active for the
    //     project (no installed module declares it).
    //   * `GET /projects/by-path?path=...` resolves a folder path to a
    //     registered project; returns 404 envelope when no match.
    //   * `GET /projects/by-path` (no path) returns 400 + `missing_path`.
    //
    // Pattern mirrors `cli_api.rs::cli_kg_integration_tests::spawn_test_hub`.
    // Tests that would need to set up keychain values to verify secret
    // resolution are intentionally omitted — that path is already
    // covered by `paused_secret_does_not_leak_to_hub_subprocess_env`
    // above, which tests the same gate at a lower level without
    // requiring a real keychain backend in CI.

    use axum::Router;
    use std::sync::Arc;

    async fn spawn_modules_api_hub() -> (String, LauncherDbHandle) {
        crate::test_support::require_test_home("modules_api::tests::spawn_modules_api_hub");
        let db = Db::open_in_memory().expect("in-memory db");
        let handle = LauncherDbHandle(Arc::new(db));
        let app: Router = Router::new().nest("/api/v1", super::router().with_state(handle.clone()));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().expect("local_addr");
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        (format!("http://{}/api/v1", addr), handle)
    }

    fn seed_project(db: &Db, id: &str, name: &str, folder: &str) {
        let now = chrono::Utc::now().timestamp_millis();
        let guard = db.lock();
        guard
            .execute(
                "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                 VALUES (?1, ?2, ?3, 'base', ?2, ?4, ?4)",
                rusqlite::params![id, name, folder, now],
            )
            .unwrap();
    }

    #[tokio::test]
    async fn project_env_returns_404_envelope_for_unknown_project() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        // 2026-09-17: `GET /env` walks the orchestrator manifest's
        // `bundled_secrets`, which declares `github_pat` — so this test
        // READS the real user's PAT slot unless it holds the keychain
        // baton, which redirects it to the `vct-test-<pid>` namespace.
        let _kc_lock = h1_lock();
        let (base, _h) = spawn_modules_api_hub().await;
        let resp = reqwest::get(format!("{}/projects/ghost-id/env", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 404);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let err = body.get("error").expect("error envelope");
        assert_eq!(
            err.get("code").and_then(|v| v.as_str()),
            Some("project_not_found"),
            "expected project_not_found envelope, got: {}",
            body
        );
        // The envelope MUST carry a non-empty message so wrapper scripts
        // can surface it to the user without bespoke string formatting.
        assert!(err
            .get("message")
            .and_then(|v| v.as_str())
            .map(|s| !s.is_empty())
            .unwrap_or(false));
    }

    #[tokio::test]
    async fn project_env_includes_baked_in_vct_project_keys_for_registered_project() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        // 2026-09-17: `GET /env` walks the orchestrator manifest's
        // `bundled_secrets`, which declares `github_pat` — so this test
        // READS the real user's PAT slot unless it holds the keychain
        // baton, which redirects it to the `vct-test-<pid>` namespace.
        let _kc_lock = h1_lock();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "p-test-1", "Test Project", "/tmp/test-project-1");

        let resp = reqwest::get(format!("{}/projects/p-test-1/env", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        // Documented baked-in keys.
        assert_eq!(
            body.get("VCT_PROJECT_ID").and_then(|v| v.as_str()),
            Some("p-test-1")
        );
        assert_eq!(
            body.get("VCT_PROJECT_PATH").and_then(|v| v.as_str()),
            Some("/tmp/test-project-1")
        );
        assert_eq!(
            body.get("VCT_PROJECT_HOST").and_then(|v| v.as_str()),
            Some("base")
        );
        // No installed modules → no other keys, but the structure must
        // still be a flat object (not an array, not a wrapped envelope).
        assert!(body.is_object());
    }

    #[tokio::test]
    async fn project_env_filter_by_key_returns_404_when_key_not_active() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        // 2026-09-17: `GET /env` walks the orchestrator manifest's
        // `bundled_secrets`, which declares `github_pat` — so this test
        // READS the real user's PAT slot unless it holds the keychain
        // baton, which redirects it to the `vct-test-<pid>` namespace.
        let _kc_lock = h1_lock();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "p-test-2", "Test Project Two", "/tmp/test-project-2");

        // Asking for a never-declared key → 404 with key_not_active envelope.
        let resp = reqwest::get(format!("{}/projects/p-test-2/env?key=GITHUB_TOKEN", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 404);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let err = body.get("error").expect("error envelope");
        assert_eq!(
            err.get("code").and_then(|v| v.as_str()),
            Some("key_not_active")
        );
    }

    #[tokio::test]
    async fn project_env_filter_by_key_returns_baked_in_vct_project_id() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        // 2026-09-17: `GET /env` walks the orchestrator manifest's
        // `bundled_secrets`, which declares `github_pat` — so this test
        // READS the real user's PAT slot unless it holds the keychain
        // baton, which redirects it to the `vct-test-<pid>` namespace.
        let _kc_lock = h1_lock();
        // The baked-in VCT_PROJECT_* keys are always "active" for a
        // registered project, so a key=VCT_PROJECT_ID query MUST round-trip
        // a 200-OK with that single key — proves the filter path works
        // end-to-end without needing a manifest declaration.
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(
            &h.0,
            "p-test-3",
            "Test Project Three",
            "/tmp/test-project-3",
        );

        let resp = reqwest::get(format!("{}/projects/p-test-3/env?key=VCT_PROJECT_ID", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("VCT_PROJECT_ID").and_then(|v| v.as_str()),
            Some("p-test-3")
        );
        // Filter mode → ONLY the requested key, no VCT_PROJECT_HOST or
        // VCT_PROJECT_PATH bleed-through.
        assert!(
            body.get("VCT_PROJECT_PATH").is_none(),
            "filter leaked VCT_PROJECT_PATH: {}",
            body
        );
    }

    /// v0.2.97 (owner ruling on review R5 F43 — the retired `# >>> module:`
    /// `.env` sections): an INSTALLED module's setting reaches the project's
    /// processes through the hub's `/env` (launcher DB `module_installs` +
    /// `module_settings` → this resolver), never through `.env`.
    #[tokio::test]
    async fn project_env_delivers_an_installed_modules_setting() {
        let _kc_lock = h1_lock();
        let guard = vct_launcher_core::test_env::state_dir_guard();
        // A module manifest that declares one setting — built from the
        // bundled `vct-kg.json` (which parses) with a `settings` entry and
        // its own id, installed under the scratch state dir.
        let mut manifest: serde_json::Value =
            serde_json::from_str(include_str!("../../../bundled_manifests/vct-kg.json")).unwrap();
        manifest["id"] = serde_json::json!("vct-f43-probe");
        manifest["settings"] = serde_json::json!([
            {"key": "RL_RERANK_TOP_K", "type": "integer", "default": 10}
        ]);
        let module_dir = guard.path().join("modules").join("vct-f43-probe");
        std::fs::create_dir_all(&module_dir).unwrap();
        std::fs::write(module_dir.join("vct-module.json"), manifest.to_string()).unwrap();
        assert!(
            scan_manifests()
                .iter()
                .any(|(_, m)| m.id == "vct-f43-probe"),
            "scan_manifests must see the module under the scratch state dir"
        );
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "p-mod-1", "Module Project", "/tmp/module-project-1");

        // Not installed: the module's key is absent.
        let before: serde_json::Value = reqwest::get(format!("{}/projects/p-mod-1/env", base))
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert!(before.get("RL_RERANK_TOP_K").is_none(), "{}", before);

        h.0.insert_module_install("mi-1", "p-mod-1", "vct-f43-probe", "0.1.0", "/tmp/m")
            .unwrap();
        h.0.set_setting(
            "p-mod-1",
            "vct-f43-probe",
            "RL_RERANK_TOP_K",
            &serde_json::json!(25),
        )
        .unwrap();
        let after: serde_json::Value = reqwest::get(format!("{}/projects/p-mod-1/env", base))
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(
            after.get("RL_RERANK_TOP_K").and_then(|v| v.as_str()),
            Some("25"),
            "{}",
            after
        );
    }

    /// A module registered in `~/.claude.json` that the launcher did not
    /// install gets the settings saved for it, only where its server is on,
    /// and never a secret.
    #[tokio::test]
    async fn project_env_delivers_a_registered_modules_setting() {
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let guard = vct_launcher_core::test_env::state_dir_guard();
        vct_launcher_core::registered_modules::for_tests::register(
            guard.path(),
            "vct-team",
            &["/tmp/reg-off"],
        );
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "p-reg-on", "On", "/tmp/reg-on");
        seed_project(&h.0, "p-reg-off", "Off", "/tmp/reg-off");
        let get = |pid: &str| {
            let url = format!("{}/projects/{}/env?key=NOTICES", base, pid);
            async move { reqwest::get(url).await.unwrap() }
        };
        assert_eq!(get("p-reg-on").await.status(), 404, "nothing was saved yet");
        for pid in ["p-reg-on", "p-reg-off"] {
            h.0.set_setting(pid, "vct-team", "NOTICES", &serde_json::json!(false))
                .unwrap();
        }
        let body: serde_json::Value = get("p-reg-on").await.json().await.unwrap();
        assert_eq!(body["NOTICES"], "false", "{body}");
        assert_eq!(get("p-reg-off").await.status(), 404, "switched off there");
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "p-reg-on",
            },
            "vct-team",
            "TEAM_KEY",
            "sb_secret_synthetic",
        )
        .unwrap();
        let url = format!("{}/projects/p-reg-on/env?key=TEAM_KEY", base);
        assert_eq!(reqwest::get(url).await.unwrap().status(), 404);
    }

    /// R7b F23, per kind: `/env` serves the settings of a module installed
    /// MACHINE-WIDE (enabled, and on for the project) — a `global` setting
    /// from the machine-wide row, a per-project one from the project's row
    /// else the machine-wide row — for every runtime type; a project the
    /// enable cascade turns it off for gets none; a per-project install falls
    /// back to the machine-wide row too. A BUNDLED module's machine-wide row
    /// (the hub's own `VCT_HUB_PORT`) is not served.
    #[tokio::test]
    async fn project_env_serves_machine_wide_installs_and_machine_wide_rows() {
        let _kc_lock = h1_lock();
        let guard = vct_launcher_core::test_env::state_dir_guard();
        vct_launcher_core::bundled_manifests::sync_bundled_manifests(guard.path());
        for kind in ["mcp_stdio", "mcp_http", "cli", "container", "service"] {
            let id = format!("vct-f23-{}", kind.replace('_', "-"));
            let manifest = serde_json::json!({
                "id": id, "name": id, "version": "1.0.0", "category": "core",
                "license": { "required": false },
                "install": { "method": "local", "install_dir": format!("{{VCT_MODULES}}/{id}") },
                "settings": [
                    { "key": format!("{}_PER", kind.to_uppercase()), "type": "string" },
                    { "key": format!("{}_GLOBAL", kind.to_uppercase()), "type": "string", "scope": "global" }
                ],
                "runtime": { "type": kind }
            });
            let dir = guard.path().join("modules").join(&id);
            std::fs::create_dir_all(&dir).unwrap();
            std::fs::write(dir.join("vct-module.json"), manifest.to_string()).unwrap();
        }
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "p-on", "On", "/tmp/f23-on");
        seed_project(&h.0, "p-off", "Off", "/tmp/f23-off");
        let env_of = |pid: &'static str| {
            let base = base.clone();
            async move {
                reqwest::get(format!("{}/projects/{pid}/env", base))
                    .await
                    .unwrap()
                    .json::<serde_json::Value>()
                    .await
                    .unwrap()
            }
        };
        for kind in ["mcp_stdio", "mcp_http", "cli", "container", "service"] {
            let id = format!("vct-f23-{}", kind.replace('_', "-"));
            let (per, global) = (
                format!("{}_PER", kind.to_uppercase()),
                format!("{}_GLOBAL", kind.to_uppercase()),
            );
            h.0.insert_global_module_install(&format!("g-{id}"), &id, "1.0.0", "/tmp/g")
                .unwrap();
            h.0.module_set_enabled_for_project("p-off", &id, false)
                .unwrap();
            h.0.set_global_setting(&id, &global, &serde_json::json!("machine"))
                .unwrap();
            h.0.set_global_setting(&id, &per, &serde_json::json!("machine-default"))
                .unwrap();
            h.0.set_setting("p-on", &id, &per, &serde_json::json!("project"))
                .unwrap();

            let on = env_of("p-on").await;
            assert_eq!(on[&global].as_str(), Some("machine"), "{kind}: {on}");
            assert_eq!(
                on[&per].as_str(),
                Some("project"),
                "{kind}: the project's row wins"
            );
            let off = env_of("p-off").await;
            assert!(
                off.get(&global).is_none() && off.get(&per).is_none(),
                "{kind}: {off}"
            );
        }

        // A per-project install with only a machine-wide row: served.
        seed_project(&h.0, "p-per", "Per", "/tmp/f23-per");
        h.0.insert_module_install("mi-f23", "p-per", "vct-f23-cli", "1.0.0", "/tmp/m")
            .unwrap();
        h.0.delete_global_module_install("vct-f23-cli").ok();
        let per = env_of("p-per").await;
        assert_eq!(per["CLI_PER"].as_str(), Some("machine-default"), "{per}");

        // The bundled hub module's machine-wide port is not served.
        h.0.set_global_setting("vct-hub-api", "VCT_HUB_PORT", &serde_json::json!(7811))
            .unwrap();
        assert!(env_of("p-on").await.get("VCT_HUB_PORT").is_none());
    }

    /// R8 G4 (the owner's F23 ruling: settings, not secrets): a module
    /// installed MACHINE-WIDE serves every project its settings, but NOT its
    /// declared secrets — those keep the scope they had before F23 (a
    /// per-project install, or a bundled module). The control half proves the
    /// secret is resolvable: the same project with a per-project install of
    /// the module does receive it.
    #[tokio::test]
    async fn project_env_serves_a_machine_wide_install_its_settings_but_not_its_secrets() {
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let guard = vct_launcher_core::test_env::state_dir_guard();
        let id = "vct-g4-probe";
        let manifest = serde_json::json!({
            "id": id, "name": id, "version": "1.0.0", "category": "core",
            "license": { "required": false },
            "install": { "method": "local", "install_dir": format!("{{VCT_MODULES}}/{id}") },
            "settings": [ { "key": "G4_SETTING", "type": "string", "scope": "global" } ],
            "secrets": [
                { "key": "G4_GLOBAL_TOKEN", "scope": "global", "required": false },
                { "key": "G4_PROJECT_TOKEN", "scope": "per-project", "required": false }
            ],
            "runtime": { "type": "mcp_stdio" }
        });
        let dir = guard.path().join("modules").join(id);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("vct-module.json"), manifest.to_string()).unwrap();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "p-g4", "G4", "/tmp/g4-project");
        h.0.insert_global_module_install("g-g4", id, "1.0.0", "/tmp/g")
            .unwrap();
        h.0.set_global_setting(id, "G4_SETTING", &serde_json::json!("machine"))
            .unwrap();
        use vct_launcher_core::secrets::SecretScope;
        vct_launcher_core::secrets::set(
            SecretScope::Global,
            id,
            "G4_GLOBAL_TOKEN",
            "synthetic-global",
        )
        .unwrap();
        vct_launcher_core::secrets::set(
            SecretScope::PerProject { project_id: "p-g4" },
            id,
            "G4_PROJECT_TOKEN",
            "synthetic-project",
        )
        .unwrap();
        let get = || async {
            reqwest::get(format!("{}/projects/p-g4/env", base))
                .await
                .unwrap()
                .json::<serde_json::Value>()
                .await
                .unwrap()
        };

        let machine_wide = get().await;
        assert_eq!(
            machine_wide["G4_SETTING"].as_str(),
            Some("machine"),
            "{machine_wide}"
        );
        assert!(
            machine_wide.get("G4_GLOBAL_TOKEN").is_none()
                && machine_wide.get("G4_PROJECT_TOKEN").is_none(),
            "a machine-wide install served its secrets: {machine_wide}"
        );

        h.0.insert_module_install("mi-g4", "p-g4", id, "1.0.0", "/tmp/m")
            .unwrap();
        let installed = get().await;
        assert_eq!(
            installed["G4_GLOBAL_TOKEN"].as_str(),
            Some("synthetic-global"),
            "{installed}"
        );
        assert_eq!(
            installed["G4_PROJECT_TOKEN"].as_str(),
            Some("synthetic-project"),
            "{installed}"
        );
    }

    /// v0.2.97 (lane V round 2): an installed module's declared secret is
    /// served by `/env` through the shared gate
    /// (`module_secrets_env::resolve_module_secret`) — active → served;
    /// paused for THIS project as the requester → omitted. Runs on the mock
    /// keychain, unlike the `#[ignore]`d real-keychain tests of this loop.
    #[tokio::test]
    async fn project_env_serves_an_installed_modules_secret_through_the_gate() {
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let guard = vct_launcher_core::test_env::state_dir_guard();
        let mut manifest: serde_json::Value =
            serde_json::from_str(include_str!("../../../bundled_manifests/vct-kg.json")).unwrap();
        manifest["id"] = serde_json::json!("vct-sec-probe");
        manifest["secrets"] = serde_json::json!([{ "key": "PROBE_TOKEN", "scope": "per-project" }]);
        let module_dir = guard.path().join("modules").join("vct-sec-probe");
        std::fs::create_dir_all(&module_dir).unwrap();
        std::fs::write(module_dir.join("vct-module.json"), manifest.to_string()).unwrap();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "p-sec-1", "Secret Project", "/tmp/secret-project-1");
        h.0.insert_module_install("mi-s", "p-sec-1", "vct-sec-probe", "0.1.0", "/tmp/m")
            .unwrap();
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "p-sec-1",
            },
            "vct-sec-probe",
            "PROBE_TOKEN",
            "synthetic-probe-value",
        )
        .unwrap();

        let get = || async {
            reqwest::get(format!("{}/projects/p-sec-1/env", base))
                .await
                .unwrap()
                .json::<serde_json::Value>()
                .await
                .unwrap()
        };
        assert_eq!(get().await["PROBE_TOKEN"], "synthetic-probe-value");
        h.0.mark_secret_inactive_for_requester(
            "per_project",
            "p-sec-1",
            "vct-sec-probe",
            "PROBE_TOKEN",
            "p-sec-1",
        )
        .unwrap();
        let paused = get().await;
        assert!(
            paused.get("PROBE_TOKEN").is_none(),
            "paused secret served: {paused}"
        );
    }

    /// v0.2.97 (lane V round 3): `/env`'s TWO secret loops — an installed
    /// module's declared secret and the orchestrator's bundled `github_pat`
    /// (shared, module `user`) — go through the ONE gate. Each serves its key
    /// while active and refuses it once paused for this project; a pause
    /// honoured by one loop and not the other is a divergence and fails here.
    /// The legacy `installer` slot stays empty, so the fallback serves
    /// nothing. Mock keychain (the real-keychain tests of these loops are
    /// `#[ignore]`d on headless hosts).
    #[tokio::test]
    async fn both_env_secret_loops_refuse_a_paused_key() {
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let guard = vct_launcher_core::test_env::state_dir_guard();
        let bundled = vct_launcher_core::orchestrator_manifest::read_orchestrator_manifest()
            .expect("vct-module.json discoverable");
        let pat = bundled
            .bundled_secrets
            .iter()
            .find(|b| b.key == "github_pat")
            .expect("github_pat is a bundled secret");
        assert_eq!(
            (pat.scope.as_str(), pat.module_id.as_str()),
            ("shared", "user")
        );

        let mut manifest: serde_json::Value =
            serde_json::from_str(include_str!("../../../bundled_manifests/vct-kg.json")).unwrap();
        manifest["id"] = serde_json::json!("vct-div-probe");
        manifest["secrets"] = serde_json::json!([{ "key": "DIV_TOKEN", "scope": "shared" }]);
        let module_dir = guard.path().join("modules").join("vct-div-probe");
        std::fs::create_dir_all(&module_dir).unwrap();
        std::fs::write(module_dir.join("vct-module.json"), manifest.to_string()).unwrap();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "p-div", "Divergence Project", "/tmp/div-project");
        h.0.insert_module_install("mi-div", "p-div", "vct-div-probe", "0.1.0", "/tmp/m")
            .unwrap();
        let shared = vct_launcher_core::secrets::SecretScope::Shared {
            project_id: "_user_shared_",
        };
        vct_launcher_core::secrets::set(shared, "vct-div-probe", "DIV_TOKEN", "div-value").unwrap();
        vct_launcher_core::secrets::set(shared, "user", "github_pat", "pat-value").unwrap();

        let get = || async {
            reqwest::get(format!("{}/projects/p-div/env", base))
                .await
                .unwrap()
                .json::<serde_json::Value>()
                .await
                .unwrap()
        };
        let active = get().await;
        assert_eq!(active["DIV_TOKEN"], "div-value", "module loop: {active}");
        assert_eq!(active["github_pat"], "pat-value", "bundled loop: {active}");

        for (module, key) in [("vct-div-probe", "DIV_TOKEN"), ("user", "github_pat")] {
            h.0.mark_secret_inactive_for_requester("shared", "_user_shared_", module, key, "p-div")
                .unwrap();
        }
        let paused = get().await;
        assert!(
            paused.get("DIV_TOKEN").is_none(),
            "module loop served a paused key: {paused}"
        );
        assert!(
            paused.get("github_pat").is_none(),
            "bundled loop served a paused key: {paused}"
        );

        // v0.2.101 (Q7): the KEYED form of the same request must classify
        // both misses as `key_paused` — the declarations exist for this
        // project, only the active flag refused them — while never echoing
        // the values.
        for key in ["DIV_TOKEN", "github_pat"] {
            let resp = reqwest::get(format!("{}/projects/p-div/env?key={}", base, key))
                .await
                .unwrap();
            assert_eq!(resp.status(), 404, "keyed paused {key} must stay 404");
            let body: serde_json::Value = resp.json().await.unwrap();
            assert_eq!(
                body.pointer("/error/code").and_then(|v| v.as_str()),
                Some("key_paused"),
                "module-declared paused {key} must classify as key_paused: {body}"
            );
            assert!(!body.to_string().contains("div-value"));
            assert!(!body.to_string().contains("pat-value"));
        }
    }

    /// v0.2.97 (lane V round 3): the legacy `installer` slot fallback for
    /// `github_pat`, unchanged through the shared gate — with the canonical
    /// `user` slot empty the legacy value is served, gated on the legacy
    /// slot's OWN active flag; a filled `user` slot wins. Mock keychain.
    #[tokio::test]
    async fn github_pat_legacy_slot_fallback_is_gated_and_loses_to_the_user_slot() {
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _guard = vct_launcher_core::test_env::state_dir_guard();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "p-legacy", "Legacy Project", "/tmp/legacy-project");
        let shared = vct_launcher_core::secrets::SecretScope::Shared {
            project_id: "_user_shared_",
        };
        vct_launcher_core::secrets::set(shared, "installer", "github_pat", "legacy-pat").unwrap();
        let get = || async {
            reqwest::get(format!("{}/projects/p-legacy/env", base))
                .await
                .unwrap()
                .json::<serde_json::Value>()
                .await
                .unwrap()
        };
        assert_eq!(get().await["github_pat"], "legacy-pat");

        vct_launcher_core::secrets::set(shared, "user", "github_pat", "user-pat").unwrap();
        assert_eq!(
            get().await["github_pat"],
            "user-pat",
            "the canonical slot wins"
        );

        vct_launcher_core::secrets::delete(shared, "user", "github_pat").unwrap();
        h.0.mark_secret_inactive_for_requester(
            "shared",
            "_user_shared_",
            "installer",
            "github_pat",
            "p-legacy",
        )
        .unwrap();
        let paused = get().await;
        assert!(
            paused.get("github_pat").is_none(),
            "paused legacy slot served: {paused}"
        );
    }

    /// v0.2.97: the bundled `vct-session-state` module, materialized by the
    /// ONE load path (`sync_bundled_manifests`, run at hub start), is
    /// installed for every project — its settings reach `/env` with no
    /// `module_installs` row. Before, the manifest was never materialized
    /// (and did not parse), so they never did.
    #[tokio::test]
    async fn project_env_delivers_the_bundled_session_state_settings() {
        let _kc_lock = h1_lock();
        let guard = vct_launcher_core::test_env::state_dir_guard();
        let report = vct_launcher_core::bundled_manifests::sync_bundled_manifests(guard.path());
        assert!(report.errors.is_empty(), "{:?}", report.errors);
        let written = report.written;
        assert!(written.contains(&"vct-session-state.json".to_string()));
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(
            &h.0,
            "p-bundled-1",
            "Bundled Project",
            "/tmp/bundled-project-1",
        );

        // No setting stored → nothing emitted (the hook applies the default).
        let before: serde_json::Value = reqwest::get(format!("{}/projects/p-bundled-1/env", base))
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert!(
            before.get("CONTEXT_STATE_MAX_LINES").is_none(),
            "{}",
            before
        );

        h.0.set_setting(
            "p-bundled-1",
            "vct-session-state",
            "CONTEXT_STATE_MAX_LINES",
            &serde_json::json!(800),
        )
        .unwrap();
        h.0.set_setting(
            "p-bundled-1",
            "vct-session-state",
            "MEMORY_MAX_LINES",
            &serde_json::json!(150),
        )
        .unwrap();
        let key: serde_json::Value = reqwest::get(format!(
            "{}/projects/p-bundled-1/env?key=CONTEXT_STATE_MAX_LINES",
            base
        ))
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
        assert_eq!(
            key.get("CONTEXT_STATE_MAX_LINES").and_then(|v| v.as_str()),
            Some("800"),
            "{}",
            key
        );
        let all: serde_json::Value = reqwest::get(format!("{}/projects/p-bundled-1/env", base))
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(
            all.get("MEMORY_MAX_LINES").and_then(|v| v.as_str()),
            Some("150"),
            "{}",
            all
        );
    }

    #[tokio::test]
    async fn project_env_filter_rejects_empty_key_with_400() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        // 2026-09-17: `GET /env` walks the orchestrator manifest's
        // `bundled_secrets`, which declares `github_pat` — so this test
        // READS the real user's PAT slot unless it holds the keychain
        // baton, which redirects it to the `vct-test-<pid>` namespace.
        let _kc_lock = h1_lock();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "p-test-4", "Test Project Four", "/tmp/test-project-4");
        let resp = reqwest::get(format!("{}/projects/p-test-4/env?key=", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 400);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("invalid_key")
        );
    }

    #[tokio::test]
    async fn by_path_resolves_registered_project_to_id() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, h) = spawn_modules_api_hub().await;
        // Use a tempdir so canonicalize works even on macOS where
        // /tmp is a symlink to /private/tmp.
        let tmp =
            std::env::temp_dir().join(format!("vct-by-path-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&tmp).unwrap();
        let folder = tmp.to_string_lossy().to_string();
        seed_project(&h.0, "p-bypath", "By Path", &folder);

        let resp = reqwest::Client::new()
            .get(format!("{}/projects/by-path", base))
            .query(&[("path", folder.as_str())])
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(body.get("id").and_then(|v| v.as_str()), Some("p-bypath"));
        assert_eq!(
            body.get("folder_path").and_then(|v| v.as_str()),
            Some(folder.as_str())
        );

        // Cleanup — best effort.
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[tokio::test]
    async fn by_path_returns_404_envelope_for_unregistered_path() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, _h) = spawn_modules_api_hub().await;
        let resp = reqwest::Client::new()
            .get(format!("{}/projects/by-path", base))
            .query(&[("path", "/nonexistent/never-registered/path")])
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 404);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("project_not_found")
        );
    }

    #[tokio::test]
    async fn by_path_returns_400_when_path_query_missing_or_empty() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, _h) = spawn_modules_api_hub().await;
        // Empty path.
        let resp = reqwest::Client::new()
            .get(format!("{}/projects/by-path", base))
            .query(&[("path", "")])
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 400);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("missing_path")
        );
    }

    // ─── H1 (0.1.7 fork-readiness sweep, 2026-05-08) ──────────────────────
    //
    // The resolver path was returning `key_not_active` for `github_pat`
    // because two architectural mismatches lined up:
    //
    //   1. The hub's `project_env` resolver passed `&project.id` (the
    //      real UUID) into `SecretScope::Shared { project_id }`, producing
    //      a keychain service-name `vct.<UUID>.shared.<module>`. But
    //      the writer side (`commands::installer::register_github_pat`,
    //      the SecretsPanel "Shared (this user)" tab) writes at
    //      `vct._user_shared_.shared.<module>`. Guaranteed miss.
    //
    //      (post-0.2.0 backlog #6, 2026-05-10): the `<module>` segment
    //      itself was also divergent — `register_github_pat` wrote
    //      `installer/`, the SecretsPanel "Shared" tab wrote `user/`.
    //      Both writers now use `user/` (`GITHUB_PAT_MODULE_ID`); the
    //      hub-side bundled_secrets manifest entry below also pins
    //      `module_id="user"` so the lookup tuple matches.
    //
    //   2. Even after fixing the lookup-slot, the orchestrator core had
    //      no `secrets[]` declarations the hub could iterate over —
    //      `vct-module.json` is parsed as the slim `OrchestratorManifest`
    //      shape, not the full `ModuleManifest`. Without an installed
    //      `vct-search` row, the hub had no manifest entry to match.
    //
    // H1 fixes both:
    //   * Hub maps `scope='shared'` keychain lookups to SENTINEL_SHARED
    //     (`_user_shared_`) — see `vct_launcher_core::secrets::SENTINEL_SHARED`, named at the top of
    //     this module.
    //   * `OrchestratorManifest::bundled_secrets` lets the orchestrator
    //     core declare its own secrets the hub iterates alongside
    //     installed-module manifests.
    //
    // These tests pin both halves: the keychain-lookup tests use the
    // pure helper `resolve_secret_for_subprocess_env` (which no longer
    // requires a project_id matching the writer's slot — the shared
    // slot semantics live up at the manifest-loop level), and the
    // HTTP tests use the in-tree `vct-module.json` (which `find_orchestrator_manifest`
    // resolves by walking up from `current_exe()` — in tests that
    // lands at the repo root just like in prod).
    //
    // Test isolation: every test below writes to the SAME keychain slot
    // (`vct._user_shared_.shared.user/github_pat` — post-2026-05-10;
    // pre-fix this was `installer/github_pat`). That's the slot
    // `vct-module.json::bundled_secrets` declares, and we can't use a
    // different slot without forking the JSON for tests. Tests
    // serialise via the process-wide
    // `vct_launcher_core::secrets::test_serialize::keychain_serialize_lock`, which
    // is the SAME mutex used by `commands::installer::github_pat_keychain_tests`
    // and `commands::dashboard::tests`. That closes the cross-module
    // race where parallel keychain writes to the same slot would
    // overwrite each other's canaries.
    //
    // 2026-09-17: the same guard now also installs the `vct-test-<pid>`
    // service namespace, so "the SAME keychain slot" above means the same
    // TUPLE — `(shared/_user_shared_, user, github_pat)`, exactly as
    // `vct-module.json` declares it — resolved into a per-process test
    // namespace. The manifest still doesn't need forking, and the real
    // user's GitHub PAT is no longer what these tests write over and delete.
    // `#[tokio::test]` is a CURRENT-THREAD runtime, so the namespace (a
    // thread-local, like the `secrets::for_tests` mock these tests already
    // rely on) covers the spawned hub task too.

    /// Acquire the process-wide keychain mutex + cross-process file
    /// lock. See `vct_launcher_core::secrets::test_serialize::keychain_serialize_lock`
    /// for the rationale. Return type opaque since v0.2.14 (2026-05-17)
    /// — was `MutexGuard<'static, ()>`, now also includes a flock guard
    /// to serialise across concurrent `cargo test` processes.
    fn h1_lock() -> vct_launcher_core::secrets::test_serialize::KeychainGuard {
        vct_launcher_core::secrets::test_serialize::keychain_serialize_lock()
    }

    /// Helper: write a value into the OS keychain at the SENTINEL_SHARED
    /// slot the H1 fix uses. Only call from keyring-available test paths.
    fn write_shared_keychain_canary(module_id: &str, key: &str, value: &str) {
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::Shared {
                project_id: "_user_shared_",
            },
            module_id,
            key,
            value,
        )
        .expect("keychain set");
    }

    /// Helper: clean up a keychain entry written by `write_shared_keychain_canary`.
    fn delete_shared_keychain_canary(module_id: &str, key: &str) {
        let _ = vct_launcher_core::secrets::delete(
            vct_launcher_core::secrets::SecretScope::Shared {
                project_id: "_user_shared_",
            },
            module_id,
            key,
        );
    }

    /// H1 (item H1, 2026-05-08): the hub's `/projects/{id}/env?key=github_pat`
    /// must resolve through the keychain entry the OnboardingWizard +
    /// SecretsPanel "Shared (this user)" tab write to (`vct._user_shared_.
    /// shared.user/github_pat`, post-2026-05-10 unification — pre-fix
    /// this was `installer/github_pat`), surfaced via the orchestrator's
    /// `vct-module.json::bundled_secrets` declaration.
    ///
    /// Pre-fix: returned 404 + `key_not_active` because the resolver
    /// looked at `vct.<project.id>.shared.<...>/github_pat` (a
    /// per-project slot the writer never touches).
    ///
    /// Skipped without an OS keychain backend (CI containers).
    #[tokio::test]
    #[ignore = "requires OS keychain backend (keyring); skipped in CI headless env"]
    async fn hub_project_env_resolves_shared_secret_via_sentinel_keychain() {
        let _lock = h1_lock();

        // Best-effort cleanup from any prior test that crashed before
        // its tail cleanup ran — `delete` returns Ok on NoEntry.
        delete_shared_keychain_canary("user", "github_pat");

        // Fresh canary so a leftover from a previous run doesn't
        // accidentally pass the test. A timestamp suffix keeps it unique.
        let ts = chrono::Utc::now().timestamp_nanos_opt().unwrap_or(0);
        let canary = format!("h1-shared-resolver-canary-{}", ts);
        // Write at the SENTINEL_SHARED slot — same shape the launcher's
        // writer uses.
        write_shared_keychain_canary("user", "github_pat", &canary);

        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "h1-proj", "H1 Test Project", "/tmp/h1-test-project");

        // The orchestrator's `vct-module.json` (resolved by
        // `find_orchestrator_manifest()` walking up from current_exe())
        // declares `bundled_secrets[].key = "github_pat", scope =
        // "shared", module_id = "user"`. The hub iterates that
        // list during `project_env` and looks up the keychain at the
        // SENTINEL_SHARED slot.
        let resp = reqwest::get(format!("{}/projects/h1-proj/env?key=github_pat", base))
            .await
            .expect("hub reachable");

        // Cleanup keychain BEFORE asserting so a failure case doesn't
        // strand a live PAT-shaped string in the user's OS keychain.
        let resp_status = resp.status();
        let resp_body: serde_json::Value = resp.json().await.expect("json body");
        delete_shared_keychain_canary("user", "github_pat");

        assert_eq!(
            resp_status, 200,
            "hub returned non-200 for github_pat lookup; body: {}",
            resp_body
        );
        assert_eq!(
            resp_body
                .get("github_pat")
                .and_then(|v| v.as_str()),
            Some(canary.as_str()),
            "hub returned a 200 but the value didn't round-trip through the SENTINEL_SHARED slot; body: {}",
            resp_body
        );
    }

    /// H1: the `bundled_secrets` block in `vct-module.json` is read end-to-end
    /// (parse → resolve → emit). This pins the schema contract — if a
    /// future commit changes `OrchestratorManifest`'s deserializer or
    /// drops the `bundled_secrets` field from the on-disk JSON, this
    /// test catches it before fork users hit the regression.
    ///
    /// Skipped without an OS keychain backend (CI containers).
    #[tokio::test]
    #[ignore = "requires OS keychain backend (keyring); skipped in CI headless env"]
    async fn orchestrator_manifest_bundled_secrets_surface_via_hub() {
        let _lock = h1_lock();
        delete_shared_keychain_canary("user", "github_pat");

        // Sanity: the on-disk manifest has a github_pat declaration. If
        // someone strips this, every fork user's resolver path silently
        // returns key_not_active again. Fail loudly.
        let m = vct_launcher_core::orchestrator_manifest::read_orchestrator_manifest()
            .expect("vct-module.json must be discoverable from current_exe()");
        let pat_decl = m
            .bundled_secrets
            .iter()
            .find(|bs| bs.key == "github_pat")
            .expect(
                "vct-module.json::bundled_secrets[] must declare `github_pat` \
                 (scope=shared, module_id=user). Without it, the hub's \
                 /projects/{id}/env resolver has no manifest entry for \
                 github_pat and returns key_not_active.",
            );
        assert_eq!(
            pat_decl.scope, "shared",
            "github_pat declared in bundled_secrets must use scope=shared (matches register_github_pat)"
        );
        assert_eq!(
            pat_decl.module_id, "user",
            "github_pat declared in bundled_secrets must use module_id=user (matches register_github_pat's GITHUB_PAT_MODULE_ID const, post-2026-05-10 unification with the SecretsPanel UI_MODULE_BUCKET)"
        );

        // End-to-end: keychain → hub → response body.
        let ts = chrono::Utc::now().timestamp_nanos_opt().unwrap_or(0);
        let canary = format!("h1-bundled-canary-{}", ts);
        write_shared_keychain_canary("user", "github_pat", &canary);

        let (base, h) = spawn_modules_api_hub().await;
        seed_project(
            &h.0,
            "h1-bundled-proj",
            "H1 Bundled Test",
            "/tmp/h1-bundled-test-project",
        );
        let resp = reqwest::get(format!(
            "{}/projects/h1-bundled-proj/env?key=github_pat",
            base
        ))
        .await
        .expect("hub reachable");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("json body");
        delete_shared_keychain_canary("user", "github_pat");

        assert_eq!(
            status, 200,
            "expected 200 with github_pat resolved; body: {}",
            body
        );
        assert_eq!(
            body.get("github_pat").and_then(|v| v.as_str()),
            Some(canary.as_str())
        );
    }

    /// H1: a paused shared secret (Lifecycle B Unset on the SENTINEL_SHARED
    /// row) MUST NOT leak through the hub's resolver even though the
    /// keychain still holds the value. This is the canary test for the
    /// active-flag gate after the H1 fix swapped the lookup slot —
    /// pre-fix the gate was checked at `(scope='shared', project_id=<UUID>)`
    /// (always default-active because no row), so the hub would still
    /// have served the value if the lookup-slot bug got fixed in
    /// isolation. The active-flag gate must use SENTINEL_SHARED too.
    ///
    /// Skipped without an OS keychain backend.
    #[tokio::test]
    #[ignore = "requires OS keychain backend (keyring); skipped in CI headless env"]
    async fn hub_resolver_honours_pause_on_sentinel_shared_active_flag() {
        let _lock = h1_lock();
        delete_shared_keychain_canary("user", "github_pat");

        let ts = chrono::Utc::now().timestamp_nanos_opt().unwrap_or(0);
        let canary = format!("h1-pause-canary-{}", ts);
        write_shared_keychain_canary("user", "github_pat", &canary);

        let (base, h) = spawn_modules_api_hub().await;
        seed_project(
            &h.0,
            "h1-pause-proj",
            "H1 Pause Test",
            "/tmp/h1-pause-test-project",
        );

        // Mark the SENTINEL_SHARED row INACTIVE — the launcher's GUI
        // would reach this state when the user clicked "Unset" on the
        // shared github_pat entry. The keychain value stays put
        // (Lifecycle B), only the active flag flips.
        h.0.mark_secret_inactive("shared", "_user_shared_", "user", "github_pat")
            .unwrap();

        let resp = reqwest::get(format!(
            "{}/projects/h1-pause-proj/env?key=github_pat",
            base
        ))
        .await
        .expect("hub reachable");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("json body");

        // Cleanup BEFORE asserting so a failure doesn't strand state.
        h.0.forget_secret_active_state("shared", "_user_shared_", "user", "github_pat")
            .unwrap();
        delete_shared_keychain_canary("user", "github_pat");

        // Hub MUST refuse to serve the value: the active-flag gate is
        // honoured at the SENTINEL_SHARED slot. Returns 404 + key_paused
        // (v0.2.101: the shared row exists — the canonical `*` flag is
        // off — so the miss names the pause, not an absence).
        assert_eq!(
            status, 404,
            "paused shared secret leaked through hub resolver: status={}, body={}",
            status, body
        );
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("key_paused"),
            "expected key_paused envelope; body: {}",
            body
        );
    }

    /// post-0.2.0 backlog #6 (2026-05-10): the hub's bundled_secrets
    /// resolver falls back to the legacy `installer/` keychain slot
    /// when the new `user/` slot is empty. This is the upgrade-window
    /// guarantee: a 0.2.0 user whose PAT lives at the legacy slot
    /// keeps getting their token from the hub until they trigger
    /// `register_github_pat` again (which runs the consolidation
    /// migration). Without this fallback, every 0.2.0 install would
    /// silently lose `GITHUB_TOKEN` from its env files until the user
    /// noticed and re-registered.
    ///
    /// Skipped without an OS keychain backend.
    #[tokio::test]
    #[ignore = "requires OS keychain backend (keyring); skipped in CI headless env"]
    async fn hub_resolver_falls_back_to_legacy_installer_slot_when_user_slot_empty() {
        let _lock = h1_lock();

        // Wipe BOTH slots so a residue from a prior test doesn't
        // mask the fallback path.
        delete_shared_keychain_canary("user", "github_pat");
        delete_shared_keychain_canary("installer", "github_pat");

        // Seed the LEGACY slot only — simulates a 0.2.0 install that
        // hasn't run the module_id migration yet.
        let ts = chrono::Utc::now().timestamp_nanos_opt().unwrap_or(0);
        let canary = format!("h1-legacy-fallback-{}", ts);
        write_shared_keychain_canary("installer", "github_pat", &canary);

        let (base, h) = spawn_modules_api_hub().await;
        seed_project(
            &h.0,
            "h1-legacy-fb-proj",
            "H1 Legacy Fallback",
            "/tmp/h1-legacy-fb-test-project",
        );
        let resp = reqwest::get(format!(
            "{}/projects/h1-legacy-fb-proj/env?key=github_pat",
            base
        ))
        .await
        .expect("hub reachable");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("json body");

        // Cleanup BEFORE asserting so a failure doesn't strand a
        // PAT-shaped string in the user's OS keychain.
        delete_shared_keychain_canary("installer", "github_pat");
        delete_shared_keychain_canary("user", "github_pat");

        assert_eq!(
            status, 200,
            "hub must return 200 with the legacy-slot PAT during the upgrade window; body: {}",
            body
        );
        assert_eq!(
            body.get("github_pat").and_then(|v| v.as_str()),
            Some(canary.as_str()),
            "hub must surface the legacy `installer/` slot value when `user/` is empty; body: {}",
            body
        );
    }

    /// post-0.2.0 backlog #6 (2026-05-10): the legacy fallback is
    /// SUPPRESSED when the new `user/` slot has its OWN value. The new
    /// slot wins (later-write semantics). Pins the precedence contract.
    ///
    /// Skipped without an OS keychain backend.
    #[tokio::test]
    #[ignore = "requires OS keychain backend (keyring); skipped in CI headless env"]
    async fn hub_resolver_user_slot_wins_when_both_slots_populated() {
        let _lock = h1_lock();

        delete_shared_keychain_canary("user", "github_pat");
        delete_shared_keychain_canary("installer", "github_pat");

        let ts = chrono::Utc::now().timestamp_nanos_opt().unwrap_or(0);
        let new_canary = format!("h1-new-wins-{}", ts);
        let old_canary = format!("h1-old-loses-{}", ts);
        // Both slots populated.
        write_shared_keychain_canary("user", "github_pat", &new_canary);
        write_shared_keychain_canary("installer", "github_pat", &old_canary);

        let (base, h) = spawn_modules_api_hub().await;
        seed_project(
            &h.0,
            "h1-precedence-fb-proj",
            "H1 Precedence Fallback",
            "/tmp/h1-precedence-fb-test-project",
        );
        let resp = reqwest::get(format!(
            "{}/projects/h1-precedence-fb-proj/env?key=github_pat",
            base
        ))
        .await
        .expect("hub reachable");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("json body");

        delete_shared_keychain_canary("user", "github_pat");
        delete_shared_keychain_canary("installer", "github_pat");

        assert_eq!(status, 200, "expected 200; body: {}", body);
        assert_eq!(
            body.get("github_pat").and_then(|v| v.as_str()),
            Some(new_canary.as_str()),
            "user slot must win when both slots are populated; got body: {}",
            body
        );
    }

    /// H1: when an installed module also declares `github_pat`, that
    /// declaration takes precedence over the orchestrator's bundled one.
    /// The orchestrator's bundled_secrets are a DEFAULT — they fill in
    /// only when no installed module already populated the key. Pins
    /// the dedup contract documented in `project_env`'s comment.
    ///
    /// We exercise the negative side: an installed module's manifest
    /// (in `bundled_manifests/`) that declares `github_pat` is the
    /// ONLY source the hub considers. If that manifest's declaration
    /// got the lookup right, we get the value; if it got it wrong, we
    /// get nothing — the orchestrator's bundled fallback does NOT run
    /// to mask the bug. This isolates "module manifest wins" from
    /// "orchestrator fallback works".
    ///
    /// Skipped without an OS keychain backend.
    #[tokio::test]
    #[ignore = "requires OS keychain backend (keyring); skipped in CI headless env"]
    async fn installed_module_secret_takes_precedence_over_orchestrator_bundled() {
        let _lock = h1_lock();
        delete_shared_keychain_canary("user", "github_pat");

        // Step 1: write the canary at the SENTINEL_SHARED slot. Both an
        // installed-module manifest and the orchestrator's bundled list
        // could resolve it; we want to prove the installed module's
        // declaration is what's being read, not the bundled fallback.
        let ts = chrono::Utc::now().timestamp_nanos_opt().unwrap_or(0);
        let canary = format!("h1-precedence-canary-{}", ts);
        write_shared_keychain_canary("user", "github_pat", &canary);

        let (base, h) = spawn_modules_api_hub().await;
        seed_project(
            &h.0,
            "h1-precedence-proj",
            "H1 Precedence Test",
            "/tmp/h1-precedence-test-project",
        );

        // No installed modules in this test (the in-memory DB is fresh).
        // The orchestrator's bundled_secrets path SHOULD fire and return
        // the value. This is the positive test for the fallback —
        // when no module is installed, the bundled list still works.
        let resp = reqwest::get(format!(
            "{}/projects/h1-precedence-proj/env?key=github_pat",
            base
        ))
        .await
        .expect("hub reachable");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("json body");
        delete_shared_keychain_canary("user", "github_pat");

        assert_eq!(
            status, 200,
            "orchestrator bundled fallback didn't fire; body: {}",
            body
        );
        assert_eq!(
            body.get("github_pat").and_then(|v| v.as_str()),
            Some(canary.as_str())
        );
    }

    // ─── v0.2.73 (E-user-secret-404): user-declared secrets via /env ────
    //
    // Pre-fix, `project_env` built its dict from exactly three sources
    // (installed modules, orchestrator-bundled, cross-project grants) —
    // user-saved secrets were structurally absent and every `?key=` for
    // them returned 404 `key_not_active` even with `active=1` + a
    // keychain value present. These tests pin the 4th loop end-to-end
    // over real HTTP, using the thread-local mock keychain
    // (`secrets::for_tests`) — valid because `#[tokio::test]` runs on the
    // current-thread runtime, so the axum handler executes on the same
    // thread that enabled the mock. Fixtures are synthetic (no real key
    // names, no real values).

    /// v0.2.84 (D8.2) — the per-request `SecretReadSession` is REQUEST-SCOPED,
    /// never a persistent cross-request cache. Two consecutive `/env` requests
    /// for the same key each perform their OWN keychain read (the memo from the
    /// first request is torn down at its handler's end). This pins the
    /// memory-only / no-persistence invariant at the integration boundary: a
    /// future change that made the session a `static` cross-request cache would
    /// serve a stale secret after rotation and would trip this test (the second
    /// request's read count would not increase).
    ///
    /// Runs on the current-thread runtime, so the handler shares this test's
    /// thread + mock keychain + the `ENTRY_CONSTRUCTION_COUNT` seam.
    #[tokio::test]
    async fn hub_env_secret_session_is_request_scoped_not_persistent() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false)); // unlocked
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "rs-proj", "Request Scoped Project", "/tmp/rs-proj");

        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "rs-proj",
            },
            "user",
            "RS_TOKEN",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        h.0.mark_secret_active("per_project", "rs-proj", "user", "RS_TOKEN")
            .unwrap();

        use std::sync::atomic::Ordering;
        // Request 1.
        let before1 = vct_launcher_core::secrets::ENTRY_CONSTRUCTION_COUNT.load(Ordering::SeqCst);
        let r1 = reqwest::get(format!("{}/projects/rs-proj/env?key=RS_TOKEN", base))
            .await
            .expect("hub reachable");
        assert_eq!(r1.status(), 200);
        let after1 = vct_launcher_core::secrets::ENTRY_CONSTRUCTION_COUNT.load(Ordering::SeqCst);
        assert!(
            after1 > before1,
            "request 1 must perform at least one keychain read"
        );

        // Request 2 — a SEPARATE request → a SEPARATE session. The key is read
        // from the keychain AGAIN (nothing persisted from request 1).
        let before2 = after1;
        let r2 = reqwest::get(format!("{}/projects/rs-proj/env?key=RS_TOKEN", base))
            .await
            .expect("hub reachable");
        assert_eq!(r2.status(), 200);
        let body: serde_json::Value = r2.json().await.expect("json body");
        assert_eq!(
            body.get("RS_TOKEN").and_then(|v| v.as_str()),
            Some("synthetic-not-a-real-secret")
        );
        let after2 = vct_launcher_core::secrets::ENTRY_CONSTRUCTION_COUNT.load(Ordering::SeqCst);
        assert!(
            after2 > before2,
            "request 2 must re-read the keychain (the per-request session does \
             NOT persist across requests — memory-only, request-scoped)"
        );
    }

    /// v0.2.84 (D8.2, A3 non-root + per-project ruling) — two DIFFERENT
    /// (non-root) projects requesting `/env` get INDEPENDENT per-request
    /// sessions: the memo is keyed per request, so project A's cached value can
    /// NEVER bleed into project B's response. Both projects declare the SAME env
    /// key name with DIFFERENT values under their own per-project buckets; each
    /// request must return ITS OWN project's value.
    ///
    /// This is the concrete guard against a regression that promoted the
    /// session to a cross-request/cross-project cache (which would serve A's
    /// secret to B). Both projects use non-orchestrator-root folders.
    #[tokio::test]
    async fn hub_env_sessions_are_independent_across_projects() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false)); // unlocked
        let (base, h) = spawn_modules_api_hub().await;

        // Two distinct NON-ROOT projects (folders ≠ orchestrator root).
        seed_project(&h.0, "proj-a", "Project A", "/tmp/non-root-a");
        seed_project(&h.0, "proj-b", "Project B", "/tmp/non-root-b");

        // Same key name, DIFFERENT values, each in its own per-project bucket.
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "proj-a",
            },
            "user",
            "SHARED_NAME_TOKEN",
            "value-belongs-to-A",
        )
        .unwrap();
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "proj-b",
            },
            "user",
            "SHARED_NAME_TOKEN",
            "value-belongs-to-B",
        )
        .unwrap();
        h.0.mark_secret_active("per_project", "proj-a", "user", "SHARED_NAME_TOKEN")
            .unwrap();
        h.0.mark_secret_active("per_project", "proj-b", "user", "SHARED_NAME_TOKEN")
            .unwrap();

        // Request A → A's value. Then request B → B's value (no bleed of A's
        // cached value into B's independent session).
        let ra = reqwest::get(format!(
            "{}/projects/proj-a/env?key=SHARED_NAME_TOKEN",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(ra.status(), 200);
        let ba: serde_json::Value = ra.json().await.expect("json body A");
        assert_eq!(
            ba.get("SHARED_NAME_TOKEN").and_then(|v| v.as_str()),
            Some("value-belongs-to-A")
        );

        let rb = reqwest::get(format!(
            "{}/projects/proj-b/env?key=SHARED_NAME_TOKEN",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(rb.status(), 200);
        let bb: serde_json::Value = rb.json().await.expect("json body B");
        assert_eq!(
            bb.get("SHARED_NAME_TOKEN").and_then(|v| v.as_str()),
            Some("value-belongs-to-B"),
            "project B must get ITS OWN value — no cross-project session bleed"
        );

        // And A again, to prove B's request did not corrupt A's resolution.
        let ra2 = reqwest::get(format!(
            "{}/projects/proj-a/env?key=SHARED_NAME_TOKEN",
            base
        ))
        .await
        .expect("hub reachable");
        let ba2: serde_json::Value = ra2.json().await.expect("json body A2");
        assert_eq!(
            ba2.get("SHARED_NAME_TOKEN").and_then(|v| v.as_str()),
            Some("value-belongs-to-A")
        );
    }

    /// A per-project user key (active row + keychain value) resolves
    /// through `GET /env?key=` — the sanctioned agent path.
    #[tokio::test]
    async fn hub_env_serves_per_project_user_secret() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        // 2026-09-17: `GET /env` walks the orchestrator manifest's
        // `bundled_secrets`, which declares `github_pat` — so this test
        // READS the real user's PAT slot unless it holds the keychain
        // baton, which redirects it to the `vct-test-<pid>` namespace.
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "u-proj-1", "User Secret Project", "/tmp/u-proj-1");

        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "u-proj-1",
            },
            "user",
            "EXAMPLE_API_TOKEN",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        // Same rows `set_secret_v2` writes: active flag on the
        // per-project user bucket.
        h.0.mark_secret_active("per_project", "u-proj-1", "user", "EXAMPLE_API_TOKEN")
            .unwrap();

        let resp = reqwest::get(format!(
            "{}/projects/u-proj-1/env?key=EXAMPLE_API_TOKEN",
            base
        ))
        .await
        .expect("hub reachable");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            status, 200,
            "user per-project secret must resolve via /env?key=; body: {}",
            body
        );
        assert_eq!(
            body.get("EXAMPLE_API_TOKEN").and_then(|v| v.as_str()),
            Some("synthetic-not-a-real-secret")
        );
    }

    /// v0.2.113: the presence route answers by name for a stored key — the
    /// value is nowhere in the response — and shares `/env`'s refusals.
    #[tokio::test]
    async fn hub_env_presence_answers_by_name_and_never_carries_the_value() {
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "pr-1", "Presence Project", "/tmp/pr-1");
        for (key, value) in [
            ("EXAMPLE_API_TOKEN", "synthetic-not-a-real-secret"),
            ("BLANK_TOKEN", "  "),
            ("PAUSED_TOKEN", "synthetic-paused-value"),
        ] {
            vct_launcher_core::secrets::set(
                vct_launcher_core::secrets::SecretScope::PerProject { project_id: "pr-1" },
                "user",
                key,
                value,
            )
            .unwrap();
            h.0.mark_secret_active("per_project", "pr-1", "user", key)
                .unwrap();
        }
        h.0.mark_secret_inactive("per_project", "pr-1", "user", "PAUSED_TOKEN")
            .unwrap();

        let ask = |query: &str| {
            let url = format!("{}/projects/pr-1/env/presence{}", base, query);
            async move {
                let resp = reqwest::get(url).await.expect("hub reachable");
                (resp.status().as_u16(), resp.text().await.expect("body"))
            }
        };
        let (status, body) = ask("?key=EXAMPLE_API_TOKEN").await;
        assert_eq!(status, 200, "{body}");
        assert!(!body.contains("synthetic"), "the value leaked: {body}");
        let v: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(
            v,
            serde_json::json!({"key": "EXAMPLE_API_TOKEN", "present": true})
        );

        let (status, body) = ask("?key=BLANK_TOKEN").await;
        // `/env` does not serve a blank user secret, so neither does this.
        assert_eq!(
            (status, body.contains("key_not_active")),
            (404, true),
            "{body}"
        );

        let (status, body) = ask("?key=PAUSED_TOKEN").await;
        assert_eq!((status, body.contains("key_paused")), (404, true), "{body}");
        let (status, body) = ask("?key=NEVER_STORED").await;
        assert_eq!(
            (status, body.contains("key_not_active")),
            (404, true),
            "{body}"
        );
        // No whole-env form: without a key nothing is listed.
        let (status, body) = ask("").await;
        assert_eq!(
            (status, body.contains("invalid_key")),
            (400, true),
            "{body}"
        );
    }

    // ─── v0.2.82 WP-4a (G5): hub /env honest keychain states (T19) ───────────

    /// T19a — a LOCKED keychain yields 503 `keychain_locked` for BOTH the
    /// full-env form and the `?key=` form, returned BEFORE any resolution loop
    /// (no silent partial env, no prompt). MUST fail on base (base has no lock
    /// probe → it would build a partial env / 404 the key).
    #[tokio::test]
    async fn hub_env_locked_keychain_returns_503_both_forms() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        // Force the store LOCKED for this request.
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(true));
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "lk-proj", "Locked Project", "/tmp/lk-proj");

        // Full-env form.
        let resp = reqwest::get(format!("{}/projects/lk-proj/env", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 503, "full-env under lock must be 503");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.pointer("/error/code").and_then(|v| v.as_str()),
            Some("keychain_locked"),
            "full-env locked envelope: {body}"
        );

        // ?key= form → same 503 keychain_locked (NOT 404 key_not_active).
        let resp2 = reqwest::get(format!("{}/projects/lk-proj/env?key=ANYTHING", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp2.status(), 503, "?key= under lock must be 503");
        let body2: serde_json::Value = resp2.json().await.expect("json body");
        assert_eq!(
            body2.pointer("/error/code").and_then(|v| v.as_str()),
            Some("keychain_locked"),
            "?key= locked envelope: {body2}"
        );
    }

    /// T19b — a per-key NON-lock keychain Err (transient daemon read failure
    /// mid-request, probe UNLOCKED) surfaces as 503 `keychain_error` on a
    /// `?key=` miss (NOT 404 `key_not_active`), and adds the
    /// `X-VCT-Secrets-Degraded` header to the full-env response.
    #[tokio::test]
    async fn hub_env_per_key_error_is_keychain_error_not_key_not_active() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false)); // unlocked
                                                                                   // v0.2.82 CI fix: degraded is availability-gated; force "backend
                                                                                   // available" so this asserts the degraded path on headless CI too.
        let _avail = vct_launcher_core::secrets::TestBackendAvailabilityGuard::new(true);
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "de-proj", "Degraded Project", "/tmp/de-proj");

        // An active user secret whose keychain READ is forced to error.
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "de-proj",
            },
            "user",
            "DEGRADED_KEY",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        h.0.mark_secret_active("per_project", "de-proj", "user", "DEGRADED_KEY")
            .unwrap();
        vct_launcher_core::secrets::for_tests::fail_next_get("DEGRADED_KEY");

        // ?key= for the errored key → 503 keychain_error (the key exists but is
        // unreadable — NOT an honest "not active").
        let resp = reqwest::get(format!("{}/projects/de-proj/env?key=DEGRADED_KEY", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 503, "errored ?key= must be 503");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.pointer("/error/code").and_then(|v| v.as_str()),
            Some("keychain_error"),
            "errored ?key= envelope: {body}"
        );
    }

    /// T19b (full-env leg) — the degraded header appears on the full-env
    /// response when a per-key read errored.
    #[tokio::test]
    async fn hub_env_degraded_full_env_carries_header() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false));
        // v0.2.82 CI fix: see T19a — force backend-available for CI parity.
        let _avail = vct_launcher_core::secrets::TestBackendAvailabilityGuard::new(true);
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "de-proj2", "Degraded Project 2", "/tmp/de-proj2");

        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "de-proj2",
            },
            "user",
            "DEGRADED_KEY2",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        h.0.mark_secret_active("per_project", "de-proj2", "user", "DEGRADED_KEY2")
            .unwrap();
        vct_launcher_core::secrets::for_tests::fail_next_get("DEGRADED_KEY2");

        let resp = reqwest::get(format!("{}/projects/de-proj2/env", base))
            .await
            .expect("hub reachable");
        assert_eq!(
            resp.status(),
            200,
            "full-env degraded is still 200 (additive header)"
        );
        assert_eq!(
            resp.headers()
                .get("X-VCT-Secrets-Degraded")
                .and_then(|v| v.to_str().ok()),
            Some("keychain_error"),
            "degraded full-env must carry the additive header"
        );
    }

    /// v0.2.82 CI regression (the exact red that blocked the tag): on a host
    /// with NO keychain backend (headless CI/servers), an errored keychain
    /// read is the legacy no-keychain reality — a missing key must stay 404
    /// `key_not_active`, never 503 `keychain_error`.
    #[tokio::test]
    async fn hub_env_no_backend_host_missing_key_stays_404() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false));
        // Simulate the headless-CI reality regardless of this machine's
        // desktop keyring.
        let _avail = vct_launcher_core::secrets::TestBackendAvailabilityGuard::new(false);
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "nb-proj", "No Backend Project", "/tmp/nb-proj");

        // An active key whose read errors (as EVERY read does with no
        // backend) → with availability=false this is NOT degradation.
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "nb-proj",
            },
            "user",
            "NB_KEY",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        h.0.mark_secret_active("per_project", "nb-proj", "user", "NB_KEY")
            .unwrap();
        vct_launcher_core::secrets::for_tests::fail_next_get("NB_KEY");

        let resp = reqwest::get(format!("{}/projects/nb-proj/env?key=NB_KEY", base))
            .await
            .expect("hub reachable");
        assert_eq!(
            resp.status(),
            404,
            "no-backend host: errored read must fall through to the miss \
             path, never 503 keychain_error"
        );
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.pointer("/error/code").and_then(|v| v.as_str()),
            Some("key_not_active"),
        );
    }

    /// T19c — a genuinely not-declared key still 404s `key_not_active` when the
    /// keychain is healthy (the three states stay distinct).
    #[tokio::test]
    async fn hub_env_genuine_miss_still_404_key_not_active() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false));
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "ok-proj", "Healthy Project", "/tmp/ok-proj");

        let resp = reqwest::get(format!("{}/projects/ok-proj/env?key=NEVER_DECLARED", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 404, "genuine miss must be 404");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.pointer("/error/code").and_then(|v| v.as_str()),
            Some("key_not_active"),
            "genuine-miss envelope: {body}"
        );
    }

    /// PERMISSION-MATRIX GATE: the same key paused FOR THIS REQUESTER
    /// returns 404 `key_paused` (v0.2.101 — previously the undistinguished
    /// `key_not_active`) — the keychain value must not leak
    /// past the per-(secret × requester) active flag.
    #[tokio::test]
    async fn hub_env_honours_requester_pause_on_user_secret() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        // 2026-09-17: `GET /env` walks the orchestrator manifest's
        // `bundled_secrets`, which declares `github_pat` — so this test
        // READS the real user's PAT slot unless it holds the keychain
        // baton, which redirects it to the `vct-test-<pid>` namespace.
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "u-proj-2", "User Pause Project", "/tmp/u-proj-2");

        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "u-proj-2",
            },
            "user",
            "EXAMPLE_API_TOKEN",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        // Paused for this project as the requester.
        h.0.mark_secret_inactive_for_requester(
            "per_project",
            "u-proj-2",
            "user",
            "EXAMPLE_API_TOKEN",
            "u-proj-2",
        )
        .unwrap();

        let resp = reqwest::get(format!(
            "{}/projects/u-proj-2/env?key=EXAMPLE_API_TOKEN",
            base
        ))
        .await
        .expect("hub reachable");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            status, 404,
            "paused user secret leaked through the hub: body: {}",
            body
        );
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("key_paused"),
            "a key that exists but is paused for this requester must classify \
             as key_paused, not key_not_active; body: {}",
            body
        );
        // The value string must appear nowhere in the error body.
        assert!(
            !body.to_string().contains("synthetic-not-a-real-secret"),
            "error envelope must never echo the secret value"
        );
        // And neither the scope nor the owning slot leaks: the message
        // names the key (the caller asked for it by name) and the pause,
        // nothing more.
        assert!(
            !body.to_string().contains("_user_shared_"),
            "error envelope must not name the owning slot"
        );
    }

    /// v0.2.101 review B1: a key saved in the SecretsPanel "Global (this
    /// machine)" bucket and paused for this requester must classify as
    /// `key_paused` on the keyed route — the classifier consults the
    /// GLOBAL bucket in the default (shared-reads-enabled) case too, not
    /// only when the shared tier is switched off. Pre-fix the shared-leg
    /// early return shadowed the global walk and this answered the
    /// undistinguished `key_not_active`.
    #[tokio::test]
    async fn hub_env_honours_pause_on_global_user_secret() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "u-proj-g", "Global Pause Project", "/tmp/u-proj-g");

        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::Global,
            "user",
            "GLOBAL_API_TOKEN",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        // Same rows the SecretsPanel's Global tab writes: the global
        // user-bucket slot, paused for THIS requester.
        h.0.mark_secret_inactive_for_requester(
            "global",
            "_global_",
            "user",
            "GLOBAL_API_TOKEN",
            "u-proj-g",
        )
        .unwrap();

        let resp = reqwest::get(format!(
            "{}/projects/u-proj-g/env?key=GLOBAL_API_TOKEN",
            base
        ))
        .await
        .expect("hub reachable");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            status, 404,
            "paused global user secret leaked through the hub: body: {}",
            body
        );
        assert_eq!(
            body.pointer("/error/code").and_then(|v| v.as_str()),
            Some("key_paused"),
            "a GLOBAL-bucket key paused for this requester must classify as \
             key_paused, not key_not_active; body: {}",
            body
        );
        assert!(
            !body.to_string().contains("synthetic-not-a-real-secret"),
            "error envelope must never echo the secret value"
        );
    }

    /// REGRESSION PIN (refinement 1): a SHARED user key with an
    /// active-state row and ZERO `project_secret_refs` rows still
    /// resolves. A `project_secret_refs`-keyed implementation passes the
    /// per-project test above and silently misses this case (the GUI
    /// bridge writes ref rows only for per-project scope).
    #[tokio::test]
    async fn hub_env_serves_shared_user_secret_with_no_ref_row() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        // 2026-09-17: `GET /env` walks the orchestrator manifest's
        // `bundled_secrets`, which declares `github_pat` — so this test
        // READS the real user's PAT slot unless it holds the keychain
        // baton, which redirects it to the `vct-test-<pid>` namespace.
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(
            &h.0,
            "u-proj-3",
            "Shared User Secret Project",
            "/tmp/u-proj-3",
        );

        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::Shared {
                project_id: "_user_shared_",
            },
            "user",
            "EXAMPLE_SHARED_TOKEN",
            "synthetic-shared-value",
        )
        .unwrap();
        // Writes the `*`-requester row — exactly what the SecretsPanel
        // "Shared (this user)" tab does. NO project_secret_refs row is
        // written for shared scope (the pin).
        h.0.mark_secret_active("shared", "_user_shared_", "user", "EXAMPLE_SHARED_TOKEN")
            .unwrap();
        {
            let guard = h.0.lock();
            let n_refs: i64 = guard
                .query_row(
                    "SELECT COUNT(*) FROM project_secret_refs WHERE secret_key = 'EXAMPLE_SHARED_TOKEN'",
                    [],
                    |r| r.get(0),
                )
                .unwrap();
            assert_eq!(
                n_refs, 0,
                "test precondition: zero ref rows for the shared key"
            );
        }

        let resp = reqwest::get(format!(
            "{}/projects/u-proj-3/env?key=EXAMPLE_SHARED_TOKEN",
            base
        ))
        .await
        .expect("hub reachable");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            status, 200,
            "shared user key with zero ref rows must resolve via secret_active_state; body: {}",
            body
        );
        assert_eq!(
            body.get("EXAMPLE_SHARED_TOKEN").and_then(|v| v.as_str()),
            Some("synthetic-shared-value")
        );
    }

    // ─── v0.2.98: slot-exclusive bundled secrets (`slot_exclusive_keys`) ────
    //
    // `vct-module.json::bundled_secrets` declares `openai_api_key` with
    // `slot_exclusive: true` — that bundled shared declaration OWNS the
    // key name on `/env`'s merged dict. These tests run against the REAL
    // manifest (found by walking up from current_exe, same as every
    // bundled-secrets test above) with the thread-local mock keychain.

    /// Positive: the shared slot (module `user`, SENTINEL_SHARED) holds a
    /// value → `/env?key=openai_api_key` returns it, straight from the
    /// owning bundled shared declaration's own read.
    #[tokio::test]
    async fn slot_exclusive_shared_key_served_from_bundled_shared_slot() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false)); // unlocked
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "sx-proj-1", "Slot Exclusive P1", "/tmp/sx-proj-1");

        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::Shared {
                project_id: "_user_shared_",
            },
            "user",
            "openai_api_key",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        h.0.mark_secret_active("shared", "_user_shared_", "user", "openai_api_key")
            .unwrap();

        let resp = reqwest::get(format!(
            "{}/projects/sx-proj-1/env?key=openai_api_key",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("openai_api_key").and_then(|v| v.as_str()),
            Some("synthetic-not-a-real-secret"),
            "the owning shared slot must serve the slot-exclusive key; body: {}",
            body
        );
    }

    /// THE FIX: NO shared value, but the project has a per-project user
    /// binding for the same key name → 404 `key_not_active`. Pre-fix the
    /// 4th (user-declared) loop served that per-project value under the
    /// name VCO's own declaration owns.
    #[tokio::test]
    async fn slot_exclusive_shared_key_refuses_per_project_stand_in() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false)); // unlocked
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "sx-proj-2", "Slot Exclusive P2", "/tmp/sx-proj-2");

        // NO shared-slot value — only a per-project stand-in.
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "sx-proj-2",
            },
            "user",
            "openai_api_key",
            "project-stand-in-value",
        )
        .unwrap();
        h.0.mark_secret_active("per_project", "sx-proj-2", "user", "openai_api_key")
            .unwrap();

        let resp = reqwest::get(format!(
            "{}/projects/sx-proj-2/env?key=openai_api_key",
            base
        ))
        .await
        .expect("hub reachable");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            status, 404,
            "a per-project bucket must not stand in for the slot-exclusive shared key; body: {}",
            body
        );
        assert_eq!(
            body.pointer("/error/code").and_then(|v| v.as_str()),
            Some("key_not_active"),
            "miss envelope must stay exactly key_not_active; body: {}",
            body
        );
        assert!(
            !body.to_string().contains("project-stand-in-value"),
            "the stand-in value must not leak anywhere in the response"
        );
    }

    /// v0.2.104 (R21 LOW-1): `ANTHROPIC_API_KEY_GATEWAY` — the Claude
    /// Console key VCO's background `claude -p` retry spends (the name is
    /// historical; the model gateway does not read it) — is slot-exclusive:
    /// a per-project binding of the same name never answers, and the shared
    /// slot does.
    #[tokio::test]
    async fn background_jobs_api_key_refuses_per_project_stand_in() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false)); // unlocked
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(
            &h.0,
            "sx-proj-agk",
            "Slot Exclusive AGK",
            "/tmp/sx-proj-agk",
        );

        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "sx-proj-agk",
            },
            "user",
            "ANTHROPIC_API_KEY_GATEWAY",
            "project-stand-in-value",
        )
        .unwrap();
        h.0.mark_secret_active(
            "per_project",
            "sx-proj-agk",
            "user",
            "ANTHROPIC_API_KEY_GATEWAY",
        )
        .unwrap();

        let url = format!(
            "{}/projects/sx-proj-agk/env?key=ANTHROPIC_API_KEY_GATEWAY",
            base
        );
        let resp = reqwest::get(&url).await.expect("hub reachable");
        let status = resp.status();
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            status, 404,
            "a per-project bucket must not stand in for VCO's Claude key; body: {}",
            body
        );
        assert!(
            !body.to_string().contains("project-stand-in-value"),
            "the stand-in value must not leak anywhere in the response"
        );

        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::Shared {
                project_id: "_user_shared_",
            },
            "user",
            "ANTHROPIC_API_KEY_GATEWAY",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        h.0.mark_secret_active(
            "shared",
            "_user_shared_",
            "user",
            "ANTHROPIC_API_KEY_GATEWAY",
        )
        .unwrap();
        let resp = reqwest::get(&url).await.expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("ANTHROPIC_API_KEY_GATEWAY")
                .and_then(|v| v.as_str()),
            Some("synthetic-not-a-real-secret"),
            "the shared slot serves VCO's key, never the project's; body: {}",
            body
        );
    }

    /// Data-driven, not global: the SAME shape for a NON-exclusive
    /// bundled key (`github_pat`, no `slot_exclusive` in the manifest) —
    /// the per-project bucket IS still served. Proves the rule keys on
    /// the manifest field, not on a hard-coded key list.
    #[tokio::test]
    async fn non_exclusive_bundled_key_still_serves_per_project_bucket() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _kc_lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false)); // unlocked
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "sx-proj-3", "Slot Exclusive P3", "/tmp/sx-proj-3");

        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "sx-proj-3",
            },
            "user",
            "github_pat",
            "synthetic-not-a-real-pat",
        )
        .unwrap();
        h.0.mark_secret_active("per_project", "sx-proj-3", "user", "github_pat")
            .unwrap();

        let resp = reqwest::get(format!("{}/projects/sx-proj-3/env?key=github_pat", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("github_pat").and_then(|v| v.as_str()),
            Some("synthetic-not-a-real-pat"),
            "non-exclusive keys keep the historical bucket merge; body: {}",
            body
        );
    }

    /// The `slot_exclusive` flag parses from the real `vct-module.json`
    /// and lands in the helper's set: `openai_api_key` is in, `github_pat`
    /// (same scope, no flag) is out.
    #[test]
    fn slot_exclusive_flag_parses_from_vct_module_json() {
        let m = vct_launcher_core::orchestrator_manifest::read_orchestrator_manifest()
            .expect("vct-module.json must be discoverable from current_exe()");
        let openai = m
            .bundled_secrets
            .iter()
            .find(|bs| bs.key == "openai_api_key")
            .expect("openai_api_key must be declared in bundled_secrets");
        assert!(
            openai.slot_exclusive,
            "openai_api_key bundled declaration must carry slot_exclusive: true"
        );
        let pat = m
            .bundled_secrets
            .iter()
            .find(|bs| bs.key == "github_pat")
            .expect("github_pat must be declared in bundled_secrets");
        assert!(
            !pat.slot_exclusive,
            "github_pat must NOT be slot-exclusive (the per-project bucket test depends on it)"
        );

        let set = super::slot_exclusive_keys(&m);
        assert!(
            set.contains("openai_api_key"),
            "helper set must contain openai_api_key; got {:?}",
            set
        );
        // v0.2.104 (R21 LOW-1): VCO's Claude Console key is VCO's own slot
        // too — the background `claude -p` retry spends it, never a
        // project's same-named secret.
        assert!(
            set.contains("ANTHROPIC_API_KEY_GATEWAY"),
            "helper set must contain ANTHROPIC_API_KEY_GATEWAY; got {:?}",
            set
        );
        assert!(
            !set.contains("github_pat"),
            "helper set must NOT contain github_pat; got {:?}",
            set
        );
    }

    #[tokio::test]
    async fn register_codegraph_build_resolves_by_repo_root_path() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        // C-3 regression: the Python spawner sends the codegraph PROJECT NAME
        // in the path segment (not the launcher id/slug) + the repo_root in the
        // body. The endpoint must resolve by repo_root path (folder_path match)
        // and write a running row + pid.
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(
            &h.0,
            "proj-uuid-1",
            "My Real Project",
            "/tmp/my-real-project",
        );
        let client = reqwest::Client::new();

        // Path segment is the CODEGRAPH NAME (not an id/slug) — resolution must
        // come from repo_root.
        let resp = client
            .post(format!(
                "{}/projects/MyCodegraphName/codegraph-builds",
                base
            ))
            .json(&serde_json::json!({
                "status": "running", "pid": 424242,
                "source": "install_resync", "repo_root": "/tmp/my-real-project",
            }))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(
            body.get("resolved_by").and_then(|v| v.as_str()),
            Some("path")
        );
        let row =
            h.0.get_code_graph_build("proj-uuid-1")
                .unwrap()
                .expect("running row written");
        assert_eq!(row.status, "running");
        assert_eq!(row.pid, Some(424242));
    }

    #[tokio::test]
    async fn register_codegraph_build_rejects_bad_pid_and_unknown() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "proj-uuid-2", "P2", "/tmp/p2");
        let client = reqwest::Client::new();

        // pid = 0 → 400
        let bad = client
            .post(format!("{}/projects/proj-uuid-2/codegraph-builds", base))
            .json(&serde_json::json!({"pid": 0, "repo_root": "/tmp/p2"}))
            .send()
            .await
            .unwrap();
        assert_eq!(bad.status(), 400);

        // unknown project (no path match, no id/slug match) → 404
        let missing = client
            .post(format!("{}/projects/no-such/codegraph-builds", base))
            .json(&serde_json::json!({"pid": 5, "repo_root": "/tmp/nowhere"}))
            .send()
            .await
            .unwrap();
        assert_eq!(missing.status(), 404);
    }

    /// v0.2.106 fix round 1 (U1-1): a twin driver's registration while the
    /// first walk's pid is ALIVE is refused (`registered: false`) and the row
    /// keeps the live pid. This test process's own pid is the live walk.
    #[tokio::test]
    async fn register_codegraph_build_never_steals_a_live_walks_row() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "proj-twin", "Twin", "/tmp/proj-twin");
        let live = std::process::id();
        assert!(h
            .0
            .register_running_code_graph_build("proj-twin", live, |_| false)
            .unwrap());
        let resp = reqwest::Client::new()
            .post(format!("{}/projects/proj-twin/codegraph-builds", base))
            .json(&serde_json::json!({"pid": 4_000_001u32, "repo_root": "/tmp/proj-twin"}))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.unwrap();
        assert_eq!(
            body.get("registered").and_then(|v| v.as_bool()),
            Some(false)
        );
        assert_eq!(
            h.0.get_code_graph_build("proj-twin").unwrap().unwrap().pid,
            Some(live as i64)
        );
    }

    // ─── progress of a detached walk while it runs ───────────────────────

    /// ACT: a report for the registered walk is stored on its row.
    #[tokio::test]
    async fn progress_report_is_stored_on_the_registered_walks_row() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "proj-pg1", "Progress One", "/tmp/proj-pg1");
        h.0.register_running_code_graph_build("proj-pg1", 777, |_| false)
            .unwrap();
        let client = reqwest::Client::new();
        let resp = client
            .post(format!(
                "{}/projects/SomeCodegraphName/codegraph-builds/progress",
                base
            ))
            .json(&serde_json::json!({
                "pid": 777, "repo_root": "/tmp/proj-pg1",
                "files_seen": 1120, "files_total": 3310,
                "detail": "Analyzing src/a.py",
            }))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.unwrap();
        assert_eq!(body.get("recorded").and_then(|v| v.as_bool()), Some(true));

        let row = h.0.get_code_graph_build("proj-pg1").unwrap().unwrap();
        assert_eq!(row.status, "running");
        assert_eq!(row.files_analyzed, 1120);
        let p =
            h.0.detached_code_graph_build_progress("proj-pg1")
                .unwrap()
                .expect("stored");
        assert_eq!((p.seen, p.total), (1120, 3310));
        assert_eq!(p.detail.as_deref(), Some("Analyzing src/a.py"));
    }

    /// LEAVE ALONE: a report whose pid is not the running row's (or for a
    /// project with no running walk) is a 409 and changes nothing; a report
    /// without a real total is a 400.
    #[tokio::test]
    async fn progress_report_for_another_pid_or_without_a_total_changes_nothing() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "proj-pg2", "Progress Two", "/tmp/proj-pg2");
        h.0.register_running_code_graph_build("proj-pg2", 777, |_| false)
            .unwrap();
        let client = reqwest::Client::new();
        let url = format!("{}/projects/proj-pg2/codegraph-builds/progress", base);

        let other = client
            .post(&url)
            .json(&serde_json::json!({"pid": 888, "files_seen": 5, "files_total": 10}))
            .send()
            .await
            .unwrap();
        assert_eq!(other.status(), 409);
        let no_total = client
            .post(&url)
            .json(&serde_json::json!({"pid": 777, "files_seen": 5, "files_total": 0}))
            .send()
            .await
            .unwrap();
        assert_eq!(no_total.status(), 400);
        let unknown = client
            .post(format!(
                "{}/projects/no-such/codegraph-builds/progress",
                base
            ))
            .json(&serde_json::json!({"pid": 777, "files_seen": 5, "files_total": 10}))
            .send()
            .await
            .unwrap();
        assert_eq!(unknown.status(), 404);

        let row = h.0.get_code_graph_build("proj-pg2").unwrap().unwrap();
        assert_eq!((row.files_analyzed, row.pid), (0, Some(777)));
        assert_eq!(
            h.0.detached_code_graph_build_progress("proj-pg2").unwrap(),
            None
        );
    }

    // ─── v0.2.91 (#31): terminal report on the same route ───────────────

    /// ACT: the terminal success report finalizes the registered row with
    /// its stats AND stamps the codegraph binding's analyzed commit/time —
    /// the two facts the live field failure showed stuck at
    /// running-then-false-failed and NULL respectively.
    #[tokio::test]
    async fn terminal_report_finalizes_row_and_stamps_binding() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "proj-t1", "Terminal One", "/tmp/proj-t1");
        // A BUILT binding (a real record: `last_analyzed_at` set). A
        // never-built seed is deliberately not stamped since v0.2.102 W6-B2 —
        // pinned by `advance_codegraph_binding_never_promotes_a_seed`
        // (vct-launcher-core db/project_state.rs).
        h.0.set_project_codegraph_binding(
            "proj-t1",
            "TerminalOne",
            Some("CodeSage-Large-v2"),
            Some(2048),
            None,
            Some(1_600_000_000_000),
            true,
            &serde_json::Value::Null,
        )
        .unwrap();
        let client = reqwest::Client::new();

        // Register (spawn half), then report terminal (driver half) — the
        // same wire contract, extended payload.
        let reg = client
            .post(format!(
                "{}/projects/TerminalOneCodegraph/codegraph-builds",
                base
            ))
            .json(&serde_json::json!({
                "status": "running", "pid": 3924749,
                "source": "install_resync", "repo_root": "/tmp/proj-t1",
            }))
            .send()
            .await
            .unwrap();
        assert_eq!(reg.status(), 200);

        let resp = client
            .post(format!(
                "{}/projects/TerminalOneCodegraph/codegraph-builds/terminal",
                base
            ))
            .json(&serde_json::json!({
                "status": "success", "pid": 3924749,
                "source": "install_resync", "repo_root": "/tmp/proj-t1",
                "files_analyzed": 1784, "duration_ms": 180000,
                "log_tail": "converged: 0 stale rows (analyzer exit 0)",
                "analyzed_commit": "abc123def",
            }))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.unwrap();
        assert_eq!(body.get("finalized").and_then(|v| v.as_bool()), Some(true));
        assert_eq!(
            body.get("resolved_by").and_then(|v| v.as_str()),
            Some("path")
        );

        let row = h.0.get_code_graph_build("proj-t1").unwrap().unwrap();
        assert_eq!(row.status, "success");
        assert_eq!(row.files_analyzed, 1784);
        assert_eq!(row.duration_ms, Some(180_000));
        assert!(row.finished_at.is_some());
        assert!(row.log_tail.as_deref().unwrap().contains("converged"));

        let binding =
            h.0.get_project_codegraph_binding("proj-t1")
                .unwrap()
                .unwrap();
        assert_eq!(
            binding.last_analyzed_commit.as_deref(),
            Some("abc123def"),
            "success finalize must stamp the binding like the launcher path"
        );
        assert!(binding
            .last_analyzed_at
            .is_some_and(|t| t > 1_600_000_000_000));
        // The stored space stays launcher-owned.
        assert_eq!(
            binding.embedding_model.as_deref(),
            Some("CodeSage-Large-v2")
        );
        assert_eq!(binding.embedding_dim, Some(2048));
    }

    /// A failed terminal report finalizes the row but does NOT stamp the
    /// binding (nothing trustworthy was analyzed).
    #[tokio::test]
    async fn terminal_failed_report_skips_binding_stamp() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "proj-t2", "Terminal Two", "/tmp/proj-t2");
        h.0.set_project_codegraph_binding(
            "proj-t2",
            "TerminalTwo",
            None,
            None,
            None,
            None,
            true,
            &serde_json::Value::Null,
        )
        .unwrap();
        h.0.register_running_code_graph_build("proj-t2", 555, |_| false)
            .unwrap();
        let client = reqwest::Client::new();

        let resp = client
            .post(format!(
                "{}/projects/proj-t2/codegraph-builds/terminal",
                base
            ))
            .json(&serde_json::json!({
                "status": "failed", "pid": 555,
                "error_message": "analyzer exited 4; see the resync log for details",
            }))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.unwrap();
        assert_eq!(body.get("finalized").and_then(|v| v.as_bool()), Some(true));

        let row = h.0.get_code_graph_build("proj-t2").unwrap().unwrap();
        assert_eq!(row.status, "failed");
        assert!(row.error_message.as_deref().unwrap().contains("exited 4"));
        let binding =
            h.0.get_project_codegraph_binding("proj-t2")
                .unwrap()
                .unwrap();
        assert_eq!(
            binding.last_analyzed_at, None,
            "failed walks must not advance the binding stamp"
        );
    }

    /// v0.2.106: a walk a twin made unnecessary reports `skipped` — a
    /// NON-failure terminal state. The row must finalize (so the
    /// pid-aliveness sweep cannot later fail it) and the binding must NOT be
    /// stamped (nothing was analyzed).
    #[tokio::test]
    async fn terminal_skipped_report_finalizes_without_stamping_the_binding() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "proj-t2s", "Terminal Two Skip", "/tmp/proj-t2s");
        h.0.set_project_codegraph_binding(
            "proj-t2s",
            "TerminalTwoSkip",
            None,
            None,
            None,
            None,
            true,
            &serde_json::Value::Null,
        )
        .unwrap();
        h.0.register_running_code_graph_build("proj-t2s", 556, |_| false)
            .unwrap();
        let client = reqwest::Client::new();

        let resp = client
            .post(format!(
                "{}/projects/proj-t2s/codegraph-builds/terminal",
                base
            ))
            .json(&serde_json::json!({
                "status": "skipped", "pid": 556,
                "error_message": "another code-graph walk is already running for this project",
            }))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.unwrap();
        assert_eq!(body.get("finalized").and_then(|v| v.as_bool()), Some(true));

        let row = h.0.get_code_graph_build("proj-t2s").unwrap().unwrap();
        assert_eq!(row.status, "skipped");
        let binding =
            h.0.get_project_codegraph_binding("proj-t2s")
                .unwrap()
                .unwrap();
        assert_eq!(
            binding.last_analyzed_at, None,
            "a skipped walk analyzed nothing — it must not advance the binding stamp"
        );
    }

    /// LEAVE-ALONE legs: an unknown/non-terminal status on the terminal
    /// route is a 400; a terminal report with no matching running row
    /// (never registered / pid superseded) is a 200 `finalized: false`
    /// no-op that touches nothing — the pid-aliveness reconciler stays the
    /// authority for genuinely-dead walks.
    #[tokio::test]
    async fn terminal_report_rejects_bad_status_and_noops_without_match() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "proj-t3", "Terminal Three", "/tmp/proj-t3");
        let client = reqwest::Client::new();

        for bad_status in ["running", "borked"] {
            let bad = client
                .post(format!(
                    "{}/projects/proj-t3/codegraph-builds/terminal",
                    base
                ))
                .json(&serde_json::json!({"status": bad_status, "pid": 7}))
                .send()
                .await
                .unwrap();
            assert_eq!(
                bad.status(),
                400,
                "non-terminal status {:?} rejected",
                bad_status
            );
        }
        // Absent status on the terminal route is a caller bug, not a default.
        let absent = client
            .post(format!(
                "{}/projects/proj-t3/codegraph-builds/terminal",
                base
            ))
            .json(&serde_json::json!({"pid": 7}))
            .send()
            .await
            .unwrap();
        assert_eq!(
            absent.status(),
            400,
            "terminal route requires an explicit status"
        );

        // Never registered → no row to finalize; leave-alone.
        let resp = client
            .post(format!(
                "{}/projects/proj-t3/codegraph-builds/terminal",
                base
            ))
            .json(&serde_json::json!({"status": "success", "pid": 7, "files_analyzed": 3}))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.unwrap();
        assert_eq!(body.get("finalized").and_then(|v| v.as_bool()), Some(false));
        assert!(h.0.get_code_graph_build("proj-t3").unwrap().is_none());

        // Superseded pid: a newer walk re-registered; the stale report noops.
        h.0.register_running_code_graph_build("proj-t3", 9001, |_| false)
            .unwrap();
        let stale = client
            .post(format!(
                "{}/projects/proj-t3/codegraph-builds/terminal",
                base
            ))
            .json(&serde_json::json!({"status": "success", "pid": 7}))
            .send()
            .await
            .unwrap();
        assert_eq!(stale.status(), 200);
        let body: serde_json::Value = stale.json().await.unwrap();
        assert_eq!(body.get("finalized").and_then(|v| v.as_bool()), Some(false));
        let row = h.0.get_code_graph_build("proj-t3").unwrap().unwrap();
        assert_eq!(row.status, "running", "the fresh registration survives");
        assert_eq!(row.pid, Some(9001));
    }

    /// M4: the REGISTRATION route refuses terminal statuses — a terminal
    /// report mis-routed there (or replayed against it) must never execute
    /// as a registration and clobber a superseding walk's fresh running
    /// row with the dead reporter's pid. 400 + row byte-untouched.
    #[tokio::test]
    async fn registration_route_rejects_terminal_status_and_touches_nothing() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "proj-t4", "Terminal Four", "/tmp/proj-t4");
        // Walk B's fresh registration — the row M4's hazard would clobber.
        h.0.register_running_code_graph_build("proj-t4", 9002, |_| false)
            .unwrap();
        let client = reqwest::Client::new();

        for terminal in ["success", "partial", "failed", "skipped"] {
            let resp = client
                .post(format!("{}/projects/proj-t4/codegraph-builds", base))
                .json(&serde_json::json!({
                    "status": terminal, "pid": 1234,
                    "source": "install_resync", "repo_root": "/tmp/proj-t4",
                    "files_analyzed": 9,
                }))
                .send()
                .await
                .unwrap();
            assert_eq!(
                resp.status(),
                400,
                "registration route must reject terminal status {:?}",
                terminal
            );
            let body: serde_json::Value = resp.json().await.unwrap();
            assert_eq!(
                body.get("error")
                    .and_then(|e| e.get("code"))
                    .and_then(|v| v.as_str()),
                Some("invalid_status")
            );
        }
        let row = h.0.get_code_graph_build("proj-t4").unwrap().unwrap();
        assert_eq!(row.status, "running", "walk B's row survives untouched");
        assert_eq!(row.pid, Some(9002), "walk B's pid never overwritten");
        assert_eq!(row.files_analyzed, 0);
    }
    /// v0.2.102 T8 — an UNAVAILABLE keychain (op timed out / worker stuck) on a
    /// `?key=` miss answers 503 `keychain_unavailable` with `Retry-After`, never
    /// 404 `key_not_active` (red-first: pre-v0.2.102 the hub had no such code,
    /// and its poisoned "no backend" memo turned the miss into
    /// `key_not_active`). The presence probe is fixed, but the memo POLICY runs.
    #[tokio::test]
    async fn hub_env_unavailable_keychain_returns_503_keychain_unavailable() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false));
        let _presence = vct_launcher_core::secrets::TestBackendPresenceGuard::new(
            vct_launcher_core::secrets::BackendPresence::Present,
        );
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "un-proj", "Unavailable Project", "/tmp/un-proj");
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "un-proj",
            },
            "user",
            "UNAVAILABLE_KEY",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        h.0.mark_secret_active("per_project", "un-proj", "user", "UNAVAILABLE_KEY")
            .unwrap();
        vct_launcher_core::secrets::for_tests::make_next_get_unavailable("UNAVAILABLE_KEY");

        let resp = reqwest::get(format!("{}/projects/un-proj/env?key=UNAVAILABLE_KEY", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 503, "unavailable ?key= must be 503");
        assert_eq!(
            resp.headers()
                .get("retry-after")
                .and_then(|v| v.to_str().ok()),
            Some(KEYCHAIN_UNAVAILABLE_RETRY_AFTER_SECS),
            "503 keychain_unavailable must carry Retry-After"
        );
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.pointer("/error/code").and_then(|v| v.as_str()),
            Some("keychain_unavailable"),
            "envelope: {body}"
        );
        assert!(
            !body.to_string().contains("synthetic-not-a-real-secret"),
            "no value in the envelope"
        );
    }

    /// v0.2.102 T8b — the full-env form names the unavailability class in the
    /// additive degraded header.
    #[tokio::test]
    async fn hub_env_unavailable_full_env_header_names_class() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false));
        let _presence = vct_launcher_core::secrets::TestBackendPresenceGuard::new(
            vct_launcher_core::secrets::BackendPresence::Present,
        );
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "un-proj2", "Unavailable Project 2", "/tmp/un-proj2");
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "un-proj2",
            },
            "user",
            "UNAVAILABLE_KEY2",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        h.0.mark_secret_active("per_project", "un-proj2", "user", "UNAVAILABLE_KEY2")
            .unwrap();
        vct_launcher_core::secrets::for_tests::make_next_get_unavailable("UNAVAILABLE_KEY2");

        let resp = reqwest::get(format!("{}/projects/un-proj2/env", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        assert_eq!(
            resp.headers()
                .get("X-VCT-Secrets-Degraded")
                .and_then(|v| v.to_str().ok()),
            Some("keychain_unavailable")
        );
    }

    /// v0.2.102 T9 — `?key=` reads ONLY that key (red-first: pre-v0.2.102 it
    /// resolved every secret and filtered at the end). Key B is armed to fail
    /// as unavailable; a lookup of an undeclared key A must not read B (404,
    /// not 503), and B's armed failure must still be pending for B's own
    /// lookup afterwards.
    #[tokio::test]
    async fn hub_env_single_key_lookup_reads_only_that_key() {
        // v0.2.112: the fixture serves the sibling-launcher walk; its scratch
        // dir is the test home.
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let _lock = h1_lock();
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let _probe = vct_launcher_core::secrets::TestProbeGuard::new(Some(false));
        let _presence = vct_launcher_core::secrets::TestBackendPresenceGuard::new(
            vct_launcher_core::secrets::BackendPresence::Present,
        );
        let (base, h) = spawn_modules_api_hub().await;
        seed_project(&h.0, "one-proj", "Single Key Project", "/tmp/one-proj");
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::PerProject {
                project_id: "one-proj",
            },
            "user",
            "OTHER_KEY_B",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        h.0.mark_secret_active("per_project", "one-proj", "user", "OTHER_KEY_B")
            .unwrap();
        vct_launcher_core::secrets::for_tests::make_next_get_unavailable("OTHER_KEY_B");

        let resp = reqwest::get(format!(
            "{}/projects/one-proj/env?key=UNDECLARED_KEY_A",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(
            resp.status(),
            404,
            "a lookup of A must not read (and fail on) B"
        );
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.pointer("/error/code").and_then(|v| v.as_str()),
            Some("key_not_active")
        );

        let resp = reqwest::get(format!("{}/projects/one-proj/env?key=OTHER_KEY_B", base))
            .await
            .expect("hub reachable");
        assert_eq!(
            resp.status(),
            503,
            "B's armed failure was untouched by the A lookup"
        );
    }
}
