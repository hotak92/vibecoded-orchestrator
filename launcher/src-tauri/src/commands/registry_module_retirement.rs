// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! v0.2.106: what a module leaves behind when it moves from a REGISTRY image
//! (`install.method = "container_pull"`, the paid RL reranker up to v0.2.105)
//! to a BUNDLED build (`container_build`, built from this checkout).
//!
//! Called by `modules::install_module_for_project` once the bundled container
//! has STARTED (a migration that did not reach a running container retires
//! nothing — the old image is still the fallback). Three things, each tested
//! both ways (act + leave-alone):
//!
//! 1. **The registry image** (`<previous install.container.image>:<tag>`,
//!    several GB): removed with a plain `rmi` per tag — never forced, so an
//!    image a container still uses (even a stopped one) stays, and the
//!    refusal is only logged. Regenerable, not user data. Never the new
//!    bundled image (a repository equal to the new one is refused).
//! 2. **Launcher-placed default weights**: the download cache
//!    (`<vct_root>/modules/<id>/weights/`) and the per-project weights slots
//!    of the old layout (`<vct_root>/data/<id>/<slug>/state/`). Only files
//!    the ownership table (`vco_lib/rl_weights_ownership.toml`) calls
//!    MANAGED are removed — a symlink, or a copy with its marker (removed
//!    with it); every other file is the user's and stays.
//! 3. **The old per-project data dirs** (`<vct_root>/data/<id>/<slug>/state/`)
//!    are NEVER deleted or moved — they hold what the old container trained.
//!    When one still holds files, the install reports a notice naming it, so
//!    the user knows the data exists and that the bundled module does not
//!    read it (its own mounts are `<vct_root>/data/<id>/_bundled/…`, a name
//!    no project slug can take: slugs are `[a-z0-9-]`).

use std::path::{Path, PathBuf};
use std::process::Stdio;

use tokio::process::Command;
use vct_launcher_core::process::CommandExt as _;

use crate::commands::module_default_weights::{
    classify_weights_owner, managed_marker_path, managed_marker_suffix, WeightsOwner,
};
use crate::manifest::{InstallMethod, ModuleManifest};

/// What the retirement did (audited; `notices` reach the user).
#[derive(Debug, Default, Clone, PartialEq, Eq, serde::Serialize)]
pub struct RetirementReport {
    /// `repo:tag` references removed.
    pub images_removed: Vec<String>,
    /// `repo:tag` references the runtime refused to remove (still in use).
    pub images_kept: Vec<String>,
    /// Managed weights files (and their markers) removed.
    pub weights_removed: Vec<PathBuf>,
    /// The user's own files left in place (count).
    pub user_files_kept: usize,
    /// One line per old data dir that still holds files.
    pub notices: Vec<String>,
}

/// The registry image repository to retire when `previous` was a registry
/// install of the same module that `current` now builds locally; `None`
/// for every other pair (nothing to retire).
pub fn retired_registry_image(
    previous: &ModuleManifest,
    current: &ModuleManifest,
) -> Option<String> {
    if previous.id != current.id
        || previous.install.method != InstallMethod::ContainerPull
        || current.install.method != InstallMethod::ContainerBuild
    {
        return None;
    }
    let old = previous
        .install
        .container
        .as_ref()?
        .image
        .trim()
        .to_string();
    let new = current
        .install
        .container
        .as_ref()
        .map(|c| c.image.trim().to_string());
    if old.is_empty() || Some(&old) == new.as_ref() {
        return None;
    }
    Some(old)
}

/// The old layout's per-project weights/state dirs:
/// `<data_dir>/<module_id>/<slug>/state` for every slug present. Only
/// slug-shaped children count (`[a-z0-9-]+`, `db::slug`), so the bundled
/// module's own `_bundled/` mounts are never taken for old data.
pub fn legacy_state_dirs(data_dir: &Path, module_id: &str) -> Vec<PathBuf> {
    let root = data_dir.join(module_id);
    let Ok(entries) = std::fs::read_dir(&root) else {
        return Vec::new();
    };
    let slug_shaped = |n: &str| {
        !n.is_empty()
            && n.bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    };
    let mut out: Vec<PathBuf> = entries
        .filter_map(|e| e.ok())
        .filter(|e| slug_shaped(&e.file_name().to_string_lossy()))
        .map(|e| e.path().join("state"))
        .filter(|p| p.is_dir())
        .collect();
    out.sort();
    out
}

/// Remove the MANAGED weights files directly in `dir` (symlinks; copies
/// with their marker, marker included). Returns `(removed, user_files_kept)`.
/// Subdirectories and every other file are left alone.
pub fn remove_managed_weights(dir: &Path) -> (Vec<PathBuf>, usize) {
    let mut removed = Vec::new();
    let mut kept = 0usize;
    let Ok(entries) = std::fs::read_dir(dir) else {
        return (removed, kept);
    };
    let mut paths: Vec<PathBuf> = entries.filter_map(|e| e.ok()).map(|e| e.path()).collect();
    paths.sort();
    for p in paths {
        let Ok(meta) = std::fs::symlink_metadata(&p) else {
            continue;
        };
        if meta.is_dir() {
            continue;
        }
        let is_symlink = meta.file_type().is_symlink();
        let name = p
            .file_name()
            .map(|n| n.to_string_lossy().to_string())
            .unwrap_or_default();
        // A marker is judged with the file it marks, never on its own.
        if !is_symlink && name.ends_with(managed_marker_suffix()) {
            continue;
        }
        let marker = managed_marker_path(&p);
        let has_marker = !is_symlink && marker.is_file();
        match classify_weights_owner(is_symlink, has_marker) {
            WeightsOwner::Managed => match std::fs::remove_file(&p) {
                Ok(()) => {
                    if has_marker {
                        let _ = std::fs::remove_file(&marker);
                    }
                    removed.push(p);
                }
                Err(e) => {
                    tracing::warn!(
                        "[module_retirement] could not remove {}: {}",
                        p.display(),
                        e
                    );
                }
            },
            WeightsOwner::User => kept += 1,
        }
    }
    (removed, kept)
}

/// True when `dir` holds anything at all (files or subdirectories).
fn has_entries(dir: &Path) -> bool {
    std::fs::read_dir(dir)
        .map(|mut it| it.next().is_some())
        .unwrap_or(false)
}

/// `repo:tag` of every local image of `repo` (untagged ones skipped).
async fn list_repo_images(runtime: &str, repo: &str) -> Vec<String> {
    let out = Command::new(runtime)
        .silent()
        .args(["images", "--format", "{{.Repository}}:{{.Tag}}", "--filter"])
        .arg(format!("reference={}", repo))
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .await;
    let Ok(out) = out else { return Vec::new() };
    if !out.status.success() {
        return Vec::new();
    }
    let mut refs: Vec<String> = String::from_utf8_lossy(&out.stdout)
        .lines()
        .map(str::trim)
        .filter(|l| {
            l.rsplit_once(':')
                .is_some_and(|(r, t)| r == repo && !t.is_empty() && t != "<none>")
        })
        .map(str::to_string)
        .collect();
    refs.sort();
    refs.dedup();
    refs
}

/// Remove every tag of `repo` with a plain (non-forced) `rmi`.
async fn remove_repo_images(runtime: &str, repo: &str, report: &mut RetirementReport) {
    for r in list_repo_images(runtime, repo).await {
        let ok = Command::new(runtime)
            .silent()
            .args(["rmi", &r])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .await
            .map(|s| s.success())
            .unwrap_or(false);
        if ok {
            report.images_removed.push(r);
        } else {
            tracing::info!(
                "[module_retirement] {} kept (still in use, or the runtime refused)",
                r
            );
            report.images_kept.push(r);
        }
    }
}

/// The whole retirement for a module that just started from its bundled
/// build. `vct_root` is `<vct_root_dir>` (tests pass a tempdir); `runtime`
/// the container engine binary. A pair that is not a registry → bundled
/// migration retires nothing and returns an empty report.
pub async fn retire_registry_install(
    previous: &ModuleManifest,
    current: &ModuleManifest,
    runtime: &str,
    vct_root: &Path,
) -> RetirementReport {
    let mut report = RetirementReport::default();
    let Some(repo) = retired_registry_image(previous, current) else {
        return report;
    };
    remove_repo_images(runtime, &repo, &mut report).await;

    let module_id = current.id.as_str();
    let cache = vct_root.join("modules").join(module_id).join("weights");
    let (removed, kept) = remove_managed_weights(&cache);
    report.weights_removed.extend(removed);
    report.user_files_kept += kept;
    if cache.is_dir() && !has_entries(&cache) {
        let _ = std::fs::remove_dir(&cache);
    }

    for dir in legacy_state_dirs(&vct_root.join("data"), module_id) {
        let (removed, kept) = remove_managed_weights(&dir);
        report.weights_removed.extend(removed);
        report.user_files_kept += kept;
        if has_entries(&dir) {
            report.notices.push(format!(
                "{}: the data of the earlier (registry) {} install is kept at {} — the bundled \
                 module does not read it; delete it when you no longer need it.",
                current.name,
                module_id,
                dir.display()
            ));
        }
    }
    report
}

/// The side effects of the post-start retirement, injectable so the decision
/// in [`container_step_outcome`] is tested without an `AppHandle`, a
/// container engine or the launcher DB.
pub(crate) trait RetirementEffects {
    /// The container engine binary (`podman` / `docker`).
    async fn container_runtime(&self) -> Result<String, String>;
    /// Carry out the retirement (production: [`retire_registry_install`]).
    async fn retire(
        &self,
        previous: &ModuleManifest,
        current: &ModuleManifest,
        runtime: &str,
    ) -> RetirementReport;
    /// Log + audit a finished retirement.
    fn record(&self, report: &RetirementReport);
}

/// The production effects: the detected engine, the real `<vct_root_dir>`,
/// and an audit row in the launcher DB.
pub(crate) struct LiveRetirementEffects<'a> {
    pub db: &'a crate::db::Db,
    /// `None` for a global (machine-wide) install.
    pub project_id: Option<&'a str>,
    pub module_id: &'a str,
}

impl RetirementEffects for LiveRetirementEffects<'_> {
    async fn container_runtime(&self) -> Result<String, String> {
        crate::installer_engine::detect_container_runtime().await
    }

    async fn retire(
        &self,
        previous: &ModuleManifest,
        current: &ModuleManifest,
        runtime: &str,
    ) -> RetirementReport {
        retire_registry_install(previous, current, runtime, &crate::paths::vct_root_dir()).await
    }

    fn record(&self, report: &RetirementReport) {
        tracing::info!(
            "[modules] {}: registry install retired: {:?}",
            self.module_id,
            report
        );
        let _ = self.db.audit(
            "module_registry_install_retired",
            self.project_id,
            Some(self.module_id),
            &serde_json::to_value(report).unwrap_or_default(),
        );
    }
}

/// What the container step of an install hands to `module://install-complete`.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct ContainerStepOutcome {
    /// The started container (`Some` only when the start succeeded).
    pub container_name: Option<String>,
    /// Why the post-install start failed (`Some` = the install did not
    /// complete).
    pub start_error: Option<String>,
    /// Lines for the user (the retirement's kept-data notices).
    pub notices: Vec<String>,
}

/// The post-start decision of `modules::install_module_for_project`, which
/// is a thin shim over it: given the container-start result, the manifest
/// the install replaced (`previous`, read before `run_install`) and the new
/// one, retire the registry install's leftovers ONLY when the new container
/// started AND the pair is a registry → bundled move of the same module. A
/// failed start retires nothing — the old image stays the fallback. A
/// missing container engine is logged and retires nothing.
pub(crate) async fn container_step_outcome<E: RetirementEffects>(
    start: Result<String, String>,
    previous: Option<&ModuleManifest>,
    current: &ModuleManifest,
    effects: &E,
) -> ContainerStepOutcome {
    let name = match start {
        Ok(name) => name,
        Err(e) => {
            return ContainerStepOutcome {
                start_error: Some(e),
                ..Default::default()
            }
        }
    };
    let mut outcome = ContainerStepOutcome {
        container_name: Some(name),
        ..Default::default()
    };
    let Some(prev) = previous.filter(|p| retired_registry_image(p, current).is_some()) else {
        return outcome;
    };
    match effects.container_runtime().await {
        Ok(runtime) => {
            let report = effects.retire(prev, current, &runtime).await;
            effects.record(&report);
            outcome.notices = report.notices;
        }
        Err(e) => tracing::warn!(
            "[modules] {}: registry leftovers not retired (no runtime: {})",
            current.id,
            e
        ),
    }
    outcome
}

/// The `module://install-complete` payload of a run_install that succeeded
/// (`project_id` `None` = a global install). `success` is false when the
/// post-install container start failed; `notices` carry the retirement's
/// lines to the GUI toast.
pub fn install_complete_payload(
    project_id: Option<&str>,
    module_id: &str,
    outcome: &ContainerStepOutcome,
) -> serde_json::Value {
    serde_json::json!({
        "project_id": project_id,
        "module_id": module_id,
        "success": outcome.start_error.is_none(),
        "scope": if project_id.is_none() { "global" } else { "per_project" },
        "container_name": outcome.container_name,
        "error": outcome.start_error,
        "notices": outcome.notices,
    })
}

/// The install steps whose failure `install_module_for_project` logs.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InstallStep {
    /// `installer_engine::run_install` — fetch / pull / local image build.
    RunInstall,
    /// The post-install container start.
    ContainerStart,
}

impl InstallStep {
    fn as_str(self) -> &'static str {
        match self {
            Self::RunInstall => "run_install (fetch / pull / image build)",
            Self::ContainerStart => "post-install container start",
        }
    }
}

/// What `install_module_for_project` records when an install step fails:
/// the log line ([`log_install_step_failure`]) FIRST — so a DB that cannot
/// be written still leaves the reason on disk — then the install row flipped
/// to `error` with the reason as `last_error`, and for a failed container
/// start the `module_container_start_failed` audit row. The GUI events stay
/// with the caller (they need the `AppHandle`).
pub fn record_install_step_failure(
    db: &vct_launcher_core::db::Db,
    step: InstallStep,
    project_id: Option<&str>,
    module_id: &str,
    error: &str,
) -> Result<(), String> {
    use vct_launcher_core::db::models::ModuleStatus;
    log_install_step_failure(step, project_id, module_id, error);
    if step == InstallStep::ContainerStart {
        let _ = db.audit(
            "module_container_start_failed",
            project_id,
            Some(module_id),
            &serde_json::json!({
                "error": error,
                "scope": if project_id.is_none() { "global" } else { "per_project" },
            }),
        );
    }
    match project_id {
        None => {
            db.set_global_module_status(module_id, ModuleStatus::Error, Some(error.to_string()))
        }
        Some(pid) => {
            db.set_module_status(pid, module_id, ModuleStatus::Error, Some(error.to_string()))
        }
    }
}

/// v0.2.111: LOG a failed install step (launcher log), with the module, the
/// scope and the error text — the same text the toast and `last_error` show
/// (an engine's stderr tail at most; secrets reach a container only through
/// its environment, never this text). Before this a failed install left a
/// toast and a `last_error` the next install clears, and nothing on disk.
pub fn log_install_step_failure(
    step: InstallStep,
    project_id: Option<&str>,
    module_id: &str,
    error: &str,
) {
    tracing::error!(
        module_id,
        scope = if project_id.is_none() {
            "global"
        } else {
            "per_project"
        },
        project_id = project_id.unwrap_or("-"),
        step = step.as_str(),
        error,
        "[modules] install of {} failed at {}",
        module_id,
        step.as_str()
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    /// v0.2.111: both failing steps are LOGGED with the module, the scope,
    /// the step and the error text, and the row still records the reason.
    #[test]
    fn a_failed_install_step_is_logged_and_recorded() {
        let db = vct_launcher_core::db::Db::open_in_memory().unwrap();
        db.insert_global_module_install("g", "vct-rl-reranker", "0.3.2", "")
            .unwrap();
        db.insert_project(
            "p1",
            "P1",
            "/nonexistent/p1",
            vct_launcher_core::db::models::ProjectHost::Base,
            "p1",
        )
        .unwrap();
        db.insert_module_install("r2", "p1", "m2", "1", "").unwrap();
        let build_err =
            "podman build of localhost/vco-rl-reranker:0.3.2-cuda failed (exit 125): no space";

        let capture = vct_launcher_core::test_logs::LogCapture::start();
        record_install_step_failure(
            &db,
            InstallStep::RunInstall,
            None,
            "vct-rl-reranker",
            build_err,
        )
        .unwrap();
        record_install_step_failure(
            &db,
            InstallStep::ContainerStart,
            Some("p1"),
            "m2",
            "not starting: owned",
        )
        .unwrap();
        let global = db
            .get_global_module_install("vct-rl-reranker")
            .unwrap()
            .unwrap();
        assert_eq!(global.last_error.as_deref(), Some(build_err));
        let per_project = db.get_module_install("p1", "m2").unwrap().unwrap();
        assert_eq!(
            per_project.last_error.as_deref(),
            Some("not starting: owned")
        );
        let lines: Vec<String> = capture
            .lines()
            .into_iter()
            .filter(|l| l.contains("[modules] install of"))
            .collect();
        assert_eq!(lines.len(), 2, "{lines:#?}");
        assert!(
            lines[0].contains("install of vct-rl-reranker failed at run_install"),
            "{}",
            lines[0]
        );
        assert!(
            lines[0].contains("scope=global") && lines[0].contains("exit 125): no space"),
            "{}",
            lines[0]
        );
        assert!(
            lines[1].contains("post-install container start"),
            "{}",
            lines[1]
        );
        assert!(
            lines[1].contains("project_id=p1") && lines[1].contains("error=not starting: owned")
        );
    }

    fn manifest(method: &str, image: &str) -> ModuleManifest {
        let json = serde_json::json!({
            "manifest_version": 1,
            "id": "vct-rl-reranker",
            "name": "RL Reranker",
            "version": "0.3.1",
            "description": "x",
            "category": "core",
            "compatibility": { "hosts": ["base"] },
            "license": { "required": false },
            "install": {
                "method": method,
                "container": { "image": image, "tag_from_version": true,
                               "pull_token_endpoint": "https://example.org/x" },
                "scope": "global"
            },
            "runtime": { "type": "service" }
        });
        serde_json::from_value(json).expect("fixture manifest")
    }

    const OLD: &str = "ghcr.io/example/vct-rl-reranker";
    const NEW: &str = "localhost/vco-rl-reranker";

    #[test]
    fn only_a_registry_to_bundled_move_retires_an_image() {
        let pull = manifest("container_pull", OLD);
        let build = manifest("container_build", NEW);
        assert_eq!(retired_registry_image(&pull, &build).as_deref(), Some(OLD));
        // leave-alone: build -> build, pull -> pull, same repo, other module
        assert_eq!(retired_registry_image(&build, &build), None);
        assert_eq!(
            retired_registry_image(&pull, &manifest("container_pull", OLD)),
            None
        );
        assert_eq!(
            retired_registry_image(&manifest("container_pull", NEW), &build),
            None
        );
        let mut other = build.clone();
        other.id = "vct-other".into();
        assert_eq!(retired_registry_image(&pull, &other), None);
    }

    #[cfg(unix)]
    fn managed_and_user_files(dir: &Path) -> (PathBuf, PathBuf, PathBuf) {
        std::fs::create_dir_all(dir).unwrap();
        let target = dir.join("download.bin");
        std::fs::write(&target, b"w").unwrap();
        let link = dir.join("rl_model_qwen3_0.2.9.pt");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        let copy = dir.join("rl_model_arctic_0.2.9.pt");
        std::fs::write(&copy, b"c").unwrap();
        std::fs::write(managed_marker_path(&copy), b"").unwrap();
        let user = dir.join("rl_model_qwen3_local.pt");
        std::fs::write(&user, b"trained").unwrap();
        (link, copy, user)
    }

    #[cfg(unix)]
    #[test]
    fn managed_weights_go_and_the_users_own_files_stay() {
        let tmp = tempfile::tempdir().unwrap();
        let (link, copy, user) = managed_and_user_files(tmp.path());
        let (removed, kept) = remove_managed_weights(tmp.path());
        assert_eq!(removed, vec![copy.clone(), link.clone()]);
        assert!(!link.exists() && std::fs::symlink_metadata(&link).is_err());
        assert!(!copy.exists() && !managed_marker_path(&copy).exists());
        assert!(user.is_file(), "a user file is never removed");
        assert!(
            tmp.path().join("download.bin").is_file(),
            "an unmarked file is the user's"
        );
        assert_eq!(kept, 2);
    }

    /// A fake engine: `images` prints the listing file, `rmi <ref>` succeeds
    /// unless the ref is named in the in-use file, and every call is logged.
    #[cfg(unix)]
    fn fake_engine(dir: &Path, listing: &str, in_use: &str) -> PathBuf {
        use std::os::unix::fs::PermissionsExt;
        std::fs::write(dir.join("listing.txt"), listing).unwrap();
        std::fs::write(dir.join("in_use.txt"), in_use).unwrap();
        let script = dir.join("fake-engine");
        let body = format!(
            "#!/bin/sh\nD={d}\necho \"$*\" >> \"$D/calls.txt\"\ncase \"$1\" in\n  images) cat \
             \"$D/listing.txt\";;\n  rmi) grep -qx \"$2\" \"$D/in_use.txt\" && exit 1; exit 0;;\nesac\n",
            d = dir.display()
        );
        std::fs::write(&script, body).unwrap();
        let mut perms = std::fs::metadata(&script).unwrap().permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&script, perms).unwrap();
        script
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_migration_removes_the_registry_image_and_managed_weights_and_names_kept_data() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("vct");
        let cache = root.join("modules/vct-rl-reranker/weights");
        let (cache_link, _, _) = managed_and_user_files(&cache);
        std::fs::remove_file(cache.join("rl_model_qwen3_local.pt")).unwrap();
        std::fs::remove_file(cache.join("download.bin")).unwrap();
        let slug_state = root.join("data/vct-rl-reranker/proj/state");
        let (_, _, user) = managed_and_user_files(&slug_state);
        let empty_slug = root.join("data/vct-rl-reranker/global/state");
        std::fs::create_dir_all(&empty_slug).unwrap();
        // the bundled module's own mount: never old data, never touched
        let bundled_state = root.join("data/vct-rl-reranker/_bundled/state");
        let (bundled_link, _, _) = managed_and_user_files(&bundled_state);
        let engine = fake_engine(
            tmp.path(),
            &format!("{OLD}:0.2.9-cuda\n{OLD}:0.1.0\n{OLD}:<none>\nother/repo:1\n"),
            &format!("{OLD}:0.1.0\n"),
        );

        let report = retire_registry_install(
            &manifest("container_pull", OLD),
            &manifest("container_build", NEW),
            engine.to_str().unwrap(),
            &root,
        )
        .await;

        assert_eq!(report.images_removed, vec![format!("{OLD}:0.2.9-cuda")]);
        assert_eq!(report.images_kept, vec![format!("{OLD}:0.1.0")]);
        let calls = std::fs::read_to_string(tmp.path().join("calls.txt")).unwrap();
        assert!(
            !calls.contains("rmi -f") && !calls.contains("--force"),
            "never forced: {calls}"
        );
        assert!(
            !calls.contains("rmi other/repo"),
            "only the retired repository: {calls}"
        );
        assert!(std::fs::symlink_metadata(&cache_link).is_err());
        assert!(!cache.exists(), "an emptied download cache dir is removed");
        // the old data dirs stay, with the user's file; only the one with
        // content is named to the user
        assert!(user.is_file() && slug_state.is_dir() && empty_slug.is_dir());
        assert_eq!(report.notices.len(), 1, "{:?}", report.notices);
        assert!(
            std::fs::symlink_metadata(&bundled_link).is_ok(),
            "the bundled mount is left alone"
        );
        assert!(report.notices[0].contains(&slug_state.display().to_string()));
    }

    /// Observes every side effect `container_step_outcome` asks for.
    struct FakeEffects {
        runtime: Result<String, String>,
        notices: Vec<String>,
        calls: std::cell::RefCell<Vec<String>>,
    }

    impl FakeEffects {
        fn new(runtime: Result<&str, &str>, notices: &[&str]) -> Self {
            Self {
                runtime: runtime.map(str::to_string).map_err(str::to_string),
                notices: notices.iter().map(|s| s.to_string()).collect(),
                calls: Default::default(),
            }
        }
        fn calls(&self) -> Vec<String> {
            self.calls.borrow().clone()
        }
    }

    impl RetirementEffects for FakeEffects {
        async fn container_runtime(&self) -> Result<String, String> {
            self.calls.borrow_mut().push("runtime".into());
            self.runtime.clone()
        }
        async fn retire(
            &self,
            previous: &ModuleManifest,
            current: &ModuleManifest,
            runtime: &str,
        ) -> RetirementReport {
            self.calls.borrow_mut().push(format!(
                "retire {}:{} -> {}:{} via {}",
                previous.id,
                previous.install.container.as_ref().unwrap().image,
                current.id,
                current.install.container.as_ref().unwrap().image,
                runtime
            ));
            RetirementReport {
                notices: self.notices.clone(),
                ..Default::default()
            }
        }
        fn record(&self, report: &RetirementReport) {
            self.calls
                .borrow_mut()
                .push(format!("record {}", report.notices.len()));
        }
    }

    #[tokio::test]
    async fn started_registry_to_bundled_install_retires_the_old_install() {
        let pull = manifest("container_pull", OLD);
        let build = manifest("container_build", NEW);
        let fx = FakeEffects::new(Ok("podman"), &["kept data at /x"]);
        let out = container_step_outcome(Ok("vco-rl".into()), Some(&pull), &build, &fx).await;
        assert_eq!(
            fx.calls(),
            vec![
                "runtime".to_string(),
                format!("retire vct-rl-reranker:{OLD} -> vct-rl-reranker:{NEW} via podman"),
                "record 1".to_string(),
            ]
        );
        assert_eq!(
            out,
            ContainerStepOutcome {
                container_name: Some("vco-rl".into()),
                start_error: None,
                notices: vec!["kept data at /x".into()],
            }
        );
    }

    #[tokio::test]
    async fn a_failed_container_start_retires_nothing() {
        let pull = manifest("container_pull", OLD);
        let build = manifest("container_build", NEW);
        let fx = FakeEffects::new(Ok("podman"), &["kept data at /x"]);
        let out = container_step_outcome(Err("boom".into()), Some(&pull), &build, &fx).await;
        assert!(
            fx.calls().is_empty(),
            "no retirement after a failed start: {:?}",
            fx.calls()
        );
        assert_eq!(
            out,
            ContainerStepOutcome {
                container_name: None,
                start_error: Some("boom".into()),
                notices: vec![]
            }
        );
    }

    #[tokio::test]
    async fn no_registry_predecessor_or_another_module_retires_nothing() {
        let build = manifest("container_build", NEW);
        let mut other_pull = manifest("container_pull", OLD);
        other_pull.id = "vct-other".into();
        let previous: [Option<&ModuleManifest>; 3] = [None, Some(&build), Some(&other_pull)];
        for prev in previous {
            let fx = FakeEffects::new(Ok("podman"), &["n"]);
            let out = container_step_outcome(Ok("c".into()), prev, &build, &fx).await;
            assert!(
                fx.calls().is_empty(),
                "{:?}: {:?}",
                prev.map(|p| &p.id),
                fx.calls()
            );
            assert_eq!(out.container_name.as_deref(), Some("c"));
            assert!(out.notices.is_empty() && out.start_error.is_none());
        }
        // and with no container engine the migration is logged, not carried out
        let fx = FakeEffects::new(Err("no engine"), &["n"]);
        let out = container_step_outcome(
            Ok("c".into()),
            Some(&manifest("container_pull", OLD)),
            &build,
            &fx,
        )
        .await;
        assert_eq!(fx.calls(), vec!["runtime".to_string()]);
        assert!(out.notices.is_empty());
    }

    #[tokio::test]
    async fn the_retirement_notices_reach_the_install_complete_payload() {
        let pull = manifest("container_pull", OLD);
        let build = manifest("container_build", NEW);
        let fx = FakeEffects::new(Ok("podman"), &["kept A", "kept B"]);
        let out = container_step_outcome(Ok("vco-rl".into()), Some(&pull), &build, &fx).await;
        let p = install_complete_payload(Some("proj-1"), "vct-rl-reranker", &out);
        assert_eq!(p["notices"], serde_json::json!(["kept A", "kept B"]));
        assert_eq!(p["success"], true);
        assert_eq!(p["scope"], "per_project");
        assert_eq!(p["project_id"], "proj-1");
        assert_eq!(p["container_name"], "vco-rl");
        assert!(p["error"].is_null());

        let failed = container_step_outcome(Err("boom".into()), Some(&pull), &build, &fx).await;
        let p = install_complete_payload(None, "vct-rl-reranker", &failed);
        assert_eq!(p["success"], false);
        assert_eq!(p["error"], "boom");
        assert_eq!(p["scope"], "global");
        assert!(p["project_id"].is_null() && p["container_name"].is_null());
        assert_eq!(p["notices"], serde_json::json!([]));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn no_migration_touches_nothing() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("vct");
        let slug_state = root.join("data/vct-rl-reranker/proj/state");
        let (link, copy, user) = managed_and_user_files(&slug_state);
        let engine = fake_engine(tmp.path(), &format!("{OLD}:0.2.9-cuda\n"), "");
        let build = manifest("container_build", NEW);
        let report = retire_registry_install(&build, &build, engine.to_str().unwrap(), &root).await;
        assert_eq!(report, RetirementReport::default());
        assert!(
            !tmp.path().join("calls.txt").exists(),
            "the engine was never called"
        );
        assert!(std::fs::symlink_metadata(&link).is_ok() && copy.is_file() && user.is_file());
    }
}
