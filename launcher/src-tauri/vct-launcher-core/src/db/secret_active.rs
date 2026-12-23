//! Per-secret active flag — Storage A in the Bug 3 follow-up to PR #60.
//!
//! Secrets live in the OS keychain (see `crate::secrets`). This DB table
//! holds whether a registered secret is currently ACTIVE (readers may
//! receive its value) or INACTIVE (the value stays in the keychain so a
//! later one-click reactivation works without re-entry, but readers are
//! gated as if the secret were not set).
//!
//! Read-time gate is enforced in `commands/secrets_cmd.rs::get_secret_status_v2`
//! and `get_secret_preview`. Both consult `is_active(...)` BEFORE
//! returning data — never trust the keychain alone.
//!
//! Default semantics: a secret with NO row in this table is ACTIVE. The
//! first `set_secret_v2` for a key writes `active=1` explicitly. `Unset`
//! writes `active=0`. `Reactivate` writes `active=1`. `Remove` deletes
//! the row.

use rusqlite::{params, Connection};

use super::Db;

/// Sentinel row that means "applies to every requester unless a more
/// specific (scope, project_id, module_id, key, requester) row overrides
/// it." Migration 009 backfills shared / global rows with this sentinel
/// so the legacy single-row API keeps working.
pub const REQUESTER_ANY: &str = "*";

/// Default-on-new-project rule: for a given owning scope + project_id,
/// what's the canonical requester column when the legacy single-row API
/// is called?
///
/// - `shared` / `global`: `*` sentinel — one row covers all requesters.
/// - `per_project`: literal owner project_id — only the owner sees by
///   default; other projects need a row in `secret_grants`.
///
/// Used by the legacy `is_secret_active` / `mark_secret_*` /
/// `forget_secret_active_state` functions which only reason about the
/// canonical row. The new `*_for_requester` siblings let callers
/// address other rows (e.g. shared secrets paused per-project).
fn canonical_requester<'a>(scope: &str, owner_project_id: &'a str) -> &'a str {
    match scope {
        "shared" | "global" => REQUESTER_ANY,
        _ => owner_project_id,
    }
}

impl Db {
    // ──────────────────────────────────────────────────────────────────
    // Legacy single-row API.
    //
    // These functions operate on the canonical row for a secret —
    // `requester_project_id = canonical_requester(scope, project_id)`.
    // They preserve the pre-migration-009 contract: one row per secret,
    // shared with no per-requester pause discrimination. Use the
    // `*_for_requester` siblings below for per-(secret × requester)
    // operations.
    // ──────────────────────────────────────────────────────────────────

    /// Read the active flag for a secret on its canonical row. Returns
    /// `true` when no row exists (default-active for any secret that
    /// pre-existed migration 007 or was just registered).
    pub fn is_secret_active(
        &self,
        scope: &str,
        project_id: &str,
        module_id: &str,
        key: &str,
    ) -> Result<bool, String> {
        let requester = canonical_requester(scope, project_id);
        self.is_secret_active_for_requester(scope, project_id, module_id, key, requester)
    }

    /// Mark a secret active on its canonical row. Idempotent.
    pub fn mark_secret_active(
        &self,
        scope: &str,
        project_id: &str,
        module_id: &str,
        key: &str,
    ) -> Result<(), String> {
        let requester = canonical_requester(scope, project_id).to_string();
        self.mark_secret_active_for_requester(scope, project_id, module_id, key, &requester)
    }

    /// Mark a secret inactive on its canonical row. The keychain value
    /// is NOT touched — that is the whole point of Lifecycle B (Bug 3
    /// fix). After this call, the public read API (`get_secret_status_v2`,
    /// `get_secret_preview`) MUST refuse to surface the value.
    pub fn mark_secret_inactive(
        &self,
        scope: &str,
        project_id: &str,
        module_id: &str,
        key: &str,
    ) -> Result<(), String> {
        let requester = canonical_requester(scope, project_id).to_string();
        self.mark_secret_inactive_for_requester(scope, project_id, module_id, key, &requester)
    }

    /// Drop EVERY active-state row for this secret (canonical + any
    /// per-requester opt-out rows). Used by Remove — the entry no longer
    /// exists, so all metadata for it is stale. Idempotent.
    pub fn forget_secret_active_state(
        &self,
        scope: &str,
        project_id: &str,
        module_id: &str,
        key: &str,
    ) -> Result<(), String> {
        let guard = self.lock();
        guard
            .execute(
                "DELETE FROM secret_active_state
                  WHERE scope = ?1 AND project_id = ?2 AND module_id = ?3 AND key = ?4",
                params![scope, project_id, module_id, key],
            )
            .map_err(|e| format!("forget_secret_active_state: {}", e))?;
        Ok(())
    }

    // ──────────────────────────────────────────────────────────────────
    // Per-(secret × requester) API (added 0.2.1, migration 009).
    //
    // Lookup contract:
    //   1. Look up the literal (scope, project_id, module_id, key,
    //      requester_project_id=requester) row first.
    //   2. If absent, fall back to the (..., requester=`*`) row.
    //   3. If neither row exists, default-active (matches the legacy
    //      contract for absent rows).
    //
    // Write contract: each function targets exactly the literal
    // requester row passed in. To pause a shared secret for project B
    // while leaving it active for everyone else, call
    // `mark_secret_inactive_for_requester(scope='shared',
    //                                     project_id='_user_shared_',
    //                                     module_id, key,
    //                                     requester='B')`.
    // The `*` row is left alone, so other projects keep seeing the
    // secret.
    // ──────────────────────────────────────────────────────────────────

    /// Read the active flag for `(secret × requester)`. Two-step lookup:
    /// the literal-requester row first, the `*` sentinel as fallback,
    /// default-active when neither exists.
    ///
    /// Three-way read semantics (v0.2.75 P2 — MUST MATCH the file-read
    /// sibling `read_is_active_for_requester_from_db_file` below):
    ///   * row found              → `Ok(active != 0)`
    ///   * no row (either step)   → `Ok(true)` (default-ACTIVE)
    ///   * query/DB error         → `Err(_)` (NO OPINION — never coerced
    ///     to default-ACTIVE)
    ///
    /// Pre-fix this used `.ok()` which collapsed a DB error (locked file,
    /// dropped/corrupted table) into the no-row arm and fell through to
    /// default-ACTIVE — a paused secret could be SERVED whenever the
    /// active-state table was unreadable. Errors now propagate so the
    /// combine sites (`is_secret_active_cross_launcher*`) can treat them
    /// conservatively (deny — an error side must not over-serve).
    pub fn is_secret_active_for_requester(
        &self,
        scope: &str,
        project_id: &str,
        module_id: &str,
        key: &str,
        requester_project_id: &str,
    ) -> Result<bool, String> {
        let guard = self.lock();

        // Step 1: literal-requester row.
        let specific: rusqlite::Result<i64> = guard.query_row(
            "SELECT active FROM secret_active_state
              WHERE scope = ?1 AND project_id = ?2 AND module_id = ?3
                AND key = ?4 AND requester_project_id = ?5",
            params![scope, project_id, module_id, key, requester_project_id],
            |r| r.get(0),
        );
        match specific {
            Ok(v) => return Ok(v != 0),
            Err(rusqlite::Error::QueryReturnedNoRows) => {}
            Err(e) => {
                return Err(format!("is_secret_active_for_requester: {}", e));
            }
        }

        // Step 2: `*` sentinel fallback. Skip when the requester WAS
        // already `*` — we'd just be re-reading the same row.
        if requester_project_id != REQUESTER_ANY {
            let fallback: rusqlite::Result<i64> = guard.query_row(
                "SELECT active FROM secret_active_state
                  WHERE scope = ?1 AND project_id = ?2 AND module_id = ?3
                    AND key = ?4 AND requester_project_id = ?5",
                params![scope, project_id, module_id, key, REQUESTER_ANY],
                |r| r.get(0),
            );
            match fallback {
                Ok(v) => return Ok(v != 0),
                Err(rusqlite::Error::QueryReturnedNoRows) => {}
                Err(e) => {
                    return Err(format!("is_secret_active_for_requester: {}", e));
                }
            }
        }

        // Step 3: default-active.
        Ok(true)
    }

    /// Mark a secret active for a specific requester. Idempotent.
    pub fn mark_secret_active_for_requester(
        &self,
        scope: &str,
        project_id: &str,
        module_id: &str,
        key: &str,
        requester_project_id: &str,
    ) -> Result<(), String> {
        let now = chrono::Utc::now().timestamp_millis();
        let guard = self.lock();
        guard
            .execute(
                "INSERT INTO secret_active_state
                    (scope, project_id, module_id, key, requester_project_id, active, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, 1, ?6)
                 ON CONFLICT(scope, project_id, module_id, key, requester_project_id)
                 DO UPDATE SET active = 1, updated_at = excluded.updated_at",
                params![scope, project_id, module_id, key, requester_project_id, now],
            )
            .map_err(|e| format!("mark_secret_active_for_requester: {}", e))?;
        Ok(())
    }

    /// Mark a secret inactive for a specific requester. Idempotent.
    pub fn mark_secret_inactive_for_requester(
        &self,
        scope: &str,
        project_id: &str,
        module_id: &str,
        key: &str,
        requester_project_id: &str,
    ) -> Result<(), String> {
        let now = chrono::Utc::now().timestamp_millis();
        let guard = self.lock();
        guard
            .execute(
                "INSERT INTO secret_active_state
                    (scope, project_id, module_id, key, requester_project_id, active, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, 0, ?6)
                 ON CONFLICT(scope, project_id, module_id, key, requester_project_id)
                 DO UPDATE SET active = 0, updated_at = excluded.updated_at",
                params![scope, project_id, module_id, key, requester_project_id, now],
            )
            .map_err(|e| format!("mark_secret_inactive_for_requester: {}", e))?;
        Ok(())
    }

    /// Drop the active-state row for a single (secret × requester).
    /// After this call the legacy fallback path takes over (the `*`
    /// row, or default-active if no `*` row exists). Used when a
    /// project explicitly "resets to default" its opt-out toggle for
    /// a shared/granted secret. Idempotent.
    pub fn forget_secret_active_state_for_requester(
        &self,
        scope: &str,
        project_id: &str,
        module_id: &str,
        key: &str,
        requester_project_id: &str,
    ) -> Result<(), String> {
        let guard = self.lock();
        guard
            .execute(
                "DELETE FROM secret_active_state
                  WHERE scope = ?1 AND project_id = ?2 AND module_id = ?3
                    AND key = ?4 AND requester_project_id = ?5",
                params![scope, project_id, module_id, key, requester_project_id],
            )
            .map_err(|e| format!("forget_secret_active_state_for_requester: {}", e))?;
        Ok(())
    }

    /// Subagent G (2026-05-08): drop every `secret_active_state` row
    /// for `project_id`'s user-bucket. Used by `delete_project_v2` to
    /// clean up the metadata after a project is unregistered so that a
    /// future re-register with the same project_id starts from a
    /// pristine state (no ghost active-flag rows pinning a value the
    /// keychain may no longer hold).
    ///
    /// The keychain entries themselves are NOT touched here — that
    /// remains the user's call via the SecretsPanel "Remove" action
    /// before unregister, OR it can be done separately via the OS
    /// keychain UI. Mass-deleting keychain entries on unregister would
    /// be a worse default than leaving them, since rotating them
    /// outside the launcher GUI is a normal flow and we don't want to
    /// torch user secrets unannounced.
    ///
    /// Returns the count of rows actually removed (mostly informational
    /// for the unregister report; the surgical-strip step above already
    /// reported the env-surface side of the cleanup).
    pub fn forget_user_secret_state_for_project(&self, project_id: &str) -> Result<usize, String> {
        let guard = self.lock();
        let n = guard
            .execute(
                "DELETE FROM secret_active_state
                  WHERE scope = 'per_project' AND project_id = ?1 AND module_id = 'user'",
                params![project_id],
            )
            .map_err(|e| format!("forget_user_secret_state_for_project: {}", e))?;
        Ok(n)
    }

    /// Subagent G (2026-05-08): enumerate the KEY names for every per-
    /// project user-bucket secret the launcher has ever observed for
    /// `project_id` — regardless of active flag.
    ///
    /// Used by:
    ///
    ///   * the unregister strip (`projects_v2::delete_project_v2` →
    ///     `surgically_strip_user_secret_keys`): every returned KEY name is
    ///     stripped from `.env`, `.claude/env` and the two JSON env
    ///     surfaces, so a key a pre-v0.2.73 writer once emitted cannot
    ///     survive the unregister;
    ///   * the SecretsPanel key list (`secrets_cmd::list_user_secret_keys_impl`).
    ///
    /// There is no EMIT use any more: VCO writes no secret VALUE into a
    /// project since v0.2.73 (the Rust env writer that once did, and its
    /// `build_user_secret_pairs`, were retired in v0.2.97).
    ///
    /// Scope filter is hardcoded to `('per_project', project_id, 'user')`.
    /// We do NOT enumerate the `licensing` bucket or any other module-
    /// owned secret here — those flow through manifests and the hub
    /// `project_env` resolver. Shared / global secrets are also excluded:
    /// they're a separate write-target (out of scope for Subagent G — the
    /// per-project env-file writer should never enumerate them, since
    /// emitting a global key into a project's env surface would multiply
    /// the same value across every registered project's `.claude/env`
    /// without the user opting in).
    ///
    /// Order: ASCII-sorted by key for deterministic env output (the env
    /// file diff stays readable across re-runs even if rows landed in the
    /// table in arrival order).
    ///
    /// Soft-fail: any DB error returns an empty Vec. Env-file writes must
    /// never block on a metadata-read hiccup.
    pub fn list_user_secret_keys_for_project(&self, project_id: &str) -> Vec<String> {
        let guard = self.lock();
        let mut stmt = match guard.prepare(
            "SELECT key FROM secret_active_state
              WHERE scope = 'per_project' AND project_id = ?1 AND module_id = 'user'
              ORDER BY key ASC",
        ) {
            Ok(s) => s,
            Err(_) => return Vec::new(),
        };
        let rows = match stmt.query_map(params![project_id], |r| r.get::<_, String>(0)) {
            Ok(r) => r,
            Err(_) => return Vec::new(),
        };
        let mut out = Vec::new();
        for row in rows.flatten() {
            out.push(row);
        }
        out
    }

    /// H2 (0.1.7 fork-readiness sweep, 2026-05-08): enumerate the KEY
    /// names for every SHARED-scope user-bucket secret the launcher
    /// has ever observed, regardless of active flag.
    ///
    /// Shared user-bucket entries are written by the SecretsPanel
    /// "Shared (this user)" tab. They live at
    /// `(scope='shared', project_id='_user_shared_', module_id='user')`
    /// — applying to every registered project for this OS user. Pre-H2
    /// these rows existed in the active-flag DB and the keychain but
    /// no consumer enumerated them, so `set_secret_v2` against the
    /// Shared tab was a no-op from the env-surfaces' POV.
    ///
    /// Used by `project_env_settings::resolve_user_secret_state` to
    /// drive both the EMIT and STRIP halves of the env-writer
    /// contract (parallel to the per-project bucket — see the doc on
    /// `list_user_secret_keys_for_project`).
    ///
    /// Order: ASCII-sorted by key for deterministic env output.
    /// Soft-fail: any DB error returns an empty Vec.
    pub fn list_shared_user_secret_keys(&self) -> Vec<String> {
        let guard = self.lock();
        let mut stmt = match guard.prepare(
            "SELECT key FROM secret_active_state
              WHERE scope = 'shared' AND project_id = ?1 AND module_id = 'user'
              ORDER BY key ASC",
        ) {
            Ok(s) => s,
            Err(_) => return Vec::new(),
        };
        let rows =
            match stmt.query_map([crate::secrets::SENTINEL_SHARED], |r| r.get::<_, String>(0)) {
                Ok(r) => r,
                Err(_) => return Vec::new(),
            };
        let mut out = Vec::new();
        for row in rows.flatten() {
            out.push(row);
        }
        out
    }

    /// H2 (0.1.7 fork-readiness sweep, 2026-05-08): enumerate the KEY
    /// names for every GLOBAL-scope user-bucket secret the launcher
    /// has ever observed, regardless of active flag.
    ///
    /// Global user-bucket entries are written by the SecretsPanel
    /// "Global (this machine)" tab. They live at
    /// `(scope='global', project_id='_global_', module_id='user')`
    /// — applying to every registered project across every user on
    /// this machine. Same EMIT/STRIP semantics as the shared list.
    ///
    /// Order: ASCII-sorted. Soft-fail to empty Vec on DB error.
    pub fn list_global_user_secret_keys(&self) -> Vec<String> {
        let guard = self.lock();
        let mut stmt = match guard.prepare(
            "SELECT key FROM secret_active_state
              WHERE scope = 'global' AND project_id = ?1 AND module_id = 'user'
              ORDER BY key ASC",
        ) {
            Ok(s) => s,
            Err(_) => return Vec::new(),
        };
        let rows =
            match stmt.query_map([crate::secrets::SENTINEL_GLOBAL], |r| r.get::<_, String>(0)) {
                Ok(r) => r,
                Err(_) => return Vec::new(),
            };
        let mut out = Vec::new();
        for row in rows.flatten() {
            out.push(row);
        }
        out
    }
}

// ─── Cross-launcher active-state read (PR-3 Commit 4, 2026-05-06) ─────
//
// Bug #5 follow-up — VCT_STATE_DIR isolates `launcher.db` per binary
// (~/.vct/ vs ~/.vct-dev/) but the OS keychain is SHARED across both
// (the keychain service-name prefix is the literal string "vct" — see
// secrets.rs:14 — and the Tauri bundle identifier is the same too).
//
// User-selected resolution (Option γ): keychain values stay shared, BUT
// the hub's `project_env` resolver must check active-state from EVERY
// known launcher's DB. If ANY launcher has explicitly paused the secret,
// the resolver treats it as paused — closing the gap where an unset in
// dev still leaked through prod's hub (and vice versa).
//
// Discovery: walks sibling dirs of the active launcher's state root for
// any `*launcher.db` file. Today that catches `~/.vct/` and `~/.vct-dev/`
// (the only two binaries we ship); a future third launcher binary that
// follows the same `~/.vct-<suffix>/` pattern is picked up automatically.
//
// Soft-fail: an unreadable / non-SQLite / locked sibling DB falls back
// to "no opinion" — i.e. doesn't make the secret look paused. The
// active-flag default ("no row" → active=true) means a launcher that
// has never seen the secret is silent on the question.

use std::path::{Path, PathBuf};

/// Walk the user's home dir for `~/.vct*` siblings. Returns absolute
/// paths to every `launcher.db` found, EXCLUDING the launcher's own
/// state-root (the caller has its own connection for that).
///
/// The home is `paths::user_home_dir` — the ONE Rust home lookup. In a
/// release build that is the OS home, so the walk is the real `~/` exactly
/// as before; in a test it is the test home, which is what keeps the hub's
/// unit suite (this walk runs on every `/projects/{id}/env` request) off
/// the developer's real sibling databases. Never ask the OS for the home
/// here: `tests/state_dir_env_lint.rs` fails it.
///
/// Soft-fail: returns an empty Vec on home-dir resolution errors,
/// directory read errors, etc.
pub fn discover_other_launcher_dbs(own_root: &Path) -> Vec<PathBuf> {
    let Some(home) = crate::paths::user_home_dir() else {
        return Vec::new();
    };
    discover_other_launcher_dbs_in(&home, own_root)
}

/// Implementation detail of `discover_other_launcher_dbs`: walks an
/// arbitrary search root. Factored out so unit tests can target a
/// scratch directory rather than the user's real `~/`.
pub fn discover_other_launcher_dbs_in(search_root: &Path, own_root: &Path) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let Ok(entries) = std::fs::read_dir(search_root) else {
        return out;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if !path.is_dir() {
            continue;
        }
        // Match the `.vct*` naming convention used by both prod and dev
        // (~/.vct, ~/.vct-dev, future ~/.vct-anything).
        let name = match path.file_name().and_then(|s| s.to_str()) {
            Some(n) if n.starts_with(".vct") => n.to_string(),
            _ => continue,
        };
        // Skip the canonical secrets dir (`~/.vct-secrets/`) — it has no
        // launcher.db and the directory walk would needlessly inspect it.
        if name == ".vct-secrets" {
            continue;
        }
        // Skip the active launcher's own root — caller already queries it.
        if path == own_root {
            continue;
        }
        let candidate = path.join("launcher.db");
        if candidate.is_file() {
            out.push(candidate);
        }
    }
    out
}

/// Read `is_secret_active` from a sibling launcher DB at `db_path`.
/// Returns `None` if the DB can't be opened / the table is missing /
/// the read fails — caller should treat None as "no opinion" (don't
/// flip the resolver decision based on a sibling we can't read).
///
/// Returns `Some(true)` if the row says active OR no row exists (the
/// default-active semantic), `Some(false)` only when the sibling has an
/// explicit `active=0` row.
pub fn read_is_active_from_db_file(
    db_path: &Path,
    scope: &str,
    project_id: &str,
    module_id: &str,
    key: &str,
) -> Option<bool> {
    let conn =
        match Connection::open_with_flags(db_path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY) {
            Ok(c) => c,
            Err(_) => return None,
        };
    // Defensive: the sibling DB might be from a launcher built before
    // migration 007 (table absent). Falling back to None rather than
    // erroring lets older launchers coexist with newer ones.
    let row: rusqlite::Result<i64> = conn.query_row(
        "SELECT active FROM secret_active_state
          WHERE scope = ?1 AND project_id = ?2 AND module_id = ?3 AND key = ?4",
        params![scope, project_id, module_id, key],
        |r| r.get(0),
    );
    match row {
        Ok(v) => Some(v != 0),
        Err(rusqlite::Error::QueryReturnedNoRows) => Some(true), // default-active
        Err(_) => None,
    }
}

/// Cross-launcher active-state read used by the hub's secret resolver.
///
/// Decision rule (Option γ):
///   * Active iff EVERY known launcher (the caller's DB + every
///     discovered sibling) reports active.
///   * If ANY launcher reports inactive → return false.
///   * Sibling DBs we can't open / read are skipped (treated as "no
///     opinion") so a transient lock or migration mismatch can't
///     accidentally pause a secret.
///
/// Same defaults as `is_secret_active`: a (scope, project_id, module_id, key)
/// with no row in any DB resolves to TRUE.
pub fn is_secret_active_cross_launcher(
    own_db: &Db,
    scope: &str,
    project_id: &str,
    module_id: &str,
    key: &str,
) -> bool {
    // Own DB first — most common case is "no other launchers exist",
    // and we can short-circuit on a paused entry without paying the
    // sibling-discovery cost.
    //
    // v0.2.75 P2: an own-DB READ ERROR is "no opinion", and at this
    // combine site (the serving boundary) no-opinion must resolve
    // conservatively: DENY. Pre-fix the error was `.unwrap_or(true)`d
    // into ACTIVE, so an unreadable active-state table over-served
    // paused secrets. Sibling errors below stay skip-only (their
    // opinion is auxiliary; the own DB already answered positively).
    let own_active = match own_db.is_secret_active(scope, project_id, module_id, key) {
        Ok(v) => v,
        Err(e) => {
            tracing::error!(
                error = %e,
                "[secret_active] is_secret_active_cross_launcher: own-DB read \
                 failed; refusing to serve (error must not over-serve)"
            );
            return false;
        }
    };
    if !own_active {
        return false;
    }

    // Walk siblings.
    let own_root = crate::paths::vct_root_dir();
    for sibling in discover_other_launcher_dbs(&own_root) {
        match read_is_active_from_db_file(&sibling, scope, project_id, module_id, key) {
            Some(false) => {
                // Explicit pause anywhere → treat as paused.
                return false;
            }
            Some(true) | None => {
                // Active OR no opinion — keep checking.
                continue;
            }
        }
    }
    true
}

/// Read per-(secret × requester) active-flag from a sibling launcher DB.
///
/// Migration-009 schema-compat: a sibling DB may pre-date migration 009
/// (no `requester_project_id` column — five-column PK). We probe the new
/// schema first; if the column is missing we fall back to the legacy
/// four-column query so an older sibling still contributes its opinion.
///
/// Lookup contract mirrors `is_secret_active_for_requester`:
///   1. literal-requester row first
///   2. `*` sentinel row as fallback
///   3. default-active when neither exists
///
/// Returns:
///   * `Some(true)`  — sibling has an active row OR no row (default-active)
///   * `Some(false)` — sibling has an explicit `active=0` row for this
///                     requester (or for `*`, when the requester row is absent)
///   * `None`        — DB unreadable / table missing / non-SQLite file
///
/// Three-way read semantics — MUST MATCH `Db::is_secret_active_for_requester`
/// above: row → its value, no-row → default-ACTIVE, error → NO OPINION
/// (`None` here, `Err` there). Never coerce an error into default-ACTIVE.
pub fn read_is_active_for_requester_from_db_file(
    db_path: &Path,
    scope: &str,
    project_id: &str,
    module_id: &str,
    key: &str,
    requester_project_id: &str,
) -> Option<bool> {
    let conn =
        match Connection::open_with_flags(db_path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY) {
            Ok(c) => c,
            Err(_) => return None,
        };

    // Probe migration-009 column. If absent, the sibling pre-dates the
    // migration; fall back to the legacy single-row query so the
    // sibling still contributes its opinion.
    let has_requester_col = sibling_has_requester_column(&conn);

    if !has_requester_col {
        // Pre-migration-009 sibling: only the canonical row exists.
        // Treat its single `active` value as the answer for any requester
        // — that's the legacy contract.
        let row: rusqlite::Result<i64> = conn.query_row(
            "SELECT active FROM secret_active_state
              WHERE scope = ?1 AND project_id = ?2 AND module_id = ?3 AND key = ?4",
            params![scope, project_id, module_id, key],
            |r| r.get(0),
        );
        return match row {
            Ok(v) => Some(v != 0),
            Err(rusqlite::Error::QueryReturnedNoRows) => Some(true),
            Err(_) => None,
        };
    }

    // Step 1: literal-requester row.
    let specific: rusqlite::Result<i64> = conn.query_row(
        "SELECT active FROM secret_active_state
          WHERE scope = ?1 AND project_id = ?2 AND module_id = ?3
            AND key = ?4 AND requester_project_id = ?5",
        params![scope, project_id, module_id, key, requester_project_id],
        |r| r.get(0),
    );
    match specific {
        Ok(v) => return Some(v != 0),
        Err(rusqlite::Error::QueryReturnedNoRows) => {}
        Err(_) => return None,
    }

    // Step 2: `*` sentinel fallback. Skip if the requester WAS already
    // `*` to avoid re-querying the same row.
    if requester_project_id != REQUESTER_ANY {
        let fallback: rusqlite::Result<i64> = conn.query_row(
            "SELECT active FROM secret_active_state
              WHERE scope = ?1 AND project_id = ?2 AND module_id = ?3
                AND key = ?4 AND requester_project_id = ?5",
            params![scope, project_id, module_id, key, REQUESTER_ANY],
            |r| r.get(0),
        );
        match fallback {
            Ok(v) => return Some(v != 0),
            Err(rusqlite::Error::QueryReturnedNoRows) => {}
            Err(_) => return None,
        }
    }

    // Step 3: default-active.
    Some(true)
}

/// Check whether a sibling DB's `secret_active_state` table has the
/// migration-009 `requester_project_id` column. Returns `false` on any
/// pragma read error so the caller falls back to the legacy query path
/// rather than mis-classifying the sibling.
fn sibling_has_requester_column(conn: &Connection) -> bool {
    let mut stmt = match conn.prepare("PRAGMA table_info(secret_active_state)") {
        Ok(s) => s,
        Err(_) => return false,
    };
    let rows = match stmt.query_map([], |r| r.get::<_, String>(1)) {
        Ok(r) => r,
        Err(_) => return false,
    };
    for row in rows.flatten() {
        if row == "requester_project_id" {
            return true;
        }
    }
    false
}

/// Cross-launcher per-(secret × requester) active read. Same Option γ
/// rule as the legacy `is_secret_active_cross_launcher`: any launcher
/// reporting inactive flips the result.
///
/// Used by the hub's `project_env` resolver in 0.2.1 — every secret-
/// resolution call site passes the consuming project's ID as the
/// requester so a project-specific pause takes effect even when the
/// secret is shared/global.
pub fn is_secret_active_cross_launcher_for_requester(
    own_db: &Db,
    scope: &str,
    project_id: &str,
    module_id: &str,
    key: &str,
    requester_project_id: &str,
) -> bool {
    // Own DB first — short-circuit a pause without paying sibling cost.
    //
    // v0.2.75 P2: own-DB READ ERROR → no opinion → DENY at this combine
    // site (mirrors `is_secret_active_cross_launcher` above — an error
    // side must not over-serve a possibly-paused secret). Siblings we
    // can't read are still skipped: they only ADD pause opinions on top
    // of an own-DB read that succeeded.
    let own_active = match own_db.is_secret_active_for_requester(
        scope,
        project_id,
        module_id,
        key,
        requester_project_id,
    ) {
        Ok(v) => v,
        Err(e) => {
            tracing::error!(
                error = %e,
                "[secret_active] is_secret_active_cross_launcher_for_requester: \
                 own-DB read failed; refusing to serve (error must not over-serve)"
            );
            return false;
        }
    };
    if !own_active {
        return false;
    }

    let own_root = crate::paths::vct_root_dir();
    for sibling in discover_other_launcher_dbs(&own_root) {
        match read_is_active_for_requester_from_db_file(
            &sibling,
            scope,
            project_id,
            module_id,
            key,
            requester_project_id,
        ) {
            Some(false) => return false,
            Some(true) | None => continue,
        }
    }
    true
}

/// v0.2.73 (E-user-secret-404): resolve every ACTIVE user-declared secret
/// `(KEY, VALUE)` pair for a project, honoring a specific REQUESTER's
/// per-(secret × requester) pause state. Used by the hub's
/// `project_env` resolver — the 4th resolution loop that serves
/// GUI/keychain-backed user secrets (pre-fix the hub only resolved
/// installed-module, orchestrator-bundled, and granted secrets, so every
/// user-saved key 404'd `key_not_active` on the sanctioned path).
///
/// Enumeration source is `secret_active_state` via the three bucket
/// enumerators above — NOT `project_secret_refs`: the GUI bridge writes a
/// ref row only for per-project scope (shared/global user keys have ZERO
/// ref rows), and `project_secret_refs.is_set` is display metadata that
/// must never be load-bearing for resolution.
///
/// Bucket table (must match `resolve_user_secret_state` in
/// `launcher/src-tauri/src/commands/project_env_settings.rs`, which drives
/// the env-writer's EMIT/STRIP sets from the same enumerators — keep the
/// scope-string / slot / keychain-scope mapping identical in both):
///
/// | bucket      | scope_str     | slot project_id  | keychain scope                |
/// |-------------|---------------|------------------|-------------------------------|
/// | per-project | `per_project` | `<project_id>`   | `PerProject { project_id }`   |
/// | shared      | `shared`      | `_user_shared_`  | `Shared { "_user_shared_" }`  |
/// | global      | `global`      | `_global_`       | `Global`                      |
///
/// Semantics:
///   * Bucket order per_project → shared → global, first-wins on key
///     collisions (matches the SecretsPanel read-time resolution).
///   * Each key is gated on
///     `is_secret_active_cross_launcher_for_requester(..., "user", key,
///     requester_project_id)` — per-project rows carry a literal requester
///     id, shared/global rows carry the `*` sentinel; a shared/global key
///     paused for THIS requester does NOT resolve.
///   * Values come from the OS keychain (`crate::secrets::get`); missing
///     or whitespace-only values are skipped (matches the hub bundled
///     loop's `!val.trim().is_empty()` discipline) — file-store-only keys
///     correctly stay unresolved here and fall to the resolvers' tier 2.
///   * Soft-fail: DB/keychain hiccups skip the key, never error.
///
/// Never logs or returns anything beyond the (key, value) pairs — callers
/// own the transport (the hub serves them over the bearer-token socket;
/// no file write anywhere).
pub fn resolve_active_user_secret_pairs_for_requester(
    own_db: &Db,
    project_id: &str,
    requester_project_id: &str,
) -> Vec<(String, String)> {
    // Back-compat wrapper: existing callers (tests + any Interactive caller)
    // ignore the degradation signal. The hub uses the `_with_degraded` twin.
    resolve_active_user_secret_pairs_for_requester_with_degraded(
        own_db,
        project_id,
        requester_project_id,
    )
    .0
}

/// Same as [`resolve_active_user_secret_pairs_for_requester`] but also returns
/// a `keychain_degraded` flag: `true` when a NON-lock keychain error was hit
/// while reading any key (so the caller can surface an honest degraded state
/// rather than silently omitting the key). Reads run in `Background` context —
/// this helper serves the hub `/env` resolution, never a user click.
///
/// v0.2.82 (WP-4a): the keychain read used to be `if let Ok(Some(val))`, which
/// swallowed a LOCKED / errored store as an ordinary miss (a silent downgrade).
/// The hub now probes lock state once per request BEFORE calling this, so a
/// locked store never reaches here; a per-key `Err` that DOES slip through
/// (transient daemon error mid-request) flips the degraded flag.
pub fn resolve_active_user_secret_pairs_for_requester_with_degraded(
    own_db: &Db,
    project_id: &str,
    requester_project_id: &str,
) -> (Vec<(String, String)>, bool) {
    resolve_active_user_secret_pairs_for_requester_with_degraded_for_key(
        own_db,
        project_id,
        requester_project_id,
        None,
    )
}

/// v0.2.102: [`resolve_active_user_secret_pairs_for_requester_with_degraded`]
/// restricted to ONE key name when `only_key` is `Some` — the hub's `?key=`
/// lookup reads that key's buckets only instead of every user secret. Bucket
/// order, gating and first-wins are identical; only the enumeration is
/// filtered (`None` = every key, the historical behaviour).
pub fn resolve_active_user_secret_pairs_for_requester_with_degraded_for_key(
    own_db: &Db,
    project_id: &str,
    requester_project_id: &str,
    only_key: Option<&str>,
) -> (Vec<(String, String)>, bool) {
    fn resolve_one_bucket(
        own_db: &Db,
        keys: &[String],
        scope_str: &str,
        slot_project_id: &str,
        requester_project_id: &str,
        out: &mut Vec<(String, String)>,
        degraded: &mut bool,
    ) {
        for key in keys {
            // First-bucket-wins on collisions.
            if out.iter().any(|(k, _)| k == key) {
                continue;
            }
            let active = is_secret_active_cross_launcher_for_requester(
                own_db,
                scope_str,
                slot_project_id,
                "user",
                key,
                requester_project_id,
            );
            if !active {
                continue;
            }
            let scope = match scope_str {
                "global" => crate::secrets::SecretScope::Global,
                "shared" => crate::secrets::SecretScope::Shared {
                    project_id: slot_project_id,
                },
                _ => crate::secrets::SecretScope::PerProject {
                    project_id: slot_project_id,
                },
            };
            match crate::secrets::get_with_context(
                scope,
                "user",
                key,
                crate::secrets::CallContext::Background,
            ) {
                Ok(Some(val)) => {
                    if !val.trim().is_empty() {
                        out.push((key.clone(), val));
                    }
                }
                Ok(None) => {}
                Err(e) => {
                    // Never silently omit: a real keychain error marks the
                    // whole resolution degraded so the hub surfaces it.
                    tracing::warn!(
                        key = ?key,
                        scope = %scope_str,
                        error = %e,
                        "[vct-secrets] keychain read failed for user secret — \
                         resolution marked degraded"
                    );
                    *degraded = true;
                }
            }
        }
    }

    let keep = |keys: Vec<String>| -> Vec<String> {
        match only_key {
            Some(want) => keys.into_iter().filter(|k| k == want).collect(),
            None => keys,
        }
    };
    let per_project_keys = keep(own_db.list_user_secret_keys_for_project(project_id));
    let shared_keys = keep(own_db.list_shared_user_secret_keys());
    let global_keys = keep(own_db.list_global_user_secret_keys());

    let mut out: Vec<(String, String)> =
        Vec::with_capacity(per_project_keys.len() + shared_keys.len() + global_keys.len());
    let mut degraded = false;
    resolve_one_bucket(
        own_db,
        &per_project_keys,
        "per_project",
        project_id,
        requester_project_id,
        &mut out,
        &mut degraded,
    );
    // GAP-2 (2026-07-14): the requester project can bulk opt out of ALL
    // user-shared secrets via the `shared_secrets_read_disabled` gate
    // (mirror of the shared-KG read gate). When set, the shared bucket is
    // omitted entirely for this requester — per-key pause still covers
    // individual keys, and per_project / global buckets are untouched
    // (global is machine-wide with distinct semantics). Gating on the
    // REQUESTER (not `project_id`) matches the per-requester pause model.
    if !crate::db::secret_scope_policy::shared_secrets_read_disabled(own_db, requester_project_id) {
        resolve_one_bucket(
            own_db,
            &shared_keys,
            "shared",
            crate::secrets::SENTINEL_SHARED,
            requester_project_id,
            &mut out,
            &mut degraded,
        );
    }
    resolve_one_bucket(
        own_db,
        &global_keys,
        "global",
        crate::secrets::SENTINEL_GLOBAL,
        requester_project_id,
        &mut out,
        &mut degraded,
    );
    (out, degraded)
}

/// v0.2.101 (Q7 / audit P3-1): does `key` EXIST in one of the requester's
/// user-declared buckets yet resolve as INACTIVE for `requester_project_id`?
///
/// This is the "paused vs absent" discriminator the hub's keyed `/env` miss
/// branch calls so it can answer `key_paused` instead of `key_not_active`.
/// Bucket table and order MUST MATCH
/// [`resolve_active_user_secret_pairs_for_requester_with_degraded`]:
/// per_project → shared → global, first bucket CONTAINING the key decides
/// (the same shadowing rule resolution uses), each gated on
/// [`is_secret_active_cross_launcher_for_requester`] so the classification
/// agrees with what resolution would actually serve (sibling launchers'
/// pause opinions included; an own-DB read error denies, exactly like the
/// serving gate).
///
/// Semantics:
///   * key declared in a bucket AND inactive for this requester → `true`
///     (the flag is the ONLY reason it did not resolve — an active key with
///     an empty/missing keychain value is NOT paused, and returns `false`
///     so the hub keeps the honest `key_not_active` "nothing servable").
///   * first-bucket-wins shadowing, exactly as resolution serves it: the
///     FIRST bucket that declares the key decides, even when a later
///     bucket also declares it (review N1) — so a key declared ACTIVE in
///     per_project and PAUSED in shared answers "not paused" (resuming the
///     shared copy would still be shadowed by the per-project one).
///   * GAP-2 mirror: when the requester set `shared_secrets_read_disabled`,
///     the shared bucket is not consulted at all — a policy-wide opt-out is
///     not a pause, and the miss must keep the historical classification.
///     per_project and global are ALWAYS consulted (review B1: the global
///     leg must run in the default, shared-enabled case too, matching
///     `resolve_active_user_secret_pairs_for_requester_with_degraded`,
///     which consults global unconditionally).
///   * key declared nowhere → `false` (genuinely absent / not granted).
///
/// Privacy: only the REQUESTER's own buckets are enumerated — never another
/// project's per-project bucket (a key merely granted, or not even that,
/// stays `key_not_active`) — and the answer is a bare boolean: no value, no
/// scope, no keychain read ever happens here.
pub fn user_secret_paused_for_requester(
    own_db: &Db,
    project_id: &str,
    requester_project_id: &str,
    key: &str,
) -> bool {
    /// `None` — the bucket does not declare the key; the walk continues.
    /// `Some(paused)` — the bucket declares the key, so IT decides (the
    /// first-bucket-wins rule above).
    fn bucket_decision(
        own_db: &Db,
        declared: &[String],
        key: &str,
        scope_str: &str,
        slot_project_id: &str,
        requester_project_id: &str,
    ) -> Option<bool> {
        if !declared.iter().any(|k| k == key) {
            return None;
        }
        Some(!is_secret_active_cross_launcher_for_requester(
            own_db,
            scope_str,
            slot_project_id,
            "user",
            key,
            requester_project_id,
        ))
    }

    if let Some(paused) = bucket_decision(
        own_db,
        &own_db.list_user_secret_keys_for_project(project_id),
        key,
        "per_project",
        project_id,
        requester_project_id,
    ) {
        return paused;
    }
    if !crate::db::secret_scope_policy::shared_secrets_read_disabled(own_db, requester_project_id) {
        if let Some(paused) = bucket_decision(
            own_db,
            &own_db.list_shared_user_secret_keys(),
            key,
            "shared",
            crate::secrets::SENTINEL_SHARED,
            requester_project_id,
        ) {
            return paused;
        }
    }
    bucket_decision(
        own_db,
        &own_db.list_global_user_secret_keys(),
        key,
        "global",
        crate::secrets::SENTINEL_GLOBAL,
        requester_project_id,
    )
    .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_is_active_when_no_row() {
        let db = Db::open_in_memory().unwrap();
        assert!(db.is_secret_active("global", "_global_", "u", "K").unwrap());
    }

    #[test]
    fn mark_inactive_then_reactivate_roundtrip() {
        let db = Db::open_in_memory().unwrap();
        db.mark_secret_inactive("global", "_global_", "u", "K")
            .unwrap();
        assert!(!db.is_secret_active("global", "_global_", "u", "K").unwrap());
        db.mark_secret_active("global", "_global_", "u", "K")
            .unwrap();
        assert!(db.is_secret_active("global", "_global_", "u", "K").unwrap());
    }

    #[test]
    fn forget_resets_to_default() {
        let db = Db::open_in_memory().unwrap();
        db.mark_secret_inactive("global", "_global_", "u", "K")
            .unwrap();
        db.forget_secret_active_state("global", "_global_", "u", "K")
            .unwrap();
        // After forget, default-active applies again.
        assert!(db.is_secret_active("global", "_global_", "u", "K").unwrap());
    }

    /// Subagent G (2026-05-08): the env-writer enumeration helper must
    /// return EVERY key in the per-project user bucket regardless of
    /// active flag — both the active emit-set AND the inactive strip-set
    /// land here so the writer can drive both decisions from one call.
    /// Other scopes (`shared`, `global`) and other module buckets
    /// (`licensing`, future modules) MUST be filtered out: they have
    /// different env-surface semantics and shouldn't bleed into a
    /// project's auto-emitted user-secret list.
    #[test]
    fn list_user_secret_keys_returns_active_and_inactive_for_user_bucket_only() {
        let db = Db::open_in_memory().unwrap();
        // Active per-project user-bucket entry.
        db.mark_secret_active("per_project", "p1", "user", "MY_PROJECT_KEY")
            .unwrap();
        // Inactive per-project user-bucket entry — must still be enumerated.
        db.mark_secret_inactive("per_project", "p1", "user", "PAUSED_KEY")
            .unwrap();
        // Different project — must NOT bleed in.
        db.mark_secret_active("per_project", "p2", "user", "OTHER_PROJECT_KEY")
            .unwrap();
        // Different module bucket on the same project — out of scope.
        db.mark_secret_active("per_project", "p1", "licensing", "VIBECODED_LICENSE_KEY")
            .unwrap();
        // Shared / global scopes — filtered out (would multiply across projects).
        db.mark_secret_active("shared", "_user_shared_", "user", "SHARED_KEY")
            .unwrap();
        db.mark_secret_active("global", "_global_", "user", "GLOBAL_KEY")
            .unwrap();

        let keys = db.list_user_secret_keys_for_project("p1");
        assert_eq!(
            keys,
            vec!["MY_PROJECT_KEY".to_string(), "PAUSED_KEY".to_string()]
        );
        let other = db.list_user_secret_keys_for_project("p2");
        assert_eq!(other, vec!["OTHER_PROJECT_KEY".to_string()]);
        let none = db.list_user_secret_keys_for_project("p_nonexistent");
        assert!(none.is_empty());
    }

    /// v0.2.101 (Q7): `user_secret_paused_for_requester` — the paused-vs-
    /// absent discriminator the hub's keyed `/env` miss branch calls.
    #[test]
    fn user_secret_paused_for_requester_distinguishes_paused_from_absent() {
        let db = Db::open_in_memory().unwrap();
        // Declared per-project key, paused for its own requester → paused.
        db.mark_secret_inactive_for_requester("per_project", "p1", "user", "K", "p1")
            .unwrap();
        assert!(user_secret_paused_for_requester(&db, "p1", "p1", "K"));
        // Never declared → not paused (genuinely absent).
        assert!(!user_secret_paused_for_requester(
            &db,
            "p1",
            "p1",
            "NEVER_DECLARED"
        ));
        // Declared and ACTIVE (an empty keychain value, not a pause) → not
        // paused — the hub keeps the honest key_not_active.
        db.mark_secret_active("per_project", "p1", "user", "ACTIVE_KEY")
            .unwrap();
        assert!(!user_secret_paused_for_requester(
            &db,
            "p1",
            "p1",
            "ACTIVE_KEY"
        ));
    }

    /// v0.2.101 (Q7): a SHARED key paused for ONE requester is paused for
    /// that requester only — the per-(secret × requester) contract.
    #[test]
    fn user_secret_paused_for_requester_honours_per_requester_shared_pause() {
        let db = Db::open_in_memory().unwrap();
        db.mark_secret_active("shared", "_user_shared_", "user", "SHARED_K")
            .unwrap();
        db.mark_secret_inactive_for_requester("shared", "_user_shared_", "user", "SHARED_K", "pB")
            .unwrap();
        assert!(user_secret_paused_for_requester(
            &db, "pB", "pB", "SHARED_K"
        ));
        assert!(!user_secret_paused_for_requester(
            &db, "pA", "pA", "SHARED_K"
        ));
    }

    /// v0.2.101 (Q7): another project's per-project key is invisible here —
    /// no existence leak across the project boundary.
    #[test]
    fn user_secret_paused_for_requester_never_sees_another_projects_bucket() {
        let db = Db::open_in_memory().unwrap();
        db.mark_secret_inactive_for_requester("per_project", "pOther", "user", "K", "pOther")
            .unwrap();
        assert!(!user_secret_paused_for_requester(&db, "p1", "p1", "K"));
    }

    /// v0.2.101 (Q7, review B1): the GLOBAL user bucket (SecretsPanel
    /// "Global (this machine)") is consulted in the DEFAULT case too —
    /// shared reads enabled must not shadow the global leg. A global key
    /// paused for this requester classifies as paused.
    #[test]
    fn user_secret_paused_for_requester_consults_the_global_bucket_by_default() {
        let db = Db::open_in_memory().unwrap();
        db.mark_secret_active("global", "_global_", "user", "GLOBAL_K")
            .unwrap();
        db.mark_secret_inactive_for_requester("global", "_global_", "user", "GLOBAL_K", "p1")
            .unwrap();
        // Shared reads ENABLED (the default — no policy row) and the key is
        // not declared in shared: the walk must fall through to global.
        assert!(user_secret_paused_for_requester(
            &db, "p1", "p1", "GLOBAL_K"
        ));
        // And for a requester it was NOT paused for, global says active.
        assert!(!user_secret_paused_for_requester(
            &db, "p2", "p2", "GLOBAL_K"
        ));
    }

    /// v0.2.101 (Q7, review N1): first-bucket-wins shadowing, matching the
    /// serving resolution — the first bucket CONTAINING the key decides,
    /// even when a later bucket holds a pause.
    #[test]
    fn user_secret_paused_for_requester_first_declared_bucket_decides() {
        let db = Db::open_in_memory().unwrap();
        // per_project declares the key (active — e.g. an empty keychain
        // value), shared ALSO declares it paused: per_project decides →
        // NOT paused (resuming the shared copy would still be shadowed).
        db.mark_secret_active("per_project", "p1", "user", "SHADOWED_K")
            .unwrap();
        db.mark_secret_inactive_for_requester(
            "shared",
            "_user_shared_",
            "user",
            "SHADOWED_K",
            "p1",
        )
        .unwrap();
        assert!(!user_secret_paused_for_requester(
            &db,
            "p1",
            "p1",
            "SHADOWED_K"
        ));
        // Mirror: shared declares it ACTIVE, global declares it PAUSED —
        // shared decides → not paused.
        db.mark_secret_active("shared", "_user_shared_", "user", "SHADOW_BY_SHARED")
            .unwrap();
        db.mark_secret_inactive_for_requester(
            "global",
            "_global_",
            "user",
            "SHADOW_BY_SHARED",
            "p1",
        )
        .unwrap();
        assert!(!user_secret_paused_for_requester(
            &db,
            "p1",
            "p1",
            "SHADOW_BY_SHARED"
        ));
    }

    /// Order invariant: keys come back ASCII-sorted so env-surface diffs
    /// stay stable across re-runs regardless of insert order.
    #[test]
    fn list_user_secret_keys_is_ascii_sorted() {
        let db = Db::open_in_memory().unwrap();
        for k in ["ZED_KEY", "ALPHA_KEY", "MID_KEY"] {
            db.mark_secret_active("per_project", "p1", "user", k)
                .unwrap();
        }
        let keys = db.list_user_secret_keys_for_project("p1");
        assert_eq!(
            keys,
            vec![
                "ALPHA_KEY".to_string(),
                "MID_KEY".to_string(),
                "ZED_KEY".to_string()
            ]
        );
    }

    /// H2 (2026-05-08): the shared user-bucket enumerator returns every
    /// key in `(scope='shared', project_id='_user_shared_', module_id='user')`
    /// regardless of active flag, AND filters out everything else
    /// (per-project rows, global rows, module-owned shared rows).
    /// Without this filter the env-writer would multiply non-shared
    /// keys across every project's surfaces.
    #[test]
    fn list_shared_user_secret_keys_filters_to_user_shared_bucket_only() {
        let db = Db::open_in_memory().unwrap();
        // In-bucket: should be returned.
        db.mark_secret_active("shared", "_user_shared_", "user", "OPENAI_API_KEY")
            .unwrap();
        db.mark_secret_inactive("shared", "_user_shared_", "user", "PAUSED_SHARED_KEY")
            .unwrap();
        // Out-of-bucket: per-project, must be excluded.
        db.mark_secret_active("per_project", "p1", "user", "PER_PROJECT_KEY")
            .unwrap();
        // Out-of-bucket: legacy shared with real project_id, must be excluded.
        db.mark_secret_active("shared", "real-uuid-1234", "user", "LEGACY_SHARED_KEY")
            .unwrap();
        // Out-of-bucket: shared but module-owned, not user-bucket.
        db.mark_secret_active("shared", "_user_shared_", "installer", "github_pat")
            .unwrap();
        // Out-of-bucket: global, returned by the sibling enumerator.
        db.mark_secret_active("global", "_global_", "user", "GLOBAL_KEY")
            .unwrap();

        let keys = db.list_shared_user_secret_keys();
        assert_eq!(
            keys,
            vec![
                "OPENAI_API_KEY".to_string(),
                "PAUSED_SHARED_KEY".to_string(),
            ]
        );
    }

    /// H2 (2026-05-08): the global user-bucket enumerator is symmetric
    /// to the shared one. Same filter contract: in-bucket only, both
    /// active and inactive rows enumerated, ASCII-sorted output.
    #[test]
    fn list_global_user_secret_keys_filters_to_global_user_bucket_only() {
        let db = Db::open_in_memory().unwrap();
        // In-bucket: returned.
        db.mark_secret_active("global", "_global_", "user", "MACHINE_KEY_1")
            .unwrap();
        db.mark_secret_inactive("global", "_global_", "user", "PAUSED_GLOBAL_KEY")
            .unwrap();
        // Out-of-bucket: legacy module-owned global.
        db.mark_secret_active("global", "_global_", "licensing", "VIBECODED_LICENSE_KEY")
            .unwrap();
        // Out-of-bucket: shared / per-project user-bucket entries.
        db.mark_secret_active("shared", "_user_shared_", "user", "SHARED_KEY")
            .unwrap();
        db.mark_secret_active("per_project", "p1", "user", "PER_PROJ_KEY")
            .unwrap();

        let keys = db.list_global_user_secret_keys();
        assert_eq!(
            keys,
            vec!["MACHINE_KEY_1".to_string(), "PAUSED_GLOBAL_KEY".to_string(),]
        );
    }

    /// H2 (2026-05-08): empty bucket → empty Vec. Pin the soft-fail
    /// behaviour so a fresh launcher install (no rows yet) produces
    /// stable output for downstream callers.
    #[test]
    fn list_shared_and_global_user_keys_return_empty_when_no_rows() {
        let db = Db::open_in_memory().unwrap();
        assert!(db.list_shared_user_secret_keys().is_empty());
        assert!(db.list_global_user_secret_keys().is_empty());
    }

    /// Subagent G unregister cleanup: forget every per-project user-bucket
    /// row for a single project_id without touching other projects'
    /// rows or the licensing module bucket.
    #[test]
    fn forget_user_secret_state_only_drops_target_project_user_bucket() {
        let db = Db::open_in_memory().unwrap();
        // Target project: 2 active + 1 inactive in user bucket.
        db.mark_secret_active("per_project", "p1", "user", "K1")
            .unwrap();
        db.mark_secret_inactive("per_project", "p1", "user", "K2")
            .unwrap();
        db.mark_secret_active("per_project", "p1", "user", "K3")
            .unwrap();
        // Other project: must survive.
        db.mark_secret_active("per_project", "p2", "user", "OTHER")
            .unwrap();
        // Same project, different module: must survive.
        db.mark_secret_active("per_project", "p1", "licensing", "VIBECODED_LICENSE_KEY")
            .unwrap();
        // Different scope, same project_id slot: must survive (legacy
        // shared-with-real-project_id path).
        db.mark_secret_active("shared", "p1", "user", "SHARED_HERE")
            .unwrap();

        let n = db.forget_user_secret_state_for_project("p1").unwrap();
        assert_eq!(n, 3, "should have dropped K1, K2, K3");

        // p1 user bucket: empty.
        assert!(db.list_user_secret_keys_for_project("p1").is_empty());
        // p2 user bucket: untouched.
        assert_eq!(
            db.list_user_secret_keys_for_project("p2"),
            vec!["OTHER".to_string()]
        );
        // p1 licensing module: still there (default-active for missing
        // row in `is_secret_active` would be true anyway, but verify the
        // row didn't get deleted).
        let guard = db.lock();
        let n_licensing: i64 = guard
            .query_row(
                "SELECT COUNT(*) FROM secret_active_state
                  WHERE scope='per_project' AND project_id='p1' AND module_id='licensing'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(n_licensing, 1);
        // shared scope row also survives.
        let n_shared: i64 = guard
            .query_row(
                "SELECT COUNT(*) FROM secret_active_state
                  WHERE scope='shared' AND project_id='p1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(n_shared, 1);
    }

    /// Idempotent: forget on a project with no user-bucket rows is a
    /// no-op (returns 0). The unregister flow must not error when run
    /// against a project that never registered any user secrets.
    #[test]
    fn forget_user_secret_state_is_idempotent() {
        let db = Db::open_in_memory().unwrap();
        let n = db
            .forget_user_secret_state_for_project("nonexistent")
            .unwrap();
        assert_eq!(n, 0);
    }

    // ─── PR-3 Commit 4: cross-launcher reads (Option γ) ─────────────────

    use rusqlite::Connection;
    use std::sync::Mutex as StdMutex;

    /// Build a fresh on-disk DB at `path` with the `secret_active_state`
    /// table populated so `read_is_active_from_db_file` has something
    /// real to read. Returns a `Db` handle for cleanup.
    fn make_db_at_path(path: &Path) -> Db {
        let conn = Connection::open(path).unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        crate::db::migrations::apply(&conn).unwrap();
        Db(StdMutex::new(conn))
    }

    fn scratch_dir(tag: &str) -> std::path::PathBuf {
        let p = std::env::temp_dir().join(format!(
            "vct-cross-launcher-{}-{}",
            tag,
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&p).unwrap();
        p
    }

    #[test]
    fn read_is_active_from_db_file_returns_default_when_no_row() {
        let dir = scratch_dir("read-default");
        let db_path = dir.join("launcher.db");
        let _db = make_db_at_path(&db_path);

        let active = read_is_active_from_db_file(&db_path, "global", "_global_", "u", "K");
        assert_eq!(active, Some(true), "no row should default to active");
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn read_is_active_from_db_file_returns_explicit_inactive() {
        let dir = scratch_dir("read-inactive");
        let db_path = dir.join("launcher.db");
        let db = make_db_at_path(&db_path);

        db.mark_secret_inactive("global", "_global_", "u", "K")
            .unwrap();

        // Drop the in-process handle so the cross-launcher reader can
        // open the same file in read-only mode without lock contention.
        drop(db);

        let active = read_is_active_from_db_file(&db_path, "global", "_global_", "u", "K");
        assert_eq!(active, Some(false));
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn read_is_active_from_db_file_returns_none_for_missing_db() {
        let bogus = std::path::PathBuf::from("/tmp/nonexistent-cross-launcher-test.db");
        let active = read_is_active_from_db_file(&bogus, "global", "_global_", "u", "K");
        assert_eq!(active, None, "missing DB should yield 'no opinion'");
    }

    #[test]
    fn cross_launcher_returns_active_when_no_siblings_exist() {
        // VCT_STATE_DIR isolation: if no siblings of the launcher's
        // root exist, cross-launcher reads degrade to single-DB
        // behaviour. Defaults match `is_secret_active`.
        let db = Db::open_in_memory().unwrap();
        // v0.2.112: the state-dir guard makes its scratch dir the test home,
        // so the sibling walk reads scratch — never the developer's real
        // `~/.vct*` (which it did until now, on every run of this test).
        let _home = crate::test_env::state_dir_guard();
        assert!(is_secret_active_cross_launcher(
            &db,
            "global",
            "_global_",
            "user",
            "PR3_CL_TEST_NO_SIBLINGS",
        ));
    }

    #[test]
    fn cross_launcher_blocks_when_own_db_says_inactive() {
        let db = Db::open_in_memory().unwrap();
        db.mark_secret_inactive("global", "_global_", "u", "PR3_CL_TEST_OWN_INACTIVE")
            .unwrap();
        assert!(!is_secret_active_cross_launcher(
            &db,
            "global",
            "_global_",
            "u",
            "PR3_CL_TEST_OWN_INACTIVE",
        ));
    }

    #[test]
    fn discover_finds_sibling_launcher_dbs_excludes_own_root() {
        let search_root = scratch_dir("discover");
        // Build three fake VCT state dirs as siblings of each other.
        let prod = search_root.join(".vct");
        let dev = search_root.join(".vct-dev");
        let third = search_root.join(".vct-experimental");
        for d in [&prod, &dev, &third] {
            std::fs::create_dir_all(d).unwrap();
            // Drop a placeholder launcher.db so the discovery picks it up.
            std::fs::File::create(d.join("launcher.db")).unwrap();
        }
        // Add a non-vct sibling — must be ignored.
        std::fs::create_dir_all(search_root.join("Documents")).unwrap();
        // Add the secrets dir — must be ignored even though it starts with .vct.
        std::fs::create_dir_all(search_root.join(".vct-secrets")).unwrap();

        let found = discover_other_launcher_dbs_in(&search_root, &prod);
        // Should find dev + third, NOT prod (own) and NOT .vct-secrets.
        assert_eq!(found.len(), 2);
        let names: Vec<String> = found
            .iter()
            .map(|p| {
                p.parent()
                    .unwrap()
                    .file_name()
                    .unwrap()
                    .to_string_lossy()
                    .to_string()
            })
            .collect();
        assert!(names.contains(&".vct-dev".to_string()));
        assert!(names.contains(&".vct-experimental".to_string()));
        assert!(!names.contains(&".vct".to_string()));
        assert!(!names.contains(&".vct-secrets".to_string()));

        std::fs::remove_dir_all(&search_root).ok();
    }

    /// Full integration: build two on-disk launcher DBs (a "prod" + a
    /// "dev"), put the prod one as the caller's "own", pause a secret
    /// in the dev one, and verify
    /// `read_is_active_from_db_file(dev_path)` reports the pause.
    /// Combined with `cross_launcher_blocks_when_own_db_says_inactive`
    /// (above), this proves the Option γ wiring: any launcher's pause
    /// blocks the resolver.
    #[test]
    fn sibling_launcher_pause_propagates_via_read_helper() {
        let dir = scratch_dir("propagate");
        let dev_path = dir.join(".vct-dev").join("launcher.db");
        std::fs::create_dir_all(dev_path.parent().unwrap()).unwrap();
        let dev_db = make_db_at_path(&dev_path);

        // Pause in dev.
        dev_db
            .mark_secret_inactive("global", "_global_", "u", "PR3_CL_PROPAGATE")
            .unwrap();
        // Drop the in-process handle so the cross-launcher reader can
        // open the same file in read-only mode.
        drop(dev_db);

        // Sibling discovery + read.
        let active =
            read_is_active_from_db_file(&dev_path, "global", "_global_", "u", "PR3_CL_PROPAGATE");
        assert_eq!(
            active,
            Some(false),
            "dev launcher's pause must be readable from prod side"
        );

        std::fs::remove_dir_all(&dir).ok();
    }

    /// v0.2.112: end to end through the PUBLIC functions — the walk takes
    /// the home from the ONE home lookup, so with the test home set it stays
    /// inside scratch, and a pause recorded in a scratch sibling launcher is
    /// still honoured (the feature is intact).
    ///
    /// "Never leaves scratch" is the exact-equality on the discovered list:
    /// this walk used to list the developer's real `~/.vct/launcher.db`
    /// beside the planted one whenever one exists.
    #[test]
    fn a_scratch_sibling_pause_blocks_the_cross_launcher_lookup() {
        let home = tempfile::tempdir().unwrap();
        let home_str = home.path().to_str().unwrap().to_string();
        // The launcher's own root lives in the same scratch home, apart from
        // the sibling — the real layout (`~/.vct`, `~/.vct-dev`).
        let own_root = home.path().join(".vct-own");
        let own_str = own_root.to_str().unwrap().to_string();
        let _env = crate::test_env::env_guard(&[
            ("VCT_STATE_DIR", Some(own_str.as_str())),
            (crate::test_env::TEST_HOME_ENV, Some(home_str.as_str())),
        ]);
        assert_eq!(crate::test_env::test_home_override_problem(), None);

        let db = Db::open_in_memory().unwrap();
        assert_eq!(discover_other_launcher_dbs(&own_root), Vec::<PathBuf>::new());
        assert!(is_secret_active_cross_launcher(
            &db,
            "global",
            "_global_",
            "user",
            "PR3_CL_SCRATCH_SIBLING"
        ));

        let sibling = home.path().join(".vct-sibling").join("launcher.db");
        std::fs::create_dir_all(sibling.parent().unwrap()).unwrap();
        let sibling_db = make_db_at_path(&sibling);
        sibling_db
            .mark_secret_inactive("global", "_global_", "user", "PR3_CL_SCRATCH_SIBLING")
            .unwrap();
        drop(sibling_db);

        assert_eq!(
            discover_other_launcher_dbs(&own_root),
            vec![sibling.clone()],
            "exactly the scratch sibling — the walk did not leave the test home"
        );
        assert!(
            !is_secret_active_cross_launcher(
                &db,
                "global",
                "_global_",
                "user",
                "PR3_CL_SCRATCH_SIBLING"
            ),
            "a pause in a sibling launcher must still block the resolver"
        );
    }

    // ─── 0.2.1: per-(secret × requester) lookup tests ──────────────────

    /// Default-active when neither literal nor `*` row exists. Matches
    /// the legacy contract for absent rows.
    #[test]
    fn per_requester_default_active_with_no_rows() {
        let db = Db::open_in_memory().unwrap();
        assert!(db
            .is_secret_active_for_requester("shared", "_user_shared_", "u", "K", "p1")
            .unwrap());
    }

    /// `*` sentinel row covers a project that has no specific row.
    /// This mirrors the migration-009 backfill path for shared/global.
    #[test]
    fn per_requester_falls_back_to_star_sentinel() {
        let db = Db::open_in_memory().unwrap();
        // Pause via the canonical (`*`) row.
        db.mark_secret_inactive("shared", "_user_shared_", "u", "K")
            .unwrap();
        // Any specific requester sees the paused state via fallback.
        assert!(!db
            .is_secret_active_for_requester("shared", "_user_shared_", "u", "K", "p1")
            .unwrap());
        assert!(!db
            .is_secret_active_for_requester("shared", "_user_shared_", "u", "K", "p2")
            .unwrap());
    }

    /// Specific row overrides the `*` sentinel. Project A active,
    /// project B paused, on the same shared secret.
    #[test]
    fn per_requester_specific_overrides_star() {
        let db = Db::open_in_memory().unwrap();
        // Canonical row: active for everyone (this is the
        // post-migration default for newly-set shared secrets).
        db.mark_secret_active("shared", "_user_shared_", "u", "K")
            .unwrap();
        // Project B opts out.
        db.mark_secret_inactive_for_requester("shared", "_user_shared_", "u", "K", "B")
            .unwrap();
        // Project A still sees it (falls through to `*`).
        assert!(db
            .is_secret_active_for_requester("shared", "_user_shared_", "u", "K", "A")
            .unwrap());
        // Project B does not.
        assert!(!db
            .is_secret_active_for_requester("shared", "_user_shared_", "u", "K", "B")
            .unwrap());
    }

    /// `forget_*_for_requester` removes ONLY the specific row, leaving
    /// the `*` sentinel intact so the requester reverts to the default.
    #[test]
    fn forget_for_requester_falls_back_to_star() {
        let db = Db::open_in_memory().unwrap();
        db.mark_secret_active("shared", "_user_shared_", "u", "K")
            .unwrap();
        db.mark_secret_inactive_for_requester("shared", "_user_shared_", "u", "K", "B")
            .unwrap();
        // Reset B's opt-out.
        db.forget_secret_active_state_for_requester("shared", "_user_shared_", "u", "K", "B")
            .unwrap();
        // B now sees the secret again via `*` fallback.
        assert!(db
            .is_secret_active_for_requester("shared", "_user_shared_", "u", "K", "B")
            .unwrap());
    }

    /// `forget_secret_active_state` (legacy) drops every row for a
    /// secret — both the canonical and any per-requester opt-outs.
    /// Used by Remove. After it returns, the secret is default-active
    /// for everyone (no rows means default).
    #[test]
    fn forget_legacy_drops_all_rows_for_secret() {
        let db = Db::open_in_memory().unwrap();
        db.mark_secret_inactive("shared", "_user_shared_", "u", "K")
            .unwrap();
        db.mark_secret_inactive_for_requester("shared", "_user_shared_", "u", "K", "B")
            .unwrap();
        db.forget_secret_active_state("shared", "_user_shared_", "u", "K")
            .unwrap();
        // Everything reverts to default-active.
        assert!(db
            .is_secret_active_for_requester("shared", "_user_shared_", "u", "K", "A")
            .unwrap());
        assert!(db
            .is_secret_active_for_requester("shared", "_user_shared_", "u", "K", "B")
            .unwrap());
    }

    // ─── 0.2.1: per-requester cross-launcher reads ──────────────────────

    /// New-schema sibling DB: an explicit `(scope, project, module, key,
    /// requester=B)` row with active=0 should read as `Some(false)` for
    /// the matching requester and `Some(true)` for any other.
    #[test]
    fn read_for_requester_literal_requester_row_wins() {
        let dir = scratch_dir("read-fr-literal");
        let db_path = dir.join("launcher.db");
        let db = make_db_at_path(&db_path);

        // Per-project requester pause: only B sees inactive, A sees default-active.
        db.mark_secret_inactive_for_requester("shared", "_user_shared_", "u", "K", "B")
            .unwrap();
        drop(db);

        let active_for_b = read_is_active_for_requester_from_db_file(
            &db_path,
            "shared",
            "_user_shared_",
            "u",
            "K",
            "B",
        );
        assert_eq!(
            active_for_b,
            Some(false),
            "literal requester row should be honoured"
        );

        let active_for_a = read_is_active_for_requester_from_db_file(
            &db_path,
            "shared",
            "_user_shared_",
            "u",
            "K",
            "A",
        );
        assert_eq!(active_for_a, Some(true), "no row for A → default-active");

        std::fs::remove_dir_all(&dir).ok();
    }

    /// New-schema sibling DB: a `*` sentinel row drives the answer for
    /// any requester that has no literal row of its own.
    #[test]
    fn read_for_requester_falls_back_to_star_sentinel() {
        let dir = scratch_dir("read-fr-star");
        let db_path = dir.join("launcher.db");
        let db = make_db_at_path(&db_path);

        // Legacy `mark_secret_inactive` writes the canonical row, which
        // for shared scope is the `*` sentinel.
        db.mark_secret_inactive("shared", "_user_shared_", "u", "K")
            .unwrap();
        drop(db);

        // Any requester should see the `*` row's pause.
        for r in ["A", "B", "C"] {
            let active = read_is_active_for_requester_from_db_file(
                &db_path,
                "shared",
                "_user_shared_",
                "u",
                "K",
                r,
            );
            assert_eq!(
                active,
                Some(false),
                "* sentinel should pause for requester {}",
                r
            );
        }

        std::fs::remove_dir_all(&dir).ok();
    }

    /// Pre-migration-009 sibling DB (no `requester_project_id` column):
    /// the schema-compat path should fall back to the legacy single-row
    /// query so an older sibling still contributes its opinion.
    #[test]
    fn read_for_requester_old_schema_sibling_compat() {
        let dir = scratch_dir("read-fr-oldschema");
        let db_path = dir.join("launcher.db");

        // Build an old-schema DB by hand: four-column PK, no
        // `requester_project_id` column. Mirrors what migration-008 left
        // behind. The migrations module brings the table up to migration
        // 009 automatically, so we open a fresh connection and skip the
        // migrator entirely.
        {
            let conn = Connection::open(&db_path).unwrap();
            conn.execute(
                "CREATE TABLE secret_active_state (
                    scope TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    module_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (scope, project_id, module_id, key)
                )",
                [],
            )
            .unwrap();
            // Explicit pause on the legacy single-row API surface.
            conn.execute(
                "INSERT INTO secret_active_state
                  (scope, project_id, module_id, key, active, updated_at)
                  VALUES ('global', '_global_', 'u', 'K', 0, 0)",
                [],
            )
            .unwrap();
        }

        // Any requester (literal or `*`) should see the legacy pause —
        // the schema-compat path treats the single row as authoritative
        // because the sibling is older than per-(secret × requester)
        // semantics.
        for r in ["A", "B", "*"] {
            let active = read_is_active_for_requester_from_db_file(
                &db_path, "global", "_global_", "u", "K", r,
            );
            assert_eq!(
                active,
                Some(false),
                "old-schema sibling pause should propagate for requester {}",
                r
            );
        }

        // And a missing row in old-schema should default-active.
        let missing = read_is_active_for_requester_from_db_file(
            &db_path, "global", "_global_", "u", "MISSING", "A",
        );
        assert_eq!(
            missing,
            Some(true),
            "old-schema absent row should default-active per legacy contract"
        );

        std::fs::remove_dir_all(&dir).ok();
    }

    // ─── v0.2.73: resolve_active_user_secret_pairs_for_requester ───────

    /// Per-project user key: active row + keychain value → resolved.
    /// A key paused FOR THIS REQUESTER must NOT resolve (the
    /// permission-matrix gate), even though the keychain holds a value.
    #[test]
    fn user_pairs_resolver_honors_requester_pause() {
        let _mock = crate::secrets::for_tests::MockGuard::new();
        let db = Db::open_in_memory().unwrap();
        let proj = "proj-user-pairs-1";

        crate::secrets::set(
            crate::secrets::SecretScope::PerProject { project_id: proj },
            "user",
            "EXAMPLE_API_TOKEN",
            "synthetic-not-a-real-secret",
        )
        .unwrap();
        db.mark_secret_active("per_project", proj, "user", "EXAMPLE_API_TOKEN")
            .unwrap();

        let pairs = resolve_active_user_secret_pairs_for_requester(&db, proj, proj);
        assert_eq!(
            pairs,
            vec![(
                "EXAMPLE_API_TOKEN".to_string(),
                "synthetic-not-a-real-secret".to_string()
            )]
        );

        // Pause for this requester → gone from resolution.
        db.mark_secret_inactive_for_requester(
            "per_project",
            proj,
            "user",
            "EXAMPLE_API_TOKEN",
            proj,
        )
        .unwrap();
        let pairs = resolve_active_user_secret_pairs_for_requester(&db, proj, proj);
        assert!(
            pairs.is_empty(),
            "key paused for the requester must not resolve: {:?}",
            pairs.iter().map(|(k, _)| k).collect::<Vec<_>>()
        );
    }

    /// REGRESSION PIN (E-user-secret-404 refinement 1): a SHARED user key
    /// with an active-state row and NO `project_secret_refs` row must
    /// still resolve. A `project_secret_refs`-keyed implementation passes
    /// the per-project case and silently misses every shared/global user
    /// key (the GUI bridge writes ref rows only for per-project scope).
    #[test]
    fn user_pairs_resolver_serves_shared_key_with_no_ref_row() {
        let _mock = crate::secrets::for_tests::MockGuard::new();
        let db = Db::open_in_memory().unwrap();
        let proj = "proj-user-pairs-2";

        crate::secrets::set(
            crate::secrets::SecretScope::Shared {
                project_id: "_user_shared_",
            },
            "user",
            "EXAMPLE_SHARED_TOKEN",
            "synthetic-shared-value",
        )
        .unwrap();
        // Writes the `*`-requester row, exactly like `mark_secret_active`
        // from the SecretsPanel "Shared (this user)" tab.
        db.mark_secret_active("shared", "_user_shared_", "user", "EXAMPLE_SHARED_TOKEN")
            .unwrap();

        // The pin: there is NO project_secret_refs row for this key.
        let guard = db.lock();
        let n_refs: i64 = guard
            .query_row(
                "SELECT COUNT(*) FROM project_secret_refs WHERE secret_key = 'EXAMPLE_SHARED_TOKEN'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        drop(guard);
        assert_eq!(n_refs, 0, "test precondition: no ref row may exist");

        let pairs = resolve_active_user_secret_pairs_for_requester(&db, proj, proj);
        assert_eq!(
            pairs,
            vec![(
                "EXAMPLE_SHARED_TOKEN".to_string(),
                "synthetic-shared-value".to_string()
            )],
            "shared user key with zero ref rows must resolve via secret_active_state"
        );

        // And the per-requester pause on the SHARED row gates it for
        // this project only.
        db.mark_secret_inactive_for_requester(
            "shared",
            "_user_shared_",
            "user",
            "EXAMPLE_SHARED_TOKEN",
            proj,
        )
        .unwrap();
        assert!(
            resolve_active_user_secret_pairs_for_requester(&db, proj, proj).is_empty(),
            "shared key paused for this requester must not resolve"
        );
        assert_eq!(
            resolve_active_user_secret_pairs_for_requester(&db, "other-proj", "other-proj").len(),
            1,
            "the pause is per-requester: other projects still resolve the shared key"
        );
    }

    /// GAP-2 (2026-07-14): the bulk `shared_secrets_read_disabled` gate drops
    /// the ENTIRE shared bucket for the opted-out requester while leaving
    /// other requesters (and the opted-out project's own per-project keys)
    /// untouched. Tests BOTH the act (opt-out drops shared) and the
    /// leave-alone case (other project still resolves it) per the
    /// destructive-branch test rule.
    #[test]
    fn user_pairs_resolver_honors_bulk_shared_secrets_opt_out() {
        use crate::db::models::ProjectHost;
        use crate::db::module_settings_keys::{
            ORCHESTRATOR_CORE_MODULE_ID, SETTING_KEY_SHARED_SECRETS_READ_DISABLED,
        };
        let _mock = crate::secrets::for_tests::MockGuard::new();
        let db = Db::open_in_memory().unwrap();
        let opted_out = "proj-opt-out";
        let normal = "proj-normal";
        // module_settings.project_id FKs to projects(id) — seed the row the
        // opt-out gate is stored against.
        db.insert_project(
            opted_out,
            opted_out,
            "/tmp/opt-out",
            ProjectHost::Base,
            opted_out,
        )
        .unwrap();

        // A shared user key, active for everyone.
        crate::secrets::set(
            crate::secrets::SecretScope::Shared {
                project_id: "_user_shared_",
            },
            "user",
            "EXAMPLE_SHARED_KEY",
            "shared-val",
        )
        .unwrap();
        db.mark_secret_active("shared", "_user_shared_", "user", "EXAMPLE_SHARED_KEY")
            .unwrap();
        // The opted-out project ALSO owns a per-project key — it must keep
        // resolving even when the shared bucket is gated.
        crate::secrets::set(
            crate::secrets::SecretScope::PerProject {
                project_id: opted_out,
            },
            "user",
            "EXAMPLE_OWN_KEY",
            "own-val",
        )
        .unwrap();
        db.mark_secret_active("per_project", opted_out, "user", "EXAMPLE_OWN_KEY")
            .unwrap();

        // Before opt-out: BOTH projects resolve the shared key.
        assert!(
            resolve_active_user_secret_pairs_for_requester(&db, opted_out, opted_out)
                .iter()
                .any(|(k, _)| k == "EXAMPLE_SHARED_KEY"),
            "pre-opt-out: shared key must resolve"
        );

        // Opt the one project out via the canonical gate row.
        db.set_setting(
            opted_out,
            ORCHESTRATOR_CORE_MODULE_ID,
            SETTING_KEY_SHARED_SECRETS_READ_DISABLED,
            &serde_json::Value::Bool(true),
        )
        .unwrap();

        // ACT: opted-out requester no longer resolves the shared key…
        let opted = resolve_active_user_secret_pairs_for_requester(&db, opted_out, opted_out);
        assert!(
            !opted.iter().any(|(k, _)| k == "EXAMPLE_SHARED_KEY"),
            "opt-out must drop the shared bucket: {:?}",
            opted.iter().map(|(k, _)| k).collect::<Vec<_>>()
        );
        // …but its OWN per-project key still resolves.
        assert!(
            opted.iter().any(|(k, _)| k == "EXAMPLE_OWN_KEY"),
            "opt-out must NOT drop the project's own per-project keys"
        );

        // LEAVE-ALONE: a different project (no opt-out row) still resolves it.
        assert!(
            resolve_active_user_secret_pairs_for_requester(&db, normal, normal)
                .iter()
                .any(|(k, _)| k == "EXAMPLE_SHARED_KEY"),
            "the opt-out is per-requester: other projects still resolve the shared key"
        );
    }

    /// Bucket precedence: per-project beats shared on key collision, and
    /// whitespace-only keychain values are skipped.
    #[test]
    fn user_pairs_resolver_per_project_wins_and_skips_blank_values() {
        let _mock = crate::secrets::for_tests::MockGuard::new();
        let db = Db::open_in_memory().unwrap();
        let proj = "proj-user-pairs-3";

        // Same key in both buckets — per-project must win.
        crate::secrets::set(
            crate::secrets::SecretScope::PerProject { project_id: proj },
            "user",
            "EXAMPLE_COLLIDING_KEY",
            "per-project-value",
        )
        .unwrap();
        crate::secrets::set(
            crate::secrets::SecretScope::Shared {
                project_id: "_user_shared_",
            },
            "user",
            "EXAMPLE_COLLIDING_KEY",
            "shared-value",
        )
        .unwrap();
        db.mark_secret_active("per_project", proj, "user", "EXAMPLE_COLLIDING_KEY")
            .unwrap();
        db.mark_secret_active("shared", "_user_shared_", "user", "EXAMPLE_COLLIDING_KEY")
            .unwrap();

        // Blank value → skipped entirely.
        crate::secrets::set(
            crate::secrets::SecretScope::PerProject { project_id: proj },
            "user",
            "EXAMPLE_BLANK_KEY",
            "   ",
        )
        .unwrap();
        db.mark_secret_active("per_project", proj, "user", "EXAMPLE_BLANK_KEY")
            .unwrap();

        let pairs = resolve_active_user_secret_pairs_for_requester(&db, proj, proj);
        assert_eq!(
            pairs,
            vec![(
                "EXAMPLE_COLLIDING_KEY".to_string(),
                "per-project-value".to_string()
            )],
            "per-project bucket wins the collision; blank value is skipped"
        );
    }

    /// Per-project secret canonical row maps to the owner literally
    /// (not `*`), so other projects see default-active on the literal-
    /// requester lookup but the legacy API still operates on the
    /// owner's row only.
    #[test]
    fn per_project_canonical_uses_owner_not_star() {
        let db = Db::open_in_memory().unwrap();
        // Owner pauses their own secret via legacy API.
        db.mark_secret_inactive("per_project", "owner-A", "u", "K")
            .unwrap();
        // Owner's literal-requester lookup sees the pause.
        assert!(!db
            .is_secret_active_for_requester("per_project", "owner-A", "u", "K", "owner-A")
            .unwrap());
        // A different project's literal-requester lookup falls
        // through to default-active because no `*` row exists for
        // per-project secrets.
        assert!(db
            .is_secret_active_for_requester("per_project", "owner-A", "u", "K", "other-B")
            .unwrap());
    }

    // ── v0.2.75 P2: three-way semantics (row / no-row / error) ────────

    /// A forced DB error (dropped table) must surface as `Err` — NO
    /// OPINION — never as the default-ACTIVE arm. Pre-fix the `.ok()`
    /// collapse turned "table unreadable" into "secret active".
    #[test]
    fn forced_db_error_yields_err_not_default_active() {
        let db = Db::open_in_memory().unwrap();
        db.lock()
            .execute("DROP TABLE secret_active_state", [])
            .unwrap();
        let res = db.is_secret_active_for_requester("global", "_global_", "u", "K", "req-1");
        assert!(
            res.is_err(),
            "dropped table must propagate as Err (no opinion), got {:?}",
            res
        );
        // The legacy single-row API delegates — same contract.
        let legacy = db.is_secret_active("global", "_global_", "u", "K");
        assert!(
            legacy.is_err(),
            "legacy delegate must also Err, got {:?}",
            legacy
        );
    }

    /// At the serving combine site, an own-DB error must resolve to
    /// DENY (false) — an error side must not over-serve a possibly-
    /// paused secret.
    #[test]
    fn cross_launcher_combine_denies_on_own_db_error() {
        let db = Db::open_in_memory().unwrap();
        db.lock()
            .execute("DROP TABLE secret_active_state", [])
            .unwrap();
        assert!(
            !is_secret_active_cross_launcher_for_requester(
                &db, "global", "_global_", "u", "K", "req-1",
            ),
            "own-DB error must deny at the combine site, not default-ACTIVE"
        );
        assert!(
            !is_secret_active_cross_launcher(&db, "global", "_global_", "u", "K"),
            "legacy combine site must deny on own-DB error too"
        );
    }

    /// Parity: the Db method and the file-read sibling classify the
    /// three arms identically — row → its value, no-row → default-
    /// ACTIVE, error → no-opinion (`Err` on the method, `None` on the
    /// sibling). Guards the MUST-MATCH comment pair on both variants.
    #[test]
    fn db_method_and_file_sibling_three_way_parity() {
        let dir = scratch_dir("three-way-parity");
        let db_path = dir.join(".vct-parity").join("launcher.db");
        std::fs::create_dir_all(db_path.parent().unwrap()).unwrap();
        let db = make_db_at_path(&db_path);

        // Arm 1a: explicit inactive row.
        db.mark_secret_inactive_for_requester("shared", "_user_shared_", "u", "K", "req-1")
            .unwrap();
        // Arm 1b: explicit active row for a second key.
        db.mark_secret_active_for_requester("shared", "_user_shared_", "u", "K_ON", "req-1")
            .unwrap();

        // Method arms (row present / row present / no-row).
        assert_eq!(
            db.is_secret_active_for_requester("shared", "_user_shared_", "u", "K", "req-1"),
            Ok(false)
        );
        assert_eq!(
            db.is_secret_active_for_requester("shared", "_user_shared_", "u", "K_ON", "req-1"),
            Ok(true)
        );
        assert_eq!(
            db.is_secret_active_for_requester("shared", "_user_shared_", "u", "ABSENT", "req-1"),
            Ok(true),
            "no-row must default-ACTIVE"
        );

        // Sibling arms against the same on-disk DB (drop our handle so
        // the read-only open can't hit lock contention).
        drop(db);
        assert_eq!(
            read_is_active_for_requester_from_db_file(
                &db_path,
                "shared",
                "_user_shared_",
                "u",
                "K",
                "req-1",
            ),
            Some(false)
        );
        assert_eq!(
            read_is_active_for_requester_from_db_file(
                &db_path,
                "shared",
                "_user_shared_",
                "u",
                "K_ON",
                "req-1",
            ),
            Some(true)
        );
        assert_eq!(
            read_is_active_for_requester_from_db_file(
                &db_path,
                "shared",
                "_user_shared_",
                "u",
                "ABSENT",
                "req-1",
            ),
            Some(true),
            "no-row must default-ACTIVE"
        );

        // Error arm: method → Err (dropped table); sibling → None
        // (missing file). Both are no-opinion, never default-ACTIVE.
        let db2 = Db::open_in_memory().unwrap();
        db2.lock()
            .execute("DROP TABLE secret_active_state", [])
            .unwrap();
        assert!(db2
            .is_secret_active_for_requester("shared", "_user_shared_", "u", "K", "req-1")
            .is_err());
        assert_eq!(
            read_is_active_for_requester_from_db_file(
                &dir.join("nonexistent.db"),
                "shared",
                "_user_shared_",
                "u",
                "K",
                "req-1",
            ),
            None
        );

        std::fs::remove_dir_all(&dir).ok();
    }
}
