//! Row-level CRUD for `code_graph_builds` table.
//!
//! One row per project tracks the lifecycle of the initial code-graph
//! analyzer run kicked off when the user creates a project (Gap 2 — OSS
//! launch 2026-05-12). Higher-level orchestration (the actual subprocess
//! spawn, event emission, log capture) lives in
//! `crate::commands::codegraph::build`.

use rusqlite::{params, OptionalExtension};
use serde::{Deserialize, Serialize};

use super::Db;

/// Lifecycle states for a project's initial code-graph build.
///
/// `pending`  → row inserted, subprocess not yet started.
/// `running`  → subprocess alive, files being analyzed.
/// `success`  → subprocess exited 0, rows in Weaviate.
/// `partial`  → inserts succeeded but stale-row DELETES failed
///              (`PRUNE_FAILURES=N`, N>0). Terminal, NOT a hard failure —
///              the file count survives (v0.2.73 C-11 / RT-3).
/// `failed`   → subprocess exited non-zero or panicked.
/// `skipped`  → no supported source files in the folder, nothing to do.
pub mod status {
    pub const PENDING: &str = "pending";
    pub const RUNNING: &str = "running";
    pub const SUCCESS: &str = "success";
    pub const PARTIAL: &str = "partial";
    pub const FAILED: &str = "failed";
    pub const SKIPPED: &str = "skipped";
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CodeGraphBuildRow {
    pub project_id: String,
    pub status: String,
    pub started_at: Option<i64>,
    pub finished_at: Option<i64>,
    pub duration_ms: Option<i64>,
    pub files_analyzed: u32,
    /// JSON array, e.g. `["py","ts"]`. None when no build ran or no
    /// languages were detected.
    pub languages: Option<Vec<String>>,
    /// DEPRECATED (v0.2.73 CG-3): Joern CFG/PDG extraction was removed (zero
    /// readers); every write passes `false`. The `joern_used` DB column is
    /// RETAINED — dropping it needs a schema migration (a later cycle removes
    /// the column + this field together). Do NOT wire new logic to it.
    pub joern_used: bool,
    pub error_message: Option<String>,
    pub log_tail: Option<String>,
    /// R-4 (v0.2.73, migration 037): OS pid of a DETACHED analyzer
    /// process registered via the hub's codegraph-build endpoint
    /// (install.py's post-update resync). `None` = launcher-spawned
    /// build whose lifecycle is tied to the launcher process. The
    /// boot-time sweep treats the two differently — see
    /// `sweep_dead_detached_code_graph_builds`.
    pub pid: Option<i64>,
    /// BUG 2 (v0.2.89, migration 041): ms-since-epoch stamp written every
    /// 60 s by the LAUNCHER-spawned build task's ticker
    /// (`touch_code_graph_build_heartbeat`). Task liveness, not subprocess
    /// progress. Always NULL for detached (pid-bearing) walks — those are
    /// reconciled by the pid-aliveness sweep instead, and the heartbeat
    /// stale sweep deliberately skips them (`pid IS NULL`). Twin of
    /// `KgSyncRow::heartbeat_at`.
    pub heartbeat_at: Option<i64>,
}

use super::log_tail::cap_log_tail;
/// Cap stored log_tail at 4 KiB. The analyzer's stdout/stderr is mostly
/// human-readable progress lines; we keep just the tail for debugging
/// without bloating the SQLite row. Source code is never logged by the
/// analyzer, but if a future change ever leaks lines we still have a
/// hard size cap. (v0.2.54 Track J: re-exported from the shared
/// `db::log_tail` module — was a per-file const triplicated across the
/// three log-writing db modules.)
pub use super::log_tail::LOG_TAIL_MAX_BYTES;

/// Audit N-1 (v0.2.107): how many launcher boots may put one interrupted
/// decided pass back to pending. Matches the three attempts of v0.2.106's
/// detached resync driver; the boot after the third leaves the row to the
/// orphan sweep (failed, "click Retry").
pub const MAX_BOOT_REQUEUES: u32 = 3;

/// PURE (audit N-1): may boot requeue a row whose `pending_requeues` count
/// reads `count`? `None` = the count could not be read → treated as at the
/// cap (conservative: a walk that may be crashing the launcher is not re-run
/// on a guess).
pub fn boot_requeue_allowed(count: Option<u32>) -> bool {
    matches!(count, Some(n) if n < MAX_BOOT_REQUEUES)
}

impl Db {
    /// UPSERT the build row for a project. Used by every transition
    /// (pending → running → success/failed/skipped). Caller is
    /// responsible for picking sensible field values for each status.
    ///
    /// Languages are serialized to JSON in the `languages` column. None
    /// stays SQL NULL. Same for `error_message` and `log_tail`.
    ///
    /// R-4 (v0.2.73): this legacy writer explicitly CLEARS `pid` on
    /// every call. Every caller of this signature is a LAUNCHER-spawned
    /// lifecycle transition (tokio child, no meaningful OS pid to
    /// record); a launcher-driven write superseding a detached-walk row
    /// must not leave the detached walk's stale pid attached to a row it
    /// no longer describes (the boot sweep would then aliveness-check
    /// the wrong process). Detached walks register through
    /// `register_running_code_graph_build` instead.
    ///
    /// v0.2.107 (U-1, migration 052): `pending_mode` — the pass shape a
    /// post-bundle decision queued ([`Self::queue_code_graph_build_with_mode`])
    /// — is KEPT by the transition to `running` (the queued build starting)
    /// and CLEARED by every other transition, so a terminal row, or a pending
    /// row queued through this writer (first build, user re-analyse), never
    /// carries a stale shape into a later resume. `pending_requeues` (audit
    /// N-1) follows the same rule: kept through `running`, reset to 0 by
    /// every other transition — a completion, success or failure, starts the
    /// next owed pass with a fresh count.
    #[allow(clippy::too_many_arguments)]
    pub fn upsert_code_graph_build(
        &self,
        project_id: &str,
        status: &str,
        started_at: Option<i64>,
        finished_at: Option<i64>,
        duration_ms: Option<i64>,
        files_analyzed: u32,
        languages: Option<&[String]>,
        joern_used: bool,
        error_message: Option<&str>,
        log_tail: Option<&str>,
    ) -> Result<(), String> {
        // Validate status against the CHECK constraint up-front so we
        // get a clear error rather than a SQLite "constraint failed".
        //
        // v0.2.89 fix (found during the BUG-2 heartbeat work): PARTIAL was
        // missing from this list although migration 038 extended the SQL
        // CHECK and `commands::codegraph` writes it (`success_or_partial_
        // status`). The validator rejected every partial terminal write →
        // `upsert_quiet` only logged a warning → the row stayed RUNNING
        // forever — exactly the stuck-RUNNING class BUG 2 closes.
        if !matches!(
            status,
            status::PENDING
                | status::RUNNING
                | status::SUCCESS
                | status::PARTIAL
                | status::FAILED
                | status::SKIPPED
        ) {
            return Err(format!("invalid code-graph build status: {}", status));
        }

        let langs_json: Option<String> =
            languages.map(|l| serde_json::to_string(l).unwrap_or_else(|_| "[]".to_string()));
        // Defensive: cap log_tail so we never write a huge blob, even if
        // a buggy caller hands us megabytes.
        let log_tail_capped: Option<String> = log_tail.map(cap_log_tail);

        let guard = self.lock();
        // BUG 2 (v0.2.89): every lifecycle transition also CLEARS
        // heartbeat_at — same rationale as the pid clear above (and as the
        // kg_syncs twin): a stale stamp carried across a retry/pending
        // transition would make the fresh RUNNING row look dead to the
        // staleness predicate before its first tick lands.
        guard
            .execute(
                "INSERT INTO code_graph_builds
                    (project_id, status, started_at, finished_at, duration_ms,
                     files_analyzed, languages, joern_used, error_message, log_tail, pid,
                     heartbeat_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, NULL, NULL)
                 ON CONFLICT(project_id) DO UPDATE SET
                    status         = excluded.status,
                    started_at     = excluded.started_at,
                    finished_at    = excluded.finished_at,
                    duration_ms    = excluded.duration_ms,
                    files_analyzed = excluded.files_analyzed,
                    languages      = excluded.languages,
                    joern_used     = excluded.joern_used,
                    error_message  = excluded.error_message,
                    log_tail       = excluded.log_tail,
                    pid            = NULL,
                    heartbeat_at   = NULL,
                    pending_mode   = CASE WHEN excluded.status = 'running'
                                          THEN pending_mode ELSE NULL END,
                    pending_requeues = CASE WHEN excluded.status = 'running'
                                            THEN pending_requeues ELSE 0 END",
                params![
                    project_id,
                    status,
                    started_at,
                    finished_at,
                    duration_ms,
                    files_analyzed,
                    langs_json,
                    if joern_used { 1 } else { 0 },
                    error_message,
                    log_tail_capped,
                ],
            )
            .map_err(|e| format!("upsert code_graph_builds: {}", e))?;
        Ok(())
    }

    /// Register a DETACHED analyzer walk as this project's build row
    /// (R-4, v0.2.73). Called by the hub's codegraph-build endpoint on
    /// behalf of install.py's `spawn_background_resync` — the row is
    /// written BEFORE the spawn is considered registered, giving the GUI
    /// its progress pill and the boot sweep a pid to aliveness-check.
    ///
    /// Writes: status='running', started_at=now, pid=`pid`; clears the
    /// terminal fields from any prior row (a fresh walk supersedes the
    /// previous build's OUTCOME, same as the legacy upsert's semantics).
    ///
    /// Never supersedes a LIVE walk (v0.2.106 fix round 1): when the row is
    /// still `running` and belongs to another walk that is alive — a
    /// launcher-owned build (pid NULL) whose heartbeat is fresher than
    /// `kg_syncs::HEARTBEAT_STALE_FLOOR_SECS`, or a detached walk whose
    /// different pid `is_pid_alive` confirms — nothing is written and
    /// `Ok(false)` is returned. Before this, a twin resync driver's spawn
    /// registration overwrote the running row with its own pid; the twin
    /// then skipped, the real walk's terminal report matched nothing, and the
    /// pid sweep later wrote "the walk died before completing" over a walk
    /// that had succeeded. A running row whose pid is dead (a crashed driver)
    /// or equals `pid` is superseded as before. `Ok(true)` = registered.
    pub fn register_running_code_graph_build(
        &self,
        project_id: &str,
        pid: u32,
        is_pid_alive: impl Fn(u32) -> bool,
    ) -> Result<bool, String> {
        let now_ms = chrono::Utc::now().timestamp_millis();
        let guard = self.lock();
        type Current = (String, Option<i64>, Option<i64>, Option<i64>);
        let current: Option<Current> = guard
            .query_row(
                "SELECT status, pid, heartbeat_at, started_at FROM code_graph_builds
                 WHERE project_id = ?1",
                params![project_id],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .optional()
            .map_err(|e| format!("read code_graph_build before register: {}", e))?;
        if let Some((st, row_pid, heartbeat_at, started_at)) = current {
            if st == status::RUNNING {
                let live_other = match row_pid {
                    // A launcher-owned build stamps its heartbeat every 60 s;
                    // a row stamped within the launcher's own stale floor is
                    // live, an older one is a ghost the launcher has not
                    // swept yet (killed for an update) and may be superseded.
                    None => !super::kg_syncs::heartbeat_is_stale(
                        heartbeat_at,
                        started_at,
                        now_ms,
                        super::kg_syncs::HEARTBEAT_STALE_FLOOR_SECS,
                    ),
                    Some(p) => match u32::try_from(p) {
                        Ok(p) => p != pid && is_pid_alive(p),
                        // Corrupt pid: cannot confirm it is dead → leave it.
                        Err(_) => true,
                    },
                };
                if live_other {
                    return Ok(false);
                }
            }
        }
        guard
            .execute(
                "INSERT INTO code_graph_builds
                    (project_id, status, started_at, finished_at, duration_ms,
                     files_analyzed, languages, joern_used, error_message, log_tail, pid,
                     heartbeat_at)
                 VALUES (?1, 'running', ?2, NULL, NULL, 0, NULL, 0, NULL, NULL, ?3, NULL)
                 ON CONFLICT(project_id) DO UPDATE SET
                    status         = 'running',
                    started_at     = excluded.started_at,
                    finished_at    = NULL,
                    duration_ms    = NULL,
                    files_analyzed = 0,
                    languages      = NULL,
                    joern_used     = 0,
                    error_message  = NULL,
                    log_tail       = NULL,
                    pid            = excluded.pid,
                    heartbeat_at   = NULL,
                    pending_mode   = NULL,
                    pending_requeues = 0",
                params![project_id, now_ms, pid as i64],
            )
            .map_err(|e| format!("register running code_graph_build: {}", e))?;
        Ok(true)
    }

    /// Finalize a DETACHED analyzer walk's build row (v0.2.91 #31 — the
    /// TERMINAL half of the R-4 registration contract). Called by the hub's
    /// codegraph-build endpoint when the resync driver posts its outcome.
    /// Without this, every SUCCESSFUL hub-registered walk was later
    /// mislabeled "failed" by the pid-aliveness reconciler — a success-exit
    /// and a mid-run death are indistinguishable from pid-gone alone (KG:
    /// pid-liveness-tracking-needs-a-terminal-report-2026-08-28).
    ///
    /// Guarded UPDATE, not an upsert: it touches ONLY a row that is still
    /// `running` AND carries EXACTLY this pid — so a stale report from a
    /// superseded walk can never clobber a newer registration (fresh pid),
    /// a launcher-owned build (pid NULL), or an already-terminal row.
    /// Returns `Ok(true)` when the row finalized, `Ok(false)` for the
    /// leave-alone no-match case.
    ///
    /// Row semantics on finalize: `finished_at = now`; `duration_ms` =
    /// caller-provided analyzer wall time, falling back to `now -
    /// started_at`; `pid` is KEPT (it documents the terminal row's detached
    /// provenance — every liveness consumer, sweep and heartbeat alike,
    /// gates on `status = 'running'`, so a pid on a terminal row is inert);
    /// `heartbeat_at` untouched (always NULL for detached rows — see the
    /// field doc). `status` must be one of the terminal statuses
    /// success/partial/failed/skipped — `skipped` (v0.2.106) is a run a twin
    /// walk made unnecessary: a NON-failure terminal state that must not be
    /// left to the pid-aliveness reconciler's "failed" verdict, and must not
    /// read as an error in the GUI.
    #[allow(clippy::too_many_arguments)]
    pub fn finalize_detached_code_graph_build(
        &self,
        project_id: &str,
        pid: u32,
        status: &str,
        files_analyzed: u32,
        duration_ms: Option<i64>,
        languages: Option<&[String]>,
        error_message: Option<&str>,
        log_tail: Option<&str>,
    ) -> Result<bool, String> {
        if !matches!(
            status,
            status::SUCCESS | status::PARTIAL | status::FAILED | status::SKIPPED
        ) {
            return Err(format!(
                "invalid terminal code-graph build status: {}",
                status
            ));
        }
        let now_ms = chrono::Utc::now().timestamp_millis();
        let langs_json: Option<String> =
            languages.map(|l| serde_json::to_string(l).unwrap_or_else(|_| "[]".to_string()));
        let log_tail_capped: Option<String> = log_tail.map(cap_log_tail);
        let guard = self.lock();
        let affected = guard
            .execute(
                "UPDATE code_graph_builds
                    SET status         = ?1,
                        finished_at    = ?2,
                        duration_ms    = COALESCE(?3, CASE
                            WHEN started_at IS NOT NULL THEN ?2 - started_at
                            ELSE NULL
                        END),
                        files_analyzed = ?4,
                        languages      = ?5,
                        error_message  = ?6,
                        log_tail       = ?7
                  WHERE project_id = ?8 AND status = 'running' AND pid = ?9",
                params![
                    status,
                    now_ms,
                    duration_ms,
                    files_analyzed,
                    langs_json,
                    error_message,
                    log_tail_capped,
                    project_id,
                    pid as i64,
                ],
            )
            .map_err(|e| format!("finalize detached code_graph_build: {}", e))?;
        Ok(affected > 0)
    }

    /// Queue a `pending` build row carrying the pass shape the caller decided
    /// (v0.2.107 U-1, migration 052). Same row as
    /// `upsert_code_graph_build(project_id, PENDING, Some(started_at), None,
    /// None, 0, None, false, None, None)`, plus `pending_mode` — ONE statement,
    /// so no crash can leave the row queued without its shape. `pending_mode`
    /// is opaque here (the launcher's `codegraph::encode_pending_mode` owns
    /// the format); `None` queues a row that resumes as a plain pass. A new
    /// decision starts its boot-requeue count (`pending_requeues`) at 0.
    pub fn queue_code_graph_build_with_mode(
        &self,
        project_id: &str,
        started_at: i64,
        pending_mode: Option<&str>,
    ) -> Result<(), String> {
        let guard = self.lock();
        guard
            .execute(
                "INSERT INTO code_graph_builds
                    (project_id, status, started_at, finished_at, duration_ms,
                     files_analyzed, languages, joern_used, error_message, log_tail, pid,
                     heartbeat_at, pending_mode)
                 VALUES (?1, 'pending', ?2, NULL, NULL, 0, NULL, 0, NULL, NULL, NULL, NULL, ?3)
                 ON CONFLICT(project_id) DO UPDATE SET
                    status         = 'pending',
                    started_at     = excluded.started_at,
                    finished_at    = NULL,
                    duration_ms    = NULL,
                    files_analyzed = 0,
                    languages      = NULL,
                    joern_used     = 0,
                    error_message  = NULL,
                    log_tail       = NULL,
                    pid            = NULL,
                    heartbeat_at   = NULL,
                    pending_mode   = excluded.pending_mode,
                    pending_requeues = 0",
                params![project_id, started_at, pending_mode],
            )
            .map_err(|e| format!("queue code_graph_build with mode: {}", e))?;
        Ok(())
    }

    /// The pass shape stored with this project's build row (v0.2.107 U-1),
    /// or `None` when the row has none or does not exist.
    pub fn code_graph_build_pending_mode(
        &self,
        project_id: &str,
    ) -> Result<Option<String>, String> {
        let guard = self.lock();
        guard
            .query_row(
                "SELECT pending_mode FROM code_graph_builds WHERE project_id = ?1",
                params![project_id],
                |r| r.get::<_, Option<String>>(0),
            )
            .optional()
            .map(Option::flatten)
            .map_err(|e| format!("read code_graph_build pending_mode: {}", e))
    }

    /// Boot step (v0.2.107 U-1): put every LAUNCHER-run `running` row that
    /// still carries a decided pass shape back to `pending`, so
    /// `resume_pending_builds` re-runs it with that shape instead of the
    /// orphan sweep failing it. Such a row is a post-bundle pass the launcher
    /// owed and lost to its own restart — most of them never left the
    /// admission queue (the row reads `running` with a "queued" phase while
    /// it waits) — and failing it would turn an owed forced walk into a Retry
    /// that runs without `--force-rewalk`. Rows without a shape (first
    /// builds, user re-analyses) and detached (pid-bearing) rows are left to
    /// the existing sweeps, unchanged. Call BEFORE
    /// [`Self::mark_orphaned_running_code_graph_builds_failed`]. Returns the
    /// requeued project ids.
    ///
    /// Bounded (audit N-1): a row is requeued only while
    /// [`boot_requeue_allowed`] says so for its `pending_requeues` count, and
    /// each requeue increments that count in the row itself (it must survive
    /// the very restart it counts). A row at [`MAX_BOOT_REQUEUES`] — or one
    /// whose count cannot be read — stays `running` and the orphan sweep fails
    /// it with the Retry message, as before U-1, so a walk that takes the
    /// launcher down is not re-run at every start. Such a row KEEPS its
    /// `pending_mode` (the sweep does not touch it), which is what lets
    /// `rebuild_code_graph` (Retry) run an owed forced walk as a forced walk.
    pub fn requeue_interrupted_decided_code_graph_builds(&self) -> Result<Vec<String>, String> {
        let guard = self.lock();
        let rows: Vec<(String, Option<u32>)> = {
            let mut stmt = guard
                .prepare(
                    "SELECT project_id, pending_requeues FROM code_graph_builds
                      WHERE status = 'running' AND pid IS NULL AND pending_mode IS NOT NULL",
                )
                .map_err(|e| format!("prepare list interrupted decided builds: {}", e))?;
            let mapped = stmt
                .query_map([], |r| {
                    // Per-row tolerance: a count of the wrong type or out of
                    // range reads as None (= at the cap), never an error that
                    // would abort the whole requeue.
                    let count = r
                        .get_ref(1)
                        .ok()
                        .and_then(|v| v.as_i64().ok())
                        .and_then(|n| u32::try_from(n).ok());
                    Ok((r.get::<_, String>(0)?, count))
                })
                .map_err(|e| format!("query interrupted decided builds: {}", e))?;
            mapped
                .collect::<Result<Vec<_>, _>>()
                .map_err(|e| format!("collect interrupted decided builds: {}", e))?
        };
        let mut ids = Vec::new();
        for (project_id, count) in rows {
            if !boot_requeue_allowed(count) {
                continue;
            }
            let next = count.map_or(MAX_BOOT_REQUEUES, |c| c + 1);
            let affected = guard
                .execute(
                    "UPDATE code_graph_builds
                        SET status = 'pending', heartbeat_at = NULL, pending_requeues = ?2
                      WHERE project_id = ?1 AND status = 'running' AND pid IS NULL
                        AND pending_mode IS NOT NULL",
                    params![project_id, i64::from(next)],
                )
                .map_err(|e| format!("requeue interrupted decided build {}: {}", project_id, e))?;
            if affected > 0 {
                ids.push(project_id);
            }
        }
        Ok(ids)
    }

    pub fn get_code_graph_build(
        &self,
        project_id: &str,
    ) -> Result<Option<CodeGraphBuildRow>, String> {
        let guard = self.lock();
        guard
            .query_row(
                "SELECT project_id, status, started_at, finished_at, duration_ms,
                        files_analyzed, languages, joern_used, error_message, log_tail, pid,
                        heartbeat_at
                 FROM code_graph_builds
                 WHERE project_id = ?1",
                params![project_id],
                row_to_build,
            )
            .optional()
            .map_err(|e| format!("get code_graph_build: {}", e))
    }

    /// BUG 2 (v0.2.89): stamp `heartbeat_at = now` on this project's
    /// LAUNCHER-spawned RUNNING row. Status-guarded (a post-terminal tick
    /// is a no-op) AND `pid IS NULL`-guarded: if a detached walk
    /// (install.py resync) re-registered the row mid-build, the launcher
    /// ticker must not stamp liveness onto a row it no longer drives —
    /// detached rows are reconciled by the pid-aliveness sweep instead.
    /// Twin of `touch_kg_sync_heartbeat`. Returns rows affected.
    pub fn touch_code_graph_build_heartbeat(&self, project_id: &str) -> Result<usize, String> {
        let now_ms = chrono::Utc::now().timestamp_millis();
        let guard = self.lock();
        guard
            .execute(
                "UPDATE code_graph_builds SET heartbeat_at = ?1
                  WHERE project_id = ?2 AND status = 'running' AND pid IS NULL",
                params![now_ms, project_id],
            )
            .map_err(|e| format!("touch code_graph_build heartbeat: {}", e))
    }

    /// BUG 2 (v0.2.89): flip LAUNCHER-spawned RUNNING rows whose liveness
    /// stamp is older than `stale_secs` to 'failed'. Twin of
    /// `mark_stale_running_kg_syncs_failed` — the SQL predicate MUST match
    /// `kg_syncs::heartbeat_is_stale`. Restricted to `pid IS NULL`:
    /// detached (pid-bearing) walks have no launcher ticker, so judging
    /// them by heartbeat would false-fail every live detached walk; their
    /// death detection is `sweep_dead_detached_code_graph_builds`.
    /// `only_project` scopes the flip for the read-time guard; `None`
    /// sweeps (the 5-min sweeper).
    pub fn mark_stale_running_code_graph_builds_failed(
        &self,
        stale_secs: u64,
        error_message: &str,
        only_project: Option<&str>,
    ) -> Result<usize, String> {
        let now_ms = chrono::Utc::now().timestamp_millis();
        let cutoff_ms = now_ms.saturating_sub((stale_secs as i64).saturating_mul(1000));
        let guard = self.lock();
        let affected = guard
            .execute(
                "UPDATE code_graph_builds
                    SET status = 'failed',
                        finished_at = ?1,
                        duration_ms = CASE
                            WHEN started_at IS NOT NULL THEN ?1 - started_at
                            ELSE NULL
                        END,
                        error_message = ?2
                  WHERE status = 'running'
                    AND pid IS NULL
                    AND COALESCE(heartbeat_at, started_at, 0) < ?3
                    AND (?4 IS NULL OR project_id = ?4)",
                params![now_ms, error_message, cutoff_ms, only_project],
            )
            .map_err(|e| format!("mark stale running code_graph_builds failed: {}", e))?;
        Ok(affected)
    }

    /// Project IDs whose most recent recorded status is 'pending'. Used
    /// at startup to recover from a launcher crash mid-build (we requeue
    /// the build) and by anyone wanting to know what's queued.
    ///
    /// Note: 'running' is intentionally NOT included here. A 'running'
    /// row after a launcher crash is a stale ghost (the subprocess is
    /// dead). Rebuild-on-startup logic should treat such rows as failed
    /// via `mark_orphaned_running_code_graph_builds_failed` so the GUI
    /// banner shows the broken lifecycle with a Retry button — silent
    /// re-spawn would mask the underlying crash.
    ///
    /// Wired at launcher boot (2026-05-12): see `lib.rs setup()` →
    /// `codegraph::resume_pending_builds`. Pre-2026-05-12 this function
    /// had a `#[allow(dead_code)]` and a "TODO: wire" docstring; both
    /// are gone now that the boot-time resume pass is live.
    pub fn list_pending_code_graph_builds(&self) -> Result<Vec<String>, String> {
        let guard = self.lock();
        let mut stmt = guard
            .prepare(
                "SELECT project_id FROM code_graph_builds
                 WHERE status = 'pending' ORDER BY started_at ASC",
            )
            .map_err(|e| format!("prepare list pending: {}", e))?;
        let rows = stmt
            .query_map([], |r| r.get::<_, String>(0))
            .map_err(|e| format!("query list pending: {}", e))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("collect list pending: {}", e))
    }

    /// Project IDs whose most recent recorded status is 'running'.
    /// Exposed for unit-test diagnostics — the production sweep path
    /// (`mark_orphaned_running_code_graph_builds_failed`) is a single
    /// UPDATE that doesn't need a pre-list. Used by the resume-after-
    /// crash tests to assert the fixture row selection.
    ///
    /// Mirrors the test-only `Db::list_orphaned_running_kg_syncs`.
    #[cfg(test)]
    pub fn list_orphaned_running_code_graph_builds(&self) -> Result<Vec<String>, String> {
        let guard = self.lock();
        let mut stmt = guard
            .prepare(
                "SELECT project_id FROM code_graph_builds
                 WHERE status = 'running' ORDER BY started_at ASC",
            )
            .map_err(|e| format!("prepare list running code_graph_builds: {}", e))?;
        let rows = stmt
            .query_map([], |r| r.get::<_, String>(0))
            .map_err(|e| format!("query list running code_graph_builds: {}", e))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("collect list running code_graph_builds: {}", e))
    }

    /// Single-statement update: flip every LAUNCHER-SPAWNED row currently
    /// in status='running' (pid IS NULL) to status='failed' with a fixed
    /// error message + finished_at=now. Used by the launcher-startup
    /// sweep. Returns rows-affected.
    ///
    /// R-4 (v0.2.73): restricted to `pid IS NULL`. A 'running' row that
    /// CARRIES a pid belongs to a detached analyzer (install.py resync)
    /// that legitimately survives launcher restarts — those rows are
    /// reconciled by `sweep_dead_detached_code_graph_builds` (pid
    /// aliveness-aware) instead of being blanket-failed at boot.
    ///
    /// Mirrors `Db::mark_orphaned_running_kg_syncs_failed`.
    pub fn mark_orphaned_running_code_graph_builds_failed(
        &self,
        error_message: &str,
    ) -> Result<usize, String> {
        let now_ms = chrono::Utc::now().timestamp_millis();
        let guard = self.lock();
        let affected = guard
            .execute(
                "UPDATE code_graph_builds
                    SET status = 'failed',
                        finished_at = ?1,
                        duration_ms = CASE
                            WHEN started_at IS NOT NULL THEN ?1 - started_at
                            ELSE NULL
                        END,
                        error_message = ?2
                  WHERE status = 'running' AND pid IS NULL",
                params![now_ms, error_message],
            )
            .map_err(|e| format!("mark orphaned running code_graph_builds failed: {}", e))?;
        Ok(affected)
    }

    /// R-4 (v0.2.73): reconcile DETACHED 'running' rows (pid IS NOT NULL)
    /// against actual process liveness.
    ///
    /// v0.2.91 (#31): a healthy walk now finalizes its own row through
    /// `finalize_detached_code_graph_build` BEFORE the driver exits, so a
    /// row this sweep still sees as 'running' with a dead pid genuinely
    /// "died or lost" — the flip below is no longer ambiguous about
    /// success-exits (which used to be false-failed for lack of a terminal
    /// report). The sweep itself is unchanged on purpose: it remains the
    /// authority for TRUE deaths (pid gone AND no terminal status).
    ///
    /// For each such row, `is_pid_alive` decides:
    ///   * alive → leave alone (the detached walk is still working; it
    ///     survives launcher restarts by design).
    ///   * positively dead → flip to 'failed' with a message naming the
    ///     pid, so the GUI shows the broken walk with a Retry button and
    ///     the silent-death case (RT-5: a P7 resync died mid-walk leaving
    ///     ~6.2k stale rows with zero signal) becomes visible.
    ///   * pid out of u32 range (corrupt row) → CONSERVATIVE leave-alone;
    ///     we cannot positively confirm deadness, and a false 'failed' on
    ///     a live walk is worse than a stale pill.
    ///
    /// `is_pid_alive` is injected so unit tests can simulate dead/alive
    /// pids without real processes; production passes
    /// `vct_launcher_core::process::pid_is_alive`.
    ///
    /// Returns the project_ids whose rows were flipped to 'failed'.
    pub fn sweep_dead_detached_code_graph_builds(
        &self,
        is_pid_alive: impl Fn(u32) -> bool,
    ) -> Result<Vec<String>, String> {
        // Snapshot (project_id, pid) pairs first; decide + update per row.
        let rows: Vec<(String, i64)> = {
            let guard = self.lock();
            let mut stmt = guard
                .prepare(
                    "SELECT project_id, pid FROM code_graph_builds
                     WHERE status = 'running' AND pid IS NOT NULL",
                )
                .map_err(|e| format!("prepare list detached running builds: {}", e))?;
            let mapped = stmt
                .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))
                .map_err(|e| format!("query detached running builds: {}", e))?;
            mapped
                .collect::<Result<Vec<_>, _>>()
                .map_err(|e| format!("collect detached running builds: {}", e))?
        };

        let mut failed = Vec::new();
        for (project_id, pid) in rows {
            let pid_u32 = match u32::try_from(pid) {
                Ok(p) => p,
                // Corrupt/out-of-range pid: cannot positively confirm
                // deadness → leave the row alone (conservative default).
                Err(_) => continue,
            };
            if is_pid_alive(pid_u32) {
                continue;
            }
            let now_ms = chrono::Utc::now().timestamp_millis();
            let msg = format!(
                "detached analyzer process (pid {}) is no longer running; \
                 the walk died before completing — click Re-analyze (or re-run \
                 the update resync) to finish it",
                pid_u32
            );
            let guard = self.lock();
            guard
                .execute(
                    "UPDATE code_graph_builds
                        SET status = 'failed',
                            finished_at = ?1,
                            duration_ms = CASE
                                WHEN started_at IS NOT NULL THEN ?1 - started_at
                                ELSE NULL
                            END,
                            error_message = ?2
                      WHERE project_id = ?3 AND status = 'running'",
                    params![now_ms, msg, project_id],
                )
                .map_err(|e| format!("fail dead detached build {}: {}", project_id, e))?;
            failed.push(project_id);
        }
        Ok(failed)
    }
}

/// The latest "files n / N" report of a DETACHED walk, as the hub stored it
/// (`code_graph_builds.progress_json`, migration 056).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DetachedWalkProgress {
    /// The driver pid the report came from (the pid the row was registered with).
    pub pid: i64,
    /// Files finished so far.
    pub seen: u64,
    /// Files the walk dispatched — the analyzer's own total, always > 0.
    pub total: u64,
    /// What the analyzer was doing ("Analyzing src/foo.py").
    #[serde(default)]
    pub detail: Option<String>,
    /// A stage that is not a file ("cross-references").
    #[serde(default)]
    pub phase: Option<String>,
    /// When the hub stored it (epoch ms).
    pub at: i64,
}

/// Cap on the stored `detail` (one display line).
pub const PROGRESS_DETAIL_MAX_CHARS: usize = 200;

/// PURE: is a stored report about the walk the row describes NOW? Only a
/// running row with the same pid, and a report stored after that walk
/// started. Everything else (a terminal row, a launcher-run build, a later
/// walk's row still carrying an older walk's report) reads as "no report".
pub fn progress_describes_row(
    progress: &DetachedWalkProgress,
    row_status: &str,
    row_pid: Option<i64>,
    row_started_at: Option<i64>,
) -> bool {
    row_status == status::RUNNING
        && progress.total > 0
        && row_pid == Some(progress.pid)
        && row_started_at.is_none_or(|started| progress.at >= started)
}

impl Db {
    /// Store a detached walk's "files n / N" report on ITS running row
    /// (`project_id` + `status = 'running'` + `pid`), and `seen` in
    /// `files_analyzed`. Returns whether a row took it: a report whose pid
    /// no longer matches the running row (the walk finished, or another walk
    /// superseded it) changes nothing — the same guard as the terminal
    /// report. `total == 0` is refused: a report without a real total is not
    /// stored.
    pub fn record_detached_code_graph_build_progress(
        &self,
        project_id: &str,
        pid: u32,
        seen: u64,
        total: u64,
        detail: Option<&str>,
        phase: Option<&str>,
    ) -> Result<bool, String> {
        if total == 0 {
            return Err("a code-graph progress report needs a total > 0".to_string());
        }
        let clean = |s: Option<&str>| {
            s.map(str::trim).filter(|t| !t.is_empty()).map(|t| {
                t.chars()
                    .take(PROGRESS_DETAIL_MAX_CHARS)
                    .collect::<String>()
            })
        };
        let seen = seen.min(total);
        let progress = DetachedWalkProgress {
            pid: pid as i64,
            seen,
            total,
            detail: clean(detail),
            phase: clean(phase),
            at: chrono::Utc::now().timestamp_millis(),
        };
        let json = serde_json::to_string(&progress)
            .map_err(|e| format!("encode code-graph progress: {}", e))?;
        let guard = self.lock();
        let affected = guard
            .execute(
                "UPDATE code_graph_builds
                    SET files_analyzed = ?1,
                        progress_json  = ?2
                  WHERE project_id = ?3 AND status = 'running' AND pid = ?4",
                params![
                    u32::try_from(seen).unwrap_or(u32::MAX),
                    json,
                    project_id,
                    pid as i64
                ],
            )
            .map_err(|e| format!("record detached code_graph_build progress: {}", e))?;
        Ok(affected > 0)
    }

    /// The live report of the detached walk `project_id`'s row describes
    /// right now, or `None` (see [`progress_describes_row`]; an unparseable
    /// stored value is `None` too).
    pub fn detached_code_graph_build_progress(
        &self,
        project_id: &str,
    ) -> Result<Option<DetachedWalkProgress>, String> {
        type Stored = (String, Option<i64>, Option<i64>, Option<String>);
        let guard = self.lock();
        let stored: Option<Stored> = guard
            .query_row(
                "SELECT status, pid, started_at, progress_json FROM code_graph_builds
                 WHERE project_id = ?1",
                params![project_id],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .optional()
            .map_err(|e| format!("read code_graph_build progress: {}", e))?;
        let Some((row_status, row_pid, started_at, Some(json))) = stored else {
            return Ok(None);
        };
        Ok(serde_json::from_str::<DetachedWalkProgress>(&json)
            .ok()
            .filter(|p| progress_describes_row(p, &row_status, row_pid, started_at)))
    }

    /// Project ids whose row is a RUNNING DETACHED walk (`pid IS NOT NULL`) —
    /// what the launcher's detached-walk watcher follows.
    pub fn list_running_detached_code_graph_builds(&self) -> Result<Vec<String>, String> {
        let guard = self.lock();
        let mut stmt = guard
            .prepare(
                "SELECT project_id FROM code_graph_builds
                 WHERE status = 'running' AND pid IS NOT NULL
                 ORDER BY project_id",
            )
            .map_err(|e| format!("list running detached code_graph_builds: {}", e))?;
        let rows = stmt
            .query_map([], |r| r.get::<_, String>(0))
            .map_err(|e| format!("list running detached code_graph_builds: {}", e))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("list running detached code_graph_builds: {}", e))
    }
}

fn row_to_build(row: &rusqlite::Row<'_>) -> rusqlite::Result<CodeGraphBuildRow> {
    let langs_json: Option<String> = row.get(6)?;
    let languages: Option<Vec<String>> = langs_json
        .as_deref()
        .and_then(|s| serde_json::from_str(s).ok());
    let joern_int: i64 = row.get(7)?;
    Ok(CodeGraphBuildRow {
        project_id: row.get(0)?,
        status: row.get(1)?,
        started_at: row.get(2)?,
        finished_at: row.get(3)?,
        duration_ms: row.get(4)?,
        files_analyzed: row.get::<_, i64>(5)? as u32,
        languages,
        joern_used: joern_int != 0,
        error_message: row.get(8)?,
        log_tail: row.get(9)?,
        pid: row.get(10)?,
        heartbeat_at: row.get(11)?,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::db::models::ProjectHost;

    /// Platform-aware placeholder folder path for fixtures. Tests only
    /// store this in the `folder_path` SQL column for uniqueness / round-
    /// trip checks — they never touch disk — but a string like `/tmp/x`
    /// looks ambiguous on Windows where `Path::new("/tmp/x")` is parsed
    /// as relative-ish. Pick a host-appropriate fake.
    fn fixture_path(suffix: &str) -> String {
        if cfg!(windows) {
            format!(r"C:\tmp\{}", suffix)
        } else {
            format!("/tmp/{}", suffix)
        }
    }

    fn fresh_db_with_project() -> (Db, String) {
        let db = Db::open_in_memory().expect("in-memory db");
        let id = uuid::Uuid::new_v4().to_string();
        let slug = db.generate_unique_slug("Test").unwrap();
        let folder = fixture_path("whatever");
        db.insert_project(&id, "Test", &folder, ProjectHost::Base, &slug)
            .unwrap();
        (db, id)
    }

    // ─── detached-walk progress (migration 056) ──────────────────────────

    #[test]
    fn a_progress_report_lands_on_the_walks_own_running_row() {
        let (db, id) = fresh_db_with_project();
        assert!(db
            .register_running_code_graph_build(&id, 4242, |_| false)
            .unwrap());
        assert_eq!(db.detached_code_graph_build_progress(&id).unwrap(), None);

        assert!(db
            .record_detached_code_graph_build_progress(
                &id,
                4242,
                1120,
                3310,
                Some("  Analyzing a/b.py "),
                None
            )
            .unwrap());
        let p = db
            .detached_code_graph_build_progress(&id)
            .unwrap()
            .expect("a live report");
        assert_eq!((p.pid, p.seen, p.total), (4242, 1120, 3310));
        assert_eq!(p.detail.as_deref(), Some("Analyzing a/b.py"));
        assert_eq!(p.phase, None);
        // The existing column the GUI already reads follows the counter.
        let row = db.get_code_graph_build(&id).unwrap().unwrap();
        assert_eq!(row.files_analyzed, 1120);
        assert_eq!(row.status, status::RUNNING);
        assert_eq!(
            db.list_running_detached_code_graph_builds().unwrap(),
            vec![id.clone()]
        );
    }

    #[test]
    fn a_report_from_another_pid_or_for_a_finished_walk_changes_nothing() {
        let (db, id) = fresh_db_with_project();
        db.register_running_code_graph_build(&id, 4242, |_| false)
            .unwrap();
        // Another driver's pid: refused, the row is untouched.
        assert!(!db
            .record_detached_code_graph_build_progress(&id, 9999, 5, 10, None, None)
            .unwrap());
        assert_eq!(
            db.get_code_graph_build(&id)
                .unwrap()
                .unwrap()
                .files_analyzed,
            0
        );
        // No total: refused loudly, never stored.
        assert!(db
            .record_detached_code_graph_build_progress(&id, 4242, 5, 0, None, None)
            .is_err());

        db.record_detached_code_graph_build_progress(&id, 4242, 5, 10, None, None)
            .unwrap();
        assert!(db
            .finalize_detached_code_graph_build(
                &id,
                4242,
                status::SUCCESS,
                10,
                None,
                None,
                None,
                None
            )
            .unwrap());
        // A late report after the terminal write: no row takes it, and the
        // stored one is no longer shown (the row is not running).
        assert!(!db
            .record_detached_code_graph_build_progress(&id, 4242, 9, 10, None, None)
            .unwrap());
        assert_eq!(db.detached_code_graph_build_progress(&id).unwrap(), None);
        assert_eq!(
            db.get_code_graph_build(&id)
                .unwrap()
                .unwrap()
                .files_analyzed,
            10
        );
        assert!(db
            .list_running_detached_code_graph_builds()
            .unwrap()
            .is_empty());
    }

    #[test]
    fn an_older_walks_report_is_never_shown_for_a_later_walk() {
        let (db, id) = fresh_db_with_project();
        db.register_running_code_graph_build(&id, 4242, |_| false)
            .unwrap();
        db.record_detached_code_graph_build_progress(&id, 4242, 5, 10, None, None)
            .unwrap();
        // A new walk registers on the same row (the old driver is dead); no
        // writer cleared the column, the reader must not trust it.
        assert!(db
            .register_running_code_graph_build(&id, 5151, |_| false)
            .unwrap());
        assert_eq!(db.detached_code_graph_build_progress(&id).unwrap(), None);
        // A launcher-run build's row (pid NULL) never shows a report either.
        db.upsert_code_graph_build(
            &id,
            status::RUNNING,
            Some(1),
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        assert_eq!(db.detached_code_graph_build_progress(&id).unwrap(), None);
        assert!(db
            .list_running_detached_code_graph_builds()
            .unwrap()
            .is_empty());
    }

    #[test]
    fn progress_describes_row_is_strict() {
        let p = DetachedWalkProgress {
            pid: 7,
            seen: 1,
            total: 2,
            detail: None,
            phase: None,
            at: 1_000,
        };
        assert!(progress_describes_row(
            &p,
            status::RUNNING,
            Some(7),
            Some(900)
        ));
        assert!(progress_describes_row(&p, status::RUNNING, Some(7), None));
        assert!(!progress_describes_row(
            &p,
            status::RUNNING,
            Some(8),
            Some(900)
        ));
        assert!(!progress_describes_row(
            &p,
            status::RUNNING,
            None,
            Some(900)
        ));
        assert!(!progress_describes_row(
            &p,
            status::SUCCESS,
            Some(7),
            Some(900)
        ));
        // Stored before this walk started: an older walk's report.
        assert!(!progress_describes_row(
            &p,
            status::RUNNING,
            Some(7),
            Some(1_001)
        ));
        let no_total = DetachedWalkProgress { total: 0, ..p };
        assert!(!progress_describes_row(
            &no_total,
            status::RUNNING,
            Some(7),
            None
        ));
    }

    #[test]
    fn a_long_detail_is_cut_and_seen_never_passes_the_total() {
        let (db, id) = fresh_db_with_project();
        db.register_running_code_graph_build(&id, 1, |_| false)
            .unwrap();
        let long = "x".repeat(1000);
        db.record_detached_code_graph_build_progress(
            &id,
            1,
            99,
            10,
            Some(&long),
            Some("cross-references"),
        )
        .unwrap();
        let p = db.detached_code_graph_build_progress(&id).unwrap().unwrap();
        assert_eq!((p.seen, p.total), (10, 10));
        assert_eq!(p.detail.unwrap().chars().count(), PROGRESS_DETAIL_MAX_CHARS);
        assert_eq!(p.phase.as_deref(), Some("cross-references"));
    }

    #[test]
    fn upsert_then_get_round_trips_all_fields() {
        let (db, pid) = fresh_db_with_project();
        let langs = vec!["py".to_string(), "ts".to_string()];
        db.upsert_code_graph_build(
            &pid,
            status::SUCCESS,
            Some(1000),
            Some(2500),
            Some(1500),
            42,
            Some(&langs),
            true,
            None,
            Some("ok"),
        )
        .unwrap();

        let got = db.get_code_graph_build(&pid).unwrap().expect("row exists");
        assert_eq!(got.status, "success");
        assert_eq!(got.started_at, Some(1000));
        assert_eq!(got.finished_at, Some(2500));
        assert_eq!(got.duration_ms, Some(1500));
        assert_eq!(got.files_analyzed, 42);
        assert_eq!(got.languages.as_deref().unwrap(), ["py", "ts"]);
        assert!(got.joern_used);
        assert_eq!(got.error_message, None);
        assert_eq!(got.log_tail.as_deref(), Some("ok"));
    }

    #[test]
    fn upsert_overwrites_on_state_transition() {
        let (db, pid) = fresh_db_with_project();
        db.upsert_code_graph_build(
            &pid,
            status::PENDING,
            Some(1),
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        db.upsert_code_graph_build(
            &pid,
            status::RUNNING,
            Some(1),
            None,
            None,
            5,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        db.upsert_code_graph_build(
            &pid,
            status::SUCCESS,
            Some(1),
            Some(100),
            Some(99),
            10,
            Some(&["py".to_string()]),
            false,
            None,
            Some("done"),
        )
        .unwrap();

        let got = db.get_code_graph_build(&pid).unwrap().unwrap();
        assert_eq!(got.status, "success");
        assert_eq!(got.files_analyzed, 10);
    }

    #[test]
    fn invalid_status_rejected_with_clear_error() {
        let (db, pid) = fresh_db_with_project();
        let err = db
            .upsert_code_graph_build(&pid, "borked", None, None, None, 0, None, false, None, None)
            .expect_err("must reject");
        assert!(err.contains("borked"));
    }

    #[test]
    fn log_tail_truncated_to_4kb() {
        let (db, pid) = fresh_db_with_project();
        let big = "x".repeat(10_000);
        db.upsert_code_graph_build(
            &pid,
            status::SUCCESS,
            Some(1),
            Some(1),
            Some(0),
            0,
            None,
            false,
            None,
            Some(&big),
        )
        .unwrap();
        let got = db.get_code_graph_build(&pid).unwrap().unwrap();
        let tail = got.log_tail.unwrap();
        // Truncated tail should be ≤ 4KB + a couple bytes for the leading marker.
        assert!(
            tail.len() <= LOG_TAIL_MAX_BYTES + 8,
            "expected truncation, got {} bytes",
            tail.len()
        );
        assert!(tail.starts_with('…'), "expected leading ellipsis marker");
    }

    #[test]
    fn list_pending_returns_only_pending_rows() {
        let db = Db::open_in_memory().unwrap();
        for (i, (name, st)) in [
            ("A", status::PENDING),
            ("B", status::RUNNING),
            ("C", status::SUCCESS),
            ("D", status::PENDING),
        ]
        .iter()
        .enumerate()
        {
            let id = uuid::Uuid::new_v4().to_string();
            let slug = db.generate_unique_slug(name).unwrap();
            // folder_path has a UNIQUE index in the projects schema —
            // give each row a distinct path.
            let folder = fixture_path(&format!("cgbuild-{}", i));
            db.insert_project(&id, name, &folder, ProjectHost::Base, &slug)
                .unwrap();
            db.upsert_code_graph_build(&id, st, Some(0), None, None, 0, None, false, None, None)
                .unwrap();
        }
        let pending = db.list_pending_code_graph_builds().unwrap();
        assert_eq!(pending.len(), 2);
    }

    // ─── Resume-after-crash helpers (boot-time sweep, 2026-05-12) ────────

    /// Build a fixture with multiple projects across different build states
    /// so the list_* + sweep helpers can be exercised. Mirrors the
    /// `fresh_db_with_mixed_states` fixture in `kg_syncs.rs`.
    fn fresh_db_with_mixed_build_states() -> (Db, std::collections::HashMap<&'static str, String>) {
        let db = Db::open_in_memory().expect("in-memory db");
        let mut ids = std::collections::HashMap::new();
        for (idx, (label, st)) in [
            ("pending_a", status::PENDING),
            ("pending_b", status::PENDING),
            ("running_a", status::RUNNING),
            ("success_a", status::SUCCESS),
            ("failed_a", status::FAILED),
            ("skipped_a", status::SKIPPED),
        ]
        .iter()
        .enumerate()
        {
            let id = uuid::Uuid::new_v4().to_string();
            let slug = db.generate_unique_slug(label).unwrap();
            let folder = fixture_path(&format!("cgbuild-mixed-{}", idx));
            db.insert_project(&id, label, &folder, ProjectHost::Base, &slug)
                .unwrap();
            // started_at = idx for deterministic ASC sort.
            db.upsert_code_graph_build(
                &id,
                st,
                Some(idx as i64),
                None,
                None,
                0,
                None,
                false,
                None,
                None,
            )
            .unwrap();
            ids.insert(*label, id);
        }
        (db, ids)
    }

    #[test]
    fn list_orphaned_running_code_graph_builds_returns_only_running() {
        let (db, ids) = fresh_db_with_mixed_build_states();
        let running = db.list_orphaned_running_code_graph_builds().unwrap();
        assert_eq!(running.len(), 1);
        assert_eq!(&running[0], ids.get("running_a").unwrap());
    }

    #[test]
    fn mark_orphaned_running_code_graph_builds_flips_to_failed() {
        let (db, ids) = fresh_db_with_mixed_build_states();
        assert_eq!(
            db.list_orphaned_running_code_graph_builds().unwrap().len(),
            1
        );

        let n = db
            .mark_orphaned_running_code_graph_builds_failed(
                "launcher crashed mid-run; click Retry to re-run",
            )
            .unwrap();
        assert_eq!(n, 1);

        let row = db
            .get_code_graph_build(ids.get("running_a").unwrap())
            .unwrap()
            .expect("row still exists");
        assert_eq!(row.status, "failed");
        assert!(row
            .error_message
            .as_deref()
            .unwrap_or("")
            .contains("launcher crashed"));
        assert!(row.finished_at.is_some());

        // Other states left untouched.
        let pending = db
            .get_code_graph_build(ids.get("pending_a").unwrap())
            .unwrap()
            .unwrap();
        assert_eq!(pending.status, "pending");
        let success = db
            .get_code_graph_build(ids.get("success_a").unwrap())
            .unwrap()
            .unwrap();
        assert_eq!(success.status, "success");
        // No more orphans.
        assert!(db
            .list_orphaned_running_code_graph_builds()
            .unwrap()
            .is_empty());
    }

    #[test]
    fn mark_orphaned_running_code_graph_builds_no_op_when_empty() {
        let (db, _) = fresh_db_with_project();
        let n = db
            .mark_orphaned_running_code_graph_builds_failed("ignored")
            .unwrap();
        assert_eq!(n, 0);
    }

    // ─── R-4 (v0.2.73): detached-walk registration + pid-aware sweep ────

    /// The hub endpoint's writer: a fresh 'running' row carrying the
    /// detached analyzer's pid, terminal fields cleared.
    #[test]
    fn register_running_writes_running_row_with_pid() {
        let (db, pid_str) = fresh_db_with_project();
        // Seed a prior terminal row so we prove the re-registration
        // clears it (fresh walk supersedes the previous outcome).
        db.upsert_code_graph_build(
            &pid_str,
            status::SUCCESS,
            Some(1),
            Some(2),
            Some(1),
            9,
            None,
            false,
            None,
            Some("old"),
        )
        .unwrap();

        assert!(db
            .register_running_code_graph_build(&pid_str, 424242, |_| false)
            .unwrap());

        let row = db.get_code_graph_build(&pid_str).unwrap().unwrap();
        assert_eq!(row.status, "running");
        assert_eq!(row.pid, Some(424242));
        assert!(row.started_at.is_some(), "started_at stamped");
        assert_eq!(row.finished_at, None, "terminal fields cleared");
        assert_eq!(row.error_message, None);
        assert_eq!(row.log_tail, None);
        assert_eq!(row.files_analyzed, 0);
    }

    /// v0.2.106 fix round 1 (U1-1), in the real order: driver A registers,
    /// twin driver B's spawn registers while A is alive (refused — A's row
    /// stays), B skips, A posts success → the row ends `success`, never the
    /// sweep's "died before completing". Red-proof: drop the live-walk check
    /// → B's pid takes the row, A's finalize matches nothing, the sweep of
    /// the dead pid B writes `failed`.
    #[test]
    fn a_twin_registration_never_steals_a_live_walks_row() {
        let (db, id) = fresh_db_with_project();
        let a: u32 = 41_001;
        let b: u32 = 41_002;
        let alive_a = |p: u32| p == a;
        assert!(db
            .register_running_code_graph_build(&id, a, alive_a)
            .unwrap());
        assert!(!db
            .register_running_code_graph_build(&id, b, alive_a)
            .unwrap());
        assert_eq!(
            db.get_code_graph_build(&id).unwrap().unwrap().pid,
            Some(i64::from(a))
        );
        assert!(db
            .finalize_detached_code_graph_build(
                &id,
                a,
                status::SUCCESS,
                3,
                Some(5),
                None,
                None,
                None
            )
            .unwrap());
        assert!(db
            .sweep_dead_detached_code_graph_builds(|_| false)
            .unwrap()
            .is_empty());
        assert_eq!(
            db.get_code_graph_build(&id).unwrap().unwrap().status,
            status::SUCCESS
        );
    }

    /// Act + leave-alone for the supersede decision: a running row whose pid
    /// is DEAD (a crashed driver) is superseded; a launcher-owned running
    /// row (pid NULL) is kept while its heartbeat is fresh and superseded
    /// once it is older than the launcher's stale floor (a ghost).
    #[test]
    fn registration_supersedes_only_a_dead_or_ghost_running_row() {
        let (db, id) = fresh_db_with_project();
        assert!(db
            .register_running_code_graph_build(&id, 50, |_| false)
            .unwrap());
        assert!(db
            .register_running_code_graph_build(&id, 51, |_| false)
            .unwrap());
        assert_eq!(db.get_code_graph_build(&id).unwrap().unwrap().pid, Some(51));

        let now = chrono::Utc::now().timestamp_millis();
        db.upsert_code_graph_build(
            &id,
            status::RUNNING,
            Some(now),
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        assert!(!db
            .register_running_code_graph_build(&id, 52, |_| false)
            .unwrap());
        assert_eq!(db.get_code_graph_build(&id).unwrap().unwrap().pid, None);

        let old = now - (super::super::kg_syncs::HEARTBEAT_STALE_FLOOR_SECS as i64 + 60) * 1000;
        db.upsert_code_graph_build(
            &id,
            status::RUNNING,
            Some(old),
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        assert!(db
            .register_running_code_graph_build(&id, 52, |_| false)
            .unwrap());
        assert_eq!(db.get_code_graph_build(&id).unwrap().unwrap().pid, Some(52));
    }

    /// The legacy (launcher-spawned) upsert CLEARS pid: a launcher-driven
    /// transition superseding a detached-walk row must not leave the
    /// stale pid attached (the sweep would aliveness-check the wrong
    /// process).
    #[test]
    fn legacy_upsert_clears_pid() {
        let (db, pid_str) = fresh_db_with_project();
        assert!(db
            .register_running_code_graph_build(&pid_str, 555, |_| false)
            .unwrap());
        assert_eq!(
            db.get_code_graph_build(&pid_str).unwrap().unwrap().pid,
            Some(555)
        );

        db.upsert_code_graph_build(
            &pid_str,
            status::RUNNING,
            Some(10),
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();

        let row = db.get_code_graph_build(&pid_str).unwrap().unwrap();
        assert_eq!(row.pid, None, "legacy upsert must clear pid");
    }

    /// Boot ghost-sweep must SKIP detached rows: a 'running' row with a
    /// pid belongs to a process that survives launcher restarts.
    #[test]
    fn orphan_sweep_skips_detached_pid_rows() {
        let (db, ids) = fresh_db_with_mixed_build_states();
        // Add a detached running row alongside the launcher-spawned one.
        let detached = uuid::Uuid::new_v4().to_string();
        let slug = db.generate_unique_slug("detached").unwrap();
        db.insert_project(
            &detached,
            "detached",
            &fixture_path("cgbuild-detached"),
            ProjectHost::Base,
            &slug,
        )
        .unwrap();
        db.register_running_code_graph_build(&detached, std::process::id(), |_| false)
            .unwrap();

        let n = db
            .mark_orphaned_running_code_graph_builds_failed("launcher crashed")
            .unwrap();
        assert_eq!(n, 1, "only the pid-NULL launcher ghost is swept");

        let ghost = db
            .get_code_graph_build(ids.get("running_a").unwrap())
            .unwrap()
            .unwrap();
        assert_eq!(ghost.status, "failed");
        let kept = db.get_code_graph_build(&detached).unwrap().unwrap();
        assert_eq!(
            kept.status, "running",
            "detached (pid-bearing) row must survive the ghost sweep"
        );
    }

    /// Dead-detached sweep: flips only rows whose pid is POSITIVELY dead;
    /// alive pids and launcher (pid-NULL) rows are untouched.
    #[test]
    fn sweep_dead_detached_flips_only_dead_pids() {
        let (db, ids) = fresh_db_with_mixed_build_states();
        let mk = |db: &Db, label: &str, pid: u32| -> String {
            let id = uuid::Uuid::new_v4().to_string();
            let slug = db.generate_unique_slug(label).unwrap();
            db.insert_project(
                &id,
                label,
                &fixture_path(&format!("cgbuild-{}", label)),
                ProjectHost::Base,
                &slug,
            )
            .unwrap();
            db.register_running_code_graph_build(&id, pid, |_| false)
                .unwrap();
            id
        };
        let alive_id = mk(&db, "detached-alive", 1111);
        let dead_id = mk(&db, "detached-dead", 2222);

        // Injected aliveness: 1111 alive, everything else dead.
        let failed = db
            .sweep_dead_detached_code_graph_builds(|pid| pid == 1111)
            .unwrap();
        assert_eq!(
            failed,
            vec![dead_id.clone()],
            "exactly the dead pid's row flips"
        );

        let dead_row = db.get_code_graph_build(&dead_id).unwrap().unwrap();
        assert_eq!(dead_row.status, "failed");
        assert!(
            dead_row
                .error_message
                .as_deref()
                .unwrap_or("")
                .contains("2222"),
            "failure message names the dead pid: {:?}",
            dead_row.error_message
        );
        assert!(dead_row.finished_at.is_some());

        let alive_row = db.get_code_graph_build(&alive_id).unwrap().unwrap();
        assert_eq!(alive_row.status, "running", "alive walk left alone");
        // Launcher-spawned running row (pid NULL) untouched by THIS sweep.
        let ghost = db
            .get_code_graph_build(ids.get("running_a").unwrap())
            .unwrap()
            .unwrap();
        assert_eq!(
            ghost.status, "running",
            "pid-NULL rows are the ghost sweep's job, not the detached sweep's"
        );
    }

    // ─── v0.2.91 (#31): terminal report for detached walks ──────────────

    /// ACT: a successful terminal report finalizes the registered running
    /// row — status/stat fields land, finished_at stamps, the caller's
    /// analyzer wall time wins over the started_at fallback, and the pid
    /// is KEPT (terminal-row provenance; liveness consumers are
    /// status-gated).
    #[test]
    fn finalize_detached_finalizes_matching_running_row() {
        let (db, pid_str) = fresh_db_with_project();
        db.register_running_code_graph_build(&pid_str, 3924749, |_| false)
            .unwrap();

        let langs = vec!["py".to_string()];
        let done = db
            .finalize_detached_code_graph_build(
                &pid_str,
                3924749,
                status::SUCCESS,
                1784,
                Some(180_000),
                Some(&langs),
                None,
                Some("converged: 0 stale rows (analyzer exit 0)"),
            )
            .unwrap();
        assert!(done, "matching running row must finalize");

        let row = db.get_code_graph_build(&pid_str).unwrap().unwrap();
        assert_eq!(row.status, "success");
        assert_eq!(row.files_analyzed, 1784);
        assert_eq!(row.duration_ms, Some(180_000), "caller duration wins");
        assert!(row.finished_at.is_some());
        assert_eq!(row.languages.as_deref().unwrap(), ["py"]);
        assert_eq!(row.error_message, None);
        assert!(row.log_tail.as_deref().unwrap().contains("converged"));
        assert_eq!(
            row.pid,
            Some(3924749),
            "pid kept on the terminal row (detached provenance)"
        );
    }

    /// ACT: the failed terminal report carries the error + zero count.
    /// Missing caller duration falls back to now - started_at.
    #[test]
    fn finalize_detached_failed_records_error_and_duration_fallback() {
        let (db, pid_str) = fresh_db_with_project();
        db.register_running_code_graph_build(&pid_str, 77, |_| false)
            .unwrap();

        let done = db
            .finalize_detached_code_graph_build(
                &pid_str,
                77,
                status::FAILED,
                0,
                None,
                None,
                Some("analyzer exited 4; see the resync log for details"),
                None,
            )
            .unwrap();
        assert!(done);
        let row = db.get_code_graph_build(&pid_str).unwrap().unwrap();
        assert_eq!(row.status, "failed");
        assert_eq!(row.files_analyzed, 0);
        assert!(row
            .error_message
            .as_deref()
            .unwrap_or("")
            .contains("exited 4"));
        assert!(
            row.duration_ms.is_some(),
            "duration falls back to now - started_at"
        );
    }

    /// LEAVE-ALONE: a report whose pid does not match the registered row
    /// (a superseding walk re-registered), or that targets a launcher-owned
    /// (pid-NULL) running row, or an already-terminal row, is a no-op.
    #[test]
    fn finalize_detached_leaves_mismatched_and_terminal_rows_alone() {
        let (db, pid_str) = fresh_db_with_project();

        // Superseded: registered pid differs from the reporting pid.
        db.register_running_code_graph_build(&pid_str, 2222, |_| false)
            .unwrap();
        let done = db
            .finalize_detached_code_graph_build(
                &pid_str,
                1111,
                status::SUCCESS,
                5,
                None,
                None,
                None,
                None,
            )
            .unwrap();
        assert!(
            !done,
            "stale walk's report must not clobber the fresh registration"
        );
        let row = db.get_code_graph_build(&pid_str).unwrap().unwrap();
        assert_eq!(row.status, "running");
        assert_eq!(row.pid, Some(2222));

        // Launcher-owned running row (pid NULL): not the wire's to finalize.
        db.upsert_code_graph_build(
            &pid_str,
            status::RUNNING,
            Some(1),
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        let done = db
            .finalize_detached_code_graph_build(
                &pid_str,
                1111,
                status::SUCCESS,
                5,
                None,
                None,
                None,
                None,
            )
            .unwrap();
        assert!(
            !done,
            "pid-NULL launcher builds are not finalized via the wire"
        );
        assert_eq!(
            db.get_code_graph_build(&pid_str).unwrap().unwrap().status,
            "running"
        );

        // Already terminal: a duplicate report is a no-op.
        db.register_running_code_graph_build(&pid_str, 9, |_| false)
            .unwrap();
        assert!(db
            .finalize_detached_code_graph_build(
                &pid_str,
                9,
                status::SUCCESS,
                5,
                None,
                None,
                None,
                None,
            )
            .unwrap());
        let done = db
            .finalize_detached_code_graph_build(
                &pid_str,
                9,
                status::FAILED,
                0,
                None,
                None,
                Some("late"),
                None,
            )
            .unwrap();
        assert!(!done, "terminal rows never re-finalize");
        assert_eq!(
            db.get_code_graph_build(&pid_str).unwrap().unwrap().status,
            "success"
        );
    }

    /// Vocabulary: the terminal statuses are accepted on the wire writer;
    /// `running` / `pending` / garbage are not. v0.2.106: `skipped` IS a
    /// terminal status — a run a twin walk made unnecessary, reported so the
    /// pid-aliveness sweep does not later fail it.
    #[test]
    fn finalize_detached_rejects_non_terminal_status() {
        let (db, pid_str) = fresh_db_with_project();
        db.register_running_code_graph_build(&pid_str, 5, |_| false)
            .unwrap();
        for bad in ["running", "pending", "borked"] {
            let err = db
                .finalize_detached_code_graph_build(&pid_str, 5, bad, 0, None, None, None, None)
                .expect_err("must reject");
            assert!(err.contains(bad), "error names the status: {}", err);
        }
        // The skip is a NON-failure terminal state, not a rejected one.
        assert!(db
            .finalize_detached_code_graph_build(
                &pid_str,
                5,
                status::SKIPPED,
                0,
                Some(0),
                None,
                Some("another code-graph walk is already running"),
                None,
            )
            .unwrap());
        assert_eq!(
            db.get_code_graph_build(&pid_str).unwrap().unwrap().status,
            "skipped"
        );
    }

    /// The #31 asymmetry, both legs: a finalized (success) row survives the
    /// dead-pid sweep untouched (act — the false-failure class is closed),
    /// while a row with NO terminal report and a dead pid still classifies
    /// failed (leave-alone — the reconciler stays authoritative for true
    /// deaths).
    #[test]
    fn sweep_after_terminal_report_keeps_success_and_still_fails_true_deaths() {
        let (db, _ids) = fresh_db_with_mixed_build_states();
        let mk = |db: &Db, label: &str, pid: u32| -> String {
            let id = uuid::Uuid::new_v4().to_string();
            let slug = db.generate_unique_slug(label).unwrap();
            db.insert_project(
                &id,
                label,
                &fixture_path(&format!("cgbuild-{}", label)),
                ProjectHost::Base,
                &slug,
            )
            .unwrap();
            db.register_running_code_graph_build(&id, pid, |_| false)
                .unwrap();
            id
        };
        let reported = mk(&db, "detached-reported", 4001);
        let silent_death = mk(&db, "detached-silent-death", 4002);

        // The healthy walk reports before its driver exits...
        assert!(db
            .finalize_detached_code_graph_build(
                &reported,
                4001,
                status::SUCCESS,
                1784,
                Some(1),
                None,
                None,
                None,
            )
            .unwrap());

        // ...then BOTH pids are dead by the time the sweep runs.
        let failed = db.sweep_dead_detached_code_graph_builds(|_| false).unwrap();
        assert_eq!(
            failed,
            vec![silent_death.clone()],
            "only the unreported death flips"
        );
        assert_eq!(
            db.get_code_graph_build(&reported).unwrap().unwrap().status,
            "success",
            "a terminal-reported walk must never be false-failed by the sweep"
        );
        assert_eq!(
            db.get_code_graph_build(&silent_death)
                .unwrap()
                .unwrap()
                .status,
            "failed"
        );
    }

    /// pid survives the row round-trip and defaults to None on the
    /// legacy writer.
    #[test]
    fn pid_round_trips_and_defaults_none() {
        let (db, pid_str) = fresh_db_with_project();
        db.upsert_code_graph_build(
            &pid_str,
            status::PENDING,
            None,
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        assert_eq!(
            db.get_code_graph_build(&pid_str).unwrap().unwrap().pid,
            None
        );
        db.register_running_code_graph_build(&pid_str, 7, |_| false)
            .unwrap();
        assert_eq!(
            db.get_code_graph_build(&pid_str).unwrap().unwrap().pid,
            Some(7)
        );
    }

    // ─── v0.2.107 U-1: the decided pass shape survives a restart ────────

    const FORCED: &str = r#"{"kind":"full","prune_stale":true,"force_rewalk":true}"#;

    /// The shape rides the queued row through RUNNING (the queued build
    /// starting) and is cleared by the terminal transition.
    #[test]
    fn pending_mode_is_kept_through_running_and_cleared_at_the_end() {
        let (db, id) = fresh_db_with_project();
        db.queue_code_graph_build_with_mode(&id, 5, Some(FORCED))
            .unwrap();
        let row = db.get_code_graph_build(&id).unwrap().unwrap();
        assert_eq!(row.status, "pending");
        assert_eq!(row.started_at, Some(5));
        assert_eq!(
            db.code_graph_build_pending_mode(&id).unwrap().as_deref(),
            Some(FORCED)
        );

        db.upsert_code_graph_build(
            &id,
            status::RUNNING,
            Some(6),
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        assert_eq!(
            db.code_graph_build_pending_mode(&id).unwrap().as_deref(),
            Some(FORCED)
        );

        db.upsert_code_graph_build(
            &id,
            status::SUCCESS,
            Some(6),
            Some(7),
            Some(1),
            3,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        assert_eq!(db.code_graph_build_pending_mode(&id).unwrap(), None);
    }

    /// Leave-alone: a pending row queued through the generic writer (first
    /// build, user re-analyse) and a detached registration carry no shape,
    /// even over a row that had one.
    #[test]
    fn other_writers_clear_a_stale_pending_mode() {
        let (db, id) = fresh_db_with_project();
        db.queue_code_graph_build_with_mode(&id, 1, Some(FORCED))
            .unwrap();
        db.upsert_code_graph_build(
            &id,
            status::PENDING,
            Some(2),
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        assert_eq!(db.code_graph_build_pending_mode(&id).unwrap(), None);

        db.queue_code_graph_build_with_mode(&id, 3, Some(FORCED))
            .unwrap();
        assert!(db
            .register_running_code_graph_build(&id, 4242, |_| false)
            .unwrap());
        assert_eq!(db.code_graph_build_pending_mode(&id).unwrap(), None);
        assert_eq!(
            db.code_graph_build_pending_mode("no-such-project").unwrap(),
            None
        );
    }

    /// Act + leave-alone for the boot requeue: only a launcher-run RUNNING
    /// row WITH a shape goes back to pending; a shapeless running row is
    /// still the orphan sweep's (failed), and a detached row is untouched.
    #[test]
    fn boot_requeues_only_interrupted_decided_builds() {
        let db = Db::open_in_memory().unwrap();
        let decided = insert_build_project(&db, "u1-decided", status::PENDING);
        db.queue_code_graph_build_with_mode(&decided, 1, Some(FORCED))
            .unwrap();
        db.upsert_code_graph_build(
            &decided,
            status::RUNNING,
            Some(1),
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        db.touch_code_graph_build_heartbeat(&decided).unwrap();
        let plain = insert_build_project(&db, "u1-plain", status::RUNNING);
        let detached = insert_build_project(&db, "u1-detached", status::SUCCESS);
        db.register_running_code_graph_build(&detached, 999, |_| false)
            .unwrap();

        let requeued = db.requeue_interrupted_decided_code_graph_builds().unwrap();
        assert_eq!(requeued, vec![decided.clone()]);
        let row = db.get_code_graph_build(&decided).unwrap().unwrap();
        assert_eq!(row.status, "pending");
        assert_eq!(row.heartbeat_at, None);
        assert_eq!(
            db.code_graph_build_pending_mode(&decided)
                .unwrap()
                .as_deref(),
            Some(FORCED)
        );
        assert_eq!(
            db.list_pending_code_graph_builds().unwrap(),
            vec![decided.clone()]
        );

        assert_eq!(
            db.mark_orphaned_running_code_graph_builds_failed("crashed")
                .unwrap(),
            1
        );
        assert_eq!(
            db.get_code_graph_build(&plain).unwrap().unwrap().status,
            "failed"
        );
        assert_eq!(
            db.get_code_graph_build(&detached).unwrap().unwrap().status,
            "running"
        );
        assert!(db
            .requeue_interrupted_decided_code_graph_builds()
            .unwrap()
            .is_empty());
    }

    // ─── v0.2.107 N-1: the boot requeue is bounded ──────────────────────

    fn requeue_count(db: &Db, id: &str) -> i64 {
        db.lock()
            .query_row(
                "SELECT pending_requeues FROM code_graph_builds WHERE project_id = ?1",
                params![id],
                |r| r.get(0),
            )
            .unwrap()
    }

    /// Queue a decided pass and walk it to RUNNING, as the launcher would
    /// just before it died.
    fn running_decided(db: &Db, id: &str) {
        db.upsert_code_graph_build(
            id,
            status::RUNNING,
            Some(1),
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();
    }

    /// Pure decision: counts 0, 1, 2 requeue; 3 and above do not; an
    /// unreadable count is treated as at the cap.
    #[test]
    fn boot_requeue_allowed_below_the_cap_only() {
        assert_eq!(MAX_BOOT_REQUEUES, 3);
        assert!(boot_requeue_allowed(Some(0)));
        assert!(boot_requeue_allowed(Some(1)));
        assert!(boot_requeue_allowed(Some(2)));
        assert!(!boot_requeue_allowed(Some(3)));
        assert!(!boot_requeue_allowed(Some(4)));
        assert!(!boot_requeue_allowed(Some(u32::MAX)));
        assert!(!boot_requeue_allowed(None));
    }

    /// Three boots requeue the same owed pass (the count rides RUNNING); the
    /// fourth leaves it to the orphan sweep, which fails it with the Retry
    /// message and keeps the stored shape for that Retry.
    #[test]
    fn fourth_boot_leaves_the_decided_build_to_the_sweep() {
        let (db, id) = fresh_db_with_project();
        db.queue_code_graph_build_with_mode(&id, 1, Some(FORCED))
            .unwrap();
        assert_eq!(requeue_count(&db, &id), 0);
        for boot in 1..=3_i64 {
            running_decided(&db, &id);
            assert_eq!(
                db.requeue_interrupted_decided_code_graph_builds().unwrap(),
                vec![id.clone()],
                "boot {boot}"
            );
            assert_eq!(requeue_count(&db, &id), boot);
            assert_eq!(
                db.get_code_graph_build(&id).unwrap().unwrap().status,
                "pending"
            );
        }
        running_decided(&db, &id);
        assert!(db
            .requeue_interrupted_decided_code_graph_builds()
            .unwrap()
            .is_empty());
        assert_eq!(
            db.get_code_graph_build(&id).unwrap().unwrap().status,
            "running"
        );
        assert_eq!(requeue_count(&db, &id), 3);
        assert_eq!(
            db.mark_orphaned_running_code_graph_builds_failed("crashed")
                .unwrap(),
            1
        );
        let row = db.get_code_graph_build(&id).unwrap().unwrap();
        assert_eq!(row.status, "failed");
        assert_eq!(row.error_message.as_deref(), Some("crashed"));
        assert_eq!(
            db.code_graph_build_pending_mode(&id).unwrap().as_deref(),
            Some(FORCED)
        );
        assert!(db.list_pending_code_graph_builds().unwrap().is_empty());
    }

    /// A count that cannot be read is at the cap: the row is not requeued.
    #[test]
    fn unreadable_requeue_count_is_not_requeued() {
        let (db, id) = fresh_db_with_project();
        db.queue_code_graph_build_with_mode(&id, 1, Some(FORCED))
            .unwrap();
        running_decided(&db, &id);
        for bad in ["'not-a-number'", "-1"] {
            db.lock()
                .execute(
                    &format!(
                        "UPDATE code_graph_builds SET pending_requeues = {bad} WHERE project_id = ?1"
                    ),
                    params![id],
                )
                .unwrap();
            assert!(
                db.requeue_interrupted_decided_code_graph_builds()
                    .unwrap()
                    .is_empty(),
                "{bad}"
            );
            assert_eq!(
                db.get_code_graph_build(&id).unwrap().unwrap().status,
                "running"
            );
        }
    }

    /// A completion — success or failure — and a new decision reset the
    /// count, so the next owed pass gets its own three boots.
    #[test]
    fn completion_and_new_decision_reset_the_requeue_count() {
        let (db, id) = fresh_db_with_project();
        for terminal in [status::SUCCESS, status::FAILED] {
            db.queue_code_graph_build_with_mode(&id, 1, Some(FORCED))
                .unwrap();
            running_decided(&db, &id);
            db.requeue_interrupted_decided_code_graph_builds().unwrap();
            running_decided(&db, &id);
            db.requeue_interrupted_decided_code_graph_builds().unwrap();
            assert_eq!(requeue_count(&db, &id), 2);
            running_decided(&db, &id);
            db.upsert_code_graph_build(
                &id,
                terminal,
                Some(1),
                Some(2),
                Some(1),
                0,
                None,
                false,
                None,
                None,
            )
            .unwrap();
            assert_eq!(requeue_count(&db, &id), 0, "{terminal}");
            assert_eq!(
                db.code_graph_build_pending_mode(&id).unwrap(),
                None,
                "{terminal}"
            );
        }

        db.queue_code_graph_build_with_mode(&id, 1, Some(FORCED))
            .unwrap();
        running_decided(&db, &id);
        db.requeue_interrupted_decided_code_graph_builds().unwrap();
        assert_eq!(requeue_count(&db, &id), 1);
        db.queue_code_graph_build_with_mode(&id, 2, Some(FORCED))
            .unwrap();
        assert_eq!(requeue_count(&db, &id), 0);
    }

    #[test]
    fn cascade_delete_removes_build_row() {
        let (db, pid) = fresh_db_with_project();
        db.upsert_code_graph_build(
            &pid,
            status::PENDING,
            None,
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        db.delete_project(&pid).unwrap();
        let got = db.get_code_graph_build(&pid).unwrap();
        assert!(got.is_none(), "row should cascade-delete with project");
    }

    /// v0.2.89 fix: PARTIAL must pass the Rust-side validator. Before the
    /// fix the validator rejected it although migration 038 extended the
    /// SQL CHECK — the codegraph terminal write for a partial build failed
    /// with only a stderr warning and the row stayed RUNNING forever
    /// (a member of the BUG-2 stuck-RUNNING class).
    #[test]
    fn partial_status_round_trips_through_legacy_upsert() {
        let (db, pid) = fresh_db_with_project();
        db.upsert_code_graph_build(
            &pid,
            status::PARTIAL,
            Some(1),
            Some(2),
            Some(1),
            5,
            Some(&["py".to_string()]),
            false,
            Some("3 stale row(s) could not be pruned; inserts succeeded"),
            Some("tail"),
        )
        .expect("PARTIAL must be a valid status for the legacy upsert");
        let row = db.get_code_graph_build(&pid).unwrap().unwrap();
        assert_eq!(row.status, "partial");
        assert_eq!(
            row.files_analyzed, 5,
            "files count survives a partial build"
        );
    }

    // ─── BUG 2 (v0.2.89): heartbeat liveness (kg_syncs twin) ────────────

    const STALE_SECS: u64 = 1800;
    const STALE_MSG: &str = "build task died without reporting (heartbeat stale)";

    /// Backdate liveness stamps directly (public writers only stamp now).
    fn backdate_build(
        db: &Db,
        project_id: &str,
        heartbeat_at: Option<i64>,
        started_at: Option<i64>,
    ) {
        db.lock()
            .execute(
                "UPDATE code_graph_builds SET heartbeat_at = ?1, started_at = ?2 \
                 WHERE project_id = ?3",
                params![heartbeat_at, started_at, project_id],
            )
            .unwrap();
    }

    fn insert_build_project(db: &Db, label: &str, status: &str) -> String {
        let id = uuid::Uuid::new_v4().to_string();
        let slug = db.generate_unique_slug(label).unwrap();
        db.insert_project(
            &id,
            label,
            &fixture_path(&format!("hb-{}", label)),
            ProjectHost::Base,
            &slug,
        )
        .unwrap();
        db.upsert_code_graph_build(&id, status, Some(0), None, None, 0, None, false, None, None)
            .unwrap();
        id
    }

    /// Ticker contract: stamps only a LAUNCHER-spawned RUNNING row; a tick
    /// after the terminal transition (or against a detached pid-bearing
    /// row) is a no-op.
    #[test]
    fn touch_build_heartbeat_stamps_running_and_noops_post_terminal_and_detached() {
        let (db, pid) = fresh_db_with_project();
        db.upsert_code_graph_build(
            &pid,
            status::RUNNING,
            Some(1),
            None,
            None,
            0,
            None,
            false,
            None,
            None,
        )
        .unwrap();

        assert_eq!(db.touch_code_graph_build_heartbeat(&pid).unwrap(), 1);
        assert!(db
            .get_code_graph_build(&pid)
            .unwrap()
            .unwrap()
            .heartbeat_at
            .is_some());

        // Terminal transition clears the stamp; a late tick is a no-op.
        db.upsert_code_graph_build(
            &pid,
            status::SUCCESS,
            Some(1),
            Some(2),
            Some(1),
            3,
            None,
            false,
            None,
            None,
        )
        .unwrap();
        assert_eq!(
            db.get_code_graph_build(&pid).unwrap().unwrap().heartbeat_at,
            None
        );
        assert_eq!(
            db.touch_code_graph_build_heartbeat(&pid).unwrap(),
            0,
            "post-terminal tick must be a no-op"
        );

        // Detached re-registration: the launcher ticker must not stamp a
        // row a detached walk now owns.
        db.register_running_code_graph_build(&pid, 4242, |_| false)
            .unwrap();
        assert_eq!(
            db.touch_code_graph_build_heartbeat(&pid).unwrap(),
            0,
            "pid-bearing (detached) rows are not the launcher ticker's to stamp"
        );
        let row = db.get_code_graph_build(&pid).unwrap().unwrap();
        assert_eq!(row.status, "running");
        assert_eq!(row.heartbeat_at, None);
    }

    /// Act + leave-alone: the stale sweep flips ONLY launcher-spawned
    /// (pid-NULL) RUNNING rows with a stale liveness stamp. Fresh RUNNING,
    /// legacy-fresh, detached-stale, and every terminal state untouched.
    #[test]
    fn mark_stale_builds_flips_only_stale_launcher_running_rows() {
        let db = Db::open_in_memory().expect("in-memory db");
        let now = chrono::Utc::now().timestamp_millis();
        let window_ms = (STALE_SECS as i64) * 1000;

        let stale_hb = insert_build_project(&db, "cg-stale-hb", status::RUNNING);
        backdate_build(
            &db,
            &stale_hb,
            Some(now - 2 * window_ms),
            Some(now - 3 * window_ms),
        );

        let fresh_hb = insert_build_project(&db, "cg-fresh-hb", status::RUNNING);
        backdate_build(
            &db,
            &fresh_hb,
            Some(now - 60_000),
            Some(now - 3 * window_ms),
        );

        let legacy_stale = insert_build_project(&db, "cg-legacy-stale", status::RUNNING);
        backdate_build(&db, &legacy_stale, None, Some(now - 2 * window_ms));

        let legacy_fresh = insert_build_project(&db, "cg-legacy-fresh", status::RUNNING);
        backdate_build(&db, &legacy_fresh, None, Some(now - 60_000));

        // Detached walk with an ANCIENT started_at: heartbeat-stale by the
        // formula, but pid-bearing → must be left for the pid sweep.
        let detached = uuid::Uuid::new_v4().to_string();
        let slug = db.generate_unique_slug("cg-detached").unwrap();
        db.insert_project(
            &detached,
            "cg-detached",
            &fixture_path("hb-cg-detached"),
            ProjectHost::Base,
            &slug,
        )
        .unwrap();
        db.register_running_code_graph_build(&detached, 999, |_| false)
            .unwrap();
        backdate_build(&db, &detached, None, Some(now - 10 * window_ms));

        // Terminal + pending rows with ancient stamps.
        let pending = insert_build_project(&db, "cg-pending", status::PENDING);
        backdate_build(&db, &pending, None, Some(0));
        let success = insert_build_project(&db, "cg-success", status::SUCCESS);
        backdate_build(&db, &success, None, Some(0));
        let partial = insert_build_project(&db, "cg-partial", status::PARTIAL);
        backdate_build(&db, &partial, None, Some(0));
        let failed = insert_build_project(&db, "cg-failed", status::FAILED);
        backdate_build(&db, &failed, None, Some(0));
        let skipped = insert_build_project(&db, "cg-skipped", status::SKIPPED);
        backdate_build(&db, &skipped, None, Some(0));

        let n = db
            .mark_stale_running_code_graph_builds_failed(STALE_SECS, STALE_MSG, None)
            .unwrap();
        assert_eq!(
            n, 2,
            "exactly the two stale launcher-spawned RUNNING rows flip"
        );

        let flipped = db.get_code_graph_build(&stale_hb).unwrap().unwrap();
        assert_eq!(flipped.status, "failed");
        assert!(flipped
            .error_message
            .as_deref()
            .unwrap_or("")
            .contains("heartbeat stale"));
        assert!(flipped.finished_at.is_some());
        assert_eq!(
            db.get_code_graph_build(&legacy_stale)
                .unwrap()
                .unwrap()
                .status,
            "failed"
        );

        // Leave-alone legs.
        assert_eq!(
            db.get_code_graph_build(&fresh_hb).unwrap().unwrap().status,
            "running"
        );
        assert_eq!(
            db.get_code_graph_build(&legacy_fresh)
                .unwrap()
                .unwrap()
                .status,
            "running"
        );
        assert_eq!(
            db.get_code_graph_build(&detached).unwrap().unwrap().status,
            "running",
            "detached (pid-bearing) walks are the pid sweep's job, not the heartbeat sweep's"
        );
        assert_eq!(
            db.get_code_graph_build(&pending).unwrap().unwrap().status,
            "pending"
        );
        assert_eq!(
            db.get_code_graph_build(&success).unwrap().unwrap().status,
            "success"
        );
        assert_eq!(
            db.get_code_graph_build(&partial).unwrap().unwrap().status,
            "partial"
        );
        assert_eq!(
            db.get_code_graph_build(&failed).unwrap().unwrap().status,
            "failed"
        );
        assert_eq!(
            db.get_code_graph_build(&skipped).unwrap().unwrap().status,
            "skipped"
        );
    }

    /// Read-time guard scoping: only the filtered project's stale row flips.
    #[test]
    fn mark_stale_builds_scopes_to_project_when_filter_given() {
        let db = Db::open_in_memory().expect("in-memory db");
        let now = chrono::Utc::now().timestamp_millis();
        let window_ms = (STALE_SECS as i64) * 1000;

        let a = insert_build_project(&db, "cg-scoped-a", status::RUNNING);
        backdate_build(&db, &a, Some(now - 2 * window_ms), None);
        let b = insert_build_project(&db, "cg-scoped-b", status::RUNNING);
        backdate_build(&db, &b, Some(now - 2 * window_ms), None);

        let n = db
            .mark_stale_running_code_graph_builds_failed(STALE_SECS, STALE_MSG, Some(&a))
            .unwrap();
        assert_eq!(n, 1);
        assert_eq!(
            db.get_code_graph_build(&a).unwrap().unwrap().status,
            "failed"
        );
        assert_eq!(
            db.get_code_graph_build(&b).unwrap().unwrap().status,
            "running"
        );
    }
}
