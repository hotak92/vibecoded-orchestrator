//! Container-services lifecycle infrastructure for the launcher.
//!
//! Submodules:
//!   - [`runtime`]: detect Podman/Docker + compose form (subcommand vs
//!     standalone), cached per launcher session. *Lives in
//!     `vct-launcher-core::services::runtime` as of v0.2.21 (Step 3d).*
//!   - The v0.2.7 container `picker` and the `services.toml` `adoption`
//!     module are RETIRED (v0.2.97): each service's launcher.db
//!     `service_endpoints` row says what it is, and candidate detection is
//!     the Python detector behind `vco_lib_bridge::service_endpoint_candidates`.
//!   - [`settings_json_watcher`]: launcher-side reactive watcher for
//!     `.claude/settings.json` edits. Stays in the launcher.
//!   - [`watcher`]: 30s polling supervisor that auto-restarts crashed
//!     services. Stays in the launcher for v0.2.21 Step 3 (relocates to
//!     `vct-hub::supervisor` in Step 4).
//!
//! Tauri commands that wire these into the UI live in
//! `commands::lifecycle` (services_status, services_start_all, etc.).

// Re-export the core half so `crate::services::runtime::*` continues to
// resolve from anywhere in the launcher without per-file import rewrites.
pub use vct_launcher_core::services::runtime;

/// v0.2.91 WP-A — dist-binary freshness: the ONE home for the pre-pull
/// rename, its non-clobbering revert, `<target>.new` staging, the shared
/// post-update handoff tail, and the at-rest (boot / update-check)
/// reconcile that heals a launcher frozen on an old binary.
pub mod binary_freshness;
pub mod deferral;
pub mod settings_json_watcher;
pub mod vco_lib_bridge;
pub mod watcher;

use tauri::{AppHandle, Runtime};

/// Stop all VCT services (Weaviate, the local model server, etc.) — best-effort.
///
/// SUPERSEDED (corrected v0.2.92): the claim that "no such dialog exists
/// yet" was FALSE — `quit_dialog.rs::stop_services` exists and is the live
/// implementation on the quit path. This function is a second copy of that
/// concern, not an unwired feature waiting for a caller.
///
/// It is left in place rather than deleted because removing shipped surface
/// needs the user's explicit approval. Consolidating the two onto one home
/// (this repo's "one concern, one home" rule) is a real change to the quit
/// path and is recorded for the user as a decision, not taken silently. Failures are
/// logged to stderr and the function returns `Ok(())` regardless: the
/// user explicitly asked to quit and a flaky container runtime must not
/// strand them in a half-quit state.
///
/// Implementation: delegates to `commands::lifecycle::services_stop_all`,
/// which stops each compose-managed service's container BY NAME
/// (`stop --time`, since v0.2.97) and reads its state back to verify the
/// stop (v0.2.100) — nothing is removed, volumes are untouched. Idempotent:
/// succeeds even when nothing is up.
#[allow(dead_code)]
pub async fn stop_all<R: Runtime>(_app: &AppHandle<R>) -> Result<(), String> {
    if let Err(e) = crate::commands::lifecycle::services_stop_all().await {
        // Surface to stderr but DO NOT propagate — the user clicked
        // "Quit and stop services" and we must not block app.exit().
        tracing::warn!("[vct] services::stop_all: best-effort stop failed: {}", e);
    }
    Ok(())
}
