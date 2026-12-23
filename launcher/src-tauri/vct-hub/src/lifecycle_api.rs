//! Hub routes exposing the services + per-project-module lifecycle
//! surface over HTTP.
//!
//! ─── Status (v0.2.21 Step 15) ─────────────────────────────────────
//!
//! This file defines the *contract* — routes, JSON envelopes, error
//! shapes — that downstream consumers (the launcher GUI, external
//! tooling, the bundled CLI) will eventually call to drive supervised
//! lifecycle through HTTP rather than direct Tauri commands. The
//! BODIES of most handlers are deliberately 501 stubs.
//!
//! Why stubs and not real implementations: per the master plan
//! `.claude/context/plans/v0.2.21-hub-detachment-and-resolver.md`
//! §"Step 4 replan (2026-05-20)", supervisor relocation
//! (services-watcher + per-module container supervision) is deferred
//! from Step 4 to Step 24, where it pairs with Stream B's
//! `module_supervisor.rs` port. During v0.2.21 the launcher STILL
//! owns the live supervisor; the hub doesn't have a runtime that can
//! probe Podman/Docker, restart services on crash, or stop a module
//! container. Implementing the bodies here BEFORE Step 24 lands would
//! either:
//!
//!   (a) Reach back into the launcher process via reverse-IPC — wrong
//!       direction (the design is launcher-thin-client over hub), or
//!   (b) Duplicate the launcher's `commands::lifecycle.rs` logic in
//!       the hub crate — guaranteed drift between two copies that
//!       both probe the same Podman socket.
//!
//! Both options are strictly worse than landing the wire contract
//! now and the bodies in Step 24 alongside the supervisor port.
//!
//! ─── What v0.2.21 still ships from this file ──────────────────────
//!
//! * `GET /services/status` returns a real (skeleton) snapshot
//!   matching `ServicesRuntimeSnapshot` from
//!   `launcher/src-tauri/src/commands/lifecycle.rs`. `degraded: true`
//!   plus all services reporting `running: false`. This pins the
//!   wire-contract for v0.2.22+ — once Step 24 lands the supervisor
//!   in the hub, the same handler will populate it with real probe
//!   results, and downstream parsers won't need to change shape.
//!
//! * Container services lifecycle routes and unfinished module routes return
//!   `501 not_implemented_v0_2_21` with a structured envelope
//!   pointing at Step 24. The native `local_models` routes are the exception:
//!   v0.2.111 connects them to the child supervisor already owned by this hub.
//!
//! ─── Wire-contract symmetry with the Tauri commands ───────────────
//!
//! The route layout intentionally mirrors the Tauri-side surface in
//! `src/commands/lifecycle.rs` (services_status, services_start_all,
//! services_stop_all, services_restart_all, service_{start,stop,restart})
//! and `src/commands/module_service.rs` (restart_module_container, the
//! generic per-module Restart that subsumes the retired RL-specific
//! command — v0.2.102 W5-B OD-11).
//! Step 24's body-fill will be mechanical — same input args, same
//! output shapes — because the contracts were designed in lockstep
//! here.
//!
//! ─── Error envelope ───────────────────────────────────────────────
//!
//! Same shape as `modules_api` / `config_api`:
//!
//! ```json
//! { "error": { "code": "...", "message": "..." } }
//! ```
//!
//! The 501 code is `not_implemented_v0_2_21` — release-pinned so a
//! stale client running against a newer hub sees a different code
//! (e.g. `not_implemented` plain) on the off-chance a follow-on
//! release wants to redefine the stub scope.

use axum::{
    extract::{Path, State},
    http::StatusCode,
    response::IntoResponse,
    routing::{get, post},
    Json, Router,
};
use serde::Deserialize;

use vct_launcher_core::db::Db;

use super::modules_api::LauncherDbHandle;

// ─── Router ──────────────────────────────────────────────────────

pub fn router() -> Router<LauncherDbHandle> {
    Router::new()
        // Services lifecycle (mirrors src/commands/lifecycle.rs).
        .route("/services/status", get(services_status))
        .route("/services/start-all", post(services_start_all))
        .route("/services/stop-all", post(services_stop_all))
        .route("/services/restart-all", post(services_restart_all))
        .route("/services/{name}/start", post(service_start))
        .route("/services/{name}/stop", post(service_stop))
        .route("/services/{name}/restart", post(service_restart))
        // Per-project module lifecycle (generalises src/commands/module_service.rs).
        .route(
            "/projects/{project_id}/modules/{module_id}/status",
            get(module_status),
        )
        .route(
            "/projects/{project_id}/modules/{module_id}/start",
            post(module_start),
        )
        .route(
            "/projects/{project_id}/modules/{module_id}/stop",
            post(module_stop),
        )
        .route(
            "/projects/{project_id}/modules/{module_id}/restart",
            post(module_restart),
        )
        // v0.2.61 (Option H): GLOBAL module start. The hub is now the
        // SOLE spawn point for global containers — the launcher delegates
        // here (after ensuring the hub is up) instead of spawning podman
        // itself, so the per-spawn module-identity token is minted +
        // registered in the hub's in-memory set at the one place the
        // container is created. (Collapses the former two byte-identical
        // spawn paths: launcher start_global_container_for_module + the
        // hub supervisor. See module_identity.rs.)
        .route("/modules/{module_id}/start", post(global_module_start))
}

// ─── Error envelope ─────────────────────────────────────────────

// v0.2.54 Track J: error_response moved to the shared
// `crate::http_error` module (was four byte-identical copies).
use crate::http_error::error_response;

/// The single 501 envelope used by every stubbed handler. Centralised
/// so the message stays consistent (and a single edit when Step 24
/// fleshes the bodies in won't leave stale messages behind in a
/// handler we forgot to update).
fn not_implemented_v0_2_21() -> axum::response::Response {
    error_response(
        StatusCode::NOT_IMPLEMENTED,
        "not_implemented_v0_2_21",
        "Services/module lifecycle is owned by the launcher in v0.2.21; \
         the hub proxy will activate in Step 24 (Stream B merge). The \
         launcher GUI continues to drive lifecycle via its existing \
         Tauri commands.",
    )
}

// ─── ServicesRuntimeSnapshot shape ──────────────────────────────
//
// v0.2.97: ONE wire shape, shared with the launcher's `services_status`
// (`vct_launcher_core::services::service_status`). Until then this file
// hand-mirrored the launcher's structs and its `services.toml` adoption
// enum; both are built from the launcher.db `service_endpoints` rows now.
pub use vct_launcher_core::services::service_status::{
    ServiceRuntimeState, ServicesRuntimeSnapshot,
};

/// The services `/services/status` reports, before any probe.
///
/// The three core services come from their `service_endpoints` rows (the
/// ONE machine resolver): port, health URL (the row's host and port), mode and
/// container. Until v0.2.97 they were the literals 8081 / 11435 / 11440 under
/// the premise that container ports are "fixed by the compose file, with no
/// fallback chain" — false even then (compose ports are env-substituted, and
/// adopted/parallel endpoints existed). Local models are always VCO-managed;
/// an Ollama-era adopted row is converted by the update's Python reconcile.
///
/// This list is a SUPERSET of the launcher's services table: it also
/// answers "what runs on this machine?" for the model gateway, which is a
/// PROCESS, not a container and not an endpoint row (`mode: None`):
///
///   * It is bound to loopback, so its health URL says `127.0.0.1` rather
///     than `localhost`. The gateway REFUSES a non-loopback bind and
///     rejects any request whose peer is not loopback; `localhost` can
///     resolve to a routable address on a misconfigured host.
///   * v0.2.95: its port is RESOLVED
///     (`vct_launcher_core::services::model_gateway_port::resolve_port`),
///     the same chain the launcher's card and the hub's supervisor walk.
///   * The infra watchdog does NOT supervise it: it acts only on
///     `infra_watchdog::CANONICAL_INFRA_SERVICES`; the gateway is healed by
///     `crate::gateway_watchdog`.
fn canonical_service_skeletons(db: &Db) -> Vec<ServiceRuntimeState> {
    use vct_launcher_core::services::service_endpoints::{machine_row, CoreService};
    use vct_launcher_core::services::service_status::service_state;
    let gateway_port = vct_launcher_core::services::model_gateway_port::resolve_port();
    let mut out: Vec<ServiceRuntimeState> = CoreService::ALL
        .into_iter()
        .map(|svc| service_state(svc, machine_row(db, svc)))
        .collect();
    out.push(ServiceRuntimeState {
        name: "model_gateway".to_string(),
        running: false,
        port: gateway_port,
        url: vct_launcher_core::services::model_gateway_port::health_url(gateway_port),
        externally_managed: false,
        mode: None,
        endpoint: None,
        container_name: None,
        zombie: false,
        pending_choice: false,
        hand_to_vco_offered: false,
    });
    out
}

/// True when a core service has no `service_endpoints` row.
fn endpoints_missing(services: &[ServiceRuntimeState]) -> bool {
    services
        .iter()
        .any(|s| s.mode.is_some() && s.endpoint.is_none())
}

// ─── Path-arg types ─────────────────────────────────────────────

#[derive(Debug, Deserialize)]
struct ServiceNamePath {
    name: String,
}

#[derive(Debug, Deserialize)]
struct ProjectModulePath {
    project_id: String,
    module_id: String,
}

// ─── Handlers ────────────────────────────────────────────────────
//
// Container lifecycle handlers still take the DB state for Step 24's body-
// fill. Native local-models actions use it now to verify the endpoint row;
// the module handlers below likewise read their live install/manifest state.

/// `GET /services/status` — services snapshot.
///
/// v0.2.21 returns a skeleton with `degraded: true` + every service
/// in its compiled-default state (`running: false`, ports from the
/// canonical default list, `adoption_mode: unresolved`). The wire
/// shape exactly matches what `commands::lifecycle::services_status`
/// produces in the launcher (modulo `degraded`, which is new — see
/// the struct doc), so a downstream consumer's JSON parser doesn't
/// need to change when Step 24 plugs in the real probe pipeline.
///
/// Note: this is NOT a 501. The launcher's tray pill polls
/// `services_status` every 30s; we want a hub-side equivalent
/// returning a *parseable* response from day one so the launcher
/// (when it later migrates to thin-client over the hub) has a
/// well-defined fallback while the supervisor is bootstrapping.
async fn services_status(State(h): State<LauncherDbHandle>) -> impl IntoResponse {
    let services = canonical_service_skeletons(&h.0);
    let snapshot = ServicesRuntimeSnapshot {
        endpoints_missing: endpoints_missing(&services),
        services,
        runtime: None,
        needs_podman_machine_start: false,
        degraded: true,
    };
    Json(snapshot).into_response()
}

async fn services_start_all(State(_h): State<LauncherDbHandle>) -> impl IntoResponse {
    not_implemented_v0_2_21()
}

async fn services_stop_all(State(_h): State<LauncherDbHandle>) -> impl IntoResponse {
    not_implemented_v0_2_21()
}

async fn services_restart_all(State(_h): State<LauncherDbHandle>) -> impl IntoResponse {
    not_implemented_v0_2_21()
}

async fn service_start(
    State(h): State<LauncherDbHandle>,
    Path(p): Path<ServiceNamePath>,
) -> impl IntoResponse {
    native_service_action(h, p.name, "start").await
}

async fn service_stop(
    State(h): State<LauncherDbHandle>,
    Path(p): Path<ServiceNamePath>,
) -> impl IntoResponse {
    native_service_action(h, p.name, "stop").await
}

async fn service_restart(
    State(h): State<LauncherDbHandle>,
    Path(p): Path<ServiceNamePath>,
) -> impl IntoResponse {
    native_service_action(h, p.name, "restart").await
}

/// v0.2.111: the native local model server is the one service whose child
/// supervisor already lives in the hub. Its pre-existing service routes are
/// therefore real; every container route remains the launcher's 501 stub.
async fn native_service_action(
    h: LauncherDbHandle,
    name: String,
    action: &'static str,
) -> axum::response::Response {
    native_service_action_with(
        h,
        name,
        action,
        super::local_models_native::supervisor_available,
        super::local_models_native::service_action,
    )
    .await
}

async fn native_service_action_with<A, R>(
    h: LauncherDbHandle,
    name: String,
    action: &'static str,
    available: A,
    run: R,
) -> axum::response::Response
where
    A: FnOnce() -> bool,
    R: FnOnce(
            LauncherDbHandle,
            &'static str,
        ) -> Result<
            super::local_models_native::UserActionOutcome,
            super::local_models_native::ServiceActionError,
        >
        + Send
        + 'static,
{
    use super::local_models_native::ServiceActionError as NativeActionError;
    use vct_launcher_core::services::service_endpoints::{machine_row, CoreService};

    let native = CoreService::from_input(&name) == Some(CoreService::LocalModels)
        && super::local_models_native::is_native_managed(
            machine_row(&h.0, CoreService::LocalModels).as_ref(),
        );
    if !native {
        return not_implemented_v0_2_21();
    }
    if !available() {
        return error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "native_supervisor_unavailable",
            "the native local model server supervisor is not running in this hub",
        );
    }
    let result = tokio::task::spawn_blocking(move || run(h, action)).await;
    match result {
        Ok(Ok(outcome)) => Json(outcome).into_response(),
        // v0.2.112 (fix wave C): the hub's shutdown trigger is set, so no
        // Start or Restart begins any more. 503, like an absent supervisor:
        // the service is going away, the request itself is fine.
        Ok(Err(NativeActionError::ShuttingDown)) => error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "hub_shutting_down",
            "the hub is shutting down; no native local model server action is started any more",
        ),
        Ok(Err(NativeActionError::NotSupervised)) => error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "native_supervisor_unavailable",
            "the native local model server supervisor is not running in this hub",
        ),
        Ok(Err(NativeActionError::Failed(why))) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "native_lifecycle_failed",
            why,
        ),
        Err(e) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "native_lifecycle_failed",
            format!("native lifecycle task failed: {e}"),
        ),
    }
}

// ─── Module-lifecycle handlers (Step 24 commit b) ─────────────────
//
// Filled in by Step 24's Stream B port. The launcher's Tauri-side
// commands (`commands::module_service::restart_module_container`;
// the launcher's running-state read is `module_health_snapshot`) proxy here via the `hub_proxy_module_*` helpers
// in `launcher/src-tauri/src/commands/module_service.rs`. The supervisor
// logic lives in `module_supervisor.rs`.

/// `GET /projects/{project_id}/modules/{module_id}/status` — returns
/// `{"running": bool, "container_name": String?}`.
async fn module_status(
    State(h): State<LauncherDbHandle>,
    Path(p): Path<ProjectModulePath>,
) -> impl IntoResponse {
    let install = match h.0.get_module_install(&p.project_id, &p.module_id) {
        Ok(Some(i)) => i,
        Ok(None) => {
            return Json(serde_json::json!({
                "running": false,
                "container_name": null,
            }))
            .into_response();
        }
        Err(e) => {
            return error_response(
                StatusCode::INTERNAL_SERVER_ERROR,
                "internal_error",
                format!("get_module_install: {}", e),
            )
        }
    };
    let container_name = install.container_name.unwrap_or_default();
    if container_name.is_empty() {
        return Json(serde_json::json!({
            "running": false,
            "container_name": null,
        }))
        .into_response();
    }
    let running = super::module_supervisor::is_container_running(&container_name)
        .await
        .unwrap_or(false);
    Json(serde_json::json!({
        "running": running,
        "container_name": container_name,
    }))
    .into_response()
}

/// `POST /projects/{project_id}/modules/{module_id}/start` — proxy
/// for `start_container_after_install`. Body: empty (manifest is
/// resolved from the on-disk catalog walked by
/// `module_supervisor::lookup_manifest_by_id`). Returns
/// `{"container_name": String}` on success.
///
/// v0.2.49 Phase 3 (this version): production-wired. The previous
/// implementation returned 501 + `not_implemented_supervisor_install`
/// — that comment said "Phase 3+ wires the catalog resolver". This is
/// that step.
///
/// Error envelopes:
///   * 404 `project_not_found`   — no row in `projects` for `project_id`.
///   * 404 `manifest_not_found`  — no on-disk manifest for `module_id`.
///   * 400 `not_container_module` — manifest's runtime type isn't
///     `container` or `service` (the supervisor only handles long-
///     running daemons; CLI / mcp_stdio modules are on-demand).
///   * 500 `internal_error`       — DB error, container start failure,
///     manifest parse error.
///
/// Idempotency: `start_container_after_install` calls
/// `start_container_for_module` which `podman rm -f`s any same-named
/// container first. Calling this endpoint while a container is already
/// running force-restarts it (the launcher-side path has the same
/// behaviour; see `start_container_for_module`'s docstring).
async fn module_start(
    State(h): State<LauncherDbHandle>,
    Path(p): Path<ProjectModulePath>,
) -> impl IntoResponse {
    // Resolve project.
    let project = match h.0.get_project(&p.project_id) {
        Ok(Some(pj)) => pj,
        Ok(None) => {
            return error_response(
                StatusCode::NOT_FOUND,
                "project_not_found",
                format!("no project with id {}", p.project_id),
            );
        }
        Err(e) => {
            return error_response(
                StatusCode::INTERNAL_SERVER_ERROR,
                "internal_error",
                format!("get_project({}): {}", p.project_id, e),
            );
        }
    };

    // Resolve manifest from the on-disk catalog (modules + bundled).
    let manifest = match super::module_supervisor::lookup_manifest_by_id(&p.module_id) {
        Some(m) => m,
        None => {
            return error_response(
                StatusCode::NOT_FOUND,
                "manifest_not_found",
                format!(
                    "no manifest found for module_id {} in catalog \
                     (~/.vct/modules + ~/.vct/bundled_manifests)",
                    p.module_id
                ),
            );
        }
    };

    // Gate on runtime type — only `container` / `service` modules go
    // through the supervisor's `podman run` path. Reject upfront with a
    // clear error rather than failing inside `start_container_for_module`.
    if !matches!(manifest.runtime.r#type.as_str(), "container" | "service") {
        return error_response(
            StatusCode::BAD_REQUEST,
            "not_container_module",
            format!(
                "module {} has runtime.type='{}' — only container / service \
                 modules can be started via this endpoint",
                p.module_id, manifest.runtime.r#type
            ),
        );
    }

    // Hand off to the supervisor. `start_container_after_install`:
    //   1. Allocates `projects.rl_port` if not yet set.
    //   2. Calls `start_container_for_module` (variant-aware image ref
    //      + v0.2.49 pre-pull-with-auth + podman run).
    //   3. Persists `module_installs.container_name` for resume-on-boot.
    match super::module_supervisor::start_container_after_install(&manifest, &project, &h.0).await {
        Ok(container_name) => {
            Json(serde_json::json!({ "container_name": container_name })).into_response()
        }
        Err(e) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "container_start_failed",
            format!(
                "start_container_after_install({}, {}): {}",
                p.project_id, p.module_id, e
            ),
        ),
    }
}

/// `POST /modules/{module_id}/start` — GLOBAL module start (v0.2.61,
/// Option H). The hub is the sole spawn point for global containers; the
/// launcher delegates here (after `ensure_hub_running`) instead of
/// spawning podman directly. This routes through
/// `start_global_container_supervisor`, which mints + registers the
/// per-spawn module-identity token (`VCT_MODULE_TOKEN`) and injects it —
/// the credential the container then presents to the hub's module-scoped
/// data routes. Returns `{"container_name": String}`.
///
/// Error envelopes:
///   * 404 `manifest_not_found`   — no on-disk manifest for `module_id`.
///   * 400 `not_container_module` — runtime type isn't container/service.
///   * 500 `container_start_failed` — supervisor/podman failure.
async fn global_module_start(
    State(h): State<LauncherDbHandle>,
    Path(module_id): Path<String>,
) -> impl IntoResponse {
    let manifest = match super::module_supervisor::lookup_manifest_by_id(&module_id) {
        Some(m) => m,
        None => {
            return error_response(
                StatusCode::NOT_FOUND,
                "manifest_not_found",
                format!(
                    "no manifest found for module_id {} in catalog \
                     (~/.vct/modules + ~/.vct/bundled_manifests)",
                    module_id
                ),
            );
        }
    };

    if !matches!(manifest.runtime.r#type.as_str(), "container" | "service") {
        return error_response(
            StatusCode::BAD_REQUEST,
            "not_container_module",
            format!(
                "module {} has runtime.type='{}' — only container / service \
                 modules can be started via this endpoint",
                module_id, manifest.runtime.r#type
            ),
        );
    }

    let db = h.0.clone();
    let started = finish_or_keep_going(GLOBAL_START_ANSWER_WITHIN, {
        let (db, module_id) = (db.clone(), module_id.clone());
        async move {
            let result = super::module_supervisor::start_global_container_supervisor(
                &manifest, &module_id, &db,
            )
            .await;
            record_global_start(&db, &module_id, &result);
            result
        }
    })
    .await;
    match started {
        Some(Ok(container_name)) => {
            Json(serde_json::json!({ "container_name": container_name })).into_response()
        }
        Some(Err(e)) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "container_start_failed",
            format!("start_global_container_supervisor({}): {}", module_id, e),
        ),
        None => error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "container_start_in_progress",
            format!(
                "{module_id} is still being prepared (its image is being built or downloaded, which \
                 can take many minutes); it starts by itself when that is done"
            ),
        ),
    }
}

/// How long [`global_module_start`] makes its caller wait. The launcher gives
/// up at 90 s (`commands/module_service.rs::hub_proxy_global_module_start`), so
/// the answer must come before that.
const GLOBAL_START_ANSWER_WITHIN: std::time::Duration = std::time::Duration::from_secs(75);

/// Run `work` in a task of its own and wait for it at most `within`. `None`: it
/// is still running, and goes on. A caller that hangs up does not stop it
/// either: a dropped request used to take an image build of many minutes with
/// it, at every start again.
async fn finish_or_keep_going<T: Send + 'static>(
    within: std::time::Duration,
    work: impl std::future::Future<Output = Result<T, String>> + Send + 'static,
) -> Option<Result<T, String>> {
    match tokio::time::timeout(within, tokio::spawn(work)).await {
        Ok(Ok(result)) => Some(result),
        Ok(Err(e)) => Some(Err(format!("the start task ended abnormally: {e}"))),
        Err(_) => None,
    }
}

/// What the module's tile shows: the caller may be gone when the start ends.
/// The launcher recorded `error` when its request ran out of time, so a start
/// that then succeeded puts the row back to `installed`.
fn record_global_start(
    db: &vct_launcher_core::db::Db,
    module_id: &str,
    result: &Result<String, String>,
) {
    let _ = match result {
        Ok(name) => db
            .set_global_module_container_name(module_id, name)
            .and_then(|_| db.set_global_module_last_error(module_id, None))
            .and_then(|_| db.heal_started_global_module_installs().map(|_| ())),
        Err(e) => db.set_global_module_last_error(module_id, Some(e)),
    };
}

/// `POST /projects/{project_id}/modules/{module_id}/stop` — stop +
/// remove the per-project container. Idempotent: nonexistent container
/// → 204. Reads `container_name` from the module_installs row before
/// invoking the supervisor.
async fn module_stop(
    State(h): State<LauncherDbHandle>,
    Path(p): Path<ProjectModulePath>,
) -> impl IntoResponse {
    let install = match h.0.get_module_install(&p.project_id, &p.module_id) {
        Ok(Some(i)) => i,
        Ok(None) => {
            return (StatusCode::NO_CONTENT, Json(serde_json::json!({}))).into_response();
        }
        Err(e) => {
            return error_response(
                StatusCode::INTERNAL_SERVER_ERROR,
                "internal_error",
                format!("get_module_install: {}", e),
            )
        }
    };
    let container_name = install.container_name.unwrap_or_default();
    if container_name.is_empty() {
        return (StatusCode::NO_CONTENT, Json(serde_json::json!({}))).into_response();
    }
    match super::module_supervisor::stop_container_for_project(&container_name).await {
        Ok(()) => Json(serde_json::json!({"stopped": container_name})).into_response(),
        Err(e) => error_response(
            StatusCode::INTERNAL_SERVER_ERROR,
            "internal_error",
            format!("stop_container_for_project: {}", e),
        ),
    }
}

/// `POST /projects/{project_id}/modules/{module_id}/restart` — 501 by
/// DECISION (v0.2.75 RL-15), not by omission.
///
/// DECIDED POSTURE: GUI-alive in-process restart is the SUPPORTED path —
/// the launcher's `restart_module_container` command (the module tile's
/// Restart, since v0.2.102 W5-B OD-11) drives
/// `module_supervisor` in-process via `commands/module_service.rs`, with
/// the launcher's full manifest context in hand. A hub-side restart would
/// need its own manifest CATALOG RESOLVER (manifest discovery + variant
/// resolution without a launcher process); building a partial resolver
/// just to serve this route would fork the resolution logic and drift
/// from the launcher's (the exact cross-language-fork failure mode the
/// house rules forbid). So the route stays 501 — deliberately.
///
/// UNLOCK CONDITION: the Phase 3+ manifest catalog resolver (one shared
/// resolution home reachable from the hub). When THAT lands, wire this
/// route through it; do NOT implement a partial resolver here earlier.
async fn module_restart(
    State(_h): State<LauncherDbHandle>,
    Path(p): Path<ProjectModulePath>,
) -> impl IntoResponse {
    let _ = (p.project_id, p.module_id);
    error_response(
        StatusCode::NOT_IMPLEMENTED,
        "not_implemented_supervisor_restart",
        "Hub-side restart needs a manifest catalog resolver — landed in a \
         Phase 3+ step. The launcher's restart_module_container command \
         (the module tile's Restart) continues to call module_supervisor \
         in-process via commands/module_service.rs.",
    )
}

// ─── Tests ───────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use axum::Router;
    use std::sync::Arc;
    use vct_launcher_core::db::Db;

    /// Spawn the lifecycle_api router on a random local port. Mirrors
    /// `spawn_config_api_hub` in config_api.rs::tests and
    /// `spawn_modules_api_hub` in modules_api.rs::tests so test
    /// fixtures stay symmetric across the three route modules.
    async fn spawn_lifecycle_api_hub() -> (String, LauncherDbHandle) {
        let db = Db::open_in_memory().expect("in-memory db");
        // Every service at the unroutable sentinel; a test that is about
        // the rows seeds its own.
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

    /// A start that outlasts the launcher's request: the launcher wrote
    /// `error`, the hub finishes and the module counts as live again (it is
    /// resumed, and the hub stays reachable from its container). A start that
    /// fails keeps its reason and does not count.
    #[test]
    fn a_start_finished_after_the_caller_left_makes_the_row_live_again() {
        use vct_launcher_core::db::models::ModuleStatus;
        let db = Db::open_in_memory().unwrap();
        db.insert_global_module_install("g", "m", "1", "/m")
            .unwrap();
        db.set_global_module_status("m", ModuleStatus::Error, Some("in progress".into()))
            .unwrap();

        record_global_start(&db, "m", &Err("no space".into()));
        let row = db.get_global_module_install("m").unwrap().unwrap();
        assert_eq!(row.status, ModuleStatus::Error);
        assert_eq!(row.last_error.as_deref(), Some("no space"));
        assert!(!db.has_live_global_module_install().unwrap());

        record_global_start(&db, "m", &Ok("m".into()));
        let row = db.get_global_module_install("m").unwrap().unwrap();
        assert_eq!(row.status, ModuleStatus::Installed);
        assert_eq!(row.last_error, None);
        assert!(db.has_live_global_module_install().unwrap());
    }

    /// Assert that a response has status 501 + the canonical
    /// not_implemented_v0_2_21 envelope. Factored so each stub-route
    /// test stays a 3-liner.
    async fn assert_501_envelope(resp: reqwest::Response) {
        assert_eq!(resp.status(), 501, "expected 501 Not Implemented");
        let body: serde_json::Value = resp.json().await.expect("json body");
        let err = body.get("error").expect("error envelope");
        assert_eq!(
            err.get("code").and_then(|v| v.as_str()),
            Some("not_implemented_v0_2_21"),
            "expected code=not_implemented_v0_2_21, got: {:?}",
            body
        );
        // Sanity-check the message points at Step 24 + the launcher
        // owning v0.2.21 lifecycle. Keeps the message-string regression
        // visible if a future edit accidentally drops the breadcrumb.
        let msg = err
            .get("message")
            .and_then(|v| v.as_str())
            .unwrap_or_default();
        assert!(
            msg.contains("v0.2.21") && msg.contains("Step 24"),
            "expected message to mention v0.2.21 + Step 24, got: {:?}",
            msg
        );
    }

    #[tokio::test]
    async fn services_status_returns_degraded_skeleton() {
        // v0.2.95: the gateway row's port is RESOLVED now, and resolution
        // reads `<vct_root>/model-gateway.{port,last-port}`. Without this
        // guard the assertion below would be against the DEVELOPER'S machine
        // — and it was: this test went red on a box whose last-port record
        // says 11467, for a code change that is correct. A fresh state dir
        // makes "no evidence anywhere" true, which is what the documented
        // defaults below assert.
        let _state = VctStateDirGuard::new();
        let (base, h) = spawn_lifecycle_api_hub().await;
        seed_distinct_rows(&h.0);
        let resp = reqwest::get(format!("{}/services/status", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        // degraded must be true: the hub assembles no live probe.
        assert_eq!(body.get("degraded").and_then(|v| v.as_bool()), Some(true));
        assert!(body.get("runtime").map(|v| v.is_null()).unwrap_or(false));
        assert_eq!(
            body.get("needs_podman_machine_start")
                .and_then(|v| v.as_bool()),
            Some(false)
        );
        assert_eq!(
            body.get("endpoints_missing").and_then(|v| v.as_bool()),
            Some(false)
        );

        let services = body
            .get("services")
            .and_then(|v| v.as_array())
            .expect("services array");
        assert_eq!(services.len(), 4, "expected 4 canonical services");
        let by_name: std::collections::HashMap<&str, &serde_json::Value> = services
            .iter()
            .map(|s| (s.get("name").and_then(|v| v.as_str()).unwrap_or(""), s))
            .collect();

        // (name, port, url, mode, container, externally_managed)
        for (name, port, url, mode, container, external) in [
            (
                "weaviate",
                18081u64,
                "http://localhost:18081/v1/meta",
                Some("adopted_container"),
                Some("their_weaviate"),
                true,
            ),
            (
                "local_models",
                11436,
                "http://localhost:11436/v1/models",
                Some("vco_managed"),
                Some("vco_local_models"),
                false,
            ),
            (
                "code_embed",
                21440,
                "http://127.0.0.1:21440/health",
                Some("vco_managed"),
                Some("vco_code_embed"),
                false,
            ),
            (
                "model_gateway",
                11436,
                "http://127.0.0.1:11436/health",
                None,
                None,
                false,
            ),
        ] {
            let s = by_name
                .get(name)
                .unwrap_or_else(|| panic!("missing service {}", name));
            assert_eq!(
                s.get("running").and_then(|v| v.as_bool()),
                Some(false),
                "{name}"
            );
            assert_eq!(s.get("port").and_then(|v| v.as_u64()), Some(port), "{name}");
            assert_eq!(s.get("url").and_then(|v| v.as_str()), Some(url), "{name}");
            assert_eq!(s.get("mode").and_then(|v| v.as_str()), mode, "{name}");
            assert_eq!(
                s.get("container_name").and_then(|v| v.as_str()),
                container,
                "{name}"
            );
            assert_eq!(
                s.get("externally_managed").and_then(|v| v.as_bool()),
                Some(external),
                "{name}"
            );
            assert_eq!(
                s.get("hand_to_vco_offered").and_then(|v| v.as_bool()),
                Some(false),
                "{name}"
            );
            assert_eq!(
                s.get("zombie").and_then(|v| v.as_bool()),
                Some(false),
                "{name}"
            );
        }
    }

    /// Three rows whose every fact differs from the compiled defaults.
    fn seed_distinct_rows(db: &Db) {
        use vct_launcher_core::db::service_endpoints::{EndpointMode, ServiceEndpointRow};
        let mut w = ServiceEndpointRow::new(
            "weaviate",
            EndpointMode::AdoptedContainer,
            "localhost",
            18081,
        );
        w.grpc_port = Some(50061);
        w.container_name = Some("their_weaviate".into());
        db.service_endpoint_seed_for_tests(&w).unwrap();
        db.service_endpoint_seed_for_tests(&ServiceEndpointRow::new(
            "local_models",
            EndpointMode::VcoManaged,
            "localhost",
            11436,
        ))
        .unwrap();
        db.service_endpoint_seed_for_tests(&ServiceEndpointRow::new(
            "code_embed",
            EndpointMode::VcoManaged,
            "127.0.0.1",
            21440,
        ))
        .unwrap();
    }

    /// PN-1: the native local-models endpoint is still VCO-managed, but no
    /// container verb or stale recorded container name may leak into status.
    #[test]
    fn native_local_models_status_has_no_container() {
        use vct_launcher_core::db::service_endpoints::{
            EndpointBackend, EndpointMode, ServiceEndpointRow,
        };
        let db = Db::open_in_memory().unwrap();
        let mut row =
            ServiceEndpointRow::new("local_models", EndpointMode::VcoManaged, "localhost", 11435);
        row.backend = EndpointBackend::Native;
        row.container_name = Some("stale_container_name".into());
        db.service_endpoint_seed_for_tests(&row).unwrap();

        let rows = canonical_service_skeletons(&db);
        let local = rows.iter().find(|s| s.name == "local_models").unwrap();
        assert_eq!(local.container_name, None);
        assert_eq!(
            local.endpoint.as_ref().unwrap().backend,
            EndpointBackend::Native
        );
    }

    #[tokio::test]
    async fn native_service_action_returns_exact_503_without_a_supervisor() {
        let _state = VctStateDirGuard::new();
        use vct_launcher_core::db::service_endpoints::{
            EndpointBackend, EndpointMode, ServiceEndpointRow,
        };
        let (_base, h) = spawn_lifecycle_api_hub().await;
        let mut row =
            ServiceEndpointRow::new("local_models", EndpointMode::VcoManaged, "localhost", 11435);
        row.backend = EndpointBackend::Native;
        h.0.service_endpoint_seed_for_tests(&row).unwrap();
        let resp = native_service_action_with(
            h,
            "local_models".into(),
            "stop",
            || false,
            |_h, _action| panic!("an unavailable supervisor is never called"),
        )
        .await;
        assert_eq!(resp.status(), 503);
        let body = axum::body::to_bytes(resp.into_body(), usize::MAX)
            .await
            .expect("error body");
        let body: serde_json::Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(
            body.pointer("/error/code").and_then(|v| v.as_str()),
            Some("native_supervisor_unavailable")
        );
    }

    #[tokio::test]
    async fn native_service_action_returns_exact_200_stop_outcome() {
        let _state = VctStateDirGuard::new();
        use vct_launcher_core::db::service_endpoints::{
            EndpointBackend, EndpointMode, ServiceEndpointRow,
        };
        let (_base, h) = spawn_lifecycle_api_hub().await;
        let mut row =
            ServiceEndpointRow::new("local_models", EndpointMode::VcoManaged, "localhost", 11435);
        row.backend = EndpointBackend::Native;
        h.0.service_endpoint_seed_for_tests(&row).unwrap();
        let resp = native_service_action_with(
            h,
            "local_models".into(),
            "stop",
            || true,
            |_h, action| {
                assert_eq!(action, "stop");
                Ok(super::super::local_models_native::UserActionOutcome {
                    action: action.into(),
                    running: false,
                    pid: None,
                })
            },
        )
        .await;
        assert_eq!(resp.status(), 200);
        let body = axum::body::to_bytes(resp.into_body(), usize::MAX)
            .await
            .expect("success body");
        let body: serde_json::Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(
            body,
            serde_json::json!({"action": "stop", "running": false, "pid": null})
        );
    }

    /// An inert native host for the route's gate test: the row says "native,
    /// managed" (so the route takes the native path), and nothing it can be
    /// asked to do reaches the machine — no paths, no preset, no pause
    /// marker, no deferral record. The production host (`HubHost`) must not
    /// be used here: a gate regression would let a Start reach it, and it
    /// runs the real deferral writer against the checkout the test binary
    /// was built from.
    struct InertNativeHost(Option<vct_launcher_core::db::service_endpoints::ServiceEndpointRow>);

    impl super::super::local_models_native::NativeHost for InertNativeHost {
        fn row(&self) -> Option<vct_launcher_core::db::service_endpoints::ServiceEndpointRow> {
            self.0.clone()
        }
        fn auto_restart_enabled(&self) -> bool {
            false
        }
        fn paused(&self) -> bool {
            false
        }
        fn set_paused(&mut self, _paused: bool) -> Result<(), String> {
            Ok(())
        }
        fn paths(&mut self) -> Result<super::super::local_models_native::NativePaths, String> {
            Err("inert test host: no launch paths".into())
        }
        fn write_preset(&mut self) -> Result<(), String> {
            Err("inert test host: no preset".into())
        }
        fn log_path(&self) -> std::path::PathBuf {
            std::path::PathBuf::new()
        }
        fn emit_unsupervised(&mut self, _detected: &str) -> Result<(), String> {
            Err("inert test host: no deferral writer".into())
        }
        fn resolve_unsupervised(&mut self) -> Result<(), String> {
            Ok(())
        }
    }

    /// v0.2.112 (fix wave C): once the hub's shutdown trigger is set, the
    /// route starts no native local model server action. The REAL chain —
    /// route → [`super::super::local_models_native::run_user_action`] with
    /// the gate answering "shutting down" → status — over the table of
    /// actions: Start and Restart answer 503 `hub_shutting_down`; a Stop
    /// starts nothing and is still served.
    #[tokio::test]
    async fn native_start_and_restart_answer_503_once_the_hub_is_shutting_down() {
        use super::super::local_models_native::{run_user_action, NativeSupervisor};
        let _state = VctStateDirGuard::new();
        use vct_launcher_core::db::service_endpoints::{
            EndpointBackend, EndpointMode, ServiceEndpointRow,
        };
        let (_base, h) = spawn_lifecycle_api_hub().await;
        let mut row =
            ServiceEndpointRow::new("local_models", EndpointMode::VcoManaged, "localhost", 11435);
        row.backend = EndpointBackend::Native;
        h.0.service_endpoint_seed_for_tests(&row).unwrap();

        for (action, status, code) in [
            ("start", 503, "hub_shutting_down"),
            ("restart", 503, "hub_shutting_down"),
            ("stop", 200, ""),
        ] {
            let host_row = row.clone();
            let resp = native_service_action_with(
                h.clone(),
                "local_models".into(),
                action,
                || true,
                move |_h, action| {
                    let mut supervisor =
                        NativeSupervisor::with_backoff(std::time::Duration::from_secs(1));
                    let mut host = InertNativeHost(Some(host_row));
                    run_user_action(&mut supervisor, &mut host, action, &|| true)
                },
            )
            .await;
            assert_eq!(resp.status(), status, "action {action:?}");
            let body = axum::body::to_bytes(resp.into_body(), usize::MAX)
                .await
                .expect("body");
            let body: serde_json::Value = serde_json::from_slice(&body).unwrap();
            if code.is_empty() {
                assert_eq!(body["action"], action, "a Stop is still served");
                assert_eq!(body["running"], false);
            } else {
                assert_eq!(
                    body.pointer("/error/code").and_then(|v| v.as_str()),
                    Some(code),
                    "action {action:?}"
                );
            }
        }
    }

    /// SE-4 red-proof (4): the skeleton's ports and health URLs are the
    /// ROWS', not the literals 8081 / 11435 / 11440 it carried until
    /// v0.2.97. Red against the literal skeleton.
    #[test]
    fn skeleton_ports_come_from_the_rows() {
        let _state = VctStateDirGuard::new();
        let db = Db::open_in_memory().unwrap();
        seed_distinct_rows(&db);
        let rows = canonical_service_skeletons(&db);
        let port = |n: &str| rows.iter().find(|s| s.name == n).unwrap().port;
        assert_eq!(
            (port("weaviate"), port("local_models"), port("code_embed")),
            (18081, 11436, 21440)
        );
        let s = services_status_endpoints_missing(&db);
        assert!(!s, "every core service has a row");
    }

    fn services_status_endpoints_missing(db: &Db) -> bool {
        endpoints_missing(&canonical_service_skeletons(db))
    }

    #[tokio::test]
    async fn services_start_all_returns_501() {
        let (base, _h) = spawn_lifecycle_api_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/services/start-all", base))
            .send()
            .await
            .expect("hub reachable");
        assert_501_envelope(resp).await;
    }

    #[tokio::test]
    async fn services_stop_all_returns_501() {
        let (base, _h) = spawn_lifecycle_api_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/services/stop-all", base))
            .send()
            .await
            .expect("hub reachable");
        assert_501_envelope(resp).await;
    }

    #[tokio::test]
    async fn services_restart_all_returns_501() {
        let (base, _h) = spawn_lifecycle_api_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/services/restart-all", base))
            .send()
            .await
            .expect("hub reachable");
        assert_501_envelope(resp).await;
    }

    #[tokio::test]
    async fn service_start_one_returns_501() {
        let (base, _h) = spawn_lifecycle_api_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/services/weaviate/start", base))
            .send()
            .await
            .expect("hub reachable");
        assert_501_envelope(resp).await;
    }

    #[tokio::test]
    async fn service_stop_one_returns_501() {
        let (base, _h) = spawn_lifecycle_api_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/services/ollama/stop", base))
            .send()
            .await
            .expect("hub reachable");
        assert_501_envelope(resp).await;
    }

    #[tokio::test]
    async fn service_restart_one_returns_501() {
        let (base, _h) = spawn_lifecycle_api_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/services/code_embed/restart", base))
            .send()
            .await
            .expect("hub reachable");
        assert_501_envelope(resp).await;
    }

    /// Step 24 commit b: module_status/stop are now wired. Unknown
    /// project_id → `{"running": false, "container_name": null}` (200).
    /// The wire-shape pins what the launcher proxy expects.
    #[tokio::test]
    async fn module_status_returns_running_false_for_unknown_project() {
        let (base, _h) = spawn_lifecycle_api_hub().await;
        let resp = reqwest::get(format!(
            "{}/projects/proj-unknown/modules/vct-rl-reranker/status",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(body.get("running").and_then(|v| v.as_bool()), Some(false));
        assert!(body
            .get("container_name")
            .map(|v| v.is_null())
            .unwrap_or(false));
    }

    /// v0.2.49 Phase 3 (hub-side supervisor auth port): module_start is
    /// no longer 501. With an empty in-memory DB, the endpoint returns
    /// 404 `project_not_found` — the resolver looked the project up
    /// first and didn't find it. Pre-v0.2.49 every request returned 501
    /// `not_implemented_supervisor_install` because the catalog resolver
    /// wasn't wired.
    #[tokio::test]
    async fn module_start_unknown_project_returns_404() {
        let (base, _h) = spawn_lifecycle_api_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!(
                "{}/projects/proj-123/modules/rl-reranker/start",
                base
            ))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 404, "empty DB → project_not_found");
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("project_not_found"),
            "expected project_not_found, got: {:?}",
            body
        );
    }

    /// Step 24 commit b: module_stop is idempotent — unknown project
    /// returns 204 No Content (not 501).
    #[tokio::test]
    async fn module_stop_returns_204_for_unknown_project() {
        let (base, _h) = spawn_lifecycle_api_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!(
                "{}/projects/proj-unknown/modules/vct-rl-reranker/stop",
                base
            ))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 204);
    }

    /// v0.2.75 RL-15 (DECIDED, was "not yet implemented"): module_restart
    /// returns 501 BY DESIGN. GUI-alive in-process restart
    /// (`restart_module_container` → module_supervisor via
    /// commands/module_service.rs) is the supported posture until the
    /// Phase 3+ manifest catalog resolver exists — a partial hub-side
    /// resolver would fork the launcher's manifest resolution and drift.
    /// This test PINS the deliberate 501; if it starts failing because the
    /// route grew an implementation, verify the implementation routes
    /// through the SHARED catalog resolver, then update this pin.
    ///
    /// v0.2.102 (W5-B review B1): the pin also asserts the 501's REMEDY
    /// text names a command that EXISTS. The remedy used to point users
    /// at `restart_rl_container`, retired in v0.2.102 — a remedy naming a
    /// dead command is worse than none. Red-proof: rename the command in
    /// the error body back to the retired name and the contains-assert
    /// fails.
    #[tokio::test]
    async fn module_restart_returns_501_supervisor_restart() {
        let (base, _h) = spawn_lifecycle_api_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!(
                "{}/projects/proj-123/modules/rl-reranker/restart",
                base
            ))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 501);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("not_implemented_supervisor_restart"),
        );
        // The remedy must name the LIVE command (and never the retired one).
        let message = body
            .get("error")
            .and_then(|e| e.get("message"))
            .and_then(|v| v.as_str())
            .unwrap_or_default();
        assert!(
            message.contains("restart_module_container"),
            "the 501 remedy must name the live restart command: {message}",
        );
        assert!(
            !message.contains("restart_rl_container"),
            "the 501 remedy names the RETIRED command: {message}",
        );
    }

    // ─── v0.2.95: the gateway row follows the resolver, not a literal ────

    /// The ACT: a port file naming another port moves the skeleton's row.
    ///
    /// Before this, both the `port` and the health URL were the literal
    /// `11436`, so `/services/status` described a gateway that was not there
    /// on exactly the machines where it mattered — the ones whose documented
    /// port was already taken by something else, which is why the gateway had
    /// fallen back in the first place.
    #[test]
    fn the_gateway_row_follows_the_resolved_port() {
        let guard = VctStateDirGuard::new();
        std::fs::write(
            guard
                .vct_root()
                .join(vct_launcher_core::services::model_gateway_port::PORT_BASENAME),
            "11467\n",
        )
        .expect("write port file");

        let db = Db::open_in_memory().unwrap();
        let row = canonical_service_skeletons(&db)
            .into_iter()
            .find(|s| s.name == "model_gateway")
            .expect("the gateway row exists");
        assert_eq!(row.port, 11467);
        assert_eq!(row.url, "http://127.0.0.1:11467/health");
    }

    /// The LEAVE-ALONE: with no evidence anywhere, the gateway row is the
    /// documented default, and a core service with no `service_endpoints`
    /// row is reported on its compiled default and flagged missing.
    #[test]
    fn with_no_port_evidence_the_rows_are_the_documented_defaults() {
        let _guard = VctStateDirGuard::new();
        // About the compiled default itself: nothing is requested.
        let _allow =
            vct_launcher_core::services::service_endpoints::allow_compiled_default_on_this_thread();
        let db = Db::open_in_memory().unwrap();
        let rows = canonical_service_skeletons(&db);
        assert!(endpoints_missing(&rows));
        let by_name = |n: &str| {
            rows.iter()
                .find(|s| s.name == n)
                .unwrap_or_else(|| panic!("{} row", n))
        };
        assert_eq!(
            by_name("model_gateway").port,
            vct_launcher_core::services::model_gateway_port::DEFAULT_GATEWAY_PORT,
        );
        assert_eq!(by_name("weaviate").port, 8081);
        assert_eq!(by_name("local_models").port, 11435);
        assert_eq!(by_name("code_embed").port, 11440);
        assert!(
            by_name("model_gateway")
                .url
                .starts_with("http://127.0.0.1:"),
            "the gateway is loopback-bound; localhost can resolve routably"
        );
    }

    /// Pin the wire-contract symmetry: the hub-side
    /// `ServicesRuntimeSnapshot` round-trips through serde with the
    /// expected JSON field names. If a future edit renames a field
    /// (or changes serde-rename), this test fails before the route
    /// test does — giving a clearer error than a 500 deeper in the
    /// stack.
    #[test]
    fn services_runtime_snapshot_serializes_with_expected_field_names() {
        let db = Db::open_in_memory().unwrap();
        let snapshot = ServicesRuntimeSnapshot {
            services: canonical_service_skeletons(&db),
            runtime: None,
            needs_podman_machine_start: false,
            endpoints_missing: false,
            degraded: true,
        };
        let json = serde_json::to_value(&snapshot).expect("serialize");
        let obj = json.as_object().expect("snapshot is an object");
        for key in [
            "services",
            "runtime",
            "needs_podman_machine_start",
            "endpoints_missing",
            "degraded",
        ] {
            assert!(obj.contains_key(key), "missing key {} in {:?}", key, obj);
        }

        let services = obj.get("services").and_then(|v| v.as_array()).unwrap();
        let s0 = services[0].as_object().unwrap();
        for key in [
            "name",
            "running",
            "port",
            "url",
            "externally_managed",
            "mode",
            "endpoint",
            "container_name",
            "zombie",
        ] {
            assert!(
                s0.contains_key(key),
                "missing service key {} in {:?}",
                key,
                s0
            );
        }
    }

    // ─── v0.2.49 Phase 3: module_start production-wired tests ──────────
    //
    // These tests pin the new module_start contract (200 + container_name
    // OR a structured error envelope). They use VCT_STATE_DIR overrides
    // + an in-memory launcher DB to make the on-disk catalog lookup
    // hermetic across test runs.
    //
    // Note: a true HAPPY-PATH test that asserts 200 isn't possible in a
    // unit test (would need a real container runtime + a real image
    // cache). The closest hermetic assertion: a manifest with a
    // non-container runtime type returns the 400 not_container_module
    // gate response, which proves the manifest WAS loaded (resolver
    // works) AND the gate path WAS reached.

    use std::path::PathBuf;

    /// Per-test guard: sets `VCT_STATE_DIR` to a fresh tempdir for the
    /// duration of the test. Drops the tempdir on guard drop so the
    /// next test starts fresh.
    struct VctStateDirGuard {
        _state: vct_launcher_core::test_env::StateDirGuard,
    }

    impl VctStateDirGuard {
        fn new() -> Self {
            // Serialize tests that mutate VCT_STATE_DIR (process-wide
            // env var) via a global mutex. Same pattern paths::tests
            // uses upstream.
            use std::sync::{Mutex, OnceLock};
            static LOCK: OnceLock<Mutex<()>> = OnceLock::new();
            let _g = LOCK
                .get_or_init(|| Mutex::new(()))
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            // v0.2.92: same fix as `module_supervisor`'s copy of this guard —
            // the shared guard HOLDS `GLOBAL_ENV_MUTEX` for its whole life
            // (the old code dropped the lock immediately after `set_var`) and
            // RESTORES the prior value rather than unsetting.
            Self {
                _state: vct_launcher_core::test_env::state_dir_guard(),
            }
        }

        fn vct_root(&self) -> PathBuf {
            self._state.path().to_path_buf()
        }
    }

    /// Write a vct-module.json with the given runtime type to
    /// `<vct_root>/bundled_manifests/<module_id>.json`. Returns the
    /// path written.
    fn write_test_manifest(
        vct_root: &std::path::Path,
        module_id: &str,
        runtime_type: &str,
    ) -> PathBuf {
        let dir = vct_root.join("bundled_manifests");
        std::fs::create_dir_all(&dir).expect("mkdir bundled_manifests");
        let path = dir.join(format!("{}.json", module_id));
        // Use the smallest valid manifest shape that ModuleManifest::
        // from_json accepts. Mirrors the test fixtures in
        // modules_api.rs.
        let install_dir = format!("/tmp/{}", module_id);
        let image = format!("ghcr.io/test/{}", module_id);
        let json = serde_json::json!({
            "manifest_version": 1,
            "id": module_id,
            "name": module_id,
            "version": "0.0.1",
            "description": "test",
            "category": "paid-independent",
            "compatibility": { "hosts": [] },
            "license": { "required": false },
            "requirements": {},
            "install": {
                "method": "container_pull",
                "install_dir": install_dir,
                "post_install": [],
                "container": {
                    "image": image,
                    "tag_from_version": true,
                    "pull_token_endpoint": "https://example.invalid/x",
                    "pull_token_method": "POST",
                    "rotate_weights": false
                }
            },
            "secrets": [],
            "settings": [],
            "runtime": {
                "type": runtime_type,
                "command": "echo",
                "args": [],
                "env_fixed": {},
                "env_derived": {},
                "env_from_secrets": [],
                "env_from_settings": [],
                "ports": [],
                "volumes": [],
                "auto_restart": false,
                "gpu_optional": true
            },
            "provides": [],
            "consumes": []
        });
        std::fs::write(&path, serde_json::to_string(&json).unwrap()).expect("write manifest");
        path
    }

    /// v0.2.49 Phase 3: module_start with an unknown project returns 404
    /// `project_not_found`. Mirrors the existing
    /// `module_start_unknown_project_returns_404` but pins the
    /// invariant from a different angle (no manifest written, no
    /// project written → resolver short-circuits at project lookup).
    #[tokio::test]
    async fn v0249_module_start_no_project_returns_project_not_found() {
        let _g = VctStateDirGuard::new();
        let (base, _h) = spawn_lifecycle_api_hub().await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/projects/no-such/modules/no-such/start", base))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 404);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("project_not_found"),
        );
    }

    /// v0.2.49 Phase 3: module_start with a real project but no
    /// manifest on disk returns 404 `manifest_not_found`.
    #[tokio::test]
    async fn v0249_module_start_no_manifest_returns_manifest_not_found() {
        let _g = VctStateDirGuard::new();
        let (base, h) = spawn_lifecycle_api_hub().await;
        // Insert a project so we get past the project_not_found gate.
        use vct_launcher_core::db::models::ProjectHost;
        h.0.insert_project("proj-1", "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .expect("insert project");

        let client = reqwest::Client::new();
        let resp = client
            .post(format!(
                "{}/projects/proj-1/modules/no-such-module/start",
                base
            ))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 404);
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("manifest_not_found"),
        );
    }

    /// v0.2.49 Phase 3: module_start with a real project + a real
    /// on-disk manifest whose runtime type is NOT container/service
    /// returns 400 `not_container_module`. Proves: the catalog
    /// resolver IS firing (it loaded the manifest) AND the gate path
    /// IS reached (the supervisor would otherwise return 500 on the
    /// non-container runtime check inside `start_container_for_module`).
    #[tokio::test]
    async fn v0249_module_start_non_container_runtime_returns_400() {
        let g = VctStateDirGuard::new();
        write_test_manifest(&g.vct_root(), "test-cli-module", "cli");

        let (base, h) = spawn_lifecycle_api_hub().await;
        use vct_launcher_core::db::models::ProjectHost;
        h.0.insert_project("proj-1", "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .expect("insert project");

        let client = reqwest::Client::new();
        let resp = client
            .post(format!(
                "{}/projects/proj-1/modules/test-cli-module/start",
                base
            ))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 400, "non-container runtime → 400");
        let body: serde_json::Value = resp.json().await.expect("json");
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("not_container_module"),
            "expected not_container_module, got: {:?}",
            body
        );
    }

    /// v0.2.49 Phase 3: module_start with a real project + a real
    /// on-disk manifest with a container runtime reaches the
    /// supervisor's `start_container_for_module`. Since no real podman
    /// runtime + image is available in tests, the call fails — but
    /// crucially it fails WITH a 500 `container_start_failed` envelope
    /// (NOT a 404 or 400). This pins that:
    ///   (a) the project lookup succeeded;
    ///   (b) the manifest lookup succeeded;
    ///   (c) the runtime-type gate passed;
    ///   (d) the supervisor was invoked.
    /// Mirrors the launcher-side test posture (assert on observable
    /// 500 + structured error code without requiring a real container
    /// runtime to be present).
    #[tokio::test]
    async fn v0249_module_start_container_module_reaches_supervisor() {
        let g = VctStateDirGuard::new();
        write_test_manifest(&g.vct_root(), "test-container-module", "container");

        let (base, h) = spawn_lifecycle_api_hub().await;
        use vct_launcher_core::db::models::ProjectHost;
        h.0.insert_project("proj-1", "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .expect("insert project");

        let client = reqwest::Client::new();
        let resp = client
            .post(format!(
                "{}/projects/proj-1/modules/test-container-module/start",
                base
            ))
            .send()
            .await
            .expect("hub reachable");
        // On a host with podman + the test image cached, this would
        // return 200. On every CI runner we've seen, the test image
        // doesn't exist → supervisor fails → 500. We accept either —
        // the failure mode we're guarding against is 404 / 400, which
        // would mean the resolver/gate logic broke.
        let status = resp.status();
        assert!(
            status == 200 || status == 500,
            "expected 200 (real podman) or 500 (no podman), got {}",
            status
        );
        if status == 500 {
            let body: serde_json::Value = resp.json().await.expect("json");
            assert_eq!(
                body.get("error")
                    .and_then(|e| e.get("code"))
                    .and_then(|v| v.as_str()),
                Some("container_start_failed"),
                "expected container_start_failed, got: {:?}",
                body
            );
        }
    }

    #[tokio::test]
    async fn a_start_that_outlasts_its_caller_goes_on() {
        use std::sync::atomic::{AtomicBool, Ordering};
        let done = std::sync::Arc::new(AtomicBool::new(false));
        let seen = done.clone();
        let (release, wait) = tokio::sync::oneshot::channel::<()>();
        let slow = async move {
            let _ = wait.await;
            seen.store(true, Ordering::SeqCst);
            Ok(())
        };
        let short = std::time::Duration::from_millis(20);
        assert!(super::finish_or_keep_going(short, slow).await.is_none());
        assert!(!done.load(Ordering::SeqCst));
        release.send(()).unwrap();
        for _ in 0..200 {
            if done.load(Ordering::SeqCst) {
                return;
            }
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
        panic!("the start did not go on after its caller got its answer");
    }

    #[tokio::test]
    async fn a_start_that_ends_in_time_answers_itself() {
        let within = std::time::Duration::from_secs(30);
        assert_eq!(
            super::finish_or_keep_going(within, async { Ok(7) }).await,
            Some(Ok(7))
        );
        let failed: Result<(), String> = Err("no engine".into());
        assert_eq!(
            super::finish_or_keep_going(within, async { failed }).await,
            Some(Err("no engine".into()))
        );
    }
}
