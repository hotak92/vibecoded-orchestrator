//! Identity + legacy-collection commands (PR-8 / v0.2.11).
//!
//! Surfaces project KG / code-graph / display-name identity to the GUI so
//! the per-project Identity tab can edit them without going through the
//! seven-knob `KG/Codegraph` form. Also exposes detection + cleanup for
//! the legacy `ClaudeOrchestrator_*` Weaviate collections that pre-0.2.11
//! installs accumulated thanks to the hardcoded "ClaudeOrchestrator"
//! project name (PR-7's domain — these helpers are READ + EXPLICIT-DELETE
//! only, never auto-migrate).
//!
//! Design constraints:
//!   * Cross-OS via `std::path::Path` — no `#[cfg(target_os)]` branches.
//!   * Defensive about PR-3-v2: detects the orchestrator-root project row
//!     by SLUG / HOST string, never via an exhaustive `ProjectHost` match
//!     (the enum may grow an `OrchestratorRoot` variant when PR-3-v2
//!     lands; we don't want this file to bit-rot in either direction).
//!   * Soft-fail throughout: a partial-success update returns warnings so
//!     the UI can toast them without blocking the rest of the save.

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use tauri::{command, State};

use crate::commands::installer::find_local_repo_root;
use crate::commands::project_env_settings;
use crate::commands::projects_v2::{refresh_project_env_with_db, sanitize_kg_collection};
use crate::db::Db;
use crate::project_naming::canonical_class_prefix;

// ─── Constants ───────────────────────────────────────────────────────────

/// Slug used by PR-3-v2's migration 013 for the auto-registered orchestrator
/// root project row. Both the slug and the legacy host string are checked at
/// runtime so this file stays correct whether migration 013 has landed yet.
const ORCHESTRATOR_ROOT_SLUG: &str = "orchestrator-root";

/// Host string PR-3-v2 plans to use for the auto-registered root row.
const ORCHESTRATOR_ROOT_HOST: &str = "orchestrator_root";

/// Suffixes used by the code-graph schema. Mirrors the canonical list in
/// `commands::kg::is_codegraph_class`. Kept private here because we
/// purposefully avoid coupling to that function's signature — the helper
/// is a `fn` not a `pub fn`, and re-exporting it for one consumer would be
/// over-coupling.
const CODE_GRAPH_SUFFIXES: &[&str] = &[
    "CodeModule",
    "CodeClass",
    "CodeFunction",
    "CodeAPI",
    "CodeInteraction",
];

/// Legacy code-graph prefix that pre-0.2.11 installs used because hooks +
/// install.py hardcoded `PROJECT_NAME=ClaudeOrchestrator`. PR-7 fixes the
/// write path; PR-8 surfaces the read path so users with stale data can
/// see + clean it up.
const LEGACY_CODEGRAPH_PREFIX: &str = "ClaudeOrchestrator";

// ─── Detect orchestrator-root ───────────────────────────────────────────

/// True when the project row looks like the orchestrator-root row that
/// PR-3-v2's migration 013 auto-registers. Two-prong heuristic so this
/// stays correct both before and after PR-3-v2 lands:
///   1. slug == "orchestrator-root" (the migration always sets this).
///   2. host string == "orchestrator_root" (set when the `ProjectHost`
///      enum gains the variant).
/// Either is enough on its own — they're written in lock-step by the
/// migration but the slug check matches even on pre-migration databases
/// where a user manually slugged a clone-folder project as
/// "orchestrator-root".
fn is_orchestrator_root_row(slug: &str, host_str: &str) -> bool {
    slug == ORCHESTRATOR_ROOT_SLUG || host_str == ORCHESTRATOR_ROOT_HOST
}

// ─── ProjectIdentity ─────────────────────────────────────────────────────

#[derive(Debug, Clone, Serialize)]
pub struct ProjectIdentity {
    pub project_id: String,
    pub name: String,
    pub folder_path: String,
    pub host: String,
    pub slug: String,
    /// True for the orchestrator-root project row (PR-3-v2).
    pub is_orchestrator_root: bool,
    /// Resolved KG collection name (from `project_kg_bindings.role='primary'`,
    /// or sanitized project name as fallback when no row exists yet).
    pub kg_collection: String,
    /// Resolved code-graph prefix (from `project_codegraph_bindings`, or
    /// sanitized project name as fallback).
    pub code_graph_project: String,
    /// Identity source-of-truth file on disk (`.vscode/settings.json` for
    /// user projects, `.claude/settings.json` for the orchestrator root).
    /// Pure UI hint — the launcher always writes both surfaces.
    pub identity_source: String,
    /// Bundled-launcher version exported by the clone's `vct-module.json`,
    /// when the row is the orchestrator root and the file is readable.
    /// Pure UI hint; identity edits don't consume this.
    pub vct_module_version: Option<String>,
}

#[command]
pub async fn get_project_identity(
    project_id: String,
    db: State<'_, Db>,
) -> Result<ProjectIdentity, String> {
    get_project_identity_with_db(&db, &project_id)
}

/// Inner helper without Tauri State. Used by the Tauri command and by
/// `update_project_identity` (which calls back into the identity read at
/// the end of its own flow).
pub fn get_project_identity_with_db(db: &Db, project_id: &str) -> Result<ProjectIdentity, String> {
    let row = db
        .get_project(project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;

    let host_str = row.host.as_str().to_string();
    let is_root = is_orchestrator_root_row(&row.slug, &host_str);

    // Resolve KG collection. Priority: existing `primary` binding → sanitized
    // project name fallback. The fallback matches what `populate_kg_bindings`
    // would have written, so the field is never empty.
    let kg_collection = db
        .list_project_kg_bindings(project_id)
        .ok()
        .and_then(|bindings| {
            bindings
                .into_iter()
                .find(|b| b.role == "primary")
                .map(|b| b.collection_name)
        })
        .unwrap_or_else(|| format!("{}_KnowledgeGraph", sanitize_kg_collection(&row.name)));

    // Resolve code-graph prefix similarly. The FALLBACK (no binding row
    // yet) uses `canonical_class_prefix` — the same single-source-of-
    // truth sanitizer the Python analyze script uses (bug 0.7, v0.2.15).
    // The previous `sanitize_kg_collection` fallback produced a
    // different prefix for `Camel_Case` (→ `CamelCase`) than the
    // analyze script (→ `Camel_Case`), wedging the codegraph build
    // on Weaviate's case-insensitive class-name collision.
    //
    // If `canonical_class_prefix` rejects the name (empty / leading
    // digit / etc.) we fall back to the legacy `sanitize_kg_collection`
    // which never rejects — losing parity is better than crashing the
    // identity-fetch endpoint, and the legacy path's "Project" fallback
    // keeps the UI usable.
    let code_graph_project = db
        .get_project_codegraph_binding(project_id)
        .ok()
        .flatten()
        .map(|b| b.collection_prefix)
        .unwrap_or_else(|| {
            canonical_class_prefix(&row.name).unwrap_or_else(|_| sanitize_kg_collection(&row.name))
        });

    // Source-of-truth file:
    //   - orchestrator root: `.claude/settings.json` (the clone is the
    //     orchestrator itself; no `.vscode/settings.json::claude-code.env`
    //     is special-cased for it).
    //   - everything else: `.vscode/settings.json`. The launcher writes
    //     `.claude/settings.json` too, but the VS Code extension is the
    //     primary consumer for user-project identity.
    let identity_source = if is_root {
        ".claude/settings.json".to_string()
    } else {
        ".vscode/settings.json".to_string()
    };

    let vct_module_version = if is_root {
        read_vct_module_version(Path::new(&row.folder_path))
    } else {
        None
    };

    Ok(ProjectIdentity {
        project_id: row.id,
        name: row.name,
        folder_path: row.folder_path,
        host: host_str,
        slug: row.slug,
        is_orchestrator_root: is_root,
        kg_collection,
        code_graph_project,
        identity_source,
        vct_module_version,
    })
}

#[derive(Debug, Deserialize)]
pub struct UpdateProjectIdentityReq {
    /// New KG collection name. Optional — `None` leaves it alone.
    pub kg_collection: Option<String>,
    /// New code-graph prefix. Optional — `None` leaves it alone.
    pub code_graph_project: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct UpdateProjectIdentityResult {
    pub identity: ProjectIdentity,
    pub warnings: Vec<String>,
}

///
/// F3: the core's env re-projection is a Python subprocess (300 s cap), so
/// the sync core runs on the blocking pool, not a tokio worker. The DB
/// writes live inside the closure, so a join failure is propagated.
#[command]
pub async fn update_project_identity(
    project_id: String,
    req: UpdateProjectIdentityReq,
    app: tauri::AppHandle,
) -> Result<UpdateProjectIdentityResult, String> {
    crate::commands::blocking::run_with_db_on_blocking_pool(
        app,
        "update_project_identity",
        move |db| update_project_identity_checked(db, &project_id, req, false),
    )
    .await?
}

/// v0.2.105: [`update_project_identity_with_db`] behind the shared-KG
/// primary check ([`check_shared_primary`]). A user's explicit edit naming
/// the shared collection is REFUSED; a re-detect from disk (`drop_refused`)
/// keeps the rest of its update and drops only the KG part, with a warning —
/// a settings file that an older update projected the shared name into must
/// not re-apply the defect.
pub fn update_project_identity_checked(
    db: &Db,
    project_id: &str,
    mut req: UpdateProjectIdentityReq,
    drop_refused: bool,
) -> Result<UpdateProjectIdentityResult, String> {
    let mut notes: Vec<String> = Vec::new();
    let proposed = req
        .kg_collection
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    if let Some(kg) = proposed {
        match check_shared_primary(db, project_id, &kg) {
            SharedPrimaryCheck::Allowed => {}
            SharedPrimaryCheck::Unchecked(w) => notes.push(w),
            SharedPrimaryCheck::Refused(msg) if drop_refused => {
                req.kg_collection = None;
                notes.push(format!("KG collection from disk not applied: {}", msg));
            }
            SharedPrimaryCheck::Refused(msg) => return Err(msg),
        }
    }
    let mut res = update_project_identity_with_db(db, project_id, &req)?;
    res.warnings.extend(notes);
    Ok(res)
}

/// Inner helper. The Tauri command above is a thin wrapper; this is the
/// real implementation, callable from `redetect_project_identity` without
/// re-acquiring Tauri state.
pub fn update_project_identity_with_db(
    db: &Db,
    project_id: &str,
    req: &UpdateProjectIdentityReq,
) -> Result<UpdateProjectIdentityResult, String> {
    let row = db
        .get_project(project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;

    let mut warnings: Vec<String> = Vec::new();

    // ─── KG collection update ──────────────────────────────────────
    if let Some(new_kg) = req.kg_collection.as_ref().map(|s| s.trim()) {
        if new_kg.is_empty() {
            return Err("kg_collection cannot be empty".into());
        }
        if !is_valid_collection_name(new_kg) {
            return Err(format!(
                "kg_collection '{}' contains invalid characters \
                 (allowed: A-Z a-z 0-9 _; must start with a letter)",
                new_kg
            ));
        }

        // Preserve any non-collection-name fields on the existing primary
        // binding (embedding dim, weaviate URL, etc.). Falls through to
        // populate-time defaults when no row exists yet.
        let existing = db
            .list_project_kg_bindings(project_id)
            .ok()
            .and_then(|bindings| bindings.into_iter().find(|b| b.role == "primary"));

        let embedding_dim = existing
            .as_ref()
            .and_then(|b| b.embedding_dim)
            .unwrap_or(1024);
        // v0.2.97: carry an existing value through the rename, never invent
        // one — a binding's Weaviate URL is not read (the machine row is), and
        // the literal this wrote could only drift from it.
        let weaviate_url = existing.as_ref().and_then(|b| b.weaviate_url.clone());

        if let Err(e) = db.set_project_kg_binding(
            project_id,
            "primary",
            new_kg,
            Some(embedding_dim),
            existing.as_ref().and_then(|b| b.kg_dir_path.as_deref()),
            weaviate_url.as_deref(),
            &existing
                .as_ref()
                .map(|b| b.config.clone())
                .unwrap_or(serde_json::Value::Null),
        ) {
            warnings.push(format!("set_project_kg_binding(primary): {}", e));
        }

        db.audit(
            "kg_binding_update",
            Some(project_id),
            None,
            &serde_json::json!({
                "field": "collection_name",
                "new_value": new_kg,
            }),
        )
        .ok();
    }

    // ─── Code-graph prefix update ──────────────────────────────────
    if let Some(new_cg) = req.code_graph_project.as_ref().map(|s| s.trim()) {
        if new_cg.is_empty() {
            return Err("code_graph_project cannot be empty".into());
        }
        if !is_valid_collection_name(new_cg) {
            return Err(format!(
                "code_graph_project '{}' contains invalid characters \
                 (allowed: A-Z a-z 0-9 _; must start with a letter)",
                new_cg
            ));
        }

        let existing = db.get_project_codegraph_binding(project_id).ok().flatten();

        let embedding_model = existing
            .as_ref()
            .and_then(|b| b.embedding_model.clone())
            .unwrap_or_else(|| "codesage-large-v2".to_string());
        let embedding_dim = existing
            .as_ref()
            .and_then(|b| b.embedding_dim)
            .unwrap_or(2048);

        if let Err(e) = db.set_project_codegraph_binding(
            project_id,
            new_cg,
            Some(&embedding_model),
            Some(embedding_dim),
            existing
                .as_ref()
                .and_then(|b| b.last_analyzed_commit.as_deref()),
            existing.as_ref().and_then(|b| b.last_analyzed_at),
            existing.as_ref().map(|b| b.enabled).unwrap_or(true),
            &existing
                .as_ref()
                .map(|b| b.config.clone())
                .unwrap_or(serde_json::Value::Null),
        ) {
            warnings.push(format!("set_project_codegraph_binding: {}", e));
        }

        db.audit(
            "codegraph_binding_update",
            Some(project_id),
            None,
            &serde_json::json!({
                "field": "collection_prefix",
                "new_value": new_cg,
            }),
        )
        .ok();
    }

    // ─── Re-write env surfaces ────────────────────────────────────
    //
    // The launcher's env writers consume `populate(...).kg_collection`
    // for `KG_COLLECTION` and the sanitized project name for the
    // code-graph prefix. Both flow through the canonical install env
    // pair builder, so a single `refresh_project_env_with_db` call
    // propagates the new identity to the three settings surfaces
    // (`.claude/env`, `.claude/settings.json` env block, and either
    // `.vscode/settings.json::claude-code.env` for user projects or
    // the orchestrator root's own self-managed equivalent). Soft-fail
    // so a partial-success identity update still updates the DB.
    if let Err(e) = refresh_project_env_with_db(db, project_id) {
        warnings.push(format!("refresh_project_env: {}", e));
    }

    // Re-read identity so the response reflects post-update state.
    let identity = match get_project_identity_with_db(db, project_id) {
        Ok(i) => i,
        Err(e) => {
            return Err(format!(
                "identity updated but re-read failed: {}. {} warning(s) accumulated: {}",
                e,
                warnings.len(),
                warnings.join("; ")
            ));
        }
    };

    // Audit the per-row updates only — refresh_project_env_with_db
    // logs its own changes via the audit hooks in kg/codegraph commands.
    let _ = row; // row borrowed only for the existence check
    Ok(UpdateProjectIdentityResult { identity, warnings })
}

/// Re-read identity hints from the on-disk env files. Useful when the user
/// edited `.vscode/settings.json::claude-code.env` by hand and wants the
/// launcher DB / cached values to catch up. Reads:
///   - For orchestrator root: `.claude/settings.json::env` AND
///     `vct-module.json::name` (display name) AND
///     `vct-module.json::version`.
///   - For user projects: `.vscode/settings.json::claude-code.env` AND
///     `.claude/settings.json::env` (deep-merged in disk order; the
///     `.vscode/` keys win when both define the same key, matching the
///     extension's own consumption order).
#[command]
pub async fn redetect_project_identity(
    project_id: String,
    app: tauri::AppHandle,
    db: State<'_, Db>,
) -> Result<UpdateProjectIdentityResult, String> {
    let row = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?;

    let folder = PathBuf::from(&row.folder_path);
    let host_str = row.host.as_str().to_string();
    let is_root = is_orchestrator_root_row(&row.slug, &host_str);

    let mut warnings: Vec<String> = Vec::new();
    let orchestrator_root = crate::services::vco_lib_bridge::resolve_orchestrator_root(&db);
    let disk_env = read_on_disk_env(
        orchestrator_root.as_deref(),
        &folder,
        is_root,
        &mut warnings,
    );

    // Read identity-relevant keys.
    let new_kg = disk_env.get("KG_COLLECTION").cloned();
    let new_cg = disk_env.get("CODE_GRAPH_PROJECT").cloned();

    // For the orchestrator root, also pull display name from vct-module.json
    // (it's the canonical name for the clone itself).
    let new_name: Option<String> = if is_root {
        read_vct_module_name(&folder)
    } else {
        None
    };

    // Apply.
    let identity_req = UpdateProjectIdentityReq {
        kg_collection: new_kg,
        code_graph_project: new_cg,
    };
    // F3: the update core re-projects env (a Python subprocess, 300 s cap)
    // — run it on the blocking pool, not a tokio worker. A join failure
    // surfaces through the same `Err` arm as a failed update.
    let pid = project_id.clone();
    let res = crate::commands::blocking::run_with_db_on_blocking_pool(
        app,
        "redetect_project_identity",
        move |db| update_project_identity_checked(db, &pid, identity_req, true),
    )
    .await
    .and_then(|r| r);
    let mut update_result = match res {
        Ok(r) => r,
        Err(e) => {
            return Err(format!("redetect: update_project_identity failed: {}", e));
        }
    };
    update_result.warnings.extend(warnings);

    // Orchestrator-root name rewrite is an extra step — touches `projects`
    // table directly via the existing rename path. We DO NOT rename the
    // folder; just the displayed name.
    if is_root {
        if let Some(name) = new_name {
            let trimmed = name.trim();
            if !trimmed.is_empty() && trimmed != row.name {
                if let Err(e) = db.rename_project(&row.id, trimmed, None) {
                    update_result
                        .warnings
                        .push(format!("rename_project (root display name): {}", e));
                }
            }
        }
    }

    // Re-read identity one more time to surface post-rename state.
    let identity = match get_project_identity_with_db(&db, &project_id) {
        Ok(i) => i,
        Err(e) => {
            return Err(format!(
                "redetect succeeded but final read failed: {}. {} warning(s): {}",
                e,
                update_result.warnings.len(),
                update_result.warnings.join("; ")
            ));
        }
    };
    Ok(UpdateProjectIdentityResult {
        identity,
        warnings: update_result.warnings,
    })
}

// ─── Legacy code-graph collection detection ─────────────────────────────

#[derive(Debug, Clone, Serialize)]
pub struct LegacyCodegraphCollection {
    /// Full Weaviate class name (e.g. "ClaudeOrchestrator_CodeFunction").
    pub class: String,
    /// Suffix without the prefix (e.g. "CodeFunction").
    pub suffix: String,
    /// Approximate object count via the Weaviate Aggregate query (0 when
    /// the count call fails — the surface is purely informational).
    pub object_count: u32,
}

#[derive(Debug, Clone, Serialize)]
pub struct LegacyCodegraphReport {
    /// One entry per `<LEGACY_CODEGRAPH_PREFIX>_<Suffix>` class found in
    /// Weaviate's schema with at least one object.
    pub collections: Vec<LegacyCodegraphCollection>,
    /// Project rows whose code-graph prefix is NOT
    /// `LEGACY_CODEGRAPH_PREFIX` — these are candidates for re-analysis if
    /// the user accepts the offer.
    pub affected_projects: Vec<AffectedProject>,
    /// v0.2.15 (0.4) addition: orphan code-graph classes that match a
    /// known project's name case-insensitively but use a different
    /// prefix than the project's current canonical prefix. Empty when
    /// no orphans exist OR no projects exist. See `OrphanCollectionGroup`
    /// for the rationale (multi-generation cruft from VCO's prefix
    /// algorithm changing across releases).
    pub orphan_groups: Vec<OrphanCollectionGroup>,
    /// True when at least one legacy collection has > 0 objects AND at
    /// least one affected project exists. Drives the launcher first-startup
    /// banner. v0.2.15: also true when at least one orphan group has
    /// > 0 objects.
    pub action_recommended: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct AffectedProject {
    pub project_id: String,
    pub name: String,
    pub current_prefix: String,
}

/// v0.2.15 (0.4): one orphan-prefix generation detected for a known
/// project. Background: VCO's project-name → class-prefix sanitizer has
/// changed across releases (folder-name pre-v0.2.0, lowercase-collapse
/// in mid-v0.2.x, the `canonical_class_prefix` of v0.2.15). Long-lived
/// projects (especially `orchestrator_root` projects that maintainers
/// track across versions) accumulate one set of code-graph classes per
/// sanitizer-generation, all case-insensitively colliding with each
/// other under Weaviate's class-name uniqueness rules.
///
/// Each orphan group represents ONE non-canonical prefix found in
/// Weaviate that:
///   * matches a project case-insensitively when both are lowercased
///     and stripped of non-alphanumerics, AND
///   * differs from that project's CURRENT canonical prefix.
///
/// The user is offered a per-group delete with an explicit object count
/// + name. NEVER auto-deleted: some orphans may be intentional
/// multi-version comparison data the user wants to keep.
#[derive(Debug, Clone, Serialize)]
pub struct OrphanCollectionGroup {
    /// The non-canonical prefix (e.g. "My_Project", "Vibecoded_orchestrator").
    pub prefix: String,
    /// The project the orphan most likely belongs to. May be heuristic
    /// (case-insensitive normalised-name match).
    pub matched_project_id: String,
    /// The project's name as the user sees it in the launcher.
    pub matched_project_name: String,
    /// The project's CURRENT canonical prefix (what new analyses will
    /// write to). Useful in the UI to render "My_Project (orphan) →
    /// VibeCodedOrchestrator (current)".
    pub current_prefix: String,
    /// Per-suffix collection list. Same shape as the legacy
    /// `LegacyCodegraphCollection` entries so the UI can render them
    /// uniformly.
    pub collections: Vec<LegacyCodegraphCollection>,
    /// Sum of `object_count` across `collections`. Pre-computed so the
    /// UI doesn't have to.
    pub total_objects: u32,
}

/// Scan Weaviate for `ClaudeOrchestrator_*` code-graph collections.
///
/// READ-ONLY. Does not modify Weaviate or the launcher DB. Returns a
/// report that drives the one-time "VCO 0.2.11 fixed a code-graph naming
/// bug" notification. The notification only fires when `action_recommended`
/// is true; the report itself is safe to call any time.
///
/// v0.2.16 (W4 / 0.11): `include_untracked_projects` controls whether
/// collections whose prefix doesn't map to a currently-tracked project
/// appear in the report. The GUI default is `Some(false)` — clean
/// view, only orphans of currently-tracked projects surface in the
/// wizard. The advanced /preferences/weaviate-untracked route passes
/// `Some(true)` to see the full inventory (data from since-deleted
/// projects, ad-hoc analyses, etc). Defaulting to `Some(false)` keeps
/// pre-v0.2.16 callers (frontend code that doesn't pass the param)
/// on the clean view automatically.
#[command]
pub async fn list_legacy_codegraph_collections(
    db: State<'_, Db>,
    include_untracked_projects: Option<bool>,
) -> Result<LegacyCodegraphReport, String> {
    let include_untracked = include_untracked_projects.unwrap_or(false);
    let base = resolve_weaviate_url(&db);
    let client = match vct_launcher_core::services::loopback_http::client_for(
        &base,
        std::time::Duration::from_secs(10),
    ) {
        Ok(c) => c,
        Err(e) => return Err(format!("http client: {}", e)),
    };

    let schema_resp = match client.get(format!("{}/v1/schema", &base)).send().await {
        Ok(r) => r,
        Err(e) => {
            // Weaviate unreachable → empty report, not an error. The
            // launcher's first-startup banner stays hidden in that case.
            tracing::warn!("[vct] list_legacy_codegraph_collections: {}", e);
            return Ok(LegacyCodegraphReport {
                collections: Vec::new(),
                affected_projects: Vec::new(),
                orphan_groups: Vec::new(),
                action_recommended: false,
            });
        }
    };

    if !schema_resp.status().is_success() {
        return Ok(LegacyCodegraphReport {
            collections: Vec::new(),
            affected_projects: Vec::new(),
            orphan_groups: Vec::new(),
            action_recommended: false,
        });
    }
    let schema: serde_json::Value = match schema_resp.json().await {
        Ok(v) => v,
        Err(e) => return Err(format!("schema parse: {}", e)),
    };

    let classes = schema
        .get("classes")
        .and_then(|c| c.as_array())
        .cloned()
        .unwrap_or_default();

    let mut collections = Vec::new();
    // v0.2.15 (0.4): also bucket every NON-legacy code-graph class by
    // prefix so we can later cross-reference against project names. The
    // BTreeMap keeps prefix order deterministic in the report (helpful
    // for stable Svelte rendering + test assertions).
    let mut code_graph_by_prefix: std::collections::BTreeMap<
        String,
        Vec<LegacyCodegraphCollection>,
    > = std::collections::BTreeMap::new();
    for cls in &classes {
        let name = cls
            .get("class")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        if name.is_empty() {
            continue;
        }
        // First: classify by suffix. Any class whose suffix isn't one
        // of the five code-graph entity types is irrelevant to this
        // wizard (it might be a KG class, a `_Development` class, etc).
        let (prefix, suffix) = match split_codegraph_class_name(&name) {
            Some(parts) => parts,
            None => continue,
        };
        // Best-effort object count via the ONE live-count home
        // (v0.2.105): this wizard is an explicit user action, so its
        // classes are counted live even though they sit outside every
        // project's read scope — and each successful count refreshes the
        // launcher.db count cache. A FAILED live count skips the class
        // (the pre-v0.2.105 behaviour): the wizard never shows a cached
        // number it could not verify live, because its emptiness check
        // (count == 0) must rest on a fresh measurement (v0.2.105 fix).
        let count = vct_launcher_core::weaviate_counts::wizard_display_count(
            &vct_launcher_core::weaviate_counts::count_and_cache(&db, &client, &base, &name).await,
        )
        .map(|n| n as u32);
        let count = match count {
            Some(c) if c > 0 => c,
            // Skip empty classes either way — they're noise that lingers
            // because Weaviate doesn't auto-delete on object drain — and
            // skip classes whose live count FAILED (no cached fallback).
            _ => continue,
        };
        let entry = LegacyCodegraphCollection {
            class: name.clone(),
            suffix: suffix.to_string(),
            object_count: count,
        };
        if prefix == LEGACY_CODEGRAPH_PREFIX {
            // Goes into the legacy list (unchanged from v0.2.14 behaviour).
            collections.push(entry);
        } else {
            // Candidate orphan: bucket by prefix for matching against
            // project rows below.
            code_graph_by_prefix
                .entry(prefix.to_string())
                .or_default()
                .push(entry);
        }
    }

    // Find user projects whose code-graph prefix is NOT the legacy one.
    // (Project rows that intentionally use the legacy prefix get ignored —
    // they're the consumers of the data, not victims of the bug.)
    //
    // FALLBACK sanitizer is `canonical_class_prefix` (single source of
    // truth with the Python analyze script, bug 0.7). See the note in
    // `get_project_identity` above for why we fall back further to
    // `sanitize_kg_collection` on canonical-side rejection.
    //
    // v0.2.15 (0.4): also collect every project's identity (id, name,
    // canonical_prefix) so we can match orphan code-graph prefixes
    // against them. `project_identities` is the unfiltered list;
    // `affected_projects` is the legacy-cleanup subset.
    // v0.2.75 (C-10): collect (id, name, binding_prefix) once, then derive
    // BOTH views from it: the per-project resolved prefix (binding-first,
    // used for attribution below) AND the FAIL-CLOSED protected set — for
    // every live project the binding prefix AND the current name-derived
    // canonical. Pre-fix only the resolved prefix was protected, so after a
    // rename that left the binding on the OLD prefix, a rebuild's NEW
    // name-derived classes were attributed as a deletable orphan group
    // (SEV-1). See `protected_codegraph_prefixes`.
    let project_rows: Vec<(String, String, Option<String>)> = match db.list_projects() {
        Ok(rows) => rows
            .into_iter()
            .map(|row| {
                let binding_prefix = db
                    .get_project_codegraph_binding(&row.id)
                    .ok()
                    .flatten()
                    .map(|b| b.collection_prefix);
                (row.id, row.name, binding_prefix)
            })
            .collect(),
        Err(_) => Vec::new(),
    };
    let protected_prefixes = protected_codegraph_prefixes(
        project_rows
            .iter()
            .map(|(_, name, binding)| (name.as_str(), binding.as_deref())),
    );
    let project_identities: Vec<(String, String, String)> = project_rows
        .into_iter()
        .map(|(id, name, binding_prefix)| {
            let prefix = binding_prefix.unwrap_or_else(|| {
                canonical_class_prefix(&name).unwrap_or_else(|_| sanitize_kg_collection(&name))
            });
            (id, name, prefix)
        })
        .collect();

    // v0.2.106: only projects whose CURRENT prefix holds no code-graph data
    // are offered a Re-analyze (field report: 21 offered, 20 of them already
    // populated under their own prefix).
    let prefixes_with_data: std::collections::HashSet<String> =
        code_graph_by_prefix.keys().cloned().collect();
    let affected_projects = projects_needing_reanalysis(&project_identities, &prefixes_with_data);

    // v0.2.15 (0.4): build orphan groups. For each orphan prefix found
    // in Weaviate, attempt to attribute it to a known project via the
    // case-insensitive normalised-name match.
    //
    // v0.2.16 (W4 / 0.11): unmatched prefixes (no current project owns
    // them) are surfaced as "untracked" groups ONLY when
    // `include_untracked == true`. Default (false) keeps the wizard's
    // visual clutter down by hiding data from since-deleted projects.
    let orphan_groups = build_orphan_groups(
        code_graph_by_prefix,
        &project_identities,
        &protected_prefixes,
        include_untracked,
    );

    let action_recommended = (!collections.is_empty() && !affected_projects.is_empty())
        || orphan_groups.iter().any(|g| g.total_objects > 0);
    Ok(LegacyCodegraphReport {
        collections,
        affected_projects,
        orphan_groups,
        action_recommended,
    })
}

/// The legacy-cleanup wizard's "Re-analyze" list: every project whose
/// code-graph prefix is not the legacy one AND whose current prefix holds no
/// code-graph data yet. `prefixes_with_data` is the set of prefixes with at
/// least one non-empty code-graph class (the scan skips empty classes), keyed
/// exactly as Weaviate names them — the same exact match the orphan
/// protection (`protected_codegraph_prefixes`) uses.
///
/// Pre-v0.2.106 the second condition was missing, so every project was
/// offered a re-analysis whenever the legacy collections existed, including
/// projects whose own graph was already complete.
pub(crate) fn projects_needing_reanalysis(
    project_identities: &[(String, String, String)],
    prefixes_with_data: &std::collections::HashSet<String>,
) -> Vec<AffectedProject> {
    project_identities
        .iter()
        .filter(|(_id, _name, prefix)| prefix != LEGACY_CODEGRAPH_PREFIX)
        .filter(|(_id, _name, prefix)| !prefixes_with_data.contains(prefix))
        .map(|(id, name, prefix)| AffectedProject {
            project_id: id.clone(),
            name: name.clone(),
            current_prefix: prefix.clone(),
        })
        .collect()
}

/// Split a Weaviate class name into `(prefix, suffix)` where suffix is
/// one of the five canonical code-graph suffixes. Returns `None` for
/// any name that isn't a code-graph class (KG / Development / other
/// shapes fall through).
fn split_codegraph_class_name(class_name: &str) -> Option<(&str, &str)> {
    // Iterate suffixes longest-first to handle the `CodeAPI` ⊂ `CodeAPIWhatever`
    // case if it ever arises (it doesn't today, but cheap insurance).
    for suffix in CODE_GRAPH_SUFFIXES {
        let needle = format!("_{}", suffix);
        if let Some(stripped) = class_name.strip_suffix(&needle) {
            return Some((stripped, suffix));
        }
    }
    None
}

/// v0.2.75 (C-10): FAIL-CLOSED protected-prefix set for the orphan surfaces.
///
/// A prefix reachable from EITHER a live project's binding row OR its current
/// sanitized `projects.name` must never be listed (detection /
/// `build_orphan_groups`) or deleted (delete boundary /
/// `cleanup_orphan_codegraph_collections`) as an orphan. The two can diverge
/// after a rename (binding still on the OLD prefix while the rebuild spawn
/// writes under the NEW name-derived one — the C-10 split), and pre-fix only
/// the binding-first resolved prefix was protected, so the freshly-rebuilt
/// NEW classes were attributable AND deletable. Protecting BOTH is
/// fail-closed: at worst a genuinely-stale prefix that happens to collide
/// with a live project's name derivation stays listed as active — never the
/// reverse.
///
/// Input: `(project_name, binding_prefix)` per live project. Both derivations
/// of the name are included (`canonical_class_prefix` with the
/// `sanitize_kg_collection` fallback — the same chain every producer uses).
pub(crate) fn protected_codegraph_prefixes<'a>(
    projects: impl IntoIterator<Item = (&'a str, Option<&'a str>)>,
) -> std::collections::HashSet<String> {
    let mut out = std::collections::HashSet::new();
    for (name, binding_prefix) in projects {
        if let Some(b) = binding_prefix {
            if !b.is_empty() {
                out.insert(b.to_string());
            }
        }
        let derived = canonical_class_prefix(name).unwrap_or_else(|_| sanitize_kg_collection(name));
        if !derived.is_empty() {
            out.insert(derived);
        }
    }
    out
}

/// v0.2.15 (0.4) orphan-group construction, extracted pure (v0.2.75, C-10) so
/// the never-flag-live-canonical guard is unit-testable without Weaviate.
///
/// For each orphan prefix found in Weaviate, attribute it to a known project
/// via the case-insensitive normalised-name match — EXCEPT prefixes in
/// `protected_prefixes` (see `protected_codegraph_prefixes`): those are the
/// ACTIVE class set of some live project (reachable via its binding row or
/// its current name) and must never surface as deletable orphans.
fn build_orphan_groups(
    code_graph_by_prefix: std::collections::BTreeMap<String, Vec<LegacyCodegraphCollection>>,
    project_identities: &[(String, String, String)],
    protected_prefixes: &std::collections::HashSet<String>,
    include_untracked: bool,
) -> Vec<OrphanCollectionGroup> {
    let mut orphan_groups: Vec<OrphanCollectionGroup> = Vec::new();
    for (prefix, entries) in code_graph_by_prefix {
        // Skip prefixes reachable from ANY live project — binding row OR
        // current sanitized name (v0.2.75 C-10 fail-closed guard; was
        // binding-first-resolved-prefix only).
        if protected_prefixes.contains(&prefix) {
            continue;
        }
        // Try to attribute by case-insensitive normalised-name match.
        let normalised_prefix = normalise_prefix_for_match(&prefix);
        let matched = project_identities.iter().find(|(_, name, _)| {
            normalise_prefix_for_match(&canonical_class_prefix(name).unwrap_or_default())
                == normalised_prefix
                || normalise_prefix_for_match(&sanitize_kg_collection(name)) == normalised_prefix
                || normalise_prefix_for_match(name) == normalised_prefix
        });
        let (matched_id, matched_name, current_prefix) = match matched {
            Some((id, name, current)) => (id.clone(), name.clone(), current.clone()),
            None => {
                if include_untracked {
                    // Untracked-projects view: surface the prefix with
                    // empty matched_* / current_prefix fields. The
                    // advanced page displays these as "no project
                    // currently linked".
                    (String::new(), String::new(), String::new())
                } else {
                    // Default GUI behaviour: hide untracked prefixes.
                    continue;
                }
            }
        };
        let total: u32 = entries.iter().map(|e| e.object_count).sum();
        orphan_groups.push(OrphanCollectionGroup {
            prefix,
            matched_project_id: matched_id,
            matched_project_name: matched_name,
            current_prefix,
            collections: entries,
            total_objects: total,
        });
    }
    orphan_groups
}

/// v0.2.74 (B-B): pure per-class refusal decision for the orphan-cleanup
/// delete boundary. Returns `Some(reason)` when the class must NOT be deleted,
/// or `None` when it is a safe orphan delete candidate.
///
/// Refuses when: (a) the class is not a code-graph class; (b) it carries the
/// legacy prefix (that has its own audited surface); (c) — the HARD GUARD — its
/// prefix EXACTLY matches an ACTIVE canonical prefix (deleting it would destroy
/// a live per-project collection). Keeping this pure makes the safety guard
/// unit-testable without a live Weaviate / DB.
fn orphan_cleanup_refusal_reason(
    class: &str,
    active_canonical_prefixes: &std::collections::HashSet<String>,
    legacy_prefix: &str,
) -> Option<String> {
    let (prefix, _suffix) = match split_codegraph_class_name(class) {
        Some(parts) => parts,
        None => {
            return Some(format!(
                "refuses to delete '{}': not a code-graph class \
                 (must end with _CodeModule/_CodeClass/_CodeFunction/\
                 _CodeAPI/_CodeInteraction)",
                class
            ));
        }
    };
    if class.starts_with(&format!("{}_", legacy_prefix)) {
        return Some(format!(
            "use cleanup_legacy_codegraph_collections for '{}_*' classes",
            legacy_prefix
        ));
    }
    if active_canonical_prefixes.contains(prefix) {
        return Some(format!(
            "REFUSES to delete '{}': prefix '{}' is the ACTIVE canonical \
             code-graph collection of a registered project — deleting it \
             would destroy live data. (If this project was removed, drop \
             the project first, then re-run detection.)",
            class, prefix
        ));
    }
    None
}

/// Normalise a prefix / project name for case-insensitive structural
/// matching. Strips every non-alphanumeric and lowercases the result.
/// `"VibeCoded Orchestrator"`, `"VibeCodedOrchestrator"`,
/// `"vibecoded_orchestrator"`, `"VibeCoded_Orchestrator"`, and
/// `"Vibecodedorchestrator"` all normalise to the same thing.
fn normalise_prefix_for_match(s: &str) -> String {
    s.chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .flat_map(|c| c.to_lowercase())
        .collect()
}

#[derive(Debug, Deserialize)]
pub struct CleanupLegacyReq {
    /// Caller must echo every class name back from
    /// `list_legacy_codegraph_collections` to prevent accidental deletion
    /// of UNRELATED classes that happen to start with the legacy prefix
    /// after a Weaviate schema mutation between detection and delete.
    pub classes: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct CleanupLegacyReport {
    pub deleted: Vec<String>,
    pub failed: Vec<CleanupFailure>,
}

#[derive(Debug, Clone, Serialize)]
pub struct CleanupFailure {
    pub class: String,
    pub error: String,
}

/// EXPLICIT cleanup of `ClaudeOrchestrator_*` Weaviate classes. Caller MUST
/// pass every class name to delete; this command refuses to scan the
/// schema itself so the user can never have classes auto-deleted out from
/// under them.
///
/// Validation: each class name must:
///   1. Start with `<LEGACY_CODEGRAPH_PREFIX>_`.
///   2. End with one of the five canonical code-graph suffixes
///      (`CodeModule|CodeClass|CodeFunction|CodeAPI|CodeInteraction`).
/// Any class violating either condition is REJECTED with a `failed` entry
/// — never deleted. This stops a buggy / malicious caller from passing
/// `ClaudeOrchestrator_KnowledgeGraph` to the delete path (which would
/// destroy KG data, not code-graph data) or arbitrary `<X>_CodeFunction`
/// classes that don't belong to the legacy prefix.
#[command]
pub async fn cleanup_legacy_codegraph_collections(
    req: CleanupLegacyReq,
    db: State<'_, Db>,
) -> Result<CleanupLegacyReport, String> {
    let base = resolve_weaviate_url(&db);
    let client = vct_launcher_core::services::loopback_http::client_for(
        &base,
        std::time::Duration::from_secs(10),
    )?;

    let mut deleted: Vec<String> = Vec::new();
    let mut failed: Vec<CleanupFailure> = Vec::new();

    for class in req.classes.iter() {
        // Validate name structure before issuing the HTTP delete.
        let suffix = match class.strip_prefix(&format!("{}_", LEGACY_CODEGRAPH_PREFIX)) {
            Some(s) => s,
            None => {
                failed.push(CleanupFailure {
                    class: class.clone(),
                    error: format!(
                        "refuses to delete '{}': not prefixed by '{}_'",
                        class, LEGACY_CODEGRAPH_PREFIX
                    ),
                });
                continue;
            }
        };
        if !CODE_GRAPH_SUFFIXES.iter().any(|s| *s == suffix) {
            failed.push(CleanupFailure {
                class: class.clone(),
                error: format!(
                    "refuses to delete '{}': suffix '{}' is not a code-graph class",
                    class, suffix
                ),
            });
            continue;
        }

        let url = format!("{}/v1/schema/{}", &base, class);
        match client.delete(&url).send().await {
            Ok(resp) => {
                if resp.status().is_success() {
                    deleted.push(class.clone());
                } else {
                    let status = resp.status().as_u16();
                    let body = resp.text().await.unwrap_or_default();
                    failed.push(CleanupFailure {
                        class: class.clone(),
                        error: format!(
                            "weaviate returned {}: {}",
                            status,
                            body.chars().take(200).collect::<String>()
                        ),
                    });
                }
            }
            Err(e) => {
                failed.push(CleanupFailure {
                    class: class.clone(),
                    error: format!("http: {}", e),
                });
            }
        }
    }

    // v0.2.15 (0.4): post-delete verification. The Weaviate REST DELETE
    // returns 200 even when the class persists due to internal
    // schema-cache lag or a transient bug. Without verification the
    // wizard's "N class(es) deleted" toast lies. Re-query the schema
    // and move silently-surviving classes from `deleted` to `failed`.
    if !deleted.is_empty() {
        if let Ok(resp) = client.get(format!("{}/v1/schema", &base)).send().await {
            if let Ok(schema) = resp.json::<serde_json::Value>().await {
                let still_present: std::collections::HashSet<String> = schema
                    .get("classes")
                    .and_then(|c| c.as_array())
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|c| {
                                c.get("class").and_then(|v| v.as_str()).map(String::from)
                            })
                            .collect()
                    })
                    .unwrap_or_default();
                let (still_deleted, survivors): (Vec<_>, Vec<_>) = deleted
                    .into_iter()
                    .partition(|cls| !still_present.contains(cls));
                deleted = still_deleted;
                for cls in survivors {
                    failed.push(CleanupFailure {
                        class: cls,
                        error: "delete returned 200 but class still in schema \
                                (possible Weaviate cache lag — retry the cleanup)"
                            .to_string(),
                    });
                }
            }
        }
    }

    // v0.2.105 lazy-load counts: a deleted class's cached count must go
    // with it, or the views keep showing a number for a class that no
    // longer exists. Soft-fail — the delete already happened.
    if !deleted.is_empty() {
        if let Err(e) = db.collection_count_invalidate_many(&deleted) {
            tracing::warn!("[vct] cleanup_legacy_codegraph_collections: {}", e);
        }
    }

    let _ = db.audit(
        "codegraph_legacy_cleanup",
        None,
        None,
        &serde_json::json!({
            "deleted": deleted,
            "failed_count": failed.len(),
        }),
    );

    Ok(CleanupLegacyReport { deleted, failed })
}

// ─── v0.2.15 (0.4): orphan code-graph cleanup ────────────────────────────

#[derive(Debug, Deserialize)]
pub struct CleanupOrphanReq {
    /// Caller MUST echo every class name back from
    /// `list_legacy_codegraph_collections().orphan_groups[*].collections`
    /// to prevent accidental deletion of unrelated classes. The wizard
    /// presents per-group checkboxes; only the user-selected groups'
    /// class lists end up here.
    pub classes: Vec<String>,
}

/// Delete user-selected orphan code-graph classes. Same safety contract
/// as `cleanup_legacy_codegraph_collections`: caller passes every class
/// name explicitly, this command refuses to scan the schema itself.
/// Validation differs: accepts ANY prefix (since orphans by definition
/// have non-legacy prefixes), but still requires the suffix to be one
/// of the five canonical code-graph suffixes — guards against
/// accidentally deleting a KG or `_Development` class via this surface.
///
/// Post-delete verification mirrors the legacy cleanup (re-query schema
/// to catch silent-partial-fails).
#[command]
pub async fn cleanup_orphan_codegraph_collections(
    req: CleanupOrphanReq,
    db: State<'_, Db>,
) -> Result<CleanupLegacyReport, String> {
    let base = resolve_weaviate_url(&db);
    let client = vct_launcher_core::services::loopback_http::client_for(
        &base,
        std::time::Duration::from_secs(10),
    )?;

    let mut deleted: Vec<String> = Vec::new();
    let mut failed: Vec<CleanupFailure> = Vec::new();

    // v0.2.74 (B-B HARD GUARD): the set of ACTIVE canonical code-graph prefixes
    // (one per registered project, from launcher.db
    // `project_codegraph_bindings.collection_prefix`, falling back to
    // `canonical_class_prefix`). The DETECTION side already excludes a prefix
    // that matches an active canonical from `orphan_groups`, but this command
    // trusts `req.classes` from the caller — a stale caller, a schema change
    // between detect and delete, or a bug could pass a LIVE canonical class
    // (e.g. `VibeCodedOrchestrator_CodeFunction`, the 136GB collection). Deleting
    // that is catastrophic data loss. So we independently REFUSE any class whose
    // prefix EXACTLY matches an active canonical prefix — defense-in-depth at the
    // delete boundary, not by-convention on the detection side.
    // v0.2.75 (C-10): the set now includes BOTH the binding prefix AND the
    // current name-derived canonical per project (was binding-first only) —
    // after a rename the two can diverge and BOTH are reachable-by-a-reader,
    // so BOTH must be refused at the delete boundary. One home:
    // `protected_codegraph_prefixes` (shared with the detection side).
    let active_canonical_prefixes: std::collections::HashSet<String> = match db.list_projects() {
        Ok(rows) => {
            let pairs: Vec<(String, Option<String>)> = rows
                .into_iter()
                .map(|row| {
                    let binding_prefix = db
                        .get_project_codegraph_binding(&row.id)
                        .ok()
                        .flatten()
                        .map(|b| b.collection_prefix);
                    (row.name, binding_prefix)
                })
                .collect();
            protected_codegraph_prefixes(
                pairs
                    .iter()
                    .map(|(name, binding)| (name.as_str(), binding.as_deref())),
            )
        }
        // If we CANNOT enumerate projects, we cannot prove a class is NOT a live
        // canonical → refuse ALL deletes (fail-closed: never delete on
        // uncertainty about what's live).
        Err(e) => {
            for class in req.classes.iter() {
                failed.push(CleanupFailure {
                    class: class.clone(),
                    error: format!(
                        "refuses to delete '{}': cannot enumerate active projects \
                         to prove this is not a live canonical collection ({})",
                        class, e
                    ),
                });
            }
            return Ok(CleanupLegacyReport { deleted, failed });
        }
    };

    for class in req.classes.iter() {
        // Pure refusal decision (v0.2.74 B-B): not-a-code-graph-class, the
        // legacy prefix (separate audited surface), OR — the HARD GUARD — a
        // prefix that matches an ACTIVE canonical (never delete a live
        // per-project collection). All three land in `failed`, never deleted.
        if let Some(reason) = orphan_cleanup_refusal_reason(
            class,
            &active_canonical_prefixes,
            LEGACY_CODEGRAPH_PREFIX,
        ) {
            failed.push(CleanupFailure {
                class: class.clone(),
                error: reason,
            });
            continue;
        }

        let url = format!("{}/v1/schema/{}", &base, class);
        match client.delete(&url).send().await {
            Ok(resp) => {
                if resp.status().is_success() {
                    deleted.push(class.clone());
                } else {
                    let status = resp.status().as_u16();
                    let body = resp.text().await.unwrap_or_default();
                    failed.push(CleanupFailure {
                        class: class.clone(),
                        error: format!(
                            "weaviate returned {}: {}",
                            status,
                            body.chars().take(200).collect::<String>()
                        ),
                    });
                }
            }
            Err(e) => {
                failed.push(CleanupFailure {
                    class: class.clone(),
                    error: format!("http: {}", e),
                });
            }
        }
    }

    // Post-delete verification (same as legacy cleanup).
    if !deleted.is_empty() {
        if let Ok(resp) = client.get(format!("{}/v1/schema", &base)).send().await {
            if let Ok(schema) = resp.json::<serde_json::Value>().await {
                let still_present: std::collections::HashSet<String> = schema
                    .get("classes")
                    .and_then(|c| c.as_array())
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|c| {
                                c.get("class").and_then(|v| v.as_str()).map(String::from)
                            })
                            .collect()
                    })
                    .unwrap_or_default();
                let (still_deleted, survivors): (Vec<_>, Vec<_>) = deleted
                    .into_iter()
                    .partition(|cls| !still_present.contains(cls));
                deleted = still_deleted;
                for cls in survivors {
                    failed.push(CleanupFailure {
                        class: cls,
                        error: "delete returned 200 but class still in schema \
                                (possible Weaviate cache lag — retry the cleanup)"
                            .to_string(),
                    });
                }
            }
        }
    }

    // v0.2.105 lazy-load counts: drop the cached counts of everything the
    // verified delete removed (mirrors the legacy cleanup above).
    if !deleted.is_empty() {
        if let Err(e) = db.collection_count_invalidate_many(&deleted) {
            tracing::warn!("[vct] cleanup_orphan_codegraph_collections: {}", e);
        }
    }

    let _ = db.audit(
        "codegraph_orphan_cleanup",
        None,
        None,
        &serde_json::json!({
            "deleted": deleted,
            "failed_count": failed.len(),
        }),
    );

    Ok(CleanupLegacyReport { deleted, failed })
}

// ─── First-startup banner gate ───────────────────────────────────────────

const APP_STATE_KEY_LEGACY_NOTICE_DISMISSED: &str = "legacy_codegraph_notice_dismissed";

/// True when the user has dismissed the legacy-collections notification at
/// least once. UI checks this together with `list_legacy_codegraph_collections`
/// to suppress the banner on subsequent app starts.
#[command]
pub async fn get_legacy_codegraph_notice_dismissed(db: State<'_, Db>) -> Result<bool, String> {
    Ok(db
        .app_state_get_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED)
        .ok()
        .flatten()
        .unwrap_or(false))
}

/// Persist the user's dismissal so the launcher stops nagging.
#[command]
pub async fn set_legacy_codegraph_notice_dismissed(
    dismissed: bool,
    db: State<'_, Db>,
) -> Result<(), String> {
    db.app_state_set_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED, dismissed)?;
    Ok(())
}

// ─── W3 / v0.2.16 (2026-05-18): wizard UX hardening ──────────────────────
//
// Two complementary commands plus a shared status struct so the wizard
// can poll per-project rebuild progress and the user can force a
// re-detection from the Preferences page:
//
//   * `get_code_graph_build_status_for_projects` — batched read of
//     `code_graph_builds` for the wizard's poll loop. Replaces the
//     misleading "Started for N/N project(s)" UX that never advanced
//     after kickoff (plan 0.3).
//   * `force_recheck_legacy_codegraph` — flips the dismissed flag back
//     to `false`. Used by the new "Re-check for legacy collections"
//     button in Preferences (plan 0.9). The companion change in
//     `commands::codegraph::rebuild_code_graph` resets the same flag
//     automatically whenever the user re-analyzes a project (the most
//     common cause of new orphan generations appearing).

/// Per-project rebuild status surfaced to the wizard's poll loop.
///
/// `terminal` is a computed convenience flag — frontend just checks
/// `statuses.every(s => s.terminal)` to know when the loop can stop.
/// We compute it server-side so the lifecycle vocabulary stays
/// authoritative here even if the frontend gets ahead of a new status
/// value in a future release.
#[derive(Debug, Clone, Serialize)]
pub struct CodeGraphBuildStatusForProject {
    pub project_id: String,
    /// "pending" | "running" | "success" | "failed" | "skipped" | "missing".
    /// "missing" is synthesised when no `code_graph_builds` row exists
    /// for the project — the wizard handles this gracefully (the row
    /// is inserted by `rebuild_code_graph` so a missing row usually
    /// means the kickoff itself failed).
    pub status: String,
    /// Number of files analyzed so far. None when the row is missing.
    pub files_analyzed: Option<u32>,
    /// Last error message (only populated for `failed`).
    pub error_message: Option<String>,
    /// True when the lifecycle is no longer changing (success / failed /
    /// skipped / missing). The wizard stops polling once every row in
    /// the batch is terminal.
    pub terminal: bool,
}

/// True when the given lifecycle string is one the wizard treats as
/// "no further progress will come". Centralised here so the contract
/// stays in lock-step with `db::code_graph_builds::status`.
fn is_terminal_build_status(status: &str) -> bool {
    use crate::db::code_graph_builds::status as s;
    // `partial` (v0.2.73 C-11 / RT-3) IS terminal — inserts succeeded but
    // stale-row prune failed. Omitting it would make the wizard poll
    // forever on a build that has, in fact, finished.
    matches!(status, s::SUCCESS | s::PARTIAL | s::FAILED | s::SKIPPED)
}

/// Batched read of `code_graph_builds` for the wizard's poll loop.
///
/// Always returns one entry per requested project_id, in the same
/// order. If a row is missing for a given project, the entry's
/// `status` is `"missing"` and `terminal` is `true` (so the wizard's
/// "all done?" check still works even when a kickoff failed before
/// inserting the row).
///
/// Soft-fail per project: a DB hiccup on one project doesn't block
/// the others — the affected entry gets `status="failed"` with the
/// SQL error in `error_message`.
#[command]
pub async fn get_code_graph_build_status_for_projects(
    project_ids: Vec<String>,
    db: State<'_, Db>,
) -> Result<Vec<CodeGraphBuildStatusForProject>, String> {
    let mut out = Vec::with_capacity(project_ids.len());
    for pid in &project_ids {
        match db.get_code_graph_build(pid) {
            Ok(Some(row)) => {
                let terminal = is_terminal_build_status(&row.status);
                out.push(CodeGraphBuildStatusForProject {
                    project_id: row.project_id,
                    status: row.status,
                    files_analyzed: Some(row.files_analyzed),
                    error_message: row.error_message,
                    terminal,
                });
            }
            Ok(None) => {
                // No row at all. Treat as terminal so the poll loop
                // doesn't spin forever; the UI will render "no build
                // recorded" for this entry.
                out.push(CodeGraphBuildStatusForProject {
                    project_id: pid.clone(),
                    status: "missing".to_string(),
                    files_analyzed: None,
                    error_message: None,
                    terminal: true,
                });
            }
            Err(e) => {
                // Per-project soft-fail: log + surface as failed so
                // the wizard shows the error to the user instead of
                // hanging.
                tracing::warn!(
                    "[vct] get_code_graph_build_status_for_projects: \
                     db lookup failed for {}: {}",
                    pid,
                    e
                );
                out.push(CodeGraphBuildStatusForProject {
                    project_id: pid.clone(),
                    status: "failed".to_string(),
                    files_analyzed: None,
                    error_message: Some(e),
                    terminal: true,
                });
            }
        }
    }
    Ok(out)
}

/// Reset the legacy-collections-wizard dismissal flag so the next
/// launcher start re-fires the wizard. Backs the "Re-check for legacy
/// collections" button in Preferences (plan 0.9).
///
/// Distinct from `set_legacy_codegraph_notice_dismissed(false)` only
/// in intent — keeping the dedicated command name surfaces the
/// re-check semantics in the audit log so we can tell user-initiated
/// re-checks apart from the automatic reset triggered by
/// `rebuild_code_graph`.
#[command]
pub async fn force_recheck_legacy_codegraph(db: State<'_, Db>) -> Result<(), String> {
    db.app_state_set_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED, false)?;
    let _ = db.audit(
        "legacy_codegraph_wizard_force_recheck",
        None,
        None,
        &serde_json::json!({ "source": "preferences_button" }),
    );
    Ok(())
}

// ─── Internal helpers ────────────────────────────────────────────────────

// ─── PR-26 / Group E (v0.2.12 / 2026-05-16): shared KG picker ───────────
//
// Surfaces ALL orchestrator-shaped KG classes detected on Weaviate so the
// launcher's IdentityTab can present a partial-match picker. The detection
// itself mirrors `hub::cli_api::detect_orchestrator_kg_collections`
// byte-for-byte at the algorithm level (probe `/v1/schema`, keep classes
// whose properties include the four marker fields `title text` +
// `node_type text` + `tags text[]` + `typed_links object[]`). It is
// re-implemented here rather than re-exported because the cli_api helper
// is private and lifting it to `pub(crate)` would touch a file outside
// this PR's allowlist. Drift is monitored by the unit test
// `detects_orchestrator_shaped_classes_only`.
//
// Persistence: the picked name lands in the global app_state row
// `shared_kg.collection_name`. That key is the Priority-1 source
// consulted by `project_env_settings::populate`, so every project's
// `SHARED_KG_COLLECTION` env value picks up the new canonical on its
// next env-surface refresh (idempotent — value-identical writes are
// ~50 ms no-ops via the deep-merge env writer).
//
// Soft-fail: the picker is purely informational. If Weaviate is
// unreachable the command returns Ok(empty Vec) and the IdentityTab
// hides the picker button (no toast, no error).

const ORCHESTRATOR_KG_PICKER_MARKERS: &[&str] = &["title", "node_type", "tags", "typed_links"];

/// Marker name to expected Weaviate dataType[0] for the orchestrator-
/// shape check. Mirrors the closure in `hub::cli_api`.
fn marker_datatype_matches(marker: &str, dt: &str) -> bool {
    match marker {
        "title" | "node_type" => dt == "text",
        "tags" => dt == "text[]",
        "typed_links" => dt == "object[]",
        _ => false,
    }
}

/// Parse a Weaviate `/v1/schema` JSON body and return the names of
/// classes that have ALL orchestrator-shape marker properties. Sorted.
fn extract_orchestrator_shaped_classes(schema: &serde_json::Value) -> Vec<String> {
    let classes = match schema.get("classes").and_then(|c| c.as_array()) {
        Some(arr) => arr,
        None => return Vec::new(),
    };
    let mut out = Vec::new();
    for cls in classes {
        let name = match cls.get("class").and_then(|v| v.as_str()) {
            Some(s) if !s.is_empty() => s,
            _ => continue,
        };
        let props = match cls.get("properties").and_then(|p| p.as_array()) {
            Some(a) => a,
            None => continue,
        };
        let mut by_name: std::collections::HashMap<&str, &str> = std::collections::HashMap::new();
        for p in props {
            let pn = p.get("name").and_then(|v| v.as_str()).unwrap_or("");
            let dt = p
                .get("dataType")
                .and_then(|v| v.as_array())
                .and_then(|a| a.first())
                .and_then(|v| v.as_str())
                .unwrap_or("");
            if !pn.is_empty() {
                by_name.insert(pn, dt);
            }
        }
        let has_all = ORCHESTRATOR_KG_PICKER_MARKERS.iter().all(|m| {
            let dt = by_name.get(*m).copied().unwrap_or("");
            marker_datatype_matches(m, dt)
        });
        if has_all {
            out.push(name.to_string());
        }
    }
    out.sort();
    out
}

/// List every orchestrator-shaped KG class currently in Weaviate. Soft-fails
/// to an empty vec on any transport / parse failure — the IdentityTab
/// hides its picker button on empty.
#[command]
pub async fn list_orchestrator_kg_collections(db: State<'_, Db>) -> Result<Vec<String>, String> {
    let base = resolve_weaviate_url(&db);
    let client = match vct_launcher_core::services::loopback_http::client_for(
        &base,
        std::time::Duration::from_secs(10),
    ) {
        Ok(c) => c,
        Err(e) => {
            tracing::warn!("[vct] list_orchestrator_kg_collections http client: {}", e);
            return Ok(Vec::new());
        }
    };
    let resp = match client.get(format!("{}/v1/schema", base)).send().await {
        Ok(r) => r,
        Err(e) => {
            tracing::warn!("[vct] list_orchestrator_kg_collections schema fetch: {}", e);
            return Ok(Vec::new());
        }
    };
    if !resp.status().is_success() {
        tracing::info!(
            "[vct] list_orchestrator_kg_collections: schema HTTP {}",
            resp.status().as_u16()
        );
        return Ok(Vec::new());
    }
    let schema: serde_json::Value = match resp.json().await {
        Ok(v) => v,
        Err(e) => {
            tracing::warn!("[vct] list_orchestrator_kg_collections parse: {}", e);
            return Ok(Vec::new());
        }
    };
    Ok(extract_orchestrator_shaped_classes(&schema))
}

/// v0.2.105: the Identity tab's "this project's primary KG is the SHARED
/// collection" reading. Field-for-field the reply of
/// `python -m vco_lib.kg_primary_shared status` (mirrored by
/// `launcher/src/lib/project-state/kg-primary-shared.ts::KgPrimarySharedStatus`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct KgPrimarySharedStatus {
    /// The project's primary binding names the shared collection.
    pub bound_to_shared: bool,
    /// The bound class (empty when not bound to the shared one).
    pub bound: String,
    /// The name-derived class the repair re-points to.
    pub expected: String,
    /// The name-derived class IS the shared one — no one-click repair.
    pub expected_is_shared: bool,
}

/// Pure: the bridge's `ok: true` reply → [`KgPrimarySharedStatus`]. A reply
/// missing a field is an `Err` (never a silent "not bound").
pub fn parse_kg_primary_shared_reply(
    reply: &serde_json::Value,
) -> Result<KgPrimarySharedStatus, String> {
    serde_json::from_value(reply.clone())
        .map_err(|e| format!("kg primary status: unexpected reply ({}): {}", e, reply))
}

/// v0.2.105: does this project use the SHARED KG collection as its primary?
/// Detection is the Python SSOT (`vco_lib.kg_primary_shared`, also the
/// doctor's probe and the `kg_primary_bound_to_shared` clear probe), reached
/// through the bridge — nothing re-derives the rule here. The repair is the
/// existing `update_project_identity` with `kg_collection = expected`.
#[command]
pub async fn get_kg_primary_shared_status(
    project_id: String,
    db: State<'_, Db>,
) -> Result<KgPrimarySharedStatus, String> {
    let root = crate::services::vco_lib_bridge::resolve_orchestrator_root(db.inner()).ok_or_else(
        || {
            "the orchestrator clone could not be located, so the KG binding check \
             (vco_lib.kg_primary_shared) cannot run — check the install"
                .to_string()
        },
    )?;
    tokio::task::spawn_blocking(move || {
        let reply =
            crate::services::vco_lib_bridge::kg_primary_shared_status(&root, &project_id, None)?;
        parse_kg_primary_shared_reply(&reply)
    })
    .await
    .map_err(|e| format!("kg primary status task join failed: {}", e))?
}

/// The writers' verdict for one proposed PRIMARY class name.
#[derive(Debug, PartialEq, Eq)]
pub enum SharedPrimaryCheck {
    /// The name is not the shared collection for this project: write it.
    Allowed,
    /// The name IS the shared collection for this (non-root) project: refuse.
    Refused(String),
    /// The check could not run (no clone, a broken Python): write it and say
    /// so — a check that cannot look never blocks a user's own edit.
    Unchecked(String),
}

/// Pure: the bridge's `--candidate` reply (or its error) → the verdict.
pub fn shared_primary_verdict(
    candidate: &str,
    reply: Result<serde_json::Value, String>,
) -> SharedPrimaryCheck {
    match reply {
        Ok(v) => match v
            .get("candidate_is_shared")
            .and_then(serde_json::Value::as_bool)
        {
            Some(true) => SharedPrimaryCheck::Refused(format!(
                "'{}' is the SHARED KG collection every project reads; a project's own \
                 primary KG must be a collection of its own (only the orchestrator root \
                 uses the shared one for both roles)",
                candidate
            )),
            Some(false) => SharedPrimaryCheck::Allowed,
            None => SharedPrimaryCheck::Unchecked(format!(
                "shared-KG check gave no verdict for '{}': {}",
                candidate, v
            )),
        },
        Err(e) => SharedPrimaryCheck::Unchecked(format!(
            "shared-KG check could not run for '{}': {}",
            candidate, e
        )),
    }
}

/// v0.2.105: may `candidate` become `project_id`'s PRIMARY KG binding? The
/// Identity tab's KG field, the KG tab's picker and re-detect-from-disk ask
/// this before writing, so no launcher path can bind a project to the shared
/// collection (the rule is the Python SSOT, `vco_lib.kg_primary_shared`).
pub fn check_shared_primary(db: &Db, project_id: &str, candidate: &str) -> SharedPrimaryCheck {
    let Some(root) = crate::services::vco_lib_bridge::resolve_orchestrator_root(db) else {
        return SharedPrimaryCheck::Unchecked(
            "shared-KG check skipped: the orchestrator clone could not be located".into(),
        );
    };
    shared_primary_verdict(
        candidate,
        crate::services::vco_lib_bridge::kg_primary_shared_status(
            &root,
            project_id,
            Some(candidate),
        ),
    )
}

/// Free-function core of `set_shared_kg_collection_name` — validation +
/// `app_state` write + audit + machine-global env re-projection.
/// Testable without a Tauri runtime; the `#[command]` wrapper routes it
/// through the blocking pool (F3 pattern).
///
/// v0.2.72 R1 (F5 residual): the override this writes changes EVERY
/// project's resolved SHARED_KG_COLLECTION — it is Priority 1 in all
/// three resolvers (`populate()` here in the launcher, the hub's
/// `config_api.rs`, and the canonical Python projection
/// `vco_lib/config_projection.py`; see the MUST-MATCH note on
/// `APP_STATE_KEY_SHARED_KG_NAME`'s Python mirror). A single-project
/// refresh would leave every peer's `.claude/settings.json` stale, so we
/// refresh ALL projects — the settings watcher's diff-guard then fires
/// the guarded MCP reload wherever the hashed SHARED_KG_COLLECTION value
/// actually moved.
///
/// Soft-fail contract: the app_state write is the authoritative
/// operation; a projection hiccup is folded into the returned report
/// (and logged), never rolled back and never surfaced as `Err`.
pub fn set_shared_kg_collection_name_with_db(
    db: &Db,
    name: &str,
) -> Result<crate::commands::projects_v2::RefreshAllProjectsEnvResult, String> {
    let trimmed = name.trim();
    if trimmed.is_empty() {
        return Err("shared KG name cannot be empty".into());
    }
    if trimmed.len() > 100 {
        return Err(format!(
            "shared KG name too long ({} chars; max 100)",
            trimmed.len()
        ));
    }
    if !is_valid_collection_name(trimmed) {
        return Err(format!(
            "shared KG name '{}' contains invalid characters \
             (allowed: A-Z a-z 0-9 _; must start with a letter)",
            trimmed
        ));
    }
    if !trimmed.ends_with("_KnowledgeGraph") {
        return Err(format!(
            "shared KG name '{}' must end with _KnowledgeGraph",
            trimmed
        ));
    }
    db.app_state_set(
        crate::commands::project_env_settings::APP_STATE_KEY_SHARED_KG_NAME,
        trimmed,
    )?;
    db.audit(
        "shared_kg_collection_name_set",
        None,
        None,
        &serde_json::json!({ "new_value": trimmed }),
    )
    .ok();
    let report = crate::commands::projects_v2::refresh_all_projects_env_with_db(db);
    for w in &report.global_warnings {
        tracing::warn!("[vct] warning: shared-KG name override refresh-all: {}", w);
    }
    for (proj_name, err) in &report.failed {
        tracing::warn!(
            "[vct] warning: shared-KG name override env refresh failed \
             for {}: {}",
            proj_name,
            err
        );
    }
    Ok(report)
}

/// Persist the user's pick from the SharedKgPicker as the canonical
/// shared KG class name (`app_state[shared_kg.collection_name]`).
///
/// Validation:
///   * `name` non-empty, length <= 100.
///   * Matches Weaviate class-name shape (letter-prefix, [A-Za-z0-9_]+).
///   * Ends with `_KnowledgeGraph` — the launcher's env writers + every
///     consumer in the codebase assume the shared KG suffix is this
///     literal string. Refusing other suffixes prevents users from
///     accidentally pointing the shared-KG knob at a code-graph or
///     development class.
///
/// Audit-logged via `db.audit("shared_kg_collection_name_set", ...)`.
///
/// F3 (v0.2.72): the write's post-projection is machine-global (R1:
/// refresh ALL projects, N serial Python subprocesses) — the sync core
/// runs on the blocking pool.
#[command]
pub async fn set_shared_kg_collection_name(
    name: String,
    app: tauri::AppHandle,
) -> Result<(), String> {
    crate::commands::blocking::run_with_db_on_blocking_pool(
        app,
        "set_shared_kg_collection_name",
        move |db| set_shared_kg_collection_name_with_db(db, &name).map(|_| ()),
    )
    .await?
}

/// The machine row (`service_endpoints::machine_weaviate_url`, v0.2.97) —
/// this was a private copy that never saw an adopted external Weaviate. No
/// endpoint env var is read (the launcher is machine-scoped).
fn resolve_weaviate_url(db: &Db) -> String {
    vct_launcher_core::services::service_endpoints::machine_weaviate_url(db)
}

// `fetch_class_count` (the per-file live Aggregate copy) was removed in
// v0.2.105: the one live-fetch implementation lives in
// `vct_launcher_core::weaviate_counts`. The wizard below uses
// `weaviate_counts::count_and_cache`, which also refreshes the launcher.db
// count cache as a side effect — the wizard is an explicit user action, so
// counting its classes live is allowed even for collections outside any
// project's scope (the per-render listing surfaces are the ones that must
// not).

/// Collection name allowed alphabet, matching Weaviate's class-name rules:
/// must start with a letter; rest is [A-Za-z0-9_]. We do NOT enforce
/// PascalCase here because users may have legitimately set lowercase names
/// pre-0.2.11. The launcher's `sanitize_kg_collection` produces PascalCase
/// but consumers tolerate other casings.
fn is_valid_collection_name(name: &str) -> bool {
    let mut chars = name.chars();
    let first = match chars.next() {
        Some(c) => c,
        None => return false,
    };
    if !first.is_ascii_alphabetic() {
        return false;
    }
    for c in chars {
        if !c.is_ascii_alphanumeric() && c != '_' {
            return false;
        }
    }
    true
}

/// Read the on-disk env files for a project and return their merged KV
/// map. Priority for user projects: `.vscode/settings.json::claude-code.env`
/// then `.claude/settings.json::env` (vscode wins on duplicates). For the
/// orchestrator root only `.claude/settings.json::env` is consulted.
///
/// The files are read by the ONE JSONC reader through the Python bridge
/// (`vco_lib_bridge::read_settings_env_blocks`, v0.2.97): both are JSONC in
/// the field — VS Code's own format, and a settings.json Claude Code accepts
/// with comments — and the strict serde parse this used to do turned such a
/// file into a "parse" warning and no values at all.
///
/// Soft-fail throughout: a file that cannot be read pushes a `parse <path>:`
/// warning, a bridge failure pushes one warning, and the (partial) map is
/// returned. A missing file is silent (the common case for a fresh project).
fn read_on_disk_env(
    root: Option<&Path>,
    folder: &Path,
    is_root: bool,
    warnings: &mut Vec<String>,
) -> std::collections::HashMap<String, String> {
    use crate::services::vco_lib_bridge::{env_block_of, read_settings_env_blocks};

    let mut out = std::collections::HashMap::new();
    let blocks = match read_settings_env_blocks(root, &[folder]) {
        Ok(b) => b,
        Err(e) => {
            warnings.push(format!("read env settings of {}: {}", folder.display(), e));
            return out;
        }
    };
    // `.claude/settings.json::env` first; `.vscode` (user projects only) wins.
    let surfaces: &[(&str, &str)] = if is_root {
        &[("claude_settings_json", ".claude/settings.json")]
    } else {
        &[
            ("claude_settings_json", ".claude/settings.json"),
            ("vscode_settings_json", ".vscode/settings.json"),
        ]
    };
    for (surface, rel) in surfaces {
        match env_block_of(&blocks, folder, surface) {
            Ok(Some(env_obj)) => {
                for (k, v) in env_obj {
                    if let Some(s) = v.as_str() {
                        out.insert(k, s.to_string());
                    }
                }
            }
            Ok(None) => {}
            Err(e) => warnings.push(format!("parse {}: {}", folder.join(rel).display(), e)),
        }
    }
    out
}

/// Pull `name` from `<folder>/vct-module.json`. Empty/missing → None.
fn read_vct_module_name(folder: &Path) -> Option<String> {
    let path = folder.join("vct-module.json");
    let raw = std::fs::read_to_string(&path).ok()?;
    let v: serde_json::Value = serde_json::from_str(&raw).ok()?;
    v.get("name")
        .and_then(|x| x.as_str())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
}

/// Pull `version` from `<folder>/vct-module.json`. None on any failure;
/// silent because the orchestrator-root detection is best-effort.
fn read_vct_module_version(folder: &Path) -> Option<String> {
    let path = folder.join("vct-module.json");
    let raw = std::fs::read_to_string(&path).ok()?;
    let v: serde_json::Value = serde_json::from_str(&raw).ok()?;
    v.get("version")
        .and_then(|x| x.as_str())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
}

// Suppress unused-warning when the platform layer doesn't pull
// `find_local_repo_root` / `project_env_settings::populate` transitively. These are kept in the import block because they document
// the implicit contract this file participates in (see the comment above
// `update_project_identity` re: env-surface plumbing).
#[allow(dead_code)]
fn _doc_imports() {
    let _: fn() -> Result<PathBuf, String> = find_local_repo_root;
    let _ = project_env_settings::populate;
}

// ─── Tests ───────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    /// v0.2.106 (field report: 21 projects offered a Re-analyze, 20 already
    /// populated): only a project whose CURRENT prefix holds no code-graph
    /// data is offered one; a legacy-prefix project never is.
    #[test]
    fn reanalysis_is_offered_only_where_the_current_prefix_has_no_data() {
        let ids = vec![
            ("p1".to_string(), "Alpha".to_string(), "Alpha".to_string()),
            ("p2".to_string(), "Beta".to_string(), "Beta".to_string()),
            (
                "p3".to_string(),
                "Old".to_string(),
                LEGACY_CODEGRAPH_PREFIX.to_string(),
            ),
        ];
        let with_data: std::collections::HashSet<String> =
            ["Alpha".to_string(), LEGACY_CODEGRAPH_PREFIX.to_string()]
                .into_iter()
                .collect();
        let offered = projects_needing_reanalysis(&ids, &with_data);
        let names: Vec<&str> = offered.iter().map(|p| p.name.as_str()).collect();
        assert_eq!(
            names,
            vec!["Beta"],
            "Alpha has data; Old uses the legacy prefix"
        );

        let none = std::collections::HashSet::new();
        let offered = projects_needing_reanalysis(&ids, &none);
        assert_eq!(
            offered.len(),
            2,
            "with no data anywhere both non-legacy projects need it"
        );
    }

    /// v0.2.105: the bridge reply maps field-for-field; a reply missing a
    /// field is an error, never a silent "not bound".
    #[test]
    fn kg_primary_shared_reply_parses_and_refuses_a_partial_reply() {
        let reply = serde_json::json!({
            "ok": true, "bound_to_shared": true,
            "bound": "VibeCodedOrchestrator_KnowledgeGraph",
            "expected": "MyApp_KnowledgeGraph", "expected_is_shared": false,
        });
        assert_eq!(
            parse_kg_primary_shared_reply(&reply).unwrap(),
            KgPrimarySharedStatus {
                bound_to_shared: true,
                bound: "VibeCodedOrchestrator_KnowledgeGraph".into(),
                expected: "MyApp_KnowledgeGraph".into(),
                expected_is_shared: false,
            }
        );
        let partial = serde_json::json!({"ok": true, "bound_to_shared": true});
        assert!(parse_kg_primary_shared_reply(&partial).is_err());
    }

    /// v0.2.105: the writers' pre-write check — refuse the shared class,
    /// allow any other, and never block when the check could not look.
    #[test]
    fn shared_primary_verdict_refuses_allows_and_never_blocks_on_unknown() {
        let shared = serde_json::json!({"ok": true, "candidate_is_shared": true});
        let own = serde_json::json!({"ok": true, "candidate_is_shared": false});
        assert!(matches!(
            shared_primary_verdict("VibeCodedOrchestrator_KnowledgeGraph", Ok(shared)),
            SharedPrimaryCheck::Refused(m) if m.contains("SHARED KG collection")
        ));
        assert_eq!(
            shared_primary_verdict("MyApp_KnowledgeGraph", Ok(own)),
            SharedPrimaryCheck::Allowed
        );
        assert!(matches!(
            shared_primary_verdict("X", Err("launcher.db could not be read".into())),
            SharedPrimaryCheck::Unchecked(_)
        ));
        assert!(matches!(
            shared_primary_verdict("X", Ok(serde_json::json!({"ok": true}))),
            SharedPrimaryCheck::Unchecked(_)
        ));
    }

    #[test]
    fn orchestrator_root_detected_by_slug() {
        assert!(is_orchestrator_root_row("orchestrator-root", "base"));
        assert!(is_orchestrator_root_row("orchestrator-root", "mao"));
    }

    #[test]
    fn orchestrator_root_detected_by_host() {
        assert!(is_orchestrator_root_row(
            "some-other-slug",
            "orchestrator_root"
        ));
    }

    #[test]
    fn ordinary_project_not_detected_as_root() {
        assert!(!is_orchestrator_root_row("my-app", "base"));
        assert!(!is_orchestrator_root_row("orchestrator", "mao"));
    }

    #[test]
    fn validates_collection_names() {
        assert!(is_valid_collection_name("MyProject_KnowledgeGraph"));
        assert!(is_valid_collection_name("a"));
        assert!(is_valid_collection_name("VCO_dev_KnowledgeGraph"));
    }

    #[test]
    fn rejects_invalid_collection_names() {
        assert!(!is_valid_collection_name(""));
        assert!(!is_valid_collection_name("_StartsWithUnderscore"));
        assert!(!is_valid_collection_name("3StartsWithDigit"));
        assert!(!is_valid_collection_name("has-dash"));
        assert!(!is_valid_collection_name("has space"));
        assert!(!is_valid_collection_name("has/slash"));
    }

    #[test]
    fn read_on_disk_env_returns_empty_for_missing_files() {
        let tmp = tempfile::tempdir().expect("mkdir tmp");
        let mut warnings = Vec::new();
        let env = read_on_disk_env(None, tmp.path(), false, &mut warnings);
        assert!(env.is_empty());
        assert!(warnings.is_empty());
    }

    #[test]
    fn read_on_disk_env_reads_vscode_settings_for_user_projects() {
        let tmp = tempfile::tempdir().expect("mkdir tmp");
        std::fs::create_dir_all(tmp.path().join(".vscode")).unwrap();
        let p = tmp.path().join(".vscode").join("settings.json");
        std::fs::write(
            &p,
            r#"{ "claude-code.env": { "KG_COLLECTION": "MyKG", "PROJECT_NAME": "Demo" } }"#,
        )
        .unwrap();
        let mut warnings = Vec::new();
        let env = read_on_disk_env(None, tmp.path(), false, &mut warnings);
        assert_eq!(env.get("KG_COLLECTION"), Some(&"MyKG".to_string()));
        assert_eq!(env.get("PROJECT_NAME"), Some(&"Demo".to_string()));
        assert!(warnings.is_empty());
    }

    #[test]
    fn read_on_disk_env_skips_vscode_for_orchestrator_root() {
        let tmp = tempfile::tempdir().expect("mkdir tmp");
        std::fs::create_dir_all(tmp.path().join(".vscode")).unwrap();
        std::fs::create_dir_all(tmp.path().join(".claude")).unwrap();
        std::fs::write(
            tmp.path().join(".vscode").join("settings.json"),
            r#"{ "claude-code.env": { "KG_COLLECTION": "VSC" } }"#,
        )
        .unwrap();
        std::fs::write(
            tmp.path().join(".claude").join("settings.json"),
            r#"{ "env": { "KG_COLLECTION": "CLAUDE" } }"#,
        )
        .unwrap();
        let mut warnings = Vec::new();
        let env = read_on_disk_env(None, tmp.path(), /* is_root */ true, &mut warnings);
        // Root must consume `.claude/settings.json` only.
        assert_eq!(env.get("KG_COLLECTION"), Some(&"CLAUDE".to_string()));
        assert!(warnings.is_empty());
    }

    #[test]
    fn read_on_disk_env_vscode_wins_for_user_project_duplicates() {
        let tmp = tempfile::tempdir().expect("mkdir tmp");
        std::fs::create_dir_all(tmp.path().join(".vscode")).unwrap();
        std::fs::create_dir_all(tmp.path().join(".claude")).unwrap();
        std::fs::write(
            tmp.path().join(".claude").join("settings.json"),
            r#"{ "env": { "KG_COLLECTION": "FROM_CLAUDE" } }"#,
        )
        .unwrap();
        std::fs::write(
            tmp.path().join(".vscode").join("settings.json"),
            r#"{ "claude-code.env": { "KG_COLLECTION": "FROM_VSCODE" } }"#,
        )
        .unwrap();
        let mut warnings = Vec::new();
        let env = read_on_disk_env(None, tmp.path(), /* is_root */ false, &mut warnings);
        // VS Code value wins.
        assert_eq!(env.get("KG_COLLECTION"), Some(&"FROM_VSCODE".to_string()));
    }

    #[test]
    fn read_on_disk_env_records_parse_warning() {
        let tmp = tempfile::tempdir().expect("mkdir tmp");
        std::fs::create_dir_all(tmp.path().join(".claude")).unwrap();
        std::fs::write(
            tmp.path().join(".claude").join("settings.json"),
            "{ not valid json",
        )
        .unwrap();
        let mut warnings = Vec::new();
        let env = read_on_disk_env(None, tmp.path(), false, &mut warnings);
        assert!(env.is_empty());
        assert_eq!(warnings.len(), 1);
        assert!(warnings[0].starts_with("parse "));
    }

    /// v0.2.97: both surfaces are JSONC in the field (VS Code's own format;
    /// a settings.json Claude Code accepts with comments). RED before: the
    /// strict serde parse turned each into a `parse` warning and no values.
    #[test]
    fn read_on_disk_env_reads_jsonc_surfaces() {
        let tmp = tempfile::tempdir().expect("mkdir tmp");
        std::fs::create_dir_all(tmp.path().join(".claude")).unwrap();
        std::fs::create_dir_all(tmp.path().join(".vscode")).unwrap();
        std::fs::write(
            tmp.path().join(".claude").join("settings.json"),
            "// team settings\n{ \"env\": { \"CODE_GRAPH_PROJECT\": \"Cg\", }, }\n",
        )
        .unwrap();
        std::fs::write(
            tmp.path().join(".vscode").join("settings.json"),
            "{\n  // editor\n  \"claude-code.env\": { \"KG_COLLECTION\": \"FromVscode\", },\n}\n",
        )
        .unwrap();
        let mut warnings = Vec::new();
        let env = read_on_disk_env(None, tmp.path(), false, &mut warnings);
        assert!(warnings.is_empty(), "{:?}", warnings);
        assert_eq!(env.get("KG_COLLECTION"), Some(&"FromVscode".to_string()));
        assert_eq!(env.get("CODE_GRAPH_PROJECT"), Some(&"Cg".to_string()));
    }

    #[test]
    fn read_vct_module_name_returns_some_when_present() {
        let tmp = tempfile::tempdir().expect("mkdir tmp");
        std::fs::write(
            tmp.path().join("vct-module.json"),
            r#"{ "name": "VibeCoded Orchestrator", "version": "0.2.11" }"#,
        )
        .unwrap();
        assert_eq!(
            read_vct_module_name(tmp.path()).as_deref(),
            Some("VibeCoded Orchestrator")
        );
        assert_eq!(
            read_vct_module_version(tmp.path()).as_deref(),
            Some("0.2.11")
        );
    }

    #[test]
    fn read_vct_module_name_returns_none_when_missing() {
        let tmp = tempfile::tempdir().expect("mkdir tmp");
        assert!(read_vct_module_name(tmp.path()).is_none());
        assert!(read_vct_module_version(tmp.path()).is_none());
    }

    // ─── PR-26 / Group E: shared KG picker schema-shape detection ─────

    fn make_class(name: &str, props: &[(&str, &str)]) -> serde_json::Value {
        serde_json::json!({
            "class": name,
            "properties": props.iter().map(|(n, dt)| serde_json::json!({
                "name": n,
                "dataType": [dt],
            })).collect::<Vec<_>>()
        })
    }

    fn orchestrator_shape_props() -> Vec<(&'static str, &'static str)> {
        vec![
            ("title", "text"),
            ("node_type", "text"),
            ("tags", "text[]"),
            ("typed_links", "object[]"),
        ]
    }

    #[test]
    fn detects_orchestrator_shaped_classes_only() {
        let schema = serde_json::json!({
            "classes": [
                make_class("FooBar_KnowledgeGraph", &orchestrator_shape_props()),
                make_class("Acme_KnowledgeGraph", &orchestrator_shape_props()),
                // Missing typed_links → must be filtered out.
                make_class("ExampleProj_KnowledgeGraph", &[
                    ("title", "text"),
                    ("node_type", "text"),
                    ("tags", "text[]"),
                ]),
                // Code-graph class shape — wrong markers entirely.
                make_class("FooBar_CodeFunction", &[
                    ("name", "text"),
                    ("body", "text"),
                ]),
                // tags has wrong dataType → filtered.
                make_class("WrongTagShape_KnowledgeGraph", &[
                    ("title", "text"),
                    ("node_type", "text"),
                    ("tags", "text"),
                    ("typed_links", "object[]"),
                ]),
            ]
        });
        let detected = extract_orchestrator_shaped_classes(&schema);
        // Sorted alphabetically.
        assert_eq!(
            detected,
            vec![
                "Acme_KnowledgeGraph".to_string(),
                "FooBar_KnowledgeGraph".to_string(),
            ]
        );
    }

    #[test]
    fn detects_empty_when_no_classes_key() {
        let schema = serde_json::json!({});
        assert!(extract_orchestrator_shaped_classes(&schema).is_empty());
    }

    #[test]
    fn detects_empty_when_classes_is_empty_array() {
        let schema = serde_json::json!({ "classes": [] });
        assert!(extract_orchestrator_shaped_classes(&schema).is_empty());
    }

    #[test]
    fn detects_skips_classes_with_no_name() {
        let schema = serde_json::json!({
            "classes": [
                {
                    "class": "",
                    "properties": [
                        { "name": "title", "dataType": ["text"] },
                        { "name": "node_type", "dataType": ["text"] },
                        { "name": "tags", "dataType": ["text[]"] },
                        { "name": "typed_links", "dataType": ["object[]"] },
                    ]
                },
                make_class("FooBar_KnowledgeGraph", &orchestrator_shape_props()),
            ]
        });
        assert_eq!(
            extract_orchestrator_shaped_classes(&schema),
            vec!["FooBar_KnowledgeGraph".to_string()]
        );
    }

    #[test]
    fn marker_datatype_check_is_strict() {
        assert!(marker_datatype_matches("title", "text"));
        assert!(marker_datatype_matches("node_type", "text"));
        assert!(marker_datatype_matches("tags", "text[]"));
        assert!(marker_datatype_matches("typed_links", "object[]"));
        // Wrong type for any marker → false.
        assert!(!marker_datatype_matches("title", "text[]"));
        assert!(!marker_datatype_matches("tags", "text"));
        assert!(!marker_datatype_matches("typed_links", "object"));
        // Unknown marker → always false (defensive).
        assert!(!marker_datatype_matches("unknown_marker", "text"));
    }

    // ─── PR-26 / Group E: set_shared_kg_collection_name validation ────
    //
    // Pure validation tests for the helper logic. The async Tauri command
    // itself is exercised end-to-end in
    // `tests/test_project_identity_kg_picker.py` (Python integration).

    fn validate_shared_kg_name(name: &str) -> Result<String, String> {
        let trimmed = name.trim();
        if trimmed.is_empty() {
            return Err("shared KG name cannot be empty".into());
        }
        if trimmed.len() > 100 {
            return Err(format!(
                "shared KG name too long ({} chars; max 100)",
                trimmed.len()
            ));
        }
        if !is_valid_collection_name(trimmed) {
            return Err(format!(
                "shared KG name '{}' contains invalid characters",
                trimmed
            ));
        }
        if !trimmed.ends_with("_KnowledgeGraph") {
            return Err(format!(
                "shared KG name '{}' must end with _KnowledgeGraph",
                trimmed
            ));
        }
        Ok(trimmed.to_string())
    }

    #[test]
    fn shared_kg_name_accepts_canonical_shapes() {
        // Canonical v0.2.23 B1 capital-C casing.
        assert!(validate_shared_kg_name("VibeCodedOrchestrator_KnowledgeGraph").is_ok());
        // Legacy v0.2.12–v0.2.22 lowercase-c casing.
        assert!(validate_shared_kg_name("VibecodedOrchestrator_KnowledgeGraph").is_ok());
        assert!(validate_shared_kg_name("FooBar_KnowledgeGraph").is_ok());
        assert!(validate_shared_kg_name("Acme_KnowledgeGraph").is_ok());
        assert!(validate_shared_kg_name("  FooBar_KnowledgeGraph  ").is_ok());
    }

    #[test]
    fn shared_kg_name_rejects_invalid_shapes() {
        assert!(validate_shared_kg_name("").is_err());
        assert!(validate_shared_kg_name("   ").is_err());
        assert!(validate_shared_kg_name("FooBar_CodeFunction").is_err()); // wrong suffix
        assert!(validate_shared_kg_name("FooBar").is_err()); // no suffix at all
        assert!(validate_shared_kg_name("_LeadingUnderscore_KnowledgeGraph").is_err());
        assert!(validate_shared_kg_name("3StartsWithDigit_KnowledgeGraph").is_err());
        assert!(validate_shared_kg_name("has-dash_KnowledgeGraph").is_err());
        let too_long = format!("{}_KnowledgeGraph", "F".repeat(95));
        assert!(validate_shared_kg_name(&too_long).is_err());
    }

    // ─── v0.2.72 R1 (F5 residual): setter refreshes ALL projects ──────

    /// `set_shared_kg_collection_name_with_db` writes the app_state
    /// override AND runs the machine-global env refresh (every project's
    /// SHARED_KG_COLLECTION derives from this Priority-1 key). Proof of
    /// the refresh: the returned report iterated the registered projects
    /// (missing-folder projects land in `skipped` — a value only the
    /// refresh-all path computes). Mirrors the F3/F5 pattern pinned by
    /// `app_state_cmd::app_state_set_refresh_report_covers_registered_projects`.
    #[test]
    fn shared_kg_name_set_persists_and_refreshes_all_projects() {
        let db = Db::open_in_memory().expect("in-memory db");
        db.insert_project(
            "p-r1",
            "R1Proj",
            "/nonexistent/r1-proj-folder",
            crate::db::models::ProjectHost::Base,
            "r1proj",
        )
        .expect("insert project");

        let report = set_shared_kg_collection_name_with_db(&db, "TeamWide_KnowledgeGraph")
            .expect("valid name must succeed");

        // Authoritative write landed (soft-fail refresh can never roll
        // it back).
        assert_eq!(
            db.app_state_get(crate::commands::project_env_settings::APP_STATE_KEY_SHARED_KG_NAME)
                .unwrap()
                .as_deref(),
            Some("TeamWide_KnowledgeGraph"),
        );
        // The machine-global refresh iterated every registered project.
        assert!(
            report.skipped.contains(&"R1Proj".to_string()),
            "refresh-all must have iterated the registered projects \
             (missing-folder project lands in `skipped`); got {:?}",
            report,
        );
    }

    /// Validation failure → NO write, NO refresh (the leave-alone case
    /// of the destructive-action decision).
    #[test]
    fn shared_kg_name_set_invalid_name_writes_nothing() {
        let db = Db::open_in_memory().expect("in-memory db");
        let err = set_shared_kg_collection_name_with_db(&db, "BadSuffix_Development")
            .expect_err("wrong suffix must be rejected");
        assert!(err.contains("_KnowledgeGraph"), "err was: {}", err);
        assert_eq!(
            db.app_state_get(crate::commands::project_env_settings::APP_STATE_KEY_SHARED_KG_NAME)
                .unwrap(),
            None,
            "a rejected name must not touch app_state",
        );
    }

    // ─── v0.2.15 (0.4): orphan-detection helpers ─────────────────────────

    #[test]
    fn split_codegraph_class_name_handles_each_suffix() {
        for suffix in &[
            "CodeModule",
            "CodeClass",
            "CodeFunction",
            "CodeAPI",
            "CodeInteraction",
        ] {
            let class = format!("MyProj_{}", suffix);
            let (prefix, got_suffix) = split_codegraph_class_name(&class)
                .unwrap_or_else(|| panic!("expected Some for {}", class));
            assert_eq!(prefix, "MyProj");
            assert_eq!(got_suffix, *suffix);
        }
    }

    #[test]
    fn split_codegraph_class_name_rejects_non_codegraph() {
        // KG class — not a code-graph suffix.
        assert!(split_codegraph_class_name("MyProj_KnowledgeGraph").is_none());
        // Development class.
        assert!(split_codegraph_class_name("MyProj_Development").is_none());
        // Bare name.
        assert!(split_codegraph_class_name("Foo").is_none());
        // Empty.
        assert!(split_codegraph_class_name("").is_none());
    }

    #[test]
    fn split_codegraph_class_name_preserves_underscored_prefix() {
        // An underscored-name project's class is "Foo_Bar_CodeFunction". The
        // splitter must return the FULL underscored prefix, not just
        // "Bar" (which would be the wrong split if we used find('_')).
        let (prefix, suffix) =
            split_codegraph_class_name("Foo_Bar_CodeFunction").expect("must split correctly");
        assert_eq!(prefix, "Foo_Bar");
        assert_eq!(suffix, "CodeFunction");
    }

    #[test]
    fn orphan_cleanup_refuses_active_canonical_prefix() {
        // v0.2.74 (B-B HARD GUARD): the delete boundary must REFUSE a class
        // whose prefix matches an active canonical — even if a stale/buggy
        // caller passes it — so a live per-project collection is never dropped.
        let mut active = std::collections::HashSet::new();
        active.insert("VibeCodedOrchestrator".to_string());
        active.insert("OtherProject".to_string());

        // The live 136GB collection → REFUSED.
        let r = orphan_cleanup_refusal_reason(
            "VibeCodedOrchestrator_CodeFunction",
            &active,
            "ClaudeOrchestrator",
        );
        assert!(r.is_some(), "must refuse a live canonical class");
        assert!(r.unwrap().contains("ACTIVE canonical"));

        // Another active project's collection → REFUSED.
        assert!(orphan_cleanup_refusal_reason(
            "OtherProject_CodeModule",
            &active,
            "ClaudeOrchestrator",
        )
        .is_some());

        // The 176MB DUPLICATE variant (differs from canonical) → ALLOWED.
        assert!(
            orphan_cleanup_refusal_reason(
                "Vibecoded_orchestrator_CodeFunction",
                &active,
                "ClaudeOrchestrator",
            )
            .is_none(),
            "a non-canonical orphan variant must be deletable"
        );

        // Not a code-graph class → REFUSED.
        assert!(orphan_cleanup_refusal_reason(
            "Vibecoded_orchestrator_KnowledgeGraph",
            &active,
            "ClaudeOrchestrator",
        )
        .is_some());

        // The legacy prefix → REFUSED (separate surface).
        let r = orphan_cleanup_refusal_reason(
            "ClaudeOrchestrator_CodeFunction",
            &active,
            "ClaudeOrchestrator",
        );
        assert!(r.is_some());
        assert!(r.unwrap().contains("cleanup_legacy_codegraph_collections"));
    }

    #[test]
    fn orphan_cleanup_underscored_canonical_matches_exactly() {
        // An underscored active canonical (e.g. a project literally named with
        // an underscore) must be matched by its FULL underscored prefix — the
        // split preserves underscores, so the guard's exact contains() works.
        let mut active = std::collections::HashSet::new();
        active.insert("Client_A_Private".to_string());
        // Live underscored canonical → REFUSED.
        assert!(orphan_cleanup_refusal_reason(
            "Client_A_Private_CodeFunction",
            &active,
            "ClaudeOrchestrator",
        )
        .is_some());
        // A DIFFERENT underscored variant (e.g. old-generation casing) → ALLOWED.
        assert!(orphan_cleanup_refusal_reason(
            "Client_a_private_CodeFunction",
            &active,
            "ClaudeOrchestrator",
        )
        .is_none());
    }

    // ─── v0.2.75 (C-10): never-flag-live-canonical guard ──────────────────

    /// The protected set covers BOTH sides of a rename-split: the binding
    /// prefix (OLD) and the current name-derived canonical (NEW). Either one
    /// is reachable by SOME reader, so neither may ever be listed/deleted.
    #[test]
    fn protected_prefixes_cover_binding_and_name_derived() {
        let set = protected_codegraph_prefixes(vec![
            // Rename-split project: binding still on the OLD prefix while
            // the name now derives the NEW one.
            ("NewName", Some("OldName")),
            // Ordinary project: binding == name-derived.
            ("Steady", Some("Steady")),
            // Never-analyzed project: no binding at all.
            ("Fresh", None),
        ]);
        assert!(set.contains("OldName"), "binding prefix must be protected");
        assert!(
            set.contains("NewName"),
            "name-derived prefix must be protected"
        );
        assert!(set.contains("Steady"));
        assert!(
            set.contains("Fresh"),
            "name-derived covers binding-less projects"
        );
        assert_eq!(set.len(), 4);
    }

    /// Delete boundary (B-B guard, extended by C-10): a class whose prefix
    /// matches the CURRENT NAME-derived canonical of a live project must be
    /// refused even when the binding row points elsewhere — the exact
    /// rename-then-rebuild scenario where the freshly-rebuilt NEW-prefix
    /// classes were deletable pre-fix.
    #[test]
    fn orphan_cleanup_refuses_name_derived_canonical_when_binding_diverges() {
        // Simulate the post-rename state: binding = "OldName" (not yet
        // rebuilt), projects.name = "NewName".
        let active = protected_codegraph_prefixes(vec![("NewName", Some("OldName"))]);

        // The rebuild's NEW-prefix class → REFUSED (was deletable pre-fix).
        let r =
            orphan_cleanup_refusal_reason("NewName_CodeFunction", &active, "ClaudeOrchestrator");
        assert!(r.is_some(), "name-derived canonical must be refused");
        assert!(r.unwrap().contains("ACTIVE canonical"));

        // The binding-side class → still REFUSED (pre-existing B-B).
        assert!(
            orphan_cleanup_refusal_reason("OldName_CodeModule", &active, "ClaudeOrchestrator",)
                .is_some()
        );

        // A genuinely unrelated prefix → ALLOWED (leave-alone case: the
        // guard must not swallow real orphans).
        assert!(orphan_cleanup_refusal_reason(
            "SinceDeletedProj_CodeFunction",
            &active,
            "ClaudeOrchestrator",
        )
        .is_none());
    }

    /// Detection side: `build_orphan_groups` must never surface a protected
    /// prefix as an (attributable, hence deletable) orphan group — even when
    /// the normalised-name match WOULD attribute it — and must still surface
    /// genuine orphan variants (act + leave-alone).
    #[test]
    fn build_orphan_groups_never_lists_protected_prefixes() {
        let entry = |class: &str| LegacyCodegraphCollection {
            class: class.to_string(),
            suffix: "CodeFunction".to_string(),
            object_count: 42,
        };
        let mut by_prefix: std::collections::BTreeMap<String, Vec<LegacyCodegraphCollection>> =
            std::collections::BTreeMap::new();
        // The rebuild's NEW name-derived classes (post-rename, binding still
        // on OldName): MUST be skipped.
        by_prefix.insert("NewName".to_string(), vec![entry("NewName_CodeFunction")]);
        // The binding-side classes: MUST be skipped too.
        by_prefix.insert("OldName".to_string(), vec![entry("OldName_CodeFunction")]);
        // A case-variant duplicate (the real orphan class): MUST be listed
        // and attributed to the project via the normalised-name match.
        by_prefix.insert("Newname".to_string(), vec![entry("Newname_CodeFunction")]);

        // Post-rename identity: resolved (binding-first) prefix = OldName.
        let identities = vec![(
            "pid-1".to_string(),
            "NewName".to_string(),
            "OldName".to_string(),
        )];
        let protected = protected_codegraph_prefixes(vec![("NewName", Some("OldName"))]);

        let groups = build_orphan_groups(by_prefix, &identities, &protected, false);
        let prefixes: Vec<&str> = groups.iter().map(|g| g.prefix.as_str()).collect();
        assert!(
            !prefixes.contains(&"NewName"),
            "name-derived canonical must never be listed: {:?}",
            prefixes
        );
        assert!(
            !prefixes.contains(&"OldName"),
            "binding prefix must never be listed: {:?}",
            prefixes
        );
        assert_eq!(
            prefixes,
            vec!["Newname"],
            "the genuine case-variant orphan must still surface"
        );
        assert_eq!(groups[0].matched_project_id, "pid-1");
        assert_eq!(groups[0].total_objects, 42);
    }

    #[test]
    fn normalise_prefix_for_match_collapses_case_and_separators() {
        // All five forms a single project might have accumulated across
        // VCO releases must normalise to the same string.
        let canonical = normalise_prefix_for_match("VibeCodedOrchestrator");
        assert_eq!(canonical, "vibecodedorchestrator");
        assert_eq!(
            normalise_prefix_for_match("VibeCoded Orchestrator"),
            canonical
        );
        assert_eq!(
            normalise_prefix_for_match("vibecoded_orchestrator"),
            canonical
        );
        assert_eq!(
            normalise_prefix_for_match("VibeCoded_Orchestrator"),
            canonical
        );
        assert_eq!(
            normalise_prefix_for_match("Vibecodedorchestrator"),
            canonical
        );
        assert_eq!(
            normalise_prefix_for_match("vibecoded-orchestrator"),
            canonical
        );
    }

    #[test]
    fn normalise_prefix_for_match_distinguishes_genuinely_different_names() {
        // Ensure normalisation doesn't collapse different projects together.
        assert_ne!(
            normalise_prefix_for_match("Camel_Case"),
            normalise_prefix_for_match("MyProject")
        );
        assert_ne!(
            normalise_prefix_for_match("VibeCodedOrchestrator"),
            normalise_prefix_for_match("ClaudeOrchestrator")
        );
        // Camel_Case and CamelCase normalise the same (the
        // underscore is informational only) — that's the intended
        // tolerance for project-rename matching.
        assert_eq!(
            normalise_prefix_for_match("Camel_Case"),
            normalise_prefix_for_match("CamelCase")
        );
    }

    #[test]
    fn normalise_prefix_for_match_handles_empty_and_unicode() {
        assert_eq!(normalise_prefix_for_match(""), "");
        // Non-ASCII chars get filtered out (no panics).
        assert_eq!(normalise_prefix_for_match("étude"), "tude");
        assert_eq!(normalise_prefix_for_match("___"), "");
        assert_eq!(normalise_prefix_for_match("123abc"), "123abc");
    }

    // ─── F-10 (v0.2.92, WP-6): Python<->Rust parity for
    // `normalise_prefix_for_match` ─────────────────────────────────────
    //
    // The Python SSOT (`vco_lib/project_identity.py::normalise_for_match`)
    // and this file's mirror both carried a "must match the other" comment
    // and neither carried a test (PLAN-v0292-REMAINING F-10 / O3 --
    // CLAUDE.md ranks an un-pinned cross-language mirror as class C, the
    // last resort, and REQUIRES a parity test locking it). The Python side
    // is pinned against the shared corpus by
    // `tests/test_v0292_data_safety_guards.py::NormaliseForMatchParityTests`;
    // this is the missing Rust-side reader that closes the other half of
    // the gap, so a one-sided edit to either implementation now fails on
    // BOTH sides instead of only one.
    //
    // Fixture path resolution copies `env_secrets_migrate.rs`'s
    // `load_secrets_fixture` shape: `CARGO_MANIFEST_DIR`
    // (= `launcher/src-tauri/`) walked up two parents to the repo root,
    // same as `tests/project_naming_parity.rs`. The bare
    // `env!("CARGO_MANIFEST_DIR")` below is compile-time-only path
    // resolution inside `#[cfg(test)]` code -- it never ships in the
    // release binary, unlike the production-code sites
    // `module_gui.rs::production_code_does_not_use_cargo_manifest_dir_for_path_resolution`
    // guards against.
    //
    // An unreadable/unparsable fixture is a hard test failure (`panic!`),
    // never a skip -- a skip would reintroduce the exact silence F-10
    // closes (WP-6 trap, PLAN-v0292-REMAINING-2026-09-02.md).

    #[derive(serde::Deserialize)]
    struct NormaliseForMatchFixture {
        vectors: Vec<(String, String)>,
    }

    fn load_normalise_for_match_fixture() -> NormaliseForMatchFixture {
        let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let repo_root = manifest_dir
            .parent()
            .and_then(|p| p.parent())
            .expect("CARGO_MANIFEST_DIR must have two parents (repo layout)");
        let fixture_path = repo_root
            .join("tests")
            .join("fixtures")
            .join("normalise_for_match_parity.json");
        let raw = std::fs::read_to_string(&fixture_path).unwrap_or_else(|e| {
            panic!(
                "read {}: {} -- shared with tests/test_v0292_data_safety_guards.py\
                 ::NormaliseForMatchParityTests",
                fixture_path.display(),
                e
            )
        });
        let fix: NormaliseForMatchFixture = serde_json::from_str(&raw)
            .unwrap_or_else(|e| panic!("parse {}: {}", fixture_path.display(), e));
        assert!(
            !fix.vectors.is_empty(),
            "Fixture {} has no vectors",
            fixture_path.display()
        );
        fix
    }

    #[test]
    fn normalise_prefix_for_match_matches_shared_fixture() {
        let fix = load_normalise_for_match_fixture();
        let mut failures: Vec<String> = Vec::new();
        for (input, expected) in &fix.vectors {
            let got = normalise_prefix_for_match(input);
            if &got != expected {
                failures.push(format!(
                    "normalise_prefix_for_match({:?}) = {:?}, fixture expects {:?}",
                    input, got, expected
                ));
            }
        }
        assert!(
            failures.is_empty(),
            "Rust mirror diverged from the shared parity corpus \
             (tests/fixtures/normalise_for_match_parity.json):\n{}",
            failures.join("\n")
        );
    }

    // ─── W3 / v0.2.16 (2026-05-18): wizard UX hardening ──────────────────
    //
    // Two surfaces:
    //   * `get_code_graph_build_status_for_projects` — batched lookup
    //     that maps `code_graph_builds` rows into the wizard's polling
    //     contract, synthesises a `missing` entry when no row exists,
    //     and computes `terminal` so the frontend stop-condition stays
    //     authoritative on the server.
    //   * `force_recheck_legacy_codegraph` — resets the dismissal flag
    //     so the next launcher start fires the wizard. Backs the
    //     Preferences "Re-check for legacy collections" button.

    use crate::db::code_graph_builds::status as build_status;
    use crate::db::models::ProjectHost;

    /// Platform-aware fake folder path. Tests only store this in the
    /// `folder_path` column for round-trip / uniqueness — they never
    /// touch disk — but `/tmp/x`-style paths are parsed ambiguously on
    /// Windows, so pick a host-appropriate fake. Mirrors the fixture
    /// in `db::code_graph_builds::tests`.
    fn w3_fixture_path(suffix: &str) -> String {
        if cfg!(windows) {
            format!(r"C:\tmp\{}", suffix)
        } else {
            format!("/tmp/{}", suffix)
        }
    }

    fn w3_fresh_db_with_project(label: &str) -> (Db, String) {
        let db = Db::open_in_memory().expect("in-memory db");
        let id = uuid::Uuid::new_v4().to_string();
        let slug = db.generate_unique_slug(label).unwrap();
        let folder = w3_fixture_path(label);
        db.insert_project(&id, label, &folder, ProjectHost::Base, &slug)
            .unwrap();
        (db, id)
    }

    #[test]
    fn is_terminal_build_status_recognises_terminal_states() {
        assert!(is_terminal_build_status(build_status::SUCCESS));
        assert!(is_terminal_build_status(build_status::PARTIAL));
        assert!(is_terminal_build_status(build_status::FAILED));
        assert!(is_terminal_build_status(build_status::SKIPPED));
    }

    #[test]
    fn is_terminal_build_status_treats_pending_and_running_as_non_terminal() {
        assert!(!is_terminal_build_status(build_status::PENDING));
        assert!(!is_terminal_build_status(build_status::RUNNING));
        // Unknown statuses must NOT be treated as terminal — better the
        // wizard polls one extra tick than gets stuck because a future
        // status string was added without updating this match.
        assert!(!is_terminal_build_status("queued"));
        assert!(!is_terminal_build_status(""));
    }

    /// Build the per-project status mapping the Tauri command exposes,
    /// without going through the `State<'_, Db>` wrapper. Mirrors what
    /// the command body does so the unit test stays focused on the
    /// mapping logic (Tauri's State wrapper has its own integration
    /// tests elsewhere). The shape returned MUST match
    /// `get_code_graph_build_status_for_projects` byte-for-byte.
    fn build_statuses_for_test(
        db: &Db,
        project_ids: &[String],
    ) -> Vec<CodeGraphBuildStatusForProject> {
        let mut out = Vec::with_capacity(project_ids.len());
        for pid in project_ids {
            match db.get_code_graph_build(pid) {
                Ok(Some(row)) => {
                    let terminal = is_terminal_build_status(&row.status);
                    out.push(CodeGraphBuildStatusForProject {
                        project_id: row.project_id,
                        status: row.status,
                        files_analyzed: Some(row.files_analyzed),
                        error_message: row.error_message,
                        terminal,
                    });
                }
                Ok(None) => out.push(CodeGraphBuildStatusForProject {
                    project_id: pid.clone(),
                    status: "missing".to_string(),
                    files_analyzed: None,
                    error_message: None,
                    terminal: true,
                }),
                Err(e) => out.push(CodeGraphBuildStatusForProject {
                    project_id: pid.clone(),
                    status: "failed".to_string(),
                    files_analyzed: None,
                    error_message: Some(e),
                    terminal: true,
                }),
            }
        }
        out
    }

    #[test]
    fn build_status_maps_success_row_with_files_analyzed() {
        let (db, pid) = w3_fresh_db_with_project("ProjA");
        db.upsert_code_graph_build(
            &pid,
            build_status::SUCCESS,
            Some(1000),
            Some(2500),
            Some(1500),
            42,
            None,
            false,
            None,
            None,
        )
        .unwrap();

        let got = build_statuses_for_test(&db, &[pid.clone()]);
        assert_eq!(got.len(), 1);
        assert_eq!(got[0].project_id, pid);
        assert_eq!(got[0].status, "success");
        assert_eq!(got[0].files_analyzed, Some(42));
        assert_eq!(got[0].error_message, None);
        assert!(got[0].terminal, "success must be terminal");
    }

    #[test]
    fn build_status_maps_running_row_as_non_terminal() {
        let (db, pid) = w3_fresh_db_with_project("ProjRun");
        db.upsert_code_graph_build(
            &pid,
            build_status::RUNNING,
            Some(1000),
            None,
            None,
            17,
            None,
            false,
            None,
            None,
        )
        .unwrap();

        let got = build_statuses_for_test(&db, &[pid.clone()]);
        assert_eq!(got[0].status, "running");
        assert_eq!(got[0].files_analyzed, Some(17));
        assert!(!got[0].terminal, "running must NOT be terminal");
    }

    #[test]
    fn build_status_synthesises_missing_for_unknown_project_id() {
        let db = Db::open_in_memory().expect("in-memory db");
        let got = build_statuses_for_test(&db, &["nonexistent".to_string()]);
        assert_eq!(got.len(), 1);
        assert_eq!(got[0].project_id, "nonexistent");
        assert_eq!(got[0].status, "missing");
        assert_eq!(got[0].files_analyzed, None);
        assert!(
            got[0].terminal,
            "missing rows must be terminal so the wizard's poll loop can stop"
        );
    }

    #[test]
    fn build_status_failed_row_carries_error_message() {
        let (db, pid) = w3_fresh_db_with_project("ProjErr");
        db.upsert_code_graph_build(
            &pid,
            build_status::FAILED,
            Some(1),
            Some(5),
            Some(4),
            3,
            None,
            false,
            Some("analyzer exit 4"),
            None,
        )
        .unwrap();

        let got = build_statuses_for_test(&db, &[pid.clone()]);
        assert_eq!(got[0].status, "failed");
        assert_eq!(got[0].files_analyzed, Some(3));
        assert_eq!(got[0].error_message.as_deref(), Some("analyzer exit 4"));
        assert!(got[0].terminal);
    }

    #[test]
    fn build_status_preserves_order_of_requested_ids() {
        let db = Db::open_in_memory().expect("in-memory db");
        // Seed three projects; assert the returned vec matches the
        // requested order even though the DB doesn't guarantee any
        // particular ordering.
        let mut ids = Vec::new();
        for (i, name) in ["Alpha", "Beta", "Gamma"].iter().enumerate() {
            let id = uuid::Uuid::new_v4().to_string();
            let slug = db.generate_unique_slug(name).unwrap();
            db.insert_project(
                &id,
                name,
                &w3_fixture_path(&format!("order-{}", i)),
                ProjectHost::Base,
                &slug,
            )
            .unwrap();
            db.upsert_code_graph_build(
                &id,
                build_status::PENDING,
                Some(0),
                None,
                None,
                0,
                None,
                false,
                None,
                None,
            )
            .unwrap();
            ids.push(id);
        }

        // Request reversed order — output must follow input order.
        let reversed: Vec<String> = ids.iter().rev().cloned().collect();
        let got = build_statuses_for_test(&db, &reversed);
        assert_eq!(got.len(), 3);
        for (i, expected_id) in reversed.iter().enumerate() {
            assert_eq!(&got[i].project_id, expected_id);
            assert_eq!(got[i].status, "pending");
        }
    }

    #[test]
    fn build_status_mixed_existing_and_missing_ids() {
        let (db, real_pid) = w3_fresh_db_with_project("Real");
        db.upsert_code_graph_build(
            &real_pid,
            build_status::SUCCESS,
            Some(1),
            Some(2),
            Some(1),
            5,
            None,
            false,
            None,
            None,
        )
        .unwrap();

        let ids = vec![real_pid.clone(), "ghost".to_string()];
        let got = build_statuses_for_test(&db, &ids);
        assert_eq!(got.len(), 2);
        assert_eq!(got[0].status, "success");
        assert_eq!(got[0].files_analyzed, Some(5));
        assert_eq!(got[1].status, "missing");
        assert!(got[1].terminal);
    }

    // ─── force_recheck_legacy_codegraph ─────────────────────────────────

    #[test]
    fn force_recheck_resets_dismissed_flag() {
        let db = Db::open_in_memory().expect("in-memory db");
        // Pre-condition: set dismissed=true the way the wizard does.
        db.app_state_set_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED, true)
            .unwrap();
        assert_eq!(
            db.app_state_get_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED)
                .unwrap(),
            Some(true)
        );

        // Mirrors what `force_recheck_legacy_codegraph` does
        // server-side (without the Tauri State wrapper).
        db.app_state_set_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED, false)
            .unwrap();

        assert_eq!(
            db.app_state_get_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED)
                .unwrap(),
            Some(false),
            "Re-check must reset the dismissal flag so the next launcher start \
             re-fires the wizard"
        );
    }

    #[test]
    fn force_recheck_idempotent_when_already_false() {
        let db = Db::open_in_memory().expect("in-memory db");
        db.app_state_set_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED, false)
            .unwrap();
        db.app_state_set_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED, false)
            .unwrap();
        assert_eq!(
            db.app_state_get_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED)
                .unwrap(),
            Some(false)
        );
    }

    #[test]
    fn force_recheck_works_when_flag_was_never_set() {
        // If the wizard has never been dismissed, the row simply doesn't
        // exist — `app_state_get_bool` returns None. `force_recheck`
        // should still succeed and explicitly write `false` (so future
        // reads see a deliberate Some(false) rather than None).
        let db = Db::open_in_memory().expect("in-memory db");
        assert_eq!(
            db.app_state_get_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED)
                .unwrap(),
            None
        );

        db.app_state_set_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED, false)
            .unwrap();

        assert_eq!(
            db.app_state_get_bool(APP_STATE_KEY_LEGACY_NOTICE_DISMISSED)
                .unwrap(),
            Some(false)
        );
    }
}
