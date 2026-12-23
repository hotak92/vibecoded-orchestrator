// SPDX-License-Identifier: AGPL-3.0-or-later
//! Shared builder for `python -m vco_lib.<module>` subprocess spawns.
//!
//! ## Why this module exists (v0.2.77 Part 7c task 2)
//!
//! The launcher shells out to `python -m vco_lib.<module>` from many
//! command files. The genuinely drift-prone, subtle part of that pattern
//! is NOT the `-m vco_lib.<module>` argv (that is one obvious line per
//! site) — it is the **env sandbox**: `env_clear()` followed by a hand-
//! curated ALLOWLIST of environment keys re-injected one by one so that
//!
//!   * per-launcher quirks (an inherited `KG_COLLECTION` from the
//!     launcher's own `.claude/env`, a stray `PROJECT_NAME`, …) do NOT
//!     leak into the child and disrupt the Python-side resolver, AND
//!   * the handful of keys the child legitimately needs
//!     (`PATH`, `VCT_STATE_DIR`, `VCT_HUB_PORT`, `VCT_HUB_TOKEN`,
//!     `VCT_INSTALL_ROOT`, temp dirs, and the home-dir keys that make
//!     `~/.vct/launcher.db` resolvable) still reach it.
//!
//! That allowlist is exactly the kind of list that silently drifts when
//! copy-pasted: add a key at one call-site, forget the others, and one
//! spawn resolves the DB while another can't. The canonical instance is
//! `projects_v2::apply_project_env_via_python` (the config-projection
//! writer). This module lifts its `env_clear` + re-injection block into
//! one home so future `-m vco_lib.<module>` spawns that need the same
//! sandbox call [`reinject_minimal_env`] instead of re-deriving the
//! allowlist.
//!
//! ## What is deliberately NOT here
//!
//! Not every `python -m vco_lib.<module>` spawn wants an `env_clear`
//! sandbox. The `project_init` subcommand spawns (bootstrap-collections,
//! install-bundle, migrate-*, drop-collections) INHERIT the full parent
//! env and set `.current_dir(orchestrator_root)` so the in-tree
//! `vco_lib` namespace package resolves; they are a different shape and
//! are intentionally left on their own env plumbing. Likewise the
//! wrapper-script spawns (codegraph analyzer, kg-sync, kg-summary) and
//! the inline `-c` deferral emitters do not use `-m vco_lib` at all.
//! This module targets ONLY the env-sandbox shape.
//!
//! ## `.silent()` note
//!
//! Callers own the `Command` and its `.silent()` marker (the
//! `command_silent_gate` integration test scans by path, and this file
//! is in scope). [`reinject_minimal_env`] takes a `&mut Command` that
//! the caller has already built with `.silent()`. The spawns this module
//! makes itself (all v0.2.97, all through the shared transport
//! `run_vco_lib_json`) each build their `Command` with `.silent()` on the
//! same line:
//!
//!   * `vco_lib.config_projection` — [`write_settings_env_block`],
//!     [`strip_proven_secret_values`];
//!   * `vco_lib.unregister_env` — [`strip_routing_env_keys`] (the
//!     unregister's `.claude/env` + JSON env-block routing-key strip);
//!   * `vco_lib.env_projection_check` — [`read_settings_env_blocks`];
//!   * `vco_lib.hooks_settings` — [`list_settings_hooks`];
//!   * `vco_lib.packs` — [`packs_status`] (v0.2.101: the packs catalogue
//!     read behind the launcher's Packs tab; the pack TOGGLE is not a
//!     bridge verb — it shells the ordinary `install-bundle` engine, see
//!     `commands::packs_cmd`);
//!   * `vco_lib.env_template` — [`apply_project_env_template`],
//!     [`write_project_env_reference`], [`strip_project_env_keys`],
//!     [`repair_project_env_kg`], [`sentinel_project_env_keys`] (the project
//!     `.env`'s one writer) and the read-only
//!     [`read_project_env_assignment`];
//!   * `vco_lib.compose_env` — [`set_infrastructure_env_key_using`] (the one writer
//!     of `infrastructure/.env`);
//!   * `vco_lib.telemetry_switch` — [`telemetry_master`] (v0.2.111: the
//!     telemetry master switch, the `VCT_TELEMETRY` line of the orchestrator's
//!     `.env` — its one resolver and one writer);
//!   * `VCThelpers.telemetry consent` — [`telemetry_consent`] (v0.2.111: the
//!     per-category consent of `~/.vibecoded/config.json` — its one writer,
//!     which also discards a withdrawn category's queued events);
//!   * `vco_lib.service_endpoints` — [`service_endpoint_candidates`] and
//!     [`service_endpoint_verb`] (v0.2.97: candidate detection and the
//!     `adopt` / `use-vco-copy` / `hand-to-vco` verbs — the
//!     `service_endpoints` rows' one writer);
//!   * `vco_lib.codegraph_extra_overlap` — [`codegraph_extra_overlap`]
//!     (v0.2.102 W6-CGD: may a folder be a project's extra code folder? The
//!     one overlap rule the analyzer and the automatic refresh also use).

use std::path::Path;
use std::process::Command;
use std::time::Duration;

use vct_launcher_core::db::Db;
use vct_launcher_core::process::CommandExt as _;

/// Clear the child's inherited environment and re-inject ONLY the
/// allowlisted keys that a `python -m vco_lib.<module>` subprocess needs.
///
/// This is the canonical env sandbox for launcher → `vco_lib` spawns.
/// Mutates `cmd` in place (chaining is inconvenient because `env_clear`
/// / `env` return `&mut Command`, and the caller usually already holds a
/// `let mut cmd`).
///
/// The allowlist (kept in ONE place so it can't drift across call-sites):
///   * `PATH` — the child needs it to find `python`'s own helpers.
///   * the shared home/temp/system family from the ONE child-env table
///     (`vct-launcher-core services::child_env`, R12-bis P2-1) —
///     `TEMP`/`TMP`/`TMPDIR` so the child's atomic-write tempfiles land
///     somewhere writable (Windows + macOS especially), plus `HOME`
///     (POSIX) or the Windows `USERPROFILE` family with
///     `SYSTEMROOT`/`COMSPEC` — so the `~/.vct/launcher.db` fallback
///     resolves AND a Windows `python.exe` child initializes at all.
///     The same table serves `runtime_verdict`'s decide child and the
///     module-plane reserved-name check.
///   * `VCT_STATE_DIR` — launcher-state root override (else the resolver
///     falls back to `~/.vct/`).
///   * `VCT_HUB_PORT` / `VCT_HUB_TOKEN` — hub-aware resolver hints.
///   * `VCT_INSTALL_ROOT` — so `python -m vco_lib...` resolves `vco_lib`
///     as an implicit-namespace package from the orchestrator clone
///     (`vco_lib` is NOT pip-installed).
///
/// Anything NOT on this list (e.g. an inherited `KG_COLLECTION`) is
/// dropped by the preceding `env_clear`, which is the whole point.
///
/// No endpoint travels (v0.2.97): the child's `vco_lib.service_endpoints`
/// reads the SAME `service_endpoints` rows in the same launcher.db this
/// process resolves from, so there is nothing to hand over. (Until the rows
/// existed the launcher handed its `VCT_WEAVIATE_URL` / `vct-config.toml`
/// statement across as `VCT_WEAVIATE_URL`; neither is a resolver input now,
/// and an env hand-off is exactly how one process's view leaked into
/// another's.)
pub fn reinject_minimal_env(cmd: &mut Command) {
    cmd.env_clear();

    // The shared home/temp/system family — ONE table, same keys the
    // decide child and the module-plane spawn sites receive. A key is
    // re-injected only when present in the parent env; a missing key
    // stays missing (never re-injected as empty), preserving the
    // "absent means absent" contract the Python resolver relies on.
    vct_launcher_core::services::child_env::reinject_std(cmd);

    // This sandbox's per-caller extras: the vco_lib resolver hints.
    for key in [
        "VCT_STATE_DIR",
        "VCT_HUB_PORT",
        "VCT_HUB_TOKEN",
        "VCT_INSTALL_ROOT",
    ] {
        if let Ok(v) = std::env::var(key) {
            cmd.env(key, v);
        }
    }
}

/// Resolve the orchestrator clone root for a `vco_lib` spawn, DB-cache
/// first. Thin pass-through to the canonical Rust resolver
/// (`commands::installer::resolve_orchestrator_root` →
/// `vct_launcher_core::services::install_root`) so bridge callers don't each
/// reach into `commands::installer`.
///
/// v0.2.100 WP-02 (L2-F07): inside the `install.py --update` window this
/// answers from the process-level cache (set at every good launcher.db read)
/// instead of walking-or-None, so a Python child spawned during the window
/// gets the SAME `--orchestrator-root` it would get outside it.
///
/// Returns `None` only when no clone is discoverable at all — callers should
/// then OMIT any `--orchestrator-root` flag (the Python CLI defaults it to
/// `None`), never pass an empty string.
pub fn resolve_orchestrator_root(db: &Db) -> Option<std::path::PathBuf> {
    crate::commands::installer::resolve_orchestrator_root(db)
}

/// Wall-clock cap for ONE short `python -m vco_lib.<verb>` spawn — the
/// cold-start verb class: a fresh interpreter, the `vco_lib` import, one
/// small file read or read-modify-write, one JSON reply. Every
/// [`run_vco_lib_json`] verb shares it — the settings env-block edits and
/// strips, `unregister_env`, the `env_projection_check` read, the settings
/// hooks reader, the project `.env` template verbs and the infrastructure
/// `.env` key write — and so does [`packs_status`]. (Longer verbs carry
/// their own bound: [`VCO_LIB_ENV_PROJECTION_TIMEOUT`], the bundle backup,
/// the service-endpoint verbs.)
///
/// The happy path is ~150 ms; almost all of it is interpreter + import
/// start-up, and that is exactly the part a third-party machine can stretch
/// by orders of magnitude — an antivirus scanning every `.pyc` on first
/// import, a cold page cache, a slow or network-mounted disk. Before
/// v0.2.101 these verbs were capped at 30 s, the same dev-machine ceiling
/// the env projection was lifted from (review N4: one policy for the class,
/// one constant, not one per call site).
///
/// Why 120 s, not the projection's 300 s
/// ([`VCO_LIB_ENV_PROJECTION_TIMEOUT`]): these verbs are INTERACTIVE — a
/// GUI read or a single-file edit a user is looking at — and several run
/// in loops or inline, so the cap is also the longest a genuinely stuck
/// child can hold the user before an actionable error. 120 s is ~800× the
/// happy path (ample room for a cold, AV-scanned start) while still
/// surfacing a wedged child within a minute or two. The projection is a
/// whole-project re-render whose kill leaves a project half-applied, and it
/// runs off the async runtime (F3), so it buys the longer bound.
pub(crate) const VCO_LIB_SHORT_VERB_TIMEOUT: Duration = Duration::from_secs(120);

/// Wall-clock cap for one `python -m vco_lib.config_projection apply` — the
/// per-project env re-render (`projects_v2::refresh_project_env_with_db`,
/// which every all-projects refresh runs once per project). v0.2.101 owner
/// ruling 2026-10-06: generous for slow hardware — the happy path is
/// ~150 ms, but a third-party machine with a slow disk, AV-scanned Python
/// startup or a cold page cache must not have a legitimate apply killed;
/// 300 s is 2000× the happy path and still surfaces a genuinely stuck
/// process within one user's patience. Lives beside
/// [`VCO_LIB_SHORT_VERB_TIMEOUT`] so the two policies for `-m vco_lib`
/// spawns are read, and changed, together.
pub(crate) const VCO_LIB_ENV_PROJECTION_TIMEOUT: Duration = Duration::from_secs(300);

/// The stdin request `python -m vco_lib.config_projection write-env-block`
/// reads: the values to set, and the full key set the caller owns (an owned
/// key absent from `pairs` is REMOVED). Pure, so the wire shape is testable
/// without a Python interpreter.
pub fn build_write_env_block_request(pairs: &[(&str, String)], owned_keys: &[&str]) -> String {
    let set: serde_json::Map<String, serde_json::Value> = pairs
        .iter()
        .map(|(k, v)| ((*k).to_string(), serde_json::Value::String(v.clone())))
        .collect();
    serde_json::json!({ "set": set, "owned_keys": owned_keys }).to_string()
}

/// The stdin request the unregister's strips read (`vco_lib.unregister_env
/// strip-routing`, `vco_lib.env_template strip`): the key NAMES in scope.
pub fn build_strip_env_keys_request(keys: &[&str]) -> String {
    serde_json::json!({ "keys": keys }).to_string()
}

/// v0.2.97: set / strip a launcher-owned key set in one JSON env surface
/// (`claude_settings_json` = `<folder>/.claude/settings.json` `env`,
/// `vscode_settings_json` = `<folder>/.vscode/settings.json`
/// `claude-code.env`) through the ONE implementation,
/// `vco_lib.config_projection.write_env_block`.
///
/// Why a subprocess (A-tier) rather than a Rust copy: the Rust copies of this
/// read-merge-write are how the destroy-on-unparseable defect lived on after
/// the Python writer was fixed — an unparseable `.claude/settings.json` was
/// replaced with `{}` plus the block. The Python side refuses such a file
/// (byte-identical, a `settings_write_refused_<surface>` deferral in the
/// project's ledger), edits a JSONC file in place, and keeps the strict-JSON
/// byte layout this launcher always wrote. A refusal comes back as `Err`
/// carrying the Python message, so the caller's warning surface shows it.
///
/// `root` is the orchestrator clone root when the caller knows it: it
/// becomes the child's cwd, so `python -m vco_lib` imports the checkout's
/// package ahead of anything else on `sys.path` (the rule the hooks editor
/// documents); `None` falls back to the project folder.
pub fn write_settings_env_block(
    root: Option<&Path>,
    project_folder: &Path,
    surface: &str,
    pairs: &[(&str, String)],
    owned_keys: &[&str],
) -> Result<Vec<String>, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.config_projection")
        .arg("write-env-block")
        .arg("--project-folder")
        .arg(project_folder)
        .arg("--surface")
        .arg(surface);
    let body = build_write_env_block_request(pairs, owned_keys);
    run_env_block_command(cmd, &python, root, project_folder, &body, "written")
}

/// v0.2.97 (review R6): the unregister's routing-key strip for
/// `.claude/env` and both JSON env blocks — `python -m vco_lib.unregister_env
/// strip-routing` (stdin `{"keys": [...]}`). VCO's `.claude/env` block goes
/// whole; elsewhere a key goes only when its value equals what VCO projects
/// for `project_id` (resolved from the launcher DB with `root` as the
/// orchestrator root — the refresh's own resolution — so call it BEFORE the
/// project's row is deleted). Returns the whole `ok: true` reply: `removed` /
/// `left` `{file: [KEY]}`, `projection` `"resolved"|"unavailable"`,
/// `projection_error`, `errors` — names only, never a value. Superseded the
/// by-name `config_projection strip-env-keys` spawn and a Rust `.claude/env`
/// rewrite.
pub fn strip_routing_env_keys(
    root: Option<&Path>,
    project_folder: &Path,
    project_id: Option<&str>,
    keys: &[&str],
) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.unregister_env")
        .arg("strip-routing")
        .arg("--project-folder")
        .arg(project_folder);
    if let Some(id) = project_id {
        cmd.arg("--project-id").arg(id);
    }
    if let Some(r) = root {
        cmd.arg("--orchestrator-root").arg(r);
    }
    let body = build_strip_env_keys_request(keys);
    run_vco_lib_json(cmd, &python, root, project_folder, &body, parse_ok_reply)
}

/// v0.2.97: remove from `project_folder`'s env files the secret values VCO
/// can PROVE it wrote, and report the rest — `python -m
/// vco_lib.config_projection strip-proven-secret-values`. Returns the whole
/// `ok: true` reply: `removed` `{file: [KEY]}`, `left` `{file: {KEY:
/// verdict}}`, `reasons` `{verdict: sentence}`, `errors` `[message]` — key
/// names, verdicts and wording only, never a value (the comparison with the
/// stored value happens inside the child, through the hub). The unregister
/// flow acts on it (`projects_v2::strip_proven_secret_values`).
pub fn strip_proven_secret_values(
    root: Option<&Path>,
    project_folder: &Path,
) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.config_projection")
        .arg("strip-proven-secret-values")
        .arg("--project-folder")
        .arg(project_folder);
    run_vco_lib_json(cmd, &python, root, project_folder, "", parse_ok_reply)
}

/// v0.2.106 ("Remove project"): remove from `project_folder` what is VCO's
/// and only that — `python -m vco_lib.unregister_files purge`, the ONE home
/// of the decision (manifest-hash evidence for shipped files, exact-spelling
/// identity for hook registrations, VCO's runtime namespaces, its
/// `.git/info/exclude` blocks). Returns the whole `ok: true` reply:
/// `removed` / `kept_modified` `[rel]`, `kept` `["<rel> — <reason>"]`,
/// `settings_removed` `[str]`, `errors` `[str]` — names only.
pub fn purge_vco_project_files(
    root: Option<&Path>,
    project_folder: &Path,
) -> Result<serde_json::Value, String> {
    run_project_file_purge(root, project_folder, false)
}

/// v0.2.106 (review L7): what [`purge_vco_project_files`] WOULD remove —
/// the same Python call with `--dry-run`, which changes nothing. The
/// terminal Remove prints it before asking "are you sure?".
pub fn preview_vco_project_files(
    root: Option<&Path>,
    project_folder: &Path,
) -> Result<serde_json::Value, String> {
    run_project_file_purge(root, project_folder, true)
}

fn run_project_file_purge(
    root: Option<&Path>,
    project_folder: &Path,
    dry_run: bool,
) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.unregister_files")
        .arg("purge")
        .arg("--project-folder")
        .arg(project_folder);
    if let Some(r) = root {
        cmd.arg("--orchestrator-root").arg(r);
    }
    if dry_run {
        cmd.arg("--dry-run");
    }
    run_vco_lib_json(cmd, &python, root, project_folder, "", |out, err| {
        parse_ok_reply_named("project file purge", out, err)
    })
}

/// Bound on one `vco_lib.git_bundle_backup create` (two git steps, each
/// bounded at 600 s on the Python side).
const BUNDLE_BACKUP_TIMEOUT: Duration = Duration::from_secs(1260);

/// v0.2.100 F-W3-13: save `refs` of `repo` to `<backups_dir>/<name>` and
/// VERIFY it — `python -m vco_lib.git_bundle_backup create --json`, the ONE
/// home of the create + verify + partial-cleanup sequence (also called by
/// `vco_lib.hard_cut`). `refs` are `git bundle create` rev-list arguments
/// (branch names, `^<excluded>`). `Ok(path)` only for a bundle that exists
/// and verifies; on `Err` the helper already removed any partial file.
/// Blocking (bounded): an async caller runs it through `spawn_blocking`.
pub fn create_verified_bundle(
    repo: &Path,
    backups_dir: &Path,
    name: &str,
    refs: &[&str],
) -> Result<std::path::PathBuf, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.git_bundle_backup")
        .arg("create")
        .arg("--repo")
        .arg(repo)
        .arg("--dir")
        .arg(backups_dir)
        .arg("--name")
        .arg(name)
        .arg("--json");
    for r in refs {
        // `--ref=<value>`: a value starting with `-` (`--all`) must not be
        // read as an option.
        cmd.arg(format!("--ref={r}"));
    }
    let reply = run_vco_lib_json_with_timeout(
        cmd,
        &python,
        Some(repo),
        repo,
        "",
        BUNDLE_BACKUP_TIMEOUT,
        parse_ok_reply,
    )?;
    reply
        .get("path")
        .and_then(serde_json::Value::as_str)
        .map(std::path::PathBuf::from)
        .ok_or_else(|| "git_bundle_backup reported success without a path".to_string())
}

/// Bound on one `vco_lib.update_autostash` verb: a few git steps (each bounded
/// at 600 s on the Python side) and under 8 s of retry waits.
const UPDATE_AUTOSTASH_TIMEOUT: Duration = Duration::from_secs(1260);

/// v0.2.113: what a git operation's `--autostash` kept is put back, or
/// reported (`python -m vco_lib.update_autostash settle`, the one home).
/// `before_tip`: the stash tip before the operation (`none` = empty stash);
/// `created`: the autostash commit git named. `late`: some time has passed, so
/// what the stash does not list is reported, not applied. Blocking (bounded), like the
/// two verbs below: an async caller runs them through `spawn_blocking`.
pub fn update_autostash_settle(
    repo: &Path,
    before_tip: Option<&str>,
    created: Option<&str>,
    late: bool,
) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.update_autostash")
        .arg("settle")
        .arg("--folder")
        .arg(repo)
        .arg("--json");
    if let Some(tip) = before_tip {
        cmd.arg("--before-tip").arg(tip);
    }
    if let Some(sha) = created {
        cmd.arg("--created").arg(sha);
    }
    if late {
        cmd.arg("--late");
    }
    run_update_autostash(cmd, &python, repo)
}

/// Drop exactly the stash entry `sha` (`update_autostash drop`).
pub fn update_autostash_drop(repo: &Path, sha: &str) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.update_autostash")
        .arg("drop")
        .arg("--folder")
        .arg(repo)
        .arg("--sha")
        .arg(sha)
        .arg("--json");
    run_update_autostash(cmd, &python, repo)
}

/// List what is kept and refresh the ledger (`update_autostash report`).
pub fn update_autostash_report(repo: &Path) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.update_autostash")
        .arg("report")
        .arg("--folder")
        .arg(repo)
        .arg("--json");
    run_update_autostash(cmd, &python, repo)
}

fn run_update_autostash(
    cmd: Command,
    python: &Path,
    repo: &Path,
) -> Result<serde_json::Value, String> {
    run_vco_lib_json_with_timeout(
        cmd,
        python,
        Some(repo),
        repo,
        "",
        UPDATE_AUTOSTASH_TIMEOUT,
        |out, err| parse_ok_reply_named("restoring your local changes", out, err),
    )
}

/// v0.2.97: the env objects of each folder's JSON env surfaces
/// (`claude_settings_json`, `vscode_settings_json`), read by the ONE JSONC
/// reader — `python -m vco_lib.env_projection_check read-env`. The launcher's
/// own readers of these blocks used a strict JSON parse, so a settings.json
/// with a comment or a trailing comma (which Claude Code and VS Code accept)
/// read as a parse error.
///
/// Returns `{folder: {surface: {"status", "path", "env", "error"}}}` exactly as
/// the Python side builds it (`read_json_env_blocks`); `status` is `ok`,
/// `missing` or `unreadable`. One spawn for any number of folders.
pub fn read_settings_env_blocks(
    root: Option<&Path>,
    project_folders: &[&Path],
) -> Result<serde_json::Map<String, serde_json::Value>, String> {
    let first = project_folders
        .first()
        .ok_or_else(|| "read_settings_env_blocks: no folder given".to_string())?;
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.env_projection_check")
        .arg("read-env");
    for folder in project_folders {
        cmd.arg("--project-folder").arg(folder);
    }
    let reply = run_vco_lib_json(cmd, &python, root, first, "", parse_ok_reply)?;
    match reply.get("folders") {
        Some(serde_json::Value::Object(map)) => Ok(map.clone()),
        _ => Err(format!("read-env reply has no `folders` object: {}", reply)),
    }
}

/// The env object `read-env` returned for `surface` of `folder`, or the
/// reason there is none: `Ok(None)` for a missing file, `Err(message)` for a
/// file that exists but could not be read.
pub fn env_block_of(
    blocks: &serde_json::Map<String, serde_json::Value>,
    folder: &Path,
    surface: &str,
) -> Result<Option<serde_json::Map<String, serde_json::Value>>, String> {
    let row = blocks
        .get(&folder.display().to_string())
        .and_then(|f| f.get(surface))
        .ok_or_else(|| {
            format!(
                "read-env returned nothing for {} {}",
                folder.display(),
                surface
            )
        })?;
    match row.get("status").and_then(serde_json::Value::as_str) {
        Some("ok") => Ok(Some(
            row.get("env")
                .and_then(serde_json::Value::as_object)
                .cloned()
                .unwrap_or_default(),
        )),
        Some("missing") => Ok(None),
        _ => Err(row
            .get("error")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("unreadable")
            .to_string()),
    }
}

/// v0.2.97 (R4 F32h): every hook entry of `<folder>/.claude/settings.json`,
/// read by the ONE JSONC reader — `python -m vco_lib.hooks_settings list
/// --with-items` (the verb the Hooks tab lists through). The `project_hooks`
/// mirror calls this only when a strict parse fails, so a settings.json with
/// a comment or a trailing comma (valid for Claude Code) is mirrored instead
/// of skipped. Each entry carries `event`, `matcher`, `command`,
/// `timeout_seconds` and the whole inner hook object as `item`. `Err` names
/// why the file could not be read (a broken file stays unmirrored, visibly).
pub fn list_settings_hooks(
    root: Option<&Path>,
    project_folder: &Path,
) -> Result<Vec<serde_json::Value>, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.hooks_settings")
        .arg("list")
        .arg("--with-items")
        .arg("--project-folder")
        .arg(project_folder);
    run_vco_lib_json(cmd, &python, root, project_folder, "", |out, err| {
        let text = String::from_utf8_lossy(out);
        let reply: serde_json::Value = serde_json::from_str(text.trim()).map_err(|e| {
            format!(
                "hooks list produced unreadable output ({}). stdout: {} stderr: {}",
                e,
                text.trim(),
                String::from_utf8_lossy(err).trim()
            )
        })?;
        if reply.get("ok").and_then(serde_json::Value::as_bool) != Some(true) {
            return Err(reply
                .get("error")
                .and_then(serde_json::Value::as_str)
                .unwrap_or("the hooks reader refused the file")
                .to_string());
        }
        Ok(reply
            .get("hooks")
            .and_then(serde_json::Value::as_array)
            .cloned()
            .unwrap_or_default())
    })
}

/// The launcher-resolved service ports a project `.env`'s managed block
/// renders (`ProjectEnvSettings`: app_state overrides / adopted services),
/// forwarded to the Python resolver, whose own defaults are the stock ports.
/// v0.2.101 (catalogue plan §3.6): the packs catalogue for one project —
/// `python -m vco_lib.packs status --folder <path> --json`. The ONE home of
/// this spawn (moved out of `commands::packs_cmd` per the L3 review's
/// one-home rule for `-m vco_lib` verbs). Python is the SSOT — it reads
/// `templates/packs/packs.toml` + the project manifest's `packs` map; Rust
/// parses only the JSON. Returns the WHOLE `ok: true` reply
/// (`{"ok": true, "packs": […]}`); the packs-specific shaping into
/// `commands::packs_cmd::PackInfo` lives with the command, in the pure
/// `parse_packs_status_reply` (the committed cross-lane fixture is
/// `tests/fixtures/packs_status_contract.json` — lane L1's Python emitter
/// tests against the same file). A refusal or crash is `Err` carrying the
/// child's own message, prefixed "packs status".
pub fn packs_status(root: &Path, project_folder: &Path) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.packs")
        .arg("status")
        .arg("--folder")
        .arg(project_folder)
        .arg("--json");
    reinject_minimal_env(&mut cmd);
    cmd.current_dir(root);
    let done = match vct_launcher_core::process::output_bounded(
        &mut cmd,
        None,
        // One committed toml + the project manifest — a short cold-start
        // verb like the rest (review N4).
        VCO_LIB_SHORT_VERB_TIMEOUT,
    ) {
        Ok(done) => done,
        Err(vct_launcher_core::process::BoundedError::Spawn(e)) => {
            return Err(format!(
                "packs status: spawn failed (python={}): {}",
                python.display(),
                e
            ))
        }
        Err(vct_launcher_core::process::BoundedError::TimedOut { after, stderr, .. }) => {
            return Err(format!(
                "packs status: timed out after {} s. stderr: {}",
                after.as_secs(),
                String::from_utf8_lossy(&stderr).trim()
            ))
        }
        Err(vct_launcher_core::process::BoundedError::Wait(e)) => {
            return Err(format!("packs status: wait failed: {}", e))
        }
    };
    parse_ok_reply_named("packs status", &done.stdout, &done.stderr)
}

/// v0.2.105: is this project's PRIMARY KG binding the SHARED collection? —
/// `python -m vco_lib.kg_primary_shared status --project-id … --json`, the ONE
/// detection rule (rule A: the Python implementation the doctor and the
/// registry clear probe also use; nothing is mirrored here). Returns the
/// `ok: true` reply (`bound_to_shared`, `bound`, `expected`,
/// `expected_is_shared`); an unreadable launcher.db or a child that cannot run
/// is an `Err` — the Identity tab then shows no verdict rather than a guess.
/// With `candidate` the reply is instead `candidate_is_shared` for that class
/// name (the binding writers' pre-write check).
pub fn kg_primary_shared_status(
    root: &Path,
    project_id: &str,
    candidate: Option<&str>,
) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.kg_primary_shared")
        .arg("status")
        .arg("--project-id")
        .arg(project_id)
        .arg("--json");
    if let Some(name) = candidate {
        cmd.arg("--candidate").arg(name);
    }
    reinject_minimal_env(&mut cmd);
    cmd.current_dir(root);
    let done = match vct_launcher_core::process::output_bounded(
        &mut cmd,
        None,
        VCO_LIB_SHORT_VERB_TIMEOUT,
    ) {
        Ok(done) => done,
        Err(vct_launcher_core::process::BoundedError::Spawn(e)) => {
            return Err(format!(
                "kg primary status: spawn failed (python={}): {}",
                python.display(),
                e
            ))
        }
        Err(vct_launcher_core::process::BoundedError::TimedOut { after, stderr, .. }) => {
            return Err(format!(
                "kg primary status: timed out after {} s. stderr: {}",
                after.as_secs(),
                String::from_utf8_lossy(&stderr).trim()
            ))
        }
        Err(vct_launcher_core::process::BoundedError::Wait(e)) => {
            return Err(format!("kg primary status: wait failed: {}", e))
        }
    };
    parse_ok_reply_named("kg primary status", &done.stdout, &done.stderr)
}

/// v0.2.106: the longest a pre-move Weaviate snapshot may take — the Python
/// side's own default bound (`VCT_WEAVIATE_SNAPSHOT_TIMEOUT_S`, 1800 s: a large
/// data folder loads for minutes on a slow disk) plus the container stop/start
/// around it.
pub(crate) const VCO_LIB_WEAVIATE_SNAPSHOT_TIMEOUT: Duration = Duration::from_secs(40 * 60);

/// v0.2.106: before the launcher runs VCO's compose on Weaviate's data itself
/// (the volume migration), take the raft snapshot that keeps Weaviate 1.37's
/// replay from dropping live collections —
/// `python -m vco_lib.weaviate_raft_guard prepare --root … --json`, the ONE
/// rule (rule A). `Ok` = nothing to do or the snapshot was taken; `Err` names
/// why the move must not run (nothing was removed; the old container was
/// started again).
pub fn weaviate_upgrade_prepare(root: &Path) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.weaviate_raft_guard")
        .arg("prepare")
        .arg("--root")
        .arg(root)
        .arg("--json");
    reinject_minimal_env(&mut cmd);
    cmd.current_dir(root);
    let done = match vct_launcher_core::process::output_bounded(
        &mut cmd,
        None,
        VCO_LIB_WEAVIATE_SNAPSHOT_TIMEOUT,
    ) {
        Ok(done) => done,
        Err(vct_launcher_core::process::BoundedError::Spawn(e)) => {
            return Err(format!(
                "weaviate snapshot check: spawn failed (python={}): {}",
                python.display(),
                e
            ))
        }
        Err(vct_launcher_core::process::BoundedError::TimedOut { after, stderr, .. }) => {
            return Err(format!(
                "weaviate snapshot check: timed out after {} s. stderr: {}",
                after.as_secs(),
                String::from_utf8_lossy(&stderr).trim()
            ))
        }
        Err(vct_launcher_core::process::BoundedError::Wait(e)) => {
            return Err(format!("weaviate snapshot check: wait failed: {}", e))
        }
    };
    parse_ok_reply_named("weaviate snapshot check", &done.stdout, &done.stderr)
}

/// v0.2.111: where the local model server's `/models` comes from —
/// `python -m vco_lib.local_model_server.provision_wire models-mount
/// --infra-dir <root>/infrastructure [--as-installed] [--check PATH]... --json`,
/// the ONE rule (rule A: the same `VCT_LOCAL_MODELS_SOURCE` resolution the
/// provisioner places files with, and the same overlap rule install and the
/// env writer apply). Returns the `ok: true` reply: `kind` `bind` + `path` (a
/// host directory) or `kind` `volume` + `volume_key` (the compose key) +
/// `volume` (the real volume name), plus one `checks` row per `--check`
/// folder (`path`, `relation`, `refusal`). Read-only: storage callers use the
/// answer to label the row and refuse every adopt/move/write that would
/// repurpose or overlap the real models store.
///
/// `python` is chosen by the caller (`storage_models_guard::models_python`):
/// the venv interpreter, or — before install has created it — the
/// interpreter running install, which imports this checkout's `vco_lib`
/// (the `--as-installed` answer for a host directory needs only the
/// standard library).
///
/// Unlike the sandboxed spawns this child INHERITS the launcher's
/// environment: compose, which the launcher runs with that same environment,
/// lets an exported `VCT_LOCAL_MODELS_SOURCE` win over `infrastructure/.env`,
/// and the answer must name the mount compose uses. Unit tests sandbox it so
/// a developer's shell cannot leak in.
pub fn local_models_mount(
    root: &Path,
    python: &Path,
    as_installed: bool,
    checks: &[String],
) -> Result<serde_json::Value, String> {
    let what = "local model files location";
    let mut cmd = Command::new(python).silent();
    cmd.arg("-m")
        .arg("vco_lib.local_model_server.provision_wire")
        .arg("models-mount")
        .arg("--infra-dir")
        .arg(root.join("infrastructure"))
        .arg("--json");
    if as_installed {
        cmd.arg("--as-installed");
    }
    for path in checks {
        // `--check=<path>`: a folder that starts with `-` stays a value.
        cmd.arg(format!("--check={path}"));
    }
    #[cfg(test)]
    reinject_minimal_env(&mut cmd);
    cmd.current_dir(vco_lib_cwd(Some(root), root));
    let done = match vct_launcher_core::process::output_bounded(
        &mut cmd,
        None,
        VCO_LIB_SHORT_VERB_TIMEOUT,
    ) {
        Ok(done) => done,
        Err(vct_launcher_core::process::BoundedError::Spawn(e)) => {
            return Err(format!(
                "{what}: spawn failed (python={}): {e}",
                python.display()
            ))
        }
        Err(vct_launcher_core::process::BoundedError::TimedOut { after, stderr, .. }) => {
            return Err(format!(
                "{what}: timed out after {} s. stderr: {}",
                after.as_secs(),
                String::from_utf8_lossy(&stderr).trim()
            ))
        }
        Err(vct_launcher_core::process::BoundedError::Wait(e)) => {
            return Err(format!("{what}: wait failed: {e}"))
        }
    };
    parse_ok_reply_named(what, &done.stdout, &done.stderr)
}

/// v0.2.102 W6-CGD (D-4): classify `extra` against the project's own folder —
/// `python -m vco_lib.codegraph_extra_overlap --extra … --project-folder … --json`,
/// the ONE overlap rule (rule A: the Python implementation, called from here).
/// Returns the `ok: true` reply: `verdict` (`ok` / `same_as_project` /
/// `inside_project` / `inside_project_ignored` / `contains_project`),
/// `refused` and the user-facing `message`. A child that cannot run is an
/// `Err` (a broken install), never an "allowed".
pub fn codegraph_extra_overlap(
    root: Option<&Path>,
    extra: &str,
    project_folder: &str,
) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.codegraph_extra_overlap")
        .arg("--extra")
        .arg(extra)
        .arg("--project-folder")
        .arg(project_folder)
        .arg("--json");
    let folder = Path::new(project_folder);
    let done = run_vco_lib_collect(cmd, &python, root, folder, "", VCO_LIB_SHORT_VERB_TIMEOUT)?;
    if !done.success {
        return Err(child_failure("code folder overlap check", &done));
    }
    parse_ok_reply_named("code folder overlap check", &done.stdout, &done.stderr)
}

/// Wall-clock cap for one removed-extras purge (v0.2.105). Very long by
/// design (owner rule: dev-machine speed must not set the ceiling) — a purge
/// deletes row by row and a large folder holds tens of thousands of rows. A
/// kill is harmless: the purge is resumable and records nothing as done
/// until a pass completes without failures.
pub(crate) const VCO_LIB_PURGE_TIMEOUT: Duration = Duration::from_secs(3 * 60 * 60);

/// v0.2.105: remove the code-graph rows of the extra code folders the owner
/// removed or disabled — `python -m vco_lib.codegraph_source_purge
/// --project-root … --force --json` (rule A: the Python implementation, the
/// same one the Stop-drain refresh calls). The child acts on POSITIVE
/// knowledge only (the hub's `code_graph_extra_paths_gone`) and reports a
/// refusal in its reply (`refused`) rather than failing. Returns the `ok:
/// true` reply (`purged` = `{source: rows}`, `failures`, `refused`); a child
/// that cannot run is an `Err`.
pub fn codegraph_source_purge(
    root: Option<&Path>,
    project_folder: &str,
) -> Result<serde_json::Value, String> {
    codegraph_source_purge_impl(root, project_folder, None)
}

/// Purge ONE explicitly named source before a Disable/Remove mutation. Rule A:
/// the same Python CLI and exact-source deletion as the background sweep;
/// `--for-disable` marks the Disable/Remove caller (the only one allowed to
/// purge a folder that is still enabled).
pub fn codegraph_source_purge_source(
    root: Option<&Path>,
    project_folder: &str,
    source: &str,
) -> Result<serde_json::Value, String> {
    codegraph_source_purge_impl(root, project_folder, Some(source))
}

fn codegraph_source_purge_impl(
    root: Option<&Path>,
    project_folder: &str,
    source: Option<&str>,
) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.codegraph_source_purge")
        .arg("--project-root")
        .arg(project_folder)
        .arg("--force")
        .arg("--json");
    if let Some(source) = source {
        // `--for-disable`: this purge runs BEFORE the Disable/Remove flips the
        // row, so the folder is still enabled; without the flag the CLI refuses
        // an enabled folder (v0.2.111 L8 — the doctor's remedy never passes it).
        cmd.arg("--source").arg(source).arg("--for-disable");
    }
    let folder = Path::new(project_folder);
    let done = run_vco_lib_collect(cmd, &python, root, folder, "", VCO_LIB_PURGE_TIMEOUT)?;
    if !done.success {
        return Err(child_failure("removed code folder purge", &done));
    }
    parse_ok_reply_named("removed code folder purge", &done.stdout, &done.stderr)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EnvTemplatePorts {
    pub weaviate: u16,
    pub ollama: u16,
    pub code_embed: u16,
}

/// The flags every `vco_lib.env_template` verb takes after
/// `--project-id` / `--project-folder`. Pure, so the argv is testable
/// without an interpreter. `--orchestrator-root` only when known (the CLI
/// defaults it to `None`; an empty string would be a wrong root).
pub fn env_template_flags(root: Option<&Path>, ports: EnvTemplatePorts) -> Vec<String> {
    let mut flags = Vec::new();
    if let Some(root) = root {
        flags.push("--orchestrator-root".to_string());
        flags.push(root.display().to_string());
    }
    for (flag, port) in [
        ("--weaviate-port", ports.weaviate),
        ("--ollama-port", ports.ollama),
        ("--code-embed-port", ports.code_embed),
    ] {
        flags.push(flag.to_string());
        flags.push(port.to_string());
    }
    flags
}

/// v0.2.97: write `<project_folder>/.env`'s VCO-managed block through the
/// ONE `.env` writer — `python -m vco_lib.env_template apply` (A-tier: the
/// Rust `ensure_project_env_template` append-only mirror that ran beside it
/// is retired). The Python side creates a missing file (scaffold + block),
/// folds the retired writers' legacy lines into the block, and never renders
/// a key the user assigns outside it. Returns the `ok: true` reply
/// (`report`: `env`, `added`, `user_set`, `migrated`, `action`); a refusal or
/// crash is `Err` with the child's own message.
pub fn apply_project_env_template(
    root: Option<&Path>,
    project_folder: &Path,
    project_id: &str,
    ports: EnvTemplatePorts,
) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.env_template")
        .arg("apply")
        .arg("--project-id")
        .arg(project_id)
        .arg("--project-folder")
        .arg(project_folder);
    cmd.args(env_template_flags(root, ports));
    run_vco_lib_json(cmd, &python, root, project_folder, "", parse_ok_reply)
}

/// VCO's one commit in a local-only repository it created
/// (`python -m vco_lib.local_repo_first_commit`): the state it prints
/// (`committed` / `not_applicable` / `skipped`).
pub fn make_local_repo_first_commit(
    root: Option<&Path>,
    project_folder: &Path,
) -> Result<String, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.local_repo_first_commit")
        .arg("--folder")
        .arg(project_folder);
    let done = run_vco_lib_collect(
        cmd,
        &python,
        root,
        project_folder,
        "",
        VCO_LIB_SHORT_VERB_TIMEOUT,
    )?;
    if !done.success {
        return Err(String::from_utf8_lossy(&done.stderr).trim().to_string());
    }
    Ok(String::from_utf8_lossy(&done.stdout).trim().to_string())
}

/// v0.2.97: the Safe-add twin of [`apply_project_env_template`] —
/// `python -m vco_lib.env_template reference` writes
/// `<project_folder>/.env.vco.reference` (what a new `.env` would hold) and
/// NEVER touches the live `.env`, which may be committed.
pub fn write_project_env_reference(
    root: Option<&Path>,
    project_folder: &Path,
    project_id: &str,
    ports: EnvTemplatePorts,
) -> Result<serde_json::Value, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.env_template")
        .arg("reference")
        .arg("--project-id")
        .arg(project_id)
        .arg("--project-folder")
        .arg(project_folder);
    cmd.args(env_template_flags(root, ports));
    run_vco_lib_json(cmd, &python, root, project_folder, "", parse_ok_reply)
}

/// v0.2.97: the assignment of one managed key that WINS in
/// `<project_folder>/.env` (the last active line) and whether it sits inside
/// the VCO-managed block — `python -m vco_lib.env_template effective`, the
/// same parser the writer uses. Read-only; only managed (non-secret) keys are
/// answered. `Ok((None, false))` when nothing assigns the key.
pub fn read_project_env_assignment(
    root: Option<&Path>,
    project_folder: &Path,
    key: &str,
) -> Result<(Option<String>, bool), String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.env_template")
        .arg("effective")
        .arg("--project-folder")
        .arg(project_folder)
        .arg("--key")
        .arg(key);
    let reply = run_vco_lib_json(cmd, &python, root, project_folder, "", parse_ok_reply)?;
    let value = reply
        .get("value")
        .and_then(serde_json::Value::as_str)
        .map(str::to_string);
    let in_block = reply
        .get("in_block")
        .and_then(serde_json::Value::as_bool)
        .unwrap_or(false);
    Ok((value, in_block))
}

/// v0.2.97: the "Migrate from .env" sentinel rewrite through the ONE `.env`
/// writer — `python -m vco_lib.env_template sentinel` (stdin
/// `{"keys": [...]}`): each hub-confirmed key's value becomes the keychain
/// sentinel; `export`, an unquoted value's trailing comment and every other
/// line are kept, the file keeps its mode. Replaces a Rust mirror of
/// `vco_lib.secrets_audit` plus a Rust write. Never sees a value.
pub fn sentinel_project_env_keys(
    root: Option<&Path>,
    project_folder: &Path,
    keys: &[&str],
) -> Result<usize, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.env_template")
        .arg("sentinel")
        .arg("--project-folder")
        .arg(project_folder);
    let body = build_strip_env_keys_request(keys);
    let reply = run_vco_lib_json(cmd, &python, root, project_folder, &body, parse_ok_reply)?;
    Ok(reply
        .get("replaced")
        .and_then(serde_json::Value::as_u64)
        .unwrap_or(0) as usize)
}

/// v0.2.97: the B12 stale-`KG_COLLECTION` repair through the ONE `.env`
/// writer — `python -m vco_lib.env_template repair-kg`. The caller decides
/// the canonical name and which values are stale (its sanitizer); Python
/// only rewrites the line. Returns `"repaired"` / `"unchanged"`.
pub fn repair_project_env_kg(
    root: Option<&Path>,
    project_folder: &Path,
    canonical: &str,
    stale: &[&str],
) -> Result<String, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.env_template")
        .arg("repair-kg")
        .arg("--project-folder")
        .arg(project_folder)
        .arg("--canonical")
        .arg(canonical);
    for value in stale {
        cmd.arg("--stale").arg(value);
    }
    let reply = run_vco_lib_json(cmd, &python, root, project_folder, "", parse_ok_reply)?;
    Ok(reply
        .get("action")
        .and_then(serde_json::Value::as_str)
        .unwrap_or("unchanged")
        .to_string())
}

/// What the unregister's `.env` strip did — key NAMES only.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct EnvStripOutcome {
    /// VCO's keys removed (its managed block, its retired writers' sections).
    pub removed: Vec<String>,
    /// The user's OWN assignments of a managed key — left in place.
    pub left: Vec<String>,
    /// `<KEY>_old` lines (the user's earlier values) still in the file.
    pub preserved: Vec<String>,
}

/// v0.2.97 (review R5 F40, R6 F47): the unregister's `.env` strip through the
/// ONE `.env` writer — `python -m vco_lib.env_template strip` (stdin
/// `{"keys": [...]}`). It removes what VCO authored ONLY: the managed block
/// whole, the retired writers' recognised sections, and the comment VCO put
/// above kept `<KEY>_old` values. A user's own assignment of a managed key
/// elsewhere is left and reported ([`EnvStripOutcome::left`]), as are the
/// `_old` values. Replaces a Rust read-modify-write of the same file.
pub fn strip_project_env_keys(
    root: Option<&Path>,
    project_folder: &Path,
    keys: &[&str],
) -> Result<EnvStripOutcome, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.env_template")
        .arg("strip")
        .arg("--project-folder")
        .arg(project_folder);
    let body = build_strip_env_keys_request(keys);
    run_vco_lib_json(cmd, &python, root, project_folder, &body, |out, err| {
        parse_ok_reply(out, err).map(|reply| EnvStripOutcome {
            removed: list_at(&reply, "removed"),
            left: list_at(&reply, "left"),
            preserved: list_at(&reply, "preserved"),
        })
    })
}

/// v0.2.97 (review R5 F40): set one launcher-owned key (e.g. `VCT_VOLUMES_PATH`)
/// in `<infra_dir>/.env` through that file's one writer, `python -m
/// vco_lib.compose_env set`; returns `"set"` / `"unchanged"`. With an
/// explicit interpreter: `python` is
/// the one install will run under, for a caller that runs BEFORE the venv
/// exists (the onboarding wizard's Volume location). `vco_lib.compose_env`
/// imports only the standard library, so that interpreter can run it. `None`
/// takes the venv one, as every post-install caller does.
pub fn set_infrastructure_env_key_using(
    python: Option<&Path>,
    root: Option<&Path>,
    infra_dir: &Path,
    key: &str,
    value: &str,
) -> Result<String, String> {
    let python = match python {
        Some(p) => p.to_path_buf(),
        None => vco_lib_python()?,
    };
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.compose_env")
        .arg("set")
        .arg("--infra-dir")
        .arg(infra_dir)
        .arg("--key")
        .arg(key)
        .arg("--value")
        .arg(value);
    let reply = run_vco_lib_json(cmd, &python, root, infra_dir, "", parse_ok_reply)?;
    Ok(reply
        .get("action")
        .and_then(serde_json::Value::as_str)
        .unwrap_or("set")
        .to_string())
}

/// The telemetry master switch `VCT_TELEMETRY` (v0.2.111), as
/// `vco_lib.telemetry_switch` resolves it — the reply of its `status` / `set`
/// verbs.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct TelemetryMaster {
    /// Whether the Stop hook uploads (with category consent) under this
    /// value — unless the user's shell exports an explicit off, which this
    /// child cannot see (`TelemetryStatus.environment_off` reports it).
    pub on: bool,
    /// Where the deciding value was found: `"env_file"` (the `VCT_TELEMETRY`
    /// line of the orchestrator's `.env`), `"default"` (no line, or an empty
    /// one: off) or `"environment"` (the child's own environment; never here:
    /// the launcher's spawns get a cleared environment, and the hub's drop the
    /// two keys, so both report the `.env` switch).
    pub source: String,
    /// The `.env` holding the switch (its path, never its content).
    pub env_file: String,
    /// `set` only: `"set"`, or `"unchanged"` when the line already read so.
    #[serde(default)]
    pub action: Option<String>,
}

/// v0.2.111: read (`set: None`) or turn on / off (`Some(on)`) the telemetry
/// master switch — `python -m vco_lib.telemetry_switch status|set --root R`,
/// its one resolver and one writer (the `VCT_TELEMETRY` line of `<root>/.env`,
/// replaced in place by an atomic same-directory rewrite, every other byte
/// kept). The Stop hook `session-stop-telemetry-upload` reads the same line.
pub fn telemetry_master(root: Option<&Path>, set: Option<bool>) -> Result<TelemetryMaster, String> {
    let root = root.ok_or_else(|| {
        "the orchestrator clone could not be located, so the telemetry switch \
         (the VCT_TELEMETRY line of its .env) cannot be read or changed — check the install"
            .to_string()
    })?;
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    // Literal chains, so tests/test_v0297_vco_lib_argv_contract.py parses
    // each one with the module's real parser.
    match set {
        None => cmd.arg("-m").arg("vco_lib.telemetry_switch").arg("status"),
        Some(true) => cmd
            .arg("-m")
            .arg("vco_lib.telemetry_switch")
            .arg("set")
            .arg("--on"),
        Some(false) => cmd
            .arg("-m")
            .arg("vco_lib.telemetry_switch")
            .arg("set")
            .arg("--off"),
    };
    cmd.arg("--root").arg(root);
    let reply = run_vco_lib_json(cmd, &python, Some(root), root, "", |out, err| {
        parse_ok_reply_named("the telemetry switch", out, err)
    })?;
    serde_json::from_value(reply)
        .map_err(|e| format!("the telemetry switch answered an unexpected reply: {}", e))
}

/// The reply of `python -m VCThelpers.telemetry consent set` (v0.2.111).
#[derive(Debug, Clone, serde::Deserialize)]
pub struct TelemetryConsentReply {
    /// `~/.vibecoded/config.json` as written (the machine-hash salt omitted).
    pub consent: serde_json::Value,
    /// Per withdrawn category: how many queued events were discarded unsent.
    #[serde(default)]
    pub discarded: std::collections::BTreeMap<String, u64>,
}

/// The argv of the consent verb for `(category, on)` pairs:
/// `-m VCThelpers.telemetry consent set --rl-data on --hardware off …`.
pub fn telemetry_consent_args(categories: &[(&str, bool)]) -> Vec<String> {
    let mut args: Vec<String> = ["-m", "VCThelpers.telemetry", "consent", "set"]
        .iter()
        .map(|s| s.to_string())
        .collect();
    for (category, on) in categories {
        args.push(format!("--{}", category.replace('_', "-")));
        args.push(if *on { "on" } else { "off" }.to_string());
    }
    args
}

/// v0.2.111: grant or withdraw telemetry consent categories through their one
/// writer, `VCThelpers.telemetry.consent.set_categories` (run from the
/// orchestrator root, where `VCThelpers` ships). A grant records its time (the
/// uploader never sends an event queued before it); a withdrawal discards that
/// category's queued events at once, before this returns. Every other key of
/// `~/.vibecoded/config.json` is kept.
pub fn telemetry_consent(
    root: Option<&Path>,
    categories: &[(&str, bool)],
) -> Result<TelemetryConsentReply, String> {
    let root = root.ok_or_else(|| {
        "the orchestrator clone could not be located, so the telemetry consent \
         (written by its VCThelpers.telemetry) cannot be changed — check the install"
            .to_string()
    })?;
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.args(telemetry_consent_args(categories));
    let reply = run_vco_lib_json(cmd, &python, Some(root), root, "", |out, err| {
        parse_ok_reply_named("the telemetry consent", out, err)
    })?;
    serde_json::from_value(reply)
        .map_err(|e| format!("the telemetry consent answered an unexpected reply: {}", e))
}

/// Wall-clock cap for a `vco_lib.service_endpoints` verb. A detection pass
/// lists containers and probes a handful of ports (seconds); a
/// `hand-to-vco` ownership transfer stops, recreates and health-waits a
/// container and may pull an image (minutes).
const SERVICE_ENDPOINTS_TIMEOUT: Duration = Duration::from_secs(900);

/// v0.2.97 (service endpoints SSOT): every candidate endpoint for every core
/// service (or `service`) from the ONE Python detector
/// (`vco_lib/service_detection.py`) — `python -m vco_lib.service_endpoints
/// candidates --json`, whose reply is `{"schema": 1, "candidates": {<service>:
/// [<candidate>…]}}` (each candidate: `url`, `host`, `port`, `grpc_port`,
/// `live`, `has_vco_data`, `vco_markers`, `version`, `compatible`, `reason`,
/// `ownership`, `origins`, `container`). Passed to the frontend unchanged; a
/// non-zero exit or an unparseable reply is an error naming the child's own
/// output.
pub fn service_endpoint_candidates(
    root: Option<&Path>,
    service: Option<&str>,
) -> Result<serde_json::Value, String> {
    let root = require_root(root)?;
    let mut argv: Vec<String> = vec!["candidates".into(), "--json".into()];
    if let Some(s) = service {
        argv.extend(["--service".into(), s.to_string()]);
    }
    let done = run_service_endpoints(root, &argv)?;
    if !done.success {
        return Err(child_failure("candidate detection", &done));
    }
    let text = String::from_utf8_lossy(&done.stdout);
    let value: serde_json::Value = serde_json::from_str(text.trim()).map_err(|e| {
        format!(
            "candidate detection produced unreadable output ({}): {}",
            e,
            text.trim()
        )
    })?;
    if value.get("candidates").map_or(true, |c| !c.is_object()) {
        return Err(format!(
            "candidate detection replied without a `candidates` map: {}",
            text.trim()
        ));
    }
    Ok(value)
}

/// Run one row-changing verb — `python -m vco_lib.service_endpoints <argv…>
/// --root <root>` (`adopt`, `use-vco-copy`, `hand-to-vco`). Their contract is
/// the exit code plus human lines on stdout (what changed, or why nothing
/// did): exit 0 → `{"ok": true, "output": <lines>}`; anything else → `Err`
/// with those lines (a refusal such as "re-run with --accept-empty-kg" is the
/// child's own words). `argv` is built and validated by the caller
/// (`commands::lifecycle::endpoint_action_argv`).
pub fn service_endpoint_verb(
    root: Option<&Path>,
    argv: &[String],
) -> Result<serde_json::Value, String> {
    let root = require_root(root)?;
    let mut full: Vec<String> = argv.to_vec();
    full.push("--root".into());
    full.push(root.display().to_string());
    let done = run_service_endpoints(root, &full)?;
    if !done.success {
        return Err(child_failure(
            argv.first()
                .map(String::as_str)
                .unwrap_or("service endpoint verb"),
            &done,
        ));
    }
    Ok(serde_json::json!({
        "ok": true,
        "output": String::from_utf8_lossy(&done.stdout).trim(),
    }))
}

fn require_root(root: Option<&Path>) -> Result<&Path, String> {
    root.ok_or_else(|| {
        "the orchestrator clone could not be located, so the service-endpoint tools \
         (vco_lib.service_endpoints) cannot run — check the install"
            .to_string()
    })
}

fn run_service_endpoints(root: &Path, argv: &[String]) -> Result<VcoLibRun, String> {
    let python = vco_lib_python()?;
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m").arg("vco_lib.service_endpoints");
    for a in argv {
        cmd.arg(a);
    }
    run_vco_lib_collect(
        cmd,
        &python,
        Some(root),
        root,
        "",
        SERVICE_ENDPOINTS_TIMEOUT,
    )
}

/// The error for a failed service-endpoint child: its own last lines.
fn child_failure(what: &str, done: &VcoLibRun) -> String {
    let out = String::from_utf8_lossy(&done.stdout);
    let err = String::from_utf8_lossy(&done.stderr);
    let tail = |s: &str| -> String {
        let lines: Vec<&str> = s.trim().lines().collect();
        lines[lines.len().saturating_sub(12)..].join("\n")
    };
    let detail = [tail(&out), tail(&err)]
        .into_iter()
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join("\n");
    if detail.is_empty() {
        format!("{} failed with no output", what)
    } else {
        format!("{} failed: {}", what, detail)
    }
}

#[cfg(test)]
thread_local! {
    /// This thread runs as on a machine whose venv does not exist yet: the
    /// resolver fails exactly as production does (no `python3` fallback), so
    /// a pre-venv path that still reaches the venv-only resolver shows up
    /// (Kimi R3-H1 — the test fallback hid it).
    static NO_VENV_FOR_TESTS: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
}

/// Set the no-venv mode for this thread; returns the previous value.
#[cfg(test)]
pub(crate) fn set_no_venv_for_tests(on: bool) -> bool {
    NO_VENV_FOR_TESTS.with(|slot| slot.replace(on))
}

/// The interpreter for an env-block spawn: the shared RT-4 ladder. Under
/// `cfg(test)` a bare `python3` is accepted as the last resort — the verbs
/// need only the standard library, and a unit test must not depend on where
/// `CARGO_TARGET_DIR` puts the test binary (the ladder's walk-up rung).
pub(crate) fn vco_lib_python() -> Result<std::path::PathBuf, String> {
    #[cfg(test)]
    if NO_VENV_FOR_TESTS.with(std::cell::Cell::get) {
        // As production resolves on a machine with no venv yet: no fallback.
        return Err("no Python interpreter with vco_lib found (no venv yet)".to_string());
    }
    #[cfg(test)]
    {
        // An ABSOLUTE interpreter, resolved once. The fallback is the bare
        // name `python3`, which the spawn looks up on PATH at spawn time.
        // Tests used to blank the process PATH for a moment, and a bridge
        // test spawning concurrently intermittently failed with "spawn
        // failed"; no test does that now (v0.2.97 review R6,
        // `tests/test_rust_tests_never_mutate_process_path.py`). A test
        // that injected an empty lookup PATH on its own thread
        // (`paths::with_lookup_path`) gets the bare name, uncached.
        static PYTHON: std::sync::OnceLock<std::path::PathBuf> = std::sync::OnceLock::new();
        if let Some(found) = PYTHON.get() {
            return Ok(found.clone());
        }
        let resolved = vct_launcher_core::python_resolve::resolve_python_for_vco_lib_or("python3");
        if resolved.is_absolute() {
            return Ok(PYTHON.get_or_init(|| resolved).clone());
        }
        // The launcher's one PATH lookup (v0.2.97 review R6).
        let on_path = resolved
            .to_str()
            .and_then(vct_launcher_core::paths::which_on_path);
        Ok(match on_path {
            Some(absolute) => PYTHON.get_or_init(|| absolute).clone(),
            None => resolved,
        })
    }
    #[cfg(not(test))]
    {
        vct_launcher_core::python_resolve::resolve_python_for_vco_lib().ok_or_else(|| {
            "no Python interpreter with vco_lib found (checked $VCT_VENV and the \
             orchestrator venv) — the settings editor cannot run; check the install"
                .to_string()
        })
    }
}

/// The child's cwd, which decides WHICH `vco_lib` a `python -m vco_lib…`
/// imports. Production: the caller's orchestrator root, else the project.
/// Under `cfg(test)`: always this checkout (compile-time path, test builds
/// only), so the tests exercise the code beside them regardless of
/// `CARGO_TARGET_DIR` and of an ambient `$VCT_INSTALL_ROOT` pointing at an
/// older tree (v0.2.97 review F13: `invalid choice: 'write-env-block'`).
pub(crate) fn vco_lib_cwd(root: Option<&Path>, project_folder: &Path) -> std::path::PathBuf {
    #[cfg(test)]
    {
        let _ = (root, project_folder);
        test_checkout_root()
    }
    #[cfg(not(test))]
    {
        root.map(Path::to_path_buf)
            .unwrap_or_else(|| project_folder.to_path_buf())
    }
}

/// Test helper: the canonical env `vco_lib.config_projection from-db`
/// resolves for `project_id` from the test's launcher DB — the values the
/// unregister strip compares against (review R6). `root` as in production.
#[cfg(test)]
pub(crate) fn test_projected_env(root: Option<&Path>, project_id: &str) -> serde_json::Value {
    let python = vco_lib_python().expect("a python for vco_lib");
    let mut cmd = Command::new(&python).silent();
    cmd.arg("-m")
        .arg("vco_lib.config_projection")
        .arg("from-db")
        .arg("--project-id")
        .arg(project_id);
    if let Some(r) = root {
        cmd.arg("--orchestrator-root").arg(r);
    }
    let here = test_checkout_root();
    run_vco_lib_json(cmd, &python, root, &here, "", |out, err| {
        serde_json::from_slice::<serde_json::Value>(out)
            .map(|v| v["canonical_env"].clone())
            .map_err(|e| format!("from-db: {} ({})", e, String::from_utf8_lossy(err)))
    })
    .expect("from-db resolves the test project")
}

/// The `VCT_STATE_DIR` a test child runs with: the test's own (set through
/// `test_env::env_guard`), else a per-process scratch dir. GUARD: it must lie
/// under the temp dir OR be the test-isolation floor in force — a child of a
/// unit test reading a real state dir (the developer's `~/.vct/launcher.db`)
/// is a test defect, so it panics.
///
/// The floor (`launcher/src-tauri/.cargo/config.toml`, `[env] VCT_STATE_DIR`:
/// `<src-tauri>/target/vct-test-state`) is a sandbox by construction and is
/// what every test binary now starts with; it is not under the temp dir, so
/// the guard alone refused it — 54 launcher tests that spawn a `vco_lib`
/// child failed on that alone (v0.2.112). The floor is accepted only when
/// [`state_dir_floor_problem`] finds nothing wrong with it: it is the value
/// this binary started with, and it is not the real state dir.
///
/// [`state_dir_floor_problem`]: vct_launcher_core::test_env::state_dir_floor_problem
#[cfg(test)]
pub(crate) fn test_child_state_dir() -> std::path::PathBuf {
    let configured = std::env::var_os("VCT_STATE_DIR");
    scratch_state_dir(configured.clone(), &std::env::temp_dir()).unwrap_or_else(|not_scratch| {
        match vct_launcher_core::test_env::state_dir_floor_problem() {
            None => configured.map(std::path::PathBuf::from).unwrap_or_else(|| {
                panic!("{not_scratch}: and the floor check found nothing configured")
            }),
            Some(why) => {
                panic!("{not_scratch}; and it is not the test-isolation floor either: {why}")
            }
        }
    })
}

/// The pure decision behind [`test_child_state_dir`]: `configured` (the
/// test's `VCT_STATE_DIR`, if any) or a per-process scratch dir under `temp`;
/// `Err` when the result is not under `temp`. A pure function of its inputs,
/// so its test never has to set a process-wide variable another test's child
/// could observe (review R4 F30).
#[cfg(test)]
pub(crate) fn scratch_state_dir(
    configured: Option<std::ffi::OsString>,
    temp: &Path,
) -> Result<std::path::PathBuf, String> {
    let state = configured
        .map(std::path::PathBuf::from)
        .unwrap_or_else(|| temp.join(format!("vct-bridge-test-state-{}", std::process::id())));
    if state.starts_with(temp) {
        Ok(state)
    } else {
        Err(format!(
            "a vco_lib child of a unit test would read a non-scratch state dir ({}): set a \
             temp VCT_STATE_DIR in the test",
            state.display()
        ))
    }
}

/// The repository root this test binary was compiled from.
#[cfg(test)]
pub(crate) fn test_checkout_root() -> std::path::PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join("..")
}

/// Spawn `cmd`, feed `body` on stdin, collect stdout/stderr, bound by
/// [`VCO_LIB_SHORT_VERB_TIMEOUT`], and parse the one-JSON-object reply.
///
/// Both output pipes are drained on their own threads WHILE the child runs
/// (v0.2.97 review F11): reading them only after exit let a child that wrote
/// more than a pipe buffer (a long traceback) block forever and be reported
/// as "timed out". A failed stdin write (the child exited before reading —
/// e.g. an argparse rejection) is not fatal either: the child's own stderr
/// is still collected and is the error the caller sees.
fn run_env_block_command(
    cmd: Command,
    python: &Path,
    root: Option<&Path>,
    project_folder: &Path,
    body: &str,
    list_field: &str,
) -> Result<Vec<String>, String> {
    run_vco_lib_json(cmd, python, root, project_folder, body, |out, err| {
        parse_env_block_output(out, err, list_field)
    })
}

/// v0.2.97: the transport half of [`run_env_block_command`], shared by every
/// bridge verb that answers with one `{"ok": …}` JSON object — the env-block
/// edits AND the JSONC-aware read ([`read_settings_env_blocks`]). `parse`
/// turns the collected stdout/stderr into the caller's result.
fn run_vco_lib_json<T>(
    cmd: Command,
    python: &Path,
    root: Option<&Path>,
    project_folder: &Path,
    body: &str,
    parse: impl FnOnce(&[u8], &[u8]) -> Result<T, String>,
) -> Result<T, String> {
    run_vco_lib_json_with_timeout(
        cmd,
        python,
        root,
        project_folder,
        body,
        VCO_LIB_SHORT_VERB_TIMEOUT,
        parse,
    )
}

/// [`run_vco_lib_json`] with the wall-clock cap as an argument (the
/// service-endpoint verbs outlast a settings edit).
fn run_vco_lib_json_with_timeout<T>(
    cmd: Command,
    python: &Path,
    root: Option<&Path>,
    project_folder: &Path,
    body: &str,
    timeout: Duration,
    parse: impl FnOnce(&[u8], &[u8]) -> Result<T, String>,
) -> Result<T, String> {
    let done = run_vco_lib_collect(cmd, python, root, project_folder, body, timeout)?;
    parse(&done.stdout, &done.stderr).map_err(|e| match done.stdin_error {
        Some(w) => format!("{} (the request could not be sent: {})", e, w),
        None => e,
    })
}

/// What a finished `vco_lib` child left behind.
struct VcoLibRun {
    success: bool,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
    stdin_error: Option<std::io::Error>,
}

/// The spawn half of [`run_vco_lib_json_with_timeout`]: the env sandbox, the
/// test guards, concurrent pipe draining, the wall-clock cap — and the exit
/// status, for the verbs whose contract is an exit code rather than a JSON
/// reply (the `vco_lib.service_endpoints` row-changing verbs).
fn run_vco_lib_collect(
    mut cmd: Command,
    python: &Path,
    root: Option<&Path>,
    project_folder: &Path,
    body: &str,
    timeout: Duration,
) -> Result<VcoLibRun, String> {
    reinject_minimal_env(&mut cmd);
    // Unit tests must never reach the developer's live hub (a verb that
    // resolves a stored secret would otherwise ask it): the discard port makes
    // every such lookup "unknown" — no evidence, nothing removed. Nor may the
    // child read the developer's real state dir (launcher.db, hub token):
    // a test that set no `VCT_STATE_DIR` gets a scratch one (review R3 note).
    #[cfg(test)]
    {
        cmd.env("VCT_HUB_PORT", "9");
        let state = test_child_state_dir();
        cmd.env("VCT_STATE_DIR", &state);
    }
    cmd.current_dir(vco_lib_cwd(root, project_folder));
    // The ONE bounded runner (v0.2.100 F-W4-05): stdin written then closed,
    // both pipes drained while the child runs, killed at the deadline.
    let done = match vct_launcher_core::process::output_bounded(
        &mut cmd,
        Some(body.as_bytes()),
        timeout,
    ) {
        Ok(done) => done,
        Err(vct_launcher_core::process::BoundedError::Spawn(e)) => {
            return Err(format!(
                "settings editor: spawn failed (python={}): {}",
                python.display(),
                e
            ))
        }
        Err(vct_launcher_core::process::BoundedError::TimedOut { after, stderr, .. }) => {
            return Err(format!(
                "settings editor: timed out after {} s. stderr: {}",
                after.as_secs(),
                String::from_utf8_lossy(&stderr).trim()
            ))
        }
        Err(vct_launcher_core::process::BoundedError::Wait(e)) => {
            return Err(format!("settings editor: wait failed: {}", e))
        }
    };
    let (success, stdout, stderr, stdin_error) = (
        done.status.success(),
        done.stdout,
        done.stderr,
        done.stdin_error,
    );
    Ok(VcoLibRun {
        success,
        stdout,
        stderr,
        stdin_error,
    })
}

/// The env-block verbs print exactly one JSON object on stdout on every path.
/// `ok: true` → the key list under `list_field` (`written` / `removed`);
/// anything else → `Err` with the child's own message (a refusal names the
/// file and why), or the raw output when it is not that shape (a crash
/// before the emit is reported, never degraded).
pub fn parse_env_block_output(
    stdout: &[u8],
    stderr: &[u8],
    list_field: &str,
) -> Result<Vec<String>, String> {
    parse_ok_reply(stdout, stderr).map(|reply| list_at(&reply, list_field))
}

/// The string list under `field` of an `ok: true` reply (empty when absent).
fn list_at(reply: &serde_json::Value, field: &str) -> Vec<String> {
    reply
        .get(field)
        .and_then(serde_json::Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

/// The one-JSON-object wire contract every bridge verb follows: `ok: true` →
/// the whole object; anything else → `Err` with the child's own message (a
/// refusal names the file and why), or the raw output when it is not that
/// shape (a crash before the emit is reported, never degraded).
///
/// v0.2.101 (L3 review N-1): the messages name the CALLING verb via `what`
/// so a packs-status failure does not read as a settings-editor failure in
/// the user-facing toast. `parse_ok_reply` keeps the historical
/// "settings editor" wording for every pre-existing caller.
pub fn parse_ok_reply_named(
    what: &str,
    stdout: &[u8],
    stderr: &[u8],
) -> Result<serde_json::Value, String> {
    let out = String::from_utf8_lossy(stdout);
    let err = String::from_utf8_lossy(stderr);
    let parsed: serde_json::Value = serde_json::from_str(out.trim()).map_err(|e| {
        format!(
            "{} produced unreadable output ({}). stdout: {} stderr: {}",
            what,
            e,
            out.trim(),
            err.trim()
        )
    })?;
    if parsed.get("ok").and_then(serde_json::Value::as_bool) == Some(true) {
        return Ok(parsed);
    }
    let code = parsed
        .get("error")
        .and_then(serde_json::Value::as_str)
        .unwrap_or("unknown");
    let message = parsed
        .get("message")
        .and_then(serde_json::Value::as_str)
        .unwrap_or("the child refused the write");
    Err(format!("{} ({})", message, code))
}

/// [`parse_ok_reply_named`] with the historical "settings editor" context —
/// the wording every pre-existing caller's tests assert on.
pub fn parse_ok_reply(stdout: &[u8], stderr: &[u8]) -> Result<serde_json::Value, String> {
    parse_ok_reply_named("settings editor", stdout, stderr)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Review N4: ONE policy for the cold-start `-m vco_lib` verb class.
    /// Pinned so neither the 30 s dev-machine ceiling (red against the old
    /// `ENV_BLOCK_TIMEOUT` / `PACKS_STATUS_TIMEOUT`) nor a drift past the
    /// projection's own bound can come back unnoticed.
    #[test]
    fn short_vco_lib_verbs_share_one_generous_interactive_cap() {
        assert_eq!(VCO_LIB_SHORT_VERB_TIMEOUT, Duration::from_secs(120));
        assert_eq!(VCO_LIB_ENV_PROJECTION_TIMEOUT, Duration::from_secs(300));
        assert!(
            VCO_LIB_SHORT_VERB_TIMEOUT < VCO_LIB_ENV_PROJECTION_TIMEOUT,
            "an interactive read must not outwait a whole-project re-render"
        );
    }

    /// v0.2.106: the `weaviate_raft_guard prepare --json` replies (the shape
    /// tests/test_v02106_weaviate_raft_guard.py pins on the Python side): a
    /// refusal becomes an `Err` carrying the reason and the condition id, and
    /// the bound outlasts the Python side's own 1800 s snapshot default.
    #[test]
    fn weaviate_prepare_replies_and_bound() {
        let ok = parse_ok_reply_named(
            "weaviate snapshot check",
            br#"{"message": "", "ok": true, "status": "not_needed"}"#,
            b"",
        )
        .expect("ok reply");
        assert_eq!(ok["status"], "not_needed");
        let err = parse_ok_reply_named(
            "weaviate snapshot check",
            br#"{"error": "weaviate_upgrade_snapshot_refused", "message": "version not known", "ok": false, "status": "refused"}"#,
            b"",
        )
        .expect_err("refusal");
        assert!(err.contains("version not known"), "{err}");
        assert!(err.contains("weaviate_upgrade_snapshot_refused"), "{err}");
        assert!(VCO_LIB_WEAVIATE_SNAPSHOT_TIMEOUT > Duration::from_secs(1800));
    }

    /// `reinject_minimal_env` must DROP a key that is not on the
    /// allowlist. We assert on the built `Command`'s `get_envs()` view
    /// (which reflects `env_clear` + explicit `env`).
    #[test]
    fn drops_non_allowlisted_key() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        // Set a sentinel disallowed key; after the sandbox it must NOT
        // appear among the re-injected overrides.
        std::env::set_var("KG_COLLECTION", "SENTINEL_SHOULD_BE_DROPPED");

        let mut cmd = Command::new("python3");
        reinject_minimal_env(&mut cmd);

        // After env_clear, get_envs() lists exactly the keys we
        // re-injected (value Some) — nothing is inherited implicitly.
        let envs: Vec<(String, Option<String>)> = cmd
            .get_envs()
            .map(|(k, v)| {
                (
                    k.to_string_lossy().to_string(),
                    v.map(|vv| vv.to_string_lossy().to_string()),
                )
            })
            .collect();

        assert!(
            !envs.iter().any(|(k, _)| k == "KG_COLLECTION"),
            "KG_COLLECTION leaked into the sandboxed child env: {:?}",
            envs
        );

        std::env::remove_var("KG_COLLECTION");
    }

    /// R12-bis N4 wiring test (vco_lib sandbox call-site): the child env
    /// is EXACTLY the ONE child-env table's present pairs plus this
    /// site's documented extras (`VCT_STATE_DIR`, `VCT_HUB_PORT`,
    /// `VCT_HUB_TOKEN`, `VCT_INSTALL_ROOT`) — nothing else. Runs the
    /// REAL builder (`reinject_minimal_env`) and inspects the resulting
    /// `Command`'s envs via `get_envs()`, so reverting the
    /// `child_env::reinject_std` call inside it to a hand-rolled key
    /// list goes RED here instead of drifting silently. NOT a
    /// source-text grep.
    ///
    /// Every table key is seeded in the parent env first, so an
    /// omitting revert cannot hide behind "the key was absent anyway".
    #[test]
    fn sandbox_env_is_exactly_the_child_env_table_plus_the_vct_extras() {
        let table_keys = [
            "PATH",
            "TEMP",
            "TMP",
            "TMPDIR",
            "USER",
            "LANG",
            "LC_ALL",
            "XDG_RUNTIME_DIR",
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "HOMEDRIVE",
            "HOMEPATH",
            "SYSTEMROOT",
            "COMSPEC",
        ];
        let mut vars: Vec<(String, Option<String>)> = table_keys
            .iter()
            .map(|k| (k.to_string(), Some(format!("sentinel-{k}"))))
            .collect();
        for key in [
            "VCT_STATE_DIR",
            "VCT_HUB_PORT",
            "VCT_HUB_TOKEN",
            "VCT_INSTALL_ROOT",
        ] {
            vars.push((key.to_string(), Some(format!("sentinel-{key}"))));
        }
        vars.push(("KG_COLLECTION".into(), Some("leaky-decoy".into())));
        let vars: Vec<(&str, Option<&str>)> = vars
            .iter()
            .map(|(k, v)| (k.as_str(), v.as_deref()))
            .collect();

        vct_launcher_core::test_env::with_env_vars(&vars, || {
            let mut cmd = Command::new("python3"); // never spawned
            reinject_minimal_env(&mut cmd);

            let mut expected: std::collections::BTreeMap<String, String> =
                vct_launcher_core::services::child_env::present_pairs()
                    .into_iter()
                    .map(|(k, v)| (k.to_string(), v))
                    .collect();
            for key in [
                "VCT_STATE_DIR",
                "VCT_HUB_PORT",
                "VCT_HUB_TOKEN",
                "VCT_INSTALL_ROOT",
            ] {
                expected.insert(key.to_string(), format!("sentinel-{key}"));
            }

            let envs: std::collections::BTreeMap<String, String> = cmd
                .get_envs()
                .map(|(k, v)| {
                    (
                        k.to_string_lossy().to_string(),
                        v.expect("env_clear leaves no removed-key entries")
                            .to_string_lossy()
                            .to_string(),
                    )
                })
                .collect();

            assert_eq!(
                envs, expected,
                "vco_lib sandbox env must be EXACTLY the child_env table's \
                 present pairs + the four VCT resolver hints — a hand-rolled \
                 list at this site has drifted"
            );
            assert!(!envs.contains_key("KG_COLLECTION"));
        });
    }

    /// An allowlisted key present in the parent env IS re-injected.
    #[test]
    fn keeps_allowlisted_key() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        std::env::set_var("VCT_INSTALL_ROOT", "/tmp/sentinel-install-root");

        let mut cmd = Command::new("python3");
        reinject_minimal_env(&mut cmd);

        let hit = cmd.get_envs().any(|(k, v)| {
            k.to_string_lossy() == "VCT_INSTALL_ROOT"
                && v.map(|vv| vv.to_string_lossy() == "/tmp/sentinel-install-root")
                    .unwrap_or(false)
        });
        assert!(hit, "VCT_INSTALL_ROOT should be re-injected by the sandbox");

        std::env::remove_var("VCT_INSTALL_ROOT");
    }

    /// v0.2.97 (service endpoints SSOT): NO endpoint crosses into a
    /// `vco_lib` child — neither the retired `VCT_WEAVIATE_URL` statement nor
    /// the projected transport `WEAVIATE_URL`. The child reads the same
    /// `service_endpoints` rows from the same launcher.db.
    #[test]
    fn hands_no_endpoint_to_the_child() {
        let _g = vct_launcher_core::test_env::state_dir_guard_with(&[
            ("VCT_WEAVIATE_URL", Some("http://vm.lan:9000")),
            ("WEAVIATE_URL", Some("http://stale-projection:1")),
        ]);
        let mut cmd = Command::new("python3");
        reinject_minimal_env(&mut cmd);
        let get = |key: &str| {
            cmd.get_envs()
                .find(|(k, _)| k.to_string_lossy() == key)
                .and_then(|(_, v)| v.map(|vv| vv.to_string_lossy().to_string()))
        };
        assert_eq!(get("VCT_WEAVIATE_URL"), None);
        assert_eq!(get("WEAVIATE_URL"), None);
    }

    /// v0.2.97: the stdin request is exactly what
    /// `config_projection._cli_write_env_block` reads — the values to set,
    /// and the whole owned set (an owned key absent from `set` is removed).
    #[test]
    fn write_env_block_request_carries_set_and_the_whole_owned_set() {
        let body = build_write_env_block_request(
            &[("VCT_RL_MODULE_DEPRECATED", "1".to_string())],
            &["VCT_RL_MODULE_DEPRECATED", "VCT_RL_MODULE_DEPRECATION_URL"],
        );
        let v: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(
            v["set"],
            serde_json::json!({"VCT_RL_MODULE_DEPRECATED": "1"})
        );
        assert_eq!(
            v["owned_keys"],
            serde_json::json!(["VCT_RL_MODULE_DEPRECATED", "VCT_RL_MODULE_DEPRECATION_URL"])
        );
        let empty: serde_json::Value =
            serde_json::from_str(&build_write_env_block_request(&[], &["K"])).unwrap();
        assert_eq!(
            empty["set"],
            serde_json::json!({}),
            "strip-all is an empty set"
        );
    }

    /// Review R3 note: a test child never reads the developer's real state
    /// dir — the scratch default lies under the temp dir, and a non-scratch
    /// `VCT_STATE_DIR` is refused.
    #[test]
    fn a_test_childs_state_dir_is_always_scratch() {
        let temp = Path::new("/tmp/scratch-root");
        assert_eq!(
            scratch_state_dir(None, temp).unwrap().parent(),
            Some(temp),
            "no configured dir ⇒ a scratch dir under temp"
        );
        assert_eq!(
            scratch_state_dir(Some("/tmp/scratch-root/mine".into()), temp).unwrap(),
            Path::new("/tmp/scratch-root/mine")
        );
        assert!(
            scratch_state_dir(Some("/home/someone/.vct".into()), temp).is_err(),
            "a real state dir must be refused"
        );
    }

    /// v0.2.112: with no test redirect in force, a child runs on the
    /// test-isolation floor (the value this binary started with) — it must
    /// not panic as "non-scratch" merely for not lying under the temp dir.
    #[test]
    fn a_test_child_runs_on_the_isolation_floor_when_no_test_redirects_it() {
        // No `env_lock()` here: `test_child_state_dir` reaches `state_dir_floor_problem`,
        // which takes that lock itself and it is NOT reentrant. The suite runs single-threaded
        // (`RUST_TEST_THREADS = 1`), so no other test mutates the variable meanwhile.
        let floor =
            std::env::var_os("VCT_STATE_DIR").expect("this test binary starts on the floor");
        if Path::new(&floor).starts_with(std::env::temp_dir()) {
            return; // an exported scratch value: the temp-dir branch decides
        }
        assert_eq!(test_child_state_dir(), std::path::PathBuf::from(&floor));
    }

    /// v0.2.97 review F11: a child that writes far more than a pipe buffer to
    /// stderr before answering is drained while it runs — it completes and
    /// its answer is parsed, instead of blocking until the 30 s deadline and
    /// being reported as "timed out".
    #[test]
    fn a_child_flooding_stderr_is_drained_not_timed_out() {
        let python = vco_lib_python().unwrap();
        let mut cmd = Command::new(&python);
        cmd.arg("-c").arg(
            "import sys; sys.stdin.read(); sys.stderr.write('x' * 400000); \
             sys.stderr.flush(); print('{\"ok\": true, \"written\": [\"A\"]}')",
        );
        let started = std::time::Instant::now();
        let out = run_env_block_command(cmd, &python, None, &std::env::temp_dir(), "{}", "written");
        assert_eq!(out, Ok(vec!["A".to_string()]));
        assert!(
            started.elapsed() < Duration::from_secs(20),
            "must not ride the deadline"
        );
    }

    /// A child that exits before reading its (large) request — the stdin
    /// write fails with a broken pipe — still reports ITS OWN stderr.
    #[test]
    fn a_child_exiting_before_reading_stdin_keeps_its_stderr() {
        let python = vco_lib_python().unwrap();
        let mut cmd = Command::new(&python);
        cmd.arg("-c")
            .arg("import sys; sys.stderr.write('loud-failure-reason'); sys.exit(3)");
        let body = "x".repeat(1 << 20);
        let err =
            run_env_block_command(cmd, &python, None, &std::env::temp_dir(), &body, "written")
                .unwrap_err();
        assert!(err.contains("loud-failure-reason"), "{}", err);
    }

    /// A refusal must come back as `Err` carrying the child's own message
    /// (it names the file and why) — that string is what reaches the GUI.
    #[test]
    fn write_env_block_output_parses_ok_refusal_and_garbage() {
        assert_eq!(
            parse_env_block_output(br#"{"ok": true, "written": ["A", "B"]}"#, b"", "written"),
            Ok(vec!["A".to_string(), "B".to_string()])
        );
        let refused = parse_env_block_output(
            br#"{"ok": false, "error": "settings_write_refused", "message": "/p/.claude/settings.json was NOT updated: it is not valid JSON"}"#,
            b"",
            "written",
        )
        .unwrap_err();
        assert!(refused.contains("NOT updated") && refused.contains("settings_write_refused"));
        let garbage = parse_env_block_output(b"Traceback ...", b"ModuleNotFoundError", "written")
            .unwrap_err();
        assert!(garbage.contains("unreadable output") && garbage.contains("ModuleNotFoundError"));
    }
}

/// v0.2.97: the project `.env` verbs end to end — a real `launcher.db` in a
/// scratch state dir, the real `python -m vco_lib.env_template` child.
#[cfg(test)]
mod env_template_tests {
    use super::*;
    use vct_launcher_core::db::models::ProjectHost;
    use vct_launcher_core::test_env::{state_dir_guard, StateDirGuard};

    const PORTS: EnvTemplatePorts = EnvTemplatePorts {
        weaviate: 8081,
        ollama: 11435,
        code_embed: 11440,
    };

    /// A scratch state dir whose `launcher.db` holds project `name` at a
    /// fresh folder inside it. Keep the guard alive for the whole test.
    fn fixture(name: &str) -> (StateDirGuard, String, std::path::PathBuf) {
        let guard = state_dir_guard();
        let folder = guard.path().join("project");
        std::fs::create_dir_all(&folder).unwrap();
        let db = Db::open().unwrap();
        let id = uuid::Uuid::new_v4().to_string();
        let slug = db.generate_unique_slug(name).unwrap();
        db.insert_project(
            &id,
            name,
            &folder.display().to_string(),
            ProjectHost::Base,
            &slug,
        )
        .unwrap();
        drop(db);
        (guard, id, folder)
    }

    /// Every ACTIVE value of `key`, in file order.
    fn assignments(text: &str, key: &str) -> Vec<String> {
        let prefix = format!("{}=", key);
        text.lines()
            .filter_map(|l| l.trim().strip_prefix(&prefix).map(str::to_string))
            .collect()
    }

    #[test]
    fn env_template_flags_carry_the_root_only_when_known() {
        let ports = EnvTemplatePorts {
            weaviate: 18081,
            ollama: 11435,
            code_embed: 11440,
        };
        assert_eq!(
            env_template_flags(Some(Path::new("/orch")), ports),
            [
                "--orchestrator-root",
                "/orch",
                "--weaviate-port",
                "18081",
                "--ollama-port",
                "11435",
                "--code-embed-port",
                "11440"
            ]
        );
        assert!(!env_template_flags(None, ports)
            .iter()
            .any(|f| f == "--orchestrator-root"));
    }

    #[test]
    fn apply_creates_the_env_with_scaffold_and_block_at_the_launcher_ports() {
        let (_guard, id, folder) = fixture("Acme");
        let ports = EnvTemplatePorts {
            weaviate: 18081,
            ..PORTS
        };
        let reply = apply_project_env_template(None, &folder, &id, ports).unwrap();
        assert_eq!(reply["report"]["action"], serde_json::json!(["created"]));

        let text = std::fs::read_to_string(folder.join(".env")).unwrap();
        assert_eq!(assignments(&text, "KG_COLLECTION"), ["Acme_KnowledgeGraph"]);
        assert_eq!(assignments(&text, "PROJECT_NAME"), ["Acme"]);
        // PR-3: a launcher-resolved non-default port reaches the file.
        assert_eq!(
            assignments(&text, "WEAVIATE_URL"),
            ["http://localhost:18081"]
        );
        // Bug 33 scaffold: optional keys are commented placeholders only.
        assert!(text.contains("# OPENAI_API_KEY=\n") && text.contains("# GITHUB_TOKEN=\n"));
        assert!(assignments(&text, "OPENAI_API_KEY").is_empty());
        // B7: the telemetry placeholder is the canonical key, never the alias.
        assert!(text.contains("# VCT_TELEMETRY=") && !text.contains("VIBECODED_TELEMETRY"));
        // v0.2.111 B5-M1: the retired per-project RL server pin is not suggested.
        for retired in [
            "RL_SERVER_URL",
            "RL_SERVER_PORT",
            "RL_PROJECT_ROOT",
            "Pro tier",
        ] {
            assert!(!text.contains(retired), "{retired}");
        }
    }

    #[test]
    fn apply_keeps_user_lines_folds_legacy_lines_and_is_idempotent() {
        let (_guard, id, folder) = fixture("Acme");
        let user = "OPENAI_API_KEY=sk-user\nKG_COLLECTION=MyCustom_KG\n";
        std::fs::write(
            folder.join(".env"),
            format!(
                "{user}\n# added by vco 2026-05-06: appended missing canonical keys\n\
                 # CODE_EMBED_URL=\nPROJECT_NAME=<project>\n# GITHUB_TOKEN=\n"
            ),
        )
        .unwrap();

        let reply = apply_project_env_template(None, &folder, &id, PORTS).unwrap();
        let first = std::fs::read_to_string(folder.join(".env")).unwrap();
        assert!(first.starts_with(user), "user lines untouched:\n{first}");
        assert_eq!(assignments(&first, "KG_COLLECTION"), ["MyCustom_KG"]);
        assert_eq!(assignments(&first, "PROJECT_NAME"), ["Acme"]);
        assert_eq!(assignments(&first, "OPENAI_API_KEY"), ["sk-user"]);
        assert_eq!(
            assignments(&first, "CODE_EMBED_URL"),
            ["http://localhost:11440"]
        );
        assert!(first.contains("# GITHUB_TOKEN=\n") && !first.contains("<project>\n"));
        assert_eq!(
            reply["report"]["user_set"],
            serde_json::json!(["KG_COLLECTION"])
        );

        let again = apply_project_env_template(None, &folder, &id, PORTS).unwrap();
        assert_eq!(std::fs::read_to_string(folder.join(".env")).unwrap(), first);
        assert_eq!(again["report"]["action"], serde_json::json!(["unchanged"]));
    }

    #[test]
    fn reference_writes_the_sidecar_and_never_the_live_env() {
        let (_guard, id, folder) = fixture("Acme");
        let live = "KG_COLLECTION=LegacyBare\nUSER_KEY=keep\n";
        std::fs::write(folder.join(".env"), live).unwrap();

        write_project_env_reference(None, &folder, &id, PORTS).unwrap();

        assert_eq!(std::fs::read_to_string(folder.join(".env")).unwrap(), live);
        let sidecar = std::fs::read_to_string(folder.join(".env.vco.reference")).unwrap();
        assert_eq!(
            assignments(&sidecar, "KG_COLLECTION"),
            ["Acme_KnowledgeGraph"]
        );
        assert_eq!(assignments(&sidecar, "PROJECT_NAME"), ["Acme"]);
        assert!(sidecar.contains("safe_add_skipped_env_merge"));
    }

    /// Review R5 F40: the unregister's `.env` strip removes VCO's managed
    /// block WHOLE (a by-name strip left its markers and comments behind) and
    /// keeps the user's lines. Review R6 F47: a user's OWN assignment of a
    /// managed key is left and reported, never removed.
    #[test]
    fn strip_removes_the_whole_block_and_keeps_user_lines() {
        let (_guard, id, folder) = fixture("Acme");
        std::fs::write(folder.join(".env"), "USER_KEY=keep\nPROJECT_NAME=Mine\n").unwrap();
        apply_project_env_template(None, &folder, &id, PORTS).unwrap();
        let outcome =
            strip_project_env_keys(None, &folder, &["KG_COLLECTION", "PROJECT_NAME"]).unwrap();
        assert!(
            outcome.removed.iter().any(|k| k == "KG_COLLECTION"),
            "{outcome:?}"
        );
        assert_eq!(outcome.left, vec!["PROJECT_NAME".to_string()]);
        assert!(
            !outcome.removed.iter().any(|k| k == "PROJECT_NAME"),
            "{outcome:?}"
        );
        assert_eq!(
            std::fs::read_to_string(folder.join(".env")).unwrap(),
            "USER_KEY=keep\nPROJECT_NAME=Mine\n"
        );
    }

    /// The "Migrate from .env" rewrite, through the one writer: only the
    /// hub-confirmed keys change, structure kept (the byte shapes the retired
    /// Rust mirror pinned, now the Python writer's).
    #[test]
    fn sentinel_rewrites_only_the_confirmed_keys() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(
            dir.path().join(".env"),
            "export OPENAI_API_KEY=sk-canary-not-real-7c1f  # team\nB_SECRET=two\nPLAIN=keep\n",
        )
        .unwrap();
        let replaced = sentinel_project_env_keys(None, dir.path(), &["OPENAI_API_KEY"]).unwrap();
        assert_eq!(replaced, 1);
        assert_eq!(
            std::fs::read_to_string(dir.path().join(".env")).unwrap(),
            "export OPENAI_API_KEY=__vco_keychain__  # team\nB_SECRET=two\nPLAIN=keep\n"
        );
    }

    #[test]
    fn reference_does_not_create_a_live_env() {
        let (_guard, id, folder) = fixture("X");
        write_project_env_reference(None, &folder, &id, PORTS).unwrap();
        assert!(folder.join(".env.vco.reference").exists());
        assert!(
            !folder.join(".env").exists(),
            "safe-add must not create a live .env"
        );
    }

    #[test]
    fn an_unknown_project_is_an_error_naming_the_reason_and_writes_nothing() {
        let (_guard, _id, folder) = fixture("X");
        let err = apply_project_env_template(None, &folder, "ghost-id", PORTS).unwrap_err();
        assert!(err.contains("project_not_found"), "{err}");
        assert!(!folder.join(".env").exists());
    }
}

/// v0.2.111: the telemetry master switch through its one Python home — the
/// verb the launcher's Preferences / Telemetry page controls call. The rule
/// and the writer's byte contract are pinned in Python
/// (`tests/test_v0111_telemetry_master_switch.py`); these pin the bridge.
#[cfg(test)]
mod telemetry_master_tests {
    use super::*;

    #[test]
    fn reads_then_turns_on_the_env_line_keeping_every_other_byte() {
        let dir = tempfile::tempdir().unwrap();
        let env = dir.path().join(".env");
        std::fs::write(
            &env,
            "OPENAI_API_KEY=sk-canary-not-real\r\nVCT_TELEMETRY=false\r\n",
        )
        .unwrap();

        let state = telemetry_master(Some(dir.path()), None).unwrap();
        assert_eq!(
            (state.on, state.source.as_str(), state.action.as_deref()),
            (false, "env_file", None)
        );

        let state = telemetry_master(Some(dir.path()), Some(true)).unwrap();
        assert_eq!((state.on, state.action.as_deref()), (true, Some("set")));
        assert_eq!(
            std::fs::read(&env).unwrap(),
            b"OPENAI_API_KEY=sk-canary-not-real\r\nVCT_TELEMETRY=true\r\n"
        );
    }

    #[test]
    fn turning_it_to_what_it_already_reads_writes_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let env = dir.path().join(".env");
        std::fs::write(&env, "VCT_TELEMETRY=\"TRUE\"\n").unwrap();
        let state = telemetry_master(Some(dir.path()), Some(true)).unwrap();
        assert_eq!(
            (state.on, state.action.as_deref()),
            (true, Some("unchanged"))
        );
        assert_eq!(std::fs::read(&env).unwrap(), b"VCT_TELEMETRY=\"TRUE\"\n");

        let state = telemetry_master(Some(dir.path()), Some(false)).unwrap();
        assert_eq!((state.on, state.action.as_deref()), (false, Some("set")));
        assert_eq!(std::fs::read(&env).unwrap(), b"VCT_TELEMETRY=false\n");
    }

    /// The consent verb's argv: every category as `--kebab on|off`, the flags
    /// `python -m VCThelpers.telemetry consent set` parses
    /// (tests/test_telemetry_upload_e2e.py runs that same argv for real).
    #[test]
    fn the_consent_verb_names_each_category_as_a_kebab_flag() {
        let args = telemetry_consent_args(&[("rl_data", false), ("hardware", true)]);
        assert_eq!(
            args,
            [
                "-m",
                "VCThelpers.telemetry",
                "consent",
                "set",
                "--rl-data",
                "off",
                "--hardware",
                "on"
            ]
        );
        let reply: TelemetryConsentReply = serde_json::from_value(serde_json::json!({
            "ok": true, "consent": {"rl_data": false}, "discarded": {"rl_data": 3}
        }))
        .unwrap();
        assert_eq!(reply.discarded.get("rl_data"), Some(&3));
        let err = telemetry_consent(None, &[("rl_data", false)]).unwrap_err();
        assert!(err.contains("orchestrator clone"), "{err}");
    }

    #[test]
    fn a_missing_env_or_root_is_an_error_and_nothing_is_created() {
        let dir = tempfile::tempdir().unwrap();
        let err = telemetry_master(Some(dir.path()), Some(true)).unwrap_err();
        assert!(
            err.contains("installer") && err.contains("set_failed"),
            "{err}"
        );
        assert!(!dir.path().join(".env").exists());
        let err = telemetry_master(None, None).unwrap_err();
        assert!(err.contains("orchestrator clone"), "{err}");
    }
}
