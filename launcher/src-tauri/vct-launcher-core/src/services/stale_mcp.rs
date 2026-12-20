// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! The ONE Rust stale-MCP path decision for the launcher's startup and GUI scans.
//!
//! A path is stale only when it is absolute, lies outside the current install
//! root, has a whole `.venv` or `claude_mcp_servers` path component, and the
//! directory above that marker passes the existing install-root identity rule.
//! Another module's repository and a plain project virtualenv are not stale.
//!
//! MUST MATCH `vco_lib/install_mcp.py::_scan_stale_mcp_entries` and
//! `vco_lib/orchestrator_identity.py::orchestrator_root_of`. Launcher startup
//! cannot assume a Python venv, so this is the Rust side of the existing
//! rule-C identity mirror, not a new identity rule.

use std::path::Path;

use super::install_root::{exe_is_inside, is_orchestrator_clone};

/// Return the entry's stale `command` or `args[0]` path, or `None` when the
/// entry does not point into another identity-confirmed orchestrator clone.
/// Per-consumer annotations and rewrite suggestions stay in the callers.
pub fn stale_mcp_path<'a>(
    install_root: &Path,
    command: &'a str,
    first_arg: &'a str,
) -> Option<&'a str> {
    stale_mcp_path_with(install_root, command, first_arg, is_orchestrator_clone)
}

/// Testable form of [`stale_mcp_path`]: Windows-shaped paths exercise the same
/// string/path logic on every host with the identity disk probe injected.
fn stale_mcp_path_with<'a, F>(
    install_root: &Path,
    command: &'a str,
    first_arg: &'a str,
    is_clone: F,
) -> Option<&'a str>
where
    F: Fn(&Path) -> bool,
{
    for candidate in [command, first_arg] {
        if !looks_absolute_path(candidate) {
            continue;
        }
        if exe_is_inside(install_root, Path::new(candidate)) {
            continue;
        }
        let Some(root) = install_root_candidate(candidate) else {
            continue;
        };
        if is_clone(Path::new(root)) {
            return Some(candidate);
        }
    }
    None
}

/// Absolute POSIX, UNC, or Windows drive path under either separator.
fn looks_absolute_path(candidate: &str) -> bool {
    if candidate.starts_with('/') || candidate.starts_with(r"\\") {
        return true;
    }
    let b = candidate.as_bytes();
    b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && matches!(b[2], b'/' | b'\\')
}

/// The directory above the FIRST whole-component install marker. A marker at
/// the beginning has no root above it and therefore cannot identify a clone.
fn install_root_candidate(candidate: &str) -> Option<&str> {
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
            let root = candidate[..component_start].trim_end_matches(['\\', '/']);
            return if root.is_empty() { None } else { Some(root) };
        }
        component_start = end + 1;
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::services::install_root::containment_key;
    use std::fs;
    use std::path::{Path, PathBuf};

    // MUST MATCH tests/test_stale_mcp_entry_clone_identity.py: these tests
    // intentionally carry the Python case names and cover the same corpus.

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
        assert_eq!(stale_mcp_path(&root, &python, &server), None);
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
        assert_eq!(stale_mcp_path(&root, &python, "serve.py"), None);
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
                stale_mcp_path(&root, &path, "serve.py"),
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
        assert_eq!(stale_mcp_path(&root, &python, &server), None);
    }

    #[test]
    fn sibling_prefix_root_is_stale_only_when_it_is_a_clone() {
        let tmp = tempfile::tempdir().unwrap();
        let root = current_root(tmp.path());
        let sibling = tmp.path().join("current-vco-tools");
        let python = sibling
            .join(".venv/bin/python")
            .to_string_lossy()
            .into_owned();
        assert_eq!(stale_mcp_path(&root, &python, "serve.py"), None);
        plant(&sibling.join("vct-module.json"), CLONE_MANIFEST);
        assert_eq!(
            stale_mcp_path(&root, &python, "serve.py"),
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
                stale_mcp_path(&install_root, &python, "serve.py").is_some(),
                expected,
                "stale row: {}",
                row["name"]
            );
        }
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
        assert_eq!(stale_mcp_path(&install_root, &python, "serve.py"), None);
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
            let got = stale_mcp_path_with(&install_root, &command, &first_arg, |dir| {
                let key = containment_key(&dir.to_string_lossy());
                known.iter().any(|root| containment_key(root) == key)
            });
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
                stale_mcp_path_with(Path::new("/opt/current-vco"), command, first_arg, |_| {
                    panic!("the identity disk probe must not be consulted")
                }),
                None
            );
        }
    }
}
