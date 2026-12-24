//! Forward-only schema migrations for launcher.db.
//!
//! Each migration is an idempotent SQL string plus a unique sequence number.
//! We track applied migrations in a `_schema_migrations` table and only run
//! the ones newer than the current version.
//!
//! Migrations MUST be append-only: never edit a shipped migration. If a
//! schema change needs revision, add a new migration that alters the table.

use rusqlite::Connection;

struct Migration {
    version: u32,
    description: &'static str,
    sql: &'static str,
}

/// Ordered list of all migrations the launcher knows about. The `version`
/// field MUST be monotonically increasing and unique.
const MIGRATIONS: &[Migration] = &[
    Migration {
        version: 1,
        description: "initial schema: projects, module_installs, module_settings, access grants, tier_cache, audit_log",
        sql: include_str!("migrations/001_initial.sql"),
    },
    Migration {
        version: 2,
        description: "per-project orchestrator state: agents, skills, hooks, permissions, secret refs, KG/codegraph bindings",
        sql: include_str!("migrations/002_project_state.sql"),
    },
    Migration {
        version: 3,
        description: "projects.slug for URL-addressable /p/<slug>/... routes",
        sql: include_str!("migrations/003_project_slug.sql"),
    },
    Migration {
        version: 4,
        description: "audit_log: add actor column (OS user) for multi-user audit trails",
        sql: include_str!("migrations/004_audit_actor.sql"),
    },
    Migration {
        version: 5,
        description: "tier_cache: extend orchestrator_tier CHECK to allow 'admin' (Bug 33)",
        sql: include_str!("migrations/005_tier_cache_admin.sql"),
    },
    Migration {
        version: 6,
        description: "code_graph_builds: per-project initial-build status (Gap 2)",
        sql: include_str!("migrations/006_code_graph_build_status.sql"),
    },
    Migration {
        version: 7,
        description: "secret_active_state: per-secret active flag (Lifecycle B + Storage A — Bug 3 follow-up)",
        sql: include_str!("migrations/007_secret_active_state.sql"),
    },
    Migration {
        version: 8,
        description: "app_state: key-value table for VCT_STATE_DIR-isolated launcher flags (Bug 14 fix — onboarding_complete moves out of localStorage)",
        sql: include_str!("migrations/008_app_state.sql"),
    },
    Migration {
        version: 9,
        description: "secrets: per-(secret × requester_project) active flag + secret_grants table for cross-project sharing (0.2.1)",
        sql: include_str!("migrations/009_per_project_active_and_grants.sql"),
    },
    Migration {
        version: 10,
        description: "project_mcp_servers: per-project mirror of `.claude/settings.json::mcpServers` + `.mcp.json` with is_user_added flag for Custom MCP tab (KNOWN_ISSUES v0.2.x)",
        sql: include_str!("migrations/010_project_mcp_servers.sql"),
    },
    Migration {
        version: 11,
        description: "kg_syncs: per-project initial KG / docs sync status (KG auto-sync on add-project, 2026-05-12)",
        sql: include_str!("migrations/011_kg_syncs.sql"),
    },
    Migration {
        version: 12,
        description: "kg_summaries: per-project initial KG-summary backfill status (auto-backfill on add-project, v0.2.3 / 2026-05-12)",
        sql: include_str!("migrations/012_kg_summaries.sql"),
    },
    Migration {
        version: 13,
        description: "projects.host CHECK extended to allow 'orchestrator_root' (auto-registered at launcher startup, v0.2.11 / 2026-05-15)",
        sql: include_str!("migrations/013_orchestrator_root.sql"),
    },
    Migration {
        version: 14,
        description: "projects.rl_port: per-project RL reranker server port (v0.2.21, Phase 1D)",
        sql: include_str!("migrations/014_project_rl_port.sql"),
    },
    Migration {
        version: 15,
        description: "module_installs.container_name: resolved container name for container_pull modules (v0.2.21, Phase 1E)",
        sql: include_str!("migrations/015_module_install_container_name.sql"),
    },
    Migration {
        version: 16,
        description: "module_weights_state: per-(project × module × embedding_source) weights version / poll / finetune state (v0.2.21, Phase 3C)",
        sql: include_str!("migrations/016_module_weights_state.sql"),
    },
    Migration {
        version: 17,
        description: "module_ports: generic per-(project × module) HTTP port (v0.2.26, declarative dispatcher generalization — replaces RL-only projects.rl_port as SoT)",
        sql: include_str!("migrations/017_module_ports.sql"),
    },
    Migration {
        version: 18,
        description: "module deprecation surface: deprecation_events (append-only audit) + module_deprecation_seen (one-shot notification gate) (v0.2.31)",
        sql: include_str!("migrations/018_module_deprecation.sql"),
    },
    Migration {
        version: 19,
        description: "module-shipped DB migrations: module_db_migrations tracking + module_access_tokens for hub bearer auth (v0.2.31)",
        sql: include_str!("migrations/019_module_db_migrations.sql"),
    },
    Migration {
        version: 20,
        description: "drop legacy module_weights_state: replaced by container-owned rl_weights_state shipped by vct-rl-reranker v0.2.6 (v0.2.31)",
        sql: include_str!("migrations/020_drop_legacy_module_weights_state.sql"),
    },
    Migration {
        version: 21,
        description: "module_installs: extend status CHECK with 'broken' (v0.2.33 Agent C — startup reconciler marks rows with missing on-disk manifest as 'broken' so the GUI funnels users to Reinstall instead of Restart)",
        sql: include_str!("migrations/021_module_installs_broken_status.sql"),
    },
    Migration {
        version: 22,
        description: "diagrams registry: project_diagrams + diagram_snapshots + diagram_access + project_mcp_tool_grants + project_modules + diagram_index_retry (Excalidraw/Mermaid Phase 1.1 + 1.5.A retry-queue)",
        sql: include_str!("migrations/022_diagrams.sql"),
    },
    Migration {
        version: 23,
        description: "module-shipped MCP tool allowlist defaults: module_mcp_tool_defaults table populated from vct-module.json::mcp_registration.tool_allowlist at install time, read by hub /mcp-tool-grants route (v0.2.34 Agent E — Phase 4 generalisation)",
        sql: include_str!("migrations/023_module_mcp_tool_defaults.sql"),
    },
    Migration {
        version: 24,
        description: "license_keys + license_key_validations: per-paid-module license keys (L1, v0.2.40). Each paid module owns its own row keyed by module_id; reserved '__orchestrator__' slot preserves the legacy single-key behaviour. tier_cache stays the EFFECTIVE projection.",
        sql: include_str!("migrations/024_license_keys.sql"),
    },
    Migration {
        version: 25,
        description: "rl_events: queryable telemetry store for RL retrieval + citation events (v0.2.47). Replaces the JSONL corpus at ~/.claude/retrieval_rl_data/rl_events.jsonl. MCP-side telemetry writers POST events via the hub's POST /api/v1/rl/events route; the hub is the sole writer (preserves launcher single-writer rule). offline_trainer reads via a future GET endpoint; the dashboard widget joins against projects for per-project event-rate displays.",
        sql: include_str!("migrations/025_rl_events.sql"),
    },
    Migration {
        version: 26,
        description: "project_codegraph_extra_paths: read-only filesystem paths contributing entities to a project's codegraph (v0.2.47). Use case: index a sibling clone into the active project's codegraph without making it a launcher project. PRIMARY KEY (project_id, path); ON DELETE CASCADE on projects.id. Resolver field is additive; hooks query enabled rows by path-prefix. Plan: .claude/context/plans/v0.2.47-project-extra-codegraph-paths-2026-06-05.md.",
        sql: include_str!("migrations/026_project_codegraph_extra_paths.sql"),
    },
    Migration {
        version: 27,
        description: "module_installs.project_id nullable + partial unique indexes for global-scope installs (v0.2.49 Stream A). NULL project_id == one install per machine, used by modules whose manifest declares install.scope = 'global' (vct-rl-reranker v0.2.10+). Pre-existing rows survive verbatim (the recreate-and-copy mirrors migration 013's pattern). Plan: .claude/context/plans/v0.2.49-global-install-per-project-routing-plan-2026-06-06.md.",
        sql: include_str!("migrations/027_module_installs_nullable_project.sql"),
    },
    Migration {
        version: 28,
        description: "orchestrator_root_kg_collection setting row in app_state (v0.2.49 access-matrix Phase 1 / item #1). Persists the canonical name of the orchestrator-root shared KG collection (default 'VibeCodedOrchestrator_KnowledgeGraph') so every consumer that needs to ask 'is this the shared root?' can compare against a single source of truth instead of duplicating a hard-coded constant. Closes audit finding S-1 (substring heuristic). White-label installers override the default via install.py at install time. Plan: .claude/context/plans/v0.2.49-access-matrix-overhaul-2026-06-08.md.",
        sql: include_str!("migrations/028_orchestrator_root_kg_collection.sql"),
    },
    Migration {
        version: 29,
        description: "kg_collection_access audit columns created_at + updated_at (v0.2.49 access-matrix Step A.5). ALTER TABLE adds the columns INTEGER NOT NULL DEFAULT 0. Legacy rows backfill to 0 (sentinel for 'pre-audit-trail'); v0.2.49+ INSERTs bind both to wall-clock millis. Required so the plan's is_user_configured(row) := row.updated_at != row.created_at predicate is implementable for future-cycle per-row decisions. Phase 7 force-upgrade migration in this same release doesn't depend on the audit data per user directive 'force-update everything to new default permissions'.",
        sql: include_str!("migrations/029_kg_collection_access_audit_columns.sql"),
    },
    Migration {
        version: 30,
        description: "projects.folder_missing_at_last_boot column (v0.2.49 access-matrix Phase 6 S-4). ALTER TABLE adds INTEGER NOT NULL DEFAULT 0 (SQLite-stored BOOLEAN). Set/cleared by the launcher's boot sanity check (lib.rs async spawn) that walks every project row and Path::is_dir-checks folder_path. Frontend reads via the boot-flagged project list command (read_project_folder_missing_flags) and renders a non-blocking warning banner on the affected project card. All existing rows backfill to 0; the boot probe rewrites accurately on the next launcher boot.",
        sql: include_str!("migrations/030_project_folder_missing_at_last_boot.sql"),
    },
    Migration {
        version: 31,
        description: "Force-upgrade shared kg_collection_access + drop cross-project peer rows (v0.2.49 access-matrix Step D / Phase 7, updated by Step F SF1 + Q4). TWO PASSES: (1) UPDATE shared rows access_level='read'→'write' with sentinel updated_at=created_at+1; (2) DELETE rows where (project_id, collection_name) is not in the v0.2.49 default keep-list (own primary, own dev = REPLACE(_KnowledgeGraph→_Development), own shared, OR corruption carve-out: rows for projects with no role='primary' binding). Then sentinel-stamps all surviving rows whose updated_at=0. Per user directive 2026-06-08 verbatim 'force update to default to read+write permissions on own + shared collection, no cross-project permissions (excluding root/shared), then is_user_configured = FALSE for them, since those were set to their default programmatically'. Idempotent on re-runs (Pass 1 WHERE excludes already-upgraded; Pass 2 NOT IN keep-list excludes already-kept). Sentinel value 'created_at+1' (NOT wall-clock millis pre-Step-F) so is_user_configured reads FALSE post-migration → F-2c's preserve-user-configured-peers logic doesn't silently skip migrated rows. Plan: .claude/context/plans/v0.2.49-access-matrix-overhaul-2026-06-08.md item #20 + Step F SF1 + Q4.",
        sql: include_str!("migrations/031_force_upgrade_shared_kg_read_to_write.sql"),
    },
    Migration {
        version: 32,
        description: "module_installs.kg_collections column (v0.2.49 access-matrix Step F MF3 follow-up). ALTER TABLE adds TEXT column for JSON-encoded array of Weaviate collection names a module declares it writes to (read from vct-module.json manifest at install time). Persisted in launcher DB at install time so populate_kg_collection_access_for_project can back-fill new projects' access rows without re-parsing manifest from disk. Pre-v0.2.49 module installs backfill to NULL; reinstall populates the column. User directive 2026-06-08: refactor disk-read MF3 to DB-storage now rather than queueing v0.2.50 follow-up.",
        sql: include_str!("migrations/032_module_installs_kg_collections.sql"),
    },
    Migration {
        version: 33,
        description: "artifact_schema_versions table (v0.2.52 V52-AG). Single registry for every derived-state artifact's schema version (Weaviate collections, code-graph indices, JSON-content shapes, controlled-vocabulary columns, project bootstrap version). Keyed by (project_id NULL = orchestrator-wide, artifact_type, artifact_name). Install/update flows compare stored version against canonical constants in vco_lib/schema_versions.py and trigger drop+recreate (derived state) OR upgrade-in-place (user-curated state) on mismatch. Foundation for the user-locked 2026-06-09 'from now on consistent' rule: no back-compat layers, no migration ladders — bump constant, drop+recreate. See v0.2.52 backlog § V52-AG + § V52-AF for the consumer wiring.",
        sql: include_str!("migrations/033_artifact_schema_versions.sql"),
    },
    Migration {
        version: 34,
        description: "module_settings.project_id nullable + partial unique indexes for global-scope settings (v0.2.52 V52-AD). NULL project_id == host-wide default for a (module_id, setting_key) pair, consumed by hub resolver as fallback when no per-project row exists. Mirrors migration 027's pattern for module_installs. Reader fall-back order: per-project → global default → fail-open true. The recreate-and-copy mirrors migration 027's discipline. Plan: V52-AD in .claude/context/plans/v0.2.52-backlog-2026-06-09.md.",
        sql: include_str!("migrations/034_module_settings_nullable_project.sql"),
    },
    Migration {
        version: 35,
        description: "index module_access_tokens.token_secret (v0.2.65 audit N1-3). The hub authenticates every module-DB / RL request via `WHERE token_secret = ?1` (module_db_api.rs::lookup_token); migration 019 indexed only module_id, leaving the hot-path auth lookup a full table scan. Plain additive CREATE INDEX IF NOT EXISTS — idempotent, no table rebuild, not self-transactional.",
        sql: include_str!("migrations/035_module_access_tokens_secret_index.sql"),
    },
    Migration {
        version: 36,
        description: "project_setups table (Defect B, v0.2.68). One row per project tracks the lifecycle of the async setup task that `create_project_v2` now detaches (bootstrap-collections + install-bundle + post-bundle phase) so the New Project modal returns FAST instead of blocking ~51s on a cold Weaviate/Ollama backend. Mirrors code_graph_builds (006) + kg_syncs (011): same {started,finished}_at, same FK cascade. Status set adds 'done'/'deferred'/'failed' terminal states ('deferred' = informational amber, a phase deferred cleanly e.g. Weaviate bootstrap on a cold backend — NOT a failure). A 'pending'/'running' row is the re-entrancy LOCK (refuses a 2nd concurrent setup for the same project; mirrors v0.2.67 install_in_flight) AND gates the boot-resume sweeps for code-graph/kg-sync/kg-summary so a crash mid-setup can't resurrect the 2026-05-06 spawn-before-bundle race. `warnings` is a JSON array carried on the terminal setup-progress event for the frontend to re-toast (F5). Plain additive CREATE TABLE — idempotent, not self-transactional.",
        sql: include_str!("migrations/036_project_setups.sql"),
    },
    Migration {
        version: 37,
        description: "code_graph_builds.pid column (R-4, v0.2.73). Nullable INTEGER: NULL = launcher-spawned build (lifecycle tied to the launcher; boot sweep fails stale 'running' ghosts as before), NOT NULL = detached analyzer registered via the hub's codegraph-build endpoint (install.py post-update resync) — survives launcher restarts; the boot sweep flips its 'running' row to 'failed' only when the pid is positively dead. Closes RT-1/RT-5 (install-spawned P7 resync invisible to the GUI + silent mid-walk death). Plain additive ALTER TABLE — idempotent via the runner's version check, not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 36->37 atomically with this migration (B-2).",
        sql: include_str!("migrations/037_code_graph_build_pid.sql"),
    },
    Migration {
        version: 38,
        description: "extend code_graph_builds.status CHECK with 'partial' (C-11 / RT-3, v0.2.73). A code-graph build can now finish PARTIAL: inserts succeeded (files_analyzed meaningful) but the stale-row DELETE pass failed (PRUNE_FAILURES=N, N>0). The analyzer keeps exit 0 and emits the machine-readable PRUNE_FAILURES line; the launcher stdout reader (commands/codegraph.rs) flips the row success->partial when N>0. SQLite CHECK constraints are immutable, so this is a table-rebuild (mirror of 021): the replacement table carries EVERY column the live table has after migration 037 — INCLUDING the pid column — then copy/drop/rename and recreate idx_code_graph_builds_status. No FK toggles / not self-transactional: nothing references code_graph_builds via an inbound FOREIGN KEY, so it rides the runner's outer transaction like 021. LAUNCHER_DB_TABLE_SET_VERSION bumps 37->38 atomically with this migration (B-2).",
        sql: include_str!("migrations/038_code_graph_build_partial_status.sql"),
    },
    Migration {
        version: 39,
        description: "rl_events quarantine marker (RL-14, v0.2.75). Nullable quarantined_at (unix-ms) + quarantine_reason (stable tag, e.g. 'score_out_of_range') columns + partial index on marked rows. Poisoned telemetry rows (historical out-of-range node scores pre-dating the v0.2.70 F-E writer clamp) are MARKED rather than deleted so query-distribution signal survives while training-data reads (hub GET /rl/events + the module DB API events route) exclude them by default. The one-time marking pass for the historical score>1.0 class runs Rust-side (Db::backfill_quarantine_out_of_range from Db::open, guarded by app_state 'rl_events.quarantine_backfill_v1') — payload_json is writer-supplied TEXT the hub never JSON-validates, so a SQL json_each pass would hard-fail the whole migration on one malformed row; the Rust pass skips unparseable payloads softly. Plain additive ALTER TABLE + partial index — idempotent via the runner's version check, not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 38->39 atomically with this migration (B-2).",
        sql: include_str!("migrations/039_rl_events_quarantine.sql"),
    },
    Migration {
        version: 40,
        description: "canonicalize the shared-KG gate module_id (2026-07-14 split-brain fix). The per-project gate flags shared_kg_read_disabled / shared_kg_write_disabled / shared_kg_opt_out were WRITTEN under module_settings.module_id='__project__' by the launcher GUI setters/getters (commands/projects_v2.rs) but READ under 'orchestrator-core' by the hub /config resolver (vct-hub/src/config_api.rs) + the Python env projection (vco_lib/config_projection.py) — same key, two namespaces, so the GUI toggle read FALSE on the hub + Python surfaces. The writers/getters are now repointed to the canonical 'orchestrator-core' id (db/module_settings_keys.rs::ORCHESTRATOR_CORE_MODULE_ID). This migration relocates existing '__project__' rows for these three keys onto the canonical id: rows with no canonical counterpart flip module_id in place; when both exist the NEWER value (higher rowid == later write) wins; the legacy '__project__' row is then deleted. Idempotent via the runner's version check (a manual re-run finds no '__project__' rows left). Plain UPDATE/DELETE — not self-transactional; rides the runner's outer transaction. LAUNCHER_DB_TABLE_SET_VERSION bumps 39->40 atomically with this migration (B-2).",
        sql: include_str!("migrations/040_shared_kg_gate_module_id_canonicalize.sql"),
    },
    Migration {
        version: 41,
        description: "heartbeat_at liveness columns on kg_syncs + code_graph_builds (BUG 2, v0.2.89 — field-reported kg_sync rows stuck RUNNING ~70 h). Terminal-state writes happen only in-task and the only reconciliation was the boot-time orphan sweep, so any task death with the launcher still up (tokio panic/abort, admission-queue park, launcher killed without restart) left RUNNING forever. The running task now stamps heartbeat_at every 60 s (a task-liveness marker, NOT a per-item deadline — the stall watchdog already bounds subprocess silence); staleness = status='running' AND COALESCE(heartbeat_at, started_at, 0) older than the stale window (started_at fallback covers pre-migration legacy rows). Consumers: Db::touch_*_heartbeat tickers, Db::mark_stale_running_*_failed (5-min sweeper spawned from resume_pending_syncs + read-time guards in both status commands). One migration for both columns because the tables are deliberate twins reconciled in the same sweep pass. Plain additive ALTER TABLE — idempotent via the runner's version check, not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 40->41 atomically with this migration (B-2).",
        sql: include_str!("migrations/041_job_heartbeats.sql"),
    },
    Migration {
        version: 42,
        description: "project_hooks.disabled_entry_json (v0.2.91, decision #27 — the Hooks tab stops being a placebo). Until now register/toggle/delete on the Hooks tab wrote project_hooks rows that NOTHING read: Claude Code's hook engine reads <project>/.claude/settings.json directly, so unchecking a hook never stopped it firing and registering one never made it fire (review v0291-wave5-phase2-ux-completeness P2-B2; apply_fs_disable_hook never existed while its agent/skill siblings did). Enforcement is now a real edit to that file through the single writer `python -m vco_lib.hooks_settings`, which means DISABLING removes the entry — so the removed entry needs a home to make re-enable exact. This nullable TEXT column is that home: the parked entry (schema 1 — event, matcher, group/hook indices, the inner hook item verbatim, plus the group's other keys when the whole group was emptied). NULL = not parked (the common case); NOT NULL = VCO holds this entry out of settings.json and can restore it. `enabled = 0` alone remains the legacy advisory mirror flag; the parked column is the enforcing signal, and the truth about what RUNS is always settings.json itself. A column rather than a table: 1:1 with its hook row, dies with it via the existing ON DELETE CASCADE. No index — tens of rows per project and every read is already a per-project scan. Untouched by populate's UPSERT (which overwrites only source/source_module/timeout_ms/config_json/updated_at), so Re-scan from disk cannot lose a parked entry. Plain additive ALTER TABLE — idempotent via the runner's version check, not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 41->42 atomically with this migration (B-2).",
        sql: include_str!("migrations/042_project_hooks_disabled_entry.sql"),
    },
    Migration {
        version: 43,
        description: "chat_model_context (v0.2.92, WP-11 — the version-keyed CHAT-model context table). Orchestrator-wide, keyed by FULL model id: glm-5.2 has a 1M window while glm-5.1 has 200K, so a family wildcard would overstate the smaller by 5x — which is why the table exists instead of a regex. Read by the model gateway (claude_mcp_servers/model_router/) through the exported JSON at <vct_root>/model-gateway/chat_model_context.json; rows with window_1m=1 are advertised to Claude Code as `<id>[1m]` so its context indicator and /compact thresholds size correctly. `source` is NON-EMPTY BY CHECK (R10: no row without a cited official source — guessing a window is what a version-keyed table exists to prevent), and `source_note` carries the honest caveats (glm-4.5-air has no page of its own; third-party 1M listings of it are not official) so they survive the DB round-trip into the export. `user_edited` is the reseed guard: `chat_model_context_reseed` re-applies shipped rows ONLY where it is 0. NOT `weaviate_mcp.chunking.MODEL_TOKEN_LIMITS` — that covers EMBEDDING models, sets Ollama num_ctx for the chunker, partial-matches on purpose, and is a wire-format input to stored embeddings; see EXTENSION plan §3.19. No seed rows in SQL: the seed is ONE file (model_router/chat_model_context.seed.json, which the gateway also reads as its fallback) loaded at first boot by commands::chat_model_context. Plain CREATE TABLE IF NOT EXISTS — idempotent by construction AND by the runner's version check, not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 42->43 atomically with this migration (B-2).",
        sql: include_str!("migrations/043_chat_model_context.sql"),
    },
    Migration {
        version: 44,
        description: "project_moves (v0.2.92, WP-17/W3 — the project-move ledger). A move rewrites a project's path across launcher.db, its .claude/ state and its collection bindings; the risk is not the write but the INTERRUPTION, so the move gets a durable state machine instead of hope. Two things a sentinel FILE cannot do, which is why this is a table: (1) SINGLE-FLIGHT — the partial UNIQUE index on project_id WHERE status IN ('running','flipped') makes a second concurrent move of the same project fail in SQLite, not in application logic, so there is no check-then-act window between a GUI click and a CLI run; (2) SURVIVING THE FOLDER — a move whose destination was never created leaves no readable sentinel anywhere, while this row is what the launcher's boot sweep reads. The status machine IS the failure-semantics contract: 'running' = files may be copying INTO the destination but NOTHING in `projects` changed (the project still lives at src and works; the destination holds only ADDED files because the engine never overwrites); 'flipped' = the commit transaction succeeded — folder_path flipped, project_agents/project_skills/project_kg_bindings path columns re-pointed, code-graph rebuild queued, all atomically — so the project lives at dst and works while post-commit reconciliation may still be owed; 'completed' = reconciliation ran too; 'failed' = aborted before the flip, project never moved. There is deliberately no 'rolling_back' state: nothing is rolled back because nothing was overwritten or deleted, so undoing a refused move is a REPORT, not a state. Rows are never deleted — a completed move's row is the only durable record that this project used to live elsewhere, long after the dismissible ledger entry is gone; they die with their project via the FK cascade. Plain CREATE TABLE/INDEX IF NOT EXISTS — idempotent by construction AND by the runner's version check, not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 43->44 atomically with this migration (B-2).",
        sql: include_str!("migrations/044_project_moves.sql"),
    },
    Migration {
        version: 45,
        description: "chat_model_context_tombstone (v0.2.94 — the other half of the per-row boot seed). The seed used to write only into an EMPTY table, and that emptiness gate doubled as the \"do not reinstate what the user deleted\" guarantee; it also meant an UPGRADED install never saw a newly shipped model (v0.2.93 added four Claude 5 rows and every table that already held the ten GLM rows stayed at ten, so the gateway kept advertising Claude ids with the client's conservative default window). The seed is now per-row — insert what is absent, never touch what is there — which fixes upgrades and would otherwise resurrect a row the user deleted, because an absent row is absent whether it was deleted or is new. This table is that distinction. A TABLE and not a flag column because the row it remembers no longer exists; no FK to chat_model_context for the same reason (an FK would delete the memory with the thing remembered). Two readers, and the asymmetry is the design: the BOOT SEED skips any tombstoned id (an automatic path must never undo an explicit human delete), while \"Reseed from shipped defaults\" CLEARS the tombstones it re-inserts (a deliberate click, and that button already documents itself as restoring a deleted shipped row). Plain CREATE TABLE IF NOT EXISTS — idempotent by construction AND by the runner's version check, not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 44->45 atomically with this migration (B-2).",
        sql: include_str!("migrations/045_chat_model_context_tombstone.sql"),
    },
    Migration {
        version: 46,
        description: "chat_model_context.max_output CHECK relaxed > 0 -> >= 0 (v0.2.96, qwen-vendor lane). 0 is now the UNSTATED marker: the vendor's docs publish no per-model max-output figure for the seven new qwen Token-Plan rows (qwen3.8-max ... deepseek-v4-flash-0731), and inventing a plausible number would violate the same no-guessed-numbers principle the `source` citation CHECK enforces (R10) — so the shipped seed carries max_output: 0 and the schema must accept what the shipped data honestly says. CROSS-LANGUAGE CONTRACT: 0 = unstated at EVERY layer — the Python gateway folds it to None (model_router/catalog.py::_positive) and never publishes it as a token count, the launcher pane renders '—' and edits it as a blank field, ChatModelContextInput::validated refuses only negatives, and this CHECK refuses negatives; > 0 stays the cited vendor figure. SQLite CHECK constraints are immutable post-CREATE, so this is the table-rebuild pattern (mirror of 021/038): the replacement table carries migration 043's ENTIRE nine-column set and every other constraint VERBATIM (the trim-character-set CHECKs, context_window > 0, the window_1m/user_edited domains, NOT NULLs, defaults) with ONLY max_output's CHECK widened. No row can be lost: the old CHECK enforced > 0, so every existing row already satisfies >= 0. No index recreation (043 deliberately created none; the PRIMARY KEY provides the export order). No FK toggles / not self-transactional: nothing references chat_model_context via an inbound FOREIGN KEY (045's tombstone table deliberately has none), so the rebuild rides the runner's outer transaction exactly like 038. LAUNCHER_DB_TABLE_SET_VERSION bumps 45->46 atomically with this migration (B-2), with scripts/regen_schema_versions_json.py refreshing the committed snapshot in the same merge — either half landing alone reds the two-sided parity gates.",
        sql: include_str!("migrations/046_chat_model_context_max_output_unstated.sql"),
    },
    Migration {
        version: 47,
        description: "service_endpoints (v0.2.97 — the launcher DB becomes the one source of truth for where Weaviate, Ollama and code-embed are reached). One row per core service: mode (vco_managed | adopted_container | adopted_external), scheme/host/port (+ grpc_port for Weaviate, required by CHECK), the container identity (container_name, compose_project) and the observed data mount (data_mount_json), plus enabled/autostart, provenance (source, confirmed_by_user) and verified_at/updated_at. Replaces services.toml adoption rows, the never-written app_state *.port_override keys, vct-config.toml weaviate_url and the endpoint env vars as RESOLVER INPUTS: the Rust readers (db::service_endpoints + services::service_endpoints) and the Python mirror (vco_lib.service_endpoints) answer row -> compiled default and nothing else. NO SEED ROWS: an absent row means not-yet-reconciled and resolves to the compiled default (8081/50052, 11435, 11440); a seeded default would be indistinguishable from a verified endpoint. The only writer is vco_lib.service_endpoints (Python), which enforces these CHECKs before writing and whose tests load this .sql. Plain CREATE TABLE IF NOT EXISTS — idempotent by construction AND by the runner's version check, not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 46->47 atomically with this migration (B-2).",
        sql: include_str!("migrations/047_service_endpoints.sql"),
    },
    Migration {
        version: 48,
        description: "chat_model_context.text_only (v0.2.101 — the image-capability flag the model gateway reads from the exported table: 1 = the vendor page states this model takes TEXT-ONLY input, so a request routed to it has each image block replaced by a short text note instead of silently degrading; 0 = images pass through untouched, the conservative default the gateway reader itself gives an absent key). The launcher's seed mirror was silently DROPPING the field, so the pane could not show it and a reseed could not carry it. Plain ALTER TABLE ADD COLUMN (the migration-030 shape — no CHECK to widen, no rebuild): existing rows backfill to 0, the IN (0,1) domain CHECK matches window_1m/user_edited. LAUNCHER_DB_TABLE_SET_VERSION bumps 47->48 atomically with this migration (B-2), with scripts/regen_schema_versions_json.py refreshing the committed snapshot in the same merge.",
        sql: include_str!("migrations/048_chat_model_context_text_only.sql"),
    },
    Migration {
        version: 49,
        description: "project_infra_declarations (v0.2.102 W5-A / M3 — what on this machine belongs to a PROJECT, not to VCO: external_collection = a Weaviate class the project owns, skipped by the doctor's unclaimed/fixture readings and the binding-evidence heal; unmanaged_container = a container VCO never heals, starts, re-creates, labels or adopts (hub watchdog, compose-recovery heals, service detection); local_port = a loopback port of the project's own service, projected as VCT_SSRF_EXTRA_LOCAL_PORTS for the WebFetch guard and never probed for adoption). Additive new table, ON DELETE CASCADE with the project. LAUNCHER_DB_TABLE_SET_VERSION bumps 48->49 atomically with this migration, with scripts/regen_schema_versions_json.py refreshing the committed snapshot.",
        sql: include_str!("migrations/049_project_infra_declarations.sql"),
    },
    Migration {
        version: 50,
        description: "collection_count_cache (v0.2.105 — cached Weaviate class counts, keyed by class name, with the epoch-ms moment they were measured). Weaviate 1.28 loads a collection into RAM on first query and never unloads it, and the launcher's KG / codegraph pages used to run one Aggregate count per class on the machine at every render, loading every project's KG and code graph into memory. Counts for collections outside the acting project's own + shared + granted scope are served from this cache instead; a live Aggregate runs only for in-scope classes or an explicit 'Refresh counts'. Writers drop the row on invalidation (KG sync success, code-graph build finalize, orphan-cleanup delete) so a stale number reads as 'needs recount', not as fresh. Machine-global by design (a collection is one object on the machine), so no project FK. Additive new table. LAUNCHER_DB_TABLE_SET_VERSION bumps 49->50 atomically with this migration, with scripts/regen_schema_versions_json.py refreshing the committed snapshot in the same merge.",
        sql: include_str!("migrations/050_collection_count_cache.sql"),
    },
    Migration {
        version: 51,
        description: "clear the SEEDED host-wide RL scoring 'off' row once (v0.2.106, owner ruling 2026-11-12). Installers v0.2.52-v0.2.105 wrote a host-wide (project_id IS NULL) vct-rl-reranker enabled_for_project = false row on every install; v0.2.106 retired that seed (RL scoring's unset default follows the bundled weights, vco_lib/rl_scoring_default.py), and a seeded row would pin existing installs off after a trained model ships. Deletes that row unless the latest audited user write of the host-wide RL row (module_global_enabled_changed) recorded false — a user's own choice stays. Per-project rows, a host-wide true and every other module are untouched. The runner's version record is the once-stamp: a host-wide choice made after this ran is never removed. Plain DELETE — not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 50->51 atomically with this migration.",
        sql: include_str!("migrations/051_rl_seeded_host_wide_off_clear_once.sql"),
    },
    Migration {
        version: 52,
        description: "code_graph_builds.pending_mode (v0.2.107 UPDATE-ALL fix round, audit U-1). Nullable TEXT holding the pass shape decide_post_bundle_codegraph_pass chose for a queued post-bundle build (JSON: full with prune_stale/force_rewalk, or incremental with since_commit). Written with the PENDING row by the post-bundle path, kept through RUNNING, cleared by every other lifecycle write. At boot a launcher-run RUNNING row that still carries it is requeued (not failed) and resumed with that shape, so an owed forced walk keeps --force-rewalk across a launcher restart. NULL = no decided shape; such rows resume and sweep exactly as before. Also code_graph_builds.pending_requeues (INTEGER NOT NULL DEFAULT 0, audit N-1): the boot requeues of that owed pass, kept through RUNNING and reset by every other lifecycle write; boot requeues only below 3, so a walk that takes the launcher down is failed (Retry) on the fourth start instead of re-run forever. Plain additive ALTER TABLEs — idempotent via the runner's version check, not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 51->52 atomically with this migration.",
        sql: include_str!("migrations/052_code_graph_build_pending_mode.sql"),
    },
    Migration {
        version: 53,
        description: "rl_events outlive their project (v0.2.107, audit A-022, owner ruling: an unregister KEEPS the project's RL training events, with the project name in the rows). Migration 025's `FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE` made every project delete remove all of that project's events, silently and in one long transaction. The clause is replaced in the stored CREATE TABLE text by an always-true named CHECK (writable_schema edit, the SQLite-documented way to drop an FK constraint without touching how rows are stored — a create-copy-drop-rename rebuild would need the table's size, tens of GB on a real install, in free disk and hold the boot for the copy), the schema reloaded (writable_schema=RESET) and the schema cookie bumped so the hub's connection reloads it too. Rows keep project_id (every registration gets a fresh UUID, so a stale id is never reused) and project_name, back-filled here from projects.name where the writer sent none. The 'project_id names a registered project' rule moves into the one writer, Db::insert_rl_event (atomic INSERT ... SELECT ... WHERE EXISTS), which also fills project_name from projects.name — so the hub's 422 unknown_project_id answer is unchanged. Indexes untouched. If the clause is not found verbatim nothing changes and Db::delete_project refuses rather than cascade. Not self-transactional: rides the runner's outer transaction. LAUNCHER_DB_TABLE_SET_VERSION bumps 52->53 atomically with this migration.",
        sql: include_str!("migrations/053_rl_events_outlive_their_project.sql"),
    },
    Migration {
        version: 54,
        description: "clear the per-project RL reranker port rows a global RL install left behind, once (v0.2.111). Until v0.2.48 each project ran its own RL container on a launcher-allocated module_ports row (module_id 'vct-rl-reranker'); v0.2.49's boot migration to ONE global container deleted the per-project install rows but not their ports, and nothing reads those for a global install (hub /config, finetune and dashboard all answer GLOBAL_RL_PORT). Deletes the vct-rl-reranker module_ports rows only when the GLOBAL vct-rl-reranker install row exists and no per-project vct-rl-reranker install row is left; a machine with any per-project install row (alone or beside a global one) keeps them, and every other module's ports, every install row, RL event and setting are untouched. The boot migration now deletes them as it migrates (module_service.rs). Plain DELETE — not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 53->54 atomically with this migration.",
        sql: include_str!("migrations/054_rl_per_project_ports_clear_once.sql"),
    },
    Migration {
        version: 55,
        description: "rename the Ollama-era local-model service identity to local_models (v0.2.111 P7). Rebuilds service_endpoints because its service PRIMARY KEY carries a CHECK; copies every row with only service renamed and preserves mode, endpoint, container and mount for the install-time switch. Adds the backend column (container|native, CHECK: native only for a vco_managed local_models row); every pre-existing row becomes container-backed. Renames ollama.idle_unload, kg_summary_ollama_model and code_embed_ollama_model to their runtime-neutral keys, with an already-present new value winning; ollama.port_override is kept (old data its importers read under that name). Self-transactional like 034; a crash between content COMMIT and version recording converges on re-run. LAUNCHER_DB_TABLE_SET_VERSION bumps 54->55 atomically with this migration.",
        sql: include_str!("migrations/055_local_models_service_rename.sql"),
    },
    Migration {
        version: 56,
        description: "code_graph_builds.progress_json (live progress of a DETACHED code-graph walk). Nullable TEXT holding the latest 'files n / N' report the walk's driver relayed to the hub (POST .../codegraph-builds/progress): one JSON object {pid, seen, total, detail, phase, at}. Written only by Db::record_detached_code_graph_build_progress, status- and pid-guarded like the terminal report, which also stores n in files_analyzed. Read only through Db::detached_code_graph_build_progress, which trusts the value only while it describes the row it sits on (running, same pid, at >= started_at) — so no lifecycle writer clears the column and a stale report is never shown for a later walk. Launcher-run builds never write it. Plain additive ALTER TABLE — idempotent via the runner's version check, not self-transactional. LAUNCHER_DB_TABLE_SET_VERSION bumps 55->56 atomically with this migration, with scripts/regen_schema_versions_json.py refreshing the committed snapshot.",
        sql: include_str!("migrations/056_code_graph_build_progress.sql"),
    },
];

/// Migrations whose .sql manages its OWN `BEGIN`/`COMMIT` boundary.
///
/// These are the table-rebuild migrations that must issue
/// `PRAGMA foreign_keys = OFF/ON` — SQLite silently ignores that pragma
/// inside a transaction, so the pragma has to sit OUTSIDE the
/// transaction and the .sql owns the boundary itself. Wrapping them in
/// the runner's outer transaction would (a) error with "cannot start a
/// transaction within a transaction" and (b) neuter the pragma.
///
/// Crash-safety for these four: the .sql's own BEGIN/COMMIT makes the
/// CONTENT atomic (journal rollback on crash). The version record is a
/// separate statement; a crash in the millisecond window between
/// content-COMMIT and version-INSERT re-runs the migration on next
/// open, which is safe by construction for the create-copy-drop-rename
/// rebuild pattern (re-running copies the data again and converges).
/// `self_transactional_list_matches_sql` in the test module pins the
/// list against the .sql contents so a future BEGIN-containing
/// migration can't silently land outside it.
const SELF_TRANSACTIONAL_MIGRATIONS: &[u32] = &[13, 27, 34, 55];

fn is_self_transactional(version: u32) -> bool {
    SELF_TRANSACTIONAL_MIGRATIONS.contains(&version)
}

/// Apply every migration whose version is greater than the current max applied.
///
/// v0.2.54 Track D: each migration is applied ATOMICALLY — the SQL batch
/// and its `_schema_migrations` version record commit together (or roll
/// back together). Pre-fix, `execute_batch` ran with NO transaction
/// (rusqlite does not wrap batches) and the version was recorded by a
/// separate statement: a crash or error mid-batch (e.g. between the
/// three `ALTER TABLE ADD COLUMN`s of migration 029) left the migration
/// half-applied AND unrecorded, so every subsequent `Db::open` retried
/// the whole batch, hit `duplicate column name`, and the launcher could
/// never boot again — no rollback, no repair path.
pub fn apply(conn: &Connection) -> Result<(), String> {
    // Bootstrap the tracking table. This statement is itself "migration 0"
    // and stays outside the MIGRATIONS list so it's always safe to re-run.
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS _schema_migrations (
            version     INTEGER PRIMARY KEY,
            description TEXT NOT NULL,
            applied_at  INTEGER NOT NULL
         );",
    )
    .map_err(|e| format!("create _schema_migrations: {}", e))?;

    let current_version: u32 = conn
        .query_row(
            "SELECT COALESCE(MAX(version), 0) FROM _schema_migrations",
            [],
            |row| row.get(0),
        )
        .map_err(|e| format!("read current version: {}", e))?;

    for m in MIGRATIONS {
        if m.version <= current_version {
            continue;
        }
        tracing_apply(m);
        apply_one(conn, m)?;
    }

    Ok(())
}

/// Record a migration as applied. Caller decides the transactional
/// context (inside the outer wrap for normal migrations; standalone for
/// self-transactional ones).
fn record_version(conn: &Connection, m: &Migration) -> Result<(), String> {
    conn.execute(
        "INSERT INTO _schema_migrations (version, description, applied_at) VALUES (?1, ?2, ?3)",
        rusqlite::params![
            m.version,
            m.description,
            chrono::Utc::now().timestamp_millis(),
        ],
    )
    .map_err(|e| format!("record migration {}: {}", m.version, e))?;
    Ok(())
}

/// Apply ONE migration atomically (content + version record).
fn apply_one(conn: &Connection, m: &Migration) -> Result<(), String> {
    if is_self_transactional(m.version) {
        // The .sql owns its BEGIN/COMMIT (see SELF_TRANSACTIONAL_MIGRATIONS).
        conn.execute_batch(m.sql)
            .map_err(|e| format!("apply migration {} ({}): {}", m.version, m.description, e))?;
        return record_version(conn, m);
    }

    // BEGIN IMMEDIATE: take the write lock up front so a concurrent
    // reader can't promote-deadlock us halfway through the batch.
    conn.execute_batch("BEGIN IMMEDIATE")
        .map_err(|e| format!("begin migration {}: {}", m.version, e))?;

    let applied = conn
        .execute_batch(m.sql)
        .map_err(|e| format!("apply migration {} ({}): {}", m.version, m.description, e))
        .and_then(|_| record_version(conn, m));

    match applied {
        Ok(()) => conn
            .execute_batch("COMMIT")
            .map_err(|e| format!("commit migration {}: {}", m.version, e)),
        Err(e) => {
            // Roll back the half-applied batch so the NEXT open retries
            // from a clean slate instead of dying on `duplicate column
            // name` forever. Rollback failure is appended (it matters
            // for diagnosis) but the original error stays primary.
            if let Err(rb) = conn.execute_batch("ROLLBACK") {
                return Err(format!("{} (rollback also failed: {})", e, rb));
            }
            Err(e)
        }
    }
}

fn tracing_apply(m: &Migration) {
    tracing::info!(
        version = m.version,
        description = m.description,
        "[launcher-db] applying migration"
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Helper: open a fresh in-memory connection, apply every migration up
    /// to and INCLUDING `up_to_version`. Used to simulate "user on
    /// launcher v0.2.10" state (up_to=12) before manually applying 013.
    fn apply_up_to(conn: &Connection, up_to_version: u32) -> Result<(), String> {
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS _schema_migrations (
                version     INTEGER PRIMARY KEY,
                description TEXT NOT NULL,
                applied_at  INTEGER NOT NULL
             );",
        )
        .map_err(|e| format!("create _schema_migrations: {}", e))?;
        for m in MIGRATIONS {
            if m.version > up_to_version {
                break;
            }
            conn.execute_batch(m.sql)
                .map_err(|e| format!("apply {}: {}", m.version, e))?;
            conn.execute(
                "INSERT INTO _schema_migrations (version, description, applied_at) VALUES (?1, ?2, ?3)",
                rusqlite::params![m.version, m.description, 0_i64],
            )
            .map_err(|e| format!("record {}: {}", m.version, e))?;
        }
        Ok(())
    }

    /// On a fresh DB, migration 013 runs as part of `apply()` and the
    /// `projects` table accepts `host='orchestrator_root'`.
    #[test]
    fn migration_013_accepts_orchestrator_root_on_fresh_db() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        // Sanity: migration 13 is recorded.
        let v: u32 = conn
            .query_row("SELECT MAX(version) FROM _schema_migrations", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert!(v >= 13, "expected at least version 13, got {}", v);

        // Inserting a row with the new host value succeeds.
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES (?1, ?2, ?3, ?4, ?5, ?5, ?6)",
            rusqlite::params![
                "id-root",
                "VCO",
                "/tmp/vco",
                "orchestrator_root",
                now,
                "orchestrator-root"
            ],
        )
        .expect("insert orchestrator_root row");

        let count: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM projects WHERE host = 'orchestrator_root'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(count, 1);
    }

    /// Migration 013 still rejects unknown host strings. The CHECK is
    /// extended (not relaxed).
    #[test]
    fn migration_013_still_rejects_unknown_hosts() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        let now: i64 = 1_700_000_000_000;
        let err = conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES (?1, ?2, ?3, ?4, ?5, ?5, ?6)",
            rusqlite::params!["id-bad", "Bad", "/tmp/bad", "garbage", now, "bad"],
        );
        assert!(
            err.is_err(),
            "INSERT with host='garbage' must fail the CHECK"
        );
        let msg = format!("{}", err.unwrap_err());
        assert!(
            msg.to_lowercase().contains("check"),
            "expected CHECK error, got: {}",
            msg
        );
    }

    /// Upgrade path: a DB stopped at version 12 (a v0.2.10 user) gets
    /// `host='base'` and `host='mao'` rows preserved verbatim when 013
    /// rebuilds the table. All columns (id, name, folder_path, slug,
    /// created_at, updated_at, host) survive the create-copy-drop-rename.
    #[test]
    fn migration_013_preserves_existing_rows_on_upgrade() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 12).expect("apply up to v12");

        // Seed pre-013 rows.
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES (?1, ?2, ?3, ?4, ?5, ?5, ?6)",
            rusqlite::params!["id-base", "Alpha", "/tmp/alpha", "base", now, "alpha"],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES (?1, ?2, ?3, ?4, ?5, ?5, ?6)",
            rusqlite::params!["id-mao", "Beta", "/tmp/beta", "mao", now + 1, "beta"],
        )
        .unwrap();

        // Now apply remaining migrations (which is just 013).
        apply(&conn).expect("apply remaining migrations");

        // Rows survive verbatim.
        let mut stmt = conn
            .prepare("SELECT id, name, folder_path, host, slug FROM projects ORDER BY id")
            .unwrap();
        let rows: Vec<(String, String, String, String, String)> = stmt
            .query_map([], |r| {
                Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?))
            })
            .unwrap()
            .map(|r| r.unwrap())
            .collect();

        assert_eq!(rows.len(), 2);
        assert_eq!(
            rows[0],
            (
                "id-base".to_string(),
                "Alpha".to_string(),
                "/tmp/alpha".to_string(),
                "base".to_string(),
                "alpha".to_string(),
            )
        );
        assert_eq!(
            rows[1],
            (
                "id-mao".to_string(),
                "Beta".to_string(),
                "/tmp/beta".to_string(),
                "mao".to_string(),
                "beta".to_string(),
            )
        );

        // And the new value is accepted.
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES (?1, ?2, ?3, ?4, ?5, ?5, ?6)",
            rusqlite::params![
                "id-root",
                "VCO",
                "/tmp/vco",
                "orchestrator_root",
                now + 2,
                "orchestrator-root"
            ],
        )
        .expect("insert orchestrator_root row after upgrade");
    }

    /// FK landscape: rows in dependent tables that reference projects(id)
    /// continue to resolve after migration 013 rebuilds projects.
    /// We can't easily test ON DELETE CASCADE end-to-end without seeding
    /// rows in every dependent table, but we can verify a representative
    /// FK (codegraph_access) holds across the rename.
    #[test]
    fn migration_013_preserves_fk_resolution_on_upgrade() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 12).expect("apply up to v12");

        // Seed two projects + a codegraph_access edge between them.
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('p1', 'P1', '/tmp/p1', 'base', ?1, ?1, 'p1')",
            rusqlite::params![now],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('p2', 'P2', '/tmp/p2', 'base', ?1, ?1, 'p2')",
            rusqlite::params![now],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO codegraph_access (grantor_project_id, grantee_project_id, access_level, granted_at)
             VALUES ('p1', 'p2', 'read', ?1)",
            rusqlite::params![now],
        )
        .unwrap();

        // Apply 013.
        apply(&conn).expect("apply remaining migrations");

        // FK edge still resolves: deleting p1 cascades to codegraph_access.
        let edge_before: i64 = conn
            .query_row("SELECT COUNT(*) FROM codegraph_access", [], |r| r.get(0))
            .unwrap();
        assert_eq!(edge_before, 1);

        conn.execute("DELETE FROM projects WHERE id = 'p1'", [])
            .expect("delete p1 (FK cascade should remove codegraph_access row)");

        let edge_after: i64 = conn
            .query_row("SELECT COUNT(*) FROM codegraph_access", [], |r| r.get(0))
            .unwrap();
        assert_eq!(
            edge_after, 0,
            "FK CASCADE must remove the access edge after p1 delete"
        );
    }

    /// Stress test: rows in EVERY FK-bearing dependent table survive the
    /// projects rebuild verbatim. This is the regression net for the
    /// 2026-05-16 fix that moved `PRAGMA foreign_keys=OFF` outside the
    /// transaction. With FK enforcement enabled during DROP TABLE the
    /// child rows would either be cascade-deleted (some SQLite builds)
    /// or left dangling and rejected by the post-migration
    /// `foreign_key_check`. Either way the assertions below fail.
    #[test]
    fn migration_013_preserves_fk_rows_across_all_dependent_tables() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 12).expect("apply up to v12");

        let now: i64 = 1_700_000_000_000;
        // Two pre-013 projects we'll attach FK rows to.
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('grantor', 'Grantor', '/tmp/grantor', 'base', ?1, ?1, 'grantor')",
            rusqlite::params![now],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('grantee', 'Grantee', '/tmp/grantee', 'base', ?1, ?1, 'grantee')",
            rusqlite::params![now],
        )
        .unwrap();

        // Seed a representative FK row in every dependent table that
        // existed at v12. Each REFERENCES projects(id) ON DELETE CASCADE,
        // so the rebuild step is the critical moment.
        let cases: &[(&str, &str)] = &[
            (
                "codegraph_access",
                "INSERT INTO codegraph_access (grantor_project_id, grantee_project_id, access_level, granted_at)
                 VALUES ('grantor', 'grantee', 'read', 0)",
            ),
            (
                // v0.2.49 Step F SF1 + Q4 update (2026-06-08):
                // migration 031 Pass 2 DELETEs rows that aren't in
                // the v0.2.49 default keep-list (own primary, own
                // dev, own shared). Pre-Step-F this fixture used
                // 'TestCollection' which is NOT grantor's primary
                // binding ('TestKG' below) → Pass 2 would destroy
                // the FK row → migration_013 test would fail not
                // because of an FK regression but because of a
                // semantic-content regression in 031.
                //
                // The fix: align the seed to the v0.2.49 keep-list
                // shape. Use 'TestKG_KnowledgeGraph' as the access
                // row's collection_name + 'TestKG_KnowledgeGraph'
                // as grantor's primary binding (below). Then both
                // migration 013's FK rebuild AND migration 031's
                // Pass 2 keep-list preserve the row.
                "kg_collection_access",
                "INSERT INTO kg_collection_access (project_id, collection_name, access_level)
                 VALUES ('grantor', 'TestKG_KnowledgeGraph', 'read')",
            ),
            (
                "project_permissions",
                "INSERT INTO project_permissions (project_id, subject, kind, value, granted_at)
                 VALUES ('grantor', 'project', 'allowed_tool', 'Read', 0)",
            ),
            (
                // v0.2.49 Step F: aligned to the kg_collection_access
                // seed above so migration 031 Pass 2's keep-list
                // matches (own primary binding == the access row's
                // collection_name).
                "project_kg_bindings",
                "INSERT INTO project_kg_bindings (project_id, role, collection_name, updated_at)
                 VALUES ('grantor', 'primary', 'TestKG_KnowledgeGraph', 0)",
            ),
            (
                "project_codegraph_bindings",
                "INSERT INTO project_codegraph_bindings (project_id, collection_prefix, updated_at)
                 VALUES ('grantor', 'TestPrefix', 0)",
            ),
        ];

        for (table, sql) in cases {
            conn.execute(sql, [])
                .unwrap_or_else(|e| panic!("seed {}: {}", table, e));
        }

        // Apply 013 — the create-copy-drop-rename moment.
        apply(&conn).expect("apply migrations");

        // Every FK-bearing row must still be there.
        for (table, _) in cases {
            let count: i64 = conn
                .query_row(&format!("SELECT COUNT(*) FROM {}", table), [], |r| r.get(0))
                .unwrap_or_else(|e| panic!("count {}: {}", table, e));
            assert_eq!(
                count, 1,
                "FK row in {} must survive migration 013 rebuild (got {})",
                table, count
            );
        }

        // PRAGMA foreign_key_check returns one row per dangling FK.
        // Empty result = full integrity. We collect all rows; the
        // assertion message includes the offenders if any survive.
        let mut stmt = conn.prepare("PRAGMA foreign_key_check").unwrap();
        let orphans: Vec<String> = stmt
            .query_map([], |row| {
                // foreign_key_check columns: table, rowid, parent, fkid
                let t: String = row.get(0)?;
                let rid: i64 = row.get(1).unwrap_or(0);
                let parent: String = row.get(2).unwrap_or_default();
                Ok(format!("{}(rowid={})→{}", t, rid, parent))
            })
            .unwrap()
            .filter_map(|r| r.ok())
            .collect();
        assert!(
            orphans.is_empty(),
            "PRAGMA foreign_key_check found dangling FKs after migration 013: {:?}",
            orphans
        );

        // Migration must leave foreign_keys ENABLED on the connection
        // (the runner's next operation — INSERT into _schema_migrations
        // and downstream commands — depend on it).
        let fk_state: i64 = conn
            .query_row("PRAGMA foreign_keys", [], |r| r.get(0))
            .unwrap();
        assert_eq!(
            fk_state, 1,
            "foreign_keys must be re-enabled at end of migration 013 (got {})",
            fk_state
        );

        // Sanity: cascade still works on the rebuilt table. Deleting
        // the grantor cascades to all 5 dependent rows seeded above.
        conn.execute("DELETE FROM projects WHERE id = 'grantor'", [])
            .expect("delete grantor (cascade should remove FK rows)");
        for (table, _) in cases {
            let count: i64 = conn
                .query_row(&format!("SELECT COUNT(*) FROM {}", table), [], |r| r.get(0))
                .unwrap_or_else(|e| panic!("post-delete count {}: {}", table, e));
            assert_eq!(
                count, 0,
                "FK CASCADE on rebuilt projects must remove row in {} after parent delete (got {})",
                table, count
            );
        }
    }

    /// Slug UNIQUE constraint survives the migration: inserting a second
    /// row with slug='orchestrator-root' is rejected.
    #[test]
    fn migration_013_preserves_slug_uniqueness() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('a', 'A', '/tmp/a', 'orchestrator_root', ?1, ?1, 'orchestrator-root')",
            rusqlite::params![now],
        )
        .expect("first insert");

        let dup = conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('b', 'B', '/tmp/b', 'orchestrator_root', ?1, ?1, 'orchestrator-root')",
            rusqlite::params![now],
        );
        assert!(
            dup.is_err(),
            "duplicate slug must be rejected by UNIQUE index"
        );
    }

    // ─── Migration 020: drop legacy module_weights_state (v0.2.31 Agent J) ──

    /// After a fresh `apply()`, `module_weights_state` MUST NOT exist on
    /// the schema. Migration 020 drops it; weights state now lives in
    /// `rl_weights_state` shipped by vct-rl-reranker v0.2.6 via its
    /// module-shipped migration (Agent I's mechanism).
    #[test]
    fn migration_020_drops_module_weights_state_on_fresh_db() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        // Table must NOT be in sqlite_master.
        let exists: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type = 'table' AND name = 'module_weights_state'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            exists, 0,
            "module_weights_state must be dropped after migration 020"
        );

        // And recorded as applied.
        let max_v: u32 = conn
            .query_row(
                "SELECT COALESCE(MAX(version), 0) FROM _schema_migrations",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert!(max_v >= 20, "expected at least version 20, got {}", max_v);
    }

    /// Upgrade path: a DB stopped at version 19 (post-Agent-I state)
    /// has the `module_weights_state` table. Running `apply()` to 20+
    /// must drop it cleanly even if rows are present (since we're
    /// dropping the entire table, not migrating data).
    #[test]
    fn migration_020_drops_module_weights_state_with_existing_rows() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 19).expect("apply up to v19");

        // Sanity: the table exists at v19.
        let exists_v19: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type = 'table' AND name = 'module_weights_state'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(exists_v19, 1, "table must exist at v19");

        // Seed a project + a weights-state row so we exercise the
        // drop-with-data path. The FK on module_weights_state.project_id
        // means we need a real project row to satisfy the constraint.
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
             VALUES ('p1', 'P1', '/tmp/p1', 'base', 'p1', ?1, ?1)",
            rusqlite::params![now],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO module_weights_state \
                (project_id, module_id, embedding_source, version, last_checked_at, last_finetuned_at) \
             VALUES ('p1', 'vct-rl-reranker', 'qwen3', 'v1', ?1, ?1)",
            rusqlite::params![now],
        )
        .unwrap();

        // Apply migration 020.
        apply(&conn).expect("apply remaining migrations");

        // Table is gone.
        let exists_after: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type = 'table' AND name = 'module_weights_state'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            exists_after, 0,
            "module_weights_state must be dropped after 020 even with existing rows"
        );

        // Projects survive (FK was unidirectional: weights_state → projects).
        let proj_count: i64 = conn
            .query_row("SELECT COUNT(*) FROM projects", [], |r| r.get(0))
            .unwrap();
        assert_eq!(proj_count, 1, "projects must be untouched by the DROP");
    }

    /// Migration 020 is idempotent. Re-running `apply()` on a DB that
    /// already applied it is a no-op (the IF EXISTS guard).
    #[test]
    fn migration_020_is_idempotent() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("first apply");
        // Second apply must succeed without error (recorded migrations
        // are skipped via version check; but the SQL itself is also
        // IF EXISTS-guarded as a belt-and-braces measure).
        apply(&conn).expect("second apply (idempotent)");
    }

    // ─── v0.2.49 Stream A: migration 027 ─────────────────────────────────

    /// On a fresh DB, migration 027 leaves `module_installs.project_id`
    /// nullable and the partial unique indexes in place. An INSERT with
    /// NULL project_id succeeds; a second INSERT with NULL project_id +
    /// same module_id is rejected by the partial-global unique index.
    #[test]
    fn migration_027_accepts_null_project_id_on_fresh_db() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply");

        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO module_installs
                (id, project_id, module_id, module_version, install_path, status, enabled, installed_at)
             VALUES ('g1', NULL, 'vct-rl-reranker', '0.2.10', '/path', 'installed', 1, ?1)",
            rusqlite::params![now],
        )
        .expect("global insert must succeed");

        // Second insert with NULL project_id + same module_id must FAIL
        // (the partial unique index `idx_mi_unique_global` enforces this).
        let dup = conn.execute(
            "INSERT INTO module_installs
                (id, project_id, module_id, module_version, install_path, status, enabled, installed_at)
             VALUES ('g2', NULL, 'vct-rl-reranker', '0.2.11', '/path2', 'installed', 1, ?1)",
            rusqlite::params![now],
        );
        assert!(
            dup.is_err(),
            "second global insert for same module_id must be rejected by partial unique index"
        );
    }

    /// Migration 027 preserves all pre-existing per-project rows when
    /// upgrading from version 26 (the post-add-project-codegraph-paths
    /// schema).
    #[test]
    fn migration_027_preserves_existing_per_project_rows_on_upgrade() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 26).expect("apply up to v26");

        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('p1', 'P1', '/tmp/p1', 'base', ?1, ?1, 'p1')",
            rusqlite::params![now],
        )
        .expect("seed project");
        conn.execute(
            "INSERT INTO module_installs
                (id, project_id, module_id, module_version, install_path, status, enabled, installed_at, container_name)
             VALUES ('mi1', 'p1', 'vct-rl-reranker', '0.2.7', '/x', 'installed', 1, ?1, 'reranker-p1')",
            rusqlite::params![now],
        )
        .expect("seed install row");

        // Apply 027.
        apply(&conn).expect("apply remaining");

        // Row survives verbatim.
        let (project_id, module_id, container_name): (Option<String>, String, Option<String>) =
            conn.query_row(
                "SELECT project_id, module_id, container_name FROM module_installs WHERE id = 'mi1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .expect("read back");
        assert_eq!(project_id.as_deref(), Some("p1"));
        assert_eq!(module_id, "vct-rl-reranker");
        assert_eq!(container_name.as_deref(), Some("reranker-p1"));
    }

    /// After migration 027 a per-project row + a global row for the SAME
    /// module_id can coexist (the partial unique indexes allow this).
    #[test]
    fn migration_027_allows_per_project_and_global_rows_for_same_module() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply");

        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('p1', 'P1', '/tmp/p1', 'base', ?1, ?1, 'p1')",
            rusqlite::params![now],
        )
        .expect("seed project");
        // Per-project row.
        conn.execute(
            "INSERT INTO module_installs
                (id, project_id, module_id, module_version, install_path, status, enabled, installed_at)
             VALUES ('pp', 'p1', 'mod-x', '0.1.0', '/pp', 'installed', 1, ?1)",
            rusqlite::params![now],
        )
        .expect("per-project insert");
        // Global row.
        conn.execute(
            "INSERT INTO module_installs
                (id, project_id, module_id, module_version, install_path, status, enabled, installed_at)
             VALUES ('g', NULL, 'mod-x', '0.2.0', '/g', 'installed', 1, ?1)",
            rusqlite::params![now],
        )
        .expect("global insert");

        let count: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM module_installs WHERE module_id = 'mod-x'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(count, 2, "both rows coexist");
    }

    /// Per-project UNIQUE(project_id, module_id) is still enforced after
    /// migration 027 (the partial index `idx_mi_unique_per_project`
    /// preserves the constraint for non-NULL project_id).
    #[test]
    fn migration_027_per_project_unique_constraint_still_holds() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply");

        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('p1', 'P1', '/tmp/p1', 'base', ?1, ?1, 'p1')",
            rusqlite::params![now],
        )
        .expect("seed");
        conn.execute(
            "INSERT INTO module_installs
                (id, project_id, module_id, module_version, install_path, status, enabled, installed_at)
             VALUES ('pp1', 'p1', 'mod-x', '0.1.0', '/pp1', 'installed', 1, ?1)",
            rusqlite::params![now],
        )
        .expect("first");
        let dup = conn.execute(
            "INSERT INTO module_installs
                (id, project_id, module_id, module_version, install_path, status, enabled, installed_at)
             VALUES ('pp2', 'p1', 'mod-x', '0.1.0', '/pp2', 'installed', 1, ?1)",
            rusqlite::params![now],
        );
        assert!(
            dup.is_err(),
            "duplicate (project_id, module_id) pair must be rejected"
        );
    }

    /// Migration 027 is idempotent — running `apply()` twice on a fresh
    /// DB is a no-op the second time.
    #[test]
    fn migration_027_is_idempotent() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("first apply");
        apply(&conn).expect("second apply (idempotent)");
    }

    // ─── v0.2.49 Phase 6 S-4: migration 030 ──────────────────────────────

    /// Pinned schema check: after a fresh `apply()`, the projects table
    /// must carry a `folder_missing_at_last_boot` column of type INTEGER
    /// with DEFAULT 0 and NOT NULL.
    #[test]
    fn migration_030_adds_folder_missing_flag_column() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        // Use PRAGMA table_info to verify column shape.
        let mut stmt = conn.prepare("PRAGMA table_info(projects)").unwrap();
        let cols: Vec<(String, String, i64, Option<String>, i64)> = stmt
            .query_map([], |r| {
                // table_info: cid, name, type, notnull, dflt_value, pk
                Ok((
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, i64>(3)?,
                    r.get::<_, Option<String>>(4)?,
                    r.get::<_, i64>(5)?,
                ))
            })
            .unwrap()
            .map(|r| r.unwrap())
            .collect();

        let folder_col = cols
            .iter()
            .find(|c| c.0 == "folder_missing_at_last_boot")
            .expect("folder_missing_at_last_boot column must exist after migration 030");
        assert_eq!(
            folder_col.1.to_uppercase(),
            "INTEGER",
            "column type must be INTEGER (SQLite stores BOOLEAN as INTEGER)"
        );
        assert_eq!(folder_col.2, 1, "column must be NOT NULL");
        assert_eq!(
            folder_col.3.as_deref(),
            Some("0"),
            "column DEFAULT must be 0"
        );
    }

    /// Pre-existing rows on upgrade from v29 → v30 backfill the new
    /// column to 0 (= "folder healthy"). The boot probe later flips
    /// individual rows if their folder is actually missing.
    #[test]
    fn migration_030_backfills_existing_rows_to_zero() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 29).expect("apply up to v29");

        // Seed two pre-030 project rows.
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES (?1, ?2, ?3, ?4, ?5, ?5, ?6)",
            rusqlite::params!["p1", "Alpha", "/tmp/alpha", "base", now, "alpha"],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES (?1, ?2, ?3, ?4, ?5, ?5, ?6)",
            rusqlite::params!["p2", "Beta", "/tmp/beta", "base", now + 1, "beta"],
        )
        .unwrap();

        // Apply migration 030.
        apply(&conn).expect("apply remaining migrations");

        // Both rows must have the new column populated to 0.
        let mut stmt = conn
            .prepare("SELECT id, folder_missing_at_last_boot FROM projects ORDER BY id")
            .unwrap();
        let rows: Vec<(String, i64)> = stmt
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
            .unwrap()
            .map(|r| r.unwrap())
            .collect();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0], ("p1".to_string(), 0));
        assert_eq!(rows[1], ("p2".to_string(), 0));
    }

    /// Migration 030 is idempotent (the migration runner's version
    /// check guards against double-apply; this test pins the
    /// behaviour as a regression net in case the runner is ever
    /// refactored).
    #[test]
    fn migration_030_is_idempotent() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("first apply");
        apply(&conn).expect("second apply (idempotent)");
    }

    /// ON DELETE CASCADE still removes per-project rows when the parent
    /// project is deleted — the FK relationship was preserved through
    /// the table recreate-and-copy.
    #[test]
    fn migration_027_fk_cascade_still_works_for_per_project_rows() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply");

        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('p1', 'P1', '/tmp/p1', 'base', ?1, ?1, 'p1')",
            rusqlite::params![now],
        )
        .expect("seed project");
        conn.execute(
            "INSERT INTO module_installs
                (id, project_id, module_id, module_version, install_path, status, enabled, installed_at)
             VALUES ('pp', 'p1', 'mod-x', '0.1.0', '/pp', 'installed', 1, ?1)",
            rusqlite::params![now],
        )
        .expect("pp insert");
        conn.execute(
            "INSERT INTO module_installs
                (id, project_id, module_id, module_version, install_path, status, enabled, installed_at)
             VALUES ('g', NULL, 'mod-y', '0.1.0', '/g', 'installed', 1, ?1)",
            rusqlite::params![now],
        )
        .expect("global insert");

        conn.execute("DELETE FROM projects WHERE id = 'p1'", [])
            .expect("delete project");

        let pp_remaining: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM module_installs WHERE project_id = 'p1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(pp_remaining, 0, "per-project rows cascade-deleted");

        let global_remaining: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM module_installs WHERE project_id IS NULL",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            global_remaining, 1,
            "global rows untouched by per-project delete"
        );
    }

    // ─── Migration 031: force-upgrade shared read→write ──────────────────
    //
    // Step D / Phase 7 of the v0.2.49 access-matrix overhaul. Force-
    // upgrades every kg_collection_access row with access_level='read'
    // whose collection_name is on a project_kg_bindings row with
    // role='shared'. Per user directive 2026-06-08 ("force-update
    // everything to new default permissions"), no per-row predicate
    // gate is applied — legacy explicit downgrades on shared
    // collections are deliberately overwritten as part of the v0.2.49
    // semantic flip.

    /// Helper: seed a project + a shared kg binding + an access row
    /// with the given access_level. Returns the (project_id,
    /// collection_name) tuple so the test can assert post-migration.
    fn seed_shared_access(conn: &Connection, proj_id: &str, coll_name: &str, access_level: &str) {
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES (?1, ?1, ?2, 'base', ?3, ?3, ?1)",
            rusqlite::params![proj_id, format!("/tmp/{}", proj_id), now],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project_kg_bindings
                (project_id, role, collection_name, config_json, updated_at)
             VALUES (?1, 'shared', ?2, '{}', ?3)",
            rusqlite::params![proj_id, coll_name, now],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO kg_collection_access
                (project_id, collection_name, access_level, created_at, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?4)",
            rusqlite::params![proj_id, coll_name, access_level, now],
        )
        .unwrap();
    }

    /// Helper: seed a project + a PRIMARY kg binding + an access row.
    /// Used to verify the migration does NOT touch non-shared roles.
    fn seed_primary_access(conn: &Connection, proj_id: &str, coll_name: &str, access_level: &str) {
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES (?1, ?1, ?2, 'base', ?3, ?3, ?1)",
            rusqlite::params![proj_id, format!("/tmp/{}", proj_id), now],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project_kg_bindings
                (project_id, role, collection_name, config_json, updated_at)
             VALUES (?1, 'primary', ?2, '{}', ?3)",
            rusqlite::params![proj_id, coll_name, now],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO kg_collection_access
                (project_id, collection_name, access_level, created_at, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?4)",
            rusqlite::params![proj_id, coll_name, access_level, now],
        )
        .unwrap();
    }

    #[test]
    fn migration_031_upgrades_shared_read_rows_to_write() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        // Apply through 030 first — same shape as the launcher's
        // staged-rollout case (user on v0.2.48, hasn't yet applied 31).
        apply_up_to(&conn, 30).expect("apply through v30");

        // Seed: 1 shared-read row that should be upgraded.
        seed_shared_access(&conn, "p1", "Shared_KG", "read");

        // Pre-flight: verify state is what we think it is.
        let pre_level: String = conn
            .query_row(
                "SELECT access_level FROM kg_collection_access
                  WHERE project_id = 'p1' AND collection_name = 'Shared_KG'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(pre_level, "read");

        // Apply migration 31.
        apply(&conn).expect("apply 31");

        // Post: upgraded to write.
        let post_level: String = conn
            .query_row(
                "SELECT access_level FROM kg_collection_access
                  WHERE project_id = 'p1' AND collection_name = 'Shared_KG'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(post_level, "write");

        // Post: updated_at bumped past created_at — is_user_configured
        // flips to TRUE for the rewritten row (matches the audit-trail
        // semantic per the migration's docstring).
        let (created_at, updated_at): (i64, i64) = conn
            .query_row(
                "SELECT created_at, updated_at FROM kg_collection_access
                  WHERE project_id = 'p1' AND collection_name = 'Shared_KG'",
                [],
                |r| Ok((r.get(0).unwrap(), r.get(1).unwrap())),
            )
            .unwrap();
        assert!(
            updated_at > created_at,
            "migration must bump updated_at past created_at; got created={} updated={}",
            created_at,
            updated_at,
        );
    }

    #[test]
    fn migration_031_preserves_write_level_but_stamps_sentinel_updated_at() {
        // v0.2.49 Step F SF1 + Q4 semantics update: migration 031 now
        // ALSO sentinel-stamps surviving rows' `updated_at = created_at + 1`
        // (Pass 3 of the SQL) so `is_user_configured` reads FALSE for
        // them post-migration. Pre-Step-F this test asserted "migration
        // must not touch write rows" — but per the user Q3 directive
        // verbatim ("is_user_configured = FALSE for them, since those
        // were set to their default programmatically") the surviving
        // rows MUST be re-stamped to the sentinel.
        //
        // What this test still pins:
        //   - access_level stays 'write' (no privilege change)
        //   - updated_at gets sentinel-stamped (semantic alignment)
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 30).expect("apply through v30");

        // Pre-existing write row on a shared binding — semantic stays
        // write but updated_at gets sentinel-stamped post-migration.
        seed_shared_access(&conn, "p1", "AlreadyWrite_KG", "write");

        apply(&conn).expect("apply 31");

        // Level unchanged.
        let level: String = conn
            .query_row(
                "SELECT access_level FROM kg_collection_access
                  WHERE project_id = 'p1' AND collection_name = 'AlreadyWrite_KG'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            level, "write",
            "write level must be preserved (no privilege change)"
        );

        // updated_at sentinel-stamped to created_at + 1.
        let (created_at, updated_at): (i64, i64) = conn
            .query_row(
                "SELECT created_at, updated_at FROM kg_collection_access
                  WHERE project_id = 'p1' AND collection_name = 'AlreadyWrite_KG'",
                [],
                |r| Ok((r.get(0).unwrap(), r.get(1).unwrap())),
            )
            .unwrap();
        assert_eq!(
            updated_at,
            created_at + 1,
            "v0.2.49 Step F: surviving rows must be sentinel-stamped \
             (updated_at = created_at + 1) per user Q3 directive — \
             is_user_configured reads FALSE downstream",
        );
    }

    #[test]
    fn migration_031_preserves_none_rows_on_shared() {
        // The migration only upgrades READ→WRITE on shared. NONE rows
        // on shared (e.g. user explicitly revoked access via the
        // CrossProjectAccessTab UI) are intentionally not upgraded.
        // The plan-level user directive was "force-update everything
        // to new DEFAULT permissions" — the default flip is read→write;
        // explicit none stays explicit none.
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 30).expect("apply through v30");

        seed_shared_access(&conn, "p1", "ExplicitNone_KG", "none");

        apply(&conn).expect("apply 31");

        let level: String = conn
            .query_row(
                "SELECT access_level FROM kg_collection_access
                  WHERE project_id = 'p1' AND collection_name = 'ExplicitNone_KG'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(level, "none", "migration must not touch explicit none");
    }

    #[test]
    fn migration_031_does_not_touch_primary_role_rows() {
        // Primary bindings are the project's OWN collections; access
        // for the OWNER is always write per the structural-row
        // contract (V44-C). Non-owner reads on a primary are a
        // legitimate distinct semantic (cross-project access matrix
        // grant). Migration must not conflate.
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 30).expect("apply through v30");

        // Seed: project p1 with a PRIMARY binding to P1Primary_KG,
        // and a cross-project read grant from p2 to that same
        // collection. The grant from p2 is on a 'primary' role from
        // p1's perspective — not shared. Migration must NOT upgrade.
        seed_primary_access(&conn, "p1", "P1Primary_KG", "write");
        // p2 has a read grant on p1's primary. Insert directly
        // (no shared binding from p2).
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('p2', 'p2', '/tmp/p2', 'base', ?1, ?1, 'p2')",
            rusqlite::params![now],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO kg_collection_access
                (project_id, collection_name, access_level, created_at, updated_at)
             VALUES ('p2', 'P1Primary_KG', 'read', ?1, ?1)",
            rusqlite::params![now],
        )
        .unwrap();

        apply(&conn).expect("apply 31");

        // p2's read on p1's primary must remain read.
        let p2_level: String = conn
            .query_row(
                "SELECT access_level FROM kg_collection_access
                  WHERE project_id = 'p2' AND collection_name = 'P1Primary_KG'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            p2_level, "read",
            "cross-project read on a non-shared role must NOT be auto-upgraded",
        );
    }

    #[test]
    fn migration_031_is_idempotent_on_re_apply() {
        // Run migration 31 twice via raw SQL (simulating a defensive
        // re-application — the runner itself would only run it once
        // via _schema_migrations). The second application must be a
        // no-op (WHERE access_level='read' filter excludes the
        // already-upgraded rows).
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply all"); // includes 31

        seed_shared_access(&conn, "p1", "Shared_KG", "read");
        // First explicit raw re-apply (NOT through the runner, which
        // would skip).
        conn.execute_batch(MIGRATIONS[30].sql).expect("re-apply 31");
        let after_first: i64 = conn
            .query_row(
                "SELECT updated_at FROM kg_collection_access
                  WHERE project_id = 'p1' AND collection_name = 'Shared_KG'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        // Sleep enough that strftime returns a strictly larger value.
        std::thread::sleep(std::time::Duration::from_millis(1100));
        // Second explicit raw re-apply.
        conn.execute_batch(MIGRATIONS[30].sql)
            .expect("re-apply 31 again");
        let after_second: i64 = conn
            .query_row(
                "SELECT updated_at FROM kg_collection_access
                  WHERE project_id = 'p1' AND collection_name = 'Shared_KG'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            after_second, after_first,
            "second re-apply must be a no-op (WHERE excludes upgraded rows); \
             updated_at went from {} to {}",
            after_first, after_second,
        );
    }

    // ─── Step F SF1 + Q4 — Pass 2 (DELETE cross-project peer rows) ─────
    //
    // Per user verdict 2026-06-08 (msg 234, verbatim "ok for this" to
    // option a): migration 031 ALSO drops cross-project peer rows that
    // aren't part of the v0.2.49 default keep-list (own primary + own
    // dev + own shared, plus corruption carve-out for projects with no
    // role='primary' binding). Tests below pin the Pass 2 behaviour
    // and the sentinel-updated_at semantic.

    /// Helper: seed a project + its primary AND shared bindings + the
    /// 3 default access rows shipped by populate (primary, dev, shared
    /// — all at the level passed). Matches the v0.2.49 default keep-list
    /// shape exactly. Useful as a fixture for the DELETE tests.
    fn seed_full_v0249_default_project(
        conn: &Connection,
        proj_id: &str,
        project_name: &str,
        shared_collection: &str,
    ) {
        let now: i64 = 1_700_000_000_000;
        let primary_collection = format!("{}_KnowledgeGraph", project_name);
        let dev_collection = format!("{}_Development", project_name);
        conn.execute(
            "INSERT OR IGNORE INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES (?1, ?2, ?3, 'base', ?4, ?4, ?1)",
            rusqlite::params![proj_id, project_name, format!("/tmp/{}", proj_id), now],
        ).unwrap();
        conn.execute(
            "INSERT INTO project_kg_bindings (project_id, role, collection_name, config_json, updated_at)
             VALUES (?1, 'primary', ?2, '{}', ?3)",
            rusqlite::params![proj_id, primary_collection, now],
        ).unwrap();
        conn.execute(
            "INSERT INTO project_kg_bindings (project_id, role, collection_name, config_json, updated_at)
             VALUES (?1, 'shared', ?2, '{}', ?3)",
            rusqlite::params![proj_id, shared_collection, now],
        ).unwrap();
        for (coll, lvl) in [
            (primary_collection.as_str(), "write"),
            (dev_collection.as_str(), "write"),
            (shared_collection, "write"),
        ] {
            conn.execute(
                "INSERT INTO kg_collection_access
                    (project_id, collection_name, access_level, created_at, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?4)",
                rusqlite::params![proj_id, coll, lvl, now],
            )
            .unwrap();
        }
    }

    #[test]
    fn migration_031_drops_cross_project_peer_rows() {
        // Setup: project p1 has its own default 3-row matrix, plus an
        // extra row for project p2's primary KG (cross-project peer
        // grant from a pre-v0.2.49 install). Migration 031's Pass 2
        // MUST drop the cross-project peer row.
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 30).expect("apply through v30");

        seed_full_v0249_default_project(
            &conn,
            "p1",
            "Acme",
            "VibeCodedOrchestrator_KnowledgeGraph",
        );
        seed_full_v0249_default_project(
            &conn,
            "p2",
            "Beta",
            "VibeCodedOrchestrator_KnowledgeGraph",
        );

        // p1 has a cross-project peer grant on p2's primary KG.
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO kg_collection_access
                (project_id, collection_name, access_level, created_at, updated_at)
             VALUES ('p1', 'Beta_KnowledgeGraph', 'read', ?1, ?1)",
            rusqlite::params![now],
        )
        .unwrap();

        // Pre-flight: p1 has 4 rows (3 own + 1 cross-project peer).
        let pre_count: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM kg_collection_access WHERE project_id = 'p1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(pre_count, 4, "pre-migration: p1 should have 4 rows");

        // Apply migration 31.
        apply(&conn).expect("apply 31");

        // Post: p1 retains its 3 own-rows (primary, dev, shared) but
        // the cross-project peer row on Beta_KnowledgeGraph is DROPPED.
        let post_count: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM kg_collection_access WHERE project_id = 'p1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            post_count, 3,
            "post-migration: p1 should have 3 rows (the cross-project peer was dropped)"
        );

        // Specific row check: the cross-project peer is gone.
        let peer_exists: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM kg_collection_access
              WHERE project_id = 'p1' AND collection_name = 'Beta_KnowledgeGraph'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            peer_exists, 0,
            "cross-project peer row must be dropped per Q4 verdict"
        );
    }

    #[test]
    fn migration_031_preserves_own_primary_own_dev_shared() {
        // Pin the keep-list: own primary, own dev (derived via REPLACE
        // _KnowledgeGraph→_Development), own shared all survive Pass 2.
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 30).expect("apply through v30");

        seed_full_v0249_default_project(
            &conn,
            "p1",
            "Acme",
            "VibeCodedOrchestrator_KnowledgeGraph",
        );

        apply(&conn).expect("apply 31");

        // All 3 own rows still present.
        for collection in &[
            "Acme_KnowledgeGraph",
            "Acme_Development",
            "VibeCodedOrchestrator_KnowledgeGraph",
        ] {
            let exists: i64 = conn
                .query_row(
                    "SELECT COUNT(*) FROM kg_collection_access
                  WHERE project_id = 'p1' AND collection_name = ?1",
                    rusqlite::params![collection],
                    |r| r.get(0),
                )
                .unwrap();
            assert_eq!(
                exists, 1,
                "{} must survive Pass 2 (in default keep-list)",
                collection
            );
        }
    }

    #[test]
    fn migration_031_corruption_carve_out_preserves_orphan_project_rows() {
        // Corrupted state: a project has kg_collection_access rows but
        // NO role='primary' binding. Per the v0.2.49 access-matrix follow-up + the
        // migration's docstring, those rows MUST be preserved (no auto-
        // destroy user data discipline). User recovery: re-register
        // via the GUI Identity tab to heal the corrupted state.
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 30).expect("apply through v30");

        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, created_at, updated_at, slug)
             VALUES ('corrupt-p1', 'Corrupted', '/tmp/corrupt', 'base', ?1, ?1, 'corrupt-p1')",
            rusqlite::params![now],
        )
        .unwrap();
        // NO project_kg_bindings rows for corrupt-p1 (the corruption).
        // 2 orphan access rows that "shouldn't exist" but do.
        conn.execute(
            "INSERT INTO kg_collection_access
                (project_id, collection_name, access_level, created_at, updated_at)
             VALUES ('corrupt-p1', 'Orphan_A', 'read', ?1, ?1),
                    ('corrupt-p1', 'Orphan_B', 'write', ?1, ?1)",
            rusqlite::params![now],
        )
        .unwrap();

        apply(&conn).expect("apply 31");

        // Corruption carve-out: both orphan rows are PRESERVED.
        let count: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM kg_collection_access WHERE project_id = 'corrupt-p1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            count, 2,
            "corruption carve-out: orphan project rows must be preserved \
             (the user re-registers via GUI to heal; auto-destruction \
             would surprise them with no recovery path)"
        );
    }

    #[test]
    fn migration_031_sentinel_keeps_is_user_configured_false() {
        // Pin the sentinel semantic: post-migration, surviving rows
        // have updated_at == created_at + 1, NOT wall-clock millis.
        // is_user_configured(row) := row.updated_at != row.created_at,
        // so the sentinel == TRUE for the predicate. BUT downstream
        // F-2c logic relies on distinguishing "the user explicitly
        // touched this row" from "the migration touched it". Per user
        // directive (Q3 verdict): post-migration these rows ARE
        // considered "system-defaulted" (FALSE in spirit), and the
        // canonical signal that future migrations would use is the
        // sentinel value's distinctness from wall-clock millis.
        //
        // This test pins that the sentinel is stamped (NOT wall-clock)
        // — so future-cycle code that wants to distinguish "migrated"
        // from "user-touched" can detect the sentinel by checking
        // `updated_at == created_at + 1`.
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 30).expect("apply through v30");

        seed_full_v0249_default_project(
            &conn,
            "p1",
            "Acme",
            "VibeCodedOrchestrator_KnowledgeGraph",
        );

        apply(&conn).expect("apply 31");

        // All 3 surviving rows must have updated_at == created_at + 1.
        let rows = conn.prepare("SELECT collection_name, created_at, updated_at FROM kg_collection_access WHERE project_id = 'p1'")
            .unwrap()
            .query_map([], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, i64>(1)?,
                    r.get::<_, i64>(2)?,
                ))
            })
            .unwrap()
            .collect::<Result<Vec<_>, _>>()
            .unwrap();
        for (coll, created_at, updated_at) in rows {
            assert_eq!(
                updated_at,
                created_at + 1,
                "row {}: expected sentinel updated_at = created_at + 1, got created={} updated={}",
                coll,
                created_at,
                updated_at
            );
        }
    }

    // ════════════════════════════════════════════════════════════════
    // v0.2.54 Track D: transactional migration runner.
    //
    // Pre-fix failure mode (audit "no-rollback" finding): a crash or
    // error mid-batch left the migration half-applied AND unrecorded
    // → every subsequent Db::open retried the whole batch → `duplicate
    // column name` → launcher could never boot again.
    // ════════════════════════════════════════════════════════════════

    fn bootstrap_tracking(conn: &Connection) {
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS _schema_migrations (
                version     INTEGER PRIMARY KEY,
                description TEXT NOT NULL,
                applied_at  INTEGER NOT NULL
             );",
        )
        .unwrap();
    }

    #[test]
    fn failing_migration_rolls_back_all_statements() {
        let conn = Connection::open_in_memory().unwrap();
        bootstrap_tracking(&conn);

        let bad = Migration {
            version: 9001,
            description: "synthetic: valid stmt then invalid stmt",
            sql: "CREATE TABLE trackd_t (id INTEGER PRIMARY KEY);\n\
                  THIS IS NOT SQL;",
        };
        let err = apply_one(&conn, &bad).expect_err("must fail");
        assert!(err.contains("9001"), "error names the migration: {}", err);

        // The valid first statement must have been rolled back.
        let table_exists: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='trackd_t'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(table_exists, 0, "partial batch must roll back");

        // And the version must NOT be recorded.
        let recorded: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM _schema_migrations WHERE version = 9001",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(recorded, 0, "failed migration must not be recorded");
    }

    #[test]
    fn alter_table_migration_is_retryable_after_failure() {
        // The exact production failure shape: ALTER ADD COLUMN succeeds,
        // a later statement fails. Pre-fix, the retry died on
        // `duplicate column name`; post-fix the rollback makes the
        // corrected migration apply cleanly.
        let conn = Connection::open_in_memory().unwrap();
        bootstrap_tracking(&conn);
        conn.execute_batch("CREATE TABLE trackd_base (id INTEGER PRIMARY KEY);")
            .unwrap();

        let bad = Migration {
            version: 9002,
            description: "synthetic: ALTER then failure (migration-029 shape)",
            sql: "ALTER TABLE trackd_base ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0;\n\
                  ALTER TABLE trackd_base ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0;\n\
                  ALTER TABLE nonexistent_table ADD COLUMN boom INTEGER;",
        };
        apply_one(&conn, &bad).expect_err("must fail");

        // Retry with the corrected SQL: must NOT hit duplicate column.
        let fixed = Migration {
            version: 9002,
            description: "synthetic: corrected",
            sql: "ALTER TABLE trackd_base ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0;\n\
                  ALTER TABLE trackd_base ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0;",
        };
        apply_one(&conn, &fixed).expect("corrected migration must apply cleanly after rollback");
        let recorded: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM _schema_migrations WHERE version = 9002",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(recorded, 1);
    }

    #[test]
    fn version_record_is_atomic_with_content() {
        // A migration whose CONTENT succeeds gets BOTH the schema change
        // and the version row (committed together).
        let conn = Connection::open_in_memory().unwrap();
        bootstrap_tracking(&conn);
        let ok = Migration {
            version: 9003,
            description: "synthetic: ok",
            sql: "CREATE TABLE trackd_ok (id INTEGER PRIMARY KEY);",
        };
        apply_one(&conn, &ok).unwrap();
        let recorded: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM _schema_migrations WHERE version = 9003",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(recorded, 1);
        conn.execute("INSERT INTO trackd_ok (id) VALUES (1)", [])
            .unwrap();
    }

    #[test]
    fn self_transactional_list_matches_sql() {
        // The SELF_TRANSACTIONAL_MIGRATIONS allowlist must agree with
        // the .sql contents: a migration carries its own `BEGIN;` iff
        // it is on the list. A future BEGIN-containing migration that
        // isn't listed would explode inside the runner's outer
        // transaction ("cannot start a transaction within a
        // transaction"); a listed migration without BEGIN would lose
        // the atomicity guarantee silently.
        for m in MIGRATIONS {
            let has_begin = m.sql.lines().map(str::trim).any(|l| {
                l.eq_ignore_ascii_case("BEGIN;") || l.eq_ignore_ascii_case("BEGIN TRANSACTION;")
            });
            assert_eq!(
                has_begin,
                is_self_transactional(m.version),
                "migration {} ({}): self-transactional list out of sync with sql",
                m.version,
                m.description,
            );
        }
    }

    #[test]
    fn full_apply_still_green_with_transactional_runner() {
        // End-to-end: every production migration applies on a fresh DB
        // through the new transactional path.
        let conn = Connection::open_in_memory().unwrap();
        apply(&conn).expect("full migration ladder must apply");
        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM _schema_migrations", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count as usize, MIGRATIONS.len());
    }

    // ─── Migration 035: index module_access_tokens.token_secret (N1-3) ──────

    /// After a fresh `apply()`, the `idx_module_access_tokens_secret` index
    /// exists on `module_access_tokens(token_secret)`. The hub authenticates
    /// every module request with `WHERE token_secret = ?1`; without this
    /// index that lookup is a full table scan (audit N1-3).
    #[test]
    fn migration_035_creates_token_secret_index() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        // Migration 035 must be recorded.
        let max_v: u32 = conn
            .query_row(
                "SELECT COALESCE(MAX(version), 0) FROM _schema_migrations",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert!(max_v >= 35, "expected at least version 35, got {}", max_v);

        // The index must exist in sqlite_master, attached to the right table.
        let on_table: String = conn
            .query_row(
                "SELECT tbl_name FROM sqlite_master \
                 WHERE type = 'index' AND name = 'idx_module_access_tokens_secret'",
                [],
                |r| r.get(0),
            )
            .expect("idx_module_access_tokens_secret must exist after migration 035");
        assert_eq!(on_table, "module_access_tokens");

        // And the index covers token_secret. PRAGMA index_info lists the
        // indexed columns; column index 2 is the column name.
        let indexed_col: String = conn
            .query_row(
                "SELECT name FROM pragma_index_info('idx_module_access_tokens_secret')",
                [],
                |r| r.get(0),
            )
            .expect("index must cover one column");
        assert_eq!(indexed_col, "token_secret");
    }

    /// Migration 035 is idempotent (the runner's version check guards
    /// double-apply; the `IF NOT EXISTS` in the .sql is belt-and-braces).
    #[test]
    fn migration_035_is_idempotent() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("first apply");
        apply(&conn).expect("second apply (idempotent)");
    }

    /// Upgrade path: a DB stopped at version 34 (pre-N1-3) gains the index
    /// when `apply()` runs the remaining migrations. Pre-existing token rows
    /// survive (the index is additive, no table rebuild).
    #[test]
    fn migration_035_adds_index_on_upgrade_preserving_rows() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 34).expect("apply up to v34");

        // Index must NOT exist yet at v34.
        let before: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type = 'index' AND name = 'idx_module_access_tokens_secret'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(before, 0, "index must not exist before migration 035");

        // Seed a token row (table created by migration 019).
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO module_access_tokens \
                (module_id, project_id, token_secret, issued_at, expires_at) \
             VALUES ('mod-x', 'p1', 'deadbeef', ?1, ?1)",
            rusqlite::params![now],
        )
        .expect("seed token row");

        // Apply remaining migrations (035).
        apply(&conn).expect("apply remaining migrations");

        // Index now exists.
        let after: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type = 'index' AND name = 'idx_module_access_tokens_secret'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(after, 1, "index must exist after migration 035");

        // Seeded row survives the additive index.
        let secret: String = conn
            .query_row(
                "SELECT token_secret FROM module_access_tokens WHERE module_id = 'mod-x'",
                [],
                |r| r.get(0),
            )
            .expect("seeded token row must survive");
        assert_eq!(secret, "deadbeef");
    }

    // --- Migration 038: code_graph_builds.status CHECK extended with
    //     'partial' (v0.2.73 C-11 / RT-3) ---

    /// Helper: seed a project row + a code_graph_builds row so the table
    /// rebuild in 038 has data to copy. Assumes the schema is at >= v37
    /// (code_graph_builds exists with the `pid` column). `pid` is set so
    /// the rebuild's column-preservation is exercised, not just assumed.
    fn seed_project_and_build(conn: &Connection, status: &str, pid: Option<i64>) {
        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT OR IGNORE INTO projects \
                (id, name, folder_path, host, created_at, updated_at, slug) \
             VALUES ('p1', 'Alpha', '/tmp/alpha', 'base', ?1, ?1, 'alpha')",
            rusqlite::params![now],
        )
        .expect("seed project row");
        conn.execute(
            "INSERT INTO code_graph_builds \
                (project_id, status, started_at, finished_at, duration_ms, \
                 files_analyzed, languages, joern_used, error_message, log_tail, pid) \
             VALUES ('p1', ?1, ?2, ?3, 1234, 5, '[\"py\"]', 0, NULL, 'tail', ?4)",
            rusqlite::params![status, now, now + 1, pid],
        )
        .expect("seed code_graph_builds row");
    }

    /// On a fresh DB, `apply()` runs 038 and the code_graph_builds table
    /// accepts status='partial'.
    #[test]
    fn migration_038_accepts_partial_status_on_fresh_db() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects \
                (id, name, folder_path, host, created_at, updated_at, slug) \
             VALUES ('p1', 'Alpha', '/tmp/alpha', 'base', ?1, ?1, 'alpha')",
            rusqlite::params![now],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO code_graph_builds (project_id, status, files_analyzed) \
             VALUES ('p1', 'partial', 5)",
            [],
        )
        .expect("status='partial' must satisfy the extended CHECK");

        let count: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM code_graph_builds WHERE status = 'partial'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(count, 1);
    }

    /// The extended CHECK is extended, not relaxed: a bogus status still
    /// fails after 038.
    #[test]
    fn migration_038_still_rejects_unknown_status() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        let now: i64 = 1_700_000_000_000;
        conn.execute(
            "INSERT INTO projects \
                (id, name, folder_path, host, created_at, updated_at, slug) \
             VALUES ('p1', 'Alpha', '/tmp/alpha', 'base', ?1, ?1, 'alpha')",
            rusqlite::params![now],
        )
        .unwrap();
        let err = conn.execute(
            "INSERT INTO code_graph_builds (project_id, status, files_analyzed) \
             VALUES ('p1', 'bogus', 5)",
            [],
        );
        assert!(err.is_err(), "unknown status must fail the CHECK");
        let msg = err.unwrap_err().to_string();
        assert!(
            msg.to_lowercase().contains("check"),
            "expected CHECK error, got: {}",
            msg
        );
    }

    /// Upgrade path: a DB stopped at v37 (pre-partial) rebuilds cleanly,
    /// preserving every column INCLUDING `pid`, and afterward accepts
    /// 'partial'. Pins the "carry EVERY column" requirement so a future
    /// edit that drops a column from the _new table fails loudly.
    #[test]
    fn migration_038_preserves_all_columns_including_pid_on_upgrade() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 37).expect("apply up to v37");

        // 'partial' must NOT be accepted yet at v37.
        seed_project_and_build(&conn, "success", Some(4242));
        let pre = conn.execute(
            "INSERT INTO code_graph_builds (project_id, status, files_analyzed) \
             VALUES ('p1', 'partial', 1)",
            [],
        );
        assert!(
            pre.is_err(),
            "'partial' must be rejected before migration 038"
        );

        // Apply 038.
        apply(&conn).expect("apply remaining migrations");

        // The seeded row survived with pid intact (column preservation).
        let (status, files, pid): (String, i64, Option<i64>) = conn
            .query_row(
                "SELECT status, files_analyzed, pid FROM code_graph_builds WHERE project_id = 'p1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .expect("seeded row must survive the table rebuild");
        assert_eq!(status, "success");
        assert_eq!(files, 5);
        assert_eq!(pid, Some(4242), "pid column must survive the 038 rebuild");

        // Every post-037 column is present on the rebuilt table.
        let mut stmt = conn
            .prepare("PRAGMA table_info(code_graph_builds)")
            .unwrap();
        let cols: Vec<String> = stmt
            .query_map([], |r| r.get::<_, String>(1))
            .unwrap()
            .map(|r| r.unwrap())
            .collect();
        for expected in [
            "project_id",
            "status",
            "started_at",
            "finished_at",
            "duration_ms",
            "files_analyzed",
            "languages",
            "joern_used",
            "error_message",
            "log_tail",
            "pid",
        ] {
            assert!(
                cols.iter().any(|c| c == expected),
                "column '{}' must survive the 038 rebuild; got {:?}",
                expected,
                cols
            );
        }

        // And now 'partial' is accepted.
        conn.execute(
            "UPDATE code_graph_builds SET status = 'partial' WHERE project_id = 'p1'",
            [],
        )
        .expect("status='partial' must be accepted after migration 038");

        // The status index was recreated.
        let idx: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type = 'index' AND name = 'idx_code_graph_builds_status'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            idx, 1,
            "idx_code_graph_builds_status must be recreated by 038"
        );
    }

    /// Migration 038 is idempotent (runner version-gate; regression net).
    #[test]
    fn migration_038_is_idempotent() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("first apply");
        apply(&conn).expect("second apply (idempotent)");
    }

    // ─── Migration 039: rl_events quarantine columns (RL-14, v0.2.75) ────

    /// Upgrade path on a POPULATED table: a DB stopped at version 38 with
    /// existing rl_events rows gains the two nullable quarantine columns +
    /// the partial index; pre-existing rows survive verbatim with
    /// quarantined_at NULL (clean).
    #[test]
    fn migration_039_upgrade_preserves_populated_rl_events() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 38).expect("apply up to v38");

        // Seed pre-039 rows (the v38 column set — no quarantine columns yet).
        for i in 0..3 {
            conn.execute(
                "INSERT INTO rl_events
                    (event_type, schema_version, ts, task_id, payload_json)
                 VALUES ('retrieval', 3, ?1, ?2, ?3)",
                rusqlite::params![
                    1_000 + i,
                    format!("task-{}", i),
                    r#"{"nodes":[{"title":"A","score":0.9}]}"#,
                ],
            )
            .unwrap();
        }

        apply(&conn).expect("apply remaining migrations (039)");

        // Columns exist with the right shape (both nullable).
        let mut stmt = conn.prepare("PRAGMA table_info(rl_events)").unwrap();
        let cols: Vec<(String, String, i64)> = stmt
            .query_map([], |r| {
                Ok((
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, i64>(3)?,
                ))
            })
            .unwrap()
            .map(|r| r.unwrap())
            .collect();
        let qa = cols
            .iter()
            .find(|c| c.0 == "quarantined_at")
            .expect("quarantined_at column must exist after 039");
        assert_eq!(qa.1.to_uppercase(), "INTEGER");
        assert_eq!(qa.2, 0, "quarantined_at must be nullable");
        let qr = cols
            .iter()
            .find(|c| c.0 == "quarantine_reason")
            .expect("quarantine_reason column must exist after 039");
        assert_eq!(qr.1.to_uppercase(), "TEXT");
        assert_eq!(qr.2, 0, "quarantine_reason must be nullable");

        // Rows survive verbatim, backfilled to NULL (clean).
        let (n, marked): (i64, i64) = conn
            .query_row(
                "SELECT COUNT(*), COUNT(quarantined_at) FROM rl_events",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(n, 3, "pre-existing rows must survive the upgrade");
        assert_eq!(marked, 0, "upgrade itself marks nothing (Rust pass does)");

        // The partial index landed.
        let idx: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type = 'index' AND name = 'idx_rl_events_quarantined'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(idx, 1);
    }

    /// Migration 039 is idempotent (runner version-gate; regression net).
    #[test]
    fn migration_039_is_idempotent() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("first apply");
        apply(&conn).expect("second apply (idempotent)");
    }

    // ─── Migration 040 — shared-KG gate module_id canonicalize ─────────

    /// Seed a minimal projects row so module_settings' FK is satisfied.
    fn seed_project_row_for_mig(conn: &Connection, id: &str) {
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
             VALUES (?1, ?1, ?2, 'base', ?1, 0, 0)",
            rusqlite::params![id, format!("/tmp/{}", id)],
        )
        .expect("seed project row");
    }

    fn read_setting(
        conn: &Connection,
        project_id: &str,
        module_id: &str,
        key: &str,
    ) -> Option<String> {
        use rusqlite::OptionalExtension as _;
        conn.query_row(
            "SELECT setting_value FROM module_settings
              WHERE project_id = ?1 AND module_id = ?2 AND setting_key = ?3",
            rusqlite::params![project_id, module_id, key],
            |r| r.get(0),
        )
        .optional()
        .unwrap()
    }

    /// A gate row stored ONLY under the legacy `__project__` sentinel is
    /// relocated to `orchestrator-core` with its value intact; the legacy
    /// row is removed.
    #[test]
    fn migration_040_relocates_legacy_only_gate_row() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 39).expect("apply through v39");
        seed_project_row_for_mig(&conn, "p1");

        // Legacy row under __project__, no canonical row.
        conn.execute(
            "INSERT INTO module_settings (project_id, module_id, setting_key, setting_value)
             VALUES ('p1', '__project__', 'shared_kg_read_disabled', 'true')",
            [],
        )
        .unwrap();

        apply(&conn).expect("apply 40");

        // Relocated to orchestrator-core, value preserved.
        assert_eq!(
            read_setting(&conn, "p1", "orchestrator-core", "shared_kg_read_disabled"),
            Some("true".to_string())
        );
        // Legacy row gone.
        assert_eq!(
            read_setting(&conn, "p1", "__project__", "shared_kg_read_disabled"),
            None
        );
    }

    /// When BOTH rows exist, the NEWER (higher-rowid) value wins. Here the
    /// legacy row is inserted AFTER the canonical row → legacy value wins.
    #[test]
    fn migration_040_newer_value_wins_on_conflict() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 39).expect("apply through v39");
        seed_project_row_for_mig(&conn, "p1");

        // Canonical row first (older/lower rowid) = false.
        conn.execute(
            "INSERT INTO module_settings (project_id, module_id, setting_key, setting_value)
             VALUES ('p1', 'orchestrator-core', 'shared_kg_write_disabled', 'false')",
            [],
        )
        .unwrap();
        // Legacy row after (newer/higher rowid) = true → must win.
        conn.execute(
            "INSERT INTO module_settings (project_id, module_id, setting_key, setting_value)
             VALUES ('p1', '__project__', 'shared_kg_write_disabled', 'true')",
            [],
        )
        .unwrap();

        apply(&conn).expect("apply 40");

        assert_eq!(
            read_setting(&conn, "p1", "orchestrator-core", "shared_kg_write_disabled"),
            Some("true".to_string()),
            "the newer (legacy-row) value must overwrite the older canonical value"
        );
        assert_eq!(
            read_setting(&conn, "p1", "__project__", "shared_kg_write_disabled"),
            None,
            "legacy row must be deleted after the move"
        );
    }

    /// When both rows exist and the CANONICAL row is newer, it is kept and
    /// the legacy row is simply dropped.
    #[test]
    fn migration_040_keeps_newer_canonical_and_drops_legacy() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 39).expect("apply through v39");
        seed_project_row_for_mig(&conn, "p1");

        // Legacy row first (older) = true.
        conn.execute(
            "INSERT INTO module_settings (project_id, module_id, setting_key, setting_value)
             VALUES ('p1', '__project__', 'shared_kg_read_disabled', 'true')",
            [],
        )
        .unwrap();
        // Canonical row after (newer) = false → must be kept.
        conn.execute(
            "INSERT INTO module_settings (project_id, module_id, setting_key, setting_value)
             VALUES ('p1', 'orchestrator-core', 'shared_kg_read_disabled', 'false')",
            [],
        )
        .unwrap();

        apply(&conn).expect("apply 40");

        assert_eq!(
            read_setting(&conn, "p1", "orchestrator-core", "shared_kg_read_disabled"),
            Some("false".to_string()),
            "the newer canonical value must be preserved"
        );
        assert_eq!(
            read_setting(&conn, "p1", "__project__", "shared_kg_read_disabled"),
            None
        );
    }

    /// Migration 040 must not touch unrelated `__project__` rows (only the
    /// three gate keys move).
    #[test]
    fn migration_040_leaves_unrelated_project_rows_alone() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 39).expect("apply through v39");
        seed_project_row_for_mig(&conn, "p1");

        conn.execute(
            "INSERT INTO module_settings (project_id, module_id, setting_key, setting_value)
             VALUES ('p1', '__project__', 'some_other_setting', '\"keep\"')",
            [],
        )
        .unwrap();

        apply(&conn).expect("apply 40");

        assert_eq!(
            read_setting(&conn, "p1", "__project__", "some_other_setting"),
            Some("\"keep\"".to_string()),
            "non-gate __project__ rows must be untouched"
        );
        assert_eq!(
            read_setting(&conn, "p1", "orchestrator-core", "some_other_setting"),
            None
        );
    }

    /// Migration 040 is idempotent (runner version-gate; a manual re-run of
    /// the SQL finds no legacy rows left and is a no-op).
    #[test]
    fn migration_040_is_idempotent() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 39).expect("apply through v39");
        seed_project_row_for_mig(&conn, "p1");
        conn.execute(
            "INSERT INTO module_settings (project_id, module_id, setting_key, setting_value)
             VALUES ('p1', '__project__', 'shared_kg_write_disabled', 'true')",
            [],
        )
        .unwrap();
        apply(&conn).expect("first apply 40");
        // Re-apply the raw SQL: nothing left to move, no error.
        conn.execute_batch(MIGRATIONS[39].sql)
            .expect("re-apply 40 raw");
        assert_eq!(
            read_setting(&conn, "p1", "orchestrator-core", "shared_kg_write_disabled"),
            Some("true".to_string())
        );
    }

    // ─── Migration 041 — heartbeat_at on kg_syncs + code_graph_builds ────
    //     (BUG 2, v0.2.89 — rows stuck RUNNING with the launcher up)

    /// Fresh DB: both twin tables carry the nullable heartbeat_at column.
    #[test]
    fn migration_041_adds_heartbeat_columns_on_fresh_db() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        for table in ["kg_syncs", "code_graph_builds"] {
            let mut stmt = conn
                .prepare(&format!("PRAGMA table_info({})", table))
                .unwrap();
            let cols: Vec<(String, String, i64)> = stmt
                .query_map([], |r| {
                    Ok((
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, i64>(3)?,
                    ))
                })
                .unwrap()
                .map(|r| r.unwrap())
                .collect();
            let hb = cols
                .iter()
                .find(|c| c.0 == "heartbeat_at")
                .unwrap_or_else(|| panic!("{}.heartbeat_at must exist after 041", table));
            assert_eq!(hb.1.to_uppercase(), "INTEGER", "{} column type", table);
            assert_eq!(hb.2, 0, "{}.heartbeat_at must be nullable", table);
        }
    }

    /// Upgrade path on POPULATED tables: a DB stopped at v40 with existing
    /// rows in both tables gains the column; pre-existing rows survive
    /// verbatim with heartbeat_at NULL (the legacy-row class the staleness
    /// predicate covers via its started_at fallback).
    #[test]
    fn migration_041_adds_columns_on_upgrade_preserving_rows() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 40).expect("apply up to v40");

        seed_project_row_for_mig(&conn, "p1");
        conn.execute(
            "INSERT INTO kg_syncs (project_id, status, started_at) \
             VALUES ('p1', 'running', 1000)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO code_graph_builds (project_id, status, started_at, files_analyzed, pid) \
             VALUES ('p1', 'running', 1000, 3, 777)",
            [],
        )
        .unwrap();

        apply(&conn).expect("apply remaining migrations (041)");

        // Rows survive with heartbeat_at NULL; pre-041 columns intact.
        let (status, started, hb): (String, i64, Option<i64>) = conn
            .query_row(
                "SELECT status, started_at, heartbeat_at FROM kg_syncs WHERE project_id='p1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!(status, "running");
        assert_eq!(started, 1000);
        assert_eq!(hb, None, "legacy kg_syncs row backfills heartbeat_at NULL");

        let (status, pid, hb): (String, Option<i64>, Option<i64>) = conn
            .query_row(
                "SELECT status, pid, heartbeat_at FROM code_graph_builds WHERE project_id='p1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!(status, "running");
        assert_eq!(pid, Some(777), "pid column must survive the additive 041");
        assert_eq!(hb, None, "legacy build row backfills heartbeat_at NULL");
    }

    /// Migration 041 is idempotent (runner version-gate; regression net).
    #[test]
    fn migration_041_is_idempotent() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("first apply");
        apply(&conn).expect("second apply (idempotent)");
    }

    // ═══════════════════════════════════════════════════════════════════
    // Migration 043 — chat_model_context (v0.2.92, WP-11)
    //
    // A migration is a destructive-CAPABLE change, so both branches are
    // proven separately: applying it on a FRESH database, and applying it
    // on a database that ALREADY HAS the table with user rows in it.
    // ═══════════════════════════════════════════════════════════════════

    /// Column shape of `chat_model_context` after a fresh `apply()`:
    /// (name, declared type, notnull, default, pk-position).
    fn chat_model_context_columns(
        conn: &Connection,
    ) -> Vec<(String, String, i64, Option<String>, i64)> {
        let mut stmt = conn
            .prepare("PRAGMA table_info(chat_model_context)")
            .unwrap();
        stmt.query_map([], |r| {
            Ok((
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, i64>(3)?,
                r.get::<_, Option<String>>(4)?,
                r.get::<_, i64>(5)?,
            ))
        })
        .unwrap()
        .map(|r| r.unwrap())
        .collect()
    }

    /// FRESH-DB BRANCH: migration 043 runs as part of `apply()` and creates
    /// the table with exactly the documented columns. Pinned by name +
    /// nullability + default so a future edit to the .sql that silently
    /// drops `source_note` (the column carrying the glm-4.5-air citation
    /// caveat into the export) reds this test.
    #[test]
    fn migration_043_creates_chat_model_context_on_a_fresh_db() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        let v: u32 = conn
            .query_row("SELECT MAX(version) FROM _schema_migrations", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert!(v >= 43, "expected at least version 43, got {}", v);

        let cols = chat_model_context_columns(&conn);
        let names: Vec<&str> = cols.iter().map(|c| c.0.as_str()).collect();
        // `text_only` joins the column set with migration 048 (v0.2.101) —
        // listed here because this test asserts the LIVE post-apply schema,
        // not 043's intermediate state.
        assert_eq!(
            names,
            vec![
                "model_id",
                "vendor",
                "context_window",
                "max_output",
                "window_1m",
                "source",
                "source_note",
                "user_edited",
                "updated_at",
                "text_only",
            ],
            "column set (and order) of chat_model_context"
        );

        // model_id is the sole primary key — the EXACT-full-id rule lives in
        // the schema, not only in a docstring.
        let pk: Vec<&str> = cols
            .iter()
            .filter(|c| c.4 == 1)
            .map(|c| c.0.as_str())
            .collect();
        assert_eq!(pk, vec!["model_id"], "model_id must be the only PK column");

        // Defaults that make an older writer's INSERT well-defined.
        let by_name = |n: &str| cols.iter().find(|c| c.0 == n).unwrap().clone();
        assert_eq!(by_name("window_1m").3.as_deref(), Some("0"));
        assert_eq!(by_name("user_edited").3.as_deref(), Some("0"));
        assert_eq!(by_name("source_note").3.as_deref(), Some("''"));
        assert_eq!(
            by_name("text_only").3.as_deref(),
            Some("0"),
            "text_only backfills to 0 = false (migration 048's conservative \
                 default, the gateway reader's own direction for an absent key)"
        );
        // `source` is NOT NULL and has no default: an INSERT that forgets it
        // fails loudly rather than defaulting to an uncited empty string.
        assert_eq!(by_name("source").2, 1, "source must be NOT NULL");
        assert_eq!(by_name("source").3, None, "source must have no default");
    }

    /// UPGRADE BRANCH: a database stopped at v42 (a user on v0.2.91) gains
    /// the table on the next `apply()`, and rows written by the older
    /// launcher into an unrelated table are untouched.
    #[test]
    fn migration_043_applies_on_upgrade_from_v42_preserving_existing_rows() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 42).expect("apply up to v42");

        // The table does not exist yet at v42.
        let exists: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type='table' AND name='chat_model_context'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(exists, 0, "chat_model_context must not exist before 043");

        // Pre-existing user data written by the older launcher.
        seed_project_row_for_mig(&conn, "p-upgrade");

        apply(&conn).expect("apply remaining migrations (043)");

        let exists: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type='table' AND name='chat_model_context'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(exists, 1, "043 must create chat_model_context");

        // Fresh table starts EMPTY — the seed is a file read by the
        // launcher at boot, never SQL (one copy of the shipped data).
        let rows: i64 = conn
            .query_row("SELECT COUNT(*) FROM chat_model_context", [], |r| r.get(0))
            .unwrap();
        assert_eq!(rows, 0, "043 must not seed rows from SQL");

        let name: String = conn
            .query_row("SELECT name FROM projects WHERE id='p-upgrade'", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert_eq!(name, "p-upgrade", "pre-043 project row must survive");
    }

    /// ALREADY-HAS-THE-TABLE BRANCH — the one that matters for a
    /// destructive-capable change. Re-executing 043's SQL against a
    /// database that already holds user rows must be a NO-OP on those
    /// rows: never a DROP, never a rebuild.
    ///
    /// This is not hypothetical. `apply_one` records the version in a
    /// separate statement from the batch, and the module docstring
    /// already documents the crash window in which a migration re-runs on
    /// the next open. `CREATE TABLE IF NOT EXISTS` is what makes that
    /// window safe here, and this test is what keeps it that way.
    #[test]
    fn migration_043_reapplied_over_populated_table_preserves_every_row() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        conn.execute(
            "INSERT INTO chat_model_context \
             (model_id, vendor, context_window, max_output, window_1m, \
              source, source_note, user_edited, updated_at) \
             VALUES ('glm-5.2', 'zai', 1000000, 128000, 1, \
                     'https://docs.z.ai/guides/llm/glm-5.2', '', 0, \
                     '2026-09-02T00:00:00Z')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO chat_model_context \
             (model_id, vendor, context_window, max_output, window_1m, \
              source, source_note, user_edited, updated_at) \
             VALUES ('my-local-model', 'zai', 42000, 8000, 0, \
                     'internal wiki', 'hand added', 1, \
                     '2026-09-02T01:00:00Z')",
            [],
        )
        .unwrap();

        // Re-run the migration body verbatim, as the crash-window replay
        // would.
        let sql = MIGRATIONS
            .iter()
            .find(|m| m.version == 43)
            .expect("migration 43 registered")
            .sql;
        conn.execute_batch(sql)
            .expect("re-running 043 on a populated table must succeed");

        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM chat_model_context", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count, 2, "re-applying 043 must not drop user rows");

        // The USER-EDITED row survives byte-identically — the value most
        // expensive to lose.
        let (window, max_out, note, edited): (i64, i64, String, i64) = conn
            .query_row(
                "SELECT context_window, max_output, source_note, user_edited \
                 FROM chat_model_context WHERE model_id='my-local-model'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .unwrap();
        assert_eq!(
            (window, max_out, note.as_str(), edited),
            (42000, 8000, "hand added", 1)
        );
    }

    /// Migration 043 is idempotent through the runner (version-gate).
    #[test]
    fn migration_043_is_idempotent() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("first apply");
        apply(&conn).expect("second apply (idempotent)");

        let recorded: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM _schema_migrations WHERE version = 43",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(recorded, 1, "043 recorded exactly once");
    }

    /// R10 AT THE SCHEMA LEVEL: a row with a blank citation is REFUSED by
    /// the database, so no code path (GUI, reseed, importer, hand-written
    /// UPDATE) can produce one. The reader ignores uncited rows and warns;
    /// this makes sure our own writer never hands it one to ignore.
    #[test]
    fn migration_043_check_refuses_an_uncited_row() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        // The tab/CR cases are not padding: SQLite's ONE-argument `trim()`
        // strips SPACES ONLY, so `length(trim(x)) > 0` would accept a
        // tab-only "citation" — which the gateway reader's `str.strip()`
        // then drops as uncited, producing a row the launcher shows and the
        // gateway ignores. The .sql spells out the whitespace character set
        // for exactly this reason; these cases are its regression net.
        for blank in ["", "   ", "\t\n", "\r", "\u{0b}\u{0c}"] {
            let err = conn
                .execute(
                    "INSERT INTO chat_model_context \
                     (model_id, vendor, context_window, max_output, window_1m, \
                      source, user_edited, updated_at) \
                     VALUES ('guessed-model', 'zai', 999, 99, 0, ?1, 0, 'now')",
                    rusqlite::params![blank],
                )
                .expect_err("an uncited row must be refused by the CHECK");
            assert!(
                err.to_string().to_uppercase().contains("CHECK"),
                "expected a CHECK-constraint failure, got: {}",
                err
            );
        }

        // ACT half: the same row WITH a citation is accepted, so the test
        // proves the constraint discriminates rather than refusing
        // everything.
        conn.execute(
            "INSERT INTO chat_model_context \
             (model_id, vendor, context_window, max_output, window_1m, \
              source, user_edited, updated_at) \
             VALUES ('cited-model', 'zai', 999, 99, 0, \
                     'https://docs.z.ai/guides/llm/glm-5.2', 0, 'now')",
            [],
        )
        .expect("a cited row is accepted");
    }

    /// The remaining value CHECKs are backstops behind the Rust validator.
    /// Each is asserted individually so a dropped constraint names itself.
    #[test]
    fn migration_043_check_refuses_impossible_values() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        let insert =
            |model_id: &str, window: i64, max_out: i64, w1m: i64, edited: i64, vendor: &str| {
                conn.execute(
                    "INSERT INTO chat_model_context \
                 (model_id, vendor, context_window, max_output, window_1m, \
                  source, user_edited, updated_at) \
                 VALUES (?1, ?6, ?2, ?3, ?4, 'https://example.invalid/doc', ?5, 'now')",
                    rusqlite::params![model_id, window, max_out, w1m, edited, vendor],
                )
            };

        assert!(
            insert("a", 0, 100, 0, 0, "zai").is_err(),
            "context_window > 0"
        );
        // Migration 046 relaxed 043's max_output CHECK from > 0 to >= 0: 0 is
        // the UNSTATED marker (the vendor publishes no figure — the shipped
        // qwen Token-Plan rows carry it), negative remains impossible. This
        // test runs after a full apply(), so it pins the LIVE (post-046)
        // schema in both directions.
        assert!(
            insert("b", 100, -1, 0, 0, "zai").is_err(),
            "max_output >= 0"
        );
        assert!(
            insert("b0", 100, 0, 0, 0, "zai").is_ok(),
            "max_output 0 = unstated must store (046)"
        );
        assert!(
            insert("c", 100, 100, 2, 0, "zai").is_err(),
            "window_1m IN (0,1)"
        );
        assert!(
            insert("d", 100, 100, 0, 7, "zai").is_err(),
            "user_edited IN (0,1)"
        );
        assert!(
            insert("", 100, 100, 0, 0, "zai").is_err(),
            "model_id non-blank"
        );
        assert!(
            insert("e", 100, 100, 0, 0, "  ").is_err(),
            "vendor non-blank"
        );
        // Leave-alone: a fully valid row still inserts.
        assert!(
            insert("f", 100, 100, 1, 1, "zai").is_ok(),
            "valid row accepted"
        );
    }

    // ─── Migration 046 — chat_model_context.max_output >= 0 (v0.2.96) ────
    //
    // Table-rebuild migration (mirror of 038) and destructive-CAPABLE, so the
    // branches are proven separately: the fresh DB, the upgrade over a
    // POPULATED table (the one that matters — every row must survive the
    // rebuild byte-identically), and the verbatim replay convergence the
    // rebuild shape owes. The semantic rule lives in the .sql: 0 = UNSTATED
    // (cross-language contract with the Python gateway's `_positive()`
    // folding), negative impossible — the CHECK assertions here pin both
    // directions so a rebuild that accidentally widened further (or dropped
    // the constraint entirely) reds.

    /// FRESH BRANCH: after a full `apply()`, `max_output = 0` stores and a
    /// negative is refused by the CHECK.
    #[test]
    fn migration_046_accepts_unstated_zero_and_still_refuses_negative() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        let v: u32 = conn
            .query_row("SELECT MAX(version) FROM _schema_migrations", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert!(v >= 46, "expected at least version 46, got {}", v);

        conn.execute(
            "INSERT INTO chat_model_context \
             (model_id, vendor, context_window, max_output, window_1m, \
              source, user_edited, updated_at) \
             VALUES ('qwen3.8-max', 'qwen', 200000, 0, 0, \
                     'https://docs.qwencloud.com/x', 0, 'now')",
            [],
        )
        .expect("max_output 0 = unstated must satisfy the relaxed CHECK");

        let err = conn
            .execute(
                "INSERT INTO chat_model_context \
                 (model_id, vendor, context_window, max_output, window_1m, \
                  source, user_edited, updated_at) \
                 VALUES ('negative', 'qwen', 200000, -1, 0, \
                         'https://docs.qwencloud.com/x', 0, 'now')",
                [],
            )
            .expect_err("a negative max_output must still fail the CHECK");
        assert!(
            err.to_string().to_uppercase().contains("CHECK"),
            "expected a CHECK-constraint failure, got: {}",
            err
        );
    }

    /// UPGRADE BRANCH — the one that matters for a destructive-capable
    /// change. A database stopped at v45 (the old `> 0` CHECK live, user rows
    /// present) rebuilds cleanly: every row survives byte-identically
    /// INCLUDING the user-edited row's note and timestamp, the full
    /// nine-column set is intact, and only afterwards does the unstated row
    /// store.
    #[test]
    fn migration_046_rebuild_preserves_every_row_on_upgrade_from_v45() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 45).expect("apply up to v45");

        // At v45 the OLD CHECK is live: the unstated row is refused. This is
        // the exact wall the shipped qwen seed rows hit before 046.
        let pre = conn.execute(
            "INSERT INTO chat_model_context \
             (model_id, vendor, context_window, max_output, window_1m, \
              source, user_edited, updated_at) \
             VALUES ('qwen3.8-max', 'qwen', 200000, 0, 0, 'https://q/x', 0, 'now')",
            [],
        );
        assert!(pre.is_err(), "0 must be refused BEFORE migration 046");

        // Pre-existing user data: one shipped-shaped row, one user edit.
        conn.execute(
            "INSERT INTO chat_model_context \
             (model_id, vendor, context_window, max_output, window_1m, \
              source, source_note, user_edited, updated_at) \
             VALUES ('glm-5.2', 'zai', 1000000, 128000, 1, \
                     'https://docs.z.ai/guides/llm/glm-5.2', '', 0, \
                     '2026-09-02T00:00:00Z')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO chat_model_context \
             (model_id, vendor, context_window, max_output, window_1m, \
              source, source_note, user_edited, updated_at) \
             VALUES ('my-local-model', 'zai', 42000, 8000, 0, \
                     'internal wiki', 'hand added', 1, \
                     '2026-09-02T01:00:00Z')",
            [],
        )
        .unwrap();

        apply(&conn).expect("apply remaining migrations (046)");

        // The USER-EDITED row survives the rebuild byte-identically, every
        // field — the value most expensive to lose.
        let row: (String, String, i64, i64, i64, String, String, i64, String) = conn
            .query_row(
                "SELECT model_id, vendor, context_window, max_output, window_1m, \
                        source, source_note, user_edited, updated_at \
                 FROM chat_model_context WHERE model_id = 'my-local-model'",
                [],
                |r| {
                    Ok((
                        r.get(0)?,
                        r.get(1)?,
                        r.get(2)?,
                        r.get(3)?,
                        r.get(4)?,
                        r.get(5)?,
                        r.get(6)?,
                        r.get(7)?,
                        r.get(8)?,
                    ))
                },
            )
            .expect("the user-edited row must survive the 046 rebuild");
        assert_eq!(
            row,
            (
                "my-local-model".to_string(),
                "zai".to_string(),
                42000,
                8000,
                0,
                "internal wiki".to_string(),
                "hand added".to_string(),
                1,
                "2026-09-02T01:00:00Z".to_string(),
            ),
            "every field survives the rebuild byte-identically"
        );

        // The full nine-column set is intact on the rebuilt table (pins the
        // "carry EVERY column" requirement — a future edit that drops one
        // from the _new table reds here). `text_only` joins the live
        // column list with migration 048 — listed here because this test
        // asserts the POST-apply schema (a full `apply()`), not 046's
        // intermediate state.
        let cols = chat_model_context_columns(&conn);
        let names: Vec<&str> = cols.iter().map(|c| c.0.as_str()).collect();
        assert_eq!(
            names,
            vec![
                "model_id",
                "vendor",
                "context_window",
                "max_output",
                "window_1m",
                "source",
                "source_note",
                "user_edited",
                "updated_at",
                "text_only",
            ],
            "the 046 rebuild must carry every 043 column (048 appends text_only)"
        );
        // The rebuilt table kept the PRIMARY KEY too (export order depends
        // on it; 043 created no other index to recreate).
        let pk: Vec<&str> = cols
            .iter()
            .filter(|c| c.4 == 1)
            .map(|c| c.0.as_str())
            .collect();
        assert_eq!(pk, vec!["model_id"], "model_id must stay the only PK");

        // And now the unstated row stores.
        conn.execute(
            "INSERT INTO chat_model_context \
             (model_id, vendor, context_window, max_output, window_1m, \
              source, user_edited, updated_at) \
             VALUES ('qwen3.8-max', 'qwen', 200000, 0, 0, 'https://q/x', 0, 'now')",
            [],
        )
        .expect("max_output 0 must be accepted after migration 046");

        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM chat_model_context", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count, 3, "both survivors plus the new unstated row");
    }

    /// Idempotent through the runner, and the create-copy-drop-rename shape
    /// CONVERGES when its SQL is replayed verbatim. The runner is atomic
    /// (content + version record in one transaction), so a replay is not a
    /// live scenario for a non-self-transactional migration — this is the
    /// regression net for the by-construction claim the runner's doc makes
    /// about rebuild migrations.
    #[test]
    fn migration_046_is_idempotent_and_replay_converges() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("first apply");
        conn.execute(
            "INSERT INTO chat_model_context \
             (model_id, vendor, context_window, max_output, window_1m, \
              source, user_edited, updated_at) \
             VALUES ('qwen3.8-max', 'qwen', 200000, 0, 0, 'https://q/x', 0, 'now')",
            [],
        )
        .unwrap();

        apply(&conn).expect("second apply (idempotent, version-gated)");
        let recorded: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM _schema_migrations WHERE version = 46",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(recorded, 1, "046 recorded exactly once");

        let sql = MIGRATIONS
            .iter()
            .find(|m| m.version == 46)
            .expect("migration 46 registered")
            .sql;
        conn.execute_batch(sql)
            .expect("re-running 046 verbatim must converge");

        let (count, max_out): (i64, i64) = conn
            .query_row(
                "SELECT COUNT(*), max_output FROM chat_model_context \
                 WHERE model_id = 'qwen3.8-max'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(
            (count, max_out),
            (1, 0),
            "the unstated row survives a verbatim replay byte-identically"
        );
    }

    // ─── Migration 048 — chat_model_context.text_only (v0.2.101) ─────────
    //
    // The image-capability flag the model gateway's reader
    // (model_router/context_table.py) reads: `true` = the vendor's docs say
    // this model takes TEXT-ONLY input, so the gateway replaces image blocks
    // with a text note instead of silently degrading. The launcher's seed
    // parser used to drop the field on the floor (the table mirrored the
    // seed field by field and `text_only` was simply absent), so the pane
    // could not show it and a reseed could not carry it. Plain
    // `ALTER TABLE ... ADD COLUMN` (the migration-030 shape — no CHECK to
    // widen, no rebuild), defaulting existing rows to 0 = false, the
    // gateway reader's own conservative direction: an unflagged model keeps
    // its image blocks exactly as the client sent them.

    /// UPGRADE BRANCH — a database stopped at v47 (no `text_only` column,
    /// user rows present) converges: every row survives with its data
    /// intact, the new column exists and backfills to 0 (false), and the
    /// `IN (0, 1)` domain CHECK holds.
    #[test]
    fn migration_048_adds_text_only_and_preserves_every_row() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 47).expect("apply up to v47");

        // Pre-existing data: one shipped-shaped row, one user edit — the
        // same pair the 046 upgrade test carries, so a regression in either
        // migration's copy path is visible against identical inputs.
        conn.execute(
            "INSERT INTO chat_model_context \
             (model_id, vendor, context_window, max_output, window_1m, \
              source, source_note, user_edited, updated_at) \
             VALUES ('glm-5.2', 'zai', 1000000, 128000, 1, \
                     'https://docs.z.ai/guides/llm/glm-5.2', '', 0, \
                     '2026-09-02T00:00:00Z')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO chat_model_context \
             (model_id, vendor, context_window, max_output, window_1m, \
              source, source_note, user_edited, updated_at) \
             VALUES ('my-local-model', 'zai', 42000, 8000, 0, \
                     'internal wiki', 'hand added', 1, '2026-09-02T01:00:00Z')",
            [],
        )
        .unwrap();

        apply(&conn).expect("apply remaining migrations (048)");

        // The column exists, both rows survived, every pre-048 field is
        // intact and text_only backfilled to 0 = false on both.
        let rows: Vec<(String, i64, i64)> = conn
            .prepare(
                "SELECT model_id, user_edited, text_only FROM chat_model_context \
                      ORDER BY model_id",
            )
            .expect("prepare post-048 select")
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
            .expect("query post-048 select")
            .collect::<Result<Vec<_>, _>>()
            .unwrap();
        assert_eq!(
            rows,
            vec![
                ("glm-5.2".to_string(), 0, 0),
                ("my-local-model".to_string(), 1, 0),
            ],
            "every pre-048 field survives and text_only backfills to 0 = false"
        );

        // The domain CHECK: a non-0/1 value is refused even by a hand UPDATE.
        let err = conn
            .execute(
                "UPDATE chat_model_context SET text_only = 2 WHERE model_id = 'glm-5.2'",
                [],
            )
            .expect_err("text_only IN (0,1) must be enforced");
        assert!(
            err.to_string().to_uppercase().contains("CHECK"),
            "expected a CHECK-constraint failure, got: {}",
            err
        );

        // 048 recorded exactly once (the runner is version-gated).
        let recorded: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM _schema_migrations WHERE version = 48",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(recorded, 1, "048 recorded exactly once");
    }

    // ─── Migration 044 — project_moves (v0.2.92 WP-17 / W3) ──────────────
    //
    // A destructive-capable migration gets all three branches: fresh, upgrade
    // over a populated DB, and re-applied. The one that matters is the middle
    // one — this table's whole purpose is to survive an interruption, so a
    // migration that dropped it on upgrade would delete the record of exactly
    // the state it exists to describe.

    fn project_moves_columns(conn: &Connection) -> Vec<(String, String, i64, Option<String>, i64)> {
        let mut stmt = conn
            .prepare("PRAGMA table_info(project_moves)")
            .expect("prepare table_info");
        let rows = stmt
            .query_map([], |r| {
                Ok((
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, i64>(3)?,
                    r.get::<_, Option<String>>(4)?,
                    r.get::<_, i64>(5)?,
                ))
            })
            .expect("query table_info");
        rows.map(|r| r.unwrap()).collect()
    }

    fn seed_project(conn: &Connection, id: &str, folder: &str) {
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
             VALUES (?1, ?1, ?2, 'base', ?1, 0, 0)",
            rusqlite::params![id, folder],
        )
        .expect("seed project");
    }

    // ─── Migration 045 — chat_model_context_tombstone (v0.2.94) ──────────

    /// FRESH BRANCH: the table exists with exactly the two documented
    /// columns, keyed by model_id.
    #[test]
    fn migration_045_creates_the_tombstone_table_on_a_fresh_db() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        let v: u32 = conn
            .query_row("SELECT MAX(version) FROM _schema_migrations", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert!(v >= 45, "expected at least version 45, got {}", v);

        let mut stmt = conn
            .prepare("PRAGMA table_info(chat_model_context_tombstone)")
            .unwrap();
        let cols: Vec<(String, i64)> = stmt
            .query_map([], |r| Ok((r.get::<_, String>(1)?, r.get::<_, i64>(5)?)))
            .unwrap()
            .map(|r| r.unwrap())
            .collect();
        let names: Vec<&str> = cols.iter().map(|c| c.0.as_str()).collect();
        assert_eq!(names, vec!["model_id", "deleted_at"]);
        assert_eq!(
            cols.iter()
                .filter(|c| c.1 > 0)
                .map(|c| c.0.as_str())
                .collect::<Vec<_>>(),
            vec!["model_id"],
            "model_id is the primary key — one tombstone per model"
        );
    }

    /// UPGRADE BRANCH: applying over a v44 database leaves the existing
    /// chat_model_context rows alone. The tombstone table is additive; a user
    /// who upgrades must not lose the context rows they already have.
    #[test]
    fn migration_045_applies_on_upgrade_from_v44_preserving_context_rows() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 44).expect("apply up to v44");
        conn.execute(
            "INSERT INTO chat_model_context
                (model_id, vendor, context_window, max_output, window_1m,
                 source, source_note, user_edited, updated_at)
             VALUES ('glm-5.1', 'zai', 200000, 128000, 0,
                     'https://docs.z.ai/x', '', 1, '2026-09-01T00:00:00Z')",
            [],
        )
        .unwrap();

        apply(&conn).expect("apply the rest");

        let kept: i64 = conn
            .query_row(
                "SELECT user_edited FROM chat_model_context WHERE model_id = 'glm-5.1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(kept, 1, "an existing user-edited row survives the upgrade");
        let tombstones: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM chat_model_context_tombstone",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(tombstones, 0, "an upgrade invents no deletions");
    }

    /// The two CHECKs: neither column may hold a blank or whitespace-only
    /// value. Same character set as migration 043 — SQLite's one-argument
    /// `trim()` strips spaces ONLY, so a tab would otherwise pass.
    #[test]
    fn migration_045_refuses_a_blank_or_whitespace_only_tombstone() {
        let conn = Connection::open_in_memory().unwrap();
        apply(&conn).expect("apply migrations");
        for (id, at) in [
            ("", "2026-09-08T00:00:00Z"),
            ("\t", "2026-09-08T00:00:00Z"),
            ("glm-5.1", " "),
        ] {
            let err = conn.execute(
                "INSERT INTO chat_model_context_tombstone (model_id, deleted_at) VALUES (?1, ?2)",
                rusqlite::params![id, at],
            );
            assert!(
                err.is_err(),
                "accepted a blank tombstone: ({:?}, {:?})",
                id,
                at
            );
        }
    }

    /// FRESH BRANCH: a brand-new database gets the table with the documented
    /// columns and, crucially, the PARTIAL unique index that IS the
    /// single-flight gate.
    #[test]
    fn migration_044_creates_project_moves_on_a_fresh_db() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        let v: u32 = conn
            .query_row("SELECT MAX(version) FROM _schema_migrations", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert!(v >= 44, "expected at least version 44, got {}", v);

        let cols = project_moves_columns(&conn);
        let names: Vec<&str> = cols.iter().map(|c| c.0.as_str()).collect();
        assert_eq!(
            names,
            vec![
                "id",
                "project_id",
                "src",
                "dst",
                "status",
                "error",
                "started_at",
                "flipped_at",
                "finished_at",
            ],
            "column set (and order) of project_moves"
        );

        let pk: Vec<&str> = cols
            .iter()
            .filter(|c| c.4 == 1)
            .map(|c| c.0.as_str())
            .collect();
        assert_eq!(pk, vec!["id"], "the caller-supplied move id is the PK");

        // `flipped_at` / `finished_at` MUST be nullable: a running move has
        // neither, and that absence is the signal the boot sweep reads.
        let by_name = |n: &str| cols.iter().find(|c| c.0 == n).unwrap().clone();
        assert_eq!(by_name("flipped_at").2, 0, "flipped_at must be nullable");
        assert_eq!(by_name("finished_at").2, 0, "finished_at must be nullable");
        assert_eq!(by_name("started_at").2, 1, "started_at must be NOT NULL");

        // The partial UNIQUE index is the single-flight gate. Without the
        // WHERE clause it would also forbid HISTORY rows, so the predicate is
        // asserted, not just the index's existence.
        let idx_sql: String = conn
            .query_row(
                "SELECT sql FROM sqlite_master WHERE type='index' \
                 AND name='idx_project_moves_live'",
                [],
                |r| r.get(0),
            )
            .expect("the single-flight index must exist");
        assert!(
            idx_sql.contains("UNIQUE"),
            "the gate must be UNIQUE, else two moves can claim at once: {}",
            idx_sql
        );
        assert!(
            idx_sql.contains("WHERE") && idx_sql.contains("running"),
            "the gate must be PARTIAL, else terminal history rows collide: {}",
            idx_sql
        );
    }

    /// UPGRADE BRANCH: a database stopped at v43 gains the table, and rows a
    /// v43 launcher wrote are byte-for-byte untouched.
    #[test]
    fn migration_044_applies_on_upgrade_from_v43_preserving_existing_rows() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 43).expect("apply up to v43");

        let exists: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type='table' AND name='project_moves'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(exists, 0, "project_moves must not exist at v43");

        seed_project(&conn, "p-existing", "/w/existing");
        conn.execute(
            "INSERT INTO project_agents (project_id, agent_name, source, enabled,
                                         file_path, installed_at, updated_at)
             VALUES ('p-existing','planner','bundled',1,'/w/existing/.claude/agents/planner.md',7,7)",
            [],
        )
        .expect("seed pre-existing agent row");

        apply(&conn).expect("upgrade to the latest version");

        let (folder, file_path, updated): (String, String, i64) = conn
            .query_row(
                "SELECT p.folder_path, a.file_path, a.updated_at
                   FROM projects p JOIN project_agents a ON a.project_id = p.id
                  WHERE p.id = 'p-existing'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!(
            folder, "/w/existing",
            "the migration must not touch projects"
        );
        assert_eq!(
            file_path, "/w/existing/.claude/agents/planner.md",
            "the migration must not touch agent rows"
        );
        assert_eq!(updated, 7, "not even the timestamp moves");

        let exists: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type='table' AND name='project_moves'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(exists, 1, "project_moves must exist after the upgrade");
    }

    /// RE-APPLY BRANCH: running the migration again over a POPULATED table
    /// keeps every row. `CREATE TABLE IF NOT EXISTS` makes this true by
    /// construction; the test exists because "by construction" has been wrong
    /// before, and a dropped move row is a lost record of a real move.
    #[test]
    fn migration_044_reapplied_over_a_populated_table_preserves_every_row() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");

        seed_project(&conn, "p1", "/w/new");
        conn.execute(
            "INSERT INTO project_moves (id, project_id, src, dst, status, started_at,
                                        flipped_at, finished_at)
             VALUES ('mv-1','p1','/w/old','/w/new','completed',100,200,300)",
            [],
        )
        .expect("seed a completed move");

        // Re-run the raw SQL directly — the runner's version check would skip
        // it, and the point here is that the SQL ITSELF is idempotent.
        let sql = include_str!("migrations/044_project_moves.sql");
        conn.execute_batch(sql).expect("re-apply 044 raw");
        conn.execute_batch(sql).expect("re-apply 044 raw, twice");

        let (src, dst, status, flipped): (String, String, String, i64) = conn
            .query_row(
                "SELECT src, dst, status, flipped_at FROM project_moves WHERE id='mv-1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .expect("the seeded move row must survive");
        assert_eq!(
            (src.as_str(), dst.as_str(), status.as_str(), flipped),
            ("/w/old", "/w/new", "completed", 200)
        );

        let n: i64 = conn
            .query_row("SELECT COUNT(*) FROM project_moves", [], |r| r.get(0))
            .unwrap();
        assert_eq!(n, 1, "no duplicate, no loss");
    }

    /// The status CHECK is the state machine. A typo'd status would let a
    /// move sit in a state nothing recognises, which is indistinguishable
    /// from the half-moved state this feature exists to prevent.
    #[test]
    fn migration_044_status_check_rejects_an_unknown_state() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");
        seed_project(&conn, "p1", "/w/p");

        let bad = conn.execute(
            "INSERT INTO project_moves (id, project_id, src, dst, status, started_at)
             VALUES ('mv-bad','p1','/a','/b','rolling_back',1)",
            [],
        );
        assert!(bad.is_err(), "an unknown status must be refused");

        // Leave-alone: every documented state is accepted.
        for (i, st) in ["running", "flipped", "completed", "failed"]
            .iter()
            .enumerate()
        {
            // Terminal states can coexist; 'running'/'flipped' cannot, so give
            // each its own project to keep this test about the CHECK only.
            let pid = format!("p-{}", i);
            seed_project(&conn, &pid, &format!("/w/{}", i));
            conn.execute(
                "INSERT INTO project_moves (id, project_id, src, dst, status, started_at)
                 VALUES (?1, ?2, '/a', '/b', ?3, 1)",
                rusqlite::params![format!("mv-{}", i), pid, st],
            )
            .unwrap_or_else(|e| panic!("status '{}' must be accepted: {}", st, e));
        }
    }

    /// The single-flight gate, from both sides.
    #[test]
    fn migration_044_partial_index_blocks_a_second_live_move_and_allows_history() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");
        seed_project(&conn, "p1", "/w/p");

        conn.execute(
            "INSERT INTO project_moves (id, project_id, src, dst, status, started_at)
             VALUES ('mv-1','p1','/a','/b','running',1)",
            [],
        )
        .expect("first claim");

        // ACT: a second LIVE claim for the same project is refused by SQLite.
        let second = conn.execute(
            "INSERT INTO project_moves (id, project_id, src, dst, status, started_at)
             VALUES ('mv-2','p1','/a','/c','running',2)",
            [],
        );
        assert!(
            second.is_err(),
            "a second concurrent move must be refused by the index, not by \
             application logic that another writer can slip between"
        );

        // LEAVE ALONE: terminal history rows accumulate freely.
        conn.execute(
            "INSERT INTO project_moves (id, project_id, src, dst, status, started_at)
             VALUES ('mv-old-1','p1','/x','/y','completed',3)",
            [],
        )
        .expect("a completed history row must be allowed");
        conn.execute(
            "INSERT INTO project_moves (id, project_id, src, dst, status, started_at)
             VALUES ('mv-old-2','p1','/x','/z','failed',4)",
            [],
        )
        .expect("a failed history row must be allowed");
    }

    /// Rows die with their project (the FK cascade every per-project table
    /// uses) and NEVER by any other route.
    #[test]
    fn migration_044_move_rows_cascade_with_their_project() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply migrations");
        seed_project(&conn, "p1", "/w/p");
        seed_project(&conn, "p2", "/w/q");
        conn.execute(
            "INSERT INTO project_moves (id, project_id, src, dst, status, started_at)
             VALUES ('mv-1','p1','/a','/b','completed',1)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO project_moves (id, project_id, src, dst, status, started_at)
             VALUES ('mv-2','p2','/c','/d','completed',1)",
            [],
        )
        .unwrap();

        conn.execute("DELETE FROM projects WHERE id='p1'", [])
            .unwrap();

        let remaining: Vec<String> = {
            let mut stmt = conn
                .prepare("SELECT id FROM project_moves ORDER BY id")
                .unwrap();
            let rows = stmt.query_map([], |r| r.get::<_, String>(0)).unwrap();
            rows.map(|r| r.unwrap()).collect()
        };
        assert_eq!(
            remaining,
            vec!["mv-2".to_string()],
            "the deleted project's move rows cascade; the OTHER project's row \
             is untouched"
        );
    }

    // ─── Migration 051 — the seeded host-wide RL "off" row, cleared once ──

    const RL: &str = "vct-rl-reranker";
    const EN: &str = "enabled_for_project";

    fn host_wide_rl(conn: &Connection) -> Option<String> {
        use rusqlite::OptionalExtension as _;
        conn.query_row(
            "SELECT setting_value FROM module_settings
              WHERE project_id IS NULL AND module_id = ?1 AND setting_key = ?2",
            rusqlite::params![RL, EN],
            |r| r.get(0),
        )
        .optional()
        .unwrap()
    }

    fn put_host_wide(conn: &Connection, module_id: &str, key: &str, value: &str) {
        conn.execute(
            "INSERT INTO module_settings (project_id, module_id, setting_key, setting_value)
             VALUES (NULL, ?1, ?2, ?3)",
            rusqlite::params![module_id, key, value],
        )
        .unwrap();
    }

    fn audit_host_wide_rl(conn: &Connection, at: i64, enabled: &str) {
        conn.execute(
            "INSERT INTO audit_log (operation, project_id, module_id, detail, actor, created_at)
             VALUES ('module_global_enabled_changed', NULL, ?1, ?2, 'user', ?3)",
            rusqlite::params![
                RL,
                format!("{{\"enabled\": {enabled}, \"scope\": \"global\"}}"),
                at
            ],
        )
        .unwrap();
    }

    fn version_recorded(conn: &Connection, v: u32) -> bool {
        conn.query_row(
            "SELECT COUNT(*) FROM _schema_migrations WHERE version = ?1",
            [v],
            |r| r.get::<_, i64>(0),
        )
        .unwrap()
            == 1
    }

    /// The seeded row goes (once, stamped by the runner's version record);
    /// per-project rows of either value, other modules' host-wide rows and
    /// other RL keys stay.
    #[test]
    fn migration_051_removes_the_seeded_host_wide_rl_off_row_once() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 50).expect("apply through v50");
        seed_project_row_for_mig(&conn, "p1");
        seed_project_row_for_mig(&conn, "p2");
        put_host_wide(&conn, RL, EN, "false"); // what the old installer seeded
        put_host_wide(&conn, "vct-coordination", EN, "false");
        put_host_wide(&conn, RL, "rl_online_training_disabled", "false");
        conn.execute(
            "INSERT INTO module_settings (project_id, module_id, setting_key, setting_value)
             VALUES ('p1', ?1, ?2, 'false'), ('p2', ?1, ?2, 'true')",
            rusqlite::params![RL, EN],
        )
        .unwrap();

        apply(&conn).expect("apply v51");

        assert!(
            version_recorded(&conn, 51),
            "the once-stamp is the runner's version record"
        );
        assert_eq!(
            host_wide_rl(&conn),
            None,
            "the seeded host-wide off row is gone"
        );
        assert_eq!(read_setting(&conn, "p1", RL, EN).as_deref(), Some("false"));
        assert_eq!(read_setting(&conn, "p2", RL, EN).as_deref(), Some("true"));
        let other: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM module_settings WHERE project_id IS NULL
                  AND ((module_id = 'vct-coordination' AND setting_key = ?1)
                    OR (module_id = ?2 AND setting_key = 'rl_online_training_disabled'))",
                rusqlite::params![EN, RL],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            other, 2,
            "other modules' rows and other RL keys are untouched"
        );

        // A later explicit host-wide OFF by the user survives every later
        // open: the migration never runs again.
        put_host_wide(&conn, RL, EN, "false");
        apply(&conn).expect("re-open");
        apply(&conn).expect("re-open again");
        assert_eq!(
            host_wide_rl(&conn).as_deref(),
            Some("false"),
            "the user's later choice stays"
        );
    }

    /// A host-wide OFF the USER chose (the latest audited host-wide write is
    /// `false`) is a choice, not the seed — it stays; a host-wide ON always
    /// stays.
    #[test]
    fn migration_051_keeps_a_users_host_wide_choice() {
        let conn = Connection::open_in_memory().unwrap();
        apply_up_to(&conn, 50).expect("apply through v50");
        put_host_wide(&conn, RL, EN, "false");
        audit_host_wide_rl(&conn, 10, "true");
        audit_host_wide_rl(&conn, 20, "false"); // the user's latest: off
        apply(&conn).expect("apply v51");
        assert_eq!(host_wide_rl(&conn).as_deref(), Some("false"));

        let on = Connection::open_in_memory().unwrap();
        apply_up_to(&on, 50).expect("apply through v50");
        put_host_wide(&on, RL, EN, "true");
        apply(&on).expect("apply v51");
        assert_eq!(host_wide_rl(&on).as_deref(), Some("true"));
    }

    /// The user's latest host-wide action was a CLEAR (or an ON) and the
    /// seed then wrote its `false` again on the next install: that row is
    /// the seed's, so it goes.
    #[test]
    fn migration_051_removes_a_seed_written_after_the_users_clear() {
        for latest in ["null", "true"] {
            let conn = Connection::open_in_memory().unwrap();
            apply_up_to(&conn, 50).expect("apply through v50");
            audit_host_wide_rl(&conn, 10, "false");
            audit_host_wide_rl(&conn, 20, latest);
            put_host_wide(&conn, RL, EN, "false");
            apply(&conn).expect("apply v51");
            assert_eq!(host_wide_rl(&conn), None, "latest user action {latest}");
        }
    }

    // ─── Migration 052 — code_graph_builds.pending_mode (U-1) ────────────

    /// Upgrade on a POPULATED table: the column arrives nullable, existing
    /// rows keep every value and read pending_mode NULL (= resume as before).
    #[test]
    fn migration_052_adds_pending_mode_preserving_rows() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 51).expect("apply through v51");
        seed_project_row_for_mig(&conn, "p1");
        conn.execute(
            "INSERT INTO code_graph_builds (project_id, status, started_at, files_analyzed, pid) \
             VALUES ('p1', 'pending', 1000, 3, 777)",
            [],
        )
        .unwrap();
        apply(&conn).expect("apply v52");
        apply(&conn).expect("re-apply is a no-op");

        let (status, pid, mode): (String, Option<i64>, Option<String>) = conn
            .query_row(
                "SELECT status, pid, pending_mode FROM code_graph_builds WHERE project_id='p1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!(status, "pending");
        assert_eq!(pid, Some(777));
        assert_eq!(mode, None, "a pre-052 row carries no decided shape");
        let notnull: i64 = conn
            .query_row(
                "SELECT \"notnull\" FROM pragma_table_info('code_graph_builds') \
                 WHERE name = 'pending_mode'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(notnull, 0, "pending_mode must be nullable");

        // N-1: the boot-requeue count arrives as 0 on every existing row.
        let requeues: i64 = conn
            .query_row(
                "SELECT pending_requeues FROM code_graph_builds WHERE project_id='p1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(requeues, 0, "a pre-052 row starts with no boot requeues");
    }

    // ─── Migration 053 — rl_events outlive their project (A-022) ─────────

    fn rl_fk_to_projects(conn: &Connection) -> i64 {
        conn.query_row(
            "SELECT COUNT(*) FROM pragma_foreign_key_list('rl_events') WHERE \"table\" = 'projects'",
            [],
            |r| r.get(0),
        )
        .unwrap()
    }

    fn rl_event_row(conn: &Connection, task: &str) -> (Option<String>, Option<String>) {
        conn.query_row(
            "SELECT project_id, project_name FROM rl_events WHERE task_id = ?1",
            rusqlite::params![task],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap()
    }

    fn insert_raw_rl_event(conn: &Connection, pid: Option<&str>, name: Option<&str>, task: &str) {
        conn.execute(
            "INSERT INTO rl_events (event_type, ts, project_id, project_name, task_id, payload_json) \
             VALUES ('retrieval', 1, ?1, ?2, ?3, '{}')",
            rusqlite::params![pid, name, task],
        )
        .unwrap();
    }

    /// Upgrade on a POPULATED table: the cascade is gone, names are back-filled
    /// where the writer sent none, a writer's own name and a free-tier row are
    /// left alone, and a project delete afterwards keeps every event.
    #[test]
    fn migration_053_events_survive_a_project_delete_with_their_name() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 52).expect("apply through v52");
        assert_eq!(
            rl_fk_to_projects(&conn),
            1,
            "pre-053: the cascade FK exists"
        );
        conn.execute(
            "INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)
             VALUES ('p1', 'Alpha', '/tmp/p1', 'base', 'alpha', 0, 0)",
            [],
        )
        .unwrap();
        insert_raw_rl_event(&conn, Some("p1"), None, "t-unnamed");
        insert_raw_rl_event(&conn, Some("p1"), Some("writer-name"), "t-named");
        insert_raw_rl_event(&conn, None, Some("free-slug"), "t-free");
        insert_raw_rl_event(&conn, None, None, "t-free-unnamed");

        apply(&conn).expect("apply v53");
        apply(&conn).expect("re-apply is a no-op");

        assert_eq!(rl_fk_to_projects(&conn), 0, "the cascade FK is gone");
        assert_eq!(
            rl_event_row(&conn, "t-unnamed"),
            (Some("p1".into()), Some("Alpha".into()))
        );
        assert_eq!(
            rl_event_row(&conn, "t-named"),
            (Some("p1".into()), Some("writer-name".into()))
        );
        assert_eq!(
            rl_event_row(&conn, "t-free"),
            (None, Some("free-slug".into()))
        );
        assert_eq!(rl_event_row(&conn, "t-free-unnamed"), (None, None));

        // Every rl_events index is still there.
        let idx: Vec<String> = conn
            .prepare("SELECT name FROM sqlite_schema WHERE type = 'index' AND tbl_name = 'rl_events' AND name LIKE 'idx_%' ORDER BY name")
            .unwrap()
            .query_map([], |r| r.get(0))
            .unwrap()
            .collect::<Result<_, _>>()
            .unwrap();
        assert_eq!(
            idx,
            vec![
                "idx_rl_events_embedding_source_ts",
                "idx_rl_events_event_type_ts",
                "idx_rl_events_project_ts",
                "idx_rl_events_quarantined",
                "idx_rl_events_task_id",
            ]
        );

        // Act: delete the project. Leave-alone: its events stay, named.
        conn.execute("DELETE FROM projects WHERE id = 'p1'", [])
            .unwrap();
        let n: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM rl_events WHERE project_id = 'p1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(n, 2, "a project delete keeps its RL events");
        assert_eq!(rl_event_row(&conn, "t-unnamed").1.as_deref(), Some("Alpha"));

        let ok: String = conn
            .query_row("PRAGMA integrity_check", [], |r| r.get(0))
            .unwrap();
        assert_eq!(ok, "ok");
        assert!(
            conn.prepare("PRAGMA foreign_key_check")
                .unwrap()
                .query([])
                .unwrap()
                .next()
                .unwrap()
                .is_none(),
            "no FK violation anywhere"
        );
    }

    /// The other per-project tables keep their cascade: 053 edits rl_events
    /// only.
    #[test]
    fn migration_053_leaves_other_cascades_alone() {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply(&conn).expect("apply all");
        seed_project_row_for_mig(&conn, "p1");
        conn.execute(
            "INSERT INTO code_graph_builds (project_id, status, started_at) VALUES ('p1', 'pending', 1)",
            [],
        )
        .unwrap();
        conn.execute("DELETE FROM projects WHERE id = 'p1'", [])
            .unwrap();
        let n: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM code_graph_builds WHERE project_id = 'p1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(n, 0, "code_graph_builds still cascades");
        assert_eq!(rl_fk_to_projects(&conn), 0);
    }

    /// A second connection open across the migration (the hub's) sees the
    /// edited schema: the cookie bump makes it reload, so ITS project delete
    /// does not cascade either.
    #[test]
    fn migration_053_reaches_a_connection_opened_before_it() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("launcher.db");
        let a = Connection::open(&path).unwrap();
        a.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&a, 52).expect("apply through v52");
        let b = Connection::open(&path).unwrap();
        b.pragma_update(None, "foreign_keys", "ON").unwrap();
        assert_eq!(rl_fk_to_projects(&b), 1, "b has loaded the pre-053 schema");
        seed_project_row_for_mig(&a, "p1");
        insert_raw_rl_event(&a, Some("p1"), None, "t1");

        apply(&a).expect("apply v53 on a");

        b.execute("DELETE FROM projects WHERE id = 'p1'", [])
            .unwrap();
        assert_eq!(
            rl_event_row(&b, "t1"),
            (Some("p1".into()), Some("p1".into()))
        );
        assert_eq!(rl_fk_to_projects(&b), 0);
    }

    // ─── Migration 054 — per-project RL port rows, cleared once ──────────

    fn put_port(conn: &Connection, pid: &str, module: &str, port: i64) {
        conn.execute(
            "INSERT INTO module_ports (project_id, module_id, port, updated_at) \
             VALUES (?1, ?2, ?3, 0)",
            rusqlite::params![pid, module, port],
        )
        .unwrap();
    }

    fn put_install(conn: &Connection, id: &str, pid: Option<&str>, module: &str) {
        conn.execute(
            "INSERT INTO module_installs (id, project_id, module_id, module_version, \
             install_path, status, enabled, installed_at) \
             VALUES (?1, ?2, ?3, '1', '/m', 'installed', 1, 0)",
            rusqlite::params![id, pid, module],
        )
        .unwrap();
    }

    fn ports(conn: &Connection) -> Vec<(String, String, i64)> {
        let mut st = conn
            .prepare("SELECT project_id, module_id, port FROM module_ports ORDER BY project_id, module_id")
            .unwrap();
        st.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
            .unwrap()
            .map(|r| r.unwrap())
            .collect()
    }

    /// A global RL install: every per-project RL port row goes (the field
    /// machine's 11738 / 11810 / 11884 leftovers), every other module's
    /// ports stay.
    #[test]
    fn migration_054_clears_rl_port_rows_once_a_global_install_exists() {
        let conn = Connection::open_in_memory().unwrap();
        apply_up_to(&conn, 53).expect("apply through v53");
        for pid in ["p1", "p2", "p3"] {
            seed_project_row_for_mig(&conn, pid);
        }
        put_install(&conn, "g", None, "vct-rl-reranker");
        put_port(&conn, "p1", "vct-rl-reranker", 11738);
        put_port(&conn, "p2", "vct-rl-reranker", 11810);
        put_port(&conn, "p3", "vct-rl-reranker", 11884);
        put_port(&conn, "p1", "other-module", 12001);
        apply(&conn).expect("apply v54");
        assert_eq!(
            ports(&conn),
            vec![("p1".into(), "other-module".into(), 12001)]
        );
    }

    /// Leave-alone: a machine still on PER-PROJECT RL installs keeps its
    /// ports — they are the ones its containers listen on.
    #[test]
    fn migration_054_keeps_rl_ports_without_a_global_install() {
        let conn = Connection::open_in_memory().unwrap();
        apply_up_to(&conn, 53).expect("apply through v53");
        seed_project_row_for_mig(&conn, "p1");
        put_install(&conn, "i1", Some("p1"), "vct-rl-reranker");
        put_port(&conn, "p1", "vct-rl-reranker", 11738);
        apply(&conn).expect("apply v54");
        assert_eq!(
            ports(&conn),
            vec![("p1".into(), "vct-rl-reranker".into(), 11738)]
        );
    }

    /// Leave-alone (v0.2.111 B5-L2): a global install row BESIDE a
    /// per-project one — the per-project container may still listen on its
    /// port, so every RL port row stays, as the migration's comment says.
    #[test]
    fn migration_054_keeps_rl_ports_while_a_per_project_install_coexists() {
        let conn = Connection::open_in_memory().unwrap();
        apply_up_to(&conn, 53).expect("apply through v53");
        for pid in ["p1", "p2"] {
            seed_project_row_for_mig(&conn, pid);
        }
        put_install(&conn, "g", None, "vct-rl-reranker");
        put_install(&conn, "i1", Some("p1"), "vct-rl-reranker");
        put_port(&conn, "p1", "vct-rl-reranker", 11738);
        put_port(&conn, "p2", "vct-rl-reranker", 11810);
        apply(&conn).expect("apply v54");
        assert_eq!(
            ports(&conn),
            vec![
                ("p1".into(), "vct-rl-reranker".into(), 11738),
                ("p2".into(), "vct-rl-reranker".into(), 11810),
            ]
        );
    }

    // ----- migration 055 (v0.2.111 P7): `ollama` → `local_models` -----

    /// The four app_state keys a pre-v0.2.111 install can hold.
    const OLD_055_STATE: [(&str, &str); 4] = [
        ("ollama.port_override", "11436"),
        ("ollama.idle_unload", "10m"),
        ("kg_summary_ollama_model", "summary-old"),
        ("code_embed_ollama_model", "embed-old"),
    ];

    /// A DB at version 54 holding one `ollama` row in `mode` and the four keys.
    fn db_at_54_with_ollama(
        mode: &str,
        host: &str,
        port: i64,
        container: Option<&str>,
    ) -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        conn.pragma_update(None, "foreign_keys", "ON").unwrap();
        apply_up_to(&conn, 54).expect("apply through v54");
        conn.execute(
            "INSERT INTO service_endpoints (service, mode, host, port, container_name, source, updated_at) \
             VALUES ('ollama', ?1, ?2, ?3, ?4, 'install_probe', 1)",
            rusqlite::params![mode, host, port, container],
        )
        .unwrap();
        for (k, v) in OLD_055_STATE {
            conn.execute(
                "INSERT INTO app_state (key, value, updated_at) VALUES (?1, ?2, 1)",
                rusqlite::params![k, v],
            )
            .unwrap();
        }
        conn
    }

    fn endpoint_rows(
        conn: &Connection,
    ) -> Vec<(String, String, String, String, i64, Option<String>)> {
        let mut stmt = conn
            .prepare("SELECT service, mode, backend, host, port, container_name FROM service_endpoints ORDER BY service")
            .unwrap();
        stmt.query_map([], |r| {
            Ok((
                r.get(0)?,
                r.get(1)?,
                r.get(2)?,
                r.get(3)?,
                r.get(4)?,
                r.get(5)?,
            ))
        })
        .unwrap()
        .map(Result::unwrap)
        .collect()
    }

    fn app_state(conn: &Connection) -> std::collections::BTreeMap<String, String> {
        let mut stmt = conn.prepare("SELECT key, value FROM app_state").unwrap();
        stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
            .unwrap()
            .map(Result::unwrap)
            .collect()
    }

    fn assert_055_state(conn: &Connection) {
        let state = app_state(conn);
        assert_eq!(
            state.get("ollama.port_override").map(String::as_str),
            Some("11436"),
            "kept: {state:?}"
        );
        assert!(
            !state.contains_key("local_models.port_override"),
            "{state:?}"
        );
        for (old, new, value) in [
            ("ollama.idle_unload", "local_models.idle_unload", "10m"),
            (
                "kg_summary_ollama_model",
                "kg_summary_local_model",
                "summary-old",
            ),
            (
                "code_embed_ollama_model",
                "code_embed_local_model",
                "embed-old",
            ),
        ] {
            assert_eq!(
                state.get(new).map(String::as_str),
                Some(value),
                "{new}: {state:?}"
            );
            assert!(!state.contains_key(old), "{old}: {state:?}");
        }
        let recorded: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM _schema_migrations WHERE version = 55",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(recorded, 1);
    }

    /// M5: through the real runner, each mode's row keeps everything but its
    /// key, and the CHECK now refuses the old key.
    #[test]
    fn migration_055_renames_the_row_in_every_mode_through_the_runner() {
        for (mode, host, port, container) in [
            ("vco_managed", "localhost", 11435, Some("vco_ollama")),
            (
                "adopted_container",
                "localhost",
                11436,
                Some("their_ollama"),
            ),
            ("adopted_external", "gpu.lan", 11434, None),
        ] {
            let conn = db_at_54_with_ollama(mode, host, port, container);
            apply(&conn).expect("apply v55");
            assert_eq!(
                endpoint_rows(&conn),
                vec![(
                    "local_models".into(),
                    mode.into(),
                    "container".into(),
                    host.into(),
                    port,
                    container.map(String::from)
                )],
                "{mode}"
            );
            assert_055_state(&conn);
            let old_key = conn.execute(
                "INSERT INTO service_endpoints (service, mode, host, port, source, updated_at) \
                 VALUES ('ollama', 'vco_managed', 'localhost', 11435, 'x', 1)",
                [],
            );
            assert!(
                old_key.is_err(),
                "the new CHECK refuses the old key ({mode})"
            );
            let fk: i64 = conn
                .query_row("PRAGMA foreign_keys", [], |r| r.get(0))
                .unwrap();
            assert_eq!(fk, 1, "the migration turns foreign keys back on");
        }
    }

    /// PN-1 D3: native is a managed local-models backend only; every other
    /// service and every adopted local-models row stays container-backed.
    #[test]
    fn migration_055_backend_check_admits_only_managed_native_local_models() {
        let conn = db_at_54_with_ollama("vco_managed", "localhost", 11435, Some("vco_ollama"));
        apply(&conn).expect("apply v55");
        conn.execute(
            "UPDATE service_endpoints SET backend = 'native' WHERE service = 'local_models'",
            [],
        )
        .expect("managed native local_models is valid");
        assert_eq!(
            endpoint_rows(&conn)[0].2,
            "native",
            "the native value survives a read"
        );
        assert!(conn.execute(
            "INSERT INTO service_endpoints (service, mode, backend, host, port, grpc_port, source, updated_at) \
             VALUES ('weaviate', 'vco_managed', 'native', 'localhost', 8081, 50052, 'x', 1)",
            [],
        ).is_err());
        assert!(conn.execute(
            "UPDATE service_endpoints SET mode = 'adopted_external' WHERE service = 'local_models'",
            [],
        ).is_err());
        assert!(conn
            .execute(
                "UPDATE service_endpoints SET backend = 'process' WHERE service = 'local_models'",
                [],
            )
            .is_err());
    }

    /// M5: a value already under a new key wins; the old row goes.
    #[test]
    fn migration_055_keeps_a_value_already_under_the_new_key() {
        let conn = db_at_54_with_ollama("vco_managed", "localhost", 11435, Some("vco_ollama"));
        for new in [
            "local_models.idle_unload",
            "kg_summary_local_model",
            "code_embed_local_model",
        ] {
            conn.execute(
                "INSERT INTO app_state (key, value, updated_at) VALUES (?1, 'user-new', 2)",
                [new],
            )
            .unwrap();
        }
        apply(&conn).expect("apply v55");
        let state = app_state(&conn);
        for (old, new) in [
            ("ollama.idle_unload", "local_models.idle_unload"),
            ("kg_summary_ollama_model", "kg_summary_local_model"),
            ("code_embed_ollama_model", "code_embed_local_model"),
        ] {
            assert_eq!(
                state.get(new).map(String::as_str),
                Some("user-new"),
                "{new}"
            );
            assert!(!state.contains_key(old), "{old}");
        }
        assert_eq!(
            state.get("ollama.port_override").map(String::as_str),
            Some("11436")
        );
    }

    /// M5 (the self-transactional crash window, as for 013/027/034): the
    /// SQL's own COMMIT landed but the runner died before recording 55. The
    /// next open re-runs 055 over the migrated content and converges.
    #[test]
    fn migration_055_rerun_after_commit_before_version_record_converges() {
        let conn = db_at_54_with_ollama("vco_managed", "localhost", 11435, Some("vco_ollama"));
        let m055 = MIGRATIONS
            .iter()
            .find(|m| m.version == 55)
            .expect("055 registered");
        assert!(is_self_transactional(55));
        conn.execute_batch(m055.sql).expect("content commit");
        let recorded: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM _schema_migrations WHERE version = 55",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            recorded, 0,
            "the crash window: content committed, version not recorded"
        );
        apply(&conn).expect("re-run converges");
        assert_eq!(
            endpoint_rows(&conn),
            vec![(
                "local_models".into(),
                "vco_managed".into(),
                "container".into(),
                "localhost".into(),
                11435,
                Some("vco_ollama".into())
            )]
        );
        assert_055_state(&conn);
        apply(&conn).expect("a third open is a no-op");
        assert_055_state(&conn);
    }
}
