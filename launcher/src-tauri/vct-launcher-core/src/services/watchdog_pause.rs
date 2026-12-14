// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! Shared pause-marker mechanism for every automatic restarter: the
//! hub-side infra-container watchdog (v0.2.62) and the launcher's services
//! watcher (v0.2.106).
//!
//! ## Why this module exists (the producer/consumer split)
//!
//! The hub watchdog (`vct-hub::infra_watchdog`) skips a service when a
//! marker file exists at `<vct_root>/state/watchdog-paused/<service>` —
//! that marker is the explicit "this service was stopped on purpose, stop
//! restarting it" signal. The CONSUMER (the watchdog, hub process) and the
//! PRODUCER (the launcher's `service_stop` / `services_stop_all` Tauri
//! commands, launcher process) are SEPARATE processes. If each derived the
//! marker path from its own copy of the string, the two would silently
//! drift (different `state/` sub-path, a typo, a future rename) and the
//! producer would write a marker the consumer never reads — re-introducing
//! the very bug this primitive exists to fix (the watchdog fighting a
//! deliberate stop).
//!
//! So the path logic lives HERE, in the shared `vct-launcher-core`, and
//! both the hub and the launcher call the same functions. This mirrors the
//! same shared-path discipline the launcher.db `service_endpoints` rows follow
//! (read by both processes) and `paths::finetune_sentinel_path`
//! (writer = launcher, reader = hub).
//!
//! ## Lifecycle contract
//!
//! - A deliberate STOP of a VCO-managed service (a `vco_managed`
//!   `service_endpoints` row, or no row) CREATES its marker → BOTH
//!   consumers leave it down. Adopted services are never supervised, so
//!   they get none.
//! - A deliberate START / RESTART of the same service REMOVES its marker →
//!   supervision resumes. An AUTOMATIC restart (the launcher watcher's
//!   self-healing path) must NEVER remove it (v0.2.106) — only an explicit
//!   user action does.
//! - A RAW external stop (the user runs `podman stop` themselves, a crash,
//!   an OOM kill) leaves NO marker → the watchdog restarts it (the desired
//!   self-healing behavior).
//!
//! ## Consumers (v0.2.106: one pause rule for every automatic restarter)
//!
//! TWO automatic restarters consult this SAME module — the hub-side infra
//! watchdog (`vct_hub::infra_watchdog`) and the launcher's services
//! watcher (`launcher::services::watcher`). Skipping a paused service and
//! never clearing its marker is the rule for BOTH; there is no second
//! copy of the path logic anywhere.
//!
//! ## Safety
//!
//! `service` is always one of the compiled-in canonical service names
//! ("weaviate" / "local_models" / "code_embed"); callers MUST validate before
//! reaching these functions so the marker name can never be an attacker-
//! controlled path component. All operations are soft-fail: a stat/create/
//! remove error is reported to the caller but never panics.

use std::io;
use std::path::PathBuf;

use crate::services::service_endpoints::CoreService;

/// Directory holding per-service pause markers:
/// `<vct_root>/state/watchdog-paused/`.
pub fn pause_dir() -> PathBuf {
    crate::paths::vct_root_dir()
        .join("state")
        .join("watchdog-paused")
}

/// The marker FILE name for `service`: [`CoreService::pause_marker_name`]
/// for a core service key (`local_models` → `ollama`, the name kept from
/// before v0.2.111), the name itself otherwise. Every writer and reader goes
/// through here, so a marker written before the rename and one written after
/// it are the same file.
pub fn pause_marker_name(service: &str) -> &str {
    match CoreService::from_name(service) {
        Some(core) => core.pause_marker_name(),
        None => service,
    }
}

/// Path to the pause marker for `service`. Its mere EXISTENCE means
/// "paused" — file content is ignored. `service` must be a validated
/// canonical service name (a single safe path component).
pub fn pause_marker_path(service: &str) -> PathBuf {
    pause_dir().join(pause_marker_name(service))
}

/// Is `service` currently paused (marker file present)?
pub fn is_service_paused(service: &str) -> bool {
    pause_marker_path(service).exists()
}

/// CREATE the pause marker for `service` (deliberate-stop signal).
///
/// Idempotent: creating an existing marker is a no-op success. The marker
/// is an empty file; only its existence matters. Returns `Err` only when
/// the directory cannot be created or the file cannot be written — the
/// caller (a launcher stop command) treats this as soft (logs + continues;
/// failing to drop the marker only means the watchdog might restart a
/// service the user stopped, which is recoverable, not data loss).
pub fn create_pause_marker(service: &str) -> io::Result<()> {
    let dir = pause_dir();
    std::fs::create_dir_all(&dir)?;
    let path = pause_marker_path(service);
    // `create_new` would error if it already exists; we want idempotent
    // "ensure present", so a plain create/truncate of an empty file is
    // fine — the content is never read.
    match std::fs::OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(true)
        .open(&path)
    {
        Ok(_) => Ok(()),
        Err(e) => Err(e),
    }
}

/// REMOVE the pause marker for `service` (deliberate-start signal).
///
/// Idempotent: removing an absent marker is a no-op success (NotFound is
/// swallowed). Returns `Err` only on a real filesystem error (permission,
/// I/O) — again soft for the caller.
pub fn remove_pause_marker(service: &str) -> io::Result<()> {
    let path = pause_marker_path(service);
    match std::fs::remove_file(&path) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serial_test::serial;

    /// Redirect `vct_root_dir()` at a temp dir for the duration of a test.
    ///
    /// v0.2.92: was a local `TempRoot` RAII struct that hand-rolled the
    /// save/restore and took NO lock — `#[serial]` only serialises tests
    /// within this binary that also carry the attribute. The shared guard
    /// additionally holds `GLOBAL_ENV_MUTEX`.
    use crate::test_env::{state_dir_guard, StateDirGuard};

    fn temp_root() -> StateDirGuard {
        state_dir_guard()
    }

    #[test]
    #[serial]
    fn marker_path_is_under_watchdog_paused_dir() {
        let _root = temp_root();
        let p = pause_marker_path("weaviate");
        assert!(p.ends_with("state/watchdog-paused/weaviate"), "got {:?}", p);
    }

    #[test]
    #[serial]
    fn create_then_present_then_remove_then_absent() {
        let _root = temp_root();
        assert!(!is_service_paused("ollama"), "must start absent");
        create_pause_marker("ollama").expect("create marker");
        assert!(is_service_paused("ollama"), "must be present after create");
        // Idempotent create.
        create_pause_marker("ollama").expect("second create is no-op");
        assert!(is_service_paused("ollama"));
        remove_pause_marker("ollama").expect("remove marker");
        assert!(!is_service_paused("ollama"), "must be absent after remove");
        // Idempotent remove (absent → Ok).
        remove_pause_marker("ollama").expect("second remove is no-op");
    }

    /// The local model server's marker file keeps its pre-v0.2.111 name: a
    /// marker a user left before the update still pauses it, and a stop
    /// after the update writes the file every reader (Rust and the Python
    /// `ollama_paused`) looks at. Names come from the shared fixture.
    #[test]
    #[serial]
    fn every_service_key_maps_to_the_fixture_marker_file() {
        let _root = temp_root();
        let fixture = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../tests/fixtures/pause_marker_names.json");
        let json: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&fixture).expect("fixture"))
                .expect("json");
        let markers = json["markers"].as_object().expect("markers");
        assert_eq!(markers.len(), CoreService::ALL.len());
        for service in CoreService::ALL {
            let file = markers[service.name()].as_str().expect("marker name");
            create_pause_marker(service.name()).expect("create");
            assert!(
                pause_dir().join(file).is_file(),
                "{} wrote {file}",
                service.name()
            );
            remove_pause_marker(service.name()).expect("remove");
            assert!(!pause_dir().join(file).exists());
            // A marker left on disk under that name pauses the service key.
            std::fs::write(pause_dir().join(file), b"").unwrap();
            assert!(
                is_service_paused(service.name()),
                "{} reads {file}",
                service.name()
            );
            remove_pause_marker(service.name()).expect("remove");
        }
        assert!(
            !pause_dir().join("local_models").exists(),
            "no second marker name"
        );
    }

    /// v0.2.111 P7: the Python writer (`vco_lib/watchdog_pause.py`) mirrors
    /// this module; both are pinned to the same fixture — the path under the
    /// vct root and the bytes a create leaves (an existing marker truncated).
    #[test]
    #[serial]
    fn writer_matches_the_shared_parity_fixture() {
        let _root = temp_root();
        let text = include_str!("../../../../../tests/fixtures/watchdog_pause_parity.json");
        let doc: serde_json::Value = serde_json::from_str(text).expect("fixture parses");
        let dir: Vec<&str> = doc["dir"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap())
            .collect();
        let content = doc["content"].as_str().unwrap();
        let mut expected_dir = crate::paths::vct_root_dir();
        for part in &dir {
            expected_dir = expected_dir.join(part);
        }
        assert_eq!(pause_dir(), expected_dir);
        for service in doc["services"].as_array().unwrap() {
            let service = service.as_str().unwrap();
            std::fs::create_dir_all(pause_dir()).unwrap();
            std::fs::write(pause_marker_path(service), b"stale").unwrap();
            create_pause_marker(service).expect("create marker");
            assert_eq!(
                pause_marker_path(service),
                expected_dir.join(pause_marker_name(service))
            );
            assert_eq!(
                std::fs::read_to_string(pause_marker_path(service)).unwrap(),
                content
            );
            remove_pause_marker(service).unwrap();
        }
    }

    #[test]
    #[serial]
    fn markers_are_per_service_independent() {
        let _root = temp_root();
        create_pause_marker("weaviate").unwrap();
        assert!(is_service_paused("weaviate"));
        assert!(!is_service_paused("code_embed"));
        assert!(!is_service_paused("ollama"));
    }
}
