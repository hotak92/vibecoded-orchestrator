// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The local model files guard of the storage commands (v0.2.111 P8).
//!
//! Every storage write and every migration in [`super::storage_ux`] asks
//! `vco_lib` ONCE where the local model server's `/models` comes from
//! (`provision_wire models-mount`, rule A) and refuses anything that would
//! repurpose or overlap it:
//!
//! - a volume NAME equal to the real `/models` volume (an alias value, a
//!   migration source or target);
//! - an alias KEY equal to the compose key `/models` is mounted from (an
//!   alias under that key would re-point `/models` itself);
//! - a host folder that is the models directory, lies inside it, or
//!   contains it. That comparison is Python's
//!   (`provision_wire.host_path_overlap`): symlinks resolved in the kernel's
//!   order, the host's case rule. The same rule guards install's storage
//!   fallback and `vco_lib.compose_env`'s data-knob projection.
//!
//! The guard answers for `/models` AS INSTALLED (`--as-installed`: the knob
//! install states, default `<vct root>/local-models`), so a choice made
//! before install has run cannot land inside the directory install is about
//! to mount. Install's storage step and the onboarding wizard run before the
//! venv exists, so the interpreter is the venv's when there is one, else the
//! interpreter running install ([`models_python`]): the host-directory
//! answer needs only the standard library.
//!
//! Split out of `storage_ux.rs` (past 5,000 lines) — the commands stay there.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use super::storage_ux::{LOCAL_MODELS_VOLUME_NAME, LOGICAL_SERVICES};

/// The compose volume KEY `/models` is mounted from when
/// `VCT_LOCAL_MODELS_SOURCE` is unset. MUST MATCH
/// `vco_lib.local_model_server.provision_wire.LOCAL_MODELS_VOLUME_KEY`
/// (pinned with the volume name by
/// `storage_ux::tests::local_models_volume_name_matches_compose_and_python`).
pub(crate) const LOCAL_MODELS_VOLUME_KEY: &str = "local_models";

/// Where `/models` comes from.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum LocalModelsLocation {
    /// A host directory (`VCT_LOCAL_MODELS_SOURCE`, default
    /// `~/.vct/local-models`): every installed machine.
    HostDir(PathBuf),
    /// A container volume: `key` is the compose volume key the knob names,
    /// `name` the real volume it resolves to (what the runtime lists) — the
    /// stand-in `local_models` → `vco_local_models_data` until install has
    /// pointed `/models` at a host directory.
    Volume { key: String, name: String },
}

impl LocalModelsLocation {
    /// The compose stand-in (`local_models` → `vco_local_models_data`).
    pub(crate) fn stand_in() -> Self {
        LocalModelsLocation::Volume {
            key: LOCAL_MODELS_VOLUME_KEY.to_string(),
            name: LOCAL_MODELS_VOLUME_NAME.to_string(),
        }
    }
}

/// One `vco_lib` answer: the location, and the refusal (empty when clear)
/// for every host folder the caller asked about.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct ModelsGuard {
    pub(crate) location: LocalModelsLocation,
    checks: BTreeMap<String, String>,
}

impl ModelsGuard {
    #[cfg(test)]
    pub(crate) fn new(location: LocalModelsLocation, checks: BTreeMap<String, String>) -> Self {
        ModelsGuard { location, checks }
    }

    /// The stand-in mount with every folder of `checks` clear — the answer
    /// for a caller that asks about no host folder and no volume name the
    /// stand-in does not cover, and the unit-test default.
    pub(crate) fn stand_in(checks: &[String]) -> Self {
        ModelsGuard {
            location: LocalModelsLocation::stand_in(),
            checks: checks.iter().map(|c| (c.clone(), String::new())).collect(),
        }
    }

    /// Is `name` the real `/models` volume? The fixed stand-in stays
    /// protected even when an install now uses a host directory.
    pub(crate) fn is_models_volume(&self, name: &str) -> bool {
        let name = name.trim();
        name == LOCAL_MODELS_VOLUME_NAME
            || matches!(&self.location, LocalModelsLocation::Volume { name: n, .. } if n == name)
    }

    /// Is `key` the compose volume key `/models` is mounted from?
    pub(crate) fn is_models_volume_key(&self, key: &str) -> bool {
        let key = key.trim();
        key == LOCAL_MODELS_VOLUME_KEY
            || matches!(&self.location, LocalModelsLocation::Volume { key: k, .. } if k == key)
    }

    /// Refuse `name` as a service's storage when it is the `/models` volume.
    pub(crate) fn refuse_volume(&self, name: &str, what: &str) -> Result<(), String> {
        if self.is_models_volume(name) {
            return Err(format!(
                "{what}: {} holds the local model server's re-obtainable model files, \
                 not a service's data, so it cannot be used as a service's storage. \
                 Pick another volume (or clear that alias).",
                name.trim()
            ));
        }
        Ok(())
    }

    /// Refuse an external alias `key → name`: its volume may not be the
    /// `/models` volume, and its key may not be the key `/models` is mounted
    /// from (the alias would re-point `/models` itself).
    pub(crate) fn refuse_alias(&self, key: &str, name: &str) -> Result<(), String> {
        let what = format!("external alias for {key:?}");
        self.refuse_volume(name, &what)?;
        if self.is_models_volume_key(key) {
            return Err(format!(
                "{what}: {key:?} is the compose volume the local model server's /models \
                 is mounted from, so an alias under it would re-point the model files. \
                 Clear that alias."
            ));
        }
        Ok(())
    }

    /// Refuse the host folder `path` when `vco_lib` found it overlapping the
    /// models directory. A folder this guard was not asked about is refused
    /// too: an unchecked path is never treated as clear.
    pub(crate) fn refuse_path(&self, path: &str, what: &str) -> Result<(), String> {
        match self.checks.get(path) {
            Some(refusal) if refusal.is_empty() => Ok(()),
            Some(refusal) => Err(format!("{what}: {refusal}")),
            None => Err(format!(
                "{what} {path} was not checked against the local model files location, \
                 so it is refused (a launcher defect: please report it)"
            )),
        }
    }

    /// Refuse a ROOT whose `<root>/<service>` folders become the services'
    /// data folders (a bind root, a custom volume location, a move target):
    /// each of them, in both directions.
    pub(crate) fn refuse_root(&self, root: &Path, what: &str) -> Result<(), String> {
        for (service, dir) in root_service_dirs(root) {
            self.refuse_path(&dir, &format!("{what} ({service} folder)"))?;
        }
        Ok(())
    }
}

/// The `<root>/<service>` folders a root-style input turns into service data
/// folders, as the strings the guard is asked about.
pub(crate) fn root_service_dirs(root: &Path) -> Vec<(&'static str, String)> {
    LOGICAL_SERVICES
        .iter()
        .map(|service| (*service, root.join(service).display().to_string()))
        .collect()
}

/// Read the `vco_lib` reply (`provision_wire models-mount --json`).
pub(crate) fn parse_models_reply(reply: &serde_json::Value) -> Result<ModelsGuard, String> {
    let field = |key: &str| {
        reply
            .get(key)
            .and_then(serde_json::Value::as_str)
            .map(str::trim)
            .filter(|v| !v.is_empty())
            .map(str::to_string)
    };
    let location = match field("kind").as_deref() {
        Some("bind") => field("path")
            .map(|p| LocalModelsLocation::HostDir(PathBuf::from(p)))
            .ok_or_else(|| format!("local model files location: a bind with no path: {reply}"))?,
        Some("volume") => match (field("volume_key"), field("volume")) {
            (Some(key), Some(name)) => LocalModelsLocation::Volume { key, name },
            _ => {
                return Err(format!(
                    "local model files location: a volume without its key and name: {reply}"
                ))
            }
        },
        _ => {
            return Err(format!(
                "local model files location: unreadable reply {reply}"
            ))
        }
    };
    let mut checks = BTreeMap::new();
    if let Some(rows) = reply.get("checks") {
        let rows = rows
            .as_array()
            .ok_or_else(|| format!("local model files location: unreadable checks {reply}"))?;
        for row in rows {
            let path = row.get("path").and_then(serde_json::Value::as_str);
            let refusal = row.get("refusal").and_then(serde_json::Value::as_str);
            match (path, refusal) {
                (Some(path), Some(refusal)) => {
                    checks.insert(path.to_string(), refusal.to_string());
                }
                _ => {
                    return Err(format!(
                        "local model files location: unreadable check {row}"
                    ))
                }
            }
        }
    }
    Ok(ModelsGuard { location, checks })
}

// ---------------------------------------------------------------------------
// Which interpreter, which install root
// ---------------------------------------------------------------------------

#[cfg(test)]
thread_local! {
    static NO_VENV_FOR_TESTS: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    static STORAGE_ROOT_FOR_TESTS: std::cell::RefCell<Option<PathBuf>> =
        const { std::cell::RefCell::new(None) };
}

/// The venv interpreter (`vco_lib_bridge::vco_lib_python`), or why there is
/// none.
fn venv_python() -> Result<PathBuf, String> {
    #[cfg(test)]
    if NO_VENV_FOR_TESTS.with(std::cell::Cell::get) {
        return Err("no Python interpreter with vco_lib found (no venv yet)".to_string());
    }
    crate::services::vco_lib_bridge::vco_lib_python()
}

/// The pure choice: the venv's interpreter when there is one, else the
/// interpreter running install (`bootstrap`), else the venv error.
fn pick_models_python(
    venv: Result<PathBuf, String>,
    bootstrap: Option<&Path>,
) -> Result<PathBuf, String> {
    match venv {
        Ok(python) => Ok(python),
        Err(why) => bootstrap.map(Path::to_path_buf).ok_or_else(|| {
            format!("{why}; and no install interpreter was given to run vco_lib with")
        }),
    }
}

/// The interpreter that asks `vco_lib` (see the module doc).
pub(crate) fn models_python(bootstrap: Option<&Path>) -> Result<PathBuf, String> {
    pick_models_python(venv_python(), bootstrap)
}

/// The interpreter install runs under, for a launcher command that can run
/// BEFORE install has created the venv (the onboarding wizard's Volume
/// location step): asked only when there is no venv, with the same probe the
/// wizard starts install with (`installer::detect_python`).
pub(crate) async fn install_time_python() -> Option<PathBuf> {
    if venv_python().is_ok() {
        return None;
    }
    let (found, _version, command) = super::installer::detect_python().await;
    if !found || command.is_empty() {
        return None;
    }
    let candidate = PathBuf::from(&command);
    if candidate.is_absolute() {
        return Some(candidate);
    }
    vct_launcher_core::paths::which_on_path(&command).or(Some(candidate))
}

/// The orchestrator checkout every storage command works in (its
/// `infrastructure/` holds the compose override and `.env`).
pub(crate) fn storage_root() -> Result<PathBuf, String> {
    #[cfg(test)]
    if let Some(root) = STORAGE_ROOT_FOR_TESTS.with(|slot| slot.borrow().clone()) {
        return Ok(root);
    }
    super::installer::find_local_repo_root()
}

/// Ask `vco_lib` about `/models` AS INSTALLED and about each folder of
/// `checks`. Unit tests that did not point [`storage_root`] at a temp
/// install get the stand-in answer (no developer checkout is read).
pub(crate) fn storage_models_guard_blocking(
    checks: &[String],
    bootstrap: Option<&Path>,
) -> Result<ModelsGuard, String> {
    #[cfg(test)]
    if STORAGE_ROOT_FOR_TESTS.with(|slot| slot.borrow().is_none()) {
        return Ok(ModelsGuard::stand_in(checks));
    }
    let root = storage_root()?;
    let python = models_python(bootstrap)?;
    resolve_models_guard(&root, &python, true, checks)
}

/// [`storage_models_guard_blocking`] for the async commands: the root and the
/// interpreter are decided on the calling thread, the child runs on a
/// blocking one.
pub(crate) async fn storage_models_guard(
    checks: Vec<String>,
    bootstrap: Option<PathBuf>,
) -> Result<ModelsGuard, String> {
    #[cfg(test)]
    if STORAGE_ROOT_FOR_TESTS.with(|slot| slot.borrow().is_none()) {
        return Ok(ModelsGuard::stand_in(&checks));
    }
    let root = storage_root()?;
    let python = models_python(bootstrap.as_deref())?;
    tokio::task::spawn_blocking(move || resolve_models_guard(&root, &python, true, &checks))
        .await
        .map_err(|e| format!("local model files location: {e}"))?
}

/// Where `/models` comes from NOW (not as installed) — what Preferences →
/// Volume location shows.
pub(crate) async fn current_models_location(
    install_root: &Path,
) -> Result<LocalModelsLocation, String> {
    let root = install_root.to_path_buf();
    let python = models_python(None)?;
    tokio::task::spawn_blocking(move || resolve_models_guard(&root, &python, false, &[]))
        .await
        .map_err(|e| format!("local model files location: {e}"))?
        .map(|guard| guard.location)
}

fn resolve_models_guard(
    root: &Path,
    python: &Path,
    as_installed: bool,
    checks: &[String],
) -> Result<ModelsGuard, String> {
    let reply =
        crate::services::vco_lib_bridge::local_models_mount(root, python, as_installed, checks)?;
    parse_models_reply(&reply)
}

// ---------------------------------------------------------------------------
// Test seams
// ---------------------------------------------------------------------------

/// Run `f` with [`storage_root`] = `root` on this thread (restored even when
/// `f` panics): the storage commands then write that root's override and ask
/// the REAL `vco_lib` resolver about its `infrastructure/`.
#[cfg(test)]
pub(crate) fn with_storage_root_for_tests<T>(root: &Path, f: impl FnOnce() -> T) -> T {
    struct Restore(Option<PathBuf>);
    impl Drop for Restore {
        fn drop(&mut self) {
            let previous = self.0.take();
            STORAGE_ROOT_FOR_TESTS.with(|slot| {
                slot.replace(previous);
            });
        }
    }
    let previous = STORAGE_ROOT_FOR_TESTS.with(|slot| slot.replace(Some(root.to_path_buf())));
    let _restore = Restore(previous);
    f()
}

/// [`with_storage_root_for_tests`] as a guard value, for a test that cannot
/// wrap its body in a closure: the override lasts until it is dropped.
#[cfg(test)]
pub(crate) struct RootForTests(Option<PathBuf>);

#[cfg(test)]
impl RootForTests {
    pub(crate) fn set(root: &Path) -> Self {
        RootForTests(STORAGE_ROOT_FOR_TESTS.with(|slot| slot.replace(Some(root.to_path_buf()))))
    }
}

#[cfg(test)]
impl Drop for RootForTests {
    fn drop(&mut self) {
        let previous = self.0.take();
        STORAGE_ROOT_FOR_TESTS.with(|slot| {
            slot.replace(previous);
        });
    }
}

/// Run `f` as on a machine whose venv does not exist yet (install's storage
/// step and the onboarding wizard run then).
#[cfg(test)]
pub(crate) fn with_no_venv_for_tests<T>(f: impl FnOnce() -> T) -> T {
    struct Restore(bool, bool);
    impl Drop for Restore {
        fn drop(&mut self) {
            NO_VENV_FOR_TESTS.with(|slot| slot.set(self.0));
            crate::services::vco_lib_bridge::set_no_venv_for_tests(self.1);
        }
    }
    let previous = NO_VENV_FOR_TESTS.with(|slot| slot.replace(true));
    let previous_bridge = crate::services::vco_lib_bridge::set_no_venv_for_tests(true);
    let _restore = Restore(previous, previous_bridge);
    f()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn the_venv_interpreter_wins_and_install_s_is_used_only_without_one() {
        let venv = PathBuf::from("/opt/vco/.venv/bin/python");
        let install = PathBuf::from("/usr/bin/python3");
        assert_eq!(
            pick_models_python(Ok(venv.clone()), Some(&install)),
            Ok(venv)
        );
        assert_eq!(
            pick_models_python(Err("no venv".into()), Some(&install)),
            Ok(install)
        );
        let err = pick_models_python(Err("no venv".into()), None).unwrap_err();
        assert!(err.contains("no venv"), "{err}");
    }

    #[test]
    fn the_reply_is_read_strictly() {
        let guard = parse_models_reply(&json!({
            "ok": true, "kind": "bind", "path": "/m",
            "checks": [{"path": "/m/x", "relation": "inside", "refusal": "/m/x lies inside"},
                       {"path": "/y", "relation": "", "refusal": ""}]
        }))
        .unwrap();
        assert_eq!(guard.location, LocalModelsLocation::HostDir("/m".into()));
        assert!(guard.refuse_path("/m/x", "bind path").is_err());
        assert_eq!(guard.refuse_path("/y", "bind path"), Ok(()));
        let unchecked = guard.refuse_path("/z", "bind path").unwrap_err();
        assert!(unchecked.contains("not checked"), "{unchecked}");

        let guard = parse_models_reply(&json!({
            "ok": true, "kind": "volume", "volume_key": "ollama_data", "volume": "vco_ollama_data"
        }))
        .unwrap();
        assert_eq!(
            guard.location,
            LocalModelsLocation::Volume {
                key: "ollama_data".into(),
                name: "vco_ollama_data".into()
            }
        );
        for bad in [
            json!({"ok": true, "kind": "bind", "path": ""}),
            json!({"ok": true, "kind": "volume", "volume": "v"}),
            json!({"ok": true, "kind": "volume", "volume_key": "k"}),
            json!({"ok": true}),
            json!({"ok": true, "kind": "tmpfs"}),
            json!({"ok": true, "kind": "bind", "path": "/m", "checks": [{"path": "/x"}]}),
        ] {
            assert!(parse_models_reply(&bad).is_err(), "{bad}");
        }
    }

    /// Review R2-M1 (fix 3): the guard compares the RUNTIME name with
    /// values, and the compose KEY with alias keys — `ollama_data` as the
    /// mount key protects `vco_ollama_data` (the volume) and the key itself.
    #[test]
    fn a_volume_mount_protects_its_real_name_and_its_key() {
        let guard = ModelsGuard::new(
            LocalModelsLocation::Volume {
                key: "ollama_data".into(),
                name: "vco_ollama_data".into(),
            },
            BTreeMap::new(),
        );
        assert!(guard.is_models_volume("vco_ollama_data"));
        assert!(!guard.is_models_volume("ollama_data"));
        assert!(guard.is_models_volume(LOCAL_MODELS_VOLUME_NAME));
        assert!(guard
            .refuse_alias("weaviate_data", "vco_ollama_data")
            .is_err());
        let err = guard
            .refuse_alias("ollama_data", "vco_ollama_old")
            .unwrap_err();
        assert!(err.contains("re-point"), "{err}");
        assert_eq!(
            guard.refuse_alias("weaviate_data", "vco_weaviate_old"),
            Ok(())
        );
        // The stand-in key is the mount key whenever the knob is unset.
        assert!(guard.refuse_alias(LOCAL_MODELS_VOLUME_KEY, "x").is_err());
    }
}
