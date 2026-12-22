//! Populate the per-project state DB tables from a freshly-onboarded
//! project's `.claude/` directory.
//!
//! Called from `create_project_v2` after the `projects` row is inserted.
//! Without this, the launcher's per-project tabs (Agents, Skills, Hooks,
//! KG Bindings, Codegraph Bindings) appear empty even when the filesystem
//! has 26+ agents and a full bundled `.claude/` tree.
//!
//! Idempotence: every insert routes through the existing `register_*`
//! upsert helpers in `crate::db::project_state`, which leave the `enabled`
//! column untouched on conflict. Re-running this function therefore
//! preserves user toggles (a row a user disabled in the GUI stays
//! disabled across re-onboarding).
//!
//! Errors are tolerated per-row: a single bad frontmatter or unreadable
//! file logs a warning and we continue. Project creation must NEVER fail
//! over a populate hiccup.
//!
//! Out of scope here (tracked separately, not yet investigated):
//!   - The "Open project" button on the launcher's own self-tile.
//!   - The RL reranker's misleading "Open" button.
//!
//! KNOWN_ISSUES.md (v0.2.x) entry resolved 2026-05-10:
//!   "Custom MCP tab is not populated by initial project registration —
//!    `project_state_populate` mirrors `.claude/settings.json::mcpServers`
//!    into the launcher's per-project DB on `create_project_v2`, but
//!    doesn't flag user-added entries (anything beyond bundled
//!    `weaviate-kg` / `ollama` / `search` / `code-embedding` /
//!    `playwright`) as `is_user_added=true`."
//!
//! `populate_mcp_servers` (added in this file 2026-05-10) reads
//! `<folder>/.claude/settings.json::mcpServers` AND `<folder>/.mcp.json`
//! (Anthropic project-scoped MCP config), inserts one row per entry into
//! `project_mcp_servers`, and computes `is_user_added` from
//! `BUNDLED_MCP_NAMES` (see `crate::db::project_mcp_servers`). Idempotent
//! UPSERT preserves the `enabled` toggle.

use std::path::Path;

use serde_json::Value as JsonValue;

/// v0.2.92 W12 — the `role='shared'` binding row's own home: DB-backed
/// resolution (never the bundled constant), the `manual_override`-aware
/// repair gates, and the sweep that heals rows an earlier guess poisoned.
/// Kept as a child module rather than inlined here because it is a distinct
/// concern with its own invariants — this file seeds per-project state, that
/// one owns the shared-KG pointer.
pub mod shared_kg_binding;

// `LAST_RESORT_SHARED_KG_COLLECTION` is deliberately NOT imported here any
// more (v0.2.92 W12 / Fix 1): this module is a WRITER, and a writer that
// materialises a read-time fallback into a binding row promotes a guess to
// permanent authority. Resolution goes through
// `shared_kg_binding::resolve_shared_kg_collection`, which answers `None`
// instead of guessing.
// v0.2.91 WP-E item 3: `is_default_disabled_mcp` is no longer consulted here —
// the fresh-insert default-disabled rule lives in the shared
// `Db::register_project_mcp_server_honoring_defaults` helper.
use crate::db::project_mcp_servers::is_bundled_mcp;
use crate::db::project_state::{resolve_kind_paths, AgentOrSkill};
use crate::db::Db;

/// Result summary for diagnostic logging. Not exposed to the frontend.
#[derive(Debug, Default, Clone)]
pub struct PopulateReport {
    pub agents_inserted: usize,
    pub skills_inserted: usize,
    pub hooks_inserted: usize,
    pub kg_bindings_inserted: usize,
    pub codegraph_bindings_inserted: usize,
    /// PR-3 Commit 2 (2026-05-06): default kg_collection_access rows
    /// written for the new project (own primary + own dev + shared
    /// read-only). Pre-PR-3 the access matrix was permanently empty for
    /// fresh projects, which made every collection read fail with
    /// `project X has no read access to collection Y` until the user
    /// manually granted via the GUI access matrix.
    pub kg_access_rows_inserted: usize,
    /// Migration 010 (2026-05-10): MCP server rows seeded into
    /// `project_mcp_servers` from `.claude/settings.json::mcpServers` +
    /// `.mcp.json`. Counts both bundled and user-added entries; the
    /// is_user_added flag is computed from the bundled-name allowlist
    /// in `crate::db::project_mcp_servers::BUNDLED_MCP_NAMES`.
    pub mcp_servers_inserted: usize,
    /// v0.2.101 (catalogue plan §7.4): `bundled`-source rows DELETED by the
    /// populate-time prune because the item's file exists in NEITHER the
    /// enabled NOR the disabled location (retired agents/skills, removed
    /// pack members). User/project/paid-module rows are never pruned.
    pub agents_pruned: usize,
    /// Skills mirror of `agents_pruned`.
    pub skills_pruned: usize,
    /// Soft errors, one entry per row that could not be inserted. The
    /// caller logs these but does NOT fail the project creation.
    pub warnings: Vec<String>,
}

/// Scan `<folder_path>/.claude/` and insert per-project state rows.
///
/// Idempotent: safe to call multiple times for the same project. The
/// underlying `register_*` upserts leave `enabled` untouched on conflict
/// so user toggles survive a re-run.
// Permission-matrix defaults asymmetry (audit A2.1, v0.2.75). The three
// access matrices this function seeds do NOT share a default: KG is
// default-GRANT (own primary + own dev + shared bundled KG get read/write
// rows below, via `populate_kg_collection_access`), while code-graph,
// diagrams, AND secrets are default-DENY (no auto-grant — the user opts in
// per-project via the launcher GUI). KG grants by default because its read
// gate rejects any collection without an explicit row, so a fresh project's
// searches against its own KG would fail on day one; knowledge is also
// intentionally cross-project value. Source code / diagrams / secrets are
// per-tenant and proprietary, so they stay empty until deliberately granted.
// Full rationale + the backing-table map: docs/CONFIGURATION.md
// § Permission matrices.
pub fn populate_project_state_from_filesystem(
    project_id: &str,
    project_name: &str,
    folder_path: &Path,
    db: &Db,
) -> PopulateReport {
    let mut report = PopulateReport::default();
    // v0.2.100 (F-W1-07): a typed stand-down while install.py --update holds
    // launcher.db, instead of `no such table` from the stand-in connection.
    if let Err(standby) = db.ensure_live() {
        report
            .warnings
            .push(format!("project state population skipped: {}", standby));
        return report;
    }

    let claude_dir = folder_path.join(".claude");
    if !claude_dir.is_dir() {
        // Brand-new project with no `.claude/` yet (e.g. user pointed at
        // an empty folder and let the orchestrator install populate it
        // post-create). Still write KG/codegraph bindings — those don't
        // depend on the filesystem at all.
        populate_kg_bindings(project_id, project_name, db, &mut report);
        populate_codegraph_binding(project_id, project_name, db, &mut report);
        populate_kg_collection_access(project_id, project_name, db, &mut report);
        // MCP servers can also live in `<folder>/.mcp.json` (Anthropic's
        // project-scoped MCP config), which exists outside `.claude/`.
        // Run the populator so a project with `.mcp.json` but no
        // `.claude/` directory still surfaces user-added MCPs.
        populate_mcp_servers(project_id, folder_path, db, &mut report);
        return report;
    }

    populate_agents(project_id, folder_path, &claude_dir, db, &mut report);
    populate_skills(project_id, folder_path, &claude_dir, db, &mut report);
    populate_hooks(project_id, &claude_dir, db, &mut report);
    populate_kg_bindings(project_id, project_name, db, &mut report);
    populate_codegraph_binding(project_id, project_name, db, &mut report);
    populate_kg_collection_access(project_id, project_name, db, &mut report);
    populate_mcp_servers(project_id, folder_path, db, &mut report);

    report
}

// ─── KG collection access defaults (PR-3 Commit 2, 2026-05-06) ────────
//
// Why default-grant: the read gate `require_kg_read` (commands/kg.rs +
// hub/cli_api.rs) rejects every collection access the project doesn't
// have an explicit row for. Pre-PR-3 the access matrix was permanently
// empty for fresh projects, so every search/read of the project's own
// KG (or the shared bundled KG) failed with "project X has no read
// access to collection Y". The user had to manually grant via the GUI
// access matrix before the launcher's own UI worked.
//
// Default-deny is the right posture for cross-project access (other
// projects' KGs / codegraphs); but for a project's OWN KG and the
// machine-shared bundled KG, default-grant matches user expectation.
//
// Idempotent: a pre-existing row at (project_id, collection_name)
// preserves the user-set level, so a re-onboarding flow doesn't
// silently undo a level the user changed.

fn populate_kg_collection_access(
    project_id: &str,
    project_name: &str,
    db: &Db,
    report: &mut PopulateReport,
) {
    // v0.2.49 access-matrix Phase 4 (item #10): delegate to the
    // centralized core helper so this surface and the hub's
    // `vct project create` path stay in lock-step. The core helper:
    //   - sanitizes `project_name` (own KG/dev names)
    //   - resolves the canonical shared KG name from `app_state`
    //     (Phase 1 single-source-of-truth)
    //   - writes three rows via `kg_seed_access` (INSERT OR IGNORE):
    //     own primary → "write", own dev → "write", shared → "read"
    //   - returns the count of rows actually inserted (user-configured
    //     rows are preserved; INSERT OR IGNORE is the idempotent
    //     primitive replacing the prior get-then-set check).
    //
    // The launcher-side wrapper still owns:
    //   - `PopulateReport.kg_access_rows_inserted` accounting (for the
    //     `create_project_v2` summary log).
    //   - Warning emission on SQL errors (preserves prior soft-fail
    //     contract — project creation never fails over an access-matrix
    //     hiccup).
    match db.populate_kg_collection_access_for_project(project_id, project_name) {
        Ok(n) => report.kg_access_rows_inserted += n,
        Err(e) => {
            report.warnings.push(format!(
                "populate_kg_collection_access_for_project({}, {}): {}",
                project_id, project_name, e
            ));
        }
    }
}

/// v0.2.49 item #13 (M-3): populate KG access rows for a global-scope
/// module's declared KG collections across ALL projects.
///
/// Called by `commands/modules.rs::install_module` (Stream A's `is_global`
/// branch) when `manifest.kg_collections.is_some()`. For each declared
/// collection, iterates `db.list_projects()` and seeds the resolver's
/// default access level (`db::access::resolve_default_access_level`).
///
/// Idempotency / user-preservation: uses `db.kg_seed_access` (INSERT OR
/// IGNORE) so a row already present from a prior install is preserved
/// untouched. User-configured downgrades (`is_user_configured()` TRUE)
/// survive re-runs of the global install.
///
/// Per-project modules do NOT use this path — their access matrix is
/// seeded by the per-project `populate_kg_collection_access` helper at
/// project-create time.
pub fn populate_kg_collection_access_for_global_module(
    collections: &[String],
    db: &Db,
    report: &mut PopulateReport,
) {
    if collections.is_empty() {
        return;
    }
    let projects = match db.list_projects() {
        Ok(rows) => rows,
        Err(e) => {
            report.warnings.push(format!("list_projects: {}", e));
            return;
        }
    };
    for collection in collections {
        for project in &projects {
            let level = match db.resolve_default_access_level(&project.id, collection) {
                Ok(l) => l,
                Err(e) => {
                    report.warnings.push(format!(
                        "resolve_default_access_level({}, {}): {}",
                        project.id, collection, e
                    ));
                    continue;
                }
            };
            match db.kg_seed_access(&project.id, collection, level.as_str()) {
                Ok(1) => report.kg_access_rows_inserted += 1,
                Ok(0) => {} // row exists; preserved
                Ok(other) => report.warnings.push(format!(
                    "kg_seed_access({}, {}) returned unexpected count: {}",
                    project.id, collection, other
                )),
                Err(e) => report.warnings.push(format!(
                    "kg_seed_access({}, {}): {}",
                    project.id, collection, e
                )),
            }
        }
    }
}

/// F5 (v0.2.72): after a GLOBAL module install seeds `kg_collection_access`
/// rows (via `populate_kg_collection_access_for_global_module` above), the
/// affected projects' `VCT_KG_ACCESS_LIST` env — an `MCP_RELEVANT_ENV_KEYS`
/// member — is stale on disk until re-projected. This helper re-projects
/// every project's `.claude/{settings.json,env}` so the settings watcher's
/// diff-guard can fire the guarded MCP reload, but ONLY when the seed
/// actually inserted rows: an idempotent re-install (0 new rows) must not
/// spawn N projection subprocesses for nothing.
///
/// Returns `None` when no refresh ran (nothing inserted), `Some(report)`
/// otherwise. Soft-fail throughout — per-project failures live inside the
/// returned report; module install never blocks on projection hiccups.
pub fn reproject_all_after_global_access_seed(
    db: &Db,
    rows_inserted: usize,
) -> Option<crate::commands::projects_v2::RefreshAllProjectsEnvResult> {
    if rows_inserted == 0 {
        return None;
    }
    Some(crate::commands::projects_v2::refresh_all_projects_env_with_db(db))
}

// ─── Agents ────────────────────────────────────────────────────────────

/// File-stem names (lowercased, no extension) that are NEVER agents and
/// must be skipped by the disk-walker. README.md is the prime offender:
/// it lives in `.claude/agents/` to document the directory itself, has
/// no frontmatter, and was being registered as a phantom agent named
/// "README" with model=None — visible in the launcher GUI as an
/// Unregister-able row that the user never created (v0.2.22 item #18).
///
/// The list is intentionally short. Anything else with a `.md` extension
/// in `.claude/agents/` is treated as an agent. If a project adds a real
/// agent called `readme-bot.md` the file stem is `readme-bot`, which is
/// NOT in this set — it would still be registered correctly.
const AGENT_FILE_STEM_BLOCKLIST: &[&str] = &["readme", "index", "template"];

/// True iff this `.md` file should be skipped by `populate_agents`. The
/// check is case-insensitive on the stem (Windows / case-insensitive
/// filesystems may produce `README.MD`, `Readme.md`, etc.).
fn is_blocklisted_agent_file(path: &Path) -> bool {
    let stem = match path.file_stem().and_then(|s| s.to_str()) {
        Some(s) => s.to_lowercase(),
        None => return false,
    };
    AGENT_FILE_STEM_BLOCKLIST.iter().any(|b| *b == stem)
}

// ─── The shipped set: which agent / skill files VCO's bundle delivered ───
//
// v0.2.112. populate mirrors every agent and skill it finds in a project and,
// until now, labelled each one `bundled` — a skill the PROJECT owns included —
// and warned about a missing `model:` on all of them as if a stale bundle had
// dropped it ("bundled skill … has no `model:` … re-propagate the bundle").
//
// The shipped set is NOT a second name list beside `BUNDLED_MCP_NAMES`: it is
// the record the bundle engine itself keeps, `<folder>/.claude/.vco-manifest.json`
// → `files`, the same map "Update bundle" reads to tell an untouched shipped
// file from a modified one. Same discriminator shape as the MCP rows
// (`is_bundled_mcp` → `bundled` / `user`): a file the manifest shipped is
// `bundled`; any other is the project's own (`project`).
//
// No manifest at all (the bundle never ran here, or no longer tracks the
// folder) ships nothing, so every file is the project's own. A manifest that
// is present but unreadable — it does not parse, or parses without a `files`
// object — is evidence neither way: rows keep the label they always had,
// rather than a damaged manifest relabelling VCO's files.

/// The project's shipped set, read once per populate pass.
#[derive(Debug)]
enum ShippedSet {
    /// The manifest's `files` keys (project-relative, `/`-separated).
    Known(std::collections::HashSet<String>),
    /// The manifest exists but could not be read or parsed, or carries no
    /// `files` object.
    Unreadable,
}

impl ShippedSet {
    fn load(folder_path: &Path) -> Self {
        let path = folder_path.join(".claude").join(".vco-manifest.json");
        let raw = match std::fs::read_to_string(&path) {
            Ok(raw) => raw,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                return Self::Known(std::collections::HashSet::new());
            }
            Err(_) => return Self::Unreadable,
        };
        let manifest: JsonValue = match serde_json::from_str(&raw) {
            Ok(v) => v,
            Err(_) => return Self::Unreadable,
        };
        match manifest.get("files").and_then(|v| v.as_object()) {
            Some(files) => Self::Known(
                files
                    .keys()
                    // Manifest keys can be Windows-shaped (the pack removal
                    // compares POSIX too): one form for lookup.
                    .map(|k| k.replace('\\', "/"))
                    .collect(),
            ),
            None => Self::Unreadable,
        }
    }

    fn is_shipped(&self, rel: &str) -> bool {
        matches!(self, Self::Known(files) if files.contains(rel))
    }

    fn unreadable(&self) -> bool {
        matches!(self, Self::Unreadable)
    }
}

/// The row `source` for an agent / skill file: `bundled` when the bundle
/// shipped it (or the shipped set could not be read), `project` otherwise.
fn item_source(shipped: &ShippedSet, rel: &str) -> &'static str {
    if shipped.unreadable() || shipped.is_shipped(rel) {
        "bundled"
    } else {
        "project"
    }
}

/// `config` key + value marking an agent / skill row this scan wrote. A row
/// registered elsewhere (the GUI's Register form, the hub API, a paid module)
/// lacks it, and re-registering a row there replaces the whole `config`, so
/// the marker always names the row's LAST writer. `source` cannot carry this:
/// a registered row may say `project` too.
const REGISTERED_BY_KEY: &str = "registered_by";
const REGISTERED_BY_POPULATE: &str = "populate";

/// The `config` of an agent / skill row this scan writes.
fn populated_item_config(description: &str) -> JsonValue {
    serde_json::json!({
        "description": description,
        REGISTERED_BY_KEY: REGISTERED_BY_POPULATE,
    })
}

/// May the prune consider this row at all? Every `bundled` row, and a
/// `project` row this scan itself wrote; any other row is its owner's.
fn row_is_prunable(source: &str, config: &JsonValue) -> bool {
    match source {
        "bundled" => true,
        "project" => {
            config.get(REGISTERED_BY_KEY).and_then(|v| v.as_str()) == Some(REGISTERED_BY_POPULATE)
        }
        _ => false,
    }
}

/// A file's key in the manifest's `files` map: its path relative to the
/// project folder, `/`-separated on every OS (the bundle engine writes POSIX
/// keys). A path outside the folder keys nothing.
fn manifest_rel_path(folder_path: &Path, path: &Path) -> String {
    path.strip_prefix(folder_path)
        .unwrap_or(path)
        .to_string_lossy()
        .replace('\\', "/")
}

fn populate_agents(
    project_id: &str,
    folder_path: &Path,
    claude_dir: &Path,
    db: &Db,
    report: &mut PopulateReport,
) {
    let agents_dir = claude_dir.join("agents");
    let entries = match std::fs::read_dir(&agents_dir) {
        Ok(it) => it,
        Err(_) => {
            // Missing dir is fine — bundled installs always have it but
            // a custom project might not. Still prune: a project whose
            // `.claude/agents/` was deleted wholesale must not keep
            // phantom rows (the prune's disabled-side/file_path checks
            // protect anything still live).
            prune_vanished_agent_rows(project_id, folder_path, db, report);
            return;
        }
    };
    let shipped = ShippedSet::load(folder_path);
    for entry in entries.flatten() {
        let path = entry.path();
        if path.extension().and_then(|s| s.to_str()) != Some("md") {
            continue;
        }
        // Don't-resurrect-a-disabled-file guard (FS-disable plan,
        // Subagent D, Wave 2). If an agent file exists in BOTH
        // `.claude/agents/<name>.md` AND `.claude/agents.disabled/<name>.md`
        // simultaneously (a corrupt-state fluke or a partial migration),
        // skip registration. The user's explicit disable choice
        // (recorded by the presence of the `.disabled/` companion) wins.
        // Path math is delegated to `resolve_kind_paths` so this stays
        // consistent with `set_project_agent_enabled` and the
        // one-time migration in `vct-launcher-core::db::project_state`.
        if let Some(stem) = path.file_stem().and_then(|s| s.to_str()) {
            let (_enabled, disabled) = resolve_kind_paths(folder_path, stem, AgentOrSkill::Agent);
            if disabled.exists() {
                report.warnings.push(format!(
                    "agent {} present in both agents/ and agents.disabled/ \
                     — skipping registration. Run the launcher's FS-disable \
                     migration or manually remove one copy.",
                    stem
                ));
                continue;
            }
        }
        // Skip documentation files that live in `.claude/agents/` but
        // are not agents themselves (README.md, index.md, template.md).
        // ALSO defensively delete any pre-existing DB row for them so
        // the GUI's phantom "README" row clears on the next populate
        // run without requiring the user to click Unregister.
        // v0.2.22 item #18.
        if is_blocklisted_agent_file(&path) {
            let stem = path
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_string();
            // Try both original case and the canonical lowercase name
            // — the populate scanner historically registered the agent
            // under the EXACT file-stem case (e.g. "README" for README.md),
            // so we must delete using the same casing it was inserted with.
            // Unregister is idempotent: missing row = 0 rows affected.
            let _ = db.unregister_project_agent(project_id, &stem);
            let _ = db.unregister_project_agent(project_id, &stem.to_lowercase());
            let _ = db.unregister_project_agent(project_id, &stem.to_uppercase());
            continue;
        }
        let raw = match std::fs::read_to_string(&path) {
            Ok(s) => s,
            Err(e) => {
                report
                    .warnings
                    .push(format!("read {}: {}", path.display(), e));
                continue;
            }
        };
        let fm = parse_frontmatter(&raw);
        // Prefer `name:` from frontmatter, fall back to file stem.
        let agent_name = fm.get("name").cloned().unwrap_or_else(|| {
            path.file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("unknown")
                .to_string()
        });
        let model = fm.get("model").cloned();
        let description = fm.get("description").cloned().unwrap_or_default();
        let config = populated_item_config(&description);

        // v0.2.22 item #19 defensive surface: bundled-source agents whose
        // frontmatter lacks a `model:` line render as `—` in the GUI's
        // Model column. The bundled .md files SHOULD always carry a
        // model: line — its absence usually indicates the user's project
        // bundle is stale relative to the orchestrator template. Emit a
        // warning so the user (and future-debuggers) can correlate the
        // GUI's `—` with "your bundle is stale; re-propagate from
        // launcher Settings → Update bundle". We do NOT block the
        // registration — `—` is a valid render and the agent still works
        // (Claude Code reads model from the frontmatter directly, so
        // missing model just means Claude Code falls back to its own
        // session default).
        //
        // v0.2.112: only a SHIPPED agent gets that warning. A missing
        // `model:` is valid for the project's own agent, and "re-propagate
        // the bundle" is no remedy for it.
        let source = item_source(&shipped, &manifest_rel_path(folder_path, &path));
        if model.is_none() && source == "bundled" {
            report.warnings.push(format!(
                "bundled agent {} has no `model:` frontmatter at {} \
                 — GUI will render Model column as `—`. If unexpected, \
                 re-propagate the bundle via launcher Settings → Update bundle.",
                agent_name,
                path.display()
            ));
        }

        let path_str = path.to_string_lossy().to_string();
        if let Err(e) = db.register_project_agent(
            project_id,
            &agent_name,
            source,
            None,
            model.as_deref(),
            Some(&path_str),
            &config,
        ) {
            report
                .warnings
                .push(format!("register_project_agent({}): {}", agent_name, e));
        } else {
            report.agents_inserted += 1;
        }
    }

    // v0.2.101 §7.4: after upserting, drop the rows whose files are gone from
    // BOTH locations (retired agents, removed pack members, own agents the
    // user deleted).
    prune_vanished_agent_rows(project_id, folder_path, db, report);
}

// ─── Vanished-row prune (v0.2.101 catalogue plan §7.4) ─────────────────
//
// Retired agents/skills (and removed pack members) leave the templates
// tree; `install-bundle --update` deletes their unmodified files from the
// project. Without a prune here, their `project_agents`/`project_skills`
// rows linger forever as phantom GUI rows — populate only ever UPSERTs.
//
// Rule (deliberately conservative in the KEEP direction): delete a row this
// scan owns (`row_is_prunable`: source `bundled`, or — v0.2.112 — a `project`
// row this scan wrote for the project's own file) ONLY when the item's file exists in NEITHER the enabled
// NOR the disabled location AND the row's recorded `file_path` (which may
// name a stem that differs from `agent_name` when frontmatter `name:`
// overrode the file stem) no longer exists either. Leave-alone cases:
//   * a DISABLED item — its file sits in `.disabled/`; the row (enabled=0)
//     must survive or the user's disable choice loses its DB side;
//   * a row registered elsewhere (user, paid module, or a `project` row
//     without this scan's marker) — never VCO's to delete, even with a
//     missing file;
//   * an item present in BOTH locations (corrupt state, warned above) —
//     files exist, so the row stays for the manual cleanup.
// Pack members re-delivered by `install-bundle --pack` re-register as
// ordinary `bundled` rows on the next populate after the files land.

/// Is any live location for this row present on disk? Returns TRUE when
/// the row must be KEPT (`!live` ⇒ prunable). Pure decision over the row's
/// liveness evidence, split out so the leave-alone cases are unit-testable
/// without a DB (L3 review SF-1: the earlier name `bundled_row_is_stale`
/// said the opposite of what the body answers — a maintenance trap).
///
/// Evidence checked, all keep-direction:
///   * the enabled + disabled locations for the row's OWN name, both kinds
///     (the stem alone does not say which KIND the row is — an agent `foo`
///     and a skill `foo` can coexist; checking both only widens the
///     keep-set);
///   * the recorded `file_path` itself;
///   * SF-2 hardening: stems DERIVED from `file_path` (the agent file stem,
///     and the skill directory name = its parent) checked at their enabled +
///     disabled locations too. Covers a row whose frontmatter `name:` ≠ file
///     stem whose file was moved to `.disabled/` out-of-band while
///     `file_path` still points at the old enabled path (the FS-disable
///     move never rewrites `file_path`) — previously all checks missed and
///     the row was deleted while its file lived on the disabled side.
fn bundled_row_is_live(row_name: &str, file_path: Option<&str>, folder_path: &Path) -> bool {
    let live = any_live_location(folder_path, row_name);
    if let Some(fp) = file_path {
        if Path::new(fp).exists() {
            return true;
        }
        for stem in file_path_derived_stems(fp) {
            if any_live_location(folder_path, &stem) {
                return true;
            }
        }
    }
    live
}

/// Any enabled/disabled location (both kinds) exists for `name`?
fn any_live_location(folder_path: &Path, name: &str) -> bool {
    let (enabled, disabled) = resolve_kind_paths(folder_path, name, AgentOrSkill::Agent);
    let (skill_enabled, skill_disabled) =
        resolve_kind_paths(folder_path, name, AgentOrSkill::Skill);
    enabled.exists() || disabled.exists() || skill_enabled.exists() || skill_disabled.exists()
}

/// Stems derivable from a recorded `file_path`: the file stem (an agent
/// `.md`) and the parent directory name (a skill dir, whose file is
/// `<dir>/SKILL.md`). Pure.
fn file_path_derived_stems(file_path: &str) -> Vec<String> {
    let p = Path::new(file_path);
    let mut stems = Vec::new();
    if let Some(stem) = p.file_stem().and_then(|s| s.to_str()) {
        stems.push(stem.to_string());
    }
    if let Some(dir) = p
        .parent()
        .and_then(|d| d.file_name())
        .and_then(|s| s.to_str())
    {
        stems.push(dir.to_string());
    }
    stems
}

/// Agents + skills share the prune body; `list`/`unregister` are injected
/// because the two tables have different accessors. `list` answers
/// `(name, row_is_prunable, file_path)` per row.
fn prune_vanished_rows<FList, FUnreg>(
    project_id: &str,
    folder_path: &Path,
    report: &mut PopulateReport,
    list: FList,
    unregister: FUnreg,
    count_pruned: fn(&mut PopulateReport, usize),
) where
    FList: FnOnce(&str) -> Result<Vec<(String, bool, Option<String>)>, String>,
    FUnreg: Fn(&str, &str) -> Result<(), String>,
{
    let rows = match list(project_id) {
        Ok(rows) => rows,
        Err(e) => {
            report
                .warnings
                .push(format!("prune: listing rows failed: {}", e));
            return;
        }
    };
    let mut pruned = 0usize;
    for (name, prunable, file_path) in rows {
        if !prunable {
            continue; // registered elsewhere: never pruned
        }
        if bundled_row_is_live(&name, file_path.as_deref(), folder_path) {
            continue; // a live location (or a file_path-derived one) exists
        }
        // Unregister is idempotent: a missing row is 0 rows affected.
        match unregister(project_id, &name) {
            Ok(_) => pruned += 1,
            Err(e) => report
                .warnings
                .push(format!("prune: unregister {} failed: {}", name, e)),
        }
    }
    count_pruned(report, pruned);
}

fn prune_vanished_agent_rows(
    project_id: &str,
    folder_path: &Path,
    db: &Db,
    report: &mut PopulateReport,
) {
    prune_vanished_rows(
        project_id,
        folder_path,
        report,
        |pid| {
            db.list_project_agents(pid).map(|rows| {
                rows.into_iter()
                    .map(|a| (a.agent_name, row_is_prunable(&a.source, &a.config), a.file_path))
                    .collect()
            })
        },
        |pid, name| db.unregister_project_agent(pid, name),
        |report, n| report.agents_pruned += n,
    );
}

fn prune_vanished_skill_rows(
    project_id: &str,
    folder_path: &Path,
    db: &Db,
    report: &mut PopulateReport,
) {
    prune_vanished_rows(
        project_id,
        folder_path,
        report,
        |pid| {
            db.list_project_skills(pid).map(|rows| {
                rows.into_iter()
                    .map(|s| (s.skill_name, row_is_prunable(&s.source, &s.config), s.file_path))
                    .collect()
            })
        },
        |pid, name| db.unregister_project_skill(pid, name),
        |report, n| report.skills_pruned += n,
    );
}

// ─── Skills ────────────────────────────────────────────────────────────

fn populate_skills(
    project_id: &str,
    folder_path: &Path,
    claude_dir: &Path,
    db: &Db,
    report: &mut PopulateReport,
) {
    let skills_dir = claude_dir.join("skills");
    let entries = match std::fs::read_dir(&skills_dir) {
        Ok(it) => it,
        Err(_) => {
            // Mirror of the agents path: a missing skills dir still prunes
            // (nothing live can be lost — see prune_vanished_skill_rows).
            prune_vanished_skill_rows(project_id, folder_path, db, report);
            return;
        }
    };
    let shipped = ShippedSet::load(folder_path);
    for entry in entries.flatten() {
        let path = entry.path();
        if !path.is_dir() {
            continue;
        }
        let skill_md = path.join("SKILL.md");
        if !skill_md.is_file() {
            continue;
        }
        // Don't-resurrect-a-disabled-file guard (FS-disable plan,
        // Subagent D, Wave 2). Mirror of the agent guard above:
        // if a skill directory exists in BOTH `.claude/skills/<name>/`
        // AND `.claude/skills.disabled/<name>/`, skip registration.
        // The `.disabled/` companion encodes the user's explicit
        // disable choice and must not be silently undone by a
        // re-populate sweep.
        if let Some(name) = path.file_name().and_then(|s| s.to_str()) {
            let (_enabled, disabled) = resolve_kind_paths(folder_path, name, AgentOrSkill::Skill);
            if disabled.exists() {
                report.warnings.push(format!(
                    "skill {} present in both skills/ and skills.disabled/ \
                     — skipping registration. Run the launcher's FS-disable \
                     migration or manually remove one copy.",
                    name
                ));
                continue;
            }
        }
        let raw = match std::fs::read_to_string(&skill_md) {
            Ok(s) => s,
            Err(e) => {
                report
                    .warnings
                    .push(format!("read {}: {}", skill_md.display(), e));
                continue;
            }
        };
        let fm = parse_frontmatter(&raw);
        // Prefer frontmatter `name`; fall back to directory name.
        let skill_name = fm.get("name").cloned().unwrap_or_else(|| {
            path.file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("unknown")
                .to_string()
        });
        let model = fm.get("model").cloned();
        let description = fm.get("description").cloned().unwrap_or_default();
        let config = populated_item_config(&description);

        // v0.2.22 item #19 defensive surface — mirror of the agent path:
        // bundled SKILL.md files without a `model:` frontmatter render as
        // `—` in the GUI. Emit a warning so the user can correlate to a
        // stale bundle. Registration proceeds; missing model is valid.
        // v0.2.112: only a SHIPPED skill gets that warning — see the
        // shipped-set notes above `populate_agents`.
        let source = item_source(&shipped, &manifest_rel_path(folder_path, &skill_md));
        if model.is_none() && source == "bundled" {
            report.warnings.push(format!(
                "bundled skill {} has no `model:` frontmatter at {} \
                 — GUI will render Model column as `—`. If unexpected, \
                 re-propagate the bundle via launcher Settings → Update bundle.",
                skill_name,
                skill_md.display()
            ));
        }

        let path_str = skill_md.to_string_lossy().to_string();
        if let Err(e) = db.register_project_skill(
            project_id,
            &skill_name,
            source,
            None,
            model.as_deref(),
            Some(&path_str),
            &config,
        ) {
            report
                .warnings
                .push(format!("register_project_skill({}): {}", skill_name, e));
        } else {
            report.skills_inserted += 1;
        }
    }

    // v0.2.101 §7.4: skills mirror of the agents prune.
    prune_vanished_skill_rows(project_id, folder_path, db, report);
}

// ─── Hooks ─────────────────────────────────────────────────────────────

/// One inner hook item of `.claude/settings.json`, as the mirror stores it.
struct SettingsHook {
    event: String,
    matcher: String,
    command: String,
    /// settings.json `timeout` is in SECONDS (Claude Code convention).
    timeout_s: Option<i64>,
    /// The whole inner hook object — stored as the row's config so the GUI
    /// can show `background`, `type`, etc.
    item: JsonValue,
}

/// The strict-JSON walk. Schema (Anthropic): hooks: { Event: [ { matcher?,
/// hooks: [ { command, type, timeout?, background?, ... } ] } ] }
fn strict_settings_hooks(parsed: &JsonValue) -> Vec<SettingsHook> {
    let mut out = Vec::new();
    let Some(hooks_root) = parsed.get("hooks").and_then(|v| v.as_object()) else {
        return out;
    };
    for (event, blocks) in hooks_root {
        for block in blocks.as_array().into_iter().flatten() {
            let matcher = block.get("matcher").and_then(|v| v.as_str()).unwrap_or("");
            for h in block
                .get("hooks")
                .and_then(|v| v.as_array())
                .into_iter()
                .flatten()
            {
                if let Some(command) =
                    vct_launcher_core::db::project_hooks_settings::hook_item_command_text(h)
                {
                    out.push(SettingsHook {
                        event: event.clone(),
                        matcher: matcher.to_string(),
                        command,
                        timeout_s: h.get("timeout").and_then(|v| v.as_i64()),
                        item: h.clone(),
                    });
                }
            }
        }
    }
    out
}

/// The entries `hooks_settings list --with-items` returned for a JSONC file
/// (same granularity and matcher normalisation as the strict walk).
fn listed_settings_hooks(entries: Vec<JsonValue>) -> Vec<SettingsHook> {
    let text = |e: &JsonValue, k: &str| e.get(k).and_then(|v| v.as_str()).map(str::to_string);
    entries
        .into_iter()
        .filter_map(|e| {
            Some(SettingsHook {
                event: text(&e, "event")?,
                matcher: text(&e, "matcher").unwrap_or_default(),
                command: text(&e, "command")?,
                timeout_s: e.get("timeout_seconds").and_then(|v| v.as_i64()),
                item: e.get("item").cloned().unwrap_or(JsonValue::Null),
            })
        })
        .collect()
}

fn populate_hooks(project_id: &str, claude_dir: &Path, db: &Db, report: &mut PopulateReport) {
    // Hooks are config-driven, source-of-truth = `.claude/settings.json`.
    let settings_path = claude_dir.join("settings.json");
    let raw = match std::fs::read_to_string(&settings_path) {
        Ok(s) => s,
        Err(_) => {
            // Missing settings.json is fine for very minimal projects; a
            // create-then-install flow writes it during `install.py`. Skip
            // silently rather than warn.
            return;
        }
    };
    // Strict JSON is the fast path. Anything else goes through the ONE JSONC
    // reader (v0.2.97, R4 F32h) — the verb the Hooks tab lists through — so a
    // settings.json with a comment or trailing comma is mirrored, not skipped.
    let hooks = match serde_json::from_str::<JsonValue>(&raw) {
        Ok(parsed) => strict_settings_hooks(&parsed),
        Err(strict_err) => {
            let folder = claude_dir.parent().unwrap_or(claude_dir);
            let root = crate::services::vco_lib_bridge::resolve_orchestrator_root(db);
            match crate::services::vco_lib_bridge::list_settings_hooks(root.as_deref(), folder) {
                Ok(entries) => listed_settings_hooks(entries),
                Err(e) => {
                    report.warnings.push(format!(
                        "{} parse error: {}; the JSONC reader could not read it either: {} \
                         (skipping hook population)",
                        settings_path.display(),
                        strict_err,
                        e
                    ));
                    return;
                }
            }
        }
    };

    for h in hooks {
        let timeout_ms = h.timeout_s.map(|s| s.saturating_mul(1000));
        if let Err(e) = db.register_project_hook(
            project_id, &h.event, &h.matcher, &h.command, "project", None, timeout_ms, &h.item,
        ) {
            report.warnings.push(format!(
                "register_project_hook({}/{}): {}",
                h.event, h.matcher, e
            ));
        } else {
            report.hooks_inserted += 1;
        }
    }
}

// ─── MCP servers (migration 010, 2026-05-10) ───────────────────────────
//
// Reads two source files and merges them into `project_mcp_servers`:
//   1. `<folder>/.claude/settings.json::mcpServers` — the conventional
//      per-project Claude Code surface. Empty in our default templates;
//      user-added entries land here.
//   2. `<folder>/.mcp.json` — Anthropic's project-scoped MCP config,
//      flat top-level `{ "mcpServers": { ... } }` with the same entry
//      shape. Some users prefer this file because it doesn't share a
//      surface with hooks/permissions/env.
//
// `is_user_added` is the discriminator the Custom MCP tab filters on.
// Computed via `is_bundled_mcp(name)`: true when the name is NOT in the
// orchestrator's bundled allowlist.
//
// Idempotency: `register_project_mcp_server` UPSERTs on
// (project_id, mcp_name) and leaves `enabled` untouched on conflict.
// Re-running this function is safe and preserves user toggles.
//
// What we DO NOT scan: the global `~/.claude.json::mcpServers`. Those
// entries are launcher-owned; the orchestrator DOES register the bundled
// MCPs there for Claude Code to spawn, but they are not project-scoped.
// Mirroring them into every project would inflate every Custom MCP tab
// with the same global rows. The bundled set is seeded explicitly by
// the orchestrator install path (when settings.json carries them) or
// can be backfilled by a separate migration step if needed.

fn populate_mcp_servers(
    project_id: &str,
    folder_path: &Path,
    db: &Db,
    report: &mut PopulateReport,
) {
    // Two source files in priority order. A name appearing in both files
    // wins from `.mcp.json` (last-write semantics — UPSERT replaces the
    // earlier row's config_json). This matches Claude Code's own
    // precedence (project-scoped `.mcp.json` overrides settings.json).
    let candidates: [(std::path::PathBuf, &str); 2] = [
        (
            folder_path.join(".claude").join("settings.json"),
            ".claude/settings.json",
        ),
        (folder_path.join(".mcp.json"), ".mcp.json"),
    ];

    for (path, rel_label) in candidates.iter() {
        if !path.is_file() {
            continue;
        }
        let raw = match std::fs::read_to_string(path) {
            Ok(s) => s,
            Err(e) => {
                report
                    .warnings
                    .push(format!("read {}: {}", path.display(), e));
                continue;
            }
        };
        let parsed: JsonValue = match serde_json::from_str(&raw) {
            Ok(v) => v,
            Err(e) => {
                // settings.json with invalid JSON is already warned about
                // by populate_hooks; avoid double-warning by suppressing
                // here when the path matches. `.mcp.json` parse errors
                // ARE worth reporting though.
                if rel_label != &".claude/settings.json" {
                    report.warnings.push(format!(
                        "{} parse error: {} (skipping mcp population)",
                        path.display(),
                        e
                    ));
                }
                continue;
            }
        };
        let mcp_obj = match parsed.get("mcpServers").and_then(|v| v.as_object()) {
            Some(o) => o,
            None => continue,
        };
        for (name, entry) in mcp_obj {
            // Convenience top-level command lookup. Some MCP entries use
            // `{ "command": "x" }`, others nest under `{ "transport":
            // {"type": "stdio", "command": "x"} }`. We only persist the
            // top-level field here for fast list rendering; the full
            // entry survives in config_json.
            let command = entry.get("command").and_then(|v| v.as_str());
            let user_added = !is_bundled_mcp(name);
            // Source attribution: bundled names get source='bundled'
            // even when populated from a user-edited file, because the
            // discriminator the rest of the codebase reads is
            // `is_user_added`, not `source`. Keep the SQL CHECK happy
            // (allowed values: bundled|user|paid-module|project).
            let source = if user_added { "user" } else { "bundled" };

            // Phase 1.2 (diagrams plan): bundled MCPs marked
            // default-disabled get their initial `enabled=false` flag on
            // FRESH inserts; re-populate MUST preserve the user's toggle.
            //
            // v0.2.91 WP-E item 3: that discipline moved into the shared
            // `Db::register_project_mcp_server_honoring_defaults` helper so
            // the OTHER seeding path (mcp_registration's DB-sync) applies the
            // identical rule instead of the raw enabled=1 UPSERT. Do NOT
            // re-inline it here — one concern, one home.
            if let Err(e) = db.register_project_mcp_server_honoring_defaults(
                project_id,
                name,
                user_added,
                source,
                None,
                Some(rel_label),
                command,
                entry,
            ) {
                report.warnings.push(format!(
                    "register_project_mcp_server({}/{}): {}",
                    rel_label, name, e
                ));
            } else {
                report.mcp_servers_inserted += 1;
            }
        }
    }
}

// ─── KG bindings ───────────────────────────────────────────────────────

fn populate_kg_bindings(
    project_id: &str,
    project_name: &str,
    db: &Db,
    report: &mut PopulateReport,
) {
    // v0.2.97 (service endpoints plan §1 row 14): a binding records NO
    // Weaviate URL. Where Weaviate is reached is machine-global — the
    // launcher.db `service_endpoints` row — and a literal snapshotted here
    // (it was `http://localhost:8081`) could only drift from it.
    // v0.2.102 W6-J: and NO embedding model either — the per-project KG
    // model pick was retired (one global embedding setting); the column
    // stays in the schema, unwritten, with whatever it already holds.
    let weaviate_url: Option<&str> = None;
    let embedding_dim: i64 = 1024;

    // X-1 / v0.2.76: route the derive-name-then-write through the single
    // binding-writer home. The primary role derives the collection from the
    // project name (writer owns the sanitizer call); the shared role passes an
    // already-resolved collection name.
    //
    // Idempotence — what this function actually does with an EXISTING row
    // (v0.2.92 W12, Fix 4): NOTHING. Both writes are gated on
    // `!kg_binding_already_exists(...)`, so a re-run never reaches the
    // underlying upsert for a role that already has a row. The prior comment
    // here said "User edits WILL be overwritten by a re-run — the intended
    // contract for these orchestrator-managed defaults", which described
    // `set_project_kg_binding`'s ON CONFLICT semantics IF REACHED and was
    // therefore materially scarier than the behaviour. It mattered: a comment
    // that misstates the safety of a write path is how a future maintainer
    // "simplifies" the gate away.
    //
    // The gate is load-bearing, in both directions:
    //   * It preserves every later authority over these rows — the launcher
    //     GUI's Identity tab, the Python `kg_binding_heal` self-heal, and a
    //     hand correction carrying a `manual_override` sentinel. Re-onboarding
    //     a project must not silently revert any of them.
    //   * It is also what made the pre-W12 shared-role bug PERMANENT: the row
    //     was only ever written when none existed, and once a wrong name was
    //     in there nothing in this path would ever correct it (readers are
    //     binding-first, so the row outranked the correct resolver forever).
    //     The fix is upstream of the gate — resolve the name instead of
    //     guessing it — not a weakening of the gate.
    if !kg_binding_already_exists(db, project_id, "primary") {
        if let Err(e) = crate::db::bindings_writer::write_kg_binding_primary_from_name(
            db,
            project_id,
            project_name,
            Some(embedding_dim),
            weaviate_url,
            &JsonValue::Null,
        ) {
            report
                .warnings
                .push(format!("write_kg_binding(primary): {}", e));
        } else {
            report.kg_bindings_inserted += 1;
        }
    }
    // v0.2.92 W12 (Fix 1) — the shared role is RESOLVED from launcher.db, and
    // when it cannot be resolved we write NO row.
    //
    // It used to be seeded from `LAST_RESORT_SHARED_KG_COLLECTION`. A last
    // resort is a READ-TIME fallback owned by each reader; persisting it as a
    // row promotes a guess to permanent authority, because every reader is
    // binding-first (`config_projection.py` resolves
    // `kg_bindings.get("shared", resolved_default)`, so the row outranks the
    // correct resolver forever, and the hub reads the row directly). On an
    // install whose orchestrator KG was re-pointed away from the bundled
    // default, that constant names a class that does not exist — so every
    // project born after the re-point inherited a shared-KG pointer into the
    // void, and retrieval returned nothing while every component reported
    // success.
    //
    // Writing NOTHING is deliberate on the unresolvable path, and it is the
    // safer of the two failure modes: a MISSING row falls through to the
    // read-time resolvers (which do end in the constant, correctly, at the
    // point of use), whereas a WRONG row silently outranks them forever. The
    // skip is reported rather than silent — an install that cannot name its
    // own shared KG is worth a line in the populate report.
    if !kg_binding_already_exists(db, project_id, "shared") {
        match shared_kg_binding::resolve_shared_kg_collection(db) {
            Some(shared_collection) => {
                if let Err(e) = crate::db::bindings_writer::write_kg_binding(
                    db,
                    project_id,
                    "shared",
                    &shared_collection,
                    Some(embedding_dim),
                    None,
                    weaviate_url,
                    &JsonValue::Null,
                ) {
                    report
                        .warnings
                        .push(format!("write_kg_binding(shared): {}", e));
                } else {
                    report.kg_bindings_inserted += 1;
                }
            }
            None => {
                let msg = format!(
                    "write_kg_binding(shared): skipped for project {} — the \
                     shared-KG collection could not be resolved from \
                     launcher.db (no app_state override, no orchestrator-root \
                     primary binding). Leaving the row ABSENT on purpose so \
                     the read-time resolvers own the fallback; a guessed row \
                     would outrank them permanently.",
                    project_id
                );
                tracing::warn!("[vct] populate_kg_bindings: {}", msg);
                report.warnings.push(msg);
            }
        }
    }
}

fn kg_binding_already_exists(db: &Db, project_id: &str, role: &str) -> bool {
    db.list_project_kg_bindings(project_id)
        .map(|rows| rows.iter().any(|r| r.role == role))
        .unwrap_or(false)
}

// ─── Codegraph binding ─────────────────────────────────────────────────

fn populate_codegraph_binding(
    project_id: &str,
    project_name: &str,
    db: &Db,
    report: &mut PopulateReport,
) {
    // Idempotence + stored-binding-wins: set_project_codegraph_binding upserts
    // ON CONFLICT(project_id) and would clobber the `enabled` flag. Pre-check
    // existence — preserving the toggle is the documented user-facing contract,
    // AND (R2) this early-return is what makes the derivation below run ONLY
    // for a project with NO stored binding. Existing installs' stored prefixes
    // are authoritative and are NEVER re-derived here, so switching the
    // derivation rule cannot re-prefix a live install's collections.
    if db
        .get_project_codegraph_binding(project_id)
        .ok()
        .flatten()
        .is_some()
    {
        return;
    }
    // v0.2.76 (R2): derive the code-graph collection PREFIX via
    // `canonical_class_prefix` — the underscore-PRESERVING rule the analyzer
    // stamps collections with (`analyze_code_graph.py::_sanitize_collection_prefix`
    // → canonical_class_prefix). The previous path derived via the KG-name
    // sanitizer (`write_codegraph_binding_from_name` →
    // `sanitize_kg_collection_local`), which DROPS underscores (`Camel_Case` →
    // `CamelCase`), so a project whose name contains an underscore got a
    // binding prefix that did not match its analyzer collections. Route through
    // the explicit-prefix writer (the same seam project_backfill.rs uses).
    let prefix = match crate::project_naming::canonical_class_prefix(project_name) {
        Ok(p) => p,
        Err(e) => {
            report.warnings.push(format!(
                "write_codegraph_binding: cannot derive canonical prefix from {:?}: {:?}",
                project_name, e
            ));
            return;
        }
    };
    if let Err(e) = crate::db::bindings_writer::write_codegraph_binding(
        db,
        project_id,
        &prefix,
        Some("codesage-large-v2"),
        Some(2048),
        None,
        None,
        true,
        &JsonValue::Null,
    ) {
        report
            .warnings
            .push(format!("write_codegraph_binding: {}", e));
    } else {
        report.codegraph_bindings_inserted += 1;
    }
}

// ─── Frontmatter parsing ───────────────────────────────────────────────

/// Minimal YAML-frontmatter scraper for the keys we care about
/// (`name`, `description`, `model`). Avoids pulling in `serde_yaml` for
/// what is a 5-key flat map. Handles:
///   - `key: value`
///   - `key: "quoted value"`
///   - `key: 'quoted value'`
/// Skips nested mappings and lists (we don't need them).
fn parse_frontmatter(content: &str) -> std::collections::HashMap<String, String> {
    let mut out = std::collections::HashMap::new();
    let trimmed = content.trim_start();
    if !trimmed.starts_with("---") {
        return out;
    }
    // Skip first `---` marker line.
    let after_first = match trimmed.split_once('\n') {
        Some((_, rest)) => rest,
        None => return out,
    };
    // Find closing `---` on its own line.
    let end_idx = match find_closing_marker(after_first) {
        Some(i) => i,
        None => return out,
    };
    let block = &after_first[..end_idx];

    for raw_line in block.lines() {
        let line = raw_line.trim_end();
        // Skip nested-mapping lines (start with whitespace) and list items.
        if line.is_empty()
            || line.starts_with(' ')
            || line.starts_with('\t')
            || line.starts_with('-')
        {
            continue;
        }
        if let Some((k, v)) = line.split_once(':') {
            let key = k.trim();
            // Skip keys we don't use to keep the map small.
            if !matches!(key, "name" | "description" | "model") {
                continue;
            }
            let val = v.trim();
            // Strip optional matching quotes.
            let unquoted = strip_matching_quotes(val);
            out.insert(key.to_string(), unquoted.to_string());
        }
    }
    out
}

fn find_closing_marker(s: &str) -> Option<usize> {
    let mut idx = 0usize;
    for line in s.split_inclusive('\n') {
        let stripped = line.trim_end_matches('\n').trim_end_matches('\r');
        if stripped.trim() == "---" {
            return Some(idx);
        }
        idx += line.len();
    }
    None
}

fn strip_matching_quotes(s: &str) -> &str {
    let bytes = s.as_bytes();
    if bytes.len() >= 2
        && ((bytes[0] == b'"' && bytes[bytes.len() - 1] == b'"')
            || (bytes[0] == b'\'' && bytes[bytes.len() - 1] == b'\''))
    {
        &s[1..s.len() - 1]
    } else {
        s
    }
}

// ═══════════════════════════════════════════════════════════════════════
// Tests
// ═══════════════════════════════════════════════════════════════════════

#[cfg(test)]
mod tests {
    use super::*;
    use crate::db::models::ProjectHost;

    /// A DB holding just the project under test — no orchestrator-root row,
    /// so the shared-KG name cannot be resolved. Models a standalone-binary
    /// install (or the moment before the launcher's first boot sweep).
    fn make_db_with_project_only(project_id: &str, name: &str) -> Db {
        let db = Db::open_in_memory().expect("in-memory db");
        let slug = db.generate_unique_slug(name).unwrap();
        // Platform-aware placeholder folder path. Stored only as a string
        // in the projects table; never touches disk.
        let folder = if cfg!(windows) { r"C:\tmp\x" } else { "/tmp/x" };
        db.insert_project(project_id, name, folder, ProjectHost::Base, &slug)
            .unwrap();
        db
    }

    /// The default fixture: the project under test PLUS the orchestrator-root
    /// row and its primary KG binding.
    ///
    /// v0.2.92 W12 — the root row is now part of the baseline fixture because
    /// it is part of every real machine: `ensure_orchestrator_root_kg_binding`
    /// seeds it on every launcher boot, pointer-derived. Since v0.2.92 the
    /// shared binding is RESOLVED from it rather than guessed from a
    /// constant, so a fixture without it models an install that cannot name
    /// its own shared KG — which is a real state, but not the default one.
    /// The seeded name is the canonical pointer's value, whose default on a
    /// fresh DB is the bundled shared name, so every pre-v0.2.92 expectation
    /// in these tests is unchanged (and now holds for the right reason).
    fn make_db_with_project(project_id: &str, name: &str) -> Db {
        let db = make_db_with_project_only(project_id, name);
        let collection = db.get_orchestrator_root_kg_collection().unwrap();
        seed_orchestrator_root(&db, &collection);
        db
    }

    /// Seed the orchestrator-root project + its PRIMARY KG binding — the
    /// machine's source of truth for the shared-KG name.
    fn seed_orchestrator_root(db: &Db, collection: &str) {
        let folder = if cfg!(windows) {
            r"C:\tmp\orchroot"
        } else {
            "/tmp/orchroot"
        };
        db.insert_project(
            "root-id",
            "VibeCoded Orchestrator",
            folder,
            ProjectHost::OrchestratorRoot,
            "orchestrator-root",
        )
        .unwrap();
        crate::db::bindings_writer::write_kg_binding(
            db,
            "root-id",
            "primary",
            collection,
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
    }

    fn shared_binding_of(db: &Db, project_id: &str) -> Option<String> {
        db.list_project_kg_bindings(project_id)
            .unwrap()
            .into_iter()
            .find(|b| b.role == "shared")
            .map(|b| b.collection_name)
    }

    // ─── v0.2.92 W12 (Fix 1) — the shared-KG binding row ─────────────

    /// ACT: the shared row is written from the DB-resolved name, not from
    /// the bundled last-resort constant. On a re-pointed install the two
    /// differ, and persisting the constant is what minted the phantom.
    #[test]
    fn shared_binding_is_resolved_from_launcher_db_not_a_constant() {
        // A re-pointed install: the machine's shared KG is NOT the bundled
        // constant. That divergence is what the old code could not express.
        let db = make_db_with_project_only("p1", "Proj");
        seed_orchestrator_root(&db, "VCODev_KnowledgeGraph");

        let mut report = PopulateReport::default();
        populate_kg_bindings("p1", "Proj", &db, &mut report);

        assert_eq!(
            shared_binding_of(&db, "p1").as_deref(),
            Some("VCODev_KnowledgeGraph"),
            "the shared row must name the machine's real shared KG"
        );
    }

    /// ACT (the honest-failure half): nothing resolves ⇒ NO row. A missing
    /// row falls through to the read-time resolvers, which are correct; a
    /// guessed row outranks them forever, because every reader is
    /// binding-first.
    #[test]
    fn shared_binding_is_absent_when_nothing_resolves() {
        // No orchestrator-root project, no app_state override.
        let db = make_db_with_project_only("p1", "Proj");

        let mut report = PopulateReport::default();
        populate_kg_bindings("p1", "Proj", &db, &mut report);

        assert_eq!(
            shared_binding_of(&db, "p1"),
            None,
            "an unresolvable shared-KG name must leave NO row behind"
        );
        assert!(
            report
                .warnings
                .iter()
                .any(|w| w.contains("shared") && w.contains("could not be resolved")),
            "the skip must be reported, not silent: {:?}",
            report.warnings
        );
        // The primary row is unaffected — one leg failing must not take the
        // other down.
        assert!(
            db.list_project_kg_bindings("p1")
                .unwrap()
                .iter()
                .any(|b| b.role == "primary"),
            "primary binding must still be seeded"
        );
    }

    /// LEAVE-ALONE: an existing shared row is never rewritten here, even
    /// when the resolver would produce a different name. The existence gate
    /// is what protects a user's / a heal's choice.
    #[test]
    fn existing_shared_binding_is_left_alone() {
        let db = make_db_with_project_only("p1", "Proj");
        seed_orchestrator_root(&db, "VCODev_KnowledgeGraph");
        crate::db::bindings_writer::write_kg_binding(
            &db,
            "p1",
            "shared",
            "UserPicked_KnowledgeGraph",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();

        let mut report = PopulateReport::default();
        populate_kg_bindings("p1", "Proj", &db, &mut report);

        assert_eq!(
            shared_binding_of(&db, "p1").as_deref(),
            Some("UserPicked_KnowledgeGraph"),
            "re-running populate must not overwrite an existing shared row"
        );
    }

    fn write_agent_file(dir: &Path, file_name: &str, frontmatter: &str, body: &str) {
        let p = dir.join(file_name);
        let content = format!("---\n{}\n---\n{}\n", frontmatter, body);
        std::fs::write(p, content).unwrap();
    }

    fn write_skill_dir(skills_dir: &Path, name: &str, frontmatter: &str) {
        let d = skills_dir.join(name);
        std::fs::create_dir_all(&d).unwrap();
        let content = format!("---\n{}\n---\n# {}\n", frontmatter, name);
        std::fs::write(d.join("SKILL.md"), content).unwrap();
    }

    /// The bundle engine's record of what it shipped into `folder`: a
    /// `.vco-manifest.json` whose `files` map lists exactly `shipped` (the
    /// real file also carries a hash + template source per key; populate
    /// reads the keys only).
    fn write_shipped_manifest(folder: &Path, shipped: &[&str]) {
        let files: serde_json::Map<String, JsonValue> = shipped
            .iter()
            .map(|rel| {
                (
                    (*rel).to_string(),
                    serde_json::json!({ "sha256": "0".repeat(64), "source": "templates/x" }),
                )
            })
            .collect();
        std::fs::create_dir_all(folder.join(".claude")).unwrap();
        std::fs::write(
            folder.join(".claude").join(".vco-manifest.json"),
            serde_json::json!({ "schema_version": 1, "files": files, "packs": {} }).to_string(),
        )
        .unwrap();
    }

    fn scratch_dir(tag: &str) -> std::path::PathBuf {
        let p = std::env::temp_dir().join(format!(
            "vct-populate-{}-{}",
            tag,
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&p).unwrap();
        p
    }

    // ─── frontmatter ────────────────────────────────────────────────

    #[test]
    fn frontmatter_parses_canonical_keys() {
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        let raw = "---\nname: example-agent\ndescription: writes code\nmodel: sonnet\ntools: Read, Write\n---\n# body\n";
        let fm = parse_frontmatter(raw);
        assert_eq!(fm.get("name").map(String::as_str), Some("example-agent"));
        assert_eq!(
            fm.get("description").map(String::as_str),
            Some("writes code")
        );
        assert_eq!(fm.get("model").map(String::as_str), Some("sonnet"));
        // tools is filtered out (not a recognised key).
        assert!(!fm.contains_key("tools"));
    }

    #[test]
    fn frontmatter_handles_quoted_values() {
        let raw = "---\nname: \"my agent\"\ndescription: 'with apostrophes'\n---\n";
        let fm = parse_frontmatter(raw);
        assert_eq!(fm.get("name").map(String::as_str), Some("my agent"));
        assert_eq!(
            fm.get("description").map(String::as_str),
            Some("with apostrophes")
        );
    }

    #[test]
    fn frontmatter_skips_nested_mappings() {
        // Mirrors a real-world agent file with mcpServers nested config.
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        let raw = "---\nname: example-agent\nmodel: sonnet\nmcpServers:\n  orchestrator-tools:\n    command: /bin/python\n---\n";
        let fm = parse_frontmatter(raw);
        assert_eq!(fm.get("name").map(String::as_str), Some("example-agent"));
        assert_eq!(fm.get("model").map(String::as_str), Some("sonnet"));
        // mcpServers is filtered + nested keys are skipped (start with whitespace).
        assert!(!fm.contains_key("mcpServers"));
        assert!(!fm.contains_key("command"));
    }

    #[test]
    fn frontmatter_no_block_returns_empty() {
        let fm = parse_frontmatter("# just a heading\n");
        assert!(fm.is_empty());
    }

    // ─── populate_agents ────────────────────────────────────────────

    #[test]
    fn populate_agents_inserts_one_row_per_md() {
        let folder = scratch_dir("agents-basic");
        let claude = folder.join(".claude");
        let agents_dir = claude.join("agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        write_agent_file(
            &agents_dir,
            "example-agent.md",
            "name: example-agent\ndescription: writes code\nmodel: sonnet",
            "# Example agent",
        );
        write_agent_file(
            &agents_dir,
            "tester.md",
            "name: tester\ndescription: writes tests\nmodel: haiku",
            "# Tester",
        );
        // Non-md file should be ignored.
        std::fs::write(agents_dir.join("README"), "ignore me").unwrap();

        let db = make_db_with_project("p1", "P One");
        let report = populate_project_state_from_filesystem("p1", "P One", &folder, &db);

        assert_eq!(report.agents_inserted, 2);
        let rows = db.list_project_agents("p1").unwrap();
        assert_eq!(rows.len(), 2);
        let names: Vec<&str> = rows.iter().map(|a| a.agent_name.as_str()).collect();
        assert!(names.contains(&"example-agent"));
        assert!(names.contains(&"tester"));
        let example_agent = rows
            .iter()
            .find(|a| a.agent_name == "example-agent")
            .unwrap();
        assert_eq!(example_agent.model.as_deref(), Some("sonnet"));
        // v0.2.112: this fixture folder has no bundle manifest, so nothing
        // in it was shipped — the agent is the project's own.
        assert_eq!(example_agent.source, "project");
        assert!(example_agent.enabled);
        assert!(example_agent
            .file_path
            .as_deref()
            .unwrap_or("")
            .ends_with("example-agent.md"));

        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_agents_falls_back_to_filename_when_no_frontmatter_name() {
        let folder = scratch_dir("agents-noname");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        // No frontmatter at all.
        std::fs::write(agents_dir.join("planner.md"), "# Planner agent\n").unwrap();

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(report.agents_inserted, 1);
        let rows = db.list_project_agents("p1").unwrap();
        assert_eq!(rows[0].agent_name, "planner");

        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── v0.2.22 item #18: README/index/template .md files must not register as agents ──

    /// `populate_agents` must skip `.claude/agents/README.md` — the file
    /// documents the directory, has no frontmatter, and was historically
    /// registered as a phantom agent named "README" with model=None.
    /// Regression guard: confirms the scanner walks past README and
    /// returns the same row count as if README didn't exist.
    #[test]
    fn populate_agents_skips_readme_md() {
        let folder = scratch_dir("agents-readme-skip");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        write_agent_file(
            &agents_dir,
            "example-agent.md",
            "name: example-agent\nmodel: sonnet",
            "# Example agent",
        );
        // README.md sibling — documents the directory, NOT an agent.
        std::fs::write(
            agents_dir.join("README.md"),
            "# Agents\n\nThis directory contains agent definitions.\n",
        )
        .unwrap();

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        // Only `example-agent` is registered, NOT README.
        assert_eq!(
            report.agents_inserted, 1,
            "README.md must not count as an inserted agent"
        );
        let rows = db.list_project_agents("p1").unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].agent_name, "example-agent");
        assert!(
            !rows
                .iter()
                .any(|a| a.agent_name.eq_ignore_ascii_case("readme")),
            "README must not appear in the agents list"
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    /// Case-insensitive skip — `Readme.md`, `README.MD`, `readme.md` all
    /// land at the same documentation file on case-insensitive filesystems
    /// (Windows / default macOS HFS+ / APFS). The blocklist matches on the
    /// lowercased stem so every variant is skipped.
    #[test]
    fn populate_agents_skips_readme_case_insensitive() {
        let folder = scratch_dir("agents-readme-case");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        write_agent_file(
            &agents_dir,
            "example-agent.md",
            "name: example-agent\nmodel: sonnet",
            "# Example agent",
        );
        // Some Linux filesystems will keep BOTH if the OS is
        // case-sensitive — write a single file with mixed case that
        // demonstrates the blocklist matches lowercase.
        std::fs::write(agents_dir.join("Readme.md"), "# Docs").unwrap();

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        assert_eq!(report.agents_inserted, 1);
        let rows = db.list_project_agents("p1").unwrap();
        assert!(!rows
            .iter()
            .any(|a| a.agent_name.eq_ignore_ascii_case("readme")));

        std::fs::remove_dir_all(&folder).ok();
    }

    /// Index.md / template.md are also skipped — these are placeholder
    /// files some bundles ship to seed the directory structure but
    /// they're not agents.
    #[test]
    fn populate_agents_skips_index_and_template_md() {
        let folder = scratch_dir("agents-index-skip");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        write_agent_file(
            &agents_dir,
            "example-agent.md",
            "name: example-agent\nmodel: sonnet",
            "",
        );
        std::fs::write(agents_dir.join("index.md"), "# index").unwrap();
        std::fs::write(agents_dir.join("TEMPLATE.md"), "# template").unwrap();

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        assert_eq!(report.agents_inserted, 1);
        let rows = db.list_project_agents("p1").unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].agent_name, "example-agent");

        std::fs::remove_dir_all(&folder).ok();
    }

    /// Real agents whose name contains "readme" as a substring must NOT
    /// be skipped — the blocklist matches the FULL stem, not a substring.
    /// e.g. `readme-bot.md` is a hypothetical real agent and should still
    /// land in the DB.
    #[test]
    fn populate_agents_only_skips_exact_stems_not_substrings() {
        let folder = scratch_dir("agents-readme-substring");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        write_agent_file(
            &agents_dir,
            "readme-bot.md",
            "name: readme-bot\nmodel: haiku",
            "# RB",
        );

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(report.agents_inserted, 1);
        let rows = db.list_project_agents("p1").unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].agent_name, "readme-bot");

        std::fs::remove_dir_all(&folder).ok();
    }

    /// Legacy state cleanup: if a previous populate run registered a
    /// phantom "README" agent (before the v0.2.22 fix), the NEXT run
    /// must DELETE that row, not just skip re-registering it. Otherwise
    /// existing user databases never clear the phantom row. The fix
    /// proactively calls `unregister_project_agent` on the blocklisted
    /// stem variants whenever it encounters a blocklisted file.
    #[test]
    fn populate_agents_cleans_up_legacy_readme_row() {
        let folder = scratch_dir("agents-readme-cleanup");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        write_agent_file(
            &agents_dir,
            "example-agent.md",
            "name: example-agent\nmodel: sonnet",
            "",
        );
        std::fs::write(agents_dir.join("README.md"), "# Docs").unwrap();

        let db = make_db_with_project("p1", "P");

        // Simulate a legacy "README" row inserted by a pre-fix populate
        // (file_path points at README.md, model=None, source=bundled).
        let readme_path = agents_dir.join("README.md").to_string_lossy().to_string();
        db.register_project_agent(
            "p1",
            "README",
            "bundled",
            None,
            None,
            Some(&readme_path),
            &serde_json::json!({"description": ""}),
        )
        .unwrap();
        // Confirm the phantom row exists pre-cleanup.
        assert!(db
            .list_project_agents("p1")
            .unwrap()
            .iter()
            .any(|a| a.agent_name == "README"));

        // Run populate — it should DELETE the phantom row AND register example-agent.
        let _ = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        let rows = db.list_project_agents("p1").unwrap();
        assert!(
            !rows
                .iter()
                .any(|a| a.agent_name.eq_ignore_ascii_case("readme")),
            "legacy README row must be cleaned up after populate"
        );
        assert!(rows.iter().any(|a| a.agent_name == "example-agent"));

        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── v0.2.101 §7.4: bundled-row prune (retired items vanish) ────
    //
    // Populate used to UPSERT only: an agent whose file a bundle update
    // deleted (retirement, --remove-pack) kept its row forever as a
    // phantom GUI listing. The prune deletes source='bundled' rows whose
    // files are gone from BOTH locations — and NOTHING else.

    /// ACT: bundled agent row + file deleted from disk → re-populate
    /// removes the row.
    #[test]
    fn prune_removes_bundled_agent_row_whose_file_vanished() {
        let folder = scratch_dir("prune-agent-gone");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        write_agent_file(
            &agents_dir,
            "retired-agent.md",
            "name: retired-agent\nmodel: sonnet",
            "",
        );
        write_agent_file(&agents_dir, "keeper.md", "name: keeper\nmodel: sonnet", "");
        // Both agents are SHIPPED ones: their rows are `bundled`.
        write_shipped_manifest(
            &folder,
            &[".claude/agents/retired-agent.md", ".claude/agents/keeper.md"],
        );

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(db.list_project_agents("p1").unwrap().len(), 2);

        // The bundle update deletes the retired agent's file.
        std::fs::remove_file(agents_dir.join("retired-agent.md")).unwrap();

        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        let rows = db.list_project_agents("p1").unwrap();
        assert_eq!(
            rows.len(),
            1,
            "the retired agent's row must be pruned, got: {:?}",
            rows.iter().map(|a| &a.agent_name).collect::<Vec<_>>()
        );
        assert_eq!(rows[0].agent_name, "keeper");
        assert_eq!(report.agents_pruned, 1);

        std::fs::remove_dir_all(&folder).ok();
    }

    /// LEAVE-ALONE: a user-source row with a missing file is NEVER pruned
    /// (user/project/paid-module rows are the user's, not VCO's).
    #[test]
    fn prune_keeps_user_source_row_with_missing_file() {
        let folder = scratch_dir("prune-user-row");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        write_agent_file(&agents_dir, "keeper.md", "name: keeper\nmodel: sonnet", "");

        let db = make_db_with_project("p1", "P");
        // A user-authored agent registered with NO file on disk (the GUI
        // Register form creates exactly this shape).
        db.register_project_agent(
            "p1",
            "my-own-agent",
            "user",
            None,
            None,
            None,
            &serde_json::json!({"description": ""}),
        )
        .unwrap();

        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(report.agents_pruned, 0);
        let rows = db.list_project_agents("p1").unwrap();
        assert!(
            rows.iter().any(|a| a.agent_name == "my-own-agent"),
            "user rows must survive the prune: {:?}",
            rows.iter().map(|a| &a.agent_name).collect::<Vec<_>>()
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    /// LEAVE-ALONE: a bundled row whose item the user DISABLED — the file
    /// now lives in `agents.disabled/` and the row (enabled=0) must
    /// survive, or the user's disable choice loses its DB side.
    #[test]
    fn prune_keeps_bundled_row_of_disabled_item() {
        let folder = scratch_dir("prune-disabled");
        let agents_dir = folder.join(".claude/agents");
        let disabled_dir = folder.join(".claude/agents.disabled");
        std::fs::create_dir_all(&agents_dir).unwrap();
        std::fs::create_dir_all(&disabled_dir).unwrap();
        write_agent_file(&agents_dir, "foo.md", "name: foo\nmodel: sonnet", "");

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        // The user disables foo via the GUI: file moves to .disabled/, row
        // stays with enabled=0.
        db.set_project_agent_enabled("p1", "foo", false).unwrap();
        std::fs::rename(agents_dir.join("foo.md"), disabled_dir.join("foo.md")).unwrap();

        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(report.agents_pruned, 0);
        let rows = db.list_project_agents("p1").unwrap();
        let foo = rows
            .iter()
            .find(|a| a.agent_name == "foo")
            .expect("row kept");
        assert!(!foo.enabled, "the disable toggle must survive re-populate");

        std::fs::remove_dir_all(&folder).ok();
    }

    /// LEAVE-ALONE (frontmatter-name divergence): a bundled agent whose
    /// `name:` differs from its file stem is kept while its FILE exists,
    /// via the row's recorded `file_path` (the name-derived paths would
    /// find nothing).
    #[test]
    fn prune_keeps_agent_whose_frontmatter_name_differs_from_stem() {
        let folder = scratch_dir("prune-fm-name");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        write_agent_file(
            &agents_dir,
            "file-stem.md",
            "name: frontmatter-name\nmodel: sonnet",
            "",
        );

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        // Row is keyed `frontmatter-name`; the file is `file-stem.md`.
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(report.agents_pruned, 0);
        assert!(
            db.list_project_agents("p1")
                .unwrap()
                .iter()
                .any(|a| a.agent_name == "frontmatter-name"),
            "a live agent with a divergent frontmatter name must not be pruned"
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    /// ACT (skills mirror): bundled skill row + skill dir deleted → row
    /// pruned; a disabled skill dir keeps its row.
    #[test]
    fn prune_removes_bundled_skill_row_whose_dir_vanished() {
        let folder = scratch_dir("prune-skill-gone");
        let skills_dir = folder.join(".claude/skills");
        let disabled_dir = folder.join(".claude/skills.disabled");
        std::fs::create_dir_all(&skills_dir).unwrap();
        std::fs::create_dir_all(&disabled_dir).unwrap();
        write_skill_dir(&skills_dir, "retired-skill", "name: retired-skill");
        write_skill_dir(&skills_dir, "disabled-skill", "name: disabled-skill");
        write_skill_dir(&disabled_dir, "disabled-skill", "name: disabled-skill");
        write_shipped_manifest(
            &folder,
            &[".claude/skills/retired-skill/SKILL.md"],
        );

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(db.list_project_skills("p1").unwrap().len(), 1);
        // Register the disabled skill's row the way the GUI flow does.
        db.register_project_skill(
            "p1",
            "disabled-skill",
            "bundled",
            None,
            None,
            Some(
                &disabled_dir
                    .join("disabled-skill")
                    .join("SKILL.md")
                    .to_string_lossy(),
            ),
            &serde_json::json!({"description": ""}),
        )
        .unwrap();

        // The bundle update removes the retired skill (enabled side only).
        std::fs::remove_dir_all(skills_dir.join("retired-skill")).unwrap();

        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(report.skills_pruned, 1);
        let rows = db.list_project_skills("p1").unwrap();
        assert_eq!(rows.len(), 1, "only the disabled skill's row remains");
        assert_eq!(rows[0].skill_name, "disabled-skill");

        std::fs::remove_dir_all(&folder).ok();
    }

    /// A wholesale-deleted `.claude/agents/` dir still prunes (the
    /// read_dir-failure arm must not skip the prune).
    #[test]
    fn prune_runs_even_when_agents_dir_is_missing() {
        let folder = scratch_dir("prune-dir-gone");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        write_agent_file(&agents_dir, "foo.md", "name: foo\nmodel: sonnet", "");
        write_shipped_manifest(&folder, &[".claude/agents/foo.md"]);

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(db.list_project_agents("p1").unwrap().len(), 1);

        std::fs::remove_dir_all(&agents_dir).unwrap();
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(report.agents_pruned, 1);
        assert!(db.list_project_agents("p1").unwrap().is_empty());

        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── bundled_row_is_live: the pure prune decision, direct (SF-1) ───
    //
    // The doc promises the leave-alone cases are testable without a DB —
    // these drive the decision function itself (TRUE = keep, FALSE =
    // prunable), so an accidental inversion of the predicate fails HERE
    // before it can hide behind a DB-mediated test.

    #[test]
    fn live_decision_false_when_nothing_exists() {
        let folder = scratch_dir("live-nothing");
        std::fs::create_dir_all(folder.join(".claude/agents")).unwrap();
        assert!(!bundled_row_is_live("ghost", None, &folder));
        assert!(!bundled_row_is_live(
            "ghost",
            Some(&folder.join(".claude/agents/ghost.md").to_string_lossy()),
            &folder
        ));
        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn live_decision_true_for_enabled_location() {
        let folder = scratch_dir("live-enabled");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        write_agent_file(&agents_dir, "foo.md", "name: foo\nmodel: sonnet", "");
        assert!(bundled_row_is_live("foo", None, &folder));
        std::fs::remove_dir_all(&folder).ok();
    }

    /// The disabled side alone keeps the row (the user's disable choice
    /// must not lose its DB side).
    #[test]
    fn live_decision_true_for_disabled_location_only() {
        let folder = scratch_dir("live-disabled");
        let disabled_dir = folder.join(".claude/agents.disabled");
        std::fs::create_dir_all(&disabled_dir).unwrap();
        write_agent_file(&disabled_dir, "foo.md", "name: foo\nmodel: sonnet", "");
        assert!(bundled_row_is_live("foo", None, &folder));
        std::fs::remove_dir_all(&folder).ok();
    }

    /// A live recorded `file_path` keeps the row even when the row's NAME
    /// derives nothing (frontmatter `name:` ≠ file stem).
    #[test]
    fn live_decision_true_via_recorded_file_path() {
        let folder = scratch_dir("live-filepath");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        write_agent_file(
            &agents_dir,
            "file-stem.md",
            "name: frontmatter-name\nmodel: sonnet",
            "",
        );
        let fp = agents_dir
            .join("file-stem.md")
            .to_string_lossy()
            .to_string();
        assert!(bundled_row_is_live("frontmatter-name", Some(&fp), &folder));
        std::fs::remove_dir_all(&folder).ok();
    }

    /// SF-2: a divergent-name row whose file was moved to `.disabled/`
    /// out-of-band, with `file_path` still pointing at the (now gone)
    /// enabled path — the file_path-DERIVED stem must keep the row.
    #[test]
    fn live_decision_true_via_file_path_derived_disabled_stem() {
        let folder = scratch_dir("live-derived-disabled");
        let agents_dir = folder.join(".claude/agents");
        let disabled_dir = folder.join(".claude/agents.disabled");
        std::fs::create_dir_all(&agents_dir).unwrap();
        std::fs::create_dir_all(&disabled_dir).unwrap();
        // The file USED to live here (that's what file_path recorded)…
        let stale_enabled = agents_dir
            .join("file-stem.md")
            .to_string_lossy()
            .to_string();
        // …but an out-of-band move put it on the disabled side under its
        // stem, and the row is keyed by its frontmatter name.
        write_agent_file(
            &disabled_dir,
            "file-stem.md",
            "name: frontmatter-name\nmodel: sonnet",
            "",
        );
        assert!(
            bundled_row_is_live("frontmatter-name", Some(&stale_enabled), &folder),
            "the file_path-derived stem (file-stem) must find the disabled-side copy"
        );
        std::fs::remove_dir_all(&folder).ok();
    }

    /// SF-2 skills arm: a skill row keyed by frontmatter `name:` whose dir
    /// lives (disabled side) under the stem recorded in `file_path`'s
    /// PARENT directory name.
    #[test]
    fn live_decision_true_via_file_path_parent_dir_for_skills() {
        let folder = scratch_dir("live-derived-skill");
        let disabled_skills = folder.join(".claude/skills.disabled");
        std::fs::create_dir_all(disabled_skills.join("dir-stem")).unwrap();
        std::fs::write(
            disabled_skills.join("dir-stem").join("SKILL.md"),
            "---\nname: fm-skill\n---\n# x\n",
        )
        .unwrap();
        let stale_fp = folder
            .join(".claude")
            .join("skills")
            .join("dir-stem")
            .join("SKILL.md")
            .to_string_lossy()
            .to_string();
        assert!(bundled_row_is_live("fm-skill", Some(&stale_fp), &folder));
        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── v0.2.22 item #19: warn when bundled agent .md has no model field ──

    /// When a bundled agent's frontmatter omits the `model:` line, the
    /// scanner writes `model=None` to the DB which the GUI renders as
    /// `—`. That's a valid render (model is genuinely missing) but
    /// almost always indicates a stale user bundle. The scanner emits
    /// a warning in `report.warnings` so the user can correlate.
    /// (v0.2.112: the fixture is a SHIPPED agent — the manifest lists it —
    /// because only a shipped one draws the warning; see
    /// `populate_labels_and_warns_only_shipped_agents_and_skills`.)
    #[test]
    fn populate_agents_warns_when_model_missing_from_frontmatter() {
        let folder = scratch_dir("agents-no-model");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        write_agent_file(
            &agents_dir,
            "stale-bundle.md",
            "name: stale-bundle\ndescription: bundle without model",
            "# body",
        );
        write_shipped_manifest(&folder, &[".claude/agents/stale-bundle.md"]);

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        // Registration still succeeds — missing model is non-fatal.
        assert_eq!(report.agents_inserted, 1);
        let rows = db.list_project_agents("p1").unwrap();
        assert_eq!(rows[0].agent_name, "stale-bundle");
        assert!(rows[0].model.is_none());

        // BUT a warning is emitted naming the agent and pointing at
        // the stale-bundle remedy.
        let has_warning = report.warnings.iter().any(|w| {
            w.contains("stale-bundle")
                && w.contains("no `model:` frontmatter")
                && w.contains("Update bundle")
        });
        assert!(
            has_warning,
            "expected warning about missing model: line, got: {:?}",
            report.warnings
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    /// Mirror of the agent test for skills — when SKILL.md omits the
    /// `model:` line, populate emits a warning AND registers with
    /// `model=None`.
    #[test]
    fn populate_skills_warns_when_model_missing_from_frontmatter() {
        let folder = scratch_dir("skills-no-model");
        let skills_dir = folder.join(".claude/skills");
        std::fs::create_dir_all(&skills_dir).unwrap();
        write_skill_dir(
            &skills_dir,
            "stale-skill",
            "name: stale-skill\ndescription: no model field",
        );
        write_shipped_manifest(&folder, &[".claude/skills/stale-skill/SKILL.md"]);

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        assert_eq!(report.skills_inserted, 1);
        let rows = db.list_project_skills("p1").unwrap();
        assert!(rows[0].model.is_none());
        assert_eq!(rows[0].source, "bundled");

        let has_warning = report.warnings.iter().any(|w| {
            w.contains("stale-skill")
                && w.contains("no `model:` frontmatter")
                && w.contains("Update bundle")
        });
        assert!(
            has_warning,
            "expected warning about missing skill model: line, got: {:?}",
            report.warnings
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── v0.2.112: the shipped set decides `bundled` and the warning ─────

    /// ACT + LEAVE-ALONE: one shipped skill and one project skill (both
    /// without `model:`), same for agents. Only the shipped ones are
    /// `bundled`; the project's own are `project`; only the shipped ones
    /// draw the "no `model:`" warning — "re-propagate the bundle" is no
    /// remedy for a file the project itself owns.
    #[test]
    fn populate_labels_and_warns_only_shipped_agents_and_skills() {
        let folder = scratch_dir("shipped-set");
        let agents_dir = folder.join(".claude/agents");
        let skills_dir = folder.join(".claude/skills");
        std::fs::create_dir_all(&agents_dir).unwrap();
        std::fs::create_dir_all(&skills_dir).unwrap();
        write_agent_file(
            &agents_dir,
            "shipped-agent.md",
            "name: shipped-agent\ndescription: shipped, no model",
            "# body",
        );
        write_agent_file(
            &agents_dir,
            "own-agent.md",
            "name: own-agent\ndescription: the project's own, no model",
            "# body",
        );
        write_skill_dir(&skills_dir, "shipped-skill", "name: shipped-skill");
        write_skill_dir(&skills_dir, "own-skill", "name: own-skill");
        write_shipped_manifest(
            &folder,
            &[
                ".claude/agents/shipped-agent.md",
                ".claude/skills/shipped-skill/SKILL.md",
            ],
        );

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        assert_eq!(report.agents_inserted, 2);
        assert_eq!(report.skills_inserted, 2);
        let source_of = |name: &str| {
            db.list_project_agents("p1")
                .unwrap()
                .iter()
                .find(|a| a.agent_name == name)
                .map(|a| a.source.clone())
                .or_else(|| {
                    db.list_project_skills("p1")
                        .unwrap()
                        .iter()
                        .find(|s| s.skill_name == name)
                        .map(|s| s.source.clone())
                })
                .unwrap_or_else(|| panic!("no row for {}", name))
        };
        assert_eq!(source_of("shipped-agent"), "bundled");
        assert_eq!(source_of("shipped-skill"), "bundled");
        assert_eq!(source_of("own-agent"), "project");
        assert_eq!(source_of("own-skill"), "project");

        let model_warnings: Vec<&String> = report
            .warnings
            .iter()
            .filter(|w| w.contains("no `model:` frontmatter"))
            .collect();
        assert!(
            model_warnings.iter().any(|w| w.contains("bundled agent shipped-agent ")),
            "the shipped agent must be warned about: {:?}",
            report.warnings
        );
        assert!(
            model_warnings
                .iter()
                .any(|w| w.contains("bundled skill shipped-skill ")),
            "the shipped skill must be warned about: {:?}",
            report.warnings
        );
        assert_eq!(
            model_warnings.len(),
            2,
            "only the two shipped files may warn: {:?}",
            report.warnings
        );
        assert!(
            !report.warnings.iter().any(|w| w.contains("own-agent")),
            "the project's own agent must not be warned about: {:?}",
            report.warnings
        );
        assert!(
            !report.warnings.iter().any(|w| w.contains("own-skill")),
            "the project's own skill must not be warned about: {:?}",
            report.warnings
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    /// LEAVE-ALONE: a manifest that is present but unreadable is evidence
    /// neither way — rows keep the label they always had (`bundled`), so a
    /// parse error never relabels VCO's own files as the project's.
    #[test]
    fn unreadable_manifest_keeps_the_bundled_label() {
        let folder = scratch_dir("shipped-set-unreadable");
        let skills_dir = folder.join(".claude/skills");
        std::fs::create_dir_all(&skills_dir).unwrap();
        write_skill_dir(&skills_dir, "some-skill", "name: some-skill\nmodel: haiku");
        std::fs::create_dir_all(folder.join(".claude")).unwrap();
        std::fs::write(
            folder.join(".claude").join(".vco-manifest.json"),
            "{ not json",
        )
        .unwrap();

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);

        let rows = db.list_project_skills("p1").unwrap();
        assert_eq!(rows[0].skill_name, "some-skill");
        assert_eq!(rows[0].source, "bundled");
        std::fs::remove_dir_all(&folder).ok();
    }

    /// LEAVE-ALONE: a manifest that parses but carries no `files` OBJECT is as
    /// unreadable as one that does not parse — it names nothing as shipped, so
    /// it must not relabel VCO's own files as the project's.
    #[test]
    fn manifest_without_a_files_object_keeps_the_bundled_label() {
        for manifest in ["{}", r#"{"files": []}"#, "[]"] {
            let folder = scratch_dir("shipped-set-no-files");
            let skills_dir = folder.join(".claude/skills");
            write_skill_dir(&skills_dir, "some-skill", "name: some-skill\nmodel: haiku");
            std::fs::write(folder.join(".claude").join(".vco-manifest.json"), manifest).unwrap();

            let db = make_db_with_project("p1", "P");
            populate_project_state_from_filesystem("p1", "P", &folder, &db);

            let rows = db.list_project_skills("p1").unwrap();
            assert_eq!(rows[0].source, "bundled", "manifest {}", manifest);
            std::fs::remove_dir_all(&folder).ok();
        }
    }

    // ─── v0.2.112: the project's own items leave with their file ─────────

    /// ACT: an own agent and an own skill, with a manifest that does not list
    /// them and with NO manifest at all (a project the bundle never ran in:
    /// nothing is shipped, every file is the project's own). Deleting the
    /// file removes the row on the next populate.
    #[test]
    fn prune_removes_own_agent_and_skill_rows_whose_files_vanished() {
        for bundled_project in [true, false] {
            let folder = scratch_dir("prune-own-gone");
            let agents_dir = folder.join(".claude/agents");
            let skills_dir = folder.join(".claude/skills");
            std::fs::create_dir_all(&agents_dir).unwrap();
            write_agent_file(&agents_dir, "own-agent.md", "name: own-agent", "");
            write_skill_dir(&skills_dir, "own-skill", "name: own-skill");
            if bundled_project {
                write_shipped_manifest(&folder, &[".claude/agents/other.md"]);
            }

            let db = make_db_with_project("p1", "P");
            let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
            assert_eq!(db.list_project_agents("p1").unwrap()[0].source, "project");
            assert_eq!(db.list_project_skills("p1").unwrap()[0].source, "project");
            assert!(
                !report.warnings.iter().any(|w| w.contains("no `model:`")),
                "own files draw no bundle warning: {:?}",
                report.warnings
            );

            std::fs::remove_file(agents_dir.join("own-agent.md")).unwrap();
            std::fs::remove_dir_all(skills_dir.join("own-skill")).unwrap();
            let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

            assert_eq!((report.agents_pruned, report.skills_pruned), (1, 1));
            assert!(db.list_project_agents("p1").unwrap().is_empty());
            assert!(db.list_project_skills("p1").unwrap().is_empty());
            std::fs::remove_dir_all(&folder).ok();
        }
    }

    /// LEAVE-ALONE: an own agent and an own skill the user DISABLED (their
    /// files sit on the disabled side) keep their rows and the toggle.
    #[test]
    fn prune_keeps_own_items_the_user_disabled() {
        let folder = scratch_dir("prune-own-disabled");
        let agents_dir = folder.join(".claude/agents");
        let skills_dir = folder.join(".claude/skills");
        std::fs::create_dir_all(&agents_dir).unwrap();
        write_agent_file(&agents_dir, "own-agent.md", "name: own-agent", "");
        write_skill_dir(&skills_dir, "own-skill", "name: own-skill");
        write_shipped_manifest(&folder, &[".claude/agents/other.md"]);

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        db.set_project_agent_enabled_with_folder("p1", "own-agent", false, &folder)
            .unwrap();
        db.set_project_skill_enabled_with_folder("p1", "own-skill", false, &folder)
            .unwrap();
        assert!(!agents_dir.join("own-agent.md").exists());
        assert!(!skills_dir.join("own-skill").exists());

        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        assert_eq!((report.agents_pruned, report.skills_pruned), (0, 0));
        let agents = db.list_project_agents("p1").unwrap();
        assert_eq!((agents[0].agent_name.as_str(), agents[0].enabled), ("own-agent", false));
        let skills = db.list_project_skills("p1").unwrap();
        assert_eq!((skills[0].skill_name.as_str(), skills[0].enabled), ("own-skill", false));
        std::fs::remove_dir_all(&folder).ok();
    }

    /// LEAVE-ALONE: rows populate did not write survive a missing file,
    /// whatever source they carry — `project` included (the Register form and
    /// the hub API accept it) — and so does a row populate wrote that was
    /// re-registered elsewhere since.
    #[test]
    fn prune_keeps_rows_registered_elsewhere_with_a_missing_file() {
        let folder = scratch_dir("prune-registered");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        write_agent_file(&agents_dir, "claimed.md", "name: claimed", "");
        let gone = folder.join(".claude/agents/gone.md").to_string_lossy().to_string();

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        let config = serde_json::json!({ "description": "mine" });
        for (name, source) in [
            ("claimed", "project"),
            ("reg-project", "project"),
            ("reg-user", "user"),
            ("reg-module", "paid-module"),
        ] {
            db.register_project_agent("p1", name, source, None, None, Some(&gone), &config)
                .unwrap();
            db.register_project_skill("p1", name, source, None, None, Some(&gone), &config)
                .unwrap();
        }
        std::fs::remove_file(agents_dir.join("claimed.md")).unwrap();

        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        assert_eq!((report.agents_pruned, report.skills_pruned), (0, 0));
        assert_eq!(db.list_project_agents("p1").unwrap().len(), 4);
        assert_eq!(db.list_project_skills("p1").unwrap().len(), 4);
        std::fs::remove_dir_all(&folder).ok();
    }

    /// Manifest keys can be Windows-shaped (`packs.py` compares them POSIX);
    /// a backslash key must still match the shipped file on every OS.
    #[test]
    fn windows_shaped_manifest_keys_match_a_shipped_file() {
        let folder = scratch_dir("shipped-set-win-keys");
        let skills_dir = folder.join(".claude/skills");
        std::fs::create_dir_all(&skills_dir).unwrap();
        write_skill_dir(&skills_dir, "some-skill", "name: some-skill\nmodel: haiku");
        write_shipped_manifest(&folder, &[".claude\\skills\\some-skill\\SKILL.md"]);

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);

        let rows = db.list_project_skills("p1").unwrap();
        assert_eq!(rows[0].source, "bundled");
        std::fs::remove_dir_all(&folder).ok();
    }

    /// Conversely: an agent with `model: haiku` in frontmatter must NOT
    /// produce the missing-model warning AND the registered row must
    /// have `model = Some("haiku")` — pinning the IPC-layer contract
    /// the GUI's `{a.model ?? '—'}` template relies on.
    /// Regression guard for v0.2.22 item #19's IPC contract.
    #[test]
    fn populate_agents_with_model_serializes_through_to_list() {
        let folder = scratch_dir("agents-with-model");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        // The exact shape from production: model + effort + tools (the
        // last two MUST not interfere with the model extraction).
        // Neutral fixture name (`code-graph-updater` was a real agent
        // retired in v0.2.101 — a synthetic row must not read as one).
        write_agent_file(
            &agents_dir,
            "example-agent.md",
            "name: example-agent\ndescription: example fixture\ntools: Read, Bash, Grep, Glob\nmodel: haiku\neffort: high",
            "# Example",
        );

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        assert_eq!(report.agents_inserted, 1);
        // No missing-model warning.
        assert!(
            !report
                .warnings
                .iter()
                .any(|w| w.contains("no `model:` frontmatter")),
            "model is present; no warning expected, got: {:?}",
            report.warnings
        );

        // The row's model is Some("haiku") — survives the upsert.
        let rows = db.list_project_agents("p1").unwrap();
        assert_eq!(rows[0].agent_name, "example-agent");
        assert_eq!(rows[0].model.as_deref(), Some("haiku"));

        // Pin the IPC contract — serialize the row exactly as the Tauri
        // command does and verify the JSON carries `"model":"haiku"`.
        // This is the regression guard for the screenshot bug ("model
        // is correct in DB but `—` in GUI").
        let json = serde_json::to_string(&rows[0]).unwrap();
        assert!(
            json.contains("\"model\":\"haiku\""),
            "IPC JSON must carry model=\"haiku\", got: {}",
            json
        );
        // And ensure no null sneaks in.
        assert!(
            !json.contains("\"model\":null"),
            "IPC JSON must not carry model=null for an agent with model: haiku, got: {}",
            json
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── populate_skills ────────────────────────────────────────────

    #[test]
    fn populate_skills_inserts_one_per_skill_dir() {
        let folder = scratch_dir("skills-basic");
        let skills_dir = folder.join(".claude/skills");
        std::fs::create_dir_all(&skills_dir).unwrap();
        write_skill_dir(
            &skills_dir,
            "architect",
            "name: architect\ndescription: design",
        );
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        write_skill_dir(
            &skills_dir,
            "example-skill",
            "name: example-skill\ndescription: test-first",
        );
        // Dir without SKILL.md must be ignored.
        std::fs::create_dir_all(skills_dir.join("not-a-skill")).unwrap();

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        assert_eq!(report.skills_inserted, 2);
        let rows = db.list_project_skills("p1").unwrap();
        assert_eq!(rows.len(), 2);
        let names: Vec<&str> = rows.iter().map(|s| s.skill_name.as_str()).collect();
        assert!(names.contains(&"architect"));
        assert!(names.contains(&"example-skill"));

        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── populate_disabled_tests (Wave 2 D: don't-resurrect-disabled) ──
    //
    // Subagent D contract: `populate_project_state_from_filesystem`
    // must NOT silently register an agent or skill that has a
    // `.disabled/` companion on disk. The companion encodes the
    // user's explicit disable choice (set by the launcher GUI via
    // `set_project_agent_enabled` / `set_project_skill_enabled`,
    // which moves the file into `.claude/{agents,skills}.disabled/`).
    //
    // Three scenarios per kind:
    //   1. Fresh project: file in `agents/` (no `.disabled/` sibling)
    //      → registered normally.
    //   2. Disabled-only: file ONLY in `agents.disabled/`
    //      → naturally skipped (populate iterates `agents/`).
    //   3. Both: file in BOTH locations (corrupt state)
    //      → registration SKIPPED + warning emitted. The `.disabled/`
    //      copy is untouched (we never write to FS in this code path).

    mod populate_disabled_tests {
        use super::*;

        // ─── Agents ────────────────────────────────────────────────

        #[test]
        fn fresh_project_registers_agent_normally() {
            let folder = scratch_dir("disable-agent-fresh");
            let agents_dir = folder.join(".claude/agents");
            std::fs::create_dir_all(&agents_dir).unwrap();
            write_agent_file(&agents_dir, "foo.md", "name: foo\nmodel: sonnet", "");

            let db = make_db_with_project("p1", "P");
            let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

            assert_eq!(report.agents_inserted, 1);
            let rows = db.list_project_agents("p1").unwrap();
            assert_eq!(rows.len(), 1);
            assert_eq!(rows[0].agent_name, "foo");
            assert!(rows[0].enabled);

            std::fs::remove_dir_all(&folder).ok();
        }

        #[test]
        fn disabled_only_agent_is_naturally_skipped() {
            // Simulates the post-disable state: launcher moved
            // `agents/foo.md` → `agents.disabled/foo.md`. Populate
            // iterates `agents/`, which is now empty for that file,
            // so no row is inserted. The `.disabled/` copy survives
            // populate untouched.
            let folder = scratch_dir("disable-agent-disabled-only");
            let agents_dir = folder.join(".claude/agents");
            let disabled_dir = folder.join(".claude/agents.disabled");
            std::fs::create_dir_all(&agents_dir).unwrap();
            std::fs::create_dir_all(&disabled_dir).unwrap();
            // Put a file ONLY in the disabled directory.
            write_agent_file(&disabled_dir, "foo.md", "name: foo\nmodel: sonnet", "");

            let db = make_db_with_project("p1", "P");
            let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

            // Zero agents registered — the file isn't in `agents/`.
            assert_eq!(report.agents_inserted, 0);
            assert_eq!(db.list_project_agents("p1").unwrap().len(), 0);
            // The `.disabled/` file is still on disk.
            assert!(
                disabled_dir.join("foo.md").exists(),
                "populate must not touch the .disabled/ copy"
            );
            // And the enabled-side file did NOT reappear.
            assert!(
                !agents_dir.join("foo.md").exists(),
                "populate must never resurrect a file into agents/"
            );

            std::fs::remove_dir_all(&folder).ok();
        }

        #[test]
        fn agent_present_in_both_locations_is_skipped_with_warning() {
            // Corrupt state: file in BOTH `agents/foo.md` AND
            // `agents.disabled/foo.md`. The don't-resurrect guard
            // skips registration and emits a warning so the user
            // can clean up (the FS-disable migration in
            // `vct-launcher-core::db::project_state` handles this
            // case automatically on launcher startup).
            let folder = scratch_dir("disable-agent-both");
            let agents_dir = folder.join(".claude/agents");
            let disabled_dir = folder.join(".claude/agents.disabled");
            std::fs::create_dir_all(&agents_dir).unwrap();
            std::fs::create_dir_all(&disabled_dir).unwrap();
            write_agent_file(&agents_dir, "foo.md", "name: foo\nmodel: sonnet", "");
            write_agent_file(&disabled_dir, "foo.md", "name: foo\nmodel: sonnet", "");

            let db = make_db_with_project("p1", "P");
            let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

            // Skipped — the disabled companion wins.
            assert_eq!(report.agents_inserted, 0);
            assert!(db.list_project_agents("p1").unwrap().is_empty());
            // Both files survive populate (no FS mutation in this code path).
            assert!(agents_dir.join("foo.md").exists());
            assert!(disabled_dir.join("foo.md").exists());
            // Warning surfaced for user/operator visibility.
            assert!(
                report
                    .warnings
                    .iter()
                    .any(|w| w.contains("foo") && w.contains("agents.disabled/")),
                "expected both-locations warning for agent foo, got: {:?}",
                report.warnings
            );

            std::fs::remove_dir_all(&folder).ok();
        }

        // ─── Skills (whole directories) ────────────────────────────

        #[test]
        fn fresh_project_registers_skill_normally() {
            let folder = scratch_dir("disable-skill-fresh");
            let skills_dir = folder.join(".claude/skills");
            std::fs::create_dir_all(&skills_dir).unwrap();
            // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
            write_skill_dir(
                &skills_dir,
                "example-skill",
                "name: example-skill\nmodel: sonnet",
            );

            let db = make_db_with_project("p1", "P");
            let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

            assert_eq!(report.skills_inserted, 1);
            let rows = db.list_project_skills("p1").unwrap();
            assert_eq!(rows.len(), 1);
            assert_eq!(rows[0].skill_name, "example-skill");

            std::fs::remove_dir_all(&folder).ok();
        }

        #[test]
        fn disabled_only_skill_is_naturally_skipped() {
            let folder = scratch_dir("disable-skill-disabled-only");
            let skills_dir = folder.join(".claude/skills");
            let disabled_dir = folder.join(".claude/skills.disabled");
            std::fs::create_dir_all(&skills_dir).unwrap();
            std::fs::create_dir_all(&disabled_dir).unwrap();
            // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
            write_skill_dir(
                &disabled_dir,
                "example-skill",
                "name: example-skill\nmodel: sonnet",
            );

            let db = make_db_with_project("p1", "P");
            let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

            assert_eq!(report.skills_inserted, 0);
            assert_eq!(db.list_project_skills("p1").unwrap().len(), 0);
            assert!(
                disabled_dir.join("example-skill").join("SKILL.md").exists(),
                "populate must not touch the .disabled/ skill dir"
            );
            assert!(
                !skills_dir.join("example-skill").exists(),
                "populate must never resurrect a skill dir into skills/"
            );

            std::fs::remove_dir_all(&folder).ok();
        }

        #[test]
        fn skill_present_in_both_locations_is_skipped_with_warning() {
            let folder = scratch_dir("disable-skill-both");
            let skills_dir = folder.join(".claude/skills");
            let disabled_dir = folder.join(".claude/skills.disabled");
            std::fs::create_dir_all(&skills_dir).unwrap();
            std::fs::create_dir_all(&disabled_dir).unwrap();
            // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
            write_skill_dir(
                &skills_dir,
                "example-skill",
                "name: example-skill\nmodel: sonnet",
            );
            // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
            write_skill_dir(
                &disabled_dir,
                "example-skill",
                "name: example-skill\nmodel: sonnet",
            );

            let db = make_db_with_project("p1", "P");
            let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

            assert_eq!(report.skills_inserted, 0);
            assert!(db.list_project_skills("p1").unwrap().is_empty());
            assert!(skills_dir.join("example-skill").join("SKILL.md").exists());
            assert!(disabled_dir.join("example-skill").join("SKILL.md").exists());
            assert!(
                report
                    .warnings
                    .iter()
                    .any(|w| w.contains("example-skill") && w.contains("skills.disabled/")),
                "expected both-locations warning for skill example-skill, got: {:?}",
                report.warnings
            );

            std::fs::remove_dir_all(&folder).ok();
        }
    }

    // ─── populate_hooks ─────────────────────────────────────────────

    #[test]
    fn populate_hooks_reads_settings_json() {
        let folder = scratch_dir("hooks-basic");
        let claude = folder.join(".claude");
        std::fs::create_dir_all(&claude).unwrap();
        let settings = serde_json::json!({
            "hooks": {
                "PostToolUse": [
                    {
                        "matcher": "Edit(*.py)",
                        "hooks": [
                            {"type": "command", "command": "ruff check --fix", "timeout": 5},
                            {"type": "command", "command": "pyright", "background": true}
                        ]
                    }
                ],
                "PostCompact": [
                    {
                        "hooks": [
                            {"type": "command", "command": "bash hooks/post-compact.sh", "timeout": 10}
                        ]
                    }
                ]
            }
        });
        std::fs::write(
            claude.join("settings.json"),
            serde_json::to_string_pretty(&settings).unwrap(),
        )
        .unwrap();

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        // 2 PostToolUse hooks + 1 PostCompact = 3
        assert_eq!(report.hooks_inserted, 3);
        let rows = db.list_project_hooks("p1").unwrap();
        assert_eq!(rows.len(), 3);
        let ruff = rows
            .iter()
            .find(|h| h.command.contains("ruff"))
            .expect("ruff hook");
        assert_eq!(ruff.event, "PostToolUse");
        assert_eq!(ruff.matcher, "Edit(*.py)");
        // 5s in settings.json → 5000ms in DB.
        assert_eq!(ruff.timeout_ms, Some(5_000));
        assert_eq!(ruff.source, "project");

        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_hooks_missing_settings_json_no_warning() {
        let folder = scratch_dir("hooks-nosettings");
        std::fs::create_dir_all(folder.join(".claude")).unwrap();
        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(report.hooks_inserted, 0);
        // KG/codegraph still populate; only hooks are missing.
        assert!(
            report.warnings.is_empty(),
            "no warnings expected for missing settings.json: {:?}",
            report.warnings
        );
        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_hooks_corrupted_settings_warns_continues() {
        let folder = scratch_dir("hooks-corrupt");
        let claude = folder.join(".claude");
        std::fs::create_dir_all(&claude).unwrap();
        std::fs::write(claude.join("settings.json"), "{not json").unwrap();
        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(report.hooks_inserted, 0);
        assert!(report
            .warnings
            .iter()
            .any(|w| w.contains("settings.json") && w.contains("parse error")));
        // KG/codegraph still landed (independent of settings.json).
        assert_eq!(report.kg_bindings_inserted, 2);
        assert_eq!(report.codegraph_bindings_inserted, 1);
        std::fs::remove_dir_all(&folder).ok();
    }

    /// v0.2.97 (R4 F32h) ACT. RED before: a comment or trailing comma — valid
    /// for Claude Code — failed the strict parse and the mirror stayed empty.
    /// Now the ONE JSONC reader (`hooks_settings list --with-items`) mirrors
    /// the same rows, timeouts and per-item config as the strict walk.
    #[test]
    fn populate_hooks_mirrors_a_jsonc_settings_file() {
        let folder = scratch_dir("hooks-jsonc");
        let claude = folder.join(".claude");
        std::fs::create_dir_all(&claude).unwrap();
        let jsonc = r#"{
  // the user's own note
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Edit(*.py)",
        "hooks": [
          {"type": "command", "command": "ruff check --fix", "timeout": 5},
          {"type": "command", "command": "pyright", "background": true},
        ]
      }
    ],
    "Stop": [ { "hooks": [ {"type": "command", "command": "bash hooks/notify.sh"} ] } ],
  },
}
"#;
        std::fs::write(claude.join("settings.json"), jsonc).unwrap();
        assert!(
            serde_json::from_str::<JsonValue>(jsonc).is_err(),
            "fixture must be JSONC"
        );

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(report.hooks_inserted, 3, "warnings: {:?}", report.warnings);
        let rows = db.list_project_hooks("p1").unwrap();
        let ruff = rows
            .iter()
            .find(|h| h.command.contains("ruff"))
            .expect("ruff");
        assert_eq!(
            (ruff.event.as_str(), ruff.matcher.as_str()),
            ("PostToolUse", "Edit(*.py)")
        );
        assert_eq!(ruff.timeout_ms, Some(5_000));
        let pyright = rows
            .iter()
            .find(|h| h.command == "pyright")
            .expect("pyright");
        assert_eq!(
            pyright.config.get("background"),
            Some(&serde_json::json!(true))
        );
        let stop = rows.iter().find(|h| h.event == "Stop").expect("Stop");
        assert_eq!(stop.matcher, "");
        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_hooks_keeps_exec_form_windows_hooks_distinct() {
        let folder = scratch_dir("hooks-exec-form");
        let claude = folder.join(".claude");
        std::fs::create_dir_all(&claude).unwrap();
        let body = serde_json::json!({
            "hooks": {
                "SessionStart": [{
                    "matcher": "startup",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "powershell.exe",
                            "args": ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", "${CLAUDE_PROJECT_DIR}/.claude/hooks/ensure-containers.ps1"],
                            "timeout": 15,
                            "async": true
                        },
                        {
                            "type": "command",
                            "command": "powershell.exe",
                            "args": ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", "${CLAUDE_PROJECT_DIR}/.claude/hooks/context-size-check.ps1"],
                            "timeout": 10
                        }
                    ]
                }]
            }
        });
        std::fs::write(claude.join("settings.json"), body.to_string()).unwrap();

        let db = make_db_with_project("p1", "P");
        let report = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        assert_eq!(report.hooks_inserted, 2, "warnings: {:?}", report.warnings);
        let rows = db.list_project_hooks("p1").unwrap();
        assert_eq!(
            rows.len(),
            2,
            "exec-form hooks must NOT collide on bare powershell.exe"
        );
        assert!(rows
            .iter()
            .any(|h| h.command.contains("ensure-containers.ps1")));
        assert!(rows
            .iter()
            .any(|h| h.command.contains("context-size-check.ps1")));
        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── KG / codegraph defaults ────────────────────────────────────

    #[test]
    fn populate_kg_bindings_writes_primary_and_shared() {
        let folder = scratch_dir("kg");
        let db = make_db_with_project("p1", "Acme");
        let report = populate_project_state_from_filesystem("p1", "Acme", &folder, &db);
        assert_eq!(report.kg_bindings_inserted, 2);

        let bindings = db.list_project_kg_bindings("p1").unwrap();
        assert_eq!(bindings.len(), 2);
        let primary = bindings.iter().find(|b| b.role == "primary").unwrap();
        assert_eq!(primary.collection_name, "Acme_KnowledgeGraph");
        // W6-J: the retired `embedding_model` column is never written — a
        // fresh populate leaves it NULL (the column stays in the schema;
        // existing values are never dropped). Red against the pre-W6-J
        // `Some("qwen3-embedding:0.6b")` seed.
        let stored_model: Option<String> = db
            .lock()
            .query_row(
                "SELECT embedding_model FROM project_kg_bindings \
                 WHERE project_id = 'p1' AND role = 'primary'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(stored_model, None);
        assert_eq!(primary.embedding_dim, Some(1024));
        // SE-4 red-proof (7): the binding records no Weaviate URL — the
        // machine row is where Weaviate is reached. Red against the
        // `http://localhost:8081` literal this writer snapshotted.
        assert_eq!(primary.weaviate_url, None);
        let shared = bindings.iter().find(|b| b.role == "shared").unwrap();
        assert_eq!(
            shared.collection_name,
            "VibeCodedOrchestrator_KnowledgeGraph"
        );
        assert_eq!(shared.weaviate_url, None);

        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── PR-3 Commit 2: kg_collection_access auto-population ──────────

    #[test]
    fn populate_kg_collection_access_grants_own_and_shared() {
        let folder = scratch_dir("kg-access-default");
        let db = make_db_with_project("p1", "Acme");
        let report = populate_project_state_from_filesystem("p1", "Acme", &folder, &db);

        // 3 default rows: own primary (write), own dev (write), shared (WRITE).
        // v0.2.49 Step F SB2 (L2-SB1): shared default flipped read→write
        // to align with `resolve_default_access_level`'s F-2a output +
        // Step D's force-upgrade migration target.
        assert_eq!(report.kg_access_rows_inserted, 3);

        let access = db.kg_list_access("p1").unwrap();
        let by_collection: std::collections::HashMap<&str, &str> = access
            .iter()
            .map(|(c, l)| (c.as_str(), l.as_str()))
            .collect();
        assert_eq!(by_collection.get("Acme_KnowledgeGraph"), Some(&"write"));
        assert_eq!(by_collection.get("Acme_Development"), Some(&"write"));
        assert_eq!(
            by_collection.get("VibeCodedOrchestrator_KnowledgeGraph"),
            Some(&"write"),
            "v0.2.49 Step F SB2: shared default is 'write' (was 'read' pre-fix)"
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_kg_collection_access_idempotent_preserves_user_level() {
        // The user explicitly downgrades the shared collection to "none",
        // then re-populates. The level must survive — default-grant should
        // not run on a (project, collection) that already has a row.
        let folder = scratch_dir("kg-access-preserve");
        let db = make_db_with_project("p1", "Acme");
        populate_project_state_from_filesystem("p1", "Acme", &folder, &db);

        // User downgrades shared collection.
        db.kg_set_access("p1", "VibeCodedOrchestrator_KnowledgeGraph", "none")
            .unwrap();
        // User upgrades own dev to write (was already write — confirm
        // it stays write after re-run).
        db.kg_set_access("p1", "Acme_Development", "write").unwrap();

        // Re-run.
        let report = populate_project_state_from_filesystem("p1", "Acme", &folder, &db);
        // No new rows inserted — every default already exists.
        assert_eq!(report.kg_access_rows_inserted, 0);

        let access = db.kg_list_access("p1").unwrap();
        let by_collection: std::collections::HashMap<&str, &str> = access
            .iter()
            .map(|(c, l)| (c.as_str(), l.as_str()))
            .collect();
        // User's downgrade survived re-populate.
        assert_eq!(
            by_collection.get("VibeCodedOrchestrator_KnowledgeGraph"),
            Some(&"none"),
            "user-set 'none' must NOT be reset to default 'read'"
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_kg_collection_access_runs_for_empty_project_folder() {
        // Even when `.claude/` doesn't exist, default access rows must
        // be written — otherwise the bundle install (which lands later)
        // can't read its own KG.
        let folder = scratch_dir("kg-access-empty");
        let db = make_db_with_project("p1", "Empty");
        let report = populate_project_state_from_filesystem("p1", "Empty", &folder, &db);
        assert_eq!(report.kg_access_rows_inserted, 3);
        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_codegraph_binding_uses_sanitized_prefix() {
        let folder = scratch_dir("cg");
        let db = make_db_with_project("p1", "my project name");
        let report = populate_project_state_from_filesystem("p1", "my project name", &folder, &db);
        assert_eq!(report.codegraph_bindings_inserted, 1);
        let cg = db.get_project_codegraph_binding("p1").unwrap().unwrap();
        // canonical_class_prefix PascalCases whitespace-separated words.
        assert_eq!(cg.collection_prefix, "MyProjectName");
        assert_eq!(cg.embedding_model.as_deref(), Some("codesage-large-v2"));
        assert_eq!(cg.embedding_dim, Some(2048));
        assert!(cg.enabled);
        std::fs::remove_dir_all(&folder).ok();
    }

    /// v0.2.76 (R2): a project name containing an underscore must derive its
    /// code-graph prefix via `canonical_class_prefix` (underscore-PRESERVING —
    /// what the analyzer stamps), NOT the KG sanitizer (which DROPS
    /// underscores). Pre-fix `Camel_Case` bound to `CamelCase` and mismatched
    /// its `Camel_Case_CodeFunction` analyzer collections.
    #[test]
    fn populate_codegraph_binding_preserves_underscore_prefix() {
        let folder = scratch_dir("cg-underscore");
        let db = make_db_with_project("p1", "Camel_Case");
        let report = populate_project_state_from_filesystem("p1", "Camel_Case", &folder, &db);
        assert_eq!(report.codegraph_bindings_inserted, 1);
        let cg = db.get_project_codegraph_binding("p1").unwrap().unwrap();
        assert_eq!(
            cg.collection_prefix, "Camel_Case",
            "code-graph prefix must preserve underscores (canonical_class_prefix), \
             not drop them (KG sanitizer)"
        );
        std::fs::remove_dir_all(&folder).ok();
    }

    /// v0.2.76 (R2 leave-alone): a project with a STORED code-graph binding
    /// (e.g. an existing install whose prefix was derived under the old rule)
    /// is NEVER re-derived — the early-return preserves it. This is what stops
    /// the derivation change from re-prefixing live installs.
    #[test]
    fn populate_codegraph_binding_leaves_existing_stored_prefix_untouched() {
        let folder = scratch_dir("cg-stored");
        let db = make_db_with_project("p1", "Camel_Case");
        // Simulate an existing install whose stored prefix used the OLD
        // (underscore-dropping) rule.
        db.set_project_codegraph_binding(
            "p1",
            "CamelCase", // stale-rule prefix already on disk
            Some("codesage-large-v2"),
            Some(2048),
            None,
            None,
            true,
            &JsonValue::Null,
        )
        .unwrap();
        let report = populate_project_state_from_filesystem("p1", "Camel_Case", &folder, &db);
        // No new binding inserted (the stored one wins).
        assert_eq!(report.codegraph_bindings_inserted, 0);
        let cg = db.get_project_codegraph_binding("p1").unwrap().unwrap();
        assert_eq!(
            cg.collection_prefix, "CamelCase",
            "an existing stored prefix must be preserved, never re-derived"
        );
        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── Idempotence ────────────────────────────────────────────────

    #[test]
    fn double_run_does_not_duplicate_rows() {
        let folder = scratch_dir("idem");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        write_agent_file(
            &agents_dir,
            "example-agent.md",
            "name: example-agent\nmodel: sonnet",
            "# example-agent",
        );
        let skills_dir = folder.join(".claude/skills");
        std::fs::create_dir_all(&skills_dir).unwrap();
        write_skill_dir(&skills_dir, "architect", "name: architect");
        let claude = folder.join(".claude");
        std::fs::write(
            claude.join("settings.json"),
            serde_json::json!({
                "hooks": {"PostToolUse": [{"hooks":[{"type":"command","command":"echo"}]}]}
            })
            .to_string(),
        )
        .unwrap();

        let db = make_db_with_project("p1", "P");
        let _ = populate_project_state_from_filesystem("p1", "P", &folder, &db);
        let _ = populate_project_state_from_filesystem("p1", "P", &folder, &db);

        let agents = db.list_project_agents("p1").unwrap();
        assert_eq!(agents.len(), 1, "agents must not duplicate on re-run");
        let skills = db.list_project_skills("p1").unwrap();
        assert_eq!(skills.len(), 1, "skills must not duplicate");
        let hooks = db.list_project_hooks("p1").unwrap();
        assert_eq!(hooks.len(), 1, "hooks must not duplicate");
        let kg = db.list_project_kg_bindings("p1").unwrap();
        assert_eq!(kg.len(), 2, "kg bindings must not duplicate");

        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn re_run_preserves_user_disabled_flag_for_agents() {
        let folder = scratch_dir("preserve-agent");
        let agents_dir = folder.join(".claude/agents");
        std::fs::create_dir_all(&agents_dir).unwrap();
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        write_agent_file(
            &agents_dir,
            "example-agent.md",
            "name: example-agent\nmodel: sonnet",
            "",
        );

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        // User disables it via the GUI.
        db.set_project_agent_enabled("p1", "example-agent", false)
            .unwrap();
        // Re-run populate (e.g. user re-onboards the project).
        populate_project_state_from_filesystem("p1", "P", &folder, &db);

        let agents = db.list_project_agents("p1").unwrap();
        assert_eq!(agents.len(), 1);
        assert!(
            !agents[0].enabled,
            "user's disabled flag must survive re-populate"
        );
        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn re_run_preserves_user_disabled_flag_for_skills() {
        let folder = scratch_dir("preserve-skill");
        let skills_dir = folder.join(".claude/skills");
        std::fs::create_dir_all(&skills_dir).unwrap();
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        write_skill_dir(&skills_dir, "example-skill", "name: example-skill");

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        db.set_project_skill_enabled("p1", "example-skill", false)
            .unwrap();
        populate_project_state_from_filesystem("p1", "P", &folder, &db);

        let skills = db.list_project_skills("p1").unwrap();
        assert!(!skills[0].enabled);
        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn re_run_preserves_user_disabled_flag_for_hooks() {
        let folder = scratch_dir("preserve-hook");
        let claude = folder.join(".claude");
        std::fs::create_dir_all(&claude).unwrap();
        std::fs::write(
            claude.join("settings.json"),
            serde_json::json!({
                "hooks": {"PostToolUse": [{"matcher": "*", "hooks":[{"type":"command","command":"echo"}]}]}
            })
            .to_string(),
        )
        .unwrap();

        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        let hooks = db.list_project_hooks("p1").unwrap();
        let hook_id = hooks[0].id;
        db.set_project_hook_enabled(hook_id, false).unwrap();
        populate_project_state_from_filesystem("p1", "P", &folder, &db);

        let hooks = db.list_project_hooks("p1").unwrap();
        assert_eq!(hooks.len(), 1);
        assert!(
            !hooks[0].enabled,
            "user's disabled flag must survive on hooks too"
        );
        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── CLAUDE.md Dev Constraint #8(a) regression pin ──────────────
    //
    // Multi-row breadth test: when a user disables MULTIPLE rows across
    // ALL THREE shapes (agents, skills, hooks) and the populate helper
    // runs a second time (the install-bundle --update launcher flow
    // re-hits this code path on the next launcher boot for un-seeded
    // projects + the orchestrator-root ensure_orchestrator_root path
    // calls it on every boot), every disabled row must remain disabled,
    // AND no other row may have been incidentally flipped from enabled
    // to disabled (or vice-versa).
    //
    // The pre-existing single-row tests
    // (`re_run_preserves_user_disabled_flag_for_{agents,skills,hooks}`)
    // each cover one shape with one disabled row. This test pins the
    // contract for the realistic multi-row case the user runs into
    // (disable several agents they don't use + a couple skills + one
    // hook they don't want firing) and confirms the populate pass is
    // surgical, not bulk-resetting.
    //
    // Why this is the right pin for #8(a): the constraint says
    // "user-editable settings survive every update path". The
    // population path uses SQL `ON CONFLICT DO UPDATE SET` clauses
    // that intentionally omit the `enabled` column (agents/skills/hooks
    // share that pattern via `register_project_*` in
    // `db/project_state.rs`). If a future refactor adds `enabled =
    // excluded.enabled` to any of those upserts, this test catches it.
    #[test]
    fn re_run_preserves_3_agents_2_skills_1_hook_disabled_together() {
        let folder = scratch_dir("preserve-multi");
        let claude = folder.join(".claude");
        let agents_dir = claude.join("agents");
        let skills_dir = claude.join("skills");
        std::fs::create_dir_all(&agents_dir).unwrap();
        std::fs::create_dir_all(&skills_dir).unwrap();

        // 5 agents — we'll disable 3, leave 2 enabled.
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        for n in &[
            "example-agent",
            "planner",
            "tester",
            "reviewer",
            "architect",
        ] {
            write_agent_file(
                &agents_dir,
                &format!("{}.md", n),
                &format!("name: {}\nmodel: sonnet", n),
                "# body",
            );
        }
        // 4 skills — we'll disable 2, leave 2 enabled.
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        for n in &["example-skill", "architect", "fix-issue", "context"] {
            write_skill_dir(&skills_dir, n, &format!("name: {}\nmodel: sonnet", n));
        }
        // 3 hooks — we'll disable 1, leave 2 enabled. The matcher+command
        // combo uniquely identifies the row (UNIQUE on
        // project_id/event/matcher/command).
        std::fs::write(
            claude.join("settings.json"),
            serde_json::json!({
                "hooks": {
                    "PostToolUse": [
                        {"matcher": "Edit(*)",  "hooks": [{"type": "command", "command": "hook-edit"}]},
                        {"matcher": "Write(*)", "hooks": [{"type": "command", "command": "hook-write"}]}
                    ],
                    "PreToolUse": [
                        {"matcher": "*", "hooks": [{"type": "command", "command": "hook-pre"}]}
                    ]
                }
            })
            .to_string(),
        )
        .unwrap();

        let db = make_db_with_project("p1", "MultiPreserve");

        // First populate — establish baseline.
        let r1 = populate_project_state_from_filesystem("p1", "MultiPreserve", &folder, &db);
        assert_eq!(r1.agents_inserted, 5, "baseline: 5 agents seeded");
        assert_eq!(r1.skills_inserted, 4, "baseline: 4 skills seeded");
        assert_eq!(r1.hooks_inserted, 3, "baseline: 3 hooks seeded");

        // User disables 3 agents, 2 skills, 1 hook via the GUI / DB.
        const DISABLED_AGENTS: [&str; 3] = ["example-agent", "tester", "architect"];
        const DISABLED_SKILLS: [&str; 2] = ["example-skill", "context"];
        for a in &DISABLED_AGENTS {
            db.set_project_agent_enabled("p1", a, false).unwrap();
        }
        for s in &DISABLED_SKILLS {
            db.set_project_skill_enabled("p1", s, false).unwrap();
        }
        // For hooks the API takes the id, not the name — look it up.
        let pre_hooks = db.list_project_hooks("p1").unwrap();
        let disabled_hook = pre_hooks
            .iter()
            .find(|h| h.command == "hook-pre")
            .expect("hook-pre seeded");
        db.set_project_hook_enabled(disabled_hook.id, false)
            .unwrap();
        let disabled_hook_id = disabled_hook.id;

        // Sanity snapshot pre-second-populate.
        let pre_agents = db.list_project_agents("p1").unwrap();
        let pre_skills = db.list_project_skills("p1").unwrap();
        let pre_hooks = db.list_project_hooks("p1").unwrap();
        assert_eq!(
            pre_agents.iter().filter(|a| !a.enabled).count(),
            3,
            "pre: exactly 3 agents disabled"
        );
        assert_eq!(
            pre_skills.iter().filter(|s| !s.enabled).count(),
            2,
            "pre: exactly 2 skills disabled"
        );
        assert_eq!(
            pre_hooks.iter().filter(|h| !h.enabled).count(),
            1,
            "pre: exactly 1 hook disabled"
        );

        // Second populate — same on-disk filesystem, simulating the next
        // launcher boot's populate sweep OR the orchestrator-root
        // ensure_orchestrator_root call.
        let r2 = populate_project_state_from_filesystem("p1", "MultiPreserve", &folder, &db);
        // Re-run reports hits because the upsert touches every row, but
        // the disabled flag must not have been clobbered. The exact
        // *_inserted counts include re-upsert hits in the underlying
        // helpers; we don't pin them here — the contract under test is
        // toggle preservation, not insert tallies.
        let _ = r2; // warnings are non-fatal; we don't assert on them.

        // ─── Contract pins ────────────────────────────────────────────
        // a) The 3 disabled agents are STILL disabled.
        let post_agents = db.list_project_agents("p1").unwrap();
        assert_eq!(post_agents.len(), 5, "agent row count unchanged");
        for name in &DISABLED_AGENTS {
            let row = post_agents
                .iter()
                .find(|a| a.agent_name == *name)
                .unwrap_or_else(|| panic!("agent {} must still exist", name));
            assert!(
                !row.enabled,
                "agent {} must remain disabled after re-populate, got enabled={}",
                name, row.enabled
            );
        }
        // b) The 2 OTHER agents stayed enabled (no incidental flip).
        for row in &post_agents {
            if !DISABLED_AGENTS.contains(&row.agent_name.as_str()) {
                assert!(
                    row.enabled,
                    "agent {} must remain enabled (was not in disabled set)",
                    row.agent_name
                );
            }
        }

        // c) The 2 disabled skills are STILL disabled.
        let post_skills = db.list_project_skills("p1").unwrap();
        assert_eq!(post_skills.len(), 4, "skill row count unchanged");
        for name in &DISABLED_SKILLS {
            let row = post_skills
                .iter()
                .find(|s| s.skill_name == *name)
                .unwrap_or_else(|| panic!("skill {} must still exist", name));
            assert!(
                !row.enabled,
                "skill {} must remain disabled after re-populate, got enabled={}",
                name, row.enabled
            );
        }
        // d) The 2 OTHER skills stayed enabled.
        for row in &post_skills {
            if !DISABLED_SKILLS.contains(&row.skill_name.as_str()) {
                assert!(
                    row.enabled,
                    "skill {} must remain enabled (was not in disabled set)",
                    row.skill_name
                );
            }
        }

        // e) The 1 disabled hook is STILL disabled.
        let post_hooks = db.list_project_hooks("p1").unwrap();
        assert_eq!(post_hooks.len(), 3, "hook row count unchanged");
        let post_disabled_hook = post_hooks
            .iter()
            .find(|h| h.id == disabled_hook_id)
            .expect("originally-disabled hook id must still exist");
        assert!(
            !post_disabled_hook.enabled,
            "hook id {} must remain disabled (command=hook-pre)",
            disabled_hook_id
        );
        // f) The 2 OTHER hooks stayed enabled.
        for row in &post_hooks {
            if row.id != disabled_hook_id {
                assert!(
                    row.enabled,
                    "hook id {} (command={}) must remain enabled",
                    row.id, row.command
                );
            }
        }

        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn re_run_preserves_codegraph_enabled_flag() {
        // The codegraph binding's UPSERT-on-conflict would clobber the
        // `enabled` column. populate must NOT call set when a row already
        // exists for this project.
        let folder = scratch_dir("preserve-cg");
        let db = make_db_with_project("p1", "P");
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        // Disable the codegraph binding (mimics user toggling it off).
        db.set_project_codegraph_binding(
            "p1",
            "P",
            Some("codesage-large-v2"),
            Some(2048),
            None,
            None,
            false,
            &JsonValue::Null,
        )
        .unwrap();
        // Re-run populate. The pre-check must short-circuit and leave
        // enabled=false.
        populate_project_state_from_filesystem("p1", "P", &folder, &db);
        let cg = db.get_project_codegraph_binding("p1").unwrap().unwrap();
        assert!(!cg.enabled, "codegraph enabled flag must be preserved");
        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── Empty-folder edge case ─────────────────────────────────────

    #[test]
    fn empty_project_folder_still_writes_kg_and_codegraph() {
        let folder = scratch_dir("empty");
        let db = make_db_with_project("p1", "Acme");
        let report = populate_project_state_from_filesystem("p1", "Acme", &folder, &db);
        assert_eq!(report.agents_inserted, 0);
        assert_eq!(report.skills_inserted, 0);
        assert_eq!(report.hooks_inserted, 0);
        assert_eq!(report.kg_bindings_inserted, 2);
        assert_eq!(report.codegraph_bindings_inserted, 1);
        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── MCP servers (migration 010, 2026-05-10) ───────────────────

    #[test]
    fn populate_mcp_servers_from_settings_json_flags_user_added() {
        // settings.json carries one bundled (weaviate-kg) and one
        // user-added (ecosystem-app-1-live) entry. Populate must flag them
        // correctly so the Custom MCP tab filters surface only the
        // user-added one.
        let folder = scratch_dir("mcp-settings");
        let claude = folder.join(".claude");
        std::fs::create_dir_all(&claude).unwrap();
        let settings = serde_json::json!({
            "mcpServers": {
                "weaviate-kg": {
                    "command": "/usr/bin/python3",
                    "args": ["-m", "weaviate_mcp.server"],
                    "env": {"LOCAL_MODELS_URL": "http://localhost:11435"}
                },
                "ecosystem-app-1-live": {
                    "command": "/usr/local/bin/ecosystem-app-1-live",
                    "args": []
                }
            }
        });
        std::fs::write(
            claude.join("settings.json"),
            serde_json::to_string_pretty(&settings).unwrap(),
        )
        .unwrap();

        let db = make_db_with_project("p1", "Acme");
        let report = populate_project_state_from_filesystem("p1", "Acme", &folder, &db);

        assert_eq!(report.mcp_servers_inserted, 2);
        let mcp = db.list_project_mcp_servers("p1").unwrap();
        assert_eq!(mcp.len(), 2);
        let by_name: std::collections::HashMap<
            &str,
            &crate::db::project_mcp_servers::ProjectMcpServer,
        > = mcp.iter().map(|m| (m.mcp_name.as_str(), m)).collect();
        let weaviate = by_name.get("weaviate-kg").expect("weaviate-kg row");
        assert!(!weaviate.is_user_added, "weaviate-kg is bundled");
        assert_eq!(weaviate.source, "bundled");
        assert_eq!(weaviate.command.as_deref(), Some("/usr/bin/python3"));
        assert_eq!(
            weaviate.source_file.as_deref(),
            Some(".claude/settings.json")
        );

        let ecosystem_app = by_name
            .get("ecosystem-app-1-live")
            .expect("ecosystem-app-1-live row");
        assert!(
            ecosystem_app.is_user_added,
            "ecosystem-app-1-live is user-added"
        );
        assert_eq!(ecosystem_app.source, "user");

        // Custom MCP tab feed surfaces only the user-added entry.
        let custom = db.list_user_added_mcp_servers("p1").unwrap();
        assert_eq!(custom.len(), 1);
        assert_eq!(custom[0].mcp_name, "ecosystem-app-1-live");

        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_mcp_servers_from_mcp_json_works_without_claude_dir() {
        // Project folder has `.mcp.json` at the top level but NO
        // `.claude/` subdirectory yet. The populate dispatcher's
        // empty-folder branch must still pick up MCP servers from
        // `.mcp.json`.
        let folder = scratch_dir("mcp-only-mcpjson");
        let mcp_json = serde_json::json!({
            "mcpServers": {
                "my-custom-mcp": {
                    "command": "/path/to/mcp",
                    "args": ["--port", "9000"]
                }
            }
        });
        std::fs::write(
            folder.join(".mcp.json"),
            serde_json::to_string_pretty(&mcp_json).unwrap(),
        )
        .unwrap();

        let db = make_db_with_project("p1", "Acme");
        let report = populate_project_state_from_filesystem("p1", "Acme", &folder, &db);

        assert_eq!(report.mcp_servers_inserted, 1);
        let rows = db.list_user_added_mcp_servers("p1").unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].mcp_name, "my-custom-mcp");
        assert_eq!(rows[0].source_file.as_deref(), Some(".mcp.json"));
        assert_eq!(rows[0].command.as_deref(), Some("/path/to/mcp"));

        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_mcp_servers_merges_settings_and_mcp_json() {
        // Both source files present with overlapping names — `.mcp.json`
        // wins (last-write semantics). Documents the precedence so the
        // Custom MCP tab matches Claude Code's own loader behaviour.
        let folder = scratch_dir("mcp-both-files");
        let claude = folder.join(".claude");
        std::fs::create_dir_all(&claude).unwrap();
        std::fs::write(
            claude.join("settings.json"),
            serde_json::json!({
                "mcpServers": {
                    "shared-name": {"command": "/from/settings.json"},
                    "settings-only": {"command": "/only/in/settings"}
                }
            })
            .to_string(),
        )
        .unwrap();
        std::fs::write(
            folder.join(".mcp.json"),
            serde_json::json!({
                "mcpServers": {
                    "shared-name": {"command": "/from/mcp.json"},
                    "mcp-only": {"command": "/only/in/mcp"}
                }
            })
            .to_string(),
        )
        .unwrap();

        let db = make_db_with_project("p1", "Acme");
        let report = populate_project_state_from_filesystem("p1", "Acme", &folder, &db);

        // 4 register calls: 2 from settings.json + 2 from .mcp.json. The
        // shared-name UPSERTs once, so the table has 3 distinct rows but
        // the inserted counter logs the call count.
        assert_eq!(report.mcp_servers_inserted, 4);
        let rows = db.list_project_mcp_servers("p1").unwrap();
        assert_eq!(rows.len(), 3);
        let shared = rows
            .iter()
            .find(|r| r.mcp_name == "shared-name")
            .expect("shared-name");
        assert_eq!(
            shared.command.as_deref(),
            Some("/from/mcp.json"),
            ".mcp.json should override settings.json"
        );
        assert_eq!(
            shared.source_file.as_deref(),
            Some(".mcp.json"),
            "source_file reflects the last write"
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_mcp_servers_idempotent_preserves_user_disable() {
        let folder = scratch_dir("mcp-idempotent");
        let claude = folder.join(".claude");
        std::fs::create_dir_all(&claude).unwrap();
        std::fs::write(
            claude.join("settings.json"),
            serde_json::json!({
                "mcpServers": {
                    "my-mcp": {"command": "x"}
                }
            })
            .to_string(),
        )
        .unwrap();

        let db = make_db_with_project("p1", "Acme");
        populate_project_state_from_filesystem("p1", "Acme", &folder, &db);
        // User disables it via the GUI.
        db.set_project_mcp_server_enabled("p1", "my-mcp", false)
            .unwrap();
        // Re-run populate — disabled flag must survive.
        populate_project_state_from_filesystem("p1", "Acme", &folder, &db);
        let rows = db.list_project_mcp_servers("p1").unwrap();
        assert_eq!(rows.len(), 1);
        assert!(
            !rows[0].enabled,
            "user's disabled flag must survive re-populate"
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_mcp_servers_no_settings_no_mcpjson_inserts_zero() {
        // Empty project folder — neither file exists. Populate must
        // simply insert zero rows and return zero warnings (a missing
        // file is not an error condition).
        let folder = scratch_dir("mcp-none");
        let db = make_db_with_project("p1", "Acme");
        let report = populate_project_state_from_filesystem("p1", "Acme", &folder, &db);
        assert_eq!(report.mcp_servers_inserted, 0);
        // The KG/codegraph/access populators run unconditionally and
        // generate no MCP-related warnings.
        let mcp_warnings: Vec<_> = report
            .warnings
            .iter()
            .filter(|w| w.contains("mcp") || w.contains("settings.json"))
            .collect();
        assert!(
            mcp_warnings.is_empty(),
            "no MCP warnings expected, got: {:?}",
            mcp_warnings
        );

        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_mcp_servers_corrupt_mcpjson_warns_continues() {
        // `.mcp.json` parse error must surface in warnings so a typo
        // doesn't silently hide every user-added MCP. settings.json
        // parse errors are already warned about by populate_hooks; we
        // intentionally skip a duplicate warning there.
        let folder = scratch_dir("mcp-corrupt");
        std::fs::write(folder.join(".mcp.json"), "{not json").unwrap();

        let db = make_db_with_project("p1", "Acme");
        let report = populate_project_state_from_filesystem("p1", "Acme", &folder, &db);
        assert_eq!(report.mcp_servers_inserted, 0);
        assert!(
            report
                .warnings
                .iter()
                .any(|w| w.contains(".mcp.json") && w.contains("parse error")),
            "expected parse-error warning for .mcp.json, got: {:?}",
            report.warnings
        );
        std::fs::remove_dir_all(&folder).ok();
    }

    #[test]
    fn populate_mcp_servers_appears_in_snapshot() {
        // The GUI reads via get_project_state_snapshot; confirm
        // mcp_servers field is wired through.
        let folder = scratch_dir("mcp-snapshot");
        let claude = folder.join(".claude");
        std::fs::create_dir_all(&claude).unwrap();
        std::fs::write(
            claude.join("settings.json"),
            serde_json::json!({
                "mcpServers": {
                    "weaviate-kg": {"command": "/x"},
                    "my-mcp": {"command": "/y"}
                }
            })
            .to_string(),
        )
        .unwrap();
        let db = make_db_with_project("p1", "Acme");
        populate_project_state_from_filesystem("p1", "Acme", &folder, &db);
        let snap = db.get_project_state_snapshot("p1").unwrap();
        assert_eq!(snap.mcp_servers.len(), 2);
        let user_added: Vec<&str> = snap
            .mcp_servers
            .iter()
            .filter(|m| m.is_user_added)
            .map(|m| m.mcp_name.as_str())
            .collect();
        assert_eq!(user_added, vec!["my-mcp"]);
        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── End-to-end ─────────────────────────────────────────────────

    /// Simulates the full real-project onboarding case: 26 agents, several
    /// skills, hooks block. Verifies the launcher GUI's per-project tabs
    /// would no longer be empty.
    #[test]
    fn end_to_end_simulates_full_onboarding() {
        let folder = scratch_dir("e2e");
        let claude = folder.join(".claude");
        let agents_dir = claude.join("agents");
        let skills_dir = claude.join("skills");
        std::fs::create_dir_all(&agents_dir).unwrap();
        std::fs::create_dir_all(&skills_dir).unwrap();

        for i in 0..26 {
            let name = format!("agent-{:02}", i);
            write_agent_file(
                &agents_dir,
                &format!("{}.md", name),
                &format!("name: {}\nmodel: sonnet", name),
                "# body",
            );
        }
        // Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
        for n in &["architect", "example-skill", "context", "fix-issue"] {
            write_skill_dir(&skills_dir, n, &format!("name: {}\nmodel: sonnet", n));
        }
        std::fs::write(
            claude.join("settings.json"),
            serde_json::json!({
                "hooks": {
                    "PostToolUse": [
                        {"matcher":"Edit(*)","hooks":[{"type":"command","command":"hook1"}]},
                        {"matcher":"Write(*)","hooks":[{"type":"command","command":"hook2"}]}
                    ]
                }
            })
            .to_string(),
        )
        .unwrap();

        let db = make_db_with_project("acme-id", "Acme");
        let report = populate_project_state_from_filesystem("acme-id", "Acme", &folder, &db);

        assert_eq!(report.agents_inserted, 26);
        assert_eq!(report.skills_inserted, 4);
        assert_eq!(report.hooks_inserted, 2);
        assert_eq!(report.kg_bindings_inserted, 2);
        assert_eq!(report.codegraph_bindings_inserted, 1);
        assert!(
            report.warnings.is_empty(),
            "warnings: {:?}",
            report.warnings
        );

        // Snapshot is what the GUI consumes — verify it has everything.
        let snap = db.get_project_state_snapshot("acme-id").unwrap();
        assert_eq!(snap.agents.len(), 26);
        assert_eq!(snap.skills.len(), 4);
        assert_eq!(snap.hooks.len(), 2);
        assert_eq!(snap.kg_bindings.len(), 2);
        assert!(snap.codegraph_binding.is_some());

        std::fs::remove_dir_all(&folder).ok();
    }

    // ─── v0.2.49 item #13 (M-3): global-scope module KG access populate ──
    // Tests for Option A — manifest field `kg_collections` + populate code
    // running on `install.scope=global` install. Pre-implementation these
    // should fail to COMPILE because:
    //   - `populate_kg_collection_access_for_global_module` doesn't exist
    //   - `ModuleManifest::kg_collections` field doesn't exist
    //   - `Db::resolve_default_access_level` doesn't exist
    //
    // When main chat Phase 2 lands `resolve_default_access_level` + I add
    // the manifest field + the populate helper, these tests pass.

    #[test]
    fn global_module_with_kg_collections_populates_access_for_all_projects() {
        let _folder = scratch_dir("global-kg-populate");
        // Project-only fixture: this test's arithmetic is about the
        // global-module fan-out across REGISTERED projects, so it counts
        // exactly the projects it seeds (no orchestrator-root row).
        let db = make_db_with_project_only("p1", "P1");
        // Add a second project so we can verify access lands on BOTH.
        let folder2 = if cfg!(windows) { r"C:\tmp\y" } else { "/tmp/y" };
        let slug2 = db.generate_unique_slug("P2").unwrap();
        db.insert_project(
            "p2",
            "P2",
            folder2,
            crate::db::models::ProjectHost::Base,
            &slug2,
        )
        .unwrap();

        let mut report = PopulateReport::default();
        populate_kg_collection_access_for_global_module(
            &["RLMeta_KnowledgeGraph".to_string()],
            &db,
            &mut report,
        );

        // 1 collection × 2 projects = 2 access rows inserted.
        assert_eq!(report.kg_access_rows_inserted, 2);
        assert!(
            report.warnings.is_empty(),
            "warnings: {:?}",
            report.warnings
        );

        let p1_access = db.kg_get_access("p1", "RLMeta_KnowledgeGraph").unwrap();
        let p2_access = db.kg_get_access("p2", "RLMeta_KnowledgeGraph").unwrap();
        // Both projects get the resolver's default (write for own; for
        // a global-shipped collection neither project owns, the resolver
        // determines this — likely write per F-2a "default R/W on shared").
        assert!(p1_access.is_some());
        assert!(p2_access.is_some());
    }

    #[test]
    fn global_module_with_empty_kg_collections_no_access_rows() {
        let _folder = scratch_dir("global-kg-empty");
        let db = make_db_with_project("p1", "P1");

        let mut report = PopulateReport::default();
        populate_kg_collection_access_for_global_module(&[], &db, &mut report);

        assert_eq!(report.kg_access_rows_inserted, 0);
        assert!(report.warnings.is_empty());
    }

    /// F5 (v0.2.72): the post-seed env re-projection runs IFF the seed
    /// inserted rows. Zero-insert (idempotent re-install) must stay
    /// subprocess-free (`None`); a real insert must return the
    /// refresh-all report proving the projects were iterated (a
    /// missing-folder project lands in `skipped` — a value only the
    /// refresh path computes).
    #[test]
    fn reproject_after_global_seed_gates_on_rows_inserted() {
        let db = Db::open_in_memory().expect("in-memory db");
        db.insert_project(
            "p-f5-seed",
            "F5Seed",
            "/nonexistent/f5-seed",
            ProjectHost::Base,
            "f5seed",
        )
        .unwrap();

        assert!(
            reproject_all_after_global_access_seed(&db, 0).is_none(),
            "idempotent re-install (0 rows) must not refresh anything",
        );

        let report = reproject_all_after_global_access_seed(&db, 1)
            .expect("inserted rows must trigger the refresh-all");
        assert!(
            report.skipped.contains(&"F5Seed".to_string()),
            "refresh-all must have iterated registered projects; got {:?}",
            report,
        );
    }

    #[test]
    fn global_module_kg_collections_idempotent_preserves_user_level() {
        // End-to-end invariant verification leveraging Step A.5's
        // `kg_seed_access` non-clobber semantics + `is_user_configured()`:
        //   1. First install: kg_seed_access writes row with
        //      created_at == updated_at → is_user_configured FALSE
        //   2. User downgrades via kg_set_access (mutation path) → UPSERT
        //      bumps updated_at → is_user_configured TRUE
        //   3. Second install: kg_seed_access detects existing row,
        //      returns 0 (preserved), no clobber. Row stays at "none" +
        //      still flagged user_configured.
        let _folder = scratch_dir("global-kg-idempotent");
        // Project-only fixture: this test's arithmetic is about the
        // global-module fan-out across REGISTERED projects, so it counts
        // exactly the projects it seeds (no orchestrator-root row).
        let db = make_db_with_project_only("p1", "P1");

        // First install via the seed path.
        let mut report1 = PopulateReport::default();
        populate_kg_collection_access_for_global_module(
            &["RLMeta_KG".to_string()],
            &db,
            &mut report1,
        );
        assert_eq!(report1.kg_access_rows_inserted, 1);
        let row_seeded = db.kg_get_access_row("p1", "RLMeta_KG").unwrap().unwrap();
        assert!(
            !row_seeded.is_user_configured(),
            "freshly-seeded row should NOT read as user-configured"
        );

        // Sleep 2ms to ensure user mutation lands in a distinct millisecond
        // from the seed write — `is_user_configured` reads
        // `updated_at != created_at` (both in millis). Without this,
        // back-to-back calls in test collide on the same ms and the
        // assertion below would flake. Production callers always separate
        // seed and user mutation by orders of magnitude more.
        std::thread::sleep(std::time::Duration::from_millis(2));

        // User upgrades to write via kg_set_access (user-mutation path).
        //
        // IMPORTANT: must use a level DIFFERENT from what kg_seed_access
        // wrote (the resolver returns `Denied`/`none` for this row since
        // p1 has no role='primary'/'shared' binding to RLMeta_KG). Per
        // v0.2.49 Step F SB4 (L1-F4), kg_set_access's UPSERT bumps
        // `updated_at` ONLY when the access_level actually changes — a
        // no-op rewrite (writing the same value) preserves the prior
        // `updated_at`. So if this test wrote `none` (the seeded value),
        // the predicate would stay FALSE (intended SB4 behaviour: no-op
        // writes don't flip the user-configured signal).
        //
        // To pin the intended "user mutation flips the flag" semantic,
        // write a DIFFERENT level here. `write` is the natural choice
        // — it represents "user granted themselves access to a module's
        // declared collection." That's a real mutation; SB4 bumps
        // updated_at; predicate flips TRUE.
        db.kg_set_access("p1", "RLMeta_KG", "write").unwrap();
        let row_after_user = db.kg_get_access_row("p1", "RLMeta_KG").unwrap().unwrap();
        assert!(
            row_after_user.is_user_configured(),
            "user mutation via kg_set_access (level change) should flip is_user_configured to TRUE"
        );

        // Second install: kg_seed_access returns 0, row preserved (still 'write').
        let mut report2 = PopulateReport::default();
        populate_kg_collection_access_for_global_module(
            &["RLMeta_KG".to_string()],
            &db,
            &mut report2,
        );
        assert_eq!(
            report2.kg_access_rows_inserted, 0,
            "re-install must not clobber a user-configured row"
        );
        assert_eq!(
            db.kg_get_access("p1", "RLMeta_KG").unwrap(),
            Some("write".to_string()),
            "user's explicit upgrade preserved (kg_seed_access INSERT OR \
             IGNORE doesn't clobber existing rows)"
        );

        // The user-configured invariant survives the re-install.
        let row_final = db.kg_get_access_row("p1", "RLMeta_KG").unwrap().unwrap();
        assert!(
            row_final.is_user_configured(),
            "re-install must preserve is_user_configured invariant"
        );
    }

    #[test]
    fn global_module_multiple_kg_collections_populates_all() {
        let _folder = scratch_dir("global-kg-multi");
        // Project-only fixture: this test's arithmetic is about the
        // global-module fan-out across REGISTERED projects, so it counts
        // exactly the projects it seeds (no orchestrator-root row).
        let db = make_db_with_project_only("p1", "P1");

        let mut report = PopulateReport::default();
        populate_kg_collection_access_for_global_module(
            &[
                "MetaKG_A".to_string(),
                "MetaKG_B".to_string(),
                "MetaKG_C".to_string(),
            ],
            &db,
            &mut report,
        );

        // 3 collections × 1 project = 3 rows.
        assert_eq!(report.kg_access_rows_inserted, 3);
        assert!(db.kg_get_access("p1", "MetaKG_A").unwrap().is_some());
        assert!(db.kg_get_access("p1", "MetaKG_B").unwrap().is_some());
        assert!(db.kg_get_access("p1", "MetaKG_C").unwrap().is_some());
    }

    #[test]
    fn global_module_no_projects_returns_empty_report() {
        // Edge case: orchestrator boots before any project is registered.
        // Global module install should not crash.
        let db = Db::open_in_memory().expect("in-memory db");

        let mut report = PopulateReport::default();
        populate_kg_collection_access_for_global_module(&["MetaKG".to_string()], &db, &mut report);

        assert_eq!(report.kg_access_rows_inserted, 0);
        assert!(report.warnings.is_empty());
    }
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
    fn population_is_skipped_with_the_typed_reason_in_standby() {
        let db = standby_db();
        let tmp = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(tmp.path().join(".claude")).unwrap();
        let report = populate_project_state_from_filesystem("p1", "P1", tmp.path(), &db);
        assert_eq!(report.warnings.len(), 1, "{:?}", report.warnings);
        assert_typed_standby(&report.warnings[0]);
    }
}
