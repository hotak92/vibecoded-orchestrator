// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! v0.2.49 Stream B — per-project enable/disable toggle for global-scope modules.
//!
//! A *global-scope* module (declared via `manifest.install.scope = "global"`
//! by Stream A) has at most one install row on the host but is shareable
//! across every registered project. Without this toggle, the user has no
//! way to silence such a module per-project — the cosine-based RL
//! reranker, for instance, would fire on every project's `hybrid_search`
//! call once a single license activates it.
//!
//! ## Design
//!
//! The toggle is a row in `module_settings` with key
//! [`vct_launcher_core::db::settings::MODULE_ENABLED_FOR_PROJECT_KEY`]
//! ("`enabled_for_project`") and JSON-boolean value. Default when no row
//! exists: enabled. Reader fails open on malformed values (see DB-layer
//! docstring).
//!
//! Three seeding paths keep the rows in sync with the rest of the system:
//!
//! 1. **Project creation** — `create_project_v2` calls
//!    [`seed_enabled_rows_for_new_project`] which enumerates every
//!    currently-installed global-scope module across the host and writes
//!    `enabled=true` for the new project.
//! 2. **Module install** — when a global-scope module finishes installing,
//!    `install_module_for_project` (in `commands::modules`) calls
//!    [`seed_enabled_rows_for_new_global_module`] which writes
//!    `enabled=true` for every existing project so the module is on by
//!    default everywhere.
//! 3. **Module uninstall** — when a global-scope module is uninstalled,
//!    `uninstall_module_v2` calls [`clear_enabled_rows_for_uninstalled_module`]
//!    which deletes every per-project enable row so a future reinstall
//!    starts clean.
//!
//! All three paths are soft-fail per-row so a single broken row doesn't
//! block the surrounding action (project creation, install, uninstall).
//!
//! ## What this does NOT gate
//!
//! Stream B is explicitly **not** allowed to silently drop training-event
//! logs from the RL Reranker. The gate prevents the RL CLIENT (the
//! `weaviate_mcp` server) from issuing rerank requests when the project's
//! flag is `false`; the SERVER's local-JSONL telemetry path is unaffected
//! and continues writing per-project event files. See the
//! `_rl_cache_and_rerank` call site for the consumer.

use tauri::{command, AppHandle, Emitter, Manager, State};

use std::path::PathBuf;

use crate::db::Db;
use vct_launcher_core::db::settings::ModuleEnableState;
use vct_launcher_core::manifest::ModuleManifest;
use vct_launcher_core::process::CommandExt as _;

/// Tauri event name used to notify the Svelte renderer that a module's
/// per-project enable flag flipped. The renderer redraws affected tabs
/// (per-project Modules panel, RL Reranker dashboard) on receipt.
pub const MODULE_ENABLED_EVENT: &str = "module:enabled-for-project-changed";

#[derive(Debug, Clone, serde::Serialize)]
pub struct ModuleEnabledChangedEvent {
    pub project_id: String,
    pub module_id: String,
    pub enabled: bool,
}

/// Set the per-project enable flag for a (global-scope) module.
///
/// Auth/permission model: the launcher's Tauri command surface is local-
/// only (no remote callers), so no per-call authentication is performed
/// — same as the sibling `set_project_module_enabled` command below
/// (moved here from `diagrams_cmd` in v0.2.102). The audit log records
/// every flip for forensic trace.
///
/// Returns `Ok(())` on success. Errors propagate the DB-layer message
/// (parser failure on a hand-edited row, FK violation if `project_id`
/// doesn't exist, etc.) — the GUI surfaces them via toast.
#[command]
pub async fn module_set_enabled_for_project(
    project_id: String,
    module_id: String,
    enabled: bool,
    db: State<'_, Db>,
    app: AppHandle,
) -> Result<(), String> {
    // Verify the project exists. Returning a clear error here is better
    // than the FK-violation cascade from set_setting → INSERT, which
    // surfaces an opaque "FOREIGN KEY constraint failed" message.
    if db.get_project(&project_id)?.is_none() {
        return Err(format!(
            "project {} not found; cannot toggle module enable flag",
            project_id
        ));
    }

    // Empty module_id is almost always a bug in the caller (e.g. a stale
    // store ref in Svelte). Reject up front rather than writing an
    // orphan row that the cleanup helpers would never find again.
    if module_id.trim().is_empty() {
        return Err("module_id must not be empty".to_string());
    }

    // v0.2.100 W5R-02: no "turn on" write while the module's effect is locked.
    vct_launcher_core::rl_scoring_lock::refuse_enable_while_locked(&module_id, enabled)?;
    db.module_set_enabled_for_project(&project_id, &module_id, enabled)?;

    db.audit(
        "module_enabled_for_project_changed",
        Some(&project_id),
        Some(&module_id),
        &serde_json::json!({
            "enabled": enabled,
        }),
    )?;

    // Fire-and-forget renderer notification. Soft-fail: a missing window
    // handle (rare; happens during shutdown) must not roll back the DB
    // write. Mirrors the pattern in `set_project_module_enabled` below.
    let payload = ModuleEnabledChangedEvent {
        project_id: project_id.clone(),
        module_id: module_id.clone(),
        enabled,
    };
    if let Err(e) = app.emit(MODULE_ENABLED_EVENT, payload) {
        tracing::warn!(
            "[module_enabled] emit({}) failed for ({}, {}): {}",
            MODULE_ENABLED_EVENT,
            project_id,
            module_id,
            e
        );
    }

    Ok(())
}

/// Read the per-project enable flag for a module. Convenience wrapper so
/// the renderer can hydrate its toggle UI without a separate generic
/// settings call. Default `true` when no row exists (matches the DB-layer
/// reader contract).
#[command]
pub async fn module_is_enabled_for_project(
    project_id: String,
    module_id: String,
    db: State<'_, Db>,
) -> Result<bool, String> {
    db.module_is_enabled_for_project(&project_id, &module_id)
}

// ─── v0.2.52 V52-AD — GLOBAL (host-wide) toggle commands ───────────────
//
// Sibling commands to `module_set_enabled_for_project` /
// `module_is_enabled_for_project`, but acting on the NULL-project row
// added by migration 034. Reuses the same audit event + renderer
// notification machinery, with `project_id` set to the sentinel string
// "__global__" in the event payload so consumers can distinguish a
// per-project flip from a global flip.
//
// The Svelte renderer's Settings → Modules tab binds its "Default ON / OFF"
// switch to `module_set_global_enabled`; the per-project Modules panel
// keeps using `module_set_enabled_for_project` exactly as before. Both
// surfaces fire the same `module:enabled-for-project-changed` event so a
// single global flip redraws every project's RL panel without polling.

/// Sentinel value used in the event payload's `project_id` field when
/// the change applies host-wide (no per-project row written). Distinct
/// enough from any UUID-shaped real project_id that a Svelte switch on
/// `event.project_id === '__global__'` reliably picks the global case.
pub const GLOBAL_PROJECT_SENTINEL: &str = "__global__";

/// Set the GLOBAL (host-wide) enable flag for a module. The row is
/// stored in `module_settings` with `project_id IS NULL` (migration
/// 034). Per-project overrides take precedence at read time — see
/// `Db::module_effective_enabled`.
///
/// Auth/permission model: same as the per-project setter — local-only
/// Tauri command surface, audit log captures every flip.
#[command]
pub async fn module_set_global_enabled(
    module_id: String,
    enabled: bool,
    db: State<'_, Db>,
    app: AppHandle,
) -> Result<(), String> {
    // Empty module_id is almost always a bug in the caller. Reject up
    // front rather than writing an orphan row.
    if module_id.trim().is_empty() {
        return Err("module_id must not be empty".to_string());
    }

    // v0.2.100 W5R-02: no "turn on" write while the module's effect is locked.
    vct_launcher_core::rl_scoring_lock::refuse_enable_while_locked(&module_id, enabled)?;
    db.module_set_global_enabled(&module_id, enabled)?;

    db.audit(
        "module_global_enabled_changed",
        None, // No project_id for a global flip.
        Some(&module_id),
        &serde_json::json!({
            "enabled": enabled,
            "scope": "global",
        }),
    )?;

    // Reuse the per-project event channel — the renderer already
    // subscribes for redraw. project_id = "__global__" lets consumers
    // distinguish a global flip from a per-project one.
    let payload = ModuleEnabledChangedEvent {
        project_id: GLOBAL_PROJECT_SENTINEL.to_string(),
        module_id: module_id.clone(),
        enabled,
    };
    if let Err(e) = app.emit(MODULE_ENABLED_EVENT, payload) {
        tracing::warn!(
            "[module_enabled] emit({}) failed for global flip ({}): {}",
            MODULE_ENABLED_EVENT,
            module_id,
            e
        );
    }

    Ok(())
}

/// Read the GLOBAL (host-wide) enable flag for a module. Returns
/// `Some(bool)` when the row exists, `None` when no global row has been
/// written yet. The renderer's Settings → Modules tab uses `None` to
/// render an "(default — system fallback)" indicator vs an explicit
/// "(default ON / OFF by user choice)".
#[command]
pub async fn module_is_global_enabled(
    module_id: String,
    db: State<'_, Db>,
) -> Result<Option<bool>, String> {
    db.module_global_enabled(&module_id)
}

/// v0.2.100 W5R-02: the RL scoring lock the GUI must render — `Some(reason)`
/// while RL scoring is locked off (`vco_lib/rl_scoring_lock.toml`, read by
/// `vct_launcher_core::rl_scoring_lock`), `None` when unlocked. The GUI has no
/// copy of this value; every RL scoring control reads it from here (or from
/// `ModuleEnableState.lock_reason`, the same source).
#[command]
pub fn rl_scoring_lock() -> Option<String> {
    vct_launcher_core::rl_scoring_lock::rl_scoring_lock().map(str::to_string)
}

/// v0.2.106 (owner 2026-11-12): what RL scoring resolves to when nothing is
/// chosen — the active embedding profile and whether a trained model is
/// bundled for it (ON only then). One decision, `vco_lib/rl_scoring_default.py`
/// (`Db::rl_scoring_default`); the GUI renders its default text from this.
#[command]
pub async fn rl_scoring_default(
    db: State<'_, Db>,
) -> Result<vct_launcher_core::rl_scoring_default::RlScoringDefault, String> {
    // The profile read is a quick DB read; the decision may spawn Python
    // once per profile (then cached), so it runs off the async runtime.
    let profile = vct_launcher_core::active_embedding::resolve_active_embedding(&db);
    tokio::task::spawn_blocking(move || {
        vct_launcher_core::rl_scoring_default::rl_scoring_default_for(&profile)
    })
    .await
    .map_err(|e| format!("rl_scoring_default: {e}"))
}

/// Read the effective enable flag for a (project, module) pair using
/// the v0.2.52 V52-AD cascade (per-project → global → fail-open true).
/// This is the value the hub resolver emits as
/// `rl_reranker_enabled_for_project`.
///
/// GUI code should call [`module_enable_state`] instead: this returns a
/// bare bool, which cannot say WHICH tier answered, and a control rendered
/// from it is the lying-toggle shape (F-3/F-4/F-22). Kept because it is a
/// shipped IPC surface and the cheapest read for a caller that only needs
/// the answer.
#[command]
pub async fn module_effective_enabled(
    project_id: String,
    module_id: String,
    db: State<'_, Db>,
) -> Result<bool, String> {
    db.module_effective_enabled_async(&project_id, &module_id)
        .await
}

// ─── v0.2.91 decision #23 — the tri-state per-project control ────────────
//
// F-3: the only per-project module control a user could click wrote
// `module_installs.enabled`, which the RL gate NEVER reads — unchecking
// "Enabled" on the RL tile flipped a checkbox, toasted success, and changed
// nothing about reranking. F-4: the host-wide panel could never return to
// "no override set" once clicked, at EITHER layer.
//
// Both are the same defect in two places: a control that cannot express, or
// cannot re-enter, a state the backend genuinely has. The fix is WP-L's
// shape, reused rather than reinvented — a setter that takes `Option<bool>`
// (None = CLEAR) and returns the RE-RESOLVED state so the GUI renders from
// truth instead of from what it optimistically asked for.
//
// Routing (unchanged design, now actually honoured by the GUI): for
// PROJECT-scope modules `module_installs.enabled` remains the gate; for
// GLOBAL-scope modules it is this key. See the DB-layer docstring at
// `vct_launcher_core::db::settings::MODULE_ENABLED_FOR_PROJECT_KEY`.
//
// SCOPE OF THE GATE (plan §F #25): reranking. Never telemetry collection —
// the hub's rl-events ingest consults none of this.

/// Read the resolved enable state of one module for one project, WITH
/// provenance (`explicit` / `global_default` / `effective` / `source`).
///
/// One round trip for the whole control. `effective` is the same value
/// [`module_effective_enabled`] returns, by construction — pinned by
/// `resolve_module_enable_matches_effective` in the DB layer.
#[command]
pub async fn module_enable_state(
    project_id: String,
    module_id: String,
    db: State<'_, Db>,
) -> Result<ModuleEnableState, String> {
    if project_id.trim().is_empty() {
        return Err("module_enable_state: project_id required".to_string());
    }
    if module_id.trim().is_empty() {
        return Err("module_enable_state: module_id required".to_string());
    }
    db.resolve_module_enable_async(&project_id, &module_id)
        .await
}

/// Free-function core of [`module_set_enabled_for_project_v2`] — argument
/// guards, the write-or-clear, the audit row, and the re-resolve. No Tauri
/// runtime needed, so every branch is unit-testable.
///
/// The unknown-project guard runs BEFORE the write: returning a clear error
/// here beats the opaque `FOREIGN KEY constraint failed` the `set_setting`
/// INSERT would otherwise surface.
pub fn set_module_enabled_for_project_v2_with_db(
    db: &Db,
    project_id: &str,
    module_id: &str,
    value: Option<bool>,
) -> Result<ModuleEnableState, String> {
    set_module_enabled_for_project_v2_with_lock(
        db,
        project_id,
        module_id,
        value,
        vct_launcher_core::rl_scoring_lock::module_effect_lock(module_id),
    )
}

/// [`set_module_enabled_for_project_v2_with_db`] with an explicit effect
/// lock (the shipped one for the real command), so both the locked and the
/// unlocked behaviour stay testable whatever the shipped table says.
pub fn set_module_enabled_for_project_v2_with_lock(
    db: &Db,
    project_id: &str,
    module_id: &str,
    value: Option<bool>,
    effect_lock: Option<&str>,
) -> Result<ModuleEnableState, String> {
    if db.get_project(project_id)?.is_none() {
        return Err(format!(
            "project {} not found; cannot set module enable flag",
            project_id
        ));
    }
    if module_id.trim().is_empty() {
        return Err("module_id must not be empty".to_string());
    }

    // v0.2.100 W5R-02: refuse an explicit ON while locked. OFF and CLEAR stay
    // allowed: neither can turn scoring on, and the rows are the user's.
    vct_launcher_core::rl_scoring_lock::refuse_enable_with_lock(effect_lock, value == Some(true))?;
    db.module_write_enabled_for_project(project_id, module_id, value)?;

    db.audit(
        "module_enabled_for_project_changed",
        Some(project_id),
        Some(module_id),
        &serde_json::json!({
            // `null` means the override was CLEARED — distinguishable from
            // an explicit false in the forensic trace, which is the whole
            // point of the third state.
            "enabled": value,
            "cleared": value.is_none(),
        }),
    )?;

    db.resolve_module_enable(project_id, module_id)
}

/// Set — or CLEAR — the per-project enable flag for a (global-scope) module.
///
/// `value = None` DELETES the per-project row, returning the project to
/// following the host-wide default. That is a first-class value, not an edge
/// case: without it the control is a one-way door (F-4's shape at the
/// per-project layer).
///
/// Returns the re-resolved state. Auth/permission model + audit + renderer
/// notification are identical to [`module_set_enabled_for_project`]; the
/// event payload carries the EFFECTIVE value so a listener that only wants
/// "is it on now?" needs no follow-up read.
///
/// Guards + write + audit live in the free-function core
/// [`set_module_enabled_for_project_v2_with_db`] so they are unit-testable
/// without a Tauri runtime (the same split WP-L used for
/// `set_dual_flag_global_default_with_db`). Only the emit is left here.
#[command]
pub async fn module_set_enabled_for_project_v2(
    project_id: String,
    module_id: String,
    value: Option<bool>,
    db: State<'_, Db>,
    app: AppHandle,
) -> Result<ModuleEnableState, String> {
    // The sync core re-resolves the state, which for the RL reranker reads
    // the bundled-weights default: resolve it here first, off the async
    // workers (review W5 M1), so the core finds it cached.
    if module_id == vct_launcher_core::db::settings::RL_RERANKER_MODULE_ID {
        let _ = db.rl_scoring_default_async().await;
    }
    let state = set_module_enabled_for_project_v2_with_db(&db, &project_id, &module_id, value)?;

    let payload = ModuleEnabledChangedEvent {
        project_id: project_id.clone(),
        module_id: module_id.clone(),
        enabled: state.effective,
    };
    if let Err(e) = app.emit(MODULE_ENABLED_EVENT, payload) {
        tracing::warn!(
            "[module_enabled] emit({}) failed for ({}, {}): {}",
            MODULE_ENABLED_EVENT,
            project_id,
            module_id,
            e
        );
    }

    Ok(state)
}

/// Clear the GLOBAL (host-wide) enable row for a module — the way back to
/// "no host-wide override set" (F-4).
///
/// Per-project overrides are untouched (only the `project_id IS NULL` row is
/// removed); the uninstall-time `module_clear_enabled_for_project_all` is
/// the one that wipes everything. Idempotent.
///
/// Returns the host-wide value AFTER the clear — always `None`. The GUI
/// re-renders from it rather than assuming.
///
/// Core split out for the same reason as the per-project setter: testable
/// without a Tauri runtime.
pub fn clear_global_enabled_with_db(db: &Db, module_id: &str) -> Result<Option<bool>, String> {
    if module_id.trim().is_empty() {
        return Err("module_id must not be empty".to_string());
    }

    let removed = db.module_clear_global_enabled(module_id)?;

    db.audit(
        "module_global_enabled_changed",
        None,
        Some(module_id),
        &serde_json::json!({
            "enabled": serde_json::Value::Null,
            "cleared": true,
            "rows_removed": removed,
            "scope": "global",
        }),
    )?;

    Ok(db.module_global_enabled(module_id)?)
}

#[command]
pub async fn module_clear_global_enabled(
    module_id: String,
    db: State<'_, Db>,
    app: AppHandle,
) -> Result<Option<bool>, String> {
    clear_global_enabled_with_db(&db, &module_id)?;

    // Same channel as the two setters — every project inheriting the
    // host-wide row now resolves differently, so every mounted panel needs
    // the redraw. `enabled` carries the post-clear system default.
    let payload = ModuleEnabledChangedEvent {
        project_id: GLOBAL_PROJECT_SENTINEL.to_string(),
        module_id: module_id.clone(),
        enabled: true,
    };
    if let Err(e) = app.emit(MODULE_ENABLED_EVENT, payload) {
        tracing::warn!(
            "[module_enabled] emit({}) failed for global clear ({}): {}",
            MODULE_ENABLED_EVENT,
            module_id,
            e
        );
    }

    Ok(None)
}

// ─── v0.2.52 V52-AD — RL training-data accumulator query ───────────────
//
// The "auto-enable trigger" use case (user-stated 2026-06-09): once
// 500+ retrieval events have accumulated in `rl_events`, prompt the
// user to enable the RL reranker. This command reports the current
// count so the Settings → Modules tab can render a progress indicator
// and an "Enable now" button when the threshold is met.

/// Count rows in `rl_events`. Used by Preferences → Module defaults for the
/// training-data progress line. Every event type counts, not `retrieval`
/// alone.
///
/// The table can be tens of GB: the count reads indexes on its own read-only
/// connection (`Db::count_rl_events`), so it never holds the launcher's one
/// shared connection. The panel asks once per load.
///
/// Returns a single integer. Soft-fail at the renderer layer: a
/// transient DB error renders as "—" rather than blocking the tab.
#[command]
pub async fn rl_events_count(db: State<'_, Db>) -> Result<i64, String> {
    db.count_rl_events(None, None, None, None)
}

// ─── The "turn RL scoring on?" offer ───────────────────────────────────
//
// Asked by the GUI once it is mounted (`+layout.svelte` →
// `$lib/rl-auto-enable`), never pushed: a one-shot event at boot raced the
// page, so the question showed on some starts and not on others.
//
// Threshold for the offer — mirrors the hardcoded value in install.py. Kept
// here as a constant rather than reading from a config file so the rule is
// auditable in one place.
pub const RL_AUTO_ENABLE_EVENT_THRESHOLD: i64 = 500;

/// `app_state` key: the user answered the offer (opened the settings or
/// dismissed it), so it is not made again.
pub const RL_AUTO_ENABLE_DISMISSED_KEY: &str = "rl.auto_enable_offer_dismissed";

#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct RlAutoEnableOffer {
    pub event_count: i64,
    pub threshold: i64,
}

/// The offer to make now, or `None`. Cheapest question first; the count, the
/// only slow one, is asked last and only when everything else says yes.
///
/// It is for a host where RL scoring is OFF for projects that have not
/// chosen: a host-wide `false`, or no host-wide row while the default is off
/// (`rl_default_on`: it follows the bundled weights, and is asked for only in
/// that case). Never while scoring is locked (`lock`): the setters would
/// refuse the very action the offer invites to.
pub fn rl_auto_enable_offer(
    db: &Db,
    lock: Option<&str>,
    rl_default_on: impl FnOnce() -> bool,
) -> Result<Option<RlAutoEnableOffer>, String> {
    use vct_launcher_core::db::settings::RL_RERANKER_MODULE_ID;
    if lock.is_some()
        || db
            .app_state_get_bool(RL_AUTO_ENABLE_DISMISSED_KEY)?
            .unwrap_or(false)
    {
        return Ok(None);
    }
    let already_on = match db.module_global_enabled(RL_RERANKER_MODULE_ID)? {
        Some(on) => on,
        None => rl_default_on(),
    };
    if already_on {
        return Ok(None);
    }
    let event_count = db.count_rl_events(None, None, None, None)?;
    Ok(
        (event_count >= RL_AUTO_ENABLE_EVENT_THRESHOLD).then_some(RlAutoEnableOffer {
            event_count,
            threshold: RL_AUTO_ENABLE_EVENT_THRESHOLD,
        }),
    )
}

/// [`rl_auto_enable_offer`] for the GUI. On the blocking pool: the decision
/// may ask for the bundled-weights default, a Python spawn on a cold cache.
#[command]
pub async fn rl_auto_enable_available(app: AppHandle) -> Result<Option<RlAutoEnableOffer>, String> {
    crate::commands::blocking::run_with_db_on_blocking_pool(app, "rl_auto_enable_available", |db| {
        rl_auto_enable_offer(
            db,
            vct_launcher_core::rl_scoring_lock::rl_scoring_lock(),
            || db.rl_scoring_default().default_on,
        )
    })
    .await?
}

/// Remember that the user answered the offer.
#[command]
pub async fn rl_auto_enable_dismiss(db: State<'_, Db>) -> Result<(), String> {
    db.app_state_set_bool(RL_AUTO_ENABLE_DISMISSED_KEY, true)
}

// ─── Seeding helpers (called from project_create / install / uninstall) ──

/// Resolve the manifest for an installed (project_id, module_id) pair and
/// return its scope. Returns `Ok(None)` when the manifest can't be loaded
/// — callers should treat that as "skip this module" rather than as an
/// error, so a single broken manifest doesn't poison the iteration.
///
/// Manifest resolution mirrors the cold-start chain in
/// `install_path_manifest_lookup` but is best-effort here: an extracted
/// on-disk manifest is preferred; absent it, we return `None`.
fn resolve_manifest_scope_global_best_effort(module_id: &str) -> Option<bool> {
    // Prefer the post-install extracted manifest at
    // `~/.vct/modules/<id>/vct-module.json`. This is the canonical path
    // populated by `module_manifest_extract` for container_pull modules
    // and by the install bundle for git/local installs.
    let extracted = crate::paths::vct_root_dir()
        .join("modules")
        .join(module_id)
        .join("vct-module.json");
    if !extracted.exists() {
        return None;
    }
    let raw = match std::fs::read_to_string(&extracted) {
        Ok(s) => s,
        Err(_) => return None,
    };
    let manifest: ModuleManifest = match serde_json::from_str(&raw) {
        Ok(m) => m,
        Err(_) => return None,
    };
    Some(manifest.install_scope_is_global())
}

/// On `create_project_v2`, enumerate every installed global-scope module
/// in the launcher DB and write `enabled=true` for the new project.
///
/// Soft-fail per module: a single bad manifest or DB write does not
/// abort the seeding loop. Caller (`create_project_v2`) collects no
/// errors from this function — warnings are eprintln'd for ops visibility.
///
/// Returns the number of (module, project) rows actually seeded. Callers
/// may include this in the audit payload for forensic trace.
pub fn seed_enabled_rows_for_new_project(db: &Db, project_id: &str) -> usize {
    // Walk every (project, module) install row and collect the distinct
    // module_ids that are currently installed somewhere on the host. We
    // can't use a SQL `DISTINCT module_id` shortcut without a new DB
    // helper, so we de-dupe in-memory — the install count is small
    // (typically <20), so this is fine.
    let all_projects = match db.list_projects() {
        Ok(p) => p,
        Err(e) => {
            tracing::error!(
                "[module_enabled] seed_enabled_rows_for_new_project({}): \
                 list_projects failed: {}",
                project_id,
                e
            );
            return 0;
        }
    };

    let mut seen_module_ids: std::collections::HashSet<String> = std::collections::HashSet::new();
    let mut seeded = 0usize;

    for other_project in &all_projects {
        // Skip the project we're seeding for — it's brand new and has
        // no install rows yet.
        if other_project.id == project_id {
            continue;
        }
        let installs = match db.list_module_installs_for_project(&other_project.id) {
            Ok(rows) => rows,
            Err(e) => {
                tracing::error!(
                    "[module_enabled] seed_enabled_rows_for_new_project({}): \
                     list_module_installs_for_project({}) failed: {}",
                    project_id,
                    other_project.id,
                    e
                );
                continue;
            }
        };
        for row in installs {
            if !seen_module_ids.insert(row.module_id.clone()) {
                continue;
            }
            // Only seed for *global*-scope modules. Per-project modules
            // already have their own enable column on `module_installs`
            // and don't need the toggle.
            match resolve_manifest_scope_global_best_effort(&row.module_id) {
                Some(true) => {
                    if let Err(e) =
                        db.module_set_enabled_for_project(project_id, &row.module_id, true)
                    {
                        tracing::error!(
                            "[module_enabled] seed_enabled_rows_for_new_project({}, {}): \
                             write failed: {}",
                            project_id,
                            row.module_id,
                            e
                        );
                    } else {
                        seeded += 1;
                    }
                }
                Some(false) | None => {
                    // Per-project scope (or manifest absent): no row needed.
                }
            }
        }
    }

    seeded
}

/// On install completion of a global-scope module, enumerate every
/// existing project and seed `enabled=true` rows so the module is on by
/// default across the host. Soft-fail per project.
///
/// The caller (`install_module_for_project`) should call this only after
/// `set_module_status(Installed)` has landed for the (project, module)
/// pair, since this function inspects `manifest` directly rather than
/// re-reading from disk.
///
/// Returns the number of projects seeded.
pub fn seed_enabled_rows_for_new_global_module(
    db: &Db,
    manifest: &ModuleManifest,
    module_id: &str,
) -> usize {
    if !manifest.install_scope_is_global() {
        // Sanity: callers gate on this, but defend in depth.
        return 0;
    }

    let projects = match db.list_projects() {
        Ok(p) => p,
        Err(e) => {
            tracing::error!(
                "[module_enabled] seed_enabled_rows_for_new_global_module({}): \
                 list_projects failed: {}",
                module_id,
                e
            );
            return 0;
        }
    };

    let mut seeded = 0usize;
    for project in &projects {
        if let Err(e) = db.module_set_enabled_for_project(&project.id, module_id, true) {
            tracing::error!(
                "[module_enabled] seed_enabled_rows_for_new_global_module({}, {}): \
                 write failed: {}",
                project.id,
                module_id,
                e
            );
        } else {
            seeded += 1;
        }
    }
    seeded
}

/// On uninstall of a global-scope module, drop every per-project enable
/// row so a future reinstall starts clean (no stale "false" lingering
/// after the user re-activates a license). Idempotent: returns Ok even
/// when no rows existed.
///
/// Caller (`uninstall_module_v2`) calls this regardless of the module's
/// current scope — a project-scope module just has no rows to clear, so
/// the helper short-circuits to a 0-row delete. Cheap.
pub fn clear_enabled_rows_for_uninstalled_module(db: &Db, module_id: &str) -> usize {
    match db.module_clear_enabled_for_project_all(module_id) {
        Ok(n) => n,
        Err(e) => {
            tracing::error!(
                "[module_enabled] clear_enabled_rows_for_uninstalled_module({}): \
                 delete failed: {}",
                module_id,
                e
            );
            0
        }
    }
}

// ─── project_modules machinery (moved from diagrams_cmd.rs, v0.2.102) ─────
//
// These commands read/write the `project_modules` table (migration 022) —
// the per-project active flag behind `{{#if_module_active <name>}}`
// rendering and module-gated bundle delivery. They lived in
// `diagrams_cmd.rs` because `diagrams` was the first module to use them;
// when the diagrams integrations were dropped (owner ruling 2026-10-07)
// every diagram command in that file was deleted and this GENERIC
// machinery moved here, beside the other module-toggle commands.
// `model_gateway.ts` invokes set/clear for the model-gateway module; the
// Python renderer reads `project_modules` from launcher.db directly
// (`vco_lib.module_gated_delivery.active_modules_verdict`), never through
// these commands.

#[command]
pub async fn set_project_module_enabled(
    project_id: String,
    module_name: String,
    enabled: bool,
    db: State<'_, Db>,
    app: AppHandle,
) -> Result<(), String> {
    db.set_project_module_enabled(&project_id, &module_name, enabled)?;
    db.audit(
        "project_module_set_enabled",
        Some(&project_id),
        None,
        &serde_json::json!({
            "module": module_name,
            "enabled": enabled,
        }),
    )?;

    // Phase 1.5.7 — when a module's enabled flag changes, the
    // `{{#if_module_active <name>}}` block in CLAUDE.md needs to be
    // re-evaluated. Spawn a background subprocess so the toggle
    // remains snappy from the user's perspective; never block the
    // command result on the re-render. Soft-fail throughout: if the
    // subprocess can't be spawned (missing venv, missing project on
    // disk, CLI error) we log a warning and return success — the
    // user already saw the DB toggle land; the re-render is a
    // side-effect.
    spawn_re_render_claude_md(&db, &project_id);

    // v0.2.100 (AD-7, L5-F03): a module row can change what the bundle
    // DELIVERS (today: the model-gateway agent definitions), so the toggle
    // runs the ordinary bundle update instead of leaving the delivery — and
    // the re-rendered CLAUDE.md's claim about it — to whenever the user next
    // updates. The decision of WHAT to deliver stays in Python
    // (`vco_lib.module_gated_delivery`); this only triggers the engine.
    schedule_bundle_update_for_project(&db, &project_id, |id, f| spawn_bundle_update(app, id, f));

    Ok(())
}

/// Clear a project's EXPLICIT module choice — the way back to "follows the
/// machine" (v0.2.101, G1 follow-up).
///
/// The inverse of [`set_project_module_enabled`], same shape: the row is
/// deleted (nothing is remembered of the previous choice), then the same
/// two side effects a flip triggers run, because a cleared row changes
/// what the bundle DELIVERS exactly like a flip — with no row, the module
/// falls back to its default resolution (for `model_gateway`, the machine
/// gateway signal). `Ok(false)` when no row existed: the state is already
/// the default one, so neither the re-render nor the bundle update has
/// anything to do, and a double-click must not look like a failure.
#[command]
pub async fn clear_project_module(
    project_id: String,
    module_name: String,
    db: State<'_, Db>,
    app: AppHandle,
) -> Result<bool, String> {
    let cleared = db.clear_project_module(&project_id, &module_name)?;
    if !cleared {
        return Ok(false);
    }
    db.audit(
        "project_module_cleared",
        Some(&project_id),
        None,
        &serde_json::json!({
            "module": module_name,
            "cleared": true,
        }),
    )?;
    // Same reasoning as `set_project_module_enabled`: the CLAUDE.md
    // conditional block and the bundle delivery both read the row (or its
    // absence), so both must re-run. Soft-fail throughout.
    spawn_re_render_claude_md(&db, &project_id);
    schedule_bundle_update_for_project(&db, &project_id, |id, f| spawn_bundle_update(app, id, f));
    Ok(true)
}

/// Resolve `project_id`'s folder and hand it to `run`. Split from the spawn
/// so the "a toggle triggers delivery" wiring is testable without a Tauri
/// runtime. Soft-fail: an unknown project or a missing folder is logged and
/// nothing runs (the DB row already landed; the next update delivers).
fn schedule_bundle_update_for_project(
    db: &Db,
    project_id: &str,
    run: impl FnOnce(String, PathBuf),
) {
    match db.get_project(project_id) {
        Ok(Some(p)) => {
            let folder = PathBuf::from(&p.folder_path);
            if folder.is_dir() {
                run(project_id.to_string(), folder);
            } else {
                tracing::warn!(
                    "[vct] module toggle: project folder {} does not exist; the next \
                     bundle update delivers",
                    folder.display()
                );
            }
        }
        Ok(None) => tracing::warn!(
            "[vct] module toggle: project {} not found; no bundle update",
            project_id
        ),
        Err(e) => tracing::warn!(
            "[vct] module toggle: db lookup for {} failed: {}; no bundle update",
            project_id,
            e
        ),
    }
}

/// Background `install-bundle --update` for one project. Never two engines on
/// one manifest: the engine itself takes the per-folder turn
/// (`single_flight::bundle_engine_turn`, v0.2.100 W3R-06), which "Update all"
/// and the per-project update share — a toggle during either WAITS and then
/// delivers, instead of racing it (or being refused and losing the delivery).
fn spawn_bundle_update(app: AppHandle, project_id: String, folder: PathBuf) {
    tauri::async_runtime::spawn(async move {
        // The launcher's managed DB (no second connection) and the app handle,
        // so a stale failed-setup banner on screen is cleared too.
        let db = app.state::<Db>();
        let (warnings, _summary) =
            crate::commands::projects_v2::run_install_bundle_update_with_root(
                &folder,
                None,
                Some((&*db, project_id.as_str(), Some(&app))),
            )
            .await;
        for w in &warnings {
            tracing::warn!("[vct] module toggle bundle update ({}): {}", project_id, w);
        }
        tracing::info!(
            "[vct] module toggle: bundle update finished for project {} ({} warning(s))",
            project_id,
            warnings.len()
        );
    });
}

/// Background re-render of `<project_folder>/CLAUDE.md` after a module
/// toggle. Resolves the project folder via `Db::get_project`, locates a
/// usable Python interpreter, and spawns `python -m vco_lib.project_init
/// re-render-claude-md --folder <path> --project-name <name>
/// --project-id <id> --json` detached from the Tauri command. The
/// command returns immediately — the re-render runs in the background.
///
/// Soft-fail philosophy: every error in this path is logged and
/// swallowed. The DB row write already happened in the caller; the
/// template re-render is a follow-on side effect, not a contract.
/// Failures here surface only in the launcher's log and (eventually)
/// the next time `re-render-claude-md` is invoked by some other path.
fn spawn_re_render_claude_md(db: &Db, project_id: &str) {
    let project = match db.get_project(project_id) {
        Ok(Some(p)) => p,
        Ok(None) => {
            tracing::warn!(
                "[vct] re-render-claude-md: project {} not found; \
                 skipping background re-render",
                project_id
            );
            return;
        }
        Err(e) => {
            tracing::warn!(
                "[vct] re-render-claude-md: db lookup for {} failed: {}; \
                 skipping background re-render",
                project_id,
                e
            );
            return;
        }
    };

    let folder = PathBuf::from(&project.folder_path);
    if !folder.is_dir() {
        tracing::warn!(
            "[vct] re-render-claude-md: project folder {} does not exist; \
             skipping background re-render",
            folder.display()
        );
        return;
    }

    // The child imports `vco_lib`, so it runs under VCO's own interpreter. A
    // project's `.venv` is the user's: it has no `vco_lib`, and with the
    // child's output discarded the re-render failed without a trace there.
    let python = match vct_launcher_core::python_resolve::resolve_python_for_vco_lib() {
        Some(p) => p,
        None => {
            tracing::warn!(
                "[vct] re-render-claude-md: no usable Python for project \
                 {} (folder={}); skipping background re-render",
                project_id,
                folder.display()
            );
            return;
        }
    };

    // Spawn detached — we don't await stdout/stderr from this child.
    // The CLI itself writes its own logs and falls back gracefully.
    let project_id_str = project_id.to_string();
    let project_name = project.name.clone();
    let folder_str = folder.to_string_lossy().into_owned();
    let spawn_result = std::process::Command::new(&python)
        .silent()
        .arg("-m")
        .arg("vco_lib.project_init")
        .arg("re-render-claude-md")
        .arg("--folder")
        .arg(&folder_str)
        .arg("--project-name")
        .arg(&project_name)
        .arg("--project-id")
        .arg(&project_id_str)
        .arg("--json")
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .stdin(std::process::Stdio::null())
        .spawn();

    match spawn_result {
        Ok(child) => {
            tracing::info!(
                "[vct] re-render-claude-md: spawned pid={} for project {} ({})",
                child.id(),
                project_name,
                project_id_str
            );
        }
        Err(e) => {
            tracing::warn!(
                "[vct] re-render-claude-md: spawn failed for project {} ({}): {}",
                project_name,
                project_id_str,
                e
            );
        }
    }
}

// ─── Module-active lookup ───────────────────────────────────────────────
// v0.2.102 (owner decision 2026-10-08): the `is_project_module_active`
// Tauri command and the default-active backfill it carried
// (`ORCHESTRATOR_BUNDLED_DEFAULT_ACTIVE_MODULES` + `has_module_row`) were
// REMOVED — after the Diagrams tab went, the command had zero callers
// (the invoke census recorded it as an open finding). The `project_modules`
// read surface that remains is `Db::is_module_active` (used by the tests
// below and the generic module machinery) and the module_enabled /
// module_effective_enabled commands; nothing seeds a default-active row
// any more.

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;
    use vct_launcher_core::db::models::ProjectHost;

    fn mkdb() -> Db {
        Db::open_in_memory().expect("in-memory db")
    }

    fn mkproject(db: &Db, id: &str, slug: &str) {
        db.insert_project(
            id,
            &format!("Project {}", slug),
            &format!("/tmp/{}", slug),
            ProjectHost::Base,
            slug,
        )
        .expect("insert project");
    }

    /// seed_enabled_rows_for_new_project returns 0 when no other
    /// projects exist — there's nothing to discover global-scope modules
    /// from yet. Important boundary case for the very first project the
    /// user creates.
    #[test]
    fn seed_enabled_rows_for_new_project_empty_host_is_zero() {
        let db = mkdb();
        mkproject(&db, "p1", "p1");
        let n = seed_enabled_rows_for_new_project(&db, "p1");
        assert_eq!(n, 0);
    }

    /// seed_enabled_rows_for_new_project skips the project being seeded
    /// itself (which has no install rows by construction), and only
    /// considers OTHER projects' installs to discover candidate global-
    /// scope modules.
    #[test]
    fn seed_enabled_rows_for_new_project_skips_self() {
        let db = mkdb();
        mkproject(&db, "p1", "p1");
        mkproject(&db, "p2", "p2");
        // p1 has a per-project install. No manifest on disk, so it
        // resolves to None → not global → 0 seeds. This proves the
        // skip-self path doesn't crash on a fresh project_id with no
        // installs.
        let _ = db.insert_module_install("i-1", "p1", "vct-coordination", "0.1.0", "/tmp/x");
        let n = seed_enabled_rows_for_new_project(&db, "p2");
        assert_eq!(
            n, 0,
            "no manifest on disk → resolver returns None → no seeds"
        );
    }

    /// clear_enabled_rows_for_uninstalled_module is idempotent and
    /// returns 0 when no rows existed for the module_id.
    #[test]
    fn clear_enabled_rows_for_uninstalled_module_idempotent() {
        let db = mkdb();
        let n = clear_enabled_rows_for_uninstalled_module(&db, "vct-rl-reranker");
        assert_eq!(n, 0);
    }

    // ─── The "turn RL scoring on?" offer ─────────────────────────────

    /// A DB with `n` events and the given host-wide choice.
    fn db_with_events(n: usize, global: Option<bool>) -> Db {
        let db = mkdb();
        for i in 0..n {
            db.insert_rl_event(
                "retrieval",
                3,
                i as i64,
                None,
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
        if let Some(on) = global {
            db.module_set_global_enabled("vct-rl-reranker", on).unwrap();
        }
        db
    }

    fn offered(db: &Db, lock: Option<&str>, default_on: bool) -> bool {
        rl_auto_enable_offer(db, lock, || default_on)
            .unwrap()
            .is_some()
    }

    #[test]
    fn rl_offer_is_made_only_with_enough_data_and_scoring_off() {
        assert!(!offered(&db_with_events(499, Some(false)), None, false));
        let db = db_with_events(500, Some(false));
        assert_eq!(
            rl_auto_enable_offer(&db, None, || panic!("a host-wide row never asks")).unwrap(),
            Some(RlAutoEnableOffer {
                event_count: 500,
                threshold: 500
            })
        );
        // v0.2.100 W5R-02: never while scoring is locked.
        assert!(!offered(&db, Some("locked"), false));
        assert!(!offered(&db_with_events(500, Some(true)), None, false));
        // No host-wide row: the bundled-weights default decides.
        let db = db_with_events(500, None);
        assert!(offered(&db, None, false));
        assert!(!offered(&db, None, true));
        // v0.2.106: the shipped table is unlocked (owner 2026-11-12, opt-in).
        assert!(vct_launcher_core::rl_scoring_lock::rl_scoring_lock().is_none());
    }

    /// A-085: the question can be asked again until it is answered, and an
    /// answer lasts.
    #[test]
    fn a_dismissed_rl_offer_is_not_made_again() {
        let db = db_with_events(500, None);
        assert!(offered(&db, None, false));
        assert!(offered(&db, None, false), "asking does not use it up");
        db.app_state_set_bool(RL_AUTO_ENABLE_DISMISSED_KEY, true)
            .unwrap();
        assert!(!offered(&db, None, false));
    }

    /// v0.2.100 W5R-02: while locked, the per-project setter refuses an
    /// explicit ON and writes nothing; OFF and CLEAR are allowed.
    #[test]
    fn locked_setter_refuses_on_and_allows_off_and_clear() {
        let db = mkdb();
        mkproject(&db, "p1", "p1");
        let m = "vct-rl-reranker";
        let lock = Some("locked");
        let err = set_module_enabled_for_project_v2_with_lock(&db, "p1", m, Some(true), lock)
            .unwrap_err();
        assert!(err.contains("locked"), "{err}");
        assert_eq!(
            db.resolve_module_enable("p1", m).unwrap().explicit,
            None,
            "nothing written"
        );

        let st =
            set_module_enabled_for_project_v2_with_lock(&db, "p1", m, Some(false), lock).unwrap();
        assert_eq!(st.explicit, Some(false));
        let st = set_module_enabled_for_project_v2_with_lock(&db, "p1", m, None, lock).unwrap();
        assert_eq!(st.explicit, None);

        // Unlocked modules are unaffected.
        assert!(set_module_enabled_for_project_v2_with_db(
            &db,
            "p1",
            "vct-coordination",
            Some(true)
        )
        .is_ok());
    }

    /// v0.2.106 (owner 2026-11-12, opt-in): with the shipped lock lifted the
    /// per-project control turns the RL reranker ON for that project only,
    /// and the hub-served answer follows; turning it off is honoured.
    #[test]
    fn unlocked_setter_turns_rl_scoring_on_for_one_project_only() {
        let db = mkdb();
        mkproject(&db, "p1", "p1");
        mkproject(&db, "p2", "p2");
        let m = "vct-rl-reranker";
        assert!(
            !db.rl_scoring_enabled_for_project("p1").unwrap(),
            "off by default"
        );
        let st = set_module_enabled_for_project_v2_with_db(&db, "p1", m, Some(true)).unwrap();
        assert_eq!(st.explicit, Some(true));
        assert_eq!(st.lock_reason, None, "no lock is reported");
        assert!(db.rl_scoring_enabled_for_project("p1").unwrap());
        assert!(
            !db.rl_scoring_enabled_for_project("p2").unwrap(),
            "another project stays off"
        );
        set_module_enabled_for_project_v2_with_db(&db, "p1", m, Some(false)).unwrap();
        assert!(!db.rl_scoring_enabled_for_project("p1").unwrap());
    }

    /// clear_enabled_rows_for_uninstalled_module deletes only the
    /// target module's rows across all projects. End-to-end coverage of
    /// the cross-project delete loop.
    #[test]
    fn clear_enabled_rows_for_uninstalled_module_scopes_to_module_id() {
        let db = mkdb();
        mkproject(&db, "p1", "p1");
        mkproject(&db, "p2", "p2");
        db.module_set_enabled_for_project("p1", "vct-rl-reranker", true)
            .unwrap();
        db.module_set_enabled_for_project("p2", "vct-rl-reranker", false)
            .unwrap();
        db.module_set_enabled_for_project("p1", "vct-coordination", true)
            .unwrap();

        let n = clear_enabled_rows_for_uninstalled_module(&db, "vct-rl-reranker");
        assert_eq!(n, 2);

        // Coordination row untouched.
        assert!(db
            .module_is_enabled_for_project("p1", "vct-coordination")
            .unwrap());
        // RL rows now reading default (true) since they were deleted.
        assert!(db
            .module_is_enabled_for_project("p1", "vct-rl-reranker")
            .unwrap());
        assert!(db
            .module_is_enabled_for_project("p2", "vct-rl-reranker")
            .unwrap());
    }

    // ─── v0.2.91 decision #23 — command-layer contracts ──────────────
    //
    // The cascade itself is tested in vct-launcher-core. What is tested
    // HERE is what this layer owns: the argument guards, and the fact
    // that the audit trail can tell a CLEAR apart from an explicit off
    // (without that, the third state is invisible to forensics even
    // though it is visible in the GUI). The Tauri wrappers need an
    // AppHandle to emit on, so the emit stays uncovered at the unit level
    // and the decisions are driven against `&Db`.

    use vct_launcher_core::db::settings::ModuleEnableSource;

    /// The whole tri-state walk through the command core: inherit → on →
    /// back to inherit, then the host-wide clear. Every step asserts the
    /// state the command RETURNS (which is what the control re-renders
    /// from), not just the row.
    #[test]
    fn tri_state_round_trip_through_the_command_core() {
        let db = mkdb();
        mkproject(&db, "p1", "p1");
        db.module_set_global_enabled("vct-rl-reranker", false)
            .unwrap();

        // Explicit on for this project — beats the host-wide off. Written at
        // the DB layer: an ON row stored before the v0.2.100 RL scoring lock
        // (the command core refuses a NEW ON while locked — see
        // `locked_setter_refuses_on_and_allows_off_and_clear`).
        db.module_write_enabled_for_project("p1", "vct-rl-reranker", Some(true))
            .expect("write must succeed");
        let st = db.resolve_module_enable("p1", "vct-rl-reranker").unwrap();
        assert_eq!(st.explicit, Some(true));
        assert_eq!(st.source, ModuleEnableSource::Project);
        assert!(st.effective);

        // Back to inheriting — the state that had no way back before #23.
        let st = set_module_enabled_for_project_v2_with_db(&db, "p1", "vct-rl-reranker", None)
            .expect("clear must succeed");
        assert_eq!(st.explicit, None, "the row is gone, not set to a value");
        assert_eq!(st.source, ModuleEnableSource::GlobalDefault);
        assert!(!st.effective, "now following the host-wide off");

        // And the host-wide clear leaves the fail-open system default.
        assert_eq!(
            clear_global_enabled_with_db(&db, "vct-rl-reranker").expect("clear"),
            None,
        );
        let st = db.resolve_module_enable("p1", "vct-rl-reranker").unwrap();
        assert_eq!(st.source, ModuleEnableSource::SystemDefault);
        assert!(
            !st.effective,
            "the RL reranker resolves OFF when nothing is set anywhere (v0.2.100)"
        );
    }

    /// The audit trail can tell a CLEAR apart from an explicit off. Without
    /// this the third state is invisible to forensics even though it is
    /// visible in the GUI. Read back from the audit table the core writes.
    #[test]
    fn audit_row_distinguishes_clear_from_explicit_off() {
        let db = mkdb();
        mkproject(&db, "p1", "p1");

        set_module_enabled_for_project_v2_with_db(&db, "p1", "vct-rl-reranker", Some(false))
            .unwrap();
        set_module_enabled_for_project_v2_with_db(&db, "p1", "vct-rl-reranker", None).unwrap();

        let guard = db.lock();
        let mut stmt = guard
            .prepare(
                "SELECT detail FROM audit_log
                  WHERE operation = 'module_enabled_for_project_changed'
               ORDER BY id ASC",
            )
            .expect("prepare");
        let rows: Vec<String> = stmt
            .query_map([], |r| r.get::<_, String>(0))
            .expect("query")
            .map(|r| r.expect("row"))
            .collect();
        drop(stmt);
        drop(guard);

        assert_eq!(rows.len(), 2, "one audit row per write");
        let first: serde_json::Value = serde_json::from_str(&rows[0]).unwrap();
        let second: serde_json::Value = serde_json::from_str(&rows[1]).unwrap();
        assert_eq!(first["enabled"], serde_json::json!(false));
        assert_eq!(first["cleared"], serde_json::json!(false));
        assert_eq!(second["enabled"], serde_json::Value::Null);
        assert_eq!(second["cleared"], serde_json::json!(true));
    }

    /// Guards, both refusing branches. An unknown project is refused with a
    /// clear message BEFORE any write (rather than surfacing the opaque
    /// FK-violation cascade), and an empty module id never writes an orphan
    /// row the cleanup helpers could not find again.
    #[test]
    fn command_core_guards_refuse_and_write_nothing() {
        let db = mkdb();
        mkproject(&db, "p1", "p1");

        let err =
            set_module_enabled_for_project_v2_with_db(&db, "ghost", "vct-rl-reranker", Some(true))
                .expect_err("unknown project must be refused");
        assert!(err.contains("not found"), "unhelpful message: {err}");
        assert!(db
            .list_module_settings("ghost", "vct-rl-reranker")
            .unwrap()
            .is_empty());

        let err = set_module_enabled_for_project_v2_with_db(&db, "p1", "   ", Some(true))
            .expect_err("empty module_id must be refused");
        assert!(err.contains("module_id"), "unhelpful message: {err}");
        assert!(clear_global_enabled_with_db(&db, "").is_err());

        // Leave-alone half: the real project/module pair still writes. An
        // explicit OFF, because a NEW explicit ON is refused while the RL
        // scoring lock is set (v0.2.100 W5R-02 — see
        // `locked_setter_refuses_on_and_allows_off_and_clear`).
        assert_eq!(
            set_module_enabled_for_project_v2_with_db(&db, "p1", "vct-rl-reranker", Some(false))
                .expect("valid write must succeed")
                .explicit,
            Some(false),
        );
    }

    // ─── project_modules machinery tests (moved from diagrams_cmd.rs, v0.2.102)
    //
    // `make_db_with_project` mirrors the helper these tests had in
    // diagrams_cmd.rs: an in-memory Db plus a project row pointing at a
    // REAL folder (the bundle-update scheduler refuses folder-less rows).

    fn make_db_with_project(id: &str, name: &str, folder: &Path) -> Db {
        let db = mkdb();
        db.insert_project(id, name, &folder.to_string_lossy(), ProjectHost::Base, id)
            .expect("insert project");
        db
    }

    #[test]
    fn is_module_active_returns_false_for_absent_row() {
        // For an unregistered (project, module) pair the answer is `false`
        // — never an error.
        //
        // NOTE: this exercises the DB layer directly (Db::is_module_active),
        // NOT a Tauri command — the `is_project_module_active` command and
        // its default-active backfill were removed in v0.2.102 (owner
        // decision 2026-10-08: zero callers after the Diagrams tab went).
        let dir = tempfile::tempdir().unwrap();
        let db = make_db_with_project("p1", "Acme", dir.path());
        let r = db.is_module_active("p1", "model_gateway").unwrap();
        assert!(!r, "unknown module should be inactive (got {})", r);
    }

    /// v0.2.100 (AD-7, L5-F03): the toggle triggers the bundle update for
    /// the toggled project's folder (act) — and runs nothing for a project
    /// whose folder is gone or that is not registered (leave-alone).
    #[test]
    fn module_toggle_schedules_the_bundle_update_for_the_project_folder() {
        let dir = tempfile::tempdir().unwrap();
        let db = make_db_with_project("p1", "Acme", dir.path());
        let mut seen: Vec<(String, PathBuf)> = Vec::new();
        schedule_bundle_update_for_project(&db, "p1", |id, f| seen.push((id, f)));
        assert_eq!(seen, vec![("p1".to_string(), dir.path().to_path_buf())]);

        let mut none: Vec<(String, PathBuf)> = Vec::new();
        schedule_bundle_update_for_project(&db, "missing", |id, f| none.push((id, f)));
        let gone = make_db_with_project("p2", "Gone", &dir.path().join("absent"));
        schedule_bundle_update_for_project(&gone, "p2", |id, f| none.push((id, f)));
        assert!(
            none.is_empty(),
            "nothing may run without a real folder: {none:?}"
        );
    }

    #[test]
    fn is_module_active_round_trips_through_set_then_get() {
        // Toggle on → reflects as true; toggle off → reflects as false.
        // Mirrors the lifecycle exercised by `set_project_module_enabled`
        // from the frontend (model_gateway.ts) against the Db read.
        let dir = tempfile::tempdir().unwrap();
        let db = make_db_with_project("p1", "Acme", dir.path());
        db.set_project_module_enabled("p1", "model_gateway", true)
            .unwrap();
        assert!(db.is_module_active("p1", "model_gateway").unwrap());
        db.set_project_module_enabled("p1", "model_gateway", false)
            .unwrap();
        assert!(!db.is_module_active("p1", "model_gateway").unwrap());
    }
}
