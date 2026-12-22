//! Container-runtime infrastructure shared between launcher GUI + vct-hub.
//!
//! v0.2.21 split out of the launcher's `services/` directory. Only the
//! runtime-agnostic / Tauri-free helpers live here; the launcher's
//! `services/settings_json_watcher.rs` and `services/watcher.rs` (the
//! GUI-side supervisor) remain in the launcher crate.

// v0.2.97: `picker` (the v0.2.7 container picker) is RETIRED. Candidate
// detection — containers, native processes, upstream-default ports, VCO-data
// fingerprints probed on each candidate's OWN port — is one Python detector,
// `vco_lib/service_detection.py`, which the launcher calls through
// `vco_lib_bridge` (`python -m vco_lib.service_endpoints candidates --json`).
pub mod runtime;

// v0.2.97 R12 (owner ruling "Consolidate now"): the ONE Rust client for
// `python -m vco_lib.runtime_reconcile decide --json` — every post-install
// Rust surface asks it for the container-runtime verdict instead of
// mirroring the reconcile rules. The pre-install onboarding wizard keeps a
// minimal version probe (see `commands::installer::detect_runtime_version`).
pub mod runtime_verdict;

// v0.2.83 WP-B6: cross-writer file lock for the `UPDATE_DEFERRED.{md,json}`
// read-modify-write cycle. The Python emitter (`vco_lib.deferral_emit`) holds an
// exclusive `flock` on `<folder>/.claude/context/.update-deferred.lock`; the
// launcher's DIRECT `std::fs` deferral writers (which run mid-update when Python
// can't be assumed) acquire the SAME lock via `lock_folder` so the two languages
// serialize instead of clobbering each other. POSIX `flock`, best-effort no-lock
// on Windows (symmetric with the Python side). `LOCK_REL` is string-pinned to the
// Python constant by `tests/test_deferral_lock_parity.py`.
pub mod deferral_lock;
// v0.2.100 (WP-06): the ONE Rust bridge to `vco_lib.deferral_emit`, shared by
// the launcher (re-exported from its `services::deferral`) and the hub.
pub mod deferral_bridge;

// v0.2.112: "is this pid the hub?", asked before every forced stop.
pub mod hub_identity;

// v0.2.97 R12-bis P2-1: the ONE allowlist of env keys a scrubbed child
// receives after `env_clear()` — the shared home/temp/system family.
// Three hand-rolled shapes (runtime_verdict's decide child,
// vco_lib_bridge's sandbox, container_runtime's reserved-name table) read
// THIS table now; none may hand-roll a fourth.
pub mod child_env;

// v0.2.103: the ONE Rust spawner of `python -m vco_lib.container_engine_start
// ensure` (the container-engine auto-start CLI) — used by BOTH the hub's
// startup and the launcher's setup, so the two spawn the identical argv with
// identical detach semantics. The start LOGIC is Python-only.
pub mod engine_autostart;

// v0.2.97: `adoption` (the `<vct_root_dir>/services.toml` reader/writer) is
// RETIRED. What a service is — VCO-managed, an adopted container, an adopted
// URL — is its launcher.db `service_endpoints` row (`crate::db::service_endpoints`,
// written only by `vco_lib.service_endpoints`). The v0.2.97 update imports a
// `services.toml` once (`vco_lib.service_reconcile`) and renames it; no Rust
// code reads it any more.

// v0.2.97 (lane W): where the three core services are reached — the ONE
// resolver behind the hub's `/config` and the launcher's project env
// projection (they had computed the Weaviate URL two different ways). Mirrored
// by `vco_lib/service_endpoints.py`; both run
// `tests/fixtures/service_endpoint_parity.json`.
pub mod service_endpoints;

// v0.2.97 (service endpoints SE-4): the services snapshot — ONE wire shape
// for the launcher's `services_status` and the hub's `/services/status`
// (the hub used to hand-mirror the launcher's structs), built from the rows.
pub mod service_status;

// v0.2.106 (owner ruling 2026-11-11): how long Ollama keeps a model loaded —
// the shared table, Preferences key and duration parser behind the hub's
// unloader (`vct_hub::local_models_lifetime`) and the launcher's Preferences field.
pub mod local_models_lifetime;

// v0.2.111 (llama.cpp migration): the "Keep loaded" list — the models the hub
// never unloads for being idle — and VCO's model table it names (the rows the
// hub and the Preferences field read; `vco_lib/local_model_server/registry.py`
// is the validating reader every Python caller goes through).
pub mod local_models_keep_loaded;

// v0.2.97 (R7a F7): the ONE service-probe HTTP client rule — no redirect is
// followed, only a 2xx is "answers" (mirror of vco_lib/service_probe_http.py).
pub mod probe_http;
// v0.2.111 NETX: the local model server API key for Rust clients (path via
// the Python bridge; one `authorize` for every request).
pub mod local_models_key;

// v0.2.97 (R7b F19): the ONE client for a request to this machine — the hub,
// the gateway, a module's loopback port, VCO's own services: no proxy, no
// redirects, the caller's timeout.
pub mod loopback_http;

// v0.2.97 (SE-4 × SE-3): the `compose up` argv for an explicit service list —
// the ONE rule is Python's (`vco_lib.service_lifecycle.compose_up_args`:
// `--no-deps`, `--profile gpu` for code_embed, nothing for an empty list);
// the launcher and the hub watchdog call it, never hand-build `up -d <svc>`.
pub mod compose_args;

// v0.2.47: shared per-paid-module container helpers. Previously two
// near-identical copies lived in launcher/src/commands/module_service.rs
// and vct-hub/src/module_supervisor.rs; the drift between them caused
// the supervisor-image-resolution-variant-gap bug fixed in this release.
// See knowledge/concepts/supervisor-image-resolution-variant-gap-2026-06-04.md.
// v0.2.97 R12: the WHICH-RUNTIME decision moved to Python
// (`runtime_verdict::decide`); what stays here is the module plane's
// container plumbing (run args, image refs, pulls, the reaper) and the
// ownership guard.
pub mod container_runtime;
// v0.2.111: the global RL reranker's port + embedding space, checked
// against the shipped manifest / Dockerfile / compose (tests only).
#[cfg(test)]
mod rl_global_port_contract;
// v0.2.106 (review W5 M2): the host-user mapping for module containers —
// podman-version-aware (`keep-id:uid=` needs podman >= 4.3).
pub mod host_user_mapping;
// v0.2.106: the ONE local image build for `container_build` modules (the
// RL reranker) + the start-path "image missing → rebuild" guard, shared by
// the installer (`commands::bundled_modules::build_and_materialize`) and
// both module-start paths (launcher `module_service`, hub
// `module_supervisor`).
pub mod container_build;
// Where an image pull is, read from the engine's layer lines (pure); fed by
// `container_runtime::bounded_authed_pull_reporting`.
pub mod image_pull_progress;
// v0.2.112: the ONE Rust bridge to `vco_lib.cuda_build` (which CUDA PyTorch
// build the machine's GPU needs), asked by both callers of the build above.
pub mod cuda_build;
// v0.2.100 (WP-06, AD-5/AD-12): container ownership from real labels — the ONE
// Rust home of the compose/launcher label keys, the watchdog's and the
// reaper's ownership verdicts, and the guarded compose verb's Rust caller.
pub mod container_ownership;
// v0.2.100 (WP-06, F-W3-12): the ONE hub liveness probe.
pub mod gpu_mode;
pub mod hub_health;

// v0.2.95: the model gateway's port/file/service constants and the resolution
// chain over them. Extracted from THREE Rust copies — the launcher's Services
// card, the hub's gateway supervisor, and the hub's `/services/status`
// skeleton, which had simply hard-coded 11436 and therefore reported a health
// URL nothing served on any machine whose gateway had fallen back. The module
// is pure (env + two small file reads via `crate::paths::vct_root_dir`) and
// carries the parity test against the daemon's own `model_router/config.py`.
pub mod model_gateway_port;

// v0.2.97 (lane T): where the running vct-hub listens (`hub.port` →
// `$VCT_HUB_PORT` → 7700). Moved out of `vct_hub::module_supervisor` so the
// manifest placeholder `{hub_port}` resolves through the same ladder that
// builds a container's `VCT_HUB_BASE_URL`, instead of a second copy.
pub mod hub_port;

// v0.2.54 Track I: per-boot bearer-token primitives (generate /
// persist-0o600 / constant-time-compare / Bearer parse). Extracted
// from vct-hub's auth.rs so every local HTTP surface reuses the same
// implementation as hub.token (the first second-surface consumer was
// the v0.2.102-deleted diagrams local server's diagrams.token).
pub mod boot_token;
// The one current-process SID resolver for Windows ACLs and boot tasks.
pub mod windows_identity;

// v0.2.62: shared pause-marker mechanism for the hub-side infra watchdog.
// The CONSUMER (vct-hub::infra_watchdog) and the PRODUCER (the launcher's
// service_stop / services_stop_all commands) are SEPARATE processes; both
// must resolve the SAME `<vct_root>/state/watchdog-paused/<service>` path.
// Keeping the path logic here (not duplicated as a string in each crate)
// is what makes the deliberate-stop signal actually reach the watchdog —
// the BLOCKER-1 remediation (marker had a consumer but no producer).
pub mod watchdog_pause;
// v0.2.111 PN-5: the supervised-child core (pid file, `/health`, ONE
// respawn, stop only a held child) shared by the launcher's model-gateway
// child and the hub's native local model server child.
pub mod child_supervision;
// v0.2.111: the hub's native-child stop/probe budgets and the launcher's
// matching HTTP timeout, derived in one home.
pub mod native_lifecycle_timing;
// v0.2.100 WP-02 (AD-2): the ONE install-root resolver (cached root, then a
// bounded identity-checked exe walk; standby-aware, never writes launcher.db
// while install.py holds it). Every launcher/hub root resolver delegates here.
pub mod install_root;
// The `--rewrite-stale-mcps` CLI and GUI stale-MCP scans share this ONE
// decision: an existing marker parent is an orchestrator clone, or an absent
// one belongs to an entry positively identified as VCO's own.
pub mod stale_mcp;
// v0.2.102 W6-B2: the ONE `KEY=VALUE` env-file reader — the launcher's
// `.claude/env` / `infrastructure/.env` reads and the hub watchdog's
// `CODE_EMBED_IN_STACK` marker read share it.
pub mod env_file;
