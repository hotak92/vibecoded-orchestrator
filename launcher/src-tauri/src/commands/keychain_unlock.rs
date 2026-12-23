// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! v0.2.110 (keychain-lock incident): the commands behind the launcher's
//! "Your keychain is locked" banner and its **Unlock keychain** button.
//!
//! The promise this fulfils: every locked-keychain hint used to say "unlock
//! the login keychain or open the launcher to restore secret resolution" —
//! but an open launcher does NOT unlock anything. Now the launcher detects
//! the locked store (the SAME probe the hub's `/env` route gates on,
//! `secrets::probe_default_collection_locked`) and offers a button that asks
//! the OS to unlock:
//!
//!   * Linux — Secret Service `Unlock` on the default/login collection then
//!     `Prompt.Prompt` on the returned prompt path, on ONE D-Bus connection
//!     that stays open until the prompt's `Completed` signal (a prompt object
//!     is removed when its creating connection disconnects, so two separate
//!     connections fail with "Object does not exist"). Implemented by
//!     `secrets::unlock_login_collection_interactive` over the shared
//!     persistent session.
//!   * macOS — no read-only lock signal exists in this codebase (the non-Linux
//!     probe is always UNKNOWN), so no launcher button is offered. Locked-store
//!     hints direct macOS users to Keychain Access instead. Enabling a macOS
//!     button requires a proven, non-prompting lock probe first.
//!   * Windows — Credential Manager has no lock concept: never offered, and
//!     the command refuses.
//!
//! The password is collected by the OS dialog only — nothing here reads,
//! logs or stores it. After the action the post-lock state is re-checked and
//! returned, so the banner clears itself on a successful unlock.

use serde::Serialize;
use tauri::command;
use vct_launcher_core::secrets::{self, KeychainError};

/// The platform arms the unlock offer knows about.
// Each variant is constructed by `current_platform` on ITS OWN target (and
// by the decision-matrix tests on every target) — a cross-platform enum
// legitimately has per-build "unconstructed" variants.
#[allow(dead_code)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Platform {
    Linux,
    Macos,
    Windows,
    Other,
}

/// The platform this binary was built for.
pub fn current_platform() -> Platform {
    #[cfg(target_os = "linux")]
    {
        Platform::Linux
    }
    #[cfg(target_os = "macos")]
    {
        Platform::Macos
    }
    #[cfg(target_os = "windows")]
    {
        Platform::Windows
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos", target_os = "windows")))]
    {
        Platform::Other
    }
}

/// THE offer decision (pure, unit-tested): offer the Unlock keychain button
/// iff the store is DEFINITELY locked AND the platform has an unlock mechanism.
///
///   * locked (`Some(true)`) on Linux → offer.
///   * unlocked (`Some(false)`) or UNKNOWN (`None`) → nothing: an unknown
///     state must not cry "locked" (the probe could not look — same honesty
///     rule as the hub's `keychain_locked` vs `keychain_unavailable` split).
///   * macOS → NEVER offer until a real read-only lock probe exists; the old
///     unconditional UNKNOWN probe made the button permanently unreachable.
///   * Windows (and any other platform) → NEVER offer: Credential Manager
///     has no lock concept.
pub fn unlock_offer_decision(platform: Platform, locked: Option<bool>) -> bool {
    match platform {
        Platform::Linux => locked == Some(true),
        Platform::Macos | Platform::Windows | Platform::Other => false,
    }
}

/// The banner's view of the keychain lock state (camelCase over IPC).
#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct KeychainLockStatus {
    /// `"locked"` | `"unlocked"` | `"unknown"`.
    pub state: &'static str,
    /// Whether the UI should offer the Unlock keychain button.
    pub offer_unlock: bool,
    /// `"linux"` | `"macos"` | `"windows"` | `"other"`.
    pub platform: &'static str,
}

fn platform_name(platform: Platform) -> &'static str {
    match platform {
        Platform::Linux => "linux",
        Platform::Macos => "macos",
        Platform::Windows => "windows",
        Platform::Other => "other",
    }
}

/// Map a probe answer to the banner status (pure, unit-tested).
pub fn status_from_probe(platform: Platform, locked: Option<bool>) -> KeychainLockStatus {
    let state = match locked {
        Some(true) => "locked",
        Some(false) => "unlocked",
        None => "unknown",
    };
    KeychainLockStatus {
        state,
        offer_unlock: unlock_offer_decision(platform, locked),
        platform: platform_name(platform),
    }
}

fn unsupported_unlock_message(platform: Platform) -> &'static str {
    match platform {
        Platform::Macos => {
            "macOS lock state has no read-only probe here — unlock it in Keychain Access, then retry"
        }
        Platform::Linux | Platform::Windows | Platform::Other => {
            "this platform's credential store has no supported unlock action"
        }
    }
}

/// Probe the OS keychain lock state for the banner. Read-only, never prompts
/// (the probe is two pure D-Bus reads on Linux; other platforms answer
/// UNKNOWN). The synchronous probe runs on the blocking pool: it can queue
/// behind an interactive unlock and must never park a Tokio async worker.
async fn keychain_lock_status_with_probe<F>(
    platform: Platform,
    probe: F,
) -> Result<KeychainLockStatus, String>
where
    F: FnOnce() -> Option<bool> + Send + 'static,
{
    let locked = tauri::async_runtime::spawn_blocking(probe)
        .await
        .map_err(|e| format!("keychain lock probe: blocking task join failed: {e}"))?;
    Ok(status_from_probe(platform, locked))
}

#[command]
pub async fn keychain_lock_status() -> Result<KeychainLockStatus, String> {
    keychain_lock_status_with_probe(current_platform(), secrets::probe_default_collection_locked)
        .await
}

/// Ask the OS to unlock the keychain (the banner's button). Refuses where no
/// supported unlock action exists — the SAME decision that hides the button,
/// so a stale UI can never trigger one. Returns the post-action status so the
/// banner clears on success.
#[command]
pub async fn keychain_unlock() -> Result<KeychainLockStatus, String> {
    let platform = current_platform();
    // The offer decision is the gate: `Some(true)` asks "would this platform
    // offer unlock if locked?" — true only on Linux, which has both a real
    // lock probe and an OS-prompt unlock path.
    if !unlock_offer_decision(platform, Some(true)) {
        return Err(unsupported_unlock_message(platform).into());
    }
    // The unlock can wait on a human at the OS dialog (up to the shared
    // connection's 120s prompt bound) — run it on the blocking pool, never on
    // a tokio async worker (the same rule as commands/blocking.rs).
    let result = tauri::async_runtime::spawn_blocking(move || match platform {
        Platform::Linux => secrets::unlock_login_collection_interactive(),
        Platform::Macos | Platform::Windows | Platform::Other => Err(KeychainError::Other(
            unsupported_unlock_message(platform).into(),
        )),
    })
    .await
    .map_err(|e| format!("keychain unlock: blocking task join failed: {e}"))?;
    match result {
        Ok(locked) => Ok(status_from_probe(platform, locked)),
        Err(e) => Err(format!("{e}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// THE decision matrix the brief names: locked → offer unlock;
    /// unlocked → nothing; Windows → never offer. UNKNOWN → nothing (an
    /// indeterminate probe must not cry "locked").
    #[test]
    fn unlock_offer_decision_matrix() {
        // Linux: only a DEFINITE lock offers the button.
        assert!(
            unlock_offer_decision(Platform::Linux, Some(true)),
            "Linux: locked must offer unlock"
        );
        for locked in [Some(false), None] {
            assert!(
                !unlock_offer_decision(Platform::Linux, locked),
                "Linux: unlocked/unknown must offer nothing (locked={locked:?})"
            );
        }
        // macOS has no read-only lock probe in this codebase, so its banner
        // button would be unreachable. Windows/Other have no lock concept.
        for platform in [Platform::Macos, Platform::Windows, Platform::Other] {
            for locked in [Some(true), Some(false), None] {
                assert!(
                    !unlock_offer_decision(platform, locked),
                    "{platform:?} has no supported launcher unlock — must never offer (locked={locked:?})"
                );
            }
        }
    }

    /// The status mapping the banner renders: state string + offer flag +
    /// platform name, all derived from the ONE decision.
    #[test]
    fn status_from_probe_maps_state_and_offer() {
        let s = status_from_probe(Platform::Linux, Some(true));
        assert_eq!(s.state, "locked");
        assert!(s.offer_unlock);
        assert_eq!(s.platform, "linux");

        let s = status_from_probe(Platform::Linux, Some(false));
        assert_eq!(s.state, "unlocked");
        assert!(!s.offer_unlock);

        let s = status_from_probe(Platform::Linux, None);
        assert_eq!(s.state, "unknown");
        assert!(!s.offer_unlock);

        // A locked answer on Windows still never offers (the command gate
        // reuses the same decision).
        let s = status_from_probe(Platform::Windows, Some(true));
        assert_eq!(s.state, "locked");
        assert!(!s.offer_unlock);
        assert_eq!(s.platform, "windows");

        let s = status_from_probe(Platform::Macos, Some(true));
        assert!(!s.offer_unlock);
        assert_eq!(s.platform, "macos");
    }

    /// The command's refusal gate is the offer decision itself: on a
    /// no-lock platform `unlock_offer_decision(platform, Some(true))` is
    /// false, which is exactly the condition `keychain_unlock` refuses on.
    #[test]
    fn command_gate_refuses_no_lock_platforms() {
        assert!(!unlock_offer_decision(Platform::Windows, Some(true)));
        assert!(!unlock_offer_decision(Platform::Other, Some(true)));
        assert!(unlock_offer_decision(Platform::Linux, Some(true)));
        assert!(!unlock_offer_decision(Platform::Macos, Some(true)));
        assert!(unsupported_unlock_message(Platform::Macos).contains("Keychain Access"));
    }

    /// K-1: a synchronous D-Bus probe must run on the blocking pool, not on the
    /// current-thread async executor. Thread identity makes this deterministic:
    /// the old direct call runs on `async_thread`; spawn_blocking cannot.
    #[test]
    fn lock_status_probe_uses_the_blocking_pool() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .build()
            .expect("current-thread runtime");
        let async_thread = std::thread::current().id();
        let (probe_thread_tx, probe_thread_rx) = std::sync::mpsc::channel();
        let status = runtime
            .block_on(keychain_lock_status_with_probe(
                Platform::Linux,
                move || {
                    probe_thread_tx
                        .send(std::thread::current().id())
                        .expect("record probe thread");
                    Some(true)
                },
            ))
            .expect("probe status");
        assert_eq!(status.state, "locked");
        assert_ne!(
            probe_thread_rx.recv().expect("probe ran"),
            async_thread,
            "the synchronous probe must not occupy the async worker"
        );
    }

    /// REGISTRATION PIN (the repo's established command-registration pattern,
    /// cf. `secrets_cmd.rs`'s signature pins): both commands must be listed in
    /// the app's `invoke_handler` — a command defined but never registered is
    /// a button that invokes into the void.
    #[test]
    fn both_commands_registered_in_invoke_handler() {
        let lib_rs = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("src")
            .join("lib.rs");
        let text = std::fs::read_to_string(&lib_rs).expect("read app lib.rs");
        for cmd in ["keychain_lock_status", "keychain_unlock"] {
            let needle = format!("commands::keychain_unlock::{cmd},");
            assert!(
                text.contains(&needle),
                "{cmd} must be registered in the invoke_handler (looking for {needle:?})"
            );
        }
    }
}
