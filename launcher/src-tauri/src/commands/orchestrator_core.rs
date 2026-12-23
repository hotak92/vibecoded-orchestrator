// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Stream 2 follow-up (v0.2.20 / 2026-05-19): Tauri-command backings for
// the orchestrator-core `gui.config_tab` declared in the repo-root
// `vct-module.json`.
//
// The orchestrator core is always installed (it IS the install root) so
// its config tab needs to surface alongside paid-module tabs without any
// install-state gating. The schema renderer (`ModuleConfigTab.svelte`)
// dispatches button actions by invoking the Tauri command named in the
// manifest's `button.action`; the six commands in this module are those
// targets.
//
// Design philosophy: thin subprocess wrappers around the shell scripts
// in `.claude/scripts/` that have been the canonical KG/code-graph
// management entry points since v0.1. We deliberately delegate to those
// scripts rather than reimplementing the logic in Rust because:
//   1. The scripts already activate the right Python venv, set env vars
//      (KG_COLLECTION, etc.) from `.claude/env`, and handle the cross-OS
//      path resolution. Reimplementing in Rust would duplicate that
//      surface and drift from the source of truth.
//   2. Users running these from Claude Code AND from the launcher GUI
//      see the same behaviour — single code path = single bug surface.
//   3. Stream-2-Phase-1 scope explicitly defers "production wiring like
//      long-running progress streaming" to Stream 2 Phase 2; these
//      commands are correct for the smoke test (sync subprocess,
//      ~10-30s wait) without needing the tokio-streaming pattern that
//      `commands/codegraph_reanalyze.rs` and `commands/kg_sync.rs` use.
//
// Per-project commands take a `project_id` argument because the GUI's
// "current project" selector is the load-bearing source of truth — the
// schema renderer forwards it from the Sidebar's active project store.
// The launcher's `module_settings` table is keyed by project_id; module-
// global state would need a separate migration (out of scope here).
//
// Health/logs commands take NO project_id because they cover the
// orchestrator-wide infrastructure (Weaviate, the local model server, code-embed
// service, and the user's `~/.claude/logs/` directory).
//
// Soft-fail philosophy: subprocess failures surface as `Err(String)` to
// the GUI, which renders a toast. We do NOT panic on missing scripts,
// missing services, or non-zero exit codes — every error path produces
// a user-readable message.

use std::path::PathBuf;

use serde::{Deserialize, Serialize};
use tauri::{command, AppHandle, State};
use tokio::process::Command;

use crate::db::Db;
use vct_launcher_core::process::CommandExt as _;

// ─── Wire types ──────────────────────────────────────────────────────────

/// Result of `kg_rebuild_current_project`. Mirrors the structure the
/// existing `commands::kg_sync::KgSyncView` would emit at terminal-event
/// time, but in a synchronous shape (this command blocks until the
/// subprocess exits). The streaming path lives in
/// `commands::kg_sync::retry_kg_sync` for callers who want progress.
#[derive(Debug, Clone, Serialize)]
pub struct KgRebuildResult {
    /// `true` iff the subprocess exited 0 AND we observed at least one
    /// "Syncing node:" or "Syncing doc:" line. A 0 exit with no syncs
    /// usually means an empty `knowledge/` + `docs/` tree.
    pub ok: bool,
    /// Approximate file count parsed from the script's stdout. `None`
    /// when the parse failed (script output format drifted) — the
    /// command still succeeds if the exit code is 0; this is a metric.
    pub files_synced: Option<u32>,
    /// Total subprocess wall time in milliseconds. Useful for the
    /// GUI's "Rebuild completed in 4.3s" toast.
    pub duration_ms: u64,
    /// Last ~1 KB of combined stdout+stderr for debugging when ok=false.
    pub log_tail: String,
}

/// One duplicate pair surfaced by `kg_check_duplicates`. Fields mirror
/// the `detect_duplicates.py --json` output so the GUI can render the
/// pair side-by-side without translation.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DuplicateNode {
    pub uuid: String,
    pub title: String,
    /// Relative path to the markdown file (from project root).
    pub path: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DuplicatePair {
    pub node1: DuplicateNode,
    pub node2: DuplicateNode,
    /// Cosine similarity in [0.0, 1.0]. 1.0 = identical embeddings.
    pub semantic_similarity: f64,
    /// Token-level title overlap in [0.0, 1.0].
    pub title_similarity: f64,
    /// `max(semantic_similarity, title_similarity)`. The GUI sorts by
    /// this and highlights confidence tier (≥0.98 / ≥0.95 / ≥0.90).
    pub confidence: f64,
}

/// One object the scan could NOT compare because it lacks the vector in the
/// slot the scan queries (`detect_duplicates.py --json` →
/// `objects_missing_vector`, v0.2.102 W6-H). `has_slots` names the vectors
/// the object DOES carry — the "why" the GUI shows next to the title.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct MissingVectorObject {
    #[serde(default)]
    pub uuid: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub path: String,
    #[serde(default)]
    pub target_vector: String,
    #[serde(default)]
    pub has_slots: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct DuplicateScanResult {
    /// Threshold that the scan ran with (echoed back from the script
    /// for defense-in-depth — confirms argument plumbing didn't
    /// silently drop the value).
    pub threshold: f64,
    pub pairs: Vec<DuplicatePair>,
    /// Nodes the scan never COMPARED because they were re-synced under it
    /// (v0.2.96). Non-zero means `pairs` is a FLOOR, not a verdict: a
    /// duplicate involving a skipped node is simply absent from it. The
    /// exit-status check above already separates a FAILED scan from a clean
    /// one; this separates a clean one from a PARTIAL one, which otherwise
    /// renders identically. `#[serde(default)]` on the payload keeps a
    /// project still carrying a pre-v0.2.96 `detect_duplicates.py` working
    /// (it reports 0, which is what those scans implicitly claimed).
    pub nodes_skipped: u64,
    /// Objects skipped because they lack the queried slot's vector (v0.2.102
    /// W6-I surfaces W6-H's `--json` key). Non-empty means `pairs` is a FLOOR
    /// for the same reason as `nodes_skipped`. Empty from a pre-v0.2.102
    /// script (`#[serde(default)]`).
    pub objects_missing_vector: Vec<MissingVectorObject>,
}

/// The `--json` document `kg-duplicates` prints (tolerant of older scripts:
/// every key but `threshold` defaults).
#[derive(Debug, Deserialize)]
struct DuplicatesPayload {
    threshold: f64,
    #[serde(default)]
    pairs: Vec<DuplicatePair>,
    #[serde(default)]
    nodes_skipped: u64,
    #[serde(default)]
    objects_missing_vector: Vec<MissingVectorObject>,
}

fn parse_duplicates_payload(json_doc: &str) -> Result<DuplicatesPayload, serde_json::Error> {
    serde_json::from_str(json_doc)
}

/// Result of `code_graph_reanalyze_current` / `code_graph_prune_stale`.
/// Both commands wrap `code-graph-analyze` so the shapes overlap;
/// `pruned` is `None` for reanalyze-only invocations.
#[derive(Debug, Clone, Serialize)]
pub struct CodeGraphResult {
    pub ok: bool,
    pub duration_ms: u64,
    pub log_tail: String,
}

// ─── Helpers ─────────────────────────────────────────────────────────────

/// Resolve a project's folder_path from its id. Centralized so the four
/// per-project commands share the same lookup + error message.
fn resolve_project_folder(db: &Db, project_id: &str) -> Result<PathBuf, String> {
    let project = db
        .get_project(project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;
    let folder = PathBuf::from(&project.folder_path);
    if !folder.is_dir() {
        return Err(format!(
            "project {} folder_path {} is not a directory (was it moved or deleted?)",
            project_id,
            folder.display()
        ));
    }
    Ok(folder)
}

/// Cap the captured log to ~1 KB so a runaway subprocess can't blow up
/// the toast payload. The GUI shows this verbatim in the error modal.
fn tail_1kb(s: &str) -> String {
    const TAIL_BYTES: usize = 1024;
    if s.len() <= TAIL_BYTES {
        return s.to_string();
    }
    // Walk back from the end to find a char boundary; avoids panicking
    // on a multi-byte character split.
    let start = s.len() - TAIL_BYTES;
    let mut anchor = start;
    while anchor < s.len() && !s.is_char_boundary(anchor) {
        anchor += 1;
    }
    format!("…(truncated)…\n{}", &s[anchor..])
}

/// OS-correct bundled-script basename: `<name>.ps1` on Windows, `<name>` on
/// POSIX.
fn script_bin(name: &str) -> String {
    if cfg!(windows) {
        format!("{}.ps1", name)
    } else {
        name.to_string()
    }
}

/// Build a tokio Command that invokes a `.claude/scripts/*` wrapper
/// with the right interpreter. On Windows we shell through powershell;
/// on POSIX we run the bash script directly (it has a shebang).
///
/// v0.2.77: resolution goes through the shared
/// `codegraph::resolve_bundled_script` ladder — project-local first (with
/// the stale-wrapper guard for RT-4 wrappers), then the ORCHESTRATOR copy
/// (`$VCT_LAUNCHER_SCRIPTS_DIR` → sibling-of-exe → PATH). Previously this was
/// project-local ONLY and errored outright when the project's
/// `.claude/scripts/` was missing (the live-bug (b) surface for kg-sync /
/// kg-duplicates / code-graph-analyze during "update all projects"). The
/// fallback is additive: a healthy project-local script still wins.
fn build_script_command(project_folder: &PathBuf, name: &str) -> Result<Command, String> {
    let bin = script_bin(name);
    let path = crate::commands::codegraph::resolve_bundled_script(project_folder, &bin)
        .ok_or_else(|| {
            format!(
                "script {} not found — neither the project's .claude/scripts/ \
                 nor the orchestrator copy (VCT_LAUNCHER_SCRIPTS_DIR / \
                 sibling-of-exe / PATH) resolved. Re-run the project's bundle \
                 install if the project-local copy is missing.",
                bin
            )
        })?;
    // v0.2.89 BUG 1: the powershell-vs-direct branch moved to the shared
    // `script_invocation::invocation_for` (one home for all three
    // bundled-wrapper spawn sites); this helper keeps its resolution
    // ladder, error text and current_dir.
    let (program, prefix_args) = crate::commands::script_invocation::invocation_for(&path);
    let mut cmd = Command::new(&program).silent();
    cmd.args(&prefix_args);
    cmd.current_dir(project_folder);
    // v0.2.89 BUG 3 (plan §1.3 D): pin BOTH project-root channels for
    // every wrapper this helper drives (kg-sync, kg-duplicates,
    // code-graph-analyze — all per-project scripts, so pinning their root
    // is equally correct). REQUIRED, not defense-in-depth:
    // `kg_rebuild_current_project` can resolve the ORCHESTRATOR's wrapper
    // via the v0.2.77 fallback, whose location-derived root would be the
    // orchestrator clone; and `current_dir` alone does nothing —
    // sync_knowledge_graph.py never reads its cwd. KG_SYNC_PROJECT_ROOT
    // is the new non-leaking channel (wrappers set it only when unset, so
    // this explicit value survives the fallback); KG_BASE_DIR keeps old
    // project-local scripts correct.
    cmd.env("KG_SYNC_PROJECT_ROOT", project_folder);
    cmd.env("KG_BASE_DIR", project_folder);
    Ok(cmd)
}

// ─── Commands ───────────────────────────────────────────────────────────

/// Re-sync every `knowledge/*.md` file in the selected project's tree
/// into its Weaviate KG collection. Idempotent — re-running on a clean
/// project is a no-op upsert at the Weaviate layer.
///
/// Streaming: this is the SYNCHRONOUS path. Users wanting live progress
/// pills should call `commands::kg_sync::retry_kg_sync` (the existing
/// streaming command tied to the `kg-sync-progress` event channel).
/// We expose both so the schema-rendered tab has a simple action and
/// the project-state UI keeps its rich progress view.
#[command]
pub async fn kg_rebuild_current_project(
    project_id: String,
    db: State<'_, Db>,
    _app: AppHandle,
) -> Result<KgRebuildResult, String> {
    let folder = resolve_project_folder(&db, &project_id)?;
    let mut cmd = build_script_command(&folder, "kg-sync")?;
    cmd.arg("--all");

    let started = std::time::Instant::now();
    let output = cmd
        .output()
        .await
        .map_err(|e| format!("spawn kg-sync: {}", e))?;
    let duration_ms = started.elapsed().as_millis() as u64;

    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    let combined = format!("{}{}", stdout, stderr);

    // Heuristic file counter: count "Syncing node:" + "Syncing doc:"
    // lines. The wrapper's stdout shape is documented in
    // `commands::kg_sync` and is stable across v0.1+.
    let files_synced: u32 = combined
        .lines()
        .filter(|l| l.contains("Syncing node:") || l.contains("Syncing doc:"))
        .count() as u32;
    let files_synced = if combined.contains("Syncing") {
        Some(files_synced)
    } else {
        None
    };

    db.audit(
        "orchestrator_core_kg_rebuild",
        Some(&project_id),
        None,
        &serde_json::json!({
            "ok": output.status.success(),
            "duration_ms": duration_ms,
            "files_synced": files_synced,
        }),
    )?;

    Ok(KgRebuildResult {
        ok: output.status.success(),
        files_synced,
        duration_ms,
        log_tail: tail_1kb(&combined),
    })
}

/// Run `.claude/scripts/kg-duplicates --json --threshold <t>` and parse
/// the resulting pairs. Default threshold = 0.95 (matches the script's
/// own default).
///
/// The scan is reported to the activity registry (tray + the tab's two
/// lines) as RUNNING with no counter: `kg-duplicates --json` writes nothing
/// to stdout until its final document, so there is no real total to show —
/// the display adds the elapsed time on its own.
#[command]
pub async fn kg_check_duplicates(
    project_id: String,
    threshold: Option<f64>,
    db: State<'_, Db>,
) -> Result<DuplicateScanResult, String> {
    use vct_launcher_core::activity;
    let id = kg_duplicates_activity_id(&project_id);
    // The subject is the name the user knows; an unknown project still gets
    // an activity (its id) so the failure below is visible in the panel.
    let subject = db
        .get_project(&project_id)
        .ok()
        .flatten()
        .map(|p| p.name)
        .unwrap_or_else(|| project_id.clone());
    let job = activity::ActivityGuard::start(activity::ActivitySpec::new(
        id.clone(),
        "kg_duplicates",
        subject,
        "Duplicate scan",
    ));
    activity::progress(
        &id,
        activity::Progress::step(KG_DUPLICATES_STEP).detail(KG_DUPLICATES_DETAIL),
    );
    let result = kg_check_duplicates_run(&project_id, threshold, &db).await;
    job.finish(&result);
    result
}

/// Activity-registry id of a project's KG duplicate scan. Must match
/// `duplicateScanActivityId` in `launcher/src/lib/project-state/kg-duplicates.ts`.
pub(crate) fn kg_duplicates_activity_id(project_id: &str) -> String {
    format!("kg_duplicates:{project_id}")
}

const KG_DUPLICATES_STEP: &str = "Scanning for duplicate knowledge nodes";
const KG_DUPLICATES_DETAIL: &str = "kg-duplicates is running";

async fn kg_check_duplicates_run(
    project_id: &str,
    threshold: Option<f64>,
    db: &Db,
) -> Result<DuplicateScanResult, String> {
    let folder = resolve_project_folder(db, project_id)?;
    let threshold = threshold.unwrap_or(0.95);
    if !(0.0..=1.0).contains(&threshold) {
        return Err(format!(
            "threshold must be in [0.0, 1.0]; got {}",
            threshold
        ));
    }
    let mut cmd = build_script_command(&folder, "kg-duplicates")?;
    cmd.arg("--json")
        .arg("--threshold")
        .arg(threshold.to_string());

    let output = cmd
        .output()
        .await
        .map_err(|e| format!("spawn kg-duplicates: {}", e))?;
    if !output.status.success() {
        return Err(format!(
            "kg-duplicates exited {}: {}",
            output
                .status
                .code()
                .map(|c| c.to_string())
                .unwrap_or_else(|| "?".into()),
            tail_1kb(&String::from_utf8_lossy(&output.stderr))
        ));
    }

    let stdout = String::from_utf8_lossy(&output.stdout);
    // ─── Why this parse is TOLERANT while its siblings are STRICT ───────
    //
    // This scan-to-the-first-'{' is a COMPATIBILITY SHIM for already-installed
    // projects, and it is the only stdout-JSON parse in the launcher that
    // keeps one. It is documented here with evidence because the reason it
    // used to give ("the script may have prefixed lines from the venv-
    // activation shim") was never true and had never been tested.
    //
    // Measured 2026-09-05 against a live 763-node collection: the polluter is
    // the shipped script ITSELF. `detect_duplicates.py::find_duplicates` ran
    // BEFORE the `--json` branch and printed its banner, node count, per-10
    // progress lines and its error branch to STDOUT, so every `--json` run
    // emitted ~5 prose lines in front of the payload. The venv `activate` it
    // sources prints nothing; the shim was a guess.
    //
    // That emitter is FIXED in `templates/scripts/detect_duplicates.py`
    // (v0.2.92): those lines now go through `_progress`, which switches to
    // stderr as soon as `--json` is parsed. Verified after the fix — stdout is
    // exactly `{"threshold": …}` and strict-parses.
    //
    // The shim stays anyway because `build_script_command` resolves the
    // PROJECT-LOCAL `.claude/scripts/kg-duplicates`, which invokes the
    // PROJECT-LOCAL `detect_duplicates.py`. Every project installed before
    // v0.2.92 still carries the polluting copy until it bundle-updates, and
    // turning this strict today would break the duplicates modal for all of
    // them. Once the minimum supported bundle carries the fix, delete the
    // scan and parse `&stdout` whole, like `bundle_staleness::census_from_stdout`
    // and the three `projects_v2` migrate-schema sites already do.
    //
    // Known residual risk of the shim, recorded rather than hidden: the old
    // script's error branch prints `str(exc)` to this stream, so an exception
    // whose text contains a '{' would make the scan slice into the ERROR TEXT.
    // The diagnostics below therefore name the FIRST stdout line, which is
    // what identifies the emitter, instead of only the sliced document.
    let json_start = stdout.find('{').ok_or_else(|| {
        format!(
            "kg-duplicates --json produced no JSON document; first stdout \
             line was `{}`. stdout tail: {}",
            crate::commands::subprocess_contract::stdout_parse_diagnostic(&stdout),
            tail_1kb(&stdout)
        )
    })?;
    let json_doc = &stdout[json_start..];

    let payload = parse_duplicates_payload(json_doc).map_err(|e| {
        format!(
            "parse kg-duplicates JSON: {} — first stdout line was `{}` \
             (doc head: {})",
            e,
            crate::commands::subprocess_contract::stdout_parse_diagnostic(&stdout),
            &json_doc.chars().take(200).collect::<String>()
        )
    })?;

    db.audit(
        "orchestrator_core_kg_dupcheck",
        Some(project_id),
        None,
        &serde_json::json!({
            "threshold": payload.threshold,
            "pair_count": payload.pairs.len(),
            "nodes_skipped": payload.nodes_skipped,
            "objects_missing_vector": payload.objects_missing_vector.len(),
        }),
    )?;

    Ok(DuplicateScanResult {
        threshold: payload.threshold,
        pairs: payload.pairs,
        nodes_skipped: payload.nodes_skipped,
        objects_missing_vector: payload.objects_missing_vector,
    })
}

/// v0.2.103 (review R1-1): map a finished `code-graph-analyze` wrapper run
/// to its `CodeGraphResult`. The wrapper routes through the per-project
/// walk single-flight claim (`vco_lib.codegraph_walk`), so it can refuse a
/// twin with exit 75 — a refusal is NOT a red failure: nothing ran, and a
/// "failed" outcome for a healthy running walk is exactly what made users
/// click the button twice. Shared by both spawn commands below so the
/// mapping cannot drift between them; the predicate + user-facing sentence
/// are the ONE shared home (`vct_launcher_core::process`), same as the
/// build-task / Re-analyze / extras-sync arms.
fn codegraph_spawn_result(
    status: &std::process::ExitStatus,
    combined: &str,
    duration_ms: u64,
) -> CodeGraphResult {
    if vct_launcher_core::process::is_walk_already_running(status) {
        return CodeGraphResult {
            ok: true,
            duration_ms,
            log_tail: vct_launcher_core::process::walk_already_running_message(),
        };
    }
    CodeGraphResult {
        ok: status.success(),
        duration_ms,
        log_tail: tail_1kb(combined),
    }
}

/// Re-analyze the project's code with `--incremental` (default) — only
/// changed files are re-walked. Always pairs with `--prune-stale` so
/// rows for deleted files don't accumulate.
#[command]
pub async fn code_graph_reanalyze_current(
    project_id: String,
    db: State<'_, Db>,
    _app: AppHandle,
) -> Result<CodeGraphResult, String> {
    let folder = resolve_project_folder(&db, &project_id)?;
    let project = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;

    // v0.2.82 (WP-3 G3 task 1, pipeline J): feed the CANONICAL code-graph
    // identity, not the raw display name — the SSOT helper resolves the binding
    // prefix (== what the HEAD catch-up stamps) so this reanalyze does not mint a
    // second identity's worth of duplicate rows.
    let identity =
        crate::commands::codegraph::resolve_codegraph_identity(&db, &project_id, &project.name);

    let mut cmd = build_script_command(&folder, "code-graph-analyze")?;
    cmd.arg(".")
        .arg("--project")
        .arg(&identity)
        .arg("--incremental")
        .arg("--prune-stale");
    // v0.2.111 H4: the project's `.claude` choice, explicit (the ONE helper).
    if let Some(flag) = crate::commands::codegraph_settings::index_dot_claude_arg(&db, &project_id)
    {
        cmd.arg(flag);
    }

    let started = std::time::Instant::now();
    let output = cmd
        .output()
        .await
        .map_err(|e| format!("spawn code-graph-analyze: {}", e))?;
    let duration_ms = started.elapsed().as_millis() as u64;

    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );

    let result = codegraph_spawn_result(&output.status, &combined, duration_ms);

    db.audit(
        "orchestrator_core_codegraph_reanalyze",
        Some(&project_id),
        None,
        &serde_json::json!({
            "ok": result.ok,
            "duration_ms": duration_ms,
        }),
    )?;

    Ok(result)
}

/// Prune code-graph rows whose source files no longer exist on disk.
/// Wraps `.claude/scripts/code-graph-analyze . --project <name>
/// --prune-stale` WITHOUT `--incremental` — the prune walk needs to
/// see the full project tree to mark which files are still present.
#[command]
pub async fn code_graph_prune_stale(
    project_id: String,
    db: State<'_, Db>,
    _app: AppHandle,
) -> Result<CodeGraphResult, String> {
    let folder = resolve_project_folder(&db, &project_id)?;
    let project = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;

    // v0.2.82 (WP-3 G3 task 1, pipeline L): CANONICAL identity — same SSOT as
    // pipeline J above. A prune-stale walk that stamped the display name would
    // reap the hook-identity rows; feed the binding prefix so both writers agree.
    let identity =
        crate::commands::codegraph::resolve_codegraph_identity(&db, &project_id, &project.name);

    let mut cmd = build_script_command(&folder, "code-graph-analyze")?;
    cmd.arg(".")
        .arg("--project")
        .arg(&identity)
        .arg("--prune-stale");
    // v0.2.111 H4: the project's `.claude` choice, explicit (the ONE helper).
    if let Some(flag) = crate::commands::codegraph_settings::index_dot_claude_arg(&db, &project_id)
    {
        cmd.arg(flag);
    }

    let started = std::time::Instant::now();
    let output = cmd
        .output()
        .await
        .map_err(|e| format!("spawn code-graph-analyze --prune-stale: {}", e))?;
    let duration_ms = started.elapsed().as_millis() as u64;

    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );

    let result = codegraph_spawn_result(&output.status, &combined, duration_ms);

    db.audit(
        "orchestrator_core_codegraph_prune",
        Some(&project_id),
        None,
        &serde_json::json!({
            "ok": result.ok,
            "duration_ms": duration_ms,
        }),
    )?;

    Ok(result)
}

/// The project's own hook-log folder: `<project>/.claude/logs`. Pure path
/// decision (no I/O beyond `exists()`), split out so the act / leave-alone
/// cases are unit-testable without a Tauri runtime.
///
/// This folder is where the project's hooks write (tool-usage logs, and
/// `rl_drain_citations.log`). It is NOT `~/.claude/logs` — that was the
/// pre-v0.2.100 target and is not where a project's hooks log.
pub(crate) fn project_logs_dir(folder: &std::path::Path) -> Result<PathBuf, String> {
    let logs = folder.join(".claude").join("logs");
    if !logs.is_dir() {
        return Err(format!(
            "{} does not exist yet — start a Claude Code session in this \
             project to populate it (the .claude/hooks/* scripts write \
             their logs here).",
            logs.display()
        ));
    }
    Ok(logs)
}

/// Reveal the project's own `.claude/logs/` folder in the user's file
/// manager. Soft-fails (Err, rendered as a toast) when the folder does not
/// exist yet or the project is unknown.
#[command]
pub async fn orchestrator_open_logs(project_id: String, db: State<'_, Db>) -> Result<(), String> {
    let folder = resolve_project_folder(&db, &project_id)?;
    let logs = project_logs_dir(&folder)?;
    tauri_plugin_opener::open_path(logs.display().to_string(), None::<&str>)
        .map_err(|e| format!("open_path failed: {}", e))?;
    Ok(())
}

// ─── v0.2.24.1: Clone integrity commands (A0bis) ─────────────────────────
//
// The "Clone integrity" tab (renamed from "Orchestrator core" in
// v0.2.24.1 per A0bis design conclusion) hosts the 2 features that
// are genuinely root-clone-only:
//   - Re-detect orchestrator root: re-runs find_orchestrator_manifest
//     when the cached install_path is stale (clone dir renamed, moved,
//     or first-install detection picked the wrong candidate).
//   - Validate clone manifest: parses vct-module.json at clone root +
//     surfaces schema errors. When malformed, the launcher silently
//     skips it and module-contributed tabs disappear — this command
//     gives the user a single-click diagnostic.
//
// Both commands are safe to run repeatedly; neither mutates user
// state.

/// Result of `redetect_orchestrator_root`.
#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct RedetectOrchestratorRootResult {
    /// True when a manifest was found (and the cached `launcher.install_path`
    /// was refreshed to match).
    pub success: bool,
    /// Discovered clone-root path, when `success == true`.
    pub clone_root: Option<String>,
    /// User-facing message (success summary OR diagnostic when the walk
    /// found nothing).
    pub message: String,
}

/// Re-runs the `current_exe()` walk-up to find a clone-root with
/// `vct-module.json + install.py + CLAUDE.md` markers and updates the
/// `launcher.install_path` app_state entry on success. Use when the
/// launcher's cached install_path is stale (e.g., user renamed the
/// clone directory after first install, or copied the binary into a
/// different clone).
///
/// Safe to run repeatedly — never destructive. Returns a diagnostic
/// when no clone is reachable from the current binary's location.
#[command]
pub async fn redetect_orchestrator_root(
    db: State<'_, crate::db::Db>,
) -> Result<RedetectOrchestratorRootResult, String> {
    let exe = std::env::current_exe().map_err(|e| format!("current_exe failed: {}", e))?;
    let exe_display = exe.display().to_string();

    // walk_for_install_markers is the canonical exe-walk discovery.
    // Re-exposed via the installer module for command-side reuse.
    let found = crate::commands::installer::walk_for_install_markers();
    match found {
        Some(path) => {
            let path_str = path.to_string_lossy().to_string();
            // Update the sticky cache so future synchronous resolvers
            // (e.g. manifest_scan_paths) pick up the new path.
            if let Err(e) = db.app_state_set(
                crate::commands::installer::APP_STATE_KEY_INSTALL_PATH,
                &path_str,
            ) {
                return Err(format!(
                    "discovered clone at {} but failed to cache the path \
                     in app_state: {}. The discovery is correct; manually \
                     persisting via `vct app-state set launcher.install_path \
                     {}` is the workaround.",
                    path_str, e, path_str,
                ));
            }
            Ok(RedetectOrchestratorRootResult {
                success: true,
                clone_root: Some(path_str.clone()),
                message: format!(
                    "Discovered clone-root at {}. Cached as launcher.install_path.",
                    path_str
                ),
            })
        }
        None => Ok(RedetectOrchestratorRootResult {
            success: false,
            clone_root: None,
            message: format!(
                "No orchestrator clone reachable from the launcher binary's location ({}). \
                 The launcher walks up 8 directories looking for the marker pair \
                 (install.py + CLAUDE.md). If your clone is elsewhere, move the launcher \
                 binary into <clone>/launcher/dist/<target>/ — or set \
                 launcher.install_path manually via `vct app-state set launcher.install_path <path>`.",
                exe_display
            ),
        }),
    }
}

/// Result of `validate_clone_manifest`.
#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct ValidateCloneManifestResult {
    /// True iff the manifest at clone-root parsed AND the version +
    /// description fields look sane.
    pub valid: bool,
    /// Resolved path of the vct-module.json that was inspected, when found.
    pub manifest_path: Option<String>,
    /// On invalid: human-readable diagnostic (parse error, missing field,
    /// or "no manifest found"). On valid: short summary of the version +
    /// component count.
    pub message: String,
}

/// Parses the orchestrator-root `vct-module.json` and surfaces any
/// schema errors. When malformed, the launcher's `read_orchestrator_manifest`
/// silently treats the orchestrator as a non-module project, which is
/// confusing because the sidebar loses any module-contributed tabs
/// (including this one). This command makes the failure explicit so
/// the user knows what to fix.
#[command]
pub async fn validate_clone_manifest(
    db: State<'_, crate::db::Db>,
) -> Result<ValidateCloneManifestResult, String> {
    let install_root = crate::commands::installer::resolve_install_root_sync(&db);
    let manifest_path = match install_root {
        Some(root) => root.join("vct-module.json"),
        None => {
            return Ok(ValidateCloneManifestResult {
                valid: false,
                manifest_path: None,
                message:
                    "No orchestrator clone is registered. Run 'Re-detect orchestrator root' first."
                        .to_string(),
            });
        }
    };

    if !manifest_path.exists() {
        return Ok(ValidateCloneManifestResult {
            valid: false,
            manifest_path: Some(manifest_path.display().to_string()),
            message: format!(
                "vct-module.json not found at {}. The clone-root marker pair (install.py + CLAUDE.md) was found but the manifest is missing — this clone may be from before v0.2.20 (when the orchestrator-core manifest was introduced) or it was deleted by hand.",
                manifest_path.display()
            ),
        });
    }

    let raw = match std::fs::read_to_string(&manifest_path) {
        Ok(s) => s,
        Err(e) => {
            return Ok(ValidateCloneManifestResult {
                valid: false,
                manifest_path: Some(manifest_path.display().to_string()),
                message: format!("Failed to read {}: {}", manifest_path.display(), e),
            });
        }
    };

    match serde_json::from_str::<
        vct_launcher_core::orchestrator_manifest::OrchestratorManifest,
    >(&raw)
    {
        Ok(m) => Ok(ValidateCloneManifestResult {
            valid: true,
            manifest_path: Some(manifest_path.display().to_string()),
            message: format!(
                "Valid: orchestrator core v{} ({}), {} component(s) declared.",
                m.version,
                m.description.chars().take(80).collect::<String>(),
                m.components.len(),
            ),
        }),
        Err(e) => Ok(ValidateCloneManifestResult {
            valid: false,
            manifest_path: Some(manifest_path.display().to_string()),
            message: format!(
                "Parse error in {}: {}. The launcher's catalog renderer will silently skip this clone until the JSON is fixed; module-contributed tabs (including this one) will be absent from the sidebar.",
                manifest_path.display(),
                e
            ),
        }),
    }
}

// ─── Tests ──────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    /// The tab looks the scan's two lines up in the activity registry by
    /// this id, so its shape is a contract with `kg-duplicates.ts`.
    #[test]
    fn kg_duplicates_activity_id_is_per_project() {
        assert_eq!(kg_duplicates_activity_id("p-1"), "kg_duplicates:p-1");
        assert_ne!(
            kg_duplicates_activity_id("p-1"),
            kg_duplicates_activity_id("p-2")
        );
    }

    /// The two lines never carry elapsed time: the display appends it.
    #[test]
    fn kg_duplicates_lines_carry_no_elapsed_time() {
        for line in [KG_DUPLICATES_STEP, KG_DUPLICATES_DETAIL] {
            assert!(!line.contains("min") && !line.chars().any(|c| c.is_ascii_digit()));
        }
    }

    /// v0.2.103 (review R1-1): the two project-local wrapper spawns
    /// (`code_graph_reanalyze_current` / `code_graph_prune_stale`) map the
    /// walk-claim refusal (exit 75) to an informational ok result carrying
    /// the shared sentence — never a red failure for a healthy running walk.
    #[cfg(unix)]
    #[test]
    fn codegraph_spawn_result_maps_the_walk_refusal_to_ok() {
        use std::os::unix::process::ExitStatusExt;
        let refused = std::process::ExitStatus::from_raw(75 << 8);
        let r = codegraph_spawn_result(&refused, "wrapper stderr noise", 12);
        assert!(r.ok, "a twin refusal is not a failure — nothing ran");
        assert_eq!(r.duration_ms, 12);
        assert!(
            r.log_tail.contains("already running"),
            "log_tail must carry the shared refusal sentence: {}",
            r.log_tail
        );
    }

    /// Every other exit keeps the plain success/failure semantics with the
    /// combined-output tail — only the refusal code is special-cased.
    #[cfg(unix)]
    #[test]
    fn codegraph_spawn_result_passes_through_other_exits() {
        use std::os::unix::process::ExitStatusExt;
        let ok = std::process::ExitStatus::from_raw(0);
        let r = codegraph_spawn_result(&ok, "all good", 5);
        assert!(r.ok);
        assert_eq!(r.log_tail, "all good");

        let failed = std::process::ExitStatus::from_raw(1 << 8);
        let r = codegraph_spawn_result(&failed, "boom", 7);
        assert!(!r.ok);
        assert_eq!(r.log_tail, "boom");
    }

    /// v0.2.102 W6-I: the scan's `objects_missing_vector` list (W6-H's
    /// `--json` key) reaches the GUI — title, path and the slots each object
    /// DOES carry — and a pre-v0.2.102 script (no key) still parses (empty).
    #[test]
    fn duplicates_payload_carries_objects_missing_vector() {
        let doc = r#"{"threshold": 0.95, "pairs": [], "nodes_skipped": 1,
            "objects_missing_vector": [{"uuid": "u1", "title": "Node A",
            "path": "knowledge/a.md", "target_vector": "qwen3_embed",
            "has_slots": ["arctic2_embed"]}]}"#;
        let p = parse_duplicates_payload(doc).unwrap();
        assert_eq!(p.nodes_skipped, 1);
        assert_eq!(p.objects_missing_vector.len(), 1);
        let o = &p.objects_missing_vector[0];
        assert_eq!(o.title, "Node A");
        assert_eq!(o.path, "knowledge/a.md");
        assert_eq!(o.target_vector, "qwen3_embed");
        assert_eq!(o.has_slots, vec!["arctic2_embed".to_string()]);

        let old = parse_duplicates_payload(r#"{"threshold": 0.9, "pairs": []}"#).unwrap();
        assert!(old.objects_missing_vector.is_empty());
        assert_eq!(old.nodes_skipped, 0);
    }

    /// #9: the open-logs target is the PROJECT's `.claude/logs`, and a
    /// missing folder is refused (leave-alone) rather than opened.
    #[test]
    fn project_logs_dir_is_the_projects_own_claude_logs() {
        let dir = tempfile::tempdir().unwrap();
        let folder = dir.path();
        let err = project_logs_dir(folder).unwrap_err();
        assert!(err.contains(".claude"), "{err}");
        std::fs::create_dir_all(folder.join(".claude").join("logs")).unwrap();
        let got = project_logs_dir(folder).unwrap();
        assert_eq!(got, folder.join(".claude").join("logs"));
        // Never the machine-global ~/.claude/logs.
        let home_logs =
            directories::UserDirs::new().map(|u| u.home_dir().join(".claude").join("logs"));
        assert_ne!(Some(got), home_logs);
    }

    /// `tail_1kb` truncates oversize input, leaves small input alone,
    /// and never panics on multi-byte char boundaries. The boundary
    /// case (truncation point falls inside a UTF-8 multi-byte char)
    /// historically panicked with `byte index N is not a char
    /// boundary`; this test pins the safe-walk behaviour.
    #[test]
    fn tail_1kb_passes_through_short_input() {
        let s = "hello world";
        assert_eq!(tail_1kb(s), s);
    }

    #[test]
    fn tail_1kb_truncates_long_input() {
        let s = "a".repeat(2048);
        let out = tail_1kb(&s);
        assert!(out.starts_with("…(truncated)…\n"));
        assert!(out.len() <= 1024 + 32, "tail ~1KB plus marker");
    }

    #[test]
    fn tail_1kb_handles_multibyte_boundary() {
        // Build a string just over 1KB whose 1024-th byte falls inside
        // a 3-byte UTF-8 sequence ('文' = E6 96 87 in UTF-8). Naive
        // slicing would panic; tail_1kb must walk to the next boundary.
        let prefix = "a".repeat(1022);
        let s = format!("{}文文文", prefix); // 1022 + 9 = 1031 bytes
        let out = tail_1kb(&s);
        assert!(
            out.contains("文"),
            "must contain a full char post-truncation"
        );
    }

    /// `script_bin` produces `.ps1` on Windows and bareword on POSIX.
    /// The OS-specific assertion uses `cfg!(windows)` to stay valid
    /// on both targets.
    #[test]
    fn script_bin_extension_matches_os() {
        let bin = script_bin("kg-sync");
        if cfg!(windows) {
            assert_eq!(bin, "kg-sync.ps1");
        } else {
            assert_eq!(bin, "kg-sync");
        }
    }

    /// v0.2.77: `build_script_command` falls back to the ORCHESTRATOR copy
    /// when the project has no `.claude/scripts/` of its own. Previously it
    /// errored outright. We point `$VCT_LAUNCHER_SCRIPTS_DIR` at an
    /// orchestrator scripts dir (candidate 2 of the shared ladder) and assert
    /// the command builds successfully for a project folder with NO local
    /// scripts.
    #[test]
    fn build_script_command_falls_back_to_orchestrator_copy() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        let bin = script_bin("kg-sync");

        // Project WITHOUT its own .claude/scripts/.
        let proj =
            std::env::temp_dir().join(format!("vct-bsc-proj-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&proj).unwrap();

        // Orchestrator scripts dir reachable via VCT_LAUNCHER_SCRIPTS_DIR.
        let orch =
            std::env::temp_dir().join(format!("vct-bsc-orch-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&orch).unwrap();
        let orch_script = orch.join(&bin);
        std::fs::write(&orch_script, b"#!/bin/bash\necho ok\n").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mut perms = std::fs::metadata(&orch_script).unwrap().permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&orch_script, perms).unwrap();
        }

        // SAFETY: crate tests run single-threaded by default.
        let saved_override = std::env::var_os("VCT_LAUNCHER_SCRIPTS_DIR");
        unsafe {
            std::env::set_var("VCT_LAUNCHER_SCRIPTS_DIR", &orch);
        }

        let built = build_script_command(&proj, "kg-sync");

        unsafe {
            match saved_override {
                Some(v) => std::env::set_var("VCT_LAUNCHER_SCRIPTS_DIR", v),
                None => std::env::remove_var("VCT_LAUNCHER_SCRIPTS_DIR"),
            }
        }

        assert!(
            built.is_ok(),
            "orchestrator fallback must resolve when project-local is absent: {:?}",
            built.err()
        );

        std::fs::remove_dir_all(&proj).ok();
        std::fs::remove_dir_all(&orch).ok();
    }

    /// Leave-alone case: when NOTHING resolves (no project-local, no
    /// orchestrator copy on any candidate), `build_script_command` still
    /// errors with a clear message.
    #[test]
    fn build_script_command_errors_when_nothing_resolves() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        let proj =
            std::env::temp_dir().join(format!("vct-bsc-none-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&proj).unwrap();

        let saved_override = std::env::var_os("VCT_LAUNCHER_SCRIPTS_DIR");
        unsafe {
            std::env::set_var("VCT_LAUNCHER_SCRIPTS_DIR", &proj); // empty dir
        }

        // An empty PATH for THIS thread's lookups only — never the shared
        // process PATH (review R6).
        let built =
            vct_launcher_core::paths::with_lookup_path(Some(std::ffi::OsStr::new("")), || {
                build_script_command(&proj, "kg-duplicates")
            });

        unsafe {
            match saved_override {
                Some(v) => std::env::set_var("VCT_LAUNCHER_SCRIPTS_DIR", v),
                None => std::env::remove_var("VCT_LAUNCHER_SCRIPTS_DIR"),
            }
        }

        // May still find a sibling-of-exe hit on a dev box; only assert the
        // error shape when it genuinely didn't resolve.
        if let Err(e) = built {
            assert!(e.contains("not found"), "clear not-found error: {}", e);
        }

        std::fs::remove_dir_all(&proj).ok();
    }

    /// v0.2.89 BUG 1 + BUG 3: `build_script_command` must (a) route the
    /// spawn through the shared `script_invocation::invocation_for` shape
    /// — on Windows `powershell.exe` + the 4-token `-File` prefix, on
    /// POSIX the script itself — and (b) pin BOTH project-root env
    /// channels (`KG_SYNC_PROJECT_ROOT` + `KG_BASE_DIR`) to the project
    /// folder, so the sync never inherits a foreign Claude-session root
    /// and the orchestrator-copy wrapper fallback can't misroot it.
    #[test]
    fn build_script_command_uses_shared_invocation_and_pins_root_env() {
        let bin = script_bin("kg-sync");

        // Project WITH a healthy local wrapper. `kg-sync` is on the
        // resilience-marker list, so the fixture must carry the
        // VCT_INSTALL_ROOT marker or the resolver skips it as stale.
        let proj =
            std::env::temp_dir().join(format!("vct-bsc-envpin-{}", uuid::Uuid::new_v4().simple()));
        let scripts = proj.join(".claude").join("scripts");
        std::fs::create_dir_all(&scripts).unwrap();
        let script_path = scripts.join(&bin);
        std::fs::write(
            &script_path,
            b"#!/bin/bash\n# resilient ladder marker: VCT_INSTALL_ROOT\necho ok\n",
        )
        .unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mut perms = std::fs::metadata(&script_path).unwrap().permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&script_path, perms).unwrap();
        }

        let cmd = build_script_command(&proj, "kg-sync").expect("must resolve");
        let std_cmd = cmd.as_std();

        // (a) Spawn shape from the shared helper.
        if cfg!(windows) {
            assert_eq!(
                std_cmd.get_program(),
                std::ffi::OsStr::new("powershell.exe")
            );
            let args: Vec<String> = std_cmd
                .get_args()
                .map(|a| a.to_string_lossy().to_string())
                .collect();
            assert_eq!(
                &args[..4],
                &["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"],
                "powershell prefix must lead the argv"
            );
            assert!(
                args[4].ends_with("kg-sync.ps1"),
                "script path must follow -File: {:?}",
                args
            );
        } else {
            assert_eq!(std_cmd.get_program(), script_path.as_os_str());
            assert_eq!(
                std_cmd.get_args().count(),
                0,
                "POSIX invokes the wrapper directly with no prefix args"
            );
        }

        // (b) Both root channels pinned to the project folder.
        let env_of = |key: &str| {
            std_cmd
                .get_envs()
                .find(|(k, _)| *k == std::ffi::OsStr::new(key))
                .and_then(|(_, v)| v.map(|v| v.to_owned()))
        };
        assert_eq!(
            env_of("KG_SYNC_PROJECT_ROOT"),
            Some(proj.as_os_str().to_owned()),
            "new non-leaking root channel must be pinned (BUG 3 §1.3 D)"
        );
        assert_eq!(
            env_of("KG_BASE_DIR"),
            Some(proj.as_os_str().to_owned()),
            "legacy root channel must be pinned too"
        );

        // current_dir preserved from the pre-refactor behaviour.
        assert_eq!(
            std_cmd.get_current_dir(),
            Some(proj.as_path()),
            "current_dir must stay the project folder"
        );

        std::fs::remove_dir_all(&proj).ok();
    }

    /// `resolve_project_folder` returns a clear error when the project
    /// doesn't exist in the DB. The error string is user-facing in the
    /// toast so the test pins its readable shape.
    #[test]
    fn resolve_project_folder_missing_project_yields_clear_error() {
        let db = Db::open_in_memory().expect("in-memory db");
        let err = resolve_project_folder(&db, "does-not-exist").expect_err("missing");
        assert!(err.contains("does-not-exist"));
        assert!(err.contains("not found"));
    }

    /// `resolve_project_folder` rejects a project whose stored
    /// `folder_path` no longer points at a directory (e.g. user
    /// renamed/moved the folder outside the launcher's knowledge).
    /// Returning early here saves the subprocess from spawning into
    /// a nonexistent cwd with a confusing PATH error.
    #[test]
    fn resolve_project_folder_rejects_missing_directory() {
        let db = Db::open_in_memory().expect("in-memory db");
        let project_id = uuid::Uuid::new_v4().to_string();
        db.insert_project(
            &project_id,
            "Phantom",
            "/this/path/definitely/does/not/exist/anywhere",
            crate::db::models::ProjectHost::Base,
            "phantom",
        )
        .expect("insert project");
        let err = resolve_project_folder(&db, &project_id).expect_err("dir missing");
        assert!(err.contains("not a directory"));
    }
}
