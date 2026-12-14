// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! Hub-side infra-container watchdog (v0.2.62).
//!
//! ## Why this module exists (real incident)
//!
//! `vct-hub` is the always-on background service — it outlives the
//! launcher GUI. Until v0.2.62 it supervised only PAID-MODULE containers
//! (`module_supervisor.rs`), never the infra stack. The infra containers
//! — `weaviate` / `local_models` / `code_embed` (container names
//! `vco_weaviate` / `vco_local_models` / `vco_code_embed`, see
//! `infrastructure/docker-compose.yml`) — are brought up only at launcher
//! startup and by the `SessionStart` hook `ensure-containers.sh`. So when
//! an infra container died or was stopped mid-session, NOTHING restarted
//! it until the launcher itself was restarted. KG/code-graph search,
//! embeddings, and the whole MCP surface silently degrade in the
//! meantime.
//!
//! This module spawns a periodic `tokio` task from
//! `server.rs::start_hub_server()` that, every tick, checks each
//! canonical infra service and heals it when it is DOWN — starting VCO's
//! own existing container by name, or creating a missing one through the
//! guarded path (the `launch-claude-mcp-stack` wrapper, else the guarded
//! `vco_lib.service_lifecycle up` verb; see "Ownership and a verified
//! post-condition" below) — but only when VCO actually manages it and the user hasn't
//! deliberately paused or adopted it, and only when the user's global
//! auto-restart toggle is still enabled.
//!
//! The same tick also runs [`crate::mcp_liveness`] (v0.2.107): it ends a VCO
//! stdio MCP server that is alive with a stale heartbeat, so its client
//! (Claude Code) sees EOF and starts a fresh one. It is part of this tick —
//! one scheduler — and follows the same opt-out and auto-restart toggle.
//!
//! ## Guard rails (the watchdog must never fight a deliberate decision)
//!
//! A tick is SKIPPED entirely when the user disabled auto-restart
//! (`launcher.services_watcher_enabled == false` in launcher.db — the
//! SAME toggle the launcher's own services watcher honors, so one
//! user-facing switch disables BOTH restarters; see [`watcher_enabled`]).
//!
//! Within an enabled tick, a service is restarted ONLY when ALL hold (see
//! [`service_eligible_for_restart`]):
//!   1. the container is DOWN (authoritatively not-running — a transient
//!      probe error SKIPS the service this tick rather than treating it as
//!      down, see [`ContainerProbe`]; this mirrors the launcher watcher's
//!      restart-storm guard), AND
//!   2. VCO MANAGES it — its launcher.db `service_endpoints` row is
//!      `vco_managed` and `enabled` (or there is no row yet: VCO's own
//!      stack). An `adopted_container` / `adopted_external` row is someone
//!      else's service and is NEVER touched; a stop by its owner is
//!      respected (see [`supervision_for`]). Until v0.2.97 this read
//!      `services.toml` and healed only `Unresolved` — inert on every
//!      machine where install.py had written `adopt` for VCO's OWN
//!      services. ONE narrow exception (v0.2.105): an `adopted_container`
//!      row with `autostart` — the row the session hooks already start by
//!      name — whose live container carries the INSTALLER's compose project
//!      label (VCO's own stack container, recorded as adopted) is started
//!      BY NAME, never created, never composed ([`heal_adopted_by_name`]).
//!      A container adopted from anyone else is still never touched, AND
//!   3. the service is NOT paused — no marker file at
//!      `<vct_root>/state/watchdog-paused/<service>` (the SHARED marker in
//!      `vct_launcher_core::services::watchdog_pause`, PRODUCED by the
//!      launcher's `service_stop` / `services_stop_all` commands and
//!      CONSUMED here). The pause marker is the explicit "stop restarting
//!      this" signal a deliberate stop drops so the watchdog backs off; a
//!      RAW external stop with no marker DOES get restarted (that is the
//!      desired self-healing behavior), AND
//!   4. the service is actually PART of this install — the CodeSage-only
//!      `code_embed` service legitimately does not exist where no code graph
//!      uses CodeSage or there is no GPU (install's `CODE_EMBED_IN_STACK`
//!      marker; `profiles: [gpu]` in the compose file), so the watchdog must
//!      never try to build/start it there (see [`code_embed_in_stack`]), AND
//!   5. the service has not exhausted its crash-loop budget
//!      (see [`Backoff`]).
//!
//! ## Ownership and a verified post-condition (v0.2.100 WP-06, AD-5)
//!
//! The row is necessary, not sufficient. On 2026-09-29 a row-managed
//! service's stopped container belonged to ANOTHER compose project; the
//! watchdog composed against it, the container disappeared, the create
//! failed, and "restart issued successfully" reset the crash-loop budget.
//! Now [`heal_service`] reads the container's own labels
//! (`vct_launcher_core::services::container_ownership`) and:
//!   * starts (or unpauses) an existing container BY NAME only when it is
//!     VCO's (`Owned`); never composes against it, never removes it;
//!   * leaves a `Foreign` one alone (log + `watchdog_foreign_container`) —
//!     BY DESIGN this includes a container labelled with a LEGACY VCO compose
//!     project (an older install's `claude_mcp_servers` home, say): the
//!     watchdog never heals it, `python install.py --update` is what takes
//!     such a container over, through its compose-identity guard (v0.2.102
//!     NB-R6, recorded — no behaviour change);
//!   * leaves a container a project DECLARED unmanaged alone before any
//!     probe (v0.2.102 W5-A / M3 — `project_infra_declarations`, the
//!     launcher's Identity tab): the explicit form of "not VCO's", for a
//!     project that runs its own Weaviate / Ollama. Declared → untouched
//!     (no inspect, no start, no create); an unreadable declaration list
//!     heals nothing that tick ([`HealOutcome::Unmanaged`]);
//!   * skips the tick when ownership or state cannot be read, or when only
//!     podman's storage holds the name;
//!   * composes ONLY a name that exists in neither `inspect` nor
//!     `ps -a --external` — through the wrapper (GPU overlay, `--profile gpu`,
//!     CDI wait; it clears the service through the guarded
//!     `vco_lib.service_lifecycle up` verb first) or, without a wrapper, the
//!     guarded verb itself ([`create_missing`]);
//!   * counts success only when the runtime reports the container running
//!     afterwards ([`verify_running`]) — "issued" and "verified running" are
//!     different log lines, and only the latter resets the backoff.
//!
//! ## Crash-loop backoff
//!
//! A flapping container (image missing, port already bound, OOM) must not
//! be hammered forever. Each service carries a [`Backoff`] with a
//! consecutive-failure counter. The wait between restart ATTEMPTS grows
//! exponentially (45s → 90s → 180s → … capped at ~30 min, see
//! [`backoff_delay_secs`]); after [`MAX_CONSECUTIVE_FAILURES`] failed
//! restarts in a row the watchdog GIVES UP on that service, logs a single
//! clear error (no infinite thrash) and — since v0.2.102 (P299-B3) — writes
//! the `watchdog_gave_up` ledger row naming the service, the attempts, the
//! last error and the remedy, so the give-up reaches the launcher's Updates
//! page instead of only a log. A successful restart (or the service seen
//! running again) resets the counter, clears the give-up state and resolves
//! the row ([`record_gave_up`]).
//!
//! NOTE (NIT-7): because the watchdog gates attempts by counting fixed
//! ticks (it does NOT sleep a variable amount), the backoff schedule is a
//! tick-quantized LOWER BOUND on the wait between attempts — the actual
//! wait is rounded UP to the next whole multiple of the tick interval. At
//! the default 45s interval the schedule lands exactly on tick
//! boundaries; a custom interval that doesn't evenly divide a delay just
//! means the Nth attempt fires on the first tick at or after the computed
//! delay.
//!
//! ## Soft-fail everywhere
//!
//! Any watchdog error (no runtime, compose spawn failure, unreadable
//! state file, missing orchestrator clone) is logged and swallowed — the
//! watchdog never panics, never crashes the hub, and never blocks the
//! serve loop. The task is detached; a single bad tick just means the
//! next tick tries again.
//!
//! ## Cross-platform
//!
//! All container ops go through `vct_launcher_core::services::runtime`
//! (podman/docker detection + compose-form) and `CommandExt::silent`
//! (no console-window flash on Windows). No new OS-specific assumptions.

use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::Duration;

use tokio::process::Command;

use vct_launcher_core::db::models::ProjectHost;
use vct_launcher_core::db::service_endpoints::ServiceEndpointRow;
use vct_launcher_core::db::Db;
use vct_launcher_core::process::CommandExt as _;
use vct_launcher_core::services::container_ownership::{
    act_by_name, by_name_verb, first_time, guarded_up, inspect_says_missing,
    installer_compose_project, ownership, read_identity, verify_running, ContainerRunner,
    ContainerState, Ownership, RuntimeRunner, UpReply, UpRequest, VerifyPolicy,
};
use vct_launcher_core::services::deferral_bridge;
use vct_launcher_core::services::install_root;
use vct_launcher_core::services::runtime::{
    detect_runtime_detailed, RuntimeDetection, RuntimeInfo,
};
use vct_launcher_core::services::service_endpoints::{
    adopted_autostart_container, is_compose_managed, lifecycle_container, machine_row, CoreService,
};
use vct_launcher_core::services::watchdog_pause;

use crate::modules_api::LauncherDbHandle;

// ─── Constants ──────────────────────────────────────────────────────────

/// Default seconds between watchdog ticks. Overridable via
/// `VCT_HUB_INFRA_WATCHDOG_INTERVAL_SECS`. 45s balances "notice a dead
/// container reasonably fast" against "don't spam podman/docker inspect".
pub const DEFAULT_INTERVAL_SECS: u64 = 45;

/// Floor for the interval override — values below this (or 0) are coerced
/// up so a typo in the env can't turn the watchdog into a busy-loop.
pub const MIN_INTERVAL_SECS: u64 = 5;

/// Cap on the crash-loop backoff wait (~30 min). After enough
/// consecutive failures the per-attempt wait stops growing here.
pub const BACKOFF_CAP_SECS: u64 = 1800;

/// After this many consecutive failed restart attempts, the watchdog
/// gives up on a service and logs one clear error. Reset on any success.
pub const MAX_CONSECUTIVE_FAILURES: u32 = 5;

/// Env var that disables the whole watchdog when set to `0` / `false`
/// (case-insensitive). Any other value (or unset) → enabled.
pub const ENV_ENABLED: &str = "VCT_HUB_INFRA_WATCHDOG";

/// Env var overriding the tick interval (seconds).
pub const ENV_INTERVAL: &str = "VCT_HUB_INFRA_WATCHDOG_INTERVAL_SECS";

/// Canonical infra services the watchdog supervises, paired with the
/// container name the compose file assigns each (see
/// `infrastructure/docker-compose.yml`). This is the ONLY source of
/// service names the watchdog will act on — an arbitrary string can never
/// reach a `compose up` invocation. Kept in lockstep with
/// `canonical_services()` (launcher) and the compose file's
/// `container_name:` fields.
///
/// v0.2.92 (WP-12): NOT in lockstep with `canonical_service_skeletons()`
/// (hub `lifecycle_api`) any more — that list gained `model_gateway`, which
/// is a process rather than a `vco_*` container. This one must stay
/// containers-only, because every name in it can reach `compose up <name>`.
/// Pinned by `watchdog_never_supervises_the_model_gateway_process`.
///
/// v0.2.95 (R5c): the gateway IS supervised now — by
/// [`crate::gateway_watchdog`], a sibling task that probes `/health` and
/// heals through `python -m vco_lib.gateway_ensure`. It is a separate module
/// precisely so this list keeps its one-sentence meaning. "Absent from this
/// list" therefore means "healed by compose is the wrong verb for it", not
/// "nothing looks after it".
///
/// `(compose_service_name, container_name)`.
pub const CANONICAL_INFRA_SERVICES: [(&str, &str); 3] = [
    ("weaviate", "vco_weaviate"),
    ("local_models", "vco_local_models"),
    ("code_embed", "vco_code_embed"),
];

/// The CodeSage-only service — gated behind `profiles: [gpu]` in the
/// compose file. Where no code graph uses CodeSage (or there is no GPU) the
/// `vco_code_embed` container legitimately does NOT exist, and the watchdog
/// must NEVER try to build/start it there (a stray `up code_embed` would
/// trigger a multi-GB CodeSage image build). See [`code_embed_in_stack`].
pub const GPU_ONLY_SERVICE: &str = "code_embed";

/// app_state key (in launcher.db) that gates the LAUNCHER's own services
/// watcher (`launcher/src-tauri/src/services/watcher.rs`,
/// `APP_STATE_KEY_WATCHER_ENABLED`). The hub watchdog reads the SAME key so
/// ONE user-facing toggle (Preferences → Services) disables BOTH
/// restarters — otherwise a user who turned auto-restart OFF would still
/// get restarts from the hub, and the two restarters would race with
/// different give-up budgets (CONCERN-4). Default ENABLED when the row is
/// absent (matches the launcher watcher's default).
pub const APP_STATE_KEY_WATCHER_ENABLED: &str = "launcher.services_watcher_enabled";

/// Env vars naming the orchestrator install root, used as a fallback when
/// the launcher.db orchestrator-root row is absent/stale (CONCERN-5). These
/// are the SAME vars `templates/hooks/ensure-containers.sh` consults
/// (`VCT_ORCHESTRATOR_ROOT` first, then `VCT_INSTALL_ROOT`). The
/// `infrastructure/docker-compose.yml` existence guard still applies.
pub const ENV_ORCHESTRATOR_ROOT: &str = "VCT_ORCHESTRATOR_ROOT";
pub const ENV_INSTALL_ROOT: &str = "VCT_INSTALL_ROOT";

/// Env `CODE_EMBED_BACKEND` — the pre-v0.2.102 stack signal, consulted only
/// when `infrastructure/.env` carries no `CODE_EMBED_IN_STACK` marker. When
/// `ollama` (case-insensitive) the CodeSage service is NOT part of the stack:
/// the host's code models are served by Ollama (where jina / qwen3 run — not
/// a fallback). See [`code_embed_in_stack`].
pub const ENV_CODE_EMBED_BACKEND: &str = "CODE_EMBED_BACKEND";

// ─── Configuration ──────────────────────────────────────────────────────

/// Resolved watchdog configuration, read once at spawn time from the
/// environment.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct WatchdogConfig {
    /// Whether the watchdog runs at all.
    pub enabled: bool,
    /// Seconds between ticks.
    pub interval: Duration,
}

impl WatchdogConfig {
    /// Build a config from the process environment, applying the
    /// opt-out + interval-floor rules. Pure aside from the env reads;
    /// the parsing logic is unit-tested via [`parse_enabled`] +
    /// [`parse_interval_secs`].
    pub fn from_env() -> Self {
        let enabled = parse_enabled(std::env::var(ENV_ENABLED).ok().as_deref());
        let interval_secs = parse_interval_secs(std::env::var(ENV_INTERVAL).ok().as_deref());
        WatchdogConfig {
            enabled,
            interval: Duration::from_secs(interval_secs),
        }
    }
}

/// Parse the `VCT_HUB_INFRA_WATCHDOG` opt-out value. `0` / `false` /
/// `no` / `off` (case-insensitive, trimmed) → disabled; everything else
/// (including unset / empty) → enabled. Enabled-by-default is the whole
/// point: the watchdog is the safety net.
pub fn parse_enabled(raw: Option<&str>) -> bool {
    vct_launcher_core::config::switch_enabled(raw)
}

/// Parse the interval override into a seconds value, applying the
/// [`MIN_INTERVAL_SECS`] floor. Unset / unparseable → default.
pub fn parse_interval_secs(raw: Option<&str>) -> u64 {
    parse_interval_with(raw, DEFAULT_INTERVAL_SECS, MIN_INTERVAL_SECS)
}

/// The same parse with the default and the floor as arguments.
///
/// v0.2.95: extracted so [`crate::gateway_watchdog`] — which ticks faster
/// than the container watchdog and therefore has its own default — reads its
/// env var through THIS function rather than growing a second copy of
/// "unset means default, too small means floor, garbage means default". The
/// two watchdogs disagree about the numbers, never about the rule.
pub fn parse_interval_with(raw: Option<&str>, default_secs: u64, floor_secs: u64) -> u64 {
    match raw.and_then(|v| v.trim().parse::<u64>().ok()) {
        Some(n) if n >= floor_secs => n,
        Some(_) => floor_secs, // 0 / too-small → floor (no busy-loop)
        None => default_secs,
    }
}

// ─── Pure decision logic ────────────────────────────────────────────────

/// THE core decision: should this service be restarted on this tick?
///
/// Restart iff DOWN **and** compose-managed by VCO **and** not paused. An
/// adopted service is its owner's; a running container needs nothing; a
/// paused service was explicitly told to stay down.
///
/// The crash-loop budget is applied separately by the caller (it depends
/// on mutable per-service state, not on this tick's observation).
pub fn service_eligible_for_restart(running: bool, compose_managed: bool, paused: bool) -> bool {
    !running && !paused && compose_managed
}

/// What the watchdog may do for one service, read from its launcher.db
/// `service_endpoints` row (the ONE machine resolver).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Supervision {
    /// The row lets VCO's compose manage this service (`vco_managed` +
    /// `enabled`, or no row). Necessary, NOT sufficient: whether the live
    /// container is VCO's is read from its labels at heal time
    /// ([`heal_service`], v0.2.100 AD-5).
    pub compose_managed: bool,
    /// The container to probe: the row's name, else the compose default.
    pub container: String,
    /// The row itself (its `compose_project` is the ownership reference).
    pub row: Option<ServiceEndpointRow>,
    /// v0.2.105: an `adopted_container` row with `autostart` — the policy the
    /// session hooks already act on (`vco_lib.service_lifecycle._policy_for`:
    /// started BY NAME, a missing one reported, never re-created). The
    /// watchdog heals such a service mid-session ONLY when its live container
    /// carries the INSTALLER's compose project label, i.e. it is VCO's own
    /// stack container recorded as adopted ([`heal_adopted_by_name`]). A
    /// container adopted from someone else is never touched.
    pub by_name_only: bool,
}

impl Supervision {
    /// May the watchdog act on this service at all (either path)?
    pub fn may_heal(&self) -> bool {
        self.compose_managed || self.by_name_only
    }
}

/// [`Supervision`] for `service` on this machine. `default_container` is
/// the compose file's name for it (from [`CANONICAL_INFRA_SERVICES`]).
pub fn supervision_for(db: &Db, service: &str, default_container: &str) -> Supervision {
    let svc = CoreService::from_name(service);
    let row = svc.and_then(|s| machine_row(db, s));
    let compose_managed = is_compose_managed(row.as_ref());
    Supervision {
        compose_managed,
        by_name_only: !compose_managed && adopted_autostart_container(row.as_ref()).is_some(),
        container: svc
            .and_then(|s| lifecycle_container(s, row.as_ref()))
            .unwrap_or_else(|| default_container.to_string()),
        row,
    }
}

/// What one heal attempt came to (v0.2.100 WP-06, AD-5). Only `Verified`
/// is success; "the command exited 0" never is.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HealOutcome {
    /// The runtime reports the container running after `action`.
    Verified { action: &'static str },
    /// The action failed, or it "succeeded" and the container is not running.
    Failed(String),
    /// The container is not VCO's (its labels say so) — left alone: no
    /// `up`, no `rm`, no `start`.
    Foreign(String),
    /// Could not be decided this tick (unreadable, transitioning, a
    /// storage-only leftover holds the name) — nothing done, no backoff.
    Skipped(String),
    /// Already running when looked at (a race with another starter).
    AlreadyRunning,
    /// A project declared this container unmanaged (v0.2.102 M3) — left
    /// alone before any runtime call: no inspect, no start, no create.
    Unmanaged(String),
    /// v0.2.105: an ADOPTED service the watchdog may only start by name, left
    /// alone — its container is not VCO's own stack container (labels), or it
    /// is missing (an adopted container is reported, never re-created). No
    /// backoff, no foreign-ledger row: adopting someone's container is a
    /// recorded choice, not a fault.
    NotOurs(String),
}

/// Heal ONE stopped/missing service container (AD-5):
///
/// * existing + [`Ownership::Owned`] → `unpause` (paused) / `start` (stopped)
///   BY NAME — never compose against an existing container, never `rm`;
/// * existing + `Foreign` → [`HealOutcome::Foreign`], nothing touched;
/// * existing + ownership `Unknown`, transitioning, unreadable, or a
///   storage-only leftover → [`HealOutcome::Skipped`];
/// * the name exists in neither `inspect` nor `ps -a --external` → `create`
///   (the guarded compose path) — the only compose the watchdog runs;
/// * after any action, [`verify_running`] decides.
///
/// `declared_unmanaged` is the reason when a project declared `container`
/// unmanaged ([`declared_unmanaged_why`]): the outcome is then
/// [`HealOutcome::Unmanaged`] and the runtime is never called.
pub async fn heal_service<R, C, Fut>(
    runner: &R,
    row: Option<&ServiceEndpointRow>,
    container: &str,
    installer_project: Option<&str>,
    declared_unmanaged: Option<&str>,
    create: C,
    policy: VerifyPolicy,
) -> HealOutcome
where
    R: ContainerRunner,
    C: FnOnce() -> Fut,
    Fut: std::future::Future<Output = Result<(), String>>,
{
    if let Some(why) = declared_unmanaged {
        return HealOutcome::Unmanaged(why.to_string());
    }
    let identity = read_identity(runner, container).await;
    let action: &'static str = match &identity.state {
        ContainerState::Running => return HealOutcome::AlreadyRunning,
        ContainerState::Unknown(why) => {
            return HealOutcome::Skipped(format!("state unreadable: {why}"))
        }
        ContainerState::Transitioning(s) => {
            return HealOutcome::Skipped(format!(
                "the runtime reports it '{s}' — already acting on it"
            ))
        }
        ContainerState::StorageOnly => return HealOutcome::Skipped(
            "only podman's storage holds this name (a leftover of a failed unmount): it can be \
                 neither started nor re-created — `python install.py --update` inspects it and \
                 clears it only when provably safe"
                .into(),
        ),
        ContainerState::Missing => {
            if let Err(e) = create().await {
                return HealOutcome::Failed(e);
            }
            tracing::info!(
                container,
                "[vct-hub] infra watchdog: create issued (guarded compose)"
            );
            "create"
        }
        ContainerState::Paused | ContainerState::Stopped(_) => {
            match ownership(row, &identity, installer_project) {
                Ownership::Owned => {}
                Ownership::Foreign { why } => return HealOutcome::Foreign(why),
                Ownership::Unknown { why } => {
                    return HealOutcome::Skipped(format!("ownership unknown: {why}"))
                }
            }
            let verb = by_name_verb(&identity.state).unwrap_or("start");
            if let Err(e) = act_by_name(runner, verb, container).await {
                return HealOutcome::Failed(e);
            }
            tracing::info!(
                container,
                verb,
                "[vct-hub] infra watchdog: {} issued by name",
                verb
            );
            verb
        }
    };
    match verify_running(runner, container, policy).await {
        Ok(()) => HealOutcome::Verified { action },
        Err(e) => HealOutcome::Failed(e),
    }
}

/// v0.2.105: heal ONE stopped service whose row ADOPTED its container
/// (`adopted_container` + `autostart`, [`Supervision::by_name_only`]).
///
/// Narrower than [`heal_service`] on purpose:
/// * ownership is judged against the INSTALLER's compose project only — the
///   row's own `compose_project` records whoever's container was adopted, so
///   "matches the row" would say nothing about VCO; a container labelled with
///   any other project, or with none, is [`HealOutcome::NotOurs`];
/// * a MISSING container is never created (the hooks' `on_missing = report`
///   for an adopted row) — [`HealOutcome::NotOurs`];
/// * the action is `start` / `unpause` BY NAME, then [`verify_running`].
///
/// Why it exists: on a machine whose reconcile recorded VCO's own Weaviate /
/// Ollama as `adopted_container` (seen live 2026-10-29), the session hooks
/// started them at session start but nothing restarted them mid-session.
pub async fn heal_adopted_by_name<R: ContainerRunner>(
    runner: &R,
    container: &str,
    installer_project: Option<&str>,
    policy: VerifyPolicy,
) -> HealOutcome {
    let identity = read_identity(runner, container).await;
    let verb =
        match &identity.state {
            ContainerState::Running => return HealOutcome::AlreadyRunning,
            ContainerState::Unknown(why) => {
                return HealOutcome::Skipped(format!("state unreadable: {why}"))
            }
            ContainerState::Transitioning(s) => {
                return HealOutcome::Skipped(format!(
                    "the runtime reports it '{s}' — already acting on it"
                ))
            }
            ContainerState::Missing | ContainerState::StorageOnly => return HealOutcome::NotOurs(
                "the adopted container does not exist; an adopted container is reported, never \
                 re-created by VCO"
                    .into(),
            ),
            ContainerState::Paused | ContainerState::Stopped(_) => {
                match ownership(None, &identity, installer_project) {
                    Ownership::Owned => {}
                    Ownership::Foreign { why } => {
                        return HealOutcome::NotOurs(format!(
                            "adopted, and not VCO's own stack container: it {why}"
                        ))
                    }
                    Ownership::Unknown { why } => {
                        return HealOutcome::Skipped(format!("ownership unknown: {why}"))
                    }
                }
                by_name_verb(&identity.state).unwrap_or("start")
            }
        };
    if let Err(e) = act_by_name(runner, verb, container).await {
        return HealOutcome::Failed(e);
    }
    tracing::info!(
        container,
        verb,
        "[vct-hub] infra watchdog: {} issued by name (adopted row, VCO's own container)",
        verb
    );
    match verify_running(runner, container, policy).await {
        Ok(()) => HealOutcome::Verified { action: verb },
        Err(e) => HealOutcome::Failed(e),
    }
}

/// Exponential-backoff wait (seconds) before the Nth restart attempt,
/// capped at [`BACKOFF_CAP_SECS`]. `failures` is the count of
/// consecutive failures SO FAR (0 → `base`, 1 → `2*base`, …). Saturating
/// arithmetic so a large `failures` can never overflow — it just pins to
/// the cap.
pub fn backoff_delay_secs(base: u64, failures: u32) -> u64 {
    // 2^failures, saturating: shift overflows past 63 → treat as huge.
    let multiplier: u64 = if failures >= 63 {
        u64::MAX
    } else {
        1u64 << failures
    };
    base.saturating_mul(multiplier).min(BACKOFF_CAP_SECS)
}

/// Per-service crash-loop state. NOT thread-safe by itself — the watchdog
/// owns a `HashMap<String, Backoff>` inside its single task, so no
/// locking is needed.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct Backoff {
    /// Consecutive failed restart attempts since the last success.
    pub consecutive_failures: u32,
    /// True once we have given up (hit [`MAX_CONSECUTIVE_FAILURES`]).
    /// While true the watchdog skips this service entirely until a
    /// future tick observes it running again (external recovery) →
    /// [`reset_on_success`].
    pub gave_up: bool,
}

impl Backoff {
    /// Has the watchdog exhausted its restart budget for this service?
    pub fn is_given_up(&self) -> bool {
        self.gave_up
    }

    /// Should the watchdog ATTEMPT a restart now, given `failures`
    /// attempts already made? Returns the required wait (seconds) since
    /// the last attempt that the caller must have observed, OR `None`
    /// when we've given up. The watchdog uses a fixed-interval tick, so
    /// it gates attempts by counting ticks; this helper expresses the
    /// schedule for tests + documentation.
    pub fn next_delay_secs(&self, base: u64) -> Option<u64> {
        if self.gave_up {
            return None;
        }
        Some(backoff_delay_secs(base, self.consecutive_failures))
    }

    /// Record a failed restart attempt. Increments the counter and flips
    /// `gave_up` once the budget is exhausted.
    pub fn record_failure(&mut self) {
        self.consecutive_failures = self.consecutive_failures.saturating_add(1);
        if self.consecutive_failures >= MAX_CONSECUTIVE_FAILURES {
            self.gave_up = true;
        }
    }

    /// Reset on a successful restart OR on observing the service running
    /// again (external recovery). Clears both the counter and the
    /// give-up flag so a recovered service is supervised normally again.
    pub fn reset_on_success(&mut self) {
        self.consecutive_failures = 0;
        self.gave_up = false;
    }
}

// ─── Pause-marker mechanism (BLOCKER-1: shared consumer) ─────────────────
//
// The pause marker is a FILE under `<vct_root>/state/watchdog-paused/` —
// chosen over a launcher.db row because the watchdog must work with the
// launcher GUI closed (no DB write-contention with the launcher's WAL
// handle) and the signal lives next to `services.toml` under `<vct_root>`.
//
// The path logic now lives in the SHARED
// `vct_launcher_core::services::watchdog_pause` so the PRODUCER (the
// launcher's `service_stop` / `services_stop_all` commands) and this
// CONSUMER resolve the identical path. Before the BLOCKER-1 fix the marker
// had a consumer here but NO producer — a deliberate stop dropped no marker
// and got restarted within one tick. The launcher now creates the marker on
// a successful deliberate stop and removes it on a deliberate start.

/// Is `service` currently paused (shared marker file present)?
/// Thin delegation to the shared helper so consumer + producer agree.
pub fn is_service_paused(service: &str) -> bool {
    watchdog_pause::is_service_paused(service)
}

/// Path to the pause marker for `service` (for log messages). Delegates to
/// the shared helper.
pub fn pause_marker_path(service: &str) -> PathBuf {
    watchdog_pause::pause_marker_path(service)
}

// ─── code_embed stack-membership gate (BLOCKER-2; v0.2.102 W6-B2) ────────

/// The marker install / service adoption write to `infrastructure/.env`
/// (`vco_lib.compose_env.compose_substitution_env`, decided by
/// `vco_lib.code_embed_serving.code_embed_in_stack`): `true` when the
/// code_embed container is part of THIS install.
pub const INFRA_ENV_CODE_EMBED_IN_STACK: &str = "CODE_EMBED_IN_STACK";

/// Should the watchdog supervise `code_embed` on THIS host?
///
/// The `code_embed` container serves ONE model: CodeSage (its `gpu`
/// backend). Serving follows the model (owner rule 2026-10-10): jina / qwen3
/// code graphs are embedded by Ollama — where those models are served, not a
/// fallback — and OpenAI ones by OpenAI, so on a host where no code graph
/// uses CodeSage (or with no GPU) the `vco_code_embed` container legitimately
/// does not exist, and a blind `compose up code_embed` there would build the
/// multi-GB CodeSage image for nothing.
///
/// Resolution — the SAME decision install / compose make (A>B>C: one Python
/// home, its projected value read here, never re-derived):
///   1. `CODE_EMBED_IN_STACK` in `<infra_dir>/.env` — `true` / `false`
///      (case-insensitive; `1` / `0` accepted) is authoritative.
///   2. Absent (an install from before v0.2.102): the pre-W6-B2 rule —
///      excluded iff the process env's `CODE_EMBED_BACKEND` is `ollama`,
///      otherwise included (the restart path is the GPU-aware wrapper, which
///      never enables the gpu profile on a GPU-less host).
pub fn code_embed_in_stack(infra_dir: Option<&Path>) -> bool {
    if let Some(dir) = infra_dir {
        if let Ok(Some(v)) = vct_launcher_core::services::env_file::read_key(
            &dir.join(".env"),
            INFRA_ENV_CODE_EMBED_IN_STACK,
        ) {
            match v.trim().to_ascii_lowercase().as_str() {
                "true" | "1" => return true,
                "false" | "0" => return false,
                _ => {}
            }
        }
    }
    !std::env::var(ENV_CODE_EMBED_BACKEND)
        .map(|v| v.trim().eq_ignore_ascii_case("ollama"))
        .unwrap_or(false)
}

// ─── code_embed marker refresh on a selection change (W6-B2 last round) ───

/// The launcher.db selection inputs the last refresh ran for (`None` = never
/// ran, or the last run failed — retried next tick).
static LAST_CODE_MODEL_INPUTS: std::sync::Mutex<Option<String>> = std::sync::Mutex::new(None);

/// Per-tick budget for the Python refresh.
const CODE_EMBED_MARKER_REFRESH_TIMEOUT_SECS: u64 = 60;

/// Run `refresh` when `inputs` differ from the last successful run (and on
/// the first tick, which reconciles a marker written by an older install).
/// `refresh` returns whether it succeeded; a failure forgets the inputs so
/// the next tick retries. Returns whether `refresh` ran. Injectable so the
/// select → marker → supervise chain is provable without a Python or a
/// runtime.
pub async fn refresh_code_embed_marker_if_changed<F, Fut>(
    last: &std::sync::Mutex<Option<String>>,
    inputs: Option<String>,
    refresh: F,
) -> bool
where
    F: FnOnce() -> Fut,
    Fut: std::future::Future<Output = bool>,
{
    let Some(inputs) = inputs else { return false };
    {
        let g = last.lock().unwrap_or_else(|p| p.into_inner());
        if g.as_deref() == Some(inputs.as_str()) {
            return false;
        }
    }
    let ok = refresh().await;
    let mut g = last.lock().unwrap_or_else(|p| p.into_inner());
    *g = if ok { Some(inputs) } else { None };
    true
}

/// The ONE decision lives in Python (`vco_lib.compose_env
/// refresh-code-embed-marker`, the same `code_embed_in_stack` install and the
/// session plan use); this only runs it. Selecting CodeSage on a GPU host
/// whose install runs no container turns the marker on and the tick below
/// creates the container; deselecting turns it off and the tick stops
/// supervising it (the container and its volumes are never touched).
async fn run_code_embed_marker_refresh(infra_dir: &Path) -> bool {
    let Some(python) = vct_launcher_core::python_resolve::resolve_python_for_vco_lib() else {
        tracing::debug!("[vct-hub] infra watchdog: no Python for the code_embed marker refresh");
        return false;
    };
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.compose_env")
        .arg("refresh-code-embed-marker")
        .arg("--infra-dir")
        .arg(infra_dir.as_os_str())
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if let Some(root) = infra_dir.parent() {
        cmd.current_dir(root);
    }
    match tokio::time::timeout(
        Duration::from_secs(CODE_EMBED_MARKER_REFRESH_TIMEOUT_SECS),
        cmd.output(),
    )
    .await
    {
        Ok(Ok(out)) if out.status.success() => {
            let line = String::from_utf8_lossy(&out.stdout);
            if line.contains("\"changed\": true") {
                tracing::info!(
                    "[vct-hub] infra watchdog: code-model selection changed — code_embed marker refreshed: {}",
                    line.trim()
                );
            }
            true
        }
        Ok(Ok(out)) => {
            tracing::warn!(
                "[vct-hub] infra watchdog: code_embed marker refresh failed: {}",
                String::from_utf8_lossy(&out.stderr).trim()
            );
            false
        }
        Ok(Err(e)) => {
            tracing::warn!(
                "[vct-hub] infra watchdog: cannot run the code_embed marker refresh: {e}"
            );
            false
        }
        Err(_) => {
            tracing::warn!("[vct-hub] infra watchdog: code_embed marker refresh timed out");
            false
        }
    }
}

/// The selection fingerprint: launcher.db's inputs plus the hub's own
/// `CODE_EMBED_MODEL` override (also read by the decision).
fn code_model_inputs(db: &LauncherDbHandle) -> Option<String> {
    let fp = db.0.code_model_inputs_fingerprint().ok()?;
    Some(format!(
        "{fp}|env={}",
        std::env::var("CODE_EMBED_MODEL").unwrap_or_default()
    ))
}

/// True when `service` should be supervised on this host. Always true for
/// `weaviate` / `ollama`; for `code_embed` it defers to
/// [`code_embed_in_stack`] (with the compose dir whose `.env` carries the
/// marker).
pub fn service_in_stack(service: &str, infra_dir: Option<&Path>) -> bool {
    if service == GPU_ONLY_SERVICE {
        code_embed_in_stack(infra_dir)
    } else {
        true
    }
}

// ─── Orchestrator-clone / compose-file resolution (CONCERN-5) ────────────

/// Locate `<orchestrator_clone>/infrastructure` so we can run compose
/// against `docker-compose.yml`.
///
/// v0.2.100 WP-02 (AD-2): root resolution delegates to the ONE resolver,
/// `vct_launcher_core::services::install_root::resolve`. The hub's cached
/// candidates, in order, keeping the compose-file existence guard on each:
///   1. The orchestrator-root project's `folder_path` from launcher.db —
///      the row the launcher seeds at install (read poison-tolerantly via
///      `list_projects_nonpanicking`, see CONCERN-6).
///   2. CONCERN-5 fallback: the `VCT_ORCHESTRATOR_ROOT` / `VCT_INSTALL_ROOT`
///      env vars (the SAME vars `ensure-containers.sh` uses).
/// The first candidate that carries a compose file is the resolver's cache;
/// with none, the resolver's bounded identity-checked walk from the hub's
/// own exe (`<clone>/launcher/dist/<arch>/vct-hub`) is the last source — it
/// never selects an unrelated repository.
///
/// Returns `None` (soft) when no source yields a directory containing
/// `docker-compose.yml` — a stale/renamed clone shouldn't make us spawn a
/// doomed `compose up` every tick.
pub fn infrastructure_dir(db: &LauncherDbHandle) -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    // 1. launcher.db orchestrator-root row (non-panicking read).
    if let Ok(rows) = db.0.list_projects_nonpanicking() {
        if let Some(root) = rows
            .into_iter()
            .find(|p| p.host == ProjectHost::OrchestratorRoot)
        {
            candidates.push(PathBuf::from(root.folder_path));
        }
    }
    // 2. CONCERN-5 env fallback: VCT_ORCHESTRATOR_ROOT → VCT_INSTALL_ROOT.
    for env_key in [ENV_ORCHESTRATOR_ROOT, ENV_INSTALL_ROOT] {
        if let Ok(root) = std::env::var(env_key) {
            let root = root.trim();
            if !root.is_empty() {
                candidates.push(PathBuf::from(root));
            }
        }
    }
    let exe = std::env::current_exe().unwrap_or_default();
    infrastructure_dir_from_candidates(candidates, &exe)
}

/// Pure half of [`infrastructure_dir`]: the first candidate with a compose
/// file becomes the resolver's cache; otherwise the resolver's exe walk.
pub fn infrastructure_dir_from_candidates(candidates: Vec<PathBuf>, exe: &Path) -> Option<PathBuf> {
    // F-W2-10: a candidate that fails the install-root identity check (a user
    // project carrying a bundled compose copy, a stale env var) is SKIPPED so a
    // valid later candidate wins, instead of the resolver rejecting the first
    // and falling to the exe walk.
    let cached = candidates.into_iter().find(|c| {
        install_root::is_orchestrator_clone(c) && infrastructure_dir_from_root(c).is_some()
    });
    let root = install_root::resolve(cached, exe).ok()?;
    infrastructure_dir_from_root(&root.path)
}

/// Given an orchestrator root, return `<root>/infrastructure` IFF it
/// contains `docker-compose.yml`. Pure (filesystem stat only) so the
/// resolution priority in [`infrastructure_dir`] is unit-testable.
pub fn infrastructure_dir_from_root(root: &Path) -> Option<PathBuf> {
    let dir = root.join("infrastructure");
    if dir.join("docker-compose.yml").is_file() {
        Some(dir)
    } else {
        None
    }
}

// ─── Container status probe (CONCERN-3: probe-error storm guard) ─────────

/// Tri-state result of probing a container's status.
///
/// The pre-remediation probe collapsed EVERY failure (spawn error,
/// timeout, ambiguous output, AND an authoritative "no such container") to
/// a single `false` = "down". That meant a transient runtime hiccup (the
/// daemon momentarily unreachable) read all three infra containers as down
/// in one tick → a spurious restart storm. This tri-state distinguishes:
///
/// - `Running` — `.State.Status == running`.
/// - `NotRunning` — AUTHORITATIVELY down: inspect succeeded and reported
///   `exited` / `created` / `dead` / `paused` / `stopped`, OR reported
///   "no such container" (the container genuinely doesn't exist). Only this
///   state is restart-eligible.
/// - `ProbeError` — spawn failure, timeout, or ambiguous/empty output we
///   can't trust. The watchdog SKIPS the service this tick (no restart) —
///   mirroring the launcher watcher's storm guard in `services/watcher.rs`
///   (it skips the whole tick on a failed status probe).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ContainerProbe {
    Running,
    NotRunning,
    ProbeError,
}

/// Timeout for a single `inspect` probe. A hung daemon socket must not
/// stall the tick; on timeout we report `ProbeError` (skip), not `down`.
const PROBE_TIMEOUT: Duration = Duration::from_secs(5);

/// Probe the named container's status via `<runtime> inspect --format
/// {{.State.Status}}`, returning a [`ContainerProbe`]. Never panics.
///
/// "No such container" is detected from inspect's stderr (it exits
/// non-zero for a missing container) and mapped to AUTHORITATIVE
/// `NotRunning` — a never-created container IS legitimately down and
/// restart-eligible (subject to all the other gates). Every OTHER non-zero
/// exit, spawn error, or timeout maps to `ProbeError` (skip).
pub async fn probe_container(runtime: &RuntimeInfo, container_name: &str) -> ContainerProbe {
    let fut = Command::new(&runtime.binary_path)
        .silent()
        .args(["inspect", "--format", "{{.State.Status}}", container_name])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output();
    let output = match tokio::time::timeout(PROBE_TIMEOUT, fut).await {
        Ok(Ok(out)) => out,
        // Timeout → ambiguous, do NOT treat as down.
        Err(_) => return ContainerProbe::ProbeError,
        // Spawn error → ambiguous (runtime momentarily gone), do NOT treat
        // as down.
        Ok(Err(_)) => return ContainerProbe::ProbeError,
    };
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    classify_probe(output.status.success(), &stdout, &stderr)
}

/// Pure classifier for the inspect probe — extracted so the tri-state
/// decision is unit-testable without spawning a runtime.
///
/// `success` = inspect's exit status was zero; `stdout` = the
/// `.State.Status` line; `stderr` = inspect's stderr (used to recognize
/// the authoritative "no such container").
pub fn classify_probe(success: bool, stdout: &str, stderr: &str) -> ContainerProbe {
    if success {
        let status = stdout.trim();
        return match status {
            "running" => ContainerProbe::Running,
            // Authoritative not-running states from the OCI/podman/docker
            // state machine.
            "exited" | "created" | "dead" | "paused" | "stopped" | "removing" | "restarting" => {
                ContainerProbe::NotRunning
            }
            // Empty or any unrecognized token: ambiguous, skip rather than
            // risk a spurious restart on a runtime we don't understand.
            _ => ContainerProbe::ProbeError,
        };
    }
    // Non-zero exit. The one authoritative case is "no such container"
    // (the container genuinely doesn't exist → down + restart-eligible).
    // v0.2.100 (AD-5): exactly the runtime's two phrasings — a `crun:
    // executable file … not found` from some other failure is NOT "missing".
    if inspect_says_missing(stderr) {
        return ContainerProbe::NotRunning;
    }
    // Any other non-zero exit (permission denied, daemon error, …) is
    // ambiguous — skip this tick.
    ContainerProbe::ProbeError
}

/// Back-compat pure parser retained for callers/tests: `<runtime> inspect
/// --format {{.State.Status}}` prints exactly `running` (plus a trailing
/// newline) for a live container.
pub fn parse_running_status(stdout: &str) -> bool {
    stdout.trim() == "running"
}

// ─── Restart action (BLOCKER-2: GPU-aware, via the launcher's path) ──────

/// Locate the `launch-claude-mcp-stack` wrapper relative to the
/// orchestrator clone (the `infra_dir`'s parent is the orchestrator root).
/// Mirrors the launcher's `find_stack_wrapper`: `.sh` on Linux/macOS,
/// `.ps1` on Windows; `None` when the wrapper isn't shipped (minimal
/// install) so [`create_missing`] uses the guarded verb instead.
pub fn find_stack_wrapper(infra_dir: &Path) -> Option<PathBuf> {
    let root = infra_dir.parent()?;
    let script_name = if cfg!(target_os = "windows") {
        "launch-claude-mcp-stack.ps1"
    } else {
        "launch-claude-mcp-stack.sh"
    };
    let candidate = root.join("scripts").join(script_name);
    if candidate.is_file() {
        Some(candidate)
    } else {
        None
    }
}

/// Run the `launch-claude-mcp-stack` wrapper for ONE service.
///
/// This is the SAME tested GPU-aware path the launcher prefers: the
/// wrapper owns runtime detection, the NVIDIA probe, the CDI-readiness
/// wait, and the overlay/profile/override selection. The service list
/// travels as `VCO_COMPOSE_SERVICES` (v0.2.97): compose is never invoked
/// without an explicit list, so healing one VCO service can never create
/// compose copies of adopted ones (plan invariant I1). On a GPU-less host
/// the wrapper never enables the gpu profile, so `vco_code_embed` is never
/// built there.
///
/// Cross-OS dispatch mirrors the launcher's `run_stack_wrapper`:
///   - Linux/macOS: `bash <script>` (no reliance on the exec bit, which a
///     clone on a noexec partition may have lost).
///   - Windows: `powershell -NoProfile -ExecutionPolicy Bypass -File
///     <script>`.
///
/// We point `VCT_STACK_WORKING_DIR` at `infra_dir` so the wrapper finds the
/// compose file even if its own env-based resolution would land elsewhere,
/// and inherit `VCT_ORCHESTRATOR_ROOT` from `infra_dir`'s parent so
/// runtime.txt resolution matches.
async fn run_stack_wrapper(wrapper: &Path, infra_dir: &Path, service: &str) -> Result<(), String> {
    // `CommandExt::silent` takes ownership (returns Self), so build the
    // base command silent first, then chain args by &mut.
    let mut cmd = if cfg!(target_os = "windows") {
        let mut c = Command::new("powershell").silent();
        c.args([
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            wrapper.to_str().ok_or("non-UTF8 wrapper path")?,
        ]);
        c
    } else {
        let mut c = Command::new("bash").silent();
        c.arg(wrapper);
        c
    };
    // Point the wrapper at our resolved compose dir + orchestrator root so
    // its compose-file + runtime.txt resolution is deterministic.
    cmd.env("VCT_STACK_WORKING_DIR", infra_dir);
    cmd.env(ENV_COMPOSE_SERVICES, service);
    if let Some(root) = infra_dir.parent() {
        cmd.env(ENV_ORCHESTRATOR_ROOT, root);
        cmd.current_dir(root);
    }
    let output = cmd
        .output()
        .await
        .map_err(|e| format!("spawn launch-claude-mcp-stack wrapper: {}", e))?;
    if output.status.success() {
        Ok(())
    } else {
        Err(format!(
            "launch-claude-mcp-stack wrapper failed (status {}): {}",
            output.status,
            String::from_utf8_lossy(&output.stderr).trim()
        ))
    }
}

/// Env var carrying the explicit compose service list to the
/// `launch-claude-mcp-stack` wrapper (space-separated). MUST MATCH the
/// wrapper's reader (`scripts/launch-claude-mcp-stack.{sh,ps1}`).
pub const ENV_COMPOSE_SERVICES: &str = "VCO_COMPOSE_SERVICES";

/// Create a MISSING service container — the only compose the watchdog
/// runs (v0.2.100 AD-5 / F-W2-14). Prefers the wrapper (GPU overlay,
/// `--profile gpu`, CDI wait), which clears the service through the guarded
/// verb before it composes; without a shipped wrapper, the guarded verb
/// composes itself. A failed wrapper is a failed attempt — there is no
/// second, unguarded path to fall back to.
async fn create_missing(
    runtime: &RuntimeInfo,
    infra_dir: &Path,
    service: &str,
) -> Result<(), String> {
    if let Some(wrapper) = find_stack_wrapper(infra_dir) {
        return run_stack_wrapper(&wrapper, infra_dir, service).await;
    }
    let core = watchdog_create_target(service)?;
    let root = infra_dir
        .parent()
        .ok_or("infrastructure dir has no parent")?;
    let python = vct_launcher_core::services::compose_args::rule_python()?;
    let reply = guarded_up(
        &python,
        root,
        &watchdog_up_request(infra_dir, core, runtime.runtime.binary()),
    )
    .await?;
    up_reply_result(service, &reply)
}

/// The core service the watchdog may create for `service`; any other name is
/// refused here, before a compose request exists. Pure.
pub fn watchdog_create_target(service: &str) -> Result<CoreService, String> {
    CoreService::from_name(service)
        .ok_or_else(|| format!("'{service}' is not a core service; the watchdog creates none"))
}

/// The guarded-verb request for healing ONE service: exactly that service,
/// nothing removed (the watchdog never recreates — it creates only what is
/// missing). Pure.
pub fn watchdog_up_request<'a>(
    infra_dir: &'a Path,
    service: CoreService,
    runtime: &'a str,
) -> UpRequest<'a> {
    let services: &'static [&'static str] = match service {
        CoreService::Weaviate => &["weaviate"],
        CoreService::LocalModels => &["local_models"],
        CoreService::CodeEmbed => &["code_embed"],
    };
    UpRequest {
        services,
        recreate: &[],
        guard_only: false,
        build: false,
        compose_dir: infra_dir,
        runtime: Some(runtime),
    }
}

/// The verb's reply as the watchdog's result: `Ok` only when the verb
/// exited 0 AND cleared `service`; a refusal names why (never retried
/// through another path).
pub fn up_reply_result(service: &str, reply: &UpReply) -> Result<(), String> {
    let tail = reply
        .output
        .lines()
        .rev()
        .take(5)
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .collect::<Vec<_>>()
        .join(" | ");
    if reply.refused.iter().any(|s| s == service) {
        return Err(format!(
            "the data-identity guard refused to create {service}: {tail}"
        ));
    }
    if reply.code == Some(0) && reply.cleared.iter().any(|s| s == service) {
        return Ok(());
    }
    Err(format!(
        "service_lifecycle up for {service} exited {:?}: {tail}",
        reply.code
    ))
}

/// The foreign-container record the watchdog keeps true: `Some(entry
/// text)` when the set of foreign services CHANGED to a non-empty one (emit),
/// `None` + `resolve = true` when it changed to empty, nothing otherwise.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ForeignLedger {
    Unchanged,
    Emit { detected: String },
    Resolve,
}

/// Pure: compare this tick's foreign services with the last recorded set.
/// `prev = None` (hub just started) with an empty set resolves once, so a
/// row left by a previous hub run does not outlive the condition.
pub fn foreign_ledger_change(
    prev: Option<&BTreeMap<String, String>>,
    now: &BTreeMap<String, String>,
) -> ForeignLedger {
    if prev == Some(now) {
        return ForeignLedger::Unchanged;
    }
    if now.is_empty() {
        return ForeignLedger::Resolve;
    }
    let detected = now
        .iter()
        .map(|(svc, why)| format!("{svc}: the stopped container {why}"))
        .collect::<Vec<_>>()
        .join("; ");
    ForeignLedger::Emit { detected }
}

/// The last foreign set written to the ledger (this hub process).
static LAST_FOREIGN: std::sync::Mutex<Option<BTreeMap<String, String>>> =
    std::sync::Mutex::new(None);

/// Keep `watchdog_foreign_container` true for `root` (paired-resolution:
/// this is the site its registry row names). Best-effort.
fn record_foreign(root: &Path, now: &BTreeMap<String, String>) {
    let mut last = LAST_FOREIGN.lock().unwrap_or_else(|p| p.into_inner());
    let change = foreign_ledger_change(last.as_ref(), now);
    let result = match &change {
        ForeignLedger::Unchanged => return,
        ForeignLedger::Resolve => deferral_bridge::resolve_deferral_conditions(root, root, &["watchdog_foreign_container"]),
        ForeignLedger::Emit { detected } => deferral_bridge::emit_deferral_entry(
            root,
            root,
            &deferral_bridge::DeferralEntryFields {
                condition_id: "watchdog_foreign_container",
                title: "The hub watchdog left a container it does not own alone",
                detected,
                why_deferred: "The launcher.db row says VCO manages this service, but the stopped \
                               container's own compose labels name a different project. Acting on \
                               it (starting, re-creating or removing it) could put another \
                               install's data under VCO's service, so the watchdog does nothing.",
                command_to_apply: "Nothing is removed or re-created automatically. Start the container \
                                   with whoever created it, or run `python install.py --update` so the \
                                   installer records who owns it (its compose-identity guard decides \
                                   whether VCO may take it over, keeping its data mount).",
                severity: "info",
            },
        ),
    };
    match result {
        Ok(()) => *last = Some(now.clone()),
        Err(e) => tracing::warn!(
            "[vct-hub] infra watchdog: watchdog_foreign_container record not updated: {}",
            e
        ),
    }
}

/// Why `container` must be left alone this tick, from the machine-wide
/// declarations ([`Db::unmanaged_container_reasons`]): `Some(reason)` when a
/// project declared it, or when the declarations could not be read (an
/// unreadable "do not touch" list is not an empty one); `None` → VCO's to heal.
pub fn declared_unmanaged_why(
    declared: &Result<BTreeMap<String, String>, String>,
    container: &str,
) -> Option<String> {
    match declared {
        Ok(map) => map.get(container).cloned(),
        Err(e) => Some(format!(
            "the project infrastructure declarations could not be read ({e}), so whether a \
             project declared it unmanaged is unknown"
        )),
    }
}

/// One service the watchdog has given up on (v0.2.102 P299-B3).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GaveUp {
    pub container: String,
    pub attempts: u32,
    pub last_error: String,
}

/// Fold one heal outcome into the per-service crash-loop state and the
/// given-up set. Pure (no I/O) — the tick's bookkeeping, extracted so the
/// give-up surface is testable with an injectable runner. Returns `true`
/// when this outcome made the service cross into "given up".
pub fn apply_heal_outcome(
    service: &str,
    container: &str,
    outcome: &HealOutcome,
    backoff: &mut Backoff,
    gave_up: &mut BTreeMap<String, GaveUp>,
) -> bool {
    match outcome {
        HealOutcome::Verified { .. } | HealOutcome::AlreadyRunning => {
            backoff.reset_on_success();
            gave_up.remove(service);
            false
        }
        HealOutcome::Failed(e) => {
            let was = backoff.is_given_up();
            backoff.record_failure();
            if backoff.is_given_up() {
                gave_up.insert(
                    service.to_string(),
                    GaveUp {
                        container: container.to_string(),
                        attempts: backoff.consecutive_failures,
                        last_error: e.clone(),
                    },
                );
            }
            !was && backoff.is_given_up()
        }
        HealOutcome::Foreign(_)
        | HealOutcome::Skipped(_)
        | HealOutcome::Unmanaged(_)
        | HealOutcome::NotOurs(_) => false,
    }
}

/// The give-up record the watchdog keeps true (the [`ForeignLedger`] shape).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GaveUpLedger {
    Unchanged,
    Emit { detected: String, command: String },
    Resolve,
}

/// Pure: compare this tick's given-up set with the last recorded one.
/// `prev = None` (hub just started) with an empty set resolves once, so a
/// row left by a previous hub run does not outlive the condition.
pub fn gave_up_ledger_change(
    prev: Option<&BTreeMap<String, GaveUp>>,
    now: &BTreeMap<String, GaveUp>,
) -> GaveUpLedger {
    if prev == Some(now) {
        return GaveUpLedger::Unchanged;
    }
    if now.is_empty() {
        return GaveUpLedger::Resolve;
    }
    let detected = now
        .iter()
        .map(|(svc, g)| {
            format!(
                "{svc} ('{}'): gave up after {} failed heal attempt(s); last error: {}",
                g.container, g.attempts, g.last_error
            )
        })
        .collect::<Vec<_>>()
        .join("; ");
    let mut command =
        String::from("# The hub stopped retrying. Look at why the container will not stay up:\n");
    for (svc, g) in now {
        command.push_str(&format!(
            "#   {svc}: inspect `{}` (its logs: `<docker|podman> logs {}`), fix the cause, then start it.\n",
            g.container, g.container
        ));
    }
    command.push_str(
        "# Or re-run the guarded bring-up: python install.py --update\n\
         # This entry clears itself once the service is seen running (any start, by anyone).\n\
         # To stop the hub supervising a service you stopped on purpose, use the launcher's\n\
         # Services page Stop (it drops the watchdog pause marker).",
    );
    GaveUpLedger::Emit { detected, command }
}

/// The last given-up set written to the ledger (this hub process).
static LAST_GAVE_UP: std::sync::Mutex<Option<BTreeMap<String, GaveUp>>> =
    std::sync::Mutex::new(None);

/// Keep `watchdog_gave_up` true for `root` (paired-resolution: this is the
/// site its registry row names). Best-effort.
fn record_gave_up(root: &Path, now: &BTreeMap<String, GaveUp>) {
    let mut last = LAST_GAVE_UP.lock().unwrap_or_else(|p| p.into_inner());
    let change = gave_up_ledger_change(last.as_ref(), now);
    let result = match &change {
        GaveUpLedger::Unchanged => return,
        GaveUpLedger::Resolve => {
            deferral_bridge::resolve_deferral_conditions(root, root, &["watchdog_gave_up"])
        }
        GaveUpLedger::Emit { detected, command } => deferral_bridge::emit_deferral_entry(
            root,
            root,
            &deferral_bridge::DeferralEntryFields {
                condition_id: "watchdog_gave_up",
                title: "The hub watchdog gave up restarting a VCO service",
                detected,
                why_deferred: "Repeated heals of a VCO-managed service failed (each one verified \
                               not running afterwards), so the watchdog stopped retrying rather \
                               than thrash the runtime. Something keeps the container from \
                               staying up — an image, a port, memory, a broken compose file — \
                               and only a look at its logs says which.",
                command_to_apply: command,
                severity: "warning",
            },
        ),
    };
    match result {
        Ok(()) => *last = Some(now.clone()),
        Err(e) => tracing::warn!(
            "[vct-hub] infra watchdog: watchdog_gave_up record not updated: {}",
            e
        ),
    }
}

// ─── Spawn + tick loop ───────────────────────────────────────────────────

/// Spawn the infra watchdog as a detached `tokio` task. Called once from
/// `server.rs::start_hub_server()`. When disabled via the opt-out env,
/// logs that fact and spawns nothing.
pub fn spawn_infra_watchdog(db: LauncherDbHandle) {
    let config = WatchdogConfig::from_env();
    if !config.enabled {
        tracing::info!(
            "[vct-hub] infra watchdog DISABLED via {}=0; infra containers \
             will NOT be auto-restarted by the hub.",
            ENV_ENABLED
        );
        return;
    }
    tracing::info!(
        "[vct-hub] infra watchdog enabled (interval {}s); supervising {}.",
        config.interval.as_secs(),
        CANONICAL_INFRA_SERVICES
            .iter()
            .map(|(svc, _)| *svc)
            .collect::<Vec<_>>()
            .join(", ")
    );
    tokio::spawn(async move {
        run_watchdog_loop(db, config).await;
    });
}

/// CONCERN-4: read the SHARED auto-restart toggle from launcher.db
/// (`launcher.services_watcher_enabled`). Returns `true` when the row is
/// absent (the launcher watcher's documented default) and on any read
/// error (fail-OPEN: a transient DB read failure must not silently disable
/// the safety net — but a poisoned mutex is recovered, not panicked on,
/// via the non-panicking accessor). When the user explicitly set the
/// toggle to `false`, BOTH the launcher watcher AND this hub watchdog stand
/// down — one switch, both restarters.
pub fn watcher_enabled(db: &LauncherDbHandle) -> bool {
    match db
        .0
        .app_state_get_bool_nonpanicking(APP_STATE_KEY_WATCHER_ENABLED)
    {
        Ok(Some(v)) => v,
        // Row absent → default ENABLED (matches the launcher watcher).
        Ok(None) => true,
        // Read error → fail-open (don't silently disable the safety net).
        Err(e) => {
            tracing::warn!(
                error = %e,
                "[vct-hub] infra watchdog: could not read {}; assuming ENABLED \
                 (fail-open).",
                APP_STATE_KEY_WATCHER_ENABLED
            );
            true
        }
    }
}

/// The forever loop: sleep one interval, then run one tick. Sleeping
/// FIRST gives the launcher's own boot-time `services_start_all` +
/// `ensure-containers.sh` a head start so the watchdog isn't racing them
/// on the first few seconds of a cold start.
async fn run_watchdog_loop(db: LauncherDbHandle, config: WatchdogConfig) {
    // Per-service crash-loop state, owned by this single task.
    let mut backoffs: HashMap<String, Backoff> = HashMap::new();
    // Tick counter per service since its last attempt, so we honor the
    // exponential schedule on a fixed-interval ticker without sleeping
    // variable amounts. `attempts_since_wait[svc]` counts ticks elapsed
    // since the last restart attempt for that service.
    let mut ticks_since_attempt: HashMap<String, u64> = HashMap::new();
    // v0.2.102 P299-B3: services given up on, kept across ticks so the
    // `watchdog_gave_up` row stays true until each one is seen running.
    let mut gave_up: BTreeMap<String, GaveUp> = BTreeMap::new();

    // v0.2.107: heartbeat files a previous tick found stale (see
    // `crate::mcp_liveness`), kept across ticks for its time-based
    // confirmation (`CONFIRM_SECS`, whatever this loop's interval).
    let mut mcp_suspects: crate::mcp_liveness::Suspects = HashMap::new();

    let base = config.interval.as_secs().max(1);

    loop {
        tokio::time::sleep(config.interval).await;

        // CONCERN-4: honor the user's auto-restart toggle. When disabled,
        // skip the whole tick (no probes, no restarts) so the hub watchdog
        // and the launcher's own watcher are governed by ONE switch and
        // never race with different give-up budgets. The same switch covers
        // ending hung MCP servers below: it is the user's "heal" toggle.
        if !watcher_enabled(&db) {
            continue;
        }

        // Before the container tick, which returns early when no container
        // runtime is reachable: a hung MCP server needs no runtime to end.
        mcp_suspects = crate::mcp_liveness::sweep_tick(mcp_suspects).await;

        // One tick is fully soft-failed inside (CONCERN-6): every DB read
        // the tick performs goes through a poison-TOLERANT accessor
        // (`list_projects_nonpanicking` / `app_state_get_bool_nonpanicking`
        // / `lock_recover`) rather than `lock().expect("db mutex
        // poisoned")`, so a poisoned launcher.db mutex no longer kills this
        // detached task. The row reads go through `lock_recover` and
        // `detect_runtime_detailed()` is already non-panicking. The result is that the watchdog upholds
        // its "never crashes the hub" contract: a single bad tick logs and
        // the next tick tries again.
        run_one_tick(
            &db,
            base,
            &mut backoffs,
            &mut ticks_since_attempt,
            &mut gave_up,
        )
        .await;
    }
}

/// The last pin refusal the watchdog logged at `warn` — so a refusal that
/// holds tick after tick is said once, and again only when it changes.
static LAST_REFUSAL: std::sync::Mutex<Option<String>> = std::sync::Mutex::new(None);

/// The watchdog's line for a tick with no runtime to drive (v0.2.97 R11 L6),
/// and whether it is news (`warn`): a refused pin names the pin and why the
/// stale record was not switched ([`RuntimeDetection::refusal`]) — before, it
/// was a `debug` line without either. `last` holds the refusal last said.
pub(crate) fn no_runtime_line(
    detection: &RuntimeDetection,
    last: &std::sync::Mutex<Option<String>>,
) -> (bool, String) {
    let Some(refusal) = detection.refusal.as_deref() else {
        return (
            false,
            "[vct-hub] infra watchdog: no container runtime reachable this tick; will retry \
             next interval."
                .to_string(),
        );
    };
    let line = format!("[vct-hub] infra watchdog: supervising nothing — {refusal}");
    let mut g = last.lock().unwrap_or_else(|p| p.into_inner());
    let news = g.as_deref() != Some(refusal);
    if news {
        *g = Some(refusal.to_string());
    }
    (news, line)
}

/// Execute a single watchdog tick across all canonical infra services.
/// Extracted from the loop so it stays small + so the orchestration is
/// readable. All I/O is soft-failed.
async fn run_one_tick(
    db: &LauncherDbHandle,
    base: u64,
    backoffs: &mut HashMap<String, Backoff>,
    ticks_since_attempt: &mut HashMap<String, u64>,
    gave_up: &mut BTreeMap<String, GaveUp>,
) {
    // Resolve the runtime once per tick (cached after first detect).
    let detection = detect_runtime_detailed().await;
    let runtime = match detection.info.clone() {
        Some(r) => r,
        None => {
            // Nothing the watchdog can drive. A REFUSED PIN is said once
            // (warn) with WHY — the same refusal the launcher shows (R11 L6)
            // — and again only when it changes; a runtime-less host stays
            // quiet (debug) so logs don't fill.
            match no_runtime_line(&detection, &LAST_REFUSAL) {
                (true, line) => tracing::warn!("{}", line),
                (false, line) => tracing::debug!("{}", line),
            }
            return;
        }
    };

    // Resolve the compose dir once per tick.
    let infra_dir = match infrastructure_dir(db) {
        Some(d) => d,
        None => {
            tracing::debug!(
                "[vct-hub] infra watchdog: cannot locate the orchestrator clone's \
                 infrastructure/docker-compose.yml (no orchestrator-root project \
                 row, or its folder is gone); skipping this tick."
            );
            return;
        }
    };

    // W6-B2 last round: a code-model selection change recomputes the
    // code_embed marker BEFORE the stack gate below reads it.
    refresh_code_embed_marker_if_changed(&LAST_CODE_MODEL_INPUTS, code_model_inputs(db), || {
        run_code_embed_marker_refresh(&infra_dir)
    })
    .await;

    let runner = RuntimeRunner {
        binary: runtime.binary_path.clone(),
        runtime: runtime.runtime.binary().to_string(),
    };
    let installer_project = installer_compose_project(&infra_dir);
    let mut foreign: BTreeMap<String, String> = BTreeMap::new();
    // v0.2.102 W5-A (M3): what projects declared unmanaged, read once per
    // tick (poison-tolerant). An Err keeps every service hands-off this tick.
    let declared = db.0.unmanaged_container_reasons();

    for (service, default_container) in CANONICAL_INFRA_SERVICES.iter() {
        let service = *service;
        // The row decides whether VCO may touch this service at all, and
        // which container is its (v0.2.97). An adopted service is left
        // alone BEFORE any probe — its owner's stop is respected.
        let supervision = supervision_for(&db.0, service, default_container);
        if !supervision.may_heal() {
            // No longer VCO's to supervise: a give-up about it is over.
            gave_up.remove(service);
            continue;
        }
        let container = supervision.container.as_str();

        // v0.2.102 W5-A (M3): a declared-unmanaged container is left alone
        // BEFORE any probe — not even an inspect.
        if let Some(why) = declared_unmanaged_why(&declared, container) {
            if first_time(&format!("watchdog-unmanaged:{service}:{why}")) {
                tracing::info!(
                    service,
                    container,
                    why = %why,
                    "[vct-hub] infra watchdog: NOT supervising a container a project declared \
                     unmanaged (no inspect, no start, no create)."
                );
            }
            gave_up.remove(service);
            continue;
        }

        // BLOCKER-2 gate: don't supervise a service that isn't part of THIS
        // install. `code_embed` (CodeSage only) legitimately doesn't exist
        // where no code graph uses CodeSage or there is no GPU — the
        // install's `CODE_EMBED_IN_STACK` marker says so; targeting it there
        // would trigger a multi-GB image build. (Quiet — normal there.)
        if !service_in_stack(service, Some(infra_dir.as_path())) {
            gave_up.remove(service);
            continue;
        }

        // CONCERN-3: tri-state probe. A transient daemon hiccup
        // (ProbeError) SKIPS the service this tick rather than treating it
        // as down — avoiding a restart storm after probe errors. Only an
        // AUTHORITATIVE not-running reading is restart-eligible.
        let probe = probe_container(&runtime, container).await;
        match probe {
            ContainerProbe::Running => {
                // Observing the service UP resets its crash-loop state
                // (covers external recovery: a user / hook restarted it)
                // and clears its give-up record (P299-B3).
                if let Some(b) = backoffs.get_mut(service) {
                    if b.consecutive_failures > 0 || b.gave_up {
                        b.reset_on_success();
                    }
                }
                gave_up.remove(service);
                ticks_since_attempt.remove(service);
                continue;
            }
            ContainerProbe::ProbeError => {
                // Ambiguous reading — do NOT count it as down, do NOT
                // touch backoff/tick state. Skip and re-probe next tick.
                continue;
            }
            ContainerProbe::NotRunning => {
                // Fall through to the eligibility + backoff logic below.
            }
        }

        let paused = is_service_paused(service);

        // `running == false` here (authoritative NotRunning above).
        if !service_eligible_for_restart(false, supervision.may_heal(), paused) {
            // Down, but deliberately paused. Leave it alone — and a give-up
            // about it is over: the user stopped it on purpose.
            gave_up.remove(service);
            continue;
        }

        // Down + VCO-managed + not paused. Apply the crash-loop budget.
        let backoff = backoffs.entry(service.to_string()).or_default();
        if backoff.is_given_up() {
            // Already gave up; the one-time error was logged when we
            // crossed the threshold. Stay silent until external recovery
            // (handled by the `running` branch above) re-enables us.
            continue;
        }

        // Honor the exponential schedule: only attempt when enough ticks
        // have elapsed since the last attempt for this service. First
        // sighting (no entry) attempts immediately.
        let required_wait = backoff.next_delay_secs(base).unwrap_or(base);
        let elapsed_ticks = *ticks_since_attempt.get(service).unwrap_or(&u64::MAX);
        let elapsed_secs = elapsed_ticks.saturating_mul(base);
        if elapsed_secs < required_wait {
            // Not yet time for the next attempt — count this tick.
            *ticks_since_attempt.entry(service.to_string()).or_insert(0) += 1;
            continue;
        }

        // Attempt the heal (v0.2.100 AD-5): ownership from the container's
        // own labels, `start`/`unpause` by name, compose only for a missing
        // name, and success only once the runtime says it is running.
        tracing::warn!(
            service,
            container,
            consecutive_failures = backoff.consecutive_failures,
            "[vct-hub] infra watchdog: service is DOWN and its row is VCO-managed; \
             attempting heal."
        );
        let outcome = if supervision.compose_managed {
            heal_service(
                &runner,
                supervision.row.as_ref(),
                container,
                installer_project.as_deref(),
                None, // declared-unmanaged containers were skipped above
                || create_missing(&runtime, &infra_dir, service),
                VerifyPolicy::default(),
            )
            .await
        } else {
            // v0.2.105: an adopted+autostart row — by name, VCO's own only.
            heal_adopted_by_name(
                &runner,
                container,
                installer_project.as_deref(),
                VerifyPolicy::default(),
            )
            .await
        };
        // Counter, give-up flag and the given-up set (P299-B3) — one pure fold.
        let crossed = apply_heal_outcome(service, container, &outcome, backoff, gave_up);
        match outcome {
            HealOutcome::Verified { action } => {
                tracing::info!(
                    service,
                    container,
                    action,
                    "[vct-hub] infra watchdog: verified running."
                );
                ticks_since_attempt.remove(service);
            }
            HealOutcome::AlreadyRunning => {
                ticks_since_attempt.remove(service);
            }
            HealOutcome::Unmanaged(_) => {}
            HealOutcome::NotOurs(why) => {
                if first_time(&format!("watchdog-notours:{service}:{why}")) {
                    tracing::info!(
                        service,
                        container,
                        why = %why,
                        "[vct-hub] infra watchdog: NOT healing an adopted service (no start, no create)."
                    );
                }
                ticks_since_attempt.remove(service);
            }
            HealOutcome::Foreign(why) => {
                if first_time(&format!("watchdog-foreign:{service}:{why}")) {
                    tracing::warn!(
                        service,
                        container,
                        why = %why,
                        "[vct-hub] infra watchdog: NOT touching a container VCO does not own \
                         (no up, no rm, no start); recorded as watchdog_foreign_container."
                    );
                }
                foreign.insert(service.to_string(), format!("'{container}' {why}"));
            }
            HealOutcome::Skipped(why) => {
                tracing::info!(
                    service,
                    container,
                    why = %why,
                    "[vct-hub] infra watchdog: heal skipped this tick."
                );
            }
            HealOutcome::Failed(e) => {
                if crossed {
                    tracing::error!(
                        service,
                        container,
                        consecutive_failures = backoff.consecutive_failures,
                        error = %e,
                        pause_marker = %pause_marker_path(service).display(),
                        "[vct-hub] infra watchdog: GIVING UP after repeated failed \
                         heals. The hub will NOT retry until the service is seen \
                         running again (start it manually, or `touch` the pause \
                         marker to silence the watchdog for it); recorded as \
                         watchdog_gave_up."
                    );
                } else {
                    tracing::warn!(
                        service,
                        container,
                        attempt = backoff.consecutive_failures,
                        max_attempts = MAX_CONSECUTIVE_FAILURES,
                        error = %e,
                        "[vct-hub] infra watchdog: heal failed (not verified running). Backing off."
                    );
                }
                // Reset the tick counter so the next attempt waits the
                // (now larger) backoff window.
                ticks_since_attempt.insert(service.to_string(), 0);
            }
        }
    }
    if let Some(root) = infra_dir.parent() {
        // The records spawn a bounded Python payload (W4R-05): off the
        // runtime's workers, so a slow interpreter never parks the tick's
        // thread — and never longer than the payload's bound.
        let root = root.to_path_buf();
        let gave_up_now = gave_up.clone();
        if let Err(e) = tokio::task::spawn_blocking(move || {
            record_foreign(&root, &foreign);
            record_gave_up(&root, &gave_up_now);
        })
        .await
        {
            tracing::warn!("[vct-hub] infra watchdog: ledger record task failed: {}", e);
        }
    }
}

// ─── Tests ───────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    /// R11 L6: a refused pin reaches the watchdog's log WITH why — once at
    /// `warn`, then quietly until it changes; no pin at all stays the quiet
    /// "no container runtime reachable".
    #[test]
    fn a_refused_pin_is_logged_with_why_once() {
        use vct_launcher_core::services::runtime::RuntimeDetection;
        let last = std::sync::Mutex::new(None);
        let refused = RuntimeDetection {
            info: None,
            not_switched: Some("podman holds none of VCO's data".into()),
            refusal: Some(
                "pinned to docker (not switched: podman holds none of VCO's data)".into(),
            ),
            installed: None,
            verdict_failed: false,
        };
        let (news, line) = super::no_runtime_line(&refused, &last);
        assert!(news);
        assert!(
            line.contains("pinned to docker (not switched: podman holds none of VCO's data)"),
            "{line}"
        );
        assert!(
            !super::no_runtime_line(&refused, &last).0,
            "the same refusal is said once"
        );
        let other = RuntimeDetection {
            refusal: Some("pinned to podman".into()),
            ..RuntimeDetection::default()
        };
        assert!(
            super::no_runtime_line(&other, &last).0,
            "a changed refusal is news"
        );
        let (news, line) = super::no_runtime_line(&RuntimeDetection::default(), &last);
        assert!(
            !news && line.contains("no container runtime reachable"),
            "{line}"
        );
    }

    use super::*;

    // ----- opt-out parsing -----

    #[test]
    fn parse_enabled_default_when_unset() {
        assert!(parse_enabled(None), "unset → enabled (safety net default)");
    }

    #[test]
    fn parse_enabled_disabled_tokens() {
        for token in ["0", "false", "FALSE", " no ", "Off", "off"] {
            assert!(
                !parse_enabled(Some(token)),
                "'{}' must disable the watchdog",
                token
            );
        }
    }

    #[test]
    fn parse_enabled_enabled_tokens() {
        for token in ["1", "true", "yes", "on", "", "anything", " 1 "] {
            assert!(
                parse_enabled(Some(token)),
                "'{}' must leave the watchdog enabled",
                token
            );
        }
    }

    // ----- interval parsing -----

    #[test]
    fn parse_interval_default_when_unset_or_garbage() {
        assert_eq!(parse_interval_secs(None), DEFAULT_INTERVAL_SECS);
        assert_eq!(
            parse_interval_secs(Some("not-a-number")),
            DEFAULT_INTERVAL_SECS
        );
        assert_eq!(parse_interval_secs(Some("")), DEFAULT_INTERVAL_SECS);
    }

    #[test]
    fn parse_interval_honors_valid_override() {
        assert_eq!(parse_interval_secs(Some("90")), 90);
        assert_eq!(parse_interval_secs(Some(" 120 ")), 120);
    }

    #[test]
    fn parse_interval_floors_too_small_values() {
        // 0 and tiny values must be floored so we never busy-loop.
        assert_eq!(parse_interval_secs(Some("0")), MIN_INTERVAL_SECS);
        assert_eq!(parse_interval_secs(Some("1")), MIN_INTERVAL_SECS);
        assert_eq!(parse_interval_secs(Some("4")), MIN_INTERVAL_SECS);
        // Exactly the floor is accepted as-is.
        assert_eq!(parse_interval_secs(Some("5")), MIN_INTERVAL_SECS);
    }

    // ----- core eligibility decision -----

    #[test]
    fn eligible_only_when_down_managed_and_not_paused() {
        // The one TRUE case: down + compose-managed + not paused.
        assert!(service_eligible_for_restart(false, true, false));
    }

    #[test]
    fn running_service_never_restarted() {
        for managed in [true, false] {
            assert!(!service_eligible_for_restart(true, managed, false));
        }
    }

    #[test]
    fn paused_service_never_restarted() {
        assert!(!service_eligible_for_restart(false, true, true));
    }

    #[test]
    fn adopted_service_never_restarted() {
        for paused in [true, false] {
            assert!(!service_eligible_for_restart(false, false, paused));
        }
    }

    /// SE-4 red-proof (5): the watchdog's supervision comes from the ROWS.
    /// A `services.toml` saying `adopt` for every service (what install.py
    /// wrote for VCO's OWN services) is present, as on a re-installed
    /// machine. The `vco_managed` code_embed row is healed; the
    /// `adopted_container` Weaviate row and the `adopted_external` Ollama
    /// row are never touched. Red against the pre-v0.2.97 gate, which read
    /// `services.toml` (`adopt` ⇒ nothing is ever healed).
    #[test]
    fn supervision_follows_the_rows_not_services_toml() {
        use vct_launcher_core::db::service_endpoints::{EndpointMode, ServiceEndpointRow};
        let sd = vct_launcher_core::test_env::state_dir_guard();
        std::fs::write(
            sd.path().join("services.toml"),
            "[[services]]\nname = \"weaviate\"\nmode = \"adopt\"\n\n\
             [[services]]\nname = \"ollama\"\nmode = \"adopt\"\n\n\
             [[services]]\nname = \"code_embed\"\nmode = \"adopt\"\n",
        )
        .unwrap();
        let db = Db::open_in_memory().unwrap();
        let mut w = ServiceEndpointRow::new(
            "weaviate",
            EndpointMode::AdoptedContainer,
            "localhost",
            8081,
        );
        w.grpc_port = Some(50052);
        w.container_name = Some("their_weaviate".into());
        db.service_endpoint_seed_for_tests(&w).unwrap();
        db.service_endpoint_seed_for_tests(&ServiceEndpointRow::new(
            "local_models",
            EndpointMode::AdoptedExternal,
            "localhost",
            11434,
        ))
        .unwrap();
        let mut c =
            ServiceEndpointRow::new("code_embed", EndpointMode::VcoManaged, "localhost", 11440);
        c.container_name = Some("vco_code_embed".into());
        db.service_endpoint_seed_for_tests(&c).unwrap();

        let weaviate = supervision_for(&db, "weaviate", "vco_weaviate");
        let ollama = supervision_for(&db, "local_models", "vco_local_models");
        let code_embed = supervision_for(&db, "code_embed", "vco_code_embed");
        assert!(
            !weaviate.compose_managed,
            "an adopted container is its owner's"
        );
        assert!(!ollama.compose_managed, "an adopted URL has no lifecycle");
        assert!(code_embed.compose_managed, "VCO's own service is healed");
        assert!(service_eligible_for_restart(
            false,
            code_embed.compose_managed,
            false
        ));
        assert!(!service_eligible_for_restart(
            false,
            weaviate.compose_managed,
            false
        ));

        // A disabled vco_managed row (code_embed on a CPU host) is not healed.
        c.enabled = false;
        db.service_endpoint_seed_for_tests(&c).unwrap();
        assert!(!supervision_for(&db, "code_embed", "vco_code_embed").compose_managed);
    }

    /// With NO row the service may still be supervised (a missing container
    /// may be created), but ownership of an EXISTING one comes from its labels
    /// against the installer's project — pinned by
    /// `with_no_row_ownership_is_the_installer_projects_label` (W4R-12).
    #[test]
    fn a_service_without_a_row_is_supervised_with_no_ownership_reference() {
        // About the absent row itself (no request is made): without this the
        // test harness answers a sentinel row for an empty in-memory DB.
        let _allow =
            vct_launcher_core::services::service_endpoints::allow_compiled_default_on_this_thread();
        let db = Db::open_in_memory().unwrap();
        let none = supervision_for(&db, "local_models", "vco_local_models");
        assert!(
            none.compose_managed,
            "a missing container may still be created"
        );
        assert!(none.row.is_none());
        assert_eq!(none.container, "vco_local_models");
    }

    /// Owner ruling Q1: the Weaviate "waiting for your choice" row
    /// (`vco_managed`, `enabled = 0`) is never healed — starting it would
    /// duplicate the third-party Weaviate the user is being asked about.
    #[test]
    fn the_waiting_weaviate_row_is_never_healed() {
        use vct_launcher_core::db::service_endpoints::{EndpointMode, ServiceEndpointRow};
        let db = Db::open_in_memory().unwrap();
        let mut w =
            ServiceEndpointRow::new("weaviate", EndpointMode::VcoManaged, "localhost", 8081);
        w.grpc_port = Some(50052);
        w.enabled = false;
        db.service_endpoint_seed_for_tests(&w).unwrap();
        let s = supervision_for(&db, "weaviate", "vco_weaviate");
        assert!(!s.compose_managed);
        assert!(!service_eligible_for_restart(
            false,
            s.compose_managed,
            false
        ));
    }

    /// The row's container name is what gets probed (a vco_managed row may
    /// name its container; with no name the compose default applies).
    #[test]
    fn supervision_probes_the_rows_container() {
        use vct_launcher_core::db::service_endpoints::{EndpointMode, ServiceEndpointRow};
        let db = Db::open_in_memory().unwrap();
        let mut w =
            ServiceEndpointRow::new("weaviate", EndpointMode::VcoManaged, "localhost", 18081);
        w.grpc_port = Some(50053);
        w.container_name = Some("vco_weaviate_alt".into());
        db.service_endpoint_seed_for_tests(&w).unwrap();
        assert_eq!(
            supervision_for(&db, "weaviate", "vco_weaviate").container,
            "vco_weaviate_alt"
        );
        // No row on a harness DB: the sentinel row (vco_managed, unnamed).
        assert_eq!(
            supervision_for(&db, "local_models", "vco_local_models").container,
            "vco_local_models"
        );
    }

    // ----- backoff schedule -----

    #[test]
    fn backoff_schedule_is_exponential_then_capped() {
        let base = 45;
        // 45, 90, 180, 360, 720, 1440, then capped at 1800.
        assert_eq!(backoff_delay_secs(base, 0), 45);
        assert_eq!(backoff_delay_secs(base, 1), 90);
        assert_eq!(backoff_delay_secs(base, 2), 180);
        assert_eq!(backoff_delay_secs(base, 3), 360);
        assert_eq!(backoff_delay_secs(base, 4), 720);
        assert_eq!(backoff_delay_secs(base, 5), 1440);
        // 45 * 64 = 2880 > cap → cap.
        assert_eq!(backoff_delay_secs(base, 6), BACKOFF_CAP_SECS);
        assert_eq!(backoff_delay_secs(base, 7), BACKOFF_CAP_SECS);
    }

    #[test]
    fn backoff_delay_never_overflows() {
        // Pathologically large failure counts must saturate to the cap,
        // not panic on shift overflow / multiply overflow.
        assert_eq!(backoff_delay_secs(45, 62), BACKOFF_CAP_SECS);
        assert_eq!(backoff_delay_secs(45, 63), BACKOFF_CAP_SECS);
        assert_eq!(backoff_delay_secs(45, u32::MAX), BACKOFF_CAP_SECS);
        assert_eq!(backoff_delay_secs(u64::MAX, 1), BACKOFF_CAP_SECS);
    }

    // ----- give-up after N consecutive failures + reset on success -----

    #[test]
    fn gives_up_after_max_consecutive_failures() {
        let mut b = Backoff::default();
        assert!(!b.is_given_up());
        // 5 failures (MAX_CONSECUTIVE_FAILURES) → give up.
        for i in 1..=MAX_CONSECUTIVE_FAILURES {
            b.record_failure();
            if i < MAX_CONSECUTIVE_FAILURES {
                assert!(
                    !b.is_given_up(),
                    "must not give up before {} failures (at {})",
                    MAX_CONSECUTIVE_FAILURES,
                    i
                );
            }
        }
        assert!(
            b.is_given_up(),
            "must give up at exactly {} consecutive failures",
            MAX_CONSECUTIVE_FAILURES
        );
        assert_eq!(b.consecutive_failures, MAX_CONSECUTIVE_FAILURES);
        // Given-up service returns no next delay.
        assert_eq!(b.next_delay_secs(45), None);
    }

    #[test]
    fn reset_on_success_clears_counter_and_giveup() {
        let mut b = Backoff::default();
        for _ in 0..MAX_CONSECUTIVE_FAILURES {
            b.record_failure();
        }
        assert!(b.is_given_up());
        b.reset_on_success();
        assert_eq!(b.consecutive_failures, 0);
        assert!(!b.is_given_up());
        // After reset, the schedule starts over at `base`.
        assert_eq!(b.next_delay_secs(45), Some(45));
    }

    #[test]
    fn next_delay_tracks_failure_count() {
        let mut b = Backoff::default();
        assert_eq!(b.next_delay_secs(45), Some(45)); // 0 failures
        b.record_failure();
        assert_eq!(b.next_delay_secs(45), Some(90)); // 1 failure
        b.record_failure();
        assert_eq!(b.next_delay_secs(45), Some(180)); // 2 failures
    }

    // ----- status parsing -----

    #[test]
    fn parse_running_status_only_matches_running() {
        assert!(parse_running_status("running"));
        assert!(parse_running_status("running\n"));
        assert!(parse_running_status("  running  \n"));
        assert!(!parse_running_status("exited"));
        assert!(!parse_running_status("created"));
        assert!(!parse_running_status(""));
        assert!(!parse_running_status("Running")); // case-sensitive
        assert!(!parse_running_status("running x"));
    }

    // ----- canonical service list integrity -----

    #[test]
    fn canonical_services_map_to_vco_prefixed_containers() {
        // The watchdog must only ever touch `vco_*` containers — the
        // compose-defined infra stack. A typo here would let it act on
        // an unrelated container name.
        for (svc, container) in CANONICAL_INFRA_SERVICES.iter() {
            assert!(
                container.starts_with("vco_"),
                "container for service '{}' must be vco_-prefixed, got '{}'",
                svc,
                container
            );
        }
        // Exactly the three infra services, in the documented order.
        let names: Vec<&str> = CANONICAL_INFRA_SERVICES.iter().map(|(s, _)| *s).collect();
        assert_eq!(names, vec!["weaviate", "local_models", "code_embed"]);
    }

    /// v0.2.92 (WP-12) LEAVE-ALONE: the model gateway is a PROCESS, and THIS
    /// watchdog only knows how to heal containers.
    ///
    /// `lifecycle_api::canonical_service_skeletons` gained a `model_gateway`
    /// row so the hub's `/services/status` reports it. This list is a
    /// SEPARATE allowlist and must not follow: every name here reaches a
    /// `compose up <service>` invocation, and `compose up model_gateway`
    /// against a compose file that has no such service is at best an error
    /// and at worst a build of something unrelated. The exclusion is
    /// structural — nothing to add — and this test is what keeps it that
    /// way when someone later "syncs the two lists".
    ///
    /// v0.2.95 (R5c) RESTATES rather than relaxes the rule. The gateway now
    /// HAS a hub supervisor — `gateway_watchdog`, which probes `/health` and
    /// heals through `python -m vco_lib.gateway_ensure` — and it is a sibling
    /// module for exactly the reason this assertion exists: the two share no
    /// probe, no heal and no gate, so the only thing a merged list would buy
    /// is a name in an allowlist that can no longer be read as "these reach
    /// compose". The second half of this test pins that the sibling exists,
    /// so "the watchdog does not do it" can never again be read as "nobody
    /// does".
    #[test]
    fn watchdog_never_supervises_the_model_gateway_process() {
        let names: Vec<&str> = CANONICAL_INFRA_SERVICES.iter().map(|(s, _)| *s).collect();
        assert!(
            !names.contains(&"model_gateway"),
            "model_gateway is a process, not a vco_* container; the watchdog \
             must not try to heal it with a compose invocation"
        );
        // The supervision it is excluded FROM has a home. Calling the
        // sibling's decision function is what proves the module is compiled
        // in — a comment naming it would not.
        assert_eq!(
            crate::gateway_watchdog::disposition_for("registered_but_unrunnable"),
            crate::gateway_watchdog::Disposition::Unrunnable,
            "the gateway's own supervisor must exist; this list's exclusion is \
             a division of labour, not an absence of one"
        );
    }

    // ----- config from_env round-trip (defaults) -----

    #[test]
    fn watchdog_config_defaults_are_sane() {
        // Don't mutate process env (other tests run in parallel) — just
        // assert the building blocks produce the documented defaults.
        let cfg = WatchdogConfig {
            enabled: parse_enabled(None),
            interval: Duration::from_secs(parse_interval_secs(None)),
        };
        assert!(cfg.enabled);
        assert_eq!(cfg.interval, Duration::from_secs(DEFAULT_INTERVAL_SECS));
    }

    // ----- CONCERN-3: tri-state probe classifier (storm guard) -----

    #[test]
    fn classify_probe_running_only_on_exact_running() {
        assert_eq!(classify_probe(true, "running", ""), ContainerProbe::Running);
        assert_eq!(
            classify_probe(true, "running\n", ""),
            ContainerProbe::Running
        );
        assert_eq!(
            classify_probe(true, "  running \n", ""),
            ContainerProbe::Running
        );
    }

    #[test]
    fn classify_probe_authoritative_not_running_states() {
        for status in [
            "exited",
            "created",
            "dead",
            "paused",
            "stopped",
            "removing",
            "restarting",
        ] {
            assert_eq!(
                classify_probe(true, status, ""),
                ContainerProbe::NotRunning,
                "status '{}' must be authoritatively NotRunning",
                status
            );
        }
    }

    #[test]
    fn classify_probe_no_such_container_is_authoritative_not_running() {
        // inspect exits non-zero with this stderr when the container has
        // never been created — that IS down + restart-eligible.
        assert_eq!(
            classify_probe(false, "", "Error: no such container: vco_weaviate"),
            ContainerProbe::NotRunning
        );
        assert_eq!(
            classify_probe(
                false,
                "",
                "Error response from daemon: No such object: vco_local_models"
            ),
            ContainerProbe::NotRunning
        );
    }

    /// v0.2.100 (AD-5): only the exact phrasings mean "missing".
    #[test]
    fn classify_probe_not_found_elsewhere_is_not_missing() {
        assert_eq!(
            classify_probe(false, "", "crun: executable file `x` not found in $PATH"),
            ContainerProbe::ProbeError
        );
    }

    #[test]
    fn classify_probe_ambiguous_failures_are_probe_error() {
        // Non-zero exit that ISN'T "no such container" → ProbeError (skip),
        // NOT down. This is the storm guard: a transient daemon hiccup
        // must not be read as "all three containers down".
        assert_eq!(
            classify_probe(
                false,
                "",
                "permission denied while connecting to the daemon socket"
            ),
            ContainerProbe::ProbeError
        );
        assert_eq!(
            classify_probe(false, "", "Cannot connect to the Docker daemon"),
            ContainerProbe::ProbeError
        );
        // Zero exit but empty / unrecognized status token → ambiguous.
        assert_eq!(classify_probe(true, "", ""), ContainerProbe::ProbeError);
        assert_eq!(
            classify_probe(true, "Running", ""),
            ContainerProbe::ProbeError
        );
        assert_eq!(
            classify_probe(true, "weird-state", ""),
            ContainerProbe::ProbeError
        );
    }

    // ----- BLOCKER-2 / W6-B2: code_embed stack-membership gate -----

    #[test]
    #[serial_test::serial]
    fn code_embed_excluded_when_backend_is_ollama() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        let prev = std::env::var_os(ENV_CODE_EMBED_BACKEND);
        // No marker (a pre-v0.2.102 install) → the env rule.
        for v in ["ollama", "OLLAMA", " Ollama "] {
            std::env::set_var(ENV_CODE_EMBED_BACKEND, v);
            assert!(
                !code_embed_in_stack(None),
                "backend={:?} must exclude code_embed",
                v
            );
            assert!(!service_in_stack("code_embed", None));
            // weaviate / ollama are always in stack regardless.
            assert!(service_in_stack("weaviate", None));
            assert!(service_in_stack("local_models", None));
        }
        match prev {
            Some(p) => std::env::set_var(ENV_CODE_EMBED_BACKEND, p),
            None => std::env::remove_var(ENV_CODE_EMBED_BACKEND),
        }
    }

    #[test]
    #[serial_test::serial]
    fn code_embed_included_when_backend_unset_or_gpu() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        let prev = std::env::var_os(ENV_CODE_EMBED_BACKEND);
        std::env::remove_var(ENV_CODE_EMBED_BACKEND);
        assert!(
            code_embed_in_stack(None),
            "unset backend defaults to in-stack"
        );
        assert!(service_in_stack("code_embed", None));
        std::env::set_var(ENV_CODE_EMBED_BACKEND, "gpu");
        assert!(
            code_embed_in_stack(None),
            "gpu backend keeps code_embed in stack"
        );
        match prev {
            Some(p) => std::env::set_var(ENV_CODE_EMBED_BACKEND, p),
            None => std::env::remove_var(ENV_CODE_EMBED_BACKEND),
        }
    }

    /// W6-B2: the install's marker decides, per host class — the SAME
    /// decision `vco_lib.code_embed_serving.code_embed_in_stack` makes for
    /// install / compose. A marker beats the process env both ways.
    #[test]
    #[serial_test::serial]
    fn code_embed_follows_the_install_marker_per_host_class() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        let prev = std::env::var_os(ENV_CODE_EMBED_BACKEND);
        let dir = tempfile::tempdir().unwrap();
        let env_file = dir.path().join(".env");
        // NVIDIA >= 12 GB, CodeSage selected → in stack (even with a stale
        // `ollama` backend in the process env).
        std::env::set_var(ENV_CODE_EMBED_BACKEND, "ollama");
        std::fs::write(
            &env_file,
            "CODE_EMBED_BACKEND=gpu\nCODE_EMBED_IN_STACK=true\n",
        )
        .unwrap();
        assert!(code_embed_in_stack(Some(dir.path())));
        // GPU host whose code graphs use jina / qwen3 (served by Ollama), and
        // a CPU-only host → not in stack, even with an unset / `gpu` env.
        std::env::remove_var(ENV_CODE_EMBED_BACKEND);
        for marker in ["false", "FALSE", "0"] {
            std::fs::write(&env_file, format!("CODE_EMBED_IN_STACK={marker}\n")).unwrap();
            assert!(!code_embed_in_stack(Some(dir.path())), "marker={marker}");
            assert!(!service_in_stack("code_embed", Some(dir.path())));
            assert!(service_in_stack("local_models", Some(dir.path())));
        }
        // Unreadable / unrecognised marker → the legacy env rule.
        std::fs::write(&env_file, "CODE_EMBED_IN_STACK=maybe\n").unwrap();
        assert!(code_embed_in_stack(Some(dir.path())));
        match prev {
            Some(p) => std::env::set_var(ENV_CODE_EMBED_BACKEND, p),
            None => std::env::remove_var(ENV_CODE_EMBED_BACKEND),
        }
    }

    // ----- CONCERN-5: infrastructure_dir env-fallback resolution -----

    #[test]
    fn infrastructure_dir_from_root_requires_compose_file() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        // No infrastructure/docker-compose.yml yet → None.
        assert!(infrastructure_dir_from_root(root).is_none());
        // Create it → Some(<root>/infrastructure).
        let infra = root.join("infrastructure");
        std::fs::create_dir_all(&infra).unwrap();
        std::fs::write(infra.join("docker-compose.yml"), "services: {}\n").unwrap();
        let resolved = infrastructure_dir_from_root(root).expect("compose present → resolves");
        assert_eq!(resolved, infra);
    }

    // ----- v0.2.100 WP-02: delegation to the ONE install-root resolver -----

    fn plant_clone(root: &Path, id: &str) {
        std::fs::create_dir_all(root.join("infrastructure")).unwrap();
        std::fs::write(
            root.join("infrastructure").join("docker-compose.yml"),
            "services: {}\n",
        )
        .unwrap();
        std::fs::write(
            root.join("vct-module.json"),
            format!("{{\"id\": \"{}\"}}", id),
        )
        .unwrap();
    }

    #[test]
    fn infrastructure_dir_prefers_the_first_candidate_with_a_compose_file() {
        let dir = tempfile::tempdir().unwrap();
        let stale = dir.path().join("stale");
        let clone = dir.path().join("clone");
        plant_clone(&clone, "orchestrator");
        let exe = dir.path().join("elsewhere").join("vct-hub");
        assert_eq!(
            infrastructure_dir_from_candidates(vec![stale, clone.clone()], &exe),
            Some(clone.join("infrastructure"))
        );
    }

    /// F-W2-10: a candidate with a compose file but no clone identity (a
    /// user project carrying a bundled compose copy) is skipped, and the
    /// valid second candidate wins — not the exe walk.
    #[test]
    fn infrastructure_dir_skips_a_candidate_that_fails_identity() {
        let dir = tempfile::tempdir().unwrap();
        let project = dir.path().join("user_project");
        plant_clone(&project, "some-other-module");
        let clone = dir.path().join("clone");
        plant_clone(&clone, "orchestrator");
        let exe = dir.path().join("elsewhere").join("vct-hub");
        assert_eq!(
            infrastructure_dir_from_candidates(vec![project, clone.clone()], &exe),
            Some(clone.join("infrastructure"))
        );
    }

    #[test]
    fn infrastructure_dir_walks_from_the_exe_when_no_candidate_resolves() {
        let dir = tempfile::tempdir().unwrap();
        let clone = dir.path().join("clone");
        plant_clone(&clone, "orchestrator");
        let exe = clone
            .join("launcher")
            .join("dist")
            .join("linux-x64")
            .join("vct-hub");
        assert_eq!(
            infrastructure_dir_from_candidates(vec![], &exe),
            Some(clone.join("infrastructure"))
        );
    }

    #[test]
    fn infrastructure_dir_never_walks_into_an_unrelated_repo() {
        // A compose file under an unrelated tree whose manifest is some other
        // module's: the identity-checked walk refuses it.
        let dir = tempfile::tempdir().unwrap();
        let other = dir.path().join("home");
        plant_clone(&other, "dotfiles");
        std::fs::create_dir_all(other.join(".git")).unwrap();
        let exe = other.join("bin").join("vct-hub");
        assert_eq!(infrastructure_dir_from_candidates(vec![], &exe), None);
    }

    // ----- v0.2.100 WP-06: the create path is the guarded verb -----

    /// F-W2-14: without a wrapper the watchdog's ONLY compose is the guarded
    /// verb, for exactly the healed service, removing nothing.
    #[test]
    fn the_create_request_names_only_the_healed_service_and_removes_nothing() {
        let infra = Path::new("/opt/vco/infrastructure");
        for svc in CoreService::ALL {
            let req = watchdog_up_request(infra, svc, "podman");
            assert_eq!(req.services, &[svc.name()]);
            assert!(req.recreate.is_empty(), "the watchdog never removes");
            assert!(
                !req.guard_only,
                "the verb composes when no wrapper is shipped"
            );
            let argv = vct_launcher_core::services::container_ownership::guarded_up_args(&req);
            assert_eq!(&argv[..3], &["-m", "vco_lib.service_lifecycle", "up"]);
        }
    }

    #[test]
    fn the_create_request_has_no_unknown_service_fallthrough() {
        // The request takes a CoreService, so there is no name to fall
        // through on; every supervised name maps to itself, and anything
        // else is refused before a request is built.
        for (svc, _) in CANONICAL_INFRA_SERVICES {
            assert_eq!(watchdog_create_target(svc).map(CoreService::name), Ok(svc));
        }
        for svc in ["ollama", "model_gateway", "anything_else", ""] {
            let err = watchdog_create_target(svc).unwrap_err();
            assert!(err.contains("not a core service"), "{err}");
        }
    }

    #[test]
    fn the_verbs_reply_is_success_only_when_it_cleared_and_composed() {
        let ok = UpReply {
            code: Some(0),
            cleared: vec!["local_models".into()],
            ..UpReply::default()
        };
        assert!(up_reply_result("local_models", &ok).is_ok());
        let refused = UpReply {
            code: Some(3),
            refused: vec!["local_models".into()],
            output: "  [ollama] recreate refused — data".into(),
            ..UpReply::default()
        };
        assert!(up_reply_result("local_models", &refused)
            .unwrap_err()
            .contains("refused"));
        let failed = UpReply {
            code: Some(1),
            cleared: vec!["local_models".into()],
            ..UpReply::default()
        };
        assert!(up_reply_result("local_models", &failed).is_err());
        let nothing = UpReply {
            code: Some(0),
            ..UpReply::default()
        };
        assert!(
            up_reply_result("local_models", &nothing).is_err(),
            "exit 0 with nothing cleared is not a create"
        );
    }

    // ----- v0.2.100 WP-06 (AD-5): heal_service over a scripted runtime -----

    use vct_launcher_core::services::container_ownership::fake::{
        fail, inspect_line, ok, FakeRunner,
    };

    const QUICK: VerifyPolicy = VerifyPolicy {
        timeout: Duration::from_millis(40),
        interval: Duration::from_millis(5),
    };
    /// Labels a podman-compose container of `project` carries (built from
    /// the ownership module's constants — no label key is spelled here).
    fn compose_labels(project: &str) -> String {
        use vct_launcher_core::services::container_ownership::{
            COMPOSE_PROJECT_LABEL, PODMAN_COMPOSE_PROJECT_LABEL,
        };
        serde_json::json!({ COMPOSE_PROJECT_LABEL: project, PODMAN_COMPOSE_PROJECT_LABEL: project })
            .to_string()
    }

    fn managed_row(service: &str) -> ServiceEndpointRow {
        use vct_launcher_core::db::service_endpoints::EndpointMode;
        ServiceEndpointRow::new(service, EndpointMode::VcoManaged, "localhost", 1)
    }

    /// The 2026-09-29 shape: a row-managed service whose stopped container
    /// carries ANOTHER project's label is never composed, removed or
    /// started — Foreign, and the create path is never reached.
    #[tokio::test]
    async fn a_foreign_labelled_container_is_never_touched() {
        let r = FakeRunner::new("podman");
        r.on(
            "inspect",
            ok(&inspect_line("exited", &compose_labels("vibecoded"))),
        );
        let row = managed_row("code_embed");
        let composed = std::cell::Cell::new(false);
        let out = heal_service(
            &r,
            Some(&row),
            "vco_code_embed",
            Some("infrastructure"),
            None,
            || {
                composed.set(true);
                async { Ok(()) }
            },
            QUICK,
        )
        .await;
        assert!(
            matches!(&out, HealOutcome::Foreign(why) if why.contains("vibecoded")),
            "{out:?}"
        );
        assert!(!composed.get(), "no compose spawn for a foreign container");
        assert_eq!(r.verbs(), vec!["inspect"], "no start/rm/up: only the read");
        // … and the ledger records it (the tick's foreign set → an entry).
        let mut now = BTreeMap::new();
        if let HealOutcome::Foreign(why) = out {
            now.insert("code_embed".to_string(), format!("'vco_code_embed' {why}"));
        }
        match foreign_ledger_change(None, &now) {
            ForeignLedger::Emit { detected } => {
                assert!(detected.contains("code_embed") && detected.contains("vibecoded"))
            }
            other => panic!("expected an entry, got {other:?}"),
        }
    }

    /// "Issued" is never success: the create path "succeeds" and the
    /// container is still absent → Failed (the tick records a failure and
    /// does NOT reset the backoff).
    #[tokio::test]
    async fn a_create_that_leaves_no_container_is_a_failure() {
        let r = FakeRunner::new("podman");
        r.on("inspect", fail("Error: no such container vco_code_embed"));
        r.on("ps", ok("[]"));
        let row = managed_row("code_embed");
        let out = heal_service(
            &r,
            Some(&row),
            "vco_code_embed",
            Some("infrastructure"),
            None,
            || async { Ok(()) },
            QUICK,
        )
        .await;
        assert!(
            matches!(&out, HealOutcome::Failed(e) if e.contains("not running")),
            "{out:?}"
        );
        let mut b = Backoff::default();
        if let HealOutcome::Failed(_) = out {
            b.record_failure();
        }
        assert_eq!(
            b.consecutive_failures, 1,
            "the failure is recorded, the budget not reset"
        );
    }

    /// An owned stopped container is STARTED by name (never composed) and
    /// counted only once verified running.
    #[tokio::test]
    async fn an_owned_stopped_container_is_started_by_name_and_verified() {
        let r = FakeRunner::new("podman");
        r.on(
            "inspect",
            ok(&inspect_line("exited", &compose_labels("infrastructure"))),
        );
        r.on(
            "inspect",
            ok(&inspect_line("running", &compose_labels("infrastructure"))),
        );
        r.on("start", ok(""));
        let row = managed_row("local_models");
        let out = heal_service(
            &r,
            Some(&row),
            "vco_local_models",
            Some("infrastructure"),
            None,
            || async { panic!("an existing container is never composed") },
            QUICK,
        )
        .await;
        assert_eq!(out, HealOutcome::Verified { action: "start" });
        assert!(r.verbs().contains(&"start".to_string()));
        assert!(!r.verbs().iter().any(|v| v == "rm"));
    }

    /// W4R-12: with NO service row, an existing container's ownership comes
    /// from its compose label against the INSTALLER's project — a match is
    /// Owned (started by name, verified), any other project is Foreign
    /// (nothing touched).
    #[tokio::test]
    async fn with_no_row_ownership_is_the_installer_projects_label() {
        let r = FakeRunner::new("podman");
        r.on(
            "inspect",
            ok(&inspect_line("exited", &compose_labels("infrastructure"))),
        );
        r.on(
            "inspect",
            ok(&inspect_line("running", &compose_labels("infrastructure"))),
        );
        r.on("start", ok(""));
        let out = heal_service(
            &r,
            None,
            "vco_local_models",
            Some("infrastructure"),
            None,
            || async { panic!("an existing container is never composed") },
            QUICK,
        )
        .await;
        assert_eq!(out, HealOutcome::Verified { action: "start" });

        let r = FakeRunner::new("podman");
        r.on(
            "inspect",
            ok(&inspect_line("exited", &compose_labels("vibecoded"))),
        );
        let out = heal_service(
            &r,
            None,
            "vco_local_models",
            Some("infrastructure"),
            None,
            || async { panic!("never composed") },
            QUICK,
        )
        .await;
        assert!(
            matches!(&out, HealOutcome::Foreign(why) if why.contains("vibecoded")),
            "{out:?}"
        );
        assert_eq!(r.verbs(), vec!["inspect"], "only the read");
    }

    /// Paused → `unpause`, never `start`/`up`.
    #[tokio::test]
    async fn a_paused_container_is_unpaused() {
        let r = FakeRunner::new("docker");
        r.on(
            "inspect",
            ok(&inspect_line("paused", &compose_labels("infrastructure"))),
        );
        r.on(
            "inspect",
            ok(&inspect_line("running", &compose_labels("infrastructure"))),
        );
        r.on("unpause", ok(""));
        let row = managed_row("weaviate");
        let out = heal_service(
            &r,
            Some(&row),
            "vco_weaviate",
            Some("infrastructure"),
            None,
            || async { panic!("never composed") },
            QUICK,
        )
        .await;
        assert_eq!(out, HealOutcome::Verified { action: "unpause" });
        assert!(!r.verbs().iter().any(|v| v == "start"));
    }

    /// A start that exits 0 but leaves the container stopped is a failure.
    #[tokio::test]
    async fn a_start_that_does_not_stick_is_a_failure() {
        let r = FakeRunner::new("podman");
        r.on(
            "inspect",
            ok(&inspect_line("exited", &compose_labels("infrastructure"))),
        );
        r.on("start", ok(""));
        let row = managed_row("local_models");
        let out = heal_service(
            &r,
            Some(&row),
            "vco_local_models",
            Some("infrastructure"),
            None,
            || async { Ok(()) },
            QUICK,
        )
        .await;
        assert!(matches!(out, HealOutcome::Failed(_)), "{out:?}");
    }

    /// Unreadable state, a storage-only leftover, and unknown ownership all
    /// skip the tick — nothing acted on, nothing composed.
    #[tokio::test]
    async fn undecidable_states_skip_the_tick() {
        let row = managed_row("code_embed");
        let never = || async { panic!("never composed") };
        let r = FakeRunner::new("podman");
        r.on("inspect", fail("Error: no such container vco_code_embed"));
        r.on(
            "ps",
            ok(r#"[{"Names":["vco_code_embed"],"State":"storage"}]"#),
        );
        assert!(matches!(
            heal_service(
                &r,
                Some(&row),
                "vco_code_embed",
                Some("infrastructure"),
                None,
                never,
                QUICK
            )
            .await,
            HealOutcome::Skipped(_)
        ));
        let r = FakeRunner::new("podman");
        r.on("inspect", fail("Error: cannot connect to podman socket"));
        assert!(matches!(
            heal_service(
                &r,
                Some(&row),
                "vco_code_embed",
                Some("infrastructure"),
                None,
                never,
                QUICK
            )
            .await,
            HealOutcome::Skipped(_)
        ));
        let r = FakeRunner::new("podman");
        r.on(
            "inspect",
            ok(&inspect_line("exited", &compose_labels("infrastructure"))),
        );
        assert!(matches!(
            heal_service(&r, Some(&row), "vco_code_embed", None, None, never, QUICK).await,
            HealOutcome::Skipped(_)
        ));
        assert_eq!(r.verbs(), vec!["inspect"]);
    }

    // ----- v0.2.102 W6-B2 last round: selection → marker → supervision -----

    /// Selecting CodeSage on a GPU host whose install runs no container: the
    /// changed selection inputs run the refresh (here a stand-in writing the
    /// marker the Python decision would), the stack gate then admits
    /// code_embed, and the heal path CREATES the missing container.
    /// Deselecting drops the marker → not supervised. Unchanged inputs →
    /// no refresh at all.
    #[tokio::test]
    async fn a_codesage_selection_brings_the_container_up_and_deselecting_stops_supervising_it() {
        let last = std::sync::Mutex::new(None);
        let dir = tempfile::tempdir().unwrap();
        let env_file = dir.path().join(".env");
        std::fs::write(
            &env_file,
            "CODE_EMBED_HOST_GPU=true\nCODE_EMBED_IN_STACK=false\n",
        )
        .unwrap();
        assert!(
            !code_embed_in_stack(Some(dir.path())),
            "no container before the selection"
        );

        // Select CodeSage → the inputs change → the refresh turns the marker on.
        let ran =
            refresh_code_embed_marker_if_changed(&last, Some("pin=codesage".into()), || async {
                std::fs::write(
                    &env_file,
                    "CODE_EMBED_HOST_GPU=true\nCODE_EMBED_IN_STACK=true\n",
                )
                .unwrap();
                true
            })
            .await;
        assert!(ran);
        assert!(service_in_stack("code_embed", Some(dir.path())));
        // … and the tick's heal path creates the missing container.
        let r = FakeRunner::new("podman");
        r.on("inspect", fail("Error: no such container vco_code_embed"));
        r.on("ps", ok("[]"));
        r.on(
            "inspect",
            ok(&inspect_line("running", &compose_labels("infrastructure"))),
        );
        let created = std::cell::Cell::new(false);
        let out = heal_service(
            &r,
            Some(&managed_row("code_embed")),
            "vco_code_embed",
            Some("infrastructure"),
            None,
            || {
                created.set(true);
                async { Ok(()) }
            },
            QUICK,
        )
        .await;
        assert!(created.get(), "the missing container is composed: {out:?}");
        assert!(matches!(out, HealOutcome::Verified { .. }), "{out:?}");

        // Same inputs next tick → no refresh run.
        let again =
            refresh_code_embed_marker_if_changed(&last, Some("pin=codesage".into()), || async {
                panic!("unchanged inputs must not re-run the refresh")
            })
            .await;
        assert!(!again);

        // Deselect → the marker drops → the stack gate excludes code_embed.
        refresh_code_embed_marker_if_changed(&last, Some("pin=jina".into()), || async {
            std::fs::write(
                &env_file,
                "CODE_EMBED_HOST_GPU=true\nCODE_EMBED_IN_STACK=false\n",
            )
            .unwrap();
            true
        })
        .await;
        assert!(!service_in_stack("code_embed", Some(dir.path())));
    }

    /// A failed refresh forgets the inputs, so the next tick retries.
    #[tokio::test]
    async fn a_failed_marker_refresh_is_retried_next_tick() {
        let last = std::sync::Mutex::new(None);
        assert!(
            refresh_code_embed_marker_if_changed(&last, Some("x".into()), || async { false }).await
        );
        assert!(
            refresh_code_embed_marker_if_changed(&last, Some("x".into()), || async { true }).await
        );
        assert!(
            !refresh_code_embed_marker_if_changed(&last, Some("x".into()), || async { true }).await
        );
        assert!(!refresh_code_embed_marker_if_changed(&last, None, || async { true }).await);
    }

    // ----- v0.2.102 W5-A (M3): declared-unmanaged containers ------------

    /// Declared → untouched: not one runtime call (no inspect, start or
    /// create). Undeclared, the same stopped VCO container is started and
    /// verified. Both runtimes.
    #[tokio::test]
    async fn a_declared_unmanaged_container_is_never_touched_and_an_undeclared_one_is_healed() {
        for runtime in ["podman", "docker"] {
            let mut declared = BTreeMap::new();
            declared.insert(
                "vco_local_models".to_string(),
                "declared unmanaged by project 'peer-project'".to_string(),
            );
            let declared: Result<BTreeMap<String, String>, String> = Ok(declared);
            let row = managed_row("local_models");

            let r = FakeRunner::new(runtime);
            let why = declared_unmanaged_why(&declared, "vco_local_models");
            let out = heal_service(
                &r,
                Some(&row),
                "vco_local_models",
                Some("infrastructure"),
                why.as_deref(),
                || async { panic!("a declared container is never created") },
                QUICK,
            )
            .await;
            assert!(
                matches!(&out, HealOutcome::Unmanaged(w) if w.contains("peer-project")),
                "{runtime}: {out:?}"
            );
            assert!(
                r.verbs().is_empty(),
                "{runtime}: no runtime call at all, got {:?}",
                r.verbs()
            );

            let r = FakeRunner::new(runtime);
            r.on(
                "inspect",
                ok(&inspect_line("exited", &compose_labels("infrastructure"))),
            );
            r.on(
                "inspect",
                ok(&inspect_line("running", &compose_labels("infrastructure"))),
            );
            r.on("start", ok(""));
            let why = declared_unmanaged_why(&declared, "vco_weaviate");
            assert!(why.is_none());
            let out = heal_service(
                &r,
                Some(&row),
                "vco_weaviate",
                Some("infrastructure"),
                why.as_deref(),
                || async { panic!("an existing container is never composed") },
                QUICK,
            )
            .await;
            assert_eq!(out, HealOutcome::Verified { action: "start" }, "{runtime}");
        }
    }

    /// An unreadable declaration list keeps every container hands-off.
    #[test]
    fn unreadable_declarations_heal_nothing() {
        let declared: Result<BTreeMap<String, String>, String> = Err("disk I/O error".into());
        let why = declared_unmanaged_why(&declared, "vco_weaviate").expect("hands-off");
        assert!(why.contains("could not be read"), "{why}");
    }

    // ----- v0.2.102 P299-B3: the give-up reaches the ledger -------------

    /// A start that never sticks, MAX times in a row → the service crosses
    /// into "given up" and the ledger change is an entry naming the service,
    /// the attempts, the last error and a remedy. Then the leave-alone arm:
    /// the service seen healthy again resolves it.
    #[tokio::test]
    async fn repeated_failed_heals_write_the_gave_up_entry_and_recovery_clears_it() {
        let row = managed_row("local_models");
        let mut backoff = Backoff::default();
        let mut gave_up: BTreeMap<String, GaveUp> = BTreeMap::new();
        let mut crossings = 0;
        for _ in 0..MAX_CONSECUTIVE_FAILURES {
            let r = FakeRunner::new("podman");
            r.on(
                "inspect",
                ok(&inspect_line("exited", &compose_labels("infrastructure"))),
            );
            r.on("start", ok(""));
            let out = heal_service(
                &r,
                Some(&row),
                "vco_local_models",
                Some("infrastructure"),
                None,
                || async { Ok(()) },
                QUICK,
            )
            .await;
            assert!(matches!(out, HealOutcome::Failed(_)), "{out:?}");
            if apply_heal_outcome(
                "local_models",
                "vco_local_models",
                &out,
                &mut backoff,
                &mut gave_up,
            ) {
                crossings += 1;
            }
        }
        assert_eq!(crossings, 1, "the crossing is reported exactly once");
        let g = gave_up.get("local_models").expect("given up");
        assert_eq!(g.attempts, MAX_CONSECUTIVE_FAILURES);
        assert!(g.last_error.contains("not running"), "{g:?}");
        match gave_up_ledger_change(None, &gave_up) {
            GaveUpLedger::Emit { detected, command } => {
                assert!(
                    detected.contains("local_models") && detected.contains("vco_local_models"),
                    "{detected}"
                );
                assert!(
                    detected.contains(&format!("{} failed heal", MAX_CONSECUTIVE_FAILURES)),
                    "{detected}"
                );
                assert!(command.contains("install.py --update"), "{command}");
            }
            other => panic!("expected an entry, got {other:?}"),
        }
        let recorded = gave_up.clone();
        assert_eq!(
            gave_up_ledger_change(Some(&recorded), &gave_up),
            GaveUpLedger::Unchanged
        );

        // Leave-alone arm: the next heal verifies → the record resolves.
        let r = FakeRunner::new("docker");
        r.on(
            "inspect",
            ok(&inspect_line("exited", &compose_labels("infrastructure"))),
        );
        r.on(
            "inspect",
            ok(&inspect_line("running", &compose_labels("infrastructure"))),
        );
        r.on("start", ok(""));
        let out = heal_service(
            &r,
            Some(&row),
            "vco_local_models",
            Some("infrastructure"),
            None,
            || async { Ok(()) },
            QUICK,
        )
        .await;
        assert!(!apply_heal_outcome(
            "local_models",
            "vco_local_models",
            &out,
            &mut backoff,
            &mut gave_up
        ));
        assert!(gave_up.is_empty() && !backoff.is_given_up());
        assert_eq!(
            gave_up_ledger_change(Some(&recorded), &gave_up),
            GaveUpLedger::Resolve
        );
    }

    /// Below the budget nothing is written; skips / foreign / unmanaged never
    /// count toward it.
    #[test]
    fn fewer_failures_and_non_failures_write_nothing() {
        let mut backoff = Backoff::default();
        let mut gave_up = BTreeMap::new();
        for _ in 1..MAX_CONSECUTIVE_FAILURES {
            apply_heal_outcome(
                "weaviate",
                "vco_weaviate",
                &HealOutcome::Failed("x".into()),
                &mut backoff,
                &mut gave_up,
            );
        }
        for o in [
            HealOutcome::Skipped("s".into()),
            HealOutcome::Foreign("f".into()),
            HealOutcome::Unmanaged("u".into()),
        ] {
            apply_heal_outcome("weaviate", "vco_weaviate", &o, &mut backoff, &mut gave_up);
        }
        assert!(gave_up.is_empty());
        assert_eq!(backoff.consecutive_failures, MAX_CONSECUTIVE_FAILURES - 1);
        assert_eq!(gave_up_ledger_change(None, &gave_up), GaveUpLedger::Resolve);
    }

    #[test]
    fn the_foreign_record_is_written_on_change_and_resolved_when_gone() {
        let mut a = BTreeMap::new();
        a.insert("local_models".to_string(), "x".to_string());
        assert!(matches!(
            foreign_ledger_change(None, &a),
            ForeignLedger::Emit { .. }
        ));
        assert_eq!(
            foreign_ledger_change(Some(&a), &a),
            ForeignLedger::Unchanged
        );
        assert_eq!(
            foreign_ledger_change(Some(&a), &BTreeMap::new()),
            ForeignLedger::Resolve
        );
        assert_eq!(
            foreign_ledger_change(None, &BTreeMap::new()),
            ForeignLedger::Resolve
        );
    }

    // ----- BLOCKER-2: stack-wrapper discovery relative to infra_dir -----

    #[test]
    fn find_stack_wrapper_resolves_relative_to_orchestrator_root() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let infra = root.join("infrastructure");
        std::fs::create_dir_all(&infra).unwrap();
        // No scripts/ yet → None.
        assert!(find_stack_wrapper(&infra).is_none());
        // Ship the wrapper.
        let scripts = root.join("scripts");
        std::fs::create_dir_all(&scripts).unwrap();
        let name = if cfg!(target_os = "windows") {
            "launch-claude-mcp-stack.ps1"
        } else {
            "launch-claude-mcp-stack.sh"
        };
        let wrapper = scripts.join(name);
        std::fs::write(&wrapper, "#!/usr/bin/env bash\n").unwrap();
        let found = find_stack_wrapper(&infra).expect("wrapper shipped → found");
        assert_eq!(found, wrapper);
    }

    // ----- BLOCKER-1: pause-marker consumer delegates to shared helper ---

    #[test]
    #[serial_test::serial]
    fn is_service_paused_reads_shared_marker() {
        // Redirect vct_root_dir at a temp dir + verify the consumer here
        // sees a marker the shared PRODUCER created (same path → wired).
        let _dir = vct_launcher_core::test_env::state_dir_guard();

        assert!(!is_service_paused("weaviate"));
        // Producer side (shared helper) drops the marker.
        watchdog_pause::create_pause_marker("weaviate").unwrap();
        // Consumer side (this module's delegation) must see it.
        assert!(is_service_paused("weaviate"));
        assert!(pause_marker_path("weaviate").ends_with("watchdog-paused/weaviate"));
        watchdog_pause::remove_pause_marker("weaviate").unwrap();
        assert!(!is_service_paused("weaviate"));
    }

    /// The supervisor loop asks by service key (`local_models`); the marker
    /// the launcher's Stop writes, and one left from before v0.2.111, are
    /// the same `watchdog-paused/ollama` file.
    #[test]
    #[serial_test::serial]
    fn local_models_pause_reads_the_kept_marker_file() {
        let _dir = vct_launcher_core::test_env::state_dir_guard();
        let key = CoreService::LocalModels.name();
        assert!(CANONICAL_INFRA_SERVICES.iter().any(|(s, _)| *s == key));
        assert!(!is_service_paused(key));
        std::fs::create_dir_all(watchdog_pause::pause_dir()).unwrap();
        std::fs::write(watchdog_pause::pause_dir().join("ollama"), b"").unwrap();
        assert!(
            is_service_paused(key),
            "a marker written before the update pauses it"
        );
        watchdog_pause::remove_pause_marker(key).unwrap();
        assert!(
            !watchdog_pause::pause_dir().join("ollama").exists(),
            "a Start clears it"
        );
        watchdog_pause::create_pause_marker(key).unwrap();
        assert!(pause_marker_path(key).ends_with("watchdog-paused/ollama"));
    }

    // ----- v0.2.105: adopted + autostart rows, healed by name when VCO's own -----

    fn adopted_row(
        service: &str,
        container: &str,
        project: &str,
        autostart: bool,
    ) -> ServiceEndpointRow {
        use vct_launcher_core::db::service_endpoints::EndpointMode;
        let mut r =
            ServiceEndpointRow::new(service, EndpointMode::AdoptedContainer, "localhost", 1);
        r.container_name = Some(container.into());
        r.compose_project = Some(project.into());
        r.autostart = autostart;
        r
    }

    /// The 2026-10-29 shape: VCO's own Ollama recorded as `adopted_container`
    /// + autostart, its container labelled with the installer's project and
    /// stopped → started BY NAME and verified (never composed, never rm).
    #[tokio::test]
    async fn an_adopted_autostart_row_of_vcos_own_container_is_started_by_name() {
        let r = FakeRunner::new("podman");
        r.on(
            "inspect",
            ok(&inspect_line("exited", &compose_labels("infrastructure"))),
        );
        r.on(
            "inspect",
            ok(&inspect_line("running", &compose_labels("infrastructure"))),
        );
        r.on("start", ok(""));
        let out = heal_adopted_by_name(&r, "vco_local_models", Some("infrastructure"), QUICK).await;
        assert_eq!(out, HealOutcome::Verified { action: "start" });
        assert!(
            !r.verbs().iter().any(|v| v == "rm" || v == "up"),
            "{:?}",
            r.verbs()
        );
    }

    /// Leave-alone: a container adopted from SOMEONE ELSE (another compose
    /// project — even though the row records that project) is never started.
    #[tokio::test]
    async fn an_adopted_container_of_another_project_is_never_started() {
        let r = FakeRunner::new("podman");
        r.on(
            "inspect",
            ok(&inspect_line("exited", &compose_labels("their_stack"))),
        );
        let out = heal_adopted_by_name(&r, "their_weaviate", Some("infrastructure"), QUICK).await;
        assert!(
            matches!(&out, HealOutcome::NotOurs(why) if why.contains("their_stack")),
            "{out:?}"
        );
        assert_eq!(r.verbs(), vec!["inspect"], "only the read");

        // No compose label at all (a `podman run` container) → not ours either.
        let r = FakeRunner::new("docker");
        r.on("inspect", ok(&inspect_line("exited", "null")));
        let out = heal_adopted_by_name(&r, "my_ollama", Some("infrastructure"), QUICK).await;
        assert!(matches!(out, HealOutcome::NotOurs(_)), "{out:?}");
        assert_eq!(r.verbs(), vec!["inspect"]);
    }

    /// Leave-alone: a MISSING adopted container is never created.
    #[tokio::test]
    async fn a_missing_adopted_container_is_never_created() {
        let r = FakeRunner::new("podman");
        r.on("inspect", fail("Error: no such container vco_weaviate"));
        r.on("ps", ok("[]"));
        let out = heal_adopted_by_name(&r, "vco_weaviate", Some("infrastructure"), QUICK).await;
        assert!(matches!(out, HealOutcome::NotOurs(_)), "{out:?}");
        assert!(
            !r.verbs()
                .iter()
                .any(|v| v == "start" || v == "up" || v == "create"),
            "{:?}",
            r.verbs()
        );
        // … and it costs no crash-loop budget.
        let mut b = Backoff::default();
        let mut gave_up = BTreeMap::new();
        assert!(!apply_heal_outcome(
            "weaviate",
            "vco_weaviate",
            &out,
            &mut b,
            &mut gave_up
        ));
        assert_eq!(b.consecutive_failures, 0);
    }

    /// The supervision gate: adopted + autostart → by-name supervision;
    /// adopted WITHOUT autostart, or an adopted URL → nothing at all.
    #[test]
    fn only_an_adopted_autostart_row_is_supervised_by_name() {
        use vct_launcher_core::db::service_endpoints::EndpointMode;
        let db = Db::open_in_memory().unwrap();
        let mut w = adopted_row("weaviate", "vco_weaviate", "infrastructure", true);
        w.grpc_port = Some(50052);
        db.service_endpoint_seed_for_tests(&w).unwrap();
        db.service_endpoint_seed_for_tests(&adopted_row(
            "local_models",
            "vco_local_models",
            "infrastructure",
            false,
        ))
        .unwrap();
        let mut c =
            ServiceEndpointRow::new("code_embed", EndpointMode::VcoManaged, "localhost", 11440);
        c.container_name = Some("vco_code_embed".into());
        db.service_endpoint_seed_for_tests(&c).unwrap();

        let weaviate = supervision_for(&db, "weaviate", "vco_weaviate");
        assert!(!weaviate.compose_managed && weaviate.by_name_only && weaviate.may_heal());
        assert_eq!(weaviate.container, "vco_weaviate");
        let ollama = supervision_for(&db, "local_models", "vco_local_models");
        assert!(
            !ollama.may_heal(),
            "an adopted row without autostart is its owner's to start"
        );
        let code_embed = supervision_for(&db, "code_embed", "vco_code_embed");
        assert!(code_embed.compose_managed && !code_embed.by_name_only);

        db.service_endpoint_seed_for_tests(&ServiceEndpointRow::new(
            "local_models",
            EndpointMode::AdoptedExternal,
            "localhost",
            11434,
        ))
        .unwrap();
        assert!(
            !supervision_for(&db, "local_models", "vco_local_models").may_heal(),
            "an adopted URL has no lifecycle"
        );
    }
}
