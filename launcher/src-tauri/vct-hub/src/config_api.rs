//! Hub route exposing the per-project config resolver:
//! `GET /api/v1/projects/{id}/config`.
//!
//! This is the central piece of the v0.2.21 "hook-token-audit" fix.
//! Every hook / MCP / CLI script eventually calls this endpoint to
//! learn its project's KG collection, codegraph prefix, embeddings,
//! access matrix, etc. — replacing the brittle env-var thread that
//! the audit (`docs/HOOK_TOKEN_AUDIT_2026-05-20.md`) flagged as the
//! source of the "Found 0 results" symptoms.
//!
//! ─── Design doc ──────────────────────────────────────────────────
//!
//! The authoritative contract for this handler lives in
//! `.claude/context/plans/v0.2.21-resolver-design.md` (§1). The
//! companion sibling for SECRETS is `modules_api::project_env` —
//! same auth, same discovery, same fallback discipline. The two
//! endpoints share `LauncherDbHandle` state and a router layer; the
//! resolver clients in templates/scripts/ treat them as a matched
//! pair.
//!
//! ─── Five SQL reads, not one JOIN ────────────────────────────────
//!
//! Per the design phase gap-find: the access-matrix tables and
//! KG/codegraph bindings are 1-to-N per project (a project has
//! multiple binding rows — primary + shared + archive — and
//! multiple access rows). Expressing the full payload as a single
//! JOIN would either explode into a cartesian product or require
//! GROUP_CONCAT trickery that loses type fidelity. Five tightly-
//! scoped reads is the spec, executed sequentially under the same
//! short-lived SQLite mutex. Each read is sub-millisecond on
//! localhost; the whole assembly is well under the 30 s budget.
//!
//! ─── Access-matrix discipline ────────────────────────────────────
//!
//! `kg_access_list` reflects ONLY rows where
//! `kg_collection_access.access_level IN ('read','write')`. Rows
//! with `access_level='none'` are filtered. The project's own
//! primary collection is added implicitly even if no matrix row
//! exists (a project always has full access to itself).
//!
//! Symmetric rule for `codegraph_access_list`: reflects only
//! `codegraph_access` rows where the grantor granted `read` to this
//! project (and the project's own NAME is added implicitly). The list
//! carries grantor display NAMES (not slugs) — GAP-CG-1 fix
//! (2026-07-14): the code-graph analyzer writes each project's Code*
//! classes under `canonical_class_prefix(NAME)` and stamps the
//! `project` property = NAME, so the MCP/CLI consumer must rebuild each
//! peer's prefix + filter from the NAME. Emitting slugs diverged on
//! both derived values → silent zero peer rows. (The diagrams resolver
//! this used to mirror was removed in v0.2.102 with the dropped
//! diagrams integrations — same writer/reader-parity reason applied.)
//!
//! ─── 503 vs 500 ──────────────────────────────────────────────────
//!
//! When a project row exists but has no primary KG binding (the
//! launcher-startup backfill hasn't run, or failed), the response
//! would be useless — the caller would have to know to ignore an
//! empty `kg_collection`. Instead the handler returns
//! `503 service_misconfigured` so resolver clients can route to a
//! loud-warning path that surfaces the fixable state to the user.
//! This is distinct from `500 internal_error` (unexpected DB
//! failure, not user-fixable).

use std::path::{Path as StdPath, PathBuf};

use axum::{
    extract::{Path, Query, State},
    http::StatusCode,
    response::IntoResponse,
    routing::get,
    Json, Router,
};
use serde::{Deserialize, Serialize};

use rusqlite::params;
use vct_launcher_core::db::Db;

use super::modules_api::LauncherDbHandle;
use super::retrieval_tuning_io::{read_tuning, RetrievalTuning};

// ─── Defaults shared with the launcher / docker-compose stack ────
//
// The Weaviate / Ollama / code-embed URLs and Weaviate's gRPC port are
// surfaced in the resolver response so a fresh project that hasn't been
// further customised still resolves to a working endpoint set; they come from
// the ONE machine resolver (`vct_launcher_core::services::service_endpoints`):
// the launcher.db `service_endpoints` row, else the compiled default
// (v0.2.97). The hub reads NO endpoint env var — not `WEAVIATE_URL`, not
// `GRPC_PORT` / `VCT_GRPC_PORT`: it is a machine-scoped process that a
// project's hook may have spawned with that project's projected env.

// ─── Resolver protocol version (v0.2.22 Item #2) ─────────────────
//
// The schema_version field on `ProjectConfigResponse` is a
// forward-compat anchor: a future hub release that adds a new
// REQUIRED field (one that old clients can't gracefully default)
// bumps this constant; clients log a one-line stderr warning when
// they see a version higher than they know about so the user has
// a diagnostic for "I upgraded the launcher but my hooks behave
// oddly". Adding OPTIONAL fields (defaultable client-side) does
// NOT bump the version — that's been the contract from v0.2.21
// onward (retrieval_tuning was an additive field at version 1).
//
// MUST stay in lock-step with `RESOLVER_PROTOCOL_VERSION` in
// `vco_lib/project_config.py`. When bumping here, bump there in the
// same commit.
const RESOLVER_PROTOCOL_VERSION: u8 = 1;

/// Default helper for `#[serde(default = ...)]` on
/// `ProjectConfigResponse::schema_version`. Returns the current
/// protocol version. `#[allow(dead_code)]` because the struct
/// derives `Serialize` only today (no Deserialize call path);
/// the helper is wired through the serde attribute and would
/// become live the moment a future codepath needs to round-trip
/// a response back into the struct (cross-launcher integration
/// tests, replay tooling, etc.). Kept for that forward-compat
/// hook — same rationale as `schema_version` itself.
#[allow(dead_code)]
fn default_schema_version() -> u8 {
    RESOLVER_PROTOCOL_VERSION
}

/// v0.2.49 Stream B — serde `default = ...` helper for additive boolean
/// fields whose safe missing-row default is `true` (e.g. the per-
/// project module enable toggle). Mirrors `default_schema_version`'s
/// forward-compat rationale: the response struct is Serialize-only in
/// production, but this helper keeps the Deserialize-friendly fallback
/// available for tests / cross-launcher integration code.
#[allow(dead_code)]
fn default_true_bool() -> bool {
    true
}

// ─── v0.2.71 T-B-emb: active-embedding cascade (B1 bridge) ────────

/// Resolve ACTIVE_EMBEDDING — ONE global profile for every project
/// (v0.2.102 W6-J; owner ruling 2026-10-11). The resolution lives in
/// `vct_launcher_core::active_embedding` (v0.2.106: moved there from a copy
/// here, shared with the launcher and the RL scoring default).
///
/// The per-project `module_settings/orchestrator-core/active_embedding` row
/// and its `active_embedding_source` marker (the removed Settings-tab picker)
/// are RETIRED: left in launcher.db, never read here.
fn resolve_active_embedding_for_hub(db: &Db) -> String {
    vct_launcher_core::active_embedding::resolve_active_embedding(db)
}

// ─── Router ──────────────────────────────────────────────────────

pub fn router() -> Router<LauncherDbHandle> {
    Router::new().route("/projects/{project_id}/config", get(project_config))
}

// ─── Error envelope (shared shape with modules_api) ──────────────

// v0.2.54 Track J: error_response moved to the shared
// `crate::http_error` module (was four byte-identical copies).
use crate::http_error::error_response;

fn db_error_response(context: &str, raw: String) -> axum::response::Response {
    // The response body deliberately omits `raw` (it can carry SQL / path
    // detail); the log line is where the cause lives, so it must survive.
    tracing::error!(context = %context, error = %raw, "[vct-hub] db operation failed");
    error_response(
        StatusCode::INTERNAL_SERVER_ERROR,
        "internal_error",
        format!("{} failed", context),
    )
}

// ─── Request / response shapes ───────────────────────────────────

#[derive(Debug, Deserialize, Default)]
struct ProjectConfigQuery {
    /// Single-field filter. When set, the response is the
    /// single-field envelope `{<field>: <value>}`. Empty / whitespace
    /// values yield 400; unknown field names yield 404.
    key: Option<String>,
}

#[derive(Debug, Serialize)]
struct EmbeddingModels {
    text: String,
    code: String,
}

#[derive(Debug, Serialize)]
struct ProjectConfigResponse {
    /// Resolver protocol version (v0.2.22 Item #2). Starts at 1.
    /// Clients that see a value higher than their compiled-in
    /// `RESOLVER_PROTOCOL_VERSION` emit a one-line stderr warning;
    /// they still parse the response (additive fields default
    /// client-side). The Python/bash/ps1 clients all treat
    /// unknown top-level fields as ignorable so future hubs that
    /// add fields under the SAME version stay wire-compatible.
    ///
    /// The `#[serde(default = ...)]` attribute is a no-op on the
    /// current Serialize-only struct but stays in place so that if
    /// a future codepath ever needs to Deserialize a response (e.g.
    /// cross-launcher round-trip in an integration test), the
    /// missing-field case lands on the compiled default rather
    /// than failing to parse. The helper returns
    /// `RESOLVER_PROTOCOL_VERSION` so the default tracks bumps.
    #[serde(default = "default_schema_version")]
    schema_version: u8,
    project_id: String,
    project_path: String,
    project_slug: String,
    project_display_name: String,
    /// Alias for `project_slug` — emitted because the legacy
    /// `code-graph-query --project ...` callers (and several hooks
    /// that grep their env) expect this exact field name. Same value
    /// as `project_slug`; eases migration. See design doc §1.3.
    ///
    /// ⚠️ DO NOT use this as the Weaviate write-target prefix. The
    /// slug is sanitised independently by the analyzer's
    /// `_sanitize_collection_prefix`, producing a prefix that may
    /// DIVERGE from the launcher's `project_codegraph_bindings.collection_prefix`
    /// (e.g. slug `orchestrator-root` → `Orchestrator_root`, but the
    /// binding row says `VibeCodedOrchestrator`). v0.2.23 split: use
    /// `code_graph_collection_prefix` for the write target, keep
    /// `code_graph_project` for codegraph-access matrix joins where
    /// the slug is the actual key. See knowledge/concepts/
    /// multi-codebase-code-graph-detection.md for the v0.2.22→v0.2.23
    /// post-rename codegraph reconciliation story.
    code_graph_project: String,
    /// Canonical Weaviate write-target prefix sourced from
    /// `project_codegraph_bindings.collection_prefix`. This is the
    /// single source of truth for hooks + the analyzer. Falls back to
    /// the slug-sanitised version when no binding row exists (i.e.
    /// before the project has been analysed for the first time).
    code_graph_collection_prefix: String,
    kg_collection: String,
    shared_kg_collection: String,
    development_collection: String,
    /// Per-project Weaviate diagrams collection (Phase 1.5 — Diagrams
    /// Integration, fix/a1-indexing-pipeline 2026-05-25). Derived from
    /// `kg_collection` by swapping the `_KnowledgeGraph` suffix for
    /// `_Diagrams`. Falls back to `<slug-sanitized>_Diagrams` when the
    /// primary KG binding's collection name doesn't end with
    /// `_KnowledgeGraph` (a non-default rename pattern).
    ///
    /// v0.2.102 (diagrams dropped): the field STAYS for recognition —
    /// the Python migration/rename/orphan paths read it (via
    /// `vco_lib.project_config.ProjectConfig`) to keep identifying a
    /// user's existing `<Project>_Diagrams` collection. Its runtime
    /// consumers (the weaviate-kg diagrams fan-out, the diagram
    /// indexer) were deleted in the same change.
    ///
    /// Additive field — pre-fix Python clients see an unknown field and
    /// ignore it (the Python ProjectConfig parser back-fills with an
    /// empty string when missing, mirroring the existing `shared_kg_collection`
    /// / `development_collection` empty-string-on-missing pattern).
    diagrams_collection: String,
    active_embedding: String,
    embedding_models: EmbeddingModels,
    kg_access_list: Vec<String>,
    codegraph_access_list: Vec<String>,
    // v0.2.102 (diagrams dropped, owner ruling 2026-10-07): the
    // `diagrams_access_list` field was removed — its only consumer (the
    // weaviate-kg diagrams fan-out) was deleted in the same change and
    // `VCT_DIAGRAMS_ACCESS_LIST` is no longer projected. The
    // `diagram_access` TABLE stays (user data); nothing reads it now.
    weaviate_url: String,
    /// v0.2.111 P7: the local model server's URL (the machine row) under its
    /// runtime-neutral name. Additive — `schema_version` is unchanged.
    local_models_url: String,
    /// The same value under the pre-v0.2.111 name, kept: clients and module
    /// code already on disk read it.
    ollama_url: String,
    /// v0.2.97: the code-embedding service URL (the machine row). Additive —
    /// `schema_version` is unchanged; clients that predate it ignore it.
    code_embed_url: String,
    grpc_port: u16,
    shared_kg_write_disabled: bool,
    /// v0.2.46 Decision B — per-project READ gate for the shared KG.
    /// Symmetric mirror of ``shared_kg_write_disabled`` above. When
    /// ``true``, the MCP's ``_kg_collections_to_search`` drops
    /// ``SHARED_KG_COLLECTION`` from the hybrid_search /
    /// semantic_graph_search fan-out so this project stops searching
    /// the shared corpus. Read was unconditional pre-v0.2.46
    /// (asymmetric-by-default); v0.2.46 lets users opt OUT explicitly
    /// while keeping default ON.
    ///
    /// Additive field — pre-v0.2.46 Python clients see an unknown
    /// field and ignore it; the parser back-fills with ``false`` for
    /// pre-v0.2.46 hubs paired with v0.2.46+ clients. ``schema_version``
    /// stays at 1 because the field is defaultable client-side.
    shared_kg_read_disabled: bool,
    /// v0.2.71 T-B-flags — per-project "write embeddings to ALL named-vector
    /// slots" flag. Source: `module_settings(project_id, "orchestrator-core",
    /// "dual_embedding_write_all_slots")`. Default `false` (opt-in).
    ///
    /// Before T-B-flags this was an env-only toggle the DB knew nothing
    /// about (set by hand in `.claude/env`); T-B-flags makes the DB the
    /// truth that POPULATES the env. The Python projection
    /// (`config_projection.py`) stamps this into `.claude/settings.json env`
    /// as `DUAL_EMBEDDING_WRITE_ALL_SLOTS`; the consumer
    /// `vco_lib/embedding_service.py::_dual_embedding_write_all_slots`
    /// reads that env verbatim (its read path is unchanged).
    ///
    /// Additive field — pre-T-B-flags Python clients see an unknown field
    /// and ignore it; the parser back-fills with `false` for older hubs.
    /// `schema_version` stays at 1 because the field is defaultable
    /// client-side.
    #[serde(default)]
    dual_embedding_write_all_slots: bool,
    /// v0.2.71 T-B-flags — per-project "also log RL events under the
    /// secondary embedding slot" flag. Source: `module_settings(project_id,
    /// "vct-rl-reranker", "dual_rl_log_enabled")`. Default `false` (opt-in).
    ///
    /// Dependency: dual-logs ⟹ dual-write. The setter in
    /// `commands/rl_settings.rs` force-enables
    /// `dual_embedding_write_all_slots` when this is turned on, so the
    /// resolver never observes the incoherent (log=true, write=false) pair.
    ///
    /// Projected to `.claude/settings.json env` as `DUAL_RL_LOG_ENABLED` by
    /// `config_projection.py`. Closes T-C's `TODO(T-B-flags)` in
    /// `claude_mcp_servers/weaviate_mcp/server.py::_resolve_dual_rl_log_enabled`,
    /// which reads `DUAL_RL_LOG_ENABLED` from the env this projection now
    /// populates.
    ///
    /// Additive field — same back-fill/`schema_version` rationale as
    /// `dual_embedding_write_all_slots` above.
    #[serde(default)]
    dual_rl_log_enabled: bool,
    /// v0.2.88 (DEFECT 5) — per-project "also write embeddings into a secondary
    /// arctic slot" flag. Source: `module_settings(project_id,
    /// "orchestrator-core", "dual_embedding_arctic_secondary")`. Default `false`
    /// (opt-in). Independent of the other two dual flags (no cascade).
    ///
    /// Projected to `.claude/settings.json env` as
    /// `DUAL_EMBEDDING_ARCTIC_SECONDARY` by `config_projection.py`; consumed by
    /// `vco_lib/embedding_service.py::_resolve_dual_embedding_arctic_secondary`.
    /// Before this cycle it was env-only (the DB knew nothing about it); it now
    /// shares the same canonical DB→projection→env channel as its two siblings.
    ///
    /// Additive field — same back-fill/`schema_version` rationale as above.
    #[serde(default)]
    dual_embedding_arctic_secondary: bool,
    /// v0.2.40 R2 — RL Reranker per-project flags exposed for the
    /// in-container reader. Until v0.2.40 these three booleans were
    /// SETTER-only: the GUI checkboxes wrote them into
    /// ``module_settings`` (module_id = ``"vct-rl-reranker"``) but the
    /// RL container had no readback path, so flipping them produced no
    /// runtime effect. Exposing them through the resolver closes the
    /// loop — the container fetches the project's config on refresh
    /// and respects these three values. Per multi-Opus pre-push review
    /// (item 3, ``00-synthesis.md``).
    ///
    /// Semantics (mirror the docstrings on the setter commands in
    /// ``launcher/src-tauri/src/commands/rl_settings.rs``):
    ///
    /// * ``rl_use_global`` — "read-only global mode". When ``true``,
    ///   online training events from this project DO NOT update its
    ///   local model.
    /// * ``rl_online_training_disabled`` — freezes the local model AND
    ///   marks new events as log-only. Independent of
    ///   ``rl_use_global``.
    /// * ``rl_global_training_source_flag`` — opts this project's data
    ///   INTO the global model's retraining corpus.
    ///
    /// Default (missing row): ``false`` for all three. Matches the
    /// canonical default in :func:`get_bool_flag` (``rl_settings.rs``
    /// line 101: ``unwrap_or(false)``) — the GUI ships its checkboxes
    /// pre-unchecked, so an absent row must read back the same way the
    /// setters would write it on a fresh first-toggle.
    ///
    /// Additive field — pre-v0.2.40 Python clients see unknown fields
    /// and ignore them (the parser back-fills with ``false`` for
    /// pre-v0.2.40 hubs paired with v0.2.40+ clients). ``schema_version``
    /// stays at 1 because the field is defaultable client-side.
    rl_use_global: bool,
    rl_online_training_disabled: bool,
    rl_global_training_source_flag: bool,
    /// v0.2.49 Stream B — per-project enable toggle for the RL Reranker.
    /// The RL Reranker is a global-scope module (one install on the
    /// host, visible across every project); this flag is the per-project
    /// gate that decides whether the MCP client should issue rerank
    /// requests. Source: the shipped RL scoring lock first
    /// (`vco_lib/rl_scoring_lock.toml`: `false` while locked, v0.2.100), then
    /// `module_settings(project_id, "vct-rl-reranker", "enabled_for_project")`
    /// → host-wide row → the RL reranker's system default (`false`), via
    /// `Db::rl_scoring_enabled_for_project`.
    ///
    /// Consumer: `claude_mcp_servers/rl_client/search_pipeline.py::
    /// _resolve_rl_enabled` reads this through
    /// `ProjectConfig.rl_reranker_enabled_for_project` (after checking the
    /// same lock table itself, so a hub-down MCP is locked too) and skips
    /// the rerank when `false` — the search returns base cosine order.
    /// Event collection (the MCP's `POST /api/v1/rl/events` into
    /// `rl_events`) never reads this field, so it cannot drop training
    /// events.
    ///
    /// Additive field — pre-v0.2.49 Python clients see an unknown field
    /// and ignore it; the parser back-fills with `true` (the safe
    /// default) for pre-v0.2.49 hubs paired with v0.2.49+ clients.
    /// `schema_version` stays at 1 because the field is defaultable
    /// client-side.
    #[serde(default = "default_true_bool")]
    rl_reranker_enabled_for_project: bool,
    /// v0.2.89 (BUG 4 §5.4) — phantom-name warnings. Populated when the
    /// per-request schema snapshot (the SAME cached probe the casing
    /// rebinds above use — zero extra roundtrips) POSITIVELY shows that a
    /// served collection name does not exist on Weaviate: `kg_collection`,
    /// `development_collection`, `shared_kg_collection` (v0.2.92 W12), and
    /// (when a codegraph binding row exists)
    /// `<code_graph_collection_prefix>_CodeModule`.
    ///
    /// v0.2.92 W12 — the shared-KG leg was MISSING in v0.2.89, which is why
    /// a project bound to an absent shared class degraded silently: the
    /// fan-out matched nothing and every component still reported success.
    /// See `probe_collections` for why the "fresh install" exemption that
    /// justified the omission did not hold.
    ///
    /// NEVER populated on probe failure: `weaviate_schema_probe::class_exists`
    /// returns `None` when the snapshot came from a failed `/v1/schema`
    /// fetch (probe failure ≠ absence), and `None` never warns.
    ///
    /// Degrade-with-warning, never mutate: the served VALUES are unchanged —
    /// the hub is read-only over launcher.db state (bindings_writer.rs
    /// contract); this field only tells the caller the name it is about to
    /// use has no backing class yet.
    ///
    /// Additive + `skip_serializing_if`: the field is ABSENT from the JSON
    /// when empty, so pre-v0.2.89 clients (and the three bundled resolver
    /// clients, which pick known fields only) see byte-identical payloads on
    /// healthy installs. Consequence: `?key=warnings` yields 404
    /// `field_not_found` when there are no warnings — acceptable for an
    /// advisory field no bundled client fetches by key.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    warnings: Vec<String>,
    /// v0.2.92 W12 — per-leg probe OUTCOME for all four served collection
    /// names, `warnings`' missing counterpart.
    ///
    /// `warnings` can only report bad news. With Weaviate down it is empty —
    /// byte-identical to a fully-healthy install — so a client could not tell
    /// "all four classes exist" from "I could not check any of them", and the
    /// honest `None`-never-warns rule (probe failure ≠ absence) is exactly
    /// what produced that ambiguity. This field carries the four states
    /// uniformly: `present` | `absent` | `unchecked` | `not_configured`.
    ///
    /// Relationship to `warnings`, guaranteed by construction (both are built
    /// in ONE pass in `probe_collections`): a leg warns if and only if its
    /// state is `absent`. So `warnings` stays the human-readable channel with
    /// remediation hints, and this is the machine-readable one.
    ///
    /// ALWAYS serialized — deliberately no `skip_serializing_if`. A field that
    /// vanishes when everything is fine would reintroduce the ambiguity it
    /// exists to remove. Additive: the Python resolver picks known keys, the
    /// bash/ps1 resolvers extract one field at a time, and no launcher
    /// frontend code reads `/config` at all — an unknown extra field is inert
    /// for every bundled consumer, so `schema_version` stays 1.
    probe_state: CollectionProbeState,
    /// v0.2.31 — absolute path to Claude Code's per-workspace session-
    /// transcript directory (``~/.claude/projects/<slug>/``). The
    /// launcher computes this once from ``projects.folder_path`` using
    /// :func:`claude_session_dir_for` (canonical slug rule). Consumers
    /// that need to find Claude's session-jsonl files for a workspace
    /// (e.g. the RL citation-monitor in ``claude_mcp_servers/
    /// weaviate_mcp/server.py``) read this field rather than re-
    /// implementing the slug rule inline.
    ///
    /// The directory may not exist on disk yet for a fresh workspace
    /// that hasn't been opened in Claude Code — consumers must check
    /// ``Path::exists`` themselves. Additive field — pre-v0.2.31
    /// clients see an unknown field and ignore it. See
    /// ``knowledge/concepts/launcher-as-router.md`` for the broader
    /// "launcher-is-source-of-truth" pattern.
    claude_session_dir: String,
    /// v0.2.22 Item #13 — global retrieval thresholds. Sourced from
    /// `<vct_root_dir>/retrieval-tuning.toml` (written by the launcher
    /// GUI's Retrieval Tuning panel). The nested object keeps the
    /// top-level surface flat-friendly for the existing `?key=` filter
    /// (callers needing the whole block use `?key=retrieval_tuning`).
    /// The `schema_version` of the parent envelope stays 1 — these
    /// fields are additive (new readers see them; old readers ignore
    /// them).
    retrieval_tuning: RetrievalTuning,
    /// v0.2.47 — extra read-only paths that contribute to this project's
    /// codegraph collection. Sourced from
    /// `project_codegraph_extra_paths` (only `enabled=1` rows). The Stop
    /// hook's extras refresh (`vco_lib.codegraph_extras_refresh`) reads it
    /// through the Python resolver to re-index a folder whose HEAD moved,
    /// and the edit-routing hooks cache it for the end-of-turn reminder —
    /// so neither talks to SQLite directly. The launcher GUI
    /// Identity tab "Extra codegraph paths" panel reads + mutates the
    /// underlying rows via the Tauri commands in
    /// `commands::project_codegraph_extras`.
    ///
    /// Additive field — pre-v0.2.47 Python/bash/ps1 clients see an
    /// unknown field and ignore it (the parser back-fills with an
    /// empty vector when missing, mirroring the established `diagrams_collection`
    /// / `shared_kg_read_disabled` empty-default-on-missing pattern).
    /// `schema_version` stays at 1 because the field is defaultable
    /// client-side.
    #[serde(default)]
    code_graph_extra_paths: Vec<CodeGraphExtraPath>,
    /// V52-AA (v0.2.52) — per-project RL Reranker container port.
    ///
    /// Sourced from `module_ports(project_id, "vct-rl-reranker", port)`
    /// (canonical SoT since migration 017 / v0.2.26). Returned as
    /// `Some(port)` when the supervisor has allocated a port for this
    /// project, `None` when no row exists (RL not installed for this
    /// project, OR allocator hasn't run yet).
    ///
    /// Closes the V52-AA env-propagation gap: pre-V52-AA the
    /// `RL_SERVER_PORT` env var was the ONLY channel for the MCP
    /// subprocess to learn the container port. The launcher writes the
    /// allocated port to `module_ports` but never propagates it to
    /// `.claude/settings.json env` or `.claude/env` (intentional — the
    /// value varies per-project and the global allowlist would force
    /// the wrong precedence per the H.1 design contract above). The
    /// canonical channel for per-project values is the hub-resolved
    /// `ProjectConfig`, so the MCP's `_get_rl_client` now falls back
    /// here when env is unset.
    ///
    /// Consumer:
    /// `claude_mcp_servers/weaviate_mcp/server.py::_get_rl_client` reads
    /// this field via `ProjectConfig.rl_server_port` and, when set,
    /// constructs the `RLClient` with `base_url=http://127.0.0.1:<port>`
    /// — overriding the env-only `_resolve_base_url()` default. Env vars
    /// (`RL_SERVER_URL` / `RL_SERVER_PORT`) still take precedence when
    /// set, preserving the existing override path for tests + dev users.
    ///
    /// Additive field — pre-V52-AA Python clients see an unknown field
    /// and ignore it; the parser back-fills with `None` for pre-V52-AA
    /// hubs paired with V52-AA+ clients. `schema_version` stays at 1
    /// because the field is defaultable client-side.
    #[serde(default)]
    rl_server_port: Option<u16>,
    /// v0.2.102 W5-A (M3) — what THIS project declared its own
    /// (`project_infra_declarations`, migration 049; written by the launcher's
    /// Identity tab). Same lists `config_projection` projects into the
    /// project env as `VCT_EXTERNAL_COLLECTIONS` / `VCT_UNMANAGED_CONTAINERS` /
    /// `VCT_SSRF_EXTRA_LOCAL_PORTS`; served here so the three resolver clients
    /// (bash / ps1 / python) read them without SQLite. Additive and
    /// defaultable client-side (empty list on a pre-v0.2.102 hub) — no
    /// `schema_version` bump. A DB read failure degrades to empty lists with
    /// a warning (an enrichment, like `code_graph_extra_paths`); the
    /// machine-wide "do not touch" decisions never read this route.
    #[serde(default)]
    external_collections: Vec<String>,
    #[serde(default)]
    unmanaged_containers: Vec<String>,
    #[serde(default)]
    ssrf_extra_local_ports: Vec<u16>,
    /// v0.2.105 — extra code folders the owner POSITIVELY took out of this
    /// project's code graph (`Db::list_gone_codegraph_extras`: disabled rows
    /// plus removed rows with their `codegraph_extra_path_removed` audit
    /// entry). `None` (JSON `null`) when the DB read failed — the same
    /// failure that empties `code_graph_extra_paths` above — so a client can
    /// tell "nothing was removed" from "the hub could not say". The
    /// removed-extras purge (`vco_lib.codegraph_source_purge`) deletes rows
    /// only for a listed path and never on `null`. Additive: an older client
    /// ignores it; an older hub omits it, which the Python parser reads as
    /// unknown.
    code_graph_extra_paths_gone: Option<Vec<String>>,
    /// v0.2.105 fix round — the folders this project POSITIVELY moved AWAY
    /// from (`Db::list_moved_from_codegraph_sources`: the `src` of every
    /// move whose commit landed, minus the live `folder_path`).
    ///
    /// Every code-graph row carries `project_source` = the absolute root it
    /// was walked from, and that root is mixed into the row's UUID, so after
    /// a move the old root's rows are a second, stale copy of the same files
    /// that nothing rewrites and `--prune-stale` may not judge. Consumer:
    /// `vco_lib.codegraph_source_purge` removes them — but only once a
    /// whole-repo walk of the destination has completed, so a graph is never emptied by the
    /// move itself. `None` (JSON `null`) when the DB read failed, exactly
    /// like `code_graph_extra_paths_gone`: the client then purges nothing.
    /// Additive; an older hub omits it and the Python parser reads unknown.
    code_graph_moved_from_sources: Option<Vec<String>>,
    /// v0.2.105 (#512A) — the commit the project's PRIMARY code-graph root
    /// was last analyzed at (`project_codegraph_bindings.
    /// last_analyzed_commit`), or `null` when the project was never analyzed
    /// (no binding row, or a seeded binding that still carries NULL).
    ///
    /// Consumer: `vco_lib.codegraph_head_catchup`, spawned detached by the
    /// Stop hook (`templates/hooks/stop-codegraph-drain.{sh,ps1}`). It
    /// compares this with the main checkout's HEAD and indexes the
    /// `git diff --name-only <recorded>..HEAD` files — the code that arrives
    /// through a commit, a merge or a pull — since v0.2.107 the only way code
    /// reaches the graph (field report 2026-10-29: a graph six days / 1,070
    /// commits behind). The new baseline is recorded through
    /// `POST /projects/{id}/codegraph/analyzed` (advance-only).
    ///
    /// Additive — pre-v0.2.105 clients ignore it and the Python parser
    /// back-fills `None` for a pre-v0.2.105 hub. `schema_version` stays 1.
    #[serde(default)]
    code_graph_last_analyzed_commit: Option<String>,
    /// v0.2.105 fix round — `true` iff a `project_codegraph_bindings` row
    /// exists for this project AND its `enabled` flag is on. The prefix
    /// fallback above makes `code_graph_collection_prefix` non-empty even
    /// for an UNBOUND project, so the HEAD-diff catch-up reads THIS field
    /// to decide whether it may run at all: `false` → skip, never create
    /// collections for an unbound project and never walk a disabled one.
    /// Additive; a pre-fix hub omits it and the Python parser back-fills
    /// `false` (the catch-up stays inert until the hub binary catches up).
    #[serde(default)]
    code_graph_bound: bool,
}

/// One enabled extra codegraph path for the resolver response.
///
/// Mirrors the relevant subset of `vct_launcher_core::db::codegraph_extras::CodegraphExtraPathRow`:
/// `path` for prefix matching, `enabled` (always `true` in resolver responses
/// — disabled rows are filtered out before serialisation), and
/// `last_indexed_commit` for clients that want to drive incremental
/// analyzer invocations with `--since-commit`. Other columns
/// (`project_id`, `label`, `added_at`, `last_indexed_at`) are launcher-GUI
/// concerns, not resolver concerns — kept out of the wire envelope to
/// limit the per-request payload size.
#[derive(Debug, Serialize)]
struct CodeGraphExtraPath {
    /// Absolute, canonicalised, cross-platform forward-slash form.
    /// Hooks substring-match the edited-file path against this prefix.
    path: String,
    /// Always `true` in resolver responses (disabled rows are filtered
    /// before populating the field). Kept on the wire so clients have a
    /// single shape regardless of source — and so a future read-side
    /// filter relaxation (e.g. "show disabled in the GUI fallback list")
    /// is a one-line change in the populator without a schema bump.
    enabled: bool,
    /// Git SHA at the most recent analyze, when known. `None` for
    /// non-git paths or paths that have not yet been analyzed. Resolver
    /// clients pass this through to `code-graph-analyze --since-commit
    /// <sha>` for incremental runs.
    last_indexed_commit: Option<String>,
}

/// Step 12 of the `/config` resolver: the ENABLED extras (`code_graph_extra_paths`)
/// and the positively-gone ones (`code_graph_extra_paths_gone`).
///
/// Enabled rows only in the first list — disabled rows are kept in the DB for
/// history + label preservation but the resolver hides them so hooks / Python
/// clients don't try to match against paths the user has paused. Service
/// degradation (v0.2.47): a failed DB read logs and serves the list EMPTY
/// rather than failing the resolver, since the extras are an enrichment of the
/// core response. v0.2.105: an empty list produced that way is NOT the same
/// as "no extras" — so the gone list is `None` whenever EITHER read failed,
/// and the removed-extras purge, which only acts on positive knowledge, does
/// nothing (the 2026-10-29 incident class: an emptied list must never read as
/// "every extra was removed").
fn extras_and_gone(db: &Db, project_id: &str) -> (Vec<CodeGraphExtraPath>, Option<Vec<String>>) {
    let enabled = match db.list_enabled_codegraph_extras(project_id) {
        Ok(rows) => Some(
            rows.into_iter()
                .map(|r| CodeGraphExtraPath {
                    path: r.path,
                    enabled: r.enabled,
                    last_indexed_commit: r.last_indexed_commit,
                })
                .collect::<Vec<_>>(),
        ),
        Err(e) => {
            tracing::warn!(
                project_id = %project_id,
                error = %e,
                "[vct-hub config_api] list_enabled_codegraph_extras failed; \
                 returning empty (gone list: unknown)",
            );
            None
        }
    };
    let gone = match db.list_gone_codegraph_extras(project_id) {
        Ok(v) => Some(v),
        Err(e) => {
            tracing::warn!(
                project_id = %project_id,
                error = %e,
                "[vct-hub config_api] list_gone_codegraph_extras failed; \
                 serving the gone list as unknown",
            );
            None
        }
    };
    match enabled {
        Some(list) => (list, gone),
        None => (Vec::new(), None),
    }
}

// ─── Handler ─────────────────────────────────────────────────────

async fn project_config(
    State(h): State<LauncherDbHandle>,
    Path(project_id): Path<String>,
    Query(q): Query<ProjectConfigQuery>,
) -> impl IntoResponse {
    // Pre-flight: ?key=<empty> is rejected BEFORE we hit the DB so
    // a malformed client doesn't get charged a SQLite mutex round
    // for a request that was always going to 400.
    if let Some(want) = q.key.as_deref() {
        if want.trim().is_empty() {
            return error_response(
                StatusCode::BAD_REQUEST,
                "invalid_request",
                "query parameter `key` must be non-empty",
            );
        }
    }

    // 1. Identity row. Accept either a UUID or a slug as path-arg;
    // resolver clients (Step 16) pass through whatever the consumer
    // gave them and don't always know which form they have. Try
    // ID-lookup first (the common case from a /projects/by-path round-
    // trip), fall back to slug if absent. Per plan §"Acceptance
    // criterion" property (1), the launcher-root project is reachable
    // via the well-known slug `orchestrator-root` even on a fresh
    // install where the caller has no UUID yet — that's also why the
    // slug fallback exists here rather than as a separate endpoint.
    let project = match h.0.get_project(&project_id) {
        Ok(Some(p)) => p,
        Ok(None) => match h.0.get_project_by_slug(&project_id) {
            Ok(Some(p)) => p,
            Ok(None) => {
                return error_response(
                    StatusCode::NOT_FOUND,
                    "project_not_found",
                    format!("project {} not found (tried both id and slug)", project_id),
                );
            }
            Err(e) => return db_error_response("get project by slug (config)", e),
        },
        Err(e) => return db_error_response("get project (config)", e),
    };

    // 2. KG bindings (multi-row: primary + shared + archive).
    let kg_bindings = match h.0.list_project_kg_bindings(&project.id) {
        Ok(v) => v,
        Err(e) => return db_error_response("list kg bindings", e),
    };

    // 3. Codegraph binding (single row or none).
    let cg_binding = match h.0.get_project_codegraph_binding(&project.id) {
        Ok(v) => v,
        Err(e) => return db_error_response("get codegraph binding", e),
    };

    // 4. KG access matrix.
    let kg_access_rows = match h.0.kg_list_access(&project.id) {
        Ok(v) => v,
        Err(e) => return db_error_response("list kg access", e),
    };

    // 5. Codegraph access matrix (grantee = this project) joined to
    // grantor NAME (GAP-CG-1 fix, 2026-07-14 — was slug). We could
    // compose this from existing helpers (`codegraph_list_grants_to` +
    // per-row `get_project`), but a single JOIN keeps the read set
    // small and avoids N+1 round-trips through the SQLite mutex. The
    // JOIN is defined inline rather than in vct-launcher-core/db/
    // access.rs because this is the only caller — moving it would add
    // API surface without a second consumer to justify the move. If a
    // second caller appears in v0.2.22+, promote it then.
    let cg_access_names = match list_codegraph_grantor_names_for_grantee(&h.0, &project.id) {
        Ok(v) => v,
        Err(e) => return db_error_response("list codegraph access", e),
    };

    // 5b. (v0.2.102: the diagrams access-matrix resolution that used to
    // run here was removed with the dropped diagrams integrations — see
    // the struct-field note above. The `diagram_access` table stays.)

    // 6. active_embedding — ONE global profile for every project (v0.2.102
    //    W6-J): the SAME resolution as the launcher populate + the Python
    //    `config_projection.py` writer (a hub read and a GUI write can never
    //    disagree). The retired per-project pick is not read.
    let active_embedding = resolve_active_embedding_for_hub(&h.0);

    // 7. shared_kg_write_disabled (module_settings → orchestrator-core).
    // Default false — match the access-matrix audit's "asymmetric
    // shared-KG access" model where reads are always allowed but
    // writes can be locally gated.
    // v0.2.80: module id + setting keys come from the SHARED module
    // `module_settings_keys` — the 2026-07-14 split-brain (writer used
    // "__project__", readers "orchestrator-core", toggle silently
    // ineffective) is prevented by every surface importing ONE constant.
    let shared_kg_write_disabled =
        h.0.get_setting(
            &project.id,
            vct_launcher_core::db::module_settings_keys::ORCHESTRATOR_CORE_MODULE_ID,
            vct_launcher_core::db::module_settings_keys::SETTING_KEY_SHARED_KG_WRITE_DISABLED,
        )
        .ok()
        .flatten()
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    // 7a. shared_kg_read_disabled (v0.2.46 Decision B — module_settings
    // → orchestrator-core). Symmetric mirror of the write gate above.
    // Default false (reads allowed). Pre-v0.2.46 the read path was
    // unconditional, so no historical rows exist under any prior key —
    // migration 040 canonicalizes any legacy "__project__" rows.
    let shared_kg_read_disabled =
        h.0.get_setting(
            &project.id,
            vct_launcher_core::db::module_settings_keys::ORCHESTRATOR_CORE_MODULE_ID,
            vct_launcher_core::db::module_settings_keys::SETTING_KEY_SHARED_KG_READ_DISABLED,
        )
        .ok()
        .flatten()
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    // 7a-bis. T-B-flags dual-write + dual-log + arctic-secondary flags
    // (v0.2.71 / v0.2.88 — module_settings).
    //
    // v0.2.91 WP-L (plan decision #22): these three flags gained an
    // INSTALL-WIDE default tier in `app_state`, so the old
    // `get_setting(...).as_bool().unwrap_or(false)` shape is no longer
    // correct — it collapses "no per-project row" into `false` and would
    // make the hub disagree with the GUI the moment a host-wide default is
    // on. The cascade (explicit row wins in BOTH directions → host-wide
    // default → false, then the log⟹write clamp on the RESOLVED values)
    // lives in ONE place, `vct_launcher_core::db::settings::resolve_dual_flags`,
    // which this resolver calls directly (same crate — a shared function,
    // not a mirror).
    //
    // The Python env projection
    // (`vco_lib/config_projection.py::_resolve_dual_flags_cascade`) IS a
    // mirror of that function and must stay byte-identical to it; the lock
    // is `tests/test_dual_flags_cascade_parity_v0291.py`.
    //
    // Note the clamp is re-derived here rather than trusted from the setter:
    // a host-wide log default meeting an explicit per-project write=false is
    // a cross-tier incoherence no single-tier setter can prevent.
    let dual_flags = h.0.resolve_dual_flags(&project.id);
    let dual_embedding_write_all_slots = dual_flags.write_all_slots.effective;
    let dual_rl_log_enabled = dual_flags.rl_log.effective;
    let dual_embedding_arctic_secondary = dual_flags.arctic_secondary.effective;

    // 7b. RL Reranker per-project flags (v0.2.40 R2 — module_settings →
    // vct-rl-reranker). Same shape as the orchestrator-core read above;
    // module_id is "vct-rl-reranker" — the canonical id used by the
    // setter commands in launcher/src-tauri/src/commands/rl_settings.rs.
    // Default false on missing rows: matches the GUI's pre-unchecked
    // checkboxes and the setter helper's `unwrap_or(false)` contract.
    //
    // We deliberately read all three flags from the same module_id
    // (``vct-rl-reranker``) rather than from ``orchestrator-core`` —
    // they're RL-module-specific. Even though `vct-rl-reranker` is a
    // paid module that may not be installed on every project, reading
    // the absent rows simply returns the `false` default, which is the
    // correct semantic: "RL is not in special-mode for this project".
    let rl_use_global =
        h.0.get_setting(&project.id, "vct-rl-reranker", "rl_use_global")
            .ok()
            .flatten()
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
    let rl_online_training_disabled =
        h.0.get_setting(
            &project.id,
            "vct-rl-reranker",
            "rl_online_training_disabled",
        )
        .ok()
        .flatten()
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let rl_global_training_source_flag =
        h.0.get_setting(
            &project.id,
            "vct-rl-reranker",
            "rl_global_training_source_flag",
        )
        .ok()
        .flatten()
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    // v0.2.49 Stream B + v0.2.52 V52-AD — effective enable flag for the
    // RL Reranker (a global-scope module: one install on the host,
    // visible across every project). Cascade order:
    //
    //   1. Per-project row in `module_settings` for `(project_id,
    //      vct-rl-reranker, enabled_for_project)` — explicit override.
    //   2. Global row (`project_id IS NULL`) for `(vct-rl-reranker,
    //      enabled_for_project)` — the user's host-wide default.
    //   3. System default (v0.2.106, owner ruling 2026-11-12): ON only when
    //      a trained model is bundled for the active embedding profile
    //      (`Db::rl_scoring_default`, the one decision in
    //      `vco_lib/rl_scoring_default.py`), OFF otherwise — none ships
    //      today. An explicit row in tier 1 or 2 always wins.
    //
    // The MCP's scoring gate (`search_pipeline._resolve_rl_enabled`)
    // consumes this field via `ProjectConfig.rl_reranker_enabled_for_project`
    // to decide whether to call the rerank endpoint. When `false`, the MCP
    // falls back to base cosine ordering — no error, and event collection
    // (`POST /api/v1/rl/events`) is unaffected: it never reads this field.
    //
    // v0.2.100 W5R-02: the shipped RL SCORING LOCK (`vco_lib/rl_scoring_lock.toml`)
    // sits on top of that cascade. While it is set this field is `false`
    // whatever the rows say (`Db::rl_scoring_enabled_for_project`); the rows
    // are untouched and apply again once unlocked. Event collection
    // (`POST /api/v1/rl/events`) reads neither.
    // A DB error cannot confirm the user's choice: OFF (v0.2.106; it fell
    // open before RL scoring became opt-in).
    // The async resolver: a cold bundled-weights default (a Python spawn, up
    // to 30 s) runs on the blocking pool, single-flight per profile — never
    // on this async worker (review W5 M1).
    let rl_reranker_enabled_for_project =
        h.0.rl_scoring_enabled_for_project_async(&project.id)
            .await
            .unwrap_or(false);

    // V52-AA (v0.2.52) — RL Reranker container port.
    // Reads `module_ports(project_id, "vct-rl-reranker", port)`, the
    // canonical SoT since migration 017 / v0.2.26. Returns `None` when
    // no row exists; the consumer (`_get_rl_client` in the MCP) handles
    // None by falling through to env-var resolution / disabled mode.
    // Soft-fail: on a DB error we log + return None rather than 500ing
    // the whole resolve — RL is a value-add, not a critical path.
    //
    // v0.2.61 (Option H re-audit B2-2): GLOBAL-scope honoring. After a module
    // migrates to global scope, ONE container serves all projects on
    // GLOBAL_RL_PORT (11450 since v0.2.111 — the port the shipped manifest
    // publishes the container on) and the per-project `module_ports` rows are gone
    // — so `get_project_rl_port` returns None for a global install. This is
    // the PRIMARY rerank channel when the MCP env doesn't pin RL_SERVER_PORT
    // (the default — mcp_registration.rs does not pin it), so a None here put
    // the MCP into disabled mode → rerank silently no-op'd for the exact
    // global deployment Option-H targets. Resolve the global port when a
    // global install row exists. (GLOBAL_RL_PORT is the single source of
    // truth in vct_launcher_core::services::container_runtime — v0.2.65
    // Track B Item 4 collapsed the three former local copies into it; the
    // hub DOES depend on vct-launcher-core, so the old "can't import" note
    // was stale.)
    use vct_launcher_core::services::container_runtime::GLOBAL_RL_PORT;
    let rl_server_port = if matches!(
        h.0.get_global_module_install("vct-rl-reranker"),
        Ok(Some(_))
    ) {
        Some(GLOBAL_RL_PORT)
    } else {
        match h.0.get_project_rl_port(&project.id) {
            Ok(p) => p,
            Err(e) => {
                // Soft-fail degrade: the resolver still answers, without an
                // RL port. WARN, not ERROR — the request succeeds.
                tracing::warn!(
                    project_id = %project.id,
                    error = %e,
                    "[vct-hub] config_api: get_project_rl_port failed; returning None",
                );
                None
            }
        }
    };

    // 8. Resolve binding roles.
    let primary_kg = kg_bindings
        .iter()
        .find(|b| b.role == "primary")
        .map(|b| b.collection_name.clone());
    // v0.2.72 R1 (F5 residual): the explicit GUI override
    // `app_state[shared_kg.collection_name]` (SharedKgPicker →
    // `set_shared_kg_collection_name`) is Priority 1 — it wins over the
    // project's own `role='shared'` binding row.
    //
    // MUST MATCH — the SHARED_KG_COLLECTION resolution is implemented
    // three times and the precedence must stay identical in all three
    // (drift here is the R1 resolver-disagreement bug):
    //   * `launcher/src-tauri/src/commands/project_env_settings.rs`
    //     (`APP_STATE_KEY_SHARED_KG_NAME` + `populate()` Priority 1)
    //   * `vco_lib/config_projection.py` (`APP_STATE_KEY_SHARED_KG_NAME`
    //     read in `project_env_from_db`)
    //   * THIS resolver.
    // The key is a string literal here (same cross-crate-mirror
    // discipline as `hub_global_active_embedding` above — the hub crate
    // deliberately doesn't depend on the launcher binary crate that owns
    // the named constant).
    //
    // v0.2.92 W12 — third leg added: the orchestrator-root project's PRIMARY
    // KG binding. Rationale, and why its absence was a bug of the same family
    // as the phantom row it accompanies:
    //   * The Python resolver's chain ends at
    //     `_resolve_shared_kg_default_from_launcher_db` (the orchestrator-root
    //     primary binding), so a project with NO `role='shared'` row resolved
    //     CORRECTLY there and to the empty string here — the two surfaces
    //     disagreed, which is the R1 resolver-drift class.
    //   * Rowless projects are not hypothetical: `POST /api/v1/cli/projects`
    //     registers a project without writing ANY binding row, and (v0.2.92
    //     W12 Fix 1) `populate_kg_bindings` now deliberately writes NO shared
    //     row when the name cannot be resolved, because a guessed row would
    //     outrank the read-time resolver permanently.
    //   * An empty `shared_kg_collection` is itself a silent degrade: the
    //     fan-out simply has no collection to read. Resolving the real name
    //     here keeps the answer honest, and when the leg cannot resolve
    //     either, the field stays empty (never a guessed constant).
    let shared_kg_collection_raw =
        h.0.app_state_get("shared_kg.collection_name")
            .ok()
            .flatten()
            .filter(|s| !s.is_empty())
            .or_else(|| {
                kg_bindings
                    .iter()
                    .find(|b| b.role == "shared")
                    .map(|b| b.collection_name.clone())
                    .filter(|s| !s.is_empty())
            })
            .or_else(|| resolve_shared_kg_from_orchestrator_root(&h.0))
            .unwrap_or_default();
    // v0.2.46 Decision C — `development_collection` derives from the
    // primary KG collection via suffix-swap `_KnowledgeGraph` →
    // `_Development`, NOT from a `role='archive'` binding row.
    //
    // Background: pre-v0.2.46 the hub looked for `role='archive'` here,
    // but no installer / launcher / migration ever wrote such a row in
    // the current schema. The value was always empty in hub responses.
    // Meanwhile the launcher's own `populate()` in
    // `project_env_settings.rs` derives the dev name from the project
    // name via the same suffix-swap rule. The two consumers drifted.
    //
    // This change unifies on the suffix-swap rule (mirroring the
    // diagrams derivation 30 lines below). The actual derivation is
    // computed AFTER `kg_collection` is unwrapped from the Option, so
    // we have the post-binding-resolution name to swap on.
    //
    // The empty-string-on-missing fallback for non-canonical primary
    // names (rename case) uses `sanitize_collection_prefix(project.slug)`,
    // identical to the diagrams pattern at line ~524.

    // service_misconfigured gate: every registered project should
    // have a primary KG binding after the launcher's startup
    // backfill (parent plan §"Acceptance criterion" / step 19).
    // If we land here without one, the backfill hasn't run OR
    // failed silently — surface it loudly so resolver clients can
    // route to the warning path.
    let kg_collection_raw = match primary_kg {
        Some(name) => name,
        None => {
            return error_response(
                StatusCode::SERVICE_UNAVAILABLE,
                "service_misconfigured",
                format!(
                    "project {} has no primary KG binding; run launcher backfill or fix in GUI",
                    project.id
                ),
            );
        }
    };

    // NEW-2 (v0.2.53) — case-rebind ported from install.py's
    // `_resolve_existing_casing` (install.py:11848). When a
    // case-different sibling of a derived class name exists on disk in
    // Weaviate, adopt the on-disk casing rather than the canonical
    // casing from the launcher.db binding row. Without this, the hub
    // returns e.g. `VibeCodedOrchestrator_Development` (capital-C
    // canonical) while Weaviate has `Vibecodedorchestrator_Development`
    // (lowercase legacy), and `sync_knowledge_graph.py`'s
    // case-sensitive `.exists()` check fails → `.create()` is called →
    // Weaviate refuses with "class already exists, found similar class".
    //
    // We resolve `weaviate_url` here (earlier than the rest of the
    // service-URL block below) so the probe has a URL to call. The
    // probe is fail-open: if Weaviate is unreachable / responds with
    // garbage, the candidate name is echoed back unchanged.
    //
    // Reference: the v0.2.52 root-cause audit (Symptom B) for the full
    // root-cause walk.
    //
    // v0.2.97: resolved through the ONE machine resolver the launcher's
    // project env projection (`populate`) also calls — the launcher.db
    // `service_endpoints` row, else `http://127.0.0.1:8081`. No env var is
    // read: a hub started from one project's hook inherits that project's
    // projected `WEAVIATE_URL`.
    let probe_weaviate_url =
        vct_launcher_core::services::service_endpoints::machine_weaviate_url(&h.0);

    // v0.2.103 (owner ruling 2026-10-15): the orchestrator root's KG name is
    // the one install.py DECIDED (`vco_lib.root_kg_identity`, persisted to
    // `app_state['orchestrator_root_kg_collection']` and the root's binding
    // rows), and every surface uses exactly it. A case-insensitive rebind
    // here silently ADOPTED a case-sibling class — another install's data, or
    // a class the root never wrote — for the root's primary KG and for the
    // machine's shared name. Both are therefore returned byte-for-byte as
    // bound; adopting a sibling is an explicit consent step
    // (`python -m vco_lib.root_kg_identity adopt --yes`). Per-project primary
    // and development names keep the legacy casing rebind (an existing
    // install may depend on it). Must match
    // `vco_lib/root_kg_identity.py` (decide / the no-adoption rule).
    let is_orchestrator_root = matches!(
        project.host,
        vct_launcher_core::db::models::ProjectHost::OrchestratorRoot
    );
    let kg_collection = if is_orchestrator_root {
        kg_collection_raw.clone()
    } else {
        crate::weaviate_schema_probe::resolve_existing_casing_for_class(
            &probe_weaviate_url,
            &kg_collection_raw,
        )
        .await
    };

    let shared_kg_collection = shared_kg_collection_raw.clone();

    // v0.2.46 Decision C — development collection name derives from the
    // primary KG via the canonical suffix swap (mirrors the diagrams
    // rule immediately below). When the primary's name doesn't end with
    // `_KnowledgeGraph` (e.g. a custom-rename install), fall back to a
    // slug-sanitized derivation.
    //
    // v0.2.84 D1 (P2): the suffix-swap / slug-fallback rule now lives ONCE
    // in `vct_launcher_core::collection_naming::derive_sibling_collection`
    // — the launcher's `populate()` and the python `config_projection`
    // delegate to the SAME rule, so the dev-collection name can no longer
    // drift across the three writers. We pass the ALREADY casing-rebound
    // `kg_collection` (the rebind is layered on the KG above), so the
    // sibling is derived from the on-disk-cased basename exactly as the
    // prior inline block did — byte-identical output.
    //
    // NEW-2 (v0.2.53) — the suffix-swap candidate is then rebound to
    // on-disk casing via `resolve_existing_casing_for_class`. The
    // rebind is the load-bearing fix for the dev-collection case-mismatch
    // symptom (Symptom B).
    let development_candidate = vct_launcher_core::collection_naming::derive_sibling_collection(
        &kg_collection,
        vct_launcher_core::collection_naming::DEV_SUFFIX,
        &project.slug,
    );
    let development_collection = crate::weaviate_schema_probe::resolve_existing_casing_for_class(
        &probe_weaviate_url,
        &development_candidate,
    )
    .await;

    // Diagrams collection name — derived from `kg_collection` once it's
    // unwrapped from the Option above. Suffix swap mirrors the Python
    // contract; the slug-sanitized fallback handles the non-canonical
    // rename case (primary binding doesn't end with `_KnowledgeGraph`).
    // v0.2.84 D1 — same ONE-rule delegation as development above.
    //
    // NEW-2 (v0.2.53) — same case-rebind treatment as development above.
    let diagrams_candidate = vct_launcher_core::collection_naming::derive_sibling_collection(
        &kg_collection,
        vct_launcher_core::collection_naming::DIAGRAMS_SUFFIX,
        &project.slug,
    );
    let diagrams_collection = crate::weaviate_schema_probe::resolve_existing_casing_for_class(
        &probe_weaviate_url,
        &diagrams_candidate,
    )
    .await;

    // Codegraph collection prefix: bind row first, canonical-NAME-derived
    // fallback otherwise (GAP-CG-3 fix, 2026-07-14).
    //
    // The fallback MUST match the analyzer's WRITE prefix, because it can
    // fire AFTER a project has been analyzed (binding-row race — a
    // /config read before `populate_codegraph_binding` commits — or a
    // corrupted DB), not just "before first analysis". The old premise
    // ("any ASCII-safe prefix is acceptable as a placeholder ... the
    // fallback only fires before first analysis") was WRONG: a divergent
    // placeholder silently mis-routes the read to a non-existent
    // collection → 0 results, no signal. So we now derive from
    // `project.name` via the SAME `canonical_class_prefix` the analyzer +
    // the launcher's binding-seed use (promoted into vct-launcher-core by
    // GAP-CG-3 specifically so this crate can call it — one SSOT, no
    // third mirror). Only when `canonical_class_prefix` REJECTS the name
    // (pathological: empty / all-symbol / leading-non-letter) do we fall
    // to the old inline slug sanitiser as a last resort, logging a
    // WARNING so the mis-route is at least visible.
    let code_graph_collection_prefix = cg_binding
        .as_ref()
        .map(|b| b.collection_prefix.clone())
        .unwrap_or_else(|| {
            match vct_launcher_core::project_naming::canonical_class_prefix(&project.name) {
                Ok(prefix) => prefix,
                Err(e) => {
                    let fallback = sanitize_collection_prefix(&project.slug);
                    // The comment above promises a WARNING here; keep it one.
                    tracing::warn!(
                        project_name = %project.name,
                        error = %e,
                        fallback = %fallback,
                        "[vct-hub config_api] code-graph prefix fallback: \
                         canonical_class_prefix rejected the project name; using a \
                         slug-sanitised placeholder — this diverges from the \
                         analyzer's write prefix, so cross-check the project name \
                         if code-graph reads return nothing",
                    );
                    fallback
                }
            }
        });

    // v0.2.89 (BUG 4 §5.4) + v0.2.92 W12 — phantom-name validation AND the
    // per-leg probe state. The casing-rebind calls above populated the per-URL
    // schema snapshot, so `class_exists` answers from cache (zero extra
    // roundtrips). Assembly is a pure helper (`probe_collections`) so the
    // probe-failure / binding-gate legs are unit-testable without a live
    // Weaviate, and both outputs come from ONE pass so they cannot disagree.
    let ConfigProbeReport {
        warnings,
        state: probe_state,
    } = probe_collections(
        &kg_collection,
        &development_collection,
        &shared_kg_collection,
        cg_binding
            .as_ref()
            .map(|_| code_graph_collection_prefix.as_str()),
        |class| crate::weaviate_schema_probe::class_exists(&probe_weaviate_url, class),
    );
    for w in &warnings {
        // Phantom-name validation findings. They ride in the response too;
        // this is the operator-visible copy.
        tracing::warn!(warning = %w, "[vct-hub] phantom-name validation");
    }

    // KG access list: filter access_level='none' out, add own
    // primary collection (always implicit), sort + dedup.
    let mut kg_access_list: Vec<String> = kg_access_rows
        .iter()
        .filter(|(_, level)| level == "read" || level == "write")
        .map(|(coll, _)| coll.clone())
        .collect();
    if !kg_access_list.iter().any(|c| c == &kg_collection) {
        kg_access_list.push(kg_collection.clone());
    }
    kg_access_list.sort();
    kg_access_list.dedup();

    // Codegraph access list: grantor NAMES only, plus own NAME
    // (GAP-CG-1 fix, 2026-07-14 — was slug on both). The consumer
    // sanitises each entry through `canonical_class_prefix` to rebuild
    // the peer's write prefix AND uses the raw NAME as the `project`-
    // property filter, so the identity form MUST be the NAME the
    // analyzer stamped. Own entry flips to the project's own NAME too —
    // consistent with `CODE_GRAPH_PROJECT` (= project NAME) so self +
    // peer resolve through the same rule.
    let mut codegraph_access_list = cg_access_names;
    if !codegraph_access_list.iter().any(|s| s == &project.name) {
        codegraph_access_list.push(project.name.clone());
    }
    codegraph_access_list.sort();
    codegraph_access_list.dedup();

    // Embeddings: the code leg is the codegraph binding's record; the text
    // leg is the project's RESOLVED active profile's model. (Until v0.2.102
    // W6-J the text leg read `project_kg_bindings.embedding_model` — the
    // retired per-project KG model pick: one global embedding setting now.
    // The match mirrors the SSOT `vco_lib/embedding_selection.py::
    // model_id_for_active` — keep them equal.)
    let text_embedding = match active_embedding.as_str() {
        "arctic" => "snowflake-arctic-embed2:latest",
        "openai" => "text-embedding-3-small",
        _ => "qwen3-embedding:0.6b",
    }
    .to_string();
    let code_embedding = cg_binding
        .as_ref()
        .and_then(|b| b.embedding_model.clone())
        .unwrap_or_else(|| "CodeSage-Large-v2".to_string());

    // Service endpoints: the machine resolver's answers (`service_endpoints`:
    // the row, else the compiled default) — what the projection serves too.
    // No endpoint env var is read (see the header).
    let weaviate_url = probe_weaviate_url.clone();
    let ollama_url = vct_launcher_core::services::service_endpoints::machine_local_models_url(&h.0);
    let code_embed_url =
        vct_launcher_core::services::service_endpoints::machine_code_embed_url(&h.0);
    let grpc_port = vct_launcher_core::services::service_endpoints::machine_grpc_port(&h.0);

    // Symlink / UNC path normalization (defense-in-depth). The
    // launcher canonicalises folder_path at registration time, but
    // a follow-on rename / symlink-introduction can leave a
    // non-canonical value in the DB. Re-canonicalise here so the
    // resolver's `project_path` always returns the user-visible
    // canonical form. Best-effort — if canonicalize fails (the
    // folder was deleted, the user is on a network share that
    // refuses canonicalisation, etc.) we return the DB value
    // verbatim so the resolver still works.
    let project_path = dunce::canonicalize(&project.folder_path)
        .ok()
        .and_then(|p| p.to_str().map(String::from))
        .unwrap_or_else(|| project.folder_path.clone());

    // 10. Retrieval tuning — soft-read of the global TOML written by
    // the launcher's Retrieval Tuning panel. Missing / malformed file
    // → calibrated defaults; never errors the resolver out.
    let retrieval_tuning = read_tuning();

    // 11. Claude session-transcript directory (v0.2.31). Computed from
    // the canonical (post-dunce-canonicalisation) project_path. Pure
    // function — the folder rule is Claude Code's own; see
    // `claude_session_dir_for`.
    let claude_session_dir = claude_session_dir_for(StdPath::new(&project_path))
        .to_string_lossy()
        .into_owned();

    // 12. Project-extra codegraph paths (v0.2.47) + the positively-gone
    // ones (v0.2.105) — see `extras_and_gone`.
    let (code_graph_extra_paths, code_graph_extra_paths_gone) = extras_and_gone(&h.0, &project.id);

    // v0.2.102 W5-A (M3): this project's infrastructure declarations.
    let infra = match h.0.list_infra_declarations(&project.id) {
        Ok(d) => d,
        Err(e) => {
            tracing::warn!(
                project_id = %project.id,
                error = %e,
                "[vct-hub config_api] list_infra_declarations failed; returning empty",
            );
            Default::default()
        }
    };
    let ssrf_extra_local_ports: Vec<u16> = infra
        .local_ports
        .iter()
        .filter_map(|p| p.parse::<u16>().ok())
        .collect();

    let response = ProjectConfigResponse {
        schema_version: RESOLVER_PROTOCOL_VERSION,
        project_id: project.id.clone(),
        project_path,
        project_slug: project.slug.clone(),
        project_display_name: project.name.clone(),
        code_graph_project: project.slug.clone(),
        code_graph_collection_prefix,
        kg_collection,
        shared_kg_collection,
        development_collection,
        diagrams_collection,
        active_embedding,
        embedding_models: EmbeddingModels {
            text: text_embedding,
            code: code_embedding,
        },
        kg_access_list,
        codegraph_access_list,
        weaviate_url,
        local_models_url: ollama_url.clone(),
        ollama_url,
        code_embed_url,
        grpc_port,
        shared_kg_write_disabled,
        shared_kg_read_disabled,
        dual_embedding_write_all_slots,
        dual_rl_log_enabled,
        dual_embedding_arctic_secondary,
        rl_use_global,
        rl_online_training_disabled,
        rl_global_training_source_flag,
        rl_reranker_enabled_for_project,
        warnings,
        probe_state,
        claude_session_dir,
        retrieval_tuning,
        code_graph_extra_paths,
        rl_server_port,
        external_collections: infra.external_collections,
        unmanaged_containers: infra.unmanaged_containers,
        ssrf_extra_local_ports,
        code_graph_extra_paths_gone,
        // v0.2.105 fix round: the roots this project POSITIVELY moved away
        // from (a `flipped`/`completed` move's `src`). Read failure → null
        // ("unknown"), which the purge reads as "keep every row".
        code_graph_moved_from_sources: match h.0.list_moved_from_codegraph_sources(&project.id) {
            Ok(v) => Some(v),
            Err(e) => {
                tracing::warn!(
                    project_id = %project.id,
                    error = %e,
                    "[vct-hub config_api] list_moved_from_codegraph_sources failed; \
                     serving the moved-from list as unknown",
                );
                None
            }
        },
        // v0.2.105 (#512A): the primary root's analyzed commit, read from the
        // SAME binding row that supplied `code_graph_collection_prefix`
        // above.
        code_graph_last_analyzed_commit: cg_binding
            .as_ref()
            .and_then(|b| b.last_analyzed_commit.clone()),
        // v0.2.105 fix round: bound = a binding row exists AND is enabled.
        // The catch-up refuses to run otherwise (it must not create
        // collections for a project the launcher never bound).
        code_graph_bound: cg_binding.as_ref().is_some_and(|b| b.enabled),
    };

    // 9. ?key= filter — pull a single top-level field by name.
    // Nested-path access (`?key=embedding_models.text`) is NOT
    // supported by design; clients fetch the whole nested object
    // and pick locally.
    if let Some(want) = q.key.as_deref() {
        let want = want.trim();
        return single_field_response(&response, want);
    }

    Json(response).into_response()
}

/// Take a `ProjectConfigResponse`, look up `field`, and either
/// return `200 {field: value}` or `404 field_not_found`.
fn single_field_response(
    response: &ProjectConfigResponse,
    field: &str,
) -> axum::response::Response {
    // Serialize through a generic Value so we don't need a `match
    // field { "project_id" => ... }` arm per field — kept in lock-
    // step with the struct via serde rather than a hand-written
    // dispatch table that would silently drift.
    let value = match serde_json::to_value(response) {
        Ok(v) => v,
        Err(e) => {
            return db_error_response("serialize project config response", format!("serde: {}", e));
        }
    };
    let obj = match value.as_object() {
        Some(o) => o,
        None => {
            return error_response(
                StatusCode::INTERNAL_SERVER_ERROR,
                "internal_error",
                "serialised config is not an object",
            );
        }
    };
    match obj.get(field) {
        Some(v) => {
            let mut single = serde_json::Map::new();
            single.insert(field.to_string(), v.clone());
            Json(serde_json::Value::Object(single)).into_response()
        }
        None => error_response(
            StatusCode::NOT_FOUND,
            "field_not_found",
            format!("field {:?} is not in the project config response", field),
        ),
    }
}

/// The probe outcome for ONE served collection name.
///
/// v0.2.92 W12 (Task 2). Before this existed the `/config` payload could only
/// say "here is a phantom" — never "I checked and it is fine" versus "I could
/// not check". Those two rendered IDENTICALLY (an absent `warnings` field), so
/// a client talking to a hub whose Weaviate was down saw a payload
/// indistinguishable from a fully-healthy install. That is the same
/// silent-degradation class as the missing shared-KG warning leg this cycle
/// fixed; a warning-only channel can report bad news but cannot report the
/// ABSENCE of news.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ProbeState {
    /// Probe succeeded and the class exists.
    Present,
    /// Probe succeeded and the class does NOT exist — the phantom case, and
    /// the ONLY state that produces a warning.
    Absent,
    /// No usable answer: the `/v1/schema` snapshot failed, or the per-URL
    /// cache is cold/expired. NEVER reported as absent — probe failure is not
    /// evidence of absence (the §5.4 negative-cache lesson).
    Unchecked,
    /// Nothing is configured for this field, so there is no class to check.
    /// For the three collection legs that means an empty served name; for the
    /// code-graph leg it means NO `project_codegraph_bindings` row (the served
    /// prefix is then a name-derived fallback whose classes are absent BY
    /// DESIGN, which is why v0.2.89 exempted it from warnings and why it must
    /// not be reported as `absent` here either).
    NotConfigured,
}

impl ProbeState {
    /// The wire value. Stable strings — the bash/PowerShell/Python resolver
    /// clients compare them literally.
    fn as_str(self) -> &'static str {
        match self {
            ProbeState::Present => "present",
            ProbeState::Absent => "absent",
            ProbeState::Unchecked => "unchecked",
            ProbeState::NotConfigured => "not_configured",
        }
    }
}

/// Per-leg probe outcome for every collection name `/config` serves.
///
/// Additive and ALWAYS present (no `skip_serializing_if`): a field that
/// disappears when everything is fine would reintroduce the exact ambiguity it
/// exists to remove. Pre-v0.2.92 clients ignore unknown top-level fields (the
/// Python resolver picks known keys; the bash/ps1 resolvers extract one field
/// at a time), so adding it is wire-compatible and `schema_version` stays 1.
#[derive(Debug, Serialize, PartialEq, Eq)]
struct CollectionProbeState {
    kg_collection: &'static str,
    development_collection: &'static str,
    shared_kg_collection: &'static str,
    /// The state of `<code_graph_collection_prefix>_CodeModule` — the same
    /// derived class the warning leg checks, not the prefix itself.
    code_graph_collection_prefix: &'static str,
}

/// Both `/config` probe outputs, assembled in ONE pass.
struct ConfigProbeReport {
    warnings: Vec<String>,
    state: CollectionProbeState,
}

/// Classify one served name against the schema probe.
///
/// `class` is `None`/empty for "not configured". `exists` is the injected
/// probe: `Some(true)`/`Some(false)` only after a SUCCESSFUL snapshot, `None`
/// for "could not check".
///
/// The empty-name check lives here rather than relying on the injected probe:
/// `class_exists` does answer `None` for `""`, but a helper whose honesty
/// depends on its caller's implementation detail is one refactor away from
/// reporting `unchecked` for a field that is simply unset.
fn classify_probe(class: Option<&str>, exists: &impl Fn(&str) -> Option<bool>) -> ProbeState {
    let Some(class) = class.filter(|c| !c.is_empty()) else {
        return ProbeState::NotConfigured;
    };
    match exists(class) {
        Some(true) => ProbeState::Present,
        Some(false) => ProbeState::Absent,
        None => ProbeState::Unchecked,
    }
}

/// v0.2.89 (BUG 4 §5.4) + v0.2.92 W12 — pure assembly of the `/config`
/// phantom-name warnings AND the per-leg probe state.
///
/// Both outputs come from ONE classification pass so they cannot disagree: a
/// warning is emitted if and only if that leg classified as
/// [`ProbeState::Absent`]. Previously the "should this warn?" decision was
/// spelled out inline per leg; deriving it from the state makes
/// `warnings ⊆ absent legs` structural rather than a coincidence two editors
/// have to maintain.
///
/// * `cg_prefix` is `Some(prefix)` ONLY when a `project_codegraph_bindings`
///   row exists. A never-analyzed project's name-derived FALLBACK prefix has
///   no classes BY DESIGN — warning on it would fire for every fresh project
///   on every resolve (pure noise). Only a binding pointing at absent
///   classes is a genuine phantom (the field half-rename class).
/// * `exists` is the probe answer per class name. `Some(false)` (probe
///   succeeded AND class absent) is the ONLY warning trigger; `None` (probe
///   failed / cache cold) never warns — probe failure ≠ absence. That
///   distinction is the whole point of the mechanism: "I could not check"
///   rendered as "it is not there" would turn every Weaviate restart into a
///   fleet of false phantom reports.
/// * `shared_kg_collection` is checked since v0.2.92 (W12). v0.2.89 exempted
///   it on the reasoning that it "may legitimately not exist pre-first-seed
///   on a fresh install" — but `kg_collection` sits in exactly the same
///   pre-first-seed window and warns anyway, so the exemption was
///   inconsistent, and it is what kept a `role='shared'` binding row naming
///   an ABSENT class silent while every component reported success (the
///   re-pointed-install phantom: the row was seeded from the last-resort
///   const while the machine's real shared KG lived under another name).
///   An EMPTY name is not a phantom — nothing is configured, so there is no
///   class to be absent — and every leg skips empty names outright.
fn probe_collections(
    kg_collection: &str,
    development_collection: &str,
    shared_kg_collection: &str,
    cg_prefix: Option<&str>,
    exists: impl Fn(&str) -> Option<bool>,
) -> ConfigProbeReport {
    let mut warnings = Vec::new();

    // The code-graph leg probes a DERIVED class name, so its owned String has
    // to outlive the classification call.
    let cg_class = cg_prefix
        .filter(|p| !p.is_empty())
        .map(|p| format!("{}_CodeModule", p));

    let legs: [(&str, Option<&str>, &str); 4] = [
        (
            "kg_collection",
            Some(kg_collection),
            "Reads/writes will target a missing class until a kg-sync creates \
             it, or fix the KG binding in the launcher's Identity tab.",
        ),
        (
            "development_collection",
            Some(development_collection),
            "docs/ syncs will target a missing class until a sync creates it.",
        ),
        (
            "shared_kg_collection",
            Some(shared_kg_collection),
            "The cross-project shared-KG fan-out (hybrid_search / \
             semantic_graph_search) will match NOTHING against this name and \
             still report success. Point the shared binding at the real class \
             (launcher Identity tab, 'Manage shared KG collection'), or create \
             the class with a kg-sync seed.",
        ),
        (
            "code_graph_collection_prefix",
            cg_class.as_deref(),
            "Code-graph reads will return nothing (e.g. a pre-v0.2.89 rename \
             moved the binding off the populated classes). The launcher's \
             boot repair may restore it; otherwise rebuild the code graph or \
             fix the prefix in the Identity tab.",
        ),
    ];

    let mut states = [ProbeState::NotConfigured; 4];
    for (i, (field, class, hint)) in legs.iter().enumerate() {
        let state = classify_probe(*class, &exists);
        states[i] = state;
        if state == ProbeState::Absent {
            warnings.push(format!(
                "{} {:?} does not exist on Weaviate (phantom name). {}",
                field,
                class.unwrap_or_default(),
                hint
            ));
        }
    }

    ConfigProbeReport {
        warnings,
        state: CollectionProbeState {
            kg_collection: states[0].as_str(),
            development_collection: states[1].as_str(),
            shared_kg_collection: states[2].as_str(),
            code_graph_collection_prefix: states[3].as_str(),
        },
    }
}

/// v0.2.92 W12 — last DB-backed leg of the shared-KG chain: the
/// orchestrator-root project's PRIMARY KG binding, which is the source of
/// truth for the shared-KG name on every machine that has run the launcher
/// once (`ensure_orchestrator_root_kg_binding` seeds it at boot).
///
/// MUST MATCH the other two implementations of this leg:
///   * `launcher/src-tauri/src/commands/project_env_settings.rs`
///     (`resolve_shared_kg_from_orchestrator_root`, Priority 2)
///   * `vco_lib/config_projection.py`
///     (`_resolve_shared_kg_default_from_launcher_db`)
/// The slug is a string literal here for the same reason
/// `hub_global_active_embedding` inlines its app_state key: the hub crate
/// deliberately does not depend on the launcher binary crate that owns the
/// named constant.
///
/// Deliberately does NOT fall back to the bundled last-resort constant. A
/// constant is a READ-TIME fallback owned by the clients that have one; the
/// hub answering with a guessed class name is what promotes a guess to
/// authority (see the W12 header in
/// `commands/project_state_populate/shared_kg_binding.rs`). `None` here
/// leaves the field empty, which is an honest "not configured".
fn resolve_shared_kg_from_orchestrator_root(db: &vct_launcher_core::db::Db) -> Option<String> {
    let root = db.get_project_by_slug("orchestrator-root").ok().flatten()?;
    db.list_project_kg_bindings(&root.id)
        .ok()?
        .into_iter()
        .find(|b| b.role == "primary")
        .map(|b| b.collection_name)
        .filter(|s| !s.is_empty())
}

/// JOIN over `codegraph_access` (grantee filter) + `projects`
/// (grantor NAME lookup). Returns the list of grantor display NAMES
/// whose codegraph this project may query.
///
/// GAP-CG-1 fix (2026-07-14): was `list_codegraph_grantor_slugs_for_
/// grantee` selecting `p.slug`. The consumer derives each peer's
/// Weaviate class prefix via `canonical_class_prefix(entry)` AND uses
/// `entry` as the `project`-property filter — both must be the NAME the
/// analyzer wrote (a slug diverges on both). (The
/// `list_diagram_grantor_names_for_grantee` sibling this converged with
/// was removed in v0.2.102 with the dropped diagrams integrations.)
///
/// This is inlined here rather than added to
/// `vct-launcher-core/src/db/access.rs` because it's the only
/// caller of this particular shape and the launcher GUI uses a
/// different access pattern (per-grantor lookup, not bulk). When a
/// second caller materialises, promote this to a core helper.
fn list_codegraph_grantor_names_for_grantee(
    db: &vct_launcher_core::db::Db,
    grantee_project_id: &str,
) -> Result<Vec<String>, String> {
    let guard = db.lock();
    let mut stmt = guard
        .prepare(
            "SELECT p.name
               FROM codegraph_access ca
               JOIN projects p ON p.id = ca.grantor_project_id
              WHERE ca.grantee_project_id = ?1
                AND ca.access_level = 'read'",
        )
        .map_err(|e| format!("prepare list_codegraph_grantor_names: {}", e))?;
    let rows = stmt
        .query_map(params![grantee_project_id], |r| r.get::<_, String>(0))
        .map_err(|e| format!("query list_codegraph_grantor_names: {}", e))?;
    rows.collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("collect list_codegraph_grantor_names: {}", e))
}

/// Sanitiser for a project display name → Weaviate class prefix used
/// in diagrams collection names (``<Sanitized>_Diagrams``).
///
/// **Canonical rule** (cross-language, locked 2026-05-25 by cr-b2):
/// mirrors the Python ``vco_lib.project_init.sanitize_for_weaviate_class``
/// — the documented source-of-truth per
/// ``derive_project_collection_names``'s docstring. Replaces the
/// pre-cr-b2 underscore-replace algorithm that diverged from Python
/// for any project name containing non-alphanumeric characters
/// (spaces, hyphens, dots). The divergence silently broke
/// cross-project diagrams visibility on first invocation — the
/// indexer wrote under one class, the MCP searched a different one,
/// the hub's (v0.2.102: removed) ``diagrams_access_list`` pointed at
/// a third.
///
/// Rule (must match Python's ``sanitize_for_weaviate_class``):
///   1. Split on any non-alphanumeric run (``[^A-Za-z0-9]+`` —
///      treats ``_``, ``-``, space, dot, etc. as separators).
///   2. PascalCase each surviving part (uppercase first char,
///      preserve rest).
///   3. Concatenate (NO joiner — no underscore between parts).
///   4. If nothing survives OR the result starts with a non-letter,
///      fall back to ``"vct"`` (lowercase — Weaviate uppercases the
///      first char on POST regardless, and the prefix flags the
///      class as installer-managed).
///
/// Examples (pinned by ``tests/fixtures/diagrams_class_name_parity.json``):
///   ``"Foo Bar"``        → ``"FooBar"``     (was ``"Foo_Bar"`` pre-cr-b2)
///   ``"my-project_v2"``  → ``"MyProjectV2"`` (was ``"My_project_v2"``)
///   ``"VCODev"``         → ``"VCODev"``     (round-trips identically)
///   ``"étude"``          → ``"Tude"``       (non-ASCII stripped, matches Python)
///   ``"123abc"``         → ``"vct"``        (leading digit invalid → fallback)
///   ``"!!!"``            → ``"vct"``        (all-symbol → empty → fallback)
///
/// **Cross-language parity** is verified by the
/// ``diagrams_class_name_parity_with_python_fixture`` test below (in this
/// same file's ``#[cfg(test)] mod tests`` — NOT a separate
/// ``launcher/src-tauri/tests/*.rs`` integration-test file; that path was
/// named here as a plan but never created, and one was never needed:
/// ``sanitize_diagrams_class_prefix`` is a private helper with exactly one
/// internal call site (see above), so an in-module `#[test]` reaches it
/// without requiring `pub` visibility an external `tests/` file would need)
/// and ``tests/test_diagrams_class_name_parity.py`` (Python), both
/// consuming the shared JSON fixture at
/// ``tests/fixtures/diagrams_class_name_parity.json``.
///
/// Distinct from ``sanitize_collection_prefix`` (slug → codegraph
/// prefix) above: that one is a separate algorithm for the codegraph
/// fallback path (replaces non-alnum with ``_``, preserves
/// underscores, capitalises first char) and is only used when the
/// codegraph binding row hasn't been written yet. The two functions
/// are deliberately distinct — codegraph keeps underscores because
/// its on-disk schema convention does (``Camel_Case_CodeFunction``),
/// diagrams strips them because ``sanitize_for_weaviate_class`` does.
///
/// v0.2.102: `#[cfg(test)]` — the fn's one production call site (the
/// ``diagrams_access_list`` emission) was removed with the field. It
/// stays as the Rust half of the cross-language parity pin (the
/// naming rule keeps recognising existing user ``_Diagrams``
/// collections; ``collection_naming::DIAGRAMS_SUFFIX`` is the runtime
/// SSOT for that recognition).
#[cfg(test)]
fn sanitize_diagrams_class_prefix(project_name: &str) -> String {
    const FALLBACK: &str = "vct";
    // Step 1 + 2: split on non-alphanumeric runs; PascalCase each part
    // (uppercase first char, preserve the rest verbatim). Mirrors Python's
    // `re.split(r"[^A-Za-z0-9]+", ...)` followed by `p[:1].upper() + p[1:]`.
    let mut pascal = String::with_capacity(project_name.len());
    let mut in_part = false;
    let mut first_char_of_part = true;
    for ch in project_name.chars() {
        if ch.is_ascii_alphanumeric() {
            if !in_part {
                in_part = true;
                first_char_of_part = true;
            }
            if first_char_of_part {
                // Uppercase first char of each part (ASCII-only matches
                // Python's behaviour exactly for the chars we accept;
                // non-ASCII chars are already filtered by the alnum check
                // above, so the codepath never sees them here).
                for upper in ch.to_uppercase() {
                    pascal.push(upper);
                }
                first_char_of_part = false;
            } else {
                pascal.push(ch);
            }
        } else {
            // Non-alphanumeric → separator; end current part.
            in_part = false;
        }
    }

    // Step 3 + 4: fallback if empty or doesn't start with a letter.
    // Python's `sanitize_for_weaviate_class` falls back to lowercase
    // `"vct"` (Weaviate uppercases the first char on POST regardless).
    if pascal.is_empty() {
        return FALLBACK.to_string();
    }
    let first = pascal.chars().next().expect("pascal non-empty above");
    if !first.is_ascii_alphabetic() {
        return FALLBACK.to_string();
    }
    pascal
}

/// Claude Code cuts a longer transcript folder name here and appends a hash.
const SESSION_DIR_NAME_MAX: usize = 200;

/// Claude Code's hash of a path: `h = h * 31 + unit` as a signed 32-bit
/// number, its absolute value in base 36.
fn session_dir_hash(units: &[u16]) -> String {
    let hash = units.iter().fold(0i32, |h, &unit| {
        h.wrapping_mul(31).wrapping_add(i32::from(unit))
    });
    let mut rest = hash.unsigned_abs();
    let mut digits = Vec::new();
    loop {
        digits.push(char::from_digit(rest % 36, 36).unwrap_or('0'));
        rest /= 36;
        if rest == 0 {
            break;
        }
    }
    digits.iter().rev().collect()
}

/// Compute Claude Code's session-jsonl directory for a workspace.
///
/// Rust counterpart of :func:`vco_lib.project_config.claude_session_dir_for`.
/// Both implementations MUST stay in lock-step — drift would mean a
/// hub-resolved value disagrees with the MCP fallback, defeating the
/// purpose of routing the lookup through the hub in the first place.
///
/// The rule is Claude Code's own (read from its CLI bundle, 2.1.312): every
/// UTF-16 unit that is not an ASCII letter or digit becomes ``-``; a name over
/// 200 characters is cut there and gets ``-`` plus a base-36 hash of the path.
///
/// Returns ``~/.claude/projects/<slug>/`` as a ``PathBuf``. The returned
/// path may not exist on disk yet for a fresh workspace; callers must
/// check ``Path::exists`` themselves.
///
/// Resolves the home through `vct_launcher_core::paths::user_home_dir`, the
/// ONE Rust home lookup (the same one `vct_root_dir` falls back to), so a
/// test's home override steers it too. If that
/// returns ``None`` (no home directory configured — extremely rare;
/// only happens in stripped-down container envs), the helper returns
/// a relative path under ``.claude/projects/`` so the resolver still
/// emits a non-empty value rather than panicking.
fn claude_session_dir_for(workspace_path: &StdPath) -> PathBuf {
    let workspace_str = workspace_path.to_string_lossy();
    let units: Vec<u16> = workspace_str
        .strip_prefix(r"\\?\")
        .unwrap_or(&workspace_str)
        .encode_utf16()
        .collect();
    let mut slug: String = units
        .iter()
        .map(|&u| match u8::try_from(u) {
            Ok(b) if b.is_ascii_alphanumeric() => char::from(b),
            _ => '-',
        })
        .collect();
    if slug.len() > SESSION_DIR_NAME_MAX {
        slug.truncate(SESSION_DIR_NAME_MAX);
        slug = format!("{slug}-{}", session_dir_hash(&units));
    }
    vct_launcher_core::paths::user_home_dir()
        .unwrap_or_else(|| PathBuf::from(""))
        .join(".claude")
        .join("projects")
        .join(slug)
}

/// Inline ASCII-safe slug → class-prefix sanitiser.
///
/// v0.2.84 D1 (P2): PROMOTED into
/// `vct_launcher_core::collection_naming::sanitize_collection_prefix`
/// (the ONE collection-naming home) and re-exported here as a thin alias
/// so the two call-sites in this file (the codegraph-prefix fallback at
/// ~:1021 and the dev/diagrams slug-fallback, now inside
/// `collection_naming::derive_sibling_collection`) keep resolving
/// `sanitize_collection_prefix(...)` unchanged. Byte-identical to the
/// prior file-local `fn`.
///
/// Used ONLY for fallbacks: the codegraph-prefix fallback when
/// `project_codegraph_bindings` has no row yet, and the dev/diagrams
/// non-`_KnowledgeGraph` slug fallback (custom-rename installs). Distinct
/// from `project_naming::canonical_class_prefix` (the codegraph SSOT) and
/// from `sanitize_kg_collection` (underscore-DROPPING KG basename); see
/// the `collection_naming` module docstring.
///
/// Algorithm (mirrors `_sanitize_collection_prefix` in the Python
/// analyzer):
///   1. Replace non-alphanumeric ASCII chars with `_`.
///   2. Trim leading/trailing `_`, capitalize the first character.
///   3. If empty after trimming, return `Project`.
use vct_launcher_core::collection_naming::sanitize_collection_prefix;

// ─── Tests ────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use axum::Router;
    use std::sync::Arc;
    use vct_launcher_core::db::Db;

    /// Adapter keeping the v0.2.89 warning-matrix assertions verbatim after
    /// W12 folded warnings + probe state into one pass. It CALLS the real
    /// `probe_collections` — it is not a second implementation, so those tests
    /// still pin production behaviour rather than a test-only copy of it.
    fn phantom_warnings(
        kg_collection: &str,
        development_collection: &str,
        shared_kg_collection: &str,
        cg_prefix: Option<&str>,
        exists: impl Fn(&str) -> Option<bool>,
    ) -> Vec<String> {
        probe_collections(
            kg_collection,
            development_collection,
            shared_kg_collection,
            cg_prefix,
            exists,
        )
        .warnings
    }

    /// Seed a minimal project row. Mirrors the helper in
    /// modules_api.rs::tests so the test fixtures stay symmetric
    /// between the two endpoints.
    fn seed_project(db: &Db, id: &str, name: &str, folder: &str, slug: &str) {
        let now = chrono::Utc::now().timestamp_millis();
        let guard = db.lock();
        guard
            .execute(
                "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
                 VALUES (?1, ?2, ?3, 'base', ?4, ?5, ?5)",
                rusqlite::params![id, name, folder, slug, now],
            )
            .unwrap();
    }

    /// Point the machine's Weaviate at `url` (`http://host:port`) by
    /// seeding its `service_endpoints` row — what the hub resolves from.
    fn seed_weaviate_row(db: &Db, url: &str) {
        use vct_launcher_core::db::service_endpoints::{EndpointMode, ServiceEndpointRow};
        let authority = url.trim_start_matches("http://");
        let (host, port) = authority.rsplit_once(':').expect("http://host:port");
        let mut row = ServiceEndpointRow::new(
            "weaviate",
            EndpointMode::AdoptedExternal,
            host,
            port.parse().expect("port"),
        );
        row.grpc_port = Some(50051);
        db.service_endpoint_seed_for_tests(&row)
            .expect("seed weaviate row");
    }

    /// Spawn the config_api router on a random local port; return
    /// (base_url, handle). Mirrors `spawn_modules_api_hub` in
    /// modules_api.rs::tests.
    async fn spawn_config_api_hub() -> (String, LauncherDbHandle) {
        let db = Db::open_in_memory().expect("in-memory db");
        // `/config` probes the machine's Weaviate (the case-rebind schema
        // read). With no row that is the compiled default — a real local
        // Weaviate's port — so every hub starts with all three services at
        // the unroutable sentinel; a test that needs a fake Weaviate re-seeds
        // the row. (The resolver's harness guard would answer the sentinel
        // for an absent row anyway; the harness states it.)
        db.seed_sentinel_service_endpoints_for_tests()
            .expect("seed sentinel rows");
        let handle = LauncherDbHandle(Arc::new(db));
        let app: Router = Router::new().nest("/api/v1", super::router().with_state(handle.clone()));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().expect("local_addr");
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        (format!("http://{}/api/v1", addr), handle)
    }

    fn empty_json_obj() -> serde_json::Value {
        serde_json::Value::Object(serde_json::Map::new())
    }

    /// Set up a fully-bound project with primary + shared + archive
    /// KG bindings and a codegraph binding. Used as the canonical
    /// "happy path" fixture across the HTTP tests.
    fn seed_full_project(handle: &LauncherDbHandle, id: &str, slug: &str) {
        // Disambiguate folder_path per-id so two projects can coexist in
        // the same in-memory DB (projects.folder_path has a UNIQUE
        // constraint at the migration level).
        let folder = format!("/tmp/test-config-project-{}", id);
        seed_project(&handle.0, id, "Test Display Name", &folder, slug);
        handle
            .0
            .set_project_kg_binding(
                id,
                "primary",
                &format!("{}_KnowledgeGraph", capitalize(slug)),
                Some(1024),
                None,
                None,
                &empty_json_obj(),
            )
            .unwrap();
        handle
            .0
            .set_project_kg_binding(
                id,
                "shared",
                "VibeCodedOrchestrator_KnowledgeGraph",
                Some(1024),
                None,
                None,
                &empty_json_obj(),
            )
            .unwrap();
        handle
            .0
            .set_project_kg_binding(
                id,
                "archive",
                &format!("{}_Development", capitalize(slug)),
                Some(1024),
                None,
                None,
                &empty_json_obj(),
            )
            .unwrap();
        handle
            .0
            .set_project_codegraph_binding(
                id,
                &capitalize(slug),
                Some("CodeSage-Large-v2"),
                Some(2048),
                None,
                None,
                true,
                &empty_json_obj(),
            )
            .unwrap();
    }

    fn capitalize(slug: &str) -> String {
        let mut c = slug.chars();
        match c.next() {
            Some(first) => first.to_ascii_uppercase().to_string() + c.as_str(),
            None => String::new(),
        }
    }

    /// Seed a full project (all KG + codegraph bindings, so `/config`
    /// resolves 200 not 503) then override its `name` + `slug` to
    /// arbitrary values. Used by the GAP-CG-1/CG-2 fixtures that need a
    /// grantor whose NAME differs from its SLUG (a two-token / spaced
    /// name) — `seed_full_project` alone hardcodes name="Test Display
    /// Name", which can't exercise the slug≠name divergence.
    fn seed_full_project_named(handle: &LauncherDbHandle, id: &str, name: &str, slug: &str) {
        // Seed with the slug as the binding key (matches seed_full_project's
        // capitalise(slug) convention), then override name + slug.
        seed_full_project(handle, id, slug);
        let now = chrono::Utc::now().timestamp_millis();
        let guard = handle.0.lock();
        guard
            .execute(
                "UPDATE projects SET name = ?1, slug = ?2, updated_at = ?3 WHERE id = ?4",
                rusqlite::params![name, slug, now, id],
            )
            .unwrap();
    }

    /// Seed a project with a primary KG binding (so `/config` resolves
    /// 200, not 503) but DELIBERATELY NO `project_codegraph_bindings`
    /// row — so the GAP-CG-3 code-graph-prefix FALLBACK path fires. Used
    /// by the fallback tests to prove the fallback derives from the NAME
    /// via canonical_class_prefix, not the divergent slug sanitiser.
    fn seed_project_kg_only_no_codegraph_binding(
        handle: &LauncherDbHandle,
        id: &str,
        name: &str,
        slug: &str,
    ) {
        let folder = format!("/tmp/test-cg-nobind-{}", id);
        seed_project(&handle.0, id, name, &folder, slug);
        // Primary KG binding is required for a 200 /config response;
        // the codegraph binding is intentionally OMITTED.
        handle
            .0
            .set_project_kg_binding(
                id,
                "primary",
                &format!("{}_KnowledgeGraph", capitalize(slug)),
                Some(1024),
                None,
                None,
                &empty_json_obj(),
            )
            .unwrap();
    }

    /// v0.2.112: `~/.claude/projects/<slug>` is built under the ONE home
    /// lookup, so a state-dir guard steers it off the real `~/.claude`.
    #[test]
    fn claude_session_dir_follows_a_state_dir_guard() {
        let sd = vct_launcher_core::test_env::state_dir_guard();
        assert_eq!(
            claude_session_dir_for(StdPath::new("/home/user/code/project_a")),
            sd.path()
                .join(".claude")
                .join("projects")
                .join("-home-user-code-project-a")
        );
    }

    #[test]
    fn claude_session_dir_handles_underscores() {
        // v0.2.31 regression test: the citation-monitor bug was caused
        // by an inline slug computation that only handled `/` → `-`.
        // Claude Code's actual rule ALSO converts `_` (and `.`) → `-`.
        // Underscored workspace paths (project_a, project_b) were the
        // root cause of the 97.7% orphan-citation rate.
        let p = StdPath::new("/home/user/code/project_a");
        let dir = claude_session_dir_for(p);
        assert_eq!(
            dir.file_name().unwrap().to_str().unwrap(),
            "-home-user-code-project-a",
            "slug must replace both '/' and '_' with '-'",
        );

        let p2 = StdPath::new("/home/user/code/project_b");
        let dir2 = claude_session_dir_for(p2);
        assert_eq!(
            dir2.file_name().unwrap().to_str().unwrap(),
            "-home-user-code-project-b",
        );
    }

    #[test]
    fn claude_session_dir_passthrough_without_underscores() {
        // Workspaces without underscores already worked in the pre-fix
        // implementation. Pin the non-regression to ensure the new
        // helper's behaviour matches the old inline string-replace for
        // the cases that were never broken.
        let p = StdPath::new("/home/user/code/vibecoded-orchestrator");
        let dir = claude_session_dir_for(p);
        assert_eq!(
            dir.file_name().unwrap().to_str().unwrap(),
            "-home-user-code-vibecoded-orchestrator",
        );
    }

    /// v0.2.113: a Windows workspace kept its `\` and `:`, so its transcripts
    /// were never found. Same table as `test_a_windows_workspace` in
    /// `tests/test_project_config.py`.
    #[test]
    fn claude_session_dir_handles_a_windows_workspace() {
        for (path, slug) in [
            (r"C:\Users\u", "C--Users-u"),
            (r"C:\VCO\my_proj.x", "C--VCO-my-proj-x"),
            (r"\\?\C:\VCO\my proj", "C--VCO-my-proj"),
        ] {
            let dir = claude_session_dir_for(StdPath::new(path));
            assert!(dir.ends_with(slug), "{path} -> {}", dir.display());
        }
    }

    /// v0.2.113: names computed with the CLI's own function under node. Same
    /// table as `test_claude_codes_own_rule` in `tests/test_project_config.py`.
    #[test]
    fn claude_session_dir_follows_claude_codes_own_rule() {
        let long = |tail: &str| format!("/home/u/{tail}");
        for (path, slug) in [
            (long("a@b+(c) & d,e"), "-home-u-a-b--c----d-e".to_string()),
            (long("caff\u{e8}\u{1f600}"), "-home-u-caff---".to_string()),
            (
                long(&"x".repeat(192)),
                format!("-home-u-{}", "x".repeat(192)),
            ),
            (
                long(&"x".repeat(193)),
                format!("-home-u-{}-f3o52b", "x".repeat(192)),
            ),
            (
                long(&"\u{e9}_y".repeat(80)),
                format!("-home-u-{}-f6o9rv", "--y".repeat(64)),
            ),
        ] {
            assert!(
                claude_session_dir_for(StdPath::new(&path)).ends_with(&slug),
                "{path}"
            );
        }
    }

    #[test]
    fn claude_session_dir_handles_dots() {
        // Verified against `~/.claude/projects/` on Linux: worktree
        // paths under `.claude/` are stored with `.` → `-` substitution
        // (e.g. `/home/u/project_a/.claude/worktrees/foo` becomes
        // `-home-u-project-a--claude-worktrees-foo`). The double-dash is
        // a natural consequence of the rule, not a separate special-case.
        let p = StdPath::new("/home/u/project_a/.claude/worktrees/foo");
        let dir = claude_session_dir_for(p);
        assert_eq!(
            dir.file_name().unwrap().to_str().unwrap(),
            "-home-u-project-a--claude-worktrees-foo",
        );
    }

    #[tokio::test]
    async fn config_response_carries_claude_session_dir_field() {
        // v0.2.31 — every successful resolver response MUST carry the
        // `claude_session_dir` field so the RL citation-monitor (and
        // future consumers) can look up Claude's session-transcript
        // directory without re-implementing the slug rule.
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-session", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-session/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        let csd = body
            .get("claude_session_dir")
            .and_then(|v| v.as_str())
            .expect("claude_session_dir present and is string");

        // The seed inserts folder_path = "/tmp/test-config-project-p-session".
        // Verify the value contains the underscore-substituted slug
        // (`p_session` doesn't appear because the seeded folder has a `-`,
        // not `_`, but the trailing path component is exercised end-to-end).
        assert!(
            csd.ends_with("-tmp-test-config-project-p-session"),
            "expected slug ending with '-tmp-test-config-project-p-session', got: {}",
            csd,
        );
        // And it must be anchored under .claude/projects/.
        assert!(
            csd.contains(".claude") || csd.contains(".claude/projects"),
            "expected path under .claude/projects/, got: {}",
            csd,
        );
    }

    #[test]
    fn sanitize_collection_prefix_basic() {
        assert_eq!(sanitize_collection_prefix("myproject"), "Myproject");
        assert_eq!(sanitize_collection_prefix("my-project"), "My_project");
        assert_eq!(sanitize_collection_prefix("my project"), "My_project");
        assert_eq!(sanitize_collection_prefix("MyProject"), "MyProject");
        assert_eq!(sanitize_collection_prefix(""), "Project");
        // Pure punctuation collapses to underscores → trim → empty → fallback.
        assert_eq!(sanitize_collection_prefix("---"), "Project");
        // Numeric-only is allowed (Weaviate would reject this server-side; the
        // fallback fires before analysis runs, so the prefix is provisional
        // and gets replaced once the binding row lands).
        assert_eq!(sanitize_collection_prefix("123"), "123");
    }

    #[tokio::test]
    async fn config_returns_404_for_unknown_project() {
        let (base, _h) = spawn_config_api_hub().await;
        let resp = reqwest::get(format!("{}/projects/ghost-id/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 404);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let err = body.get("error").expect("error envelope");
        assert_eq!(
            err.get("code").and_then(|v| v.as_str()),
            Some("project_not_found")
        );
    }

    #[tokio::test]
    async fn config_returns_503_when_no_primary_kg_binding() {
        let (base, h) = spawn_config_api_hub().await;
        seed_project(&h.0, "p-no-kg", "Test", "/tmp/no-kg", "no-kg");
        // No KG binding rows inserted → resolver should refuse and emit
        // service_misconfigured per design doc §1.5.
        let resp = reqwest::get(format!("{}/projects/p-no-kg/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 503);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let err = body.get("error").expect("error envelope");
        assert_eq!(
            err.get("code").and_then(|v| v.as_str()),
            Some("service_misconfigured")
        );
        assert!(err
            .get("message")
            .and_then(|v| v.as_str())
            .map(|s| s.contains("primary KG binding"))
            .unwrap_or(false));
    }

    #[tokio::test]
    async fn config_happy_path_returns_full_envelope() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-happy", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-happy/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        assert_eq!(
            body.get("project_id").and_then(|v| v.as_str()),
            Some("p-happy")
        );
        assert_eq!(
            body.get("project_slug").and_then(|v| v.as_str()),
            Some("myproject")
        );
        // code_graph_project is the legacy alias of project_slug.
        assert_eq!(
            body.get("code_graph_project").and_then(|v| v.as_str()),
            Some("myproject")
        );
        assert_eq!(
            body.get("kg_collection").and_then(|v| v.as_str()),
            Some("Myproject_KnowledgeGraph")
        );
        assert_eq!(
            body.get("shared_kg_collection").and_then(|v| v.as_str()),
            Some("VibeCodedOrchestrator_KnowledgeGraph")
        );
        assert_eq!(
            body.get("development_collection").and_then(|v| v.as_str()),
            Some("Myproject_Development")
        );
        // Phase 1.5 — fix/a1-indexing-pipeline 2026-05-25. Diagrams
        // collection is derived from the primary KG via the canonical
        // `_KnowledgeGraph` → `_Diagrams` suffix swap.
        assert_eq!(
            body.get("diagrams_collection").and_then(|v| v.as_str()),
            Some("Myproject_Diagrams")
        );
        assert_eq!(
            body.get("code_graph_collection_prefix")
                .and_then(|v| v.as_str()),
            Some("Myproject")
        );
        // active_embedding defaults to 'qwen3' when module_settings is empty.
        assert_eq!(
            body.get("active_embedding").and_then(|v| v.as_str()),
            Some("qwen3")
        );
        assert_eq!(
            body.get("shared_kg_write_disabled")
                .and_then(|v| v.as_bool()),
            Some(false)
        );
        // v0.2.46 Decision B — symmetric READ gate. Default false on
        // a freshly-seeded project (no module_settings rows).
        assert_eq!(
            body.get("shared_kg_read_disabled")
                .and_then(|v| v.as_bool()),
            Some(false)
        );

        // Embedding nested object.
        let em = body.get("embedding_models").expect("embedding_models");
        assert_eq!(
            em.get("text").and_then(|v| v.as_str()),
            Some("qwen3-embedding:0.6b")
        );
        assert_eq!(
            em.get("code").and_then(|v| v.as_str()),
            Some("CodeSage-Large-v2")
        );

        // kg_access_list: with no kg_collection_access rows, the project's own
        // primary collection is still added implicitly (project always has full
        // access to itself per design doc §1.3 note).
        let kg_list = body
            .get("kg_access_list")
            .and_then(|v| v.as_array())
            .expect("kg_access_list");
        let kg_strs: Vec<&str> = kg_list.iter().filter_map(|v| v.as_str()).collect();
        assert!(kg_strs.contains(&"Myproject_KnowledgeGraph"));

        // codegraph_access_list: own NAME is always present (GAP-CG-1
        // fix 2026-07-14 — was own slug). seed_full_project stamps
        // name="Test Display Name", slug="myproject"; the own entry is
        // now the NAME so it matches what the analyzer wrote.
        let cg_list = body
            .get("codegraph_access_list")
            .and_then(|v| v.as_array())
            .expect("codegraph_access_list");
        let cg_strs: Vec<&str> = cg_list.iter().filter_map(|v| v.as_str()).collect();
        assert!(cg_strs.contains(&"Test Display Name"));
        // The slug must NOT appear (it diverges from the analyzer's
        // write prefix + project filter for a name≠slug project).
        assert!(!cg_strs.contains(&"myproject"));
    }

    /// v0.2.46 Decision C — `development_collection` derives from the
    /// primary KG via suffix-swap `_KnowledgeGraph` → `_Development`,
    /// NOT from a `role='archive'` binding row.
    ///
    /// Reason: pre-v0.2.46 the hub looked for `role='archive'` to fill
    /// this field, but no installer / launcher / migration ever wrote
    /// such a row in the current schema — the value was always empty in
    /// hub responses. The launcher's own `populate()` (in
    /// `project_env_settings.rs`) already derives the dev name from the
    /// project name; the hub was inconsistent. v0.2.46 unifies on the
    /// suffix-swap rule so hub and launcher agree.
    ///
    /// This test seeds a project with ONLY primary + shared (no archive
    /// row) and asserts `development_collection` is still populated
    /// from the primary's basename. The existing
    /// `config_happy_path_returns_full_envelope` test still passes
    /// because the fixture seeds primary too — the archive row it also
    /// seeds becomes irrelevant.
    #[tokio::test]
    async fn config_development_collection_derives_from_primary_kg() {
        let (base, h) = spawn_config_api_hub().await;
        // Seed primary + shared but NOT archive.
        let project_id = "p-no-archive";
        let slug = "myproject";
        let folder = format!("/tmp/test-config-project-{}", project_id);
        seed_project(&h.0, project_id, "Test Display Name", &folder, slug);
        h.0.set_project_kg_binding(
            project_id,
            "primary",
            "MyCustomKG_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();
        h.0.set_project_kg_binding(
            project_id,
            "shared",
            "VibeCodedOrchestrator_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();
        // Codegraph binding required (avoids the test hitting an
        // unrelated 503 from missing codegraph data).
        h.0.set_project_codegraph_binding(
            project_id,
            "MyCustomKG",
            Some("codesage-large-v2"),
            Some(2048),
            None,
            None,
            true,
            &empty_json_obj(),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/{}/config", base, project_id))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        // development_collection MUST be derived from primary via
        // suffix-swap, NOT from a (non-existent) archive row.
        assert_eq!(
            body.get("development_collection").and_then(|v| v.as_str()),
            Some("MyCustomKG_Development"),
            "development_collection must derive from primary KG by \
             suffix-swap _KnowledgeGraph → _Development (Decision C)"
        );
    }

    /// v0.2.46 Decision C edge case — when primary's name does NOT end
    /// with `_KnowledgeGraph` (e.g. an old custom rename), the dev name
    /// falls back to `<sanitized_slug>_Development`, mirroring the
    /// diagrams derivation at line 524.
    #[tokio::test]
    async fn config_development_collection_falls_back_to_slug_for_non_canonical_primary() {
        let (base, h) = spawn_config_api_hub().await;
        let project_id = "p-non-canonical";
        let slug = "weirdproject";
        let folder = format!("/tmp/test-config-project-{}", project_id);
        seed_project(&h.0, project_id, "Weird Project", &folder, slug);
        // Primary name doesn't end with _KnowledgeGraph — non-canonical.
        h.0.set_project_kg_binding(
            project_id,
            "primary",
            "WeirdName_Custom",
            None,
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();
        h.0.set_project_codegraph_binding(
            project_id,
            "Weirdproject",
            Some("codesage-large-v2"),
            Some(2048),
            None,
            None,
            true,
            &empty_json_obj(),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/{}/config", base, project_id))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        // Fallback: sanitize_collection_prefix(slug) + "_Development".
        // For slug "weirdproject" → "Weirdproject" (capitalized first letter).
        assert_eq!(
            body.get("development_collection").and_then(|v| v.as_str()),
            Some("Weirdproject_Development"),
            "non-canonical primary name (no _KnowledgeGraph suffix) should \
             fall back to slug-derived dev name, mirroring the diagrams rule"
        );
    }

    #[tokio::test]
    async fn config_access_matrix_filters_none_rows() {
        // Design doc §1.8 (access-matrix discipline) — rows with
        // access_level='none' must not appear in kg_access_list.
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-deny", "myproject");

        // Grant: read on a peer collection, none on another.
        h.0.kg_set_access("p-deny", "Peer_KnowledgeGraph", "read")
            .unwrap();
        h.0.kg_set_access("p-deny", "Denied_KnowledgeGraph", "none")
            .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-deny/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        let kg_list: Vec<String> = body
            .get("kg_access_list")
            .and_then(|v| v.as_array())
            .expect("kg_access_list")
            .iter()
            .filter_map(|v| v.as_str().map(String::from))
            .collect();

        assert!(
            kg_list.contains(&"Peer_KnowledgeGraph".to_string()),
            "expected Peer_KnowledgeGraph in access list, got: {:?}",
            kg_list
        );
        assert!(
            kg_list.contains(&"Myproject_KnowledgeGraph".to_string()),
            "expected own primary in access list, got: {:?}",
            kg_list
        );
        assert!(
            !kg_list.contains(&"Denied_KnowledgeGraph".to_string()),
            "Denied_KnowledgeGraph (access_level='none') leaked: {:?}",
            kg_list
        );
    }

    #[tokio::test]
    async fn config_codegraph_access_list_resolves_grantor_names() {
        // GAP-CG-1 fix (2026-07-14): the codegraph access list carries
        // grantor NAMES, not slugs. Two projects; project A grants
        // project B read access to A's codegraph. B's resolver response
        // must list A's NAME.
        //
        // GAP-CG-2 regression fixture: A's name ("Project Alpha", two
        // tokens) DIFFERS from its slug ("project-alpha") so a producer
        // that still emitted slugs would fail this assertion — the
        // slug≠name divergence the fix closes is actually exercised.
        // seed_full_project hardcodes name="Test Display Name" for every
        // project, so we seed full projects (bindings → 200 not 503) then
        // override each to a distinct two-token name + hyphenated slug.
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project_named(&h, "proj-a", "Project Alpha", "project-alpha");
        seed_full_project_named(&h, "proj-b", "Project Beta", "project-beta");
        h.0.codegraph_grant("proj-a", "proj-b", "read").unwrap();

        let resp = reqwest::get(format!("{}/projects/proj-b/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let cg_list: Vec<String> = body
            .get("codegraph_access_list")
            .and_then(|v| v.as_array())
            .expect("codegraph_access_list")
            .iter()
            .filter_map(|v| v.as_str().map(String::from))
            .collect();

        // The grantor's NAME (two tokens) and B's own NAME are present.
        assert!(
            cg_list.contains(&"Project Alpha".to_string()),
            "expected grantor NAME 'Project Alpha' in {:?}",
            cg_list
        );
        assert!(cg_list.contains(&"Project Beta".to_string()));
        // The SLUGS must NOT appear — they diverge from the analyzer's
        // write prefix + project filter for a name≠slug project.
        assert!(!cg_list.contains(&"project-alpha".to_string()));
        assert!(!cg_list.contains(&"project-beta".to_string()));

        // Inverse: A's response must NOT contain B's name (no grant the other way).
        let resp_a = reqwest::get(format!("{}/projects/proj-a/config", base))
            .await
            .expect("hub reachable");
        let body_a: serde_json::Value = resp_a.json().await.expect("json body");
        let cg_list_a: Vec<String> = body_a
            .get("codegraph_access_list")
            .and_then(|v| v.as_array())
            .expect("codegraph_access_list")
            .iter()
            .filter_map(|v| v.as_str().map(String::from))
            .collect();
        assert!(cg_list_a.contains(&"Project Alpha".to_string()));
        assert!(!cg_list_a.contains(&"Project Beta".to_string()));
    }

    #[tokio::test]
    async fn config_code_graph_prefix_fallback_uses_canonical_name_not_slug() {
        // GAP-CG-3 fix (2026-07-14): when a project has NO
        // project_codegraph_bindings row (binding-row race / corrupted
        // DB), the /config resolver derives the code-graph prefix from
        // the project NAME via canonical_class_prefix — MATCHING the
        // analyzer's write prefix — NOT the old divergent inline
        // sanitiser over the slug.
        //
        // Name "Client Alpha" → canonical_class_prefix → "ClientAlpha".
        // The old slug fallback ("client-alpha") produced "Client_alpha"
        // (underscore where the analyzer wrote none) → silent 0-results.
        // seed_project_kg_only_no_codegraph_binding inserts the projects
        // row + a primary KG binding (so /config resolves 200 not 503)
        // but NO codegraph binding, so the fallback path fires.
        let (base, h) = spawn_config_api_hub().await;
        seed_project_kg_only_no_codegraph_binding(&h, "p-nobind", "Client Alpha", "client-alpha");

        let resp = reqwest::get(format!("{}/projects/p-nobind/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let prefix = body
            .get("code_graph_collection_prefix")
            .and_then(|v| v.as_str())
            .expect("code_graph_collection_prefix");
        assert_eq!(
            prefix, "ClientAlpha",
            "fallback must derive the code-graph prefix from the NAME via \
             canonical_class_prefix (matches the analyzer's write prefix), \
             not the underscore-inserting slug sanitiser"
        );
        // The old divergent slug-fallback value must NOT be produced.
        assert_ne!(prefix, "Client_alpha");
    }

    #[tokio::test]
    async fn config_code_graph_prefix_fallback_pathological_name_uses_slug() {
        // GAP-CG-3 leave-alone case: when canonical_class_prefix REJECTS
        // the name (pathological — here all-symbol → SanitizesToEmpty /
        // LeadingNonLetter), the resolver falls to the old inline
        // slug-sanitised placeholder (last resort) rather than 500-ing.
        // The slug "sym-proj" sanitises to "Sym_proj".
        let (base, h) = spawn_config_api_hub().await;
        seed_project_kg_only_no_codegraph_binding(&h, "p-patho", "!!!", "sym-proj");

        let resp = reqwest::get(format!("{}/projects/p-patho/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let prefix = body
            .get("code_graph_collection_prefix")
            .and_then(|v| v.as_str())
            .expect("code_graph_collection_prefix");
        // Falls back to the slug-sanitised placeholder (Sym_proj) — the
        // response still resolves; a WARNING was logged to stderr.
        assert_eq!(prefix, "Sym_proj");
    }

    #[tokio::test]
    async fn config_key_filter_returns_single_field_envelope() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-key", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-key/config?key=kg_collection", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        // Single-field envelope shape: {"kg_collection": "..."} with NO other keys.
        let obj = body.as_object().expect("object");
        assert_eq!(obj.len(), 1);
        assert_eq!(
            obj.get("kg_collection").and_then(|v| v.as_str()),
            Some("Myproject_KnowledgeGraph")
        );
    }

    #[tokio::test]
    async fn config_key_filter_with_nested_object_returns_nested() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-nested", "myproject");

        let resp = reqwest::get(format!(
            "{}/projects/p-nested/config?key=embedding_models",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let inner = body.get("embedding_models").expect("nested");
        assert_eq!(
            inner.get("text").and_then(|v| v.as_str()),
            Some("qwen3-embedding:0.6b")
        );
        assert_eq!(
            inner.get("code").and_then(|v| v.as_str()),
            Some("CodeSage-Large-v2")
        );
    }

    #[tokio::test]
    async fn config_key_filter_returns_400_on_empty_key() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-empty-key", "myproject");

        // `?key=` with no value, or `?key= ` (just whitespace), should
        // 400 before any DB read. Note: reqwest URL-encodes the space.
        let resp = reqwest::get(format!("{}/projects/p-empty-key/config?key=", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 400);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("invalid_request")
        );
    }

    #[tokio::test]
    async fn config_key_filter_returns_404_for_unknown_field() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-unknown-key", "myproject");

        let resp = reqwest::get(format!(
            "{}/projects/p-unknown-key/config?key=does_not_exist",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(resp.status(), 404);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("error")
                .and_then(|e| e.get("code"))
                .and_then(|v| v.as_str()),
            Some("field_not_found")
        );
    }

    #[tokio::test]
    async fn config_emits_retrieval_tuning_defaults_when_file_missing() {
        // v0.2.22 Item #13. When <vct_root_dir>/retrieval-tuning.toml
        // is absent, the resolver returns the calibrated defaults from
        // knowledge/concepts/score-driven-retrieval-tiers.md.
        //
        // VCT_STATE_DIR is process-wide. `state_dir_guard()` takes the
        // workspace-wide GLOBAL_ENV_MUTEX, points the var at a fresh
        // (guaranteed-empty) tempdir BEFORE the hub is spawned, and
        // restores the PRIOR value when the guard drops.
        let _tmp = vct_launcher_core::test_env::state_dir_guard();

        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-tuning-default", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-tuning-default/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let rt = body
            .get("retrieval_tuning")
            .expect("retrieval_tuning present");

        // Defaults from score-driven-retrieval-tiers.md. The deprecated
        // code_graph_score_floor (superseded by the code-graph post-rerank
        // floor) stays in the answer at its old default: external contract.
        assert!(
            (rt.get("code_graph_score_floor")
                .and_then(|v| v.as_f64())
                .unwrap()
                - 0.35)
                .abs()
                < 1e-9
        );
        assert!(
            (rt.get("kg_tier_min_arctic")
                .and_then(|v| v.as_f64())
                .unwrap()
                - 0.30)
                .abs()
                < 1e-9
        );
        assert!((rt.get("kg_tier_min").and_then(|v| v.as_f64()).unwrap() - 0.42).abs() < 1e-9);
        assert!(
            (rt.get("kg_tier_single_chunk")
                .and_then(|v| v.as_f64())
                .unwrap()
                - 0.55)
                .abs()
                < 1e-9
        );
        assert!(
            (rt.get("kg_tier_three_chunks")
                .and_then(|v| v.as_f64())
                .unwrap()
                - 0.65)
                .abs()
                < 1e-9
        );
        assert!((rt.get("kg_tier_full").and_then(|v| v.as_f64()).unwrap() - 0.75).abs() < 1e-9);
    }

    #[tokio::test]
    async fn config_emits_retrieval_tuning_from_disk() {
        // v0.2.22 Item #13. When <vct_root_dir>/retrieval-tuning.toml
        // exists with valid values, the resolver returns those values
        // verbatim (no defaulting / no clamping).
        let tmp = vct_launcher_core::test_env::state_dir_guard();
        std::fs::write(
            tmp.path().join("retrieval-tuning.toml"),
            "\
code_graph_score_floor = 0.4
kg_tier_min = 0.5
kg_tier_single_chunk = 0.6
kg_tier_three_chunks = 0.7
kg_tier_full = 0.8
kg_tier_full_arctic = 0.7
",
        )
        .unwrap();

        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-tuning-custom", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-tuning-custom/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let rt = body
            .get("retrieval_tuning")
            .expect("retrieval_tuning present");

        // A pre-v0.2.114 value in the file is ignored: the deprecated field
        // is always answered with its old default.
        assert!(
            (rt.get("code_graph_score_floor")
                .and_then(|v| v.as_f64())
                .unwrap()
                - 0.35)
                .abs()
                < 1e-9
        );
        assert!((rt.get("kg_tier_min").and_then(|v| v.as_f64()).unwrap() - 0.5).abs() < 1e-9);
        assert!((rt.get("kg_tier_full").and_then(|v| v.as_f64()).unwrap() - 0.8).abs() < 1e-9);
        assert!(
            (rt.get("kg_tier_full_arctic")
                .and_then(|v| v.as_f64())
                .unwrap()
                - 0.7)
                .abs()
                < 1e-9
        );
        // An arctic key absent from the file reads as its default.
        assert!(
            (rt.get("kg_tier_min_arctic")
                .and_then(|v| v.as_f64())
                .unwrap()
                - 0.30)
                .abs()
                < 1e-9
        );
    }

    #[tokio::test]
    async fn config_key_filter_returns_retrieval_tuning() {
        // Single-field filter on the new nested object must return the
        // whole RetrievalTuning struct (the resolver's ?key= filter
        // operates on top-level fields and returns nested objects as-is).
        let _tmp = vct_launcher_core::test_env::state_dir_guard();

        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-key-tuning", "myproject");

        let resp = reqwest::get(format!(
            "{}/projects/p-key-tuning/config?key=retrieval_tuning",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let obj = body.as_object().expect("object");
        assert_eq!(obj.len(), 1);
        let nested = obj.get("retrieval_tuning").expect("nested");
        assert!((nested.get("kg_tier_min").and_then(|v| v.as_f64()).unwrap() - 0.42).abs() < 1e-9);
    }

    #[tokio::test]
    async fn config_response_carries_schema_version_field() {
        // v0.2.22 Item #2 — forward-compat anchor. Every successful
        // resolver response MUST carry `schema_version` so a future
        // client paired with an older hub (or a hub paired with an
        // older client) can degrade with a one-line warning rather
        // than silently mis-parsing. Pinned to 1 at v0.2.21/v0.2.22;
        // bumps go through the comment block at the top of this
        // file AND `RESOLVER_PROTOCOL_VERSION` in
        // `vco_lib/project_config.py`.
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-schema", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-schema/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        assert_eq!(
            body.get("schema_version").and_then(|v| v.as_u64()),
            Some(RESOLVER_PROTOCOL_VERSION as u64),
            "schema_version must be present and equal to RESOLVER_PROTOCOL_VERSION; \
             body={}",
            body,
        );
    }

    #[tokio::test]
    async fn config_key_filter_returns_schema_version() {
        // `?key=schema_version` is a single-field filter on the new
        // top-level field — must work the same as any other top-
        // level field. Useful for a future client that wants to
        // probe just the version before deciding which fields to
        // ask for.
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-schema-key", "myproject");

        let resp = reqwest::get(format!(
            "{}/projects/p-schema-key/config?key=schema_version",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let obj = body.as_object().expect("object");
        assert_eq!(obj.len(), 1);
        assert_eq!(
            obj.get("schema_version").and_then(|v| v.as_u64()),
            Some(RESOLVER_PROTOCOL_VERSION as u64),
        );
    }

    #[test]
    fn sanitize_diagrams_class_prefix_matches_python_canonical_rule() {
        // v0.2.34 cr-b2 (2026-05-25): rule is now Python's canonical
        // `vco_lib.project_init.sanitize_for_weaviate_class` (split on
        // any non-alphanumeric run, PascalCase each part, concatenate).
        // Replaces the pre-cr-b2 underscore-replace algorithm that
        // diverged from the indexer's writer-side naming for any
        // non-alphanumeric input. Cross-language parity for the wider
        // input set is pinned by `diagrams_class_name_parity_with_python_fixture`
        // (below, in this same `mod tests`) against the shared JSON fixture.

        // All-alphanumeric inputs (round-trip unchanged — these passed
        // pre-cr-b2 too, but are pinned here as smoke).
        assert_eq!(sanitize_diagrams_class_prefix("Foo"), "Foo");
        assert_eq!(sanitize_diagrams_class_prefix("foo"), "Foo");
        assert_eq!(sanitize_diagrams_class_prefix("VCODev"), "VCODev");
        assert_eq!(sanitize_diagrams_class_prefix("MyProject"), "MyProject");

        // Non-alphanumeric inputs (THE bug being fixed — these are the
        // cases pre-cr-b2 returned divergent results for, silently
        // breaking cross-project diagrams visibility).
        assert_eq!(sanitize_diagrams_class_prefix("Foo Bar"), "FooBar");
        assert_eq!(sanitize_diagrams_class_prefix("foo-bar"), "FooBar");
        assert_eq!(sanitize_diagrams_class_prefix("My_Project"), "MyProject");
        assert_eq!(
            sanitize_diagrams_class_prefix("my-project_v2"),
            "MyProjectV2"
        );
        assert_eq!(sanitize_diagrams_class_prefix("Foo.Bar"), "FooBar");
        assert_eq!(sanitize_diagrams_class_prefix("Foo--Bar"), "FooBar");
        assert_eq!(
            sanitize_diagrams_class_prefix("  spaced  out  "),
            "SpacedOut"
        );
        assert_eq!(
            sanitize_diagrams_class_prefix("Foo Bar 2026-05-25"),
            "FooBar20260525"
        );

        // Empty / all-symbol / leading-digit → fallback "vct" (Weaviate
        // uppercases first char on POST regardless).
        assert_eq!(sanitize_diagrams_class_prefix(""), "vct");
        assert_eq!(sanitize_diagrams_class_prefix("---"), "vct");
        assert_eq!(sanitize_diagrams_class_prefix("!!!"), "vct");
        assert_eq!(sanitize_diagrams_class_prefix("..."), "vct");
        assert_eq!(sanitize_diagrams_class_prefix("12_project"), "vct");
        assert_eq!(sanitize_diagrams_class_prefix("123abc"), "vct");

        // Unicode: non-ASCII chars are treated as separators (matches
        // Python's `[^A-Za-z0-9]+` behaviour). `étude` → `["tude"]` →
        // `"Tude"` (the `é` is stripped). Documented as expected
        // behaviour in both the Python canonical and this port.
        assert_eq!(sanitize_diagrams_class_prefix("étude"), "Tude");
        assert_eq!(sanitize_diagrams_class_prefix("α-beta"), "Beta");

        // Inputs with only leading/trailing non-alnum still have valid
        // surviving parts — `_only_` → `["only"]` → `"Only"` (NOT
        // fallback — there's a valid PascalCase result).
        assert_eq!(sanitize_diagrams_class_prefix("_only_"), "Only");

        // Idempotency: sanitiser output must be a fixed point.
        for input in &["FooBar", "VCODev", "MyProject", "MyProjectV2"] {
            let once = sanitize_diagrams_class_prefix(input);
            let twice = sanitize_diagrams_class_prefix(&once);
            assert_eq!(once, twice, "Not idempotent for {:?}", input);
        }
    }

    /// Cross-language parity test: load the shared JSON fixture (also
    /// consumed by ``tests/test_diagrams_class_name_parity.py`` on the
    /// Python side) and assert that the Rust sanitiser produces the
    /// EXACT same output for every fixture row.
    ///
    /// Mechanism choice: in-process fixture-driven assertion. Cheaper
    /// than the alternative (spinning up a cargo run binary or a full
    /// end-to-end seed-project-and-read-back-from-DB test), and the
    /// pure-function nature of ``sanitize_diagrams_class_prefix`` means
    /// we don't gain anything from going through the DB layer for this
    /// particular parity check (the access-list code path already has
    /// its own integration test that hits the DB).
    ///
    /// Fixture path resolution: ``CARGO_MANIFEST_DIR`` at test time is
    /// ``<repo>/launcher/src-tauri/vct-hub/``. The fixture lives at
    /// ``<repo>/tests/fixtures/diagrams_class_name_parity.json`` —
    /// three ``parent()`` calls to climb out of ``vct-hub/src-tauri/launcher/``.
    #[test]
    fn diagrams_class_name_parity_with_python_fixture() {
        use std::path::PathBuf;

        #[derive(serde::Deserialize)]
        struct Fixture {
            #[serde(rename = "_format_version", default)]
            format_version: u32,
            cases: Vec<(String, String)>,
            fallback_cases: Vec<(String, String)>,
            unicode_cases: Vec<(String, String)>,
        }

        let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        // <vct-hub> -> <src-tauri> -> <launcher> -> <repo>
        let repo_root = manifest_dir
            .parent()
            .and_then(|p| p.parent())
            .and_then(|p| p.parent())
            .expect("CARGO_MANIFEST_DIR doesn't have three parents — unexpected build layout");

        let fixture_path = repo_root
            .join("tests")
            .join("fixtures")
            .join("diagrams_class_name_parity.json");
        assert!(
            fixture_path.exists(),
            "Parity fixture missing: {} — this file is shared with \
             tests/test_diagrams_class_name_parity.py",
            fixture_path.display(),
        );

        let raw = std::fs::read_to_string(&fixture_path)
            .unwrap_or_else(|e| panic!("read fixture {}: {}", fixture_path.display(), e));
        let fix: Fixture = serde_json::from_str(&raw)
            .unwrap_or_else(|e| panic!("parse fixture {}: {}", fixture_path.display(), e));

        assert_eq!(
            fix.format_version, 1,
            "Fixture _format_version != 1 — Python parity test may not \
             know how to parse this version; coordinate the bump across \
             both sides",
        );

        let mut failures: Vec<String> = Vec::new();
        let all = fix
            .cases
            .iter()
            .chain(fix.fallback_cases.iter())
            .chain(fix.unicode_cases.iter());
        for (input, expected) in all {
            let actual = sanitize_diagrams_class_prefix(input);
            if actual != *expected {
                failures.push(format!(
                    "  sanitize_diagrams_class_prefix({:?}) = {:?}, fixture says {:?}",
                    input, actual, expected,
                ));
            }
        }

        assert!(
            failures.is_empty(),
            "Rust diagrams sanitiser diverges from fixture in {} case(s):\n{}\n\
             If this divergence is intentional, update the fixture, the \
             Python canonical (vco_lib.project_init.sanitize_for_weaviate_class), \
             AND the Python MCP fallback (claude_mcp_servers/weaviate_mcp/server.py::\
             _sanitize_collection_prefix) in the same commit.",
            failures.len(),
            failures.join("\n"),
        );
    }

    /// (v0.2.102: the route-level diagrams_access_list tests that used to
    /// pin this sanitiser end-to-end were removed with the field; the
    /// unit pins below stay — the naming rule keeps recognising existing
    /// user `_Diagrams` collections.)

    #[tokio::test]
    async fn config_ignores_the_retired_per_project_pick() {
        // v0.2.102 W6-J: a RETIRED per-project pick (value + source=user, what
        // the removed Settings-tab picker wrote) no longer overrides the
        // global profile — the hub answers the machine default. Red against
        // the v0.2.71 cascade, which returned the sticky pick verbatim.
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-openai", "myproject");
        h.0.set_setting(
            "p-openai",
            "orchestrator-core",
            "active_embedding",
            &serde_json::Value::String("openai".to_string()),
        )
        .unwrap();
        h.0.set_setting(
            "p-openai",
            "orchestrator-core",
            "active_embedding_source",
            &serde_json::Value::String("user".to_string()),
        )
        .unwrap();
        h.0.set_setting(
            "p-openai",
            "orchestrator-core",
            "shared_kg_write_disabled",
            &serde_json::Value::Bool(true),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-openai/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("active_embedding").and_then(|v| v.as_str()),
            Some("qwen3"),
            "one global profile — the retired per-project pick is not read"
        );
        assert_eq!(
            body.get("shared_kg_write_disabled")
                .and_then(|v| v.as_bool()),
            Some(true)
        );
    }

    /// v0.2.71 T-B-emb — BRIDGE (B1): a non-user project's hub resolve
    /// reads the machine-global app_state[embedding.active_profile], so a
    /// GUI/Identity-tab write reaches the hub-read path (no Defect-D
    /// disagreement). Here: NO per-project user pick, global=arctic.
    #[tokio::test]
    async fn config_active_embedding_bridges_global_app_state() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-bridge", "bridgeproj");
        // GUI Identity-tab style global write.
        h.0.app_state_set("embedding.active_profile", "arctic")
            .unwrap();
        // No per-project active_embedding row at all → inherit global.

        let resp = reqwest::get(format!("{}/projects/p-bridge/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("active_embedding").and_then(|v| v.as_str()),
            Some("arctic"),
            "non-user project must inherit the global app_state profile (B1 bridge)"
        );
    }

    /// v0.2.72 R1 (F5 residual) — the hub resolver honors the explicit
    /// GUI override `app_state[shared_kg.collection_name]` as Priority 1,
    /// beating the project's own `role='shared'` binding row. Pre-R1 the
    /// hub ignored the override entirely, so a SharedKgPicker pick made
    /// the hub disagree with the Rust `populate()` (which honored it) and
    /// with the Python projection (fixed in the same change).
    // ── v0.2.92 W12 Task 2: `probe_state` — "I could not check" ─────────
    //
    // `warnings` can only say "this is broken". The four tests below pin the
    // distinction it could NOT express: healthy vs unverifiable.

    /// THE decisive assertion. Same four configured names, two probe
    /// outcomes: everything present, and nothing checkable. Both produce ZERO
    /// warnings — that is correct and unavoidable (probe failure must never be
    /// reported as absence) and is exactly why a client needed a second
    /// channel. `probe_state` must make the two payloads differ.
    #[test]
    fn probe_state_distinguishes_healthy_from_unverifiable() {
        let all_present = probe_collections(
            "P_KnowledgeGraph",
            "P_Development",
            "Shared_KnowledgeGraph",
            Some("P"),
            |_| Some(true),
        );
        let cannot_check = probe_collections(
            "P_KnowledgeGraph",
            "P_Development",
            "Shared_KnowledgeGraph",
            Some("P"),
            |_| None,
        );

        assert!(all_present.warnings.is_empty());
        assert!(
            cannot_check.warnings.is_empty(),
            "probe failure must never warn — probe failure is not evidence of \
             absence"
        );
        assert_ne!(
            all_present.state, cannot_check.state,
            "with warnings identical (both empty), probe_state is the ONLY \
             thing that can tell a client 'all four exist' from 'I could not \
             check any of them'. If these ever compare equal the silent \
             degradation is back."
        );
        assert_eq!(all_present.state.kg_collection, "present");
        assert_eq!(all_present.state.development_collection, "present");
        assert_eq!(all_present.state.shared_kg_collection, "present");
        assert_eq!(all_present.state.code_graph_collection_prefix, "present");
        assert_eq!(cannot_check.state.kg_collection, "unchecked");
        assert_eq!(cannot_check.state.development_collection, "unchecked");
        assert_eq!(cannot_check.state.shared_kg_collection, "unchecked");
        assert_eq!(cannot_check.state.code_graph_collection_prefix, "unchecked");
    }

    /// A leg with nothing configured is `not_configured`, never `absent` —
    /// there is no class to be missing. Includes the code-graph leg's own
    /// version of "unconfigured": NO binding row, where the served prefix is a
    /// name-derived fallback whose classes are absent by design.
    #[test]
    fn probe_state_marks_unconfigured_legs() {
        // A probe that would answer "absent" for anything it is asked about —
        // so a leg reported `not_configured` PROVES it was never asked.
        let r = probe_collections("", "", "", None, |_| Some(false));
        assert_eq!(r.state.kg_collection, "not_configured");
        assert_eq!(r.state.development_collection, "not_configured");
        assert_eq!(r.state.shared_kg_collection, "not_configured");
        assert_eq!(
            r.state.code_graph_collection_prefix, "not_configured",
            "no codegraph BINDING row → the served prefix is a fallback; \
             reporting it absent would fire for every fresh project"
        );
        assert!(
            r.warnings.is_empty(),
            "an unconfigured field is not a phantom: {:?}",
            r.warnings
        );
    }

    /// `warnings` and `probe_state` are built in ONE pass, so the invariant
    /// "a leg warns IFF its state is absent" is structural. Pin it, because a
    /// future editor adding a leg to one output and not the other is exactly
    /// how the shared-KG leg went missing for a release in the first place.
    #[test]
    fn probe_state_absent_is_exactly_the_warning_set() {
        // Only the shared KG is missing — the re-pointed-install phantom.
        let r = probe_collections(
            "P_KnowledgeGraph",
            "P_Development",
            "VibeCodedOrchestrator_KnowledgeGraph",
            Some("P"),
            |c| Some(c != "VibeCodedOrchestrator_KnowledgeGraph"),
        );
        assert_eq!(r.state.shared_kg_collection, "absent");
        assert_eq!(r.state.kg_collection, "present");
        assert_eq!(r.state.development_collection, "present");
        assert_eq!(r.state.code_graph_collection_prefix, "present");
        assert_eq!(r.warnings.len(), 1, "{:?}", r.warnings);
        assert!(r.warnings[0].starts_with("shared_kg_collection "));

        // And the inverse direction: every absent leg produces a warning.
        let all_gone = probe_collections(
            "P_KnowledgeGraph",
            "P_Development",
            "Shared_KnowledgeGraph",
            Some("P"),
            |_| Some(false),
        );
        assert_eq!(all_gone.warnings.len(), 4, "{:?}", all_gone.warnings);
        for state in [
            all_gone.state.kg_collection,
            all_gone.state.development_collection,
            all_gone.state.shared_kg_collection,
            all_gone.state.code_graph_collection_prefix,
        ] {
            assert_eq!(state, "absent");
        }
    }

    /// Wire-level: the field is ALWAYS serialized (unlike `warnings`, which is
    /// skipped when empty) and is fetchable via `?key=`. A field that vanished
    /// on a healthy install would reintroduce the ambiguity it exists to
    /// remove.
    #[tokio::test]
    async fn config_response_always_carries_probe_state() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-probe", "probeproj");

        let body: serde_json::Value = reqwest::get(format!("{}/projects/p-probe/config", base))
            .await
            .expect("hub reachable")
            .json()
            .await
            .expect("json body");

        let st = body
            .get("probe_state")
            .and_then(|v| v.as_object())
            .expect("probe_state present on every successful resolve");
        for leg in [
            "kg_collection",
            "development_collection",
            "shared_kg_collection",
            "code_graph_collection_prefix",
        ] {
            let v = st.get(leg).and_then(|v| v.as_str()).unwrap_or("");
            assert!(
                ["present", "absent", "unchecked", "not_configured"].contains(&v),
                "probe_state.{} carried an unknown value {:?}",
                leg,
                v
            );
        }
        // Deliberately NO assertion on WHICH state each leg carries. This
        // test hub talks to whatever `WEAVIATE_URL` resolves to, so the
        // outcome depends on the developer's machine — pinning "unchecked"
        // here passed on a laptop with Weaviate down and failed the moment it
        // was up, which is precisely the de-hermeticised gate this repo has
        // been bitten by. The OUTCOMES are pinned hermetically against the
        // pure `probe_collections` above; what only an end-to-end resolve can
        // prove is that the field is wired into the payload at all.
        //
        // The one outcome assertion that IS hermetic is a RELATIONSHIP: any
        // leg that warned must read `absent`, whatever the machine's Weaviate
        // happens to be doing.
        for w in body
            .get("warnings")
            .and_then(|v| v.as_array())
            .map(|a| a.as_slice())
            .unwrap_or(&[])
        {
            let text = w.as_str().unwrap_or("");
            let leg = text.split_whitespace().next().unwrap_or("");
            assert_eq!(
                st.get(leg).and_then(|v| v.as_str()),
                Some("absent"),
                "warning {:?} names leg {:?}, whose probe_state must be \
                 'absent' — the two outputs come from one pass and may never \
                 disagree",
                text,
                leg
            );
        }

        // `?key=probe_state` returns the nested object.
        let single: serde_json::Value =
            reqwest::get(format!("{}/projects/p-probe/config?key=probe_state", base))
                .await
                .expect("hub reachable")
                .json()
                .await
                .expect("json body");
        assert!(single.get("probe_state").is_some(), "{:?}", single);
    }

    /// v0.2.92 W12 Task 3 — CROSS-CRATE parity for the shared-KG resolver.
    ///
    /// The launcher's two copies were collapsed into one
    /// (`project_state_populate::shared_kg_binding::resolve_shared_kg_collection`).
    /// This crate cannot call it: `vct-hub` depends on `vct-launcher-core`
    /// only, never on the launcher binary crate — a real boundary, not
    /// laziness. So the third implementation stays, pinned BEHAVIOURALLY: the
    /// truth table below is asserted verbatim on both sides, against the same
    /// `vct_launcher_core::db::Db`. Its twin is
    /// `shared_kg_binding::tests::shared_resolution_truth_table`. Change one,
    /// the other goes red.
    #[test]
    fn shared_resolution_truth_table_matches_launcher() {
        // Row 1: nothing recorded → None (never a guessed constant; the hub
        // serves "" and the phantom leg treats that as not_configured).
        let db = Db::open_in_memory().unwrap();
        assert_eq!(resolve_shared_kg_from_orchestrator_root(&db), None);

        // Row 2: an orchestrator-root row with NO primary binding → still None.
        seed_project(
            &db,
            "root-id",
            "VibeCoded Orchestrator",
            "/tmp/vct-parity-root",
            "orchestrator-root",
        );
        assert_eq!(resolve_shared_kg_from_orchestrator_root(&db), None);

        // Row 3: the orchestrator-root PRIMARY binding is the answer.
        db.set_project_kg_binding(
            "root-id",
            "primary",
            "VCODev_KnowledgeGraph",
            None,
            None,
            None,
            &serde_json::Value::Null,
        )
        .unwrap();
        assert_eq!(
            resolve_shared_kg_from_orchestrator_root(&db).as_deref(),
            Some("VCODev_KnowledgeGraph"),
        );

        // Row 4: an EMPTY collection_name is not an answer. Written through
        // raw SQL because the row writer will not produce one — the filter is
        // a guard against a hand-edited DB, and a guard nobody tests is a
        // guard that gets "simplified" away.
        {
            let guard = db.lock();
            guard
                .execute(
                    "UPDATE project_kg_bindings SET collection_name = '' \
                     WHERE project_id = 'root-id' AND role = 'primary'",
                    [],
                )
                .unwrap();
        }
        assert_eq!(resolve_shared_kg_from_orchestrator_root(&db), None);

        // NOTE the asymmetry with the launcher twin: this leg-2 helper does
        // NOT read `app_state[shared_kg.collection_name]` (leg 1) — the hub
        // applies that override at its own call site, before falling through
        // here, while the launcher's SSOT bundles both legs. The two agree on
        // everything leg 2 owns, which is what this table covers; leg 1's
        // priority is pinned separately on each side
        // (`config_shared_kg_honors_app_state_override` here,
        // `resolution_prefers_app_state_override_then_orchestrator_root`
        // there).
    }

    #[tokio::test]
    async fn config_shared_kg_honors_app_state_override() {
        let (base, h) = spawn_config_api_hub().await;
        // seed_full_project seeds a role='shared' binding at the
        // canonical name — the override must beat it.
        seed_full_project(&h, "p-skg-ovr", "skgovr");
        h.0.app_state_set("shared_kg.collection_name", "TeamWide_KnowledgeGraph")
            .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-skg-ovr/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("shared_kg_collection").and_then(|v| v.as_str()),
            Some("TeamWide_KnowledgeGraph"),
            "non-empty app_state[shared_kg.collection_name] must win over \
             the project's own shared binding row (Priority 1, matching \
             populate() + config_projection.py)"
        );
    }

    /// v0.2.72 R1 — an EMPTY app_state override is ignored (falls back to
    /// the binding-role resolution), mirroring `populate()`'s
    /// `.filter(|s| !s.is_empty())` semantics: an empty override must not
    /// blank the read path.
    #[tokio::test]
    async fn config_shared_kg_empty_override_falls_back_to_binding() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-skg-empty", "skgempty");
        h.0.app_state_set("shared_kg.collection_name", "").unwrap();

        let resp = reqwest::get(format!("{}/projects/p-skg-empty/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("shared_kg_collection").and_then(|v| v.as_str()),
            Some("VibeCodedOrchestrator_KnowledgeGraph"),
            "empty override must fall back to the role='shared' binding row"
        );
    }

    /// v0.2.71 T-B-emb — auto-seeded-qwen3 case: a legacy per-project value
    /// row with NO source marker INHERITS the global default rather than
    /// pinning its stored (auto-stamped) qwen3 value.
    #[tokio::test]
    async fn config_active_embedding_legacy_no_marker_inherits_global() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-legacy", "legacyproj");
        // Global hardware pick is arctic.
        h.0.app_state_set("default_text_embedding", "snowflake-arctic-embed2:latest")
            .unwrap();
        // Legacy backfill stamped qwen3 with NO source marker.
        h.0.set_setting(
            "p-legacy",
            "orchestrator-core",
            "active_embedding",
            &serde_json::Value::String("qwen3".to_string()),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-legacy/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("active_embedding").and_then(|v| v.as_str()),
            Some("arctic"),
            "legacy no-marker row must inherit the global default (auto-qwen3 fix)"
        );
    }

    /// v0.2.71 T-B-emb — source=auto explicitly inherits global, not its
    /// stored value.
    #[tokio::test]
    async fn config_active_embedding_source_auto_inherits_global() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-auto", "autoproj");
        h.0.app_state_set("embedding.active_profile", "openai")
            .unwrap();
        h.0.set_setting(
            "p-auto",
            "orchestrator-core",
            "active_embedding",
            &serde_json::Value::String("qwen3".to_string()),
        )
        .unwrap();
        h.0.set_setting(
            "p-auto",
            "orchestrator-core",
            "active_embedding_source",
            &serde_json::Value::String("auto".to_string()),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-auto/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("active_embedding").and_then(|v| v.as_str()),
            Some("openai"),
            "source=auto must inherit the global default, not pin stored qwen3"
        );
    }

    /// v0.2.40 R2 — RL flag exposure (defaults branch).
    ///
    /// A project with no rows in ``module_settings`` for the
    /// ``vct-rl-reranker`` module must read back all three flags as
    /// ``false``. This mirrors :func:`get_bool_flag` in
    /// ``launcher/src-tauri/src/commands/rl_settings.rs`` (line 101):
    /// the setter's getter uses ``unwrap_or(false)`` on a missing
    /// row, and the hub's response surface MUST agree with that
    /// contract — otherwise the in-container reader would see a
    /// different default than the launcher's own admin code.
    #[tokio::test]
    async fn config_emits_rl_flag_defaults_when_module_settings_empty() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-rl-defaults", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-rl-defaults/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        // All three flags present and false (no DB rows → unwrap_or(false)).
        assert_eq!(
            body.get("rl_use_global").and_then(|v| v.as_bool()),
            Some(false),
            "rl_use_global default must be false; body={}",
            body,
        );
        assert_eq!(
            body.get("rl_online_training_disabled")
                .and_then(|v| v.as_bool()),
            Some(false),
            "rl_online_training_disabled default must be false; body={}",
            body,
        );
        assert_eq!(
            body.get("rl_global_training_source_flag")
                .and_then(|v| v.as_bool()),
            Some(false),
            "rl_global_training_source_flag default must be false; body={}",
            body,
        );
    }

    /// v0.2.40 R2 — RL flag exposure (set → fetch round-trip).
    ///
    /// Writing each flag via ``set_setting`` under
    /// ``module_id = "vct-rl-reranker"`` (the exact path the GUI
    /// setter commands take — see ``rl_settings.rs::set_bool_flag``)
    /// must surface that value in the resolver response. Each flag
    /// lives at its own row, so independent writes do not collide.
    /// This is the core regression guard: without this assertion, a
    /// rename of the canonical key strings ("rl_use_global" etc.)
    /// would silently break the contract between the launcher's
    /// setters and the hub's reader.
    #[tokio::test]
    async fn config_emits_rl_flags_from_module_settings() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-rl-set", "myproject");

        // Mirror the GUI setter path exactly: module_id is the literal
        // "vct-rl-reranker" string, keys are the canonical names. Two
        // flags true + one false demonstrates per-row independence.
        h.0.set_setting(
            "p-rl-set",
            "vct-rl-reranker",
            "rl_use_global",
            &serde_json::Value::Bool(true),
        )
        .unwrap();
        h.0.set_setting(
            "p-rl-set",
            "vct-rl-reranker",
            "rl_online_training_disabled",
            &serde_json::Value::Bool(false),
        )
        .unwrap();
        h.0.set_setting(
            "p-rl-set",
            "vct-rl-reranker",
            "rl_global_training_source_flag",
            &serde_json::Value::Bool(true),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-rl-set/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        assert_eq!(
            body.get("rl_use_global").and_then(|v| v.as_bool()),
            Some(true),
        );
        assert_eq!(
            body.get("rl_online_training_disabled")
                .and_then(|v| v.as_bool()),
            Some(false),
        );
        assert_eq!(
            body.get("rl_global_training_source_flag")
                .and_then(|v| v.as_bool()),
            Some(true),
        );
    }

    /// v0.2.40 R2 — single-field filter access on the new RL flags.
    /// The ``?key=`` filter operates on top-level fields by serde, so
    /// the additive RL flags fall out of the generic path automatically
    /// — but pin the contract anyway so a future struct refactor that
    /// nests them (don't!) would surface here loudly.
    #[tokio::test]
    async fn config_key_filter_returns_rl_use_global() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-rl-key", "myproject");
        h.0.set_setting(
            "p-rl-key",
            "vct-rl-reranker",
            "rl_use_global",
            &serde_json::Value::Bool(true),
        )
        .unwrap();

        let resp = reqwest::get(format!(
            "{}/projects/p-rl-key/config?key=rl_use_global",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let obj = body.as_object().expect("object");
        assert_eq!(obj.len(), 1);
        assert_eq!(
            obj.get("rl_use_global").and_then(|v| v.as_bool()),
            Some(true)
        );
    }

    /// v0.2.49 Stream B — RL Reranker per-project enable toggle.
    ///
    /// A project with no row in ``module_settings`` for
    /// ``vct-rl-reranker / enabled_for_project`` (and no host-wide row)
    /// reads back as `false`: v0.2.100 (owner 2026-10-01) — RL scoring
    /// stays inactive until the model is trained, so "nothing set
    /// anywhere" is OFF for this module. (Every OTHER module keeps the
    /// fail-open `true`: `module_enable_system_default`.) The license gate
    /// still sits in front of this on the MCP side.
    #[tokio::test]
    async fn config_emits_rl_reranker_enabled_default_false() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-rl-enable-default", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-rl-enable-default/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("rl_reranker_enabled_for_project")
                .and_then(|v| v.as_bool()),
            Some(false),
            "default missing-row must read false (RL off until trained); body={}",
            body,
        );
    }

    /// v0.2.49 Stream B — write → fetch round-trip for the RL enable
    /// toggle. Setting `false` via the canonical key flips the response;
    /// flipping back to `true` flips it again. Pins the contract between
    /// the Tauri setter (`module_set_enabled_for_project`) and the hub
    /// reader so a key-rename on one side immediately fails here.
    #[tokio::test]
    async fn config_emits_rl_reranker_enabled_from_module_settings() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-rl-enable-set", "myproject");

        // Disable the RL reranker for this project.
        h.0.module_set_enabled_for_project("p-rl-enable-set", "vct-rl-reranker", false)
            .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-rl-enable-set/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("rl_reranker_enabled_for_project")
                .and_then(|v| v.as_bool()),
            Some(false),
            "explicit disable must surface; body={}",
            body,
        );

        // Re-enable. v0.2.106 (owner 2026-11-12, opt-in): the shipped RL
        // scoring lock is lifted, so the SERVED field follows the user's
        // explicit per-project `true`; a set lock would still force it off
        // (`rl_scoring_enabled_with_lock`).
        h.0.module_set_enabled_for_project("p-rl-enable-set", "vct-rl-reranker", true)
            .unwrap();
        h.0.module_set_global_enabled("vct-rl-reranker", true)
            .unwrap();
        let resp = reqwest::get(format!("{}/projects/p-rl-enable-set/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert!(
            vct_launcher_core::rl_scoring_lock::rl_scoring_lock().is_none(),
            "ships unlocked"
        );
        assert_eq!(
            body.get("rl_reranker_enabled_for_project")
                .and_then(|v| v.as_bool()),
            Some(true),
            "unlocked: the user's explicit true row turns scoring on; body={}",
            body,
        );
        assert!(
            !h.0.rl_scoring_enabled_with_lock("p-rl-enable-set", Some("locked"))
                .unwrap(),
            "a set lock still wins over the row",
        );
    }

    /// v0.2.106 (owner ruling 2026-11-12): with nothing chosen, the SERVED
    /// field follows the bundled weights for the active profile — ON with a
    /// trained model bundled, OFF without; the user's explicit OFF still
    /// wins. (The bundled answer is injected per thread; the real decision
    /// is `vco_lib/rl_scoring_default.py`.)
    #[tokio::test]
    async fn config_serves_the_bundled_weights_default_when_nothing_is_chosen() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-rl-bundled", "myproject");
        let get = || async {
            let body: serde_json::Value =
                reqwest::get(format!("{}/projects/p-rl-bundled/config", base))
                    .await
                    .expect("hub reachable")
                    .json()
                    .await
                    .expect("json body");
            body.get("rl_reranker_enabled_for_project")
                .and_then(|v| v.as_bool())
        };
        {
            let _g = vct_launcher_core::rl_scoring_default::override_bundled_model_for_thread(true);
            assert_eq!(
                get().await,
                Some(true),
                "trained model bundled => default on"
            );
        }
        {
            let _g =
                vct_launcher_core::rl_scoring_default::override_bundled_model_for_thread(false);
            assert_eq!(get().await, Some(false), "no trained model => default off");
        }
        h.0.module_set_enabled_for_project("p-rl-bundled", "vct-rl-reranker", false)
            .unwrap();
        let _g = vct_launcher_core::rl_scoring_default::override_bundled_model_for_thread(true);
        assert_eq!(
            get().await,
            Some(false),
            "explicit off beats the bundled default"
        );
    }

    /// v0.2.52 V52-AD — global-default cascade. When NO per-project row
    /// exists for `(project, vct-rl-reranker, enabled_for_project)`, the
    /// resolver must fall back to the global row (`project_id IS NULL`).
    #[tokio::test]
    async fn config_falls_back_to_global_rl_reranker_default() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-rl-global", "myproject");

        // Step 1: no per-project row, no global row → the RL reranker's
        // system default: the bundled-weights default, OFF while no trained
        // model ships (v0.2.106; other modules stay fail-open).
        let _no_model =
            vct_launcher_core::rl_scoring_default::override_bundled_model_for_thread(false);
        let resp = reqwest::get(format!("{}/projects/p-rl-global/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("rl_reranker_enabled_for_project")
                .and_then(|v| v.as_bool()),
            Some(false),
            "no rows → RL reranker defaults OFF; body={}",
            body,
        );

        // Step 2: set global=false, no per-project row → false propagates.
        h.0.module_set_global_enabled("vct-rl-reranker", false)
            .unwrap();
        let resp = reqwest::get(format!("{}/projects/p-rl-global/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("rl_reranker_enabled_for_project")
                .and_then(|v| v.as_bool()),
            Some(false),
            "global=false must propagate when no per-project override; body={}",
            body,
        );

        // Step 3: per-project=true overrides global=false IN THE CASCADE,
        // and the served field follows it: the RL scoring lock is lifted
        // (v0.2.106 owner ruling, rl_scoring_lock.toml locked=false).
        h.0.module_set_enabled_for_project("p-rl-global", "vct-rl-reranker", true)
            .unwrap();
        let resp = reqwest::get(format!("{}/projects/p-rl-global/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("rl_reranker_enabled_for_project")
                .and_then(|v| v.as_bool()),
            Some(true),
            "unlocked: per-project=true is served; body={}",
            body,
        );
        assert!(
            h.0.rl_scoring_enabled_with_lock("p-rl-global", None)
                .unwrap(),
            "per-project=true must override global=false once unlocked",
        );
    }

    /// v0.2.46 Decision B — symmetric READ gate, default branch.
    ///
    /// A project with no row in ``module_settings`` for
    /// ``orchestrator-core / shared_kg_read_disabled`` must read back
    /// the field as ``false`` (reads allowed). Mirrors the write-gate
    /// default contract exactly.
    #[tokio::test]
    async fn config_emits_shared_kg_read_disabled_default_false() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-read-default", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-read-default/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        assert_eq!(
            body.get("shared_kg_read_disabled")
                .and_then(|v| v.as_bool()),
            Some(false),
            "shared_kg_read_disabled default must be false; body={}",
            body,
        );
    }

    /// v0.2.46 Decision B — symmetric READ gate, set → fetch round-trip.
    ///
    /// Writing the flag via the same DB path the GUI setter would use
    /// (`module_id = "orchestrator-core"`, key `shared_kg_read_disabled`)
    /// must surface that value in the resolver response. Pins the
    /// canonical key strings so a rename surfaces here loudly.
    #[tokio::test]
    async fn config_emits_shared_kg_read_disabled_when_set() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-read-set", "myproject");

        // Mirror the GUI setter path exactly: module_id is the literal
        // "orchestrator-core" string (same scope as the write gate).
        h.0.set_setting(
            "p-read-set",
            "orchestrator-core",
            "shared_kg_read_disabled",
            &serde_json::Value::Bool(true),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-read-set/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        assert_eq!(
            body.get("shared_kg_read_disabled")
                .and_then(|v| v.as_bool()),
            Some(true),
            "shared_kg_read_disabled set→fetch round-trip; body={}",
            body,
        );

        // Write gate stays at default false — confirms the two flags
        // are independent rows, not aliased to each other.
        assert_eq!(
            body.get("shared_kg_write_disabled")
                .and_then(|v| v.as_bool()),
            Some(false),
            "write gate must NOT be flipped by setting the read gate",
        );
    }

    // ─── v0.2.71 T-B-flags: dual-write + dual-log fields ────────────────

    /// Default branch: a project with NO rows for the two T-B-flags reads
    /// both back as `false` (opt-in). Mirrors the shared-kg-read-disabled
    /// default contract.
    #[tokio::test]
    async fn config_emits_dual_flags_default_false() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-dual-default", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-dual-default/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        assert_eq!(
            body.get("dual_embedding_write_all_slots")
                .and_then(|v| v.as_bool()),
            Some(false),
            "dual_embedding_write_all_slots default must be false; body={}",
            body,
        );
        assert_eq!(
            body.get("dual_rl_log_enabled").and_then(|v| v.as_bool()),
            Some(false),
            "dual_rl_log_enabled default must be false; body={}",
            body,
        );
    }

    /// Set → fetch round-trip for `dual_embedding_write_all_slots`. Writing
    /// the flag via the canonical key+module_id surfaces it in the resolver
    /// response and leaves `dual_rl_log_enabled` at its default false (the
    /// two flags are independent rows under DIFFERENT module_ids).
    #[tokio::test]
    async fn config_emits_dual_embedding_write_all_slots_when_set() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-dual-write-set", "myproject");

        // Mirror the GUI setter: orchestrator-core scope, canonical key.
        h.0.set_setting(
            "p-dual-write-set",
            "orchestrator-core",
            "dual_embedding_write_all_slots",
            &serde_json::Value::Bool(true),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-dual-write-set/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("dual_embedding_write_all_slots")
                .and_then(|v| v.as_bool()),
            Some(true),
            "dual_embedding_write_all_slots set→fetch round-trip; body={}",
            body,
        );
        // dual_rl_log_enabled untouched — distinct module_id (vct-rl-reranker).
        assert_eq!(
            body.get("dual_rl_log_enabled").and_then(|v| v.as_bool()),
            Some(false),
            "dual_rl_log_enabled must NOT flip when only dual-write is set",
        );
    }

    /// Set → fetch round-trip for `dual_rl_log_enabled`. The setter command
    /// force-enables the dual-write prerequisite, but here we exercise the
    /// RESOLVER's independent read of the `vct-rl-reranker / dual_rl_log_enabled`
    /// row directly (mirroring the GUI setter's DB write path). Pins the
    /// canonical key string so a rename surfaces here loudly.
    #[tokio::test]
    async fn config_emits_dual_rl_log_enabled_when_set() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-dual-log-set", "myproject");

        // The coherent setter writes BOTH rows (dual-log ⟹ dual-write);
        // replicate that here so the resolver reads a coherent pair.
        h.0.set_setting(
            "p-dual-log-set",
            "orchestrator-core",
            "dual_embedding_write_all_slots",
            &serde_json::Value::Bool(true),
        )
        .unwrap();
        h.0.set_setting(
            "p-dual-log-set",
            "vct-rl-reranker",
            "dual_rl_log_enabled",
            &serde_json::Value::Bool(true),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-dual-log-set/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("dual_rl_log_enabled").and_then(|v| v.as_bool()),
            Some(true),
            "dual_rl_log_enabled set→fetch round-trip; body={}",
            body,
        );
        assert_eq!(
            body.get("dual_embedding_write_all_slots")
                .and_then(|v| v.as_bool()),
            Some(true),
            "dependency: dual-log on requires dual-write on; body={}",
            body,
        );
    }

    // ─── v0.2.91 WP-L: host-wide dual-flag defaults reach the hub ───────

    /// A project with NO per-project rows inherits the host-wide defaults.
    /// Pre-WP-L the resolver read `unwrap_or(false)` per row, so this body
    /// came back all-false — the hub silently disagreeing with the GUI.
    #[tokio::test]
    async fn config_inherits_host_wide_dual_defaults_when_no_project_row() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-dual-global", "myproject");

        // Mirror the global panel's setter (log ⟹ write cascade included).
        h.0.set_dual_flag_global_default(vct_launcher_core::db::settings::DualFlag::RlLog, true)
            .unwrap();
        h.0.set_dual_flag_global_default(
            vct_launcher_core::db::settings::DualFlag::ArcticSecondary,
            true,
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-dual-global/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        for key in [
            "dual_embedding_write_all_slots",
            "dual_rl_log_enabled",
            "dual_embedding_arctic_secondary",
        ] {
            assert_eq!(
                body.get(key).and_then(|v| v.as_bool()),
                Some(true),
                "{key} must inherit the host-wide default; body={body}",
            );
        }
    }

    /// An explicit per-project `false` beats a host-wide `true` — in the
    /// hub, not just in the GUI. This is the direction a `unwrap_or(global)`
    /// resolver written over `bool` (rather than `Option<bool>`) gets wrong.
    #[tokio::test]
    async fn config_explicit_project_false_beats_host_wide_true() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-dual-optout", "myproject");

        h.0.set_dual_flag_global_default(
            vct_launcher_core::db::settings::DualFlag::ArcticSecondary,
            true,
        )
        .unwrap();
        h.0.set_setting(
            "p-dual-optout",
            "orchestrator-core",
            "dual_embedding_arctic_secondary",
            &serde_json::Value::Bool(false),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-dual-optout/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("dual_embedding_arctic_secondary")
                .and_then(|v| v.as_bool()),
            Some(false),
            "an explicit per-project opt-out must survive a host-wide ON; body={body}",
        );
    }

    /// The CROSS-TIER clamp, at the hub: a host-wide log default meeting an
    /// explicit per-project `write = false` must resolve the log OFF. The
    /// per-project setter cannot prevent this pair, so the resolver must.
    #[tokio::test]
    async fn config_clamps_inherited_rl_log_to_the_project_write_flag() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-dual-clamp", "myproject");

        h.0.set_dual_flag_global_default(vct_launcher_core::db::settings::DualFlag::RlLog, true)
            .unwrap();
        // Raw row write (not the cascading setter) so the project tier really
        // holds an explicit write=false under a host-wide log=true.
        h.0.set_setting(
            "p-dual-clamp",
            "orchestrator-core",
            "dual_embedding_write_all_slots",
            &serde_json::Value::Bool(false),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-dual-clamp/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("dual_embedding_write_all_slots")
                .and_then(|v| v.as_bool()),
            Some(false),
        );
        assert_eq!(
            body.get("dual_rl_log_enabled").and_then(|v| v.as_bool()),
            Some(false),
            "the hub must never emit the incoherent (log=true, write=false) \
             pair; body={body}",
        );
    }

    // ─── v0.2.102 W5-A (M3): infrastructure declarations ────────────────

    /// The three lists are always present (empty by default) and carry what
    /// the Identity tab stored for THIS project only.
    #[tokio::test]
    async fn config_returns_the_projects_infra_declarations() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-infra", "peer-project");
        seed_full_project(&h, "p-other", "other-project");
        let url = format!("{}/projects/p-infra/config", base);
        let body: serde_json::Value = reqwest::get(&url).await.unwrap().json().await.unwrap();
        for key in [
            "external_collections",
            "unmanaged_containers",
            "ssrf_extra_local_ports",
        ] {
            assert_eq!(body[key], serde_json::json!([]), "{key} empty by default");
        }
        use vct_launcher_core::db::infra_declarations as infra;
        h.0.set_infra_declarations(
            "p-infra",
            infra::KIND_EXTERNAL_COLLECTION,
            &["PeerRuntime_Memory".into()],
        )
        .unwrap();
        h.0.set_infra_declarations(
            "p-infra",
            infra::KIND_UNMANAGED_CONTAINER,
            &["peer-weaviate".into()],
        )
        .unwrap();
        h.0.set_infra_declarations("p-infra", infra::KIND_LOCAL_PORT, &["11436".into()])
            .unwrap();
        h.0.set_infra_declarations("p-other", infra::KIND_LOCAL_PORT, &["9999".into()])
            .unwrap();
        let body: serde_json::Value = reqwest::get(&url).await.unwrap().json().await.unwrap();
        assert_eq!(
            body["external_collections"],
            serde_json::json!(["PeerRuntime_Memory"])
        );
        assert_eq!(
            body["unmanaged_containers"],
            serde_json::json!(["peer-weaviate"])
        );
        assert_eq!(
            body["ssrf_extra_local_ports"],
            serde_json::json!([11436]),
            "only this project's ports"
        );
    }

    // ─── v0.2.47: code_graph_extra_paths field ──────────────────────────

    /// On a freshly-seeded project with NO extras rows, the resolver
    /// returns the field as an empty JSON array (NOT missing, NOT null).
    /// Hooks + Python clients rely on the field being present so they
    /// can iterate it unconditionally.
    #[tokio::test]
    async fn config_returns_empty_code_graph_extra_paths_by_default() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-no-extras", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-no-extras/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        let arr = body
            .get("code_graph_extra_paths")
            .and_then(|v| v.as_array())
            .expect("code_graph_extra_paths present and is array");
        assert!(
            arr.is_empty(),
            "empty array on a project with no extras; got {:?}",
            arr
        );
    }

    /// Enabled extras appear in the response in `added_at DESC` order
    /// with `path`, `enabled`, and `last_indexed_commit` fields. The
    /// project_id, label, added_at, last_indexed_at columns are NOT
    /// projected (they are launcher-GUI concerns).
    #[tokio::test]
    async fn config_returns_enabled_code_graph_extra_paths() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-with-extras", "myproject");

        // Seed three extras: newest first when listed.
        h.0.add_codegraph_extra("p-with-extras", "/opt/sibling-a", Some("Sibling A"))
            .unwrap();
        h.0.add_codegraph_extra("p-with-extras", "/opt/sibling-b", None)
            .unwrap();
        h.0.update_codegraph_extra_last_indexed(
            "p-with-extras",
            "/opt/sibling-b",
            1_700_000_000_000,
            Some("cafebabe"),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-with-extras/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        let arr = body
            .get("code_graph_extra_paths")
            .and_then(|v| v.as_array())
            .expect("code_graph_extra_paths present");
        assert_eq!(arr.len(), 2, "two enabled extras seeded; body={}", body);

        // All entries carry the three projected fields.
        for entry in arr {
            assert!(entry.get("path").is_some(), "path field present");
            assert_eq!(
                entry.get("enabled").and_then(|v| v.as_bool()),
                Some(true),
                "resolver-projected rows are always enabled=true",
            );
            // last_indexed_commit is Option<String>: null for un-analyzed,
            // string for analyzed.
            let lic = entry.get("last_indexed_commit");
            assert!(lic.is_some(), "last_indexed_commit key always present");
        }

        // Find the row for sibling-b — should carry the commit SHA we
        // recorded above.
        let b = arr
            .iter()
            .find(|e| e.get("path").and_then(|v| v.as_str()) == Some("/opt/sibling-b"))
            .expect("sibling-b row present");
        assert_eq!(
            b.get("last_indexed_commit").and_then(|v| v.as_str()),
            Some("cafebabe"),
        );

        // sibling-a was never analyzed → null commit.
        let a = arr
            .iter()
            .find(|e| e.get("path").and_then(|v| v.as_str()) == Some("/opt/sibling-a"))
            .expect("sibling-a row present");
        assert!(a.get("last_indexed_commit").unwrap().is_null());

        // Negative: launcher-only columns are NOT projected to the wire.
        for entry in arr {
            assert!(
                entry.get("project_id").is_none(),
                "project_id is a launcher concern, not a resolver-wire field"
            );
            assert!(
                entry.get("label").is_none(),
                "label is a launcher GUI concern, not a resolver-wire field"
            );
            assert!(
                entry.get("added_at").is_none(),
                "added_at is a launcher concern, not a resolver-wire field"
            );
            assert!(
                entry.get("last_indexed_at").is_none(),
                "last_indexed_at is a launcher concern, not a resolver-wire field"
            );
        }
    }

    /// v0.2.105 (#512A): `/config` serves the PRIMARY root's recorded
    /// `last_analyzed_commit` so the HEAD-diff catch-up can compare it with
    /// the checkout's HEAD without opening launcher.db.
    #[tokio::test]
    async fn config_serves_the_recorded_primary_analyzed_commit() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-catchup", "catchupproj");

        // Never analyzed → the key is PRESENT and null (never absent: a
        // missing key would read as "old hub" to the Python client).
        let resp = reqwest::get(format!("{}/projects/p-catchup/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert!(
            body.get("code_graph_last_analyzed_commit").is_some(),
            "the field is always present; body={}",
            body
        );
        assert!(body["code_graph_last_analyzed_commit"].is_null());

        // After a successful catch-up stamps a commit, it is served verbatim.
        h.0.set_project_codegraph_binding(
            "p-catchup",
            "Catchupproj",
            Some("CodeSage-Large-v2"),
            Some(2048),
            Some("0123456789abcdef"),
            Some(1_700_000_000_000),
            true,
            &empty_json_obj(),
        )
        .unwrap();
        let resp = reqwest::get(format!("{}/projects/p-catchup/config", base))
            .await
            .expect("hub reachable");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("code_graph_last_analyzed_commit")
                .and_then(|v| v.as_str()),
            Some("0123456789abcdef"),
        );
        // The ?key= single-field filter reaches it too.
        let resp = reqwest::get(format!(
            "{}/projects/p-catchup/config?key=code_graph_last_analyzed_commit",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let one: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            one.get("code_graph_last_analyzed_commit")
                .and_then(|v| v.as_str()),
            Some("0123456789abcdef")
        );
    }

    /// v0.2.105 fix round (M3): `/config` serves `code_graph_bound` — TRUE
    /// iff a binding row exists AND is enabled. The name-derived fallback
    /// prefix makes `code_graph_collection_prefix` non-empty even for an
    /// UNBOUND project, so the HEAD-diff catch-up needs a field that says
    /// whether it may run at all (it must never create collections for an
    /// unbound project, and never walk a disabled binding).
    #[tokio::test]
    async fn config_serves_the_code_graph_bound_flag() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-bound", "boundproj");

        // Bound + enabled (what seed_full_project creates) → true.
        let body: serde_json::Value = reqwest::get(format!("{}/projects/p-bound/config", base))
            .await
            .expect("hub reachable")
            .json()
            .await
            .expect("json body");
        assert!(
            body.get("code_graph_bound").is_some(),
            "the field is always present; body={}",
            body
        );
        assert_eq!(body["code_graph_bound"], serde_json::json!(true));

        // Bound but DISABLED → false (the catch-up respects the binding's
        // enabled flag).
        h.0.set_project_codegraph_binding(
            "p-bound",
            "Boundproj",
            None,
            None,
            None,
            None,
            false,
            &empty_json_obj(),
        )
        .unwrap();
        let body: serde_json::Value = reqwest::get(format!("{}/projects/p-bound/config", base))
            .await
            .expect("hub reachable")
            .json()
            .await
            .expect("json body");
        assert_eq!(body["code_graph_bound"], serde_json::json!(false));

        // UNBOUND (no binding row at all): false again, while the fallback
        // prefix is still served — the exact trap this field closes (the
        // catch-up must not mistake that prefix for permission to walk).
        h.0.delete_project_codegraph_binding("p-bound").unwrap();
        let body: serde_json::Value = reqwest::get(format!("{}/projects/p-bound/config", base))
            .await
            .expect("hub reachable")
            .json()
            .await
            .expect("json body");
        assert_eq!(body["code_graph_bound"], serde_json::json!(false));
        assert!(
            body["code_graph_collection_prefix"]
                .as_str()
                .is_some_and(|p| !p.is_empty()),
            "the fallback prefix is served even for an unbound project"
        );
    }

    /// Disabled rows are filtered OUT of the resolver response. They
    /// stay in the DB (for history + label preservation) but the hub
    /// hides them so hooks / Python clients don't try to match against
    /// paths the user has paused.
    #[tokio::test]
    async fn config_filters_disabled_code_graph_extra_paths() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-mixed", "myproject");

        h.0.add_codegraph_extra("p-mixed", "/opt/active", None)
            .unwrap();
        h.0.add_codegraph_extra("p-mixed", "/opt/paused", None)
            .unwrap();
        h.0.set_codegraph_extra_enabled("p-mixed", "/opt/paused", false)
            .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-mixed/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        let arr = body
            .get("code_graph_extra_paths")
            .and_then(|v| v.as_array())
            .expect("code_graph_extra_paths present");
        assert_eq!(arr.len(), 1, "only the enabled row reaches the wire");
        assert_eq!(
            arr[0].get("path").and_then(|v| v.as_str()),
            Some("/opt/active")
        );

        // DB still has both rows — confirms the filter is at projection
        // time, not via auto-deletion.
        let all = h.0.list_codegraph_extras("p-mixed").unwrap();
        assert_eq!(all.len(), 2);
    }

    /// v0.2.105: the positively-gone list — a disabled row and a removed row
    /// with its audit entry; an enabled row is never in it.
    #[tokio::test]
    async fn config_serves_positively_gone_code_graph_extra_paths() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-gone", "myproject");
        h.0.add_codegraph_extra("p-gone", "/opt/active", None)
            .unwrap();
        h.0.add_codegraph_extra("p-gone", "/opt/paused", None)
            .unwrap();
        h.0.set_codegraph_extra_enabled("p-gone", "/opt/paused", false)
            .unwrap();
        h.0.audit(
            "codegraph_extra_path_removed",
            Some("p-gone"),
            None,
            &serde_json::json!({ "path": "/opt/removed" }),
        )
        .unwrap();

        let body: serde_json::Value = reqwest::get(format!("{}/projects/p-gone/config", base))
            .await
            .expect("hub reachable")
            .json()
            .await
            .expect("json body");
        assert_eq!(
            body.get("code_graph_extra_paths_gone"),
            Some(&serde_json::json!(["/opt/paused", "/opt/removed"])),
            "body={}",
            body
        );
    }

    /// v0.2.105 fix round (review NIT): the folders this project POSITIVELY
    /// moved away from — the `src` of a move whose commit landed, minus the
    /// live folder. A `running` or `failed` move proves nothing.
    #[tokio::test]
    async fn config_serves_moved_from_code_graph_sources() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-moved", "myproject");
        {
            let guard = h.0.lock();
            for (id, src, dst, status, started) in [
                ("m1", "/opt/old", "/opt/older", "completed", 1_i64),
                ("m2", "/opt/older", "/opt/myproject", "flipped", 2),
                ("m3", "/opt/never", "/opt/x", "failed", 3),
            ] {
                guard
                    .execute(
                        "INSERT INTO project_moves (id, project_id, src, dst, status, started_at)
                         VALUES (?1, 'p-moved', ?2, ?3, ?4, ?5)",
                        rusqlite::params![id, src, dst, status, started],
                    )
                    .unwrap();
            }
        }
        let body: serde_json::Value = reqwest::get(format!("{}/projects/p-moved/config", base))
            .await
            .expect("hub reachable")
            .json()
            .await
            .expect("json body");
        let moved = body.get("code_graph_moved_from_sources");
        assert_eq!(
            moved,
            Some(&serde_json::json!(["/opt/old", "/opt/older"])),
            "body={}",
            body
        );

        // A project that never moved serves an (empty) list, not null —
        // "nothing to purge", which is a different fact from "unknown".
        seed_full_project(&h, "p-fresh", "freshproj");
        let body: serde_json::Value = reqwest::get(format!("{}/projects/p-fresh/config", base))
            .await
            .expect("hub reachable")
            .json()
            .await
            .expect("json body");
        assert_eq!(
            body.get("code_graph_moved_from_sources"),
            Some(&serde_json::json!([])),
            "body={}",
            body
        );
    }

    /// A project row the hub does not hold: the read fails → `null`
    /// ("unknown"), never an empty list that would read as "nothing to do".
    #[tokio::test]
    async fn config_moved_from_read_failure_serves_null() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-mvbroken", "myproject");
        h.0.lock()
            .execute_batch("DROP TABLE project_moves")
            .unwrap();
        let resp = reqwest::get(format!("{}/projects/p-mvbroken/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200, "the resolver still answers");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert!(
            body.get("code_graph_moved_from_sources")
                .map(|v| v.is_null())
                == Some(true),
            "a failed read is unknown, not an empty list; body={}",
            body
        );
    }

    /// v0.2.105 (the 2026-10-29 incident class): when the extras read FAILS
    /// the enabled list is served empty (v0.2.47 soft-fail) AND the gone list
    /// is `null` — "unknown", never "nothing / everything removed".
    #[tokio::test]
    async fn config_extras_read_failure_serves_gone_as_null() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-broken", "myproject");
        h.0.add_codegraph_extra("p-broken", "/opt/active", None)
            .unwrap();
        h.0.lock()
            .execute_batch("DROP TABLE project_codegraph_extra_paths")
            .unwrap();

        let resp = reqwest::get(format!("{}/projects/p-broken/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200, "the resolver still answers");
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("code_graph_extra_paths"),
            Some(&serde_json::json!([]))
        );
        assert!(
            body.get("code_graph_extra_paths_gone").map(|v| v.is_null()) == Some(true),
            "a failed read is unknown, not an empty list; body={}",
            body
        );
    }

    /// `?key=code_graph_extra_paths` returns just the new field
    /// (single-field projection). Validates the field flows through
    /// `single_field_response` via the serde Value path.
    #[tokio::test]
    async fn config_single_field_key_for_code_graph_extra_paths() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-key", "myproject");
        h.0.add_codegraph_extra("p-key", "/opt/x", None).unwrap();

        let resp = reqwest::get(format!(
            "{}/projects/p-key/config?key=code_graph_extra_paths",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        // Single-field shape: object with exactly one key.
        let obj = body.as_object().expect("object");
        assert_eq!(obj.len(), 1);
        let arr = obj
            .get("code_graph_extra_paths")
            .and_then(|v| v.as_array())
            .expect("the requested field");
        assert_eq!(arr.len(), 1);
        assert_eq!(arr[0].get("path").and_then(|v| v.as_str()), Some("/opt/x"));
    }

    // ─── V52-AA (v0.2.52): rl_server_port field ──────────────────────

    /// On a freshly-seeded project with no row in ``module_ports`` for
    /// ``vct-rl-reranker``, the resolver returns ``rl_server_port`` as
    /// JSON null. The MCP client treats null/missing as "fall through
    /// to env-resolution / disabled mode" — exactly the pre-V52-AA
    /// behaviour, preserved for non-RL projects.
    #[tokio::test]
    async fn config_emits_rl_server_port_null_when_unallocated() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-no-rl-port", "myproject");

        let resp = reqwest::get(format!("{}/projects/p-no-rl-port/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        // Field MUST be present (serialised as JSON null) so the Python
        // parser's defaultable-on-missing path is exercised consistently.
        // Both shapes (missing key / explicit null) deserialize to None
        // on the Python side, but pinning the wire shape here documents
        // the contract for any future hub-shape audit.
        let v = body
            .get("rl_server_port")
            .expect("rl_server_port field present");
        assert!(
            v.is_null(),
            "rl_server_port must be JSON null when no allocation; got {:?}",
            v
        );
    }

    /// When the supervisor has allocated a port (write via the canonical
    /// ``set_project_rl_port`` helper, mirroring
    /// ``module_supervisor::ensure_rl_port_persisted``), the resolver
    /// surfaces the value as a JSON number. Pinning this contract closes
    /// the V52-AA env-propagation gap: the MCP's ``_get_rl_client``
    /// reads ``ProjectConfig.rl_server_port`` here and builds the client
    /// with ``base_url=http://127.0.0.1:<port>``.
    #[tokio::test]
    async fn config_emits_rl_server_port_when_allocated() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-rl-port-set", "myproject");

        // 11442 mirrors the canonical orchestrator-root allocation
        // documented in migrations/014_project_rl_port.sql. Any non-zero
        // u16 would satisfy the test; using a "real" value keeps the
        // failure mode obvious if someone breaks the field plumbing.
        h.0.set_project_rl_port("p-rl-port-set", 11442).unwrap();

        let resp = reqwest::get(format!("{}/projects/p-rl-port-set/config", base))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        assert_eq!(
            body.get("rl_server_port").and_then(|v| v.as_u64()),
            Some(11442),
            "rl_server_port must surface the allocated value; body={}",
            body,
        );
    }

    /// Single-field filter (``?key=rl_server_port``) returns just the
    /// new field, mirroring the existing ``rl_use_global`` /
    /// ``rl_reranker_enabled_for_project`` filter pattern. Bash/PS1
    /// resolver clients query single fields to avoid parsing the whole
    /// envelope; without this assertion a serde rename of the field
    /// would break the resolver clients without breaking the
    /// full-envelope tests.
    #[tokio::test]
    async fn config_key_filter_returns_rl_server_port() {
        let (base, h) = spawn_config_api_hub().await;
        seed_full_project(&h, "p-rl-port-key", "myproject");
        h.0.set_project_rl_port("p-rl-port-key", 11443).unwrap();

        let resp = reqwest::get(format!(
            "{}/projects/p-rl-port-key/config?key=rl_server_port",
            base
        ))
        .await
        .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let obj = body.as_object().expect("object");
        assert_eq!(obj.len(), 1);
        assert_eq!(
            obj.get("rl_server_port").and_then(|v| v.as_u64()),
            Some(11443)
        );
    }

    // ──────────────────────────────────────────────────────────────────
    // NEW-2 (v0.2.53) — case-rebind integration tests.
    //
    // Reference: the v0.2.52 root-cause audit (Symptom B).
    //
    // These tests spin up a fake Weaviate alongside the hub and assert
    // the hub's resolver adopts the on-disk casing of case-different
    // sibling classes, mirroring install.py's `_resolve_existing_casing`
    // (install.py:11848).
    //
    // Isolation note: the hub reads its Weaviate URL from the launcher.db
    // `service_endpoints` row (v0.2.97), so each test seeds a row pointing
    // at its fake (or deliberately closed) Weaviate in the hub's own DB —
    // never the compiled default, which is a real local Weaviate's port.
    // The cache-reset path in `weaviate_schema_probe::_reset_cache_for_test`
    // keeps tests independent.
    // ──────────────────────────────────────────────────────────────────

    /// Spin up a fake Weaviate that responds to GET /v1/schema with a
    /// `{"classes":[{"class":<name>}, ...]}` body for the given list.
    /// Returns the bound URL.
    async fn spawn_fake_weaviate(classes: Vec<String>) -> (String, tokio::task::JoinHandle<()>) {
        use axum::{routing::get, Json, Router as InnerRouter};
        let classes_payload: Vec<serde_json::Value> = classes
            .iter()
            .map(|c| serde_json::json!({ "class": c }))
            .collect();
        let body = serde_json::json!({ "classes": classes_payload });
        let app = InnerRouter::new().route(
            "/v1/schema",
            get(move || {
                let body = body.clone();
                async move { Json(body) }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().expect("local_addr");
        let url = format!("http://{}", addr);
        let handle = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        (url, handle)
    }

    /// NEW-2 — when Weaviate has a case-different sibling of the
    /// suffix-swap-derived development_collection name, the hub returns
    /// the on-disk casing rather than the canonical-capitalisation
    /// candidate. Reproduces the dev-collection case-mismatch (Symptom B) fix.
    #[tokio::test]
    async fn dev_collection_case_rebind_adopts_on_disk_casing() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        crate::weaviate_schema_probe::_reset_cache_for_test();

        // Fake Weaviate: lowercase-c on-disk class (the case-mismatch case).
        let (weaviate_url, _w) = spawn_fake_weaviate(vec![
            "Vibecodedorchestrator_KnowledgeGraph".to_string(),
            "Vibecodedorchestrator_Development".to_string(),
            "Vibecodedorchestrator_Diagrams".to_string(),
        ])
        .await;
        let (base, h) = spawn_config_api_hub().await;
        seed_weaviate_row(&h.0, &weaviate_url);
        // Seed primary KG with capital-C canonical name (what
        // launcher.db stores after v0.2.23 B1 canonicalisation).
        let project_id = "p-case-rebind";
        let slug = "vibecodedorchestrator";
        let folder = format!("/tmp/test-config-project-{}", project_id);
        seed_project(&h.0, project_id, "VibeCoded Orchestrator", &folder, slug);
        h.0.set_project_kg_binding(
            project_id,
            "primary",
            "VibeCodedOrchestrator_KnowledgeGraph", // capital-C canonical
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();
        h.0.set_project_kg_binding(
            project_id,
            "shared",
            "VibeCodedOrchestrator_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/{}/config", base, project_id))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        // Assertions: every returned class name follows the on-disk
        // casing (lowercase-c, lowercase-o), NOT the canonical
        // capital-C that the launcher.db binding row holds.
        assert_eq!(
            body.get("kg_collection").and_then(|v| v.as_str()),
            Some("Vibecodedorchestrator_KnowledgeGraph"),
            "kg_collection must adopt on-disk casing (Symptom B)"
        );
        assert_eq!(
            body.get("development_collection").and_then(|v| v.as_str()),
            Some("Vibecodedorchestrator_Development"),
            "development_collection must adopt on-disk casing — the load-bearing assertion for the case-mismatch bug"
        );
        assert_eq!(
            body.get("diagrams_collection").and_then(|v| v.as_str()),
            Some("Vibecodedorchestrator_Diagrams"),
            "diagrams_collection must adopt on-disk casing (parity with development)"
        );
        // v0.2.103 (owner ruling 2026-10-15): the SHARED name is never
        // case-rebound — it is served byte-for-byte as bound; adopting a
        // case-sibling is an explicit consent step.
        assert_eq!(
            body.get("shared_kg_collection").and_then(|v| v.as_str()),
            Some("VibeCodedOrchestrator_KnowledgeGraph"),
            "shared_kg_collection must be the bound name, never a case-sibling"
        );
    }

    /// v0.2.103 (owner ruling 2026-10-15) — the ORCHESTRATOR ROOT's primary
    /// KG is served exactly as bound, even when Weaviate holds only a
    /// case-different sibling: the root owns the name install.py decided,
    /// and a silent rebind would adopt a class the root never wrote. Its
    /// development sibling keeps the legacy casing rebind. Red-proof: drop
    /// the `is_orchestrator_root` branch in `get_project_config` → the
    /// `kg_collection` assertion fails.
    #[tokio::test]
    async fn root_primary_kg_is_never_case_rebound() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        crate::weaviate_schema_probe::_reset_cache_for_test();

        let (weaviate_url, _w) = spawn_fake_weaviate(vec![
            "Vibecodedorchestrator_KnowledgeGraph".to_string(),
            "Vibecodedorchestrator_Development".to_string(),
        ])
        .await;
        let (base, h) = spawn_config_api_hub().await;
        seed_weaviate_row(&h.0, &weaviate_url);
        let project_id = "p-root-no-rebind";
        let folder = format!("/tmp/test-config-project-{}", project_id);
        seed_project(
            &h.0,
            project_id,
            "VibeCoded Orchestrator",
            &folder,
            "orchestrator-root",
        );
        {
            let guard = h.0.lock();
            guard
                .execute(
                    "UPDATE projects SET host = 'orchestrator_root' WHERE id = ?1",
                    rusqlite::params![project_id],
                )
                .unwrap();
        }
        for role in ["primary", "shared"] {
            h.0.set_project_kg_binding(
                project_id,
                role,
                "VibeCodedOrchestrator_KnowledgeGraph",
                Some(1024),
                None,
                None,
                &empty_json_obj(),
            )
            .unwrap();
        }

        let resp = reqwest::get(format!("{}/projects/{}/config", base, project_id))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("kg_collection").and_then(|v| v.as_str()),
            Some("VibeCodedOrchestrator_KnowledgeGraph"),
            "the root's primary KG is served exactly as bound"
        );
        assert_eq!(
            body.get("shared_kg_collection").and_then(|v| v.as_str()),
            Some("VibeCodedOrchestrator_KnowledgeGraph"),
        );
        assert_eq!(
            body.get("development_collection").and_then(|v| v.as_str()),
            Some("Vibecodedorchestrator_Development"),
            "the development sibling keeps the legacy casing rebind"
        );
    }

    /// v0.2.97: `/config`'s `weaviate_url` is the machine resolver's — the
    /// launcher.db `service_endpoints` row, the value every project's env
    /// carries. Neither the retired `VCT_WEAVIATE_URL` statement nor the
    /// projected transport `WEAVIATE_URL` in the hub's own environment is
    /// read (a hub started from a hook inherits one project's projection).
    #[tokio::test]
    async fn config_weaviate_url_is_the_machine_resolvers() {
        let _guard = vct_launcher_core::test_env::state_dir_guard_with(&[
            ("VCT_WEAVIATE_URL", Some("http://127.0.0.1:7")),
            ("WEAVIATE_URL", Some("http://127.0.0.1:8")),
        ]);
        crate::weaviate_schema_probe::_reset_cache_for_test();

        let (base, h) = spawn_config_api_hub().await;
        // Unroutable on purpose: the case-rebind probe calls this URL.
        seed_weaviate_row(&h.0, "http://127.0.0.1:9");
        seed_full_project(&h, "p-weaviate-url", "myproject");
        let body: serde_json::Value =
            reqwest::get(format!("{}/projects/p-weaviate-url/config", base))
                .await
                .expect("hub reachable")
                .json()
                .await
                .expect("json body");
        let served = body
            .get("weaviate_url")
            .and_then(|v| v.as_str())
            .map(String::from);
        assert_eq!(served.as_deref(), Some("http://127.0.0.1:9"));
        assert_eq!(
            served.unwrap(),
            vct_launcher_core::services::service_endpoints::machine_weaviate_url(&h.0),
            "the hub and the project env projection answer one resolver"
        );
    }

    /// v0.2.97: `/config`'s `ollama_url` is the machine resolver's too —
    /// the `service_endpoints` row the projection serves. The retired
    /// `VCT_OLLAMA_URL` statement, the projected `LOCAL_MODELS_URL` and
    /// pre-v0.2.111 `OLLAMA_URL`, and the retired `ollama.port_override` key
    /// change nothing. v0.2.111 P7: `local_models_url` carries the same value.
    #[tokio::test]
    async fn config_ollama_url_is_the_machine_resolvers() {
        use vct_launcher_core::db::service_endpoints::{EndpointMode, ServiceEndpointRow};
        let _guard = vct_launcher_core::test_env::state_dir_guard_with(&[
            (
                vct_launcher_core::services::service_endpoints::OLLAMA_STATEMENT_ENV,
                Some("http://127.0.0.1:7"),
            ),
            ("LOCAL_MODELS_URL", Some("http://127.0.0.1:6")),
            ("OLLAMA_URL", Some("http://127.0.0.1:8")),
        ]);
        crate::weaviate_schema_probe::_reset_cache_for_test();

        let (base, h) = spawn_config_api_hub().await;
        seed_weaviate_row(&h.0, "http://127.0.0.1:9");
        h.0.service_endpoint_seed_for_tests(&ServiceEndpointRow::new(
            "local_models",
            EndpointMode::AdoptedExternal,
            "ollama.lan",
            11439,
        ))
        .unwrap();
        h.0.app_state_set("ollama.port_override", "21435").unwrap();
        seed_full_project(&h, "p-ollama-url", "myproject");
        let body: serde_json::Value =
            reqwest::get(format!("{}/projects/p-ollama-url/config", base))
                .await
                .expect("hub reachable")
                .json()
                .await
                .expect("json body");
        assert_eq!(
            body.get("ollama_url").and_then(|v| v.as_str()),
            Some("http://ollama.lan:11439"),
            "an adopted external Ollama is served with its host"
        );
        assert_eq!(
            body.get("ollama_url").and_then(|v| v.as_str()).unwrap(),
            vct_launcher_core::services::service_endpoints::machine_local_models_url(&h.0),
            "the hub and the project env projection answer one resolver"
        );
        assert_eq!(
            body.get("local_models_url").and_then(|v| v.as_str()),
            Some("http://ollama.lan:11439"),
            "the runtime-neutral field carries the same row"
        );
    }

    /// SE-4 red-proof (2): `/config`'s `grpc_port` is the Weaviate row's —
    /// the hub reads neither `GRPC_PORT` nor `VCT_GRPC_PORT` from its own
    /// environment (a hub spawned from a hook inherits one project's
    /// projection). Red against the pre-SE-4 env chain.
    #[tokio::test]
    async fn config_grpc_port_is_the_rows_whatever_the_env_says() {
        use vct_launcher_core::db::service_endpoints::{EndpointMode, ServiceEndpointRow};
        let _guard = vct_launcher_core::test_env::state_dir_guard_with(&[
            ("GRPC_PORT", Some("50999")),
            ("VCT_GRPC_PORT", Some("50998")),
            ("WEAVIATE_GRPC_PORT", Some("50997")),
        ]);
        crate::weaviate_schema_probe::_reset_cache_for_test();

        let (base, h) = spawn_config_api_hub().await;
        let mut row =
            ServiceEndpointRow::new("weaviate", EndpointMode::AdoptedContainer, "127.0.0.1", 9);
        row.grpc_port = Some(50061);
        row.container_name = Some("their_weaviate".into());
        h.0.service_endpoint_seed_for_tests(&row).unwrap();
        seed_full_project(&h, "p-grpc", "myproject");
        let body: serde_json::Value = reqwest::get(format!("{}/projects/p-grpc/config", base))
            .await
            .expect("hub reachable")
            .json()
            .await
            .expect("json body");
        assert_eq!(body.get("grpc_port").and_then(|v| v.as_u64()), Some(50061));
    }

    /// SE-4 red-proof (3): `/config` carries `code_embed_url` — the
    /// code-embed row, rendered like every other endpoint. Additive: the
    /// schema version does not move.
    #[tokio::test]
    async fn config_serves_the_code_embed_url_from_its_row() {
        use vct_launcher_core::db::service_endpoints::{EndpointMode, ServiceEndpointRow};
        let _guard = vct_launcher_core::test_env::state_dir_guard_with(&[
            ("CODE_EMBED_SERVICE_URL", Some("http://127.0.0.1:7")),
            ("CODE_EMBED_URL", Some("http://127.0.0.1:8")),
        ]);
        crate::weaviate_schema_probe::_reset_cache_for_test();

        let (base, h) = spawn_config_api_hub().await;
        h.0.service_endpoint_seed_for_tests(&ServiceEndpointRow::new(
            "code_embed",
            EndpointMode::VcoManaged,
            "127.0.0.1",
            21440,
        ))
        .unwrap();
        seed_full_project(&h, "p-code-embed", "myproject");
        let body: serde_json::Value =
            reqwest::get(format!("{}/projects/p-code-embed/config", base))
                .await
                .expect("hub reachable")
                .json()
                .await
                .expect("json body");
        assert_eq!(
            body.get("code_embed_url").and_then(|v| v.as_str()),
            Some("http://127.0.0.1:21440")
        );
        assert_eq!(
            body.get("schema_version").and_then(|v| v.as_u64()),
            Some(u64::from(RESOLVER_PROTOCOL_VERSION)),
            "an additive field does not bump the schema"
        );
    }

    /// SE-4 harness guard, hub side: a `/config` harness that seeds NO row
    /// still never names a real local port — the resolver's guard answers
    /// the sentinel for an in-memory DB. Red with the guard removed (the
    /// served URLs become `http://127.0.0.1:8081` / `:11435` / `:11440`).
    #[tokio::test]
    async fn an_unseeded_config_harness_serves_only_the_sentinel() {
        let _guard = vct_launcher_core::test_env::state_dir_guard();
        crate::weaviate_schema_probe::_reset_cache_for_test();
        let db = Db::open_in_memory().expect("in-memory db");
        let handle = LauncherDbHandle(Arc::new(db));
        let app: Router = Router::new().nest("/api/v1", super::router().with_state(handle.clone()));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().expect("local_addr");
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        seed_full_project(&handle, "p-unseeded", "myproject");
        let body: serde_json::Value =
            reqwest::get(format!("http://{}/api/v1/projects/p-unseeded/config", addr))
                .await
                .expect("hub reachable")
                .json()
                .await
                .expect("json body");
        for key in [
            "weaviate_url",
            "local_models_url",
            "ollama_url",
            "code_embed_url",
        ] {
            assert_eq!(
                body.get(key).and_then(|v| v.as_str()),
                Some("http://127.0.0.1:9"),
                "{key}"
            );
        }
        assert_eq!(body.get("grpc_port").and_then(|v| v.as_u64()), Some(9));
    }

    /// NEW-2 — when Weaviate has no matching class (fresh install),
    /// the hub returns the canonical-capitalisation candidate as-is.
    /// This is the no-rebind path and must keep working.
    #[tokio::test]
    async fn dev_collection_no_rebind_when_no_sibling() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        crate::weaviate_schema_probe::_reset_cache_for_test();

        // Fake Weaviate: empty schema (fresh install).
        let (weaviate_url, _w) = spawn_fake_weaviate(vec![]).await;

        let (base, h) = spawn_config_api_hub().await;
        seed_weaviate_row(&h.0, &weaviate_url);
        let project_id = "p-no-rebind";
        let slug = "freshproject";
        let folder = format!("/tmp/test-config-project-{}", project_id);
        seed_project(&h.0, project_id, "Fresh Project", &folder, slug);
        h.0.set_project_kg_binding(
            project_id,
            "primary",
            "FreshProject_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/{}/config", base, project_id))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");

        assert_eq!(
            body.get("kg_collection").and_then(|v| v.as_str()),
            Some("FreshProject_KnowledgeGraph"),
            "candidate name echoed unchanged when no sibling exists"
        );
        assert_eq!(
            body.get("development_collection").and_then(|v| v.as_str()),
            Some("FreshProject_Development"),
            "suffix-swap candidate echoed unchanged when no sibling exists"
        );
    }

    /// NEW-2 — when Weaviate is unreachable (network failure), the hub
    /// returns the canonical-capitalisation candidates as-is (fail-open).
    /// This must keep working so a transient Weaviate hiccup never
    /// breaks resolver responses.
    #[tokio::test]
    async fn dev_collection_unreachable_weaviate_fails_open() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        crate::weaviate_schema_probe::_reset_cache_for_test();

        // Bind+drop a TCP listener to claim a port that's now closed.
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        drop(listener);
        let unreachable_url = format!("http://{}", addr);

        let (base, h) = spawn_config_api_hub().await;
        seed_weaviate_row(&h.0, &unreachable_url);
        let project_id = "p-unreach";
        let slug = "unreachable";
        let folder = format!("/tmp/test-config-project-{}", project_id);
        seed_project(&h.0, project_id, "Unreach", &folder, slug);
        h.0.set_project_kg_binding(
            project_id,
            "primary",
            "Unreach_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/{}/config", base, project_id))
            .await
            .expect("hub reachable");
        // Hub itself must still 200 even with Weaviate down.
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        // Candidates echoed back unchanged — fail-open contract.
        assert_eq!(
            body.get("development_collection").and_then(|v| v.as_str()),
            Some("Unreach_Development")
        );
    }

    // ─── v0.2.89 (BUG 4 §5.4) — phantom-name warnings ──────────────────

    /// Pure-helper matrix: only `Some(false)` warns; `Some(true)` and `None`
    /// (probe failure / cold cache) are silent; the codegraph leg only fires
    /// when a binding row exists (`cg_prefix = Some(..)`).
    #[test]
    fn phantom_warnings_matrix() {
        // ACT: probe succeeded, every class absent → all four legs warn
        // (v0.2.92 W12 added the shared-KG leg to the pre-existing three).
        let w = phantom_warnings(
            "Kg_KnowledgeGraph",
            "Kg_Development",
            "Shared_KnowledgeGraph",
            Some("Pfx"),
            |_| Some(false),
        );
        assert_eq!(w.len(), 4, "all four phantom legs must warn: {:?}", w);
        assert!(w[0].contains("Kg_KnowledgeGraph"));
        assert!(w[1].contains("Kg_Development"));
        assert!(w[2].contains("Shared_KnowledgeGraph"));
        assert!(w[3].contains("Pfx_CodeModule"));

        // LEAVE-ALONE: classes exist → silent.
        let w = phantom_warnings(
            "Kg_KnowledgeGraph",
            "Kg_Development",
            "Shared_KnowledgeGraph",
            Some("Pfx"),
            |_| Some(true),
        );
        assert!(w.is_empty(), "existing classes must not warn: {:?}", w);

        // LEAVE-ALONE (the load-bearing leg): probe failed → NEVER warn.
        // Pre-v0.2.89 the negative-cache made "Weaviate down" look identical
        // to "class absent"; the `None` contract is what fixes that.
        let w = phantom_warnings(
            "Kg_KnowledgeGraph",
            "Kg_Development",
            "Shared_KnowledgeGraph",
            Some("Pfx"),
            |_| None,
        );
        assert!(w.is_empty(), "probe failure must never warn: {:?}", w);

        // LEAVE-ALONE: no codegraph binding row → the CodeModule leg is
        // skipped even when the class is absent (fresh never-analyzed
        // projects are not phantoms).
        let w = phantom_warnings(
            "Kg_KnowledgeGraph",
            "Kg_Development",
            "Shared_KnowledgeGraph",
            None,
            |class| {
                // KG + dev + shared exist; everything else absent.
                Some(
                    class == "Kg_KnowledgeGraph"
                        || class == "Kg_Development"
                        || class == "Shared_KnowledgeGraph",
                )
            },
        );
        assert!(
            w.is_empty(),
            "no binding row ⇒ no codegraph phantom warning: {:?}",
            w
        );
    }

    /// v0.2.92 W12 — a project with NO `role='shared'` binding row resolves
    /// the shared-KG name from the orchestrator-root project's PRIMARY
    /// binding instead of serving an empty string.
    ///
    /// Rowless projects are the normal outcome of two shipped paths: the hub
    /// registration route writes no binding rows at all, and the launcher's
    /// populate now deliberately writes no shared row when it cannot resolve
    /// the name (rather than persisting a guess). Before this leg the hub
    /// answered "" for both while the Python resolver answered correctly.
    #[tokio::test]
    async fn config_shared_kg_resolves_from_orchestrator_root_when_no_row() {
        let (base, h) = spawn_config_api_hub().await;

        // The orchestrator-root project + its primary binding: the machine's
        // source of truth for the shared-KG name.
        seed_project(
            &h.0,
            "p-root",
            "VibeCoded Orchestrator",
            "/tmp/test-config-project-p-root",
            "orchestrator-root",
        );
        h.0.set_project_kg_binding(
            "p-root",
            "primary",
            "RootOwned_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();

        // A project with a primary binding but NO shared row.
        let id = "p-no-shared-row";
        seed_project(
            &h.0,
            id,
            "No Shared Row",
            "/tmp/test-config-project-p-no-shared-row",
            "no-shared-row",
        );
        h.0.set_project_kg_binding(
            id,
            "primary",
            "NoSharedRow_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/{}/config", base, id))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("shared_kg_collection").and_then(|v| v.as_str()),
            Some("RootOwned_KnowledgeGraph"),
            "a missing shared row must resolve from the orchestrator-root \
             primary binding, not degrade to an empty name; body={}",
            body
        );
    }

    /// LEAVE-ALONE half of the leg above: with no orchestrator-root project
    /// registered there is nothing to resolve, and the hub must answer with
    /// an honest empty name rather than the bundled last-resort constant.
    /// Serving a constant here is precisely how a guess becomes authority.
    #[tokio::test]
    async fn config_shared_kg_stays_empty_when_nothing_resolves() {
        let (base, h) = spawn_config_api_hub().await;
        let id = "p-unresolvable-shared";
        seed_project(
            &h.0,
            id,
            "Unresolvable Shared",
            "/tmp/test-config-project-p-unresolvable-shared",
            "unresolvable-shared",
        );
        h.0.set_project_kg_binding(
            id,
            "primary",
            "UnresolvableShared_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/{}/config", base, id))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert_eq!(
            body.get("shared_kg_collection").and_then(|v| v.as_str()),
            Some(""),
            "no override, no row, no orchestrator-root ⇒ empty (never a \
             guessed constant); body={}",
            body
        );
    }

    /// v0.2.92 W12 (Fix 2) — the shared-KG leg, decision by decision.
    ///
    /// The three cases are the whole contract: a configured-and-present
    /// class is silent, a configured-and-ABSENT class fails loudly, and a
    /// class the probe could not check is NEVER reported as absent.
    #[test]
    fn phantom_warnings_shared_kg_leg() {
        // ACT: shared class positively ABSENT (everything else present) →
        // exactly one warning, naming the shared field and the class.
        let w = phantom_warnings(
            "Kg_KnowledgeGraph",
            "Kg_Development",
            "Shared_KnowledgeGraph",
            Some("Pfx"),
            |class| Some(class != "Shared_KnowledgeGraph"),
        );
        assert_eq!(w.len(), 1, "only the shared leg may warn here: {:?}", w);
        assert!(w[0].contains("shared_kg_collection"), "{}", w[0]);
        assert!(w[0].contains("Shared_KnowledgeGraph"), "{}", w[0]);

        // LEAVE-ALONE: shared class present → silent.
        let w = phantom_warnings(
            "Kg_KnowledgeGraph",
            "Kg_Development",
            "Shared_KnowledgeGraph",
            Some("Pfx"),
            |_| Some(true),
        );
        assert!(w.is_empty(), "present shared class must not warn: {:?}", w);

        // LEAVE-ALONE (load-bearing): the probe could not answer for the
        // shared class. "Could not determine" must NOT be rendered as
        // "absent" — otherwise a Weaviate restart invents phantoms.
        let w = phantom_warnings(
            "Kg_KnowledgeGraph",
            "Kg_Development",
            "Shared_KnowledgeGraph",
            Some("Pfx"),
            |class| {
                if class == "Shared_KnowledgeGraph" {
                    None // probe failed / cache cold for this class
                } else {
                    Some(true)
                }
            },
        );
        assert!(
            !w.iter().any(|s| s.contains("Shared_KnowledgeGraph")),
            "an unanswerable probe must never claim the class is absent: {:?}",
            w
        );
        assert!(w.is_empty(), "no other leg may warn either: {:?}", w);

        // LEAVE-ALONE: nothing configured (empty name) is not a phantom.
        // `class_exists` answers None for "", which is what keeps it silent;
        // pin the end-to-end behaviour rather than that internal detail.
        let w = phantom_warnings(
            "Kg_KnowledgeGraph",
            "Kg_Development",
            "",
            Some("Pfx"),
            |class| Some(!class.is_empty()),
        );
        assert!(
            !w.iter().any(|s| s.contains("shared_kg_collection")),
            "an unconfigured (empty) shared name must not warn: {:?}",
            w
        );
    }

    /// End-to-end `/config` legs (single sequential test to keep the
    /// process-global schema-cache footprint small):
    ///   1. phantom binding + reachable Weaviate → `warnings` present and
    ///      names every phantom class;
    ///   2. healthy binding → field ABSENT (skip_serializing_if wire-compat);
    ///   3. unreachable Weaviate → field ABSENT (probe failure ≠ absence).
    #[tokio::test]
    async fn config_warnings_phantom_and_probe_failure_legs() {
        let _env_lock = vct_launcher_core::test_env::env_lock();
        use axum::{routing::get, Json};
        crate::weaviate_schema_probe::_reset_cache_for_test();

        // Fake Weaviate serving a fixed /v1/schema class list.
        let classes = [
            "Existing_KnowledgeGraph",
            "Existing_Development",
            "Existing_CodeModule",
        ];
        let body_json = serde_json::json!({
            "classes": classes
                .iter()
                .map(|c| serde_json::json!({ "class": c }))
                .collect::<Vec<_>>()
        });
        let schema_app: Router = Router::new().route(
            "/v1/schema",
            get(move || {
                let b = body_json.clone();
                async move { Json(b) }
            }),
        );
        let schema_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let schema_addr = schema_listener.local_addr().unwrap();
        tokio::spawn(async move {
            let _ = axum::serve(schema_listener, schema_app).await;
        });

        let (base, h) = spawn_config_api_hub().await;
        seed_weaviate_row(&h.0, &format!("http://{}", schema_addr));

        // Leg 1: phantom KG binding + phantom codegraph prefix.
        let phantom_id = "p-warn-phantom";
        let folder = format!("/tmp/test-config-project-{}", phantom_id);
        seed_project(&h.0, phantom_id, "HouseOfFire", &folder, "houseoffire");
        h.0.set_project_kg_binding(
            phantom_id,
            "primary",
            "Phantom_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();
        // v0.2.92 W12 — a shared binding row naming a class the fake schema
        // does not serve. This is the three-day-outage shape: the row exists,
        // every resolver honours it, and nothing on the machine has the class.
        h.0.set_project_kg_binding(
            phantom_id,
            "shared",
            "PhantomShared_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();
        h.0.set_project_codegraph_binding(
            phantom_id,
            "HouseOfFlirt",
            None,
            None,
            None,
            None,
            true,
            &empty_json_obj(),
        )
        .unwrap();

        let resp = reqwest::get(format!("{}/projects/{}/config", base, phantom_id))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        let warnings = body
            .get("warnings")
            .and_then(|v| v.as_array())
            .expect("warnings field must be present for phantom names");
        assert!(!warnings.is_empty());
        let joined = warnings
            .iter()
            .filter_map(|v| v.as_str())
            .collect::<Vec<_>>()
            .join(" | ");
        assert!(joined.contains("Phantom_KnowledgeGraph"), "{}", joined);
        assert!(joined.contains("Phantom_Development"), "{}", joined);
        assert!(joined.contains("HouseOfFlirt_CodeModule"), "{}", joined);
        // v0.2.92 W12 — the leg that was missing. Without it this exact
        // response shipped with no mention of the dead shared pointer.
        assert!(
            joined.contains("PhantomShared_KnowledgeGraph"),
            "an absent shared-KG class must be reported: {}",
            joined
        );
        // Served VALUES are unchanged — degrade-with-warning, never mutate.
        assert_eq!(
            body.get("kg_collection").and_then(|v| v.as_str()),
            Some("Phantom_KnowledgeGraph")
        );
        assert_eq!(
            body.get("shared_kg_collection").and_then(|v| v.as_str()),
            Some("PhantomShared_KnowledgeGraph"),
            "warning about the shared name must not change it"
        );

        // Leg 2: healthy binding → every class exists → field ABSENT
        // (wire-compat: empty vec is skipped, pre-v0.2.89 payload shape).
        let healthy_id = "p-warn-healthy";
        let folder = format!("/tmp/test-config-project-{}", healthy_id);
        seed_project(&h.0, healthy_id, "Existing", &folder, "existing");
        h.0.set_project_kg_binding(
            healthy_id,
            "primary",
            "Existing_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();
        // A shared row that DOES name a live class must stay silent — the
        // leave-alone half of the shared leg, end to end.
        h.0.set_project_kg_binding(
            healthy_id,
            "shared",
            "Existing_KnowledgeGraph",
            Some(1024),
            None,
            None,
            &empty_json_obj(),
        )
        .unwrap();
        h.0.set_project_codegraph_binding(
            healthy_id,
            "Existing",
            None,
            None,
            None,
            None,
            true,
            &empty_json_obj(),
        )
        .unwrap();
        let resp = reqwest::get(format!("{}/projects/{}/config", base, healthy_id))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert!(
            body.get("warnings").is_none(),
            "healthy install must serve NO warnings field (wire-compat): {:?}",
            body.get("warnings")
        );

        // Leg 3: unreachable Weaviate → probe failure ≠ absence → ABSENT,
        // even for the phantom-bound project that warned in leg 1.
        crate::weaviate_schema_probe::_reset_cache_for_test();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        drop(listener);
        seed_weaviate_row(&h.0, &format!("http://{}", addr));
        let resp = reqwest::get(format!("{}/projects/{}/config", base, phantom_id))
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.expect("json body");
        assert!(
            body.get("warnings").is_none(),
            "probe failure must never produce warnings: {:?}",
            body.get("warnings")
        );

        crate::weaviate_schema_probe::_reset_cache_for_test();
    }
}
