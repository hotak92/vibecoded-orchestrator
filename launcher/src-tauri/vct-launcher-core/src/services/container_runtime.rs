// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Copyright (C) VibeCoded Tools — licensed under AGPL-3.0-or-later.
//
//! Shared helpers used by both the launcher-side installer/starter and
//! the hub-side supervisor to talk to podman/docker for paid modules.
//!
//! ## Why this module exists (v0.2.47)
//!
//! Pre-v0.2.47 there were TWO copies of `resolve_image_ref`,
//! `build_podman_run_args`, `resolve_container_name`, the
//! `rl_placeholders` helper, etc. — one in
//! `launcher/src-tauri/src/commands/module_service.rs` (live; install
//! path) and a near-identical copy in
//! `launcher/src-tauri/vct-hub/src/module_supervisor.rs` (supervisor /
//! resume-on-boot path). The hub copy lagged behind on at least three
//! changes (variant-tag resolution, runtime-type widening,
//! `--authfile` for `podman run`) and that drift produced the
//! v0.2.46 GHCR-401 bug fixed in this release.
//!
//! See [[file::knowledge/concepts/supervisor-image-resolution-variant-gap-2026-06-04.md]]
//! for the bug analysis. The two copies have been collapsed into this
//! single module so the pure helpers (placeholder resolution, port /
//! volume / env arg builders, podman-run argv construction) are
//! authored ONCE and consumed by both crates via `pub use`.
//!
//! ## What lives here
//!
//! * Pure helpers — `resolve_container_name`, `resolve_image_ref`,
//!   `build_podman_run_args` and their internal building blocks.
//! * `resolve_variant_tag` — the GPU-mode → variant-tag dispatcher
//!   previously private to `installer_engine.rs`. Now shared so the
//!   supervisor can pick the same `-cuda` / `-rocm` / `-cpu` suffix
//!   the installer pulled with.
//! * `PerPullAuth` + `build_per_pull_authfile` — the per-pull auth-
//!   context guard. New in v0.2.47: also carries a `runtime`-aware
//!   `apply_to(cmd, runtime)` so the same helper works for podman
//!   (`--authfile <path>`) AND docker (which doesn't support
//!   `--authfile` on `pull` / `run` and needs `DOCKER_CONFIG=<dir>`
//!   pointing at a directory containing `config.json`).
//!
//! ## What stays in caller crates
//!
//! * `start_container_for_module` — the actual `podman run` spawn,
//!   plus `mkdir -p` for bind-mounts, plus pre-pull, lives in each
//!   crate's own `module_service.rs` (launcher) /
//!   `module_supervisor.rs` (hub). The launcher persists the resolved
//!   container_name via Tauri State + `Db`; the hub keeps its own
//!   supervisor wiring (resume sweep, manifest resolver). Promoting
//!   the entire async lifecycle here would drag the Tauri / hub
//!   harnesses into core, which we don't want.
//! * ~~`detect_container_runtime` — lives in each crate today~~ —
//!   promoted HERE in v0.2.54 (C-RT-1/C-RT-2): one daemon-aware
//!   detector honoring `VCT_CONTAINER_RUNTIME` → `runtime.txt` →
//!   podman-first `<cmd> info` probing. The three per-crate
//!   `--version` copies are gone.
//!
//! ## Test discipline
//!
//! Unit tests in this module exercise every pure helper. The
//! `dedup_sentinel` constant + the per-callsite `pub use` re-exports
//! pin "both crates call the SAME function" — see
//! [`DEDUP_SENTINEL`].

use std::collections::HashMap;
use std::io::Write as _;
use std::path::{Path, PathBuf};

use crate::db::models::ProjectRow;
use crate::manifest::{ModuleManifest, PlaceholderCtx, PortMapping, VolumeMount};
use crate::services::gpu_mode::GpuMode;

/// The compiled-default Ollama port (a string for placeholder maps). The
/// `{ollama_port}` placeholder itself resolves to the machine's Ollama
/// `service_endpoints` row ([`ollama_port_placeholder`]); this is only its
/// absent-row answer. MUST MATCH `service_endpoints::DEFAULT_OLLAMA_PORT`.
pub const DEFAULT_OLLAMA_PORT: &str = "11435";

/// `{ollama_port}` for the RL placeholder maps: the machine's Ollama row
/// (v0.2.97) — the same answer `PlaceholderCtx::resolve` gives, so the two
/// placeholder layers cannot disagree.
fn ollama_port_placeholder() -> String {
    crate::services::service_endpoints::machine_port_from_disk(
        crate::services::service_endpoints::CoreService::LocalModels,
    )
    .to_string()
}

/// `{ollama_url}` (v0.2.97, lane Y): the machine's Ollama URL AS SEEN FROM
/// INSIDE a module container — the ONE container-view helper in
/// `service_endpoints`. A loopback row renders as the runtime host alias
/// (`host.containers.internal`, which the `--add-host` below resolves to the
/// host gateway); a non-loopback `adopted_external` row is the row's host as
/// is. New manifests write `LOCAL_MODELS_URL: "{local_models_url}"` instead of
/// hardcoding the alias + `{local_models_port}`.
fn ollama_url_placeholder() -> String {
    crate::services::service_endpoints::machine_url_from_container_disk(
        crate::services::service_endpoints::CoreService::LocalModels,
    )
}

/// v0.2.111 P7: the local model server's placeholder pair, under the
/// runtime-neutral tokens `{local_models_port}` / `{local_models_url}` AND the
/// pre-v0.2.111 `{ollama_port}` / `{ollama_url}`, which module manifests
/// already on disk (third-party ones included) use. Both pairs resolve to the
/// same values.
fn insert_local_models_placeholders(m: &mut HashMap<String, String>) {
    let port = ollama_port_placeholder();
    let url = ollama_url_placeholder();
    m.insert("{local_models_port}".to_string(), port.clone());
    m.insert("{local_models_url}".to_string(), url.clone());
    m.insert("{ollama_port}".to_string(), port);
    m.insert("{ollama_url}".to_string(), url);
}

/// Fixed host port the GLOBAL (machine-wide) RL reranker container listens
/// on, used after a module migrates from per-project to global scope
/// (`auto_migrate_per_project_to_global`): there is ONE container serving
/// every project, so it can't use a per-project allocated port. 11450 sits
/// above the orchestrator-root RL pin (11442) and below both the model
/// gateway's fallback window (11460..=11468) and the per-project allocation
/// range (11500..=11900), so it collides with none of them.
///
/// v0.2.111: the hub's `/config` answer (`rl_server_port`), the launcher's
/// finetune/rotate path, the hub's health probe AND the published host port
/// all derive from THIS value: the shipped manifest
/// (`claude_mcp_servers/rl_reranker/vct-module.json`) publishes on
/// `{RL_SERVER_PORT}` and probes `http://localhost:{RL_SERVER_PORT}/health`,
/// which a global spawn resolves to this constant. Until v0.2.110 the value
/// was 11443 while the manifest published a literal 11450, so every client
/// was told a port nothing listened on and the reranker never reranked.
/// 11450 (not 11443) because that is where every existing install's
/// container is already published and where the image's own `RL_PORT`,
/// `EXPOSE`, `HEALTHCHECK` and the standalone compose service listen —
/// choosing it means the normal update needs no port migration. The
/// container-internal port mirrors (Dockerfile, compose, manifest
/// `container`) are locked to this value by
/// `rl_global_port_contract::the_image_listens_on_the_global_rl_port`.
///
/// CANONICAL SOURCE OF TRUTH. Previously this value was duplicated across
/// three call sites with "keep in sync" / "the hub can't import the launcher
/// crate" comments. That blocker was stale: both the launcher crate
/// (`src-tauri`) and the hub crate (`vct-hub`) already depend on
/// `vct-launcher-core`, so all three sites now `use` THIS constant:
///   * `src-tauri/src/commands/module_service.rs` (re-exported via `pub use`)
///   * `vct-hub/src/module_supervisor.rs`
///   * `vct-hub/src/config_api.rs`
pub const GLOBAL_RL_PORT: u16 = 11450;

/// v0.2.47: doc-test-friendly constant that pins the call-site identity
/// of this module. Both `launcher/src-tauri/src/commands/module_service.rs`
/// and `launcher/src-tauri/vct-hub/src/module_supervisor.rs` re-export
/// the helpers from this module via `pub use`. The
/// `helpers_have_one_source_of_truth` test in this file asserts that
/// the sentinel resolves to a single byte-identical string in BOTH
/// crates' compilation units — proving the de-duplication is real and
/// not just two structurally-similar copies.
pub const DEDUP_SENTINEL: &str = "vct-launcher-core::services::container_runtime::v0.2.47";

// ─── Runtime detection (v0.2.54 C-RT-1 / C-RT-2) ──────────────────────
//
// Pre-v0.2.54 THREE near-identical copies of `detect_container_runtime`
// lived in `module_service.rs`, `installer_engine.rs`, and the hub's
// `module_supervisor.rs`. All three:
//
//   * hardcoded podman-first PATH probing — ignoring the user's
//     `VCT_CONTAINER_RUNTIME` choice and the install-time
//     `state/install/runtime.txt` record (C-RT-1: dual-runtime hosts ended
//     up with infra under docker and paid-module containers under podman,
//     silently). NOTE: until v0.2.97 R7b F5 this comment claimed install.py,
//     the hooks and services/runtime.rs honoured runtime.txt — they did not
//     (only this module did, for module containers and storage/volumes).
//     Since R7b F5 they all do, with the ONE precedence below; and
//
//   * probed with `--version`, which only proves the CLIENT BINARY
//     exists — it never contacts the daemon/machine. A macOS/Windows
//     host with podman installed-but-machine-stopped and Docker
//     Desktop running picked the dead podman every time (C-RT-2).
//
// v0.2.97 R12 (owner ruling "Consolidate now"): the precedence contract
// this block used to present as THIS module's — env pin
// (`VCT_CONTAINER_RUNTIME`) → the install's `state/install/runtime.txt`
// → daemon-aware podman-first auto-detect, each refused-never-substituted
// — is NOT decided here any more (nor anywhere else in Rust). The ONE
// decision lives in Python (`vco_lib.runtime_reconcile.decide`);
// `detect_container_runtime` below ASKS it through
// `runtime_verdict::decide(install_root, ReadOnly, Module)` and renders
// the answer (runtime + pin source, or Python's refusal text verbatim —
// M3). The Rust precedence ladder this block documented, and the
// `runtime_candidate_order` / `pinned_runtime` homes it named, were
// RETIRED with the rest of the reconcile mirrors
// (`services/runtime.rs::candidate_order` included); the parity fixture
// (`tests/fixtures/container_runtime_parity.json`) drives this surface
// through the client. History the pin discipline still deserves: a
// pinned runtime whose daemon does not respond is refused, never
// substituted — pre-v0.2.92 this surface fell through to the other
// runtime with only a warn, and a pinned-podman user whose machine was
// stopped got the module image pulled into docker and started against
// docker's EMPTY copy of every named volume, while the supervisor's
// next pass re-selected podman — split brain over user data (podman and
// docker keep separate named volumes). That refusal rule is Python's
// now too.
//
// What REMAINS execution-plane here: `runtime_daemon_responsive`
// (below — the ownership guard `check_runtime_owns` asks it about a
// runtime the verdict already chose) and the container spawn/argv
// builders this module is named for.

/// Daemon-aware liveness probe: `<cmd> info` with a 10s timeout.
/// Returns true iff the daemon/socket/machine actually responds —
/// matching install.py `_container_runtime_reachable` (which documents
/// why `info`, not `version`: `version` only checks the client binary;
/// `info` round-trips to the daemon and exercises the same code path
/// `run`/`pull`/compose need. Catches stopped Docker Desktop on
/// macOS, stopped podman.socket on Linux rootless, unstarted podman
/// machine on macOS/Windows). Kept for the ownership guard
/// (`check_runtime_owns`), which asks about a runtime the verdict already
/// chose — the which-runtime decision itself is Python's
/// (`runtime_verdict::decide`, v0.2.97 R12).
pub async fn runtime_daemon_responsive(cmd: &str) -> bool {
    use crate::process::CommandExt as _;
    use std::process::Stdio;

    let probe = tokio::time::timeout(
        std::time::Duration::from_secs(10),
        tokio::process::Command::new(crate::paths::spawn_program(cmd))
            .silent()
            .args(["info"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status(),
    )
    .await;
    matches!(probe, Ok(Ok(s)) if s.success())
}

/// The vco_/vct_-prefixed subset of `vco_lib.containers.all_known_names`
/// (canonical + historical aliases): a container with one of these names
/// under a runtime means VCO's data lives there. MUST MATCH the Python
/// set built in `vco_lib.runtime_reconcile.vco_data_under`.
pub const VCO_OUR_CONTAINER_NAMES: &[&str] = &[
    "vco_weaviate",
    "vco_local_models",
    "vco_ollama", // Ollama-era alias: existing installs still hold VCO data here.
    "vco_code_embed",
    "vct_code_embed",
];

/// Where a pin came from — names the knob the refusal message tells the
/// user to turn.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RuntimePinSource {
    /// The explicit `VCT_CONTAINER_RUNTIME` env override.
    EnvOverride,
    /// The install-time record `<install_root>/state/install/runtime.txt`.
    RuntimeTxt,
}

impl RuntimePinSource {
    pub fn label(self) -> &'static str {
        match self {
            RuntimePinSource::EnvOverride => "VCT_CONTAINER_RUNTIME",
            RuntimePinSource::RuntimeTxt => "state/install/runtime.txt",
        }
    }
}

/// v0.2.54: the ONE daemon-aware container-runtime detector shared by
/// the launcher's module install/start path (`module_service.rs`,
/// `installer_engine.rs`), the storage/volumes commands and the hub's
/// supervisor (`module_supervisor.rs`).
///
/// v0.2.97 R12 (owner ruling "Consolidate now"): the DECISION is not
/// made here any more. This asks Python for the ONE verdict —
/// `runtime_verdict::decide(install_root, ReadOnly, Module)` — and
/// renders it: the runtime to drive, the pin that chose it
/// (`requested_via`), or Python's refusal text VERBATIM (M3: the Rust
/// side never re-derives "does not answer info" from PATH state; the
/// "(not switched: ...)" clause is inside Python's refusal already).
/// The Rust decision mirror this replaces (probe ladder + pure
/// `decide_module_runtime` + the stale-record arm) was retired with the
/// rest of the reconcile mirrors; the parity fixture drives this surface
/// through the client now.
///
/// `install_root`: the orchestrator clone root (`state/install/` lives
/// there). A missing or broken Python is a BROKEN INSTALL: the spawn
/// error surfaces as `Err` and nothing falls back to a Rust copy.
pub async fn detect_container_runtime(install_root: Option<&Path>) -> Result<String, String> {
    detect_container_runtime_with_pin(install_root)
        .await
        .map(|(runtime, _pin)| runtime)
}

/// [`detect_container_runtime`], also saying which pin (if any) chose the
/// runtime — what a caller needs to word a refusal that names the knob
/// (`wrong_runtime_owner_refusal`).
pub async fn detect_container_runtime_with_pin(
    install_root: Option<&Path>,
) -> Result<(String, Option<RuntimePinSource>), String> {
    detect_module_runtime_with_opts(super::runtime_verdict::VerdictOpts {
        install_root,
        mode: Some(super::runtime_verdict::Mode::ReadOnly),
        purpose: Some(super::runtime_verdict::Purpose::Module),
        ..super::runtime_verdict::VerdictOpts::default()
    })
    .await
}

/// The same decision with full opts — the probe-path tests inject the
/// interpreter, the PATH and the pin env here instead of mutating the
/// process env.
pub(crate) async fn detect_module_runtime_with_opts(
    opts: super::runtime_verdict::VerdictOpts<'_>,
) -> Result<(String, Option<RuntimePinSource>), String> {
    let verdict = super::runtime_verdict::decide_cached(opts).await?;
    if verdict.resolved {
        if let Some(runtime) = verdict.runtime.clone() {
            return Ok((runtime, verdict.pin_source().map(|(_, source)| source)));
        }
    }
    Err(verdict
        .refusal
        .clone()
        .unwrap_or_else(|| verdict.reason.clone()))
}

/// The other of the two runtimes VCO drives.
pub fn other_runtime(runtime: &str) -> &'static str {
    if runtime == "docker" {
        "podman"
    } else {
        "docker"
    }
}

/// The refusal for acting on `object` with `chosen` when the object exists
/// only under the OTHER runtime (v0.2.97 owner ruling "Honour the pin").
/// podman and docker keep separate volumes and containers, so the action
/// would run against a copy that does not hold the user's data — and a
/// migration would then remove or rebind the wrong thing. Names both
/// runtimes, what chose `chosen` (the env pin, the install record, or
/// auto-detection), and the two ways out: repin to the owner and retry, or
/// move the data into `chosen` first.
pub fn wrong_runtime_owner_refusal(
    action: &str,
    object: &str,
    chosen: &str,
    pin: Option<RuntimePinSource>,
) -> String {
    let owner = other_runtime(chosen);
    let why = match pin {
        Some(RuntimePinSource::EnvOverride) => {
            format!("VCT_CONTAINER_RUNTIME={chosen} pins VCO to {chosen}")
        }
        Some(RuntimePinSource::RuntimeTxt) => format!(
            "the install recorded {chosen} as this machine's container runtime \
             (state/install/runtime.txt)"
        ),
        None => format!("{chosen} was auto-detected (podman is preferred when both respond)"),
    };
    // R7b F8: the pin is read from the LAUNCHER PROCESS's environment (and
    // the record file) when it starts; nothing inside the running launcher
    // changes it, so "set it and retry" could not be followed — a user who
    // exported the variable in a shell and clicked retry got this same
    // refusal. Every remedy therefore goes through a quit and a relaunch, and
    // names WHERE the variable must be set.
    let record = crate::orchestrator_manifest::orchestrator_install_root()
        .map(|root| {
            root.join("state")
                .join("install")
                .join("runtime.txt")
                .display()
                .to_string()
        })
        .unwrap_or_else(|| "<VCO install>/state/install/runtime.txt".to_string());
    let repin = match pin {
        Some(RuntimePinSource::EnvOverride) => format!(
            "quit the launcher, unset VCT_CONTAINER_RUNTIME (or set \
             VCT_CONTAINER_RUNTIME={owner}) in the environment the launcher starts from \
             — your login session, or the shell you start it from — then relaunch it"
        ),
        Some(RuntimePinSource::RuntimeTxt) => format!(
            "quit the launcher, then either write `{owner}` into {record} or set \
             VCT_CONTAINER_RUNTIME={owner} in the environment the launcher starts from \
             — your login session, or the shell you start it from — then relaunch it"
        ),
        None => format!(
            "quit the launcher, set VCT_CONTAINER_RUNTIME={owner} in the environment \
             the launcher starts from — your login session, or the shell you start it \
             from — then relaunch it"
        ),
    };
    format!(
        "refusing to {action} {object}: it exists only under {owner}, but {why}. \
         podman and docker keep SEPARATE volumes and containers, so doing this with \
         {chosen} would act on a copy that does not hold your data. To fix: {repin}, \
         so it runs under {owner}, which owns the data (a running launcher keeps the \
         environment it was started with, so setting the variable elsewhere and \
         retrying changes nothing) — or, to stay on {chosen}, first move the data \
         from {owner} into {chosen} yourself."
    )
}

/// The ownership guard, pure: refuse when `chosen` does not own the object
/// and the other runtime does. When neither owns it the caller's own
/// "not found" path applies; when `chosen` owns it there is nothing to guard.
pub fn check_runtime_owns(
    action: &str,
    object: &str,
    chosen: &str,
    pin: Option<RuntimePinSource>,
    owned_by_chosen: bool,
    owned_by_other: bool,
) -> Result<(), String> {
    if !owned_by_chosen && owned_by_other {
        return Err(wrong_runtime_owner_refusal(action, object, chosen, pin));
    }
    Ok(())
}

// ─── GPU passthrough flags (v0.2.54 P0-4) ──────────────────────────────

/// Engine flags that actually hand the GPU to a module container.
///
/// Pre-v0.2.54 the whole `gpu_image_variants` pipeline (v0.2.20 tag
/// suffixes, v0.2.47 supervisor relocation) resolved `-cuda` / `-rocm`
/// image tags that then ran with NO device access — `build_podman_run_args`
/// emitted only `-d/--name/--restart/-p/-v/-e`, so torch saw no GPU and
/// the user paid the multi-GB CUDA/ROCm layer pull for CPU inference
/// (audit P0-4 / scout C-RT-3 ≡ gpu-C-1).
///
/// Flag matrix (runtime × mode):
///
/// | GpuMode | podman | docker |
/// |---------|--------|--------|
/// | Cuda    | `--device nvidia.com/gpu=all` (CDI) | `--gpus all` |
/// | Rocm    | `--device /dev/kfd --device /dev/dri --group-add keep-groups` | `--device /dev/kfd --device /dev/dri --group-add video --group-add render` |
/// | Cpu / Metal / None | (none) | (none) |
///
/// Why per-runtime: docker's CLI can't parse the CDI `nvidia.com/gpu=all`
/// device spec (it has `--gpus`); podman has no `--gpus` and uses CDI.
/// For ROCm, `--group-add keep-groups` is podman-only (preserves the
/// host user's supplementary `video`/`render` groups in rootless mode);
/// docker resolves the named groups against the container's /etc/group —
/// same convention as `infrastructure/docker-compose.rocm.yml`.
/// Unknown runtime names get the podman shape (conservative, mirrors
/// `PerPullAuth::apply_to`'s catch-all).
///
/// `manifest_declares_variants` gate: flags are appended ONLY for
/// modules that declare `runtime.gpu_image_variants` — i.e. modules
/// that explicitly participate in the GPU pipeline and therefore run a
/// GPU-capable image. Legacy single-tag modules keep their exact
/// pre-v0.2.54 argv: appending `--device nvidia.com/gpu=all` to a
/// CPU-only image on a host with a broken/absent CDI spec would fail a
/// container start that used to succeed.
pub fn gpu_passthrough_args(
    runtime: &str,
    gpu_mode: Option<GpuMode>,
    manifest_declares_variants: bool,
) -> Vec<String> {
    if !manifest_declares_variants {
        return Vec::new();
    }
    match gpu_mode {
        Some(GpuMode::Cuda) => {
            if runtime == "docker" {
                vec!["--gpus".into(), "all".into()]
            } else {
                vec!["--device".into(), "nvidia.com/gpu=all".into()]
            }
        }
        Some(GpuMode::Rocm) => {
            let mut args: Vec<String> = vec![
                "--device".into(),
                "/dev/kfd".into(),
                "--device".into(),
                "/dev/dri".into(),
            ];
            if runtime == "docker" {
                args.push("--group-add".into());
                args.push("video".into());
                args.push("--group-add".into());
                args.push("render".into());
            } else {
                args.push("--group-add".into());
                args.push("keep-groups".into());
            }
            args
        }
        Some(GpuMode::Cpu) | Some(GpuMode::Metal) | None => Vec::new(),
    }
}

// v0.2.106: the host-user mapping both start-argument builders append (the
// podman-version-aware `--userns` / `--user` choice) lives in its own module.
pub use super::host_user_mapping::{host_user_mapping_args, host_user_mapping_args_for};

// ─── Pure helpers ──────────────────────────────────────────────────────

/// Resolve `{project_slug}` (and any other launcher-wide tokens) into a
/// concrete container name. Returns an error if the resolved name still
/// contains unresolved placeholders — that's a manifest authoring bug
/// (e.g. a typo `{project-slug}`) and should surface clearly instead of
/// silently passing through to podman as a literal `{...}` string.
pub fn resolve_container_name(template: &str, project_slug: &str) -> Result<String, String> {
    let out = template.replace("{project_slug}", project_slug);
    if out.contains('{') && out.contains('}') {
        return Err(format!(
            "container_name_template '{}' has unresolved placeholders after \
             {{project_slug}} substitution → '{}'",
            template, out
        ));
    }
    Ok(out)
}

/// v0.2.49 Stream A: resolve a GLOBAL container name. For global-scope
/// installs the container name is the bare `module_id` — no
/// `{project_slug}` suffix, no per-project naming, exactly one container
/// per machine. Strips a trailing `-{project_slug}` if the manifest's
/// `container_name_template` carries one (most manifests do), so a
/// per-project module flipped to `install.scope = "global"` produces a
/// clean bare-id container name without requiring the manifest author
/// to author a separate template.
///
/// Rules:
///   * `"vct-rl-reranker-{project_slug}"` → `"vct-rl-reranker"`
///   * `"vct-rl-reranker"` → `"vct-rl-reranker"` (idempotent)
///   * `"custom-{project_slug}-suffix"` → error (the `{project_slug}`
///     isn't trailing; can't safely strip without changing semantics).
///     Authors of global modules should drop the placeholder explicitly.
pub fn resolve_global_container_name(template: &str, module_id: &str) -> Result<String, String> {
    // Strip a trailing `-{project_slug}` only — anywhere else and the
    // template is ambiguous for global scope.
    let stripped = template
        .strip_suffix("-{project_slug}")
        .or_else(|| template.strip_suffix("_{project_slug}"))
        .unwrap_or(template);

    if stripped.contains("{project_slug}") {
        return Err(format!(
            "container_name_template '{}' contains {{project_slug}} in a \
             non-trailing position; cannot safely resolve for install.scope='global'. \
             Drop the placeholder in your manifest, or move it to a trailing \
             `-{{project_slug}}` suffix.",
            template
        ));
    }

    if stripped.contains('{') && stripped.contains('}') {
        return Err(format!(
            "container_name_template '{}' has unresolved placeholders → '{}'",
            template, stripped
        ));
    }

    if stripped.is_empty() {
        // Fallback to the bare module id — authoring slip; better than
        // returning an empty container name to podman.
        return Ok(module_id.to_string());
    }
    Ok(stripped.to_string())
}

/// v0.2.49 Stream A: placeholder map for a GLOBAL container. Mirrors
/// [`rl_placeholders`] but uses a fixed `"global"` literal for
/// `{project_slug}` (so volume / log paths like
/// `/data/state/{project_slug}/...` resolve to `/data/state/global/...`
/// instead of erroring on the unresolved placeholder). `RL_SERVER_PORT`
/// still comes from the caller — every container needs ONE listen port
/// (allocated machine-wide for global modules vs per-project for
/// per-project modules).
pub fn rl_placeholders_global(rl_port: u16) -> HashMap<String, String> {
    let mut m = HashMap::new();
    m.insert("{RL_SERVER_PORT}".to_string(), rl_port.to_string());
    m.insert("{project_slug}".to_string(), "global".to_string());
    insert_local_models_placeholders(&mut m);
    m
}

/// Resolve `{install.container.image}` + `{install.container.tag}` against
/// the manifest's `install.container` block. The tag is chosen via the
/// same rule `container_pull` uses (`tag_from_version` →
/// `manifest.version`; else `install.r#ref` or `"latest"`).
///
/// v0.2.47: when `gpu_mode` is `Some(_)` AND the manifest declares
/// `runtime.gpu_image_variants`, the tag is piped through
/// [`resolve_variant_tag`] so the resulting image ref carries the right
/// per-GPU suffix (e.g. `-cuda`, `-rocm`, `-cpu`). When `gpu_mode` is
/// `None` (legacy single-tag modules, OR modules without a variant
/// block), the tag is taken verbatim — matching pre-v0.2.47 behaviour
/// for non-variant modules.
///
/// Replaces a pair of stale v0.2.20 docstrings in the two former call
/// sites that claimed "the image we want is the one already on disk
/// after `container_pull`" — that claim was wrong (it didn't survive
/// cache eviction, and the supervisor's bare `manifest.version`
/// substitution never matched the variant tag the installer pulled,
/// so the supervisor's `podman run` triggered an anonymous re-pull
/// that 401'd against private GHCR — the bug fixed in v0.2.47).
pub fn resolve_image_ref(
    template: &str,
    manifest: &ModuleManifest,
    gpu_mode: Option<GpuMode>,
) -> Result<String, String> {
    let container = manifest.install.container.as_ref().ok_or_else(|| {
        "resolve_image_ref: install.container block missing (not a container_pull module)"
            .to_string()
    })?;

    let base_tag = if container.tag_from_version {
        manifest.version.clone()
    } else {
        manifest
            .install
            .r#ref
            .clone()
            .unwrap_or_else(|| "latest".to_string())
    };

    let tag = match gpu_mode {
        Some(mode) => resolve_variant_tag(manifest, &base_tag, mode),
        None => base_tag,
    };

    // The fully-resolved image reference (`<image>:<variant-tag>`).
    // `{module_image}` is the manifest token for THIS value — the RL
    // reranker manifest ships `runtime.image_ref: "{module_image}"`
    // expecting the launcher to substitute it (confirmed with the
    // module owner, 2026-06-17). It's the image-ref-path sibling of the
    // v0.2.59 `{module_id}` container-name fix: a token substituted on
    // one path but missed on a sibling path.
    //
    // NOTE — scope: we resolve `{module_image}` ONLY here, on the
    // image_ref path. We deliberately do NOT add it to the CMD-override
    // (`runtime.args`) substitution: an unsubstituted `{module_image}`
    // inside `runtime.args` is a deliberate pre-v0.2.49 Bug-E signal
    // (`is_runtime_pathological`, indicator 3) — there it means the
    // author pasted the launcher-side `podman run … {module_image}`
    // invocation into the container CMD. Same token, opposite meaning
    // per field; keep the two paths separate.
    let module_image = format!("{}:{}", container.image, tag);

    let out = template
        .replace("{install.container.image}", &container.image)
        .replace("{install.container.tag}", &tag)
        .replace("{module_image}", &module_image);

    if out.contains('{') && out.contains('}') {
        return Err(format!(
            "image_ref template '{}' has unresolved placeholders after \
             install.container substitution → '{}'",
            template, out
        ));
    }
    Ok(out)
}

/// v0.2.20: pick the OCI image tag based on the host's GPU mode.
///
/// When the manifest declares `runtime.gpu_image_variants`, each
/// `GpuMode` maps to a tag suffix:
///
/// | GpuMode | Variant tag used |
/// |---------|------------------|
/// | Cuda    | `gpu_image_variants.cuda` |
/// | Rocm    | `gpu_image_variants.rocm` |
/// | Cpu     | `gpu_image_variants.cpu`  |
/// | Metal   | `gpu_image_variants.cpu` (no Metal torch wheels today) |
///
/// When `gpu_image_variants` is absent (legacy modules + non-container
/// runtimes), returns `base_tag` unchanged — preserves single-tag
/// behavior for modules that only ship one image.
///
/// v0.2.34: variant strings from the L0 catalog ship as templates
/// (e.g. `"{version}-cuda"`) so the same manifest fixture serves every
/// released version. This function performs the `{version}` substitution
/// against `base_tag` so callers receive a ready-to-pull image tag
/// (`"0.2.7-cuda"`) rather than the literal template string. Variants
/// that don't contain `{version}` are returned unchanged —
/// backwards-compatible with pre-template manifests.
///
/// v0.2.47: relocated from `launcher/src-tauri/src/installer_engine.rs`
/// into core so both the launcher-side install path AND the hub-side
/// supervisor reach the variant tag the same way. Previously only the
/// installer applied the variant suffix; the supervisor's `podman run`
/// substituted the bare `manifest.version` and asked GHCR for the
/// non-existent tag, anonymously.
pub fn resolve_variant_tag(manifest: &ModuleManifest, base_tag: &str, gpu_mode: GpuMode) -> String {
    let variants = match manifest.runtime.gpu_image_variants.as_ref() {
        Some(v) => v,
        None => return base_tag.to_string(),
    };
    let template = match gpu_mode {
        GpuMode::Cuda => &variants.cuda,
        GpuMode::Rocm => &variants.rocm,
        GpuMode::Cpu | GpuMode::Metal => &variants.cpu,
    };
    template.replace("{version}", base_tag)
}

/// RL-specific placeholders not covered by `PlaceholderCtx::resolve`.
///
/// Despite the name, these are reused by every container/service module
/// (the `RL_SERVER_PORT` placeholder maps to whatever port the
/// per-project allocator chose — see `ensure_project_rl_port` in the
/// caller crates).
pub fn rl_placeholders(rl_port: u16, project_slug: &str) -> HashMap<String, String> {
    let mut m = HashMap::new();
    m.insert("{RL_SERVER_PORT}".to_string(), rl_port.to_string());
    m.insert("{project_slug}".to_string(), project_slug.to_string());
    insert_local_models_placeholders(&mut m);
    m
}

/// Env values are the one place a manifest may name a core-service URL
/// (`OLLAMA_URL=http://host.containers.internal:{ollama_port}`, the only
/// form pre-v0.2.97 manifests could write). After placeholder substitution,
/// apply the container-view host rule (v0.2.97, lane Y): a non-loopback
/// Ollama row must be reached at its own host, not at the runtime host
/// alias (which resolves to THIS machine).
fn resolve_env_value(
    raw: &str,
    ctx: &PlaceholderCtx,
    placeholders: &HashMap<String, String>,
) -> String {
    let resolved = resolve_value(raw, ctx, placeholders);
    crate::services::service_endpoints::rewrite_alias_url_in_env(
        &resolved,
        crate::services::service_endpoints::CoreService::LocalModels,
    )
}

/// The manifest's own container env, resolved: every `runtime.env_fixed`
/// pair, then every `runtime.env_derived` pair, each value through the
/// placeholder resolvers (a later `-e` of the same key wins, as on argv).
/// Each map is emitted in key order, so the same manifest and the same
/// placeholder values always give the same list — what the hub compares to
/// tell whether a running global container still carries the env it would
/// be spawned with now (`vct_hub::module_env_follow`, v0.2.111). The ONE
/// place the `podman run` builders read these two maps from.
pub fn resolved_manifest_env(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    placeholders: &HashMap<String, String>,
) -> Vec<(String, String)> {
    let runtime = &manifest.runtime;
    let sorted = |m: &HashMap<String, String>| {
        let mut pairs: Vec<(String, String)> =
            m.iter().map(|(k, v)| (k.clone(), v.clone())).collect();
        pairs.sort();
        pairs
    };
    sorted(&runtime.env_fixed)
        .into_iter()
        .chain(sorted(&runtime.env_derived))
        .map(|(k, v)| {
            let resolved = resolve_env_value(&v, ctx, placeholders);
            (k, resolved)
        })
        .collect()
}

/// [`resolved_manifest_env`] for a GLOBAL container — the placeholder map a
/// global spawn uses ([`rl_placeholders_global`] at [`GLOBAL_RL_PORT`]).
pub fn resolved_manifest_env_global(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
) -> Vec<(String, String)> {
    resolved_manifest_env(manifest, ctx, &rl_placeholders_global(GLOBAL_RL_PORT))
}

/// Two-layer placeholder resolver:
///   1. Launcher-wide tokens (`{VCT_DATA}`, `{HOME}`, `{install_dir}`,
///      `{MODULE_ID}`, etc.) via `PlaceholderCtx::resolve`.
///   2. RL-specific tokens (`{RL_SERVER_PORT}`, `{project_slug}`,
///      `{local_models_port}` / `{ollama_port}` …) via the per-call map.
pub fn resolve_value(
    raw: &str,
    ctx: &PlaceholderCtx,
    placeholders: &HashMap<String, String>,
) -> String {
    let mut out = ctx.resolve(raw);
    for (token, value) in placeholders {
        out = out.replace(token, value);
    }
    out
}

/// Build a single `-p` arg value. Format: `[bind:]<host>:<container>`.
/// Returns an error when `port.host` doesn't resolve to a valid u16
/// (numeric string after placeholder substitution).
pub fn build_port_arg(
    port: &PortMapping,
    placeholders: &HashMap<String, String>,
) -> Result<String, String> {
    let mut host = port.host.clone();
    for (token, value) in placeholders {
        host = host.replace(token, value);
    }
    host.parse::<u16>().map_err(|_| {
        format!(
            "port host '{}' (resolved from '{}') is not a valid u16",
            host, port.host
        )
    })?;

    let bind = port.bind.as_deref().unwrap_or("127.0.0.1");
    if bind.is_empty() {
        Ok(format!("{}:{}", host, port.container))
    } else {
        Ok(format!("{}:{}:{}", bind, host, port.container))
    }
}

/// `(host, container)` of one manifest volume, resolved exactly as the
/// `-v` arg [`build_volume_arg`] passes them — also what an unlabelled
/// container's mounts are compared against ([`recorded_mounts`]).
pub fn resolve_volume(
    vol: &VolumeMount,
    ctx: &PlaceholderCtx,
    placeholders: &HashMap<String, String>,
) -> (String, String) {
    (
        resolve_value(&vol.host, ctx, placeholders),
        resolve_value(&vol.container, ctx, placeholders),
    )
}

/// Build a single `-v` arg value. Format: `host:container[:mode]`.
pub fn build_volume_arg(
    vol: &VolumeMount,
    ctx: &PlaceholderCtx,
    placeholders: &HashMap<String, String>,
) -> String {
    let (host, container) = resolve_volume(vol, ctx, placeholders);
    match vol.mode.as_deref() {
        Some(m) if !m.is_empty() => format!("{}:{}:{}", host, container, m),
        _ => format!("{}:{}", host, container),
    }
}

/// Build the full `podman run` argv (without the leading `podman`).
///
/// Layout:
///   `run -d --name <name> [--restart=unless-stopped] [gpu flags] -p ... -v ... -e ... [--entrypoint <command>] <image> [<command remainder + args...>]`
///
/// Accepts both `runtime.type = "container"` and `runtime.type = "service"`
/// — both declare a long-running daemon backed by a container.
/// `"cli"` / `"mcp_stdio"` / `"mcp_http"` have no podman args and are
/// rejected.
///
/// v0.2.54 (P0-4): takes the detected `engine` name (`"podman"` /
/// `"docker"`) + the host's `gpu_mode` so variant-bearing manifests get
/// the runtime-appropriate GPU device flags via
/// [`gpu_passthrough_args`]. Pre-v0.2.54 the `-cuda`/`-rocm` images
/// selected by `resolve_variant_tag` ran with zero device access —
/// silent CPU inference inside a GPU image.
pub fn build_podman_run_args(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    container_name: &str,
    image: &str,
    engine: &str,
    gpu_mode: Option<GpuMode>,
) -> Result<Vec<String>, String> {
    build_podman_run_args_with_env(
        manifest,
        ctx,
        project,
        rl_port,
        container_name,
        image,
        engine,
        gpu_mode,
        &[],
        &[],
    )
}

/// Env names the spawn sites pass through to the `podman`/`docker` process
/// itself (after `env_clear`) — the ONE shared child-env table
/// (`services::child_env::ALL_CHILD_ENV_KEYS`, R12-bis P2-1), so the
/// reserved-name check and the actual sandbox cannot drift apart. A secret
/// with one of these names would replace the runtime's own value, so
/// [`SpawnArgs::new`] refuses to carry it.
pub const RESERVED_SPAWN_ENV: &[&str] = super::child_env::ALL_CHILD_ENV_KEYS;

/// Env names VCO itself gives a global module container: its per-spawn
/// identity token and where the hub is (`vct_hub::module_supervisor`). A
/// module's secret or setting may not take one of these names.
pub const MODULE_IDENTITY_ENV: &[&str] = &["VCT_MODULE_TOKEN", "VCT_HUB_BASE_URL"];

/// True when a module secret may not be injected under `name`: the runtime
/// process's own env ([`RESERVED_SPAWN_ENV`]) or the identity VCO gives a
/// container ([`MODULE_IDENTITY_ENV`]); case-insensitive (Windows env names
/// are). `crate::module_secrets_env` refuses the start when such a secret is
/// `required` (R7b F18).
pub fn is_reserved_spawn_env(name: &str) -> bool {
    RESERVED_SPAWN_ENV
        .iter()
        .chain(MODULE_IDENTITY_ENV)
        .any(|r| r.eq_ignore_ascii_case(name))
}

/// What a container spawn runs: the `podman run` argv and the SECRET values
/// that must reach the container without appearing in it (v0.2.97, lane V
/// round 2). Each secret is named in `args` as a bare `-e KEY` — the runtime
/// then copies `KEY` from ITS OWN environment — and its value lives only in
/// the secret env, which the spawn site puts on the `podman`/`docker` child
/// with [`SpawnArgs::apply_secret_env`]. So a value is never in argv (`ps`,
/// logs) and never on disk. `Debug` is redacted. (The container's own
/// configuration still holds it: `podman inspect` / `docker inspect` show
/// every container env value in `Config.Env` — a property of container env,
/// see docs/VCT_MODULE_MANIFEST_SPEC.md §7.)
pub struct SpawnArgs {
    pub args: Vec<String>,
    secret_env: Vec<(String, String)>,
}

impl std::fmt::Debug for SpawnArgs {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SpawnArgs")
            .field("args", &self.args)
            .field("secret_keys", &self.secret_keys())
            .finish()
    }
}

impl SpawnArgs {
    /// Keeps the secrets whose names are not [`RESERVED_SPAWN_ENV`] (a
    /// reserved one is dropped with a warning naming the key).
    pub fn new(args: Vec<String>, secrets: Vec<(String, String)>) -> Self {
        let secret_env = secrets
            .into_iter()
            .filter(|(k, _)| {
                let reserved = RESERVED_SPAWN_ENV.iter().any(|r| r.eq_ignore_ascii_case(k));
                if reserved {
                    tracing::warn!(key = %k,
                        "[container_runtime] a module secret may not be named like the runtime's own env; not injected");
                }
                !reserved
            })
            .collect();
        Self { args, secret_env }
    }

    /// The injected secrets' names (never their values).
    pub fn secret_keys(&self) -> Vec<&str> {
        self.secret_env.iter().map(|(k, _)| k.as_str()).collect()
    }

    /// Put the secret values in the spawned runtime process's environment.
    /// Call AFTER the site's `env_clear()` + base env.
    pub fn apply_secret_env(&self, cmd: &mut tokio::process::Command) {
        for (k, v) in &self.secret_env {
            cmd.env(k, v);
        }
    }

    /// Test-only read of one injected value.
    #[cfg(any(test, debug_assertions))]
    pub fn secret_value_for_tests(&self, key: &str) -> Option<&str> {
        self.secret_env
            .iter()
            .find(|(k, _)| k == key)
            .map(|(_, v)| v.as_str())
    }
}

/// What a per-project container/service spawn runs: [`build_podman_run_args`]
/// plus the module's `runtime.env_from_settings` values for `project`
/// (`crate::module_settings_env` — project row, else machine-wide row, else
/// the declared default; unlisted settings never) as `-e KEY=VALUE`, and its
/// `runtime.env_from_secrets` (`crate::module_secrets_env` — through the
/// permission gate, THIS project as the requester) as bare `-e KEY` with the
/// values in [`SpawnArgs`]. `Err` refuses the start: a `required` secret that
/// did not resolve. v0.2.97 (lane V): the one builder both per-project spawn
/// paths use — `vct_hub::module_supervisor::start_container_for_module_with_gpu_mode`
/// and the launcher's `commands::module_service` twin.
pub fn spawn_args_for_project(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    container_name: &str,
    image: &str,
    engine: &str,
    gpu_mode: Option<GpuMode>,
    db: &crate::db::Db,
) -> Result<SpawnArgs, String> {
    let settings_env =
        crate::module_settings_env::resolve_env_from_settings(manifest, Some(&project.id), db);
    let secret_env =
        crate::module_secrets_env::resolve_env_from_secrets(manifest, Some(&project.id), db)?;
    spawn_args_with(
        manifest,
        ctx,
        project,
        rl_port,
        container_name,
        image,
        engine,
        gpu_mode,
        &settings_env,
        secret_env,
    )
}

/// [`spawn_args_for_project`] with the settings and secrets already
/// resolved.
pub fn spawn_args_with(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    container_name: &str,
    image: &str,
    engine: &str,
    gpu_mode: Option<GpuMode>,
    settings_env: &[(String, String)],
    secret_env: Vec<(String, String)>,
) -> Result<SpawnArgs, String> {
    let draft = SpawnArgs::new(Vec::new(), secret_env);
    let keys: Vec<String> = draft
        .secret_keys()
        .into_iter()
        .map(str::to_string)
        .collect();
    let args = build_podman_run_args_with_env(
        manifest,
        ctx,
        project,
        rl_port,
        container_name,
        image,
        engine,
        gpu_mode,
        settings_env,
        &keys,
    )?;
    Ok(SpawnArgs { args, ..draft })
}

/// [`build_podman_run_args`] plus caller-resolved `-e KEY=VALUE` pairs,
/// appended after the manifest's `env_fixed` / `env_derived` (a later `-e`
/// wins, so a listed setting overrides an author default of the same name).
/// v0.2.97 (lane V): the spawn sites pass the module's
/// `runtime.env_from_settings` values here
/// (`crate::module_settings_env::resolve_env_from_settings`). Values are
/// passed verbatim — they are resolved settings, not placeholder templates.
pub fn build_podman_run_args_with_env(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
    container_name: &str,
    image: &str,
    engine: &str,
    gpu_mode: Option<GpuMode>,
    extra_env: &[(String, String)],
    // v0.2.97 (lane V round 2): names emitted as a bare `-e KEY` — the
    // runtime copies the value from its own environment ([`SpawnArgs`]).
    inherit_env: &[String],
) -> Result<Vec<String>, String> {
    let runtime = &manifest.runtime;
    if !matches!(runtime.r#type.as_str(), "container" | "service") {
        return Err(format!(
            "build_podman_run_args: runtime.type must be 'container' or 'service', got '{}'",
            runtime.r#type
        ));
    }

    let placeholders = rl_placeholders(rl_port, &project.slug);
    let mut args: Vec<String> = Vec::new();
    args.push("run".into());
    args.push("-d".into());
    args.push("--name".into());
    args.push(container_name.to_string());
    // v0.2.100 (WP-06, L2-F17): the launcher's creation label — the ONLY
    // thing the orphan reaper accepts as "this install made it".
    args.extend(super::container_ownership::launcher_label_args());

    if runtime.auto_restart {
        args.push("--restart=unless-stopped".into());
    }

    // v0.2.54 P0-4: GPU passthrough for variant-declaring modules.
    args.extend(gpu_passthrough_args(
        engine,
        gpu_mode,
        runtime.gpu_image_variants.is_some(),
    ));
    // v0.2.106: the host user owns what the container writes to its mounts.
    args.extend(host_user_mapping_args(engine, runtime.image_user));

    // Ports: one `-p [bind:]host:container` per entry.
    for port in &runtime.ports {
        args.push("-p".into());
        args.push(build_port_arg(port, &placeholders)?);
    }

    // Volumes: one `-v host:container[:mode]` per entry. Host paths
    // resolved against PlaceholderCtx AND RL-specific placeholders.
    for vol in &runtime.volumes {
        args.push("-v".into());
        args.push(build_volume_arg(vol, ctx, &placeholders));
    }

    // Env vars: env_fixed first (literal values still get placeholder
    // substitution in case authors used `{RL_SERVER_PORT}` etc. inside),
    // then env_derived — [`resolved_manifest_env`].
    for (k, v) in resolved_manifest_env(manifest, ctx, &placeholders) {
        args.push("-e".into());
        args.push(format!("{}={}", k, v));
    }
    for (k, v) in extra_env {
        args.push("-e".into());
        args.push(format!("{}={}", k, v));
    }
    for k in inherit_env {
        args.push("-e".into());
        args.push(k.clone());
    }

    // v0.2.49: Bug E — pre-v0.2.49 manifests had `command: "podman"` +
    // `args: ["run", "--rm", "-p", "11450:11450", "{module_image}"]` (the
    // launcher-side podman invocation mistakenly authored as the
    // container CMD). The resulting container ran
    // `<entrypoint> podman run --rm -p 11450:11450 {module_image}`
    // and argparse-failed. Declarative manifests leave `command` empty
    // and rely on the image-baked ENTRYPOINT. When `command` is empty,
    // skip the override entirely so podman uses the image's default.
    // Placeholders still apply when `command` is non-empty (legacy
    // override authors can use `{project_slug}` etc.).
    //
    // v0.2.52 V52-D.1: even when `command` is non-empty, detect the
    // pre-v0.2.49 footgun pattern at runtime so a stale catalog row /
    // legacy image that ships the broken manifest still produces a
    // working container. See `is_runtime_pathological` for the full
    // list of indicators. When the runtime is pathological, log a
    // warning and DROP the override (fall back to the image's
    // ENTRYPOINT) — same effect as the v0.2.49 empty-command branch.
    //
    // v0.2.103 (Fix 5): a non-empty, non-pathological `command` now
    // REPLACES the image's ENTRYPOINT via `--entrypoint` instead of
    // being appended after the image as CMD. podman/docker APPEND the
    // CMD to the image's ENTRYPOINT, so the old form made an image with
    // ENTRYPOINT `python -m rl_server.rl_server` and manifest
    // `command: "python", args: ["-m", "rl_server.rl_server", …]` run
    // `python -m rl_server.rl_server python -m rl_server.rl_server …`
    // (argparse exit 2, crash loop). `--entrypoint` gives `command`
    // its documented meaning — the executable to spawn — for every
    // image, with or without a baked ENTRYPOINT: the invocation is
    // always `<command> <args>`. Container runtimes exec without a
    // shell, so a multi-word `command` is split on whitespace: the
    // first word is the `--entrypoint`, the remaining words lead the
    // CMD ahead of `runtime.args`. The split happens on the RAW
    // template, BEFORE placeholder resolution (v0.2.103 review R3
    // LOW-1): a `{HOME}` that resolves to a path containing spaces
    // must stay ONE argv element — splitting after resolution broke
    // such paths mid-word.
    let runtime_skip_cmd = runtime.command.is_empty()
        || is_runtime_pathological(&runtime.command, &runtime.args, Some(&manifest.id));
    let mut command_words: Vec<String> = Vec::new();
    if !runtime_skip_cmd {
        command_words = runtime
            .command
            .split_whitespace()
            .map(|w| resolve_value(w, ctx, &placeholders))
            .collect();
        if let Some(first) = command_words.first() {
            args.push("--entrypoint".into());
            args.push(first.clone());
        }
    }

    // Positional: image, then optional command remainder + args as CMD.
    args.push(image.to_string());
    if !runtime_skip_cmd {
        for w in command_words.iter().skip(1) {
            args.push(w.clone());
        }
        for a in &runtime.args {
            args.push(resolve_value(a, ctx, &placeholders));
        }
    }

    Ok(args)
}

/// v0.2.49 Stream A: build the full `podman run` argv for a GLOBAL
/// container — no per-project state. Sibling of
/// [`build_podman_run_args`] used by the global supervisor + global
/// install path.
///
/// Differences vs `build_podman_run_args`:
///   * Takes no `ProjectRow` — there's no project for a global install.
///   * Uses [`rl_placeholders_global`], which substitutes `"global"` for
///     `{project_slug}` (so volume paths like
///     `/data/state/{project_slug}/...` resolve to a stable global dir).
///   * `rl_port` is the machine-wide allocated port (one per global
///     module — the container listens on this single port for every
///     project's requests).
///   * v0.2.54 (P0-4): `engine` + `gpu_mode` mirror
///     [`build_podman_run_args`] — GPU device flags for
///     variant-declaring manifests.
pub fn build_podman_run_args_global(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    rl_port: u16,
    container_name: &str,
    image: &str,
    engine: &str,
    gpu_mode: Option<GpuMode>,
    // v0.2.61 (Option H): caller-injected `-e KEY=VALUE` pairs appended
    // after the manifest's own env — the listed settings and the hub's
    // `VCT_HUB_BASE_URL`. (Until v0.2.97 R7b F19 the per-spawn module token
    // `VCT_MODULE_TOKEN` came through here too, on the argv; the hub now
    // passes it by name through [`spawn_args_global`]'s secret env.)
    // SECURITY: never put a secret here — a value in these pairs is in the
    // argv. DO NOT log the returned argv — it contains the
    // `-e KEY=VALUE` pairs verbatim. The current sole caller
    // (`start_global_container_supervisor`) logs only container_name + the
    // run's stderr on failure, never the argv, so the token cannot leak. If
    // you add argv logging, redact the value half of every `-e` element
    // first (no shared redactor helper exists — keep it that way unless a
    // second caller genuinely needs argv logging).
    extra_env: &[(String, String)],
) -> Result<Vec<String>, String> {
    build_podman_run_args_global_inheriting(
        manifest,
        ctx,
        rl_port,
        container_name,
        image,
        engine,
        gpu_mode,
        extra_env,
        &[],
    )
}

/// What a GLOBAL container spawn runs (v0.2.97, lane V round 2):
/// [`build_podman_run_args_global`] with `extra_env` (settings, then the
/// identity pair) and the module's resolved `runtime.env_from_secrets` as
/// bare `-e KEY`, values carried in [`SpawnArgs`] — never in argv.
pub fn spawn_args_global(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    rl_port: u16,
    container_name: &str,
    image: &str,
    engine: &str,
    gpu_mode: Option<GpuMode>,
    extra_env: &[(String, String)],
    secret_env: Vec<(String, String)>,
) -> Result<SpawnArgs, String> {
    let draft = SpawnArgs::new(Vec::new(), secret_env);
    let keys: Vec<String> = draft
        .secret_keys()
        .into_iter()
        .map(str::to_string)
        .collect();
    let args = build_podman_run_args_global_inheriting(
        manifest,
        ctx,
        rl_port,
        container_name,
        image,
        engine,
        gpu_mode,
        extra_env,
        &keys,
    )?;
    Ok(SpawnArgs { args, ..draft })
}

/// [`build_podman_run_args_global`] plus `inherit_env`: names emitted as a
/// bare `-e KEY` after `extra_env`, the value copied by the runtime from its
/// own environment ([`SpawnArgs`]).
pub fn build_podman_run_args_global_inheriting(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    rl_port: u16,
    container_name: &str,
    image: &str,
    engine: &str,
    gpu_mode: Option<GpuMode>,
    extra_env: &[(String, String)],
    inherit_env: &[String],
) -> Result<Vec<String>, String> {
    let runtime = &manifest.runtime;
    if !matches!(runtime.r#type.as_str(), "container" | "service") {
        return Err(format!(
            "build_podman_run_args_global: runtime.type must be 'container' or 'service', got '{}'",
            runtime.r#type
        ));
    }

    let placeholders = rl_placeholders_global(rl_port);
    let mut args: Vec<String> = Vec::new();
    args.push("run".into());
    args.push("-d".into());
    args.push("--name".into());
    args.push(container_name.to_string());
    // v0.2.100 (WP-06, L2-F17): the launcher's creation label — the ONLY
    // thing the orphan reaper accepts as "this install made it".
    args.extend(super::container_ownership::launcher_label_args());

    if runtime.auto_restart {
        args.push("--restart=unless-stopped".into());
    }

    // v0.2.61 (Option H, B2): make `host.containers.internal` resolve to
    // the host gateway INSIDE the container, so the module can reach the
    // hub via `VCT_HUB_BASE_URL=http://host.containers.internal:<port>`
    // (the env pair the spawn site injects through `extra_env` — see the
    // contract in the spawn site comment). `:host-gateway` is the
    // podman/docker-managed magic value that the runtime substitutes for
    // the actual host-gateway IP at container start, so we don't hard-code
    // (or have to detect) a bridge IP here. Matches the existing local model
    // server wiring, which already hands containers
    // `LOCAL_MODELS_URL=http://host.containers.internal:<port>` (and, in
    // manifests written before v0.2.111, `OLLAMA_URL=…`) and relies on this
    // same name resolving.
    //
    // Gated to container/service runtimes only — already guaranteed by the
    // `runtime.r#type` check at function entry (we returned Err otherwise),
    // so an unconditional push here applies exactly where it's needed.
    args.push("--add-host=host.containers.internal:host-gateway".into());

    // v0.2.54 P0-4: GPU passthrough for variant-declaring modules.
    args.extend(gpu_passthrough_args(
        engine,
        gpu_mode,
        runtime.gpu_image_variants.is_some(),
    ));
    // v0.2.106: the host user owns what the container writes to its mounts.
    args.extend(host_user_mapping_args(engine, runtime.image_user));

    for port in &runtime.ports {
        args.push("-p".into());
        args.push(build_port_arg(port, &placeholders)?);
    }

    for vol in &runtime.volumes {
        args.push("-v".into());
        args.push(build_volume_arg(vol, ctx, &placeholders));
    }

    for (k, v) in resolved_manifest_env(manifest, ctx, &placeholders) {
        args.push("-e".into());
        args.push(format!("{}={}", k, v));
    }

    // v0.2.61 (Option H): caller-injected env, last so it can't be
    // shadowed by a manifest env of the same key. Values are passed
    // verbatim (already-resolved by the caller) — NOT run through
    // `resolve_value`, since these are runtime-minted secrets, not
    // manifest placeholder templates.
    for (k, v) in extra_env {
        args.push("-e".into());
        args.push(format!("{}={}", k, v));
    }
    for k in inherit_env {
        args.push("-e".into());
        args.push(k.clone());
    }

    // v0.2.49 Bug E (mirrored from build_podman_run_args): only honour
    // the command override when the manifest declares a non-empty
    // `command`. Declarative manifests with empty command let the
    // image's ENTRYPOINT run unmolested.
    //
    // v0.2.52 V52-D.1: also drop the override when the manifest
    // declares a pathological runtime (`command: "podman"` /
    // unsubstituted `{module_image}` in args / etc.). See
    // `is_runtime_pathological` for the full indicator set.
    //
    // v0.2.103 (Fix 5, mirrored from build_podman_run_args): a
    // non-empty, non-pathological `command` replaces the image's
    // ENTRYPOINT via `--entrypoint` instead of being appended after
    // the image as CMD — podman APPENDS CMD to the image ENTRYPOINT,
    // so the CMD form doubled the invocation on ENTRYPOINT-bearing
    // images (argparse exit 2, crash loop). Multi-word commands split
    // on whitespace: first word is the `--entrypoint`, the rest lead
    // the CMD ahead of `runtime.args`. The split runs on the RAW
    // template BEFORE placeholder resolution (v0.2.103 review R3
    // LOW-1): a `{HOME}` resolving to a path with spaces must stay
    // ONE argv element — splitting after resolution broke such paths.
    let runtime_skip_cmd = runtime.command.is_empty()
        || is_runtime_pathological(&runtime.command, &runtime.args, Some(&manifest.id));
    let mut command_words: Vec<String> = Vec::new();
    if !runtime_skip_cmd {
        command_words = runtime
            .command
            .split_whitespace()
            .map(|w| resolve_value(w, ctx, &placeholders))
            .collect();
        if let Some(first) = command_words.first() {
            args.push("--entrypoint".into());
            args.push(first.clone());
        }
    }

    args.push(image.to_string());
    if !runtime_skip_cmd {
        for w in command_words.iter().skip(1) {
            args.push(w.clone());
        }
        for a in &runtime.args {
            args.push(resolve_value(a, ctx, &placeholders));
        }
    }

    Ok(args)
}

/// v0.2.52 V52-D.1: detect the pre-v0.2.49 Bug E manifest pattern that
/// turned `runtime.command` + `runtime.args` into a literal podman
/// invocation embedded as the container CMD. Returns `true` when the
/// runtime block is unsafe to honour and the caller should drop the
/// CMD override (falling back to the image's ENTRYPOINT).
///
/// ## Indicators (any → pathological)
///
/// 1. `command` is the bare name of a container runtime —
///    `podman` / `docker` — which strongly implies the manifest author
///    pasted the launcher-side invocation into the container-side
///    command. A legit module's `runtime.command` would be
///    `python` / `node` / `<custom binary>`, never the orchestrator.
///
/// 2. `command` is a generic shell (`sh` / `bash`) **without** a `-c`
///    flag in `args`. A legit shell invocation always uses
///    `sh -c "..."` so the first arg should be `-c`. Without `-c` the
///    container would just open an interactive shell that dies
///    immediately under podman's `-d` (non-tty) mode — almost
///    certainly not the publisher's intent.
///
/// 3. Any element of `args` contains an unsubstituted `{module_image}`
///    placeholder. The launcher never substitutes `{module_image}`
///    (it's the launcher-side variable for the image tag passed to
///    `podman run` — i.e. the positional image arg, not a CMD arg).
///    Its presence anywhere in the CMD override means the manifest
///    author copy-pasted the wrong substitution context.
///
/// ## Logging
///
/// When pathological, emit a single `eprintln!` warning naming the
/// module so operators can spot stale catalog rows in launcher logs.
/// We don't return an error: the v0.2.49 contract is that broken
/// manifests degrade to "ignore CMD override, hope ENTRYPOINT works"
/// rather than fail the start — most images have a valid ENTRYPOINT
/// even when the manifest's CMD is garbage.
///
/// The function is `pub(crate)` so the reaper (V52-D.2) can reuse the
/// same indicator set when scanning existing containers' Config.Cmd
/// for the same pathology.
pub fn is_runtime_pathological(command: &str, args: &[String], module_id: Option<&str>) -> bool {
    let cmd_trim = command.trim();

    // Indicator 1: command is a container runtime binary name.
    if matches!(cmd_trim, "podman" | "docker") {
        tracing::warn!(
            module = module_id.unwrap_or("<unknown>"),
            command = cmd_trim,
            "[container_runtime] module declares runtime.command as a \
             container-runtime binary name. This is the pre-v0.2.49 Bug E \
             manifest pattern. Dropping CMD override; using image ENTRYPOINT. \
             Publisher should rebuild the image with runtime.command='' (and \
             rely on the image's ENTRYPOINT) OR set command to the actual \
             in-container binary (e.g. 'python', 'node')."
        );
        return true;
    }

    // Indicator 2: shell without -c flag.
    if matches!(cmd_trim, "sh" | "bash") {
        // Look for `-c` anywhere in args. A legit shell invocation
        // always includes -c; without it the shell would exit
        // immediately under -d mode.
        let has_dash_c = args.iter().any(|a| a == "-c");
        if !has_dash_c {
            tracing::warn!(
                module = module_id.unwrap_or("<unknown>"),
                command = cmd_trim,
                "[container_runtime] module declares a shell runtime.command \
                 without a '-c' arg. A detached shell with no command exits \
                 immediately. Dropping CMD override; using image ENTRYPOINT."
            );
            return true;
        }
    }

    // Indicator 3: unsubstituted {module_image} placeholder in args.
    // The launcher never substitutes {module_image} (it's a launcher-
    // side variable for the positional image arg, not a CMD-side one).
    if args.iter().any(|a| a.contains("{module_image}")) {
        tracing::warn!(
            module = module_id.unwrap_or("<unknown>"),
            "[container_runtime] module declares runtime.args containing an \
             unsubstituted '{{module_image}}' placeholder. This is the pre-v0.2.49 \
             Bug E pattern. Dropping CMD override; using image ENTRYPOINT. \
             Publisher should rebuild the image with the actual in-container CMD \
             (or empty `command` to rely on the image's ENTRYPOINT)."
        );
        return true;
    }

    false
}

/// v0.2.49 Stream A: best-effort `mkdir -p` for each volume's host path
/// for a GLOBAL container. Sibling of [`ensure_volume_host_dirs`] that
/// substitutes `"global"` for `{project_slug}`.
pub async fn ensure_volume_host_dirs_global(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    rl_port: u16,
) {
    let placeholders = rl_placeholders_global(rl_port);
    for vol in &manifest.runtime.volumes {
        let host_resolved = resolve_value(&vol.host, ctx, &placeholders);
        let path = PathBuf::from(&host_resolved);
        if let Err(e) = tokio::fs::create_dir_all(&path).await {
            tracing::warn!(
                path = %path.display(),
                error = %e,
                "[container_runtime] global mkdir -p failed (will let the runtime \
                 surface the error)"
            );
        }
    }
}

/// Replace `[^A-Za-z0-9._-]` with `_` so a hostile string can never
/// escape its directory. Idempotent on already-safe input.
pub fn sanitize_path_component(s: &str) -> String {
    s.chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '.' || c == '_' || c == '-' {
                c
            } else {
                '_'
            }
        })
        .collect()
}

/// Path inside the container for a given (embedding_source, version)
/// pair. The container's bind mount lives at `/data/state/...` and
/// mirrors the host-side state dir.
pub fn container_weights_path(embedding_source: &str, version: &str) -> String {
    format!(
        "/data/state/rl_model_{}_{}.pt",
        sanitize_path_component(embedding_source),
        sanitize_path_component(version),
    )
}

// ─── V52-D.2: legacy container reaper ────────────────────────────────

/// v0.2.52 V52-D.2: classification of a `podman ps -a` row against
/// the launcher's DB state. The reaper enumerates containers whose
/// names match the prefix patterns the launcher uses for module
/// containers (`<module_id>` or `<module_id>-<project_slug>`) and
/// classifies each into one of these buckets.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ReaperVerdict {
    /// Container's Config.Cmd carries the unsubstituted
    /// `{module_image}` placeholder — pre-v0.2.49 Bug E pattern. The
    /// process inside will argparse-fail and restart-loop forever.
    BrokenCmd,
    /// No `module_installs` row claims this container_name. Most
    /// likely a leftover from a manual `podman run` debug session OR
    /// a pre-v0.2.10 launcher leftover that didn't carry the
    /// project-slug suffix convention.
    Orphan,
    /// Container is running an image tag that doesn't match the DB
    /// row's expected `install.container.image:tag`. Most often
    /// caused by an upgrade where the launcher recreated the row but
    /// the old container kept running with the stale image.
    StaleImage,
    /// Container is healthy and tracked by a DB row. Do NOT reap.
    Healthy,
}

/// v0.2.52 V52-D.2: parsed `podman ps -a` row used by the reaper.
/// Only the fields the reaper consults — no podman-internal noise.
#[derive(Debug, Clone)]
pub struct ContainerSnapshot {
    pub name: String,
    /// Full image reference (e.g. `ghcr.io/hotak92/vct-rl-reranker:0.1.0`).
    pub image: String,
    /// The container's CMD as podman reports it (string-joined argv).
    pub cmd: String,
    /// v0.2.100 (WP-06): the container's labels — the reaper removes only a
    /// container carrying THIS install's launcher label.
    pub labels: super::container_ownership::Labels,
}

/// v0.2.52 V52-D.2: classify a single container snapshot against the
/// DB's claimed container_name set + the expected image:tag for the
/// container's apparent module.
///
/// Args:
/// * `snap`: the container row pulled from `podman ps -a`.
/// * `claimed_names`: container_names that at least one
///   `module_installs` row references. A container whose name is NOT
///   in this set is Orphan (no DB row claims it).
/// * `expected_image_for`: lookup `(container_name) -> Option<image_ref>`
///   that returns the expected `image:tag` for a tracked container.
///   Returning `None` means "no expected image known" → can't
///   stale-image-check. Used in tests with mock closures.
///
/// Returns the verdict; the caller decides whether to issue
/// `podman rm -f`.
pub fn classify_container_for_reaper<F>(
    snap: &ContainerSnapshot,
    claimed_names: &std::collections::HashSet<String>,
    expected_image_for: F,
) -> ReaperVerdict
where
    F: Fn(&str) -> Option<String>,
{
    // Indicator 1 (highest priority): broken Cmd. A literal
    // `{module_image}` in the container's Cmd is unambiguous evidence
    // of the pre-v0.2.49 Bug E manifest — those containers WILL
    // restart-loop. Reap regardless of DB ownership.
    if snap.cmd.contains("{module_image}") {
        return ReaperVerdict::BrokenCmd;
    }

    // Indicator 2: orphan — no DB row claims this name. Includes the
    // V52-E `vct-rl-reranker` (bare, no suffix) case.
    if !claimed_names.contains(&snap.name) {
        return ReaperVerdict::Orphan;
    }

    // Indicator 3: image-version drift. The container is claimed by
    // a DB row but its actual image tag differs from what the
    // manifest declares the row should be using. Compare on the
    // full image ref (with tag, including variant suffix). When the
    // expected image is unknown we can't conclude; treat as healthy.
    if let Some(expected) = expected_image_for(&snap.name) {
        // Tolerate minor formatting (podman occasionally normalises
        // `docker.io/library/foo:tag` to `foo:tag` in its inspect
        // output). Compare the trailing `<image>:<tag>` substring.
        if !image_refs_equivalent(&snap.image, &expected) {
            return ReaperVerdict::StaleImage;
        }
    }

    ReaperVerdict::Healthy
}

/// v0.2.52 V52-D.2: lenient image-ref equivalence check used by the
/// reaper. Podman occasionally rewrites registry prefixes in
/// `inspect` output vs what the manifest declares (e.g.
/// `docker.io/library/foo:tag` ↔ `foo:tag`). The reaper should not
/// reap a healthy container over a cosmetic prefix difference, so we
/// compare the trailing `<image>:<tag>` segment.
///
/// Rule: equal if the strings are byte-equal, OR if one ends with
/// the other after the last `/`.
pub fn image_refs_equivalent(a: &str, b: &str) -> bool {
    if a == b {
        return true;
    }
    let a_tail = a.rsplit('/').next().unwrap_or(a);
    let b_tail = b.rsplit('/').next().unwrap_or(b);
    a_tail == b_tail
}

/// v0.2.52 V52-D.2: parse `<runtime> ps -a --format json` output into a
/// vec of `ContainerSnapshot`. The two runtimes print different shapes,
/// and both are read:
///
/// * podman: ONE JSON array of objects; `Names` and `Command` are arrays
///   of strings (`Command` is the argv).
/// * docker: one JSON object PER LINE (JSON Lines); `Names` is a string
///   (comma-separated when a container has several names) and `Command`
///   is a string wrapped in double quotes, truncated unless `--no-trunc`.
///   The only reader of the command is the `{module_image}` check, so a
///   truncated command can at worst miss a broken container, never flag a
///   healthy one. `Labels` (a `k=v,k2=v2` string on docker) is read by
///   `labels_from_ps_row`, which already accepts both shapes.
///
/// Reading only the podman shape made every reaper pass on a Docker host
/// fail with "trailing characters" and skip.
///
/// Soft-fail: missing fields produce empty strings; malformed JSON
/// returns `Err`. The reaper treats `Err` as "skip this pass" rather
/// than "panic" — a failed parse should not block the launcher boot.
pub fn parse_podman_ps_json(json_str: &str) -> Result<Vec<ContainerSnapshot>, String> {
    let trimmed = json_str.trim();
    let rows: Vec<serde_json::Value> = if trimmed.starts_with('[') {
        let raw: serde_json::Value =
            serde_json::from_str(trimmed).map_err(|e| format!("parse ps json: {}", e))?;
        raw.as_array()
            .cloned()
            .ok_or_else(|| "ps json: top-level not an array".to_string())?
    } else {
        trimmed
            .lines()
            .map(str::trim)
            .filter(|l| !l.is_empty())
            .map(|l| {
                serde_json::from_str::<serde_json::Value>(l)
                    .map_err(|e| format!("parse ps json line: {}", e))
            })
            .collect::<Result<_, _>>()?
    };

    let mut out = Vec::with_capacity(rows.len());
    for entry in &rows {
        if !entry.is_object() {
            return Err("ps json: a row is not an object".to_string());
        }
        let name = match entry.get("Names") {
            Some(serde_json::Value::Array(a)) => a
                .first()
                .and_then(|v| v.as_str())
                .map(|s| s.trim().to_string())
                .unwrap_or_default(),
            Some(serde_json::Value::String(s)) => {
                s.split(',').next().unwrap_or("").trim().to_string()
            }
            _ => String::new(),
        };
        let image = entry
            .get("Image")
            .and_then(|v| v.as_str())
            .map(String::from)
            .unwrap_or_default();
        let cmd_parts = match entry.get("Command") {
            Some(serde_json::Value::Array(a)) => a
                .iter()
                .filter_map(|v| v.as_str())
                .collect::<Vec<_>>()
                .join(" "),
            Some(serde_json::Value::String(s)) => s.trim().trim_matches('"').to_string(),
            _ => String::new(),
        };
        if name.is_empty() {
            // No usable name → cannot reap by name; skip.
            continue;
        }
        let labels = super::container_ownership::labels_from_ps_row(entry);
        out.push(ContainerSnapshot {
            name,
            image,
            cmd: cmd_parts,
            labels,
        });
    }
    Ok(out)
}

/// v0.2.100 (WP-06, L2-F17): what the reaper may do with one examined
/// container. The DB verdict alone never removes anything any more: the
/// container must ALSO carry THIS install's launcher label
/// ([`super::container_ownership::LAUNCHER_LABEL`]), set at creation by
/// [`build_podman_run_args_with_env`] / [`build_podman_run_args_global_inheriting`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ReapDecision {
    /// Healthy — nothing to do.
    Keep,
    /// Pathological AND labelled by this install: `rm -f`.
    Remove(ReaperVerdict),
    /// Pathological by the DB, but unlabelled (pre-0.2.100 or not ours):
    /// never removed; logged once and recorded (`module_container_unlabelled`).
    LeaveUnlabelled(ReaperVerdict),
    /// Pathological by the DB, but labelled by ANOTHER install: never removed.
    LeaveOtherInstall(ReaperVerdict, String),
}

/// Pure: the reaper's decision for one snapshot (name filter already
/// passed). Requires the DB verdict AND the launcher label.
pub fn reap_decision<F>(
    snap: &ContainerSnapshot,
    claimed_names: &std::collections::HashSet<String>,
    expected_image_for: F,
    owner_id: Option<&str>,
) -> ReapDecision
where
    F: Fn(&str) -> Option<String>,
{
    use super::container_ownership::{launcher_label_verdict, LabelVerdict};
    let verdict = classify_container_for_reaper(snap, claimed_names, expected_image_for);
    if verdict == ReaperVerdict::Healthy {
        return ReapDecision::Keep;
    }
    match launcher_label_verdict(&snap.labels, owner_id) {
        LabelVerdict::Ours => ReapDecision::Remove(verdict),
        LabelVerdict::Unlabelled => ReapDecision::LeaveUnlabelled(verdict),
        LabelVerdict::OtherInstall(id) => ReapDecision::LeaveOtherInstall(verdict, id),
    }
}

/// v0.2.100 (W4R-01): what a module START may do with an existing container
/// that already has the name it is about to `run` under. The reaper's label
/// gate ([`reap_decision`]) and this are the two ownership-checked removal
/// paths; both read the container's own
/// [`super::container_ownership::LAUNCHER_LABEL`] before an `rm -f`. (The
/// hub's global restart and the explicit stop paths also remove a module's
/// container by name — owner-deferred to v0.2.102 to route them through the
/// same check, v0.2.100 final review NB-R2.) A
/// container with NO label (created before v0.2.100, by any install) is
/// removed here only on the DB claim PLUS [`PreLabelEvidence`] read from the
/// container itself (R18-08) — never on the DB claim alone.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PreStartRemoval {
    /// No container has the name: nothing to remove, go ahead.
    Proceed,
    /// Remove it (`rm -f`), then run. `unlabelled` = it carries no launcher
    /// label and is replaced only because the caller's DB claims the name
    /// (the ≤0.2.99 upgrade path) — logged.
    Remove { unlabelled: bool },
    /// Refuse the start and remove nothing; the text names the container
    /// and why.
    Refuse(String),
}

/// v0.2.100 (R18-08, R18F-06): what an UNLABELLED container itself says
/// about where its data comes from — read only when the DB claims the name
/// and the container carries no launcher label (the ≤0.2.99 upgrade path).
///
/// Two sources of evidence are compared against the container's own mounts
/// and env:
/// - the state root ([`crate::paths::vct_root_dir`]) whose `launcher.db`
///   holds the claim;
/// - the module install's recorded configuration ([`ModuleClaim`]): the
///   binds and named volumes THIS launcher's manifest for the claimed module
///   mounts, resolved exactly as the `-v` args it would run it with.
///
/// What the evidence proves is the STATE ROOT, not the install: the root is
/// per user (`~/.vct` unless `VCT_STATE_DIR` differs), so two installs of
/// one user that share it — and share its `launcher.db`, the claim itself —
/// cannot be told apart by it. A container whose data comes from anywhere
/// else, or that feeds a recorded mount point from a different source,
/// keeps data this install cannot show is its own.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PreLabelEvidence {
    /// Not read (the decision did not need it).
    NotRead,
    /// The container could not be inspected for mounts / env.
    Unreadable(String),
    /// A bind-mount source or an absolute-path env value under this
    /// launcher's state root, or a mount equal to one the module install's
    /// recorded configuration declares: `what` names it.
    ThisInstall(String),
    /// A mount point the recorded configuration declares is fed from a
    /// different source than the one recorded — the configuration of some
    /// other state root (another user's `{HOME}`, another `VCT_STATE_DIR`).
    Contradicts { found: String, recorded: String },
    /// It mounts data (a bind outside this state root, or a named volume)
    /// that neither lies under this state root nor is a mount the recorded
    /// configuration declares.
    Foreign { source: String, state_root: String },
    /// No bind or volume mounts and no path into any state root: nothing on
    /// it identifies ANY state root. Replacing it discards whatever it keeps
    /// in its own writable layer (the shipped RL module keeps nothing there).
    Stateless,
}

/// One mount the module install's recorded configuration says its container
/// has: a bind (`source` = host path) or a named volume (`source` = name).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RecordedMount {
    pub volume: bool,
    /// The source as the `-v` arg names it, plus (binds) its canonical form
    /// when that differs — either spelling matches.
    pub sources: Vec<String>,
    pub destination: String,
}

impl RecordedMount {
    fn describe(&self) -> String {
        let kind = if self.volume {
            "named volume"
        } else {
            "bind mount"
        };
        format!(
            "{} {} at {}",
            kind,
            self.sources.first().map(String::as_str).unwrap_or(""),
            self.destination
        )
    }
}

/// What this launcher's DB says about the module a start is about to
/// (re)create: whether it records the install (`claimed`), and the mounts the
/// install's manifest gives its container (the evidence for an unlabelled
/// ≤0.2.99 container, R18F-06).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ModuleClaim {
    pub claimed: bool,
    pub recorded_mounts: Vec<RecordedMount>,
}

impl ModuleClaim {
    /// A claim with no recorded mounts (a module that declares none, and tests).
    pub fn bare(claimed: bool) -> Self {
        Self {
            claimed,
            recorded_mounts: Vec::new(),
        }
    }
}

/// `inspect` template for [`PreLabelEvidence`]: the mounts and the env.
const PRE_LABEL_INSPECT_FORMAT: &str = "{{json .Mounts}}\t{{json .Config.Env}}";

/// The Python home of the bind-identity rules ([`bind_identity`]); its
/// `_DRIVE_MOUNT_PREFIXES` tuple is parsed from here, so the VM-form prefix
/// table has ONE copy (A>B>C rung B).
const DATA_IDENTITY_PY: &str = include_str!("../../../../../vco_lib/data_identity.py");

/// `_DRIVE_MOUNT_PREFIXES` from `vco_lib/data_identity.py`: where a runtime
/// REPORTS a Windows drive in a bind's `Source` (Docker Desktop WSL2
/// `/run/desktop/mnt/host/`, Hyper-V `/host_mnt/`, WSL2 drvfs `/mnt/`).
/// Unparseable → empty (no VM form is folded, so a VM-form source proves
/// nothing and is refused); a unit test pins the parse.
fn drive_mount_prefixes() -> &'static [String] {
    static PREFIXES: std::sync::OnceLock<Vec<String>> = std::sync::OnceLock::new();
    PREFIXES.get_or_init(|| {
        let Some(start) = DATA_IDENTITY_PY.find("_DRIVE_MOUNT_PREFIXES = (") else {
            return Vec::new();
        };
        let rest = &DATA_IDENTITY_PY[start + "_DRIVE_MOUNT_PREFIXES = (".len()..];
        let Some(end) = rest.find(')') else {
            return Vec::new();
        };
        rest[..end]
            .split(',')
            .filter_map(|s| {
                let s = s.trim();
                s.strip_prefix('"')
                    .and_then(|s| s.strip_suffix('"'))
                    .map(String::from)
            })
            .collect()
    })
}

/// One spelling per host directory, for COMPARISON only (never stored).
/// Must match `vco_lib/data_identity.py::_bind_identity` (control flow
/// mirrored, prefix table parsed from that file — [`drive_mount_prefixes`]):
/// a Windows drive path (`C:\x`, `c:/x`) and the VM forms a runtime reports
/// it in (`/run/desktop/mnt/host/c/x`, `/host_mnt/c/x`, `/mnt/c/x`) all map
/// to `c:/x` — `/` separators, lower-case drive letter, no trailing `/`.
/// The case of the path body is NOT folded: an uncertain match refuses.
pub fn bind_identity(source: &str) -> String {
    let b = source.as_bytes();
    if b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && (b[2] == b'\\' || b[2] == b'/')
    {
        let rest = source[3..].replace('\\', "/");
        return format!(
            "{}:/{}",
            (b[0] as char).to_ascii_lowercase(),
            rest.trim_end_matches('/')
        );
    }
    for prefix in drive_mount_prefixes() {
        if let Some(tail) = source.strip_prefix(prefix.as_str()) {
            let t = tail.as_bytes();
            if !t.is_empty() && t[0].is_ascii_alphabetic() && (t.len() == 1 || t[1] == b'/') {
                let rest = if t.len() > 2 { &tail[2..] } else { "" };
                return format!(
                    "{}:/{}",
                    (t[0] as char).to_ascii_lowercase(),
                    rest.trim_end_matches('/')
                );
            }
        }
    }
    let trimmed = source.trim_end_matches('/');
    if trimmed.is_empty() {
        source.to_string()
    } else {
        trimmed.to_string()
    }
}

/// Is `candidate` (a path as the runtime printed it) `root` or inside it?
/// Separator-agnostic (`\` and `/`), trailing-separator tolerant, VM-form
/// aware ([`bind_identity`]: `/mnt/c/…` ≡ `C:\…`), and case-insensitive on
/// Windows. A relative root proves nothing → `false`.
pub fn path_is_under_root(candidate: &str, root: &Path) -> bool {
    fn norm(s: &str) -> String {
        let s = bind_identity(&s.replace('\\', "/"));
        if cfg!(windows) {
            s.to_lowercase()
        } else {
            s
        }
    }
    fn absolute(s: &str) -> bool {
        let b = s.as_bytes();
        s.starts_with('/')
            || (b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && b[2] == b'/')
    }
    let root = norm(&root.to_string_lossy());
    let cand = norm(candidate);
    if !absolute(&root) || cand.is_empty() {
        return false;
    }
    let base = root.trim_end_matches('/');
    cand == root || cand.starts_with(&format!("{base}/"))
}

/// Is `name` a runtime-generated ANONYMOUS volume name? Docker and podman
/// both name the volume an image `VOLUME` gets (when nothing is mounted at
/// that path) with 64 lower-case hex characters (v0.2.102 NB-R3).
pub fn is_anonymous_volume_name(name: &str) -> bool {
    name.len() == 64
        && name
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// Is `name` a named volume (not a host path) in a `-v name:/dest` arg?
/// The runtimes' rule: a volume name starts alphanumeric and holds only
/// `[A-Za-z0-9_.-]`; anything with a separator or a drive is a bind.
fn is_volume_name(name: &str) -> bool {
    let mut chars = name.chars();
    matches!(chars.next(), Some(c) if c.is_ascii_alphanumeric())
        && chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-'))
}

/// The mounts `manifest` gives the container of `project_slug` — the module
/// install's recorded configuration, resolved exactly as
/// [`build_podman_run_args`] resolves its `-v` args. A bind also carries its
/// canonical host path when that differs (a symlinked `{HOME}`).
pub fn recorded_mounts(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project_slug: &str,
    rl_port: u16,
) -> Vec<RecordedMount> {
    let placeholders = rl_placeholders(rl_port, project_slug);
    manifest
        .runtime
        .volumes
        .iter()
        .filter_map(|vol| {
            let (host, container) = resolve_volume(vol, ctx, &placeholders);
            if host.is_empty() || container.is_empty() {
                return None;
            }
            let volume = is_volume_name(&host);
            let mut sources = vec![host.clone()];
            if !volume {
                if let Ok(c) = dunce::canonicalize(&host) {
                    let c = c.to_string_lossy().to_string();
                    if c != host {
                        sources.push(c);
                    }
                }
            }
            Some(RecordedMount {
                volume,
                sources,
                destination: container,
            })
        })
        .collect()
}

/// The [`ModuleClaim`] for a start of `manifest` in `project`: the DB claim
/// ([`db_claims_module_install`]) and, when claimed, [`recorded_mounts`].
pub fn module_claim_for_start(
    db: &crate::db::Db,
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    project: &ProjectRow,
    rl_port: u16,
) -> ModuleClaim {
    let claimed = db_claims_module_install(db, &project.id, &manifest.id);
    ModuleClaim {
        claimed,
        recorded_mounts: if claimed {
            recorded_mounts(manifest, ctx, &project.slug, rl_port)
        } else {
            Vec::new()
        },
    }
}

/// Pure: classify `inspect --format PRE_LABEL_INSPECT_FORMAT` output against
/// this launcher's state root(s) (the path as configured and canonicalised)
/// and the module install's recorded mounts. In order:
/// 1. unreadable mounts → `Unreadable`;
/// 2. a bind / volume at a recorded mount point from a different source →
///    `Contradicts` (checked first: positive evidence never outweighs it);
/// 3. a bind under the state root, a mount equal to a recorded one, or an
///    env path under the state root → `ThisInstall`;
/// 4. (v0.2.102 NB-R3) every data mount is an ANONYMOUS volume (the
///    runtime-generated 64-hex name an image `VOLUME` gets when nothing is
///    mounted there) at a mount point the module's recorded configuration
///    declares → `ThisInstall`. The ≤0.2.99 per-project module container
///    carried exactly that shape and was refused as "another install". An
///    anonymous volume names no source, so it can never CONTRADICT a
///    recorded mount (step 2 skips it); it only counts as evidence at a
///    declared data path, and only when nothing else is mounted — one
///    unexplained anonymous volume, or any other unrecorded mount, still
///    refuses. The replacement is `rm -f` WITHOUT `-v` on both runtimes, so
///    the anonymous volume and its data survive (unattached, recoverable);
/// 5. any other bind / volume → `Foreign`; none → `Stateless`.
pub fn classify_pre_label_evidence(
    stdout: &str,
    state_roots: &[PathBuf],
    recorded: &[RecordedMount],
) -> PreLabelEvidence {
    let line = stdout.lines().find(|l| !l.trim().is_empty()).unwrap_or("");
    let (mounts_json, env_json) = line.split_once('\t').unwrap_or((line, "null"));
    let mounts = match serde_json::from_str::<serde_json::Value>(mounts_json.trim()) {
        Ok(serde_json::Value::Array(a)) => a,
        Ok(serde_json::Value::Null) => Vec::new(),
        _ => {
            return PreLabelEvidence::Unreadable(format!(
                "unreadable mounts in inspect output {:?}",
                line
            ))
        }
    };
    let env: Vec<String> = match serde_json::from_str::<serde_json::Value>(env_json.trim()) {
        Ok(serde_json::Value::Array(a)) => a
            .iter()
            .filter_map(|v| v.as_str().map(String::from))
            .collect(),
        _ => Vec::new(),
    };
    let under_ours = |p: &str| state_roots.iter().any(|r| path_is_under_root(p, r));
    let same_dest = |a: &str, b: &str| {
        let (a, b) = (a.trim_end_matches('/'), b.trim_end_matches('/'));
        !a.is_empty() && a == b
    };
    // (volume?, source as reported, destination, description)
    let mut data_mounts: Vec<(bool, String, String, String)> = Vec::new();
    for m in &mounts {
        let kind = m
            .get("Type")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        let source = m.get("Source").and_then(|v| v.as_str()).unwrap_or("");
        let dest = m
            .get("Destination")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        match kind.as_str() {
            "bind" => data_mounts.push((
                false,
                source.to_string(),
                dest,
                format!("bind mount {}", source),
            )),
            "volume" => {
                let vol = m
                    .get("Name")
                    .and_then(|v| v.as_str())
                    .filter(|n| !n.is_empty())
                    .unwrap_or(source);
                data_mounts.push((true, vol.to_string(), dest, format!("named volume {}", vol)));
            }
            _ => {}
        }
    }
    let matches_recorded = |volume: bool, source: &str, dest: &str, r: &RecordedMount| {
        r.volume == volume
            && same_dest(&r.destination, dest)
            && r.sources.iter().any(|s| {
                if volume {
                    s == source
                } else {
                    bind_identity(&s.replace('\\', "/"))
                        == bind_identity(&source.replace('\\', "/"))
                }
            })
    };
    // NB-R3: an anonymous volume at a declared data path (see step 4).
    let anon_at_declared = |volume: bool, source: &str, dest: &str| {
        volume
            && is_anonymous_volume_name(source)
            && recorded.iter().any(|r| same_dest(&r.destination, dest))
    };
    for (volume, source, dest, what) in &data_mounts {
        if anon_at_declared(*volume, source, dest) {
            continue; // names no source — cannot contradict a recorded one
        }
        let at_point: Vec<&RecordedMount> = recorded
            .iter()
            .filter(|r| same_dest(&r.destination, dest))
            .collect();
        if !at_point.is_empty()
            && !at_point
                .iter()
                .any(|r| matches_recorded(*volume, source, dest, r))
        {
            return PreLabelEvidence::Contradicts {
                found: format!("{} at {}", what, dest),
                recorded: at_point[0].describe(),
            };
        }
    }
    for (volume, source, dest, what) in &data_mounts {
        if !*volume && under_ours(source) {
            return PreLabelEvidence::ThisInstall(what.clone());
        }
        if recorded
            .iter()
            .any(|r| matches_recorded(*volume, source, dest, r))
        {
            return PreLabelEvidence::ThisInstall(format!(
                "{} at {} (the module's recorded mount)",
                what, dest
            ));
        }
    }
    for kv in &env {
        if let Some((k, v)) = kv.split_once('=') {
            if under_ours(v) {
                return PreLabelEvidence::ThisInstall(format!("env {}={}", k, v));
            }
        }
    }
    if !data_mounts.is_empty()
        && data_mounts
            .iter()
            .all(|(v, s, d, _)| anon_at_declared(*v, s, d))
    {
        let points: Vec<&str> = data_mounts.iter().map(|(_, _, d, _)| d.as_str()).collect();
        return PreLabelEvidence::ThisInstall(format!(
            "anonymous volume(s) only, at the module's declared data path(s) {}",
            points.join(", ")
        ));
    }
    match data_mounts.into_iter().next() {
        Some((_, _, _, what)) => PreLabelEvidence::Foreign {
            source: what,
            state_root: state_roots
                .first()
                .map(|r| r.display().to_string())
                .unwrap_or_default(),
        },
        None => PreLabelEvidence::Stateless,
    }
}

/// This launcher's state root, as configured and canonicalised (deduped).
fn launcher_state_roots() -> Vec<PathBuf> {
    let root = crate::paths::vct_root_dir();
    let mut roots = vec![root.clone()];
    if let Ok(c) = dunce::canonicalize(&root) {
        if c != root {
            roots.push(c);
        }
    }
    roots
}

/// Read [`PreLabelEvidence`] for `name` (one extra `inspect`).
pub async fn read_pre_label_evidence<R: super::container_ownership::ContainerRunner>(
    runner: &R,
    name: &str,
    state_roots: &[PathBuf],
    recorded: &[RecordedMount],
) -> PreLabelEvidence {
    match runner
        .run(
            &[
                "inspect",
                "--type",
                "container",
                "--format",
                PRE_LABEL_INSPECT_FORMAT,
                name,
            ],
            std::time::Duration::from_secs(10),
        )
        .await
    {
        Ok(o) if o.success => classify_pre_label_evidence(&o.stdout, state_roots, recorded),
        Ok(o) => {
            PreLabelEvidence::Unreadable(format!("inspect {} failed: {}", name, o.stderr.trim()))
        }
        Err(e) => PreLabelEvidence::Unreadable(e),
    }
}

/// Pure: the pre-start removal decision for `name`, from its read
/// [`super::container_ownership::Identity`], THIS install's `owner_id`
/// ([`super::container_ownership::launcher_owner_id`]), whether the
/// caller's launcher DB records the module install that derives this name
/// (`claimed`), and — for an unlabelled container only — what the container
/// itself says about its install (`pre_label`). `runtime` names the binary
/// in the hand-removal hint.
///
/// * absent → [`PreStartRemoval::Proceed`];
/// * labelled by this install → `Remove`;
/// * unlabelled AND claimed → decided by `pre_label` (R18-08, R18F-06):
///   - `ThisInstall` (a mount / env path under this launcher's state root,
///     or a mount equal to one the module install's recorded configuration
///     declares) → `Remove { unlabelled: true }`. This proves the STATE
///     ROOT, which is per user (`~/.vct` unless `VCT_STATE_DIR` differs):
///     installs of one user sharing it — and its `launcher.db`, whose claim
///     this is — are not told apart;
///   - `Stateless` (no bind or volume mounts, no state path — nothing
///     identifies ANY state root) → `Remove { unlabelled: true }`, so the
///     ≤0.2.99 upgrade of a module without mounts keeps working. Residuals,
///     stated: `rm -f` discards whatever the container kept in its own
///     writable layer (the shipped RL module keeps nothing there), and
///     another ≤0.2.99 install's mount-less container of the same name is
///     indistinguishable from ours and is replaced the same way;
///   - `Contradicts` (a recorded mount point fed from another source) and
///     `Foreign` (data neither under this state root nor recorded) →
///     `Refuse`, naming the container, the data it mounts, and how to
///     remove it by hand;
///   - `Unreadable` / `NotRead` → `Refuse` (never guess);
/// * labelled by ANOTHER install → `Refuse`, naming the install id;
/// * unlabelled and unclaimed, or unreadable → `Refuse` (never guess);
/// * podman storage-only leftover → `Remove` when claimed (nothing runs
///   under it, and it blocks the name), else `Refuse`.
pub fn pre_start_removal_decision(
    name: &str,
    identity: &super::container_ownership::Identity,
    owner_id: Option<&str>,
    claimed: bool,
    pre_label: &PreLabelEvidence,
    runtime: &str,
) -> PreStartRemoval {
    use super::container_ownership::{launcher_label_verdict, ContainerState, LabelVerdict};
    match &identity.state {
        ContainerState::Missing => return PreStartRemoval::Proceed,
        ContainerState::Unknown(why) => {
            return PreStartRemoval::Refuse(format!(
                "not starting: container '{}' could not be read to check which install created \
                 it ({}), so it is not removed",
                name, why
            ))
        }
        ContainerState::StorageOnly => {
            return if claimed {
                PreStartRemoval::Remove { unlabelled: true }
            } else {
                PreStartRemoval::Refuse(format!(
                    "not starting: a storage-only container '{}' holds the name and no module \
                     install in this launcher claims it, so it is not removed",
                    name
                ))
            };
        }
        _ => {}
    }
    match launcher_label_verdict(&identity.labels, owner_id) {
        LabelVerdict::Ours => PreStartRemoval::Remove { unlabelled: false },
        LabelVerdict::Unlabelled if claimed => {
            let by_hand = format!(
                "If it is this install's, remove it by hand (`{} rm -f {}`) and start the module again",
                runtime, name
            );
            match pre_label {
                PreLabelEvidence::ThisInstall(_) | PreLabelEvidence::Stateless => {
                    PreStartRemoval::Remove { unlabelled: true }
                }
                PreLabelEvidence::Contradicts { found, recorded } => PreStartRemoval::Refuse(format!(
                    "not starting: container '{}' carries no launcher label and has {}, where this \
                     install's module configuration mounts {} — it may belong to another VCO install \
                     on this machine, so it is not removed. {}",
                    name, found, recorded, by_hand
                )),
                PreLabelEvidence::Foreign { source, state_root } => PreStartRemoval::Refuse(format!(
                    "not starting: container '{}' carries no launcher label and keeps data in {}, \
                     outside this launcher's state directory {} and not among the mounts this \
                     install's module configuration records — it may belong to another VCO \
                     install on this machine, so it is not removed. {}",
                    name, source, state_root, by_hand
                )),
                PreLabelEvidence::Unreadable(why) => PreStartRemoval::Refuse(format!(
                    "not starting: container '{}' carries no launcher label and its mounts could not \
                     be read to check which install created it ({}), so it is not removed. {}",
                    name, why, by_hand
                )),
                PreLabelEvidence::NotRead => PreStartRemoval::Refuse(format!(
                    "not starting: container '{}' carries no launcher label and nothing was read to \
                     show which install created it, so it is not removed. {}",
                    name, by_hand
                )),
            }
        }
        LabelVerdict::Unlabelled => PreStartRemoval::Refuse(format!(
            "not starting: container '{}' exists, carries no launcher label and no module \
             install in this launcher claims it, so it is not removed",
            name
        )),
        LabelVerdict::OtherInstall(id) if owner_id.is_none() => PreStartRemoval::Refuse(format!(
            "not starting: container '{}' carries launcher install label '{}' and this \
             launcher's own install root could not be resolved, so it cannot prove the container \
             is its own — it is not removed",
            name, id
        )),
        LabelVerdict::OtherInstall(id) => PreStartRemoval::Refuse(format!(
            "not starting: container '{}' was created by another VCO install (install id '{}') \
             on this machine; it is not removed. Stop it from that install, or give this \
             project a different slug",
            name, id
        )),
    }
}

/// Read `name`'s labels — and, for an unlabelled container the DB claims,
/// its mounts / env ([`PreLabelEvidence`]) — and apply
/// [`pre_start_removal_decision`]. No action.
pub async fn read_pre_start_decision<R: super::container_ownership::ContainerRunner>(
    runner: &R,
    name: &str,
    owner_id: Option<&str>,
    claim: &ModuleClaim,
) -> PreStartRemoval {
    read_pre_start_decision_in(runner, name, owner_id, claim, &launcher_state_roots()).await
}

/// [`read_pre_start_decision`] against explicit state roots (tests).
pub async fn read_pre_start_decision_in<R: super::container_ownership::ContainerRunner>(
    runner: &R,
    name: &str,
    owner_id: Option<&str>,
    claim: &ModuleClaim,
    state_roots: &[PathBuf],
) -> PreStartRemoval {
    use super::container_ownership::{launcher_label_verdict, ContainerState, LabelVerdict};
    let identity = super::container_ownership::read_identity(runner, name).await;
    let existing = !matches!(
        identity.state,
        ContainerState::Missing | ContainerState::StorageOnly | ContainerState::Unknown(_)
    );
    let claimed = claim.claimed;
    let needs_evidence = claimed
        && existing
        && matches!(
            launcher_label_verdict(&identity.labels, owner_id),
            LabelVerdict::Unlabelled
        );
    let pre_label = if needs_evidence {
        read_pre_label_evidence(runner, name, state_roots, &claim.recorded_mounts).await
    } else {
        PreLabelEvidence::NotRead
    };
    pre_start_removal_decision(
        name,
        &identity,
        owner_id,
        claimed,
        &pre_label,
        runner.runtime_name(),
    )
}

/// Read `name`, apply [`pre_start_removal_decision`], and act: `rm -f` when
/// allowed (a failed `rm` is logged; the `run` that follows then reports the
/// name clash), nothing otherwise. `Err` = the start must be refused. Both
/// module-start surfaces (the launcher's `module_service` and the hub's
/// `module_supervisor`) call this — one home for the rule.
pub async fn clear_name_for_start<R: super::container_ownership::ContainerRunner>(
    runner: &R,
    name: &str,
    owner_id: Option<&str>,
    claim: &ModuleClaim,
) -> Result<(), String> {
    clear_name_for_start_in(runner, name, owner_id, claim, &launcher_state_roots()).await
}

/// [`clear_name_for_start`] against explicit state roots (tests).
pub async fn clear_name_for_start_in<R: super::container_ownership::ContainerRunner>(
    runner: &R,
    name: &str,
    owner_id: Option<&str>,
    claim: &ModuleClaim,
    state_roots: &[PathBuf],
) -> Result<(), String> {
    match read_pre_start_decision_in(runner, name, owner_id, claim, state_roots).await {
        PreStartRemoval::Proceed => Ok(()),
        PreStartRemoval::Refuse(msg) => {
            tracing::warn!(container = %name, "[container_runtime] module start: {}", msg);
            Err(msg)
        }
        PreStartRemoval::Remove { unlabelled } => {
            if unlabelled {
                tracing::info!(
                    container = %name,
                    "[container_runtime] module start: replacing a container with no launcher \
                     label (created before v0.2.100) — this launcher's module install claims \
                     its name, and its mounts show this launcher's state directory, the module's \
                     recorded mounts, or no mounts at all"
                );
            }
            match runner
                .run(&["rm", "-f", name], std::time::Duration::from_secs(60))
                .await
            {
                Ok(o) if o.success => {}
                Ok(o) => tracing::warn!(
                    container = %name,
                    stderr = %o.stderr.chars().take(200).collect::<String>(),
                    "[container_runtime] module start: `rm -f` exited non-zero"
                ),
                Err(e) => tracing::warn!(
                    container = %name,
                    error = %e,
                    "[container_runtime] module start: `rm -f` could not run"
                ),
            }
            Ok(())
        }
    }
}

/// [`clear_name_for_start`] against the real `runtime` binary and THIS
/// install's owner id; `claim` from [`module_claim_for_start`].
pub async fn clear_module_name_for_start(
    runtime: &str,
    name: &str,
    claim: &ModuleClaim,
) -> Result<(), String> {
    let runner = super::container_ownership::RuntimeRunner {
        binary: std::path::PathBuf::from(runtime),
        runtime: runtime.to_string(),
    };
    let owner = super::container_ownership::launcher_owner_id();
    clear_name_for_start(&runner, name, owner.as_deref(), claim).await
}

/// Check-only form for a caller that must refuse BEFORE it stops anything
/// (the launcher's restart): `Err` when the start would be refused, `Ok`
/// otherwise; never removes.
pub async fn check_module_name_for_start(
    runtime: &str,
    name: &str,
    claim: &ModuleClaim,
) -> Result<(), String> {
    let runner = super::container_ownership::RuntimeRunner {
        binary: std::path::PathBuf::from(runtime),
        runtime: runtime.to_string(),
    };
    let owner = super::container_ownership::launcher_owner_id();
    match read_pre_start_decision(&runner, name, owner.as_deref(), claim).await {
        PreStartRemoval::Refuse(msg) => Err(msg),
        _ => Ok(()),
    }
}

/// Does this launcher DB record the module install whose container a start
/// is about to (re)create? An unreadable DB claims nothing.
pub fn db_claims_module_install(db: &crate::db::Db, project_id: &str, module_id: &str) -> bool {
    matches!(db.get_module_install(project_id, module_id), Ok(Some(_)))
}

/// What one reaper pass did.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ReapReport {
    pub reaped: usize,
    pub errors: usize,
    /// Pathological-by-DB containers left alone because they carry no
    /// launcher label (the `module_container_unlabelled` record).
    pub unlabelled: Vec<String>,
    /// … left alone because another install's launcher created them.
    pub other_install: Vec<String>,
}

/// v0.2.52 V52-D.2: top-level reaper entry point. Enumerates all
/// containers via `<runtime> ps -a --format json`, and for every one the
/// `name_filter` admits, removes it (`rm -f`) ONLY when the DB verdict is
/// BrokenCmd / Orphan / StaleImage AND (v0.2.100) it carries THIS install's
/// launcher label — see [`reap_decision`]. An unlabelled or
/// foreign-labelled container of the same name shape is never removed and is
/// logged once.
///
/// Soft-fail throughout: a `ps` failure reaps nothing this pass; an `rm`
/// failure is logged per container.
///
/// Args:
/// * `runtime`: `"podman"` or `"docker"`.
/// * `claimed_names`: container_names referenced by `module_installs` rows.
/// * `expected_image_for`: container_name → expected image:tag.
/// * `name_filter`: which names are examined at all (launcher-managed module
///   name patterns — never Weaviate / Ollama / the user's own containers).
/// * `owner_id`: THIS install's id ([`super::container_ownership::launcher_owner_id`]);
///   `None` reaps nothing.
pub async fn reap_pathological_containers<F, G>(
    runtime: &str,
    claimed_names: &std::collections::HashSet<String>,
    expected_image_for: F,
    name_filter: G,
    owner_id: Option<&str>,
) -> ReapReport
where
    F: Fn(&str) -> Option<String>,
    G: Fn(&str) -> bool,
{
    let runner = super::container_ownership::RuntimeRunner {
        binary: std::path::PathBuf::from(runtime),
        runtime: runtime.to_string(),
    };
    reap_with(
        &runner,
        claimed_names,
        expected_image_for,
        name_filter,
        owner_id,
    )
    .await
}

/// [`reap_pathological_containers`] over any runner (tests script a fake).
pub async fn reap_with<R, F, G>(
    runner: &R,
    claimed_names: &std::collections::HashSet<String>,
    expected_image_for: F,
    name_filter: G,
    owner_id: Option<&str>,
) -> ReapReport
where
    R: super::container_ownership::ContainerRunner,
    F: Fn(&str) -> Option<String>,
    G: Fn(&str) -> bool,
{
    use super::container_ownership::first_time;
    let runtime = runner.runtime_name().to_string();
    let mut report = ReapReport::default();

    let ps_output = match runner
        .run(
            &["ps", "-a", "--format", "json"],
            std::time::Duration::from_secs(30),
        )
        .await
    {
        Ok(o) => o,
        Err(e) => {
            tracing::warn!(
                runtime = %runtime,
                error = %e,
                "[container_runtime] V52-D.2 reaper: `ps` could not run"
            );
            report.errors = 1;
            return report;
        }
    };
    if !ps_output.success {
        tracing::warn!(
            runtime = %runtime,
            stderr = %ps_output.stderr.chars().take(300).collect::<String>(),
            "[container_runtime] V52-D.2 reaper: `ps` exited non-zero"
        );
        report.errors = 1;
        return report;
    }

    // Podman's `--format json` returns `null` (not `[]`) when no
    // containers exist on a fresh machine. Treat that as "no rows".
    let stdout = ps_output.stdout.trim();
    if stdout == "null" || stdout.is_empty() {
        return report;
    }
    let snapshots = match parse_podman_ps_json(stdout) {
        Ok(s) => s,
        Err(e) => {
            tracing::warn!(
                runtime = %runtime,
                error = %e,
                "[container_runtime] V52-D.2 reaper: parse `ps` json failed"
            );
            report.errors = 1;
            return report;
        }
    };

    for snap in &snapshots {
        if !name_filter(&snap.name) {
            continue;
        }
        let verdict = match reap_decision(snap, claimed_names, &expected_image_for, owner_id) {
            ReapDecision::Keep => continue,
            ReapDecision::LeaveUnlabelled(v) => {
                if first_time(&format!("reaper-unlabelled:{}", snap.name)) {
                    tracing::info!(
                        container = %snap.name,
                        verdict = ?v,
                        "[container_runtime] reaper: NOT removing — the container carries no \
                         launcher ownership label (created before v0.2.100, or not by this \
                         launcher). Remove it yourself if it is a leftover."
                    );
                }
                report.unlabelled.push(snap.name.clone());
                continue;
            }
            ReapDecision::LeaveOtherInstall(v, id) => {
                if first_time(&format!("reaper-other:{}", snap.name)) {
                    tracing::info!(
                        container = %snap.name,
                        verdict = ?v,
                        other_install = %id,
                        "[container_runtime] reaper: NOT removing — another VCO install's \
                         launcher created this container"
                    );
                }
                report.other_install.push(snap.name.clone());
                continue;
            }
            ReapDecision::Remove(v) => v,
        };
        tracing::info!(
            container = %snap.name,
            image = %snap.image,
            verdict = ?verdict,
            "[container_runtime] V52-D.2 reaper: removing a pathological container this \
             launcher created"
        );
        match runner
            .run(
                &["rm", "-f", &snap.name],
                std::time::Duration::from_secs(60),
            )
            .await
        {
            Ok(o) if o.success => report.reaped += 1,
            Ok(o) => {
                report.errors += 1;
                tracing::warn!(
                    runtime = %runtime,
                    container = %snap.name,
                    stderr = %o.stderr.chars().take(200).collect::<String>(),
                    "[container_runtime] V52-D.2 reaper: `rm -f` exited non-zero"
                );
            }
            Err(e) => {
                report.errors += 1;
                tracing::warn!(
                    runtime = %runtime,
                    container = %snap.name,
                    error = %e,
                    "[container_runtime] V52-D.2 reaper: `rm` could not run"
                );
            }
        }
    }

    if report.reaped > 0 || report.errors > 0 {
        tracing::info!(
            reaped = report.reaped,
            errors = report.errors,
            "[container_runtime] V52-D.2 reaper: pass complete"
        );
    }
    report
}

/// The module-container reaper pass both surfaces run before their resume
/// sweep (the launcher's `module_service` and the hub's `module_supervisor`
/// — v0.2.100 WP-06: one home for the inputs they used to build twice).
/// `claimed` = `(project_id, module_id, container_name)` rows;
/// `expected` = container_name → expected image:tag. Examines only names
/// equal to a claimed module id or `<module id>-…`, and removes only what
/// [`reap_decision`] allows for THIS install's owner id.
pub async fn reap_module_containers(
    runtime: &str,
    claimed: &[(Option<String>, String, String)],
    expected: std::collections::HashMap<String, String>,
) -> ReapReport {
    use std::collections::HashSet;
    let claimed_names: HashSet<String> = claimed.iter().map(|(_p, _m, c)| c.clone()).collect();
    let prefixes: HashSet<String> = claimed.iter().map(|(_p, m, _c)| m.clone()).collect();
    let name_filter = move |name: &str| -> bool { module_name_matches(&prefixes, name) };
    let owner = super::container_ownership::launcher_owner_id();
    if owner.is_none() && super::container_ownership::first_time("reaper-no-owner") {
        tracing::warn!(
            "[container_runtime] reaper: this install's root could not be resolved, so no \
             container can be proven ours — nothing is removed"
        );
    }
    reap_pathological_containers(
        runtime,
        &claimed_names,
        move |n: &str| expected.get(n).cloned(),
        name_filter,
        owner.as_deref(),
    )
    .await
}

/// v0.2.100 (WP-06, L2-F17): keep the `module_container_unlabelled` record
/// true after a reaper pass — written (one row, the names) while a pass
/// leaves unlabelled module containers alone, resolved by the first pass
/// that finds none. Paired-resolution: this is the site the registry row
/// names. Both reaper surfaces call it; best-effort (a ledger failure is
/// logged, never blocks the resume sweep).
pub fn record_unlabelled_modules(unlabelled: &[String]) {
    let Ok(root) = super::install_root::resolve_current_exe_without_db() else {
        return;
    };
    let root = root.path;
    let result = if unlabelled.is_empty() {
        super::deferral_bridge::resolve_deferral_conditions(
            &root,
            &root,
            &["module_container_unlabelled"],
        )
    } else {
        let detected = format!(
            "Module container(s) {} match a module the launcher manages and look like leftovers \
             (orphaned, stale image, or a broken command), but carry no launcher ownership label \
             ({}) — they were created before v0.2.100, by another launcher, or by a launcher \
             whose install root did not resolve from its executable (a bootstrap or test binary \
             creates module containers without the label and logs why).",
            unlabelled.join(", "),
            super::container_ownership::LAUNCHER_LABEL
        );
        let command = format!(
            "Nothing is required. The launcher never removes a container it cannot prove it \
             created. If these are your leftovers, remove them yourself (`podman rm -f {}` or \
             the docker equivalent); the module's next start creates a labelled one.",
            unlabelled.join(" ")
        );
        super::deferral_bridge::emit_deferral_entry(
            &root,
            &root,
            &super::deferral_bridge::DeferralEntryFields {
                condition_id: "module_container_unlabelled",
                title: "Unlabelled module container(s) left alone by the reaper",
                detected: &detected,
                why_deferred: "Removal requires proof of ownership (the launcher label set at \
                               creation); a database claim alone is not proof.",
                command_to_apply: &command,
                severity: "info",
            },
        )
    };
    if let Err(e) = result {
        tracing::warn!(
            "[container_runtime] module_container_unlabelled record not updated: {}",
            e
        );
    }
}

/// [`record_unlabelled_modules`] from async code: the record spawns a
/// bounded Python payload (up to `deferral_bridge::DEFERRAL_PAYLOAD_TIMEOUT`),
/// so it runs on the blocking pool and never pins a runtime worker of the
/// reaper's caller (the hub's resume sweep, the launcher's module service).
pub async fn record_unlabelled_modules_off_runtime(unlabelled: Vec<String>) {
    if let Err(e) =
        tokio::task::spawn_blocking(move || record_unlabelled_modules(&unlabelled)).await
    {
        tracing::warn!(
            "[container_runtime] module_container_unlabelled record task failed: {}",
            e
        );
    }
}

/// Is `name` a module container name for one of `module_ids`
/// (`<id>` or `<id>-<suffix>`)?
pub fn module_name_matches(module_ids: &std::collections::HashSet<String>, name: &str) -> bool {
    module_ids.iter().any(|p| {
        name == p.as_str()
            || name
                .strip_prefix(p.as_str())
                .is_some_and(|r| r.starts_with('-'))
    })
}

// ─── Per-pull auth (v0.2.47 cross-runtime) ─────────────────────────────

/// RAII guard around the per-pull / per-run authentication context.
///
/// Two storage shapes, runtime-dependent (see [`PerPullAuth::apply_to`]):
///
/// * **Podman**: a single `NamedTempFile` containing the
///   `{"auths": {...}}` blob; the runtime is invoked with
///   `<runtime> --authfile <path> pull <image>` /
///   `<runtime> --authfile <path> run <image>`.
/// * **Docker**: a `TempDir` whose `config.json` member contains the
///   same auth blob; the runtime is invoked with
///   `DOCKER_CONFIG=<dir> <runtime> pull <image>` /
///   `DOCKER_CONFIG=<dir> <runtime> run <image>`. Docker's CLI does NOT
///   accept `--authfile` on `pull` or `run` (only `docker login` reads
///   `~/.docker/config.json`); we redirect the lookup via the env var
///   so we never touch the user's global `~/.docker/config.json`.
///
/// The file/dir is wiped from disk when this struct is dropped (the
/// `tempfile` crate handles unlink-on-drop), so the per-pull credential
/// material never outlives the in-flight pull/run.
pub struct PerPullAuth {
    inner: PerPullAuthInner,
}

enum PerPullAuthInner {
    /// Podman: single auth.json temp file.
    Podman(tempfile::NamedTempFile),
    /// Docker: temp directory containing `config.json`.
    Docker(tempfile::TempDir),
}

impl PerPullAuth {
    /// Apply this auth context to a `tokio::process::Command` about to
    /// run `<runtime> pull` / `<runtime> run`. Mutates `cmd` in place:
    ///
    /// * Podman runtime → adds `--authfile <path>` as a leading global
    ///   flag (before the subcommand).
    /// * Docker runtime → sets `DOCKER_CONFIG=<tempdir>` on the
    ///   command's environment. The caller's later `cmd.env_clear()`
    ///   would wipe this — callers must apply auth AFTER any
    ///   `env_clear` / selective env pass-through. The launcher's
    ///   `module_service.rs` does this; the hub's `module_supervisor.rs`
    ///   does this.
    /// * Any other runtime name → falls back to the podman shape
    ///   (`--authfile <path>` works on every OCI client we've tested
    ///   except docker; conservative for forward compat).
    ///
    /// `cmd` is `tokio::process::Command`; the same pattern can be
    /// adapted for `std::process::Command` by callers — both honor the
    /// same `.arg(...)` / `.env(...)` surface.
    // v0.2.49: switched podman branch from argv flag injection to env var.
    // The v0.2.47 shape (`cmd.arg("--authfile").arg(file.path())`) put the
    // flag BEFORE the subcommand at every callsite (apply_to runs before
    // `.args(["pull", &image_ref])`), producing
    //   podman --authfile X pull image
    // which podman 4.x rejects with "Error: unknown flag: --authfile".
    // The flag is subcommand-scoped (`podman pull --authfile X image`),
    // but every callsite added args in the wrong order. Three releases
    // (v0.2.47-v0.2.48) shipped with launcher GUI installs silently
    // failing exit 125 on every cache-miss pull.
    //
    // REGISTRY_AUTH_FILE is the env-var sibling of --authfile per podman
    // release notes since 1.3. It's position-independent on the CLI, so
    // no callsite reordering is needed. Docker branch already uses
    // DOCKER_CONFIG env var; podman branch is now symmetric.
    //
    // Caller obligation: apply_to MUST run AFTER any cmd.env_clear()
    // (env vars are last-write-wins). All current callsites verified
    // safe: install path's pull doesn't env_clear; start path's pre-pull
    // is a separate Command from the start's `podman run` (which does
    // env_clear). See test `per_pull_auth_podman_env_var_accepted_by_live_podman`
    // for the live-podman regression guard.
    pub fn apply_to(&self, cmd: &mut tokio::process::Command, runtime: &str) {
        match (&self.inner, runtime) {
            (PerPullAuthInner::Podman(file), _) => {
                cmd.env("REGISTRY_AUTH_FILE", file.path());
            }
            (PerPullAuthInner::Docker(dir), "docker") => {
                cmd.env("DOCKER_CONFIG", dir.path());
            }
            (PerPullAuthInner::Docker(dir), _) => {
                // Hybrid case: caller built a Docker-shape guard but is
                // invoking a non-docker runtime. DOCKER_CONFIG works on
                // both runtimes (podman reads it as a fallback), and the
                // file layout is identical.
                cmd.env("DOCKER_CONFIG", dir.path());
            }
        }
    }

    /// Borrowed reference to the on-disk auth file path. Only valid for
    /// podman-shape guards; returns `None` for docker-shape guards
    /// (which carry a directory, not a single file).
    ///
    /// Kept for the launcher's existing `probe_image_tag_exists_with_authfile`
    /// helper which takes `Option<&Path>`. New callers should prefer
    /// `apply_to(cmd, runtime)` so the same code works on docker.
    pub fn path(&self) -> Option<&Path> {
        match &self.inner {
            PerPullAuthInner::Podman(file) => Some(file.path()),
            PerPullAuthInner::Docker(_) => None,
        }
    }

    /// Borrowed reference to the on-disk directory that backs the
    /// docker-shape `config.json`. Only valid for docker-shape guards;
    /// returns `None` for podman-shape guards. Used by callers that need
    /// to invoke `DOCKER_CONFIG=<dir>` on a probe command without going
    /// through `apply_to` (e.g. when the probe helper takes paths, not
    /// command handles, for closure-capture reasons).
    pub fn docker_config_dir(&self) -> Option<&Path> {
        match &self.inner {
            PerPullAuthInner::Docker(dir) => Some(dir.path()),
            PerPullAuthInner::Podman(_) => None,
        }
    }
}

/// Build a per-pull authfile / config dir scoped to ONE target registry.
/// The on-disk shape is podman's `auth.json` / docker's `config.json`
/// (same JSON document; the two CLIs accept either).
///
/// `runtime` selects the storage shape:
/// * `"docker"` → `TempDir` containing `config.json` so the caller can
///   set `DOCKER_CONFIG=<dir>` (docker `pull` / `run` do NOT accept
///   `--authfile`).
/// * Anything else (`"podman"`, future runtimes) → `NamedTempFile`
///   with the auth blob; callers pass `--authfile <path>` to the
///   subcommand. Backwards-compatible with the v0.2.46 shape.
///
/// On error returns a clear message containing the failed step ("create
/// temp file" / "write auth.json" / "flush"); callers propagate.
pub fn build_per_pull_authfile(
    registry: &str,
    username: &str,
    token: &str,
    runtime: &str,
) -> Result<PerPullAuth, String> {
    use base64::{engine::general_purpose::STANDARD as B64, Engine as _};

    let auth_b64 = B64.encode(format!("{}:{}", username, token));
    let json = serde_json::json!({
        "auths": {
            registry: { "auth": auth_b64 }
        }
    });
    let payload = json.to_string();

    if runtime == "docker" {
        let dir = tempfile::tempdir()
            .map_err(|e| format!("build_per_pull_authfile: create temp dir: {}", e))?;
        let path = dir.path().join("config.json");
        // Write the config.json into the tempdir. `DOCKER_CONFIG=<dir>`
        // makes docker look here instead of `~/.docker/config.json`.
        let mut f = std::fs::File::create(&path)
            .map_err(|e| format!("build_per_pull_authfile: create config.json: {}", e))?;
        f.write_all(payload.as_bytes())
            .map_err(|e| format!("build_per_pull_authfile: write config.json: {}", e))?;
        f.flush()
            .map_err(|e| format!("build_per_pull_authfile: flush config.json: {}", e))?;
        return Ok(PerPullAuth {
            inner: PerPullAuthInner::Docker(dir),
        });
    }

    let mut f = tempfile::NamedTempFile::new()
        .map_err(|e| format!("build_per_pull_authfile: create temp file: {}", e))?;
    f.write_all(payload.as_bytes())
        .map_err(|e| format!("build_per_pull_authfile: write auth.json: {}", e))?;
    f.flush()
        .map_err(|e| format!("build_per_pull_authfile: flush: {}", e))?;
    Ok(PerPullAuth {
        inner: PerPullAuthInner::Podman(f),
    })
}

/// Best-effort `mkdir -p` for each volume's host path so podman doesn't
/// fail bind-mount setup on nonexistent directories. Shared between the
/// launcher's `start_container_for_module` and the hub's twin.
pub async fn ensure_volume_host_dirs(
    manifest: &ModuleManifest,
    ctx: &PlaceholderCtx,
    rl_port: u16,
    project_slug: &str,
) {
    let placeholders = rl_placeholders(rl_port, project_slug);
    for vol in &manifest.runtime.volumes {
        let host_resolved = resolve_value(&vol.host, ctx, &placeholders);
        let path = PathBuf::from(&host_resolved);
        if let Err(e) = tokio::fs::create_dir_all(&path).await {
            tracing::warn!(
                path = %path.display(),
                error = %e,
                "[container_runtime] mkdir -p failed (will let the runtime surface \
                 the error)"
            );
        }
    }
}

// ─── Pull-token gateway HTTP core (v0.2.49) ────────────────────────────
//
// Why these live in core (v0.2.49 Phase 3 hub-supervisor auth port):
// pre-v0.2.49 `installer_engine::request_pull_token` was launcher-private
// — `vct-hub`'s `module_supervisor::start_container_for_module` couldn't
// reach it. The supervisor therefore had no way to pre-pull the variant-
// correct image with proper credentials before `podman run`, falling
// through to anonymous-pull-401 on private GHCR packages. See
// `knowledge/concepts/supervisor-image-resolution-variant-gap-2026-06-04.md`.
//
// The HTTP body of `request_pull_token` is portable (license_key +
// machine_id_hash POST to the gateway URL); the only launcher-coupled
// parts were the keychain read and `machine_id_hash` — both now in
// `vct-launcher-core::licensing`. The whole flow can move to core.

/// Hard-coded fallback for the pull-token gateway URL. Used when the
/// resolved endpoint (L0 override → L1 manifest → env override) is
/// empty or matches a known placeholder pattern. Mirrors the launcher's
/// `installer_engine::RL_ARTIFACT_URL_DEFAULT_ENDPOINT`.
///
/// v0.2.106: the function it names (`rl-artifact-url`, the paid RL
/// reranker's gateway) is retired and no longer ships from
/// `launcher/supabase/functions/`. The RL reranker is a `container_build`
/// module now and never pulls; this fallback is reached only by a
/// `container_pull` manifest — an old paid RL install not yet updated to
/// the bundled module (its pull then fails with the gateway's 404, and the
/// start path continues from the cached image) or a future paid module
/// that ships no endpoint of its own.
pub const RL_ARTIFACT_URL_DEFAULT_ENDPOINT: &str =
    "https://ovpdtijpdchzlxbojhsg.supabase.co/functions/v1/rl-artifact-url";

/// Historical exact-match placeholder string still found in some
/// pre-publish manifests. Preserved for backwards-compat with
/// v0.2.42-and-earlier publish artifacts. `pub` so the launcher's
/// existing test suite (which compared the launcher-private copy
/// against the well-known placeholder value pre-v0.2.49) can keep its
/// assertions targeting this single source of truth.
pub const PULL_TOKEN_ENDPOINT_PLACEHOLDER: &str = "https://example/pull-token";

/// Pull-token gateway response (deserialised from the edge function's
/// JSON body). Mirrors `installer_engine::PullTokenResponse` — moved
/// to core because the request helper now lives here. Field set kept
/// IDENTICAL so the launcher's existing wrapper deserialises into the
/// same struct.
#[derive(Debug, serde::Deserialize)]
pub struct PullTokenResponse {
    pub pull_token: String,
    /// The GitHub username the pull_token authenticates as. Passed to
    /// `podman/docker login -u`. Optional so a v0.2.36 launcher remains
    /// compatible with the pre-v0.2.36 server response shape.
    #[serde(default)]
    pub username: Option<String>,
    #[serde(default)]
    pub expires_in_s: u64,
    /// Server-returned image tag (v0.2.46 V46-E C1). When `Some` and
    /// non-empty, the caller compares against the client-resolved tag
    /// and may adjust on patch-level drift.
    #[serde(default)]
    pub tag: Option<String>,
}

/// Returns true if `raw` matches a known placeholder URL pattern. Pure
/// function — used by `resolve_pull_token_endpoint` to substitute the
/// hardcoded default. See the launcher's v0.2.45 V45-D + v0.2.42 W8 +
/// v0.2.42 P3-P1-1 history for the families recognised here:
///
///   1. Exact `PULL_TOKEN_ENDPOINT_PLACEHOLDER` (back-compat).
///   2. Bare `example` host (no TLD).
///   3. RFC-2606 `example.{com,net,org,invalid,test}` exact-host.
///   4. Bare `placeholder`, `placeholder.<anything>`, `<anything>.placeholder`.
///
/// `pub` so the launcher's existing test suite (which exercised every
/// branch of the placeholder family against the pre-v0.2.49 launcher-
/// private copy) can re-export and continue asserting the same
/// invariants from this single source of truth.
pub fn is_pull_token_placeholder(raw: &str) -> bool {
    if raw == PULL_TOKEN_ENDPOINT_PLACEHOLDER {
        return true;
    }
    let host_start = if let Some(rest) = raw.strip_prefix("https://") {
        rest
    } else if let Some(rest) = raw.strip_prefix("http://") {
        rest
    } else {
        return false;
    };
    let host = host_start.split('/').next().unwrap_or("");
    let host_no_port = host.split(':').next().unwrap_or("");

    if matches!(
        host_no_port,
        "example"
            | "example.com"
            | "example.net"
            | "example.org"
            | "example.invalid"
            | "example.test"
    ) {
        return true;
    }

    let lower = host_no_port.to_lowercase();
    if lower == "placeholder"
        || lower.starts_with("placeholder.")
        || lower.ends_with(".placeholder")
    {
        return true;
    }

    false
}

/// Resolve the effective pull-token endpoint URL. Empty / placeholder
/// inputs are replaced with `RL_ARTIFACT_URL_DEFAULT_ENDPOINT` and an
/// operator-visible warning is logged. Any other non-empty string is
/// returned as-is.
pub fn resolve_pull_token_endpoint(raw: &str) -> &str {
    if raw.is_empty() || is_pull_token_placeholder(raw) {
        tracing::warn!(
            value = ?raw,
            "[container_runtime] pull_token_endpoint is unset or a placeholder; \
             substituting default RL_ARTIFACT_URL_DEFAULT_ENDPOINT. Fix the \
             module manifest to remove this warning."
        );
        RL_ARTIFACT_URL_DEFAULT_ENDPOINT
    } else {
        raw
    }
}

/// Map a non-2xx pull-token gateway response into a user-readable
/// string. Same body shape the launcher's
/// `installer_engine::format_pull_token_error` handles — moved to core
/// so the hub-side caller doesn't need to re-derive the mapping.
pub fn format_pull_token_error(status: u16, body: &serde_json::Value) -> String {
    let code = body
        .get("error")
        .and_then(|v| v.as_str())
        .unwrap_or("unknown_error");
    let detail = body.get("detail").and_then(|v| v.as_str()).unwrap_or("");

    match (status, code) {
        (400, _) => format!(
            "pull-token gateway rejected the request shape ({}). \
             This is a launcher bug — please report it. detail={}",
            code, detail
        ),
        (401, "license_invalid") => "your license key is invalid or has been revoked. \
             Open Settings → License → Refresh; if the problem persists, \
             contact support."
            .to_string(),
        (401, "license_expired") => "your license has expired. Renew on the dashboard, then \
             open Settings → License → Refresh."
            .to_string(),
        (401, "tier_insufficient") => {
            let required = body
                .get("required_tier")
                .and_then(|v| v.as_str())
                .unwrap_or("pro");
            let got = body.get("got").and_then(|v| v.as_str()).unwrap_or("free");
            format!(
                "this module requires the {} tier; your license validates as {}. \
                 Upgrade on the dashboard, then open Settings → License → Refresh.",
                required, got
            )
        }
        (401, _) => format!(
            "license check failed at the pull-token gateway: {} ({})",
            code, detail
        ),
        (500, _) => format!(
            "pull-token gateway is temporarily unavailable ({}). \
             Try again in a few minutes; if it persists, check Services tab.",
            detail
        ),
        (s, c) => format!("pull-token gateway returned HTTP {}: {} ({})", s, c, detail),
    }
}

/// HTTP-only pull-token request. `license_key` and `machine_hash` are
/// passed in by the caller (each crate reads them via
/// `vct_launcher_core::licensing::read_license_key_from_keychain()` +
/// `vct_launcher_core::licensing::machine_id_hash()` respectively — the
/// helper does NOT pull from the keychain itself so it stays free of
/// any test-only / Tauri-only coupling).
///
/// Endpoint resolution precedence (highest-first):
///   1. `VCT_RL_PULL_TOKEN_ENDPOINT` env var (operator escape hatch;
///      non-empty after trim).
///   2. `l0_pull_token_endpoint` (when supplied — the L0 catalog override).
///   3. `container.pull_token_endpoint` (the manifest's value).
///   4. `RL_ARTIFACT_URL_DEFAULT_ENDPOINT` (substituted in for empty /
///      placeholder values via `resolve_pull_token_endpoint`).
///
/// 15s timeout — same as launcher's pre-v0.2.49 path.
///
/// v0.2.49 Phase 3: the launcher's
/// `installer_engine::request_pull_token` is now a 5-line wrapper that
/// reads the keychain + computes the machine hash, then calls this
/// helper. The hub-side supervisor calls it via the same wrapper
/// pattern. Both wrappers see byte-identical request bodies for the
/// same `(license_key, machine_hash, endpoint)` triple.
pub async fn request_pull_token_http(
    container: &crate::manifest::ContainerInstallBlock,
    l0_pull_token_endpoint: Option<&str>,
    license_key: &str,
    machine_hash: &str,
) -> Result<PullTokenResponse, String> {
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(15))
        .build()
        .map_err(|e| format!("build http client: {}", e))?;

    let method = container
        .pull_token_method
        .parse::<reqwest::Method>()
        .unwrap_or(reqwest::Method::POST);

    let endpoint_string: String;
    let endpoint: &str = match std::env::var("VCT_RL_PULL_TOKEN_ENDPOINT")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
    {
        Some(env_url) => {
            tracing::info!(
                endpoint = %env_url,
                "[container_runtime] VCT_RL_PULL_TOKEN_ENDPOINT set; using env \
                 override for the pull-token endpoint"
            );
            endpoint_string = env_url;
            &endpoint_string
        }
        None => {
            let raw_endpoint = l0_pull_token_endpoint.unwrap_or(&container.pull_token_endpoint);
            resolve_pull_token_endpoint(raw_endpoint)
        }
    };

    let resp = client
        .request(method, endpoint)
        .json(&serde_json::json!({
            "license_key": license_key,
            "machine_id_hash": machine_hash,
        }))
        .send()
        .await
        .map_err(|e| format!("POST {}: {}", endpoint, e))?;

    let status = resp.status();
    if status.is_success() {
        let parsed: PullTokenResponse = resp
            .json()
            .await
            .map_err(|e| format!("parse pull-token response: {}", e))?;
        return Ok(parsed);
    }

    let body: serde_json::Value = resp.json().await.unwrap_or_else(|_| serde_json::json!({}));
    Err(format_pull_token_error(status.as_u16(), &body))
}

/// Convenience wrapper around [`request_pull_token_http`] that reads
/// the license key + machine_id_hash via the shared
/// `vct_launcher_core::licensing` helpers. Both launcher and hub call
/// this directly (the v0.2.47 launcher inlined the same three lines —
/// promoting them here is a strict de-duplication).
pub async fn request_pull_token(
    container: &crate::manifest::ContainerInstallBlock,
    l0_pull_token_endpoint: Option<&str>,
) -> Result<PullTokenResponse, String> {
    let license_key = crate::licensing::read_license_key_from_keychain()
        .map_err(|e| format!("keychain read failed: {}", e))?
        .ok_or_else(|| {
            "no license activated — open Settings → License → Activate to enter your key"
                .to_string()
        })?;
    let machine_hash = crate::licensing::machine_id_hash();
    request_pull_token_http(
        container,
        l0_pull_token_endpoint,
        &license_key,
        &machine_hash,
    )
    .await
}

// ─── Bounded authed pull — the SHARED pull chokepoint (v0.2.67) ────────

/// Default upper bound on a single `<runtime> pull` of a module image.
/// Without a bound, a stalled registry (network black hole, half-open
/// TCP connection, a registry that accepts the connection but never
/// streams layers) leaves the pull future pending forever — the
/// install-path caller wedges the row at status='installing' and the
/// start-path caller hangs the start RPC. The bound converts an
/// indefinite stall into a timed-out `Err`.
///
/// 30 minutes is generous: large GPU-variant images can be multiple GB
/// on a slow link. The bound catches a genuine stall, not a
/// slow-but-progressing download. Override via `VCT_MODULE_PULL_TIMEOUT_SECS`.
const MODULE_PULL_TIMEOUT_SECS_DEFAULT: u64 = 1800;

/// Resolve the module-pull timeout, honouring the
/// `VCT_MODULE_PULL_TIMEOUT_SECS` override when set to a positive
/// integer. A malformed or zero value falls back to the default rather
/// than disabling the bound (conservative default: never leave the pull
/// unbounded because an env var was fat-fingered).
///
/// v0.2.67: promoted to core (was a private helper in
/// `installer_engine.rs`, added v0.2.66). The install path's copy now
/// delegates here so the install-path pull and start-path pull share ONE
/// timeout definition — "mirror don't fork".
pub fn module_pull_timeout() -> std::time::Duration {
    let secs = std::env::var("VCT_MODULE_PULL_TIMEOUT_SECS")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .filter(|&v| v > 0)
        .unwrap_or(MODULE_PULL_TIMEOUT_SECS_DEFAULT);
    std::time::Duration::from_secs(secs)
}

/// Outcome of a bounded `<runtime> pull` that ran to completion (the
/// child exited; it did NOT time out or fail to spawn — those are the
/// `Err` arm of [`bounded_authed_pull`]).
///
/// Carries the captured stderr so the install path can build its
/// token-aware `format_pull_failure` message, and the start path can
/// build its simpler error. The chokepoint deliberately does NOT format
/// the error itself — error wording is a per-caller concern (install
/// surfaces license-check context; start is a soft-fail log line).
#[derive(Debug)]
pub struct PullOutcome {
    /// `true` iff the child exited 0.
    pub success: bool,
    /// Process exit code (`None` if terminated by signal).
    pub exit_code: Option<i32>,
    /// Captured stderr (active-drained — see why below). Bounded by the
    /// child's own output; callers truncate for display.
    pub stderr: Vec<u8>,
}

/// THE shared pull chokepoint. Both the install path
/// (`installer_engine::container_pull`) and the start path
/// ([`pre_pull_with_auth_for_start`]) route their `<runtime> pull`
/// through here so the bounding + windowless + auth-application behaviour
/// is authored ONCE.
///
/// Guarantees (the "mirror don't fork" contract that motivated the
/// extraction — pre-v0.2.67 the start path had a bare `.status()` with
/// no timeout and no `kill_on_drop`, orphaning the pull child on a stall):
///
///   * **Bounded**: wrapped in `tokio::time::timeout(module_pull_timeout(), …)`.
///     On `Elapsed` returns a descriptive `Err` naming the timeout + the
///     `VCT_MODULE_PULL_TIMEOUT_SECS` escape hatch.
///   * **No orphan on timeout**: `kill_on_drop(true)` is LOAD-BEARING for
///     the timeout — tokio's `Command` defaults `kill_on_drop = false`, so
///     dropping the future on `Elapsed` would leave the `pull` child
///     running, downloading layers nobody awaits. Setting it makes the
///     dropped future SIGKILL the child.
///   * **Windowless**: `.silent()` sets `CREATE_NO_WINDOW` on Windows so a
///     GUI-subsystem parent (the launcher) doesn't flash a conhost window
///     for the pull child. (This is why the Windows-flash track does NOT
///     touch the pull sites — they are owned here.)
///   * **Active drain**: both stdio pipes are read to their end while the
///     child runs, so a multi-GB image's tens-of-KB of layer-progress
///     text can't fill the 64KB OS pipe buffer and deadlock the child on
///     write while the parent blocks on wait.
///   * **Auth, unchanged**: when `auth` is `Some`, the guard's
///     `apply_to(cmd, runtime)` injects `REGISTRY_AUTH_FILE` (podman) /
///     `DOCKER_CONFIG` (docker). When `None`, the pull is anonymous — the
///     INTENTIONAL fallback for public/free-tier images. This function
///     does NOT decide whether to use auth; it applies what the caller
///     resolved. Auth/anonymous-fallback SEMANTICS are unchanged.
///
/// stdout is read and not kept (docker prints its layer lines there; they
/// are progress, not error text); stderr is kept whole and returned in
/// [`PullOutcome::stderr`] so callers can extract the actionable last line
/// (e.g. "Error: unauthorized").
///
/// Returns `Err` ONLY for spawn failure or timeout (both with a
/// descriptive message). A non-zero exit is `Ok(PullOutcome { success:
/// false, … })` — the caller inspects `.success` and builds its own
/// error from `.stderr`.
///
/// Callers that can show progress use [`bounded_authed_pull_reporting`];
/// this is the same pull with nobody listening.
pub async fn bounded_authed_pull(
    runtime: &str,
    image_ref: &str,
    auth: Option<&PerPullAuth>,
) -> Result<PullOutcome, String> {
    bounded_authed_pull_reporting(runtime, image_ref, auth, &|_| {}).await
}

/// [`bounded_authed_pull`] that also tells `on_progress` where the pull is:
/// a [`PullProgress`](super::image_pull_progress::PullProgress) each time a
/// layer line of the engine's output changes the picture (layers done of
/// layers listed for docker, layers started / done for podman, the latest
/// layer line). Both pipes are read — docker prints its layer lines on
/// stdout, podman on stderr. Bounding, kill-on-timeout, auth and the
/// returned outcome are exactly those of [`bounded_authed_pull`].
pub async fn bounded_authed_pull_reporting(
    runtime: &str,
    image_ref: &str,
    auth: Option<&PerPullAuth>,
    on_progress: &(dyn Fn(&super::image_pull_progress::PullProgress) + Send + Sync),
) -> Result<PullOutcome, String> {
    use crate::line_stream::drain_lines;
    use crate::process::CommandExt as _;
    use std::process::Stdio;

    let mut pull_cmd = tokio::process::Command::new(runtime).silent();
    if let Some(guard) = auth {
        guard.apply_to(&mut pull_cmd, runtime);
    }
    // kill_on_drop is LOAD-BEARING for the timeout below (see fn docs).
    pull_cmd.kill_on_drop(true);

    pull_cmd
        .args(["pull", image_ref])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    let tracker = std::sync::Mutex::new(super::image_pull_progress::PullTracker::new());
    let on_line = |line: &str| {
        let report = match tracker.lock() {
            Ok(mut tracker) => tracker.observe(line),
            Err(_) => None,
        };
        if let Some(report) = report {
            on_progress(&report);
        }
    };
    // The child is spawned and awaited INSIDE the bounded future: on Elapsed
    // the future is dropped, and `kill_on_drop` kills the pull.
    let run = async {
        let mut child = pull_cmd.spawn()?;
        let (stdout, stderr) = (child.stdout.take(), child.stderr.take());
        let (_, stderr) = tokio::join!(
            drain_lines(stdout, &on_line, 0),
            drain_lines(stderr, &on_line, usize::MAX),
        );
        let status = child.wait().await?;
        Ok::<_, std::io::Error>((status, stderr))
    };

    let pull_timeout = module_pull_timeout();
    let (status, stderr) = tokio::time::timeout(pull_timeout, run)
        .await
        .map_err(|_| {
            format!(
                "{} pull of {} timed out after {}s — the registry stalled \
             (slow or unreachable). Retry, or set VCT_MODULE_PULL_TIMEOUT_SECS \
             to allow a longer pull for unusually large images.",
                runtime,
                image_ref,
                pull_timeout.as_secs(),
            )
        })?
        .map_err(|e| format!("spawn {} pull: {}", runtime, e))?;

    Ok(PullOutcome {
        success: status.success(),
        exit_code: status.code(),
        stderr,
    })
}

// ─── Port reconciliation parser (WP-Q item 3 / G6) ─────────────────────

/// WP-Q item 3 (G6): parse the FIRST published host port from a container
/// runtime's `inspect --format '{{json .NetworkSettings.Ports}}'` output.
///
/// The JSON shape is a map of `"<port>/<proto>"` → array of
/// `{"HostIp": "...", "HostPort": "<port>"}` (empty/`null` array when the
/// port is exposed but not published). Both podman and docker emit this shape.
/// The RL container publishes exactly one port, so returning the first parseable
/// `HostPort` is sufficient and avoids coupling to the container's internal port.
///
/// PURE + CONSERVATIVE: returns `None` on any parse failure, an empty/`null`
/// map, or no publishable HostPort — the caller then LEAVES THE ROW ALONE
/// (never guesses a port). A `HostPort` of `"0"` (podman's placeholder for an
/// unpublished mapping) is rejected as not-a-real-bind.
pub fn parse_published_host_port(inspect_json: &str) -> Option<u16> {
    let v: serde_json::Value = serde_json::from_str(inspect_json.trim()).ok()?;
    let map = v.as_object()?;
    // Iterate deterministically (sorted by the port key) so a multi-port
    // container yields a stable choice; the RL container has exactly one.
    let mut keys: Vec<&String> = map.keys().collect();
    keys.sort();
    for key in keys {
        let bindings = match map.get(key) {
            Some(serde_json::Value::Array(a)) => a,
            _ => continue, // null / non-array → not published on this port.
        };
        for binding in bindings {
            let host_port = binding
                .get("HostPort")
                .and_then(|hp| hp.as_str())
                .and_then(|s| s.trim().parse::<u16>().ok());
            if let Some(port) = host_port {
                if port != 0 {
                    return Some(port);
                }
            }
        }
    }
    None
}

/// WP-Q item 3 (G6): read the ACTUALLY-BOUND host port of a running container
/// via `<runtime> inspect --format '{{json .NetworkSettings.Ports}}'`.
///
/// Returns:
///   * `Ok(Some(port))` — the container is inspectable and publishes a port.
///   * `Ok(None)` — inspect succeeded but no publishable host port was found
///     (container has no port bindings, or the map is empty) — a clean
///     "nothing to reconcile", NOT an error.
///   * `Err(_)` — the runtime could not be detected, the inspect command
///     failed to spawn, or returned non-zero (container absent / stopped).
///     The caller treats `Err` as "introspection error → leave the row alone".
///
/// Never restarts or mutates the container — inspection only (option b: record
/// reality). Bounded so a hung runtime can't stall the caller.
pub async fn read_bound_host_port(container_name: &str) -> Result<Option<u16>, String> {
    use crate::process::CommandExt as _;
    use std::process::Stdio;
    use std::time::Duration;
    use tokio::process::Command;

    let runtime = detect_container_runtime(None).await?;
    let output = tokio::time::timeout(
        Duration::from_secs(15),
        Command::new(&runtime)
            .silent()
            .args([
                "inspect",
                "--format",
                "{{json .NetworkSettings.Ports}}",
                container_name,
            ])
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .output(),
    )
    .await
    .map_err(|_| format!("{} inspect timed out for {}", runtime, container_name))?
    .map_err(|e| format!("spawn {} inspect: {}", runtime, e))?;

    if !output.status.success() {
        return Err(format!(
            "{} inspect returned non-zero for {} (container absent or stopped)",
            runtime, container_name
        ));
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    Ok(parse_published_host_port(&stdout))
}

// ─── Pre-pull-with-auth (v0.2.49) ──────────────────────────────────────

/// Pre-pull the variant-correct image with proper auth context BEFORE
/// the supervisor's `podman run`. Used by both the launcher-side
/// `start_container_for_module` and the hub-side
/// `module_supervisor::start_container_for_module` so a cache-evicted
/// host doesn't fall through to `podman run`'s anonymous-pull-401 path.
///
/// Soft-fails on every error — the caller logs and proceeds to
/// `podman run`. If the image is already in the local cache, `run`
/// succeeds without the pre-pull. If the image is missing AND pre-pull
/// failed, `run` will surface the anonymous-pull failure itself; we
/// don't double-report.
///
/// Algorithm:
///   1. Fast-path: `<runtime> image exists <image_ref>` → if Ok, return.
///   2. Request a pull token via the shared
///      `request_pull_token(container, None)` (uses
///      `vct_launcher_core::licensing` for the keychain read +
///      machine_id_hash so launcher and hub agree byte-for-byte).
///   3. Build a per-pull auth guard (`build_per_pull_authfile`).
///   4. Apply the guard to a `<runtime> pull` command and execute.
///   5. Return Ok on exit-0; Err on non-zero or pull-token failure.
///
/// `runtime` matches the launcher's `detect_container_runtime()` /
/// hub's local copy: `"podman"` or `"docker"`. Other values pass through
/// to `PerPullAuth::apply_to`'s catch-all (podman-shape `--authfile`).
pub async fn pre_pull_with_auth_for_start(
    manifest: &crate::manifest::ModuleManifest,
    runtime: &str,
    image_ref: &str,
) -> Result<(), String> {
    pre_pull_with_auth_for_start_reporting(manifest, runtime, image_ref, &|_| {}).await
}

/// [`pre_pull_with_auth_for_start`] that tells `on_progress` where the pull
/// is (nothing is reported when the image is already in the local store —
/// there is no pull). The launcher's start uses it to show the layers on
/// the module tile; the hub's start paths have no GUI channel and call the
/// plain form.
pub async fn pre_pull_with_auth_for_start_reporting(
    manifest: &crate::manifest::ModuleManifest,
    runtime: &str,
    image_ref: &str,
    on_progress: &(dyn Fn(&super::image_pull_progress::PullProgress) + Send + Sync),
) -> Result<(), String> {
    use crate::process::CommandExt as _;
    use std::process::Stdio;
    use tokio::process::Command;

    let container = manifest
        .install
        .container
        .as_ref()
        .ok_or_else(|| "install.container block missing".to_string())?;

    // Fast-path: image already in local cache → no pull needed.
    // `.silent()` (v0.2.67): this cache-check is part of the pull path —
    // suppress the Windows console flash here too, alongside the pull
    // itself (which the shared chokepoint silences).
    let inspect = Command::new(runtime)
        .silent()
        .args(["image", "exists", image_ref])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .await;
    if let Ok(s) = inspect {
        if s.success() {
            return Ok(());
        }
    }

    // Image not in cache. Request a pull token (mirrors the install
    // path's flow) and use a per-pull authfile.
    let token_result = request_pull_token(container, None).await;
    let registry = container.registry.clone().unwrap_or_else(|| {
        image_ref
            .split_once('/')
            .map(|(host, _)| host.to_string())
            .unwrap_or_else(|| "docker.io".to_string())
    });
    let guard_opt = match token_result {
        Ok(tok) => {
            let user = tok.username.as_deref().unwrap_or("vct-paid-module");
            Some(build_per_pull_authfile(
                &registry,
                user,
                &tok.pull_token,
                runtime,
            )?)
        }
        Err(e) => {
            // No token → anonymous pull. Will 401 on private images.
            // Same soft-fail discipline the launcher had pre-v0.2.49.
            tracing::warn!(
                error = %e,
                "[container_runtime] pre-pull: pull-token gateway returned an \
                 error; anonymous pull attempt (will 401 on private images)."
            );
            None
        }
    };

    // v0.2.67: route through the shared `bounded_authed_pull` chokepoint
    // so the start path gets the SAME bounding (`module_pull_timeout`),
    // `kill_on_drop(true)` (no orphaned pull child on a stall), `.silent()`
    // (no Windows console flash), and `.output()` active-drain that the
    // install path got in v0.2.66. Pre-v0.2.67 this was a bare `.status()`
    // with no timeout and no kill_on_drop — a "mirror don't fork"
    // violation that orphaned the pull on a stalled registry.
    let outcome =
        bounded_authed_pull_reporting(runtime, image_ref, guard_opt.as_ref(), on_progress).await?;
    if !outcome.success {
        // Include the captured stderr tail so the soft-fail log line the
        // caller emits is actionable (e.g. "Error: unauthorized"). The
        // start path treats any non-zero pull as a soft failure and
        // proceeds to `podman run`, which re-surfaces the cause if the
        // image truly isn't in cache; we don't double-report.
        let stderr = String::from_utf8_lossy(&outcome.stderr);
        let tail: String = stderr
            .trim()
            .chars()
            .rev()
            .take(500)
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .collect();
        return Err(format!(
            "{} pull failed (exit {}) for {}{}",
            runtime,
            outcome.exit_code.unwrap_or(-1),
            image_ref,
            if tail.is_empty() {
                String::new()
            } else {
                format!(": {}", tail)
            },
        ));
    }
    Ok(())
}

// ─── Tests ──────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use crate::db::models::ProjectHost;
    use crate::manifest::{
        Compatibility, ContainerInstallBlock, GpuImageVariants, HealthCheck, InstallBlock,
        InstallMethod, LicenseBlock, ModuleCategory, ModuleManifest, PortMapping, Requirements,
        RuntimeBlock, VolumeMount,
    };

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
        let mut env_derived = HashMap::new();
        env_derived.insert("RL_PROJECT_ROOT".into(), "/data".into());

        ModuleManifest {
            manifest_version: 1,
            id: "vct-rl-reranker".into(),
            name: "RL Reranker".into(),
            version: "0.2.8".into(),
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
                r#ref: Some("0.2.8".into()),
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
                args: vec!["-m".into(), "rl_server.rl_server".into()],
                platform_command: HashMap::new(),
                cwd: None,
                env_from_secrets: vec![],
                env_from_settings: vec![],
                env_fixed,
                health_check: Some(HealthCheck {
                    r#type: "http_get".into(),
                    timeout_s: 5,
                    interval_s: 30,
                    url: Some("http://localhost:{RL_SERVER_PORT}/health".into()),
                }),
                auto_restart,
                log_file: None,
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
                volumes: vec![VolumeMount {
                    host: "{VCT_DATA}/vct-rl-reranker/{project_slug}/state".into(),
                    container: "/data/state".into(),
                    mode: Some("rw".into()),
                }],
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

    fn make_manifest_with_variants(tag_from_version: bool) -> ModuleManifest {
        let mut m = make_manifest(tag_from_version, true);
        m.runtime.gpu_image_variants = Some(GpuImageVariants {
            cpu: "{version}-cpu".into(),
            cuda: "{version}-cuda".into(),
            rocm: "{version}-rocm".into(),
        });
        m
    }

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
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.2.8");
    }

    #[test]
    fn resolve_image_ref_uses_install_ref_when_tag_from_version_false() {
        let mut manifest = make_manifest(false, true);
        manifest.install.r#ref = Some("latest".into());
        let got = resolve_image_ref(
            "{install.container.image}:{install.container.tag}",
            &manifest,
            None,
        )
        .expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:latest");
    }

    // ─── v0.2.47: variant-tag resolution ────────────────────────────

    /// Bug-1 regression test: manifest with `gpu_image_variants` AND
    /// `gpu_mode = Cuda` produces a `-cuda`-suffixed tag, not the bare
    /// `manifest.version`.
    #[test]
    fn resolve_image_ref_applies_cuda_variant_when_gpu_mode_passed() {
        let manifest = make_manifest_with_variants(true);
        let got = resolve_image_ref(
            "{install.container.image}:{install.container.tag}",
            &manifest,
            Some(GpuMode::Cuda),
        )
        .expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.2.8-cuda");
    }

    /// Bug-1 regression test: same as above but Cpu mode → `-cpu` suffix.
    #[test]
    fn resolve_image_ref_applies_cpu_variant_when_gpu_mode_passed() {
        let manifest = make_manifest_with_variants(true);
        let got = resolve_image_ref(
            "{install.container.image}:{install.container.tag}",
            &manifest,
            Some(GpuMode::Cpu),
        )
        .expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.2.8-cpu");
    }

    /// Bug-1 regression test: Metal collapses to the `-cpu` variant.
    #[test]
    fn resolve_image_ref_metal_falls_back_to_cpu_variant() {
        let manifest = make_manifest_with_variants(true);
        let got = resolve_image_ref(
            "{install.container.image}:{install.container.tag}",
            &manifest,
            Some(GpuMode::Metal),
        )
        .expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.2.8-cpu");
    }

    /// Bug-1 regression test: ROCm GPU mode → `-rocm` suffix.
    #[test]
    fn resolve_image_ref_applies_rocm_variant_when_gpu_mode_passed() {
        let manifest = make_manifest_with_variants(true);
        let got = resolve_image_ref(
            "{install.container.image}:{install.container.tag}",
            &manifest,
            Some(GpuMode::Rocm),
        )
        .expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.2.8-rocm");
    }

    /// Legacy module without `gpu_image_variants` block returns bare
    /// version tag regardless of gpu_mode. Ensures the v0.2.47 change
    /// is backwards-compatible with the single-tag modules already in
    /// production.
    #[test]
    fn resolve_image_ref_no_variants_block_returns_bare_tag() {
        let manifest = make_manifest(true, true);
        let got = resolve_image_ref(
            "{install.container.image}:{install.container.tag}",
            &manifest,
            Some(GpuMode::Cuda),
        )
        .expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.2.8");
    }

    // ─── v0.2.61: {module_image} token resolution ────────────────────
    //
    // The vct-rl-reranker manifest ships `runtime.image_ref:
    // "{module_image}"` (confirmed with the module owner 2026-06-17).
    // Pre-fix, resolve_image_ref substituted only
    // {install.container.image}+{install.container.tag}, so the literal
    // "{module_image}" hit the unresolved-placeholder guard → install
    // failed at image-ref resolution. Sibling of the v0.2.59
    // {module_id} container-name bug. Tests use the REAL shipped token
    // ("{module_image}") — NOT a factory stand-in (the v0.2.59 lesson:
    // a test that asserts a value the manifest never ships gives false
    // confidence).

    /// `{module_image}` with a GPU-variant manifest → `<image>:<variant-tag>`.
    #[test]
    fn resolve_image_ref_resolves_module_image_token_cuda_variant() {
        let manifest = make_manifest_with_variants(true);
        let got =
            resolve_image_ref("{module_image}", &manifest, Some(GpuMode::Cuda)).expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.2.8-cuda");
    }

    /// `{module_image}` with Cpu mode (the `gpu_optional` no-GPU path) →
    /// `-cpu` variant.
    #[test]
    fn resolve_image_ref_resolves_module_image_token_cpu_variant() {
        let manifest = make_manifest_with_variants(true);
        let got =
            resolve_image_ref("{module_image}", &manifest, Some(GpuMode::Cpu)).expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.2.8-cpu");
    }

    /// `{module_image}` with no gpu_mode (variant resolution skipped) →
    /// bare `<image>:<version>`.
    #[test]
    fn resolve_image_ref_resolves_module_image_token_no_gpu_mode() {
        let manifest = make_manifest(true, true);
        let got = resolve_image_ref("{module_image}", &manifest, None).expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.2.8");
    }

    /// The pre-v0.2.61 failure mode: a bare "{module_image}" template
    /// must no longer trip the unresolved-placeholder guard.
    #[test]
    fn resolve_image_ref_module_image_no_longer_unresolved() {
        let manifest = make_manifest_with_variants(true);
        let got = resolve_image_ref("{module_image}", &manifest, Some(GpuMode::Cuda))
            .expect("must resolve, not error on unresolved placeholder");
        assert!(
            !got.contains('{') && !got.contains('}'),
            "resolved image ref must have no leftover placeholders, got {got:?}",
        );
    }

    /// Manifest WITH variants but caller passes `gpu_mode = None`:
    /// returns bare tag — semantics for legacy call sites that haven't
    /// been wired through yet.
    #[test]
    fn resolve_image_ref_none_gpu_mode_skips_variant_lookup() {
        let manifest = make_manifest_with_variants(true);
        let got = resolve_image_ref(
            "{install.container.image}:{install.container.tag}",
            &manifest,
            None,
        )
        .expect("resolve");
        assert_eq!(got, "ghcr.io/hotak92/vct-rl-reranker:0.2.8");
    }

    #[test]
    fn resolve_variant_tag_substitutes_version_in_template() {
        let manifest = make_manifest_with_variants(true);
        assert_eq!(
            resolve_variant_tag(&manifest, "0.2.8", GpuMode::Cuda),
            "0.2.8-cuda"
        );
        assert_eq!(
            resolve_variant_tag(&manifest, "0.2.8", GpuMode::Rocm),
            "0.2.8-rocm"
        );
        assert_eq!(
            resolve_variant_tag(&manifest, "0.2.8", GpuMode::Cpu),
            "0.2.8-cpu"
        );
        assert_eq!(
            resolve_variant_tag(&manifest, "0.2.8", GpuMode::Metal),
            "0.2.8-cpu"
        );
    }

    #[test]
    fn resolve_variant_tag_no_variants_returns_base_tag() {
        let manifest = make_manifest(true, true);
        assert_eq!(
            resolve_variant_tag(&manifest, "0.2.8", GpuMode::Cuda),
            "0.2.8"
        );
    }

    // ─── RL-13: supervisor image-variant LIVE smoke ─────────────────────
    //
    // The pure unit tests above pin `resolve_image_ref` / `resolve_variant_tag`
    // against synthetic fixtures. RL-13 (RL audit) asked for something a
    // fixture test can NOT provide: a LIVE verification that, on a real host,
    //   (1) the REAL on-disk installed manifest,
    //   (2) piped through the REAL persisted `gpu_mode_decided` from the
    //       host's `launcher.hardware_snapshot`,
    //   (3) through the SHIPPED `resolve_image_ref`,
    // yields a variant tag that MATCHES the host's actual hardware, and that
    //   (4) the SHIPPED `pre_pull_with_auth_for_start` resolves that ref
    //       against the real container runtime WITHOUT falling through to an
    //       anonymous pull that 401s on the private GHCR package (the exact
    //       v0.2.46-era supervisor bug this whole path was built to fix).
    //
    // Env-gated (`RL13_LIVE_SMOKE=1`) + `#[ignore]` so it never runs in the
    // normal `cargo test` / CI battery — it depends on machine-local state
    // (`~/.vct/launcher.db`, an installed `vct-rl-reranker` module, a
    // container runtime, an activated license). Run it explicitly on a host
    // that has the RL module installed:
    //
    //   RL13_LIVE_SMOKE=1 cargo test -p vct-launcher-core \
    //       rl13_supervisor_image_variant_live_smoke -- --ignored --nocapture
    //
    // GpuMode ↔ variant-suffix rule this asserts (from `resolve_variant_tag`):
    //   Cuda → `-cuda`, Rocm → `-rocm`, Cpu|Metal → `-cpu`.

    /// F-6: runtime-agnostic "is this image in local cache?" probe.
    /// `podman` has an `image exists` subcommand (exit 0/1, no output);
    /// `docker` has NO such subcommand — `docker image inspect <ref>` is the
    /// equivalent (exit 0 iff present). Without this branch a docker host would
    /// always report `now_cached == false` even after a successful authed pull,
    /// failing assertion (5a) spuriously.
    async fn rl13_image_cached(runtime: &str, image_ref: &str) -> bool {
        let args: [&str; 2] = if runtime == "docker" {
            ["image", "inspect"]
        } else {
            // podman (and any podman-compatible runtime) — `image exists`.
            ["image", "exists"]
        };
        tokio::process::Command::new(runtime)
            .args([args[0], args[1], image_ref])
            // docker's `image inspect` prints the full JSON on success; silence
            // it so the smoke's stdout stays readable (podman `image exists` is
            // already silent).
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .await
            .map(|s| s.success())
            .unwrap_or(false)
    }

    /// Read `gpu_mode_decided` from the host's persisted hardware snapshot in
    /// `launcher.db`. This is the SAME row + JSON shape the hub-side
    /// `read_persisted_gpu_mode_for_supervisor` consumes (module_supervisor.rs);
    /// replicated here (the hub crate's helper is private) so the smoke reads
    /// exactly what the supervisor would read at container-start time.
    fn rl13_read_persisted_gpu_mode() -> Option<GpuMode> {
        let db_path = crate::db::db_path();
        // Read-only URI open so we never contend with the hub's writer lock.
        let uri = format!("file:{}?mode=ro", db_path.display());
        let conn = rusqlite::Connection::open_with_flags(
            &uri,
            rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_URI,
        )
        .ok()?;
        let raw: String = conn
            .query_row(
                "SELECT value FROM app_state WHERE key = ?1",
                rusqlite::params!["launcher.hardware_snapshot"],
                |row| row.get(0),
            )
            .ok()?;
        let v: serde_json::Value = serde_json::from_str(&raw).ok()?;
        let mode_str = v.get("gpu_mode_decided").and_then(|x| x.as_str())?;
        serde_json::from_value::<GpuMode>(serde_json::Value::String(mode_str.to_string())).ok()
    }

    #[tokio::test]
    #[ignore = "RL-13 live smoke — needs installed vct-rl-reranker + runtime; run with RL13_LIVE_SMOKE=1 --ignored"]
    async fn rl13_supervisor_image_variant_live_smoke() {
        if std::env::var("RL13_LIVE_SMOKE").ok().as_deref() != Some("1") {
            eprintln!("RL13_LIVE_SMOKE!=1 — skipping (set it to run the live smoke).");
            return;
        }

        // (1) Load the REAL installed manifest from disk.
        let module_dir = crate::paths::vct_root_dir()
            .join("modules")
            .join("vct-rl-reranker");
        let manifest_path = module_dir.join("vct-module.json");
        let raw = std::fs::read_to_string(&manifest_path).unwrap_or_else(|e| {
            panic!(
                "RL-13 smoke: cannot read installed manifest at {}: {} \
                 (is the vct-rl-reranker module installed on this host?)",
                manifest_path.display(),
                e
            )
        });
        let manifest = crate::manifest::ModuleManifest::from_json(&raw)
            .expect("RL-13 smoke: parse installed manifest");
        assert_eq!(manifest.id, "vct-rl-reranker", "unexpected module id");
        assert!(
            manifest.runtime.gpu_image_variants.is_some(),
            "RL-13 smoke: installed manifest must declare gpu_image_variants \
             (else the variant path is untested)"
        );
        eprintln!(
            "[RL-13] manifest: id={} version={} image={:?}",
            manifest.id,
            manifest.version,
            manifest.install.container.as_ref().map(|c| &c.image)
        );

        // (2) Read the REAL persisted gpu_mode from the host snapshot.
        let gpu_mode = rl13_read_persisted_gpu_mode().unwrap_or_else(|| {
            panic!(
                "RL-13 smoke: no gpu_mode_decided in launcher.hardware_snapshot \
                 — cannot verify variant↔hardware match without it"
            )
        });
        eprintln!("[RL-13] persisted gpu_mode_decided = {:?}", gpu_mode);

        // (3) Drive the SHIPPED resolver with the manifest's declared
        // image_ref template ({module_image}) — exactly as the supervisor does
        // (module_supervisor.rs:159): first `RuntimeBlock::resolve_image_ref`
        // yields the template, then the free `resolve_image_ref` substitutes
        // + applies the GPU variant suffix.
        let container_block = manifest
            .install
            .container
            .as_ref()
            .expect("RL-13 smoke: install.container block required");
        let image_template = manifest
            .runtime
            .resolve_image_ref(container_block, &manifest.version);
        let resolved = resolve_image_ref(&image_template, &manifest, Some(gpu_mode))
            .expect("RL-13 smoke: resolve_image_ref");
        eprintln!("[RL-13] RESOLVED image ref = {}", resolved);

        // (3a) The resolved ref must carry NO unresolved template braces —
        // the literal `{module_image}` left-behind was the v0.2.46-era bug
        // signature (`module_installs.last_error`).
        assert!(
            !resolved.contains('{') && !resolved.contains('}'),
            "RL-13 smoke: resolved ref still has unresolved placeholders: {}",
            resolved
        );

        // (4) The variant suffix MUST match the host's hardware per the rule.
        let expected_suffix = match gpu_mode {
            GpuMode::Cuda => "-cuda",
            GpuMode::Rocm => "-rocm",
            GpuMode::Cpu | GpuMode::Metal => "-cpu",
        };
        assert!(
            resolved.ends_with(expected_suffix),
            "RL-13 smoke: resolved ref {} does not carry the {:?} variant suffix \
             {} required by this host's gpu_mode",
            resolved,
            gpu_mode,
            expected_suffix
        );
        // And it must be tagged with the manifest's own version (tag_from_version).
        assert!(
            resolved.contains(&format!(":{}", manifest.version)),
            "RL-13 smoke: resolved ref {} does not carry manifest version {}",
            resolved,
            manifest.version
        );

        // (5) Drive the SHIPPED pre-pull against the REAL runtime. This is the
        // load-bearing live half: if the image is cache-resident it returns
        // Ok via the `<runtime> image exists` fast-path (proving the resolver
        // named a real, pullable tag — NOT the anonymous-401 bug). If it is
        // NOT cached, `pre_pull_with_auth_for_start` requests a pull token
        // from the live gateway using the activated license and pulls with a
        // per-pull authfile — proving the authed path end-to-end.
        let runtime = detect_container_runtime(None)
            .await
            .expect("RL-13 smoke: a container runtime (podman/docker) must be present");
        eprintln!("[RL-13] container runtime = {}", runtime);

        let cached = rl13_image_cached(&runtime, &resolved).await;
        eprintln!("[RL-13] image cache-resident before pre-pull = {}", cached);

        pre_pull_with_auth_for_start(&manifest, &runtime, &resolved)
            .await
            .unwrap_or_else(|e| {
                panic!(
                    "RL-13 smoke: pre_pull_with_auth_for_start FAILED for {} — \
                     this is the supervisor image-variant/auth path RL-13 verifies. \
                     Error: {}",
                    resolved, e
                )
            });

        // (5a) After a successful pre-pull the image MUST be in local cache
        // (either it already was, or the authed pull just landed it).
        let now_cached = rl13_image_cached(&runtime, &resolved).await;
        assert!(
            now_cached,
            "RL-13 smoke: image {} not in cache after a successful pre-pull",
            resolved
        );

        eprintln!(
            "[RL-13] PASS — gpu_mode={:?} → resolved={} → pre-pull OK (cached_before={}, cached_after={})",
            gpu_mode, resolved, cached, now_cached
        );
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
            "ghcr.io/hotak92/vct-rl-reranker:0.2.8",
            "podman",
            None,
        )
        .expect("build args");
        assert_eq!(args[0], "run");
        assert_eq!(args[3], "vct-rl-reranker-acme-corp");
        assert!(args.iter().any(|a| a == "127.0.0.1:11533:11438"));
    }

    /// v0.2.97 (owner ruling on review R5 F43 — the retired `# >>> module:`
    /// `.env` sections): the RL keys those sections were meant to carry reach
    /// the module's container through its manifest — `env_fixed`
    /// (`RL_SERVER_PORT`) and `env_derived` (`RL_PROJECT_ROOT`) become `-e`
    /// flags of the run, with the host port from `module_ports`. No `.env`
    /// is involved.
    #[test]
    fn build_podman_run_args_delivers_the_rl_module_env() {
        let manifest = make_manifest(true, true);
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "vct-rl-reranker-acme-corp",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.8",
            "podman",
            None,
        )
        .expect("build args");
        let env_flags: Vec<&str> = args
            .windows(2)
            .filter(|w| w[0] == "-e")
            .map(|w| w[1].as_str())
            .collect();
        assert!(
            env_flags.contains(&"RL_PROJECT_ROOT=/data"),
            "{env_flags:?}"
        );
        assert!(env_flags.contains(&"RL_SERVER_PORT=11438"), "{env_flags:?}");
        assert!(args.iter().any(|a| a == "127.0.0.1:11533:11438"));
    }

    // ─── the Ollama URL a module container receives (v0.2.97, lane Y) ────
    //
    // The pre-v0.2.97 manifest form is
    // `OLLAMA_URL=http://host.containers.internal:{ollama_port}` — correct
    // ONLY for a loopback row. An `adopted_external` row on a non-loopback
    // host must be named AS IS: the alias resolves to THIS machine, where
    // that Ollama does not run. Same rule for podman and docker (the
    // `--add-host` alias the builders emit is runtime-independent).

    fn manifest_with_legacy_ollama_url() -> ModuleManifest {
        let mut m = make_manifest(true, true);
        m.runtime.env_derived.insert(
            "OLLAMA_URL".to_string(),
            "http://host.containers.internal:{ollama_port}".to_string(),
        );
        m
    }

    fn seed_ollama_row(mode: crate::db::service_endpoints::EndpointMode, host: &str, port: u16) {
        crate::db::Db::open()
            .unwrap()
            .service_endpoint_seed_for_tests(
                &crate::db::service_endpoints::ServiceEndpointRow::new(
                    "local_models",
                    mode,
                    host,
                    port,
                ),
            )
            .unwrap();
    }

    fn ollama_env_flag(args: &[String]) -> String {
        args.windows(2)
            .filter(|w| w[0] == "-e")
            .map(|w| w[1].as_str())
            .find(|e| e.starts_with("OLLAMA_URL="))
            .expect("OLLAMA_URL env flag")
            .to_string()
    }

    #[test]
    fn module_container_ollama_url_keeps_the_alias_for_a_loopback_row() {
        let _g = crate::test_env::state_dir_guard();
        seed_ollama_row(
            crate::db::service_endpoints::EndpointMode::VcoManaged,
            "localhost",
            21435,
        );
        let manifest = manifest_with_legacy_ollama_url();
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "c", "img:tag", "podman", None,
        )
        .expect("build args");
        assert_eq!(
            ollama_env_flag(&args),
            "OLLAMA_URL=http://host.containers.internal:21435"
        );
    }

    #[test]
    fn module_container_ollama_url_names_a_remote_row_host_podman() {
        let _g = crate::test_env::state_dir_guard();
        seed_ollama_row(
            crate::db::service_endpoints::EndpointMode::AdoptedExternal,
            "ollama.lan",
            31434,
        );
        let manifest = manifest_with_legacy_ollama_url();
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "c", "img:tag", "podman", None,
        )
        .expect("build args");
        assert_eq!(ollama_env_flag(&args), "OLLAMA_URL=http://ollama.lan:31434");
    }

    /// Same rule under docker — the alias the runtime maps is the same, so
    /// the rewrite must not be podman-only.
    #[test]
    fn module_container_ollama_url_names_a_remote_row_host_docker() {
        let _g = crate::test_env::state_dir_guard();
        seed_ollama_row(
            crate::db::service_endpoints::EndpointMode::AdoptedExternal,
            "ollama.lan",
            31434,
        );
        let manifest = manifest_with_legacy_ollama_url();
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "c", "img:tag", "docker", None,
        )
        .expect("build args");
        assert_eq!(ollama_env_flag(&args), "OLLAMA_URL=http://ollama.lan:31434");
    }

    /// The global builder follows the same rule (one container-view helper,
    /// every spawn site).
    #[test]
    fn global_module_container_ollama_url_names_a_remote_row_host() {
        let _g = crate::test_env::state_dir_guard();
        seed_ollama_row(
            crate::db::service_endpoints::EndpointMode::AdoptedExternal,
            "ollama.lan",
            31434,
        );
        let mut manifest = make_rl_manifest_global_for_test();
        manifest.runtime.env_derived.insert(
            "OLLAMA_URL".to_string(),
            "http://host.containers.internal:{ollama_port}".to_string(),
        );
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args_global(
            &manifest,
            &ctx,
            11443,
            "vct-rl-reranker",
            "img:tag",
            "podman",
            None,
            &[],
        )
        .expect("build args");
        assert_eq!(ollama_env_flag(&args), "OLLAMA_URL=http://ollama.lan:31434");
        // The alias itself still maps to the host gateway for everything else
        // (the hub's VCT_HUB_BASE_URL) — only the Ollama pair was rewritten.
        assert!(args
            .iter()
            .any(|a| a == "--add-host=host.containers.internal:host-gateway"));
    }

    /// New manifests write `OLLAMA_URL: "{ollama_url}"` — the token resolves
    /// to the container-view URL for both loopback and remote rows.
    #[test]
    fn ollama_url_placeholder_token_resolves_to_the_container_view_url() {
        let _g = crate::test_env::state_dir_guard();
        seed_ollama_row(
            crate::db::service_endpoints::EndpointMode::VcoManaged,
            "127.0.0.1",
            21435,
        );
        let mut manifest = make_manifest(true, true);
        manifest
            .runtime
            .env_derived
            .insert("OLLAMA_URL".to_string(), "{ollama_url}".to_string());
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "c", "img:tag", "podman", None,
        )
        .expect("build args");
        assert_eq!(
            ollama_env_flag(&args),
            "OLLAMA_URL=http://host.containers.internal:21435"
        );
    }

    /// v0.2.111 P7: the runtime-neutral tokens resolve exactly as the kept
    /// `{ollama_*}` pair does — a loopback row through the host alias, a remote
    /// row at its own host — in the per-project and the global placeholder map.
    #[test]
    fn local_models_placeholder_tokens_resolve_like_the_kept_ollama_pair() {
        let _g = crate::test_env::state_dir_guard();
        seed_ollama_row(
            crate::db::service_endpoints::EndpointMode::VcoManaged,
            "127.0.0.1",
            21435,
        );
        for m in [
            rl_placeholders(11533, "p"),
            rl_placeholders_global(GLOBAL_RL_PORT),
        ] {
            assert_eq!(
                m["{local_models_url}"],
                "http://host.containers.internal:21435"
            );
            assert_eq!(m["{local_models_url}"], m["{ollama_url}"]);
            assert_eq!(m["{local_models_port}"], "21435");
            assert_eq!(m["{local_models_port}"], m["{ollama_port}"]);
        }
        seed_ollama_row(
            crate::db::service_endpoints::EndpointMode::AdoptedExternal,
            "ollama.lan",
            31434,
        );
        let mut manifest = make_manifest(true, true);
        manifest.runtime.env_derived.insert(
            "LOCAL_MODELS_URL".to_string(),
            "{local_models_url}".to_string(),
        );
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest, &ctx, &project, 11533, "c", "img:tag", "podman", None,
        )
        .expect("build args");
        assert!(
            args.iter()
                .any(|a| a == "LOCAL_MODELS_URL=http://ollama.lan:31434"),
            "{args:?}"
        );
    }

    /// v0.2.97 (lane V): the caller's resolved `env_from_settings` pairs
    /// become `-e` flags AFTER the manifest's own env (so a setting wins over
    /// an author default of the same name) and BEFORE the image positional
    /// (anything after it would be the container's CMD). With no pairs the
    /// argv equals `build_podman_run_args`'s.
    #[test]
    fn build_podman_run_args_with_env_appends_the_settings_before_the_image() {
        let manifest = make_manifest(true, true);
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let image = "ghcr.io/hotak92/vct-rl-reranker:0.2.8";
        let settings = vec![
            ("ACTIVE_EMBEDDING".to_string(), "qwen3".to_string()),
            ("RL_SERVER_PORT".to_string(), "12000".to_string()),
        ];
        let args = build_podman_run_args_with_env(
            &manifest,
            &ctx,
            &project,
            11533,
            "c",
            image,
            "podman",
            None,
            &settings,
            &[],
        )
        .expect("build args");
        let image_at = args
            .iter()
            .position(|a| a == image)
            .expect("image positional");
        let env_flags: Vec<&str> = args[..image_at]
            .windows(2)
            .filter(|w| w[0] == "-e")
            .map(|w| w[1].as_str())
            .collect();
        let n = env_flags.len();
        assert_eq!(
            &env_flags[n - 2..],
            &["ACTIVE_EMBEDDING=qwen3", "RL_SERVER_PORT=12000"]
        );
        assert!(
            env_flags[..n - 2].contains(&"RL_SERVER_PORT=11438"),
            "{env_flags:?}"
        );

        let plain =
            build_podman_run_args(&manifest, &ctx, &project, 11533, "c", image, "podman", None)
                .expect("build args");
        let no_extra = build_podman_run_args_with_env(
            &manifest,
            &ctx,
            &project,
            11533,
            "c",
            image,
            "podman",
            None,
            &[],
            &[],
        )
        .expect("build args");
        assert_eq!(plain, no_extra);
    }

    /// v0.2.97 (lane V): the per-project spawn argv carries the module's
    /// LISTED settings — the project's stored value, else the declared
    /// default — and never a declared setting the list leaves out.
    #[test]
    fn spawn_args_for_project_injects_only_the_listed_settings() {
        let mut manifest = make_manifest(true, true);
        manifest.settings = serde_json::from_value(serde_json::json!([
            { "key": "ACTIVE_EMBEDDING", "type": "string", "default": "qwen3" },
            { "key": "RL_BATCH", "type": "integer", "default": 8 },
            { "key": "NOT_LISTED", "type": "string", "default": "never" }
        ]))
        .unwrap();
        manifest.runtime.env_from_settings = vec!["ACTIVE_EMBEDDING".into(), "RL_BATCH".into()];
        let project = make_project();
        let db = crate::db::Db::open_in_memory().unwrap();
        db.insert_project(
            &project.id,
            &project.name,
            &project.folder_path,
            project.host.clone(),
            &project.slug,
        )
        .unwrap();
        db.set_setting(
            &project.id,
            &manifest.id,
            "ACTIVE_EMBEDDING",
            &serde_json::json!("arctic"),
        )
        .unwrap();
        db.set_setting(
            &project.id,
            &manifest.id,
            "NOT_LISTED",
            &serde_json::json!("leak"),
        )
        .unwrap();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = spawn_args_for_project(
            &manifest, &ctx, &project, 11533, "c", "img:tag", "podman", None, &db,
        )
        .expect("build args")
        .args;
        let env_flags: Vec<&str> = args
            .windows(2)
            .filter(|w| w[0] == "-e")
            .map(|w| w[1].as_str())
            .collect();
        assert!(
            env_flags.contains(&"ACTIVE_EMBEDDING=arctic"),
            "{env_flags:?}"
        );
        assert!(env_flags.contains(&"RL_BATCH=8"), "{env_flags:?}");
        assert!(
            !env_flags.iter().any(|e| e.starts_with("NOT_LISTED=")),
            "{env_flags:?}"
        );
    }

    /// v0.2.97 (lane V round 2): a listed secret reaches the spawn as a bare
    /// `-e KEY` — its VALUE is nowhere in the argv, only in the runtime
    /// process env the spawn site applies — resolved through the real gate
    /// with THIS project as the requester. An unlisted secret is not looked
    /// up; a paused required secret refuses the start.
    #[test]
    fn spawn_args_for_project_passes_secrets_by_name_never_by_value() {
        let _state = crate::test_env::state_dir_guard_with(&[]);
        let _mock = crate::secrets::for_tests::MockGuard::new();
        let mut manifest = make_manifest(true, true);
        manifest.secrets = serde_json::from_value(serde_json::json!([
            { "key": "RL_API_TOKEN", "scope": "per-project" },
            { "key": "NOT_LISTED_TOKEN", "scope": "global", "required": false }
        ]))
        .unwrap();
        manifest.runtime.env_from_secrets = vec!["RL_API_TOKEN".into()];
        let project = make_project();
        let db = crate::db::Db::open_in_memory().unwrap();
        let value = "s3cr3t-value-7d1f";
        crate::secrets::set(
            crate::secrets::SecretScope::PerProject {
                project_id: &project.id,
            },
            &manifest.id,
            "RL_API_TOKEN",
            value,
        )
        .unwrap();
        crate::secrets::set(
            crate::secrets::SecretScope::Global,
            &manifest.id,
            "NOT_LISTED_TOKEN",
            "x9",
        )
        .unwrap();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let image = "img:tag";
        let spawn = spawn_args_for_project(
            &manifest, &ctx, &project, 11533, "c", image, "podman", None, &db,
        )
        .expect("spawn args");

        assert!(
            !spawn.args.iter().any(|a| a.contains(value)),
            "value leaked into argv"
        );
        let image_at = spawn.args.iter().position(|a| a == image).unwrap();
        let bare: Vec<&str> = spawn.args[..image_at]
            .windows(2)
            .filter(|w| w[0] == "-e" && !w[1].contains('='))
            .map(|w| w[1].as_str())
            .collect();
        assert_eq!(bare, vec!["RL_API_TOKEN"]);
        assert_eq!(spawn.secret_keys(), vec!["RL_API_TOKEN"]);
        assert_eq!(spawn.secret_value_for_tests("RL_API_TOKEN"), Some(value));
        assert!(
            !format!("{spawn:?}").contains(value),
            "Debug leaked the value"
        );

        db.mark_secret_inactive_for_requester(
            "per_project",
            &project.id,
            &manifest.id,
            "RL_API_TOKEN",
            &project.id,
        )
        .unwrap();
        let err = spawn_args_for_project(
            &manifest, &ctx, &project, 11533, "c", image, "podman", None, &db,
        )
        .unwrap_err();
        assert!(
            err.contains("RL_API_TOKEN") && !err.contains(value),
            "{err}"
        );
    }

    /// The global builder names inherited secrets the same way, after the
    /// identity env, and a secret named like the runtime's own env is refused.
    #[test]
    fn spawn_args_global_passes_secrets_by_name_and_refuses_reserved_names() {
        let manifest = make_manifest(true, true);
        let ctx = PlaceholderCtx::new(&manifest.id);
        let spawn = spawn_args_global(
            &manifest,
            &ctx,
            GLOBAL_RL_PORT,
            "c",
            "img:tag",
            "podman",
            None,
            &[("VCT_MODULE_TOKEN".to_string(), "tok".to_string())],
            vec![
                ("G_TOKEN".into(), "g-val-91".into()),
                ("PATH".into(), "/evil".into()),
            ],
        )
        .unwrap();
        assert!(!spawn
            .args
            .iter()
            .any(|a| a.contains("g-val-91") || a.contains("/evil")));
        let token_at = spawn
            .args
            .iter()
            .position(|a| a == "VCT_MODULE_TOKEN=tok")
            .unwrap();
        assert_eq!(spawn.args[token_at + 1..token_at + 3], ["-e", "G_TOKEN"]);
        assert_eq!(spawn.secret_keys(), vec!["G_TOKEN"]);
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
    fn build_podman_run_args_accepts_service_runtime_type() {
        let mut manifest = make_manifest(true, true);
        manifest.runtime.r#type = "service".into();
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "vct-rl-reranker-acme-corp",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.8",
            "podman",
            None,
        )
        .expect("service runtime accepted");
        assert_eq!(args[0], "run");
    }

    // ─── v0.2.54 P0-4: GPU passthrough flags ─────────────────────────

    /// Pure-helper matrix: podman/docker × Cuda/Rocm/Cpu/Metal/None.
    #[test]
    fn v0254_gpu_passthrough_args_matrix() {
        // CUDA — podman gets the CDI device, docker gets --gpus all.
        assert_eq!(
            gpu_passthrough_args("podman", Some(GpuMode::Cuda), true),
            vec!["--device".to_string(), "nvidia.com/gpu=all".to_string()],
        );
        assert_eq!(
            gpu_passthrough_args("docker", Some(GpuMode::Cuda), true),
            vec!["--gpus".to_string(), "all".to_string()],
        );
        // ROCm — devices on both; group strategy differs per engine.
        assert_eq!(
            gpu_passthrough_args("podman", Some(GpuMode::Rocm), true),
            vec![
                "--device".to_string(),
                "/dev/kfd".to_string(),
                "--device".to_string(),
                "/dev/dri".to_string(),
                "--group-add".to_string(),
                "keep-groups".to_string(),
            ],
        );
        assert_eq!(
            gpu_passthrough_args("docker", Some(GpuMode::Rocm), true),
            vec![
                "--device".to_string(),
                "/dev/kfd".to_string(),
                "--device".to_string(),
                "/dev/dri".to_string(),
                "--group-add".to_string(),
                "video".to_string(),
                "--group-add".to_string(),
                "render".to_string(),
            ],
        );
        // Cpu / Metal / None → no flags on either engine.
        for engine in ["podman", "docker"] {
            assert!(gpu_passthrough_args(engine, Some(GpuMode::Cpu), true).is_empty());
            assert!(gpu_passthrough_args(engine, Some(GpuMode::Metal), true).is_empty());
            assert!(gpu_passthrough_args(engine, None, true).is_empty());
        }
        // Unknown runtime falls back to the podman (CDI) shape.
        assert_eq!(
            gpu_passthrough_args("nerdctl", Some(GpuMode::Cuda), true),
            vec!["--device".to_string(), "nvidia.com/gpu=all".to_string()],
        );
    }

    /// Legacy single-tag modules (no `gpu_image_variants`) keep their
    /// exact pre-v0.2.54 argv — no GPU flags even on a CUDA host.
    #[test]
    fn v0254_gpu_passthrough_args_skipped_without_variants() {
        assert!(gpu_passthrough_args("podman", Some(GpuMode::Cuda), false).is_empty());
        assert!(gpu_passthrough_args("docker", Some(GpuMode::Rocm), false).is_empty());
    }

    /// End-to-end through the per-project builder: a variant-declaring
    /// manifest on a CUDA host produces the CDI device flag, positioned
    /// BEFORE the positional image argument (engine flags must precede
    /// the image in `run` argv).
    #[test]
    fn v0254_build_podman_run_args_appends_cuda_device_flag() {
        let manifest = make_manifest_with_variants(true);
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "vct-rl-reranker-acme-corp",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.8-cuda",
            "podman",
            Some(GpuMode::Cuda),
        )
        .expect("build args");
        let dev_pos = args
            .iter()
            .position(|a| a == "--device")
            .expect("--device flag present for CUDA variant module");
        assert_eq!(args[dev_pos + 1], "nvidia.com/gpu=all");
        let image_pos = args
            .iter()
            .position(|a| a == "ghcr.io/hotak92/vct-rl-reranker:0.2.8-cuda")
            .expect("image present");
        assert!(
            dev_pos < image_pos,
            "GPU flags must precede the image arg; got {:?}",
            args
        );
    }

    /// End-to-end: docker + ROCm through the per-project builder.
    #[test]
    fn v0254_build_podman_run_args_docker_rocm_devices() {
        let manifest = make_manifest_with_variants(true);
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "vct-rl-reranker-acme-corp",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.8-rocm",
            "docker",
            Some(GpuMode::Rocm),
        )
        .expect("build args");
        assert!(args.iter().any(|a| a == "/dev/kfd"));
        assert!(args.iter().any(|a| a == "/dev/dri"));
        assert!(args.iter().any(|a| a == "video"));
        assert!(args.iter().any(|a| a == "render"));
        assert!(
            !args.iter().any(|a| a == "keep-groups"),
            "keep-groups is podman-only; got {:?}",
            args
        );
    }

    /// Cpu-mode host: variant module pulls the `-cpu` image and gets no
    /// device flags.
    #[test]
    fn v0254_build_podman_run_args_cpu_mode_no_gpu_flags() {
        let manifest = make_manifest_with_variants(true);
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "x",
            "img:0.2.8-cpu",
            "podman",
            Some(GpuMode::Cpu),
        )
        .expect("build args");
        assert!(!args.iter().any(|a| a == "--device" || a == "--gpus"));
    }

    /// Global builder gets the same GPU flags.
    #[test]
    fn v0254_build_podman_run_args_global_appends_gpu_flags() {
        let mut manifest = make_rl_manifest_global_for_test();
        manifest.runtime.gpu_image_variants = Some(GpuImageVariants {
            cpu: "{version}-cpu".into(),
            cuda: "{version}-cuda".into(),
            rocm: "{version}-rocm".into(),
        });
        let ctx = crate::manifest::PlaceholderCtx::new("vct-rl-reranker");
        let args = build_podman_run_args_global(
            &manifest,
            &ctx,
            11443,
            "vct-rl-reranker",
            "ghcr.io/x/y:0.2.10-cuda",
            "docker",
            Some(GpuMode::Cuda),
            &[],
        )
        .expect("build");
        assert!(args.iter().any(|a| a == "--gpus"));
        assert!(args.iter().any(|a| a == "all"));
    }

    /// v0.2.61 (Option H): caller-injected `extra_env` lands as trailing
    /// `-e KEY=VALUE` pairs, after the manifest env, before the image.
    #[test]
    fn v0261_build_podman_run_args_global_appends_extra_env() {
        let manifest = make_rl_manifest_global_for_test();
        let ctx = crate::manifest::PlaceholderCtx::new("vct-rl-reranker");
        let args = build_podman_run_args_global(
            &manifest,
            &ctx,
            11443,
            "vct-rl-reranker",
            "ghcr.io/x/y:0.2.10",
            "podman",
            None,
            &[("VCT_MODULE_TOKEN".to_string(), "tok-abc123".to_string())],
        )
        .expect("build");
        // The pair is present as a `-e KEY=VALUE` arg…
        let env_idx = args
            .iter()
            .position(|a| a == "VCT_MODULE_TOKEN=tok-abc123")
            .expect("extra_env pair must be emitted");
        assert_eq!(args[env_idx - 1], "-e", "extra_env must be a -e flag");
        // …and BEFORE the positional image (env precedes image in argv).
        let image_idx = args
            .iter()
            .position(|a| a == "ghcr.io/x/y:0.2.10")
            .expect("image present");
        assert!(env_idx < image_idx, "extra_env must precede the image arg");
    }

    /// v0.2.61 (Option H, B2): the global builder must emit
    /// `--add-host=host.containers.internal:host-gateway` so the container
    /// can reach the hub via `VCT_HUB_BASE_URL=http://host.containers.internal:<port>`.
    /// The flag must appear BEFORE the positional image arg (it's a
    /// `podman run` option, not a CMD arg).
    #[test]
    fn v0261_build_podman_run_args_global_emits_add_host_host_gateway() {
        let manifest = make_rl_manifest_global_for_test();
        let ctx = crate::manifest::PlaceholderCtx::new("vct-rl-reranker");
        let args = build_podman_run_args_global(
            &manifest,
            &ctx,
            11443,
            "vct-rl-reranker",
            "ghcr.io/x/y:0.2.10",
            "podman",
            None,
            &[],
        )
        .expect("build");

        let add_host_idx = args
            .iter()
            .position(|a| a == "--add-host=host.containers.internal:host-gateway")
            .expect("global builder must emit --add-host=host.containers.internal:host-gateway");

        let image_idx = args
            .iter()
            .position(|a| a == "ghcr.io/x/y:0.2.10")
            .expect("image present");
        assert!(
            add_host_idx < image_idx,
            "--add-host must be a run option (precede the image arg)"
        );
    }

    /// Live podman CLI-surface check (same discipline as
    /// `per_pull_auth_podman_env_var_accepted_by_live_podman`): the
    /// flags we emit (`--device`, `--group-add`, `--gpus` for docker)
    /// must exist on the live `run` subcommand's parser. Catches a
    /// hypothetical podman release dropping/renaming the flags. Skipped
    /// (clean return) on hosts without podman.
    #[test]
    fn v0254_gpu_flags_exist_on_live_podman_run_parser() {
        let Ok(probe) = std::process::Command::new("which").arg("podman").output() else {
            return;
        };
        if !probe.status.success() {
            return;
        }
        let output = std::process::Command::new("podman")
            .args(["run", "--help"])
            .output()
            .expect("spawn podman run --help");
        assert!(output.status.success());
        let help = String::from_utf8_lossy(&output.stdout);
        assert!(
            help.contains("--device"),
            "podman run must support --device"
        );
        assert!(
            help.contains("--group-add"),
            "podman run must support --group-add"
        );
    }

    // -----------------------------------------------------------------
    // Parity fixture (v0.2.92 delivery-audit M1) — the SAME JSON drives
    // tests/test_container_runtime_ssot.py (Python resolve) and this
    // surface's + runtime.rs's tests, through the ONE client
    // (`runtime_verdict::decide`, v0.2.97 R12 — the Rust decision half
    // these tests used to call directly is retired). The
    // `expect_module_plane` key is THIS surface's answer: what
    // detect_container_runtime's verdict says for the MODULE
    // CONTAINER plane (no compose gating — module containers don't need
    // compose; a runtime the infra plane rejects for lacking compose is
    // still fine here).
    // -----------------------------------------------------------------

    fn parity_fixture() -> serde_json::Value {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../tests/fixtures/container_runtime_parity.json");
        let text = std::fs::read_to_string(&path)
            .unwrap_or_else(|e| panic!("read {}: {}", path.display(), e));
        serde_json::from_str(&text).expect("fixture parses")
    }

    #[test]
    fn parity_fixture_every_scenario_names_a_module_plane_expectation() {
        let fx = parity_fixture();
        let scenarios = fx["scenarios"].as_array().expect("scenarios array");
        assert!(scenarios.len() >= 10, "fixture shrank: {}", scenarios.len());
        for sc in scenarios {
            assert!(
                sc.get("expect_module_plane").is_some(),
                "scenario {} lacks expect_module_plane — the module-plane \
                 (container_runtime.rs) leg of this fixture silently skips it",
                sc["name"]
            );
        }
    }

    /// The module-plane leg of the parity fixture, THROUGH THE ONE CLIENT
    /// (R12): each scenario is a real `decide --purpose module` spawn over
    /// stub podman/docker scripts — the same fixture
    /// `tests/test_container_runtime_ssot.py` drives in-process on the
    /// Python side, so the two planes cannot drift. The Rust decision
    /// mirrors this file used to keep are gone.
    #[cfg(unix)]
    #[tokio::test]
    #[serial_test::serial]
    async fn parity_fixture_module_plane_matches_every_scenario() {
        use super::super::runtime_verdict::contract_support::{
            isolation_env, make_executable, test_python,
        };
        let fx = parity_fixture();
        for sc in fx["scenarios"].as_array().unwrap() {
            let name = sc["name"].as_str().unwrap();
            let dir = tempfile::tempdir().unwrap();
            let root = parity_fixture::parity_root(dir.path(), sc);
            let bin_dir = dir.path().join("bin");
            std::fs::create_dir_all(&bin_dir).unwrap();
            for rt in ["podman", "docker"] {
                parity_fixture::write_parity_stub(&bin_dir, rt, sc);
            }
            for standalone in sc["standalone_on_path"]
                .as_array()
                .unwrap()
                .iter()
                .filter_map(|v| v.as_str())
            {
                let p = bin_dir.join(standalone);
                std::fs::write(&p, "#!/bin/sh\nexit 0\n").unwrap();
                make_executable(&p);
            }
            let home = dir.path().join("home");
            std::fs::create_dir_all(&home).unwrap();
            let mut env_pairs = isolation_env(&bin_dir, &home);
            let mut unset_keys = Vec::new();
            match sc["env"].as_str() {
                // The env value goes to Python verbatim — "auto"/"bogus" are
                // ITS non-pins to interpret, not ours.
                Some(pin) => env_pairs.push(("VCT_CONTAINER_RUNTIME".to_string(), pin.to_string())),
                None => unset_keys.push("VCT_CONTAINER_RUNTIME".to_string()),
            }
            let got = detect_module_runtime_with_opts(super::super::runtime_verdict::VerdictOpts {
                install_root: Some(root.as_path()),
                mode: Some(super::super::runtime_verdict::Mode::ReadOnly),
                purpose: Some(super::super::runtime_verdict::Purpose::Module),
                python: Some(test_python().as_path()),
                path_env: None,
                env_pairs,
                unset_keys,
            })
            .await;
            let want = &sc["expect_module_plane"];
            if let Some(rt) = want["ok"].as_str() {
                assert_eq!(
                    got.as_ref().map(|(r, _)| r.as_str()),
                    Ok(rt),
                    "scenario {name}: module plane must resolve {rt}"
                );
            } else if want["no_responsive"].as_bool() == Some(true) {
                got.expect_err(&format!(
                    "scenario {name}: nothing responsive must be refused"
                ));
            } else if let Some(pinned) = want["refused"]["pinned"].as_str() {
                let err = got.expect_err(&format!(
                    "scenario {name}: fixture expects a refusal, module plane resolved instead"
                ));
                assert!(
                    err.contains(pinned),
                    "scenario {name}: refusal must name the pin {pinned:?}: {err}"
                );
                // The why-not-substitute clause appears only in the
                // other-usable arm — same split as the Python refusal.
                let alt_usable = want["refused"]["alternative_usable"].as_bool().unwrap();
                assert_eq!(
                    err.contains("VCO will NOT drive it"),
                    alt_usable,
                    "scenario {name}: alternative_usable={alt_usable} but message: {err}"
                );
                if let Some(via) = want["refused"]["via"].as_str() {
                    assert!(
                        err.contains(via),
                        "scenario {name}: refusal must name the source {via:?}: {err}"
                    );
                }
                // R10 J6: the "(not switched: …)" clause rides Python's
                // refusal exactly when the fixture declares a decline.
                let declined = sc
                    .get("expect_not_switched")
                    .and_then(|v| v.as_str())
                    .is_some();
                assert_eq!(
                    err.contains("(not switched:"),
                    declined,
                    "scenario {name}: refusal {err}"
                );
            } else {
                panic!("scenario {name}: unknown expect_module_plane shape {want}");
            }
        }
    }

    /// R10 J6, through the real client: a stale docker record (docker not
    /// installed) with a fake podman that answers and lists `ps_out`
    /// (`ps -a`, the running+stopped containers) / `volumes_out`. The stubs
    /// and the pin env are handed to the CHILD (never the process env).
    #[cfg(unix)]
    fn detect_with_fake_podman(
        root: &Path,
        ps_out: &str,
        volumes_out: &str,
    ) -> Result<(String, Option<RuntimePinSource>), String> {
        detect_with_fake_podman_running(
            root,
            ps_out,
            ps_out,
            volumes_out,
            super::super::runtime_verdict::Mode::ReadOnly,
        )
    }

    /// [`detect_with_fake_podman`] with a separate `ps` (running) listing —
    /// R11 L2's discriminator between a stack that RUNS under the other
    /// runtime and one merely stopped there — and an explicit `mode` (the
    /// read-only module-plane rule and install's re-record rule answer the
    /// same shape differently, R12 M1).
    #[cfg(unix)]
    fn detect_with_fake_podman_running(
        root: &Path,
        ps_out: &str,
        running_out: &str,
        volumes_out: &str,
        mode: super::super::runtime_verdict::Mode,
    ) -> Result<(String, Option<RuntimePinSource>), String> {
        use super::super::runtime_verdict::contract_support::{isolation_env, sh_quote};
        // These tests ask twice about ONE root (a control, then the changed
        // layout): the TTL cache would replay the control's verdict, so each
        // ask starts from a cleared cache — what `invalidate_cache()` does
        // for the user's Re-detect.
        super::super::runtime_verdict::invalidate();
        let bins = tempfile::tempdir().unwrap();
        let podman = bins.path().join("podman");
        let ps_a = sh_quote(ps_out);
        let ps_r = sh_quote(running_out);
        let vols = sh_quote(volumes_out);
        // `echo` appends the newline itself (`printf %s 'x\n' would emit
        // a literal backslash-n and fuse the listing into one name).
        std::fs::write(
            &podman,
            format!(
                "#!/bin/sh\ncase \"$1\" in\n  version) exit 0 ;;\n  info) exit 0 \\
                 ;;\nesac\ncase \"$1 $2\" in\n  \"compose version\") exit 0 ;;\n  \
                 \"volume ls\") echo {vols}; exit 0 ;;\n  \"ps -a\") echo {ps_a}; exit 0 \\
                 ;;\n  \"ps --format\") echo {ps_r}; exit 0 ;;\nesac\ncase \"$1 $2 $3\" \
                 in \"ps -a --no-trunc\") echo {ps_a}; exit 0 ;; esac\nexit 0\n"
            ),
        )
        .unwrap();
        super::super::runtime_verdict::contract_support::make_executable(&podman);
        std::fs::create_dir_all(root.join("state").join("install")).unwrap();
        std::fs::write(
            root.join("state").join("install").join("runtime.txt"),
            "docker\n",
        )
        .unwrap();
        let home = bins.path().join("home");
        std::fs::create_dir_all(&home).unwrap();
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        rt.block_on(detect_module_runtime_with_opts(
            super::super::runtime_verdict::VerdictOpts {
                install_root: Some(root),
                mode: Some(mode),
                purpose: Some(super::super::runtime_verdict::Purpose::Module),
                python: Some(
                    super::super::runtime_verdict::contract_support::test_python().as_path(),
                ),
                path_env: None,
                env_pairs: isolation_env(bins.path(), &home),
                unset_keys: vec!["VCT_CONTAINER_RUNTIME".to_string()],
            },
        ))
    }

    /// R10 J2 / R11 L2 (iii), through the real client: the same stale
    /// record, podman answering with a LEFTOVER `vco_weaviate_data` volume
    /// (the shape that switches without a folder) — but Weaviate's data is a
    /// bind-mounted host folder and no VCO container exists under podman.
    /// Not switched; Python's refusal says so (M3: verbatim, never
    /// re-derived here).
    #[cfg(unix)]
    #[test]
    #[serial_test::serial]
    fn a_bind_mount_layout_is_never_switched_by_the_module_plane() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("clone");
        let folder = dir.path().join("srv-weaviate");
        std::fs::create_dir_all(root.join("infrastructure")).unwrap();
        std::fs::create_dir_all(&folder).unwrap();
        std::fs::write(folder.join("classifications.db"), "x").unwrap();
        // Control: without the bind layout this shape DOES switch to podman.
        assert_eq!(
            detect_with_fake_podman(&root, "someone_elses_ollama", "vco_weaviate_data")
                .map(|(rt, _)| rt),
            Ok("podman".to_string())
        );
        std::fs::write(
            root.join("infrastructure").join(".env"),
            format!(
                "VCT_WEAVIATE_DATA_SOURCE={}\nVCT_WEAVIATE_VOLUME_NAME=\n",
                folder.display()
            ),
        )
        .unwrap();
        let err = detect_with_fake_podman(&root, "someone_elses_ollama", "vco_weaviate_data")
            .expect_err("a bind-mount layout keeps the record");
        // Python's bind decline wording (runtime_reconcile_messages.toml):
        // the folder, not "SEPARATE named volumes", is why it did not switch.
        assert!(err.contains("(not switched: "), "{err}");
        assert!(err.contains("bind-mounted folder"), "{err}");
    }

    /// R11 L2 (i)/(ii), through the real client: Weaviate's data is a host
    /// folder and the stale docker record is not installed. podman RUNNING
    /// VCO's containers → the stack lives there: driven. podman holding them
    /// STOPPED → data under both: refused with Python's reason why.
    #[cfg(unix)]
    #[test]
    #[serial_test::serial]
    fn vco_containers_under_the_other_runtime_outrank_the_bind_folder() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("clone");
        let folder = dir.path().join("srv-weaviate");
        std::fs::create_dir_all(root.join("infrastructure")).unwrap();
        std::fs::create_dir_all(&folder).unwrap();
        std::fs::write(folder.join("classifications.db"), "x").unwrap();
        std::fs::write(
            root.join("infrastructure").join(".env"),
            format!("VCT_WEAVIATE_DATA_SOURCE={}\n", folder.display()),
        )
        .unwrap();
        assert_eq!(
            detect_with_fake_podman_running(
                &root,
                "vco_weaviate",
                "vco_weaviate",
                "someone_elses",
                super::super::runtime_verdict::Mode::ReadOnly,
            )
            .map(|(rt, _)| rt),
            Ok("podman".to_string()),
            "running VCO containers are where the stack lives"
        );
        let err = detect_with_fake_podman_running(
            &root,
            "vco_weaviate",
            "someone_elses",
            "someone_elses",
            super::super::runtime_verdict::Mode::ReadOnly,
        )
        .expect_err("stopped VCO containers beside the folder are data under both");
        assert!(err.contains("(not switched: "), "{err}");
        // The shared data-under-both wording beside a bind folder (R11 L2):
        // either runtime could serve it.
        assert!(err.contains("either runtime could serve"), "{err}");
    }

    /// R11 L3 + R12 M1, through the real client: EVERY service's data is a
    /// non-empty host folder and the stale docker record is not installed;
    /// podman answers holding nothing of VCO's. READ-ONLY (the module
    /// plane's mode) needs positive evidence that podman serves VCO and
    /// "nothing found anywhere" is not it — refused with the `no_data`
    /// wording (the flipped fixture row pins this same shape). INSTALL may
    /// still re-record podman: a switch strands no named volume.
    #[cfg(unix)]
    #[test]
    #[serial_test::serial]
    fn every_service_in_a_folder_switches_the_module_plane() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("clone");
        std::fs::create_dir_all(root.join("infrastructure")).unwrap();
        let mut env_text = String::new();
        for (key, name) in [
            ("VCT_WEAVIATE_DATA_SOURCE", "w"),
            ("VCT_OLLAMA_DATA_SOURCE", "o"),
        ] {
            let folder = dir.path().join(name);
            std::fs::create_dir_all(&folder).unwrap();
            std::fs::write(folder.join("blob"), "x").unwrap();
            env_text += &format!("{}={}\n", key, folder.display());
        }
        std::fs::write(root.join("infrastructure").join(".env"), &env_text).unwrap();
        assert!(
            detect_with_fake_podman(&root, "someone_elses", "someone_elses").is_err(),
            "control: the code_embed cache is still a named volume"
        );
        let code_folder = dir.path().join("c");
        std::fs::create_dir_all(&code_folder).unwrap();
        std::fs::write(code_folder.join("blob"), "x").unwrap();
        std::fs::write(
            root.join("infrastructure").join(".env"),
            format!(
                "{env_text}VCT_CODE_EMBED_CACHE_SOURCE={}\n",
                code_folder.display()
            ),
        )
        .unwrap();
        let err = detect_with_fake_podman(&root, "someone_elses", "someone_elses")
            .expect_err("read-only needs positive evidence, not 'nothing anywhere'");
        assert!(err.contains("(not switched: "), "{err}");
        assert!(
            err.contains("holds none of VCO's containers or volumes"),
            "{err}"
        );
        // Install re-records: nothing is stranded, so the record is answered
        // with podman (R11 L3's original rule, now install-only).
        assert_eq!(
            detect_with_fake_podman_running(
                &root,
                "someone_elses",
                "someone_elses",
                "someone_elses",
                super::super::runtime_verdict::Mode::Install,
            )
            .map(|(rt, _)| rt),
            Ok("podman".to_string())
        );
    }

    /// R10 J8, through the real client: the install adopted a volume
    /// named `ollama` (`VCT_OLLAMA_VOLUME_NAME=ollama`); podman — the runtime
    /// a stale docker record would switch TO — has an unrelated `ollama` of
    /// its own (no VCO container, not labelled by VCO's compose project).
    /// Before R10 the name alone switched the module plane and the hub to
    /// podman; now it is not evidence, so the record's refusal stands.
    #[cfg(unix)]
    #[test]
    #[serial_test::serial]
    fn a_user_named_volume_alone_never_switches_the_module_plane() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join("clone");
        std::fs::create_dir_all(root.join("infrastructure")).unwrap();
        std::fs::write(
            root.join("infrastructure").join(".env"),
            "VCT_OLLAMA_VOLUME_NAME=ollama\n",
        )
        .unwrap();
        let err = detect_with_fake_podman(&root, "someone_elses_ollama", "ollama")
            .expect_err("an uncorroborated user-picked name is not VCO's data");
        assert!(err.contains("(not switched: "), "{err}");
        assert!(
            err.contains("holds none of VCO's containers or volumes"),
            "{err}"
        );
    }

    /// R10 J6, through the real client: the decline's rendered wording rides
    /// Python's refusal verbatim — the Rust renderer that used to rebuild it
    /// is retired with the other mirrors.
    #[cfg(unix)]
    #[test]
    #[serial_test::serial]
    fn a_declined_stale_record_says_why_in_the_refusal() {
        let root = tempfile::tempdir().unwrap();
        let got =
            detect_with_fake_podman(root.path(), "someone_elses_ollama", "someone_elses_data");
        let err = got.expect_err("a stale record with no data under podman is refused");
        assert!(
            err.contains("(not switched: "),
            "the refusal must say why it did not switch: {err}"
        );
        assert!(
            err.contains("holds none of VCO's containers or volumes"),
            "{err}"
        );
        assert!(err.contains("VCO will NOT drive it"), "{err}");
    }

    /// v0.2.97 owner ruling "Honour the pin": an object that only the OTHER
    /// runtime owns is refused, naming both runtimes, what chose the runtime,
    /// and both fixes; the chosen runtime owning it (or nobody owning it)
    /// passes through.
    #[test]
    fn ownership_guard_refuses_only_when_the_other_runtime_owns_it() {
        let env = check_runtime_owns(
            "migrate",
            "volume `weaviate_data`",
            "docker",
            Some(RuntimePinSource::EnvOverride),
            false,
            true,
        )
        .unwrap_err();
        for needle in [
            "refusing to migrate volume `weaviate_data`",
            "exists only under podman",
            "VCT_CONTAINER_RUNTIME=docker pins VCO to docker",
            "unset VCT_CONTAINER_RUNTIME (or set VCT_CONTAINER_RUNTIME=podman)",
            "first move the data from podman into docker",
        ] {
            assert!(env.contains(needle), "{needle:?} missing from {env:?}");
        }
        // R7b F8: every remedy is one the user can follow — the pin is read
        // when the launcher STARTS, so each one goes through quit + relaunch
        // and says where the variable must be set; "set it and retry" is gone.
        let recorded = check_runtime_owns(
            "inspect",
            "x",
            "podman",
            Some(RuntimePinSource::RuntimeTxt),
            false,
            true,
        )
        .unwrap_err();
        let auto = check_runtime_owns("inspect", "x", "podman", None, false, true).unwrap_err();
        for refusal in [&env, &recorded, &auto] {
            for needle in [
                "quit the launcher",
                "in the environment the launcher starts from",
                "then relaunch it",
            ] {
                assert!(
                    refusal.contains(needle),
                    "{needle:?} missing from {refusal:?}"
                );
            }
            assert!(
                !refusal.contains("and retry,"),
                "an unfollowable remedy: {refusal}"
            );
        }
        // The record case names the FILE to edit, as an absolute path.
        let record_file = crate::orchestrator_manifest::orchestrator_install_root()
            .expect("tests run from inside the clone")
            .join("state")
            .join("install")
            .join("runtime.txt");
        assert!(
            recorded.contains(&format!("write `docker` into {}", record_file.display())),
            "{recorded}"
        );
        assert!(
            recorded.contains("set VCT_CONTAINER_RUNTIME=docker"),
            "{recorded}"
        );
        assert!(auto.contains("auto-detected"), "{auto}");

        assert!(check_runtime_owns("migrate", "x", "docker", None, true, true).is_ok());
        assert!(check_runtime_owns("migrate", "x", "docker", None, true, false).is_ok());
        assert!(check_runtime_owns("migrate", "x", "docker", None, false, false).is_ok());
        assert_eq!(other_runtime("podman"), "docker");
        assert_eq!(other_runtime("docker"), "podman");
    }

    /// The host-independent half of the live probe below, on EVERY host
    /// (v0.2.112): a name that resolves to no program is never "responsive".
    /// It used to share a test with a host-dependent half that could not be
    /// told apart from it in the report.
    #[tokio::test]
    async fn runtime_daemon_responsive_is_false_for_a_binary_that_does_not_exist() {
        assert!(!runtime_daemon_responsive("definitely-not-a-container-runtime-binary").await);
    }

    /// OPT-IN (v0.2.112). A LIVE host probe: with a WORKING runtime on PATH
    /// the detector names it. It used to run by default and to accept every
    /// refusal that happened to match three substrings — on a host with a
    /// runtime installed but not running (Docker Desktop stopped, the normal
    /// Windows state) the product correctly refuses with Python's own text
    /// ("<runtime> is installed but not usable (…)"), which matched none of
    /// them, and the test went red for a correct answer. A default suite
    /// must not depend on host state, so the probe is `#[ignore]`d and
    /// STRICT when opted in: any refusal fails and is shown verbatim.
    #[ignore = "live host probe: needs a WORKING container runtime on PATH (podman, or docker with the daemon answering `info`) and the checkout venv. Run: cargo test -p vct-launcher-core --lib -- --ignored v0254_detect_container_runtime_live_probe"]
    #[tokio::test]
    async fn v0254_detect_container_runtime_live_probe() {
        assert!(!runtime_daemon_responsive("definitely-not-a-container-runtime-binary").await);
        match detect_container_runtime(None).await {
            Ok(rt) => assert!(rt == "podman" || rt == "docker", "unexpected runtime {rt}"),
            Err(msg) => panic!(
                "opt-in live probe: this host has no USABLE container runtime, or the \
                 interpreter ladder found no venv (detection refused: {msg})"
            ),
        }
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

    /// v0.2.112: the env a `tokio::process::Command` carries, as
    /// "KEY=VALUE" strings. The ONE way these tests look at a `Command`'s
    /// environment: std's `Debug` for `Command` prints the altered env vars
    /// on Unix and ONLY the program and args on Windows ("The debug
    /// implementation is platform-specific"), so the `format!("{:?}", cmd)`
    /// these tests used made four of them fail there.
    fn command_has_arg(cmd: &tokio::process::Command, needle: &str) -> bool {
        cmd.as_std().get_args().any(|a| a == needle)
    }

    fn command_env(cmd: &tokio::process::Command) -> Vec<String> {
        cmd.as_std()
            .get_envs()
            .map(|(k, v)| match v {
                Some(v) => format!("{}={}", k.to_string_lossy(), v.to_string_lossy()),
                None => format!("{}=<removed>", k.to_string_lossy()),
            })
            .collect()
    }

    /// True iff `key` is set on `cmd` to exactly `value`.
    fn command_env_is(cmd: &tokio::process::Command, key: &str, value: &std::path::Path) -> bool {
        cmd.as_std()
            .get_envs()
            .any(|(k, v)| k == key && v == Some(value.as_os_str()))
    }

    // ─── v0.2.47 → v0.2.49: PerPullAuth runtime dispatch ────────────
    //
    // v0.2.47 injected `--authfile <path>` as an argv flag. Tests asserted
    // on `format!("{:?}", cmd).contains("--authfile")` only. v0.2.49 fixed
    // the podman-authfile-flag-position bug (latent for 3 releases) by
    // switching to `REGISTRY_AUTH_FILE` env var, which is position-
    // independent. Updated assertions below check the env-var shape.

    /// v0.2.49 regression test: podman branch → `REGISTRY_AUTH_FILE` env
    /// var present, no `--authfile` argv flag.
    #[test]
    fn per_pull_auth_apply_to_podman_uses_registry_auth_file_env() {
        let guard = build_per_pull_authfile("ghcr.io", "bot", "tok", "podman")
            .expect("build podman authfile");
        let mut cmd = tokio::process::Command::new("podman");
        guard.apply_to(&mut cmd, "podman");
        let env = command_env(&cmd);
        assert!(
            env.iter().any(|kv| kv.starts_with("REGISTRY_AUTH_FILE=")),
            "podman branch must include REGISTRY_AUTH_FILE env var, got: {:?}",
            env
        );
        // And it points at the guard's own file.
        assert!(command_env_is(
            &cmd,
            "REGISTRY_AUTH_FILE",
            guard.path().expect("podman guard exposes path()")
        ));
        assert!(
            !command_has_arg(&cmd, "--authfile"),
            "podman branch must NOT add --authfile to argv (would mis-position \
             on podman 4.x), got: {:?}",
            cmd.as_std().get_args().collect::<Vec<_>>()
        );
        // path() still returns Some for podman-shape guards.
        assert!(guard.path().is_some(), "podman guard exposes path()");
    }

    /// v0.2.49 regression test: docker runtime → `DOCKER_CONFIG` env
    /// var present, no `--authfile` argv flag.
    #[test]
    fn per_pull_auth_apply_to_docker_uses_docker_config_env() {
        let guard = build_per_pull_authfile("ghcr.io", "bot", "tok", "docker")
            .expect("build docker authfile");
        let mut cmd = tokio::process::Command::new("docker");
        guard.apply_to(&mut cmd, "docker");
        assert!(
            !command_has_arg(&cmd, "--authfile"),
            "docker branch must NOT include --authfile, got: {:?}",
            cmd.as_std().get_args().collect::<Vec<_>>()
        );
        let env = command_env(&cmd);
        assert!(
            env.iter().any(|kv| kv.starts_with("DOCKER_CONFIG=")),
            "docker branch must include DOCKER_CONFIG env var, got: {:?}",
            env
        );
        assert!(command_env_is(
            &cmd,
            "DOCKER_CONFIG",
            guard
                .docker_config_dir()
                .expect("docker guard exposes its dir")
        ));
        // path() returns None for docker-shape guards.
        assert!(
            guard.path().is_none(),
            "docker guard does not expose a single file path"
        );
    }

    /// Built-for-podman guard applied to a docker runtime still uses
    /// `REGISTRY_AUTH_FILE` (the `(Podman, _)` match arm is runtime-
    /// agnostic, by design). Callers SHOULD build runtime-correct
    /// guards up front; this is the conservative fallback.
    #[test]
    fn per_pull_auth_podman_guard_uses_env_var_even_against_docker() {
        let guard = build_per_pull_authfile("ghcr.io", "bot", "tok", "podman")
            .expect("build podman authfile");
        let mut cmd = tokio::process::Command::new("docker");
        guard.apply_to(&mut cmd, "docker");
        let env = command_env(&cmd);
        assert!(
            env.iter().any(|kv| kv.starts_with("REGISTRY_AUTH_FILE=")),
            "Podman-shape guard always uses REGISTRY_AUTH_FILE regardless of \
             runtime, got: {:?}",
            env
        );
        assert!(
            !command_has_arg(&cmd, "--authfile"),
            "v0.2.49 fix: no --authfile in argv even on the fallback path, \
             got: {:?}",
            cmd.as_std().get_args().collect::<Vec<_>>()
        );
    }

    /// v0.2.49 regression test (live podman): verify
    /// `REGISTRY_AUTH_FILE=X podman --version` is accepted by the real
    /// podman binary's CLI parser. The original v0.2.47 bug shape
    /// (`podman --authfile X --version`) would have failed with "Error:
    /// unknown flag: --authfile" — this test exercises the parser
    /// end-to-end with the env-var shape to prevent that class of
    /// regression. Skipped (clean return) on hosts without a podman
    /// binary on PATH.
    #[test]
    fn per_pull_auth_podman_env_var_accepted_by_live_podman() {
        let Ok(probe) = std::process::Command::new("which").arg("podman").output() else {
            return;
        };
        if !probe.status.success() {
            return;
        }
        let guard = build_per_pull_authfile("ghcr.io", "bot", "tok", "podman")
            .expect("build podman authfile");
        let path = guard
            .path()
            .expect("podman guard exposes path()")
            .to_owned();
        let output = std::process::Command::new("podman")
            .env("REGISTRY_AUTH_FILE", &path)
            .arg("--version")
            .output()
            .expect("spawn podman --version");
        assert!(
            output.status.success(),
            "podman --version with REGISTRY_AUTH_FILE set must succeed, \
             stderr={}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(
            String::from_utf8_lossy(&output.stdout).starts_with("podman version "),
            "expected podman version banner"
        );
    }

    #[test]
    fn build_per_pull_authfile_docker_writes_config_json() {
        let guard = build_per_pull_authfile("ghcr.io", "bot", "tok", "docker")
            .expect("build docker authfile");
        // We can't read the contents through PerPullAuth's public API
        // (intentionally — credential material), so the proof is the
        // directory the guard points a `docker` command at: it must hold
        // the `config.json` the name of this test promises (read through the
        // docker-shape accessor, never by rebuilding its path here).
        let mut cmd = tokio::process::Command::new("docker");
        guard.apply_to(&mut cmd, "docker");
        let dir = guard
            .docker_config_dir()
            .expect("docker-shape guard exposes its config dir");
        assert!(
            command_env_is(&cmd, "DOCKER_CONFIG", dir),
            "apply_to must point DOCKER_CONFIG at the guard's own dir, got: {:?}",
            command_env(&cmd)
        );
        let config = dir.join("config.json");
        assert!(
            config.is_file(),
            "the docker-shape guard must write {}, dir listing: {:?}",
            config.display(),
            std::fs::read_dir(dir)
                .map(|rd| rd
                    .filter_map(|e| e.ok())
                    .map(|e| e.file_name())
                    .collect::<Vec<_>>())
                .unwrap_or_default()
        );
    }

    /// Pin the de-dup sentinel. Both downstream call sites that
    /// re-export this module's helpers via `pub use` will see this
    /// exact byte sequence — proves the helpers have a single source
    /// of truth instead of two structurally-identical copies.
    #[test]
    fn dedup_sentinel_pins_single_source_of_truth() {
        assert_eq!(
            DEDUP_SENTINEL,
            "vct-launcher-core::services::container_runtime::v0.2.47"
        );
    }

    // ─── v0.2.49: pull-token gateway HTTP core ─────────────────────────

    /// v0.2.49: empty endpoint string → substituted with the default
    /// const. Mirrors the launcher's pre-v0.2.49
    /// `installer_engine::resolve_pull_token_endpoint` test.
    #[test]
    fn v0249_resolve_pull_token_endpoint_empty_string_substitutes_default() {
        assert_eq!(
            resolve_pull_token_endpoint(""),
            RL_ARTIFACT_URL_DEFAULT_ENDPOINT
        );
    }

    /// v0.2.49: known placeholder shapes are substituted; legitimate
    /// URLs pass through verbatim. Exercises the full
    /// `is_pull_token_placeholder` family the launcher v0.2.45 V45-D +
    /// v0.2.42 W8 / P3-P1-1 chain hardened against.
    #[test]
    fn v0249_resolve_pull_token_endpoint_placeholder_family_substituted() {
        for placeholder in [
            "https://example/pull-token",
            "https://example.com/x",
            "https://example.invalid/x",
            "https://placeholder.supabase.co/x",
            "https://Placeholder.supabase.co/x",
            "https://foo.placeholder/x",
        ] {
            assert_eq!(
                resolve_pull_token_endpoint(placeholder),
                RL_ARTIFACT_URL_DEFAULT_ENDPOINT,
                "placeholder {} must be substituted",
                placeholder
            );
        }
    }

    /// v0.2.49: legitimate user-controlled URL passes through.
    #[test]
    fn v0249_resolve_pull_token_endpoint_legit_url_passes_through() {
        let real = "https://abc123.supabase.co/functions/v1/rl-artifact-url";
        assert_eq!(resolve_pull_token_endpoint(real), real);
        let staging = "https://staging.example.com/x";
        assert_eq!(resolve_pull_token_endpoint(staging), staging);
    }

    /// v0.2.49: `format_pull_token_error` maps the 401 license_invalid
    /// code into a user-actionable message. Pins one branch of the
    /// matcher; the full matrix lives in the launcher's
    /// `installer_engine::tests` which now exercises the same shared
    /// helper via re-export.
    #[test]
    fn v0249_format_pull_token_error_401_license_invalid() {
        let body = serde_json::json!({ "error": "license_invalid" });
        let msg = format_pull_token_error(401, &body);
        assert!(
            msg.contains("license key is invalid"),
            "expected license-invalid message, got: {}",
            msg
        );
    }

    /// v0.2.49: `format_pull_token_error` covers a generic 5xx with an
    /// "unavailable / try again" message.
    #[test]
    fn v0249_format_pull_token_error_500_generic() {
        let body = serde_json::json!({ "error": "internal", "detail": "db down" });
        let msg = format_pull_token_error(500, &body);
        assert!(
            msg.contains("temporarily unavailable") || msg.contains("Try again"),
            "expected unavailable / try-again message, got: {}",
            msg
        );
    }

    /// v0.2.49: `PullTokenResponse` deserialises the canonical JSON
    /// shape the launcher's installer_engine produced pre-v0.2.49. Pins
    /// wire compat across the move.
    #[test]
    fn v0249_pull_token_response_deserialises_v_canonical_shape() {
        let raw = r#"{
            "pull_token": "ghp_abcdef",
            "username": "vct-bot-rl",
            "expires_in_s": 900,
            "tag": "0.2.8-cuda"
        }"#;
        let parsed: PullTokenResponse = serde_json::from_str(raw).expect("parse");
        assert_eq!(parsed.pull_token, "ghp_abcdef");
        assert_eq!(parsed.username.as_deref(), Some("vct-bot-rl"));
        assert_eq!(parsed.expires_in_s, 900);
        assert_eq!(parsed.tag.as_deref(), Some("0.2.8-cuda"));
    }

    /// v0.2.49: `PullTokenResponse` tolerates missing optional fields
    /// (forward-compat with pre-v0.2.36 server shape that omitted
    /// `username` + pre-v0.2.46 shape that omitted `tag`).
    #[test]
    fn v0249_pull_token_response_optional_fields_default() {
        let raw = r#"{ "pull_token": "tok" }"#;
        let parsed: PullTokenResponse = serde_json::from_str(raw).expect("parse minimal");
        assert_eq!(parsed.pull_token, "tok");
        assert!(parsed.username.is_none());
        assert_eq!(parsed.expires_in_s, 0);
        assert!(parsed.tag.is_none());
    }

    /// v0.2.49 wire-contract: `request_pull_token_http` is reachable
    /// from this module's public API. A future refactor that renames
    /// the function or changes its arity would break the assignment.
    /// Type-level check only; never invoked.
    #[allow(dead_code)]
    fn _v0249_request_pull_token_http_signature_check() {
        async fn _typecheck(
            c: &crate::manifest::ContainerInstallBlock,
            l: Option<&str>,
            k: &str,
            h: &str,
        ) -> Result<PullTokenResponse, String> {
            request_pull_token_http(c, l, k, h).await
        }
        let _ = _typecheck;
    }

    /// v0.2.49 wire-contract: `pre_pull_with_auth_for_start` is
    /// reachable from this module's public API. Paired with the
    /// hub-side test that asserts the same symbol is reachable from
    /// the hub crate.
    #[allow(dead_code)]
    fn _v0249_pre_pull_with_auth_for_start_signature_check() {
        async fn _typecheck(
            m: &crate::manifest::ModuleManifest,
            r: &str,
            i: &str,
        ) -> Result<(), String> {
            pre_pull_with_auth_for_start(m, r, i).await
        }
        let _ = _typecheck;
    }

    // ─── v0.2.49 Stream A: global container helpers ──────────────────────

    /// Trailing `-{project_slug}` is stripped.
    #[test]
    fn v0249_resolve_global_container_name_strips_trailing_project_slug() {
        let result =
            resolve_global_container_name("vct-rl-reranker-{project_slug}", "vct-rl-reranker")
                .expect("resolve");
        assert_eq!(result, "vct-rl-reranker");
    }

    /// Trailing `_{project_slug}` is also stripped (underscore variant).
    #[test]
    fn v0249_resolve_global_container_name_strips_underscore_variant() {
        let result = resolve_global_container_name("my_module_{project_slug}", "my-module")
            .expect("resolve");
        assert_eq!(result, "my_module");
    }

    /// Template without `{project_slug}` passes through unchanged.
    #[test]
    fn v0249_resolve_global_container_name_idempotent_on_bare_name() {
        let result =
            resolve_global_container_name("vct-rl-reranker", "vct-rl-reranker").expect("resolve");
        assert_eq!(result, "vct-rl-reranker");
    }

    /// `{project_slug}` in non-trailing position is rejected — the
    /// resolver refuses to silently mangle the name.
    #[test]
    fn v0249_resolve_global_container_name_rejects_non_trailing_placeholder() {
        let result =
            resolve_global_container_name("prefix-{project_slug}-suffix", "vct-rl-reranker");
        assert!(result.is_err());
    }

    /// Unresolved non-`{project_slug}` placeholders are rejected.
    ///
    /// NOTE: this asserts the contract of the LOW-LEVEL resolver in
    /// isolation — by the time a template reaches
    /// `resolve_global_container_name`, the `{module_id}` token has
    /// ALREADY been substituted upstream by
    /// `RuntimeBlock::resolve_container_name_template`. A `{module_id}`
    /// that still survives at this layer therefore genuinely is a bug
    /// (a caller that bypassed the template resolver), so rejecting it
    /// is correct. The end-to-end happy path is covered by
    /// `v0259_global_container_name_resolves_module_id_token_end_to_end`
    /// below.
    #[test]
    fn v0249_resolve_global_container_name_rejects_unresolved_placeholders() {
        let result = resolve_global_container_name("name-{module_id}", "vct-rl-reranker");
        assert!(result.is_err());
    }

    /// v0.2.59 regression: the canonical global-singleton template
    /// `container_name_template: "{module_id}"` — the exact form shipped
    /// by vct-rl-reranker v0.2.10's `vct-module.json` — must resolve to
    /// the bare module id END-TO-END (template resolver → global name
    /// resolver), not be rejected as an "unresolved placeholder".
    ///
    /// This is the bug the 2026-06-09 "global-singleton bidirectionally
    /// verified" paper audit missed: every prior test used the
    /// per-project-suffix form `"vct-rl-reranker-{project_slug}"`, so the
    /// `"{module_id}"` form the real manifest ships was never exercised.
    /// The install failed at container-start with
    /// `container_name_template '{module_id}' has unresolved placeholders`.
    #[test]
    fn v0259_global_container_name_resolves_module_id_token_end_to_end() {
        let manifest = make_rl_manifest_global_for_test();
        let mut runtime = manifest.runtime.clone();
        // Use the REAL shipped template, not the test factory's
        // `-{project_slug}` form.
        runtime.container_name_template = Some("{module_id}".into());

        let template = runtime.resolve_container_name_template("vct-rl-reranker");
        // Template resolver substitutes {module_id} at the choke-point.
        assert_eq!(template, "vct-rl-reranker");

        // Downstream global resolver now sees a clean bare name.
        let resolved =
            resolve_global_container_name(&template, "vct-rl-reranker").expect("must resolve");
        assert_eq!(resolved, "vct-rl-reranker");
    }

    /// `rl_placeholders_global` substitutes `"global"` for `{project_slug}`.
    /// Asserts the port against the canonical `GLOBAL_RL_PORT` const (v0.2.65
    /// Track B Item 4) so a future change to the const can't silently drift
    /// from this fixture — the test follows the source of truth.
    #[test]
    fn v0249_rl_placeholders_global_uses_fixed_slug() {
        let placeholders = rl_placeholders_global(GLOBAL_RL_PORT);
        assert_eq!(
            placeholders.get("{project_slug}").map(|s| s.as_str()),
            Some("global")
        );
        assert_eq!(
            placeholders.get("{RL_SERVER_PORT}").map(|s| s.as_str()),
            Some(GLOBAL_RL_PORT.to_string().as_str())
        );
        // Pin the value too so an accidental const change is caught loudly
        // (the image's own listen port is locked to it by
        // `rl_global_port_contract`).
        assert_eq!(GLOBAL_RL_PORT, 11450);
    }

    /// `build_podman_run_args_global` rejects non-container runtime types
    /// — mirrors the per-project builder's contract.
    #[test]
    fn v0249_build_podman_run_args_global_rejects_cli_runtime() {
        let mut manifest = make_rl_manifest_global_for_test();
        manifest.runtime.r#type = "cli".into();
        let ctx = crate::manifest::PlaceholderCtx::new("vct-rl-reranker");
        let result = build_podman_run_args_global(
            &manifest,
            &ctx,
            11443,
            "vct-rl-reranker",
            "img",
            "podman",
            None,
            &[],
        );
        assert!(result.is_err());
    }

    /// `build_podman_run_args_global` produces a `podman run` argv that
    /// includes the bare container name (no slug suffix) and the
    /// expected `-d` + `--name` flags.
    #[test]
    fn v0249_build_podman_run_args_global_uses_bare_container_name() {
        let manifest = make_rl_manifest_global_for_test();
        let ctx = crate::manifest::PlaceholderCtx::new("vct-rl-reranker");
        let args = build_podman_run_args_global(
            &manifest,
            &ctx,
            11443,
            "vct-rl-reranker",
            "ghcr.io/x/y:0.2.10",
            "podman",
            None,
            &[],
        )
        .expect("build");
        assert_eq!(args[0], "run");
        assert_eq!(args[1], "-d");
        assert_eq!(args[2], "--name");
        assert_eq!(args[3], "vct-rl-reranker");
        // Image lives somewhere in the argv (after env flags).
        assert!(args.iter().any(|a| a == "ghcr.io/x/y:0.2.10"));
    }

    /// Local fixture: minimal RL-shaped manifest with
    /// `install.scope = global` for the v0.2.49 Stream A tests above.
    fn make_rl_manifest_global_for_test() -> crate::manifest::ModuleManifest {
        use crate::manifest::{
            Compatibility, ContainerInstallBlock, InstallBlock, InstallMethod, InstallScope,
            LicenseBlock, ModuleCategory, ModuleManifest, Requirements, RuntimeBlock,
        };
        use std::collections::HashMap;

        let mut env_fixed = HashMap::new();
        env_fixed.insert("RL_SERVER_PORT".into(), "11443".into());

        ModuleManifest {
            manifest_version: 1,
            id: "vct-rl-reranker".into(),
            name: "RL Reranker".into(),
            version: "0.2.10".into(),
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
                r#ref: Some("0.2.10".into()),
                install_dir: "{VCT_MODULES}/vct-rl-reranker".into(),
                post_install: vec![],
                container: Some(ContainerInstallBlock {
                    image: "ghcr.io/hotak92/vct-rl-reranker".into(),
                    tag_from_version: true,
                    registry: Some("ghcr.io".into()),
                    pull_token_endpoint: "https://example.invalid/x".into(),
                    pull_token_method: "POST".into(),
                    rotate_weights: false,
                    rotate_weights_endpoint: None,
                    build_context: None,
                    dockerfile: None,
                }),
                scope: InstallScope::Global,
            },
            secrets: vec![],
            settings: vec![],
            runtime: RuntimeBlock {
                r#type: "container".into(),
                command: "python".into(),
                args: vec!["-m".into(), "rl_server.rl_server".into()],
                platform_command: HashMap::new(),
                cwd: None,
                env_from_secrets: vec![],
                env_from_settings: vec![],
                env_fixed,
                env_derived: HashMap::new(),
                health_check: None,
                ports: vec![],
                volumes: vec![],
                container_name_template: Some("vct-rl-reranker-{project_slug}".into()),
                image_ref: None,
                auto_restart: false,
                gpu_image_variants: None,
                image_user: None,
                log_file: None,
                log_path_template: None,
                min_gpu_vram_gb: None,
                gpu_optional: true,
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

    // ─── V52-D.1 manifest-runtime-pathological detection ─────────────

    #[test]
    fn v0252_d1_pathological_runtime_command_podman_detected() {
        // The empirical v0.2.9 manifest: `runtime.command = "podman"`
        // with `runtime.args = ["run", "--rm", "-p", "11450:11450", "{module_image}"]`.
        // Both indicators present.
        assert!(is_runtime_pathological(
            "podman",
            &[
                "run".into(),
                "--rm".into(),
                "-p".into(),
                "11450:11450".into(),
                "{module_image}".into(),
            ],
            Some("vct-rl-reranker"),
        ));
    }

    #[test]
    fn v0252_d1_pathological_runtime_command_docker_detected() {
        assert!(is_runtime_pathological(
            "docker",
            &["run".into(), "{module_image}".into()],
            Some("evil-module"),
        ));
    }

    #[test]
    fn v0252_d1_pathological_runtime_command_podman_with_whitespace_detected() {
        // Authoring slip: trailing whitespace in command field.
        assert!(is_runtime_pathological(
            "  podman  ",
            &["run".into()],
            Some("vct-rl-reranker"),
        ));
    }

    #[test]
    fn v0252_d1_pathological_runtime_unsub_module_image_in_args_detected() {
        // Even if command is "python" (not a runtime binary), the
        // presence of {module_image} in args means the manifest author
        // copy-pasted the wrong substitution context.
        assert!(is_runtime_pathological(
            "python",
            &["-m".into(), "rl_server".into(), "{module_image}".into()],
            Some("vct-rl-reranker"),
        ));
    }

    #[test]
    fn v0252_d1_pathological_runtime_shell_without_dash_c_detected() {
        // `sh` with no `-c` arg → would exit immediately under
        // detached mode. Likely an authoring mistake.
        assert!(is_runtime_pathological(
            "sh",
            &["echo".into(), "hello".into()],
            Some("dodgy-module"),
        ));
        assert!(is_runtime_pathological("bash", &[], Some("dodgy-module"),));
    }

    #[test]
    fn v0252_d1_pathological_runtime_shell_with_dash_c_allowed() {
        // Legit `sh -c "..."` invocation passes (the -c arg signals
        // intent).
        assert!(!is_runtime_pathological(
            "sh",
            &["-c".into(), "python -m rl_server".into()],
            Some("ok-module"),
        ));
        assert!(!is_runtime_pathological(
            "bash",
            &["-c".into(), "exec /app/start.sh".into()],
            Some("ok-module"),
        ));
    }

    #[test]
    fn v0252_d1_pathological_runtime_legit_command_passes() {
        // The canonical legit shape: `python -m <module>` with no
        // {module_image} placeholder. Must NOT be flagged.
        assert!(!is_runtime_pathological(
            "python",
            &["-m".into(), "rl_server.rl_server".into()],
            Some("vct-rl-reranker"),
        ));
        assert!(!is_runtime_pathological(
            "node",
            &["server.js".into()],
            Some("some-node-module"),
        ));
        assert!(!is_runtime_pathological(
            "/app/start",
            &[],
            Some("absolute-binary-module"),
        ));
    }

    #[test]
    fn v0252_d1_pathological_runtime_empty_command_passes() {
        // Empty command means "use the image ENTRYPOINT" — this is
        // the v0.2.49 declarative-manifest shape. Not pathological;
        // the empty-command branch in build_podman_run_args handles
        // it separately (skip CMD override). This test pins that
        // `is_runtime_pathological` returns false so we don't double-
        // log the warning.
        assert!(!is_runtime_pathological(
            "",
            &[],
            Some("declarative-module")
        ));
        assert!(!is_runtime_pathological("", &[], None));
    }

    /// End-to-end: a manifest with the pre-v0.2.49 Bug E shape produces
    /// a `podman run` argv with NO CMD override. The image ENTRYPOINT
    /// runs unmolested — same effect as if the broken manifest had
    /// `command: ""`. This is the user-facing fix: stale catalog rows
    /// no longer produce restart-looping containers.
    #[test]
    fn v0252_d1_build_podman_run_args_strips_pathological_cmd_override() {
        let mut manifest = make_manifest(true, true);
        // Inject the empirical v0.2.9 broken shape.
        manifest.runtime.command = "podman".into();
        manifest.runtime.args = vec![
            "run".into(),
            "--rm".into(),
            "-p".into(),
            "11450:11450".into(),
            "{module_image}".into(),
        ];
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "vct-rl-reranker-acme-corp",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.9",
            "podman",
            None,
        )
        .expect("build args");
        // The positional image arg is the LAST element — no CMD
        // override appended after it.
        assert_eq!(
            args.last().map(String::as_str),
            Some("ghcr.io/hotak92/vct-rl-reranker:0.2.9"),
            "build_podman_run_args must NOT append the pathological CMD; \
             expected image as last arg, got args={:?}",
            args,
        );
        // Defensive: no element contains "{module_image}" — the
        // launcher must not pass the unsubstituted placeholder to
        // podman.
        assert!(
            args.iter().all(|a| !a.contains("{module_image}")),
            "no arg may carry an unsubstituted {{module_image}} placeholder; got {:?}",
            args,
        );
    }

    // ─── V52-D.2 reaper unit tests ───────────────────────────────────

    fn snap(name: &str, image: &str, cmd: &str) -> ContainerSnapshot {
        ContainerSnapshot {
            name: name.into(),
            image: image.into(),
            cmd: cmd.into(),
            labels: Default::default(),
        }
    }

    fn claimed_set(names: &[&str]) -> std::collections::HashSet<String> {
        names.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn v0252_d2_classify_broken_cmd_takes_priority() {
        // BrokenCmd verdict should fire even when the container is
        // ALSO orphan / stale-image — operator visibility ranks the
        // worst class first.
        let s = snap(
            "vct-rl-reranker-orchestrator-root",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.9-cuda",
            "podman run --rm -p 11450:11450 {module_image}",
        );
        let claimed = claimed_set(&["vct-rl-reranker-orchestrator-root"]);
        let verdict = classify_container_for_reaper(&s, &claimed, |_| {
            Some("ghcr.io/hotak92/vct-rl-reranker:0.2.9-cuda".to_string())
        });
        assert_eq!(verdict, ReaperVerdict::BrokenCmd);
    }

    #[test]
    fn v0252_d2_classify_orphan_when_not_in_claimed() {
        let s = snap(
            "vct-rl-reranker",
            "ghcr.io/hotak92/vct-rl-reranker:0.1.0",
            "python -m rl_server",
        );
        let claimed = claimed_set(&["vct-rl-reranker-orchestrator-root"]);
        let verdict = classify_container_for_reaper(&s, &claimed, |_| None);
        assert_eq!(verdict, ReaperVerdict::Orphan);
    }

    #[test]
    fn v0252_d2_classify_stale_image_when_tag_differs() {
        let s = snap(
            "vct-rl-reranker-rs-slug",
            "ghcr.io/hotak92/vct-rl-reranker:0.1.0",
            "python -m rl_server",
        );
        let claimed = claimed_set(&["vct-rl-reranker-rs-slug"]);
        let verdict = classify_container_for_reaper(&s, &claimed, |_| {
            Some("ghcr.io/hotak92/vct-rl-reranker:0.2.9-cuda".to_string())
        });
        assert_eq!(verdict, ReaperVerdict::StaleImage);
    }

    #[test]
    fn v0252_d2_classify_healthy_when_matched() {
        let s = snap(
            "vct-rl-reranker-rs-slug",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.9-cuda",
            "python -m rl_server",
        );
        let claimed = claimed_set(&["vct-rl-reranker-rs-slug"]);
        let verdict = classify_container_for_reaper(&s, &claimed, |_| {
            Some("ghcr.io/hotak92/vct-rl-reranker:0.2.9-cuda".to_string())
        });
        assert_eq!(verdict, ReaperVerdict::Healthy);
    }

    #[test]
    fn v0252_d2_classify_healthy_when_expected_unknown() {
        // Claimed + cmd clean + expected_image_for returns None →
        // cannot stale-check. Default to Healthy (we don't reap on
        // unprovable suspicion).
        let s = snap("vct-rl-reranker-rs-slug", "anything:latest", "python");
        let claimed = claimed_set(&["vct-rl-reranker-rs-slug"]);
        let verdict = classify_container_for_reaper(&s, &claimed, |_| None);
        assert_eq!(verdict, ReaperVerdict::Healthy);
    }

    #[test]
    fn v0252_d2_image_refs_equivalent_byte_equal() {
        assert!(image_refs_equivalent(
            "ghcr.io/hotak92/vct-rl-reranker:0.2.9-cuda",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.9-cuda",
        ));
    }

    #[test]
    fn v0252_d2_image_refs_equivalent_tail_match_after_normalisation() {
        // Podman's inspect may strip `docker.io/library/` from short
        // names; the tail-match rule preserves equivalence.
        assert!(image_refs_equivalent(
            "docker.io/library/alpine:3.20",
            "alpine:3.20",
        ));
        assert!(image_refs_equivalent(
            "alpine:3.20",
            "docker.io/library/alpine:3.20"
        ));
    }

    #[test]
    fn v0252_d2_image_refs_equivalent_different_tags_not_equivalent() {
        assert!(!image_refs_equivalent(
            "ghcr.io/hotak92/vct-rl-reranker:0.1.0",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.9-cuda",
        ));
    }

    #[test]
    fn v0252_d2_parse_podman_ps_json_happy_path() {
        // Real-shape sample: 2 containers, 1 broken + 1 healthy.
        let json = r#"[
            {
                "Names": ["vct-rl-reranker-orchestrator-root"],
                "Image": "ghcr.io/hotak92/vct-rl-reranker:0.2.9-cuda",
                "Command": ["podman", "run", "--rm", "-p", "11450:11450", "{module_image}"]
            },
            {
                "Names": ["weaviate_claude"],
                "Image": "semitechnologies/weaviate:1.32",
                "Command": ["/bin/weaviate", "--scheme", "http"]
            }
        ]"#;
        let parsed = parse_podman_ps_json(json).expect("parse");
        assert_eq!(parsed.len(), 2);
        assert_eq!(parsed[0].name, "vct-rl-reranker-orchestrator-root");
        assert!(parsed[0].cmd.contains("{module_image}"));
        assert_eq!(parsed[1].name, "weaviate_claude");
        assert!(!parsed[1].cmd.contains("{module_image}"));
    }

    #[test]
    fn v0252_d2_parse_podman_ps_json_handles_missing_fields() {
        // Containers without Names get skipped (cannot reap by name).
        // Missing Image / Command fields default to empty string.
        let json = r#"[
            {"Names": ["only-name"]},
            {"Image": "no-name:tag"},
            {"Names": [], "Image": "empty-names"}
        ]"#;
        let parsed = parse_podman_ps_json(json).expect("parse");
        assert_eq!(parsed.len(), 1);
        assert_eq!(parsed[0].name, "only-name");
        assert_eq!(parsed[0].image, "");
        assert_eq!(parsed[0].cmd, "");
    }

    #[test]
    fn v0252_d2_parse_podman_ps_json_rejects_malformed() {
        let err = parse_podman_ps_json("not json").expect_err("must fail on malformed");
        assert!(err.contains("parse ps json"));

        // A docker line that is not JSON fails the whole pass (skip, never
        // a partial read that could miss a claimed container).
        let err = parse_podman_ps_json("{\"Names\":\"a\"}\nnot json")
            .expect_err("must fail on a malformed line");
        assert!(err.contains("parse ps json line"));

        let err = parse_podman_ps_json(r#"[1, 2]"#).expect_err("rows must be objects");
        assert!(err.contains("not an object"));
    }

    /// Docker prints one JSON object per line, `Names` and `Command` as
    /// strings and `Labels` as `k=v,...`. Before this was read, every
    /// reaper pass on a Docker host failed with "trailing characters".
    #[test]
    fn parse_ps_json_reads_docker_json_lines() {
        let out = concat!(
            r#"{"Command":"\"python -m rl_server --port 11450\"","Image":"localhost/vco-rl-reranker:0.3.2-cuda","Labels":"io.vibecoded.vct.launcher=607c758d3ee0229f,org.opencontainers.image.licenses=AGPL-3.0-or-later","Names":"vct-rl-reranker","State":"running"}"#,
            "\n",
            r#"{"Command":"\"podman run {module_image}\"","Image":"ghcr.io/hotak92/vct-rl-reranker:0.1.0","Labels":"","Names":"vct-rl-reranker-old,alias-two","State":"exited"}"#,
            "\n",
        );
        let parsed = parse_podman_ps_json(out).expect("docker JSON lines parse");
        assert_eq!(parsed.len(), 2);
        assert_eq!(parsed[0].name, "vct-rl-reranker");
        assert_eq!(parsed[0].image, "localhost/vco-rl-reranker:0.3.2-cuda");
        assert_eq!(parsed[0].cmd, "python -m rl_server --port 11450");
        assert_eq!(
            parsed[0].labels.get("io.vibecoded.vct.launcher").map(String::as_str),
            Some("607c758d3ee0229f")
        );
        // First of several names; the quoted command still shows the
        // broken-manifest marker.
        assert_eq!(parsed[1].name, "vct-rl-reranker-old");
        assert!(parsed[1].cmd.contains("{module_image}"));
    }

    /// A single docker container is one line holding one object: a valid
    /// listing, not a "top-level not an array" error.
    #[test]
    fn parse_ps_json_reads_a_single_docker_line() {
        let parsed = parse_podman_ps_json(r#"{"Names":"only","Image":"img:1"}"#).expect("parse");
        assert_eq!(parsed.len(), 1);
        assert_eq!(parsed[0].name, "only");
        assert_eq!(parsed[0].image, "img:1");
    }

    /// V52-E + V52-D.2 integration: the bare `vct-rl-reranker`
    /// container (image 0.1.0, no DB row) IS an orphan and the
    /// reaper correctly classifies it. Pins the spec's V52-E claim
    /// that V52-D.2's reaper subsumes the standalone V52-E fix.
    #[test]
    fn v0252_d2_v52e_bare_orphan_container_classified_as_orphan() {
        let s = snap(
            "vct-rl-reranker",
            "ghcr.io/hotak92/vct-rl-reranker:0.1.0",
            "python -m rl_server.rl_server",
        );
        // The claimed set contains the per-project variants but NOT
        // the bare `vct-rl-reranker` (it was a manual / pre-v0.2.10
        // leftover).
        let claimed = claimed_set(&[
            "vct-rl-reranker-orchestrator-root",
            "vct-rl-reranker-demoproj1",
            "vct-rl-reranker-demo15",
        ]);
        let verdict = classify_container_for_reaper(&s, &claimed, |_| None);
        assert_eq!(verdict, ReaperVerdict::Orphan);
    }

    /// Sibling test for the GLOBAL builder — same pathology-stripping
    /// behaviour.
    #[test]
    fn v0252_d1_build_podman_run_args_global_strips_pathological_cmd_override() {
        let mut manifest = make_manifest(true, true);
        manifest.runtime.command = "podman".into();
        manifest.runtime.args = vec!["run".into(), "{module_image}".into()];
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args_global(
            &manifest,
            &ctx,
            11443,
            "vct-rl-reranker",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.9",
            "podman",
            None,
            &[],
        )
        .expect("build args global");
        assert_eq!(
            args.last().map(String::as_str),
            Some("ghcr.io/hotak92/vct-rl-reranker:0.2.9"),
            "global builder must also strip pathological CMD; got args={:?}",
            args,
        );
        assert!(args.iter().all(|a| !a.contains("{module_image}")));
    }

    // ─── v0.2.103 Fix 5: runtime.command replaces the image ENTRYPOINT ──

    /// The empirical crash-loop shape: an image with ENTRYPOINT
    /// `python -m rl_server.rl_server` plus a manifest
    /// `command: "python", args: ["-m", "rl_server.rl_server", …]`.
    /// Appending the command as CMD made podman run
    /// `python -m rl_server.rl_server python -m rl_server.rl_server …`
    /// (argparse exit 2). The command must now REPLACE the image's
    /// ENTRYPOINT via `--entrypoint`, with `args` as the CMD — the
    /// invocation is `<command> <args>` exactly once.
    #[test]
    fn v02103_fix5_command_replaces_image_entrypoint_not_appended_as_cmd() {
        let mut manifest = make_manifest(true, true);
        manifest.runtime.command = "python".into();
        manifest.runtime.args = vec![
            "-m".into(),
            "rl_server.rl_server".into(),
            "--port".into(),
            "11450".into(),
        ];
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "vct-rl-reranker-acme-corp",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.10",
            "podman",
            None,
        )
        .expect("build args");
        let image_pos = args
            .iter()
            .position(|a| a == "ghcr.io/hotak92/vct-rl-reranker:0.2.10")
            .expect("image in argv");
        // `--entrypoint python` sits BEFORE the image and is the last
        // flag pair ahead of it.
        assert_eq!(
            args.get(image_pos - 2).map(String::as_str),
            Some("--entrypoint"),
            "command must be passed as --entrypoint before the image; got {:?}",
            args,
        );
        assert_eq!(
            args.get(image_pos - 1).map(String::as_str),
            Some("python"),
            "the --entrypoint value is the command's first word; got {:?}",
            args,
        );
        // After the image: exactly `runtime.args` as CMD — the command
        // word is NOT repeated after the image (the doubled-CMD bug).
        assert_eq!(
            args[image_pos + 1..],
            ["-m", "rl_server.rl_server", "--port", "11450"],
            "CMD after the image must be exactly runtime.args, not the \
             command repeated; got {:?}",
            args,
        );
    }

    /// A multi-word `command` (authors that paste the full invocation
    /// into one string) splits on whitespace: first word is the
    /// `--entrypoint`, the remaining words lead the CMD ahead of
    /// `runtime.args`. Container runtimes exec without a shell, so a
    /// single argv element containing spaces never resolved to an
    /// executable under either the old CMD form or a bare `--entrypoint`.
    #[test]
    fn v02103_fix5_multiword_command_splits_entrypoint_plus_cmd() {
        let mut manifest = make_manifest(true, true);
        manifest.runtime.command = "python -m rl_server.rl_server".into();
        manifest.runtime.args = vec!["--port".into(), "11450".into()];
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "vct-rl-reranker-acme-corp",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.10",
            "podman",
            None,
        )
        .expect("build args");
        let image_pos = args
            .iter()
            .position(|a| a == "ghcr.io/hotak92/vct-rl-reranker:0.2.10")
            .expect("image in argv");
        assert_eq!(
            args.get(image_pos - 2).map(String::as_str),
            Some("--entrypoint")
        );
        assert_eq!(args.get(image_pos - 1).map(String::as_str), Some("python"));
        assert_eq!(
            args[image_pos + 1..],
            ["-m", "rl_server.rl_server", "--port", "11450"],
            "multi-word command remainder leads the CMD; got {:?}",
            args,
        );
    }

    /// v0.2.103 review R3 LOW-1: the whitespace split runs on the RAW
    /// template, BEFORE placeholder resolution — a `{HOME}` that
    /// resolves to a path containing a space must stay ONE argv
    /// element. The resolve-then-split order used to break
    /// "/Users/John Smith/…" mid-path into two bogus argv words.
    #[test]
    fn v02103_fix5_placeholder_resolving_to_a_spaced_path_stays_one_word() {
        let mut manifest = make_manifest(true, true);
        manifest.runtime.command = "{HOME}/bin/tool".into();
        manifest.runtime.args = vec!["--port".into(), "11450".into()];
        let project = make_project();
        let mut ctx = PlaceholderCtx::new(&manifest.id);
        ctx.home = std::path::PathBuf::from("/home/test user");
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "vct-rl-reranker-acme-corp",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.10",
            "podman",
            None,
        )
        .expect("build args");
        let image_pos = args
            .iter()
            .position(|a| a == "ghcr.io/hotak92/vct-rl-reranker:0.2.10")
            .expect("image in argv");
        assert_eq!(
            args.get(image_pos - 2).map(String::as_str),
            Some("--entrypoint")
        );
        assert_eq!(
            args.get(image_pos - 1).map(String::as_str),
            Some("/home/test user/bin/tool"),
            "a resolved placeholder path with spaces must stay ONE argv \
             element (split the raw template, then resolve each word); got {:?}",
            args,
        );
        assert_eq!(
            args[image_pos + 1..],
            ["--port", "11450"],
            "no command residue after the image; got {:?}",
            args,
        );
    }

    /// Empty `command` (the declarative form) must keep producing NO
    /// `--entrypoint` flag — the image's baked ENTRYPOINT runs
    /// unmolested.
    #[test]
    fn v02103_fix5_empty_command_emits_no_entrypoint_flag() {
        let mut manifest = make_manifest(true, true);
        manifest.runtime.command = String::new();
        manifest.runtime.args = vec![];
        let project = make_project();
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args(
            &manifest,
            &ctx,
            &project,
            11533,
            "vct-rl-reranker-acme-corp",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.10",
            "podman",
            None,
        )
        .expect("build args");
        assert!(
            !args.iter().any(|a| a == "--entrypoint"),
            "declarative form must not override the image ENTRYPOINT; got {:?}",
            args,
        );
    }

    /// Global builder mirrors the per-project fix: `command` replaces
    /// the image ENTRYPOINT, `args` stay as CMD, pathological shapes
    /// still drop everything.
    #[test]
    fn v02103_fix5_global_builder_command_replaces_image_entrypoint() {
        let mut manifest = make_manifest(true, true);
        manifest.runtime.command = "python".into();
        manifest.runtime.args = vec!["-m".into(), "rl_server.rl_server".into()];
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args = build_podman_run_args_global(
            &manifest,
            &ctx,
            11443,
            "vct-rl-reranker",
            "ghcr.io/hotak92/vct-rl-reranker:0.2.10",
            "podman",
            None,
            &[],
        )
        .expect("build args global");
        let image_pos = args
            .iter()
            .position(|a| a == "ghcr.io/hotak92/vct-rl-reranker:0.2.10")
            .expect("image in argv");
        assert_eq!(
            args.get(image_pos - 2).map(String::as_str),
            Some("--entrypoint"),
            "global builder must pass command as --entrypoint; got {:?}",
            args,
        );
        assert_eq!(args.get(image_pos - 1).map(String::as_str), Some("python"));
        assert_eq!(
            args[image_pos + 1..],
            ["-m", "rl_server.rl_server"],
            "global builder CMD must be exactly runtime.args; got {:?}",
            args,
        );
    }

    // ─── v0.2.67: shared pull chokepoint (`bounded_authed_pull`) ─────────

    /// `module_pull_timeout` honours a positive-integer
    /// `VCT_MODULE_PULL_TIMEOUT_SECS`; a missing, malformed, or zero value
    /// falls back to the default rather than disabling the bound
    /// (conservative: never leave the pull unbounded because of a
    /// fat-fingered env value). Canonical home of this behaviour after the
    /// v0.2.67 extraction — the installer-engine copy now delegates here.
    #[test]
    fn module_pull_timeout_honours_env_override_and_rejects_garbage() {
        let _env_lock = crate::test_env::env_lock();
        use std::time::Duration;
        let prev = std::env::var("VCT_MODULE_PULL_TIMEOUT_SECS").ok();

        std::env::set_var("VCT_MODULE_PULL_TIMEOUT_SECS", "42");
        assert_eq!(module_pull_timeout(), Duration::from_secs(42));

        std::env::set_var("VCT_MODULE_PULL_TIMEOUT_SECS", "  7  ");
        assert_eq!(module_pull_timeout(), Duration::from_secs(7));

        // Zero → NOT honoured (would disable the bound). Falls back.
        std::env::set_var("VCT_MODULE_PULL_TIMEOUT_SECS", "0");
        assert_eq!(
            module_pull_timeout(),
            Duration::from_secs(MODULE_PULL_TIMEOUT_SECS_DEFAULT),
            "zero must NOT disable the bound — conservative default",
        );

        std::env::set_var("VCT_MODULE_PULL_TIMEOUT_SECS", "not-a-number");
        assert_eq!(
            module_pull_timeout(),
            Duration::from_secs(MODULE_PULL_TIMEOUT_SECS_DEFAULT),
        );

        std::env::remove_var("VCT_MODULE_PULL_TIMEOUT_SECS");
        assert_eq!(
            module_pull_timeout(),
            Duration::from_secs(MODULE_PULL_TIMEOUT_SECS_DEFAULT),
        );

        match prev {
            Some(v) => std::env::set_var("VCT_MODULE_PULL_TIMEOUT_SECS", v),
            None => std::env::remove_var("VCT_MODULE_PULL_TIMEOUT_SECS"),
        }
    }

    /// LIVE proof that the shared chokepoint bounds a stalled pull and
    /// SIGKILLs the child (no orphan) on Elapsed. We point it at a
    /// `/bin/sh` shim that ignores its argv and sleeps far past a 1s
    /// bound — exactly what a registry that accepts the TCP connection but
    /// never streams layers looks like. The START path
    /// (`pre_pull_with_auth_for_start`) and the INSTALL path
    /// (`installer_engine::container_pull`) both route through THIS
    /// function, so this test pins the bounding behaviour for both.
    ///
    /// Gated `#[cfg(unix)]` (the shim is a shell script) — same convention
    /// as the launcher's pipe-buffer-deadlock regression test.
    #[cfg(unix)]
    #[tokio::test]
    async fn bounded_authed_pull_times_out_and_does_not_hang() {
        let _env_lock = crate::test_env::env_lock();
        use std::io::Write as _;
        use std::os::unix::fs::PermissionsExt as _;
        use std::time::Duration;

        let dir = tempfile::tempdir().expect("tempdir");
        let shim = dir.path().join("stalled-runtime");
        {
            let mut f = std::fs::File::create(&shim).expect("create shim");
            writeln!(f, "#!/bin/sh\nexec sleep 3600").expect("write shim");
            let mut perms = f.metadata().expect("meta").permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&shim, perms).expect("chmod shim");
        }

        let prev = std::env::var("VCT_MODULE_PULL_TIMEOUT_SECS").ok();
        std::env::set_var("VCT_MODULE_PULL_TIMEOUT_SECS", "1");

        let image_ref = "ghcr.io/test/stalled:0.0.1";
        let started = std::time::Instant::now();
        let result = bounded_authed_pull(shim.to_str().unwrap(), image_ref, None).await;

        match prev {
            Some(v) => std::env::set_var("VCT_MODULE_PULL_TIMEOUT_SECS", v),
            None => std::env::remove_var("VCT_MODULE_PULL_TIMEOUT_SECS"),
        }

        let err = result.expect_err("a stalled pull must resolve to Err, never hang");
        assert!(err.contains("timed out"), "actionable timeout Err: {}", err);
        assert!(
            err.contains("VCT_MODULE_PULL_TIMEOUT_SECS"),
            "Err points at the override env var: {}",
            err,
        );
        assert!(err.contains(image_ref), "Err names the image: {}", err);
        assert!(
            started.elapsed() < Duration::from_secs(30),
            "the 1s bound must have fired (elapsed {:?})",
            started.elapsed(),
        );
    }

    /// A pull that runs to completion with a non-zero exit returns
    /// `Ok(PullOutcome { success: false, .. })` carrying the captured
    /// stderr — NOT an `Err`. Error WORDING is the caller's concern; the
    /// chokepoint only reports the outcome. Uses `/bin/sh` as the
    /// "runtime": `sh pull <image>` fails fast (sh can't open a file named
    /// `pull`) and writes to stderr, so we exercise the non-zero-exit arm
    /// without a registry.
    #[cfg(unix)]
    #[tokio::test]
    async fn bounded_authed_pull_nonzero_exit_is_ok_outcome_with_stderr() {
        let result = bounded_authed_pull("/bin/sh", "ghcr.io/test/x:0.0.1", None).await;
        let outcome = result.expect("a completed (non-stalled) pull is Ok, even on non-zero exit");
        assert!(!outcome.success, "sh pull <image> must exit non-zero");
        // stderr was captured (not discarded) so callers can build an
        // actionable error. /bin/sh emits *something* to stderr here.
        assert!(
            !outcome.stderr.is_empty(),
            "non-zero pull must surface captured stderr for the caller",
        );
    }

    /// The reporting pull reads BOTH pipes: a fake engine prints docker's
    /// layer lines on stdout and an error-looking line on stderr. The
    /// reports follow the layer lines; stderr is still returned whole.
    #[cfg(unix)]
    #[tokio::test]
    async fn bounded_authed_pull_reporting_reports_layers_and_keeps_stderr() {
        use std::io::Write as _;
        use std::os::unix::fs::PermissionsExt as _;

        let dir = tempfile::tempdir().expect("tempdir");
        let shim = dir.path().join("fake-engine");
        {
            let mut f = std::fs::File::create(&shim).expect("create shim");
            writeln!(
                f,
                "#!/bin/sh\n\
                 echo '1.27-alpine: Pulling from library/nginx'\n\
                 echo '39c2ddfd6010: Pulling fs layer'\n\
                 echo 'd7e507024086: Pulling fs layer'\n\
                 echo 'd7e507024086: Pull complete'\n\
                 echo 'a note on stderr' >&2\n\
                 echo '39c2ddfd6010: Pull complete'\n\
                 exit 0"
            )
            .expect("write shim");
            let mut perms = f.metadata().expect("meta").permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&shim, perms).expect("chmod shim");
        }

        let reports = std::sync::Mutex::new(Vec::new());
        let outcome = bounded_authed_pull_reporting(
            shim.to_str().unwrap(),
            "ghcr.io/test/x:0.0.1",
            None,
            &|p| reports.lock().unwrap().push(p.clone()),
        )
        .await
        .expect("the fake pull completes");
        assert!(outcome.success);
        assert_eq!(
            String::from_utf8_lossy(&outcome.stderr).trim(),
            "a note on stderr"
        );
        let reports = reports.lock().unwrap();
        let last = reports.last().expect("layer lines were reported");
        assert_eq!(last.line1, "Pulling image - 2/2 layers");
        assert_eq!(last.line2.as_deref(), Some("39c2ddfd6010: Pull complete"));
        assert_eq!((last.done, last.total), (Some(2), Some(2)));
    }

    /// LIVE check against the real engine, opt-in: it pulls an image into
    /// the local store. Run with
    /// `VCT_LIVE_PULL_IMAGE=<image> [VCT_LIVE_PULL_RUNTIME=podman] cargo test
    /// -p vct-launcher-core --lib live_pull_reports_layers -- --ignored
    /// --nocapture` on an image that is NOT in the store yet.
    #[tokio::test]
    #[ignore = "pulls a real image; set VCT_LIVE_PULL_IMAGE"]
    async fn live_pull_reports_layers() {
        let image = std::env::var("VCT_LIVE_PULL_IMAGE").expect("set VCT_LIVE_PULL_IMAGE");
        let runtime = std::env::var("VCT_LIVE_PULL_RUNTIME").unwrap_or_else(|_| "docker".into());
        let reports = std::sync::Mutex::new(Vec::new());
        let outcome = bounded_authed_pull_reporting(&runtime, &image, None, &|p| {
            println!("{} | {:?} | {:?}/{:?}", p.line1, p.line2, p.done, p.total);
            reports.lock().unwrap().push(p.clone());
        })
        .await
        .expect("the pull ran");
        assert!(
            outcome.success,
            "pull failed: {}",
            String::from_utf8_lossy(&outcome.stderr)
        );
        assert!(
            !reports.lock().unwrap().is_empty(),
            "a pull of an image not in the store reports its layers"
        );
    }

    // ─── WP-Q item 3 (G6): parse_published_host_port ───────────────────────

    #[test]
    fn parse_published_host_port_reads_hostport() {
        // The real RL container publishes its internal 11438 on a host port.
        let json = r#"{"11438/tcp":[{"HostIp":"127.0.0.1","HostPort":"11450"}]}"#;
        assert_eq!(parse_published_host_port(json), Some(11450));
    }

    #[test]
    fn parse_published_host_port_empty_map_is_none() {
        // No port bindings → nothing to reconcile (leave-alone, not an error).
        assert_eq!(parse_published_host_port("{}"), None);
    }

    #[test]
    fn parse_published_host_port_null_bindings_is_none() {
        // Exposed but unpublished port → null array → None.
        let json = r#"{"11438/tcp":null}"#;
        assert_eq!(parse_published_host_port(json), None);
    }

    #[test]
    fn parse_published_host_port_rejects_zero_placeholder() {
        // Podman's "0" placeholder for an unpublished mapping is not a bind.
        let json = r#"{"11438/tcp":[{"HostIp":"","HostPort":"0"}]}"#;
        assert_eq!(parse_published_host_port(json), None);
    }

    #[test]
    fn parse_published_host_port_garbage_is_none() {
        assert_eq!(parse_published_host_port("not json"), None);
        assert_eq!(parse_published_host_port(""), None);
        assert_eq!(parse_published_host_port("null"), None);
    }

    #[test]
    fn parse_published_host_port_multi_port_is_deterministic() {
        // Two published ports → the smallest-keyed one is chosen (sorted keys),
        // so the choice is stable across inspect-output ordering.
        let json = r#"{"9000/tcp":[{"HostPort":"22000"}],"11438/tcp":[{"HostPort":"11450"}]}"#;
        // Keys sort lexicographically: "11438/tcp" < "9000/tcp".
        assert_eq!(parse_published_host_port(json), Some(11450));
    }

    // ─── v0.2.100 WP-06 (L2-F17): the reaper needs the launcher label ───

    fn ps_row(name: &str, launcher_label: Option<&str>) -> serde_json::Value {
        let mut labels = serde_json::Map::new();
        if let Some(v) = launcher_label {
            labels.insert(
                crate::services::container_ownership::LAUNCHER_LABEL.into(),
                serde_json::Value::String(v.into()),
            );
        }
        serde_json::json!({
            "Names": [name],
            "Image": "ghcr.io/x/vct-rl-reranker:0.1.0",
            "Command": ["python", "-m", "rl_server"],
            "Labels": labels,
        })
    }

    async fn reap_rows(rows: Vec<serde_json::Value>) -> (ReapReport, Vec<Vec<String>>) {
        use crate::services::container_ownership::fake::{ok, FakeRunner};
        let r = FakeRunner::new("podman");
        r.on("ps", ok(&serde_json::Value::Array(rows).to_string()));
        r.on("rm", ok(""));
        let claimed = claimed_set(&["vct-rl-reranker-proj"]);
        let ids: std::collections::HashSet<String> =
            ["vct-rl-reranker".to_string()].into_iter().collect();
        let report = reap_with(
            &r,
            &claimed,
            |_| None,
            move |n: &str| module_name_matches(&ids, n),
            Some("ours0123456789ab"),
        )
        .await;
        let rms = r
            .calls
            .borrow()
            .iter()
            .filter(|c| c[0] == "rm")
            .cloned()
            .collect();
        (report, rms)
    }

    /// Docker host: the same decision on `docker ps --format json` output
    /// (one object per line, string Names/Labels). KEEP the claimed
    /// container whose image matches, even though it carries this
    /// install's label; ACT on the labelled orphan only.
    #[tokio::test]
    async fn reaper_on_docker_keeps_the_healthy_container_and_removes_the_orphan() {
        use crate::services::container_ownership::fake::{ok, FakeRunner};
        let label = crate::services::container_ownership::LAUNCHER_LABEL;
        let out = format!(
            "{}\n{}\n",
            serde_json::json!({
                "Names": "vct-rl-reranker",
                "Image": "localhost/vco-rl-reranker:0.3.2-cuda",
                "Command": "\"python -m rl_server\"",
                "Labels": format!("{label}=ours0123456789ab,other=x"),
            }),
            serde_json::json!({
                "Names": "vct-rl-reranker-gone",
                "Image": "ghcr.io/hotak92/vct-rl-reranker:0.1.0",
                "Command": "\"python -m rl_server\"",
                "Labels": format!("{label}=ours0123456789ab"),
            }),
        );
        let r = FakeRunner::new("docker");
        r.on("ps", ok(&out));
        r.on("rm", ok(""));
        let claimed = claimed_set(&["vct-rl-reranker"]);
        let ids: std::collections::HashSet<String> =
            ["vct-rl-reranker".to_string()].into_iter().collect();
        let report = reap_with(
            &r,
            &claimed,
            |n: &str| {
                (n == "vct-rl-reranker").then(|| "localhost/vco-rl-reranker:0.3.2-cuda".to_string())
            },
            move |n: &str| module_name_matches(&ids, n),
            Some("ours0123456789ab"),
        )
        .await;
        let rms: Vec<Vec<String>> = r
            .calls
            .borrow()
            .iter()
            .filter(|c| c[0] == "rm")
            .cloned()
            .collect();
        assert_eq!(report.errors, 0, "the docker listing must parse");
        assert_eq!(report.reaped, 1);
        assert_eq!(
            rms,
            vec![vec!["rm".to_string(), "-f".into(), "vct-rl-reranker-gone".into()]]
        );
    }

    /// ACT: an orphan this install labelled is removed.
    #[tokio::test]
    async fn v02100_reaper_removes_a_labelled_orphan() {
        let (report, rms) =
            reap_rows(vec![ps_row("vct-rl-reranker", Some("ours0123456789ab"))]).await;
        assert_eq!(report.reaped, 1);
        assert_eq!(
            rms,
            vec![vec![
                "rm".to_string(),
                "-f".into(),
                "vct-rl-reranker".into()
            ]]
        );
    }

    /// LEAVE-ALONE: the same name shape, unlabelled or labelled by another
    /// install, is never `rm -f`'d — reported instead.
    #[tokio::test]
    async fn v02100_reaper_never_removes_unlabelled_or_foreign_labelled() {
        let (report, rms) = reap_rows(vec![
            ps_row("vct-rl-reranker", None),
            ps_row("vct-rl-reranker-old", Some("another-install")),
        ])
        .await;
        assert!(rms.is_empty(), "nothing may be removed: {rms:?}");
        assert_eq!(report.reaped, 0);
        assert_eq!(report.unlabelled, vec!["vct-rl-reranker"]);
        assert_eq!(report.other_install, vec!["vct-rl-reranker-old"]);
    }

    // ─── v0.2.100 W4R-01: the module START clears its name label-gated ───

    const W4R01_OWNER: &str = "ours0123456789ab";
    const W4R01_NAME: &str = "vct-rl-reranker-proj";

    /// A fake runtime whose `inspect` reports a running container carrying
    /// `launcher_label` (or none), and whose `rm` succeeds.
    fn w4r01_runner(
        launcher_label: Option<&str>,
    ) -> crate::services::container_ownership::fake::FakeRunner {
        use crate::services::container_ownership::fake::{inspect_line, ok, FakeRunner};
        let labels = match launcher_label {
            Some(v) => {
                serde_json::json!({ crate::services::container_ownership::LAUNCHER_LABEL: v })
            }
            None => serde_json::json!({}),
        };
        let r = FakeRunner::new("podman");
        r.on("inspect", ok(&inspect_line("running", &labels.to_string())));
        r.on("rm", ok(""));
        r
    }

    fn w4r01_rms(r: &crate::services::container_ownership::fake::FakeRunner) -> Vec<Vec<String>> {
        r.calls
            .borrow()
            .iter()
            .filter(|c| c[0] == "rm")
            .cloned()
            .collect()
    }

    /// ACT: this install's container is removed before the run.
    #[tokio::test]
    async fn w4r01_start_removes_a_container_this_install_labelled() {
        let r = w4r01_runner(Some(W4R01_OWNER));
        clear_name_for_start(&r, W4R01_NAME, Some(W4R01_OWNER), &ModuleClaim::bare(false))
            .await
            .unwrap();
        assert_eq!(
            w4r01_rms(&r),
            vec![vec!["rm".to_string(), "-f".into(), W4R01_NAME.into()]]
        );
    }

    /// ACT: an unlabelled (≤0.2.99) container is replaced when this
    /// launcher's DB claims the name AND it mounts data from this launcher's
    /// state root — the upgrade path keeps working.
    #[tokio::test]
    async fn w4r01_start_replaces_an_unlabelled_container_the_db_claims() {
        let root = r18_08_root();
        let r = r18_08_runner(&r18_08_mounts(
            &[("bind", &format!("{}/modules/vct-rl/data", root.display()))],
            &[],
        ));
        clear_name_for_start_in(
            &r,
            W4R01_NAME,
            Some(W4R01_OWNER),
            &ModuleClaim::bare(true),
            &[root],
        )
        .await
        .unwrap();
        assert_eq!(
            w4r01_rms(&r),
            vec![vec!["rm".to_string(), "-f".into(), W4R01_NAME.into()]]
        );
    }

    // ─── v0.2.100 R18-08: an unlabelled claimed container needs evidence ───

    /// An absolute state root for this OS.
    fn r18_08_root() -> PathBuf {
        if cfg!(windows) {
            PathBuf::from(r"C:\Users\u\.vct")
        } else {
            PathBuf::from("/home/u/.vct")
        }
    }

    /// `{{json .Mounts}}\t{{json .Config.Env}}` for `(type, source)` mounts
    /// and `KEY=VALUE` env entries.
    fn r18_08_mounts(mounts: &[(&str, &str)], env: &[&str]) -> String {
        let m: Vec<serde_json::Value> = mounts
            .iter()
            .map(|(t, src)| serde_json::json!({"Type": t, "Source": src, "Name": if *t == "volume" { "vol1" } else { "" }, "Destination": "/data"}))
            .collect();
        format!(
            "{}\t{}\n",
            serde_json::Value::Array(m),
            serde_json::json!(env)
        )
    }

    /// Unlabelled running container: the first `inspect` answers the label
    /// read, the second (the evidence read) answers `evidence`.
    fn r18_08_runner(evidence: &str) -> crate::services::container_ownership::fake::FakeRunner {
        use crate::services::container_ownership::fake::{inspect_line, ok, FakeRunner};
        let r = FakeRunner::new("podman");
        r.on("inspect", ok(&inspect_line("running", "{}")));
        r.on("inspect", ok(evidence));
        r.on("rm", ok(""));
        r
    }

    /// LEAVE-ALONE (the R18-08 scenario): unlabelled, claimed by this DB,
    /// but its data lives under ANOTHER install's state root → refused,
    /// naming the container, the mount and the hand-removal command; no rm.
    #[tokio::test]
    async fn r18_08_unlabelled_claimed_container_mounting_another_root_is_refused() {
        let root = r18_08_root();
        let other = if cfg!(windows) {
            r"D:\other\.vct\modules\vct-rl\data"
        } else {
            "/srv/other/.vct/modules/vct-rl/data"
        };
        let r = r18_08_runner(&r18_08_mounts(&[("bind", other)], &["HOME=/root"]));
        let err = clear_name_for_start_in(
            &r,
            W4R01_NAME,
            Some(W4R01_OWNER),
            &ModuleClaim::bare(true),
            &[root],
        )
        .await
        .unwrap_err();
        assert!(err.contains(W4R01_NAME) && err.contains(other), "{err}");
        assert!(
            err.contains(&format!("podman rm -f {W4R01_NAME}")),
            "names the hand removal: {err}"
        );
        assert!(
            w4r01_rms(&r).is_empty(),
            "no rm may be issued: {:?}",
            r.calls.borrow()
        );
    }

    /// LEAVE-ALONE: a named volume is data this install cannot show is its
    /// own; an unreadable evidence read refuses too.
    #[tokio::test]
    async fn r18_08_named_volume_or_unreadable_evidence_is_refused() {
        let r = r18_08_runner(&r18_08_mounts(
            &[("volume", "/var/lib/containers/storage/volumes/vol1/_data")],
            &[],
        ));
        let err = clear_name_for_start_in(
            &r,
            W4R01_NAME,
            Some(W4R01_OWNER),
            &ModuleClaim::bare(true),
            &[r18_08_root()],
        )
        .await
        .unwrap_err();
        assert!(err.contains("named volume vol1"), "{err}");
        assert!(w4r01_rms(&r).is_empty());

        use crate::services::container_ownership::fake::{fail, inspect_line, ok, FakeRunner};
        let r = FakeRunner::new("podman");
        r.on("inspect", ok(&inspect_line("running", "{}")));
        r.on("inspect", fail("Error: cannot connect to Podman socket"));
        assert!(clear_name_for_start_in(
            &r,
            W4R01_NAME,
            Some(W4R01_OWNER),
            &ModuleClaim::bare(true),
            &[r18_08_root()]
        )
        .await
        .is_err());
        assert!(w4r01_rms(&r).is_empty());
    }

    /// ACT: an env path under this state root is evidence too; a container
    /// with no data at all (the shipped RL module's shape) keeps the ≤0.2.99
    /// upgrade path — replaced on the DB claim.
    #[tokio::test]
    async fn r18_08_env_evidence_and_stateless_container_are_replaced() {
        let root = r18_08_root();
        let env = format!("VCT_DATA={}", root.join("data").display());
        let r = r18_08_runner(&r18_08_mounts(&[("bind", "/srv/elsewhere")], &[&env]));
        clear_name_for_start_in(
            &r,
            W4R01_NAME,
            Some(W4R01_OWNER),
            &ModuleClaim::bare(true),
            &[root.clone()],
        )
        .await
        .unwrap();
        assert_eq!(w4r01_rms(&r).len(), 1);

        let r = r18_08_runner(&r18_08_mounts(&[("tmpfs", "")], &["PATH=/usr/bin"]));
        clear_name_for_start_in(
            &r,
            W4R01_NAME,
            Some(W4R01_OWNER),
            &ModuleClaim::bare(true),
            &[root],
        )
        .await
        .unwrap();
        assert_eq!(w4r01_rms(&r).len(), 1);
    }

    /// The evidence is read ONLY for an unlabelled container the DB claims:
    /// a labelled one is decided by its label alone (one inspect).
    #[tokio::test]
    async fn r18_08_evidence_is_not_read_for_a_labelled_container() {
        let r = w4r01_runner(Some(W4R01_OWNER));
        clear_name_for_start_in(
            &r,
            W4R01_NAME,
            Some(W4R01_OWNER),
            &ModuleClaim::bare(true),
            &[r18_08_root()],
        )
        .await
        .unwrap();
        assert_eq!(
            r.verbs().iter().filter(|v| *v == "inspect").count(),
            1,
            "{:?}",
            r.calls.borrow()
        );
    }

    /// The path comparison: separator-agnostic, trailing-separator tolerant,
    /// no prefix false-positive (`/home/u/.vct2`), relative root proves nothing.
    #[test]
    fn r18_08_path_is_under_root_rules() {
        let root = r18_08_root();
        let r = root.display().to_string();
        assert!(path_is_under_root(&r, &root));
        assert!(path_is_under_root(&format!("{r}/data/x"), &root));
        assert!(path_is_under_root(&format!("{r}\\data"), &root));
        assert!(
            !path_is_under_root(&format!("{r}2/data"), &root),
            "sibling prefix is not inside"
        );
        assert!(!path_is_under_root("/elsewhere", &root));
        assert!(
            !path_is_under_root(".vct/data", Path::new(".vct")),
            "relative root proves nothing"
        );
        if cfg!(windows) {
            assert!(
                path_is_under_root("c:/users/U/.VCT/data", &root),
                "case-insensitive on Windows"
            );
        }
    }

    // ─── v0.2.100 R18F-06: the module install's recorded mounts are evidence ───

    /// `{{json .Mounts}}\t{{json .Config.Env}}` for `(type, source-or-volume-name, destination)`.
    fn r18f06_mounts(mounts: &[(&str, &str, &str)], env: &[&str]) -> String {
        let m: Vec<serde_json::Value> = mounts
            .iter()
            .map(|(t, src, dest)| {
                if *t == "volume" {
                    serde_json::json!({"Type": "volume", "Name": src,
                        "Source": format!("/var/lib/containers/storage/volumes/{src}/_data"), "Destination": dest})
                } else {
                    serde_json::json!({"Type": t, "Source": src, "Destination": dest})
                }
            })
            .collect();
        format!(
            "{}\t{}\n",
            serde_json::Value::Array(m),
            serde_json::json!(env)
        )
    }

    fn r18f06_bind(source: &str, dest: &str) -> RecordedMount {
        RecordedMount {
            volume: false,
            sources: vec![source.into()],
            destination: dest.into(),
        }
    }

    fn r18f06_claim(recorded: Vec<RecordedMount>) -> ModuleClaim {
        ModuleClaim {
            claimed: true,
            recorded_mounts: recorded,
        }
    }

    /// Run the start's name clear for an unlabelled, claimed container whose
    /// evidence read answers `evidence`; `Ok` iff it was replaced.
    async fn r18f06_clear(
        evidence: &str,
        claim: &ModuleClaim,
        root: PathBuf,
    ) -> (Result<(), String>, usize) {
        let r = r18_08_runner(evidence);
        let out = clear_name_for_start_in(&r, W4R01_NAME, Some(W4R01_OWNER), claim, &[root]).await;
        let rms = w4r01_rms(&r).len();
        (out, rms)
    }

    /// ACT: a bind under `{HOME}` (outside the state root) equal to the one
    /// the module's manifest records is this install's → replaced.
    #[tokio::test]
    async fn r18f06_home_path_bind_matching_the_recorded_mount_is_replaced() {
        let claim = r18f06_claim(vec![r18f06_bind("/home/u/vct-rl-data/", "/data")]);
        let ev = r18f06_mounts(&[("bind", "/home/u/vct-rl-data", "/data/")], &[]);
        let (out, rms) = r18f06_clear(&ev, &claim, r18_08_root()).await;
        assert!(out.is_ok(), "{out:?}");
        assert_eq!(rms, 1);
        // LEAVE-ALONE twin: the same container with NO recorded mount is Foreign.
        let (out, rms) = r18f06_clear(&ev, &ModuleClaim::bare(true), r18_08_root()).await;
        assert!(out.unwrap_err().contains("bind mount /home/u/vct-rl-data"));
        assert_eq!(rms, 0);
    }

    /// ACT: a named volume the manifest records → replaced; LEAVE-ALONE: an
    /// unrecorded named volume is still refused.
    #[tokio::test]
    async fn r18f06_named_volume_matching_the_recorded_mount_is_replaced() {
        let claim = r18f06_claim(vec![RecordedMount {
            volume: true,
            sources: vec!["vct-rl-data".into()],
            destination: "/data".into(),
        }]);
        let (out, rms) = r18f06_clear(
            &r18f06_mounts(&[("volume", "vct-rl-data", "/data")], &[]),
            &claim,
            r18_08_root(),
        )
        .await;
        assert!(out.is_ok(), "{out:?}");
        assert_eq!(rms, 1);
        let other = r18f06_claim(vec![RecordedMount {
            volume: true,
            sources: vec!["vct-rl-data".into()],
            destination: "/cache".into(),
        }]);
        let (out, rms) = r18f06_clear(
            &r18f06_mounts(&[("volume", "someone-elses", "/data")], &[]),
            &other,
            r18_08_root(),
        )
        .await;
        assert!(out.unwrap_err().contains("named volume someone-elses"));
        assert_eq!(rms, 0);
    }

    /// ACT: the VM forms Docker Desktop / podman-machine / WSL2 report a
    /// Windows bind in match the recorded `C:\…` host path, and a
    /// Windows-shaped state root proves a `/mnt/c/…` source.
    #[tokio::test]
    async fn r18f06_vm_form_bind_sources_match_the_recorded_windows_path() {
        let claim = r18f06_claim(vec![r18f06_bind(
            r"C:\Users\u\AppData\Roaming\vct-rl",
            "/data",
        )]);
        for src in [
            "/run/desktop/mnt/host/c/Users/u/AppData/Roaming/vct-rl",
            "/host_mnt/c/Users/u/AppData/Roaming/vct-rl",
            "/mnt/c/Users/u/AppData/Roaming/vct-rl/",
        ] {
            let (out, rms) = r18f06_clear(
                &r18f06_mounts(&[("bind", src, "/data")], &[]),
                &claim,
                r18_08_root(),
            )
            .await;
            assert!(out.is_ok(), "{src}: {out:?}");
            assert_eq!(rms, 1, "{src}");
        }
        let win_root = PathBuf::from(r"C:\Users\u\.vct");
        let ev = r18f06_mounts(
            &[("bind", "/mnt/c/Users/u/.vct/modules/vct-rl/data", "/state")],
            &[],
        );
        let (out, rms) = r18f06_clear(&ev, &ModuleClaim::bare(true), win_root.clone()).await;
        assert!(out.is_ok(), "{out:?}");
        assert_eq!(rms, 1);
        assert!(matches!(
            classify_pre_label_evidence(&ev, &[win_root], &[]),
            PreLabelEvidence::ThisInstall(_)
        ));
    }

    /// LEAVE-ALONE: a recorded mount point fed from ANOTHER source (another
    /// user's home, another volume, a case-different VM path) is refused and
    /// named — even when an env path points at this state root.
    #[tokio::test]
    async fn r18f06_contradicting_mount_is_refused_even_with_positive_env() {
        let root = r18_08_root();
        let env = format!("VCT_DATA={}", root.join("data").display());
        let claim = r18f06_claim(vec![r18f06_bind("/home/u/vct-rl-data", "/data")]);
        let ev = r18f06_mounts(&[("bind", "/home/other/vct-rl-data", "/data")], &[&env]);
        let (out, rms) = r18f06_clear(&ev, &claim, root.clone()).await;
        let err = out.unwrap_err();
        assert!(
            err.contains("/home/other/vct-rl-data") && err.contains("/home/u/vct-rl-data"),
            "{err}"
        );
        assert!(err.contains(&format!("podman rm -f {W4R01_NAME}")), "{err}");
        assert_eq!(rms, 0);

        let vol = r18f06_claim(vec![RecordedMount {
            volume: true,
            sources: vec!["vct-rl-data".into()],
            destination: "/data".into(),
        }]);
        let (out, rms) = r18f06_clear(
            &r18f06_mounts(&[("volume", "other-rl-data", "/data")], &[]),
            &vol,
            root.clone(),
        )
        .await;
        assert!(out.is_err());
        assert_eq!(rms, 0);

        let win = r18f06_claim(vec![r18f06_bind(
            r"C:\Users\u\AppData\Roaming\vct-rl",
            "/data",
        )]);
        let ev = r18f06_mounts(
            &[("bind", "/mnt/c/users/u/appdata/roaming/vct-rl", "/data")],
            &[],
        );
        assert!(
            matches!(
                classify_pre_label_evidence(&ev, &[root], &win.recorded_mounts),
                PreLabelEvidence::Contradicts { .. }
            ),
            "an uncertain (case-only) match refuses"
        );
    }

    // ─── v0.2.102 NB-R3: anonymous-volume-only legacy module containers ───

    const NB_R3_ANON: &str = "3f5a9c0e1b2d4f6a8c0e2b4d6f8a0c2e4b6d8f0a2c4e6b8d0f2a4c6e8b0d2f4a";
    const NB_R3_ANON2: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

    /// The real `{{json .Mounts}}` shape of an anonymous volume, per runtime.
    fn nb_r3_anon_mounts(runtime: &str, vols: &[(&str, &str)]) -> String {
        let m: Vec<serde_json::Value> = vols
            .iter()
            .map(|(name, dest)| {
                if runtime == "docker" {
                    serde_json::json!({"Type": "volume", "Name": name,
                        "Source": format!("/var/lib/docker/volumes/{name}/_data"),
                        "Destination": dest, "Driver": "local", "Mode": "", "RW": true, "Propagation": ""})
                } else {
                    serde_json::json!({"Type": "volume", "Name": name,
                        "Source": format!("/home/u/.local/share/containers/storage/volumes/{name}/_data"),
                        "Destination": dest, "Driver": "local", "Mode": "",
                        "Options": ["nosuid", "nodev", "rbind"], "RW": true, "Propagation": "rprivate"})
                }
            })
            .collect();
        format!(
            "{}\t{}\n",
            serde_json::Value::Array(m),
            serde_json::json!(["PATH=/usr/bin"])
        )
    }

    #[test]
    fn nb_r3_anonymous_volume_names_are_recognised() {
        assert!(is_anonymous_volume_name(NB_R3_ANON));
        assert!(!is_anonymous_volume_name("vct-rl-data"));
        assert!(!is_anonymous_volume_name(&NB_R3_ANON.to_uppercase()));
        assert!(!is_anonymous_volume_name(&NB_R3_ANON[..63]));
    }

    /// ACT (both runtimes): an anonymous volume at the module's declared
    /// data path is this install's → replaced; the replacement is `rm -f`
    /// without `-v`, so the volume survives.
    #[tokio::test]
    async fn nb_r3_anonymous_volume_at_the_declared_data_path_is_accepted() {
        let claim = r18f06_claim(vec![r18f06_bind(
            "/home/u/.vct/modules/vct-rl/data",
            "/data",
        )]);
        for runtime in ["docker", "podman"] {
            let ev = nb_r3_anon_mounts(runtime, &[(NB_R3_ANON, "/data/")]);
            assert!(
                matches!(classify_pre_label_evidence(&ev, &[r18_08_root()], &claim.recorded_mounts),
                    PreLabelEvidence::ThisInstall(ref w) if w.contains("anonymous") && w.contains("/data")),
                "{runtime}"
            );
            let (out, rms) = r18f06_clear(&ev, &claim, r18_08_root()).await;
            assert!(out.is_ok(), "{runtime}: {out:?}");
            assert_eq!(rms, 1, "{runtime}");
        }
    }

    /// LEAVE-ALONE (both runtimes): an anonymous volume at a path the module
    /// does NOT declare, an extra unexplained anonymous volume, an
    /// anonymous volume beside a foreign bind, or no recorded mounts at all
    /// — all still refused, nothing removed.
    #[tokio::test]
    async fn nb_r3_anonymous_volumes_that_match_nothing_are_still_refused() {
        let claim = r18f06_claim(vec![r18f06_bind(
            "/home/u/.vct/modules/vct-rl/data",
            "/data",
        )]);
        for runtime in ["docker", "podman"] {
            let cases = [
                nb_r3_anon_mounts(runtime, &[(NB_R3_ANON, "/cache")]),
                nb_r3_anon_mounts(runtime, &[(NB_R3_ANON, "/data"), (NB_R3_ANON2, "/cache")]),
            ];
            for ev in &cases {
                let verdict =
                    classify_pre_label_evidence(ev, &[r18_08_root()], &claim.recorded_mounts);
                assert!(
                    matches!(verdict, PreLabelEvidence::Foreign { .. }),
                    "{runtime}: {verdict:?}"
                );
                let (out, rms) = r18f06_clear(ev, &claim, r18_08_root()).await;
                assert!(out.is_err(), "{runtime}");
                assert_eq!(rms, 0, "{runtime}");
            }
            let ev = nb_r3_anon_mounts(runtime, &[(NB_R3_ANON, "/data")]);
            let (out, rms) = r18f06_clear(&ev, &ModuleClaim::bare(true), r18_08_root()).await;
            assert!(
                out.is_err(),
                "{runtime}: no declared data path, no evidence"
            );
            assert_eq!(rms, 0, "{runtime}");
        }
        // Beside an unrecorded bind outside the state root: still refused.
        let mut m: serde_json::Value = serde_json::from_str(
            nb_r3_anon_mounts("docker", &[(NB_R3_ANON, "/data")])
                .split('\t')
                .next()
                .unwrap(),
        )
        .unwrap();
        m.as_array_mut()
            .unwrap()
            .push(serde_json::json!({"Type": "bind", "Source": "/srv/other", "Destination": "/x"}));
        let ev = format!("{}\t[]\n", m);
        assert!(matches!(
            classify_pre_label_evidence(&ev, &[r18_08_root()], &claim.recorded_mounts),
            PreLabelEvidence::Foreign { .. }
        ));
    }

    /// LEAVE-ALONE: with recorded mounts, an evidence read that fails or
    /// returns garbage still refuses (never guess).
    #[tokio::test]
    async fn r18f06_unreadable_evidence_refuses_with_recorded_mounts() {
        let claim = r18f06_claim(vec![r18f06_bind("/home/u/vct-rl-data", "/data")]);
        let (out, rms) = r18f06_clear("not json\tnull\n", &claim, r18_08_root()).await;
        assert!(out.unwrap_err().contains("could not"));
        assert_eq!(rms, 0);

        use crate::services::container_ownership::fake::{fail, inspect_line, ok, FakeRunner};
        let r = FakeRunner::new("podman");
        r.on("inspect", ok(&inspect_line("running", "{}")));
        r.on("inspect", fail("Error: cannot connect to Podman socket"));
        assert!(clear_name_for_start_in(
            &r,
            W4R01_NAME,
            Some(W4R01_OWNER),
            &claim,
            &[r18_08_root()]
        )
        .await
        .is_err());
        assert!(w4r01_rms(&r).is_empty());
    }

    /// The recorded mounts are the manifest's `-v` args as the start resolves
    /// them: a `{HOME}` bind and a named volume.
    #[test]
    fn r18f06_recorded_mounts_follow_the_manifest_volumes() {
        let mut m = make_manifest(false, false);
        m.runtime.volumes = vec![
            VolumeMount {
                host: "{HOME}/rl/{project_slug}".into(),
                container: "/data".into(),
                mode: Some("rw".into()),
            },
            VolumeMount {
                host: "vct-rl-cache".into(),
                container: "/cache".into(),
                mode: None,
            },
        ];
        let mut ctx = PlaceholderCtx::new(&m.id);
        ctx.home = PathBuf::from("/nonexistent-r18f06/u");
        let rec = recorded_mounts(&m, &ctx, "proj", 11533);
        assert_eq!(rec.len(), 2);
        assert_eq!(
            (
                rec[0].volume,
                rec[0].sources[0].as_str(),
                rec[0].destination.as_str()
            ),
            (false, "/nonexistent-r18f06/u/rl/proj", "/data")
        );
        assert_eq!(
            (
                rec[1].volume,
                rec[1].sources[0].as_str(),
                rec[1].destination.as_str()
            ),
            (true, "vct-rl-cache", "/cache")
        );
        let args = build_volume_arg(&m.runtime.volumes[0], &ctx, &rl_placeholders(11533, "proj"));
        assert_eq!(
            args, "/nonexistent-r18f06/u/rl/proj:/data:rw",
            "same resolution as the -v arg"
        );
    }

    /// Parity with `vco_lib/data_identity.py::_bind_identity`: the prefix
    /// table is parsed from that file, and the documented cases fold alike.
    #[test]
    fn r18f06_bind_identity_matches_the_python_rules() {
        assert_eq!(
            drive_mount_prefixes(),
            ["/run/desktop/mnt/host/", "/host_mnt/", "/mnt/"]
        );
        for (input, want) in [
            (r"C:\Users\u\x\", "c:/Users/u/x"),
            ("c:/Users/u/x", "c:/Users/u/x"),
            ("/run/desktop/mnt/host/c/Users/u/x", "c:/Users/u/x"),
            ("/host_mnt/D/data", "d:/data"),
            ("/mnt/c", "c:/"),
            ("/mnt/data/x", "/mnt/data/x"),
            ("/home/u/x/", "/home/u/x"),
            ("/", "/"),
        ] {
            assert_eq!(bind_identity(input), want, "{input}");
        }
    }

    /// LEAVE-ALONE: another install's container refuses the start, names
    /// that install and the container, and no `rm` is issued — even when
    /// this DB claims the name.
    #[tokio::test]
    async fn w4r01_start_refuses_and_never_removes_another_installs_container() {
        let r = w4r01_runner(Some("other-install-id"));
        let err = clear_name_for_start(&r, W4R01_NAME, Some(W4R01_OWNER), &ModuleClaim::bare(true))
            .await
            .unwrap_err();
        assert!(
            err.contains("other-install-id") && err.contains(W4R01_NAME),
            "{err}"
        );
        assert!(
            w4r01_rms(&r).is_empty(),
            "no rm may be issued: {:?}",
            r.calls.borrow()
        );
    }

    /// LEAVE-ALONE: unlabelled and unclaimed refuses; unreadable refuses.
    #[tokio::test]
    async fn w4r01_start_refuses_unclaimed_unlabelled_and_unreadable() {
        let r = w4r01_runner(None);
        assert!(
            clear_name_for_start(&r, W4R01_NAME, Some(W4R01_OWNER), &ModuleClaim::bare(false))
                .await
                .is_err()
        );
        assert!(w4r01_rms(&r).is_empty());

        use crate::services::container_ownership::fake::{fail, FakeRunner};
        let r = FakeRunner::new("podman");
        r.on("inspect", fail("Error: cannot connect to Podman socket"));
        assert!(
            clear_name_for_start(&r, W4R01_NAME, Some(W4R01_OWNER), &ModuleClaim::bare(true))
                .await
                .is_err()
        );
        assert!(w4r01_rms(&r).is_empty());
    }

    /// An absent name proceeds with nothing removed.
    #[tokio::test]
    async fn w4r01_start_with_no_container_proceeds_without_rm() {
        use crate::services::container_ownership::fake::{fail, ok, FakeRunner};
        let r = FakeRunner::new("podman");
        r.on(
            "inspect",
            fail("Error: no such container vct-rl-reranker-proj"),
        );
        r.on("ps", ok("[]"));
        clear_name_for_start(&r, W4R01_NAME, Some(W4R01_OWNER), &ModuleClaim::bare(true))
            .await
            .unwrap();
        assert!(w4r01_rms(&r).is_empty());
    }

    /// With no owner id a labelled container cannot be proven ours.
    #[test]
    fn w4r01_no_owner_id_refuses_a_labelled_container() {
        use crate::services::container_ownership::{
            ContainerState, Identity, Labels, LAUNCHER_LABEL,
        };
        let mut labels = Labels::new();
        labels.insert(LAUNCHER_LABEL.into(), W4R01_OWNER.into());
        let id = Identity::with_labels(ContainerState::Running, labels);
        assert!(matches!(
            pre_start_removal_decision(
                W4R01_NAME,
                &id,
                None,
                true,
                &PreLabelEvidence::NotRead,
                "podman"
            ),
            PreStartRemoval::Refuse(_)
        ));
    }

    /// With no owner id (root unresolved) nothing is provably ours.
    #[test]
    fn v02100_no_owner_id_reaps_nothing() {
        let mut s = snap("vct-rl-reranker", "img:1", "python");
        s.labels.insert(
            crate::services::container_ownership::LAUNCHER_LABEL.into(),
            "x".into(),
        );
        let d = reap_decision(&s, &claimed_set(&[]), |_| None, None);
        assert!(
            matches!(d, ReapDecision::LeaveOtherInstall(ReaperVerdict::Orphan, _)),
            "{d:?}"
        );
    }

    #[test]
    fn v02100_module_name_filter_is_exact_or_dash_suffixed() {
        let ids: std::collections::HashSet<String> = ["vct-rl".to_string()].into_iter().collect();
        assert!(module_name_matches(&ids, "vct-rl"));
        assert!(module_name_matches(&ids, "vct-rl-proj"));
        assert!(!module_name_matches(&ids, "vct-rlx"));
        assert!(!module_name_matches(&ids, "vco_local_models"));
    }

    /// Module containers carry the launcher label from creation.
    #[test]
    fn v02100_run_args_carry_the_launcher_label_when_the_root_resolves() {
        let manifest = make_manifest(true, true);
        let ctx = PlaceholderCtx::new(&manifest.id);
        let args =
            build_podman_run_args_global(&manifest, &ctx, 11450, "c", "img:1", "podman", None, &[])
                .unwrap();
        let want = crate::services::container_ownership::launcher_label_args();
        if want.is_empty() {
            eprintln!("skipping: no install root resolves from this test binary");
            return;
        }
        let at = args
            .iter()
            .position(|a| a == "--label")
            .expect("--label present");
        assert_eq!(args[at..at + 2].to_vec(), want);
    }

    /// v0.2.106 (B2): the SHIPPED bundled RL manifest runs with its host
    /// mounts (state, logs, global model) and the host-user mapping, so a
    /// recreate (every module update, every hub restart of the container)
    /// finds the per-project models it saved. Before the fix the manifest
    /// mounted nothing and the models lived in the container's writable
    /// layer.
    #[test]
    fn the_shipped_rl_manifest_runs_with_its_mounts() {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../claude_mcp_servers/rl_reranker/vct-module.json");
        let raw = std::fs::read_to_string(&path).expect("shipped RL manifest");
        let manifest = crate::manifest::ModuleManifest::from_json(&raw).expect("parses");
        let ctx = PlaceholderCtx::new(&manifest.id);
        let data = ctx.vct_data.display().to_string();
        let want_mounts: Vec<String> = ["state", "logs", "global"]
            .iter()
            .map(|d| format!("{}/vct-rl-reranker/_bundled/{}:/data/{}:Z", data, d, d))
            .collect();
        let mounts = |args: &[String]| -> Vec<String> {
            args.windows(2)
                .filter(|w| w[0] == "-v")
                .map(|w| w[1].clone())
                .collect()
        };

        // podman >= 4.3 (the version injected — the live probe would make
        // the answer depend on this machine's podman): keep-id ONTO the
        // image user, in BOTH builders.
        let project = make_project();
        {
            let _v =
                crate::services::host_user_mapping::with_podman_version_for_thread(Some((4, 9)));
            let podman = build_podman_run_args_global(
                &manifest,
                &ctx,
                11450,
                "vct-rl-reranker",
                "localhost/vco-rl-reranker:0.3.1-cpu",
                "podman",
                None,
                &[],
            )
            .unwrap();
            assert_eq!(mounts(&podman), want_mounts);
            assert!(
                podman
                    .iter()
                    .any(|a| a == "--userns=keep-id:uid=1000,gid=1000"),
                "{podman:?}"
            );

            // The per-project builder (same manifest fields) carries them too.
            let per = build_podman_run_args(
                &manifest, &ctx, &project, 11533, "c", "img:1", "podman", None,
            )
            .unwrap();
            assert_eq!(mounts(&per), want_mounts);
            assert!(
                per.iter()
                    .any(|a| a == "--userns=keep-id:uid=1000,gid=1000"),
                "{per:?}"
            );
        }

        // Review W5 M2: podman < 4.3 (Ubuntu 22.04's 3.4) and an unreadable
        // version never get `keep-id:uid=` (podman 3.4 refuses the whole
        // run): plain keep-id + `--user <host uid>:<gid>`, in BOTH builders.
        for version in [Some((3, 4)), None] {
            let _v = crate::services::host_user_mapping::with_podman_version_for_thread(version);
            let global = build_podman_run_args_global(
                &manifest,
                &ctx,
                11450,
                "vct-rl-reranker",
                "localhost/vco-rl-reranker:0.3.1-cpu",
                "podman",
                None,
                &[],
            )
            .unwrap();
            let per = build_podman_run_args(
                &manifest, &ctx, &project, 11533, "c", "img:1", "podman", None,
            )
            .unwrap();
            for args in [&global, &per] {
                assert_eq!(mounts(args), want_mounts);
                assert!(
                    !args.iter().any(|a| a.starts_with("--userns=keep-id:")),
                    "{version:?} {args:?}"
                );
                assert!(
                    args.iter().any(|a| a == "--userns=keep-id"),
                    "{version:?} {args:?}"
                );
                #[cfg(unix)]
                assert!(
                    args.windows(2).any(|w| w[0] == "--user"),
                    "{version:?} {args:?}"
                );
            }
        }
    }
}

/// The parity fixture's data fields, read ONE way by both Rust legs of
/// `tests/fixtures/container_runtime_parity.json` (this module's tests and
/// `runtime.rs`'s) — they carried a copy each before R11.
#[cfg(test)]
pub(crate) mod parity_fixture {
    use std::path::{Path, PathBuf};

    /// One runtime's stub for a `container_runtime_parity.json` scenario,
    /// serving the SAME argv grammar the Python harness `_probes` doubles:
    /// version / info / compose rc by list membership, the listings by
    /// `vco_data_kind` (R11 L2), unlistable listings exit 1, and a
    /// `probe_unknown` runtime sleeps past every probe timeout (the probes
    /// themselves bound the wait). No file at all when the runtime is not
    /// `on_path` — the child's PATH holds only the stub dir, so absence IS
    /// "not found". MUST MATCH `tests/test_container_runtime_ssot.py::_probes`.
    pub(crate) fn write_parity_stub(bin_dir: &Path, rt: &str, sc: &serde_json::Value) {
        let in_list = |key: &str| {
            sc.get(key)
                .and_then(|v| v.as_array())
                .map(|a| a.iter().any(|n| n.as_str() == Some(rt)))
                .unwrap_or(false)
        };
        let path = bin_dir.join(rt);
        if !in_list("on_path") {
            return; // not installed as far as the child can tell
        }
        let body = if in_list("probe_unknown") {
            // The stall must survive the child's stub-only PATH (`sleep`
            // itself would not be found there — and a failed `sleep`
            // falls through to `exit 0`, silently "answering" the probe).
            "#!/bin/sh\n/bin/sleep 25 || /usr/bin/sleep 25\nexit 0\n".to_string()
        } else {
            let rc = |key: &str| if in_list(key) { 0 } else { 1 };
            // `kind` (the Python harness's own derivation): the scenario's
            // explicit `vco_data_kind`, else `running` for `vco_data_under`.
            let kind = sc
                .get("vco_data_kind")
                .and_then(|v| v.get(rt))
                .and_then(|v| v.as_str())
                .map(str::to_string)
                .unwrap_or_else(|| {
                    let under = sc
                        .get("vco_data_under")
                        .and_then(|v| v.get(rt))
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false);
                    if under {
                        "running".to_string()
                    } else {
                        "none".to_string()
                    }
                });
            let unlistable = in_list("vco_data_unlistable");
            let listing = |out: &str| {
                if unlistable {
                    "exit 1".to_string()
                } else {
                    format!("echo '{}'; exit 0", out)
                }
            };
            let ps_a = if kind == "running" || kind == "stopped" {
                "vco_weaviate"
            } else {
                "someone_elses_ollama"
            };
            let ps_r = if kind == "running" {
                "vco_weaviate"
            } else {
                ""
            };
            let vols = if kind != "none" {
                "vco_weaviate_data"
            } else {
                "someone_elses_data"
            };
            // `ps -a` covers the `--no-trunc` full-ID form too (the harness
            // treats every `ps -a*` alike); `echo` supplies the newline a
            // `printf %s 'x\n'` would leave literal.
            format!(
                "#!/bin/sh\ncase \"$1\" in\n  version) exit {version_rc} ;;\n  info) exit \
                 {daemon_rc} ;;\nesac\ncase \"$1 $2\" in\n  \"compose version\") exit \
                 {compose_rc} ;;\n  \"ps -a\") {ps_a} ;;\n  \"ps --format\") {ps_r} ;;\n  \
                 \"volume ls\") {vols} ;;\nesac\nexit 0\n",
                version_rc = rc("version_ok"),
                daemon_rc = rc("daemon_ok"),
                compose_rc = rc("compose_subcommand_ok"),
                ps_a = listing(ps_a),
                ps_r = listing(ps_r),
                vols = listing(vols),
            )
        };
        std::fs::write(&path, body).expect("stub written");
        super::super::runtime_verdict::contract_support::make_executable(&path);
    }

    /// The scenario's install root — the same layout the Python harness's
    /// `_install_root` builds: `state/install/runtime.txt`,
    /// `state/install/runtime.confirmed`, and (for `bind_data`) an
    /// `infrastructure/.env` relocating Weaviate's data to a non-empty host
    /// folder (`"all"` relocates Ollama's and the code_embed cache's too).
    pub(crate) fn parity_root(dir: &Path, sc: &serde_json::Value) -> PathBuf {
        let root = dir.join("install-root");
        std::fs::create_dir_all(&root).unwrap();
        let bind = match sc.get("bind_data") {
            None | Some(serde_json::Value::Null) => false,
            Some(serde_json::Value::Bool(b)) => *b,
            Some(serde_json::Value::String(s)) => !s.is_empty(),
            Some(_) => true,
        };
        let bind_all = sc.get("bind_data").and_then(|v| v.as_str()) == Some("all");
        if bind {
            let folder = root.join("weaviate-folder");
            std::fs::create_dir_all(&folder).unwrap();
            std::fs::write(folder.join("classifications.db"), "x").unwrap();
            std::fs::create_dir_all(root.join("infrastructure")).unwrap();
            let mut lines = format!(
                "VCT_WEAVIATE_DATA_SOURCE={}\nVCT_WEAVIATE_VOLUME_NAME=\n",
                folder.display()
            );
            if bind_all {
                for (key, name) in [
                    ("VCT_OLLAMA_DATA_SOURCE", "ollama-folder"),
                    ("VCT_CODE_EMBED_CACHE_SOURCE", "code-embed-folder"),
                ] {
                    let d = root.join(name);
                    std::fs::create_dir_all(&d).unwrap();
                    std::fs::write(d.join("blob"), "x").unwrap();
                    lines += &format!("{}={}\n", key, d.display());
                }
            }
            std::fs::write(root.join("infrastructure").join(".env"), lines).unwrap();
        }
        if let Some(txt) = sc.get("runtime_txt").and_then(|v| v.as_str()) {
            let d = root.join("state").join("install");
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(d.join("runtime.txt"), format!("{}\n", txt)).unwrap();
        }
        if let Some(c) = sc.get("runtime_confirmed").and_then(|v| v.as_str()) {
            let d = root.join("state").join("install");
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(d.join("runtime.confirmed"), format!("{}\n", c)).unwrap();
        }
        root
    }
}
