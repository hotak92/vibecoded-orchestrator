//! Lifecycle action handlers — wire the CLI commands to the lockfile +
//! HTTP IPC pieces.
//!
//! v0.2.21 Step 5. Each `run_*` function returns a `LifecycleResult`
//! that the binary's `main` translates into an exit code.

use std::process::Command as StdCommand;
use std::time::Duration;

use crate::lockfile::{self, AcquireOutcome};
use vct_launcher_core::process::pid_is_alive;
use vct_launcher_core::process::CommandExt as _;

/// Process-level outcome of a lifecycle action.
#[derive(Debug)]
pub enum LifecycleResult {
    /// Action succeeded; exit 0.
    Ok,
    /// Action succeeded with a status code other than 0 (used by
    /// `--status` to distinguish running / not-running / stale).
    OkExit(i32),
    /// Action failed. The string is printed to stderr.
    Err(String),
}

/// `vct-hub --start-if-not-running`.
///
/// Probe the lockfile; if the owner is alive, exit 0 immediately
/// (idempotent — many call sites: SessionStart hook, .vscode/tasks.
/// json, launcher GUI startup, install.py post-install). If no live
/// owner, spawn a detached child of ourselves with `--foreground` and
/// return immediately so the parent process can exit. The child takes
/// over and runs as a daemon.
///
/// Race-window note: between probing and spawning, another caller
/// could also start the hub. The child's own `acquire()` (run by
/// `main.rs::run_foreground` before the server binds) is genuinely
/// ATOMIC since F-6 (v0.2.73): contenders serialise on the
/// `hub.pid.claim` sidecar, so exactly one duplicate wins the claim
/// and every loser exits with AlreadyRunning. (Pre-v0.2.73 this note
/// relied on "EADDRINUSE on the bind reveals the duplicate", which the
/// port ladder in `server::try_bind` had silently defeated.)
pub fn start_if_not_running() -> LifecycleResult {
    if let Some(pid) = lockfile::read_pid() {
        if pid_is_alive(pid) {
            // v0.2.69 (hub-staleness home #3): liveness alone is not
            // enough — a live hub may be a STALE or FOREIGN binary (a
            // leftover dev build, or an older build a manual
            // `install.py --update` left running). Identity-check it via
            // the ported `running_hub_is_stale` (Linux: /proc/<pid>/exe
            // inode vs ours; elsewhere: recorded build fingerprint).
            let recorded = lockfile::read_identity();
            if lockfile::running_hub_is_stale(pid, recorded.as_deref()) {
                tracing::warn!(
                    pid,
                    identity = recorded.as_deref().unwrap_or("unknown"),
                    "[vct-hub] running hub is a stale or foreign binary; \
                     stopping it so the current binary takes over"
                );
                // Reuse the stop path (signals the pid in the lockfile,
                // waits up to `native_lifecycle_timing::HUB_STOP_TIMEOUT` —
                // for the hub's graceful shutdown on Unix, for the process
                // to be gone after its termination on Windows — and
                // releases the lockfile). Soft-fail: if the stop did not free the
                // lockfile, fall through — the spawn below would no-op on
                // the old hub, no worse than pre-v0.2.69.
                match stop() {
                    LifecycleResult::Ok => {}
                    other => {
                        tracing::error!(
                            outcome = ?other,
                            "[vct-hub] could not stop the stale hub; the current \
                             binary may not take over until it exits"
                        );
                        // If the lockfile is still held by a live owner, do
                        // NOT spawn a duplicate — report no-op.
                        if let Some(still) = lockfile::read_pid() {
                            if pid_is_alive(still) {
                                return LifecycleResult::Ok;
                            }
                        }
                    }
                }
                // Stale hub gone (or lockfile freed) — fall through to spawn.
            } else {
                tracing::info!(
                    pid,
                    "[vct-hub] already running; current binary; nothing to do"
                );
                return LifecycleResult::Ok;
            }
        } else {
            tracing::info!(pid, "[vct-hub] stale lockfile (owner is dead); cleaning up");
            let _ = lockfile::release();
        }
    }

    let exe = match std::env::current_exe() {
        Ok(p) => p,
        Err(e) => return LifecycleResult::Err(format!("cannot resolve own path: {}", e)),
    };

    // Spawn detached. The child inherits our env (VCT_STATE_DIR,
    // VCT_HUB_PORT) so it lands in the same state-root.
    //
    // Unix: setsid() in a pre-exec hook so the child gets its own
    // session and survives parent SIGHUP.
    //
    // Windows: CREATE_NEW_PROCESS_GROUP + DETACHED_PROCESS so the
    // child detaches from this console. We set them via the
    // `windows::process::CommandExt::creation_flags` extension that
    // ships with `std`.
    let mut cmd = StdCommand::new(&exe).silent();
    cmd.arg("--foreground");
    // Drop stdio so the child doesn't inherit pipes that prevent
    // the parent's caller from completing (think: SessionStart hook
    // running this from a Claude Code subshell — if we kept stdout/
    // stderr open, the parent wouldn't return until the child
    // wrote/closed).
    cmd.stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null());

    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        // Safety: setsid() is async-signal-safe per POSIX. We call it
        // in the pre_exec hook (forked child, pre-exec), where only
        // async-signal-safe calls are permitted. No allocations, no
        // mutex acquisition, no Rust runtime work.
        unsafe {
            cmd.pre_exec(|| {
                // Detach from controlling terminal + parent session.
                if libc::setsid() == -1 {
                    // setsid only fails if we're already a session
                    // leader (EPERM). Harmless.
                    let _ = std::io::Error::last_os_error();
                }
                Ok(())
            });
        }
    }

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        // 0x00000008 = DETACHED_PROCESS, 0x00000200 = CREATE_NEW_PROCESS_GROUP.
        // Combining both: child runs without a console window and is
        // immune to the parent's Ctrl-C signal.
        cmd.creation_flags(0x00000008 | 0x00000200);
    }

    match cmd.spawn() {
        Ok(child) => {
            tracing::info!(
                pid = child.id(),
                "[vct-hub] spawned detached background hub"
            );
            LifecycleResult::Ok
        }
        Err(e) => LifecycleResult::Err(format!("failed to spawn vct-hub --foreground: {}", e)),
    }
}

/// `vct-hub --stop`.
///
/// Read the lockfile. If absent → no hub running → exit 0. If present,
/// stop the running hub, then poll for up to
/// `native_lifecycle_timing::HUB_STOP_TIMEOUT` and fail if it is still
/// there when that runs out. What the stop IS depends on the OS:
///
/// * **Unix** — SIGTERM. The hub's graceful shutdown waits for an in-flight
///   native local model server action to release its supervisor, then stops
///   its own child; the wait is sized for that whole sequence, so a
///   legitimate action is not cut short.
/// * **Windows** — `TerminateProcess`: the hub ends AT ONCE. Nothing waits
///   for an in-flight action; it is interrupted wherever it is. The native
///   child is left to the existing orphan design (`local_models_native.rs`,
///   `proven_dead_hub_orphan`): the next hub's tick re-adopts a server whose
///   pid record names a dead recording hub, or replaces an older runtime —
///   both on start-token and argv proof. A server the hub had spawned but
///   not yet recorded has no record to prove it: it reads `PortTaken`, is
///   left untouched and reported. The poll below only waits for the process
///   to be gone. No graceful Windows shutdown request exists: the hub has no
///   shutdown IPC this CLI could use.
///
/// We don't go through HTTP `/api/v1/internal/shutdown` yet — Step 15
/// wires that endpoint. Until then, signal-based shutdown is the only
/// IPC the hub binary understands, which is fine because the server's
/// main task listens on SIGTERM/SIGINT (see `bin/main.rs`).
pub fn stop() -> LifecycleResult {
    let Some(pid) = lockfile::read_pid() else {
        tracing::info!("[vct-hub] no lockfile; assuming hub is not running");
        return LifecycleResult::Ok;
    };

    if !pid_is_alive(pid) {
        tracing::info!(
            pid,
            "[vct-hub] lockfile present but owner is dead; cleaning up"
        );
        let _ = lockfile::release();
        return LifecycleResult::Ok;
    }

    // Send the polite shutdown signal.
    #[cfg(unix)]
    {
        // SIGTERM. Async-signal-safe; kill() returns -1 on failure.
        let rc = unsafe { libc::kill(pid as libc::pid_t, libc::SIGTERM) };
        if rc != 0 {
            return LifecycleResult::Err(format!(
                "kill({}, SIGTERM): {}",
                pid,
                std::io::Error::last_os_error()
            ));
        }
    }
    #[cfg(windows)]
    {
        use windows_sys::Win32::Foundation::CloseHandle;
        use windows_sys::Win32::System::Threading::{
            OpenProcess, TerminateProcess, PROCESS_TERMINATE,
        };
        // Safety: thin FFI calls. We close every handle we open. The
        // pid was validated alive via pid_is_alive above; race with a
        // newly-recycled pid is acceptable (we'd terminate an unrelated
        // process, which is the same risk every signal-based stop has —
        // POSIX has the identical race).
        unsafe {
            let handle = OpenProcess(PROCESS_TERMINATE, 0, pid);
            if handle.is_null() {
                return LifecycleResult::Err(format!(
                    "OpenProcess({}, TERMINATE): {}",
                    pid,
                    std::io::Error::last_os_error()
                ));
            }
            // Exit code 0 signals graceful exit; the hub's signal
            // handler would have used the same code.
            if TerminateProcess(handle, 0) == 0 {
                let e = std::io::Error::last_os_error();
                CloseHandle(handle);
                return LifecycleResult::Err(format!("TerminateProcess({}): {}", pid, e));
            }
            CloseHandle(handle);
        }
    }

    // A native Restart may still hold the supervisor mutex when SIGTERM
    // arrives (Unix). Hub shutdown waits for that action, then stops its own
    // child. Wait for the computed action bound + final tree stop + margin.
    // On Windows the hub was terminated above and this only waits for the
    // process to be gone. This is the code that enforces the former "stop
    // grace must not outlast hub stop" invariant; exceeding it is an error,
    // never a silent successful stop.
    let deadline = std::time::Instant::now()
        + vct_launcher_core::services::native_lifecycle_timing::HUB_STOP_TIMEOUT;
    while std::time::Instant::now() < deadline {
        if !pid_is_alive(pid) {
            // The process is gone. The graceful-shutdown path SHOULD
            // have removed the lockfile; if it didn't, do it now.
            let _ = lockfile::release();
            tracing::info!(pid, "[vct-hub] stopped");
            return LifecycleResult::Ok;
        }
        std::thread::sleep(Duration::from_millis(100));
    }

    LifecycleResult::Err(format!(
        "hub pid {} did not exit within {:.1}s of the stop signal",
        pid,
        vct_launcher_core::services::native_lifecycle_timing::HUB_STOP_TIMEOUT.as_secs_f64()
    ))
}

/// `vct-hub --status`.
///
/// Single-line stdout output + structured exit code:
///   running pid=<N>      → exit 0
///   not-running          → exit 1
///   stale pid=<N>        → exit 2
///
/// The three stdout lines are a MACHINE CONTRACT, not diagnostics: they
/// are the command's answer. `docs/TROUBLESHOOTING.md` instructs users to
/// act on the literal word `stale`, and the format is a documented CLI
/// surface (`docs/CONFIGURATION.md`, `docs/GETTING_STARTED.md`). They
/// stay bare `println!` so no log level, and no future log formatting,
/// can alter or suppress them.
pub fn status() -> LifecycleResult {
    match lockfile::read_pid() {
        Some(pid) if pid_is_alive(pid) => {
            println!("running pid={}", pid); // [vct-print-contract]
            LifecycleResult::Ok
        }
        Some(pid) => {
            println!("stale pid={}", pid); // [vct-print-contract]
            LifecycleResult::OkExit(2)
        }
        None => {
            println!("not-running"); // [vct-print-contract]
            LifecycleResult::OkExit(1)
        }
    }
}

/// Convenience: claim the lockfile or report why we can't. Used by the
/// `Foreground` path in `main.rs` before binding the listener.
pub fn try_acquire_or_exit() -> Result<(), LifecycleResult> {
    match lockfile::acquire() {
        Ok(AcquireOutcome::Claimed) => Ok(()),
        Ok(AcquireOutcome::AlreadyRunning { pid }) => Err(LifecycleResult::Err(format!(
            "another vct-hub is already running (pid {}); refusing to start. \
                 Use `vct-hub --stop` to shut it down first.",
            pid
        ))),
        // v0.2.69: the foreground daemon does NOT auto-kill a stale hub —
        // that is the `--start-if-not-running` wrapper's job (it stops the
        // stale hub then spawns a fresh foreground child). A bare
        // `vct-hub` / `--foreground` over a stale-but-live hub refuses with
        // a clear message so a human stays in control of the kill.
        Ok(AcquireOutcome::StaleVersion {
            pid,
            recorded_identity,
        }) => Err(LifecycleResult::Err(format!(
            "a different (stale or foreign) vct-hub is running (pid {}, identity {}); \
             refusing to start a foreground hub over it. Run \
             `vct-hub --start-if-not-running` to stop it and swap in this binary, \
             or `vct-hub --stop` first.",
            pid,
            recorded_identity.as_deref().unwrap_or("unknown"),
        ))),
        Err(e) => Err(LifecycleResult::Err(format!(
            "failed to acquire lockfile: {}",
            e
        ))),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // The actual lifecycle integration is exercised by the lockfile
    // module's tests + the server's auth tests + a separate process-
    // level smoke test (Step 23 lands an integration test that spawns
    // the real binary and asserts start/status/stop transitions).
    //
    // Here we only cover the pure-function pieces: the `status`
    // mapping is deterministic given a lockfile state.

    use vct_launcher_core::test_env::with_state_dir;
    // v0.2.92: `with_state_dir` + the file-local SERIALIZE mutex used to
    // be defined here — one of five near-identical copies. Every copy
    // ended by UNSETTING `VCT_STATE_DIR` instead of restoring the prior
    // value, which destroyed any outer redirect for every test that ran
    // after it in the same binary. The shared helper restores, and its
    // `GLOBAL_ENV_MUTEX` serialises across the whole workspace rather
    // than only within this file.

    #[test]
    fn status_reports_not_running_when_no_lockfile() {
        with_state_dir(|_root| match status() {
            LifecycleResult::OkExit(1) => {}
            other => panic!("expected OkExit(1), got {:?}", other),
        });
    }

    #[test]
    fn status_reports_running_when_own_pid_is_in_lockfile() {
        with_state_dir(|_root| {
            lockfile::write_pid(std::process::id()).unwrap();
            match status() {
                LifecycleResult::Ok => {}
                other => panic!("expected Ok, got {:?}", other),
            }
        });
    }

    #[test]
    fn status_reports_stale_when_sentinel_pid_in_lockfile() {
        with_state_dir(|_root| {
            // u32::MAX is rejected by pid_is_alive as a sentinel.
            lockfile::write_pid(u32::MAX).unwrap();
            match status() {
                LifecycleResult::OkExit(2) => {}
                other => panic!("expected OkExit(2), got {:?}", other),
            }
        });
    }

    // v0.2.69: the foreground daemon refuses to start over ANY live hub —
    // a same-binary one (AlreadyRunning) or a stale/foreign one
    // (StaleVersion). Both must map to an Err so the daemon never
    // double-binds. Our own live pid running our own exe is the
    // AlreadyRunning case; the stale-mapping arm is exercised structurally
    // by the lockfile decision-matrix tests.
    #[test]
    fn try_acquire_or_exit_refuses_over_own_live_hub() {
        with_state_dir(|_root| {
            lockfile::write_pid(std::process::id()).unwrap();
            match try_acquire_or_exit() {
                Err(LifecycleResult::Err(msg)) => {
                    assert!(
                        msg.contains("already running") || msg.contains("stale"),
                        "refusal message should explain why: {}",
                        msg
                    );
                }
                other => panic!("foreground must refuse over a live hub; got {:?}", other),
            }
        });
    }

    #[test]
    fn try_acquire_or_exit_claims_when_no_hub() {
        with_state_dir(|_root| match try_acquire_or_exit() {
            Ok(()) => {}
            other => panic!("expected Ok(()) on a clean state dir; got {:?}", other),
        });
    }

    // NOTE: `start_if_not_running` is NOT unit-tested here because its
    // success path spawns a detached child of `current_exe()` — under
    // `cargo test` that is the test binary, so a unit test would fork a
    // stray process. The CLI dispatch + spawn is covered by the process-
    // level smoke test (Step 23) and the lockfile decision-matrix tests
    // exercise the stale/fresh branching it relies on.
}
