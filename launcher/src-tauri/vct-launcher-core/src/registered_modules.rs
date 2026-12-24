// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! Modules that are PRESENT without having been installed by the launcher.
//!
//! A module can reach a machine another way: a clone whose MCP server was
//! registered by hand, or a symlink into one. Claude Code runs it all the
//! same, but the launcher has no install row and no manifest copy under
//! `~/.vct/modules/`, so the module's settings were shown nowhere.
//!
//! The evidence of presence is the user's own `~/.claude.json`: a server in
//! its `mcpServers` whose command or arguments point into a directory holding
//! a `vct-module.json` that names that same server
//! (`mcp_registration.mcp_name`). Both halves are needed: a manifest nobody
//! registered is not running, and a server without one declares no settings.
//!
//! Used by the settings editor (`module_settings_schema`), by the hub's
//! `/env` (which delivers the stored values) and by the Coordination page.
//! Read-only: nothing here writes `~/.claude.json`.

use std::path::{Path, PathBuf};

use serde_json::Value;

use crate::db::models::ProjectRow;
use crate::db::Db;
use crate::manifest::ModuleManifest;

/// `~/.claude.json`, from the one home resolver (see
/// [`crate::paths::user_home_dir`]). Never build this path anywhere else.
pub fn user_claude_json() -> PathBuf {
    crate::paths::user_home_dir()
        .map(|home| home.join(".claude.json"))
        .unwrap_or_else(|| PathBuf::from(".claude.json"))
}

/// The `~/.claude.json` `projects` key to CREATE for a project folder.
///
/// Claude Code keys the map by the path the session was OPENED in: the
/// literal, as-entered folder path, not a symlink-resolved/canonicalized one.
/// Keying by `fs::canonicalize` produced a physical path Claude Code never
/// reads whenever the folder is reached through a symlink. On Windows it
/// writes that path with forward slashes, whatever the launcher stored.
///
/// Only for creating an entry: an existing one may be spelled differently, so
/// readers and writers find it through [`matching_project_keys`].
pub fn project_key_for_claude_json(project_folder: &Path) -> String {
    let path = project_folder.to_string_lossy();
    if cfg!(windows) {
        path.replace('\\', "/")
    } else {
        path.into_owned()
    }
}

/// True iff `key` names `folder`. POSIX: exact match. Windows: separators and
/// letter case are ignored (Claude Code writes both `c:/x` and `C:/x`).
pub fn is_key_of_folder(key: &str, folder: &str, windows: bool) -> bool {
    if !windows {
        return key == folder;
    }
    let norm = |p: &str| p.replace('\\', "/").to_lowercase();
    norm(key) == norm(folder)
}

/// True iff Claude Code never reads this key: on Windows, one spelled with
/// backslashes. Older launcher versions wrote those.
pub fn is_leftover_key(key: &str, windows: bool) -> bool {
    windows && key.contains('\\')
}

/// The keys a folder needs for a choice to hold however it is opened. On
/// Windows Claude Code looks up the drive letter as the session was opened
/// (`c:/x` from VS Code, `C:/x` from a terminal), so that is both; with one
/// alone the launcher would say "off" while the other kind runs the server.
pub fn keys_to_create(key: &str, windows: bool) -> Vec<String> {
    let mut chars = key.chars();
    match (chars.next(), chars.next()) {
        (Some(drive), Some(':')) if windows && drive.is_ascii_alphabetic() => vec![
            format!("{}{}", drive.to_ascii_lowercase(), &key[1..]),
            format!("{}{}", drive.to_ascii_uppercase(), &key[1..]),
        ],
        _ => vec![key.to_string()],
    }
}

/// Every key of the `projects` map that names this folder: the ONE home of
/// the matching, for the reader and the writer.
pub fn matching_project_keys(
    projects: &serde_json::Map<String, Value>,
    project_folder: &Path,
) -> Vec<String> {
    let folder = project_folder.to_string_lossy();
    projects
        .keys()
        .filter(|key| is_key_of_folder(key, &folder, cfg!(windows)))
        .cloned()
        .collect()
}

/// The `disabledMcpServers` names of one `projects` entry.
pub fn disabled_names(entry: &Value) -> Vec<String> {
    entry
        .get("disabledMcpServers")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect()
}

/// The names turned off for a project in a parsed `~/.claude.json`: the union
/// over every spelling of the folder that Claude Code reads. A leftover
/// backslash key is not part of it, because a name found only there is a
/// server Claude Code still runs.
pub fn disabled_mcps(root: &Value, project_folder: &Path) -> Vec<String> {
    let Some(projects) = root.get("projects").and_then(|p| p.as_object()) else {
        return Vec::new();
    };
    let mut names: Vec<String> = matching_project_keys(projects, project_folder)
        .iter()
        .filter(|key| !is_leftover_key(key, cfg!(windows)))
        .flat_map(|key| disabled_names(&projects[key.as_str()]))
        .collect();
    names.sort();
    names.dedup();
    names
}

/// One present, registered module and where it is switched on.
#[derive(Debug, Clone)]
pub struct RegisteredModule {
    pub manifest: ModuleManifest,
    /// The launcher projects whose sessions run the server: every project
    /// that does not list it under `disabledMcpServers`. Sorted.
    pub project_ids: Vec<String>,
}

/// How far above a registered file its manifest may sit: `<dir>/server.py`
/// (1), `<dir>/<package>/server.py` (2), `<dir>/.venv/bin/python` (3).
const MAX_ANCESTORS: usize = 3;

/// The manifest that names `mcp_name`, beside (or up to [`MAX_ANCESTORS`]
/// above) one of the files the entry runs. Each path is tried as written and
/// with its symlinks resolved: a symlinked `server.py` has its manifest
/// beside the real file.
fn manifest_of_entry(mcp_name: &str, entry: &Value) -> Option<ModuleManifest> {
    let words = entry.get("command").into_iter().chain(
        entry
            .get("args")
            .and_then(Value::as_array)
            .into_iter()
            .flatten(),
    );
    for word in words.filter_map(Value::as_str) {
        let path = Path::new(word);
        if !path.is_absolute() || !path.is_file() {
            continue;
        }
        let resolved = path.canonicalize().ok();
        for start in std::iter::once(path).chain(resolved.as_deref()) {
            for dir in start.ancestors().skip(1).take(MAX_ANCESTORS) {
                let Ok(raw) = std::fs::read_to_string(dir.join("vct-module.json")) else {
                    continue;
                };
                // Another module's manifest, or VCO's own: keep looking.
                if let Ok(m) = ModuleManifest::from_json(&raw) {
                    if m.mcp_registration
                        .as_ref()
                        .is_some_and(|r| r.mcp_name == mcp_name)
                    {
                        return Some(m);
                    }
                }
            }
        }
    }
    None
}

/// The body of [`registered_modules`], over a parsed `~/.claude.json`.
/// `installed` answers whether the launcher installed a module id itself.
fn registered_modules_in(
    root: &Value,
    projects: &[ProjectRow],
    installed: impl Fn(&str) -> bool,
) -> Vec<RegisteredModule> {
    let mut out: Vec<RegisteredModule> = Vec::new();
    let Some(servers) = root.get("mcpServers").and_then(Value::as_object) else {
        return out;
    };
    for (name, entry) in servers {
        let Some(manifest) = manifest_of_entry(name, entry) else {
            continue;
        };
        if installed(&manifest.id) || out.iter().any(|m| m.manifest.id == manifest.id) {
            continue;
        }
        let mut project_ids: Vec<String> = projects
            .iter()
            .filter(|p| !disabled_mcps(root, Path::new(&p.folder_path)).contains(name))
            .map(|p| p.id.clone())
            .collect();
        project_ids.sort();
        out.push(RegisteredModule {
            manifest,
            project_ids,
        });
    }
    out
}

/// Every module registered in `~/.claude.json` that the launcher did not
/// install (one it installed is described by its install rows). Best effort:
/// a missing or unreadable file is an empty list.
pub fn registered_modules(db: &Db) -> Vec<RegisteredModule> {
    let path = user_claude_json();
    let raw = match std::fs::read_to_string(&path) {
        Ok(raw) => raw,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Vec::new(),
        Err(e) => {
            tracing::warn!("[registered_modules] {}: {}", path.display(), e);
            return Vec::new();
        }
    };
    let root: Value = match serde_json::from_str(&raw) {
        Ok(v) => v,
        Err(e) => {
            tracing::warn!("[registered_modules] {}: {}", path.display(), e);
            return Vec::new();
        }
    };
    let projects = db.list_projects().unwrap_or_default();
    registered_modules_in(&root, &projects, |id| {
        // An unreadable DB cannot prove "not installed": treat as installed.
        db.get_global_module_install(id)
            .map_or(true, |r| r.is_some())
            || db
                .list_per_project_installs_for_module(id)
                .map_or(true, |r| !r.is_empty())
    })
}

/// True when `module_id` is present and registered (see the module docs).
pub fn is_registered(db: &Db, module_id: &str) -> bool {
    registered_modules(db)
        .iter()
        .any(|m| m.manifest.id == module_id)
}

/// Test support: write a module whose server is registered in the guarded
/// test home, the way a hand-made registration looks: the registered
/// `server.py` is a symlink (a plain copy with the manifest beside it on
/// Windows, where a symlink needs a privilege) into the module's own clone.
#[cfg(any(test, debug_assertions))]
pub mod for_tests {
    use super::*;

    /// Register `module_id` in `home`'s `.claude.json`, switched off in the
    /// folders of `disabled_in`. Its manifest declares the per-project boolean
    /// `NOTICES` (default true) and the secret `TEAM_KEY`.
    pub fn register(home: &Path, module_id: &str, disabled_in: &[&str]) {
        let clone = home.join("clones").join(module_id);
        std::fs::create_dir_all(&clone).unwrap();
        std::fs::write(clone.join("server.py"), "").unwrap();
        std::fs::write(clone.join("vct-module.json"), manifest(module_id)).unwrap();
        #[cfg(unix)]
        let server = {
            let dir = home.join("servers").join(module_id);
            std::fs::create_dir_all(&dir).unwrap();
            std::os::unix::fs::symlink(clone.join("server.py"), dir.join("server.py")).unwrap();
            dir.join("server.py")
        };
        #[cfg(not(unix))]
        let server = clone.join("server.py");
        let projects: serde_json::Map<String, Value> = disabled_in
            .iter()
            .map(|f| {
                (
                    f.to_string(),
                    serde_json::json!({ "disabledMcpServers": [module_id] }),
                )
            })
            .collect();
        let json = serde_json::json!({
            "mcpServers": { module_id: {
                "type": "stdio", "command": "python", "args": [server.to_string_lossy()],
            }},
            "projects": projects,
        });
        std::fs::write(home.join(".claude.json"), json.to_string()).unwrap();
    }

    pub fn manifest(module_id: &str) -> String {
        serde_json::json!({
            "id": module_id, "name": "Team notes", "version": "1.0.0", "category": "core",
            "license": { "required": false },
            "install": { "method": "local", "install_dir": format!("{{VCT_MODULES}}/{module_id}") },
            "settings": [{ "key": "NOTICES", "prompt": "Receive team notifications",
                           "type": "boolean", "default": true, "scope": "per-project" }],
            "secrets": [{ "key": "TEAM_KEY", "prompt": "Key", "scope": "per-project" }],
            "runtime": { "type": "mcp_stdio", "command": "python" },
            "mcp_registration": { "mcp_name": module_id },
        })
        .to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn db_with_projects(folders: &[(&str, &str)]) -> Db {
        let db = Db::open_in_memory().expect("db");
        for (id, folder) in folders {
            db.insert_project(id, id, folder, crate::db::models::ProjectHost::Base, id)
                .expect("project");
        }
        db
    }

    /// The owner's shape: `server.py` registered by hand through a symlink.
    #[test]
    fn a_module_registered_by_hand_is_found_where_it_is_on() {
        let guard = crate::test_env::state_dir_guard();
        let db = db_with_projects(&[("p-on", "/w/on"), ("p-off", "/w/off")]);
        assert!(registered_modules(&db).is_empty(), "no ~/.claude.json");

        for_tests::register(guard.path(), "vct-team", &["/w/off"]);
        let got = registered_modules(&db);
        assert_eq!(got.len(), 1);
        assert_eq!(got[0].manifest.id, "vct-team");
        assert_eq!(got[0].project_ids, vec!["p-on".to_string()]);
        assert!(is_registered(&db, "vct-team"));
        assert!(!is_registered(&db, "vct-other"));
    }

    /// One the launcher installed is described by its install rows, not here.
    #[test]
    fn a_module_the_launcher_installed_is_not_listed_again() {
        let guard = crate::test_env::state_dir_guard();
        let db = db_with_projects(&[("p-on", "/w/on")]);
        for_tests::register(guard.path(), "vct-team", &[]);
        db.insert_module_install("i1", "p-on", "vct-team", "1.0.0", "/m")
            .unwrap();
        assert!(registered_modules(&db).is_empty());
    }

    /// A manifest that names another server is no evidence, and neither is a
    /// server whose files do not exist.
    #[test]
    fn a_manifest_of_another_server_does_not_count() {
        let guard = crate::test_env::state_dir_guard();
        let db = db_with_projects(&[]);
        for_tests::register(guard.path(), "vct-team", &[]);
        let file = guard.path().join(".claude.json");
        let raw = std::fs::read_to_string(&file).unwrap();
        std::fs::write(&file, raw.replacen("\"vct-team\":", "\"mine\":", 1)).unwrap();
        assert!(registered_modules(&db).is_empty());

        std::fs::write(
            &file,
            r#"{"mcpServers": {"vct-team": {"command": "/gone/python", "args": ["-m", "x"]}}}"#,
        )
        .unwrap();
        assert!(registered_modules(&db).is_empty());
        std::fs::write(&file, "{ broken").unwrap();
        assert!(registered_modules(&db).is_empty());
    }
}
