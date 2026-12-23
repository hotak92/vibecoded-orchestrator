//! PR-37 (v0.2.12, 2026-05-16): GUI-surfaced maintenance ops.
//!
//! Three operations that previously existed only on the CLI side are
//! exposed here as Tauri commands so the launcher GUI can drive them
//! without dropping the user into a terminal. Each operation has a
//! pure-`status` reader (cheap, side-effect-free) plus an action command
//! that mutates state. Action commands ALWAYS go through a consent
//! gate — either a per-entry consent Vec (stale-MCP rewrite) or a UUID
//! consent token issued by the frontend BEFORE displaying its modal
//! (schema migrations). The token approach prevents accidental re-runs
//! from page reloads / replayed Tauri events while keeping the API
//! purely synchronous from the FE's perspective.
//!
//! ## Surfaced ops
//!
//!   1. **MCP registration** (PR-23 wrapped).
//!      Backend wraps `mcp_registration::register_default_orchestrator_mcps`.
//!      Status reader (`mcp_registration_status`) inspects `~/.claude.json`
//!      and reports which orchestrator MCPs are present with paths that
//!      anchor on the current install_root. Action (`rerun_mcp_registration`)
//!      re-invokes the registration with current ports + install_root.
//!      Idempotent — already-correct entries are no-ops.
//!
//!   2. **Schema migrations** (PR-24 wrapped).
//!      Backend probes Weaviate `/v1/schema` to determine whether
//!      `*_Development` collections have the 4 temporal date props
//!      (`created` / `updated` / `valid_from` / `valid_until`) and
//!      whether the shared KG class has
//!      `invertedIndexConfig.indexNullState=True`. Action shells out
//!      to `scripts/migrate-development-temporal-props.{sh,ps1}` and
//!      `scripts/migrate-shared-kg-schema.{sh,ps1}`. Consent-token gated.
//!
//!   3. **Stale-MCP rewrite** (PR-33 GUI surface; CLI gate lives in
//!      install.py::_detect_stale_mcp_entries).
//!      Status reader (`stale_mcp_entries`) and action
//!      (`rewrite_stale_mcp_entries`) share the core stale-path decision with
//!      the `--rewrite-stale-mcps` CLI scan: an existing clone outside the
//!      current install_root, or VCO's own entry whose old root is absent, is
//!      stale. The GUI keeps its own suggested-path annotation and consent.
//!
//! All commands are soft-fail: status readers return a degraded report
//! (e.g. "Weaviate not reachable") rather than erroring; action commands
//! return a structured report so the FE can surface per-op outcomes
//! without a follow-up RPC.
//!
//! ## Cross-OS
//!
//! Schema-migration scripts ship in both `.sh` and `.ps1` variants
//! under `scripts/`. The action command picks the correct one based on
//! `cfg!(target_os = "windows")`. Soft-fail when neither variant is
//! present on disk (e.g. a launcher binary running detached from its
//! install_root): the per-script outcome carries a "script not found"
//! note rather than panicking.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use tauri::{command, State};

use crate::db::Db;
use crate::json_file::{acquire_lock, atomic_write_json, BackupPolicy};
use crate::mcp_registration::{register_default_orchestrator_mcps, user_claude_json};
use vct_launcher_core::process::CommandExt as _;
use vct_launcher_core::services::install_root::{
    path_sits_inside, strip_windows_verbatim_prefix, windows_shaped,
};
use vct_launcher_core::services::stale_mcp::{
    install_root_candidate, splice_stale_root, stale_mcp_path,
};

/// Consent-token TTL for `run_schema_migrations`. Tokens issued by the
/// FE expire after this window — long enough to cover a slow modal
/// confirmation, short enough that an old token from a previous page
/// session can't be replayed.
const CONSENT_TOKEN_TTL: Duration = Duration::from_secs(300);

/// In-memory store of issued consent tokens. Keyed by the UUID string
/// the FE generates; value is the `Instant` of issuance. Lock-protected
/// because Tauri commands run on a multi-threaded runtime.
///
/// We never persist these to disk — a launcher restart invalidates all
/// pending tokens, which is the desired security property.
fn consent_store() -> &'static Mutex<HashMap<String, Instant>> {
    use std::sync::OnceLock;
    static STORE: OnceLock<Mutex<HashMap<String, Instant>>> = OnceLock::new();
    STORE.get_or_init(|| Mutex::new(HashMap::new()))
}

fn purge_expired_tokens(map: &mut HashMap<String, Instant>) {
    let now = Instant::now();
    map.retain(|_, issued| now.duration_since(*issued) < CONSENT_TOKEN_TTL);
}

// ═══════════════════════════════════════════════════════════════════════
// MCP registration status + rerun
// ═══════════════════════════════════════════════════════════════════════

/// Per-MCP registration view as the GUI status badge sees it.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct McpRegistrationEntry {
    pub name: String,
    /// True iff `mcpServers[name]` exists in the global `~/.claude.json`.
    pub present: bool,
    /// True iff `present` AND the entry's command / first-arg path
    /// starts with `install_root` (i.e. points at the current install
    /// rather than a stale prior one).
    pub path_matches_install: bool,
    /// Command stored in the entry (or empty when absent). Surfaced so
    /// the GUI can render the path inline for diagnostics.
    pub command: String,
    /// v0.2.91 WP-D — for an entry whose `command` is a BARE NAME (resolved
    /// from Claude Code's spawn PATH at MCP-launch time, e.g. `npx`):
    /// `Some(true)` it resolves, `Some(false)` it does NOT (the MCP can never
    /// spawn), `None` not applicable (path-shaped command) or the probe could
    /// not run. `None` never turns the badge yellow — positive evidence only.
    pub command_resolvable: Option<bool>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct McpRegistrationStatusReport {
    /// Resolved install_root used to evaluate `path_matches_install`.
    /// Empty when the launcher couldn't locate an install on disk.
    pub install_root: String,
    /// Absolute path to `~/.claude.json` evaluated.
    pub claude_json_path: String,
    /// True iff `~/.claude.json` exists and is readable.
    pub claude_json_exists: bool,
    /// Per-MCP status. Ordered: the canonical default-orchestrator set
    /// (`weaviate-kg`, then any probe-only bundled names — see
    /// `DEFAULT_MCP_NAMES`).
    pub entries: Vec<McpRegistrationEntry>,
    /// Overall: `green` (all registered + paths match), `yellow` (some
    /// missing, path-mismatched, or holding an unspawnable bare command),
    /// `red` (none registered).
    pub badge: String,
    /// v0.2.91 WP-D — `Some(true/false)` when the npx probe RAN, `None` when
    /// it could not (no venv python, probe failed). Distinguishing the two is
    /// the whole point: "npx is missing" and "I could not ask" must not render
    /// the same way, because only the first is actionable.
    pub npx_present: Option<bool>,
    /// Absolute npx path when resolvable, else empty.
    pub npx_path: String,
    /// Human remediation line for the yellow-badge case (empty when green).
    pub remediation: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RegistrationReport {
    pub claude_json_path: String,
    pub success_count: usize,
    pub total: usize,
    pub failures: Vec<String>,
    /// Soft-failures from the optional launcher.db sync step.
    pub db_warnings: Vec<String>,
    /// v0.2.102 (L-1): names of `auto_scrub` deprecated MCP entries
    /// removed from `~/.claude.json` during this pass — the same payload
    /// the CLI path prints one notice line per name for (see lib.rs's
    /// `register-mcps` handler). Surfaced here so the GUI repair action
    /// does not scrub silently. Empty on an idempotent second run.
    pub removed_deprecated: Vec<String>,
}

/// MCP names the registration-health badge probes for
/// install-path-resolvable presence. F-3 (v0.2.73): this is a DELIBERATE
/// SUBSET of `mcp_registration::DEFAULT_MCP_ENTRY_NAMES`, NOT a full mirror
/// of it — the badge only asserts the always-on, venv-python-backed MCPs
/// whose absence (or wrong `path_matches_install`) means a broken install.
/// The other bundled defaults are intentionally excluded from the badge:
///   * `playwright` — bare `npx @playwright/mcp` (no install-root path to
///     match, so `path_matches_install` is meaningless for it).
/// A cross-catalog agreement test (`mcp_registration.rs`) pins
/// `DEFAULT_MCP_NAMES ⊆ DEFAULT_MCP_ENTRY_NAMES` so this stays a subset
/// rather than drifting into a 4th disagreeing catalog.
const DEFAULT_MCP_NAMES: &[&str] = &["weaviate-kg"];

/// Bundled MCPs whose registered `command` is a BARE NAME resolved from PATH.
///
/// v0.2.91 WP-D. These are evaluated ONLY when the entry is actually present
/// in `~/.claude.json` — `playwright` may be legitimately absent, so its
/// absence must never move the badge (the reason `DEFAULT_MCP_NAMES`
/// excludes it). What DOES move the badge is a PRESENT entry whose command
/// cannot be resolved: that MCP is registered, enabled, and structurally
/// incapable of starting — the failure that went unseen for months in the
/// field because nothing on any surface asked the question.
///
/// v0.2.102: reduced to `["playwright"]` — the list's other two members
/// (`mermaid`, `excalidraw`) were the diagram wrappers, dropped with the
/// diagrams integrations (owner ruling 2026-10-07); their leftover entries
/// are removed by the auto-scrub, never probed.
const NPX_DEPENDENT_MCP_NAMES: &[&str] = &["playwright"];

/// Payload of `python -m vco_lib.npx_resolver --json`.
#[derive(Debug, Clone, Default, Deserialize)]
pub(crate) struct NpxProbePayload {
    #[serde(default)]
    npx_present: bool,
    #[serde(default)]
    npx_path: String,
    #[serde(default)]
    npm_present: bool,
    #[serde(default)]
    commands: HashMap<String, Option<String>>,
}

/// Resolve bare commands by SHELLING OUT to the Python resolver.
///
/// A>B>C, A-leg: `vco_lib/npx_resolver.py` is the ONE home of the npx
/// resolution ladder (`which npx` → npm-sibling → realpath-sibling → fnm/nvm
/// `<root>/bin`). Re-implementing four steps of filesystem archaeology in Rust
/// would create exactly the cross-language mirror the modularity rule tells us
/// to avoid — and it would drift the first time a fifth Node version manager
/// needs a case. This runs at doctor/badge time (a GUI click or a status
/// refresh), never on a hot path, so the ~100 ms interpreter start is free.
///
/// Returns `None` when the probe could not run at all (no venv python, spawn
/// failure, unparseable output). The caller renders that as "unknown" and does
/// NOT degrade the badge — a launcher that cannot find its own venv has a
/// different problem, and guessing here would produce a false accusation.
fn probe_bare_commands(install_root: &str, names: &[String]) -> Option<NpxProbePayload> {
    if install_root.is_empty() {
        return None;
    }
    let root = PathBuf::from(install_root);
    // The orchestrator install root is known here, so resolve its venv with
    // the canonical install-root resolver (`mcp_registration` — the same one
    // MCP registration uses). v0.2.103: this used the kg_summary resolver,
    // whose script-path-derived "install root" could pick a USER PROJECT's
    // own `.venv`; with the orchestrator root passed explicitly the outcome
    // was already correct, but the duplicate home was the trap the KG
    // summariser fell into.
    let py = crate::mcp_registration::resolve_venv_python(&root)?;
    // `.silent()` suppresses the Windows console flash (CREATE_NO_WINDOW).
    let mut cmd = std::process::Command::new(py).silent();
    cmd.arg("-m").arg("vco_lib.npx_resolver").arg("--json");
    for name in names {
        cmd.arg("--command").arg(name);
    }
    cmd.current_dir(&root);
    let output = cmd.output().ok()?;
    if !output.status.success() {
        return None;
    }
    serde_json::from_slice::<NpxProbePayload>(&output.stdout).ok()
}

/// The one-line remediation the badge shows for an unspawnable bare command.
///
/// Mirrors `vco_lib.doctor._npx_remediation`'s two branches (npm present vs
/// Node entirely absent). Kept SHORT here on purpose: the ledger entry the
/// doctor emits carries the full command block, and this line's job is to
/// point at it rather than to duplicate it.
fn npx_remediation_line(npm_present: bool) -> String {
    if npm_present {
        "npx is not on PATH (npm is). Symlink npx from npm's bin dir, then \
         reopen Claude Code — see UPDATE_DEFERRED.md."
            .to_string()
    } else {
        "Node.js is not installed, so every npx-based MCP fails to spawn. \
         Install Node.js 18+ (https://nodejs.org) and reopen Claude Code."
            .to_string()
    }
}

/// Resolve the install_root the same way `installer::get_known_install_path`
/// does — app_state cache first, walking from the launcher binary second.
/// Returns empty string when no install is detectable.
fn resolve_install_root(db: &Db) -> String {
    use crate::commands::installer::APP_STATE_KEY_INSTALL_PATH;
    if let Ok(Some(cached)) = db.app_state_get(APP_STATE_KEY_INSTALL_PATH) {
        if !cached.is_empty() {
            return cached;
        }
    }
    String::new()
}

/// Extract the resource-pointing path from an MCP entry. Prefers the
/// `command` field, falls back to `args[0]` if `command` is not a path
/// (e.g. `node` / `python` invocations where the actual script is in
/// args). Returns empty on absent / malformed.
fn entry_resource_path(entry: &serde_json::Value) -> String {
    let cmd = entry.get("command").and_then(|v| v.as_str()).unwrap_or("");
    // Heuristic match: if command looks like an absolute path (starts
    // with `/` on Unix or `C:` on Windows), prefer it. Otherwise the
    // resource path is probably the first arg.
    let cmd_is_path = cmd.starts_with('/')
        || (cmd.len() >= 2 && cmd.chars().nth(1) == Some(':'))
        || cmd.starts_with("\\\\");
    if cmd_is_path {
        return cmd.to_string();
    }
    let args = entry.get("args").and_then(|v| v.as_array());
    if let Some(args) = args {
        if let Some(first) = args.first().and_then(|v| v.as_str()) {
            if !first.is_empty() {
                return first.to_string();
            }
        }
    }
    cmd.to_string()
}

/// Raw `command` string of an entry (NOT the resource path).
///
/// `entry_resource_path` deliberately falls back to `args[0]` when the command
/// is not path-shaped — which for `{"command":"npx","args":["-y","@x/y"]}`
/// yields `"-y"`. Useful for the path-match check, useless (and misleading)
/// for the "can this bare name be resolved" question, hence this second,
/// narrower accessor.
fn entry_command(entry: &serde_json::Value) -> String {
    entry
        .get("command")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string()
}

/// Is `cmd` a filesystem path (vs a PATH lookup)? Mirrors
/// `vco_lib.doctor.command_is_path` — must stay in step with it.
fn command_is_path(cmd: &str) -> bool {
    if cmd.is_empty() {
        return false;
    }
    cmd.starts_with('/')
        || cmd.starts_with("\\\\")
        || (cmd.len() >= 2 && cmd.chars().nth(1) == Some(':'))
        || cmd.contains('/')
        || cmd.contains('\\')
}

/// Bare-name commands of the npx-dependent bundled MCPs that are PRESENT.
pub(crate) fn bare_commands_to_probe(
    servers: &serde_json::Map<String, serde_json::Value>,
) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for name in NPX_DEPENDENT_MCP_NAMES {
        if let Some(entry) = servers.get(*name) {
            let cmd = entry_command(entry);
            if !cmd.is_empty() && !command_is_path(&cmd) && !out.contains(&cmd) {
                out.push(cmd);
            }
        }
    }
    out
}

/// PURE view builder: entries + badge + remediation from the parsed servers
/// map and (optionally) the resolver payload.
///
/// Extracted so the badge DECISION is unit-testable without Tauri state, a
/// `~/.claude.json`, or a Python interpreter — the environment-probes-stubbed
/// discipline. Every input is data.
pub(crate) fn build_registration_view(
    install_root: &str,
    servers: &serde_json::Map<String, serde_json::Value>,
    probe: Option<&NpxProbePayload>,
) -> (Vec<McpRegistrationEntry>, String, String) {
    let mut entries: Vec<McpRegistrationEntry> = Vec::new();
    let mut present_count = 0usize;
    let mut path_match_count = 0usize;

    for name in DEFAULT_MCP_NAMES {
        match servers.get(*name) {
            Some(entry) => {
                present_count += 1;
                let path = entry_resource_path(entry);
                let matches = !install_root.is_empty() && path.starts_with(install_root);
                if matches {
                    path_match_count += 1;
                }
                entries.push(McpRegistrationEntry {
                    name: (*name).to_string(),
                    present: true,
                    path_matches_install: matches,
                    command: path,
                    command_resolvable: None,
                });
            }
            None => entries.push(McpRegistrationEntry {
                name: (*name).to_string(),
                present: false,
                path_matches_install: false,
                command: String::new(),
                command_resolvable: None,
            }),
        }
    }

    // The npx-dependent bundled MCPs join the list ONLY when present. Their
    // absence is legitimate (default-disabled / not installed) and must never
    // move the badge; their presence-with-an-unresolvable-command is the
    // silent-death case this probe exists to expose.
    let mut unspawnable = false;
    for name in NPX_DEPENDENT_MCP_NAMES {
        let Some(entry) = servers.get(*name) else {
            continue;
        };
        let cmd = entry_command(entry);
        let resolvable = if cmd.is_empty() || command_is_path(&cmd) {
            None
        } else {
            probe.map(|p| p.commands.get(&cmd).map(|v| v.is_some()).unwrap_or(false))
        };
        if resolvable == Some(false) {
            unspawnable = true;
        }
        entries.push(McpRegistrationEntry {
            name: (*name).to_string(),
            present: true,
            // A bare-name command has no install-root path to match, so this
            // flag is meaningless for these entries; report it as satisfied so
            // it cannot drag the badge on its own.
            path_matches_install: true,
            command: cmd,
            command_resolvable: resolvable,
        });
    }

    let badge = if present_count == 0 {
        "red"
    } else if present_count < DEFAULT_MCP_NAMES.len()
        || path_match_count < present_count
        || unspawnable
    {
        "yellow"
    } else {
        "green"
    };

    let remediation = if unspawnable {
        npx_remediation_line(probe.map(|p| p.npm_present).unwrap_or(false))
    } else {
        String::new()
    };

    (entries, badge.to_string(), remediation)
}

#[command]
pub async fn mcp_registration_status(
    db: State<'_, Db>,
) -> Result<McpRegistrationStatusReport, String> {
    let install_root = resolve_install_root(&db);
    let claude_json = user_claude_json();
    let claude_json_path = claude_json.display().to_string();

    let raw = match std::fs::read_to_string(&claude_json) {
        Ok(s) => s,
        Err(_) => {
            // File absent: every MCP is "missing".
            let (entries, _badge, _rem) =
                build_registration_view(&install_root, &serde_json::Map::new(), None);
            return Ok(McpRegistrationStatusReport {
                install_root,
                claude_json_path,
                claude_json_exists: false,
                entries,
                badge: "red".into(),
                npx_present: None,
                npx_path: String::new(),
                remediation: String::new(),
            });
        }
    };

    let parsed: serde_json::Value = match serde_json::from_str(&raw) {
        Ok(v) => v,
        Err(e) => {
            return Err(format!("parse {}: {}", claude_json.display(), e));
        }
    };

    let servers = parsed
        .get("mcpServers")
        .and_then(|v| v.as_object())
        .cloned()
        .unwrap_or_default();

    // v0.2.91 WP-D: ask the Python resolver whether the bare commands VCO
    // registered can actually be resolved. `None` = the probe could not run;
    // the view then reports `command_resolvable: None` and leaves the badge
    // alone rather than accusing a healthy install.
    let to_probe = bare_commands_to_probe(&servers);
    let probe = probe_bare_commands(&install_root, &to_probe);

    let (entries, badge, remediation) =
        build_registration_view(&install_root, &servers, probe.as_ref());

    Ok(McpRegistrationStatusReport {
        install_root,
        claude_json_path,
        claude_json_exists: true,
        entries,
        badge,
        npx_present: probe.as_ref().map(|p| p.npx_present),
        npx_path: probe
            .as_ref()
            .map(|p| p.npx_path.clone())
            .unwrap_or_default(),
        remediation,
    })
}

#[command]
pub async fn rerun_mcp_registration(db: State<'_, Db>) -> Result<RegistrationReport, String> {
    let install_root = resolve_install_root(&db);
    if install_root.is_empty() {
        return Err(
            "no install_root detected (run a full install first or open the launcher \
             from inside the vibecoded-orchestrator clone)"
                .into(),
        );
    }
    let install_path = PathBuf::from(&install_root);

    // v0.2.97: the machine's `service_endpoints` rows — the same values the
    // installer's registration writes. (This used the compiled defaults, so
    // a repair re-registered an adopted or moved service at 8081 / 11435.)
    let ports = crate::mcp_registration::machine_service_ports();

    let report = register_default_orchestrator_mcps(&install_path, ports, None, Some(db.inner()))
        .map_err(|e| format!("register_default_orchestrator_mcps: {}", e))?;

    let failures: Vec<String> = report
        .outcomes
        .iter()
        .filter(|o| !o.ok)
        .map(|o| {
            format!(
                "{}: {}",
                o.name,
                o.error.clone().unwrap_or_else(|| "unknown".into())
            )
        })
        .collect();

    let _ = db.audit(
        "maintenance_rerun_mcp_registration",
        None,
        None,
        &serde_json::json!({
            "install_root": install_root,
            "success_count": report.success_count(),
            "total": report.outcomes.len(),
            "failures": failures,
            // v0.2.102 (L-1): the scrubbed names go into the audit line
            // too, so a silent-looking GUI repair stays traceable.
            "removed_deprecated": report.removed_deprecated.clone(),
        }),
    );

    Ok(RegistrationReport {
        claude_json_path: report.claude_json_path.display().to_string(),
        success_count: report.success_count(),
        total: report.outcomes.len(),
        failures,
        db_warnings: report.db_warnings,
        // v0.2.102 (L-1): carried, not dropped — the FE toasts one line
        // per name (mirror of the CLI notice in lib.rs).
        removed_deprecated: report.removed_deprecated,
    })
}

// ═══════════════════════════════════════════════════════════════════════
// Schema migration status + run
// ═══════════════════════════════════════════════════════════════════════

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DevelopmentCollectionSchema {
    pub class_name: String,
    /// Which of the four temporal props are present. Order is fixed
    /// (`created`, `updated`, `valid_from`, `valid_until`) so the GUI
    /// can render a 4-cell grid without sorting.
    pub temporal_props_present: Vec<String>,
    pub temporal_props_missing: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SchemaMigrationStatusReport {
    /// Whether `/v1/schema` was reachable. False → badge is yellow with
    /// a "Weaviate not reachable" message; the action button is disabled.
    pub weaviate_reachable: bool,
    pub weaviate_url: String,
    /// Per-`*_Development` collection: which of the four temporal date
    /// props are present. Empty when Weaviate is unreachable.
    pub development_collections: Vec<DevelopmentCollectionSchema>,
    /// Shared KG class name probed (canonical default
    /// `VibeCodedOrchestrator_KnowledgeGraph` if not overridden — v0.2.23 B1).
    pub shared_kg_class: String,
    /// True when the shared KG class exists. None when Weaviate
    /// unreachable.
    pub shared_kg_exists: Option<bool>,
    /// True when `invertedIndexConfig.indexNullState` is true on the
    /// shared KG class. None when class missing OR Weaviate unreachable.
    pub shared_kg_index_null_state: Option<bool>,
    /// Overall: `green` (all schemas correct), `yellow` (some
    /// missing / Weaviate unreachable), `red` (catastrophic — parse
    /// error, unrecoverable). Migrations are non-destructive on
    /// already-correct schemas, so most yellow states are safe to
    /// re-run.
    pub badge: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SchemaMigrationReport {
    /// Per-script outcome.
    pub scripts: Vec<SchemaMigrationScriptOutcome>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SchemaMigrationScriptOutcome {
    pub script: String,
    pub ok: bool,
    pub exit_code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
}

const TEMPORAL_PROPS: &[&str] = &["created", "updated", "valid_from", "valid_until"];

/// Default shared-KG class name. Mirrors the canonical default the rest
/// of the launcher uses in IdentityTab.svelte's `sharedKgName` derived
/// value. Kept as a constant rather than reading from app_state so a
/// stale persisted value doesn't trigger spurious "yellow" badges; the
/// migration scripts use the same canonical default.
///
/// v0.2.23 B1 (2026-05-21): flipped from lowercase-c "Vibecoded" to
/// capital-C "VibeCoded" to match the brand spelling. See
/// `commands/project_env_settings.rs::LAST_RESORT_SHARED_KG_COLLECTION` for
/// the source-of-truth constant.
const DEFAULT_SHARED_KG_CLASS: &str = "VibeCodedOrchestrator_KnowledgeGraph";

/// The machine row (`service_endpoints::machine_weaviate_url`, v0.2.97) —
/// this was a private copy that never saw an adopted external Weaviate. No
/// endpoint env var is read (the launcher is machine-scoped).
fn resolve_weaviate_url(db: &Db) -> String {
    vct_launcher_core::services::service_endpoints::machine_weaviate_url(db)
}

fn parse_schema_response(
    schema: &serde_json::Value,
    shared_kg_class: &str,
) -> (Vec<DevelopmentCollectionSchema>, Option<bool>, Option<bool>) {
    let classes = match schema.get("classes").and_then(|v| v.as_array()) {
        Some(a) => a,
        None => return (Vec::new(), Some(false), None),
    };
    let mut dev_collections = Vec::new();
    let mut shared_kg_exists: Option<bool> = Some(false);
    let mut shared_kg_index_null: Option<bool> = None;
    for cls in classes {
        let name = match cls.get("class").and_then(|v| v.as_str()) {
            Some(n) => n,
            None => continue,
        };
        if name.ends_with("_Development") {
            let props_arr = cls
                .get("properties")
                .and_then(|v| v.as_array())
                .cloned()
                .unwrap_or_default();
            let prop_names: Vec<String> = props_arr
                .iter()
                .filter_map(|p| p.get("name").and_then(|v| v.as_str()).map(String::from))
                .collect();
            let mut present = Vec::new();
            let mut missing = Vec::new();
            for tp in TEMPORAL_PROPS {
                if prop_names.iter().any(|p| p == tp) {
                    present.push((*tp).to_string());
                } else {
                    missing.push((*tp).to_string());
                }
            }
            dev_collections.push(DevelopmentCollectionSchema {
                class_name: name.to_string(),
                temporal_props_present: present,
                temporal_props_missing: missing,
            });
        }
        // v0.2.49 Step F MF2 (L2-MF2): byte-equality recognition.
        //
        // Pre-Step-F this site used the case-insensitive + legacy-alias
        // helper `is_shared_kg_class_name`. After Step A's
        // `orchestrator_root_kg_collection` app_state persistence
        // landed, `shared_kg_class` is the authoritative canonical
        // name — case-sensitive + the exact value the user (or
        // white-label install) configured. The case-insensitive
        // recognition was a v0.2.23 backward-compat for the lowercase-c
        // legacy installs (v0.2.12–v0.2.22); after Step A's persistence,
        // every install has a canonical-cased value in `app_state`.
        // Sibling site `commands/kg.rs:182-185` is already on
        // byte-equality post-Step-B; this site closes the L2-MF2
        // asymmetry by following suit.
        //
        // Trade-off accepted: legacy lowercase-c installs that haven't
        // run install.py's Step A persistence yet will report
        // `shared_kg_exists=false` on this surface, matching kg.rs's
        // pre-existing strictness. That's a v0.2.50+ migration path if
        // any user reports it.
        if name == shared_kg_class {
            shared_kg_exists = Some(true);
            shared_kg_index_null = Some(
                cls.get("invertedIndexConfig")
                    .and_then(|c| c.get("indexNullState"))
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false),
            );
        }
    }
    (dev_collections, shared_kg_exists, shared_kg_index_null)
}

#[command]
pub async fn schema_migration_status(
    db: State<'_, Db>,
) -> Result<SchemaMigrationStatusReport, String> {
    let base = resolve_weaviate_url(&db);
    // v0.2.49 access-matrix Phase 2 (item #7, S-1) — read the
    // persisted canonical name from `app_state` (Step A migration 028)
    // instead of the hardcoded constant. White-label installs override
    // the default via `VCT_ORCHESTRATOR_ROOT_KG_COLLECTION` env at
    // install time; this getter sees the override.
    //
    // Soft-fail: DB error falls back to the compiled-in default so the
    // health check still runs (it's a display surface, not security).
    let shared_kg_class = db
        .get_orchestrator_root_kg_collection()
        .unwrap_or_else(|_| DEFAULT_SHARED_KG_CLASS.to_string());

    let client =
        match vct_launcher_core::services::loopback_http::client_for(&base, Duration::from_secs(5))
        {
            Ok(c) => c,
            Err(_) => {
                return Ok(SchemaMigrationStatusReport {
                    weaviate_reachable: false,
                    weaviate_url: base,
                    development_collections: Vec::new(),
                    shared_kg_class,
                    shared_kg_exists: None,
                    shared_kg_index_null_state: None,
                    badge: "yellow".into(),
                });
            }
        };

    // Probe both readiness and schema.
    let ready = client
        .get(format!("{}/v1/.well-known/ready", base))
        .send()
        .await;
    if ready.is_err()
        || !ready
            .as_ref()
            .map(|r| r.status().is_success())
            .unwrap_or(false)
    {
        return Ok(SchemaMigrationStatusReport {
            weaviate_reachable: false,
            weaviate_url: base,
            development_collections: Vec::new(),
            shared_kg_class,
            shared_kg_exists: None,
            shared_kg_index_null_state: None,
            badge: "yellow".into(),
        });
    }

    let resp = match client.get(format!("{}/v1/schema", base)).send().await {
        Ok(r) => r,
        Err(_) => {
            return Ok(SchemaMigrationStatusReport {
                weaviate_reachable: false,
                weaviate_url: base,
                development_collections: Vec::new(),
                shared_kg_class,
                shared_kg_exists: None,
                shared_kg_index_null_state: None,
                badge: "yellow".into(),
            });
        }
    };
    if !resp.status().is_success() {
        return Ok(SchemaMigrationStatusReport {
            weaviate_reachable: false,
            weaviate_url: base,
            development_collections: Vec::new(),
            shared_kg_class,
            shared_kg_exists: None,
            shared_kg_index_null_state: None,
            badge: "yellow".into(),
        });
    }

    let schema: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| format!("parse /v1/schema response: {}", e))?;

    let (dev_collections, shared_kg_exists, shared_kg_index_null_state) =
        parse_schema_response(&schema, &shared_kg_class);

    // Badge:
    //   - green when every Dev collection has all 4 temporal props AND
    //     shared KG has indexNullState=true (or shared KG doesn't exist
    //     yet — the seed step will create it correctly).
    //   - yellow when at least one Dev collection is missing props OR
    //     shared KG exists but indexNullState=false.
    let dev_all_ok = dev_collections
        .iter()
        .all(|c| c.temporal_props_missing.is_empty());
    let shared_ok = match (shared_kg_exists, shared_kg_index_null_state) {
        (Some(true), Some(true)) => true,
        (Some(false), _) => true, // class doesn't exist yet — seed step creates with correct schema
        _ => false,
    };
    let badge = if dev_all_ok && shared_ok {
        "green"
    } else {
        "yellow"
    };

    Ok(SchemaMigrationStatusReport {
        weaviate_reachable: true,
        weaviate_url: base,
        development_collections: dev_collections,
        shared_kg_class,
        shared_kg_exists,
        shared_kg_index_null_state,
        badge: badge.into(),
    })
}

/// Issue a one-shot consent token for the schema-migration flow. The FE
/// calls this when the modal opens; the user-confirmation click round-trips
/// the same token back via `run_schema_migrations`. Token expires after
/// `CONSENT_TOKEN_TTL`.
#[command]
pub async fn issue_schema_migration_consent_token() -> Result<String, String> {
    let token = uuid::Uuid::new_v4().to_string();
    let mut map = consent_store().lock().map_err(|e| format!("lock: {}", e))?;
    purge_expired_tokens(&mut map);
    map.insert(token.clone(), Instant::now());
    Ok(token)
}

/// Pick the per-OS migration script for `name` ("migrate-development-temporal-props"
/// or "migrate-shared-kg-schema"). Returns the absolute path; the caller
/// soft-fails when the file doesn't exist.
fn migration_script_path(install_root: &Path, name: &str) -> PathBuf {
    let ext = if cfg!(target_os = "windows") {
        "ps1"
    } else {
        "sh"
    };
    install_root
        .join("scripts")
        .join(format!("{}.{}", name, ext))
}

fn run_migration_script(
    install_root: &Path,
    script_basename: &str,
    weaviate_url: &str,
) -> SchemaMigrationScriptOutcome {
    let script = migration_script_path(install_root, script_basename);
    if !script.is_file() {
        return SchemaMigrationScriptOutcome {
            script: script.display().to_string(),
            ok: false,
            exit_code: None,
            stdout: String::new(),
            stderr: format!("script not found: {}", script.display()),
        };
    }
    let mut cmd = if cfg!(target_os = "windows") {
        let mut c = std::process::Command::new("powershell.exe").silent();
        c.arg("-NoProfile")
            .arg("-ExecutionPolicy")
            .arg("Bypass")
            .arg("-File")
            .arg(&script);
        c
    } else {
        let mut c = std::process::Command::new("bash").silent();
        c.arg(&script);
        c
    };
    cmd.env("WEAVIATE_URL", weaviate_url);
    // Run from the install_root so the shared-KG migration's relative
    // `.claude/scripts/kg-sync` lookup hits.
    cmd.current_dir(install_root);
    match cmd.output() {
        Ok(out) => SchemaMigrationScriptOutcome {
            script: script.display().to_string(),
            ok: out.status.success(),
            exit_code: out.status.code(),
            stdout: String::from_utf8_lossy(&out.stdout).into_owned(),
            stderr: String::from_utf8_lossy(&out.stderr).into_owned(),
        },
        Err(e) => SchemaMigrationScriptOutcome {
            script: script.display().to_string(),
            ok: false,
            exit_code: None,
            stdout: String::new(),
            stderr: format!("spawn: {}", e),
        },
    }
}

#[command]
pub async fn run_schema_migrations(
    consent_token: String,
    db: State<'_, Db>,
) -> Result<SchemaMigrationReport, String> {
    // Validate the consent token (and remove it — single-use).
    {
        let mut map = consent_store().lock().map_err(|e| format!("lock: {}", e))?;
        purge_expired_tokens(&mut map);
        let issued = map.remove(&consent_token);
        match issued {
            Some(at) if Instant::now().duration_since(at) < CONSENT_TOKEN_TTL => {}
            _ => {
                return Err(
                    "missing or expired consent token — open the migration modal again \
                     and click Run within 5 minutes"
                        .into(),
                );
            }
        }
    }

    let install_root = resolve_install_root(&db);
    if install_root.is_empty() {
        return Err(
            "no install_root detected — run a full install first or open the launcher \
             from inside the vibecoded-orchestrator clone"
                .into(),
        );
    }
    let install_path = PathBuf::from(&install_root);
    let weaviate_url = resolve_weaviate_url(&db);

    let mut outcomes = Vec::new();
    outcomes.push(run_migration_script(
        &install_path,
        "migrate-development-temporal-props",
        &weaviate_url,
    ));
    outcomes.push(run_migration_script(
        &install_path,
        "migrate-shared-kg-schema",
        &weaviate_url,
    ));

    let _ = db.audit(
        "maintenance_run_schema_migrations",
        None,
        None,
        &serde_json::json!({
            "install_root": install_root,
            "weaviate_url": weaviate_url,
            "scripts": outcomes
                .iter()
                .map(|o| serde_json::json!({"script": o.script, "ok": o.ok, "exit_code": o.exit_code}))
                .collect::<Vec<_>>(),
        }),
    );

    Ok(SchemaMigrationReport { scripts: outcomes })
}

// ═══════════════════════════════════════════════════════════════════════
// Stale MCP entries detection + rewrite
// ═══════════════════════════════════════════════════════════════════════

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StaleMcpEntry {
    pub name: String,
    /// The current command / arg path that anchors outside install_root.
    pub current_path: String,
    /// Suggested new path inside install_root. May be empty when the
    /// detector can't confidently rewrite (e.g. unfamiliar command shape).
    pub suggested_path: String,
}

/// A field of a repointed entry that still names the old install. The
/// rewrite repoints the command and the absolute-path arguments that lie
/// under the old install; an argument that carries the path inside a longer
/// token (`--root=/old/vco`) and every `env` value are left as written. The
/// value itself is not carried: it may hold a credential beside the path, and
/// this report is written to the audit log.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct LeftoverField {
    pub mcp: String,
    /// `args[2]` or `env.KEY`.
    pub field: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RewriteReport {
    pub claude_json_path: String,
    pub rewritten: Vec<String>,
    pub skipped: Vec<String>,
    pub errors: Vec<String>,
    /// Per repointed entry, the fields that still name the old install.
    pub leftovers: Vec<LeftoverField>,
}

fn is_path_component_byte(c: char) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.' | '~' | '/' | '\\')
}

/// Does `value` name `stale_root` as a path, also inside a longer token
/// (`--root=/old/vco`, an `env` value)? A Windows-shaped stale root is
/// matched without regard to separator or letter case, like the ownership
/// rule; a POSIX one exactly. The root must be whole: what precedes and what
/// follows it is a delimiter or the end of the value, never the rest of a
/// longer name (`/old/vco-tools`, `/x/old/vco`). A `file://` URL and a
/// one-letter flag joined to its path (`-I/old/vco/include`) count as
/// delimiters. A path under `install_root` is this install's, also when that
/// lies inside the old one.
fn names_stale_root(value: &str, stale_root: &str, install_root: &str) -> bool {
    let fold = |s: &str| {
        let stripped = strip_windows_verbatim_prefix(s);
        if windows_shaped(stale_root) {
            stripped.replace('\\', "/").to_ascii_lowercase()
        } else {
            stripped
        }
    };
    let value = fold(value);
    let root = fold(stale_root);
    if root.is_empty() {
        return false;
    }
    let current = fold(install_root);
    let whole_path_at = |start: usize, path: &str| {
        value[start..].strip_prefix(path).is_some_and(|rest| {
            rest.chars()
                .next()
                .is_none_or(|c| !is_path_component_byte(c) || matches!(c, '/' | '\\'))
        })
    };
    value.match_indices(&root).any(|(start, _)| {
        let before = &value[..start];
        let token = before
            .rsplit(|c: char| c.is_whitespace() || matches!(c, '=' | ',' | ';' | '"' | '\''))
            .next()
            .unwrap_or("");
        let before_is_delimiter = before
            .chars()
            .next_back()
            .is_none_or(|c| !is_path_component_byte(c))
            || before.ends_with("://")
            || before.ends_with(":///")
            || (token.len() == 2
                && token.starts_with('-')
                && token.ends_with(|c: char| c.is_ascii_alphabetic()));
        let is_current = current.len() > root.len() && whole_path_at(start, &current);
        before_is_delimiter && whole_path_at(start, &root) && !is_current
    })
}

/// The fields of a REWRITTEN entry that still name the old install, read
/// after the plan was applied (a repointed field no longer names it).
fn leftover_fields(
    entry: &serde_json::Map<String, serde_json::Value>,
    name: &str,
    stale_root: &str,
    install_root: &str,
) -> Vec<LeftoverField> {
    let mut leftovers = Vec::new();
    for (index, value) in entry
        .get("args")
        .and_then(|v| v.as_array())
        .into_iter()
        .flatten()
        .enumerate()
    {
        if let Some(value) = value.as_str() {
            if names_stale_root(value, stale_root, install_root) {
                leftovers.push(LeftoverField {
                    mcp: name.to_string(),
                    field: format!("args[{index}]"),
                });
            }
        }
    }
    for (key, value) in entry
        .get("env")
        .and_then(|v| v.as_object())
        .into_iter()
        .flatten()
    {
        if let Some(value) = value.as_str() {
            if names_stale_root(value, stale_root, install_root) {
                leftovers.push(LeftoverField {
                    mcp: name.to_string(),
                    field: format!("env.{key}"),
                });
            }
        }
    }
    leftovers
}

/// Apply the ONE core stale-path decision and add the GUI's suggested rewrite.
/// An entry is returned when its command or `args[0]` lies outside the current
/// install root, under a `.venv` / `claude_mcp_servers` component that belongs
/// to another identity-confirmed orchestrator clone — or to a removed install
/// the entry is provably VCO's own (exclusive name, or VCO launch shape). The
/// GUI shows a checkbox row per entry.
fn detect_stale_mcp_entries(install_root: &str, claude_json: &Path) -> Vec<StaleMcpEntry> {
    if install_root.is_empty() {
        return Vec::new();
    }
    let raw = match std::fs::read_to_string(claude_json) {
        Ok(s) => s,
        Err(_) => return Vec::new(),
    };
    let parsed: serde_json::Value = match serde_json::from_str(&raw) {
        Ok(v) => v,
        Err(_) => return Vec::new(),
    };
    let servers = match parsed.get("mcpServers").and_then(|v| v.as_object()) {
        Some(s) => s,
        None => return Vec::new(),
    };

    let mut stale = Vec::new();
    for (name, entry) in servers {
        let cmd = entry.get("command").and_then(|v| v.as_str()).unwrap_or("");
        let args_value = entry.get("args").and_then(|v| v.as_array());
        let first_arg = args_value
            .and_then(|a| a.first())
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let args: Vec<&str> = args_value
            .map(|arr| arr.iter().filter_map(|v| v.as_str()).collect())
            .unwrap_or_default();
        let Some(candidate) = stale_mcp_path(Path::new(install_root), name, cmd, first_arg, &args)
        else {
            continue;
        };

        let suggested = suggest_rewrite_path(candidate, install_root);
        stale.push(StaleMcpEntry {
            name: name.clone(),
            current_path: candidate.to_string(),
            suggested_path: suggested,
        });
    }
    stale
}

/// Splice `install_root` over the stale install root of `candidate` (the
/// directory above its FIRST whole `.venv` or `claude_mcp_servers` component,
/// by the shared detector's marker split). Returns empty string when neither
/// component is in the path. The same splice the rewrite below applies.
fn suggest_rewrite_path(candidate: &str, install_root: &str) -> String {
    install_root_candidate(candidate)
        .and_then(|stale_root| splice_stale_root(candidate, stale_root, install_root))
        .unwrap_or_default()
}

/// Where a planned splice lands: the entry's `command`, or `args[index]`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum SpliceTarget {
    Command,
    Arg(usize),
}

/// Plan the rewrite of ONE entry: `install_root` spliced over `stale_root`
/// (through `splice`) in every command and string argument it rewrites. A
/// field the shared ownership gate calls INSIDE the stale root that the
/// splice cannot rewrite refuses the WHOLE entry — the plan is the reason,
/// so the caller changes no field of it and does not report it rewritten.
/// A declined field outside the stale root is simply left alone.
fn plan_entry_splices(
    entry: &serde_json::Value,
    stale_root: &str,
    splice: impl Fn(&str) -> Option<String>,
) -> Result<Vec<(SpliceTarget, String)>, String> {
    let mut fields: Vec<(SpliceTarget, &str)> = entry
        .get("command")
        .and_then(|v| v.as_str())
        .map(|command| (SpliceTarget::Command, command))
        .into_iter()
        .collect();
    fields.extend(
        entry
            .get("args")
            .and_then(|v| v.as_array())
            .into_iter()
            .flatten()
            // The index is the element's own: a non-string argument keeps
            // its slot and is skipped, so a splice never lands one slot off.
            .enumerate()
            .filter_map(|(index, v)| v.as_str().map(|arg| (SpliceTarget::Arg(index), arg))),
    );
    let mut plan = Vec::new();
    for (target, value) in fields {
        match splice(value) {
            Some(new) => plan.push((target, new)),
            None if path_sits_inside(Path::new(stale_root), Path::new(value)) => {
                return Err(format!(
                    "`{value}` lies under the stale install root but cannot be rewritten; \
                     the entry is left unchanged"
                ));
            }
            None => {}
        }
    }
    Ok(plan)
}

#[command]
pub async fn stale_mcp_entries(db: State<'_, Db>) -> Result<Vec<StaleMcpEntry>, String> {
    let install_root = resolve_install_root(&db);
    let claude_json = user_claude_json();
    Ok(detect_stale_mcp_entries(&install_root, &claude_json))
}

fn rewrite_stale_mcp_entries_at(
    consent: &[(String, bool)],
    install_root: &str,
    claude_json: &Path,
) -> Result<RewriteReport, String> {
    // The SAME sidecar lock `register_mcp` takes, held from the read to the
    // write: a registration that starts meanwhile waits, so neither write
    // lands on a document that has not seen the other.
    let _lock = acquire_lock(claude_json, 5000)?;
    let raw = std::fs::read_to_string(claude_json)
        .map_err(|e| format!("read {}: {}", claude_json.display(), e))?;
    let mut parsed: serde_json::Value = serde_json::from_str(&raw)
        .map_err(|e| format!("parse {}: {}", claude_json.display(), e))?;

    let stale = detect_stale_mcp_entries(install_root, claude_json);
    let stale_map: HashMap<String, StaleMcpEntry> =
        stale.into_iter().map(|s| (s.name.clone(), s)).collect();

    let mut rewritten = Vec::new();
    let mut skipped = Vec::new();
    let mut errors = Vec::new();
    let mut leftovers = Vec::new();

    let servers = parsed.get_mut("mcpServers").and_then(|v| v.as_object_mut());
    let Some(servers) = servers else {
        return Err("~/.claude.json has no mcpServers object".into());
    };

    for (name, should_rewrite) in consent {
        if !should_rewrite {
            skipped.push(name.clone());
            continue;
        }
        let Some(stale_entry) = stale_map.get(name) else {
            errors.push(format!("{}: not in stale set", name));
            continue;
        };
        if stale_entry.suggested_path.is_empty() {
            errors.push(format!(
                "{}: no suggested rewrite (unfamiliar path shape)",
                name
            ));
            continue;
        }
        let Some(entry) = servers.get_mut(name) else {
            errors.push(format!("{}: entry vanished mid-rewrite", name));
            continue;
        };
        if !entry.is_object() {
            errors.push(format!("{}: entry vanished mid-rewrite", name));
            continue;
        }

        // The scan anchored on `current_path` (the command, or `args[0]`); the
        // entry must still carry it, or it changed under us.
        let still_anchored = {
            let command = entry.get("command").and_then(|v| v.as_str());
            let args = entry.get("args").and_then(|v| v.as_array());
            command == Some(stale_entry.current_path.as_str())
                || args.and_then(|a| a.first()).and_then(|v| v.as_str())
                    == Some(stale_entry.current_path.as_str())
        };
        if !still_anchored {
            errors.push(format!("{}: stale path no longer matches", name));
            continue;
        }
        let Some(stale_root) = install_root_candidate(&stale_entry.current_path) else {
            errors.push(format!("{}: no stale install root in its path", name));
            continue;
        };
        // Splice the current install root over the STALE root in EVERY string
        // field of the entry that lies under it — the command and each
        // argument, not only the one the scan anchored on. An entry whose
        // command and `args[0]` both name the old install would otherwise end
        // up half-rewritten (`<current>/.venv/bin/python /old/.../server.py`)
        // and be reported "rewritten". The plan is made before anything is
        // written, and an inside field that cannot be spliced refuses the
        // WHOLE entry: no field of it changes.
        let plan = plan_entry_splices(entry, stale_root, |value| {
            splice_stale_root(value, stale_root, install_root)
        });
        let plan = match plan {
            Ok(plan) => plan,
            Err(reason) => {
                errors.push(format!("{}: {}", name, reason));
                continue;
            }
        };
        if plan.is_empty() {
            errors.push(format!(
                "{}: no field lies under the stale install root",
                name
            ));
            continue;
        }
        let Some(entry) = entry.as_object_mut() else {
            errors.push(format!("{}: entry vanished mid-rewrite", name));
            continue;
        };
        for (target, new) in plan {
            match target {
                SpliceTarget::Command => {
                    entry.insert("command".to_string(), serde_json::Value::String(new));
                }
                SpliceTarget::Arg(index) => {
                    if let Some(serde_json::Value::String(slot)) = entry
                        .get_mut("args")
                        .and_then(|v| v.as_array_mut())
                        .and_then(|args| args.get_mut(index))
                    {
                        *slot = new;
                    }
                }
            }
        }
        // What the rewrite does not touch and still names the old install
        // is reported, so the entry is not called fully rewritten.
        leftovers.extend(leftover_fields(entry, name, stale_root, install_root));
        rewritten.push(name.clone());
    }

    if !rewritten.is_empty() {
        // The writer every read-modify-write of `~/.claude.json` goes through:
        // the backup copy first, then temp + rename. A backup that cannot be
        // written is an error and the file is NOT replaced; it used to be
        // ignored, so the entry could be rewritten with no copy to go back to.
        atomic_write_json(
            claude_json,
            &parsed,
            BackupPolicy::EveryWrite { ext: "bak" },
        )
        .map_err(|e| {
            format!(
                "{} was not rewritten (no field of it changed): {}",
                claude_json.display(),
                e
            )
        })?;
    }

    Ok(RewriteReport {
        claude_json_path: claude_json.display().to_string(),
        rewritten,
        skipped,
        errors,
        leftovers,
    })
}

#[command]
pub async fn rewrite_stale_mcp_entries(
    consent: Vec<(String, bool)>,
    db: State<'_, Db>,
) -> Result<RewriteReport, String> {
    let install_root = resolve_install_root(&db);
    if install_root.is_empty() {
        return Err(
            "no install_root detected — open the launcher from a real install path \
             before rewriting MCP entries"
                .into(),
        );
    }
    let claude_json = user_claude_json();
    let report = rewrite_stale_mcp_entries_at(&consent, &install_root, &claude_json)?;

    let _ = db.audit(
        "maintenance_rewrite_stale_mcp_entries",
        None,
        None,
        &serde_json::json!({
            "install_root": install_root,
            "rewritten": report.rewritten.clone(),
            "skipped": report.skipped.clone(),
            "errors": report.errors.clone(),
            "leftovers": report.leftovers.clone(),
        }),
    );

    Ok(report)
}

// ═══════════════════════════════════════════════════════════════════════
// PR-42 (v0.2.12 / 2026-05-16): SIGHUP-driven MCP env reload
// ═══════════════════════════════════════════════════════════════════════
//
// Fixes Issue B from
// `.claude/context/mcp-instability-vs-public-repo-2026-05-16.md`:
// editing `.claude/settings.json env` mid-chat left the running MCP
// subprocess pinned to the OLD env. Manual `pkill -f weaviate_mcp` was
// the only recovery.
//
// User-direction (2026-05-16):
//   1. **Safe way** — SIGHUP triggers a CLEAN sys.exit(0) on the MCP
//      side (see `claude_mcp_servers/_lib/sighup_handler.py`). NOT an
//      in-process reconnect. Claude Code respawns the MCP on the next
//      request with fresh env. No half-reloaded state.
//   2. **Live-reloadable for ALL env vars** — no per-var allowlist.
//      Any env change → full MCP restart → all vars picked up.
//   3. **Watcher + button** — the launcher's
//      `services::settings_json_watcher` auto-fires this command on
//      `.claude/settings.json` modify events; the GUI button surfaces
//      a manual path for when the watcher is disabled or the user
//      wants to force a reload.
//
// POSIX-only: `kill` and SIGHUP don't exist natively on Windows.
// On Windows the function reports zero signaled processes and the
// user-facing fallback is "restart your Claude Code chat session".

/// Names of the orchestrator MCP server scripts whose processes this
/// reload command targets. Match arguments for `pgrep -f`.
///
/// The patterns are intentionally narrow: a substring like
/// `weaviate_mcp/server.py` matches the absolute path Claude Code uses
/// to spawn the MCP (`<install>/claude_mcp_servers/weaviate_mcp/server.py`).
/// `_mcp/server.py` alone would over-match.
const MCP_PROCESS_PATTERNS: &[&str] = &["weaviate_mcp/server.py"];

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReloadReport {
    /// Total number of PIDs signaled across all patterns. Zero when no
    /// MCP processes were found (e.g. user has no Claude Code session
    /// running yet) — soft-success.
    pub signaled_count: usize,
    /// Distinct PIDs we sent SIGHUP to, in discovery order. Surfaced so
    /// the GUI can show "Signaled PIDs 1234, 5678" for transparency.
    pub pids: Vec<u32>,
    /// Per-PID or per-pattern errors. Soft-fail: one stale PID
    /// disappearing between `pgrep` and `kill` doesn't abort the batch.
    pub errors: Vec<String>,
    /// True on Windows native, where SIGHUP doesn't exist. The GUI
    /// surfaces a "use Claude Code session restart" hint when this is
    /// set; the command itself reports zero signaled processes (the
    /// no-op case is not an error).
    pub posix_only_skipped: bool,
}

/// Pluggable command runner — production uses `std::process::Command`;
/// tests inject a stub returning a fake `pgrep` output without touching
/// real PIDs on the host machine.
trait MaintCommandRunner {
    /// Run `pgrep -f <pattern>` and return its stdout (one PID per
    /// line) or an error string. Empty stdout (no matches) is `Ok("")`,
    /// NOT an error.
    fn pgrep(&self, pattern: &str) -> Result<String, String>;
    /// Send SIGHUP to `pid` via `kill -HUP`. Returns `Ok(())` on success,
    /// `Err(msg)` on failure (e.g. permission denied, no such process).
    fn kill_sighup(&self, pid: u32) -> Result<(), String>;
}

/// Real implementation: shells out to `pgrep` and `kill`. POSIX-only.
struct ShellMaintRunner;

impl MaintCommandRunner for ShellMaintRunner {
    fn pgrep(&self, pattern: &str) -> Result<String, String> {
        let out = std::process::Command::new("pgrep")
            .silent()
            .arg("-f")
            .arg(pattern)
            .output()
            .map_err(|e| format!("pgrep: {}", e))?;
        // pgrep exits 1 when no processes match — that's not an error
        // for us, just zero results. Anything else IS an error.
        if !out.status.success() && out.status.code() != Some(1) {
            return Err(format!(
                "pgrep -f {:?} exit={:?}: {}",
                pattern,
                out.status.code(),
                String::from_utf8_lossy(&out.stderr).trim()
            ));
        }
        Ok(String::from_utf8_lossy(&out.stdout).into_owned())
    }

    fn kill_sighup(&self, pid: u32) -> Result<(), String> {
        let out = std::process::Command::new("kill")
            .silent()
            .arg("-HUP")
            .arg(pid.to_string())
            .output()
            .map_err(|e| format!("kill: {}", e))?;
        if !out.status.success() {
            return Err(format!(
                "kill -HUP {} exit={:?}: {}",
                pid,
                out.status.code(),
                String::from_utf8_lossy(&out.stderr).trim()
            ));
        }
        Ok(())
    }
}

/// Parse `pgrep -f` stdout into a Vec<u32>. Whitespace-tolerant; any
/// line that doesn't parse as a non-zero unsigned int is silently
/// skipped (defensive against pgrep variants that might add headers).
fn parse_pgrep_pids(stdout: &str) -> Vec<u32> {
    stdout
        .lines()
        .filter_map(|line| line.trim().parse::<u32>().ok())
        .filter(|&p| p > 0)
        .collect()
}

/// Pure core: given a runner + a list of patterns, send SIGHUP to every
/// matched PID and return the aggregated report. Extracted from the
/// Tauri command so unit tests can drive it with a stub runner.
///
/// Discipline:
///   * De-dup PIDs across patterns (a single weaviate-mcp process may
///     match multiple substrings).
///   * Per-PID soft-fail: one kill failure doesn't abort the batch.
///   * Self-kill protection: skip our own PID, just in case a pattern
///     ever matches the launcher itself.
fn reload_mcps_with<R: MaintCommandRunner>(runner: &R, patterns: &[&str]) -> ReloadReport {
    let mut pids: Vec<u32> = Vec::new();
    let mut errors: Vec<String> = Vec::new();
    let own_pid = std::process::id();

    for pattern in patterns {
        let stdout = match runner.pgrep(pattern) {
            Ok(s) => s,
            Err(e) => {
                errors.push(format!("pgrep {:?}: {}", pattern, e));
                continue;
            }
        };
        for pid in parse_pgrep_pids(&stdout) {
            if pid == own_pid {
                continue;
            }
            if pids.contains(&pid) {
                continue;
            }
            pids.push(pid);
        }
    }

    for &pid in &pids {
        if let Err(e) = runner.kill_sighup(pid) {
            // Likely cause: PID dead between pgrep and kill (race) or
            // permission denied. Log it but don't abort the batch.
            errors.push(format!("kill -HUP {}: {}", pid, e));
        }
    }

    ReloadReport {
        // signaled_count counts PIDs we successfully signaled — derive
        // it from `pids - failed`. Simpler: count pids whose kill error
        // does NOT appear in errors. But `errors` may include
        // pgrep-level entries too; for simplicity we treat `pids.len()`
        // as the "we tried to signal" count and `errors.len()` as the
        // "things that went wrong" count. The GUI surfaces both.
        signaled_count: pids.len().saturating_sub(
            errors
                .iter()
                .filter(|e| e.starts_with("kill -HUP "))
                .count(),
        ),
        pids,
        errors,
        posix_only_skipped: false,
    }
}

/// Tauri command: signal all running orchestrator MCP processes to
/// pick up new env from `.claude/settings.json`.
///
/// Idempotent: zero matching PIDs is a soft-success (just reports
/// `signaled_count: 0`). The watcher and the GUI button both call this.
///
/// On Windows native, returns a no-op report with
/// `posix_only_skipped: true` — the GUI surfaces a "restart your
/// Claude Code session" hint instead.
#[command]
pub async fn reload_mcps_sighup(db: State<'_, Db>) -> Result<ReloadReport, String> {
    let report = if cfg!(windows) {
        ReloadReport {
            signaled_count: 0,
            pids: Vec::new(),
            errors: vec![
                "SIGHUP is POSIX-only; restart your Claude Code session to apply env changes"
                    .to_string(),
            ],
            posix_only_skipped: true,
        }
    } else {
        let runner = ShellMaintRunner;
        reload_mcps_with(&runner, MCP_PROCESS_PATTERNS)
    };

    let _ = db.audit(
        "maintenance_reload_mcps_sighup",
        None,
        None,
        &serde_json::json!({
            "signaled_count": report.signaled_count,
            "pids": report.pids.clone(),
            "errors": report.errors.clone(),
            "posix_only_skipped": report.posix_only_skipped,
        }),
    );

    Ok(report)
}

/// PR-42: launcher-internal entry point for the
/// `services::settings_json_watcher` task. Same semantics as the
/// `reload_mcps_sighup` Tauri command but without a `State<Db>`
/// dependency (the watcher task doesn't have one in scope). The
/// watcher does its own audit logging; we just run the pgrep+kill core.
pub fn reload_mcps_via_shell_for_watcher() -> ReloadReport {
    if cfg!(windows) {
        return ReloadReport {
            signaled_count: 0,
            pids: Vec::new(),
            errors: vec!["SIGHUP is POSIX-only".to_string()],
            posix_only_skipped: true,
        };
    }
    let runner = ShellMaintRunner;
    reload_mcps_with(&runner, MCP_PROCESS_PATTERNS)
}

// ═══════════════════════════════════════════════════════════════════════
// Tests — focus on the schema-probe parsing + stale-entry detector.
// Rust-side; mocks the Weaviate /v1/schema JSON shape.
// ═══════════════════════════════════════════════════════════════════════

#[cfg(test)]
#[allow(unused_imports)]
mod tests {
    use super::*;

    fn make_schema(classes: Vec<serde_json::Value>) -> serde_json::Value {
        serde_json::json!({ "classes": classes })
    }

    // ── v0.2.91 WP-D: npx / bare-command spawnability on the badge ───────
    //
    // Every case below feeds `build_registration_view` DATA — no
    // ~/.claude.json, no Python interpreter, no Tauri state. The probe
    // payload is the injected environment.

    fn servers_from(v: serde_json::Value) -> serde_json::Map<String, serde_json::Value> {
        v.as_object().cloned().unwrap_or_default()
    }

    fn healthy_defaults(root: &str) -> serde_json::Value {
        serde_json::json!({
            "weaviate-kg": {"command": format!("{}/.venv/bin/python", root)},
        })
    }

    fn probe_with(npx: Option<&str>, npm: bool) -> NpxProbePayload {
        let mut commands = HashMap::new();
        commands.insert("npx".to_string(), npx.map(|s| s.to_string()));
        NpxProbePayload {
            npx_present: npx.is_some(),
            npx_path: npx.unwrap_or("").to_string(),
            npm_present: npm,
            commands,
        }
    }

    #[test]
    fn present_npx_entry_with_unresolvable_command_turns_badge_yellow() {
        let root = "/opt/vco";
        let mut servers = servers_from(healthy_defaults(root));
        servers.insert(
            "playwright".to_string(),
            serde_json::json!({"command": "npx", "args": ["-y", "@playwright/mcp@latest"]}),
        );
        let probe = probe_with(None, true);
        let (entries, badge, remediation) = build_registration_view(root, &servers, Some(&probe));
        assert_eq!(
            badge, "yellow",
            "an MCP that cannot spawn must not read green"
        );
        assert!(
            remediation.contains("npx is not on PATH"),
            "remediation must name the npm-present case: {remediation}"
        );
        let pw = entries.iter().find(|e| e.name == "playwright").unwrap();
        assert_eq!(pw.command, "npx", "the BARE command, not args[0]");
        assert_eq!(pw.command_resolvable, Some(false));
    }

    #[test]
    fn resolvable_npx_entry_keeps_badge_green() {
        let root = "/opt/vco";
        let mut servers = servers_from(healthy_defaults(root));
        servers.insert(
            "playwright".to_string(),
            serde_json::json!({"command": "npx", "args": ["-y", "@playwright/mcp@latest"]}),
        );
        let probe = probe_with(Some("/usr/bin/npx"), true);
        let (entries, badge, remediation) = build_registration_view(root, &servers, Some(&probe));
        assert_eq!(badge, "green");
        assert!(remediation.is_empty());
        assert_eq!(
            entries
                .iter()
                .find(|e| e.name == "playwright")
                .unwrap()
                .command_resolvable,
            Some(true),
        );
    }

    #[test]
    fn absent_npx_mcps_do_not_move_the_badge() {
        // playwright may be absent from `~/.claude.json`. Its absence is not
        // a fault (the reason DEFAULT_MCP_NAMES excludes it) — only a
        // PRESENT+unspawnable entry is. (v0.2.102: the other two names this
        // test used to cite — mermaid/excalidraw — are dropped; their
        // leftover entries are auto-scrubbed, never probed.)
        let root = "/opt/vco";
        let servers = servers_from(healthy_defaults(root));
        let probe = probe_with(None, false);
        let (entries, badge, remediation) = build_registration_view(root, &servers, Some(&probe));
        assert_eq!(badge, "green");
        assert!(remediation.is_empty());
        assert!(entries.iter().all(|e| e.name != "playwright"));
    }

    #[test]
    fn probe_failure_is_unknown_and_never_accuses() {
        // `None` payload = the resolver could not be run (no venv python,
        // spawn failure). "I could not ask" must not render as "npx missing".
        let root = "/opt/vco";
        let mut servers = servers_from(healthy_defaults(root));
        servers.insert(
            "playwright".to_string(),
            serde_json::json!({"command": "npx", "args": ["-y", "@playwright/mcp@latest"]}),
        );
        let (entries, badge, remediation) = build_registration_view(root, &servers, None);
        assert_eq!(
            badge, "green",
            "an unrunnable probe must not degrade the badge"
        );
        assert!(remediation.is_empty());
        assert_eq!(
            entries
                .iter()
                .find(|e| e.name == "playwright")
                .unwrap()
                .command_resolvable,
            None,
        );
    }

    #[test]
    fn path_shaped_command_is_not_probed_as_a_bare_name() {
        let root = "/opt/vco";
        let mut servers = servers_from(healthy_defaults(root));
        servers.insert(
            "playwright".to_string(),
            serde_json::json!({"command": "/opt/node/bin/npx", "args": ["-y", "@playwright/mcp@latest"]}),
        );
        assert!(
            bare_commands_to_probe(&servers).is_empty(),
            "a path-shaped command is resolved by the OS, not by PATH",
        );
        let probe = probe_with(None, false);
        let (entries, badge, _) = build_registration_view(root, &servers, Some(&probe));
        assert_eq!(badge, "green");
        assert_eq!(
            entries
                .iter()
                .find(|e| e.name == "playwright")
                .unwrap()
                .command_resolvable,
            None,
        );
    }

    #[test]
    fn path_mismatched_default_still_dominates_the_badge() {
        // The pre-existing rules keep working: weaviate-kg registered but
        // pointing at a DIFFERENT install root is yellow even when every npx
        // entry is fine. (v0.2.101: weaviate-kg is the only probe default, so
        // its complete ABSENCE is now red — see `no_default_mcp_is_red`.)
        let root = "/opt/vco";
        let servers = servers_from(serde_json::json!({
            "weaviate-kg": {"command": "/other/install/.venv/bin/python"},
            "playwright": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
        }));
        let probe = probe_with(Some("/usr/bin/npx"), true);
        let (_entries, badge, _) = build_registration_view(root, &servers, Some(&probe));
        assert_eq!(badge, "yellow");
    }

    #[test]
    fn no_default_mcp_is_red() {
        // v0.2.101: the only default-probe MCP is weaviate-kg. With it absent
        // (and only an npx-dependent entry present) the badge is red — "no
        // default registered" — which the pre-v0.2.101 `search` fixture used
        // to mask into yellow.
        let root = "/opt/vco";
        let servers = servers_from(serde_json::json!({
            "playwright": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
        }));
        let probe = probe_with(Some("/usr/bin/npx"), true);
        let (_entries, badge, _) = build_registration_view(root, &servers, Some(&probe));
        assert_eq!(badge, "red");
    }

    #[test]
    fn no_registered_mcps_is_red() {
        let probe = probe_with(Some("/usr/bin/npx"), true);
        let (_entries, badge, _) =
            build_registration_view("/opt/vco", &serde_json::Map::new(), Some(&probe));
        assert_eq!(badge, "red");
    }

    #[test]
    fn command_is_path_matches_the_python_helper_shape() {
        // Must stay in step with vco_lib.doctor.command_is_path — the two
        // answer the same question on the two surfaces that ask it.
        assert!(command_is_path("/usr/bin/python"));
        assert!(command_is_path("C:\\Python\\python.exe"));
        assert!(command_is_path("\\\\server\\share\\python.exe"));
        assert!(command_is_path("./local/python"));
        assert!(!command_is_path("npx"));
        assert!(!command_is_path("node"));
        assert!(!command_is_path(""));
    }

    #[test]
    fn npx_remediation_line_distinguishes_npm_present() {
        assert!(npx_remediation_line(true).contains("npm is"));
        assert!(npx_remediation_line(false).contains("Node.js is not installed"));
    }

    // ── F-3 (v0.2.73): cross-catalog MCP-name agreement ──────────────────
    // Four MCP-name catalogs exist and MUST relate consistently, or adding
    // MCP #6 to only one of them silently breaks (a GUI card that never
    // reaches ~/.claude.json, or a bundled MCP that `remove_mcp_server`
    // wrongly deletes-then-the-updater-re-adds). Before v0.2.73 NO test
    // asserted any two agree; these do:
    //   * types.rs `default_mcp_servers()`  — the GUI catalog (2 ids)
    //   * mcp_registration `DEFAULT_MCP_ENTRY_NAMES` — the ~/.claude.json
    //     builder output (2, pinned to the builder by its own test)
    //   * project_mcp_servers `BUNDLED_MCP_NAMES` — the full bundled set (8,
    //     retains the retired/legacy names for classification + uninstall)
    //   * maintenance `DEFAULT_MCP_NAMES` — the health-badge probe subset (1)

    /// The GUI catalog ids (types.rs) must equal the ~/.claude.json builder
    /// names — every catalog card must have a builder entry and vice-versa.
    #[test]
    fn types_catalog_ids_equal_builder_entry_names() {
        use vct_launcher_core::types::OrchestratorConfig;
        let mut catalog_ids: Vec<String> = OrchestratorConfig::default()
            .mcp_servers
            .iter()
            .map(|s| s.id.clone())
            .collect();
        catalog_ids.sort();
        let mut builder_names: Vec<String> = crate::mcp_registration::DEFAULT_MCP_ENTRY_NAMES
            .iter()
            .map(|s| s.to_string())
            .collect();
        builder_names.sort();
        assert_eq!(
            catalog_ids, builder_names,
            "types.rs default_mcp_servers() ids must equal \
             mcp_registration::DEFAULT_MCP_ENTRY_NAMES — a catalog card with \
             no builder entry never reaches ~/.claude.json (F-1), and a \
             builder name with no card is invisible in the GUI (F-3)"
        );
    }

    /// Every GUI catalog id must be a bundled MCP — the catalog cannot list
    /// an id that `is_bundled_mcp` doesn't recognise (else `remove_mcp_server`
    /// would wrongly treat it as user-added / removable).
    #[test]
    fn types_catalog_ids_subset_of_bundled() {
        use vct_launcher_core::db::project_mcp_servers::is_bundled_mcp;
        use vct_launcher_core::types::OrchestratorConfig;
        for s in OrchestratorConfig::default().mcp_servers.iter() {
            assert!(
                is_bundled_mcp(&s.id),
                "GUI catalog id '{}' is not in BUNDLED_MCP_NAMES — \
                 remove_mcp_server would treat it as removable-custom",
                s.id
            );
        }
    }

    /// The ~/.claude.json builder names must all be bundled MCPs.
    #[test]
    fn builder_entry_names_subset_of_bundled() {
        use vct_launcher_core::db::project_mcp_servers::is_bundled_mcp;
        for name in crate::mcp_registration::DEFAULT_MCP_ENTRY_NAMES {
            assert!(
                is_bundled_mcp(name),
                "builder MCP '{}' is not in BUNDLED_MCP_NAMES",
                name
            );
        }
    }

    /// The health-badge probe list is a documented SUBSET of the builder
    /// names (see DEFAULT_MCP_NAMES doc-comment) — NOT a 4th disagreeing
    /// catalog. Pins the subset relation so it can't silently diverge.
    #[test]
    fn health_badge_probe_names_subset_of_builder() {
        for name in DEFAULT_MCP_NAMES {
            assert!(
                crate::mcp_registration::DEFAULT_MCP_ENTRY_NAMES.contains(name),
                "health-badge probe MCP '{}' must be one of the builder \
                 DEFAULT_MCP_ENTRY_NAMES (it is a deliberate subset, not a \
                 separate catalog)",
                name
            );
        }
    }

    /// The dashboard `remove_mcp_server` builtin-protection set is now
    /// DERIVED from `is_bundled_mcp` (F-3) — assert it protects EVERY
    /// bundled MCP, so no bundled default can be deleted-then-re-added.
    #[test]
    fn remove_protection_covers_every_bundled_mcp() {
        use vct_launcher_core::db::project_mcp_servers::{is_bundled_mcp, BUNDLED_MCP_NAMES};
        for name in BUNDLED_MCP_NAMES {
            assert!(
                is_bundled_mcp(name),
                "remove_mcp_server protection (is_bundled_mcp) must cover \
                 bundled MCP '{}'",
                name
            );
        }
        // A user-added custom MCP is NOT protected (still removable).
        assert!(!is_bundled_mcp("my-custom-mcp"));
    }

    #[test]
    fn parse_schema_response_flags_dev_collections_missing_temporal_props() {
        let schema = make_schema(vec![
            serde_json::json!({
                "class": "Foo_Development",
                "properties": [
                    {"name": "title", "dataType": ["text"]},
                    {"name": "created", "dataType": ["date"]},
                ],
            }),
            serde_json::json!({
                "class": "FooBar_Development",
                "properties": [
                    {"name": "created", "dataType": ["date"]},
                    {"name": "updated", "dataType": ["date"]},
                    {"name": "valid_from", "dataType": ["date"]},
                    {"name": "valid_until", "dataType": ["date"]},
                ],
            }),
        ]);
        let (dev, kg_exists, kg_index_null) =
            parse_schema_response(&schema, "VibeCodedOrchestrator_KnowledgeGraph");

        assert_eq!(dev.len(), 2);
        let foo = dev
            .iter()
            .find(|c| c.class_name == "Foo_Development")
            .unwrap();
        assert_eq!(foo.temporal_props_present, vec!["created".to_string()]);
        assert_eq!(
            foo.temporal_props_missing,
            vec!["updated", "valid_from", "valid_until"]
        );
        let foobar = dev
            .iter()
            .find(|c| c.class_name == "FooBar_Development")
            .unwrap();
        assert_eq!(foobar.temporal_props_missing, Vec::<String>::new());
        assert_eq!(foobar.temporal_props_present.len(), 4);
        // No shared KG class in this schema.
        assert_eq!(kg_exists, Some(false));
        assert_eq!(kg_index_null, None);
    }

    #[test]
    fn parse_schema_response_detects_shared_kg_index_null_state() {
        let schema = make_schema(vec![
            serde_json::json!({
                "class": "AcmeOrchestrator_KnowledgeGraph",
                "invertedIndexConfig": {"indexNullState": true},
                "properties": [],
            }),
            serde_json::json!({
                "class": "OtherTool_KnowledgeGraph",
                "invertedIndexConfig": {"indexNullState": false},
                "properties": [],
            }),
        ]);

        let (_, exists, idx) = parse_schema_response(&schema, "AcmeOrchestrator_KnowledgeGraph");
        assert_eq!(exists, Some(true));
        assert_eq!(idx, Some(true));

        let (_, exists2, idx2) = parse_schema_response(&schema, "OtherTool_KnowledgeGraph");
        assert_eq!(exists2, Some(true));
        assert_eq!(idx2, Some(false));

        let (_, exists3, idx3) = parse_schema_response(&schema, "NotPresent_KnowledgeGraph");
        assert_eq!(exists3, Some(false));
        assert_eq!(idx3, None);
    }

    #[test]
    fn parse_schema_response_handles_missing_invertedindexconfig() {
        let schema = make_schema(vec![serde_json::json!({
            "class": "ExampleProj_KnowledgeGraph",
            "properties": [],
        })]);
        let (_, exists, idx) = parse_schema_response(&schema, "ExampleProj_KnowledgeGraph");
        assert_eq!(exists, Some(true));
        // indexNullState absent → treated as false.
        assert_eq!(idx, Some(false));
    }

    fn plant_stale_identity_manifest(root: &Path, id: &str) {
        std::fs::create_dir_all(root).unwrap();
        std::fs::write(
            root.join("vct-module.json"),
            format!(r#"{{"id": "{}", "version": "0.0.0"}}"#, id),
        )
        .unwrap();
    }

    #[test]
    fn detect_stale_mcp_entries_flags_paths_outside_install_root() {
        let tmp = tempfile::tempdir().unwrap();
        let install_root = tmp.path().join("current-vco");
        plant_stale_identity_manifest(&install_root, "orchestrator");
        let old_root = tmp.path().join("old-vco");
        plant_stale_identity_manifest(&old_root, "orchestrator");
        let stale_path = old_root.join("claude_mcp_servers/weaviate_mcp/server.py");
        let venv_py = old_root.join(".venv/bin/python");
        let target = tmp.path().join("claude.json");
        let payload = serde_json::json!({
            "mcpServers": {
                "weaviate-kg": {
                    "command": venv_py,
                    "args": [stale_path],
                },
                "user-mcp": {
                    "command": "/usr/bin/node",
                    "args": ["/srv/user-mcp/server.js"],
                },
                "other-vco-mcp": {
                    "command": install_root.join(".venv/bin/python"),
                    "args": ["-m", "claude_mcp_servers.weaviate_mcp.server"],
                },
            }
        });
        std::fs::write(&target, serde_json::to_string_pretty(&payload).unwrap()).unwrap();

        let stale = detect_stale_mcp_entries(&install_root.to_string_lossy(), &target);
        assert_eq!(
            stale.len(),
            1,
            "expected exactly 1 stale entry, got: {:?}",
            stale
        );
        assert_eq!(stale[0].name, "weaviate-kg");
        assert!(
            !stale[0].suggested_path.is_empty(),
            "suggested path should be set"
        );
        assert!(
            stale[0]
                .suggested_path
                .starts_with(install_root.to_string_lossy().as_ref()),
            "suggested path must anchor on install_root: {}",
            stale[0].suggested_path
        );
    }

    #[test]
    fn stale_mcp_entry_clone_identity_gui_ignores_module_repo() {
        let tmp = tempfile::tempdir().unwrap();
        let install_root = tmp.path().join("current-vco");
        plant_stale_identity_manifest(&install_root, "orchestrator");
        let module = tmp.path().join("some-module");
        plant_stale_identity_manifest(&module, "some-module");
        let python = module.join(".venv/bin/python");
        let target = tmp.path().join("claude.json");
        std::fs::write(
            &target,
            serde_json::to_vec_pretty(&serde_json::json!({
                "mcpServers": {"some-module-mcp": {"command": python}}
            }))
            .unwrap(),
        )
        .unwrap();

        assert!(detect_stale_mcp_entries(&install_root.to_string_lossy(), &target).is_empty());
    }

    #[test]
    fn stale_mcp_entry_clone_identity_gui_rewrite_leaves_module_byte_identical() {
        let tmp = tempfile::tempdir().unwrap();
        let install_root = tmp.path().join("current-vco");
        plant_stale_identity_manifest(&install_root, "orchestrator");
        let module = tmp.path().join("some-module");
        plant_stale_identity_manifest(&module, "some-module");
        let python = module.join(".venv/bin/python");
        let target = tmp.path().join(".claude.json");
        let body = serde_json::to_vec_pretty(&serde_json::json!({
            "mcpServers": {"weaviate-kg": {"command": python}}
        }))
        .unwrap();
        std::fs::write(&target, &body).unwrap();

        let report = rewrite_stale_mcp_entries_at(
            &[("weaviate-kg".to_string(), true)],
            &install_root.to_string_lossy(),
            &target,
        )
        .unwrap();
        assert!(report.rewritten.is_empty());
        assert_eq!(std::fs::read(&target).unwrap(), body);
        assert!(!target.with_extension("json.bak").exists());
    }

    /// `rel` under `root` as the rewrite writes it: in the separators of the
    /// install root alone, so one command never mixes `\` and `/`.
    fn under(root: &str, rel: &str) -> String {
        format!(
            "{root}{}{}",
            std::path::MAIN_SEPARATOR,
            rel.replace('/', std::path::MAIN_SEPARATOR_STR)
        )
    }

    #[test]
    fn removed_clone_entry_gui_rewrite_uses_current_install() {
        let tmp = tempfile::tempdir().unwrap();
        let install_root = tmp.path().join("current-vco");
        plant_stale_identity_manifest(&install_root, "orchestrator");
        let old = tmp.path().join("removed-vco");
        let python = old.join(".venv/bin/python");
        let server = old.join("claude_mcp_servers/custom_mcp/server.py");
        // An argument under the stale root but outside the install markers,
        // and one that is not a path at all: the first moves, the second stays.
        let extra = old.join("plugins/custom/plugin.py");
        let target = tmp.path().join(".claude.json");
        let body = serde_json::to_vec_pretty(&serde_json::json!({
            "mcpServers": {"custom-mcp": {
                "type": "stdio",
                "command": python,
                "args": [server, "-m", extra, "/elsewhere/keep.py"],
                "env": {"KEEP": "me"}
            }}
        }))
        .unwrap();
        std::fs::write(&target, &body).unwrap();

        let stale = detect_stale_mcp_entries(&install_root.to_string_lossy(), &target);
        assert_eq!(stale.len(), 1);
        let report = rewrite_stale_mcp_entries_at(
            &[("custom-mcp".to_string(), true)],
            &install_root.to_string_lossy(),
            &target,
        )
        .unwrap();
        assert!(report.errors.is_empty(), "{:?}", report.errors);
        assert_eq!(report.rewritten, vec!["custom-mcp"]);
        let data: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&target).unwrap()).unwrap();
        let entry = &data["mcpServers"]["custom-mcp"];
        let root = install_root.to_string_lossy().into_owned();
        // EVERY field under the stale root is spliced: the command and both
        // path arguments.
        assert_eq!(entry["command"], under(&root, ".venv/bin/python"));
        assert_eq!(
            entry["args"][0],
            under(&root, "claude_mcp_servers/custom_mcp/server.py")
        );
        assert_eq!(entry["args"][2], under(&root, "plugins/custom/plugin.py"));
        // LEAVE-ALONE: a non-path argument, a path outside the stale root, and
        // the rest of the entry.
        assert_eq!(entry["args"][1], "-m");
        assert_eq!(entry["args"][3], "/elsewhere/keep.py");
        assert_eq!(entry["env"]["KEEP"], "me");
        assert_eq!(entry["type"], "stdio");
        assert!(!std::fs::read_to_string(&target)
            .unwrap()
            .contains("removed-vco"));
        // The write went through the shared writer: the pre-write bytes are
        // the backup, and the lock sidecar is released.
        assert_eq!(
            std::fs::read(&target.with_extension("json.bak")).unwrap(),
            body
        );
        assert!(!target.with_extension("json.lock").exists());
    }

    /// The rewrite takes the lock `register_mcp` takes. While another holder
    /// has it, the rewrite refuses and `~/.claude.json` is not touched — it
    /// used to write with no lock at all, so a registration in flight could
    /// be overwritten by a document that had not seen it.
    #[test]
    fn gui_rewrite_refuses_while_another_writer_holds_the_lock() {
        let tmp = tempfile::tempdir().unwrap();
        let install_root = tmp.path().join("current-vco");
        plant_stale_identity_manifest(&install_root, "orchestrator");
        let old = tmp.path().join("removed-vco");
        let target = tmp.path().join(".claude.json");
        let body = serde_json::to_vec_pretty(&serde_json::json!({
            "mcpServers": {"custom-mcp": {
                "command": old.join(".venv/bin/python"),
                "args": [old.join("claude_mcp_servers/custom_mcp/server.py")]
            }}
        }))
        .unwrap();
        std::fs::write(&target, &body).unwrap();

        let held = crate::json_file::acquire_lock(&target, 0).unwrap();
        let outcome = rewrite_stale_mcp_entries_at(
            &[("custom-mcp".to_string(), true)],
            &install_root.to_string_lossy(),
            &target,
        );
        drop(held);
        let error = outcome.expect_err("the lock is held by another writer");
        assert!(error.contains("timed out waiting for lock"), "{error}");
        assert_eq!(std::fs::read(&target).unwrap(), body);
        assert!(!target.with_extension("json.bak").exists());
        assert!(!target.with_extension("json.tmp").exists());
    }

    /// A backup that cannot be written means NO rewrite: the file keeps its
    /// bytes, the entry is not reported rewritten, and the reason names the
    /// backup. The failed copy used to be ignored.
    #[test]
    fn gui_rewrite_does_not_write_when_the_backup_fails() {
        let tmp = tempfile::tempdir().unwrap();
        let install_root = tmp.path().join("current-vco");
        plant_stale_identity_manifest(&install_root, "orchestrator");
        let old = tmp.path().join("removed-vco");
        let target = tmp.path().join(".claude.json");
        let body = serde_json::to_vec_pretty(&serde_json::json!({
            "mcpServers": {"custom-mcp": {
                "command": old.join(".venv/bin/python"),
                "args": [old.join("claude_mcp_servers/custom_mcp/server.py")]
            }}
        }))
        .unwrap();
        std::fs::write(&target, &body).unwrap();
        // A directory where the backup copy must land: the copy fails.
        let bak = target.with_extension("json.bak");
        std::fs::create_dir(&bak).unwrap();

        let outcome = rewrite_stale_mcp_entries_at(
            &[("custom-mcp".to_string(), true)],
            &install_root.to_string_lossy(),
            &target,
        );
        let error = outcome.expect_err("no backup, no rewrite");
        assert!(error.contains("not rewritten"), "{error}");
        assert!(error.contains("backup"), "{error}");
        assert!(error.contains(&bak.display().to_string()), "{error}");
        assert_eq!(std::fs::read(&target).unwrap(), body);
        assert!(!target.with_extension("json.tmp").exists());
        assert!(bak.is_dir());
        assert!(!target.with_extension("json.lock").exists());

        // The same entry rewrites once the backup can be written.
        std::fs::remove_dir(&bak).unwrap();
        let report = rewrite_stale_mcp_entries_at(
            &[("custom-mcp".to_string(), true)],
            &install_root.to_string_lossy(),
            &target,
        )
        .unwrap();
        assert_eq!(report.rewritten, vec!["custom-mcp"], "{:?}", report.errors);
        assert_eq!(std::fs::read(&bak).unwrap(), body);
    }

    /// ONE entry naming the same old install two ways — the command through a
    /// symlink alias, an argument directly — moves whole, and this test pins
    /// the MOVE: the entry is reported rewritten with no error, every field
    /// under the old root takes the current install root, and no old-root
    /// spelling survives in either spelling. The entry used to be left
    /// half-rewritten (`<current>/.venv/bin/python /old-real/.../server.py`)
    /// and still reported "rewritten". (A refusal is the other test's
    /// business: `gui_rewrite_refuses_whole_entry_when_an_inside_field_cannot_be_spliced`.)
    #[cfg(unix)]
    #[test]
    fn stale_mcp_entry_clone_identity_gui_rewrite_moves_alias_and_direct_fields_together() {
        let tmp = tempfile::tempdir().unwrap();
        let install_root = tmp.path().join("current-vco");
        plant_stale_identity_manifest(&install_root, "orchestrator");
        let real = tmp.path().join("old-real");
        plant_stale_identity_manifest(&real, "orchestrator");
        let alias = tmp.path().join("old-alias");
        std::os::unix::fs::symlink(&real, &alias).unwrap();
        let target = tmp.path().join(".claude.json");
        let body = serde_json::to_vec_pretty(&serde_json::json!({
            "mcpServers": {"custom-mcp": {
                "command": alias.join(".venv/bin/python"),
                "args": [
                    real.join("claude_mcp_servers/custom_mcp/server.py"),
                    "-m",
                    alias.join("plugins/custom/plugin.py")
                ]
            }}
        }))
        .unwrap();
        std::fs::write(&target, &body).unwrap();
        assert!(std::fs::read_to_string(&target)
            .unwrap()
            .contains("old-real"));

        let install_root = install_root.to_string_lossy().into_owned();
        let stale = detect_stale_mcp_entries(&install_root, &target);
        assert_eq!(stale.len(), 1, "{:?}", stale);
        let report = rewrite_stale_mcp_entries_at(
            &[("custom-mcp".to_string(), true)],
            &install_root,
            &target,
        )
        .unwrap();
        // MOVED and reported as moved — never refused, never merely "safe".
        assert_eq!(
            report.rewritten,
            vec!["custom-mcp".to_string()],
            "errors: {:?}",
            report.errors
        );
        assert!(report.errors.is_empty(), "{:?}", report.errors);
        let data: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&target).unwrap()).unwrap();
        let entry = &data["mcpServers"]["custom-mcp"];
        assert_eq!(entry["command"], format!("{install_root}/.venv/bin/python"));
        assert_eq!(
            entry["args"][0],
            format!("{install_root}/claude_mcp_servers/custom_mcp/server.py")
        );
        assert_eq!(entry["args"][1], "-m");
        assert_eq!(
            entry["args"][2],
            format!("{install_root}/plugins/custom/plugin.py")
        );
        let written = std::fs::read_to_string(&target).unwrap();
        for old_spelling in ["old-real", "old-alias"] {
            assert!(
                !written.contains(old_spelling),
                "old-root spelling `{old_spelling}` survived: {written}"
            );
        }
    }

    /// The rewrite repoints the command and the absolute-path arguments under
    /// the old install. What it does not touch and still names that install
    /// — an argument carrying the path inside a token, an `env` value — is
    /// listed as a leftover, so the entry is not called fully rewritten.
    #[test]
    fn gui_rewrite_reports_the_fields_that_still_name_the_old_install() {
        let tmp = tempfile::tempdir().unwrap();
        let install_root = tmp.path().join("current-vco");
        plant_stale_identity_manifest(&install_root, "orchestrator");
        let old = tmp.path().join("old-vco");
        plant_stale_identity_manifest(&old, "orchestrator");
        let stale_root = old.to_string_lossy().into_owned();
        let install_root = install_root.to_string_lossy().into_owned();
        let target = tmp.path().join(".claude.json");
        std::fs::write(
            &target,
            serde_json::to_vec_pretty(&serde_json::json!({
                "mcpServers": {
                    "custom-mcp": {
                        "command": format!("{stale_root}/.venv/bin/python"),
                        "args": [
                            format!("{stale_root}/claude_mcp_servers/custom_mcp/server.py"),
                            format!("--root={stale_root}"),
                            // A sibling is not the old install.
                            format!("--tag={stale_root}-tools"),
                            "/elsewhere/keep.py"
                        ],
                        "env": {
                            "VCT_ORCHESTRATOR_ROOT": stale_root,
                            "PYTHONPATH": format!("{stale_root}/.venv/lib"),
                            "KEEP": "me"
                        }
                    },
                    "clean-mcp": {"command": format!("{stale_root}/.venv/bin/python")}
                }
            }))
            .unwrap(),
        )
        .unwrap();

        let report = rewrite_stale_mcp_entries_at(
            &[
                ("custom-mcp".to_string(), true),
                ("clean-mcp".to_string(), true),
            ],
            &install_root,
            &target,
        )
        .unwrap();
        assert!(report.errors.is_empty(), "{:?}", report.errors);
        assert_eq!(report.rewritten, vec!["custom-mcp", "clean-mcp"]);
        assert_eq!(
            report.leftovers,
            vec![
                LeftoverField {
                    mcp: "custom-mcp".to_string(),
                    field: "args[1]".to_string(),
                },
                LeftoverField {
                    mcp: "custom-mcp".to_string(),
                    field: "env.VCT_ORCHESTRATOR_ROOT".to_string(),
                },
                LeftoverField {
                    mcp: "custom-mcp".to_string(),
                    field: "env.PYTHONPATH".to_string(),
                },
            ]
        );
        // The leftovers are reported, not rewritten: each is still as written,
        // and every other field moved.
        let data: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&target).unwrap()).unwrap();
        let entry = &data["mcpServers"]["custom-mcp"];
        assert_eq!(entry["command"], under(&install_root, ".venv/bin/python"));
        assert_eq!(
            entry["args"][0],
            under(&install_root, "claude_mcp_servers/custom_mcp/server.py")
        );
        assert_eq!(entry["args"][1], format!("--root={stale_root}"));
        assert_eq!(entry["args"][2], format!("--tag={stale_root}-tools"));
        assert_eq!(entry["args"][3], "/elsewhere/keep.py");
        assert_eq!(entry["env"]["VCT_ORCHESTRATOR_ROOT"], stale_root);
        assert_eq!(entry["env"]["KEEP"], "me");
        assert_eq!(
            data["mcpServers"]["clean-mcp"]["command"],
            under(&install_root, ".venv/bin/python")
        );

        // A declined entry is neither rewritten nor inspected for leftovers.
        std::fs::write(
            &target,
            serde_json::to_vec_pretty(&serde_json::json!({
                "mcpServers": {"custom-mcp": {
                    "command": format!("{stale_root}/.venv/bin/python"),
                    "args": [format!("--root={stale_root}")]
                }}
            }))
            .unwrap(),
        )
        .unwrap();
        let report = rewrite_stale_mcp_entries_at(
            &[("custom-mcp".to_string(), false)],
            &install_root,
            &target,
        )
        .unwrap();
        assert!(report.leftovers.is_empty(), "{:?}", report.leftovers);
        assert_eq!(report.skipped, vec!["custom-mcp"]);
    }

    /// A Windows-shaped old install is recognised inside a token without
    /// regard to separator or letter case; a POSIX one exactly. Either way the
    /// root must be whole: a longer name is a sibling, a path that merely
    /// ends with the root's components is another directory.
    #[test]
    fn a_field_names_the_old_install_only_as_a_whole_path() {
        assert!(names_stale_root(
            "--root=C:\\old\\vco",
            r"C:\old\vco",
            "/new"
        ));
        assert!(names_stale_root("--root=c:/OLD/VCO", r"C:\old\vco", "/new"));
        assert!(names_stale_root(
            r"C:\old\vco;C:\x",
            r"\\?\C:\old\vco",
            "/new"
        ));
        assert!(names_stale_root(r"C:\old\vco\sub", r"C:\old\vco", "/new"));
        assert!(!names_stale_root(
            r"C:\old\vco-tools",
            r"C:\old\vco",
            "/new"
        ));
        assert!(!names_stale_root(r"C:\x\old\vco", r"C:\old\vco", "/new"));
        assert!(!names_stale_root(r"C:\old\vco.zip", r"C:\old\vco", "/new"));
        assert!(!names_stale_root("--root=/old/vco", r"C:\old\vco", "/new"));

        assert!(names_stale_root("--root=/old/vco", "/old/vco", "/new"));
        assert!(names_stale_root(
            "--root=/old/vco,other",
            "/old/vco",
            "/new"
        ));
        assert!(names_stale_root("/old/vco/.venv/lib", "/old/vco", "/new"));
        assert!(!names_stale_root(
            "--root=/old/vco-tools",
            "/old/vco",
            "/new"
        ));
        assert!(!names_stale_root("--root=/Old/vco", "/old/vco", "/new"));
        assert!(!names_stale_root("--root=/x/old/vco", "/old/vco", "/new"));
        assert!(!names_stale_root("serve.py", "/old/vco", "/new"));
        assert!(!names_stale_root("anything", "", "/new"));
        // A URL, and a one-letter flag joined to its path.
        assert!(names_stale_root("file:///old/vco/x", "/old/vco", "/new"));
        assert!(names_stale_root(
            "file:///C:/old/vco/x",
            r"C:\old\vco",
            r"C:\new"
        ));
        assert!(names_stale_root("-I/old/vco/include", "/old/vco", "/new"));
        assert!(!names_stale_root("x-I/old/vco/include", "/old/vco", "/new"));
        // The current install may lie inside the old one.
        assert!(!names_stale_root(
            "/d/vco/new/.venv",
            "/d/vco",
            "/d/vco/new"
        ));
        assert!(names_stale_root(
            "/d/vco/newer/.venv",
            "/d/vco",
            "/d/vco/new"
        ));
        assert!(names_stale_root(
            "/d/vco/new:/d/vco/lib",
            "/d/vco",
            "/d/vco/new"
        ));
    }

    /// LEAVE-ALONE, whole entry: a field the ownership gate calls inside the
    /// stale root that the splice cannot rewrite refuses the entry — the plan
    /// is an error naming the field, so no field of it changes. The
    /// production splice answers every inside field (`splice_stale_root`), so
    /// the refusal is driven through the planning seam; the act half is the
    /// same entry planned with the production splice.
    #[test]
    fn gui_rewrite_refuses_whole_entry_when_an_inside_field_cannot_be_spliced() {
        let tmp = tempfile::tempdir().unwrap();
        let install_root = tmp.path().join("current-vco");
        plant_stale_identity_manifest(&install_root, "orchestrator");
        let old = tmp.path().join("old-vco");
        plant_stale_identity_manifest(&old, "orchestrator");
        let stale_root = old.to_string_lossy().into_owned();
        let install_root = install_root.to_string_lossy().into_owned();
        let entry = serde_json::json!({
            "command": format!("{stale_root}/.venv/bin/python"),
            "args": [
                format!("{stale_root}/claude_mcp_servers/custom_mcp/server.py"),
                "-m",
                format!("{stale_root}/plugins/custom/plugin.py")
            ]
        });
        let production = |value: &str| splice_stale_root(value, &stale_root, &install_root);
        let refused = plan_entry_splices(&entry, &stale_root, |value| {
            if value.contains("server.py") {
                None // an inside field the splice cannot rewrite
            } else {
                production(value)
            }
        })
        .expect_err("an inside field that cannot be spliced refuses the whole entry");
        assert!(refused.contains("server.py"), "{refused}");
        assert!(refused.contains("left unchanged"), "{refused}");

        // ACT half: the production splice plans EVERY field of the same entry.
        let plan = plan_entry_splices(&entry, &stale_root, production).unwrap();
        assert_eq!(plan.len(), 3, "{:?}", plan);

        // A declined field OUTSIDE the stale root is no refusal, and an entry
        // with nothing under the stale root is an empty plan.
        let mixed = serde_json::json!({
            "command": entry["command"].clone(),
            "args": ["-m", "/elsewhere/keep.py"]
        });
        assert_eq!(
            plan_entry_splices(&mixed, &stale_root, production)
                .unwrap()
                .len(),
            1
        );
        // A non-string argument keeps its slot: the splice names its own index.
        let numbered = serde_json::json!({
            "command": entry["command"].clone(),
            "args": [42, "-m", entry["args"][2].clone()]
        });
        assert_eq!(
            plan_entry_splices(&numbered, &stale_root, production).unwrap(),
            vec![
                (
                    SpliceTarget::Command,
                    under(&install_root, ".venv/bin/python")
                ),
                (
                    SpliceTarget::Arg(2),
                    under(&install_root, "plugins/custom/plugin.py")
                )
            ]
        );
        let outside =
            serde_json::json!({"command": "/usr/bin/node", "args": ["/srv/mcp/server.js"]});
        assert!(plan_entry_splices(&outside, &stale_root, production)
            .unwrap()
            .is_empty());
    }

    /// LEAVE-ALONE: an entry the scan did not anchor on is never rewritten,
    /// and a declined one is only reported.
    #[test]
    fn gui_rewrite_skips_unconsented_and_unknown_entries() {
        let tmp = tempfile::tempdir().unwrap();
        let install_root = tmp.path().join("current-vco");
        plant_stale_identity_manifest(&install_root, "orchestrator");
        let old = tmp.path().join("removed-vco");
        let python = old.join(".venv/bin/python");
        let target = tmp.path().join(".claude.json");
        let body = serde_json::to_vec_pretty(&serde_json::json!({
            "mcpServers": {"custom-mcp": {"command": python}}
        }))
        .unwrap();
        std::fs::write(&target, &body).unwrap();
        let report = rewrite_stale_mcp_entries_at(
            &[
                ("custom-mcp".to_string(), false),
                ("not-registered".to_string(), true),
            ],
            &install_root.to_string_lossy(),
            &target,
        )
        .unwrap();
        assert_eq!(report.skipped, vec!["custom-mcp"]);
        assert_eq!(report.rewritten, Vec::<String>::new());
        assert_eq!(report.errors, vec!["not-registered: not in stale set"]);
        assert_eq!(std::fs::read(&target).unwrap(), body);
    }

    #[test]
    fn detect_stale_returns_empty_when_install_root_empty() {
        // Defensive: empty install_root should never produce false-positive
        // "everything is stale" results.
        let tmp = std::env::temp_dir().join(format!(
            "vct-maintenance-empty-root-{}.json",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::write(
            &tmp,
            serde_json::to_string(&serde_json::json!({
                "mcpServers": {"foo": {"command": "/anywhere/claude_mcp_servers/x.py"}}
            }))
            .unwrap(),
        )
        .unwrap();
        let stale = detect_stale_mcp_entries("", &tmp);
        assert!(stale.is_empty());
        std::fs::remove_file(&tmp).ok();
    }

    #[test]
    fn suggest_rewrite_path_splices_install_root() {
        let new_root = if cfg!(target_os = "windows") {
            "C:\\users\\acme\\fresh"
        } else {
            "/home/acme/fresh"
        };
        let old = if cfg!(target_os = "windows") {
            "C:\\users\\acme\\old\\claude_mcp_servers\\weaviate_mcp\\server.py"
        } else {
            "/home/acme/old/claude_mcp_servers/weaviate_mcp/server.py"
        };
        let got = suggest_rewrite_path(old, new_root);
        let want_suffix = if cfg!(target_os = "windows") {
            "claude_mcp_servers\\weaviate_mcp\\server.py"
        } else {
            "claude_mcp_servers/weaviate_mcp/server.py"
        };
        assert!(got.starts_with(new_root), "got: {}", got);
        assert!(got.ends_with(want_suffix), "got: {}", got);
    }

    #[test]
    fn suggest_rewrite_path_returns_empty_when_no_anchor() {
        let got = suggest_rewrite_path("/usr/bin/node", "/home/foo/vco");
        assert!(got.is_empty(), "expected empty, got: {}", got);
    }

    #[test]
    fn suggest_rewrite_path_uses_first_whole_marker_component() {
        let (new_root, old, want) = if cfg!(target_os = "windows") {
            (
                r"C:\users\acme\fresh",
                r"C:\users\acme\old\.venv\claude_mcp_servers\python.exe",
                r"C:\users\acme\fresh\.venv\claude_mcp_servers\python.exe",
            )
        } else {
            (
                "/home/acme/fresh",
                "/home/acme/old/.venv/claude_mcp_servers/python",
                "/home/acme/fresh/.venv/claude_mcp_servers/python",
            )
        };
        assert_eq!(suggest_rewrite_path(old, new_root), want);
    }

    #[test]
    fn consent_token_is_one_shot_and_expires() {
        // Issue token, validate it consumes once.
        let token = uuid::Uuid::new_v4().to_string();
        {
            let mut map = consent_store().lock().unwrap();
            // Don't purge older test tokens — they shouldn't affect this case
            // (they expire on their own TTL). Just insert ours.
            map.insert(token.clone(), Instant::now());
        }
        // First consumption: succeeds.
        let consumed = {
            let mut map = consent_store().lock().unwrap();
            map.remove(&token).is_some()
        };
        assert!(consumed);
        // Second consumption: token is gone.
        let consumed2 = {
            let mut map = consent_store().lock().unwrap();
            map.remove(&token).is_some()
        };
        assert!(!consumed2);
    }

    #[test]
    fn entry_resource_path_prefers_command_when_absolute() {
        let entry = serde_json::json!({
            "command": "/home/foo/.venv/bin/python",
            "args": ["/home/foo/server.py"],
        });
        let path = entry_resource_path(&entry);
        // command IS an absolute path → use command.
        assert!(path.starts_with('/') || path.starts_with("C:"));
        // On unix this should be the python venv path; on Windows we
        // accept either since the test command is unix-shaped.
        if cfg!(not(target_os = "windows")) {
            assert_eq!(path, "/home/foo/.venv/bin/python");
        }
    }

    #[test]
    fn entry_resource_path_falls_back_to_args_when_command_is_bare() {
        let entry = serde_json::json!({
            "command": "node",
            "args": ["/srv/foobar/server.js"],
        });
        let path = entry_resource_path(&entry);
        assert_eq!(path, "/srv/foobar/server.js");
    }

    // ───────────────────────────────────────────────────────────────────
    // PR-42 reload_mcps_sighup tests
    // ───────────────────────────────────────────────────────────────────

    use std::cell::RefCell;

    /// Test fixture: records calls + replays canned pgrep output. NOT
    /// thread-safe — each test gets its own instance.
    struct StubRunner {
        /// pattern → canned stdout
        pgrep_responses: HashMap<String, Result<String, String>>,
        /// Records every PID we asked to signal.
        kill_calls: RefCell<Vec<u32>>,
        /// PIDs whose kill call should fail (simulates dead-PID race).
        kill_failures: HashMap<u32, String>,
    }

    impl StubRunner {
        fn new() -> Self {
            Self {
                pgrep_responses: HashMap::new(),
                kill_calls: RefCell::new(Vec::new()),
                kill_failures: HashMap::new(),
            }
        }
    }

    impl MaintCommandRunner for StubRunner {
        fn pgrep(&self, pattern: &str) -> Result<String, String> {
            self.pgrep_responses
                .get(pattern)
                .cloned()
                .unwrap_or_else(|| Ok(String::new()))
        }
        fn kill_sighup(&self, pid: u32) -> Result<(), String> {
            self.kill_calls.borrow_mut().push(pid);
            match self.kill_failures.get(&pid) {
                Some(e) => Err(e.clone()),
                None => Ok(()),
            }
        }
    }

    #[test]
    fn parse_pgrep_pids_handles_one_per_line() {
        let pids = parse_pgrep_pids("1234\n5678\n9012\n");
        assert_eq!(pids, vec![1234, 5678, 9012]);
    }

    #[test]
    fn parse_pgrep_pids_ignores_garbage_lines() {
        // Defensive: pgrep -f variants might prepend a header. Treat
        // any non-numeric line as a soft-skip.
        let pids = parse_pgrep_pids("\n  4242 \nnot-a-pid\n0\n1337\n");
        assert_eq!(pids, vec![4242, 1337]); // 0 filtered (not a real PID), garbage line skipped
    }

    #[test]
    fn parse_pgrep_pids_empty_when_no_matches() {
        assert!(parse_pgrep_pids("").is_empty());
        assert!(parse_pgrep_pids("\n\n  \n").is_empty());
    }

    #[test]
    fn reload_mcps_signals_all_matching_pids() {
        // Each pattern returning its PID set; all distinct PIDs get one
        // SIGHUP, no errors. (v0.2.101: only weaviate-kg remains a shipped
        // in-tree Python MCP process.)
        let mut runner = StubRunner::new();
        runner.pgrep_responses.insert(
            "weaviate_mcp/server.py".to_string(),
            Ok("1111\n2222\n".into()),
        );

        let report = reload_mcps_with(&runner, MCP_PROCESS_PATTERNS);

        assert_eq!(report.signaled_count, 2);
        assert_eq!(report.pids, vec![1111, 2222]);
        assert!(report.errors.is_empty(), "errors: {:?}", report.errors);
        assert!(!report.posix_only_skipped);

        // Verify the kill stub recorded exactly the expected PIDs in
        // discovery order.
        let kills = runner.kill_calls.borrow().clone();
        assert_eq!(kills, vec![1111, 2222]);
    }

    #[test]
    fn reload_mcps_dedups_pids_across_patterns() {
        // A single MCP process could (hypothetically) match multiple
        // substrings. We must not send SIGHUP twice to the same PID.
        let mut runner = StubRunner::new();
        runner.pgrep_responses.insert(
            "weaviate_mcp/server.py".to_string(),
            Ok("9999\n9999\n".into()),
        );

        let report = reload_mcps_with(&runner, MCP_PROCESS_PATTERNS);

        assert_eq!(report.pids, vec![9999]);
        assert_eq!(report.signaled_count, 1);
        assert_eq!(runner.kill_calls.borrow().clone(), vec![9999]);
    }

    #[test]
    fn reload_mcps_zero_pids_is_soft_success() {
        // No MCPs running yet. We report zero — NOT an error. This is
        // the common case during launcher boot before any Claude Code
        // session is open.
        let runner = StubRunner::new(); // no responses → all patterns return Ok("")
        let report = reload_mcps_with(&runner, MCP_PROCESS_PATTERNS);
        assert_eq!(report.signaled_count, 0);
        assert!(report.pids.is_empty());
        assert!(report.errors.is_empty());
    }

    #[test]
    fn reload_mcps_soft_fails_per_dead_pid() {
        // PID disappeared between pgrep and kill (race). One kill
        // failure does NOT abort the batch.
        let mut runner = StubRunner::new();
        runner.pgrep_responses.insert(
            "weaviate_mcp/server.py".to_string(),
            Ok("4444\n5555\n".into()),
        );
        runner
            .kill_failures
            .insert(4444, "No such process".to_string());

        let report = reload_mcps_with(&runner, MCP_PROCESS_PATTERNS);
        // Both PIDs were attempted; one failed (4444).
        assert_eq!(report.pids.len(), 2);
        assert_eq!(report.signaled_count, 1, "4444 failed, only 5555 succeeded");
        assert_eq!(report.errors.len(), 1);
        assert!(
            report.errors[0].contains("4444"),
            "error message must reference dead PID: {:?}",
            report.errors
        );
    }

    #[test]
    fn reload_mcps_records_pgrep_failure_without_aborting() {
        // One pattern's pgrep crashes; the other still works. We want
        // a partial-success report (not a fatal Err) so the watcher /
        // GUI can show "some MCPs signaled" rather than total failure.
        // Two explicit patterns (the shipped set is one pattern now).
        let patterns = ["alpha_mcp/server.py", "beta_mcp/server.py"];
        let mut runner = StubRunner::new();
        runner.pgrep_responses.insert(
            "alpha_mcp/server.py".to_string(),
            Err("pgrep: command not found".into()),
        );
        runner
            .pgrep_responses
            .insert("beta_mcp/server.py".to_string(), Ok("7777\n".into()));

        let report = reload_mcps_with(&runner, &patterns);
        assert_eq!(report.pids, vec![7777]);
        assert_eq!(report.signaled_count, 1);
        assert_eq!(report.errors.len(), 1);
        assert!(report.errors[0].contains("pgrep"));
    }

    #[test]
    fn reload_mcps_skips_own_pid() {
        // Defensive: if a pattern ever matches the launcher binary
        // itself, we MUST NOT send SIGHUP to our own process. The
        // launcher's default SIGHUP action is terminate.
        let own_pid = std::process::id();
        let mut runner = StubRunner::new();
        runner.pgrep_responses.insert(
            "weaviate_mcp/server.py".to_string(),
            Ok(format!("{}\n1234\n", own_pid)),
        );

        let report = reload_mcps_with(&runner, MCP_PROCESS_PATTERNS);
        // Own PID filtered out.
        assert_eq!(report.pids, vec![1234]);
        assert!(
            !runner.kill_calls.borrow().contains(&own_pid),
            "must not send SIGHUP to own PID {}",
            own_pid
        );
    }

    #[test]
    fn mcp_process_patterns_cover_shipped_servers() {
        // Regression guard: if a future PR adds a third MCP (or
        // renames an existing one), this assertion will remind us to
        // update MCP_PROCESS_PATTERNS or the watcher loses coverage.
        assert!(
            MCP_PROCESS_PATTERNS
                .iter()
                .any(|p| p.contains("weaviate_mcp")),
            "weaviate_mcp pattern missing"
        );
        // v0.2.101: `search_mcp` was deleted, so only weaviate-kg remains an
        // in-tree Python MCP process to reload.
        assert!(
            !MCP_PROCESS_PATTERNS
                .iter()
                .any(|p| p.contains("search_mcp")),
            "search_mcp was removed in v0.2.101 — its pattern must be gone"
        );
        // Each pattern must be specific enough to NOT match unrelated
        // python scripts. `_mcp/server.py` is the discipline.
        for p in MCP_PROCESS_PATTERNS {
            assert!(
                p.ends_with("/server.py"),
                "pattern {:?} must end with /server.py for narrow matching",
                p
            );
        }
    }
}
