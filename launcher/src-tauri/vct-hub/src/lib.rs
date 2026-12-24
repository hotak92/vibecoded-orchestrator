//! vct-hub — detached HTTP server for VCT.
//!
//! Library surface so integration tests and the binary share the same
//! module tree. v0.2.21 Step 4 ported these from
//! `launcher/src-tauri/src/hub/` into this crate so the hub becomes a
//! free-standing binary that doesn't depend on Tauri at all.
//!
//! Modules:
//!   * `auth`               — bearer-token middleware + token persistence
//!   * `db`                 — hub.db SQLite store (app-registry/messages)
//!   * `api`                — message-bus + app-registry routes
//!   * `cli_api`            — generic CLI proxies (license/telemetry/etc)
//!   * `config_api`         — project-config resolver (v0.2.21 Step 14)
//!   * `lifecycle_api`      — services + per-module lifecycle routes (v0.2.21 Step 15)
//!   * `modules_api`        — module install + secrets resolver routes
//!   * `project_state_api`  — project state mirror of Tauri commands
//!   * `server`             — wiring: bind, layer order, port discovery
//!
//! Supervisor logic (services-watcher + module-supervisor) does NOT
//! land in this crate during Step 4. See plan §"Step 4 replan
//! (2026-05-20)" — supervisor relocation consolidates into Step 24
//! (Stream B) where it pairs with the module_service supervisor that's
//! already heading to `vct-hub/src/module_supervisor.rs`.

pub mod api;
pub mod auth;
pub mod boot;
// v0.2.92 WP-11 — read-only `GET /api/v1/chat-model-context`, so a CLI or an
// agent can read the version-keyed chat-model context table without opening
// launcher.db (the launcher stays the single writer). The MODEL GATEWAY does
// not use this route: it reads the exported file, deliberately, so it keeps
// working when neither the launcher nor the hub is running.
pub mod chat_model_context_api;
pub mod cli;
pub mod cli_api;
pub mod config_api;
pub mod db;
// v0.2.95 (R5c): supervision for the MODEL GATEWAY process. Sibling of
// `infra_watchdog` rather than a row in it — that module's service list is an
// allowlist where every name reaches `compose up <name>`, and the gateway is
// a process healed through `python -m vco_lib.gateway_ensure`. Probes
// `/health` on the resolved port; on a miss it spends one of a bounded number
// of ensure attempts, then persists a condition the launcher's Services card
// renders instead of retrying forever.
pub mod finetune_liveness;
pub mod gateway_watchdog;
// v0.2.91 wave 5 residual close — real enforcement for the two hub routes
// that toggle a project hook (`project_state_api::patch_hook` and
// `cli_api::set_hook_enabled`, the latter reachable from the shipped
// `vct-cli hooks enable/disable` CLI). Drives the same `vco_lib.hooks_settings`
// writer decision #27 introduced for the launcher GUI's Hooks tab — see the
// module doc for why the hub needs its own (documented) caller of it.
pub mod hooks_enforcement;
// v0.2.54 Track J — shared JSON error envelope, extracted from four
// byte-identical `error_response` copies in the *_api modules.
pub mod http_error;
// v0.2.69 (hub-staleness home #3): build identity (git fingerprint +
// version) for the identity-aware start path and the /health endpoint.
pub mod identity;
// v0.2.62: continuous infra-container watchdog. Spawned from
// `server::start_hub_server`; restarts down `vco_weaviate` /
// `vco_local_models` / `vco_code_embed` that VCO manages (not user-adopted /
// paused), with crash-loop backoff. The launcher-only path used to be
// the sole restarter (boot-time + SessionStart hook), so a mid-session
// infra death went unhealed until the launcher restarted.
pub mod infra_watchdog;
pub mod lifecycle;
pub mod lifecycle_api;
pub mod lockfile;
// v0.2.107: ends a stdio MCP server that is alive with a stale heartbeat
// (runs inside the infra watchdog's tick).
pub mod mcp_liveness;
pub mod mcp_tool_grants_api;
pub mod module_identity;
// v0.2.111: a running global module container follows its manifest env.
pub mod module_env_follow;
// v0.2.97 (lane V): the `runtime.health_check` poller — module up/down/unknown.
pub mod module_db_api;
pub mod module_health;
pub mod module_supervisor;
pub mod modules_api;
// v0.2.106 (owner ruling 2026-11-11): the hub owns how long Ollama keeps a
// model loaded — unloads idle models, serves the Services card's model list.
pub mod local_models_lifetime;
// v0.2.111 PN-5: the hub holds the NATIVE local model server (Windows /
// macOS) as its child when the `local_models` row is `backend = 'native'`:
// starts it from `launch.json`, restarts it once, then records a deferral.
pub mod local_models_native;
// v0.2.76 Part 4 — per-project resolver tokens (`hub.token.<id>`) minted
// at startup so `/env` + `/config` callers present a project-scoped
// credential instead of the coarse hub-wide `hub.token`.
pub mod project_state_api;
pub mod project_tokens;
pub mod retrieval_tuning_io;
pub mod rl_events_api;
pub mod secrets_api;
pub mod server;
// v0.2.112 (fix wave C): the hub's ONE in-process shutdown trigger — set by
// the signal path and by `POST /api/v1/internal/shutdown`, awaited by the
// binary's `main.rs` before the one graceful shutdown sequence.
pub mod shutdown;
// v0.2.112 (fix wave C): `vct-hub --stop` — the shutdown request `--stop`
// sends on Windows and the stop decision both OSes run (`lifecycle::stop`).
pub(crate) mod stop_request;
pub mod weaviate_probe;
pub mod weaviate_schema_probe;

/// Helpers shared by the hub crate's test modules.
#[cfg(test)]
pub(crate) mod test_support {
    /// PIN (v0.2.112): `/projects/{id}/env` and the secrets migration walk
    /// the home for sibling launcher databases
    /// (`secret_active::discover_other_launcher_dbs`) on every request. A
    /// fixture that serves them must be spawned while a
    /// `vct_launcher_core::test_env` state-dir guard is held — its scratch
    /// dir is the test home — or each request opens the developer's REAL
    /// `~/.vct*/launcher.db` (measured on Windows 11: 82 rewrites of the real
    /// `launcher.db-shm` in one run). Fails, naming the fixture, when the
    /// test took no guard. Call it first thing in the fixture.
    pub(crate) fn require_test_home(fixture: &str) {
        assert_eq!(
            vct_launcher_core::test_env::test_home_override_problem(),
            None,
            "{fixture}: this fixture serves the sibling-launcher walk; take a \
             `vct_launcher_core::test_env::state_dir_guard()` BEFORE calling it"
        );
    }
}
