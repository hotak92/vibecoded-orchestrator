//! Test-only removal of a container a test really started.
//!
//! Tests that drive production start paths (`start_container_for_module`
//! in the launcher crate and in `vct-hub`) can really `run` a module
//! container on a host that has a container engine and the cached fixture
//! image. The runtime those paths use comes from
//! [`crate::services::container_runtime::detect_container_runtime`], which
//! is docker on a Docker-only host (Windows with Docker Desktop, no
//! podman). A fixture that removed its container with a hard-coded
//! `podman rm -f` was a silent no-op there: the container (restart policy
//! `unless-stopped`, its scratch state dir already deleted) crash-looped on
//! the host after the suite ended.
//!
//! [`remove_test_container`] is the one home for that cleanup, called from
//! each fixture's `Drop` (so it runs on a failed assert too).
//!
//! Gated like [`crate::test_env`]: visible to every crate's tests and dev
//! builds, excluded from `--release`.

use std::path::{Path, PathBuf};

/// Remove container `name` through the runtime the code under test
/// resolved, then through `podman` and `docker` by name as a fallback.
///
/// `install_root` is the orchestrator clone root the CALLER's production
/// resolver passes to `detect_container_runtime` (the launcher crate and
/// the hub find it differently), so the removal asks the same question
/// the start did.
///
/// Safe to call from `Drop` inside a `#[tokio::test]` runtime: the async
/// resolver runs on its own thread with its own current-thread runtime
/// (a nested `block_on` on the test's runtime would panic). Idempotent: a
/// missing container or a missing runtime binary is a silent no-op.
pub fn remove_test_container(name: &str, install_root: Option<&Path>) {
    for runtime in removal_runtimes(resolve_runtime_off_thread(install_root)) {
        let _ = std::process::Command::new(&runtime)
            .args(["rm", "-f", name])
            .output();
    }
}

/// Ask `detect_container_runtime` on a dedicated thread; `None` when the
/// resolver fails (or the thread could not run it).
fn resolve_runtime_off_thread(install_root: Option<&Path>) -> Option<String> {
    let root: Option<PathBuf> = install_root.map(Path::to_path_buf);
    std::thread::spawn(move || {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .map_err(|e| e.to_string())
            .and_then(|rt| {
                rt.block_on(
                    crate::services::container_runtime::detect_container_runtime(
                        root.as_deref(),
                    ),
                )
            })
    })
    .join()
    .ok()
    .and_then(Result::ok)
}

/// The resolved runtime first (when there is one), then `podman` and
/// `docker`, each once.
fn removal_runtimes(resolved: Option<String>) -> Vec<String> {
    let mut runtimes: Vec<String> = resolved.into_iter().collect();
    for fallback in ["podman", "docker"] {
        if !runtimes.iter().any(|r| r == fallback) {
            runtimes.push(fallback.to_string());
        }
    }
    runtimes
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolved_runtime_comes_first_and_is_not_repeated() {
        assert_eq!(
            removal_runtimes(Some("docker".into())),
            vec!["docker".to_string(), "podman".to_string()]
        );
        assert_eq!(
            removal_runtimes(Some("podman".into())),
            vec!["podman".to_string(), "docker".to_string()]
        );
    }

    #[test]
    fn a_failed_resolver_still_tries_both_runtimes() {
        assert_eq!(
            removal_runtimes(None),
            vec!["podman".to_string(), "docker".to_string()]
        );
    }

    #[test]
    fn an_unknown_resolved_runtime_is_kept_ahead_of_the_fallbacks() {
        assert_eq!(
            removal_runtimes(Some("/opt/bin/docker".into())),
            vec![
                "/opt/bin/docker".to_string(),
                "podman".to_string(),
                "docker".to_string()
            ]
        );
    }

    /// Removing a container that does not exist never panics, also when
    /// called from inside a tokio runtime (the `Drop`-in-`#[tokio::test]`
    /// case).
    #[tokio::test]
    async fn removing_a_missing_container_inside_a_runtime_is_a_no_op() {
        // Scratch state dir: the resolver reads `state/install/runtime.txt`
        // and the verdict cache, which must never be the developer's own.
        let _state = crate::test_env::state_dir_guard();
        remove_test_container("vct-test-container-that-does-not-exist-0", None);
    }
}
