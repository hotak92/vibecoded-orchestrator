//! PR-42 (v0.2.12 / 2026-05-16): `.claude/settings.json` watcher.
//!
//! Watches every registered project's `.claude/settings.json` file for
//! modify events. When an event fires (debounced 500 ms to coalesce
//! multi-byte writes from editors), invokes the same SIGHUP-based
//! reload logic exposed by the `reload_mcps_sighup` Tauri command —
//! every running orchestrator MCP gets SIGHUP, exits cleanly, then
//! Claude Code respawns it with fresh env on the next request.
//!
//! Design notes
//! ============
//!
//! * **MCPs are per-Claude-Code-session, not per-project.** On this
//!   user's machine `~/.claude.json` is shared by every workspace; an
//!   MCP subprocess belongs to the Claude Code session that spawned
//!   it, NOT to the project whose settings.json triggered the reload.
//!   So the watcher just signals every matching PID it can find —
//!   targeting by project would be more surgical but is unnecessary
//!   given the user-facing semantics ("editing env auto-reloads MCPs").
//!
//! * **Debounce, not throttle.** Editors (VS Code, vim with backup
//!   files, etc.) commonly fire multiple Modify events in quick
//!   succession for a single save: temp-file write → rename → chmod.
//!   We want to coalesce those into ONE SIGHUP burst, hence the
//!   500 ms quiet window after the last event before firing.
//!
//! * **Soft-fail.** A watcher init error (unsupported FS, permission
//!   denied) MUST NOT take the launcher down. We log to stderr and
//!   the manual "Reload MCPs" button stays available as the fallback.
//!
//! * **POSIX-only auto-reload.** On Windows `kill -HUP` doesn't exist;
//!   the watcher still runs (the file-system layer works on every OS)
//!   but the reload call short-circuits with `posix_only_skipped: true`.
//!   Surfacing a Windows toast that says "settings.json changed —
//!   restart your Claude Code session" is out of scope for this PR;
//!   keep the watcher quiet on Windows.
//!
//! Lifecycle
//! =========
//!
//! Spawned once from `lib.rs::run()` setup hook. Owns a tokio task
//! that:
//!   1. Awaits the install-boundary refresh gate (v0.2.102 L6 / OD-6 —
//!      see [`await_refresh_gate`]): on a boot that consumed an
//!      install-path seed, the watcher does not register a single watch
//!      until `refresh_all_projects_env_with_db` has completed, so the
//!      boundary refresh's N settings.json writes can never land on an
//!      armed watcher and SIGHUP every live MCP. A no-boundary boot arms
//!      immediately; a refresh that outlives the bounded wait (env-
//!      tunable, generous) arms anyway with a WARNING.
//!   2. Probes the launcher DB every 30 s for the project list.
//!   3. Maintains a `RecommendedWatcher` registered to each project's
//!      `.claude/settings.json` parent dir.
//!   4. Re-syncs the watch list when the project list changes (added,
//!      removed, folder moved).
//!   5. On every Modify event whose path ends in `.claude/settings.json`,
//!      schedules a debounced reload — sleep 500 ms, then call
//!      `reload_mcps_with(...)` directly (NOT through the Tauri
//!      command, which would need a State<Db> we don't have in the
//!      watcher's tokio task).
//!
//! The 30 s project-list re-poll is conservative; new projects appear
//! infrequently and the cost is one DB query.

use std::collections::hash_map::DefaultHasher;
use std::collections::{HashMap, HashSet};
use std::hash::{Hash, Hasher};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

use notify::{Event, EventKind, RecommendedWatcher, RecursiveMode, Watcher};
use tauri::{AppHandle, Manager, Runtime};
use tokio::sync::Mutex;

use crate::commands::maintenance;
use crate::db::Db;

/// Debounce window after the last Modify event before SIGHUP is fired.
/// Coalesces editor-multiwrite patterns into a single reload.
const DEBOUNCE_WINDOW: Duration = Duration::from_millis(500);

/// Re-poll cadence for the project list. Cheap (one SQLite SELECT) but
/// MCP-process startup costs dwarf this anyway.
const PROJECT_LIST_RE_POLL: Duration = Duration::from_secs(30);

/// The files of Claude Code's project settings layer the watcher follows,
/// each with the `vco_lib.env_projection_check read-env` surface name its env
/// object is read under. v0.2.104 L5: the env projection writes the
/// machine-local keys (absolute paths, launcher ids, service URLs/ports —
/// `vco_lib.config_projection.MACHINE_LOCAL_ENV_KEYS`) into
/// `settings.local.json`, which Claude Code merges over `settings.json` for
/// the MCP subprocesses — so a port change now lands THERE, and a watcher
/// following `settings.json` alone would never reload the MCPs for it. Each
/// file keeps its own diff-guard baseline.
const WATCHED_SETTINGS_FILES: &[(&str, &str)] = &[
    ("settings.json", "claude_settings_json"),
    ("settings.local.json", "claude_settings_local_json"),
];

/// The `read-env` surface of a watched settings file (`None` for any other).
fn settings_surface_of(path: &Path) -> Option<&'static str> {
    let name = path.file_name()?.to_str()?;
    WATCHED_SETTINGS_FILES
        .iter()
        .find(|(file, _)| *file == name)
        .map(|(_, surface)| *surface)
}

// ═══════════════════════════════════════════════════════════════════════
// v0.2.102 (L6 / OD-6): the install-boundary refresh gate.
// ═══════════════════════════════════════════════════════════════════════
//
// Boot-order rule: `settings_json_watcher` is ARMED only after the
// install-boundary bulk settings.json refresh
// (`refresh_all_projects_env_with_db`, run from `lib.rs` setup when the
// install-path seed is consumed — once per install/update boundary) has
// completed. Before this gate the ordering was incidental: the refresh ran
// synchronously earlier in the same `setup()` closure, and the pull-in R
// report (2026-10-06) had to document "the refresh must NOT be detached,
// because its writes would land after the watcher arms and turn the silent
// boot refresh into a global MCP SIGHUP". The gate makes the order
// STRUCTURAL: `lib.rs` hands the watcher spawn a oneshot receiver that the
// refresh completes, the watcher awaits it before creating ANY watch, and a
// bounded (env-tunable, generous) wait expires into arm-anyway with a
// WARNING — a wedged refresh must not leave the install without a
// settings.json watcher forever.

/// Bounded wait for the install-boundary refresh, when one is in flight.
/// Env-tunable via `VCT_SETTINGS_WATCHER_REFRESH_WAIT_SECS` (positive
/// integer seconds). Generous by design: the refresh is N serial
/// `vco_lib.config_projection` subprocesses with a 300 s per-project cap
/// (v0.2.101 owner ruling), so the bound must cover a large project list
/// on slow hardware — 30 minutes — not a single fast projection.
pub(crate) const DEFAULT_REFRESH_GATE_WAIT: Duration = Duration::from_secs(30 * 60);

/// Env knob for [`DEFAULT_REFRESH_GATE_WAIT`], in seconds.
pub(crate) const ENV_REFRESH_GATE_WAIT_SECS: &str = "VCT_SETTINGS_WATCHER_REFRESH_WAIT_SECS";

/// The gate wait: `VCT_SETTINGS_WATCHER_REFRESH_WAIT_SECS` seconds when set
/// to a positive integer, the generous default otherwise.
pub(crate) fn refresh_gate_wait() -> Duration {
    refresh_gate_wait_from(std::env::var(ENV_REFRESH_GATE_WAIT_SECS).ok().as_deref())
}

/// Pure core of [`refresh_gate_wait`] (env reads are process-global).
fn refresh_gate_wait_from(raw: Option<&str>) -> Duration {
    raw.and_then(|v| v.trim().parse::<u64>().ok())
        .filter(|secs| *secs > 0)
        .map(Duration::from_secs)
        .unwrap_or(DEFAULT_REFRESH_GATE_WAIT)
}

/// How the watcher came to be armed, for logging + tests.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum RefreshGateOutcome {
    /// No boundary refresh this boot — armed immediately (every ordinary
    /// boot; the leave-alone arm).
    NoRefresh,
    /// The boundary refresh completed — armed after it (the structural
    /// boot-order rule).
    RefreshCompleted,
    /// The bounded wait expired with the refresh unresolved — armed anyway,
    /// with a WARNING (the refresh's writes may still land on the armed
    /// watcher; the diff-guard's seeded baselines decide whether they
    /// signal).
    TimedOut(Duration),
}

/// Await the install-boundary refresh gate before arming. `None` means no
/// boundary refresh is in flight this boot. A sender that is DROPPED (rather
/// than sending) also counts as completion — the refresh is synchronous
/// today, and both "done" and "gave up without a value" release the watcher.
///
/// PURE-ish core (no watcher, no Tauri state): injectable in tests via the
/// oneshot, so the arm/leave-alone arms are provable without a boot.
pub(crate) async fn await_refresh_gate(
    gate: Option<tokio::sync::oneshot::Receiver<()>>,
    wait: Duration,
) -> RefreshGateOutcome {
    let Some(rx) = gate else {
        return RefreshGateOutcome::NoRefresh;
    };
    match tokio::time::timeout(wait, rx).await {
        // Send or drop both resolve the receiver: the refresh is over.
        Ok(_) => RefreshGateOutcome::RefreshCompleted,
        Err(_elapsed) => RefreshGateOutcome::TimedOut(wait),
    }
}

// ═══════════════════════════════════════════════════════════════════════
// v0.2.72 (C-P8): diff-guard — skip needless SIGHUP on idempotent writes.
// ═══════════════════════════════════════════════════════════════════════
//
// Root cause of the mystery mid-session `-32000 Connection closed`: this
// watcher SIGHUPs the weaviate-kg / search MCPs on ANY `.claude/settings.json`
// Modify event, INCLUDING the byte-idempotent re-projections that
// `config_projection.apply_project_env` emits (see
// `tests/test_config_projection.py::test_apply_settings_json_idempotent`).
// Those writes change no MCP-relevant env, but the SIGHUP still exits the
// live MCP cleanly (`claude_mcp_servers/_lib/sighup_handler.py` →
// `sys.exit(0)`); Claude Code only notices the dead pipe lazily on the NEXT
// tool call → the `-32000`.
//
// The watcher sees the event AFTER the write, so it cannot diff the file
// old-vs-new. Instead it keeps a watcher-OWNED per-project hash of the
// MCP-relevant env SUBSET (computed at fire-time from the CURRENT
// settings.json) and compares it to the last-seen hash. Idempotent write →
// unchanged hash → SKIP the reload.
//
// DENYLIST, not allowlist (fail-safe): reload UNLESS the change is provably
// MCP-irrelevant.
//   * hash CHANGED   → reload + update cache.
//   * hash UNCHANGED → SKIP (the whole fix).
//   * NO baseline yet (first event / cache miss / unreadable file) →
//     fail-OPEN: reload + seed the cache.
//
// v0.2.102 (W4-F defect A): the fail-open above was reachable on EVERY
// launcher boot — the baseline cache is born EMPTY, so the FIRST
// settings.json event per project after start (typically the launcher's
// own env re-projection, `refresh_all_projects_env_with_db`) SIGHUPped
// every live MCP even when the write was a no-op for MCP-relevant env
// (launcher log 2026-10-08 14:21:59: "auto-reload: signaled 1 MCP
// process(es)" with no user-visible change). Fix at the root: `sync_watches`
// SEEDS the baseline for every settings.json newly added to the watch set
// (see `seed_baselines` / `seed_new_watch_baselines`), so only a REAL
// change of MCP-relevant env AFTER that point signals. The fail-open
// `old_hash == None` arm stays for the residual cases where seeding could
// not produce a baseline: the file did not exist / was unreadable at watch
// time, or its body is neither strict JSON nor readable by the JSONC
// bridge — for those we still cannot PROVE MCP-irrelevance, and a needless
// reload is the benign failure compared to a live MCP silently keeping
// stale env (DENYLIST discipline above).
//
// The manual "Reload MCPs" button (the `reload_mcps_sighup` Tauri command)
// stays UNCONDITIONAL — only this watcher-auto path gets the diff-guard.
//
// v0.2.72 (pre-gate audit F1): the diff-guard evaluation is PER-PATH, not
// last-event-only. The debounce still coalesces bursts into one surviving
// task (last-writer-wins on `last_event`), but every event's settings.json
// path is recorded in a `pending` set; at fire time the surviving task
// DRAINS the whole set and evaluates `mcp_env_changed` for EVERY drained
// path. Without this, `refresh_all_projects_env_with_db` rewriting N
// projects' settings.json inside one debounce window collapsed to a single
// decision on the LAST-written file — if THAT file's MCP-relevant subset
// was unchanged (e.g. sticky per-project ACTIVE_EMBEDDING), the SIGHUP was
// skipped and the OTHER projects' real changes never reloaded the MCP.
// One path changed → one global SIGHUP (reloads are process-wide anyway).

/// The `.claude/settings.json` `env` keys whose VALUES the orchestrator
/// MCPs actually CONSUME (or whose change alters the Weaviate/local model server/
/// code-embed connection the MCPs depend on). Hashing only these values —
/// rather than the whole file — is what lets an idempotent re-projection
/// produce an unchanged hash and skip the needless SIGHUP.
///
/// DENYLIST discipline: this list is deliberately GENEROUS (fail-safe).
/// A key that is MCP-relevant but accidentally omitted here would cause a
/// real env change to be silently ignored (MCP keeps stale env) — the
/// worse failure. A key that is MCP-IRRELEVANT but accidentally included
/// only costs an occasional needless reload — the benign failure. When in
/// doubt, keep the key.
///
/// MUST MATCH the `os.getenv(...)` / `os.environ.get(...)` reads in
/// `claude_mcp_servers/weaviate_mcp/server.py` (the only in-tree Python MCP
/// after v0.2.101 deleted `search_mcp`), intersected with the keys
/// `vco_lib/config_projection.py::_CANONICAL_KEYS` actually writes into
/// `.claude/settings.json` `env` (plus a few MCP-consumed keys — GRPC_PORT,
/// EMBEDDING_MODEL, CODE_EMBED_SERVICE_URL, DUAL_EMBEDDING_ENABLED — that a
/// user may hand-add to settings.json even though the current projection
/// routes them via `~/.claude.json` instead). BEWARE the key-NAME mismatch
/// between the two surfaces: the projection writes `WEAVIATE_PORT` /
/// `CODE_EMBED_URL` / `DUAL_EMBEDDING_WRITE_ALL_SLOTS`, while the MCP reads
/// `GRPC_PORT` / `CODE_EMBED_SERVICE_URL` / `DUAL_EMBEDDING_ENABLED`; both
/// spellings are listed so a change under EITHER surface is caught.
///
/// Deliberately EXCLUDED (MCP-irrelevant → their change must NOT reload):
///   * `GITHUB_TOKEN` — not consumed by the weaviate/search MCPs.
///   * `VCT_ORCHESTRATOR_ROOT` / `VCT_INFRASTRUCTURE_DIR` / `VCT_INSTALL_ROOT`
///     — path env for scripts/hooks, not MCP search behaviour.
///   * hook/agent/skill blocks and any other non-`env` settings.json keys —
///     they never land in the hashed subset because we only hash `env`.
const MCP_RELEVANT_ENV_KEYS: &[&str] = &[
    // --- KG / diagram / dev collection routing (weaviate_mcp reads all) ---
    "KG_COLLECTION",
    "SHARED_KG_COLLECTION",
    "DEVELOPMENT_COLLECTION",
    "DIAGRAMS_COLLECTION",
    // --- shared-KG access gates (weaviate_mcp reads all three) ---
    "SHARED_KG_READ_DISABLED",
    "SHARED_KG_WRITE_DISABLED",
    "SHARED_KG_OPT_OUT", // legacy alias for SHARED_KG_WRITE_DISABLED
    // --- cross-project access matrices (weaviate_mcp reads) ---
    "VCT_KG_ACCESS_LIST",
    "VCT_CODE_GRAPH_ACCESS_LIST",
    "VCT_DIAGRAMS_ACCESS_LIST",
    // --- project identity (weaviate_mcp reads PROJECT_NAME / CODE_GRAPH_PROJECT / VCT_PROJECT_ID) ---
    "PROJECT_NAME",
    "CODE_GRAPH_PROJECT",
    "VCT_PROJECT_ID",
    // --- embedding selection (weaviate_mcp reads ACTIVE_EMBEDDING / EMBEDDING_MODEL /
    // EMBEDDING_SOURCE / CODE_EMBED_MODEL) ---
    "ACTIVE_EMBEDDING",
    "EMBEDDING_MODEL",
    // F-7 (v0.2.75): weaviate_mcp reads these too. EMBEDDING_SOURCE selects
    // weaviate-vs-service vectors; CODE_EMBED_MODEL names the code-embed
    // model. A user hand-editing either in settings.json env expects the
    // live MCP to pick it up — without listing them the watcher hash-matches
    // the unchanged subset and SKIPS the reload (the F-7 staleness).
    "EMBEDDING_SOURCE",
    "CODE_EMBED_MODEL",
    // --- F-7 (v0.2.75): KG retrieval tiers + hybrid tuning (weaviate_mcp's
    // hybrid_search reads all of these; CLAUDE.md advertises hand-editing
    // KG_TIER_FULL etc. in settings.json env). KG_BASE_DIR relocates where
    // the MCP writes/reads the knowledge tree. All previously missing → a
    // hand-edit silently never reloaded. ---
    "KG_BASE_DIR",
    "KG_TIER_MIN",
    "KG_TIER_SINGLE_CHUNK",
    "KG_TIER_THREE_CHUNKS",
    "KG_TIER_FULL",
    // v0.2.114: the arctic set of the same four tiers. Both sets are now
    // projected from Preferences → Retrieval tuning (retrieval-tuning.toml),
    // so a save must reload a running MCP for either embedding family.
    "KG_TIER_MIN_ARCTIC",
    "KG_TIER_SINGLE_CHUNK_ARCTIC",
    "KG_TIER_THREE_CHUNKS_ARCTIC",
    "KG_TIER_FULL_ARCTIC",
    "KG_HYBRID_ALPHA",
    "KG_HYBRID_CHUNK_BUDGET",
    // v0.2.75 P3f: over-fetch multiplier (fetch N×limit from Weaviate before
    // rerank) — a hand-editable retrieval-fan-out knob, same reload class as
    // the KG_HYBRID_* / KG_TIER_* tunables above.
    "KG_OVERFETCH_MULTIPLIER",
    // --- F-7 (v0.2.75): code-graph retrieval tiers + expansion/rerank knobs
    // (weaviate_mcp's search_code_graph reads all of these). The floors are
    // already listed above (VCO_CODE_GRAPH_*_FLOOR); these are the tier
    // thresholds + expansion/sibling/truncation knobs that were still
    // missing. CODE_SIBLINGS_RANK is read as _1 / _2 (both listed — the
    // list stores concrete spellings, no wildcards). ---
    "CODE_TIER_MIN",
    "CODE_TIER_SINGLE_CHUNK",
    "CODE_TIER_THREE_CHUNKS",
    "CODE_TIER_FULL",
    "CODE_EXPANSION_LIMIT",
    "CODE_SIBLINGS_RANK_1",
    "CODE_SIBLINGS_RANK_2",
    "CODE_TRUNC_CHARS",
    // --- v0.2.72 codegraph retrieval floors (weaviate_mcp's search_code_graph
    // reads these via code_ranking.resolve_retrieval_floor /
    // resolve_post_rerank_floor). set_codegraph_floors re-projects them into
    // every project's settings.json; without listing them here the watcher
    // would hash-match an idempotent-looking write and SKIP the reload, leaving
    // the live MCP on stale floors (the F5 staleness the fold-in closes). The
    // deprecated single-floor alias is listed too (code_ranking still honours
    // it as the post-rerank gate). ---
    "VCO_CODE_GRAPH_RETRIEVAL_FLOOR",
    "VCO_CODE_GRAPH_POST_RERANK_FLOOR",
    "VCO_CODE_GRAPH_SCORE_FLOOR", // deprecated alias → post-rerank floor
    // --- dual-write / dual-log toggles ---
    // projection surface writes DUAL_EMBEDDING_WRITE_ALL_SLOTS; the MCP /
    // embedding_service read is DUAL_EMBEDDING_ENABLED — list both spellings.
    "DUAL_EMBEDDING_WRITE_ALL_SLOTS",
    "DUAL_EMBEDDING_ENABLED",
    "DUAL_RL_LOG_ENABLED",
    // --- connection endpoints (weaviate_mcp reads WEAVIATE_URL /
    // LOCAL_MODELS_URL / OLLAMA_BASE_URL / GRPC_PORT) ---
    "WEAVIATE_URL",
    "LOCAL_MODELS_URL",
    "OLLAMA_BASE_URL", // F-7 (v0.2.75): alt Ollama endpoint spelling the MCP reads
    "GRPC_PORT",
    "WEAVIATE_GRPC_PORT", // alt spelling the MCP also reads
    // projection writes *_PORT / CODE_EMBED_URL; the MCP reads
    // CODE_EMBED_SERVICE_URL. List every spelling so a port/url change under
    // any surface triggers a reload (fail-safe — these gate the backends the
    // MCP connects to).
    "WEAVIATE_PORT",
    "LOCAL_MODELS_PORT",
    "CODE_EMBED_URL",
    "CODE_EMBED_PORT",
    "CODE_EMBED_SERVICE_URL",
    // NOTE (WP-Q item 3 / G6): RL_SERVER_URL / RL_SERVER_PORT are NOT listed
    // here on purpose. Per the H.1 contract they are NOT projected into
    // settings.json env at all — the MCP resolves the RL port live from the
    // hub's ProjectConfig.rl_server_port (module_ports SoT), so there is no
    // settings.json write to hash-gate a reload on. See
    // tests/test_f7_mcp_relevant_env_keys_coverage.py DOCUMENTED_EXCLUSIONS.
    // --- search MCP ---
    "OPENALEX_EMAIL",
];

/// Hash the MCP-relevant env subset of a `.claude/settings.json` body.
///
/// Returns `None` when the body isn't valid JSON (the caller treats an
/// unparseable file as "no baseline" → fail-open reload). A file with no
/// `env` object, or an `env` that contains none of the relevant keys,
/// hashes to a stable value (the empty selection) — two such writes in a
/// row therefore compare equal and correctly skip the reload.
///
/// The hash is order-independent: we collect `(key, value)` pairs for the
/// present relevant keys, sort them, and feed them to the hasher. This
/// makes the result robust to JSON key-ordering differences between the
/// writer and any re-serialisation.
///
/// Strict JSON only: a body that is not strict JSON (a JSONC file, which
/// Claude Code accepts) returns `None` here and is hashed from the env object
/// the Python JSONC reader returns instead — see [`jsonc_hashes`].
fn hash_mcp_env(settings_json: &str) -> Option<u64> {
    let parsed: serde_json::Value = serde_json::from_str(settings_json).ok()?;
    Some(hash_env_subset(
        parsed.get("env").and_then(|e| e.as_object()),
    ))
}

/// The order-independent hash of the MCP-relevant subset of an `env`
/// object — ONE hash rule for the strict-JSON fast path and the JSONC path.
fn hash_env_subset(env: Option<&serde_json::Map<String, serde_json::Value>>) -> u64 {
    let mut pairs: Vec<(&str, String)> = Vec::new();
    if let Some(env) = env {
        for &key in MCP_RELEVANT_ENV_KEYS {
            if let Some(val) = env.get(key) {
                // Stringify the value canonically. `env` values are almost
                // always JSON strings, but stringify defensively so a
                // number/bool value also hashes stably.
                let val_str = match val {
                    serde_json::Value::String(s) => s.clone(),
                    other => other.to_string(),
                };
                pairs.push((key, val_str));
            }
        }
    }
    pairs.sort();

    let mut hasher = DefaultHasher::new();
    for (k, v) in &pairs {
        k.hash(&mut hasher);
        v.hash(&mut hasher);
    }
    hasher.finish()
}

/// v0.2.97: MCP-env hashes for the drained paths whose body is NOT strict
/// JSON, read through the ONE JSONC reader (`vco_lib_bridge::
/// read_settings_env_blocks` → `python -m vco_lib.env_projection_check
/// read-env`). Before this, such a body was "unparseable", so EVERY write to
/// a JSONC settings.json — including the idempotent re-projections the
/// diff-guard exists to absorb — SIGHUPped the MCPs.
///
/// Why the bridge and not a Rust JSONC parse: comment / trailing-comma rules
/// have one home (`vco_lib.jsonc_edit`). Cost: ONE spawn per debounce window
/// for all such paths together, and none at all for strict-JSON bodies
/// (JSON is a subset of JSONC, so serde's parse of those is the same answer).
/// A path the bridge cannot read is simply absent from the map, which keeps
/// the existing fail-OPEN reload for it — and a reload writes no
/// settings.json, so a failing bridge cannot start a reload loop.
fn jsonc_hashes(root: Option<&Path>, bodies: &HashMap<PathBuf, String>) -> HashMap<PathBuf, u64> {
    let jsonc: Vec<(&PathBuf, PathBuf, &'static str)> = bodies
        .iter()
        .filter(|(_, body)| !body.trim().is_empty() && hash_mcp_env(body).is_none())
        .filter_map(|(path, _)| {
            let folder = path.parent()?.parent()?.to_path_buf();
            Some((path, folder, settings_surface_of(path)?))
        })
        .collect();
    let mut out = HashMap::new();
    if jsonc.is_empty() {
        return out;
    }
    let folders: Vec<&Path> = jsonc.iter().map(|(_, f, _)| f.as_path()).collect();
    let blocks = match crate::services::vco_lib_bridge::read_settings_env_blocks(root, &folders) {
        Ok(b) => b,
        Err(e) => {
            tracing::warn!(
                "[settings_json_watcher] JSONC settings.json read failed ({}) — failing open",
                e
            );
            return out;
        }
    };
    for (path, folder, surface) in jsonc {
        if let Ok(Some(env)) =
            crate::services::vco_lib_bridge::env_block_of(&blocks, &folder, surface)
        {
            out.insert(path.clone(), hash_env_subset(Some(&env)));
        }
    }
    out
}

/// Pure decision function: should the watcher fire an MCP reload for a
/// `.claude/settings.json` write, given the last-seen MCP-env hash for
/// this project and the CURRENT file body?
///
/// DENYLIST / fail-safe semantics:
///   * `old_hash == None` (no baseline yet)               → `true`  (fail-open reload).
///   * current body unparseable (`hash_mcp_env` → None)   → `true`  (fail-open reload).
///   * hash CHANGED vs baseline                            → `true`  (reload).
///   * hash UNCHANGED vs baseline                          → `false` (SKIP — the fix).
///
/// Extracted as a free function (no Tauri / DB / FS state) so it is unit
/// testable without a running launcher. The caller is responsible for
/// updating its per-project cache with `hash_mcp_env(new_settings_json)`
/// whenever this returns `true` (or whenever the file first becomes
/// readable) — see `fire_reload`.
// Test-only since v0.2.97: production composes `hash_moved` with the JSONC
// fallback in `evaluate_drained_paths`; the body-level form is what the
// diff-guard tests below pin.
#[cfg(test)]
fn mcp_env_changed(old_hash: Option<u64>, new_settings_json: &str) -> bool {
    hash_moved(old_hash, hash_mcp_env(new_settings_json))
}

/// The decision core of [`mcp_env_changed`], on hashes: `now == None` (could
/// not read) and `old == None` (no baseline) both fail OPEN.
fn hash_moved(old_hash: Option<u64>, now_hash: Option<u64>) -> bool {
    match (old_hash, now_hash) {
        // Unparseable current file → fail-open (can't prove irrelevance).
        (_, None) => true,
        // No baseline → fail-open (first event / cache miss).
        (None, Some(_)) => true,
        // Baseline present → reload iff the relevant-env hash moved.
        (Some(prev), Some(now)) => prev != now,
    }
}

/// Per-process state shared between the file-watcher's blocking
/// callback thread and the tokio task that schedules debounced reloads.
struct WatchState {
    /// Timestamp of the most recent settings.json modify event. The
    /// debounce task checks this and fires SIGHUP iff at least
    /// `DEBOUNCE_WINDOW` has elapsed since the last update.
    last_event: Mutex<Option<Instant>>,
    /// Set of project dirs we're currently watching, for incremental
    /// add/remove logic on project-list changes.
    watched: Mutex<HashSet<PathBuf>>,
    /// v0.2.72 (C-P8) diff-guard cache: per settings.json path, the hash
    /// of the MCP-relevant env subset as of the LAST time we fired (or
    /// seeded a baseline for) this file. Keyed by the canonical
    /// `.claude/settings.json` PathBuf from the modify event. A cache miss
    /// (first-ever event for a path) fails OPEN — see `mcp_env_changed`.
    ///
    /// v0.2.102 (W4-F defect A): `sync_watches` seeds an entry for every
    /// settings.json newly added to the watch set (at watcher start and on
    /// each 30 s re-poll that picks up a new project), so the first event
    /// after boot is DIFFED, not fail-opened. A cache miss now means the
    /// file was absent/unreadable at seed time — still fail-open.
    last_mcp_env_hash: Mutex<HashMap<PathBuf, u64>>,
    /// v0.2.72 (F1) per-path pending set: every settings.json modify event
    /// inserts its path here (and bumps `last_event`). The surviving
    /// debounce task drains the WHOLE set and evaluates the diff-guard for
    /// each drained path, so a multi-project rewrite burst (e.g.
    /// `refresh_all_projects_env_with_db`) can't collapse to a single
    /// decision on the last-written file.
    pending: Mutex<HashSet<PathBuf>>,
}

impl WatchState {
    fn new() -> Self {
        Self {
            last_event: Mutex::new(None),
            watched: Mutex::new(HashSet::new()),
            last_mcp_env_hash: Mutex::new(HashMap::new()),
            pending: Mutex::new(HashSet::new()),
        }
    }

    /// v0.2.72 (F5): forget diff-guard state for projects whose watch was
    /// just removed (project unregistered / folder gone). Without this the
    /// `last_mcp_env_hash` map (and, pathologically, the `pending` set)
    /// grows monotonically across project add/remove cycles, and a
    /// re-added project at the same path would compare against a stale
    /// baseline instead of failing open.
    async fn prune_removed_dirs(&self, removed_dirs: &[PathBuf]) {
        if removed_dirs.is_empty() {
            return;
        }
        let mut cache = self.last_mcp_env_hash.lock().await;
        let mut pending = self.pending.lock().await;
        for dir in removed_dirs {
            for (file, _) in WATCHED_SETTINGS_FILES {
                let settings_path = dir.join(file);
                cache.remove(&settings_path);
                pending.remove(&settings_path);
            }
        }
    }
}

/// Spawn the settings.json watcher in the background.
///
/// Idempotent at the API level — `lib.rs::run()` calls this once per
/// launcher process. Soft-fails on `notify` init errors (logs +
/// returns); the manual "Reload MCPs" button stays as the fallback.
///
/// v0.2.102 (L6 / OD-6): `refresh_done` is the install-boundary refresh
/// gate — `Some(rx)` when this boot consumed an install-path seed and its
/// `refresh_all_projects_env_with_db` is (or will be) running; the watcher
/// arms only after the gate resolves or the bounded wait expires (WARNING).
/// `None` on every ordinary boot arms immediately.
pub fn spawn<R: Runtime + 'static>(
    app: AppHandle<R>,
    refresh_done: Option<tokio::sync::oneshot::Receiver<()>>,
) {
    // Windows skip: the OS-level file watcher works, but the
    // downstream `reload_mcps_with` call will short-circuit because
    // `kill -HUP` is POSIX-only. No point burning a task on a no-op.
    if cfg!(windows) {
        tracing::warn!(
            "[settings_json_watcher] skipped on Windows (SIGHUP is POSIX-only); \
             use the manual 'Reload MCPs' button or restart your Claude Code session"
        );
        return;
    }

    tauri::async_runtime::spawn(async move {
        match await_refresh_gate(refresh_done, refresh_gate_wait()).await {
            RefreshGateOutcome::NoRefresh => {}
            RefreshGateOutcome::RefreshCompleted => {
                tracing::debug!(
                    "[settings_json_watcher] install-boundary refresh completed — arming"
                );
            }
            RefreshGateOutcome::TimedOut(waited) => {
                tracing::warn!(
                    "[settings_json_watcher] install-boundary refresh did not complete \
                     within {:?} — arming anyway (the refresh's writes may still land on \
                     the armed watcher)",
                    waited
                );
            }
        }
        if let Err(e) = run_loop(app).await {
            tracing::warn!(
                "[settings_json_watcher] loop exited: {} (manual reload still available)",
                e
            );
        }
    });
}

/// Watcher main loop. Holds the `notify::RecommendedWatcher` for the
/// task's lifetime (dropping it tears down the OS-level watch).
async fn run_loop<R: Runtime + 'static>(app: AppHandle<R>) -> Result<(), String> {
    let state = Arc::new(WatchState::new());

    // Channel that the notify callback writes Modify events into.
    // We use std::sync::mpsc because notify's callback is a `Fn`
    // closure executed on a non-tokio thread; the receiver side runs
    // on a tokio task that bridges into the debounce logic.
    let (tx, rx) = std::sync::mpsc::channel::<notify::Result<Event>>();

    let mut watcher: RecommendedWatcher = notify::recommended_watcher(move |res| {
        // Soft-fail: a send error means the receiver is gone, which
        // means we're shutting down. Drop silently.
        let _ = tx.send(res);
    })
    .map_err(|e| format!("notify::recommended_watcher: {}", e))?;

    // Initial project list sync. Failure here is non-fatal — we'll
    // retry on the next 30 s tick.
    if let Err(e) = sync_watches(&app, &mut watcher, &state).await {
        tracing::warn!(
            "[settings_json_watcher] initial sync failed: {} (will retry)",
            e
        );
    }

    // Bridge: a blocking-thread receiver that pumps events into a
    // tokio-friendly channel. We can't directly `await rx.recv()`
    // because std::sync::mpsc::Receiver is sync-only.
    let (evt_tx, mut evt_rx) = tokio::sync::mpsc::unbounded_channel::<Event>();
    std::thread::spawn(move || {
        while let Ok(res) = rx.recv() {
            if let Ok(event) = res {
                if evt_tx.send(event).is_err() {
                    break; // tokio receiver dropped — we're shutting down
                }
            }
            // notify errors are swallowed — the watcher would log them
            // on its own backend, and a single FS-level error shouldn't
            // take down the whole watcher loop.
        }
    });

    let mut re_poll_deadline = Instant::now() + PROJECT_LIST_RE_POLL;
    loop {
        // Race three things:
        //   1. New filesystem event from notify (most frequent).
        //   2. The 30 s project-list re-poll tick (re-sync watches).
        //   3. (No explicit shutdown signal — the launcher exits will
        //      drop the AppHandle and the task naturally terminates
        //      when the next operation fails.)
        let now = Instant::now();
        let until_re_poll = re_poll_deadline.saturating_duration_since(now);

        tokio::select! {
            maybe_evt = evt_rx.recv() => {
                let Some(event) = maybe_evt else { break }; // sender dropped
                if !is_modify(&event) {
                    continue;
                }
                // Extract the concrete `.claude/settings.json` path from the
                // event so the diff-guard can read THAT file at fire-time and
                // key its per-project hash cache on it. `None` here means the
                // event touched only sibling files → not our concern.
                let Some(settings_path) = first_settings_json_path(&event.paths) else {
                    continue;
                };
                schedule_debounced_reload(app.clone(), state.clone(), settings_path);
            }
            _ = tokio::time::sleep(until_re_poll) => {
                re_poll_deadline = Instant::now() + PROJECT_LIST_RE_POLL;
                if let Err(e) = sync_watches(&app, &mut watcher, &state).await {
                    tracing::warn!("[settings_json_watcher] re-sync failed: {} (will retry)", e);
                }
            }
        }
    }
    Ok(())
}

/// Sync the watcher's registered paths against the current project
/// list. Adds new project parent dirs, removes stale ones.
async fn sync_watches<R: Runtime + 'static>(
    app: &AppHandle<R>,
    watcher: &mut RecommendedWatcher,
    state: &WatchState,
) -> Result<(), String> {
    let db = app
        .try_state::<Db>()
        .ok_or_else(|| "launcher.db not available".to_string())?;
    // v0.2.96 WP-8 (register issue 5): during the update's DB swap window
    // the managed connection is the schema-less in-memory stand-in;
    // `list_projects()` then fails with `no such table: projects` and the
    // 30 s re-poll logs that warning for the whole binary-refresh window
    // (the 2026-09-20 log storm). Stand down instead — the re-poll
    // catches up on its next tick after `reopen_after_update`. Only the
    // stand-in is silenced: a genuinely broken file-backed DB still
    // reports errors.
    //
    // v0.2.100 WP-02: the stand-down is the typed `Db::ensure_live` verdict
    // (`DbStandby`), the one guard every managed-connection caller shares.
    let live = match db.ensure_live() {
        Ok(live) => live,
        Err(standby) => {
            tracing::debug!("[settings_json_watcher] re-sync stood down: {}", standby);
            return Ok(());
        }
    };
    let projects = live
        .list_projects()
        .map_err(|e| format!("list_projects: {}", e))?;

    let desired: HashSet<PathBuf> = projects
        .iter()
        .map(|p| settings_json_dir_for(&p.folder_path))
        .filter(|p| p.is_dir())
        .collect();

    let mut watched = state.watched.lock().await;

    // Add new.
    // v0.2.102 (W4-F review F1): the settings.json body is captured BEFORE
    // the watch is registered, per dir, so the seeded baseline is the TRUE
    // pre-watch body. Reading it after `watch()` left a window in which a
    // REAL MCP-relevant write landed between registration and the seed
    // read: the seed cached the POST-write hash, the queued event drained
    // to the same body → "unchanged" → skip, and the live MCPs silently
    // kept stale env. With a pre-watch baseline any post-registration write
    // is always a diff: a real change reloads, a no-op write skips.
    let mut added: HashMap<PathBuf, String> = HashMap::new();
    for dir in desired.difference(&watched) {
        match capture_pre_watch_body(
            dir,
            |p| std::fs::read_to_string(p).unwrap_or_default(),
            |d| {
                watcher
                    .watch(d, RecursiveMode::NonRecursive)
                    .map_err(|e| e.to_string())
            },
        ) {
            Err(e) => {
                tracing::warn!(
                    "[settings_json_watcher] watch({}) failed: {} (skipping)",
                    dir.display(),
                    e
                );
                continue;
            }
            Ok(pre_watch_bodies) => {
                added.extend(pre_watch_bodies);
            }
        }
    }
    // v0.2.102 (W4-F defect A): seed the diff-guard baseline for every
    // settings.json we just started watching — from the PRE-watch bodies —
    // so the FIRST event after watcher start (typically the launcher's own
    // env re-projection) is DIFFED against the on-disk body instead of
    // failing open into a SIGHUP of every live MCP.
    seed_new_watch_baselines(&app, &state, &added).await;
    // Remove gone.
    let removed: Vec<PathBuf> = watched.difference(&desired).cloned().collect();
    for dir in &removed {
        let _ = watcher.unwatch(dir);
    }
    *watched = desired;
    drop(watched);
    // v0.2.72 (F5): drop the removed projects' diff-guard cache entries
    // (and any not-yet-drained pending events) alongside the unwatch.
    state.prune_removed_dirs(&removed).await;
    Ok(())
}

/// v0.2.102 (W4-F review F1): the add-loop step for ONE newly watched dir,
/// extracted so the ORDERING is provable in a unit test. The settings.json
/// body is read BEFORE the watch is registered (both are injected closures
/// — `read_body` is `fs::read_to_string`, `watch` is `watcher.watch`), so
/// the returned baseline is the TRUE pre-watch body. Reading it after
/// `watch()` instead left a window in which a real MCP-relevant write
/// landed between registration and the seed read: the seed cached the
/// post-write hash, the queued event drained the same body → "unchanged" →
/// skip, and the live MCPs silently kept stale env. With a pre-watch
/// baseline, any write after registration is always a diff.
///
/// v0.2.104 L5: one body per [`WATCHED_SETTINGS_FILES`] entry, keyed by the
/// file's path — both read before the single `watch(dir)`.
fn capture_pre_watch_body(
    dir: &Path,
    read_body: impl Fn(&Path) -> String,
    mut watch: impl FnMut(&Path) -> Result<(), String>,
) -> Result<HashMap<PathBuf, String>, String> {
    let bodies: HashMap<PathBuf, String> = WATCHED_SETTINGS_FILES
        .iter()
        .map(|(file, _)| {
            let path = dir.join(file);
            let body = read_body(&path);
            (path, body)
        })
        .collect();
    watch(dir)?;
    Ok(bodies)
}

/// v0.2.102 (W4-F defect A): IO/lock wrapper around [`seed_baselines`] for
/// the dirs `sync_watches` just added to the watch set, keyed on each watched
/// settings FILE (`settings.json` and, v0.2.104 L5, `settings.local.json`)
/// with the body captured BEFORE `watcher.watch(dir)` registered (the
/// pre-watch baseline — see `sync_watches`; absent file → empty body → no
/// seed → that path keeps the fail-open first event), hashes non-strict-JSON
/// bodies through the SAME bridge rule as fire-time, and seeds the cache
/// under its lock. Soft-fail throughout: a bridge error just seeds fewer
/// paths.
async fn seed_new_watch_baselines<R: Runtime>(
    app: &AppHandle<R>,
    state: &WatchState,
    pre_watch_bodies: &HashMap<PathBuf, String>,
) {
    if pre_watch_bodies.is_empty() {
        return;
    }
    let bodies: HashMap<PathBuf, String> = pre_watch_bodies.clone();
    let root = app
        .try_state::<Db>()
        .and_then(|db| crate::services::vco_lib_bridge::resolve_orchestrator_root(&db));
    let jsonc = {
        let bodies = bodies.clone();
        tokio::task::spawn_blocking(move || jsonc_hashes(root.as_deref(), &bodies))
            .await
            .unwrap_or_default()
    };
    let mut cache = state.last_mcp_env_hash.lock().await;
    let seeded = seed_baselines(&bodies, &jsonc, &mut cache);
    if !seeded.is_empty() {
        tracing::debug!(
            "[settings_json_watcher] seeded {} diff-guard baseline(s) for newly watched settings.json (first no-op write after start will NOT SIGHUP)",
            seeded.len()
        );
    }
}

/// `<project>/.claude/` — the parent dir of settings.json. We watch
/// the parent because some editors swap files via rename (which
/// `notify` reports as Create+Remove on the watched parent rather than
/// Modify on the watched file).
fn settings_json_dir_for(project_folder: &str) -> PathBuf {
    Path::new(project_folder).join(".claude")
}

/// True when the event represents a write/touch on a file. We
/// deliberately do NOT match Create/Remove/Rename here — those fire
/// during editor swap-saves and would cause spurious reloads if the
/// editor writes a backup file or a temp file in the same dir.
fn is_modify(event: &Event) -> bool {
    matches!(event.kind, EventKind::Modify(_))
}

/// True when at least one path in the event is `.claude/settings.json`.
/// We're watching the `.claude/` parent dir, so we'll also see events
/// for sibling files (hooks/*.sh, agents/*.md, etc.) — those must NOT
/// trigger an MCP reload.
/// Boolean predicate form of `first_settings_json_path`. Retained for the
/// existing predicate tests; the hot path now uses
/// `first_settings_json_path` (it needs the concrete path for the
/// diff-guard cache key), so this is test-only.
#[cfg(test)]
fn any_path_is_settings_json(paths: &[PathBuf]) -> bool {
    first_settings_json_path(paths).is_some()
}

/// Return the first path in the event that is a `.claude/settings.json`
/// file, cloned. Used by the diff-guard to know WHICH project's
/// settings.json to read + hash at fire-time (the per-project cache is
/// keyed on this path). Returns `None` when no path in the event is the
/// target file (sibling writes → ignored).
///
/// v0.2.104 L5: `.claude/settings.local.json` counts too (see
/// [`WATCHED_SETTINGS_FILES`]).
fn first_settings_json_path(paths: &[PathBuf]) -> Option<PathBuf> {
    paths
        .iter()
        .find(|p| settings_surface_of(p).is_some())
        .cloned()
}

/// Schedule a debounced reload. Records the event's path in the pending
/// set, updates `last_event`, and spawns a task that sleeps
/// `DEBOUNCE_WINDOW` then checks whether more events arrived in the
/// meantime; only the LAST scheduled task actually fires. (The earlier
/// tasks see a newer `last_event` and bail — but their paths stay in the
/// pending set, so the surviving task still evaluates them; F1.)
///
/// This is the lowest-cost debounce pattern that doesn't require a
/// JoinHandle accounting scheme — overlapping tasks are cheap (one
/// sleep + one timestamp compare each).
fn schedule_debounced_reload<R: Runtime + 'static>(
    app: AppHandle<R>,
    state: Arc<WatchState>,
    settings_path: PathBuf,
) {
    let scheduled_at = Instant::now();
    let state_for_task = state.clone();
    tauri::async_runtime::spawn(async move {
        {
            // F1: record the path BEFORE bumping the timestamp so that by
            // the time any task can win the debounce race, every observed
            // path is already in the set the winner will drain.
            let mut pending = state.pending.lock().await;
            pending.insert(settings_path);
        }
        {
            let mut last = state.last_event.lock().await;
            *last = Some(scheduled_at);
        }
        tokio::time::sleep(DEBOUNCE_WINDOW).await;
        // If a newer event arrived during our sleep, that newer event's
        // task will handle the reload (and drain OUR pending path). Bail.
        {
            let last = state_for_task.last_event.lock().await;
            if *last != Some(scheduled_at) {
                return;
            }
        }
        // We're the most-recent-scheduled task and the debounce window
        // elapsed. Drain the pending set, consult the diff-guard per
        // path, then maybe fire the reload.
        fire_reload(app, state_for_task).await;
    });
}

/// v0.2.72 (F1): outcome of evaluating every drained pending path against
/// its per-path diff-guard baseline.
struct DrainDecision {
    /// True when at least ONE drained path's MCP-relevant env moved (or
    /// failed open) — one global SIGHUP covers all of them.
    reload: bool,
    /// Paths whose hash moved / failed open (drove the reload).
    changed: Vec<PathBuf>,
    /// Paths whose MCP-relevant subset was provably unchanged.
    skipped: Vec<PathBuf>,
}

/// v0.2.72 (F1): per-path diff-guard evaluation over the drained pending
/// set. For EVERY drained path: read the current body (via `read_body`,
/// injected so tests don't need the filesystem), compare against that
/// path's cached baseline with `mcp_env_changed`, and refresh the cache
/// entry whenever the current body is parseable (reload or skip alike —
/// same semantics the single-path guard had; an unparseable body leaves
/// the previous baseline untouched so the next readable write compares
/// against it).
///
/// Fail-open per path is preserved: no baseline → changed; unreadable /
/// unparseable body → changed. The decision is the OR across paths — one
/// changed path is enough to reload (the SIGHUP is process-global anyway).
fn evaluate_drained_paths(
    drained: &[PathBuf],
    cache: &mut HashMap<PathBuf, u64>,
    read_body: impl Fn(&Path) -> String,
    jsonc_hash: impl Fn(&Path) -> Option<u64>,
) -> DrainDecision {
    let mut decision = DrainDecision {
        reload: false,
        changed: Vec::new(),
        skipped: Vec::new(),
    };
    for path in drained {
        let body = read_body(path);
        let prev_hash = cache.get(path).copied();
        // Strict JSON is hashed here; a JSONC body by the hash its env
        // object read through the Python JSONC reader gave (v0.2.97).
        let now = hash_mcp_env(&body).or_else(|| jsonc_hash(path));
        let path_changed = hash_moved(prev_hash, now);
        if let Some(now_hash) = now {
            cache.insert(path.clone(), now_hash);
        }
        if path_changed {
            decision.reload = true;
            decision.changed.push(path.clone());
        } else {
            decision.skipped.push(path.clone());
        }
    }
    decision
}

/// v0.2.102 (W4-F defect A): seed diff-guard baselines for the settings.json
/// files of newly watched project dirs, from the body ON DISK at watch time.
///
/// Pre-fix, `last_mcp_env_hash` was born empty and the first event per
/// project after every launcher boot fail-opened into a SIGHUP of every
/// live MCP — including for the launcher's own byte-idempotent env
/// re-projection (`config_projection.apply_project_env`, pinned
/// byte-idempotent by
/// `tests/test_config_projection.py::test_apply_settings_json_idempotent`).
///
/// Semantics (pure core, injected readers for unit tests):
///   * an ALREADY-CACHED path is left untouched (a re-poll that re-sees an
///     existing watch must not clobber a baseline advanced by later events);
///   * a body that is strict JSON is hashed with `hash_mcp_env`;
///   * a body that is not strict JSON is hashed from `jsonc` (the bridge
///     map, same rule as `evaluate_drained_paths`);
///   * a missing/unreadable/unbridgeable body seeds NOTHING — that path
///     keeps the fail-open reload for its first event (DENYLIST discipline:
///     we cannot prove MCP-irrelevance without reading the file).
///
/// Returns the paths actually seeded (for logging / tests).
fn seed_baselines(
    bodies: &HashMap<PathBuf, String>,
    jsonc: &HashMap<PathBuf, u64>,
    cache: &mut HashMap<PathBuf, u64>,
) -> Vec<PathBuf> {
    let mut seeded = Vec::new();
    for (path, body) in bodies {
        if cache.contains_key(path) {
            continue;
        }
        let Some(hash) = hash_mcp_env(body).or_else(|| jsonc.get(path).copied()) else {
            continue;
        };
        cache.insert(path.clone(), hash);
        seeded.push(path.clone());
    }
    seeded
}

/// Invoke the same `reload_mcps_with` core that the Tauri command
/// uses. We DON'T call the Tauri command directly because:
///   * we don't have a `State<Db>` handy outside an `#[command]` fn,
///   * we want the watcher's audit log entry shape to be distinct so
///     forensics can tell auto-reload events apart from manual ones.
///
/// v0.2.72 (C-P8) diff-guard + (F1) per-path evaluation: BEFORE
/// signalling, drain the pending set and, for EVERY drained settings.json
/// path, read the CURRENT file, hash its MCP-relevant env subset, and
/// compare to the cached hash for that path. Skip the SIGHUP only when
/// ALL drained paths are provably unchanged. Fail OPEN per path when
/// there is no baseline or the file is unreadable/unparseable.
///
/// (The v0.2.72 F5 fold-in — firing a guarded reload from MCP-relevant
/// DB-write commands that bypass the settings.json surface — landed as
/// env re-projection at the command layer: see
/// `projects_v2::reproject_env_soft` / `refresh_all_projects_env_with_db`
/// call sites. Those rewrites route back through THIS watcher.)
/// The managed `Db` for an audit write, or `None` when it is absent or is the
/// update-window stand-in (`Db::ensure_live` → `DbStandby`, logged at debug).
fn live_db_for_audit<R: Runtime>(app: &AppHandle<R>) -> Option<tauri::State<'_, Db>> {
    let db = app.try_state::<Db>()?;
    match db.ensure_live() {
        Ok(_) => Some(db),
        Err(standby) => {
            tracing::debug!("[settings_json_watcher] audit skipped: {}", standby);
            None
        }
    }
}

async fn fire_reload<R: Runtime + 'static>(app: AppHandle<R>, state: Arc<WatchState>) {
    // Drain everything that accumulated during the debounce window. Each
    // path is evaluated independently against its own baseline.
    let drained: Vec<PathBuf> = {
        let mut pending = state.pending.lock().await;
        pending.drain().collect()
    };
    if drained.is_empty() {
        // Nothing pending (e.g. a racing task already drained) — no-op.
        return;
    }

    // Read every drained body ONCE; settings.json files are a few KB each and
    // this runs at most once per debounce window. A body that is not strict
    // JSON (JSONC) is hashed from the Python JSONC reader's env object, in
    // ONE bridge spawn for all of them, on a blocking thread.
    let bodies: HashMap<PathBuf, String> = drained
        .iter()
        .map(|p| (p.clone(), std::fs::read_to_string(p).unwrap_or_default()))
        .collect();
    let root = app
        .try_state::<Db>()
        .and_then(|db| crate::services::vco_lib_bridge::resolve_orchestrator_root(&db));
    let jsonc = {
        let bodies = bodies.clone();
        tokio::task::spawn_blocking(move || jsonc_hashes(root.as_deref(), &bodies))
            .await
            .unwrap_or_default()
    };
    let decision = {
        let mut cache = state.last_mcp_env_hash.lock().await;
        evaluate_drained_paths(
            &drained,
            &mut cache,
            |p| bodies.get(p).cloned().unwrap_or_default(),
            |p| jsonc.get(p).copied(),
        )
    };

    if !decision.reload {
        tracing::warn!(
            "[settings_json_watcher] skip auto-reload: MCP-relevant env unchanged for {:?} \
             (idempotent settings.json write(s) — no SIGHUP)",
            decision.skipped
        );
        // Audit the SKIP too, so forensics can see the diff-guard working.
        // v0.2.100 WP-02: only into the live launcher.db — inside the
        // install.py window the audit row would be written to the discarded
        // stand-in (or fail with `no such table`), so it is skipped with a
        // typed reason instead.
        if let Some(db) = live_db_for_audit(&app) {
            let _ = db.audit(
                "settings_json_watcher_auto_reload_skipped",
                None,
                None,
                &serde_json::json!({
                    "settings_paths": decision
                        .skipped
                        .iter()
                        .map(|p| p.display().to_string())
                        .collect::<Vec<_>>(),
                    "reason": "mcp_env_unchanged",
                }),
            );
        }
        return;
    }

    // Run the pgrep/kill on a blocking thread — the system calls are
    // synchronous and short, but routing through `spawn_blocking` keeps
    // the tokio worker pool free for other tasks.
    let report = tokio::task::spawn_blocking(maintenance::reload_mcps_via_shell_for_watcher)
        .await
        .unwrap_or_else(|e| {
            tracing::warn!("[settings_json_watcher] reload task join failed: {}", e);
            maintenance::ReloadReport {
                signaled_count: 0,
                pids: Vec::new(),
                errors: vec![format!("watcher join error: {}", e)],
                posix_only_skipped: false,
            }
        });

    if !report.errors.is_empty() {
        tracing::warn!(
            "[settings_json_watcher] reload completed with errors: {:?}",
            report.errors
        );
    }
    if report.signaled_count > 0 {
        tracing::info!(
            "[settings_json_watcher] auto-reload: signaled {} MCP process(es) [{:?}]",
            report.signaled_count,
            report.pids
        );
    }

    // Audit log via the DB if available (and live — see `live_db_for_audit`).
    // Soft-fail.
    if let Some(db) = live_db_for_audit(&app) {
        let _ = db.audit(
            "settings_json_watcher_auto_reload",
            None,
            None,
            &serde_json::json!({
                "signaled_count": report.signaled_count,
                "pids": report.pids,
                "errors": report.errors,
                // F1: which drained paths' MCP-relevant env actually moved
                // (the reload trigger) — forensics for multi-project bursts.
                "settings_paths_changed": decision
                    .changed
                    .iter()
                    .map(|p| p.display().to_string())
                    .collect::<Vec<_>>(),
            }),
        );
    }
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use notify::event::{CreateKind, DataChange, ModifyKind};

    /// Construct a Modify event with the given paths. Uses the
    /// `Event::new(kind).add_path(p)` builder so we don't depend on
    /// `EventAttributes` visibility, which has varied across notify
    /// versions.
    fn modify_event(paths: Vec<PathBuf>) -> Event {
        let mut e = Event::new(EventKind::Modify(ModifyKind::Data(DataChange::Any)));
        for p in paths {
            e = e.add_path(p);
        }
        e
    }

    fn create_event(paths: Vec<PathBuf>) -> Event {
        let mut e = Event::new(EventKind::Create(CreateKind::File));
        for p in paths {
            e = e.add_path(p);
        }
        e
    }

    #[test]
    fn settings_json_dir_for_appends_claude_dir() {
        let p = settings_json_dir_for("/home/foo/proj");
        assert_eq!(p, PathBuf::from("/home/foo/proj/.claude"));
    }

    #[test]
    fn any_path_is_settings_json_matches_target_file() {
        assert!(any_path_is_settings_json(&[PathBuf::from(
            "/home/foo/proj/.claude/settings.json"
        )]));
    }

    #[test]
    fn any_path_is_settings_json_ignores_siblings() {
        // Sibling files in .claude/ MUST NOT trigger reload — we'd
        // re-spawn MCPs every time a hook script or agent .md was
        // edited otherwise.
        assert!(!any_path_is_settings_json(&[PathBuf::from(
            "/home/foo/proj/.claude/hooks/post-edit.sh"
        )]));
        assert!(!any_path_is_settings_json(&[PathBuf::from(
            "/home/foo/proj/.claude/agents/architect.md"
        )]));
    }

    #[test]
    fn any_path_is_settings_json_handles_empty_paths() {
        assert!(!any_path_is_settings_json(&[]));
    }

    #[test]
    fn is_modify_accepts_modify_events_only() {
        assert!(is_modify(&modify_event(vec![PathBuf::from(
            "/x/.claude/settings.json"
        )])));
        // Create events are NOT modify — editors creating temp files
        // during atomic save should not trigger reload directly.
        assert!(!is_modify(&create_event(vec![PathBuf::from(
            "/x/.claude/settings.json.tmp"
        )])));
    }

    #[test]
    fn first_settings_json_path_returns_the_target() {
        let paths = vec![
            PathBuf::from("/p/.claude/hooks/x.sh"),
            PathBuf::from("/p/.claude/settings.json"),
        ];
        assert_eq!(
            first_settings_json_path(&paths),
            Some(PathBuf::from("/p/.claude/settings.json"))
        );
    }

    #[test]
    fn first_settings_json_path_none_for_siblings_only() {
        let paths = vec![PathBuf::from("/p/.claude/agents/architect.md")];
        assert_eq!(first_settings_json_path(&paths), None);
    }

    /// v0.2.104 L5: the machine-local keys (service URLs/ports among them)
    /// are projected into `settings.local.json`; a write there must reach
    /// the diff-guard, or a port change would never reload the MCPs.
    #[test]
    fn settings_local_json_is_watched_with_its_own_surface() {
        let paths = vec![
            PathBuf::from("/p/.claude/hooks/x.sh"),
            PathBuf::from("/p/.claude/settings.local.json"),
        ];
        assert_eq!(
            first_settings_json_path(&paths),
            Some(PathBuf::from("/p/.claude/settings.local.json"))
        );
        assert_eq!(
            settings_surface_of(Path::new("/p/.claude/settings.local.json")),
            Some("claude_settings_local_json")
        );
        assert_eq!(
            settings_surface_of(Path::new("/p/.claude/settings.json")),
            Some("claude_settings_json")
        );
        assert_eq!(
            settings_surface_of(Path::new("/p/.claude/settings.json.tmp")),
            None
        );
    }

    /// v0.2.104 L5 red-proof: a WEAVIATE_URL change written to
    /// `settings.local.json` reloads; the same file rewritten with the same
    /// relevant env is skipped.
    #[test]
    fn a_port_change_in_settings_local_json_reloads() {
        let path = PathBuf::from("/p/.claude/settings.local.json");
        let before = settings_with_env(&[("WEAVIATE_URL", "http://localhost:8081")], "s");
        let after = settings_with_env(&[("WEAVIATE_URL", "http://localhost:9091")], "s");
        let mut cache: HashMap<PathBuf, u64> = HashMap::new();
        seed_baselines(
            &[(path.clone(), before.clone())].into(),
            &HashMap::new(),
            &mut cache,
        );
        let same =
            evaluate_drained_paths(&[path.clone()], &mut cache, |_| before.clone(), |_| None);
        assert!(!same.reload, "an idempotent rewrite must be skipped");
        let moved = evaluate_drained_paths(&[path], &mut cache, |_| after.clone(), |_| None);
        assert!(
            moved.reload,
            "a port change in settings.local.json must reload the MCPs"
        );
    }

    // ─── v0.2.72 (C-P8) diff-guard decision tests ───────────────────────
    //
    // These exercise the PURE `mcp_env_changed` / `hash_mcp_env` core
    // without a running Tauri app, DB, or file watcher. They are the
    // load-bearing tests for "idempotent settings.json write must NOT
    // SIGHUP the MCP".

    /// A minimal settings.json with an `env` block containing the given
    /// key/value pairs plus a non-MCP setting, so we can flip either
    /// independently.
    fn settings_with_env(pairs: &[(&str, &str)], extra_non_env: &str) -> String {
        let env_body: String = pairs
            .iter()
            .map(|(k, v)| format!("    {:?}: {:?}", k, v))
            .collect::<Vec<_>>()
            .join(",\n");
        format!(
            "{{\n  \"env\": {{\n{}\n  }},\n  \"_note\": {:?}\n}}",
            env_body, extra_non_env
        )
    }

    #[test]
    fn mcp_env_changed_byte_identical_no_reload() {
        // Same MCP env, byte-identical body → the whole fix: no reload.
        let body = settings_with_env(&[("KG_COLLECTION", "MyKG")], "stable");
        let baseline = hash_mcp_env(&body);
        assert!(baseline.is_some());
        assert!(
            !mcp_env_changed(baseline, &body),
            "idempotent settings.json write must not trigger a reload"
        );
    }

    #[test]
    fn mcp_env_changed_relevant_key_changed_reloads() {
        // KG_COLLECTION is MCP-relevant → its change must reload.
        let before = settings_with_env(&[("KG_COLLECTION", "MyKG")], "stable");
        let after = settings_with_env(&[("KG_COLLECTION", "OtherKG")], "stable");
        let baseline = hash_mcp_env(&before);
        assert!(
            mcp_env_changed(baseline, &after),
            "changing an MCP-relevant env key must trigger a reload"
        );
    }

    #[test]
    fn mcp_env_changed_irrelevant_key_changed_no_reload() {
        // Only a NON-MCP key (`_note`, not in MCP_RELEVANT_ENV_KEYS, and
        // not even under `env`) changed → hash of the relevant subset is
        // stable → no reload. This is the false-positive the diff-guard
        // exists to suppress.
        let before = settings_with_env(&[("KG_COLLECTION", "MyKG")], "note-A");
        let after = settings_with_env(&[("KG_COLLECTION", "MyKG")], "note-B");
        let baseline = hash_mcp_env(&before);
        assert!(
            !mcp_env_changed(baseline, &after),
            "changing an MCP-IRRELEVANT setting must not trigger a reload"
        );
    }

    #[test]
    fn mcp_env_changed_irrelevant_env_key_changed_no_reload() {
        // A key that lives under `env` but is NOT MCP-relevant
        // (GITHUB_TOKEN is deliberately excluded) → no reload.
        let before = settings_with_env(
            &[("KG_COLLECTION", "MyKG"), ("GITHUB_TOKEN", "ghp_aaa")],
            "stable",
        );
        let after = settings_with_env(
            &[("KG_COLLECTION", "MyKG"), ("GITHUB_TOKEN", "ghp_bbb")],
            "stable",
        );
        let baseline = hash_mcp_env(&before);
        assert!(
            !mcp_env_changed(baseline, &after),
            "changing an env key outside the MCP-relevant denylist must not reload"
        );
    }

    #[test]
    fn mcp_env_changed_f7_newly_listed_key_reloads() {
        // F-7 (v0.2.75): a hand-edit of a newly-listed key (KG_TIER_FULL —
        // CLAUDE.md advertises exactly this) MUST now trigger a reload.
        // Pre-F-7 the watcher hashed the unchanged subset and skipped it.
        let before = settings_with_env(&[("KG_TIER_FULL", "0.75")], "stable");
        let after = settings_with_env(&[("KG_TIER_FULL", "0.80")], "stable");
        let baseline = hash_mcp_env(&before);
        assert!(
            mcp_env_changed(baseline, &after),
            "editing KG_TIER_FULL (F-7 newly-listed) must trigger a reload"
        );
    }

    #[test]
    fn mcp_env_changed_f7_code_tier_and_siblings_reload() {
        // Spot-check a few more F-7 additions so a future edit that drops
        // one from the list trips here.
        for key in [
            "CODE_TIER_FULL",
            "CODE_SIBLINGS_RANK_1",
            "CODE_TRUNC_CHARS",
            "KG_HYBRID_ALPHA",
            "EMBEDDING_SOURCE",
            "OLLAMA_BASE_URL",
        ] {
            let before = settings_with_env(&[(key, "1")], "stable");
            let after = settings_with_env(&[(key, "2")], "stable");
            let baseline = hash_mcp_env(&before);
            assert!(
                mcp_env_changed(baseline, &after),
                "editing {key} (F-7 newly-listed) must trigger a reload"
            );
        }
    }

    #[test]
    fn mcp_env_changed_no_baseline_fails_open() {
        // First-ever event for a path (cache miss) → fail-open reload.
        let body = settings_with_env(&[("KG_COLLECTION", "MyKG")], "stable");
        assert!(
            mcp_env_changed(None, &body),
            "no baseline must fail OPEN (reload + seed the cache)"
        );
    }

    #[test]
    fn mcp_env_changed_unparseable_current_fails_open() {
        // A truncated / mid-write / corrupted settings.json → fail-open.
        assert!(
            mcp_env_changed(Some(12345), "not-valid-json{{{"),
            "unparseable current settings.json must fail OPEN (reload)"
        );
    }

    #[test]
    fn hash_mcp_env_is_key_order_independent() {
        // The SAME relevant pairs in a different JSON key order must hash
        // equal — robust to writer/re-serialiser ordering differences.
        let a = "{\n  \"env\": {\n    \"KG_COLLECTION\": \"K\",\n    \"WEAVIATE_URL\": \"http://x\"\n  }\n}";
        let b = "{\n  \"env\": {\n    \"WEAVIATE_URL\": \"http://x\",\n    \"KG_COLLECTION\": \"K\"\n  }\n}";
        assert_eq!(hash_mcp_env(a), hash_mcp_env(b));
        assert!(hash_mcp_env(a).is_some());
    }

    #[test]
    fn hash_mcp_env_missing_env_block_is_stable() {
        // No `env` object at all → stable empty-selection hash; two such
        // writes compare equal (no reload).
        let a = "{ \"hooks\": {} }";
        let b = "{ \"hooks\": { \"Stop\": [] } }";
        assert_eq!(hash_mcp_env(a), hash_mcp_env(b));
        assert!(!mcp_env_changed(hash_mcp_env(a), b));
    }

    /// v0.2.97: a JSONC settings.json (comment + trailing comma — Claude Code
    /// accepts both) is hashed from the env object the Python JSONC reader
    /// returns, through the REAL bridge. RED before: `hash_mcp_env` returned
    /// None for it, so every write — idempotent re-projections included —
    /// failed open into a SIGHUP.
    #[test]
    fn a_jsonc_settings_json_is_hashed_through_the_bridge_and_skips_idempotent_writes() {
        let tmp = tempfile::tempdir().expect("tmp");
        let path = tmp.path().join(".claude").join("settings.json");
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let jsonc = "// team settings\n{\n  \"env\": { \"KG_COLLECTION\": \"MyKG\", },\n}\n";
        std::fs::write(&path, jsonc).unwrap();
        assert_eq!(hash_mcp_env(jsonc), None, "not strict JSON");

        let bodies: HashMap<PathBuf, String> = [(path.clone(), jsonc.to_string())].into();
        let hashes = jsonc_hashes(None, &bodies);
        let strict = settings_with_env(&[("KG_COLLECTION", "MyKG")], "x");
        assert_eq!(
            hashes.get(&path).copied(),
            hash_mcp_env(&strict),
            "the JSONC body hashes exactly like the same env written as strict JSON"
        );

        // Idempotent re-write of the JSONC file → no reload.
        let mut cache: HashMap<PathBuf, u64> = HashMap::new();
        cache.insert(path.clone(), hashes[&path]);
        let decision = evaluate_drained_paths(
            &[path.clone()],
            &mut cache,
            |_| jsonc.to_string(),
            |p| hashes.get(p).copied(),
        );
        assert!(
            !decision.reload,
            "an idempotent JSONC write must not SIGHUP"
        );

        // A real change in the JSONC file → reload.
        let changed = jsonc.replace("MyKG", "OtherKG");
        std::fs::write(&path, &changed).unwrap();
        let bodies: HashMap<PathBuf, String> = [(path.clone(), changed.clone())].into();
        let hashes2 = jsonc_hashes(None, &bodies);
        let decision = evaluate_drained_paths(
            &[path.clone()],
            &mut cache,
            |_| changed.clone(),
            |p| hashes2.get(p).copied(),
        );
        assert!(
            decision.reload,
            "a changed MCP-relevant key in a JSONC file must reload"
        );
    }

    /// Leave-alone twin: a body that is neither JSON nor JSONC is absent from
    /// the bridge map, so it keeps failing OPEN (reload) — and strict JSON is
    /// never sent to the bridge at all.
    #[test]
    fn an_unreadable_body_still_fails_open_and_strict_json_skips_the_bridge() {
        let tmp = tempfile::tempdir().expect("tmp");
        let bad = tmp.path().join("a").join(".claude").join("settings.json");
        std::fs::create_dir_all(bad.parent().unwrap()).unwrap();
        std::fs::write(&bad, "{ broken").unwrap();
        let strict_path = tmp.path().join("b").join(".claude").join("settings.json");
        let strict = settings_with_env(&[("KG_COLLECTION", "MyKG")], "x");
        let bodies: HashMap<PathBuf, String> = [
            (bad.clone(), "{ broken".to_string()),
            (strict_path.clone(), strict.clone()),
        ]
        .into();
        let hashes = jsonc_hashes(None, &bodies);
        assert!(
            hashes.get(&bad).is_none(),
            "unreadable → no hash → fail open"
        );
        assert!(
            hashes.get(&strict_path).is_none(),
            "strict JSON is hashed in Rust, not sent"
        );
        let mut cache: HashMap<PathBuf, u64> = HashMap::new();
        cache.insert(bad.clone(), 42);
        let decision = evaluate_drained_paths(
            &[bad.clone()],
            &mut cache,
            |_| "{ broken".into(),
            |p| hashes.get(p).copied(),
        );
        assert!(decision.reload);
        assert_eq!(
            cache.get(&bad),
            Some(&42),
            "an unreadable body keeps the old baseline"
        );
    }

    #[test]
    fn hash_mcp_env_unparseable_is_none() {
        assert_eq!(hash_mcp_env("garbage{{"), None);
        assert_eq!(hash_mcp_env(""), None);
    }

    // ─── v0.2.72 (F1) per-path drain evaluation tests ────────────────────
    //
    // These pin the multi-project-burst fix: when
    // `refresh_all_projects_env_with_db` rewrites N projects' settings.json
    // inside one debounce window, the surviving debounce task must evaluate
    // EVERY pending path — not just the last-written one — and reload when
    // ANY of them changed.

    /// Build an in-memory "filesystem" for `evaluate_drained_paths`: a
    /// path → body map served through the injected reader closure. Unknown
    /// paths read as empty (→ unparseable → fail-open), matching the real
    /// `read_to_string(..).unwrap_or_default()` behaviour.
    fn body_reader(bodies: Vec<(PathBuf, String)>) -> impl Fn(&Path) -> String {
        move |p: &Path| {
            bodies
                .iter()
                .find(|(path, _)| path == p)
                .map(|(_, b)| b.clone())
                .unwrap_or_default()
        }
    }

    /// (a) Two paths pending; the debounce WINNER (last-written file) is
    /// unchanged but the LOSER changed → the reload must still fire. This
    /// is the exact multi-project-burst defect: pre-F1 only the winner was
    /// evaluated and the loser's real change was silently dropped.
    #[test]
    fn drained_paths_winner_unchanged_loser_changed_reloads() {
        let winner = PathBuf::from("/proj-winner/.claude/settings.json");
        let loser = PathBuf::from("/proj-loser/.claude/settings.json");

        let winner_body = settings_with_env(&[("KG_COLLECTION", "WinnerKG")], "s");
        let loser_before = settings_with_env(&[("KG_COLLECTION", "LoserKG")], "s");
        let loser_after = settings_with_env(&[("KG_COLLECTION", "LoserKG_v2")], "s");

        let mut cache = HashMap::new();
        cache.insert(winner.clone(), hash_mcp_env(&winner_body).unwrap());
        cache.insert(loser.clone(), hash_mcp_env(&loser_before).unwrap());

        // Drain order puts the winner LAST (the last-writer-wins slot) so
        // this would have been the only file evaluated pre-F1.
        let drained = vec![loser.clone(), winner.clone()];
        let decision = evaluate_drained_paths(
            &drained,
            &mut cache,
            body_reader(vec![
                (winner.clone(), winner_body),
                (loser.clone(), loser_after),
            ]),
            |_| None,
        );

        assert!(
            decision.reload,
            "a changed loser path must fire the reload even when the \
             debounce winner is unchanged"
        );
        assert_eq!(decision.changed, vec![loser]);
        assert_eq!(decision.skipped, vec![winner]);
    }

    /// (b) Two paths pending, BOTH provably unchanged → skip (the whole
    /// point of the diff-guard survives the per-path generalisation).
    #[test]
    fn drained_paths_all_unchanged_skips() {
        let a = PathBuf::from("/proj-a/.claude/settings.json");
        let b = PathBuf::from("/proj-b/.claude/settings.json");
        let body_a = settings_with_env(&[("KG_COLLECTION", "A_KG")], "s");
        let body_b = settings_with_env(&[("KG_COLLECTION", "B_KG")], "s");

        let mut cache = HashMap::new();
        cache.insert(a.clone(), hash_mcp_env(&body_a).unwrap());
        cache.insert(b.clone(), hash_mcp_env(&body_b).unwrap());

        let decision = evaluate_drained_paths(
            &[a.clone(), b.clone()],
            &mut cache,
            body_reader(vec![(a, body_a), (b, body_b)]),
            |_| None,
        );

        assert!(
            !decision.reload,
            "idempotent rewrites of every pending path must not SIGHUP"
        );
        assert_eq!(decision.changed.len(), 0);
        assert_eq!(decision.skipped.len(), 2);
    }

    /// (c) EVERY drained path's cache entry is refreshed after the
    /// decision — changed, unchanged, and first-seen paths alike — so the
    /// next window compares against fresh baselines. An unreadable path
    /// keeps its previous baseline (no entry clobbering with garbage).
    #[test]
    fn drained_paths_all_caches_updated_after_decision() {
        let changed = PathBuf::from("/proj-c/.claude/settings.json");
        let unchanged = PathBuf::from("/proj-u/.claude/settings.json");
        let first_seen = PathBuf::from("/proj-f/.claude/settings.json");
        let unreadable = PathBuf::from("/proj-x/.claude/settings.json");

        let changed_before = settings_with_env(&[("KG_COLLECTION", "C1")], "s");
        let changed_after = settings_with_env(&[("KG_COLLECTION", "C2")], "s");
        let unchanged_body = settings_with_env(&[("KG_COLLECTION", "U")], "s");
        let first_seen_body = settings_with_env(&[("KG_COLLECTION", "F")], "s");

        let mut cache = HashMap::new();
        cache.insert(changed.clone(), hash_mcp_env(&changed_before).unwrap());
        cache.insert(unchanged.clone(), hash_mcp_env(&unchanged_body).unwrap());
        let unreadable_baseline = 0xDEAD_BEEFu64;
        cache.insert(unreadable.clone(), unreadable_baseline);

        let decision = evaluate_drained_paths(
            &[
                changed.clone(),
                unchanged.clone(),
                first_seen.clone(),
                unreadable.clone(),
            ],
            &mut cache,
            // `unreadable` is missing from the map → reads as "" →
            // unparseable → fail-open + baseline preserved.
            body_reader(vec![
                (changed.clone(), changed_after.clone()),
                (unchanged.clone(), unchanged_body.clone()),
                (first_seen.clone(), first_seen_body.clone()),
            ]),
            |_| None,
        );

        assert!(decision.reload, "changed + first-seen paths fail open");
        assert_eq!(
            cache.get(&changed).copied(),
            hash_mcp_env(&changed_after),
            "changed path's baseline must move to the new body"
        );
        assert_eq!(
            cache.get(&unchanged).copied(),
            hash_mcp_env(&unchanged_body),
            "unchanged path's baseline must be refreshed (same value)"
        );
        assert_eq!(
            cache.get(&first_seen).copied(),
            hash_mcp_env(&first_seen_body),
            "first-seen path must be seeded after failing open"
        );
        assert_eq!(
            cache.get(&unreadable).copied(),
            Some(unreadable_baseline),
            "unreadable path must keep its previous baseline untouched"
        );
        // Fail-open members are in `changed`.
        assert!(decision.changed.contains(&first_seen));
        assert!(decision.changed.contains(&unreadable));
    }

    /// Empty drain → no reload, nothing recorded. (fire_reload treats this
    /// as a no-op — a racing task already drained the set.)
    #[test]
    fn drained_paths_empty_is_noop() {
        let mut cache = HashMap::new();
        let decision = evaluate_drained_paths(&[], &mut cache, body_reader(vec![]), |_| None);
        assert!(!decision.reload);
        assert!(decision.changed.is_empty());
        assert!(decision.skipped.is_empty());
    }

    // ─── v0.2.72 (F5) diff-guard cache pruning on project removal ────────

    /// When a project's watch dir is removed (`sync_watches` removal arm),
    /// its settings.json entry must vanish from BOTH the diff-guard cache
    /// and the pending set, while other projects' entries survive.
    #[tokio::test]
    async fn prune_removed_dirs_drops_cache_and_pending_entries() {
        let state = WatchState::new();
        let gone_dir = PathBuf::from("/gone-proj/.claude");
        let kept_dir = PathBuf::from("/kept-proj/.claude");
        let gone_settings = gone_dir.join("settings.json");
        let gone_local = gone_dir.join("settings.local.json");
        let kept_settings = kept_dir.join("settings.json");

        state.last_mcp_env_hash.lock().await.extend([
            (gone_settings.clone(), 1u64),
            (gone_local.clone(), 3u64),
            (kept_settings.clone(), 2u64),
        ]);
        state.pending.lock().await.extend([
            gone_settings.clone(),
            gone_local.clone(),
            kept_settings.clone(),
        ]);

        state.prune_removed_dirs(&[gone_dir]).await;

        let cache = state.last_mcp_env_hash.lock().await;
        assert!(
            !cache.contains_key(&gone_settings) && !cache.contains_key(&gone_local),
            "removed project's cache entries (both settings files) must be pruned"
        );
        assert!(
            cache.contains_key(&kept_settings),
            "surviving project's cache entry must be untouched"
        );
        drop(cache);
        let pending = state.pending.lock().await;
        assert!(
            !pending.contains(&gone_settings) && !pending.contains(&gone_local),
            "removed project's pending events must be pruned"
        );
        assert!(
            pending.contains(&kept_settings),
            "surviving project's pending event must be untouched"
        );
    }

    /// Pruning an empty removal list is a no-op (fast path — no lock churn
    /// assertions possible, but at least it must not panic or clear state).
    #[tokio::test]
    async fn prune_removed_dirs_empty_list_noop() {
        let state = WatchState::new();
        let p = PathBuf::from("/p/.claude/settings.json");
        state.last_mcp_env_hash.lock().await.insert(p.clone(), 7u64);
        state.prune_removed_dirs(&[]).await;
        assert_eq!(
            state.last_mcp_env_hash.lock().await.get(&p).copied(),
            Some(7u64)
        );
    }

    // ─── v0.2.102 (W4-F defect A) baseline seeding at watch time ─────────
    //
    // These pin the fix for the boot-time fail-open: pre-fix,
    // `last_mcp_env_hash` was born empty, so the FIRST settings.json
    // event per project after every launcher boot (typically the
    // launcher's own env re-projection) SIGHUPped every live MCP even
    // when MCP-relevant env did not move. Post-fix, `sync_watches` seeds
    // a baseline per newly watched settings.json, so that first no-op
    // write is DIFFED and skipped.

    /// LEAVE-ALONE (the defect itself): watcher starts (seeds the baseline
    /// from the on-disk body), then the first event is a byte-idempotent
    /// re-projection write → must NOT reload. Pre-fix the empty cache
    /// fail-opened this exact sequence into a SIGHUP.
    #[test]
    fn seeded_first_noop_write_after_watcher_start_does_not_reload() {
        let path = PathBuf::from("/proj/.claude/settings.json");
        let body = settings_with_env(&[("KG_COLLECTION", "MyKG")], "stable");

        // Watcher start: seed the baseline from the body on disk.
        let mut cache: HashMap<PathBuf, u64> = HashMap::new();
        let seeded = seed_baselines(
            &[(path.clone(), body.clone())].into(),
            &HashMap::new(),
            &mut cache,
        );
        assert_eq!(seeded, vec![path.clone()], "the new watch must be seeded");
        assert!(
            cache.contains_key(&path),
            "baseline must exist before any event"
        );

        // First event after start: the same MCP-relevant env re-written.
        let decision =
            evaluate_drained_paths(&[path.clone()], &mut cache, |_| body.clone(), |_| None);
        assert!(
            !decision.reload,
            "the first no-op settings.json write after watcher start must NOT SIGHUP"
        );
    }

    /// ACT: a REAL MCP-relevant env change after the seeded baseline →
    /// still reloads (seeding must not over-suppress).
    #[test]
    fn seeded_real_env_change_after_watcher_start_reloads() {
        let path = PathBuf::from("/proj/.claude/settings.json");
        let at_start = settings_with_env(&[("KG_COLLECTION", "MyKG")], "s");
        let changed = settings_with_env(&[("KG_COLLECTION", "OtherKG")], "s");

        let mut cache: HashMap<PathBuf, u64> = HashMap::new();
        seed_baselines(
            &[(path.clone(), at_start.clone())].into(),
            &HashMap::new(),
            &mut cache,
        );

        let decision =
            evaluate_drained_paths(&[path.clone()], &mut cache, |_| changed.clone(), |_| None);
        assert!(
            decision.reload,
            "a real MCP-relevant env change after start must still reload"
        );
    }

    /// A newly watched project whose settings.json is JSONC gets seeded too
    /// (through the same bridge-hash rule fire-time uses), not left to
    /// fail-open on its first event.
    #[test]
    fn newly_watched_jsonc_project_is_seeded_through_the_bridge_hash() {
        let path = PathBuf::from("/proj/.claude/settings.json");
        let jsonc = "// team settings\n{\n  \"env\": { \"KG_COLLECTION\": \"MyKG\", },\n}\n";
        assert_eq!(hash_mcp_env(jsonc), None, "fixture is not strict JSON");
        let strict = settings_with_env(&[("KG_COLLECTION", "MyKG")], "x");
        let bridge: HashMap<PathBuf, u64> = [(path.clone(), hash_mcp_env(&strict).unwrap())].into();

        let mut cache: HashMap<PathBuf, u64> = HashMap::new();
        let seeded = seed_baselines(
            &[(path.clone(), jsonc.to_string())].into(),
            &bridge,
            &mut cache,
        );
        assert_eq!(seeded, vec![path.clone()], "the JSONC watch must be seeded");

        // Idempotent JSONC rewrite → skipped, exactly like strict JSON.
        let decision = evaluate_drained_paths(
            &[path.clone()],
            &mut cache,
            |_| jsonc.to_string(),
            |p| bridge.get(p).copied(),
        );
        assert!(
            !decision.reload,
            "an idempotent JSONC write must not SIGHUP"
        );
    }

    /// Leave-alone for the cache itself: re-seeding a path that already has
    /// a baseline (a 30 s re-poll that re-sees an existing watch, or a
    /// project re-added at the same path before prune) must NOT clobber the
    /// advanced baseline — only genuinely cache-missing paths are seeded.
    #[test]
    fn seeding_skips_already_cached_paths() {
        let path = PathBuf::from("/proj/.claude/settings.json");
        let at_start = settings_with_env(&[("KG_COLLECTION", "MyKG")], "s");
        let advanced = settings_with_env(&[("KG_COLLECTION", "NewerKG")], "s");

        let mut cache: HashMap<PathBuf, u64> = HashMap::new();
        seed_baselines(
            &[(path.clone(), at_start.clone())].into(),
            &HashMap::new(),
            &mut cache,
        );
        // A later event advanced the baseline to `advanced`.
        let _ = evaluate_drained_paths(&[path.clone()], &mut cache, |_| advanced.clone(), |_| None);
        assert_eq!(cache.get(&path).copied(), hash_mcp_env(&advanced));

        // Re-seed pass offers the STALE body again → cache must not regress.
        let seeded = seed_baselines(
            &[(path.clone(), at_start)].into(),
            &HashMap::new(),
            &mut cache,
        );
        assert!(
            seeded.is_empty(),
            "an already-cached path must not be re-seeded"
        );
        assert_eq!(
            cache.get(&path).copied(),
            hash_mcp_env(&advanced),
            "the advanced baseline must survive a re-seed pass"
        );
    }

    /// Residual fail-open, by design (DENYLIST discipline): a settings.json
    /// that is absent / unreadable at watch time seeds NO baseline, so its
    /// first event still fails OPEN — we cannot prove MCP-irrelevance
    /// without reading the file.
    #[test]
    fn seeding_absent_settings_json_keeps_fail_open_first_event() {
        let path = PathBuf::from("/fresh-proj/.claude/settings.json");

        let mut cache: HashMap<PathBuf, u64> = HashMap::new();
        // Absent file → read_to_string fails → empty body → no strict-JSON
        // hash, nothing in the bridge map → no seed.
        let seeded = seed_baselines(
            &[(path.clone(), String::new())].into(),
            &HashMap::new(),
            &mut cache,
        );
        assert!(seeded.is_empty());
        assert!(!cache.contains_key(&path));

        let first_body = settings_with_env(&[("KG_COLLECTION", "MyKG")], "s");
        let decision = evaluate_drained_paths(
            &[path.clone()],
            &mut cache,
            |_| first_body.clone(),
            |_| None,
        );
        assert!(
            decision.reload,
            "an unseedable file must keep the fail-open first event"
        );
    }

    // ─── v0.2.102 (W4-F review F1): pre-watch baseline capture ───────────
    //
    // The seeding race the review found: `sync_watches` registered the
    // watch FIRST and read the body inside the seeding step. A real
    // MCP-relevant write landing in between was folded INTO the baseline
    // (the seed cached the post-write hash) and its drained event skipped —
    // silent stale env. The fix captures the body BEFORE `watch()`, per
    // dir; these tests pin the ordering and both diff directions.

    /// The ordering itself + the non-benign direction: capture → write →
    /// event ⇒ signal. The injected readers record their invocation order,
    /// the captured (pre-watch) body is seeded, and the event drains the
    /// POST-write body → the write must be a diff → reload fires.
    #[test]
    fn pre_watch_capture_reads_before_watch_and_a_post_write_event_fires() {
        use std::cell::RefCell;

        let dir = Path::new("/proj/.claude");
        let at_start = settings_with_env(&[("KG_COLLECTION", "MyKG")], "s");
        let after_write = settings_with_env(&[("KG_COLLECTION", "OtherKG")], "s");

        let calls: RefCell<Vec<&'static str>> = RefCell::new(Vec::new());
        let read_body = |p: &Path| {
            calls.borrow_mut().push("read");
            if p == dir.join("settings.json") {
                at_start.clone()
            } else {
                assert_eq!(p, dir.join("settings.local.json"));
                String::new() // no per-machine file yet
            }
        };
        let watch = |d: &Path| {
            assert_eq!(d, dir);
            calls.borrow_mut().push("watch");
            Ok(()) // registration succeeds; the write lands right after it
        };
        let captured = capture_pre_watch_body(dir, read_body, watch).expect("watch must succeed");
        assert_eq!(
            *calls.borrow(),
            vec!["read", "read", "watch"],
            "both baseline bodies MUST be captured BEFORE the watch is registered"
        );

        // Seeding uses the PRE-watch body; the drained event reads the
        // POST-write body → changed → the SIGHUP fires (never a skip).
        let path = dir.join("settings.json");
        let mut cache: HashMap<PathBuf, u64> = HashMap::new();
        seed_baselines(&captured, &HashMap::new(), &mut cache);
        assert!(cache.contains_key(&path), "the pre-watch body must seed");
        let decision = evaluate_drained_paths(
            &[path.clone()],
            &mut cache,
            |_| after_write.clone(),
            |_| None,
        );
        assert!(
            decision.reload,
            "a real MCP-env write between watch() and the seed must reload, not skip"
        );
    }

    /// The benign direction: a NO-OP (byte-idempotent) write landing in the
    /// same window is still skipped — the pre-watch capture must not turn
    /// into a needless-reload fail-open.
    #[test]
    fn pre_watch_capture_still_skips_a_noop_write_in_the_window() {
        use std::cell::RefCell;

        let dir = Path::new("/proj/.claude");
        let body = settings_with_env(&[("KG_COLLECTION", "MyKG")], "s");

        let calls: RefCell<Vec<&'static str>> = RefCell::new(Vec::new());
        let read_body = |p: &Path| {
            calls.borrow_mut().push("read");
            assert!(settings_surface_of(p).is_some() && p.parent() == Some(dir));
            body.clone()
        };
        let watch = |d: &Path| {
            calls.borrow_mut().push("watch");
            assert_eq!(d, dir);
            Ok(())
        };
        let captured = capture_pre_watch_body(dir, read_body, watch).expect("watch must succeed");
        assert_eq!(*calls.borrow(), vec!["read", "read", "watch"]);

        let path = dir.join("settings.json");
        let mut cache: HashMap<PathBuf, u64> = HashMap::new();
        seed_baselines(&captured, &HashMap::new(), &mut cache);
        // The idempotent re-projection writes the SAME MCP-relevant env.
        let decision = evaluate_drained_paths(&[path], &mut cache, |_| body.clone(), |_| None);
        assert!(
            !decision.reload,
            "a no-op write in the window must still be skipped (no needless SIGHUP)"
        );
    }

    // ─── v0.2.102 (L6 / OD-6): the install-boundary refresh gate ─────────
    //
    // The watcher must not arm (create ANY watch, hence see ANY event)
    // until the boundary refresh has finished writing. These pin the gate
    // core; the run_loop itself is entered only after it, so "first event
    // is after the refresh's writes" holds structurally — no watch exists
    // to observe the refresh's writes.

    /// ACT: a refresh that resolves LATE holds the gate closed until its
    /// writes are done — the gate task is still pending while the refresh
    /// is mid-write, and completes only after the refresh signals.
    #[tokio::test]
    async fn refresh_gate_late_refresh_holds_arming_until_its_writes_land() {
        let (tx, rx) = tokio::sync::oneshot::channel::<()>();
        let gate_task = tokio::spawn(async move {
            let started = Instant::now();
            let outcome = await_refresh_gate(Some(rx), Duration::from_secs(30)).await;
            (outcome, started.elapsed())
        });

        // The boundary refresh is still writing settings.json files —
        // arming must NOT have happened yet.
        tokio::time::sleep(Duration::from_millis(60)).await;
        assert!(
            !gate_task.is_finished(),
            "the watcher must not arm while the boundary refresh is still writing",
        );

        // The refresh finishes its writes and completes the gate.
        let _ = tx.send(());
        let (outcome, waited) = gate_task.await.expect("gate task joins");
        assert_eq!(
            outcome,
            RefreshGateOutcome::RefreshCompleted,
            "a completed boundary refresh releases the gate",
        );
        assert!(
            waited >= Duration::from_millis(60),
            "the gate must have waited for the late refresh (waited {waited:?})",
        );
    }

    /// LEAVE-ALONE (the ordinary boot): no boundary refresh in flight —
    /// the gate arms immediately, with no wait at all.
    #[tokio::test]
    async fn refresh_gate_absent_arms_immediately() {
        let started = Instant::now();
        let outcome = await_refresh_gate(None, Duration::from_secs(30)).await;
        assert_eq!(outcome, RefreshGateOutcome::NoRefresh);
        assert!(
            started.elapsed() < Duration::from_secs(5),
            "a no-refresh boot must not wait",
        );
    }

    /// Bounded wait: a refresh that never resolves must not leave the
    /// install without a settings.json watcher forever — the gate expires
    /// into arm-anyway (the caller logs the WARNING).
    #[tokio::test]
    async fn refresh_gate_times_out_and_arms_anyway() {
        let (_tx, rx) = tokio::sync::oneshot::channel::<()>(); // held, never sends
        let outcome = await_refresh_gate(Some(rx), Duration::from_millis(80)).await;
        assert_eq!(
            outcome,
            RefreshGateOutcome::TimedOut(Duration::from_millis(80)),
            "an unresolved refresh expires into arm-anyway",
        );
    }

    /// A DROPPED sender counts as completion: the refresh is synchronous
    /// today and every path out of it (early return included) drops the
    /// sender — the watcher must never wait out the bound for a refresh
    /// that already ended.
    #[tokio::test]
    async fn refresh_gate_dropped_sender_counts_as_completion() {
        let (tx, rx) = tokio::sync::oneshot::channel::<()>();
        drop(tx);
        let outcome = await_refresh_gate(Some(rx), Duration::from_secs(30)).await;
        assert_eq!(outcome, RefreshGateOutcome::RefreshCompleted);
    }

    /// The env knob: positive seconds win; absent / malformed / zero /
    /// fractional fall back to the generous default.
    #[test]
    fn refresh_gate_wait_parsing() {
        assert_eq!(refresh_gate_wait_from(Some("7")), Duration::from_secs(7));
        assert_eq!(
            refresh_gate_wait_from(Some(" 7 ")),
            Duration::from_secs(7),
            "surrounding whitespace is tolerated",
        );
        for raw in [
            None,
            Some(""),
            Some("abc"),
            Some("0"),
            Some("-1"),
            Some("1.5"),
        ] {
            assert_eq!(
                refresh_gate_wait_from(raw),
                DEFAULT_REFRESH_GATE_WAIT,
                "{raw:?} must fall back to the generous default",
            );
        }
        assert_eq!(
            DEFAULT_REFRESH_GATE_WAIT,
            Duration::from_secs(30 * 60),
            "the default must stay generous (N serial projections at a 300 s cap each)",
        );
    }
}
