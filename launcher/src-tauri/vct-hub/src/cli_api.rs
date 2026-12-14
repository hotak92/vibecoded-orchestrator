//! CLI-focused hub routes.
//!
//! These routes back the `vct` CLI (P6). They expose operations that
//! were previously only callable via the GUI's Tauri commands. The
//! routes are gated by the hub's bearer token (`auth::require_auth`), like
//! the rest of the hub. (Since v0.2.61 the hub binds `0.0.0.0` rather than
//! 127.0.0.1-only — see `server::start_hub_server` — so the token, not the
//! bind address, is the access control.)
//!
//! Design choice: rather than scatter endpoints across modules, the
//! CLI-facing routes live here as a single, self-documenting surface.
//! GUI endpoints elsewhere stay focused on the GUI's needs.
//!
//! Routes:
//!   POST   /cli/projects              — create a project
//!   PATCH  /cli/projects/{id|slug}    — rename a project
//!   DELETE /cli/projects/{id|slug}    — delete a project
//!   POST   /cli/projects/{id|slug}/move — project-move state machine
//!                                       (action=begin|commit|finish|abort;
//!                                       v0.2.92 WP-17 — `commit` is ONE
//!                                       transaction: flip folder_path,
//!                                       re-point the dependent path columns,
//!                                       queue the code-graph rebuild)
//!   GET    /cli/projects/moves        — live (running/flipped) moves
//!   POST   /cli/projects/{id|slug}/rename-collections
//!                                     — v0.2.92 WP-18: ONE transaction that
//!                                       flips name + slug + the KG binding
//!                                       rows + the code-graph prefix. Called
//!                                       only AFTER the collections have been
//!                                       copied and verified.
//!   GET    /cli/audit                 — list audit events (filters via query)
//!   GET    /cli/license               — current tier / license info
//!   POST   /cli/license/activate      — activate a license key
//!   POST   /cli/license/deactivate    — clear local license state
//!   POST   /cli/license/refresh       — force tier re-validation
//!   GET    /cli/hooks/{project_id}    — list hooks for a project
//!   PATCH  /cli/hooks/{hook_id}       — toggle a hook's enforcement (project_id
//!                                       REQUIRED in body — v0.2.91 wave 5: this
//!                                       edits the project's .claude/settings.json
//!                                       through vco_lib.hooks_settings, so the
//!                                       owning project must be known; see
//!                                       `crate::hooks_enforcement`)
//!   GET    /cli/telemetry             — the telemetry master switch (VCT_TELEMETRY
//!                                       in the orchestrator's .env) on/off
//!   POST   /cli/telemetry/consent     — turn the master switch on/off
//!                                       (vco_lib.telemetry_switch, its one writer)
//!   GET    /cli/kg/collections        — auto-detected orchestrator KG collections
//!   POST   /cli/kg/search             — semantic search across one or more KG collections
//!   GET    /cli/codegraph/collections — canonical code-graph collection set
//!   POST   /cli/codegraph/search      — semantic search across code-graph collections

use axum::{
    extract::{Path, Query, State},
    http::StatusCode,
    response::IntoResponse,
    routing::{get, patch, post},
    Json, Router,
};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use super::modules_api::LauncherDbHandle;
use vct_launcher_core::db::models::ProjectHost;
use vct_launcher_core::db::Db;

pub fn router() -> Router<LauncherDbHandle> {
    Router::new()
        // Projects
        .route("/cli/projects", post(create_project))
        .route(
            "/cli/projects/{id_or_slug}",
            patch(rename_project).delete(delete_project),
        )
        // v0.2.106 (review L7): what a delete WOULD remove — `vct-cli project
        // delete` prints it and asks y/N before it sends the DELETE.
        .route(
            "/cli/projects/{id_or_slug}/removal-preview",
            get(removal_preview),
        )
        // v0.2.92 WP-17: the project-move state machine (begin/commit/finish/
        // abort). ONE route rather than four because the four are phases of
        // one operation and must never be reachable out of order — the state
        // machine in `project_moves` enforces the order, and a single
        // endpoint keeps that enforcement in one place.
        .route("/cli/projects/{id_or_slug}/move", post(project_move))
        .route("/cli/projects/moves", get(list_project_moves))
        // v0.2.92 WP-18: the collection-rename FLIP. ONE call, not a state
        // machine, because the rename's claim and its resumable phases live
        // in the project folder's sentinel — the only thing the database has
        // to do is the all-or-nothing flip, and giving it four actions would
        // imply a durability it does not own.
        .route(
            "/cli/projects/{id_or_slug}/rename-collections",
            post(rename_collections),
        )
        // Audit
        .route("/cli/audit", get(list_audit))
        // License
        .route("/cli/license", get(get_license))
        .route("/cli/license/activate", post(activate_license))
        .route("/cli/license/deactivate", post(deactivate_license))
        // Hooks
        .route("/cli/hooks/{project_id}", get(list_hooks_for_project))
        .route("/cli/hooks/{hook_id}/enabled", patch(set_hook_enabled))
        // Telemetry
        .route("/cli/telemetry", get(telemetry_status))
        .route("/cli/telemetry/consent", post(set_telemetry_consent))
        // KG (read-only, auto-detected orchestrator-shaped collections)
        .route("/cli/kg/collections", get(kg_collections))
        .route("/cli/kg/search", post(kg_search))
        // Code graph (canonical 5-collection set)
        .route("/cli/codegraph/collections", get(codegraph_collections))
        .route("/cli/codegraph/search", post(codegraph_search))
}

// ─── Helpers ────────────────────────────────────────────────────────────

fn resolve_project<F>(h: &LauncherDbHandle, id_or_slug: &str, then: F) -> axum::response::Response
where
    F: FnOnce(vct_launcher_core::db::models::ProjectRow) -> axum::response::Response,
{
    let resolved =
        h.0.get_project(id_or_slug)
            .ok()
            .flatten()
            .or_else(|| h.0.get_project_by_slug(id_or_slug).ok().flatten());
    match resolved {
        Some(p) => then(p),
        None => (
            StatusCode::NOT_FOUND,
            Json(serde_json::json!({ "error": "project not found" })),
        )
            .into_response(),
    }
}

// ─── Projects ───────────────────────────────────────────────────────────

#[derive(Deserialize)]
struct CreateProjectReq {
    name: String,
    folder_path: String,
    host: String, // "base" | "mao"
}

#[derive(Serialize)]
struct ProjectOut {
    id: String,
    name: String,
    slug: String,
    folder_path: String,
    host: String,
    module_count: u32,
}

async fn create_project(
    State(h): State<LauncherDbHandle>,
    Json(req): Json<CreateProjectReq>,
) -> impl IntoResponse {
    let host = match ProjectHost::from_str(&req.host) {
        Some(h) => h,
        None => {
            return (
                StatusCode::BAD_REQUEST,
                Json(serde_json::json!({ "error": format!("invalid host: {}", req.host) })),
            )
                .into_response();
        }
    };
    // Migration 013 (v0.2.11): host='orchestrator_root' is reserved.
    // Mirror the guard in `create_project_v2`. The auto-registration
    // path in `Db::open()` is the only sanctioned creator.
    if host == ProjectHost::OrchestratorRoot {
        return (
            StatusCode::BAD_REQUEST,
            Json(serde_json::json!({
                "error": "host='orchestrator_root' is reserved (auto-registered at launcher startup); use 'base' or 'mao' for user projects"
            })),
        )
            .into_response();
    }
    let path = std::path::Path::new(&req.folder_path);
    if !path.is_dir() {
        return (
            StatusCode::BAD_REQUEST,
            Json(serde_json::json!({ "error": "folder_path must be an existing directory" })),
        )
            .into_response();
    }
    let id = Uuid::new_v4().to_string();
    let slug = match h.0.generate_unique_slug(&req.name) {
        Ok(s) => s,
        Err(e) => return (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
    };
    let row = match h
        .0
        .insert_project(&id, &req.name, &req.folder_path, host.clone(), &slug)
    {
        Ok(r) => r,
        Err(e) => return (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
    };
    // v0.2.49 access-matrix Phase 4 (item #10): seed the default
    // kg_collection_access rows for the newly-created project. Without
    // this call, projects created via `vct project create` would have
    // an empty access matrix until the launcher GUI's bundle-populate
    // path ran — meaning the read-gate would reject every KG access
    // (including the project's own KG) until the user manually granted
    // via the GUI access matrix. Mirrors the launcher-side Tauri
    // `create_project_v2` flow, which calls
    // `populate_project_state_from_filesystem` to seed the same rows.
    //
    // Soft-fail: the access matrix is recoverable by the launcher GUI
    // (re-onboarding from the same folder re-triggers the populate path,
    // which is idempotent). A failure here is logged but doesn't reject
    // the project create — matching the existing post-insert audit which
    // is also fire-and-forget.
    if let Err(e) =
        h.0.populate_kg_collection_access_for_project(&row.id, &row.name)
    {
        tracing::warn!(
            project = %row.id,
            name = %row.name,
            error = %e,
            "[vct-hub] populate_kg_collection_access_for_project failed"
        );
    }
    let _ = h.0.audit(
        "project_create",
        Some(&row.id),
        None,
        &serde_json::json!({ "host": host.as_str(), "name": req.name, "slug": slug, "via": "cli" }),
    );
    Json(ProjectOut {
        id: row.id,
        name: row.name,
        slug: row.slug,
        folder_path: row.folder_path,
        host: row.host.as_str().to_string(),
        module_count: 0,
    })
    .into_response()
}

#[derive(Deserialize)]
struct RenameReq {
    new_name: String,
}

async fn rename_project(
    State(h): State<LauncherDbHandle>,
    Path(id_or_slug): Path<String>,
    Json(req): Json<RenameReq>,
) -> axum::response::Response {
    resolve_project(&h, &id_or_slug, |project| {
        let new_slug = match h.0.generate_unique_slug(&req.new_name) {
            Ok(s) => s,
            Err(e) => return (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
        };
        // v0.2.49 access-matrix Step F SB2 fix (L1-F1): capture the
        // OLD project name BEFORE the rename so we can pass it to
        // `propagate_kg_access_on_rename` below. v0.2.89: that helper is
        // now a documented NO-OP (immutable-names ruling — rename touches
        // no access rows; `binding_reconcile` heals pre-.89 phantoms), so
        // this call remains only for surface symmetry. Pre-fix this hub CLI
        // surface NEVER called the propagate helper, leaving orphan
        // kg_collection_access rows referencing the OLD sanitized
        // collection name after every CLI-driven rename. The Tauri
        // sibling at `commands/projects_v2.rs::rename_project_v2`
        // captures the pre-rename name + propagates — this surface
        // now mirrors that discipline via the lifted helper.
        let old_name = project.name.clone();
        if let Err(e) =
            h.0.rename_project(&project.id, &req.new_name, Some(&new_slug))
        {
            return (StatusCode::INTERNAL_SERVER_ERROR, e).into_response();
        }
        // v0.2.49 Step F SB2: propagate the rename into the access
        // matrix via the lifted free fn. Warnings are best-effort
        // logged (no GUI/CLI surface here for them — the boot
        // reconcile is the backup).
        for warn in
            h.0.propagate_kg_access_on_rename(&project.id, &old_name, &req.new_name)
        {
            tracing::warn!(warning = %warn, "[vct-hub] rename access propagation warning");
        }
        let _ = h.0.audit(
            "project_rename",
            Some(&project.id),
            None,
            &serde_json::json!({ "old": project.name, "new": req.new_name, "via": "cli" }),
        );
        let row = match h.0.get_project(&project.id) {
            Ok(Some(r)) => r,
            _ => {
                return (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    "post-rename fetch failed",
                )
                    .into_response()
            }
        };
        let count =
            h.0.list_module_installs_for_project(&row.id)
                .map(|v| v.len() as u32)
                .unwrap_or(0);
        Json(ProjectOut {
            id: row.id,
            name: row.name,
            slug: row.slug,
            folder_path: row.folder_path,
            host: row.host.as_str().to_string(),
            module_count: count,
        })
        .into_response()
    })
}

/// `DELETE /cli/projects/{id|slug}` options — the terminal form's flags
/// (`vct-launcher --remove-project --keep-collections / --leave-unremovable`)
/// plus `confirm`: the caller's proof it asked first (review L7).
#[derive(Deserialize, Default)]
struct DeleteProjectQuery {
    #[serde(default)]
    keep_collections: bool,
    #[serde(default)]
    leave_unremovable: bool,
    /// Owner ruling 2026-11-11 ("never a silent drop"): a removal that DROPS
    /// the project's collections runs only when the request carries
    /// `confirm=true` — `vct-cli project delete` sends it after the y/N
    /// answer or `--yes`. `keep_collections` needs no confirmation.
    #[serde(default)]
    confirm: bool,
}

/// How long one removal may run: it purges the folder and, by default, drops
/// the project's own collections — minutes on a slow disk or a busy Weaviate,
/// never a reason to report a removal that is still running as failed.
const REMOVE_PROJECT_LIMIT: std::time::Duration = std::time::Duration::from_secs(1800);

/// The launcher binary shipped beside this hub (`launcher/dist/<arch>/`).
fn launcher_beside_hub() -> Option<std::path::PathBuf> {
    let exe = std::env::current_exe().ok()?;
    let dir = exe.parent()?;
    let bin = dir.join(format!("vct-launcher{}", std::env::consts::EXE_SUFFIX));
    bin.is_file().then_some(bin)
}

/// The argv tail of `vct-launcher --remove-project` for one project id.
/// `--yes`: the launcher asks "are you sure?" in a terminal (owner ruling
/// 2026-11-11); here the asking was done by the caller — `vct-cli project
/// delete` showed the preview and got a y, or was given `--yes`.
fn remove_project_argv(project_id: &str, q: &DeleteProjectQuery) -> Vec<String> {
    let mut argv = vec!["--remove-project".to_string(), project_id.to_string()];
    if q.keep_collections {
        argv.push("--keep-collections".to_string());
    }
    if q.leave_unremovable {
        argv.push("--leave-unremovable".to_string());
    }
    argv.push("--yes".to_string());
    argv
}

/// The argv tail of the launcher's preview of that removal (changes nothing).
fn removal_preview_argv(project_id: &str, q: &DeleteProjectQuery) -> Vec<String> {
    let mut argv = vec![
        "--remove-project".to_string(),
        project_id.to_string(),
        "--preview".to_string(),
    ];
    if q.keep_collections {
        argv.push("--keep-collections".to_string());
    }
    argv
}

/// How long the preview may run (two dry-run Python calls).
const REMOVE_PREVIEW_LIMIT: std::time::Duration = std::time::Duration::from_secs(600);
/// How long `vct-launcher --remove-project --help` may take (it prints a
/// constant and exits; an older launcher starts its window instead).
const LAUNCHER_PROBE_LIMIT: std::time::Duration = std::time::Duration::from_secs(30);
/// What `--remove-project --help` prints first. MUST MATCH `USAGE` in
/// `launcher/src-tauri/src/remove_project_cli.rs`.
const REMOVE_USAGE_MARK: &str = "usage: vct-launcher --remove-project";

/// Review L6: a launcher from v0.2.105 or older does not know
/// `--remove-project` — it ignores the flag and starts (or hands off to) its
/// window, exits 0 and removes nothing. Ask it for its usage text first; the
/// binaries beside the hub can be from different releases after a partial
/// refresh. `Err` carries the answer for the client.
fn launcher_knows_remove(launcher: &std::path::Path) -> Result<(), String> {
    use vct_launcher_core::process::CommandExt as _;
    let mut cmd = std::process::Command::new(launcher).silent();
    cmd.args(["--remove-project", "--help"]);
    match vct_launcher_core::process::output_bounded(&mut cmd, None, LAUNCHER_PROBE_LIMIT) {
        Ok(o) if String::from_utf8_lossy(&o.stdout).contains(REMOVE_USAGE_MARK) => Ok(()),
        Ok(_) | Err(_) => Err(format!(
            "the launcher binary beside this hub ({}) does not know --remove-project — it is \
             older than this hub (a partial update?), so nothing was removed. Update the \
             orchestrator (both binaries), or use the launcher's Remove from VCO",
            launcher.display()
        )),
    }
}

/// One running removal per project (review M1): a retry while the first is
/// still running — `vct-cli` gave up, the hub did not — must not start a
/// second `vct-launcher --remove-project` on the same folder and row.
fn removals_in_flight() -> &'static std::sync::Mutex<std::collections::HashSet<String>> {
    static SET: std::sync::OnceLock<std::sync::Mutex<std::collections::HashSet<String>>> =
        std::sync::OnceLock::new();
    SET.get_or_init(Default::default)
}

/// Held for the whole removal; dropping it frees the project for the next one.
struct RemovalClaim(String);

impl Drop for RemovalClaim {
    fn drop(&mut self) {
        if let Ok(mut set) = removals_in_flight().lock() {
            set.remove(&self.0);
        }
    }
}

fn claim_removal(project_id: &str) -> Option<RemovalClaim> {
    let mut set = removals_in_flight()
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    set.insert(project_id.to_string())
        .then(|| RemovalClaim(project_id.to_string()))
}

/// Run the launcher's removal and translate its exit contract
/// (`remove_project_cli.rs`: 0 removed, 1 usage / lookup / DB-open error,
/// 2 the removal stopped on a value VCO could not remove, 3 it failed for
/// another reason, 4 not confirmed) into an HTTP answer. A 0 counts only
/// with a report for `project_id` (review L6): anything else is a 502 — never
/// `ok: true` for a removal nobody reported.
fn run_remove_project(
    launcher: &std::path::Path,
    argv: &[String],
    project_id: &str,
) -> (StatusCode, serde_json::Value) {
    use vct_launcher_core::process::CommandExt as _;
    let mut cmd = std::process::Command::new(launcher).silent();
    cmd.args(argv);
    let out = match vct_launcher_core::process::output_bounded(&mut cmd, None, REMOVE_PROJECT_LIMIT)
    {
        Ok(o) => o,
        Err(e) => {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                serde_json::json!({ "ok": false, "error": format!("the removal did not finish: {}", e) }),
            )
        }
    };
    let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
    match out.status.code() {
        Some(0) => {
            let report = serde_json::from_slice::<serde_json::Value>(&out.stdout)
                .unwrap_or(serde_json::Value::Null);
            // The report's `UnregisterReport` serializes camelCase: its id is
            // `projectId` (v0.2.106 review H1 — reading `project_id` here
            // answered 502 for every removal that worked). The key name is
            // shared with the launcher crate's wire test, never hand-spelled.
            if report
                .get(vct_launcher_core::removal_report::REMOVAL_REPORT_PROJECT_ID_KEY)
                .and_then(|v| v.as_str())
                != Some(project_id)
            {
                return (
                    StatusCode::BAD_GATEWAY,
                    serde_json::json!({
                        "ok": false,
                        "error": format!(
                            "the launcher binary exited 0 without a removal report for project {} \
                             (an older launcher that ignores --remove-project?); it may not have \
                             been removed — check `vct-cli project list`. {}",
                            project_id, stderr
                        ),
                    }),
                );
            }
            (
                StatusCode::OK,
                serde_json::json!({ "ok": true, "report": report, "message": stderr }),
            )
        }
        Some(2) => (
            StatusCode::CONFLICT,
            serde_json::json!({ "ok": false, "stopped": true, "error": stderr }),
        ),
        Some(1) => (
            StatusCode::BAD_REQUEST,
            serde_json::json!({ "ok": false, "error": stderr }),
        ),
        Some(3) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            serde_json::json!({ "ok": false, "error": stderr }),
        ),
        Some(4) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            serde_json::json!({
                "ok": false,
                "error": format!("the launcher did not get a confirmation; nothing was changed. {}", stderr),
            }),
        ),
        other => (
            StatusCode::INTERNAL_SERVER_ERROR,
            serde_json::json!({
                "ok": false,
                "error": format!("the removal exited {:?}: {}", other, stderr),
            }),
        ),
    }
}

/// v0.2.106 (Q5): the CLI's delete runs the SAME removal as the GUI's Remove
/// and `vct-launcher --remove-project` — `projects_v2::unregister_project`
/// (VCO's files, settings entries and env lines out of the folder, the
/// project's own collections dropped unless `keep_collections`, the folder
/// and the user's own files kept). It used to delete only the database row,
/// leaving every file VCO put in the folder behind. That removal lives in the
/// launcher crate, so the hub DELEGATES to the launcher binary shipped beside
/// it rather than growing a second implementation; with no such binary it
/// refuses loudly (503) instead of falling back to a row-only delete.
async fn delete_project(
    State(h): State<LauncherDbHandle>,
    Path(id_or_slug): Path<String>,
    Query(q): Query<DeleteProjectQuery>,
) -> axum::response::Response {
    let resolved =
        h.0.get_project(&id_or_slug)
            .ok()
            .flatten()
            .or_else(|| h.0.get_project_by_slug(&id_or_slug).ok().flatten());
    let Some(project) = resolved else {
        return (
            StatusCode::NOT_FOUND,
            Json(serde_json::json!({ "error": "project not found" })),
        )
            .into_response();
    };
    if project.host == ProjectHost::OrchestratorRoot {
        return (
            StatusCode::FORBIDDEN,
            Json(serde_json::json!({
                "ok": false,
                "error": "the orchestrator's own project cannot be removed: its .claude/ is the live install",
            })),
        )
            .into_response();
    }
    // Review L7 + owner ruling 2026-11-11 ("never a silent drop"): a removal
    // that would DROP the project's collections runs only with `confirm=true`
    // — `vct-cli` sends it after the y/N answer or `--yes`; an older client
    // or a script holding the hub token gets a 4xx, never the destructive
    // default. `keep_collections=true` drops nothing and needs no
    // confirmation.
    if !q.keep_collections && !q.confirm {
        return (
            StatusCode::BAD_REQUEST,
            Json(serde_json::json!({
                "ok": false,
                "confirm_required": true,
                "error": "this removal drops the project's Weaviate collections; resend with \
                          confirm=true to confirm the drop (vct-cli sends it after a y answer or \
                          --yes), or with keep_collections=true to keep them. Nothing was changed.",
            })),
        )
            .into_response();
    }
    let Some(launcher) = launcher_beside_hub() else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(serde_json::json!({
                "ok": false,
                "error": format!(
                    "the launcher binary (vct-launcher) is not installed beside this hub, so the \
                     project's files cannot be removed from here; nothing was changed. Use the \
                     launcher's Remove from VCO, or run `vct-launcher --remove-project {}`",
                    project.id
                ),
            })),
        )
            .into_response();
    };
    let Some(claim) = claim_removal(&project.id) else {
        return (
            StatusCode::CONFLICT,
            Json(serde_json::json!({
                "ok": false,
                "busy": true,
                "error": "a removal of this project is already running; wait for it to finish \
                          (`vct-cli project list` shows when the project is gone)",
            })),
        )
            .into_response();
    };
    let argv = remove_project_argv(&project.id, &q);
    let id = project.id.clone();
    // The claim moves INTO the blocking task: a client that disconnects drops
    // this handler, not the removal, so the project stays claimed until the
    // removal really ends (review M1).
    let (status, body) = match tokio::task::spawn_blocking(move || {
        let _claim = claim;
        if let Err(msg) = launcher_knows_remove(&launcher) {
            return (
                StatusCode::BAD_GATEWAY,
                serde_json::json!({ "ok": false, "error": msg }),
            );
        }
        run_remove_project(&launcher, &argv, &id)
    })
    .await
    {
        Ok(answer) => answer,
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            serde_json::json!({ "ok": false, "error": format!("the removal task failed: {}", e) }),
        ),
    };
    // Review L6: the audit row records the OUTCOME, after it is known.
    let _ = h.0.audit(
        "project_delete",
        Some(&project.id),
        None,
        &serde_json::json!({
            "via": "cli",
            "status": status.as_u16(),
            "ok": body.get("ok").and_then(|v| v.as_bool()).unwrap_or(false),
        }),
    );
    (status, Json(body)).into_response()
}

/// Run the launcher's preview of a removal (changes nothing) and return its
/// JSON — required to name the requested project (review L6's rule for the
/// removal itself holds here too).
fn run_removal_preview(
    launcher: &std::path::Path,
    argv: &[String],
    project_id: &str,
) -> (StatusCode, serde_json::Value) {
    use vct_launcher_core::process::CommandExt as _;
    let mut cmd = std::process::Command::new(launcher).silent();
    cmd.args(argv);
    let out = match vct_launcher_core::process::output_bounded(&mut cmd, None, REMOVE_PREVIEW_LIMIT)
    {
        Ok(o) => o,
        Err(e) => {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                serde_json::json!({ "ok": false, "error": format!("the preview did not finish: {}", e) }),
            )
        }
    };
    let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
    if out.status.code() != Some(0) {
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            serde_json::json!({ "ok": false, "error": format!("the preview failed: {}", stderr) }),
        );
    }
    let preview =
        serde_json::from_slice::<serde_json::Value>(&out.stdout).unwrap_or(serde_json::Value::Null);
    if preview.get("project_id").and_then(|v| v.as_str()) != Some(project_id) {
        return (
            StatusCode::BAD_GATEWAY,
            serde_json::json!({
                "ok": false,
                "error": "the launcher binary did not return a removal preview (an older launcher \
                          that does not know --remove-project?); nothing was changed",
            }),
        );
    }
    (
        StatusCode::OK,
        serde_json::json!({ "ok": true, "preview": preview }),
    )
}

/// `GET /cli/projects/{id|slug}/removal-preview[?keep_collections=true]` —
/// what `DELETE` would remove (review L7). Same refusals as the delete.
async fn removal_preview(
    State(h): State<LauncherDbHandle>,
    Path(id_or_slug): Path<String>,
    Query(q): Query<DeleteProjectQuery>,
) -> axum::response::Response {
    let resolved =
        h.0.get_project(&id_or_slug)
            .ok()
            .flatten()
            .or_else(|| h.0.get_project_by_slug(&id_or_slug).ok().flatten());
    let Some(project) = resolved else {
        return (
            StatusCode::NOT_FOUND,
            Json(serde_json::json!({ "error": "project not found" })),
        )
            .into_response();
    };
    if project.host == ProjectHost::OrchestratorRoot {
        return (
            StatusCode::FORBIDDEN,
            Json(serde_json::json!({
                "ok": false,
                "error": "the orchestrator's own project cannot be removed: its .claude/ is the live install",
            })),
        )
            .into_response();
    }
    let Some(launcher) = launcher_beside_hub() else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(serde_json::json!({
                "ok": false,
                "error": "the launcher binary (vct-launcher) is not installed beside this hub, so \
                          the project cannot be removed from here",
            })),
        )
            .into_response();
    };
    let argv = removal_preview_argv(&project.id, &q);
    let id = project.id.clone();
    let (status, body) = match tokio::task::spawn_blocking(move || {
        run_removal_preview(&launcher, &argv, &id)
    })
    .await
    {
        Ok(answer) => answer,
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            serde_json::json!({ "ok": false, "error": format!("the preview task failed: {}", e) }),
        ),
    };
    (status, Json(body)).into_response()
}

// ─── Project move (v0.2.92 WP-17 / W3) ──────────────────────────────────

/// One request against the move state machine.
///
/// FOUR actions rather than one "do the move" call, because the move's safety
/// property IS the ordering and the ordering has to be observable from
/// outside:
///
///   begin   — claim single-flight BEFORE the CLI copies anything, so a
///             concurrent GUI move cannot start behind its back.
///   commit  — ONE transaction: flip `folder_path`, re-point the dependent
///             path columns, queue the code-graph rebuild. All or nothing.
///   finish  — the CLI's post-commit reconciliation ran. Only after this is
///             the move `completed`; a crash before it leaves `flipped`,
///             which is what makes the owed work visible at next boot.
///   abort   — release a claim that never flipped. Refused for a flipped
///             move: the project HAS moved, and recording that as "failed"
///             would tell the next reader the opposite of what happened.
///
/// The launcher's `change_project_path_v2` drives the same four steps against
/// its own `Db` handle. Two surfaces, one order, one core implementation.
#[derive(Deserialize)]
struct MoveReq {
    action: String,
    move_id: String,
    #[serde(default)]
    new_path: String,
    #[serde(default)]
    reason: String,
}

/// How long a `running` claim may sit with no progress before a new move may
/// retire it. Deliberately generous: the pre-commit phases copy a project's
/// user material and run a full bundle install, which on a cold machine is
/// minutes. Retiring a LIVE move's claim would let a second move copy into a
/// second destination and race the first to the flip.
const MOVE_STALE_AFTER_MS: i64 = 6 * 60 * 60 * 1000;

async fn project_move(
    State(h): State<LauncherDbHandle>,
    Path(id_or_slug): Path<String>,
    Json(req): Json<MoveReq>,
) -> axum::response::Response {
    resolve_project(&h, &id_or_slug, |project| {
        if req.move_id.trim().is_empty() {
            return (
                StatusCode::BAD_REQUEST,
                Json(serde_json::json!({ "error": "move_id is required" })),
            )
                .into_response();
        }
        match req.action.as_str() {
            "begin" => {
                if req.new_path.trim().is_empty() {
                    return (
                        StatusCode::BAD_REQUEST,
                        Json(serde_json::json!({
                            "error": "new_path is required for action=begin"
                        })),
                    )
                        .into_response();
                }
                // The destination must exist as a directory before a claim is
                // taken. Creating it here would repeat the create-flow defect
                // that materialised an empty scaffold from a typo'd path and
                // started this whole work package.
                if !std::path::Path::new(&req.new_path).is_dir() {
                    return (
                        StatusCode::BAD_REQUEST,
                        Json(serde_json::json!({
                            "refused": "dst_parent_missing",
                            "error": format!(
                                "new_path must be an existing directory: {}",
                                req.new_path
                            )
                        })),
                    )
                        .into_response();
                }
                match h.0.begin_project_move(
                    &req.move_id,
                    &project.id,
                    &req.new_path,
                    MOVE_STALE_AFTER_MS,
                ) {
                    Ok(row) => Json(serde_json::json!({
                        "move_id": row.id,
                        "project_id": row.project_id,
                        "src": row.src,
                        "dst": row.dst,
                        "status": row.status,
                    }))
                    .into_response(),
                    Err(e) => (
                        StatusCode::CONFLICT,
                        Json(serde_json::json!({
                            "refused": "move_in_flight", "error": e
                        })),
                    )
                        .into_response(),
                }
            }
            "commit" => match h.0.commit_project_move(&req.move_id, &project.id) {
                Ok(report) => Json(serde_json::json!({
                    "move_id": req.move_id,
                    "status": "flipped",
                    "agents_repointed": report.agents_repointed,
                    "skills_repointed": report.skills_repointed,
                    "codegraph_enqueued": report.codegraph_enqueued,
                    "reconcile_warnings": report.reconcile_warnings,
                }))
                .into_response(),
                Err(e) => (
                    StatusCode::CONFLICT,
                    Json(serde_json::json!({ "refused": "commit_failed", "error": e })),
                )
                    .into_response(),
            },
            "finish" => match h.0.finish_project_move(&req.move_id) {
                Ok(()) => Json(serde_json::json!({
                    "move_id": req.move_id, "status": "completed"
                }))
                .into_response(),
                Err(e) => (
                    StatusCode::CONFLICT,
                    Json(serde_json::json!({ "refused": "finish_failed", "error": e })),
                )
                    .into_response(),
            },
            "abort" => match h.0.fail_project_move(&req.move_id, &req.reason) {
                Ok(()) => Json(serde_json::json!({
                    "move_id": req.move_id, "status": "failed"
                }))
                .into_response(),
                Err(e) => (
                    StatusCode::CONFLICT,
                    Json(serde_json::json!({ "refused": "abort_failed", "error": e })),
                )
                    .into_response(),
            },
            other => (
                StatusCode::BAD_REQUEST,
                Json(serde_json::json!({
                    "error": format!(
                        "unknown action '{}' (expected begin|commit|finish|abort)",
                        other
                    )
                })),
            )
                .into_response(),
        }
    })
}

/// Live (`running` / `flipped`) moves, for the boot sweep and the GUI banner.
async fn list_project_moves(State(h): State<LauncherDbHandle>) -> impl IntoResponse {
    match h.0.list_live_project_moves() {
        Ok(rows) => Json(serde_json::json!({ "moves": rows })).into_response(),
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
    }
}

// ─── Audit ──────────────────────────────────────────────────────────────

#[derive(Deserialize)]
struct AuditQuery {
    project_id: Option<String>,
    project_slug: Option<String>,
    actor: Option<String>,
    since_ms: Option<i64>,
    until_ms: Option<i64>,
    search: Option<String>,
    limit: Option<u32>,
}

async fn list_audit(
    State(h): State<LauncherDbHandle>,
    Query(q): Query<AuditQuery>,
) -> impl IntoResponse {
    // Resolve slug -> id if requested
    let pid = if let Some(slug) = &q.project_slug {
        match h.0.get_project_by_slug(slug) {
            Ok(Some(p)) => Some(p.id),
            _ => {
                return (
                    StatusCode::NOT_FOUND,
                    Json(serde_json::json!({ "error": "project (slug) not found" })),
                )
                    .into_response()
            }
        }
    } else {
        q.project_id.clone()
    };
    let limit = q.limit.unwrap_or(500).min(10000);
    match h.0.audit_list(
        pid.as_deref(),
        q.actor.as_deref(),
        q.since_ms,
        q.until_ms,
        q.search.as_deref(),
        limit,
    ) {
        Ok(rows) => {
            let count = rows.len();
            Json(serde_json::json!({ "events": rows, "count": count })).into_response()
        }
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
    }
}

// ─── License ────────────────────────────────────────────────────────────

async fn get_license(State(h): State<LauncherDbHandle>) -> impl IntoResponse {
    match h.0.get_tier_cache() {
        Ok(tier) => Json(serde_json::json!({
            "orchestrator_tier": tier.orchestrator_tier,
            "module_licenses": tier.module_licenses,
            "last_validated": tier.last_validated,
            "last_error": tier.last_error,
        }))
        .into_response(),
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
    }
}

#[derive(Deserialize)]
struct ActivateReq {
    key: String,
}

async fn activate_license(
    State(h): State<LauncherDbHandle>,
    Json(req): Json<ActivateReq>,
) -> impl IntoResponse {
    // Hub does NOT call the remote validate-tier function — that
    // requires Tauri-side network access with the configured Supabase
    // env. The CLI activation flow stores the key and queues a refresh
    // for the GUI to pick up. Document this in the CLI help text.
    let _ = h.0.audit(
        "license_activate",
        None,
        None,
        &serde_json::json!({ "via": "cli", "queued": true }),
    );
    // Persist the key for the launcher to pick up. Path resolves through
    // VCT_STATE_DIR (Bug 14): production launcher uses ~/.vct/, dev
    // launcher uses ~/.vct-dev/, etc. Without this, a dev launcher's
    // Hub server would clobber the production license file.
    let key_path = vct_launcher_core::paths::vct_root_dir().join("license.key");
    if let Some(parent) = key_path.parent() {
        std::fs::create_dir_all(parent).ok();
    }
    if let Err(e) = std::fs::write(&key_path, &req.key) {
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            format!("write license.key: {}", e),
        )
            .into_response();
    }
    let display = key_path.display().to_string();
    Json(serde_json::json!({
        "ok": true,
        "queued": true,
        "note": format!("License key saved to {}. Open the launcher GUI to validate against the licensing service.", display)
    }))
    .into_response()
}

async fn deactivate_license(State(h): State<LauncherDbHandle>) -> impl IntoResponse {
    let key_path = vct_launcher_core::paths::vct_root_dir().join("license.key");
    let _ = std::fs::remove_file(&key_path);
    let _ = h.0.audit(
        "license_deactivate",
        None,
        None,
        &serde_json::json!({ "via": "cli" }),
    );
    Json(serde_json::json!({ "ok": true })).into_response()
}

// ─── Hooks ──────────────────────────────────────────────────────────────

/// `vct-cli hooks list <project>`: one row per hook UNIT (v0.2.104 FINAL4
/// LOW 3), as the launcher's Hooks tab shows them — a hook registered under
/// declared sibling matchers is one row whose `unit_matchers` names the
/// other registrations, and `disable` / `enable` on either id acts on the
/// whole unit (`hooks_enforcement::enforce_hook_toggle`). When the project's
/// settings.json cannot be listed, `unit_fold_partial` carries the reason and
/// only parked units are folded.
async fn list_hooks_for_project(
    State(h): State<LauncherDbHandle>,
    Path(id_or_slug): Path<String>,
) -> axum::response::Response {
    let project = match h
        .0
        .get_project(&id_or_slug)
        .ok()
        .flatten()
        .or_else(|| h.0.get_project_by_slug(&id_or_slug).ok().flatten())
    {
        Some(p) => p,
        None => {
            return (
                StatusCode::NOT_FOUND,
                Json(serde_json::json!({ "error": "project not found" })),
            )
                .into_response()
        }
    };
    match crate::hooks_enforcement::folded_hook_rows(&h.0, &project.id).await {
        Ok((rows, partial)) => {
            let count = rows.len();
            let mut body = serde_json::json!({ "hooks": rows, "count": count });
            if let Some(reason) = partial {
                body["unit_fold_partial"] = serde_json::Value::String(reason);
            }
            Json(body).into_response()
        }
        Err(e) => e.into_response(),
    }
}

#[derive(Deserialize)]
struct HookEnabledReq {
    project_id: Option<String>,
    enabled: bool,
}

/// Toggle a hook's enforcement from the `vct-cli hooks enable/disable` CLI
/// (v0.2.91 wave 5 residual close).
///
/// Pre-fix this called `Db::set_project_hook_enabled(hook_id, enabled)` — a
/// bare mirror-table `UPDATE` that nothing downstream reads, so `vct-cli hooks
/// disable <id>` silently did not stop the hook firing. Real enforcement
/// (`hooks_enforcement::enforce_hook_toggle`) edits the owning project's
/// `.claude/settings.json`, which means the owning project must be known:
/// `project_id` in the body — optional pre-fix because it was only used for
/// the audit log — is now REQUIRED and refused with a clear 400 when
/// absent, rather than silently no-opping. Accepts id OR slug, same as
/// every other `/cli/*` project-scoped route (`resolve_project` is
/// synchronous and this handler needs to `.await` the enforcement call, so
/// the id-or-slug resolution is inlined rather than routed through it).
async fn set_hook_enabled(
    State(h): State<LauncherDbHandle>,
    Path(hook_id): Path<i64>,
    Json(req): Json<HookEnabledReq>,
) -> impl IntoResponse {
    let id_or_slug = match req.project_id.as_deref() {
        Some(p) if !p.is_empty() => p,
        _ => {
            return crate::http_error::error_response(
                StatusCode::BAD_REQUEST,
                "project_id_required",
                "toggling a hook edits .claude/settings.json, which needs the owning \
                 project. Pass `--project <id-or-slug>` (`vct-cli hooks list <project>` to \
                 find it).",
            );
        }
    };
    let project = match h
        .0
        .get_project(id_or_slug)
        .ok()
        .flatten()
        .or_else(|| h.0.get_project_by_slug(id_or_slug).ok().flatten())
    {
        Some(p) => p,
        None => {
            return crate::http_error::error_response(
                StatusCode::NOT_FOUND,
                "project_not_found",
                format!("project not found: {}", id_or_slug),
            );
        }
    };
    match crate::hooks_enforcement::enforce_hook_toggle(&h.0, &project.id, hook_id, req.enabled)
        .await
    {
        Ok(()) => {
            let _ = h.0.audit(
                "hook_set_enabled",
                Some(project.id.as_str()),
                None,
                &serde_json::json!({ "hook_id": hook_id, "enabled": req.enabled, "via": "cli" }),
            );
            Json(serde_json::json!({ "ok": true })).into_response()
        }
        Err(e) => e.into_response(),
    }
}

// ─── Telemetry ──────────────────────────────────────────────────────────

// `vct-cli telemetry status|on|off` is the telemetry MASTER switch (v0.2.111):
// the `VCT_TELEMETRY` line of the orchestrator's `.env`, the line the Stop
// hook `session-stop-telemetry-upload` reads. Read and written only through
// its one home, `python -m vco_lib.telemetry_switch` — the same verb the
// launcher's Preferences / Telemetry page runs
// (`services::vco_lib_bridge::telemetry_master`), so the two cannot disagree.

/// Wall-clock cap for one `vco_lib.telemetry_switch` verb: an interpreter
/// start, one small file read or rewrite (see the launcher's
/// `VCO_LIB_SHORT_VERB_TIMEOUT` for why a cold start may take long).
const TELEMETRY_SWITCH_TIMEOUT_SECS: u64 = 120;

/// Run `python -m vco_lib.telemetry_switch <args> --root <root>` from `cwd`
/// (where `vco_lib` imports: the orchestrator root) and return its JSON
/// reply. The child does not inherit `VCT_TELEMETRY` / `VIBECODED_TELEMETRY`:
/// what is reported is the `.env` switch, as in the launcher, never the hub
/// daemon's own environment.
async fn run_telemetry_switch(
    python: &std::path::Path,
    cwd: &std::path::Path,
    root: &std::path::Path,
    args: &[&str],
) -> Result<serde_json::Value, String> {
    use vct_launcher_core::process::CommandExt as _;
    let mut cmd = tokio::process::Command::new(python).silent();
    cmd.arg("-m")
        .arg("vco_lib.telemetry_switch")
        .args(args)
        .arg("--root")
        .arg(root);
    cmd.env_remove("VCT_TELEMETRY")
        .env_remove("VIBECODED_TELEMETRY");
    cmd.current_dir(cwd);
    cmd.stdin(std::process::Stdio::null());
    cmd.stdout(std::process::Stdio::piped());
    cmd.stderr(std::process::Stdio::piped());
    let out = match tokio::time::timeout(
        std::time::Duration::from_secs(TELEMETRY_SWITCH_TIMEOUT_SECS),
        cmd.output(),
    )
    .await
    {
        Ok(Ok(out)) => out,
        Ok(Err(e)) => {
            return Err(format!(
                "cannot run the telemetry switch ({}): {}",
                python.display(),
                e
            ))
        }
        Err(_) => {
            return Err(format!(
                "the telemetry switch did not finish within {TELEMETRY_SWITCH_TIMEOUT_SECS} s"
            ))
        }
    };
    let stdout = String::from_utf8_lossy(&out.stdout);
    let reply: serde_json::Value = serde_json::from_str(stdout.trim()).map_err(|e| {
        format!(
            "the telemetry switch produced unreadable output ({}). stdout: {} stderr: {}",
            e,
            stdout.trim(),
            String::from_utf8_lossy(&out.stderr).trim()
        )
    })?;
    if reply.get("ok").and_then(serde_json::Value::as_bool) == Some(true) {
        return Ok(reply);
    }
    Err(format!(
        "{} ({})",
        reply
            .get("message")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("the telemetry switch refused"),
        reply
            .get("error")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("unknown")
    ))
}

/// The orchestrator root and its Python, or why the switch cannot be reached.
fn telemetry_switch_home() -> Result<(std::path::PathBuf, std::path::PathBuf), String> {
    let root =
        vct_launcher_core::orchestrator_manifest::orchestrator_install_root().ok_or_else(|| {
            "cannot locate the orchestrator clone (vct-module.json) from the running hub binary — \
         the telemetry switch is the VCT_TELEMETRY line of its .env"
                .to_string()
        })?;
    let python =
        vct_launcher_core::python_resolve::resolve_python_for_vco_lib().ok_or_else(|| {
            "no Python interpreter found for vco_lib — the telemetry switch cannot run".to_string()
        })?;
    Ok((root, python))
}

/// `{"on", "source", "env_file"}` of the master switch, as the Stop hook
/// reads it from the orchestrator's `.env`.
async fn telemetry_status(_state: State<LauncherDbHandle>) -> impl IntoResponse {
    let reply = match telemetry_switch_home() {
        Ok((root, python)) => run_telemetry_switch(&python, &root, &root, &["status"]).await,
        Err(e) => Err(e),
    };
    match reply {
        Ok(v) => Json(serde_json::json!({
            "on": v["on"],
            "source": v["source"],
            "env_file": v["env_file"],
        }))
        .into_response(),
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
    }
}

#[derive(Deserialize)]
struct TelemetryConsentReq {
    /// `vct-cli telemetry on` / `off`: the master switch's new value.
    consent: bool,
}

/// Turn the master switch on / off through its one writer; answers
/// `{"ok": true, "on", "source", "env_file", "action": "set"|"unchanged"}`.
async fn set_telemetry_consent(
    State(h): State<LauncherDbHandle>,
    Json(req): Json<TelemetryConsentReq>,
) -> impl IntoResponse {
    // Literal token arrays: tests/test_v0297_vco_lib_argv_contract.py parses
    // each with the module's real parser.
    let reply = match (telemetry_switch_home(), req.consent) {
        (Ok((root, python)), true) => {
            run_telemetry_switch(&python, &root, &root, &["set", "--on"]).await
        }
        (Ok((root, python)), false) => {
            run_telemetry_switch(&python, &root, &root, &["set", "--off"]).await
        }
        (Err(e), _) => Err(e),
    };
    match reply {
        Ok(v) => {
            let _ = h.0.audit(
                "telemetry_master_set",
                None,
                None,
                &serde_json::json!({ "on": req.consent, "action": v["action"], "via": "cli" }),
            );
            Json(v).into_response()
        }
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
    }
}

// ─── KG / Code-Graph search (CLI proxy to Weaviate) ─────────────────────
//
// The Tauri-side `kg_search` / `codegraph_*` commands talk to the user's
// local Weaviate instance directly. The CLI does the same via the hub —
// this keeps the CLI thin (no Weaviate client lib in `vct-cli`) and
// centralises auditing.
//
// Auth model (judgement call — flagged in the agent report):
//   * `require_kg_read` (the Tauri-side per-collection ACL gate) is
//     enforced for every `/cli/kg/search` collection. The CLI cannot
//     bypass collection ACLs that the GUI has set up.
//   * `/cli/kg/collections` is intentionally NOT gated — listing what's
//     available on Weaviate is read-only metadata and matches what
//     `kg_list_collections` shows in the GUI's KG dashboard.
//   * `/cli/codegraph/*` is NOT gated by `codegraph_check` because the
//     CLI doesn't carry an "acting project" the same way the GUI does;
//     the canonical code-graph collections are the well-known 5 and any
//     project that's allowed to read the launcher hub gets the same
//     view as `code-graph-query` does. (The matrix continues to apply
//     to cross-project Tauri-side queries — this is a CLI-only relax.)
//
// All search routes parameter-escape user input the same way `kg.rs:359`
// does (`query.replace('"', "\\\"")`) and reject empty queries with 400
// before touching Weaviate.

const ORCHESTRATOR_KG_MARKERS: &[&str] = &["title", "node_type", "tags", "typed_links"];
const CODEGRAPH_CLASSES: &[&str] = &[
    "CodeModule",
    "CodeClass",
    "CodeFunction",
    "CodeAPI",
    "CodeInteraction",
];

fn weaviate_url(db: &Db) -> String {
    // v0.2.97: the machine row (`service_endpoints::machine_weaviate_url`),
    // like every other hub surface. The hub reads NO endpoint env var — no
    // `WEAVIATE_URL`, no `VCT_WEAVIATE_URL`: it is a machine-scoped process a
    // project's hook may have started with that project's projected env
    // (service-endpoints plan §4f).
    vct_launcher_core::services::service_endpoints::machine_weaviate_url(db)
}

/// A client for `wurl` (the machine's Weaviate — loopback unless adopted
/// elsewhere): `vct_launcher_core::services::loopback_http::client_for`.
fn weaviate_client(wurl: &str) -> Result<reqwest::Client, String> {
    vct_launcher_core::services::loopback_http::client_for(wurl, std::time::Duration::from_secs(15))
}

/// Hub-side mirror of `commands::kg::require_kg_read`. Same DB table,
/// same semantics. Kept duplicated (rather than imported) because the
/// Tauri-side function is a private helper inside `commands/kg.rs`.
fn require_kg_read(db: &Db, project_id: &str, collection: &str) -> Result<(), String> {
    let level = db.kg_get_access(project_id, collection)?;
    match level.as_deref() {
        Some("read") | Some("write") => Ok(()),
        // R9 (v0.2.76): an ABSENT row (`None`) is a DENY BY DESIGN — the read
        // gate is deny-by-default, so a project with no kg_collection_access
        // row for this collection has no read access. Do NOT align this with
        // the WRITE endpoint's `resolve_default_access_level` fall-through
        // (which fails OPEN to a permissive default when no row exists): the
        // read path must never fabricate access for an ungranted collection.
        _ => Err(format!(
            "project {} has no read access to collection {}",
            project_id, collection
        )),
    }
}

/// Probe Weaviate's `/v1/schema` and return the names of classes that
/// look orchestrator-shaped (have ALL of `title` text, `node_type` text,
/// `tags` text[], `typed_links` object[]). Strict — any class missing
/// even one marker is dropped.
async fn detect_orchestrator_kg_collections(
    client: &reqwest::Client,
    weaviate_url: &str,
) -> Result<Vec<String>, String> {
    let resp = client
        .get(format!("{}/v1/schema", weaviate_url))
        .send()
        .await
        .map_err(|e| format!("weaviate /v1/schema: {}", e))?;
    if !resp.status().is_success() {
        return Err(format!(
            "weaviate /v1/schema returned {}",
            resp.status().as_u16()
        ));
    }
    let schema: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| format!("schema parse: {}", e))?;

    let classes = match schema.get("classes").and_then(|c| c.as_array()) {
        Some(arr) => arr,
        None => return Ok(Vec::new()),
    };

    let mut out = Vec::new();
    for cls in classes {
        let name = match cls.get("class").and_then(|v| v.as_str()) {
            Some(s) if !s.is_empty() => s,
            _ => continue,
        };
        let props = match cls.get("properties").and_then(|p| p.as_array()) {
            Some(a) => a,
            None => continue,
        };
        // Build (name -> dataType[0]) map for lookup.
        let mut by_name: std::collections::HashMap<&str, &str> = std::collections::HashMap::new();
        for p in props {
            let pn = p.get("name").and_then(|v| v.as_str()).unwrap_or("");
            let dt = p
                .get("dataType")
                .and_then(|v| v.as_array())
                .and_then(|a| a.first())
                .and_then(|v| v.as_str())
                .unwrap_or("");
            if !pn.is_empty() {
                by_name.insert(pn, dt);
            }
        }
        let has_all = ORCHESTRATOR_KG_MARKERS.iter().all(|m| {
            let dt = by_name.get(*m).copied().unwrap_or("");
            match *m {
                "title" | "node_type" => dt == "text",
                "tags" => dt == "text[]",
                "typed_links" => dt == "object[]",
                _ => false,
            }
        });
        if has_all {
            out.push(name.to_string());
        }
    }
    out.sort();
    Ok(out)
}

/// Detect which of the canonical code-graph classes (`CodeModule`,
/// `CodeClass`, ...) are actually present on Weaviate. The orchestrator
/// stores these per-project with a namespace prefix
/// (e.g. `MyProject_CodeFunction`). We surface BOTH the bare canonical name
/// and any prefixed variant so callers can search across all projects.
async fn detect_codegraph_collections(
    client: &reqwest::Client,
    weaviate_url: &str,
) -> Result<Vec<String>, String> {
    let resp = client
        .get(format!("{}/v1/schema", weaviate_url))
        .send()
        .await
        .map_err(|e| format!("weaviate /v1/schema: {}", e))?;
    if !resp.status().is_success() {
        return Err(format!(
            "weaviate /v1/schema returned {}",
            resp.status().as_u16()
        ));
    }
    let schema: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| format!("schema parse: {}", e))?;
    let classes = match schema.get("classes").and_then(|c| c.as_array()) {
        Some(arr) => arr,
        None => return Ok(Vec::new()),
    };
    let mut out = Vec::new();
    for cls in classes {
        let name = match cls.get("class").and_then(|v| v.as_str()) {
            Some(s) if !s.is_empty() => s,
            _ => continue,
        };
        // Canonical match OR namespaced suffix match.
        if CODEGRAPH_CLASSES
            .iter()
            .any(|c| name == *c || name.ends_with(&format!("_{}", c)))
        {
            out.push(name.to_string());
        }
    }
    out.sort();
    Ok(out)
}

/// Filter a code-graph collection list by `--scope`:
///   * "all"          → everything (default)
///   * "code"         → CodeModule / CodeClass / CodeFunction (and
///                      `*_CodeModule` / `*_CodeClass` / `*_CodeFunction`)
///   * "interaction"  → CodeAPI / CodeInteraction (and their namespaced
///                      variants)
fn filter_codegraph_by_scope(all: Vec<String>, scope: &str) -> Vec<String> {
    let allowed: &[&str] = match scope {
        "code" => &["CodeModule", "CodeClass", "CodeFunction"],
        "interaction" => &["CodeAPI", "CodeInteraction"],
        _ => return all, // "all" or any unknown → no filter
    };
    all.into_iter()
        .filter(|n| {
            allowed
                .iter()
                .any(|c| n == c || n.ends_with(&format!("_{}", c)))
        })
        .collect()
}

// `fetch_class_count` (the hub-side live Aggregate copy) was removed in
// v0.2.105: the one live-fetch implementation lives in
// `vct_launcher_core::weaviate_counts`. These two routes serve CACHED
// counts only (empty live scope): they carry no acting project whose own
// collections could be counted, and counting every detected class live
// here lazy-loaded every collection on the machine into Weaviate's RAM
// (Weaviate 1.28 loads a class on first query and never unloads it). The
// cache is filled by the launcher's KG/codegraph views (own/shared/
// granted classes) and by its explicit "Refresh counts" action.

#[derive(Serialize)]
struct CollectionSummary {
    name: String,
    /// `None` = never counted.
    node_count: Option<u64>,
    /// Epoch-ms moment the count was measured (`None` with a `None` count).
    counted_at: Option<i64>,
}

/// Cached-count summary rows for `names` — the twins' shared read path.
/// Never touches Weaviate's GraphQL endpoint.
fn cached_summaries(db: &Db, names: Vec<String>) -> Vec<CollectionSummary> {
    names
        .into_iter()
        .map(|name| {
            let cached = db.collection_count_get(&name).ok().flatten();
            CollectionSummary {
                node_count: cached.as_ref().map(|c| c.count),
                counted_at: cached.map(|c| c.counted_at),
                name,
            }
        })
        .collect()
}

async fn kg_collections(state: State<LauncherDbHandle>) -> axum::response::Response {
    let wurl = weaviate_url(&state.0 .0);
    let client = match weaviate_client(&wurl) {
        Ok(c) => c,
        Err(e) => return (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
    };
    let names = match detect_orchestrator_kg_collections(&client, &wurl).await {
        Ok(v) => v,
        Err(e) => {
            return (
                StatusCode::SERVICE_UNAVAILABLE,
                Json(serde_json::json!({ "error": e })),
            )
                .into_response()
        }
    };
    let out = cached_summaries(&state.0 .0, names);
    let count = out.len();
    Json(serde_json::json!({ "collections": out, "count": count })).into_response()
}

async fn codegraph_collections(state: State<LauncherDbHandle>) -> axum::response::Response {
    let wurl = weaviate_url(&state.0 .0);
    let client = match weaviate_client(&wurl) {
        Ok(c) => c,
        Err(e) => return (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
    };
    let names = match detect_codegraph_collections(&client, &wurl).await {
        Ok(v) => v,
        Err(e) => {
            return (
                StatusCode::SERVICE_UNAVAILABLE,
                Json(serde_json::json!({ "error": e })),
            )
                .into_response()
        }
    };
    let out = cached_summaries(&state.0 .0, names);
    let count = out.len();
    Json(serde_json::json!({ "collections": out, "count": count })).into_response()
}

#[derive(Deserialize)]
struct KgSearchReq {
    /// Project context. Required because we enforce per-collection ACLs
    /// via `kg_collection_access` (see `commands/kg.rs`).
    project_id: String,
    /// Optional. Empty / missing → auto-detect orchestrator-shaped
    /// classes from `/v1/schema`.
    #[serde(default)]
    collections: Option<Vec<String>>,
    query: String,
    #[serde(default)]
    limit: Option<u32>,
}

#[derive(Serialize)]
struct KgHit {
    id: String,
    title: String,
    node_type: String,
    tags: Vec<String>,
    collection: String,
    excerpt: String,
    file_path: Option<String>,
}

async fn kg_search(
    State(h): State<LauncherDbHandle>,
    Json(req): Json<KgSearchReq>,
) -> axum::response::Response {
    let query = req.query.trim();
    if query.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(serde_json::json!({ "error": "query must be non-empty" })),
        )
            .into_response();
    }
    let limit = req.limit.unwrap_or(20).min(100);

    let wurl = weaviate_url(&h.0);
    let client = match weaviate_client(&wurl) {
        Ok(c) => c,
        Err(e) => return (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
    };

    let (collections, auto_detected) = match req.collections.clone() {
        Some(v) if !v.is_empty() => (v, false),
        _ => match detect_orchestrator_kg_collections(&client, &wurl).await {
            Ok(v) => (v, true),
            Err(e) => {
                return (
                    StatusCode::SERVICE_UNAVAILABLE,
                    Json(serde_json::json!({ "error": e })),
                )
                    .into_response()
            }
        },
    };

    // ACL gate: every collection must have `read` or `write` for this
    // project. We deliberately fail the entire request on the first
    // unauthorised collection rather than silently dropping it — the
    // user explicitly asked for a list (or accepted auto-detect) and a
    // partial-success response would mask a misconfigured grant.
    for c in &collections {
        if let Err(e) = require_kg_read(&h.0, &req.project_id, c) {
            return (
                StatusCode::FORBIDDEN,
                Json(serde_json::json!({ "error": e })),
            )
                .into_response();
        }
    }

    // Validate class names — Weaviate class names match
    // [A-Za-z][A-Za-z0-9_]*. Reject anything else early; this is the
    // last gate before string-interpolating the class into a GraphQL
    // query, so the safety check matters.
    for c in &collections {
        if !is_valid_class_name(c) {
            return (
                StatusCode::BAD_REQUEST,
                Json(serde_json::json!({
                    "error": format!("invalid collection name: {}", c)
                })),
            )
                .into_response();
        }
    }

    let safe_query = query.replace('\\', "\\\\").replace('"', "\\\"");
    let mut hits: Vec<KgHit> = Vec::new();
    for collection in &collections {
        let q = format!(
            "{{ Get {{ {cls}(nearText: {{concepts: [\"{q}\"]}}, limit: {lim}) \
                {{ title node_type tags content file_path _additional {{ id }} }} }} }}",
            cls = collection,
            q = safe_query,
            lim = limit,
        );
        let resp = client
            .post(format!("{}/v1/graphql", wurl))
            .json(&serde_json::json!({ "query": q }))
            .send()
            .await;
        let body: serde_json::Value = match resp {
            Ok(r) => r.json().await.unwrap_or(serde_json::json!({})),
            Err(_) => continue,
        };
        let empty: Vec<serde_json::Value> = vec![];
        let items = body
            .pointer(&format!("/data/Get/{}", collection))
            .and_then(|v| v.as_array())
            .unwrap_or(&empty);
        for item in items {
            let id = item
                .pointer("/_additional/id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let title = item
                .get("title")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            if id.is_empty() || title.is_empty() {
                continue;
            }
            hits.push(KgHit {
                id,
                title,
                node_type: item
                    .get("node_type")
                    .and_then(|v| v.as_str())
                    .unwrap_or("concept")
                    .to_string(),
                tags: item
                    .get("tags")
                    .and_then(|v| v.as_array())
                    .map(|a| {
                        a.iter()
                            .filter_map(|t| t.as_str().map(str::to_string))
                            .collect()
                    })
                    .unwrap_or_default(),
                collection: collection.clone(),
                excerpt: item
                    .get("content")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .chars()
                    .take(300)
                    .collect(),
                file_path: item
                    .get("file_path")
                    .and_then(|v| v.as_str())
                    .map(str::to_string),
            });
        }
    }

    // Audit: write a single row per call. Truncate the query to 200
    // chars so we don't blow up the audit table on accidental dumps.
    let q_for_audit: String = query.chars().take(200).collect();
    let _ = h.0.audit(
        "cli.kg.search",
        Some(&req.project_id),
        None,
        &serde_json::json!({
            "via": "cli",
            "collections": collections,
            "auto_detected": auto_detected,
            "query": q_for_audit,
            "result_count": hits.len(),
        }),
    );

    let count = hits.len();
    Json(serde_json::json!({
        "hits": hits,
        "count": count,
        "auto_detected_collections": if auto_detected { Some(&collections) } else { None },
        "collections_searched": collections,
    }))
    .into_response()
}

#[derive(Deserialize)]
struct CodegraphSearchReq {
    /// Project context. Used for audit attribution. We don't apply the
    /// `codegraph_check` access matrix here — see top-of-file note.
    project_id: String,
    #[serde(default)]
    collections: Option<Vec<String>>,
    query: String,
    /// "all" (default) | "code" | "interaction"
    #[serde(default)]
    scope: Option<String>,
    #[serde(default)]
    limit: Option<u32>,
}

#[derive(Serialize)]
struct CodegraphHit {
    id: String,
    label: String,
    entity_type: String,
    collection: String,
    file_path: Option<String>,
    project: Option<String>,
}

async fn codegraph_search(
    State(h): State<LauncherDbHandle>,
    Json(req): Json<CodegraphSearchReq>,
) -> axum::response::Response {
    let query = req.query.trim();
    if query.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(serde_json::json!({ "error": "query must be non-empty" })),
        )
            .into_response();
    }
    let limit = req.limit.unwrap_or(20).min(100);
    let scope = req.scope.clone().unwrap_or_else(|| "all".to_string());
    if !matches!(scope.as_str(), "all" | "code" | "interaction") {
        return (
            StatusCode::BAD_REQUEST,
            Json(serde_json::json!({
                "error": format!("invalid scope: {} (expected all|code|interaction)", scope)
            })),
        )
            .into_response();
    }

    let wurl = weaviate_url(&h.0);
    let client = match weaviate_client(&wurl) {
        Ok(c) => c,
        Err(e) => return (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
    };

    let (collections, auto_detected) = match req.collections.clone() {
        Some(v) if !v.is_empty() => (filter_codegraph_by_scope(v, &scope), false),
        _ => match detect_codegraph_collections(&client, &wurl).await {
            Ok(v) => (filter_codegraph_by_scope(v, &scope), true),
            Err(e) => {
                return (
                    StatusCode::SERVICE_UNAVAILABLE,
                    Json(serde_json::json!({ "error": e })),
                )
                    .into_response()
            }
        },
    };

    for c in &collections {
        if !is_valid_class_name(c) {
            return (
                StatusCode::BAD_REQUEST,
                Json(serde_json::json!({
                    "error": format!("invalid collection name: {}", c)
                })),
            )
                .into_response();
        }
    }

    let safe_query = query.replace('\\', "\\\\").replace('"', "\\\"");
    let mut hits: Vec<CodegraphHit> = Vec::new();
    for collection in &collections {
        // Pick a label field that exists on the class. Module → path,
        // Class/Function → full_name, API/Interaction → endpoint.
        let entity_type = entity_type_for(collection);
        let label_field = match entity_type.as_str() {
            "CodeModule" => "path",
            "CodeClass" | "CodeFunction" => "full_name",
            "CodeAPI" | "CodeInteraction" => "endpoint",
            _ => "name",
        };
        let q = format!(
            "{{ Get {{ {cls}(nearText: {{concepts: [\"{q}\"]}}, limit: {lim}) \
                {{ {label} project _additional {{ id }} }} }} }}",
            cls = collection,
            q = safe_query,
            lim = limit,
            label = label_field,
        );
        let resp = client
            .post(format!("{}/v1/graphql", wurl))
            .json(&serde_json::json!({ "query": q }))
            .send()
            .await;
        let body: serde_json::Value = match resp {
            Ok(r) => r.json().await.unwrap_or(serde_json::json!({})),
            Err(_) => continue,
        };
        let empty: Vec<serde_json::Value> = vec![];
        let items = body
            .pointer(&format!("/data/Get/{}", collection))
            .and_then(|v| v.as_array())
            .unwrap_or(&empty);
        for item in items {
            let id = item
                .pointer("/_additional/id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let label = item
                .get(label_field)
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            if id.is_empty() || label.is_empty() {
                continue;
            }
            hits.push(CodegraphHit {
                id,
                label,
                entity_type: entity_type.clone(),
                collection: collection.clone(),
                file_path: item
                    .get("path")
                    .and_then(|v| v.as_str())
                    .map(str::to_string),
                project: item
                    .get("project")
                    .and_then(|v| v.as_str())
                    .map(str::to_string),
            });
        }
    }

    let q_for_audit: String = query.chars().take(200).collect();
    let _ = h.0.audit(
        "cli.codegraph.search",
        Some(&req.project_id),
        None,
        &serde_json::json!({
            "via": "cli",
            "collections": collections,
            "auto_detected": auto_detected,
            "scope": scope,
            "query": q_for_audit,
            "result_count": hits.len(),
        }),
    );

    let count = hits.len();
    Json(serde_json::json!({
        "hits": hits,
        "count": count,
        "scope": scope,
        "auto_detected_collections": if auto_detected { Some(&collections) } else { None },
        "collections_searched": collections,
    }))
    .into_response()
}

/// Map a (possibly namespaced) Weaviate class name back to one of the
/// canonical code-graph entity types. Used to label hits with a stable
/// type tag the CLI consumer can switch on.
fn entity_type_for(class: &str) -> String {
    for c in CODEGRAPH_CLASSES {
        if class == *c || class.ends_with(&format!("_{}", c)) {
            return (*c).to_string();
        }
    }
    "Unknown".to_string()
}

/// Weaviate class-name validity: starts with ASCII letter, then ASCII
/// letters/digits/underscore. We use this as a defence-in-depth gate
/// before string-interpolating the class into GraphQL — the existing
/// `commands/kg.rs` codepath relies on the schema-derived list and
/// doesn't validate, but the CLI accepts a user-supplied
/// `--collections` list so we have to be stricter here.
fn is_valid_class_name(s: &str) -> bool {
    if s.is_empty() {
        return false;
    }
    let mut chars = s.chars();
    let first = chars.next().unwrap();
    if !first.is_ascii_alphabetic() {
        return false;
    }
    chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// v0.2.111: `vct-cli telemetry on|off|status` drive the real master switch (the
/// `VCT_TELEMETRY` line of the orchestrator's `.env`) through its one Python
/// home — before, they read and wrote a `telemetry.json` nothing else read.
#[cfg(test)]
mod cli_telemetry_tests {
    use super::*;

    fn checkout() -> std::path::PathBuf {
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..")
    }

    fn python() -> std::path::PathBuf {
        vct_launcher_core::python_resolve::resolve_python_for_vco_lib()
            .expect("a Python for vco_lib (the telemetry switch's home)")
    }

    #[tokio::test]
    async fn on_sets_the_env_line_status_reads_it_and_a_second_on_writes_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let env = dir.path().join(".env");
        std::fs::write(
            &env,
            "OPENAI_API_KEY=sk-canary-not-real\nVCT_TELEMETRY=false\n",
        )
        .unwrap();

        let v = run_telemetry_switch(&python(), &checkout(), dir.path(), &["status"])
            .await
            .unwrap();
        assert_eq!(
            (v["on"].as_bool(), v["source"].as_str()),
            (Some(false), Some("env_file"))
        );

        let v = run_telemetry_switch(&python(), &checkout(), dir.path(), &["set", "--on"])
            .await
            .unwrap();
        assert_eq!(
            (v["on"].as_bool(), v["action"].as_str()),
            (Some(true), Some("set"))
        );
        assert_eq!(
            std::fs::read_to_string(&env).unwrap(),
            "OPENAI_API_KEY=sk-canary-not-real\nVCT_TELEMETRY=true\n"
        );
        assert!(
            !v.to_string().contains("sk-canary"),
            "the reply never carries the file's content"
        );

        let v = run_telemetry_switch(&python(), &checkout(), dir.path(), &["set", "--on"])
            .await
            .unwrap();
        assert_eq!(v["action"].as_str(), Some("unchanged"));
        let v = run_telemetry_switch(&python(), &checkout(), dir.path(), &["set", "--off"])
            .await
            .unwrap();
        assert_eq!(
            (v["on"].as_bool(), v["action"].as_str()),
            (Some(false), Some("set"))
        );
    }

    #[tokio::test]
    async fn without_an_env_file_the_switch_refuses_and_creates_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let err = run_telemetry_switch(&python(), &checkout(), dir.path(), &["set", "--on"])
            .await
            .unwrap_err();
        assert!(
            err.contains("set_failed") && err.contains("installer"),
            "{err}"
        );
        assert!(!dir.path().join(".env").exists());
    }
}

#[cfg(test)]
mod cli_kg_tests {
    use super::*;

    /// v0.2.97: the CLI's Weaviate URL is the machine row and nothing else —
    /// not `WEAVIATE_URL`, not `VCT_WEAVIATE_URL`, not a retired
    /// `weaviate.port_override`. With no row on this in-memory harness DB
    /// the resolver's harness guard answers the unroutable sentinel.
    #[test]
    fn weaviate_url_resolver_is_the_machine_row() {
        use vct_launcher_core::db::service_endpoints::{EndpointMode, ServiceEndpointRow};
        let _g = vct_launcher_core::test_env::state_dir_guard_with(&[
            (
                vct_launcher_core::services::service_endpoints::STATEMENT_ENV,
                Some("http://statement.invalid:1"),
            ),
            ("WEAVIATE_URL", Some("http://transport.invalid:2")),
        ]);
        let db = vct_launcher_core::db::Db::open_in_memory().unwrap();
        assert_eq!(weaviate_url(&db), "http://127.0.0.1:9");

        let mut row = ServiceEndpointRow::new(
            "weaviate",
            EndpointMode::AdoptedExternal,
            "weaviate.lan",
            8090,
        );
        row.grpc_port = Some(50051);
        db.service_endpoint_seed_for_tests(&row).unwrap();
        assert_eq!(weaviate_url(&db), "http://weaviate.lan:8090");

        db.app_state_set("weaviate.port_override", "18081").unwrap();
        assert_eq!(weaviate_url(&db), "http://weaviate.lan:8090");
    }

    #[test]
    fn class_name_validation_accepts_canonical_and_namespaced() {
        assert!(is_valid_class_name("CodeFunction"));
        assert!(is_valid_class_name("MyProject_CodeFunction"));
        // Canonical v0.2.23 B1 capital-C casing.
        assert!(is_valid_class_name("VibeCodedOrchestrator_KnowledgeGraph"));
        // v0.2.12–v0.2.22 lowercase-c casing — still a valid class name
        // shape; the name validator doesn't care about casing semantics.
        assert!(is_valid_class_name("VibecodedOrchestrator_KnowledgeGraph"));
    }

    #[test]
    fn class_name_validation_rejects_injection_attempts() {
        // GraphQL injection / quote escape attempts must fail BEFORE
        // hitting Weaviate. These are the actual payloads a manual
        // tester would try first.
        assert!(!is_valid_class_name(""));
        assert!(!is_valid_class_name("Foo Bar"));
        assert!(!is_valid_class_name("Foo)) malicious(("));
        assert!(!is_valid_class_name("Foo\"; #"));
        assert!(!is_valid_class_name("Foo'; DROP --"));
        assert!(!is_valid_class_name("0DigitsFirst"));
        assert!(!is_valid_class_name("Foo-Bar")); // hyphen disallowed
        assert!(!is_valid_class_name("Foo.Bar"));
    }

    #[test]
    fn entity_type_collapses_namespaced_variants() {
        assert_eq!(entity_type_for("CodeFunction"), "CodeFunction");
        assert_eq!(entity_type_for("MyProject_CodeFunction"), "CodeFunction");
        assert_eq!(entity_type_for("Foo_Bar_CodeAPI"), "CodeAPI");
        assert_eq!(entity_type_for("RandomClass"), "Unknown");
    }

    #[test]
    fn scope_filter_code_keeps_only_module_class_function() {
        let all = vec![
            "CodeModule".to_string(),
            "CodeClass".to_string(),
            "CodeFunction".to_string(),
            "CodeAPI".to_string(),
            "CodeInteraction".to_string(),
            "MyProject_CodeFunction".to_string(),
            "MyProject_CodeAPI".to_string(),
        ];
        let kept = filter_codegraph_by_scope(all, "code");
        assert!(kept.contains(&"CodeModule".to_string()));
        assert!(kept.contains(&"CodeClass".to_string()));
        assert!(kept.contains(&"CodeFunction".to_string()));
        assert!(kept.contains(&"MyProject_CodeFunction".to_string()));
        assert!(!kept.contains(&"CodeAPI".to_string()));
        assert!(!kept.contains(&"CodeInteraction".to_string()));
        assert!(!kept.contains(&"MyProject_CodeAPI".to_string()));
    }

    #[test]
    fn scope_filter_interaction_keeps_only_api_and_interaction() {
        let all = vec![
            "CodeModule".to_string(),
            "CodeFunction".to_string(),
            "CodeAPI".to_string(),
            "CodeInteraction".to_string(),
            "MyProject_CodeAPI".to_string(),
        ];
        let kept = filter_codegraph_by_scope(all, "interaction");
        assert!(kept.contains(&"CodeAPI".to_string()));
        assert!(kept.contains(&"CodeInteraction".to_string()));
        assert!(kept.contains(&"MyProject_CodeAPI".to_string()));
        assert!(!kept.contains(&"CodeModule".to_string()));
        assert!(!kept.contains(&"CodeFunction".to_string()));
        assert_eq!(kept.len(), 3);
    }

    #[test]
    fn scope_filter_all_returns_input_unchanged() {
        let all = vec!["CodeModule".to_string(), "CodeAPI".to_string()];
        let kept = filter_codegraph_by_scope(all.clone(), "all");
        assert_eq!(kept, all);
    }
}

// ─── Integration tests: real hub + real local Weaviate ──────────────────
//
// These tests spawn the axum router (cli_api + a stubbed-but-real
// `LauncherDbHandle`) on a random port and hit it with reqwest. The
// default harness (`spawn_test_hub`) points every service at the
// unroutable sentinel; a test that needs a Weaviate stands up a fake one
// and seeds its row. Only the tests marked
// `#[ignore = "requires local Weaviate at localhost:8081"]` talk to a real
// local Weaviate, through `spawn_real_weaviate_hub` — an explicit opt-in
// that `cargo test -- --ignored` runs and the default run never does.

#[cfg(test)]
mod cli_kg_integration_tests {
    use super::*;
    use axum::Router;
    use std::sync::Arc;

    /// Spin up the cli_api router on a random local port. Returns
    /// (base_url, db_handle). The DB is in-memory and isolated per test.
    async fn spawn_test_hub() -> (String, LauncherDbHandle) {
        let db = Db::open_in_memory().expect("in-memory db");
        // Every service at the unroutable sentinel: no harness request can
        // reach a real local Weaviate. A test that needs a (fake) Weaviate
        // seeds its row; the `#[ignore]`d real-Weaviate tests opt in by name
        // through `spawn_real_weaviate_hub`.
        db.seed_sentinel_service_endpoints_for_tests()
            .expect("seed sentinel rows");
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

    /// Point this harness's Weaviate row at `url` (`http://host:port`).
    fn seed_weaviate_row(handle: &LauncherDbHandle, url: &str) {
        use vct_launcher_core::db::service_endpoints::{EndpointMode, ServiceEndpointRow};
        let authority = url.trim_start_matches("http://");
        let (host, port) = authority.rsplit_once(':').expect("http://host:port");
        let mut row = ServiceEndpointRow::new(
            "weaviate",
            EndpointMode::AdoptedExternal,
            host,
            port.parse().expect("port"),
        );
        row.grpc_port = Some(50051);
        handle
            .0
            .service_endpoint_seed_for_tests(&row)
            .expect("seed weaviate row");
    }

    /// The `#[ignore = "requires local Weaviate at localhost:8081"]` tests
    /// only: a harness whose Weaviate row names the REAL local instance. An
    /// explicit opt-in by name — the default harness can never reach it.
    async fn spawn_real_weaviate_hub() -> (String, LauncherDbHandle) {
        let (base, handle) = spawn_test_hub().await;
        seed_weaviate_row(&handle, "http://localhost:8081");
        (base, handle)
    }

    // v0.2.97: `lock_real_weaviate` / `TEST_ENV_LOCK` are gone. They
    // ordered the real-Weaviate tests against tests that re-pointed the
    // hub by mutating `WEAVIATE_URL`; the hub reads no endpoint env var
    // now, and each harness states its Weaviate in its own in-memory DB, so
    // there is nothing left to order.

    // v0.2.96 (L-15): `weaviate_reachable()` lived here — a runtime probe
    // whose docstring said "tests use this to short-circuit when running in
    // an offline environment". No test ever called it: every test that needs
    // the real Weaviate carries `#[ignore = "requires local Weaviate at
    // localhost:8081"]` instead, which is the SUPERSEDING mechanism and the
    // better one. `#[ignore]` states the requirement up front and keeps the
    // test out of the default run; a runtime probe would turn an explicit
    // `cargo test -- --ignored` on a machine without Weaviate into a silent
    // pass, which is a vacuous test rather than a skipped one. Deleted
    // rather than re-wired, so `cargo check --all-targets` is clean on the
    // merits instead of silenced with `#[allow(dead_code)]`.

    /// Insert a project + grant `read` on every orchestrator-shaped
    /// collection so /cli/kg/search succeeds without manual GUI setup.
    async fn seed_project_with_kg_grants(handle: &LauncherDbHandle) -> String {
        let pid = uuid::Uuid::new_v4().to_string();
        handle
            .0
            .insert_project(
                &pid,
                "test-cli-kg",
                ".",
                vct_launcher_core::db::models::ProjectHost::Base,
                "test-cli-kg",
            )
            .expect("insert project");

        // Grant read on every detected orchestrator-shaped collection.
        let client = weaviate_client(&weaviate_url(&handle.0)).unwrap();
        let cols = detect_orchestrator_kg_collections(&client, &weaviate_url(&handle.0))
            .await
            .unwrap_or_default();
        for c in &cols {
            handle.0.kg_set_access(&pid, c, "read").expect("grant read");
        }
        pid
    }

    #[tokio::test]
    #[ignore = "requires local Weaviate at localhost:8081"]
    async fn kg_collections_endpoint_returns_only_orchestrator_shaped() {
        let (base, _h) = spawn_real_weaviate_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .get(format!("{}/cli/kg/collections", base))
            .send()
            .await
            .expect("send");
        assert!(resp.status().is_success(), "got {}", resp.status());
        let body: serde_json::Value = resp.json().await.expect("json");

        let cols = body
            .get("collections")
            .and_then(|v| v.as_array())
            .expect("collections array");
        // We expect AT LEAST one orchestrator KG collection on the dev
        // machine — this is the minimum sanity check.
        assert!(!cols.is_empty(), "no orchestrator KG collections detected");

        // Every entry has the required shape. v0.2.105: node_count is
        // CACHED on this route (Option — null when never counted), not
        // Aggregate-queried live.
        for c in cols {
            assert!(c.get("name").and_then(|v| v.as_str()).is_some());
            assert!(
                c.get("node_count").and_then(|v| v.as_null()).is_some()
                    || c.get("node_count").and_then(|v| v.as_u64()).is_some()
            );
            // Names should NOT include known non-KG collections.
            let name = c.get("name").and_then(|v| v.as_str()).unwrap();
            assert!(!name.starts_with("ChatMessages"));
            assert_ne!(name, "DocumentChunks");
            assert_ne!(name, "AgentExecutionPatterns");
            assert_ne!(name, "UnifiedMessages");
        }
    }

    #[tokio::test]
    async fn kg_search_rejects_empty_query() {
        let (base, _h) = spawn_test_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/cli/kg/search", base))
            .json(&serde_json::json!({
                "project_id": "any",
                "query": "",
            }))
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status(), reqwest::StatusCode::BAD_REQUEST);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert!(body
            .get("error")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .contains("non-empty"));
    }

    #[tokio::test]
    #[ignore = "requires local Weaviate at localhost:8081"]
    async fn kg_search_rejects_invalid_collection_name() {
        let (base, h) = spawn_real_weaviate_hub().await;
        // Need a project row + at least one valid grant so we get past
        // ACL gating BEFORE the validity check fires. Actually, the
        // ACL gate runs first, so we'd hit "no read access" not "invalid
        // collection". To exercise the validity path we need at least
        // one valid grant + one bad name.
        let pid = uuid::Uuid::new_v4().to_string();
        h.0.insert_project(
            &pid,
            "test-bad-cls",
            ".",
            vct_launcher_core::db::models::ProjectHost::Base,
            "test-bad-cls",
        )
        .unwrap();
        h.0.kg_set_access(&pid, "Foo)) malicious((", "read")
            .unwrap();

        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/cli/kg/search", base))
            .json(&serde_json::json!({
                "project_id": pid,
                "collections": ["Foo)) malicious(("],
                "query": "anything",
            }))
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status(), reqwest::StatusCode::BAD_REQUEST);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert!(body
            .get("error")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .contains("invalid collection name"));
    }

    #[tokio::test]
    #[ignore = "requires local Weaviate at localhost:8081"]
    async fn kg_search_returns_403_on_missing_grant() {
        let (base, h) = spawn_real_weaviate_hub().await;
        let pid = uuid::Uuid::new_v4().to_string();
        h.0.insert_project(
            &pid,
            "test-no-grant",
            ".",
            vct_launcher_core::db::models::ProjectHost::Base,
            "test-no-grant",
        )
        .unwrap();

        // Pick a real orchestrator-shaped collection but DON'T grant it.
        let wclient = weaviate_client(&weaviate_url(&h.0)).unwrap();
        let cols = detect_orchestrator_kg_collections(&wclient, &weaviate_url(&h.0))
            .await
            .unwrap();
        assert!(
            !cols.is_empty(),
            "no orchestrator collections found on dev Weaviate — test requires at least one"
        );
        let target = &cols[0];

        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/cli/kg/search", base))
            .json(&serde_json::json!({
                "project_id": pid,
                "collections": [target],
                "query": "test",
            }))
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status(), reqwest::StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    #[ignore = "requires local Weaviate at localhost:8081"]
    async fn kg_search_with_auto_detect_returns_collections_searched() {
        let (base, h) = spawn_real_weaviate_hub().await;
        let pid = seed_project_with_kg_grants(&h).await;

        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/cli/kg/search", base))
            .json(&serde_json::json!({
                "project_id": pid,
                "query": "knowledge",
                "limit": 5,
            }))
            .send()
            .await
            .expect("send");
        assert!(resp.status().is_success(), "got {}", resp.status());
        let body: serde_json::Value = resp.json().await.expect("json");

        // Auto-detect path → response advertises what was searched.
        assert!(body.get("auto_detected_collections").is_some());
        let searched = body
            .get("collections_searched")
            .and_then(|v| v.as_array())
            .expect("collections_searched is array");
        assert!(!searched.is_empty(), "auto-detect produced empty list");

        // Output is valid JSON with a hits array.
        assert!(body.get("hits").and_then(|v| v.as_array()).is_some());
        assert!(body.get("count").and_then(|v| v.as_u64()).is_some());

        // Roundtrip through serde_json::Value (jq-parseable).
        let s = serde_json::to_string(&body).unwrap();
        let _: serde_json::Value = serde_json::from_str(&s).unwrap();
    }

    #[tokio::test]
    #[ignore = "requires local Weaviate at localhost:8081"]
    async fn kg_search_with_explicit_collections_skips_auto_detect() {
        let (base, h) = spawn_real_weaviate_hub().await;
        let pid = seed_project_with_kg_grants(&h).await;

        let wclient = weaviate_client(&weaviate_url(&h.0)).unwrap();
        let cols = detect_orchestrator_kg_collections(&wclient, &weaviate_url(&h.0))
            .await
            .unwrap();
        assert!(
            !cols.is_empty(),
            "no orchestrator collections found on dev Weaviate — test requires at least one"
        );
        let target = &cols[0];

        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/cli/kg/search", base))
            .json(&serde_json::json!({
                "project_id": pid,
                "collections": [target],
                "query": "knowledge",
                "limit": 3,
            }))
            .send()
            .await
            .expect("send");
        assert!(resp.status().is_success());
        let body: serde_json::Value = resp.json().await.expect("json");

        // Explicit path → auto_detected_collections is null.
        assert!(body
            .get("auto_detected_collections")
            .map_or(true, |v| v.is_null()));
        let searched = body
            .get("collections_searched")
            .and_then(|v| v.as_array())
            .expect("array");
        assert_eq!(searched.len(), 1);
        assert_eq!(searched[0].as_str(), Some(target.as_str()));
    }

    #[tokio::test]
    #[ignore = "requires local Weaviate at localhost:8081"]
    async fn kg_search_audit_row_is_written_with_truncated_query() {
        let (base, h) = spawn_real_weaviate_hub().await;
        let pid = seed_project_with_kg_grants(&h).await;

        // 250-char query, verifies 200-char truncation in the audit row.
        let long_q: String = "x".repeat(250);
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/cli/kg/search", base))
            .json(&serde_json::json!({
                "project_id": pid,
                "query": long_q,
                "limit": 1,
            }))
            .send()
            .await
            .expect("send");
        assert!(resp.status().is_success());

        let rows =
            h.0.audit_list(Some(&pid), None, None, None, Some("cli.kg.search"), 100)
                .expect("audit_list");
        assert!(!rows.is_empty(), "no audit row for cli.kg.search");
        let row = &rows[0];
        assert_eq!(row.operation, "cli.kg.search");
        // Detail JSON contains a truncated query (200 chars, not 250).
        let detail: serde_json::Value = serde_json::from_str(&row.detail).unwrap();
        let q = detail.get("query").and_then(|v| v.as_str()).unwrap();
        assert_eq!(q.chars().count(), 200);
        assert!(detail.get("via").and_then(|v| v.as_str()) == Some("cli"));
    }

    #[tokio::test]
    #[ignore = "requires local Weaviate at localhost:8081"]
    async fn kg_search_handles_quote_in_query_safely() {
        let (base, h) = spawn_real_weaviate_hub().await;
        let pid = seed_project_with_kg_grants(&h).await;

        // A query that, if not escaped, would close the GraphQL string
        // literal and likely trigger a syntax error on Weaviate.
        let nasty = r#"foo" } } } payload(("#;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/cli/kg/search", base))
            .json(&serde_json::json!({
                "project_id": pid,
                "query": nasty,
                "limit": 1,
            }))
            .send()
            .await
            .expect("send");
        // We don't care about hits — only that we got a successful HTTP
        // response (no panic, no 500). Weaviate may return zero results
        // or a graphql error inside `body` — both are acceptable; the
        // hub MUST NOT 500.
        assert!(
            resp.status().is_success(),
            "quote-in-query produced status {}",
            resp.status()
        );
    }

    #[tokio::test]
    async fn kg_collections_filters_out_non_orchestrator_shaped_classes() {
        // Strict auto-detect: a class without all 4 schema markers
        // (title, node_type, tags, typed_links) must NOT appear. This
        // test stands up a fake /v1/schema returning a mix and verifies
        // only the marker-complete class is returned.
        //
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let app = axum::Router::new().route(
                "/v1/schema",
                axum::routing::get(|| async {
                    // Three classes:
                    //   * GoodKG — has all 4 markers, matching dataTypes.
                    //   * NotKG  — has title but is missing typed_links.
                    //   * AlsoNotKG — has title with WRONG type ([text[]]).
                    axum::Json(serde_json::json!({
                        "classes": [
                            {
                                "class": "GoodKG",
                                "properties": [
                                    {"name": "title", "dataType": ["text"]},
                                    {"name": "node_type", "dataType": ["text"]},
                                    {"name": "tags", "dataType": ["text[]"]},
                                    {"name": "typed_links", "dataType": ["object[]"]},
                                ]
                            },
                            {
                                "class": "NotKG",
                                "properties": [
                                    {"name": "title", "dataType": ["text"]},
                                    {"name": "node_type", "dataType": ["text"]},
                                    {"name": "tags", "dataType": ["text[]"]}
                                    // ← typed_links missing
                                ]
                            },
                            {
                                "class": "AlsoNotKG",
                                "properties": [
                                    {"name": "title", "dataType": ["text[]"]},
                                    {"name": "node_type", "dataType": ["text"]},
                                    {"name": "tags", "dataType": ["text[]"]},
                                    {"name": "typed_links", "dataType": ["object[]"]}
                                ]
                            }
                        ]
                    }))
                }),
            );
            let _ = axum::serve(listener, app).await;
        });

        let wurl = format!("http://{}", addr);

        let client = weaviate_client(&wurl).unwrap();
        let detected = detect_orchestrator_kg_collections(&client, &wurl)
            .await
            .unwrap();

        assert_eq!(detected, vec!["GoodKG".to_string()]);
    }

    #[tokio::test]
    async fn kg_collections_returns_empty_list_when_no_orchestrator_classes() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let app = axum::Router::new().route(
                "/v1/schema",
                axum::routing::get(|| async { axum::Json(serde_json::json!({ "classes": [] })) }),
            );
            let _ = axum::serve(listener, app).await;
        });

        let wurl = format!("http://{}", addr);

        let client = weaviate_client(&wurl).unwrap();
        let detected = detect_orchestrator_kg_collections(&client, &wurl).await;

        // Empty-but-Ok, NOT an error.
        let detected = detected.expect("empty schema is not an error");
        assert!(detected.is_empty());
    }

    #[tokio::test]
    async fn kg_collections_returns_503_when_weaviate_unreachable() {
        // The harness's Weaviate row is the unroutable sentinel
        // (`127.0.0.1:9`): detection fails cleanly.
        let (base, _h) = spawn_test_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .get(format!("{}/cli/kg/collections", base))
            .send()
            .await
            .expect("send");

        // 503 (Service Unavailable) is what we return when Weaviate's
        // /v1/schema can't be fetched. NOT 500 (panic) and NOT 200.
        assert_eq!(resp.status(), reqwest::StatusCode::SERVICE_UNAVAILABLE);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert!(body.get("error").is_some());
    }

    /// SE-4 red-proof (1): the CLI proxy follows the machine ROW, not the
    /// hub's environment. `WEAVIATE_URL` (and the retired `VCT_WEAVIATE_URL`)
    /// name a dead port; the row names a live (fake) Weaviate; the proxy
    /// answers from the live one. Red against the pre-SE-4
    /// `client_weaviate_url` (deleted in v0.2.97), whose env legs outranked
    /// the row (503).
    #[tokio::test]
    async fn kg_collections_follow_the_row_not_the_hubs_env() {
        let _env = vct_launcher_core::test_env::env_guard(&[
            ("WEAVIATE_URL", Some("http://127.0.0.1:1")),
            (
                vct_launcher_core::services::service_endpoints::STATEMENT_ENV,
                Some("http://127.0.0.1:1"),
            ),
        ]);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let app = axum::Router::new().route(
                "/v1/schema",
                axum::routing::get(|| async {
                    axum::Json(serde_json::json!({
                        "classes": [{
                            "class": "GoodKG",
                            "properties": [
                                {"name": "title", "dataType": ["text"]},
                                {"name": "node_type", "dataType": ["text"]},
                                {"name": "tags", "dataType": ["text[]"]},
                                {"name": "typed_links", "dataType": ["object[]"]},
                            ]
                        }]
                    }))
                }),
            );
            let _ = axum::serve(listener, app).await;
        });
        let (base, h) = spawn_test_hub().await;
        seed_weaviate_row(&h, &format!("http://{}", addr));

        let resp = reqwest::Client::new()
            .get(format!("{}/cli/kg/collections", base))
            .send()
            .await
            .expect("send");
        assert_eq!(
            resp.status(),
            reqwest::StatusCode::OK,
            "the row's live Weaviate answers"
        );
        let body: serde_json::Value = resp.json().await.expect("json");
        let names: Vec<&str> = body["collections"]
            .as_array()
            .expect("collections")
            .iter()
            .filter_map(|c| c["name"].as_str())
            .collect();
        assert_eq!(names, vec!["GoodKG"]);
    }

    /// v0.2.105 lazy-load counts: the CLI collection twins serve CACHED
    /// counts. Even with a reachable (fake) Weaviate, GET
    /// /cli/kg/collections must not send a single Aggregate — counting
    /// every detected class here lazy-loaded every collection on the
    /// machine into Weaviate's RAM (Weaviate 1.28 loads a class on first
    /// query and never unloads it).
    #[tokio::test]
    async fn kg_collections_serves_cached_counts_without_any_aggregate() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        let graphql_hits = std::sync::Arc::new(AtomicUsize::new(0));
        let hits = graphql_hits.clone();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().unwrap();
        let kg_props = || {
            serde_json::json!([
                {"name": "title", "dataType": ["text"]},
                {"name": "node_type", "dataType": ["text"]},
                {"name": "tags", "dataType": ["text[]"]},
                {"name": "typed_links", "dataType": ["object[]"]},
            ])
        };
        tokio::spawn(async move {
            let app = axum::Router::new()
                .route(
                    "/v1/schema",
                    axum::routing::get(move || {
                        let p1 = kg_props();
                        let p2 = kg_props();
                        async move {
                            axum::Json(serde_json::json!({
                                "classes": [
                                    { "class": "GoodKG", "properties": p1 },
                                    { "class": "OtherKG", "properties": p2 },
                                ]
                            }))
                        }
                    }),
                )
                .route(
                    "/v1/graphql",
                    axum::routing::post(move || {
                        let hits = hits.clone();
                        async move {
                            hits.fetch_add(1, Ordering::Relaxed);
                            axum::Json(serde_json::json!({ "data": {} }))
                        }
                    }),
                );
            let _ = axum::serve(listener, app).await;
        });
        let (base, h) = spawn_test_hub().await;
        seed_weaviate_row(&h, &format!("http://{}", addr));
        // One class counted before (cached), one never counted.
        h.0.collection_count_set("GoodKG", 71).expect("seed cache");

        let resp = reqwest::Client::new()
            .get(format!("{}/cli/kg/collections", base))
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status(), reqwest::StatusCode::OK);
        let body: serde_json::Value = resp.json().await.expect("json");
        let cols = body["collections"].as_array().expect("collections");
        let good = cols
            .iter()
            .find(|c| c["name"] == "GoodKG")
            .expect("GoodKG present");
        assert_eq!(good["node_count"].as_u64(), Some(71), "cached value served");
        assert!(
            good["counted_at"].as_i64().is_some(),
            "the cache's timestamp is carried through"
        );
        let other = cols
            .iter()
            .find(|c| c["name"] == "OtherKG")
            .expect("OtherKG present");
        assert!(other["node_count"].is_null(), "never counted → null");
        assert_eq!(
            graphql_hits.load(Ordering::Relaxed),
            0,
            "NO Aggregate may run on this route — cached counts only"
        );
    }

    #[tokio::test]
    #[ignore = "requires local Weaviate at localhost:8081"]
    async fn codegraph_collections_endpoint_returns_canonical_set() {
        let (base, _h) = spawn_real_weaviate_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .get(format!("{}/cli/codegraph/collections", base))
            .send()
            .await
            .expect("send");
        assert!(resp.status().is_success());
        let body: serde_json::Value = resp.json().await.expect("json");
        let cols = body
            .get("collections")
            .and_then(|v| v.as_array())
            .expect("array");
        assert!(!cols.is_empty(), "no code-graph collections detected");

        // Every collection name maps to one of the canonical types.
        for c in cols {
            let name = c.get("name").and_then(|v| v.as_str()).unwrap();
            let etype = entity_type_for(name);
            assert!(
                CODEGRAPH_CLASSES.contains(&etype.as_str()),
                "non-canonical class detected: {}",
                name
            );
        }
    }

    #[tokio::test]
    #[ignore = "requires local Weaviate at localhost:8081"]
    async fn codegraph_search_scope_code_excludes_api_and_interaction() {
        let (base, h) = spawn_real_weaviate_hub().await;
        let pid = uuid::Uuid::new_v4().to_string();
        h.0.insert_project(
            &pid,
            "test-cg-scope",
            ".",
            vct_launcher_core::db::models::ProjectHost::Base,
            "test-cg-scope",
        )
        .unwrap();

        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/cli/codegraph/search", base))
            .json(&serde_json::json!({
                "project_id": pid,
                "query": "function",
                "scope": "code",
                "limit": 1,
            }))
            .send()
            .await
            .expect("send");
        assert!(resp.status().is_success(), "got {}", resp.status());
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(body.get("scope").and_then(|v| v.as_str()), Some("code"));

        let searched: Vec<String> = body
            .get("collections_searched")
            .and_then(|v| v.as_array())
            .map(|a| {
                a.iter()
                    .filter_map(|x| x.as_str().map(String::from))
                    .collect()
            })
            .unwrap_or_default();
        for c in &searched {
            let etype = entity_type_for(c);
            assert!(
                etype == "CodeModule" || etype == "CodeClass" || etype == "CodeFunction",
                "scope=code leaked non-code class: {}",
                c
            );
        }
    }

    #[tokio::test]
    #[ignore = "requires local Weaviate at localhost:8081"]
    async fn codegraph_search_scope_interaction_keeps_only_api_and_interaction() {
        let (base, h) = spawn_real_weaviate_hub().await;
        let pid = uuid::Uuid::new_v4().to_string();
        h.0.insert_project(
            &pid,
            "test-cg-i",
            ".",
            vct_launcher_core::db::models::ProjectHost::Base,
            "test-cg-i",
        )
        .unwrap();

        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/cli/codegraph/search", base))
            .json(&serde_json::json!({
                "project_id": pid,
                "query": "/api",
                "scope": "interaction",
                "limit": 1,
            }))
            .send()
            .await
            .expect("send");
        assert!(resp.status().is_success());
        let body: serde_json::Value = resp.json().await.expect("json");
        let searched: Vec<String> = body
            .get("collections_searched")
            .and_then(|v| v.as_array())
            .map(|a| {
                a.iter()
                    .filter_map(|x| x.as_str().map(String::from))
                    .collect()
            })
            .unwrap_or_default();
        for c in &searched {
            let etype = entity_type_for(c);
            assert!(
                etype == "CodeAPI" || etype == "CodeInteraction",
                "scope=interaction leaked non-interaction class: {}",
                c
            );
        }
    }

    #[tokio::test]
    async fn codegraph_search_rejects_invalid_scope() {
        let (base, _h) = spawn_test_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/cli/codegraph/search", base))
            .json(&serde_json::json!({
                "project_id": "any",
                "query": "x",
                "scope": "bogus",
            }))
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status(), reqwest::StatusCode::BAD_REQUEST);
    }

    #[tokio::test]
    #[ignore = "requires local Weaviate at localhost:8081"]
    async fn codegraph_search_audit_row_uses_cli_codegraph_search_op() {
        let (base, h) = spawn_real_weaviate_hub().await;
        let pid = uuid::Uuid::new_v4().to_string();
        h.0.insert_project(
            &pid,
            "test-cg-audit",
            ".",
            vct_launcher_core::db::models::ProjectHost::Base,
            "test-cg-audit",
        )
        .unwrap();

        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/cli/codegraph/search", base))
            .json(&serde_json::json!({
                "project_id": pid,
                "query": "audited",
                "limit": 1,
            }))
            .send()
            .await
            .expect("send");
        assert!(resp.status().is_success());

        let rows =
            h.0.audit_list(
                Some(&pid),
                None,
                None,
                None,
                Some("cli.codegraph.search"),
                100,
            )
            .expect("audit_list");
        assert!(
            !rows.is_empty(),
            "no audit row written for cli.codegraph.search"
        );
        assert_eq!(rows[0].operation, "cli.codegraph.search");
    }
}

// ─── v0.2.49 access-matrix Phase 4 (items #9 + #10) — hub-side wiring ─────
//
// Two HTTP-level integration tests that hit the real axum routers (cli_api
// for project create, project_state_api for kg-binding) on a random local
// port. No Weaviate dependency — the access-matrix propagation is purely
// DB-side, so these run on any machine.

#[cfg(test)]
mod hub_access_matrix_wiring_tests {
    use super::*;
    use axum::Router;
    use std::sync::Arc;

    /// Spin up cli_api + project_state_api on a shared random port. The
    /// in-memory DB is shared via `LauncherDbHandle` between the routers
    /// so assertions can read the same state both routers wrote to.
    async fn spawn_test_hub_with_state_api() -> (String, LauncherDbHandle) {
        let db = Db::open_in_memory().expect("in-memory db");
        let handle = LauncherDbHandle(Arc::new(db));
        let app: Router = Router::new()
            .nest("/api/v1", super::router().with_state(handle.clone()))
            .nest(
                "/api/v1",
                crate::project_state_api::router().with_state(handle.clone()),
            );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().expect("local_addr");
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        (format!("http://{}/api/v1", addr), handle)
    }

    /// Item #10 — `vct project create` (POST /cli/projects) seeds the
    /// default `kg_collection_access` rows for the newly-created project.
    /// Pre-Phase-4 the access matrix was empty for CLI-created projects,
    /// so the read-gate rejected every KG access until the user manually
    /// granted via the GUI. This test pins the hub-side contract.
    #[tokio::test]
    async fn vct_project_create_via_cli_populates_access() {
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        let resp = client
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": "AccessMatrixDemo",
                "folder_path": ".",
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        assert!(
            resp.status().is_success(),
            "create failed: {}",
            resp.status()
        );
        let body: serde_json::Value = resp.json().await.expect("json");
        let pid = body.get("id").and_then(|v| v.as_str()).expect("id");

        let access = handle.0.kg_list_access(pid).expect("kg_list_access");
        let by_collection: std::collections::HashMap<&str, &str> = access
            .iter()
            .map(|(c, l)| (c.as_str(), l.as_str()))
            .collect();
        assert_eq!(
            by_collection.get("AccessMatrixDemo_KnowledgeGraph"),
            Some(&"write"),
            "own primary KG must default to write"
        );
        assert_eq!(
            by_collection.get("AccessMatrixDemo_Development"),
            Some(&"write"),
            "own dev collection must default to write"
        );
        assert_eq!(
            by_collection.get("VibeCodedOrchestrator_KnowledgeGraph"),
            Some(&"write"),
            "v0.2.49 Step F SB2 (L2-SB1): shared KG default is 'write' \
             (was 'read' pre-fix; aligns with resolver's F-2a output \
             + Step D's force-upgrade migration target)"
        );
    }

    /// Item #9 — POST /projects/{id}/kg-binding routes through
    /// `set_project_kg_binding_with_root_sync`, which propagates the
    /// collection_name change into `kg_collection_access`. Pre-Phase-4
    /// the hub endpoint used plain `set_project_kg_binding` which left
    /// the access matrix stale on every rebind via this surface.
    #[tokio::test]
    async fn hub_http_set_kg_binding_propagates_access() {
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        // Create a project via the CLI route — populates default access
        // rows, including write at "Acme_KnowledgeGraph".
        let create = client
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": "Acme",
                "folder_path": ".",
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        assert!(create.status().is_success());
        let body: serde_json::Value = create.json().await.expect("json");
        let pid = body
            .get("id")
            .and_then(|v| v.as_str())
            .expect("id")
            .to_string();

        // Seed a primary binding at the old collection name (the
        // populate flow doesn't write bindings — that's the launcher
        // Tauri populate's responsibility). We need an existing binding
        // so the with_root_sync path's `old_primary` capture sees the
        // OLD collection_name.
        handle
            .0
            .set_project_kg_binding(
                &pid,
                "primary",
                "Acme_KnowledgeGraph",
                None,
                None,
                None,
                &serde_json::Value::Null,
            )
            .expect("seed binding");

        // Hit the hub HTTP endpoint to rebind primary to a new
        // collection name. This is the call path item #9 wired through
        // `_with_root_sync`.
        let resp = client
            .post(format!("{}/projects/{}/kg-binding", base, pid))
            .json(&serde_json::json!({
                "role": "primary",
                "collection_name": "Renamed_KnowledgeGraph",
            }))
            .send()
            .await
            .expect("send");
        assert!(
            resp.status().is_success(),
            "kg-binding write failed: {}",
            resp.status()
        );

        // Access matrix must have followed the rename.
        let access = handle.0.kg_list_access(&pid).expect("kg_list_access");
        let by_collection: std::collections::HashMap<&str, &str> = access
            .iter()
            .map(|(c, l)| (c.as_str(), l.as_str()))
            .collect();
        assert_eq!(
            by_collection.get("Acme_KnowledgeGraph"),
            None,
            "old access row must be gone — pre-Phase-4 this would still be 'write'"
        );
        assert_eq!(
            by_collection.get("Renamed_KnowledgeGraph"),
            Some(&"write"),
            "new access row must exist with the old write level preserved"
        );
    }

    /// v0.2.72 R3 (F5 residual) — the hub REST binding mutations cannot
    /// run the env projection (the launcher owns it), so their responses
    /// carry `"reprojection_required": true` alongside the row fields.
    /// Headless callers (install.py, bootstrap scripts, the CLI) key off
    /// the flag to know `.claude/settings.json` is stale until they
    /// trigger a re-projection.
    #[tokio::test]
    async fn hub_http_binding_endpoints_flag_reprojection_required() {
        let (base, _handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        let create = client
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": "FlagProj",
                "folder_path": ".",
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        assert!(create.status().is_success());
        let body: serde_json::Value = create.json().await.expect("json");
        let pid = body
            .get("id")
            .and_then(|v| v.as_str())
            .expect("id")
            .to_string();

        // KG binding: row fields still present + the R3 flag.
        let resp = client
            .post(format!("{}/projects/{}/kg-binding", base, pid))
            .json(&serde_json::json!({
                "role": "primary",
                "collection_name": "FlagProj_KnowledgeGraph",
            }))
            .send()
            .await
            .expect("send");
        assert!(resp.status().is_success());
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(
            body.get("collection_name").and_then(|v| v.as_str()),
            Some("FlagProj_KnowledgeGraph"),
            "binding row fields must survive the flag envelope"
        );
        assert_eq!(
            body.get("reprojection_required").and_then(|v| v.as_bool()),
            Some(true),
            "kg-binding response must flag the pending re-projection"
        );

        // Codegraph binding: same contract (R2 made the prefix
        // projection-relevant, so the hub-side write is stale-flagged
        // symmetrically).
        let resp = client
            .post(format!("{}/projects/{}/codegraph-binding", base, pid))
            .json(&serde_json::json!({
                "collection_prefix": "FlagProj",
            }))
            .send()
            .await
            .expect("send");
        assert!(resp.status().is_success());
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(
            body.get("collection_prefix").and_then(|v| v.as_str()),
            Some("FlagProj"),
            "binding row fields must survive the flag envelope"
        );
        assert_eq!(
            body.get("reprojection_required").and_then(|v| v.as_bool()),
            Some(true),
            "codegraph-binding response must flag the pending re-projection"
        );
    }

    // ─── Phase 8 / Stream W4 — GET /projects/{id}/access/{collection} ────
    //
    // The WRITE-path gate endpoint consumed by:
    //   - .claude/hooks/post-file-edit.sh (via vct_access_check.sh)
    //   - claude_mcp_servers/weaviate_mcp/server.py (via vco_lib/access_resolver.py)
    //
    // Contract pinned by these tests: response shape `{ "level":
    // "read" | "write" | "none" }`, 404 on unknown project, default
    // "none" on row absent (no relationship established).

    #[tokio::test]
    async fn access_endpoint_returns_existing_row_level() {
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        // Set up: create a project with an explicit access row.
        let create = client
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": "AccessEndpointTest",
                "folder_path": ".",
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        assert!(create.status().is_success());
        let body: serde_json::Value = create.json().await.expect("json");
        let pid = body
            .get("id")
            .and_then(|v| v.as_str())
            .expect("id")
            .to_string();

        // Explicitly write a "read" level row.
        handle
            .0
            .kg_set_access(&pid, "Test_KnowledgeGraph", "read")
            .expect("set access");

        let resp = client
            .get(format!(
                "{}/projects/{}/access/{}",
                base, pid, "Test_KnowledgeGraph"
            ))
            .send()
            .await
            .expect("send");
        assert!(
            resp.status().is_success(),
            "expected 200, got {}",
            resp.status()
        );
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(body.get("level").and_then(|v| v.as_str()), Some("read"));
    }

    #[tokio::test]
    async fn access_endpoint_returns_none_when_row_absent() {
        // Default for "no relationship established" — caller MUST
        // see this as a deny signal (the F-2a resolver returns
        // AccessLevel::Denied which maps to "none" on the wire). A
        // bug that returned "write" here would silently grant access
        // to every collection on every project.
        let (base, _handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        let create = client
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": "AccessEndpointAbsent",
                "folder_path": ".",
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        assert!(create.status().is_success());
        let body: serde_json::Value = create.json().await.expect("json");
        let pid = body
            .get("id")
            .and_then(|v| v.as_str())
            .expect("id")
            .to_string();

        // Query a collection the project has NO row for.
        let resp = client
            .get(format!(
                "{}/projects/{}/access/{}",
                base, pid, "NeverWritten_KnowledgeGraph"
            ))
            .send()
            .await
            .expect("send");
        assert!(
            resp.status().is_success(),
            "expected 200 with default level"
        );
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(
            body.get("level").and_then(|v| v.as_str()),
            Some("none"),
            "row-absent must default to 'none', NOT 'write' — \
             silent-allow would be a security regression"
        );
    }

    #[tokio::test]
    async fn access_endpoint_returns_404_for_unknown_project() {
        // Unknown project_id is a diagnostic signal (caller might be
        // racing a project create/delete window). Clients fail-open
        // on 404 same as on transport errors, so this is observability
        // not a behavioral change.
        let (base, _handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        let resp = client
            .get(format!(
                "{}/projects/nonexistent-project-id/access/Some_KG",
                base
            ))
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status().as_u16(), 404);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert!(
            body.get("error")
                .and_then(|v| v.as_str())
                .map(|s| s.contains("project not found"))
                .unwrap_or(false),
            "expected 'project not found' error, got: {:?}",
            body,
        );
    }

    #[tokio::test]
    async fn access_endpoint_distinguishes_write_from_read() {
        // Pin the wire-stable mapping: AccessLevel::Write → "write"
        // on the wire. A regression that mapped Write → "rw" or
        // "Write" capitalization would break every client that does
        // byte-equality on the string.
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        let create = client
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": "AccessLevelMap",
                "folder_path": ".",
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        let body: serde_json::Value = create.json().await.expect("json");
        let pid = body
            .get("id")
            .and_then(|v| v.as_str())
            .expect("id")
            .to_string();

        for level in &["read", "write", "none"] {
            handle
                .0
                .kg_set_access(&pid, "WireMap_KG", level)
                .expect("set");
            let resp = client
                .get(format!("{}/projects/{}/access/{}", base, pid, "WireMap_KG"))
                .send()
                .await
                .expect("send");
            let body: serde_json::Value = resp.json().await.expect("json");
            assert_eq!(
                body.get("level").and_then(|v| v.as_str()),
                Some(*level),
                "wire-stable mapping broke for level {}",
                level,
            );
        }
    }

    // ─── Step F SB3 (L2-SB2) — row-absent fallback consults resolver ─────
    //
    // Pre-Step-F the endpoint returned literal "none" for any
    // row-absent query. That diverged from `resolve_default_access_level`'s
    // F-2a output ("Write" for own primary/shared bindings). Failure
    // mode: a partial `populate_kg_collection_access_for_project` failure
    // left a project with no row → hub returns "none" → MCP correctly
    // blocks the project's OWN KG writes → silent breakage.
    //
    // Post-fix: row-absent calls resolve_default_access_level so the
    // hub semantically matches what populate WOULD have written.

    #[tokio::test]
    async fn access_endpoint_row_absent_consults_resolver_for_own_primary() {
        // Setup: project has a role='primary' binding to
        // `OwnPrimary_KG`, BUT the kg_collection_access row for that
        // (project_id, OwnPrimary_KG) pair was never created (e.g.
        // partial populate failure or pre-v0.2.49 state without the
        // populate path having run).
        //
        // Pre-fix the endpoint returned "none" → MCP would block the
        // project's own KG writes. Post-fix the endpoint consults
        // `resolve_default_access_level` → returns "write" (F-2a rule
        // for role='primary').
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        let create = client
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": "OwnPrimaryAbsent",
                "folder_path": ".",
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        let body: serde_json::Value = create.json().await.expect("json");
        let pid = body
            .get("id")
            .and_then(|v| v.as_str())
            .expect("id")
            .to_string();

        // The cli/projects POST auto-populated 3 default rows
        // (OwnPrimaryAbsent_KnowledgeGraph at write, etc.). Wipe the
        // own-primary row + add a primary binding pointing at a
        // collection that has NO kg_collection_access row, simulating
        // partial-populate-failure.
        handle
            .0
            .set_project_kg_binding(
                &pid,
                "primary",
                "OwnPrimary_KG",
                None,
                None,
                None,
                &serde_json::Value::Null,
            )
            .unwrap();

        // Query the bound collection — kg_collection_access has NO
        // row for it.
        let resp = client
            .get(format!(
                "{}/projects/{}/access/{}",
                base, pid, "OwnPrimary_KG"
            ))
            .send()
            .await
            .expect("send");
        assert!(
            resp.status().is_success(),
            "expected 200, got {}",
            resp.status()
        );
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(
            body.get("level").and_then(|v| v.as_str()),
            Some("write"),
            "Step F SB3: row-absent on OWN primary binding must return \
             'write' (resolver F-2a output), NOT 'none' (the pre-fix \
             literal). Pre-fix this would have silently blocked the \
             project's own KG writes when populate partially failed."
        );
    }

    // ─── Step F SF3 (L2-SF2) — defensive parse round-trip on row-present ──

    /// Step F SF3 (L2-SF2) layered-defense pin.
    ///
    /// The endpoint's `AccessLevel::from_str_strict` round-trip is
    /// defense-in-depth: it surfaces invalid level strings as 500
    /// rather than leaking them through to clients. BUT the
    /// `kg_collection_access.access_level` column has a SQL CHECK
    /// constraint (`CHECK access_level IN ('read','write','none')`),
    /// so an invalid value can never actually reach the row in
    /// production — the SQL layer rejects the INSERT first.
    ///
    /// This test pins the DEFENSE-IN-DEPTH SHAPE rather than the
    /// (currently unreachable) panic path: it confirms the SQL CHECK
    /// constraint exists + correctly rejects an invalid INSERT before
    /// the endpoint's parse can ever see one. If a future migration
    /// weakens or drops the CHECK, this test fails — which is the
    /// signal that the parse round-trip becomes load-bearing.
    #[tokio::test]
    async fn access_endpoint_invalid_level_rejected_at_sql_layer() {
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let _ = base; // unused (we're testing the SQL layer below it)

        let create_resp = reqwest::Client::new()
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": "InvalidLevelLayered",
                "folder_path": ".",
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        let body: serde_json::Value = create_resp.json().await.expect("json");
        let pid = body
            .get("id")
            .and_then(|v| v.as_str())
            .expect("id")
            .to_string();

        // Attempt a raw INSERT with an invalid level. The CHECK
        // constraint MUST reject it at the SQL layer — that's the
        // first line of defense and the reason the endpoint's parse
        // round-trip is currently unreachable in production.
        let result = {
            let guard = handle.0.lock();
            guard.execute(
                "INSERT INTO kg_collection_access \
                    (project_id, collection_name, access_level, created_at, updated_at) \
                 VALUES (?1, 'BadLevel_KG', 'admin', 1700000000000, 1700000000000)",
                rusqlite::params![pid],
            )
        };
        let err = result.expect_err(
            "Step F SF3 pin: the SQL CHECK constraint on \
             kg_collection_access.access_level MUST reject invalid \
             levels. If this INSERT succeeded, the CHECK was weakened \
             or dropped, and the endpoint's defensive parse round-trip \
             (`AccessLevel::from_str_strict`) is now the only line of \
             defense — verify it still fires (see the handler at \
             vct-hub/src/project_state_api.rs::get_collection_access).",
        );
        let msg = err.to_string();
        assert!(
            msg.contains("CHECK constraint failed") && msg.contains("access_level"),
            "expected CHECK constraint failure on access_level, got: {}",
            msg
        );
    }

    // ─── Phase 8 follow-up: list-by-level access endpoint (Q2 enrichment) ─
    //
    // The new `GET /projects/{id}/access?level=write` endpoint
    // consumed by the MCP server's deny-branch enrichment in
    // `weaviate_mcp/server.py::store_knowledge_node` to render a
    // self-resolving error response that names the collections
    // the project CAN write to. Per user Q2 directive 2026-06-08:
    // "in that warning tell Claude also where it has the permission
    // to write to".

    #[tokio::test]
    async fn list_access_by_level_returns_writable_collections() {
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        let create = client
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": "ListByLevel",
                "folder_path": ".",
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        let body: serde_json::Value = create.json().await.expect("json");
        let pid = body
            .get("id")
            .and_then(|v| v.as_str())
            .expect("id")
            .to_string();

        // Note: `cli/projects` POST auto-populates the access matrix
        // via `populate_kg_collection_access_for_project` (SB2 path).
        // The project starts with 3 default Write rows:
        //   - ListByLevel_KnowledgeGraph
        //   - ListByLevel_Development
        //   - VibeCodedOrchestrator_KnowledgeGraph
        // Add ON TOP of those: 2 more write + 1 read + 1 none.
        handle.0.kg_set_access(&pid, "Writable_A", "write").unwrap();
        handle.0.kg_set_access(&pid, "Writable_B", "write").unwrap();
        handle.0.kg_set_access(&pid, "Readonly_C", "read").unwrap();
        handle.0.kg_set_access(&pid, "Denied_D", "none").unwrap();

        let resp = client
            .get(format!("{}/projects/{}/access?level=write", base, pid))
            .send()
            .await
            .expect("send");
        assert!(
            resp.status().is_success(),
            "expected 200, got {}",
            resp.status()
        );
        let body: serde_json::Value = resp.json().await.expect("json");
        let collections: Vec<&str> = body
            .get("collections")
            .and_then(|v| v.as_array())
            .expect("collections array")
            .iter()
            .filter_map(|v| v.as_str())
            .collect();

        // Total writables: 3 from auto-populate + 2 explicit = 5.
        // Sorted ascending by collection_name.
        // Must NOT include Readonly_C or Denied_D.
        assert_eq!(
            collections,
            vec![
                "ListByLevel_Development",
                "ListByLevel_KnowledgeGraph",
                "VibeCodedOrchestrator_KnowledgeGraph",
                "Writable_A",
                "Writable_B",
            ],
            "list-by-level must return ONLY the requested-level rows + \
             must NOT leak read/none rows into the writable list (the \
             whole point of the enrichment is to tell the LLM where it \
             CAN write, not just which rows exist). Also composes with \
             SB2's auto-populate path (the 3 default rows shipped \
             with project create)."
        );
        // Negative-case sentinel: explicit read/none rows MUST NOT appear.
        assert!(
            !collections.contains(&"Readonly_C"),
            "read row leaked into writable list — silent privilege \
             escalation regression"
        );
        assert!(
            !collections.contains(&"Denied_D"),
            "none row leaked into writable list — silent privilege \
             escalation regression"
        );
    }

    #[tokio::test]
    async fn list_access_by_level_filters_to_requested_level() {
        // Same setup as the writable test, but query for read+none too.
        // Pins that every level is correctly filtered.
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        let create = client
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": "ListByLevelAll",
                "folder_path": ".",
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        let body: serde_json::Value = create.json().await.expect("json");
        let pid = body
            .get("id")
            .and_then(|v| v.as_str())
            .expect("id")
            .to_string();

        // As in the prior test: cli/projects auto-populates 3 default
        // Write rows: ListByLevelAll_KnowledgeGraph,
        // ListByLevelAll_Development, VibeCodedOrchestrator_KnowledgeGraph.
        handle.0.kg_set_access(&pid, "Alpha_W", "write").unwrap();
        handle.0.kg_set_access(&pid, "Beta_R", "read").unwrap();
        handle.0.kg_set_access(&pid, "Gamma_N", "none").unwrap();

        for (level, expected) in &[
            // write filter sees 3 auto-populated + 1 explicit = 4 rows.
            (
                "write",
                vec![
                    "Alpha_W",
                    "ListByLevelAll_Development",
                    "ListByLevelAll_KnowledgeGraph",
                    "VibeCodedOrchestrator_KnowledgeGraph",
                ],
            ),
            ("read", vec!["Beta_R"]),
            ("none", vec!["Gamma_N"]),
        ] {
            let resp = client
                .get(format!("{}/projects/{}/access?level={}", base, pid, level))
                .send()
                .await
                .expect("send");
            let body: serde_json::Value = resp.json().await.expect("json");
            let collections: Vec<&str> = body
                .get("collections")
                .and_then(|v| v.as_array())
                .expect("collections array")
                .iter()
                .filter_map(|v| v.as_str())
                .collect();
            assert_eq!(
                &collections, expected,
                "filter broke for level={}: got {:?}, expected {:?}",
                level, collections, expected
            );
        }
    }

    #[tokio::test]
    async fn list_access_by_level_rejects_invalid_level() {
        // Strict allowlist: anything outside {read, write, none} → 400.
        // Pre-fix a client could pass `?level=admin` (typo OR malicious)
        // and silently get an empty array because no rows match — that
        // would mask the bug. 400 makes the bug visible.
        let (base, _handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        let create = client
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": "InvalidLevelReject",
                "folder_path": ".",
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        let body: serde_json::Value = create.json().await.expect("json");
        let pid = body
            .get("id")
            .and_then(|v| v.as_str())
            .expect("id")
            .to_string();

        for bogus in &["admin", "WRITE", "rw", "", "writes"] {
            let resp = client
                .get(format!("{}/projects/{}/access?level={}", base, pid, bogus))
                .send()
                .await
                .expect("send");
            assert_eq!(
                resp.status().as_u16(),
                400,
                "level='{}' must return 400, not silently empty",
                bogus
            );
            let body: serde_json::Value = resp.json().await.expect("json");
            assert!(
                body.get("error")
                    .and_then(|v| v.as_str())
                    .map(|s| s.contains("invalid level"))
                    .unwrap_or(false),
                "expected 'invalid level' error for '{}', got: {:?}",
                bogus,
                body
            );
        }
    }

    #[tokio::test]
    async fn list_access_by_level_404_for_unknown_project() {
        // Same posture as the singular access endpoint: 404 on
        // unknown project_id so the client's fail-open path has a
        // diagnostic signal rather than silently returning an empty
        // array.
        let (base, _handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();

        let resp = client
            .get(format!(
                "{}/projects/nonexistent-pid/access?level=write",
                base
            ))
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status().as_u16(), 404);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert!(
            body.get("error")
                .and_then(|v| v.as_str())
                .map(|s| s.contains("project not found"))
                .unwrap_or(false),
            "expected 'project not found' error, got: {:?}",
            body
        );
    }

    // ─── PATCH /cli/hooks/{hook_id}/enabled — real enforcement ──────────
    //
    // v0.2.91 wave 5 residual close. This is the route the shipped
    // `vct-cli hooks enable/disable <id> --project <p>` CLI hits
    // (`launcher/tools/vct-cli/src/main.rs::hooks`). Pre-fix it called
    // `Db::set_project_hook_enabled(hook_id, enabled)` — a bare mirror
    // `UPDATE` — so `vct-cli hooks disable <id>` silently did not stop the
    // hook firing. These tests exercise the real HTTP surface.

    const CLI_HOOK_SETTINGS_JSON: &str = r#"{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "bash .claude/hooks/notify-stop.sh",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
"#;

    /// Create a project via the real `POST /cli/projects` route (rooted at
    /// a tempdir with `.claude/settings.json` on disk) and mirror the one
    /// hook it declares, returning `(tempdir, project_id, hook_id)`.
    async fn seed_cli_project_with_real_hook(
        base: &str,
        client: &reqwest::Client,
        handle: &LauncherDbHandle,
        name: &str,
    ) -> (tempfile::TempDir, String, i64) {
        let td = tempfile::TempDir::new().unwrap();
        let claude = td.path().join(".claude");
        std::fs::create_dir_all(&claude).unwrap();
        std::fs::write(claude.join("settings.json"), CLI_HOOK_SETTINGS_JSON).unwrap();

        let resp = client
            .post(format!("{}/cli/projects", base))
            .json(&serde_json::json!({
                "name": name,
                "folder_path": td.path().to_string_lossy(),
                "host": "base",
            }))
            .send()
            .await
            .expect("send");
        assert!(
            resp.status().is_success(),
            "project create failed: {}",
            resp.status()
        );
        let body: serde_json::Value = resp.json().await.expect("json");
        let pid = body
            .get("id")
            .and_then(|v| v.as_str())
            .expect("id")
            .to_string();

        let row = handle
            .0
            .register_project_hook(
                &pid,
                "Stop",
                "",
                "bash .claude/hooks/notify-stop.sh",
                "project",
                None,
                None,
                &serde_json::json!({}),
            )
            .unwrap();
        (td, pid, row.id)
    }

    #[tokio::test]
    async fn cli_hooks_disable_edits_settings_json_on_disk() {
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();
        let (td, pid, hook_id) =
            seed_cli_project_with_real_hook(&base, &client, &handle, "CliHookDisable").await;
        let settings_path = td.path().join(".claude").join("settings.json");
        let before = std::fs::read_to_string(&settings_path).unwrap();

        let resp = client
            .patch(format!("{}/cli/hooks/{}/enabled", base, hook_id))
            .json(&serde_json::json!({ "project_id": pid, "enabled": false }))
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status(), 200, "body: {:?}", resp.text().await);

        let after = std::fs::read_to_string(&settings_path).unwrap();
        assert_ne!(
            after, before,
            "the CLI's disable must edit settings.json, not just the DB"
        );
        assert!(
            !after.contains("notify-stop.sh"),
            "entry must be gone: {}",
            after
        );
    }

    #[tokio::test]
    async fn cli_hooks_disable_accepts_a_project_slug_not_only_the_id() {
        // `vct-cli hooks disable <id> --project <slug>` is the documented
        // shape (`HooksCmd::List` already accepts "id or slug"; the
        // enforcement path must match, not silently require the UUID).
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();
        let (td, pid, hook_id) =
            seed_cli_project_with_real_hook(&base, &client, &handle, "CliHookSlug").await;
        let slug = handle.0.get_project(&pid).unwrap().unwrap().slug;
        let settings_path = td.path().join(".claude").join("settings.json");
        let before = std::fs::read_to_string(&settings_path).unwrap();

        let resp = client
            .patch(format!("{}/cli/hooks/{}/enabled", base, hook_id))
            .json(&serde_json::json!({ "project_id": slug, "enabled": false }))
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status(), 200, "body: {:?}", resp.text().await);
        assert_ne!(std::fs::read_to_string(&settings_path).unwrap(), before);
    }

    /// The refusal this route MUST make: no `project_id` in the body means
    /// the hub cannot resolve which project's `settings.json` to edit.
    /// Pre-fix `project_id` was optional (only used for the audit log), so
    /// omitting it silently toggled the DB mirror and touched no file —
    /// exactly the placebo this lane closes. Now it must be a clean 400,
    /// never a silent no-op success.
    #[tokio::test]
    async fn cli_hooks_enable_without_project_id_is_refused_not_silent() {
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();
        let (td, _pid, hook_id) =
            seed_cli_project_with_real_hook(&base, &client, &handle, "CliHookNoProject").await;
        let settings_path = td.path().join(".claude").join("settings.json");
        let before = std::fs::read_to_string(&settings_path).unwrap();

        let resp = client
            .patch(format!("{}/cli/hooks/{}/enabled", base, hook_id))
            .json(&serde_json::json!({ "enabled": false }))
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status(), 400);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(
            body["error"]["code"], "project_id_required",
            "body: {}",
            body
        );
        assert_eq!(
            std::fs::read_to_string(&settings_path).unwrap(),
            before,
            "a refused toggle must not edit settings.json"
        );
    }

    /// Leave-alone: a sibling `/cli/*` route this change did not touch
    /// keeps working — guards against the hooks handler edit having
    /// collaterally broken the shared router wiring.
    #[tokio::test]
    async fn cli_hooks_list_route_is_unaffected_by_the_enforcement_change() {
        let (base, handle) = spawn_test_hub_with_state_api().await;
        let client = reqwest::Client::new();
        let (_td, pid, _hook_id) =
            seed_cli_project_with_real_hook(&base, &client, &handle, "CliHookListUnaffected").await;

        let resp = client
            .get(format!("{}/cli/hooks/{}", base, pid))
            .send()
            .await
            .expect("send");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(body["count"], 1, "body: {}", body);
    }
}

// ─── Collection rename (v0.2.92 WP-18 / W14) ────────────────────────────

/// The FLIP request. One shot, not a state machine.
///
/// The rename's single-flight claim and its resumable phases live in the
/// project folder's sentinel (`vco_lib.collection_rename`), because a rename
/// is gated on state that IS in the folder — which destination classes VCO
/// created, the fact that makes a resume safe rather than a collision. What
/// the database must provide is the all-or-nothing flip, and modelling that
/// as four actions would imply a durability it does not own.
///
/// `expected_current_name` is a compare-and-swap guard, not decoration: the
/// caller derived `new_kg_bindings` / `new_codegraph_prefix` from a project
/// row it read before copying gigabytes. If the name changed underneath, the
/// derived family describes a different project and the flip must refuse.
#[derive(Deserialize)]
struct RenameCollectionsReq {
    new_name: String,
    #[serde(default)]
    expected_current_name: Option<String>,
    /// `[{"role": "primary", "collection": "New_KnowledgeGraph"}]`
    #[serde(default)]
    kg_bindings: Vec<KgBindingFlip>,
    #[serde(default)]
    codegraph_prefix: Option<String>,
}

#[derive(Deserialize)]
struct KgBindingFlip {
    role: String,
    collection: String,
}

async fn rename_collections(
    State(h): State<LauncherDbHandle>,
    Path(id_or_slug): Path<String>,
    Json(req): Json<RenameCollectionsReq>,
) -> axum::response::Response {
    resolve_project(&h, &id_or_slug, |project| {
        let new_name = req.new_name.trim().to_string();
        if new_name.is_empty() {
            return (
                StatusCode::BAD_REQUEST,
                Json(serde_json::json!({
                    "refused": "degenerate_name",
                    "error": "new_name is required"
                })),
            )
                .into_response();
        }
        // Same refusal as the Tauri rename surface: the orchestrator-root
        // slug is canonical and several auto-heal paths match on it.
        if project.host == ProjectHost::OrchestratorRoot {
            return (
                StatusCode::CONFLICT,
                Json(serde_json::json!({
                    "refused": "orchestrator_root",
                    "error": "the orchestrator-root project's slug is \
                              canonical; renaming its collection family would \
                              silently disable the KG auto-heal paths that \
                              match on it"
                })),
            )
                .into_response();
        }
        let new_slug = match h.0.generate_unique_slug(&new_name) {
            Ok(s) => s,
            Err(e) => return (StatusCode::INTERNAL_SERVER_ERROR, e).into_response(),
        };
        let expected = req
            .expected_current_name
            .clone()
            .unwrap_or_else(|| project.name.clone());
        let bindings: Vec<(String, String)> = req
            .kg_bindings
            .iter()
            .map(|b| (b.role.clone(), b.collection.clone()))
            .collect();

        match vct_launcher_core::db::bindings_writer::commit_collection_rename(
            &h.0,
            &project.id,
            &expected,
            &new_name,
            &new_slug,
            &bindings,
            req.codegraph_prefix.as_deref(),
        ) {
            Ok(report) => Json(serde_json::json!({
                "ok": true,
                "project_id": report.project_id,
                "new_name": report.new_name,
                "new_slug": report.new_slug,
                "kg_bindings_flipped": report.kg_bindings_flipped,
                "codegraph_flipped": report.codegraph_flipped,
            }))
            .into_response(),
            Err(e) => (
                StatusCode::CONFLICT,
                Json(serde_json::json!({ "refused": "flip_failed", "error": e })),
            )
                .into_response(),
        }
    })
}

#[cfg(test)]
mod remove_project_delegation_tests {
    //! v0.2.106 Q5: the CLI delete runs the launcher's full removal.
    use super::*;
    use axum::Router;
    use std::sync::Arc;

    async fn spawn(db: Arc<Db>) -> String {
        let handle = LauncherDbHandle(db);
        let app: Router = Router::new().nest("/api/v1", super::router().with_state(handle));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().expect("addr");
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        format!("http://{}/api/v1", addr)
    }

    #[test]
    fn the_flags_reach_the_launchers_argv() {
        let none = DeleteProjectQuery::default();
        assert_eq!(
            remove_project_argv("p1", &none),
            vec!["--remove-project", "p1", "--yes"]
        );
        let both = DeleteProjectQuery {
            keep_collections: true,
            leave_unremovable: true,
            confirm: true,
        };
        assert_eq!(
            remove_project_argv("p1", &both),
            vec![
                "--remove-project",
                "p1",
                "--keep-collections",
                "--leave-unremovable",
                "--yes"
            ]
        );
        assert_eq!(
            removal_preview_argv("p1", &both),
            vec!["--remove-project", "p1", "--preview", "--keep-collections"]
        );
    }

    /// Review M1: a second removal of the same project while the first runs
    /// is refused; another project, or the same one afterwards, is not.
    #[test]
    fn one_removal_per_project_at_a_time() {
        let first = claim_removal("m1-p").expect("free");
        assert!(
            claim_removal("m1-p").is_none(),
            "a retry must not start a second removal"
        );
        let other = claim_removal("m1-q").expect("another project is free");
        drop(first);
        assert!(
            claim_removal("m1-p").is_some(),
            "freed once the first removal ends"
        );
        drop(other);
    }

    /// Review L6: a launcher that does not print the --remove-project usage
    /// (an older one starting its window) is detected before anything runs.
    #[cfg(unix)]
    #[test]
    fn an_older_launcher_is_detected_before_the_removal() {
        let tmp = tempfile::tempdir().unwrap();
        let old = fake_launcher(tmp.path(), "old", 0, "");
        assert!(launcher_knows_remove(&old)
            .unwrap_err()
            .contains("older than this hub"));
        let new = fake_launcher(
            tmp.path(),
            "new",
            0,
            "usage: vct-launcher --remove-project <id>",
        );
        assert!(launcher_knows_remove(&new).is_ok());
    }

    #[cfg(unix)]
    fn fake_launcher(
        dir: &std::path::Path,
        name: &str,
        exit: i32,
        stdout: &str,
    ) -> std::path::PathBuf {
        use std::os::unix::fs::PermissionsExt;
        let log = dir.join("argv.log");
        let bin = dir.join(name);
        std::fs::write(
            &bin,
            format!(
                "#!/bin/sh\nprintf '%s\\n' \"$@\" > '{}'\nprintf '%s' '{}'\necho 'stderr note' >&2\nexit {}\n",
                log.display(),
                stdout,
                exit
            ),
        )
        .unwrap();
        let mut perms = std::fs::metadata(&bin).unwrap().permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&bin, perms).unwrap();
        bin
    }

    /// What `vct-launcher --remove-project` really prints on success: the
    /// `UnregisterReport` serializes camelCase (`projectId`, not
    /// `project_id`) — the wire shape the launcher crate's
    /// `the_report_names_its_project_id_in_camel_case` pins against a REAL
    /// struct. The fake launcher must print THIS shape, or the exit contract
    /// is tested against a report no launcher ever emits (review H1).
    #[cfg(unix)]
    fn real_report_shape(project_id: &str) -> String {
        serde_json::json!({
            "projectId": project_id,
            "projectName": "Alpha",
            "filesPurged": [".claude/hooks/pre-tool-use.sh"],
            "filesKeptModified": [],
            "keptAsYours": [],
            "settingsEntriesRemoved": ["hooks: 3 registration(s) VCO shipped"],
            "keysPurgedFromEnv": ["KG_COLLECTION"],
            "collectionsDropped": ["Alpha_KnowledgeGraph"],
            "leftInPlace": [],
            "leftoversNote": null,
            "warnings": []
        })
        .to_string()
    }

    #[cfg(unix)]
    #[test]
    fn the_exit_contract_maps_to_http_answers() {
        let tmp = tempfile::tempdir().unwrap();
        let argv = remove_project_argv("p1", &DeleteProjectQuery::default());

        let ok = fake_launcher(tmp.path(), "ok", 0, &real_report_shape("p1"));
        let (status, body) = run_remove_project(&ok, &argv, "p1");
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["ok"], true);
        assert_eq!(
            body["report"][vct_launcher_core::removal_report::REMOVAL_REPORT_PROJECT_ID_KEY],
            "p1"
        );
        assert_eq!(
            body["report"]["collectionsDropped"][0],
            "Alpha_KnowledgeGraph"
        );
        let logged = std::fs::read_to_string(tmp.path().join("argv.log")).unwrap();
        assert_eq!(logged, "--remove-project\np1\n--yes\n");

        // Review L6: exit 0 without a report for THIS project is no success.
        let silent = fake_launcher(tmp.path(), "silent", 0, "");
        let (status, body) = run_remove_project(&silent, &argv, "p1");
        assert_eq!(status, StatusCode::BAD_GATEWAY);
        assert_eq!(body["ok"], false);
        let other = fake_launcher(tmp.path(), "other", 0, &real_report_shape("p2"));
        assert_eq!(
            run_remove_project(&other, &argv, "p1").0,
            StatusCode::BAD_GATEWAY
        );

        let stopped = fake_launcher(tmp.path(), "stopped", 2, "");
        let (status, body) = run_remove_project(&stopped, &argv, "p1");
        assert_eq!(status, StatusCode::CONFLICT);
        assert_eq!(body["stopped"], true);
        assert_eq!(body["error"], "stderr note");

        // Review L5: any other failure is not "stopped".
        let failed = fake_launcher(tmp.path(), "failed", 3, "");
        let (status, body) = run_remove_project(&failed, &argv, "p1");
        assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
        assert!(body.get("stopped").is_none());

        let refused = fake_launcher(tmp.path(), "refused", 1, "");
        assert_eq!(
            run_remove_project(&refused, &argv, "p1").0,
            StatusCode::BAD_REQUEST
        );
    }

    #[tokio::test]
    async fn the_root_is_refused_and_an_unknown_project_is_404() {
        let db = Db::open_in_memory().expect("db");
        db.insert_project(
            "root",
            "VCO",
            "/w/root",
            ProjectHost::OrchestratorRoot,
            "vco-root",
        )
        .unwrap();
        let db = Arc::new(db);
        let base = spawn(db.clone()).await;
        let client = reqwest::Client::new();
        let r = client
            .delete(format!("{}/cli/projects/root", base))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), reqwest::StatusCode::FORBIDDEN);
        assert!(db.get_project("root").unwrap().is_some());
        let r = client
            .delete(format!("{}/cli/projects/nope", base))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), reqwest::StatusCode::NOT_FOUND);
    }

    /// The pre-Q5 route deleted ONLY the row. With no launcher binary beside
    /// the hub (a test binary's directory holds none) the route must refuse
    /// loudly and leave the row, never fall back to that row-only delete.
    #[tokio::test]
    async fn without_a_launcher_binary_nothing_is_deleted() {
        if launcher_beside_hub().is_some() {
            return; // a build tree that happens to carry one: nothing to prove here
        }
        let db = Db::open_in_memory().expect("db");
        db.insert_project("p1", "Alpha", "/w/p1", ProjectHost::Base, "alpha")
            .unwrap();
        let db = Arc::new(db);
        let base = spawn(db.clone()).await;
        let r = reqwest::Client::new()
            .delete(format!("{}/cli/projects/p1?confirm=true", base))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), reqwest::StatusCode::SERVICE_UNAVAILABLE);
        assert!(db.get_project("p1").unwrap().is_some(), "the row must stay");
    }

    /// Review L7 + owner ruling 2026-11-11 ("never a silent drop"): a DELETE
    /// that would drop the collections without `confirm=true` is refused
    /// before anything runs — an older vct-cli or a script holding the hub
    /// token gets a 4xx, never the destructive default. `keep_collections`
    /// needs no confirmation, and a confirmed request passes the gate (it
    /// then meets the next refusal: no launcher beside a test binary).
    #[tokio::test]
    async fn a_removal_that_drops_collections_needs_the_caller_confirm() {
        if launcher_beside_hub().is_some() {
            return; // a build tree that happens to carry one: see the 503 arms below
        }
        let db = Db::open_in_memory().expect("db");
        db.insert_project("p1", "Alpha", "/w/p1", ProjectHost::Base, "alpha")
            .unwrap();
        let db = Arc::new(db);
        let base = spawn(db.clone()).await;
        let client = reqwest::Client::new();

        let r = client
            .delete(format!("{}/cli/projects/p1", base))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), reqwest::StatusCode::BAD_REQUEST);
        let body: serde_json::Value = r.json().await.unwrap();
        assert_eq!(body["ok"], false);
        assert_eq!(body["confirm_required"], true);
        assert!(
            db.get_project("p1").unwrap().is_some(),
            "nothing was removed"
        );

        // keep_collections drops nothing: no confirmation needed (the request
        // passes the confirm gate and meets the no-launcher refusal).
        let r = client
            .delete(format!("{}/cli/projects/p1?keep_collections=true", base))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), reqwest::StatusCode::SERVICE_UNAVAILABLE);
        // An explicit confirm passes the gate the same way.
        let r = client
            .delete(format!("{}/cli/projects/p1?confirm=true", base))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), reqwest::StatusCode::SERVICE_UNAVAILABLE);
        assert!(
            db.get_project("p1").unwrap().is_some(),
            "still nothing removed"
        );
    }
}
