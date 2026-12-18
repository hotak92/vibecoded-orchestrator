// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! A running GLOBAL module container follows its manifest env (v0.2.111).
//!
//! A container's environment is fixed when it is created. Some of a
//! manifest's `runtime.env_fixed` / `runtime.env_derived` values come from
//! launcher.db through placeholders — `{active_embedding}` is the one global
//! embedding profile — so a change in Preferences would otherwise reach the
//! container only at the next hub boot. The RL reranker is the case that
//! matters: it advertises the embedding space it was started with, and every
//! client in another space refuses it.
//!
//! The hub records, per module, the resolved manifest env of the global
//! container it spawned ([`record_spawn`], called by
//! `module_supervisor::start_global_container_supervisor`). Every
//! [`FOLLOW_EVERY`] it resolves that env again; when the result differs for
//! a container this hub spawned (its identity token is registered) and whose
//! install row is still active, it re-spawns the container through the same
//! global start (which refuses while a fine-tune runs, and is retried on the
//! next tick). Only the changed KEYS are logged and audited, never values.
//! Idle cost: one launcher.db read per global install per minute.

use std::collections::HashMap;
use std::sync::{Mutex, OnceLock};
use std::time::Duration;

use vct_launcher_core::db::models::{ModuleInstallRow, ModuleStatus};
use vct_launcher_core::db::Db;
use vct_launcher_core::manifest::{ModuleManifest, PlaceholderCtx};
use vct_launcher_core::services::container_runtime::resolved_manifest_env_global;

use crate::modules_api::LauncherDbHandle;

/// How often a running global container's env is compared with launcher.db.
pub const FOLLOW_EVERY: Duration = Duration::from_secs(60);

type Env = Vec<(String, String)>;

fn spawned() -> &'static Mutex<HashMap<String, Env>> {
    static SPAWNED: OnceLock<Mutex<HashMap<String, Env>>> = OnceLock::new();
    SPAWNED.get_or_init(|| Mutex::new(HashMap::new()))
}

/// The resolved manifest env a global spawn of `manifest` would carry now.
pub fn current_env(manifest: &ModuleManifest) -> Env {
    resolved_manifest_env_global(manifest, &PlaceholderCtx::new(&manifest.id))
}

/// Remember the manifest env the global container of `module_id` was
/// spawned with. Called with the env resolved BEFORE the spawn args are
/// built, so a change landing in between causes one extra re-spawn, never a
/// missed one.
pub fn record_spawn(module_id: &str, env: Env) {
    if let Ok(mut m) = spawned().lock() {
        m.insert(module_id.to_string(), env);
    }
}

/// The env recorded at the last global spawn of `module_id`, if any.
pub fn recorded(module_id: &str) -> Option<Env> {
    spawned()
        .lock()
        .ok()
        .and_then(|m| m.get(module_id).cloned())
}

/// The keys whose value differs between the recorded and the current env
/// (present on one side only counts). Empty when nothing was recorded — a
/// container this hub did not spawn is never judged.
pub fn drifted_keys(
    recorded: Option<&[(String, String)]>,
    current: &[(String, String)],
) -> Vec<String> {
    let Some(recorded) = recorded else {
        return Vec::new();
    };
    let as_map =
        |pairs: &[(String, String)]| -> HashMap<String, String> { pairs.iter().cloned().collect() };
    let (old, new) = (as_map(recorded), as_map(current));
    let mut keys: Vec<String> = old
        .keys()
        .chain(new.keys())
        .filter(|k| old.get(*k) != new.get(*k))
        .cloned()
        .collect();
    keys.sort();
    keys.dedup();
    keys
}

/// True when `module_id`'s running global container no longer carries the
/// env a spawn would give it now.
pub fn env_drifted(module_id: &str, manifest: &ModuleManifest) -> bool {
    !drifted_keys(recorded(module_id).as_deref(), &current_env(manifest)).is_empty()
}

/// The global installs to re-spawn now, each with its drifted keys: an
/// enabled container/service install whose row is active
/// (installed/running), whose container this hub spawned (`is_registered`)
/// and whose recorded env differs from the current one. Pure over its
/// inputs.
pub fn respawn_plan(
    rows: &[ModuleInstallRow],
    resolve_manifest: &dyn Fn(&str) -> Option<ModuleManifest>,
    is_registered: &dyn Fn(&str) -> bool,
    recorded_env: &dyn Fn(&str) -> Option<Env>,
    current_env: &dyn Fn(&ModuleManifest) -> Env,
) -> Vec<(ModuleManifest, Vec<String>)> {
    let mut plan = Vec::new();
    for row in rows {
        if row.project_id.is_some()
            || !row.enabled
            || !matches!(row.status, ModuleStatus::Installed | ModuleStatus::Running)
            || !is_registered(&row.module_id)
        {
            continue;
        }
        let Some(manifest) = resolve_manifest(&row.module_id) else {
            continue;
        };
        if !matches!(manifest.runtime.r#type.as_str(), "container" | "service") {
            continue;
        }
        let keys = drifted_keys(
            recorded_env(&row.module_id).as_deref(),
            &current_env(&manifest),
        );
        if !keys.is_empty() {
            plan.push((manifest, keys));
        }
    }
    plan
}

/// One follow pass: re-spawn every planned container through `start`
/// (production: `module_supervisor::real_start_global`). Returns the ids it
/// re-spawned successfully.
pub async fn follow_once(
    db: &Db,
    resolve_manifest: &(dyn Fn(&str) -> Option<ModuleManifest> + Sync),
    is_registered: &(dyn Fn(&str) -> bool + Sync),
    start: &crate::module_supervisor::StartGlobal,
) -> Vec<String> {
    let rows = match db.list_global_module_installs() {
        Ok(rows) => rows,
        Err(e) => {
            tracing::warn!(error = %e, "[module_env_follow] global installs unreadable; skipping this pass");
            return Vec::new();
        }
    };
    let plan = respawn_plan(
        &rows,
        resolve_manifest,
        is_registered,
        &recorded,
        &current_env,
    );
    let mut done = Vec::new();
    for (manifest, keys) in plan {
        let module_id = manifest.id.clone();
        tracing::info!(
            module_id = %module_id,
            keys = ?keys,
            "[module_env_follow] the global container's env changed in launcher.db; re-spawning it"
        );
        match start(&manifest, &module_id, db).await {
            Ok(name) => {
                let _ = db.set_global_module_container_name(&module_id, &name);
                let _ = db.audit(
                    "module_env_followed",
                    None,
                    Some(&module_id),
                    &serde_json::json!({ "container": name, "changed_keys": keys }),
                );
                done.push(module_id);
            }
            Err(e) => tracing::warn!(
                module_id = %module_id,
                error = %e,
                "[module_env_follow] re-spawn refused or failed; retried on the next pass"
            ),
        }
    }
    done
}

/// Start the follow task (from `server::start_hub_server`).
pub fn spawn_module_env_follow(db: LauncherDbHandle) {
    tokio::spawn(async move {
        let start = crate::module_supervisor::real_start_global();
        let resolve = |id: &str| crate::module_supervisor::lookup_manifest_by_id(id);
        let registered = |id: &str| crate::module_identity::resolve_registered(id);
        loop {
            tokio::time::sleep(FOLLOW_EVERY).await;
            follow_once(&db.0, &resolve, &registered, &start).await;
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;

    fn pairs(v: &[(&str, &str)]) -> Env {
        v.iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    fn manifest(id: &str, runtime_type: &str) -> ModuleManifest {
        let mut m: ModuleManifest = serde_json::from_str(
            &std::fs::read_to_string(
                std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                    .join("../../../claude_mcp_servers/rl_reranker/vct-module.json"),
            )
            .unwrap(),
        )
        .unwrap();
        m.id = id.to_string();
        m.runtime.r#type = runtime_type.to_string();
        m
    }

    fn row(
        module_id: &str,
        status: ModuleStatus,
        enabled: bool,
        project: Option<&str>,
    ) -> ModuleInstallRow {
        ModuleInstallRow {
            id: format!("row-{module_id}"),
            project_id: project.map(str::to_string),
            module_id: module_id.to_string(),
            module_version: "1".into(),
            install_path: String::new(),
            status,
            enabled,
            installed_at: 0,
            last_started_at: None,
            last_error: None,
            container_name: Some(module_id.to_string()),
            kg_collections: Vec::new(),
        }
    }

    #[test]
    fn drift_is_judged_only_against_a_recorded_spawn() {
        let now = pairs(&[("ACTIVE_EMBEDDING", "arctic")]);
        assert!(
            drifted_keys(None, &now).is_empty(),
            "nothing recorded: never judged"
        );
        assert!(
            drifted_keys(Some(&now), &now).is_empty(),
            "same env: no drift"
        );
        assert_eq!(
            drifted_keys(Some(&pairs(&[("ACTIVE_EMBEDDING", "qwen3")])), &now),
            vec!["ACTIVE_EMBEDDING".to_string()]
        );
        assert_eq!(
            drifted_keys(Some(&pairs(&[("A", "1")])), &pairs(&[("B", "1")])),
            vec!["A".to_string(), "B".to_string()],
            "a key on one side only is a change"
        );
    }

    /// Act: a registered, active, enabled global container whose recorded
    /// env says qwen3 while launcher.db now says arctic is re-spawned.
    /// Leave alone: same env, stopped, disabled, per-project, unregistered,
    /// or a non-container runtime.
    #[test]
    fn the_plan_respawns_only_a_drifted_container_this_hub_runs() {
        let current = |_: &ModuleManifest| pairs(&[("ACTIVE_EMBEDDING", "arctic")]);
        let old = |_: &str| Some(pairs(&[("ACTIVE_EMBEDDING", "qwen3")]));
        let same = |_: &str| Some(pairs(&[("ACTIVE_EMBEDDING", "arctic")]));
        let resolve = |id: &str| {
            Some(manifest(
                id,
                if id == "cli-mod" { "cli" } else { "service" },
            ))
        };
        let yes = |_: &str| true;
        let no = |_: &str| false;

        let rows = vec![row("rl", ModuleStatus::Running, true, None)];
        let plan = respawn_plan(&rows, &resolve, &yes, &old, &current);
        assert_eq!(plan.len(), 1);
        assert_eq!(plan[0].0.id, "rl");
        assert_eq!(plan[0].1, vec!["ACTIVE_EMBEDDING".to_string()]);

        assert!(
            respawn_plan(&rows, &resolve, &yes, &same, &current).is_empty(),
            "same env"
        );
        assert!(
            respawn_plan(&rows, &resolve, &no, &old, &current).is_empty(),
            "not ours"
        );
        for leave in [
            row("rl", ModuleStatus::Stopped, true, None),
            row("rl", ModuleStatus::Running, false, None),
            row("rl", ModuleStatus::Running, true, Some("p1")),
            row("cli-mod", ModuleStatus::Running, true, None),
        ] {
            assert!(
                respawn_plan(&[leave.clone()], &resolve, &yes, &old, &current).is_empty(),
                "{leave:?}"
            );
        }
    }

    /// End to end over launcher.db: a profile change after the spawn makes
    /// the next pass call the global start (stubbed — no container runtime),
    /// for both profiles the reranker serves.
    #[tokio::test]
    async fn a_profile_change_respawns_the_container_through_the_global_start() {
        let _state = vct_launcher_core::test_env::state_dir_guard_with(&[]);
        let db = Db::open().unwrap();
        db.insert_global_module_install("row-rl", "rl-follow-test", "1", "")
            .unwrap();
        db.set_global_module_status("rl-follow-test", ModuleStatus::Running, None)
            .unwrap();
        let m = manifest("rl-follow-test", "service");
        let resolve = move |id: &str| (id == "rl-follow-test").then(|| m.clone());
        let registered = |_: &str| true;
        let calls = Arc::new(Mutex::new(Vec::<String>::new()));
        let seen = calls.clone();
        let start: crate::module_supervisor::StartGlobal = Box::new(move |manifest, _id, _db| {
            let seen = seen.clone();
            Box::pin(async move {
                let embedding = current_env(manifest)
                    .into_iter()
                    .find(|(k, _)| k == "ACTIVE_EMBEDDING")
                    .map(|(_, v)| v)
                    .unwrap_or_default();
                record_spawn(&manifest.id, current_env(manifest));
                seen.lock().unwrap().push(embedding);
                Ok("rl-follow-test".to_string())
            })
        });

        let key = vct_launcher_core::active_embedding::APP_STATE_KEY_ACTIVE_EMBEDDING;
        db.app_state_set(key, "qwen3").unwrap();
        record_spawn(
            "rl-follow-test",
            current_env(&resolve("rl-follow-test").unwrap()),
        );
        assert!(
            follow_once(&db, &resolve, &registered, &start)
                .await
                .is_empty(),
            "no change yet"
        );

        db.app_state_set(key, "arctic").unwrap();
        assert_eq!(
            follow_once(&db, &resolve, &registered, &start).await,
            vec!["rl-follow-test"]
        );
        db.app_state_set(key, "qwen3").unwrap();
        assert_eq!(
            follow_once(&db, &resolve, &registered, &start).await,
            vec!["rl-follow-test"]
        );
        assert!(
            follow_once(&db, &resolve, &registered, &start)
                .await
                .is_empty(),
            "settled"
        );
        assert_eq!(
            *calls.lock().unwrap(),
            vec!["arctic".to_string(), "qwen3".to_string()]
        );
    }
}
