//! Telemetry consent + dashboard commands.
//!
//! The actual collector lives Python-side in the orchestrator
//! (telemetry subsystem). The launcher owns the consent UI
//! surface and the dashboard view. Consent flags are stored in
//! `~/.vibecoded/config.json` so Python and Rust both read the same file.
//! The master switch `VCT_TELEMETRY` (v0.2.111) lives in the orchestrator's
//! `.env`; it is read and written only through `vco_lib.telemetry_switch`
//! (`services::vco_lib_bridge::telemetry_master`).

use serde::{Deserialize, Serialize};
use std::path::PathBuf;
use tauri::{command, State};

use crate::db::Db;
use crate::services::vco_lib_bridge::TelemetryMaster;

fn consent_path() -> PathBuf {
    directories::UserDirs::new()
        .map(|d| d.home_dir().join(".vibecoded").join("config.json"))
        .unwrap_or_else(|| PathBuf::from(".vibecoded/config.json"))
}

fn queue_path() -> PathBuf {
    directories::UserDirs::new()
        .map(|d| d.home_dir().join(".vibecoded").join("telemetry.db"))
        .unwrap_or_else(|| PathBuf::from(".vibecoded/telemetry.db"))
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConsentFlags {
    #[serde(default = "default_version")]
    pub consent_version: String,
    #[serde(default)]
    pub granted_at: Option<String>,
    #[serde(default = "default_true")]
    pub always_on: bool,
    #[serde(default)]
    pub rl_data: bool,
    #[serde(default)]
    pub routing_data: bool,
    #[serde(default)]
    pub instinct_data: bool,
    #[serde(default)]
    pub hardware: bool,
}
fn default_version() -> String {
    "1.0".into()
}
fn default_true() -> bool {
    true
}

impl Default for ConsentFlags {
    fn default() -> Self {
        Self {
            consent_version: default_version(),
            granted_at: None,
            always_on: true,
            rl_data: false,
            routing_data: false,
            instinct_data: false,
            hardware: false,
        }
    }
}

#[derive(Debug, Serialize)]
pub struct TelemetryStatus {
    pub consent: ConsentFlags,
    pub queue_size: u32,
    pub last_upload_at: Option<i64>,
    pub last_upload_error: Option<String>,
    /// The master switch `VCT_TELEMETRY` (the line of the orchestrator's
    /// `.env` the Stop hook reads), resolved by `vco_lib.telemetry_switch`.
    /// `None` when it could not be read; `master_error` then says why.
    pub master: Option<TelemetryMaster>,
    pub master_error: Option<String>,
}

/// Run the master-switch verb off the async executor (the child is blocking).
async fn run_master_verb(db: &Db, set: Option<bool>) -> Result<TelemetryMaster, String> {
    let root = crate::services::vco_lib_bridge::resolve_orchestrator_root(db);
    tokio::task::spawn_blocking(move || crate::services::vco_lib_bridge::telemetry_master(root.as_deref(), set))
        .await
        .map_err(|e| format!("telemetry switch task join failed: {}", e))?
}

/// `telemetry_status`'s master fields: the state, or why it is unknown.
fn master_fields(result: Result<TelemetryMaster, String>) -> (Option<TelemetryMaster>, Option<String>) {
    match result {
        Ok(state) => (Some(state), None),
        Err(e) => (None, Some(e)),
    }
}

#[command]
pub async fn telemetry_status(db: State<'_, Db>) -> Result<TelemetryStatus, String> {
    let consent = read_consent().unwrap_or_default();
    let (master, master_error) = master_fields(run_master_verb(db.inner(), None).await);

    // Queue size: open the SQLite queue readonly if it exists.
    let queue_size = queue_row_count().unwrap_or(0);
    // last_upload_at / error: also read from the queue DB if present.
    let (last_upload_at, last_upload_error) = queue_last_upload().unwrap_or((None, None));

    Ok(TelemetryStatus {
        consent,
        queue_size,
        last_upload_at,
        last_upload_error,
        master,
        master_error,
    })
}

/// Turn the telemetry master switch on or off: the `VCT_TELEMETRY` line of
/// the orchestrator's `.env`, through its one writer
/// (`vco_lib.telemetry_switch set`). Off stops every upload from the next
/// Claude reply on (the Stop hook reads the line); events already queued stay
/// in `~/.vibecoded/telemetry.db`, unsent, until telemetry is on again or the
/// queue is cleared. Returns the switch as resolved after the write.
#[command]
pub async fn telemetry_set_master(on: bool, db: State<'_, Db>) -> Result<TelemetryMaster, String> {
    let state = run_master_verb(db.inner(), Some(on)).await?;
    db.audit(
        "telemetry_master_set",
        None,
        None,
        &serde_json::json!({ "on": on, "action": state.action }),
    )?;
    Ok(state)
}

#[command]
pub async fn telemetry_set_consent(
    flags: ConsentFlags,
    db: State<'_, Db>,
) -> Result<ConsentFlags, String> {
    let mut flags = flags;
    flags.consent_version = default_version();
    if flags.granted_at.is_none() {
        flags.granted_at = Some(chrono::Utc::now().to_rfc3339());
    }
    // always_on is locked on — it's license validation + error rates, not optional.
    flags.always_on = true;

    write_consent(&flags)?;
    db.audit(
        "telemetry_consent_update",
        None,
        None,
        &serde_json::json!({
            "rl_data": flags.rl_data,
            "routing_data": flags.routing_data,
            "instinct_data": flags.instinct_data,
            "hardware": flags.hardware,
        }),
    )?;
    Ok(flags)
}

#[derive(Debug, Serialize)]
pub struct TelemetryEventView {
    pub id: i64,
    pub event_type: String,
    pub created_at: f64,
    pub uploaded_at: Option<f64>,
    pub payload_summary: String, // short, scrubbed preview
}

#[command]
pub async fn telemetry_recent_events(limit: u32) -> Result<Vec<TelemetryEventView>, String> {
    let limit = limit.min(100);
    let path = queue_path();
    if !path.exists() {
        return Ok(vec![]);
    }
    let conn = rusqlite::Connection::open_with_flags(
        &path,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .map_err(|e| format!("open telemetry.db: {}", e))?;
    let mut stmt = conn
        .prepare(
            "SELECT id, event_type, payload_json, created_at, uploaded_at
             FROM events ORDER BY id DESC LIMIT ?1",
        )
        .map_err(|e| format!("prepare: {}", e))?;
    let rows = stmt
        .query_map(rusqlite::params![limit as i64], |row| {
            let payload: String = row.get(2)?;
            Ok(TelemetryEventView {
                id: row.get(0)?,
                event_type: row.get(1)?,
                created_at: row.get(3)?,
                uploaded_at: row.get(4)?,
                payload_summary: payload.chars().take(200).collect(),
            })
        })
        .map_err(|e| format!("query: {}", e))?;
    rows.collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("collect: {}", e))
}

#[command]
pub async fn telemetry_clear_queue(db: State<'_, Db>) -> Result<(), String> {
    let path = queue_path();
    if !path.exists() {
        return Ok(());
    }
    let conn = rusqlite::Connection::open(&path).map_err(|e| format!("open: {}", e))?;
    conn.execute("DELETE FROM events", [])
        .map_err(|e| format!("clear: {}", e))?;
    db.audit("telemetry_clear_queue", None, None, &serde_json::json!({}))?;
    Ok(())
}

/// Result of a "clear local RL cache" call.
#[derive(Debug, Serialize)]
pub struct RlLocalCacheClearResult {
    pub deleted_files: u32,
    pub bytes_freed: u64,
}

/// The directory "Clear local cache" clears (v0.2.111): the live local JSONL
/// home `<vct_root>/retrieval_rl_data` — the same answer as Python's
/// `rl_client.rl_logger.default_rl_data_dir()` (`vco_lib.paths.vct_root_dir()
/// / "retrieval_rl_data"`).
///
/// NEVER the frozen pre-v0.2.92 corpus under `~/.claude/retrieval_rl_data`:
/// until v0.2.110 this action deleted that directory's `rl_events*.jsonl`,
/// the only copy of RL events from before launcher.db and the bundled
/// container (owner ruling 2026-12-11: RL data is preserved). VCO keeps that
/// corpus byte-identical; `vco doctor` names it (`rl_legacy_corpus`).
pub(crate) fn rl_local_cache_dir() -> PathBuf {
    vct_launcher_core::paths::vct_root_dir().join("retrieval_rl_data")
}

/// Delete the `rl_events*.jsonl` logs directly in `dir` (rotated
/// `rl_events.<timestamp>.jsonl` included; `.v1.bak` archives kept).
/// Returns `(deleted_files, bytes_freed)`; per-file delete errors are
/// skipped. A missing `dir` deletes nothing.
pub(crate) fn clear_rl_logs_in(dir: &std::path::Path) -> Result<(u32, u64), String> {
    if !dir.exists() {
        return Ok((0, 0));
    }
    let entries = std::fs::read_dir(dir).map_err(|e| format!("read_dir({:?}): {}", dir, e))?;
    let mut deleted: u32 = 0;
    let mut bytes_freed: u64 = 0;
    for entry in entries.flatten() {
        let path = entry.path();
        let Some(name) = path.file_name().and_then(|s| s.to_str()) else { continue; };
        let is_log = name.starts_with("rl_events") && name.contains(".jsonl");
        let is_v1_bak = name.ends_with(".v1.bak");
        if !is_log || is_v1_bak || !path.is_file() {
            continue;
        }
        let size = entry.metadata().map(|m| m.len()).unwrap_or(0);
        if std::fs::remove_file(&path).is_ok() {
            deleted += 1;
            bytes_freed = bytes_freed.saturating_add(size);
        }
    }
    Ok((deleted, bytes_freed))
}

/// Delete machine-wide local RL retrieval-data JSONL logs.
///
/// Scope: the `rl_events*.jsonl` files in [`rl_local_cache_dir`]
/// (`<vct_root>/retrieval_rl_data`, rotated archives included).
///
/// Excluded:
///   * ``.v1.bak`` backups (the user explicitly keeps those — see
///     "never-delete-RL-data" rule in the orchestrator KG).
///   * the frozen pre-v0.2.92 corpus under ``~/.claude/retrieval_rl_data``
///     (v0.2.111: never touched — see [`rl_local_cache_dir`]).
///   * launcher.db's ``rl_events`` table (the canonical store) and the RL
///     container's own data under ``<vct_root>/data/vct-rl-reranker``.
///   * Per-project ``<project>/.claude/rl-data/`` directories — those
///     are per-project caches; clear them via the project-level
///     "Reset bundle" flow.
///
/// Soft-fail: per-file delete errors are skipped (not counted in
/// ``deleted_files``). Total bytes freed is reported so the UI can
/// render a "Freed N MB" toast.
#[command]
pub async fn telemetry_clear_rl_local_cache(db: State<'_, Db>) -> Result<RlLocalCacheClearResult, String> {
    let (deleted, bytes_freed) = clear_rl_logs_in(&rl_local_cache_dir())?;

    db.audit(
        "telemetry_clear_rl_local_cache",
        None,
        None,
        &serde_json::json!({"deleted_files": deleted, "bytes_freed": bytes_freed}),
    )?;
    Ok(RlLocalCacheClearResult { deleted_files: deleted, bytes_freed })
}

// ─── Internals ──────────────────────────────────────────────────────────

fn read_consent() -> Result<ConsentFlags, String> {
    let path = consent_path();
    if !path.exists() {
        return Ok(ConsentFlags::default());
    }
    let raw = std::fs::read_to_string(&path).map_err(|e| format!("read: {}", e))?;
    serde_json::from_str(&raw).map_err(|e| format!("parse: {}", e))
}

fn write_consent(flags: &ConsentFlags) -> Result<(), String> {
    let path = consent_path();
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("mkdir: {}", e))?;
    }
    let body = serde_json::to_string_pretty(flags).map_err(|e| format!("serialize: {}", e))?;
    std::fs::write(&path, body).map_err(|e| format!("write: {}", e))
}

fn queue_row_count() -> Result<u32, String> {
    let path = queue_path();
    if !path.exists() {
        return Ok(0);
    }
    let conn = rusqlite::Connection::open_with_flags(
        &path,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .map_err(|e| format!("open: {}", e))?;
    let count: i64 = conn
        .query_row("SELECT COUNT(*) FROM events", [], |r| r.get(0))
        .unwrap_or(0);
    Ok(count as u32)
}

fn queue_last_upload() -> Result<(Option<i64>, Option<String>), String> {
    let path = queue_path();
    if !path.exists() {
        return Ok((None, None));
    }
    let conn = rusqlite::Connection::open_with_flags(
        &path,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .map_err(|e| format!("open: {}", e))?;
    let ts: Option<f64> = conn
        .query_row(
            "SELECT MAX(uploaded_at) FROM events WHERE uploaded_at IS NOT NULL",
            [],
            |r| r.get(0),
        )
        .ok()
        .flatten();
    Ok((ts.map(|f| (f * 1000.0) as i64), None))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// v0.2.111: "Clear local cache" deletes the rl_events logs of the live
    /// local home and keeps the `.v1.bak` archives and every other file.
    #[test]
    fn clear_rl_logs_in_deletes_only_event_logs() {
        let dir = tempfile::tempdir().unwrap();
        for name in ["rl_events.jsonl", "rl_events.20261201.jsonl", "rl_events.jsonl.v1.bak", "notes.txt"] {
            std::fs::write(dir.path().join(name), b"0123456789").unwrap();
        }
        let (deleted, freed) = clear_rl_logs_in(dir.path()).unwrap();
        assert_eq!((deleted, freed), (2, 20));
        let mut left: Vec<String> = std::fs::read_dir(dir.path())
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        left.sort();
        assert_eq!(left, ["notes.txt", "rl_events.jsonl.v1.bak"]);
        assert_eq!(clear_rl_logs_in(&dir.path().join("absent")).unwrap(), (0, 0));
    }

    /// v0.2.111 (owner ruling 2026-12-11, RL data is preserved): the action
    /// clears `<vct_root>/retrieval_rl_data`, never the frozen corpus under
    /// the user's Claude folder that it deleted until v0.2.110.
    #[test]
    fn the_local_cache_dir_is_the_vct_root_home_not_the_legacy_corpus() {
        let dir = rl_local_cache_dir();
        assert_eq!(dir, vct_launcher_core::paths::vct_root_dir().join("retrieval_rl_data"));
        assert!(
            !dir.components().any(|c| c.as_os_str() == ".claude"),
            "{dir:?} is under a .claude folder"
        );
    }

    /// v0.2.111: the status carries the master switch the frontend reads
    /// (`launcher/src/lib/types/project-state.ts`, `TelemetryStatus.master`),
    /// or why it is unknown — never a guess from the launcher's own env.
    #[test]
    fn the_status_reports_the_master_switch_or_why_it_is_unknown() {
        let state = TelemetryMaster {
            on: false,
            source: "env_file".into(),
            env_file: "/opt/vco/.env".into(),
            action: None,
        };
        let (master, error) = master_fields(Ok(state.clone()));
        let status = TelemetryStatus {
            consent: ConsentFlags::default(),
            queue_size: 0,
            last_upload_at: None,
            last_upload_error: None,
            master,
            master_error: error,
        };
        let v = serde_json::to_value(&status).unwrap();
        assert_eq!(v["master"]["on"], false);
        assert_eq!(v["master"]["source"], "env_file");
        assert!(v["master_error"].is_null());
        assert!(v.get("disabled_via_env").is_none());

        let (master, error) = master_fields(Err("no python".into()));
        assert_eq!((master, error.as_deref()), (None, Some("no python")));
    }
}
