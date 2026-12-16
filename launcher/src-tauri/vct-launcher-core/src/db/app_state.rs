//! Generic key-value store for launcher app state — backs the Bug 14 fix
//! that moves `vct.onboarding_complete` (and any future similar flags)
//! out of WebView localStorage into launcher.db, so VCT_STATE_DIR
//! isolation works as intended.
//!
//! Schema lives at `migrations/008_app_state.sql`. Distinguishes
//! "row absent" (default behaviour applies) from "row present and
//! false" (user explicitly opted out) — frontend callers MUST treat
//! `None` and `Some(false)` differently.
//!
//! Type discipline: the on-disk column is TEXT. Boolean callers use the
//! `get_bool` / `set_bool` helpers; arbitrary string flags use the raw
//! `get` / `set` pair.

use rusqlite::{params, OptionalExtension};

use super::Db;

impl Db {
    /// Read a raw string value. Returns `None` when no row exists.
    pub fn app_state_get(&self, key: &str) -> Result<Option<String>, String> {
        let guard = self.lock();
        let row: Option<String> = guard
            .query_row(
                "SELECT value FROM app_state WHERE key = ?1",
                params![key],
                |r| r.get(0),
            )
            .ok();
        Ok(row)
    }

    /// v0.2.111 (PN-6 review): the same query as [`Db::app_state_get`], with
    /// a real database error kept as `Err`. [`Db::app_state_get`] folds every
    /// error (a locked or unreadable file, a missing table, I/O) into
    /// `Ok(None)` — "no row" — and its callers rely on that, so it is left
    /// alone; a caller that renders "unset" for `None` and must not show a
    /// broken database as the default (`commands::network_bind_host`) reads
    /// through this one.
    pub fn app_state_get_strict(&self, key: &str) -> Result<Option<String>, String> {
        let guard = self.lock();
        let row = guard
            .query_row(
                "SELECT value FROM app_state WHERE key = ?1",
                params![key],
                |r| r.get(0),
            )
            .optional()
            .map_err(|e| format!("app_state_get({key}): {e}"))?;
        Ok(row)
    }

    /// v0.2.102 W6-B2 last round: a fingerprint of every launcher.db input the
    /// code_embed stack decision reads — the `app_state` rows whose key
    /// contains `code_emb` (the Preferences pin and its model picks, the
    /// "Default code embedding" dropdown) and every code-graph binding's
    /// record / analyzed stamp / `config_json` (Codegraph-tab target, fill).
    /// Change DETECTION only: the hub re-runs the ONE Python decision
    /// (`vco_lib.compose_env refresh-code-embed-marker`) when this changes; it
    /// interprets nothing. The key pattern is pinned against the Python
    /// reader by `tests/test_v02102_code_embed_in_stack.py`. Poison-tolerant
    /// (the watchdog task must never panic).
    pub fn code_model_inputs_fingerprint(&self) -> Result<String, String> {
        let guard = self.lock_recover();
        let state: String = guard
            .query_row(
                "SELECT COALESCE(group_concat(key || '=' || value, ';'), '') FROM \
                 (SELECT key, value FROM app_state WHERE key LIKE '%code_emb%' ORDER BY key)",
                [],
                |r| r.get(0),
            )
            .map_err(|e| format!("code_model_inputs_fingerprint(app_state): {e}"))?;
        let bindings: String = guard
            .query_row(
                "SELECT COALESCE(group_concat(project_id || ',' || COALESCE(embedding_model, '') \
                 || ',' || COALESCE(last_analyzed_at, '') || ',' || COALESCE(config_json, ''), ';'), '') \
                 FROM (SELECT * FROM project_codegraph_bindings ORDER BY project_id)",
                [],
                |r| r.get(0),
            )
            .map_err(|e| format!("code_model_inputs_fingerprint(bindings): {e}"))?;
        Ok(format!("{state}|{bindings}"))
    }

    /// v0.2.106: poison-tolerant raw string reader, for the hub's Ollama
    /// unloader task (`vct_hub::local_models_lifetime`), which reads the idle-time
    /// preference on every tick and must never panic. Same semantics as
    /// [`Db::app_state_get`]; recovery rationale as in
    /// [`Db::app_state_set_nonpanicking`].
    pub fn app_state_get_nonpanicking(&self, key: &str) -> Option<String> {
        let guard = self.lock_recover();
        guard
            .query_row(
                "SELECT value FROM app_state WHERE key = ?1",
                params![key],
                |r| r.get(0),
            )
            .ok()
    }

    /// v0.2.106: delete ONE row by its exact key (no LIKE wildcards — `_` in
    /// a key is a LIKE wildcard, so [`Db::app_state_delete_like`] is not an
    /// exact delete). Returns whether a row was removed.
    pub fn app_state_delete(&self, key: &str) -> Result<bool, String> {
        let guard = self.lock();
        let n = guard
            .execute("DELETE FROM app_state WHERE key = ?1", params![key])
            .map_err(|e| format!("app_state_delete({}): {}", key, e))?;
        Ok(n > 0)
    }

    /// v0.2.62 (CONCERN-6 remediation): poison-tolerant boolean reader for
    /// the hub's detached infra-watchdog task, which must never panic.
    ///
    /// Same semantics as [`Db::app_state_get_bool`] (None = no row,
    /// Some(true)/Some(false) per the stored value) but acquires the lock
    /// via [`Db::lock_recover`] so a poisoned mutex recovers instead of
    /// panicking. The watchdog reads `launcher.services_watcher_enabled`
    /// through this on every tick to honor the user's auto-restart toggle.
    pub fn app_state_get_bool_nonpanicking(&self, key: &str) -> Result<Option<bool>, String> {
        let guard = self.lock_recover();
        let row: Option<String> = guard
            .query_row(
                "SELECT value FROM app_state WHERE key = ?1",
                params![key],
                |r| r.get(0),
            )
            .ok();
        Ok(row.map(|v| matches!(v.as_str(), "true" | "1")))
    }

    /// Write a raw string value (upsert). Stamps `updated_at` to now.
    pub fn app_state_set(&self, key: &str, value: &str) -> Result<(), String> {
        let now = chrono::Utc::now().timestamp_millis();
        let guard = self.lock();
        guard
            .execute(
                "INSERT INTO app_state (key, value, updated_at)
                 VALUES (?1, ?2, ?3)
                 ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at",
                params![key, value, now],
            )
            .map_err(|e| format!("app_state_set({}): {}", key, e))?;
        Ok(())
    }

    /// v0.2.95: poison-tolerant WRITER, for the hub's detached supervisor
    /// tasks — the sibling [`Db::app_state_get_bool_nonpanicking`] has been
    /// waiting for since v0.2.62.
    ///
    /// Same semantics as [`Db::app_state_set`] (upsert, stamps `updated_at`)
    /// but acquires the lock via [`Db::lock_recover`], so a mutex poisoned by
    /// some unrelated panicking holder does not take the caller down with it.
    ///
    /// The reason it now exists: `vct_hub::gateway_watchdog` must WRITE (it
    /// persists the condition the launcher's Services card renders), and the
    /// infra watchdog before it had sidestepped the whole question by never
    /// writing. Without this, the only way for a never-crash task to call a
    /// `lock()`-based writer was to wrap it in `catch_unwind` at the call
    /// site — a guard every future writer would have to remember, which is
    /// the kind of convention some call-site eventually forgets.
    ///
    /// Reading through a recovered guard is sound here for the same reason it
    /// is in the getter: the SQLite connection is not left invalid by a panic
    /// that merely held the lock (rusqlite drops the panicking caller's
    /// in-flight statement), and this is one short upsert.
    pub fn app_state_set_nonpanicking(&self, key: &str, value: &str) -> Result<(), String> {
        let now = chrono::Utc::now().timestamp_millis();
        let guard = self.lock_recover();
        guard
            .execute(
                "INSERT INTO app_state (key, value, updated_at)
                 VALUES (?1, ?2, ?3)
                 ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at",
                params![key, value, now],
            )
            .map_err(|e| format!("app_state_set_nonpanicking({}): {}", key, e))?;
        Ok(())
    }

    /// v0.2.95: poison-tolerant [`Db::app_state_delete_like`], the other half
    /// of what a detached supervisor needs — a condition row that is WRITTEN
    /// on give-up must be CLEARABLE the moment the condition ends, or it
    /// outlives what it describes. Same recovery rationale as
    /// [`Db::app_state_set_nonpanicking`].
    pub fn app_state_delete_like_nonpanicking(&self, pattern: &str) -> Result<usize, String> {
        let guard = self.lock_recover();
        let n = guard
            .execute("DELETE FROM app_state WHERE key LIKE ?1", params![pattern])
            .map_err(|e| format!("app_state_delete_like_nonpanicking({}): {}", pattern, e))?;
        Ok(n)
    }

    /// Delete rows whose keys match a SQL LIKE pattern. Returns the number
    /// of rows removed. Used by v0.2.34 launcher-version-change cache-bust
    /// to wipe `module_catalog.cache*` entries (envelope + fetched-at)
    /// after an orchestrator update. No-op (Ok(0)) when nothing matches —
    /// callers don't need to pre-check existence.
    pub fn app_state_delete_like(&self, pattern: &str) -> Result<usize, String> {
        let guard = self.lock();
        let n = guard
            .execute("DELETE FROM app_state WHERE key LIKE ?1", params![pattern])
            .map_err(|e| format!("app_state_delete_like({}): {}", pattern, e))?;
        Ok(n)
    }

    /// Boolean convenience reader. Returns `None` (no row) vs
    /// `Some(true)` / `Some(false)` so callers can distinguish "user
    /// explicitly opted out" from "unset, apply default".
    pub fn app_state_get_bool(&self, key: &str) -> Result<Option<bool>, String> {
        match self.app_state_get(key)? {
            None => Ok(None),
            Some(v) => Ok(Some(matches!(v.as_str(), "true" | "1"))),
        }
    }

    /// Boolean convenience writer. Stores "true" / "false".
    pub fn app_state_set_bool(&self, key: &str, value: bool) -> Result<(), String> {
        self.app_state_set(key, if value { "true" } else { "false" })
    }

    /// v0.2.49 access-matrix Phase 1 (item #3): read the persisted
    /// canonical name of the orchestrator-root shared KG collection.
    ///
    /// Returns the value from the `app_state` row written by migration
    /// 028 (or whatever later override install.py wrote — see Phase 1
    /// item #2). Migration 028 INSERT-OR-IGNORE's a default of
    /// `VibeCodedOrchestrator_KnowledgeGraph`, so this getter always
    /// returns `Some(_)` on a launcher that's applied migrations through
    /// version 28+.
    ///
    /// The fallback default is duplicated here defensively for the case
    /// where the row was manually deleted (an unsupported but possible
    /// state — e.g. someone hand-edited the DB). Callers should treat
    /// `Ok(name)` as authoritative without re-checking.
    ///
    /// Closes audit finding S-1: every consumer that asks "is this
    /// collection the orchestrator-root shared one?" calls this helper
    /// and compares by byte-equality, instead of duplicating the
    /// `LAST_RESORT_SHARED_KG_COLLECTION` constant across crates.
    pub fn get_orchestrator_root_kg_collection(&self) -> Result<String, String> {
        Ok(self
            .app_state_get(ORCHESTRATOR_ROOT_KG_COLLECTION_KEY)?
            .unwrap_or_else(|| DEFAULT_ORCHESTRATOR_ROOT_KG_COLLECTION.to_string()))
    }

    /// v0.2.49 access-matrix Phase 1 (item #2 backend): set the
    /// persisted canonical name of the orchestrator-root shared KG
    /// collection. Called by install.py at install time (via a hub or
    /// Tauri command) and by white-label installers that need a
    /// branded collection name.
    ///
    /// Idempotent upsert. Empty / whitespace-only values are refused
    /// (returns Err) to prevent accidentally clearing the canonical
    /// pointer to the empty string.
    pub fn set_orchestrator_root_kg_collection(&self, name: &str) -> Result<(), String> {
        let trimmed = name.trim();
        if trimmed.is_empty() {
            return Err("set_orchestrator_root_kg_collection: refuses empty value".to_string());
        }
        self.app_state_set(ORCHESTRATOR_ROOT_KG_COLLECTION_KEY, trimmed)
    }

    // ─── v0.2.72 P1: codegraph retrieval floors (machine-global) ─────────
    //
    // Two machine-global score floors that gate code-graph retrieval, stored
    // in `app_state` exactly like `embedding.active_profile` (a flat TEXT
    // key). The f64 is serialised as its plain decimal string on write and
    // parsed back on read; a missing row or a parse failure falls through to
    // the compiled-in default (soft-fail — a bad row must never crash an env
    // render). The Python side (`config_projection.py`, owned by T-FLOOR)
    // projects these into `VCO_CODE_GRAPH_RETRIEVAL_FLOOR` /
    // `VCO_CODE_GRAPH_POST_RERANK_FLOOR` env vars that the analyzer / MCP consume.

    /// Read the machine-global two-stage retrieval floor (pre-rerank seed
    /// cutoff). Returns [`DEFAULT_CODEGRAPH_RETRIEVAL_FLOOR`] when the row is
    /// absent, unparseable, non-finite, or outside `0.0..=1.0`.
    ///
    /// F6 (v0.2.72): `"NaN"` / `"inf"` / `"1e300"` all PARSE successfully as
    /// f64, and such rows are writable through the generic `app_state_set`
    /// command — so the getter must range-filter, not just parse. Mirrors
    /// `set_codegraph_floors`' write-side validation (a cosine-score floor
    /// outside 0..=1 is meaningless and would silently discard every result).
    pub fn get_codegraph_retrieval_floor(&self) -> Result<f64, String> {
        Ok(self
            .app_state_get(CODEGRAPH_RETRIEVAL_FLOOR_KEY)?
            .and_then(|s| s.trim().parse::<f64>().ok())
            .filter(|v| v.is_finite() && (0.0..=1.0).contains(v))
            .unwrap_or(DEFAULT_CODEGRAPH_RETRIEVAL_FLOOR))
    }

    /// Read the machine-global post-rerank floor (final result cutoff after
    /// reranking). Returns [`DEFAULT_CODEGRAPH_POST_RERANK_FLOOR`] when the
    /// row is absent, unparseable, non-finite, or outside `0.0..=1.0`
    /// (F6 — see `get_codegraph_retrieval_floor`).
    pub fn get_codegraph_post_rerank_floor(&self) -> Result<f64, String> {
        Ok(self
            .app_state_get(CODEGRAPH_POST_RERANK_FLOOR_KEY)?
            .and_then(|s| s.trim().parse::<f64>().ok())
            .filter(|v| v.is_finite() && (0.0..=1.0).contains(v))
            .unwrap_or(DEFAULT_CODEGRAPH_POST_RERANK_FLOOR))
    }

    /// Persist both machine-global codegraph floors. Values MUST already be
    /// range-validated (`0.0..=1.0`) by the caller — this DB writer refuses
    /// out-of-range or non-finite inputs defensively so a bad row can never
    /// land (a floor > 1.0 would silently discard every result; < 0.0 is
    /// meaningless for a cosine score). Written as plain decimal strings.
    pub fn set_codegraph_floors(&self, retrieval: f64, post_rerank: f64) -> Result<(), String> {
        for (label, v) in [("retrieval", retrieval), ("post_rerank", post_rerank)] {
            if !v.is_finite() || !(0.0..=1.0).contains(&v) {
                return Err(format!(
                    "set_codegraph_floors: {label} floor {v} out of range (0.0..=1.0)"
                ));
            }
        }
        self.app_state_set(CODEGRAPH_RETRIEVAL_FLOOR_KEY, &retrieval.to_string())?;
        self.app_state_set(CODEGRAPH_POST_RERANK_FLOOR_KEY, &post_rerank.to_string())?;
        Ok(())
    }

    // ─── v0.2.77 5c task 3: update-all embed-admission cap ────────────────
    //
    // Machine-global cap on how many projects' embed-heavy background work
    // (codegraph analyze + kg-sync) may run at once during a launcher "update
    // all". install.py seeds `embedding.update_all_max_parallel` from the
    // hardware-derived shared-pool budget (task 2); the update-all admission
    // semaphore (`commands::embed_admission`) reads it here at first use. A
    // GUI-tuned value overrides the seed. Same flat-TEXT-key pattern as the
    // codegraph floors: parse-tolerant with a compiled-in default.

    /// Read the machine-global update-all parallel-projects cap. Returns
    /// [`DEFAULT_UPDATE_ALL_MAX_PARALLEL`] when the row is absent, unparseable,
    /// or out of range (`1..=64`). Soft-fail: a hand-corrupted row must never
    /// crash the admission gate — it degrades to the conservative default.
    ///
    /// The `64` upper clamp is a defensive ceiling far above the Python side's
    /// documented `8` cap (`_CONCURRENCY_CEILING`): the seeded value never
    /// exceeds 8, but a hand-edited row must not mint an unbounded semaphore.
    pub fn get_update_all_max_parallel(&self) -> usize {
        self.app_state_get(UPDATE_ALL_MAX_PARALLEL_KEY)
            .ok()
            .flatten()
            .and_then(|s| s.trim().parse::<usize>().ok())
            .filter(|v| (1..=64).contains(v))
            .unwrap_or(DEFAULT_UPDATE_ALL_MAX_PARALLEL)
    }
}

/// `app_state` key for the machine-global two-stage retrieval floor (v0.2.72
/// P1). Consumed via the projected `VCO_CODE_GRAPH_RETRIEVAL_FLOOR` env.
pub const CODEGRAPH_RETRIEVAL_FLOOR_KEY: &str = "codegraph.retrieval_floor";

/// `app_state` key for the machine-global post-rerank floor (v0.2.72 P1).
/// Consumed via the projected `VCO_CODE_GRAPH_POST_RERANK_FLOOR` env.
pub const CODEGRAPH_POST_RERANK_FLOOR_KEY: &str = "codegraph.post_rerank_floor";

/// Default two-stage retrieval floor. MUST match the Python-side default in
/// the T-FLOOR projection + analyzer so a launcher that never touched the
/// GUI produces identical behaviour.
pub const DEFAULT_CODEGRAPH_RETRIEVAL_FLOOR: f64 = 0.16;

/// Default post-rerank floor. MUST match the Python-side default (see above).
pub const DEFAULT_CODEGRAPH_POST_RERANK_FLOOR: f64 = 0.22;

/// `app_state` key for the machine-global update-all parallel-projects cap
/// (v0.2.77 5c task 3). Seeded by install.py from the hardware-derived budget;
/// read by the `commands::embed_admission` semaphore. MUST match the Python
/// constant `_APP_STATE_KEY_UPDATE_ALL_MAX_PARALLEL` in install.py.
pub const UPDATE_ALL_MAX_PARALLEL_KEY: &str = "embedding.update_all_max_parallel";

/// Default parallel-projects cap when the row is absent (a fresh install that
/// never ran the seed, or a free-tier install with no launcher.db at
/// install-time). Conservative `2` per the task-3 spec: two projects' worth of
/// embed work is safe on the smallest supported hardware while still making
/// update-all progress. A hardware-seeded value overrides this.
pub const DEFAULT_UPDATE_ALL_MAX_PARALLEL: usize = 2;

/// `app_state` key for the persisted orchestrator-root shared KG
/// collection name (migration 028 / Phase 1 / v0.2.49 access-matrix).
pub const ORCHESTRATOR_ROOT_KG_COLLECTION_KEY: &str = "orchestrator_root_kg_collection";

/// Default value persisted by migration 028's INSERT OR IGNORE. Kept
/// here (rather than only in the SQL) so the Rust-side getter can
/// fall back to it for the unsupported "row manually deleted" state.
/// MUST be byte-identical to the literal in
/// `migrations/028_orchestrator_root_kg_collection.sql`.
pub const DEFAULT_ORCHESTRATOR_ROOT_KG_COLLECTION: &str = "VibeCodedOrchestrator_KnowledgeGraph";

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn app_state_roundtrip_string() {
        let db = Db::open_in_memory().expect("in-memory db");
        assert_eq!(db.app_state_get("nope").unwrap(), None);
        db.app_state_set("hello", "world").unwrap();
        assert_eq!(db.app_state_get("hello").unwrap().as_deref(), Some("world"));
        // upsert overwrites
        db.app_state_set("hello", "there").unwrap();
        assert_eq!(db.app_state_get("hello").unwrap().as_deref(), Some("there"));
    }

    /// W6-B2 last round: the fingerprint moves with every selection input
    /// (pin, default dropdown, a binding's target) and with nothing else.
    #[test]
    fn code_model_inputs_fingerprint_tracks_the_selection_inputs_only() {
        use crate::db::models::ProjectHost;

        let db = Db::open_in_memory().expect("in-memory db");
        let base = db.code_model_inputs_fingerprint().unwrap();
        db.app_state_set("launcher.unrelated_flag", "1").unwrap();
        assert_eq!(
            db.code_model_inputs_fingerprint().unwrap(),
            base,
            "unrelated keys ignored"
        );
        db.app_state_set("code_embed_backend_override", "codesage")
            .unwrap();
        let pinned = db.code_model_inputs_fingerprint().unwrap();
        assert_ne!(pinned, base);
        db.app_state_set("default_code_embedding", "jina").unwrap();
        let defaulted = db.code_model_inputs_fingerprint().unwrap();
        assert_ne!(defaulted, pinned);
        db.insert_project("p1", "P", "/tmp/p", ProjectHost::Base, "p")
            .unwrap();
        db.set_project_codegraph_binding(
            "p1",
            "P",
            None,
            None,
            None,
            None,
            true,
            &serde_json::json!({"code_model_target": "codesage-large-v2"}),
        )
        .unwrap();
        assert_ne!(
            db.code_model_inputs_fingerprint().unwrap(),
            defaulted,
            "a target counts"
        );
    }

    // ─── v0.2.95: the poison-tolerant writers ───────────────────────────

    #[test]
    fn nonpanicking_writers_behave_exactly_like_their_panicking_siblings() {
        // The ACT half. Recovery changes how the lock is taken, nothing else:
        // a caller must not have to choose between "never crashes" and
        // "writes correctly".
        let db = Db::open_in_memory().expect("in-memory db");
        db.app_state_set_nonpanicking("k", "v1").unwrap();
        assert_eq!(db.app_state_get("k").unwrap().as_deref(), Some("v1"));
        db.app_state_set_nonpanicking("k", "v2").unwrap();
        assert_eq!(db.app_state_get("k").unwrap().as_deref(), Some("v2"));

        db.app_state_set("other", "keep").unwrap();
        assert_eq!(db.app_state_delete_like_nonpanicking("k%").unwrap(), 1);
        assert_eq!(db.app_state_get("k").unwrap(), None);
        assert_eq!(
            db.app_state_get("other").unwrap().as_deref(),
            Some("keep"),
            "a LIKE delete must not take rows the pattern does not match"
        );
        // Matching nothing is not an error.
        assert_eq!(db.app_state_delete_like_nonpanicking("nope.%").unwrap(), 0);
    }

    #[test]
    fn nonpanicking_writers_survive_a_poisoned_mutex() {
        // The reason they exist. A prior holder panicked WHILE holding the
        // lock; `lock()` would now `expect("db mutex poisoned")` and take the
        // detached supervisor task down for the rest of the hub's life.
        let db = Db::open_in_memory().expect("in-memory db");
        let poisoner = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _guard = db.lock();
            panic!("poison the mutex while holding it");
        }));
        assert!(poisoner.is_err(), "the helper must actually have panicked");

        db.app_state_set_nonpanicking("after_poison", "written")
            .unwrap();
        assert_eq!(
            db.app_state_get_bool_nonpanicking("after_poison").unwrap(),
            Some(false),
            "\"written\" is not a truthy flag — but it READ, which is the point"
        );
        assert_eq!(
            db.app_state_delete_like_nonpanicking("after_poison")
                .unwrap(),
            1
        );
    }

    #[test]
    fn app_state_bool_distinguishes_absent_from_false() {
        let db = Db::open_in_memory().expect("in-memory db");
        assert_eq!(db.app_state_get_bool("onboarding").unwrap(), None);
        db.app_state_set_bool("onboarding", false).unwrap();
        assert_eq!(db.app_state_get_bool("onboarding").unwrap(), Some(false));
        db.app_state_set_bool("onboarding", true).unwrap();
        assert_eq!(db.app_state_get_bool("onboarding").unwrap(), Some(true));
    }

    #[test]
    fn app_state_delete_like_removes_matching_keys() {
        // v0.2.34: launcher-version-change cache-bust wipes
        // `module_catalog.cache*` keys via LIKE pattern. Verify both
        // the envelope key and the fetched-at sibling are removed in
        // one shot.
        let db = Db::open_in_memory().expect("in-memory db");
        db.app_state_set("module_catalog.cache", "{}").unwrap();
        db.app_state_set("module_catalog.cache_fetched_at", "1700000000")
            .unwrap();
        db.app_state_set("unrelated.flag", "keep_me").unwrap();
        let n = db.app_state_delete_like("module_catalog.cache%").unwrap();
        assert_eq!(n, 2, "should remove envelope + fetched-at rows");
        assert_eq!(db.app_state_get("module_catalog.cache").unwrap(), None);
        assert_eq!(
            db.app_state_get("module_catalog.cache_fetched_at").unwrap(),
            None,
        );
        // Unrelated rows must survive.
        assert_eq!(
            db.app_state_get("unrelated.flag").unwrap().as_deref(),
            Some("keep_me"),
        );
        // Pattern that matches nothing: no error, returns 0.
        let n2 = db.app_state_delete_like("nope.%").unwrap();
        assert_eq!(n2, 0);
    }

    #[test]
    fn app_state_bool_accepts_either_true_form() {
        // Mostly defensive — if a future caller writes the raw string
        // "1" instead of going through `set_bool`, reading via `get_bool`
        // should still treat it as true.
        let db = Db::open_in_memory().expect("in-memory db");
        db.app_state_set("legacy_flag", "1").unwrap();
        assert_eq!(db.app_state_get_bool("legacy_flag").unwrap(), Some(true));
        db.app_state_set("legacy_flag", "0").unwrap();
        assert_eq!(db.app_state_get_bool("legacy_flag").unwrap(), Some(false));
    }

    // ─── v0.2.49 access-matrix Phase 1 (items #1, #3) ─────────────────────
    // Tests for migration 028 + the orchestrator_root_kg_collection getter
    // / setter pair. The migration_creates_orchestrator_root_collection_
    // setting test asserts the SQL-level INSERT-OR-IGNORE behaviour
    // independently of the Rust helpers, so we'd catch a divergence
    // between the SQL default value and the Rust DEFAULT constant.

    #[test]
    fn migration_creates_orchestrator_root_collection_setting() {
        // Fresh in-memory DB applies every migration including 028.
        // The setting row should exist with the canonical default value.
        let db = Db::open_in_memory().expect("in-memory db");
        let row = db
            .app_state_get(ORCHESTRATOR_ROOT_KG_COLLECTION_KEY)
            .expect("read app_state");
        assert_eq!(
            row.as_deref(),
            Some(DEFAULT_ORCHESTRATOR_ROOT_KG_COLLECTION),
            "migration 028 must seed the canonical default value into \
             app_state on every fresh install",
        );
    }

    #[test]
    fn get_orchestrator_root_kg_collection_returns_default_when_row_present() {
        // The convenience getter wraps the raw app_state_get; on a
        // fresh DB it returns the migration-seeded value.
        let db = Db::open_in_memory().expect("in-memory db");
        let v = db
            .get_orchestrator_root_kg_collection()
            .expect("get orchestrator-root collection");
        assert_eq!(v, DEFAULT_ORCHESTRATOR_ROOT_KG_COLLECTION);
    }

    #[test]
    fn get_orchestrator_root_kg_collection_falls_back_when_row_deleted() {
        // Unsupported state: someone hand-edited the DB and deleted
        // the row. The getter still returns the compiled-in default
        // (defensive fallback) — callers don't have to special-case
        // None.
        let db = Db::open_in_memory().expect("in-memory db");
        let guard = db.lock();
        guard
            .execute(
                "DELETE FROM app_state WHERE key = ?1",
                params![ORCHESTRATOR_ROOT_KG_COLLECTION_KEY],
            )
            .expect("delete row");
        drop(guard);
        let v = db
            .get_orchestrator_root_kg_collection()
            .expect("get with row deleted");
        assert_eq!(v, DEFAULT_ORCHESTRATOR_ROOT_KG_COLLECTION);
    }

    #[test]
    fn set_orchestrator_root_kg_collection_persists_white_label_name() {
        // install.py / a white-label installer overrides the canonical
        // name. Subsequent reads return the override; the original
        // canonical default is no longer observable.
        let db = Db::open_in_memory().expect("in-memory db");
        db.set_orchestrator_root_kg_collection("AcmeCorp_KnowledgeGraph")
            .expect("white-label override");
        let v = db.get_orchestrator_root_kg_collection().expect("read");
        assert_eq!(v, "AcmeCorp_KnowledgeGraph");
    }

    #[test]
    fn set_orchestrator_root_kg_collection_refuses_empty_and_whitespace() {
        // Empty value would silently break every consumer that
        // compares collection names by byte-equality. The setter
        // hard-fails so the bad write never lands.
        let db = Db::open_in_memory().expect("in-memory db");
        assert!(
            db.set_orchestrator_root_kg_collection("").is_err(),
            "empty value must be refused",
        );
        assert!(
            db.set_orchestrator_root_kg_collection("   ").is_err(),
            "whitespace-only value must be refused",
        );
        // Original default still in place — the failed write did
        // nothing.
        let v = db.get_orchestrator_root_kg_collection().expect("read");
        assert_eq!(v, DEFAULT_ORCHESTRATOR_ROOT_KG_COLLECTION);
    }

    #[test]
    fn set_orchestrator_root_kg_collection_trims_surrounding_whitespace() {
        // Defensive: install.py might pipe through a path-quoted name
        // with trailing newline / whitespace. Trim before persisting.
        let db = Db::open_in_memory().expect("in-memory db");
        db.set_orchestrator_root_kg_collection("  MyCustom_KG  \n")
            .expect("trim + persist");
        let v = db.get_orchestrator_root_kg_collection().expect("read");
        assert_eq!(v, "MyCustom_KG");
    }

    // ─── v0.2.72 P1: codegraph retrieval floors (machine-global) ─────────

    #[test]
    fn codegraph_floors_default_when_unset() {
        // Fresh DB: no app_state rows for the floors → getters return the
        // compiled-in defaults. A launcher that never touched the GUI must
        // behave identically to the pre-P1 hardcoded floors.
        let db = Db::open_in_memory().expect("in-memory db");
        assert_eq!(
            db.get_codegraph_retrieval_floor().unwrap(),
            DEFAULT_CODEGRAPH_RETRIEVAL_FLOOR,
        );
        assert_eq!(
            db.get_codegraph_post_rerank_floor().unwrap(),
            DEFAULT_CODEGRAPH_POST_RERANK_FLOOR,
        );
    }

    #[test]
    fn set_codegraph_floors_persists_both_keys() {
        let db = Db::open_in_memory().expect("in-memory db");
        db.set_codegraph_floors(0.30, 0.45).expect("persist floors");
        assert_eq!(db.get_codegraph_retrieval_floor().unwrap(), 0.30);
        assert_eq!(db.get_codegraph_post_rerank_floor().unwrap(), 0.45);
        // Raw rows carry the decimal-string encoding both getters parse.
        assert_eq!(
            db.app_state_get(CODEGRAPH_RETRIEVAL_FLOOR_KEY)
                .unwrap()
                .as_deref(),
            Some("0.3"),
        );
    }

    #[test]
    fn set_codegraph_floors_accepts_boundary_values() {
        // 0.0 and 1.0 are the inclusive endpoints — both valid cosine-score
        // floors (0.0 = keep everything, 1.0 = exact match only).
        let db = Db::open_in_memory().expect("in-memory db");
        db.set_codegraph_floors(0.0, 1.0).expect("boundary floors");
        assert_eq!(db.get_codegraph_retrieval_floor().unwrap(), 0.0);
        assert_eq!(db.get_codegraph_post_rerank_floor().unwrap(), 1.0);
    }

    #[test]
    fn set_codegraph_floors_rejects_out_of_range() {
        let db = Db::open_in_memory().expect("in-memory db");
        assert!(
            db.set_codegraph_floors(-0.1, 0.2).is_err(),
            "negative retrieval floor must be refused",
        );
        assert!(
            db.set_codegraph_floors(0.2, 1.5).is_err(),
            "post-rerank floor > 1.0 must be refused",
        );
        assert!(
            db.set_codegraph_floors(f64::NAN, 0.2).is_err(),
            "non-finite floor must be refused",
        );
        // A rejected write must leave NO partial state — both getters still
        // return defaults (the first key must not persist before the second
        // fails, and range checks run before any write).
        assert_eq!(
            db.get_codegraph_retrieval_floor().unwrap(),
            DEFAULT_CODEGRAPH_RETRIEVAL_FLOOR,
        );
    }

    #[test]
    fn codegraph_floor_getter_soft_fails_on_garbage_row() {
        // A hand-corrupted / legacy non-numeric row must not crash the
        // getter — it falls through to the default (soft-fail discipline).
        let db = Db::open_in_memory().expect("in-memory db");
        db.app_state_set(CODEGRAPH_RETRIEVAL_FLOOR_KEY, "not-a-number")
            .unwrap();
        assert_eq!(
            db.get_codegraph_retrieval_floor().unwrap(),
            DEFAULT_CODEGRAPH_RETRIEVAL_FLOOR,
        );
    }

    /// F6 (v0.2.72): `"NaN"` / `"inf"` / huge / negative rows all PARSE as
    /// f64 (Rust's `parse::<f64>` accepts them), and the generic
    /// `app_state_set` command can write them — the getters must degrade
    /// such rows to the compiled-in default instead of propagating a
    /// nonsense floor into the projected env.
    #[test]
    fn codegraph_floor_getters_reject_non_finite_and_out_of_range_rows() {
        let db = Db::open_in_memory().expect("in-memory db");
        for bad in ["NaN", "nan", "inf", "-inf", "1e300", "1.5", "-0.5"] {
            db.app_state_set(CODEGRAPH_RETRIEVAL_FLOOR_KEY, bad)
                .unwrap();
            db.app_state_set(CODEGRAPH_POST_RERANK_FLOOR_KEY, bad)
                .unwrap();
            assert_eq!(
                db.get_codegraph_retrieval_floor().unwrap(),
                DEFAULT_CODEGRAPH_RETRIEVAL_FLOOR,
                "retrieval floor row {bad:?} must degrade to the default",
            );
            assert_eq!(
                db.get_codegraph_post_rerank_floor().unwrap(),
                DEFAULT_CODEGRAPH_POST_RERANK_FLOOR,
                "post-rerank floor row {bad:?} must degrade to the default",
            );
        }
        // Boundary values remain accepted (inclusive range).
        db.app_state_set(CODEGRAPH_RETRIEVAL_FLOOR_KEY, "0.0")
            .unwrap();
        db.app_state_set(CODEGRAPH_POST_RERANK_FLOOR_KEY, "1.0")
            .unwrap();
        assert_eq!(db.get_codegraph_retrieval_floor().unwrap(), 0.0);
        assert_eq!(db.get_codegraph_post_rerank_floor().unwrap(), 1.0);
    }

    // ─── v0.2.77 5c task 3: update-all parallel cap reader ───────────────

    #[test]
    fn update_all_max_parallel_defaults_when_unset() {
        // Leave-alone: no row → the compiled-in conservative default (2).
        let db = Db::open_in_memory().expect("in-memory db");
        assert_eq!(
            db.get_update_all_max_parallel(),
            DEFAULT_UPDATE_ALL_MAX_PARALLEL
        );
    }

    #[test]
    fn update_all_max_parallel_reads_seeded_value() {
        // Act: install.py seeded a value → the reader returns it verbatim.
        let db = Db::open_in_memory().expect("in-memory db");
        db.app_state_set(UPDATE_ALL_MAX_PARALLEL_KEY, "4").unwrap();
        assert_eq!(db.get_update_all_max_parallel(), 4);
    }

    #[test]
    fn update_all_max_parallel_soft_fails_on_garbage_and_out_of_range() {
        let db = Db::open_in_memory().expect("in-memory db");
        for bad in ["not-a-number", "0", "-3", "65", "9999", "1.5", ""] {
            db.app_state_set(UPDATE_ALL_MAX_PARALLEL_KEY, bad).unwrap();
            assert_eq!(
                db.get_update_all_max_parallel(),
                DEFAULT_UPDATE_ALL_MAX_PARALLEL,
                "row {bad:?} must degrade to the default",
            );
        }
        // Boundary values inside 1..=64 are accepted.
        db.app_state_set(UPDATE_ALL_MAX_PARALLEL_KEY, "1").unwrap();
        assert_eq!(db.get_update_all_max_parallel(), 1);
        db.app_state_set(UPDATE_ALL_MAX_PARALLEL_KEY, "64").unwrap();
        assert_eq!(db.get_update_all_max_parallel(), 64);
    }
}
