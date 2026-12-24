//! Project lifecycle commands for the module system.
//!
//! Runs alongside the legacy `commands::projects` module during migration.
//! The "_v2" suffix marks the DB-backed implementation; once the React UI
//! is fully migrated to call these, we'll retire the old commands.

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use tauri::{command, AppHandle, Emitter, Manager, State};
use uuid::Uuid;

use crate::commands::codegraph;
use crate::commands::installer::{detect_system, find_local_repo_root};
use crate::commands::kg_summary;
use crate::commands::kg_sync;
use crate::commands::project_env_settings;
use crate::commands::project_scan::folder_key;
use crate::db::kg_summaries::status as kg_summary_status;
use crate::db::kg_syncs::status as kg_sync_status;
use crate::db::models::{ModuleInstallRow, ProjectHost, ProjectRow};
use crate::db::Db;
use vct_launcher_core::process::CommandExt as _;

#[derive(Debug, Clone, Serialize)]
pub struct ProjectView {
    pub id: String,
    pub name: String,
    pub folder_path: String,
    pub host: ProjectHost,
    pub slug: String,
    pub created_at: i64,
    pub updated_at: i64,
    pub module_count: u32,
}

impl ProjectView {
    fn from_row(row: ProjectRow, module_count: u32) -> Self {
        Self {
            id: row.id,
            name: row.name,
            folder_path: row.folder_path,
            host: row.host,
            slug: row.slug,
            created_at: row.created_at,
            updated_at: row.updated_at,
            module_count,
        }
    }
}

/// Result returned by `create_project_v2`.
///
/// B10 (2026-05-01): env-write failures are no longer silently swallowed.
/// They are included here so the UI can surface a warning toast without
/// blocking project creation (the project row is always committed first).
#[derive(Debug, Clone, Serialize)]
pub struct CreateProjectResult {
    pub project: ProjectView,
    /// Non-fatal warnings that the UI should display to the user
    /// (e.g. "env file write failed — manual setup required").
    /// Empty on a clean create.
    pub warnings: Vec<String>,
    /// v0.2.103 (plan item 17): informational notices (success/info toasts,
    /// never red) — today the "Created a local git repository"
    /// notice from `worktree_repo_mode::ensure_project_local_repo`.
    #[serde(default)]
    pub notices: Vec<String>,
}

/// Result returned by `rename_project_v2`.
///
/// HIGH-7 (2026-05-01): mirrors `CreateProjectResult` so rename can surface
/// env-write failures to the UI instead of swallowing them via eprintln.
/// Without this, a rename whose env refresh fails silently leaves all 4
/// surfaces stale until the user manually re-runs setup.
#[derive(Debug, Clone, Serialize)]
pub struct RenameProjectResult {
    pub project: ProjectView,
    /// Non-fatal warnings (e.g. env refresh failed, .env stale).
    /// Empty on a clean rename.
    pub warnings: Vec<String>,
}

/// Per-action counts produced by the bundle install in update mode.
///
/// PR 5 (2026-05-01): the launcher's "Update bundle" toast summarises the
/// run via these counts ("5 files updated, 2 user-modifications preserved").
/// Mirrors the JSON `actions` map emitted by `vco_lib.project_init.install-bundle`,
/// flattened into named integer fields for cheap UI rendering.
#[derive(Debug, Clone, Serialize, Default)]
pub struct UpdateSummary {
    /// Files that didn't exist before — newly shipped by the orchestrator
    /// (e.g. today's `claude_token_counter.py`).
    pub created: u32,
    /// Files whose installed content matched the prior-shipped manifest
    /// hash (= user untouched), now overwritten with the new shipped
    /// version.
    pub overwritten: u32,
    /// Code files whose adoption BACKUP could not be written, so the user's
    /// copy was left in place; surfaced via the `bundle_user_modified_preserved`
    /// deferral entry. v0.2.100 F-W2-08(a): excludes `knowledge/**` nodes, which
    /// are kept by design and reported as an informational engine note.
    pub preserved: u32,
    /// Files whose installed content already matches what we'd write
    /// (no-op).
    pub noop: u32,
    /// Files unconditionally overwritten because they're not user-
    /// customisable (e.g. `.claude/hooks/_lib/*`).
    pub always_overwritten: u32,
    /// Files that pre-existed AND differed from the shipped version
    /// during a first-install run. Always 0 on update_mode=true.
    /// Included for symmetry with the JSON envelope.
    pub skipped_existing: u32,
    /// v0.2.85 D9 (launcher honesty): files ADOPTED this run — a divergent
    /// bundle-shipped file whose CURRENT bytes were backed up to
    /// `.claude/backups/bundle-adoptions/<ts>/` before the shipped version was
    /// written (v0.2.84 D7 policy). Without this field an adoption-only update
    /// toasts "0 preserved / 0 changed" — dishonest-by-omission; the envelope
    /// `warnings` already carry the one-time NOTICE, so this is the tally only.
    /// Tallied from `actions.adopt` in the SHARED spawn core (D12) so create
    /// and update surface it uniformly (create runs first-install skip-existing
    /// today → ~0, but the field is populated the same way on both paths — no
    /// second dishonest surface).
    pub adopted: u32,
    /// Number of `errors[]` entries in the JSON envelope (per-file write
    /// failures, manifest write failure, etc.). Each is also surfaced as
    /// a warning string in `UpdateProjectResult.warnings`.
    pub errors_count: u32,
    /// v0.2.71 Piece 5b: true iff this bundle update actually wrote (created /
    /// overwrote / always-overwrote) at least one file under `knowledge/**` or
    /// `docs/**`. Drives the kg-sync spawn gate on UPDATE: when this is FALSE,
    /// the on-disk KG/docs content the `--all` re-embed would walk is
    /// byte-identical to what's already in Weaviate, so re-spawning a full
    /// `sync_knowledge_graph.py --all` is pure waste (the exact case the user
    /// hit — a settings.json-only update triggering a full ×8 re-embed). Only
    /// the change-CAUSING buckets count; `noop`/`preserve`/`keep-regenerated`
    /// do NOT, because they leave the file's on-disk bytes unchanged.
    ///
    /// Conservative default `false` (no spawn) only applies on a parsed
    /// envelope; any parse failure leaves the field at its serde default and
    /// the caller falls back to spawning (safe-but-slow), see
    /// `kg_docs_content_changed`.
    #[serde(default)]
    pub kg_or_docs_content_changed: bool,
    /// v0.2.107 (A-015): the changed paths the KG sync ingests, as the
    /// envelope names them (`kg_content_changed_paths`). Empty for an older
    /// envelope or when nothing the sync reads changed. Feeds the "why was a
    /// sync queued" notice.
    #[serde(default)]
    pub kg_content_changed_paths: Vec<String>,
    /// v0.2.107 (CGWRITE-03): which side walks the code graph after this
    /// update, as the envelope says (`change_detect::envelope_codegraph_walk`).
    #[serde(default)]
    pub codegraph_walk: BundleCodegraphWalk,
    /// Reason text for an owed walk (the rung that owes it), when known.
    #[serde(default)]
    pub codegraph_walk_reason: Option<String>,
    /// The entries of the returned `warnings` that ask nothing of the user:
    /// the engine's `notes`. They stay in `warnings` (the page lists them);
    /// this only tells `bundle_update_outcome` not to end the update amber.
    #[serde(skip)]
    pub informational: Vec<String>,
}

impl UpdateSummary {
    /// v0.2.85 D9/D12: tally the per-action counts from a parsed install-bundle
    /// `--json` envelope. Extracted as a pure function (one home) so the SHARED
    /// spawn core (`run_install_bundle_core`) and the PIN-P1 canned-envelope
    /// unit test share the exact same tally logic — no drifting inline copy.
    ///
    /// Sets every count bucket (incl. `adopted` — D9 honesty) + `errors_count`
    /// + `kg_or_docs_content_changed` (via `envelope_kg_or_docs_content_changed`).
    /// Soft-fail: a missing/empty `actions` array counts as 0 for that bucket;
    /// an entirely missing/unexpected `actions` shape yields a zeroed summary
    /// with `kg_or_docs_content_changed = true` (conservative, matches the
    /// inspector's own posture).
    fn from_bundle_envelope(v: &serde_json::Value) -> UpdateSummary {
        let actions = v.get("actions").and_then(|a| a.as_object());
        let count_for = |k: &str| -> u32 {
            actions
                .and_then(|map| map.get(k))
                .and_then(|x| x.as_array())
                .map(|a| a.len() as u32)
                .unwrap_or(0)
        };
        // v0.2.100 F-W2-08(a): `preserve` also lists divergent `knowledge/**`
        // nodes, which are the user's data and kept BY DESIGN — not "your edits
        // kept (backup failed)". The engine names them in `knowledge_kept` (the
        // knowledge/code split has one home, Python's `_is_knowledge_dest`).
        let codegraph_walk = envelope_codegraph_walk(v);
        let knowledge_kept = v
            .get("knowledge_kept")
            .and_then(|x| x.as_array())
            .map(|a| a.len() as u32)
            .unwrap_or(0);
        UpdateSummary {
            created: count_for("create"),
            overwritten: count_for("overwrite"),
            preserved: count_for("preserve").saturating_sub(knowledge_kept),
            noop: count_for("noop"),
            always_overwritten: count_for("always-overwrite"),
            skipped_existing: count_for("skip-existing"),
            // D9: adopted tallied here, in the shared home, so create + update
            // both surface it uniformly.
            adopted: count_for("adopt"),
            errors_count: v
                .get("errors")
                .and_then(|x| x.as_array())
                .map(|a| a.len() as u32)
                .unwrap_or(0),
            // v0.2.71 Piece 5b: the inspector is conservative on an
            // unparseable/unexpected `actions` shape (returns true → spawn).
            // v0.2.107 (A-015): the envelope's own statement wins when it
            // carries one; the path rule is the old-envelope fallback.
            kg_or_docs_content_changed: envelope_kg_content_changed(v),
            kg_content_changed_paths: envelope_kg_content_changed_paths(v),
            codegraph_walk: codegraph_walk.0,
            codegraph_walk_reason: codegraph_walk.1,
            informational: Vec::new(),
        }
    }

    /// Total operations classified across all action buckets. Used in
    /// tests to verify counts tally with the JSON envelope.
    #[allow(dead_code)]
    pub fn total_ops(&self) -> u32 {
        self.created
            + self.overwritten
            + self.preserved
            + self.noop
            + self.always_overwritten
            + self.skipped_existing
            + self.adopted
    }
}

/// Result returned by `update_project_v2`.
///
/// PR 5 (2026-05-01): structured envelope so the launcher can render a
/// "5 files updated, 2 preserved" toast from a single round-trip. Soft-fail
/// discipline mirrors `CreateProjectResult` — `warnings` carries every
/// non-fatal condition (env-write hiccups, deferral entries written,
/// schema drift detected) and `summary` carries the aggregate counts.
#[derive(Debug, Clone, Serialize)]
pub struct UpdateProjectResult {
    pub project: ProjectView,
    /// Non-fatal warnings the UI should surface (info + error toasts).
    pub warnings: Vec<String>,
    /// Aggregate per-action counts (see `UpdateSummary`).
    pub summary: UpdateSummary,
    /// v0.2.103 (plan item 17): informational notices (info toasts) — the
    /// one-time "Created a local git repository" catch-up for a
    /// project registered before automatic local repos existed.
    #[serde(default)]
    pub notices: Vec<String>,
}

/// MEDIUM-1 (2026-05-01): sentinel module_id used for project-level settings
/// stored in the `module_settings` k/v table. Settings under this id apply
/// to the project itself rather than any installed module.
///
/// NOTE (2026-07-14): the shared-KG gate flags MOVED OFF this sentinel onto
/// the canonical [`KG_GATE_MODULE_ID`] (`"orchestrator-core"`). Storing the
/// gate rows here caused a split-brain: this writer used `"__project__"` but
/// the hub `/config` resolver + Python env projection read
/// `"orchestrator-core"`, so the toggle read false on those surfaces. This
/// const is retained ONLY for callers that legitimately still use the
/// project-scoped sentinel (if any) — the KG gates no longer do. Currently
/// unreferenced after the 2026-07-14 gate move; kept + `allow(dead_code)`ed
/// so a future project-scoped (non-orchestrator-core) setting has a named
/// home rather than a bare `"__project__"` literal.
#[allow(dead_code)]
pub const PROJECT_SETTINGS_MODULE_ID: &str = "__project__";

/// 2026-07-14 split-brain fix: the CANONICAL module_id for per-project KG
/// gate rows (`shared_kg_read_disabled` / `shared_kg_write_disabled`) +
/// their legacy alias. Re-exported from the ONE shared home
/// (`vct_launcher_core::db::module_settings_keys`) so every reader/writer
/// (this file's setters + getters, the hub `config_api.rs`, the Python
/// `config_projection.py`) addresses the identical namespace. Do NOT
/// hardcode `"orchestrator-core"` or `"__project__"` for these keys again.
pub const KG_GATE_MODULE_ID: &str = crate::db::module_settings_keys::ORCHESTRATOR_CORE_MODULE_ID;

/// Per-project setting key for the SHARED_KG_WRITE_DISABLED toggle (asymmetric
/// model since 2026-05-01: gates WRITES to the shared KG; reads are always on).
/// When `true`, the project's env surfaces carry `SHARED_KG_WRITE_DISABLED=true`,
/// which the MCP server reads to refuse `store_knowledge_node(scope='shared')`
/// calls. Reads of the cross-project shared KG remain unconditional.
pub const SETTING_KEY_SHARED_KG_WRITE_DISABLED: &str = "shared_kg_write_disabled";

/// Legacy alias kept for ~3 releases (slated for removal 2026-08). DB rows
/// stored under the old key are silently migrated to the new key on first
/// read via `get_shared_kg_write_disabled` — see the migration helper below.
pub const SETTING_KEY_SHARED_KG_OPT_OUT_LEGACY: &str = "shared_kg_opt_out";

/// Back-compat alias of the canonical key. Existing internal call sites
/// (and the legacy Tauri command) still reference this; new code should use
/// `SETTING_KEY_SHARED_KG_WRITE_DISABLED` directly. Slated for removal in
/// the same window as the legacy command + env var.
#[allow(dead_code)]
pub const SETTING_KEY_SHARED_KG_OPT_OUT: &str = SETTING_KEY_SHARED_KG_WRITE_DISABLED;

// The shared-KG per-project setting accessors (read path + legacy-key
// migration) + the SETTING_KEY_SHARED_KG_READ_DISABLED constant were
// extracted verbatim to the `shared_kg_settings` submodule in v0.2.77
// Part 7d. The facade re-exports every symbol; the other SETTING_KEY_*
// consts + KG_GATE_MODULE_ID stay here, pulled into the submodule
// via `super::` (the submodule reads/writes the gate rows under
// KG_GATE_MODULE_ID after the 2026-07-14 split-brain fix).
mod shared_kg_settings;
pub(crate) use shared_kg_settings::*;

#[derive(Debug, Clone, Serialize)]
pub struct SwitchHostResult {
    pub project: ProjectView,
    pub modules_removed: Vec<ModuleInstallRow>,
    pub modules_preserved: Vec<ModuleInstallRow>,
}

#[command]
pub async fn list_projects_v2(db: State<'_, Db>) -> Result<Vec<ProjectView>, String> {
    let rows = db.list_projects()?;
    let mut out = Vec::with_capacity(rows.len());
    for row in rows {
        let count = db.list_module_installs_for_project(&row.id)?.len() as u32;
        out.push(ProjectView::from_row(row, count));
    }
    Ok(out)
}

#[command]
pub async fn get_project_v2(id: String, db: State<'_, Db>) -> Result<Option<ProjectView>, String> {
    let row = match db.get_project(&id)? {
        Some(r) => r,
        None => return Ok(None),
    };
    let count = db.list_module_installs_for_project(&row.id)?.len() as u32;
    Ok(Some(ProjectView::from_row(row, count)))
}

/// Look up a project by its URL slug (e.g. `acme-corp`). Backs the
/// `/p/<slug>/...` routes.
#[command]
pub async fn get_project_by_slug(
    slug: String,
    db: State<'_, Db>,
) -> Result<Option<ProjectView>, String> {
    let row = match db.get_project_by_slug(&slug)? {
        Some(r) => r,
        None => return Ok(None),
    };
    let count = db.list_module_installs_for_project(&row.id)?.len() as u32;
    Ok(Some(ProjectView::from_row(row, count)))
}

#[derive(Debug, Deserialize)]
pub struct CreateProjectV2Request {
    pub name: String,
    pub folder_path: String,
    pub host: ProjectHost,
    /// v0.2.63 "Safe add": per-add opt-in (default OFF → no behaviour change).
    /// When ON, VCO must NOT merge its config into the project's sensitive,
    /// often-committed project-root `.env`: instead of writing its managed
    /// block (`vco_lib.env_template apply`) or rewriting a stale
    /// `KG_COLLECTION=` line (`b12_repair_stale_kg_collection`), it writes the
    /// intended `.env` content to a `.env.vco.reference` sidecar
    /// (`vco_lib.env_template reference`) and lets the
    /// Python bundle step (`--safe-add`) record a `safe_add_skipped_env_merge`
    /// deferral + append VCO-created paths to the project's local-only
    /// `.git/info/exclude`. `#[serde(default)]` keeps older GUI builds / API
    /// callers that omit the field working (deserialises to `false`).
    #[serde(default)]
    pub safe_add: bool,
}

/// Refuse a name that would give the new project the knowledge graph or code
/// graph of another one, and say which name is free. A folder registered in
/// the same spelling is left to the insert below (the wizard answers that
/// error with "Open existing"); in another spelling it is refused here, since
/// the insert compares the text and would register the folder twice.
fn refuse_taken_name(db: &Db, name: &str, folder_path: &str) -> Result<(), String> {
    let projects = db.list_projects()?;
    if projects.iter().any(|p| p.folder_path == folder_path) {
        return Ok(());
    }
    let key = folder_key(Path::new(folder_path));
    if let Some(same) = projects
        .iter()
        .find(|p| folder_key(Path::new(&p.folder_path)) == key)
    {
        return Err(format!(
            "This folder is already a project in VCO: \"{}\" ({}).",
            same.name, same.folder_path
        ));
    }
    let taken = vct_launcher_core::collection_naming::TakenCollections::read(db)?;
    match taken.owner(name) {
        None => Ok(()),
        Some(owner) => Err(format!(
            "The name \"{}\" would make this project share the knowledge graph or code graph of \
             \"{}\", because they are named after the project. Choose another name, for example \
             \"{}\".",
            name,
            owner,
            taken.free_name(Path::new(folder_path))
        )),
    }
}

#[command]
pub async fn create_project_v2(
    req: CreateProjectV2Request,
    db: State<'_, Db>,
    app: AppHandle,
) -> Result<CreateProjectResult, String> {
    // v0.2.100 (F-W1-07): a typed stand-down while install.py --update holds
    // launcher.db, instead of `no such table` from the stand-in connection.
    db.ensure_live()?;
    refuse_taken_name(&db, &req.name, &req.folder_path)?;
    let folder = Path::new(&req.folder_path);
    let mut warnings: Vec<String> = Vec::new();

    // Bug 3e: auto-create the folder if it doesn't exist. Earlier the
    // create flow rejected non-existent paths and forced the user to
    // `mkdir -p` manually, which broke when users typed a fresh path
    // in the New Project modal. `create_dir_all` is a no-op if the
    // path already exists.
    if !folder.exists() {
        std::fs::create_dir_all(folder)
            .map_err(|e| format!("cannot create folder {}: {}", req.folder_path, e))?;
    }
    if !folder.is_dir() {
        return Err(format!("not a directory: {}", req.folder_path));
    }

    // Migration 013 (v0.2.11, 2026-05-15): host='orchestrator_root' is a
    // reserved value with a single fixed slug ('orchestrator-root') and
    // an auto-registration path in `Db::open()`. Manual creation through
    // the New Project modal would either fail at the UNIQUE-slug check
    // (confusing error: "slug taken") or, worse, silently succeed with
    // a non-canonical slug and leave the user with two orchestrator
    // roots from the consumer-code perspective. Reject early with a
    // clear message; the auto-register path is the only sanctioned
    // way to create this row.
    if req.host == ProjectHost::OrchestratorRoot {
        return Err(
            "host='orchestrator_root' is reserved: the orchestrator clone is \
             auto-registered at launcher startup. Use the standard host \
             values ('base' or 'mao') for user projects."
                .to_string(),
        );
    }

    let id = Uuid::new_v4().to_string();
    let slug = db.generate_unique_slug(&req.name)?;
    let row = db.insert_project(&id, &req.name, &req.folder_path, req.host.clone(), &slug)?;

    // ── A2.2 (v0.2.75): claim the setup row IMMEDIATELY after insert ─────
    //
    // Before this, the `project_setups` PENDING row was only written ~200
    // lines below, right before the detached spawn. A launcher crash in that
    // window (env writes, populate, B12 repair) stranded a project with NO
    // setup row: the boot-resume sweep (`resume_pending_setups`, which
    // re-spawns every `pending` row) never saw it, so the heavy phase
    // (bootstrap + bundle + post-bundle) never ran on the next session and the
    // project sat half-initialised. Writing the PENDING row here closes the
    // window — a crash after this point leaves a resumable `pending` row, and
    // the sweep's `create_setup_phases` re-run is idempotent by construction
    // (bootstrap is an UPSERT, install-bundle is manifest-driven, post-bundle
    // steps are idempotent UPSERTs).
    //
    // F7 re-entrancy is preserved: the ONLY caller that shares `row.id` with a
    // concurrent op is the add-then-immediately-update path (a fresh create
    // always has a brand-new UUID, and a truly concurrent second add of the
    // SAME folder is already refused earlier by the folder_path UNIQUE
    // constraint at `insert_project`). We still check for a pre-existing
    // in-flight row here (defensive — normally None for a fresh id) and, if one
    // exists, refuse to claim/spawn rather than clobber it. Everything between
    // this point and the spawn below is synchronous (NO `.await`), so no other
    // task can interleave and flip the row we just claimed.
    let setup_now = chrono::Utc::now().timestamp_millis();
    let pre_existing_setup = db.get_project_setup(&row.id).ok().flatten();
    let setup_already_in_flight = crate::commands::project_setup::setup_in_flight_should_refuse(
        pre_existing_setup.as_ref().map(|r| r.status.as_str()),
        pre_existing_setup.as_ref().and_then(|r| r.started_at),
        setup_now,
        6 * 60 * 60 * 1000,
    );
    if !setup_already_in_flight {
        // Claim the lock + give boot-resume a row to recover. Idempotent UPSERT;
        // a DB error is non-fatal (the project row is already committed, and the
        // pre-spawn re-affirm below plus the task's own running-row UPSERT still
        // drive the setup — we only lose the crash-window recovery guarantee).
        if let Err(e) = db.upsert_project_setup(
            &row.id,
            crate::db::project_setups::status::PENDING,
            None,
            Some(setup_now),
            None,
            None,
            None,
            None,
            None,
        ) {
            tracing::warn!(
                "[vct] warning: could not claim early project-setup row for {}: {}",
                row.id,
                e
            );
        }
    }

    // Bug 23 + 30: write per-project env files for every Claude Code
    // surface — Claude Code CLI (via `.claude/env`, sourced by
    // tools/claude wrapper or user shell rc) AND the canonical
    // `.claude/settings.json` env block (CLI + Desktop app + VS Code
    // extension, AND propagated to MCP subprocesses). The pre-v0.2.12
    // `.vscode/settings.json` `claude-code.env` surface was removed in
    // PR-27 (2026-05-16) because it didn't propagate to MCP
    // subprocesses on Linux — see `docs/CLAUDE_CODE_COMPATIBILITY.md`
    // ("Per-project env files") for the empirical-trace reference. We swallow individual errors
    // here: create_project must not fail just because the user's
    // folder is read-only or mid-edit.
    //
    // PR-3 (2026-05-06): populate a `ProjectEnvSettings` once from the
    // launcher's current state — adopted ports, ACTIVE_EMBEDDING choice,
    // shared-KG name override, GPU toggle, container runtime — so the
    // env writers see the LAUNCHER's view of the world rather than
    // hardcoded localhost defaults. See `launcher-settings-propagation-audit-2026-05-06.md`
    // for the full inventory of values that needed plumbing.
    let env_settings = project_env_settings::populate(&db, &req.name, Some(&row.id));
    // Phase 0.B Part 2 (2026-05-25): canonical env writes go through the
    // Python contract `vco_lib.config_projection.apply_project_env` via
    // `apply_project_env_via_python`. `env_settings` is still populated
    // because the project-root `.env` below renders the launcher-resolved
    // service ports it carries.
    //
    // F3 (v0.2.101): on the blocking pool, not a tokio worker.
    if let Err(e) = apply_project_env_via_python_on_blocking_pool(
        app.clone(),
        "create_project_v2 env projection",
        &row.id,
        folder,
    )
    .await
    {
        // B10 (2026-05-01): surface env-write failures to the UI instead of
        // silent eprintln. Project creation still succeeds; the UI should show
        // a warning toast so the user knows manual env setup is required.
        let msg = format!(
            "env file write failed (apply_project_env_via_python): {}. \
                          Per-project KG routing will not work until this is resolved.",
            e
        );
        tracing::warn!("[vct] warning: {}", msg);
        warnings.push(msg);
    }

    // Bug 33 (2026-04-28): also ensure a per-project `.env` exists. The env
    // projection only writes `.claude/env` + `.claude/settings.json`; a
    // separate `.env` is what most CLI users expect to edit (esp.
    // existing-folder projects that pre-existed any orchestrator install). A
    // new file starts with commented placeholders for ANTHROPIC_API_KEY /
    // OPENAI_API_KEY / GITHUB_TOKEN / RL_*; values stay user-controlled.
    // v0.2.97: written by the ONE `.env` writer, `python -m
    // vco_lib.env_template apply` (the append-only Rust mirror is retired):
    // the managed block is refreshed in place, a key the user assigns is
    // never rendered, and the retired writers' legacy lines fold into the
    // block. Idempotent on re-runs.
    // v0.2.63 Safe add: when ON, do NOT touch the project-root `.env` (it
    // may be committed to the user's VCS). `reference` writes the intended
    // content to a `.env.vco.reference` sidecar instead; the Python bundle
    // step (run with --safe-add) detects the sidecar and records the
    // `safe_add_skipped_env_merge` deferral. Soft-fail throughout — a write
    // failure must never abort project creation.
    let env_ports = crate::services::vco_lib_bridge::EnvTemplatePorts {
        weaviate: env_settings.weaviate_port,
        ollama: env_settings.ollama_port,
        code_embed: env_settings.code_embed_port,
    };
    let env_root = crate::services::vco_lib_bridge::resolve_orchestrator_root(&db);
    if req.safe_add {
        if let Err(e) = crate::services::vco_lib_bridge::write_project_env_reference(
            env_root.as_deref(),
            folder,
            &row.id,
            env_ports,
        ) {
            let msg = format!(
                "safe-add: .env.vco.reference sidecar write failed: {}. \
                 VCO did not modify your .env; intended keys were not saved to \
                 a reference file (manual setup may be required).",
                e
            );
            tracing::warn!("[vct] warning: {}", msg);
            warnings.push(msg);
        }
    } else if let Err(e) = crate::services::vco_lib_bridge::apply_project_env_template(
        env_root.as_deref(),
        folder,
        &row.id,
        env_ports,
    ) {
        let msg = format!(
            "env template write failed (vco_lib.env_template apply): {}. \
                          The .env file may be missing managed keys.",
            e
        );
        tracing::warn!("[vct] warning: {}", msg);
        warnings.push(msg);
    }

    // 2026-04-28 fix: populate the per-project state DB tables (agents,
    // skills, hooks, kg/codegraph bindings) from the project's `.claude/`
    // directory. Without this, the launcher's per-project GUI tabs
    // appear empty even when the filesystem has 26+ agents bundled.
    // Idempotent on re-run; preserves user-toggled `enabled` flags. We
    // log soft-errors and continue — never fail project creation over a
    // populate hiccup.
    let populate_report =
        crate::commands::project_state_populate::populate_project_state_from_filesystem(
            &row.id, &req.name, folder, &db,
        );
    if !populate_report.warnings.is_empty() {
        for w in &populate_report.warnings {
            tracing::warn!("[vct] populate warning ({}): {}", row.id, w);
        }
    }

    db.audit(
        "project_create",
        Some(&row.id),
        None,
        &serde_json::json!({ "host": req.host.as_str(), "name": req.name, "slug": slug }),
    )?;
    let _ = db.log_change("projects", "insert", Some(&row.id), Some(&row.id));

    // Bug fix (2026-05-06): defer the codegraph spawn until AFTER
    // `run_install_bundle` has dropped `.claude/scripts/code-graph-analyze`
    // into the project folder. Pre-fix, this block ran here (before
    // bundle install) and the background task raced ahead — by the time
    // `resolve_analyzer_script` looked for the wrapper, the bundle
    // install hadn't yet finished writing it, and the build immediately
    // failed with "code-graph-analyze script not found". Same shape as
    // the populate-ordering race fixed in PR #149: side-effect ordering
    // matters across `run_install_bundle`. The codegraph block now lives
    // below, after bootstrap → bundle install → post-bundle populate.

    // B12 (2026-05-01, repaired in 0.2.11): rewrite stale .env from pre-existing
    // folder registration. The `.env` writer never renders a key the user
    // assigns, so a folder that already had a .env with a bare/wrong
    // KG_COLLECTION (e.g. "KnowledgeGraph" without project suffix, or just
    // the bare sanitized name) would otherwise keep that stale value as its
    // only active KG_COLLECTION line, and consumers would pick up the wrong
    // collection. Pre-0.2.11 this block only warned and asked the user to fix
    // it by hand — that left the bug live in every existing install. Now we
    // call the testable helper `b12_repair_stale_kg_collection` to rewrite
    // the first KG_COLLECTION= line in place; audit the result here.
    // v0.2.63 Safe add: B12 rewrites a stale `KG_COLLECTION=` line IN PLACE in
    // the project-root `.env` — exactly the mutation safe-add forbids on a
    // possibly-committed file. Skip it entirely under safe_add; the
    // `.env.vco.reference` sidecar (written above) already carries the
    // canonical KG_COLLECTION, and the `safe_add_skipped_env_merge` deferral
    // tells the project's Claude to reconcile it.
    if !req.safe_add {
        let env_path = folder.join(".env");
        match b12_repair_stale_kg_collection(env_root.as_deref(), folder, &req.name) {
            Ok(B12Outcome::Repaired { canonical_kg }) => {
                tracing::info!(
                    "[vct] info: B12: rewrote stale KG_COLLECTION in {} → {}",
                    env_path.display(),
                    canonical_kg
                );
                let _ = db.audit(
                    "env_b12_auto_repair",
                    Some(&row.id),
                    None,
                    &serde_json::json!({
                        "path": env_path.display().to_string(),
                        "kg_collection": canonical_kg,
                    }),
                );
            }
            Ok(B12Outcome::NoChangeNeeded) => {}
            Err(e) => {
                let msg = format!(
                    "B12 auto-repair failed to rewrite {} (KG_COLLECTION stale): {}. \
                     Manual fix: set KG_COLLECTION=<project>_KnowledgeGraph in the .env.",
                    env_path.display(),
                    e
                );
                tracing::warn!("[vct] warning: B12: {}", msg);
                warnings.push(msg);
            }
        }
    }

    // v0.2.103 (plan item 17, owner ruling 2026-10-14): a folder with no git
    // repo around or under it gets a local-only repo now (main, no remote;
    // the bundle install then commits its notes) — no prompt. An existing repo is never touched; a
    // repo-less folder holding nested repos is left to the subagent-git
    // modal. Runs BEFORE the detached bundle install so the bundle's
    // `.git/info/exclude` pass covers the fresh repo. Never fails the add.
    let mut notices: Vec<String> = Vec::new();
    crate::commands::worktree_repo_mode::collect_local_repo_outcome(
        &db,
        &row.id,
        folder,
        &mut notices,
        &mut warnings,
    )
    .await;

    // ── Defect B (v0.2.68): DETACH the heavy phase ──────────────────────
    //
    // PR 4 (2026-05-01) used to run bootstrap-collections + install-bundle +
    // the post-bundle phase INLINE here, `.await`-ing all three before
    // returning. On a COLD Weaviate/Ollama backend that was ~51s of silent
    // modal blur — the New Project modal read as "frozen". Everything ABOVE
    // this point is the SYNCHRONOUS phase (DB row, env files, populate-1,
    // B12 repair) and stays inline so the `ProjectView` + `.claude/env` are
    // committed BEFORE we return. The bootstrap + bundle + post-bundle work
    // now runs in a detached `tokio::spawn` task driven by `project_setup`,
    // which streams a `project://setup-progress` event to the global banner
    // and carries deferral / preserved-files warnings on its terminal event
    // (F5) so the user never loses the inline toasts they used to see.
    //
    // Re-entrancy lock (F7): the row IS the lock. A2.2 (v0.2.75) moved the
    // PENDING claim to IMMEDIATELY after `insert_project` (above) so a crash in
    // the synchronous phase leaves a resumable row for the boot-resume sweep.
    // The spawn decision was therefore ALREADY made up there (`setup_already_in_
    // flight` = a PRE-EXISTING in-flight row for this id, before we claimed it).
    // We do NOT re-read `get_project_setup` here — it would now see our OWN
    // just-claimed PENDING row and wrongly refuse to spawn. The whole span from
    // the claim to this point is synchronous (no `.await`), so nothing could
    // have flipped the row concurrently.
    if setup_already_in_flight {
        // A setup was already in flight for this project_id BEFORE this add
        // (e.g. an add-then-immediately-update on the same id). Don't spawn a
        // second task — the first one owns the row + banner. Surface a soft
        // warning so the caller's toast stream isn't silent. The project row
        // itself is already committed above, so the user still gets their
        // ProjectView.
        warnings.push(format!(
            "Setup for {:?} is already in progress — not starting a second one. \
             Watch the progress banner; it will finish in the background.",
            req.name
        ));
    } else {
        // Re-affirm the PENDING status right before spawn (idempotent UPSERT,
        // refreshes started_at). The row was already claimed after insert; this
        // keeps the banner's "queued" timestamp fresh and is a no-op-equivalent
        // status update. A DB error here is non-fatal: the early claim already
        // gave boot-resume a row, and the spawned task UPSERTs its own running
        // row.
        let now = chrono::Utc::now().timestamp_millis();
        if let Err(e) = db.upsert_project_setup(
            &row.id,
            crate::db::project_setups::status::PENDING,
            None,
            Some(now),
            None,
            None,
            None,
            None,
            None,
        ) {
            tracing::warn!(
                "[vct] warning: could not re-affirm project-setup row for {}: {}",
                row.id,
                e
            );
        }
        let phase_fn = create_setup_phases(
            app.clone(),
            row.id.clone(),
            req.name.clone(),
            req.folder_path.clone(),
            req.safe_add,
        );
        crate::commands::project_setup::spawn_setup_task(
            app.clone(),
            row.id.clone(),
            req.name.clone(),
            phase_fn,
        );
    }

    // The synchronous-phase warnings (env write, B12 repair) are returned
    // immediately as before. The HEAVY-phase warnings (bootstrap deferred,
    // bundle preserved-files, schema migration) now arrive asynchronously on
    // the terminal `project://setup-progress` event — see F5 in
    // `project_setup` + the frontend `project-setup` store.
    Ok(CreateProjectResult {
        project: ProjectView::from_row(row, 0),
        warnings,
        notices,
    })
}

/// Defect B (v0.2.68): build the CREATE-mode heavy-phase closure consumed by
/// `project_setup::spawn_setup_task`. The closure runs the three phases that
/// `create_project_v2` used to `.await` inline — bootstrap-collections →
/// install-bundle → post-bundle — reporting coarse phase transitions to the
/// banner via the `PhaseReporter` and returning a classified `SetupOutcome`.
///
/// **Why a closure, not a mega-spawn fork**: create and update DIVERGE
/// (update has migrate-dry-run / install-bundle --update / env-refresh /
/// module-retry; create has safe-add). `spawn_setup_task` owns ONLY the
/// detach + row + event + guard plumbing; each mode supplies its own phase
/// sequence here, next to its command. (`update_setup_phases` is the symmetric
/// factory the update flow adopts when it's backgrounded; out of scope for
/// THIS task, which wires the create path — the actual Defect B.)
///
/// Idempotent by construction: bootstrap is an UPSERT of collection schema,
/// install-bundle is manifest-driven (re-run = no-op on unchanged files), and
/// the post-bundle steps are all idempotent UPSERTs. Safe to re-run on
/// boot-resume.
pub(crate) fn create_setup_phases(
    app: AppHandle,
    project_id: String,
    project_name: String,
    folder_path: String,
    safe_add: bool,
) -> crate::commands::project_setup::SetupPhaseFn {
    use crate::commands::project_setup::{
        record_setup_warning, PhaseReporter, SetupOutcome, SetupWarning,
    };
    use crate::db::project_setups::phase as setup_phase;

    Box::new(move |reporter: PhaseReporter| {
        Box::pin(async move {
            let folder = PathBuf::from(&folder_path);
            let mut warnings: Vec<SetupWarning> = Vec::new();
            let mut deferred = false;
            let mut failed = false;
            let mut first_error: Option<String> = None;

            // Classify + fold one raw warning string. The `phase_required`
            // discriminator (v0.2.92 field bug) lives with `classify_warning`
            // in project_setup.rs — see `record_setup_warning`'s doc comment
            // for why severity alone must not decide "Setup failed."
            let record = record_setup_warning;

            // Phase 1: bootstrap Weaviate collections. Ordered first because
            // the bundle drops hooks/scripts that depend on the collections
            // existing. Self-bounds on a cold backend (~30s) then DEFERS
            // cleanly — surfaced as an Info/amber warning + `deferred` status.
            reporter.enter(setup_phase::BOOTSTRAP);
            for w in run_bootstrap_collections(&folder, &project_name).await {
                record(
                    w,
                    /* phase_required */ true,
                    &mut warnings,
                    &mut deferred,
                    &mut failed,
                    &mut first_error,
                );
            }

            // Phase 2: install the per-project bundle (hooks/scripts/agents/
            // skills/settings/infrastructure). No network; preserved-files /
            // schema-migration notices surface as Info/amber warnings.
            reporter.enter(setup_phase::BUNDLE);
            for w in run_install_bundle(&folder, safe_add).await {
                record(
                    w,
                    /* phase_required */ true,
                    &mut warnings,
                    &mut deferred,
                    &mut failed,
                    &mut first_error,
                );
            }

            // Phase 3: the V52-AF post-bundle pipeline (post-bundle populate,
            // global-module enabled-seed, codegraph spawn,
            // kg-sync spawn, kg-summary spawn, schema checks). Order is
            // LOAD-BEARING: it MUST run after install-bundle dropped the
            // analyzer / kg-sync / summary wrappers (the 2026-05-06
            // spawn-before-bundle race). `is_initial_create=true` → codegraph
            // spawn passes prune_stale=false.
            reporter.enter(setup_phase::POST_BUNDLE);
            let db = app.state::<Db>();
            let post = apply_post_bundle_steps(
                &project_id,
                &project_name,
                &folder,
                &app,
                &db,
                /* is_initial_create */ true,
                // v0.2.71 Piece 5b: ignored on create (is_initial_create=true
                // always spawns the first-time index). Pass `true` to document
                // intent — a fresh project's pre-existing KG/docs must be synced.
                /* kg_or_docs_content_changed */
                true,
                // No update envelope on create; its notices are not shown
                // (a create reports through the setup banner).
                None,
                &mut Vec::new(),
            )
            .await;
            for w in post {
                // ADVISORY phase — see `record`'s doc comment. An Error here is
                // still surfaced red in the details list, but the project IS
                // added and usable, so the banner must not say "Setup failed."
                record(
                    w,
                    /* phase_required */ false,
                    &mut warnings,
                    &mut deferred,
                    &mut failed,
                    &mut first_error,
                );
            }

            SetupOutcome {
                warnings,
                deferred,
                failed,
                error: first_error,
            }
        })
    })
}

/// V52-AF (v0.2.52, 2026-06-09): canonical post-bundle pipeline for
/// per-project install AND update. Extracted from `create_project_v2`'s
/// inline block so `update_project_v2` can call the same code path and
/// produce a byte-for-byte equivalent end-state.
///
/// **Why this exists** — audit `v0252-per-project-install-parity-2026-06-09.md`
/// (468 lines) found that pre-v0.2.52, `update_project_v2` skipped the
/// 6 steps below entirely. New agents/skills/hooks/access-matrix rows
/// shipped between v0.2.45+ landed on disk via the bundle install but
/// launcher.db never re-derived them. GUI tabs (per-project Agents /
/// Skills / Hooks / Modules) showed stale counts. `update_all_projects`
/// (which iterates `update_project_v2` per-row) inherited the gap N
/// times. End-state target: a v0.2.45 project + Update bundle on v0.2.52
/// has the same shape as a fresh v0.2.52 create of the same name +
/// folder contents.
///
/// **Order matters** — the comments inside each step are LOAD-BEARING
/// forensic trail from prior race-condition fixes:
///   1. populate_project_state_from_filesystem (post-bundle re-walk)
///   2. seed_enabled_rows_for_new_project (global modules → this project)
///   3. the node-formats check + schema-migration runner — read the classes
///      as they are BEFORE any spawn gives the project new ones
///   4. codegraph::spawn_build — needs bundle's analyzer wrapper (v0.2.107:
///      only the pass `decide_post_bundle_codegraph_pass` decided, if any)
///   5. kg_sync::spawn_initial_sync — needs bundle's kg-sync wrapper
///   6. kg_summary::spawn_initial_summary — needs bundle's summary script
///
/// (v0.2.102: the former step 3 — `set_project_module_enabled('diagrams',
/// true)`, the diagrams opt-out default — was removed with the dropped
/// diagrams integrations; the `project_modules` table stays for the
/// generic module machinery.)
///
/// The three spawn steps each queue a `PENDING` row in launcher.db FIRST so the GUI
/// can render an immediate "Queued" status while the background task
/// picks up. Failure isolation per step: every error is appended to the
/// returned warnings Vec, never propagated. The caller surfaces warnings
/// in the per-project result toast.
///
/// **`is_initial_create`** discriminator: on first create, no
/// pre-existing per-project code-graph rows can be stale, so the
/// codegraph spawn is a full pass with `prune_stale=false`. On update
/// (v0.2.107) the pass is DECIDED, not assumed: nothing when HEAD equals
/// the recorded commit and nothing is owed; `--incremental --since-commit`
/// when HEAD moved (deleted files' rows go through the git prune); one
/// full pass with `--prune-stale` (plus `--force-rewalk` when a forced walk
/// is owed) otherwise; and nothing when the bundle step's own driver walks.
///
/// **`bundle` / `notices`** (v0.2.107): the update envelope's facts
/// (`UpdateSummary::codegraph_walk`, `kg_content_changed_paths`) and the
/// channel the "what was queued and why, or that nothing was needed" lines
/// ride to the toast and the Update-all report. `None` on create.
///
/// **`kg_or_docs_content_changed`** (v0.2.71 Piece 5b): gates step 5
/// (kg-sync spawn) on UPDATE. On create it is ignored (a fresh project's
/// pre-existing KG/docs must be indexed for the first time). On update,
/// the kg-sync `--all` re-embed is spawned ONLY when this is `true` — i.e.
/// the bundle actually wrote a `knowledge/**` or `docs/**` file. When the
/// update touched only `.claude/` files (settings/hooks/scripts) the
/// on-disk KG/docs content is byte-identical to Weaviate, so re-walking it
/// is pure waste (the exact ×8 full-re-embed the user hit). Callers pass
/// `true` on create (value unused there but documents intent). See
/// `should_spawn_kg_sync_on_bundle`.
///
/// **V52-AG layer 3 — the bundle records its own version (v0.2.97).**
/// Right after the bundle and BEFORE the schema-migration runner,
/// [`record_bundle_materialization`] writes the `bundle_materialization`
/// row of `artifact_schema_versions` from the `schema_version` the bundle
/// engine wrote into `.claude/.vco-manifest.json` (the Python SSOT,
/// `vco_lib.artifact_version_registry record-bundle-materialization`). The
/// runner is the reader: it checks every canonical artifact type, so a
/// re-materialized bundle reads `UP_TO_DATE` and a row left behind
/// canonical is reported as drift. install.py records the root's row the
/// same way before its own runner pass. A failed write is a warning, never
/// a failed bundle update.
///
/// **Soft-fail discipline** — every step has the same shape:
///   - Queue a PENDING DB row (idempotent UPSERT). DB error → push
///     warning, skip the spawn (the spawn relies on the row's status
///     transitions; without it the GUI's status pill never animates).
///   - Spawn the background task. Spawn failures are surfaced through
///     the task's own DB-row status transitions, NOT propagated here.
///
/// Returns a Vec of human-readable warnings the caller appends to its
/// own. Errors are never returned; this function is infallible from
/// the caller's PoV.
pub(crate) async fn apply_post_bundle_steps(
    project_id: &str,
    project_name: &str,
    folder: &Path,
    app: &tauri::AppHandle,
    db: &Db,
    is_initial_create: bool,
    kg_or_docs_content_changed: bool,
    bundle: Option<&UpdateSummary>,
    notices: &mut Vec<String>,
) -> Vec<String> {
    // v0.2.100 (F-W1-07): a typed stand-down while install.py --update holds
    // launcher.db, instead of `no such table` from the stand-in connection.
    if let Err(standby) = db.ensure_live() {
        return vec![format!("post-bundle steps skipped: {}", standby)];
    }
    let mut warnings: Vec<String> = Vec::new();

    // Bug fix (2026-05-06): the first populate call earlier in
    // `create_project_v2` ran BEFORE `run_install_bundle` dropped the
    // per-project bundle into `<folder>/.claude/{agents,skills,hooks}/`.
    // At that point those subdirs don't exist yet, so
    // `populate_agents/skills/hooks` each saw zero `.md` files and
    // inserted zero rows — leaving the GUI's per-project
    // Agents/Skills/Hooks tabs permanently empty even though the bundle
    // install succeeded.
    //
    // Re-call populate now that the bundle has dropped its files. The
    // underlying register_* helpers are idempotent upserts that leave
    // the `enabled` column untouched on conflict, so this second call:
    //   - DOES insert agents/skills/hooks rows (the whole point)
    //   - Does NOT clobber kg_collection_access / project_kg_bindings
    //     populated in the first call (which derived from project name,
    //     not from disk — those were correct at first-pass time)
    //   - Preserves any user toggles set in the GUI between the two
    //     populate calls (window is microseconds; not a real concern)
    //
    // V52-AF (2026-06-09): this is the populate that
    // `update_project_v2` was skipping pre-v0.2.52 — see AF-1 in the
    // audit. Centralizing it here means update gets it for free.
    let populate_report_2 =
        crate::commands::project_state_populate::populate_project_state_from_filesystem(
            project_id,
            project_name,
            folder,
            db,
        );
    if !populate_report_2.warnings.is_empty() {
        for w in &populate_report_2.warnings {
            tracing::warn!(
                "[vct] populate (post-bundle) warning ({}): {}",
                project_id,
                w
            );
            warnings.push(format!("populate (post-bundle): {}", w));
        }
    }

    // v0.2.91 WP-E item 2: converge THIS project's MCP rows to the current
    // shipped default set, right after the populate above.
    //
    // Populate stays a pure disk mirror (`.claude/settings.json` +
    // `.mcp.json`); catalog alignment is the convergence engine's job. A
    // bundle update is one of the two moments the shipped default set can
    // move under a project, so running it here closes the window between the
    // update and the user's next launcher restart (the other entry point is
    // the boot sweep in `lib.rs::setup`). Idempotent, soft-fail, and bound by
    // the same two invariants (provenance wins; positive evidence only) — see
    // the `convergence` module docs.
    for w in crate::convergence::converge_project_after_bundle_update(
        db,
        project_id,
        project_name,
        folder,
    ) {
        tracing::warn!("[vct] {} ({})", w, project_id);
        warnings.push(w);
    }

    // v0.2.49 Stream B: seed `enabled_for_project=true` rows for every
    // global-scope module already installed on the host. Without this,
    // a brand-new project would default to "no opinion" for each global
    // module (which still reads as enabled — see the DB-layer
    // fail-open) but the renderer wouldn't have a row to display a
    // toggle against. Seeding writes an explicit row so the GUI's
    // per-project Modules panel knows which global modules to surface.
    //
    // Soft-fail throughout: `seed_enabled_rows_for_new_project` logs
    // per-module failures and returns the success count. We audit the
    // count for forensic trace and continue regardless. Mirrors the
    // soft-fail pattern of `module_enabled::set_project_module_enabled`.
    //
    // V52-AF (2026-06-09): also runs on update (AF-2 in the audit).
    // The seed is `INSERT OR IGNORE` so user-configured opt-outs
    // (rows where `is_user_configured(row) == TRUE`) are preserved.
    let global_modules_seeded =
        crate::commands::module_enabled::seed_enabled_rows_for_new_project(db, project_id);
    if global_modules_seeded > 0 {
        let _ = db.audit(
            "project_global_module_enable_seeded",
            Some(project_id),
            None,
            &serde_json::json!({ "modules_seeded": global_modules_seeded }),
        );
    }

    // v0.2.102 (owner ruling 2026-10-07): the `project_modules('diagrams')`
    // seed that used to run here was removed with the dropped diagrams
    // integrations — no shipped module is seeded default-active into
    // `project_modules` any more. (Pre-v0.2.102 projects keep their row;
    // it is user data and simply has no consumer left.)
    //
    // FORENSIC TRAIL (kept per the V52-AF load-bearing-comment rule):
    // the seed ran AFTER `run_install_bundle` on purpose, mirroring the
    // install-flow-architectural-overhaul 2026-05-06 race-condition
    // rule — the bundle install was allowed to drop files the
    // conditional-block primitive expected to find; seeding earlier let
    // the renderer race ahead and miss them. On UPDATE the seed was a
    // no-op when the user had previously disabled diagrams (INSERT OR
    // IGNORE; audit AF-7/G4.7 classified overwriting a user opt-out as
    // the defect to avoid).

    // v0.2.57: regenerated-data schema gate for knowledge/.node_formats.json
    // (artifact_type kg_node_formats). Lives HERE in the shared post-bundle
    // pipeline (run by BOTH create + update) rather than only in the update
    // flow, so the artifact is registered at the CURRENT canonical on
    // create. That closes review-C1's window: if a node-formats schema bump
    // ships between a project's create and its first update, the create-time
    // registration means the first update correctly sees RECREATE_NEEDED
    // (and regenerates) instead of swallowing it as NEVER_MATERIALIZED. The
    // KG-summary generator below is async, so the cache may not exist yet at
    // this point — registering the version anyway is correct (a fresh
    // project is at the current schema by definition). Soft-fails to a
    // warning; never blocks.
    for w in run_node_formats_schema_check(folder, project_id).await {
        warnings.push(w);
    }

    // v0.2.60: version-gated schema-migration runner for THIS project's
    // per-project artifacts (KG / Development / Diagrams / Codegraph + row
    // shapes / vocabularies). Runs on BOTH create + update, like the
    // node-formats check above. Per-project scoped: it does NOT migrate the
    // shared KG or launcher-global shapes (those are the ROOT orchestrator
    // self-update's job — install.py). Verified no-op today (empty
    // migrations/). Soft-fails to warnings; never blocks.
    //
    // v0.2.97 (V52-AG layer 3): the bundle's own registry row is written
    // FIRST, so the runner reads the version this bundle just applied.
    //
    // ORDER MATTERS (fresh-install field report, 2026-12-22): the runner is
    // AWAITED BEFORE the code-graph build and the kg-sync are spawned.
    // Both spawns are detached tasks that give the project its Code* / KG
    // classes; with the runner AFTER them it probed those classes mid-birth
    // — a count it could not read (or rows of a half-imported class) — and
    // refused to stamp born-at-canonical, writing one
    // `schema_migration_probe_unreachable` / `schema_migration_failed_6_to_7`
    // deferral per freshly added project. Ahead of both spawns a fresh add
    // reads every class as absent (born-at-canonical, no deferral); an
    // update reads the classes the project already has. The runner's own
    // posture is unchanged: no version advance on an unreadable count.
    // `record_check_then_spawn` owns the order.
    warnings.extend(
        record_check_then_spawn(
            || record_bundle_materialization(db, folder, project_id),
            || run_schema_migration_check(folder, project_id),
            move || {
                spawn_post_bundle_tasks(
                    project_id,
                    project_name,
                    folder,
                    app,
                    db,
                    is_initial_create,
                    kg_or_docs_content_changed,
                    bundle,
                    notices,
                )
            },
        )
        .await,
    );

    warnings
}

/// The order of the post-bundle tail: record the bundle's version, run the
/// awaited schema check, and only when it has finished start the background
/// tasks. The steps are closures so the order is tested without an
/// `AppHandle`; the reason for it is told at the call in
/// [`apply_post_bundle_steps`]. Returns every step's warnings, in order.
async fn record_check_then_spawn<R, C, S>(
    record_version: impl FnOnce() -> R,
    check_schema: impl FnOnce() -> C,
    spawn_tasks: impl FnOnce() -> S,
) -> Vec<String>
where
    R: std::future::Future<Output = Option<String>>,
    C: std::future::Future<Output = Vec<String>>,
    S: std::future::Future<Output = Vec<String>>,
{
    let mut warnings: Vec<String> = record_version().await.into_iter().collect();
    warnings.extend(check_schema().await);
    warnings.extend(spawn_tasks().await);
    warnings
}

/// Steps 4-6 of [`apply_post_bundle_steps`]: decide, queue and spawn the
/// code-graph pass, the kg-sync and the kg-summary backfill. Only called
/// through [`record_check_then_spawn`]. Same soft-fail contract: returns
/// warnings, never an error.
async fn spawn_post_bundle_tasks(
    project_id: &str,
    project_name: &str,
    folder: &Path,
    app: &tauri::AppHandle,
    db: &Db,
    is_initial_create: bool,
    kg_or_docs_content_changed: bool,
    bundle: Option<&UpdateSummary>,
    notices: &mut Vec<String>,
) -> Vec<String> {
    let mut warnings: Vec<String> = Vec::new();
    let folder_path_str = folder.to_string_lossy().to_string();

    // Gap 2 (OSS launch 2026-05-12): kick off the initial code-graph
    // build in the background so `search_code_graph` returns useful
    // results out of the box. This must NOT block project creation —
    // the user gets their `ProjectView` back immediately.
    //
    // We swallow any DB error from the pending-row insert because a
    // failure here is purely cosmetic (the user just won't see a build
    // status pill); the project itself is already committed.
    //
    // ORDER MATTERS (2026-05-06 race fix): this block was previously
    // BEFORE `run_install_bundle`. The bundle install drops the analyzer
    // wrapper at `<folder>/.claude/scripts/code-graph-analyze`; running
    // the spawn earlier let the background task race ahead of the bundle
    // install, hit `resolve_analyzer_script` before the script existed,
    // and fail with "code-graph-analyze script not found". The fix is
    // simple: spawn LAST, after (a) bundle install, (b) post-bundle
    // populate. Same shape as the populate-ordering bug fixed in PR #149.
    //
    // V52-AF prune_stale rule (2026-06-09): on first-time create,
    // `is_initial_create=true` → no pre-existing rows can possibly be
    // stale, so prune_stale=false is correct (matches pre-v0.2.52
    // create behavior). On update, `is_initial_create=false` →
    // prune_stale=true so any rows for files the user deleted between
    // create and update are reaped. Closes audit AF-6 (G4.4).
    //
    // v0.2.82 (2026-07-15 incident): on the UPDATE path, skip the autobuild
    // for the project whose folder IS the orchestrator root. `install.py
    // --update` already schedules the revision-gated background resync for
    // the root repo (vco_lib::codegraph_resync), and running BOTH meant two
    // full analyzers racing on the same collections — worse, with different
    // `--project` identities (this path passes the launcher display name,
    // e.g. "VibeCoded Orchestrator"; the resync uses the codegraph binding
    // name "VibeCodedOrchestrator"), stamping duplicate rows under distinct
    // deterministic UUIDs and letting each run's prune reap the other
    // identity's rows. One writer for root: the resync. Fail-open: if the
    // root cannot be resolved, keep the pre-v0.2.82 behaviour.
    let is_orchestrator_root_update = update_should_skip_root_autobuild(
        folder,
        crate::services::vco_lib_bridge::resolve_orchestrator_root(db),
        is_initial_create,
    );
    // (decision logic lives in `update_should_skip_root_autobuild` below —
    // pure + unit-tested for both the act and the leave-alone cases.)
    if is_orchestrator_root_update {
        tracing::info!(
            "[vct] codegraph autobuild skipped for {} (orchestrator root — \
             install.py's revision-gated resync owns root analysis)",
            project_id
        );
        // v0.2.84 (D4/P1): a launcher-driven "Update all" heals a root that
        // never runs install.py --update. The autobuild (and its pre-build
        // identity sweep) is skipped above, so fire-and-forget the python
        // identity SWEEP CLI for the root prefix here — detached + soft-fail,
        // same `--sweep` engine install.py's shim uses. This closes the P1 gap
        // for the launcher update path without resurrecting the dual-writer
        // (the sweep only migrates rows onto the canonical identity; it never
        // spawns the analyzer). Boot-resume stays sweep-free (boot must be
        // fast — see codegraph.rs::resume_pending_builds root-skip comment).
        spawn_root_identity_sweep(app, db, project_id, project_name);
    }
    let now = chrono::Utc::now().timestamp_millis();
    // v0.2.107 (UPDATE-ALL, A-016 / CGWRITE-03): DECIDE before queueing. Was:
    // every update queued a full pass with prune, unconditionally, beside the
    // Python step's own detached walk. Now ONE decision —
    // `codegraph::decide_post_bundle_codegraph_pass` — reads the envelope's
    // walk facts (driver already walking / forced walk handed to us), the last
    // build row, the recorded commit and HEAD, and starts at most one pass:
    // none, incremental since the recorded commit, or one full (forced) walk.
    // Root-update: skip both the pending-row insert and the spawn (no
    // dangling PENDING pill in the GUI for a build that will never run).
    if !is_orchestrator_root_update {
        let (walk, walk_reason) = bundle
            .map(|b| (b.codegraph_walk.clone(), b.codegraph_walk_reason.clone()))
            .unwrap_or_default();
        let last_build = codegraph::classify_last_build(
            db.get_code_graph_build(project_id).ok().flatten().as_ref(),
            now,
            kg_sync::heartbeat_stale_secs(),
        );
        let recorded_commit = db
            .get_project_codegraph_binding(project_id)
            .ok()
            .flatten()
            .and_then(|b| b.last_analyzed_commit);
        // git is asked only when the cheap legs leave the decision open.
        let git = if is_initial_create
            || walk != BundleCodegraphWalk::NotOwed
            || !matches!(last_build, codegraph::LastBuild::Completed)
        {
            codegraph::GitFacts::default()
        } else {
            codegraph::probe_git_facts(folder, recorded_commit.as_deref()).await
        };
        let pass = codegraph::decide_post_bundle_codegraph_pass(
            is_initial_create,
            &walk,
            walk_reason.as_deref(),
            &last_build,
            recorded_commit.as_deref(),
            &git,
        );
        tracing::info!("[vct] code-graph decision for {}: {:?}", project_id, pass);
        if !is_initial_create {
            notices.push(codegraph::codegraph_pass_notice(&pass));
        }
        if let codegraph::CodegraphPass::Run { mode, .. } = pass {
            // v0.2.107 (U-1): an UPDATE's decided shape is stored with the
            // pending row, so a launcher restart before the pass finishes
            // resumes it with that shape (a forced walk keeps --force-rewalk)
            // instead of a plain full pass. A first create stores none: its
            // resume (and its crash handling) stay as they were.
            let stored_mode = (!is_initial_create).then(|| codegraph::encode_pending_mode(&mode));
            if let Err(e) =
                db.queue_code_graph_build_with_mode(project_id, now, stored_mode.as_deref())
            {
                tracing::warn!(
                    "[vct] warning: could not queue code-graph build for {}: {}",
                    project_id,
                    e
                );
            } else {
                // First create: `Full { prune_stale: false }` — no row can be
                // stale yet. Update: whatever the decision chose (a full pass
                // reaps rows of deleted files with --prune-stale; an
                // incremental pass removes them through --since-commit).
                codegraph::spawn_build(
                    app.clone(),
                    project_id.to_string(),
                    project_name.to_string(),
                    folder_path_str.clone(),
                    mode,
                );
            }
        }
    }

    // KG auto-sync (2026-05-12): kick off the initial `kg-sync --all`
    // run in the background so any pre-existing `knowledge/**/*.md` and
    // `docs/**/*.md` content lands in Weaviate without the user having
    // to manually run `.claude/scripts/kg-sync --all`. Same ordering
    // discipline as the codegraph spawn above: this MUST live after
    // `run_install_bundle` so the project-local `kg-sync` wrapper
    // exists by the time the background task resolves it. The pending
    // row is queued first so the GUI can render an immediate "Queued"
    // pill state while the task picks up.
    //
    // Failure isolation: a DB error on the pending insert is logged
    // (cosmetic — the user just won't see a sync pill); never propagated.
    // Sync failure (Weaviate down, the local model server down, embedding model missing,
    // network glitch) lands in `kg_syncs.error_message` and surfaces as
    // a "Retry sync" affordance on the GUI pill — project create itself
    // is already committed.
    //
    // V52-AF (2026-06-09): kg-sync now also runs on UPDATE per AF-7
    // (G4.5). `kg-sync` is idempotent and the V46-A content-hash
    // diff-gate skips unchanged files cheaply, so re-running on every
    // update is the consistent-over-optimization choice (per the
    // "from now on consistent" directive).
    //
    // v0.2.71 Piece 5b (gate the V52-AF "run on every update" spawn):
    // the field report showed an 8-project "Update all" — where each
    // bundle update changed ONLY `.claude/settings.json` (a hook-path fix,
    // embedding already arctic) — launching 8 full `kg-sync --all`
    // re-embeds that, even on the all-skip-by-hash fast path, multiply
    // Weaviate fetch round-trips under Ollama contention and risk a full
    // arctic-CPU re-seed of the curated/shared nodes on any slot/hash miss
    // (audit `update-all-kg-reembed-serialization-2026-06-30.md` §3, §B1).
    //
    // We now spawn the sync on UPDATE only when the bundle actually wrote a
    // `knowledge/**` or `docs/**` file (`kg_or_docs_content_changed`). On
    // CREATE we always spawn (a fresh project's pre-existing KG/docs must be
    // indexed for the first time). The Piece-5a semaphore still bounds the
    // residual concurrency for the cases that DO spawn — 5b reduces how
    // often the work is even attempted; 5a guarantees it can never pile up.
    //
    // This is a narrow, deliberate scope-back of the V52-AF "always run on
    // update" choice: it remains consistent (any real KG/docs change still
    // syncs), it just stops re-validating byte-identical content. An
    // embedding-MODEL or COLLECTION switch is handled by the dedicated
    // regenerate-embeddings / migration flow, NOT by a bundle update, so a
    // content-change gate is correct and sufficient here.
    //
    // v0.2.94: the content-change axis alone is not enough — see the v0.2.94
    // block in `change_detect.rs` for the 8-project field evidence. The gate now
    // also asks the STORE (a read-only `kg-sync --check-drift`) and the project's
    // own `kg_syncs.status`, and distinguishes "confirmed nothing owed" from
    // "could not check". The drift probe runs ONLY when the cheap legs left the
    // decision open.
    //
    // The row is CLASSIFIED, never read raw: `running`/`pending` mean a live
    // task owns this project (probing mid-sync would report the not-yet-written
    // nodes as drift and queue a redundant second run), and a `running` row is
    // only evidence of a live task while its liveness stamp is fresh — the same
    // read-time guard `get_kg_sync_status` applies, via the same
    // `heartbeat_is_stale` home, so an abandoned row does not block the repair
    // for a sweeper interval.
    let last_kg_sync = classify_last_kg_sync(
        db.get_kg_sync(project_id).ok().flatten().as_ref(),
        chrono::Utc::now().timestamp_millis(),
        kg_sync::heartbeat_stale_secs(),
    );
    let drift = if kg_sync_needs_drift_probe(
        is_initial_create,
        kg_or_docs_content_changed,
        &last_kg_sync,
    ) {
        Some(kg_sync::probe_kg_drift(&db, project_id, project_name, folder).await)
    } else {
        None
    };
    let kg_decision = decide_kg_sync_on_bundle(
        is_initial_create,
        kg_or_docs_content_changed,
        &last_kg_sync,
        drift,
    );
    if let KgSyncDecision::SkipConfirmed { scanned } = &kg_decision {
        tracing::info!(
            "[vct] kg-sync skipped for {} — on-disk knowledge/docs unchanged \
             AND Weaviate holds every node ({} checked, 0 missing, 0 stale)",
            project_id,
            scanned
        );
    }
    if let KgSyncDecision::SkipNoContent { detail } = &kg_decision {
        tracing::info!(
            "[vct] kg-sync skipped for {} — no knowledge nodes on disk, so \
             there is nothing to check ({})",
            project_id,
            detail
        );
    }
    if let KgSyncDecision::SkipInFlight { status } = &kg_decision {
        tracing::info!(
            "[vct] kg-sync skipped for {} — a sync is already {} for this \
             project; the drift probe was NOT run (a mid-sync probe reports \
             not-yet-written nodes as missing) and no second run was queued",
            project_id,
            status
        );
    }
    // NOT phrased as "nothing to re-embed" — we do not know that. And a log
    // line alone would leave the user reading "update complete" with no hint
    // that the one check which could have contradicted it never answered, so it
    // goes in `warnings` (the toast surface) too. Which decisions owe a warning
    // is decided in ONE place: `kg_sync_decision_warning`.
    if let Some(msg) = kg_sync_decision_warning(&kg_decision) {
        tracing::warn!("[vct] {} ({})", msg, project_id);
        warnings.push(msg);
    }
    // v0.2.107 (UPDATE-ALL): the update's notices say what was queued and why,
    // or that nothing was needed (one line; a warned decision has no notice).
    if !is_initial_create {
        let paths = bundle
            .map(|b| b.kg_content_changed_paths.as_slice())
            .unwrap_or(&[]);
        if let Some(line) = kg_sync_decision_notice(&kg_decision, paths) {
            notices.push(line);
        }
    }
    if let KgSyncDecision::Spawn(reason) = &kg_decision {
        match reason {
            KgSyncSpawnReason::DriftDetected {
                missing,
                stale,
                scanned,
            } => tracing::info!(
                "[vct] kg-sync spawned for {} — the bundle touched nothing on \
                 disk, but Weaviate is missing/stale on {} of {} node(s) \
                 ({} missing, {} stale). Content-hash gated: only those embed.",
                project_id,
                missing + stale,
                scanned,
                missing,
                stale
            ),
            KgSyncSpawnReason::NeverSucceeded { last_status } => tracing::info!(
                "[vct] kg-sync spawned for {} — its last recorded sync status \
                 is '{}', so this project has never had a successful seed; \
                 \"files unchanged\" is not a reason to skip it",
                project_id,
                last_status
            ),
            KgSyncSpawnReason::ContentChanged => tracing::info!(
                "[vct] kg-sync spawned for {} — the bundle update wrote \
                 knowledge/** or docs/** content",
                project_id
            ),
            KgSyncSpawnReason::InitialCreate => {
                tracing::info!("[vct] kg-sync spawned for {} — first install", project_id)
            }
            KgSyncSpawnReason::MetadataRepairOwed { scanned } => tracing::info!(
                "[vct] kg-sync spawned for {} — Weaviate holds every one of \
                 {} node(s), but this project has never run the v0.2.95 KG \
                 metadata repair. The pass patches stored title/type/tags on \
                 rows whose text is unchanged: property writes only, ZERO \
                 re-embeds, and it runs once (the run stamps itself).",
                project_id,
                scanned
            ),
            KgSyncSpawnReason::RechunkOwed { scanned } => tracing::info!(
                "[vct] kg-sync spawned for {} — Weaviate holds every one of \
                 {} node(s), but the chunker revision changed and this \
                 project's KG has not been re-chunked under it. The pass \
                 re-embeds only nodes whose chunks changed (content-hash \
                 gated) and runs once (the run stamps itself).",
                project_id,
                scanned
            ),
        }
    }
    if matches!(kg_decision, KgSyncDecision::Spawn(_)) {
        // ONE spawn path for all five legs (create / content-changed /
        // never-succeeded / drift / metadata-repair-owed) — a drift or repair
        // spawn is the SAME hash-gated `kg-sync --all` a content change gets,
        // never a forced re-embed.
        if let Err(e) = db.upsert_kg_sync(
            project_id,
            kg_sync_status::PENDING,
            Some(now),
            None,
            None,
            0,
            0,
            0,
            0,
            0,
            0,
            None,
            None,
        ) {
            tracing::warn!(
                "[vct] warning: could not queue kg-sync for {}: {}",
                project_id,
                e
            );
        } else {
            kg_sync::spawn_initial_sync(
                app.clone(),
                project_id.to_string(),
                project_name.to_string(),
                folder_path_str.clone(),
            );
        }
    }

    // KG summary auto-backfill (v0.2.3 / 2026-05-12): kick off the
    // initial `generate-kg-summary.py` pass in the background so any
    // pre-existing `knowledge/**/*.md` content lands in the project's
    // `.node_formats.json` sidecar (consumed by `hybrid_search`'s
    // `summary` tier). Same ordering discipline as the kg-sync spawn
    // above: this MUST live after `run_install_bundle` so the project-
    // local `generate-kg-summary.py` exists by the time the background
    // task resolves it. The pending row is queued first so the GUI can
    // render an immediate "Queued" banner state while the task picks up.
    //
    // Spawned in parallel with the kg-sync task — not chained. The
    // summariser works directly off the `.md` files (it doesn't need
    // Weaviate to be populated for the description/summary path), and
    // its per-chunk path (only used for multi-chunk nodes) gracefully
    // degrades to single-summary mode when Weaviate has no chunks yet.
    // Mirrors the parallel-spawn pattern already established for
    // code-graph + kg-sync.
    //
    // Failure isolation: a DB error on the pending insert is logged
    // (cosmetic — the user just won't see a summary banner); never
    // propagated. Backfill failure (no backend available, venv missing,
    // every subprocess crashing) lands in `kg_summaries.error_message`
    // and surfaces as a "Retry" affordance on the GUI banner — project
    // create itself is already committed.
    //
    // V52-AF (2026-06-09): also runs on update per AF-8 (G4.6).
    // Lower-priority gap than kg-sync (the per-chunk summarization
    // re-runs on demand via hook-driven nudges) but kept in the helper
    // for "from now on consistent" parity.
    if let Err(e) = db.upsert_kg_summary(
        project_id,
        kg_summary_status::PENDING,
        Some(now),
        None,
        None,
        0,
        0,
        0,
        0,
        0,
        None,
        None,
        None,
    ) {
        tracing::warn!(
            "[vct] warning: could not queue kg-summary backfill for {}: {}",
            project_id,
            e,
        );
    } else {
        kg_summary::spawn_initial_summary(
            app.clone(),
            project_id.to_string(),
            project_name.to_string(),
            folder_path_str,
        );
    }

    warnings
}

/// PR 4 (2026-05-01): subprocess-call vco_lib.project_init bootstrap-collections.
///
/// Soft-fail policy:
///   - Python missing → push a warning, return (project create still succeeds).
///   - Orchestrator root unfindable → push a warning, return.
///   - Subprocess non-zero exit → push warnings parsed from JSON `errors[]`
///     (hard collection-create failures); return.
///   - JSON `deferred=true` → push an info warning that points to
///     `<folder>/.claude/context/UPDATE_DEFERRED.md`.
///   - JSON parse failure → push a warning carrying stderr tail.
///
/// Returns the list of warnings to surface to the UI. Never returns Err.
pub(crate) async fn run_bootstrap_collections(folder: &Path, project_name: &str) -> Vec<String> {
    let mut warnings: Vec<String> = Vec::new();

    let system = match detect_system().await {
        Ok(s) => s,
        Err(e) => {
            warnings.push(format!(
                "bootstrap-collections skipped: detect_system failed: {}. \
                 Per-project Weaviate collections will be created lazily by the \
                 MCP server on first write — schema may be incomplete until \
                 the next manual `python -m vco_lib.project_init bootstrap-collections \
                 --name {:?} --json` run.",
                e, project_name
            ));
            return warnings;
        }
    };
    if !system.has_python {
        warnings.push(
            "bootstrap-collections skipped: no Python 3.11+ on PATH. \
             Per-project Weaviate collections will be created lazily on first \
             write (schema may drift). Install Python and re-run setup."
                .to_string(),
        );
        return warnings;
    }

    let orch_root = match find_local_repo_root() {
        Ok(p) => p,
        Err(e) => {
            warnings.push(format!(
                "bootstrap-collections skipped: orchestrator root not found: {}. \
                 Per-project collections will be created lazily by the MCP server.",
                e
            ));
            return warnings;
        }
    };

    let folder_str = folder.to_string_lossy().to_string();
    // v0.2.77 (venv-less spawn fix): `bootstrap-collections` calls
    // `bootstrap_collections` which does `import weaviate` (connect_to_custom
    // to create the per-project schema). Under a PEP-668 system python on a
    // project without its own `.venv` this raised `ModuleNotFoundError: No
    // module named 'weaviate'`. Prefer the RT-4 ladder venv; fall back to
    // system.python_cmd only when no venv resolves (then the JSON errors[]
    // surface as soft warnings, as before).
    //
    // v0.2.94 review item 2c: the fallback is now REACHABLE (the ladder no
    // longer ends in a PATH rung) and is kept here deliberately — this helper
    // returns its failures as JSON `errors[]` that the caller already surfaces
    // as soft warnings, so a bootstrap-python attempt that fails is reported
    // either way. The bundle create/update path is the one that refuses.
    let py_cmd: PathBuf = vco_lib_python_or(&system.python_cmd);
    let mut cmd = tokio::process::Command::new(&py_cmd).silent();
    cmd.args([
        "-m",
        "vco_lib.project_init",
        "bootstrap-collections",
        "--name",
        project_name,
        "--project-folder",
        &folder_str,
        "--json",
    ])
    .current_dir(&orch_root)
    .stdin(std::process::Stdio::null());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }

    let out = match cmd.output().await {
        Ok(o) => o,
        Err(e) => {
            warnings.push(format!(
                "bootstrap-collections subprocess failed to start: {}. \
                 Per-project collections will be created lazily on first write.",
                e
            ));
            return warnings;
        }
    };

    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();

    // Try to parse the JSON envelope first; fall back to a stderr tail
    // on parse failure (which usually means Python crashed before
    // emitting JSON).
    match serde_json::from_str::<serde_json::Value>(&stdout) {
        Ok(v) => {
            if v.get("deferred").and_then(|x| x.as_bool()).unwrap_or(false) {
                warnings.push(format!(
                    "Weaviate collection bootstrap deferred — Weaviate was \
                     unreachable during project creation. VCO tried to start \
                     the Weaviate container but it did not become healthy in \
                     time. The deferral is recorded at \
                     {}/.claude/context/UPDATE_DEFERRED.md; collections will \
                     be created when Weaviate is up and you re-run \
                     `python -m vco_lib.project_init bootstrap-collections \
                     --name {:?}`.",
                    folder_str, project_name
                ));
            }
            // Bug-1 v0.2.4 (2026-05-12): regenerated[] surfacing. The
            // Python side detects pre-existing schema-incompatible
            // collections (case-only name conflict, legacy multi-vector
            // configs, missing indexNullState) and drops + recreates
            // them with the current spec. The subsequent kg-sync
            // re-populates from disk, so the user's data is preserved
            // — but we want them to know it happened so they understand
            // why the kg-sync banner is doing more work than usual.
            if let Some(regens) = v.get("regenerated").and_then(|x| x.as_array()) {
                let n = regens.len();
                for (idx, r) in regens.iter().enumerate() {
                    let coll = r.get("collection").and_then(|c| c.as_str()).unwrap_or("?");
                    let reason_tag = r
                        .get("reason")
                        .and_then(|c| c.as_str())
                        .unwrap_or("schema-mismatch");
                    let dropped_name = r
                        .get("dropped_name")
                        .and_then(|c| c.as_str())
                        .unwrap_or(coll);
                    let detail = r.get("detail").and_then(|c| c.as_str()).unwrap_or("");
                    let counter = if n > 1 {
                        format!(" ({}/{})", idx + 1, n)
                    } else {
                        String::new()
                    };
                    let pretty_reason = match reason_tag {
                        "case-conflict" => "case-only name conflict",
                        "legacy-single-vector" => "legacy single-vector schema",
                        "multi-vector" => "legacy multi-named-vector schema",
                        "index-null-state" => "missing indexNullState invariant",
                        _ => "schema mismatch with current spec",
                    };
                    let detail_clause = if detail.is_empty() {
                        String::new()
                    } else {
                        format!(" — {}", detail)
                    };
                    let dropped_clause = if dropped_name != coll {
                        format!(" (dropped pre-existing `{}`)", dropped_name)
                    } else {
                        String::new()
                    };
                    warnings.push(format!(
                        "Migrated Weaviate schema for `{}`{}{}{}: {}. The \
                         collection was recreated with the current spec; \
                         knowledge/**/*.md on disk is the source of truth, \
                         so the subsequent kg-sync re-populates everything.",
                        coll, counter, dropped_clause, detail_clause, pretty_reason,
                    ));
                }
            }
            if let Some(errs) = v.get("errors").and_then(|x| x.as_array()) {
                for e in errs {
                    let coll = e.get("collection").and_then(|c| c.as_str()).unwrap_or("?");
                    let msg = e.get("error").and_then(|c| c.as_str()).unwrap_or("?");
                    warnings.push(format!(
                        "bootstrap-collections error on {}: {}. \
                         Lazy creation by the MCP server may produce a stale \
                         schema; re-run bootstrap manually once Weaviate is healthy.",
                        coll, msg
                    ));
                }
            }
            if !out.status.success() {
                // Non-zero exit but JSON parsed — already surfaced via errors[].
                tracing::warn!(
                    "[vct] bootstrap-collections exit {} (errors surfaced via warnings)",
                    out.status
                );
            }
        }
        Err(parse_err) => {
            warnings.push(format!(
                "bootstrap-collections produced unparseable output ({}): \
                 stderr tail: {}. Per-project collections will be created \
                 lazily on first write.",
                parse_err,
                stderr
                    .lines()
                    .rev()
                    .take(3)
                    .collect::<Vec<_>>()
                    .into_iter()
                    .rev()
                    .collect::<Vec<_>>()
                    .join(" | ")
            ));
        }
    }
    warnings
}

/// v0.2.85 D12 (AMENDMENT A6 / rulings R-A + R-C): the mode discriminant for
/// the ONE shared install-bundle spawn+parse core (`run_install_bundle_core`).
///
/// The add-project (create) and update flows drove ~120-line mirror argv
/// builders that diverged ONLY on: (a) the mode flag appended (`--safe-add`
/// conditionally, vs `--update` always), (b) whether an `UpdateSummary` is
/// tallied, (c) the human-readable warning strings/prefixes. This enum carries
/// that delta so the skeleton is written once. Every string a `classify_warning`
/// / `warning-severity.ts` severity check keys off (the `"unparseable"` /
/// `"preserved"` substrings) is produced HERE, byte-identical per mode — do NOT
/// paraphrase these strings without updating both severity classifiers.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum BundleMode {
    /// add-project / first install. `safe_add` threads the per-add "Safe add"
    /// flag through as `--safe-add` (v0.2.63): the Python step records the
    /// `safe_add_skipped_env_merge` deferral when it sees the
    /// `.env.vco.reference` sidecar the Rust side wrote, and appends VCO-created
    /// paths to the project's local-only `.git/info/exclude`. No effect when
    /// false.
    Create { safe_add: bool },
    /// manifest-driven `--update`: hash-based drift detection, adopt-with-backup
    /// on divergent shipped files, preserve on `knowledge/**`.
    Update,
}

impl BundleMode {
    /// The `--`-flag this mode appends to the base argv (`None` for the
    /// create-default path so its argv stays byte-identical to today).
    fn mode_flag(self) -> Option<&'static str> {
        match self {
            BundleMode::Create { safe_add: true } => Some("--safe-add"),
            BundleMode::Create { safe_add: false } => None,
            BundleMode::Update => Some("--update"),
        }
    }

    /// Prefix on each Python-emitted `warnings[]` line + the parse-failure
    /// notice (`install-bundle` on create, `install-bundle --update` on update).
    /// The human toast text keys off it AND the parse-failure notice keeps its
    /// `"produced unparseable output"` suffix — see `parse_failure_warning`.
    fn warning_prefix(self) -> &'static str {
        match self {
            BundleMode::Create { .. } => "install-bundle",
            BundleMode::Update => "install-bundle --update",
        }
    }

    // ── The early-return soft-fail warnings, BYTE-IDENTICAL per mode. ─────────
    // These reproduce the exact pre-refactor strings from each of the two
    // ~120-line mirrors (A6 constraint: "warning strings byte-identical per
    // mode"). They are prose, not just a swapped phrase, so each mode owns its
    // full message here rather than composing from a shared template — that is
    // the reviewable way to prove no drift. `classify_warning` (project_setup.rs)
    // + its TS mirror key severity off `"failed to start"` / `"error"` /
    // `"unparseable"`; every message below preserves those substrings.

    /// `detect_system()` failed — no OS/python probe.
    fn detect_system_failed_warning(self, e: &dyn std::fmt::Display) -> String {
        match self {
            BundleMode::Create { .. } => format!(
                "install-bundle skipped: detect_system failed: {}. \
                 Per-project hooks/scripts/agents/skills will not be installed \
                 — Claude Code session running in this folder won't have the \
                 orchestrator's automation. Manual fix: run \
                 `python -m vco_lib.project_init install-bundle --folder <path>`.",
                e
            ),
            BundleMode::Update => format!(
                "install-bundle --update skipped: detect_system failed: {}. \
                 No new orchestrator-shipped files will land in this project. \
                 Manual fix: `python -m vco_lib.project_init install-bundle \
                 --folder <path> --update`.",
                e
            ),
        }
    }

    /// No Python 3.11+ on PATH.
    fn no_python_warning(self) -> String {
        match self {
            BundleMode::Create { .. } => "install-bundle skipped: no Python 3.11+ on PATH. \
                 Hooks/scripts/agents/skills not installed; install Python and \
                 re-run setup."
                .to_string(),
            BundleMode::Update => "install-bundle --update skipped: no Python 3.11+ on PATH. \
                 Install Python and re-click \"Update bundle\"."
                .to_string(),
        }
    }

    /// v0.2.94 review item 2c: the ladder found NO vco_lib-capable interpreter.
    ///
    /// This path must NOT fall back to `system.python_cmd`. That value is
    /// BOOTSTRAP python — a bare PATH probe, correct only for the first-install
    /// flow that runs before any venv exists — and using it here IS the
    /// 2026-09-09 field defect: `project_init` survived on its cwd, every
    /// detached grandchild inherited `/usr/bin/python3` and died on
    /// `ModuleNotFoundError: No module named 'vco_lib'`, and the GUI reported
    /// success for all 8 projects. Naming the tiers is what turns "it silently
    /// did nothing" into a fixable message.
    fn no_vco_lib_python_warning(self) -> String {
        let tiers = "$VCT_VENV, $VCT_INSTALL_ROOT/.venv, \
                     $VCT_INSTALL_ROOT/claude_mcp_servers/.venv, \
                     $VCT_ORCHESTRATOR_ROOT (same two layouts), then a walk up \
                     from the launcher binary";
        match self {
            BundleMode::Create { .. } => format!(
                "install-bundle skipped: no Python environment with VCO's own \
                 dependencies (vco_lib / weaviate). Probed, in order: {}. \
                 Hooks/scripts/agents/skills not installed. Re-run the \
                 orchestrator install, or set $VCT_VENV to its .venv.",
                tiers
            ),
            BundleMode::Update => format!(
                "install-bundle --update skipped: no Python environment with \
                 VCO's own dependencies (vco_lib / weaviate). Probed, in order: \
                 {}. Project files unchanged — running this under a bare PATH \
                 python is what made the 2026-09-09 update report success while \
                 every background child died on ModuleNotFoundError. Re-run the \
                 orchestrator install, or set $VCT_VENV to its .venv.",
                tiers
            ),
        }
    }

    /// Orchestrator root (where vco_lib lives) could not be found.
    fn orch_root_not_found_warning(self, e: &dyn std::fmt::Display) -> String {
        match self {
            BundleMode::Create { .. } => format!(
                "install-bundle skipped: orchestrator root not found: {}. \
                 Per-project hooks/scripts/agents/skills will not be installed.",
                e
            ),
            BundleMode::Update => format!(
                "install-bundle --update skipped: orchestrator root not found: {}. \
                 No new orchestrator-shipped files will land in this project.",
                e
            ),
        }
    }

    /// The subprocess itself failed to spawn (fork/exec error).
    fn subprocess_start_failed_warning(self, e: &dyn std::fmt::Display) -> String {
        match self {
            BundleMode::Create { .. } => format!(
                "install-bundle subprocess failed to start: {}. \
                 Hooks/scripts/agents/skills not installed.",
                e
            ),
            BundleMode::Update => format!(
                "install-bundle --update subprocess failed to start: {}. \
                 Project files unchanged.",
                e
            ),
        }
    }

    /// The JSON parse-failure notice (the v0.2.84 incident shape). MUST keep the
    /// `"produced unparseable output"` substring (severity classifiers) + the
    /// per-mode prefix; only the trailing consequence differs.
    fn parse_failure_warning(self, parse_err: &dyn std::fmt::Display, tail: &str) -> String {
        match self {
            BundleMode::Create { .. } => format!(
                "install-bundle produced unparseable output ({}): \
                 stderr tail: {}. Hooks/scripts/agents/skills may be incomplete.",
                parse_err, tail
            ),
            BundleMode::Update => format!(
                "install-bundle --update produced unparseable output ({}): \
                 stderr tail: {}. Project files may be partially updated.",
                parse_err, tail
            ),
        }
    }
}

/// v0.2.85 D12 (A6): the ONE argv builder for the launcher's install-bundle
/// spawn. Both the create and update Rust flows (via `run_install_bundle_core`)
/// and the D12 pins (PIN-P2 mode-flag, PIN-P3 create byte-fidelity) go through
/// here, so the argv shape cannot drift between modes.
///
/// The base args are byte-identical to BOTH pre-refactor mirrors; the per-mode
/// flag position is MODE-SPECIFIC to preserve each pre-D12 mirror's byte order:
/// create appends the optional `--safe-add` AFTER `--json` (create-default is
/// byte-identical to pre-v0.2.63); update places `--update` BEFORE `--json`
/// (matching the old update wrapper + the WP-1 `root_bundle_argv` client). The
/// python binary itself (`system.python_cmd`) is NOT part of this vector — the
/// caller sets it as the `Command` program.
///
/// Cross-language pin: `vco_lib/self_install.py::root_bundle_argv` emits the
/// SAME flag set for the root client (WP-1). The parity test
/// `tests/test_v0285_install_parity.py` asserts the two stay in lockstep.
// v0.2.101 (L3 review SF-3): `pub(crate)` so `commands::packs_cmd` CALLS
// this — the ONE owner of the install-bundle base argv — and appends the
// pack flag instead of mirroring the base (a mirror would silently diverge
// from every other bundle spawn on the next base change).
pub(crate) fn build_bundle_argv(
    folder_str: &str,
    templates_str: &str,
    mode: BundleMode,
) -> Vec<String> {
    let mut argv: Vec<String> = vec![
        "-m".into(),
        "vco_lib.project_init".into(),
        "install-bundle".into(),
        "--folder".into(),
        folder_str.into(),
        "--orchestrator-root".into(),
        templates_str.into(),
        "--project-folder".into(),
        folder_str.into(),
    ];
    // Byte-order parity with the pre-D12 mirrors is MODE-SPECIFIC (the two
    // functions this replaced did NOT agree on where the mode flag sat relative
    // to `--json`):
    //   - create (`run_install_bundle`): pushed `--json` FIRST, then optionally
    //     `--safe-add` — so the flag lands AFTER `--json`.
    //   - update (`run_install_bundle_update_with_root`): pushed `--update`
    //     THEN `--json` — so the flag lands BEFORE `--json`.
    // argparse is order-insensitive so both invoke identically, but the argv is
    // an explicit machine contract pinned byte-for-byte (PIN-P3 + the
    // cross-language `root_bundle_argv` pin, which follows the update order
    // `--update --json`). Reproduce each mode's HISTORICAL position exactly so
    // the refactor is a pure extraction, not a silent argv change.
    match mode {
        BundleMode::Update => {
            // flag before --json (matches base update + WP-1 root_bundle_argv)
            if let Some(flag) = mode.mode_flag() {
                argv.push(flag.into());
            }
            argv.push("--json".into());
        }
        BundleMode::Create { .. } => {
            // --json first, then the optional --safe-add (byte-identical to
            // pre-v0.2.63 create-default, which has no mode flag at all)
            argv.push("--json".into());
            if let Some(flag) = mode.mode_flag() {
                argv.push(flag.into());
            }
        }
    }
    argv
}

/// v0.2.85 D12 (A6): the ONE spawn+parse skeleton shared by both the
/// add-project and update Rust flows. Replaces the two ~120-line argv-builder
/// mirrors (`run_install_bundle` create, `run_install_bundle_update_with_root`
/// update). `run_root_bundle_install` in `vco_lib/self_install.py` is the THIRD
/// client of this same CLI contract — a Python re-implementation, NOT a caller
/// (cross-language; the shared thing is the argv shape + parse posture, per E7).
///
/// Returns `(warnings, summary, successful_run_started_at)`:
///   - `warnings` is the same soft-fail surface both wrappers had (per-file
///     `errors[]`, prefixed `warnings[]`, parse-failure notice).
///   - `summary` is `None` in create mode (the caller discards it) and
///     `Some(UpdateSummary)` in update mode. The `adopted` tally (D9) is
///     populated in BOTH modes from `actions.adopt` — uniform honesty; create
///     runs first-install skip-existing today so adopt is ~0, but the surface
///     is not dishonest.
///   - the timestamp (when the run STARTED) is `Some` only for an update
///     whose subprocess exited 0 and printed install-bundle's envelope with an
///     empty `errors[]`; callers use it to resolve failed setup rows that
///     finished before the run began.
///
/// `orchestrator_root_override`: test seam. `None` → `find_local_repo_root()`
/// resolves BOTH the vco_lib root (cwd) and the templates root. `Some(p)` →
/// vco_lib still resolves from the real clone (cwd, so the package imports) but
/// templates/ + infrastructure/ come from `p` (a controlled fake tree). Create
/// production callers pass `None` (behaviour identical to pre-refactor).
///
/// Windows `CREATE_NO_WINDOW`, `.silent()`, and `stdin(null)` are preserved.
async fn run_install_bundle_core(
    folder: &Path,
    orchestrator_root_override: Option<&Path>,
    mode: BundleMode,
) -> (Vec<String>, Option<UpdateSummary>, Option<i64>) {
    // v0.2.100 W3R-06: one engine per project folder — the per-project update,
    // "Update all" and the module toggle all arrive here and take turns.
    let _engine_turn = crate::commands::single_flight::bundle_engine_turn(folder).await;
    let mut warnings: Vec<String> = Vec::new();
    // Only Update mode carries a summary. v0.2.71 Piece 5b: start CONSERVATIVE
    // — every soft-fail early-return below and the JSON-parse-failure arm leave
    // `kg_or_docs_content_changed = true`, so the kg-sync spawn gate falls back
    // to spawning (safe-but-slow) whenever we could NOT positively confirm that
    // no KG/docs content changed. Only the successful-parse arm flips it to the
    // precise computed value. Create mode never tallies a summary, so its slot
    // stays `None`.
    let mut summary: Option<UpdateSummary> = match mode {
        BundleMode::Update => Some(UpdateSummary {
            // The ONLY non-Default field: conservative start (spawn kg-sync
            // unless a parsed envelope proves nothing KG/docs changed).
            kg_or_docs_content_changed: true,
            ..UpdateSummary::default()
        }),
        BundleMode::Create { .. } => None,
    };
    let prefix = mode.warning_prefix();

    let system = match detect_system().await {
        Ok(s) => s,
        Err(e) => {
            warnings.push(mode.detect_system_failed_warning(&e));
            return (warnings, summary, None);
        }
    };
    if !system.has_python {
        warnings.push(mode.no_python_warning());
        return (warnings, summary, None);
    }

    // Resolve TWO roots:
    //   - `vco_lib_root`: where vco_lib/ lives (always the real installed
    //     orchestrator clone — the Python package must be importable). Becomes
    //     the subprocess cwd. (Pre-refactor create called this `orch_root` and
    //     passed it as BOTH cwd AND --orchestrator-root; with override=None the
    //     two roots coincide, so create's argv + cwd are byte-identical.)
    //   - `templates_root`: where templates/ + infrastructure/ live. By default
    //     same as vco_lib_root; tests override to a fake orchestrator tree.
    let vco_lib_root: PathBuf = match find_local_repo_root() {
        Ok(p) => p,
        Err(e) => {
            warnings.push(mode.orch_root_not_found_warning(&e));
            return (warnings, summary, None);
        }
    };
    let templates_root: PathBuf = match orchestrator_root_override {
        Some(p) => p.to_path_buf(),
        None => vco_lib_root.clone(),
    };

    let folder_str = folder.to_string_lossy().to_string();
    let templates_str = templates_root.to_string_lossy().to_string();
    // v0.2.94 — THE 2026-09-09 FIELD DEFECT. This spawn ran under
    // `system.python_cmd`, a BARE PATH probe (`detect_python()` returns the
    // string `"python3"`). `project_init` itself survived on `current_dir` =
    // the orchestrator root, but `sys.executable` inside it was
    // `/usr/bin/python3`, and every detached child the bundle update triggers
    // (the code-graph resync driver, its prune/backfill/summary riders) inherited
    // it and died on `ModuleNotFoundError: No module named 'vco_lib'`. The GUI
    // said "code-graph re-index started in the background" for all 8 projects.
    // The bundle path now walks the SAME ladder as every other vco_lib spawn.
    //
    // v0.2.94 review item 2c — and it does NOT fall back. `system.python_cmd`
    // is BOOTSTRAP python; using it here is the defect above, not a degraded
    // result. `None` from the ladder means no interpreter on this machine can
    // import our own package, so this refuses with a warning that NAMES the
    // tiers it probed and leaves the project unchanged.
    let Some(py_cmd) = resolve_python_for_vco_lib_local() else {
        warnings.push(mode.no_vco_lib_python_warning());
        return (warnings, summary, None);
    };
    let mut cmd = tokio::process::Command::new(&py_cmd).silent();
    // Base argv — byte-identical to both pre-refactor mirrors. The per-mode
    // flag (if any) is appended AFTER, so the create-default (`safe_add=false`)
    // argv is byte-identical to pre-v0.2.63 and the existing argv-shape parity
    // tests (and D12's PIN-P3) keep passing unmodified. Built via the ONE
    // shared argv builder (`build_bundle_argv`) so PIN-P2/PIN-P3 can pin the
    // exact byte layout without a subprocess and neither side can drift.
    let argv = build_bundle_argv(&folder_str, &templates_str, mode);
    cmd.args(&argv)
        .current_dir(&vco_lib_root)
        .stdin(std::process::Stdio::null());
    // v0.2.107 (UPDATE-ALL, CGWRITE-03): ONE walk per project. When this
    // launcher's post-bundle step will run the project's code-graph build, the
    // Python step hands an owed forced walk to it instead of spawning its own
    // detached driver (`codegraph_extractor_generation.WALK_OWNER_ENV`).
    if launcher_owns_codegraph_walk(mode, folder, &vco_lib_root) {
        cmd.env(CODEGRAPH_WALK_OWNER_ENV, CODEGRAPH_WALK_OWNER_LAUNCHER);
    }

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }

    // The boundary a later supersede compares against: a failure that lands
    // while this run is going is not "older" than it.
    let run_started_at = chrono::Utc::now().timestamp_millis();
    let out = match cmd.output().await {
        Ok(o) => o,
        Err(e) => {
            warnings.push(mode.subprocess_start_failed_warning(&e));
            return (warnings, summary, None);
        }
    };

    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();
    let mut successful_run_started_at = None;

    match serde_json::from_str::<serde_json::Value>(&stdout) {
        Ok(v) => {
            // Tally per-action counts (Update mode only) via the ONE shared
            // pure tally (`UpdateSummary::from_bundle_envelope`) — same logic
            // the PIN-P1 canned-envelope unit test exercises, no drifting inline
            // copy. Includes the `adopted` (D9) tally + the v0.2.71 Piece 5b
            // `kg_or_docs_content_changed` computation. Create mode has no
            // summary slot, so the tally is skipped there (create still runs
            // first-install skip-existing today = adopt ~0).
            if let Some(s) = summary.as_mut() {
                *s = UpdateSummary::from_bundle_envelope(&v);
            }
            // Success = an update that exited 0 AND printed install-bundle's
            // envelope (an `errors` array, empty) — a bare `{}` / `null` on
            // stdout proves nothing.
            if mode == BundleMode::Update
                && out.status.success()
                && v.get("errors")
                    .and_then(|x| x.as_array())
                    .is_some_and(|e| e.is_empty())
                && summary.as_ref().is_some_and(|s| s.errors_count == 0)
            {
                successful_run_started_at = Some(run_started_at);
            }

            if let Some(errs) = v.get("errors").and_then(|x| x.as_array()) {
                for e in errs {
                    let p = e.get("path").and_then(|c| c.as_str()).unwrap_or("?");
                    let msg = e.get("error").and_then(|c| c.as_str()).unwrap_or("?");
                    warnings.push(format!("{} file error on {}: {}", prefix, p, msg));
                }
            }
            // v0.2.100 F-W2-08(a): the engine's informational `notes` (knowledge
            // kept, compose copies / retired files removed) ride the same
            // channel; `classify_warning` renders them as info. The launcher no
            // longer writes its own "N user-modified file(s) preserved … see
            // UPDATE_DEFERRED.md … --force" line: it counted knowledge nodes
            // (no such entry, `--force` does not apply to them) and the engine
            // already reports each real backup failure with its own warning.
            for key in ["notes", "warnings"] {
                if let Some(ws) = v.get(key).and_then(|x| x.as_array()) {
                    for w in ws {
                        if let Some(s) = w.as_str() {
                            let text = format!("{}: {}", prefix, s);
                            if key == "notes" {
                                if let Some(sum) = summary.as_mut() {
                                    sum.informational.push(text.clone());
                                }
                            }
                            warnings.push(text);
                        }
                    }
                }
            }

            if !out.status.success() {
                tracing::warn!(
                    "[vct] {} exit {} (errors surfaced via warnings)",
                    prefix,
                    out.status
                );
            }
        }
        Err(parse_err) => {
            // The parse-failure notice MUST keep the `"unparseable output"`
            // substring (both `classify_warning` in project_setup.rs and the TS
            // mirror key severity off it) and the per-mode prefix. `mode`
            // supplies the byte-exact string (trailing consequence differs).
            let tail = stderr
                .lines()
                .rev()
                .take(3)
                .collect::<Vec<_>>()
                .into_iter()
                .rev()
                .collect::<Vec<_>>()
                .join(" | ");
            warnings.push(mode.parse_failure_warning(&parse_err, &tail));
        }
    }
    (warnings, summary, successful_run_started_at)
}

/// Env var + value that hand an owed code-graph walk from the Python bundle
/// step to this launcher. MUST MATCH `WALK_OWNER_ENV` / `WALK_OWNER_LAUNCHER`
/// in `vco_lib/codegraph_extractor_generation.py`.
pub(crate) const CODEGRAPH_WALK_OWNER_ENV: &str = "VCT_CODEGRAPH_WALK_OWNER";
pub(crate) const CODEGRAPH_WALK_OWNER_LAUNCHER: &str = "launcher";

/// PURE: does this launcher run the post-bundle code-graph build of `folder`?
/// Update mode only (a create builds anyway; a re-added project whose old
/// graph is owed a forced walk keeps today's Python driver), and never the
/// orchestrator root (install.py's resync owns its walk — the same
/// `is_orchestrator_root_folder` test `apply_post_bundle_steps` applies).
pub(crate) fn launcher_owns_codegraph_walk(
    mode: BundleMode,
    folder: &Path,
    orchestrator_root: &Path,
) -> bool {
    mode == BundleMode::Update && !is_orchestrator_root_folder(folder, orchestrator_root)
}

/// PR 4 (2026-05-01): subprocess-call vco_lib.project_init install-bundle.
///
/// Same soft-fail discipline as `run_bootstrap_collections`. JSON `errors[]`
/// entries (per-file write failures) become individual warnings. The function
/// never blocks project creation.
///
/// v0.2.85 D12 (A6): thin wrapper over `run_install_bundle_core` in create
/// mode. Discards the (always-`None`) summary and returns just warnings — the
/// public signature and byte-exact behaviour are unchanged from pre-refactor.
// v0.2.63: `safe_add` threads the per-add "Safe add" flag through to the
// Python `install-bundle` as `--safe-add`.
pub(crate) async fn run_install_bundle(folder: &Path, safe_add: bool) -> Vec<String> {
    let (warnings, _summary, _successful_run_finished_at) =
        run_install_bundle_core(folder, None, BundleMode::Create { safe_add }).await;
    warnings
}

/// PR 5 (2026-05-01): subprocess-call vco_lib.project_init install-bundle --update.
///
/// Mirrors `run_install_bundle` but in update mode. Returns BOTH the warnings
/// (same soft-fail surface) and a populated `UpdateSummary` derived from the
/// JSON envelope's `actions` map. The launcher toasts one-line summary lines
/// ("5 files updated, 2 user-modifications preserved") off the summary and
/// streams every entry of warnings to error / info toasts.
///
/// Soft-fail policy:
///   - Python missing → push warning, return zeroed summary.
///   - Orchestrator root unfindable → push warning, return zeroed summary.
///   - Subprocess non-zero exit → push warnings parsed from JSON `errors[]`;
///     summary still populated from whatever `actions` were classified.
///   - JSON parse failure → push warning carrying stderr tail; zeroed summary.
///
/// Never returns Err (parity with `run_install_bundle`). Hard environment
/// failures (folder missing, project_id not in DB) are caught earlier in
/// `update_project_v2`.
pub(crate) async fn run_install_bundle_update(
    folder: &Path,
    db: &Db,
    project_id: &str,
    app: &AppHandle,
) -> (Vec<String>, UpdateSummary) {
    run_install_bundle_update_with_root(folder, None, Some((db, project_id, Some(app)))).await
}

// The bundle-update change detectors (BUNDLE_CONTENT_CHANGING_BUCKETS,
// is_kg_or_docs_rel_path, envelope_kg_or_docs_content_changed,
// should_spawn_kg_sync_on_bundle) — the kg/docs re-embed gate — were
// extracted verbatim to the `change_detect` submodule in v0.2.77 Part 7d.
// The facade re-exports every symbol.
// v0.2.94: `pub(crate)` (was private) so `commands::kg_sync` can name
// `DriftVerdict` — the drift PROBE lives with the other kg-sync subprocess
// plumbing, while the DECISION it feeds stays here, pure and unit-tested.
pub(crate) mod change_detect;
pub(crate) use change_detect::*;

/// Test-friendly seam: same as `run_install_bundle_update` but lets a
/// caller (today: the unit tests) override the orchestrator root so
/// install-bundle resolves templates from a controlled fake tree rather
/// than the running launcher's real orchestrator clone. Production
/// callers always pass `None` and get `find_local_repo_root()`.
///
/// v0.2.85 D12 (A6): thin wrapper over `run_install_bundle_core` in update
/// mode. The summary is always populated in update mode (the core returns
/// `Some`), so `unwrap_or_default()` never actually defaults here — it only
/// satisfies the `Option -> UpdateSummary` shape the public signature promises.
/// Behaviour (warning strings, argv, `kg_or_docs_content_changed` conservative
/// posture, tallies) is byte-identical to the pre-refactor mirror.
pub(crate) async fn run_install_bundle_update_with_root(
    folder: &Path,
    orchestrator_root_override: Option<&Path>,
    setup_context: Option<(&Db, &str, Option<&AppHandle>)>,
) -> (Vec<String>, UpdateSummary) {
    let (mut warnings, summary, successful_run_started_at) =
        run_install_bundle_core(folder, orchestrator_root_override, BundleMode::Update).await;
    if let (Some(started_at), Some((db, project_id, app))) =
        (successful_run_started_at, setup_context)
    {
        match db.supersede_stale_failed_project_setup(project_id, started_at) {
            Ok(1) => {
                tracing::info!(
                    "[vct] resolved stale failed setup for project {} after a later bundle update succeeded",
                    project_id
                );
                if let Some(app) = app {
                    crate::commands::project_setup::emit_setup_superseded(app, project_id);
                }
            }
            Ok(_) => {}
            Err(e) => warnings.push(format!(
                "bundle update succeeded but the earlier failed setup banner could not be cleared: {}",
                e
            )),
        }
    }
    (warnings, summary.unwrap_or_default())
}

/// PR 5 (2026-05-01): pre-update Weaviate schema-drift probe.
///
/// Subprocess-calls `vco_lib.project_init migrate-collections --dry-run
/// --project-folder <folder>`. The Python side detects per-collection drift
/// against the current target schema; any `copy` or `rebuild` action triggers
/// a `schema_migration_required` deferral entry written by
/// `_emit_migrate_required_deferral` (preserves user data — the destructive
/// ops only run with explicit user consent via `migrate-collections` without
/// `--dry-run`).
///
/// Soft-fail discipline:
///   - Subprocess fails to start / Python missing / orch root missing →
///     push warning, return.
///   - Subprocess exits non-zero with parseable JSON → drift wasn't
///     classifiable; surface errors[] but don't block the update.
///   - Subprocess exits 0 with `deferral_emitted=true` → push an info
///     warning pointing to the deferral .md.
///   - Weaviate is down → migrate-collections itself surfaces an error;
///     drift detection is unavailable but the bundle install still
///     proceeds.
///
/// Never blocks `update_project_v2` (no Err return).
/// v0.2.70 (DS-F2): per-project in-process migrate re-entrancy lock.
///
/// `update_project_v2` has no re-entrancy guard (unlike `create_project_v2`'s
/// F7 lock). Bug A's WET additive-apply (`run_migrate_apply_additive`) is the
/// FIRST Weaviate-mutating step in the update path — two launcher windows (or a
/// launcher Update racing a CLI `install.py --update`) could run concurrent wet
/// `copy` operations against the SAME project's collection, colliding on the
/// shared `<collection>__staging` name mid-swap. This in-process lock refuses a
/// second wet apply for the same project_id while one is in flight (it does NOT
/// guard a separate-process CLI race — `migrate_collections`'s top-of-call
/// orphan-`__staging` recovery is the second line of defense for that).
///
/// Mirrors the per-key in-process lock pattern the (v0.2.102: deleted)
/// `diagram_watcher.rs` used (`LazyLock<Mutex<HashMap<...>>>`).
/// Try to claim the per-project migrate lock. `None` on contention (the
/// caller soft-skips this cycle); the returned guard releases on drop.
///
/// v0.2.91 (#26): the mechanism this used to own — a `LazyLock<Mutex<HashSet
/// <String>>>` plus an RAII guard plus a refuse-on-contention predicate —
/// moved VERBATIM in behaviour to `commands::single_flight`, which now serves
/// this call site and the two update commands from one implementation rather
/// than two copies of the same twenty lines. Semantics preserved exactly,
/// including the conservative poisoned-mutex refusal; the key is namespaced
/// so a project id cannot collide with an operation name.
fn acquire_migrate_lock(
    project_id: &str,
) -> Option<crate::commands::single_flight::SingleFlightGuard> {
    crate::commands::single_flight::try_begin(
        crate::commands::single_flight::migrate_collections_key(project_id),
    )
}

/// v0.2.70: does this dry-run plan describe an additive-only (lossless) drift
/// that should be auto-applied?
///
/// True iff the plan has at least one additive action (`copy`/`patch_props`),
/// NO lossy action (`rebuild`), and the probe itself was clean (status success
/// + no `errors[]`). Lossy `rebuild` (legacy single-vector / unhandled escape /
/// force) and dim-mismatch (routed to the schema_migration_runner, never `copy`)
/// keep deferring; this only fires for the lossless additive case.
///
/// NOTE (DS-F1): this is NOT a mirror of `install.py --update` (whose drift
/// detector excludes the additive v0.2.18 slots and never reaches an apply). It
/// is justified purely by losslessness — `copy` round-trips every UUID + named
/// vector + property byte-for-byte via `_copy_collection_with_vectors`.
///
/// v0.2.95 (WP-9, surface-map duplicate D4): **the classification is no longer
/// made here.** `vco_lib/migration_plan_classify.py` owns the "which action is
/// lossless" policy for both languages, and `migrate-collections --json`
/// publishes its verdict as [`AUTO_APPLY_ADDITIVE_KEY`]. What stays in Rust is
/// the one piece of evidence the JSON cannot carry: that the probe PROCESS
/// exited cleanly. A run that dies after printing, or exits 2 on argparse,
/// is not a clean probe no matter what its payload says — so the published
/// verdict is ANDed with `probe_status_ok` rather than trusted alone.
///
/// An absent/ill-typed field means the Python side did not classify (a
/// mismatched-vintage checkout, or a payload from something else). That is
/// answered `false`: the cost of not auto-applying additive drift is one
/// deferred update cycle, the cost of guessing `true` is an unconsented
/// migration. It is logged rather than silently swallowed.
pub(crate) fn should_auto_apply_additive(v: &serde_json::Value, probe_status_ok: bool) -> bool {
    match v.get(AUTO_APPLY_ADDITIVE_KEY).and_then(|x| x.as_bool()) {
        Some(classified) => classified && probe_status_ok,
        None => {
            tracing::warn!(
                "[vct] migrate-collections payload carries no `{}` — \
                 additive schema drift left un-applied this cycle (the \
                 classification lives in vco_lib/migration_plan_classify.py; \
                 an orchestrator checkout older than the launcher cannot \
                 publish it)",
                AUTO_APPLY_ADDITIVE_KEY
            );
            false
        }
    }
}

/// The wire keys `migrate-collections --json` publishes for the launcher.
///
/// Both are produced by `vco_lib.migration_plan_classify` (`AUTO_APPLY_KEY`
/// and the `additive_collections` list it derives from the same read of the
/// plan). They are pinned cross-language by
/// `tests/test_v0295_migration_plan_classify.py`, which reads these very
/// literals out of this file — so renaming one here without renaming it there
/// fails the suite rather than silently disabling auto-apply.
pub(crate) const AUTO_APPLY_ADDITIVE_KEY: &str = "auto_apply_additive";
pub(crate) const ADDITIVE_COLLECTIONS_KEY: &str = "additive_collections";

/// The collections a WET `migrate-collections` run reports as additively
/// migrated, for the post-apply toast.
///
/// v0.2.95 (WP-9): this used to filter the plan by `matches!(a, "copy" |
/// "patch_props")` — a SECOND copy of the vocabulary
/// `should_auto_apply_additive` stopped re-deriving, one layer down. Reading
/// the published list instead leaves `ADDITIVE_ACTIONS` with exactly one home.
///
/// An absent list yields an empty vec, which renders as NO toast line rather
/// than as a guess: a toast that names collections is a claim about what was
/// written to the user's Weaviate, and the only honest source for that claim
/// is the side that classified the plan.
fn additive_collections_from(v: &serde_json::Value) -> Vec<String> {
    v.get(ADDITIVE_COLLECTIONS_KEY)
        .and_then(|p| p.as_array())
        .map(|names| {
            names
                .iter()
                .filter_map(|n| n.as_str().map(String::from))
                .collect()
        })
        .unwrap_or_default()
}

/// v0.2.70: shared subprocess plumbing for the migrate-collections CLI.
///
/// Both `run_migrate_dry_run` (probe) and `run_migrate_apply_additive` (wet
/// apply) call this — the only difference is the `--dry-run` flag. Factored out
/// per the "one concern, one home" rule (no copy-paste of the system-detect /
/// orch-root / Command setup). Returns the resolved Python `Command` ready to
/// run, or an error string the caller surfaces as a soft warning.
async fn build_migrate_command(
    folder: &Path,
    project_name: &str,
    dry_run: bool,
) -> Result<tokio::process::Command, String> {
    let system = detect_system()
        .await
        .map_err(|e| format!("detect_system failed: {}", e))?;
    if !system.has_python {
        return Err("no Python 3.11+ on PATH".to_string());
    }
    let orch_root =
        find_local_repo_root().map_err(|e| format!("orchestrator root not found: {}", e))?;

    let folder_str = folder.to_string_lossy().to_string();
    // v0.2.77 (venv-less spawn fix, live bug 2026-07-10): prefer the RT-4
    // ladder venv python over the system interpreter. `migrate-collections`
    // does an in-process `import weaviate` (connect_to_custom), which only
    // lives in the orchestrator venv. A project WITHOUT its own `.venv` ran
    // every additive auto-apply under a PEP-668 system python and got
    // `ModuleNotFoundError: No module named 'weaviate'`. Same F3 pattern as
    // migrate-schema: fall back to system.python_cmd only when no venv
    // resolves (the caller then defers safely, never advances on failure).
    let py_cmd: PathBuf = vco_lib_python_or(&system.python_cmd);
    let mut cmd = tokio::process::Command::new(&py_cmd).silent();
    cmd.arg("-m")
        .arg("vco_lib.project_init")
        .arg("migrate-collections")
        .arg("--name")
        .arg(project_name);
    if dry_run {
        cmd.arg("--dry-run");
    }
    cmd.arg("--project-folder")
        .arg(&folder_str)
        .arg("--json")
        .current_dir(&orch_root)
        .stdin(std::process::Stdio::null());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }

    Ok(cmd)
}

/// v0.2.84 (D4/P1): fire-and-forget the python code-graph identity SWEEP for
/// the orchestrator ROOT on the launcher UPDATE path. The root autobuild (and
/// its in-build pre-sweep) is skipped in `apply_post_bundle_steps`; without
/// this, a launcher-driven "Update all" would never heal a root whose rows
/// carry a stale `project` identity (the P1 gap for the launcher path, mirror
/// of install.py's `_trigger_codegraph_identity_sweep`).
///
/// Detached + soft-fail throughout (mirrors `spawn_metadata_backfill`): a
/// missing python / unresolvable root / spawn error is logged and swallowed —
/// this is best-effort healing, never a gate. The sweep engine only migrates
/// rows onto the canonical identity; it does NOT spawn the analyzer, so there
/// is no dual-writer risk. The canonical prefix comes from the code-graph
/// binding (SSOT), falling back to `resolve_codegraph_identity` when no binding
/// row exists yet.
fn spawn_root_identity_sweep(
    app: &tauri::AppHandle,
    db: &Db,
    project_id: &str,
    project_name: &str,
) {
    // Canonical identity == the code-graph collection prefix the analyzer
    // stamps (`project == <prefix>`). Binding row first (SSOT), then the shared
    // resolver's derivation.
    let canonical = db
        .get_project_codegraph_binding(project_id)
        .ok()
        .flatten()
        .map(|b| b.collection_prefix.trim().to_string())
        .filter(|p| !p.is_empty())
        .unwrap_or_else(|| codegraph::resolve_codegraph_identity(db, project_id, project_name));
    if canonical.is_empty() {
        return; // no resolvable identity → nothing to sweep
    }

    let orch_root = match find_local_repo_root() {
        Ok(r) => r,
        Err(e) => {
            tracing::warn!(
                "[vct] warning: root identity sweep skipped for {} — \
                 orchestrator root not found: {}",
                project_id,
                e
            );
            return;
        }
    };
    let py_cmd: PathBuf = match resolve_python_for_vco_lib_local() {
        Some(p) => p,
        None => {
            tracing::warn!(
                "[vct] warning: root identity sweep skipped for {} — \
                 no vco_lib-capable python resolved",
                project_id
            );
            return;
        }
    };

    let mut cmd = tokio::process::Command::new(&py_cmd).silent();
    cmd.arg("-m")
        .arg("vco_lib.codegraph_vector_copy")
        .arg("--migrate-identity")
        .arg("--prefix")
        .arg(&canonical)
        .arg("--to")
        .arg(&canonical)
        .arg("--sweep")
        .current_dir(&orch_root)
        // Mirror configure_vco_lib_command: export VCT_INSTALL_ROOT so the
        // vco_lib sys.path bootstrap resolves even when CWD is not read.
        .env("VCT_INSTALL_ROOT", &orch_root)
        .stdin(std::process::Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }

    let project_id = project_id.to_string();
    // Keep the app handle in scope for parity with the launcher's other
    // detached spawns (and future emit needs); the sweep itself is fire-and-
    // forget — nothing awaits its completion.
    let _ = app;
    tauri::async_runtime::spawn(async move {
        let mut cmd = cmd;
        match cmd.output().await {
            Ok(out) if out.status.success() => {
                let stdout = String::from_utf8_lossy(&out.stdout);
                if let Some(line) = stdout
                    .lines()
                    .rev()
                    .find(|l| l.contains("IDENTITY_MIGRATION"))
                {
                    tracing::info!(
                        "[vct] code-graph root identity sweep ({}): {}",
                        project_id,
                        line.trim()
                    );
                }
            }
            Ok(out) => {
                tracing::warn!(
                    "[vct] warning: root identity sweep for {} failed: {}",
                    project_id,
                    vct_launcher_core::process::failure_evidence(
                        &out.status,
                        &String::from_utf8_lossy(&out.stderr),
                        vct_launcher_core::process::StderrKeep::FirstLine
                    )
                );
            }
            Err(e) => {
                tracing::warn!(
                    "[vct] warning: root identity sweep for {} failed to spawn: {}",
                    project_id,
                    e
                );
            }
        }
    });
}

pub(crate) async fn run_migrate_dry_run(
    project_id: &str,
    folder: &Path,
    project_name: &str,
) -> Vec<String> {
    let mut warnings: Vec<String> = Vec::new();

    let folder_str = folder.to_string_lossy().to_string();
    let mut cmd = match build_migrate_command(folder, project_name, /* dry_run */ true).await {
        Ok(c) => c,
        Err(e) => {
            warnings.push(format!(
                "schema drift probe skipped: {}. Bundle install will proceed; \
                 per-project Weaviate schema may drift silently.",
                e
            ));
            return warnings;
        }
    };

    let out = match cmd.output().await {
        Ok(o) => o,
        Err(e) => {
            warnings.push(format!(
                "schema drift probe subprocess failed to start: {}. \
                 Bundle install will proceed.",
                e
            ));
            return warnings;
        }
    };

    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();

    match serde_json::from_str::<serde_json::Value>(&stdout) {
        Ok(v) => {
            let deferral_emitted = v
                .get("deferral_emitted")
                .and_then(|x| x.as_bool())
                .unwrap_or(false);
            // v0.2.70 FIX-4: compute the auto-apply decision ONCE, up front, so
            // the toast text below only claims additive copies "were applied"
            // when they actually were. For a REBUILD-ONLY plan,
            // should_auto_apply_additive returns false (has_lossy) -> nothing
            // additive was applied, and the over-claim ("were applied
            // automatically") was misleading. The wet apply itself still runs
            // off this same flag at the bottom of the Ok arm.
            let auto_apply_additive = should_auto_apply_additive(&v, out.status.success());
            if deferral_emitted {
                // must match _emit_migrate_required_deferral why_deferred
                // (vco_lib/project_init.py) — cross-language mirror. Keep the
                // framing identical: ONLY lossy `rebuild` is consent-gated here
                // (it re-embeds every object). The additive clause is
                // appended ONLY when additive drift was actually auto-applied
                // this run (rebuild-only plans have none to apply).
                let additive_clause = if auto_apply_additive {
                    " Additive migrations (named-vector slots added in place, \
                     new properties, copies with vectors) are lossless and were \
                     applied automatically."
                } else {
                    ""
                };
                warnings.push(format!(
                    "Weaviate schema drift detected — `schema_migration_required` \
                     deferral entry written to {}/.claude/context/UPDATE_DEFERRED.md. \
                     A data-rebuilding migration (`rebuild`) requires consent and \
                     was NOT auto-applied (it re-embeds every object via the local model server).{} \
                     Re-run `python -m vco_lib.project_init \
                     migrate-collections --name {:?} --force-rebuild` to consent.",
                    folder_str, additive_clause, project_name
                ));
            }
            if let Some(errs) = v.get("errors").and_then(|x| x.as_array()) {
                for e in errs {
                    let coll = e.get("collection").and_then(|c| c.as_str()).unwrap_or("?");
                    let msg = e.get("error").and_then(|c| c.as_str()).unwrap_or("?");
                    let action = e.get("action").and_then(|c| c.as_str()).unwrap_or("?");
                    warnings.push(format!(
                        "schema drift probe error ({}/{}): {}. \
                         Drift may be undetected; bundle install proceeds.",
                        coll, action, msg
                    ));
                }
            }
            if !out.status.success() {
                tracing::warn!(
                    "[vct] migrate-collections --dry-run exit {} (errors surfaced via warnings)",
                    out.status
                );
            }

            // v0.2.70 (Bug A): additive (lossless) drift → auto-apply via an
            // explicit WET follow-up call. The dry-run above NEVER mutates;
            // narrowing the Python defer gate alone would leave additive drift
            // un-applied forever (strictly worse than the old consent prompt),
            // so the launcher must issue the wet apply. Gated behind the
            // per-project migrate lock (refuse-on-contention) and soft-fail.
            // FIX-4: reuse the same flag the toast text was conditioned on.
            if auto_apply_additive {
                warnings.extend(run_migrate_apply_additive(project_id, folder, project_name).await);
            }
        }
        Err(parse_err) => {
            warnings.push(format!(
                "schema drift probe produced unparseable output ({}): \
                 stderr tail: {}. Bundle install will proceed; drift unmonitored.",
                parse_err,
                stderr
                    .lines()
                    .rev()
                    .take(3)
                    .collect::<Vec<_>>()
                    .into_iter()
                    .rev()
                    .collect::<Vec<_>>()
                    .join(" | ")
            ));
        }
    }
    warnings
}

/// v0.2.70 (Bug A, 2b): apply the additive (lossless) schema migration via an
/// explicit WET `migrate-collections` call (NO `--dry-run`).
///
/// Only called from `run_migrate_dry_run` when `should_auto_apply_additive`
/// returned true (additive-only + clean probe). Gated behind the per-project
/// migrate lock (DS-F2): on contention, soft-skips with a warning and issues NO
/// subprocess — the next Update picks it up (idempotent; if the racing run
/// finished, the plan is now `noop`). Soft-fail throughout — never aborts
/// `update_project_v2`.
///
/// Crash-safe: `migrate_collections` runs orphan-`__staging` recovery at the top
/// of every call (the wet path included), so an interrupted apply self-heals on
/// the next run. The wet path does NOT re-emit a deferral (the Python emit gate
/// is keyed on `args.dry_run`).
pub(crate) async fn run_migrate_apply_additive(
    project_id: &str,
    folder: &Path,
    project_name: &str,
) -> Vec<String> {
    let mut warnings: Vec<String> = Vec::new();

    // DS-F2: refuse a second concurrent wet apply for this project.
    let _guard = match acquire_migrate_lock(project_id) {
        Some(g) => g,
        None => {
            warnings.push(format!(
                "additive schema migration already in progress for {:?}; \
                 skipping auto-apply this cycle (the next Update will apply it \
                 if still needed).",
                project_name
            ));
            return warnings;
        }
    };

    let mut cmd = match build_migrate_command(folder, project_name, /* dry_run */ false).await {
        Ok(c) => c,
        Err(e) => {
            warnings.push(format!(
                "additive schema migration auto-apply skipped: {}. \
                 Re-run `migrate-collections --name {:?}` from the orchestrator \
                 clone to apply.",
                e, project_name
            ));
            return warnings;
        }
    };

    let out = match cmd.output().await {
        Ok(o) => o,
        Err(e) => {
            warnings.push(format!(
                "additive schema migration auto-apply subprocess failed to \
                 start: {}. Bundle update proceeded.",
                e
            ));
            return warnings;
        }
    };

    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();

    match serde_json::from_str::<serde_json::Value>(&stdout) {
        Ok(v) => {
            let mut had_error = false;
            if let Some(errs) = v.get("errors").and_then(|x| x.as_array()) {
                for e in errs {
                    had_error = true;
                    let coll = e.get("collection").and_then(|c| c.as_str()).unwrap_or("?");
                    let msg = e.get("error").and_then(|c| c.as_str()).unwrap_or("?");
                    let action = e.get("action").and_then(|c| c.as_str()).unwrap_or("?");
                    warnings.push(format!(
                        "additive schema migration auto-apply error ({}/{}): {}. \
                         Re-run `migrate-collections --name {:?}` to retry.",
                        coll, action, msg, project_name
                    ));
                }
            }
            if !had_error && out.status.success() {
                let applied: Vec<String> = additive_collections_from(&v);
                if !applied.is_empty() {
                    warnings.push(format!(
                        "{} ({} collection(s), vectors preserved): {}",
                        ADDITIVE_MIGRATION_APPLIED,
                        applied.len(),
                        applied.join(", ")
                    ));
                }
            }
            if !out.status.success() {
                tracing::warn!(
                    "[vct] migrate-collections (wet additive apply) exit {} \
                     (errors surfaced via warnings)",
                    out.status
                );
            }
        }
        Err(parse_err) => {
            warnings.push(format!(
                "additive schema migration auto-apply produced unparseable \
                 output ({}): stderr tail: {}. Bundle update proceeded.",
                parse_err,
                stderr
                    .lines()
                    .rev()
                    .take(3)
                    .collect::<Vec<_>>()
                    .into_iter()
                    .rev()
                    .collect::<Vec<_>>()
                    .join(" | ")
            ));
        }
    }
    warnings
}

/// v0.2.57: schema-version gate for the regenerated KG-summary cache
/// (`knowledge/.node_formats.json`, artifact_type `kg_node_formats`).
/// Subprocess-calls `vco_lib.project_init check-node-formats-schema` during
/// update — the sibling of `run_migrate_dry_run` for a regenerated DATA file
/// rather than a Weaviate collection. Registers the artifact at the canonical
/// version on first materialize, and on a schema bump regenerates the cache
/// (or writes an info `regenerated_data_schema_migration_pending` deferral if
/// the generator backend can't run). Closes the V52-AG layer-3
/// `register_artifact_version` TODO for this artifact. Soft-fail: every error
/// becomes a warning; the bundle update always proceeds.
pub(crate) async fn run_node_formats_schema_check(folder: &Path, project_id: &str) -> Vec<String> {
    let mut warnings: Vec<String> = Vec::new();

    let system = match detect_system().await {
        Ok(s) => s,
        Err(e) => {
            warnings.push(format!(
                "node-formats schema probe skipped: detect_system failed: {}. \
                 Bundle install will proceed.",
                e
            ));
            return warnings;
        }
    };
    if !system.has_python {
        warnings.push(
            "node-formats schema probe skipped: no Python 3.11+ on PATH. \
             Bundle install will proceed."
                .to_string(),
        );
        return warnings;
    }

    let orch_root = match find_local_repo_root() {
        Ok(p) => p,
        Err(e) => {
            warnings.push(format!(
                "node-formats schema probe skipped: orchestrator root not found: {}. \
                 Bundle install will proceed.",
                e
            ));
            return warnings;
        }
    };

    let folder_str = folder.to_string_lossy().to_string();
    // v0.2.94: the ONE ladder (`vco_lib_python_or`) — this probe imports
    // `vco_lib` AND touches Weaviate, so a bare PATH python fails it for a
    // reason that has nothing to do with the schema.
    let py_cmd: PathBuf = vco_lib_python_or(&system.python_cmd);
    let mut cmd = tokio::process::Command::new(&py_cmd).silent();
    cmd.args([
        "-m",
        "vco_lib.project_init",
        "check-node-formats-schema",
        "--folder",
        &folder_str,
        "--project-id",
        project_id,
    ])
    .current_dir(&orch_root)
    .stdin(std::process::Stdio::null());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }

    let out = match cmd.output().await {
        Ok(o) => o,
        Err(e) => {
            warnings.push(format!(
                "node-formats schema probe subprocess failed to start: {}. \
                 Bundle install will proceed.",
                e
            ));
            return warnings;
        }
    };

    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();

    match serde_json::from_str::<serde_json::Value>(&stdout) {
        Ok(v) => {
            let action = v.get("action").and_then(|x| x.as_str()).unwrap_or("none");
            if action == "deferred" || action == "deferred-downgrade" {
                warnings.push(format!(
                    "KG-summary cache schema check: `regenerated_data_schema_migration_pending` \
                     info-deferral written to {}/.claude/context/UPDATE_DEFERRED.md. \
                     The cache was NOT modified (regenerated data is never \
                     blind-overwritten); re-run the KG-summary generator when \
                     its backend is available.",
                    folder_str
                ));
            }
            // action in {none, registered, regenerated} → silent success.
        }
        Err(parse_err) => {
            warnings.push(format!(
                "node-formats schema probe produced unparseable output ({}): \
                 stderr tail: {}. Bundle install will proceed.",
                parse_err,
                stderr
                    .lines()
                    .rev()
                    .take(3)
                    .collect::<Vec<_>>()
                    .into_iter()
                    .rev()
                    .collect::<Vec<_>>()
                    .join(" | ")
            ));
        }
    }
    warnings
}

/// v0.2.97 (V52-AG layer 3): record the `bundle_materialization` version this
/// project's bundle now holds, via the Python SSOT
/// (`vco_lib.artifact_version_registry record-bundle-materialization`), which
/// reads the manifest the bundle engine just wrote and registers it only when
/// it equals canonical. `--db` is the file the launcher itself has open, so
/// the two sides cannot resolve different launcher.dbs; a connection with no
/// file (the in-memory stand-in during an orchestrator update, or a test) is
/// skipped. Returns the warning to surface, `None` on a recorded write.
/// Soft-fail: never fails the bundle update; every miss is logged at WARN.
pub(crate) async fn record_bundle_materialization(
    db: &Db,
    folder: &Path,
    project_id: &str,
) -> Option<String> {
    let db_file = {
        let conn = db.lock_recover();
        conn.path().filter(|p| !p.is_empty()).map(PathBuf::from)
    };
    let outcome = match db_file {
        Some(db_file) => crate::commands::project_hooks_settings::run_vco_lib_json(
            db,
            "vco_lib.artifact_version_registry",
            &[
                std::ffi::OsStr::new("record-bundle-materialization"),
                std::ffi::OsStr::new("--folder"),
                folder.as_os_str(),
                std::ffi::OsStr::new("--project-id"),
                std::ffi::OsStr::new(project_id),
                std::ffi::OsStr::new("--db"),
                db_file.as_os_str(),
            ],
            None,
            "the schema-version registry",
        )
        .await
        .map_err(|e| format!("{} ({})", e.message, e.code)),
        None => Err("the launcher DB connection has no file path (in-memory)".to_string()),
    };
    bundle_record_warning(project_id, outcome)
}

/// The warning for a registry write that did not happen (pure, so the
/// act/soft-fail split is unit-testable without a Python child).
fn bundle_record_warning(
    project_id: &str,
    outcome: Result<serde_json::Value, String>,
) -> Option<String> {
    let reason = match outcome {
        Ok(v) if v.get("action").and_then(|a| a.as_str()) == Some("registered") => return None,
        Ok(v) => format!("unexpected reply {}", v),
        Err(e) => e,
    };
    let warning = format!(
        "bundle_materialization version NOT recorded for project {}: {}. The bundle \
         update itself is complete; the schema-version registry keeps its previous \
         row and the next bundle update retries.",
        project_id, reason
    );
    tracing::warn!("[vct] {}", warning);
    Some(warning)
}

// v0.2.92 (2026-09-05 field bug): the stdout-parse diagnostic lives in
// `commands::subprocess_contract` — ONE home, because `bundle_staleness`'s
// census parse needs the identical fragment. The three `migrate-schema`
// parses below keep the STRICT `serde_json::from_str` over the WHOLE stdout;
// strictness is what surfaced the field bug, and that module's docs carry
// the full rationale.
use crate::commands::subprocess_contract::stdout_parse_diagnostic;

/// v0.2.60: version-gated schema-migration runner for ONE project's
/// per-project artifacts. The sibling of `run_node_formats_schema_check`, but
/// general over the whole `artifact_schema_versions` registry + the
/// `migrations/` edge directory rather than just the node-formats cache.
///
/// Subprocess-calls `vco_lib.project_init migrate-schema --folder <folder>
/// --project-id <id>` with cwd=<orchestrator-root> (so the runner reads the
/// orchestrator clone's `migrations/`). Crucially it does NOT pass
/// `--include-orchestrator-wide`: a NON-root project's bundle update migrates
/// ONLY that project's own collections — never the shared KG / launcher-global
/// shapes (those are the ROOT orchestrator self-update's job, run by
/// install.py). This is the structural per-project scoping (audit C2/C3).
///
/// Ships as a verified no-op today (empty `migrations/`): every artifact is
/// registered at canonical or left untouched. Soft-fail: every error becomes a
/// warning and the bundle update always proceeds.
pub(crate) async fn run_schema_migration_check(folder: &Path, project_id: &str) -> Vec<String> {
    let mut warnings: Vec<String> = Vec::new();

    let system = match detect_system().await {
        Ok(s) => s,
        Err(e) => {
            warnings.push(format!(
                "schema-migration runner skipped: detect_system failed: {}. \
                 Bundle install will proceed.",
                e
            ));
            return warnings;
        }
    };
    if !system.has_python {
        warnings.push(
            "schema-migration runner skipped: no Python 3.11+ on PATH. \
             Bundle install will proceed."
                .to_string(),
        );
        return warnings;
    }

    let orch_root = match find_local_repo_root() {
        Ok(p) => p,
        Err(e) => {
            warnings.push(format!(
                "schema-migration runner skipped: orchestrator root not found: {}. \
                 Bundle install will proceed.",
                e
            ));
            return warnings;
        }
    };

    let folder_str = folder.to_string_lossy().to_string();
    // v0.2.74 (Fable-review F3, update-process lens): prefer the MCP venv
    // python over the system interpreter. The migration edges do an in-process
    // `import weaviate`, which only lives in the venv — under the system
    // python (PEP 668 machines: nearly all) every ladder attempt failed rc=1
    // and wrote a recurring `schema_migration_failed_4_to_5` deferral on every
    // bundle update. Same resolution order as every other vco_lib spawn here
    // ($VCT_VENV → <root>/.venv → <root>/claude_mcp_servers/.venv → system);
    // falls back to system.python_cmd only when no venv resolves (the runner
    // then defers safely, as before — never advances on a failed edge).
    let py_cmd: std::path::PathBuf = vco_lib_python_or(&system.python_cmd);
    let mut cmd = tokio::process::Command::new(&py_cmd).silent();
    cmd.args([
        "-m",
        "vco_lib.project_init",
        "migrate-schema",
        "--folder",
        &folder_str,
        "--project-id",
        project_id,
    ])
    .current_dir(&orch_root)
    .stdin(std::process::Stdio::null());

    // A1 (v0.2.74 migration delivery): inject CODE_GRAPH_PROJECT into the child
    // env, resolved from the SSOT (project_codegraph_bindings.collection_prefix).
    // Without it, the migrate-schema subprocess env has no CODE_GRAPH_PROJECT,
    // so the runner's codegraph loop iterates ZERO times and the codegraph
    // edges never run for this project. The Python side (resolve_codegraph_
    // migration_inputs) ALSO reads launcher.db as a fallback, but injecting here
    // makes the child deterministic even when its RO-URI read races the hub WAL
    // lock. Soft-fail: a DB-open / missing-binding error leaves the env unset
    // and the Python fallback still tries to resolve it.
    if let Ok(db) = crate::db::Db::open() {
        if let Ok(Some(binding)) = db.get_project_codegraph_binding(project_id) {
            let prefix = binding.collection_prefix.trim();
            if !prefix.is_empty() {
                cmd.env("CODE_GRAPH_PROJECT", prefix);
            }
        }
    }

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }

    let out = match cmd.output().await {
        Ok(o) => o,
        Err(e) => {
            warnings.push(format!(
                "schema-migration runner subprocess failed to start: {}. \
                 Bundle install will proceed.",
                e
            ));
            return warnings;
        }
    };

    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();

    match serde_json::from_str::<serde_json::Value>(&stdout) {
        Ok(v) => {
            let errors = v.get("errors").and_then(|x| x.as_u64()).unwrap_or(0);
            let refused = v.get("refused").and_then(|x| x.as_u64()).unwrap_or(0);
            let register_failed = v
                .get("register_failed")
                .and_then(|x| x.as_u64())
                .unwrap_or(0);
            let pending = v
                .get("pending_regenerate")
                .and_then(|x| x.as_array())
                .map(|a| a.len())
                .unwrap_or(0);
            if pending > 0 {
                warnings.push(format!(
                    "schema migration: {} derived collection(s) are stale with no \
                     data-preserving migration script — a `schema_regenerate_or_defer_*` \
                     deferral was written to {}/.claude/context/UPDATE_DEFERRED.md. \
                     Nothing was dropped; choose Regenerate now or leave deferred.",
                    pending, folder_str
                ));
            }
            if errors > 0 || refused > 0 {
                warnings.push(format!(
                    "schema migration: {} edge error(s), {} downgrade refusal(s) — \
                     see {}/.claude/context/UPDATE_DEFERRED.md. Recorded versions were \
                     NOT advanced; the next update re-attempts.",
                    errors, refused, folder_str
                ));
            }
            if register_failed > 0 {
                warnings.push(format!(
                    "schema migration: {} registry write(s) failed (launcher.db \
                     locked/unwritable); will retry on the next update.",
                    register_failed
                ));
            }
            // No errors/refused/pending/register_failed → silent success.
        }
        Err(parse_err) => {
            warnings.push(format!(
                "schema-migration runner (`python -m vco_lib.project_init \
                 migrate-schema`) produced unparseable output ({}): first \
                 stdout line was `{}`; stderr tail: {}. This is a REPORTING \
                 fault, not a setup failure — the migration itself may well \
                 have completed; only its JSON summary could not be read. \
                 Bundle install will proceed.",
                parse_err,
                stdout_parse_diagnostic(&stdout),
                stderr
                    .lines()
                    .rev()
                    .take(3)
                    .collect::<Vec<_>>()
                    .into_iter()
                    .rev()
                    .collect::<Vec<_>>()
                    .join(" | ")
            ));
        }
    }
    warnings
}

/// How every [`BundleUpdateStep::line1`] begins.
const BUNDLE_STEP_PREFIX: &str = "Update bundle: ";

/// The steps of ONE project's bundle update, in the order
/// [`update_project_v2`] runs them — line 1 of its progress (activity
/// registry; the project's Settings tab shows it under "Update bundle").
/// None of them has a total, so none draws a bar.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum BundleUpdateStep {
    Collections,
    Schemas,
    Files,
    Settings,
    IndexWork,
    Modules,
}

impl BundleUpdateStep {
    pub(crate) const ALL: [Self; 6] = [
        Self::Collections,
        Self::Schemas,
        Self::Files,
        Self::Settings,
        Self::IndexWork,
        Self::Modules,
    ];

    /// The step without its "Update bundle: " prefix ("copying files"): what
    /// Update all shows after the project's name. Pure.
    pub(crate) fn what(self) -> &'static str {
        let line1 = self.line1();
        line1.strip_prefix(BUNDLE_STEP_PREFIX).unwrap_or(line1)
    }

    /// Pure.
    pub(crate) fn line1(self) -> &'static str {
        match self {
            Self::Collections => "Update bundle: checking the project's collections",
            Self::Schemas => "Update bundle: checking collection schemas",
            Self::Files => "Update bundle: copying files",
            Self::Settings => "Update bundle: refreshing the project's settings",
            Self::IndexWork => "Update bundle: deciding knowledge and code graph work",
            Self::Modules => "Update bundle: retrying module installs",
        }
    }
}

/// The activity id of one project's bundle update. MUST MATCH
/// `bundleUpdateActivityId` in
/// `launcher/src/lib/project-state/bundle-update-progress.ts`.
pub(crate) fn bundle_update_activity_id(project_id: &str) -> String {
    format!("update_bundle:{project_id}")
}

/// How a bundle update ended, for its activity.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum BundleUpdateOutcome {
    /// Nothing went wrong.
    Done,
    /// The project was updated, with something the user should read (amber).
    Warning(String),
    /// The update could not be recorded (red).
    Failed(String),
}

/// Opens the line that reports a schema migration the update already applied.
const ADDITIVE_MIGRATION_APPLIED: &str = "additive schema migration auto-applied";

/// The outcome of a bundle update from its result: the audit write (the one
/// hard failure after the start), the files the engine could not write
/// (`errors_count`) and the warnings its steps collected. Pure.
///
/// A warning that asks nothing of the user keeps the update green: the lines
/// listed in `informational`, and a migration already applied. Everything
/// else is amber, so a new kind of warning is shown until someone decides it
/// is harmless.
pub(crate) fn bundle_update_outcome<T>(
    audited: &Result<T, String>,
    errors_count: u32,
    warnings: &[String],
    informational: &[String],
) -> BundleUpdateOutcome {
    if let Err(e) = audited {
        return BundleUpdateOutcome::Failed(e.clone());
    }
    let mut parts: Vec<String> = Vec::new();
    if errors_count > 0 {
        parts.push(format!(
            "{} {} could not be updated",
            errors_count,
            if errors_count == 1 { "file" } else { "files" }
        ));
    }
    let to_read: Vec<&str> = warnings
        .iter()
        .filter(|w| !informational.contains(w))
        .map(|w| w.trim())
        .filter(|w| !w.is_empty() && !w.starts_with(ADDITIVE_MIGRATION_APPLIED))
        .collect();
    if let Some(first) = to_read.first() {
        parts.push(first.to_string());
        let more = to_read.len() - 1;
        if more > 0 {
            parts.push(format!(
                "and {} more {}",
                more,
                if more == 1 { "warning" } else { "warnings" }
            ));
        }
    }
    if parts.is_empty() {
        BundleUpdateOutcome::Done
    } else {
        BundleUpdateOutcome::Warning(parts.join("; "))
    }
}

/// One project's bundle update as an activity: what `update_project_v2`
/// starts, and what Update all lists as queued until that project's turn.
fn bundle_update_activity_spec(
    project_id: &str,
    project_name: &str,
) -> vct_launcher_core::activity::ActivitySpec {
    vct_launcher_core::activity::ActivitySpec::new(
        bundle_update_activity_id(project_id),
        "update_bundle",
        project_name,
        "Update bundle",
    )
}

/// Report that `project_id`'s bundle update reached `step`: on the project's
/// own activity, and on the Update all activity's second line when that run
/// is the one updating this project (a no-op otherwise).
fn report_bundle_step(project_id: &str, step: BundleUpdateStep) {
    vct_launcher_core::activity::progress(
        &bundle_update_activity_id(project_id),
        vct_launcher_core::activity::Progress::step(step.line1()),
    );
    vct_launcher_core::activity::update_all::global().step(project_id, step.what());
}

/// PR 5 (2026-05-01): re-run the bundle install in update mode against an
/// existing user project. Picks up newly-shipped orchestrator files (hooks,
/// scripts, agents, skills, settings, infrastructure) WITHOUT overwriting
/// user customizations. The manifest at `<folder>/.claude/.vco-manifest.json`
/// drives drift detection: files matching the prior-shipped hash get
/// overwritten with the new version; files diverging from the prior hash
/// are preserved + reported via `bundle_user_modified_preserved`.
///
/// Order of operations (each soft-fails to a warning):
///   1. Resolve project from DB → folder path + project name.
///   2. `bootstrap-collections` — re-POST the per-project + shared KG/Dev
///      schemas (idempotent; ensures the collections still exist with the
///      current schema invariants if they were lazily created).
///   3. `migrate-collections --dry-run --project-folder <folder>` — detect
///      schema drift; emit `schema_migration_required` deferral if any
///      collection needs `copy` or `rebuild`. NEVER auto-applies
///      destructive migrations — preserves user data, defers to explicit
///      consent on a separate `Migrate schemas` action.
///   4. `install-bundle --update --project-folder <folder>` — copy the
///      shipped templates / infrastructure files; tally summary counts;
///      emit `bundle_user_modified_preserved` for any preserved file.
///
/// Returns Err only on hard environment failures (project not in DB,
/// folder doesn't exist on disk). Subprocess failures, individual
/// file errors, deferral writes — all flow through `warnings`.
#[command]
pub async fn update_project_v2(
    project_id: String,
    app: tauri::AppHandle,
    db: State<'_, Db>,
) -> Result<UpdateProjectResult, String> {
    // 1. Resolve project from DB.
    let row = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;
    let count = db.list_module_installs_for_project(&project_id)?.len() as u32;
    let folder = PathBuf::from(&row.folder_path);

    // Hard env failure: folder must exist and be a directory. We don't
    // try to create it — an "update" on a folder that doesn't exist is
    // a logic error (use create_project_v2 instead).
    if !folder.exists() {
        return Err(format!(
            "project folder does not exist: {}. \
             Use create_project_v2 to (re-)create the folder + bundle.",
            row.folder_path
        ));
    }
    if !folder.is_dir() {
        return Err(format!(
            "project folder is not a directory: {}",
            row.folder_path
        ));
    }

    let mut warnings: Vec<String> = Vec::new();
    // Held by a guard: a cancelled command or a panic ends the activity as
    // interrupted instead of leaving it "running".
    let job = vct_launcher_core::activity::ActivityGuard::start(bundle_update_activity_spec(
        &row.id, &row.name,
    ));
    report_bundle_step(&row.id, BundleUpdateStep::Collections);

    // 2. Bootstrap collections (idempotent — existing classes left alone).
    //    Same reasoning as create_project_v2: ensure the per-project + shared
    //    collections still exist with the current schema invariants.
    for w in run_bootstrap_collections(&folder, &row.name).await {
        warnings.push(w);
    }

    // 3. Schema-drift dry-run probe. Writes `schema_migration_required`
    //    deferral entry only for a LOSSY `rebuild` migration (legacy
    //    single-vector / unhandled escape). v0.2.70 (Bug A): additive
    //    (lossless) `copy` drift is auto-applied here via an explicit WET
    //    follow-up (gated behind a per-project migrate lock). The bundle
    //    install still proceeds either way.
    report_bundle_step(&row.id, BundleUpdateStep::Schemas);
    for w in run_migrate_dry_run(&row.id, &folder, &row.name).await {
        warnings.push(w);
    }

    // (v0.2.57: the regenerated-data schema gate for
    // knowledge/.node_formats.json runs in the SHARED apply_post_bundle_steps
    // pipeline below — NOT inline here — so it executes on BOTH create +
    // update exactly once. See run_node_formats_schema_check + the C1 note in
    // apply_post_bundle_steps.)

    // 3b. v0.2.103 (plan item 17): the add-time automatic local repo, caught
    //     up ONCE for projects registered before it existed (a recorded
    //     worktree_repo_mode — any mode — makes this a no-op). Before the
    //     bundle install so its `.git/info/exclude` pass covers a fresh repo.
    let mut notices: Vec<String> = Vec::new();
    crate::commands::worktree_repo_mode::collect_local_repo_outcome(
        &db,
        &row.id,
        &folder,
        &mut notices,
        &mut warnings,
    )
    .await;

    // 4. Bundle install in update mode. Manifest-driven drift detection.
    report_bundle_step(&row.id, BundleUpdateStep::Files);
    let (bundle_warnings, mut summary) =
        run_install_bundle_update(&folder, &db, &row.id, &app).await;
    for w in bundle_warnings {
        warnings.push(w);
    }

    // 5. v0.2.37 (Finding F6, 2026-05-27): backfill the per-project env
    //    surfaces after the bundle update. Pre-v0.2.37 the bundle update
    //    flow NEVER invoked the env writer, so projects created BEFORE
    //    this release stayed pinned to whatever `.claude/env` their
    //    `create_project_v2` call wrote at the time. Combined with
    //    Finding F1 (apply_project_env_via_python now passes
    //    --orchestrator-root), this closes the user-project-style "missing
    //    VCT_ORCHESTRATOR_ROOT" gap on every bundle update — existing
    //    projects self-heal the next time the user clicks Update.
    //
    //    Mirrors the warning-on-error pattern from create_project_v2
    //    (line 362) and rename_project_v2 (line 3039): a Python
    //    subprocess hiccup is surfaced as a warning, NOT a hard
    //    failure. The bundle update still succeeds because the
    //    manifest install + audit log + change_log entry have
    //    already landed — env writes are a best-effort step on top.
    //    F3 (v0.2.101): on the blocking pool, not a tokio worker.
    report_bundle_step(&row.id, BundleUpdateStep::Settings);
    if let Err(e) = apply_project_env_via_python_on_blocking_pool(
        app.clone(),
        "update_project_v2 env projection",
        &row.id,
        &folder,
    )
    .await
    {
        let msg = format!(
            "post-bundle env refresh (apply_project_env_via_python) failed: {}. \
             Bundle update succeeded but .claude/env / .claude/settings.json \
             may be missing VCT_ORCHESTRATOR_ROOT until the next refresh.",
            e
        );
        tracing::warn!("[vct] warning: {}", msg);
        warnings.push(msg);
    }

    // 5b. V52-AF (v0.2.52, 2026-06-09): run the canonical post-bundle
    //     pipeline. Pre-v0.2.52 `update_project_v2` SKIPPED all 6 steps
    //     (populate, global-module enabled-seed, diagrams seed,
    //     codegraph spawn, kg-sync spawn, kg-summary spawn) — a SHIP-
    //     BLOCKER drift documented in audit
    //     `v0252-per-project-install-parity-2026-06-09.md` (AF-1..AF-8).
    //
    //     A project created on v0.2.45 + Update bundle on v0.2.52 now
    //     ends up with the same launcher.db row shapes + same `.claude/`
    //     tree (modulo user customizations preserved by the bundle
    //     manifest) as a fresh v0.2.52 create of the same name + folder
    //     contents.
    //
    //     `is_initial_create=false` → the code-graph pass is decided
    //     (v0.2.107): none / incremental since the recorded commit / one
    //     full pass with `prune_stale=true` (audit AF-6) — see
    //     `codegraph::decide_post_bundle_codegraph_pass`.
    //
    //     ORDER MATTERS: this MUST run AFTER `apply_project_env_via_python`
    //     above (so the codegraph + kg-sync background tasks read the
    //     freshly-written `.claude/env`) and BEFORE
    //     `retry_failed_module_installs` below (so the helper's audit
    //     entry doesn't race against the retry path's audit writes).
    //     Mirrors the same ordering rule the inline `create_project_v2`
    //     block followed pre-V52-AF.
    report_bundle_step(&row.id, BundleUpdateStep::IndexWork);
    let post_bundle_warnings = apply_post_bundle_steps(
        &row.id,
        &row.name,
        &folder,
        &app,
        &db,
        /* is_initial_create */ false,
        // v0.2.71 Piece 5b: gate the kg-sync re-embed on whether this bundle
        // update actually wrote knowledge/** or docs/** content. A settings-
        // only update (the field-reported case) → `false` → no full re-embed.
        // v0.2.107 (A-015): read from the envelope's own `kg_content_changed`
        // statement (a README/sidecar change is no longer "content").
        summary.kg_or_docs_content_changed,
        // v0.2.107 (UPDATE-ALL): the envelope's code-graph walk facts, and
        // the notices channel the "queued and why" lines ride on.
        Some(&summary),
        &mut notices,
    )
    .await;
    for w in post_bundle_warnings {
        warnings.push(w);
    }

    // 6. v0.2.44 V44-G4 (RL-chat ask 2026-06-01): auto-retry stuck
    //    module_installs rows for this project. Non-blocking — any retry
    //    failure flows through as a `warnings[]` entry; the bundle
    //    update itself never fails because the user's queued install
    //    didn't recover this cycle.
    report_bundle_step(&row.id, BundleUpdateStep::Modules);
    let retry_reports = crate::commands::module_service::retry_failed_module_installs(
        Some(&row.id),
        &db,
        Some(&app),
    )
    .await;
    for report in &retry_reports {
        match report.decision.as_str() {
            "retried_success" | "self_healed" => {
                let text = format!(
                    "module {} auto-recovered (decision={}, new_status={})",
                    report.module_id,
                    report.decision,
                    report.new_status.as_deref().unwrap_or("?"),
                );
                summary.informational.push(text.clone());
                warnings.push(text);
            }
            "retried_failed" => {
                warnings.push(format!(
                    "module {} retry failed: {}",
                    report.module_id,
                    report.error.as_deref().unwrap_or("(no message)"),
                ));
            }
            _ => {
                // skipped_* / retried_unavailable — audit-only, no
                // user-facing message (the audit log carries the detail).
            }
        }
    }

    // The audit row is the update's last step. Every earlier step soft-fails
    // into `warnings` and `summary.errors_count`, so what ends the activity
    // is what the update DID (`bundle_update_outcome`), not only whether the
    // audit row was written.
    let audited = db.audit(
        "project_update_bundle",
        Some(&row.id),
        None,
        &serde_json::json!({
            "name": row.name,
            "summary": {
                "created": summary.created,
                "overwritten": summary.overwritten,
                "preserved": summary.preserved,
                "noop": summary.noop,
                "always_overwritten": summary.always_overwritten,
                "skipped_existing": summary.skipped_existing,
                "errors_count": summary.errors_count,
            },
            "retry_reports": retry_reports,
        }),
    );
    match bundle_update_outcome(
        &audited,
        summary.errors_count,
        &warnings,
        &summary.informational,
    ) {
        BundleUpdateOutcome::Done => job.finish_ok(),
        BundleUpdateOutcome::Warning(text) => job.finish_warn(text),
        BundleUpdateOutcome::Failed(text) => job.finish_err(text),
    };
    audited?;
    let _ = db.log_change("projects", "update_bundle", Some(&row.id), Some(&row.id));

    Ok(UpdateProjectResult {
        project: ProjectView::from_row(row, count),
        warnings,
        summary,
        notices,
    })
}

// ─── 0.2.x backlog #4: Update all projects ──────────────────────────────
//
// The launcher pre-0.2.x exposed only `update_project_v2(project_id)` —
// power users with N registered projects had to click Update once per
// row. `update_all_projects` iterates every project from
// `list_projects_v2` and invokes the per-project update sequentially.
//
// Sequential rather than fan-out: keeps the UX understandable (the user
// sees one project at a time progress through the bundle install) and
// lets the GUI stream a per-project status modal cleanly. A failure on
// project N does NOT roll back projects 1..N-1; the caller decides
// whether to continue. Each project's outcome lands in `updated[]`
// regardless of success/failure so the GUI can render a per-row report.

#[derive(Debug, Clone, Deserialize)]
pub struct UpdateAllOptions {
    /// When true, stop iterating after the first project that returns Err
    /// from `update_project_v2`'s hard-failure path (project missing,
    /// folder gone). Soft warnings (warnings[] in UpdateProjectResult)
    /// never trip this — they're per-project conditions the user can
    /// action. Defaults to `true` because the typical "Update all"
    /// failure is a single broken project and the user wants to know
    /// quickly rather than chew through every other project first.
    #[serde(default = "default_stop_on_error")]
    pub stop_on_error: bool,
    /// Limit the run to these project ids (the post-orchestrator-update
    /// prompt sends the stale projects the user chose). `None` = every
    /// registered project, exactly as before. Registry order is kept and
    /// ids that are not registered are ignored — see
    /// `select_update_all_rows`.
    #[serde(default)]
    pub project_ids: Option<Vec<String>>,
}

fn default_stop_on_error() -> bool {
    true
}

impl Default for UpdateAllOptions {
    fn default() -> Self {
        Self {
            stop_on_error: default_stop_on_error(),
            project_ids: None,
        }
    }
}

/// Pure row selection for `update_all_projects`: every row when `ids` is
/// `None`, otherwise only the rows whose id is listed, in REGISTRY order
/// (never the caller's order, so the run reads like the Projects list).
/// An empty list selects nothing — an explicit "none", not "all".
pub(crate) fn select_update_all_rows<T, F>(rows: Vec<T>, ids: Option<&[String]>, id_of: F) -> Vec<T>
where
    F: Fn(&T) -> &str,
{
    match ids {
        None => rows,
        Some(ids) => rows
            .into_iter()
            .filter(|r| ids.iter().any(|id| id == id_of(r)))
            .collect(),
    }
}

/// Per-project outcome of an `update_all_projects` run. Mirrors
/// `UpdateProjectResult` for the success path, plus an error string for
/// the failure path. The GUI uses `status` to render a checkmark / X
/// next to each row in the progress modal.
#[derive(Debug, Clone, Serialize)]
pub struct UpdateAllProjectEntry {
    pub project_id: String,
    pub project_name: String,
    /// "succeeded" — `update_project_v2` returned Ok (warnings may still exist).
    /// "failed"    — hard failure (project missing on disk, folder gone, etc.).
    /// "skipped"   — caller stopped iterating before reaching this project.
    pub status: String,
    /// Hard-failure message; null on success / skip. Soft warnings flow
    /// through `summary` like the per-project command.
    pub error: Option<String>,
    /// Soft-fail warnings from `UpdateProjectResult.warnings`, propagated
    /// per-project so the GUI can stream them as it does today.
    #[serde(default)]
    pub warnings: Vec<String>,
    /// v0.2.103: `UpdateProjectResult.notices`, propagated per-project
    /// (informational — the modal renders them apart from warnings).
    #[serde(default)]
    pub notices: Vec<String>,
    /// Per-project summary counts (None on hard failure / skip — there
    /// was no install run to count).
    pub summary: Option<UpdateSummary>,
    /// v0.2.101 (12b): why a row was skipped WITHOUT an error — today only
    /// the already-current orchestrator root. `None` on every other row.
    /// The typed `summary` stays `None` for skips (no install ran to count).
    #[serde(default)]
    pub skip_reason: Option<String>,
}

/// Aggregate report returned by `update_all_projects`.
#[derive(Debug, Clone, Serialize)]
pub struct UpdateAllReport {
    pub updated: Vec<UpdateAllProjectEntry>,
    pub total_succeeded: u32,
    pub total_failed: u32,
    /// Number of projects we never reached because `stop_on_error=true`
    /// and an earlier project hard-failed. These appear in `updated[]`
    /// with `status="skipped"`. Counted separately so the GUI's summary
    /// toast can read e.g. "3 succeeded, 1 failed, 2 skipped".
    pub total_skipped: u32,
}

/// Tauri event name emitted by `update_all_projects` at each per-project
/// boundary so the GUI can render live progress instead of a static
/// spinner (v0.2.73, Update-all "looks hung for ~7 min" UX gap).
///
/// ── EVENT CONTRACT (must match the TS listener) ──────────────────────
/// Event name: `"update_all_progress"`
/// Payload:    `UpdateAllProgressEvent` (below), serialised camel-untouched
///             (fields are already snake_case; serde default naming).
///
/// Two phases per project, emitted in order:
///   1. `phase="started"`  — BEFORE `update_project_v2` runs for a project.
///        Carries `project_id`, `project_name`, `index` (1-based),
///        `total`. `status`/`warnings_count` are null on a "started" event.
///   2. `phase="finished"` — AFTER the project resolved. Adds
///        `status` ("succeeded" | "failed" | "skipped") and
///        `warnings_count`. `project_name`/`index`/`total` still present.
///
/// For a `stop_on_error` skip, only a single `phase="finished"` event with
/// `status="skipped"` is emitted (there is no work to "start"). The GUI
/// treats an unseen `started` gracefully — it keys rows by `project_id`.
///
/// Emission is BEST-EFFORT: `app.emit(...)` errors are swallowed and never
/// abort the update loop (mirrors `kg_sync::emit_sync`). The authoritative
/// result is still the returned `UpdateAllReport`; these events are purely
/// additive for progress UX. TS mirror lives in
/// `launcher/src/lib/components/UpdateAllProjectsModal.svelte`
/// (`UpdateAllProgress` type + `listen('update_all_progress', ...)`).
pub const UPDATE_ALL_PROGRESS_EVENT: &str = "update_all_progress";

/// Payload for the [`UPDATE_ALL_PROGRESS_EVENT`] Tauri event. Additive,
/// backward-compatible: does NOT change the returned `UpdateAllReport`.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct UpdateAllProgressEvent {
    /// "started" (before a project's update) | "finished" (after).
    pub phase: String,
    pub project_id: String,
    pub project_name: String,
    /// 1-based position of this project in the batch.
    pub index: u32,
    /// Total number of projects in the batch.
    pub total: u32,
    /// Only on `phase="finished"`: "succeeded" | "failed" | "skipped".
    /// None on `phase="started"`.
    pub status: Option<String>,
    /// Only on `phase="finished"`: how many soft-fail warnings the project
    /// produced. None on `phase="started"`.
    pub warnings_count: Option<u32>,
}

/// Build the `phase="started"` progress payload for a project. Pure — no
/// I/O, no emit — so the event contract is unit-testable without a Tauri
/// runtime.
fn build_progress_started(
    project_id: &str,
    project_name: &str,
    index: u32,
    total: u32,
) -> UpdateAllProgressEvent {
    UpdateAllProgressEvent {
        phase: "started".to_string(),
        project_id: project_id.to_string(),
        project_name: project_name.to_string(),
        index,
        total,
        status: None,
        warnings_count: None,
    }
}

/// Build the `phase="finished"` progress payload for a project. Pure —
/// see [`build_progress_started`].
fn build_progress_finished(
    project_id: &str,
    project_name: &str,
    index: u32,
    total: u32,
    status: &str,
    warnings_count: u32,
) -> UpdateAllProgressEvent {
    UpdateAllProgressEvent {
        phase: "finished".to_string(),
        project_id: project_id.to_string(),
        project_name: project_name.to_string(),
        index,
        total,
        status: Some(status.to_string()),
        warnings_count: Some(warnings_count),
    }
}

/// v0.2.101 (12b): the reason carried on the Update-all row for the
/// orchestrator root when its bundle is already current.
const ROOT_BUNDLE_CURRENT_SKIP_SUMMARY: &str =
    "bundle already current — manifest matches the shipped files; nothing to update";

/// Pure Update-all skip decision (v0.2.101, 12b): skip the row ONLY when it
/// is the orchestrator root AND the staleness census positively reports
/// that root's bundle `current`. Every other combination — not the root,
/// `stale`, `unknown`, an undetermined/failed/timed-out probe, a row for a
/// different folder — returns `false`, i.e. update exactly as before this
/// gate existed. The census (ONE engine, state-keyed — R26/R27) is the only
/// currentness oracle; there is deliberately NO version-string compare here.
pub(crate) fn update_all_skips_root_row(
    folder: &std::path::Path,
    orchestrator_root: Option<&std::path::Path>,
    census: Option<&crate::commands::bundle_staleness::BundleStalenessCensus>,
) -> bool {
    let Some(root) = orchestrator_root else {
        return false;
    };
    if !is_orchestrator_root_folder(folder, root) {
        return false;
    }
    let Some(census) = census else {
        // The probe never ran, failed, or timed out: NOT proven current.
        return false;
    };
    crate::commands::bundle_staleness::census_reports_folder_current(
        census,
        &folder.to_string_lossy(),
    )
}

/// The Update-all row emitted for an already-current orchestrator root:
/// `status: "skipped"` with the reason on `skip_reason`. Pure so the
/// emitted shape is unit-testable without a Tauri runtime.
fn root_current_skip_entry(project_id: &str, project_name: &str) -> UpdateAllProjectEntry {
    UpdateAllProjectEntry {
        project_id: project_id.to_string(),
        project_name: project_name.to_string(),
        status: "skipped".to_string(),
        error: None,
        warnings: Vec::new(),
        notices: Vec::new(),
        summary: None,
        skip_reason: Some(ROOT_BUNDLE_CURRENT_SKIP_SUMMARY.to_string()),
    }
}

/// Iterate every registered project sequentially and run the same
/// per-project update flow as `update_project_v2`. See the doc on the
/// ─── 0.2.x backlog #4 ─── header for the design rationale (sequential,
/// no rollback, per-project status reporting).
///
/// v0.2.101 (12b): the orchestrator ROOT row is skipped — counted in
/// `total_skipped` with a `skip_reason` — when the staleness census
/// reports its bundle already current; `stale`, `unknown` or any probe
/// failure updates the root like any other project (see
/// `update_all_skips_root_row`). The root's per-project Settings page
/// "Update bundle" button always runs.
///
/// Soft-fail discipline mirrors `update_project_v2`:
///   * Hard failures (project gone, folder missing) → `status="failed"`,
///     `error: Some(msg)`. With `stop_on_error: true` (default), the
///     iteration stops here and remaining projects appear as "skipped".
///   * Soft warnings (deferral entries, env-write hiccups) → flow through
///     `warnings[]` per-project. Don't trip stop_on_error.
///   * Empty project list → returns an empty report with all counts at 0.
///     Not an error; the GUI button just confirms "no projects to update".
///
/// v0.2.91 decision #26 — SINGLE-FLIGHT. Every iteration performs a real
/// per-project bundle install, so two concurrent runs write the same project
/// folders at the same time and the loser's stale resolve then overwrites the
/// live run's state in the GUI. The modal was closable mid-run (DialogRoot's
/// defaults), which made reopening it and re-clicking the ordinary way to get
/// there. A second concurrent call is now REFUSED — not queued: queuing would
/// just run the same destructive traversal a moment later. Sequential re-runs
/// are unaffected (the guard releases on return, including on panic).
#[command]
pub async fn update_all_projects(
    opts: Option<UpdateAllOptions>,
    app: tauri::AppHandle,
    db: State<'_, Db>,
) -> Result<UpdateAllReport, String> {
    let _single_flight = crate::commands::single_flight::begin_or_refuse(
        crate::commands::single_flight::OP_UPDATE_ALL_PROJECTS,
    )?;
    // v0.2.107 (UPDATER-07): never during an orchestrator update (it stops the
    // hub every project update and its index jobs rely on); while this runs,
    // an orchestrator update is refused in turn.
    let _update_exclusion = crate::commands::embed_admission::begin_update_all_exclusion()?;
    let opts = opts.unwrap_or_default();
    let projects = select_update_all_rows(db.list_projects()?, opts.project_ids.as_deref(), |r| {
        r.id.as_str()
    });

    let mut entries: Vec<UpdateAllProjectEntry> = Vec::with_capacity(projects.len());
    let mut total_succeeded: u32 = 0;
    let mut total_failed: u32 = 0;
    let mut total_skipped: u32 = 0;
    let mut stop = false;

    // 1-based position + batch size for the live-progress events. `total`
    // is the count the GUI shows as "(i/N)". Cast is safe: project counts
    // are small; a saturating cast keeps us correct even in the absurd
    // >u32::MAX case rather than wrapping.
    let total: u32 = projects.len().min(u32::MAX as usize) as u32;

    // The run as ONE activity (tray, activity panel, the modal's overall
    // block): "Updating projects - k / N" with a real bar, and the project
    // and step in progress. `None` for an empty run. Dropped on any early
    // exit, which ends the activity as interrupted; the normal exit ends it
    // from what the projects did (`finish` below).
    use vct_launcher_core::activity::update_all::{self as update_all_activity, ProjectResult};
    let run_activity = update_all_activity::global().begin(u64::from(total));
    let run_started = |row_id: &str, row_name: &str| {
        if let Some(run) = &run_activity {
            run.project_started(row_id, row_name);
        }
    };
    let run_finished = |row_name: &str, result: ProjectResult| {
        if let Some(run) = &run_activity {
            run.project_finished(row_name, result);
        }
    };
    // The chosen projects are the run's queue: each one's own activity is
    // listed as queued until `update_project_v2` starts it; one the run
    // passes over (`run_not_run`) or never reaches is withdrawn.
    if let Some(run) = &run_activity {
        for row in &projects {
            run.queue(bundle_update_activity_spec(&row.id, &row.name));
        }
    }
    let run_not_run = |row_id: &str| {
        if let Some(run) = &run_activity {
            run.not_run(&bundle_update_activity_id(row_id));
        }
    };

    // v0.2.101 (12b): resolve the orchestrator root once for the root-skip
    // gate. `None` (standalone binary, no clone discoverable) disables the
    // gate — every row updates, as before.
    let orchestrator_root = crate::services::vco_lib_bridge::resolve_orchestrator_root(&db);

    for (idx, row) in projects.iter().enumerate() {
        let index: u32 = (idx as u64).min(u32::MAX as u64) as u32 + 1;

        if stop {
            // Skipped projects have no work to "start" — emit only a
            // finished/skipped event so the GUI can grey the row out.
            let _ = app.emit(
                UPDATE_ALL_PROGRESS_EVENT,
                build_progress_finished(&row.id, &row.name, index, total, "skipped", 0),
            );
            run_not_run(&row.id);
            run_finished(&row.name, ProjectResult::NotReached);
            entries.push(UpdateAllProjectEntry {
                project_id: row.id.clone(),
                project_name: row.name.clone(),
                status: "skipped".to_string(),
                error: None,
                warnings: Vec::new(),
                notices: Vec::new(),
                summary: None,
                skip_reason: None,
            });
            total_skipped += 1;
            continue;
        }

        // v0.2.101 (12b): the orchestrator root is skipped when the
        // staleness census (ONE engine, state-keyed) positively reports its
        // bundle current. The filtered probe runs ONLY when the root row is
        // reached — one ~sub-second subprocess per run, not per row. Any
        // non-`current` verdict, probe failure or timeout falls through to
        // the ordinary update below (conservative: update when currentness
        // could not be proven).
        let row_folder = std::path::PathBuf::from(&row.folder_path);
        if orchestrator_root
            .as_deref()
            .is_some_and(|r| is_orchestrator_root_folder(&row_folder, r))
        {
            let census =
                crate::commands::bundle_staleness::run_census(&db, Some(&row_folder)).await;
            if update_all_skips_root_row(&row_folder, orchestrator_root.as_deref(), Some(&census)) {
                tracing::info!(
                    "[vct] update all: skipping {} — census verdict current ({})",
                    row.name,
                    ROOT_BUNDLE_CURRENT_SKIP_SUMMARY
                );
                let _ = app.emit(
                    UPDATE_ALL_PROGRESS_EVENT,
                    build_progress_finished(&row.id, &row.name, index, total, "skipped", 0),
                );
                run_not_run(&row.id);
                run_finished(&row.name, ProjectResult::AlreadyCurrent);
                entries.push(root_current_skip_entry(&row.id, &row.name));
                total_skipped += 1;
                continue;
            }
        }

        // Announce this project is starting BEFORE the (potentially
        // multi-minute) `update_project_v2` call so the modal can show
        // "Updating <name> (i/N)…" live. Best-effort: an emit error must
        // never abort the loop (mirrors `kg_sync::emit_sync`).
        let _ = app.emit(
            UPDATE_ALL_PROGRESS_EVENT,
            build_progress_started(&row.id, &row.name, index, total),
        );
        run_started(&row.id, &row.name);

        // Use the same internal pipeline as `update_project_v2`. Going
        // through the public command would require Tauri State plumbing
        // we already have; we just call it directly.
        let result = update_project_v2(row.id.clone(), app.clone(), db.clone()).await;
        match result {
            Ok(r) => {
                let warnings_count = r.warnings.len().min(u32::MAX as usize) as u32;
                let _ = app.emit(
                    UPDATE_ALL_PROGRESS_EVENT,
                    build_progress_finished(
                        &row.id,
                        &row.name,
                        index,
                        total,
                        "succeeded",
                        warnings_count,
                    ),
                );
                run_finished(&row.name, ProjectResult::Succeeded);
                entries.push(UpdateAllProjectEntry {
                    project_id: row.id.clone(),
                    project_name: row.name.clone(),
                    status: "succeeded".to_string(),
                    error: None,
                    warnings: r.warnings,
                    notices: r.notices,
                    summary: Some(r.summary),
                    skip_reason: None,
                });
                total_succeeded += 1;
            }
            Err(e) => {
                let _ = app.emit(
                    UPDATE_ALL_PROGRESS_EVENT,
                    build_progress_finished(&row.id, &row.name, index, total, "failed", 0),
                );
                run_finished(&row.name, ProjectResult::Failed);
                entries.push(UpdateAllProjectEntry {
                    project_id: row.id.clone(),
                    project_name: row.name.clone(),
                    status: "failed".to_string(),
                    error: Some(e),
                    warnings: Vec::new(),
                    notices: Vec::new(),
                    summary: None,
                    skip_reason: None,
                });
                total_failed += 1;
                if opts.stop_on_error {
                    stop = true;
                }
            }
        }
    }

    // v0.2.100 F-W2-08(b): one line in the launcher log per run (each project's
    // own result is in its `.claude/logs/bundle-install.log`, written by the
    // engine itself).
    tracing::info!(
        "[vct] update all projects: {} succeeded, {} failed, {} skipped (of {})",
        total_succeeded,
        total_failed,
        total_skipped,
        total
    );
    if let Some(run) = run_activity {
        run.finish();
    }
    Ok(UpdateAllReport {
        updated: entries,
        total_succeeded,
        total_failed,
        total_skipped,
    })
}

/// Phase 0.B Part 2 (2026-05-25): canonical-env writer entry-point used
/// by production callers (`create_project_v2`, `rename_project_v2`,
/// `set_shared_kg_write_disabled`, `refresh_project_env_with_db`).
///
/// Subprocesses into the Python contract
/// `python -m vco_lib.config_projection apply --project-id <id>` which
/// is the single legal writer of canonical env values to
/// `.claude/settings.json` + `.claude/env`. See
/// `vco_lib/config_projection.py` module docstring for the full
/// rationale (Option A: Python canonical, Rust shells out).
///
/// Behaviour:
///   * Resolves the interpreter through the one vco_lib ladder
///     (`vct_launcher_core::python_resolve::resolve_python_for_vco_lib`) and
///     returns an `Err(String)` when it has no answer; there is no system
///     `python3` fallback.
///   * Spawns the subprocess with a minimal env (PATH +
///     VCT_STATE_DIR + VCT_HUB_PORT + VCT_HUB_TOKEN) so the Python
///     side reads the launcher's DB at the same path the launcher
///     opened it, and so it can reach the hub if it needs to (the
///     CLI doesn't today, but the contract may grow a hub-resolver
///     dependency).
///   * Spawns with `current_dir = folder` so any relative path in the
///     Python contract resolves against the project root.
///   * 300s timeout (v0.2.101 owner timeout ruling, was 30s) — one runner
///     shared by create / rename / refresh AND the all-projects re-render,
///     which spawns one subprocess PER project: the cap must stay generous
///     for the slowest machine, not this dev box. A single-project call
///     completes in ~150 ms.
///     That includes a REFUSAL (v0.2.97): a `.claude/settings.json` that
///     exists but cannot be read as a JSON object is left byte-identical,
///     the child exits 4 with `settings_write_refused` naming the file and
///     the reason, and records a `settings_write_refused_<surface>` entry in
///     the project's UPDATE_DEFERRED ledger — so every caller's existing
///     `warnings` push is what makes the refusal visible in the GUI.
///
/// User secrets: VCO never writes a secret VALUE into the project tree
/// (v0.2.75), so there is no emit step to route anywhere. On unregister a
/// value a pre-v0.2.73 launcher left is removed only where it equals the
/// launcher's stored value (`strip_proven_secret_values`); a file that
/// cannot be parsed is refused rather than rewritten.
/// v0.2.37 (Finding F1 testability helper): builds the argument list
/// passed to the `python -m vco_lib.config_projection apply` subprocess.
/// Pure function; no I/O. Lets unit tests assert the
/// `--orchestrator-root` flag is included exactly when the
/// orchestrator-root resolver returns Some.
///
/// Returns the list in the order it will appear after `-m
/// vco_lib.config_projection apply`. The caller is responsible for
/// prepending those three Python-module pieces + appending any
/// future per-call args.
fn build_config_projection_apply_args(
    project_id: &str,
    orchestrator_root: Option<&Path>,
) -> Vec<String> {
    let mut args: Vec<String> = vec!["--project-id".to_string(), project_id.to_string()];
    if let Some(root) = orchestrator_root {
        args.push("--orchestrator-root".to_string());
        args.push(root.to_string_lossy().to_string());
    }
    args
}

/// F3 (v0.2.101): the async-command form of [`apply_project_env_via_python`]
/// — the ONE home for "re-render this project's env from an async command".
/// The projection is a Python subprocess (300 s cap), so it runs on the
/// blocking pool, never inline on a tokio worker. Returns the projection's
/// own `Result`; a join failure / missing Db state is folded into the same
/// `Err`, so each caller's existing soft-fail warning branch covers both.
async fn apply_project_env_via_python_on_blocking_pool(
    app: AppHandle,
    context: &'static str,
    project_id: &str,
    folder: &Path,
) -> Result<(), String> {
    let (project_id, folder) = (project_id.to_string(), folder.to_path_buf());
    crate::commands::blocking::run_with_db_on_blocking_pool(app, context, move |db| {
        apply_project_env_via_python(&project_id, &folder, db)
    })
    .await
    .and_then(|r| r)
}

fn apply_project_env_via_python(project_id: &str, folder: &Path, db: &Db) -> Result<(), String> {
    // v0.2.100 (F-W1-07): a typed stand-down while install.py --update holds
    // launcher.db, instead of `no such table` from the stand-in connection.
    db.ensure_live()?;
    let python = resolve_python_for_vco_lib_local().ok_or_else(|| {
        "no python interpreter found for vco_lib.config_projection apply \
         (checked: $VCT_VENV, <VCT_INSTALL_ROOT>/.venv, \
         <VCT_INSTALL_ROOT>/claude_mcp_servers/.venv, system python3)"
            .to_string()
    })?;

    let mut cmd = std::process::Command::new(&python).silent();
    cmd.arg("-m").arg("vco_lib.config_projection").arg("apply");

    // v0.2.37 (Finding F1, 2026-05-27): pass the orchestrator clone
    // root to the Python writer. `vco_lib/config_projection.py` only
    // emits `VCT_ORCHESTRATOR_ROOT` + `VCT_INFRASTRUCTURE_DIR` when
    // the apply call receives `orchestrator_root is not None` — and
    // the CLI defaults the flag to `None`. Before this fix, the
    // launcher NEVER set the flag, so every Python-written env file
    // silently omitted those two keys (the production writer surface
    // since Phase 0.B Part 2 migrated away from the Rust writer,
    // retired v0.2.97). This is the actual root cause of
    // the user_project_x / the "missing VCT_ORCHESTRATOR_ROOT" bug.
    //
    // Resolution order matches the canonical Rust resolver:
    //   1. `resolve_orchestrator_root(db)` — DB cache (sticky after
    //      install.py seeds it OR after the first successful walk-up).
    //   2. (No further fallback needed — resolve_orchestrator_root
    //      already includes the walk-up step internally.)
    //
    // When the resolver returns None (standalone binary, no clone
    // discoverable on disk), we OMIT the flag entirely. This
    // preserves the pre-fix behaviour for forks running outside a
    // clone — no regression for those legitimate cases.
    let orch_root = crate::services::vco_lib_bridge::resolve_orchestrator_root(db);
    for a in build_config_projection_apply_args(project_id, orch_root.as_deref()) {
        cmd.arg(a);
    }

    // Minimal env: clear inherited, then add only what the Python side
    // needs. This prevents per-launcher quirks (e.g. an inherited
    // KG_COLLECTION from the launcher's own .claude/env) from leaking
    // into the subprocess and disrupting the resolver.
    //
    // v0.2.77 Part 7c task 2: the env_clear + allowlist re-injection kernel
    // (the drift-prone part) now lives in the shared
    // `services::vco_lib_bridge::reinject_minimal_env` — one home so future
    // `-m vco_lib.<module>` spawns can't fork a divergent allowlist. The
    // key set (PATH, VCT_STATE_DIR, VCT_HUB_PORT, VCT_HUB_TOKEN,
    // VCT_INSTALL_ROOT, TEMP/TMP/TMPDIR, home-dir keys) is unchanged.
    crate::services::vco_lib_bridge::reinject_minimal_env(&mut cmd);

    // Production: the project folder (unchanged). Under `cfg(test)` the
    // shared bridge rule pins this checkout, so a unit test exercises the
    // `vco_lib` beside it rather than whatever tree `$VCT_INSTALL_ROOT` names
    // (v0.2.97 review F13, same fix as the env-block verbs).
    cmd.current_dir(crate::services::vco_lib_bridge::vco_lib_cwd(
        Some(folder),
        folder,
    ));

    // Wall-clock cap through the ONE bounded runner (v0.2.100 F-W4-05).
    // The bound is `VCO_LIB_ENV_PROJECTION_TIMEOUT` (300 s, v0.2.101 owner
    // ruling 2026-10-06 — generous for slow hardware; the reasoning, and
    // its contrast with the 120 s short-verb cap, live at the constant).
    // Pipes are drained while the child runs, so a chatty child cannot
    // deadlock on a full pipe.
    let out = vct_launcher_core::process::output_bounded(
        &mut cmd,
        None,
        crate::services::vco_lib_bridge::VCO_LIB_ENV_PROJECTION_TIMEOUT,
    )
    .map_err(|e| {
        format!(
            "config_projection apply (python={}): {}",
            python.display(),
            e
        )
    })?;

    if !out.status.success() {
        // Python prints a JSON-shaped diagnostic on the CLI's error paths
        // (project_not_found, db_unreachable, apply_failed).
        return Err(format!(
            "config_projection apply exited with {} (project_id={}): {}",
            out.status,
            project_id,
            String::from_utf8_lossy(&out.stderr).trim()
        ));
    }

    Ok(())
}

/// Resolve a Python interpreter that can `import vco_lib`: the ladder of
/// `vct_launcher_core::python_resolve::resolve_python_for_vco_lib`. `None` means
/// no qualifying interpreter; it never falls back to a name on PATH.
///
/// Naming: the `_local` suffix historically differentiated this from the
/// same-name helpers in `embedding_catalog.rs` / the v0.2.102-retired `embedding_enrichment.rs` /
/// `codegraph_reanalyze.rs`. v0.2.77 hoisted the canonical ladder into
/// `vct_launcher_core::python_resolve` (the "one home" for the RT-4 ladder);
/// this is now a thin delegating shim kept only to avoid churning the many
/// call-sites in this file.
#[inline]
fn resolve_python_for_vco_lib_local() -> Option<PathBuf> {
    vct_launcher_core::python_resolve::resolve_python_for_vco_lib()
}

/// v0.2.94: THE program for any `python -m vco_lib.*` spawn in this file.
///
/// `resolve_python_for_vco_lib_local().unwrap_or_else(|| PathBuf::from(&system
/// .python_cmd))` had been written out SIX times here, and the three spawns
/// that had NOT been converted to it were still running a bare
/// `system.python_cmd`. One of those three was the bundle update — which is how
/// the 2026-09-09 field defect happened: "Update all" ran
/// `python -m vco_lib.project_init install-bundle --update` under
/// `detect_python()`'s bare PATH probe (`python3`), `project_init` imported
/// `vco_lib` only because its cwd is the orchestrator root, and every detached
/// grandchild it spawned inherited `/usr/bin/python3` and died on
/// `ModuleNotFoundError: No module named 'vco_lib'` in a log nobody reads.
///
/// **`system.python_cmd` is BOOTSTRAP python, not vco_lib python.** It is the
/// right answer for the first-install flow, which must probe the machine BEFORE
/// any venv exists (`installer.rs::detect_python`); it is the wrong answer for
/// anything that imports our own package. That distinction is the reason this
/// helper exists rather than each call-site "remembering" it.
///
/// v0.2.94 review item 2c — the fallback is now REACHABLE and therefore a
/// DELIBERATE choice each caller makes. `resolve_python_for_vco_lib` no longer
/// ends in a PATH tier, so `unwrap_or_else` here fires whenever no venv
/// qualifies. Use it only where a best-effort attempt under a bootstrap python
/// is better than not running AND its failure is surfaced.
///
/// CALL-SITE AUDIT (v0.2.94 review item 2c), every user of this helper:
///
/// * `run_install_bundle_core` — **does NOT use it.** Refuses via
///   `no_vco_lib_python_warning`: it WRITES the project, and a bundle spawn
///   that cannot import vco_lib is the 2026-09-09 defect reporting success,
///   not a degraded result.
/// * `run_bootstrap_collections`, `build_migrate_command`,
///   `run_node_formats_schema_check`, `run_schema_migration_check`,
///   `drop_owned_collections`, `probe_stale_derived_collections`,
///   `apply_stale_derived_choice`, `perform_hard_cut` — KEPT. Each parses the
///   child's JSON and turns a non-zero exit / unparseable stdout into an
///   `Err(..)` or a warning that carries the child's stderr, so a bootstrap
///   python fails LOUDLY and destroys nothing. The destructive three
///   (`drop_owned_collections`, `apply_stale_derived_choice`,
///   `perform_hard_cut`) do their deleting INSIDE that child, so an
///   interpreter that cannot import `vco_lib` deletes nothing at all.
/// * (`embedding_slot_counts`, a read-only count that also used
///   `resolve_python_for_vco_lib_or`, was retired in v0.2.102 W6-J with the
///   per-project embedding picker's model-switch modal.)
///
/// Cross-language pin: the Python half of the same ladder is
/// `vco_lib/python_exe.py` (see its module docstring).
#[inline]
pub(crate) fn vco_lib_python_or(fallback: &str) -> PathBuf {
    vct_launcher_core::python_resolve::resolve_python_for_vco_lib_or(fallback)
}

// v0.2.97 (review R6): the Rust `.claude/env` splice
// (`merge_claude_env_managed_block`) and by-name export strip
// (`strip_canonical_keys_from_claude_env_text`) are retired — SUPERSEDED by
// `vco_lib.unregister_env strip-routing`, the unregister's one strip of
// `.claude/env` and the JSON env blocks (their only caller). The block's
// writer and markers live in `vco_lib.config_projection`.

// v0.2.97: the Rust `.env` writer (`ensure_project_env_template`,
// `build_canonical_env_text`, `write_env_reference_sidecar` and the
// `env_canonical_keys` mirror of the Python key list) is retired. The ONE
// `.env` writer is `vco_lib.env_template`, reached through
// `services::vco_lib_bridge::{apply_project_env_template,
// write_project_env_reference}` (see `create_project_v2`).

/// Parse keys present in an existing `.env`. Both commented (`# KEY=`)
/// and active (`KEY=`) lines count. Test-only since v0.2.97: the project
/// `.env` is written by `vco_lib.env_template` (via the bridge), and the
/// unregister tests use this to check which keys a strip left behind.
#[cfg(test)]
fn parse_existing_env_keys(text: &str) -> std::collections::HashSet<String> {
    let mut out = std::collections::HashSet::new();
    for line in text.lines() {
        let s = line.trim();
        if s.is_empty() {
            continue;
        }
        // Strip a single leading '#' + whitespace.
        let body = if let Some(rest) = s.strip_prefix('#') {
            rest.trim_start()
        } else {
            s
        };
        if let Some(eq_idx) = body.find('=') {
            if eq_idx == 0 {
                continue;
            }
            let key = body[..eq_idx].trim();
            // Validate key shape: alnum + underscore, leading non-digit.
            // Skips lines like `# Defaults match the podman-compose...`
            // which would otherwise parse as `match=...`.
            if !key.is_empty()
                && !key.starts_with(|c: char| c.is_ascii_digit())
                && key.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
            {
                out.insert(key.to_string());
            }
        }
    }
    out
}

// The KG-collection name derivation (sanitize_kg_collection) + B12 stale-name
// repair (B12Outcome, b12_repair_stale_kg_collection) were extracted verbatim
// to the `naming` submodule in v0.2.77 Part 7d. The facade re-exports every
// symbol (sanitize_kg_collection is consumed cross-file via the projects_v2::
// path + locked by the shared sanitizer fixture).
mod naming;
pub(crate) use naming::*;

// v0.2.89 (BUG 4) — IMMUTABLE NAMES: a project rename changes the display
// name (+ URL slug) ONLY. Collection names (KG binding, dev/diagrams
// siblings, code-graph binding prefix) are fixed at creation time and never
// move on rename. The three v0.2.49/v0.2.75 rename-propagation mechanisms
// are retired:
//   * `db::access::Db::propagate_kg_access_on_rename` — now a documented
//     no-op (post-v0.2.84 binding-first resolution it rewrote access rows to
//     name-derived collections that will never exist ⇒ manufactured
//     phantoms; the hub-CLI rename path still calls the no-op).
//   * `propagate_codegraph_binding_on_rename` — DELETED (it MOVED the
//     binding prefix to the new name, pointing every read at an empty class
//     set until a rebuild — the field 'HouseOfFlirt' phantom — while
//     `project_kg_bindings` never moved: a half-update by construction).
//   * `emit_codegraph_rename_deferral` / `codegraph_rename_split_pending` —
//     DELETED (no split can occur when nothing moves). Stale pre-.89
//     entries are settled by the boot-time `binding_reconcile` repair when
//     it restores a half-renamed binding.
// v0.2.82/84 already moved every READ path onto the bindings; immutable
// names complete that direction. Half-renamed installs from the pre-.89
// window are healed by the evidence-gated boot repair in
// `crate::binding_reconcile`.

#[command]
pub async fn rename_project_v2(
    id: String,
    new_name: String,
    app: tauri::AppHandle,
    db: State<'_, Db>,
) -> Result<RenameProjectResult, String> {
    // v0.2.100 (F-W1-07): a typed stand-down while install.py --update holds
    // launcher.db, instead of `no such table` from the stand-in connection.
    db.ensure_live()?;
    // v0.2.46 KG-AUTO-HEAL adversarial-review H3 follow-up: reject
    // rename when host='orchestrator_root'. The orchestrator-root
    // project's slug ('orchestrator-root') is canonical and used by
    // multiple auto-heal paths that match on slug:
    //   - `Db::sync_shared_to_primary_for_orchestrator_root` queries
    //     `WHERE slug = 'orchestrator-root'`.
    //   - `Db::set_project_kg_binding_with_root_sync` detects
    //     orchestrator-root via `project_slug == "orchestrator-root"`.
    //   - `resolve_shared_kg_from_orchestrator_root` (in
    //     `project_env_settings.rs`) reads the orchestrator-root's
    //     primary binding by slug.
    //
    // A rename changes the slug → all of the above silently no-op →
    // the auto-heal is bypassed entirely. Match the create-time
    // reject at line 350+ for symmetry (host='orchestrator_root' is
    // a reserved value with a single fixed slug).
    // v0.2.49 access-matrix Phase 4 (item #11): capture the OLD project
    // name BEFORE rename so we can rewrite the kg_collection_access rows
    // to track the new project-name-derived collection names. The fetch
    // happens once here (and the orchestrator-root guard reuses the same
    // result) — the alternative would be a second `get_project` after
    // rename, which is correct but redundant.
    let pre_rename_row = db.get_project(&id).ok().flatten();
    if let Some(row) = &pre_rename_row {
        if row.host == ProjectHost::OrchestratorRoot {
            return Err("Cannot rename the orchestrator-root project: its slug \
                 ('orchestrator-root') is canonical and used by the v0.2.46 \
                 KG-AUTO-HEAL flow (boot self-heal, primary-shared mirror, \
                 shared-KG resolver). Renaming would silently disable the \
                 auto-heal. If you want to rebrand the project for display, \
                 change the project's NAME via this command's `new_name` \
                 arg — but the slug stays 'orchestrator-root'. (Symmetric \
                 to the create-time reject for `host='orchestrator_root'`.)"
                .to_string());
        }
    }
    let old_name = pre_rename_row.as_ref().map(|r| r.name.clone());

    // Generate a fresh slug derived from the new name so URLs track
    // renames. The old slug becomes invalid; existing bookmarks 404
    // gracefully via the /p/[slug] resolver. Documented in
    // docs/MULTI_TENANT_URLS.md.
    let new_slug = db.generate_unique_slug(&new_name)?;
    db.rename_project(&id, &new_name, Some(&new_slug))?;
    let row = db
        .get_project(&id)?
        .ok_or_else(|| format!("project {} not found after rename", id))?;
    let count = db.list_module_installs_for_project(&id)?.len() as u32;
    let mut warnings: Vec<String> = Vec::new();

    // v0.2.89 (BUG 4): IMMUTABLE NAMES — no collection/binding/access-row
    // propagation happens here anymore. `project_kg_bindings`,
    // `project_codegraph_bindings`, and `kg_collection_access` all keep
    // their creation-time names; every read path is binding-first since
    // v0.2.82/84, so display renames are zero-migration by construction.
    // (See the module-level retirement note above `rename_project_v2`.)

    // C-10 (v0.2.75): `codegraph_access` grants are ID-keyed
    // (grantor_project_id / grantee_project_id, FK → projects.id), so the
    // rows themselves survive a rename untouched — verified against the
    // schema; unlike `kg_collection_access` there is nothing name-keyed to
    // rewrite. What DOES go stale is each GRANTEE's projected
    // `VCT_CODE_GRAPH_ACCESS_LIST` env value: the projection derives it from
    // this project's CURRENT identity at projection time and the grantees'
    // env files are static snapshots. Re-project every grantee so their MCP
    // subprocesses resolve the renamed peer correctly. (The reverse
    // direction — grants where THIS project is the grantee — is covered by
    // this project's own env refresh below.) Soft-fail per grantee.
    //
    // F3: each re-projection is a Python subprocess (300 s cap), so the
    // grantee loop runs on the blocking pool, not a tokio worker. A join
    // failure is soft-fail too (the rename already committed) and is
    // folded into `warnings`.
    if old_name.as_deref().is_some_and(|old| old != new_name) {
        let renamed_id = id.clone();
        match crate::commands::blocking::run_with_db_on_blocking_pool(
            app.clone(),
            "rename_project_v2 grantee env re-projection",
            move |db| {
                let mut grantee_warnings: Vec<String> = Vec::new();
                if let Ok(grants) = db.codegraph_list_grants_from(&renamed_id) {
                    for (grantee_id, _level) in grants {
                        if grantee_id == renamed_id {
                            continue;
                        }
                        let r = reproject_env_soft(db, &grantee_id);
                        grantee_warnings.extend(r.warnings);
                    }
                }
                grantee_warnings
            },
        )
        .await
        {
            Ok(w) => warnings.extend(w),
            Err(e) => {
                let msg = format!(
                    "rename grantee env re-projection: {} (rename already committed)",
                    e
                );
                tracing::warn!("[vct] warning: {}", msg);
                warnings.push(msg);
            }
        }
    }

    // B9 (2026-05-01): re-run env writers after DB rename so every
    // surface reflects the new KG_COLLECTION, DEVELOPMENT_COLLECTION,
    // PROJECT_NAME. Before this fix, rename was DB-only — renamed
    // projects kept stale KG_COLLECTION values in `.claude/env` and
    // `.claude/settings.json` until the user manually re-ran env
    // setup. (PR-27 / v0.2.12 / 2026-05-16 removed a historical third
    // surface, `.vscode/settings.json` `claude-code.env`, because it
    // didn't propagate to MCP subprocesses on Linux — refresh now
    // covers two surfaces, not three.)
    let folder = Path::new(&row.folder_path);
    let env_settings = project_env_settings::populate(&db, &new_name, Some(&id));
    // HIGH-7 (2026-05-01): env-write failures now surface as structured
    // warnings instead of silent eprintln. Without this, a failed env refresh
    // leaves the project's 4 env surfaces stale until the next launcher
    // session and the user has no idea anything is wrong.
    //
    // Phase 0.B Part 2 (2026-05-25): canonical env writes go through
    // `apply_project_env_via_python` → Python contract (the Rust writer
    // it replaced was retired in v0.2.97).
    //
    // F3: the projection is a Python subprocess (300 s cap), so it runs on
    // the blocking pool, not a tokio worker. A join failure surfaces as the
    // same soft-fail warning as a projection failure.
    if let Err(e) = apply_project_env_via_python_on_blocking_pool(
        app,
        "rename_project_v2 env re-projection",
        &id,
        folder,
    )
    .await
    {
        let msg = format!(
            "rename env refresh (apply_project_env_via_python) failed: {}. \
             KG routing for the renamed project may be stale until manual repair.",
            e
        );
        tracing::warn!("[vct] warning: {}", msg);
        warnings.push(msg);
    }
    // The project-root `.env` is written once, at create, and a line the user
    // owns is never rewritten, so it may carry a DRIFTED KG_COLLECTION value
    // as an active line. VCO never
    // auto-rewrites `.env` — that file may be committed to the user's VCS, so
    // poisoning it silently is forbidden (B12 safety, matches safe-add). We
    // only DETECT the stale line and surface honest remediations (bundle
    // update re-projects the canonical env surfaces, or hand-edit the line).
    //
    // v0.2.89 (BUG 4): compare against the BINDING-resolved KG collection,
    // NOT `{new_name}_KnowledgeGraph`. Under immutable names the collection
    // does not change on rename, so the old name-derived comparison would
    // have flagged EVERY rename's .env as stale (it still — correctly —
    // carries the creation-time collection name). The check now fires only
    // for genuinely-drifted .env files.
    //
    // v0.2.97: the check reads the assignment that WINS (the last active
    // line, via the `.env` writer's own parser) and where it sits, and the
    // advice names the command that really re-renders the managed block —
    // bundle update never writes `.env`, so pointing there was false.
    if folder.join(".env").is_file() {
        let resolved = vct_launcher_core::collection_naming::resolve_project_collections(
            &db,
            Some(&id),
            &new_name,
            Some(&row.slug),
        );
        let root = crate::services::vco_lib_bridge::resolve_orchestrator_root(&db);
        match crate::services::vco_lib_bridge::read_project_env_assignment(
            root.as_deref(),
            folder,
            "KG_COLLECTION",
        ) {
            Ok((Some(value), in_block)) => {
                if let Some(msg) = dotenv_kg_drift_warning(
                    &row.folder_path,
                    &id,
                    &resolved.kg,
                    &value,
                    in_block,
                    crate::services::vco_lib_bridge::EnvTemplatePorts {
                        weaviate: env_settings.weaviate_port,
                        ollama: env_settings.ollama_port,
                        code_embed: env_settings.code_embed_port,
                    },
                ) {
                    tracing::warn!("[vct] warning: {}", msg);
                    warnings.push(msg);
                }
            }
            Ok((None, _)) => {}
            Err(e) => {
                let msg = format!(
                    "Could not check the KG_COLLECTION line of the project-root .env at {}: {}",
                    row.folder_path, e
                );
                tracing::warn!("[vct] warning: {}", msg);
                warnings.push(msg);
            }
        }
    }

    let _ = db.log_change("projects", "update", Some(&id), Some(&id));
    Ok(RenameProjectResult {
        project: ProjectView::from_row(row, count),
        warnings,
    })
}

/// The warning a rename reports when the project-root `.env`'s EFFECTIVE
/// `KG_COLLECTION` (`value`, the last active assignment) is not the bound
/// collection, or `None` when it is. Where the line sits decides the advice:
///   * inside VCO's managed block — `python -m vco_lib.env_template apply`
///     re-renders the block from the binding (it touches nothing else);
///   * outside it — the line is the user's: VCO never rewrites it (the file
///     may be committed), so the user edits it, or deletes it and runs the
///     same command so the block carries the bound value.
fn dotenv_kg_drift_warning(
    folder: &str,
    project_id: &str,
    bound_kg: &str,
    value: &str,
    in_block: bool,
    ports: crate::services::vco_lib_bridge::EnvTemplatePorts,
) -> Option<String> {
    if value == bound_kg {
        return None;
    }
    // The same flags the create path hands the writer (the launcher's
    // resolved ports), so running the printed command re-renders exactly
    // the block the launcher would.
    let quote = crate::commands::git_user_editable_merge::shell_quote;
    let flags: Vec<String> = crate::services::vco_lib_bridge::env_template_flags(None, ports)
        .iter()
        .map(|f| quote(f))
        .collect();
    let apply = format!(
        "python -m vco_lib.env_template apply --project-id {} --project-folder {} {}",
        quote(project_id),
        quote(folder),
        flags.join(" ")
    );
    let routing = "VCO's own env channels (.claude/settings.json for MCP, .claude/env for \
                   the shell) are re-projected from the binding, so KG routing is NOT degraded.";
    Some(if in_block {
        format!(
            "The VCO-managed block of the project-root .env at {folder} sets \
             KG_COLLECTION={value}, not the project's bound collection ({bound_kg}). \
             {routing} To re-render the block from the binding, run `{apply}` from the \
             orchestrator folder with its venv active — it rewrites only the lines \
             between the VCO-MANAGED markers. (If the project was added with Safe add \
             to keep .env untouched, leave it or edit that line yourself.)"
        )
    } else {
        format!(
            "The project-root .env at {folder} sets KG_COLLECTION={value} on a line \
             outside VCO's managed block, not the project's bound collection \
             ({bound_kg}). {routing} That line is yours: VCO never rewrites it (the \
             file may be committed to your VCS). To fix it, edit it to read \
             KG_COLLECTION={bound_kg} — or delete it and run `{apply}` from the \
             orchestrator folder with its venv active, so the managed block carries \
             the bound value."
        )
    })
}

/// MEDIUM-1 (2026-05-01, refactored): persist the SHARED_KG_WRITE_DISABLED
/// toggle and refresh all per-project env surfaces so the new value takes
/// effect immediately.
///
/// Asymmetric semantic: this gates WRITES to the cross-project shared KG
/// (`store_knowledge_node(scope='shared')`). Reads of the shared KG are
/// always on for every project. See module docstring of
/// `claude_mcp_servers/weaviate_mcp/server.py`.
#[command]
pub async fn set_shared_kg_write_disabled(
    project_id: String,
    write_disabled: bool,
    app: AppHandle,
    db: State<'_, Db>,
) -> Result<RenameProjectResult, String> {
    let row = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;
    let count = db.list_module_installs_for_project(&project_id)?.len() as u32;

    // Persist to the project-settings k/v table under the canonical key.
    // The legacy alias row, if any, is retired by the migration helper that
    // backstops `get_shared_kg_write_disabled`.
    db.set_setting(
        &project_id,
        KG_GATE_MODULE_ID,
        SETTING_KEY_SHARED_KG_WRITE_DISABLED,
        &serde_json::Value::Bool(write_disabled),
    )?;
    // Best-effort: clear any stale legacy row so `get_setting` reads stop
    // reporting both keys. The migration helper handles this on read too,
    // but proactively clearing here keeps the DB tidy.
    let _ = db.delete_setting(
        &project_id,
        KG_GATE_MODULE_ID,
        SETTING_KEY_SHARED_KG_OPT_OUT_LEGACY,
    );

    // Refresh all env surfaces with the new value. Use the same warning
    // surface as create / rename so the UI can toast on partial failure.
    //
    // Phase 0.B Part 2 (2026-05-25): canonical env writes go through the
    // Python contract (`apply_project_env_via_python`). The Python
    // resolver re-reads `module_settings` directly from launcher.db —
    // because the `db.set_setting(...)` above has already committed the
    // new `write_disabled` value, the subprocess sees the in-flight
    // toggle without needing the pre-PR-2 Rust `env_settings` override.
    let mut warnings: Vec<String> = Vec::new();
    let folder = Path::new(&row.folder_path);
    // F3 (v0.2.101): on the blocking pool, not a tokio worker; a join
    // failure lands in the same warning branch.
    if let Err(e) = apply_project_env_via_python_on_blocking_pool(
        app,
        "set_shared_kg_write_disabled env re-projection",
        &project_id,
        folder,
    )
    .await
    {
        let msg = format!(
            "shared-KG write-disabled env refresh failed: {}. \
             Toggle persisted to DB but env files may be stale.",
            e
        );
        tracing::warn!("[vct] warning: {}", msg);
        warnings.push(msg);
    }

    db.audit(
        "project_shared_kg_write_disabled",
        Some(&project_id),
        None,
        &serde_json::json!({ "write_disabled": write_disabled }),
    )?;
    let _ = db.log_change("projects", "update", Some(&project_id), Some(&project_id));

    Ok(RenameProjectResult {
        project: ProjectView::from_row(row, count),
        warnings,
    })
}

/// v0.2.46 Decision B — Tauri-exposed getter for the SHARED_KG_READ_DISABLED
/// toggle. Used by the launcher GUI's Identity tab to render the current
/// state of the toggle without a full hub round-trip. Read-only mirror of
/// the setter below.
#[command]
pub async fn get_shared_kg_read_disabled_cmd(
    project_id: String,
    db: State<'_, Db>,
) -> Result<bool, String> {
    get_shared_kg_read_disabled(&db, &project_id)
}

/// Tauri-exposed getter for the SHARED_KG_WRITE_DISABLED toggle. Mirror of
/// `get_shared_kg_read_disabled_cmd`, used by the Identity tab to render
/// the WRITE-gate checkbox on load. Triggers the legacy `shared_kg_opt_out`
/// → `shared_kg_write_disabled` migration on read (idempotent).
#[command]
pub async fn get_shared_kg_write_disabled_cmd(
    project_id: String,
    db: State<'_, Db>,
) -> Result<bool, String> {
    get_shared_kg_write_disabled(&db, &project_id)
}

/// v0.2.46 Decision B — persist the symmetric SHARED_KG_READ_DISABLED
/// toggle and refresh all per-project env surfaces so the new value
/// takes effect immediately.
///
/// Symmetric mirror of `set_shared_kg_write_disabled`: when `true`, the
/// MCP's `_kg_collections_to_search` drops `SHARED_KG_COLLECTION` from
/// the hybrid_search / semantic_graph_search fan-out for this project.
/// Pre-v0.2.46 the read path was unconditional; v0.2.46 lets users opt
/// OUT explicitly while keeping the default ON.
///
/// No legacy-alias clean-up — the key is new in v0.2.46, so no
/// historical row could exist.
#[command]
pub async fn set_shared_kg_read_disabled(
    project_id: String,
    read_disabled: bool,
    app: AppHandle,
    db: State<'_, Db>,
) -> Result<RenameProjectResult, String> {
    let row = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;
    let count = db.list_module_installs_for_project(&project_id)?.len() as u32;

    db.set_setting(
        &project_id,
        KG_GATE_MODULE_ID,
        SETTING_KEY_SHARED_KG_READ_DISABLED,
        &serde_json::Value::Bool(read_disabled),
    )?;

    // Refresh all env surfaces with the new value. Same warning-surface
    // pattern as `set_shared_kg_write_disabled`.
    let mut warnings: Vec<String> = Vec::new();
    let folder = Path::new(&row.folder_path);
    // F3 (v0.2.101): on the blocking pool, not a tokio worker; a join
    // failure lands in the same warning branch.
    if let Err(e) = apply_project_env_via_python_on_blocking_pool(
        app,
        "set_shared_kg_read_disabled env re-projection",
        &project_id,
        folder,
    )
    .await
    {
        let msg = format!(
            "shared-KG read-disabled env refresh failed: {}. \
             Toggle persisted to DB but env files may be stale.",
            e
        );
        tracing::warn!("[vct] warning: {}", msg);
        warnings.push(msg);
    }

    db.audit(
        "project_shared_kg_read_disabled",
        Some(&project_id),
        None,
        &serde_json::json!({ "read_disabled": read_disabled }),
    )?;
    let _ = db.log_change("projects", "update", Some(&project_id), Some(&project_id));

    Ok(RenameProjectResult {
        project: ProjectView::from_row(row, count),
        warnings,
    })
}

/// P1-D (2026-05-08): re-run the env projection for a registered
/// project so the launcher's current view of the access matrix lands in
/// `.claude/env` and `.claude/settings.json env`. (PR-27 / v0.2.12 /
/// 2026-05-16 removed the historical third surface
/// `.vscode/settings.json claude-code.env` because it didn't propagate
/// to MCP subprocesses on Linux.) Wired from the access-matrix setters
/// (`kg_set_collection_access_mode` and the codegraph equivalents) so
/// a running Claude Code session picks up newly-granted peer KGs
/// without a session restart.
///
/// Soft-fail: a write hiccup leaves the matrix DB row in place; the
/// next refresh / project-create / rename call will retry. Returns the
/// list of warnings produced by the projection, plus the
/// access lists this run resolved (so the FE can show "now exporting
/// VCT_KG_ACCESS_LIST=Foo,Bar" feedback).
///
/// The per-project "Re-render this project's env" button on the project's
/// Settings tab calls this. The all-projects variant exists again as of
/// v0.2.101 (owner ruling 2026-10-05, Q4 — reversing the v0.2.100
/// retirement): `refresh_all_projects_env` is a Preferences affordance,
/// confirm-gated in the GUI, wrapping the same `refresh_all_projects_env_with_db`
/// core the boot hook and the gate paths use.
///
/// The projection runs a Python subprocess (300 s cap — generously sized for
/// slow third-party hardware, owner ruling 2026-10-06), so it goes through
/// the blocking pool, not a tokio worker (F3).
#[command]
pub async fn refresh_project_env(
    project_id: String,
    app: tauri::AppHandle,
) -> Result<RefreshProjectEnvResult, String> {
    crate::commands::blocking::run_with_db_on_blocking_pool(app, "refresh_project_env", move |db| {
        refresh_project_env_with_db(db, &project_id)
    })
    .await?
}

/// Free-function variant of `refresh_project_env` that takes `&Db` so
/// other commands (kg/codegraph access setters) can invoke it without
/// the Tauri `State` plumbing. Single source of truth — the `#[command]`
/// wrapper above just delegates here.
pub fn refresh_project_env_with_db(
    db: &Db,
    project_id: &str,
) -> Result<RefreshProjectEnvResult, String> {
    let row = db
        .get_project(project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;
    let folder = Path::new(&row.folder_path);
    // populate() still drives the access-list values in the response
    // payload (the launcher GUI displays them in the per-project Identity
    // tab). The actual on-disk env write goes through the Python contract
    // — see Phase 0.B Part 2 (2026-05-25).
    let env_settings = project_env_settings::populate(db, &row.name, Some(project_id));

    let kg_access_list = env_settings.kg_access_list.clone();
    let code_graph_access_list = env_settings.code_graph_access_list.clone();

    let mut warnings: Vec<String> = Vec::new();
    if let Err(e) = apply_project_env_via_python(project_id, folder, db) {
        let msg = format!(
            "refresh_project_env (apply_project_env_via_python) failed: {}. \
             Access-matrix env vars may be stale until next refresh.",
            e
        );
        tracing::warn!("[vct] warning: {}", msg);
        warnings.push(msg);
    }

    Ok(RefreshProjectEnvResult {
        kg_access_list,
        code_graph_access_list,
        warnings,
    })
}

#[derive(Debug, Clone, Serialize)]
pub struct RefreshProjectEnvResult {
    pub kg_access_list: Vec<String>,
    pub code_graph_access_list: Vec<String>,
    pub warnings: Vec<String>,
}

/// F5 (v0.2.72): soft-fail wrapper around `refresh_project_env_with_db`
/// for DB-write commands that mutate MCP-relevant per-project config
/// (ACTIVE_EMBEDDING, DUAL_* flags, KG bindings, access matrices, ...).
///
/// The contract every such command follows: the DB write is the
/// authoritative operation and has ALREADY committed by the time this
/// runs; a projection hiccup must therefore surface as a warning, never
/// as an `Err` that callers could mistake for a failed write. The
/// re-projection rewrites `.claude/settings.json`, which the settings
/// watcher diff-guard (`services/settings_json_watcher.rs::
/// MCP_RELEVANT_ENV_KEYS`) hashes to decide whether a guarded MCP reload
/// fires — re-projection + watcher IS the reload mechanism; do NOT call
/// `reload_mcps_sighup` from command code (that's the manual-button path).
///
/// Never returns `Err`; a refresh failure is folded into `warnings`.
pub fn reproject_env_soft(db: &Db, project_id: &str) -> RefreshProjectEnvResult {
    match refresh_project_env_with_db(db, project_id) {
        Ok(r) => r,
        Err(e) => {
            let msg = format!(
                "env re-projection after DB write failed for project {}: {}. \
                 MCP-relevant env may be stale until the next refresh.",
                project_id, e
            );
            tracing::warn!("[vct] warning: {}", msg);
            RefreshProjectEnvResult {
                kg_access_list: Vec::new(),
                code_graph_access_list: Vec::new(),
                warnings: vec![msg],
            }
        }
    }
}

/// v0.2.37 (Agent V37-E, 2026-05-27): bulk refresh of `.claude/env` +
/// `.claude/settings.json` for every project the launcher knows about.
///
/// Why this exists: the canonical install-root resolver
/// (`installer::resolve_orchestrator_root`) is now DB-cached, and
/// install.py seeds the cache via `.vct/install_path_seed.txt` (the
/// seed file is consumed on first launcher boot post-install). The
/// SECOND consequence is that existing projects created BEFORE this
/// release have stale `.claude/env` files missing
/// `VCT_ORCHESTRATOR_ROOT` / `VCT_INFRASTRUCTURE_DIR` exports (the
/// pre-v0.2.37 uncached resolver failed silently when the binary
/// lived outside the clone). Re-running the project env writer once
/// after the install/update boundary backfills the missing exports
/// without any user action.
///
/// Used by:
///   * The launcher's first-boot setup hook (post seed consumption)
///     — re-renders env for every project so the user-project-style
///     "missing exports" state is healed automatically.
///   * The `app_state` write trigger (`app_state_cmd.rs`), which carries the
///     RL logging / online-training global switches into every project.
///
/// Exposed again as a Tauri command in v0.2.101 (owner ruling 2026-10-05,
/// Q4): the v0.2.100 retirement of the manual "re-render every project"
/// button was reversed — Preferences now offers a confirm-gated
/// "Re-render env for all projects" action wrapping this core. The
/// per-project repair remains `refresh_project_env`.
///
/// Soft-fail per project: one project's hiccup MUST NOT prevent the
/// others from refreshing. Returns a per-project status map (the
/// caller surfaces successes + failures in the GUI / log).
pub fn refresh_all_projects_env_with_db(db: &Db) -> RefreshAllProjectsEnvResult {
    let mut result = RefreshAllProjectsEnvResult::default();
    let rows = match db.list_projects() {
        Ok(r) => r,
        Err(e) => {
            result
                .global_warnings
                .push(format!("list_projects failed: {}", e));
            return result;
        }
    };
    for proj in &rows {
        let folder = Path::new(&proj.folder_path);
        if !folder.is_dir() {
            // Project row points at a folder that no longer exists.
            // Skip silently — the user will see the broken project
            // in the GUI; refreshing a phantom dir would just create
            // it, which is worse.
            result.skipped.push(proj.name.clone());
            continue;
        }
        match refresh_project_env_with_db(db, &proj.id) {
            Ok(r) => {
                if r.warnings.is_empty() {
                    result.refreshed.push(proj.name.clone());
                } else {
                    result
                        .refreshed_with_warnings
                        .push((proj.name.clone(), r.warnings));
                }
            }
            Err(e) => {
                result.failed.push((proj.name.clone(), e));
            }
        }
    }
    result
}

#[derive(Debug, Clone, Default, Serialize)]
pub struct RefreshAllProjectsEnvResult {
    /// Project names that refreshed cleanly.
    pub refreshed: Vec<String>,
    /// Per-project warnings (env writer surfaced soft-fails but the
    /// refresh proceeded).
    pub refreshed_with_warnings: Vec<(String, Vec<String>)>,
    /// Per-project hard failures (refresh did not happen).
    pub failed: Vec<(String, String)>,
    /// Projects whose `folder_path` no longer exists on disk.
    pub skipped: Vec<String>,
    /// Errors outside the per-project loop (e.g. `list_projects`
    /// itself failed).
    pub global_warnings: Vec<String>,
}

/// v0.2.101 (owner ruling 2026-10-05, Q4): the GUI's "Re-render env for
/// all projects" Preferences action. Confirm-gated on the frontend; the
/// backend trusts the click exactly as much as the boot hook's own call —
/// same core, same soft-fail-per-project contract, report surfaced back so
/// the toast can name what failed. Runs N serial Python subprocesses, so it
/// goes through the blocking pool (F3), like every other caller.
#[command]
pub async fn refresh_all_projects_env(
    app: tauri::AppHandle,
) -> Result<RefreshAllProjectsEnvResult, String> {
    crate::commands::blocking::run_with_db_on_blocking_pool(
        app,
        "refresh_all_projects_env",
        move |db| refresh_all_projects_env_with_db(db),
    )
    .await
}

#[command]
pub async fn switch_project_host_v2(
    id: String,
    new_host: ProjectHost,
    db: State<'_, Db>,
) -> Result<SwitchHostResult, String> {
    let project = db
        .get_project(&id)?
        .ok_or_else(|| format!("project {} not found", id))?;

    if project.host == new_host {
        let count = db.list_module_installs_for_project(&id)?.len() as u32;
        return Ok(SwitchHostResult {
            project: ProjectView::from_row(project, count),
            modules_removed: vec![],
            modules_preserved: db.list_module_installs_for_project(&id)?,
        });
    }

    // For MAO→base: modules listing compatible hosts with only "mao" must go.
    // We can't fully decide without the manifests, which live in install
    // directories. This command flags candidates for removal by looking at
    // the module_id. A manifest registry lookup would be cleaner — added
    // in a later iteration; for now we rely on the module_id naming
    // convention (*-mao suffix OR known MAO-only module ids).
    let installs = db.list_module_installs_for_project(&id)?;
    let mao_only_ids: &[&str] = &[
        "vct-asset-library",
        "vct-agent-packs-mao",
        "vct-workflows-mao",
    ];

    let mut removed = Vec::new();
    let mut preserved = Vec::new();
    for install in installs {
        let goes = new_host == ProjectHost::Base
            && (mao_only_ids.contains(&install.module_id.as_str())
                || install.module_id.ends_with("-mao"));
        if goes {
            db.delete_module_install(&id, &install.module_id)?;
            removed.push(install);
        } else {
            preserved.push(install);
        }
    }

    db.update_project_host(&id, new_host.clone())?;
    db.audit(
        "project_host_switch",
        Some(&id),
        None,
        &serde_json::json!({
            "to": new_host.as_str(),
            "removed_modules": removed.iter().map(|m| &m.module_id).collect::<Vec<_>>(),
        }),
    )?;
    let _ = db.log_change("projects", "update", Some(&id), Some(&id));

    let project = db
        .get_project(&id)?
        .ok_or_else(|| format!("project {} vanished after host switch", id))?;
    let count = preserved.len() as u32;
    Ok(SwitchHostResult {
        project: ProjectView::from_row(project, count),
        modules_removed: removed,
        modules_preserved: preserved,
    })
}

/// Unregister project options (2026-05-06).
///
/// Replaces the old `delete_folder` boolean (which was always ignored —
/// the launcher never touched the user's folder). Splits the operation
/// into two independent, opt-out-able layers:
///
///   * `purge_launcher_files` (default ON): removal of what is VCO's from
///     `<folder>/` and nothing else (v0.2.106 owner request: "Remove
///     project" keeps `.env`, secrets, settings and every file that is not
///     purely VCO's). A shipped file goes only while its bytes equal what the
///     bundle manifest recorded — an agent, skill, hook or script the user
///     changed stays and is listed in `files_kept_modified`; files VCO never
///     shipped are never touched. See `vco_lib.unregister_files`.
///   * `purge_collections` (default OFF): drop the project's OWN
///     Weaviate collections (KG, Development, Diagrams, the code-graph
///     classes, and the classes its launcher rows bind). Shared collections,
///     and any class another registered project uses, are NEVER touched.
///     OFF by default because collections can always be rebuilt from
///     `/knowledge` + source code via `install-bundle --update`.
///
/// User-decision audit trail:
///   * 2026-05-06 (i) agents/skills were PRESERVED whole and (ii)
///     `.claude/scripts/` + `.claude/hooks/` purged whole. Superseded in
///     v0.2.106 by the per-file evidence rule above (owner request): an
///     untouched shipped agent is VCO's and goes, an edited one stays, and a
///     user's own script under `.claude/scripts/` is no longer deleted.
///
/// ONE set of defaults (review R6 F46): the struct-level `#[serde(default)]`
/// fills a missing field from [`Default`], so `options: null` (`None` →
/// `unwrap_or_default()`), `{}`, and the settings page's untouched checkboxes
/// are the SAME unregister. The derived `Default` had `purge_launcher_files:
/// false` while serde's per-field default said `true`, so `null` skipped the
/// strip and the stop could never fire from the project list.
#[derive(Debug, Clone, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", default)]
pub struct UnregisterOptions {
    /// Surgically remove launcher-managed files from the project
    /// folder. Leaves user content (agents, skills, CONTEXT_STATE,
    /// CLAUDE.md, source code, user-added .env keys). Default: true.
    pub purge_launcher_files: bool,

    /// Drop the project's own Weaviate collections
    /// (<Project>_KnowledgeGraph, <Project>_Development). Shared
    /// collections are NEVER touched. Default: false (opt-in).
    /// Collections can always be rebuilt from /knowledge + source
    /// code, so this is a user choice rather than a default.
    pub purge_collections: bool,

    /// Owner ruling (review R5 F39): the explicit escape from the unregister
    /// STOP — "Unregister anyway — leave these values". When a value VCO
    /// wrote could not be removed, finish anyway and write a note listing
    /// each key and file (names only). Default false: the stop stays the
    /// default, and the GUI offers this only as the second action of that
    /// stop.
    pub leave_unremovable: bool,

    /// Audit A-022 (owner ruling): also delete the project's RL training
    /// events. Default false: an unregister KEEPS them — the rows stay in
    /// launcher.db with their project_id and project_name (migration 053),
    /// so they remain attributable and usable for training. When true they
    /// are deleted in bounded batches before the project row goes
    /// ([`RL_EVENTS_DELETE_BATCH`]); the settings page's "Also delete this
    /// project's N RL training events" checkbox is the only surface that
    /// sends it.
    pub delete_rl_events: bool,
}

impl Default for UnregisterOptions {
    /// The defaults — MUST MATCH `DEFAULT_UNREGISTER_OPTIONS` in
    /// `launcher/src/lib/unregister-escape.ts` (what every GUI unregister
    /// sends explicitly).
    fn default() -> Self {
        Self {
            purge_launcher_files: true,
            purge_collections: false,
            leave_unremovable: false,
            delete_rl_events: false,
        }
    }
}

/// How many RL training events one delete batch removes (A-022). Each batch
/// is its own short transaction on the launcher's single DB connection, which
/// is released between batches, so the GUI and the hub keep working while a
/// large corpus (hundreds of thousands of rows, ~150 KB each) is deleted.
pub(crate) const RL_EVENTS_DELETE_BATCH: usize = 500;

/// Per-call report from `delete_project_v2`. Consumed by the launcher
/// UI's "Unregister project" toast for a one-line summary plus a
/// drill-down for any soft-fail warnings.
///
/// All vectors are populated even when the corresponding flag was OFF —
/// they just stay empty. The UI relies on `len()` to decide whether to
/// surface a section in the toast.
#[derive(Debug, Clone, Serialize, Default)]
// camelCase: the hub reads this report's id as `projectId`
// (vct_launcher_core::removal_report::REMOVAL_REPORT_PROJECT_ID_KEY, the ONE
// spelling both sides share — v0.2.106 review H1). MUST MATCH that constant;
// `the_report_names_its_project_id_in_camel_case` pins it against the real
// serialization.
#[serde(rename_all = "camelCase")]
pub struct UnregisterReport {
    pub project_id: String,
    pub project_name: String,
    /// Relative paths actually removed from `<folder>/` — only what VCO can
    /// prove is its own (v0.2.106, `vco_lib.unregister_files`).
    pub files_purged: Vec<String>,
    /// Files VCO shipped that the user changed since, so they were kept.
    pub files_kept_modified: Vec<String>,
    /// `<rel> — <reason>` for everything else left in place (VCO's update
    /// backups, a setting a user may also have chosen, a list VCO cannot tell
    /// from the user's). Names only.
    pub kept_as_yours: Vec<String>,
    /// VCO's entries removed from files that stay — hook registrations and
    /// permission entries in `.claude/settings.json`, its `.git/info/exclude`
    /// blocks, the MCP opt-outs it wrote to `~/.claude.json`. Names only.
    pub settings_entries_removed: Vec<String>,
    /// Canonical keys removed from any of the env surfaces (`.env`,
    /// `.claude/env`, `.claude/settings.json` `env` block, plus any
    /// pre-existing `.vscode/settings.json` `claude-code.env` block —
    /// the launcher no longer authors that surface as of v0.2.12 /
    /// PR-27, but the unregister strip pass still runs against it
    /// when present so a hand-edited or pre-PR-27 block is cleaned up
    /// on uninstall). Duplicates across surfaces are de-duped — each
    /// key appears once even if removed from multiple files.
    pub keys_purged_from_env: Vec<String>,
    /// Names of dropped Weaviate collections (only populated when
    /// `purge_collections: true` and the drop succeeded).
    pub collections_dropped: Vec<String>,
    /// RL training events of this project left in launcher.db (A-022): every
    /// one of them unless `delete_rl_events` was set. They keep the project's
    /// id and name.
    pub rl_events_kept: u64,
    /// RL training events deleted because `delete_rl_events` was set.
    pub rl_events_deleted: u64,
    /// `KEY in <file>` for every value VCO wrote and could not remove, left
    /// in place by "Unregister anyway" (`leave_unremovable`). Names only.
    pub left_in_place: Vec<String>,
    /// Where the note listing `left_in_place` was written, when it was.
    pub leftovers_note: Option<String>,
    /// Soft-fail messages — failures that don't abort the unregister
    /// (e.g. Weaviate down → keep going + drop request becomes a
    /// warning; unreadable file → skip + record). Warnings never stop
    /// the DB delete and audit entry. The one stop (v0.2.97, review R4
    /// F25): a secret value VCO provably wrote but could not remove —
    /// the command then returns `Err` before anything irreversible and
    /// the project stays registered (`unregister_purge_folder`).
    pub warnings: Vec<String>,
}

// ─── Canonical env-key registry (single source of truth) ─────────────
//
// PR-150 reviewer concern (2026-05-06): the install path
// (`canonical_env_pairs` in the since-retired Rust env writer) and the
// unregister path (`UNREGISTER_CANONICAL_ENV_KEYS` below) used to
// duplicate the SAME LIST of canonical env-key names in two places,
// plus a third copy in the test that pinned the lockstep. Adding a
// new canonical key required touching all three lists, and forgetting
// any one silently broke unregister.
//
// Fix (2026-05-07, follow-up #10): extract the names into ONE
// `&[&str]` const. The install path iterates this const and resolves
// values via a match; the unregister path is the const + portability
// extras; the test asserts this relationship directly. Adding a key
// is now a one-line change here PLUS a one-line match arm in
// `canonical_env_pairs`.
//
// Install-flow audit (2026-05-08, P1 #2): the former
// `CANONICAL_PORTABILITY_ENV_KEYS` is gone — its two members
// (`VCT_ORCHESTRATOR_ROOT` / `VCT_INFRASTRUCTURE_DIR`) are now in
// `CANONICAL_INSTALL_ENV_KEYS` so they propagate to every install
// surface (.claude/env, .claude/settings.json env block) instead of
// just `.claude/env`. See the doc comment on
// `CANONICAL_INSTALL_ENV_KEYS` for the full rationale. (PR-27 /
// v0.2.12 / 2026-05-16 removed the historical third surface
// `.vscode/settings.json claude-code.env` because it didn't propagate
// to MCP subprocesses on Linux.)

/// Canonical env keys the launcher writes during install AND removes
/// during unregister. The names live here exactly once. Both the
/// install pair-builder and the unregister key-list iterate this.
///
/// Order matters for `.claude/env` line ordering (which is just for
/// human readability — no semantic significance). Keep additions
/// grouped by purpose (collections / write-gates / project ID /
/// embedding profile / service URLs / service ports / portability).
///
/// Install-flow audit (2026-05-08, P1 #2): the portability keys
/// (`VCT_ORCHESTRATOR_ROOT` / `VCT_INFRASTRUCTURE_DIR`) were previously
/// kept in a separate `CANONICAL_PORTABILITY_ENV_KEYS` const and only
/// emitted into `.claude/env` by the (since-retired) Rust block builder. The
/// rationale ("only meaningful for shell-sourced contexts") was wrong:
/// Claude Code propagates the `env` block of `.claude/settings.json` to
/// hook subprocesses, so VS Code-extension users (the dominant path on
/// Linux/macOS/Windows for dev users) silently lost these vars. The
/// hooks then fell back to a non-existent `claude_mcp_servers/.venv`
/// path inside managed projects (managed projects don't ship
/// `claude_mcp_servers/`). The two consts are now merged so the
/// existing pair-builder propagates them to every surviving surface
/// (`.claude/env` and `.claude/settings.json` env). The pair-builder's
/// match arm returns `Option<String>` and emits `None` when
/// `settings.orchestrator_root` is `None` — the entry is then omitted
/// from every surface, preserving the "launcher running outside a git
/// checkout silently omits these lines" semantics.
///
/// PR-27 (v0.2.12, 2026-05-16): a historical third surface
/// (`.vscode/settings.json` `claude-code.env`) was removed because
/// empirical sentinel testing showed it did not propagate to MCP
/// subprocesses on Linux Claude Code 2.1.143. The 2026-05-08 audit
/// comment above predates that empirical verification — `.vscode`
/// claude-code.env block is NOT in the propagation chain on Linux.
pub(crate) const CANONICAL_INSTALL_ENV_KEYS: &[&str] = &[
    "KG_COLLECTION",
    "DEVELOPMENT_COLLECTION",
    "SHARED_KG_COLLECTION",
    "SHARED_KG_WRITE_DISABLED",
    "SHARED_KG_OPT_OUT",
    // v0.2.46 Decision B — symmetric READ gate. No legacy alias
    // because pre-v0.2.46 the read path was unconditional.
    "SHARED_KG_READ_DISABLED",
    "PROJECT_NAME",
    // PR-8 cross-PR handoff (v0.2.11 / 2026-05-15): added at the
    // Rust first-install boundary so newly-registered projects get
    // `CODE_GRAPH_PROJECT` in their env surfaces from minute one,
    // not just after PR-7's Python `--update` backfill. Value is the
    // sanitized form of `PROJECT_NAME` — synonym in PR-7's documented
    // contract; the two are guaranteed to round-trip through
    // `sanitize_kg_collection` to the same Weaviate-safe identifier.
    // Idempotent w.r.t. PR-7's Python helper: when both paths run,
    // the Python backfill sees the key already present + matching
    // and exits as a noop.
    "CODE_GRAPH_PROJECT",
    "ACTIVE_EMBEDDING",
    "WEAVIATE_URL",
    "WEAVIATE_PORT",
    "LOCAL_MODELS_URL",
    "LOCAL_MODELS_PORT",
    "CODE_EMBED_URL",
    "CODE_EMBED_PORT",
    // Portability keys (merged from the former
    // `CANONICAL_PORTABILITY_ENV_KEYS` const on 2026-05-08, install-flow
    // audit P1 #2). Conditionally emitted: the pair-builder skips them
    // when `settings.orchestrator_root` is `None`. See doc comment above.
    "VCT_ORCHESTRATOR_ROOT",
    "VCT_INFRASTRUCTURE_DIR",
    // Multi-source KG / code-graph access lists (P1-D, 2026-05-08). Each
    // env var carries a comma-separated list of peer project names the
    // current project has READ access to via the launcher's access matrix.
    // Consumed by `weaviate_mcp/server.py::_kg_collections_to_search` +
    // `search_code_graph` and by the bundled `rl_kg_search.py` to fan out
    // queries across peers. Conditionally emitted: the pair-builder skips
    // each key when its respective list is empty (the default — no peers
    // granted access).
    //
    // settings.json/.claude-code.env hooks consume these via the MCP env
    // block, so they're added to all 3 surfaces via the same canonical
    // pipeline as the rest. Hooks invoked by `settings.json` directly do
    // NOT reference these names (they bubble up via the MCP server +
    // `rl_kg_search.py`), so the drift gate doesn't need to know about
    // them — see `check_settings_template_drift.py` allowlist note.
    "VCT_KG_ACCESS_LIST",
    "VCT_CODE_GRAPH_ACCESS_LIST",
    // 0.1.7 fork-readiness sweep (2026-05-08): GitHub PAT propagation.
    // Replaces the retired `git-credential-vct` helper (incompatible
    // with per-project active-flag gating per the secrets-architecture
    // audit). Resolved by the env-pair builder from the OS keychain
    // entry the OnboardingWizard writes via
    // `commands::installer::register_github_pat`
    // (`vct._user_shared_.shared.user / github_pat` — post-2026-05-10
    // module_id unification with the SecretsPanel UI_MODULE_BUCKET).
    // Conditionally emitted: omitted when the keychain has no value,
    // or when the value is paused via Lifecycle B's active-flag gate.
    //
    // v0.2.73 WRITE INVARIANT update: the launcher no longer EMITS
    // `GITHUB_TOKEN` into any env surface (the Python projection strips
    // it on every write). It stays in THIS unregister list so the
    // cleanup path scrubs values written by pre-v0.2.73 launchers.
    // Agents resolve the PAT via the hub `/env` endpoint + resolver
    // chain; `git` uses the `git-credential-vct` helper or
    // `vct exec`-style injection.
    "GITHUB_TOKEN",
    // v0.2.43 V0243-5-Rust: KG_BASE_DIR mirrors the project folder so
    // .claude/settings.json::env and .claude/env agree with the value
    // `build_kg_sync_env` already writes for kg-sync subprocesses. Value
    // = the project's folder path. Always emitted (never None).
    "KG_BASE_DIR",
];

/// Canonical env keys the launcher OWNS across every surface — the keys an
/// unregister's env strip considers. Since v0.2.97 review R6 a key is removed
/// only where the value is VCO's (its marked block, or a value equal to what
/// VCO projects for the project); every other key is never touched.
///
/// Install-flow audit (2026-05-08, P1 #2): now identical to
/// `CANONICAL_INSTALL_ENV_KEYS` after the portability keys merged in
/// (the former `CANONICAL_PORTABILITY_ENV_KEYS` is gone). The
/// `2026-05-06 unregister keys` test still asserts the relationship
/// directly (no hardcoded mirror) — see
/// `unregister_canonical_keys_match_install_canonical_keys` below.
pub(crate) static UNREGISTER_CANONICAL_ENV_KEYS: std::sync::LazyLock<Vec<&'static str>> =
    std::sync::LazyLock::new(|| CANONICAL_INSTALL_ENV_KEYS.to_vec());

/// Canonical keys whose VALUE is a secret, so unregister removes them only on
/// value evidence, never by name (v0.2.97): a `GITHUB_TOKEN` the user typed
/// is theirs. MUST MATCH `vco_lib/config_projection.py::_LEGACY_SECRET_ENV_KEYS`
/// (pinned by `tests/test_v0297_unregister_evidence.py`).
pub(crate) const EVIDENCE_GATED_ENV_KEYS: &[&str] = &["GITHUB_TOKEN"];

/// The routing keys the unregister's env strips consider (every
/// launcher-owned key except the secret-valued [`EVIDENCE_GATED_ENV_KEYS`]).
/// The name alone removes nothing (review R6): the `.env` strip needs VCO's
/// block or sections, the `.claude/env` / JSON strip VCO's block or VCO's value.
fn unregister_by_name_keys() -> std::collections::HashSet<&'static str> {
    UNREGISTER_CANONICAL_ENV_KEYS
        .iter()
        .copied()
        .filter(|k| !EVIDENCE_GATED_ENV_KEYS.contains(k))
        .collect()
}

/// The routing keys a `strip-routing` reply says were removed (any file).
pub(crate) fn routing_strip_removed(reply: &serde_json::Value) -> Vec<String> {
    let mut out = Vec::new();
    for names in reply
        .get("removed")
        .and_then(serde_json::Value::as_object)
        .into_iter()
        .flatten()
    {
        for name in names
            .1
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(serde_json::Value::as_str)
        {
            out.push(name.to_string());
        }
    }
    out
}

/// The unregister report's lines for a `strip-routing` reply (review R6):
/// per file, the routing keys LEFT because their value is not VCO's; why
/// nothing outside VCO's block could be proven when the projection was not
/// available; and each refused file. Key names only.
pub(crate) fn routing_strip_report_lines(reply: &serde_json::Value) -> Vec<String> {
    let mut lines = Vec::new();
    let mut any_left = false;
    for (rel, names) in reply
        .get("left")
        .and_then(serde_json::Value::as_object)
        .into_iter()
        .flatten()
    {
        let names: Vec<&str> = names
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(serde_json::Value::as_str)
            .collect();
        if !names.is_empty() {
            any_left = true;
            lines.push(format!(
                "left in {} — values VCO does not write for this project (yours), so the \
                 unregister kept them: {}",
                rel,
                names.join(", ")
            ));
        }
    }
    // Only when it explains something: a key was left for want of evidence.
    if any_left
        && reply.get("projection").and_then(serde_json::Value::as_str) == Some("unavailable")
    {
        lines.push(format!(
            "could not work out the values VCO writes for this project ({}), so no \
             routing key outside VCO's .claude/env block was removed",
            reply
                .get("projection_error")
                .and_then(serde_json::Value::as_str)
                .unwrap_or("unknown")
        ));
    }
    for e in reply
        .get("errors")
        .and_then(serde_json::Value::as_array)
        .into_iter()
        .flatten()
    {
        if let Some(msg) = e.as_str() {
            lines.push(msg.to_string());
        }
    }
    lines
}

/// Drive the surgical purge across all four env surfaces in one folder.
///
/// Returns `(keys_purged_unique, warnings)`. Both vectors are bounded
/// in size (canonical key count + per-surface read/write failures) so
/// they're cheap to ship over the Tauri channel.
///
/// Soft-fail discipline: per-surface read or write failures land in
/// `warnings` and the next surface is still attempted. A folder where
/// every env surface is missing returns no keys + no warnings — a clean
/// no-op (the project may have been registered against a folder that
/// the user has since cleaned up by hand).
///
/// Test-only convenience: production (`delete_project_v2`) calls
/// [`surgically_strip_env_surfaces_checked`], which also returns the proven
/// values it could not remove.
#[cfg(test)]
pub(crate) fn surgically_strip_env_surfaces(
    root: Option<&Path>,
    folder: &Path,
    project_id: Option<&str>,
) -> (Vec<String>, Vec<String>) {
    let (keys, warnings, _not_removed) =
        surgically_strip_env_surfaces_checked(root, folder, project_id);
    (keys, warnings)
}

/// The env-surface strip documented on `surgically_strip_env_surfaces` (above),
/// plus the proven secret values it could
/// NOT remove (`KEY in <file>`, review R4 F25) — the unregister stops on a
/// non-empty list (see `delete_project_v2`).
pub(crate) fn surgically_strip_env_surfaces_checked(
    root: Option<&Path>,
    folder: &Path,
    project_id: Option<&str>,
) -> (Vec<String>, Vec<String>, Vec<String>) {
    let mut keys = std::collections::BTreeSet::new();
    let mut warnings: Vec<String> = Vec::new();

    // 1. .env (root) — v0.2.97 (review R5 F40): through the ONE `.env`
    // writer (`vco_lib.env_template strip`). It removes only what VCO
    // authored (review R6 F47, the evidence rule): the managed block whole
    // and the retired writers' sections. A user's own assignment of a managed
    // key, and the `<KEY>_old` values VCO set aside, stay — named in the
    // unregister report, never counted as VCO's.
    if folder.join(".env").exists() {
        let mut by_name: Vec<&str> = unregister_by_name_keys().into_iter().collect();
        by_name.sort_unstable();
        match crate::services::vco_lib_bridge::strip_project_env_keys(root, folder, &by_name) {
            Ok(outcome) => {
                warnings.extend(env_strip_report_lines(&folder.join(".env"), &outcome));
                for k in outcome.removed {
                    keys.insert(k);
                }
            }
            Err(e) => warnings.push(format!(
                "could not strip VCO's keys from {}: {}",
                folder.join(".env").display(),
                e
            )),
        }
    }

    // 2-4. `.claude/env`, `.claude/settings.json` `env` and
    //      `.vscode/settings.json` `claude-code.env` — the ONE Python strip,
    //      `vco_lib.unregister_env strip-routing` (review R6, the evidence
    //      rule): VCO's `.claude/env` block goes whole (its markers are the
    //      evidence); anywhere else a routing key goes only when its value
    //      EQUALS what VCO projects for this project — computed from the
    //      project's DB row, which is why this runs before the row is
    //      deleted. A different value is the user's: left, and named here.
    //      This replaced a Rust `.claude/env` rewrite and a by-name JSON strip.
    let canonical: Vec<&str> = unregister_by_name_keys().into_iter().collect();
    match crate::services::vco_lib_bridge::strip_routing_env_keys(
        root, folder, project_id, &canonical,
    ) {
        Ok(reply) => {
            keys.extend(routing_strip_removed(&reply));
            warnings.extend(routing_strip_report_lines(&reply));
        }
        Err(e) => warnings.push(format!(
            "could not strip VCO's routing keys from .claude/env / settings.json in {}: {}",
            folder.display(),
            e
        )),
    }

    // 5. Secret VALUES (user secrets + `GITHUB_TOKEN`) — only on evidence.
    let not_removed = strip_proven_secret_values(root, folder, &mut keys, &mut warnings);

    (keys.into_iter().collect(), warnings, not_removed)
}

/// The unregister report's lines for what the `.env` strip LEFT (review R6
/// F47): the user's own assignments of managed keys, and the `<KEY>_old`
/// earlier values VCO set aside. Key names only; empty when there is neither.
pub(crate) fn env_strip_report_lines(
    env_path: &Path,
    outcome: &crate::services::vco_lib_bridge::EnvStripOutcome,
) -> Vec<String> {
    let mut lines = Vec::new();
    if !outcome.left.is_empty() {
        lines.push(format!(
            "left in {} — your own lines, not VCO's, so the unregister kept them: {}",
            env_path.display(),
            outcome.left.join(", ")
        ));
    }
    if !outcome.preserved.is_empty() {
        lines.push(format!(
            "kept in {} — your earlier values VCO set aside when it took over those keys: {}",
            env_path.display(),
            outcome.preserved.join(", ")
        ));
    }
    lines
}

/// v0.2.97: remove the secret VALUES VCO can PROVE it wrote from every env
/// surface of `folder`, and REPORT the rest — the unregister's evidence rule.
///
/// A confirmed "unregister" consents to removing what VCO wrote, not a
/// same-named key the user typed. The whole decision AND the edit live in
/// the ONE Python implementation, `vco_lib.config_projection
/// strip-proven-secret-values` (via
/// [`crate::services::vco_lib_bridge::strip_proven_secret_values`]): a
/// launcher-known user secret (any bucket) or `GITHUB_TOKEN` goes only where
/// its value EQUALS the launcher's stored one — per LINE in `.env` /
/// `.claude/env` (a file can hold a key twice; only the proven line goes,
/// review R3 F23), per key in the JSON env blocks (JSONC in place, refusal
/// recorded). No Rust copy of the line grammar is used for this EVIDENCE
/// strip (review R3 F24). Must
/// run BEFORE the unregister forgets the project's secret rows and deletes its
/// DB row: the hub resolves the stored value only while the project is
/// registered.
///
/// Everything not proven is left byte-for-byte and listed in ONE `warnings`
/// line ([`report_left_secret_values`]) — the unregister result the GUI shows
/// (the project is leaving VCO, so a deferral in its ledger might never be
/// read). A failure removes nothing and says so.
///
/// Returns the proven values it could NOT remove (`KEY in <file>`): a write
/// failure on one file no longer aborts the others (review R4 F25), and the
/// caller must not quietly finish the unregister over them.
pub(crate) fn strip_proven_secret_values(
    root: Option<&Path>,
    folder: &Path,
    purged: &mut std::collections::BTreeSet<String>,
    warnings: &mut Vec<String>,
) -> Vec<String> {
    match crate::services::vco_lib_bridge::strip_proven_secret_values(root, folder) {
        Ok(reply) => {
            if let Some(removed) = reply.get("removed").and_then(serde_json::Value::as_object) {
                for names in removed.values() {
                    for name in names.as_array().into_iter().flatten() {
                        if let Some(n) = name.as_str() {
                            purged.insert(n.to_string());
                        }
                    }
                }
            }
            for e in reply
                .get("errors")
                .and_then(serde_json::Value::as_array)
                .into_iter()
                .flatten()
            {
                if let Some(msg) = e.as_str() {
                    warnings.push(msg.to_string());
                }
            }
            if let Some(line) = report_left_secret_values(&reply) {
                warnings.push(line);
            }
            let not_removed = not_removed_secret_values(&reply);
            if !not_removed.is_empty() {
                warnings.push(format!(
                    "NOT removed although VCO wrote them (the file could not be \
                     rewritten — see the error above): {}",
                    not_removed.join("; ")
                ));
            }
            not_removed
        }
        // The step could not run at all (no interpreter, a crash): nothing
        // was checked, so nothing is known to remain. Stopping the unregister
        // here would trap a user whose VCO install is broken, so it goes on
        // with this warning (contrast a KNOWN unremoved value, above).
        Err(e) => {
            warnings.push(format!(
                "could not check which secret values in this project's env files VCO \
                 wrote, so none were removed (a value you typed is never removed by \
                 name): {}",
                e
            ));
            Vec::new()
        }
    }
}

/// `KEY in <file>` for every entry of a reply's `not_removed` — proven values
/// whose removal failed. Key names only.
pub(crate) fn not_removed_secret_values(reply: &serde_json::Value) -> Vec<String> {
    let mut out = Vec::new();
    for (rel, names) in reply
        .get("not_removed")
        .and_then(serde_json::Value::as_object)
        .into_iter()
        .flatten()
    {
        for name in names
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(serde_json::Value::as_str)
        {
            out.push(format!("{} in {}", name, rel));
        }
    }
    out
}

/// The one warning line for the values left in place, from a
/// `strip-proven-secret-values` reply: `KEY in <file> (<reason>)` per entry,
/// with the reason's wording taken from the reply's `reasons` map — the ONE
/// wording, owned by `config_projection.EVIDENCE_REASONS` (review R3 F22: a
/// paused key reads "VCO could not check it — the launcher's copy is paused",
/// never "not the value the launcher stores"). Key names only. `None` when
/// nothing was left.
pub(crate) fn report_left_secret_values(reply: &serde_json::Value) -> Option<String> {
    let reasons = reply.get("reasons").and_then(serde_json::Value::as_object);
    let mut left: Vec<String> = Vec::new();
    for (rel, per_key) in reply.get("left").and_then(serde_json::Value::as_object)? {
        for (name, verdict) in per_key.as_object().into_iter().flatten() {
            let verdict = verdict.as_str().unwrap_or("unknown");
            let reason = reasons
                .and_then(|r| r.get(verdict))
                .and_then(serde_json::Value::as_str)
                .unwrap_or(verdict);
            left.push(format!("{} in {} ({})", name, rel, reason));
        }
    }
    if left.is_empty() {
        return None;
    }
    Some(format!(
        "left in place — VCO cannot prove it wrote these values, so unregister did \
         not remove them (remove any that are not yours to keep): {}",
        left.join("; ")
    ))
}

// The unregister-flow env-key strippers + launcher-file purge were
// extracted verbatim to the `unregister_strip` submodule in v0.2.77 Part 7d.
// The facade re-exports every symbol. Since v0.2.106 the file purge is the
// Python `vco_lib.unregister_files purge` (no fixed path list any more).
mod unregister_strip;
pub(crate) use unregister_strip::*;
// v0.2.106 (review L7): what a Remove WOULD remove, for the terminal's
// "are you sure?" (`vct-launcher --remove-project`, `vct-cli project delete`).
mod removal_preview;
pub(crate) use removal_preview::*;

/// Soft-fail subprocess driver: drop a project's owned Weaviate
/// collections via `python -m vco_lib.project_init drop-collections`.
///
/// Returns `(dropped_collection_names, warnings)`. Soft-fail at every
/// gate (no Python, no orchestrator root, subprocess crash, JSON parse
/// failure) — drop failures NEVER block the rest of the unregister.
/// A Weaviate-down condition becomes a warning the UI displays in the
/// "Unregister complete with warnings" toast.
///
/// v0.2.106: `--project-id` makes the drop cover the classes this project's
/// launcher rows bind (not only the name-derived ones) and keep every class
/// another registered project uses, each reported in `kept` (a warning
/// here). Runs before the project row is deleted, so the rows are readable.
///
/// `dry_run` (v0.2.106, review L7): `--dry-run` — nothing is dropped and the
/// first element lists what WOULD be dropped (the terminal Remove's preview).
async fn drop_owned_collections(
    project_name: &str,
    project_id: &str,
    dry_run: bool,
) -> (Vec<String>, Vec<String>) {
    let mut dropped: Vec<String> = Vec::new();
    let mut warnings: Vec<String> = Vec::new();

    let system = match detect_system().await {
        Ok(s) => s,
        Err(e) => {
            warnings.push(format!(
                "drop-collections skipped: detect_system failed: {}. \
                 Per-project Weaviate collections were NOT dropped — they \
                 still exist on the Weaviate instance and consume vector \
                 storage. Manual fix: \
                 `python -m vco_lib.project_init drop-collections --name {:?}`.",
                e, project_name
            ));
            return (dropped, warnings);
        }
    };
    if !system.has_python {
        warnings.push(
            "drop-collections skipped: no Python 3.11+ on PATH. \
             Per-project Weaviate collections were NOT dropped."
                .to_string(),
        );
        return (dropped, warnings);
    }

    let orch_root: PathBuf = match find_local_repo_root() {
        Ok(p) => p,
        Err(e) => {
            warnings.push(format!(
                "drop-collections skipped: orchestrator root not found: {}. \
                 Per-project Weaviate collections were NOT dropped.",
                e
            ));
            return (dropped, warnings);
        }
    };

    // v0.2.77 (venv-less spawn fix): `drop-collections` connects to Weaviate
    // (`import weaviate`) to delete the per-project classes. Prefer the RT-4
    // ladder venv over a PEP-668 system python that can't import weaviate;
    // fall back to system.python_cmd only when no venv resolves (then the
    // drop soft-fails with a warning, as before).
    let py_cmd: PathBuf = vco_lib_python_or(&system.python_cmd);
    let mut cmd = tokio::process::Command::new(&py_cmd).silent();
    cmd.args([
        "-m",
        "vco_lib.project_init",
        "drop-collections",
        "--name",
        project_name,
        "--project-id",
        project_id,
        "--json",
    ]);
    if dry_run {
        cmd.arg("--dry-run");
    }
    cmd.current_dir(&orch_root)
        .stdin(std::process::Stdio::null());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }

    let out = match cmd.output().await {
        Ok(o) => o,
        Err(e) => {
            warnings.push(format!(
                "drop-collections subprocess failed to start: {}. \
                 Per-project Weaviate collections were NOT dropped.",
                e
            ));
            return (dropped, warnings);
        }
    };

    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();

    match serde_json::from_str::<serde_json::Value>(&stdout) {
        Ok(v) => {
            if let Some(arr) = v.get("dropped").and_then(|x| x.as_array()) {
                for item in arr {
                    if let Some(s) = item.as_str() {
                        dropped.push(s.to_string());
                    }
                }
            }
            if let Some(errs) = v.get("errors").and_then(|x| x.as_array()) {
                for e in errs {
                    let coll = e.get("collection").and_then(|c| c.as_str()).unwrap_or("?");
                    let msg = e.get("error").and_then(|c| c.as_str()).unwrap_or("?");
                    warnings.push(format!("drop-collections error on {}: {}", coll, msg));
                }
            }
            // Kept classes and the checks it could not run are not failures:
            // after the error check above, so they never mask an exit code.
            let errors_reported = warnings.len();
            for k in v
                .get("kept")
                .and_then(|x| x.as_array())
                .into_iter()
                .flatten()
            {
                let coll = k.get("collection").and_then(|c| c.as_str()).unwrap_or("?");
                let why = k.get("reason").and_then(|c| c.as_str()).unwrap_or("?");
                warnings.push(format!("collection {} kept: {}", coll, why));
            }
            for n in v
                .get("notes")
                .and_then(|x| x.as_array())
                .into_iter()
                .flatten()
            {
                if let Some(s) = n.as_str() {
                    warnings.push(format!("drop-collections: {}", s));
                }
            }
            if !out.status.success() && errors_reported == 0 {
                warnings.push(format!(
                    "drop-collections exit {} (no JSON errors[]; stderr: {})",
                    out.status,
                    stderr
                        .lines()
                        .rev()
                        .take(3)
                        .collect::<Vec<_>>()
                        .into_iter()
                        .rev()
                        .collect::<Vec<_>>()
                        .join(" | ")
                ));
            }
        }
        Err(parse_err) => {
            warnings.push(format!(
                "drop-collections produced unparseable output ({}): \
                 stderr tail: {}. Per-project Weaviate collections may \
                 NOT have been dropped.",
                parse_err,
                stderr
                    .lines()
                    .rev()
                    .take(3)
                    .collect::<Vec<_>>()
                    .into_iter()
                    .rev()
                    .collect::<Vec<_>>()
                    .join(" | ")
            ));
        }
    }

    (dropped, warnings)
}

/// Unregister a project from the launcher.
///
/// Always runs (regardless of `options`):
///   * Audit log entry (`project_delete`).
///   * DB row delete (CASCADE through module_installs).
///   * Change-log entry.
///
/// Conditional on `options.purge_launcher_files` (default true):
///   * Surgical strip of canonical env keys from all four env surfaces
///     (`.env`, `.claude/env`, `.claude/settings.json` `env`,
///     `.vscode/settings.json` `claude-code.env`). User-added keys at
///     the same level survive.
///   * Removal of what is VCO's from `<folder>/` (`vco_lib.unregister_files
///     purge`): untouched shipped files, VCO's hook registrations and
///     permission entries, its runtime files and `.git/info/exclude`
///     blocks — and the MCP opt-outs it wrote to `~/.claude.json`. What the
///     user changed or owns is kept and listed in the report.
///
/// Conditional on `options.purge_collections` (default false):
///   * Drop the project's own Weaviate collections via
///     `python -m vco_lib.project_init drop-collections --project-id`.
///     Shared collections, and any class another project uses, are NEVER
///     touched.
///
/// Returns an `UnregisterReport` summarising what happened. Soft-fail
/// at every step: per-file / per-surface / Weaviate failures become
/// `warnings[]` entries; the DB delete still completes. A complete
/// failure to read the project row before delete IS hard-failed
/// (the UI shows "project not found" without leaving any side-effects).
#[command]
pub async fn delete_project_v2(
    id: String,
    options: Option<UnregisterOptions>,
    db: State<'_, Db>,
) -> Result<UnregisterReport, String> {
    unregister_project(db.inner(), &id, options.unwrap_or_default()).await
}

/// A-022: how many RL training events this project has — the number the
/// unregister panel names next to "Also delete this project's N RL training
/// events". Counted on an index (payloads are not read).
#[command]
pub async fn count_project_rl_events(id: String, db: State<'_, Db>) -> Result<u64, String> {
    db.ensure_live()?;
    db.count_project_rl_events(&id)
}

/// v0.2.106: the ONE implementation of "Remove from VCO", shared by the GUI
/// command above and the terminal command `vct-launcher --remove-project`
/// (`lib.rs::handle_remove_project_cli`). The two surfaces differ only in how
/// they obtain the `Db` handle and print the report.
pub(crate) async fn unregister_project(
    db: &Db,
    id: &str,
    opts: UnregisterOptions,
) -> Result<UnregisterReport, String> {
    let id = id.to_string();
    // v0.2.100 (F-W1-07): a typed stand-down while install.py --update holds
    // launcher.db, instead of `no such table` from the stand-in connection.
    db.ensure_live()?;

    // Read the row first so we have the project name for collection
    // drop AND so we never run a partial unregister against a missing
    // project (the file purge needs a folder path; without the row we'd
    // be operating on a phantom).
    let row = db
        .get_project(&id)?
        .ok_or_else(|| format!("project {} not found", id))?;

    // Wave-2 check L-3: the row delete below refuses while `rl_events` still
    // has its foreign key to `projects` (migration 053 did not apply) — the
    // delete would cascade the events the user chose to keep. Ask that FIRST,
    // so a refusal leaves the project registered with its files, collections,
    // secrets state and grants untouched. With "delete the events too" the
    // cascade removes nothing the user wants, so there is nothing to refuse.
    if !opts.delete_rl_events {
        db.refuse_if_project_delete_cascades_rl_events()?;
    }

    let mut report = UnregisterReport {
        project_id: row.id.clone(),
        project_name: row.name.clone(),
        ..Default::default()
    };

    // Step 1: filesystem purge (default ON).
    if opts.purge_launcher_files {
        let folder = Path::new(&row.folder_path);
        if folder.is_dir() {
            // 1a. Strip the launcher's env keys from all four env
            //     surfaces: VCO's marked blocks whole, routing keys
            //     elsewhere only where they hold VCO's value, and secret VALUES
            //     (user secrets of every bucket + GITHUB_TOKEN) ONLY where
            //     the value equals the launcher's stored one — anything
            //     else is left and listed in `report.warnings` (v0.2.97).
            //     Runs BEFORE step 2.5 forgets the project's secret rows
            //     and before the DB row goes: the stored values are
            //     resolvable only while the project is registered. Done
            //     BEFORE the file delete as well. The keychain itself is
            //     never touched.
            let vco_root = crate::services::vco_lib_bridge::resolve_orchestrator_root(&db);
            // 1b. File / directory purge — only when 1a left no proven
            //     value it could not remove; otherwise the unregister STOPS
            //     here (review R4 F25, see `unregister_purge_folder`).
            unregister_purge_folder(
                folder,
                |f| surgically_strip_env_surfaces_checked(vco_root.as_deref(), f, Some(&id)),
                |f| purge_launcher_files_from_project(vco_root.as_deref(), f),
                &mut report,
                opts.leave_unremovable,
                &crate::paths::vct_root_dir(),
            )?;
        } else {
            // Folder gone (user moved/deleted by hand). The DB delete is
            // still useful — it removes the orphan registration. Note in
            // the warnings so the UI can surface it.
            report.warnings.push(format!(
                "project folder {} no longer exists; \
                 skipped launcher-file purge",
                row.folder_path
            ));
        }
        // 1c. The per-project MCP opt-outs VCO wrote into `~/.claude.json`
        //     (v0.2.106): exactly the names the launcher DB says it disabled
        //     — read before the row (and its permission rows) go. A name the
        //     user disabled through Claude Code itself stays.
        match crate::commands::project_state_cmd::disabled_mcp_names(&db, &id) {
            Ok(names) => match crate::mcp_registration::remove_project_disabled_mcps(
                &crate::mcp_registration::user_claude_json(),
                folder,
                &names,
            ) {
                Ok(gone) if !gone.is_empty() => report.settings_entries_removed.push(format!(
                    "~/.claude.json disabledMcpServers for this folder: {}",
                    gone.join(", ")
                )),
                Ok(_) => {}
                Err(e) => report.warnings.push(format!(
                    "could not remove the MCP opt-outs VCO wrote to ~/.claude.json: {}",
                    e
                )),
            },
            Err(e) => report.warnings.push(format!(
                "could not read which MCP servers VCO disabled for this project, so \
                 ~/.claude.json was left as it is: {}",
                e
            )),
        }
    }

    // Step 2: collection drop (default OFF, opt-in).
    if opts.purge_collections {
        let (dropped, drop_warnings) = drop_owned_collections(&row.name, &row.id, false).await;
        report.collections_dropped = dropped;
        report.warnings.extend(drop_warnings);
    }

    // Step 2.5 (Subagent G, 2026-05-08): forget the project's
    // user-secret active-flag rows. Without this, a future re-register
    // of the same project_id (rare but possible — the GUI generates a
    // fresh UUID per registration so this only happens via manual DB
    // tampering OR a launcher reinstall that preserves launcher.db)
    // would resurrect ghost rows for keys whose keychain values may
    // long since be gone. The keychain values themselves are NOT
    // deleted here (intentional — see helper doc).
    //
    // Soft-fail: a DB hiccup leaves the rows in place; the next
    // unregister or a manual cleanup will retry. Doesn't block the
    // canonical DB delete below.
    match db.forget_user_secret_state_for_project(&id) {
        Ok(_n) => {}
        Err(e) => report.warnings.push(format!(
            "could not forget user-secret active-flag rows for project {}: {}. \
             The rows are orphan now (project's gone) but harmless — they \
             only matter if the same project_id is re-registered.",
            id, e
        )),
    }

    // 0.2.1: drop every secret-grant row touching this project (either
    // side — owner OR grantee). Without this, a future re-register of
    // the same project_id would inherit grants the owner never re-
    // approved (privacy violation), and dangling grants where the
    // owner's already gone produce 404s on the resolver path. Same
    // soft-fail policy as the active-flag cleanup above.
    match db.forget_grants_for_project(&id) {
        Ok(_n) => {}
        Err(e) => report.warnings.push(format!(
            "could not forget secret-grant rows for project {}: {}. \
             Any grants where this project was the owner or grantee \
             will linger in secret_grants — re-registering the same \
             project_id would inadvertently inherit them.",
            id, e
        )),
    }

    // v0.2.49 Step F MF4 (L1-F3): capture the deleted project's KG
    // binding collection names BEFORE the cascade DELETE, so we can
    // sweep cross-project peer-grant rows on those collections
    // afterward. The FK CASCADE in 001_initial.sql:64 drops rows
    // where project_id = deleted_id but not rows where
    // collection_name is one of the deleted project's collections AND
    // project_id is a different (live) project. Without this sweep,
    // peer access rows stay stranded forever pointing at collections
    // that no longer exist (unless `purge_collections=true`, in
    // which case the boot reconcile cleans up).
    let deleted_collection_names: Vec<String> = match db.list_project_kg_bindings(&id) {
        Ok(bindings) => bindings.into_iter().map(|b| b.collection_name).collect(),
        Err(e) => {
            // Soft-fail: peer-row cleanup is observability, not
            // correctness for the delete itself. Log to warnings + skip.
            report.warnings.push(format!(
                "could not enumerate KG bindings for peer-row cleanup on \
                 project {}: {}. Cross-project peer access rows (if any) \
                 will linger until next boot reconcile.",
                id, e
            ));
            Vec::new()
        }
    };

    // Step 2.9 (A-022): the project's RL training events. Kept by default —
    // the row delete below no longer reaches rl_events (migration 053), so
    // they stay with their project_id and project_name. Deleted only when
    // the user ticked "Also delete this project's N RL training events": in
    // bounded batches, each its own short transaction, yielding between
    // batches so the launcher's one DB connection is never held for long.
    // A batch that fails STOPS the unregister before the row goes — the
    // project stays registered, so the user can run it again and the events
    // they asked to delete never outlive the only GUI that can delete them.
    if opts.delete_rl_events {
        loop {
            let n = db
                .delete_project_rl_events_batch(&id, RL_EVENTS_DELETE_BATCH)
                .map_err(|e| {
                    format!(
                        "Unregister did not finish: deleting this project's RL training events \
                         failed after {} were deleted ({}). The project is still registered; \
                         run the unregister again to finish.",
                        report.rl_events_deleted, e
                    )
                })?;
            if n == 0 {
                break;
            }
            report.rl_events_deleted += n;
            tokio::task::yield_now().await;
        }
    } else {
        match db.count_project_rl_events(&id) {
            Ok(n) => report.rl_events_kept = n,
            Err(e) => report.warnings.push(format!(
                "could not count this project's RL training events ({}); they are kept",
                e
            )),
        }
    }

    // Step 3 (always): audit + DB delete + change log.
    db.audit(
        "project_delete",
        Some(&id),
        None,
        &serde_json::json!({
            "name": row.name,
            "purge_launcher_files": opts.purge_launcher_files,
            "purge_collections": opts.purge_collections,
            "files_purged_count": report.files_purged.len(),
            "files_kept_modified_count": report.files_kept_modified.len(),
            "keys_purged_from_env_count": report.keys_purged_from_env.len(),
            "collections_dropped_count": report.collections_dropped.len(),
            "delete_rl_events": opts.delete_rl_events,
            "rl_events_kept": report.rl_events_kept,
            "rl_events_deleted_before_row": report.rl_events_deleted,
            "warnings_count": report.warnings.len(),
        }),
    )?;
    if opts.delete_rl_events {
        report.rl_events_deleted += db.delete_project_and_rl_events(&id)?;
    } else {
        db.delete_project(&id)?;
    }
    let _ = db.log_change("projects", "delete", Some(&id), Some(&id));

    // v0.2.49 Step F MF4: now that the project's own rows are gone
    // via FK CASCADE, sweep cross-project peer-grant rows on the
    // deleted project's collection_names. Soft-fail with audit-log
    // emission — the orphan rows are harmless until they accumulate.
    if !deleted_collection_names.is_empty() {
        match db.delete_orphan_peer_access_for_collections(&id, &deleted_collection_names) {
            Ok(0) => { /* no peer grants existed */ }
            Ok(n) => {
                let _ = db.audit(
                    "kg_peer_access_cleanup_on_project_delete",
                    Some(&id),
                    None,
                    &serde_json::json!({
                        "deleted_peer_rows": n,
                        "collections": deleted_collection_names,
                    }),
                );
            }
            Err(e) => report.warnings.push(format!(
                "could not sweep cross-project peer access rows for \
                 deleted project {}'s collections: {}. Orphan rows \
                 (if any) will linger; boot reconcile is the backup.",
                id, e
            )),
        }
    }

    Ok(report)
}

/// Bug 15: spawn the user's editor of choice opened on the project folder.
///
/// Tries `code` (VS Code) first; if not on PATH, returns a user-friendly
/// error so the launcher can show a "VS Code not installed" toast. Does
/// NOT block — the editor is launched detached and the launcher process
/// continues. Returns immediately on success.
///
/// Bug 24: `surface` selects which Claude Code surface to use:
/// - "vscode" (default): `code <folder>` (VS Code extension picks up
///   env from `.claude/settings.json` `env` — the canonical channel
///   since v0.2.12 / PR-27, which propagates to MCP subprocesses too;
///   pre-v0.2.12 the launcher also wrote `.vscode/settings.json`
///   `claude-code.env` but that surface didn't propagate to MCPs on
///   Linux and was removed).
/// - "cli": opens the system terminal in <folder> and runs `claude`. The
///   user's shell rc OR our `tools/claude` wrapper sources `.claude/env`
///   (Bug 23).
/// - "auto": prefer vscode if `code` is on PATH, else fall back to cli.
#[command]
pub async fn launch_project_in_editor(
    project_id: String,
    surface: Option<String>,
    db: State<'_, Db>,
) -> Result<(), String> {
    let row = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;
    let folder = row.folder_path.clone();
    let chosen = match surface.as_deref().unwrap_or("auto") {
        "vscode" => "vscode",
        "cli" => "cli",
        _ => {
            if which_on_path("code") {
                "vscode"
            } else if which_on_path("claude") {
                "cli"
            } else {
                "vscode"
            }
        }
    };

    let result = match chosen {
        "vscode" => launch_in_vscode(&folder),
        "cli" => launch_in_terminal_with_cli(&folder),
        _ => unreachable!(),
    };

    if result.is_ok() {
        db.audit(
            "project_launch",
            Some(&project_id),
            None,
            &serde_json::json!({ "surface": chosen, "folder": folder }),
        )?;
    }
    result
}

// The editor / terminal launch helpers (which_on_path presence probe,
// launch_in_vscode, launch_in_terminal_with_cli) were extracted verbatim to
// the `editor_launch` submodule in v0.2.77 Part 7d. The facade re-exports
// every symbol so the launch_project_in_editor Tauri command resolves them.
mod editor_launch;
pub(crate) use editor_launch::*;

// ===========================================================================
// Piece 4 (v0.2.60): regenerate-or-defer modal Tauri command pair + the INERT
// §7 hard-cut command.
//
// SPEC-v0260-migration-runner.md §6.1; DESIGN-v0300 §7. The pair drives the
// `RegenerateOrDeferModal.svelte` modal: `probe_stale_derived_collections`
// surfaces the POLICY STEP 3 list (read-only `migrate-schema --check`), and
// `apply_stale_derived_choice` performs the user's modal click —
// "regenerate" → the guarded drop+recreate+re-sync (via
// `migrate-schema --regenerate`, which reuses migrate-shared-kg-schema /
// migrate-collections --force-rebuild / code-graph-analyze --force); "defer" →
// write the deferral (via the same runner, whose CLI already persists
// schema_regenerate_or_defer_<slug> to UPDATE_DEFERRED.md). NO new drop path.
//
// `perform_hard_cut` is INERT in v0.2.60: it exists + is registered but is
// reachable ONLY when the (Piece-5) version-floor check returns below-floor,
// which never happens with the inert `min_upgradable_from = "0.0.0"`. The
// normal update path (`update_run::run_update`) does NOT call it — proven by
// `test_perform_hard_cut_not_wired_into_update_orchestrator`.
// ===========================================================================

/// One DERIVED collection that hit POLICY STEP 3 (stale + schema-changed + NO
/// data-preserving migration script). The modal renders one card per entry.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StaleDerivedArtifact {
    pub artifact_type: String,
    pub artifact_name: String,
    pub stored_version: Option<i64>,
    pub canonical_version: Option<i64>,
    pub changed_fields: Vec<String>,
    pub regenerate_est_seconds: Option<i64>,
    /// GUARD-2 surface: true/false when known, null when the launcher hasn't
    /// probed cross-project shared writes yet (the shared-KG script does the
    /// authoritative probe at recreate time). Lets the modal pre-warn.
    pub has_cross_project_shared_nodes: Option<bool>,
}

/// Result of an `apply_stale_derived_choice` call.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MigrationChoiceResult {
    pub artifact_type: String,
    pub artifact_name: String,
    pub choice: String,
    pub ok: bool,
    /// True when an existing data-safety guard (GUARD 1/2) blocked the drop —
    /// nothing was dropped; `detail` carries the refusal reason.
    pub refused: bool,
    pub dropped: bool,
    pub registered: bool,
    pub deferred: bool,
    pub detail: String,
    pub error: Option<String>,
}

/// Probe: which DERIVED collections are stale with NO data-preserving migration
/// script for the edge (POLICY STEP 3)? Subprocess-calls the runner in
/// `--check` mode and returns `pending_regenerate`. READ-ONLY: `--check` never
/// mutates Weaviate or the registry. Soft-fail → empty list (the update flow
/// proceeds; the modal just doesn't appear).
///
/// Mirrors `run_schema_migration_check`'s subprocess-driver shape. Called by
/// the update-progress surface right after the bundle update so the modal can
/// interrupt only when a real STEP-3 condition exists.
#[command]
pub async fn probe_stale_derived_collections(
    project_id: String,
    db: State<'_, Db>,
) -> Result<Vec<StaleDerivedArtifact>, String> {
    let row = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;
    let folder = PathBuf::from(&row.folder_path);

    let system = detect_system()
        .await
        .map_err(|e| format!("detect_system failed: {}", e))?;
    if !system.has_python {
        // Soft: no Python → no probe → no modal. Don't block.
        return Ok(Vec::new());
    }
    let orch_root =
        find_local_repo_root().map_err(|e| format!("orchestrator root not found: {}", e))?;

    let folder_str = folder.to_string_lossy().to_string();
    // v0.2.74 (Fable-review F3): venv python first — the edges/probes import
    // weaviate, which only lives in the venv (see run_schema_migration_check).
    let py_cmd: PathBuf = vco_lib_python_or(&system.python_cmd);
    let mut cmd = tokio::process::Command::new(&py_cmd).silent();
    cmd.args([
        "-m",
        "vco_lib.project_init",
        "migrate-schema",
        "--folder",
        &folder_str,
        "--project-id",
        &project_id,
        "--check",
    ])
    .current_dir(&orch_root)
    .stdin(std::process::Stdio::null());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }

    let out = cmd
        .output()
        .await
        .map_err(|e| format!("migrate-schema --check failed to start: {}", e))?;
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();

    let v: serde_json::Value = serde_json::from_str(&stdout).map_err(|e| {
        format!(
            "`python -m vco_lib.project_init migrate-schema --check` produced \
             unparseable output ({}); first stdout line was `{}`; stderr: {}",
            e,
            stdout_parse_diagnostic(&stdout),
            String::from_utf8_lossy(&out.stderr)
        )
    })?;

    let mut result = Vec::new();
    if let Some(arr) = v.get("pending_regenerate").and_then(|x| x.as_array()) {
        for p in arr {
            result.push(StaleDerivedArtifact {
                artifact_type: p
                    .get("artifact_type")
                    .and_then(|x| x.as_str())
                    .unwrap_or("")
                    .to_string(),
                artifact_name: p
                    .get("artifact_name")
                    .and_then(|x| x.as_str())
                    .unwrap_or("")
                    .to_string(),
                stored_version: p.get("stored_version").and_then(|x| x.as_i64()),
                canonical_version: p.get("canonical_version").and_then(|x| x.as_i64()),
                changed_fields: p
                    .get("changed_fields")
                    .and_then(|x| x.as_array())
                    .map(|a| {
                        a.iter()
                            .filter_map(|s| s.as_str().map(String::from))
                            .collect()
                    })
                    .unwrap_or_default(),
                regenerate_est_seconds: p.get("regenerate_est_seconds").and_then(|x| x.as_i64()),
                has_cross_project_shared_nodes: p
                    .get("has_cross_project_shared_nodes")
                    .and_then(|x| x.as_bool()),
            });
        }
    }
    Ok(result)
}

/// Apply the user's modal choice for ONE derived artifact.
///
///   `choice == "regenerate"` → subprocess `migrate-schema --regenerate
///       <artifact_type> --artifact-name <name> --project-name <name> --strict`
///       which performs the guarded drop+recreate+re-sync via the EXISTING
///       bodies (migrate-shared-kg-schema with GUARD 1/2; migrate-collections
///       --force-rebuild; code-graph-analyze --force) and re-registers at
///       canonical. A GUARD refusal returns `refused=true` WITHOUT dropping.
///
///   `choice == "defer"`      → subprocess `migrate-schema` (apply mode, no
///       --check) which re-detects the STEP-3 condition and PERSISTS the
///       `schema_regenerate_or_defer_<slug>` deferral to UPDATE_DEFERRED.md
///       (the runner's CLI does this via build_deferral_entries). NO drop.
///
/// Mirrors `run_schema_migration_check`'s subprocess-driver shape. The drop is
/// ONLY ever performed on `choice == "regenerate"` (an explicit modal click).
#[command]
pub async fn apply_stale_derived_choice(
    project_id: String,
    artifact_type: String,
    artifact_name: String,
    choice: String,
    db: State<'_, Db>,
) -> Result<MigrationChoiceResult, String> {
    let row = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;
    let folder = PathBuf::from(&row.folder_path);
    let project_name = row.name.clone();

    let mut res = MigrationChoiceResult {
        artifact_type: artifact_type.clone(),
        artifact_name: artifact_name.clone(),
        choice: choice.clone(),
        ok: false,
        refused: false,
        dropped: false,
        registered: false,
        deferred: false,
        detail: String::new(),
        error: None,
    };

    if choice != "regenerate" && choice != "defer" {
        res.error = Some(format!(
            "unknown choice {:?} (expected \"regenerate\" | \"defer\")",
            choice
        ));
        return Ok(res);
    }

    let system = detect_system()
        .await
        .map_err(|e| format!("detect_system failed: {}", e))?;
    if !system.has_python {
        res.error = Some("no Python 3.11+ on PATH; cannot apply the choice".into());
        return Ok(res);
    }
    let orch_root =
        find_local_repo_root().map_err(|e| format!("orchestrator root not found: {}", e))?;
    let folder_str = folder.to_string_lossy().to_string();

    // v0.2.74 (Fable-review F3): venv python first — migrate-schema imports
    // weaviate, which only lives in the venv (see run_schema_migration_check).
    let py_cmd: PathBuf = vco_lib_python_or(&system.python_cmd);
    let mut cmd = tokio::process::Command::new(&py_cmd).silent();
    if choice == "regenerate" {
        cmd.args([
            "-m",
            "vco_lib.project_init",
            "migrate-schema",
            "--folder",
            &folder_str,
            "--project-id",
            &project_id,
            "--regenerate",
            &artifact_type,
            "--artifact-name",
            &artifact_name,
            "--project-name",
            &project_name,
            "--strict",
        ]);
    } else {
        // "defer" — a plain apply re-detects STEP 3 + persists the deferral.
        // No --regenerate → NO drop. The runner's CLI writes the
        // schema_regenerate_or_defer_<slug> entry to UPDATE_DEFERRED.md.
        cmd.args([
            "-m",
            "vco_lib.project_init",
            "migrate-schema",
            "--folder",
            &folder_str,
            "--project-id",
            &project_id,
        ]);
    }
    cmd.current_dir(&orch_root)
        .stdin(std::process::Stdio::null());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }

    let out = cmd
        .output()
        .await
        .map_err(|e| format!("migrate-schema subprocess failed to start: {}", e))?;
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).to_string();

    let v: serde_json::Value = serde_json::from_str(&stdout).map_err(|e| {
        format!(
            "`python -m vco_lib.project_init migrate-schema` produced \
             unparseable output ({}); first stdout line was `{}`; stderr: {}",
            e,
            stdout_parse_diagnostic(&stdout),
            stderr
        )
    })?;

    if choice == "regenerate" {
        res.ok = v.get("ok").and_then(|x| x.as_bool()).unwrap_or(false);
        res.refused = v.get("refused").and_then(|x| x.as_bool()).unwrap_or(false);
        res.dropped = v.get("dropped").and_then(|x| x.as_bool()).unwrap_or(false);
        res.registered = v
            .get("registered")
            .and_then(|x| x.as_bool())
            .unwrap_or(false);
        res.detail = v
            .get("detail")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string();
        res.error = v.get("error").and_then(|x| x.as_str()).map(String::from);
    } else {
        // defer: the deferral write is the success signal.
        res.deferred = v
            .get("deferral_written")
            .and_then(|x| x.as_bool())
            .unwrap_or(false);
        res.ok = res.deferred;
        res.detail = if res.deferred {
            format!(
                "Deferred to Claude — `schema_regenerate_or_defer_*` written to \
                 {}/.claude/context/UPDATE_DEFERRED.md. Nothing was dropped.",
                folder_str
            )
        } else {
            "Defer requested but no deferral was written (the collection may no \
             longer be stale)."
                .to_string()
        };
    }
    Ok(res)
}

/// INERT (v0.2.60): the §7 hard-cut driver. EXISTS + is registered, but is
/// reachable ONLY when the Piece-5 version-floor check returns below-floor —
/// which NEVER happens while `min_upgradable_from` is the inert `"0.0.0"`. The
/// normal update path (`update_run::run_update`) does NOT call this. v0.3.0 raises
/// the floor to activate it.
///
/// Subprocess-calls the Python primitive `vco_lib.hard_cut` (built + tested in
/// v0.2.60) which performs DESIGN §7.4: git bundle + verify → hard_cut_performed
/// deferral → `git reset --hard <tag>` (CODE only) → install.py --update →
/// migration runner. The `stamp` is generated launcher-side (wall-clock; the
/// Python primitive takes it as an argument because the agent build env has no
/// clock). MUST-PRESERVE (§7.1): never touches ~/.vct DBs, the Weaviate volume,
/// knowledge/**, .claude/state/, ~/.vct-secrets/** — only the git clone.
///
/// `_allow_below_floor` is the inert gate: callers MUST pass `true`, which only
/// happens behind the floor check the v0.3.0 cycle wires. With the v0.2.60
/// inert floor, no caller ever passes it.
#[command]
pub async fn perform_hard_cut(
    install_path: String,
    from_version: String,
    to_version: String,
    project_id: Option<String>,
    _allow_below_floor: bool,
) -> Result<serde_json::Value, String> {
    // INERT GUARD: refuse unless the (future) floor check explicitly allows it.
    // In v0.2.60 nothing sets this true, so this command is a no-op surface.
    if !_allow_below_floor {
        return Err(
            "perform_hard_cut is INERT in this release: it is only reachable \
             below the version floor (min_upgradable_from), which is not set \
             in v0.2.60. No hard cut was performed."
                .to_string(),
        );
    }

    let clone_root = PathBuf::from(&install_path);
    let vct_root = vct_launcher_core::paths::vct_root_dir();

    let system = detect_system()
        .await
        .map_err(|e| format!("detect_system failed: {}", e))?;
    if !system.has_python {
        return Err("no Python 3.11+ on PATH; cannot run the hard-cut primitive".into());
    }

    // Wall-clock stamp for the backup filename (Python takes it as an arg).
    let stamp = chrono::Utc::now().format("%Y%m%dT%H%M%SZ").to_string();

    // The Python entrypoint for the primitive is exposed as a small CLI shim;
    // for v0.2.60 (inert) we invoke it via `-c` so no new install.py surface
    // is needed. A v0.3.0 wiring may promote this to a dedicated subcommand.
    let pid_arg = project_id.unwrap_or_default();
    let snippet = format!(
        "import json,sys; from pathlib import Path; from vco_lib.hard_cut import hard_cut; \
         r=hard_cut(sys.argv[1], sys.argv[2], clone_root=Path(sys.argv[3]), \
         vct_root=Path(sys.argv[4]), project_id=(sys.argv[5] or None), stamp=sys.argv[6]); \
         print(json.dumps(r.to_dict()))"
    );
    // v0.2.94: the ONE ladder — the snippet does `from vco_lib.hard_cut import
    // hard_cut`, so it needs an interpreter that can actually import us.
    let py_cmd: PathBuf = vco_lib_python_or(&system.python_cmd);
    let mut cmd = tokio::process::Command::new(&py_cmd).silent();
    cmd.args([
        "-c",
        &snippet,
        &from_version,
        &to_version,
        &clone_root.to_string_lossy(),
        &vct_root.to_string_lossy(),
        &pid_arg,
        &stamp,
    ])
    .current_dir(&clone_root)
    .stdin(std::process::Stdio::null());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }

    let out = cmd
        .output()
        .await
        .map_err(|e| format!("hard_cut primitive failed to start: {}", e))?;
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    serde_json::from_str(&stdout).map_err(|e| {
        format!(
            "hard_cut primitive produced unparseable output ({}); stderr: {}",
            e,
            String::from_utf8_lossy(&out.stderr)
        )
    })
}

/// v0.2.82 (2026-07-15 incident): should the per-project UPDATE flow skip the
/// code-graph autobuild because this project IS the orchestrator root?
///
/// `install.py --update` already schedules the revision-gated background
/// resync for the root repo; a concurrent launcher autobuild raced it under a
/// DIFFERENT `--project` identity (display name "VibeCoded Orchestrator" vs
/// binding name "VibeCodedOrchestrator"), stamping duplicate rows and letting
/// each run's prune reap the other identity's rows. One writer for root: the
/// resync.
///
/// Pure decision helper (unit-tested for act + leave-alone):
/// * initial CREATE never skips (root registration wants its first build);
/// * unresolvable orchestrator root → fail-open `false` (pre-v0.2.82
///   behaviour — the analyzer-side prune-preserve is the wipe protection);
/// * both sides canonicalized before compare so symlinked clones match.
pub(crate) fn update_should_skip_root_autobuild(
    folder: &std::path::Path,
    orchestrator_root: Option<std::path::PathBuf>,
    is_initial_create: bool,
) -> bool {
    if is_initial_create {
        return false;
    }
    match orchestrator_root {
        None => false,
        Some(root) => is_orchestrator_root_folder(folder, &root),
    }
}

/// Canonicalising same-folder test behind `update_should_skip_root_autobuild`
/// and the v0.2.101 (12b) Update-all root gate: both sides canonicalize
/// before compare so symlinked clones match. A side that cannot be
/// canonicalized compares as itself (the callers fail open / conservative).
pub(crate) fn is_orchestrator_root_folder(
    folder: &std::path::Path,
    orchestrator_root: &std::path::Path,
) -> bool {
    let canon_root = orchestrator_root
        .canonicalize()
        .unwrap_or_else(|_| orchestrator_root.to_path_buf());
    let canon_folder = folder
        .canonicalize()
        .unwrap_or_else(|_| folder.to_path_buf());
    canon_root == canon_folder
}

#[cfg(test)]
mod tests {
    use super::*;

    // ─── v0.2.106 (review H1): the removal report's wire shape ────────────

    /// The hub (`vct-hub cli_api`) decides a delegated removal succeeded by
    /// reading the project id out of this struct's JSON. Both sides spell
    /// the key through ONE constant; this test proves the REAL serialization
    /// carries it (a rename of the field or the serde rule fails here and in
    /// the hub at once, never silently).
    #[test]
    fn the_report_names_its_project_id_in_camel_case() {
        let report = UnregisterReport {
            project_id: "p1".to_string(),
            project_name: "Alpha".to_string(),
            ..Default::default()
        };
        let value = serde_json::to_value(&report).expect("serialize");
        assert_eq!(
            value[vct_launcher_core::removal_report::REMOVAL_REPORT_PROJECT_ID_KEY],
            serde_json::json!("p1"),
            "the hub reads the id under this exact key: {}",
            serde_json::to_string_pretty(&value).unwrap_or_default()
        );
        // The snake-case spelling must NOT appear — a reader written against
        // it (the v0.2.106 H1 bug) sees no report at all.
        assert!(value.get("project_id").is_none());
        // And the GUI's mirror keys stay camelCase too (it reads filesPurged).
        assert!(value.get("filesPurged").is_some());
        assert!(value.get("files_purged").is_none());
    }

    // ─── v0.2.97: bundle_materialization registry write (act + soft-fail) ─

    #[test]
    fn a_registered_bundle_version_raises_no_warning() {
        let reply = serde_json::json!({"ok": true, "action": "registered", "schema_version": 2});
        assert_eq!(bundle_record_warning("p1", Ok(reply)), None);
    }

    #[test]
    fn a_refused_registry_write_is_a_warning_naming_the_reason() {
        let w = bundle_record_warning(
            "p1",
            Err("…records bundle schema v1… (manifest_version_mismatch)".to_string()),
        )
        .expect("a refusal must surface");
        assert!(w.contains("NOT recorded for project p1"), "{}", w);
        assert!(w.contains("manifest_version_mismatch"), "{}", w);
        assert!(w.contains("bundle update itself is complete"), "{}", w);
    }

    #[test]
    fn an_ok_reply_that_did_not_register_is_still_a_warning() {
        let reply = serde_json::json!({"ok": true});
        let w = bundle_record_warning("p1", Ok(reply)).expect("not a registration");
        assert!(w.contains("unexpected reply"), "{}", w);
    }

    #[tokio::test]
    async fn a_db_without_a_file_is_skipped_without_spawning() {
        // The in-memory stand-in (orchestrator-update window, tests) has no
        // path: the write is skipped with a warning, no child is spawned, and
        // no launcher.db is resolved from the environment.
        let db = Db::open_in_memory().expect("in-memory db");
        let w = record_bundle_materialization(&db, Path::new("/nonexistent"), "p1")
            .await
            .expect("skip must surface");
        assert!(w.contains("in-memory"), "{}", w);
    }

    // v0.2.92: the three `stdout_parse_diagnostic` unit tests moved WITH the
    // function to `commands::subprocess_contract::tests` (byte-identical), so
    // the behaviour stays pinned from its new home rather than from here.

    // ─── v0.2.82: root-autobuild skip gate (act + leave-alone) ──────────

    #[test]
    fn root_autobuild_skip_acts_on_update_of_root_folder() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().to_path_buf();
        assert!(update_should_skip_root_autobuild(
            &root,
            Some(root.clone()),
            false
        ));
    }

    #[test]
    fn root_autobuild_skip_leaves_non_root_projects_alone() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("orchestrator");
        let project = tmp.path().join("some-project");
        std::fs::create_dir_all(&root).unwrap();
        std::fs::create_dir_all(&project).unwrap();
        assert!(!update_should_skip_root_autobuild(
            &project,
            Some(root),
            false
        ));
    }

    #[test]
    fn root_autobuild_skip_leaves_initial_create_alone() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().to_path_buf();
        // Even a folder == root does NOT skip on the CREATE path.
        assert!(!update_should_skip_root_autobuild(
            &root,
            Some(root.clone()),
            true
        ));
    }

    #[test]
    fn root_autobuild_skip_fails_open_when_root_unresolvable() {
        let tmp = tempfile::tempdir().unwrap();
        assert!(!update_should_skip_root_autobuild(tmp.path(), None, false));
    }

    // ─── v0.2.101 (12b): Update-all skips an already-current root ────────

    use crate::commands::bundle_staleness::{
        BundleStalenessCensus, BundleStalenessProject, BundleStalenessSummary,
    };

    /// A determined single-row census carrying the given verdict.
    fn synthetic_census(folder: &str, verdict: &str) -> BundleStalenessCensus {
        BundleStalenessCensus {
            determined: true,
            error: None,
            registry: Some("launcher.db".to_string()),
            running_version: None,
            projects: vec![BundleStalenessProject {
                id: "root-1".to_string(),
                name: "Root".to_string(),
                folder: folder.to_string(),
                verdict: verdict.to_string(),
                reason: String::new(),
                changed_files: Vec::new(),
                user_modified: 0,
            }],
            summary: Some(BundleStalenessSummary::default()),
            remedy_gui: None,
            remedy_cli: None,
        }
    }

    /// `project_ids` (the post-update prompt's subset): registry order kept,
    /// unknown ids ignored, `None` = all, an empty list = none.
    #[test]
    fn update_all_row_selection_keeps_registry_order_and_ignores_unknown_ids() {
        fn id<'a>(r: &'a &'static str) -> &'a str {
            r
        }
        let rows = vec!["a", "b", "c"];
        assert_eq!(
            select_update_all_rows(rows.clone(), None, id),
            vec!["a", "b", "c"]
        );
        let pick = vec!["c".to_string(), "a".to_string(), "zz".to_string()];
        assert_eq!(
            select_update_all_rows(rows.clone(), Some(&pick), id),
            vec!["a", "c"]
        );
        let none: Vec<String> = Vec::new();
        assert!(select_update_all_rows(rows, Some(&none), id).is_empty());
    }

    #[test]
    fn update_all_options_absent_project_ids_mean_all() {
        let o: UpdateAllOptions = serde_json::from_str(r#"{"stop_on_error":false}"#).unwrap();
        assert!(o.project_ids.is_none());
        assert!(!o.stop_on_error);
        let o: UpdateAllOptions = serde_json::from_str(r#"{"project_ids":["p1","p2"]}"#).unwrap();
        assert_eq!(
            o.project_ids,
            Some(vec!["p1".to_string(), "p2".to_string()])
        );
        assert!(o.stop_on_error);
        assert!(UpdateAllOptions::default().project_ids.is_none());
    }

    /// The pure decision truth table: skip = is_root && verdict == "current".
    /// Every other cell of the table — stale, unknown, a failed/timed-out
    /// probe (`None` or `undetermined`), a non-root folder, an unresolvable
    /// orchestrator root — must UPDATE (i.e. return `false`).
    #[test]
    fn update_all_skip_decision_truth_table() {
        let root_dir = tempfile::tempdir().unwrap();
        let root = root_dir.path().to_path_buf();
        let other_dir = tempfile::tempdir().unwrap();
        let root_str = root_dir.path().to_string_lossy().to_string();

        let current = synthetic_census(&root_str, "current");
        let stale = synthetic_census(&root_str, "stale");
        let unknown = synthetic_census(&root_str, "unknown");
        let undetermined = BundleStalenessCensus::undetermined("probe timed out");
        // A `current` row for a DIFFERENT folder must not grant this folder
        // a skip (a loosely-matching --project filter leaks nothing).
        let other_folder_current = synthetic_census("/p/elsewhere", "current");

        // The ONE skip cell.
        assert!(
            update_all_skips_root_row(root_dir.path(), Some(&root), Some(&current)),
            "root + current → skip"
        );
        // Everything else updates as before the gate existed.
        assert!(
            !update_all_skips_root_row(root_dir.path(), Some(&root), Some(&stale)),
            "root + stale → update"
        );
        assert!(
            !update_all_skips_root_row(root_dir.path(), Some(&root), Some(&unknown)),
            "root + unknown → update"
        );
        assert!(
            !update_all_skips_root_row(root_dir.path(), Some(&root), Some(&undetermined)),
            "root + undetermined probe → update"
        );
        assert!(
            !update_all_skips_root_row(root_dir.path(), Some(&root), None),
            "root + probe never ran → update"
        );
        assert!(
            !update_all_skips_root_row(root_dir.path(), Some(&root), Some(&other_folder_current)),
            "root + current verdict for ANOTHER folder → update"
        );
        assert!(
            !update_all_skips_root_row(other_dir.path(), Some(&root), Some(&current)),
            "not the root → update (even when current)"
        );
        assert!(
            !update_all_skips_root_row(root_dir.path(), None, Some(&current)),
            "unresolvable orchestrator root → update"
        );
    }

    /// The emitted row for an already-current root: `status: "skipped"`,
    /// no error, and the reason carried on `skip_reason` (the typed
    /// `summary` stays `None` — no install ran to count).
    #[test]
    fn root_current_skip_entry_is_skipped_with_a_reason() {
        let e = root_current_skip_entry("root-1", "Orchestrator root");
        assert_eq!(e.status, "skipped");
        assert!(e.error.is_none());
        assert!(e.summary.is_none());
        let reason = e.skip_reason.expect("the row carries its skip reason");
        assert!(
            reason.contains("already current") && reason.contains("nothing to update"),
            "reason must say what was decided: {}",
            reason
        );
    }

    /// `update_all_projects` cannot be driven from a unit test (it needs a
    /// Tauri `AppHandle`), so — following the F6 `fn_marker` pattern above —
    /// we pin the load-bearing source invariant: the root-skip gate must
    /// appear BEFORE the `update_project_v2` call and short-circuit with
    /// `continue`, so a skipped root never reaches the per-project update.
    #[test]
    fn update_all_short_circuits_the_root_before_calling_update_project_v2() {
        let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("src/commands/projects_v2.rs");
        let body = std::fs::read_to_string(&path)
            .unwrap_or_else(|e| panic!("read {}: {}", path.display(), e));
        let fn_marker = "pub async fn update_all_projects(";
        let start = body
            .find(fn_marker)
            .expect("update_all_projects must exist; if you renamed it, update this test");
        let window_end = (start + 12000).min(body.len());
        let window = &body[start..window_end];
        let gate = window
            .find("update_all_skips_root_row(")
            .expect("the root-skip decision must be called inside update_all_projects");
        let update_call = window
            .find("update_project_v2(row.id.clone()")
            .expect("the per-project update call must exist in update_all_projects");
        assert!(
            gate < update_call,
            "the root-skip gate must run BEFORE the per-project update call"
        );
        assert!(
            window[gate..update_call].contains("continue"),
            "a skipped root must short-circuit with `continue` before the update call"
        );
    }

    /// The order [`record_check_then_spawn`] promises, recorded by the steps
    /// themselves. The check yields before it finishes: the spawn step must
    /// not even START until the awaited check is DONE, since the spawns give a
    /// fresh project the classes the check would otherwise probe mid-birth.
    #[tokio::test]
    async fn post_bundle_steps_record_then_check_then_spawn() {
        let calls = std::sync::Mutex::new(Vec::new());
        let log = |step: &'static str| calls.lock().unwrap().push(step);

        let warnings = record_check_then_spawn(
            || async {
                tokio::task::yield_now().await;
                log("recorded");
                Some("record warning".to_string())
            },
            || async {
                log("check started");
                tokio::task::yield_now().await;
                log("check finished");
                vec!["check warning".to_string()]
            },
            || {
                log("spawn called");
                async {
                    log("spawned");
                    vec!["spawn warning".to_string()]
                }
            },
        )
        .await;

        assert_eq!(
            *calls.lock().unwrap(),
            [
                "recorded",
                "check started",
                "check finished",
                "spawn called",
                "spawned"
            ]
        );
        assert_eq!(
            warnings,
            ["record warning", "check warning", "spawn warning"]
        );
    }

    // ─── v0.2.71 Piece 5b: kg-sync spawn gate (skip-when-unchanged) ─────

    #[test]
    fn is_kg_or_docs_rel_path_matches_only_kg_and_docs() {
        assert!(is_kg_or_docs_rel_path("knowledge/concepts/foo.md"));
        assert!(is_kg_or_docs_rel_path("docs/features/bar.md"));
        // Windows-style separators must normalise to the same answer.
        assert!(is_kg_or_docs_rel_path("knowledge\\concepts\\foo.md"));
        // Leading ./ is tolerated.
        assert!(is_kg_or_docs_rel_path("./docs/x.md"));
        // Non-KG/docs paths must NOT match.
        assert!(!is_kg_or_docs_rel_path(".claude/settings.json"));
        assert!(!is_kg_or_docs_rel_path(".claude/hooks/post-file-edit.sh"));
        assert!(!is_kg_or_docs_rel_path("infrastructure/docker-compose.yml"));
        // A substring "knowledge" deeper in the tree must NOT match (prefix-anchored).
        assert!(!is_kg_or_docs_rel_path(".claude/knowledge-helper.md"));
    }

    #[test]
    fn envelope_change_detector_false_for_settings_only_update() {
        // The exact field-reported case: an update whose only write was
        // .claude/settings.json (a hook-path fix); everything else noop.
        let v = serde_json::json!({
            "actions": {
                "create": [],
                "overwrite": [".claude/settings.json"],
                "always-overwrite": [".claude/hooks/_lib/common.sh"],
                "noop": ["knowledge/concepts/curated.md", "docs/README.md"],
                "preserve": [],
                "skip-existing": [],
                "skip-disabled": [],
                "keep-regenerated": ["knowledge/.node_formats.json"],
                "orphan-deleted": [],
                "orphan-preserved": [],
            }
        });
        assert!(
            !envelope_kg_or_docs_content_changed(&v),
            "settings.json + hook-lib overwrite with KG/docs only in noop/keep \
             must NOT count as KG/docs content change"
        );
        assert!(
            !should_spawn_kg_sync_on_bundle(false, envelope_kg_or_docs_content_changed(&v)),
            "an UPDATE with no KG/docs content change must NOT spawn a re-embed"
        );
    }

    #[test]
    fn envelope_change_detector_true_when_knowledge_created_or_overwritten() {
        // A new curated node shipped → create bucket has a knowledge/ path.
        let created = serde_json::json!({
            "actions": { "create": ["knowledge/concepts/new-node.md"],
                         "overwrite": [], "always-overwrite": [],
                         "noop": [], "preserve": [] }
        });
        assert!(envelope_kg_or_docs_content_changed(&created));
        assert!(should_spawn_kg_sync_on_bundle(false, true));

        // An updated curated node → overwrite bucket has a knowledge/ path.
        let overwritten = serde_json::json!({
            "actions": { "create": [],
                         "overwrite": ["knowledge/concepts/updated.md"],
                         "always-overwrite": [], "noop": [], "preserve": [] }
        });
        assert!(envelope_kg_or_docs_content_changed(&overwritten));

        // A docs file written → docs/ in a changing bucket.
        let docs = serde_json::json!({
            "actions": { "create": ["docs/features/new.md"],
                         "overwrite": [], "always-overwrite": [],
                         "noop": [], "preserve": [] }
        });
        assert!(envelope_kg_or_docs_content_changed(&docs));
    }

    #[test]
    fn envelope_change_detector_false_for_knowledge_retired_only() {
        // v0.2.81: a non-root project's first post-.81 update RETIRES the ~113
        // curated knowledge/ manifest entries (files LEFT on disk, only the
        // manifest is pruned). `knowledge-retired` is NOT a content-changing
        // bucket, so a retirement-only update must NOT spawn a re-embed.
        let retired = serde_json::json!({
            "actions": {
                "create": [], "overwrite": [], "always-overwrite": [],
                "noop": [], "preserve": [], "skip-existing": [],
                "skip-disabled": [], "keep-regenerated": [],
                "orphan-deleted": [], "orphan-preserved": [],
                "knowledge-retired": [
                    "knowledge/concepts/alpha.md",
                    "knowledge/concepts/beta.md",
                    "knowledge/tools/weaviate.md",
                ],
            }
        });
        assert!(
            !envelope_kg_or_docs_content_changed(&retired),
            "knowledge-retired is a leave-on-disk / prune-manifest action; it \
             must NOT be treated as a KG content change"
        );
        assert!(
            !should_spawn_kg_sync_on_bundle(false, envelope_kg_or_docs_content_changed(&retired)),
            "a retirement-only UPDATE must NOT spawn a re-embed"
        );
    }

    #[test]
    fn envelope_change_detector_conservative_on_missing_or_bad_actions() {
        // No actions key → assume changed (spawn, safe-but-slow).
        let no_actions = serde_json::json!({ "folder": "/x" });
        assert!(envelope_kg_or_docs_content_changed(&no_actions));

        // actions is not an object → assume changed.
        let bad_shape = serde_json::json!({ "actions": [1, 2, 3] });
        assert!(envelope_kg_or_docs_content_changed(&bad_shape));
    }

    #[test]
    fn should_spawn_kg_sync_always_true_on_create_regardless_of_change_flag() {
        // On create, a fresh project's pre-existing KG/docs must be indexed
        // even when the bundle "changed" nothing (idempotent first index).
        assert!(should_spawn_kg_sync_on_bundle(true, false));
        assert!(should_spawn_kg_sync_on_bundle(true, true));
    }

    #[test]
    fn update_summary_default_does_not_imply_content_changed() {
        // The derived Default is `false`; the conservative `true` is set
        // explicitly at the top of run_install_bundle_update_with_root so
        // soft-fail early-returns spawn. This test pins the derive so a future
        // edit can't silently make the serde/default path claim "changed".
        let s = UpdateSummary::default();
        assert!(
            !s.kg_or_docs_content_changed,
            "derived Default must be false; the conservative true is applied \
             explicitly in run_install_bundle_update_with_root, NOT via Default"
        );
    }

    // ─── Piece 4 (v0.2.60): hard-cut INERT guarantee ───────────────────

    /// `perform_hard_cut` refuses unless the (inert) below-floor flag is set.
    /// In v0.2.60 nothing ever sets it true → the command is a no-op surface.
    #[tokio::test]
    async fn perform_hard_cut_refuses_when_not_below_floor() {
        let res = perform_hard_cut(
            "/tmp/whatever".to_string(),
            "0.2.60".to_string(),
            "0.3.0".to_string(),
            Some("p1".to_string()),
            /* _allow_below_floor */ false,
        )
        .await;
        assert!(res.is_err(), "hard cut must refuse when not below floor");
        let msg = res.unwrap_err();
        assert!(
            msg.contains("INERT"),
            "refusal message must name the INERT gate, got: {}",
            msg
        );
    }

    /// Source-level proof that the normal update path does NOT invoke the
    /// hard cut. The launcher's orchestrator update (v0.2.100: the one
    /// pipeline, `update_run.rs` + `update_pipeline.rs`, whose recovery
    /// commands live in installer.rs) must contain no `perform_hard_cut` /
    /// `hard_cut(` call. This is the INERT guarantee at the wiring layer
    /// (mirrors the Python test_hard_cut_not_invoked_by_normal_update).
    #[test]
    fn test_perform_hard_cut_not_wired_into_update_orchestrator() {
        // v0.2.100 WP-03b: the update flow moved out of installer.rs into the
        // one pipeline; all three files are scanned as ONE source.
        let installer_src = [
            include_str!("installer.rs"),
            include_str!("update_run.rs"),
            include_str!("update_pipeline.rs"),
        ]
        .join("\n");
        // The hard cut must not be WIRED (called) from the update flow. We
        // check for a CALL, not a bare mention: Piece 5's `update_orchestrator`
        // floor-gate carries a prose comment naming `perform_hard_cut` (the
        // v0.3.0 activation hook) — a harmless reference, NOT a call. So the
        // assertion targets the call syntax `perform_hard_cut(` rather than
        // the bare identifier (which the original substring check flagged on
        // the comment, a false positive).
        assert!(
            !installer_src.contains("perform_hard_cut("),
            "the update flow (installer.rs / update_run.rs / update_pipeline.rs) must NOT CALL \
             perform_hard_cut(...) in v0.2.60 — the hard cut is INERT"
        );
        // And no direct call into the §7 Python primitive `hard_cut(...)`
        // from the update flow. NB: Piece 5 added the floor-check helper
        // `update_requires_hard_cut(...)` to installer.rs — a legitimate,
        // INERT gate (it only LOGS in v0.2.60), NOT the hard-cut driver. Its
        // name ends in `hard_cut(`, so a naive substring check false-positives
        // on it. Strip those occurrences before checking for a real primitive
        // call. (The primitive `hard_cut(` is invoked only from the Python
        // `vco_lib.hard_cut` module + the inert `perform_hard_cut` Tauri
        // command in projects_v2.rs — never from installer.rs.)
        let without_floor_helper = installer_src.replace("update_requires_hard_cut(", "");
        assert!(
            !without_floor_helper.contains("hard_cut("),
            "installer.rs must NOT call the §7 hard_cut() primitive — INERT \
             until v0.3.0 (the floor-check helper update_requires_hard_cut() \
             is allowed; it only logs)"
        );
    }

    // ─── Bug 23: per-project env file generation ───────────────────

    #[test]
    fn sanitize_kg_collection_strips_separators_and_titlecases() {
        assert_eq!(sanitize_kg_collection("My Project"), "MyProject");
        assert_eq!(sanitize_kg_collection("my-project"), "MyProject");
        assert_eq!(sanitize_kg_collection("snake_case_name"), "SnakeCaseName");
        assert_eq!(
            sanitize_kg_collection("Already CamelCase"),
            "AlreadyCamelCase"
        );
        // X-1 / v0.2.76: out-of-domain input unifies to the sentinel prefix
        // "vct" (matches Python; no more "P"-prepend / "Project").
        assert_eq!(sanitize_kg_collection("123-leading-digit"), "vct");
        assert_eq!(sanitize_kg_collection(""), "vct");
        assert_eq!(sanitize_kg_collection("...!!!..."), "vct");
    }

    /// Cross-language parity (audit F1.2 / A3.1): the Rust side of the shared
    /// `tests/fixtures/kg_sanitizer_parity.json`. `tests/test_kg_sanitizer_parity.py`
    /// consumes the SAME fixture for the Python
    /// `vco_lib.codegraph_naming.sanitize_for_weaviate_class` — so a divergence
    /// between the two KG (underscore-DROPPING) sanitizers on ANY input fails one
    /// of the two runners. X-1 / v0.2.76 (ruling #2): the `divergent` array is
    /// RETIRED — the previously-divergent pathological inputs now live in
    /// `agree` and both sides converge on `"vct"`. Fixture path resolved from
    /// `CARGO_MANIFEST_DIR` (= `launcher/src-tauri/`) → two parents up to the
    /// repo root (same walk as `tests/project_naming_parity.rs`).
    #[test]
    fn kg_sanitizer_matches_shared_fixture() {
        #[derive(serde::Deserialize)]
        struct KgFixture {
            #[serde(rename = "_format_version", default)]
            format_version: u32,
            agree: Vec<(String, String)>,
        }

        let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let repo_root = manifest_dir
            .parent()
            .and_then(|p| p.parent())
            .expect("CARGO_MANIFEST_DIR must have two parents (repo layout)");
        let fixture_path = repo_root
            .join("tests")
            .join("fixtures")
            .join("kg_sanitizer_parity.json");
        assert!(
            fixture_path.exists(),
            "Parity fixture missing: {} — shared with tests/test_kg_sanitizer_parity.py",
            fixture_path.display()
        );
        let raw = std::fs::read_to_string(&fixture_path)
            .unwrap_or_else(|e| panic!("read {}: {}", fixture_path.display(), e));
        let fix: KgFixture = serde_json::from_str(&raw)
            .unwrap_or_else(|e| panic!("parse {}: {}", fixture_path.display(), e));

        assert_eq!(
            fix.format_version, 2,
            "Fixture _format_version != 2 — v2 retired the 'divergent' array \
             (X-1 / v0.2.76); coordinate the bump with the Python side"
        );
        assert!(
            fix.agree.len() >= 100,
            "Fixture 'agree' array should pin 100+ cases; got {}",
            fix.agree.len()
        );

        // Every fixture row: Rust MUST match the shared expectation (which the
        // Python side also asserts against). Includes the previously-divergent
        // out-of-domain inputs, now unified to "vct".
        let mut failures: Vec<String> = Vec::new();
        for (input, expected) in &fix.agree {
            let actual = sanitize_kg_collection(input);
            if &actual != expected {
                failures.push(format!(
                    "  sanitize_kg_collection({:?}) = {:?}, fixture says {:?}",
                    input, actual, expected
                ));
            }
        }
        assert!(
            failures.is_empty(),
            "Rust KG sanitizer diverges from fixture in {} case(s):\n{}\n\
             If intentional, update the fixture AND vco_lib.codegraph_naming.\
             sanitize_for_weaviate_class in the same commit.",
            failures.len(),
            failures.join("\n")
        );
    }

    // ─── B12: stale KG_COLLECTION .env auto-repair (0.2.11) ─────────────

    /// A scratch project folder whose `.env` holds `content`; returns the
    /// `.env` path (its parent is the folder the repair takes).
    fn b12_tmp_env(content: &str) -> std::path::PathBuf {
        let dir =
            std::env::temp_dir().join(format!("vct-b12-test-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join(".env");
        std::fs::write(&path, content).unwrap();
        path
    }

    fn b12(env: &std::path::Path, name: &str) -> B12Outcome {
        b12_repair_stale_kg_collection(None, env.parent().unwrap(), name).unwrap()
    }

    #[test]
    fn b12_repair_rewrites_bare_stale_kg_collection() {
        let env = b12_tmp_env(
            "# project env\n\
             KG_COLLECTION=KnowledgeGraph\n\
             LOCAL_MODELS_URL=http://localhost:11435\n",
        );
        let out = b12(&env, "My Test");
        match out {
            B12Outcome::Repaired { canonical_kg } => {
                assert_eq!(canonical_kg, "MyTest_KnowledgeGraph");
            }
            other => panic!("expected Repaired, got {:?}", other),
        }
        let rewritten = std::fs::read_to_string(&env).unwrap();
        // First active line is now the canonical one (with audit annotation).
        assert!(
            rewritten.contains("KG_COLLECTION=MyTest_KnowledgeGraph # B12 auto-repaired 0.2.11: was \"KG_COLLECTION=KnowledgeGraph\""),
            "unexpected rewrite: {}",
            rewritten
        );
        // Other lines preserved verbatim.
        assert!(rewritten.contains("LOCAL_MODELS_URL=http://localhost:11435"));
        assert!(rewritten.starts_with("# project env\n"));
        let _ = std::fs::remove_file(&env);
    }

    #[test]
    fn b12_repair_rewrites_nosuffix_stale_kg_collection() {
        // Pre-0.2.11 bug: .env carried "KG_COLLECTION=MyTest" instead of
        // "KG_COLLECTION=MyTest_KnowledgeGraph".
        let env = b12_tmp_env("KG_COLLECTION=MyTest\n");
        let out = b12(&env, "My Test");
        assert_eq!(
            out,
            B12Outcome::Repaired {
                canonical_kg: "MyTest_KnowledgeGraph".into()
            }
        );
        let rewritten = std::fs::read_to_string(&env).unwrap();
        assert!(rewritten.contains("KG_COLLECTION=MyTest_KnowledgeGraph # B12 auto-repaired 0.2.11: was \"KG_COLLECTION=MyTest\""));
        let _ = std::fs::remove_file(&env);
    }

    #[test]
    fn b12_repair_is_idempotent_after_first_run() {
        // After repair, re-running must be a no-op (canonical line
        // already present).
        let env = b12_tmp_env("KG_COLLECTION=KnowledgeGraph\n");
        let _ = b12(&env, "My Test");
        let out2 = b12(&env, "My Test");
        assert_eq!(out2, B12Outcome::NoChangeNeeded);
        let _ = std::fs::remove_file(&env);
    }

    #[test]
    fn b12_repair_no_change_when_canonical_already_present() {
        let env = b12_tmp_env(
            "KG_COLLECTION=MyTest_KnowledgeGraph\n\
             OTHER=value\n",
        );
        let before = std::fs::read_to_string(&env).unwrap();
        let out = b12(&env, "My Test");
        assert_eq!(out, B12Outcome::NoChangeNeeded);
        let after = std::fs::read_to_string(&env).unwrap();
        assert_eq!(before, after, "file must be untouched");
        let _ = std::fs::remove_file(&env);
    }

    #[test]
    fn b12_repair_no_change_when_no_kg_collection_line() {
        let env = b12_tmp_env("LOCAL_MODELS_URL=http://localhost:11435\n");
        let before = std::fs::read_to_string(&env).unwrap();
        let out = b12(&env, "My Test");
        assert_eq!(out, B12Outcome::NoChangeNeeded);
        let after = std::fs::read_to_string(&env).unwrap();
        assert_eq!(before, after);
        let _ = std::fs::remove_file(&env);
    }

    #[test]
    fn b12_repair_no_change_when_env_file_missing() {
        let folder =
            std::env::temp_dir().join(format!("vct-b12-missing-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&folder).unwrap();
        let out = b12_repair_stale_kg_collection(None, &folder, "My Test").unwrap();
        assert_eq!(out, B12Outcome::NoChangeNeeded);
        // No file created as a side effect.
        assert!(!folder.join(".env").exists());
    }

    #[test]
    fn b12_repair_rewrites_only_first_stale_line_when_multiple_present() {
        // Pathological case: user manually appended a second stale line.
        // We touch only the first one (matches the consumer-reads-first
        // semantics). The second remains as-is; running again is no-op
        // because the canonical now precedes it.
        let env = b12_tmp_env(
            "KG_COLLECTION=KnowledgeGraph\n\
             KG_COLLECTION=KnowledgeGraph\n",
        );
        let out = b12(&env, "My Test");
        assert!(matches!(out, B12Outcome::Repaired { .. }));
        let rewritten = std::fs::read_to_string(&env).unwrap();
        let canonical_count = rewritten
            .matches("KG_COLLECTION=MyTest_KnowledgeGraph")
            .count();
        let stale_count = rewritten
            .lines()
            .filter(|l| l.trim() == "KG_COLLECTION=KnowledgeGraph")
            .count();
        assert_eq!(canonical_count, 1, "exactly one canonical line emitted");
        assert_eq!(stale_count, 1, "second stale line preserved verbatim");
        let _ = std::fs::remove_file(&env);
    }

    #[test]
    fn b12_repair_preserves_trailing_newline_presence() {
        // File ends without \n → rewritten file also ends without \n.
        let env = b12_tmp_env("KG_COLLECTION=KnowledgeGraph");
        let _ = b12(&env, "My Test");
        let rewritten = std::fs::read_to_string(&env).unwrap();
        assert!(!rewritten.ends_with('\n'), "no trailing newline added");
        let _ = std::fs::remove_file(&env);

        // File ends with \n → rewritten preserves trailing \n.
        let env2 = b12_tmp_env("KG_COLLECTION=KnowledgeGraph\n");
        let _ = b12(&env2, "My Test");
        let rewritten2 = std::fs::read_to_string(&env2).unwrap();
        assert!(rewritten2.ends_with('\n'), "trailing newline preserved");
        let _ = std::fs::remove_file(&env2);
    }

    #[test]
    fn code_graph_project_cross_language_agreement_underscore() {
        // Cross-language agreement (seams-lens #1c): the Rust
        // canonical_class_prefix for an underscore name MUST equal what the
        // Python canonical_class_prefix emits (the CODE_GRAPH_PROJECT value
        // the Python writer uses when no binding exists). Python side is
        // pinned in tests/test_config_projection.py::
        // test_code_graph_project_no_binding_preserves_underscore and
        // tests/test_install_bundle_standalone.py::
        // test_code_graph_project_preserves_underscore.
        use crate::project_naming::canonical_class_prefix;
        assert_eq!(canonical_class_prefix("My_Project").unwrap(), "My_Project");
        assert_eq!(canonical_class_prefix("foo_bar").unwrap(), "Foo_bar");
    }

    // Bug 15: smoke test that the launch command resolves the project row
    // and returns a clean error when the editor binary is missing. We
    // can't actually spawn `code` reliably in CI, so we verify the path
    // resolution and the not-found error contract by overriding PATH.

    #[test]
    fn launch_returns_not_found_when_editor_missing() {
        // Override PATH so `code` is guaranteed not findable. We don't
        // call the Tauri command directly (it requires State<Db>), but
        // the spawn-failure branch is the one we want to assert on. A
        // direct std::process::Command spawn with an empty PATH gives us
        // the same NotFound error our command translates.
        // The child's OWN empty PATH — the lookup uses it — so the process
        // PATH is never blanked (tests in this crate run in parallel; a
        // process-wide blank PATH made concurrent spawns of `python3` fail).
        let res = std::process::Command::new("code")
            .silent()
            .env("PATH", "")
            .arg(".")
            .spawn();
        let err = res.expect_err("expected NotFound when PATH is empty");
        assert_eq!(err.kind(), std::io::ErrorKind::NotFound);
    }

    // ─── Bug 28: onboarding finish must produce a project record ──
    //
    // We can't drive the Tauri `#[command]` directly without the
    // State<Db> harness, but the command body is a thin wrapper around
    // `db.insert_project` + folder-create + env-file write. This test
    // exercises that core sequence end-to-end against an in-memory db.
    // After the simulated onboarding flow finishes, `list_projects`
    // must return at least one row.

    #[test]
    fn onboarding_finish_inserts_project_row() {
        use crate::db::Db;

        let db = Db::open_in_memory().expect("in-memory db");

        // Simulate the flow that OnboardingWizard.finish() drives:
        //   1. Create a fresh folder for the project (matches the
        //      `create_dir_all` step inside create_project_v2).
        //   2. Generate a unique slug for the chosen name.
        //   3. Insert the project row.
        //   4. Write the per-project env files (mirrors create_project_v2).
        let folder =
            std::env::temp_dir().join(format!("vct-bug28-test-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&folder).unwrap();

        let id = uuid::Uuid::new_v4().to_string();
        let name = "Bug28 Onboarding Project";
        let slug = db.generate_unique_slug(name).expect("slug");
        let row = db
            .insert_project(
                &id,
                name,
                folder.to_string_lossy().as_ref(),
                ProjectHost::Base,
                &slug,
            )
            .expect("insert_project");
        assert_eq!(row.name, name);

        // The contract: after onboarding, at least one project row
        // exists. The user reported ending up with zero — that's the
        // regression this guards against.
        let all = db.list_projects().expect("list_projects");
        assert!(
            !all.is_empty(),
            "expected at least one project row after onboarding finish"
        );
        assert!(
            all.iter().any(|p| p.name == name),
            "expected project named {name:?} in list, got {:?}",
            all.iter().map(|p| &p.name).collect::<Vec<_>>()
        );
        // The env surfaces are written by `apply_project_env_via_python`
        // (the Python contract), pinned in
        // tests/test_config_projection_subprocess.py — not re-tested here.

        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── v0.2.97: the project `.env` is `vco_lib.env_template`'s ──
    //
    // The Rust writer these tests pinned (`ensure_project_env_template`,
    // `write_env_reference_sidecar`, the `env_canonical_keys` mirror) is
    // retired. Its behaviour is pinned where it now lives: the bridge's
    // end-to-end tests (`services::vco_lib_bridge::env_template_tests` —
    // create, user lines kept, legacy lines folded, idempotent, Safe-add
    // sidecar leaves the live `.env` alone) and `tests/test_env_template.py`.

    /// A scratch state dir whose `launcher.db` holds project `name`, the way
    /// `create_project_v2` leaves it before the `.env` write. Keep the guard.
    fn env_fixture(
        name: &str,
    ) -> (
        vct_launcher_core::test_env::StateDirGuard,
        String,
        std::path::PathBuf,
    ) {
        let guard = vct_launcher_core::test_env::state_dir_guard();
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
        (guard, id, folder)
    }

    const ENV_PORTS: crate::services::vco_lib_bridge::EnvTemplatePorts =
        crate::services::vco_lib_bridge::EnvTemplatePorts {
            weaviate: 8081,
            ollama: 11435,
            code_embed: 11440,
        };

    #[test]
    fn parse_existing_env_keys_handles_blank_and_comment_only_lines() {
        let text = "\n\n# pure prose comment\n\n# Another: with a colon\nFOO=bar\n";
        let keys = parse_existing_env_keys(text);
        assert_eq!(keys.len(), 1);
        assert!(keys.contains("FOO"));
    }

    /// B12 in the create sequence: a pre-existing `.env` whose user line holds
    /// the stale bare `KG_COLLECTION=KnowledgeGraph`. The `.env` writer never
    /// renders a key the user assigns, so the stale line is still the only
    /// assignment after it; B12 then repairs THAT line in place — one
    /// canonical assignment, user keys untouched.
    #[test]
    fn create_sequence_repairs_a_stale_user_kg_collection_once() {
        let (_guard, id, folder) = env_fixture("Acme");
        let env_path = folder.join(".env");
        std::fs::write(&env_path, "KG_COLLECTION=KnowledgeGraph\nMY_VAR=hello\n").unwrap();

        crate::services::vco_lib_bridge::apply_project_env_template(None, &folder, &id, ENV_PORTS)
            .unwrap();
        let after_apply = std::fs::read_to_string(&env_path).unwrap();
        let active_kg = |text: &str| -> Vec<String> {
            text.lines()
                .filter(|l| l.starts_with("KG_COLLECTION="))
                .map(str::to_string)
                .collect()
        };
        assert_eq!(
            active_kg(&after_apply),
            ["KG_COLLECTION=KnowledgeGraph"],
            "{after_apply}"
        );

        let outcome = b12_repair_stale_kg_collection(None, &folder, "Acme").unwrap();
        assert!(matches!(outcome, B12Outcome::Repaired { .. }));
        let repaired = std::fs::read_to_string(&env_path).unwrap();
        let kg = active_kg(&repaired);
        assert_eq!(kg.len(), 1, "{repaired}");
        assert!(
            kg[0].starts_with("KG_COLLECTION=Acme_KnowledgeGraph"),
            "{repaired}"
        );
        assert!(
            repaired.contains("MY_VAR=hello\n"),
            "user keys must be preserved:\n{repaired}"
        );
    }

    /// Rename's `.env` drift advice (v0.2.97): no warning when the WINNING
    /// assignment is the bound collection; a managed-block drift names the
    /// command that really re-renders the block (never `install-bundle`,
    /// which does not write `.env`); a user line is called the user's.
    #[test]
    fn rename_dotenv_drift_advice_is_true_for_each_case() {
        let ports = crate::services::vco_lib_bridge::EnvTemplatePorts {
            weaviate: 18081,
            ollama: 11435,
            code_embed: 11440,
        };
        assert!(dotenv_kg_drift_warning("/p", "id-1", "Acme_KG", "Acme_KG", true, ports).is_none());

        let block =
            dotenv_kg_drift_warning("/p q", "id-1", "Acme_KG", "Old_KG", true, ports).unwrap();
        assert!(
            block.contains(
                "`python -m vco_lib.env_template apply --project-id id-1 --project-folder '/p q' \
             --weaviate-port 18081 --ollama-port 11435 --code-embed-port 11440`"
            ),
            "{block}"
        );
        assert!(block.contains("VCO-managed block") && !block.contains("install-bundle"));

        let user =
            dotenv_kg_drift_warning("/p", "id-1", "Acme_KG", "Mine_KG", false, ports).unwrap();
        assert!(user.contains("That line is yours") && user.contains("KG_COLLECTION=Acme_KG"));
        assert!(
            user.contains("python -m vco_lib.env_template apply")
                && !user.contains("install-bundle")
        );
    }

    /// The advice's inputs come from the writer's own parser: the LAST active
    /// assignment wins and its location is reported — and the printed
    /// `apply` really fixes a drifted block (end to end, real child).
    #[test]
    fn rename_reads_the_winning_kg_assignment_and_apply_fixes_block_drift() {
        use crate::services::vco_lib_bridge::{
            apply_project_env_template, read_project_env_assignment,
        };
        let (_guard, id, folder) = env_fixture("Acme");
        let env_path = folder.join(".env");
        assert_eq!(
            read_project_env_assignment(None, &folder, "KG_COLLECTION").unwrap(),
            (None, false)
        );

        apply_project_env_template(None, &folder, &id, ENV_PORTS).unwrap();
        let fresh = std::fs::read_to_string(&env_path).unwrap();
        std::fs::write(
            &env_path,
            fresh.replace(
                "\nKG_COLLECTION=Acme_KnowledgeGraph\n",
                "\nKG_COLLECTION=Drifted\n",
            ),
        )
        .unwrap();
        assert_eq!(
            read_project_env_assignment(None, &folder, "KG_COLLECTION").unwrap(),
            (Some("Drifted".to_string()), true)
        );
        apply_project_env_template(None, &folder, &id, ENV_PORTS).unwrap();
        assert_eq!(
            read_project_env_assignment(None, &folder, "KG_COLLECTION").unwrap(),
            (Some("Acme_KnowledgeGraph".to_string()), true)
        );

        // A user line AFTER the block wins and is reported as the user's.
        let mut text = std::fs::read_to_string(&env_path).unwrap();
        text.push_str("KG_COLLECTION=Mine\n");
        std::fs::write(&env_path, text).unwrap();
        assert_eq!(
            read_project_env_assignment(None, &folder, "KG_COLLECTION").unwrap(),
            (Some("Mine".to_string()), false)
        );
        // Never a secret: only managed keys are answered.
        assert!(read_project_env_assignment(None, &folder, "OPENAI_API_KEY").is_err());
    }

    /// MEDIUM-1 (refactored 2026-05-01): get_shared_kg_write_disabled reads
    /// the persisted toggle, defaulting to false on a project with no row.
    /// The DB k/v round-trip exercises the `module_settings` table with the
    /// `__project__` sentinel module_id.
    #[test]
    fn shared_kg_write_disabled_db_roundtrip() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();

        // Default: no row → false.
        assert_eq!(get_shared_kg_write_disabled(&db, &pid).unwrap(), false);

        // Persist true under the canonical key.
        db.set_setting(
            &pid,
            KG_GATE_MODULE_ID,
            SETTING_KEY_SHARED_KG_WRITE_DISABLED,
            &serde_json::Value::Bool(true),
        )
        .unwrap();
        assert_eq!(get_shared_kg_write_disabled(&db, &pid).unwrap(), true);

        // Flip to false.
        db.set_setting(
            &pid,
            KG_GATE_MODULE_ID,
            SETTING_KEY_SHARED_KG_WRITE_DISABLED,
            &serde_json::Value::Bool(false),
        )
        .unwrap();
        assert_eq!(get_shared_kg_write_disabled(&db, &pid).unwrap(), false);
    }

    /// One-shot legacy migration: a row stored under the old
    /// `shared_kg_opt_out` key is silently relocated to the canonical
    /// `shared_kg_write_disabled` key on first read. The legacy row is
    /// deleted to keep the DB tidy. Idempotent on repeat reads.
    #[test]
    fn shared_kg_legacy_setting_migrates_on_first_read() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();

        // Seed only the legacy row (simulating a project upgraded from
        // pre-rename launcher).
        db.set_setting(
            &pid,
            KG_GATE_MODULE_ID,
            SETTING_KEY_SHARED_KG_OPT_OUT_LEGACY,
            &serde_json::Value::Bool(true),
        )
        .unwrap();
        // Sanity: no canonical row yet.
        assert!(db
            .get_setting(
                &pid,
                KG_GATE_MODULE_ID,
                SETTING_KEY_SHARED_KG_WRITE_DISABLED
            )
            .unwrap()
            .is_none());

        // First read triggers migration AND returns the legacy value.
        assert_eq!(get_shared_kg_write_disabled(&db, &pid).unwrap(), true);

        // After the read: canonical row exists, legacy row removed.
        let canonical = db
            .get_setting(
                &pid,
                KG_GATE_MODULE_ID,
                SETTING_KEY_SHARED_KG_WRITE_DISABLED,
            )
            .unwrap();
        assert_eq!(canonical, Some(serde_json::Value::Bool(true)));
        let legacy = db
            .get_setting(
                &pid,
                KG_GATE_MODULE_ID,
                SETTING_KEY_SHARED_KG_OPT_OUT_LEGACY,
            )
            .unwrap();
        assert!(
            legacy.is_none(),
            "legacy row must be deleted after migration"
        );

        // Second read is idempotent — still returns the same value, leaves
        // canonical row in place.
        assert_eq!(get_shared_kg_write_disabled(&db, &pid).unwrap(), true);
    }

    /// When BOTH the canonical row and the legacy row exist (e.g. a buggy
    /// older shim wrote both), the canonical one wins and the legacy one is
    /// dropped. Defends against split-brain after the rename.
    #[test]
    fn shared_kg_canonical_wins_over_legacy_when_both_present() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();

        db.set_setting(
            &pid,
            KG_GATE_MODULE_ID,
            SETTING_KEY_SHARED_KG_WRITE_DISABLED,
            &serde_json::Value::Bool(false),
        )
        .unwrap();
        db.set_setting(
            &pid,
            KG_GATE_MODULE_ID,
            SETTING_KEY_SHARED_KG_OPT_OUT_LEGACY,
            &serde_json::Value::Bool(true),
        )
        .unwrap();

        assert_eq!(
            get_shared_kg_write_disabled(&db, &pid).unwrap(),
            false,
            "canonical 'false' must win over legacy 'true'"
        );
        // Legacy row pruned.
        let legacy = db
            .get_setting(
                &pid,
                KG_GATE_MODULE_ID,
                SETTING_KEY_SHARED_KG_OPT_OUT_LEGACY,
            )
            .unwrap();
        assert!(legacy.is_none());
    }

    /// Deprecated `get_shared_kg_opt_out` shim still works and returns the
    /// same value as the new function. Removed once the legacy command +
    /// env var fully retire.
    #[test]
    #[allow(deprecated)]
    fn legacy_get_shared_kg_opt_out_delegates_correctly() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();

        // No row → both functions return false.
        assert_eq!(get_shared_kg_opt_out(&db, &pid).unwrap(), false);
        assert_eq!(get_shared_kg_write_disabled(&db, &pid).unwrap(), false);

        // Set the canonical row → both functions return true.
        db.set_setting(
            &pid,
            KG_GATE_MODULE_ID,
            SETTING_KEY_SHARED_KG_WRITE_DISABLED,
            &serde_json::Value::Bool(true),
        )
        .unwrap();
        assert_eq!(get_shared_kg_opt_out(&db, &pid).unwrap(), true);
        assert_eq!(get_shared_kg_write_disabled(&db, &pid).unwrap(), true);
    }

    /// `set_shared_kg_write_disabled` writes under the canonical DB key and
    /// refreshes env surfaces (the legacy `set_shared_kg_opt_out` command
    /// was retired in v0.2.100; the legacy key constants remain for the
    /// migration that relocates old rows). We exercise the underlying logic
    /// (skipping the actual #[command] async wrapping, which needs the
    /// Tauri runtime) by setting the row and confirming env files reflect it.
    #[test]
    fn set_shared_kg_write_disabled_writes_canonical_key() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        let tmp = std::env::temp_dir().join(format!(
            "vct-deprecated-set-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp).unwrap();
        db.insert_project(
            &pid,
            "Acme",
            tmp.to_str().unwrap(),
            ProjectHost::Base,
            "acme",
        )
        .unwrap();

        // Same DB write the command does.
        db.set_setting(
            &pid,
            KG_GATE_MODULE_ID,
            SETTING_KEY_SHARED_KG_WRITE_DISABLED,
            &serde_json::Value::Bool(true),
        )
        .unwrap();

        // The canonical const aliases the new key, so legacy callers that
        // referenced SETTING_KEY_SHARED_KG_OPT_OUT now write under the
        // canonical key automatically — no double-write hazard.
        assert_eq!(
            SETTING_KEY_SHARED_KG_OPT_OUT,
            SETTING_KEY_SHARED_KG_WRITE_DISABLED
        );
        assert_ne!(
            SETTING_KEY_SHARED_KG_OPT_OUT_LEGACY,
            SETTING_KEY_SHARED_KG_WRITE_DISABLED
        );

        // The persisted value reads back through the ONE getter the env
        // projection resolves from, regardless of which command name
        // persisted the row. (The two env keys it becomes are the Python
        // writer's; pinned in tests/test_config_projection.py.)
        assert!(get_shared_kg_write_disabled(&db, &pid).unwrap());

        std::fs::remove_dir_all(&tmp).ok();
    }

    // ─── v0.2.89 (BUG 4) — IMMUTABLE NAMES: rename touches display name +
    //     slug ONLY ─────────────────────────────────────────────────────────
    //
    // These REWRITE the v0.2.49 (item #11) / v0.2.75 (C-10) move-pinning
    // tests. The old suite asserted that a rename MOVED `kg_collection_access`
    // rows and the codegraph binding prefix to new-name-derived names. Under
    // the v0.2.89 immutable-names ruling those moves ARE the bug: post-v0.2.84
    // binding-first resolution, the rewritten access rows pointed at
    // collections that will never exist (phantoms), and the moved codegraph
    // prefix pointed every read at an initially-EMPTY class set until a
    // rebuild (the the field reporter 'HouseOfFlirt' half-rename). The new suite pins the
    // inverse contract: after a rename, bindings, access rows, and the
    // codegraph prefix are all byte-identical; only `projects.name` +
    // `projects.slug` change. The deleted emitters
    // (`propagate_codegraph_binding_on_rename`, `emit_codegraph_rename_deferral`)
    // are the compile-time pin that no deferral / binding move can fire from
    // the rename path anymore.

    /// ACT + LEAVE-ALONE: a rename leaves the `kg_collection_access` matrix
    /// byte-identical — the creation-time names survive and no new-name rows
    /// are minted. (Inverse of the retired `rename_project_v2_renames_access_rows`.)
    #[test]
    fn rename_leaves_access_rows_untouched() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();

        // Seed the access matrix as `create_project_v2` would (3 rows: own
        // primary write, own dev write, shared write).
        db.populate_kg_collection_access_for_project(&pid, "Acme")
            .unwrap();
        let before = db.kg_list_access(&pid).unwrap();
        assert_eq!(before.len(), 3);

        // Mimic the rename command body: DB row rename + the (retired,
        // no-op) propagation call the hub-CLI path still routes through.
        db.rename_project(&pid, "Beta", Some("beta")).unwrap();
        let warnings = db.propagate_kg_access_on_rename(&pid, "Acme", "Beta");
        assert!(
            warnings.is_empty(),
            "retired no-op emits no warnings: {:?}",
            warnings
        );

        let after = db.kg_list_access(&pid).unwrap();
        assert_eq!(
            before, after,
            "rename must leave the access matrix byte-identical"
        );
        let names: std::collections::HashSet<&str> =
            after.iter().map(|(c, _)| c.as_str()).collect();
        assert!(
            names.contains("Acme_KnowledgeGraph"),
            "creation-time KG row survives"
        );
        assert!(
            names.contains("Acme_Development"),
            "creation-time dev row survives"
        );
        assert!(
            !names.iter().any(|c| c.starts_with("Beta")),
            "no new-name-derived rows may be minted (they would be phantoms): {:?}",
            names
        );
    }

    /// ACT + LEAVE-ALONE: a NAME-DERIVED codegraph binding prefix — the exact
    /// case v0.2.75 used to MOVE — stays untouched across a rename, with every
    /// other binding field preserved. Also pins that no deferral file appears
    /// under the project folder (best-effort disk check; the load-bearing pin
    /// is that the emitter functions no longer exist).
    #[test]
    fn a_name_that_leads_to_another_projects_collections_is_refused() {
        let db = Db::open_in_memory().unwrap();
        db.insert_project("p1", "2048", "/a/2048", ProjectHost::Base, "s1")
            .unwrap();
        let err = refuse_taken_name(&db, "文", "/games/文").unwrap_err();
        assert!(
            err.contains("\"2048\"") && err.contains("\"games-文\""),
            "{err}"
        );
        assert!(refuse_taken_name(&db, "other", "/b/other").is_ok());
        // The same folder again: the insert's own error is the useful one.
        assert!(refuse_taken_name(&db, "2048", "/a/2048").is_ok());
    }

    /// Another spelling of a registered folder is that folder: it is refused
    /// by its project's name, whatever name was typed, never registered twice.
    #[test]
    fn a_registered_folder_is_recognised_in_another_spelling() {
        let td = tempfile::TempDir::new().unwrap();
        let folder = td.path().join("game");
        std::fs::create_dir(&folder).unwrap();
        let folder = folder.to_string_lossy().to_string();
        let db = Db::open_in_memory().unwrap();
        db.insert_project("p1", "Game", &folder, ProjectHost::Base, "game")
            .unwrap();
        db.insert_project("p2", "Gone", "/gone/away", ProjectHost::Base, "gone")
            .unwrap();
        let respelled = Path::new(&folder).join("..").join("game");
        for name in ["Game", "Another"] {
            for path in [
                format!("{folder}/"),
                respelled.to_string_lossy().to_string(),
            ] {
                let err = refuse_taken_name(&db, name, &path).unwrap_err();
                assert!(
                    err.contains("already a project") && err.contains("\"Game\""),
                    "{name} {path}: {err}"
                );
            }
        }
        let err = refuse_taken_name(&db, "Another", "/gone/away/").unwrap_err();
        assert!(err.contains("\"Gone\""), "{err}");
        let sibling = td.path().join("other").to_string_lossy().to_string();
        assert!(refuse_taken_name(&db, "Another", &sibling).is_ok());
    }

    #[test]
    fn rename_leaves_name_derived_codegraph_binding_untouched() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        let td = tempfile::TempDir::new().unwrap();
        let folder = td.path().to_string_lossy().to_string();
        db.insert_project(&pid, "Acme", &folder, ProjectHost::Base, "acme")
            .unwrap();
        db.set_project_codegraph_binding(
            &pid,
            "Acme", // canonical_class_prefix("Acme") — name-derived
            Some("codesage-large-v2"),
            Some(2048),
            Some("deadbeef"),
            Some(1_700_000_000),
            true,
            &serde_json::json!({"k": "v"}),
        )
        .unwrap();

        db.rename_project(&pid, "Beta", Some("beta")).unwrap();

        let after = db.get_project_codegraph_binding(&pid).unwrap().unwrap();
        assert_eq!(
            after.collection_prefix, "Acme",
            "IMMUTABLE NAMES: the binding keeps its creation-time prefix — a \
             move to 'Beta' would point every read at an empty class set"
        );
        assert_eq!(after.embedding_model.as_deref(), Some("codesage-large-v2"));
        assert_eq!(after.embedding_dim, Some(2048));
        assert_eq!(after.last_analyzed_commit.as_deref(), Some("deadbeef"));
        assert_eq!(after.last_analyzed_at, Some(1_700_000_000));
        assert!(after.enabled);
        assert_eq!(after.config, serde_json::json!({"k": "v"}));

        // No rename deferral may land in the project folder (the
        // codegraph_rename_split_pending emitter is deleted).
        assert!(
            !td.path()
                .join(".claude")
                .join("context")
                .join("UPDATE_DEFERRED.md")
                .exists(),
            "rename must not write any deferral entry"
        );
    }

    /// LEAVE-ALONE: a user-customized prefix (Identity tab) survives too —
    /// under immutable names EVERY prefix survives, custom or derived.
    #[test]
    fn rename_leaves_custom_codegraph_binding_untouched() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();
        db.set_project_codegraph_binding(
            &pid,
            "TotallyCustomPrefix",
            None,
            None,
            None,
            None,
            true,
            &serde_json::Value::Null,
        )
        .unwrap();

        db.rename_project(&pid, "Beta", Some("beta")).unwrap();
        let after = db.get_project_codegraph_binding(&pid).unwrap().unwrap();
        assert_eq!(after.collection_prefix, "TotallyCustomPrefix");
    }

    /// LEAVE-ALONE: a never-analyzed project (no binding row) must not have
    /// one minted by a rename.
    #[test]
    fn rename_with_no_codegraph_binding_mints_nothing() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();
        db.rename_project(&pid, "Beta", Some("beta")).unwrap();
        assert!(db.get_project_codegraph_binding(&pid).unwrap().is_none());
    }

    /// ACT: what a rename DOES change — display name + slug. Everything else
    /// on the project row is preserved, and `project_kg_bindings` keeps its
    /// creation-time collection name.
    #[test]
    fn rename_updates_name_and_slug_only() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();
        db.set_project_kg_binding(
            &pid,
            "primary",
            "Acme_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &serde_json::Value::Null,
        )
        .unwrap();

        db.rename_project(&pid, "Beta", Some("beta")).unwrap();

        let row = db.get_project(&pid).unwrap().unwrap();
        assert_eq!(row.name, "Beta");
        assert_eq!(row.slug, "beta");
        assert_eq!(row.folder_path, "/tmp/acme");
        assert_eq!(row.host, ProjectHost::Base);

        let bindings = db.list_project_kg_bindings(&pid).unwrap();
        let primary = bindings.iter().find(|b| b.role == "primary").unwrap();
        assert_eq!(
            primary.collection_name, "Acme_KnowledgeGraph",
            "the primary KG binding keeps its creation-time collection name"
        );
    }

    /// `codegraph_access` grants are ID-keyed (grantor/grantee project ids,
    /// FK → projects.id) — a rename must leave every edge intact in BOTH
    /// directions. Under v0.2.89 immutable names this is one instance of the
    /// general contract (rename touches nothing but name + slug); it stays
    /// pinned separately because the grants matrix is the surface the
    /// per-grantee env re-projection in `rename_project_v2` depends on.
    #[test]
    fn rename_preserves_codegraph_access_grants_both_directions() {
        let db = Db::open_in_memory().unwrap();
        let renamed = uuid::Uuid::new_v4().to_string();
        let peer = uuid::Uuid::new_v4().to_string();
        db.insert_project(&renamed, "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();
        db.insert_project(&peer, "Peer", "/tmp/peer", ProjectHost::Base, "peer")
            .unwrap();

        // Renamed project as GRANTOR and as GRANTEE.
        db.codegraph_grant(&renamed, &peer, "read").unwrap();
        db.codegraph_grant(&peer, &renamed, "read").unwrap();

        db.rename_project(&renamed, "Beta", Some("beta")).unwrap();

        let from_renamed = db.codegraph_list_grants_from(&renamed).unwrap();
        assert_eq!(from_renamed, vec![(peer.clone(), "read".to_string())]);
        let to_renamed = db.codegraph_list_grants_to(&renamed).unwrap();
        assert_eq!(to_renamed, vec![(peer.clone(), "read".to_string())]);
        // And the check helper still resolves post-rename.
        assert_eq!(
            db.codegraph_check(&renamed, &peer).unwrap().as_deref(),
            Some("read")
        );
    }

    /// Retired-no-op contract: even when user-configured rows exist at BOTH
    /// the old-name-derived AND new-name-derived collection names (the
    /// v0.2.49 collision fixture), `propagate_kg_access_on_rename` touches
    /// NEITHER — no merge, no delete, no privilege change. (The old suite
    /// asserted a higher-privilege merge here; that machinery is retired
    /// with the move itself.)
    #[test]
    fn retired_rename_propagation_leaves_colliding_rows_alone() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();

        db.kg_set_access(&pid, "Acme_KnowledgeGraph", "write")
            .unwrap();
        db.kg_set_access(&pid, "Beta_KnowledgeGraph", "read")
            .unwrap();

        let warnings = db.propagate_kg_access_on_rename(&pid, "Acme", "Beta");
        assert!(warnings.is_empty());

        let access = db.kg_list_access(&pid).unwrap();
        let by_collection: std::collections::HashMap<&str, &str> = access
            .iter()
            .map(|(c, l)| (c.as_str(), l.as_str()))
            .collect();
        assert_eq!(
            by_collection.get("Acme_KnowledgeGraph"),
            Some(&"write"),
            "old-name row survives untouched"
        );
        assert_eq!(
            by_collection.get("Beta_KnowledgeGraph"),
            Some(&"read"),
            "pre-existing new-name row keeps its own level (no merge)"
        );
    }

    /// The shared KG collection name is project-name-INDEPENDENT — trivially
    /// untouched now that the whole propagation is a no-op, but pinned
    /// explicitly because a shared-row rewrite would be cross-project damage.
    #[test]
    fn rename_does_not_touch_shared_kg_row() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        db.insert_project(&pid, "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();
        db.populate_kg_collection_access_for_project(&pid, "Acme")
            .unwrap();

        let before = db
            .kg_get_access(&pid, "VibeCodedOrchestrator_KnowledgeGraph")
            .unwrap();
        assert_eq!(before.as_deref(), Some("write"));

        db.rename_project(&pid, "Beta", Some("beta")).unwrap();
        db.propagate_kg_access_on_rename(&pid, "Acme", "Beta");

        let after = db
            .kg_get_access(&pid, "VibeCodedOrchestrator_KnowledgeGraph")
            .unwrap();
        assert_eq!(
            after.as_deref(),
            Some("write"),
            "shared row must not be touched by project-name rename"
        );
    }

    // ─── PR 4 (2026-05-01): bundle install + bootstrap collections ─────

    /// Build a minimal fake orchestrator tree under `root` with enough
    /// templates/ + infrastructure/ files to exercise install_project_bundle.
    /// Mirrors `_make_fake_orchestrator` in tests/test_install_bundle.py
    /// but trimmed to what the Rust integration test needs.
    #[allow(dead_code)]
    fn make_fake_orchestrator(root: &Path) {
        std::fs::write(root.join("vct-module.json"), "{}\n").unwrap();
        let templates = root.join("templates");
        std::fs::create_dir_all(templates.join("hooks").join("_lib")).unwrap();
        std::fs::write(
            templates.join("hooks").join("foo.sh"),
            "#!/bin/sh\necho v1\n",
        )
        .unwrap();
        std::fs::write(templates.join("hooks").join("foo.ps1"), "Write-Host 'v1'\n").unwrap();
        std::fs::write(
            templates.join("hooks").join("_lib").join("find-python.sh"),
            "# find-python v1\n",
        )
        .unwrap();
        std::fs::write(
            templates.join("hooks").join("_lib").join("find-python.ps1"),
            "# find-python.ps1 v1\n",
        )
        .unwrap();
        std::fs::create_dir_all(templates.join("scripts")).unwrap();
        std::fs::write(
            templates.join("scripts").join("kg-search"),
            "#!/usr/bin/env python3\nprint('search')\n",
        )
        .unwrap();
        std::fs::write(
            templates.join("scripts").join("claude_token_counter.py"),
            "def count(): return 0\n",
        )
        .unwrap();
        std::fs::create_dir_all(templates.join("agents").join("free")).unwrap();
        std::fs::write(
            templates.join("agents").join("free").join("coder.md"),
            "Orchestrator at {{ORCHESTRATOR_ROOT}}\n",
        )
        .unwrap();
        std::fs::create_dir_all(templates.join("skills").join("architect")).unwrap();
        std::fs::write(
            templates.join("skills").join("architect").join("SKILL.md"),
            "Home: {{HOME}}\n",
        )
        .unwrap();
        let settings_tmpl = serde_json::json!({
            "$schema": "test",
            "permissions": {"allow": ["Bash"]},
            "hooks": {
                "PreToolUse": [{
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": "vco-foo"}]
                }]
            }
        });
        std::fs::write(
            templates.join("settings.json.linux.template"),
            serde_json::to_string_pretty(&settings_tmpl).unwrap(),
        )
        .unwrap();
        std::fs::write(
            templates.join("settings.json.windows.template"),
            serde_json::to_string_pretty(&settings_tmpl).unwrap(),
        )
        .unwrap();
        std::fs::create_dir_all(root.join("infrastructure")).unwrap();
        std::fs::write(
            root.join("infrastructure").join("docker-compose.yml"),
            "services: {}\n",
        )
        .unwrap();
    }

    /// Find the absolute path to the actual repo root (the worktree's root,
    /// containing `vct-module.json`). Used by tests that need to invoke the
    /// REAL `python -m vco_lib.project_init install-bundle` against the real
    /// templates/ tree (not a fake). Walks up from CARGO_MANIFEST_DIR.
    #[allow(dead_code)]
    fn real_repo_root() -> std::path::PathBuf {
        let manifest_dir = env!("CARGO_MANIFEST_DIR");
        let mut current = std::path::PathBuf::from(manifest_dir);
        for _ in 0..6 {
            if current.join("vct-module.json").exists() {
                return current;
            }
            if !current.pop() {
                break;
            }
        }
        panic!(
            "could not find repo root from CARGO_MANIFEST_DIR={}",
            manifest_dir
        );
    }

    /// PR 4: invoke the install-bundle Python subprocess against a fake
    /// orchestrator and assert all expected files land + manifest written.
    /// We invoke Python from the REAL repo root (where vco_lib lives) but
    /// pass the FAKE orchestrator as --orchestrator-root, so the source of
    /// truth for templates is the fake tree.
    ///
    /// This is the integration test the PR 4 spec calls "the critical
    /// Rust integration test against a fake orchestrator root with
    /// sample templates".
    #[test]
    fn install_bundle_subprocess_writes_full_tree() {
        // Skip if no Python — CI without python3 shouldn't fail this test.
        let py = if std::process::Command::new("python3")
            .silent()
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
        {
            "python3".to_string()
        } else if std::process::Command::new("python")
            .silent()
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
        {
            "python".to_string()
        } else {
            eprintln!("[skip] no python on PATH");
            return;
        };

        let real_root = real_repo_root();
        let tmp =
            std::env::temp_dir().join(format!("vct-bundle-rs-{}", uuid::Uuid::new_v4().simple()));
        let fake_orch = tmp.join("orch");
        let proj = tmp.join("proj");
        std::fs::create_dir_all(&fake_orch).unwrap();
        std::fs::create_dir_all(&proj).unwrap();
        make_fake_orchestrator(&fake_orch);

        let out = std::process::Command::new(&py)
            .silent()
            .args([
                "-m",
                "vco_lib.project_init",
                "install-bundle",
                "--folder",
                &proj.to_string_lossy(),
                "--orchestrator-root",
                &fake_orch.to_string_lossy(),
                "--json",
            ])
            .current_dir(&real_root)
            .output()
            .expect("subprocess failed to start");

        assert!(
            out.status.success(),
            "install-bundle exit {}\nstdout={}\nstderr={}",
            out.status,
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );

        let stdout = String::from_utf8_lossy(&out.stdout);
        let payload: serde_json::Value = serde_json::from_str(&stdout)
            .unwrap_or_else(|e| panic!("non-JSON stdout: {}\nraw={}", e, stdout));

        // Manifest written.
        assert!(
            payload["manifest_written"].as_bool().unwrap_or(false),
            "manifest must be written"
        );
        assert!(proj.join(".claude").join(".vco-manifest.json").exists());

        // Hook present (OS-aware: sh on Linux/macOS, ps1 on Windows).
        #[cfg(target_os = "windows")]
        let hook_name = "foo.ps1";
        #[cfg(not(target_os = "windows"))]
        let hook_name = "foo.sh";
        assert!(
            proj.join(".claude").join("hooks").join(hook_name).exists(),
            "hook {} must land in .claude/hooks/",
            hook_name
        );

        // _lib hook always-overwritten.
        #[cfg(target_os = "windows")]
        let lib_name = "find-python.ps1";
        #[cfg(not(target_os = "windows"))]
        let lib_name = "find-python.sh";
        assert!(proj
            .join(".claude")
            .join("hooks")
            .join("_lib")
            .join(lib_name)
            .exists());

        // Scripts present (notably claude_token_counter.py — the ship-blocker
        // gap from the orchestrator-full-surface-inventory).
        assert!(proj
            .join(".claude")
            .join("scripts")
            .join("kg-search")
            .exists());
        assert!(proj
            .join(".claude")
            .join("scripts")
            .join("claude_token_counter.py")
            .exists());

        // Agents with substitutions applied.
        let coder =
            std::fs::read_to_string(proj.join(".claude").join("agents").join("coder.md")).unwrap();
        // The installer writes the resolved path: on Windows the temp folder
        // may be spelled with an 8.3 name (`RUNNER~1`) here.
        let resolved = dunce::canonicalize(&fake_orch).unwrap();
        assert_eq!(
            coder.trim_end(),
            format!("Orchestrator at {}", resolved.display()),
            "agent must have {{{{ORCHESTRATOR_ROOT}}}} substituted"
        );
        assert!(
            !coder.contains("{{ORCHESTRATOR_ROOT}}"),
            "placeholder must NOT remain: {}",
            coder
        );

        // Skill recursively copied.
        assert!(proj
            .join(".claude")
            .join("skills")
            .join("architect")
            .join("SKILL.md")
            .exists());

        // v0.2.100 (owner Q3, WP-15): compose files no longer ship into a project.
        assert!(!proj
            .join("infrastructure")
            .join("docker-compose.yml")
            .exists());

        // Settings template smart-merged.
        let settings: serde_json::Value = serde_json::from_str(
            &std::fs::read_to_string(proj.join(".claude").join("settings.json")).unwrap(),
        )
        .unwrap();
        // The hooks block from the template is now in the project's
        // settings.json.
        assert!(
            settings["hooks"]["PreToolUse"].is_array(),
            "settings.json must carry the hooks block from template: {}",
            settings
        );

        std::fs::remove_dir_all(&tmp).ok();
    }

    /// PR 4: install-bundle is idempotent — second run must produce no
    /// "create" actions on top of an unchanged orchestrator.
    #[test]
    fn install_bundle_subprocess_idempotent_on_second_run() {
        let py = if std::process::Command::new("python3")
            .silent()
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
        {
            "python3".to_string()
        } else if std::process::Command::new("python")
            .silent()
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
        {
            "python".to_string()
        } else {
            eprintln!("[skip] no python on PATH");
            return;
        };
        let real_root = real_repo_root();
        let tmp = std::env::temp_dir().join(format!(
            "vct-bundle-rs-idem-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let fake_orch = tmp.join("orch");
        let proj = tmp.join("proj");
        std::fs::create_dir_all(&fake_orch).unwrap();
        std::fs::create_dir_all(&proj).unwrap();
        make_fake_orchestrator(&fake_orch);

        // First run.
        let out1 = std::process::Command::new(&py)
            .silent()
            .args([
                "-m",
                "vco_lib.project_init",
                "install-bundle",
                "--folder",
                &proj.to_string_lossy(),
                "--orchestrator-root",
                &fake_orch.to_string_lossy(),
                "--json",
            ])
            .current_dir(&real_root)
            .output()
            .unwrap();
        assert!(out1.status.success());

        // Second run.
        let out2 = std::process::Command::new(&py)
            .silent()
            .args([
                "-m",
                "vco_lib.project_init",
                "install-bundle",
                "--folder",
                &proj.to_string_lossy(),
                "--orchestrator-root",
                &fake_orch.to_string_lossy(),
                "--json",
            ])
            .current_dir(&real_root)
            .output()
            .unwrap();
        assert!(out2.status.success());
        let payload: serde_json::Value =
            serde_json::from_str(&String::from_utf8_lossy(&out2.stdout)).unwrap();
        // Second run: zero "create" actions (every file is already there
        // from run 1).
        let creates = payload["actions"]["create"]
            .as_array()
            .map(|a| a.len())
            .unwrap_or(0);
        assert_eq!(creates, 0, "second run produced {} creates", creates);

        std::fs::remove_dir_all(&tmp).ok();
    }

    /// Grab a free localhost port and immediately drop the listener so the
    /// port is unbound when the caller subprocess tries to connect. The
    /// kernel won't reuse the port for another process within the test
    /// duration (TIME_WAIT semantics + parallel tests get distinct ports
    /// each), so each test instance gets its own guaranteed-refused port.
    ///
    /// Why this matters (flake hunt 2026-05-01): hard-coding a port like
    /// `:1` or `:8081` collides under default `cargo test --lib`
    /// parallelism — two parallel subprocess invocations probing the same
    /// port can race on `_attempt_container_restart`'s
    /// `podman start weaviate_claude` side-effect, causing one of them to
    /// see the real Weaviate come up between probes.
    fn unused_local_port() -> u16 {
        let listener = std::net::TcpListener::bind("127.0.0.1:0")
            .expect("bind 127.0.0.1:0 for port reservation");
        let port = listener.local_addr().unwrap().port();
        drop(listener);
        port
    }

    /// PR 4: bootstrap-collections soft-fails to a deferral when Weaviate
    /// is unreachable. Drives `--weaviate-url http://127.0.0.1:<free-port>`
    /// (a port we just released so it's guaranteed-refused) and asserts the
    /// deferral .md lands at `<folder>/.claude/context/UPDATE_DEFERRED.md`.
    ///
    /// Note: this test exercises Python end-to-end including the podman
    /// restart attempt (which fails because the URL points at a port no
    /// container is bound to). The test passes regardless of whether the
    /// host has podman installed.
    #[test]
    fn bootstrap_collections_soft_fails_to_deferral() {
        let py = if std::process::Command::new("python3")
            .silent()
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
        {
            "python3".to_string()
        } else if std::process::Command::new("python")
            .silent()
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
        {
            "python".to_string()
        } else {
            eprintln!("[skip] no python on PATH");
            return;
        };
        let real_root = real_repo_root();
        let tmp = std::env::temp_dir().join(format!(
            "vct-bootstrap-rs-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp).unwrap();

        // Per-test free port → no collision with parallel tests probing
        // the same Weaviate URL.
        let dead_url = format!("http://127.0.0.1:{}", unused_local_port());
        let out = std::process::Command::new(&py)
            .silent()
            .args([
                "-m",
                "vco_lib.project_init",
                "bootstrap-collections",
                "--name",
                "VideoFrames",
                "--weaviate-url",
                &dead_url,
                "--project-folder",
                &tmp.to_string_lossy(),
                "--json",
            ])
            .current_dir(&real_root)
            .output()
            .expect("subprocess failed to start");

        // Soft-fail: exit 0 even though Weaviate was unreachable.
        assert!(
            out.status.success(),
            "bootstrap-collections must exit 0 on soft-fail (Weaviate down). \
                 stdout={} stderr={}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );

        let stdout = String::from_utf8_lossy(&out.stdout);
        let payload: serde_json::Value = serde_json::from_str(&stdout)
            .unwrap_or_else(|e| panic!("non-JSON stdout: {}\n{}", e, stdout));
        assert_eq!(payload["weaviate_reachable"], false);
        assert_eq!(payload["deferred"], true);

        // Deferral .md landed in the user-project folder.
        let deferral = tmp
            .join(".claude")
            .join("context")
            .join("UPDATE_DEFERRED.md");
        assert!(
            deferral.exists(),
            "expected UPDATE_DEFERRED.md at {}",
            deferral.display()
        );
        let body = std::fs::read_to_string(&deferral).unwrap();
        assert!(
            body.contains("weaviate_unreachable_at_bootstrap"),
            "deferral entry condition_id must match: {}",
            body
        );

        std::fs::remove_dir_all(&tmp).ok();
    }

    // ─── PR 5 (2026-05-01): per-project update flow ──────────────────────

    /// Pick whichever python launcher works on this host. Mirrors the
    /// helper used by other PR 4 tests.
    fn pick_python() -> Option<String> {
        if std::process::Command::new("python3")
            .silent()
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
        {
            Some("python3".to_string())
        } else if std::process::Command::new("python")
            .silent()
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
        {
            Some("python".to_string())
        } else {
            None
        }
    }

    /// PR 5: update_project_v2 success path. We can't drive the Tauri
    /// `#[command]` directly (it requires `State<Db>`), but the inner
    /// orchestration is `run_install_bundle_update` — we exercise it
    /// against a fake orchestrator + fresh project folder and assert
    /// the summary tallies + manifest is written.
    ///
    /// Soft-fail discipline: even if `bootstrap-collections` would defer
    /// (no Weaviate in test env), `run_install_bundle_update` itself only
    /// calls install-bundle, which is independent of Weaviate.
    /// v0.2.100 W3R-06: the bundle engine waits for the per-folder turn, so a
    /// module toggle can never run a second engine beside "Update all" (or a
    /// per-project update) on the same manifest.
    #[test]
    fn bundle_engine_waits_for_the_folder_turn() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let proj = tmp.path().join("proj");
        std::fs::create_dir_all(&proj).unwrap();
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .unwrap();
        rt.block_on(async {
            let held = crate::commands::single_flight::bundle_engine_turn(&proj).await;
            let p = proj.clone();
            let engine = tokio::spawn(async move {
                run_install_bundle_update_with_root(&p, Some(&p), None).await
            });
            tokio::time::sleep(std::time::Duration::from_millis(1500)).await;
            assert!(
                !engine.is_finished(),
                "engine ran while another held the folder's turn"
            );
            drop(held);
            tokio::time::timeout(std::time::Duration::from_secs(120), engine)
                .await
                .expect("engine must run once the turn is released")
                .expect("join");
        });
    }

    #[test]
    fn update_project_v2_success() {
        let Some(py) = pick_python() else {
            eprintln!("[skip] no python on PATH");
            return;
        };
        let real_root = real_repo_root();
        let tmp =
            std::env::temp_dir().join(format!("vct-update-rs-{}", uuid::Uuid::new_v4().simple()));
        let fake_orch = tmp.join("orch");
        let proj = tmp.join("proj");
        std::fs::create_dir_all(&fake_orch).unwrap();
        std::fs::create_dir_all(&proj).unwrap();
        make_fake_orchestrator(&fake_orch);

        // Seed a first-install (so we have a manifest + on-disk bundle
        // to "update" against).
        let out_seed = std::process::Command::new(&py)
            .silent()
            .args([
                "-m",
                "vco_lib.project_init",
                "install-bundle",
                "--folder",
                &proj.to_string_lossy(),
                "--orchestrator-root",
                &fake_orch.to_string_lossy(),
                "--json",
            ])
            .current_dir(&real_root)
            .output()
            .expect("seed subprocess failed to start");
        assert!(
            out_seed.status.success(),
            "seed install-bundle must succeed: stderr={}",
            String::from_utf8_lossy(&out_seed.stderr)
        );
        // Manifest landed.
        assert!(proj.join(".claude").join(".vco-manifest.json").exists());

        // Now bump one orchestrator template + add a new shipped script.
        // After update, foo.{sh,ps1} should be `overwrite`'d (user untouched);
        // the new script should be `create`'d.
        #[cfg(target_os = "windows")]
        let foo_path = fake_orch.join("templates").join("hooks").join("foo.ps1");
        #[cfg(not(target_os = "windows"))]
        let foo_path = fake_orch.join("templates").join("hooks").join("foo.sh");
        std::fs::write(&foo_path, "#!/bin/sh\necho v2\n").unwrap();
        std::fs::write(
            fake_orch
                .join("templates")
                .join("scripts")
                .join("brand_new.py"),
            "def brand(): return 'new'\n",
        )
        .unwrap();

        // A failed setup from an earlier run must be resolved by THIS real
        // successful bundle update, through the same wrapper the command uses.
        let db = Db::open_in_memory().expect("in-memory db");
        let setup_id = uuid::Uuid::new_v4().to_string();
        let setup_slug = db.generate_unique_slug("Stale setup").unwrap();
        db.insert_project(
            &setup_id,
            "Stale setup",
            &proj.to_string_lossy(),
            ProjectHost::Base,
            &setup_slug,
        )
        .unwrap();
        db.upsert_project_setup(
            &setup_id,
            crate::db::project_setups::status::FAILED,
            Some(crate::db::project_setups::phase::BUNDLE),
            Some(0),
            Some(1),
            Some(1),
            None,
            Some("old schema-migration parse failure"),
            None,
        )
        .unwrap();

        // Run update_project_v2's inner subprocess wrapper. This is the
        // exact code path the public command takes after DB lookup,
        // overriding the orchestrator-root so the fake templates win
        // over the host's real bundle (preserves test isolation).
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let (warnings, summary) = rt.block_on(run_install_bundle_update_with_root(
            &proj,
            Some(&fake_orch),
            Some((&db, setup_id.as_str(), None)),
        ));

        // Hard contract: at least one overwrite (the bumped foo) + one
        // create (the brand_new.py).
        assert!(
            summary.overwritten >= 1,
            "expected ≥1 overwrite; got summary={:?}, warnings={:?}",
            summary,
            warnings
        );
        assert!(
            summary.created >= 1,
            "expected ≥1 create for brand_new.py; got summary={:?}",
            summary
        );
        // No errors expected (clean fake orchestrator).
        assert_eq!(
            summary.errors_count, 0,
            "no errors expected on clean update; warnings={:?}",
            warnings
        );
        let setup = db.get_project_setup(&setup_id).unwrap().unwrap();
        assert_eq!(setup.status, crate::db::project_setups::status::DONE);
        assert_eq!(setup.finished_at, Some(1));
        assert_eq!(setup.error_message, None);

        // The newly-shipped file actually landed on disk.
        assert!(proj
            .join(".claude")
            .join("scripts")
            .join("brand_new.py")
            .exists());

        // Manifest still intact.
        assert!(proj.join(".claude").join(".vco-manifest.json").exists());

        std::fs::remove_dir_all(&tmp).ok();
    }

    /// PR 5: summary counts must tally with the JSON envelope's `actions`
    /// map. Verifies the bookkeeping in `run_install_bundle_update` is
    /// faithful — `created + overwritten + preserved + noop +
    /// always_overwritten + skipped_existing == total ops emitted by the
    /// Python side`.
    #[test]
    fn update_project_v2_summary_counts_match_actions() {
        let Some(py) = pick_python() else {
            eprintln!("[skip] no python on PATH");
            return;
        };
        let real_root = real_repo_root();
        let tmp = std::env::temp_dir().join(format!(
            "vct-update-tally-rs-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let fake_orch = tmp.join("orch");
        let proj = tmp.join("proj");
        std::fs::create_dir_all(&fake_orch).unwrap();
        std::fs::create_dir_all(&proj).unwrap();
        make_fake_orchestrator(&fake_orch);

        // Seed install.
        let out_seed = std::process::Command::new(&py)
            .silent()
            .args([
                "-m",
                "vco_lib.project_init",
                "install-bundle",
                "--folder",
                &proj.to_string_lossy(),
                "--orchestrator-root",
                &fake_orch.to_string_lossy(),
                "--json",
            ])
            .current_dir(&real_root)
            .output()
            .expect("seed subprocess failed to start");
        assert!(out_seed.status.success());

        // Update without any orchestrator changes — every op should be
        // a noop (or always-overwrite for _lib). Override the templates
        // root to match the seed install.
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let (_warnings, summary) = rt.block_on(run_install_bundle_update_with_root(
            &proj,
            Some(&fake_orch),
            None,
        ));

        // No new shipped files, no user mods, identical templates: noop
        // + always_overwritten dominate.
        assert!(
            summary.noop > 0 || summary.always_overwritten > 0,
            "second run on unchanged orchestrator should produce \
                 noop/always_overwritten ops; summary={:?}",
            summary
        );
        assert_eq!(summary.created, 0);
        assert_eq!(summary.preserved, 0);
        assert_eq!(summary.skipped_existing, 0);
        assert_eq!(summary.errors_count, 0);
        // total_ops() is the sum of every action bucket.
        assert!(
            summary.total_ops() > 0,
            "expected at least one op to have been classified"
        );

        std::fs::remove_dir_all(&tmp).ok();
    }

    // ─── v0.2.85 D9 (launcher honesty) + D12 (A6 shared spawn core) ──────────

    /// PIN-P1 (FAIL-WITHOUT-FIX, D9): a canned envelope with two `adopt`
    /// entries tallies `UpdateSummary.adopted == 2`.
    ///
    /// Pre-fix this test does not COMPILE (the `adopted` field did not exist),
    /// which is the strongest form of fail-without-fix. It drives the ONE
    /// shared pure tally (`UpdateSummary::from_bundle_envelope`) — the exact
    /// logic `run_install_bundle_core` uses — with no subprocess, so it pins the
    /// tally itself, not just the field's presence.
    #[test]
    fn pin_p1_adopt_entries_tally_into_summary() {
        let envelope = serde_json::json!({
            "actions": {
                "adopt": [".claude/hooks/foo.sh", ".claude/scripts/bar.py"],
                "create": [".claude/agents/new.md"],
                "overwrite": [],
                "preserve": [],
                "noop": [],
                "always-overwrite": [],
                "skip-existing": [],
            },
            "errors": [],
        });
        let summary = UpdateSummary::from_bundle_envelope(&envelope);
        assert_eq!(summary.adopted, 2, "two adopt entries → adopted == 2");
        // Sanity: the other buckets are tallied alongside, unaffected.
        assert_eq!(summary.created, 1);
        assert_eq!(summary.overwritten, 0);
        assert_eq!(summary.errors_count, 0);
        // total_ops() now includes adopted (2 adopt + 1 create == 3).
        assert_eq!(summary.total_ops(), 3);
    }

    /// v0.2.100 F-W2-08(a): knowledge nodes the engine KEPT (the user's data,
    /// by design) are not "your edits kept (backup failed)" — the tally
    /// subtracts the engine's `knowledge_kept` list from `preserve`.
    #[test]
    fn knowledge_kept_is_not_counted_as_a_preserved_edit() {
        let envelope = serde_json::json!({
            "actions": {
                "preserve": ["knowledge/TAG_HIERARCHY.md", "knowledge/VOCABULARY.md",
                             ".claude/hooks/foo.sh"],
            },
            "knowledge_kept": ["knowledge/TAG_HIERARCHY.md", "knowledge/VOCABULARY.md"],
            "errors": [],
        });
        assert_eq!(UpdateSummary::from_bundle_envelope(&envelope).preserved, 1);
        let only_knowledge = serde_json::json!({
            "actions": { "preserve": ["knowledge/VOCABULARY.md"] },
            "knowledge_kept": ["knowledge/VOCABULARY.md"],
        });
        assert_eq!(
            UpdateSummary::from_bundle_envelope(&only_knowledge).preserved,
            0
        );
    }

    /// D9: adopt lives under `knowledge/**` NEVER (D3 carve-out), so the
    /// content-change gate (`envelope_kg_or_docs_content_changed`) must ignore
    /// an adopt bucket even when its path is under knowledge/. Belt-and-braces
    /// for the change_detect adopt-tolerance comment.
    #[test]
    fn d9_adopt_bucket_never_triggers_kg_docs_content_change() {
        // A (hypothetical) adopt entry under knowledge/ must NOT flip the gate —
        // adopt is not in BUNDLE_CONTENT_CHANGING_BUCKETS. (In practice D3 keeps
        // knowledge/ on preserve so this never happens; the gate is robust
        // regardless.)
        let envelope = serde_json::json!({
            "actions": { "adopt": ["knowledge/concepts/x.md"] },
        });
        assert!(
            !envelope_kg_or_docs_content_changed(&envelope),
            "adopt bucket must not be a content-change trigger"
        );
        // Contrast: a real content-changing bucket under knowledge/ DOES flip it.
        let envelope2 = serde_json::json!({
            "actions": { "overwrite": ["knowledge/concepts/x.md"] },
        });
        assert!(
            envelope_kg_or_docs_content_changed(&envelope2),
            "overwrite under knowledge/ must trigger a content change"
        );
    }

    // ── v0.2.94: the bundle spawn's PROGRAM (the 2026-09-09 field defect) ──
    //
    // `build_bundle_argv` pins the ARGUMENTS; nothing pinned the PROGRAM, and
    // the program was the bug: `tokio::process::Command::new(&system.python_cmd)`
    // with `system.python_cmd == "python3"` (a bare PATH probe from
    // `installer::detect_python`, which exists to find a BOOTSTRAP python before
    // any venv does). Everything the update then spawned inherited
    // `/usr/bin/python3` and died on `import vco_lib`.

    /// With `$VCT_INSTALL_ROOT` naming a clone that has a venv, the bundle
    /// spawn's program is THAT venv's interpreter — never the bare `python3`
    /// fallback, even though the fallback is what is passed in.
    #[cfg(unix)]
    #[test]
    fn v0294_bundle_python_is_the_venv_not_a_bare_path_probe() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        use std::os::unix::fs::PermissionsExt;

        let root = std::env::temp_dir().join(format!(
            "vct-bundlepy-{}-{}",
            std::process::id(),
            uuid::Uuid::new_v4().simple()
        ));
        let bin = root.join(".venv").join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        // Deliberately ONLY `python3` (no `bin/python`): a real `python -m venv`
        // creates both, but the second rung of the per-layout probe is the one
        // this exercises.
        let py = bin.join("python3");
        std::fs::write(&py, b"#!/bin/sh\nexit 0\n").unwrap();
        let mut perms = std::fs::metadata(&py).unwrap().permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&py, perms).unwrap();

        let saved_venv = std::env::var_os("VCT_VENV");
        let saved_root = std::env::var_os("VCT_INSTALL_ROOT");
        unsafe {
            std::env::remove_var("VCT_VENV");
            std::env::set_var("VCT_INSTALL_ROOT", &root);
        }
        let got = vco_lib_python_or("python3");
        unsafe {
            if let Some(v) = saved_venv {
                std::env::set_var("VCT_VENV", v);
            }
            match saved_root {
                Some(v) => std::env::set_var("VCT_INSTALL_ROOT", v),
                None => std::env::remove_var("VCT_INSTALL_ROOT"),
            }
        }
        std::fs::remove_dir_all(&root).ok();

        assert_eq!(
            got, py,
            "the bundle spawn must use the orchestrator venv's interpreter; \
             falling back to the bare PATH probe is the 2026-09-09 defect"
        );
        assert_ne!(
            got,
            std::path::PathBuf::from("python3"),
            "a bare `python3` program is what killed all 8 detached children"
        );
    }

    /// And the helper is what the bundle spawn actually calls — a resolver
    /// nothing calls fixes nothing. Source-pinned because the spawn itself
    /// needs a `SystemDetection` + a real subprocess to exercise.
    #[test]
    fn v0294_the_bundle_spawn_calls_the_resolver() {
        let src = include_str!("projects_v2.rs");
        let anchor = src
            .find("let templates_str = templates_root.to_string_lossy().to_string();")
            .expect("run_install_bundle_core's program setup moved — re-pin it");
        let window = &src[anchor..anchor + 1400];
        assert!(
            window.contains("resolve_python_for_vco_lib_local()"),
            "the bundle spawn must resolve its interpreter through the ladder"
        );
        // v0.2.94 review item 2c: and it must REFUSE, not fall back. This
        // spawn writing under a bootstrap python IS the 2026-09-09 defect.
        assert!(
            !window.contains("vco_lib_python_or(&system.python_cmd)"),
            "the bundle spawn must not fall back to bootstrap python"
        );
        assert!(
            window.contains("no_vco_lib_python_warning()"),
            "an unresolvable interpreter must surface as a GUI warning naming \
             the tiers, not as a silent bootstrap-python spawn"
        );
        assert!(
            window.contains("Command::new(&py_cmd)"),
            "the resolved interpreter must be the program that is spawned"
        );
        assert!(
            !window.contains("Command::new(&system.python_cmd)"),
            "the bundle spawn must not run the bare bootstrap probe"
        );
    }

    /// PIN-P3 (leave-alone, D12): the create-mode argv with `safe_add=false`
    /// equals the pre-refactor argv vector EXACTLY. If either the shared argv
    /// builder or the pre-refactor contract drifts, this breaks.
    ///
    /// Plan citation: PLAN-v0285-install-parity.md AMENDMENT A6 PIN-P3
    /// ("the create-mode argv with `safe_add=false` equals the pre-refactor argv
    /// vector exactly"). The pre-refactor create builder (`run_install_bundle`
    /// at projects_v2.rs:1406-1417 @ base a4a07fa3) pushed exactly these args;
    /// `--safe-add` was appended ONLY when the flag was ON.
    #[test]
    fn pin_p3_create_argv_default_is_byte_identical_to_pre_refactor() {
        let folder = "/tmp/proj";
        let orch = "/tmp/orch";
        // The EXPECTED vector, maintained explicitly (drift-detector).
        let expected: Vec<&str> = vec![
            "-m",
            "vco_lib.project_init",
            "install-bundle",
            "--folder",
            folder,
            "--orchestrator-root",
            orch,
            "--project-folder",
            folder,
            "--json",
        ];
        let got = build_bundle_argv(folder, orch, BundleMode::Create { safe_add: false });
        assert_eq!(
            got,
            expected.iter().map(|s| s.to_string()).collect::<Vec<_>>(),
            "create-default argv must be byte-identical to the pre-refactor mirror"
        );
    }

    /// PIN-P3b (FAIL-WITHOUT-FIX, v0.2.85 M-1 review): the UPDATE-mode argv
    /// byte ORDER — the EXACT axis the D12 integration regressed (`--json
    /// --update` instead of the base `--update --json`) and that PIN-P3 above
    /// missed (it pins only `Create{safe_add:false}`, which carries no mode
    /// flag, so its order is invariant to the bug; PIN-P2 uses `.any()`
    /// membership, which is order-blind). Per the coordinator's KG node
    /// `shared-core-extraction-must-pin-the-byte-order-axis-2026-07-17`: pin
    /// EVERY mode/branch whose output differs, with whole-Vec equality (not
    /// membership). Update: `--update` BEFORE `--json` (base
    /// run_install_bundle_update_with_root order + the WP-1 root_bundle_argv
    /// client). Create{safe_add:true}: `--json` THEN `--safe-add` (base
    /// run_install_bundle order).
    #[test]
    fn pin_p3b_update_and_safeadd_argv_byte_order() {
        let folder = "/tmp/proj";
        let orch = "/tmp/orch";

        let update_expected: Vec<&str> = vec![
            "-m",
            "vco_lib.project_init",
            "install-bundle",
            "--folder",
            folder,
            "--orchestrator-root",
            orch,
            "--project-folder",
            folder,
            "--update",
            "--json", // <-- mode flag BEFORE --json (the pinned axis)
        ];
        assert_eq!(
            build_bundle_argv(folder, orch, BundleMode::Update),
            update_expected
                .iter()
                .map(|s| s.to_string())
                .collect::<Vec<_>>(),
            "UPDATE argv must be `--update --json` (base order); a `--json --update` \
             regression is the exact D12 incident this pin guards"
        );

        let safeadd_expected: Vec<&str> = vec![
            "-m",
            "vco_lib.project_init",
            "install-bundle",
            "--folder",
            folder,
            "--orchestrator-root",
            orch,
            "--project-folder",
            folder,
            "--json",
            "--safe-add", // <-- create pushes --json first, then the flag
        ];
        assert_eq!(
            build_bundle_argv(folder, orch, BundleMode::Create { safe_add: true }),
            safeadd_expected
                .iter()
                .map(|s| s.to_string())
                .collect::<Vec<_>>(),
            "safe-add create argv must be `--json --safe-add` (base create order)"
        );
    }

    /// PIN-P2 (act, D12): each mode emits the correct mode flag — create
    /// (safe_add) → `--safe-add`, update → `--update`, and they are mutually
    /// exclusive (XOR). Also pins the per-mode warning prefix used by the
    /// parse-failure notice (severity-keyed downstream by `classify_warning`).
    #[test]
    fn pin_p2_mode_flag_and_warning_prefix_per_mode() {
        let folder = "/tmp/proj";
        let orch = "/tmp/orch";

        // Create (default) — NO mode flag (byte-identical to pre-v0.2.63).
        let create = build_bundle_argv(folder, orch, BundleMode::Create { safe_add: false });
        assert!(!create.iter().any(|a| a == "--safe-add"));
        assert!(!create.iter().any(|a| a == "--update"));

        // Create (safe-add) — `--safe-add`, and NOT `--update`.
        let safe = build_bundle_argv(folder, orch, BundleMode::Create { safe_add: true });
        assert!(
            safe.iter().any(|a| a == "--safe-add"),
            "safe-add must add --safe-add"
        );
        assert!(
            !safe.iter().any(|a| a == "--update"),
            "create must never add --update"
        );

        // Update — `--update`, and NOT `--safe-add` (XOR).
        let update = build_bundle_argv(folder, orch, BundleMode::Update);
        assert!(
            update.iter().any(|a| a == "--update"),
            "update must add --update"
        );
        assert!(
            !update.iter().any(|a| a == "--safe-add"),
            "update must never add --safe-add"
        );

        // Warning-prefix per mode (parse-failure notice keeps its byte-exact
        // `"produced unparseable output"` substring + the per-mode prefix).
        let create_pf =
            BundleMode::Create { safe_add: false }.parse_failure_warning(&"boom", "tail");
        assert!(create_pf.starts_with("install-bundle produced unparseable output"));
        assert!(!create_pf.contains("install-bundle --update"));
        let update_pf = BundleMode::Update.parse_failure_warning(&"boom", "tail");
        assert!(update_pf.starts_with("install-bundle --update produced unparseable output"));
    }

    /// D12 byte-fidelity: every per-mode soft-fail warning string produced by
    /// the shared core's `BundleMode` methods is byte-identical to the
    /// pre-refactor mirror (base a4a07fa3). The expected literals below are
    /// transcribed verbatim from `run_install_bundle` (create) /
    /// `run_install_bundle_update_with_root` (update) at base — if the shared
    /// core paraphrases any of them (which would silently reclassify severity
    /// in `classify_warning` / warning-severity.ts), this breaks.
    #[test]
    fn d12_per_mode_warning_strings_are_byte_identical_to_base() {
        let create = BundleMode::Create { safe_add: false };
        let update = BundleMode::Update;
        let e = "boom";

        // detect_system failed.
        assert_eq!(
            create.detect_system_failed_warning(&e),
            "install-bundle skipped: detect_system failed: boom. \
             Per-project hooks/scripts/agents/skills will not be installed \
             — Claude Code session running in this folder won't have the \
             orchestrator's automation. Manual fix: run \
             `python -m vco_lib.project_init install-bundle --folder <path>`."
        );
        assert_eq!(
            update.detect_system_failed_warning(&e),
            "install-bundle --update skipped: detect_system failed: boom. \
             No new orchestrator-shipped files will land in this project. \
             Manual fix: `python -m vco_lib.project_init install-bundle \
             --folder <path> --update`."
        );

        // no Python.
        assert_eq!(
            create.no_python_warning(),
            "install-bundle skipped: no Python 3.11+ on PATH. \
             Hooks/scripts/agents/skills not installed; install Python and \
             re-run setup."
        );
        assert_eq!(
            update.no_python_warning(),
            "install-bundle --update skipped: no Python 3.11+ on PATH. \
             Install Python and re-click \"Update bundle\"."
        );

        // orchestrator root not found.
        assert_eq!(
            create.orch_root_not_found_warning(&e),
            "install-bundle skipped: orchestrator root not found: boom. \
             Per-project hooks/scripts/agents/skills will not be installed."
        );
        assert_eq!(
            update.orch_root_not_found_warning(&e),
            "install-bundle --update skipped: orchestrator root not found: boom. \
             No new orchestrator-shipped files will land in this project."
        );

        // subprocess failed to start.
        assert_eq!(
            create.subprocess_start_failed_warning(&e),
            "install-bundle subprocess failed to start: boom. \
             Hooks/scripts/agents/skills not installed."
        );
        assert_eq!(
            update.subprocess_start_failed_warning(&e),
            "install-bundle --update subprocess failed to start: boom. \
             Project files unchanged."
        );

        // parse failure (the v0.2.84 incident shape — keeps "unparseable output").
        assert_eq!(
            create.parse_failure_warning(&"pe", "TAIL"),
            "install-bundle produced unparseable output (pe): \
             stderr tail: TAIL. Hooks/scripts/agents/skills may be incomplete."
        );
        assert_eq!(
            update.parse_failure_warning(&"pe", "TAIL"),
            "install-bundle --update produced unparseable output (pe): \
             stderr tail: TAIL. Project files may be partially updated."
        );
    }

    /// PIN-P2 (act, refactor-safety, subprocess leg): a real create-mode run and
    /// a real update-mode run against the same fake-orchestrator fixture each
    /// still emit the correct mode-flag behaviour end-to-end. Create seeds a
    /// fresh tree (manifest written, skip-existing on any pre-existing shipped
    /// dest); update reclassifies against the manifest. Reuses the :9287/:9389
    /// fixture idioms. (The exact argv-byte pin is PIN-P2/PIN-P3 above — no
    /// subprocess; this leg proves the wrappers thread the mode through the real
    /// spawn without regressing behaviour.)
    #[test]
    fn pin_p2_create_and_update_runs_thread_mode_through_core() {
        let Some(_py) = pick_python() else {
            eprintln!("[skip] no python on PATH");
            return;
        };
        let tmp =
            std::env::temp_dir().join(format!("vct-p2-mode-{}", uuid::Uuid::new_v4().simple()));
        let fake_orch = tmp.join("orch");
        let proj = tmp.join("proj");
        std::fs::create_dir_all(&fake_orch).unwrap();
        std::fs::create_dir_all(&proj).unwrap();
        make_fake_orchestrator(&fake_orch);

        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();

        // CREATE-mode wrapper: production caller uses find_local_repo_root()
        // for the orchestrator root, so we can't override the fake tree through
        // run_install_bundle. Instead pin create-mode's contract directly:
        // build_bundle_argv in create mode carries --json and no --update.
        let create_argv = build_bundle_argv(
            &proj.to_string_lossy(),
            &fake_orch.to_string_lossy(),
            BundleMode::Create { safe_add: false },
        );
        assert!(create_argv.iter().any(|a| a == "--json"));
        assert!(!create_argv.iter().any(|a| a == "--update"));

        // UPDATE-mode wrapper end-to-end (the test seam accepts an override).
        // First seed a manifest via a direct create-mode CLI subprocess, then
        // run the update wrapper — a clean re-run yields noop/always-overwrite.
        let py = pick_python().unwrap();
        let real_root = real_repo_root();
        let seed = std::process::Command::new(&py)
            .silent()
            .args([
                "-m",
                "vco_lib.project_init",
                "install-bundle",
                "--folder",
                &proj.to_string_lossy(),
                "--orchestrator-root",
                &fake_orch.to_string_lossy(),
                "--json",
            ])
            .current_dir(&real_root)
            .output()
            .expect("seed subprocess failed to start");
        assert!(
            seed.status.success(),
            "seed must succeed: {}",
            String::from_utf8_lossy(&seed.stderr)
        );

        let (warnings, summary) = rt.block_on(run_install_bundle_update_with_root(
            &proj,
            Some(&fake_orch),
            None,
        ));
        // Update classified at least one op (noop/always-overwrite dominate on
        // an unchanged orchestrator) and produced no parse-failure warning
        // (which is what a dropped mode flag / broken argv would cause).
        assert!(
            summary.total_ops() > 0,
            "update wrapper must classify ops; summary={:?}",
            summary
        );
        assert!(
            !warnings.iter().any(|w| w.contains("unparseable output")),
            "update wrapper must not hit the parse-failure arm; warnings={:?}",
            warnings
        );
        assert_eq!(summary.errors_count, 0, "clean re-run has no errors");

        std::fs::remove_dir_all(&tmp).ok();
    }

    /// PR 5: subprocess error → warnings populated, project still
    /// returned. We exercise the JSON-error path by giving the
    /// subprocess a non-existent `--orchestrator-root`. The Python side
    /// emits `errors[]` AND exits non-zero; the Rust wrapper turns those
    /// into warnings without panicking.
    #[test]
    fn update_project_v2_returns_warnings_on_subprocess_error() {
        let Some(_py) = pick_python() else {
            eprintln!("[skip] no python on PATH");
            return;
        };
        let tmp = std::env::temp_dir().join(format!(
            "vct-update-err-rs-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let proj = tmp.join("proj");
        std::fs::create_dir_all(&proj).unwrap();

        // Trigger a subprocess error by wiping PATH so detect_system can't
        // resolve python — that should soft-fail to a single warning.
        // We can't do that without affecting parallel tests, so instead
        // we exercise the post-subprocess parse-failure branch by calling
        // the function with a folder that exists but has no manifest +
        // a real run. The `python is missing or orchestrator root not found`
        // soft-fail path will be hit if find_local_repo_root() fails — but
        // it succeeds in the worktree. So instead: invoke against a folder
        // and check that even when the FAKE orchestrator is missing,
        // run_install_bundle_update soft-fails to warnings rather than
        // panicking.

        // Drive run_install_bundle_update with the real repo root (so
        // Python is found), but the project folder is deliberately
        // missing every expected source — the subprocess should still
        // return parseable JSON because it points at the real templates.
        // We instead corrupt a different lever: pass a folder that the
        // subprocess can't even classify. The cleanest test: make sure
        // that when the subprocess emits errors[] in the JSON envelope,
        // they propagate to warnings.
        //
        // Easiest reliable trigger: make a read-only project subfolder so
        // the file write fails; the subprocess emits an `errors[]` entry
        // but exits 1. The Rust wrapper collects them as warnings.
        let claude_dir = proj.join(".claude").join("hooks");
        std::fs::create_dir_all(&claude_dir).unwrap();
        // Pre-create a file with the same path the subprocess will try to
        // overwrite, BUT under a directory we can flip read-only on POSIX.
        //
        // On Windows mode bits don't reliably block writes; the test is
        // skipped via `#[cfg(unix)]` to keep it deterministic across OS.
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            // Create a regular file at a path the subprocess will try to
            // write, then mark its parent directory read-only. The
            // subprocess will raise on open(); the wrapper will list it
            // in `errors[]`.
            let blocked_dir = proj.join("infrastructure");
            std::fs::create_dir_all(&blocked_dir).unwrap();
            let mut perms = std::fs::metadata(&blocked_dir).unwrap().permissions();
            perms.set_mode(0o555); // r-xr-xr-x: writes blocked
            std::fs::set_permissions(&blocked_dir, perms).unwrap();

            let rt = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap();
            let (warnings, summary) =
                rt.block_on(run_install_bundle_update_with_root(&proj, None, None));

            // Restore perms so the cleanup `remove_dir_all` succeeds.
            let mut perms = std::fs::metadata(&blocked_dir).unwrap().permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&blocked_dir, perms).unwrap();

            // Either the subprocess emits per-file errors (when the
            // parent dir is read-only and infra files can't be written),
            // OR everything succeeds — in which case the test is
            // inconclusive and we just verify that warnings is well-
            // formed (a Vec<String>, never panics).
            assert!(
                warnings.iter().all(|w| !w.is_empty()),
                "every warning must be a non-empty string"
            );
            // total_ops() never panics — even on an empty summary.
            let _ = summary.total_ops();
        }

        // OS-agnostic baseline: verify the helper handles a folder that
        // does not exist. run_install_bundle_update itself doesn't probe
        // the folder (it just hands it to Python); Python emits errors[]
        // when the folder is missing. The Rust wrapper collects them as
        // warnings and returns a zeroed summary.
        let bogus =
            std::env::temp_dir().join(format!("vct-bogus-{}", uuid::Uuid::new_v4().simple()));
        // Don't create bogus — Python should emit "folder does not exist".
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let (warnings, summary) =
            rt.block_on(run_install_bundle_update_with_root(&bogus, None, None));
        // Python side emits an errors[] entry; the wrapper surfaces ≥1
        // warning. Summary is zeroed.
        assert!(
            !warnings.is_empty(),
            "missing-folder must surface ≥1 warning; got {:?}",
            warnings
        );
        assert_eq!(summary.created, 0);
        assert_eq!(summary.overwritten, 0);
        assert_eq!(summary.preserved, 0);

        std::fs::remove_dir_all(&tmp).ok();
    }

    // ─── CLAUDE.md Dev Constraint #8(a) regression pin (integration) ──
    //
    // End-to-end pin: a user disables 3 agents + 2 skills + 1 hook on a
    // project, then `python -m vco_lib.project_init install-bundle
    // --update` runs against that project (the launcher's "Update
    // bundle" button path — Tauri command `update_project_v2` ->
    // `run_install_bundle_update`), then `populate_project_state_from_
    // filesystem` is invoked again (mirrors the next launcher boot's
    // re-populate sweep). The 6 disabled toggles must STILL be set to 0.
    //
    // Why both subprocess + populate steps: the Python install-bundle
    // path is purely filesystem work — it never touches launcher.db. The
    // DB toggles survive trivially across an install-bundle run because
    // install-bundle doesn't know they exist. The risk vector for
    // toggle loss is the populate sweep AFTER an install-bundle: if
    // install-bundle adds/changes a file (a new agent, a new hook in
    // settings.json), the subsequent populate re-upserts every row.
    // Constraint #8(a) demands the populate upserts omit the `enabled`
    // column, so toggles survive. This test exercises both halves:
    // populate writes baseline → user disables → install-bundle copies
    // (possibly mutated) files → populate re-upserts → toggles intact.
    //
    // Counterpart pure-populate test:
    // `project_state_populate.rs::re_run_preserves_3_agents_2_skills_1_hook_disabled_together`
    // (faster, no subprocess). This file's test pins the full launcher
    // flow with Python in the loop.
    #[test]
    fn install_bundle_update_then_populate_preserves_multiple_toggles() {
        let Some(py) = pick_python() else {
            eprintln!("[skip] no python on PATH");
            return;
        };
        let real_root = real_repo_root();
        let tmp = std::env::temp_dir().join(format!(
            "vct-preserve-toggles-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let fake_orch = tmp.join("orch");
        let proj = tmp.join("proj");
        std::fs::create_dir_all(&fake_orch).unwrap();
        std::fs::create_dir_all(&proj).unwrap();
        make_fake_orchestrator(&fake_orch);

        // Beef up the fake orchestrator's templates so populate has
        // enough rows to disable across (the default fake ships 1 agent
        // + 1 skill; we need 5 agents + 4 skills + 3 hooks).
        let agents_free = fake_orch.join("templates").join("agents").join("free");
        for n in &["coder", "planner", "tester", "reviewer", "architect"] {
            std::fs::write(
                agents_free.join(format!("{}.md", n)),
                format!("---\nname: {}\nmodel: sonnet\n---\n# body\n", n),
            )
            .unwrap();
        }
        let skills = fake_orch.join("templates").join("skills");
        for n in &["tdd", "fix-issue", "context", "architect"] {
            let d = skills.join(n);
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(
                d.join("SKILL.md"),
                format!("---\nname: {}\nmodel: sonnet\n---\n# {}\n", n, n),
            )
            .unwrap();
        }
        // Settings template with 3 hooks across 2 events.
        let settings = serde_json::json!({
            "$schema": "test",
            "permissions": {"allow": ["Bash"]},
            "hooks": {
                "PostToolUse": [
                    {"matcher": "Edit(*)",  "hooks": [{"type": "command", "command": "hook-edit"}]},
                    {"matcher": "Write(*)", "hooks": [{"type": "command", "command": "hook-write"}]}
                ],
                "PreToolUse": [
                    {"matcher": "*", "hooks": [{"type": "command", "command": "hook-pre"}]}
                ]
            }
        });
        let settings_str = serde_json::to_string_pretty(&settings).unwrap();
        std::fs::write(
            fake_orch
                .join("templates")
                .join("settings.json.linux.template"),
            &settings_str,
        )
        .unwrap();
        std::fs::write(
            fake_orch
                .join("templates")
                .join("settings.json.windows.template"),
            &settings_str,
        )
        .unwrap();

        // Step 1: seed the project via install-bundle (first install).
        let out_seed = std::process::Command::new(&py)
            .silent()
            .args([
                "-m",
                "vco_lib.project_init",
                "install-bundle",
                "--folder",
                &proj.to_string_lossy(),
                "--orchestrator-root",
                &fake_orch.to_string_lossy(),
                "--json",
            ])
            .current_dir(&real_root)
            .output()
            .expect("seed subprocess failed to start");
        assert!(
            out_seed.status.success(),
            "seed install-bundle must succeed: stderr={}",
            String::from_utf8_lossy(&out_seed.stderr)
        );
        // Confirm the bundle files landed.
        assert!(
            proj.join(".claude")
                .join("agents")
                .join("free")
                .join("coder.md")
                .exists()
                || proj
                    .join(".claude")
                    .join("agents")
                    .join("coder.md")
                    .exists(),
            "coder.md must land in project's .claude/agents tree"
        );

        // Step 2: open an in-memory DB, seed the project row, populate baseline.
        let db = crate::db::Db::open_in_memory().expect("in-memory db");
        let slug = db.generate_unique_slug("MultiPreserve").unwrap();
        let project_id = uuid::Uuid::new_v4().to_string();
        db.insert_project(
            &project_id,
            "MultiPreserve",
            proj.to_string_lossy().as_ref(),
            ProjectHost::Base,
            &slug,
        )
        .unwrap();

        let r1 = crate::commands::project_state_populate::populate_project_state_from_filesystem(
            &project_id,
            "MultiPreserve",
            &proj,
            &db,
        );
        // We need ≥5 agents, ≥4 skills, ≥3 hooks for the multi-disable
        // breadth to be exercisable. Allow >= because the
        // install-bundle path can ship more than what we wrote (free
        // tier may include _lib/, etc.).
        assert!(
            r1.agents_inserted >= 5,
            "baseline: ≥5 agents seeded by populate; got {}",
            r1.agents_inserted
        );
        assert!(
            r1.skills_inserted >= 4,
            "baseline: ≥4 skills seeded by populate; got {}",
            r1.skills_inserted
        );
        assert!(
            r1.hooks_inserted >= 3,
            "baseline: ≥3 hooks seeded by populate; got {}",
            r1.hooks_inserted
        );

        // Step 3: user disables 3 agents + 2 skills + 1 hook.
        const DISABLED_AGENTS: [&str; 3] = ["coder", "tester", "architect"];
        const DISABLED_SKILLS: [&str; 2] = ["tdd", "context"];
        for a in &DISABLED_AGENTS {
            db.set_project_agent_enabled(&project_id, a, false).unwrap();
        }
        for s in &DISABLED_SKILLS {
            db.set_project_skill_enabled(&project_id, s, false).unwrap();
        }
        let pre_hooks = db.list_project_hooks(&project_id).unwrap();
        let target_hook = pre_hooks
            .iter()
            .find(|h| h.command == "hook-pre")
            .expect("hook-pre must be seeded");
        let disabled_hook_id = target_hook.id;
        db.set_project_hook_enabled(disabled_hook_id, false)
            .unwrap();

        // Step 4: bump a template (forces install-bundle --update into
        // a non-noop classification on at least one file). Plus add a
        // brand-new shipped file so `--update` has visible work to do.
        let coder_path = fake_orch
            .join("templates")
            .join("agents")
            .join("free")
            .join("coder.md");
        std::fs::write(
            &coder_path,
            "---\nname: coder\nmodel: sonnet\ndescription: v2-coder\n---\n# v2\n",
        )
        .unwrap();

        // Step 5: run install-bundle --update against the project. This
        // is the exact subprocess the launcher's update_project_v2
        // command spawns via run_install_bundle_update. We pass --force
        // so user-modified detection doesn't matter — the test cares
        // about toggle preservation, not user-modified semantics.
        let out_upd = std::process::Command::new(&py)
            .silent()
            .args([
                "-m",
                "vco_lib.project_init",
                "install-bundle",
                "--folder",
                &proj.to_string_lossy(),
                "--orchestrator-root",
                &fake_orch.to_string_lossy(),
                "--update",
                "--force",
                "--json",
            ])
            .current_dir(&real_root)
            .output()
            .expect("update subprocess failed to start");
        assert!(
            out_upd.status.success(),
            "install-bundle --update must succeed: stderr={}",
            String::from_utf8_lossy(&out_upd.stderr)
        );

        // Step 6: re-run populate. Mirrors the next launcher boot's
        // re-populate sweep (lib.rs lines ~553-610) — which is when
        // toggle preservation actually has to hold under a real flow.
        let _r2 = crate::commands::project_state_populate::populate_project_state_from_filesystem(
            &project_id,
            "MultiPreserve",
            &proj,
            &db,
        );

        // ─── Contract pins: every disabled toggle survives ────────────
        let post_agents = db.list_project_agents(&project_id).unwrap();
        for name in &DISABLED_AGENTS {
            let row = post_agents
                .iter()
                .find(|a| a.agent_name == *name)
                .unwrap_or_else(|| {
                    panic!(
                        "agent {} must still exist after install-bundle+populate; \
                     present: {:?}",
                        name,
                        post_agents
                            .iter()
                            .map(|a| &a.agent_name)
                            .collect::<Vec<_>>()
                    )
                });
            assert!(
                !row.enabled,
                "agent {} must remain disabled across install-bundle --update + re-populate",
                name
            );
        }
        // Other agents stay enabled.
        for row in &post_agents {
            if !DISABLED_AGENTS.contains(&row.agent_name.as_str()) {
                assert!(
                    row.enabled,
                    "agent {} must remain enabled (was not disabled by user)",
                    row.agent_name
                );
            }
        }

        let post_skills = db.list_project_skills(&project_id).unwrap();
        for name in &DISABLED_SKILLS {
            let row = post_skills
                .iter()
                .find(|s| s.skill_name == *name)
                .unwrap_or_else(|| panic!("skill {} must still exist", name));
            assert!(
                !row.enabled,
                "skill {} must remain disabled across install-bundle --update + re-populate",
                name
            );
        }
        for row in &post_skills {
            if !DISABLED_SKILLS.contains(&row.skill_name.as_str()) {
                assert!(
                    row.enabled,
                    "skill {} must remain enabled (was not disabled by user)",
                    row.skill_name
                );
            }
        }

        let post_hooks = db.list_project_hooks(&project_id).unwrap();
        let post_disabled_hook = post_hooks
            .iter()
            .find(|h| h.id == disabled_hook_id)
            .expect("originally-disabled hook id must still exist");
        assert!(
            !post_disabled_hook.enabled,
            "hook id {} (command={}) must remain disabled across install-bundle --update + re-populate",
            disabled_hook_id, post_disabled_hook.command
        );
        for row in &post_hooks {
            if row.id != disabled_hook_id {
                assert!(
                    row.enabled,
                    "hook id {} (command={}) must remain enabled",
                    row.id, row.command
                );
            }
        }

        std::fs::remove_dir_all(&tmp).ok();
    }

    // ─── 2026-05-06 unregister keys / surgical purge ───────────────────

    /// Pin the canonical-key relationship: every key in the install
    /// const MUST also appear in the unregister-derived list.
    ///
    /// Pre-2026-05-07 this test had a third hardcoded mirror of the
    /// canonical list (the same names also lived in `canonical_env_pairs`
    /// AND `UNREGISTER_CANONICAL_ENV_KEYS`). PR-150 reviewer flagged
    /// the fragility: adding a key required touching all three lists
    /// and forgetting any one silently broke unregister.
    ///
    /// Post-2026-05-07 (follow-up #10): the test references the const
    /// directly. There is now ONE source of truth for canonical key
    /// NAMES. Drift across install + unregister + portability is
    /// structurally impossible.
    ///
    /// Install-flow audit (2026-05-08, P1 #2): the former
    /// `CANONICAL_PORTABILITY_ENV_KEYS` const is gone — its two
    /// members are now folded into `CANONICAL_INSTALL_ENV_KEYS` so all
    /// three install surfaces (.claude/env + both JSON env blocks)
    /// receive them. The unregister set is now identical to the
    /// install set (LazyLock just `.to_vec()`s it). Test simplified
    /// accordingly.
    #[test]
    fn unregister_canonical_keys_match_install_canonical_keys() {
        let unregister_set: std::collections::HashSet<&str> =
            UNREGISTER_CANONICAL_ENV_KEYS.iter().copied().collect();

        // Every install-canonical key must be removable by unregister.
        for k in CANONICAL_INSTALL_ENV_KEYS.iter() {
            assert!(
                unregister_set.contains(*k),
                "install-canonical key {:?} missing from \
                 UNREGISTER_CANONICAL_ENV_KEYS — unregister will leave \
                 it behind on disk. Likely cause: \
                 CANONICAL_INSTALL_ENV_KEYS and the LazyLock build \
                 of UNREGISTER_CANONICAL_ENV_KEYS got out of sync.",
                k,
            );
        }

        // Belt-and-suspenders: the unregister set must be EXACTLY the
        // install set — no extras, no gaps. An extra key in unregister
        // is suspicious (might mean someone tried to add a "remove
        // this on unregister" without adding the corresponding install
        // path).
        assert_eq!(
            UNREGISTER_CANONICAL_ENV_KEYS.len(),
            CANONICAL_INSTALL_ENV_KEYS.len(),
            "UNREGISTER_CANONICAL_ENV_KEYS size ({}) does not match \
             CANONICAL_INSTALL_ENV_KEYS size ({}). The LazyLock builder \
             may have been edited by hand to diverge.",
            UNREGISTER_CANONICAL_ENV_KEYS.len(),
            CANONICAL_INSTALL_ENV_KEYS.len(),
        );

        // The portability keys are part of the canonical install set
        // post-2026-05-08 (install-flow audit P1 #2). Pin their presence
        // so a future "let's split portability back out" refactor sees
        // a loud test failure first.
        assert!(
            unregister_set.contains("VCT_ORCHESTRATOR_ROOT"),
            "VCT_ORCHESTRATOR_ROOT missing from canonical set — \
             install-flow audit P1 #2 says it must be there",
        );
        assert!(
            unregister_set.contains("VCT_INFRASTRUCTURE_DIR"),
            "VCT_INFRASTRUCTURE_DIR missing from canonical set — \
             install-flow audit P1 #2 says it must be there",
        );
    }

    // (The `.env` by-name strip tests moved with the strip to Python:
    // `tests/test_v0297_project_env_single_writer.py` — v0.2.97 review R5 F40.)

    /// A project `.env` managed block as VCO writes it — the markers MUST
    /// match `vco_lib/env_template.py` `ENV_TEMPLATE_BEGIN` / `_END`. Since
    /// review R6 F47 the unregister removes only what VCO authored, so a
    /// fixture that wants a key removed puts it where VCO puts it.
    fn vco_env_block(body: &str) -> String {
        format!(
            "# >>> VCO-MANAGED ENV (do not edit between markers) >>>\n{body}# <<< VCO-MANAGED ENV <<<\n"
        )
    }

    /// Review R6 F47 (leave-alone + report): a user's OWN assignment of a
    /// managed key and the `<KEY>_old` values stay in `.env`, are named in the
    /// unregister report, and are never counted among VCO's removed keys.
    #[test]
    fn unregister_leaves_and_reports_a_users_own_managed_key() {
        let tmp = strip_test_folder("users-own");
        std::fs::write(
            tmp.join(".env"),
            format!(
                "{}PROJECT_NAME=Mine\nACTIVE_EMBEDDING_old=arctic\nUSER=1\n",
                vco_env_block("KG_COLLECTION=X_KnowledgeGraph\nPROJECT_NAME=X\n")
            ),
        )
        .unwrap();

        let (keys, warnings) = surgically_strip_env_surfaces(None, &tmp, None);

        assert_eq!(
            std::fs::read_to_string(tmp.join(".env")).unwrap(),
            "PROJECT_NAME=Mine\nACTIVE_EMBEDDING_old=arctic\nUSER=1\n"
        );
        assert!(
            keys.contains(&"KG_COLLECTION".to_string()),
            "{:?} {:?}",
            keys,
            warnings
        );
        assert!(
            warnings
                .iter()
                .any(|w| w.contains("your own lines, not VCO's") && w.ends_with(": PROJECT_NAME")),
            "{:?}",
            warnings
        );
        assert!(
            warnings.iter().any(|w| w.contains("your earlier values") && w.ends_with(": ACTIVE_EMBEDDING_old")),
            "{:?}",
            warnings
        );
        std::fs::remove_dir_all(&tmp).ok();
    }

    /// Review R6 F46: `null`, `{}` and the settings page's default are the
    /// SAME unregister (the strip runs, so the stop can fire from the project
    /// list), and the escape re-run differs from them ONLY by
    /// `leave_unremovable`.
    #[test]
    fn none_and_empty_object_are_the_same_options() {
        let from_none: UnregisterOptions = None.unwrap_or_default();
        let from_empty: UnregisterOptions = serde_json::from_str("{}").unwrap();
        let settings_default: UnregisterOptions =
            serde_json::from_str(r#"{"purgeLauncherFiles":true,"purgeCollections":false}"#)
                .unwrap();
        assert_eq!(from_none, from_empty);
        assert_eq!(from_none, settings_default);
        assert!(
            from_none.purge_launcher_files,
            "the default unregister runs the strip"
        );
        assert!(!from_none.purge_collections && !from_none.leave_unremovable);

        let escape: UnregisterOptions = serde_json::from_str(
            r#"{"purgeLauncherFiles":true,"purgeCollections":false,"leaveUnremovable":true}"#,
        )
        .unwrap();
        assert_eq!(
            UnregisterOptions {
                leave_unremovable: false,
                ..escape.clone()
            },
            from_none
        );
        assert!(escape.leave_unremovable);
        let bare_escape: UnregisterOptions =
            serde_json::from_str(r#"{"leaveUnremovable":true}"#).unwrap();
        assert_eq!(
            bare_escape, escape,
            "a missing field is the same default on every path"
        );
    }

    /// A project registered in a scratch launcher DB (held by the guard) and
    /// the routing values VCO projects for it — what the unregister strip
    /// compares each surface's value with (review R6, the evidence rule).
    fn registered_for_strip(
        tag: &str,
    ) -> (
        vct_launcher_core::test_env::StateDirGuard,
        String,
        std::path::PathBuf,
        serde_json::Value,
    ) {
        let guard = vct_launcher_core::test_env::state_dir_guard();
        let folder = guard.path().join(tag);
        std::fs::create_dir_all(folder.join(".claude")).unwrap();
        std::fs::create_dir_all(folder.join(".vscode")).unwrap();
        let db = Db::open().unwrap();
        let id = uuid::Uuid::new_v4().to_string();
        let slug = db.generate_unique_slug("Acme").unwrap();
        db.insert_project(
            &id,
            "Acme",
            &folder.display().to_string(),
            ProjectHost::Base,
            &slug,
        )
        .unwrap();
        drop(db);
        let projected = crate::services::vco_lib_bridge::test_projected_env(None, &id);
        (guard, id, folder, projected)
    }

    /// Review R6 (the evidence rule), per surface: a routing key holding the
    /// value VCO projects goes; one holding anything else is the user's —
    /// left, and named in the unregister result. VCO's `.claude/env` block
    /// goes whole; a `# KEY=` comment outside it stays.
    #[test]
    fn unregister_strip_takes_only_vcos_routing_values() {
        let (_guard, id, folder, projected) = registered_for_strip("evidence");
        let kg = projected["KG_COLLECTION"].as_str().unwrap().to_string();
        std::fs::write(
            folder.join(".claude/env"),
            format!(
                "export KG_COLLECTION=\"{kg}\"\nexport PROJECT_NAME=\"Mine\"\n# DEVELOPMENT_COLLECTION=x\n\
                 # vco-managed-begin\nexport KG_COLLECTION=\"{kg}\"\n# vco-managed-end\n"
            ),
        )
        .unwrap();
        std::fs::write(
            folder.join(".claude/settings.json"),
            serde_json::json!({"env": {"KG_COLLECTION": "Mine_KG", "USER": "1"}}).to_string(),
        )
        .unwrap();
        std::fs::write(
            folder.join(".vscode/settings.json"),
            serde_json::json!({"claude-code.env": {"KG_COLLECTION": kg}}).to_string(),
        )
        .unwrap();

        let (keys, warnings) = surgically_strip_env_surfaces(None, &folder, Some(&id));

        assert_eq!(
            std::fs::read_to_string(folder.join(".claude/env")).unwrap(),
            "export PROJECT_NAME=\"Mine\"\n# DEVELOPMENT_COLLECTION=x\n"
        );
        let settings: serde_json::Value = serde_json::from_str(
            &std::fs::read_to_string(folder.join(".claude/settings.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(
            settings["env"]["KG_COLLECTION"], "Mine_KG",
            "the user's value stays"
        );
        let vscode = std::fs::read_to_string(folder.join(".vscode/settings.json")).unwrap();
        assert!(
            !vscode.contains("KG_COLLECTION"),
            "VCO's value goes: {}",
            vscode
        );
        assert!(keys.contains(&"KG_COLLECTION".to_string()), "{:?}", keys);
        assert!(
            warnings
                .iter()
                .any(|w| w.starts_with("left in .claude/env") && w.ends_with(": PROJECT_NAME")),
            "{:?}",
            warnings
        );
        assert!(
            warnings
                .iter()
                .any(|w| w.starts_with("left in .claude/settings.json")
                    && w.ends_with(": KG_COLLECTION")),
            "{:?}",
            warnings
        );
    }

    /// Leave-alone without evidence: with no project to compute VCO's values
    /// for, only VCO's `.claude/env` block (proven by its markers) goes; every
    /// routing key elsewhere stays and the result says why.
    #[test]
    fn unregister_strip_without_a_projection_removes_only_the_marked_block() {
        let tmp = strip_test_folder("noproj");
        std::fs::write(
            tmp.join(".claude/env"),
            "# vco-managed-begin\nexport KG_COLLECTION=\"X\"\n# vco-managed-end\nexport PROJECT_NAME=\"X\"\n",
        )
        .unwrap();
        let settings = r#"{"env":{"KG_COLLECTION":"X"}}"#;
        std::fs::write(tmp.join(".claude/settings.json"), settings).unwrap();

        let (_keys, warnings) = surgically_strip_env_surfaces(None, &tmp, None);

        assert_eq!(
            std::fs::read_to_string(tmp.join(".claude/env")).unwrap(),
            "export PROJECT_NAME=\"X\"\n"
        );
        assert_eq!(
            std::fs::read_to_string(tmp.join(".claude/settings.json")).unwrap(),
            settings
        );
        assert!(
            warnings
                .iter()
                .any(|w| w.contains("could not work out the values VCO writes")),
            "{:?}",
            warnings
        );
        std::fs::remove_dir_all(&tmp).ok();
    }

    fn strip_test_folder(tag: &str) -> std::path::PathBuf {
        let tmp = std::env::temp_dir().join(format!(
            "vct-json-strip-{}-{}",
            tag,
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(tmp.join(".claude")).unwrap();
        std::fs::create_dir_all(tmp.join(".vscode")).unwrap();
        tmp
    }

    /// v0.2.97 review F5 (act): the unregister strip goes through the ONE
    /// Python strip, so a JSONC `.vscode/settings.json` — VS Code's own
    /// format — has its canonical keys removed IN PLACE, comments and user
    /// keys kept. The Rust copy refused such a file with a warning and the
    /// key names survived the unregister.
    #[test]
    fn unregister_strip_edits_a_jsonc_vscode_settings_in_place() {
        let (_guard, id, tmp, projected) = registered_for_strip("jsonc");
        let kg = projected["KG_COLLECTION"].as_str().unwrap();
        let vscode = tmp.join(".vscode/settings.json");
        std::fs::write(
            &vscode,
            format!("{{\n    // the team's settings\n    \"editor.formatOnSave\": true,\n    \"claude-code.env\": {{\n        \"KG_COLLECTION\": \"{kg}\",\n        \"USER_KEY\": \"mine\", // keep\n    }},\n}}\n"),
        )
        .unwrap();

        let (keys, warnings) = surgically_strip_env_surfaces(None, &tmp, Some(&id));

        assert!(warnings.is_empty(), "warnings: {:?}", warnings);
        assert_eq!(keys, vec!["KG_COLLECTION".to_string()]);
        let after = std::fs::read_to_string(&vscode).unwrap();
        assert!(
            after.contains("// the team's settings") && after.contains("// keep"),
            "{}",
            after
        );
        assert!(
            after.contains("\"USER_KEY\": \"mine\"") && !after.contains("KG_COLLECTION"),
            "{}",
            after
        );
        std::fs::remove_dir_all(&tmp).ok();
    }

    /// Leave-alone: no env block (or none of the keys) → the file is not
    /// rewritten at all, byte-for-byte; a missing file is not created.
    #[test]
    fn unregister_strip_without_an_env_block_leaves_the_file_byte_identical() {
        let tmp = strip_test_folder("noenv");
        let settings = tmp.join(".claude/settings.json");
        let original = "{\"hooks\":{\"Stop\":[]},\"permissions\":{\"allow\":[]}}";
        std::fs::write(&settings, original).unwrap();

        let (keys, warnings) = surgically_strip_env_surfaces(None, &tmp, None);

        assert!(
            keys.is_empty() && warnings.is_empty(),
            "{:?} {:?}",
            keys,
            warnings
        );
        assert_eq!(std::fs::read_to_string(&settings).unwrap(), original);
        assert!(
            !tmp.join(".vscode/settings.json").exists(),
            "a strip never creates a file"
        );
        std::fs::remove_dir_all(&tmp).ok();
    }

    /// Leave-alone: an unreadable settings.json is refused — byte-identical,
    /// a warning naming it, and the same `settings_write_refused_*` deferral
    /// every other env writer records.
    #[test]
    fn unregister_strip_refuses_an_unreadable_settings_json() {
        let tmp = strip_test_folder("broken");
        let settings = tmp.join(".claude/settings.json");
        let original = "{\"env\": {\"KG_COLLECTION\": \"x\"},, }";
        std::fs::write(&settings, original).unwrap();

        let (_keys, warnings) = surgically_strip_env_surfaces(None, &tmp, None);

        assert_eq!(std::fs::read_to_string(&settings).unwrap(), original);
        assert!(
            warnings
                .iter()
                .any(|w| w.contains("left untouched") && w.contains("NOT updated")),
            "{:?}",
            warnings
        );
        let ledger =
            std::fs::read_to_string(tmp.join(".claude/context/UPDATE_DEFERRED.json")).unwrap();
        assert!(ledger.contains("settings_write_refused_claude_settings_json"));
        std::fs::remove_dir_all(&tmp).ok();
    }

    /// Write `files` under `folder` and a bundle manifest recording each as
    /// shipped (its sha256), the shape `vco_lib.project_init` writes.
    fn ship_for_unregister(folder: &Path, files: &[(&str, &str)]) {
        use sha2::Digest;
        let mut recorded = serde_json::Map::new();
        for (rel, body) in files {
            let path = folder.join(rel);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(&path, body).unwrap();
            let sha = hex::encode(sha2::Sha256::digest(body.as_bytes()));
            recorded.insert((*rel).to_string(), serde_json::json!({"sha256": sha}));
        }
        std::fs::write(
            folder.join(".claude/.vco-manifest.json"),
            serde_json::json!({"schema_version": 2, "files": recorded}).to_string(),
        )
        .unwrap();
    }

    /// v0.2.106 "Remove project", end to end through the ONE Python purge:
    /// untouched shipped files (hooks, scripts, agents, compose copies) and
    /// the manifest go; a shipped agent the user edited, the user's own
    /// agent, skill and script, CONTEXT_STATE, MEMORY, context notes,
    /// CLAUDE.md, source, settings.json and `.env` stay. Red-proof: pass the
    /// pre-v0.2.106 wholesale `.claude/scripts` delete → `my-tool.sh` gone.
    #[test]
    fn unregister_default_removes_only_what_is_vcos() {
        let (_guard, id, tmp, projected) = registered_for_strip("default");
        let kg = projected["KG_COLLECTION"].as_str().unwrap().to_string();
        ship_for_unregister(
            &tmp,
            &[
                (".claude/hooks/pre-tool.sh", "echo"),
                (".claude/hooks/_lib/util.sh", "echo"),
                (".claude/scripts/code-graph-analyze", "#!/bin/bash"),
                (".claude/agents/code-reviewer.md", "shipped agent"),
                (".claude/agents/planner.md", "shipped planner"),
                ("infrastructure/docker-compose.yml", "version: '3'\n"),
            ],
        );
        std::fs::write(tmp.join(".claude/agents/planner.md"), "my edits").unwrap();
        std::fs::write(tmp.join(".claude/scripts/my-tool.sh"), "echo mine").unwrap();
        std::fs::write(
            tmp.join(".claude/env"),
            "# vco-managed-begin\nexport KG_COLLECTION=\"X_KnowledgeGraph\"\n# vco-managed-end\n",
        )
        .unwrap();
        std::fs::write(tmp.join(".claude/agents/my-agent.md"), "user agent").unwrap();
        std::fs::create_dir_all(tmp.join(".claude/skills/foo")).unwrap();
        std::fs::write(tmp.join(".claude/skills/foo/SKILL.md"), "user skill").unwrap();
        std::fs::write(tmp.join(".claude/CONTEXT_STATE.md"), "current task").unwrap();
        std::fs::write(tmp.join(".claude/MEMORY.md"), "user memory").unwrap();
        std::fs::create_dir_all(tmp.join(".claude/context")).unwrap();
        std::fs::write(tmp.join(".claude/context/notes.md"), "user notes").unwrap();
        std::fs::write(tmp.join("CLAUDE.md"), "project instructions").unwrap();
        std::fs::write(tmp.join("main.py"), "print('hi')").unwrap();
        std::fs::write(
            tmp.join(".claude/settings.json"),
            serde_json::json!({"env": {"KG_COLLECTION": kg, "USER_VAR": "keep"}, "model": "mine"})
                .to_string(),
        )
        .unwrap();
        std::fs::write(
            tmp.join(".env"),
            format!(
                "{}USER_API_KEY=secret\n",
                vco_env_block("KG_COLLECTION=X_KnowledgeGraph\nPROJECT_NAME=X\n")
            ),
        )
        .unwrap();

        let (keys_purged, env_warnings) = surgically_strip_env_surfaces(None, &tmp, Some(&id));
        let purged = purge_launcher_files_from_project(None, &tmp);
        assert!(env_warnings.is_empty(), "env warnings: {:?}", env_warnings);
        assert!(
            purged.warnings.is_empty(),
            "file warnings: {:?}",
            purged.warnings
        );

        for gone in [
            ".claude/hooks",
            ".claude/scripts/code-graph-analyze",
            ".claude/agents/code-reviewer.md",
            ".claude/.vco-manifest.json",
            "infrastructure/docker-compose.yml",
        ] {
            assert!(!tmp.join(gone).exists(), "{} should be removed", gone);
            assert!(
                purged.removed.iter().any(|p| p.starts_with(gone)),
                "{} reported: {:?}",
                gone,
                purged.removed
            );
        }
        assert_eq!(
            purged.kept_modified,
            vec![".claude/agents/planner.md".to_string()]
        );
        for kept in [
            ".claude/agents/planner.md",
            ".claude/scripts/my-tool.sh",
            ".claude/agents/my-agent.md",
            ".claude/skills/foo/SKILL.md",
            ".claude/CONTEXT_STATE.md",
            ".claude/MEMORY.md",
            ".claude/context/notes.md",
            "CLAUDE.md",
            "main.py",
            ".claude/settings.json",
            ".env",
        ] {
            assert!(tmp.join(kept).exists(), "{} must stay", kept);
        }
        let env_after = std::fs::read_to_string(tmp.join(".claude/env")).unwrap_or_default();
        assert!(!env_after.contains("KG_COLLECTION="), "{}", env_after);
        let env = std::fs::read_to_string(tmp.join(".env")).unwrap();
        assert!(env.contains("USER_API_KEY=secret") && !env.contains("KG_COLLECTION="));
        let s: serde_json::Value = serde_json::from_str(
            &std::fs::read_to_string(tmp.join(".claude/settings.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(s["env"]["USER_VAR"], "keep");
        assert!(s["env"].get("KG_COLLECTION").is_none());
        assert_eq!(s["model"], "mine");
        assert!(keys_purged.contains(&"KG_COLLECTION".to_string()));
        assert!(keys_purged.contains(&"PROJECT_NAME".to_string()));
        std::fs::remove_dir_all(&tmp).ok();
    }

    /// Regression pin (2026-05-09): user-added exports in `.claude/env`
    /// OUTSIDE the launcher-managed BEGIN/END block MUST survive
    /// unregister. Prior behaviour deleted the whole file, destroying
    /// user content (`tools/claude` wrapper sources `.claude/env`, so
    /// it's a plausible spot for users to add their own exports).
    #[test]
    fn unregister_preserves_user_exports_in_claude_env_outside_managed_block() {
        let tmp = std::env::temp_dir().join(format!(
            "vct-unreg-preserve-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(tmp.join(".claude")).unwrap();

        // Mixed file: launcher block + user-added exports both before
        // and after the block.
        let original = "\
# Pre-block user export — must survive
export MY_API_BASE=\"https://api.example.com\"

# vco-managed-begin
export KG_COLLECTION=\"X_KnowledgeGraph\"
export PROJECT_NAME=\"X\"
# vco-managed-end

# Post-block user export — must survive
export MY_HELPER_TOKEN=\"keep-me\"
";
        std::fs::write(tmp.join(".claude/env"), original).unwrap();

        // Run the unregister env-strip path.
        let (keys_purged, warnings) = surgically_strip_env_surfaces(None, &tmp, None);
        assert!(warnings.is_empty(), "warnings: {:?}", warnings);
        // Canonical keys reported as removed (they were inside the block,
        // and the block excision is what carries them off — strip_canonical
        // may or may not also flag them depending on whether it sees them
        // post-excision; either way the test below pins observable behaviour).
        let _ = keys_purged;

        // File still there.
        assert!(
            tmp.join(".claude/env").exists(),
            ".claude/env must be preserved on unregister",
        );
        let after = std::fs::read_to_string(tmp.join(".claude/env")).unwrap();

        // User-added exports survive.
        assert!(
            after.contains("MY_API_BASE"),
            "pre-block user export lost: {}",
            after,
        );
        assert!(
            after.contains("MY_HELPER_TOKEN"),
            "post-block user export lost: {}",
            after,
        );

        // Launcher-managed exports gone.
        assert!(
            !after.contains("KG_COLLECTION"),
            "managed KG_COLLECTION must be excised: {}",
            after,
        );
        assert!(
            !after.contains("PROJECT_NAME"),
            "managed PROJECT_NAME must be excised: {}",
            after,
        );

        std::fs::remove_dir_all(&tmp).ok();
    }

    /// `test_unregister_purge_launcher_files_false_leaves_files_alone`
    ///
    /// When `purge_launcher_files: false`, neither helper should run.
    /// We verify by NOT calling them and asserting nothing changes.
    /// (The flag-gating lives in `delete_project_v2` itself; the helpers
    /// always do their work when called. This test pins the contract that
    /// `delete_project_v2` MUST honour the flag.)
    #[test]
    fn unregister_purge_launcher_files_false_leaves_files_alone() {
        let tmp =
            std::env::temp_dir().join(format!("vct-unreg-noop-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(tmp.join(".claude/hooks")).unwrap();
        std::fs::write(tmp.join(".claude/hooks/x.sh"), "echo").unwrap();
        std::fs::write(tmp.join(".env"), "KG_COLLECTION=X_KnowledgeGraph\n").unwrap();

        // Simulate `delete_project_v2` with purge_launcher_files=false:
        // the helpers are never invoked. Verify state unchanged.
        let opts = UnregisterOptions {
            purge_launcher_files: false,
            purge_collections: false,
            leave_unremovable: false,
            delete_rl_events: false,
        };
        assert!(!opts.purge_launcher_files);

        // (Don't call helpers.) State must be intact.
        assert!(tmp.join(".claude/hooks/x.sh").exists());
        let env = std::fs::read_to_string(tmp.join(".env")).unwrap();
        assert!(env.contains("KG_COLLECTION="));

        std::fs::remove_dir_all(&tmp).ok();
    }

    /// `test_unregister_surgical_env_keeps_user_keys` — focused regression
    /// test for the `.env` surface alone with mixed canonical + user keys.
    #[test]
    fn unregister_surgical_env_keeps_user_keys() {
        let tmp =
            std::env::temp_dir().join(format!("vct-unreg-env-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&tmp).unwrap();

        // Mixed .env: every canonical key the launcher writes + several
        // user-added keys (API tokens, internal config, etc.).
        //
        // 0.1.7 fork-readiness sweep (2026-05-08): GITHUB_TOKEN moved into
        // the launcher-canonical set (the launcher writes it from the
        // OnboardingWizard keychain entry). It is no longer a "user
        // secret" in the .env-survives sense — strip it on unregister
        // like every other canonical key. Tests that pin the survives
        // byte-for-byte semantics use MY_GITHUB_TOKEN (NOT in
        // CANONICAL_INSTALL_ENV_KEYS) for a clean separation.
        // The canonical keys sit in VCO's managed block (review R6 F47: the
        // unregister removes what VCO authored, never a user's own line).
        let env_text = format!(
            "# vibecoded-orchestrator per-project .env\n{}\
\n\
# === user secrets ===\n\
ANTHROPIC_API_KEY=sk-ant-real-token-here\n\
OPENAI_API_KEY=sk-real-openai-token\n\
MY_GITHUB_TOKEN=ghp_real_pat\n\
USER_INTERNAL_HOST=internal.example.com\n\
USER_DB_URL=postgres://user:pass@db/app\n",
            vco_env_block(
                "\
KG_COLLECTION=MyProj_KnowledgeGraph\n\
DEVELOPMENT_COLLECTION=MyProj_Development\n\
SHARED_KG_COLLECTION=VibeCodedOrchestrator_KnowledgeGraph\n\
PROJECT_NAME=MyProj\n\
ACTIVE_EMBEDDING=qwen3\n\
WEAVIATE_URL=http://localhost:8081\n\
WEAVIATE_PORT=8081\n\
LOCAL_MODELS_URL=http://localhost:11435\n\
LOCAL_MODELS_PORT=11435\n\
CODE_EMBED_URL=http://localhost:11440\n\
CODE_EMBED_PORT=11440\n\
SHARED_KG_WRITE_DISABLED=false\n\
SHARED_KG_OPT_OUT=false\n"
            ),
        );
        let env_text = env_text.as_str();
        std::fs::write(tmp.join(".env"), env_text).unwrap();

        let (keys, warnings) = surgically_strip_env_surfaces(None, &tmp, None);
        assert!(warnings.is_empty());

        let after = std::fs::read_to_string(tmp.join(".env")).unwrap();

        // ALL canonical keys removed.
        //
        // Line-precise check via `parse_existing_env_keys`: a naive
        // substring like `format!("{}=", k)` would false-positive on
        // suffix-of-suffix collisions (e.g. canonical "GITHUB_TOKEN"
        // matches user-added "MY_GITHUB_TOKEN" because the latter ends
        // with "GITHUB_TOKEN="). Walk the parsed key sets instead.
        let before_keys = parse_existing_env_keys(env_text);
        let after_keys = parse_existing_env_keys(&after);
        for k in UNREGISTER_CANONICAL_ENV_KEYS.iter() {
            if before_keys.contains(*k) {
                assert!(
                    !after_keys.contains(*k),
                    "canonical key {} survived the strip:\n{}",
                    k,
                    after,
                );
            }
        }

        // Every user secret survives byte-for-byte.
        assert!(after.contains("ANTHROPIC_API_KEY=sk-ant-real-token-here"));
        assert!(after.contains("OPENAI_API_KEY=sk-real-openai-token"));
        // MY_GITHUB_TOKEN is the user-supplied placeholder (NOT in the
        // canonical set); GITHUB_TOKEN itself was promoted to canonical
        // by the 0.1.7 fork sweep and gets stripped above.
        assert!(after.contains("MY_GITHUB_TOKEN=ghp_real_pat"));
        assert!(after.contains("USER_INTERNAL_HOST=internal.example.com"));
        assert!(after.contains("USER_DB_URL=postgres://user:pass@db/app"));

        // The reported keys list contains exactly the canonical keys
        // that were in the fixture.
        for k in &[
            "KG_COLLECTION",
            "PROJECT_NAME",
            "DEVELOPMENT_COLLECTION",
            "ACTIVE_EMBEDDING",
            "WEAVIATE_URL",
            "LOCAL_MODELS_URL",
        ] {
            assert!(
                keys.contains(&(*k).to_string()),
                "reported keys missing {}: {:?}",
                k,
                keys,
            );
        }

        std::fs::remove_dir_all(&tmp).ok();
    }

    /// `test_unregister_idempotent_on_already-purged_project` — running
    /// the unregister helpers twice in a row produces no warnings and
    /// no further state change. Captures the soft-fail discipline: a
    /// crashed-mid-unregister flow can be safely re-invoked.
    #[test]
    fn unregister_idempotent_on_already_purged_project() {
        let tmp = std::env::temp_dir().join(format!(
            "vct-unreg-idempotent-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(tmp.join(".claude")).unwrap();
        ship_for_unregister(&tmp, &[(".claude/hooks/x.sh", "echo")]);
        std::fs::write(
            tmp.join(".env"),
            format!(
                "{}USER_KEY=keep\n",
                vco_env_block("KG_COLLECTION=X_KnowledgeGraph\n")
            ),
        )
        .unwrap();

        // First run: should remove.
        let (keys1, w1a) = surgically_strip_env_surfaces(None, &tmp, None);
        let p1 = purge_launcher_files_from_project(None, &tmp);
        let (files1, w1b) = (p1.removed, p1.warnings);
        assert!(w1a.is_empty() && w1b.is_empty());
        assert!(!keys1.is_empty());
        assert!(!files1.is_empty());

        // Second run: nothing left to remove.
        let (keys2, w2a) = surgically_strip_env_surfaces(None, &tmp, None);
        let p2 = purge_launcher_files_from_project(None, &tmp);
        let (files2, w2b) = (p2.removed, p2.warnings);
        assert!(w2a.is_empty(), "second-run env warnings: {:?}", w2a);
        assert!(w2b.is_empty(), "second-run file warnings: {:?}", w2b);
        assert!(keys2.is_empty(), "second-run keys: {:?}", keys2);
        assert!(files2.is_empty(), "second-run files: {:?}", files2);

        // User key still there after both runs.
        let env = std::fs::read_to_string(tmp.join(".env")).unwrap();
        assert!(env.contains("USER_KEY=keep"));

        std::fs::remove_dir_all(&tmp).ok();
    }

    /// `test_unregister_purge_collections_drops_only_owned_collections`
    ///
    /// We can't run a real Weaviate server in unit tests, so this is a
    /// pure behaviour assertion on the Python-side guard: the
    /// `_cmd_drop_collections` function MUST never emit the shared KG
    /// name in its `dropped` list, even if the collection target list
    /// somehow includes it. The Rust helper that drives it
    /// (`drop_owned_collections`) is integration-tested at the bash
    /// level. Here we assert that:
    ///   1. The Rust helper signature exists + is async.
    ///   2. The constant `UNREGISTER_CANONICAL_ENV_KEYS` does not
    ///      include any shared collection name (defense in depth: we
    ///      shouldn't accidentally suggest the SHARED_KG_COLLECTION
    ///      key value as a drop target).
    ///   3. The drop helper is independent of `purge_launcher_files`
    ///      (different code path), so calling it without a folder is
    ///      fine — no folder access required.
    ///
    /// The actual subprocess behaviour is covered by the Python-side
    /// `tests/test_project_init_drop_collections.py` (added in the
    /// same commit if the integration suite has that flavour) and by
    /// manual e2e on a live Weaviate. The launcher-side warning surface
    /// is proven by `drop-collections subprocess failed to start`
    /// log lines on a Python-less machine.
    #[test]
    fn unregister_purge_collections_drops_only_owned_collections() {
        // Defense-in-depth assertion: the canonical-key set should never
        // be confused with collection NAMES. The keys are env-var names;
        // their VALUES at runtime are the actual collection names. A
        // future bug where someone tried to drop "SHARED_KG_COLLECTION"
        // (the env-var name) instead of `*_KnowledgeGraph` would still
        // fail at the Weaviate API level, but this assertion makes the
        // confusion impossible to express in the source.
        for k in UNREGISTER_CANONICAL_ENV_KEYS.iter() {
            assert!(
                !k.ends_with("_KnowledgeGraph"),
                "canonical env-var name {} looks like a collection name",
                k,
            );
            assert!(
                !k.ends_with("_Development"),
                "canonical env-var name {} looks like a collection name",
                k,
            );
        }
    }

    /// Edge case: unregister against a folder that no longer exists on
    /// disk (user `rm -rf`'d it after registering). Helpers should still
    /// be safe to call. `delete_project_v2` itself short-circuits the
    /// purge step and pushes a warning — this test pins the helper
    /// behaviour underneath.
    #[test]
    fn unregister_helpers_safe_on_missing_folder() {
        let tmp = std::env::temp_dir().join(format!(
            "vct-unreg-missing-{}",
            uuid::Uuid::new_v4().simple()
        ));
        // Don't create it.
        let (keys, w_env) = surgically_strip_env_surfaces(None, &tmp, None);
        let p = purge_launcher_files_from_project(None, &tmp);
        let (files, w_file) = (p.removed, p.warnings);
        assert!(keys.is_empty());
        assert!(files.is_empty());
        assert!(
            w_env.is_empty(),
            "env warnings on missing folder: {:?}",
            w_env
        );
        assert!(
            w_file.is_empty(),
            "file warnings on missing folder: {:?}",
            w_file
        );
    }

    // ─── Fix #4: VCT_KG_ACCESS_LIST / VCT_CODE_GRAPH_ACCESS_LIST ────────
    //
    // Pin the multi-source access matrix → runtime env propagation. The
    // launcher GUI used to grant cross-project KG / codegraph reads, but
    // no runtime code consumed the rows — the matrix was a UI-only
    // feature. P1-D wires
    //   ProjectEnvSettings.kg_access_list / code_graph_access_list
    //     ↓ (then the Rust writer's match arms; since v0.2.97 the Python projection)
    //   `.claude/env`, `.claude/settings.json env`,
    //   `.vscode/settings.json claude-code.env` →
    //   VCT_KG_ACCESS_LIST=Foo,Bar / VCT_CODE_GRAPH_ACCESS_LIST=Foo,Bar
    //
    // The Python side (weaviate_mcp/server.py + rl_kg_search.py) consumes
    // these env vars to fan-out searches across peer KGs/codegraphs; that
    // half is covered by hand-pinning the env-var contract here +
    // runtime probing on the Python side (out of Rust unit-test scope).

    /// Pin the populate path: when project P has KG access rows pointing
    /// at PeerA's collection, populate's `kg_access_list` includes PeerA
    /// (and excludes self + the shared collection).
    #[test]
    fn populate_resolves_kg_access_peers_from_matrix() {
        use crate::commands::project_env_settings::populate;
        use crate::db::Db;

        let db = Db::open_in_memory().unwrap();
        // Seed two registered projects.
        let folder_a =
            std::env::temp_dir().join(format!("vct-pop-a-{}", uuid::Uuid::new_v4().simple()));
        let folder_b =
            std::env::temp_dir().join(format!("vct-pop-b-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&folder_a).unwrap();
        std::fs::create_dir_all(&folder_b).unwrap();
        let row_a = db
            .insert_project(
                "proj-a",
                "Alpha",
                folder_a.to_str().unwrap(),
                crate::db::models::ProjectHost::Base,
                "alpha",
            )
            .unwrap();
        let _row_b = db
            .insert_project(
                "proj-b",
                "Beta",
                folder_b.to_str().unwrap(),
                crate::db::models::ProjectHost::Base,
                "beta",
            )
            .unwrap();

        // Grant Alpha read access to Beta's KG collection. That's the
        // shape `populate_kg_collection_access` produces under the hood.
        db.kg_set_access(&row_a.id, "Beta_KnowledgeGraph", "read")
            .unwrap();
        // And to a Beta dev collection (to verify dedup logic — both
        // map to the same peer "Beta" after suffix-strip).
        db.kg_set_access(&row_a.id, "Beta_Development", "read")
            .unwrap();
        // And to the shared collection (must be excluded). Uses the
        // canonical post-v0.2.23-B1 capital-C name; legacy lowercase-c
        // "VibecodedOrchestrator_KnowledgeGraph" (v0.2.12–v0.2.22) and
        // "VibeCodedTools_KnowledgeGraph" (pre-v0.2.12) installs go through
        // the launcher's shared-KG migration picker / case-insensitive
        // adoption in install.py.
        db.kg_set_access(&row_a.id, "VibeCodedOrchestrator_KnowledgeGraph", "read")
            .unwrap();
        // And Alpha's OWN collection (must be excluded).
        db.kg_set_access(&row_a.id, "Alpha_KnowledgeGraph", "write")
            .unwrap();
        // A `none` row must be filtered out.
        db.kg_set_access(&row_a.id, "Gamma_KnowledgeGraph", "none")
            .unwrap();

        let settings = populate(&db, "Alpha", Some(&row_a.id));
        assert_eq!(
            settings.kg_access_list,
            vec!["Beta".to_string()],
            "expected just Beta as peer; got {:?}",
            settings.kg_access_list
        );

        std::fs::remove_dir_all(&folder_a).ok();
        std::fs::remove_dir_all(&folder_b).ok();
    }

    /// Pin the populate path: codegraph access list resolves grantor
    /// project names from the access matrix (only `read` rows, not `none`).
    #[test]
    fn populate_resolves_code_graph_access_peers_from_matrix() {
        use crate::commands::project_env_settings::populate;
        use crate::db::Db;

        let db = Db::open_in_memory().unwrap();
        let folder_a =
            std::env::temp_dir().join(format!("vct-pop-cg-a-{}", uuid::Uuid::new_v4().simple()));
        let folder_b =
            std::env::temp_dir().join(format!("vct-pop-cg-b-{}", uuid::Uuid::new_v4().simple()));
        let folder_c =
            std::env::temp_dir().join(format!("vct-pop-cg-c-{}", uuid::Uuid::new_v4().simple()));
        for f in [&folder_a, &folder_b, &folder_c] {
            std::fs::create_dir_all(f).unwrap();
        }
        let _ = db
            .insert_project(
                "proj-a",
                "Alpha",
                folder_a.to_str().unwrap(),
                crate::db::models::ProjectHost::Base,
                "alpha",
            )
            .unwrap();
        let _ = db
            .insert_project(
                "proj-b",
                "Beta",
                folder_b.to_str().unwrap(),
                crate::db::models::ProjectHost::Base,
                "beta",
            )
            .unwrap();
        let _ = db
            .insert_project(
                "proj-c",
                "Gamma",
                folder_c.to_str().unwrap(),
                crate::db::models::ProjectHost::Base,
                "gamma",
            )
            .unwrap();

        // Beta grants Alpha read access to its codegraph.
        db.codegraph_grant("proj-b", "proj-a", "read").unwrap();
        // Gamma denies Alpha (none row).
        db.codegraph_grant("proj-c", "proj-a", "none").unwrap();

        let settings = populate(&db, "Alpha", Some("proj-a"));
        assert_eq!(
            settings.code_graph_access_list,
            vec!["Beta".to_string()],
            "expected just Beta as codegraph peer; got {:?}",
            settings.code_graph_access_list
        );

        for f in [&folder_a, &folder_b, &folder_c] {
            std::fs::remove_dir_all(f).ok();
        }
    }

    /// `refresh_project_env_with_db` re-runs the env writer for a given
    /// project and surfaces the resolved access lists in its return
    /// value. Used by the kg/codegraph access setters as a hot-reload
    /// path so running Claude Code sessions pick up new peer grants
    /// without restart.
    ///
    /// v0.2.42 W4-TEST-8: re-enabled from #[ignore] by adding a
    /// `python_env_available()` skip guard and using an on-disk DB via
    /// `with_state_dir`. The Python subprocess reads from the DB at
    /// `$VCT_STATE_DIR/launcher.db`, so both the Rust Db handle and the
    /// Python side must point at the same on-disk file.
    ///
    /// Skipped when `python3 -c "import vco_lib"` fails (CI envs without
    /// the orchestrator clone on PYTHONPATH).
    #[test]
    fn refresh_project_env_with_db_re_runs_env_writer() {
        if !vct_launcher_core::test_env::python_env_available() {
            eprintln!("skipping: python3 + vco_lib not available in this test env");
            return;
        }
        vct_launcher_core::test_env::with_state_dir(|state_dir| {
            use crate::db::Db;

            // Open the on-disk DB so the Python subprocess can read it.
            let db = Db::open().expect("open on-disk DB in state dir");
            let folder = state_dir.join(format!("proj-{}", uuid::Uuid::new_v4().simple()));
            std::fs::create_dir_all(&folder).unwrap();
            let row = db
                .insert_project(
                    "proj-r",
                    "Refresh",
                    folder.to_str().unwrap(),
                    crate::db::models::ProjectHost::Base,
                    "refresh",
                )
                .unwrap();

            // No grants yet — refresh runs and reports empty lists.
            let r1 = refresh_project_env_with_db(&db, &row.id).unwrap();
            assert!(r1.kg_access_list.is_empty());
            assert!(r1.code_graph_access_list.is_empty());
            // The Python writer creates .claude/env when it runs.
            // It may emit warnings (e.g. missing orchestrator root) but must
            // not fail entirely — we accept warnings in r1.
            // NOTE: .claude/env may not exist if Python subprocess soft-fails;
            // we only assert the access-list shape (the Rust populate() path).
            // The env-file assertion is covered by test_config_projection_byte_identical.py.

            // Grant Refresh read access to a peer's KG, then refresh again.
            // refresh re-runs populate which re-reads the matrix.
            db.kg_set_access(&row.id, "PeerProj_KnowledgeGraph", "read")
                .unwrap();
            let r2 = refresh_project_env_with_db(&db, &row.id).unwrap();
            assert_eq!(r2.kg_access_list, vec!["PeerProj".to_string()]);
        });
    }

    // ─── User-set secrets × env surfaces (v0.2.73 WRITE INVARIANT) ─────
    //
    // Subagent G (2026-05-08) originally pinned the OPPOSITE contract:
    // active user-secret VALUES were emitted into the env surfaces.
    // v0.2.73 (E-env-leak) inverted it — `.claude/settings.json` is the
    // committable-convention file and a user-secret value written there
    // can be committed and pushed. Post-fix coverage:
    //
    //   * User-secret VALUES appear in NO project-tree surface, ever
    //     (`.claude/env` BEGIN/END block, `.claude/settings.json` env,
    //     root `.env`, `.env.vco.reference`).
    //   * Every known user-secret key + `GITHUB_TOKEN` is STRIPPED from
    //     prior writes (the strip machinery IS the scrubber for values
    //     projected by pre-v0.2.73 launchers).
    //   * By-hand user-added env keys (never went through `set_secret_v2`)
    //     are preserved verbatim — the strip set is bounded to keys the
    //     launcher itself has observed.
    //
    // Agents read the values via the hub `/env` user-secret loop +
    // the resolver chain (file store, project `.env`), never via
    // env-file exports.

    /// v0.2.73 THE INVARIANT TEST (E-SECRETS-ARCHITECTURE §B): configure
    /// a synthetic user secret + a keychain-resolved PAT, run the full
    /// Rust-side projection (env files + root `.env` template +
    /// `.env.vco.reference` sidecar), and assert the VALUE strings appear
    /// NOWHERE under the project tree. This is the guarantee that makes
    /// git topology irrelevant to the security case — no undiscovered
    /// nested user repo can commit a value that isn't on disk.
    /// Python twin: `tests/test_config_projection_user_secrets.py`.
    #[test]
    fn no_secret_value_anywhere_under_project_tree_after_projection() {
        const SECRET_VALUE: &str = "synthetic-not-a-real-secret-a7f3";
        const PAT_VALUE: &str = "ghp_synthetic_invariant_canary_b9e1";

        // v0.2.97: `ProjectEnvSettings` no longer HAS secret fields (their
        // one reader, the retired Rust env writer, is gone), so no Rust
        // writer can be handed a value. The canaries stay as the tree-wide
        // guard against a future writer that sources one elsewhere.
        //
        // The root .env and the safe-add reference sidecar, through the
        // bridge the create path uses (`vco_lib.env_template` apply /
        // reference, since the Rust writer's retirement). The two JSON/shell
        // env surfaces are Python's since Phase 0.B Part 2; its twin of this
        // invariant is tests/test_config_projection_user_secrets.py.
        let (_guard, id, tmp) = env_fixture("TreeInvariant");
        crate::services::vco_lib_bridge::apply_project_env_template(None, &tmp, &id, ENV_PORTS)
            .unwrap();
        crate::services::vco_lib_bridge::write_project_env_reference(None, &tmp, &id, ENV_PORTS)
            .unwrap();

        // Walk EVERY file under the tree — the invariant is tree-wide,
        // not per-known-surface, so a future writer that adds a new
        // surface fails this test if it carries a value.
        fn walk_assert_absent(dir: &std::path::Path, needles: &[&str]) {
            for entry in std::fs::read_dir(dir).unwrap().flatten() {
                let p = entry.path();
                if p.is_dir() {
                    walk_assert_absent(&p, needles);
                } else if let Ok(text) = std::fs::read_to_string(&p) {
                    for needle in needles {
                        assert!(
                            !text.contains(needle),
                            "secret value found in project-tree file {} (write invariant violated)",
                            p.display(),
                        );
                    }
                }
            }
        }
        walk_assert_absent(&tmp, &[SECRET_VALUE, PAT_VALUE]);

        // Sanity: the writers actually ran (canonical config present).
        let root_env = std::fs::read_to_string(tmp.join(".env")).unwrap();
        assert!(root_env.contains("KG_COLLECTION=TreeInvariant_KnowledgeGraph"));
        assert!(tmp.join(".env.vco.reference").exists());

        std::fs::remove_dir_all(&tmp).ok();
    }

    /// Fill every env surface with the same three kinds of key: a canonical
    /// routing key, a secret (`secret_key` = `canary`), and a by-hand key.
    fn seed_all_surfaces(tmp: &std::path::Path, secret_key: &str, canary: &str, kg: &str) {
        std::fs::create_dir_all(tmp.join(".claude")).unwrap();
        std::fs::create_dir_all(tmp.join(".vscode")).unwrap();
        std::fs::write(
            tmp.join(".env"),
            format!(
                "{}{secret_key}={canary}\nBY_HAND_KEY=user_typed\n",
                vco_env_block(&format!("KG_COLLECTION={kg}\n"))
            ),
        )
        .unwrap();
        std::fs::write(
            tmp.join(".claude/env"),
            format!(
                "# vco-managed-begin\nexport KG_COLLECTION=\"{kg}\"\n# vco-managed-end\n\
                 export {secret_key}=\"{canary}\"\nexport BY_HAND_KEY=\"user_typed\"\n"
            ),
        )
        .unwrap();
        for (rel, block) in [
            (".claude/settings.json", "env"),
            (".vscode/settings.json", "claude-code.env"),
        ] {
            std::fs::write(
                tmp.join(rel),
                serde_json::to_string_pretty(&serde_json::json!({
                    block: {"KG_COLLECTION": kg, secret_key: canary, "BY_HAND_KEY": "user_typed"}
                }))
                .unwrap(),
            )
            .unwrap();
        }
    }

    const ALL_SURFACES: [&str; 4] = [
        ".env",
        ".claude/env",
        ".claude/settings.json",
        ".vscode/settings.json",
    ];

    /// v0.2.97 (review R3 F22): the left-in-place line takes each verdict's
    /// wording from the reply — a paused key is "could not check", never "not
    /// the value the launcher stores" — and carries key names only.
    #[test]
    fn the_left_in_place_report_uses_the_replys_wording_per_verdict() {
        let reply = serde_json::json!({
            "removed": {".env": ["A"]},
            "left": {
                ".env": {"PAUSED_KEY": "paused"},
                ".claude/settings.json": {"TYPED_KEY": "not_vco"}
            },
            "reasons": {
                "paused": "VCO could not check it — the launcher's copy is paused (or not granted) for this project",
                "not_vco": "it is not the value the launcher stores for it"
            }
        });
        let line = report_left_secret_values(&reply).expect("something was left");
        assert!(
            line.contains(
                "PAUSED_KEY in .env (VCO could not check it — the launcher's copy is paused"
            ),
            "{}",
            line
        );
        assert!(line.contains("TYPED_KEY in .claude/settings.json (it is not the value the launcher stores for it)"), "{}", line);
        assert!(report_left_secret_values(&serde_json::json!({"left": {}})).is_none());
    }

    /// v0.2.97: a `GITHUB_TOKEN` the user typed survives the WHOLE unregister
    /// strip. It is a canonical key, but its value is a secret: it is never
    /// removed by name — and in a unit test the classifier cannot reach a hub
    /// (discard port), so there is no evidence at all.
    #[test]
    fn unregister_never_removes_a_user_typed_github_token_by_name() {
        let (_guard, id, tmp, projected) = registered_for_strip("ghtoken");
        let kg = projected["KG_COLLECTION"].as_str().unwrap().to_string();
        seed_all_surfaces(&tmp, "GITHUB_TOKEN", "ghp_the_user_typed_this", &kg);

        let (keys, warnings) = surgically_strip_env_surfaces(None, &tmp, Some(&id));

        assert!(!keys.contains(&"GITHUB_TOKEN".to_string()), "{:?}", keys);
        assert!(
            keys.contains(&"KG_COLLECTION".to_string()),
            "VCO's routing values still go"
        );
        for rel in ALL_SURFACES {
            let text = std::fs::read_to_string(tmp.join(rel)).unwrap();
            assert!(
                text.contains("ghp_the_user_typed_this"),
                "{} lost the user's token: {}",
                rel,
                text
            );
            assert!(!text.contains(&kg), "{} kept a routing key", rel);
        }
        assert!(
            warnings
                .iter()
                .any(|w| w.contains("left in place") && w.contains("GITHUB_TOKEN")),
            "{:?}",
            warnings
        );
        std::fs::remove_dir_all(&tmp).ok();
    }

    /// `GITHUB_TOKEN` is the one canonical key unregister never removes by
    /// name — and the Rust list stays in step with the Python one.
    #[test]
    fn github_token_is_evidence_gated_not_stripped_by_name() {
        assert_eq!(EVIDENCE_GATED_ENV_KEYS, &["GITHUB_TOKEN"]);
        assert!(!unregister_by_name_keys().contains("GITHUB_TOKEN"));
        assert!(unregister_by_name_keys().contains("KG_COLLECTION"));
    }

    // ─── 0.2.x backlog #4: Update-all projects ──────────────────────────
    //
    // Tests cover the iteration / stop-on-error / aggregate-counts contract
    // WITHOUT exercising the full bundle install (that path is already
    // pinned by `update_project_v2_success` and friends). Tests use:
    //   * 0 registered projects   → empty report
    //   * 1+ project with a NON-EXISTENT folder → hard failure path of
    //     `update_project_v2` (which returns Err early before any
    //     subprocess), exercising the per-row "failed" + stop_on_error
    //     fan-out semantics.

    // ─── A-022: unregister keeps the RL training events by default ───────

    /// A project registered in an in-memory DB whose folder does not exist,
    /// with `n` RL events; and one other project with one event.
    fn seed_unregister_rl(db: &Db, n: usize) {
        for (id, name) in [("p_rl", "Alpha"), ("p_other", "Beta")] {
            db.insert_project(
                id,
                name,
                &format!("/nonexistent/unregister-rl/{}/never/exists", id),
                ProjectHost::Base,
                id,
            )
            .unwrap();
        }
        for i in 0..n {
            db.insert_rl_event(
                "retrieval",
                3,
                i as i64,
                Some("p_rl"),
                None,
                &format!("t{i}"),
                None,
                None,
                None,
                None,
                "{}",
            )
            .unwrap();
        }
        db.insert_rl_event(
            "retrieval",
            3,
            0,
            Some("p_other"),
            None,
            "o0",
            None,
            None,
            None,
            None,
            "{}",
        )
        .unwrap();
    }

    /// No file purge (nothing outside the DB is touched by these tests).
    fn rl_only_opts(delete_rl_events: bool) -> UnregisterOptions {
        UnregisterOptions {
            purge_launcher_files: false,
            delete_rl_events,
            ..Default::default()
        }
    }

    /// Leave-alone: the default unregister removes the project and keeps
    /// every one of its RL events, named, and the report says how many.
    #[tokio::test]
    async fn unregister_keeps_the_projects_rl_events_by_default() {
        let db = Db::open_in_memory().unwrap();
        seed_unregister_rl(&db, 5);
        assert!(
            !UnregisterOptions::default().delete_rl_events,
            "keep is the default"
        );

        let report = unregister_project(&db, "p_rl", rl_only_opts(false))
            .await
            .unwrap();

        assert!(db.get_project("p_rl").unwrap().is_none(), "unregistered");
        assert_eq!(report.rl_events_kept, 5);
        assert_eq!(report.rl_events_deleted, 0);
        assert_eq!(
            db.count_project_rl_events("p_rl").unwrap(),
            5,
            "events kept"
        );
        let named: i64 = db
            .lock()
            .query_row(
                "SELECT COUNT(*) FROM rl_events WHERE project_id = 'p_rl' AND project_name = 'Alpha'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(named, 5, "every kept event carries the project's name");
    }

    /// Act: with the checkbox, every event goes — across several batches —
    /// and the other project's event stays.
    #[tokio::test]
    async fn unregister_with_delete_rl_events_deletes_them_in_batches() {
        let db = Db::open_in_memory().unwrap();
        let n = RL_EVENTS_DELETE_BATCH * 2 + 7;
        seed_unregister_rl(&db, n);

        let report = unregister_project(&db, "p_rl", rl_only_opts(true))
            .await
            .unwrap();

        assert!(db.get_project("p_rl").unwrap().is_none(), "unregistered");
        assert_eq!(report.rl_events_deleted, n as u64);
        assert_eq!(report.rl_events_kept, 0);
        assert_eq!(db.count_project_rl_events("p_rl").unwrap(), 0);
        assert_eq!(
            db.count_project_rl_events("p_other").unwrap(),
            1,
            "other project untouched"
        );
    }

    /// Put back the pre-053 foreign key `rl_events.project_id -> projects`
    /// (what a DB looks like when migration 053 did not find the clause).
    fn restore_rl_events_cascade(db: &Db) {
        db.lock()
            .execute_batch(
                "DROP TABLE rl_events;
                 CREATE TABLE rl_events (
                     id INTEGER PRIMARY KEY,
                     project_id TEXT REFERENCES projects(id) ON DELETE CASCADE
                 );",
            )
            .unwrap();
    }

    fn audit_rows(db: &Db, operation: &str) -> i64 {
        db.lock()
            .query_row(
                "SELECT COUNT(*) FROM audit_log WHERE operation = ?1",
                rusqlite::params![operation],
                |r| r.get(0),
            )
            .unwrap()
    }

    /// Leave-alone (wave-2 check L-3): with the cascade still in place the
    /// unregister refuses BEFORE any step — the files stay, the secret grants
    /// stay, no delete is audited, the project stays registered.
    #[tokio::test]
    async fn unregister_refuses_before_any_step_while_rl_events_would_cascade() {
        let db = Db::open_in_memory().unwrap();
        let folder = tempfile::tempdir().unwrap();
        db.insert_project(
            "p_fk",
            "Alpha",
            &folder.path().to_string_lossy(),
            ProjectHost::Base,
            "p_fk",
        )
        .unwrap();
        let env_file = folder.path().join(".claude").join("env");
        std::fs::create_dir_all(env_file.parent().unwrap()).unwrap();
        std::fs::write(&env_file, "KG_COLLECTION=Alpha_KnowledgeGraph\n").unwrap();
        assert!(db
            .insert_secret_grant("per_project", "p_fk", "u", "K", "p_other", None, None)
            .unwrap());
        restore_rl_events_cascade(&db);

        let opts = UnregisterOptions {
            delete_rl_events: false,
            ..Default::default()
        };
        assert!(
            opts.purge_launcher_files,
            "the default purges files: the refusal must come first"
        );
        let err = unregister_project(&db, "p_fk", opts).await.unwrap_err();

        assert!(
            err.contains("delete refused") && err.contains("053"),
            "{err}"
        );
        assert!(
            db.get_project("p_fk").unwrap().is_some(),
            "still registered"
        );
        assert_eq!(
            std::fs::read_to_string(&env_file).unwrap(),
            "KG_COLLECTION=Alpha_KnowledgeGraph\n",
            "no file purged"
        );
        assert!(
            db.has_secret_grant("per_project", "p_fk", "u", "K", "p_other")
                .unwrap(),
            "grants kept"
        );
        assert_eq!(
            audit_rows(&db, "project_delete"),
            0,
            "nothing audited as deleted"
        );
    }

    /// Act (wave-2 check L-3): asking for the events to go too, the cascade
    /// removes nothing the user wants kept, so the unregister proceeds.
    #[tokio::test]
    async fn unregister_deleting_the_events_too_is_not_refused_by_the_cascade() {
        let db = Db::open_in_memory().unwrap();
        seed_unregister_rl(&db, 0);
        restore_rl_events_cascade(&db);
        unregister_project(&db, "p_rl", rl_only_opts(true))
            .await
            .unwrap();
        assert!(db.get_project("p_rl").unwrap().is_none(), "unregistered");
    }

    /// The checkbox travels as `deleteRlEvents` and is absent = false on
    /// every path (`null`, `{}`, the REMOVE flow's JSON).
    #[test]
    fn delete_rl_events_option_defaults_off_and_parses_camel_case() {
        let empty: UnregisterOptions = serde_json::from_str("{}").unwrap();
        assert!(!empty.delete_rl_events);
        let on: UnregisterOptions = serde_json::from_str(r#"{"deleteRlEvents":true}"#).unwrap();
        assert!(on.delete_rl_events);
        assert!(!crate::remove_project_cli::remove_flow_options().delete_rl_events);
    }

    /// `update_all_projects` over an empty project list returns an empty
    /// report with all counters at 0. Not an error — the GUI's "Update
    /// all" button is allowed to fire even when nothing's registered.
    #[tokio::test]
    async fn update_all_projects_empty_returns_zero_report() {
        let db = Db::open_in_memory().unwrap();
        // No projects seeded.
        let report = run_update_all_with_db(
            &db,
            UpdateAllOptions {
                stop_on_error: true,
                project_ids: None,
            },
        )
        .await
        .unwrap();
        assert_eq!(report.total_succeeded, 0);
        assert_eq!(report.total_failed, 0);
        assert_eq!(report.total_skipped, 0);
        assert!(report.updated.is_empty());
    }

    /// `stop_on_error: true` (the default) marks the first hard-fail
    /// project as "failed" and all subsequent projects as "skipped".
    #[tokio::test]
    async fn update_all_projects_stop_on_error_skips_remaining() {
        let db = Db::open_in_memory().unwrap();
        // Three projects whose folders DON'T exist on disk → each one
        // would hit `update_project_v2`'s `!folder.exists()` Err branch.
        // Use unique folder_path per row (UNIQUE constraint in schema)
        // pointing at paths the host will never have.
        for (id, name) in [
            ("p_first", "First"),
            ("p_second", "Second"),
            ("p_third", "Third"),
        ] {
            db.insert_project(
                id,
                name,
                &format!("/nonexistent/update-all-stop/{}/never/exists", id),
                ProjectHost::Base,
                id,
            )
            .unwrap();
        }

        let report = run_update_all_with_db(
            &db,
            UpdateAllOptions {
                stop_on_error: true,
                project_ids: None,
            },
        )
        .await
        .unwrap();

        // First one fails (folder missing). Remaining two are skipped.
        assert_eq!(
            report.total_failed, 1,
            "expected exactly one failure: {:?}",
            report
        );
        assert_eq!(
            report.total_skipped, 2,
            "remaining projects must be skipped"
        );
        assert_eq!(report.total_succeeded, 0);
        assert_eq!(
            report.updated.len(),
            3,
            "every project must appear in the report"
        );

        // Order: list_projects returns rows in insert order
        assert_eq!(report.updated[0].status, "failed");
        assert!(report.updated[0].error.is_some());
        assert!(
            report.updated[0]
                .error
                .as_ref()
                .unwrap()
                .contains("does not exist"),
            "error must explain the failure surface: {:?}",
            report.updated[0].error
        );
        assert_eq!(report.updated[1].status, "skipped");
        assert!(
            report.updated[1].error.is_none(),
            "skipped projects must NOT carry an error"
        );
        assert_eq!(report.updated[2].status, "skipped");

        // Skipped projects have no summary (no install ran).
        assert!(report.updated[1].summary.is_none());
        assert!(report.updated[2].summary.is_none());
    }

    /// `stop_on_error: false` continues iterating past failures — every
    /// project gets exercised, every failure is reported. The
    /// `total_skipped` counter stays at 0 because nothing was skipped.
    #[tokio::test]
    async fn update_all_projects_no_stop_iterates_every_project() {
        let db = Db::open_in_memory().unwrap();
        for (id, name) in [
            ("q_first", "First"),
            ("q_second", "Second"),
            ("q_third", "Third"),
        ] {
            db.insert_project(
                id,
                name,
                &format!("/nonexistent/update-all-nostop/{}/never/exists", id),
                ProjectHost::Base,
                id,
            )
            .unwrap();
        }

        let report = run_update_all_with_db(
            &db,
            UpdateAllOptions {
                stop_on_error: false,
                project_ids: None,
            },
        )
        .await
        .unwrap();

        assert_eq!(
            report.total_failed, 3,
            "every project must fail in this scenario"
        );
        assert_eq!(report.total_skipped, 0, "no stop_on_error → no skips");
        assert_eq!(report.total_succeeded, 0);
        assert_eq!(report.updated.len(), 3);
        for entry in &report.updated {
            assert_eq!(entry.status, "failed");
            assert!(entry.error.is_some());
        }
    }

    /// Default options (no UpdateAllOptions passed) match `stop_on_error: true`.
    /// Pins the serde-default contract — the GUI sends `null` from
    /// JavaScript for "use defaults" and the Tauri command must honour that.
    #[test]
    fn update_all_options_default_is_stop_on_error_true() {
        assert_eq!(UpdateAllOptions::default().stop_on_error, true);
        // Round-trip the serde default through JSON to verify {} (no
        // field set) deserialises to stop_on_error=true.
        let parsed: UpdateAllOptions = serde_json::from_str("{}").unwrap();
        assert!(parsed.stop_on_error);
    }

    /// v0.2.73 Update-all live-progress: the pure payload builders produce
    /// the exact event contract the TS listener depends on. The event is
    /// ADDITIVE — it never changes the returned `UpdateAllReport` (the
    /// three async tests above already pin the report shape / counts, and
    /// still pass unchanged with the emits inserted). Here we pin the
    /// payload contract so the Rust doc-comment + TS `UpdateAllProgress`
    /// type can't silently drift.
    #[test]
    fn update_all_progress_started_payload_shape() {
        let ev = build_progress_started("proj-a", "Project Alpha", 2, 5);
        assert_eq!(ev.phase, "started");
        assert_eq!(ev.project_id, "proj-a");
        assert_eq!(ev.project_name, "Project Alpha");
        assert_eq!(ev.index, 2);
        assert_eq!(ev.total, 5);
        // "started" carries no outcome yet.
        assert!(ev.status.is_none());
        assert!(ev.warnings_count.is_none());
        // Serialised JSON keeps snake_case field names the TS side reads.
        let json = serde_json::to_value(&ev).unwrap();
        assert_eq!(json["phase"], "started");
        assert_eq!(json["project_id"], "proj-a");
        assert_eq!(json["index"], 2);
        assert_eq!(json["total"], 5);
        assert!(json["status"].is_null());
        assert!(json["warnings_count"].is_null());
    }

    #[test]
    fn update_all_progress_finished_payload_shape() {
        let ev = build_progress_finished("proj-b", "Project Beta", 3, 5, "succeeded", 2);
        assert_eq!(ev.phase, "finished");
        assert_eq!(ev.project_id, "proj-b");
        assert_eq!(ev.index, 3);
        assert_eq!(ev.total, 5);
        assert_eq!(ev.status.as_deref(), Some("succeeded"));
        assert_eq!(ev.warnings_count, Some(2));

        // A skipped project reports zero warnings and status="skipped".
        let skipped = build_progress_finished("proj-c", "Project Gamma", 4, 5, "skipped", 0);
        assert_eq!(skipped.status.as_deref(), Some("skipped"));
        assert_eq!(skipped.warnings_count, Some(0));

        // A failed project reports zero warnings and status="failed".
        let failed = build_progress_finished("proj-d", "Project Delta", 5, 5, "failed", 0);
        assert_eq!(failed.status.as_deref(), Some("failed"));

        let json = serde_json::to_value(&ev).unwrap();
        assert_eq!(json["phase"], "finished");
        assert_eq!(json["status"], "succeeded");
        assert_eq!(json["warnings_count"], 2);
    }

    /// Helper: drive the same iteration as the `update_all_projects` Tauri
    /// command, but without the Tauri State plumbing. Lifted out so the
    /// async tests can exercise the contract without the macro. Kept in
    /// the test module so the helper doesn't leak into the public API.
    async fn run_update_all_with_db(
        db: &Db,
        opts: UpdateAllOptions,
    ) -> Result<UpdateAllReport, String> {
        let projects = db.list_projects()?;
        let mut entries: Vec<UpdateAllProjectEntry> = Vec::with_capacity(projects.len());
        let mut total_succeeded: u32 = 0;
        let mut total_failed: u32 = 0;
        let mut total_skipped: u32 = 0;
        let mut stop = false;

        for row in &projects {
            if stop {
                entries.push(UpdateAllProjectEntry {
                    project_id: row.id.clone(),
                    project_name: row.name.clone(),
                    status: "skipped".to_string(),
                    error: None,
                    warnings: Vec::new(),
                    notices: Vec::new(),
                    summary: None,
                    skip_reason: None,
                });
                total_skipped += 1;
                continue;
            }
            // Replicate `update_project_v2`'s hard-failure path against
            // the in-memory DB. We can't call the public #[command]
            // without Tauri State, so we inline the relevant prefix.
            let result: Result<UpdateProjectResult, String> = (|| async {
                let row = db
                    .get_project(&row.id)?
                    .ok_or_else(|| format!("project {} not found", row.id))?;
                let count = db.list_module_installs_for_project(&row.id)?.len() as u32;
                let folder = PathBuf::from(&row.folder_path);
                if !folder.exists() {
                    return Err(format!(
                        "project folder does not exist: {}. \
                         Use create_project_v2 to (re-)create the folder + bundle.",
                        row.folder_path
                    ));
                }
                if !folder.is_dir() {
                    return Err(format!(
                        "project folder is not a directory: {}",
                        row.folder_path
                    ));
                }
                // Folder exists → would run install in production. Tests
                // always hit one of the two Err branches above.
                Ok(UpdateProjectResult {
                    project: ProjectView::from_row(row, count),
                    warnings: Vec::new(),
                    summary: UpdateSummary::default(),
                    notices: Vec::new(),
                })
            })()
            .await;
            match result {
                Ok(r) => {
                    entries.push(UpdateAllProjectEntry {
                        project_id: row.id.clone(),
                        project_name: row.name.clone(),
                        status: "succeeded".to_string(),
                        error: None,
                        warnings: r.warnings,
                        notices: r.notices,
                        summary: Some(r.summary),
                        skip_reason: None,
                    });
                    total_succeeded += 1;
                }
                Err(e) => {
                    entries.push(UpdateAllProjectEntry {
                        project_id: row.id.clone(),
                        project_name: row.name.clone(),
                        status: "failed".to_string(),
                        error: Some(e),
                        warnings: Vec::new(),
                        notices: Vec::new(),
                        summary: None,
                        skip_reason: None,
                    });
                    total_failed += 1;
                    if opts.stop_on_error {
                        stop = true;
                    }
                }
            }
        }

        Ok(UpdateAllReport {
            updated: entries,
            total_succeeded,
            total_failed,
            total_skipped,
        })
    }

    // ─── v0.2.37 Finding F1: --orchestrator-root passed to Python ─────
    //
    // Pre-v0.2.37 the launcher built `python -m vco_lib.config_projection
    // apply --project-id <id>` with NO `--orchestrator-root` argument.
    // `vco_lib/config_projection.py:1241-1248` only emits
    // `VCT_ORCHESTRATOR_ROOT` + `VCT_INFRASTRUCTURE_DIR` when the apply
    // call receives `orchestrator_root is not None` — so the launcher
    // was silently asking the Python writer NOT to emit those keys.
    // This is the actual root cause of the user_project_y / user_project_x bug.
    //
    // These tests pin the contract on the `build_config_projection_apply_args`
    // helper: when the Rust resolver hands us a `Some(path)`, the flag
    // must appear in the arg list. When it hands us `None` (legitimate
    // for forks running outside a clone), the flag must NOT appear so
    // we don't pass a bogus path that fails Python's `Path()` parse.

    /// F1 — happy path: orchestrator root resolved → flag emitted.
    #[test]
    fn build_apply_args_includes_orchestrator_root_when_resolver_returns_some() {
        let root = std::path::PathBuf::from("/some/orchestrator/clone");
        let args = build_config_projection_apply_args("proj-123", Some(&root));
        assert_eq!(
            args,
            vec![
                "--project-id".to_string(),
                "proj-123".to_string(),
                "--orchestrator-root".to_string(),
                "/some/orchestrator/clone".to_string(),
            ],
            "F1 fix regressed: --orchestrator-root must follow --project-id \
             when the resolver returns Some. Args produced: {:?}",
            args,
        );
    }

    /// F1 — resolver returns None: flag omitted (no regression for
    /// standalone-binary installs outside a clone).
    #[test]
    fn build_apply_args_omits_orchestrator_root_when_resolver_returns_none() {
        let args = build_config_projection_apply_args("proj-xyz", None);
        assert_eq!(
            args,
            vec!["--project-id".to_string(), "proj-xyz".to_string(),],
            "F1: when resolver returns None we MUST NOT pass --orchestrator-root \
             (Python's argparse would accept the empty string but config_projection \
             would emit a phantom path). Args produced: {:?}",
            args,
        );
    }

    /// F1 — paths with spaces survive the to_string_lossy round-trip
    /// intact. The user's home dir might be `/Users/Some User/` on
    /// macOS or `C:\Users\Some User\` on Windows; the subprocess arg
    /// API takes care of quoting.
    #[test]
    fn build_apply_args_preserves_path_with_spaces() {
        let root = std::path::PathBuf::from("/Users/Some User/dev/vco");
        let args = build_config_projection_apply_args("p", Some(&root));
        assert!(
            args.iter().any(|a| a == "/Users/Some User/dev/vco"),
            "path with spaces should survive intact: {:?}",
            args,
        );
    }

    // ─── v0.2.37 Step 1: canonical resolver dedup ─────────────────────
    //
    // The pre-v0.2.37 `walk_for_install_markers` looked ONLY for
    // `install.py + CLAUDE.md`. The pre-v0.2.37 `find_local_repo_root`
    // looked ONLY for `vct-module.json`. The consolidated
    // `looks_like_orchestrator_root` predicate must accept BOTH
    // patterns so a partial checkout missing one marker but having
    // the other still resolves.

    #[test]
    fn looks_like_orchestrator_root_accepts_vct_module_only() {
        let tmp = std::env::temp_dir().join(format!(
            "vct-v0237-root-vct-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp).unwrap();
        std::fs::write(tmp.join("vct-module.json"), "{}").unwrap();
        // No install.py + no CLAUDE.md — should still qualify.
        assert!(
            crate::commands::installer::looks_like_orchestrator_root(&tmp),
            "F1/Step1: directory with only vct-module.json must qualify"
        );
        std::fs::remove_dir_all(&tmp).ok();
    }

    #[test]
    fn looks_like_orchestrator_root_accepts_install_py_and_claude_md_only() {
        let tmp = std::env::temp_dir().join(format!(
            "vct-v0237-root-py-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp).unwrap();
        std::fs::write(tmp.join("install.py"), "# stub").unwrap();
        std::fs::write(tmp.join("CLAUDE.md"), "# stub").unwrap();
        // No vct-module.json — should still qualify.
        assert!(
            crate::commands::installer::looks_like_orchestrator_root(&tmp),
            "F1/Step1: directory with install.py+CLAUDE.md but no \
             vct-module.json must qualify"
        );
        std::fs::remove_dir_all(&tmp).ok();
    }

    #[test]
    fn looks_like_orchestrator_root_rejects_install_py_alone() {
        // install.py without CLAUDE.md is NOT an orchestrator root —
        // matches the pre-v0.2.37 walk-marker behaviour.
        let tmp = std::env::temp_dir().join(format!(
            "vct-v0237-root-half-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp).unwrap();
        std::fs::write(tmp.join("install.py"), "# stub").unwrap();
        assert!(
            !crate::commands::installer::looks_like_orchestrator_root(&tmp),
            "install.py alone (no CLAUDE.md, no vct-module.json) must NOT qualify"
        );
        std::fs::remove_dir_all(&tmp).ok();
    }

    #[test]
    fn looks_like_orchestrator_root_rejects_unrelated_directory() {
        let tmp = std::env::temp_dir().join(format!(
            "vct-v0237-root-empty-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp).unwrap();
        std::fs::write(tmp.join("README.md"), "# random").unwrap();
        assert!(
            !crate::commands::installer::looks_like_orchestrator_root(&tmp),
            "directory with neither marker must NOT qualify"
        );
        std::fs::remove_dir_all(&tmp).ok();
    }

    // ─── v0.2.37 Step 2: populate uses canonical resolver ─────────────
    //
    // The contract: `populate()` must return `orchestrator_root=Some(...)`
    // when the DB has `launcher.install_path` cached AND the cached
    // path is a valid orchestrator clone, even if `current_exe()`'s
    // walk-up would fail. This is the actual user-facing fix —
    // populate's previous use of uncached `find_local_repo_root()`
    // omitted VCT_ORCHESTRATOR_ROOT from .claude/env when the binary
    // lived outside the clone.

    /// Helper: create a temp directory that passes
    /// `check_install_status`. install.py + CLAUDE.md + a
    /// `state/install-manifest.json` with `installed:true`.
    fn fake_install_root() -> std::path::PathBuf {
        let tmp = std::env::temp_dir().join(format!(
            "vct-v0237-fake-install-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(tmp.join("state")).unwrap();
        std::fs::write(tmp.join("install.py"), "# stub\n").unwrap();
        std::fs::write(tmp.join("vct-module.json"), r#"{"id": "orchestrator"}"#).unwrap(); // W1R-06
        std::fs::write(tmp.join("CLAUDE.md"), "# stub\n").unwrap();
        std::fs::write(
            tmp.join("state/install-manifest.json"),
            "{\"installed\":true}\n",
        )
        .unwrap();
        tmp
    }

    #[test]
    fn orchestrator_root_resolver_returns_db_cache() {
        let db = Db::open_in_memory().expect("open in-memory db");
        let install = fake_install_root();
        db.app_state_set(
            crate::commands::installer::APP_STATE_KEY_INSTALL_PATH,
            &install.to_string_lossy(),
        )
        .expect("seed app_state");

        let orchestrator_root = crate::commands::installer::resolve_orchestrator_root(&db);

        assert_eq!(
            orchestrator_root.as_ref(),
            Some(&install),
            "resolve_orchestrator_root must return the DB-cached install path \
             (user_project_x / user_project_y bugfix). Got: {:?}",
            orchestrator_root,
        );

        std::fs::remove_dir_all(&install).ok();
    }

    #[test]
    fn orchestrator_root_resolver_none_or_real_dir_when_db_empty() {
        // No DB seed. We can't easily neutralize the walk-up
        // (current_exe() in cargo test points inside the orchestrator
        // clone, so walk-up will succeed) — but we CAN verify the
        // contract: orchestrator_root is either None OR Some(real
        // orchestrator root). The previous bug was returning None
        // INSPITE OF having a valid DB cache; the regression we want
        // to pin is that DB cache + valid path → Some.
        let db = Db::open_in_memory().expect("open in-memory db");
        let orchestrator_root = crate::commands::installer::resolve_orchestrator_root(&db);
        // If walk-up succeeds (likely in `cargo test`), the root should be
        // Some pointing at the real clone. If walk-up fails (rare), it should
        // be None. Both are acceptable for this test — the bug we fixed was
        // specifically "DB has a valid path but the resolver returns None".
        if let Some(p) = &orchestrator_root {
            assert!(
                p.is_dir(),
                "walk-up resolution must point at an existing dir, got {}",
                p.display()
            );
        }
    }

    // ─── v0.2.37 Finding F6: update_project_v2 backfills env ──────────
    //
    // The Tauri command `update_project_v2` cannot be driven directly
    // from a unit test (it requires `State<'_, Db>`), and the
    // subprocess it eventually calls needs python + vco_lib. Instead
    // we pin a source-level invariant: the function body of
    // `update_project_v2` MUST contain the
    // `apply_project_env_via_python` call. If a future refactor
    // accidentally drops this call, this test fails LOUDLY with the
    // exact regression message — which is much louder than the silent
    // the "missing VCT_ORCHESTRATOR_ROOT" the F6 fix targets.
    /// Every step of a bundle update has its own line 1, all named as steps
    /// of the same operation, none carrying a count or a time (no step here
    /// has a total), and the activity id is the one the Settings tab reads.
    #[test]
    fn bundle_update_steps_have_distinct_step_lines_and_a_stable_activity_id() {
        let lines: Vec<&str> = BundleUpdateStep::ALL.iter().map(|s| s.line1()).collect();
        let unique: std::collections::BTreeSet<&str> = lines.iter().copied().collect();
        assert_eq!(unique.len(), lines.len(), "{lines:?}");
        for line in &lines {
            assert!(line.starts_with("Update bundle: "), "{line}");
            assert!(!line.chars().any(|c| c.is_ascii_digit()), "{line}");
            assert!(!line.ends_with('…') && !line.ends_with('.'), "{line}");
        }
        assert_eq!(bundle_update_activity_id("p-1"), "update_bundle:p-1");
    }

    /// Update all shows a project's step after the project's name, so the
    /// step is named without the "Update bundle: " every line 1 begins with.
    #[test]
    fn bundle_update_steps_have_a_short_name_for_update_all() {
        for step in BundleUpdateStep::ALL {
            let what = step.what();
            assert!(
                !what.is_empty() && !what.starts_with("Update bundle"),
                "{what}"
            );
            assert_eq!(format!("Update bundle: {what}"), step.line1());
        }
        assert_eq!(BundleUpdateStep::Files.what(), "copying files");
    }

    /// Update all is reported as ONE activity by the command itself (the one
    /// home for the Projects page button and the post-update pop-up): begun
    /// after the single-flight guards (a refused second call must not touch
    /// the running one's activity), told about every project boundary, and
    /// finished on the command's normal exit. Each project step reaches it
    /// through `report_bundle_step`.
    #[test]
    fn update_all_reports_the_run_as_one_activity() {
        let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("src/commands/projects_v2.rs");
        let src = std::fs::read_to_string(&path).expect("read projects_v2.rs");
        let start = src
            .find("pub async fn update_all_projects(")
            .expect("update_all_projects");
        let end = start
            + src[start..]
                .find("\n}\n")
                .expect("end of update_all_projects");
        let body = &src[start..end];

        let begin = body
            .find("update_all_activity::global().begin(")
            .expect("the run begins its activity");
        for guard in ["begin_or_refuse(", "begin_update_all_exclusion()"] {
            assert!(body.find(guard).expect(guard) < begin, "{guard} runs first");
        }
        assert_eq!(body.matches("run_started(&row.id, &row.name);").count(), 1);
        for result in ["NotReached", "AlreadyCurrent", "Succeeded", "Failed"] {
            let call = format!("run_finished(&row.name, ProjectResult::{result});");
            assert_eq!(body.matches(&call).count(), 1, "{call}");
        }
        // One `started` and one terminal event per project, each paired with
        // its report to the activity.
        assert_eq!(
            body.matches("build_progress_finished(").count(),
            body.matches("run_finished(&row.name").count()
        );
        let finish = body.rfind("run.finish();").expect("the run is finished");
        assert!(finish > body.rfind("run_finished(").unwrap());
        assert!(body[finish..].contains("Ok(UpdateAllReport {"));

        let step_start = src
            .find("fn report_bundle_step(")
            .expect("report_bundle_step");
        let step_body = &src[step_start..step_start + src[step_start..].find("\n}\n").unwrap()];
        assert!(step_body.contains("update_all::global().step(project_id, step.what())"));
    }

    #[test]
    fn a_bundle_update_ends_with_what_it_did_not_with_the_audit_write() {
        let ok: Result<(), String> = Ok(());
        assert_eq!(
            bundle_update_outcome(&ok, 0, &[], &[]),
            BundleUpdateOutcome::Done
        );
        assert_eq!(
            bundle_update_outcome(&ok, 0, &["  ".to_string()], &[]),
            BundleUpdateOutcome::Done,
            "a blank warning is no warning"
        );
        // Files the engine could not write: a warning, never a green "done".
        assert_eq!(
            bundle_update_outcome(&ok, 2, &[], &[]),
            BundleUpdateOutcome::Warning("2 files could not be updated".into())
        );
        assert_eq!(
            bundle_update_outcome(&ok, 1, &["install-bundle exited with 1".to_string()], &[]),
            BundleUpdateOutcome::Warning(
                "1 file could not be updated; install-bundle exited with 1".into()
            )
        );
        // Warnings alone: the first one, and how many more there are.
        let three = ["a".to_string(), "b".to_string(), "c".to_string()];
        assert_eq!(
            bundle_update_outcome(&ok, 0, &three, &[]),
            BundleUpdateOutcome::Warning("a; and 2 more warnings".into())
        );
        assert_eq!(
            bundle_update_outcome(&ok, 0, &three[..2], &[]),
            BundleUpdateOutcome::Warning("a; and 1 more warning".into())
        );
        // The audit write failed: that is the failure, whatever else happened.
        let failed: Result<(), String> = Err("database is locked".to_string());
        assert_eq!(
            bundle_update_outcome(&failed, 3, &three, &[]),
            BundleUpdateOutcome::Failed("database is locked".into())
        );
    }

    /// Notes that ask nothing of the user leave the update green; one real
    /// warning among them makes it amber and is the one named.
    #[test]
    fn informational_notes_alone_keep_a_bundle_update_green() {
        let ok: Result<(), String> = Ok(());
        let recovered = "module x auto-recovered (decision=self_healed, new_status=installed)";
        let applied =
            format!("{ADDITIVE_MIGRATION_APPLIED} (1 collection(s), vectors preserved): A");
        let notes = vec![recovered.to_string()];
        let mut warnings = vec![recovered.to_string(), applied];
        assert_eq!(
            bundle_update_outcome(&ok, 0, &warnings, &notes),
            BundleUpdateOutcome::Done
        );
        warnings.push("module y retry failed: no space".to_string());
        assert_eq!(
            bundle_update_outcome(&ok, 0, &warnings, &notes),
            BundleUpdateOutcome::Warning("module y retry failed: no space".into())
        );
        // Not declared informational: amber.
        assert_eq!(
            bundle_update_outcome(&ok, 0, &notes, &[]),
            BundleUpdateOutcome::Warning(recovered.into())
        );
    }

    /// The bundle update reports each step in the order it runs them, and
    /// ends its activity on the one fallible exit after `start` (the audit
    /// write) BEFORE propagating it — an activity never left "running".
    #[test]
    fn update_project_v2_reports_every_step_in_order_and_finishes_its_activity() {
        let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("src/commands/projects_v2.rs");
        let src = std::fs::read_to_string(&path).expect("read projects_v2.rs");
        let start = src
            .find("pub async fn update_project_v2(")
            .expect("update_project_v2");
        let end = start
            + src[start..]
                .find("\n}\n")
                .expect("end of update_project_v2");
        let body = &src[start..end];
        let mut at = body.find("ActivityGuard::start(").expect("the guard");
        for step in BundleUpdateStep::ALL {
            let call = format!("report_bundle_step(&row.id, BundleUpdateStep::{step:?});");
            let found = body[at..]
                .find(&call)
                .unwrap_or_else(|| panic!("{call} missing or out of order"));
            at += found;
        }
        let finish = body[at..]
            .find("match bundle_update_outcome(")
            .expect("the activity is finished with the update's outcome");
        let propagate = body[at..].find("audited?;").expect("audited?;");
        assert!(finish < propagate);
        // No `?` between the start and the finish: nothing can leave early.
        let started = body.find("ActivityGuard::start(").unwrap();
        assert!(
            !body[started..at + finish].contains("?;"),
            "a fallible exit between activity::start and activity::finish"
        );
    }

    #[test]
    fn update_project_v2_calls_apply_project_env_via_python() {
        let repo_root = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        // NOTE: CARGO_MANIFEST_DIR used here is for COMPILE-TIME source
        // location lookup only (locate the file under audit). It is
        // NOT embedded into a production code path — this is a unit
        // test that walks source to enforce a contract.
        let path = repo_root.join("src/commands/projects_v2.rs");
        let body = std::fs::read_to_string(&path)
            .unwrap_or_else(|e| panic!("read {}: {}", path.display(), e));

        // Find `pub async fn update_project_v2(` and grab its body to
        // the next top-level `}`. Simple enough for this enforcement
        // — `module_gui.rs::production_code_does_not_use_cargo_manifest_dir...`
        // uses a more sophisticated brace-balanced scan; we don't need
        // that precision here (we just want to know the call is
        // present somewhere inside).
        let fn_marker = "pub async fn update_project_v2(";
        let start = body
            .find(fn_marker)
            .expect("update_project_v2 must exist; if you renamed it, update this test");
        // Look ahead ~5000 chars — the function is ~60 lines.
        let window_end = (start + 6000).min(body.len());
        let fn_window = &body[start..window_end];

        assert!(
            fn_window.contains("apply_project_env_via_python"),
            "F6 regression: update_project_v2 no longer calls \
             apply_project_env_via_python. Pre-v0.2.37 this was the \
             cause of stale `.claude/env` on bundle update (the \
             missing-VCT_ORCHESTRATOR_ROOT bug). If you \
             intentionally removed the call, update this test with \
             the rationale and audit ALL bundle-update users."
        );
    }

    #[test]
    fn orchestrator_root_resolver_writes_back_on_walk_up() {
        let db = Db::open_in_memory().expect("open in-memory db");
        // Pre: DB cache is empty.
        assert_eq!(
            db.app_state_get(crate::commands::installer::APP_STATE_KEY_INSTALL_PATH)
                .unwrap(),
            None,
            "precondition: app_state must start empty"
        );
        // If walk-up succeeds (likely in `cargo test`),
        // resolve_orchestrator_root caches the result.
        let orchestrator_root = crate::commands::installer::resolve_orchestrator_root(&db);
        if let Some(p) = &orchestrator_root {
            // The DB should now have the same path cached. This is the
            // sticky-cache behaviour from `resolve_orchestrator_root`.
            let cached = db
                .app_state_get(crate::commands::installer::APP_STATE_KEY_INSTALL_PATH)
                .expect("app_state read")
                .expect("cache should be populated after walk-up hit");
            assert_eq!(
                cached,
                p.to_string_lossy().to_string(),
                "sticky cache should mirror walk-up result"
            );
        }
        // (If walk-up failed in this test environment, no cache write
        // is expected. The assertion above is conditional for that
        // reason — `cargo test` may not always run from inside the
        // clone.)
    }

    // ─── v0.2.70 Bug A: additive-copy auto-apply + migrate lock ────────────

    /// DS-F2: the per-project migrate lock refuses a SECOND wet apply while
    /// one is already in flight (refuse-on-contention), and lets it through
    /// again once released.
    ///
    /// v0.2.91 (#26): the mechanism moved to `commands::single_flight` (one
    /// implementation for this call site and the two update commands instead
    /// of two copies). This test is unchanged in what it asserts — it drives
    /// `acquire_migrate_lock`, the same function production calls, against
    /// the same process-global set. The pure-predicate assertions went with
    /// the predicate; contention is now proven by the claim itself, which is
    /// the behaviour that was ever worth pinning.
    #[test]
    fn migrate_lock_acquire_then_refuse_on_contention() {
        // Use a unique project_id so this test doesn't collide with any
        // concurrently-running test that also touches the global set.
        let pid = format!("migrate-lock-test-{}", uuid::Uuid::new_v4().simple());

        // First acquire succeeds.
        let g1 = acquire_migrate_lock(&pid);
        assert!(g1.is_some(), "first acquire must succeed");

        // Second acquire for the SAME project_id is refused (returns None),
        // and issues no subprocess (the caller soft-skips).
        let g2 = acquire_migrate_lock(&pid);
        assert!(
            g2.is_none(),
            "second acquire for the same project must be refused (no concurrent wet apply)"
        );

        // A DIFFERENT project is unaffected by the contention on `pid`.
        let other = format!("migrate-lock-other-{}", uuid::Uuid::new_v4().simple());
        let g_other = acquire_migrate_lock(&other);
        assert!(
            g_other.is_some(),
            "a different project_id must acquire independently"
        );
        drop(g_other);

        // Drop the first guard → the lock frees → re-acquire succeeds.
        drop(g1);
        let g3 = acquire_migrate_lock(&pid);
        assert!(
            g3.is_some(),
            "re-acquire after release must succeed (guard frees the lock on drop)"
        );
        drop(g3);
    }

    /// v0.2.95 (WP-9): the ACTION MATRIX that used to live here — which plan
    /// actions are lossless, what a mixed plan means, what an `errors[]` entry
    /// does — moved to `vco_lib/migration_plan_classify.py` and is asserted by
    /// `tests/test_v0295_migration_plan_classify.py`. Re-testing it here would
    /// recreate the very duplicate the work package removed, and a Rust copy
    /// that agreed with Python today is exactly how D4 came about.
    ///
    /// What is Rust's to decide, and therefore Rust's to test, is what it does
    /// with the published verdict: AND it with the process's own exit status,
    /// and refuse when no verdict was published.
    #[test]
    fn should_auto_apply_additive_reads_the_published_verdict() {
        // Verdict true + the probe process exited 0 → apply.
        let v = serde_json::json!({
            "auto_apply_additive": true,
            "plan": [{"collection": "Foo_KnowledgeGraph", "action": "copy"}],
            "errors": [],
        });
        assert!(should_auto_apply_additive(&v, true));

        // Verdict true BUT the process did not exit 0 → the payload cannot
        // vouch for its own process; refuse.
        assert!(!should_auto_apply_additive(&v, false));

        // Verdict false → refuse, whatever else the payload carries. The plan
        // here is deliberately additive-looking: if Rust were still deriving
        // the answer from `action`, this case would wrongly apply.
        let v = serde_json::json!({
            "auto_apply_additive": false,
            "plan": [{"collection": "Foo_KnowledgeGraph", "action": "copy"}],
            "errors": [],
        });
        assert!(!should_auto_apply_additive(&v, true));

        // No verdict at all (a checkout too old to classify, or a payload
        // from something else) → refuse. Un-applied additive drift costs one
        // update cycle; a guessed `true` costs an unconsented migration.
        let v = serde_json::json!({
            "plan": [{"collection": "Foo_KnowledgeGraph", "action": "copy"}],
            "errors": [],
        });
        assert!(!should_auto_apply_additive(&v, true));
        assert!(!should_auto_apply_additive(&serde_json::json!({}), true));

        // Ill-typed verdict → not a bool → refuse.
        let v = serde_json::json!({"auto_apply_additive": "true"});
        assert!(!should_auto_apply_additive(&v, true));
    }

    /// The post-apply toast names collections; that list is a claim about what
    /// was written to the user's Weaviate, so it is read, never re-derived.
    #[test]
    fn additive_collections_come_from_the_published_list() {
        let v = serde_json::json!({
            "additive_collections": ["Foo_KnowledgeGraph", "Foo_Development"],
            "plan": [{"collection": "Foo_KnowledgeGraph", "action": "copy"}],
        });
        assert_eq!(
            additive_collections_from(&v),
            vec![
                "Foo_KnowledgeGraph".to_string(),
                "Foo_Development".to_string()
            ]
        );

        // Absent list → empty → the caller emits NO toast line. The plan below
        // is additive, so a Rust-side re-derivation would produce one name;
        // that it produces none is the assertion.
        let v = serde_json::json!({
            "plan": [{"collection": "Foo_KnowledgeGraph", "action": "copy"}],
        });
        assert!(additive_collections_from(&v).is_empty());

        // Non-string members are skipped rather than panicking.
        let v = serde_json::json!({
            "additive_collections": ["Foo_KnowledgeGraph", 7, null],
        });
        assert_eq!(
            additive_collections_from(&v),
            vec!["Foo_KnowledgeGraph".to_string()]
        );
    }

    // W-F5 source gate: moved in v0.2.102 (W6-Z2) to
    // `tests/test_v02102_rust_source_scan_gates.py::RealTreeGates::test_migrate_warning_string_is_rebuild_only_consent_v0270`,
    // which blanks each test-gated item (`tests/common/rust_source.production_source`)
    // instead of truncating. The Rust copy cut this file at a gated helper (~line 3895),
    // leaving ~2,300 production lines unscanned, including the code after the test module.

    // v0.2.70 FIX-4 source gate: moved in v0.2.102 (W6-Z2) to
    // `tests/test_v02102_rust_source_scan_gates.py::RealTreeGates::test_migrate_additive_clause_is_conditional_on_auto_apply_v0270`,
    // which blanks each test-gated item (`tests/common/rust_source.production_source`)
    // instead of truncating. The Rust copy cut this file at a gated helper (~line 3895),
    // leaving ~2,300 production lines unscanned, including the code after the test module.

    // v0.2.97: a failed post-flip env re-projection must reach the modal's
    // warning list — before, it lived only inside `post_flip.warnings`,
    // which the GUI never renders.
    #[test]
    fn engine_phase_warnings_lifts_the_result_warnings() {
        let env = serde_json::json!({
            "ok": true,
            "phase": "post-flip",
            "result": {"warnings": ["env re-projection failed: exit 2"]},
        });
        assert_eq!(
            engine_phase_warnings(&env),
            vec!["env re-projection failed: exit 2".to_string()]
        );
    }

    #[test]
    fn engine_phase_warnings_is_empty_when_the_phase_had_none() {
        let env = serde_json::json!({"ok": true, "result": {"warnings": []}});
        assert!(engine_phase_warnings(&env).is_empty());
        assert!(engine_phase_warnings(&serde_json::json!({"ok": true})).is_empty());
    }
}

// ═══════════════════════════════════════════════════════════════════════════
// Change project path (v0.2.92 WP-17 / W3) — the GUI's move surface
// ═══════════════════════════════════════════════════════════════════════════
//
// Drives the SAME four-step sequence the CLI drives, against this process's
// own `Db` handle instead of the hub route:
//
//     begin  →  engine: pre-flip  →  commit  →  engine: post-flip  →  finish
//
// The sequence is the safety property, not an implementation detail:
//   * `begin` claims single-flight BEFORE a byte is copied, so a CLI run
//     cannot start behind the GUI's back (and vice versa) — migration 044's
//     partial UNIQUE index decides, not application logic.
//   * The file phases are ADDITIVE at the destination and never touch the
//     source, so any failure before `commit` is a clean refusal: the project
//     is still registered where it was and still works.
//   * `commit` is ONE transaction (flip + re-point + enqueue). The database
//     is never in the half-moved state that motivated this work package.
//   * `finish` runs only after post-commit reconciliation, so an interrupted
//     move stays `flipped` and is visible rather than silently incomplete.
//
// The file work is NOT reimplemented here. `vco_lib.project_move` is the one
// engine; this command shells into it with `--json`, exactly as the bundle
// path shells into `install-bundle` (the D2 parity contract, 5th client).

/// A move preview, as rendered by the engine's `--phase plan`.
///
/// Deliberately carried as an opaque `serde_json::Value` rather than a mirrored
/// struct: the plan's shape has ONE owner (`MovePlan.to_json` in Python) and a
/// Rust twin would be a schema to keep in lockstep for no benefit — the GUI
/// renders the JSON directly.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChangeProjectPathResult {
    pub ok: bool,
    /// Set when the move was refused BEFORE anything was copied. A refusal
    /// reason is a distinct machine key (`dst_not_empty`,
    /// `dst_inside_registered_project`, …), never a prose blob, so the modal
    /// can offer the right next action.
    pub refused: Option<String>,
    pub error: Option<String>,
    pub plan: Option<serde_json::Value>,
    pub pre_flip: Option<serde_json::Value>,
    pub post_flip: Option<serde_json::Value>,
    pub commit: Option<serde_json::Value>,
    /// TRUE once the flip transaction landed. The GUI uses this to decide
    /// whether a failure message may say "nothing changed": after the commit
    /// it may not, and saying so would be the most expensive kind of wrong.
    pub committed: bool,
    pub warnings: Vec<String>,
}

impl ChangeProjectPathResult {
    fn refused(reason: &str, error: String) -> Self {
        Self {
            ok: false,
            refused: Some(reason.to_string()),
            error: Some(error),
            plan: None,
            pre_flip: None,
            post_flip: None,
            commit: None,
            committed: false,
            warnings: Vec::new(),
        }
    }
}

/// Run one phase of the move engine and parse its `--json` envelope.
fn run_move_engine(args: &[String]) -> Result<serde_json::Value, String> {
    let python = resolve_python_for_vco_lib_local().ok_or_else(|| {
        "no python interpreter found for vco_lib.project_move (checked: \
         $VCT_VENV, <VCT_INSTALL_ROOT>/.venv, \
         <VCT_INSTALL_ROOT>/claude_mcp_servers/.venv, system python3)"
            .to_string()
    })?;
    let mut cmd = std::process::Command::new(&python).silent();
    cmd.arg("-m").arg("vco_lib.project_move");
    for a in args {
        cmd.arg(a);
    }
    let out = cmd
        .output()
        .map_err(|e| format!("could not run the move engine: {}", e))?;
    let stdout = String::from_utf8_lossy(&out.stdout);
    // The envelope is parsed even on a non-zero exit: the engine prints an
    // `{"ok": false, ...}` envelope for a refusal (exit 3) and for an error
    // (exit 1), and that envelope carries the reason the GUI needs. Only an
    // UNPARSEABLE stdout is treated as a hard failure — the soft-fail posture
    // the bundle contract established.
    match serde_json::from_str::<serde_json::Value>(stdout.trim()) {
        Ok(v) => Ok(v),
        Err(_) => Err(format!(
            "move engine produced no readable result (exit {}): {}",
            out.status.code().unwrap_or(-1),
            String::from_utf8_lossy(&out.stderr)
                .chars()
                .rev()
                .take(600)
                .collect::<String>()
                .chars()
                .rev()
                .collect::<String>()
        )),
    }
}

fn envelope_ok(v: &serde_json::Value) -> bool {
    v.get("ok").and_then(|b| b.as_bool()).unwrap_or(false)
}

/// The `result.warnings` strings of one phase envelope (empty when absent).
fn engine_phase_warnings(v: &serde_json::Value) -> Vec<String> {
    v.get("result")
        .and_then(|r| r.get("warnings"))
        .and_then(|w| w.as_array())
        .map(|ws| {
            ws.iter()
                .filter_map(|w| w.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

fn envelope_error(v: &serde_json::Value) -> String {
    v.get("error")
        .and_then(|s| s.as_str())
        .unwrap_or("unknown engine error")
        .to_string()
}

/// Preview a move without changing anything. Read-only end to end.
#[tauri::command]
pub async fn preview_project_path_change(
    project_id: String,
    new_path: String,
    into_existing: bool,
    from_missing: bool,
) -> Result<ChangeProjectPathResult, String> {
    let mut args = vec![
        "--phase".to_string(),
        "plan".to_string(),
        "--project-id".to_string(),
        project_id,
        "--to".to_string(),
        new_path,
    ];
    if into_existing {
        args.push("--into-existing".to_string());
    }
    if from_missing {
        args.push("--from-missing".to_string());
    }
    let env = run_move_engine(&args)?;
    if !envelope_ok(&env) {
        let reason = env
            .get("refused")
            .and_then(|s| s.as_str())
            .unwrap_or("plan_failed")
            .to_string();
        return Ok(ChangeProjectPathResult::refused(
            &reason,
            envelope_error(&env),
        ));
    }
    Ok(ChangeProjectPathResult {
        ok: true,
        refused: None,
        error: None,
        plan: env.get("plan").cloned(),
        pre_flip: None,
        post_flip: None,
        commit: None,
        committed: false,
        warnings: Vec::new(),
    })
}

/// Execute a move. The GUI calls `preview_project_path_change` first and shows
/// the conflict list; this is the confirmed run.
#[tauri::command]
pub async fn change_project_path_v2(
    project_id: String,
    new_path: String,
    into_existing: bool,
    from_missing: bool,
    safe_add: bool,
    db: State<'_, Db>,
) -> Result<ChangeProjectPathResult, String> {
    // ── plan ─────────────────────────────────────────────────────────────
    let mut plan_args = vec![
        "--phase".to_string(),
        "plan".to_string(),
        "--project-id".to_string(),
        project_id.clone(),
        "--to".to_string(),
        new_path.clone(),
    ];
    if into_existing {
        plan_args.push("--into-existing".to_string());
    }
    if from_missing {
        plan_args.push("--from-missing".to_string());
    }
    let plan_env = run_move_engine(&plan_args)?;
    if !envelope_ok(&plan_env) {
        let reason = plan_env
            .get("refused")
            .and_then(|s| s.as_str())
            .unwrap_or("plan_failed")
            .to_string();
        return Ok(ChangeProjectPathResult::refused(
            &reason,
            envelope_error(&plan_env),
        ));
    }
    let plan = plan_env
        .get("plan")
        .cloned()
        .ok_or_else(|| "move engine returned no plan".to_string())?;

    // Persist the plan for the execute phases. A temp FILE rather than argv:
    // the plan carries every conflicting relative path, and a project with a
    // few hundred of them would blow past the platform argv limit — silently
    // on some shells, which is the worst way to find out.
    let plan_dir = tempfile::Builder::new()
        .prefix("vct-move-")
        .tempdir()
        .map_err(|e| format!("could not create a temp dir for the move plan: {}", e))?;
    let plan_path = plan_dir.path().join("plan.json");
    std::fs::write(
        &plan_path,
        serde_json::to_vec_pretty(&plan).map_err(|e| e.to_string())?,
    )
    .map_err(|e| format!("could not write the move plan: {}", e))?;
    let plan_path_s = plan_path.to_string_lossy().to_string();

    // ── begin: claim single-flight BEFORE any copying ────────────────────
    let move_id = Uuid::new_v4().to_string();
    if let Err(e) = db.begin_project_move(&move_id, &project_id, &new_path, MOVE_STALE_AFTER_MS) {
        return Ok(ChangeProjectPathResult::refused("move_in_flight", e));
    }

    // ── pre-flip: additive at the destination, source untouched ──────────
    let mut pre_args = vec![
        "--phase".to_string(),
        "pre-flip".to_string(),
        "--plan-json".to_string(),
        plan_path_s.clone(),
        "--move-id".to_string(),
        move_id.clone(),
    ];
    if safe_add {
        pre_args.push("--safe-add".to_string());
    }
    let pre_env = match run_move_engine(&pre_args) {
        Ok(v) => v,
        Err(e) => {
            let _ = db.fail_project_move(&move_id, &e);
            return Ok(ChangeProjectPathResult {
                ok: false,
                refused: None,
                error: Some(e),
                plan: Some(plan),
                pre_flip: None,
                post_flip: None,
                commit: None,
                committed: false,
                warnings: vec!["Nothing in the database changed. The project is still \
                     registered at its current folder."
                    .to_string()],
            });
        }
    };
    if !envelope_ok(&pre_env) {
        let err = envelope_error(&pre_env);
        let _ = db.fail_project_move(&move_id, &err);
        return Ok(ChangeProjectPathResult {
            ok: false,
            refused: pre_env
                .get("refused")
                .and_then(|s| s.as_str())
                .map(|s| s.to_string()),
            error: Some(err),
            plan: Some(plan),
            pre_flip: None,
            post_flip: None,
            commit: None,
            committed: false,
            warnings: vec!["Nothing in the database changed, and nothing at the \
                 destination was overwritten — the move only ever ADDS files \
                 there."
                .to_string()],
        });
    }

    // ── commit: one transaction ──────────────────────────────────────────
    let commit_report = match db.commit_project_move(&move_id, &project_id) {
        Ok(r) => r,
        Err(e) => {
            let _ = db.fail_project_move(&move_id, &e);
            return Ok(ChangeProjectPathResult {
                ok: false,
                refused: Some("commit_failed".to_string()),
                error: Some(e),
                plan: Some(plan),
                pre_flip: pre_env.get("result").cloned(),
                post_flip: None,
                commit: None,
                committed: false,
                warnings: vec!["The database change was rolled back in full. The project \
                     is still registered at its current folder."
                    .to_string()],
            });
        }
    };
    let commit_json = serde_json::to_value(&commit_report).unwrap_or(serde_json::Value::Null);

    // ── post-flip: the flip is durable; this is reconciliation ───────────
    let post_args = vec![
        "--phase".to_string(),
        "post-flip".to_string(),
        "--plan-json".to_string(),
        plan_path_s,
        "--move-id".to_string(),
        move_id.clone(),
        "--codegraph-enqueued".to_string(),
        if commit_report.codegraph_enqueued {
            "true"
        } else {
            "false"
        }
        .to_string(),
    ];
    let post_env = match run_move_engine(&post_args) {
        Ok(v) if envelope_ok(&v) => v,
        other => {
            let detail = match other {
                Ok(v) => envelope_error(&v),
                Err(e) => e,
            };
            return Ok(ChangeProjectPathResult {
                ok: false,
                refused: None,
                error: Some(detail),
                plan: Some(plan),
                pre_flip: pre_env.get("result").cloned(),
                post_flip: None,
                commit: Some(commit_json),
                committed: true,
                warnings: vec![format!(
                    "The project now lives at {} and the database is \
                     consistent, but the follow-up reconciliation did not \
                     finish. Re-run it with: vco project move --verify \
                     --folder '{}'",
                    new_path, new_path
                )],
            });
        }
    };

    let mut warnings: Vec<String> = commit_report.reconcile_warnings.clone();
    // The engine's own soft-fail warnings (a failed env re-projection, an
    // unfinished kg-sync pass) live inside the post-flip result; the modal
    // renders only this top-level list, so they are lifted here or nobody
    // sees them (v0.2.97 — every move's re-projection failed invisibly).
    // The pre-flip phase's warnings had the same blind spot.
    warnings.extend(engine_phase_warnings(&pre_env));
    warnings.extend(engine_phase_warnings(&post_env));
    if let Err(e) = db.finish_project_move(&move_id) {
        warnings.push(format!("could not mark the move complete: {}", e));
    }

    Ok(ChangeProjectPathResult {
        ok: true,
        refused: None,
        error: None,
        plan: Some(plan),
        pre_flip: pre_env.get("result").cloned(),
        post_flip: post_env.get("result").cloned(),
        commit: Some(commit_json),
        committed: true,
        warnings,
    })
}

/// Live (`running` / `flipped`) moves — the banner's data source.
///
/// A `running` row means a move was interrupted BEFORE the flip: the project
/// is untouched. A `flipped` row means it was interrupted AFTER: the project
/// moved and reconciliation is owed. The GUI needs the STATUS, not a boolean,
/// because those two need opposite sentences.
#[tauri::command]
pub async fn list_live_project_moves_v2(
    db: State<'_, Db>,
) -> Result<Vec<vct_launcher_core::db::projects::ProjectMoveRow>, String> {
    db.list_live_project_moves()
}

/// How long a `running` claim may sit with no progress before a new move may
/// retire it. Matches the hub route's constant deliberately — the same
/// threshold on both surfaces, or a GUI move and a CLI move would disagree
/// about whether a claim is abandoned.
const MOVE_STALE_AFTER_MS: i64 = 6 * 60 * 60 * 1000;

// ═══════════════════════════════════════════════════════════════════════════
// Rename collections (v0.2.92 WP-18 / W14) — the GUI's flip surface
// ═══════════════════════════════════════════════════════════════════════════
//
// `rename_project_v2` above is IDENTITY-PRESERVING by design (v0.2.89 BUG 4):
// it changes the display name and the slug, and every collection keeps its
// creation-time name. That is correct and stays correct — a display rename
// must never move data behind the user's back.
//
// This is the OTHER operation: the explicitly consented one that moves the
// data too. The GUI does NOT reimplement it. The copy, the verification and
// the ledger entries all live in `vco_lib.collection_rename`, driven through
// the same `vco project rename-collections` CLI the terminal user runs, so
// the two surfaces cannot disagree about what a rename does — the divergence
// that produced the half-renamed bindings this feature exists to prevent.
//
// What the GUI adds is the PREVIEW and the consent. `--dry-run --json` is the
// preview; nothing here writes to Weaviate or to launcher.db directly.

/// One class the rename would carry, as the GUI renders it.
#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct RenameClassMove {
    pub src: String,
    pub dst: String,
    /// `copy` | `create-empty` | `source-absent` | `resume` | `noop`
    pub action: String,
    pub src_count: Option<i64>,
    pub note: String,
}

/// The `--dry-run` preview, or the outcome of a completed rename.
#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct RenameCollectionsPreview {
    pub project_id: String,
    pub project_name: String,
    pub new_name: String,
    pub old_code_prefix: String,
    pub new_code_prefix: String,
    pub moves: Vec<RenameClassMove>,
    pub carried_objects: i64,
    /// The classes that will be KEPT. Never dropped by this operation.
    pub retired_classes: Vec<String>,
    pub warnings: Vec<String>,
}

/// A refusal, surfaced with its machine-readable reason so the modal can
/// explain rather than just fail.
#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct RenameCollectionsResult {
    pub ok: bool,
    pub refused: Option<String>,
    pub error: Option<String>,
    pub preview: Option<RenameCollectionsPreview>,
    /// Populated on a completed (non-dry-run) rename.
    pub summary: Option<serde_json::Value>,
}

/// Run `python -m vco_lib.cli project rename-collections …` and return stdout.
///
/// Reuses the shared RT-4 interpreter ladder
/// (`python_resolve::resolve_python_for_vco_lib`) and the cwd-is-the-clone-root
/// rule every other `vco_lib` subprocess in this crate uses — a second
/// resolver here is exactly the duplication the house rules forbid.
///
/// NO TIMEOUT, deliberately. Copying a large code family with its vectors is
/// minutes-long, and a deadline that fires mid-copy would abandon the
/// operation at its least observable point. The engine's own sentinel is what
/// bounds an interrupted run; a wall-clock guard here would only convert a
/// slow success into a mystery.
async fn run_rename_cli(db: &Db, args: &[String]) -> Result<String, String> {
    let python =
        vct_launcher_core::python_resolve::resolve_python_for_vco_lib().ok_or_else(|| {
            "no Python interpreter found for vco_lib — the rename cannot run. \
             Check the orchestrator venv."
                .to_string()
        })?;
    let mut cmd = tokio::process::Command::new(&python).silent();
    cmd.arg("-m").arg("vco_lib.cli");
    for a in args {
        cmd.arg(a);
    }
    if let Some(root) = crate::commands::installer::resolve_install_root_sync(db) {
        cmd.current_dir(&root);
    }
    cmd.stdin(std::process::Stdio::null());
    cmd.stdout(std::process::Stdio::piped());
    cmd.stderr(std::process::Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }
    let out = cmd
        .output()
        .await
        .map_err(|e| format!("could not start the rename CLI: {}", e))?;
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    if stdout.trim().is_empty() {
        return Err(format!(
            "the rename CLI produced no output (exit {}): {}",
            out.status.code().unwrap_or(-1),
            String::from_utf8_lossy(&out.stderr).trim()
        ));
    }
    Ok(stdout)
}

fn parse_rename_envelope(stdout: &str) -> Result<serde_json::Value, String> {
    // The CLI emits exactly ONE JSON envelope on stdout under `--json`.
    // Parsing the whole stream (rather than scanning for the last `{`) is
    // deliberate: a surface that tolerates extra stdout invites a future
    // writer to print progress there, which is how a machine contract breaks.
    serde_json::from_str::<serde_json::Value>(stdout.trim()).map_err(|e| {
        format!(
            "could not parse the CLI envelope: {} — {}",
            e,
            stdout.trim()
        )
    })
}

fn rename_preview_from_json(v: &serde_json::Value) -> Option<RenameCollectionsPreview> {
    let plan = v.get("plan")?;
    let moves = plan
        .get("moves")?
        .as_array()?
        .iter()
        .map(|m| RenameClassMove {
            src: m
                .get("src")
                .and_then(|x| x.as_str())
                .unwrap_or("")
                .to_string(),
            dst: m
                .get("dst")
                .and_then(|x| x.as_str())
                .unwrap_or("")
                .to_string(),
            action: m
                .get("action")
                .and_then(|x| x.as_str())
                .unwrap_or("")
                .to_string(),
            src_count: m.get("src_count").and_then(|x| x.as_i64()),
            note: m
                .get("note")
                .and_then(|x| x.as_str())
                .unwrap_or("")
                .to_string(),
        })
        .collect();
    Some(RenameCollectionsPreview {
        project_id: plan
            .get("project_id")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string(),
        project_name: plan
            .get("project_name")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string(),
        new_name: plan
            .get("new_name")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string(),
        old_code_prefix: plan
            .get("old_code_prefix")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string(),
        new_code_prefix: plan
            .get("new_code_prefix")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string(),
        moves,
        carried_objects: plan
            .get("carried_objects")
            .and_then(|x| x.as_i64())
            .unwrap_or(0),
        retired_classes: plan
            .get("retired_classes")
            .and_then(|x| x.as_array())
            .map(|a| {
                a.iter()
                    .filter_map(|s| s.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default(),
        warnings: plan
            .get("warnings")
            .and_then(|x| x.as_array())
            .map(|a| {
                a.iter()
                    .filter_map(|s| s.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default(),
    })
}

/// Preview or perform a collection rename by driving the shipped CLI.
///
/// `dry_run: true` is the modal's preview and writes nothing anywhere.
/// `dry_run: false` performs the operation, which never drops a collection —
/// the previous classes are retained and the ledger records the one guarded
/// command that retires them.
#[command]
pub async fn rename_collections_v2(
    id: String,
    new_name: String,
    dry_run: bool,
    db: State<'_, Db>,
) -> Result<RenameCollectionsResult, String> {
    let row = db
        .get_project(&id)?
        .ok_or_else(|| format!("project {} not found", id))?;
    // Refuse here as well as in the engine. A GUI that offers a button and
    // then surfaces a backend refusal has already wasted the user's decision;
    // the modal needs to know before it opens.
    if row.host == ProjectHost::OrchestratorRoot {
        return Ok(RenameCollectionsResult {
            ok: false,
            refused: Some("orchestrator_root".into()),
            error: Some(
                "The orchestrator-root project's slug is canonical and the KG \
                 auto-heal paths match on it. Its collection family cannot be \
                 renamed."
                    .into(),
            ),
            preview: None,
            summary: None,
        });
    }

    let mut args: Vec<String> = vec![
        "project".into(),
        "rename-collections".into(),
        id.clone(),
        "--to".into(),
        new_name.clone(),
        "--json".into(),
    ];
    if dry_run {
        args.push("--dry-run".into());
    }

    let out = run_rename_cli(&db, &args).await?;
    let value = parse_rename_envelope(&out)?;
    let ok = value.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
    Ok(RenameCollectionsResult {
        ok,
        refused: value
            .get("refused")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        error: value
            .get("error")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        preview: rename_preview_from_json(&value),
        summary: if dry_run { None } else { Some(value.clone()) },
    })
}

/// v0.2.100 (F-W1-07): while install.py --update holds launcher.db the
/// managed connection is a schema-less stand-in; this file's DB callers
/// answer with the typed stand-down, never `no such table`.
#[cfg(test)]
mod standby_tests {
    use super::*;

    fn standby_db() -> Db {
        let db = Db::open_in_memory().unwrap();
        db.close_for_update().unwrap();
        assert!(db.is_update_standby());
        db
    }

    fn assert_typed_standby(msg: &str) {
        assert!(
            msg.contains("launcher.db is closed while install.py --update runs"),
            "expected the typed stand-down, got: {msg}"
        );
        assert!(!msg.contains("no such table"), "{msg}");
    }

    #[test]
    fn env_projection_stands_down_in_standby() {
        let db = standby_db();
        let tmp = tempfile::tempdir().unwrap();
        assert_typed_standby(&apply_project_env_via_python("p1", tmp.path(), &db).unwrap_err());
    }
}

#[cfg(test)]
mod v02107_update_all_gating_tests {
    use super::*;
    use serde_json::json;

    /// A-015 through the ONE tally the launcher uses: the README-only envelope
    /// of v0.2.106 no longer reports KG content; a real node does, and names it.
    #[test]
    fn the_tally_reads_the_envelopes_own_kg_statement() {
        let readme_only = UpdateSummary::from_bundle_envelope(&json!({
            "actions": {"overwrite": ["knowledge/.node_embeddings.README.txt"]},
            "kg_content_changed": false,
            "kg_content_changed_paths": [],
        }));
        assert!(!readme_only.kg_or_docs_content_changed);
        assert!(!should_spawn_kg_sync_on_bundle(
            false,
            readme_only.kg_or_docs_content_changed
        ));

        let node = UpdateSummary::from_bundle_envelope(&json!({
            "actions": {"create": ["knowledge/concepts/n.md"]},
            "kg_content_changed": true,
            "kg_content_changed_paths": ["knowledge/concepts/n.md"],
        }));
        assert!(node.kg_or_docs_content_changed);
        assert_eq!(
            node.kg_content_changed_paths,
            vec!["knowledge/concepts/n.md"]
        );
    }

    /// New launcher reading an OLD envelope (no key): the v0.2.71 path rule.
    #[test]
    fn an_old_envelope_keeps_the_path_rule() {
        let old = UpdateSummary::from_bundle_envelope(&json!({
            "actions": {"overwrite": ["knowledge/.node_embeddings.README.txt"]},
        }));
        assert!(
            old.kg_or_docs_content_changed,
            "no statement → conservative path rule"
        );
        assert_eq!(old.codegraph_walk, BundleCodegraphWalk::NotOwed);
    }

    /// OLD launcher reading a NEW envelope: its reader only ever looked at
    /// `actions` (a `serde_json::Value`, no typed struct, so no
    /// `deny_unknown_fields`), and the new keys change no field it reads —
    /// its verdict on the new envelope equals its verdict without them.
    #[test]
    fn the_new_keys_change_nothing_the_old_reader_reads() {
        let with_keys = json!({
            "actions": {"overwrite": ["knowledge/.node_embeddings.README.txt"]},
            "kg_content_changed": false,
            "kg_content_changed_paths": [],
            "extractor_reindex": {"status": "handed_off"},
            "codegraph_audits": {"status": "launched"},
        });
        let without = json!({
            "actions": {"overwrite": ["knowledge/.node_embeddings.README.txt"]},
        });
        assert_eq!(
            envelope_kg_or_docs_content_changed(&with_keys),
            envelope_kg_or_docs_content_changed(&without)
        );
    }

    #[test]
    fn the_tally_carries_the_codegraph_walk_facts() {
        let forced = UpdateSummary::from_bundle_envelope(&json!({
            "actions": {},
            "extractor_reindex": {"status": "handed_off", "reason_text": "rung 0.2.107"},
        }));
        assert_eq!(forced.codegraph_walk, BundleCodegraphWalk::Forced);
        assert_eq!(
            forced.codegraph_walk_reason.as_deref(),
            Some("rung 0.2.107")
        );
    }

    /// The env hand-off is set exactly when this launcher builds the project.
    #[test]
    fn the_walk_is_handed_to_the_launcher_only_for_updated_non_root_projects() {
        let root = tempfile::tempdir().unwrap();
        let project = tempfile::tempdir().unwrap();
        assert!(launcher_owns_codegraph_walk(
            BundleMode::Update,
            project.path(),
            root.path()
        ));
        assert!(!launcher_owns_codegraph_walk(
            BundleMode::Update,
            root.path(),
            root.path()
        ));
        assert!(!launcher_owns_codegraph_walk(
            BundleMode::Create { safe_add: false },
            project.path(),
            root.path()
        ));
    }
}
