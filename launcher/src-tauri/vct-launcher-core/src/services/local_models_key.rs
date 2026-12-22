// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The local model server's API key, for the launcher's and the hub's HTTP
//! clients (v0.2.111 NETX, owner ruling 2026-12-16).
//!
//! `llama-server` (container and native) runs with `--api-key-file`; every
//! route but `/health` answers 401 without `Authorization: Bearer <key>`
//! (measured on b13043 — `tests/fixtures/local_models_api_key_probe/`). The
//! key FILE's path has ONE home, `vco_lib.local_model_server.api_key`; this
//! module asks Python for it through the existing bridge
//! (`python -m vco_lib.local_model_server.launch paths --json` → `api_key`,
//! the same reply the hub's native supervisor parses), once per process
//! ([`key_path`]; a failed resolution is not retried for
//! [`RESOLVE_RETRY`]). The key is read from the file on every request (it is
//! tiny, and a re-created key is then picked up without a restart), never
//! logged, and never put in an error message.
//!
//! A missing or unreadable key is an `Err` naming the fix
//! (`python install.py --update`); callers report it — they never retry
//! without the key.

use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Mutex;
use std::time::{Duration, Instant};

use crate::process::CommandExt as _;
use crate::services::native_lifecycle_timing::{PATHS_RESOLVE_BUDGET, PRESET_WRITE_BUDGET};

/// What a missing key tells the user to run.
pub const REMEDY: &str = "python install.py --update";
/// How long a failed path resolution (no Python, no install root) is not
/// retried — a probe loop must not start an interpreter every few seconds.
pub const RESOLVE_RETRY: Duration = Duration::from_secs(600);
/// The model gateway's key-path lookup ([`key_path`]): one `launch paths`
/// run per process, outside the hub's supervisor lock and part of no
/// Restart, so it keeps its own limit. The hub's lifecycle run of the same
/// command is bounded by [`native_lifecycle_timing::PATHS_RESOLVE_BUDGET`].
const RESOLVE_TIMEOUT: Duration = Duration::from_secs(30);

/// Where `python -m vco_lib.local_model_server.launch` runs: the orchestrator
/// clone (its cwd — `vco_lib` resolves from there) and its interpreter.
#[derive(Debug, Clone)]
pub struct LaunchCli {
    root: PathBuf,
    python: PathBuf,
}

impl LaunchCli {
    /// An explicit clone and interpreter (tests drive the real bridge
    /// against a fixture).
    pub fn new(root: impl Into<PathBuf>, python: impl Into<PathBuf>) -> Self {
        LaunchCli {
            root: root.into(),
            python: python.into(),
        }
    }

    /// The running binary's clone and its vco interpreter.
    pub fn resolve() -> Result<Self, String> {
        let root = crate::orchestrator_manifest::orchestrator_install_root()
            .ok_or("cannot locate the orchestrator clone from the running binary")?;
        let python = crate::python_resolve::resolve_python_for_vco_lib()
            .ok_or("no Python interpreter for vco_lib (a broken install)")?;
        Ok(LaunchCli { root, python })
    }

    /// Run one `-m vco_lib.local_model_server.launch <subcommand> --json`
    /// argv here, bounded by `limit`; its stdout. `argv` is a LITERAL at
    /// every call site (the subcommand is not a variable): the argv-contract
    /// test (`tests/test_v0297_vco_lib_argv_contract.py`) reads those
    /// literals and parses them with the module's own parser, which takes
    /// only `paths` and `preset`.
    fn run(&self, argv: [&str; 4], limit: Duration) -> Result<String, String> {
        let mut cmd = Command::new(&self.python).silent();
        cmd.args(argv).current_dir(&self.root);
        let out = crate::process::output_bounded(&mut cmd, None, limit)
            .map_err(|e| format!("{} {}: {e}", self.python.display(), argv.join(" ")))?;
        if !out.status.success() {
            return Err(format!(
                "vco_lib.local_model_server.launch {} exited {}: {} {}",
                argv[2],
                out.status,
                String::from_utf8_lossy(&out.stdout).trim(),
                String::from_utf8_lossy(&out.stderr).trim()
            ));
        }
        Ok(String::from_utf8_lossy(&out.stdout).into_owned())
    }

    /// [`launch_paths_reply`] here, under
    /// [`native_lifecycle_timing::PATHS_RESOLVE_BUDGET`].
    pub fn paths_reply(&self, limit: Duration) -> Result<String, String> {
        self.run(
            ["-m", "vco_lib.local_model_server.launch", "paths", "--json"],
            limit,
        )
    }

    /// [`write_native_preset`] here, under
    /// [`native_lifecycle_timing::PRESET_WRITE_BUDGET`].
    pub fn write_native_preset(&self) -> Result<(), String> {
        parse_preset_reply(&self.run(
            [
                "-m",
                "vco_lib.local_model_server.launch",
                "preset",
                "--json",
            ],
            PRESET_WRITE_BUDGET,
        )?)
    }
}

enum Resolved {
    Path(PathBuf),
    Failed(Instant, String),
}

static KEY_PATH: Mutex<Option<Resolved>> = Mutex::new(None);

/// `python -m vco_lib.local_model_server.launch paths --json`, run from the
/// orchestrator clone (`vco_lib` resolves from that cwd); its stdout. The one
/// Rust bridge to the Python path rules of the local model server (the hub's
/// native supervisor parses the same reply). The hub runs it with the
/// supervisor held, before a start: its limit IS
/// [`native_lifecycle_timing::PATHS_RESOLVE_BUDGET`], the term
/// [`native_lifecycle_timing::ACTION_CLIENT_TIMEOUT_MS`] carries for it.
pub fn launch_paths_reply() -> Result<String, String> {
    LaunchCli::resolve()?.paths_reply(PATHS_RESOLVE_BUDGET)
}

/// `python -m vco_lib.local_model_server.launch preset --json`: write the
/// native server's `models.ini` beside `launch.json`. The hub's native
/// supervisor runs it before every spawn (the preset is rendered by Python,
/// the one home of the router's model table).
pub fn write_native_preset() -> Result<(), String> {
    LaunchCli::resolve()?.write_native_preset()
}

/// The `launch preset --json` reply: `{"ok": true, ...}`.
fn parse_preset_reply(stdout: &str) -> Result<(), String> {
    let v: serde_json::Value = serde_json::from_str(stdout.trim())
        .map_err(|e| format!("launch preset: not JSON ({e}): {}", stdout.trim()))?;
    if v.get("ok").and_then(|o| o.as_bool()) != Some(true) {
        return Err(format!("launch preset: not ok: {}", stdout.trim()));
    }
    Ok(())
}

/// The `api_key` path in a `launch paths --json` reply.
pub fn parse_key_path(stdout: &str) -> Result<PathBuf, String> {
    let v: serde_json::Value = serde_json::from_str(stdout.trim())
        .map_err(|e| format!("launch paths: not JSON ({e}): {}", stdout.trim()))?;
    if v.get("ok").and_then(|o| o.as_bool()) != Some(true) {
        return Err(format!("launch paths: not ok: {}", stdout.trim()));
    }
    v.get("api_key")
        .and_then(|s| s.as_str())
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .ok_or_else(|| format!("launch paths: no `api_key` in {}", stdout.trim()))
}

/// Record the key path (the hub's native supervisor already holds the reply;
/// tests point it at a fixture file).
pub fn set_key_path(path: PathBuf) {
    if let Ok(mut g) = KEY_PATH.lock() {
        *g = Some(Resolved::Path(path));
    }
}

/// Where the key file is (resolved once per process through Python).
pub fn key_path() -> Result<PathBuf, String> {
    let mut g = KEY_PATH
        .lock()
        .map_err(|_| "the local model server key path lock is poisoned".to_string())?;
    match &*g {
        Some(Resolved::Path(p)) => return Ok(p.clone()),
        Some(Resolved::Failed(at, why)) if at.elapsed() < RESOLVE_RETRY => return Err(why.clone()),
        _ => {}
    }
    match LaunchCli::resolve()
        .and_then(|cli| cli.paths_reply(RESOLVE_TIMEOUT))
        .and_then(|out| parse_key_path(&out))
    {
        Ok(p) => {
            *g = Some(Resolved::Path(p.clone()));
            Ok(p)
        }
        Err(e) => {
            let why =
                format!("cannot resolve the local model server key path ({e}) — run {REMEDY}");
            *g = Some(Resolved::Failed(Instant::now(), why.clone()));
            Err(why)
        }
    }
}

/// A key `vco_lib.local_model_server.api_key.ensure_key` writes:
/// 32–256 characters of `[A-Za-z0-9_-]`. MUST MATCH `_KEY_SHAPE` there.
fn well_formed(key: &str) -> bool {
    (32..=256).contains(&key.len())
        && key
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

/// The key in `path`, validated. The error names the path and the fix,
/// never the key.
pub fn read_key(path: &Path) -> Result<String, String> {
    let raw = std::fs::read_to_string(path).map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            format!(
                "the local model server key {} is missing — run {REMEDY} to create it",
                path.display()
            )
        } else {
            format!(
                "the local model server key {} cannot be read ({e}) — check its permissions, or run {REMEDY}",
                path.display()
            )
        }
    })?;
    let key = raw.trim();
    if !well_formed(key) {
        return Err(format!(
            "the local model server key {} is not a key VCO wrote (empty or malformed) — delete it and run {REMEDY}",
            path.display()
        ));
    }
    Ok(key.to_string())
}

/// `Bearer <key>` for this machine's key.
pub fn authorization_value() -> Result<String, String> {
    Ok(format!("Bearer {}", read_key(&key_path()?)?))
}

static LAST_WARNING: Mutex<Option<(Instant, String)>> = Mutex::new(None);

/// Log `why` at WARN — once per distinct message per [`RESOLVE_RETRY`], so a
/// probe loop reports a broken key loudly without flooding the log.
fn warn_rate_limited(why: &str) {
    let Ok(mut g) = LAST_WARNING.lock() else {
        return;
    };
    let due = match &*g {
        Some((at, last)) => last != why || at.elapsed() >= RESOLVE_RETRY,
        None => true,
    };
    if due {
        tracing::warn!("{why}");
        *g = Some((Instant::now(), why.to_string()));
    }
}

/// `rb` with the local model server's `Authorization` header — the ONE way a
/// Rust client of the server authenticates. An `Err` (no readable key) is
/// also logged (rate-limited) so a caller that only shows "down" still
/// leaves the fix in the log.
pub fn authorize(rb: reqwest::RequestBuilder) -> Result<reqwest::RequestBuilder, String> {
    match authorization_value() {
        Ok(value) => Ok(rb.header(reqwest::header::AUTHORIZATION, value)),
        Err(why) => {
            warn_rate_limited(&why);
            Err(why)
        }
    }
}

/// Authorize only the exact own managed loopback endpoint. Any legacy,
/// adopted, LAN, foreign-port or absent-row URL is refused before a request
/// can carry the key. The URL may be any route on that origin.
pub fn authorize_for(
    rb: reqwest::RequestBuilder,
    url: &str,
) -> Result<reqwest::RequestBuilder, String> {
    let row = super::service_endpoints::machine_row_from_disk(
        super::service_endpoints::CoreService::LocalModels,
    );
    authorize_for_row(rb, url, row.as_ref())
}

/// Row-injected form for a hub that already holds its launcher DB handle.
pub fn authorize_for_row(
    rb: reqwest::RequestBuilder,
    url: &str,
    row: Option<&crate::db::service_endpoints::ServiceEndpointRow>,
) -> Result<reqwest::RequestBuilder, String> {
    let own = row
        .map(|row| super::probe_http::local_models_key_origin_for_row(url, row))
        .unwrap_or(false);
    if !own {
        return Err(format!(
            "refusing to send the local model server key to {url}: it is not VCO's own \
             vco_managed loopback local_models endpoint"
        ));
    }
    authorize(rb)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_key_path_is_the_api_key_field_of_the_launch_paths_reply() {
        let reply = r#"{"ok": true, "launch": "/a/launch.json", "runtime_root": "/a/r",
                        "pid_file": "/a/p", "api_key": "/v/keys/local-models.key"}"#; // vco-secret-scan: test-placeholder
        assert_eq!(
            parse_key_path(reply).unwrap(),
            PathBuf::from("/v/keys/local-models.key")
        );
        assert!(parse_key_path(r#"{"ok": true, "launch": "/a"}"#).is_err());
        assert!(parse_key_path(r#"{"ok": false, "api_key": "/k"}"#).is_err()); // vco-secret-scan: test-placeholder
        assert!(parse_key_path("not json").is_err());
    }

    #[test]
    fn a_preset_reply_must_say_ok() {
        assert_eq!(
            parse_preset_reply("{\"ok\": true, \"preset\": \"/m/models.ini\"}\n"),
            Ok(())
        );
        assert!(parse_preset_reply("{\"ok\": false, \"error\": \"disk full\"}").is_err());
        assert!(parse_preset_reply("not json").is_err());
        assert!(parse_preset_reply("").is_err());
    }

    #[test]
    fn a_key_is_read_trimmed_and_a_broken_file_names_the_fix_not_the_key() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("local-models.key");
        let key = "A".repeat(43);
        std::fs::write(&path, format!("{key}\n")).unwrap();
        assert_eq!(read_key(&path).unwrap(), key);

        std::fs::write(&path, "short\n").unwrap();
        let err = read_key(&path).unwrap_err();
        assert!(err.contains(REMEDY) && !err.contains("short"), "{err}");

        let missing = read_key(&dir.path().join("absent.key")).unwrap_err();
        assert!(
            missing.contains("missing") && missing.contains(REMEDY),
            "{missing}"
        );
    }
}
