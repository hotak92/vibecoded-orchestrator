//! SQLite-backed persistence for projects, modules, settings, and access grants.
//!
//! All state that outlives a single launcher session lives here (apart from
//! secrets, which go to the OS keychain — see `crate::secrets`).
//!
//! The DB lives at `<VCT_STATE_DIR or ~/.vct>/launcher.db` (Bug 14:
//! VCT_STATE_DIR overrides for dev/prod isolation; see `crate::paths::vct_root_dir`).
//! It is opened in WAL mode so reads don't block writers and so crashed
//! writes don't corrupt the file.
//!
//! We use synchronous `rusqlite` calls wrapped in `tokio::task::spawn_blocking`
//! at the call sites in `commands/*.rs`. Each command captures the `DbPool`
//! handle from Tauri state and runs short transactions. Long-running work
//! (installs, downloads) never holds the DB lock.

use std::path::PathBuf;
use std::sync::{LockResult, Mutex, MutexGuard, OnceLock, TryLockError};

use rusqlite::Connection;

pub mod access;
pub mod bindings_writer;
pub mod change_log;
pub mod code_graph_builds;
pub mod kg_summaries;
pub mod kg_syncs;
pub mod migrations;
pub mod models;
pub mod modules;
pub mod project_mcp_servers;
pub mod project_state;
pub mod projects;
pub mod settings;
pub mod slug;
pub mod tier;
// Defect B (v0.2.68): per-project async setup status (bootstrap + bundle +
// post-bundle), backing the detached `create_project_v2` heavy phase. Same
// row shape + FK-cascade discipline as code_graph_builds / kg_syncs above.
pub mod project_setups;
// v0.2.54 Track J — shared log-tail truncation (LOG_TAIL_MAX_BYTES +
// char-boundary-safe capping), extracted from SIX per-module copies in
// the three db writers above + the launcher crate's command layer.
pub mod log_tail;
pub mod secret_active;
pub mod secret_grants;
// 2026-07-14 GAP-1/GAP-2 (secrets non-root wiring): the canonical
// module_settings addressing constants (shared by every KG-gate + secrets-gate
// surface, fixing the 2026-07-14 split-brain) + the env-migration scope policy
// (S1) and shared-secrets read gate (S2).
pub mod app_state;
pub mod audit_types;
pub mod module_settings_keys;
pub mod orchestrator_root_helpers;
pub mod secret_scope_policy;
// module_weights_state removed in v0.2.31 (Agent J): table dropped by
// migration 020; weights state is now container-owned in rl_weights_state
// (shipped by vct-rl-reranker v0.2.6 via its module-shipped migration
// `db/0002_*.sql`). Launcher reads go through the hub's
// `/api/v1/modules/.../rows/rl_weights_state/...` endpoint.
pub mod deprecation_events;
pub mod module_db_migrations;
pub mod module_ports;
// Migration 022 — the diagrams integration's tables (registry, snapshots,
// access grants, per-tool MCP grants, per-project module-active flags).
// v0.2.102 (diagrams dropped): the diagram query functions are gone with
// the Diagrams tab; the module keeps the per-tool grant READER (hub
// route) and the `project_modules` functions. The migration and all its
// tables stay — user data is never dropped.
pub mod diagrams;
// Migration 023 — module-shipped MCP tool allowlist defaults
// (v0.2.34 Agent E — Phase 4 generalisation). Populated at install
// time from manifest.mcp_registration.tool_allowlist; read by the hub's
// /mcp-tool-grants route to compose per-project allowlists.
pub mod mcp_tool_defaults;
// Migration 050 (v0.2.105) — cached Weaviate class counts + the
// measured-at timestamp, backing the lazy-load count policy in
// `crate::weaviate_counts` (the launcher's KG/codegraph pages and the
// hub's CLI twins both read it through that one module).
pub mod count_cache;
// Migration 024 — per-paid-module license keys (v0.2.40 L1). The raw
// key value stays in the OS keychain; this table only holds the SOURCE-
// of-input metadata (prefix for display, keychain coordinates, last
// validation outcome). Effective tier still projects through
// `tier_cache.module_licenses` — `tier.rs` stays unchanged.
pub mod license_keys;
// Migration 025 — RL telemetry events queryable store (v0.2.47). Replaces
// the JSONL corpus at `~/.claude/retrieval_rl_data/rl_events.jsonl`. The
// MCP-side telemetry writer POSTs every event via the hub's
// `POST /api/v1/rl/events` route; the hub is the sole writer (preserves
// the launcher's single-writer architectural rule).
pub mod rl_events;
mod rl_events_select;
// v0.2.112 — how a database wait stays off the async workers and off the
// shared mutex: `off_worker` (blocking waits), `read_conn` (long reads).
mod off_worker;
mod read_conn;
// Migration 026 — per-project extra codegraph paths (v0.2.47). Read-only
// filesystem roots contributing entities to the project's codegraph
// collection. Tauri command surface in
// `commands::project_codegraph_extras` (launcher crate); hub resolver
// exposes enabled rows via the additive `code_graph_extra_paths` field.
// Plan: .claude/context/plans/v0.2.47-project-extra-codegraph-paths-2026-06-05.md.
pub mod codegraph_extras;

// v0.2.91 (decision #27): parked-entry store for hooks the launcher has
// removed from a project's `.claude/settings.json`. Kept in its own module
// rather than grown into `project_state` because it carries a DIFFERENT
// contract: `project_state`'s hook accessors are the settings.json MIRROR,
// while these are the restore-side store behind the real enforcement path
// (`vco_lib.hooks_settings`). Tauri command surface in
// `commands::project_hooks_settings` (launcher crate).
pub mod project_hooks_settings;

// Migration 043 — the version-keyed CHAT-model context table (v0.2.92,
// WP-11). Orchestrator-wide (a model's window is a property of the model,
// not of a project), keyed by FULL model id because `glm-5.2` is 1M while
// `glm-5.1` is 200K. The launcher exports it to
// `<vct_root>/model-gateway/chat_model_context.json`, which the model gateway
// reads to decide which ids to advertise to Claude Code as `<id>[1m]`. This
// module also owns the export DOCUMENT builder, because `vct-hub` serves the
// same shape on `GET /api/v1/chat-model-context` and both crates depend on
// this one. NOT `weaviate_mcp.chunking.MODEL_TOKEN_LIMITS` (embedding
// num_ctx, partial match, chunker wire input) — see the module docstring and
// EXTENSION plan §3.19. Tauri command surface:
// `commands::chat_model_context` (launcher crate).
pub mod chat_model_context;

// Migration 047 (v0.2.97) — where the three core services are reached, one
// row per service. Read-only here; `vco_lib.service_endpoints` (Python) is
// the table's one writer. Rendering + the compiled-default fallback live in
// `services::service_endpoints`.
pub mod service_endpoints;

// Migration 049 (v0.2.102 W5-A / M3) — what on this machine belongs to a
// project, not to VCO (external collections, unmanaged containers, local
// ports). Written by the launcher's Identity tab; read by the hub watchdog and
// `/config` route here, and by `vco_lib.infra_declarations` in Python.
pub mod infra_declarations;

/// Resolve the launcher DB path: `<VCT_STATE_DIR or ~/.vct>/launcher.db`.
pub fn db_path() -> PathBuf {
    crate::paths::vct_root_dir().join("launcher.db")
}

/// Apply the canonical connection pragmas. SINGLE source of truth so the
/// startup `open()` and the v0.2.60 `reopen_after_update()` can never drift
/// (a forgotten `busy_timeout` on reopen would silently change post-update
/// contention behaviour — see the launcher-self-db-lock fix).
fn apply_connection_pragmas(conn: &Connection) -> Result<(), String> {
    // WAL for concurrent readers + durable writes.
    conn.pragma_update(None, "journal_mode", "WAL")
        .map_err(|e| format!("enable WAL: {}", e))?;
    conn.pragma_update(None, "synchronous", "NORMAL")
        .map_err(|e| format!("set synchronous: {}", e))?;
    conn.pragma_update(None, "foreign_keys", "ON")
        .map_err(|e| format!("enable FK: {}", e))?;
    // Match install.py's sqlite3.connect(..., timeout=5.0) so both sides
    // wait up to 5 s before raising SQLITE_BUSY rather than failing
    // immediately when the launcher and a Python install script contend.
    conn.pragma_update(None, "busy_timeout", 5000)
        .map_err(|e| format!("set busy_timeout: {}", e))?;
    Ok(())
}

/// Thread-safe connection handle stored in Tauri managed state.
///
/// A single `rusqlite::Connection` is NOT `Sync`, so we wrap it in a `Mutex`.
/// Operations under it must be short: every caller of this process waits for
/// the holder. A read that may take long goes through [`Db::with_read_conn`],
/// which leaves the mutex free (WAL readers do not block the writer). Every
/// accessor waits through one place (`Db::acquire`), which keeps a contended
/// wait off the async runtime's worker threads.
pub struct Db(pub Mutex<Connection>);

impl Db {
    /// Take the mutex. A free one is taken on the spot; a contended one is
    /// waited for outside the runtime's workers ([`off_worker::run`]), so one
    /// long holder can no longer park them all and stop every other task of
    /// the process — the hub's health probe included (v0.2.112).
    fn acquire(&self) -> LockResult<MutexGuard<'_, Connection>> {
        match self.0.try_lock() {
            Ok(guard) => Ok(guard),
            Err(TryLockError::Poisoned(p)) => Err(p),
            Err(TryLockError::WouldBlock) => off_worker::run(|| self.0.lock()),
        }
    }

    /// Open the DB, ensure parent dir exists, apply all pending migrations.
    pub fn open() -> Result<Self, String> {
        let path = db_path();
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("create {}: {}", parent.display(), e))?;
        }

        let conn =
            Connection::open(&path).map_err(|e| format!("open {}: {}", path.display(), e))?;

        // A-014 (v0.2.107): a NEW launcher.db is created with incremental
        // auto-vacuum, so the RL retention pass can hand the pages it frees
        // back to the file system (`Db::incremental_vacuum`). SQLite applies
        // the mode only before the first table exists; on an existing DB this
        // statement changes nothing (the mode switches at its next full
        // VACUUM).
        conn.pragma_update(None, "auto_vacuum", "INCREMENTAL")
            .map_err(|e| format!("set auto_vacuum: {}", e))?;
        apply_connection_pragmas(&conn)?;

        migrations::apply(&conn)?;

        let db = Db(Mutex::new(conn));
        db.ensure_change_log()?;
        // Best-effort prune of old change_log rows. Silent failure is fine.
        let cutoff = chrono::Utc::now().timestamp_millis() - 24 * 60 * 60 * 1000;
        let _ = db.prune_change_log(cutoff);

        // RL-14 (v0.2.75): one-time marking pass for historically-poisoned
        // rl_events rows (out-of-range scores pre-dating the v0.2.70 writer
        // clamp). Guarded by an app_state key so it runs once per
        // launcher.db; idempotent + soft-fail either way. Both the launcher
        // and the hub open through here.
        db.run_quarantine_backfill_once();

        // NOTE (v0.2.21 Step 3d): the orchestrator-root auto-register
        // call previously ran from inside `Db::open()`, but its
        // implementation depends on launcher-only modules
        // (`commands::modules::find_orchestrator_manifest`,
        // `commands::projects_v2::sanitize_kg_collection`) that cannot
        // move into `vct-launcher-core` without dragging in Tauri-runtime
        // dependencies. Hoisted to launcher's `lib.rs::run` setup() block
        // (callers: launcher GUI on startup). The hub binary does not
        // need this call — orchestrator-root registration is a launcher
        // convenience surface, not a hub responsibility.

        Ok(db)
    }

    /// Borrow the connection guard for a short transaction.
    ///
    /// The caller receives a `MutexGuard<Connection>`. Drop it promptly —
    /// do NOT hold it across an `.await`. For async operations, collect
    /// needed data under the lock then release before awaiting.
    pub fn lock(&self) -> MutexGuard<'_, Connection> {
        self.acquire().expect("db mutex poisoned")
    }

    /// v0.2.100 WP-02 (L2-F07): the managed connection, but ONLY when it is
    /// the real launcher.db. Inside the `install.py --update` window
    /// ([`Db::close_for_update`]) the managed connection is a schema-less
    /// stand-in, and every statement against it fails with `no such table`
    /// — a misleading error, and for writers an attempted write into a
    /// connection that is about to be discarded. `lock_live` turns that into
    /// ONE typed error, [`DbStandby`], decided under the SAME guard the
    /// caller then uses, so the window cannot open between check and use.
    ///
    /// Poison-tolerant like [`Db::lock_recover`]: callers that adopted the
    /// typed-error API should not be able to panic on a poisoned mutex.
    pub fn lock_live(&self) -> Result<MutexGuard<'_, Connection>, DbStandby> {
        let guard = self.acquire().unwrap_or_else(|p| p.into_inner());
        if conn_is_update_standin(&guard) {
            return Err(DbStandby);
        }
        Ok(guard)
    }

    /// v0.2.100 WP-02: the same verdict as [`Db::lock_live`] for callers that
    /// go through `Db`'s own methods (which take the lock themselves):
    /// `db.ensure_live()?.list_projects()`. The window can open between this
    /// check and the method's own lock; the cost of that race is the old
    /// `no such table` error, never a write that lands.
    pub fn ensure_live(&self) -> Result<&Self, DbStandby> {
        drop(self.lock_live()?);
        Ok(self)
    }

    /// v0.2.62 (CONCERN-6 remediation): poison-tolerant, non-panicking
    /// connection accessor for read-only callers that must NEVER crash on
    /// a poisoned mutex.
    ///
    /// The standard [`Db::lock`] calls `.expect("db mutex poisoned")` — a
    /// PANIC if any prior holder of the lock panicked while holding it. For
    /// the launcher's Tauri commands that is acceptable (a panic surfaces
    /// as a command error and the next command re-locks fine). But the
    /// hub's DETACHED infra-watchdog task holds the "never crash the hub"
    /// contract: a transitive panic from `list_projects()` → `lock()` would
    /// kill the watchdog task for the rest of the hub process, silently
    /// defeating its whole purpose (nothing would restart dead infra
    /// containers until the hub itself restarted).
    ///
    /// This accessor recovers a poisoned mutex (`into_inner`) instead of
    /// panicking — the SQLite connection itself is not left in an invalid
    /// state by a panic that happened while merely holding the lock (the
    /// panicking caller's in-flight statement is dropped; rusqlite handles
    /// that), so reading through a recovered guard is sound for the
    /// short read-only queries the watchdog issues. Same poison-recovery
    /// pattern already used by [`Db::close_for_update`].
    pub fn lock_recover(&self) -> MutexGuard<'_, Connection> {
        self.acquire().unwrap_or_else(|p| p.into_inner())
    }

    /// v0.2.60: release the launcher's OS handle on `launcher.db` for the
    /// `install.py --update` window, so install.py can take the SQLite
    /// writer lock (Windows holds it exclusively — see the
    /// launcher-self-db-lock bug). The managed connection is swapped for a
    /// throwaway schema-less in-memory connection; any stray managed write
    /// during the window then fails LOUDLY (`no such table`) instead of
    /// silently persisting to a file we'd discard. Pollers that open their
    /// OWN connections are gated separately via
    /// `update_gate::skip_if_update_in_progress` — BOTH are required for
    /// the "zero launcher-side handles" guarantee.
    ///
    /// Poison-tolerant: recovers a poisoned mutex (`into_inner`) rather than
    /// panicking, so a prior panic can't wedge the update. The in-memory
    /// stand-in is built BEFORE the lock so an open failure is a clean
    /// `Err`, never a mid-swap panic. `wal_checkpoint(TRUNCATE)` is
    /// best-effort (flushes/shrinks the `-wal`); a partial checkpoint is
    /// fine since the pollers stand down.
    ///
    /// Read-only connections lent by [`Db::with_read_conn`] count as handles
    /// too: they are interrupted and closed first, and refused until the
    /// reopen.
    ///
    /// Pair with [`reopen_after_update`] (an RAII guard in the launcher
    /// calls it on every exit path).
    pub fn close_for_update(&self) -> Result<(), String> {
        // Build the stand-in FIRST (fallible) — outside the lock.
        let standin = Connection::open_in_memory()
            .map_err(|e| format!("close_for_update: open stand-in: {}", e))?;

        let file = read_conn::file_of(&self.lock_recover());
        if let Some(file) = &file {
            read_conn::close_readers(file);
        }

        let mut guard = self.acquire().unwrap_or_else(|p| p.into_inner());
        // Best-effort WAL flush + shrink so install.py sees a consistent
        // main DB and the -wal/-shm aren't left large/open.
        if let Err(e) = guard.pragma_update(None, "wal_checkpoint", "TRUNCATE") {
            tracing::warn!(
                error = %e,
                "[db] close_for_update: wal_checkpoint(TRUNCATE) best-effort failed"
            );
        }
        // Infallible move: swap the live conn out, stand-in in.
        let real = std::mem::replace(&mut *guard, standin);
        drop(guard); // release the mutex before the (possibly slow) close.

        // Explicitly close the real connection so the OS handle (+ -wal/-shm
        // on Windows) is released deterministically BEFORE we return — do
        // not rely on scope-end Drop timing.
        if let Err((conn, e)) = real.close() {
            tracing::warn!(
                error = %e,
                "[db] close_for_update: Connection::close() returned an error; \
                 dropping handle explicitly"
            );
            drop(conn);
        }
        Ok(())
    }

    /// v0.2.60: reopen the real `launcher.db` file connection after the
    /// update window, restoring the managed connection. Re-applies the
    /// SAME pragmas as `open()` (via the shared `apply_connection_pragmas`)
    /// and re-runs `migrations::apply` (idempotent — this re-establishes
    /// the open() invariant; it is NOT relied upon to pick up install.py
    /// migrations: install.py provably does not own/migrate launcher.db).
    ///
    /// Poison-tolerant. On failure the launcher MUST NOT continue running
    /// on the schema-less stand-in (that would silently discard writes) —
    /// the caller (RAII guard) treats a reopen error as fatal and forces a
    /// restart/exit.
    pub fn reopen_after_update(&self) -> Result<(), String> {
        let path = db_path();
        let conn = Connection::open(&path)
            .map_err(|e| format!("reopen_after_update: open {}: {}", path.display(), e))?;
        apply_connection_pragmas(&conn)?;
        migrations::apply(&conn)?;

        let file = read_conn::file_of(&conn);
        let mut guard = self.acquire().unwrap_or_else(|p| p.into_inner());
        let standin = std::mem::replace(&mut *guard, conn);
        drop(guard);
        if let Some(file) = &file {
            read_conn::allow_readers(file);
        }
        // The stand-in was in-memory; dropping it is cheap and infallible.
        drop(standin);
        Ok(())
    }

    /// v0.2.96 WP-8 (register issue 5): is the managed connection currently
    /// the schema-less in-memory stand-in installed by [`close_for_update`]?
    ///
    /// Pollers that open their OWN connections are already gated by
    /// `update_gate::skip_if_update_in_progress`; the ones that share THIS
    /// managed `Db` (the settings-watcher's project re-poll, the heartbeat
    /// sweeper) used to keep firing into the stand-in for the whole
    /// binary-refresh window, logging `no such table: projects` /
    /// `kg_syncs` / `code_graph_builds` warnings every 30 s. They now stand
    /// down on this probe instead — and ONLY on it: a genuinely broken
    /// file-backed DB (tables dropped, file corrupted) still reports
    /// `false`, so the poller warnings that surface real breakage keep
    /// firing.
    ///
    /// Detection: see [`conn_is_update_standin`] — an in-memory `main` with
    /// an empty schema. A probe failure also reports `false` (fail toward
    /// the loud side).
    pub fn is_update_standby(&self) -> bool {
        let guard = self.acquire().unwrap_or_else(|p| p.into_inner());
        conn_is_update_standin(&guard)
    }

    /// Open an in-memory DB for tests. Runs all migrations + ensures the
    /// change_log table is present, mirroring the production `open()`
    /// path. Each call returns a fresh isolated DB.
    #[cfg(any(test, debug_assertions))]
    pub fn open_in_memory() -> Result<Self, String> {
        let conn = Connection::open_in_memory().map_err(|e| format!("open in-memory: {}", e))?;
        conn.pragma_update(None, "foreign_keys", "ON")
            .map_err(|e| format!("enable FK: {}", e))?;
        migrations::apply(&conn)?;
        let db = Db(Mutex::new(conn));
        db.ensure_change_log()?;
        Ok(db)
    }
}

/// v0.2.100 WP-02: the typed "launcher.db is closed for an update" error
/// returned by [`Db::lock_live`] / [`Db::ensure_live`] instead of the stand-in's
/// `no such table`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DbStandby;

impl std::fmt::Display for DbStandby {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(
            "launcher.db is closed while install.py --update runs; \
             retry once the update has finished",
        )
    }
}

impl std::error::Error for DbStandby {}

impl From<DbStandby> for String {
    fn from(e: DbStandby) -> String {
        e.to_string()
    }
}

/// Is `conn` the update-window stand-in installed by
/// [`Db::close_for_update`]? Both must hold: `main` is in-memory
/// (`PRAGMA database_list` reports an empty file) AND its schema is empty.
/// The schema test (v0.2.100 WP-02) keeps a MIGRATED in-memory `Db`
/// (`Db::open_in_memory`, every unit test) from reading as standby — only
/// the schema-less stand-in does. Any probe failure reports `false`.
fn conn_is_update_standin(conn: &Connection) -> bool {
    let in_memory = conn
        .query_row("PRAGMA database_list", [], |row| {
            let name: String = row.get(1)?;
            let file: String = row.get(2)?;
            Ok(name == "main" && file.is_empty())
        })
        .unwrap_or(false);
    if !in_memory {
        return false;
    }
    conn.query_row("SELECT COUNT(*) FROM sqlite_master", [], |r| {
        r.get::<_, i64>(0)
    })
    .map(|n| n == 0)
    .unwrap_or(false)
}

// ─── Audit actor (OS user) ───────────────────────────────────────────────
//
// The audit_log.actor column needs the username of whoever is running
// the launcher. Resolved once at process startup by reading $USER /
// $USERNAME, with a literal "unknown" fallback. Stored in a OnceLock so
// every call to `Db::audit(...)` can stamp it without re-reading env or
// taking on a `whoami` crate dependency.

static AUDIT_ACTOR: OnceLock<String> = OnceLock::new();

/// Resolve and cache the current OS user. Called once at process start;
/// subsequent calls return the cached value.
pub fn current_actor() -> &'static str {
    AUDIT_ACTOR.get_or_init(|| {
        std::env::var("USER")
            .or_else(|_| std::env::var("USERNAME"))
            .unwrap_or_else(|_| "unknown".to_string())
    })
}

#[cfg(test)]
mod close_reopen_tests {
    //! v0.2.60 — `close_for_update` / `reopen_after_update` (the
    //! launcher-self-db-lock fix). These exercise the REAL file open/close
    //! against `db_path()`, so they mutate the process-wide `VCT_STATE_DIR`
    //! and MUST be serialised (same pattern as `lockfile::tests`).
    use super::*;
    use crate::test_env::with_state_dir;
    // v0.2.92: `with_state_dir` + the file-local SERIALIZE mutex used to
    // be defined here — one of five near-identical copies. Every copy
    // ended by UNSETTING `VCT_STATE_DIR` instead of restoring the prior
    // value, which destroyed any outer redirect for every test that ran
    // after it in the same binary. The shared helper restores, and its
    // `GLOBAL_ENV_MUTEX` serialises across the whole workspace rather
    // than only within this file.

    #[test]
    fn close_for_update_releases_file_handle_for_a_second_writer() {
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            // Seed a row so there's real content + a populated schema.
            db.app_state_set("v0260_probe", "before").expect("seed");

            // Close the managed connection for the "update window".
            db.close_for_update().expect("close_for_update");

            // A SECOND connection (mimicking install.py / a fresh-conn
            // poller) must now be able to open the file RW and WRITE —
            // proving the launcher released its OS handle.
            let path = db_path();
            let other = Connection::open(&path).expect("second open");
            other
                .pragma_update(None, "busy_timeout", 2000)
                .expect("busy_timeout");
            other
                .execute(
                    "INSERT OR REPLACE INTO app_state(key, value, updated_at) \
                     VALUES('v0260_external','x', strftime('%s','now')*1000)",
                    [],
                )
                .expect("external write must succeed while launcher conn is closed");
            drop(other);

            // Reopen and confirm the external write is visible + a managed
            // write works again.
            db.reopen_after_update().expect("reopen");
            let seen: String = db
                .lock()
                .query_row(
                    "SELECT value FROM app_state WHERE key='v0260_external'",
                    [],
                    |r| r.get(0),
                )
                .expect("read external write back");
            assert_eq!(seen, "x");
            db.app_state_set("v0260_probe", "after")
                .expect("managed write after reopen");
        });
    }

    #[test]
    fn close_then_reopen_round_trips_and_is_repeatable() {
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            db.app_state_set("rt", "1").expect("seed");
            for _ in 0..3 {
                db.close_for_update().expect("close");
                db.reopen_after_update().expect("reopen");
            }
            // Schema + data still intact after repeated close/reopen.
            let v: String = db
                .lock()
                .query_row("SELECT value FROM app_state WHERE key='rt'", [], |r| {
                    r.get(0)
                })
                .expect("row survives close/reopen cycles");
            assert_eq!(v, "1");
        });
    }

    // ─── v0.2.96 WP-8 (register issue 5): the standby probe ──────────
    //
    // The managed-Db pollers (settings watcher, heartbeat sweeper) stand
    // down on `is_update_standby`; these pin BOTH arms — the on-arm inside
    // the swap window and the off-arm for a genuinely broken file DB,
    // because silencing the latter would hide real breakage.

    #[test]
    fn standby_probe_is_false_for_a_healthy_file_backed_db() {
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            assert!(
                !db.is_update_standby(),
                "a healthy file-backed managed Db must not read as standby"
            );
        });
    }

    #[test]
    fn standby_probe_is_true_inside_the_swap_window_and_false_after_reopen() {
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            assert!(!db.is_update_standby());
            db.close_for_update().expect("close_for_update");
            assert!(
                db.is_update_standby(),
                "the in-memory stand-in must be detected (this is the swap window)"
            );
            db.reopen_after_update().expect("reopen_after_update");
            assert!(
                !db.is_update_standby(),
                "the restored file connection must read as real again"
            );
        });
    }

    // ─── v0.2.100 WP-02 (L2-F07): the typed standby guard ───────────

    #[test]
    fn lock_live_is_typed_standby_inside_the_window_and_live_after_reopen() {
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            assert!(db.lock_live().is_ok(), "a healthy file-backed Db is live");
            db.close_for_update().expect("close_for_update");
            assert_eq!(db.lock_live().err(), Some(DbStandby));
            assert_eq!(db.ensure_live().err(), Some(DbStandby));
            let msg: String = DbStandby.into();
            assert!(msg.contains("install.py --update"), "{}", msg);
            assert!(!msg.contains("no such table"), "{}", msg);
            db.reopen_after_update().expect("reopen_after_update");
            assert!(db.lock_live().is_ok());
            assert!(db.ensure_live().is_ok());
        });
    }

    #[test]
    fn a_migrated_in_memory_db_is_live_not_standby() {
        // The leave-alone arm of the schema test in `conn_is_update_standin`:
        // unit tests run on `open_in_memory`, which is in-memory but migrated.
        let db = Db::open_in_memory().expect("in-memory");
        assert!(!db.is_update_standby());
        assert!(db.lock_live().is_ok());
        db.close_for_update().expect("swap to the stand-in");
        assert!(
            db.is_update_standby(),
            "the schema-less stand-in is standby"
        );
    }

    #[test]
    fn standby_probe_stays_false_for_a_genuinely_broken_file_backed_db() {
        // The OFF arm. A file-backed DB with its tables dropped is exactly
        // what the poller warnings exist to surface; the probe must not
        // mistake "broken" for "standby".
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            db.close_for_update().expect("close for a clean file");
            db.reopen_after_update().expect("reopen");
            db.lock()
                .execute_batch(
                    "DROP TABLE IF EXISTS projects;
                     DROP TABLE IF EXISTS kg_syncs;
                     DROP TABLE IF EXISTS code_graph_builds;",
                )
                .expect("drop tables");
            assert!(
                !db.is_update_standby(),
                "a broken file-backed DB must NOT be silenced as standby"
            );
        });
    }

    #[test]
    fn reopen_preserves_schema_version() {
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            let before: i64 = db
                .lock()
                .query_row("PRAGMA user_version", [], |r| r.get(0))
                .expect("user_version before");
            db.close_for_update().expect("close");
            db.reopen_after_update().expect("reopen");
            let after: i64 = db
                .lock()
                .query_row("PRAGMA user_version", [], |r| r.get(0))
                .expect("user_version after");
            assert_eq!(
                before, after,
                "reopen must not change the schema version (no surprise migration)"
            );
        });
    }

    #[test]
    fn close_for_update_recovers_a_poisoned_mutex() {
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            // Poison the mutex.
            let poisoned = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                let _g = db.0.lock().unwrap();
                panic!("intentional poison");
            }));
            assert!(poisoned.is_err());
            // close/reopen must NOT panic on the poisoned mutex.
            db.close_for_update().expect("close tolerates poison");
            db.reopen_after_update().expect("reopen tolerates poison");
        });
    }

    #[test]
    fn reopen_after_update_restores_a_working_busy_timeout() {
        // N7: reopen must re-apply ALL pragmas. busy_timeout is the
        // load-bearing one for post-update contention; assert it's set.
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            db.close_for_update().expect("close");
            db.reopen_after_update().expect("reopen");
            let bt: i64 = db
                .lock()
                .query_row("PRAGMA busy_timeout", [], |r| r.get(0))
                .expect("busy_timeout pragma");
            assert_eq!(bt, 5000, "busy_timeout must be re-applied on reopen");
        });
    }
}
