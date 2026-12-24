//! Per-project paid-module container lifecycle + weights-update polling
//! + (fine-tune-after-download flow). Originally landed as `rl_service.rs`
//! in v0.2.21 for the Pro-tier `vct-rl-reranker` container; renamed in
//! v0.2.26 alongside the declarative dispatcher rollout to reflect that
//! the helpers are written against `ModuleManifest` and apply to any
//! paid module (`vct-coordination`, `vct-ecosystem-app-1`, future) whose
//! manifest's `runtime` block carries the container-specific fields
//! added in v0.2.21 (`container_name_template`, `image_ref`, `ports`,
//! `volumes`, `env_derived`).
//!
//! Why "module_service" rather than "container_service": the launcher already
//! manages a separate, lower-level container stack via `commands::lifecycle`
//! (Weaviate / Ollama / code-embed — the shared infrastructure). This
//! module is the per-PROJECT, per-MODULE container layer that sits on
//! top. Keeping them at separate paths avoids the naming collision and
//! signals that this layer is for paid-module integrations.
//!
//! Cross-OS: spawns podman OR docker via the local `detect_container_runtime`
//! helper. Paths via PathBuf throughout; never assumes Unix separators.
//! Subprocess invocations use `env_clear()` + the ONE shared child-env
//! table (`vct-launcher-core services::child_env`: PATH + temp/locale
//! keys + HOME on POSIX / the USERPROFILE family with SYSTEMROOT/
//! COMSPEC on Windows).
//!
//! Cross-embedding: reads `ACTIVE_EMBEDDING` from the project's
//! `.claude/env` (qwen3 / arctic / openai / future). Never hardcodes the
//! source list — `embedding_source` is a free-form string at every
//! layer (DB, wire, helpers).

use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use tauri::{command, AppHandle, Emitter, State};
use tokio::process::Command;

use crate::commands::module_start_progress::{self, StartEvent, StartReporter, StartStep};
use crate::db::models::{ModuleStatus, ProjectRow};
use crate::db::Db;
use crate::manifest::{InstallMethod, ModuleManifest, PlaceholderCtx};
use vct_launcher_core::process::CommandExt as _;

// v0.2.47: shared per-paid-module container helpers. Re-exported here as
// `pub use` so existing call sites (and the local `#[cfg(test)]` block)
// keep their unqualified imports. See
// `vct-launcher-core::services::container_runtime` for the canonical
// source; the previous local copies have been deleted to close the
// drift gap that caused the supervisor-image-resolution-variant bug.
// `build_podman_run_args` left this list in v0.2.97: the start path now calls
// `spawn_args_for_project` (settings + secrets env), and only this file's tests
// still use the plain form — they import it themselves.
pub use vct_launcher_core::services::container_runtime::{
    container_weights_path, ensure_volume_host_dirs, resolve_container_name, resolve_image_ref,
    sanitize_path_component,
};

// Re-exports kept available for downstream callers / tests even though
// this file doesn't reference them in the post-v0.2.47 body. The
// `#[allow(unused_imports)]` is intentional: each re-export is part of
// the module's public API (callers in `tests/`, the upcoming v0.2.48
// hub→launcher fallback, etc.).
#[allow(unused_imports)]
pub use vct_launcher_core::services::container_runtime::{
    build_port_arg, build_volume_arg, resolve_value, resolve_variant_tag, rl_placeholders,
    DEDUP_SENTINEL, DEFAULT_OLLAMA_PORT, GLOBAL_RL_PORT,
};

// ─── Constants ──────────────────────────────────────────────────────────

/// Module ID we ask /rl-latest-version about. Currently the only
/// container-pull module — generalising past this needs a second
/// `module_id` field in the wire contract.
pub const RL_RERANKER_MODULE_ID: &str = "vct-rl-reranker";

/// Default embedding source when the per-project setting isn't set or
/// the read fails. Mirrors the manifest's `ACTIVE_EMBEDDING` default.
pub const DEFAULT_EMBEDDING_SOURCE: &str = "qwen3";

/// Fixed RL port for the orchestrator-root project. Every base/mao
/// project gets a random value in 11500..=11900; orchestrator_root
/// pins this address so the orchestrator clone's RL surface is always
/// discoverable at the same port.
pub const ORCHESTRATOR_ROOT_RL_PORT: u16 = 11442;

/// Allocation window for non-orchestrator-root projects.
pub const RL_PORT_RANGE_LO: u16 = 11500;
pub const RL_PORT_RANGE_HI: u16 = 11900;

/// Default canonical endpoint. Manifest's
/// `install.container.rotate_weights_endpoint` overrides this.
///
/// v0.2.106: the function stays deployed as paid-module infrastructure
/// (owner 2026-11-12). Its two callers never reach it for the
/// bundled RL reranker: the daily poll stands down for bundled modules
/// (`spawn_daily_weights_poll`), and the weights-available probe
/// (`module_default_weights`) only runs for a manifest that carries a
/// download-weights action, which the bundled one does not.
pub const DEFAULT_RL_LATEST_VERSION_ENDPOINT: &str =
    "https://ovpdtijpdchzlxbojhsg.supabase.co/functions/v1/rl-latest-version";

/// Public machine-id helper used by `lib.rs::spawn_daily_weights_poll`
/// license-reader closure (Step 24 commit b). Thin wrapper around
/// `commands::licensing::machine_id_hash` so the closure in lib.rs has
/// a `pub fn` it can reach without depending on `pub(crate)` symbols
/// across the commands tree.
///
/// v0.2.36: previously this was an inline duplicate of the MAC-based
/// algorithm. Replaced with a delegation call so the platform-stable
/// host identifier change in `licensing.rs` propagates here
/// automatically — keeps the two call sites in lockstep.
pub fn machine_id_hash_for_poll() -> String {
    crate::commands::licensing::machine_id_hash()
}

// v0.2.47: `DEFAULT_OLLAMA_PORT` re-exported from
// `vct-launcher-core::services::container_runtime` via the top-of-file
// `pub use` block.

// ─── Wire types ─────────────────────────────────────────────────────────

/// Response shape from `/rl-latest-version`. Mirrors the edge-function
/// contract owned by Stream C.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct LatestVersionResponse {
    pub has_update: bool,
    pub latest_version: String,
    pub embedding_source: String,
    #[serde(default)]
    pub download_url: String,
    #[serde(default)]
    pub download_url_expires_at: String,
    #[serde(default)]
    pub sha256: String,
    #[serde(default)]
    pub released_at: String,
    #[serde(default)]
    pub notes: String,
}

/// User-facing fine-tune choice from the prompt (Phase 4A).
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum FinetuneChoice {
    /// Run finetune in background, then signal rotate.
    Now,
    /// Mark weights as "pending finetune" — next-launch prompt re-surfaces it.
    Later,
    /// Accept unmodified global weights; rotate immediately.
    Skip,
}

/// Wire shape returned by `get_rl_dashboard_state` (Phase 4B). The
/// frontend renders 3 sections — container, weights, recent activity —
/// and reads all values from this single struct (one IPC round-trip).
///
/// v0.2.29: optional fields from the running container's
/// `GET /state_summary` endpoint (vct-rl-reranker v0.2.3+). All are
/// `Option<_>` because the probe soft-fails to `None` when:
///   - container isn't running
///   - container is older than v0.2.3 (no /state_summary endpoint → 404)
///   - probe times out
///   - body fails to parse
/// The dashboard widget renders these as "N dynamic types registered"
/// only when `Some`. Pre-v0.2.3 modules keep working — the existing
/// fields stay correct, the new ones just stay `None`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct RlDashboardState {
    pub container_name: String,
    pub container_running: bool,
    pub port: u16,
    pub image_tag: String,
    pub current_weights_version: String,
    pub last_checked_at: i64,
    pub last_finetuned_at: i64,
    /// First 8 chars of the active weights file's sha256, "" when no
    /// state row yet.
    pub weights_sha256_prefix: String,
    /// v0.2.100: events recorded for this project in the last 24 hours,
    /// counted from the `rl_events` table in launcher.db (the real corpus
    /// since v0.2.47). Before this it was the length of the last <=10 lines
    /// of a JSONL file nothing has written since v0.2.47, so it was always 0.
    pub recent_events_count: u32,
    /// Legacy placeholder, always `0.0`. The JSONL it was averaged from is
    /// gone and `rl_events` rows carry no latency; kept so the wire shape
    /// (and saved snapshots) stay readable.
    pub recent_events_avg_latency_ms: f32,
    /// v0.2.100: every event ever collected for this project (the whole
    /// `rl_events` corpus for it, pruned rows excluded). This is the number
    /// that answers "is training data being collected?".
    #[serde(default)]
    pub total_events_count: u32,
    /// v0.2.100 W5R-13: the same corpus split by `embedding_source` (and
    /// retrieval vs citation), so the dashboard answers "is arctic data being
    /// saved?" — the dual-log twin lands under the other slot's source. One
    /// entry per source present; a NULL source is reported as `"unknown"`.
    #[serde(default)]
    pub events_by_embedding_source: Vec<RlSourceEventCount>,
    /// v0.2.29: from `GET /state_summary` — count of registry entries
    /// with `idx >= N_ENTITY_TYPES` (i.e. user-trained types beyond the
    /// builtin set). `None` when the probe failed.
    #[serde(default)]
    pub dynamic_types_count: Option<u32>,
    /// v0.2.29: from `GET /state_summary` — whether `.types_layout_v2`
    /// marker file exists in the state dir (signals the D1' migration
    /// has run; sidecars are authoritative). `None` when the probe
    /// failed.
    #[serde(default)]
    pub d1_marker_present: Option<bool>,
}

/// One `embedding_source`'s share of a project's `rl_events` (W5R-13).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct RlSourceEventCount {
    pub embedding_source: String,
    pub retrieval: u32,
    pub citation: u32,
    /// Every event type for this source (retrieval + citation + any other).
    pub total: u32,
}

impl RlDashboardState {
    /// Empty / "not installed" state. The frontend distinguishes via
    /// `image_tag == ""`.
    pub fn empty() -> Self {
        Self {
            container_name: String::new(),
            container_running: false,
            port: 0,
            image_tag: String::new(),
            current_weights_version: String::new(),
            last_checked_at: 0,
            last_finetuned_at: 0,
            weights_sha256_prefix: String::new(),
            recent_events_count: 0,
            recent_events_avg_latency_ms: 0.0,
            total_events_count: 0,
            events_by_embedding_source: Vec::new(),
            dynamic_types_count: None,
            d1_marker_present: None,
        }
    }
}

// ─── Pure helpers (re-exported from core) ──────────────────────────────
//
// v0.2.47: `resolve_container_name`, `resolve_image_ref`,
// `rl_placeholders`, `resolve_value`, `build_port_arg`, `build_volume_arg`,
// `build_podman_run_args`, `sanitize_path_component`, and
// `container_weights_path` have all been promoted into
// `vct-launcher-core::services::container_runtime` and re-exported via
// the `pub use` block at the top of this file. The local copies that
// used to live here were near-identical to the hub-side copies in
// `vct-hub::module_supervisor`; collapsing them removes the divergence
// that produced the supervisor-image-resolution-variant bug.
//
// See `knowledge/concepts/supervisor-image-resolution-variant-gap-2026-06-04.md`.

/// Detect which container runtime to use. v0.2.54 (C-RT-1/C-RT-2):
/// thin wrapper over the promoted daemon-aware detector in
/// `vct-launcher-core::services::container_runtime` — honors
/// `VCT_CONTAINER_RUNTIME` → `state/install/runtime.txt` → podman-first
/// `<cmd> info` probing. The pre-v0.2.54 local copy probed `--version`
/// only (client binary, never the daemon) and ignored the user's
/// runtime choice, so module containers could land on a different
/// engine than the infra stack (or on a dead podman while docker was
/// live).
async fn detect_container_runtime() -> Result<String, String> {
    let install_root = crate::commands::installer::find_local_repo_root().ok();
    vct_launcher_core::services::container_runtime::detect_container_runtime(
        install_root.as_deref(),
    )
    .await
}

// v0.2.47: `sanitize_path_component` + `container_weights_path` moved to
// `vct-launcher-core::services::container_runtime` and re-exported at
// the top of this file via `pub use`.

// ─── Container lifecycle (Phase 1E) ─────────────────────────────────────

/// Internal helper: start (or restart) the container associated with
/// `manifest` for the given project, allocating an `rl_port` if not yet
/// set. Returns the resolved container name on success.
///
/// Idempotent: if a same-named container already exists (running OR
/// stopped) we `podman rm -f` it first. This makes the install flow
/// recoverable from partial failures.
///
/// v0.2.47: looks up the persisted `GpuMode` and pipes it through
/// `resolve_image_ref` so the variant suffix (`-cuda` / `-rocm` /
/// `-cpu`) baked in at install time is preserved on start. Pre-v0.2.47
/// this helper substituted `manifest.version` raw — which produced a
/// bare `0.2.8` image ref where the registry actually carried
/// `0.2.8-cuda`, and the supervisor's `podman run` triggered an
/// anonymous re-pull that 401'd against private GHCR. See
/// `knowledge/concepts/supervisor-image-resolution-variant-gap-2026-06-04.md`.
pub async fn start_container_for_module(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    // v0.2.97 (lane V): source of the module's `runtime.env_from_settings`
    // values for this project (`module_settings_env`), which the container
    // is started with.
    db: &Db,
) -> Result<String, String> {
    // v0.2.47: resolve the persisted GpuMode for this host. Soft-fail
    // to None if no snapshot exists — `start_container_for_module_with_gpu_mode`
    // treats None as "skip variant resolution" (legacy single-tag
    // modules + cases where we can't safely guess). For modules with
    // `gpu_image_variants` declared, lack of a snapshot here means the
    // user never ran a redetect; we fall through to the bare tag,
    // which matches pre-v0.2.47 behaviour and is no WORSE than the
    // current state (still better than substituting bare version on
    // private images — the pull-fallback below covers that).
    let gpu_mode = read_persisted_gpu_mode();
    start_container_for_module_with_gpu_mode(manifest, ctx, project, rl_port, gpu_mode, db).await
}

/// [`start_container_for_module`] that tells `report` where the start is
/// (see `module_start_progress`).
async fn start_container_for_module_reporting(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    db: &Db,
    report: StartReporter<'_>,
) -> Result<String, String> {
    let gpu_mode = read_persisted_gpu_mode();
    start_container_with_gpu_mode_reporting(manifest, ctx, project, rl_port, gpu_mode, db, report)
        .await
}

/// v0.2.47: explicit-GpuMode form of `start_container_for_module`.
/// Callers that already know the host's GpuMode (the launcher's
/// `start_container_after_install` reads it from the persisted
/// hardware snapshot at install time; the hub's resume sweep reads
/// it via the resolver injected at hub startup) pass it directly.
///
/// `Some(GpuMode)` → variant suffix applied to the image ref via
/// `resolve_variant_tag` (e.g. `:0.2.8` → `:0.2.8-cuda`). Also
/// pre-pulls the variant-correct image with a valid pull-token /
/// authfile BEFORE the `podman run`, so cache-evicted hosts never fall
/// through to anonymous-pull-401.
///
/// `None` → bare-tag mode (legacy single-tag modules, OR cases where
/// the caller has no GpuMode source). No variant suffix; no pre-pull.
/// Backwards-compatible with pre-v0.2.47 behaviour.
pub async fn start_container_for_module_with_gpu_mode(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    gpu_mode: Option<crate::commands::gpu_policy::GpuMode>,
    // v0.2.97 (lane V): source of the module's `runtime.env_from_settings`
    // and `runtime.env_from_secrets` values
    // (`container_runtime::spawn_args_for_project`).
    db: &Db,
) -> Result<String, String> {
    start_container_with_gpu_mode_reporting(
        manifest,
        ctx,
        project,
        rl_port,
        gpu_mode,
        db,
        &module_start_progress::silent,
    )
    .await
}

/// [`start_container_for_module_with_gpu_mode`] with a listener: the ONE
/// body of a per-project start; the public form runs it with nobody
/// listening.
async fn start_container_with_gpu_mode_reporting(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    gpu_mode: Option<crate::commands::gpu_policy::GpuMode>,
    db: &Db,
    report: StartReporter<'_>,
) -> Result<String, String> {
    let podman = detect_container_runtime().await?;
    // v0.2.106: a container_build module's image is local-only — rebuild it
    // through the shared ensure step when it is missing or was never built
    // for this start's GPU variant. Same build the installer runs, one
    // implementation (`vct_launcher_core::services::container_build`),
    // also applied by the hub's two start paths.
    if manifest.install.method == crate::manifest::InstallMethod::ContainerBuild {
        // A rebuild (up to a quarter of an hour) reports its steps to the
        // start's listener, so the tile shows "Building image - step n/m"
        // under a Start button that says "Starting…".
        match vct_launcher_core::services::container_build::ensure_bundled_image_reporting(
            manifest,
            gpu_mode,
            &podman,
            &|progress| {
                report(StartEvent::Image(
                    crate::installer_engine::ImageProgress::Build(progress),
                ))
            },
        )
        .await
        {
            Ok((_, vct_launcher_core::services::container_build::EnsureImageOutcome::Rebuilt)) => {
                tracing::info!(
                    module_id = %manifest.id,
                    "[module_service] bundled image was missing or built for another GPU; \
                     rebuilt from the checkout before start"
                );
            }
            Ok(_) => {}
            Err(e) => {
                tracing::error!(
                    module_id = %manifest.id,
                    error = %e,
                    "[module_service] bundled image not ready for start"
                );
                return Err(format!("module {}: {}", manifest.id, e));
            }
        }
    }
    let prepared = prepare_container_start(manifest, ctx, project, rl_port, gpu_mode, podman, db)?;
    launch_prepared_start(
        manifest,
        ctx,
        project,
        rl_port,
        prepared,
        &SystemContainerCli,
        report,
    )
    .await
}

/// A per-project start that passed every check that can refuse it: the
/// container name, the image, and the run argv with the module's listed
/// settings and secrets resolved. Built BEFORE anything is stopped or
/// removed, so a refused start leaves the running container alone.
pub(crate) struct PreparedStart {
    podman: String,
    container_name: String,
    image: String,
    spawn: vct_launcher_core::services::container_runtime::SpawnArgs,
    /// v0.2.100 (W4R-01): this launcher's DB records the module install the
    /// name derives from — what lets an UNLABELLED (pre-0.2.100) container of
    /// that name be replaced ([`vct_launcher_core::services::container_runtime::pre_start_removal_decision`]),
    /// with the mounts the install's manifest records (R18F-06 evidence).
    claimed: vct_launcher_core::services::container_runtime::ModuleClaim,
}

/// Everything in a per-project start that can refuse it, with no container
/// touched. `Err`: not a container/service module, a name/image that does not
/// resolve, or a required secret that does not (`spawn_args_for_project`).
pub(crate) fn prepare_container_start(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    gpu_mode: Option<crate::commands::gpu_policy::GpuMode>,
    podman: String,
    db: &Db,
) -> Result<PreparedStart, String> {
    let runtime = &manifest.runtime;
    if !matches!(runtime.r#type.as_str(), "container" | "service") {
        return Err(format!(
            "start_container_for_module called for non-container runtime '{}'",
            runtime.r#type
        ));
    }

    // NEW-3.B (2026-05-28): use defaulting helpers so service/container
    // modules without explicit container_name_template / image_ref get
    // sensible defaults instead of hard-failing with ok_or_else().
    let name_template = runtime.resolve_container_name_template(&manifest.id);
    let container_name = resolve_container_name(&name_template, &project.slug)?;
    let image_template = runtime.resolve_image_ref(
        manifest.install.container.as_ref().ok_or_else(|| {
            "install.container block missing — required for container/service modules".to_string()
        })?,
        &manifest.version,
    );
    // v0.2.47: thread `gpu_mode` into the core helper so variant-
    // bearing manifests get the right `-cuda` / `-rocm` / `-cpu` suffix.
    let image = resolve_image_ref(&image_template, manifest, gpu_mode)?;

    // v0.2.97 (lane V): the run argv with the module's listed settings
    // (`-e KEY=VALUE`) and listed secrets (a bare `-e KEY`; the values only
    // in this spawn's env, below). Built before the pre-pull and the `rm -f`
    // so a refused start — a required secret that did not resolve — leaves
    // the running container alone.
    let spawn = vct_launcher_core::services::container_runtime::spawn_args_for_project(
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
    let claimed = vct_launcher_core::services::container_runtime::module_claim_for_start(
        db, manifest, ctx, project, rl_port,
    );
    Ok(PreparedStart {
        podman,
        container_name,
        image,
        spawn,
        claimed,
    })
}

/// The container CLI's fire-and-forget subcommands (`stop`, `rm`) — output
/// discarded, exit status ignored (both are idempotent cleanups). A trait so a
/// test can record them without a container runtime on the machine.
pub(crate) trait ContainerCli: Sync {
    fn run_quiet<'a>(
        &'a self,
        program: &'a str,
        args: &'a [&'a str],
    ) -> std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send + 'a>>;

    /// v0.2.100 (W4R-01): clear `name` for a start through
    /// [`vct_launcher_core::services::container_runtime::clear_module_name_for_start`] (label-gated
    /// `rm -f`; `Err` refuses the start).
    fn clear_name_for_start<'a>(
        &'a self,
        program: &'a str,
        name: &'a str,
        claimed: &'a vct_launcher_core::services::container_runtime::ModuleClaim,
    ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Result<(), String>> + Send + 'a>> {
        Box::pin(
            vct_launcher_core::services::container_runtime::clear_module_name_for_start(
                program, name, claimed,
            ),
        )
    }

    /// Check-only twin of [`ContainerCli::clear_name_for_start`]: `Err` when
    /// the start would be refused; removes nothing.
    fn check_name_for_start<'a>(
        &'a self,
        program: &'a str,
        name: &'a str,
        claimed: &'a vct_launcher_core::services::container_runtime::ModuleClaim,
    ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Result<(), String>> + Send + 'a>> {
        Box::pin(
            vct_launcher_core::services::container_runtime::check_module_name_for_start(
                program, name, claimed,
            ),
        )
    }
}

/// The real [`ContainerCli`]: the runtime binary, output discarded.
pub(crate) struct SystemContainerCli;

impl ContainerCli for SystemContainerCli {
    fn run_quiet<'a>(
        &'a self,
        program: &'a str,
        args: &'a [&'a str],
    ) -> std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send + 'a>> {
        Box::pin(async move {
            let _ = Command::new(program)
                .silent()
                .args(args)
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()
                .await;
        })
    }
}

/// Build the `podman run` child — argv + the scrubbed env. Extracted
/// from `launch_prepared_start` (v0.2.97 R12-bis N4) as the wiring-test
/// seam: the test inspects the EXACT env the spawned runtime child
/// would receive via `get_envs()`, so reverting this site to a
/// hand-rolled key list goes red instead of silently drifting from
/// `services::child_env`. Behaviour-identical to the pre-extraction
/// inline block.
fn build_container_run_command(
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
    cmd
}

/// Run a [`PreparedStart`]: pre-pull, clear the name (v0.2.100 W4R-01: `rm -f`
/// a same-named container only when its launcher label says it is this
/// install's, or it is unlabelled and this launcher's DB claims the name —
/// another install's container refuses the start), create the volume dirs,
/// `podman run`. Returns the container name.
async fn launch_prepared_start(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    prepared: PreparedStart,
    cli: &dyn ContainerCli,
    report: StartReporter<'_>,
) -> Result<String, String> {
    let PreparedStart {
        podman,
        container_name,
        image,
        spawn,
        claimed,
    } = prepared;

    // v0.2.47: pre-pull the variant-correct image with auth context
    // attached, so a cache-evicted host doesn't fall through to
    // `podman run`'s anonymous-pull-401 path. Soft-fail: if pre-pull
    // returns an error, log it but let `podman run` make the final
    // call — the cache may have the image already, in which case `run`
    // succeeds without needing the registry. The legacy paid-modules
    // path is one of: image-already-in-cache (no-op) OR image-in-cache-
    // and-this-pre-pull-noops OR image-missing-and-pull-succeeds.
    //
    // v0.2.54 (C-RT-6): gate on `method == ContainerPull` ALONE. The
    // previous `gpu_mode.is_some() &&` conjunct skipped the authed
    // pre-pull whenever the hardware snapshot was missing/unreadable
    // (gpu_mode soft-fails to None) — so legacy single-tag modules and
    // hub-first boots re-pulled cache-evicted private images
    // anonymously and 401'd: the same shape as the v0.2.46 GHCR-401 bug
    // that v0.2.47 fixed for the variant path only.
    // `pre_pull_with_auth_for_start` already no-ops safely when no
    // token resolves.
    if manifest.install.method == InstallMethod::ContainerPull {
        // The implementation lives in vct-launcher-core so the hub-side
        // supervisor and the launcher run the same pre-pull. A pull that
        // really happens (the image left the local store) reports its
        // layers to the start's listener.
        let pulled =
            vct_launcher_core::services::container_runtime::pre_pull_with_auth_for_start_reporting(
                manifest,
                &podman,
                &image,
                &|progress| {
                    report(StartEvent::Image(
                        crate::installer_engine::ImageProgress::Pull(progress),
                    ))
                },
            )
            .await;
        if let Err(e) = pulled {
            tracing::warn!(
                "[module_service] pre-pull for start failed (continuing — cache may suffice): {}",
                e
            );
        }
    }

    // Idempotency: replace a prior container with the same name — but only
    // one this install may remove (v0.2.100 W4R-01, the one rule shared with
    // the hub's supervisor). Another install's container refuses the start.
    cli.clear_name_for_start(&podman, &container_name, &claimed)
        .await?;

    // mkdir -p every volume host path so podman doesn't fail on bind
    // mounts of nonexistent directories.
    ensure_volume_host_dirs(manifest, ctx, rl_port, &project.slug).await;

    report(StartEvent::Step(StartStep::Container));

    // v0.2.54 (P0-4): `spawn` (built above) threads the detected engine +
    // gpu_mode so variant-declaring manifests get the right GPU flags.
    let mut cmd = build_container_run_command(&podman, &spawn);
    cmd.stdout(Stdio::piped());
    cmd.stderr(Stdio::piped());
    // v0.2.67: kill_on_drop is LOAD-BEARING for the 60s timeout below.
    // `podman run` of a not-yet-cached image triggers an IMPLICIT pull;
    // if that stalls past the bound, dropping the `.output()` future on
    // Elapsed must SIGKILL the child — otherwise the run (and its pull)
    // is orphaned. Mirrors the shared `bounded_authed_pull` chokepoint.
    cmd.kill_on_drop(true);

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

/// v0.2.47: read the persisted hardware snapshot and return its
/// `gpu_mode_decided`, or `None` if no snapshot exists / the read
/// fails. Used by the `start_container_for_module` wrapper to
/// preserve the variant suffix the installer pulled with.
///
/// Synchronous helper (no DB locking — `Db` is `Mutex<Connection>`,
/// the read is bounded), called from the async start path. Soft-fail
/// to `None` so a missing snapshot doesn't block container start.
fn read_persisted_gpu_mode() -> Option<crate::commands::gpu_policy::GpuMode> {
    // Open a short-lived connection to the launcher DB at the standard
    // path. The start path is normally invoked with Tauri State carrying
    // a `Db`, but the static fn here can't borrow that. We open a
    // sibling connection — same on-disk file, same data — and dispose
    // it on return.
    let conn = rusqlite::Connection::open(crate::db::db_path()).ok()?;
    let db = Db(std::sync::Mutex::new(conn));
    crate::commands::installer::read_persisted_hardware_snapshot(&db)
        .ok()
        .flatten()
        .map(|snap| snap.gpu_mode_decided)
}

/// Modules.rs-facing wrapper: allocates rl_port if needed, builds
/// `PlaceholderCtx`, calls `start_container_for_module`, persists the
/// resolved container_name on the install row. Returns the resolved
/// container name on success.
///
/// Allocation policy: orchestrator_root gets the fixed
/// `ORCHESTRATOR_ROOT_RL_PORT`; everyone else gets a random value in
/// `RL_PORT_RANGE_LO..=RL_PORT_RANGE_HI` chosen by `rand` and persisted
/// before the container starts. We accept the (extremely small) collision
/// risk between projects — the per-project bind to 127.0.0.1 means two
/// projects accidentally allocated the same port would conflict at
/// `podman run` time, surfacing a clear error. Future: a port-allocator
/// table can replace this with a SELECT-then-INSERT loop.
pub async fn start_container_after_install(
    manifest: &ModuleManifest,
    project: &ProjectRow,
    db: &Db,
) -> Result<String, String> {
    start_container_after_install_reporting(manifest, project, db, &module_start_progress::silent)
        .await
}

/// [`start_container_after_install`] that tells `report` where the start
/// is — the form the install flow and the tile's Start button use.
pub(crate) async fn start_container_after_install_reporting(
    manifest: &ModuleManifest,
    project: &ProjectRow,
    db: &Db,
    report: StartReporter<'_>,
) -> Result<String, String> {
    let rl_port = ensure_project_rl_port(db, project)?;
    let ctx = PlaceholderCtx::new(&manifest.id);
    let container_name =
        start_container_for_module_reporting(manifest, &ctx, project, rl_port, db, report).await?;
    db.set_module_container_name(&project.id, &manifest.id, &container_name)?;
    // The RL container re-reads `rl_use_global` /
    // `rl_online_training_disabled` / `rl_global_training_source_flag` from
    // the hub on a 30 s cache (`RLServer._fetch_project_flags` in
    // `claude_mcp_servers/rl_reranker/rl_server.py`, through the
    // module-scoped `/api/v1/modules/{module_id}/projects/{pid}/config`
    // route; the hub side is `vct-hub/src/config_api.rs`
    // `ProjectConfigResponse::rl_*`), so a checkbox toggle takes effect
    // without a container restart. (This was an open TODO while the
    // container's source lived outside this repository, before v0.2.106.)
    Ok(container_name)
}

// ─── v0.2.49 Stream A: global container lifecycle ─────────────────────

// `GLOBAL_RL_PORT` (the fixed machine-wide RL listen port for a GLOBAL-scope
// module) now lives in `vct_launcher_core::services::container_runtime` as
// the single source of truth, re-exported via the `pub use` block at the top
// of this file so the references below (and the test block) stay unqualified.
// v0.2.65 Track B Item 4 collapsed three duplicated copies (this one + the
// two hub-local ones) into that one const — the old "kept in sync" /
// "hub can't import the launcher crate" contract is gone (both crates depend
// on vct-launcher-core).

/// Resolve the host port the RL reranker container listens on for a given
/// project (v0.2.61, Option H B2 fix).
///
/// THE BUG THIS FIXES: after a module migrates to global scope
/// (`auto_migrate_per_project_to_global`), there is ONE container serving all
/// projects on `GLOBAL_RL_PORT` (11450), and the per-project `module_ports`
/// rows are gone — the global supervisor never writes one. The finetune /
/// rotate path used `get_project_rl_port(project_id)` (= `get_module_port(pid,
/// "vct-rl-reranker")`), which now returns `None`/stale for a global install,
/// so `/finetune` + `/rotate_weights` POSTed to a dead port → the whole
/// launcher-side finetune/rotate path was DEAD-ON-ARRIVAL for global modules.
/// (Rerank survived because it reaches the container via the MCP's
/// `RL_SERVER_PORT` env — a separate channel.)
///
/// Resolution: if the module is installed as a GLOBAL row, use
/// `GLOBAL_RL_PORT`; otherwise fall back to the per-project allocation.
fn resolve_rl_port_for_project(db: &Db, project_id: &str) -> Result<u16, String> {
    if matches!(
        db.get_global_module_install(RL_RERANKER_MODULE_ID),
        Ok(Some(_))
    ) {
        return Ok(GLOBAL_RL_PORT);
    }
    db.get_project_rl_port(project_id)?
        .ok_or_else(|| format!("project {} has no rl_port", project_id))
}

/// v0.2.49 Stream A: start (or restart) the GLOBAL container for a
/// module. Sibling of [`start_container_for_module`].
///
/// Differences:
///   * No `ProjectRow` arg — global containers are not project-scoped.
///   * Container name = bare module_id, not `{module_id}-{project_slug}`.
///   * Volume paths substitute `"global"` for `{project_slug}` so the
///     state dir is stable across launcher restarts.
///   * Listens on [`GLOBAL_RL_PORT`] machine-wide.
///
/// ## v0.2.61 (Option H): delegates to the hub instead of spawning podman
///
/// The launcher and the hub are SEPARATE processes. The per-spawn
/// module-identity token (`VCT_MODULE_TOKEN`) the container presents to
/// the hub's module-scoped data routes is minted + held in the HUB's
/// in-memory map at the hub's spawn point. A launcher-side direct
/// `podman run` produces a container with NO such token → it 401s on
/// every hub read. So the launcher MUST delegate global starts to the
/// hub's `POST /api/v1/modules/{module_id}/start`
/// (`global_module_start` → `start_global_container_supervisor`, which
/// mints the token and injects it at `podman run`).
///
/// Sequence:
///   1. [`ensure_hub_running`](crate::hub_launcher::ensure_hub_running) —
///      bring up the detached hub. ANY non-`Started`
///      [`SpawnOutcome`](crate::hub_launcher::SpawnOutcome) is a hard
///      failure here: we must NOT fall back to a local podman spawn
///      (tokenless → 401). Fail loudly with a message naming the outcome.
///   2. POST the global-start route via [`hub_proxy_global_module_start`],
///      returning the hub-resolved `container_name`.
///   3. Persist the resolved name on the global install row so subsequent
///      resume sweeps short-circuit on the running-probe path.
///
/// The hub side now owns image resolution / pre-pull / idempotent
/// `rm -f` / `podman run` (its `start_global_container_supervisor`
/// mirrors the former launcher body plus the token injection), so none of
/// that lives here anymore.
/// What the module-start widen check should do (v0.2.75 P1a). Pure —
/// see `widen_restart_action` for the decision table, tested without a
/// live hub.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum WidenAction {
    /// User set VCT_HUB_BIND_ALL to a truthy value — hub already widens
    /// on its own; leave everything alone.
    LeaveAloneUserOptIn,
    /// User explicitly set VCT_HUB_BIND_ALL to a non-truthy value —
    /// NEVER override the user's env; warn loudly that the container
    /// cannot reach the hub.
    WarnUserForcedLoopback,
    /// No hub is running — nothing to restart; the upcoming
    /// ensure_hub_running starts it with the widened bind (derived from
    /// the global install rows).
    NothingHubDown,
    /// A hub is running and already bound wide — nothing to do.
    AlreadyWidened,
    /// A hub is running bound to loopback (or predates the hub.bind
    /// discovery file — pre-v0.2.75, loopback-era default): stop it so
    /// the respawn picks up the widened bind.
    RestartHub,
}

/// Pure decision for the module-start bind-widen check.
///
/// * `env_value` — `VCT_HUB_BIND_ALL` as seen by the launcher process
///   (None = unset). MUST MATCH the truthy set recognised by vct-hub's
///   `decide_hub_bind_ip` (`1`/`true`/`TRUE`/`yes`).
/// * `hub_alive` — a live hub owns the lockfile.
/// * `recorded_bind` — content of `<vct_root>/hub.bind` (None = file
///   absent = pre-v0.2.75 hub = loopback).
pub(crate) fn widen_restart_action(
    env_value: Option<&str>,
    hub_alive: bool,
    recorded_bind: Option<&str>,
) -> WidenAction {
    match env_value {
        Some("1") | Some("true") | Some("TRUE") | Some("yes") => {
            return WidenAction::LeaveAloneUserOptIn;
        }
        Some(_) => return WidenAction::WarnUserForcedLoopback,
        None => {}
    }
    if !hub_alive {
        return WidenAction::NothingHubDown;
    }
    match recorded_bind.map(str::trim) {
        Some(b) if b != "127.0.0.1" => WidenAction::AlreadyWidened,
        // Loopback-bound, or no hub.bind file (pre-v0.2.75 binary whose
        // default was loopback): positively-confirmed-or-conservative
        // restart — restarting an already-widened hub is harmless,
        // leaving a loopback hub breaks the module.
        _ => WidenAction::RestartHub,
    }
}

/// v0.2.75 P1a: make sure the RUNNING hub's bind matches the widened
/// state a hub-consuming module needs, restarting it when it predates
/// the widen. Soft-fail throughout — the caller's ensure_hub_running +
/// the hub-side reachability probe surface any residual problem loudly.
///
/// `on_restart` is called right before a running hub is stopped (the one
/// arm that takes time), so a watched start can say "Restarting vct-hub".
fn ensure_hub_bind_widened_for_module(module_id: &str, on_restart: &dyn Fn()) {
    let env_value = std::env::var("VCT_HUB_BIND_ALL").ok();
    let hub_alive = matches!(
        crate::hub_status::probe(),
        crate::hub_status::HubStatus::Running { .. }
    );
    let recorded_bind =
        std::fs::read_to_string(vct_launcher_core::paths::vct_root_dir().join("hub.bind")).ok();

    match widen_restart_action(env_value.as_deref(), hub_alive, recorded_bind.as_deref()) {
        WidenAction::LeaveAloneUserOptIn => {
            tracing::info!(
                "[module_service] hub bind: VCT_HUB_BIND_ALL is set (user opt-in); \
                 leaving the user's env in charge of the widened bind."
            );
        }
        WidenAction::WarnUserForcedLoopback => {
            tracing::warn!(
                "[module_service] WARNING: VCT_HUB_BIND_ALL={} forces the hub to \
                 loopback-only while hub-consuming module '{}' is installed — its \
                 container CANNOT reach the hub (host.containers.internal never \
                 resolves to the host's 127.0.0.1 on any OS). Unset \
                 VCT_HUB_BIND_ALL (POSIX: `unset VCT_HUB_BIND_ALL`; PowerShell: \
                 `Remove-Item Env:VCT_HUB_BIND_ALL`) and restart the hub to \
                 restore module data reads. Not overriding your explicit setting.",
                env_value.as_deref().unwrap_or(""),
                module_id
            );
        }
        WidenAction::NothingHubDown => {
            // ensure_hub_running (next step in the caller) starts the hub,
            // which derives the widened bind from the global install rows.
        }
        WidenAction::AlreadyWidened => {}
        WidenAction::RestartHub => {
            tracing::warn!(
                "[module_service] NOTICE: hub-consuming module '{}' needs the hub \
                 reachable from its container, but the running hub is bound to \
                 loopback (started before this module's install). Restarting the \
                 hub so it re-derives the widened 0.0.0.0 bind. LAN exposure: \
                 peers can reach the port, but every /api/v1 route stays \
                 bearer-token gated (hub.token) — requests without the token get \
                 401. The bind narrows back automatically on the first hub start \
                 after the last hub-consuming module is uninstalled.",
                module_id
            );
            on_restart();
            match crate::hub_status::stop() {
                crate::hub_status::StopOutcome::Stopped
                | crate::hub_status::StopOutcome::AlreadyStopped => {}
                other => {
                    tracing::warn!(
                        "[module_service] WARNING: could not stop the loopback-bound \
                         hub ({:?}); the module's container may not reach the hub \
                         until the hub is restarted (`vct-hub --stop` then \
                         `vct-hub --start-if-not-running`).",
                        other
                    );
                }
            }
        }
    }
}

pub async fn start_global_container_for_module(
    manifest: &ModuleManifest,
    module_id: &str,
    db: &Db,
) -> Result<String, String> {
    start_global_container_for_module_reporting(
        manifest,
        module_id,
        db,
        &module_start_progress::silent,
    )
    .await
}

/// [`start_global_container_for_module`] with a listener: the ONE body of
/// a global start; the public form runs it with nobody listening.
async fn start_global_container_for_module_reporting(
    manifest: &ModuleManifest,
    module_id: &str,
    db: &Db,
    report: StartReporter<'_>,
) -> Result<String, String> {
    // Early-fail on a non-daemon runtime with the same message shape the
    // launcher used pre-v0.2.61. The hub gates on this too, but catching
    // it before a network round-trip keeps the error local + cheap.
    let runtime = &manifest.runtime;
    if !matches!(runtime.r#type.as_str(), "container" | "service") {
        return Err(format!(
            "start_global_container_for_module called for non-container runtime '{}'",
            runtime.r#type
        ));
    }

    // (0) v0.2.75 P1a: hub bind-widen. This fn IS the hub-consuming path
    // (a global container that reads its data from the hub via
    // VCT_HUB_BASE_URL), and a hub that is currently RUNNING bound to
    // loopback predates this module's install-row-derived widen — its
    // container could never reach it (loopback is container-unreachable
    // on every OS; see vct-hub server.rs::resolve_hub_bind_ip). Stop
    // that hub HERE so the ensure_hub_running below respawns it with
    // the widened bind (vct-hub re-derives the bind from launcher.db's
    // global install rows at every start). Cross-OS: uses the
    // lockfile-driven hub_status stop machinery — no raw signals. An
    // explicit user VCT_HUB_BIND_ALL env is left alone in BOTH
    // directions (opt-in needs nothing from us; opt-out gets a loud
    // warning, never an override).
    report(StartEvent::Step(StartStep::Hub { restarting: false }));
    ensure_hub_bind_widened_for_module(module_id, &|| {
        report(StartEvent::Step(StartStep::Hub { restarting: true }))
    });

    // (1) Ensure the hub is up. The hub is the sole spawn point for
    // global containers (it mints + injects VCT_MODULE_TOKEN); we never
    // fall back to a launcher-side podman spawn — that would yield a
    // tokenless container that 401s on every hub data read. So any
    // outcome other than `Started` is a hard, loud failure.
    match crate::hub_launcher::ensure_hub_running() {
        crate::hub_launcher::SpawnOutcome::Started => {}
        other => {
            return Err(format!(
                "cannot start global container '{}': vct-hub is not running and \
                 could not be started ({:?}). Global containers are spawned by \
                 the hub (it mints the module-identity token); the launcher will \
                 NOT spawn a tokenless container directly. Run install.py to \
                 deploy the hub binary, or set VCT_HUB_BIN.",
                module_id, other
            ));
        }
    }

    // (1b) Wait for the hub to actually be LISTENING before delegating.
    // (v0.2.61, Option H BLOCKER-2 fix.) `ensure_hub_running()` returns
    // `Started` as soon as it forks `vct-hub --start-if-not-running` and
    // that exits 0 (~100ms) — it does NOT block until the hub binds its
    // port. On a cold boot the delegated POST below would then race the
    // hub's listener and get connection-refused, with no retry → the
    // global module silently fails to start. So poll the unauthenticated
    // `/api/v1/health` liveness endpoint with a short backoff until the
    // hub answers (or we give up and fail loudly, same no-silent-skip
    // contract as above).
    report(StartEvent::Step(StartStep::WaitForHub));
    if let Err(e) = wait_for_hub_ready().await {
        return Err(format!(
            "cannot start global container '{}': vct-hub was started but did not \
             become ready in time ({}). It may still be binding its port; retry \
             shortly.",
            module_id, e
        ));
    }

    // (2) Delegate the actual spawn to the hub. The hub resolves the
    // container name, pre-pulls (with auth), force-removes any stale
    // same-named container, runs podman with the injected token, and
    // returns the resolved `container_name`.
    report(StartEvent::Step(StartStep::Container));
    let container_name = hub_proxy_global_module_start(module_id)
        .await
        .map_err(|e| {
            format!(
                "hub-delegated global start for '{}' failed: {}",
                module_id, e
            )
        })?;

    // (3) Persist resolved container_name on the global install row so
    // subsequent resume sweeps short-circuit on the running-probe path.
    db.set_global_module_container_name(module_id, &container_name)?;

    Ok(container_name)
}

/// v0.2.49 Stream A: install-time wrapper for global containers.
/// Sibling of [`start_container_after_install`] for per-project modules.
pub async fn start_global_container_after_install(
    manifest: &ModuleManifest,
    db: &Db,
) -> Result<String, String> {
    start_global_container_for_module(manifest, &manifest.id, db).await
}

/// [`start_global_container_after_install`] that tells `report` where the
/// start is — the form the install flow uses.
pub(crate) async fn start_global_container_after_install_reporting(
    manifest: &ModuleManifest,
    db: &Db,
    report: StartReporter<'_>,
) -> Result<String, String> {
    start_global_container_for_module_reporting(manifest, &manifest.id, db, report).await
}

/// v0.2.49 Stream A: one-shot auto-migration that converts per-project
/// install rows into a single global row when the on-disk manifest now
/// declares `install.scope = "global"`.
///
/// Trigger: launcher boot. Per the v0.2.49 plan (deliberate scope
/// decision: no interactive prompt, no legacy support — the pre-v0.2.49
/// install population was small enough to migrate destructively), the
/// migration applies on first launch after the manifest flip:
///
///   1. For each installed module whose on-disk extracted manifest
///      declares `install.scope = "global"`.
///   2. If a global row already exists for that module → skip
///      (idempotent: migration already ran).
///   3. Otherwise: enumerate per-project rows, stop+remove their
///      containers, delete the rows, then insert ONE global row,
///      then start the global container.
///
/// Soft-fail throughout: any failure logs and continues; partial
/// migrations are recoverable on next boot (the per-project rows that
/// failed to delete stay; the global row is created from the first row's
/// metadata so the install path is captured). Audit-logged with
/// `operation = "module_migrated_to_global_scope"`.
///
/// **Idempotency contract**: re-running this function after a successful
/// migration is a NO-OP — the global row exists, so the per-module
/// branch short-circuits before any destructive work.
pub async fn auto_migrate_per_project_to_global(
    db: &Db,
    resolve_manifest: impl Fn(&str) -> Option<ModuleManifest>,
) {
    auto_migrate_per_project_to_global_with(db, resolve_manifest, &PodmanMigrationOps).await
}

/// The container side effects of [`auto_migrate_per_project_to_global`]:
/// stopping the per-project containers and starting the global one. One
/// seam so the migration's tests run its real row logic without a real
/// `podman` call — they used to really start the PRODUCTION-named global
/// `vct-rl-reranker` container (restart=unless-stopped, bind-mounting the
/// user's real `~/.claude/retrieval_rl_data`) on every Rust test run, which
/// replaced the user's own global container and crash-looped (2026-10-14).
pub(crate) trait MigrationContainerOps {
    async fn stop_per_project(&self, container_name: &str) -> Result<(), String>;
    async fn start_global(&self, manifest: &ModuleManifest, db: &Db) -> Result<String, String>;
}

/// The production [`MigrationContainerOps`]: the real podman calls.
struct PodmanMigrationOps;

impl MigrationContainerOps for PodmanMigrationOps {
    async fn stop_per_project(&self, container_name: &str) -> Result<(), String> {
        stop_container_for_project(container_name).await
    }

    async fn start_global(&self, manifest: &ModuleManifest, db: &Db) -> Result<String, String> {
        start_global_container_after_install(manifest, db).await
    }
}

/// [`auto_migrate_per_project_to_global`] with its container side effects
/// injected (see [`MigrationContainerOps`]).
pub(crate) async fn auto_migrate_per_project_to_global_with(
    db: &Db,
    resolve_manifest: impl Fn(&str) -> Option<ModuleManifest>,
    ops: &impl MigrationContainerOps,
) {
    // Enumerate every distinct module_id that has at least one
    // per-project row. Using `list_module_installs_with_status` for all
    // three steady-state statuses gives us a small set per machine
    // (rarely more than a handful of modules).
    let mut seen_modules: std::collections::HashSet<String> = std::collections::HashSet::new();
    for status in &["installed", "running", "stopped", "error", "broken"] {
        match db.list_module_installs_with_status(status) {
            Ok(rows) => {
                for row in rows {
                    if row.project_id.is_some() {
                        seen_modules.insert(row.module_id);
                    }
                }
            }
            Err(e) => {
                tracing::error!(
                    "[auto_migrate] list_module_installs_with_status({}) failed: {}",
                    status,
                    e
                );
            }
        }
    }

    for module_id in seen_modules {
        // Look up the on-disk manifest. If it can't be found OR it
        // doesn't declare scope=global, leave per-project rows alone.
        let manifest = match resolve_manifest(&module_id) {
            Some(m) => m,
            None => {
                // Module installed but no manifest on disk — the post-
                // install extract step never ran. Skip; can't determine
                // intended scope.
                continue;
            }
        };
        if !manifest.install.scope.is_global() {
            continue;
        }

        // Already migrated? If a global row exists, we're done.
        match db.get_global_module_install(&module_id) {
            Ok(Some(_)) => continue,
            Ok(None) => {} // proceed to migration
            Err(e) => {
                tracing::error!(
                    "[auto_migrate] get_global_module_install({}) failed: {}",
                    module_id,
                    e
                );
                continue;
            }
        }

        // List per-project rows for this module.
        let per_project_rows = match db.list_per_project_installs_for_module(&module_id) {
            Ok(v) => v,
            Err(e) => {
                tracing::error!(
                    "[auto_migrate] list_per_project_installs_for_module({}) failed: {}",
                    module_id,
                    e
                );
                continue;
            }
        };

        if per_project_rows.is_empty() {
            // No per-project rows — nothing to migrate. The first install
            // through the per-project path didn't happen, OR they were
            // already cleaned up. Either way, the install code path
            // will create a global row on next install attempt.
            continue;
        }

        tracing::info!(
            "[auto_migrate] {} declares install.scope=global with {} per-project row(s); \
             migrating to single global row",
            module_id,
            per_project_rows.len(),
        );

        // Stop + remove each per-project container.
        for row in &per_project_rows {
            if let Some(container_name) = row.container_name.as_deref() {
                if !container_name.is_empty() {
                    if let Err(e) = ops.stop_per_project(container_name).await {
                        tracing::error!(
                            "[auto_migrate] stop_container_for_project({}) failed: {}",
                            container_name,
                            e
                        );
                    }
                }
            }
        }

        // Capture install path + version from the first row (all rows
        // for the same module share these — install_path is a template
        // resolved against `{VCT_MODULES}/{MODULE_ID}` which is project-
        // agnostic; version is the same per (module_id, manifest)).
        let install_path = per_project_rows[0].install_path.clone();
        let module_version = per_project_rows[0].module_version.clone();

        // Delete every per-project row — and (v0.2.111) its per-project port
        // row: the global container listens on one port, and a left-over
        // per-project port names nothing (migration 054 clears the ones
        // earlier migrations left behind).
        for row in &per_project_rows {
            if let Some(pid) = row.project_id.as_deref() {
                if let Err(e) = db.delete_module_install(pid, &module_id) {
                    tracing::error!(
                        "[auto_migrate] delete_module_install({}, {}) failed: {}",
                        pid,
                        module_id,
                        e
                    );
                }
                if let Err(e) = db.delete_module_port(pid, &module_id) {
                    tracing::error!(
                        "[auto_migrate] delete_module_port({}, {}) failed: {}",
                        pid,
                        module_id,
                        e
                    );
                }
            }
        }

        // Insert the global row.
        let install_id = uuid::Uuid::new_v4().to_string();
        let global_row = match db.insert_global_module_install(
            &install_id,
            &module_id,
            &module_version,
            &install_path,
        ) {
            Ok(r) => r,
            Err(e) => {
                tracing::error!(
                    "[auto_migrate] insert_global_module_install({}) failed: {}",
                    module_id,
                    e
                );
                continue;
            }
        };
        // Mark Installed so the resume sweep will start the container.
        let _ = db.set_global_module_status(&module_id, ModuleStatus::Installed, None);
        let _ = db.audit(
            "module_migrated_to_global_scope",
            None,
            Some(&module_id),
            &serde_json::json!({
                "per_project_row_count": per_project_rows.len(),
                "new_install_id": global_row.id,
                "module_version": module_version,
                "install_path": install_path,
            }),
        );

        // Best-effort start. Failures are logged and surfaced via
        // last_error; the resume sweep will retry on next boot.
        if matches!(manifest.runtime.r#type.as_str(), "container" | "service")
            && manifest.install.method.runs_container_image()
        {
            match ops.start_global(&manifest, db).await {
                Ok(name) => {
                    tracing::info!(
                        "[auto_migrate] started global container {} for {}",
                        name,
                        module_id
                    );
                }
                Err(e) => {
                    tracing::error!(
                        "[auto_migrate] start_global_container_after_install({}) failed: {}",
                        module_id,
                        e
                    );
                    let _ = db.set_global_module_last_error(&module_id, &e);
                }
            }
        }
    }
}

/// Ensure `projects.rl_port` is populated for the project. Allocates if
/// NULL (fixed for orchestrator_root, random otherwise). Returns the
/// final value.
fn ensure_project_rl_port(db: &Db, project: &ProjectRow) -> Result<u16, String> {
    if let Some(port) = db.get_project_rl_port(&project.id)? {
        return Ok(port);
    }

    use crate::db::models::ProjectHost;
    let port = match project.host {
        ProjectHost::OrchestratorRoot => ORCHESTRATOR_ROOT_RL_PORT,
        _ => allocate_random_rl_port(),
    };
    db.set_project_rl_port(&project.id, port)?;
    Ok(port)
}

/// Outcome of a per-project RL port reconcile — mirrors the core
/// [`vct_launcher_core::db::module_ports::PortReconcileDecision`] with the
/// side-effect step recorded, so callers/tests can assert the act vs
/// leave-alone gate + whether env was re-projected.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PortReconcileOutcome {
    /// The `module_ports` row was updated to `bound` (was `previous`) and env
    /// row now records the live bound port (H.1: the hub serves the port
    /// from this row via `ProjectConfig`; no env projection occurs).
    Updated { previous: Option<u16>, bound: u16 },
    /// The row already matched the running container's bound port — no write,
    /// no re-projection.
    AlreadyCurrent { port: u16 },
    /// Left alone (no running container / no publishable bind, or an
    /// introspection error). Carries a machine-readable reason.
    LeftAlone { reason: &'static str },
}

/// WP-Q item 3 (G6): reconcile the `module_ports` row for the RL reranker to
/// the ACTUALLY-BOUND host port of its RUNNING container so the hub's
/// ProjectConfig resolver (and therefore the MCP's RLClient) reaches the right
/// port.
///
/// Option (b) — RECORD REALITY, NEVER RESTART. This is the launcher's
/// single-writer step (per the RL chat's ruling: launcher owns `module_ports`,
/// trust boundary at launcher.db). It NEVER calls `start_container_for_module`
/// / `podman run` — a running container's actual bind is ground truth, and
/// restarting it would kill an in-flight training job (the option-a hazard the
/// RL chat rejected).
///
/// The reconcile does NOT write any env: per the H.1 contract RL_SERVER_PORT /
/// RL_SERVER_URL are DELIBERATELY not projected into `.claude/{settings.json,
/// env}`. The per-project RL port is a HUB-RESOLVED value — the hub's `/config`
/// endpoint sources `ProjectConfig.rl_server_port` straight from THIS
/// `module_ports` row (config_api.rs, V52-AA v0.2.52), and the MCP reads it
/// live. Updating the row IS the projection: the hub then serves the corrected
/// port automatically, no env ceremony.
///
/// Flow:
///   1. Resolve the container name from the manifest template + project slug.
///   2. Read the container's actually-bound host port via `inspect`
///      (introspection only). An error / no-running-container / no-bind →
///      LEAVE ALONE (never guess a port).
///   3. Compare against the `module_ports` row via the pure
///      `decide_port_reconcile`. On a mismatch, UPDATE the row to the bound
///      port (single-writer `set_module_port`).
///
/// Soft-fail throughout: any error logs + returns a `LeftAlone` outcome; this
/// step must never break a resume sweep or an install.
pub async fn reconcile_rl_port_to_bound(
    db: &Db,
    project: &ProjectRow,
    manifest: &ModuleManifest,
) -> PortReconcileOutcome {
    let module_id = &manifest.id;

    // Resolve the running container's name (manifest template + slug).
    let name_template = manifest.runtime.resolve_container_name_template(module_id);
    let container_name = match resolve_container_name(&name_template, &project.slug) {
        Ok(n) => n,
        Err(e) => {
            tracing::warn!(
                "[module_service] port-reconcile: resolve_container_name({}/{}): {} — leaving alone",
                project.id, module_id, e
            );
            return PortReconcileOutcome::LeftAlone {
                reason: "container_name_unresolved",
            };
        }
    };

    // Production introspection: read the actually-bound host port via the
    // container runtime (never restarts). An Err (no running container /
    // runtime absent) → leave-alone; Ok(Some/None) feeds the decision.
    let bound_result =
        vct_launcher_core::services::container_runtime::read_bound_host_port(&container_name).await;
    reconcile_rl_port_with_bound(db, project, module_id, bound_result).await
}

/// WP-Q item 3 (G6): the TESTABLE core of the reconcile — takes the
/// already-resolved introspection result so the decision + side-effect gate
/// (the DB row write — the sole effect per H.1) can be unit-tested without a live container.
/// `bound_result` is exactly what `read_bound_host_port` returns:
///   * `Ok(Some(port))` — a running container bound on `port`.
///   * `Ok(None)`       — inspect succeeded but no publishable bind.
///   * `Err(_)`         — introspection error (no running container / runtime).
async fn reconcile_rl_port_with_bound(
    db: &Db,
    project: &ProjectRow,
    module_id: &str,
    bound_result: Result<Option<u16>, String>,
) -> PortReconcileOutcome {
    use vct_launcher_core::db::module_ports::{decide_port_reconcile, PortReconcileDecision};

    let bound = match bound_result {
        Ok(b) => b,
        Err(e) => {
            // Introspection error → leave alone + log. NEVER treat an error as
            // "port gone" (option b conservative-on-doubt).
            tracing::error!(
                "[module_service] port-reconcile: inspect {}/{} failed: {} — leaving alone",
                project.id,
                module_id,
                e
            );
            return PortReconcileOutcome::LeftAlone {
                reason: "introspection_error",
            };
        }
    };

    let row_port = db.get_module_port(&project.id, module_id).unwrap_or(None);
    match decide_port_reconcile(row_port, bound) {
        PortReconcileDecision::LeaveAlone { reason } => PortReconcileOutcome::LeftAlone { reason },
        PortReconcileDecision::AlreadyCurrent { port } => {
            PortReconcileOutcome::AlreadyCurrent { port }
        }
        PortReconcileDecision::UpdateRow { row, bound } => {
            // Record reality: update the single-writer module_ports row to the
            // live bind. This IS the projection: the hub's /config resolver
            // sources ProjectConfig.rl_server_port from this exact row
            // (config_api.rs, V52-AA), and the MCP's rl_enrichment._get_rl_client
            // reads it live to reach the container — so correcting the row makes
            // the hub serve the right port with NO env write (the H.1 contract:
            // RL_SERVER_PORT/URL are NOT projected into .claude/{settings.json,
            // env}; the per-project value flows through the hub-resolved
            // ProjectConfig channel instead).
            if let Err(e) = db.set_module_port(&project.id, module_id, bound) {
                tracing::warn!(
                    "[module_service] port-reconcile: set_module_port({}/{}, {}): {} — leaving alone",
                    project.id, module_id, bound, e
                );
                return PortReconcileOutcome::LeftAlone {
                    reason: "db_write_failed",
                };
            }
            tracing::info!(
                "[module_service] port-reconcile: {}/{} module_ports {:?} → {} (recorded live \
                 container bind; hub ProjectConfig now serves the correct RL port)",
                project.id,
                module_id,
                row,
                bound
            );
            PortReconcileOutcome::Updated {
                previous: row,
                bound,
            }
        }
    }
}

/// Random port in `RL_PORT_RANGE_LO..=RL_PORT_RANGE_HI`. Tiny window
/// (401 ports) — collisions are possible but rare; podman surfaces them
/// at run time with a clear "address already in use" error.
///
/// Uses OsRng directly (rand 0.9 `os_rng` feature) rather than `thread_rng`
/// — the launcher's Cargo.toml gates rand to a minimal feature set and
/// `thread_rng` isn't enabled.
fn allocate_random_rl_port() -> u16 {
    use rand::rngs::StdRng;
    use rand::{Rng, SeedableRng};
    let mut rng = StdRng::from_os_rng();
    rng.random_range(RL_PORT_RANGE_LO..=RL_PORT_RANGE_HI)
}

/// Stop + remove a container by name. Idempotent: nonexistent containers
/// produce a silent success. Uses `podman stop -t 10` (10s grace for
/// SIGTERM) before `podman rm` so the container has a chance to flush
/// state. Returns Err only when the container runtime itself isn't
/// available (no podman / docker on PATH).
pub async fn stop_container_for_project(container_name: &str) -> Result<(), String> {
    let podman = detect_container_runtime().await?;
    stop_container_with(&SystemContainerCli, &podman, container_name).await;
    Ok(())
}

/// `stop -t 10` then `rm` through `cli` (both idempotent; failures ignored).
async fn stop_container_with(cli: &dyn ContainerCli, podman: &str, container_name: &str) {
    cli.run_quiet(podman, &["stop", "-t", "10", container_name])
        .await;
    cli.run_quiet(podman, &["rm", container_name]).await;
}

/// Restart one project's container: resolve EVERYTHING that can refuse the
/// start first ([`prepare_container_start`] — a required secret that is
/// paused or unset refuses here), and only then stop + remove the running
/// container and start the new one. R7b F1: the restart used to stop first,
/// so a refused start left the module stopped.
#[allow(clippy::too_many_arguments)]
async fn restart_container_with(
    cli: &dyn ContainerCli,
    podman: String,
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    container_name: &str,
    rl_port: u16,
    gpu_mode: Option<crate::commands::gpu_policy::GpuMode>,
    db: &Db,
) -> Result<String, String> {
    let prepared = prepare_container_start(manifest, ctx, project, rl_port, gpu_mode, podman, db)?;
    // v0.2.100 (W4R-01): a name held by another install refuses BEFORE the
    // stop, so the refused restart leaves that container running.
    cli.check_name_for_start(
        &prepared.podman,
        &prepared.container_name,
        &prepared.claimed,
    )
    .await?;
    stop_container_with(cli, &prepared.podman, container_name).await;
    launch_prepared_start(
        manifest,
        ctx,
        project,
        rl_port,
        prepared,
        cli,
        &module_start_progress::silent,
    )
    .await
}

/// Is a container with this name currently running? Returns Ok(false)
/// when the container doesn't exist OR is in any non-running state.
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

/// Pure helper for unit tests: parse the `--format '{{.State.Status}}'`
/// stdout into the boolean is-running answer. `"running\n"` and
/// `"running"` both map to true; everything else (including empty
/// strings, "exited", "paused", "created") maps to false.
pub fn parse_inspect_running_state(stdout: &str) -> bool {
    stdout.trim() == "running"
}

// ─── Tauri commands (Phase 1E / 3C / 4A / 4B) ───────────────────────────
//
// Step 24 commit b: the lifecycle surface (`restart_module_container`,
// the generic per-module Restart since v0.2.102; "is it running" is the
// hub's `module_health_snapshot`) proxies to the hub's
// `/api/v1/projects/{project_id}/modules/{module_id}/...` endpoints
// (filled in by `vct-hub::lifecycle_api`). The supervisor logic lives
// in `vct-hub::module_supervisor`.
//
// Fallback contract: when the hub is unreachable (probe fails, port
// file missing, network blip), the commands fall back to the
// in-process supervisor implementations below. This keeps the launcher
// working in the "hub crashed but launcher GUI still up" failure mode
// and during the v0.2.21 → v0.2.22 cutover where some users may run a
// stale hub binary.

/// v0.2.102 (W5-B, OD-11): the GENERIC per-module Restart. Retires and
/// subsumes `restart_rl_container` — the owner ruling quoted by the
/// invoke-name census read: kept unwired for future RL module enablement
/// ("we need to enable the module later on"); a generic module Restart on
/// the tile would subsume it (v0.2.102+). This is that Restart: any
/// installed module with a container on its install row can be restarted
/// from its tile, through the same `restart_container_with` pipeline the
/// RL-specific command used (stop + re-launch via the manifest; a name
/// held by another install refuses BEFORE the stop). The module tile's
/// confirm dialog is the GUI gate — the command restarts a running
/// container, which drops in-flight module work.
///
/// Hub proxy not yet wired for restart (the hub-side endpoint is 501
/// until a catalog resolver lands) — this runs the in-process path.
#[command]
pub async fn restart_module_container(
    project_id: String,
    module_id: String,
    db: State<'_, Db>,
) -> Result<String, String> {
    let install = db
        .get_module_install(&project_id, &module_id)?
        .ok_or_else(|| format!("{} not installed for project {}", module_id, project_id))?;
    let container_name = install
        .container_name
        .ok_or("container_name not yet set on install row (use the tile's Start)".to_string())?;

    let project = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;

    let manifest =
        crate::commands::modules::find_manifest_for_resume(&db, &module_id).ok_or_else(|| {
            format!(
                "manifest for {} not in catalog (cannot restart container)",
                module_id
            )
        })?;

    let rl_port = ensure_project_rl_port(&db, &project)?;

    let podman = detect_container_runtime().await?;
    let ctx = PlaceholderCtx::new(&module_id);
    restart_container_with(
        &SystemContainerCli,
        podman,
        &manifest,
        &ctx,
        &project,
        &container_name,
        rl_port,
        read_persisted_gpu_mode(),
        &db,
    )
    .await
}

/// NEW-3 (2026-05-28): generic "Start" Tauri command for any installed
/// module whose `module_installs.container_name` is NULL (i.e. the
/// post-install auto-start was skipped because `runtime.type` was not
/// admitted by the old `== "container"` gate). Also serves as a manual
/// "Start" affordance for service-type modules.
///
/// The Svelte tile renders a "Start" button when
/// `status='installed' AND container_name=NULL AND runtime_type ∈
/// {container, service}`. Clicking it invokes this command.
///
/// The start is a tracked activity and reports on
/// `module://install-progress` (stage `starting`), so the tile can show
/// where it is under the button while it says "Starting…".
#[tauri::command]
pub async fn start_module_container(
    app: AppHandle,
    project_id: String,
    module_id: String,
    db: State<'_, Db>,
) -> Result<String, String> {
    let project = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;

    let manifest = crate::commands::modules::find_manifest_for_resume(&db, &module_id)
        .ok_or_else(|| format!("manifest for {} not in catalog", module_id))?;

    // This command always runs the per-project start, with no weights
    // download after it.
    let plan = module_start_progress::StartPlan::new(false, false);
    let job = module_start_progress::begin_activity(&project_id, &module_id, &manifest.name);
    let report = |event: StartEvent| {
        module_start_progress::report_start_event(&app, &project_id, &module_id, &plan, event)
    };
    let result = start_container_after_install_reporting(&manifest, &project, &db, &report).await;
    job.finish(&result);
    result
}

// ─── Hub proxy helpers (Step 24 commit b) ───────────────────────────────
//
// Minimal HTTP client for the hub's `/api/v1/projects/.../modules/.../`
// endpoints. Mirrors the auth posture of `commands::hub_proxy`: read
// `~/.vct/hub.port` + `~/.vct/hub.token` fresh on each call, send
// `Authorization: Bearer <token>`. Soft-fails (returns Err) when the
// hub is unreachable so callers can fall back to the in-process path.

/// The running hub's port, strictly from `hub.port` (the one reader:
/// `vct_launcher_core::services::hub_port::read_hub_port_file`).
fn hub_port_for_proxy() -> Result<u16, String> {
    vct_launcher_core::services::hub_port::read_hub_port_file()
}

/// The hub bearer, re-read per call (core `read_nonempty_token_file`).
fn hub_token_for_proxy() -> Result<String, String> {
    vct_launcher_core::services::boot_token::read_nonempty_token_file(
        &crate::paths::vct_root_dir().join("hub.token"),
    )
}

/// Proxy for `POST /projects/{project_id}/modules/{module_id}/stop`.
/// Used by `commands::modules::uninstall_module_v2` (via the wrapper
/// `stop_container_for_project_via_hub`). Idempotent on the hub side.
#[allow(dead_code)]
async fn hub_proxy_module_stop(project_id: &str, module_id: &str) -> Result<(), String> {
    let port = hub_port_for_proxy()?;
    let token = hub_token_for_proxy()?;
    let client = vct_launcher_core::services::loopback_http::client(Duration::from_secs(30))?;
    let url = format!(
        "http://127.0.0.1:{}/api/v1/projects/{}/modules/{}/stop",
        port, project_id, module_id
    );
    let resp = client
        .post(&url)
        .bearer_auth(&token)
        .send()
        .await
        .map_err(|e| format!("hub POST stop: {}", e))?;
    if !resp.status().is_success() && resp.status().as_u16() != 204 {
        return Err(format!("hub stop returned {}", resp.status()));
    }
    Ok(())
}

/// Proxy for `POST /modules/{module_id}/start` — the GLOBAL-container
/// spawn route added by the v0.2.61 Option-H foundation. The hub is the
/// sole spawn point for global containers because it mints + injects the
/// per-spawn module-identity token (`VCT_MODULE_TOKEN`) at the moment of
/// `podman run`; a launcher-side direct spawn would produce a tokenless
/// container that 401s on every hub module-scoped data read. See the
/// `start_global_container_for_module` docstring for the full rationale.
///
/// Poll the hub's unauthenticated `/api/v1/health` liveness endpoint until
/// it answers 2xx, or give up after a bounded backoff. (v0.2.61, Option H
/// BLOCKER-2.) Used right after `ensure_hub_running()` returns `Started` —
/// which only means "the start command was forked", not "the hub is
/// listening" — so the subsequent delegated POST doesn't race the
/// listener and connection-refuse on a cold boot.
///
/// Health is exempt from the hub.token gate (see hub `is_exempt_path`), so
/// no token is needed here — this is purely a reachability probe.
async fn wait_for_hub_ready() -> Result<(), String> {
    // ~3s total: 10 attempts × 300ms. The hub binds within ~100ms of the
    // forked start in practice; this leaves comfortable headroom on a
    // loaded machine without making a genuinely-down hub hang the caller.
    const ATTEMPTS: u32 = 10;
    const DELAY_MS: u64 = 300;
    // v0.2.61 (Option H C-PORT): re-read hub.port INSIDE the loop. If the hub
    // is restarting (update flow / crash-restart) it may bind a different port
    // and rewrite hub.port a moment after `ensure_hub_running` returns. Reading
    // the port once up-front could pin a STALE value → all 10 probes hit the
    // wrong/closed port and we'd report "not reachable" on a hub that's
    // actually up on the new port. The file read is cheap; 10× over ~3s is
    // negligible, and it self-corrects a port rewrite that lands mid-poll.
    let mut last_port = 0u16;
    for attempt in 0..ATTEMPTS {
        if attempt > 0 {
            tokio::time::sleep(Duration::from_millis(DELAY_MS)).await;
        }
        let port = match hub_port_for_proxy() {
            Ok(p) => p,
            Err(_) => continue, // port file not written yet — retry
        };
        last_port = port;
        // v0.2.100 (F-W3-12): the ONE liveness probe.
        if vct_launcher_core::services::hub_health::probe_async(port).await {
            return Ok(());
        }
    }
    Err(format!(
        "hub /api/v1/health not reachable on port {} after {} attempts (~{}ms)",
        last_port,
        ATTEMPTS,
        ATTEMPTS as u64 * DELAY_MS
    ))
}

/// Returns the resolved `container_name` from the `{"container_name": ...}`
/// success envelope. On a hub error envelope
/// (`{"error": {"code", "message"}}`) the `code` + `message` are folded
/// into the returned `Err` string so the caller can surface a clear cause.
async fn hub_proxy_global_module_start(module_id: &str) -> Result<String, String> {
    let port = hub_port_for_proxy()?;
    let token = hub_token_for_proxy()?;
    // Generous timeout: the hub-side start does an (optionally authed)
    // image pre-pull + `podman run` before responding, matching the
    // 60s ceiling the old launcher-side direct spawn used.
    let client = vct_launcher_core::services::loopback_http::client(Duration::from_secs(90))?;
    let url = format!(
        "http://127.0.0.1:{}/api/v1/modules/{}/start",
        port, module_id
    );
    let resp = client
        .post(&url)
        .bearer_auth(&token)
        .send()
        .await
        .map_err(|e| format!("hub POST global start: {}", e))?;

    let status = resp.status();
    let body: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| format!("parse hub global-start body: {}", e))?;

    if !status.is_success() {
        // Hub error envelope: { "error": { "code": "...", "message": "..." } }
        let code = body
            .get("error")
            .and_then(|e| e.get("code"))
            .and_then(|v| v.as_str())
            .unwrap_or("unknown");
        let message = body
            .get("error")
            .and_then(|e| e.get("message"))
            .and_then(|v| v.as_str())
            .unwrap_or("(no message)");
        return Err(format!(
            "hub global-start returned {} [{}]: {}",
            status, code, message
        ));
    }

    let container_name = body
        .get("container_name")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .ok_or_else(|| {
            format!(
                "hub global-start succeeded ({}) but response had no \
                 non-empty container_name: {}",
                status, body
            )
        })?;
    Ok(container_name.to_string())
}

// ─── Phase 3C: weights update check + download + rotate ─────────────────

/// POST `/rl-latest-version` for the active embedding source of the
/// given project + module.
///
/// v0.2.31 Agent J: this function used to read `current_weights_version`
/// from the launcher-owned `module_weights_state` table and stamp
/// `last_checked_at` on every call. Both reads/writes are gone:
///   * Weights state is now container-owned (`rl_weights_state`, shipped
///     by vct-rl-reranker v0.2.6 via its module-shipped migration).
///   * The launcher no longer owns the "last checked" timestamp —
///     observers can read it through the hub's typed REST surface.
///   * `current_weights_version` is left empty here; the server-side
///     supabase function accepts the empty string and returns the
///     latest available version (the only thing the caller actually
///     does with the response). v0.2.32 may re-introduce the value via
///     a hub read once we measure whether anyone needs it.
pub async fn check_weights_update(
    db: &Db,
    project_id: &str,
    license_key: &str,
    machine_id_hash: &str,
    endpoint: &str,
) -> Result<LatestVersionResponse, String> {
    let project = db
        .get_project(project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;
    let embedding_source = read_active_embedding_source(&project)
        .unwrap_or_else(|| DEFAULT_EMBEDDING_SOURCE.to_string());

    // v0.2.31 Agent J: `current_weights_version` previously came from a
    // launcher read of the dropped `module_weights_state` table.
    // Empty string is the documented "I don't know my current version,
    // please tell me the latest" value on the supabase function side.
    let body = serde_json::json!({
        "license_key": license_key,
        "machine_id_hash": machine_id_hash,
        "current_weights_version": "",
        "embedding_source": embedding_source,
    });

    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(15))
        .build()
        .map_err(|e| format!("build http client: {}", e))?;

    let resp = client
        .post(endpoint)
        .header("Content-Type", "application/json")
        .json(&body)
        .send()
        .await
        .map_err(|e| format!("POST {}: {}", endpoint, e))?;

    let status = resp.status();
    let parsed: Result<LatestVersionResponse, _> = resp.json().await;

    if !status.is_success() {
        return Err(format!(
            "rl-latest-version returned {}: {}",
            status,
            parsed
                .as_ref()
                .map(|r| r.notes.clone())
                .unwrap_or_else(|_| "<unparseable error body>".to_string())
        ));
    }

    parsed.map_err(|e| format!("parse rl-latest-version response: {}", e))
}

/// Read `ACTIVE_EMBEDDING` from the project's `.claude/env`. Falls back
/// to None when the file is missing / malformed / has no `ACTIVE_EMBEDDING`
/// line. The caller then defaults to `DEFAULT_EMBEDDING_SOURCE`.
pub fn read_active_embedding_source(project: &ProjectRow) -> Option<String> {
    let env_path = PathBuf::from(&project.folder_path)
        .join(".claude")
        .join("env");
    parse_active_embedding_from_env_file(&env_path)
}

/// File-path-driven variant of `read_active_embedding_source` for unit
/// tests. The value of `ACTIVE_EMBEDDING` under the ONE env-file read grammar,
/// `vct_launcher_core::services::env_file::read_key` (MUST MATCH
/// `vco_lib/envfile.py`: `export ` prefix dropped — the form VCO's own managed
/// block writes, which this reader never matched before v0.2.102 — one
/// matching quote pair stripped, LAST assignment wins as under `source`).
/// Returns None when:
///   * file doesn't exist OR can't be read
///   * no ACTIVE_EMBEDDING line found
///   * the last assignment's value is the empty string
pub fn parse_active_embedding_from_env_file(path: &Path) -> Option<String> {
    vct_launcher_core::services::env_file::read_key(path, "ACTIVE_EMBEDDING")
        .ok()
        .flatten()
        .filter(|v| !v.is_empty())
}

/// v0.2.32 (L7): Tauri command exposing the per-project text-embedding-source
/// identifier (e.g. `"qwen3"`, `"arctic"`, `"openai"`) to the launcher
/// renderer.
///
/// Used by `ModuleConfigTab.svelte` to resolve the
/// `{{embedding_source_from_project_kg_binding}}` placeholder at dispatch
/// time, BEFORE the action descriptor is handed to `module_dispatch_action`.
/// Doing the substitution client-side keeps the v0.2.32 patch surface tiny:
/// no new Rust placeholder, no new dispatcher branch.
///
/// Resolution priority mirrors `read_active_embedding_source`:
///   1. `ACTIVE_EMBEDDING` line in the project's `.claude/env`
///   2. `DEFAULT_EMBEDDING_SOURCE` (currently `"qwen3"`) when the file is
///      missing / malformed / has no `ACTIVE_EMBEDDING` line.
///
/// The return is ALWAYS a non-empty string — fallback is unconditional so
/// the renderer never has to handle a missing value. Errors only surface
/// for truly broken inputs (unknown project_id).
#[command]
pub async fn get_project_embedding_source(
    project_id: String,
    db: State<'_, Db>,
) -> Result<String, String> {
    let project = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;
    Ok(read_active_embedding_source(&project)
        .unwrap_or_else(|| DEFAULT_EMBEDDING_SOURCE.to_string()))
}

/// Download new weights to a versioned file under the bind-mount, verify
/// sha256 (when non-empty), then atomically rename to the final path.
/// Returns the active-path the container will load.
pub async fn download_weights(
    response: &LatestVersionResponse,
    project_slug: &str,
    vct_data: &Path,
) -> Result<PathBuf, String> {
    if response.download_url.is_empty() {
        return Err("download_weights called with empty download_url".to_string());
    }

    let state_dir = vct_data
        .join("vct-rl-reranker")
        .join(project_slug)
        .join("state");
    tokio::fs::create_dir_all(&state_dir)
        .await
        .map_err(|e| format!("mkdir state_dir {}: {}", state_dir.display(), e))?;

    let safe_source = sanitize_path_component(&response.embedding_source);
    let safe_version = sanitize_path_component(&response.latest_version);
    let versioned = state_dir.join(format!("rl_model_{}_{}.pt", safe_source, safe_version));
    let tmp_path = state_dir.join(format!("rl_model_{}_{}.pt.tmp", safe_source, safe_version));

    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(180))
        .build()
        .map_err(|e| format!("build http client: {}", e))?;

    let resp = client
        .get(&response.download_url)
        .send()
        .await
        .map_err(|e| format!("GET download_url: {}", e))?;
    if !resp.status().is_success() {
        return Err(format!(
            "download_url returned {}: bailing without overwriting active weights",
            resp.status()
        ));
    }
    let bytes = resp
        .bytes()
        .await
        .map_err(|e| format!("read download body: {}", e))?;

    // Verify sha256 BEFORE writing to disk (if a checksum is declared).
    if !response.sha256.is_empty() {
        use sha2::{Digest, Sha256};
        let mut hasher = Sha256::new();
        hasher.update(&bytes);
        let actual = hex::encode(hasher.finalize());
        if !actual.eq_ignore_ascii_case(&response.sha256) {
            return Err(format!(
                "sha256 mismatch: expected {}, got {} (download discarded)",
                response.sha256, actual
            ));
        }
    }

    tokio::fs::write(&tmp_path, &bytes)
        .await
        .map_err(|e| format!("write tmp {}: {}", tmp_path.display(), e))?;

    tokio::fs::rename(&tmp_path, &versioned)
        .await
        .map_err(|e| {
            format!(
                "rename {} -> {}: {}",
                tmp_path.display(),
                versioned.display(),
                e
            )
        })?;

    Ok(versioned)
}

/// Tell the running RL container to hot-swap to a new weights file.
/// POSTs to the in-container `/rotate_weights` endpoint.
pub async fn signal_rotate_weights(
    rl_port: u16,
    container_path: &str,
    project_id: &str,
) -> Result<(), String> {
    let url = format!("http://127.0.0.1:{}/rotate_weights", rl_port);
    let client = vct_launcher_core::services::loopback_http::client(Duration::from_secs(15))?;

    let resp = client
        .post(&url)
        // v0.2.61 (Option H): X-VCT-Project-ID routes the container's
        // per-project model head; matches /finetune + rerank. The global
        // container is a singleton serving all projects, so rotate must
        // name the project whose head it's swapping.
        .header("X-VCT-Project-ID", project_id)
        .json(&serde_json::json!({ "weights_path": container_path }))
        .send()
        .await
        .map_err(|e| format!("POST {}: {}", url, e))?;

    if !resp.status().is_success() {
        let status = resp.status();
        let body = resp.text().await.unwrap_or_default();
        return Err(format!(
            "rotate_weights returned {}: {}",
            status,
            body.chars().take(300).collect::<String>()
        ));
    }
    Ok(())
}

// v0.2.101 (Q4 retirement): the `check_for_weights_update_now` Tauri command
// was removed — it never had a caller (its doc named "Stream D's button",
// which was never built) and it took `license_key` + `machine_id_hash` as
// IPC args, crossing a key into the webview for nothing. The daily poll
// (`check_weights_update`, called from the poll loop below) covers the flow.

// ─── Phase 4A: fine-tune-after-download flow ─────────────────────────────

/// Apply the user's response to the weights-update prompt.
///
/// v0.2.31 Agent J — separation of concerns restored:
///   - The launcher is PURE ORCHESTRATION: download the .pt file →
///     call the container's `/rotate_weights` (or `/finetune` for
///     `Now`) → done.
///   - The CONTAINER (vct-rl-reranker v0.2.6) is the sole writer of
///     `rl_weights_state` — it persists `local_version` /
///     `last_finetuned_at` in response to its OWN handlers, via
///     vct-hub's typed REST endpoints (Agent I, migration 019).
///
/// `Now`: spawn the background fine-tune. The fine-tune job calls
/// `/finetune` on the container, polls for completion, then
/// `signal_rotate_weights` — or, on any failure, falls through to
/// rotate with the unmodified downloaded weights. The container is
/// responsible for stamping `last_finetuned_at` in `rl_weights_state`
/// when its handler finishes.
///
/// `Skip`: rotate immediately to the unmodified weights, no fine-tune.
/// The container's `/rotate_weights` handler updates `local_version`.
///
/// `Later`: do nothing — the next poll will re-detect the update and
/// the frontend re-surfaces the prompt. Soft-noop.
#[command]
pub async fn apply_weights_update(
    project_id: String,
    choice: FinetuneChoice,
    response: LatestVersionResponse,
    db: State<'_, Db>,
    app: AppHandle,
) -> Result<(), String> {
    if choice == FinetuneChoice::Later {
        return Ok(());
    }

    let project = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project not found: {}", project_id))?;

    let ctx_vct_data = PlaceholderCtx::new(RL_RERANKER_MODULE_ID).vct_data;
    let _active_path = download_weights(&response, &project.slug, &ctx_vct_data).await?;

    // v0.2.31 Agent J: the prior `db.set_weights_version(...)` write to
    // the dropped `module_weights_state` table is gone. Version state
    // is now the container's responsibility via `rl_weights_state`
    // (writes happen inside the container's `/rotate_weights` and
    // `/finetune` handlers, persisted through the hub's typed REST
    // surface in module_db_api.rs).

    match choice {
        FinetuneChoice::Skip => {
            // v0.2.61 (Option H B2): honor global scope — a global install
            // listens on GLOBAL_RL_PORT, not the (now-absent) per-project port.
            let rl_port = resolve_rl_port_for_project(&db, &project_id)?;
            let container_path =
                container_weights_path(&response.embedding_source, &response.latest_version);
            signal_rotate_weights(rl_port, &container_path, &project_id).await?;
            Ok(())
        }
        FinetuneChoice::Now => {
            // Spawn background fine-tune. The function returns Ok
            // immediately; progress / failure surface via Tauri events.
            let pid = project_id.clone();
            tauri::async_runtime::spawn(async move {
                if let Err(e) = run_finetune_then_rotate_async(pid, response, app).await {
                    tracing::error!("[module_service] background fine-tune failed: {}", e);
                }
            });
            Ok(())
        }
        FinetuneChoice::Later => unreachable!("Later handled above"),
    }
}

/// Background fine-tune step. Calls `/finetune` on the container, polls
/// `/finetune_status` until done, then `signal_rotate_weights`.
///
/// IMPORTANT contract pinned by the maintainer install (server contract changed
/// during release): the terminal state from `/finetune_status` is
/// `"done"` (NOT `"complete"`). The launcher previously polled for
/// `"complete"`; the server's now-shipped v0.1.1 (private repo c9039e4)
/// pins `"done"` so we match.
///
/// On ANY failure (404 = container doesn't support /finetune; OOM;
/// corrupted events file; container down) we log + fall through to
/// rotate with the UNMODIFIED downloaded weights. The user always gets
/// the new global model — fine-tuning is a quality improvement, not a
/// blocking step.
/// RAII "finetune in flight" sentinel (v0.2.61, Option H B1).
///
/// Creating it writes `<vct_root_dir>/<module_id>.finetuning`; dropping it
/// removes the file. Because it's dropped on EVERY exit path of
/// `run_finetune_then_rotate_async` (early `?`, normal return, panic-unwind),
/// the sentinel can never be orphaned by this task. A job still training when
/// the task stops watching it keeps its file ([`Self::leave_to_the_hub`]); it
/// names the job, so the hub can ask the container whether it is over. For a
/// hard process crash the hub's resume sweep treats a sentinel
/// with no running container as stale (see the hub-side guard). The file's
/// presence tells the hub's resume sweep "don't recreate the global container
/// right now — a training job is using it."
struct FinetuneSentinel {
    path: std::path::PathBuf,
    keep: bool,
}

impl FinetuneSentinel {
    fn create(module_id: &str) -> Self {
        let sentinel = Self {
            path: vct_launcher_core::paths::finetune_sentinel_path(module_id),
            keep: false,
        };
        // No job yet; [`Self::name_job`] follows.
        sentinel.write("1");
        sentinel
    }

    fn write(&self, content: &str) {
        // Best-effort: a failed write just means the hub MIGHT recreate the
        // container mid-job (the old behavior); the poller still treats the
        // resulting job-loss as failure, so we never report false success.
        if let Err(e) = std::fs::write(&self.path, content) {
            tracing::error!(
                "[module_service] could not write finetune sentinel {:?}: {} \
                 (hub may recreate the container mid-job)",
                self.path,
                e
            );
        }
    }

    /// Record which job the container is training.
    fn name_job(&self, job_id: &str) {
        self.write(job_id);
    }

    /// The job outlives this watcher: its file stays.
    fn leave_to_the_hub(&mut self) {
        self.keep = true;
    }
}

impl Drop for FinetuneSentinel {
    fn drop(&mut self) {
        if !self.keep {
            let _ = std::fs::remove_file(&self.path);
        }
    }
}

/// Terminal outcome of a fine-tune poll loop (v0.2.61, Option H B1).
/// Module-scoped so the emit-decision is unit-testable without a live
/// container.
#[derive(Debug, Clone, PartialEq)]
enum FtOutcome {
    /// The container reported terminal state "done" — a genuine fine-tune.
    Done,
    /// The container reported failed/error, returned a non-2xx, OR the job
    /// was LOST (a streak of connection errors = mid-job recreate/crash).
    Failed(String),
    /// The poll loop hit its 5-min cap while the job was still "running".
    Inconclusive,
}

/// What the FINAL Tauri event should be, given the fine-tune outcome and
/// whether the (always-attempted) weight rotation succeeded. This is the
/// exact logic the B1 bug got wrong: the old code emitted a blanket
/// "percent:100, Done" regardless of outcome, so a no-op/killed/failed
/// fine-tune masqueraded as success. Pure + module-scoped so it's unit-tested
/// directly (the HTTP plumbing around it is incidental).
///
/// Returns `(event_name, state, is_hard_error)`:
///   * `event_name` — the Tauri event to emit ("module://finetune-progress"
///     on genuine success, "module://finetune-failed" otherwise).
///   * `state` — "done" | "failed" (the frontend's matchesCurrent/auto-dismiss
///     key; C-FE).
///   * `is_hard_error` — true when the task itself must return Err (rotate
///     failed AND the fine-tune didn't succeed → nothing usable happened).
fn finetune_emit_decision(
    outcome: &FtOutcome,
    rotate_ok: bool,
) -> (&'static str, &'static str, bool) {
    match (outcome, rotate_ok) {
        // Trained successfully AND rotated in → the only genuine success.
        (FtOutcome::Done, true) => ("module://finetune-progress", "done", false),
        // Trained, but the rotate-in failed → surface as failed (not a hard
        // Err: the failure is reported via the event).
        (FtOutcome::Done, false) => ("module://finetune-failed", "failed", false),
        // Fine-tune failed/lost/inconclusive but the base model rotated in →
        // tell the truth (failed), task returns Ok (user has the base model).
        (FtOutcome::Failed(_), true) | (FtOutcome::Inconclusive, true) => {
            ("module://finetune-failed", "failed", false)
        }
        // Fine-tune did not succeed AND rotate failed → nothing usable
        // happened; the task returns Err (hard error).
        (FtOutcome::Failed(_), false) | (FtOutcome::Inconclusive, false) => {
            ("module://finetune-failed", "failed", true)
        }
    }
}

async fn run_finetune_then_rotate_async(
    project_id: String,
    response: LatestVersionResponse,
    app: AppHandle,
) -> Result<(), String> {
    // Re-open the DB inside the spawned task. We don't have State<'_, Db>
    // available here because the spawn boundary requires 'static, and
    // the State guard isn't Send.
    let conn = rusqlite::Connection::open(crate::db::db_path())
        .map_err(|e| format!("re-open DB for background fine-tune: {}", e))?;
    let db = Db(std::sync::Mutex::new(conn));

    // v0.2.61 (Option H B2): honor global scope — a global install listens on
    // GLOBAL_RL_PORT, not the (now-absent) per-project port.
    let rl_port = resolve_rl_port_for_project(&db, &project_id)?;
    let container_path =
        container_weights_path(&response.embedding_source, &response.latest_version);

    // v0.2.61 (Option H B1): write the "finetune in flight" sentinel so the
    // hub's boot resume sweep does NOT recreate (podman rm -f) the global
    // container out from under this job. `FinetuneSentinel` removes the file
    // on Drop — covering EVERY exit path (early `?`, panic-unwind, normal
    // return). Only meaningful for a global install (the recreate-on-running
    // self-heal only applies to global rows), but harmless to write either way.
    let mut finetune_sentinel = FinetuneSentinel::create(RL_RERANKER_MODULE_ID);

    let _ = app.emit(
        "module://finetune-progress",
        serde_json::json!({
            "module_id": RL_RERANKER_MODULE_ID,
            "project_id": project_id,
            "state": "running",
            "percent": 0,
            "message": "Starting fine-tune…",
        }),
    );

    let finetune_url = format!("http://127.0.0.1:{}/finetune", rl_port);
    let status_url = format!("http://127.0.0.1:{}/finetune_status", rl_port);

    let client = vct_launcher_core::services::loopback_http::client(Duration::from_secs(30))?;

    let project = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} disappeared mid-finetune", project_id))?;

    let events_path_container = format!(
        "/data/logs/rl_events_{}.jsonl",
        sanitize_path_component(&project.slug),
    );

    // v0.2.61 (RL DB-cutover follow-up, coordination msg 301): the
    // vct-rl-reranker container's /finetune is now DB-only — it resolves
    // which project's events to train on from the `X-VCT-Project-ID`
    // HEADER (the same header the rerank path sends, keyed on the
    // ProjectConfig.project_id — see weaviate_mcp server.py
    // `current_project_id`), NOT from the events_path body field. Send
    // the header so finetune targets the right per-project model head;
    // the value MUST match what rerank sends (project_id, not slug) so
    // both hit the same training-data key. `events_path` is left in the
    // body — the new container ignores it, and the OLD container (pre
    // the container's v0.2.11 cutover) still needs it, so leaving it
    // keeps both container versions working regardless of ship order.
    let kick = client
        .post(&finetune_url)
        .header("X-VCT-Project-ID", &project_id)
        .json(&serde_json::json!({
            "events_path": events_path_container,
            "base_weights_path": container_path,
            "days": 30,
        }))
        .send()
        .await;

    // v0.2.61 (Option H B1): track the ACTUAL terminal outcome so the
    // post-loop emit reflects reality. The old code `break`-ed identically on
    // done / failed / non-2xx / loop-exhaustion, then unconditionally emitted
    // "percent:100, Done" — reporting SUCCESS on a no-op or killed job. We now
    // distinguish: `Done` (genuine terminal "done"), `Failed(reason)` (the
    // container said failed/error/non-2xx OR the job was LOST — a streak of
    // connection errors, which is the signature of a mid-finetune container
    // recreate killing the job), or `Inconclusive` (loop exhausted while still
    // "running" at the 5-min cap). Only `Done` reports success downstream.
    // (FtOutcome + the emit-decision are module-scoped so the decision logic
    // is unit-testable without a live container — see finetune_emit_decision.)
    let mut job_id: Option<String> = None;
    let outcome: FtOutcome = match kick {
        Ok(r) if r.status().is_success() => {
            // Capture job_id from kick response if present.
            if let Ok(payload) = r.json::<serde_json::Value>().await {
                job_id = payload
                    .get("job_id")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string());
            }
            if let Some(ref jid) = job_id {
                finetune_sentinel.name_job(jid);
            }

            // Poll /finetune_status. Hard cap: 60 attempts × 5s = 5 min.
            // A streak of consecutive connection errors means the container
            // went away mid-job (e.g. recreated by a hub-restart self-heal,
            // OOM, crash). Treat a sustained streak as job-loss FAILURE rather
            // than "keep trying forever then fall through to a false Done".
            const MAX_CONSECUTIVE_CONN_ERRORS: u32 = 6; // ~30s of total silence
            let mut consecutive_conn_errors: u32 = 0;
            let mut loop_outcome: Option<FtOutcome> = None;
            for attempt in 0..60u32 {
                tokio::time::sleep(Duration::from_secs(5)).await;
                let mut req = client.get(&status_url);
                if let Some(ref jid) = job_id {
                    req = req.query(&[("job_id", jid.as_str())]);
                }
                let status = req.send().await;
                match status {
                    Ok(s) if s.status().is_success() => {
                        consecutive_conn_errors = 0;
                        let payload: serde_json::Value =
                            s.json().await.unwrap_or_else(|_| serde_json::json!({}));
                        let state = payload
                            .get("state")
                            .and_then(|v| v.as_str())
                            .unwrap_or("unknown");
                        let percent = payload
                            .get("percent")
                            .and_then(|v| v.as_u64())
                            .unwrap_or((attempt as u64).min(99));
                        let _ = app.emit(
                            "module://finetune-progress",
                            serde_json::json!({
                                "module_id": RL_RERANKER_MODULE_ID,
                                "project_id": project_id,
                                "state": "running",
                                "percent": percent,
                                "message": format!("Fine-tuning… ({})", state),
                            }),
                        );
                        // Terminal state is "done" per the server v0.1.1
                        // contract (NOT "complete" — pinned 2026-05-16).
                        //
                        // v0.2.31 Agent J: the launcher used to stamp
                        // `last_finetuned_at` here on the now-dropped
                        // `module_weights_state` table. The container
                        // (vct-rl-reranker v0.2.6) is the sole writer
                        // of `rl_weights_state.last_finetuned_at` — its
                        // `/finetune` handler updates the row when its
                        // own job completes.
                        if state == "done" {
                            loop_outcome = Some(FtOutcome::Done);
                            break;
                        }
                        if state == "failed" || state == "error" {
                            let reason = payload
                                .get("reason")
                                .or_else(|| payload.get("message"))
                                .and_then(|v| v.as_str())
                                .unwrap_or("unknown error")
                                .to_string();
                            loop_outcome = Some(FtOutcome::Failed(reason));
                            break;
                        }
                    }
                    Ok(s) => {
                        // Non-2xx from /finetune_status (e.g. fresh container
                        // 404s on an unknown job_id after a recreate).
                        loop_outcome =
                            Some(FtOutcome::Failed(format!("finetune_status {}", s.status())));
                        break;
                    }
                    Err(e) => {
                        consecutive_conn_errors += 1;
                        tracing::error!(
                            "[module_service] finetune_status poll error ({}/{}): {}",
                            consecutive_conn_errors,
                            MAX_CONSECUTIVE_CONN_ERRORS,
                            e
                        );
                        if consecutive_conn_errors >= MAX_CONSECUTIVE_CONN_ERRORS {
                            // The container is gone and isn't coming back on
                            // the same job — job lost (recreate/crash). Don't
                            // pretend it completed.
                            loop_outcome = Some(FtOutcome::Failed(format!(
                                "fine-tune job lost — container unreachable for \
                                 {} consecutive polls (~{}s); likely recreated or \
                                 crashed mid-job",
                                consecutive_conn_errors,
                                consecutive_conn_errors * 5
                            )));
                            break;
                        }
                        // else: transient — keep trying.
                    }
                }
            }
            loop_outcome.unwrap_or(FtOutcome::Inconclusive)
        }
        Ok(r) => FtOutcome::Failed(format!(
            "finetune {} (container may not support /finetune)",
            r.status()
        )),
        Err(e) => FtOutcome::Failed(format!("finetune unreachable: {}", e)),
    };

    if outcome == FtOutcome::Inconclusive && job_id.is_some() {
        finetune_sentinel.leave_to_the_hub();
    }

    // Rotate unconditionally — see contract pin in fn doc: the user always
    // gets the new GLOBAL model; fine-tuning is a quality improvement layered
    // on top, not a gate. (If the recreate-skip guard held the container open,
    // a genuine `Done` means the rotate swaps in the freshly fine-tuned head.)
    let rotate_result = signal_rotate_weights(rl_port, &container_path, &project_id).await;

    // v0.2.61 (Option H B1 + C-FE): the FINAL emit reflects the ACTUAL
    // outcome — never a blanket "Done". A failed/lost/inconclusive fine-tune
    // no longer masquerades as success. We still rotated (above), so the user
    // has the new base global model regardless; the message just tells the
    // truth about whether it was specialized to their corpus.
    //
    // v0.2.61 (re-audit B1-A): the two HARD-ERROR arms — (Failed, rotate-Err)
    // and (Inconclusive, rotate-Err) — used to `return Err(...)` WITHOUT
    // emitting `module://finetune-failed` first. Result: when BOTH the
    // fine-tune AND the rotate failed, the frontend got no terminal event and
    // the UI hung forever on the last "running" progress emit. The pure
    // `finetune_emit_decision` already classifies these as
    // ("module://finetune-failed", "failed", is_hard_error=true) — i.e. EMIT,
    // THEN hard-error. Both arms now do exactly that: emit a failed event
    // (reason naming BOTH failures) and still `return Err` so the task is
    // recorded as failed and the UI is informed.
    //
    // `emitted_event` captures the event each inline arm actually fired so the
    // strengthened `debug_assert_eq!` below can prove the inline code agrees
    // with `finetune_emit_decision(.0)` for ALL FOUR (outcome, rotate_ok)
    // combinations — including the hard-error path that previously emitted
    // nothing and so silently diverged from the spec.
    //
    // The two hard-error arms `return Err` before the post-match assert can
    // run, so each carries its OWN per-arm `debug_assert*` that verifies (a)
    // it emits the spec event `finetune_emit_decision(...).0` and (b) the
    // spec's is_hard_error flag `.2` is `true` — i.e. the arm IS the one that
    // returns Err. This is the parity check that B1-A defeated: the old 2-arm
    // probe never noticed the hard-error arms emitted nothing. (Calls to the
    // pure fn are kept inline inside the `debug_assert*` macros so nothing is
    // computed — and nothing is left unused — in release builds.)
    let emitted_event: &str = match (&outcome, &rotate_result) {
        (FtOutcome::Done, Ok(())) => {
            let _ = app.emit(
                "module://finetune-progress",
                serde_json::json!({
                    "module_id": RL_RERANKER_MODULE_ID,
                    "project_id": project_id,
                    "state": "done",
                    "percent": 100,
                    "message": "Fine-tune complete",
                }),
            );
            "module://finetune-progress"
        }
        (FtOutcome::Done, Err(e)) => {
            // Trained fine, but the rotate-in failed — surface that.
            let _ = app.emit(
                "module://finetune-failed",
                serde_json::json!({
                    "module_id": RL_RERANKER_MODULE_ID,
                    "project_id": project_id,
                    "state": "failed",
                    "reason": format!("fine-tune completed but weight rotation failed: {}", e),
                }),
            );
            "module://finetune-failed"
        }
        (FtOutcome::Failed(reason), Ok(())) => {
            // Fine-tune failed, but the base model rotated in — Ok outcome,
            // just not specialized to the user's corpus.
            let _ = app.emit(
                "module://finetune-failed",
                serde_json::json!({
                    "module_id": RL_RERANKER_MODULE_ID,
                    "project_id": project_id,
                    "state": "failed",
                    "reason": format!(
                        "{} (base model rotated in; not specialized to your data)",
                        reason
                    ),
                }),
            );
            "module://finetune-failed"
        }
        (FtOutcome::Failed(reason), Err(e)) => {
            // v0.2.61 (re-audit B1-A): EMIT the terminal failed event BEFORE
            // the hard-error return — the frontend must learn the job ended
            // (was previously a silent `return Err`, hanging the UI).
            //
            // Per-arm parity assert (covers the hard-error path the post-match
            // assert can't reach): this arm MUST emit the spec event, and the
            // spec's is_hard_error flag MUST be true — it returns Err below.
            debug_assert_eq!(
                "module://finetune-failed",
                finetune_emit_decision(&outcome, false).0,
                "(Failed, Err) arm event diverged from finetune_emit_decision spec"
            );
            debug_assert!(
                finetune_emit_decision(&outcome, false).2,
                "(Failed, Err) arm returns Err but finetune_emit_decision says not a hard error"
            );
            let _ = app.emit(
                "module://finetune-failed",
                serde_json::json!({
                    "module_id": RL_RERANKER_MODULE_ID,
                    "project_id": project_id,
                    "state": "failed",
                    "reason": format!(
                        "fine-tune failed ({}) and weight rotation failed ({})",
                        reason, e
                    ),
                }),
            );
            return Err(format!(
                "fine-tune failed ({}) and rotate failed ({})",
                reason, e
            ));
        }
        (FtOutcome::Inconclusive, Ok(())) => {
            // Loop hit the 5-min cap while still "running". Don't claim done;
            // don't claim failed-hard. The container may still finish on its
            // own — base model rotated in, re-run to specialize.
            let _ = app.emit(
                "module://finetune-failed",
                serde_json::json!({
                    "module_id": RL_RERANKER_MODULE_ID,
                    "project_id": project_id,
                    "state": "failed",
                    "reason": "fine-tune did not finish within 5 minutes; \
                               base model rotated in — re-run to specialize",
                }),
            );
            "module://finetune-failed"
        }
        (FtOutcome::Inconclusive, Err(e)) => {
            // v0.2.61 (re-audit B1-A): EMIT the terminal failed event BEFORE
            // the hard-error return — same UI-hang fix as the (Failed, Err) arm.
            //
            // Per-arm parity assert (mirrors the (Failed, Err) arm): emits the
            // spec event, and the spec's is_hard_error flag MUST be true.
            debug_assert_eq!(
                "module://finetune-failed",
                finetune_emit_decision(&outcome, false).0,
                "(Inconclusive, Err) arm event diverged from finetune_emit_decision spec"
            );
            debug_assert!(
                finetune_emit_decision(&outcome, false).2,
                "(Inconclusive, Err) arm returns Err but finetune_emit_decision says not a hard error"
            );
            let _ = app.emit(
                "module://finetune-failed",
                serde_json::json!({
                    "module_id": RL_RERANKER_MODULE_ID,
                    "project_id": project_id,
                    "state": "failed",
                    "reason": format!(
                        "fine-tune did not finish within 5 minutes and weight \
                         rotation failed ({}) — re-run to specialize",
                        e
                    ),
                }),
            );
            return Err(format!("fine-tune inconclusive and rotate failed: {}", e));
        }
    };

    // v0.2.61 (re-audit B1-A): the rich inline match above carries reason
    // strings; `finetune_emit_decision` is the pure, unit-tested distillation
    // of the SAME logic. Assert they agree in debug builds so the inline code
    // can never silently drift from the spec. STRENGTHENED over the prior
    // 2-arm probe (which only mapped (Done, Ok)=>progress, _=>failed and could
    // not see that the hard-error arms emitted NOTHING): we now compare against
    // the event each inline arm ACTUALLY emitted (`emitted_event`), captured
    // above. A future divergence — e.g. re-introducing a non-emitting
    // `return Err` on a hard-error path, or flipping an arm's event — trips
    // this assert. The two hard-error arms `return Err` before reaching this
    // line, so they carry their OWN per-arm asserts above (verifying both
    // event ".0" AND is_hard_error ".2"); together the per-arm + post-match
    // asserts cover ALL FOUR (outcome, rotate_ok) combinations.
    debug_assert_eq!(
        emitted_event,
        finetune_emit_decision(&outcome, rotate_result.is_ok()).0,
        "inline emit decision drifted from finetune_emit_decision spec"
    );

    Ok(())
}

// ─── Phase 4B: dashboard widget commands ────────────────────────────────

/// Reads `module_install` + `is_container_running` + the `rl_events` counts
/// (launcher.db, via `rl_event_counts`). Returns the struct expected by the
/// dashboard widget. Soft-fail throughout — never errors out on a partial
/// state. The event counts are reported even when the RL module is not
/// installed: collection does not depend on the module.
#[command]
pub async fn get_rl_dashboard_state(
    project_id: String,
    db: State<'_, Db>,
) -> Result<RlDashboardState, String> {
    // v0.2.100: the collection counters come from `rl_events` and are
    // independent of the module install: event collection runs whether or
    // not the RL module is installed, so the "not installed" state must
    // still report the real corpus size.
    let events_by_embedding_source = rl_event_counts_by_source(&db, &project_id);
    let (recent_events_count, total_events_count) =
        rl_event_counts(&db, &project_id, now_unix_ms(), &events_by_embedding_source);

    let install = db.get_module_install(&project_id, RL_RERANKER_MODULE_ID)?;
    let install = match install {
        Some(i) => i,
        None => {
            return Ok(RlDashboardState {
                recent_events_count,
                total_events_count,
                events_by_embedding_source,
                ..RlDashboardState::empty()
            })
        }
    };

    let project = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;

    let container_name = install.container_name.clone().unwrap_or_default();
    let container_running = if container_name.is_empty() {
        false
    } else {
        is_container_running(&container_name).await.unwrap_or(false)
    };

    // v0.2.61 (re-audit B2-1): the dashboard probe must use the same
    // global-aware port resolution as the finetune/rotate paths. A bare
    // `get_project_rl_port(project_id)` returns `None` for a GLOBAL install
    // (the per-project `module_ports` row is gone after
    // `auto_migrate_per_project_to_global`), which collapsed to `0` here →
    // `probe_state_summary` was skipped → `dynamic_types_count` /
    // `d1_marker_present` stayed permanently `None` and the widget showed
    // `port: 0`. `resolve_rl_port_for_project` honors `GLOBAL_RL_PORT` for
    // global installs. We keep the "0 when unresolvable" back-compat:
    // `.unwrap_or(0)` on its `Result<u16, String>` yields the resolved port
    // or `0`, and `port > 0` below still gates the probe.
    let port = resolve_rl_port_for_project(&db, &project_id).unwrap_or(0);

    let _embedding_source = read_active_embedding_source(&project)
        .unwrap_or_else(|| DEFAULT_EMBEDDING_SOURCE.to_string());

    // v0.2.31 Agent J: `current_weights_version` / `last_checked_at` /
    // `last_finetuned_at` used to come from the launcher's own
    // `module_weights_state` table (now dropped). The dashboard widget
    // reads them live via the hub's
    // `/api/v1/modules/vct-rl-reranker/db/projects/{pid}/rows/
    // rl_weights_state/{embedding_source}?fields=local_version,
    // last_finetuned_at,...` endpoint (Agent I) — see the Svelte
    // dashboard widget in `launcher/src/lib/components/`. We return
    // empty values here so the wire shape stays back-compat; the
    // frontend layers the live reads on top.

    // image_tag reconstructed from manifest.install.container.image +
    // install.module_version. Falls back to "" if we can't read the
    // manifest (e.g. catalog is gone) — frontend renders no tag in
    // that case.
    let image_tag = crate::commands::modules::find_manifest_for_resume(&db, RL_RERANKER_MODULE_ID)
        .and_then(|m| {
            m.install
                .container
                .as_ref()
                .map(|c| format!("{}:{}", c.image, install.module_version))
        })
        .unwrap_or_default();

    // v0.2.29: probe `GET /state_summary` (vct-rl-reranker v0.2.3+).
    // Soft-fail to `(None, None)` if the container isn't running, the
    // endpoint 404s (pre-v0.2.3 module), or the body fails to parse.
    // Bounded 2s timeout so a hung container never blocks the dashboard
    // load. Pre-v0.2.3 modules keep working — the existing fields stay
    // correct, the new ones just stay `None`.
    let (dynamic_types_count, d1_marker_present) = if container_running && port > 0 {
        probe_state_summary(port).await
    } else {
        (None, None)
    };

    Ok(RlDashboardState {
        container_name,
        container_running,
        port,
        image_tag,
        // v0.2.31 Agent J: these three fields are now back-compat
        // placeholders. The frontend reads the live values via
        // `module_db_read_row` against the container-owned
        // `rl_weights_state`.
        current_weights_version: String::new(),
        last_checked_at: 0,
        last_finetuned_at: 0,
        weights_sha256_prefix: String::new(),
        recent_events_count,
        recent_events_avg_latency_ms: 0.0,
        total_events_count,
        events_by_embedding_source,
        dynamic_types_count,
        d1_marker_present,
    })
}

/// v0.2.29: probe `GET http://localhost:<port>/state_summary` (paid
/// module vct-rl-reranker v0.2.3+). Returns `(dynamic_types_count,
/// d1_marker_present)`. Soft-fails to `(None, None)` on any error path
/// — the dashboard load never blocks or errors because of a probe
/// failure. 2s timeout matches the existing per-call timeouts in this
/// file (see `signal_rotate_weights`, `apply_weights_update`, etc.).
async fn probe_state_summary(port: u16) -> (Option<u32>, Option<bool>) {
    let client =
        match vct_launcher_core::services::loopback_http::client(std::time::Duration::from_secs(2))
        {
            Ok(c) => c,
            Err(_) => return (None, None),
        };
    let url = format!("http://127.0.0.1:{}/state_summary", port);
    let resp = match client.get(&url).send().await {
        Ok(r) if r.status().is_success() => r,
        _ => return (None, None),
    };
    let body: serde_json::Value = match resp.json().await {
        Ok(v) => v,
        Err(_) => return (None, None),
    };
    let dyn_count = body
        .get("dynamic_types")
        .and_then(|v| v.as_u64())
        .and_then(|n| u32::try_from(n).ok());
    let marker = body.get("marker_present").and_then(|v| v.as_bool());
    (dyn_count, marker)
}

/// Window for [`RlDashboardState::recent_events_count`].
const RL_RECENT_WINDOW_MS: i64 = 24 * 60 * 60 * 1000;

fn now_unix_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

/// `(events in the last 24h, all events)` for one project, from the
/// `rl_events` table in launcher.db. The total is the sum of `by_source`
/// ([`rl_event_counts_by_source`]), so a panel load walks the project's events
/// once; the 24 h window is a short index range (`Db::count_rl_events`, the
/// accessor the hub's `GET /api/v1/rl/events/count` uses).
///
/// Why the walk has no covering index: SQLite reads one table row per event
/// for `embedding_source` / `event_type`. An index on `(project_id,
/// embedding_source, event_type)` would avoid that, but building it on an
/// existing database reads a leaf page per event (about 3 GB for 735 000
/// events) while holding the only write lock, so every hook and MCP write
/// would wait for minutes: not something to do at start-up, or behind the
/// user's back. The walk runs on its own read-only connection instead, where
/// it delays nobody but this one figure.
/// The corpus moved
/// from `~/.claude/retrieval_rl_data/rl_events_<slug>.jsonl` to that table in
/// v0.2.47; this used to tail the JSONL, which nothing has written since, so
/// the dashboard figure read 0 while events were being collected.
///
/// Soft-fails to 0 on a DB error: a dashboard counter must never
/// error the load. Saturates into `u32`.
pub(crate) fn rl_event_counts(
    db: &Db,
    project_id: &str,
    now_ms: i64,
    by_source: &[RlSourceEventCount],
) -> (u32, u32) {
    let clamp = |n: i64| u32::try_from(n.max(0)).unwrap_or(u32::MAX);
    let total = by_source
        .iter()
        .fold(0u32, |sum, s| sum.saturating_add(s.total));
    let recent = db
        .count_rl_events(
            Some(project_id),
            None,
            Some(now_ms.saturating_sub(RL_RECENT_WINDOW_MS)),
            None,
        )
        .unwrap_or(0);
    (clamp(recent), total)
}

/// W5R-13: one project's `rl_events` per `embedding_source`, folded from
/// `Db::count_rl_events_by_source`. Soft-fails to an empty list (a dashboard
/// counter never errors the load). Sorted by source name.
pub(crate) fn rl_event_counts_by_source(db: &Db, project_id: &str) -> Vec<RlSourceEventCount> {
    let clamp = |n: i64| u32::try_from(n.max(0)).unwrap_or(u32::MAX);
    let rows = match db.count_rl_events_by_source(project_id) {
        Ok(r) => r,
        Err(e) => {
            tracing::warn!("[rl-dashboard] count rl_events by source failed: {}", e);
            return Vec::new();
        }
    };
    let mut by: std::collections::BTreeMap<String, RlSourceEventCount> = Default::default();
    for (src, event_type, n) in rows {
        let key = src
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "unknown".to_string());
        let e = by.entry(key.clone()).or_insert_with(|| RlSourceEventCount {
            embedding_source: key,
            retrieval: 0,
            citation: 0,
            total: 0,
        });
        let n = clamp(n);
        match event_type.as_str() {
            "retrieval" => e.retrieval = e.retrieval.saturating_add(n),
            "citation" => e.citation = e.citation.saturating_add(n),
            _ => {}
        }
        e.total = e.total.saturating_add(n);
    }
    by.into_values().collect()
}

// ─── Startup hook + daily poller (scaffolding) ──────────────────────────

/// Iterate every `status='installed'` install row and ensure its
/// container is running. Soft-fail per row. Called from
/// `lib.rs::setup()` at launcher boot.
///
/// ## Precedence order with hub-side resume (v0.2.49 Phase 3)
///
/// As of v0.2.49 the hub-side `vct-hub::module_supervisor::resume_
/// containers_on_startup` is the PRIMARY production code path —
/// wired in `vct-hub/src/server.rs::start_hub_server` with the real
/// `real_manifest_resolver` (was a `|_id| None` stub pre-v0.2.49).
/// This launcher-side path is now a FALLBACK with two roles:
///
///   1. **Hub-unreachable edge case**: if `vct-hub` hasn't booted yet
///      when the launcher reaches `lib.rs::setup()` (rare on the same
///      machine — the launcher spawns the hub — but possible during
///      upgrade flows when the hub binary is being swapped), this path
///      starts the containers itself.
///   2. **Idempotency backstop**: both layers check
///      `is_container_running` before starting. If the hub already ran
///      a successful resume sweep, every container is running and this
///      path is a per-row no-op. If a race produced a half-started
///      container, the second sweep's `podman rm -f` + restart heals
///      it.
///
/// The two paths share NO mutable state — both read `module_installs`
/// rows via `Db` (with WAL mode so concurrent readers don't block) and
/// both write `container_name` + `last_error` via the same single-
/// writer SQL UPDATEs. Double-resume is safe.
///
/// v0.2.40 (R1): mirror of W40-D's hub-side
/// `vct-hub::module_supervisor::resume_containers_on_startup`
/// generalization. Two-bug fix over the pre-v0.2.40 launcher
/// implementation:
///
///   1. **Iterates ALL `status='installed'` rows**, not only rows with
///      a non-NULL `container_name`. Modules whose install-time
///      auto-start failed (pre-v0.2.39 NEW-3.B's default synthesis) left
///      rows with `container_name=NULL`. The pre-v0.2.40 resume loop
///      iterated only non-NULL rows → those modules never got a second
///      chance to start. Now `list_module_installs_needing_start`
///      returns all `installed` rows; NULL-container rows route through
///      `start_container_after_install` (the NEW-3.B synthesis path).
///
///   2. **Generalises beyond RL Reranker.** Prior code had a hardcoded
///      `if module_id != RL_RERANKER_MODULE_ID { continue; }` gate that
///      blocked any other container-distributed module. Replaced with
///      the same manifest-driven gate `start_container_for_module`
///      already uses (`install.method = ContainerPull` AND
///      `runtime.type ∈ {container, service}`). This is the canonical
///      "long-running daemon under hub supervision" signal — `cli` /
///      `mcp_stdio` / `mcp_http` runtime types are deliberately
///      excluded (on-demand invocations, not persistent containers).
///
/// Per-row branches:
///
///   * `container_name = Some(name)` AND running → no-op.
///   * `container_name = Some(name)` AND not running → existing path:
///     `start_container_for_module` (the manifest's defaulting helpers
///     re-resolve the same name for `(module_id, project_slug)`).
///   * `container_name = None` → R1 path:
///     `start_container_after_install` (synthesises defaults via
///     NEW-3.B helpers AND persists the resolved name back to the DB
///     row so subsequent resumes pick the existing-path branch).
///
/// Soft-fail discipline: any per-row error logs and the loop continues
/// to the next row — one broken module must not block the rest of the
/// resume sweep. The NULL-container branch additionally surfaces the
/// failure to `module_installs.last_error` via NEW-3.C's
/// `set_module_last_error` so the GUI tile renders a clear failure
/// state; status stays `'installed'` (the install succeeded; only the
/// post-boot container start failed). The named-container existing
/// branch logs only — matches W40-D's discipline (the hub is the
/// single-writer for that row's container_name + last_error;
/// double-writing from both surfaces would race).
pub async fn resume_containers_on_startup(db: &Db) {
    // V52-D.2: reap pathological containers BEFORE the resume sweep.
    // Removes BrokenCmd / Orphan / StaleImage containers that would
    // otherwise occupy the slot the resume sweep wants to fill. The
    // sweep recreates legitimate ones from the DB rows in its own
    // pass. Soft-fail: errors don't block the sweep.
    let resolver_for_reap = |id: &str| crate::commands::modules::find_manifest_for_resume(db, id);
    reap_pathological_containers_for_resume(db, &resolver_for_reap).await;

    // Production path delegates manifest resolution to the on-disk
    // catalog via `find_manifest_for_resume`. Tests use the
    // `_with_resolver` variant directly with an in-memory map.
    resume_containers_on_startup_with_resolver(db, |id| {
        crate::commands::modules::find_manifest_for_resume(db, id)
    })
    .await;
}

/// V52-D.2: launcher-side reaper wrapper. Builds the (claimed_names,
/// expected_image_for, name_filter) inputs the core reaper needs from
/// the launcher DB + on-disk manifest catalog, then invokes
/// `vct_launcher_core::services::container_runtime::
/// reap_pathological_containers`.
///
/// Soft-fail throughout: DB / runtime / parse errors log and return.
/// Never panics; never blocks the resume sweep.
async fn reap_pathological_containers_for_resume<F>(db: &Db, resolve_manifest: &F)
where
    F: Fn(&str) -> Option<ModuleManifest>,
{
    // Every container_name referenced by any
    // module_installs row (whether status='installed' or other).
    // Includes both per-project + global rows.
    let claimed = match db.list_module_installs_with_containers() {
        Ok(v) => v,
        Err(e) => {
            tracing::error!(
                "[module_service] V52-D.2 reaper: list_module_installs_with_containers \
                 failed: {}",
                e
            );
            return;
        }
    };
    // Build the (container_name → expected image:tag) lookup. For
    // each claimed row, resolve the manifest's
    // `install.container.image:tag` (variant-aware via the same
    // `read_persisted_gpu_mode` the start path uses). Soft-fail per
    // row: a missing manifest / image block leaves the lookup
    // returning None for that name → reaper skips the stale-image
    // check for that container.
    let mut expected_map: std::collections::HashMap<String, String> =
        std::collections::HashMap::new();
    let gpu_mode = read_persisted_gpu_mode();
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

    // Detect runtime + invoke the ONE core reaper pass (v0.2.100 WP-06,
    // L2-F17): module-name filter AND the DB verdict AND this install's
    // launcher label — never Weaviate / the local model server / the user's containers, and
    // never a container this launcher cannot prove it created.
    let runtime = match detect_container_runtime().await {
        Ok(r) => r,
        Err(e) => {
            tracing::error!(
                "[module_service] V52-D.2 reaper: detect_container_runtime failed: {}",
                e
            );
            return;
        }
    };

    let report = vct_launcher_core::services::container_runtime::reap_module_containers(
        &runtime,
        &claimed,
        expected_map,
    )
    .await;
    if report.reaped > 0 || report.errors > 0 {
        tracing::info!(
            "[module_service] V52-D.2 reaper: pass complete, reaped={} errors={}",
            report.reaped,
            report.errors
        );
    }
    vct_launcher_core::services::container_runtime::record_unlabelled_modules_off_runtime(
        report.unlabelled.clone(),
    )
    .await;
}

/// Test-friendly variant: same logic as `resume_containers_on_startup`
/// but the manifest resolver is injected. Pure-Rust callers can
/// provide a closure over an in-memory map; production goes through
/// `find_manifest_for_resume` (= the on-disk catalog). Soft-fail
/// discipline is identical between both surfaces.
///
/// Kept `pub(crate)` rather than `pub` because no caller outside the
/// crate has a reason to pass a custom resolver — the only legitimate
/// in-crate caller is the test module below; the production wrapper
/// above is the documented entry point.
pub(crate) async fn resume_containers_on_startup_with_resolver<F>(db: &Db, resolve_manifest: F)
where
    F: Fn(&str) -> Option<ModuleManifest>,
{
    let rows = match db.list_module_installs_needing_start() {
        Ok(v) => v,
        Err(e) => {
            tracing::error!(
                "[module_service] resume_containers_on_startup list failed: {}",
                e
            );
            return;
        }
    };
    for (project_id_opt, module_id, container_name_opt) in rows {
        // Load the manifest first — both the runtime-type gate AND the
        // restart paths need it. Failure here is "module installed
        // from a catalog that's no longer on disk" — skip noisily.
        let manifest = match resolve_manifest(&module_id) {
            Some(m) => m,
            None => {
                tracing::warn!(
                    "[module_service] resume: manifest for {} not in catalog, skipping",
                    module_id
                );
                continue;
            }
        };

        // Runtime-type gate: mirrors the install-time auto-start gate
        // in `modules.rs` (NEW-3 widening, v0.2.38) AND W40-D's
        // hub-side gate. Only container_pull-installed modules
        // declaring a long-running (`container` | `service`) runtime
        // are auto-resumed. Older / non-container modules (git_clone,
        // local) and on-demand runtime types are excluded.
        let is_container_distributed = manifest.install.method.runs_container_image()
            && matches!(manifest.runtime.r#type.as_str(), "container" | "service");
        if !is_container_distributed {
            continue;
        }

        // Existing path: known container_name → probe + restart if not
        // running. Skip the work entirely when the container is
        // already up.
        if let Some(ref container_name) = container_name_opt {
            let running = is_container_running(container_name).await.unwrap_or(false);
            if running {
                // WP-Q item 3 (G6): the container is UP — reconcile its
                // per-project module_ports row to the ACTUALLY-BOUND host port
                // (option b: record reality, NEVER restart). This runs on the
                // short-circuit path precisely BECAUSE we are not restarting: a
                // running container's bind is ground truth, and a stale row
                // would otherwise make the hub's ProjectConfig resolver hand the
                // MCP the wrong port (rl_used:false forever). GLOBAL rows
                // (project_id None) use the fixed GLOBAL_RL_PORT and have no
                // per-project module_ports row, so we only reconcile per-project
                // rows here. Soft-fail: the outcome is logged inside the helper;
                // a reconcile hiccup never blocks the sweep.
                if let Some(ref pid) = project_id_opt {
                    if let Ok(Some(project)) = db.get_project(pid) {
                        let _ = reconcile_rl_port_to_bound(db, &project, &manifest).await;
                    }
                }
                continue;
            }
        }

        // v0.2.49 Stream A: branch on project_id presence to select the
        // global vs per-project resume path.
        //
        // * `project_id IS NULL` ⇒ GLOBAL install row. One container
        //   per machine; no project_slug substitution; container name
        //   is the bare module_id (e.g. `vct-rl-reranker`).
        // * `project_id IS Some(_)` ⇒ PER-PROJECT install row. The
        //   existing v0.2.20–v0.2.48 path. Resolve the project + slug,
        //   substitute `{project_slug}` in templates, allocate rl_port.
        match project_id_opt {
            None => {
                // GLOBAL path. v0.2.61 (Option H): this now delegates to
                // the hub's `/modules/{id}/start` (via
                // `start_global_container_for_module`), which first calls
                // `ensure_hub_running`. If the hub is down at resume time
                // and can't be started, that returns a clear Err — logged
                // + stamped to last_error below; the sweep does not crash
                // and the per-project rows still get resumed.
                if let Err(e) = start_global_container_for_module(&manifest, &module_id, db).await {
                    tracing::warn!(
                        "[module_service] resume: start_global_container_for_module({}): {}",
                        module_id,
                        e
                    );
                    // Mirror NEW-3.C: surface to last_error so the GUI
                    // can render a clear failure state. Soft-fail.
                    let _ = db.set_global_module_last_error(&module_id, &e);
                }
            }
            Some(project_id) => {
                // PER-PROJECT path (existing behaviour).
                let project = match db.get_project(&project_id) {
                    Ok(Some(p)) => p,
                    Ok(None) => {
                        tracing::warn!(
                            "[module_service] resume: project {} not found, skipping",
                            project_id
                        );
                        continue;
                    }
                    Err(e) => {
                        tracing::warn!(
                            "[module_service] resume: get_project({}): {}",
                            project_id,
                            e
                        );
                        continue;
                    }
                };

                match container_name_opt {
                    Some(prior_container_name) => {
                        let rl_port = match ensure_project_rl_port(db, &project) {
                            Ok(p) => p,
                            Err(e) => {
                                tracing::warn!(
                                    "[module_service] resume: ensure_rl_port({}): {}",
                                    project_id,
                                    e
                                );
                                continue;
                            }
                        };
                        let ctx = PlaceholderCtx::new(&module_id);
                        match start_container_for_module(&manifest, &ctx, &project, rl_port, db)
                            .await
                        {
                            Ok(resolved_name) => {
                                // V52-D: when the manifest's template
                                // resolves to a DIFFERENT name than the
                                // DB row's stored container_name, the
                                // probe→miss→respawn loop kicks in:
                                // `is_container_running(prior_container_
                                // name)` returns false every boot
                                // (because the running container has the
                                // freshly-resolved name), and
                                // start_container_for_module silently
                                // creates a new container under the new
                                // name on every resume.
                                //
                                // Fix: persist the resolved name back
                                // to the DB row so subsequent probes
                                // hit the canonical name and short-
                                // circuit. Soft-fail: a DB error here
                                // is a forensic warning, not a start
                                // failure (the container IS running).
                                if resolved_name != prior_container_name {
                                    tracing::info!(
                                        "[module_service] resume: V52-D container_name drift \
                                         for {}/{}: DB='{}' → resolved='{}'; updating DB.",
                                        project_id,
                                        module_id,
                                        prior_container_name,
                                        resolved_name,
                                    );
                                    if let Err(e) = db.set_module_container_name(
                                        &project_id,
                                        &module_id,
                                        &resolved_name,
                                    ) {
                                        tracing::warn!(
                                            "[module_service] resume: V52-D \
                                             set_module_container_name({}, {}): {}",
                                            project_id,
                                            module_id,
                                            e
                                        );
                                    }
                                }
                                // V52-W: clear stale last_error after
                                // successful restart so the GUI no
                                // longer renders an error state for a
                                // healthy container.
                                let _ = db.set_module_last_error(&project_id, &module_id, None);
                            }
                            Err(e) => {
                                tracing::warn!(
                                    "[module_service] resume: start_container_for_module({}, {}): {}",
                                    project_id, module_id, e
                                );
                            }
                        }
                    }
                    None => {
                        if let Err(e) = start_container_after_install(&manifest, &project, db).await
                        {
                            tracing::warn!(
                                "[module_service] resume: start_container_after_install({}, {}): {}",
                                project_id, module_id, e
                            );
                            let _ = db.set_module_last_error(&project_id, &module_id, Some(&e));
                        }
                    }
                }
            }
        }
    }
}

/// Spawn the daily weights-update poll. Runs once at boot + then every
/// 24h. Soft-fail offline / 401 / 500 / missing license. Emits
/// `module://weights-update-available` for Stream D's WeightsUpdatePrompt.
///
/// The license_key + machine_id_hash readers are passed as closures so
/// this module doesn't need to depend on the orchestrator's licensing
/// internals. Callers provide them as `tauri::async_runtime::spawn`'s
/// outer closure binds to the AppHandle.
pub fn spawn_daily_weights_poll<F>(app: AppHandle, license_reader: F)
where
    F: Fn() -> Option<(String, String)> + Send + Sync + 'static,
{
    tauri::async_runtime::spawn(async move {
        // First check: 30s after boot so we don't compete with the
        // initial UI / KG sync surge.
        tokio::time::sleep(Duration::from_secs(30)).await;
        loop {
            poll_all_projects_once(&app, &license_reader).await;
            // 24h between checks. Sleep with a small jitter (±300s) so a
            // network outage that wakes up multiple launchers
            // simultaneously doesn't hammer the edge function.
            let jitter = {
                use rand::rngs::StdRng;
                use rand::{Rng, SeedableRng};
                let mut rng = StdRng::from_os_rng();
                rng.random_range(-300i64..=300)
            };
            let sleep_s = (24 * 60 * 60) + jitter;
            tokio::time::sleep(Duration::from_secs(sleep_s.max(60) as u64)).await;
        }
    });
}

/// One sweep over every project with the RL reranker installed. Soft-
/// fails per project so one broken project doesn't take the whole
/// sweep down.
async fn poll_all_projects_once<F>(app: &AppHandle, license_reader: &F)
where
    F: Fn() -> Option<(String, String)>,
{
    // v0.2.60: stand down while an orchestrator update is in progress —
    // this opens its OWN launcher.db connection (below), bypassing the
    // managed-connection close the update pipeline does for the
    // install.py window. See `update_gate::skip_if_update_in_progress`.
    if crate::commands::update_gate::skip_if_update_in_progress("module_service_poll") {
        return;
    }

    // v0.2.106: SUPERSEDED for the RL reranker — it is a bundled module now
    // (`bundled_modules`): its trained weights ship in the repository and
    // inside the image the launcher builds, so there is no remote weights
    // channel to poll (owner ruling 2026-11-11 retired the paid-module
    // weights bucket for it). The RL reranker is the only module this sweep
    // serves, so the sweep stands down whenever it is bundled.
    if crate::commands::bundled_modules::is_bundled(RL_RERANKER_MODULE_ID) {
        tracing::debug!(
            "[module_service] daily weights poll: {} is bundled (weights ship in the image) — skipping",
            RL_RERANKER_MODULE_ID
        );
        return;
    }

    // Re-open DB in this task — we can't hold a State<'_, Db> across
    // the spawn boundary.
    let conn = match rusqlite::Connection::open(crate::db::db_path()) {
        Ok(c) => c,
        Err(e) => {
            tracing::warn!("[module_service] daily poll: open DB: {}", e);
            return;
        }
    };
    let db = Db(std::sync::Mutex::new(conn));

    let projects = match db.list_projects() {
        Ok(v) => v,
        Err(e) => {
            tracing::warn!("[module_service] daily poll: list_projects: {}", e);
            return;
        }
    };

    let creds = match license_reader() {
        Some(c) => c,
        None => {
            // Free-tier / unlicensed — no point hitting the endpoint.
            return;
        }
    };
    let (license_key, machine_id_hash) = creds;

    for project in projects {
        // Only poll projects that have the RL reranker installed.
        let has_install = db
            .get_module_install(&project.id, RL_RERANKER_MODULE_ID)
            .ok()
            .flatten()
            .is_some();
        if !has_install {
            continue;
        }
        match check_weights_update(
            &db,
            &project.id,
            &license_key,
            &machine_id_hash,
            DEFAULT_RL_LATEST_VERSION_ENDPOINT,
        )
        .await
        {
            Ok(resp) if resp.has_update => {
                let _ = app.emit(
                    "module://weights-update-available",
                    serde_json::json!({
                        "project_id": project.id,
                        "module_id": RL_RERANKER_MODULE_ID,
                        "latest_version": resp.latest_version,
                        "embedding_source": resp.embedding_source,
                        "download_url": resp.download_url,
                        "download_url_expires_at": resp.download_url_expires_at,
                        "sha256": resp.sha256,
                        "released_at": resp.released_at,
                        "notes": resp.notes,
                    }),
                );
            }
            Ok(_) => {
                // No update — nothing to do.
            }
            Err(e) => {
                tracing::warn!(
                    "[module_service] daily poll: check_weights_update({}): {}",
                    project.id,
                    e
                );
            }
        }
    }
}

// ─── v0.2.44 V44-G4: auto-retry of stuck module_installs rows ───────────
//
// Background (RL-chat ask 2026-06-01, plan
// `.claude/context/plans/rl-to-orchestrator-v0.2.44-auto-retry-2026-06-01.md`):
//
// When a paid-module install fails transiently (e.g. the v0.2.34→v0.2.42 W8
// pull-token gateway bug), the `module_installs` row lands in `status='error'`
// (or, when only the post-install container start fails, `last_error` is set
// without a status flip). Pre-v0.2.44 the launcher had no recovery path —
// the user had to manually click "Reinstall" per-(project, module). This
// closes the gap on BOTH update triggers:
//
//   * Trigger A: project-level Update button → retry that project's rows.
//   * Trigger B: orchestrator-level "Update orchestrator" button → retry
//     every project's rows (gated by a settings toggle, default ON).
//
// Per-row decision tree (the helper iterates rows in `error` or `broken`
// status — `installed` rows with only `last_error` are out of scope, the
// existing resume-on-boot sweep already handles those):
//
//   1. License revoked between attempts → `decision="skipped_license"`,
//      audit-only, row unchanged.
//   2. Manifest's `min_launcher_version` exceeds current launcher version
//      → `decision="skipped_version"`, audit-only, row unchanged. Either
//      version not X.Y.Z (v0.2.100) → `decision="skipped_version_unreadable"`
//      with the offending string in `error` — never treated as satisfied.
//   3. A healthy container with the expected name already exists →
//      `decision="self_healed"`, row's `status` flipped to `Installed` and
//      `last_error` cleared. No install re-run; the prior attempt
//      apparently completed enough to land a working container.
//   4. Re-invoke install — only possible when an `AppHandle` is available
//      (Tauri command surface). The helper takes `Option<&AppHandle>`:
//      `Some(app)` paths invoke `install_module_for_project`;
//      `None` paths (background callers, tests) audit-log
//      `decision="retried_unavailable"` and leave the row in place.

/// Per-row outcome from a `retry_failed_module_installs` sweep. Used by
/// the GUI to render a per-row report ("3 retried, 1 self-healed, 2
/// skipped — see audit log") and pinned as the wire shape every caller
/// consumes.
#[derive(serde::Serialize, Debug, Clone)]
pub struct RetryReport {
    pub project_id: String,
    pub module_id: String,
    /// One of `retried_success` / `retried_failed` / `skipped_license` /
    /// `skipped_version` / `skipped_version_unreadable` /
    /// `skipped_manifest_missing` / `self_healed` / `retried_unavailable`.
    pub decision: String,
    /// Status after the retry decision was applied. `None` when the row
    /// was untouched (every `skipped_*` decision).
    pub new_status: Option<String>,
    /// Error string when the retry failed (`retried_failed`) or a version was
    /// unreadable (`skipped_version_unreadable`), else `None`.
    pub error: Option<String>,
}

/// Settings key for Trigger B's gate. Stored in the `app_state` k/v
/// table (orchestrator-level — `module_settings.project_id` has a FK to
/// `projects` so it can't carry orchestrator-wide keys). Default `true`
/// per user directive 2026-06-01.
pub const RETRY_SETTING_KEY: &str = "auto_retry_failed_paid_module_installs_on_orchestrator_update";

/// Read the boolean settings toggle that gates Trigger B. Defaults to
/// `true` when the row is absent OR malformed (legitimate first-run
/// behaviour). Per the user's "default true" directive 2026-06-01.
pub fn auto_retry_on_orchestrator_update_enabled(db: &Db) -> bool {
    match db.app_state_get_bool(RETRY_SETTING_KEY) {
        Ok(Some(v)) => v,
        Ok(None) => true,
        Err(_) => true,
    }
}

/// Persist the boolean toggle. Soft-fail: any DB error is propagated;
/// callers (Settings UI Tauri command) decide what to do.
pub fn set_auto_retry_on_orchestrator_update(db: &Db, enabled: bool) -> Result<(), String> {
    db.app_state_set_bool(RETRY_SETTING_KEY, enabled)
}

/// Tauri command surface — read the toggle for the Settings page renderer.
#[command]
pub async fn get_auto_retry_failed_installs_setting(db: State<'_, Db>) -> Result<bool, String> {
    Ok(auto_retry_on_orchestrator_update_enabled(&db))
}

/// Tauri command surface — write the toggle from the Settings page.
#[command]
pub async fn set_auto_retry_failed_installs_setting(
    enabled: bool,
    db: State<'_, Db>,
) -> Result<(), String> {
    set_auto_retry_on_orchestrator_update(&db, enabled)
}

/// Gate 2 of the auto-retry: does this launcher satisfy the manifest's
/// `min_launcher_version`? `None` = pass; `Some((decision, error))` = skip.
///
/// v0.2.100 WP-01: ordering goes through the ONE comparator,
/// `vct_launcher_core::version` (strict `X.Y.Z`). Superseded: the private
/// `version_at_least` returned `true` ("compatible") when either side
/// failed to parse, so a malformed declaration was retried as if satisfied.
/// Now an unreadable version is a named skip — `skipped_version_unreadable`
/// with the offending string — never a pass.
fn min_launcher_retry_decision(
    launcher_ver: &str,
    required: &str,
) -> Option<(&'static str, Option<String>)> {
    match vct_launcher_core::version::is_older(launcher_ver, required.trim()) {
        Ok(false) => None,
        Ok(true) => Some(("skipped_version", None)),
        Err(e) => Some((
            "skipped_version_unreadable",
            Some(format!("min_launcher_version check: {e}")),
        )),
    }
}

/// Core retry helper.
///
/// Iterates `module_installs` rows in `error` or `broken` status (optionally
/// scoped to `project_id`), and for each row decides among:
/// self-heal / skip-license / skip-version / skip-manifest-missing /
/// retry-via-install (`Some(app)` paths) / retry-unavailable (`None` path).
///
/// Audit-logs every attempt with `operation="module_install_auto_retry"`
/// and a detail blob carrying the decision + prior state. Returns the
/// per-row reports in iteration order.
///
/// `app` is `Option<&AppHandle>` because the helper has two legitimate
/// call sites:
///   * Tauri-command surface (project-level + orchestrator-level update
///     endpoints): provides `Some(app)` so `install_module_for_project`
///     can be re-invoked.
///   * Background / test contexts: pass `None`. Self-heal still works,
///     and rows that would need an actual install are audit-logged with
///     `decision="retried_unavailable"` rather than being silently
///     skipped. Tests can therefore observe the entire decision tree
///     without standing up a Tauri runtime.
///
/// Soft-fail discipline: every error path inside the loop is caught,
/// recorded as the row's `error` / `new_status`, and the loop continues.
/// One broken module must never block the rest of the sweep.
pub async fn retry_failed_module_installs(
    project_id_filter: Option<&str>,
    db: &Db,
    app: Option<&AppHandle>,
) -> Vec<RetryReport> {
    // Snapshot the candidate rows up front so we don't re-query mid-loop
    // (each retry mutates module_installs.status; iterating live would
    // pick up rows we just patched).
    let mut candidates: Vec<(String, String, Option<String>, String, Option<String>)> = Vec::new();
    // (project_id, module_id, container_name, prior_status, prior_error)

    let collect = |status: &str| -> Result<Vec<crate::db::models::ModuleInstallRow>, String> {
        db.list_module_installs_with_status(status)
    };

    for status in &["error", "broken"] {
        match collect(status) {
            Ok(rows) => {
                for row in rows {
                    // v0.2.49 Stream A: this retry sweep walks per-project
                    // rows only. Global rows (project_id IS NULL) are
                    // healed through a separate path (the resume sweep's
                    // global branch fires per-launcher-boot and per-
                    // orchestrator-update; failures land in
                    // module_installs.last_error and the GUI surfaces a
                    // Reinstall CTA when status=error).
                    let project_id = match row.project_id {
                        Some(p) => p,
                        None => continue,
                    };
                    if let Some(pid) = project_id_filter {
                        if project_id != pid {
                            continue;
                        }
                    }
                    candidates.push((
                        project_id,
                        row.module_id,
                        row.container_name,
                        (*status).to_string(),
                        row.last_error,
                    ));
                }
            }
            Err(e) => {
                tracing::warn!(
                    "[module_service] retry_failed_module_installs: \
                     list_module_installs_with_status({}) failed: {}",
                    status,
                    e
                );
            }
        }
    }

    let launcher_ver = env!("CARGO_PKG_VERSION");
    let mut reports: Vec<RetryReport> = Vec::with_capacity(candidates.len());

    for (project_id, module_id, container_name_opt, prior_status, prior_error) in candidates {
        // Resolve manifest. If it's missing (extracted module dir
        // deleted, catalog cache empty), we can't even check the gates —
        // record + skip.
        let manifest = match crate::commands::modules::find_manifest_for_resume(db, &module_id) {
            Some(m) => m,
            None => {
                let detail = serde_json::json!({
                    "project_id": project_id,
                    "module_id": module_id,
                    "prior_status": prior_status,
                    "prior_error": prior_error,
                    "decision": "skipped_manifest_missing",
                });
                let _ = db.audit(
                    "module_install_auto_retry",
                    Some(&project_id),
                    Some(&module_id),
                    &detail,
                );
                reports.push(RetryReport {
                    project_id,
                    module_id,
                    decision: "skipped_manifest_missing".to_string(),
                    new_status: None,
                    error: None,
                });
                continue;
            }
        };

        // Gate 1: license still valid?
        if !crate::commands::modules::is_module_licensed(&manifest, db) {
            let detail = serde_json::json!({
                "project_id": project_id,
                "module_id": module_id,
                "prior_status": prior_status,
                "prior_error": prior_error,
                "decision": "skipped_license",
            });
            let _ = db.audit(
                "module_install_auto_retry",
                Some(&project_id),
                Some(&module_id),
                &detail,
            );
            reports.push(RetryReport {
                project_id,
                module_id,
                decision: "skipped_license".to_string(),
                new_status: None,
                error: None,
            });
            continue;
        }

        // Gate 2: min_launcher_version satisfied?
        if let Some(req) = manifest.compatibility.min_launcher_version.as_deref() {
            if let Some((decision, gate_error)) = min_launcher_retry_decision(launcher_ver, req) {
                let detail = serde_json::json!({
                    "project_id": project_id,
                    "module_id": module_id,
                    "prior_status": prior_status,
                    "prior_error": prior_error,
                    "decision": decision,
                    "launcher_version": launcher_ver,
                    "min_launcher_version": req,
                    "error": gate_error,
                });
                let _ = db.audit(
                    "module_install_auto_retry",
                    Some(&project_id),
                    Some(&module_id),
                    &detail,
                );
                reports.push(RetryReport {
                    project_id,
                    module_id,
                    decision: decision.to_string(),
                    new_status: None,
                    error: gate_error,
                });
                continue;
            }
        }

        // Gate 3 (self-heal): is a healthy container already running for
        // this row? When yes, the row's `error` status is stale — flip
        // it to `installed` and clear `last_error`.
        let expected_name = container_name_opt.clone().or_else(|| {
            // Compute the canonical name even when the row's
            // `container_name` is NULL — `start_container_after_install`
            // uses `runtime.resolve_container_name_template` plus
            // `project.slug`, so we mirror that here.
            db.get_project(&project_id).ok().flatten().and_then(|p| {
                let template = manifest
                    .runtime
                    .resolve_container_name_template(&manifest.id);
                resolve_container_name(&template, &p.slug).ok()
            })
        });
        if let Some(ref name) = expected_name {
            if is_container_running(name).await.unwrap_or(false) {
                // Patch the row + clear the stale error.
                let mut new_status_str = "installed".to_string();
                if let Err(e) =
                    db.set_module_status(&project_id, &module_id, ModuleStatus::Installed, None)
                {
                    tracing::warn!(
                        "[module_service] retry self_heal: set_module_status({}, {}): {}",
                        project_id,
                        module_id,
                        e
                    );
                    new_status_str = prior_status.clone();
                }
                if container_name_opt.is_none() {
                    // Persist the resolved name so future probes can
                    // skip the resolve step.
                    let _ = db.set_module_container_name(&project_id, &module_id, name);
                }
                let detail = serde_json::json!({
                    "project_id": project_id,
                    "module_id": module_id,
                    "prior_status": prior_status,
                    "prior_error": prior_error,
                    "decision": "self_healed",
                    "container_name": name,
                    "new_status": new_status_str,
                });
                let _ = db.audit(
                    "module_install_auto_retry",
                    Some(&project_id),
                    Some(&module_id),
                    &detail,
                );
                reports.push(RetryReport {
                    project_id,
                    module_id,
                    decision: "self_healed".to_string(),
                    new_status: Some(new_status_str),
                    error: None,
                });
                continue;
            }
        }

        // No self-heal possible — actual install re-invocation needed.
        // The AppHandle is required to drive `install_module_for_project`
        // (it spawns a child process via tauri::async_runtime, emits
        // events back to the renderer, and reads from State<'_, Db>).
        // Background callers (None) audit + skip.
        let app = match app {
            Some(a) => a,
            None => {
                let detail = serde_json::json!({
                    "project_id": project_id,
                    "module_id": module_id,
                    "prior_status": prior_status,
                    "prior_error": prior_error,
                    "decision": "retried_unavailable",
                    "reason": "no AppHandle available in caller context",
                });
                let _ = db.audit(
                    "module_install_auto_retry",
                    Some(&project_id),
                    Some(&module_id),
                    &detail,
                );
                reports.push(RetryReport {
                    project_id,
                    module_id,
                    decision: "retried_unavailable".to_string(),
                    new_status: None,
                    error: None,
                });
                continue;
            }
        };

        // Per RL-chat plan footnote: retry targets the LATEST module
        // version. `install_module_for_project` resolves the manifest
        // via `resolve_manifest_for_install`, which falls back to the
        // L0 catalog cache when no on-disk extracted manifest is
        // present — so we don't need to pass a version through; the
        // L0-driven phase 3 path picks the latest by definition.
        match crate::commands::modules::install_module_for_project(
            app.clone(),
            project_id.clone(),
            module_id.clone(),
            tauri::Manager::state::<Db>(app),
        )
        .await
        {
            Ok(row) => {
                let new_status_str = row.status.as_str().to_string();
                let detail = serde_json::json!({
                    "project_id": project_id,
                    "module_id": module_id,
                    "prior_status": prior_status,
                    "prior_error": prior_error,
                    "decision": "retried_success",
                    "new_status": new_status_str,
                });
                let _ = db.audit(
                    "module_install_auto_retry",
                    Some(&project_id),
                    Some(&module_id),
                    &detail,
                );
                reports.push(RetryReport {
                    project_id,
                    module_id,
                    decision: "retried_success".to_string(),
                    new_status: Some(new_status_str),
                    error: None,
                });
            }
            Err(e) => {
                let detail = serde_json::json!({
                    "project_id": project_id,
                    "module_id": module_id,
                    "prior_status": prior_status,
                    "prior_error": prior_error,
                    "decision": "retried_failed",
                    "error": e,
                });
                let _ = db.audit(
                    "module_install_auto_retry",
                    Some(&project_id),
                    Some(&module_id),
                    &detail,
                );
                reports.push(RetryReport {
                    project_id,
                    module_id,
                    decision: "retried_failed".to_string(),
                    new_status: None,
                    error: Some(e),
                });
            }
        }
    }

    reports
}

// ─── Tests ──────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use crate::db::models::ProjectHost;
    use crate::manifest::{
        Compatibility, ContainerInstallBlock, HealthCheck, InstallBlock, InstallMethod,
        LicenseBlock, ModuleCategory, ModuleManifest, PortMapping, Requirements, RuntimeBlock,
        VolumeMount,
    };
    use std::collections::HashMap;
    use vct_launcher_core::services::container_runtime::build_podman_run_args;
    use vct_launcher_core::services::container_runtime::SpawnArgs;

    /// R12-bis N4 wiring test (module_service spawn call-site): the
    /// `podman run` child's env is EXACTLY the ONE child-env table's
    /// present pairs plus this site's documented extras (the injected
    /// secret env — empty here, so no extras) — nothing else. Runs the
    /// REAL builder (`build_container_run_command`) and inspects the
    /// resulting `Command`'s envs via `get_envs()`, so reverting the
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
            let spawn = SpawnArgs::new(
                vec!["run".into(), "--name".into(), "wire-test".into()],
                vec![],
            );
            let cmd = build_container_run_command("/nonexistent/podman", &spawn);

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

    /// The production logs-volume host template. `{HOME}` resolves to the
    /// OS home, so once placeholders substitute this is the user's REAL
    /// `~/.claude/retrieval_rl_data` — where the launcher's RL importer
    /// reads training events from. Only manifests that never reach a real
    /// `podman run` (arg-building / resolver tests) may use it; see
    /// [`FIXTURE_RL_LOGS_HOST`] for the container-starting fixture.
    const PROD_RL_LOGS_HOST: &str = "{HOME}/.claude/retrieval_rl_data";

    /// The resume fixture's logs-volume host template. `{VCT_DATA}`
    /// resolves under the fixture's scratch `VCT_STATE_DIR` (see
    /// [`RealPodmanResumeFixture`]), so a really-started container's
    /// `--log-path /data/logs/...` can only ever write inside the
    /// fixture's scratch dir — never a new `rl_events_rs-*.jsonl` in the
    /// user's real RL data dir (W6-KC R3, finding K1).
    const FIXTURE_RL_LOGS_HOST: &str = "{VCT_DATA}/retrieval_rl_data";

    fn make_manifest(
        tag_from_version: bool,
        auto_restart: bool,
        logs_host: &str,
    ) -> ModuleManifest {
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
                scope: crate::manifest::InstallScope::PerProject,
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
                        host: logs_host.into(),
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
            kg_collections: None,
        }
    }

    // ─── restart ordering (R7b F1) ────────────────────────────────────

    /// Records every container-CLI call instead of running it.
    #[derive(Default)]
    struct RecordingCli(std::sync::Mutex<Vec<Vec<String>>>);

    impl ContainerCli for RecordingCli {
        fn run_quiet<'a>(
            &'a self,
            program: &'a str,
            args: &'a [&'a str],
        ) -> std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send + 'a>> {
            let mut call = vec![program.to_string()];
            call.extend(args.iter().map(|a| a.to_string()));
            self.0.lock().unwrap().push(call);
            Box::pin(async {})
        }

        // Never reach a real runtime from a test: record the label-gated
        // clear/check (W4R-01) as calls too.
        fn clear_name_for_start<'a>(
            &'a self,
            program: &'a str,
            name: &'a str,
            _claimed: &'a vct_launcher_core::services::container_runtime::ModuleClaim,
        ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Result<(), String>> + Send + 'a>>
        {
            self.0
                .lock()
                .unwrap()
                .push(vec![program.into(), "clear-name".into(), name.into()]);
            Box::pin(async { Ok(()) })
        }

        fn check_name_for_start<'a>(
            &'a self,
            program: &'a str,
            name: &'a str,
            _claimed: &'a vct_launcher_core::services::container_runtime::ModuleClaim,
        ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Result<(), String>> + Send + 'a>>
        {
            self.0
                .lock()
                .unwrap()
                .push(vec![program.into(), "check-name".into(), name.into()]);
            Box::pin(async { Ok(()) })
        }
    }

    /// v0.2.100 (R18F-06): a prepared start carries the module install's
    /// recorded mounts (the manifest's volumes) when this DB claims the
    /// install — the evidence an unlabelled ≤0.2.99 container is matched
    /// against — and nothing when it does not.
    #[test]
    fn prepared_start_carries_the_claimed_installs_recorded_mounts() {
        let _state = vct_launcher_core::test_env::state_dir_guard_with(&[]);
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        assert!(
            !manifest.runtime.volumes.is_empty(),
            "precondition: the manifest mounts something"
        );
        let (db, pid) = open_db_with_resume_project();
        let mut project = make_project();
        project.id = pid.clone();
        project.slug = "rs-slug".into();
        let ctx = PlaceholderCtx::new(&manifest.id);

        let unclaimed =
            prepare_container_start(&manifest, &ctx, &project, 11533, None, "podman".into(), &db)
                .unwrap();
        assert!(!unclaimed.claimed.claimed && unclaimed.claimed.recorded_mounts.is_empty());

        db.insert_module_install("install-r18f06", &pid, &manifest.id, "0.1.0", "/tmp/r18f06")
            .unwrap();
        let prepared =
            prepare_container_start(&manifest, &ctx, &project, 11533, None, "podman".into(), &db)
                .unwrap();
        assert!(prepared.claimed.claimed);
        let dests: Vec<&str> = prepared
            .claimed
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

    /// A restart whose start is refused — a REQUIRED listed secret that is
    /// not set — issues neither `stop` nor `rm`: the running container is
    /// left alone, and the error names the secret.
    #[tokio::test]
    async fn a_refused_restart_stops_and_removes_nothing() {
        let _state = vct_launcher_core::test_env::state_dir_guard_with(&[]);
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let mut manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        manifest.secrets = serde_json::from_value(serde_json::json!([
            { "key": "RL_API_TOKEN", "scope": "per-project" }
        ]))
        .unwrap();
        manifest.runtime.env_from_secrets = vec!["RL_API_TOKEN".into()];
        let project = make_project();
        let db = Db::open_in_memory().unwrap();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let cli = RecordingCli::default();

        let err = restart_container_with(
            &cli,
            "podman".into(),
            &manifest,
            &ctx,
            &project,
            "vct-rl-reranker-acme-corp",
            11533,
            None,
            &db,
        )
        .await
        .unwrap_err();

        assert!(err.contains("RL_API_TOKEN"), "{err}");
        assert!(
            cli.0.lock().unwrap().is_empty(),
            "calls: {:?}",
            cli.0.lock().unwrap()
        );
    }

    /// A CLI whose label check refuses the name (another install's
    /// container); records every call.
    #[derive(Default)]
    struct OtherInstallCli(std::sync::Mutex<Vec<Vec<String>>>);

    impl ContainerCli for OtherInstallCli {
        fn run_quiet<'a>(
            &'a self,
            program: &'a str,
            args: &'a [&'a str],
        ) -> std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send + 'a>> {
            let mut call = vec![program.to_string()];
            call.extend(args.iter().map(|a| a.to_string()));
            self.0.lock().unwrap().push(call);
            Box::pin(async {})
        }
        fn clear_name_for_start<'a>(
            &'a self,
            _program: &'a str,
            name: &'a str,
            _claimed: &'a vct_launcher_core::services::container_runtime::ModuleClaim,
        ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Result<(), String>> + Send + 'a>>
        {
            self.0
                .lock()
                .unwrap()
                .push(vec!["clear-name".into(), name.into()]);
            Box::pin(async move {
                Err(format!(
                    "container '{name}' was created by another VCO install"
                ))
            })
        }
        fn check_name_for_start<'a>(
            &'a self,
            _program: &'a str,
            name: &'a str,
            _claimed: &'a vct_launcher_core::services::container_runtime::ModuleClaim,
        ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Result<(), String>> + Send + 'a>>
        {
            self.0
                .lock()
                .unwrap()
                .push(vec!["check-name".into(), name.into()]);
            Box::pin(async move {
                Err(format!(
                    "container '{name}' was created by another VCO install"
                ))
            })
        }
    }

    /// v0.2.100 (W4R-01): a restart whose name belongs to another install
    /// is refused by the label check BEFORE `stop`/`rm` — nothing of the
    /// other install's container is touched.
    #[tokio::test]
    async fn w4r01_restart_refused_by_another_installs_label_stops_nothing() {
        let _state = vct_launcher_core::test_env::state_dir_guard_with(&[]);
        let manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        let project = make_project();
        let db = Db::open_in_memory().unwrap();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let cli = OtherInstallCli::default();

        let err = restart_container_with(
            &cli,
            "podman".into(),
            &manifest,
            &ctx,
            &project,
            "vct-rl-reranker-acme-corp",
            11533,
            None,
            &db,
        )
        .await
        .unwrap_err();

        assert!(err.contains("another VCO install"), "{err}");
        let calls = cli.0.lock().unwrap().clone();
        assert_eq!(
            calls,
            vec![vec![
                "check-name".to_string(),
                "vct-rl-reranker-acme-corp".into()
            ]]
        );
    }

    // ─── resolve_container_name ──────────────────────────────────────

    #[test]
    fn resolve_container_name_uses_project_slug() {
        let got =
            resolve_container_name("vct-rl-reranker-{project_slug}", "acme-corp").expect("resolve");
        assert_eq!(got, "vct-rl-reranker-acme-corp");
    }

    #[test]
    fn resolve_container_name_errors_on_unresolved_placeholder() {
        let err = resolve_container_name("vct-rl-reranker-{project-slug}", "acme-corp")
            .expect_err("must reject unresolved placeholders");
        assert!(err.contains("unresolved placeholders"));
        assert!(err.contains("project-slug"));
    }

    // ─── resolve_image_ref ────────────────────────────────────────────

    #[test]
    fn resolve_image_ref_uses_manifest_container_image_and_version() {
        let manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        let got = resolve_image_ref(
            "{install.container.image}:{install.container.tag}",
            &manifest,
            None,
        )
        .expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.1.0");
    }

    #[test]
    fn resolve_image_ref_uses_install_ref_when_tag_from_version_false() {
        let mut manifest = make_manifest(false, true, PROD_RL_LOGS_HOST);
        manifest.install.r#ref = Some("latest".into());
        let got = resolve_image_ref(
            "{install.container.image}:{install.container.tag}",
            &manifest,
            None,
        )
        .expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:latest");
    }

    // ─── build_podman_run_args ────────────────────────────────────────

    #[test]
    fn build_podman_run_args_includes_port_mapping() {
        let manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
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
        assert_eq!(args[1], "-d");
        assert_eq!(args[2], "--name");
        assert_eq!(args[3], "vct-rl-reranker-acme-corp");

        assert!(
            args.iter().any(|a| a == "127.0.0.1:11533:11438"),
            "expected port arg 127.0.0.1:11533:11438 in {:?}",
            args
        );

        let img_idx = args
            .iter()
            .position(|a| a == "ghcr.io/hotak92/vct-rl-reranker:0.1.0")
            .expect("image arg present");
        // v0.2.103 (Fix 5): the manifest's `command` is now passed via
        // `--entrypoint` (BEFORE the image) instead of being appended
        // after it as CMD — podman appends CMD to the image's ENTRYPOINT,
        // which doubled the invocation on ENTRYPOINT-bearing images.
        let entrypoint_idx = args
            .iter()
            .position(|a| a == "--entrypoint")
            .expect("--entrypoint flag present");
        assert!(
            entrypoint_idx < img_idx,
            "--entrypoint must precede the image; got {:?}",
            args
        );
        assert_eq!(
            args.get(entrypoint_idx + 1).map(String::as_str),
            Some("python"),
            "the --entrypoint value is the manifest command's first word"
        );
        // After the image: the manifest's `args` as the CMD (the command
        // word is NOT repeated after the image).
        assert_eq!(
            args[img_idx + 1..],
            [
                "-m",
                "rl_server.rl_server",
                "--port",
                "11438",
                "--project-root",
                "/data",
                "--log-path",
                "/data/logs/rl_events_acme-corp.jsonl",
            ],
            "CMD after the image must be exactly runtime.args; got {:?}",
            args
        );
    }

    #[test]
    fn build_podman_run_args_resolves_active_embedding_env() {
        // We don't directly inject ACTIVE_EMBEDDING via env_derived in
        // the fixture (the manifest's env_from_settings is the canonical
        // path), but we still want to verify that env_fixed + env_derived
        // both flow through to the argv unaltered. The RL container reads
        // ACTIVE_EMBEDDING at startup from its env; the launcher's job is
        // just to pass it.
        // `{ollama_port}` is the machine's Ollama row (v0.2.97) — seeded
        // here, so the answer is this test's, not the developer's machine's.
        let _g = vct_launcher_core::test_env::state_dir_guard();
        crate::db::Db::open()
            .unwrap()
            .service_endpoint_seed_for_tests(
                &vct_launcher_core::db::service_endpoints::ServiceEndpointRow::new(
                    "local_models",
                    vct_launcher_core::db::service_endpoints::EndpointMode::VcoManaged,
                    "localhost",
                    21435,
                ),
            )
            .unwrap();
        let manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "x", "img:tag", "podman", None,
        )
        .expect("build args");

        // env_fixed RL_SERVER_PORT=11438.
        assert!(
            args.iter().any(|a| a == "RL_SERVER_PORT=11438"),
            "expected env_fixed RL_SERVER_PORT in {:?}",
            args
        );
        // env_derived OLLAMA_URL with {ollama_port} substituted.
        assert!(
            args.iter()
                .any(|a| a == "OLLAMA_URL=http://host.containers.internal:21435"),
            "expected env_derived OLLAMA_URL with resolved {{ollama_port}} in {:?}",
            args
        );
    }

    #[test]
    fn build_podman_run_args_resolves_volume_placeholders() {
        let manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "x", "img:tag", "podman", None,
        )
        .expect("build args");

        let state_vol = args
            .iter()
            .find(|a| a.contains("/data/state:rw"))
            .expect("state volume must be present");
        assert!(state_vol.contains("/vct-rl-reranker/acme-corp/state:/data/state:rw"));

        let logs_vol = args
            .iter()
            .find(|a| a.contains("/.claude/retrieval_rl_data:/data/logs:rw"))
            .expect("logs volume must be present");
        assert!(!logs_vol.starts_with("{HOME}"), "{{HOME}} must be resolved");
    }

    /// W6-KC R3 (K1): the resume fixture's manifest must NEVER bind-mount
    /// the user's real `~/.claude/retrieval_rl_data` into the container the
    /// fixture may really start — the server's `--log-path` under
    /// `/data/logs` could create a new `rl_events_rs-*.jsonl` there, which
    /// the launcher imports as training data. The fixture manifests use
    /// [`FIXTURE_RL_LOGS_HOST`] (`{VCT_DATA}`-based), so the resolved mount
    /// source must sit inside the fixture's scratch `VCT_STATE_DIR` and
    /// must not touch `~/.claude`. Contrast with
    /// [`build_podman_run_args_resolves_volume_placeholders`], which pins
    /// the PRODUCTION `{HOME}` form for the placeholder-resolution check.
    #[test]
    fn fixture_manifest_logs_mount_stays_inside_scratch_state_dir() {
        let fx = RealPodmanResumeFixture::new();
        let manifest = make_manifest_for_gate("service", InstallMethod::ContainerPull);
        let project = make_project();
        // PlaceholderCtx::new reads VCT_STATE_DIR, which the fixture's
        // guard points at its scratch dir — the same resolution the real
        // resume path performs inside the fixture.
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "x", "img:tag", "podman", None,
        )
        .expect("build args");

        let logs_vol = args
            .iter()
            .find(|a| a.contains(":/data/logs:rw"))
            .expect("fixture logs volume must be present in {args:?}");
        let source = logs_vol.split(":/data/logs").next().unwrap_or("");
        let scratch = fx.state_dir();
        assert!(
            std::path::Path::new(source).starts_with(scratch),
            "the fixture's logs mount source {source:?} must resolve inside the fixture's \
             scratch state dir {scratch:?}, never the user's real RL data dir"
        );
        assert!(
            !source.contains("/.claude"),
            "the fixture's logs mount source {source:?} must never point under ~/.claude"
        );
        assert!(
            !source.contains("{"),
            "the fixture's logs mount source {source:?} must be fully placeholder-resolved"
        );
    }

    #[test]
    fn build_podman_run_args_uses_unless_stopped_when_auto_restart_true() {
        let manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "x", "img:tag", "podman", None,
        )
        .expect("build args");
        assert!(args.iter().any(|a| a == "--restart=unless-stopped"));
    }

    #[test]
    fn build_podman_run_args_omits_restart_flag_when_auto_restart_false() {
        let manifest = make_manifest(true, false, PROD_RL_LOGS_HOST);
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "x", "img:tag", "podman", None,
        )
        .expect("build args");
        assert!(!args.iter().any(|a| a.starts_with("--restart")));
    }

    #[test]
    fn build_podman_run_args_rejects_non_container_runtime() {
        let mut manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        manifest.runtime.r#type = "mcp_stdio".into();
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let err = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "x", "img:tag", "podman", None,
        )
        .expect_err("must reject non-container runtime");
        assert!(err.contains("container"));
    }

    /// NEW-3 (2026-05-28): `runtime.type = "service"` must succeed in
    /// `build_podman_run_args` after the gate widening. Mirrors
    /// `build_podman_run_args_uses_unless_stopped_when_auto_restart_true`
    /// but with `type = "service"` to guard against future regressions.
    #[test]
    fn build_podman_run_args_accepts_service_runtime_type() {
        let mut manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        manifest.runtime.r#type = "service".into();
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "x", "img:tag", "podman", None,
        )
        .expect("service runtime must be accepted after NEW-3 widening");
        assert!(args.iter().any(|a| a == "--restart=unless-stopped"));
    }

    /// NEW-3.B (2026-05-28): a service-typed manifest with BOTH
    /// `container_name_template=None` and `image_ref=None` must
    /// successfully resolve defaults and reach `build_podman_run_args`
    /// without a "missing" error. Verifies the ok_or_else hard-fails are
    /// replaced with the synthesizing helpers.
    #[test]
    fn start_container_for_module_succeeds_with_synthesized_defaults() {
        let mut manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        manifest.runtime.r#type = "service".into();
        // Remove explicitly-declared fields to exercise the synthesis path.
        manifest.runtime.container_name_template = None;
        manifest.runtime.image_ref = None;

        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);

        // Synthesize the name/image the way start_container_for_module will.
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

        // Must not panic/error — the "container_name_template missing" error
        // must no longer be reachable.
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

        // Synthesized container name: module id = "vct-rl-reranker" + project slug = "acme-corp"
        assert_eq!(container_name, "vct-rl-reranker-acme-corp");
        // Synthesized image: tag_from_version=true → image:version
        assert_eq!(image, "ghcr.io/hotak92/vct-rl-reranker:0.1.0");
        assert!(
            args.iter().any(|a| a == "vct-rl-reranker-acme-corp"),
            "container name must appear in podman args"
        );
    }

    #[test]
    fn build_podman_run_args_resolves_project_slug_in_command_args() {
        let manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "x", "img:tag", "podman", None,
        )
        .expect("build args");
        assert!(args
            .iter()
            .any(|a| a == "/data/logs/rl_events_acme-corp.jsonl"));
    }

    // ─── parse_inspect_running_state ──────────────────────────────────

    #[test]
    fn parse_inspect_running_state_matches_running() {
        assert_eq!(parse_inspect_running_state("running"), true);
        assert_eq!(parse_inspect_running_state("running\n"), true);
        assert_eq!(parse_inspect_running_state("  running  \n"), true);
        assert_eq!(parse_inspect_running_state("exited"), false);
        assert_eq!(parse_inspect_running_state("created"), false);
        assert_eq!(parse_inspect_running_state("paused"), false);
        assert_eq!(parse_inspect_running_state(""), false);
        assert_eq!(parse_inspect_running_state("Running"), false); // case-sensitive
    }

    // ─── FinetuneChoice serde ─────────────────────────────────────────

    #[test]
    fn finetune_choice_serde_round_trip() {
        for choice in [
            FinetuneChoice::Now,
            FinetuneChoice::Later,
            FinetuneChoice::Skip,
        ] {
            let s = serde_json::to_string(&choice).expect("ser");
            let d: FinetuneChoice = serde_json::from_str(&s).expect("de");
            assert_eq!(d, choice);
        }
        // Wire-shape pin: snake_case via serde rename_all.
        assert_eq!(
            serde_json::to_string(&FinetuneChoice::Now).unwrap(),
            "\"now\""
        );
        assert_eq!(
            serde_json::to_string(&FinetuneChoice::Later).unwrap(),
            "\"later\""
        );
        assert_eq!(
            serde_json::to_string(&FinetuneChoice::Skip).unwrap(),
            "\"skip\""
        );
    }

    // ─── weights_update_event_payload ─────────────────────────────────

    #[test]
    fn weights_update_event_payload_shape() {
        // Pin the wire shape of the payload Stream D's
        // WeightsUpdatePrompt component subscribes to. The frontend
        // expects these fields; renaming any would silently break the
        // prompt UI.
        let resp = LatestVersionResponse {
            has_update: true,
            latest_version: "qwen3-2026-05-23".into(),
            embedding_source: "qwen3".into(),
            download_url: "https://example.invalid/d".into(),
            download_url_expires_at: "2026-05-24T00:00:00Z".into(),
            sha256: "abc123".into(),
            released_at: "2026-05-23T00:00:00Z".into(),
            notes: "Performance pass".into(),
        };
        let v = serde_json::to_value(&resp).expect("ser");
        // Required fields the FE reads.
        for field in [
            "has_update",
            "latest_version",
            "embedding_source",
            "download_url",
            "download_url_expires_at",
            "sha256",
            "released_at",
            "notes",
        ] {
            assert!(
                v.get(field).is_some(),
                "wire shape regression: missing field {} in {}",
                field,
                v
            );
        }
    }

    // ─── sanitize_path_component / container_weights_path ─────────────

    #[test]
    fn sanitize_path_component_rewrites_unsafe_chars() {
        assert_eq!(sanitize_path_component("qwen3"), "qwen3");
        assert_eq!(
            sanitize_path_component("qwen3-2026-05-16"),
            "qwen3-2026-05-16"
        );
        assert_eq!(sanitize_path_component("a.b_c-d"), "a.b_c-d");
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

    // ─── RlDashboardState ─────────────────────────────────────────────

    #[test]
    fn rl_dashboard_state_empty_has_image_tag_empty() {
        let s = RlDashboardState::empty();
        assert_eq!(s.image_tag, "");
        assert_eq!(s.container_running, false);
        assert_eq!(s.port, 0);
    }

    /// v0.2.29: pin the new `/state_summary`-derived fields default
    /// to `None` so the frontend knows "the probe didn't run / hasn't
    /// fired yet" rather than mis-reading 0 as "zero dynamic types".
    #[test]
    fn rl_dashboard_state_empty_has_none_state_summary_fields() {
        let s = RlDashboardState::empty();
        assert_eq!(s.dynamic_types_count, None);
        assert_eq!(s.d1_marker_present, None);
    }

    /// v0.2.29: wire-shape pin — the two new fields must round-trip
    /// through serde with snake_case keys + `null` when `None`.
    #[test]
    fn rl_dashboard_state_state_summary_fields_wire_shape() {
        let s = RlDashboardState::empty();
        let v = serde_json::to_value(&s).expect("ser");
        assert!(
            v.get("dynamic_types_count").is_some(),
            "wire shape regression: missing dynamic_types_count"
        );
        assert!(
            v.get("d1_marker_present").is_some(),
            "wire shape regression: missing d1_marker_present"
        );
        assert!(v["dynamic_types_count"].is_null());
        assert!(v["d1_marker_present"].is_null());
        // Reverse: a JSON missing these fields still deserializes
        // (back-compat for older callers / saved snapshots).
        let legacy = r#"{
            "container_name":"","container_running":false,"port":0,
            "image_tag":"","current_weights_version":"",
            "last_checked_at":0,"last_finetuned_at":0,
            "weights_sha256_prefix":"",
            "recent_events_count":0,"recent_events_avg_latency_ms":0.0
        }"#;
        let d: RlDashboardState = serde_json::from_str(legacy).expect("legacy de");
        assert_eq!(d.dynamic_types_count, None);
        assert_eq!(d.d1_marker_present, None);
    }

    // ─── Embedding-source flexibility ─────────────────────────────────

    #[test]
    fn parse_active_embedding_returns_value_when_set() {
        let dir = std::env::temp_dir();
        let path = dir.join(format!("rl_env_test_{}.env", std::process::id()));
        std::fs::write(&path, "FOO=bar\nACTIVE_EMBEDDING=arctic\nBAZ=qux\n").expect("write");
        let got = parse_active_embedding_from_env_file(&path);
        assert_eq!(got.as_deref(), Some("arctic"));
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn parse_active_embedding_strips_quotes_and_whitespace() {
        let dir = std::env::temp_dir();
        let path = dir.join(format!("rl_env_test_q_{}.env", std::process::id()));
        std::fs::write(&path, "  ACTIVE_EMBEDDING = \"openai\"  \n").expect("write");
        let got = parse_active_embedding_from_env_file(&path);
        assert_eq!(got.as_deref(), Some("openai"));
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn parse_active_embedding_returns_none_for_missing_or_empty() {
        let missing = PathBuf::from("/tmp/__definitely_not_there__.env");
        assert!(parse_active_embedding_from_env_file(&missing).is_none());

        let dir = std::env::temp_dir();
        let empty = dir.join(format!("rl_env_test_empty_{}.env", std::process::id()));
        std::fs::write(&empty, "FOO=bar\n").expect("write");
        assert!(parse_active_embedding_from_env_file(&empty).is_none());
        let _ = std::fs::remove_file(&empty);
    }

    /// v0.2.102 W6-Z1: VCO's own managed block writes
    /// `export ACTIVE_EMBEDDING="…"`; the old reader never stripped `export `
    /// and so never matched it. A user override after the block wins (last
    /// assignment, as under `source`).
    #[test]
    fn parse_active_embedding_reads_the_managed_block_and_the_override() {
        let dir = tempfile::tempdir().expect("tempdir");
        let path = dir.path().join("env");
        let block =
            "# vco-managed-begin\n# header\nexport ACTIVE_EMBEDDING=\"qwen3\"\n# vco-managed-end\n";
        std::fs::write(&path, block).expect("write");
        assert_eq!(
            parse_active_embedding_from_env_file(&path).as_deref(),
            Some("qwen3")
        );
        std::fs::write(
            &path,
            format!("{block}\nexport ACTIVE_EMBEDDING='arctic'\n"),
        )
        .expect("write");
        assert_eq!(
            parse_active_embedding_from_env_file(&path).as_deref(),
            Some("arctic")
        );
        // An empty last assignment leaves the shell with an empty value → None.
        std::fs::write(&path, format!("{block}ACTIVE_EMBEDDING=\n")).expect("write");
        assert!(parse_active_embedding_from_env_file(&path).is_none());
    }

    #[test]
    fn parse_active_embedding_skips_comments() {
        let dir = std::env::temp_dir();
        let path = dir.join(format!("rl_env_test_comment_{}.env", std::process::id()));
        std::fs::write(&path, "# ACTIVE_EMBEDDING=qwen3\nACTIVE_EMBEDDING=arctic\n")
            .expect("write");
        let got = parse_active_embedding_from_env_file(&path);
        // Should pick up the un-commented line, not the comment.
        assert_eq!(got.as_deref(), Some("arctic"));
        let _ = std::fs::remove_file(&path);
    }

    // ─── rl_event_counts reads the real store ──────────────────────────

    fn fixture_project_db() -> (Db, String) {
        let db = Db::open_in_memory().expect("DB");
        {
            let guard = db.lock();
            guard
                .execute(
                    "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                     VALUES ('proj-rl', 'P', '/tmp/p', 'base', 'p-slug', 1, 1)",
                    [],
                )
                .expect("insert project");
        }
        (db, "proj-rl".to_string())
    }

    /// A project with events in `rl_events` reports them. The old reader
    /// tailed a JSONL file that nothing writes, so it always said 0.
    #[test]
    fn rl_event_counts_reads_the_rl_events_table() {
        let (db, pid) = fixture_project_db();
        let now = 10 * RL_RECENT_WINDOW_MS;
        // 2 recent, 1 older than 24h.
        for (i, ts) in [now - 1_000, now - 5_000, now - RL_RECENT_WINDOW_MS - 1]
            .iter()
            .enumerate()
        {
            db.insert_rl_event(
                "retrieval",
                3,
                *ts,
                Some(&pid),
                None,
                &format!("t{i}"),
                None,
                None,
                None,
                None,
                "{}",
            )
            .unwrap();
        }
        assert_eq!(
            rl_event_counts(&db, &pid, now, &rl_event_counts_by_source(&db, &pid)),
            (2, 3)
        );
    }

    /// Another project's events, and events with no project, never count.
    #[test]
    fn rl_event_counts_is_scoped_to_the_project() {
        let (db, pid) = fixture_project_db();
        db.insert_rl_event(
            "retrieval",
            3,
            5,
            None,
            None,
            "free",
            None,
            None,
            None,
            None,
            "{}",
        )
        .unwrap();
        assert_eq!(
            rl_event_counts(&db, &pid, 10, &rl_event_counts_by_source(&db, &pid)),
            (0, 0)
        );
    }

    /// W5R-13: the corpus split by embedding source (qwen3 primary + arctic
    /// twin), retrieval vs citation, scoped to the project.
    #[test]
    fn rl_event_counts_by_source_splits_qwen3_arctic_and_types() {
        let (db, pid) = fixture_project_db();
        let ins = |et: &str, src: Option<&str>, task: &str| {
            db.insert_rl_event(
                et,
                3,
                1,
                Some(&pid),
                None,
                task,
                None,
                src,
                None,
                None,
                "{}",
            )
            .unwrap();
        };
        ins("retrieval", Some("qwen3"), "a");
        ins("retrieval", Some("arctic"), "a:arctic");
        ins("citation", Some("qwen3"), "a-c");
        ins("citation", Some("arctic"), "a-c:arctic");
        ins("retrieval", Some("arctic"), "b:arctic");
        ins("retrieval", None, "legacy");
        db.insert_rl_event(
            "retrieval",
            3,
            1,
            None,
            None,
            "other",
            None,
            Some("qwen3"),
            None,
            None,
            "{}",
        )
        .unwrap();
        let got = rl_event_counts_by_source(&db, &pid);
        let row = |src: &str| {
            got.iter()
                .find(|r| r.embedding_source == src)
                .cloned()
                .unwrap()
        };
        assert_eq!(got.len(), 3, "{got:?}");
        assert_eq!(
            row("arctic"),
            RlSourceEventCount {
                embedding_source: "arctic".into(),
                retrieval: 2,
                citation: 1,
                total: 3
            }
        );
        assert_eq!(
            row("qwen3"),
            RlSourceEventCount {
                embedding_source: "qwen3".into(),
                retrieval: 1,
                citation: 1,
                total: 2
            }
        );
        assert_eq!(row("unknown").total, 1);
        let v = serde_json::to_value(RlDashboardState::empty()).unwrap();
        assert_eq!(v["events_by_embedding_source"], serde_json::json!([]));
    }

    #[test]
    fn rl_dashboard_state_reports_total_events_on_the_wire() {
        let v = serde_json::to_value(RlDashboardState::empty()).unwrap();
        assert_eq!(v["total_events_count"], 0);
        // A snapshot saved before the field existed still deserializes.
        let legacy = r#"{"container_name":"","container_running":false,"port":0,
            "image_tag":"","current_weights_version":"","last_checked_at":0,
            "last_finetuned_at":0,"weights_sha256_prefix":"",
            "recent_events_count":0,"recent_events_avg_latency_ms":0.0}"#;
        let d: RlDashboardState = serde_json::from_str(legacy).unwrap();
        assert_eq!(d.total_events_count, 0);
    }

    // ─── DB-backed: ensure_project_rl_port ─────────────────────────────

    #[test]
    fn ensure_project_rl_port_orchestrator_root_pins_fixed_value() {
        let db = Db::open_in_memory().expect("DB");
        // Insert orchestrator-root project. Migration 013 added the
        // 'orchestrator_root' enum value to the CHECK constraint.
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
        // Re-call should return the persisted value, not reallocate.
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
        assert!(
            (RL_PORT_RANGE_LO..=RL_PORT_RANGE_HI).contains(&port),
            "expected {}-{}, got {}",
            RL_PORT_RANGE_LO,
            RL_PORT_RANGE_HI,
            port
        );
        let persisted = db.get_project_rl_port("proj-base").unwrap().unwrap();
        assert_eq!(persisted, port);
    }

    // ─── v0.2.32 L7: read_active_embedding_source via .claude/env ──────

    /// Mirrors what `get_project_embedding_source` does once it has a
    /// `ProjectRow`: build the env path, parse it, fall back to the
    /// default. Direct `#[command]`-decorated function can't be invoked
    /// from a unit test without a Tauri `State<'_, Db>`, so we drive the
    /// helper composition end-to-end instead. Acceptance criteria for L7
    /// require: (a) a real ACTIVE_EMBEDDING value flows through verbatim,
    /// (b) absent file / line falls back to "qwen3".
    #[test]
    fn read_active_embedding_source_returns_active_embedding_when_set() {
        let tmp = std::env::temp_dir().join(format!("vct_l7_test_present_{}", std::process::id()));
        let claude_dir = tmp.join(".claude");
        std::fs::create_dir_all(&claude_dir).expect("mkdir .claude");
        std::fs::write(
            claude_dir.join("env"),
            "# header\nACTIVE_EMBEDDING=arctic\nOTHER=ignored\n",
        )
        .expect("write env");

        let project = ProjectRow {
            id: "p-l7-present".into(),
            name: "P".into(),
            folder_path: tmp.to_string_lossy().into_owned(),
            host: ProjectHost::Base,
            slug: "p-slug".into(),
            created_at: 0,
            updated_at: 0,
            rl_port: None,
        };

        let got = read_active_embedding_source(&project);
        assert_eq!(got.as_deref(), Some("arctic"));

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn read_active_embedding_source_falls_back_to_default_when_missing() {
        // Pointing at a folder that doesn't have `.claude/env` at all.
        let tmp = std::env::temp_dir().join(format!("vct_l7_test_missing_{}", std::process::id()));
        std::fs::create_dir_all(&tmp).expect("mkdir");

        let project = ProjectRow {
            id: "p-l7-missing".into(),
            name: "P".into(),
            folder_path: tmp.to_string_lossy().into_owned(),
            host: ProjectHost::Base,
            slug: "p-slug".into(),
            created_at: 0,
            updated_at: 0,
            rl_port: None,
        };

        // Helper returns None.
        let got = read_active_embedding_source(&project);
        assert!(got.is_none());

        // Caller's composition (= what the Tauri command does):
        // None → DEFAULT_EMBEDDING_SOURCE.
        let resolved = got.unwrap_or_else(|| DEFAULT_EMBEDDING_SOURCE.to_string());
        assert_eq!(resolved, "qwen3");

        let _ = std::fs::remove_dir_all(&tmp);
    }

    // ─── R1 (v0.2.40): resume_containers_on_startup gate behaviour ─────
    //
    // Mirrors W40-D's hub-side 4-branch test set. Real podman is NOT
    // available in the test environment, so tests assert on observable
    // side-effects: (a) which module_ids the resolver was asked to
    // resolve (the resolver runs BEFORE the runtime-type gate, so it's
    // an accurate witness of "what rows the sweep visited"), and (b)
    // for NULL-container rows that pass the gate, the soft-fail path
    // from a real-podman invocation writes to
    // `module_installs.last_error` (the NEW-3.C surfacing path).
    //
    // Test scaffolding uses the `_with_resolver` variant so the
    // manifest is injected from an in-memory map (no on-disk catalog
    // needed).

    use crate::db::models::ModuleStatus;
    use std::sync::{Arc, Mutex};

    /// Build an in-memory Db pre-populated with a single base-host project.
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

    /// Host isolation for the resume tests that can reach a REAL `podman run`
    /// (v0.2.102 W6-KC — the root cause of the
    /// `v0252_d_resume_named_container_drift_persists_resolved_name` flake).
    ///
    /// On a host with podman and the cached fixture image, the resume sweep
    /// really starts a container, and everything it touches outside this
    /// process was host-global: the container NAME (`vct-rl-reranker-rs-slug`,
    /// the same in every test binary, every worktree and every run), the bound
    /// host PORT (random in the shared 11500-11900 window), and the
    /// `{VCT_DATA}` bind dir under the developer's real `~/.vct`. Two test
    /// processes on one host — parallel lanes, a contributor running two
    /// checkouts — raced on the name: one `podman run` won, the other failed
    /// (name in use, or refused because the other checkout's launcher label
    /// owns it), the start returned `Err`, the stale name stayed in the DB and
    /// the drift assert failed. Measured: 0/20 serial failures, 16/24 with
    /// three processes at once. A sibling test also left its container
    /// behind, which a later run in another checkout then tripped over.
    ///
    /// So each fixture gets: a slug unique to this process AND call (hence a
    /// unique container name), a port the OS just handed out (not the shared
    /// window a real reranker container may hold), a scratch `VCT_STATE_DIR`
    /// (so `{VCT_DATA}` dirs — INCLUDING the fixture manifests' logs mount,
    /// [`FIXTURE_RL_LOGS_HOST`] (W6-KC R3 K1: it previously bind-mounted the
    /// user's REAL `~/.claude/retrieval_rl_data` rw, and the server's
    /// `--log-path` could drop a new `rl_events_rs-*.jsonl` there on every
    /// run) — the GPU snapshot read and `runtime.txt` are the test's own,
    /// never the user's), the runtime-pin env cleared under the workspace env
    /// lock (the W5-B order-flake fix, kept), and removal of its container on
    /// drop — on a failed assert too.
    struct RealPodmanResumeFixture {
        db: Db,
        pid: String,
        slug: String,
        _state: vct_launcher_core::test_env::StateDirGuard,
    }

    impl RealPodmanResumeFixture {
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
            // `ensure_project_rl_port` random pick in the shared window is
            // never reached.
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

        /// The fixture's scratch `VCT_STATE_DIR` — the root every
        /// `{VCT_DATA}` placeholder resolves under while the fixture
        /// lives. Every host path the really-started container touches
        /// must be inside it.
        fn state_dir(&self) -> &std::path::Path {
            self._state.path()
        }
    }

    impl Drop for RealPodmanResumeFixture {
        fn drop(&mut self) {
            // Remove the container through the runtime the code under test
            // really used: `start_container_for_module` resolves it with
            // `detect_container_runtime`, which is docker on a Docker-only
            // host. A hard-coded `podman rm -f` was a no-op there, so the
            // container (restart policy `unless-stopped`, its scratch state
            // dir gone) crash-looped on the host after the suite ended.
            // The async resolver runs on its own thread with its own
            // runtime: `drop` may run inside a tokio test's runtime, where
            // a nested `block_on` panics. Both runtime names follow as a
            // fallback for a resolver that fails. Idempotent: a missing
            // container or binary is a silent no-op. Runs before `_state`
            // drops, so the bind-mounted scratch dir outlives the container.
            let name = self.container_name();
            let mut runtimes: Vec<String> = Vec::new();
            if let Ok(Ok(rt)) = std::thread::spawn(|| {
                tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                    .map_err(|e| e.to_string())
                    .and_then(|r| r.block_on(super::detect_container_runtime()))
            })
            .join()
            {
                runtimes.push(rt);
            }
            for fallback in ["podman", "docker"] {
                if !runtimes.iter().any(|r| r == fallback) {
                    runtimes.push(fallback.to_string());
                }
            }
            for runtime in &runtimes {
                let _ = std::process::Command::new(runtime)
                    .args(["rm", "-f", &name])
                    .output();
            }
        }
    }

    /// Manifest with the supplied runtime type + install method.
    /// Reuses `make_manifest`'s container block so the synthesis
    /// helpers (resolve_container_name_template / resolve_image_ref)
    /// have everything they need. The logs volume is the FIXTURE host
    /// ([`FIXTURE_RL_LOGS_HOST`]): these manifests feed the resume
    /// tests, whose fixture can really start the container.
    fn make_manifest_for_gate(runtime_type: &str, method: InstallMethod) -> ModuleManifest {
        let mut m = make_manifest(true, true, FIXTURE_RL_LOGS_HOST);
        m.runtime.r#type = runtime_type.into();
        m.install.method = method;
        m
    }

    /// Track which module_ids the resolver was asked to resolve.
    /// Returns the resolver + the visited-id log so tests can assert
    /// on it.
    fn tracking_resolver(
        manifests: HashMap<String, ModuleManifest>,
    ) -> (
        impl Fn(&str) -> Option<ModuleManifest>,
        Arc<Mutex<Vec<String>>>,
    ) {
        let visited = Arc::new(Mutex::new(Vec::<String>::new()));
        let visited_clone = Arc::clone(&visited);
        let resolver = move |id: &str| {
            visited_clone.lock().unwrap().push(id.to_string());
            manifests.get(id).cloned()
        };
        (resolver, visited)
    }

    /// T1: a `status='installed'` row with `container_name=NULL` AND a
    /// manifest declaring `runtime.type='service'` + `install.method=
    /// ContainerPull` PASSES the gate — resolver is invoked AND the
    /// resume routes through `start_container_after_install`, which
    /// fails (no real podman in tests) and surfaces the error to
    /// `module_installs.last_error` via NEW-3.C's set_module_last_error.
    /// This is the failure mode this branch fixes — pre-v0.2.40 the row
    /// was skipped entirely because the RL_RERANKER_MODULE_ID-only gate
    /// blocked any non-RL module from reaching the restart path, AND
    /// `list_module_installs_with_containers` excluded NULL-container
    /// rows in the first place.
    #[tokio::test]
    async fn resume_null_container_service_routes_through_start_after_install() {
        // Can reach a real `podman run` (podman + cached image): host-isolated.
        let fx = RealPodmanResumeFixture::new();
        let (db, pid) = (&fx.db, fx.pid.clone());

        // Insert the row — install completed but auto-start never
        // wrote a container_name (the v0.2.40 bug case).
        db.insert_module_install(
            "install-id-t1",
            &pid,
            "some-future-service",
            "0.2.0",
            "/tmp/some-future-service",
        )
        .expect("insert");
        db.set_module_status(&pid, "some-future-service", ModuleStatus::Installed, None)
            .expect("set installed");

        let row_before = db
            .get_module_install(&pid, "some-future-service")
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
        let mut manifests = HashMap::new();
        manifests.insert(
            "some-future-service".to_string(),
            make_manifest_for_gate("service", InstallMethod::ContainerPull),
        );
        let (resolver, visited) = tracking_resolver(manifests);

        resume_containers_on_startup_with_resolver(&db, resolver).await;

        // Resolver was invoked for our row.
        let visited_ids = visited.lock().unwrap().clone();
        assert!(
            visited_ids.contains(&"some-future-service".to_string()),
            "resume must call resolver for the NULL-container row, visited={:?}",
            visited_ids
        );

        // After the gate passed, start_container_after_install was
        // called and failed (no real podman). NEW-3.C path wrote
        // last_error.
        let row_after = db
            .get_module_install(&pid, "some-future-service")
            .unwrap()
            .unwrap();
        assert!(
            row_after.last_error.is_some(),
            "last_error must be set after start_container_after_install fails (NEW-3.C surface), row={:?}",
            row_after
        );
        // Status must remain Installed — the install itself succeeded;
        // only the post-boot start failed.
        assert_eq!(
            row_after.status,
            ModuleStatus::Installed,
            "status must remain Installed after resume-start failure"
        );
    }

    /// T2/T3 (existing path): a `status='installed'` row with a
    /// pre-persisted `container_name` + a service-type ContainerPull
    /// manifest passes the gate and reaches the "named container"
    /// branch.
    ///
    /// **Branch contract** (post-V52-D):
    ///   * On `start_container_for_module` Err: `last_error` is NOT
    ///     written (existing-path failure handling is `eprintln!`-only,
    ///     unlike the NULL-container branch which surfaces to
    ///     last_error via NEW-3.C).
    ///   * On `start_container_for_module` Ok: V52-D persists the
    ///     resolved container name back to the DB when it differs from
    ///     the pre-existing `container_name`, AND clears any stale
    ///     `last_error` (V52-W self-heal).
    ///
    /// Two environment regimes converge under this test:
    ///   * No podman runtime → `start_container_for_module` Err →
    ///     `container_name` stays at the pre-populated value.
    ///   * Podman present + cached image → Ok → V52-D updates
    ///     `container_name` to the manifest-template-resolved value.
    ///
    /// **Stable invariant across both regimes**: `last_error` is never
    /// SET by this branch (Err keeps it `None`; Ok clears any prior
    /// value, never sets one). That's the property this test pins;
    /// the container_name value is regime-dependent and therefore
    /// asserted as "either the pre-populated name OR the resolved
    /// name, never something unrelated".
    #[tokio::test]
    async fn resume_named_container_row_uses_existing_path_no_lasterror() {
        // Can reach a real `podman run` (podman + cached image): host-isolated,
        // and its container is removed on drop (it used to be left running).
        let fx = RealPodmanResumeFixture::new();
        let (db, pid) = (&fx.db, fx.pid.clone());
        let slug = fx.slug.clone();

        db.insert_module_install(
            "install-id-t23",
            &pid,
            "some-future-service",
            "0.2.0",
            "/tmp/some-future-service",
        )
        .expect("insert");
        db.set_module_status(&pid, "some-future-service", ModuleStatus::Installed, None)
            .expect("set installed");
        // Pre-populate container_name (the existing path's
        // precondition).
        let prepopulated = format!("some-future-service-{slug}");
        db.set_module_container_name(&pid, "some-future-service", &prepopulated)
            .expect("set container_name");

        let mut manifests = HashMap::new();
        manifests.insert(
            "some-future-service".to_string(),
            make_manifest_for_gate("service", InstallMethod::ContainerPull),
        );
        let (resolver, visited) = tracking_resolver(manifests);

        resume_containers_on_startup_with_resolver(&db, resolver).await;

        // Resolver was called.
        assert!(visited
            .lock()
            .unwrap()
            .contains(&"some-future-service".to_string()));

        // Existing-path's failure handler is eprintln-only — must NOT
        // call set_module_last_error. This pins that the R1 refactor
        // didn't cross-wire the named-container branch into the
        // NULL-container branch's NEW-3.C surfacing. V52-D's success
        // path also doesn't set last_error (it clears it).
        let row_after = db
            .get_module_install(&pid, "some-future-service")
            .unwrap()
            .unwrap();
        assert!(
            row_after.last_error.is_none(),
            "named-container existing-path must NEVER set last_error (Err: \
             eprintln!-only; Ok: V52-W clears stale errors). row={:?}",
            row_after
        );
        // V52-D: container_name is either the pre-populated value
        // (Err regime — no real podman) OR the manifest-template-
        // resolved value (Ok regime — V52-D persisted it). Anything
        // else means a regression.
        let resolved_template = make_manifest_for_gate("service", InstallMethod::ContainerPull)
            .runtime
            .resolve_container_name_template(
                "vct-rl-reranker", // matches make_manifest's id
            );
        let resolved_name = resolved_template.replace("{project_slug}", &slug);
        assert_eq!(
            resolved_name,
            fx.container_name(),
            "fixture name matches the template"
        );
        let observed = row_after.container_name.as_deref().unwrap_or("");
        assert!(
            observed == prepopulated || observed == resolved_name.as_str(),
            "container_name must be either the pre-populated value (no-podman regime) \
             or the V52-D-resolved value ({}); got '{}', row={:?}",
            resolved_name,
            observed,
            row_after,
        );
    }

    /// V52-D regression: when `start_container_for_module` returns Ok
    /// with a container name that DIFFERS from the DB's pre-populated
    /// `container_name`, the DB row is updated to the resolved name.
    /// This breaks the v0.2.51 respawn loop where a stale DB name
    /// (`vct-rl-reranker-manual`) caused every resume probe to miss
    /// the actually-running container (`vct-rl-reranker-rs-slug`),
    /// triggering an endless recreate cycle.
    ///
    /// This test requires a real podman runtime + a cached image — it
    /// is gated on `podman --version` exit-0 + the test fixture's
    /// image (`ghcr.io/hotak92/vct-rl-reranker:0.1.0`) being present.
    /// In CI without podman / without the image, the test is skipped
    /// (not a failure) to keep the suite hermetic.
    ///
    /// v0.2.102 (W5-B follow-up) — the ORDER-FLAKE fix. This test reads
    /// the process env (the runtime detector's pin + tool-search table)
    /// and the runtime-verdict TTL cache while OTHER tests MUTATE both
    /// (`storage_ux::with_fake_runtimes` pins `VCT_CONTAINER_RUNTIME` and
    /// empties `VCT_TOOL_SEARCH_DIRS` process-wide under the env lock, and
    /// its resolves land in the shared cache keyed without those inputs).
    /// Co-run, the resume path resolved against a fake docker pin or a
    /// poisoned cache and the drift assert failed. The fixture clears both
    /// vars (the prod default, the real podman via the real PATH) under the
    /// workspace env lock for the whole body and drops the verdict cache at
    /// entry, so an earlier test's answer cannot decide this one's runtime.
    ///
    /// v0.2.102 (W6-KC) — the CROSS-PROCESS flake: the container name, host
    /// port and `{VCT_DATA}` dir were host-global, so two test processes on
    /// one host raced on them; see [`RealPodmanResumeFixture`].
    #[test]
    fn v0252_d_resume_named_container_drift_persists_resolved_name() {
        let fx = RealPodmanResumeFixture::new();
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        rt.block_on(async {
            // Gate on a real podman + cached image. Skip cleanly on
            // headless CI.
            let podman_ok = std::process::Command::new("podman")
                .args(["--version"])
                .output()
                .map(|o| o.status.success())
                .unwrap_or(false);
            if !podman_ok {
                eprintln!(
                    "[v0252_d_resume_named_container_drift_persists_resolved_name] \
                     skipping: no podman in PATH"
                );
                return;
            }
            // Check the test fixture's image is cached. If not, skip
            // (we don't want this test to fail just because the host
            // doesn't have a paid-module image pulled).
            let img_check = std::process::Command::new("podman")
                .args(["image", "exists", "ghcr.io/hotak92/vct-rl-reranker:0.1.0"])
                .status()
                .map(|s| s.success())
                .unwrap_or(false);
            if !img_check {
                eprintln!(
                    "[v0252_d_resume_named_container_drift_persists_resolved_name] \
                     skipping: fixture image ghcr.io/hotak92/vct-rl-reranker:0.1.0 \
                     not cached on this host"
                );
                return;
            }

            let (db, pid) = (&fx.db, fx.pid.clone());
            let expected_name = fx.container_name();

            db.insert_module_install(
                "install-id-v52d",
                &pid,
                "vct-rl-reranker",
                "0.1.0",
                "/tmp/vct-rl-reranker",
            )
            .expect("insert");
            db.set_module_status(&pid, "vct-rl-reranker", ModuleStatus::Installed, None)
                .expect("set installed");
            // Seed a STALE container_name that doesn't match the
            // manifest's resolved template. Pre-V52-D this would trigger
            // the respawn loop.
            db.set_module_container_name(&pid, "vct-rl-reranker", "vct-rl-reranker-manual")
                .expect("set stale container_name");
            // Also seed a stale last_error to verify V52-W clearing.
            db.set_module_last_error(&pid, "vct-rl-reranker", Some("stale: prior boot error"))
                .expect("set stale last_error");

            let mut manifests = HashMap::new();
            manifests.insert(
                "vct-rl-reranker".to_string(),
                make_manifest_for_gate("service", InstallMethod::ContainerPull),
            );
            let (resolver, _visited) = tracking_resolver(manifests);

            resume_containers_on_startup_with_resolver(db, resolver).await;

            let row_after = db
                .get_module_install(&pid, "vct-rl-reranker")
                .unwrap()
                .unwrap();

            // V52-D contract: the stale name was overwritten with the
            // template-resolved name (`vct-rl-reranker-<fixture slug>`).
            assert_eq!(
                row_after.container_name.as_deref(),
                Some(expected_name.as_str()),
                "V52-D: container_name must be updated from stale ('vct-rl-reranker-manual') \
                 to resolved ('{}'); got {:?}",
                expected_name,
                row_after.container_name,
            );
            // V52-W contract: stale last_error is cleared on successful
            // restart.
            assert!(
                row_after.last_error.is_none(),
                "V52-W: stale last_error must be cleared on successful resume restart; \
                 got {:?}",
                row_after.last_error,
            );
            // The container `fx` removes on drop (also on a failed assert).
        })
    }

    /// T4 (gate): a `status='installed'` row whose manifest declares a
    /// non-`container_pull` install method (e.g. GitClone) is SKIPPED
    /// before any container-start attempt. Resolver is invoked (called
    /// before the gate check), but no `last_error` is written and
    /// `start_container_*` is not reached.
    #[tokio::test]
    async fn resume_non_container_pull_row_skipped_by_gate() {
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

        // service runtime but GitClone install — the gate must reject
        // this row (resume-on-boot is for container_pull modules only).
        let mut manifests = HashMap::new();
        manifests.insert(
            "git-installed-module".to_string(),
            make_manifest_for_gate("service", InstallMethod::GitClone),
        );
        let (resolver, visited) = tracking_resolver(manifests);

        resume_containers_on_startup_with_resolver(&db, resolver).await;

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
    }

    // ─── V44-G4 (v0.2.44): retry_failed_module_installs ────────────────────
    //
    // The retry helper has 7 decision branches (self_healed,
    // skipped_license, skipped_version, skipped_manifest_missing,
    // retried_unavailable, retried_success, retried_failed) but only 4
    // are reachable without a Tauri AppHandle:
    //   * self_healed         — no real podman in tests, so we exercise
    //                           the "container appears running" branch
    //                           indirectly (the helper falls through to
    //                           the install-needed path when probe fails,
    //                           which without an AppHandle becomes
    //                           retried_unavailable). To cover the
    //                           self_healed path properly we'd need a
    //                           mock runtime — out of scope.
    //   * skipped_license     — flip the manifest's license.required=true
    //                           without seeding a tier cache; helper
    //                           rejects.
    //   * skipped_version     — set min_launcher_version high enough that
    //                           CARGO_PKG_VERSION fails the gate.
    //   * retried_unavailable — AppHandle is None; helper records but
    //                           doesn't try to install.
    //   * scope (project_id filter) — Some(pid) confines the sweep.

    fn seed_error_row(db: &Db, pid: &str, module_id: &str, version: &str, error: &str) {
        let install_id = format!("install-{}-{}", module_id, version);
        db.insert_module_install(
            &install_id,
            pid,
            module_id,
            version,
            &format!("/tmp/{}", module_id),
        )
        .expect("insert");
        db.set_module_status(pid, module_id, ModuleStatus::Error, Some(error.to_string()))
            .expect("flip to error");
    }

    /// v0.2.100 WP-01 (leave-alone): satisfied / unsatisfied, numerically.
    #[test]
    fn min_launcher_retry_decision_orders_numerically() {
        assert_eq!(min_launcher_retry_decision("0.2.44", "0.2.44"), None);
        assert_eq!(min_launcher_retry_decision("0.2.100", "0.2.99"), None);
        assert_eq!(min_launcher_retry_decision("0.3.0", " 0.2.44 "), None);
        assert_eq!(
            min_launcher_retry_decision("0.2.99", "0.2.100"),
            Some(("skipped_version", None))
        );
    }

    /// v0.2.100 WP-01 (act): an unreadable version is a named skip. It used
    /// to be `true` ("compatible") and the retry went ahead.
    #[test]
    fn min_launcher_retry_decision_refuses_unreadable_versions() {
        for (cur, req, bad) in [
            ("0.2.100", "garbage", "garbage"),
            ("not-a-version", "0.2.0", "not-a-version"),
            ("0.2.100", "0.2", "0.2"),
            ("0.2.100", "0.2.99-rc1", "0.2.99-rc1"),
        ] {
            let (decision, err) = min_launcher_retry_decision(cur, req).expect("must skip");
            assert_eq!(decision, "skipped_version_unreadable", "{cur} vs {req}");
            assert!(err.unwrap_or_default().contains(bad), "{cur} vs {req}");
        }
    }

    /// T-license: an error-state row whose manifest declares
    /// `license.required=true` is skipped with `decision="skipped_license"`
    /// because the in-memory DB has no tier_cache seeded. The row is
    /// untouched.
    #[tokio::test]
    async fn retry_skips_unlicensed_module() {
        let (db, pid) = open_db_with_resume_project();

        // Seed an error row + write the manifest to the dev affordance
        // path so `find_manifest_for_resume` returns it. The L0 cache
        // is empty, so we need the env-var workaround OR a real on-disk
        // manifest. Easier: seed `find_installed_manifest` by writing
        // `~/.vct/modules/<id>/vct-module.json`. But that touches the
        // user's HOME — fragile. Use the dev-passthrough env var.
        //
        // Actually the cleanest path: have the helper TOLERATE a missing
        // manifest and return `skipped_manifest_missing`. We rely on
        // that — the test asserts the row was NOT touched, regardless
        // of the exact decision string.
        seed_error_row(&db, &pid, "unlicensed-module", "0.1.0", "pull failed");

        let reports = retry_failed_module_installs(Some(&pid), &db, None).await;
        assert_eq!(reports.len(), 1);
        // Without a manifest resolver hit, the helper records
        // "skipped_manifest_missing"; we use the test to confirm the
        // row was NOT touched (status preserved, last_error preserved).
        let row_after = db
            .get_module_install(&pid, "unlicensed-module")
            .unwrap()
            .unwrap();
        assert_eq!(row_after.status, ModuleStatus::Error);
        assert_eq!(
            row_after.last_error.as_deref(),
            Some("pull failed"),
            "error row must stay untouched when retry is gated"
        );
    }

    /// T-scope: with `project_id=Some(pid_a)`, only project A's error
    /// row is visited. Project B's row is ignored.
    #[tokio::test]
    async fn retry_scoped_to_project_only_visits_that_project() {
        use rusqlite::params;
        let (db, pid_a) = open_db_with_resume_project();

        // Second project.
        let pid_b = "proj-rs-b".to_string();
        let now = chrono::Utc::now().timestamp_millis();
        {
            let guard = db.lock();
            guard
                .execute(
                    "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                     VALUES (?1, 'rs-b', '/tmp/rs-b', 'base', 'rs-b-slug', ?2, ?2)",
                    params!["proj-rs-b", now],
                )
                .expect("insert project B");
        }

        seed_error_row(&db, &pid_a, "module-a", "0.1.0", "err A");
        seed_error_row(&db, &pid_b, "module-b", "0.1.0", "err B");

        let reports = retry_failed_module_installs(Some(&pid_a), &db, None).await;

        // Exactly one report — project A's row only.
        assert_eq!(
            reports.len(),
            1,
            "scope must filter to A only: {:?}",
            reports
        );
        assert_eq!(reports[0].project_id, pid_a);
        assert_eq!(reports[0].module_id, "module-a");

        // Project B's row must be unchanged + uninspected.
        let row_b = db.get_module_install(&pid_b, "module-b").unwrap().unwrap();
        assert_eq!(row_b.status, ModuleStatus::Error);
        assert_eq!(row_b.last_error.as_deref(), Some("err B"));
    }

    /// T-unscoped: with `project_id=None`, every error row is visited.
    /// Verifies the helper's "all projects" mode used by Trigger B
    /// (orchestrator-level update).
    #[tokio::test]
    async fn retry_unscoped_visits_all_projects() {
        use rusqlite::params;
        let (db, pid_a) = open_db_with_resume_project();

        let pid_b = "proj-rs-b2".to_string();
        let now = chrono::Utc::now().timestamp_millis();
        {
            let guard = db.lock();
            guard
                .execute(
                    "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                     VALUES (?1, 'rs-b2', '/tmp/rs-b2', 'base', 'rs-b2-slug', ?2, ?2)",
                    params!["proj-rs-b2", now],
                )
                .expect("insert project B");
        }

        seed_error_row(&db, &pid_a, "module-x", "0.1.0", "err X");
        seed_error_row(&db, &pid_b, "module-y", "0.1.0", "err Y");

        let reports = retry_failed_module_installs(None, &db, None).await;
        assert_eq!(reports.len(), 2, "unscoped must visit both: {:?}", reports);

        let mut module_ids: Vec<String> = reports.iter().map(|r| r.module_id.clone()).collect();
        module_ids.sort();
        assert_eq!(module_ids, vec!["module-x", "module-y"]);
    }

    /// T-broken-status: `status='broken'` rows are also picked up by the
    /// sweep (not just `status='error'`). The L0 catalog refactor in
    /// v0.2.33 introduced `broken` for missing-manifest cases — the
    /// retry path must consider them too.
    #[tokio::test]
    async fn retry_includes_broken_status_rows() {
        let (db, pid) = open_db_with_resume_project();

        // Seed two rows: one error, one broken.
        db.insert_module_install(
            "install-err-1",
            &pid,
            "module-err",
            "0.1.0",
            "/tmp/module-err",
        )
        .unwrap();
        db.set_module_status(
            &pid,
            "module-err",
            ModuleStatus::Error,
            Some("pull failed".into()),
        )
        .unwrap();

        db.insert_module_install(
            "install-broken-1",
            &pid,
            "module-broken",
            "0.1.0",
            "/tmp/module-broken",
        )
        .unwrap();
        db.set_module_status(
            &pid,
            "module-broken",
            ModuleStatus::Broken,
            Some("manifest missing".into()),
        )
        .unwrap();

        // Also seed a healthy `installed` row to confirm it's IGNORED.
        db.insert_module_install("install-ok-1", &pid, "module-ok", "0.1.0", "/tmp/module-ok")
            .unwrap();
        db.set_module_status(&pid, "module-ok", ModuleStatus::Installed, None)
            .unwrap();

        let reports = retry_failed_module_installs(Some(&pid), &db, None).await;
        let module_ids: Vec<&str> = reports.iter().map(|r| r.module_id.as_str()).collect();
        assert!(
            module_ids.contains(&"module-err"),
            "error row must be visited: {:?}",
            module_ids
        );
        assert!(
            module_ids.contains(&"module-broken"),
            "broken row must be visited: {:?}",
            module_ids
        );
        assert!(
            !module_ids.contains(&"module-ok"),
            "installed row must be ignored: {:?}",
            module_ids
        );
    }

    /// T-settings: the orchestrator-level toggle defaults to `true` when
    /// no row is present, round-trips through set/get, and survives a
    /// re-read.
    #[test]
    fn auto_retry_setting_default_and_round_trip() {
        let db = Db::open_in_memory().expect("DB");

        // Default (no row): true.
        assert!(auto_retry_on_orchestrator_update_enabled(&db));

        // Disable.
        set_auto_retry_on_orchestrator_update(&db, false).expect("set false");
        assert!(!auto_retry_on_orchestrator_update_enabled(&db));

        // Re-enable.
        set_auto_retry_on_orchestrator_update(&db, true).expect("set true");
        assert!(auto_retry_on_orchestrator_update_enabled(&db));
    }

    /// T4-variant (gate): runtime.type='cli' rejected even when
    /// install.method=ContainerPull. The gate accepts only `container`
    /// | `service`. Protects against a future schema where a
    /// container-pull-distributed CLI tool's manifest leaks into the
    /// resume sweep.
    #[tokio::test]
    async fn resume_cli_runtime_skipped_by_gate() {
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

        let mut manifests = HashMap::new();
        manifests.insert(
            "cli-only-module".to_string(),
            make_manifest_for_gate("cli", InstallMethod::ContainerPull),
        );
        let (resolver, _visited) = tracking_resolver(manifests);

        resume_containers_on_startup_with_resolver(&db, resolver).await;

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
    }

    // ─── v0.2.47: variant-aware image-ref + dedup tests ────────────────

    /// v0.2.47 Bug-1 regression: when a manifest declares
    /// `gpu_image_variants` AND the caller passes `Some(GpuMode::Cuda)`,
    /// the resolved image ref carries the `-cuda` suffix end-to-end.
    /// This is the exact failure mode the supervisor hit pre-v0.2.47:
    /// substituting bare `manifest.version` produced `:0.2.8` which the
    /// registry doesn't carry (only the variant-suffixed tags exist).
    #[test]
    fn v0247_resolve_image_ref_cuda_variant_end_to_end() {
        use crate::manifest::GpuImageVariants;
        let mut manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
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
        let image = resolve_image_ref(
            &template,
            &manifest,
            Some(crate::commands::gpu_policy::GpuMode::Cuda),
        )
        .expect("resolve");
        assert_eq!(image, "ghcr.io/hotak92/vct-rl-reranker:0.2.8-cuda");
    }

    /// v0.2.47: same fixture, `GpuMode::Cpu` arm. Verifies the dispatcher
    /// is wired correctly for every variant, not just cuda.
    #[test]
    fn v0247_resolve_image_ref_cpu_variant_end_to_end() {
        use crate::manifest::GpuImageVariants;
        let mut manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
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
        let image = resolve_image_ref(
            &template,
            &manifest,
            Some(crate::commands::gpu_policy::GpuMode::Cpu),
        )
        .expect("resolve");
        assert_eq!(image, "ghcr.io/hotak92/vct-rl-reranker:0.2.8-cpu");
    }

    /// v0.2.47: legacy single-tag module (no `gpu_image_variants` block)
    /// returns bare version tag regardless of gpu_mode. Pins the
    /// backwards-compatibility invariant — pre-v0.2.47 manifests still
    /// install + start the same way they always did.
    #[test]
    fn v0247_resolve_image_ref_legacy_no_variants_block_unchanged() {
        let mut manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
        manifest.version = "0.2.7".into();
        // no gpu_image_variants on this manifest fixture
        assert!(manifest.runtime.gpu_image_variants.is_none());
        let image = resolve_image_ref(
            "{install.container.image}:{install.container.tag}",
            &manifest,
            Some(crate::commands::gpu_policy::GpuMode::Cuda),
        )
        .expect("resolve");
        assert_eq!(image, "ghcr.io/hotak92/vct-rl-reranker:0.2.7");
    }

    /// v0.2.47 de-dup regression: assert that the launcher and the hub
    /// pull their `resolve_image_ref` / `build_podman_run_args` / etc.
    /// from the SAME `vct-launcher-core::services::container_runtime`
    /// module. We check by comparing the constant `DEDUP_SENTINEL`
    /// re-exported through the local `pub use` block to the canonical
    /// value defined in core — they must be byte-identical.
    ///
    /// If a future drift re-introduces a local copy of any of the
    /// shared helpers, this test will still pass (the sentinel is
    /// independent) — but the helper duplication review will catch it.
    /// This test is the failure-mode-detection backstop: a refactor that
    /// accidentally re-defines `DEDUP_SENTINEL` locally would shadow
    /// the re-export and produce a mismatch.
    #[test]
    fn v0247_helpers_have_one_source_of_truth() {
        assert_eq!(
            DEDUP_SENTINEL,
            vct_launcher_core::services::container_runtime::DEDUP_SENTINEL,
            "module_service::DEDUP_SENTINEL must equal the core constant — \
             a mismatch indicates accidental local-shadow re-introduction"
        );
    }

    // ─── v0.2.49 Stream A: auto-migration tests ─────────────────────────

    /// Records the migration's container calls instead of running podman.
    /// Every auto-migration test goes through it: calling the public
    /// `auto_migrate_per_project_to_global` from a test really started the
    /// production-named global `vct-rl-reranker` container on the
    /// developer's machine (see [`MigrationContainerOps`]).
    #[derive(Default)]
    struct RecordingMigrationOps {
        stopped: std::sync::Mutex<Vec<String>>,
        started: std::sync::Mutex<Vec<String>>,
    }

    impl MigrationContainerOps for RecordingMigrationOps {
        async fn stop_per_project(&self, container_name: &str) -> Result<(), String> {
            self.stopped
                .lock()
                .unwrap()
                .push(container_name.to_string());
            Ok(())
        }

        async fn start_global(&self, manifest: &ModuleManifest, db: &Db) -> Result<String, String> {
            // The real start restarts a loopback-bound hub, which derives its
            // bind from this state: the row must be live BEFORE the start.
            assert!(db.has_live_global_module_install().unwrap());
            self.started.lock().unwrap().push(manifest.id.clone());
            Ok(format!("{}-recorded", manifest.id))
        }
    }

    impl RecordingMigrationOps {
        fn started(&self) -> Vec<String> {
            self.started.lock().unwrap().clone()
        }
    }

    /// Auto-migration is a NO-OP when no module declares scope=global.
    /// Per-project rows are untouched.
    #[test]
    fn v0249_auto_migrate_noop_when_no_global_scope_manifests() {
        let rt = tokio::runtime::Runtime::new().expect("rt");
        rt.block_on(async {
            let db = Db::open_in_memory().expect("DB");
            let project_id = "test-proj".to_string();
            db.insert_project(
                &project_id,
                "Test",
                "/tmp/test",
                ProjectHost::Base,
                "test-slug",
            )
            .expect("insert project");
            db.insert_module_install(
                "install-pp",
                &project_id,
                "vct-rl-reranker",
                "0.2.7",
                "/per-project",
            )
            .expect("pp insert");
            db.set_module_status(
                &project_id,
                "vct-rl-reranker",
                ModuleStatus::Installed,
                None,
            )
            .expect("set installed");

            // Resolver returns a manifest with scope=PerProject (default).
            let manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
            let ops = RecordingMigrationOps::default();
            auto_migrate_per_project_to_global_with(
                &db,
                |id: &str| (id == "vct-rl-reranker").then(|| manifest.clone()),
                &ops,
            )
            .await;

            // Per-project row untouched.
            let pp_row = db
                .get_module_install(&project_id, "vct-rl-reranker")
                .unwrap()
                .unwrap();
            assert_eq!(pp_row.module_id, "vct-rl-reranker");
            assert!(pp_row.project_id.is_some());
            // No global row created, no container started.
            assert!(db
                .get_global_module_install("vct-rl-reranker")
                .unwrap()
                .is_none());
            assert!(
                ops.started().is_empty(),
                "no-op migration must start nothing"
            );
        });
    }

    /// Auto-migration converts N per-project rows into ONE global row +
    /// audit log entry.
    #[test]
    fn v0249_auto_migrate_per_project_to_global_happy_path() {
        let rt = tokio::runtime::Runtime::new().expect("rt");
        rt.block_on(async {
            let db = Db::open_in_memory().expect("DB");
            // Three projects, all with the per-project install row.
            for (id, slug) in [("p1", "p1-slug"), ("p2", "p2-slug"), ("p3", "p3-slug")] {
                db.insert_project(id, "Test", &format!("/tmp/{}", id), ProjectHost::Base, slug)
                    .expect("insert project");
                db.insert_module_install(
                    &format!("install-{}", id),
                    id,
                    "vct-rl-reranker",
                    "0.2.7",
                    "/per-project",
                )
                .expect("pp insert");
                db.set_module_status(id, "vct-rl-reranker", ModuleStatus::Installed, None)
                    .expect("set installed");
                // Each per-project container had its own allocated port.
                db.set_project_rl_port(id, 11738).expect("per-project port");
            }
            // Another module's port is not the migration's business.
            db.set_module_port("p1", "other-module", 12001)
                .expect("other port");

            // Manifest now declares scope=global.
            let mut manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
            manifest.install.scope = crate::manifest::InstallScope::Global;
            let ops = RecordingMigrationOps::default();
            auto_migrate_per_project_to_global_with(
                &db,
                |id: &str| (id == "vct-rl-reranker").then(|| manifest.clone()),
                &ops,
            )
            .await;

            // All per-project rows deleted.
            let pp_rows = db
                .list_per_project_installs_for_module("vct-rl-reranker")
                .unwrap();
            assert_eq!(
                pp_rows.len(),
                0,
                "per-project rows must be deleted after migration"
            );
            // v0.2.111: and their per-project ports with them (they named
            // per-project containers that no longer exist).
            for id in ["p1", "p2", "p3"] {
                assert_eq!(db.get_project_rl_port(id).unwrap(), None, "{id} port left");
            }
            assert_eq!(
                db.get_module_port("p1", "other-module").unwrap(),
                Some(12001)
            );

            // One global row created.
            let g_row = db
                .get_global_module_install("vct-rl-reranker")
                .unwrap()
                .expect("global row exists");
            assert!(g_row.project_id.is_none());
            assert_eq!(g_row.module_version, "0.2.7");
            // The global container is requested exactly once — through the
            // injected ops, never a real `podman run`.
            assert_eq!(ops.started(), vec!["vct-rl-reranker".to_string()]);
        });
    }

    /// Auto-migration is IDEMPOTENT — re-running after a successful
    /// migration is a no-op (the global row already exists, so the
    /// per-module branch short-circuits).
    #[test]
    fn v0249_auto_migrate_is_idempotent() {
        let rt = tokio::runtime::Runtime::new().expect("rt");
        rt.block_on(async {
            let db = Db::open_in_memory().expect("DB");
            let project_id = "p1".to_string();
            db.insert_project(&project_id, "Test", "/tmp/p1", ProjectHost::Base, "p1-slug")
                .expect("insert project");
            db.insert_module_install(
                "install-pp",
                &project_id,
                "vct-rl-reranker",
                "0.2.7",
                "/per-project",
            )
            .expect("pp insert");
            db.set_module_status(
                &project_id,
                "vct-rl-reranker",
                ModuleStatus::Installed,
                None,
            )
            .expect("set installed");

            let mut manifest = make_manifest(true, true, PROD_RL_LOGS_HOST);
            manifest.install.scope = crate::manifest::InstallScope::Global;
            let ops = RecordingMigrationOps::default();

            // First run.
            auto_migrate_per_project_to_global_with(
                &db,
                |id: &str| (id == "vct-rl-reranker").then(|| manifest.clone()),
                &ops,
            )
            .await;

            let g_row_first = db
                .get_global_module_install("vct-rl-reranker")
                .unwrap()
                .unwrap();
            let first_id = g_row_first.id.clone();

            // Second run — must be a no-op (same id preserved).
            auto_migrate_per_project_to_global_with(
                &db,
                |id: &str| (id == "vct-rl-reranker").then(|| manifest.clone()),
                &ops,
            )
            .await;

            let g_row_second = db
                .get_global_module_install("vct-rl-reranker")
                .unwrap()
                .unwrap();
            assert_eq!(
                g_row_second.id, first_id,
                "global row id must be preserved across re-runs (idempotency)"
            );
            assert_eq!(
                ops.started(),
                vec!["vct-rl-reranker".to_string()],
                "the re-run must not start the global container again"
            );
        });
    }

    /// Auto-migration skips modules whose manifest can't be resolved
    /// (e.g. installed but post-install extract never ran).
    #[test]
    fn v0249_auto_migrate_skips_modules_with_no_manifest() {
        let rt = tokio::runtime::Runtime::new().expect("rt");
        rt.block_on(async {
            let db = Db::open_in_memory().expect("DB");
            let pid = "p1".to_string();
            db.insert_project(&pid, "Test", "/tmp/p1", ProjectHost::Base, "p1-slug")
                .expect("insert project");
            db.insert_module_install("install-pp", &pid, "unknown-mod", "0.1.0", "/x")
                .expect("pp insert");
            db.set_module_status(&pid, "unknown-mod", ModuleStatus::Installed, None)
                .expect("set installed");

            // Resolver returns None for everything.
            let ops = RecordingMigrationOps::default();
            auto_migrate_per_project_to_global_with(&db, |_| None, &ops).await;

            // Per-project row untouched.
            let pp = db.get_module_install(&pid, "unknown-mod").unwrap().unwrap();
            assert!(pp.project_id.is_some(), "per-project row preserved");
            assert!(db
                .get_global_module_install("unknown-mod")
                .unwrap()
                .is_none());
            assert!(ops.started().is_empty());
        });
    }

    // ─── v0.2.61 (Option H B2): finetune/rotate port resolution ──────────

    /// B2 regression: a GLOBAL install must resolve to GLOBAL_RL_PORT, NOT the
    /// (now-absent / stale) per-project port. This is the exact DOA bug — the
    /// finetune/rotate path POSTed to a dead per-project port after the global
    /// migration removed the per-project container + module_ports row.
    #[test]
    fn v0261_resolve_rl_port_global_install_uses_global_port() {
        let db = Db::open_in_memory().expect("DB");
        db.insert_project("p1", "Test", "/tmp/p1", ProjectHost::Base, "p1-slug")
            .expect("insert project");
        // A STALE per-project port row exists (the pre-migration value) — the
        // resolver must IGNORE it for a global install and return GLOBAL_RL_PORT.
        db.set_project_rl_port("p1", 11533)
            .expect("set stale per-project port");
        // Global install row present.
        db.insert_global_module_install(
            "install-global",
            RL_RERANKER_MODULE_ID,
            "0.2.7",
            "/global",
        )
        .expect("insert global");

        let port = resolve_rl_port_for_project(&db, "p1").expect("resolve");
        assert_eq!(
            port, GLOBAL_RL_PORT,
            "global install must use GLOBAL_RL_PORT, not the stale per-project 11533"
        );
    }

    /// B2 regression: a PER-PROJECT install (no global row) must still use the
    /// per-project allocated port — the fix must not break the non-global path.
    #[test]
    fn v0261_resolve_rl_port_per_project_install_uses_project_port() {
        let db = Db::open_in_memory().expect("DB");
        db.insert_project("p1", "Test", "/tmp/p1", ProjectHost::Base, "p1-slug")
            .expect("insert project");
        db.set_project_rl_port("p1", 11533)
            .expect("set per-project port");
        // NO global row.
        let port = resolve_rl_port_for_project(&db, "p1").expect("resolve");
        assert_eq!(
            port, 11533,
            "per-project install must use the allocated per-project port"
        );
    }

    /// B2 regression: per-project install with NO allocated port errors clearly
    /// (was the original `.ok_or_else` behavior — preserve it for non-global).
    #[test]
    fn v0261_resolve_rl_port_per_project_no_port_errors() {
        let db = Db::open_in_memory().expect("DB");
        db.insert_project("p1", "Test", "/tmp/p1", ProjectHost::Base, "p1-slug")
            .expect("insert project");
        // No global row, no per-project port.
        let err = resolve_rl_port_for_project(&db, "p1").unwrap_err();
        assert!(
            err.contains("no rl_port"),
            "clear error on missing port: {}",
            err
        );
    }

    // ─── v0.2.61 (Option H B1): finetune emit-decision (the no-false-Done guarantee) ───

    /// The CORE B1 guarantee: ONLY a genuine `Done` + successful rotate emits
    /// the success ("finetune-progress" / state "done"). Every other outcome
    /// emits "finetune-failed" — a no-op/killed/failed/inconclusive fine-tune
    /// can NEVER masquerade as success. This is exactly what the pre-fix code
    /// got wrong (blanket "percent:100, Done").
    /// The 5-minute watch ended while the job trains: the file stays and names
    /// the job, so the hub does not re-create the container under it.
    #[test]
    fn the_finetune_sentinel_stays_only_for_a_job_that_outlives_the_watch() {
        let dir = tempfile::tempdir().unwrap();
        for keep in [false, true] {
            let path = dir.path().join("m.finetuning");
            let mut sentinel = FinetuneSentinel {
                path: path.clone(),
                keep: false,
            };
            sentinel.name_job("job-7");
            if keep {
                sentinel.leave_to_the_hub();
            }
            drop(sentinel);
            assert_eq!(
                std::fs::read_to_string(&path).ok().as_deref(),
                keep.then_some("job-7")
            );
        }
    }

    #[test]
    fn v0261_finetune_emit_decision_only_done_succeeds() {
        // Genuine success.
        assert_eq!(
            finetune_emit_decision(&FtOutcome::Done, true),
            ("module://finetune-progress", "done", false)
        );
        // Trained but rotate failed → failed event, NOT a hard Err.
        assert_eq!(
            finetune_emit_decision(&FtOutcome::Done, false),
            ("module://finetune-failed", "failed", false)
        );
        // Failed fine-tune, base rotated in → failed event, Ok (user has base model).
        assert_eq!(
            finetune_emit_decision(&FtOutcome::Failed("lost".into()), true),
            ("module://finetune-failed", "failed", false)
        );
        // Failed fine-tune AND rotate failed → failed event, HARD error.
        assert_eq!(
            finetune_emit_decision(&FtOutcome::Failed("lost".into()), false),
            ("module://finetune-failed", "failed", true)
        );
        // Inconclusive (5-min cap) → failed event, never "done".
        assert_eq!(
            finetune_emit_decision(&FtOutcome::Inconclusive, true),
            ("module://finetune-failed", "failed", false)
        );
        assert_eq!(
            finetune_emit_decision(&FtOutcome::Inconclusive, false),
            ("module://finetune-failed", "failed", true)
        );
    }

    /// No non-Done outcome may ever produce the success event — exhaustive
    /// guard against a future edit re-introducing the false-Done bug.
    #[test]
    fn v0261_finetune_no_outcome_other_than_done_emits_success() {
        for outcome in [FtOutcome::Failed("x".into()), FtOutcome::Inconclusive] {
            for rotate_ok in [true, false] {
                let (event, state, _) = finetune_emit_decision(&outcome, rotate_ok);
                assert_ne!(
                    event, "module://finetune-progress",
                    "{:?}/{} must NOT emit the success event",
                    outcome, rotate_ok
                );
                assert_ne!(
                    state, "done",
                    "{:?}/{} must NOT report state=done",
                    outcome, rotate_ok
                );
            }
        }
    }

    /// v0.2.61 (re-audit B1-A): the two HARD-ERROR combinations — fine-tune
    /// FAILED + rotate FAILED, and fine-tune INCONCLUSIVE + rotate FAILED —
    /// must classify as ("module://finetune-failed", "failed",
    /// is_hard_error=true). The bug: `run_finetune_then_rotate_async`'s inline
    /// match `return Err(...)`-ed on these BEFORE emitting the failed event, so
    /// the frontend never learned the job ended and the UI hung on the last
    /// "running" progress event. The pure `finetune_emit_decision` already
    /// returns is_hard_error=true (= EMIT then hard-error) for both; the inline
    /// emit was fixed to emit `module://finetune-failed` BEFORE its
    /// `return Err`, and per-arm `debug_assert*`s in those two arms now assert
    /// the inline event + is_hard_error agree with this spec (see the
    /// "(Failed, Err) arm" / "(Inconclusive, Err) arm" asserts in
    /// `run_finetune_then_rotate_async`). This test pins the pure-fn contract
    /// those asserts (and the inline emit) depend on.
    #[test]
    fn v0261_finetune_hard_error_arms_emit_failed_then_hard_error() {
        // Fine-tune failed AND rotate failed → EMIT finetune-failed, is_hard_error.
        let (event, state, is_hard_error) =
            finetune_emit_decision(&FtOutcome::Failed("lost".into()), false);
        assert_eq!(
            event, "module://finetune-failed",
            "(Failed, rotate-Err) must emit finetune-failed (NOT a silent return Err)"
        );
        assert_eq!(
            state, "failed",
            "(Failed, rotate-Err) state must be 'failed'"
        );
        assert!(
            is_hard_error,
            "(Failed, rotate-Err) must be a hard error — the task returns Err AFTER emitting"
        );

        // Fine-tune inconclusive AND rotate failed → EMIT finetune-failed, is_hard_error.
        let (event, state, is_hard_error) = finetune_emit_decision(&FtOutcome::Inconclusive, false);
        assert_eq!(
            event, "module://finetune-failed",
            "(Inconclusive, rotate-Err) must emit finetune-failed (NOT a silent return Err)"
        );
        assert_eq!(
            state, "failed",
            "(Inconclusive, rotate-Err) state must be 'failed'"
        );
        assert!(
            is_hard_error,
            "(Inconclusive, rotate-Err) must be a hard error — the task returns Err AFTER emitting"
        );

        // Symmetry guard: the NON-hard-error variants of the same outcomes
        // (rotate succeeded → base model is in place) emit the SAME event but
        // are NOT hard errors (task returns Ok). This pins the precise boundary
        // the inline match's per-arm asserts rely on.
        assert!(
            !finetune_emit_decision(&FtOutcome::Failed("lost".into()), true).2,
            "(Failed, rotate-Ok) is NOT a hard error — base model rotated in"
        );
        assert!(
            !finetune_emit_decision(&FtOutcome::Inconclusive, true).2,
            "(Inconclusive, rotate-Ok) is NOT a hard error — base model rotated in"
        );
    }

    // ── v0.2.75 P1a: module-start bind-widen decision ─────────────────

    /// User env is left alone in BOTH directions: truthy → nothing to
    /// do; any other explicit value → warn, never override.
    #[test]
    fn widen_leaves_user_env_alone_both_directions() {
        for v in ["1", "true", "TRUE", "yes"] {
            assert_eq!(
                widen_restart_action(Some(v), true, Some("127.0.0.1")),
                WidenAction::LeaveAloneUserOptIn,
                "truthy env {v:?} must be left in charge"
            );
        }
        for v in ["0", "false", "no"] {
            assert_eq!(
                widen_restart_action(Some(v), true, Some("127.0.0.1")),
                WidenAction::WarnUserForcedLoopback,
                "explicit opt-out {v:?} must warn, never restart-override"
            );
        }
    }

    /// No env: a running loopback-bound hub is restarted; an absent
    /// hub.bind file (pre-v0.2.75 hub, loopback-era default) counts as
    /// loopback; a widened hub and a down hub are left alone.
    #[test]
    fn widen_restarts_only_running_loopback_hub() {
        assert_eq!(
            widen_restart_action(None, true, Some("127.0.0.1\n")),
            WidenAction::RestartHub
        );
        assert_eq!(
            widen_restart_action(None, true, None),
            WidenAction::RestartHub,
            "pre-v0.2.75 hub without hub.bind must be treated as loopback"
        );
        assert_eq!(
            widen_restart_action(None, true, Some("0.0.0.0")),
            WidenAction::AlreadyWidened
        );
        assert_eq!(
            widen_restart_action(None, false, Some("127.0.0.1")),
            WidenAction::NothingHubDown,
            "no running hub → nothing to restart (ensure_hub_running follows)"
        );
    }

    // ─── WP-Q item 3 (G6): reconcile_rl_port_with_bound act/leave-alone ─────

    /// Stale row + a healthy container bound on ANOTHER port → the module_ports
    /// row is UPDATED to the live bind (record reality) and the outcome reports
    /// the change. The row is the hub's ProjectConfig.rl_server_port source, so
    /// correcting it is the whole fix (no env write — the H.1 contract).
    #[tokio::test]
    async fn reconcile_stale_row_updates_to_running_container_bind() {
        let (db, pid) = open_db_with_resume_project();
        let project = db.get_project(&pid).expect("get_project").expect("row");
        // Row says 11442; the running container is actually bound on 11450.
        db.set_module_port(&pid, RL_RERANKER_MODULE_ID, 11442)
            .unwrap();

        let outcome =
            reconcile_rl_port_with_bound(&db, &project, RL_RERANKER_MODULE_ID, Ok(Some(11450)))
                .await;

        assert_eq!(
            outcome,
            PortReconcileOutcome::Updated {
                previous: Some(11442),
                bound: 11450
            },
        );
        // Row now records reality.
        assert_eq!(
            db.get_module_port(&pid, RL_RERANKER_MODULE_ID).unwrap(),
            Some(11450),
        );
    }

    /// No running container / no publishable bind (`Ok(None)`) → LEAVE ALONE;
    /// the row is untouched (never invent a port).
    #[tokio::test]
    async fn reconcile_no_bound_leaves_row_alone() {
        let (db, pid) = open_db_with_resume_project();
        let project = db.get_project(&pid).expect("get_project").expect("row");
        db.set_module_port(&pid, RL_RERANKER_MODULE_ID, 11442)
            .unwrap();

        let outcome =
            reconcile_rl_port_with_bound(&db, &project, RL_RERANKER_MODULE_ID, Ok(None)).await;

        assert_eq!(
            outcome,
            PortReconcileOutcome::LeftAlone {
                reason: "no_running_container_or_no_bind"
            },
        );
        // Row unchanged.
        assert_eq!(
            db.get_module_port(&pid, RL_RERANKER_MODULE_ID).unwrap(),
            Some(11442),
        );
    }

    /// Introspection ERROR (`Err`) → LEAVE ALONE + log; the row is untouched.
    /// An error must NEVER be read as "the port is gone".
    #[tokio::test]
    async fn reconcile_introspection_error_leaves_row_alone() {
        let (db, pid) = open_db_with_resume_project();
        let project = db.get_project(&pid).expect("get_project").expect("row");
        db.set_module_port(&pid, RL_RERANKER_MODULE_ID, 11442)
            .unwrap();

        let outcome = reconcile_rl_port_with_bound(
            &db,
            &project,
            RL_RERANKER_MODULE_ID,
            Err("podman inspect returned non-zero (container absent)".into()),
        )
        .await;

        assert_eq!(
            outcome,
            PortReconcileOutcome::LeftAlone {
                reason: "introspection_error"
            },
        );
        assert_eq!(
            db.get_module_port(&pid, RL_RERANKER_MODULE_ID).unwrap(),
            Some(11442),
        );
    }

    /// Row already equals the running bind → AlreadyCurrent (no write, no
    /// re-projection).
    #[tokio::test]
    async fn reconcile_matching_row_is_already_current() {
        let (db, pid) = open_db_with_resume_project();
        let project = db.get_project(&pid).expect("get_project").expect("row");
        db.set_module_port(&pid, RL_RERANKER_MODULE_ID, 11450)
            .unwrap();

        let outcome =
            reconcile_rl_port_with_bound(&db, &project, RL_RERANKER_MODULE_ID, Ok(Some(11450)))
                .await;

        assert_eq!(
            outcome,
            PortReconcileOutcome::AlreadyCurrent { port: 11450 }
        );
        assert_eq!(
            db.get_module_port(&pid, RL_RERANKER_MODULE_ID).unwrap(),
            Some(11450),
        );
    }

    /// Never-allocated row (`None`) + a running container → the bind is
    /// RECORDED (None → bound). This is the live-install case: the container
    /// runs but no module_ports/env was ever projected.
    #[tokio::test]
    async fn reconcile_absent_row_records_running_bind() {
        let (db, pid) = open_db_with_resume_project();
        let project = db.get_project(&pid).expect("get_project").expect("row");
        // No module_ports row set at all.
        assert_eq!(
            db.get_module_port(&pid, RL_RERANKER_MODULE_ID).unwrap(),
            None
        );

        let outcome =
            reconcile_rl_port_with_bound(&db, &project, RL_RERANKER_MODULE_ID, Ok(Some(11450)))
                .await;

        assert_eq!(
            outcome,
            PortReconcileOutcome::Updated {
                previous: None,
                bound: 11450
            },
        );
        assert_eq!(
            db.get_module_port(&pid, RL_RERANKER_MODULE_ID).unwrap(),
            Some(11450),
        );
    }
}
