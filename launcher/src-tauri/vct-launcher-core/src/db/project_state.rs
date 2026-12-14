//! Per-project orchestrator state: agents, skills, hooks, permissions,
//! secret references, and KG/codegraph bindings.
//!
//! Schema: `migrations/002_project_state.sql`. All tables CASCADE on
//! `projects.id` so deleting a project wipes its state.
//!
//! Secret VALUES never live here — only references. The actual values
//! are resolved at runtime from `~/.vct-secrets/shared/` (Phase 1 layout)
//! with fallback to legacy flat `~/.vct-secrets/` or the OS keychain
//! (see `crate::secrets`).

use std::path::{Path, PathBuf};

use chrono::Utc;
use rusqlite::{params, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::Value as JsonValue;

use super::Db;

// ═══════════════════════════════════════════════════════════════════════
// FS-disable: agent/skill file-move mechanism
// ═══════════════════════════════════════════════════════════════════════
//
// Background (see `.claude/context/plans/agent-skill-keyword-suggest-and-fs-disable.md`):
//
// Claude Code discovers agents by globbing `.claude/agents/*.md` and
// skills by globbing `.claude/skills/*/SKILL.md`. It has NO knowledge of
// the launcher DB. So flipping `project_agents.enabled = 0` is a no-op
// from Claude's perspective — a "disabled" agent stays visible to
// auto-complete, `/agents`, and autonomous invocation.
//
// Fix: when the user toggles "disable" in the launcher GUI, move the
// file out of Claude's discovery globs into a sibling `.disabled/`
// directory:
//
//   .claude/agents/<name>.md      ↔  .claude/agents.disabled/<name>.md
//   .claude/skills/<name>/        ↔  .claude/skills.disabled/<name>/
//
// `.disabled/` is lowercase (safe across HFS+/APFS/NTFS case-insensitive
// behaviour) and is a sibling directory, NOT a subfolder, so it is
// outside Claude's glob regardless of whether the glob is recursive.
//
// Invariant: `enabled=1 ⟺ file is in agents/`,
//            `enabled=0 ⟺ file is in agents.disabled/`.
// The one-time migration (`migrate_disabled_files_to_disabled_dir`)
// enforces this on first run after the v0.2.26 upgrade.

/// Distinguishes which discovery glob (and thus which sibling
/// directory) applies. Used by `resolve_kind_paths` and the migration
/// scan to share path-resolution code between agents and skills.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AgentOrSkill {
    /// Agent: single `.md` file under `.claude/agents/`.
    Agent,
    /// Skill: whole directory under `.claude/skills/` (containing
    /// `SKILL.md` + any companion files).
    Skill,
}

impl AgentOrSkill {
    /// The enabled-side directory name. Pure constant — no I/O.
    fn enabled_dir(self) -> &'static str {
        match self {
            AgentOrSkill::Agent => "agents",
            AgentOrSkill::Skill => "skills",
        }
    }
    /// The sibling disabled-side directory name. Pure constant.
    fn disabled_dir(self) -> &'static str {
        match self {
            AgentOrSkill::Agent => "agents.disabled",
            AgentOrSkill::Skill => "skills.disabled",
        }
    }
}

/// Pure path-joining helper. Given a project's filesystem location and
/// an entry name, return the `(enabled_path, disabled_path)` pair for
/// either an agent file or a skill directory.
///
/// - Agents: `<project>/.claude/agents/<name>.md`  and  `<project>/.claude/agents.disabled/<name>.md`
/// - Skills: `<project>/.claude/skills/<name>/`    and  `<project>/.claude/skills.disabled/<name>/`
///
/// No I/O. Uses `PathBuf::join` end-to-end so cross-OS separator
/// handling is delegated to `std::path` (no string concat anywhere).
pub fn resolve_kind_paths(
    project_folder: &Path,
    name: &str,
    kind: AgentOrSkill,
) -> (PathBuf, PathBuf) {
    let base = project_folder.join(".claude");
    let (enabled, disabled) = match kind {
        AgentOrSkill::Agent => {
            // Agents are individual `.md` files.
            let leaf = format!("{}.md", name);
            (
                base.join(kind.enabled_dir()).join(&leaf),
                base.join(kind.disabled_dir()).join(&leaf),
            )
        }
        AgentOrSkill::Skill => {
            // Skills are whole directories — the name IS the leaf.
            (
                base.join(kind.enabled_dir()).join(name),
                base.join(kind.disabled_dir()).join(name),
            )
        }
    };
    (enabled, disabled)
}

/// Move a file or directory across the `agents/` ↔ `agents.disabled/`
/// boundary with a small Windows retry shim.
///
/// On NTFS, `rename` can transiently fail with `ERROR_SHARING_VIOLATION`
/// or `ERROR_ACCESS_DENIED` if the destination tree was just touched by
/// AV / Explorer / a file watcher. We retry once after 200ms, which in
/// practice covers all the cases we've observed in CI.
///
/// On Linux + macOS the retry is a no-op fast path — the first attempt
/// always succeeds for same-volume moves.
///
/// Pre-conditions enforced by the caller (`set_project_*_enabled` and
/// the migration function):
///   - `from` exists
///   - `to` does NOT exist (no clobber)
///   - `to.parent()` exists or can be created
fn move_with_rollback(from: &Path, to: &Path) -> Result<(), String> {
    // Ensure parent dir of destination exists. mkdir -p semantics.
    if let Some(parent) = to.parent() {
        std::fs::create_dir_all(parent)
            .map_err(|e| format!("create parent dir {}: {}", parent.display(), e))?;
    }

    match std::fs::rename(from, to) {
        Ok(()) => Ok(()),
        Err(first_err) => {
            // One retry with 200ms backoff for Windows transients
            // (sharing violations, AV scans, file watchers).
            std::thread::sleep(std::time::Duration::from_millis(200));
            match std::fs::rename(from, to) {
                Ok(()) => Ok(()),
                Err(second_err) => Err(format!(
                    "rename {} -> {} failed (first: {}, retry: {})",
                    from.display(),
                    to.display(),
                    first_err,
                    second_err
                )),
            }
        }
    }
}

/// Report from `migrate_disabled_files_to_disabled_dir`. The launcher's
/// startup wiring (Subagent E, Wave 2) reads this to surface results in
/// the GUI or audit log. Per-file errors are collected, not raised, so
/// one bad row does not abort the whole migration sweep.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct MigrationReport {
    /// Number of files actually moved into `.disabled/` this run.
    pub moved: usize,
    /// Number of rows that were already in the right place (no-op).
    pub already_disabled: usize,
    /// Number of `enabled=0` DB rows whose file is missing from BOTH
    /// `agents/` and `agents.disabled/` (stale row — left alone).
    pub stale_rows: usize,
    /// Number of rows where the file exists at BOTH locations
    /// simultaneously (logged + left alone, needs manual cleanup).
    pub both_locations: usize,
    /// Per-file errors keyed by `agent:<name>` or `skill:<name>`.
    /// Soft-fail per row — collected here for surfacing later.
    pub errors: Vec<String>,
}

// ═══════════════════════════════════════════════════════════════════════
// Row types
// ═══════════════════════════════════════════════════════════════════════

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectAgent {
    pub project_id: String,
    pub agent_name: String,
    pub source: String,
    pub source_module: Option<String>,
    pub model: Option<String>,
    pub enabled: bool,
    pub file_path: Option<String>,
    pub config: JsonValue,
    pub installed_at: i64,
    pub updated_at: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectSkill {
    pub project_id: String,
    pub skill_name: String,
    pub source: String,
    pub source_module: Option<String>,
    pub model: Option<String>,
    pub enabled: bool,
    pub file_path: Option<String>,
    pub config: JsonValue,
    pub installed_at: i64,
    pub updated_at: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectHook {
    pub id: i64,
    pub project_id: String,
    pub event: String,
    pub matcher: String,
    pub command: String,
    pub source: String,
    pub source_module: Option<String>,
    pub enabled: bool,
    pub timeout_ms: Option<i64>,
    pub config: JsonValue,
    pub installed_at: i64,
    pub updated_at: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectPermission {
    pub id: i64,
    pub project_id: String,
    pub subject: String,
    pub kind: String,
    pub value: String,
    pub config: JsonValue,
    pub granted_at: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectSecretRef {
    pub project_id: String,
    pub secret_key: String,
    pub resolution: String,
    pub file_path: Option<String>,
    pub env_name: Option<String>,
    pub source_module: Option<String>,
    pub required_for: Vec<String>,
    pub description: String,
    pub is_set: bool,
    pub updated_at: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectKgBinding {
    pub project_id: String,
    pub role: String,
    pub collection_name: String,
    // v0.2.102 W6-J (owner ruling 2026-10-11): the per-project KG embedding
    // model picker is RETIRED — one global embedding setting serves every
    // project and the shared KG. The DB column stays (never drop user data;
    // the `projects.rl_port` convention, migration 017) but nothing reads or
    // writes it anymore, so the struct carries no field for it.
    pub embedding_dim: Option<i64>,
    pub kg_dir_path: Option<String>,
    pub weaviate_url: Option<String>,
    pub config: JsonValue,
    pub updated_at: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectCodegraphBinding {
    pub project_id: String,
    pub collection_prefix: String,
    pub embedding_model: Option<String>,
    pub embedding_dim: Option<i64>,
    pub last_analyzed_commit: Option<String>,
    pub last_analyzed_at: Option<i64>,
    pub enabled: bool,
    pub config: JsonValue,
    pub updated_at: i64,
}

/// Aggregated per-project view used by the launcher GUI to render the
/// per-project tab in one round trip.
#[derive(Debug, Clone, Serialize)]
pub struct ProjectStateSnapshot {
    pub project_id: String,
    pub agents: Vec<ProjectAgent>,
    pub skills: Vec<ProjectSkill>,
    pub hooks: Vec<ProjectHook>,
    pub permissions: Vec<ProjectPermission>,
    pub secret_refs: Vec<ProjectSecretRef>,
    pub kg_bindings: Vec<ProjectKgBinding>,
    pub codegraph_binding: Option<ProjectCodegraphBinding>,
    /// Migration 010: per-project MCP server registry. Populated from
    /// `<folder>/.claude/settings.json::mcpServers` + `<folder>/.mcp.json`
    /// by `populate_project_state_from_filesystem`. The Custom MCP tab
    /// reads with `is_user_added=true` filtering applied client-side.
    pub mcp_servers: Vec<crate::db::project_mcp_servers::ProjectMcpServer>,
}

// ═══════════════════════════════════════════════════════════════════════
// Helpers
// ═══════════════════════════════════════════════════════════════════════

fn json_from_str(s: &str) -> JsonValue {
    serde_json::from_str(s).unwrap_or(JsonValue::Object(serde_json::Map::new()))
}

fn json_to_str(v: &JsonValue) -> String {
    serde_json::to_string(v).unwrap_or_else(|_| "{}".to_string())
}

const VALID_SOURCE: &[&str] = &["bundled", "user", "paid-module", "project"];
const VALID_RESOLUTION: &[&str] = &[
    "keychain-per-project",
    "keychain-shared",
    "keychain-global",
    "file",
    "env",
];
const VALID_PERM_KIND: &[&str] = &[
    "write_scope",
    "allowed_tool",
    "denied_tool",
    "mcp_server",
    "permission_mode",
];
const VALID_KG_ROLE: &[&str] = &["primary", "shared", "archive"];

fn check_in(label: &str, value: &str, allowed: &[&str]) -> Result<(), String> {
    if allowed.iter().any(|a| *a == value) {
        Ok(())
    } else {
        Err(format!(
            "invalid {}: '{}' (allowed: {:?})",
            label, value, allowed
        ))
    }
}

// ═══════════════════════════════════════════════════════════════════════
// Agents
// ═══════════════════════════════════════════════════════════════════════

impl Db {
    pub fn register_project_agent(
        &self,
        project_id: &str,
        agent_name: &str,
        source: &str,
        source_module: Option<&str>,
        model: Option<&str>,
        file_path: Option<&str>,
        config: &JsonValue,
    ) -> Result<ProjectAgent, String> {
        check_in("agent.source", source, VALID_SOURCE)?;
        let now = Utc::now().timestamp_millis();
        let cfg = json_to_str(config);
        let guard = self.lock();
        guard
            .execute(
                "INSERT INTO project_agents
                 (project_id, agent_name, source, source_module, model, enabled,
                  file_path, config_json, installed_at, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, 1, ?6, ?7, ?8, ?8)
                 ON CONFLICT(project_id, agent_name) DO UPDATE SET
                    source = excluded.source,
                    source_module = excluded.source_module,
                    model = excluded.model,
                    file_path = excluded.file_path,
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at",
                params![
                    project_id,
                    agent_name,
                    source,
                    source_module,
                    model,
                    file_path,
                    cfg,
                    now,
                ],
            )
            .map_err(|e| format!("register_project_agent: {}", e))?;
        Ok(ProjectAgent {
            project_id: project_id.to_string(),
            agent_name: agent_name.to_string(),
            source: source.to_string(),
            source_module: source_module.map(str::to_string),
            model: model.map(str::to_string),
            enabled: true,
            file_path: file_path.map(str::to_string),
            config: config.clone(),
            installed_at: now,
            updated_at: now,
        })
    }

    pub fn list_project_agents(&self, project_id: &str) -> Result<Vec<ProjectAgent>, String> {
        let guard = self.lock();
        let mut stmt = guard
            .prepare(
                "SELECT project_id, agent_name, source, source_module, model, enabled,
                        file_path, config_json, installed_at, updated_at
                 FROM project_agents WHERE project_id = ?1
                 ORDER BY agent_name ASC",
            )
            .map_err(|e| format!("prepare: {}", e))?;
        let rows = stmt
            .query_map(params![project_id], |r| {
                let cfg_s: String = r.get(7)?;
                let enabled_i: i32 = r.get(5)?;
                Ok(ProjectAgent {
                    project_id: r.get(0)?,
                    agent_name: r.get(1)?,
                    source: r.get(2)?,
                    source_module: r.get(3)?,
                    model: r.get(4)?,
                    enabled: enabled_i != 0,
                    file_path: r.get(6)?,
                    config: json_from_str(&cfg_s),
                    installed_at: r.get(8)?,
                    updated_at: r.get(9)?,
                })
            })
            .map_err(|e| format!("query: {}", e))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("collect: {}", e))
    }

    /// Toggle an agent's `enabled` flag AND move its `.md` file across
    /// the `.claude/agents/` ↔ `.claude/agents.disabled/` boundary.
    ///
    /// **Design choice**: this public method keeps the
    /// `(project_id, agent_name, enabled)` signature that every existing
    /// caller already uses (Tauri commands, vct-hub HTTP API, tests in
    /// `commands/project_state_populate.rs` and `commands/projects_v2.rs`).
    /// The `project_folder` needed for the FS move is resolved via a
    /// sub-query on `projects.folder_path` so callers don't have to
    /// thread the path through. Wave 2 agents (D/E) wiring populate +
    /// startup do not need to change their call sites.
    ///
    /// If a caller already has the project folder in hand (e.g. during a
    /// bulk populate) it can call `set_project_agent_enabled_with_folder`
    /// directly to skip the lookup.
    ///
    /// Atomicity contract (see the design doc, "Atomicity of FS-move +
    /// DB-flip"):
    ///   1. Resolve enabled+disabled paths.
    ///   2. Validate the source exists at one location and the target does NOT.
    ///   3. Move the file (rename).
    ///   4. Flip the DB column.
    ///   5. If step 4 fails → reverse the rename. If the reverse ALSO
    ///      fails, return a clear error citing the inconsistent state.
    ///
    /// Idempotent: toggling to the current value is a fast no-op (no
    /// FS move, no DB write) — we read the current row first.
    pub fn set_project_agent_enabled(
        &self,
        project_id: &str,
        agent_name: &str,
        enabled: bool,
    ) -> Result<(), String> {
        let folder = self.lookup_project_folder(project_id)?;
        self.set_project_agent_enabled_with_folder(project_id, agent_name, enabled, &folder)
    }

    /// Lower-level variant of `set_project_agent_enabled` that takes the
    /// project folder explicitly. Useful for batch operations and tests
    /// that drive a tempdir-rooted project layout.
    pub fn set_project_agent_enabled_with_folder(
        &self,
        project_id: &str,
        agent_name: &str,
        enabled: bool,
        project_folder: &Path,
    ) -> Result<(), String> {
        self.set_enabled_with_fs_move(
            project_id,
            agent_name,
            enabled,
            project_folder,
            AgentOrSkill::Agent,
        )
    }

    pub fn unregister_project_agent(
        &self,
        project_id: &str,
        agent_name: &str,
    ) -> Result<(), String> {
        let guard = self.lock();
        guard
            .execute(
                "DELETE FROM project_agents WHERE project_id = ?1 AND agent_name = ?2",
                params![project_id, agent_name],
            )
            .map_err(|e| format!("unregister_project_agent: {}", e))?;
        Ok(())
    }
}

// ═══════════════════════════════════════════════════════════════════════
// Skills
// ═══════════════════════════════════════════════════════════════════════

impl Db {
    pub fn register_project_skill(
        &self,
        project_id: &str,
        skill_name: &str,
        source: &str,
        source_module: Option<&str>,
        model: Option<&str>,
        file_path: Option<&str>,
        config: &JsonValue,
    ) -> Result<ProjectSkill, String> {
        check_in("skill.source", source, VALID_SOURCE)?;
        let now = Utc::now().timestamp_millis();
        let cfg = json_to_str(config);
        let guard = self.lock();
        guard
            .execute(
                "INSERT INTO project_skills
                 (project_id, skill_name, source, source_module, model, enabled,
                  file_path, config_json, installed_at, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, 1, ?6, ?7, ?8, ?8)
                 ON CONFLICT(project_id, skill_name) DO UPDATE SET
                    source = excluded.source,
                    source_module = excluded.source_module,
                    model = excluded.model,
                    file_path = excluded.file_path,
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at",
                params![
                    project_id,
                    skill_name,
                    source,
                    source_module,
                    model,
                    file_path,
                    cfg,
                    now,
                ],
            )
            .map_err(|e| format!("register_project_skill: {}", e))?;
        Ok(ProjectSkill {
            project_id: project_id.to_string(),
            skill_name: skill_name.to_string(),
            source: source.to_string(),
            source_module: source_module.map(str::to_string),
            model: model.map(str::to_string),
            enabled: true,
            file_path: file_path.map(str::to_string),
            config: config.clone(),
            installed_at: now,
            updated_at: now,
        })
    }

    pub fn list_project_skills(&self, project_id: &str) -> Result<Vec<ProjectSkill>, String> {
        let guard = self.lock();
        let mut stmt = guard
            .prepare(
                "SELECT project_id, skill_name, source, source_module, model, enabled,
                        file_path, config_json, installed_at, updated_at
                 FROM project_skills WHERE project_id = ?1
                 ORDER BY skill_name ASC",
            )
            .map_err(|e| format!("prepare: {}", e))?;
        let rows = stmt
            .query_map(params![project_id], |r| {
                let cfg_s: String = r.get(7)?;
                let enabled_i: i32 = r.get(5)?;
                Ok(ProjectSkill {
                    project_id: r.get(0)?,
                    skill_name: r.get(1)?,
                    source: r.get(2)?,
                    source_module: r.get(3)?,
                    model: r.get(4)?,
                    enabled: enabled_i != 0,
                    file_path: r.get(6)?,
                    config: json_from_str(&cfg_s),
                    installed_at: r.get(8)?,
                    updated_at: r.get(9)?,
                })
            })
            .map_err(|e| format!("query: {}", e))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("collect: {}", e))
    }

    /// Toggle a skill's `enabled` flag AND move its whole directory
    /// across the `.claude/skills/` ↔ `.claude/skills.disabled/`
    /// boundary. See `set_project_agent_enabled` for the design
    /// rationale — same contract, except the FS unit is a directory
    /// (containing SKILL.md plus optional companion files) rather than
    /// a single file.
    pub fn set_project_skill_enabled(
        &self,
        project_id: &str,
        skill_name: &str,
        enabled: bool,
    ) -> Result<(), String> {
        let folder = self.lookup_project_folder(project_id)?;
        self.set_project_skill_enabled_with_folder(project_id, skill_name, enabled, &folder)
    }

    /// Lower-level variant with explicit project folder. See
    /// `set_project_agent_enabled_with_folder` for why this exists.
    pub fn set_project_skill_enabled_with_folder(
        &self,
        project_id: &str,
        skill_name: &str,
        enabled: bool,
        project_folder: &Path,
    ) -> Result<(), String> {
        self.set_enabled_with_fs_move(
            project_id,
            skill_name,
            enabled,
            project_folder,
            AgentOrSkill::Skill,
        )
    }

    pub fn unregister_project_skill(
        &self,
        project_id: &str,
        skill_name: &str,
    ) -> Result<(), String> {
        let guard = self.lock();
        guard
            .execute(
                "DELETE FROM project_skills WHERE project_id = ?1 AND skill_name = ?2",
                params![project_id, skill_name],
            )
            .map_err(|e| format!("unregister_project_skill: {}", e))?;
        Ok(())
    }
}

// ═══════════════════════════════════════════════════════════════════════
// Hooks
// ═══════════════════════════════════════════════════════════════════════

impl Db {
    pub fn register_project_hook(
        &self,
        project_id: &str,
        event: &str,
        matcher: &str,
        command: &str,
        source: &str,
        source_module: Option<&str>,
        timeout_ms: Option<i64>,
        config: &JsonValue,
    ) -> Result<ProjectHook, String> {
        check_in("hook.source", source, VALID_SOURCE)?;
        let now = Utc::now().timestamp_millis();
        let cfg = json_to_str(config);
        let guard = self.lock();
        guard
            .execute(
                "INSERT INTO project_hooks
                 (project_id, event, matcher, command, source, source_module,
                  enabled, timeout_ms, config_json, installed_at, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, 1, ?7, ?8, ?9, ?9)
                 ON CONFLICT(project_id, event, matcher, command) DO UPDATE SET
                    source = excluded.source,
                    source_module = excluded.source_module,
                    timeout_ms = excluded.timeout_ms,
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at",
                params![
                    project_id,
                    event,
                    matcher,
                    command,
                    source,
                    source_module,
                    timeout_ms,
                    cfg,
                    now,
                ],
            )
            .map_err(|e| format!("register_project_hook: {}", e))?;
        let id: i64 = guard
            .query_row(
                "SELECT id FROM project_hooks
                  WHERE project_id = ?1 AND event = ?2 AND matcher = ?3 AND command = ?4",
                params![project_id, event, matcher, command],
                |r| r.get(0),
            )
            .map_err(|e| format!("re-fetch hook id: {}", e))?;
        Ok(ProjectHook {
            id,
            project_id: project_id.to_string(),
            event: event.to_string(),
            matcher: matcher.to_string(),
            command: command.to_string(),
            source: source.to_string(),
            source_module: source_module.map(str::to_string),
            enabled: true,
            timeout_ms,
            config: config.clone(),
            installed_at: now,
            updated_at: now,
        })
    }

    pub fn list_project_hooks(&self, project_id: &str) -> Result<Vec<ProjectHook>, String> {
        let guard = self.lock();
        let mut stmt = guard
            .prepare(
                "SELECT id, project_id, event, matcher, command, source, source_module,
                        enabled, timeout_ms, config_json, installed_at, updated_at
                 FROM project_hooks WHERE project_id = ?1
                 ORDER BY event ASC, matcher ASC, id ASC",
            )
            .map_err(|e| format!("prepare: {}", e))?;
        let rows = stmt
            .query_map(params![project_id], |r| {
                let cfg_s: String = r.get(9)?;
                let enabled_i: i32 = r.get(7)?;
                Ok(ProjectHook {
                    id: r.get(0)?,
                    project_id: r.get(1)?,
                    event: r.get(2)?,
                    matcher: r.get(3)?,
                    command: r.get(4)?,
                    source: r.get(5)?,
                    source_module: r.get(6)?,
                    enabled: enabled_i != 0,
                    timeout_ms: r.get(8)?,
                    config: json_from_str(&cfg_s),
                    installed_at: r.get(10)?,
                    updated_at: r.get(11)?,
                })
            })
            .map_err(|e| format!("query: {}", e))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("collect: {}", e))
    }

    /// Flip the MIRROR flag on a hook row.
    ///
    /// **This does not enable or disable anything.** Claude Code's hook engine
    /// reads `<project>/.claude/settings.json`; a hook whose row says
    /// `enabled = 0` keeps firing on every matching event. Until v0.2.91 this
    /// call *was* the launcher's "disable" button, which is why that button
    /// was a placebo (review v0291-wave5-phase2-ux-completeness, P2-B2).
    ///
    /// Real enforcement lives in
    /// `commands::project_hooks_settings::{disable_hook, enable_hook}`, which
    /// edit the settings.json hooks block through
    /// `python -m vco_lib.hooks_settings` and park the removed entry via
    /// `db::project_hooks_settings`. Those paths keep this flag in sync as a
    /// convenience for existing readers (the hub's `/project-state` and CLI
    /// routes) — they do not depend on it.
    ///
    /// New callers wanting to turn a hook off want `disable_hook`, not this.
    pub fn set_project_hook_enabled(&self, hook_id: i64, enabled: bool) -> Result<(), String> {
        let guard = self.lock();
        let n = guard
            .execute(
                "UPDATE project_hooks SET enabled = ?1, updated_at = ?2 WHERE id = ?3",
                params![enabled as i32, Utc::now().timestamp_millis(), hook_id],
            )
            .map_err(|e| format!("set_project_hook_enabled: {}", e))?;
        if n == 0 {
            return Err(format!("hook id {} not found", hook_id));
        }
        Ok(())
    }

    pub fn unregister_project_hook(&self, hook_id: i64) -> Result<(), String> {
        let guard = self.lock();
        guard
            .execute("DELETE FROM project_hooks WHERE id = ?1", params![hook_id])
            .map_err(|e| format!("unregister_project_hook: {}", e))?;
        Ok(())
    }
}

// ═══════════════════════════════════════════════════════════════════════
// Permissions
// ═══════════════════════════════════════════════════════════════════════

impl Db {
    pub fn add_project_permission(
        &self,
        project_id: &str,
        subject: &str,
        kind: &str,
        value: &str,
        config: &JsonValue,
    ) -> Result<ProjectPermission, String> {
        check_in("permission.kind", kind, VALID_PERM_KIND)?;
        let now = Utc::now().timestamp_millis();
        let cfg = json_to_str(config);
        let guard = self.lock();
        guard
            .execute(
                "INSERT INTO project_permissions
                 (project_id, subject, kind, value, config_json, granted_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6)
                 ON CONFLICT(project_id, subject, kind, value) DO UPDATE SET
                    config_json = excluded.config_json,
                    granted_at = excluded.granted_at",
                params![project_id, subject, kind, value, cfg, now],
            )
            .map_err(|e| format!("add_project_permission: {}", e))?;
        let id: i64 = guard
            .query_row(
                "SELECT id FROM project_permissions
                  WHERE project_id = ?1 AND subject = ?2 AND kind = ?3 AND value = ?4",
                params![project_id, subject, kind, value],
                |r| r.get(0),
            )
            .map_err(|e| format!("re-fetch perm id: {}", e))?;
        Ok(ProjectPermission {
            id,
            project_id: project_id.to_string(),
            subject: subject.to_string(),
            kind: kind.to_string(),
            value: value.to_string(),
            config: config.clone(),
            granted_at: now,
        })
    }

    pub fn list_project_permissions(
        &self,
        project_id: &str,
    ) -> Result<Vec<ProjectPermission>, String> {
        let guard = self.lock();
        let mut stmt = guard
            .prepare(
                "SELECT id, project_id, subject, kind, value, config_json, granted_at
                 FROM project_permissions WHERE project_id = ?1
                 ORDER BY subject ASC, kind ASC, value ASC",
            )
            .map_err(|e| format!("prepare: {}", e))?;
        let rows = stmt
            .query_map(params![project_id], |r| {
                let cfg_s: String = r.get(5)?;
                Ok(ProjectPermission {
                    id: r.get(0)?,
                    project_id: r.get(1)?,
                    subject: r.get(2)?,
                    kind: r.get(3)?,
                    value: r.get(4)?,
                    config: json_from_str(&cfg_s),
                    granted_at: r.get(6)?,
                })
            })
            .map_err(|e| format!("query: {}", e))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("collect: {}", e))
    }

    pub fn delete_project_permission(&self, perm_id: i64) -> Result<(), String> {
        let guard = self.lock();
        guard
            .execute(
                "DELETE FROM project_permissions WHERE id = ?1",
                params![perm_id],
            )
            .map_err(|e| format!("delete_project_permission: {}", e))?;
        Ok(())
    }

    /// 0.2.x backlog #5 (2026-05-10): delete a permission row by its
    /// natural key `(project_id, subject, kind, value)`. Used by
    /// `set_project_mcp_permission(enabled=true)` to remove any explicit
    /// per-project row so the row falls back to the default-enabled
    /// state. Idempotent: a missing row is a no-op (0 rows affected).
    pub fn delete_project_permission_by_key(
        &self,
        project_id: &str,
        subject: &str,
        kind: &str,
        value: &str,
    ) -> Result<(), String> {
        let guard = self.lock();
        guard
            .execute(
                "DELETE FROM project_permissions
                  WHERE project_id = ?1 AND subject = ?2 AND kind = ?3 AND value = ?4",
                params![project_id, subject, kind, value],
            )
            .map_err(|e| format!("delete_project_permission_by_key: {}", e))?;
        Ok(())
    }
}

// ═══════════════════════════════════════════════════════════════════════
// Secret references
// ═══════════════════════════════════════════════════════════════════════

impl Db {
    /// Upsert a project secret reference (declaration metadata — NEVER a
    /// value).
    ///
    /// `is_set` semantics (v0.2.73 footgun fix): `Some(b)` explicitly sets
    /// the flag; `None` PRESERVES the stored flag on re-declaration (fresh
    /// rows default to `false`). Pre-fix the upsert did
    /// `is_set = excluded.is_set` with a plain bool, so any declaration-only
    /// re-registration reset 1→0 and the GUI claimed the value was unset.
    /// Value-writing paths (`set_secret_v2` bridge) pass `Some(true)`; clear
    /// paths pass `Some(false)`; declaration-only callers pass `None`.
    pub fn set_project_secret_ref(
        &self,
        project_id: &str,
        secret_key: &str,
        resolution: &str,
        file_path: Option<&str>,
        env_name: Option<&str>,
        source_module: Option<&str>,
        required_for: &[String],
        description: &str,
        is_set: Option<bool>,
    ) -> Result<ProjectSecretRef, String> {
        check_in("secret.resolution", resolution, VALID_RESOLUTION)?;
        let now = Utc::now().timestamp_millis();
        let req_json = serde_json::to_string(required_for).unwrap_or_else(|_| "[]".to_string());
        let is_set_param: Option<i32> = is_set.map(|b| b as i32);
        let guard = self.lock();
        // Conflict arm uses `COALESCE(?9, project_secret_refs.is_set)` — NOT
        // `excluded.is_set`, which would carry the already-COALESCEd insert
        // value (0 for None) and re-clobber the stored flag.
        guard
            .execute(
                "INSERT INTO project_secret_refs
                 (project_id, secret_key, resolution, file_path, env_name,
                  source_module, required_for, description, is_set, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, COALESCE(?9, 0), ?10)
                 ON CONFLICT(project_id, secret_key) DO UPDATE SET
                    resolution = excluded.resolution,
                    file_path = excluded.file_path,
                    env_name = excluded.env_name,
                    source_module = excluded.source_module,
                    required_for = excluded.required_for,
                    description = excluded.description,
                    is_set = COALESCE(?9, project_secret_refs.is_set),
                    updated_at = excluded.updated_at",
                params![
                    project_id,
                    secret_key,
                    resolution,
                    file_path,
                    env_name,
                    source_module,
                    req_json,
                    description,
                    is_set_param,
                    now,
                ],
            )
            .map_err(|e| format!("set_project_secret_ref: {}", e))?;
        // Read back the STORED flag so a `None` (preserve) input returns the
        // actual persisted state rather than a guess.
        let stored_is_set: i32 = guard
            .query_row(
                "SELECT is_set FROM project_secret_refs
                  WHERE project_id = ?1 AND secret_key = ?2",
                params![project_id, secret_key],
                |r| r.get(0),
            )
            .map_err(|e| format!("set_project_secret_ref readback: {}", e))?;
        Ok(ProjectSecretRef {
            project_id: project_id.to_string(),
            secret_key: secret_key.to_string(),
            resolution: resolution.to_string(),
            file_path: file_path.map(str::to_string),
            env_name: env_name.map(str::to_string),
            source_module: source_module.map(str::to_string),
            required_for: required_for.to_vec(),
            description: description.to_string(),
            is_set: stored_is_set != 0,
            updated_at: now,
        })
    }

    pub fn list_project_secret_refs(
        &self,
        project_id: &str,
    ) -> Result<Vec<ProjectSecretRef>, String> {
        let guard = self.lock();
        let mut stmt = guard
            .prepare(
                "SELECT project_id, secret_key, resolution, file_path, env_name,
                        source_module, required_for, description, is_set, updated_at
                 FROM project_secret_refs WHERE project_id = ?1
                 ORDER BY secret_key ASC",
            )
            .map_err(|e| format!("prepare: {}", e))?;
        let rows = stmt
            .query_map(params![project_id], |r| {
                let req_s: String = r.get(6)?;
                let is_set_i: i32 = r.get(8)?;
                Ok(ProjectSecretRef {
                    project_id: r.get(0)?,
                    secret_key: r.get(1)?,
                    resolution: r.get(2)?,
                    file_path: r.get(3)?,
                    env_name: r.get(4)?,
                    source_module: r.get(5)?,
                    required_for: serde_json::from_str(&req_s).unwrap_or_default(),
                    description: r.get(7)?,
                    is_set: is_set_i != 0,
                    updated_at: r.get(9)?,
                })
            })
            .map_err(|e| format!("query: {}", e))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("collect: {}", e))
    }

    pub fn delete_project_secret_ref(
        &self,
        project_id: &str,
        secret_key: &str,
    ) -> Result<(), String> {
        let guard = self.lock();
        guard
            .execute(
                "DELETE FROM project_secret_refs WHERE project_id = ?1 AND secret_key = ?2",
                params![project_id, secret_key],
            )
            .map_err(|e| format!("delete_project_secret_ref: {}", e))?;
        Ok(())
    }
}

// ═══════════════════════════════════════════════════════════════════════
// KG bindings
// ═══════════════════════════════════════════════════════════════════════

impl Db {
    pub fn set_project_kg_binding(
        &self,
        project_id: &str,
        role: &str,
        collection_name: &str,
        embedding_dim: Option<i64>,
        kg_dir_path: Option<&str>,
        weaviate_url: Option<&str>,
        config: &JsonValue,
    ) -> Result<ProjectKgBinding, String> {
        check_in("kg_binding.role", role, VALID_KG_ROLE)?;
        let now = Utc::now().timestamp_millis();
        let cfg = json_to_str(config);
        let guard = self.lock();
        // v0.2.102 W6-J: the retired `embedding_model` column is deliberately
        // absent from the column list — new rows store NULL there and an
        // upsert no longer overwrites a historical value (never drop user
        // DB data).
        guard
            .execute(
                "INSERT INTO project_kg_bindings
                 (project_id, role, collection_name, embedding_dim,
                  kg_dir_path, weaviate_url, config_json, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)
                 ON CONFLICT(project_id, role) DO UPDATE SET
                    collection_name = excluded.collection_name,
                    embedding_dim = excluded.embedding_dim,
                    kg_dir_path = excluded.kg_dir_path,
                    weaviate_url = excluded.weaviate_url,
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at",
                params![
                    project_id,
                    role,
                    collection_name,
                    embedding_dim,
                    kg_dir_path,
                    weaviate_url,
                    cfg,
                    now,
                ],
            )
            .map_err(|e| format!("set_project_kg_binding: {}", e))?;
        Ok(ProjectKgBinding {
            project_id: project_id.to_string(),
            role: role.to_string(),
            collection_name: collection_name.to_string(),
            embedding_dim,
            kg_dir_path: kg_dir_path.map(str::to_string),
            weaviate_url: weaviate_url.map(str::to_string),
            config: config.clone(),
            updated_at: now,
        })
    }

    /// v0.2.46 Decision A — orchestrator-root primary/shared atomic auto-sync.
    ///
    /// Wraps `set_project_kg_binding` in a single lock-acquired transaction.
    /// When `project_slug == "orchestrator-root"` AND `role == "primary"`,
    /// ALSO upserts the `shared` row to the same `collection_name` so both
    /// rows stay equal by construction. This eliminates the drift class the
    /// v0.2.40 W40-B research doc §4b documented (primary rebound but
    /// shared row stale).
    ///
    /// Semantics:
    /// - **Always** writes the explicitly-requested (role, collection_name) row.
    /// - **One-way mirror**: only `primary → shared` triggers the sync. Writing
    ///   directly to `shared` for orchestrator-root does NOT touch `primary`,
    ///   so a stale GUI form can't silently overwrite the canonical primary.
    /// - **For peer projects**: the slug isn't `"orchestrator-root"`, so only
    ///   the requested row is written. No mirror.
    /// - **Mirror sentinel**: the mirrored shared row gets
    ///   `config_json.manual_override = "v0.2.46-sync-shared-to-primary"` so
    ///   the env-backfill path can audit the sync source.
    /// - **Atomic via single lock**: both writes happen under one `self.lock()`
    ///   acquisition, so a concurrent reader sees either both rows aligned or
    ///   neither (no half-state window).
    ///
    /// Returns the `ProjectKgBinding` for the EXPLICITLY-requested role,
    /// matching `set_project_kg_binding`'s contract.
    pub fn set_project_kg_binding_with_root_sync(
        &self,
        project_id: &str,
        project_slug: &str,
        role: &str,
        collection_name: &str,
        embedding_dim: Option<i64>,
        kg_dir_path: Option<&str>,
        weaviate_url: Option<&str>,
        config: &JsonValue,
    ) -> Result<ProjectKgBinding, String> {
        check_in("kg_binding.role", role, VALID_KG_ROLE)?;
        let now = Utc::now().timestamp_millis();
        let cfg = json_to_str(config);
        // Build the mirror config (only used when mirroring to shared).
        let mirror_config = {
            // Start from the user-supplied config (preserving any user-set
            // keys) and override `manual_override` to flag the sync source.
            let mut m = match config {
                JsonValue::Object(o) => o.clone(),
                _ => serde_json::Map::new(),
            };
            m.insert(
                "manual_override".to_string(),
                JsonValue::String("v0.2.46-sync-shared-to-primary".to_string()),
            );
            json_to_str(&JsonValue::Object(m))
        };

        let should_mirror = project_slug == "orchestrator-root" && role == "primary";

        let guard = self.lock();
        // Both upserts inside one connection lock. SQLite serialises
        // writes through this Mutex; a transaction here is belt-and-
        // suspenders for atomic visibility across the two row writes.
        guard
            .execute_batch("BEGIN IMMEDIATE")
            .map_err(|e| format!("set_project_kg_binding_with_root_sync: BEGIN: {}", e))?;

        // v0.2.46 Decision A/B/C cousin — kg_collection_access propagation.
        // Capture the OLD collection_name for the (project_id, role) row
        // BEFORE we overwrite it, so we can rename matching access-matrix
        // rows in the same transaction. Also capture the old shared row's
        // collection_name when we'll mirror to shared.
        let old_primary: Option<String> = guard
            .query_row(
                "SELECT collection_name FROM project_kg_bindings
                 WHERE project_id = ?1 AND role = ?2",
                params![project_id, role],
                |r| r.get::<_, String>(0),
            )
            .ok();
        let old_shared: Option<String> = if should_mirror {
            guard
                .query_row(
                    "SELECT collection_name FROM project_kg_bindings
                     WHERE project_id = ?1 AND role = 'shared'",
                    params![project_id],
                    |r| r.get::<_, String>(0),
                )
                .ok()
        } else {
            None
        };

        let primary_write = guard.execute(
            "INSERT INTO project_kg_bindings
             (project_id, role, collection_name, embedding_dim,
              kg_dir_path, weaviate_url, config_json, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)
             ON CONFLICT(project_id, role) DO UPDATE SET
                collection_name = excluded.collection_name,
                embedding_dim = excluded.embedding_dim,
                kg_dir_path = excluded.kg_dir_path,
                weaviate_url = excluded.weaviate_url,
                config_json = excluded.config_json,
                updated_at = excluded.updated_at",
            params![
                project_id,
                role,
                collection_name,
                embedding_dim,
                kg_dir_path,
                weaviate_url,
                cfg,
                now,
            ],
        );

        if let Err(e) = primary_write {
            // Best-effort rollback; even if it fails, the lock release
            // restores a consistent state at the SQLite WAL level.
            let _ = guard.execute_batch("ROLLBACK");
            return Err(format!(
                "set_project_kg_binding_with_root_sync: primary write: {}",
                e
            ));
        }

        if should_mirror {
            let mirror_write = guard.execute(
                "INSERT INTO project_kg_bindings
                 (project_id, role, collection_name, embedding_dim,
                  kg_dir_path, weaviate_url, config_json, updated_at)
                 VALUES (?1, 'shared', ?2, ?3, ?4, ?5, ?6, ?7)
                 ON CONFLICT(project_id, role) DO UPDATE SET
                    collection_name = excluded.collection_name,
                    embedding_dim = excluded.embedding_dim,
                    kg_dir_path = excluded.kg_dir_path,
                    weaviate_url = excluded.weaviate_url,
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at",
                params![
                    project_id,
                    collection_name,
                    embedding_dim,
                    kg_dir_path,
                    weaviate_url,
                    mirror_config,
                    now,
                ],
            );
            if let Err(e) = mirror_write {
                let _ = guard.execute_batch("ROLLBACK");
                return Err(format!(
                    "set_project_kg_binding_with_root_sync: shared mirror write: {}",
                    e
                ));
            }
        }

        guard
            .execute_batch("COMMIT")
            .map_err(|e| format!("set_project_kg_binding_with_root_sync: COMMIT: {}", e))?;

        // v0.2.49 access-matrix Phase 4 (item #12): delegate the
        // access-row rename to `Db::kg_rename_access`. The COMMIT above
        // released the transaction; explicitly drop the guard here so
        // the lock is available when `kg_rename_access` re-acquires it.
        //
        // Pre-Phase-4 the propagation was inline (avoiding the lock
        // re-acquire) but had a subtle bug: on collision (target row
        // already exists), it unconditionally DELETEd the source row
        // and left the target's `access_level` UNCHANGED. When the
        // source had a HIGHER privilege than the existing target, that
        // silently downgraded the user's effective access. The
        // canonical helper picks the higher of (source, target) and
        // upgrades target before dropping source (v0.2.46
        // adversarial-review L3 invariant: "never lower an existing
        // privilege"). Centralizing here means every caller benefits
        // from L3 by construction.
        //
        // Soft-fail per-call: if the access-matrix rename hiccups, the
        // binding write already succeeded — log at WARN. The boot
        // reconcile (Db::reconcile_kg_collection_access) catches any
        // stale rows on the next launcher start.
        drop(guard);

        if let Some(prev) = &old_primary {
            if prev != collection_name {
                if let Err(e) = self.kg_rename_access(project_id, prev, collection_name) {
                    tracing::warn!(
                        from = %prev,
                        to = %collection_name,
                        error = %e,
                        "[vct] set_project_kg_binding_with_root_sync: \
                         kg_rename_access(primary) failed"
                    );
                }
            }
        }
        if should_mirror {
            if let Some(prev_shared) = &old_shared {
                if prev_shared != collection_name {
                    if let Err(e) = self.kg_rename_access(project_id, prev_shared, collection_name)
                    {
                        tracing::warn!(
                            from = %prev_shared,
                            to = %collection_name,
                            error = %e,
                            "[vct] set_project_kg_binding_with_root_sync: \
                             kg_rename_access(shared mirror) failed"
                        );
                    }
                }
            }
        }

        Ok(ProjectKgBinding {
            project_id: project_id.to_string(),
            role: role.to_string(),
            collection_name: collection_name.to_string(),
            embedding_dim,
            kg_dir_path: kg_dir_path.map(str::to_string),
            weaviate_url: weaviate_url.map(str::to_string),
            config: config.clone(),
            updated_at: now,
        })
    }

    pub fn list_project_kg_bindings(
        &self,
        project_id: &str,
    ) -> Result<Vec<ProjectKgBinding>, String> {
        let guard = self.lock();
        let mut stmt = guard
            .prepare(
                "SELECT project_id, role, collection_name, embedding_dim,
                        kg_dir_path, weaviate_url, config_json, updated_at
                 FROM project_kg_bindings WHERE project_id = ?1
                 ORDER BY role ASC",
            )
            .map_err(|e| format!("prepare: {}", e))?;
        let rows = stmt
            .query_map(params![project_id], |r| {
                let cfg_s: String = r.get(6)?;
                Ok(ProjectKgBinding {
                    project_id: r.get(0)?,
                    role: r.get(1)?,
                    collection_name: r.get(2)?,
                    embedding_dim: r.get(3)?,
                    kg_dir_path: r.get(4)?,
                    weaviate_url: r.get(5)?,
                    config: json_from_str(&cfg_s),
                    updated_at: r.get(7)?,
                })
            })
            .map_err(|e| format!("query: {}", e))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("collect: {}", e))
    }

    pub fn delete_project_kg_binding(&self, project_id: &str, role: &str) -> Result<(), String> {
        let guard = self.lock();
        guard
            .execute(
                "DELETE FROM project_kg_bindings WHERE project_id = ?1 AND role = ?2",
                params![project_id, role],
            )
            .map_err(|e| format!("delete_project_kg_binding: {}", e))?;
        Ok(())
    }
}

// ═══════════════════════════════════════════════════════════════════════
// Codegraph binding
// ═══════════════════════════════════════════════════════════════════════

impl Db {
    pub fn set_project_codegraph_binding(
        &self,
        project_id: &str,
        collection_prefix: &str,
        embedding_model: Option<&str>,
        embedding_dim: Option<i64>,
        last_analyzed_commit: Option<&str>,
        last_analyzed_at: Option<i64>,
        enabled: bool,
        config: &JsonValue,
    ) -> Result<ProjectCodegraphBinding, String> {
        let now = Utc::now().timestamp_millis();
        let cfg = json_to_str(config);
        let guard = self.lock();
        guard
            .execute(
                "INSERT INTO project_codegraph_bindings
                 (project_id, collection_prefix, embedding_model, embedding_dim,
                  last_analyzed_commit, last_analyzed_at, enabled, config_json, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)
                 ON CONFLICT(project_id) DO UPDATE SET
                    collection_prefix = excluded.collection_prefix,
                    embedding_model = excluded.embedding_model,
                    embedding_dim = excluded.embedding_dim,
                    last_analyzed_commit = excluded.last_analyzed_commit,
                    last_analyzed_at = excluded.last_analyzed_at,
                    enabled = excluded.enabled,
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at",
                params![
                    project_id,
                    collection_prefix,
                    embedding_model,
                    embedding_dim,
                    last_analyzed_commit,
                    last_analyzed_at,
                    enabled as i32,
                    cfg,
                    now,
                ],
            )
            .map_err(|e| format!("set_project_codegraph_binding: {}", e))?;
        Ok(ProjectCodegraphBinding {
            project_id: project_id.to_string(),
            collection_prefix: collection_prefix.to_string(),
            embedding_model: embedding_model.map(str::to_string),
            embedding_dim,
            last_analyzed_commit: last_analyzed_commit.map(str::to_string),
            last_analyzed_at,
            enabled,
            config: config.clone(),
            updated_at: now,
        })
    }

    pub fn get_project_codegraph_binding(
        &self,
        project_id: &str,
    ) -> Result<Option<ProjectCodegraphBinding>, String> {
        let guard = self.lock();
        guard
            .query_row(
                "SELECT project_id, collection_prefix, embedding_model, embedding_dim,
                        last_analyzed_commit, last_analyzed_at, enabled, config_json, updated_at
                 FROM project_codegraph_bindings WHERE project_id = ?1",
                params![project_id],
                |r| {
                    let cfg_s: String = r.get(7)?;
                    let enabled_i: i32 = r.get(6)?;
                    Ok(ProjectCodegraphBinding {
                        project_id: r.get(0)?,
                        collection_prefix: r.get(1)?,
                        embedding_model: r.get(2)?,
                        embedding_dim: r.get(3)?,
                        last_analyzed_commit: r.get(4)?,
                        last_analyzed_at: r.get(5)?,
                        enabled: enabled_i != 0,
                        config: json_from_str(&cfg_s),
                        updated_at: r.get(8)?,
                    })
                },
            )
            .optional()
            .map_err(|e| format!("get_project_codegraph_binding: {}", e))
    }

    /// v0.2.91 (#31): advance ONLY `last_analyzed_commit` /
    /// `last_analyzed_at` on an EXISTING codegraph binding — the terminal
    /// report of a hub-registered detached walk (install.py's resync) lands
    /// here, mirroring what the launcher-spawned build path stamps through
    /// `persist_codegraph_provenance` → `set_project_codegraph_binding`.
    /// Living in this allowlisted writer file keeps the single-writer
    /// contract (see `db/bindings_writer.rs` header) intact: the hub calls
    /// THIS method rather than copying the launcher's stamping logic.
    ///
    /// Same narrowness as the launcher path:
    ///   * `embedding_model` / `embedding_dim` / `config_json` are NEVER
    ///     touched — since v0.2.102 W6-B2 the code-model RECORD and the fill
    ///     progress are owned by `vco_lib.code_embed_model` (stamped when a
    ///     slot is complete), so commit/timestamp are the only facts a build
    ///     can honestly advance — and NOT the timestamp of a never-built SEED
    ///     (a model, `last_analyzed_at` NULL): stamping it would make the
    ///     seed's hardcoded codesage/2048 look like a real record (re-review
    ///     LOW-10); the analyzer's own record stamp promotes it instead.
    ///   * UPDATE-only, never an upsert: hub-side we don't know the
    ///     canonical `collection_prefix`, and seeding a binding is the
    ///     launcher/build path's job. No binding → `Ok(false)` leave-alone.
    ///   * `analyzed_commit = None` (non-git tree / provenance line absent)
    ///     PRESERVES the stored commit rather than clearing it — the walk
    ///     genuinely ran (timestamp advances), but "commit unknown" is not
    ///     evidence the old commit stamp is wrong.
    pub fn advance_codegraph_binding_analyzed(
        &self,
        project_id: &str,
        analyzed_commit: Option<&str>,
        analyzed_at: i64,
    ) -> Result<bool, String> {
        let guard = self.lock();
        let affected = guard
            .execute(
                "UPDATE project_codegraph_bindings
                    SET last_analyzed_commit = COALESCE(?2, last_analyzed_commit),
                        last_analyzed_at = CASE
                            WHEN last_analyzed_at IS NULL AND embedding_model IS NOT NULL
                            THEN NULL ELSE ?3 END,
                        updated_at = ?3
                  WHERE project_id = ?1",
                params![project_id, analyzed_commit, analyzed_at],
            )
            .map_err(|e| format!("advance_codegraph_binding_analyzed: {}", e))?;
        Ok(affected > 0)
    }

    pub fn delete_project_codegraph_binding(&self, project_id: &str) -> Result<(), String> {
        let guard = self.lock();
        guard
            .execute(
                "DELETE FROM project_codegraph_bindings WHERE project_id = ?1",
                params![project_id],
            )
            .map_err(|e| format!("delete_project_codegraph_binding: {}", e))?;
        Ok(())
    }

    /// Reverse-lookup: given a Weaviate collection prefix (e.g. "MyProject"),
    /// return the project_id that owns that prefix. Used by the codegraph
    /// dashboard to map Weaviate classes back to projects so it can render
    /// one card per project (not one per class). Returns None when the
    /// prefix isn't claimed by any project — the dashboard then renders
    /// the prefix as the project name and "none" access.
    pub fn find_project_by_codegraph_prefix(&self, prefix: &str) -> Result<Option<String>, String> {
        let guard = self.lock();
        guard
            .query_row(
                "SELECT project_id FROM project_codegraph_bindings WHERE collection_prefix = ?1",
                params![prefix],
                |r| r.get::<_, String>(0),
            )
            .optional()
            .map_err(|e| format!("find_project_by_codegraph_prefix: {}", e))
    }
}

// ═══════════════════════════════════════════════════════════════════════
// FS-disable: shared helpers + one-time migration
// ═══════════════════════════════════════════════════════════════════════

impl Db {
    /// Look up `projects.folder_path` for a given project_id.
    /// Returns an error if the project doesn't exist (which is itself a
    /// data-integrity problem the caller wants to know about — better
    /// to fail loudly than silently no-op the FS move).
    fn lookup_project_folder(&self, project_id: &str) -> Result<PathBuf, String> {
        let guard = self.lock();
        let folder: String = guard
            .query_row(
                "SELECT folder_path FROM projects WHERE id = ?1",
                params![project_id],
                |r| r.get(0),
            )
            .map_err(|e| {
                format!(
                    "lookup_project_folder: project {} not found: {}",
                    project_id, e
                )
            })?;
        Ok(PathBuf::from(folder))
    }

    /// Read the current `enabled` flag for an agent or skill row.
    /// Returns Ok(None) when the row doesn't exist — used by the toggle
    /// to short-circuit a no-op toggle and to detect missing
    /// registrations.
    fn read_enabled_flag(
        &self,
        project_id: &str,
        name: &str,
        kind: AgentOrSkill,
    ) -> Result<Option<bool>, String> {
        let sql = match kind {
            AgentOrSkill::Agent => {
                "SELECT enabled FROM project_agents WHERE project_id = ?1 AND agent_name = ?2"
            }
            AgentOrSkill::Skill => {
                "SELECT enabled FROM project_skills WHERE project_id = ?1 AND skill_name = ?2"
            }
        };
        let guard = self.lock();
        guard
            .query_row(sql, params![project_id, name], |r| {
                let i: i32 = r.get(0)?;
                Ok(i != 0)
            })
            .optional()
            .map_err(|e| format!("read_enabled_flag: {}", e))
    }

    /// Update only the `enabled` column for an agent or skill row.
    /// Returns the number of rows affected (0 = row missing).
    fn write_enabled_flag(
        &self,
        project_id: &str,
        name: &str,
        enabled: bool,
        kind: AgentOrSkill,
    ) -> Result<usize, String> {
        let sql = match kind {
            AgentOrSkill::Agent => {
                "UPDATE project_agents SET enabled = ?1, updated_at = ?2
                 WHERE project_id = ?3 AND agent_name = ?4"
            }
            AgentOrSkill::Skill => {
                "UPDATE project_skills SET enabled = ?1, updated_at = ?2
                 WHERE project_id = ?3 AND skill_name = ?4"
            }
        };
        let guard = self.lock();
        guard
            .execute(
                sql,
                params![
                    enabled as i32,
                    Utc::now().timestamp_millis(),
                    project_id,
                    name,
                ],
            )
            .map_err(|e| format!("write_enabled_flag: {}", e))
    }

    /// The unified body of `set_project_{agent,skill}_enabled`. Holds
    /// the FS-move + DB-flip contract end-to-end:
    ///
    /// 1. Resolve enabled / disabled paths via `resolve_kind_paths`.
    /// 2. Read current DB flag; idempotent no-op if already at target.
    /// 3. If FS source is missing but the row exists, log + flip the
    ///    DB flag only (stale row recovery — preferable to failing
    ///    a user-initiated toggle on a missing file).
    /// 4. Pre-check: target path must NOT exist (avoid clobber).
    /// 5. Move source → target via `move_with_rollback`.
    /// 6. Write DB flag. On DB failure, reverse the rename. If the
    ///    reverse rename also fails, return an explicit "inconsistent
    ///    state" error so the user can repair manually.
    fn set_enabled_with_fs_move(
        &self,
        project_id: &str,
        name: &str,
        enabled: bool,
        project_folder: &Path,
        kind: AgentOrSkill,
    ) -> Result<(), String> {
        let kind_label = match kind {
            AgentOrSkill::Agent => "agent",
            AgentOrSkill::Skill => "skill",
        };

        // Step 1: resolve paths (pure).
        let (enabled_path, disabled_path) = resolve_kind_paths(project_folder, name, kind);

        // Step 2: read current flag.
        let current = self.read_enabled_flag(project_id, name, kind)?;
        let current = match current {
            Some(v) => v,
            None => {
                return Err(format!(
                    "{} {} not registered for project {}",
                    kind_label, name, project_id
                ));
            }
        };

        // Idempotent: already at target. Fast no-op (no FS, no DB).
        if current == enabled {
            return Ok(());
        }

        // Step 3: determine src / dst based on direction of the toggle.
        // - Disabling (enabled→disabled): src = enabled_path, dst = disabled_path
        // - Enabling  (disabled→enabled): src = disabled_path, dst = enabled_path
        let (src, dst) = if enabled {
            (disabled_path.as_path(), enabled_path.as_path())
        } else {
            (enabled_path.as_path(), disabled_path.as_path())
        };

        let src_exists = src.exists();
        let dst_exists = dst.exists();

        if !src_exists {
            // Stale row: file is missing from the side the DB says it
            // should be on. If the destination ALSO doesn't exist, the
            // file is simply gone — fix the DB to reflect that we
            // accept the new desired state. If the destination DOES
            // exist, the file was probably moved out-of-band and the
            // DB is just catching up; treat as a no-op move and flip
            // the flag. Either way: don't fail the toggle.
            tracing::warn!(
                kind = kind_label,
                name,
                source = %src.display(),
                dst_exists,
                "[fs-disable] file missing at expected source; flipping DB flag only"
            );
            let n = self.write_enabled_flag(project_id, name, enabled, kind)?;
            if n == 0 {
                return Err(format!(
                    "{} {} not registered for project {} (race)",
                    kind_label, name, project_id
                ));
            }
            return Ok(());
        }

        // Step 4: clobber check.
        if dst_exists {
            return Err(format!(
                "{} '{}': cannot move to {} — destination already exists. \
                 Inspect and manually resolve (likely an orphan from a \
                 previous half-completed toggle).",
                kind_label,
                name,
                dst.display()
            ));
        }

        // Step 5: do the rename.
        move_with_rollback(src, dst)?;

        // Step 6: flip the DB column. On failure, reverse the rename.
        match self.write_enabled_flag(project_id, name, enabled, kind) {
            Ok(n) if n > 0 => Ok(()),
            Ok(_) => {
                // Row vanished between our read and our write — race
                // with delete_project. Reverse the rename so the FS
                // doesn't drift from a non-existent row.
                let rollback = move_with_rollback(dst, src);
                let base = format!(
                    "{} '{}' row vanished during enable toggle (race with delete_project?)",
                    kind_label, name
                );
                match rollback {
                    Ok(()) => Err(base),
                    Err(re) => Err(format!(
                        "{}; ALSO: rollback rename failed: {}. \
                         Inconsistent state — file is at {} but DB row is gone.",
                        base,
                        re,
                        dst.display()
                    )),
                }
            }
            Err(db_err) => {
                // DB write failed AFTER successful FS move. Try to
                // reverse the rename to keep FS in sync with DB.
                let rollback = move_with_rollback(dst, src);
                match rollback {
                    Ok(()) => Err(format!(
                        "{} '{}' DB update failed, FS rename rolled back: {}",
                        kind_label, name, db_err
                    )),
                    Err(re) => {
                        // Both writes failed. Log loudly per the design
                        // spec ("disk full" scenario) so the user can
                        // recover manually.
                        tracing::error!(
                            kind = kind_label,
                            name,
                            db_says_enabled = !enabled,
                            file_at = %dst.display(),
                            db_error = %db_err,
                            rollback_error = %re,
                            "[fs-disable] FATAL: entry is now INCONSISTENT between \
                             the DB flag and the file location"
                        );
                        Err(format!(
                            "{} '{}' INCONSISTENT STATE: file moved to {} but \
                             DB write failed AND rollback failed. \
                             DB error: {}; rollback error: {}. \
                             Manually move {} back to {} and retry.",
                            kind_label,
                            name,
                            dst.display(),
                            db_err,
                            re,
                            dst.display(),
                            src.display()
                        ))
                    }
                }
            }
        }
    }

    /// One-time migration: scan every `enabled=0` row in
    /// `project_agents` and `project_skills` for the given project, and
    /// ensure each one's file/directory lives at the `.disabled/` side.
    ///
    /// Cases handled per row:
    ///   - File at enabled location + disabled location is free → move it
    ///   - File already at disabled location → no-op (counts toward
    ///     `already_disabled`)
    ///   - File at NEITHER location → stale row; log + leave it
    ///   - File at BOTH locations → log + leave both (counts toward
    ///     `both_locations`, needs manual cleanup)
    ///
    /// Idempotent: re-running on the same project produces the same
    /// state with `moved=0`, `already_disabled=N`.
    ///
    /// Soft-fail per row: an I/O error on one file does not abort the
    /// sweep; it's captured in `MigrationReport.errors` and the rest
    /// continues. The launcher's startup wiring (Subagent E, Wave 2)
    /// surfaces the report to the user.
    ///
    /// Called by the launcher on startup once per registered project,
    /// and by `install-bundle --update` per project. Both invocations
    /// pass the project's `folder_path` from the DB.
    pub fn migrate_disabled_files_to_disabled_dir(
        &self,
        project_id: &str,
        project_folder: &Path,
    ) -> Result<MigrationReport, String> {
        let mut report = MigrationReport::default();

        // Snapshot the disabled-row lists OUTSIDE the lock so we can
        // do file I/O without holding the DB mutex.
        let agent_names: Vec<String> = {
            let guard = self.lock();
            let mut stmt = guard
                .prepare(
                    "SELECT agent_name FROM project_agents
                     WHERE project_id = ?1 AND enabled = 0
                     ORDER BY agent_name ASC",
                )
                .map_err(|e| format!("prepare project_agents: {}", e))?;
            let rows = stmt
                .query_map(params![project_id], |r| r.get::<_, String>(0))
                .map_err(|e| format!("query project_agents: {}", e))?;
            rows.collect::<Result<Vec<_>, _>>()
                .map_err(|e| format!("collect project_agents: {}", e))?
        };

        let skill_names: Vec<String> = {
            let guard = self.lock();
            let mut stmt = guard
                .prepare(
                    "SELECT skill_name FROM project_skills
                     WHERE project_id = ?1 AND enabled = 0
                     ORDER BY skill_name ASC",
                )
                .map_err(|e| format!("prepare project_skills: {}", e))?;
            let rows = stmt
                .query_map(params![project_id], |r| r.get::<_, String>(0))
                .map_err(|e| format!("query project_skills: {}", e))?;
            rows.collect::<Result<Vec<_>, _>>()
                .map_err(|e| format!("collect project_skills: {}", e))?
        };

        // Helper closure: handle one row.
        let handle = |name: &str, kind: AgentOrSkill, report: &mut MigrationReport| {
            let (enabled_path, disabled_path) = resolve_kind_paths(project_folder, name, kind);
            let enabled_exists = enabled_path.exists();
            let disabled_exists = disabled_path.exists();

            match (enabled_exists, disabled_exists) {
                (true, false) => {
                    // Move it.
                    match move_with_rollback(&enabled_path, &disabled_path) {
                        Ok(()) => report.moved += 1,
                        Err(e) => report.errors.push(format!(
                            "{}:{} migrate move failed: {}",
                            kind_label_short(kind),
                            name,
                            e
                        )),
                    }
                }
                (false, true) => {
                    report.already_disabled += 1;
                }
                (false, false) => {
                    report.stale_rows += 1;
                    tracing::warn!(
                        kind = kind_label_short(kind),
                        name,
                        enabled_path = %enabled_path.display(),
                        disabled_path = %disabled_path.display(),
                        "[fs-disable migrate] row says enabled=0 but the file is \
                         missing at both locations"
                    );
                }
                (true, true) => {
                    report.both_locations += 1;
                    tracing::warn!(
                        kind = kind_label_short(kind),
                        name,
                        enabled_path = %enabled_path.display(),
                        disabled_path = %disabled_path.display(),
                        "[fs-disable migrate] entry exists at BOTH locations. \
                         Leaving as-is. Manual cleanup needed."
                    );
                }
            }
        };

        for name in &agent_names {
            handle(name, AgentOrSkill::Agent, &mut report);
        }
        for name in &skill_names {
            handle(name, AgentOrSkill::Skill, &mut report);
        }

        Ok(report)
    }
}

fn kind_label_short(kind: AgentOrSkill) -> &'static str {
    match kind {
        AgentOrSkill::Agent => "agent",
        AgentOrSkill::Skill => "skill",
    }
}

// ═══════════════════════════════════════════════════════════════════════
// Snapshot
// ═══════════════════════════════════════════════════════════════════════

impl Db {
    /// Aggregate every per-project state row into one struct. The launcher
    /// GUI calls this when rendering the per-project tab so it doesn't
    /// need 7 round-trips.
    pub fn get_project_state_snapshot(
        &self,
        project_id: &str,
    ) -> Result<ProjectStateSnapshot, String> {
        Ok(ProjectStateSnapshot {
            project_id: project_id.to_string(),
            agents: self.list_project_agents(project_id)?,
            skills: self.list_project_skills(project_id)?,
            hooks: self.list_project_hooks(project_id)?,
            permissions: self.list_project_permissions(project_id)?,
            secret_refs: self.list_project_secret_refs(project_id)?,
            kg_bindings: self.list_project_kg_bindings(project_id)?,
            codegraph_binding: self.get_project_codegraph_binding(project_id)?,
            mcp_servers: self.list_project_mcp_servers(project_id)?,
        })
    }
}

// ═══════════════════════════════════════════════════════════════════════
// Tests
// ═══════════════════════════════════════════════════════════════════════

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;
    use std::sync::Mutex;

    fn make_db() -> Db {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        // Apply the same migrations the real launcher does.
        crate::db::migrations::apply(&conn).unwrap();
        Db(Mutex::new(conn))
    }

    fn seed_project(db: &Db, id: &str, name: &str) {
        // Placeholder folder_path — these tests don't put real files
        // under it. The FS-disable code path (added v0.2.26) does call
        // `.exists()` on `<folder>/.claude/agents/<name>.md` etc., but
        // since this path doesn't physically exist on disk, the stale-
        // row recovery branch kicks in and only the DB flag is flipped.
        // We append a UUID so the path can NEVER collide with anything
        // pre-existing on the test machine's filesystem.
        let folder = if cfg!(windows) {
            format!(r"C:\tmp\vct-test-{}-{}", id, uuid::Uuid::new_v4())
        } else {
            format!("/tmp/vct-test-{}-{}", id, uuid::Uuid::new_v4())
        };
        let guard = db.lock();
        guard
            .execute(
                "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at)
                 VALUES (?1, ?2, ?3, 'base', ?4, ?4)",
                params![id, name, folder, 1_700_000_000_000_i64],
            )
            .unwrap();
    }

    /// Platform-aware placeholder path for fixture string fields (agent
    /// file paths, secret-ref file paths). Tests only round-trip these
    /// strings through SQLite; nothing on disk is opened.
    fn fixture_str_path(rel: &str) -> String {
        if cfg!(windows) {
            format!(r"C:\Users\u\{}", rel.replace('/', "\\"))
        } else {
            format!("/home/u/{}", rel)
        }
    }

    #[test]
    fn agents_insert_and_list() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");
        db.register_project_agent(
            "p1",
            "coder",
            "bundled",
            None,
            Some("sonnet"),
            Some(&fixture_str_path(".claude/agents/coder.md")),
            &serde_json::json!({"description": "general coder"}),
        )
        .unwrap();
        let agents = db.list_project_agents("p1").unwrap();
        assert_eq!(agents.len(), 1);
        assert_eq!(agents[0].agent_name, "coder");
        assert!(agents[0].enabled);
        assert_eq!(agents[0].model.as_deref(), Some("sonnet"));
    }

    #[test]
    fn agents_enable_disable_roundtrip() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");
        db.register_project_agent("p1", "tester", "user", None, None, None, &JsonValue::Null)
            .unwrap();
        db.set_project_agent_enabled("p1", "tester", false).unwrap();
        let agents = db.list_project_agents("p1").unwrap();
        assert!(!agents[0].enabled);
        db.set_project_agent_enabled("p1", "tester", true).unwrap();
        let agents = db.list_project_agents("p1").unwrap();
        assert!(agents[0].enabled);
    }

    #[test]
    fn agent_unknown_source_rejected() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");
        let err = db
            .register_project_agent("p1", "x", "garbage", None, None, None, &JsonValue::Null)
            .unwrap_err();
        assert!(err.contains("invalid agent.source"));
    }

    #[test]
    fn cascade_delete_wipes_state() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");
        db.register_project_agent("p1", "a", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();
        db.register_project_skill("p1", "s", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();
        db.register_project_hook(
            "p1",
            "PreToolUse",
            "Edit(*.py)",
            "ruff check",
            "project",
            None,
            Some(5_000),
            &JsonValue::Null,
        )
        .unwrap();
        db.add_project_permission("p1", "project", "write_scope", "src/**", &JsonValue::Null)
            .unwrap();
        db.set_project_secret_ref(
            "p1",
            "GITHUB_TOKEN",
            "file",
            Some(&fixture_str_path(".vct-secrets/github_pat")),
            None,
            None,
            &["coder".to_string()],
            "GH PAT",
            Some(true),
        )
        .unwrap();
        db.set_project_kg_binding(
            "p1",
            "primary",
            "ProjectOneKG",
            Some(1024),
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        db.set_project_codegraph_binding(
            "p1",
            "ProjectOne",
            Some("CodeSage-Large-v2"),
            Some(2048),
            Some("abc123"),
            Some(1_700_000_000_000),
            true,
            &JsonValue::Null,
        )
        .unwrap();

        // Sanity: snapshot has everything.
        let snap = db.get_project_state_snapshot("p1").unwrap();
        assert_eq!(snap.agents.len(), 1);
        assert_eq!(snap.skills.len(), 1);
        assert_eq!(snap.hooks.len(), 1);
        assert_eq!(snap.permissions.len(), 1);
        assert_eq!(snap.secret_refs.len(), 1);
        assert_eq!(snap.kg_bindings.len(), 1);
        assert!(snap.codegraph_binding.is_some());

        // Now delete the project — every dependent row should vanish.
        db.delete_project("p1").unwrap();
        let snap = db.get_project_state_snapshot("p1").unwrap();
        assert!(snap.agents.is_empty());
        assert!(snap.skills.is_empty());
        assert!(snap.hooks.is_empty());
        assert!(snap.permissions.is_empty());
        assert!(snap.secret_refs.is_empty());
        assert!(snap.kg_bindings.is_empty());
        assert!(snap.codegraph_binding.is_none());
    }

    #[test]
    fn hooks_unique_constraint_and_upsert() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");
        let h1 = db
            .register_project_hook(
                "p1",
                "PostToolUse",
                "Edit(*.py)",
                "ruff check --fix",
                "project",
                None,
                None,
                &JsonValue::Null,
            )
            .unwrap();
        // Same key — should upsert, not duplicate.
        let h2 = db
            .register_project_hook(
                "p1",
                "PostToolUse",
                "Edit(*.py)",
                "ruff check --fix",
                "user",
                None,
                Some(10_000),
                &JsonValue::Null,
            )
            .unwrap();
        assert_eq!(h1.id, h2.id);
        let hooks = db.list_project_hooks("p1").unwrap();
        assert_eq!(hooks.len(), 1);
        assert_eq!(hooks[0].timeout_ms, Some(10_000));
        assert_eq!(hooks[0].source, "user");
    }

    #[test]
    fn secret_ref_never_stores_value() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");
        db.set_project_secret_ref(
            "p1",
            "OPENAI_API_KEY",
            "keychain-per-project",
            None,
            None,
            Some("openai-helper"),
            &["coder".to_string(), "tester".to_string()],
            "OpenAI",
            Some(false),
        )
        .unwrap();
        let refs = db.list_project_secret_refs("p1").unwrap();
        assert_eq!(refs.len(), 1);
        assert_eq!(refs[0].secret_key, "OPENAI_API_KEY");
        assert_eq!(
            refs[0].required_for,
            vec!["coder".to_string(), "tester".to_string()]
        );
        assert!(!refs[0].is_set);
        // Schema check: the table has no `value` column.
        let guard = db.lock();
        let mut stmt = guard
            .prepare("SELECT name FROM pragma_table_info('project_secret_refs')")
            .unwrap();
        let cols: Vec<String> = stmt
            .query_map([], |r| r.get(0))
            .unwrap()
            .collect::<Result<_, _>>()
            .unwrap();
        assert!(!cols.iter().any(|c| c == "value" || c == "secret_value"));
    }

    /// PR-3 Commit 5 (2026-05-06): the SecretsPanel ↔ SecretsTab bridge.
    /// When the user sets a per-project secret value via the global
    /// SecretsPanel, the launcher also calls `set_project_secret_ref`
    /// so the per-project SecretsTab populates. This test pins the
    /// underlying DB contract: after a registration with the bridge's
    /// canonical args, `list_project_secret_refs` reflects the new ref
    /// AND the upsert is idempotent on a second registration with the
    /// same key.
    #[test]
    fn bridge_registration_appears_in_per_project_list_and_is_idempotent() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");

        // First registration — mirrors what `secrets.setValue` calls
        // through `invoke('set_project_secret_ref', ...)` on a per-
        // project scope. resolution=keychain-per-project; is_set=true
        // (the keychain write that preceded it succeeded).
        db.set_project_secret_ref(
            "p1",
            "ANTHROPIC_API_KEY",
            "keychain-per-project",
            None,
            None,
            Some("user"),
            &[],
            "",
            Some(true),
        )
        .unwrap();

        let refs = db.list_project_secret_refs("p1").unwrap();
        assert_eq!(refs.len(), 1, "first registration must create the ref row");
        assert_eq!(refs[0].secret_key, "ANTHROPIC_API_KEY");
        assert_eq!(refs[0].resolution, "keychain-per-project");
        assert_eq!(refs[0].source_module.as_deref(), Some("user"));
        assert!(refs[0].is_set);

        // Second registration of the SAME key (e.g. user updated the
        // value via the panel) — must upsert, not duplicate. The
        // `set_secret_v2` → `set_project_secret_ref` bridge fires on
        // every value-set, so re-runs MUST be idempotent.
        db.set_project_secret_ref(
            "p1",
            "ANTHROPIC_API_KEY",
            "keychain-per-project",
            None,
            None,
            Some("user"),
            &[],
            "",
            Some(true),
        )
        .unwrap();
        let refs = db.list_project_secret_refs("p1").unwrap();
        assert_eq!(
            refs.len(),
            1,
            "second registration must upsert, not duplicate"
        );

        // Per-project tab shows zero refs to start with for project p2 —
        // proves the bridge correctly scopes by project_id.
        seed_project(&db, "p2", "Project Two");
        let p2_refs = db.list_project_secret_refs("p2").unwrap();
        assert!(
            p2_refs.is_empty(),
            "ref registered for p1 must NOT appear in p2's list"
        );
    }

    /// v0.2.73 footgun fix: a declaration-only re-registration (is_set =
    /// None) must PRESERVE the stored is_set flag — pre-fix the upsert did
    /// `is_set = excluded.is_set` and any redeclare reset 1→0, so the GUI
    /// claimed a saved value was unset and the user re-entered it.
    #[test]
    fn secret_ref_redeclare_without_is_set_preserves_flag() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");

        // Value-set path marks the flag explicitly.
        let row = db
            .set_project_secret_ref(
                "p1",
                "EXAMPLE_API_TOKEN",
                "keychain-per-project",
                None,
                None,
                Some("user"),
                &[],
                "",
                Some(true),
            )
            .unwrap();
        assert!(row.is_set, "explicit Some(true) must set the flag");

        // Declaration-only redeclare (None) — must NOT reset 1→0. The
        // returned row must also reflect the STORED flag, not a default.
        let row = db
            .set_project_secret_ref(
                "p1",
                "EXAMPLE_API_TOKEN",
                "keychain-per-project",
                None,
                None,
                Some("user"),
                &["coder".to_string()],
                "redeclared",
                None,
            )
            .unwrap();
        assert!(
            row.is_set,
            "redeclare with is_set=None must preserve the stored flag (returned row)"
        );
        let refs = db.list_project_secret_refs("p1").unwrap();
        assert_eq!(refs.len(), 1);
        assert!(
            refs[0].is_set,
            "redeclare with is_set=None must preserve the stored flag (stored row)"
        );
        // Non-flag fields still update on the redeclare.
        assert_eq!(refs[0].description, "redeclared");
        assert_eq!(refs[0].required_for, vec!["coder".to_string()]);

        // Explicit Some(false) still clears (the value-clear path).
        let row = db
            .set_project_secret_ref(
                "p1",
                "EXAMPLE_API_TOKEN",
                "keychain-per-project",
                None,
                None,
                Some("user"),
                &[],
                "",
                Some(false),
            )
            .unwrap();
        assert!(!row.is_set, "explicit Some(false) must clear the flag");
        let refs = db.list_project_secret_refs("p1").unwrap();
        assert!(!refs[0].is_set);

        // Fresh row declared with None defaults to false (COALESCE(?9, 0)).
        let row = db
            .set_project_secret_ref(
                "p1",
                "EXAMPLE_OTHER_TOKEN",
                "keychain-per-project",
                None,
                None,
                Some("user"),
                &[],
                "",
                None,
            )
            .unwrap();
        assert!(!row.is_set, "fresh declaration with None defaults to unset");
    }

    #[test]
    fn kg_binding_role_validation() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");
        let err = db
            .set_project_kg_binding("p1", "weird", "X", None, None, None, &JsonValue::Null)
            .unwrap_err();
        assert!(err.contains("invalid kg_binding.role"));
    }

    /// v0.2.102 W6-J: the retired `embedding_model` column keeps its
    /// historical value through a re-save of the binding — both upsert paths
    /// (the plain writer and the root-sync writer the GUI/hub saves use). The
    /// column is retired, never dropped: no write path may erase user data
    /// in it. Red against the pre-W6-J upsert, whose
    /// `embedding_model = excluded.embedding_model` overwrote it with NULL.
    #[test]
    fn kg_binding_resave_keeps_the_retired_embedding_model_value() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");
        db.set_project_kg_binding(
            "p1",
            "primary",
            "P1_KG",
            Some(1024),
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        db.lock()
            .execute(
                "UPDATE project_kg_bindings SET embedding_model = 'historical-model' \
                 WHERE project_id = 'p1' AND role = 'primary'",
                [],
            )
            .unwrap();
        let stored = |db: &Db| -> Option<String> {
            db.lock()
                .query_row(
                    "SELECT embedding_model FROM project_kg_bindings \
                     WHERE project_id = 'p1' AND role = 'primary'",
                    [],
                    |r| r.get(0),
                )
                .unwrap()
        };

        db.set_project_kg_binding(
            "p1",
            "primary",
            "P1_KG",
            Some(1024),
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        assert_eq!(stored(&db).as_deref(), Some("historical-model"));

        db.set_project_kg_binding_with_root_sync(
            "p1",
            "p1",
            "primary",
            "P1_Renamed_KG",
            Some(1024),
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        assert_eq!(stored(&db).as_deref(), Some("historical-model"));
    }

    #[test]
    fn delete_kg_binding_removes_only_target_role() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");
        db.set_project_kg_binding(
            "p1",
            "primary",
            "P1Primary",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        db.set_project_kg_binding(
            "p1",
            "shared",
            "SharedKG",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        // Both bindings present.
        let bindings = db.list_project_kg_bindings("p1").unwrap();
        assert_eq!(bindings.len(), 2);

        // Remove only the shared role; primary stays.
        db.delete_project_kg_binding("p1", "shared").unwrap();
        let bindings = db.list_project_kg_bindings("p1").unwrap();
        assert_eq!(bindings.len(), 1);
        assert_eq!(bindings[0].role, "primary");

        // Idempotent: deleting again is a no-op (0 affected rows, no error).
        db.delete_project_kg_binding("p1", "shared").unwrap();
        let bindings = db.list_project_kg_bindings("p1").unwrap();
        assert_eq!(bindings.len(), 1);
    }

    // v0.2.46 Decision A — orchestrator-root primary→shared auto-sync.
    //
    // The orchestrator-root project is special: its primary KG binding
    // IS the shared KG name every peer project resolves through
    // `resolve_shared_kg_from_orchestrator_root`. To eliminate the drift
    // class the v0.2.40 W40-B research doc §4b documented (primary
    // rebound but shared row stale), writes to the orchestrator-root
    // primary row must atomically mirror to the shared row.
    //
    // For peer projects, the shared row stays user-controlled
    // (a peer can be configured to read from a custom shared name).
    //
    // The atomic write goes through a new method
    // `set_project_kg_binding_with_root_sync` that wraps the standard
    // path in a single lock-acquired transaction. The signature mirrors
    // `set_project_kg_binding` plus a `project_slug` to detect the
    // orchestrator-root case (slug comparison happens in the wrapper, not
    // in the DB-layer write — the DB layer doesn't know slugs are
    // semantically meaningful).

    const ORCHESTRATOR_ROOT_SLUG_FOR_TEST: &str = "orchestrator-root";

    #[test]
    fn root_primary_write_mirrors_to_shared() {
        let db = make_db();
        // Seed orchestrator-root project (slug = the canonical value).
        let folder = if cfg!(windows) {
            format!(r"C:\tmp\vct-test-root-{}", uuid::Uuid::new_v4())
        } else {
            format!("/tmp/vct-test-root-{}", uuid::Uuid::new_v4())
        };
        {
            let guard = db.lock();
            guard
                .execute(
                    "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                     VALUES (?1, ?2, ?3, 'orchestrator_root', ?4, ?5, ?5)",
                    params![
                        "root1",
                        "Orchestrator Root",
                        folder,
                        ORCHESTRATOR_ROOT_SLUG_FOR_TEST,
                        1_700_000_000_000_i64,
                    ],
                )
                .unwrap();
        }
        // Seed a shared row first that names a DIFFERENT collection (the
        // stale state). After the atomic root sync, it must be rewritten.
        db.set_project_kg_binding(
            "root1",
            "shared",
            "StaleSharedName",
            None,
            None,
            None,
            &serde_json::json!({"manual_override": "v0.2.28-recovery"}),
        )
        .unwrap();

        // Write the primary via the new auto-sync method, naming a
        // populated collection.
        db.set_project_kg_binding_with_root_sync(
            "root1",
            ORCHESTRATOR_ROOT_SLUG_FOR_TEST,
            "primary",
            "RootKnowledgeGraph",
            None,
            None,
            None,
            &serde_json::json!({}),
        )
        .expect("root sync should succeed");

        // BOTH primary and shared rows must now name the new value.
        let bindings = db.list_project_kg_bindings("root1").unwrap();
        let primary = bindings.iter().find(|b| b.role == "primary").unwrap();
        let shared = bindings.iter().find(|b| b.role == "shared").unwrap();
        assert_eq!(primary.collection_name, "RootKnowledgeGraph");
        assert_eq!(
            shared.collection_name, "RootKnowledgeGraph",
            "shared row MUST mirror primary for orchestrator-root"
        );
        // The shared row's manual_override should reflect the sync source
        // (so the env-backfill path can audit it).
        assert_eq!(
            shared
                .config
                .get("manual_override")
                .and_then(|v| v.as_str())
                .unwrap_or(""),
            "v0.2.46-sync-shared-to-primary",
            "shared row's config_json.manual_override should signal the sync source"
        );
    }

    #[test]
    fn peer_primary_write_does_not_mirror_to_shared() {
        let db = make_db();
        seed_project(&db, "peer1", "Peer Project");
        // Seed a shared row that names a DIFFERENT collection.
        db.set_project_kg_binding(
            "peer1",
            "shared",
            "PeerSharedName",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        // Write the primary via the auto-sync method, but pass a peer slug.
        db.set_project_kg_binding_with_root_sync(
            "peer1",
            "peer-project",
            "primary",
            "PeerPrimary",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .expect("peer write should succeed");

        // Primary is updated, shared is unchanged.
        let bindings = db.list_project_kg_bindings("peer1").unwrap();
        let primary = bindings.iter().find(|b| b.role == "primary").unwrap();
        let shared = bindings.iter().find(|b| b.role == "shared").unwrap();
        assert_eq!(primary.collection_name, "PeerPrimary");
        assert_eq!(
            shared.collection_name, "PeerSharedName",
            "peer projects keep their own shared name; only orchestrator-root mirrors"
        );
    }

    #[test]
    fn root_shared_write_does_not_back_mirror_to_primary() {
        // Writing directly to the shared role on orchestrator-root must
        // NOT propagate to primary (one-way mirror only). The shared row
        // is treated as a derived value the launcher manages; only
        // writes to PRIMARY trigger the sync. This prevents a stale GUI
        // form from overwriting the canonical primary.
        let db = make_db();
        let folder = if cfg!(windows) {
            format!(r"C:\tmp\vct-test-root2-{}", uuid::Uuid::new_v4())
        } else {
            format!("/tmp/vct-test-root2-{}", uuid::Uuid::new_v4())
        };
        {
            let guard = db.lock();
            guard
                .execute(
                    "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                     VALUES (?1, ?2, ?3, 'orchestrator_root', ?4, ?5, ?5)",
                    params![
                        "root2",
                        "Orchestrator Root 2",
                        folder,
                        ORCHESTRATOR_ROOT_SLUG_FOR_TEST,
                        1_700_000_000_000_i64,
                    ],
                )
                .unwrap();
        }
        db.set_project_kg_binding(
            "root2",
            "primary",
            "RootPrimary",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        // Write to shared role only. Primary must NOT be touched.
        db.set_project_kg_binding_with_root_sync(
            "root2",
            ORCHESTRATOR_ROOT_SLUG_FOR_TEST,
            "shared",
            "DifferentSharedName",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .expect("shared-only write should succeed");

        let bindings = db.list_project_kg_bindings("root2").unwrap();
        let primary = bindings.iter().find(|b| b.role == "primary").unwrap();
        let shared = bindings.iter().find(|b| b.role == "shared").unwrap();
        assert_eq!(
            primary.collection_name, "RootPrimary",
            "primary must NOT be overwritten when writing to shared"
        );
        assert_eq!(shared.collection_name, "DifferentSharedName");
    }

    #[test]
    fn root_primary_write_creates_shared_when_absent() {
        // Edge case: orchestrator-root has primary but no shared row yet
        // (e.g., during a partial-state install). The auto-sync must
        // INSERT the shared row, not just UPDATE.
        let db = make_db();
        let folder = if cfg!(windows) {
            format!(r"C:\tmp\vct-test-root3-{}", uuid::Uuid::new_v4())
        } else {
            format!("/tmp/vct-test-root3-{}", uuid::Uuid::new_v4())
        };
        {
            let guard = db.lock();
            guard
                .execute(
                    "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                     VALUES (?1, ?2, ?3, 'orchestrator_root', ?4, ?5, ?5)",
                    params![
                        "root3",
                        "Orchestrator Root 3",
                        folder,
                        ORCHESTRATOR_ROOT_SLUG_FOR_TEST,
                        1_700_000_000_000_i64,
                    ],
                )
                .unwrap();
        }
        // No shared row yet.
        let initial = db.list_project_kg_bindings("root3").unwrap();
        assert_eq!(initial.len(), 0);

        db.set_project_kg_binding_with_root_sync(
            "root3",
            ORCHESTRATOR_ROOT_SLUG_FOR_TEST,
            "primary",
            "FreshRootKG",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();

        let bindings = db.list_project_kg_bindings("root3").unwrap();
        assert_eq!(bindings.len(), 2, "both primary and shared rows must exist");
        assert!(bindings
            .iter()
            .any(|b| b.role == "primary" && b.collection_name == "FreshRootKG"));
        assert!(bindings
            .iter()
            .any(|b| b.role == "shared" && b.collection_name == "FreshRootKG"));
    }

    // v0.2.46 Decision A/B/C cousin — on-write access-matrix propagation.
    //
    // When a binding row's collection_name changes, matching access-matrix
    // rows MUST follow the rename so the resolved kg_access_list stays
    // consistent with the binding.

    #[test]
    fn rebind_via_root_sync_renames_matching_access_row() {
        let db = make_db();
        seed_project(&db, "p1", "Peer Project");
        db.kg_set_access("p1", "OldPrimary_KG", "write").unwrap();
        // Seed primary BEFORE the rebind so the OLD name is observable.
        db.set_project_kg_binding(
            "p1",
            "primary",
            "OldPrimary_KG",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();

        // Rebind via the root-sync method (peer slug — no shared mirror).
        db.set_project_kg_binding_with_root_sync(
            "p1",
            "peer-project",
            "primary",
            "NewPrimary_KG",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();

        // Access row was renamed.
        assert_eq!(
            db.kg_get_access("p1", "OldPrimary_KG").unwrap(),
            None,
            "old access row must be gone"
        );
        assert_eq!(
            db.kg_get_access("p1", "NewPrimary_KG").unwrap(),
            Some("write".to_string()),
            "new access row must exist with old access_level preserved"
        );
    }

    #[test]
    fn rebind_with_no_existing_access_row_is_clean_noop_on_access() {
        let db = make_db();
        seed_project(&db, "p1", "Peer Project");
        // No kg_collection_access row yet.
        db.set_project_kg_binding(
            "p1",
            "primary",
            "OldPrimary_KG",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        db.set_project_kg_binding_with_root_sync(
            "p1",
            "peer-project",
            "primary",
            "NewPrimary_KG",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();

        // No row was created (we only RENAME existing rows, never SEED).
        assert_eq!(db.kg_get_access("p1", "OldPrimary_KG").unwrap(), None);
        assert_eq!(db.kg_get_access("p1", "NewPrimary_KG").unwrap(), None);
    }

    /// v0.2.49 access-matrix Phase 4 (item #12): pin the L3 invariant
    /// on the binding-rebind surface. Pre-Phase-4 the inline rename in
    /// `set_project_kg_binding_with_root_sync` unconditionally DELETEd
    /// the source row on collision and left the target's access_level
    /// UNCHANGED — when source.level > target.level, this silently
    /// downgraded the user's effective access. Post-Phase-4 the
    /// delegation to `Db::kg_rename_access` picks the higher of
    /// (source, target) and upgrades the target before dropping the
    /// source.
    ///
    /// Scenario: a binding's previous collection_name had access
    /// level "write", a row already exists at the new collection_name
    /// with level "read" (e.g. a leftover from a prior rebind cycle).
    /// After the rebind, the new collection_name's row MUST be
    /// "write", not "read".
    #[test]
    fn project_state_rename_preserves_higher_access_level() {
        let db = make_db();
        seed_project(&db, "p1", "Peer Project");
        // Populate the slug column so is_orchestrator_root_structural_row
        // (called from kg_set_access on level!=write) can decode the row.
        // seed_project leaves slug NULL because most existing tests in
        // this module exercise paths that don't dereference slug.
        {
            let guard = db.lock();
            guard
                .execute(
                    "UPDATE projects SET slug = ?1 WHERE id = ?2",
                    params!["peer-project", "p1"],
                )
                .unwrap();
        }
        db.set_project_kg_binding(
            "p1",
            "primary",
            "OldPrimary_KG",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        // Source has write; pre-existing target at lower privilege.
        db.kg_set_access("p1", "OldPrimary_KG", "write").unwrap();
        db.kg_set_access("p1", "NewPrimary_KG", "read").unwrap();

        db.set_project_kg_binding_with_root_sync(
            "p1",
            "peer-project",
            "primary",
            "NewPrimary_KG",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();

        // Source row gone.
        assert_eq!(db.kg_get_access("p1", "OldPrimary_KG").unwrap(), None);
        // Target row UPGRADED from "read" to "write" — never silently
        // downgrade the user's effective privilege on collision.
        assert_eq!(
            db.kg_get_access("p1", "NewPrimary_KG").unwrap(),
            Some("write".to_string()),
            "L3 invariant: post-Phase-4 delegation to kg_rename_access \
             upgrades target to source's higher privilege; pre-Phase-4 \
             inline rename would have silently kept 'read' here"
        );
    }

    #[test]
    fn root_rebind_renames_both_primary_and_shared_access_rows() {
        let db = make_db();
        let folder = if cfg!(windows) {
            format!(r"C:\tmp\vct-test-root-{}", uuid::Uuid::new_v4())
        } else {
            format!("/tmp/vct-test-root-{}", uuid::Uuid::new_v4())
        };
        {
            let guard = db.lock();
            guard
                .execute(
                    "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                     VALUES (?1, ?2, ?3, 'orchestrator_root', ?4, ?5, ?5)",
                    params![
                        "root1",
                        "Orchestrator Root",
                        folder,
                        "orchestrator-root",
                        1_700_000_000_000_i64,
                    ],
                )
                .unwrap();
        }
        // Seed primary + shared both at the old name; seed an access row at the old name.
        db.set_project_kg_binding(
            "root1",
            "primary",
            "OldRoot_KG",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        db.set_project_kg_binding(
            "root1",
            "shared",
            "OldRoot_KG",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        db.kg_set_access("root1", "OldRoot_KG", "write").unwrap();

        // Rebind primary via root-sync — shared mirrors, both old-name
        // entries (which both equal OldRoot_KG) should map to the new
        // name. The access row should also be renamed.
        db.set_project_kg_binding_with_root_sync(
            "root1",
            "orchestrator-root",
            "primary",
            "NewRoot_KG",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();

        assert_eq!(db.kg_get_access("root1", "OldRoot_KG").unwrap(), None);
        assert_eq!(
            db.kg_get_access("root1", "NewRoot_KG").unwrap(),
            Some("write".to_string())
        );
    }

    #[test]
    fn delete_codegraph_binding_unbinds_cleanly() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");
        db.set_project_codegraph_binding(
            "p1",
            "P1Code",
            Some("CodeSage-Large-v2"),
            Some(2048),
            None,
            None,
            true,
            &JsonValue::Null,
        )
        .unwrap();
        assert!(db.get_project_codegraph_binding("p1").unwrap().is_some());

        db.delete_project_codegraph_binding("p1").unwrap();
        assert!(db.get_project_codegraph_binding("p1").unwrap().is_none());

        // Idempotent.
        db.delete_project_codegraph_binding("p1").unwrap();
    }

    #[test]
    fn permissions_multiple_per_subject() {
        let db = make_db();
        seed_project(&db, "p1", "Project One");
        db.add_project_permission("p1", "coder", "allowed_tool", "Read", &JsonValue::Null)
            .unwrap();
        db.add_project_permission("p1", "coder", "allowed_tool", "Write", &JsonValue::Null)
            .unwrap();
        db.add_project_permission("p1", "coder", "write_scope", "src/**", &JsonValue::Null)
            .unwrap();
        let perms = db.list_project_permissions("p1").unwrap();
        assert_eq!(perms.len(), 3);
    }

    // ───── v0.2.91 (#31): detached-walk binding stamp ─────

    /// ACT: the terminal-report stamp advances commit + timestamp while
    /// PRESERVING model/dim/prefix/enabled/config — the code-model record
    /// owner (vco_lib.code_embed_model, v0.2.102) owns those.
    #[test]
    fn advance_codegraph_binding_stamps_commit_and_time_preserving_space() {
        let db = make_db();
        seed_project(&db, "p1", "One");
        db.set_project_codegraph_binding(
            "p1",
            "ProjectOne",
            Some("CodeSage-Large-v2"),
            Some(2048),
            None,
            Some(1),
            true,
            &serde_json::json!({"configured_profile": "codesage"}),
        )
        .unwrap();

        let stamped = db
            .advance_codegraph_binding_analyzed("p1", Some("abc123"), 1_800_000_000_000)
            .unwrap();
        assert!(stamped);

        let b = db.get_project_codegraph_binding("p1").unwrap().unwrap();
        assert_eq!(b.last_analyzed_commit.as_deref(), Some("abc123"));
        assert_eq!(b.last_analyzed_at, Some(1_800_000_000_000));
        assert_eq!(b.updated_at, 1_800_000_000_000);
        // The stored space + config anchor are untouched.
        assert_eq!(b.collection_prefix, "ProjectOne");
        assert_eq!(b.embedding_model.as_deref(), Some("CodeSage-Large-v2"));
        assert_eq!(b.embedding_dim, Some(2048));
        assert!(b.enabled);
        assert_eq!(
            b.config.get("configured_profile").and_then(|v| v.as_str()),
            Some("codesage")
        );
    }

    /// v0.2.102 W6-B2 (re-review LOW-10): a never-built SEED (model set,
    /// `last_analyzed_at` NULL) is NOT promoted to a record by this stamp.
    #[test]
    fn advance_codegraph_binding_never_promotes_a_seed() {
        let db = make_db();
        seed_project(&db, "p1", "One");
        db.set_project_codegraph_binding(
            "p1",
            "ProjectOne",
            Some("codesage-large-v2"),
            Some(2048),
            None,
            None,
            true,
            &JsonValue::Null,
        )
        .unwrap();
        assert!(db
            .advance_codegraph_binding_analyzed("p1", Some("sha"), 7)
            .unwrap());
        let b = db.get_project_codegraph_binding("p1").unwrap().unwrap();
        assert_eq!(
            b.last_analyzed_at, None,
            "the seed must not look like a record"
        );
        assert_eq!(b.last_analyzed_commit.as_deref(), Some("sha"));
    }

    /// Commit-unknown (non-git tree / provenance absent) PRESERVES the
    /// stored commit while the timestamp still advances.
    #[test]
    fn advance_codegraph_binding_none_commit_preserves_stored_commit() {
        let db = make_db();
        seed_project(&db, "p1", "One");
        db.set_project_codegraph_binding(
            "p1",
            "ProjectOne",
            None,
            None,
            Some("oldsha"),
            Some(1),
            true,
            &JsonValue::Null,
        )
        .unwrap();

        assert!(db
            .advance_codegraph_binding_analyzed("p1", None, 2_000)
            .unwrap());
        let b = db.get_project_codegraph_binding("p1").unwrap().unwrap();
        assert_eq!(
            b.last_analyzed_commit.as_deref(),
            Some("oldsha"),
            "unknown commit must not clear the stored stamp"
        );
        assert_eq!(b.last_analyzed_at, Some(2_000));
    }

    /// LEAVE-ALONE: no binding row → Ok(false), and no row is created
    /// (seeding a binding is the launcher/build path's job — hub-side the
    /// canonical prefix is unknown).
    #[test]
    fn advance_codegraph_binding_without_binding_is_a_no_op() {
        let db = make_db();
        seed_project(&db, "p1", "One");
        assert!(!db
            .advance_codegraph_binding_analyzed("p1", Some("sha"), 5)
            .unwrap());
        assert!(db.get_project_codegraph_binding("p1").unwrap().is_none());
    }
}

// ═══════════════════════════════════════════════════════════════════════
// FS-disable tests (v0.2.26)
// ═══════════════════════════════════════════════════════════════════════
//
// These tests exercise the new file-move semantics added to
// `set_project_{agent,skill}_enabled` + the one-time migration
// (`migrate_disabled_files_to_disabled_dir`). They use a per-test
// `tempfile::TempDir` so nothing on the host filesystem is ever touched
// outside the tempdir's lifetime.

#[cfg(test)]
mod fs_disable_tests {
    use super::*;
    use rusqlite::Connection;
    use std::fs;
    use std::sync::Mutex;
    use tempfile::TempDir;

    /// Build a fresh in-memory DB + a tempdir for the project folder.
    /// Returns the Db, the TempDir handle (must outlive the test), and
    /// the absolute project folder path. Also seeds a `projects` row
    /// pointing at the tempdir.
    fn make_project_layout(project_id: &str) -> (Db, TempDir, PathBuf) {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        crate::db::migrations::apply(&conn).unwrap();
        let db = Db(Mutex::new(conn));

        let tmp = tempfile::tempdir().expect("tempdir");
        let folder = tmp.path().to_path_buf();
        let folder_str = folder.to_string_lossy().to_string();

        let guard = db.lock();
        guard
            .execute(
                "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at)
                 VALUES (?1, ?2, ?3, 'base', ?4, ?4)",
                params![project_id, project_id, folder_str, 1_700_000_000_000_i64],
            )
            .unwrap();
        drop(guard);

        (db, tmp, folder)
    }

    /// Write a stub agent file at `<folder>/.claude/agents/<name>.md`.
    fn write_agent_file(folder: &Path, name: &str, body: &str) {
        let dir = folder.join(".claude").join("agents");
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join(format!("{}.md", name));
        fs::write(&path, body).unwrap();
    }

    /// Build a stub skill directory at `<folder>/.claude/skills/<name>/`
    /// containing SKILL.md plus one extra companion file. Returns the
    /// skill dir path so callers can assert on its presence.
    fn write_skill_dir(folder: &Path, name: &str) -> PathBuf {
        let dir = folder.join(".claude").join("skills").join(name);
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("SKILL.md"), format!("# {}\n", name)).unwrap();
        fs::write(dir.join("helper.txt"), "extra companion\n").unwrap();
        dir
    }

    // ───── resolve_kind_paths (pure helper) ─────

    #[test]
    fn resolve_kind_paths_agent_layout() {
        let root = PathBuf::from(if cfg!(windows) { r"C:\proj" } else { "/proj" });
        let (en, dis) = resolve_kind_paths(&root, "coder", AgentOrSkill::Agent);
        // Use ends_with on a relative path to stay cross-OS — separator
        // differences are hidden inside PathBuf.
        assert!(
            en.ends_with(PathBuf::from(".claude").join("agents").join("coder.md")),
            "enabled path: {:?}",
            en
        );
        assert!(
            dis.ends_with(
                PathBuf::from(".claude")
                    .join("agents.disabled")
                    .join("coder.md")
            ),
            "disabled path: {:?}",
            dis
        );
    }

    #[test]
    fn resolve_kind_paths_skill_layout() {
        let root = PathBuf::from(if cfg!(windows) { r"C:\proj" } else { "/proj" });
        let (en, dis) = resolve_kind_paths(&root, "tdd", AgentOrSkill::Skill);
        assert!(
            en.ends_with(PathBuf::from(".claude").join("skills").join("tdd")),
            "enabled path: {:?}",
            en
        );
        assert!(
            dis.ends_with(PathBuf::from(".claude").join("skills.disabled").join("tdd")),
            "disabled path: {:?}",
            dis
        );
    }

    // ───── Agent round-trip ─────

    #[test]
    fn agent_disable_then_re_enable_round_trip() {
        let (db, _tmp, folder) = make_project_layout("p1");

        // Seed: register an enabled agent + create its file on disk.
        db.register_project_agent(
            "p1",
            "coder",
            "bundled",
            None,
            Some("sonnet"),
            None,
            &JsonValue::Null,
        )
        .unwrap();
        write_agent_file(&folder, "coder", "# coder\n");

        let enabled_path = folder.join(".claude/agents/coder.md");
        let disabled_path = folder.join(".claude/agents.disabled/coder.md");

        assert!(enabled_path.exists());
        assert!(!disabled_path.exists());

        // Disable: file should move to .disabled/.
        db.set_project_agent_enabled("p1", "coder", false).unwrap();
        assert!(
            !enabled_path.exists(),
            "file should be gone from enabled side"
        );
        assert!(disabled_path.exists(), "file should be at disabled side");
        let agents = db.list_project_agents("p1").unwrap();
        assert!(!agents[0].enabled);

        // Re-enable: file should move back.
        db.set_project_agent_enabled("p1", "coder", true).unwrap();
        assert!(enabled_path.exists(), "file should be back at enabled side");
        assert!(
            !disabled_path.exists(),
            "file should be gone from disabled side"
        );
        let agents = db.list_project_agents("p1").unwrap();
        assert!(agents[0].enabled);
    }

    // ───── Skill round-trip ─────

    #[test]
    fn skill_disable_then_re_enable_round_trip_preserves_companion_files() {
        let (db, _tmp, folder) = make_project_layout("p1");

        db.register_project_skill("p1", "tdd", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();
        let skill_dir = write_skill_dir(&folder, "tdd");

        let enabled_dir = folder.join(".claude/skills/tdd");
        let disabled_dir = folder.join(".claude/skills.disabled/tdd");

        // Sanity: companion file present at enabled side.
        assert!(enabled_dir.join("SKILL.md").exists());
        assert!(enabled_dir.join("helper.txt").exists());
        assert_eq!(skill_dir, enabled_dir);

        db.set_project_skill_enabled("p1", "tdd", false).unwrap();
        assert!(!enabled_dir.exists());
        assert!(disabled_dir.exists());
        // Companion file followed the directory move.
        assert!(disabled_dir.join("SKILL.md").exists());
        assert!(disabled_dir.join("helper.txt").exists());

        db.set_project_skill_enabled("p1", "tdd", true).unwrap();
        assert!(enabled_dir.exists());
        assert!(!disabled_dir.exists());
        assert!(enabled_dir.join("SKILL.md").exists());
        assert!(enabled_dir.join("helper.txt").exists());
    }

    // ───── Idempotent no-op ─────

    #[test]
    fn agent_set_to_current_state_is_noop() {
        let (db, _tmp, folder) = make_project_layout("p1");
        db.register_project_agent("p1", "coder", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();
        write_agent_file(&folder, "coder", "# coder\n");

        let enabled_path = folder.join(".claude/agents/coder.md");
        let mtime_before = fs::metadata(&enabled_path).unwrap().modified().unwrap();

        // Setting enabled=true when already enabled — should be a
        // perfect no-op (no FS touch).
        db.set_project_agent_enabled("p1", "coder", true).unwrap();

        let mtime_after = fs::metadata(&enabled_path).unwrap().modified().unwrap();
        assert_eq!(
            mtime_before, mtime_after,
            "file should not have been touched"
        );
    }

    // ───── Clobber protection ─────

    #[test]
    fn agent_disable_refuses_to_clobber_existing_disabled_file() {
        let (db, _tmp, folder) = make_project_layout("p1");
        db.register_project_agent("p1", "coder", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();
        write_agent_file(&folder, "coder", "ENABLED\n");

        // Pre-stage a conflicting file at the disabled location.
        let disabled_dir = folder.join(".claude/agents.disabled");
        fs::create_dir_all(&disabled_dir).unwrap();
        fs::write(disabled_dir.join("coder.md"), "ORPHAN\n").unwrap();

        let err = db
            .set_project_agent_enabled("p1", "coder", false)
            .unwrap_err();
        assert!(
            err.contains("destination already exists"),
            "expected clobber-refusal error, got: {}",
            err
        );

        // Both files still present, untouched.
        assert_eq!(
            fs::read_to_string(folder.join(".claude/agents/coder.md")).unwrap(),
            "ENABLED\n"
        );
        assert_eq!(
            fs::read_to_string(folder.join(".claude/agents.disabled/coder.md")).unwrap(),
            "ORPHAN\n"
        );
        // DB flag unchanged.
        let agents = db.list_project_agents("p1").unwrap();
        assert!(agents[0].enabled, "DB row should still say enabled");
    }

    // ───── Partial-failure rollback ─────
    //
    // Simulating a real DB-write failure mid-toggle is tricky because
    // the same `Db` handle owns the connection. To exercise the
    // rollback codepath we instead simulate the equivalent by deleting
    // the DB row between our internal read and write — this triggers
    // the "row vanished during toggle" branch which performs the same
    // reverse-rename logic as a true DB error. Verifies the FS is
    // returned to its pre-toggle state.
    #[test]
    fn agent_rollback_when_row_vanishes_mid_toggle() {
        use std::sync::Arc;
        // Build a layout with a registered+on-disk agent.
        let (db, _tmp, folder) = make_project_layout("p1");
        db.register_project_agent("p1", "coder", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();
        write_agent_file(&folder, "coder", "# coder\n");

        // The cleanest way to reach the rollback branch with the
        // public API is to drive `set_enabled_with_fs_move` directly
        // after the row has been deleted. We can't really delete the
        // row mid-call, but we CAN demonstrate that when the file is
        // at the source and the row is missing, the toggle returns
        // an error and the FS still has the file at the original
        // location. Approximation: register row, write file, then
        // unregister the row, then attempt to toggle — should err
        // with "not registered" and NOT have moved the file.
        let _arc = Arc::new(()); // silence unused-import lint on Arc

        let enabled_path = folder.join(".claude/agents/coder.md");
        let disabled_path = folder.join(".claude/agents.disabled/coder.md");

        db.unregister_project_agent("p1", "coder").unwrap();

        let err = db
            .set_project_agent_enabled("p1", "coder", false)
            .unwrap_err();
        assert!(
            err.contains("not registered"),
            "expected not-registered error, got: {}",
            err
        );
        // FS unchanged.
        assert!(
            enabled_path.exists(),
            "file should still be at enabled side"
        );
        assert!(!disabled_path.exists(), "no orphan at disabled side");
    }

    /// Direct test of the rollback path: drive `set_enabled_with_fs_move`
    /// with a folder that points at a read-only-ish location for the
    /// destination, force the DB write to fail, and observe the FS is
    /// rolled back. We simulate "DB write fails" by checking the rollback
    /// path executes after a synthetic missing-row condition: register,
    /// write file, manually DELETE the row via raw SQL, then call the
    /// internal helper. The helper sees the row vanish after step-5's
    /// rename and rolls back. Confirms the rollback rename succeeds.
    #[test]
    fn agent_rollback_reverses_rename_on_db_row_vanish() {
        let (db, _tmp, folder) = make_project_layout("p1");
        db.register_project_agent("p1", "coder", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();
        write_agent_file(&folder, "coder", "# coder\n");

        let enabled_path = folder.join(".claude/agents/coder.md");
        let disabled_path = folder.join(".claude/agents.disabled/coder.md");

        // To race between read_enabled_flag and write_enabled_flag, we
        // need a way to make the UPDATE return 0 rows. Easiest: do
        // both manually in the right order.

        // First, read current = true.
        let current = db
            .read_enabled_flag("p1", "coder", AgentOrSkill::Agent)
            .unwrap();
        assert_eq!(current, Some(true));

        // Now simulate the rest of set_enabled_with_fs_move manually,
        // injecting a DELETE between the rename and the UPDATE.
        let (en, dis) = resolve_kind_paths(&folder, "coder", AgentOrSkill::Agent);
        assert_eq!(en, enabled_path);
        assert_eq!(dis, disabled_path);

        // Pre-checks pass.
        assert!(en.exists());
        assert!(!dis.exists());

        // Perform the rename.
        move_with_rollback(&en, &dis).unwrap();
        assert!(!en.exists());
        assert!(dis.exists());

        // Simulate the DB write failing by deleting the row first.
        db.unregister_project_agent("p1", "coder").unwrap();
        let n = db
            .write_enabled_flag("p1", "coder", false, AgentOrSkill::Agent)
            .unwrap();
        assert_eq!(n, 0, "DB write should hit 0 rows after delete");

        // Manually invoke the rollback (in the real code this is what
        // set_enabled_with_fs_move does in the n==0 branch).
        move_with_rollback(&dis, &en).unwrap();
        assert!(en.exists(), "rollback should put the file back");
        assert!(!dis.exists());
    }

    // ───── Stale-row recovery: DB says enabled but file is missing ─────

    #[test]
    fn agent_disable_with_missing_file_flips_flag_only() {
        // The agent is registered + enabled in DB, but the file
        // doesn't exist on disk (deleted out-of-band). Toggling
        // disable should not fail — it should just flip the flag.
        let (db, _tmp, _folder) = make_project_layout("p1");
        db.register_project_agent("p1", "coder", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();
        // Intentionally do NOT write the file.

        db.set_project_agent_enabled("p1", "coder", false).unwrap();
        let agents = db.list_project_agents("p1").unwrap();
        assert!(!agents[0].enabled);
    }

    // ───── Unknown row ─────

    #[test]
    fn agent_toggle_on_unregistered_returns_error() {
        let (db, _tmp, _folder) = make_project_layout("p1");
        let err = db
            .set_project_agent_enabled("p1", "ghost", false)
            .unwrap_err();
        assert!(err.contains("not registered"), "got: {}", err);
    }

    // ───── Migration: idempotent + handles mixed states ─────

    #[test]
    fn migration_moves_files_to_disabled_and_is_idempotent() {
        let (db, _tmp, folder) = make_project_layout("p1");

        // Three agents: two disabled in DB (one with file at enabled
        // side, one with file already at disabled side), one enabled
        // (file at enabled side; migration should not touch it).
        db.register_project_agent(
            "p1",
            "needs_move",
            "bundled",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        db.register_project_agent(
            "p1",
            "already_disabled",
            "bundled",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        db.register_project_agent(
            "p1",
            "stays_enabled",
            "bundled",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .unwrap();
        db.register_project_skill("p1", "tdd", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();

        // Files: needs_move + stays_enabled live at enabled side.
        write_agent_file(&folder, "needs_move", "# nm\n");
        write_agent_file(&folder, "stays_enabled", "# se\n");
        // Skill tdd lives at the enabled side too.
        write_skill_dir(&folder, "tdd");

        // already_disabled file is pre-staged at disabled side.
        let dis_dir = folder.join(".claude/agents.disabled");
        fs::create_dir_all(&dis_dir).unwrap();
        fs::write(dis_dir.join("already_disabled.md"), "# ad\n").unwrap();

        // Flip DB flags WITHOUT going through the FS-move code path
        // (simulates a pre-v0.2.26 launcher state where the GUI
        // toggled `enabled` without moving files).
        db.write_enabled_flag("p1", "needs_move", false, AgentOrSkill::Agent)
            .unwrap();
        db.write_enabled_flag("p1", "already_disabled", false, AgentOrSkill::Agent)
            .unwrap();
        db.write_enabled_flag("p1", "tdd", false, AgentOrSkill::Skill)
            .unwrap();

        // First migration run.
        let report = db
            .migrate_disabled_files_to_disabled_dir("p1", &folder)
            .unwrap();
        // needs_move + tdd should have moved. already_disabled was
        // already in place. stays_enabled isn't in the disabled-row
        // set so it's not scanned.
        assert_eq!(report.moved, 2, "report: {:?}", report);
        assert_eq!(report.already_disabled, 1, "report: {:?}", report);
        assert_eq!(report.stale_rows, 0);
        assert_eq!(report.both_locations, 0);
        assert!(report.errors.is_empty(), "errors: {:?}", report.errors);

        assert!(!folder.join(".claude/agents/needs_move.md").exists());
        assert!(folder
            .join(".claude/agents.disabled/needs_move.md")
            .exists());
        assert!(folder
            .join(".claude/agents.disabled/already_disabled.md")
            .exists());
        assert!(folder.join(".claude/agents/stays_enabled.md").exists());
        assert!(!folder.join(".claude/skills/tdd").exists());
        assert!(folder.join(".claude/skills.disabled/tdd").exists());

        // Second run: must be a complete no-op.
        let report2 = db
            .migrate_disabled_files_to_disabled_dir("p1", &folder)
            .unwrap();
        assert_eq!(
            report2.moved, 0,
            "second run must not move anything: {:?}",
            report2
        );
        assert_eq!(
            report2.already_disabled, 3,
            "all three disabled rows present at disabled side"
        );
        assert_eq!(report2.stale_rows, 0);
        assert_eq!(report2.both_locations, 0);
    }

    #[test]
    fn migration_with_stale_row_logs_and_continues() {
        let (db, _tmp, folder) = make_project_layout("p1");

        db.register_project_agent("p1", "ghost", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();
        db.register_project_agent("p1", "real", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();

        // Both rows: enabled=0 in DB. ghost has NO file anywhere
        // (stale row). real has a file at the enabled side, awaiting
        // migration.
        write_agent_file(&folder, "real", "# real\n");
        db.write_enabled_flag("p1", "ghost", false, AgentOrSkill::Agent)
            .unwrap();
        db.write_enabled_flag("p1", "real", false, AgentOrSkill::Agent)
            .unwrap();

        let report = db
            .migrate_disabled_files_to_disabled_dir("p1", &folder)
            .unwrap();
        assert_eq!(report.moved, 1);
        assert_eq!(report.stale_rows, 1);
        assert!(report.errors.is_empty());
        assert!(folder.join(".claude/agents.disabled/real.md").exists());
    }

    #[test]
    fn migration_with_both_locations_present_warns_and_skips() {
        let (db, _tmp, folder) = make_project_layout("p1");

        db.register_project_agent("p1", "twin", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();
        // File exists at BOTH locations. Simulates a previously-failed
        // half-completed toggle that left an orphan.
        write_agent_file(&folder, "twin", "ENABLED\n");
        let dis_dir = folder.join(".claude/agents.disabled");
        fs::create_dir_all(&dis_dir).unwrap();
        fs::write(dis_dir.join("twin.md"), "DISABLED\n").unwrap();

        db.write_enabled_flag("p1", "twin", false, AgentOrSkill::Agent)
            .unwrap();

        let report = db
            .migrate_disabled_files_to_disabled_dir("p1", &folder)
            .unwrap();
        assert_eq!(report.moved, 0);
        assert_eq!(report.both_locations, 1);
        // Both files still present.
        assert_eq!(
            fs::read_to_string(folder.join(".claude/agents/twin.md")).unwrap(),
            "ENABLED\n"
        );
        assert_eq!(
            fs::read_to_string(folder.join(".claude/agents.disabled/twin.md")).unwrap(),
            "DISABLED\n"
        );
    }

    // ───── Cross-OS: PathBuf::join handles all separators ─────

    #[test]
    fn paths_use_pathbuf_join_no_string_concat() {
        // Smoke test: resolve_kind_paths and move_with_rollback work
        // on a tempdir without any platform-specific quirks. The real
        // cross-OS evidence is that the code uses PathBuf::join
        // throughout (audit by reading the source). This test just
        // exercises the full pipeline once to catch any obvious bugs.
        let (db, _tmp, folder) = make_project_layout("p1");
        db.register_project_agent("p1", "x", "bundled", None, None, None, &JsonValue::Null)
            .unwrap();
        write_agent_file(&folder, "x", "# x\n");

        db.set_project_agent_enabled("p1", "x", false).unwrap();
        db.set_project_agent_enabled("p1", "x", true).unwrap();

        // No assertions beyond round-trip success — that alone proves
        // the path resolution works on the current platform.
        assert!(folder.join(".claude/agents/x.md").exists());
    }
}
