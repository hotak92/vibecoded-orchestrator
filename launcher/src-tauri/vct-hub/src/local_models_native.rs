// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! Hub supervision of the NATIVE local model server (v0.2.111 PN-5).
//!
//! On Windows and macOS the local model server is not a container: install
//! places a `llama-server` build under `<vct_root>/local-models-runtime/` and
//! writes ONE launch descriptor, `launch.json` = `{exe, argv, env, cwd, port}`
//! (`vco_lib/local_model_server/launch.py`). The hub is the always-on service,
//! so it holds that server as its child — mirroring the launcher's model
//! gateway child (plan decision D8: no boot unit of its own).
//!
//! ## When it acts
//!
//! Only while the `local_models` endpoint row is `backend = 'native'`, mode
//! `vco_managed` and enabled ([`is_native_managed`]). A container row is the
//! infra watchdog's; this loop then does nothing (and stops a child it still
//! holds from an earlier native row, so the container can have the port).
//!
//! ## One tick
//!
//! * **Nothing held** — resolve the paths (Python, once per session:
//!   `python -m vco_lib.local_model_server.launch paths --json`), load and
//!   check `launch.json` ([`load_launch`]: present, well-formed, `exe` an
//!   existing file INSIDE the runtime root and exactly one canonical,
//!   readable `--api-key-file`), and require descriptor port == row port. If
//!   the port answers, re-adopt ONLY a live process whose pid record proves
//!   pid + start token + canonical live exe + port + a dead recording hub;
//!   otherwise leave it alone and emit the unsupervised deferral. Otherwise
//!   spawn it with output to `<logs>/local-models-native.log` (the previous
//!   run's kept as `.1`; both bounded at [`LOG_CAP_BYTES`], on death as well
//!   as alive ticks) and record `<vct_root>/state/local-models.pid`.
//! * **Held and alive** — `GET /health` on its port, logged on change. The
//!   first healthy answer in a hub session clears a [`DEFERRAL_ID`] row an
//!   earlier session wrote (paired-resolution: this is the site its registry
//!   row names) — once per session. An explicit user Start/Restart rearms that
//!   clear so a healthy child can resolve the row in the same session that
//!   wrote it; an automatic respawn never does.
//! * **Held and dead** — ONE respawn per hub session after the backoff
//!   (`child_supervision`, the gateway's rules); after a second death the
//!   deferral [`DEFERRAL_ID`] is written and nothing is restarted again.
//!
//! The service pause marker (`watchdog-paused/ollama`, the shared one every
//! automatic restarter honours) means "stopped on purpose": the held child
//! is stopped and nothing is started or respawned while it exists. The
//! launcher's auto-restart toggle switches respawns off (the first start is
//! the hub's job either way: no other starter exists for a native row).
//!
//! ## Stop
//!
//! Only the child THIS hub holds or re-adopted — its pid checked against the
//! pid file record and its exact process start token — is ever signalled;
//! nothing is killed by name or by port. The hub's graceful shutdown
//! ([`shutdown`], called from `main.rs` once the shutdown trigger is set —
//! by SIGTERM on Unix, which is what `vct-hub --stop` and uninstall's
//! quiesce step send there, or by `POST /api/v1/internal/shutdown`, which
//! `vct-hub --stop` sends on Windows) stops it too, on every OS. Once the
//! trigger is set no Start or Restart begins any more
//! ([`run_user_action`]).

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use vct_launcher_core::db::service_endpoints::{EndpointBackend, EndpointMode, ServiceEndpointRow};
use vct_launcher_core::process::{
    pid_is_alive, process_cmdline, process_exe, process_start_token, start_token_verdict,
    CommandExt as _, StartTokenVerdict,
};
use vct_launcher_core::services::child_supervision::{
    self as cs, HealthReading, Supervised, Supervision,
};
use vct_launcher_core::services::deferral_bridge;
use vct_launcher_core::services::native_lifecycle_timing::{
    HEALTH_PROBE as PROBE_TIMEOUT, STOP_GRACE,
};
use vct_launcher_core::services::service_endpoints::{self, CoreService};

use crate::infra_watchdog::{parse_enabled, parse_interval_with, watcher_enabled};
use crate::modules_api::LauncherDbHandle;

/// The deferral written once the respawn budget is spent. Registered in
/// `vco_lib/deferral_conditions.toml` by the GPU-check lane (PN-4).
pub const DEFERRAL_ID: &str = "local_models_native_unsupervised";

/// Env var that disables this supervisor when set to `0`/`false`/`no`/`off`.
pub const ENV_ENABLED: &str = "VCT_HUB_LOCAL_MODELS_NATIVE";
/// Env var overriding the tick interval (seconds).
pub const ENV_INTERVAL: &str = "VCT_HUB_LOCAL_MODELS_NATIVE_INTERVAL_SECS";
pub const DEFAULT_INTERVAL_SECS: u64 = 10;
pub const MIN_INTERVAL_SECS: u64 = 2;

/// The server's output, under the VCO logs dir.
pub const LOG_BASENAME: &str = "local-models-native.log";
/// A running server's log is truncated once it passes this size.
pub const LOG_CAP_BYTES: u64 = 16 * 1024 * 1024;

/// How long a failed path resolution (no Python, no install root) is not
/// retried — the tick must not start an interpreter every few seconds.
const PATHS_RETRY: Duration = Duration::from_secs(600);
/// Deferral-write attempts before the supervisor stops trying.
const MAX_DEFERRAL_ATTEMPTS: u8 = 3;

/// Does `row` hand the local model server to this supervisor?
pub fn is_native_managed(row: Option<&ServiceEndpointRow>) -> bool {
    row.is_some_and(|r| {
        r.backend == EndpointBackend::Native && r.mode == EndpointMode::VcoManaged && r.enabled
    })
}

// ─── Paths and the launch descriptor ────────────────────────────────────

/// Where the descriptor, the runtime root and the pid file are — decided by
/// `vco_lib.local_model_server.launch` (the one home of those rules).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NativePaths {
    pub launch: PathBuf,
    pub runtime_root: PathBuf,
    pub pid_file: PathBuf,
    pub api_key: PathBuf,
}

/// Parse `launch paths --json`.
pub fn parse_paths_reply(stdout: &str) -> Result<NativePaths, String> {
    let v: serde_json::Value = serde_json::from_str(stdout.trim())
        .map_err(|e| format!("launch paths: not JSON ({e}): {}", stdout.trim()))?;
    if v.get("ok").and_then(|o| o.as_bool()) != Some(true) {
        return Err(format!("launch paths: not ok: {}", stdout.trim()));
    }
    let field = |k: &str| -> Result<PathBuf, String> {
        v.get(k)
            .and_then(|s| s.as_str())
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .ok_or_else(|| format!("launch paths: no `{k}` in {}", stdout.trim()))
    };
    Ok(NativePaths {
        launch: field("launch")?,
        runtime_root: field("runtime_root")?,
        pid_file: field("pid_file")?,
        api_key: field("api_key")?,
    })
}

/// `launch.json` as written by `vco_lib.local_model_server.launch`.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
struct Descriptor {
    exe: String,
    argv: Vec<String>,
    env: BTreeMap<String, String>,
    cwd: String,
    port: u16,
}

/// A descriptor that passed every check, ready to spawn.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Launch {
    /// Canonical, inside the runtime root.
    pub exe: PathBuf,
    pub argv: Vec<String>,
    pub env: BTreeMap<String, String>,
    pub cwd: PathBuf,
    pub port: u16,
    /// The descriptor's `--host`: the address the server binds (loopback on
    /// Linux, the wildcard address on Windows and macOS), and the address
    /// the port probe asks about before a spawn.
    pub host: String,
}

/// Read and check `paths.launch`. `Err` carries the refusal, worded for the
/// log: missing, malformed, or an `exe` that is not an existing file inside
/// the runtime root.
pub fn load_launch(paths: &NativePaths) -> Result<Launch, String> {
    let raw = match std::fs::read_to_string(&paths.launch) {
        Ok(raw) => raw,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            return Err(format!(
                "no launch descriptor at {} — the native runtime is not provisioned \
                 (`python install.py --update` places it)",
                paths.launch.display()
            ));
        }
        Err(e) => return Err(format!("cannot read {}: {e}", paths.launch.display())),
    };
    let d: Descriptor = serde_json::from_str(&raw).map_err(|e| {
        format!(
            "{} is not a valid launch descriptor: {e}",
            paths.launch.display()
        )
    })?;
    let malformed = |why: &str| format!("{} is malformed: {why}", paths.launch.display());
    if d.port == 0 {
        return Err(malformed("port 0"));
    }
    let exe = PathBuf::from(&d.exe);
    if d.exe.is_empty() || !exe.is_absolute() {
        return Err(malformed("`exe` is not an absolute path"));
    }
    if d.env
        .iter()
        .any(|(k, v)| k.is_empty() || k.contains('=') || k.contains('\0') || v.contains('\0'))
        || d.argv.iter().any(|a| a.contains('\0'))
    {
        return Err(malformed(
            "an env name or argument cannot be passed to a process",
        ));
    }
    for flag in ["--host", "--port"] {
        one_arg_value(&d.argv, flag, "the descriptor argv").map_err(|why| malformed(&why))?;
    }
    let host = one_arg_value(&d.argv, "--host", "the descriptor argv")
        .map_err(|why| malformed(&why))?
        .to_string();
    let root = dunce::canonicalize(&paths.runtime_root).map_err(|e| {
        format!(
            "the native runtime root {} is not there ({e}); refusing {}",
            paths.runtime_root.display(),
            d.exe
        )
    })?;
    let exe =
        dunce::canonicalize(&exe).map_err(|e| format!("`exe` {} is not there ({e})", d.exe))?;
    if !exe.starts_with(&root) || exe == root {
        return Err(format!(
            "`exe` {} is outside the VCO runtime root {}; refused",
            exe.display(),
            root.display()
        ));
    }
    if !exe.is_file() {
        return Err(format!("`exe` {} is not a file; refused", exe.display()));
    }
    let cwd = if d.cwd.is_empty() {
        exe.parent()
            .map(Path::to_path_buf)
            .unwrap_or_else(|| root.clone())
    } else {
        PathBuf::from(&d.cwd)
    };
    if !cwd.is_dir() {
        return Err(malformed(&format!(
            "`cwd` {} is not a directory",
            cwd.display()
        )));
    }
    let key_flags: Vec<usize> = d
        .argv
        .iter()
        .enumerate()
        .filter_map(|(i, arg)| (arg == "--api-key-file").then_some(i))
        .collect();
    if key_flags.len() != 1 {
        return Err(malformed(
            "exactly one `--api-key-file <canonical key path>` is required; refused",
        ));
    }
    let key_arg = key_flags[0] + 1;
    let Some(key_arg_value) = d.argv.get(key_arg) else {
        return Err(malformed("`--api-key-file` has no path; refused"));
    };
    let expected_key = dunce::canonicalize(&paths.api_key).map_err(|e| {
        format!(
            "the local model server key {} cannot be resolved ({e}); run `python install.py --update`",
            paths.api_key.display()
        )
    })?;
    let named_key = dunce::canonicalize(key_arg_value).map_err(|e| {
        malformed(&format!(
            "`--api-key-file` path {key_arg_value:?} cannot be resolved ({e})"
        ))
    })?;
    if named_key != expected_key {
        return Err(malformed(
            "`--api-key-file` does not name the canonical local model server key; refused",
        ));
    }
    // Validate the bytes at the execution boundary without logging them. A
    // missing/malformed key is a broken install, never an unauthenticated run.
    vct_launcher_core::services::local_models_key::read_key(&expected_key)?;
    Ok(Launch {
        exe,
        argv: d.argv,
        env: d.env,
        cwd,
        port: d.port,
        host,
    })
}

// ─── Spawn, log, pid file ───────────────────────────────────────────────

fn rotated_log_path(log: &Path) -> PathBuf {
    let mut old = log.as_os_str().to_owned();
    old.push(".1");
    PathBuf::from(old)
}

fn bound_logs(log: &Path) {
    bound_log(log);
    bound_log(&rotated_log_path(log));
}

/// Open the log for a new run: the previous run's log becomes `<log>.1`
/// (replacing the one before it), the new one starts empty. Both files are
/// bounded before and after rotation, including crash-only runs.
fn open_log_for_spawn(log: &Path) -> Result<std::fs::File, String> {
    if let Some(dir) = log.parent() {
        std::fs::create_dir_all(dir).map_err(|e| format!("create {}: {e}", dir.display()))?;
    }
    bound_logs(log);
    if log.exists() {
        let old = rotated_log_path(log);
        let _ = std::fs::remove_file(&old);
        let _ = std::fs::rename(log, &old);
    }
    let opened = std::fs::OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(true)
        .open(log)
        .and_then(|f| {
            // Reopened in append mode, so a truncation by
            // `bound_log` lands the child's next write at the new end.
            drop(f);
            std::fs::OpenOptions::new().append(true).open(log)
        })
        .map_err(|e| format!("open {}: {e}", log.display()));
    bound_logs(log);
    opened
}

/// Truncate a running server's log that has passed [`LOG_CAP_BYTES`].
fn bound_log(log: &Path) {
    let Ok(meta) = std::fs::metadata(log) else {
        return;
    };
    if meta.len() <= LOG_CAP_BYTES {
        return;
    }
    if let Ok(f) = std::fs::OpenOptions::new().write(true).open(log) {
        let _ = f.set_len(0);
        tracing::info!(
            "[vct-hub] native local model server: {} passed {} MiB and was truncated.",
            log.display(),
            LOG_CAP_BYTES / (1024 * 1024)
        );
    }
}

/// Spawn `launch`, detached, its output to `log`.
pub fn spawn_launch(launch: &Launch, log: &Path) -> Result<Child, String> {
    let out = open_log_for_spawn(log)?;
    let err = out
        .try_clone()
        .map_err(|e| format!("open {}: {e}", log.display()))?;
    let mut cmd = Command::new(&launch.exe).silent();
    cmd.args(&launch.argv)
        .envs(&launch.env)
        .current_dir(&launch.cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::from(out))
        .stderr(Stdio::from(err));
    cs::detach(cmd)
        .spawn()
        .map_err(|e| format!("could not start {}: {e}", launch.exe.display()))
}

/// What this hub records about the child it holds.
#[derive(Debug, Clone)]
struct Held {
    pid: u32,
    start_token: Option<String>,
    pid_file: PathBuf,
    port: u16,
}

#[derive(Debug, Deserialize)]
struct PidRecord {
    pid: u32,
    start_token: Option<String>,
    exe: String,
    port: u16,
    hub_pid: u32,
}

enum OrphanProof {
    Adopt(Held),
    /// Same start-token-proven VCO server, but an older/deleted runtime image.
    /// Stop it and start the current descriptor rather than refusing forever.
    Replace(Held),
}

fn one_arg_value<'a>(args: &'a [String], flag: &str, context: &str) -> Result<&'a str, String> {
    let positions: Vec<usize> = args
        .iter()
        .enumerate()
        .filter_map(|(i, arg)| (arg == flag).then_some(i))
        .collect();
    if positions.len() != 1 {
        return Err(format!("{context} must contain exactly one {flag}"));
    }
    args.get(positions[0] + 1)
        .map(String::as_str)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| format!("{flag} has no value in {context}"))
}

fn recording_hub_gone_or_reused(hub_pid: u32) -> bool {
    if hub_pid == 0 || hub_pid == std::process::id() {
        return false;
    }
    if !pid_is_alive(hub_pid) {
        return true;
    }
    // A live pid running THIS hub executable is a real recording hub: leave
    // its child alone. A live unrelated executable proves the number was
    // recycled after the recording hub died.
    let current = std::env::current_exe()
        .ok()
        .and_then(|p| dunce::canonicalize(p).ok());
    let recorded = process_exe(hub_pid).and_then(|p| dunce::canonicalize(p).ok());
    match (current, recorded) {
        (Some(current), Some(recorded)) => current != recorded,
        _ => false,
    }
}

fn lexical_runtime_member(path: &Path, canonical_root: &Path) -> bool {
    path.is_absolute()
        && !path
            .components()
            .any(|c| matches!(c, std::path::Component::ParentDir))
        && path.starts_with(canonical_root)
}

/// Is the exe a dead hub recorded one that lives inside VCO's runtime
/// root? The record is compared with the root in the SAME resolved form:
/// the root arrives canonicalised, so the record's PARENT directory is
/// canonicalised too — never the leaf, which keeps an executable that is a
/// symlink inside the root a member. Compared lexically against the raw
/// record (as before v0.2.112), any root reached through a symlink
/// (`/var` on macOS, a home or state dir that is a link) never matched:
/// a previous runtime's orphan read as a stranger's server, the port
/// stayed "taken" and no server was started after a runtime change.
fn recorded_exe_inside_runtime_root(recorded: &Path, canonical_root: &Path) -> bool {
    let resolved = recorded
        .parent()
        .and_then(|parent| dunce::canonicalize(parent).ok())
        .and_then(|parent| recorded.file_name().map(|name| parent.join(name)));
    match resolved {
        Some(path) => lexical_runtime_member(&path, canonical_root),
        None => lexical_runtime_member(recorded, canonical_root),
    }
}

/// Prove a dead hub's server before adopting it. The LIVE argv must carry the
/// same single --api-key-file/--host/--port as the validated descriptor; a
/// wrong key is never adopted. If the token-proven process instead runs an
/// older runtime recorded inside VCO's root, Replace gives update a working
/// remedy: stop that orphan and start the current descriptor.
fn proven_dead_hub_orphan(paths: &NativePaths, launch: &Launch) -> Result<OrphanProof, String> {
    let raw = std::fs::read_to_string(&paths.pid_file)
        .map_err(|e| format!("no readable native-server pid record: {e}"))?;
    let record: PidRecord = serde_json::from_str(&raw)
        .map_err(|e| format!("the native-server pid record is malformed: {e}"))?;
    if record.pid <= 1 || record.port != launch.port {
        return Err("the pid record's pid/port does not match this launch".to_string());
    }
    if !recording_hub_gone_or_reused(record.hub_pid) {
        return Err(format!(
            "the recording hub pid {} is live or unverifiable; this is not a dead-hub orphan",
            record.hub_pid
        ));
    }
    let token = record
        .start_token
        .as_deref()
        .filter(|t| !t.is_empty())
        .ok_or("the pid record has no process start token")?;
    if start_token_verdict(Some(token), process_start_token(record.pid).as_deref())
        != StartTokenVerdict::Same
    {
        return Err("the recorded pid is dead, reused, or its start token cannot be proved".into());
    }
    let live_argv = process_cmdline(record.pid).ok_or("the live server argv cannot be read")?;
    for flag in ["--api-key-file", "--host", "--port"] {
        let expected = one_arg_value(&launch.argv, flag, "the descriptor argv")?;
        let actual = one_arg_value(&live_argv, flag, "the live argv")?;
        if flag == "--api-key-file" {
            let expected_key = dunce::canonicalize(&paths.api_key)
                .map_err(|e| format!("the canonical key cannot be resolved: {e}"))?;
            let actual_key = dunce::canonicalize(actual)
                .map_err(|e| format!("the live --api-key-file cannot be resolved: {e}"))?;
            if actual_key != expected_key
                || dunce::canonicalize(expected).ok() != Some(expected_key)
            {
                return Err("the live server uses a different API key file".into());
            }
        } else if actual != expected {
            return Err(format!(
                "the live server {flag} value differs from the descriptor"
            ));
        }
    }
    let held = Held {
        pid: record.pid,
        start_token: Some(token.to_string()),
        pid_file: paths.pid_file.clone(),
        port: launch.port,
    };
    let recorded_path = PathBuf::from(&record.exe);
    let recorded_exe = dunce::canonicalize(&recorded_path).ok();
    let running_exe = process_exe(record.pid).and_then(|p| dunce::canonicalize(p).ok());
    if recorded_exe.as_ref() == Some(&launch.exe) && running_exe.as_ref() == Some(&launch.exe) {
        return Ok(OrphanProof::Adopt(held));
    }
    let root = dunce::canonicalize(&paths.runtime_root)
        .map_err(|e| format!("the runtime root cannot be resolved: {e}"))?;
    if recorded_exe_inside_runtime_root(&recorded_path, &root) {
        return Ok(OrphanProof::Replace(held));
    }
    Err("the live/recorded executable differs and the record is not confined to the VCO runtime root".into())
}

fn write_pid_file(held: &Held, exe: &Path, port: u16) {
    let body = serde_json::json!({
        "pid": held.pid,
        "start_token": held.start_token,
        "exe": exe.to_string_lossy(),
        "port": port,
        "hub_pid": std::process::id(),
    })
    .to_string();
    if let Err(e) = vct_launcher_core::services::boot_token::write_token_file(
        &held.pid_file,
        &format!("{body}\n"),
    ) {
        tracing::warn!(
            "[vct-hub] native local model server: could not write {}: {}",
            held.pid_file.display(),
            e
        );
    }
}

/// Remove the pid file only while it still names `held` (a newer record is
/// left alone).
fn remove_pid_file(held: &Held) {
    let names_us = std::fs::read_to_string(&held.pid_file)
        .ok()
        .and_then(|raw| cs::read_pid(&raw))
        == Some(held.pid);
    if names_us {
        let _ = std::fs::remove_file(&held.pid_file);
    }
}

// ─── The supervisor ─────────────────────────────────────────────────────

/// What the supervisor needs from its surroundings — the hub's database and
/// files in production ([`HubHost`]), a fake in the tests.
pub trait NativeHost {
    /// The `local_models` endpoint row.
    fn row(&self) -> Option<ServiceEndpointRow>;
    /// The launcher's auto-restart toggle (shared by every restarter).
    fn auto_restart_enabled(&self) -> bool;
    /// The local model server's watchdog pause marker is present.
    fn paused(&self) -> bool;
    /// Set or clear the shared deliberate-stop marker for a user action.
    fn set_paused(&mut self, paused: bool) -> Result<(), String>;
    fn paths(&mut self) -> Result<NativePaths, String>;
    /// Write the router preset (`models.ini`) the descriptor's
    /// `--models-preset` names, from the current model registry. Called before
    /// EVERY spawn (first start and respawn): the models the server serves
    /// change as they are provisioned, and a start without the file fails.
    fn write_preset(&mut self) -> Result<(), String>;
    fn log_path(&self) -> PathBuf;
    /// Write the [`DEFERRAL_ID`] row.
    fn emit_unsupervised(&mut self, detected: &str) -> Result<(), String>;
    /// Clear the [`DEFERRAL_ID`] row (a no-op when it is absent).
    fn resolve_unsupervised(&mut self) -> Result<(), String>;
}

/// What one tick found or did.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Tick {
    /// [`shutdown`] ran; nothing is started any more.
    Closed,
    /// The row is not a VCO-managed native row.
    Inactive,
    /// Paused: nothing runs (a held child was stopped when the marker appeared).
    Paused,
    /// The held child was stopped because the row stopped being native/managed.
    Stopped(Option<u32>),
    /// Nothing started: the descriptor or its paths were refused.
    Refused(String),
    /// Nothing started: something this hub does not hold answers on the port.
    PortTaken(u16),
    Started(u32),
    /// The first start failed; one respawn follows after the backoff.
    StartFailed(String),
    Alive(u32),
    Respawned(u32),
    /// Dead, waiting out the backoff.
    NotDue,
    /// Dead, and the auto-restart toggle is off.
    NotRestarting,
    /// Dead after its one respawn (or the respawn failed): the deferral is
    /// written and nothing is restarted again this session.
    GaveUp,
}

/// The result returned by the hub's native Services lifecycle route.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct UserActionOutcome {
    pub action: String,
    pub running: bool,
    pub pid: Option<u32>,
}

/// Why the hub's native Services lifecycle route ran no action
/// ([`service_action`]). The route maps [`Self::ShuttingDown`] to 503 and
/// every other variant to the failure it always reported.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ServiceActionError {
    /// The supervisor is not installed in this hub process.
    NotSupervised,
    /// The hub's shutdown trigger is set ([`crate::shutdown`]): no Start or
    /// Restart begins any more. A Stop is still served.
    ShuttingDown,
    /// The action refused or failed; the text is the supervisor's.
    Failed(String),
}

pub struct NativeSupervisor {
    slot: Mutex<Option<Supervised>>,
    held: Option<Held>,
    /// A dead hub's identity-proven child. It has no `Child` handle, so it is
    /// tracked separately and stopped by pid + exact start token + own group.
    adopted: Option<Held>,
    /// A failed Replace stop is not retried every watchdog tick. The one
    /// emitted deferral tells the user to stop the recorded process/restart.
    replace_gave_up: bool,
    backoff: Duration,
    deferral_emitted: bool,
    deferral_attempts: u8,
    /// The [`DEFERRAL_ID`] row was cleared this session (positive evidence:
    /// the held child answered `/health`).
    resolved: bool,
    resolve_attempts: u8,
    closed: bool,
    last_note: Option<String>,
    last_health: Option<HealthReading>,
    log: Option<PathBuf>,
}

impl Default for NativeSupervisor {
    fn default() -> Self {
        Self::with_backoff(cs::RESPAWN_BACKOFF)
    }
}

impl NativeSupervisor {
    /// A supervisor whose respawn waits `backoff` (production: the shared
    /// [`cs::RESPAWN_BACKOFF`]).
    pub fn with_backoff(backoff: Duration) -> Self {
        NativeSupervisor {
            slot: Mutex::new(None),
            held: None,
            adopted: None,
            replace_gave_up: false,
            backoff,
            deferral_emitted: false,
            deferral_attempts: 0,
            resolved: false,
            resolve_attempts: 0,
            closed: false,
            last_note: None,
            last_health: None,
            log: None,
        }
    }

    /// The pid of the live child this hub holds.
    pub fn held_pid(&self) -> Option<u32> {
        if let Some(pid) = cs::poll(&self.slot) {
            return Some(pid);
        }
        self.adopted.as_ref().and_then(|h| {
            (start_token_verdict(
                h.start_token.as_deref(),
                process_start_token(h.pid).as_deref(),
            ) == StartTokenVerdict::Same
                && pid_is_alive(h.pid))
            .then_some(h.pid)
        })
    }

    fn has_entry(&self) -> bool {
        self.adopted.is_some() || self.slot.lock().map(|g| g.is_some()).unwrap_or(false)
    }

    /// Log `msg` once — a steady refusal is one line, not one per tick.
    fn note(&mut self, msg: &str) {
        if self.last_note.as_deref() != Some(msg) {
            tracing::warn!("[vct-hub] native local model server: {}", msg);
            self.last_note = Some(msg.to_string());
        }
    }

    fn report_unsupervised(&mut self, host: &mut dyn NativeHost, detected: String) {
        if self.deferral_emitted || self.deferral_attempts >= MAX_DEFERRAL_ATTEMPTS {
            return;
        }
        self.deferral_attempts += 1;
        match host.emit_unsupervised(&detected) {
            Ok(()) => self.deferral_emitted = true,
            Err(e) => tracing::warn!(
                "[vct-hub] native local model server: could not record `{}`: {}",
                DEFERRAL_ID,
                e
            ),
        }
    }

    /// Run an explicit Services-page Start / Stop / Restart. The hub route
    /// calls this directly, so Stop does not wait for the next watchdog tick.
    /// Only the child this supervisor holds is ever signalled; a listener it
    /// does not hold is left alone.
    pub fn user_action(
        &mut self,
        host: &mut dyn NativeHost,
        action: &str,
    ) -> Result<UserActionOutcome, String> {
        if !matches!(action, "start" | "stop" | "restart") {
            return Err(format!("invalid native lifecycle action {action:?}"));
        }
        if self.closed {
            return Err("the native local model server supervisor is shut down".into());
        }
        if !is_native_managed(host.row().as_ref()) {
            return Err("local_models is not an enabled VCO-managed native endpoint".into());
        }
        match action {
            "stop" => {
                host.set_paused(true)?;
                self.stop_held_checked()?;
                Ok(self.action_outcome(action))
            }
            "start" => {
                host.set_paused(false)?;
                self.start_for_user(host, action)
            }
            "restart" => {
                // Intent before action: an automatic tick cannot respawn the
                // child between its verified stop and the fresh start.
                host.set_paused(true)?;
                self.stop_held_checked()?;
                host.set_paused(false)?;
                self.start_for_user(host, action)
            }
            _ => unreachable!(),
        }
    }

    fn action_outcome(&self, action: &str) -> UserActionOutcome {
        let pid = self.held_pid();
        UserActionOutcome {
            action: action.to_string(),
            running: pid.is_some(),
            pid,
        }
    }

    fn start_for_user(
        &mut self,
        host: &mut dyn NativeHost,
        action: &str,
    ) -> Result<UserActionOutcome, String> {
        if self.held_pid().is_none() {
            // Empty a dead/GaveUp entry and cancel its old respawn budget. A
            // manual Start is a fresh supervision session for this child.
            self.stop_held_checked()?;
        }
        self.deferral_emitted = false;
        self.deferral_attempts = 0;
        self.resolved = false;
        self.resolve_attempts = 0;
        // A user action retries a previously unconfirmed previous-runtime
        // replacement through the SAME orphan identity and stop checks. Only
        // the automatic path suppresses repeats after its one bounded try.
        self.replace_gave_up = false;
        match self.tick(host) {
            Tick::Started(_) | Tick::Alive(_) | Tick::Respawned(_) => {
                Ok(self.action_outcome(action))
            }
            Tick::PortTaken(port) => {
                let reason = self.last_note.clone().unwrap_or_else(|| {
                    format!("port {port} answers for a process this hub does not hold")
                });
                Err(format!(
                    "{reason}. VCO did not start a second server. Stop the recorded listener \
                     through its owner if it is still running, or move VCO's endpoint: \
                     `python -m vco_lib.service_endpoints move --service local_models \
                     --port <free-port>`"
                ))
            }
            Tick::Refused(why) | Tick::StartFailed(why) => Err(why),
            other => Err(format!(
                "the native local model server did not start: {other:?}"
            )),
        }
    }

    pub fn tick(&mut self, host: &mut dyn NativeHost) -> Tick {
        if self.closed {
            return Tick::Closed;
        }
        if !is_native_managed(host.row().as_ref()) {
            if self.has_entry() {
                let pid = self.stop_held();
                tracing::info!(
                    "[vct-hub] native local model server: the local_models row is no longer \
                     a VCO-managed native row; stopped the server this hub held ({:?}).",
                    pid
                );
                return Tick::Stopped(pid);
            }
            return Tick::Inactive;
        }
        if host.paused() {
            if self.has_entry() {
                let pid = self.stop_held();
                tracing::info!(
                    "[vct-hub] native local model server: paused (stopped on purpose); \
                     stopped the server this hub held ({:?}) and starting nothing.",
                    pid
                );
            }
            return Tick::Paused;
        }
        if self.has_entry() {
            return self.supervise_entry(host);
        }
        self.first_start(host)
    }

    fn first_start(&mut self, host: &mut dyn NativeHost) -> Tick {
        let paths = match host.paths() {
            Ok(p) => p,
            Err(e) => {
                self.note(&format!(
                    "cannot resolve its paths, so nothing is started: {e}"
                ));
                return Tick::Refused(e);
            }
        };
        let launch = match load_launch(&paths) {
            Ok(l) => l,
            Err(e) => {
                self.note(&format!("not started: {e}"));
                self.report_unsupervised(
                    host,
                    format!("The native launch descriptor was refused: {e}"),
                );
                return Tick::Refused(e);
            }
        };
        if let Some(row) = host.row() {
            if row.port != launch.port {
                let why = format!(
                    "launch.json serves port {} while the local_models row names port {}; \
                     refusing to launch or clear health on the wrong endpoint",
                    launch.port, row.port
                );
                self.note(&why);
                self.report_unsupervised(host, why.clone());
                return Tick::Refused(why);
            }
        }
        // Asked about the address THIS server binds (`launch.host`): on
        // Windows and macOS that is the wildcard address. A listener on
        // another interface alone leaves the port FREE on both (it coexists
        // with the wildcard server there); on Linux the wildcard bind
        // collides with it, and on Windows a LOOPBACK socket makes the
        // loopback bind the verdict also asks fail. `BindAuthority` has the
        // rule table.
        let port_occupied = cs::port_occupied(launch.port, &launch.host, PROBE_TIMEOUT);
        if self.replace_gave_up {
            if port_occupied {
                return Tick::GaveUp;
            }
            // The orphan eventually exited on its own: its failure must not
            // block the descriptor for the rest of this hub session.
            self.replace_gave_up = false;
        }
        if port_occupied {
            match proven_dead_hub_orphan(&paths, &launch) {
                Ok(OrphanProof::Adopt(held)) => {
                    let pid = held.pid;
                    // Re-point the existing record at THIS hub only after all
                    // identity checks passed. The process is not replaced.
                    write_pid_file(&held, &launch.exe, launch.port);
                    self.adopted = Some(held);
                    self.log = Some(host.log_path());
                    self.last_note = None;
                    self.last_health = None;
                    tracing::warn!(
                        "[vct-hub] native local model server: re-adopted the identity-proven \
                         orphan (pid {}) left by the dead recording hub.",
                        pid
                    );
                    return Tick::Alive(pid);
                }
                Ok(OrphanProof::Replace(held)) => {
                    let pid = held.pid;
                    let stopped = held
                        .start_token
                        .as_deref()
                        .is_some_and(|token| cs::stop_adopted_tree(pid, token, STOP_GRACE));
                    if !stopped {
                        self.replace_gave_up = true;
                        let why = format!(
                            "the previous-runtime orphan (pid {pid}) could not be confirmed stopped; \
                             leaving it untouched rather than launching a second server. Replacement \
                             is paused while that process keeps the port occupied; once it exits, a \
                             later hub tick retries the current descriptor automatically"
                        );
                        self.note(&why);
                        self.report_unsupervised(host, why);
                        return Tick::PortTaken(launch.port);
                    }
                    remove_pid_file(&held);
                    self.note(&format!(
                        "stopped the start-token-proven previous-runtime orphan (pid {pid}); \
                         starting the current descriptor"
                    ));
                }
                Err(why) => {
                    let detected = format!(
                        "Port {} answers, but its pid record is not a proven orphan of a dead \
                         VCO hub ({why}); the process is left untouched and remains unsupervised.",
                        launch.port
                    );
                    self.note(&detected);
                    self.report_unsupervised(host, detected);
                    return Tick::PortTaken(launch.port);
                }
            }
        }
        if let Err(e) = host.write_preset() {
            self.note(&format!(
                "not started: models.ini could not be written: {e}"
            ));
            self.report_unsupervised(
                host,
                format!("The native server's models.ini could not be written: {e}"),
            );
            return Tick::Refused(e);
        }
        let log = host.log_path();
        match spawn_launch(&launch, &log) {
            Ok(child) => {
                let pid = child.id();
                if let Ok(mut g) = self.slot.lock() {
                    *g = Some(Supervised::new(child, launch.port));
                }
                self.record_held(pid, &launch, &paths);
                self.log = Some(log.clone());
                self.last_note = None;
                self.last_health = None;
                tracing::info!(
                    "[vct-hub] native local model server: started {} (pid {}) on port {}; \
                     output in {}.",
                    launch.exe.display(),
                    pid,
                    launch.port,
                    log.display()
                );
                Tick::Started(pid)
            }
            Err(e) => {
                if let Ok(mut g) = self.slot.lock() {
                    *g = Some(Supervised::failed_start(launch.port));
                }
                tracing::error!("[vct-hub] native local model server: {}", e);
                Tick::StartFailed(e)
            }
        }
    }

    fn record_held(&mut self, pid: u32, launch: &Launch, paths: &NativePaths) {
        let held = Held {
            pid,
            start_token: process_start_token(pid),
            pid_file: paths.pid_file.clone(),
            port: launch.port,
        };
        write_pid_file(&held, &launch.exe, launch.port);
        self.held = Some(held);
    }

    fn supervise_entry(&mut self, host: &mut dyn NativeHost) -> Tick {
        let row_port = host.row().map(|r| r.port);
        let active_port = self.adopted.as_ref().map(|h| h.port).or_else(|| {
            self.slot
                .lock()
                .ok()
                .and_then(|g| g.as_ref().map(|e| e.port))
        });
        if let (Some(row), Some(active)) = (row_port, active_port) {
            if row != active {
                let stopped = self.stop_held();
                let why = if stopped.is_some() {
                    format!(
                        "the local_models row now names port {row} while the held server used \
                         {active}; stopped only that held server and refusing the mismatch"
                    )
                } else {
                    format!(
                        "the local_models row now names port {row} while the held server used \
                         {active}; its tree stop is NOT confirmed and the mismatch is refused"
                    )
                };
                self.note(&why);
                self.report_unsupervised(host, why.clone());
                return Tick::Refused(why);
            }
        }
        if let Some(h) = self.adopted.as_ref() {
            let alive = pid_is_alive(h.pid)
                && start_token_verdict(
                    h.start_token.as_deref(),
                    process_start_token(h.pid).as_deref(),
                ) == StartTokenVerdict::Same;
            if alive {
                let pid = h.pid;
                self.watch_alive(host, pid);
                return Tick::Alive(pid);
            }
        }
        if let Some(h) = self.adopted.take() {
            tracing::warn!(
                "[vct-hub] native local model server: the re-adopted server (pid {}) exited.",
                h.pid
            );
            remove_pid_file(&h);
            if let Some(log) = &self.log {
                bound_logs(log);
            }
            if let Ok(mut g) = self.slot.lock() {
                *g = Some(Supervised::failed_start(h.port));
            }
        }
        if let Some(pid) = cs::poll(&self.slot) {
            self.watch_alive(host, pid);
            return Tick::Alive(pid);
        }
        if let Some(log) = &self.log {
            bound_logs(log);
        }
        if let Some(h) = self.held.take() {
            tracing::warn!(
                "[vct-hub] native local model server: the server this hub started (pid {}) \
                 exited.",
                h.pid
            );
            remove_pid_file(&h);
        }
        if !host.auto_restart_enabled() {
            self.note("it exited and auto-restart is off in the launcher; not restarting.");
            return Tick::NotRestarting;
        }
        let log = host.log_path();
        let mut started: Option<(Launch, NativePaths)> = None;
        let outcome = cs::supervise_with_backoff(&self.slot, self.backoff, |port| {
            let paths = host.paths()?;
            let launch = load_launch(&paths)?;
            if launch.port != port {
                return Err(format!(
                    "launch.json now names port {} but the server ran on {}; not moved",
                    launch.port, port
                ));
            }
            if cs::port_occupied(port, &launch.host, PROBE_TIMEOUT) {
                return Err(format!(
                    "port {port} answers for a process this hub does not hold; adopting nothing"
                ));
            }
            host.write_preset()
                .map_err(|e| format!("models.ini could not be written: {e}"))?;
            let child = spawn_launch(&launch, &log)?;
            started = Some((launch, paths));
            Ok(child)
        });
        match outcome {
            Supervision::Respawned { pid, port } => {
                if let Some((launch, paths)) = started {
                    self.record_held(pid, &launch, &paths);
                }
                self.log = Some(log);
                self.last_health = None;
                tracing::warn!(
                    "[vct-hub] native local model server: restarted it once on port {} (pid {}). \
                     A second death is not restarted.",
                    port,
                    pid
                );
                Tick::Respawned(pid)
            }
            Supervision::RespawnFailed { port, error } => {
                tracing::error!(
                    "[vct-hub] native local model server: the restart on port {} failed: {}",
                    port,
                    error
                );
                self.give_up(host, &format!("its restart failed: {error}"));
                Tick::GaveUp
            }
            Supervision::BudgetSpent => {
                self.give_up(host, "it exited again after its one restart");
                Tick::GaveUp
            }
            Supervision::NotDue => Tick::NotDue,
            Supervision::Alive(pid) => Tick::Alive(pid),
            Supervision::Empty => Tick::Inactive,
        }
    }

    fn give_up(&mut self, host: &mut dyn NativeHost, why: &str) {
        let log = host.log_path();
        bound_logs(&log);
        if self.deferral_emitted || self.deferral_attempts >= MAX_DEFERRAL_ATTEMPTS {
            return;
        }
        let detected = format!(
            "The native local model server this hub started stopped running ({why}); the hub \
             restarts it once per session and will not restart it again. Its output: {}",
            log.display()
        );
        self.report_unsupervised(host, detected);
        tracing::error!(
            "[vct-hub] native local model server: GIVING UP ({}); `{}` recording attempted.",
            why,
            DEFERRAL_ID
        );
    }

    /// The held child answered `/health`: clear the [`DEFERRAL_ID`] row an
    /// earlier hub session wrote, or one written earlier in this session when
    /// an explicit user Start/Restart rearmed resolution. Once per armed
    /// session (bounded retries when the write fails); an automatic respawn in
    /// the session that wrote the row does not clear it.
    fn clear_unsupervised(&mut self, host: &mut dyn NativeHost) {
        if self.resolved || self.deferral_emitted || self.resolve_attempts >= MAX_DEFERRAL_ATTEMPTS
        {
            return;
        }
        self.resolve_attempts += 1;
        match host.resolve_unsupervised() {
            Ok(()) => self.resolved = true,
            Err(e) => tracing::warn!(
                "[vct-hub] native local model server: serving, but clearing `{}` failed: {}",
                DEFERRAL_ID,
                e
            ),
        }
    }

    fn watch_alive(&mut self, host: &mut dyn NativeHost, pid: u32) {
        let port = self.adopted.as_ref().map(|h| h.port).or_else(|| {
            self.slot
                .lock()
                .ok()
                .and_then(|g| g.as_ref().map(|e| e.port))
        });
        if let Some(port) = port {
            // Health is evidence ONLY on the current endpoint row's port.
            if host.row().map(|r| r.port) != Some(port) {
                return;
            }
            let reading = cs::health_status(port, PROBE_TIMEOUT);
            if reading.healthy() {
                self.clear_unsupervised(host);
            }
            if self.last_health != Some(reading) {
                match reading {
                    r if r.healthy() => tracing::info!(
                        "[vct-hub] native local model server: serving on port {} (pid {}).",
                        port,
                        pid
                    ),
                    HealthReading::Status(code) => tracing::info!(
                        "[vct-hub] native local model server: /health answers {} (pid {}; \
                         loading or busy).",
                        code,
                        pid
                    ),
                    HealthReading::Refused => tracing::info!(
                        "[vct-hub] native local model server: pid {} is running but nothing \
                         listens on port {} yet.",
                        pid,
                        port
                    ),
                    HealthReading::Unreadable => tracing::debug!(
                        "[vct-hub] native local model server: /health unreadable this tick."
                    ),
                }
                self.last_health = Some(reading);
            }
        }
        if let Some(log) = &self.log {
            bound_logs(log);
        }
    }

    /// Checked form used by the user-action route: `Ok(None)` means no child
    /// was held; `Err` means a child was present but its stop was not proved.
    pub fn stop_held_checked(&mut self) -> Result<Option<u32>, String> {
        if let Some(h) = self.adopted.take() {
            let pid = h.pid;
            let stopped = h
                .start_token
                .as_deref()
                .is_some_and(|token| cs::stop_adopted_tree(pid, token, STOP_GRACE));
            self.last_health = None;
            if let Some(log) = &self.log {
                bound_logs(log);
            }
            if stopped {
                remove_pid_file(&h);
                return Ok(Some(pid));
            }
            self.note(&format!(
                "the re-adopted server tree (pid {pid}) could not be confirmed stopped; \
                 leaving its pid record for a safe retry"
            ));
            self.adopted = Some(h);
            return Err(format!(
                "the re-adopted native server tree (pid {pid}) could not be confirmed stopped"
            ));
        }
        let (taken, _) = cs::take(&self.slot);
        let held = self.held.take();
        let no_live_child = taken.as_ref().and_then(|e| e.child.as_ref()).is_none();
        let mut stopped = None;
        let mut failure = None;
        if let Some(mut child) = taken.and_then(|e| e.child) {
            let pid = child.id();
            let verified = held.as_ref().is_some_and(|h| {
                h.pid == pid
                    && start_token_verdict(
                        h.start_token.as_deref(),
                        process_start_token(pid).as_deref(),
                    ) == StartTokenVerdict::Same
            });
            let tree_stopped = if verified {
                cs::stop_child_tree(&mut child, STOP_GRACE)
            } else {
                tracing::warn!(
                    "[vct-hub] native local model server: the held pid {} no longer has its \
                     exact recorded start token; stopping the handle only, not its group.",
                    pid
                );
                let _ = child.kill();
                let _ = child.wait();
                false
            };
            if tree_stopped {
                stopped = Some(pid);
            } else {
                let why =
                    format!("the held native server tree (pid {pid}) could not be confirmed empty");
                self.note(&format!("{why}; not reporting a successful tree stop"));
                failure = Some(why);
            }
        }
        if let Some(h) = held {
            if stopped.is_some() || no_live_child {
                remove_pid_file(&h);
            }
        }
        self.last_health = None;
        if let Some(log) = &self.log {
            bound_logs(log);
        }
        match failure {
            Some(why) => Err(why),
            None => Ok(stopped),
        }
    }

    /// Automatic paths retain their historical best-effort shape; the
    /// user-action route uses [`stop_held_checked`] and reports failures.
    pub fn stop_held(&mut self) -> Option<u32> {
        self.stop_held_checked().ok().flatten()
    }

    /// Hub shutdown: stop the held child and start nothing afterwards.
    pub fn close(&mut self) -> Option<u32> {
        self.closed = true;
        self.stop_held()
    }
}

// ─── Production host ────────────────────────────────────────────────────

/// The hub's database, pause marker, Python resolver and deferral writer.
pub struct HubHost {
    db: LauncherDbHandle,
    paths: Option<NativePaths>,
    paths_failed: Option<(Instant, String)>,
    /// Tests: an explicit clone and interpreter for the preset write, so the
    /// real delegate runs against a fixture instead of the running binary's.
    #[cfg(test)]
    preset_cli: Option<vct_launcher_core::services::local_models_key::LaunchCli>,
}

impl HubHost {
    pub fn new(db: LauncherDbHandle) -> Self {
        HubHost {
            db,
            paths: None,
            paths_failed: None,
            #[cfg(test)]
            preset_cli: None,
        }
    }

    /// Tests: a host whose preset write runs `cli`.
    #[cfg(test)]
    pub(crate) fn with_preset_cli(
        db: LauncherDbHandle,
        cli: vct_launcher_core::services::local_models_key::LaunchCli,
    ) -> Self {
        HubHost {
            db,
            paths: None,
            paths_failed: None,
            preset_cli: Some(cli),
        }
    }
}

/// `python -m vco_lib.local_model_server.launch paths --json` — the ONE
/// Rust bridge (`vct_launcher_core::services::local_models_key`), whose reply
/// also names the server's API key file (v0.2.111 NETX), recorded for the
/// hub's other clients of the server.
fn resolve_paths_via_python() -> Result<NativePaths, String> {
    use vct_launcher_core::services::local_models_key;
    let stdout = local_models_key::launch_paths_reply()?;
    if let Ok(key) = local_models_key::parse_key_path(&stdout) {
        local_models_key::set_key_path(key);
    }
    parse_paths_reply(&stdout)
}

impl NativeHost for HubHost {
    fn row(&self) -> Option<ServiceEndpointRow> {
        service_endpoints::machine_row(&self.db.0, CoreService::LocalModels)
    }

    fn auto_restart_enabled(&self) -> bool {
        watcher_enabled(&self.db)
    }

    fn paused(&self) -> bool {
        vct_launcher_core::services::watchdog_pause::is_service_paused(
            CoreService::LocalModels.name(),
        )
    }

    fn set_paused(&mut self, paused: bool) -> Result<(), String> {
        let result = if paused {
            vct_launcher_core::services::watchdog_pause::create_pause_marker(
                CoreService::LocalModels.name(),
            )
        } else {
            vct_launcher_core::services::watchdog_pause::remove_pause_marker(
                CoreService::LocalModels.name(),
            )
        };
        result.map_err(|e| {
            format!(
                "could not {} the local_models watchdog pause marker: {e}",
                if paused { "create" } else { "remove" }
            )
        })
    }

    fn paths(&mut self) -> Result<NativePaths, String> {
        if let Some(p) = &self.paths {
            return Ok(p.clone());
        }
        if let Some((at, why)) = &self.paths_failed {
            if at.elapsed() < PATHS_RETRY {
                return Err(why.clone());
            }
        }
        match resolve_paths_via_python() {
            Ok(p) => {
                self.paths = Some(p.clone());
                self.paths_failed = None;
                Ok(p)
            }
            Err(e) => {
                self.paths_failed = Some((Instant::now(), e.clone()));
                Err(e)
            }
        }
    }

    fn write_preset(&mut self) -> Result<(), String> {
        #[cfg(test)]
        if let Some(cli) = &self.preset_cli {
            return cli.write_native_preset();
        }
        vct_launcher_core::services::local_models_key::write_native_preset()
    }

    fn log_path(&self) -> PathBuf {
        vct_launcher_core::logging::log_dir().join(LOG_BASENAME)
    }

    fn emit_unsupervised(&mut self, detected: &str) -> Result<(), String> {
        let root = vct_launcher_core::orchestrator_manifest::orchestrator_install_root()
            .ok_or("cannot locate the orchestrator clone for the deferral record")?;
        deferral_bridge::emit_deferral_entry(
            &root,
            &root,
            &deferral_bridge::DeferralEntryFields {
                condition_id: DEFERRAL_ID,
                title: "The native local model server is not supervised",
                detected,
                why_deferred: "The hub starts and, after a crash, re-adopts only an \
                               identity-proven native server. Repeated deaths, a descriptor/row \
                               port mismatch, or a foreign or uncertain listener is surfaced \
                               rather than hidden by an unsafe launch, stop, or health clear.",
                command_to_apply: "# Fix the cause named in 'Detected' (and inspect the native server log).\n\
                                   # A foreign/uncertain listener must be stopped through ITS OWNER, or move VCO's row:\n\
                                   python -m vco_lib.service_endpoints move --service local_models --port <free-port>\n\
                                   # A start-token-proven previous-runtime orphan is stopped and replaced automatically by:\n\
                                   python install.py --update\n",
                severity: "warning",
            },
        )
    }

    fn resolve_unsupervised(&mut self) -> Result<(), String> {
        let root = vct_launcher_core::orchestrator_manifest::orchestrator_install_root()
            .ok_or("cannot locate the orchestrator clone for the deferral record")?;
        deferral_bridge::resolve_deferral_conditions(&root, &root, &[DEFERRAL_ID])
    }
}

// ─── Loop ───────────────────────────────────────────────────────────────

static SUPERVISOR: OnceLock<Arc<Mutex<NativeSupervisor>>> = OnceLock::new();

/// Is the native supervisor installed in this hub process?
pub fn supervisor_available() -> bool {
    SUPERVISOR.get().is_some()
}

/// The existing `/services/local_models/{action}` route's production entry.
/// Synchronous because process identity checks and child waits are blocking;
/// the HTTP handler runs it on Tokio's blocking pool.
pub fn service_action(
    db: LauncherDbHandle,
    action: &str,
) -> Result<UserActionOutcome, ServiceActionError> {
    let supervisor = SUPERVISOR
        .get()
        .ok_or(ServiceActionError::NotSupervised)?
        .clone();
    let mut supervisor = supervisor.lock().unwrap_or_else(|p| p.into_inner());
    let mut host = HubHost::new(db);
    run_user_action(&mut supervisor, &mut host, action, &crate::shutdown::is_requested)
}

/// Run an explicit Services-page Start / Stop / Restart on `supervisor`,
/// with the shutdown gate [`user_action`] itself cannot hold: once the hub's
/// trigger is set, a Start or a Restart is refused HERE, under the
/// supervisor lock, so an action that was only queued behind an in-flight
/// one when the trigger arrived never begins afterwards. An action counts
/// as begun at this check; one that passed it finishes inside the budget
/// the hub's shutdown waits out. A Stop starts nothing and is still served.
pub(crate) fn run_user_action(
    supervisor: &mut NativeSupervisor,
    host: &mut dyn NativeHost,
    action: &str,
    shutting_down: &dyn Fn() -> bool,
) -> Result<UserActionOutcome, ServiceActionError> {
    if matches!(action, "start" | "restart") && shutting_down() {
        return Err(ServiceActionError::ShuttingDown);
    }
    supervisor
        .user_action(host, action)
        .map_err(ServiceActionError::Failed)
}

/// One tick of the supervisor loop, behind the shutdown gate. The gate is
/// read UNDER the supervisor lock: a tick that queued behind an in-flight
/// action when the trigger was set must not win the lock ahead of
/// [`shutdown`] and start a child outside the stop's budget. An action
/// already in flight finishes inside its own budget, and `shutdown` (waiting
/// on the same lock) then stops the child.
pub(crate) fn gated_tick(
    supervisor: &Mutex<NativeSupervisor>,
    host: &mut dyn NativeHost,
    shutting_down: &dyn Fn() -> bool,
) -> Tick {
    let mut s = supervisor.lock().unwrap_or_else(|p| p.into_inner());
    if shutting_down() {
        return Tick::Closed;
    }
    s.tick(host)
}

/// Spawn the supervisor loop. Called once from `server::start_hub_server`.
pub fn spawn_local_models_native(db: LauncherDbHandle) {
    if !parse_enabled(std::env::var(ENV_ENABLED).ok().as_deref()) {
        tracing::info!(
            "[vct-hub] native local model server supervisor DISABLED via {}=0.",
            ENV_ENABLED
        );
        return;
    }
    let interval = Duration::from_secs(parse_interval_with(
        std::env::var(ENV_INTERVAL).ok().as_deref(),
        DEFAULT_INTERVAL_SECS,
        MIN_INTERVAL_SECS,
    ));
    let supervisor = SUPERVISOR
        .get_or_init(|| Arc::new(Mutex::new(NativeSupervisor::default())))
        .clone();
    let host = Arc::new(Mutex::new(HubHost::new(db)));
    tokio::spawn(async move {
        // A short first wait (the hub has just bound), then the interval.
        let mut wait = Duration::from_secs(MIN_INTERVAL_SECS);
        loop {
            tokio::time::sleep(wait).await;
            wait = interval;
            let supervisor = supervisor.clone();
            let host = host.clone();
            let ticked = tokio::task::spawn_blocking(move || {
                let mut h = host.lock().unwrap_or_else(|p| p.into_inner());
                gated_tick(&supervisor, &mut *h, &crate::shutdown::is_requested)
            })
            .await;
            match ticked {
                Ok(Tick::Closed) => return,
                Ok(t) => tracing::trace!("[vct-hub] native local model server tick: {:?}", t),
                Err(e) => {
                    tracing::warn!("[vct-hub] native local model server: a tick failed: {}", e)
                }
            }
        }
    });
}

/// Hub shutdown: stop the native server this hub holds. Called from `main.rs`
/// after the shutdown signal; a no-op when the loop never ran.
pub fn shutdown() {
    if let Some(s) = SUPERVISOR.get() {
        let mut s = s.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(pid) = s.close() {
            tracing::info!(
                "[vct-hub] native local model server (pid {}) stopped with the hub.",
                pid
            );
        }
    }
}

#[cfg(test)]
#[path = "local_models_native_test.rs"]
mod tests;
