// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! The ONE Rust stale-MCP path decision for the `--rewrite-stale-mcps` CLI
//! and GUI scans.
//!
//! MCP ownership is separate from executable FILE IDENTITY. Candidates must
//! be absolute and pass `install_root::path_sits_inside`: a non-strict realpath
//! of the parent plus the un-followed leaf, or purely lexical normalisation
//! for Windows-shaped strings. Thus venv interpreter links stay inside while
//! symlink/`..` escapes and missing tails outside the root stay outside.
//!
//! A candidate is outside the current install root and has a whole
//! `.venv` or `claude_mcp_servers` path component. If the directory above that
//! marker exists, it is the CURRENT install when it is the same directory as
//! the install root ([`same_directory`]) — a Windows-shaped path is compared
//! as text, so a junction, a `subst` drive or an 8.3 spelling of the install
//! reads as outside it — and otherwise it must pass the install-root identity
//! rule. If it is positively absent, the entry must be VCO's own by disk-free
//! evidence: an MCP id no user would legitimately run themselves, or VCO's
//! launch shape. Another module's repository, a plain project virtualenv, and
//! an unreadable or unreachable candidate root are not stale.
//!
//! MUST MATCH `vco_lib/install_mcp.py::_scan_stale_mcp_entries` and
//! `vco_lib/orchestrator_identity.py::orchestrator_root_candidate`. The
//! launcher cannot assume a Python venv, so this is the Rust side of the
//! existing rule-C identity mirror, not a new identity rule.

use std::fs;
use std::io;
use std::path::Path;

/// Shared absolute-path predicate, re-exported for the MCP registration gate.
pub use super::install_root::looks_absolute_path;
use super::install_root::{
    containment_key, is_orchestrator_clone, ownership_candidate_forms, ownership_root_forms,
    path_sits_inside, windows_shaped,
};

/// True only when BOTH directories exist and resolve to the same canonical
/// path (links and case resolved). Only the two existing directories are
/// compared, so a venv interpreter's leaf symlink is never followed here.
/// MUST MATCH `_same_install_directory` in `vco_lib/install_mcp.py`.
fn same_directory(a: &Path, b: &Path) -> bool {
    match (fs::canonicalize(a), fs::canonicalize(b)) {
        (Ok(a), Ok(b)) => {
            containment_key(&a.to_string_lossy()) == containment_key(&b.to_string_lossy())
        }
        _ => false,
    }
}
use crate::mcp_scan_rules::{uninstall_scrub_mcp_names, uninstall_scrub_shape_gated_mcp_names};

/// Return the entry's stale `command` or `args[0]` path, or `None` when the
/// entry is not a leftover of another orchestrator install. All arguments are
/// needed because a removed root can be identified by a later `-m` argument.
pub fn stale_mcp_path<'a>(
    install_root: &Path,
    name: &str,
    command: &'a str,
    first_arg: &'a str,
    args: &[&str],
) -> Option<&'a str> {
    stale_mcp_path_with_state(
        install_root,
        name,
        command,
        first_arg,
        args,
        disk_root_state,
        is_orchestrator_clone,
        same_directory,
    )
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RootState {
    Exists,
    Missing,
    Unreadable,
}

fn disk_root_state(root: &Path) -> RootState {
    match fs::metadata(root) {
        Ok(_) => RootState::Exists,
        Err(e) => root_state_from_error(&e),
    }
}

/// Win32 error codes that say a NETWORK location could not be reached, not
/// that a directory is absent: 53 ERROR_BAD_NETPATH, 67 ERROR_BAD_NET_NAME,
/// 1231 ERROR_NETWORK_UNREACHABLE, 1232 ERROR_REQ_NOT_ACCEP. Windows reports
/// an unreachable share as "not found", so the error KIND alone would read a
/// UNC root as positively absent.
/// MUST MATCH `_NETWORK_UNREACHABLE_WINERRORS` in `vco_lib/install_mcp.py`.
const NETWORK_UNREACHABLE_WINERRORS: [i32; 4] = [53, 67, 1231, 1232];

/// "Absent" only for a positively confirmed miss; every other failure
/// (permissions, an unreachable network root) leaves the root unknown.
/// MUST MATCH `_candidate_root_state` in `vco_lib/install_mcp.py`.
fn root_state_from_error(error: &io::Error) -> RootState {
    if NETWORK_UNREACHABLE_WINERRORS.contains(&error.raw_os_error().unwrap_or(0)) {
        return RootState::Unreadable;
    }
    match error.kind() {
        io::ErrorKind::NotFound => RootState::Missing,
        _ => RootState::Unreadable,
    }
}

/// Existing-root test form: injected identity probes simulate roots on disk.
#[cfg(test)]
fn stale_mcp_path_with<'a, F>(
    install_root: &Path,
    name: &str,
    command: &'a str,
    first_arg: &'a str,
    args: &[&str],
    is_clone: F,
) -> Option<&'a str>
where
    F: Fn(&Path) -> bool,
{
    stale_mcp_path_with_state(
        install_root,
        name,
        command,
        first_arg,
        args,
        |_| RootState::Exists,
        is_clone,
        same_directory,
    )
}

fn stale_mcp_path_with_state<'a, S, F, D>(
    install_root: &Path,
    name: &str,
    command: &'a str,
    first_arg: &'a str,
    args: &[&str],
    root_state: S,
    is_clone: F,
    same_dir: D,
) -> Option<&'a str>
where
    S: Fn(&Path) -> RootState,
    F: Fn(&Path) -> bool,
    D: Fn(&Path, &Path) -> bool,
{
    for candidate in [command, first_arg] {
        if !looks_absolute_path(candidate) {
            continue;
        }
        if path_sits_inside(install_root, Path::new(candidate)) {
            continue;
        }
        let Some(root) = install_root_candidate(candidate) else {
            continue;
        };
        let owned = match root_state(Path::new(root)) {
            // The same directory as the install root is the current install,
            // however it is spelled: it is nobody's leftover.
            RootState::Exists => {
                !same_dir(Path::new(root), install_root) && is_clone(Path::new(root))
            }
            RootState::Missing => removed_root_entry_is_vco(name, command, args),
            RootState::Unreadable => false,
        };
        if owned {
            return Some(candidate);
        }
    }
    None
}

/// MCP ids the LIVE uninstall still scrubs by name that are ALSO names a user
/// may legitimately run themselves (a paper-search MCP, a local Ollama server). They are VCO's own only while their launch shape says so:
/// once an old install root is gone, the name alone proves nothing. VCO's own
/// `search` entry still carries a `claude_mcp_servers` path or module in its
/// command or arguments, so the shape rule keeps catching it.
/// MUST MATCH `_REMOVED_ROOT_DUAL_USE_MCP_NAMES` in `vco_lib/install_mcp.py`.
const REMOVED_ROOT_DUAL_USE_MCP_NAMES: [&str; 2] = ["search", "ollama"];

fn removed_root_entry_is_vco(name: &str, command: &str, args: &[&str]) -> bool {
    let exclusive_name = uninstall_scrub_mcp_names().iter().any(|n| n == name)
        && !uninstall_scrub_shape_gated_mcp_names()
            .iter()
            .any(|n| n == name)
        && !REMOVED_ROOT_DUAL_USE_MCP_NAMES.contains(&name);
    if exclusive_name {
        return true;
    }
    std::iter::once(command)
        .chain(args.iter().copied())
        .any(|value| {
            value
                .split(['/', '\\'])
                .any(|component| component == "claude_mcp_servers")
                || value.contains("claude_mcp_servers.")
        })
}

/// Byte offset of the FIRST whole-component install marker. Shared with the
/// rewrite splice below so detection and rewriting cannot split differently.
fn install_marker_start(candidate: &str) -> Option<usize> {
    let bytes = candidate.as_bytes();
    let mut component_start = 0;
    for end in 0..=bytes.len() {
        if end < bytes.len() && !matches!(bytes[end], b'/' | b'\\') {
            continue;
        }
        if matches!(
            &candidate[component_start..end],
            ".venv" | "claude_mcp_servers"
        ) {
            return Some(component_start);
        }
        component_start = end + 1;
    }
    None
}

/// The directory above the FIRST whole-component install marker. A marker at
/// the beginning has no root above it and therefore cannot identify a clone.
/// MUST MATCH `orchestrator_identity.py::orchestrator_root_candidate`.
pub fn install_root_candidate(candidate: &str) -> Option<&str> {
    let marker = install_marker_start(candidate)?;
    let raw_root = &candidate[..marker];
    let root = raw_root.trim_end_matches(['\\', '/']);
    if raw_root.len() == 3
        && root.len() == 2
        && root.as_bytes()[0].is_ascii_alphabetic()
        && root.as_bytes()[1] == b':'
    {
        return Some(raw_root);
    }
    if root.is_empty() {
        None
    } else {
        Some(root)
    }
}

/// `install_root` spliced over `stale_root` in `value`, or `None` when
/// `value` does not sit under `stale_root` by the shared MCP-OWNERSHIP rule.
///
/// The splice is taken from the SAME forms the ownership gate compares: the
/// stale root's key and the candidate's resolved-parent-plus-preserved-leaf
/// form (for a Windows-shaped value both are lexical, so verbatim, separator
/// and case forms agree and `.`/`..` collapse). A value the gate calls inside
/// therefore always carries the root's key as its leading bytes and yields
/// its suffix, however the root is spelled — directly or through a symlink
/// alias, with `.`/`..`. Before, the root was matched on the unresolved
/// lexical form and an inside value spelled another way returned `None`.
///
/// The suffix is read from that form's lockstep SPELLED twin (same byte
/// length, same component boundaries), so every surviving component keeps
/// its spelling. The OUTPUT syntax follows the install root ALONE
/// ([`windows_shaped`]): a Windows destination joins with `\` and a POSIX
/// destination keeps `/` and any literal backslash in the suffix, whatever
/// the stale value's own shape was.
pub fn splice_stale_root(value: &str, stale_root: &str, install_root: &str) -> Option<String> {
    if !path_sits_inside(Path::new(stale_root), Path::new(value)) {
        return None;
    }
    let (root_key, _) = ownership_root_forms(Path::new(stale_root));
    let (value_key, value_spelled) = ownership_candidate_forms(Path::new(value));
    let rest = value_key.strip_prefix(&root_key)?;
    // The root is whole components: what follows it is nothing or the next
    // component, never the tail of a longer name (`/d/older` under `/d/old`).
    if !rest.is_empty() && !rest.starts_with('/') {
        return None;
    }
    let suffix = value_spelled.get(root_key.len()..)?;
    let suffix = suffix.strip_prefix('/').unwrap_or(suffix);
    let windows = windows_shaped(install_root);
    let (trimmed, sep) = if windows {
        (
            install_root
                .trim_end_matches(['/', '\\'])
                .replace('/', "\\"),
            '\\',
        )
    } else {
        (install_root.trim_end_matches('/').to_string(), '/')
    };
    if suffix.is_empty() {
        return Some(trimmed);
    }
    let suffix = if windows {
        suffix.replace('/', "\\")
    } else {
        suffix.to_string()
    };
    Some(format!("{trimmed}{sep}{suffix}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::services::install_root::containment_key;
    use std::fs;
    use std::path::{Path, PathBuf};

    // MUST MATCH tests/test_stale_mcp_entry_clone_identity.py: these tests
    // intentionally carry the Python case names and cover the same corpus.
    // Removed-root cases live in mcp_registration.rs so they also exercise
    // the production name/args extraction and rewrite path.

    const CLONE_MANIFEST: &str = r#"{"id": "orchestrator", "version": "0.0.0"}"#;
    const MODULE_MANIFEST: &str = r#"{"id": "some-module", "version": "0.0.0"}"#;

    fn plant(path: &Path, content: &str) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, content).unwrap();
    }

    fn current_root(base: &Path) -> PathBuf {
        let root = base.join("current-vco");
        plant(&root.join("vct-module.json"), CLONE_MANIFEST);
        root
    }

    fn module_repo(base: &Path) -> PathBuf {
        let repo = base.join("some-module");
        plant(&repo.join("vct-module.json"), MODULE_MANIFEST);
        repo
    }

    #[test]
    fn module_repo_own_venv_is_not_stale() {
        let tmp = tempfile::tempdir().unwrap();
        let root = current_root(tmp.path());
        let repo = module_repo(tmp.path());
        let python = repo.join(".venv/bin/python").to_string_lossy().into_owned();
        let server = repo.join("mcp/server.py").to_string_lossy().into_owned();
        assert_eq!(
            stale_mcp_path(&root, "custom-mcp", &python, &server, &[&server]),
            None
        );
    }

    #[test]
    fn plain_project_venv_is_not_stale() {
        let tmp = tempfile::tempdir().unwrap();
        let root = current_root(tmp.path());
        let python = tmp
            .path()
            .join("plain-project/.venv/bin/python")
            .to_string_lossy()
            .into_owned();
        assert_eq!(
            stale_mcp_path(&root, "custom-mcp", &python, "serve.py", &["serve.py"]),
            None
        );
    }

    #[test]
    fn another_orchestrator_clone_is_stale() {
        let tmp = tempfile::tempdir().unwrap();
        let root = current_root(tmp.path());
        let old = tmp.path().join("old-vco");
        plant(&old.join("vct-module.json"), CLONE_MANIFEST);
        for relative in [
            ".venv/bin/python",
            "claude_mcp_servers/weaviate_mcp/server.py",
        ] {
            let path = old.join(relative).to_string_lossy().into_owned();
            assert_eq!(
                stale_mcp_path(&root, "custom-mcp", &path, "serve.py", &["serve.py"]),
                Some(path.as_str())
            );
        }
    }

    #[test]
    fn entry_inside_current_root_is_not_stale() {
        let tmp = tempfile::tempdir().unwrap();
        let root = current_root(tmp.path());
        let python = root.join(".venv/bin/python").to_string_lossy().into_owned();
        let server = root
            .join("claude_mcp_servers/weaviate_mcp/server.py")
            .to_string_lossy()
            .into_owned();
        assert_eq!(
            stale_mcp_path(&root, "custom-mcp", &python, &server, &[&server]),
            None
        );
    }

    #[cfg(unix)]
    #[test]
    fn entry_through_symlinked_current_root_is_not_stale() {
        let tmp = tempfile::tempdir().unwrap();
        let root = current_root(tmp.path());
        let python = root.join(".venv/bin/python");
        plant(&python, "#!/bin/sh\n");
        let alias = tmp.path().join("current-alias");
        std::os::unix::fs::symlink(&root, &alias).unwrap();
        let candidate = alias
            .join(".venv/bin/python")
            .to_string_lossy()
            .into_owned();
        assert_eq!(
            stale_mcp_path(&root, "weaviate-kg", &candidate, "serve.py", &["serve.py"],),
            None
        );
    }

    #[cfg(unix)]
    #[test]
    fn current_install_venv_python_symlink_chain_is_not_stale() {
        let tmp = tempfile::tempdir().unwrap();
        let root = current_root(tmp.path());
        let outside = tmp.path().join("system-python");
        plant(&outside, "#!/bin/sh\n");
        let venv_bin = root.join(".venv/bin");
        fs::create_dir_all(&venv_bin).unwrap();
        std::os::unix::fs::symlink(&outside, venv_bin.join("python3")).unwrap();
        std::os::unix::fs::symlink("python3", venv_bin.join("python")).unwrap();
        let python = venv_bin.join("python").to_string_lossy().into_owned();
        assert_eq!(
            stale_mcp_path(
                &root,
                "weaviate-kg",
                &python,
                "-m",
                &["-m", "claude_mcp_servers.weaviate_mcp.server"],
            ),
            None
        );
    }

    #[cfg(unix)]
    #[test]
    fn symlinked_current_root_with_missing_leaf_is_not_stale() {
        let tmp = tempfile::tempdir().unwrap();
        let root = current_root(tmp.path());
        fs::create_dir_all(root.join(".venv/bin")).unwrap();
        let alias = tmp.path().join("current-alias");
        std::os::unix::fs::symlink(&root, &alias).unwrap();
        let candidate = alias
            .join(".venv/bin/python")
            .to_string_lossy()
            .into_owned();
        assert!(!Path::new(&candidate).exists());
        assert_eq!(
            stale_mcp_path(&root, "weaviate-kg", &candidate, "serve.py", &["serve.py"]),
            None
        );
    }

    #[test]
    fn windows_case_variant_of_current_root_is_not_stale() {
        let root = Path::new(r"C:\Users\user\vco");
        let command = r"c:\users\user\vco\.venv\Scripts\python.exe";
        assert_eq!(
            stale_mcp_path_with(
                root,
                "weaviate-kg",
                command,
                "serve.py",
                &["serve.py"],
                |_| true,
            ),
            None
        );
    }

    #[test]
    fn sibling_prefix_root_is_stale_only_when_it_is_a_clone() {
        let tmp = tempfile::tempdir().unwrap();
        let root = current_root(tmp.path());
        let sibling = tmp.path().join("current-vco-tools");
        fs::create_dir_all(&sibling).unwrap();
        let python = sibling
            .join(".venv/bin/python")
            .to_string_lossy()
            .into_owned();
        assert_eq!(
            stale_mcp_path(&root, "custom-mcp", &python, "serve.py", &["serve.py"]),
            None
        );
        plant(&sibling.join("vct-module.json"), CLONE_MANIFEST);
        assert_eq!(
            stale_mcp_path(&root, "custom-mcp", &python, "serve.py", &["serve.py"]),
            Some(python.as_str())
        );
    }

    #[test]
    fn stale_answers_exactly_what_the_identity_rule_answers() {
        let fixture_path = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../tests/fixtures/install_root_cases.json");
        let fixture: serde_json::Value = serde_json::from_str(
            &fs::read_to_string(&fixture_path).expect("identity fixture reads"),
        )
        .expect("identity fixture parses");
        for row in fixture["identity"].as_array().unwrap() {
            let tmp = tempfile::tempdir().unwrap();
            let install_root = current_root(tmp.path());
            let base = tmp.path().join("case");
            for (relative, content) in row["files"].as_object().unwrap() {
                let target = relative
                    .split('/')
                    .fold(base.clone(), |path, part| path.join(part));
                let body = match content.as_str().unwrap() {
                    "@orchestrator" => CLONE_MANIFEST,
                    other => other,
                };
                plant(&target, body);
            }
            let candidate_root = row["dir"]
                .as_str()
                .unwrap()
                .split('/')
                .fold(base, |path, part| path.join(part));
            let python = candidate_root
                .join(".venv/bin/python")
                .to_string_lossy()
                .into_owned();
            let expected = row["expect"].as_bool().unwrap();
            assert_eq!(
                is_orchestrator_clone(&candidate_root),
                expected,
                "identity row: {}",
                row["name"]
            );
            assert_eq!(
                stale_mcp_path(
                    &install_root,
                    "custom-mcp",
                    &python,
                    "serve.py",
                    &["serve.py"]
                )
                .is_some(),
                expected,
                "stale row: {}",
                row["name"]
            );
        }
    }

    /// The shared `stale_alias` rows (MUST MATCH
    /// `test_stale_alias_rows_agree_with_the_same_directory_rule`): a
    /// Windows-shaped candidate root that exists is the CURRENT install when
    /// it is the same directory as the install root — a `subst` drive, a
    /// junction, an 8.3 spelling — and only then goes to the identity rule.
    /// A root that cannot be reached is unknown whatever else is true of it.
    /// The disk answers are injected because a POSIX host cannot create these
    /// paths; the real probes are covered by `same_directory_resolves_links`
    /// and the POSIX symlink cases above.
    #[test]
    fn stale_alias_rows_agree_with_the_same_directory_rule() {
        let fixture_path = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../tests/fixtures/install_root_cases.json");
        let fixture: serde_json::Value = serde_json::from_str(
            &fs::read_to_string(&fixture_path).expect("identity fixture reads"),
        )
        .expect("identity fixture parses");
        for row in fixture["stale_alias"].as_array().unwrap() {
            let install_root = Path::new(row["install_root"].as_str().unwrap());
            let command = row["command"].as_str().unwrap();
            let first_arg = row["first_arg"].as_str().unwrap();
            let same = row["same_directory"].as_bool();
            let state = match row["root_state"].as_str().unwrap() {
                "exists" => RootState::Exists,
                "unknown" => RootState::Unreadable,
                other => panic!("unknown root_state {other}"),
            };
            let got = stale_mcp_path_with_state(
                install_root,
                "custom-mcp",
                command,
                first_arg,
                &[first_arg],
                |_| state,
                // An identity-confirmed clone: only the same-directory rule
                // can keep the entry.
                |_| true,
                |a, b| {
                    assert!(
                        row["same_directory"].is_boolean(),
                        "row `{}`: the same-directory probe must not be consulted",
                        row["name"]
                    );
                    // The probe compares the candidate root with the
                    // install root, nothing else.
                    assert_eq!(b, install_root, "row `{}`", row["name"]);
                    assert!(
                        [command, first_arg]
                            .iter()
                            .any(|value| install_root_candidate(value)
                                == Some(a.to_string_lossy().as_ref())),
                        "row `{}`: probe given {}",
                        row["name"],
                        a.display()
                    );
                    same.unwrap()
                },
            );
            assert_eq!(
                got.is_some(),
                row["expect_stale"].as_bool().unwrap(),
                "alias row: {}",
                row["name"]
            );
        }
    }

    /// The production same-directory probe: two spellings of ONE directory
    /// (a link, a `..` spelling) are the same directory; a sibling is not;
    /// a path that does not exist answers false, never an error.
    #[cfg(unix)]
    #[test]
    fn same_directory_resolves_links() {
        let tmp = tempfile::tempdir().unwrap();
        let real = tmp.path().join("real-vco");
        fs::create_dir_all(&real).unwrap();
        let alias = tmp.path().join("alias-vco");
        std::os::unix::fs::symlink(&real, &alias).unwrap();
        let sibling = tmp.path().join("real-vco-tools");
        fs::create_dir_all(&sibling).unwrap();
        assert!(same_directory(&real, &real));
        assert!(same_directory(&real, &alias));
        assert!(same_directory(&alias, &real));
        assert!(same_directory(&tmp.path().join("alias-vco/."), &real));
        assert!(!same_directory(&real, &sibling));
        assert!(!same_directory(&alias, &sibling));
        assert!(!same_directory(&real, &tmp.path().join("missing")));
        assert!(!same_directory(&tmp.path().join("missing"), &real));
        assert!(!same_directory(
            &tmp.path().join("alias-vco/missing/.."),
            &real
        ));
    }

    #[cfg(unix)]
    #[test]
    fn unreadable_manifest_follows_the_identity_rule() {
        use std::os::unix::fs::PermissionsExt;

        let tmp = tempfile::tempdir().unwrap();
        let install_root = current_root(tmp.path());
        let old = tmp.path().join("old-vco");
        let manifest = old.join("vct-module.json");
        plant(&manifest, CLONE_MANIFEST);
        let mut permissions = fs::metadata(&manifest).unwrap().permissions();
        permissions.set_mode(0o000);
        fs::set_permissions(&manifest, permissions).unwrap();
        if fs::read_to_string(&manifest).is_ok() {
            return; // privileged test user: same skip as the Python case
        }
        let python = old.join(".venv/bin/python").to_string_lossy().into_owned();
        assert!(!is_orchestrator_clone(&old));
        assert_eq!(
            stale_mcp_path(
                &install_root,
                "custom-mcp",
                &python,
                "serve.py",
                &["serve.py"]
            ),
            None
        );
    }

    #[cfg(unix)]
    #[test]
    fn unreadable_candidate_root_is_not_stale() {
        use std::os::unix::fs::PermissionsExt;

        let tmp = tempfile::tempdir().unwrap();
        let install_root = current_root(tmp.path());
        let blocked = tmp.path().join("blocked");
        let old = blocked.join("old-vco");
        plant(&old.join("vct-module.json"), CLONE_MANIFEST);
        let mut permissions = fs::metadata(&blocked).unwrap().permissions();
        permissions.set_mode(0o000);
        fs::set_permissions(&blocked, permissions).unwrap();
        if fs::metadata(&old).is_ok() {
            fs::set_permissions(&blocked, fs::Permissions::from_mode(0o700)).unwrap();
            return; // privileged test user: same skip as the Python case
        }
        let python = old.join(".venv/bin/python").to_string_lossy().into_owned();
        let answer = stale_mcp_path(
            &install_root,
            "weaviate-kg",
            &python,
            "serve.py",
            &["serve.py"],
        );
        fs::set_permissions(&blocked, fs::Permissions::from_mode(0o700)).unwrap();
        assert_eq!(answer, None);
    }

    /// An unreachable network root is "unknown", never "positively absent":
    /// Windows reports it as a not-found error. MUST MATCH
    /// `test_network_shaped_missing_root_is_unknown`.
    #[test]
    fn network_shaped_not_found_leaves_the_root_unknown() {
        for code in NETWORK_UNREACHABLE_WINERRORS {
            assert_eq!(
                root_state_from_error(&io::Error::from_raw_os_error(code)),
                RootState::Unreadable,
                "winerror {code}"
            );
        }
        // A plain miss IS positively absent (ENOENT on POSIX, ERROR_FILE_NOT_FOUND
        // and ERROR_PATH_NOT_FOUND on Windows).
        assert_eq!(
            root_state_from_error(&io::Error::from_raw_os_error(2)),
            RootState::Missing
        );
        #[cfg(windows)]
        assert_eq!(
            root_state_from_error(&io::Error::from_raw_os_error(3)),
            RootState::Missing
        );
        // Anything else (permissions, I/O) stays unknown.
        assert_eq!(
            root_state_from_error(&io::Error::from_raw_os_error(13)),
            RootState::Unreadable
        );
        assert_eq!(
            root_state_from_error(&io::Error::other("I/O error")),
            RootState::Unreadable
        );
    }

    /// Every string field of an entry is spliced when it lies under the stale
    /// root, and only then.
    #[test]
    fn splice_rewrites_every_field_under_the_stale_root() {
        let old = "/removed-vco";
        let new = "/current-vco";
        assert_eq!(
            splice_stale_root("/removed-vco/.venv/bin/python", old, new),
            Some("/current-vco/.venv/bin/python".to_string())
        );
        assert_eq!(
            splice_stale_root("/removed-vco/claude_mcp_servers/x/server.py", old, new),
            Some("/current-vco/claude_mcp_servers/x/server.py".to_string())
        );
        // A field under a marker-less part of the same root moves too.
        assert_eq!(
            splice_stale_root("/removed-vco/other/script.py", old, new),
            Some("/current-vco/other/script.py".to_string())
        );
        // LEAVE-ALONE: not under the stale root.
        assert_eq!(splice_stale_root("-m", old, new), None);
        assert_eq!(splice_stale_root("/removed-vco-tools/x.py", old, new), None);
        assert_eq!(
            splice_stale_root("/elsewhere/.venv/bin/python", old, new),
            None
        );
        assert_eq!(splice_stale_root("claude_mcp_servers.x", old, new), None);
        // Windows shapes: `\` separators; the components keep their spelling.
        assert_eq!(
            splice_stale_root(
                r"C:\Users\u\vco-old\.venv\Scripts\python.exe",
                r"C:\Users\u\vco-old",
                r"D:\vco\"
            ),
            Some(format!(r"D:\vco\.venv\Scripts\python.exe"))
        );
    }

    /// A backslash is a filename byte in a POSIX-shaped value, on EVERY host:
    /// it neither selects `\` as the separator nor disappears from the
    /// suffix. The first assertion is the Windows regression of F1e — natively
    /// on Windows the suffix came back as `claude_mcp_servers/x/y/server.py`,
    /// because the "spelled" form went through the host's `Path` parsing.
    #[test]
    fn splice_keeps_a_posix_backslash_literal() {
        assert_eq!(
            splice_stale_root(
                "/d/old/claude_mcp_servers/x\\y/server.py",
                "/d/old",
                "/d/new"
            ),
            Some("/d/new/claude_mcp_servers/x\\y/server.py".to_string())
        );
        // A sibling whose NAME carries one is not under the stale root, with
        // a trailing separator on the root too.
        assert_eq!(
            splice_stale_root("/d/old\\tools/other.py", "/d/old", "/d/new"),
            None
        );
        assert_eq!(
            splice_stale_root("/d/old\\tools/other.py", "/d/old/", "/d/new"),
            None
        );
        // A root whose own name ends in one is that directory only: the next
        // component follows a `/`, the backslash stays part of the name.
        assert_eq!(
            splice_stale_root("/d/old\\/.venv/bin/python", "/d/old\\", "/d/new"),
            Some("/d/new/.venv/bin/python".to_string())
        );
        assert_eq!(
            splice_stale_root("/d/old/.venv/bin/python", "/d/old\\", "/d/new"),
            None
        );
        assert_eq!(
            splice_stale_root("/d/old\\.venv/bin/python", "/d/old\\", "/d/new"),
            None
        );
        // A parent carrying one is a folder of the stale root: its child moves.
        assert_eq!(
            splice_stale_root("/d/old/p\\q/child.py", "/d/old/p\\q", "/d/new"),
            Some("/d/new/child.py".to_string())
        );
        // `..` is lexical next to a backslash: it climbs out of the sibling
        // above, and only of the folder inside the root.
        assert_eq!(
            splice_stale_root("/d/old\\tools/../x.py", "/d/old", "/d/new"),
            None
        );
        assert_eq!(
            splice_stale_root("/d/old/a\\b/../c.py", "/d/old", "/d/new"),
            Some("/d/new/c.py".to_string())
        );
    }

    /// The suffix is taken component by component, so a Windows-shaped value
    /// keeps the spelling of every component while the stale root still
    /// matches without regard to case, separator or verbatim prefix.
    #[test]
    fn splice_preserves_component_spelling() {
        assert_eq!(
            splice_stale_root(
                r"C:\old\claude_mcp_servers\MyModule\Server.JS",
                r"C:\old",
                r"D:\new"
            ),
            Some(r"D:\new\claude_mcp_servers\MyModule\Server.JS".to_string())
        );
        assert_eq!(
            splice_stale_root(r"c:/OLD\Other\File.PY", r"C:\old", "D:/new/"),
            Some(r"D:\new\Other\File.PY".to_string())
        );
        // `.`/`..` in the value collapse; the surviving components keep their case.
        assert_eq!(
            splice_stale_root(
                r"C:\old\x\..\.venv\Scripts\python.exe",
                r"c:\OLD",
                r"D:\new\"
            ),
            Some(r"D:\new\.venv\Scripts\python.exe".to_string())
        );
        // `..` in the stale root.
        assert_eq!(
            splice_stale_root(r"C:\old\Other.py", r"C:\old\x\..", r"D:\new"),
            Some(r"D:\new\Other.py".to_string())
        );
        // Mixed verbatim / plain, either side, with a case difference.
        assert_eq!(
            splice_stale_root(r"\\?\C:\old\Other.py", r"c:\old", r"D:\new"),
            Some(r"D:\new\Other.py".to_string())
        );
        assert_eq!(
            splice_stale_root(r"C:\old\Other.py", r"\\?\C:\OLD", r"D:\new"),
            Some(r"D:\new\Other.py".to_string())
        );
        // A drive root, a UNC root, and a drive-relative value (not absolute).
        assert_eq!(
            splice_stale_root(r"C:\.venv\Scripts\python.exe", r"C:\", r"D:\"),
            Some(r"D:\.venv\Scripts\python.exe".to_string())
        );
        assert_eq!(
            splice_stale_root(
                r"\\srv\share\old\Other.py",
                r"\\srv\share\old",
                r"\\srv\share\new"
            ),
            Some(r"\\srv\share\new\Other.py".to_string())
        );
        assert_eq!(
            splice_stale_root(r"c:old\x\other.py", r"c:old\x", r"d:\new"),
            None
        );
    }

    #[test]
    fn mixed_verbatim_plain_splice() {
        assert_eq!(
            splice_stale_root(r"\\?\C:\old\other.py", r"C:\old", r"D:\new"),
            Some(r"D:\new\other.py".to_string())
        );
        assert_eq!(
            splice_stale_root(r"C:\old", r"\\?\C:\old", r"D:\new"),
            Some(r"D:\new".to_string())
        );
    }

    /// The OUTPUT syntax follows the install root alone. A Windows-shaped
    /// stale value written into a POSIX install keeps `/` (it used to come
    /// out as `\d\new\...`, because the stale value chose the separator).
    #[test]
    fn splice_output_syntax_follows_the_install_root() {
        assert_eq!(
            splice_stale_root(r"C:\old\.venv\Scripts\python.exe", r"C:\old", "/d/new"),
            Some("/d/new/.venv/Scripts/python.exe".to_string())
        );
        assert_eq!(
            splice_stale_root(
                r"C:\old\claude_mcp_servers\x\y/server.py",
                r"C:\old",
                "/d/new/"
            ),
            Some("/d/new/claude_mcp_servers/x/y/server.py".to_string())
        );
        // WIRING PIN (green before the fix): the reverse — a POSIX stale value
        // into a Windows install — joins with `\`, and a verbatim install root
        // keeps its prefix.
        assert_eq!(
            splice_stale_root("/d/old/.venv/bin/python", "/d/old", r"D:\new"),
            Some(r"D:\new\.venv\bin\python".to_string())
        );
        assert_eq!(
            splice_stale_root(r"C:\old\Other.py", r"C:\old", r"\\?\D:\new"),
            Some(r"\\?\D:\new\Other.py".to_string())
        );
        // A stale value under a Windows install root (same pair, both ways).
        assert_eq!(
            splice_stale_root("/d/old/.venv/bin/python", "/d/old", r"C:\new"),
            Some(r"C:\new\.venv\bin\python".to_string())
        );
        assert_eq!(
            splice_stale_root(r"C:\old\x", r"C:\old", "/d/new"),
            Some("/d/new/x".to_string())
        );
        // A stale ROOT and a value of DIFFERENT shapes are never one path:
        // the gate is false before any output is built.
        assert_eq!(splice_stale_root("/d/old/x", r"C:\old", "/d/new"), None);
        assert_eq!(splice_stale_root(r"C:\old\x", "/d/old", "/d/new"), None);
    }

    /// The splice is taken from the SAME forms the ownership gate compares —
    /// the stale root's RESOLVED key and the candidate's resolved parent plus
    /// preserved leaf — so a field the gate calls inside always yields a
    /// suffix, however the root is spelled: directly or through a symlink
    /// alias, with a trailing separator, with `.`/`..`. It used to slice the
    /// unresolved lexical forms and answer `None` for an inside field.
    #[cfg(unix)]
    #[test]
    fn splice_uses_the_resolved_forms_the_ownership_gate_compares() {
        let tmp = tempfile::tempdir().unwrap();
        let real = tmp.path().join("old-real");
        fs::create_dir_all(&real).unwrap();
        let alias = tmp.path().join("old-alias");
        std::os::unix::fs::symlink(&real, &alias).unwrap();
        let real = real.to_string_lossy().into_owned();
        let alias = alias.to_string_lossy().into_owned();
        let new = tmp.path().join("new").to_string_lossy().into_owned();
        let python = format!("{new}/.venv/bin/python");
        let server = format!("{new}/claude_mcp_servers/x/server.py");

        // Root through the alias, value spelled directly: the reverse.
        assert_eq!(
            splice_stale_root(&server.replace(&new, &real), &alias, &new),
            Some(server.clone())
        );
        assert_eq!(
            splice_stale_root(&format!("{alias}/.venv/bin/python"), &real, &new),
            Some(python.clone())
        );
        // Same spelling on both sides, directly and through the alias.
        for root in [&real, &alias] {
            for value_root in [&real, &alias] {
                assert_eq!(
                    splice_stale_root(&format!("{value_root}/.venv/bin/python"), root, &new),
                    Some(python.clone())
                );
            }
        }
        // A trailing separator and `.`/`..` spellings of the root.
        for root in [
            format!("{real}/"),
            format!("{alias}/"),
            format!("{real}/./"),
            format!("{alias}/missing/.."),
        ] {
            assert_eq!(
                splice_stale_root(&format!("{real}/.venv/bin/python"), &root, &new),
                Some(python.clone()),
                "root {root}"
            );
        }
        // `.`/`..` in the value collapse to the resolved spelling.
        assert_eq!(
            splice_stale_root(&format!("{alias}/missing/../.venv/bin/python"), &real, &new),
            Some(python.clone())
        );
        // A trailing separator on the value is not carried into the output.
        assert_eq!(
            splice_stale_root(&format!("{alias}/tools/"), &real, &new),
            Some(format!("{new}/tools"))
        );
        // The root is whole components: a sibling whose name merely starts
        // with the alias is outside, and so is an escape through the alias.
        assert_eq!(
            splice_stale_root(&format!("{alias}-tools/x.py"), &alias, &new),
            None
        );
        assert_eq!(
            splice_stale_root(&format!("{alias}/../elsewhere/x.py"), &alias, &new),
            None
        );
        // Resolving is what makes an escape visible, not only a spelling:
        // `..` above a folder that links out of the install leaves it, and a
        // directory argument that links out is outside by either spelling.
        let outside = tmp.path().join("outside");
        fs::create_dir_all(&outside).unwrap();
        std::os::unix::fs::symlink(&outside, format!("{real}/sub")).unwrap();
        std::os::unix::fs::symlink(&outside, format!("{real}/dir")).unwrap();
        assert_eq!(
            splice_stale_root(&format!("{real}/sub/../.venv/bin/python"), &real, &new),
            None
        );
        assert_eq!(splice_stale_root(&format!("{real}/dir"), &real, &new), None);
        assert_eq!(
            splice_stale_root(&format!("{real}/dir/"), &real, &new),
            None
        );
        // A venv interpreter whose leaf links out keeps its leaf: inside.
        fs::create_dir_all(format!("{real}/.venv/bin")).unwrap();
        std::os::unix::fs::symlink("/usr/bin/python3", format!("{real}/.venv/bin/python")).unwrap();
        assert_eq!(
            splice_stale_root(&format!("{real}/.venv/bin/python"), &alias, &new),
            Some(python.clone())
        );
    }

    #[test]
    fn install_root_candidate_preserves_a_windows_drive_root_separator() {
        assert_eq!(
            install_root_candidate(r"C:\.venv\Scripts\python.exe"),
            Some(r"C:\")
        );
        assert_eq!(
            install_root_candidate("C:/claude_mcp_servers/server.py"),
            Some("C:/")
        );
    }

    #[test]
    fn windows_shapes() {
        const WIN: &str = r"C:\Users\user";
        let install_root = Path::new(r"C:\Users\user\current-vco");
        let cases = [
            (
                format!(r"{WIN}\some-module\.venv\Scripts\python.exe"),
                format!(r"{WIN}\some-module\mcp\server.py"),
                false,
            ),
            (
                "c:/Users/user/some-module/.venv/Scripts/python.exe".to_string(),
                "serve.py".to_string(),
                false,
            ),
            (
                r"\\server\share\some-module\.venv\Scripts\python.exe".to_string(),
                "serve.py".to_string(),
                false,
            ),
            (
                format!(r"{WIN}\plain-project\.venv\Scripts\python.exe"),
                "serve.py".to_string(),
                false,
            ),
            (
                format!(r"{WIN}\old-vco\.venv\Scripts\python.exe"),
                "serve.py".to_string(),
                true,
            ),
            (
                format!(r"{WIN}\old-vco\claude_mcp_servers\weaviate_mcp\server.py"),
                "serve.py".to_string(),
                true,
            ),
            (
                r"\\server\share\old-vco\.venv\Scripts\python.exe".to_string(),
                "serve.py".to_string(),
                true,
            ),
        ];
        let known = [
            format!(r"{WIN}\old-vco"),
            r"\\server\share\old-vco".to_string(),
        ];
        for (command, first_arg, expected) in cases {
            let got = stale_mcp_path_with(
                &install_root,
                "custom-mcp",
                &command,
                &first_arg,
                &[first_arg.as_str()],
                |dir| {
                    let key = containment_key(&dir.to_string_lossy());
                    known.iter().any(|root| containment_key(root) == key)
                },
            );
            assert_eq!(got.is_some(), expected, "Windows path: {command}");
        }
    }

    #[test]
    fn no_marker_component_never_reaches_the_disk() {
        let cases = [
            ("/usr/local/bin/some-mcp", "serve.py"),
            ("npx", "-y"),
            (".venv/bin/python", "serve.py"),
            ("/.venv/bin/python", "serve.py"),
            ("/opt/tools/my.venv/bin/python", "serve.py"),
            ("/opt/tools/claude_mcp_servers_backup/x.py", "serve.py"),
        ];
        for (command, first_arg) in cases {
            assert_eq!(
                stale_mcp_path_with(
                    Path::new("/opt/current-vco"),
                    "custom-mcp",
                    command,
                    first_arg,
                    &[first_arg],
                    |_| panic!("the identity disk probe must not be consulted"),
                ),
                None
            );
        }
    }
}
