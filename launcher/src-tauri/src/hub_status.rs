//! Launcher-side probe + control for the detached vct-hub binary.
//!
//! v0.2.21 Step 13. Two surfaces:
//!   * `probe()` — read `<vct_root_dir>/hub.pid` and report Running /
//!     Stale / NotRunning. No HTTP call (uses the same lockfile +
//!     `pid_is_hub` rule the hub itself uses); cheap enough to
//!     run on a 5-second tray poller.
//!   * `stop()` — spawn `vct-hub --stop` synchronously and return the
//!     outcome. Mirrors the discovery chain from `hub_launcher::
//!     find_hub_binary` (Step 6) so the launcher always asks the SAME
//!     binary to shut down that it would start.

use std::path::PathBuf;
use std::process::{Command, Stdio};

use vct_launcher_core::process::CommandExt as _;
use vct_launcher_core::services::hub_identity::pid_is_hub;

const HUB_PID_FILE: &str = "hub.pid";

/// Result of probing the hub's liveness.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HubStatus {
    /// Lockfile present, its PID is a running hub.
    Running { pid: u32 },
    /// Lockfile present, its PID is dead or another program's (after a
    /// crash or a reboot).
    Stale { pid: u32 },
    /// No lockfile.
    NotRunning,
}

/// Path to the hub's lockfile under the launcher's state-root. Mirrors
/// `vct_hub::lockfile::pid_path()` — the launcher doesn't depend on
/// the hub crate (we don't want to drag axum + tokio's full feature
/// set into the launcher build), so the literal string + paths::
/// resolution lives here too.
fn hub_pid_path() -> PathBuf {
    vct_launcher_core::paths::vct_root_dir().join(HUB_PID_FILE)
}

/// Probe the hub's state. Always returns a value — never fails. A
/// missing lockfile is a regular `NotRunning` (not an error).
pub fn probe() -> HubStatus {
    probe_with(pid_is_hub)
}

fn probe_with(is_hub: impl Fn(u32) -> bool) -> HubStatus {
    let Ok(raw) = std::fs::read_to_string(hub_pid_path()) else {
        return HubStatus::NotRunning;
    };
    let Some(first_line) = raw.lines().next() else {
        return HubStatus::NotRunning;
    };
    let Ok(pid) = first_line.trim().parse::<u32>() else {
        // Unparseable lockfile content → treat as not running. The
        // hub's own acquire() path will overwrite next start.
        return HubStatus::NotRunning;
    };
    if is_hub(pid) {
        HubStatus::Running { pid }
    } else {
        HubStatus::Stale { pid }
    }
}

/// One-line label for the tray menu. Stable wording across states so
/// the user can pattern-match at a glance.
pub fn label(status: HubStatus) -> String {
    match status {
        HubStatus::Running { pid } => format!("Hub: running (pid {})", pid),
        HubStatus::Stale { pid } => format!("Hub: stale lockfile (pid {})", pid),
        HubStatus::NotRunning => "Hub: not running".to_string(),
    }
}

/// Outcome of asking the hub to stop.
#[derive(Debug)]
pub enum StopOutcome {
    /// `vct-hub --stop` exited 0. Hub is no longer running.
    Stopped,
    /// `vct-hub --stop` reported there was no hub to stop. Treated as
    /// success for the UX (the user's intent — "be stopped" — is now
    /// satisfied). Currently not produced by `stop()` directly — see
    /// the post-stop probe comment there — but kept as a distinct
    /// variant so future surfaces (e.g. install.py invoking `--stop`
    /// before swap) can distinguish "I told it to stop and it did"
    /// from "I told it to stop and it wasn't running".
    #[allow(dead_code)]
    AlreadyStopped,
    /// Hub binary not found on PATH.
    BinaryNotFound,
    /// Spawn or non-zero exit.
    Failed(String),
}

/// Invoke `vct-hub --stop` via the same discovery chain the launcher
/// uses to START the hub. Synchronous — the Tauri command that wraps
/// this MUST be invoked from a blocking task so it doesn't stall the
/// async runtime. `--stop` itself blocks up to
/// `native_lifecycle_timing::HUB_STOP_TIMEOUT` (minutes: an in-flight
/// native local model server action, then the hub's final child stop — on
/// every OS, since v0.2.112 the Windows CLI sends the hub's shutdown
/// request instead of terminating it), so callers should plan for that.
pub fn stop() -> StopOutcome {
    let Some(bin) = crate::hub_launcher::find_hub_binary() else {
        return StopOutcome::BinaryNotFound;
    };
    let result = Command::new(&bin)
        .silent()
        .arg("--stop")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped()) // captured for error reporting
        .output();
    match result {
        Ok(out) if out.status.success() => {
            // `--stop` returns 0 in BOTH the "stopped a running hub"
            // case and the "no hub was running" case (see Step 5
            // lifecycle::stop). Distinguish by probing afterwards:
            // if probe() returns NotRunning either way, the user's
            // intent is satisfied. We don't try to detect "was it
            // ever running" — that distinction doesn't matter for
            // the menu-item UX.
            match probe() {
                HubStatus::NotRunning => StopOutcome::Stopped,
                _ => StopOutcome::Stopped, // hub did stop; lockfile
                                           // cleanup is best-effort.
            }
        }
        Ok(out) => {
            let stderr = String::from_utf8_lossy(&out.stderr).to_string();
            let code = out.status.code().unwrap_or(-1);
            StopOutcome::Failed(format!("vct-hub --stop exited {}: {}", code, stderr.trim()))
        }
        Err(e) => StopOutcome::Failed(format!("spawn failed: {}", e)),
    }
}

// ─── Boot autostart control (wraps `vct-hub --{register,unregister,}-boot`) ──
//
// The hub's cross-OS boot-autostart (vct-hub/src/boot.rs) is CLI-only.
// These helpers invoke the SAME binary the launcher would start, via
// `find_hub_binary`, so the GUI toggle and the CLI operate on one unit.

/// Tri-state boot-autostart report for the GUI toggle. Mirrors the
/// `vct-hub --boot-status` exit codes (0 enabled, 1 disabled, 2
/// not-installed, 3 inspection error).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BootAutostart {
    /// Unit installed and will fire on login.
    Enabled,
    /// Unit present but not active, OR no unit registered. Both collapse
    /// to "off" for the toggle — the user's mental model is a single
    /// on/off switch, and re-registering is idempotent either way.
    Disabled,
    /// The host init system cannot be inspected (OS not supported, tool
    /// missing). The GUI renders the toggle disabled with an explanatory
    /// hint rather than a misleading "off".
    Unsupported,
}

/// Query the hub's boot-autostart state by exit code. Synchronous — the
/// Tauri wrapper runs it on a blocking task. Binary-not-found maps to
/// `Unsupported` (nothing to inspect).
pub fn boot_status() -> BootAutostart {
    let Some(bin) = crate::hub_launcher::find_hub_binary() else {
        return BootAutostart::Unsupported;
    };
    let out = Command::new(&bin)
        .silent()
        .arg("--boot-status")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
    match out {
        Ok(status) => match status.code() {
            Some(0) => BootAutostart::Enabled,
            // 1 = disabled, 2 = not-installed → both are "off" for the toggle.
            Some(1) | Some(2) => BootAutostart::Disabled,
            // 3 = inspection error, or any other code → cannot determine.
            _ => BootAutostart::Unsupported,
        },
        Err(_) => BootAutostart::Unsupported,
    }
}

/// Enable boot autostart by invoking `vct-hub --register-boot` (idempotent;
/// also enables-and-starts the unit). Returns `Ok(())` on success, `Err`
/// with a user-readable message on failure.
pub fn register_boot() -> Result<(), String> {
    run_boot_op("--register-boot")
}

/// Disable boot autostart by invoking `vct-hub --unregister-boot`
/// (idempotent — unregistering a never-registered unit is a no-op that
/// still exits 0).
pub fn unregister_boot() -> Result<(), String> {
    run_boot_op("--unregister-boot")
}

/// Shared invoke path for the two mutating boot ops. Captures stderr so a
/// failure (e.g. `systemctl` absent on a non-systemd Linux) reaches the
/// user's toast instead of vanishing.
fn run_boot_op(flag: &str) -> Result<(), String> {
    let Some(bin) = crate::hub_launcher::find_hub_binary() else {
        return Err("vct-hub binary not found; cannot change boot autostart. \
             Reinstall or run the launcher from its install folder."
            .to_string());
    };
    let out = Command::new(&bin)
        .silent()
        .arg(flag)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .output()
        .map_err(|e| format!("spawn vct-hub {}: {}", flag, e))?;
    if out.status.success() {
        Ok(())
    } else {
        let stderr = String::from_utf8_lossy(&out.stderr);
        let code = out.status.code().unwrap_or(-1);
        Err(format!(
            "vct-hub {} exited {}: {}",
            flag,
            code,
            stderr.trim()
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use vct_launcher_core::test_env::with_state_dir;
    // v0.2.92: `with_state_dir` + the file-local SERIALIZE mutex used to
    // be defined here — one of five near-identical copies. Every copy
    // ended by UNSETTING `VCT_STATE_DIR` instead of restoring the prior
    // value, which destroyed any outer redirect for every test that ran
    // after it in the same binary. The shared helper restores, and its
    // `GLOBAL_ENV_MUTEX` serialises across the whole workspace rather
    // than only within this file.

    #[test]
    fn probe_returns_not_running_when_no_pidfile() {
        with_state_dir(|_| {
            assert_eq!(probe(), HubStatus::NotRunning);
        });
    }

    #[test]
    fn probe_returns_not_running_on_unparseable_content() {
        with_state_dir(|root| {
            std::fs::write(root.join(HUB_PID_FILE), "not-a-pid\n").unwrap();
            assert_eq!(probe(), HubStatus::NotRunning);
        });
    }

    #[test]
    fn probe_tells_a_running_hub_from_a_reused_pid() {
        with_state_dir(|root| {
            let me = std::process::id();
            std::fs::write(root.join(HUB_PID_FILE), format!("{}\n", me)).unwrap();
            assert_eq!(probe_with(|_| true), HubStatus::Running { pid: me });
            // This test binary is alive and is not the hub.
            assert_eq!(probe(), HubStatus::Stale { pid: me });
        });
    }

    #[test]
    fn probe_returns_stale_when_dead_pid_in_pidfile() {
        with_state_dir(|root| {
            // u32::MAX is rejected by pid_is_alive as a sentinel.
            std::fs::write(root.join(HUB_PID_FILE), format!("{}\n", u32::MAX)).unwrap();
            assert_eq!(probe(), HubStatus::Stale { pid: u32::MAX });
        });
    }

    #[test]
    fn label_strings_are_distinct_for_each_state() {
        let r = label(HubStatus::Running { pid: 42 });
        let s = label(HubStatus::Stale { pid: 42 });
        let n = label(HubStatus::NotRunning);
        assert_ne!(r, s);
        assert_ne!(r, n);
        assert_ne!(s, n);
        assert!(r.contains("42"));
        assert!(s.contains("42"));
    }
}
