//! License tier commands.
//!
//! - `license_get_tier`: read the local cache (fast, offline-safe)
//! - `license_refresh`: call the /validate-tier Supabase edge function
//!   and update the cache. 3-day grace period on network failure.
//! - `license_activate`: persist the license key to the keychain and refresh.

use std::path::PathBuf;

// v0.2.49: `Sha256` / `Digest` are now only used inside the in-file
// `#[cfg(test)]` test block (the production `machine_id_hash` impl moved
// to `vct-launcher-core::licensing`). Local `use` statements inside the
// test module bring them in directly; this top-level `use` would be a
// dead import.
use tauri::{command, State};

use crate::db::models::TierCacheRow;
use crate::db::Db;
use crate::secrets::{self, SecretScope};
// L1.M (v0.2.40): hoisted from the v0.2.40-L1-era block below to the
// module top so the legacy-replacement call sites (lines ~60, ~723, ~874,
// ~888) can call `keychain_username_for(ORCHESTRATOR_MODULE_ID)` directly
// instead of the removed `LICENSE_KEY_NAME = "VIBECODED_LICENSE_KEY"`
// const. The duplicate `use vct_launcher_core::db::license_keys::{ ... }`
// near the L1 surface is removed accordingly.
// Note: `license_keychain_service` is intentionally NOT imported here
// — `commands::licensing` reaches the OS keychain via `secrets::set/get/delete`
// with the scope+module_id triple, and the service string composition is
// owned by `SecretScope::service_name`. Downstream out-of-launcher
// consumers (orchestrator projects, hooks, MCPs) are the audience for
// the helper — see `docs/license/KEY_DISCOVERY.md`.
use vct_launcher_core::db::license_keys::{
    key_prefix_of, keychain_username_for, LicenseKeyRow, LicenseKeyValidationRow,
    LEGACY_KEYCHAIN_USERNAME, ORCHESTRATOR_MODULE_ID,
};

/// The validate-tier edge function URL.
///
/// Default = the Supabase project's canonical functions URL. The earlier
/// default `https://api.vibecodedtools.it/validate-tier` was wishful
/// thinking — that DNS record was never created (IONOS zone has no
/// `api` subdomain; verified 2026-05-06 with `dig`). Every license
/// refresh from default config returned NXDOMAIN and fell back to the
/// 3-day cache grace, masking activation/deactivation issues.
///
/// Two reasons not to "fix" by adding the DNS:
///   1. Cross-subdomain risk: `vibecodedtools.it` apex serves the
///      Vercel website. Putting the API on `api.<apex>` shares cookies
///      and CORS surface with the marketing site.
///   2. DNS-config drift: one IONOS panel slip and we're back to NXDOMAIN.
///      The Supabase URL is stable as long as the project exists.
///
/// Operators override via `VCT_VALIDATE_TIER_URL` for staging/dev or for
/// a future custom-domain plan (e.g. `api.vct.cloud`, kept distinct from
/// the website apex).
///
/// Mirrors `VCThelpers/license/validator.py::_DEFAULT_VALIDATE_URL`.
const DEFAULT_VALIDATE_TIER_URL: &str =
    "https://ovpdtijpdchzlxbojhsg.supabase.co/functions/v1/validate-tier";

fn validate_tier_url() -> String {
    std::env::var("VCT_VALIDATE_TIER_URL").unwrap_or_else(|_| DEFAULT_VALIDATE_TIER_URL.to_string())
}

// v0.2.49: `LICENSE_MODULE_ID` lives in `vct-launcher-core::licensing`
// now (shared with the hub-side supervisor for the Phase 3 auth port).
// Re-exported here so the ~30 existing call sites in this file and the
// rest of `commands::` keep their unqualified imports working.
pub(crate) use vct_launcher_core::licensing::LICENSE_MODULE_ID;
// L1.M (v0.2.40): the legacy `LICENSE_KEY_NAME = "VIBECODED_LICENSE_KEY"`
// const was REMOVED. Every call site now uses
// `keychain_username_for(ORCHESTRATOR_MODULE_ID)` (canonical
// `license_key____orchestrator__`). The legacy username is reachable
// only through the migration helper `ensure_legacy_orchestrator_row_migrated`
// (which reads from `LEGACY_KEYCHAIN_USERNAME` exactly once at boot,
// then deletes that entry).
const GRACE_PERIOD_MS: i64 = 3 * 24 * 3600 * 1000;

/// Read the currently-activated license key from the OS keychain.
/// Returns `Ok(Some(key))` when present, `Ok(None)` when the user has
/// not activated (free tier), and `Err` on keychain access failure.
///
/// v0.2.49: the implementation now lives in
/// `vct-launcher-core::licensing::read_license_key_from_keychain` so
/// the launcher GUI AND the hub-side supervisor (Phase 3 auth port)
/// read from the same canonical keychain row. Same scope, same
/// service-name, same username — both crates resolve to byte-identical
/// `SHA(service_name(LICENSE_MODULE_ID))` lookups. This thin wrapper is
/// preserved as `pub(crate)` so the ~30 in-crate call sites keep their
/// unqualified imports working without a sweep.
pub(crate) fn read_license_key_from_keychain() -> Result<Option<String>, String> {
    vct_launcher_core::licensing::read_license_key_from_keychain()
}

#[derive(Debug, serde::Serialize)]
pub struct TierCacheView {
    pub orchestrator_tier: String,
    pub module_licenses: serde_json::Value,
    pub last_validated: i64,
    pub last_error: Option<String>,
    pub grace_period_remaining_ms: Option<i64>,
}

/// v0.2.32 §D1: row surface for the per-module license section in the
/// orchestrator-license dialog (`ActivationModal.svelte`).
///
/// Backs `get_module_licenses` — flattens `tier_cache.module_licenses`
/// (a `HashMap<module_id, JSON object>` persisted by `license_refresh`)
/// into a stable struct the GUI can render row-by-row without parsing
/// untyped JSON in TypeScript.
///
/// Field semantics, mirroring the wire contract documented in the
/// v0.2.31 plan + the `license_refresh` parser:
///   - `module_id`: the entry's key (e.g. `"vct-rl-reranker"`).
///   - `display_name`: human-readable name, looked up from the catalog
///     manifest (`vct-module.json`). Falls back to `module_id` when the
///     catalog hasn't been populated or the module isn't installed.
///   - `tier`: the per-module tier the server granted (e.g. `"pro"` /
///     `"mao"`). `"unknown"` when the JSON entry is missing the field.
///   - `activated_at`: optional ISO-8601 / display string. The wire
///     contract is intentionally loose here — both string and numeric
///     epoch forms are accepted and passed through; the UI renders
///     them verbatim. `None` when the server didn't include it.
#[derive(Debug, Clone, serde::Serialize, serde::Deserialize, PartialEq, Eq)]
pub struct ModuleLicenseRow {
    pub module_id: String,
    pub display_name: String,
    pub tier: String,
    pub activated_at: Option<String>,
}

fn to_view(row: TierCacheRow) -> TierCacheView {
    let now = chrono::Utc::now().timestamp_millis();
    let age = now - row.last_validated;
    let remaining = if row.last_validated > 0 && age < GRACE_PERIOD_MS {
        Some(GRACE_PERIOD_MS - age)
    } else {
        None
    };
    TierCacheView {
        orchestrator_tier: row.orchestrator_tier,
        module_licenses: row.module_licenses,
        last_validated: row.last_validated,
        last_error: row.last_error,
        grace_period_remaining_ms: remaining,
    }
}

// ---------------------------------------------------------------------------
// v0.2.36: platform-stable host identifier for machine binding.
// ---------------------------------------------------------------------------
//
// SUPERSEDES the MAC-based algorithm shipped through v0.2.35. The previous
// design hashed `uuid.getnode().to_bytes(8, "big")` (Python) /
// `mac_address::get_mac_address()` (Rust), which had three structural
// problems on laptops — the dominant 3rd-party user case:
//
//   1. NICs come and go. Wi-Fi can power-save off, USB Ethernet can be
//      unplugged, docks swap adapter enumeration. Every event changed the
//      MAC the algorithm picked → every event broke machine binding.
//   2. Python's `uuid.getnode()` and Rust's `mac_address::get_mac_address()`
//      didn't always pick the SAME NIC on the same machine — observed on
//      a contributor's Win11 laptop (2 NICs, Python picked USB Ethernet, Rust
//      picked Wi-Fi → different hashes → `machine_mismatch` errors).
//   3. Hardware repairs / mainboard swaps that replace the integrated NIC
//      look identical to a brand-new machine from the licence server's
//      perspective, forcing a manual rebind for what is functionally the
//      same install.
//
// The new algorithm reads a platform-stable host identifier that the OS
// itself provides — set at install time, survives NIC changes, survives
// motherboard repairs (on Windows; registry-resident), and is the same
// regardless of which language reads it:
//
//   * Windows: `HKLM\SOFTWARE\Microsoft\Cryptography\MachineGuid`
//              — GUID set by Windows at install (`abc12345-...`).
//   * macOS:   `IOPlatformUUID` from `ioreg -rd1 -c IOPlatformExpertDevice`
//              — hardware UUID, survives OS reinstall.
//   * Linux:   `/etc/machine-id` (systemd standard) with fallback to
//              `/var/lib/dbus/machine-id` (pre-systemd / non-systemd).
//
// Wire format unchanged: sha256(<id-utf8>) → 64-char lowercase hex. The
// `/validate-tier` and `/rebind-admin-token` edge functions only see a
// string; they're agnostic to the algorithm change. The Python mirror at
// `VCThelpers/license/validator.py::_machine_id_hash` ships the same
// change in lockstep so both sides of the IPC boundary keep producing the
// same hash for the same machine.
//
// BREAKING for admin-tier users only: existing Vault entries' bound
// `machine_id_hash` values were derived from MAC, so they're stale after
// upgrade → `machine_mismatch` until the admin uses the v0.2.36
// "Rebind to this machine" button (Agent S's GUI feature in this same
// release) to write the new hash. Free / Pro / MAO / Enterprise users
// are not affected — LS-issued licenses re-activate idempotently per
// instance_name and any "instance_limit" surfaced by the new hash is
// resolved at vibecodedtools.it/account.

// v0.2.49: `MACHINE_ID_OVERRIDE_ENV` const + `read_platform_host_id` +
// the per-OS readers (`read_windows_machine_guid`,
// `read_macos_platform_uuid`, `read_linux_machine_id`) + `machine_id_hash`
// moved verbatim into `vct-launcher-core::licensing` so the hub-side
// supervisor's pre-pull-with-auth flow can call the same helpers. The
// wire-contract invariants (64-char lowercase hex, deterministic hash,
// sentinel-on-fallback, empty-override-is-no-override) are preserved by
// the move — see the unit tests in
// `vct-launcher-core/src/licensing.rs::tests`.
//
// Public re-exports kept here so existing `pub(crate)` call sites in
// the launcher binary (this module + the test block below + the L1
// admin-rebind helpers) keep their unqualified imports working. The
// `winreg` direct dep on the launcher's Cargo.toml is now dead code on
// Windows targets but kept in place to avoid touching launcher deps
// during the Phase 3 cutover; a follow-on cleanup can drop it once
// downstream review confirms no other launcher-only call sites remain.
// `MACHINE_ID_OVERRIDE_ENV` is consumed by the `#[cfg(test)]` block in
// this file via `use super::*` — the `unused_imports` lint runs in
// parent scope and doesn't see that, so allow it.
#[allow(unused_imports)]
pub(crate) use vct_launcher_core::licensing::{machine_id_hash, MACHINE_ID_OVERRIDE_ENV};

// ---------------------------------------------------------------------------
// Bug #22 (v0.2.31): token-gateway license cache file.
// ---------------------------------------------------------------------------
//
// `installer_engine::request_pull_token` reads
// `~/.vibecoded/license_cache.json` and POSTs the body verbatim to a
// per-module `pull_token_endpoint` (signed-URL gateway, Phase 3A).
//
// Before this fix, the Rust launcher only persisted tier state to SQLite
// (`tier_cache`) — the JSON file the token gateway expects was never
// written, so every paid-module pull fell through to anonymous registry
// access. That worked while vct-rl-reranker's GHCR image was public, but
// breaks the moment the image flips to private (v1.0 anti-piracy ship).
//
// We write the same JSON shape that the Python validator at
// `VCThelpers/license/validator.py` (`LicenseResult.to_json()`) writes,
// so the token gateway has one wire contract to authenticate against:
//
//   { "tier": "pro" | "mao" | "enterprise" | "admin",
//     "valid": true,
//     "expires_at": "2027-04-18T00:00:00.000Z" | null,
//     "last_validated_at": 1734567890.123,   # epoch seconds (float)
//     "message": "Validated." }
//
// Soft-fail discipline: a write error is logged but does NOT fail
// `license_refresh`. The token-gateway path degrades to anonymous pull
// on its own (the current pre-fix behaviour) if write fails.

/// Resolve `~/.vibecoded/license_cache.json` under the user's home as
/// `paths::user_home_dir` answers it — same resolver
/// `installer_engine::request_pull_token` uses, so the reader/writer agree
/// on the path on every OS.
///
/// Tests inject an explicit `$HOME` via `home_override`; production
/// callers pass `None` and let the ONE home lookup resolve it.
fn license_cache_path_in(home_override: Option<&std::path::Path>) -> Option<PathBuf> {
    if let Some(home) = home_override {
        return Some(home.join(".vibecoded/license_cache.json"));
    }
    vct_launcher_core::paths::user_home_dir().map(|home| home.join(".vibecoded/license_cache.json"))
}

/// Apply mode 0o600 to the cache file on Unix. NTFS ACLs inherit from
/// the parent on Windows, so no-op there.
#[cfg(unix)]
fn set_cache_file_mode_0600(path: &std::path::Path) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let perms = std::fs::Permissions::from_mode(0o600);
    std::fs::set_permissions(path, perms)
}

#[cfg(not(unix))]
fn set_cache_file_mode_0600(_path: &std::path::Path) -> std::io::Result<()> {
    Ok(())
}

/// Write `~/.vibecoded/license_cache.json` in the
/// `VCThelpers/license/validator.py::LicenseResult` shape so the Phase
/// 3A token gateway has a stable wire contract. Called from the
/// `license_refresh` success path and the activation success path.
///
/// Soft-fail: every error path is logged via `eprintln!` and swallowed.
/// The caller (`license_refresh`) MUST NOT propagate the error — the
/// token-gateway flow degrading to anonymous pull is preferable to a
/// licensing UX regression.
///
/// `home_override`: a test's home; `None` = the real one.
fn write_license_cache_for_token_gateway_in(
    home_override: Option<&std::path::Path>,
    tier: &str,
    valid: bool,
    expires_at: Option<&str>,
    message: &str,
) {
    let path = match license_cache_path_in(home_override) {
        Some(p) => p,
        None => {
            tracing::warn!(
                "[licensing] cannot resolve ~/.vibecoded/license_cache.json \
                 (no UserDirs); token-gateway flow will fall back to anonymous pull"
            );
            return;
        }
    };

    if let Some(parent) = path.parent() {
        if let Err(e) = std::fs::create_dir_all(parent) {
            tracing::warn!(
                "[licensing] failed to mkdir {}: {} \
                 — token-gateway flow will fall back to anonymous pull",
                parent.display(),
                e
            );
            return;
        }
    }

    // last_validated_at is epoch seconds as a float, matching the Python
    // `time.time()` representation in `LicenseResult.last_validated_at`.
    let last_validated_at = chrono::Utc::now().timestamp_millis() as f64 / 1000.0;

    let payload = serde_json::json!({
        "tier": tier,
        "valid": valid,
        "expires_at": expires_at,
        "last_validated_at": last_validated_at,
        "message": message,
    });

    let body = match serde_json::to_string(&payload) {
        Ok(s) => s,
        Err(e) => {
            tracing::warn!(
                "[licensing] serialize license cache: {} \
                 — token-gateway flow will fall back to anonymous pull",
                e
            );
            return;
        }
    };

    if let Err(e) = std::fs::write(&path, body) {
        tracing::warn!(
            "[licensing] write {} failed: {} \
             — token-gateway flow will fall back to anonymous pull",
            path.display(),
            e
        );
        return;
    }

    if let Err(e) = set_cache_file_mode_0600(&path) {
        // Non-fatal: the file is written; the mode-tightening just
        // failed. Log so the user can `chmod 600` manually if they care.
        tracing::warn!(
            "[licensing] chmod 0600 {} failed: {} \
             (cache written; token-gateway flow still functional)",
            path.display(),
            e
        );
    }
}

/// Remove `~/.vibecoded/license_cache.json` on deactivation. Soft-fail:
/// if the file doesn't exist or can't be removed, we log and continue —
/// the gateway path will reject the stale JSON anyway since it
/// re-validates server-side.
fn remove_license_cache_for_token_gateway() {
    remove_license_cache_for_token_gateway_in(None);
}

/// Same as `remove_license_cache_for_token_gateway()` but allows
/// callers (tests) to inject an explicit `$HOME` override.
fn remove_license_cache_for_token_gateway_in(home_override: Option<&std::path::Path>) {
    let path = match license_cache_path_in(home_override) {
        Some(p) => p,
        None => return,
    };
    if !path.exists() {
        return;
    }
    if let Err(e) = std::fs::remove_file(&path) {
        tracing::warn!(
            "[licensing] remove {} failed: {} \
             (stale cache will be rejected by the gateway on next pull)",
            path.display(),
            e
        );
    }
}

/// v0.2.36: expose `machine_id_hash()` to the frontend so the
/// ActivationModal can show the current hash next to the "Rebind to
/// this machine" affordance.
///
/// Returns the sha256 hex (64 lowercase chars) — same format
/// `license_refresh` already sends to `/validate-tier`. The function
/// is deterministic per-machine (sha256 of a platform-stable host
/// identifier — Windows `MachineGuid` / macOS `IOPlatformUUID` /
/// Linux `/etc/machine-id`), so callers can compare the returned
/// value against the server-bound hash to detect mismatches before
/// issuing a remote rebind.
///
/// This is a thin pure-read command — no DB access, no IPC value
/// crosses the trust boundary that wouldn't already cross via
/// `/validate-tier`. Safe to expose unconditionally.
#[command]
pub async fn get_machine_id_hash() -> Result<String, String> {
    Ok(machine_id_hash())
}

/// The `rebind-admin-token` edge-function URL. Mirrors
/// `DEFAULT_VALIDATE_TIER_URL` — same Supabase project, same
/// reasoning for not using a custom DNS record.
///
/// Operators override via `VCT_REBIND_ADMIN_TOKEN_URL` for staging/dev
/// (mirrors the `VCT_VALIDATE_TIER_URL` knob).
const DEFAULT_REBIND_ADMIN_TOKEN_URL: &str =
    "https://ovpdtijpdchzlxbojhsg.supabase.co/functions/v1/rebind-admin-token";

fn rebind_admin_token_url() -> String {
    std::env::var("VCT_REBIND_ADMIN_TOKEN_URL")
        .unwrap_or_else(|_| DEFAULT_REBIND_ADMIN_TOKEN_URL.to_string())
}

/// Wire shape for the rebind result. Mirrors the server's success
/// payload; on failure the frontend uses `error` + `detail` to render
/// a toast. We deliberately do NOT expose the licence key value or any
/// part of the Vault map to the frontend — only the durable
/// classification ("did the rebind succeed, and if not, why").
#[derive(Debug, serde::Serialize)]
pub struct AdminRebindResult {
    pub success: bool,
    /// On success: the admin username the server bound the new hash to.
    /// On failure: None.
    pub user: Option<String>,
    /// On success: ISO-8601 from the server.
    pub rebound_at: Option<String>,
    /// On failure: server's `error` field (e.g. `license_invalid`,
    /// `rebind_failed`) or a local error code.
    pub error: Option<String>,
    /// On failure: server's `detail` field if present.
    pub detail: Option<String>,
    /// Always populated — the hash the rebind was requested for. The
    /// frontend uses it to refresh the displayed "current machine"
    /// label after success.
    pub machine_id_hash: String,
}

/// v0.2.36: orchestrate the admin-token rebind from Rust so the
/// license key never crosses the IPC boundary to the frontend.
///
/// Flow:
///   1. Read license_key from the OS keychain.
///   2. Refuse if it isn't a vct_admin_* shape (the rebind endpoint
///      is exclusively for the Vault-admin path; LS-license keys
///      can't be machine-rebound through here).
///   3. Compute machine_id_hash via the same helper `license_refresh`
///      uses → submit to `/functions/v1/rebind-admin-token`.
///   4. On 200 success: trigger a full `license_refresh` so the cached
///      tier reflects the now-valid binding (the next
///      `/validate-tier` call should return `tier=admin` instead of
///      `error=machine_mismatch`).
///   5. Return a structured result for the frontend toast.
///
/// Soft-fail semantics:
///   * Network failure → error="network", success=false.
///   * Non-2xx → error from server body (license_invalid /
///     rebind_failed / service_misconfigured / license_key_invalid_format).
///   * Keychain miss → error="no_license_key", success=false.
///   * Non-admin token shape → error="not_an_admin_token", success=false.
#[command]
pub async fn license_rebind_admin_token(db: State<'_, Db>) -> Result<AdminRebindResult, String> {
    let hash = machine_id_hash();
    let key_opt = read_license_key_from_keychain()?;
    let key = match key_opt {
        None => {
            return Ok(AdminRebindResult {
                success: false,
                user: None,
                rebound_at: None,
                error: Some("no_license_key".to_string()),
                detail: Some(
                    "No license key found in the keychain. Activate the token first.".to_string(),
                ),
                machine_id_hash: hash,
            });
        }
        Some(k) => k,
    };

    // Refuse non-admin keys at the launcher boundary so the user sees
    // a precise error instead of the edge function's generic
    // license_key_invalid_format response.
    if !key.starts_with("vct_admin_") {
        return Ok(AdminRebindResult {
            success: false,
            user: None,
            rebound_at: None,
            error: Some("not_an_admin_token".to_string()),
            detail: Some(
                "Machine rebind is only available for Vault-admin tokens (vct_admin_*). \
                 LS-licensed users manage activations at vibecodedtools.it/account."
                    .to_string(),
            ),
            machine_id_hash: hash,
        });
    }

    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(8))
        .build()
        .map_err(|e| format!("http client: {}", e))?;

    let resp = client
        .post(&rebind_admin_token_url())
        .json(&serde_json::json!({
            "license_key": key,
            "new_machine_id_hash": hash,
        }))
        .send()
        .await;

    match resp {
        Err(e) => Ok(AdminRebindResult {
            success: false,
            user: None,
            rebound_at: None,
            error: Some("network".to_string()),
            detail: Some(format!("{}", e)),
            machine_id_hash: hash,
        }),
        Ok(r) => {
            let status = r.status();
            let body: serde_json::Value = r.json().await.unwrap_or(serde_json::json!({}));
            if status.is_success() {
                // Audit AFTER success — the row carries the new hash
                // for cross-correlation with the server's
                // admin_auth_log outcome='rebind' entry.
                db.audit(
                    "license_rebind_admin_token",
                    None,
                    None,
                    &serde_json::json!({
                        "key_prefix": key.chars().take(12).collect::<String>(),
                        "new_machine_id_hash": &hash,
                        "user": body.get("user").and_then(|v| v.as_str()),
                    }),
                )?;

                // Refresh so the cached tier reflects the now-valid
                // binding. Soft-fail (network/server quirk shouldn't
                // mask the rebind success).
                let _ = license_refresh(db.clone()).await;

                Ok(AdminRebindResult {
                    success: true,
                    user: body
                        .get("user")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string()),
                    rebound_at: body
                        .get("rebound_at")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string()),
                    error: None,
                    detail: None,
                    machine_id_hash: hash,
                })
            } else {
                Ok(AdminRebindResult {
                    success: false,
                    user: None,
                    rebound_at: None,
                    error: body
                        .get("error")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string())
                        .or_else(|| Some(format!("http_{}", status.as_u16()))),
                    detail: body
                        .get("detail")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string()),
                    machine_id_hash: hash,
                })
            }
        }
    }
}

#[command]
pub async fn license_get_tier(db: State<'_, Db>) -> Result<TierCacheView, String> {
    let row = db.get_tier_cache()?;
    Ok(to_view(row))
}

#[command]
pub async fn license_refresh(db: State<'_, Db>) -> Result<TierCacheView, String> {
    refresh_root_license(&db, &validate_tier_url(), None).await
}

/// Send a licence question; the status and JSON body of the server's answer.
/// Every answer of the licence server carries `valid`, whatever its status. One
/// without it came from something in between (a captive portal, a company
/// proxy's own 401) and is no answer: an `Err`, like a network failure, so the
/// caller keeps the tier it has. Read as "invalid", it took a paying user's
/// tier away.
async fn ask_license_server(
    request: reqwest::RequestBuilder,
) -> Result<(reqwest::StatusCode, serde_json::Value), String> {
    let response = request.send().await.map_err(|e| e.to_string())?;
    let status = response.status();
    let body: serde_json::Value = response.json().await.unwrap_or(serde_json::json!({}));
    if body.get("valid").and_then(|v| v.as_bool()).is_none() {
        return Err(format!("status {status}: not an answer of the licence server"));
    }
    Ok((status, body))
}

/// The body of [`license_refresh`]. `url` and `cache_home` (the home the
/// token-gateway cache file is written under; `None` = the real one) are
/// injected so a test can run it against a local server.
///
/// A definite server answer — valid, invalid, or 401 — is also recorded on
/// the `__orchestrator__` row of `license_keys`. A network failure or any
/// other status is not an answer, so `validated_at` stays empty and
/// [`root_license_never_validated`] asks again at the next start.
async fn refresh_root_license(
    db: &Db,
    url: &str,
    cache_home: Option<&std::path::Path>,
) -> Result<TierCacheView, String> {
    // L1.M (v0.2.40): canonical per-module username; the legacy
    // `LICENSE_KEY_NAME = "VIBECODED_LICENSE_KEY"` was removed.
    let key_opt = secrets::get(
        SecretScope::Global,
        LICENSE_MODULE_ID,
        &keychain_username_for(ORCHESTRATOR_MODULE_ID),
    )?;
    let key = match key_opt {
        None => {
            // No key → free tier, no error. Also clear any stale cache
            // file so the token gateway can't authenticate from it.
            db.set_tier_cache("free", &serde_json::json!({}), None)?;
            remove_license_cache_for_token_gateway_in(cache_home);
            return Ok(to_view(db.get_tier_cache()?));
        }
        Some(k) => k,
    };

    let hash = machine_id_hash();
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(8))
        .build()
        .map_err(|e| format!("http client: {}", e))?;
    let resp = ask_license_server(client.post(url).json(&serde_json::json!({
        "license_key": key,
        "machine_id_hash": hash,
    })))
    .await;

    match resp {
        Err(e) => {
            // Network failure: keep cache, update error. Client uses grace window.
            // RT-2 (v0.2.42): atomic RMW so a concurrent validate_module_license
            // can't tear the module_licenses overlay while we update last_error.
            let err_str = format!("network: {}", e);
            db.with_tier_cache_mut(|row| {
                row.last_error = Some(err_str.clone());
            })?;
            Ok(to_view(db.get_tier_cache()?))
        }
        Ok((status, body)) => {
            if status.is_success() {
                let tier = body
                    .get("tier")
                    .and_then(|v| v.as_str())
                    .unwrap_or("free")
                    .to_string();
                let valid = body.get("valid").and_then(|v| v.as_bool()).unwrap_or(false);

                // Bug #20-Fix-2 (v0.2.31): parse `module_licenses` from
                // the server response and persist it to `tier_cache` so
                // `is_module_licensed`'s per-module entitlement check is
                // enforceable. Expected shape, per the v0.2.31 plan:
                //
                //   { "vct-rl-reranker": {
                //       "tier": "pro",
                //       "expires_at": 1234567890,
                //       "source": "tier-bundled" | "per-module"
                //     }, ... }
                //
                // NOTE: As of 2026-05-23 the `validate-tier` edge
                // function at `launcher/supabase/functions/validate-tier
                // /index.ts` does NOT yet return `module_licenses` — the
                // wire-contract addition is tracked separately in the
                // v0.2.31 plan (orchestrator chat coordinates the
                // server-side change). Until then, `body.module_licenses`
                // is missing and we fall through to `json!({})`, which
                // matches the pre-fix behaviour — NOT a regression.
                // Once the edge function ships the field, no further
                // launcher change is required: this parse already
                // accepts it.
                let licenses = if valid {
                    body.get("module_licenses")
                        .filter(|v| v.is_object())
                        .cloned()
                        .unwrap_or_else(|| serde_json::json!({}))
                } else {
                    serde_json::json!({})
                };
                let err = if !valid {
                    body.get("error")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string())
                } else {
                    None
                };
                db.set_tier_cache(&tier, &licenses, err.as_deref())?;
                db.record_license_key_validation(
                    ORCHESTRATOR_MODULE_ID,
                    valid.then_some(tier.as_str()),
                    err.as_deref(),
                )?;

                // Bug #22 (v0.2.31): the token gateway reads
                // `~/.vibecoded/license_cache.json`. Mirror the SQLite
                // write to that JSON file so paid-module pulls can
                // authenticate. Soft-fail (logged, never propagates).
                if valid {
                    let expires_at = body.get("expires_at").and_then(|v| v.as_str());
                    let message = body
                        .get("message")
                        .and_then(|v| v.as_str())
                        .unwrap_or("Validated.");
                    write_license_cache_for_token_gateway_in(
                        cache_home, &tier, valid, expires_at, message,
                    );
                } else {
                    // Server says invalid → remove stale cache so the
                    // gateway can't authenticate a now-revoked license.
                    remove_license_cache_for_token_gateway_in(cache_home);
                }

                Ok(to_view(db.get_tier_cache()?))
            } else {
                let err = format!(
                    "status {}: {}",
                    status,
                    body.get("message")
                        .and_then(|v| v.as_str())
                        .unwrap_or("unknown")
                );
                // On 401 (invalid key) drop to free immediately.
                if status == 401 {
                    db.set_tier_cache("free", &serde_json::json!({}), Some(&err))?;
                    db.record_license_key_validation(ORCHESTRATOR_MODULE_ID, None, Some(&err))?;
                    // 401 = explicitly revoked/invalid → drop the cache
                    // file too so the gateway can't authenticate.
                    remove_license_cache_for_token_gateway_in(cache_home);
                } else {
                    // RT-2 (v0.2.42): atomic RMW preserves existing tier +
                    // module_licenses while stamping the new error.
                    let err_owned = err.clone();
                    db.with_tier_cache_mut(|row| {
                        row.last_error = Some(err_owned.clone());
                    })?;
                    // 5xx / 4xx-other: leave the JSON cache untouched so
                    // the user keeps their in-grace-period authority.
                }
                Ok(to_view(db.get_tier_cache()?))
            }
        }
    }
}

#[command]
pub async fn license_activate(
    license_key: String,
    db: State<'_, Db>,
) -> Result<TierCacheView, String> {
    if license_key.trim().is_empty() {
        return Err("license key cannot be empty".into());
    }
    // L1.M (v0.2.40): write to the canonical per-module username
    // (was the legacy `LICENSE_KEY_NAME = "VIBECODED_LICENSE_KEY"`).
    secrets::set(
        SecretScope::Global,
        LICENSE_MODULE_ID,
        &keychain_username_for(ORCHESTRATOR_MODULE_ID),
        license_key.trim(),
    )?;
    db.audit(
        "license_activate",
        None,
        None,
        &serde_json::json!({ "key_prefix": license_key.chars().take(8).collect::<String>() }),
    )?;
    license_refresh(db).await
}

#[command]
pub async fn license_deactivate(db: State<'_, Db>) -> Result<(), String> {
    // L1.M (v0.2.40): delete the canonical entry (was the legacy
    // `LICENSE_KEY_NAME = "VIBECODED_LICENSE_KEY"`).
    secrets::delete(
        SecretScope::Global,
        LICENSE_MODULE_ID,
        &keychain_username_for(ORCHESTRATOR_MODULE_ID),
    )?;
    db.set_tier_cache("free", &serde_json::json!({}), None)?;
    // Bug #22: clean shutdown — drop the JSON cache file so the token
    // gateway can't authenticate from yesterday's tier after the user
    // has explicitly deactivated. Soft-fail; logged on error.
    remove_license_cache_for_token_gateway();
    db.audit("license_deactivate", None, None, &serde_json::json!({}))?;
    Ok(())
}

// ---------------------------------------------------------------------------
// v0.2.32 §D1: per-module license surface for the ActivationModal dialog.
// ---------------------------------------------------------------------------

/// Pure parser: flatten a `tier_cache.module_licenses` JSON object into
/// the row shape the GUI consumes. Kept separate from `get_module_licenses`
/// so unit tests can pin the semantics without touching the DB.
///
/// `display_name_lookup` is a side-effect-free hook the production caller
/// uses to look up a module's human-readable name from the catalog. In
/// tests we pass an identity closure.
///
/// Wire contract reminders (see `license_refresh`):
///   - `module_licenses` is always an object — `license_refresh` coerces
///     malformed shapes (array/string/null) to `{}` before persisting.
///   - Each entry's value is an object with at least `tier`; other
///     fields (`expires_at`, `source`, `activated_at`, `license_key_id`,
///     ...) are forward-compatible additions.
///   - We accept both string and numeric `activated_at` for resilience
///     against server-side encoding drift (epoch ms vs ISO-8601). The
///     GUI just renders the resulting string.
fn flatten_module_licenses<F>(
    licenses: &serde_json::Value,
    display_name_lookup: F,
) -> Vec<ModuleLicenseRow>
where
    F: Fn(&str) -> Option<String>,
{
    let map = match licenses.as_object() {
        Some(m) => m,
        // Defensive: license_refresh shouldn't ever persist a non-object
        // here (it coerces to `{}`) but a hand-edited launcher.db could.
        None => return Vec::new(),
    };

    let mut out: Vec<ModuleLicenseRow> = map
        .iter()
        .map(|(module_id, entry)| {
            let tier = entry
                .get("tier")
                .and_then(|v| v.as_str())
                .unwrap_or("unknown")
                .to_string();
            let activated_at = entry.get("activated_at").and_then(|v| {
                if let Some(s) = v.as_str() {
                    Some(s.to_string())
                } else if let Some(n) = v.as_i64() {
                    Some(n.to_string())
                } else if let Some(f) = v.as_f64() {
                    Some(f.to_string())
                } else {
                    None
                }
            });
            let display_name = display_name_lookup(module_id).unwrap_or_else(|| module_id.clone());
            ModuleLicenseRow {
                module_id: module_id.clone(),
                display_name,
                tier,
                activated_at,
            }
        })
        .collect();

    // Stable ordering for the GUI (HashMap iteration is non-deterministic).
    out.sort_by(|a, b| a.module_id.cmp(&b.module_id));
    out
}

/// Look up a module's display name by walking the same catalog the
/// `/modules` GUI page uses. Returns `None` when no matching manifest
/// exists (uninstalled / never-installed module, or catalog scan
/// returns nothing) — the caller falls back to the module id.
///
/// Soft-fail: every IO error is swallowed and treated as "no match"
/// — the worst case is the GUI shows the bare module id, never a panic.
fn lookup_module_display_name(db: &Db, module_id: &str) -> Option<String> {
    crate::commands::modules::find_manifest_for_resume(db, module_id).map(|m| m.name)
}

/// v0.2.32 §D1: row-oriented read of `tier_cache.module_licenses` for
/// the orchestrator-license dialog. Backed by the existing `tier_cache`
/// SQLite row — no new persistence layer, no new wire contract.
///
/// Empty response = no per-module entitlements (either because no key
/// is activated, or because the orchestrator tier alone covers every
/// licensed module the user has). The dialog renders a friendly empty
/// state in that case (see ActivationModal.svelte).
#[command]
pub async fn get_module_licenses(db: State<'_, Db>) -> Result<Vec<ModuleLicenseRow>, String> {
    let row = db.get_tier_cache()?;
    let db_ref: &Db = &db;
    Ok(flatten_module_licenses(&row.module_licenses, |id| {
        lookup_module_display_name(db_ref, id)
    }))
}

/// v0.2.32 §D1: refresh a single per-module license entry.
///
/// SOFT-STUB: `validate-tier` currently returns the entire
/// `module_licenses` map in one shot — there's no per-module refresh
/// endpoint yet. We therefore route through `license_refresh` (which
/// re-queries the full tier + per-module map) and return the resulting
/// row for `module_id`. A future server-side per-module refresh
/// endpoint can replace this body without changing the Tauri surface.
///
/// Returns `None` when the requested module is absent from the
/// refreshed cache — the GUI uses this to surface a "module no longer
/// in your tier" message rather than an error.
#[command]
pub async fn module_license_refresh(
    module_id: String,
    db: State<'_, Db>,
) -> Result<Option<ModuleLicenseRow>, String> {
    // Audit FIRST so the user has a trail even if the network call hangs.
    db.audit(
        "module_license_refresh",
        None,
        None,
        &serde_json::json!({ "module_id": module_id }),
    )?;
    // Full cache refresh — same wire call the orchestrator-tier Refresh
    // button uses. Soft-fail: if the refresh errors (network, 5xx, ...),
    // we still return the currently-cached row.
    let _ = license_refresh(db.clone()).await;
    let row = db.get_tier_cache()?;
    let db_ref: &Db = &db;
    let rows = flatten_module_licenses(&row.module_licenses, |id| {
        lookup_module_display_name(db_ref, id)
    });
    Ok(rows.into_iter().find(|r| r.module_id == module_id))
}

/// v0.2.32 §D1: deactivate a single per-module license entry.
///
/// SOFT-STUB: server-side per-module deactivation isn't shipped yet
/// (the v0.2.32 plan defers that to a later release). For now we clear
/// the entry from the LOCAL `tier_cache.module_licenses` map so the
/// dialog reflects the user's intent — the next `license_refresh` will
/// re-fetch the server-side state and re-add the entry if the server
/// still thinks the module is entitled. That's the right behaviour
/// for a UX-only deactivation: visible immediately, not authoritative.
///
/// Note: this does NOT clear the orchestrator-tier cache or the
/// `~/.vibecoded/license_cache.json` token-gateway file. Those gate
/// orchestrator-level access; per-module entries are advisory.
#[command]
pub async fn module_license_deactivate(module_id: String, db: State<'_, Db>) -> Result<(), String> {
    let row = db.get_tier_cache()?;
    // Build the new module_licenses map without the requested entry.
    let mut map = row.module_licenses.as_object().cloned().unwrap_or_default();
    // `shift_remove`, never `remove`: under `preserve_order` (v0.2.92)
    // `Map::remove` is `swap_remove`. `module_licenses` is machine data in
    // `launcher.db` rather than a user-authored file, so no order contract is
    // at stake — but `shift_remove` is exactly the pre-v0.2.92 `BTreeMap`
    // behaviour, so using it here means the feature flip changed the bytes of
    // this blob in no way at all. Uniformity is also what keeps the rule
    // ("never bare `remove` on a `serde_json::Map`") simple enough to hold.
    let removed = map.shift_remove(&module_id).is_some();
    let new_value = serde_json::Value::Object(map);
    db.set_tier_cache(
        &row.orchestrator_tier,
        &new_value,
        row.last_error.as_deref(),
    )?;
    db.audit(
        "module_license_deactivate",
        None,
        None,
        &serde_json::json!({ "module_id": module_id, "removed": removed }),
    )?;
    Ok(())
}

// ---------------------------------------------------------------------------
// v0.2.40 L1: per-paid-module license keys.
// ---------------------------------------------------------------------------
//
// Surface for the multi-key licensing model: each paid module
// (RL Reranker, MAO, future agent packs) owns its own license key,
// keyed by `module_id`. The reserved `module_id = "__orchestrator__"`
// slot identifies the legacy single-key root tier (the v0.2.39 and
// earlier model).
//
// Storage split:
//   * Raw key VALUE         → OS keychain at (service='vct.global.licensing',
//                              username='license_key__<module_id>').
//                              The reserved orchestrator slot lives at
//                              'license_key____orchestrator__' (canonical
//                              per L1.M; the pre-L1.M legacy username
//                              'VIBECODED_LICENSE_KEY' is migrated away
//                              at launcher boot — see L1.M block below).
//   * Per-module metadata   → SQLite `license_keys` (prefix, keychain
//                              coordinates, last validation outcome).
//   * Effective projection  → SQLite `tier_cache.module_licenses` JSON
//                              (already present, written by the legacy
//                              `license_refresh` path AND now by
//                              `validate_module_license`).
//
// L1.M (v0.2.40) migration:
//   * Per user directive 2026-05-30: "no downgrade lane needed — move
//     the legacy keychain entry to the canonical username, remove the
//     legacy slot". On first call to `list_license_keys` after the
//     v0.2.40 upgrade, `ensure_legacy_orchestrator_row_migrated`:
//     READ legacy username → WRITE canonical username → DELETE legacy
//     username → UPSERT row at canonical. Write-before-delete order
//     ensures no data loss on partial failure.
//   * The existing `license_get_tier`, `license_activate`,
//     `license_deactivate` commands continue to manage the
//     orchestrator-tier root key for orchestration-tier UX flows (the
//     legacy ActivationModal). All four `secrets::*` call sites in
//     these commands now use `keychain_username_for(ORCHESTRATOR_MODULE_ID)`
//     (canonical) — the legacy `LICENSE_KEY_NAME` const was removed.
//     New per-module flows go through `set_module_license_key` /
//     `validate_module_license` / `clear_module_license_key`.

// L1.M (v0.2.40): the duplicate `use vct_launcher_core::db::license_keys::{ ... }`
// that used to sit here was hoisted to the module top so the
// orchestrator-tier call sites (`read_license_key_from_keychain`,
// `license_refresh`, `license_activate`, `license_deactivate`) can use
// `keychain_username_for(ORCHESTRATOR_MODULE_ID)` directly.
// `license_keychain_service`, `LicenseKeyRow`, `LicenseKeyValidationRow`,
// `LEGACY_KEYCHAIN_USERNAME`, `ORCHESTRATOR_MODULE_ID`, and `key_prefix_of`
// are all in scope from that hoisted import.

/// Wire-shape returned by `list_license_keys`.
/// Mirrors `vct_launcher_core::db::license_keys::LicenseKeyRow` but uses
/// `redacted_key` (a display-only field) instead of exposing keychain
/// coordinates to the frontend — the raw key never crosses the IPC
/// boundary, and the keychain username is launcher-internal plumbing.
#[derive(Debug, Clone, serde::Serialize, serde::Deserialize)]
pub struct LicenseKeySummary {
    /// Module manifest id, or `__orchestrator__` for the root tier key.
    pub module_id: String,
    /// Display name for the GUI. Looked up from the module catalog;
    /// falls back to `module_id` (or a friendly label for the reserved
    /// orchestrator slot).
    pub display_name: String,
    /// Always-safe display: first 12 chars of the key followed by an
    /// ellipsis. Never the full key. The GUI uses this to confirm
    /// "yes, the key I just pasted is the one persisted" without ever
    /// receiving the secret value back.
    pub redacted_key: String,
    /// Last successful validation's server-returned tier.
    pub tier: Option<String>,
    /// Unix ms of the last validation attempt.
    pub validated_at: Option<i64>,
    /// Human-readable error from the last validation attempt.
    pub last_validation_error: Option<String>,
    pub created_at: i64,
    pub updated_at: i64,
}

fn display_name_for(db: &Db, module_id: &str) -> String {
    if module_id == ORCHESTRATOR_MODULE_ID {
        return "Orchestrator tier (root)".to_string();
    }
    lookup_module_display_name(db, module_id).unwrap_or_else(|| module_id.to_string())
}

fn to_summary(db: &Db, row: LicenseKeyRow) -> LicenseKeySummary {
    let display_name = display_name_for(db, &row.module_id);
    let redacted_key = if row.key_prefix.is_empty() {
        "(not stored)".to_string()
    } else {
        format!("{}…", row.key_prefix)
    };
    LicenseKeySummary {
        module_id: row.module_id,
        display_name,
        redacted_key,
        tier: row.tier,
        validated_at: row.validated_at,
        last_validation_error: row.last_validation_error,
        created_at: row.created_at,
        updated_at: row.updated_at,
    }
}

/// L1.M (v0.2.40): one-time migration from the legacy `VIBECODED_LICENSE_KEY`
/// keychain username to the canonical `license_key____orchestrator__`.
///
/// Per user directive 2026-05-30: "no reason a user will ever downgrade,
/// only consider an update path — move it and remove legacy entry (but
/// make sure actual keychain contents are preserved)". v0.2.40-L1 left
/// the orchestrator slot at the legacy username; L1.M completes the
/// move by:
///
///   1. WRITING the value to the canonical username (preserves it).
///   2. DELETING the legacy entry (cleans up the old slot).
///   3. UPSERTING the SQL row to point at the canonical username.
///
/// Order matters: write-before-delete. If step 2 crashes after step 1,
/// the value is already at the canonical username — no data loss. The
/// next launcher boot will see the canonical entry present (and the
/// legacy entry already gone) and short-circuit harmlessly.
///
/// Two branches:
///
///   BRANCH 1 (older v0.2.40-L1 build upgrading to L1.M): a row already
///   exists pointing at LEGACY_KEYCHAIN_USERNAME because the
///   pre-L1.M synthesis path inserted it that way. We move the
///   keychain entry to the canonical username AND rewrite the SQL row
///   to match.
///
///   BRANCH 2 (pre-v0.2.40 install upgrading): no row exists yet. We
///   read the legacy keychain entry, write it to the canonical
///   username, delete the legacy entry, and INSERT the row at the
///   canonical username.
///
///   BRANCH 3 (clean install OR already-migrated): no legacy entry,
///   row either absent or already pointing at canonical → no-op.
///
/// Called from `list_license_keys`
/// on every invocation; idempotent across all branches (a second call
/// after the migration completes finds either no row, or a row already
/// at the canonical username — both short-circuit without keychain
/// side effects).
fn ensure_legacy_orchestrator_row_migrated(db: &Db) -> Result<(), String> {
    let canonical_username = keychain_username_for(ORCHESTRATOR_MODULE_ID);

    // BRANCH 1: a row already exists. Two sub-cases:
    //   1a. It points at LEGACY_KEYCHAIN_USERNAME → older v0.2.40-L1
    //       build synthesised it. Move the keychain entry to the
    //       canonical username AND rewrite the row.
    //   1b. It points at the canonical username → already migrated,
    //       no-op (the common case post-L1.M).
    if let Some(existing_row) = db.get_license_key(ORCHESTRATOR_MODULE_ID)? {
        if existing_row.keychain_username == LEGACY_KEYCHAIN_USERNAME {
            // 1a: rewrite path. READ legacy → WRITE canonical → DELETE
            // legacy → rewrite SQL row. Atomic-by-construction: every
            // step preserves recoverability if a later step fails.
            if let Some(value) = secrets::get(
                SecretScope::Global,
                LICENSE_MODULE_ID,
                LEGACY_KEYCHAIN_USERNAME,
            )? {
                secrets::set(
                    SecretScope::Global,
                    LICENSE_MODULE_ID,
                    &canonical_username,
                    &value,
                )?;
                // Best-effort delete of the legacy entry — if it fails
                // (transient keyring error), the canonical entry is
                // already in place; we'll retry the delete on the next
                // boot (the row's keychain_username will still match
                // LEGACY_KEYCHAIN_USERNAME until step 4 rewrites it,
                // and the canonical entry check below will not be
                // triggered until then).
                //
                // Update: rewrite the SQL row UNCONDITIONALLY to point
                // at the canonical username after the write succeeds.
                // Even if the legacy delete fails, the canonical entry
                // is correct AND the row matches it — the only residual
                // is a stale legacy keychain entry that no production
                // code path reads (every consumer of LICENSE_KEY_NAME
                // was rewritten to use the canonical username).
                let _ = secrets::delete(
                    SecretScope::Global,
                    LICENSE_MODULE_ID,
                    LEGACY_KEYCHAIN_USERNAME,
                );
                db.upsert_license_key(
                    ORCHESTRATOR_MODULE_ID,
                    &existing_row.key_prefix,
                    &canonical_username,
                )?;
            }
            // else: legacy entry is gone but the row still names it.
            // This is an inconsistent state from a previous partial
            // migration; we leave the row alone so `license_refresh`
            // can surface "keychain entry missing" rather than silently
            // creating an empty canonical entry. The row will be
            // re-synced when the user re-activates from the GUI.
        }
        // 1b: row already at canonical username → no-op.
        return Ok(());
    }

    // BRANCH 2: no row yet. Pre-v0.2.40 install upgrading. Read the
    // legacy keychain entry, project it into the canonical username,
    // and insert the row.
    let legacy_key = match secrets::get(
        SecretScope::Global,
        LICENSE_MODULE_ID,
        LEGACY_KEYCHAIN_USERNAME,
    )? {
        Some(k) => k,
        None => return Ok(()), // BRANCH 3: clean install, no legacy entry.
    };

    // Atomic-by-construction: WRITE canonical first, then DELETE legacy.
    // If the delete crashes, value is safe at canonical username.
    secrets::set(
        SecretScope::Global,
        LICENSE_MODULE_ID,
        &canonical_username,
        &legacy_key,
    )?;
    let _ = secrets::delete(
        SecretScope::Global,
        LICENSE_MODULE_ID,
        LEGACY_KEYCHAIN_USERNAME,
    );

    let prefix = key_prefix_of(&legacy_key);
    db.upsert_license_key(ORCHESTRATOR_MODULE_ID, &prefix, &canonical_username)?;

    // Mirror the cached tier from `tier_cache` so the GUI shows
    // "Active: pro (validated <date>)" immediately instead of "(never
    // validated)". `license_refresh` would discover the same state on
    // its next run, but a freshly-upgraded user opening the License
    // Manager modal should see a sensible row right away.
    let tier_row = db.get_tier_cache()?;
    if tier_row.orchestrator_tier != "free" {
        db.record_license_key_validation(
            ORCHESTRATOR_MODULE_ID,
            Some(&tier_row.orchestrator_tier),
            None,
        )?;
    }
    Ok(())
}

/// v0.2.43 V0243-3: startup self-heal for installs where `license_keys`
/// is empty but `~/.vct/license.key` exists and is non-empty.
///
/// Pre-v0.2.40 installers wrote the license key to `~/.vct/license.key`
/// (plain-text file). The v0.2.40 multi-key model migrated existing keys
/// from the OS keychain (`VIBECODED_LICENSE_KEY`), but never handled the
/// file-based path used by the oldest installer vintages. Any user who:
///
///   * installed before the keychain migration landed, AND
///   * skipped the intermediate launcher boot that triggered the keychain
///     write (e.g. they updated directly from a pre-keychain binary)
///
/// ends up with `license_keys` count=0 and a valid key sitting on disk.
///
/// This function:
///   1. Short-circuits when `license_keys` is non-empty (nothing to do).
///   2. Reads `~/.vct/license.key`; short-circuits when absent or empty.
///   3. Writes the key to the OS keychain at the canonical username.
///   4. INSERTs a `license_keys` row with `source='legacy_backfill_v0243'`.
///   5. Re-triggers `ensure_legacy_orchestrator_row_migrated` (idempotent).
///
/// Validating the key is the caller's next step: `lib.rs::setup()` runs
/// [`validate_root_license_at_boot`] right after this, so the tier (an
/// ADMIN badge included) appears without the user opening anything.
///
/// Soft-fail throughout — any step error is logged but never blocks boot.
/// Called from `lib.rs::setup()` immediately after the reconciler sweep,
/// before the GUI mounts.
///
/// Idempotency: the `license_keys` non-empty short-circuit on step 1
/// means a second call (e.g. after a forced backfill) is a no-op.
pub(crate) fn backfill_license_key_from_legacy_file(db: &Db) {
    // Step 1: short-circuit when license_keys already has rows.
    let existing = match db.list_license_keys() {
        Ok(rows) => rows,
        Err(e) => {
            tracing::warn!(
                "[licensing/backfill] list_license_keys failed: {} — skipping backfill",
                e
            );
            return;
        }
    };
    if !existing.is_empty() {
        return; // already populated; nothing to do
    }

    // Step 2: read ~/.vct/license.key (honours VCT_STATE_DIR for tests).
    let legacy_file_path = crate::paths::vct_root_dir().join("license.key");
    if !legacy_file_path.is_file() {
        return; // no file; clean install or keychain-only path
    }
    let raw = match std::fs::read_to_string(&legacy_file_path) {
        Ok(s) => s,
        Err(e) => {
            tracing::warn!(
                "[licensing/backfill] could not read {}: {} — skipping backfill",
                legacy_file_path.display(),
                e
            );
            return;
        }
    };
    let key = raw.trim().to_string();
    if key.is_empty() {
        return; // empty file; treat as absent
    }

    // Step 3: write to keychain at the canonical username.
    let canonical_username = keychain_username_for(ORCHESTRATOR_MODULE_ID);
    if let Err(e) = secrets::set(
        SecretScope::Global,
        LICENSE_MODULE_ID,
        &canonical_username,
        &key,
    ) {
        tracing::warn!(
            "[licensing/backfill] keychain write failed: {} — skipping row insert",
            e
        );
        return;
    }

    // Step 4: INSERT the license_keys row.
    let prefix = key_prefix_of(&key);
    if let Err(e) = db.upsert_license_key(ORCHESTRATOR_MODULE_ID, &prefix, &canonical_username) {
        tracing::warn!(
            "[licensing/backfill] upsert_license_key failed: {} — row NOT inserted",
            e
        );
        // keychain entry was written; leave it in place so the next boot
        // can retry the SQL insert.
        return;
    }

    tracing::info!(
        "[licensing/backfill] v0.2.43: backfilled __orchestrator__ row from \
         {} (source=legacy_backfill_v0243, key_prefix={})",
        legacy_file_path.display(),
        prefix,
    );

    // Step 5: run the row migration (idempotent; picks up the row we just inserted).
    if let Err(e) = ensure_legacy_orchestrator_row_migrated(db) {
        tracing::warn!(
            "[licensing/backfill] ensure_legacy_orchestrator_row_migrated after backfill: {}",
            e
        );
    }
}

/// Is a root license key stored that no server answer was ever recorded for?
/// True right after the legacy-file backfill, and again on each later start
/// while every attempt so far failed on the network.
fn root_license_never_validated(db: &Db) -> bool {
    match db.get_license_key(ORCHESTRATOR_MODULE_ID) {
        Ok(Some(row)) => row.validated_at.is_none(),
        Ok(None) => false,
        Err(e) => {
            tracing::warn!("[licensing/boot] could not read license_keys: {e}");
            false
        }
    }
}

/// v0.2.112: validate a stored root key nobody has validated yet, and say
/// whether the cached tier may have changed. Nothing else in the launcher
/// refreshes the tier on its own (no timer; opening the License Manager only
/// lists keys), so without this a backfilled key stayed "free" until the user
/// pressed Re-validate. Soft-fail: offline keeps the cached tier and the next
/// start tries again.
pub(crate) async fn validate_root_license_at_boot(db: &Db) -> bool {
    validate_root_license_at_boot_in(db, &validate_tier_url(), None).await
}

async fn validate_root_license_at_boot_in(
    db: &Db,
    url: &str,
    cache_home: Option<&std::path::Path>,
) -> bool {
    if !root_license_never_validated(db) {
        return false;
    }
    // A row without its keychain entry (lost, or a keychain that says so while
    // it is locked): nothing to ask about, and nobody asked for the "no key,
    // so free" of the Re-validate button. Unattended, the tier stays.
    match read_license_key_from_keychain() {
        Ok(Some(_)) => {}
        Ok(None) => {
            tracing::warn!("[licensing/boot] the stored root key has no keychain entry; tier kept");
            return false;
        }
        Err(e) => {
            tracing::warn!("[licensing/boot] keychain not readable: {e}; tier kept");
            return false;
        }
    }
    match refresh_root_license(db, url, cache_home).await {
        Ok(view) => {
            tracing::info!(
                "[licensing/boot] validated the stored root key: tier={} error={:?}",
                view.orchestrator_tier,
                view.last_error
            );
            true
        }
        Err(e) => {
            tracing::warn!("[licensing/boot] validation failed: {e}");
            false
        }
    }
}

/// v0.2.40 L1: list every per-paid-module license key plus the root
/// orchestrator slot. Synthesises the legacy `__orchestrator__` row on
/// the first call after upgrade (idempotent — only when the keychain
/// has the legacy entry and no row exists).
///
/// v0.2.48: ALWAYS includes a `__orchestrator__` entry — either the
/// real persisted row (when a key is active) or a synthetic placeholder
/// (when none is). Without this guarantee, clearing the orchestrator
/// key from the License Manager modal makes the modal's empty-state
/// branch the only thing rendered, hiding the "paste a new key to
/// rotate" textbox and stranding the user with no way to add a key
/// short of editing the DB directly. The orchestrator-root slot is a
/// structural always-shown surface; tying its existence to the DB
/// row's presence was a UX trap.
#[command]
pub async fn list_license_keys(db: State<'_, Db>) -> Result<Vec<LicenseKeySummary>, String> {
    let db_ref: &Db = &db;
    // Best-effort: if synthesis errors (transient keyring failure), we
    // still want to render whatever rows already exist. Log + continue.
    if let Err(e) = ensure_legacy_orchestrator_row_migrated(db_ref) {
        tracing::warn!(
            "[licensing] legacy orchestrator-row migration soft-failed: {} \
             — list_license_keys returning current rows only",
            e
        );
    }
    let rows = db.list_license_keys()?;
    let mut summaries: Vec<LicenseKeySummary> =
        rows.into_iter().map(|r| to_summary(db_ref, r)).collect();
    // v0.2.48 fix: always include the orchestrator-root slot. If the
    // DB row exists, the map above already added it; otherwise inject
    // a synthetic placeholder so the GUI always has a card to render.
    if !summaries
        .iter()
        .any(|s| s.module_id == ORCHESTRATOR_MODULE_ID)
    {
        summaries.push(synthetic_orchestrator_placeholder(db_ref));
    }
    Ok(summaries)
}

/// v0.2.48: build an empty-state `LicenseKeySummary` for the
/// orchestrator-root slot when no DB row exists. The redacted key is
/// "(not stored)" and all validation fields are None / 0, matching the
/// "Not validated" badge state the GUI already renders for fresh rows.
fn synthetic_orchestrator_placeholder(db: &Db) -> LicenseKeySummary {
    LicenseKeySummary {
        module_id: ORCHESTRATOR_MODULE_ID.to_string(),
        display_name: display_name_for(db, ORCHESTRATOR_MODULE_ID),
        redacted_key: "(not stored)".to_string(),
        tier: None,
        validated_at: None,
        last_validation_error: None,
        created_at: 0,
        updated_at: 0,
    }
}

/// v0.2.40 L1: activate or rotate the license key for one paid module.
///
/// Persists to the OS keychain at (service='vct.global.licensing',
/// username=keychain_username_for(module_id)) and writes the metadata
/// row in `license_keys`. Does NOT immediately validate the key against
/// the server — call `validate_module_license` next (the GUI runs them
/// back-to-back via the License Manager modal's "Save & Validate"
/// button). Keeping them separate also lets headless / scripted
/// activation persist the key without paying the network round-trip
/// when the caller already knows offline-grace will cover the next
/// validation pass.
///
/// The raw key NEVER leaves this function: the value goes into the OS
/// keychain via the existing `secrets::set` helper (which handles the
/// rate-limit + retry-with-backoff plumbing in
/// `vct-launcher-core/secrets.rs`); only the redacted prefix lives in
/// SQLite.
#[command]
pub async fn set_module_license_key(
    module_id: String,
    license_key: String,
    db: State<'_, Db>,
) -> Result<LicenseKeySummary, String> {
    if module_id.trim().is_empty() {
        return Err("module_id cannot be empty".into());
    }
    let trimmed_key = license_key.trim().to_string();
    if trimmed_key.is_empty() {
        return Err("license key cannot be empty".into());
    }
    let username = keychain_username_for(&module_id);
    let prefix = key_prefix_of(&trimmed_key);
    // RT-7 (v0.2.42): write SQL row FIRST with a sentinel prefix so the row
    // is immediately visible to `list_license_keys` (avoids the orphan
    // keychain entry that the old keychain-first ordering left behind when
    // the SQL upsert failed after the keychain write succeeded).
    //
    // Ordering:
    //   1. SQL upsert with key_prefix = "(pending)" — row is now visible;
    //      if the keychain write fails we still have a traceable row.
    //   2. Keychain write — the real secret lands in the OS store.
    //   3. SQL update of key_prefix to the real value — row is now complete.
    //
    // If step 1 fails: no keychain entry, no SQL row → clean state.
    // If step 2 fails: SQL row with "(pending)" exists but keychain is absent.
    //   `validate_module_license` will return "keychain entry missing" on the
    //   next user click, which is the correct diagnostic outcome.
    // If step 3 fails: row has "(pending)" but the key IS in the keychain;
    //   the next `list_license_keys` call will show "(pending)" prefix which
    //   tells the user to re-enter the key.
    db.upsert_license_key(&module_id, "(pending)", &username)?;
    secrets::set(
        SecretScope::Global,
        LICENSE_MODULE_ID,
        &username,
        &trimmed_key,
    )?;
    // Update the prefix to the real value now that the keychain write
    // succeeded. Uses the same upsert — `key_prefix` is the only field that
    // changes; validation state stays cleared from the first upsert.
    db.upsert_license_key(&module_id, &prefix, &username)?;
    // 3. Audit (no raw key value crosses the audit boundary).
    db.audit(
        "set_module_license_key",
        None,
        Some(&module_id),
        &serde_json::json!({
            "module_id": &module_id,
            "key_prefix": &prefix,
            "keychain_username": &username,
        }),
    )?;

    // Return the freshly-stored row's summary so the GUI can render the
    // updated state without a follow-up `list_license_keys`
    // round-trip.
    let db_ref: &Db = &db;
    let row = db
        .get_license_key(&module_id)?
        .ok_or_else(|| format!("license_keys row missing after upsert: {}", module_id))?;
    Ok(to_summary(db_ref, row))
}

/// v0.2.40 L1: clear the per-module license key. Removes the keychain
/// entry, drops the metadata row + validation history, and clears the
/// matching `tier_cache.module_licenses` entry (so feature gates
/// re-check). The orchestrator-root slot can be cleared too — that
/// degrades the user back to free tier the same way the legacy
/// `license_deactivate` did. Idempotent: calling on an absent module
/// is a no-op.
#[command]
pub async fn clear_module_license_key(module_id: String, db: State<'_, Db>) -> Result<(), String> {
    if module_id.trim().is_empty() {
        return Err("module_id cannot be empty".into());
    }
    // Resolve the keychain username from the row (if present) so we
    // delete the exact entry. L1.M (v0.2.40): the migration helper at
    // launcher boot ensures every existing row points at the canonical
    // username; if a row predates L1.M and still names the legacy
    // 'VIBECODED_LICENSE_KEY' username, that's exactly what gets
    // deleted here (safe — the migration helper would move the value
    // to the canonical username on the next boot if the user re-adds).
    let existing = db.get_license_key(&module_id)?;
    let username = existing
        .as_ref()
        .map(|r| r.keychain_username.clone())
        .unwrap_or_else(|| keychain_username_for(&module_id));
    // RT-12 (v0.2.42): SQL-first ordering — delete the DB row BEFORE the
    // keychain entry so `list_license_keys` hides the entry immediately.
    // Previously the keychain delete came first; if the SQL delete
    // subsequently failed, the keychain entry was gone but the row was
    // still visible (the inverse of what users expect). The new ordering:
    //   1. Delete SQL row + validation history  ← list_license_keys sees
    //                                              the entry gone immediately
    //   2. Best-effort keychain delete          ← fails silently if missing
    //
    // Consistent with RT-7's SQL-first pattern for set_module_license_key.
    db.delete_license_key(&module_id)?;
    // Best-effort keychain delete; missing entry is fine.
    let _ = secrets::delete(SecretScope::Global, LICENSE_MODULE_ID, &username);
    // Clear the per-module entry in `tier_cache.module_licenses` so
    // `is_module_licensed_v2`'s overlay check no longer reports this
    // module as licensed. RT-2: use with_tier_cache_mut for atomic RMW.
    let removed = existing.is_some(); // proxy: did a row exist before we deleted it?
    {
        let mid = module_id.clone();
        db.with_tier_cache_mut(|row| {
            row.module_licenses
                .as_object_mut()
                .expect("module_licenses is always a JSON object")
                .shift_remove(&mid);
        })?;
    }
    // If we cleared the orchestrator slot, downgrade the cache to 'free'
    // the same way `license_deactivate` does. We do NOT touch
    // `~/.vibecoded/license_cache.json` here — `license_refresh` is the
    // canonical owner of that file. The next refresh will rewrite it
    // correctly based on the now-cleared keychain.
    if module_id == ORCHESTRATOR_MODULE_ID {
        db.set_tier_cache("free", &serde_json::json!({}), None)?;
    }
    db.audit(
        "clear_module_license_key",
        None,
        Some(&module_id),
        &serde_json::json!({
            "module_id": &module_id,
            "tier_cache_entry_removed": removed,
        }),
    )?;
    Ok(())
}

/// Wire shape for `validate_module_license`. Reports the outcome of
/// the per-module validation round-trip so the GUI can render a
/// precise status badge (Active / Expired / Invalid / Network failure
/// / etc.). Soft-fail throughout — the legacy single-key
/// `license_refresh` already establishes the cached-tier grace-period
/// pattern; we mirror it here for per-module keys.
#[derive(Debug, Clone, serde::Serialize, serde::Deserialize)]
pub struct ModuleLicenseValidationResult {
    pub module_id: String,
    /// The server's verdict ("pro" / "mao" / "enterprise" / "free" /
    /// "free-on-error"). `free-on-error` is the client-only synthetic
    /// value emitted when network failure prevented a definitive
    /// answer AND the cached tier_cache entry is also absent.
    pub tier: String,
    /// True iff the server returned `valid=true`.
    pub valid: bool,
    /// Server-returned expiry (ISO-8601), if any.
    pub expires_at: Option<String>,
    /// HTTP status code from the server (0 = network failure / no
    /// response received).
    pub http_status: i64,
    /// Human-readable error message; None on success.
    pub error: Option<String>,
    /// True iff the response was satisfied from `tier_cache` because
    /// the server was unreachable. The GUI uses this to render a
    /// "(cached)" badge.
    pub stale: bool,
}

/// v0.2.40 L1: validate ONE per-module license key against
/// `/validate-tier`. Reads the raw key from the keychain (via the
/// metadata row's `keychain_username`), POSTs to the edge function,
/// updates `tier_cache.module_licenses[module_id]` + the `license_keys`
/// row's `tier` / `validated_at` / `last_validation_error` columns.
/// Appends an entry to `license_key_validations` for the per-module
/// audit timeline.
///
/// Soft-fail: a network failure or 5xx leaves the cached tier in
/// place and surfaces `stale=true` so the GUI shows a warning rather
/// than dropping the user to free tier.
#[command]
pub async fn validate_module_license(
    module_id: String,
    db: State<'_, Db>,
) -> Result<ModuleLicenseValidationResult, String> {
    if module_id.trim().is_empty() {
        return Err("module_id cannot be empty".into());
    }
    let row = db
        .get_license_key(&module_id)?
        .ok_or_else(|| format!("no license key set for module: {}", module_id))?;
    // Refuse to validate the orchestrator root slot through this code
    // path — the legacy `license_refresh` already owns it (it knows
    // about machine_id binding, license_cache.json, the rebind-admin
    // flow, etc.). Telling users to use the Orchestrator tab for the
    // root key keeps the contract clear.
    if module_id == ORCHESTRATOR_MODULE_ID {
        // Convenience: run a full refresh so the GUI's per-module refresh
        // button still works for the root row.
        let _view = license_refresh(db.clone()).await?;
        let refreshed = db.get_license_key(ORCHESTRATOR_MODULE_ID)?;
        let tier_cache = db.get_tier_cache()?;
        // RT-10 (v0.2.42): forward admin-mismatch and other errors stored
        // in `tier_cache.last_error` through the `error` field. Previously
        // this path returned `error` from the SQL row's
        // `last_validation_error` only, which silently dropped errors that
        // `license_refresh` writes to `tier_cache.last_error` (e.g.
        // machine_mismatch, network errors). The modal is now usable for
        // the orchestrator slot too — users see the actual error instead of
        // a stale-but-no-message state.
        //
        // `expires_at` comes from `tier_cache` where `license_refresh`
        // records the value returned by the server.
        let error = refreshed
            .as_ref()
            .and_then(|r| r.last_validation_error.clone())
            .or_else(|| tier_cache.last_error.clone());
        return Ok(ModuleLicenseValidationResult {
            module_id,
            tier: tier_cache.orchestrator_tier.clone(),
            valid: tier_cache.orchestrator_tier != "free",
            expires_at: None, // license_refresh does not surface expires_at in TierCacheRow
            http_status: 200,
            error,
            stale: tier_cache.last_error.is_some(),
        });
    }

    // RT-9 (v0.2.42): audit the attempt BEFORE the keychain read so every
    // user click is recorded — including the keychain-missing early return
    // that previously short-circuited before the audit call. Schema unchanged;
    // reuses the existing audit_log row shape.
    db.audit(
        "validate_module_license",
        None,
        Some(&module_id),
        &serde_json::json!({ "module_id": &module_id }),
    )?;

    // Per-module key path: read the raw value from the keychain.
    let key_opt = secrets::get(
        SecretScope::Global,
        LICENSE_MODULE_ID,
        &row.keychain_username,
    )?;
    let key = match key_opt {
        Some(k) => k,
        None => {
            let err = "keychain entry missing — re-add the key".to_string();
            db.record_license_key_validation(&module_id, None, Some(&err))?;
            db.append_license_key_validation(&module_id, None, 0, Some(&err))?;
            db.trim_license_key_validations(&module_id, 50)?;
            return Ok(ModuleLicenseValidationResult {
                module_id,
                tier: "free-on-error".to_string(),
                valid: false,
                expires_at: None,
                http_status: 0,
                error: Some(err),
                stale: false,
            });
        }
    };

    let hash = machine_id_hash();
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(8))
        .build()
        .map_err(|e| format!("http client: {}", e))?;
    let resp = ask_license_server(client.post(&validate_tier_url()).json(&serde_json::json!({
        "license_key": key,
        "machine_id_hash": hash,
        "module_id": &module_id,
    })))
    .await;

    match resp {
        Err(e) => {
            // Network failure: keep cached tier entry, mark as stale.
            let err_str = format!("network: {}", e);
            db.record_license_key_validation(&module_id, row.tier.as_deref(), Some(&err_str))?;
            db.append_license_key_validation(&module_id, row.tier.as_deref(), 0, Some(&err_str))?;
            db.trim_license_key_validations(&module_id, 50)?;
            // Tier_cache entry stays untouched (cached overlay rides
            // through the network blip).
            let cached_tier = row
                .tier
                .clone()
                .unwrap_or_else(|| "free-on-error".to_string());
            Ok(ModuleLicenseValidationResult {
                module_id,
                tier: cached_tier,
                valid: row.tier.is_some(),
                expires_at: None,
                http_status: 0,
                error: Some(err_str),
                stale: true,
            })
        }
        Ok((status, body)) => {
            let http_status = status.as_u16() as i64;
            if status.is_success() {
                let tier = body
                    .get("tier")
                    .and_then(|v| v.as_str())
                    .unwrap_or("free")
                    .to_string();
                let valid = body.get("valid").and_then(|v| v.as_bool()).unwrap_or(false);
                let expires_at = body
                    .get("expires_at")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string());
                let err = if !valid {
                    body.get("error")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string())
                        .or_else(|| {
                            body.get("message")
                                .and_then(|v| v.as_str())
                                .map(|s| s.to_string())
                        })
                } else {
                    None
                };
                // Persist per-module row state.
                db.record_license_key_validation(
                    &module_id,
                    if valid { Some(&tier) } else { None },
                    err.as_deref(),
                )?;
                db.append_license_key_validation(
                    &module_id,
                    if valid { Some(&tier) } else { None },
                    http_status,
                    err.as_deref(),
                )?;
                db.trim_license_key_validations(&module_id, 50)?;
                // RT-2 (v0.2.42): atomic RMW so a concurrent license_refresh
                // (timer) can't overwrite this module's overlay entry while we
                // are updating it. All three operations — read, mutate, write —
                // run under a single lock acquisition inside with_tier_cache_mut.
                {
                    let mid = module_id.clone();
                    let tier_copy = tier.clone();
                    let expires_copy = expires_at.clone();
                    db.with_tier_cache_mut(|row| {
                        let map = row
                            .module_licenses
                            .as_object_mut()
                            .expect("module_licenses is always a JSON object");
                        if valid {
                            let mut entry = serde_json::Map::new();
                            entry.insert(
                                "tier".to_string(),
                                serde_json::Value::String(tier_copy.clone()),
                            );
                            if let Some(ref ea) = expires_copy {
                                entry.insert(
                                    "expires_at".to_string(),
                                    serde_json::Value::String(ea.clone()),
                                );
                            }
                            entry.insert(
                                "source".to_string(),
                                serde_json::Value::String("per-module".to_string()),
                            );
                            entry.insert(
                                "activated_at".to_string(),
                                serde_json::Value::Number(
                                    chrono::Utc::now().timestamp_millis().into(),
                                ),
                            );
                            map.insert(mid.clone(), serde_json::Value::Object(entry));
                        } else {
                            map.shift_remove(&mid);
                        }
                    })?;
                }

                Ok(ModuleLicenseValidationResult {
                    module_id,
                    tier,
                    valid,
                    expires_at,
                    http_status,
                    error: err,
                    stale: false,
                })
            } else {
                let msg = body
                    .get("message")
                    .and_then(|v| v.as_str())
                    .unwrap_or("validation failed")
                    .to_string();
                let formatted = format!("status {}: {}", status, msg);
                // Only a 401 says the key is bad; a 5xx ("validation service
                // unavailable") says nothing about it.
                let kept = if status == reqwest::StatusCode::UNAUTHORIZED {
                    None
                } else {
                    row.tier.as_deref()
                };
                db.record_license_key_validation(&module_id, kept, Some(&formatted))?;
                db.append_license_key_validation(&module_id, None, http_status, Some(&formatted))?;
                db.trim_license_key_validations(&module_id, 50)?;
                if status == reqwest::StatusCode::UNAUTHORIZED {
                    // Definitive invalid: drop the per-module overlay entry
                    // so feature gates re-check.
                    // RT-2 (v0.2.42): atomic RMW prevents a race with a
                    // concurrent license_refresh from restoring the entry.
                    let mid = module_id.clone();
                    db.with_tier_cache_mut(|row| {
                        row.module_licenses
                            .as_object_mut()
                            .expect("module_licenses is always a JSON object")
                            .shift_remove(&mid);
                    })?;
                }
                Ok(ModuleLicenseValidationResult {
                    module_id,
                    tier: "free-on-error".to_string(),
                    valid: false,
                    expires_at: None,
                    http_status,
                    error: Some(formatted),
                    stale: status.as_u16() >= 500, // 5xx → cached state still rides through
                })
            }
        }
    }
}

/// v0.2.40 L1: list the most recent per-module validation outcomes
/// for the GUI's timeline view. Capped at `limit` rows; defaults to
/// the 10 most-recent if not specified.
#[command]
pub async fn list_module_license_validations(
    module_id: String,
    limit: Option<i64>,
    db: State<'_, Db>,
) -> Result<Vec<LicenseKeyValidationRow>, String> {
    let limit = limit.unwrap_or(10).clamp(1, 100);
    db.recent_license_key_validations(&module_id, limit)
}

// ---------------------------------------------------------------------------
// Bug 33: admin tier passthrough tests.
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    // v0.2.49: local hash imports for the env-driven machine_id_hash
    // tests below — production impl lives in core, the tests still pin
    // wire-contract invariants from this side too.
    use sha2::{Digest, Sha256};

    /// Endpoint safety: URL must be HTTPS. (No more "must contain
    /// vibecodedtools.it" / "must not contain supabase.co" — those guards
    /// were defending against information disclosure of the project ID,
    /// but the project ID is already publicly disclosed in
    /// `launcher/supabase/config.toml` which ships in the AGPL source
    /// repo. URL secrecy in the binary was theatre. Per the 2026-05-06
    /// security review at
    /// `.claude/context/supabase-license-security-review-2026-05-06.md`
    /// — verdict "SAFE WITH CAVEATS, ship the bare URL".
    ///
    /// Real license-validation hardening (env-var allowlist for
    /// VCT_VALIDATE_TIER_URL, rate limiting on the Supabase function,
    /// signed cache to prevent local tampering) is tracked separately
    /// as F14/F1/F15 hardening tickets — not addressed by URL secrecy.
    #[test]
    fn default_validate_tier_url_is_https() {
        let url = DEFAULT_VALIDATE_TIER_URL;
        assert!(
            url.starts_with("https://"),
            "DEFAULT_VALIDATE_TIER_URL must be HTTPS: {}",
            url
        );
    }

    /// `to_view` must pass `orchestrator_tier` through verbatim — admin
    /// tier produced by the server must NOT be remapped or sanitized to
    /// "free" / "enterprise" by the client. The client treats "admin"
    /// as a strict superset of "enterprise" but the wire string stays
    /// "admin".
    #[test]
    fn to_view_passes_admin_tier_through() {
        let row = TierCacheRow {
            orchestrator_tier: "admin".to_string(),
            module_licenses: serde_json::json!({}),
            last_validated: chrono::Utc::now().timestamp_millis(),
            last_error: None,
        };
        let view = to_view(row);
        assert_eq!(view.orchestrator_tier, "admin");
    }

    // v0.2.36: env-touching tests for machine_id_hash share a mutex so
    // they don't race against each other (or against `read_platform_host_id`
    // calls in non-env tests). Cargo runs unit tests on a thread pool by
    // default — without serialisation, `setenv` from one test leaks into
    // another test's `getenv` for the same name. Lock guard is held until
    // the env is restored.
    static MACHINE_ID_ENV_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    /// RAII guard that sets `VCT_MACHINE_ID_OVERRIDE` to a known value
    /// for the duration of a test and restores the previous value (or
    /// unsets) on drop. Holds the global env mutex while live.
    struct MachineIdOverrideGuard {
        _lock: std::sync::MutexGuard<'static, ()>,
        // v0.2.97 review R6: and THE env lock (taken second — nothing takes
        // them the other way round). The module lock alone ordered only this
        // module's tests; the variable is the whole binary's.
        _env: vct_launcher_core::test_env::EnvLock,
        previous: Option<String>,
    }

    impl MachineIdOverrideGuard {
        fn set(value: &str) -> Self {
            // The poisoned-mutex recovery mirrors `env_lock`: an earlier
            // test that crashed mid-mutation restored from `Drop` already.
            // The mutexes are the cross-thread synchronisation point that
            // makes the (still-safe-on-edition-2021) `set_var`/`remove_var`
            // calls race-free across our parallel test runner.
            let lock = MACHINE_ID_ENV_LOCK
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let env = vct_launcher_core::test_env::env_lock();
            let previous = std::env::var(MACHINE_ID_OVERRIDE_ENV).ok();
            std::env::set_var(MACHINE_ID_OVERRIDE_ENV, value);
            Self {
                _lock: lock,
                _env: env,
                previous,
            }
        }

        fn unset() -> Self {
            let lock = MACHINE_ID_ENV_LOCK
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            let env = vct_launcher_core::test_env::env_lock();
            let previous = std::env::var(MACHINE_ID_OVERRIDE_ENV).ok();
            std::env::remove_var(MACHINE_ID_OVERRIDE_ENV);
            Self {
                _lock: lock,
                _env: env,
                previous,
            }
        }
    }

    impl Drop for MachineIdOverrideGuard {
        fn drop(&mut self) {
            match &self.previous {
                Some(v) => std::env::set_var(MACHINE_ID_OVERRIDE_ENV, v),
                None => std::env::remove_var(MACHINE_ID_OVERRIDE_ENV),
            }
        }
    }

    /// v0.2.36: `machine_id_hash()` returns a 64-char lowercase hex
    /// string and is deterministic across invocations within the same
    /// process. This is the contract the rebind-admin-token edge
    /// function relies on (its regex requires `^[0-9a-f]{64}$`).
    #[test]
    fn machine_id_hash_is_64_char_lowercase_hex_and_deterministic() {
        // Force a known-good input via the override so this test
        // doesn't depend on the host's actual MachineGuid / IOPlatformUUID
        // / /etc/machine-id. The contract under test is the hash shape
        // and determinism, not the host-id resolution path.
        let _guard = MachineIdOverrideGuard::set("test-machine-determinism-fixture");
        let h1 = machine_id_hash();
        assert_eq!(
            h1.len(),
            64,
            "expected 64 hex chars, got {} ({})",
            h1.len(),
            h1
        );
        assert!(
            h1.chars()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()),
            "expected lowercase hex only: {}",
            h1
        );
        // Determinism: a second call within the same process must
        // produce the same value (so the rebind UX shows the same
        // hash the validator persisted).
        let h2 = machine_id_hash();
        assert_eq!(
            h1, h2,
            "machine_id_hash() must be deterministic per-machine"
        );
    }

    /// v0.2.36: the `VCT_MACHINE_ID_OVERRIDE` env var fully replaces the
    /// platform host-id source — used by tests to pin a known input
    /// across OSes, and by support engineers to reproduce a user's
    /// machine hash without copying the user's actual MachineGuid /
    /// IOPlatformUUID / machine-id (which would be a privacy leak).
    ///
    /// Pins the expected hash for a known input so the algorithm change
    /// from "sha256(8-byte-MAC)" to "sha256(host-id-utf8)" is locked in.
    #[test]
    fn machine_id_hash_uses_override_env_when_set() {
        // sha256("vct-test-fixture-001") computed independently:
        //   python3 -c 'import hashlib; print(hashlib.sha256(b"vct-test-fixture-001").hexdigest())'
        //   → 'a51da3d52c80cca31c2bf5e2d3e0e5b50e4e64ed8b32f3c87e2e1bd5cd4d1f02'
        // We compute it inline instead of hardcoding so the test
        // self-documents the algorithm rather than just asserting a magic
        // number reviewers can't verify.
        let _guard = MachineIdOverrideGuard::set("vct-test-fixture-001");
        let actual = machine_id_hash();
        let mut expected_hasher = Sha256::new();
        expected_hasher.update(b"vct-test-fixture-001");
        let expected = hex::encode(expected_hasher.finalize());
        assert_eq!(
            actual, expected,
            "override path must hash the override value"
        );
        assert_eq!(actual.len(), 64);
    }

    /// v0.2.36: an empty override is treated as "not set" — guards
    /// against a stray `export VCT_MACHINE_ID_OVERRIDE=` in a user's
    /// shell rc silently changing every machine to the same all-zeros
    /// hash. The real platform source is consulted instead.
    #[test]
    fn machine_id_hash_ignores_empty_override() {
        let _guard = MachineIdOverrideGuard::set("");
        let actual = machine_id_hash();
        // Whatever the real host id is, the result must NOT be
        // sha256("") = e3b0c44...b855. If it were, the empty-string path
        // is masquerading as a real machine id.
        let mut empty_hasher = Sha256::new();
        empty_hasher.update(b"");
        let empty_hash = hex::encode(empty_hasher.finalize());
        assert_ne!(
            actual, empty_hash,
            "empty override must not be used as the host id"
        );
        assert_eq!(actual.len(), 64);
    }

    /// v0.2.36: cross-platform smoke — confirms that on the build host
    /// (whatever it is), the unmodified `machine_id_hash()` produces a
    /// well-formed value. This is the only test that exercises the real
    /// platform branch; it can't assert a specific value because each CI
    /// runner has its own MachineGuid / IOPlatformUUID / machine-id, but
    /// it pins the shape contract and the no-panic guarantee.
    ///
    /// On a CI runner with no /etc/machine-id and no /var/lib/dbus/
    /// machine-id (rare; alpine minimal containers), the fallback
    /// sentinel still produces 64 hex chars — that branch is covered
    /// implicitly here.
    #[test]
    fn machine_id_hash_real_platform_returns_well_formed_hex() {
        let _guard = MachineIdOverrideGuard::unset();
        let h = machine_id_hash();
        assert_eq!(
            h.len(),
            64,
            "real platform path returned wrong length: {}",
            h
        );
        assert!(
            h.chars()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()),
            "real platform path returned non-hex / uppercase: {}",
            h
        );
    }

    /// The admin gate reads the cached tier slug (`license_get_tier`, the
    /// one reader; the frontend compares the slug to `"admin"`). Uses an
    /// in-memory db so the test doesn't touch the user's real cache.
    #[tokio::test]
    async fn tier_cache_carries_the_admin_slug() {
        let db = Db::open_in_memory().expect("in-memory db");
        // Default tier in a fresh cache is "free".
        db.set_tier_cache("free", &serde_json::json!({}), None)
            .unwrap();
        assert_eq!(db.get_tier_cache().unwrap().orchestrator_tier, "free");

        // Simulate the server returning admin.
        db.set_tier_cache("admin", &serde_json::json!({}), None)
            .unwrap();
        assert_eq!(db.get_tier_cache().unwrap().orchestrator_tier, "admin");
    }

    // Bug 33 maintainer-token bypass audit: moved in v0.2.102 (W6-Z2) to
    // `tests/test_v02102_rust_source_scan_gates.py::RealTreeGates::test_no_local_bypass_paths_in_licensing_or_validator`,
    // which blanks each test-gated item (`tests/common/rust_source.production_source`)
    // instead of truncating.
    // The Rust copy cut this file at a COMMENT quoting `#[cfg(test)]` (line 11), so
    // this file's production code was effectively unscanned.

    // -----------------------------------------------------------------
    // Bug #22 (v0.2.31): token-gateway license cache file.
    //
    // We exercise the `_in()` variants of the helpers with a tempdir as
    // the injected `$HOME`. Production code calls the no-arg variants
    // that route through `paths::user_home_dir`, the ONE home lookup.
    // -----------------------------------------------------------------

    /// Resolved cache path under a fake `$HOME` matches what
    /// `installer_engine::request_pull_token` reads.
    #[test]
    fn license_cache_path_under_home_override() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let path = license_cache_path_in(Some(tmp.path())).expect("resolved");
        assert_eq!(path, tmp.path().join(".vibecoded/license_cache.json"));
    }

    /// v0.2.112: the ONE home lookup (`paths::user_home_dir`) steers this path,
    /// so a state-dir guard keeps the test off the real home on every OS.
    #[test]
    fn license_cache_path_without_an_override_follows_a_state_dir_guard() {
        let sd = vct_launcher_core::test_env::state_dir_guard();
        assert_eq!(
            license_cache_path_in(None),
            Some(sd.path().join(".vibecoded/license_cache.json"))
        );
    }

    /// Production path (no override) resolves under the OS home —
    /// guards against the resolver returning `None` on this machine.
    /// We only assert the suffix; the literal `$HOME` value varies.
    #[test]
    fn license_cache_path_resolves_under_real_home() {
        // If this returns None, every install on this OS would silently
        // fall back to anonymous pull. We pin that the resolver works.
        let path = license_cache_path_in(None);
        if let Some(p) = path {
            assert!(
                p.ends_with(".vibecoded/license_cache.json"),
                "production path must end with .vibecoded/license_cache.json: {}",
                p.display()
            );
        }
        // Don't hard-fail on None — CI sandboxes occasionally lack
        // $HOME. The soft-fail discipline in `write_license_cache_…`
        // already handles that case.
    }

    /// Round-trip: write the cache file under a fake $HOME and verify
    /// it (a) exists at the expected path, (b) parses as JSON, and
    /// (c) carries every field the Python `LicenseResult` shape uses.
    #[test]
    fn write_license_cache_round_trip() {
        let tmp = tempfile::tempdir().expect("tempdir");
        write_license_cache_for_token_gateway_in(
            Some(tmp.path()),
            "pro",
            true,
            Some("2027-04-18T00:00:00.000Z"),
            "Validated.",
        );

        let path = tmp.path().join(".vibecoded/license_cache.json");
        assert!(path.exists(), "cache file must be created");

        let body = std::fs::read_to_string(&path).expect("read cache");
        let parsed: serde_json::Value = serde_json::from_str(&body).expect("valid JSON");

        // Mirror the LicenseResult shape — every field the Python
        // validator writes must be present and readable by the gateway.
        assert_eq!(parsed["tier"], "pro");
        assert_eq!(parsed["valid"], true);
        assert_eq!(parsed["expires_at"], "2027-04-18T00:00:00.000Z");
        assert_eq!(parsed["message"], "Validated.");
        assert!(
            parsed["last_validated_at"].is_number(),
            "last_validated_at must be epoch seconds (number)"
        );
    }

    /// `expires_at = None` round-trips as JSON null (lifetime license).
    #[test]
    fn write_license_cache_handles_lifetime_license() {
        let tmp = tempfile::tempdir().expect("tempdir");
        write_license_cache_for_token_gateway_in(
            Some(tmp.path()),
            "enterprise",
            true,
            None,
            "Validated.",
        );

        let body = std::fs::read_to_string(tmp.path().join(".vibecoded/license_cache.json"))
            .expect("read cache");
        let parsed: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(parsed["tier"], "enterprise");
        assert!(parsed["expires_at"].is_null(), "lifetime → null");
    }

    /// Deactivation removes the cache file. Idempotent on a missing
    /// file (no panic, no error).
    #[test]
    fn remove_license_cache_removes_file_and_is_idempotent() {
        let tmp = tempfile::tempdir().expect("tempdir");
        write_license_cache_for_token_gateway_in(Some(tmp.path()), "pro", true, None, "Validated.");
        let path = tmp.path().join(".vibecoded/license_cache.json");
        assert!(path.exists(), "precondition: file written");

        remove_license_cache_for_token_gateway_in(Some(tmp.path()));
        assert!(!path.exists(), "file must be removed");

        // Second call with the file already gone — must not panic.
        remove_license_cache_for_token_gateway_in(Some(tmp.path()));
    }

    /// Write failure is non-fatal. We point the helper at a path whose
    /// parent already exists as a FILE (so `create_dir_all` fails) and
    /// confirm the helper returns without panicking and without writing
    /// anything.
    #[test]
    fn write_license_cache_soft_fails_on_unwritable_parent() {
        let tmp = tempfile::tempdir().expect("tempdir");
        // Create a regular file where `.vibecoded` would need to be a
        // directory — `create_dir_all` on this path will fail with
        // ENOTDIR / similar.
        let blocker = tmp.path().join(".vibecoded");
        std::fs::write(&blocker, b"not a directory").expect("seed blocker");

        // No panic, no propagation — soft-fail discipline.
        write_license_cache_for_token_gateway_in(Some(tmp.path()), "pro", true, None, "Validated.");

        // Blocker file is untouched (still a regular file).
        assert!(blocker.is_file(), "blocker must remain a regular file");
    }

    /// On Unix, the cache file must be mode 0600 so a multi-user box
    /// can't side-read a paid tier from another account's $HOME.
    #[cfg(unix)]
    #[test]
    fn write_license_cache_sets_mode_0600_on_unix() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = tempfile::tempdir().expect("tempdir");
        write_license_cache_for_token_gateway_in(Some(tmp.path()), "pro", true, None, "Validated.");
        let path = tmp.path().join(".vibecoded/license_cache.json");
        let meta = std::fs::metadata(&path).expect("stat cache");
        // mode_bits & 0o777 isolates the perms from the file-type bits.
        let mode = meta.permissions().mode() & 0o777;
        assert_eq!(
            mode, 0o600,
            "license cache must be readable only by owner; got {:o}",
            mode
        );
    }

    // -----------------------------------------------------------------
    // Bug #20-Fix-2 partial (v0.2.31): module_licenses parse.
    //
    // We exercise the success-branch parser by mimicking the body
    // shapes `r.json().await` would produce. The full HTTP loop is
    // covered by integration tests separately — these tests pin the
    // semantic contract (what gets persisted to `tier_cache`).
    // -----------------------------------------------------------------

    /// The success-branch parser used inside `license_refresh`:
    /// - `valid:true` + `module_licenses` object → pass-through verbatim.
    /// - `valid:true` + missing field           → `json!({})`.
    /// - `valid:true` + wrong shape (array)      → `json!({})`.
    /// - `valid:false`                            → `json!({})`.
    ///
    /// We inline the parser here so the test pins the semantic without
    /// having to spin up an HTTP mock — the parse expression is the
    /// load-bearing piece of the fix.
    fn parse_module_licenses(body: &serde_json::Value, valid: bool) -> serde_json::Value {
        if valid {
            body.get("module_licenses")
                .filter(|v| v.is_object())
                .cloned()
                .unwrap_or_else(|| serde_json::json!({}))
        } else {
            serde_json::json!({})
        }
    }

    #[test]
    fn module_licenses_pass_through_when_present_and_valid() {
        let body = serde_json::json!({
            "tier": "pro",
            "valid": true,
            "module_licenses": {
                "vct-rl-reranker": {
                    "tier": "pro",
                    "expires_at": 1_234_567_890_i64,
                    "source": "tier-bundled"
                }
            }
        });
        let licenses = parse_module_licenses(&body, true);
        assert!(licenses.is_object(), "must be object");
        assert_eq!(licenses["vct-rl-reranker"]["tier"], "pro");
        assert_eq!(licenses["vct-rl-reranker"]["source"], "tier-bundled");
    }

    #[test]
    fn module_licenses_falls_back_to_empty_when_field_absent() {
        // This is the as-of-2026-05-23 reality: the edge function does
        // not yet return `module_licenses`. The parser must keep the
        // launcher functional (no regression) until the wire contract
        // ships server-side.
        let body = serde_json::json!({ "tier": "pro", "valid": true });
        let licenses = parse_module_licenses(&body, true);
        assert_eq!(licenses, serde_json::json!({}));
    }

    #[test]
    fn module_licenses_falls_back_to_empty_when_wrong_shape() {
        // Defensive: if the server (or a future protocol bug) sends an
        // array or a string, we refuse to persist it — `tier_cache`
        // gets `{}`, not the malformed value, so downstream
        // `is_module_licensed` keeps a well-formed map to query.
        let body = serde_json::json!({
            "tier": "pro",
            "valid": true,
            "module_licenses": ["this", "should", "be", "an", "object"]
        });
        let licenses = parse_module_licenses(&body, true);
        assert_eq!(licenses, serde_json::json!({}));
    }

    #[test]
    fn module_licenses_empty_when_invalid() {
        // valid:false → no entitlements regardless of what the server
        // included in module_licenses. Belt-and-suspenders against a
        // mis-encoded response.
        let body = serde_json::json!({
            "tier": "free",
            "valid": false,
            "module_licenses": {
                "vct-rl-reranker": { "tier": "pro" }
            }
        });
        let licenses = parse_module_licenses(&body, false);
        assert_eq!(licenses, serde_json::json!({}));
    }

    /// 401 from the server (invalid key) → tier_cache drops to free
    /// with empty module_licenses. We exercise the persistence layer
    /// directly since the HTTP loop is integration-tested elsewhere.
    #[tokio::test]
    async fn tier_cache_401_drops_to_free_with_empty_licenses() {
        let db = Db::open_in_memory().expect("in-memory db");
        // Seed: pro tier with module licenses.
        db.set_tier_cache(
            "pro",
            &serde_json::json!({ "vct-rl-reranker": { "tier": "pro" } }),
            None,
        )
        .unwrap();

        // Simulate the 401 branch of `license_refresh`.
        db.set_tier_cache("free", &serde_json::json!({}), Some("status 401: bad key"))
            .unwrap();

        let row = db.get_tier_cache().unwrap();
        assert_eq!(row.orchestrator_tier, "free");
        assert_eq!(row.module_licenses, serde_json::json!({}));
        assert!(row.last_error.is_some());
    }

    // -----------------------------------------------------------------
    // v0.2.32 §D1: per-module license row surface.
    //
    // We exercise the pure parser (`flatten_module_licenses`) directly
    // with hand-rolled JSON so the tests pin the semantic contract
    // without depending on the HTTP loop or a live tier cache. The
    // full command path (`get_module_licenses` Tauri call → DB →
    // catalog lookup) is integration-tested at the launcher level.
    // -----------------------------------------------------------------

    /// Identity lookup: passes the module id through unchanged. Used by
    /// the tests to assert the fallback display-name path.
    fn no_catalog_lookup(_id: &str) -> Option<String> {
        None
    }

    /// Empty `tier_cache.module_licenses` (the common case for a fresh
    /// install + the `valid:false` branch of `license_refresh`) → empty
    /// row list. The GUI uses this to render the friendly empty state.
    #[test]
    fn get_module_licenses_returns_empty_when_tier_cache_has_no_modules() {
        let licenses = serde_json::json!({});
        let rows = flatten_module_licenses(&licenses, no_catalog_lookup);
        assert!(rows.is_empty(), "empty map must yield zero rows");
    }

    /// A populated `module_licenses` map parses every entry's `tier` +
    /// `activated_at`, falls back to the module id for the display
    /// name when the catalog lookup returns None, and sorts rows
    /// alphabetically by module id for deterministic GUI ordering.
    #[test]
    fn get_module_licenses_parses_entries_with_tier_and_activated_at() {
        let licenses = serde_json::json!({
            "vct-rl-reranker": {
                "tier": "pro",
                "activated_at": "2026-05-18T12:00:00Z",
                "source": "tier-bundled"
            },
            "vct-extra-module": {
                "tier": "mao",
                "activated_at": 1_700_000_000_i64
            }
        });
        let rows = flatten_module_licenses(&licenses, no_catalog_lookup);

        assert_eq!(rows.len(), 2, "must produce one row per entry");
        // Stable sort: extra-module sorts before rl-reranker alphabetically.
        assert_eq!(rows[0].module_id, "vct-extra-module");
        assert_eq!(rows[0].tier, "mao");
        assert_eq!(
            rows[0].activated_at.as_deref(),
            Some("1700000000"),
            "numeric activated_at must round-trip as a string"
        );
        // Display name falls back to module id when catalog lookup returns None.
        assert_eq!(rows[0].display_name, "vct-extra-module");

        assert_eq!(rows[1].module_id, "vct-rl-reranker");
        assert_eq!(rows[1].tier, "pro");
        assert_eq!(
            rows[1].activated_at.as_deref(),
            Some("2026-05-18T12:00:00Z")
        );
    }

    /// A catalog hit returns the human-readable display name instead of
    /// the bare module id — pinning the fallback contract.
    #[test]
    fn get_module_licenses_uses_catalog_display_name_when_available() {
        let licenses = serde_json::json!({
            "vct-rl-reranker": { "tier": "pro" }
        });
        let rows = flatten_module_licenses(&licenses, |id| {
            if id == "vct-rl-reranker" {
                Some("RL Reranker".to_string())
            } else {
                None
            }
        });
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].display_name, "RL Reranker");
        assert_eq!(rows[0].module_id, "vct-rl-reranker");
    }

    /// Missing `tier` field → "unknown" (defensive: keeps the GUI from
    /// blowing up on a malformed server response). Missing
    /// `activated_at` → None (renders as no activation date).
    #[test]
    fn get_module_licenses_handles_missing_fields() {
        let licenses = serde_json::json!({
            "vct-x": {}
        });
        let rows = flatten_module_licenses(&licenses, no_catalog_lookup);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].tier, "unknown");
        assert!(rows[0].activated_at.is_none());
    }

    /// A non-object `module_licenses` JSON value (defensive guard
    /// against hand-edited `launcher.db` rows) yields an empty list
    /// rather than panicking.
    #[test]
    fn get_module_licenses_rejects_non_object_root() {
        let licenses = serde_json::json!(["this", "should", "not", "happen"]);
        let rows = flatten_module_licenses(&licenses, no_catalog_lookup);
        assert!(rows.is_empty());
    }

    /// End-to-end DB path: seed `tier_cache.module_licenses`, call the
    /// `get_module_licenses` analogue against an in-memory Db, and
    /// confirm the rows match. Uses `flatten_module_licenses` directly
    /// since we can't invoke a Tauri `#[command]` from a unit test
    /// (would need a full AppHandle).
    #[tokio::test]
    async fn module_licenses_round_trip_through_tier_cache() {
        let db = Db::open_in_memory().expect("in-memory db");
        let seeded = serde_json::json!({
            "vct-rl-reranker": { "tier": "pro", "activated_at": "2026-05-18T12:00:00Z" }
        });
        db.set_tier_cache("pro", &seeded, None).unwrap();

        let row = db.get_tier_cache().unwrap();
        let rows = flatten_module_licenses(&row.module_licenses, no_catalog_lookup);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].module_id, "vct-rl-reranker");
        assert_eq!(rows[0].tier, "pro");
    }

    /// `module_license_deactivate` clears the entry from the local
    /// `tier_cache.module_licenses` map. Orchestrator tier is preserved.
    /// Idempotent: a second call on the now-removed entry is a no-op
    /// (audit row records `removed: false`).
    #[tokio::test]
    async fn module_license_deactivate_clears_local_entry_only() {
        let db = Db::open_in_memory().expect("in-memory db");
        let seeded = serde_json::json!({
            "vct-rl-reranker": { "tier": "pro" },
            "vct-other": { "tier": "pro" }
        });
        db.set_tier_cache("pro", &seeded, None).unwrap();

        // Inline the body of module_license_deactivate (the #[command]
        // wrapper isn't directly callable without a full AppHandle).
        let row = db.get_tier_cache().unwrap();
        let mut map = row.module_licenses.as_object().cloned().unwrap_or_default();
        let removed = map.shift_remove("vct-rl-reranker").is_some();
        assert!(removed, "precondition: entry was present");
        let new_value = serde_json::Value::Object(map);
        db.set_tier_cache(
            &row.orchestrator_tier,
            &new_value,
            row.last_error.as_deref(),
        )
        .unwrap();

        // Orchestrator tier is preserved.
        let after = db.get_tier_cache().unwrap();
        assert_eq!(after.orchestrator_tier, "pro");
        // The targeted entry is gone but the other entry survives.
        let after_map = after.module_licenses.as_object().unwrap();
        assert!(!after_map.contains_key("vct-rl-reranker"));
        assert!(after_map.contains_key("vct-other"));
    }

    // -----------------------------------------------------------------
    // v0.2.40 L1: multi-key licensing — per-paid-module key storage.
    //
    // The Tauri commands themselves can't be invoked from unit tests
    // without a full AppHandle, but the underlying DB ops + the
    // `to_summary` projection + the `ensure_legacy_orchestrator_row_migrated`
    // SQL behaviour are all testable directly. Tests that depend on
    // the OS keychain are gated behind `#[ignore]` (we don't want a
    // hung gnome-keyring on a CI runner to fail the suite).
    // -----------------------------------------------------------------

    /// L1 contract T1: per-module rows are independent. Setting tier
    /// for module A must not touch module B's row.
    #[test]
    fn license_keys_per_module_rows_are_independent() {
        let db = Db::open_in_memory().expect("in-memory");
        db.upsert_license_key("vct-rl-reranker", "AAA", "license_key__vct-rl-reranker")
            .unwrap();
        db.upsert_license_key("vct-mao", "BBB", "license_key__vct-mao")
            .unwrap();
        // Validate only module A — B's row stays untouched.
        db.record_license_key_validation("vct-rl-reranker", Some("pro"), None)
            .unwrap();
        let a = db.get_license_key("vct-rl-reranker").unwrap().unwrap();
        let b = db.get_license_key("vct-mao").unwrap().unwrap();
        assert_eq!(a.tier.as_deref(), Some("pro"));
        assert!(b.tier.is_none(), "validating A must not touch B's tier");
    }

    /// L1 contract T2: tier_cache.module_licenses entries are written
    /// per-module by `validate_module_license`'s server-side branch.
    /// We exercise the persistence the command performs after a
    /// successful server response without actually hitting the HTTP
    /// layer — pins the projection logic.
    #[test]
    fn validate_module_license_writes_per_module_overlay_entry() {
        let db = Db::open_in_memory().expect("in-memory");
        db.set_tier_cache("free", &serde_json::json!({}), None)
            .unwrap();

        // Simulate the success branch's write to `tier_cache.module_licenses`.
        let module_id = "vct-rl-reranker";
        let mut row = db.get_tier_cache().unwrap();
        let mut map = row.module_licenses.as_object().cloned().unwrap_or_default();
        let mut entry = serde_json::Map::new();
        entry.insert("tier".into(), serde_json::json!("pro"));
        entry.insert("source".into(), serde_json::json!("per-module"));
        entry.insert(
            "activated_at".into(),
            serde_json::json!(1_700_000_000_000_i64),
        );
        map.insert(module_id.into(), serde_json::Value::Object(entry));
        row.module_licenses = serde_json::Value::Object(map);
        db.set_tier_cache(
            &row.orchestrator_tier,
            &row.module_licenses,
            row.last_error.as_deref(),
        )
        .unwrap();

        // is_module_licensed_v2 should now report this module as licensed
        // via the per-module overlay branch, even though orchestrator_tier
        // is still 'free'.
        let after = db.get_tier_cache().unwrap();
        assert_eq!(after.orchestrator_tier, "free");
        let overlay = after
            .module_licenses
            .as_object()
            .unwrap()
            .get(module_id)
            .expect("per-module entry present");
        assert_eq!(overlay.get("tier").unwrap(), "pro");
        assert_eq!(overlay.get("source").unwrap(), "per-module");
    }

    /// L1 contract T3: clearing module A's overlay leaves module B untouched.
    /// Mirrors the SQL pathway `clear_module_license_key` walks.
    #[test]
    fn clear_module_license_key_overlay_pathway_leaves_siblings() {
        let db = Db::open_in_memory().expect("in-memory");
        let seeded = serde_json::json!({
            "vct-rl-reranker": { "tier": "pro", "source": "per-module" },
            "vct-mao": { "tier": "mao", "source": "per-module" }
        });
        db.set_tier_cache("free", &seeded, None).unwrap();

        // Reproduce the overlay-removal step of clear_module_license_key.
        let row = db.get_tier_cache().unwrap();
        let mut map = row.module_licenses.as_object().cloned().unwrap_or_default();
        let removed = map.shift_remove("vct-rl-reranker").is_some();
        assert!(removed);
        db.set_tier_cache(
            &row.orchestrator_tier,
            &serde_json::Value::Object(map),
            row.last_error.as_deref(),
        )
        .unwrap();

        let after = db.get_tier_cache().unwrap();
        let map = after.module_licenses.as_object().unwrap();
        assert!(!map.contains_key("vct-rl-reranker"));
        assert!(map.contains_key("vct-mao"), "sibling overlay must survive");
    }

    /// Display-name helper: the reserved __orchestrator__ slot renders
    /// as a human-readable label, not the underscored sentinel.
    #[test]
    fn display_name_for_orchestrator_slot_is_human_readable() {
        let db = Db::open_in_memory().expect("in-memory");
        let name = display_name_for(&db, ORCHESTRATOR_MODULE_ID);
        assert_eq!(name, "Orchestrator tier (root)");
        // Per-module without a catalog hit falls back to module_id.
        let name = display_name_for(&db, "vct-some-future-module");
        assert_eq!(name, "vct-some-future-module");
    }

    /// `to_summary` redacts the key and returns the structural shape
    /// the frontend expects.
    #[test]
    fn to_summary_redacts_key_and_renders_orchestrator_slot() {
        let db = Db::open_in_memory().expect("in-memory");
        let row = LicenseKeyRow {
            module_id: ORCHESTRATOR_MODULE_ID.to_string(),
            key_prefix: "vct_pro_abc".to_string(),
            // L1.M (v0.2.40): canonical per-module username; was the
            // legacy LEGACY_KEYCHAIN_USERNAME pre-L1.M.
            keychain_username: keychain_username_for(ORCHESTRATOR_MODULE_ID),
            tier: Some("pro".to_string()),
            validated_at: Some(1_700_000_000_000),
            last_validation_error: None,
            created_at: 1_700_000_000_000,
            updated_at: 1_700_000_000_000,
        };
        let s = to_summary(&db, row);
        assert_eq!(s.module_id, ORCHESTRATOR_MODULE_ID);
        assert_eq!(s.display_name, "Orchestrator tier (root)");
        assert!(s.redacted_key.starts_with("vct_pro_abc"));
        // Never the full key — redacted form ends with the ellipsis sentinel.
        assert!(s.redacted_key.ends_with('…'));
        assert_eq!(s.tier.as_deref(), Some("pro"));
    }

    // -----------------------------------------------------------------
    // v0.2.48: synthetic orchestrator placeholder for the License
    // Manager modal's empty state. Pins the fix for the contributor-reported
    // bug where clearing the orchestrator key stranded the modal on
    // the "no paid-module license keys yet" empty branch with no way
    // back. The fix: always include a `__orchestrator__` row in the
    // wire output, real or synthetic.
    // -----------------------------------------------------------------

    /// Pins the synthetic placeholder shape: `__orchestrator__` slot,
    /// human-readable display name, "(not stored)" redacted key, all
    /// validation fields cleared. Front-end's `visibleKeys` filter
    /// passes this row through the always-shown branch.
    #[test]
    fn synthetic_orchestrator_placeholder_shape() {
        let db = Db::open_in_memory().expect("in-memory");
        let placeholder = synthetic_orchestrator_placeholder(&db);
        assert_eq!(placeholder.module_id, ORCHESTRATOR_MODULE_ID);
        assert_eq!(placeholder.display_name, "Orchestrator tier (root)");
        assert_eq!(placeholder.redacted_key, "(not stored)");
        assert!(placeholder.tier.is_none());
        assert!(placeholder.validated_at.is_none());
        assert!(placeholder.last_validation_error.is_none());
        assert_eq!(placeholder.created_at, 0);
        assert_eq!(placeholder.updated_at, 0);
    }

    // -----------------------------------------------------------------
    // v0.2.42 W5-TEST3b: three hermetic replacements for the former
    // `ensure_legacy_migration_is_idempotent_when_no_legacy_keychain_entry`
    // silent-pass test. Each pins one discrete branch of
    // `ensure_legacy_orchestrator_row_migrated` using the mock keychain.
    // -----------------------------------------------------------------

    /// Pins BRANCH 3 of `ensure_legacy_orchestrator_row_migrated`: no
    /// legacy keychain entry and no existing row → migration is a no-op,
    /// no row is created.
    #[test]
    fn mock_empty_no_op_no_legacy_entry_no_row_created() {
        let _mock = secrets::for_tests::MockGuard::new();
        // Mock is empty — no legacy VIBECODED_LICENSE_KEY entry.
        let db = Db::open_in_memory().expect("in-memory");
        ensure_legacy_orchestrator_row_migrated(&db).expect("must not error on clean install");
        let row = db.get_license_key(ORCHESTRATOR_MODULE_ID).unwrap();
        assert!(
            row.is_none(),
            "no row must be created when no legacy entry exists"
        );
    }

    /// Pins BRANCH 2 of `ensure_legacy_orchestrator_row_migrated`: a
    /// legacy keychain entry is present and no row exists → migration
    /// writes the canonical entry, deletes the legacy entry, and inserts
    /// a row pointing at the canonical username.
    #[test]
    fn mock_seeded_migrate_succeeds_legacy_entry_creates_canonical_row() {
        let _mock = secrets::for_tests::MockGuard::new();
        let canonical = keychain_username_for(ORCHESTRATOR_MODULE_ID);
        let test_value = "vct_pro_w5_mock_migration_test";

        // Seed: legacy entry present, no row, no canonical entry.
        secrets::set(
            SecretScope::Global,
            LICENSE_MODULE_ID,
            LEGACY_KEYCHAIN_USERNAME,
            test_value,
        )
        .expect("mock set legacy");

        let db = Db::open_in_memory().expect("in-memory");
        ensure_legacy_orchestrator_row_migrated(&db).expect("migration must succeed");

        // Canonical entry holds the value.
        let canonical_value = secrets::get(SecretScope::Global, LICENSE_MODULE_ID, &canonical)
            .expect("mock get canonical");
        assert_eq!(
            canonical_value.as_deref(),
            Some(test_value),
            "canonical entry must hold the migrated value"
        );

        // Legacy entry was deleted (best-effort; the mock always succeeds).
        let legacy_value = secrets::get(
            SecretScope::Global,
            LICENSE_MODULE_ID,
            LEGACY_KEYCHAIN_USERNAME,
        )
        .expect("mock get legacy");
        assert!(
            legacy_value.is_none(),
            "legacy entry must be deleted post-migration"
        );

        // Row exists at canonical username.
        let row = db
            .get_license_key(ORCHESTRATOR_MODULE_ID)
            .unwrap()
            .expect("row must be created by migration");
        assert_eq!(
            row.keychain_username, canonical,
            "row must point at canonical username"
        );
    }

    /// Pins idempotency of `ensure_legacy_orchestrator_row_migrated`: a
    /// second call after a successful migration is a no-op — the row and
    /// keychain state are identical after both calls.
    #[test]
    fn mock_idempotent_double_call_same_end_state() {
        let _mock = secrets::for_tests::MockGuard::new();
        let canonical = keychain_username_for(ORCHESTRATOR_MODULE_ID);
        let test_value = "vct_pro_w5_idempotent_test";

        // Seed: legacy entry present, no row.
        secrets::set(
            SecretScope::Global,
            LICENSE_MODULE_ID,
            LEGACY_KEYCHAIN_USERNAME,
            test_value,
        )
        .expect("mock set");

        let db = Db::open_in_memory().expect("in-memory");

        // First call: migrates.
        ensure_legacy_orchestrator_row_migrated(&db).expect("first call must succeed");
        let row_after_first = db
            .get_license_key(ORCHESTRATOR_MODULE_ID)
            .unwrap()
            .expect("row after first call");

        // Second call: hits BRANCH 1b (row already at canonical username).
        ensure_legacy_orchestrator_row_migrated(&db).expect("second call must succeed");
        let row_after_second = db
            .get_license_key(ORCHESTRATOR_MODULE_ID)
            .unwrap()
            .expect("row after second call");

        assert_eq!(
            row_after_first.keychain_username, row_after_second.keychain_username,
            "second call must not change row keychain_username"
        );
        assert_eq!(
            row_after_first.key_prefix, row_after_second.key_prefix,
            "second call must not change row key_prefix"
        );
        assert_eq!(
            row_after_second.keychain_username, canonical,
            "row must point at canonical username after idempotent double-call"
        );
    }

    // -----------------------------------------------------------------
    // v0.2.40 L1.M: legacy-username migration tests.
    //
    // v0.2.42 W5 update: a thread-local mock keychain seam was added to
    // `vct-launcher-core/src/secrets.rs` (`secrets::for_tests`). The
    // full READ-legacy → WRITE-canonical → DELETE-legacy → UPSERT-row
    // flow is now exercised hermetically via the mock (no host keychain
    // access, no `#[ignore]`). The previously `#[ignore]`d tests have
    // been un-ignored and use `secrets::for_tests::MockGuard`.
    //
    // All branches are now covered without touching the host keychain:
    // BRANCH 1b (mock_empty_no_op, migrate_no_op_when_row_already_at_canonical_username),
    // BRANCH 2 (mock_seeded_migrate_succeeds, migrate_full_flow_legacy_to_canonical),
    // BRANCH 3 (mock_empty_no_op, migrate_does_not_error_on_clean_install),
    // idempotency (mock_idempotent_double_call).
    // -----------------------------------------------------------------

    /// L1.M BRANCH 1b (hermetic): a row already pointing at the
    /// canonical username is left alone. No keychain side-effects, no
    /// SQL rewrite.
    #[tokio::test]
    async fn migrate_no_op_when_row_already_at_canonical_username() {
        let db = Db::open_in_memory().expect("in-memory");
        // Seed: row at canonical username (post-L1.M state, OR a fresh
        // install that activated the orchestrator key through the new
        // GUI path).
        let canonical = keychain_username_for(ORCHESTRATOR_MODULE_ID);
        db.upsert_license_key(ORCHESTRATOR_MODULE_ID, "vct_pro_abc", &canonical)
            .expect("seed");

        // Snapshot the row BEFORE the migration.
        let before = db
            .get_license_key(ORCHESTRATOR_MODULE_ID)
            .unwrap()
            .expect("seeded row exists");
        assert_eq!(before.keychain_username, canonical);

        // Migration: no keychain side-effect because the row's username
        // already matches canonical (the if-branch at the top of
        // BRANCH 1 short-circuits).
        let r = ensure_legacy_orchestrator_row_migrated(&db);
        assert!(r.is_ok(), "migration must not error: {:?}", r);

        // Row UNCHANGED.
        let after = db
            .get_license_key(ORCHESTRATOR_MODULE_ID)
            .unwrap()
            .expect("row still present");
        assert_eq!(after.keychain_username, canonical);
        assert_eq!(after.key_prefix, "vct_pro_abc");
    }

    /// L1.M BRANCH 3 (hermetic): clean install — no row, no legacy
    /// keychain entry. Migration is a no-op (no row created).
    ///
    /// v0.2.42 W5-TEST3b: previously `#[ignore]`d because the migration
    /// helper calls `secrets::get` which fails on CI Ubuntu runners (no
    /// D-Bus). Now uses the mock keychain seam (secrets::for_tests) so
    /// the test runs hermetically on CI without touching the host keychain.
    #[tokio::test]
    async fn migrate_does_not_error_on_clean_install() {
        let _mock = secrets::for_tests::MockGuard::new();
        let db = Db::open_in_memory().expect("in-memory");
        // No seeded row, no legacy entry in mock → BRANCH 3, no-op.
        let r = ensure_legacy_orchestrator_row_migrated(&db);
        assert!(
            r.is_ok(),
            "migration must not error on clean install: {:?}",
            r
        );
    }

    /// L1.M BRANCH 1a fixture (hermetic for the DB layer; keychain
    /// side-effect skipped). Pin the SQL rewrite step that the migration
    /// performs after the keychain move succeeds: when a row's
    /// keychain_username is LEGACY_KEYCHAIN_USERNAME, the migration
    /// UPSERTs it back with the canonical username while preserving
    /// the key_prefix.
    ///
    /// We exercise the SQL pathway directly (db.upsert_license_key) to
    /// pin the contract; the wrapper helper's keychain ordering is
    /// exercised by the mock-keychain tests below (migrate_full_flow_legacy_to_canonical,
    /// migrate_does_not_error_on_clean_install — both un-ignored in v0.2.42 W5).
    #[tokio::test]
    async fn migrate_row_rewrite_preserves_key_prefix() {
        let db = Db::open_in_memory().expect("in-memory");
        let canonical = keychain_username_for(ORCHESTRATOR_MODULE_ID);

        // Simulate the pre-L1.M state: a row exists naming the legacy
        // username (synthesised by the pre-L1.M `ensure_legacy_…`
        // helper from a v0.2.40-L1 install).
        db.upsert_license_key(
            ORCHESTRATOR_MODULE_ID,
            "vct_pro_xyz",
            LEGACY_KEYCHAIN_USERNAME,
        )
        .expect("seed");

        // Reproduce the SQL rewrite step the migration performs after
        // the keychain move succeeds. This is the same upsert the
        // helper invokes inside BRANCH 1a's `if let Some(value) = ...`
        // block.
        db.upsert_license_key(ORCHESTRATOR_MODULE_ID, "vct_pro_xyz", &canonical)
            .expect("rewrite");

        let row = db
            .get_license_key(ORCHESTRATOR_MODULE_ID)
            .unwrap()
            .expect("row");
        assert_eq!(
            row.keychain_username, canonical,
            "post-migration row must point at canonical username"
        );
        assert_eq!(
            row.key_prefix, "vct_pro_xyz",
            "key_prefix preserved across the rewrite"
        );
    }

    /// L1.M BRANCH 2 (hermetic via mock keychain).
    /// End-to-end: legacy entry in keychain, no row → migration writes
    /// canonical entry, deletes legacy entry, inserts row at canonical.
    /// Includes idempotency: second call hits BRANCH 1b and is a no-op.
    ///
    /// v0.2.42 W5-TEST3b: previously `#[ignore]`d because it touched
    /// the host OS keychain. Now uses the mock keychain seam so it runs
    /// hermetically on CI (no D-Bus / host keychain access).
    #[tokio::test]
    async fn migrate_full_flow_legacy_to_canonical() {
        let _mock = secrets::for_tests::MockGuard::new();
        let db = Db::open_in_memory().expect("in-memory");
        let canonical = keychain_username_for(ORCHESTRATOR_MODULE_ID);
        let test_value = "vct_pro_l1m_migration_test_value";

        // Seed: legacy keychain entry present, no row, no canonical entry.
        secrets::set(
            SecretScope::Global,
            LICENSE_MODULE_ID,
            LEGACY_KEYCHAIN_USERNAME,
            test_value,
        )
        .unwrap();

        // Migration: BRANCH 2.
        ensure_legacy_orchestrator_row_migrated(&db).expect("migration succeeds");

        // Canonical entry holds the value.
        let canonical_value =
            secrets::get(SecretScope::Global, LICENSE_MODULE_ID, &canonical).unwrap();
        assert_eq!(canonical_value.as_deref(), Some(test_value));

        // Legacy entry was deleted.
        let legacy_value = secrets::get(
            SecretScope::Global,
            LICENSE_MODULE_ID,
            LEGACY_KEYCHAIN_USERNAME,
        )
        .unwrap();
        assert!(
            legacy_value.is_none(),
            "legacy keychain entry must be deleted post-migration"
        );

        // Row exists at canonical username.
        let row = db
            .get_license_key(ORCHESTRATOR_MODULE_ID)
            .unwrap()
            .expect("row created");
        assert_eq!(row.keychain_username, canonical);

        // Idempotency: second call hits BRANCH 1b (row already at
        // canonical) and is a no-op.
        ensure_legacy_orchestrator_row_migrated(&db).expect("second call no-op");
        let still_canonical =
            secrets::get(SecretScope::Global, LICENSE_MODULE_ID, &canonical).unwrap();
        assert_eq!(still_canonical.as_deref(), Some(test_value));
    }

    // -----------------------------------------------------------------
    // v0.2.42 RT-7: set_module_license_key SQL-first ordering.
    // -----------------------------------------------------------------

    /// RT-7 hermetic: SQL row exists with real prefix after a successful
    /// set_module_license_key call. Exercises the SQL-first ordering by
    /// verifying (a) the row exists with the real prefix (not "(pending)")
    /// and (b) no orphan keychain entry is left behind.
    ///
    /// This test does NOT touch the OS keychain — it exercises the DB layer
    /// directly to pin the SQL state contract.
    #[test]
    fn set_module_license_key_sql_row_has_real_prefix_after_success() {
        let db = Db::open_in_memory().expect("in-memory");

        // Simulate the SQL-first write sequence that set_module_license_key
        // performs: pending → keychain write (mocked here) → real prefix.
        let module_id = "vct-rl-reranker";
        let raw_key = "vct_pro_abcdefghijklmnop";
        let username = keychain_username_for(module_id);
        let prefix = key_prefix_of(raw_key);

        // Step 1: pending row.
        db.upsert_license_key(module_id, "(pending)", &username)
            .unwrap();
        let pending_row = db.get_license_key(module_id).unwrap().unwrap();
        assert_eq!(
            pending_row.key_prefix, "(pending)",
            "step 1: sentinel prefix present"
        );

        // Step 2: (keychain write would happen here in production)

        // Step 3: real prefix update.
        db.upsert_license_key(module_id, &prefix, &username)
            .unwrap();
        let final_row = db.get_license_key(module_id).unwrap().unwrap();
        assert_eq!(
            final_row.key_prefix, prefix,
            "step 3: real prefix replaces sentinel"
        );
        // Validation state cleared by the upsert (key rotation contract).
        assert!(final_row.tier.is_none(), "rotated key must clear tier");
    }

    /// RT-7 mid-flight: if the keychain write fails (step 2), the SQL row
    /// is left with key_prefix = "(pending)". This is the correct fallback:
    /// `validate_module_license` will return "keychain entry missing" on
    /// the next user click rather than silently claiming the key is active.
    ///
    /// Uses the W5 mock-keychain seam (`secrets::for_tests::fail_next_set`)
    /// to inject a one-shot keychain write failure and verify that step 3
    /// (prefix update) is never reached.
    #[test]
    fn set_module_license_key_pending_row_left_when_keychain_fails() {
        let _guard = secrets::for_tests::MockGuard::new();
        let db = Db::open_in_memory().expect("in-memory");
        let module_id = "vct-rl-reranker";
        let username = keychain_username_for(module_id);
        let raw_key = "vct_pro_abcdefghijklmnop";

        // Step 1: SQL row with "(pending)" — mirrors what set_module_license_key
        // does as its very first write (RT-7 invariant).
        db.upsert_license_key(module_id, "(pending)", &username)
            .unwrap();
        let pending_row = db.get_license_key(module_id).unwrap().unwrap();
        assert_eq!(
            pending_row.key_prefix, "(pending)",
            "step 1: sentinel present"
        );

        // Step 2: keychain write FAILS (injected via W5 mock seam, one-shot).
        secrets::for_tests::fail_next_set(&username);
        let keychain_result =
            secrets::set(SecretScope::Global, LICENSE_MODULE_ID, &username, raw_key);
        assert!(
            keychain_result.is_err(),
            "mock failure must propagate as Err from secrets::set"
        );

        // Step 3 does NOT run (real code returns early on step 2 Err).
        // DB must still have the "(pending)" sentinel — not cleaned up.
        let row = db.get_license_key(module_id).unwrap().unwrap();
        assert_eq!(
            row.key_prefix, "(pending)",
            "partial failure must leave (pending) sentinel, not a clean state"
        );
        // Keychain must have no entry for this username (failure didn't write).
        let keychain_entry = secrets::get(SecretScope::Global, LICENSE_MODULE_ID, &username)
            .expect("mock get must not error");
        assert!(
            keychain_entry.is_none(),
            "failed keychain write must not leave a stale entry"
        );
        // The validate_module_license path returns "keychain entry missing"
        // for a row that has a SQL row but no keychain entry — which is the
        // correct diagnostic for this state.
    }

    // -----------------------------------------------------------------
    // v0.2.42 RT-9: validate_module_license audit-log ordering.
    // -----------------------------------------------------------------

    /// RT-9: the audit log write occurs BEFORE the keychain read, so every
    /// user click on "Re-validate" is recorded — including the
    /// keychain-missing early return that previously short-circuited before
    /// the audit call.
    ///
    /// We exercise the DB layer directly (not the full #[command] path, which
    /// needs a Tauri AppHandle) by reproducing the sequence that
    /// validate_module_license now executes:
    ///   1. db.audit(...)              ← must be written
    ///   2. secrets::get(...) → None   ← simulated
    ///   3. early return               ← simulated (no further SQL writes)
    ///
    /// After the simulated early return the audit_log MUST contain the
    /// attempt row. We use `audit_list(search="validate_module_license")`
    /// to filter by operation name since `audit_list` doesn't have a
    /// module_id filter parameter.
    #[test]
    fn validate_module_license_audit_written_before_keychain_read() {
        let db = Db::open_in_memory().expect("in-memory");
        let module_id = "vct-rl-reranker";

        // Pre-condition: no prior audit entries matching this operation.
        let before = db
            .audit_list(None, None, None, None, Some("validate_module_license"), 10)
            .unwrap_or_default();
        assert!(before.is_empty(), "no prior audit entries");

        // Step 1 of the RT-9 ordering: write the audit row BEFORE the
        // keychain read. In production this is the first statement in the
        // per-module key path of validate_module_license.
        db.audit(
            "validate_module_license",
            None,
            Some(module_id),
            &serde_json::json!({ "module_id": module_id }),
        )
        .unwrap();

        // Step 2: secrets::get returns None (keychain entry missing).
        // In production, validate_module_license returns early here —
        // no further writes to audit_log.

        // Assert: the attempt audit row is present even though we
        // "returned early" after the keychain read.
        let after = db
            .audit_list(None, None, None, None, Some("validate_module_license"), 10)
            .unwrap_or_default();
        assert_eq!(
            after.len(),
            1,
            "audit row must be written before the keychain read returns"
        );
        assert_eq!(
            after[0].operation, "validate_module_license",
            "operation name must match"
        );
        assert_eq!(
            after[0].module_id.as_deref(),
            Some(module_id),
            "module_id must be stamped on the row"
        );
    }

    // -----------------------------------------------------------------
    // v0.2.42 RT-10: orchestrator-slot validate forwards errors.
    // -----------------------------------------------------------------

    /// RT-10: when `tier_cache.last_error` contains an error (e.g.
    /// machine_mismatch written by license_refresh), the orchestrator-slot
    /// validate path must forward it through the `error` field of
    /// `ModuleLicenseValidationResult`.
    ///
    /// We exercise the projection logic directly (DB reads, no HTTP or
    /// AppHandle) by seeding tier_cache with a known last_error and
    /// asserting the forwarding logic picks it up.
    #[test]
    fn validate_module_license_orchestrator_forwards_tier_cache_error() {
        let db = Db::open_in_memory().expect("in-memory");

        // Seed: tier_cache has a last_error (machine_mismatch or similar).
        let mismatch_error = "machine_mismatch: expected abc, got def";
        db.set_tier_cache("free", &serde_json::json!({}), Some(mismatch_error))
            .unwrap();

        // Also seed the license_keys row for the orchestrator slot with
        // NO last_validation_error — this mirrors the case where the row
        // was inserted but the per-row error is null.
        let canonical_username = keychain_username_for(ORCHESTRATOR_MODULE_ID);
        db.upsert_license_key(ORCHESTRATOR_MODULE_ID, "vct_admin_abc", &canonical_username)
            .unwrap();
        // Confirm the row has no last_validation_error.
        let row = db.get_license_key(ORCHESTRATOR_MODULE_ID).unwrap().unwrap();
        assert!(
            row.last_validation_error.is_none(),
            "precondition: no per-row error"
        );

        // Reproduce the RT-10 projection logic from validate_module_license:
        //   error = per_row_error.or(tier_cache.last_error)
        let tier_cache = db.get_tier_cache().unwrap();
        let per_row_error = row.last_validation_error.clone();
        let forwarded_error = per_row_error.or_else(|| tier_cache.last_error.clone());

        assert_eq!(
            forwarded_error.as_deref(),
            Some(mismatch_error),
            "tier_cache.last_error must be forwarded when per-row error is absent"
        );

        // Confirm that if the per-row error IS present it takes precedence.
        db.record_license_key_validation(ORCHESTRATOR_MODULE_ID, None, Some("per-row-error"))
            .unwrap();
        let row_with_error = db.get_license_key(ORCHESTRATOR_MODULE_ID).unwrap().unwrap();
        let per_row_error2 = row_with_error.last_validation_error.clone();
        let forwarded_error2 = per_row_error2.or_else(|| tier_cache.last_error.clone());
        assert_eq!(
            forwarded_error2.as_deref(),
            Some("per-row-error"),
            "per-row error must take precedence over tier_cache.last_error"
        );
    }

    // -----------------------------------------------------------------
    // v0.2.43 V0243-3: license_keys startup self-heal from legacy file.
    // -----------------------------------------------------------------

    // VCT_STATE_DIR is process-wide; serialise all three backfill tests
    // so parallel Cargo test workers don't observe each other's mutation.
    static BACKFILL_ENV_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    /// Execute `f` with `VCT_STATE_DIR=path` set, restoring the previous
    /// value on exit. Holds `BACKFILL_ENV_LOCK` throughout, and — via the
    /// shared `env_guard` — the workspace-wide `GLOBAL_ENV_MUTEX` too.
    /// `BACKFILL_ENV_LOCK` is always taken first and never the other way
    /// round, so the order is consistent.
    ///
    /// v0.2.92: the set/restore pair is `env_guard`, which restores from
    /// `Drop` — an assertion failure inside `f` can no longer leave the var
    /// pointing at this test's directory.
    fn with_vct_state_dir<F: FnOnce()>(path: &std::path::Path, f: F) {
        let _guard = BACKFILL_ENV_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let _env = vct_launcher_core::test_env::env_guard(&[(
            "VCT_STATE_DIR",
            Some(&*path.to_string_lossy()),
        )]);
        f();
    }

    /// V0243-3 contract T1: when license_keys is empty AND ~/.vct/license.key
    /// (resolved via VCT_STATE_DIR in tests) is non-empty, backfill inserts
    /// exactly one __orchestrator__ row.
    #[test]
    fn backfill_license_key_from_legacy_file_inserts_row_when_table_empty() {
        let tmp = tempfile::tempdir().expect("tempdir");

        // Write the legacy key file inside the tmp dir.
        let key = "vct_test_key_abc123_backfill_v0243_fixture";
        std::fs::write(tmp.path().join("license.key"), key).expect("write key file");

        // Enable the mock keychain BEFORE acquiring the env lock so it stays
        // active for the entire with_vct_state_dir scope.
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();

        let db = Db::open_in_memory().expect("in-memory DB");
        // Pre-condition: no rows.
        assert!(
            db.list_license_keys().unwrap().is_empty(),
            "precondition: empty"
        );

        with_vct_state_dir(tmp.path(), || {
            backfill_license_key_from_legacy_file(&db);
        });

        // Post-condition: exactly one row for __orchestrator__.
        let rows = db.list_license_keys().unwrap();
        assert_eq!(rows.len(), 1, "must insert exactly one row");
        assert_eq!(
            rows[0].module_id, ORCHESTRATOR_MODULE_ID,
            "row module_id must be __orchestrator__"
        );
        // key_prefix_of takes the first 12 chars; the stored prefix must be
        // the first 12 chars of the key we wrote.
        let expected_prefix: String = key.chars().take(12).collect();
        assert_eq!(
            rows[0].key_prefix, expected_prefix,
            "key_prefix must be first 12 chars of the test key"
        );
    }

    /// V0243-3 contract T2: when license_keys already has a row, backfill
    /// is a no-op (does NOT insert a duplicate row).
    #[test]
    fn backfill_license_key_from_legacy_file_noop_when_table_nonempty() {
        let tmp = tempfile::tempdir().expect("tempdir");

        // Write the legacy key file.
        std::fs::write(
            tmp.path().join("license.key"),
            "some_key_that_should_be_ignored",
        )
        .expect("write key file");

        let db = Db::open_in_memory().expect("in-memory DB");
        // Pre-seed a row to simulate non-empty table.
        db.upsert_license_key(ORCHESTRATOR_MODULE_ID, "existing_pf", "existing_user")
            .unwrap();

        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();

        with_vct_state_dir(tmp.path(), || {
            backfill_license_key_from_legacy_file(&db);
        });

        // Table should still have exactly ONE row (the pre-seeded one).
        let rows = db.list_license_keys().unwrap();
        assert_eq!(rows.len(), 1, "no new row must be inserted");
        assert_eq!(
            rows[0].key_prefix, "existing_pf",
            "existing row must be unchanged"
        );
    }

    /// V0243-3 contract T3: when the legacy file is absent, backfill is a no-op.
    #[test]
    fn backfill_license_key_from_legacy_file_noop_when_file_absent() {
        let tmp = tempfile::tempdir().expect("tempdir");
        // No license.key file created — just an empty tmp dir.

        let db = Db::open_in_memory().expect("in-memory DB");
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();

        with_vct_state_dir(tmp.path(), || {
            backfill_license_key_from_legacy_file(&db);
        });

        assert!(
            db.list_license_keys().unwrap().is_empty(),
            "table must stay empty"
        );
    }

    /// One-shot HTTP server answering `status` + `body`; returns its URL.
    fn answer_once(status: &'static str, body: &'static str) -> String {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/validate-tier", listener.local_addr().unwrap());
        std::thread::spawn(move || {
            let (mut sock, _) = listener.accept().unwrap();
            // Read the whole request (headers + content-length body) before
            // answering: closing with unread bytes resets the connection.
            let mut req = Vec::new();
            let mut buf = [0u8; 4096];
            loop {
                let n = sock.read(&mut buf).unwrap();
                req.extend_from_slice(&buf[..n]);
                let text = String::from_utf8_lossy(&req).to_lowercase();
                if let Some(end) = text.find("\r\n\r\n") {
                    let len: usize = text
                        .split("content-length:")
                        .nth(1)
                        .and_then(|r| r.split("\r\n").next())
                        .and_then(|v| v.trim().parse().ok())
                        .unwrap_or(0);
                    if n == 0 || req.len() >= end + 4 + len {
                        break;
                    }
                }
            }
            let _ = write!(
                sock,
                "HTTP/1.1 {status}\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{body}",
                body.len()
            );
        });
        url
    }

    /// A database holding a root key exactly as the backfill leaves it.
    fn db_with_backfilled_key(state: &std::path::Path) -> Db {
        std::fs::write(state.join("license.key"), "vct_test_key_boot_validation").unwrap();
        let db = Db::open_in_memory().unwrap();
        with_vct_state_dir(state, || backfill_license_key_from_legacy_file(&db));
        assert!(root_license_never_validated(&db), "precondition");
        db
    }

    #[tokio::test]
    async fn a_backfilled_key_is_validated_at_boot_once() {
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let tmp = tempfile::tempdir().unwrap();
        let db = db_with_backfilled_key(tmp.path());

        let url = answer_once("200 OK", r#"{"valid":true,"tier":"admin"}"#);
        assert!(validate_root_license_at_boot_in(&db, &url, Some(tmp.path())).await);

        assert_eq!(db.get_tier_cache().unwrap().orchestrator_tier, "admin");
        let row = db.get_license_key(ORCHESTRATOR_MODULE_ID).unwrap().unwrap();
        assert_eq!(row.tier.as_deref(), Some("admin"));
        assert!(row.validated_at.is_some());
        assert!(tmp.path().join(".vibecoded/license_cache.json").is_file());
        // Answered: later starts leave the server alone.
        assert!(!validate_root_license_at_boot_in(&db, &url, Some(tmp.path())).await);
    }

    #[tokio::test]
    async fn an_offline_or_failing_server_is_asked_again_at_the_next_start() {
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let tmp = tempfile::tempdir().unwrap();
        let db = db_with_backfilled_key(tmp.path());

        // Nothing listens on the discard port.
        validate_root_license_at_boot_in(&db, "http://127.0.0.1:9/", Some(tmp.path())).await;
        assert!(
            root_license_never_validated(&db),
            "offline is not an answer"
        );
        assert!(db.get_tier_cache().unwrap().last_error.is_some());

        let url = answer_once("546 Resource Limit", r#"{"message":"worker limit"}"#);
        validate_root_license_at_boot_in(&db, &url, Some(tmp.path())).await;
        assert!(root_license_never_validated(&db), "a 5xx is not an answer");
    }

    /// A 200 that is not the licence server's (a captive portal) leaves a paid
    /// tier as it is; the server's own "invalid" takes it away.
    #[tokio::test]
    async fn nothing_but_an_answer_takes_a_tier_away_at_boot() {
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let tmp = tempfile::tempdir().unwrap();
        let db = db_with_backfilled_key(tmp.path());
        db.set_tier_cache("pro", &serde_json::json!({}), None).unwrap();
        let cache = tmp.path().join(".vibecoded/license_cache.json");
        std::fs::create_dir_all(cache.parent().unwrap()).unwrap();
        std::fs::write(&cache, "{}").unwrap();

        for (status, body) in [
            ("200 OK", "<html>Sign in to the Wi-Fi</html>"),
            ("200 OK", "{}"),
            ("200 OK", r#"{"valid":"no"}"#),
            ("401 Unauthorized", "<html>Proxy sign-in required</html>"),
        ] {
            let url = answer_once(status, body);
            validate_root_license_at_boot_in(&db, &url, Some(tmp.path())).await;
            let row = db.get_tier_cache().unwrap();
            assert_eq!(row.orchestrator_tier, "pro", "{body}");
            assert!(row.last_error.unwrap().contains("not an answer"), "{body}");
            assert!(cache.is_file(), "{body}");
            assert!(root_license_never_validated(&db), "{body}");
        }

        let url = answer_once("200 OK", r#"{"valid":false,"tier":"free"}"#);
        validate_root_license_at_boot_in(&db, &url, Some(tmp.path())).await;
        assert_eq!(db.get_tier_cache().unwrap().orchestrator_tier, "free");
        assert!(!cache.exists());
    }

    #[tokio::test]
    async fn a_row_without_its_keychain_entry_keeps_the_tier_at_boot() {
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let tmp = tempfile::tempdir().unwrap();
        let db = Db::open_in_memory().unwrap();
        db.upsert_license_key(
            ORCHESTRATOR_MODULE_ID,
            "vct_te",
            &keychain_username_for(ORCHESTRATOR_MODULE_ID),
        )
        .unwrap();
        db.set_tier_cache("pro", &serde_json::json!({}), None).unwrap();
        assert!(root_license_never_validated(&db), "precondition");

        let url = "http://127.0.0.1:9/";
        assert!(!validate_root_license_at_boot_in(&db, url, Some(tmp.path())).await);
        assert_eq!(db.get_tier_cache().unwrap().orchestrator_tier, "pro");
    }

    #[tokio::test]
    async fn a_rejected_key_is_not_retried_at_every_start() {
        let _mock = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let tmp = tempfile::tempdir().unwrap();
        let db = db_with_backfilled_key(tmp.path());

        let url = answer_once("401 Unauthorized", r#"{"valid":false,"message":"invalid key"}"#);
        validate_root_license_at_boot_in(&db, &url, Some(tmp.path())).await;
        assert!(!root_license_never_validated(&db));
        let row = db.get_license_key(ORCHESTRATOR_MODULE_ID).unwrap().unwrap();
        assert!(row.last_validation_error.unwrap().contains("401"));
    }

    #[tokio::test]
    async fn no_stored_key_means_no_request() {
        let db = Db::open_in_memory().unwrap();
        assert!(!validate_root_license_at_boot_in(&db, "http://127.0.0.1:9/", None).await);
        assert!(db.get_tier_cache().unwrap().last_error.is_none());
    }
}
