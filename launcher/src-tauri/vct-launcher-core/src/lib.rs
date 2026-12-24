//! vct-launcher-core
//!
//! Shared library for the vct-launcher Tauri GUI binary and the vct-hub
//! detached binary. Holds data, manifest parsing, secrets access, path
//! resolution, runtime detection — anything both binaries need.
//!
//! Migrated from `launcher/src-tauri/src/` in v0.2.21 (Step 3d). The
//! launcher and hub both depend on this crate via path dependencies in
//! their respective Cargo.toml.

// The one place long-running operations report into (tray icon, tray
// panel, in-page progress lines). See `launcher/docs/ACTIVITY.md`.
pub mod activity;
// The one reader of `analyze_code_graph.py --json-progress` (code-graph
// build, Re-analyze, extra-folder sync) and the two lines shown for a walk.
pub mod analyzer_progress;
pub mod bundled_manifests;
pub mod bundled_versions;
// v0.2.92 WP-13: the ONE "what did this probe establish?" shape —
// `Ok | NotApplicable | Unknown{error}`. Replaces the `*_ok: bool` +
// `*_error: Option<String>` pair that could not say "not applicable" and
// whose ABSENCE the frontend read as healthy. Lives here (not in the
// launcher app crate) because both the launcher's update surfaces and any
// future hub-side probe need the same three-way answer.
pub mod check_state;
// v0.2.84 P2 (D1): the ONE collection-naming rule (KG / dev / diagrams),
// binding-first + suffix-swap + slug-fallback, NO Weaviate probing. The
// single Rust home; BOTH vct-hub's `config_api` AND the launcher app crate's
// `project_env_settings::populate` delegate here so the dev-collection name
// can never drift across the three writers again (the v0.2.83 dogfood P2
// finding). The `sanitize_collection_prefix` slug-sanitizer was promoted
// here from `config_api.rs` (one home); the hub re-exports it.
pub mod collection_naming;
pub mod config;
pub mod db;
// v0.2.91 WP-B: compile-time mirror of `vco_lib/deferral_conditions.toml` so
// the launcher can classify a deferral's DISPOSITION on a boot path without a
// Python subprocess. Drift-locked to the Python loader by
// `tests/deferral_registry_parity.rs`.
pub mod deferral_registry;
// v0.2.49: shared license + machine-binding helpers used by the launcher
// GUI AND vct-hub. Promoted out of the launcher crate so the hub-side
// supervisor (Phase 3 auth port) can call the same keychain read +
// machine_id_hash as the install path. See knowledge/concepts/
// supervisor-image-resolution-variant-gap-2026-06-04.md.
pub mod licensing;
// The two progress lines of an install.py run, folded from its [VCO-EVENT]
// lines (numbered step = line 1, anything inside it = line 2).
pub mod install_lines;
// Run a child and report its output line by line while it runs; the pure
// helpers a two-line progress display needs (display line, throttle, bytes).
pub mod line_stream;
// v0.2.91 (#21): diagnostic log-level resolution + the ONE tracing
// subscriber installer. Lives here rather than in either binary because
// BOTH `vct-launcher` and `vct-hub` need the same precedence rule
// (VCO_LOG_LEVEL > app_state `logging.level` > INFO) and the same
// stderr/compact subscriber. Two copies would drift, and the level a
// user picks in Preferences would then mean different things in the two
// processes.
pub mod logging;
pub mod manifest;
// v0.2.83 WP-B4: cross-language MCP scan/registration rule table loader.
// Promoted into the core crate (like `bundled_versions`) so BOTH the
// launcher app crate's `mcp_registration.rs` AND this crate's
// `db/project_mcp_servers.rs` can read the same committed
// `vco_lib/mcp_scan_rules.toml` (one home for the rule DATA). Rust embeds
// the .toml at compile time via `include_str!`; Python parses the same file.
pub mod mcp_scan_rules;
// v0.2.108 HFKILL: the MCP liveness heartbeat's location and freshness rule —
// one home for the hub's watchdog and the launcher's boot orphan reaper.
pub mod mcp_heartbeat;
// v0.2.97 (review R6 round 2): the `requirements.depends_on` reader — one home
// for the install/update/enable gate and validate-manifest's known-id rule.
pub mod module_deps;
pub mod module_setting_bindings;
pub mod module_settings_schema;
// v0.2.97 (lane V): the one reader of `runtime.env_from_settings` — the
// settings a spawned module process receives.
pub mod module_settings_env;
// v0.2.97 (lane V round 2): the one reader of `runtime.env_from_secrets` and the
// permission-gated lookup of a module-declared secret (shared with the hub's /env).
pub mod module_secrets_env;
pub mod orchestrator_manifest;
pub mod paths;
pub mod process;
// v0.2.81 GAP-CG-3: canonical project-name → Weaviate-class-prefix
// sanitizer. Promoted from the launcher app crate so vct-hub's
// config_api can call the SAME rule for its code-graph prefix fallback
// (was a divergent inline sanitizer over the slug). The app crate
// re-exports this via `pub use vct_launcher_core::project_naming;`.
pub mod project_naming;
pub mod python_resolve;
pub mod registered_modules;
pub mod registry;
// v0.2.106 (review H1): the JSON key of the project id in the removal report
// — read by both the hub (which checks the report) and the launcher crate's
// wire test (which proves the real struct serializes under it).
pub mod removal_report;
// v0.2.100 W5R-02: the RL scoring lock — Rust reader of the one home,
// `vco_lib/rl_scoring_lock.toml` (Python parses the same file).
pub mod rl_scoring_lock;
// v0.2.106 (owner 2026-11-12): RL scoring's default follows the bundled
// weights — Rust caller of the one decision, `vco_lib/rl_scoring_default.py`.
pub mod rl_scoring_default;
// v0.2.106: the machine-global ACTIVE_EMBEDDING resolution (hub + launcher +
// the RL scoring default share it).
pub mod active_embedding;
// v0.2.80 A4: the single-line secret-value shape predicate lives in core so
// the `secrets::set` write chokepoint (this crate) can call it; the app crate
// re-exports it from here. See `secret_value_shape.rs` header.
pub mod secret_value_shape;
pub mod secrets;
// v0.2.102 (review N2): the keychain pacing + bounded-worker machinery,
// extracted wholesale from `secrets` (pure move, no behaviour change).
// `pub(crate)`: only `secrets` (same crate) reaches it — external code keeps
// using the guarded `secrets::*` chokepoint, and `secrets` re-exports the
// items its callers already name. See `secrets_worker.rs` header.
pub(crate) mod secrets_worker;
// v0.3.0: tier-2 file-store (`$VCT_SECRETS_DIR`, default `~/.vct-secrets`)
// location + presence probes. The ONE home for the launcher's knowledge of
// the store the sanctioned resolvers fall back to when the keychain misses;
// three divergent copies of the path resolution preceded it. See the module
// header for why a keychain-only probe was actively harmful.
pub mod secrets_file_store;
// v0.3.0 (WP-K): Linux-only persistent Secret-Service connection for the
// keychain arm. Holds ONE process-wide D-Bus session (mutex-guarded,
// reconnect-on-broken) so the daemon sees a long-lived client reused across ops
// instead of a connect/disconnect per op — a mitigation of the gnome-keyring
// disconnect-mid-dispatch fragility. `secrets` routes its Linux get/set/delete
// AND its Background lock probe through this module; Windows/macOS keep using
// `keyring::Entry`. `pub(crate)`: only `secrets` (same crate) may reach the raw
// primitives — external code uses the guarded `secrets::*` chokepoint (K-3;
// pinned by `raw_ss_write_primitives_and_module_confined_to_secrets_and_lib`).
#[cfg(target_os = "linux")]
pub(crate) mod secrets_ss_connection;
pub mod services;
pub mod state;
#[cfg(any(test, debug_assertions))]
pub mod test_env;
// The one removal of a container a test really started (resolved runtime,
// then podman and docker), shared by the launcher and hub fixtures.
#[cfg(any(test, debug_assertions))]
pub mod test_containers;
// v0.2.111: the one `tracing` capture tests assert logged output with.
#[cfg(any(test, debug_assertions))]
pub mod test_logs;
pub mod time;
pub mod types;
// v0.2.100 F-W4-09: the one byte-size rendering.
pub mod units;

// v0.2.105 ("lazy-load counts"): the ONE home for Weaviate class counts —
// the live Aggregate fetch, the launcher.db count cache, and the
// live-vs-cached decision that keeps the launcher's KG/codegraph pages
// and the hub's CLI twins from counting (and so lazy-loading into RAM)
// every collection on the machine at every render.
pub mod weaviate_counts;
// v0.2.100 WP-01: the ONE Rust version parser/comparator (strict X.Y.Z, owner
// ruling Q7). Replaces seven private copies in the launcher crate; shares its
// case table with vco_lib/version_compare.py and launcher/src/lib/version-compare.ts.
pub mod version;
