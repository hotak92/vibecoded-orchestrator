//! Version parsing + on-disk install-path status helpers.
//!
//! Verbatim extraction (v0.2.77 Part 7d) of the version readers
//! (`read_source_version`, `read_manifest_version`, `read_min_upgradable_from`,
//! `read_on_disk_binary_version`, `read_on_disk_hub_version`), the semver
//! comparators (`parse_version_tuple`, `version_is_below_floor`,
//! `update_requires_hard_cut`), and the launcher dist-slot resolvers
//! (`launcher_dist_subdir`, `launcher_binary_filename`) that previously lived
//! inline in `installer.rs`. Behaviour is unchanged; the facade re-exports
//! every symbol so call-sites + the `installer::tests` module resolve them via
//! `super::*`.
//!
//! CROSS-LANGUAGE PARITY: the dist-subdir literals + POSIX resolver here are
//! scanned by `tests/test_launcher_dist_subdir_parity.py`, which globs the
//! installer submodule set so the parity check follows the code.

use std::path::Path;

/// Read source version from `<install_path>/vct-module.json::version`.
/// Used by `check_for_updates` to compute `install_stale`. Returns
/// `None` if the file is missing or doesn't have a usable version field.
pub(crate) fn read_source_version(install_path: &Path) -> Option<String> {
    let vct_module = install_path.join("vct-module.json");
    if let Ok(txt) = std::fs::read_to_string(&vct_module) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&txt) {
            if let Some(s) = val.get("version").and_then(|v| v.as_str()) {
                if !s.is_empty() {
                    return Some(s.to_string());
                }
            }
        }
    }
    None
}

/// Read `state/install-manifest.json::version`. Returns `None` if the
/// manifest doesn't exist (fresh install never completed) or doesn't
/// contain a non-empty version string.
pub(crate) fn read_manifest_version(install_path: &Path) -> Option<String> {
    let manifest = install_path.join("state").join("install-manifest.json");
    if let Ok(txt) = std::fs::read_to_string(&manifest) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&txt) {
            if let Some(s) = val.get("version").and_then(|v| v.as_str()) {
                if !s.is_empty() {
                    return Some(s.to_string());
                }
            }
        }
    }
    None
}

/// Read a boolean flag from `state/install-manifest.json`. Absent file, absent
/// key, or a non-boolean value all read as `false`.
///
/// v0.2.95 WP-1 — the reader for `post_source_only`, which the (v0.2.100:
/// retired) Rust manifest writer set whenever a launcher path advanced the
/// source tree WITHOUT running install.py; a manifest from a launcher ≤ 0.2.99
/// may still carry it (see `manifest.rs`, "Bug G … RETIRED"). Conservative in the direction that
/// matters: an unreadable manifest must not fabricate a stale-install badge,
/// because the badge's action is a multi-minute `install.py --update`.
pub(crate) fn install_manifest_flag(install_path: &Path, key: &str) -> bool {
    let manifest = install_path.join("state").join("install-manifest.json");
    let Ok(txt) = std::fs::read_to_string(&manifest) else {
        return false;
    };
    let Ok(val) = serde_json::from_str::<serde_json::Value>(&txt) else {
        return false;
    };
    val.get(key).and_then(|v| v.as_bool()).unwrap_or(false)
}

/// v0.2.106: does the install root's deferral ledger carry the
/// `update_install_phase_failed` row — i.e. did the last launcher-driven
/// `install.py --update` fail (or fail to spawn) AFTER the git operation had
/// already advanced the source?
///
/// That row is the ONE record of a half-finished update
/// (`installer::handle_install_phase_exit` writes it; a successful install.py
/// run settles it). Its registry row declares `emit_surfaces = [..,
/// "gui_badge"]`, but until v0.2.106 nothing on the badge side read it: when
/// the update had not moved the version string (a mid-release commit, a binary
/// refresh), `source_version == installed_version`, git reported 0 commits
/// behind, and the badge said "up to date" over a partly-installed tree. This
/// reader is the missing `gui_badge` consumer; `check_for_updates` folds it into
/// `install_stale` so the badge offers the install-only finish (`ApplyOnly`).
///
/// Read from the JSON sidecar through the ONE ledger reader
/// (`crate::deferral_ledger::read_ledger`); an absent or unreadable ledger is `false`
/// (no evidence; the version comparison still applies).
pub(crate) fn install_phase_failed_recorded(install_path: &Path) -> bool {
    let view = crate::deferral_ledger::read_ledger(
        crate::deferral_ledger::LedgerScope::OrchestratorRoot,
        "orchestrator",
        install_path,
    );
    view.entries
        .iter()
        .any(|e| e.condition_id == super::UPDATE_INSTALL_PHASE_FAILED_CID)
}

/// v0.2.60 (Piece 5): read `vct-module.json::min_upgradable_from` — the
/// oldest installed version this release can update IN-PLACE from. Below
/// this floor, the update routes to the guided hard-cut instead of an
/// in-place pull. Returns `None` when the field is absent (older manifests)
/// or empty — callers treat `None` as "no floor declared → never hard-cut".
pub(crate) fn read_min_upgradable_from(install_path: &Path) -> Option<String> {
    let vct_module = install_path.join("vct-module.json");
    let txt = std::fs::read_to_string(&vct_module).ok()?;
    let val = serde_json::from_str::<serde_json::Value>(&txt).ok()?;
    let s = val.get("min_upgradable_from").and_then(|v| v.as_str())?;
    if s.is_empty() {
        None
    } else {
        Some(s.to_string())
    }
}

/// Parse a `major.minor.patch` version string into a comparable tuple.
/// The orchestrator uses plain numeric `0.2.x` versions (no pre-release /
/// build metadata — see `bump-version.sh`), so a 3-int tuple is sufficient.
/// Missing components default to 0; non-numeric components make the parse
/// fail (returns `None`) so a malformed version can never be silently
/// treated as `0.0.0` and wrongly trip the floor.
///
/// v0.2.100 WP-01: the ONE version comparator is
/// `vct_launcher_core::version` (strict `X.Y.Z`, owner ruling Q7). This
/// parser is the documented exception, kept for the hard-cut FLOOR gate
/// only: its `Option` contract is the gate's fail-safe (any `None` → "not
/// below the floor" → the in-place update runs and surfaces its own
/// errors), and its lenient trimming / missing-component defaults are
/// pinned by `installer.rs` tests outside this module. It never tolerates a
/// suffix or a fourth number (`0.2.x`, `0.2.60-rc1`, `0.2.60.1` → `None`),
/// so it cannot rank a string the SSOT rejects as a suffixed release.
pub(crate) fn parse_version_tuple(v: &str) -> Option<(u64, u64, u64)> {
    let v = v.trim().trim_start_matches('v');
    let mut parts = v.split('.');
    let major = parts.next()?.parse::<u64>().ok()?;
    // minor/patch default to 0 when absent (e.g. "1" → (1,0,0)), but a
    // PRESENT-but-non-numeric component is a hard failure.
    let minor = match parts.next() {
        Some(s) => s.parse::<u64>().ok()?,
        None => 0,
    };
    let patch = match parts.next() {
        Some(s) => s.parse::<u64>().ok()?,
        None => 0,
    };
    // v0.2.100: a fourth number is not a version (owner ruling Q7) — it used
    // to be silently dropped, so `0.2.60.1` read as `0.2.60`.
    if parts.next().is_some() {
        return None;
    }
    Some((major, minor, patch))
}

/// True iff `installed` is strictly below the `floor` version (= an in-place
/// update is NOT supported and the hard-cut path applies). Fail-SAFE: if
/// either version can't be parsed, returns `false` (never force a
/// destructive hard-cut on a parse ambiguity — prefer the in-place attempt,
/// which surfaces its own errors).
pub(crate) fn version_is_below_floor(installed: &str, floor: &str) -> bool {
    match (parse_version_tuple(installed), parse_version_tuple(floor)) {
        (Some(i), Some(f)) => i < f,
        _ => false,
    }
}

/// v0.2.60 (Piece 5): decide whether an update from the installed version
/// must take the guided hard-cut path (installed < the source manifest's
/// `min_upgradable_from`) rather than an in-place pull.
///
/// INERT in v0.2.60: the shipped floor is `"0.0.0"` (vct-module.json), and
/// no real install is below `0.0.0`, so this ALWAYS returns false today.
/// v0.3.0 raises the floor to declare the first real hard-cut boundary;
/// only then does this gate ever open. Returns false when no floor is
/// declared or the installed version is unknown (fresh install → there's
/// nothing to upgrade-from, the normal install path runs).
pub(crate) fn update_requires_hard_cut(install_path: &Path) -> bool {
    let Some(floor) = read_min_upgradable_from(install_path) else {
        return false; // no floor declared → never hard-cut
    };
    let Some(installed) = read_manifest_version(install_path) else {
        return false; // never completed an install here → normal install path
    };
    version_is_below_floor(&installed, &floor)
}

/// Read the on-disk binary version from
/// `launcher/dist/<arch>/<launcher-binary>.metadata.json::launcher_version`.
/// The arch subdir is selected via `launcher_dist_subdir()` and the
/// binary filename via `launcher_binary_filename()` — both mirror the
/// `commands::restart::launcher_binary_relative_path` pattern. On
/// Windows the sidecar is `vct-launcher.exe.metadata.json` (with `.exe.`
/// infix) because `scripts/build-bundled-launcher.sh` stages it as
/// `${DEST}.metadata.json` where `$DEST` already carries the `.exe`
/// extension. v0.2.45 V45-H fixed a hardcoded path that only resolved
/// on Linux/macOS — on Windows the lookup returned `None`, which made
/// V45-B's `wait_for_binary_refresh` always time out after 5 minutes
/// (FINDING C1 of the v0.2.45 pre-tag review).
pub(crate) fn read_on_disk_binary_version(install_path: &Path) -> Option<String> {
    let subdir = launcher_dist_subdir();
    let binary = launcher_binary_filename();
    let meta_path = install_path
        .join("launcher")
        .join("dist")
        .join(subdir)
        .join(format!("{}.metadata.json", binary));
    if let Ok(txt) = std::fs::read_to_string(&meta_path) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&txt) {
            if let Some(s) = val.get("launcher_version").and_then(|v| v.as_str()) {
                if !s.is_empty() {
                    return Some(s.to_string());
                }
            }
        }
    }
    None
}

/// v0.2.55 (hub-freshness gap): read the on-disk vct-hub binary version
/// from its dist sidecar `launcher/dist/<subdir>/vct-hub[.exe].metadata.json`.
/// The hub metadata uses the SAME `launcher_version` field as the launcher
/// sidecar (verified: scripts/build-bundled-launcher.sh writes one schema
/// for all three binaries). Returns None when the sidecar is absent (older
/// installs that predate hub metadata) — the update pipeline's binary check
/// (`update_run::decide_binary_refresh`) treats an absent hub sidecar as
/// "never blocks", so a missing sidecar cannot hold an update back.
pub(crate) fn read_on_disk_hub_version(install_path: &Path) -> Option<String> {
    let subdir = launcher_dist_subdir();
    // Hub dist filename mirrors the launcher's `.exe` suffix rule on
    // Windows (build-bundled-launcher.sh's `${DEST}.metadata.json` includes
    // the extension). vct-hub on POSIX, vct-hub.exe on Windows.
    #[cfg(target_os = "windows")]
    let hub_name = "vct-hub.exe";
    #[cfg(not(target_os = "windows"))]
    let hub_name = "vct-hub";
    let meta_path = install_path
        .join("launcher")
        .join("dist")
        .join(subdir)
        .join(format!("{}.metadata.json", hub_name));
    if let Ok(txt) = std::fs::read_to_string(&meta_path) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&txt) {
            if let Some(s) = val.get("launcher_version").and_then(|v| v.as_str()) {
                if !s.is_empty() {
                    return Some(s.to_string());
                }
            }
        }
    }
    None
}

/// Compile-time per-OS launcher dist subdirectory. Mirror of
/// `install.py::_launcher_binary_relative_path` and the analogous
/// helper in `commands::restart` — kept here to avoid a cross-module
/// dependency from installer.rs into restart.rs.
pub(crate) fn launcher_dist_subdir() -> &'static str {
    #[cfg(target_os = "windows")]
    {
        "windows-x64"
    }
    // v0.2.54 Track C (Intel-Mac fix): Apple Silicon and Intel Macs use
    // different dist slots. Git carries `macos-arm64` only; an Intel Mac's
    // binaries come from the release's -macos-x64.zip or a local build and
    // live in `macos-x64/` — hardcoding arm64 made the launcher read/write
    // the wrong slot on x86_64 hosts. Compile-time arch is correct here:
    // the binary executes on the arch it was built for (Rosetta-translated
    // x86_64 builds correctly resolve macos-x64, matching where their own
    // build artifacts land).
    #[cfg(all(target_os = "macos", target_arch = "x86_64"))]
    {
        "macos-x64"
    }
    #[cfg(all(target_os = "macos", not(target_arch = "x86_64")))]
    {
        "macos-arm64"
    }
    #[cfg(all(not(target_os = "windows"), not(target_os = "macos")))]
    {
        "linux-x64"
    }
}

/// Compile-time per-OS launcher binary filename. Mirror of
/// `commands::restart::launcher_binary_relative_path` (which returns the
/// `(subdir, filename)` pair as a tuple); duplicated here so paths in
/// installer.rs don't have to hardcode `vct-launcher.metadata.json` and
/// silently break on Windows where the actual on-disk sidecar is
/// `vct-launcher.exe.metadata.json` (because `${DEST}.metadata.json` in
/// `scripts/build-bundled-launcher.sh` includes the `.exe` extension).
/// Added in v0.2.45 V45-H — keep in lock-step with the restart helper.
pub(crate) fn launcher_binary_filename() -> &'static str {
    #[cfg(target_os = "windows")]
    {
        "vct-launcher.exe"
    }
    #[cfg(not(target_os = "windows"))]
    {
        "vct-launcher"
    }
}

#[cfg(test)]
mod v02100_floor_parser_tests {
    use super::*;

    /// v0.2.100 WP-01: the floor parser's `Option` contract rejects every
    /// suffixed / four-part row of the shared case table, so the hard-cut
    /// gate can never rank a version the SSOT refuses.
    #[test]
    fn floor_parser_rejects_suffixes_and_a_fourth_number() {
        for bad in ["0.2.100-rc1", "0.2.100.dev0", "0.2.100.1", "abc", ""] {
            assert_eq!(parse_version_tuple(bad), None, "{bad:?}");
        }
        assert!(
            !version_is_below_floor("0.2.60.1", "0.2.61"),
            "unparseable → never below"
        );
        assert!(
            version_is_below_floor("0.2.99", "0.2.100"),
            "leave-alone: ordered numerically"
        );
    }
}
