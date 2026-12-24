//! Per-project paid-module container supervisor.
//!
//! Phase 1E (Step 24 commit b, 2026-05-20): the supervisor logic that
//! used to live in `launcher/src-tauri/src/commands/module_service.rs` has
//! relocated here. The launcher's Tauri commands now proxy to the hub's
//! `/projects/{project_id}/modules/{module_id}/...` lifecycle endpoints
//! instead of probing podman/docker directly.
//!
//! Why the relocation: the hub is the per-user, always-on supervisor
//! process; the launcher is a sometimes-running GUI. When the launcher
//! quits, the hub keeps the per-project containers healthy via its own
//! resume-and-poll loops. Before this step the launcher itself ran the
//! resume sweep on Tauri startup, which meant a launcher crash or a
//! user-initiated quit could orphan a stopped container until the next
//! launcher restart. With supervision in the hub, container lifecycle
//! decouples from GUI lifecycle.
//!
//! What lives here (ported verbatim from module_service.rs):
//!   * Pure helpers: `resolve_container_name`, `resolve_image_ref`,
//!     `build_podman_run_args`, `parse_inspect_running_state`,
//!     `sanitize_path_component`, `container_weights_path`.
//!   * Container lifecycle: `start_container_for_module`,
//!     `start_container_after_install`, `stop_container_for_project`,
//!     `is_container_running`, `ensure_project_rl_port`.
//!   * Startup hook: `resume_containers_on_startup` — sweeps every
//!     install row with a non-null `container_name` and restarts any
//!     whose `is_container_running` probe returns false.
//!
//! What does NOT live here (intentionally still launcher-side):
//!   * The daily weights-update poller — it needs `tauri::AppHandle`
//!     to emit `module://weights-update-available` events to the GUI.
//!     Phase 3+ moves it here once a Tauri-free signalling channel
//!     lands (hub.db pending-events table + launcher poll).
//!   * The fine-tune background task — same `AppHandle::emit` reason.
//!
//! B2 / single-writer principle (v0.2.21 Step 3 decision):
//! `projects.rl_port` and `module_installs.container_name` are
//! HUB-WRITABLE / launcher-readable columns. This module is the ONLY
//! writer of both. The launcher's `commands/module_service.rs` calls these
//! helpers via HTTP proxy (see `lifecycle_api.rs::module_*` handlers).

use std::future::Future;
use std::path::Path;
use std::pin::Pin;
use std::process::Stdio;
use std::time::Duration;

use tokio::process::Command;

use vct_launcher_core::db::models::ProjectRow;
use vct_launcher_core::db::Db;
use vct_launcher_core::manifest::{InstallMethod, ModuleManifest, PlaceholderCtx};
use vct_launcher_core::process::CommandExt as _;
use vct_launcher_core::services::gpu_mode::GpuMode;

// v0.2.47: shared per-paid-module container helpers. Re-exported here as
// `pub use` so the test module + downstream callers keep their
// unqualified imports. Source of truth lives in
// `vct-launcher-core::services::container_runtime`. The previous local
// copies (which had drifted out of sync with the launcher copies —
// missing variant-tag resolution, missing `--authfile` on `podman run`)
// are gone. See
// `knowledge/concepts/supervisor-image-resolution-variant-gap-2026-06-04.md`.
pub use vct_launcher_core::services::container_runtime::{
    build_podman_run_args, container_weights_path, ensure_volume_host_dirs, resolve_container_name,
    resolve_image_ref, resolve_variant_tag, sanitize_path_component,
};

#[allow(unused_imports)]
pub use vct_launcher_core::services::container_runtime::{
    build_port_arg, build_volume_arg, resolve_value, rl_placeholders, DEDUP_SENTINEL,
    DEFAULT_OLLAMA_PORT,
};

// ─── Constants ──────────────────────────────────────────────────────────

/// Fixed RL port for the orchestrator-root project.
pub const ORCHESTRATOR_ROOT_RL_PORT: u16 = 11442;

/// Allocation window for non-orchestrator-root projects.
pub const RL_PORT_RANGE_LO: u16 = 11500;
pub const RL_PORT_RANGE_HI: u16 = 11900;

// ─── Pure helpers (re-exported from core) ──────────────────────────────
//
// v0.2.47: `resolve_container_name`, `resolve_image_ref`,
// `build_podman_run_args`, `rl_placeholders`, `resolve_value`,
// `build_port_arg`, `build_volume_arg`, `sanitize_path_component`,
// `container_weights_path` are no longer authored here. They live in
// `vct-launcher-core::services::container_runtime` and are re-exported
// at the top of this file. Both the hub and the launcher consume the
// SAME implementation — closing the drift gap that produced the
// supervisor-image-resolution-variant bug.

/// Detect which container runtime to use. v0.2.54 (C-RT-1/C-RT-2) →
/// v0.2.97 R12: thin wrapper over
/// `vct-launcher-core::services::container_runtime::detect_container_runtime`,
/// which ASKS the ONE Python verdict (`runtime_verdict::decide`) — the
/// pin (`VCT_CONTAINER_RUNTIME`, else the install's
/// `state/install/runtime.txt`) and the podman-first daemon-aware choice
/// live in `vco_lib.runtime_reconcile`, not in Rust (the pre-v0.2.54
/// local copy probed `--version` only and could pick a dead podman over
/// a live docker). R7b F5: this passed `install_root = None`, so the hub
/// supervisor ignored runtime.txt and could restart a module container
/// under podman that the launcher had installed under the recorded docker;
/// it now reads the clone root through the core resolver
/// (`orchestrator_manifest::orchestrator_install_root`).
async fn detect_container_runtime() -> Result<String, String> {
    let install_root = vct_launcher_core::orchestrator_manifest::orchestrator_install_root();
    vct_launcher_core::services::container_runtime::detect_container_runtime(
        install_root.as_deref(),
    )
    .await
}

// v0.2.47: `sanitize_path_component` + `container_weights_path` moved
// to `vct-launcher-core::services::container_runtime` and re-exported
// at the top of this file.

// ─── Container lifecycle (Phase 1E) ─────────────────────────────────────

/// Start (or restart) the container associated with `manifest` for the
/// given project. Idempotent: existing same-named container is `podman
/// rm -f`-ed first. Returns resolved container name on success.
///
/// v0.2.47: variant-aware. Reads the persisted launcher hardware
/// snapshot (same row, same JSON shape the launcher writes) for the
/// host's `GpuMode` and pipes it through `resolve_image_ref` so a
/// manifest with `gpu_image_variants` produces e.g. `:0.2.8-cuda`
/// instead of bare `:0.2.8`. Pre-v0.2.47 the supervisor substituted
/// the bare manifest version, so the supervisor's `podman run`
/// triggered an anonymous re-pull that 401'd against private GHCR for
/// the never-published bare tag. See
/// `knowledge/concepts/supervisor-image-resolution-variant-gap-2026-06-04.md`.
///
/// v0.2.97 (lane V): `db` supplies the module's `runtime.env_from_settings`
/// values for this project (`module_settings_env::resolve_env_from_settings`)
/// — resolved when the run argv is built, so the container starts with them.
pub async fn start_container_for_module(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    db: &Db,
) -> Result<String, String> {
    let gpu_mode = read_persisted_gpu_mode_for_supervisor();
    start_container_for_module_with_gpu_mode(manifest, ctx, project, rl_port, gpu_mode, db).await
}

/// The pure, runtime-free part of a supervisor start (no container is
/// touched): the run argv ([`vct_launcher_core::services::container_runtime::spawn_args_for_project`])
/// and the name-clear claim — whether this DB records the module install,
/// with the mounts its manifest records (R18F-06,
/// [`vct_launcher_core::services::container_runtime::module_claim_for_start`]).
#[allow(clippy::too_many_arguments)]
pub(crate) fn prepare_start_args(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    container_name: &str,
    image: &str,
    podman: &str,
    gpu_mode: Option<GpuMode>,
    db: &Db,
) -> Result<
    (
        vct_launcher_core::services::container_runtime::SpawnArgs,
        vct_launcher_core::services::container_runtime::ModuleClaim,
    ),
    String,
> {
    let spawn = vct_launcher_core::services::container_runtime::spawn_args_for_project(
        manifest,
        ctx,
        project,
        rl_port,
        container_name,
        image,
        podman,
        gpu_mode,
        db,
    )?;
    let claimed = vct_launcher_core::services::container_runtime::module_claim_for_start(
        db, manifest, ctx, project, rl_port,
    );
    Ok((spawn, claimed))
}

/// v0.2.47: explicit-GpuMode form of `start_container_for_module`.
/// Used by the resume sweep when the manifest resolver injected at hub
/// startup already knows the host's GpuMode. Mirrors the launcher's
/// `start_container_for_module_with_gpu_mode` so the two paths produce
/// byte-identical image refs for the same `(manifest, gpu_mode)` pair.
pub async fn start_container_for_module_with_gpu_mode(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    gpu_mode: Option<GpuMode>,
    // v0.2.97 (lane V): source of the module's `runtime.env_from_settings`
    // and `runtime.env_from_secrets` values
    // (`container_runtime::spawn_args_for_project`).
    db: &Db,
) -> Result<String, String> {
    let runtime = &manifest.runtime;
    if !matches!(runtime.r#type.as_str(), "container" | "service") {
        return Err(format!(
            "start_container_for_module called for non-container runtime '{}'",
            runtime.r#type
        ));
    }

    let name_template = runtime.resolve_container_name_template(&manifest.id);
    let container_name = resolve_container_name(&name_template, &project.slug)?;
    let image_template = runtime.resolve_image_ref(
        manifest.install.container.as_ref().ok_or_else(|| {
            "install.container block missing — required for container/service modules".to_string()
        })?,
        &manifest.version,
    );
    // v0.2.47: variant-aware image ref. Closes the supervisor-image-
    // resolution-variant gap (see node above).
    let image = resolve_image_ref(&image_template, manifest, gpu_mode)?;

    let podman = detect_container_runtime().await?;

    // v0.2.106: a container_build module's image is local-only — rebuild it
    // through the shared ensure step when it is missing or was never built
    // for this start's GPU variant (same build the installer runs, one
    // implementation in `vct-launcher-core::services::container_build`;
    // the global start applies the identical guard).
    if manifest.install.method == InstallMethod::ContainerBuild {
        match vct_launcher_core::services::container_build::ensure_bundled_image(
            manifest, gpu_mode, &podman,
        )
        .await
        {
            Ok((_, vct_launcher_core::services::container_build::EnsureImageOutcome::Rebuilt)) => {
                tracing::info!(
                    project_id = %project.id,
                    module_id = %manifest.id,
                    image = %image,
                    "[module_supervisor] bundled image was missing or built for another GPU; \
                     rebuilt from the checkout before start"
                );
                let _ = db.audit(
                    "module_image_rebuilt",
                    Some(&project.id),
                    Some(&manifest.id),
                    &serde_json::json!({
                        "image": image,
                        "scope": "per_project",
                        "reason": "missing or variant-mismatched at start",
                    }),
                );
            }
            Ok(_) => {}
            Err(e) => {
                tracing::error!(
                    project_id = %project.id,
                    module_id = %manifest.id,
                    error = %e,
                    "[module_supervisor] bundled image not ready for start"
                );
                return Err(format!("module {}: {}", manifest.id, e));
            }
        }
    }

    // v0.2.97 (lane V): the run argv with the module's listed settings
    // (`-e KEY=VALUE`) and listed secrets (a bare `-e KEY`; the values only
    // in this spawn's env, below). Built before the pre-pull and the name clear
    // so a refused start — a required secret that did not resolve — leaves
    // the running container alone. The name-clear claim is read here too
    // ([`prepare_start_args`]).
    let (spawn, claimed) = prepare_start_args(
        manifest,
        ctx,
        project,
        rl_port,
        &container_name,
        &image,
        &podman,
        gpu_mode,
        db,
    )?;

    // v0.2.49 Phase 3: pre-pull the variant-correct image with the
    // shared `vct_launcher_core::services::container_runtime::
    // pre_pull_with_auth_for_start` helper — same byte-for-byte flow
    // the launcher-side `start_container_for_module_with_gpu_mode`
    // runs. Closes Bug 2 from
    // `knowledge/concepts/supervisor-image-resolution-variant-gap-2026-06-04.md`:
    // the supervisor no longer falls through to anonymous `podman pull`
    // on cache-miss for private GHCR packages. Soft-fail: if pre-pull
    // returns an error, log and let `podman run` make the final call —
    // the cache may have the image already, in which case `run`
    // succeeds without needing the registry.
    //
    // v0.2.54 (C-RT-6): gated on `method == ContainerPull` ALONE. The
    // previous `gpu_mode.is_some() &&` conjunct meant a missing /
    // unreadable hardware snapshot (gpu_mode soft-fails to None —
    // hub-first boots, DB resets, legacy single-tag modules) skipped
    // the authed pre-pull, so cache-evicted private images re-pulled
    // anonymously and 401'd — the v0.2.46 GHCR-401 bug shape v0.2.47
    // fixed for the variant path only. `pre_pull_with_auth_for_start`
    // no-ops safely when no token resolves.
    if manifest.install.method == InstallMethod::ContainerPull {
        if let Err(e) =
            vct_launcher_core::services::container_runtime::pre_pull_with_auth_for_start(
                manifest, &podman, &image,
            )
            .await
        {
            tracing::warn!(
                error = %e,
                "[module_supervisor] pre-pull for start failed (continuing — cache may suffice)"
            );
        }
    }

    // v0.2.100 (W4R-01): replace a same-named container only when its
    // launcher label says it is this install's, or it is unlabelled and this
    // DB records the module install (the ≤0.2.99 upgrade path); another
    // install's container refuses the start. One rule, shared with the
    // launcher's `module_service` start. `claimed` (from
    // [`prepare_start_args`]) carries the install's recorded mounts (R18F-06).
    vct_launcher_core::services::container_runtime::clear_module_name_for_start(
        &podman,
        &container_name,
        &claimed,
    )
    .await?;

    ensure_volume_host_dirs(manifest, ctx, rl_port, &project.slug).await;

    // v0.2.54 (P0-4): `spawn` (built above) threads the detected engine +
    // gpu_mode so variant-declaring manifests get the right GPU flags.
    // The shared builder (R12-bis P2-1 + wiring-test seam): argv +
    // scrubbed env + piped stdio + kill_on_drop, identical to the
    // launcher's run site.
    let mut cmd = container_run_command(&podman, &spawn);

    let output = tokio::time::timeout(Duration::from_secs(60), cmd.output())
        .await
        .map_err(|_| format!("{} run timed out after 60s for {}", podman, container_name))?
        .map_err(|e| format!("spawn {} run: {}", podman, e))?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        return Err(format!(
            "{} run failed (exit {}) for {}: {}",
            podman,
            output.status.code().unwrap_or(-1),
            container_name,
            stderr.chars().take(500).collect::<String>()
        ));
    }

    Ok(container_name)
}

/// v0.2.47: read the persisted hardware snapshot from `app_state` and
/// return its `gpu_mode_decided`. Identical SQL row + JSON shape to the
/// launcher's `read_persisted_hardware_snapshot` — the launcher is the
/// canonical writer, the hub is a read-only consumer here.
///
/// Soft-fail to `None` on every error path (DB unavailable, row missing,
/// JSON malformed). The caller treats `None` as "skip variant
/// resolution" — backwards-compatible with pre-v0.2.47 behaviour.
fn read_persisted_gpu_mode_for_supervisor() -> Option<GpuMode> {
    use rusqlite::params;

    // The hub keeps its own DB connection; we open a short-lived one
    // here against the same launcher.db file rather than threading a
    // connection through every resume-sweep callsite. The query is
    // cheap (single key lookup).
    let db_path = vct_launcher_core::db::db_path();
    let conn = rusqlite::Connection::open(db_path).ok()?;
    let raw: Option<String> = conn
        .query_row(
            "SELECT value FROM app_state WHERE key = ?1",
            params!["launcher.hardware_snapshot"],
            |row| row.get(0),
        )
        .ok();
    let raw = raw?;
    // Parse just enough of the JSON to extract `gpu_mode_decided`.
    let v: serde_json::Value = serde_json::from_str(&raw).ok()?;
    let mode_str = v.get("gpu_mode_decided").and_then(|x| x.as_str())?;
    serde_json::from_value::<GpuMode>(serde_json::Value::String(mode_str.to_string())).ok()
}

/// Allocate rl_port (if needed), start container, persist container name.
/// B2 single-writer: this is the canonical writer for both
/// `projects.rl_port` and `module_installs.container_name`.
pub async fn start_container_after_install(
    manifest: &ModuleManifest,
    project: &ProjectRow,
    db: &Db,
) -> Result<String, String> {
    let rl_port = ensure_project_rl_port(db, project)?;
    let ctx = PlaceholderCtx::new(&manifest.id);
    let container_name = start_container_for_module(manifest, &ctx, project, rl_port, db).await?;
    db.set_module_container_name(&project.id, &manifest.id, &container_name)?;
    Ok(container_name)
}

/// Ensure `projects.rl_port` is populated for the project.
pub fn ensure_project_rl_port(db: &Db, project: &ProjectRow) -> Result<u16, String> {
    if let Some(port) = db.get_project_rl_port(&project.id)? {
        return Ok(port);
    }

    use vct_launcher_core::db::models::ProjectHost;
    let port = match project.host {
        ProjectHost::OrchestratorRoot => ORCHESTRATOR_ROOT_RL_PORT,
        _ => allocate_random_rl_port(),
    };
    db.set_project_rl_port(&project.id, port)?;
    Ok(port)
}

/// Random port in `RL_PORT_RANGE_LO..=RL_PORT_RANGE_HI`.
fn allocate_random_rl_port() -> u16 {
    use rand::rngs::StdRng;
    use rand::{Rng, SeedableRng};
    let mut rng = StdRng::from_os_rng();
    rng.random_range(RL_PORT_RANGE_LO..=RL_PORT_RANGE_HI)
}

/// Stop + remove a container by name.
pub async fn stop_container_for_project(container_name: &str) -> Result<(), String> {
    let podman = detect_container_runtime().await?;

    let _ = Command::new(&podman)
        .silent()
        .args(["stop", "-t", "10", container_name])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .await;

    let _ = Command::new(&podman)
        .silent()
        .args(["rm", container_name])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .await;

    Ok(())
}

/// Is a container with this name currently running?
pub async fn is_container_running(container_name: &str) -> Result<bool, String> {
    let podman = detect_container_runtime().await?;
    let output = Command::new(&podman)
        .silent()
        .args(["inspect", "--format", "{{.State.Status}}", container_name])
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .await
        .map_err(|e| format!("spawn {} inspect: {}", podman, e))?;

    if !output.status.success() {
        return Ok(false);
    }

    let stdout = String::from_utf8_lossy(&output.stdout);
    Ok(parse_inspect_running_state(&stdout))
}

/// Pure helper: parse the inspect output into is-running bool.
pub fn parse_inspect_running_state(stdout: &str) -> bool {
    stdout.trim() == "running"
}

// ─── Startup hook ───────────────────────────────────────────────────────

/// Manifest-resolver callback. Lets `resume_containers_on_startup` look
/// up a `ModuleManifest` by id without depending on the launcher's
/// catalog scanner (which uses `std::env::var("VCT_INSTALL_ROOT")` +
/// launcher-side paths). The hub injects a closure that reads its own
/// catalog cache.
pub type ManifestResolver = Box<dyn Fn(&str) -> Option<ModuleManifest> + Send + Sync>;

/// v0.2.49 Phase 3 production resolver. Walks the on-disk catalog the
/// hub already maintains (`<vct_root_dir>/modules/<id>/vct-module.json`
/// AND `<vct_root_dir>/bundled_manifests/*.json`) and returns the first
/// manifest whose `id` matches the requested module_id.
///
/// Soft-fail: a missing / unparseable manifest returns `None`, matching
/// the `ManifestResolver` contract used by `resume_containers_on_startup`.
/// The caller logs the miss and skips the row.
///
/// Why a hub-local resolver (and not delegating to `commands::modules.rs`):
/// the launcher's catalog scanner depends on Tauri State + the
/// launcher's own paths module, neither reachable from this crate.
/// Re-using `modules_api::scan_manifests` keeps the lookup logic
/// in one place AND keeps the cross-crate boundary clean.
pub fn lookup_manifest_by_id(module_id: &str) -> Option<ModuleManifest> {
    super::modules_api::scan_manifests()
        .into_iter()
        .find(|(_, m)| m.id == module_id)
        .map(|(_, m)| m)
}

/// v0.2.49 Phase 3: production `ManifestResolver` boxed for injection
/// into [`resume_containers_on_startup`]. Wraps [`lookup_manifest_by_id`].
/// Production callers (`server.rs::start_hub_server`) inject this;
/// tests pass a custom closure that returns from an in-memory map.
pub fn real_manifest_resolver() -> ManifestResolver {
    Box::new(|id: &str| lookup_manifest_by_id(id))
}

/// Injection point for the NULL-container-name branch's container-start
/// step. Production callers pass [`real_start_after_install`] (which
/// wraps [`start_container_after_install`] and therefore shells out to
/// `podman` / `docker`). Test callers pass a stub that always returns
/// `Err(...)` so the test does not depend on the host having a real
/// container runtime + image cached.
///
/// Why this is injectable (v0.2.46): without it, the
/// `resume_null_container_service_routes_through_start_after_install`
/// test pins `last_error.is_some()` against a real podman invocation —
/// which is environment-dependent (podman+image → succeeds; no podman →
/// fails as the test expects; docker-only → unknown). Injecting the
/// starter makes the test hermetic across all three states.
pub type StartAfterInstall = Box<
    dyn for<'a> Fn(
            &'a ModuleManifest,
            &'a ProjectRow,
            &'a Db,
        ) -> Pin<Box<dyn Future<Output = Result<String, String>> + Send + 'a>>
        + Send
        + Sync,
>;

/// Production `StartAfterInstall` — forwards to the real
/// [`start_container_after_install`].
pub fn real_start_after_install() -> StartAfterInstall {
    Box::new(|manifest, project, db| {
        Box::pin(async move { start_container_after_install(manifest, project, db).await })
    })
}

/// The GLOBAL-row sibling of [`StartAfterInstall`]: `(manifest, module_id,
/// db)` → the started container's name. Injected for the same reason —
/// before it existed, a hub test that resumed a global row really ran
/// `podman run` under the PRODUCTION global name (`vct-rl-reranker`,
/// restart=unless-stopped, the user's real RL data dir mounted), replacing
/// the user's own container on every Rust test run (2026-10-14).
pub type StartGlobal = Box<
    dyn for<'a> Fn(
            &'a ModuleManifest,
            &'a str,
            &'a Db,
        ) -> Pin<Box<dyn Future<Output = Result<String, String>> + Send + 'a>>
        + Send
        + Sync,
>;

/// The production [`StartGlobal`]: [`start_global_container_supervisor`].
pub fn real_start_global() -> StartGlobal {
    Box::new(|manifest, module_id, db| {
        Box::pin(async move { start_global_container_supervisor(manifest, module_id, db).await })
    })
}

/// Iterate every `status='installed'` install row and ensure its
/// container is running. Soft-fail per row. Called from
/// `server.rs::start_hub_server` at hub boot.
///
/// v0.2.40 (NEW-3.E): two-bug fix over the pre-v0.2.40 implementation.
///
///   1. **Iterates ALL `status='installed'` rows**, not only rows with
///      a non-NULL `container_name`. Prior to NEW-3.B (v0.2.39),
///      install-time auto-start could hard-fail for any module that
///      didn't explicitly declare `runtime.container_name_template` +
///      `runtime.image_ref` (e.g. RL Reranker v0.2.7). Those installs
///      left rows with `container_name=NULL`. The pre-v0.2.40 resume
///      loop iterated only non-NULL rows → those modules NEVER got a
///      second chance to start, even after v0.2.39 added the
///      defaulting helpers. NEW-3.E covers this by ALSO considering
///      NULL-container rows: routes them through
///      `start_container_after_install`, which invokes the NEW-3.B
///      synthesis path.
///
///   2. **Generalises beyond RL Reranker.** Prior code had a hardcoded
///      `if module_id != "vct-rl-reranker" { continue; }` gate
///      that blocked the restart path for any other future
///      container-distributed module. The gate is replaced with the
///      same manifest-driven gate that install-time auto-start uses
///      (`install.method == ContainerPull` AND `runtime.type ∈
///      {container, service}`). This is the canonical "long-running
///      daemon under hub supervision" signal — `cli` / `mcp_stdio` /
///      `mcp_http` types are deliberately excluded (on-demand
///      invocations, not persistent containers).
///
/// Per-row branches:
///
///   * `container_name = Some(name)` AND running → no-op.
///   * `container_name = Some(name)` AND not running → existing path:
///     `start_container_for_module` (the manifest already declares the
///     name; respect it).
///   * `container_name = None` → NEW-3.E path:
///     `start_container_after_install` (synthesises defaults via
///     NEW-3.B's `resolve_container_name_template` +
///     `resolve_image_ref` helpers AND persists the resolved name back
///     to the DB row).
///
/// Soft-fail discipline: any per-row error logs and the loop continues
/// to the next row — one broken module must not block the rest of the
/// resume sweep.
pub async fn resume_containers_on_startup(db: &Db, resolve_manifest: ManifestResolver) {
    // V52-D.2: reap pathological containers BEFORE the resume sweep.
    // Mirror of the launcher-side pre-pass in
    // `module_service::resume_containers_on_startup`. Removes
    // BrokenCmd / Orphan / StaleImage containers so the resume sweep
    // can recreate legitimate ones from DB rows in its own pass.
    // Soft-fail: errors don't block the sweep.
    reap_pathological_containers_for_resume(db, &resolve_manifest).await;

    resume_containers_on_startup_with_starter(
        db,
        resolve_manifest,
        real_start_after_install(),
        real_start_global(),
    )
    .await
}

/// V52-D.2 (hub-side mirror): build the (claimed_names,
/// expected_image_for, name_filter) inputs the core reaper needs and
/// invoke it. Soft-fail throughout.
async fn reap_pathological_containers_for_resume(db: &Db, resolve_manifest: &ManifestResolver) {
    let claimed = match db.list_module_installs_with_containers() {
        Ok(v) => v,
        Err(e) => {
            tracing::error!(
                error = %e,
                "[module_supervisor] V52-D.2 reaper: list_module_installs_with_containers failed"
            );
            return;
        }
    };
    let mut expected_map: std::collections::HashMap<String, String> =
        std::collections::HashMap::new();
    let gpu_mode = read_persisted_gpu_mode_for_supervisor();
    for (_pid, module_id, cname) in &claimed {
        let manifest = match resolve_manifest(module_id) {
            Some(m) => m,
            None => continue,
        };
        let container = match manifest.install.container.as_ref() {
            Some(c) => c,
            None => continue,
        };
        let image_template = manifest
            .runtime
            .resolve_image_ref(container, &manifest.version);
        if let Ok(image) = vct_launcher_core::services::container_runtime::resolve_image_ref(
            &image_template,
            &manifest,
            gpu_mode,
        ) {
            expected_map.insert(cname.clone(), image);
        }
    }

    let runtime = match detect_container_runtime().await {
        Ok(r) => r,
        Err(e) => {
            tracing::warn!(
                error = %e,
                "[module_supervisor] V52-D.2 reaper: detect_container_runtime failed"
            );
            return;
        }
    };

    // v0.2.100 (WP-06, L2-F17): the ONE reaper pass (core) — module-name
    // filter AND the DB verdict AND this install's launcher label.
    let report = vct_launcher_core::services::container_runtime::reap_module_containers(
        &runtime,
        &claimed,
        expected_map,
    )
    .await;
    if report.reaped > 0 || report.errors > 0 {
        tracing::info!(
            reaped = report.reaped,
            errors = report.errors,
            "[module_supervisor] V52-D.2 reaper: pass complete"
        );
    }
    vct_launcher_core::services::container_runtime::record_unlabelled_modules_off_runtime(
        report.unlabelled.clone(),
    )
    .await;
}

/// Test-friendly variant of [`resume_containers_on_startup`] that takes
/// an injected `StartAfterInstall` for the NULL-container-name branch.
/// Production code paths should call [`resume_containers_on_startup`]
/// (which wires the real [`start_container_after_install`]); only tests
/// pass a stub. See [`StartAfterInstall`] for rationale.
pub async fn resume_containers_on_startup_with_starter(
    db: &Db,
    resolve_manifest: ManifestResolver,
    start_after_install: StartAfterInstall,
    start_global: StartGlobal,
) {
    let rows = match db.list_module_installs_needing_start() {
        Ok(v) => v,
        Err(e) => {
            tracing::error!(
                error = %e,
                "[module_supervisor] resume_containers_on_startup list failed"
            );
            return;
        }
    };
    for (project_id_opt, module_id, container_name_opt) in rows {
        // Load the manifest first — both the runtime-type gate AND the
        // restart paths need it.
        let manifest = match resolve_manifest(&module_id) {
            Some(m) => m,
            None => {
                // Likely a module installed from a catalog that's no
                // longer on disk. Skip silently-but-noisily.
                tracing::warn!(
                    module_id,
                    "[module_supervisor] resume: manifest not in catalog, skipping"
                );
                continue;
            }
        };

        // Runtime-type gate (NEW-3 widening, v0.2.38).
        let is_container_distributed = manifest.install.method.runs_container_image()
            && matches!(manifest.runtime.r#type.as_str(), "container" | "service");
        if !is_container_distributed {
            continue;
        }

        // Short-circuit if container already running — but ONLY for
        // PER-PROJECT rows. (v0.2.61, Option H BLOCKER-1 fix.)
        //
        // GLOBAL rows (project_id IS NULL) must NOT short-circuit on a
        // running container: the module-identity token that the running
        // container holds was minted into the PREVIOUS hub process's
        // in-memory set (`module_identity`), which is empty after a hub
        // restart. If we skip the re-spawn here, that live container keeps
        // presenting a token the new hub no longer knows → every
        // `/rl/events` read 401s, permanently, until something recreates
        // the container. So for global rows we fall through to
        // `start_global_container_supervisor` even when running: it's
        // idempotent (`podman rm -f` + run) and re-mints + re-registers a
        // fresh token, restoring the hub↔container contract. (Per-project
        // module tokens live in the launcher.db `module_access_tokens`
        // table and survive a hub restart, so their containers are safe to
        // short-circuit.) The brief cost is one container recreate per hub
        // boot for the global singleton — acceptable, and the only way the
        // in-memory token set can be made to match a live container.
        if project_id_opt.is_some() {
            if let Some(ref container_name) = container_name_opt {
                let running = is_container_running(container_name).await.unwrap_or(false);
                if running {
                    continue;
                }
            }
        }

        // v0.2.49 Stream A: branch on project_id presence.
        //
        // * `project_id IS NULL` ⇒ GLOBAL row. The hub's supervisor
        //   currently delegates global container start to the launcher
        //   via the lifecycle proxy (see launcher/src/commands/
        //   module_service.rs::start_global_container_for_module).
        //   When the hub runs WITHOUT the launcher (detached service),
        //   the global row resume path falls through to a stub-log;
        //   `start_after_install` only handles per-project rows.
        //   Future iteration: extend `StartAfterInstall` with a global
        //   shape OR factor the global start helper into
        //   container_runtime.rs and call it here directly.
        //
        //   For v0.2.49 Stream A the hub's resume still issues the
        //   start for global rows via direct podman invocation through
        //   the shared `container_runtime` helpers — see the closure
        //   below. The launcher's resume sweep does the same for
        //   global rows; both code paths produce byte-identical
        //   container args via the shared helpers (DEDUP_SENTINEL
        //   asserts this).
        match project_id_opt {
            None => {
                // GLOBAL path — hub side.
                //
                // v0.2.61 (Option H B1): DEFER the recreate when a fine-tune
                // is in flight. The recreate (`podman rm -f` inside
                // `start_global_container_supervisor`) would HARD-KILL a
                // training job running in the live container. Martino's
                // directive: "don't assume a user action, allow the job to
                // finish, periodically poll, when we can safely restart do
                // so." So: if the container is running AND the launcher's
                // finetune sentinel exists, skip the recreate now and spawn a
                // background task that polls the sentinel and performs the
                // re-mint once the job finishes. The brief 401-on-/rl/events
                // cost (the live container's token isn't in this fresh hub's
                // map) is acceptable — finetune talks DIRECTLY to the
                // container, not through the hub, so the job keeps running.
                let running = match &container_name_opt {
                    Some(name) => is_container_running(name).await.unwrap_or(false),
                    None => false,
                };
                let sentinel = vct_launcher_core::paths::finetune_sentinel_path(&module_id);
                if running && sentinel.exists() {
                    tracing::info!(
                        module_id,
                        "[module_supervisor] resume: global module has a fine-tune in \
                         flight (sentinel present) + container running; deferring \
                         re-mint until the job finishes"
                    );
                    spawn_deferred_global_remint(manifest.clone(), module_id.clone());
                    continue;
                }

                if let Err(e) = start_global(&manifest, &module_id, db).await {
                    tracing::error!(
                        module_id,
                        error = %e,
                        "[module_supervisor] resume: start_global_container_supervisor failed"
                    );
                    let _ = db.set_global_module_last_error(&module_id, &e);
                } else {
                    // Persist the resolved container name back to the row
                    // so subsequent resumes short-circuit on the
                    // running-probe path.
                    let name_template = manifest
                        .runtime
                        .resolve_container_name_template(&manifest.id);
                    if let Ok(name) =
                        vct_launcher_core::services::container_runtime::resolve_global_container_name(
                            &name_template,
                            &module_id,
                        )
                    {
                        let _ = db.set_global_module_container_name(&module_id, &name);
                    }
                }
            }
            Some(project_id) => {
                // PER-PROJECT path.
                let project = match db.get_project(&project_id) {
                    Ok(Some(p)) => p,
                    Ok(None) => {
                        tracing::warn!(
                            project_id,
                            "[module_supervisor] resume: project not found, skipping"
                        );
                        continue;
                    }
                    Err(e) => {
                        tracing::error!(
                            project_id,
                            error = %e,
                            "[module_supervisor] resume: get_project failed"
                        );
                        continue;
                    }
                };

                match container_name_opt {
                    Some(prior_container_name) => {
                        let rl_port = match ensure_project_rl_port(db, &project) {
                            Ok(p) => p,
                            Err(e) => {
                                tracing::error!(
                                    project_id,
                                    error = %e,
                                    "[module_supervisor] resume: ensure_rl_port failed"
                                );
                                continue;
                            }
                        };
                        let ctx = PlaceholderCtx::new(&module_id);
                        match start_container_for_module(&manifest, &ctx, &project, rl_port, db)
                            .await
                        {
                            Ok(resolved_name) => {
                                // V52-D: mirror of the launcher-side
                                // container_name drift fix in
                                // module_service.rs. Persist the
                                // resolved name back to DB so
                                // subsequent probes short-circuit
                                // instead of triggering an endless
                                // respawn loop.
                                if resolved_name != prior_container_name {
                                    tracing::warn!(
                                        project_id,
                                        module_id,
                                        db_name = %prior_container_name,
                                        resolved = %resolved_name,
                                        "[module_supervisor] resume: V52-D container_name \
                                         drift; updating DB."
                                    );
                                    if let Err(e) = db.set_module_container_name(
                                        &project_id,
                                        &module_id,
                                        &resolved_name,
                                    ) {
                                        tracing::error!(
                                            project_id,
                                            module_id,
                                            error = %e,
                                            "[module_supervisor] resume: V52-D \
                                             set_module_container_name failed"
                                        );
                                    }
                                }
                                // V52-W: clear stale last_error on
                                // successful restart.
                                let _ = db.set_module_last_error(&project_id, &module_id, None);
                            }
                            Err(e) => {
                                tracing::error!(
                                    project_id,
                                    module_id,
                                    error = %e,
                                    "[module_supervisor] resume: start_container_for_module failed"
                                );
                            }
                        }
                    }
                    None => {
                        if let Err(e) = start_after_install(&manifest, &project, db).await {
                            tracing::error!(
                                project_id,
                                module_id,
                                error = %e,
                                "[module_supervisor] resume: start_container_after_install failed"
                            );
                            let _ = db.set_module_last_error(&project_id, &module_id, Some(&e));
                        }
                    }
                }
            }
        }
    }
}

/// v0.2.49 Stream A: hub-side global container start. Mirrors the
/// launcher's `start_global_container_for_module` byte-for-byte via the
/// shared `container_runtime` helpers — see the
/// `DEDUP_SENTINEL` assertion in core for the de-duplication contract.
///
/// Returns `Ok(container_name)` on success; the caller persists the
/// container_name to the DB row. Returns `Err(...)` on any podman error
/// or missing manifest field.
/// Per-module spawn serialization (v0.2.61, Option H CONCERN-1 fix).
///
/// Two callers can invoke `start_global_container_supervisor` for the SAME
/// module near-simultaneously: the hub's own boot resume sweep, AND the
/// launcher's resume/install path delegating in via
/// `POST /modules/{id}/start`. Without serialization they race two
/// `podman rm -f` + `mint_and_register` + `podman run` sequences on the
/// same container name: the second `mint_and_register` drops the first's
/// token (`module_identity` retains one token per module), so whichever
/// container survives the name collision may hold a token that's no longer
/// the registered one → 401. This per-module async lock makes the second
/// concurrent spawn WAIT for the first to finish (then it does a clean
/// rm -f + re-mint of its own), so the surviving container's token always
/// matches the registry. Keyed by module_id; the map only ever holds a
/// handful of entries (one per installed global module).
fn module_spawn_lock(module_id: &str) -> std::sync::Arc<tokio::sync::Mutex<()>> {
    use std::collections::HashMap;
    use std::sync::{Arc, Mutex, OnceLock};
    static LOCKS: OnceLock<Mutex<HashMap<String, Arc<tokio::sync::Mutex<()>>>>> = OnceLock::new();
    let map = LOCKS.get_or_init(|| Mutex::new(HashMap::new()));
    let mut guard = map.lock().expect("module spawn-lock registry poisoned");
    guard
        .entry(module_id.to_string())
        .or_insert_with(|| Arc::new(tokio::sync::Mutex::new(())))
        .clone()
}

/// Decide whether the deferred re-mint should still recreate the global
/// container once the fine-tune poll loop ends (v0.2.61, Option H B1-E fix).
///
/// `status` is the global install row's status as read fresh from the DB at
/// re-mint time (`None` ⇒ the row no longer exists). Between deferral and the
/// poll loop ending the USER may have stopped/uninstalled the module — in which
/// case its container has been removed and resurrecting it would be wrong.
///
/// Skip the re-mint (return `false`) iff the row is GONE or the user/DB says the
/// module should NOT be running:
///   * `None`              — row deleted (uninstalled mid-defer) → skip.
///   * `Stopped`           — user stopped it → skip.
///   * `Broken`            — artifact gone, recovery is Reinstall not re-mint → skip.
///
/// Proceed (return `true`) when the row says it SHOULD be running, regardless of
/// the container's *current* running state — the whole point of the deferred
/// re-mint is to recreate a container that's still running but holds a STALE
/// (401-ing) token, so we must NOT skip purely because the container is up:
///   * `Installed` / `Running` / `Error` — proceed (recreate restores the token).
///   * `Installing`                       — proceed (transient; the install path
///                                           expects a running container next).
fn should_deferred_remint(status: Option<vct_launcher_core::db::models::ModuleStatus>) -> bool {
    use vct_launcher_core::db::models::ModuleStatus;
    match status {
        None => false,
        Some(ModuleStatus::Stopped) | Some(ModuleStatus::Broken) => false,
        Some(
            ModuleStatus::Installed
            | ModuleStatus::Running
            | ModuleStatus::Error
            | ModuleStatus::Installing,
        ) => true,
    }
}

/// Background "re-mint once the fine-tune finishes" task (v0.2.61, Option H
/// B1). Spawned by the resume sweep when it finds a running global container
/// with a fine-tune in flight. Waits until the job is over
/// ([`crate::finetune_liveness::wait_until_over`]: the sentinel is gone, or the
/// container says so); then, if (B1-E) the module is still supposed to be
/// running, performs the deferred recreate + re-mint so the hub↔container token
/// contract is restored. A stuck sentinel nobody can answer for (e.g. the
/// launcher crashed before the job had an id) can't hold it forever.
fn spawn_deferred_global_remint(manifest: ModuleManifest, module_id: String) {
    tokio::spawn(async move {
        // A fine-tune has no time limit, so a live job is waited for however
        // long it trains; 60 checks in a row (30 min) without any answer
        // about it mean a stuck sentinel.
        crate::finetune_liveness::wait_until_over(
            &module_id,
            &vct_launcher_core::paths::finetune_sentinel_path(&module_id),
            vct_launcher_core::services::container_runtime::GLOBAL_RL_PORT,
            Duration::from_secs(30),
            60,
        )
        .await;

        // Open a fresh launcher.db handle ONCE (the resume sweep's borrowed
        // `&Db` can't cross the 'static spawn boundary). Used first for the
        // B1-E status re-check, then reused for the post-re-mint persist —
        // don't double-open. Mirrors how server.rs wires the DB on boot.
        let db = match vct_launcher_core::db::Db::open() {
            Ok(db) => db,
            Err(e) => {
                tracing::error!(
                    module_id,
                    error = %e,
                    "[module_supervisor] deferred re-mint: Db::open() failed \
                     (skipping re-mint; next hub boot is the backstop)"
                );
                return;
            }
        };

        // B1-E: between deferral and now the user may have STOPPED or
        // uninstalled the module, removing its container. Resurrecting a
        // container the user deliberately stopped is wrong, so re-check the
        // global row's status and skip the re-mint unless the row says the
        // module should still be running. We do NOT skip merely because the
        // container is currently up — a running-but-stale-token container is
        // exactly the case this deferred re-mint exists to repair.
        let status = match db.get_global_module_install(&module_id) {
            Ok(row) => row.map(|r| r.status),
            Err(e) => {
                // Read failure ⇒ unknown state. Don't risk resurrecting a
                // user-stopped container on a guess; skip and let the next hub
                // boot re-evaluate from a clean read.
                tracing::error!(
                    module_id,
                    error = %e,
                    "[module_supervisor] deferred re-mint: get_global_module_install \
                     failed (skipping re-mint; next hub boot is the backstop)"
                );
                return;
            }
        };
        if !should_deferred_remint(status.clone()) {
            tracing::info!(
                module_id,
                status = status
                    .as_ref()
                    .map(|s| s.as_str())
                    .unwrap_or("<row-missing>"),
                "[module_supervisor] deferred re-mint: global module is no longer \
                 active; skipping re-mint so a user-stopped / uninstalled container \
                 is not resurrected"
            );
            return;
        }

        match start_global_container_supervisor(&manifest, &module_id, &db).await {
            Ok(name) => {
                let _ = db.set_global_module_container_name(&module_id, &name);
            }
            Err(e) => {
                tracing::error!(
                    module_id,
                    error = %e,
                    "[module_supervisor] deferred re-mint: \
                     start_global_container_supervisor failed"
                );
            }
        }
    });
}

/// The manifest-declared env of a GLOBAL container spawn (v0.2.97, lane V),
/// resolved BEFORE the spawn touches the running container: a global
/// container serves every project, so settings are the machine-wide row else
/// the declared default, and secrets go through the permission gate as
/// `REQUESTER_ANY` (`module_secrets_env`). `Err` refuses the start — a
/// `required` secret that did not resolve.
struct GlobalSpawnEnv {
    settings: Vec<(String, String)>,
    secrets: Vec<(String, String)>,
}

fn resolve_global_spawn_env(manifest: &ModuleManifest, db: &Db) -> Result<GlobalSpawnEnv, String> {
    Ok(GlobalSpawnEnv {
        settings: vct_launcher_core::module_settings_env::resolve_env_from_settings(
            manifest, None, db,
        ),
        secrets: vct_launcher_core::module_secrets_env::resolve_env_from_secrets(
            manifest, None, db,
        )?,
    })
}

/// The global spawn's argv + secret env: the listed settings as
/// `-e KEY=VALUE` (a setting named like the module identity —
/// [`MODULE_IDENTITY_ENV`] — is dropped with a warning, so it can never shadow
/// it), then `VCT_HUB_BASE_URL=…`, then the per-spawn module token as a BARE
/// `-e VCT_MODULE_TOKEN`, then each secret the same way. The token and the
/// secret values live only in the returned [`SpawnArgs`] — the environment of
/// the runtime process, never its argv (R7b F19: the token used to be on argv,
/// visible in `ps`).
///
/// [`MODULE_IDENTITY_ENV`]: vct_launcher_core::services::container_runtime::MODULE_IDENTITY_ENV
#[allow(clippy::too_many_arguments)]
fn global_spawn_args(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    container_name: &str,
    image: &str,
    engine: &str,
    gpu_mode: Option<GpuMode>,
    env: GlobalSpawnEnv,
    module_token: String,
    hub_port: u16,
) -> Result<vct_launcher_core::services::container_runtime::SpawnArgs, String> {
    use vct_launcher_core::services::container_runtime::MODULE_IDENTITY_ENV;
    let is_identity = |k: &str| {
        MODULE_IDENTITY_ENV
            .iter()
            .any(|i| i.eq_ignore_ascii_case(k))
    };
    let mut valued: Vec<(String, String)> = env
        .settings
        .into_iter()
        .filter(|(k, _)| {
            if is_identity(k) {
                tracing::warn!(module_id = %manifest.id, key = %k,
                    "[module_supervisor] a module setting may not be named like the module identity; not injected");
            }
            !is_identity(k)
        })
        .collect();
    valued.push((
        "VCT_HUB_BASE_URL".to_string(),
        format!("http://host.containers.internal:{}", hub_port),
    ));
    let mut inherited = vec![("VCT_MODULE_TOKEN".to_string(), module_token)];
    inherited.extend(env.secrets);
    vct_launcher_core::services::container_runtime::spawn_args_global(
        manifest,
        ctx,
        vct_launcher_core::services::container_runtime::GLOBAL_RL_PORT,
        container_name,
        image,
        engine,
        gpu_mode,
        &valued,
        inherited,
    )
}

/// Build the `podman run` child — argv + the scrubbed env. Extracted
/// from the two identical inline blocks (v0.2.97 follow-up to R12-bis
/// N4) as the wiring-test seam: the test inspects the EXACT env the
/// spawned runtime child would receive via `get_envs()`, so reverting
/// either site to a hand-rolled key list goes red instead of silently
/// drifting from `services::child_env`. Behaviour-identical to the
/// pre-extraction inline blocks (stdio piping + kill_on_drop included —
/// both sites set them unconditionally right after the env).
fn container_run_command(
    podman: &str,
    spawn: &vct_launcher_core::services::container_runtime::SpawnArgs,
) -> Command {
    let mut cmd = Command::new(podman).silent();
    cmd.args(&spawn.args);
    cmd.env_clear();
    // The ONE shared child-env table (R12-bis P2-1): home/temp/system
    // family, per-OS — the same keys the decide child and the vco_lib
    // sandbox receive.
    vct_launcher_core::services::child_env::reinject_tokio(&mut cmd);
    // v0.2.97 (lane V): secret values reach `podman run -e KEY` only here —
    // in this child's environment, never in its argv.
    spawn.apply_secret_env(&mut cmd);
    // v0.2.67: kill_on_drop is LOAD-BEARING for the 60s timeout at both
    // call sites — `podman run` of a not-yet-cached image triggers an
    // IMPLICIT pull; if it stalls past the bound, dropping the future on
    // Elapsed must SIGKILL the child (no orphan).
    cmd.stdout(Stdio::piped());
    cmd.stderr(Stdio::piped());
    cmd.kill_on_drop(true);
    cmd
}

pub async fn start_global_container_supervisor(
    manifest: &ModuleManifest,
    module_id: &str,
    // v0.2.97 (lane V): source of the module's `runtime.env_from_settings`
    // values — machine-wide rows, else the declared defaults (a global
    // container serves every project, so no project row applies).
    db: &Db,
) -> Result<String, String> {
    use vct_launcher_core::services::container_runtime::{
        ensure_volume_host_dirs_global, resolve_global_container_name, resolve_image_ref,
        GLOBAL_RL_PORT,
    };

    let runtime = &manifest.runtime;
    if !matches!(runtime.r#type.as_str(), "container" | "service") {
        return Err(format!(
            "start_global_container_supervisor called for non-container runtime '{}'",
            runtime.r#type
        ));
    }

    // Resolve names + image + runtime BEFORE taking the spawn lock — these
    // are read-only and don't touch the container-name collision or the token
    // registry, so they don't need to be inside the critical section.
    let name_template = runtime.resolve_container_name_template(&manifest.id);
    let container_name = resolve_global_container_name(&name_template, module_id)?;
    let image_template = runtime.resolve_image_ref(
        manifest.install.container.as_ref().ok_or_else(|| {
            "install.container block missing — required for container/service modules".to_string()
        })?,
        &manifest.version,
    );

    let gpu_mode = read_persisted_gpu_mode_for_supervisor();
    let image = resolve_image_ref(&image_template, manifest, gpu_mode)?;

    // v0.2.97 (lane V): listed settings + secrets, resolved before anything
    // touches the running container or mints a token — a refused start (a
    // required secret that did not resolve) changes nothing.
    let spawn_env = resolve_global_spawn_env(manifest, db)?;

    let podman = detect_container_runtime().await?;

    // v0.2.106: a container_build module's image exists ONLY locally. If it
    // was pruned, or this start resolves a variant that was never built
    // (the hardware snapshot moved between GPU modes), `podman run` below
    // would fail with nothing actionable. Rebuild it here through the SAME
    // build the installer runs (`vct-launcher-core::services::
    // container_build::ensure_bundled_image` — one implementation). The
    // rebuild is logged and audited; a failure fails the start loudly (the
    // module tile's last_error / the HTTP error envelope show it).
    if manifest.install.method == InstallMethod::ContainerBuild {
        match vct_launcher_core::services::container_build::ensure_bundled_image(
            manifest, gpu_mode, &podman,
        )
        .await
        {
            Ok((
                _ref,
                vct_launcher_core::services::container_build::EnsureImageOutcome::Rebuilt,
            )) => {
                tracing::info!(
                    module_id,
                    image = %image,
                    "[module_supervisor] bundled image was missing or built for another GPU; \
                     rebuilt from the checkout before start"
                );
                let _ = db.audit(
                    "module_image_rebuilt",
                    None,
                    Some(module_id),
                    &serde_json::json!({
                        "image": image,
                        "scope": "global",
                        "reason": "missing or variant-mismatched at start",
                    }),
                );
            }
            Ok(_) => {}
            Err(e) => {
                tracing::error!(
                    module_id,
                    error = %e,
                    "[module_supervisor] bundled image not ready for start"
                );
                return Err(format!("module {}: {}", module_id, e));
            }
        }
    }

    // v0.2.61 (Option H C1): run the (optionally authed) image pre-pull
    // OUTSIDE the spawn lock. On a cold GB-scale image the pull can take
    // minutes; holding the per-module lock across it made a concurrent
    // launcher-delegated `/modules/{id}/start` block until its own 90s HTTP
    // timeout — surfacing a spurious failure on a container that WAS coming
    // up. The pull is read-only w.r.t. the container name + token registry
    // and `podman pull` is itself idempotent (two concurrent pulls of the
    // same ref converge; the `image exists` fast-path makes the second a
    // no-op), so moving it before the lock is safe and collapses the
    // lock-hold from minutes to ~1-2s (rm-f + mint + run only).
    // v0.2.54 (C-RT-6): gated on `method == ContainerPull` alone — a
    // missing hardware snapshot must not skip the authed pre-pull.
    if manifest.install.method == InstallMethod::ContainerPull {
        if let Err(e) =
            vct_launcher_core::services::container_runtime::pre_pull_with_auth_for_start(
                manifest, &podman, &image,
            )
            .await
        {
            tracing::warn!(
                error = %e,
                "[module_supervisor] global pre-pull for start failed (continuing — \
                 cache may suffice)"
            );
        }
    }

    // v0.2.61 (Option H CONCERN-1): serialize concurrent spawns of THIS
    // module so the hub-resume sweep and a launcher-delegated
    // `/modules/{id}/start` can't race two rm -f + mint + run sequences
    // (which would leave the surviving container holding a token the
    // registry already dropped → 401). Held ONLY across the short
    // recreate+mint+run below (NOT the pre-pull above).
    let _spawn_lock = module_spawn_lock(module_id);
    let _spawn_guard = _spawn_lock.lock().await;

    // v0.2.61 (Option H C1): idempotency guard. Once we hold the lock, if the
    // container is ALREADY running AND its module-identity token is already
    // registered in this hub's in-memory set, a concurrent caller (the resume
    // sweep) already completed the spawn — return its name without a
    // redundant rm-f + re-mint (which would needlessly recreate a healthy
    // container and open a transient-401 window while the new container
    // boots). This delivers the "one recreate per boot" the resume comment
    // promises and makes a racing launcher-delegated start a true no-op.
    //
    // v0.2.111: unless the container's manifest env no longer matches
    // launcher.db (`module_env_follow`, e.g. the global embedding profile
    // changed): then the recreate below IS the requested change.
    if crate::module_identity::resolve_registered(module_id)
        && !crate::module_env_follow::env_drifted(module_id, manifest)
        && is_container_running(&container_name).await.unwrap_or(false)
    {
        tracing::info!(
            module_id,
            "[module_supervisor] start_global_container_supervisor: already running \
             + token registered (concurrent spawn won the race); no-op"
        );
        return Ok(container_name);
    }

    // v0.2.61 (Option H, re-audit CONCERN-5): single-choke-point finetune
    // guard. The recreate below does `podman rm -f`, which HARD-KILLS a
    // training job running in the live container. The resume sweep + the
    // deferred-remint both already check the finetune sentinel BEFORE getting
    // here, but a SECOND finetune can start in the gap between their check and
    // this recreate (chained/back-to-back finetunes). Re-checking the
    // sentinel HERE — inside the lock, immediately before rm-f, the one place EVERY recreate path flows
    // through — closes that window for all callers. When a finetune is in
    // flight we refuse to recreate a RUNNING container (the finetune talks
    // DIRECTLY to the container, not through the hub, so it keeps working; the
    // token-staleness self-heals on the next boot / deferred poll once the job
    // ends). We only guard a RUNNING container: if it's down, there's no job
    // to kill and the recreate must proceed. A sentinel whose job the
    // container reports over is a leftover and does not count.
    let sentinel = vct_launcher_core::paths::finetune_sentinel_path(module_id);
    if is_container_running(&container_name).await.unwrap_or(false)
        && sentinel.exists()
        && crate::finetune_liveness::ask(&sentinel, GLOBAL_RL_PORT).await
            != crate::finetune_liveness::FinetuneLiveness::Over
    {
        return Err(format!(
            "deferred: fine-tune in flight for {} (sentinel present) — refusing to \
             recreate a running container that would kill the job; will re-mint \
             after the job finishes",
            module_id
        ));
    }

    let _ = Command::new(&podman)
        .silent()
        .args(["rm", "-f", &container_name])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .await;

    let ctx = PlaceholderCtx::new(&manifest.id);
    ensure_volume_host_dirs_global(manifest, &ctx, GLOBAL_RL_PORT).await;

    // v0.2.54 (P0-4): thread detected engine + gpu_mode for GPU flags.
    // v0.2.61 (Option H): mint a per-spawn module-identity token, register
    // it in the hub's in-memory set, and inject it as `VCT_MODULE_TOKEN`.
    // This is the credential the container presents to the hub's
    // `/modules/{id}/projects/{pid}/rl/events` route (require_module_scope
    // accepts it). Minted HERE — the single global-container spawn point —
    // so a (re)spawn always produces a fresh, registered token (the
    // restart-contract self-heal; see module_identity.rs). A mint failure
    // is fatal for the start: without the token the container can't read
    // its training corpus, so failing loudly beats spawning a container
    // that 401s on every hub read.
    let module_token = crate::module_identity::mint_and_register(module_id)?;
    // v0.2.111: the manifest env this spawn carries, resolved BEFORE the args
    // (a launcher.db change landing in between costs one extra re-spawn on
    // the next follow pass, never a missed one); recorded once the run
    // succeeds.
    let spawned_env = crate::module_env_follow::current_env(manifest);

    // v0.2.61 (Option H, BLOCKER-INT fix): also inject VCT_HUB_BASE_URL so
    // the container knows where the hub is. `build_podman_run_args_global`
    // emits `--add-host=host.containers.internal:host-gateway`, making that
    // hostname resolve to the host inside the container.
    //
    // REAL BIND CONTRACT (v0.2.75 P1a — rewrote the stale "the hub binds
    // 0.0.0.0" claim that E-2/v0.2.73 had already reversed): the hub
    // binds loopback-only by DEFAULT and widens to 0.0.0.0 conditionally
    // — via `server.rs::resolve_hub_bind_ip` — while a global
    // (hub-consuming) module is enabled and live in launcher.db, or when
    // the user sets VCT_HUB_BIND_ALL=1 (an explicit user env wins in
    // both directions). The widen is REQUIRED for this env var to be
    // usable, on every OS:
    //   * Linux (native podman/docker): `host.containers.internal` maps
    //     to a bridge-gateway or host LAN IP (rootful) / the host's
    //     routable address (rootless pasta) — never 127.0.0.1.
    //   * macOS / Windows: the container runtime runs inside a VM, so
    //     "the host" seen by the container is the VM boundary; the
    //     host's own loopback is unreachable from the container in ALL
    //     configurations.
    // So a loopback-bound hub is container-unreachable everywhere; the
    // post-start reachability probe below (`verify_container_hub_
    // reachability`) surfaces that loudly instead of letting the
    // container 401/timeout silently.
    //
    // The port is the hub's ACTUAL bound port (server.rs walks past 7700
    // on collision and persists the real one to `hub.port`), NOT the
    // hard-coded default — so we read it from the port file the hub
    // wrote at startup, falling back to $VCT_HUB_PORT → 7700 only if the
    // file is unreadable. v0.2.97: that ladder is
    // `vct_launcher_core::services::hub_port::resolve_hub_port` — shared with
    // the manifest placeholder `{hub_port}` — not a copy in this file.
    let hub_port = vct_launcher_core::services::hub_port::resolve_hub_port();
    let spawn = match global_spawn_args(
        manifest,
        &ctx,
        &container_name,
        &image,
        &podman,
        gpu_mode,
        spawn_env,
        module_token,
        hub_port,
    ) {
        Ok(s) => s,
        Err(e) => {
            crate::module_identity::revoke(module_id);
            return Err(e);
        }
    };

    // The shared builder (R12-bis P2-1 + wiring-test seam): argv +
    // scrubbed env + piped stdio + kill_on_drop, identical to the
    // launcher's run site.
    let mut cmd = container_run_command(&podman, &spawn);

    // v0.2.61 (Option H C-REVOKE): if `podman run` fails (timeout / spawn
    // error / non-zero exit), the token minted above has NO live holder —
    // revoke it so it doesn't linger in the registry pointing at a container
    // that never started. (Harmless if left — the next re-spawn's `retain`
    // drops it — but revoking on failure keeps the set tight.)
    let output = match tokio::time::timeout(Duration::from_secs(60), cmd.output()).await {
        Ok(Ok(o)) => o,
        Ok(Err(e)) => {
            crate::module_identity::revoke(module_id);
            return Err(format!("spawn {} run: {}", podman, e));
        }
        Err(_) => {
            crate::module_identity::revoke(module_id);
            return Err(format!(
                "{} run timed out after 60s for {}",
                podman, container_name
            ));
        }
    };

    if !output.status.success() {
        crate::module_identity::revoke(module_id);
        let stderr = String::from_utf8_lossy(&output.stderr);
        return Err(format!(
            "{} run failed (exit {}) for {}: {}",
            podman,
            output.status.code().unwrap_or(-1),
            container_name,
            stderr.chars().take(500).collect::<String>()
        ));
    }
    crate::module_env_follow::record_spawn(module_id, spawned_env);

    // v0.2.75 P1a (task 1b): post-start container→hub reachability probe.
    // NEVER silent — a loopback-bound (or otherwise unreachable) hub
    // breaks every hub data read this container will attempt, and the
    // pre-fix failure mode was an invisible 401/timeout inside the
    // container. The probe does NOT fail the start (the container itself
    // is healthy and per-project work may proceed), but a failure is
    // surfaced on stderr AND as a durable audit row so the launcher GUI
    // and post-mortems can see it even though the detached hub's stderr
    // goes to /dev/null.
    match verify_container_hub_reachability(&podman, &container_name, hub_port).await {
        ReachabilityVerdict::Reached(note) => {
            tracing::info!(
                container = %container_name,
                note = %note,
                "[module_supervisor] container→hub reachability"
            );
        }
        // v0.2.76 (A3): bind-state UNKNOWN (pre-v0.2.75 hub with no hub.bind
        // discovery file). Do NOT alarm and do NOT write the audit row — a
        // working install with an older hub would otherwise emit a spurious
        // "reachability FAILED" every module start. Informational only; the
        // hint tells the user what to do IF the module actually can't reach
        // the hub.
        ReachabilityVerdict::Unknown(note) => {
            tracing::info!(
                container = %container_name,
                note = %note,
                "[module_supervisor] container→hub reachability (bind state unknown)"
            );
        }
        ReachabilityVerdict::Failed(reach_err) => {
            tracing::error!(
                container = %container_name,
                error = %reach_err,
                "[module_supervisor] container→hub reachability FAILED"
            );
            if let Ok(db) = Db::open() {
                let _ = db.audit(
                    "module_hub_reachability_failed",
                    None,
                    Some(module_id),
                    &serde_json::json!({
                        "container": container_name,
                        "error": reach_err,
                    }),
                );
            }
        }
    }

    Ok(container_name)
}

/// Outcome of the best-effort in-container HTTP probe (v0.2.75 P1a).
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum ExecProbeOutcome {
    /// The container fetched the hub's unauthenticated `/api/v1/health`.
    Reached,
    /// No usable prober in the image (python3 / curl / wget all absent)
    /// or the exec transport itself was unavailable — probe SKIPPED,
    /// not failed.
    ProberUnavailable,
    /// A prober ran inside the container and could NOT reach the hub.
    Failed(String),
}

/// Three-way reachability verdict (v0.2.76 A3 — was `Result<String,String>`).
///
/// The UNKNOWN arm was split out from the old `Err`: an absent `hub.bind`
/// discovery file is NOT a positively-verified failure — it just means the
/// running hub predates v0.2.75 and never recorded its bind. Treating that as
/// a FAIL alarmed (and wrote an audit row) on every module start of a WORKING
/// install with an older hub. UNKNOWN is informational: no alarm, no audit row.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum ReachabilityVerdict {
    /// Positively reachable (or a best-effort skip we treat as OK).
    Reached(String),
    /// Bind-state could not be verified (pre-v0.2.75 hub — no hub.bind).
    /// Informational only; no audit row.
    Unknown(String),
    /// Positively-verified failure (loopback bind, or widened bind + a
    /// failed in-container probe). Alarms + writes the audit row.
    Failed(String),
}

/// Pure reachability verdict — testable without podman (v0.2.75 P1a).
///
/// `recorded_bind` is the content of the hub's `hub.bind` discovery file
/// (written by `server.rs::write_bind_file`); `None` means the file is
/// absent — a pre-v0.2.75 hub, which binds loopback-only by default.
///
/// v0.2.76 (A3): absent `hub.bind` → `Unknown` (not `Failed`). We cannot
/// positively verify the bind on a pre-v0.2.75 hub, and a working install
/// with an older hub was emitting a spurious FAIL + audit row every module
/// start. A recorded `127.0.0.1` is still a definitive `Failed` (loopback is
/// container-unreachable on EVERY OS). With a widened bind the in-container
/// probe result decides; a missing prober degrades to a logged skip
/// (best-effort `Reached`), never a false FAIL.
pub(crate) fn evaluate_hub_reachability(
    recorded_bind: Option<&str>,
    exec_probe: &ExecProbeOutcome,
) -> ReachabilityVerdict {
    const RESTART_HINT: &str = "Restart the hub so the widened bind takes effect: \
        `vct-hub --stop` then `vct-hub --start-if-not-running` (same commands in \
        POSIX shells and PowerShell), or restart it from the launcher.";
    match recorded_bind.map(str::trim) {
        None => ReachabilityVerdict::Unknown(format!(
            "hub predates v0.2.75 (hub.bind absent) — cannot verify its bind \
             address. Nothing to do on a working install; ONLY if this module \
             cannot reach the hub, restart the hub once: {}",
            RESTART_HINT
        )),
        Some("127.0.0.1") => ReachabilityVerdict::Failed(format!(
            "the hub is bound to 127.0.0.1 (loopback-only) — unreachable from this \
             container on every OS (Linux: host-gateway is a bridge/host IP; \
             macOS/Windows: the container VM cannot see the host's loopback). If \
             you set VCT_HUB_BIND_ALL=0 yourself, unset it. {}",
            RESTART_HINT
        )),
        Some(_) => match exec_probe {
            ExecProbeOutcome::Reached => ReachabilityVerdict::Reached(
                "container reached the hub's /api/v1/health".to_string(),
            ),
            ExecProbeOutcome::ProberUnavailable => ReachabilityVerdict::Reached(
                "hub bind is widened; in-container probe skipped (no python3/curl/wget \
                 in the image)"
                    .to_string(),
            ),
            ExecProbeOutcome::Failed(e) => ReachabilityVerdict::Failed(format!(
                "hub bind is widened but the container could not fetch \
                 /api/v1/health via host.containers.internal: {} — check host \
                 firewall rules on the container bridge (Linux) or VM→host port \
                 reachability (macOS/Windows).",
                e
            )),
        },
    }
}

/// Effectful reachability check: reads `hub.bind`, runs the in-container
/// probe only when the recorded bind is widened (the loopback/absent
/// arms are already definitive), and folds both through the pure
/// `evaluate_hub_reachability`.
async fn verify_container_hub_reachability(
    podman: &str,
    container_name: &str,
    hub_port: u16,
) -> ReachabilityVerdict {
    let recorded_bind =
        std::fs::read_to_string(vct_launcher_core::paths::vct_root_dir().join("hub.bind")).ok();
    let widened = matches!(
        recorded_bind.as_deref().map(str::trim),
        Some(b) if b != "127.0.0.1"
    );
    let exec_outcome = if widened {
        run_in_container_hub_probe(podman, container_name, hub_port).await
    } else {
        // Unused by the loopback/absent arms of the evaluator.
        ExecProbeOutcome::ProberUnavailable
    };
    evaluate_hub_reachability(recorded_bind.as_deref(), &exec_outcome)
}

/// Best-effort in-container HTTP probe of the hub's unauthenticated
/// `/api/v1/health` via `podman exec`, trying python3 → curl → wget (the
/// RL image ships python3; the ladder covers other images). OS-agnostic:
/// the probe runs INSIDE the container, so it observes exactly the
/// network path the module's real hub reads will use on any host OS /
/// runtime backend.
///
/// Missing probers (exit 126/127 or the OCI "executable file not found"
/// message) fall through to the next candidate; exhausting the ladder is
/// `ProberUnavailable` (a logged skip). A prober that RAN and failed to
/// connect is definitive: `Failed`.
async fn run_in_container_hub_probe(
    podman: &str,
    container_name: &str,
    hub_port: u16,
) -> ExecProbeOutcome {
    let url = format!("http://host.containers.internal:{}/api/v1/health", hub_port);
    let py_expr = format!(
        "import urllib.request; urllib.request.urlopen('{}', timeout=8)",
        url
    );
    let candidates: [(&str, Vec<&str>); 3] = [
        ("python3", vec!["-c", py_expr.as_str()]),
        ("curl", vec!["-fsS", "--max-time", "8", url.as_str()]),
        ("wget", vec!["-q", "-T", "8", "-O", "-", url.as_str()]),
    ];

    for (prog, args) in candidates {
        let mut cmd = Command::new(podman).silent();
        cmd.args(["exec", container_name, prog]);
        cmd.args(&args);
        cmd.stdout(Stdio::null());
        cmd.stderr(Stdio::piped());
        cmd.kill_on_drop(true);
        let out = match tokio::time::timeout(Duration::from_secs(15), cmd.output()).await {
            Ok(Ok(o)) => o,
            Ok(Err(e)) => {
                tracing::debug!(
                    prog,
                    container = %container_name,
                    error = %e,
                    "[module_supervisor] hub probe: could not exec probe program"
                );
                continue;
            }
            Err(_) => {
                tracing::debug!(
                    prog,
                    container = %container_name,
                    "[module_supervisor] hub probe: exec timed out"
                );
                continue;
            }
        };
        if out.status.success() {
            return ExecProbeOutcome::Reached;
        }
        let stderr = String::from_utf8_lossy(&out.stderr);
        let prober_missing = matches!(out.status.code(), Some(126) | Some(127))
            || stderr.contains("executable file not found");
        if prober_missing {
            continue;
        }
        // A prober ran and failed — definitive connectivity answer.
        return ExecProbeOutcome::Failed(format!(
            "{} exited {}: {}",
            prog,
            out.status.code().unwrap_or(-1),
            stderr.chars().take(300).collect::<String>()
        ));
    }
    ExecProbeOutcome::ProberUnavailable
}

/// Helper used by the hub-side test fixtures to assert state without a
/// running container runtime. Unused in production paths.
#[allow(dead_code)]
pub(crate) fn _path_helpers_for_tests(_p: &Path) {}

// ─── Tests ──────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use vct_launcher_core::db::models::{ModuleStatus, ProjectHost};
    use vct_launcher_core::manifest::{
        Compatibility, ContainerInstallBlock, HealthCheck, InstallBlock, InstallMethod,
        LicenseBlock, ModuleCategory, ModuleManifest, PortMapping, Requirements, RuntimeBlock,
        VolumeMount,
    };

    /// R12-bis N4 wiring test (module_supervisor spawn call-sites, both
    /// the per-project start and the global supervisor start): the
    /// `podman run` child's env is EXACTLY the ONE child-env table's
    /// present pairs plus this site's documented extras (the injected
    /// secret env — empty here, so no extras) — nothing else. Runs the
    /// REAL builder (`container_run_command`) and inspects the resulting
    /// `Command`'s envs via `get_envs()`, so reverting the
    /// `child_env::reinject_tokio` call inside it to a hand-rolled key
    /// list goes RED here instead of drifting silently. NOT a
    /// source-text grep.
    ///
    /// Every table key is seeded in the parent env first, so an
    /// omitting revert cannot hide behind "the key was absent anyway".
    #[test]
    fn container_run_child_env_is_exactly_the_child_env_table() {
        let table_keys = [
            "PATH",
            "TEMP",
            "TMP",
            "TMPDIR",
            "USER",
            "LANG",
            "LC_ALL",
            "XDG_RUNTIME_DIR",
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "HOMEDRIVE",
            "HOMEPATH",
            "SYSTEMROOT",
            "COMSPEC",
        ];
        let vars: Vec<(String, Option<String>)> = table_keys
            .iter()
            .map(|k| (k.to_string(), Some(format!("sentinel-{k}"))))
            .chain(std::iter::once((
                "KG_COLLECTION".to_string(),
                Some("leaky-decoy".to_string()),
            )))
            .collect();
        let vars: Vec<(&str, Option<&str>)> = vars
            .iter()
            .map(|(k, v)| (k.as_str(), v.as_deref()))
            .collect();

        vct_launcher_core::test_env::with_env_vars(&vars, || {
            // No secrets → the child env is exactly the table.
            let spawn = vct_launcher_core::services::container_runtime::SpawnArgs::new(
                vec!["run".into(), "--name".into(), "wire-test".into()],
                vec![],
            );
            let cmd = container_run_command("/nonexistent/podman", &spawn);

            let expected: std::collections::BTreeMap<String, String> =
                vct_launcher_core::services::child_env::present_pairs()
                    .into_iter()
                    .map(|(k, v)| (k.to_string(), v))
                    .collect();

            let envs: std::collections::BTreeMap<String, String> = cmd
                .as_std()
                .get_envs()
                .map(|(k, v)| {
                    (
                        k.to_string_lossy().to_string(),
                        v.expect("env_clear leaves no removed-key entries")
                            .to_string_lossy()
                            .to_string(),
                    )
                })
                .collect();

            assert_eq!(
                envs, expected,
                "container-run child env must be EXACTLY the child_env \
                 table's present pairs (+ injected secrets, empty here) — a \
                 hand-rolled list at this site has drifted"
            );
            assert!(!envs.contains_key("KG_COLLECTION"));
        });
    }

    fn make_project() -> ProjectRow {
        ProjectRow {
            id: "proj-uuid".into(),
            name: "Acme".into(),
            folder_path: "/tmp/acme".into(),
            host: ProjectHost::Base,
            slug: "acme-corp".into(),
            created_at: 0,
            updated_at: 0,
            rl_port: Some(11533),
        }
    }

    fn make_manifest(tag_from_version: bool, auto_restart: bool) -> ModuleManifest {
        let mut env_fixed = HashMap::new();
        env_fixed.insert("RL_SERVER_PORT".into(), "11438".into());
        env_fixed.insert("PYTHONUNBUFFERED".into(), "1".into());

        let mut env_derived = HashMap::new();
        env_derived.insert("RL_PROJECT_ROOT".into(), "/data".into());
        env_derived.insert(
            "OLLAMA_URL".into(),
            "http://host.containers.internal:{ollama_port}".into(),
        );

        ModuleManifest {
            manifest_version: 1,
            id: "vct-rl-reranker".into(),
            name: "RL Reranker".into(),
            version: "0.1.0".into(),
            description: "".into(),
            publisher: None,
            homepage: None,
            repository: None,
            icon: None,
            category: ModuleCategory::PaidIndependent,
            tags: vec![],
            compatibility: Compatibility::default(),
            license: LicenseBlock::default(),
            requirements: Requirements::default(),
            install: InstallBlock {
                method: InstallMethod::ContainerPull,
                source: Some("ghcr.io/hotak92/vct-rl-reranker".into()),
                r#ref: Some("0.1.0".into()),
                install_dir: "{VCT_MODULES}/vct-rl-reranker".into(),
                post_install: vec![],
                container: Some(ContainerInstallBlock {
                    image: "ghcr.io/hotak92/vct-rl-reranker".into(),
                    tag_from_version,
                    registry: Some("ghcr.io".into()),
                    pull_token_endpoint: "https://example.invalid/x".into(),
                    pull_token_method: "POST".into(),
                    rotate_weights: false,
                    rotate_weights_endpoint: None,
                    build_context: None,
                    dockerfile: None,
                }),
                scope: vct_launcher_core::manifest::InstallScope::PerProject,
            },
            secrets: vec![],
            settings: vec![],
            runtime: RuntimeBlock {
                r#type: "container".into(),
                command: "python".into(),
                args: vec![
                    "-m".into(),
                    "rl_server.rl_server".into(),
                    "--port".into(),
                    "11438".into(),
                    "--project-root".into(),
                    "/data".into(),
                    "--log-path".into(),
                    "/data/logs/rl_events_{project_slug}.jsonl".into(),
                ],
                platform_command: HashMap::new(),
                cwd: None,
                env_from_secrets: vec![],
                env_from_settings: vec!["ACTIVE_EMBEDDING".into()],
                env_fixed,
                health_check: Some(HealthCheck {
                    r#type: "http_get".into(),
                    timeout_s: 5,
                    interval_s: 30,
                    url: Some("http://localhost:{RL_SERVER_PORT}/health".into()),
                }),
                auto_restart,
                log_file: Some("{VCT_LOGS}/vct-rl-reranker-{project_slug}.log".into()),
                min_gpu_vram_gb: None,
                gpu_optional: true,
                gpu_image_variants: None,
                image_user: None,
                log_path_template: None,
                container_name_template: Some("vct-rl-reranker-{project_slug}".into()),
                image_ref: Some("{install.container.image}:{install.container.tag}".into()),
                ports: vec![PortMapping {
                    host: "{RL_SERVER_PORT}".into(),
                    container: 11438,
                    bind: Some("127.0.0.1".into()),
                }],
                env_derived,
                volumes: vec![
                    VolumeMount {
                        host: "{VCT_DATA}/vct-rl-reranker/{project_slug}/state".into(),
                        container: "/data/state".into(),
                        mode: Some("rw".into()),
                    },
                    VolumeMount {
                        host: "{HOME}/.claude/retrieval_rl_data".into(),
                        container: "/data/logs".into(),
                        mode: Some("rw".into()),
                    },
                ],
            },
            mcp_registration: None,
            setup_wizard: None,
            upgrade: None,
            telemetry: None,
            uninstall: None,
            provides: vec![],
            consumes: vec![],
            gui: None,
            db: None,
            // v0.2.49 access-matrix item #13 — global-scope
            // modules can declare KG collections that get auto-seeded
            // into kg_collection_access for every project. The
            // rl-reranker test fixture is a CONSUMER, not a producer,
            // so it declares none.
            kg_collections: None,
        }
    }

    #[test]
    fn resolve_container_name_uses_project_slug() {
        let got =
            resolve_container_name("vct-rl-reranker-{project_slug}", "acme-corp").expect("resolve");
        assert_eq!(got, "vct-rl-reranker-acme-corp");
    }

    /// v0.2.97 (lane V): a GLOBAL spawn carries the module's listed
    /// settings (the machine-wide row, else the default; a setting named
    /// like the identity is dropped), then `VCT_HUB_BASE_URL`, then the
    /// module token and each listed secret as a bare `-e KEY` (values only in
    /// the spawn env; secrets resolved as REQUESTER_ANY). A required secret
    /// that does not resolve refuses the start before anything is spawned.
    #[test]
    fn global_spawn_carries_settings_then_identity_then_secrets_by_name() {
        let _state = vct_launcher_core::test_env::state_dir_guard_with(&[]);
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let mut manifest = make_manifest(true, true);
        manifest.settings = serde_json::from_value(serde_json::json!([
            { "key": "RL_MODE", "type": "string", "default": "online" },
            { "key": "VCT_MODULE_TOKEN", "type": "string", "default": "not-a-token" }
        ]))
        .unwrap();
        manifest.runtime.env_from_settings = vec![
            "ACTIVE_EMBEDDING".into(),
            "RL_MODE".into(),
            "VCT_MODULE_TOKEN".into(),
        ];
        manifest.secrets = serde_json::from_value(serde_json::json!([
            { "key": "G_API_KEY", "scope": "global" }
        ]))
        .unwrap();
        manifest.runtime.env_from_secrets = vec!["G_API_KEY".into()];
        let db = Db::open_in_memory().unwrap();
        db.set_global_setting(
            &manifest.id,
            "ACTIVE_EMBEDDING",
            &serde_json::json!("arctic"),
        )
        .unwrap();

        // Required global secret not set: refused, naming the key.
        let err = resolve_global_spawn_env(&manifest, &db)
            .err()
            .expect("refused");
        assert!(err.contains("G_API_KEY"), "{err}");

        let value = "g-secret-5e2a";
        vct_launcher_core::secrets::set(
            vct_launcher_core::secrets::SecretScope::Global,
            &manifest.id,
            "G_API_KEY",
            value,
        )
        .unwrap();
        let env = resolve_global_spawn_env(&manifest, &db).expect("resolves");
        let ctx = PlaceholderCtx::new(&manifest.id);
        let token = "tok-9f3c1e";
        let spawn = global_spawn_args(
            &manifest,
            &ctx,
            "c",
            "img:tag",
            "podman",
            None,
            env,
            token.into(),
            7711,
        )
        .unwrap();
        let image_at = spawn.args.iter().position(|a| a == "img:tag").unwrap();
        let env_flags: Vec<&str> = spawn.args[..image_at]
            .windows(2)
            .filter(|w| w[0] == "-e")
            .map(|w| w[1].as_str())
            .collect();
        let n = env_flags.len();
        // R7b F19: the token is passed BY NAME like a secret — its value is
        // only in the runtime process's env — and a setting named like it is
        // dropped rather than relying on "a later -e wins".
        assert_eq!(
            &env_flags[n - 5..],
            &[
                "ACTIVE_EMBEDDING=arctic",
                "RL_MODE=online",
                "VCT_HUB_BASE_URL=http://host.containers.internal:7711",
                "VCT_MODULE_TOKEN",
                "G_API_KEY",
            ]
        );
        assert!(
            !env_flags.iter().any(|e| e.starts_with("VCT_MODULE_TOKEN=")),
            "{env_flags:?}"
        );
        assert!(
            !spawn.args.iter().any(|a| a.contains(token)),
            "module token in argv"
        );
        assert_eq!(
            spawn.secret_value_for_tests("VCT_MODULE_TOKEN"),
            Some(token)
        );
        assert!(
            !spawn.args.iter().any(|a| a.contains(value)),
            "secret value in argv"
        );
        assert_eq!(spawn.secret_value_for_tests("G_API_KEY"), Some(value));
    }

    #[test]
    fn resolve_container_name_errors_on_unresolved_placeholder() {
        let err = resolve_container_name("vct-rl-reranker-{project-slug}", "acme-corp")
            .expect_err("must reject unresolved placeholders");
        assert!(err.contains("unresolved placeholders"));
    }

    #[test]
    fn resolve_image_ref_uses_manifest_container_image_and_version() {
        let manifest = make_manifest(true, true);
        let got = resolve_image_ref(
            "{install.container.image}:{install.container.tag}",
            &manifest,
            None,
        )
        .expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.1.0");
    }

    #[test]
    fn build_podman_run_args_includes_port_mapping() {
        let manifest = make_manifest(true, true);
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "vct-rl-reranker-acme-corp",
            "ghcr.io/hotak92/vct-rl-reranker:0.1.0",
            "podman",
            None,
        )
        .expect("build args");

        assert_eq!(args[0], "run");
        assert_eq!(args[3], "vct-rl-reranker-acme-corp");
        assert!(args.iter().any(|a| a == "127.0.0.1:11533:11438"));
    }

    #[test]
    fn build_podman_run_args_rejects_non_container_runtime() {
        let mut manifest = make_manifest(true, true);
        manifest.runtime.r#type = "mcp_stdio".into();
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let err = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "x", "img:tag", "podman", None,
        )
        .expect_err("must reject non-container runtime");
        assert!(err.contains("container"));
    }

    #[test]
    fn parse_inspect_running_state_matches_running() {
        assert!(parse_inspect_running_state("running"));
        assert!(parse_inspect_running_state("running\n"));
        assert!(!parse_inspect_running_state("exited"));
        assert!(!parse_inspect_running_state(""));
        // Case-sensitive.
        assert!(!parse_inspect_running_state("Running"));
    }

    #[test]
    fn sanitize_path_component_rewrites_unsafe_chars() {
        assert_eq!(sanitize_path_component("qwen3"), "qwen3");
        assert_eq!(sanitize_path_component("evil/../path"), "evil_.._path");
        assert_eq!(sanitize_path_component("with space"), "with_space");
    }

    #[test]
    fn container_weights_path_uses_safe_components() {
        let p = container_weights_path("qwen3", "v1.0");
        assert_eq!(p, "/data/state/rl_model_qwen3_v1.0.pt");
        let p2 = container_weights_path("../../etc", "passwd");
        assert!(p2.starts_with("/data/state/"));
        assert!(!p2.contains("../"));
    }

    /// v0.2.100 (R18F-06): the supervisor start's claim carries the module
    /// install's recorded mounts (the manifest's volumes) when this DB
    /// records the install, and nothing when it does not.
    #[test]
    fn prepare_start_args_carries_the_claimed_installs_recorded_mounts() {
        let _state = vct_launcher_core::test_env::state_dir_guard_with(&[]);
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let manifest = make_manifest(true, true);
        assert!(
            !manifest.runtime.volumes.is_empty(),
            "precondition: the manifest mounts something"
        );
        let db = Db::open_in_memory().expect("DB");
        {
            use rusqlite::params;
            let now = chrono::Utc::now().timestamp_millis();
            db.lock()
                .execute(
                    "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                     VALUES (?1, 'acme', '/tmp/acme', 'base', 'acme-corp', ?2, ?2)",
                    params!["proj-uuid", now],
                )
                .expect("insert project");
        }
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let prep = |db: &Db| {
            prepare_start_args(
                &manifest,
                &ctx,
                &project,
                11533,
                "vct-rl-reranker-acme-corp",
                "img:1",
                "podman",
                None,
                db,
            )
            .unwrap()
            .1
        };

        let unclaimed = prep(&db);
        assert!(!unclaimed.claimed && unclaimed.recorded_mounts.is_empty());

        db.insert_module_install(
            "install-r18f06",
            "proj-uuid",
            &manifest.id,
            "0.1.0",
            "/tmp/r18f06",
        )
        .unwrap();
        let claim = prep(&db);
        assert!(claim.claimed);
        let dests: Vec<&str> = claim
            .recorded_mounts
            .iter()
            .map(|m| m.destination.as_str())
            .collect();
        let want: Vec<&str> = manifest
            .runtime
            .volumes
            .iter()
            .map(|v| v.container.as_str())
            .collect();
        assert_eq!(dests, want);
    }

    #[test]
    fn ensure_project_rl_port_orchestrator_root_pins_fixed_value() {
        let db = Db::open_in_memory().expect("DB");
        let project = {
            use rusqlite::params;
            let now = chrono::Utc::now().timestamp_millis();
            let guard = db.lock();
            guard
                .execute(
                    "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                     VALUES (?1, 'root', '/tmp/root', 'orchestrator_root', 'root-slug', ?2, ?2)",
                    params!["proj-root", now],
                )
                .expect("insert project");
            ProjectRow {
                id: "proj-root".into(),
                name: "root".into(),
                folder_path: "/tmp/root".into(),
                host: ProjectHost::OrchestratorRoot,
                slug: "root-slug".into(),
                created_at: now,
                updated_at: now,
                rl_port: None,
            }
        };
        let port = ensure_project_rl_port(&db, &project).expect("ensure");
        assert_eq!(port, ORCHESTRATOR_ROOT_RL_PORT);
        let again = ensure_project_rl_port(&db, &project).expect("ensure");
        assert_eq!(again, ORCHESTRATOR_ROOT_RL_PORT);
    }

    #[test]
    fn ensure_project_rl_port_base_allocates_in_window() {
        let db = Db::open_in_memory().expect("DB");
        let project = {
            use rusqlite::params;
            let now = chrono::Utc::now().timestamp_millis();
            let guard = db.lock();
            guard
                .execute(
                    "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                     VALUES (?1, 'P', '/tmp/p', 'base', 'p-slug', ?2, ?2)",
                    params!["proj-base", now],
                )
                .expect("insert project");
            ProjectRow {
                id: "proj-base".into(),
                name: "P".into(),
                folder_path: "/tmp/p".into(),
                host: ProjectHost::Base,
                slug: "p-slug".into(),
                created_at: now,
                updated_at: now,
                rl_port: None,
            }
        };
        let port = ensure_project_rl_port(&db, &project).expect("ensure");
        assert!((RL_PORT_RANGE_LO..=RL_PORT_RANGE_HI).contains(&port));
        let persisted = db.get_project_rl_port("proj-base").unwrap().unwrap();
        assert_eq!(persisted, port);
    }

    #[test]
    fn resume_containers_no_panic_on_empty_db() {
        // Smoke test: an empty DB shouldn't panic the resume sweep.
        // Production behaviour is "log + skip" per row.
        let rt = tokio::runtime::Runtime::new().expect("rt");
        rt.block_on(async {
            let db = Db::open_in_memory().expect("DB");
            let resolver: ManifestResolver = Box::new(|_id: &str| None);
            // Should return without panicking.
            let (per_project, global, _starts) = recording_starters();
            resume_containers_on_startup_with_starter(&db, resolver, per_project, global).await;
        });
    }

    // ─── NEW-3.B (2026-05-28): hub-side synthesized defaults ─────────────

    /// NEW-3.B: `runtime.type = "service"` must now pass the gate in
    /// `start_container_for_module` on the hub side. Mirrors the launcher-side
    /// `build_podman_run_args_accepts_service_runtime_type` test.
    #[test]
    fn hub_start_container_accepts_service_runtime_type() {
        let mut manifest = make_manifest(true, true);
        manifest.runtime.r#type = "service".into();
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        // `build_podman_run_args` is the synchronous gate we can test
        // without spawning podman — it validates runtime type and resolves
        // args. If the type gate still rejected "service", this would error.
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "vct-rl-reranker-acme-corp",
            "ghcr.io/hotak92/vct-rl-reranker:0.1.0",
            "podman",
            None,
        )
        .expect("service runtime must be accepted by hub after NEW-3.B");
        assert_eq!(args[0], "run");
    }

    /// NEW-3.B: manifest with `container_name_template=None` and
    /// `image_ref=None` synthesizes sensible defaults and reaches
    /// `build_podman_run_args` without a hard-fail "missing" error.
    #[test]
    fn hub_start_container_succeeds_with_synthesized_defaults() {
        let mut manifest = make_manifest(true, true);
        manifest.runtime.r#type = "service".into();
        // Remove explicitly-declared fields to exercise the synthesis path.
        manifest.runtime.container_name_template = None;
        manifest.runtime.image_ref = None;

        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);

        // Synthesize the way start_container_for_module now does.
        let name_template = manifest
            .runtime
            .resolve_container_name_template(&manifest.id);
        let container_name = resolve_container_name(&name_template, &project.slug)
            .expect("synthesized name must resolve");
        let image_template = manifest.runtime.resolve_image_ref(
            manifest
                .install
                .container
                .as_ref()
                .expect("container block present"),
            &manifest.version,
        );
        let image = resolve_image_ref(&image_template, &manifest, None)
            .expect("synthesized image must resolve");

        assert_eq!(
            container_name, "vct-rl-reranker-acme-corp",
            "synthesized container name must match module-id + project-slug"
        );
        assert_eq!(
            image, "ghcr.io/hotak92/vct-rl-reranker:0.1.0",
            "synthesized image must use install.container.image + manifest.version"
        );

        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            &container_name,
            &image,
            "podman",
            None,
        )
        .expect("build_podman_run_args must succeed with synthesized defaults");
        assert!(args.iter().any(|a| a == "vct-rl-reranker-acme-corp"));
    }

    // ─── NEW-3.E (v0.2.40, 2026-05-29): resume-on-boot path ──────────────
    //
    // These tests pin the four-branch gate behaviour of
    // `resume_containers_on_startup`. Real podman is NOT available in the
    // test environment, so tests assert on observable side-effects:
    // (a) which module_ids the ManifestResolver was asked to resolve (the
    //     resolver is called before the runtime-type gate, so it's an
    //     accurate witness of "what rows did the sweep visit"), and
    // (b) for NULL-container rows that DO pass the gate, the soft-fail
    //     path from real-podman invocation writes to
    //     `module_installs.last_error` (the NEW-3.C surfacing path).

    use std::sync::Arc;
    use std::sync::Mutex;

    /// Build an in-memory Db pre-populated with a single base-host project
    /// `proj-rs`. Returns `(db, project_id)`.
    fn open_db_with_resume_project() -> (Db, String) {
        open_db_with_resume_project_slug("rs-slug")
    }

    /// [`open_db_with_resume_project`] with an explicit project slug.
    fn open_db_with_resume_project_slug(slug: &str) -> (Db, String) {
        use rusqlite::params;
        let db = Db::open_in_memory().expect("DB");
        let pid = "proj-rs".to_string();
        let now = chrono::Utc::now().timestamp_millis();
        {
            let guard = db.lock();
            guard
                .execute(
                    "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                     VALUES (?1, 'rs', '/tmp/rs', 'base', ?2, ?3, ?3)",
                    params!["proj-rs", slug, now],
                )
                .expect("insert resume project");
        }
        (db, pid)
    }

    /// Host isolation for the hub resume tests that can reach a REAL
    /// `podman run` / `docker run`: the named-container branch of
    /// `resume_containers_on_startup_with_starter` calls
    /// `start_container_for_module` directly (only the NULL-container and
    /// global branches go through the injected starters), so on a host
    /// with a container engine and the cached fixture image the container
    /// really starts. Mirrors the launcher crate's
    /// `RealPodmanResumeFixture`.
    ///
    /// Before this fixture the test used the fixed slug `rs-slug`: the
    /// container `vct-rl-reranker-rs-slug` was host-global (two test
    /// processes raced on it) and nothing removed it, so on a Docker host
    /// it stayed up (restart policy `unless-stopped`) for hours after
    /// `cargo test`. Each fixture now gets a slug unique to this process
    /// and call, an RL port the OS just reported free, a scratch
    /// `VCT_STATE_DIR` (every `{VCT_DATA}` bind dir, the fixture logs
    /// mount included, lands inside it; the runtime pin env is cleared
    /// under the workspace env lock), and removal of its container on
    /// drop through the resolved runtime, on a failed assert too.
    struct RealContainerResumeFixture {
        db: Db,
        pid: String,
        slug: String,
        _state: vct_launcher_core::test_env::StateDirGuard,
    }

    impl RealContainerResumeFixture {
        fn new() -> Self {
            static NEXT: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
            let state = vct_launcher_core::test_env::state_dir_guard_with(&[
                ("VCT_CONTAINER_RUNTIME", None),
                ("VCT_TOOL_SEARCH_DIRS", None),
            ]);
            vct_launcher_core::services::runtime_verdict::invalidate();
            let n = NEXT.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let slug = format!("rs-{}-{}", std::process::id(), n);
            let (db, pid) = open_db_with_resume_project_slug(&slug);
            // Pin the RL port to one the OS just reported free, so the
            // `ensure_project_rl_port` random pick in the shared window
            // (where a real reranker container may listen) is never reached.
            let port = std::net::TcpListener::bind("127.0.0.1:0")
                .and_then(|l| l.local_addr())
                .map(|a| a.port())
                .expect("free loopback port");
            db.set_project_rl_port(&pid, port).expect("pin rl_port");
            Self {
                db,
                pid,
                slug,
                _state: state,
            }
        }

        /// The container name the fixture manifest's template resolves to.
        fn container_name(&self) -> String {
            format!("vct-rl-reranker-{}", self.slug)
        }
    }

    impl Drop for RealContainerResumeFixture {
        fn drop(&mut self) {
            // Through the runtime the hub's own resolver picks (docker on a
            // Docker-only host), then podman and docker by name. Runs before
            // `_state` drops, so the bind-mounted scratch dir outlives the
            // container.
            let install_root = vct_launcher_core::orchestrator_manifest::orchestrator_install_root();
            vct_launcher_core::test_containers::remove_test_container(
                &self.container_name(),
                install_root.as_deref(),
            );
        }
    }

    /// The resume fixture's logs-volume host template: under the fixture's
    /// scratch `VCT_STATE_DIR`, never the user's real
    /// `~/.claude/retrieval_rl_data` (which `make_manifest` mounts rw and a
    /// really-started container's `--log-path` would write into).
    const FIXTURE_RL_LOGS_HOST: &str = "{VCT_DATA}/retrieval_rl_data";

    /// Build a manifest with the supplied runtime type and install method.
    /// Reuses `make_manifest`'s container block so resolve_image_ref can
    /// synthesize a valid image ref. The logs volume is the FIXTURE host
    /// ([`FIXTURE_RL_LOGS_HOST`]): these manifests feed the resume tests,
    /// one of which can really start the container.
    fn make_manifest_for_gate(runtime_type: &str, method: InstallMethod) -> ModuleManifest {
        let mut m = make_manifest(true, true);
        m.runtime.r#type = runtime_type.into();
        m.install.method = method;
        let logs = m
            .runtime
            .volumes
            .iter_mut()
            .find(|v| v.container == "/data/logs")
            .expect("make_manifest declares the /data/logs volume");
        logs.host = FIXTURE_RL_LOGS_HOST.into();
        m
    }

    /// Hermetic resume starters: record every start request (`"project:<module>"`
    /// / `"global:<module>"`) and fail it like a machine without podman does.
    /// Every resume test uses these — calling the public
    /// `resume_containers_on_startup` from a test ran a REAL `podman run`
    /// (the global row under the production name `vct-rl-reranker`).
    fn recording_starters() -> (StartAfterInstall, StartGlobal, Arc<Mutex<Vec<String>>>) {
        let calls: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let pp_calls = Arc::clone(&calls);
        let per_project: StartAfterInstall = Box::new(move |manifest, _project, _db| {
            pp_calls
                .lock()
                .unwrap()
                .push(format!("project:{}", manifest.id));
            Box::pin(async move { Err("test stub: no real container start".to_string()) })
        });
        let g_calls = Arc::clone(&calls);
        let global: StartGlobal = Box::new(move |_manifest, module_id, _db| {
            g_calls.lock().unwrap().push(format!("global:{module_id}"));
            Box::pin(async move { Err("test stub: no real container start".to_string()) })
        });
        (per_project, global, calls)
    }

    /// Wrap a ManifestResolver in a tracker so tests can verify which
    /// module_ids the resume loop visited.
    fn tracking_resolver(
        manifests: std::collections::HashMap<String, ModuleManifest>,
    ) -> (ManifestResolver, Arc<Mutex<Vec<String>>>) {
        let visited = Arc::new(Mutex::new(Vec::<String>::new()));
        let visited_clone = Arc::clone(&visited);
        let resolver: ManifestResolver = Box::new(move |id: &str| {
            visited_clone.lock().unwrap().push(id.to_string());
            manifests.get(id).cloned()
        });
        (resolver, visited)
    }

    /// T1 (NEW-3.E): a `status='installed'` row with `container_name=NULL`
    /// AND a manifest declaring `runtime.type='service'` + `install.method=
    /// ContainerPull` PASSES the gate — the resolver is invoked AND the
    /// resume routes through `start_container_after_install`, which will
    /// fail (no real podman in tests) and surface the error to
    /// `module_installs.last_error` via NEW-3.C's set_module_last_error.
    /// This is the failure mode this branch fixes — pre-v0.2.40 the row
    /// was skipped entirely because `list_module_installs_with_containers`
    /// excluded NULL-container rows.
    ///
    /// v0.2.46 hermeticity fix: pinning behaviour on real
    /// `start_container_after_install` made this test environment-
    /// dependent (a host with podman + the RL Reranker image cached would
    /// SUCCEED the call and break the `last_error.is_some()` assertion).
    /// We now drive the NULL-container branch via the new
    /// `StartAfterInstall` injection and pass a stub that always returns
    /// `Err(...)`, so the assertion holds whether the test host has
    /// podman+image, docker, or neither. The branch logic under test
    /// (NEW-3.C's `set_module_last_error` write after a failed start) is
    /// unchanged — only the source of the failure switched from a real
    /// `podman run` shell-out to a deterministic in-process stub.
    #[test]
    fn resume_null_container_service_routes_through_start_after_install() {
        let rt = tokio::runtime::Runtime::new().expect("rt");
        rt.block_on(async {
            let (db, pid) = open_db_with_resume_project();

            // Insert the row — install completed but auto-start never
            // wrote a container_name (the v0.2.40 bug case).
            db.insert_module_install(
                "install-id-t1",
                &pid,
                "vct-rl-reranker",
                "0.2.7",
                "/tmp/vct-rl-reranker",
            )
            .expect("insert");
            db.set_module_status(&pid, "vct-rl-reranker", ModuleStatus::Installed, None)
                .expect("set installed");

            // Sanity: container_name is NULL.
            let row_before = db
                .get_module_install(&pid, "vct-rl-reranker")
                .unwrap()
                .unwrap();
            assert!(
                row_before.container_name.is_none(),
                "precondition: container_name must be NULL"
            );
            assert!(
                row_before.last_error.is_none(),
                "precondition: last_error must be NULL"
            );

            // service-runtime + ContainerPull → passes the gate.
            let mut manifests = std::collections::HashMap::new();
            manifests.insert(
                "vct-rl-reranker".to_string(),
                make_manifest_for_gate("service", InstallMethod::ContainerPull),
            );
            let (resolver, visited) = tracking_resolver(manifests);

            // Hermetic stub: simulate the failure mode the NEW-3.E NULL-
            // container branch is designed to surface. The error string
            // is propagated to `last_error` via NEW-3.C's
            // `set_module_last_error`. We do NOT call
            // `set_module_container_name` from here — the production
            // code only persists the name on Ok, so a failing stub
            // leaves `container_name=NULL`, matching what a real
            // `podman run` failure would do.
            let starter: StartAfterInstall = Box::new(|_manifest, _project, _db| {
                Box::pin(async move {
                    Err("test stub: container start unavailable".to_string())
                })
            });

            let (_, global, _) = recording_starters();
            resume_containers_on_startup_with_starter(&db, resolver, starter, global).await;

            // Resolver was invoked for our row.
            let visited_ids = visited.lock().unwrap().clone();
            assert!(
                visited_ids.contains(&"vct-rl-reranker".to_string()),
                "resume must call resolver for the NULL-container row, visited={:?}",
                visited_ids
            );

            // After the gate passed, start_container_after_install was
            // called and failed (no real podman). NEW-3.C path wrote
            // last_error.
            let row_after = db
                .get_module_install(&pid, "vct-rl-reranker")
                .unwrap()
                .unwrap();
            assert!(
                row_after.last_error.is_some(),
                "last_error must be set after start_container_after_install fails (NEW-3.C surface), row={:?}",
                row_after
            );
            // Status must remain Installed — the install itself
            // succeeded; only the post-boot start failed.
            assert_eq!(
                row_after.status,
                ModuleStatus::Installed,
                "status must remain Installed after resume-start failure"
            );
        });
    }

    /// T4 (NEW-3.E gate): a `status='installed'` row whose manifest
    /// declares a non-`container_pull` install method (e.g. GitClone) is
    /// SKIPPED before any container-start attempt. The resolver is
    /// invoked (it's called before the gate check), but no
    /// `last_error` is written and `start_container_*` is not reached.
    #[test]
    fn resume_non_container_pull_row_skipped_by_gate() {
        let rt = tokio::runtime::Runtime::new().expect("rt");
        rt.block_on(async {
            let (db, pid) = open_db_with_resume_project();

            db.insert_module_install(
                "install-id-t4",
                &pid,
                "git-installed-module",
                "0.1.0",
                "/tmp/git-installed-module",
            )
            .expect("insert");
            db.set_module_status(&pid, "git-installed-module", ModuleStatus::Installed, None)
                .expect("set installed");

            // service runtime but GitClone install — the gate must
            // reject this row (resume-on-boot is for container-pull
            // modules only).
            let mut manifests = std::collections::HashMap::new();
            manifests.insert(
                "git-installed-module".to_string(),
                make_manifest_for_gate("service", InstallMethod::GitClone),
            );
            let (resolver, visited) = tracking_resolver(manifests);

            let (per_project, global, _starts) = recording_starters();
            resume_containers_on_startup_with_starter(&db, resolver, per_project, global).await;

            // Resolver WAS invoked (it runs before the gate).
            let visited_ids = visited.lock().unwrap().clone();
            assert!(
                visited_ids.contains(&"git-installed-module".to_string()),
                "resolver must be invoked even for rows the gate rejects, visited={:?}",
                visited_ids
            );

            // No last_error — gate rejected, no podman invocation, no
            // failure path reached.
            let row_after = db
                .get_module_install(&pid, "git-installed-module")
                .unwrap()
                .unwrap();
            assert!(
                row_after.last_error.is_none(),
                "non-container_pull row must NOT trigger start path (no last_error), row={:?}",
                row_after
            );
        });
    }

    /// T2/T3 (NEW-3.E existing path): a `status='installed'` row with a
    /// PRE-PERSISTED `container_name` + a service-type ContainerPull
    /// manifest passes the gate and reaches the "named container" branch.
    ///
    /// **Branch contract** (post-V52-D):
    ///   * On `start_container_for_module` Err: `last_error` is NOT
    ///     written (diagnostic-log-only, unlike the NULL-container branch's
    ///     NEW-3.C surfacing).
    ///   * On `start_container_for_module` Ok: V52-D persists the
    ///     resolved container name back to DB IF it differs from the
    ///     pre-populated name, AND V52-W clears stale last_error.
    ///
    /// This fixture pre-populates `container_name` with the name the
    /// manifest template resolves to (`vct-rl-reranker-<fixture slug>`),
    /// which already matches the manifest's resolved template → V52-D
    /// finds no drift and the DB row stays untouched. (The drift-fix
    /// path is exercised in the launcher-side test
    /// `v0252_d_resume_named_container_drift_persists_resolved_name`.)
    /// The invariant pinned here is therefore "last_error stays None"
    /// across both Err and Ok regimes.
    #[test]
    fn resume_named_container_row_uses_existing_path_no_lasterror() {
        // This row reaches the REAL `start_container_for_module`: the
        // fixture isolates the host and removes the container on drop.
        let fx = RealContainerResumeFixture::new();
        let expected_name = fx.container_name();
        let rt = tokio::runtime::Runtime::new().expect("rt");
        rt.block_on(async {
            let (db, pid) = (&fx.db, fx.pid.clone());

            db.insert_module_install(
                "install-id-t23",
                &pid,
                "vct-rl-reranker",
                "0.2.7",
                "/tmp/vct-rl-reranker",
            )
            .expect("insert");
            db.set_module_status(&pid, "vct-rl-reranker", ModuleStatus::Installed, None)
                .expect("set installed");
            // Pre-populate container_name (the existing path's
            // precondition).
            db.set_module_container_name(&pid, "vct-rl-reranker", &expected_name)
                .expect("set container_name");

            let mut manifests = std::collections::HashMap::new();
            manifests.insert(
                "vct-rl-reranker".to_string(),
                make_manifest_for_gate("service", InstallMethod::ContainerPull),
            );
            let (resolver, visited) = tracking_resolver(manifests);

            let (per_project, global, _starts) = recording_starters();
            resume_containers_on_startup_with_starter(db, resolver, per_project, global).await;

            // Resolver was called.
            assert!(
                visited
                    .lock()
                    .unwrap()
                    .contains(&"vct-rl-reranker".to_string())
            );

            // Existing-path's failure-handler is eprintln-only — must
            // NOT call set_module_last_error. This pins that the NEW-3.E
            // refactor didn't cross-wire the named-container branch into
            // the NEW path's NEW-3.C surfacing.
            let row_after = db
                .get_module_install(&pid, "vct-rl-reranker")
                .unwrap()
                .unwrap();
            assert!(
                row_after.last_error.is_none(),
                "named-container existing-path failure must NOT write last_error (only the NULL-container NEW-3.E branch does), row={:?}",
                row_after
            );
            // container_name must remain set (we didn't overwrite it).
            assert_eq!(
                row_after.container_name.as_deref(),
                Some(expected_name.as_str()),
                "container_name must remain set"
            );
        });
    }

    /// T4-variant (gate): runtime.type='cli' rejected even when
    /// install.method=ContainerPull. The gate accepts only `container` |
    /// `service`. This protects against future schema additions where a
    /// container-pull-distributed CLI tool's manifest leaks into the
    /// resume sweep.
    #[test]
    fn resume_cli_runtime_skipped_by_gate() {
        let rt = tokio::runtime::Runtime::new().expect("rt");
        rt.block_on(async {
            let (db, pid) = open_db_with_resume_project();
            db.insert_module_install(
                "install-id-cli",
                &pid,
                "cli-only-module",
                "0.1.0",
                "/tmp/cli-only-module",
            )
            .expect("insert");
            db.set_module_status(&pid, "cli-only-module", ModuleStatus::Installed, None)
                .expect("set installed");

            let mut manifests = std::collections::HashMap::new();
            manifests.insert(
                "cli-only-module".to_string(),
                make_manifest_for_gate("cli", InstallMethod::ContainerPull),
            );
            let (resolver, _visited) = tracking_resolver(manifests);

            let (per_project, global, _starts) = recording_starters();
            resume_containers_on_startup_with_starter(&db, resolver, per_project, global).await;

            // Gate rejected → no last_error write.
            let row_after = db
                .get_module_install(&pid, "cli-only-module")
                .unwrap()
                .unwrap();
            assert!(
                row_after.last_error.is_none(),
                "cli-runtime row must NOT trigger start path, row={:?}",
                row_after
            );
        });
    }

    // ─── v0.2.47: variant-aware image-ref + dedup tests ────────────────

    /// v0.2.47 Bug-1 regression (hub side): variant-aware image ref
    /// flows end-to-end through `resolve_image_ref` with a
    /// `Some(GpuMode::Cuda)` parameter. Mirrors the launcher-side test
    /// `v0247_resolve_image_ref_cuda_variant_end_to_end` so both code
    /// paths are pinned independently — a regression in either crate's
    /// wiring of the shared core helper surfaces immediately.
    #[test]
    fn v0247_hub_resolve_image_ref_cuda_variant_end_to_end() {
        use vct_launcher_core::manifest::GpuImageVariants;
        let mut manifest = make_manifest(true, true);
        manifest.version = "0.2.8".into();
        manifest.runtime.gpu_image_variants = Some(GpuImageVariants {
            cpu: "{version}-cpu".into(),
            cuda: "{version}-cuda".into(),
            rocm: "{version}-rocm".into(),
        });
        let template = manifest.runtime.resolve_image_ref(
            manifest
                .install
                .container
                .as_ref()
                .expect("container block"),
            &manifest.version,
        );
        let image = resolve_image_ref(&template, &manifest, Some(GpuMode::Cuda)).expect("resolve");
        assert_eq!(image, "ghcr.io/hotak92/vct-rl-reranker:0.2.8-cuda");
    }

    /// v0.2.47 de-dup regression (hub side): assert that the hub and
    /// the launcher pull from the SAME
    /// `vct-launcher-core::services::container_runtime` module by
    /// comparing the constant `DEDUP_SENTINEL` re-exported through the
    /// local `pub use` block to the canonical value defined in core —
    /// they must be byte-identical.
    ///
    /// Paired with `v0247_helpers_have_one_source_of_truth` on the
    /// launcher side; both must pass to certify the de-duplication is
    /// real and not just two structurally-identical copies.
    #[test]
    fn v0247_hub_helpers_have_one_source_of_truth() {
        assert_eq!(
            DEDUP_SENTINEL,
            vct_launcher_core::services::container_runtime::DEDUP_SENTINEL,
            "module_supervisor::DEDUP_SENTINEL must equal the core constant — \
             a mismatch indicates accidental local-shadow re-introduction"
        );
    }

    // ─── v0.2.49 Phase 3: hub-side manifest resolver ───────────────────

    /// v0.2.49 Phase 3 helper: `VCT_STATE_DIR`-scoped guard used by the
    /// manifest-resolver tests below.
    struct VctStateDirGuard {
        _state: vct_launcher_core::test_env::StateDirGuard,
    }

    impl VctStateDirGuard {
        fn new() -> Self {
            // v0.2.92: the redirect is the shared `state_dir_guard()`, which
            // HOLDS `GLOBAL_ENV_MUTEX` for the whole life of this guard. The
            // previous code took a local lock, set the var, then immediately
            // `drop(_g)`-ed the lock — so the test body ran with the process-
            // wide var unprotected — and restored by UNSETTING when there was
            // no prior value, which destroyed any outer redirect.
            Self {
                _state: vct_launcher_core::test_env::state_dir_guard(),
            }
        }

        fn vct_root(&self) -> std::path::PathBuf {
            self._state.path().to_path_buf()
        }
    }

    /// Write a minimal valid manifest JSON to
    /// `<vct_root>/bundled_manifests/<module_id>.json`.
    fn write_manifest(vct_root: &std::path::Path, module_id: &str) {
        let dir = vct_root.join("bundled_manifests");
        std::fs::create_dir_all(&dir).expect("mkdir bundled_manifests");
        let path = dir.join(format!("{}.json", module_id));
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
                "install_dir": format!("/tmp/{}", module_id),
                "post_install": [],
                "container": {
                    "image": format!("ghcr.io/test/{}", module_id),
                    "tag_from_version": true,
                    "pull_token_endpoint": "https://example.invalid/x",
                    "pull_token_method": "POST",
                    "rotate_weights": false
                }
            },
            "secrets": [],
            "settings": [],
            "runtime": {
                "type": "container",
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
    }

    /// v0.2.49: `lookup_manifest_by_id` walks the on-disk catalog and
    /// returns the manifest whose `id` matches. Pins the production
    /// resolver wiring used by `server.rs` + `lifecycle_api::module_start`.
    #[test]
    fn v0249_lookup_manifest_by_id_finds_bundled() {
        let g = VctStateDirGuard::new();
        write_manifest(&g.vct_root(), "vct-test-module-49a");
        let m = lookup_manifest_by_id("vct-test-module-49a").expect("manifest must be found by id");
        assert_eq!(m.id, "vct-test-module-49a");
        assert_eq!(m.runtime.r#type, "container");
    }

    /// v0.2.49: `lookup_manifest_by_id` returns `None` for an
    /// unknown id (must not panic, must not pick a wrong manifest).
    #[test]
    fn v0249_lookup_manifest_by_id_returns_none_for_unknown() {
        let _g = VctStateDirGuard::new();
        // Empty catalog directory; nothing to find.
        assert!(
            lookup_manifest_by_id("vct-no-such-module").is_none(),
            "unknown module_id must return None"
        );
    }

    /// v0.2.49: `real_manifest_resolver()` is a thin closure-wrapping
    /// of `lookup_manifest_by_id`. Pins that both paths agree on the
    /// same lookup.
    #[test]
    fn v0249_real_manifest_resolver_matches_lookup_by_id() {
        let g = VctStateDirGuard::new();
        write_manifest(&g.vct_root(), "vct-test-module-49b");
        let resolver = real_manifest_resolver();
        let via_resolver = resolver("vct-test-module-49b").expect("resolver finds it");
        let via_lookup = lookup_manifest_by_id("vct-test-module-49b").expect("lookup finds it");
        assert_eq!(via_resolver.id, via_lookup.id);
        assert_eq!(via_resolver.runtime.r#type, via_lookup.runtime.r#type);
    }

    /// v0.2.49: pre_pull_with_auth_for_start signature parity — the
    /// supervisor's `start_container_for_module_with_gpu_mode` calls
    /// the shared core helper. We can't assert behaviour without a
    /// real podman, but we CAN assert the shared symbol is reachable
    /// from this crate (a refactor that accidentally removed the
    /// re-export OR renamed the function would fail compilation here).
    #[allow(dead_code)]
    fn _v0249_pre_pull_with_auth_for_start_reachable_from_hub() {
        async fn _typecheck(m: &ModuleManifest, r: &str, i: &str) -> Result<(), String> {
            vct_launcher_core::services::container_runtime::pre_pull_with_auth_for_start(m, r, i)
                .await
        }
        let _ = _typecheck;
    }

    // ─── v0.2.49 Stream A: global resume path ───────────────────────────

    /// Resume sweep handles a GLOBAL install row (project_id=NULL): the
    /// resolver is invoked, the gate passes (service + container_pull),
    /// and the global path is taken. Whether the start succeeds or fails
    /// depends on the test host's container runtime + cached image
    /// availability — assert only on the deterministic side effects
    /// (resolver invocation + no panic).
    ///
    /// Note: the manifest id MUST match the install row's module_id, or
    /// `make_manifest`'s hardcoded id leaks downstream. We use the fixture
    /// manifest's id ("vct-rl-reranker") for the install row.
    #[test]
    fn v0249_resume_global_install_row_invokes_resolver_for_global_path() {
        let rt = tokio::runtime::Runtime::new().expect("rt");
        rt.block_on(async {
            let db = Db::open_in_memory().expect("DB");

            db.insert_global_module_install(
                "install-id-global-1",
                "vct-rl-reranker",
                "0.2.10",
                "/tmp/vct-rl-reranker",
            )
            .expect("global insert");
            db.set_global_module_status("vct-rl-reranker", ModuleStatus::Installed, None)
                .expect("set global installed");

            let mut manifests = std::collections::HashMap::new();
            manifests.insert(
                "vct-rl-reranker".to_string(),
                make_manifest_for_gate("service", InstallMethod::ContainerPull),
            );
            let (resolver, visited) = tracking_resolver(manifests);

            // Smoke: resume must not panic on a global row.
            let (per_project, global, starts) = recording_starters();
            resume_containers_on_startup_with_starter(&db, resolver, per_project, global).await;

            // The global row reached the GLOBAL starter — injected, so no
            // real `podman run` under the production container name.
            assert_eq!(
                *starts.lock().unwrap(),
                vec!["global:vct-rl-reranker".to_string()],
                "a ContainerPull service global row must request exactly one global start"
            );

            // Resolver was invoked even for global rows.
            assert!(
                visited
                    .lock()
                    .unwrap()
                    .contains(&"vct-rl-reranker".to_string()),
                "resolver must be invoked for global rows too"
            );

            // The global row is still there (no DB corruption).
            let g_row = db
                .get_global_module_install("vct-rl-reranker")
                .expect("get global")
                .expect("global row exists");
            assert_eq!(g_row.module_id, "vct-rl-reranker");
            assert!(g_row.project_id.is_none(), "still NULL project_id");
        });
    }

    /// Resume sweep: a global row with `git_clone` install method is
    /// SKIPPED by the gate (same behaviour as per-project rows). The
    /// resolver IS still invoked (gate runs after resolution).
    #[test]
    fn v0249_resume_global_row_with_git_clone_skipped_by_gate() {
        let rt = tokio::runtime::Runtime::new().expect("rt");
        rt.block_on(async {
            let db = Db::open_in_memory().expect("DB");
            db.insert_global_module_install("install-g", "vct-rl-reranker", "0.2.10", "/tmp/x")
                .expect("insert global");
            db.set_global_module_status("vct-rl-reranker", ModuleStatus::Installed, None)
                .expect("installed");

            let mut manifests = std::collections::HashMap::new();
            manifests.insert(
                "vct-rl-reranker".to_string(),
                make_manifest_for_gate("service", InstallMethod::GitClone),
            );
            let (resolver, visited) = tracking_resolver(manifests);

            let (per_project, global, _starts) = recording_starters();
            resume_containers_on_startup_with_starter(&db, resolver, per_project, global).await;

            assert!(visited
                .lock()
                .unwrap()
                .contains(&"vct-rl-reranker".to_string()));

            // last_error must NOT be set — the gate rejected before reaching
            // the start path.
            let g_row = db
                .get_global_module_install("vct-rl-reranker")
                .unwrap()
                .unwrap();
            assert!(
                g_row.last_error.is_none(),
                "git_clone global row must NOT trigger start path (no last_error)"
            );
        });
    }

    // ─── v0.2.61 (Option H): new-helper regression tests ─────────────────

    // The v0.2.61 `resolve_hub_base_port` ladder tests moved with the helper
    // to `vct_launcher_core::services::hub_port::tests` (v0.2.97, lane T).

    /// module_spawn_lock: the SAME module_id returns the SAME Arc<Mutex>
    /// (so two callers serialize); DIFFERENT module_ids get distinct locks.
    #[tokio::test]
    async fn v0261_module_spawn_lock_serializes_same_module() {
        let a1 = module_spawn_lock("mod-serialize-test");
        let a2 = module_spawn_lock("mod-serialize-test");
        assert!(
            std::sync::Arc::ptr_eq(&a1, &a2),
            "same module_id must share one lock (so spawns serialize)"
        );
        // Holding a1 means a2.try_lock fails (they're the same mutex).
        let _held = a1.lock().await;
        assert!(
            a2.try_lock().is_err(),
            "second acquire of the same module lock must block"
        );

        // A different module gets an independent lock (no false serialization).
        let other = module_spawn_lock("mod-serialize-other");
        assert!(
            !std::sync::Arc::ptr_eq(&a1, &other),
            "distinct module_ids must NOT share a lock"
        );
        assert!(
            other.try_lock().is_ok(),
            "a different module's lock is free"
        );
    }

    /// resolve_registered: true only while a token is registered for the
    /// module; false before mint and after revoke (the C1 idempotency guard
    /// depends on this).
    #[test]
    fn v0261_resolve_registered_tracks_mint_and_revoke() {
        assert!(!crate::module_identity::resolve_registered("mod-reg-test"));
        let _tok = crate::module_identity::mint_and_register("mod-reg-test").expect("mint");
        assert!(crate::module_identity::resolve_registered("mod-reg-test"));
        crate::module_identity::revoke("mod-reg-test");
        assert!(!crate::module_identity::resolve_registered("mod-reg-test"));
    }

    /// B1-E: `should_deferred_remint` skips the deferred re-mint when the user
    /// stopped/uninstalled the module mid-defer (status Stopped/Broken or row
    /// gone), and proceeds when the row says the module should still be
    /// running — INCLUDING the `Running` case, since the deferred re-mint's
    /// whole purpose is to repair a still-running container holding a stale
    /// (401-ing) token.
    #[test]
    fn v0261_should_deferred_remint_skips_user_stopped_or_missing() {
        // Skip: user stopped it.
        assert!(
            !should_deferred_remint(Some(ModuleStatus::Stopped)),
            "Stopped row must NOT be resurrected"
        );
        // Skip: row deleted (uninstalled mid-defer).
        assert!(
            !should_deferred_remint(None),
            "missing row must NOT be resurrected"
        );
        // Skip: artifact gone — recovery is Reinstall, not re-mint.
        assert!(
            !should_deferred_remint(Some(ModuleStatus::Broken)),
            "Broken row must NOT be re-minted"
        );

        // Proceed: the module is supposed to be running.
        assert!(
            should_deferred_remint(Some(ModuleStatus::Installed)),
            "Installed row should re-mint"
        );
        assert!(
            should_deferred_remint(Some(ModuleStatus::Running)),
            "Running row should re-mint (stale-token repair is the whole point)"
        );
        assert!(
            should_deferred_remint(Some(ModuleStatus::Error)),
            "Error row should re-mint (recreate is the recovery action)"
        );
        assert!(
            should_deferred_remint(Some(ModuleStatus::Installing)),
            "Installing row should re-mint (transient; install expects it up next)"
        );
    }

    // ── v0.2.75 P1a: container→hub reachability verdict ───────────────

    /// v0.2.76 (A3): hub.bind absent (pre-v0.2.75 hub) → UNKNOWN, NOT a
    /// definitive FAIL. Informational message, no audit row (the caller
    /// writes the row only on `Failed`), regardless of the exec probe.
    #[test]
    fn reachability_unknown_when_bind_unrecorded() {
        let v = evaluate_hub_reachability(None, &ExecProbeOutcome::Reached);
        match v {
            ReachabilityVerdict::Unknown(note) => {
                assert!(note.contains("predates v0.2.75"), "note: {}", note);
                assert!(note.contains("cannot verify"), "note: {}", note);
                assert!(
                    note.contains("vct-hub --stop"),
                    "must carry the conditional restart hint: {}",
                    note
                );
            }
            other => panic!("absent hub.bind must be Unknown, got {:?}", other),
        }
    }

    /// Loopback-bound hub → definitive FAIL on every OS.
    #[test]
    fn reachability_fails_on_loopback_bind() {
        for probe in [
            ExecProbeOutcome::Reached,
            ExecProbeOutcome::ProberUnavailable,
        ] {
            match evaluate_hub_reachability(Some("127.0.0.1\n"), &probe) {
                ReachabilityVerdict::Failed(err) => {
                    assert!(err.contains("loopback-only"), "err: {}", err);
                }
                other => panic!("loopback bind must be Failed, got {:?}", other),
            }
        }
    }

    /// Widened bind: the in-container probe decides; a missing prober is
    /// a logged SKIP (Reached), a failed probe is a FAIL with guidance.
    #[test]
    fn reachability_widened_bind_follows_exec_probe() {
        assert!(matches!(
            evaluate_hub_reachability(Some("0.0.0.0"), &ExecProbeOutcome::Reached),
            ReachabilityVerdict::Reached(_)
        ));
        match evaluate_hub_reachability(Some("0.0.0.0"), &ExecProbeOutcome::ProberUnavailable) {
            ReachabilityVerdict::Reached(note) => {
                assert!(note.contains("skipped"), "note: {}", note);
            }
            other => panic!("missing prober is a skip, got {:?}", other),
        }
        match evaluate_hub_reachability(
            Some("0.0.0.0"),
            &ExecProbeOutcome::Failed("curl exited 7: connection refused".into()),
        ) {
            ReachabilityVerdict::Failed(err) => {
                assert!(err.contains("connection refused"), "err: {}", err);
            }
            other => panic!("failed probe must be Failed, got {:?}", other),
        }
    }
}
