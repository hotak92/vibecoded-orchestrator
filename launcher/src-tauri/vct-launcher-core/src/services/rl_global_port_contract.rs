// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! v0.2.111: the GLOBAL RL reranker's port and embedding space, checked
//! against the SHIPPED files rather than a test fixture.
//!
//! Until v0.2.110 the hub told every client the global RL port was
//! `GLOBAL_RL_PORT` (11443) while the shipped manifest published the
//! container on a literal 11450, so no search was ever reranked; and the
//! container was spawned without `ACTIVE_EMBEDDING`, so it advertised the
//! `legacy` space and every client refused it. These tests read
//! `claude_mcp_servers/rl_reranker/vct-module.json`, its `Dockerfile` and the
//! standalone compose service and assert they agree with the one Rust value
//! the hub, the launcher and the health poller use.

use std::path::PathBuf;

use crate::manifest::{ModuleManifest, PlaceholderCtx};
use crate::services::container_runtime::{
    build_podman_run_args_global, resolve_value, resolved_manifest_env_global,
    rl_placeholders_global, GLOBAL_RL_PORT,
};

fn repo_file(rel: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../..")
        .join(rel)
}

fn read(rel: &str) -> String {
    let p = repo_file(rel);
    std::fs::read_to_string(&p).unwrap_or_else(|e| panic!("read {}: {e}", p.display()))
}

fn shipped_manifest() -> ModuleManifest {
    serde_json::from_str(&read("claude_mcp_servers/rl_reranker/vct-module.json"))
        .expect("the shipped RL manifest parses")
}

/// The `-p` value of a global spawn of the shipped manifest.
fn published_port_arg(manifest: &ModuleManifest) -> String {
    let ctx = PlaceholderCtx::new(&manifest.id);
    let args = build_podman_run_args_global(
        manifest,
        &ctx,
        GLOBAL_RL_PORT,
        "vct-rl-reranker",
        "img:tag",
        "podman",
        None,
        &[],
    )
    .expect("global args");
    let at = args.iter().position(|a| a == "-p").expect("a -p flag");
    args[at + 1].clone()
}

/// The host side of the shipped manifest's published port is the port the
/// hub's `/config` reports for a global install (`GLOBAL_RL_PORT`), and its
/// health URL probes that same port.
#[test]
fn the_shipped_manifest_publishes_on_the_port_the_hub_reports() {
    let manifest = shipped_manifest();
    let arg = published_port_arg(&manifest);
    let host_port: u16 = arg
        .split(':')
        .nth(1)
        .and_then(|p| p.parse().ok())
        .expect(&arg);
    assert_eq!(
        host_port, GLOBAL_RL_PORT,
        "the global container is published on {arg}, but the hub tells clients {GLOBAL_RL_PORT}"
    );

    let url = manifest
        .runtime
        .health_check
        .as_ref()
        .and_then(|h| h.url.clone())
        .expect("a health URL");
    let ctx = PlaceholderCtx::new(&manifest.id);
    let resolved = resolve_value(&url, &ctx, &rl_placeholders_global(GLOBAL_RL_PORT));
    assert_eq!(
        resolved,
        format!("http://localhost:{GLOBAL_RL_PORT}/health")
    );
}

/// The port the server listens on INSIDE the image (Dockerfile `RL_PORT`,
/// `EXPOSE`, `HEALTHCHECK`), the manifest's container-side port and the
/// standalone compose service all equal `GLOBAL_RL_PORT` — the mirrors a
/// Dockerfile and a compose file cannot import, locked here.
#[test]
fn the_image_listens_on_the_global_rl_port() {
    let port = GLOBAL_RL_PORT.to_string();
    let manifest = shipped_manifest();
    assert_eq!(manifest.runtime.ports.len(), 1);
    assert_eq!(
        manifest.runtime.ports[0].container, GLOBAL_RL_PORT,
        "manifest container port"
    );

    let dockerfile = read("claude_mcp_servers/rl_reranker/Dockerfile");
    for needle in [
        format!("ENV RL_PORT={port} "),
        format!("EXPOSE {port}\n"),
        format!("http://localhost:{port}/health"),
    ] {
        assert!(dockerfile.contains(&needle), "Dockerfile lacks {needle:?}");
    }

    let compose = read("infrastructure/docker-compose.yml");
    for needle in [
        format!("\"127.0.0.1:${{RL_RERANKER_PORT:-{port}}}:{port}\""),
        format!("RL_PORT: \"{port}\""),
        format!("http://localhost:{port}/health"),
    ] {
        assert!(
            compose.contains(&needle),
            "compose rl_reranker lacks {needle:?}"
        );
    }

    // v0.2.111: a bare `python -m rl_reranker.rl_server` (no RL_PORT) binds
    // the same port — it defaulted to 11438, the pre-container per-project
    // server's port, until v0.2.110.
    let server = read("claude_mcp_servers/rl_reranker/rl_server.py");
    let needle = format!("\n_DEFAULT_PORT = {port}\n");
    assert!(server.contains(&needle), "rl_server.py lacks {needle:?}");
}

/// The spawned container carries the ONE global embedding profile as
/// `ACTIVE_EMBEDDING`, so it advertises the space every project searches in
/// (it reported `legacy` before), for each profile the reranker serves.
#[test]
fn the_global_spawn_carries_the_active_embedding_profile() {
    let _state = crate::test_env::state_dir_guard_with(&[]);
    let db = crate::db::Db::open().expect("launcher.db in the scratch state dir");
    let manifest = shipped_manifest();
    let ctx = PlaceholderCtx::new(&manifest.id);
    for profile in ["qwen3", "arctic"] {
        db.app_state_set(
            crate::active_embedding::APP_STATE_KEY_ACTIVE_EMBEDDING,
            profile,
        )
        .unwrap();
        let args = build_podman_run_args_global(
            &manifest,
            &ctx,
            GLOBAL_RL_PORT,
            "vct-rl-reranker",
            "img:tag",
            "podman",
            None,
            &[],
        )
        .expect("global args");
        let env: Vec<&str> = args
            .windows(2)
            .filter(|w| w[0] == "-e")
            .map(|w| w[1].as_str())
            .collect();
        let want = format!("ACTIVE_EMBEDDING={profile}");
        assert!(
            env.contains(&want.as_str()),
            "{profile}: no {want} in {env:?}"
        );
        assert_eq!(
            resolved_manifest_env_global(&manifest, &ctx)
                .iter()
                .find(|(k, _)| k == "ACTIVE_EMBEDDING")
                .map(|(_, v)| v.as_str()),
            Some(profile),
            "the env the hub compares follows the profile"
        );
    }
}
