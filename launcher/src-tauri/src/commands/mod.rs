pub mod app_state_cmd;
// Machine-global Artifact-tool switch. Edits Claude Code's OWN user-scope
// settings file (`~/.claude/settings.json`) rather than launcher.db, because
// the harness reads that file — see the module docs for why the state is
// always read back from disk and never mirrored into a launcher row.
pub mod artifact_tool;
pub mod audit;
// F3 (v0.2.72 pre-gate audit): spawn_blocking seam for env re-projections
// triggered from async Tauri commands (see blocking.rs module docs).
pub mod blocking;
// v0.2.92 WP-D (R27 fourth surface): READ-ONLY GUI wrapper around
// `python -m vco_lib.bundle_staleness --json` — the per-project bundle
// staleness census. Three-state (current/stale/unknown); a probe that
// could not run reports "could not determine", never "all current".
pub mod bundle_staleness;
// v0.2.106: modules whose source ships in the checkout (built locally with
// `install.method = "container_build"`, no registry, no licence) — the RL
// reranker. One home for catalog, install, build and update logic.
pub mod bundled_modules;
pub mod changes_cmd;
pub mod claude_env;
pub mod codegraph;
// Live progress of the launcher-run code-graph build (streamed analyzer run,
// activity-registry lines, event throttle).
pub mod codegraph_build_progress;
// Follows detached code-graph walks (rows the hub writes) into the activity
// registry and the build-progress event.
pub mod codegraph_detached_watch;
pub mod gpu;
pub mod gpu_policy;
pub mod kg_reviewer_model;
// v0.2.18 (Plan C): Re-analyze runner. Forked the Tauri-streaming pattern
// from the (v0.2.102-retired) `embedding_enrichment` command against `analyze_code_graph.py
// --json-progress`. Re-analyze always passes `--prune-stale` (it's the
// "authoritative refresh" path); `--language` is optional and scopes the
// re-walk + prune to one language.
pub mod codegraph_reanalyze;
// v0.2.72 P1/P5: codegraph retrieval floors (machine-global app_state) +
// per-project `.claude/`-index toggle (module_settings). Command fns are
// wired into `generate_handler!` by the integrator.
pub mod codegraph_settings;
// v0.2.47 RL-7.5 (2026-06-04), revision-keyed since v0.2.92 R2-4:
// chunker-revision deferral. Writes an UPDATE_DEFERRED.md row when the
// `_CHUNKER_REVISION` sentinel changes so the user re-syncs KG / codegraph
// against the new chunk boundaries. (The one-off v0.2.46 semver-boundary
// half was retired in v0.2.103.)
pub mod chunker_revision_deferral;
// v0.2.92 WP-11: the version-keyed chat-model context table (migration 043)
// plus its seed loader and its export to
// `<vct_root>/model-gateway/chat_model_context.json`, which the model gateway
// reads to decide which model ids to advertise to Claude Code as `<id>[1m]`.
// NOT `weaviate_mcp.chunking.MODEL_TOKEN_LIMITS` — see the module doc.
pub mod chat_model_context;
pub mod coordination;
pub mod dashboard;
pub mod desktop_shortcut;
// v0.2.91 WP-L (decision #22): the three dual embedding / RL-logging flags
// once they gained a host-wide default tier. The six per-project-only
// commands in `rl_settings` stay registered; both surfaces resolve through
// `vct_launcher_core::db::settings::resolve_dual_flags`.
pub mod dual_flags;
// v0.2.102 W5-A (M3): the Identity tab's "Infrastructure this project owns"
// panel — external collections, unmanaged containers, local ports
// (`vct_launcher_core::db::infra_declarations`, migration 049).
pub mod infra_declarations;
// v0.2.102 (owner ruling 2026-10-07): the diagrams integrations were
// dropped entirely — `diagrams_cmd`, `diagram_watcher` and
// `diagrams_local_server` are deleted. The GENERIC `project_modules`
// machinery that lived in `diagrams_cmd` (set_project_module_enabled /
// clear_project_module + the re-render and bundle-update spawns) moved
// to `module_enabled.rs`. The `is_project_module_active` READ command
// moved with them, then was REMOVED (owner decision 2026-10-08): zero
// callers remained after the Diagrams tab went.
pub mod embed_admission;
pub mod embedding_catalog;
// v0.2.75 P2 — pure `.env` audit + sentinel-rewrite (Rust mirror of
// vco_lib/secrets_audit.py) backing the launcher-side "Migrate from .env"
// button. Consumed by secrets_cmd::migrate_env_secrets_from_dotenv.
pub mod env_secrets_migrate;
// v0.2.92 WP-13: the ONE git runner + the ONE branch resolver. `installer.rs`
// normalised a detached `"HEAD"` → `main` at five inline sites while
// `self_update.rs` did it at zero, so the two update surfaces gave OPPOSITE
// answers about the same repo — a duplicated SYSTEM (no shared lines, one
// question) that let a real install sit five weeks behind while reporting
// healthy. Every branch/behind-count/remote-tag question now goes through
// here.
pub mod git_cmd;
// v0.2.24 §A0 (2026-05-22): per-path 3-way merge for known
// user-editable files during orchestrator-root updates. Sits between the
// update pipeline's git operations (`update_pipeline::{reconcile_and_pull,
// merge_upstream}`, driven by `update_run::run_update`) and their `git pull`.
pub mod git_user_editable_merge;
pub mod hub_proxy;
pub mod installed_modules;
pub mod installer;
// v0.2.35 Agent M (2026-05-26): GUI-level preflight check for the install
// pipeline. Runs in `ModuleCatalog.svelte::handleInstall` BEFORE the
// `install_module_for_project` invoke, so the user sees an actionable
// "Install Podman" modal instead of the cryptic "no container runtime
// found" error that `installer_engine::detect_container_runtime` would
// otherwise produce deep inside `run_install`.
pub mod install_preflight;
pub mod kg;
pub mod kg_summary;
pub mod kg_sync;
// "Re-sync KG" and "Re-build KG summaries" in the activity registry.
pub mod knowledge_activity;
pub mod lifecycle;
// v0.2.106: Preferences, KG Summaries, "Local summary model" (opt-out).
pub mod local_summary_model;
// v0.2.107 (A-003): Preferences, Services, the owed-work queue line.
pub mod licensing;
pub mod owed_work;
// v0.2.91 WP-L (decision #21): the machine-global diagnostic log level
// preference. Writes app_state `logging.level` — the key
// `vct_launcher_core::logging` resolves and `crate::logging` applies.
pub mod logging_prefs;
// v0.2.106: Preferences idle-unload time + Services Ollama model list (hub-owned).
pub mod local_models_lifetime_prefs;
pub mod maintenance;
pub mod manifest;
// v0.2.92 WP-12: the model gateway's GUI surface — lifecycle (start / stop /
// boot autostart), a `/health` status probe whose "cannot determine" is its
// own state, and the two VS Code panel actions ("point at gateway" and the
// "native" reset). The panel actions do not edit JSON from Rust: they shell
// to `python -m vco_lib.vscode_settings`, which owns the byte layout of that
// user-owned file.
pub mod model_gateway;
// v0.2.103 (plan item 12): the model-guidance refresh triggers (launcher
// startup, Secrets-panel key changes) and the GUI status read. The refresh
// itself is Python (`python -m vco_lib.model_guidance`); this module only
// fires it and transports its payload.
pub mod model_guidance;
// v0.2.105: the machine-wide per-provider switch behind the Home page's
// "Model providers" card. The setting, its reader and its writer are
// `vco_lib.model_providers` (rung A); this module spawns it and passes the
// payload through.
pub mod model_providers;
// v0.2.97: after an update, "is the running gateway still on the previous
// release's code?" and the Continue that restarts it. Never automatic — a
// restart ends every agent session routed through the gateway. The verdict
// lives in `python -m vco_lib.gateway_freshness`.
pub mod gateway_freshness;
// v0.2.102 W6-L: code-graph parsers on demand — which missing tree-sitter
// parsers to offer for the registered projects, "Not now", and the install.
// Every decision lives in `python -m vco_lib.codegraph_parsers`.
pub mod codegraph_parsers;
// v0.2.113: what the project's `.vcoignore` does to its code graph.
pub mod codegraph_ignore_file;
// v0.2.97: subscription usage windows for the home-page card. The numbers
// are the gateway's (`GET /usage/windows`), read through
// `python -m vco_lib.gateway_usage` so the host token never enters Rust.
pub mod gateway_usage;
// v0.2.105: Claude accounts served by the model gateway (registry, default,
// per-project choice), through `python -m vco_lib.gateway_accounts`.
pub mod gateway_accounts;
// v0.2.111: which key NAMES the gateway uses per vendor and whether the
// others are fallbacks, through `python -m vco_lib.gateway_vendor_keys`.
pub mod gateway_vendor_keys;
// v0.2.33 Agent A (L0): public-catalog endpoint client. Fetches paid-module
// catalog metadata from the launcher-controlled Supabase edge function with
// retry-with-backoff + 15min app_state-backed cache + schema_version
// mismatch handling. Consumed by `list_module_catalog` (Agent B's L0a
// refactor) and by the renderer's `↻` button via `refresh_module_catalog`.
pub mod module_catalog_client;
// v0.2.33 Agent B2 (cold-start synth): builds a thin in-memory ModuleManifest
// from the L0 install-slice so `installer_engine::run_install` can drive
// `container_pull` BEFORE the real manifest is extracted from the pulled
// image. The synth is replaced on disk by Agent C's extract step immediately
// after pull succeeds — its lifespan is the install run only.
pub mod l0_manifest_synth;
pub mod module_db;
// v0.2.32 #D: explicit "download default RL weights" Tauri command +
// runtime-value resolver for L6 MultiSelectFilter. Separate from
// `module_service` because the upstream flow (daily poller + apply
// + finetune) is distinct from this one-shot "give me the .pt now"
// path the manifest button dispatches.
pub mod module_default_weights;
pub mod module_deprecation;
pub mod module_dispatch;
// v0.2.49 Stream B: per-project enable toggle for global-scope modules.
// Closes the gap where `vct-rl-reranker`-shape modules (one install on
// the host, visible across every project) had no way to be silenced
// per-project. See `module_enabled.rs` for the full design notes.
pub mod module_enabled;
// v0.2.97 (lane V): the GUI read of the hub's module health poller.
pub mod module_gui;
pub mod module_health;
// v0.2.33 Agent C (L0b): post-install manifest extraction +
// startup reconciler. `module_manifest_extract` runs after
// `installer_engine::container_pull` to copy /app/vct-module.json
// out of the pulled image to ~/.vct/modules/<id>/vct-module.json
// (atomic write with .bak rollback). `module_reconciler` walks
// every status='installed' row at launcher boot and flips rows
// whose on-disk manifest is missing to status='broken' so the
// catalog tile renders "Reinstall needed" instead of a misleading
// "Open dashboard".
pub mod module_manifest_extract;
pub mod module_reconciler;
// v0.2.31 Agent J: `module_weights_state` Tauri-command surface removed
// alongside migration 020 (which DROPs the underlying table). Weights
// state is now container-owned in `rl_weights_state` (shipped by
// vct-rl-reranker v0.2.6 via its own module-shipped migration). The
// launcher's dashboard reads go through the hub's typed REST surface
// via `module_db_client`.
pub mod module_db_client;
pub mod modules;
// v0.2.21 Stream B: per-project container lifecycle for `runtime.type ==
// "container"` modules (Phase 1E) + weights update poller (Phase 3C) +
// fine-tune-after-download flow (Phase 4A) + dashboard widget commands
// (Phase 4B scaffolding). Phase 1 of Step 24 keeps the supervisor logic
// in this file; Phase 2 (commit b) relocates the supervisor into
// `vct-hub::module_supervisor` and converts the Tauri commands into HTTP
// proxies to the hub's lifecycle endpoints.
pub mod module_service;
pub mod module_start_progress;
// V52-F (v0.2.52): per-module update GUI surface.
// Adds `check_module_updates_available` + `update_module_to_latest` Tauri
// commands + a 24h background poll that emits `vct-module-updates-available`.
// Layers on top of `module_catalog_client::cached_module_catalog` (L0
// catalog) and `modules::update_module_for_project` (atomic swap) — does
// NOT re-implement either. See module docs for the layering rationale.
pub mod module_updates;
pub mod openai_cmd;
// Stream 2 follow-up (v0.2.20 / 2026-05-19): Tauri-command backings for
// the orchestrator-core `gui.config_tab` declared in `vct-module.json`.
// Wraps `.claude/scripts/kg-sync`, `kg-duplicates`, and
// `code-graph-analyze` plus a health-check / open-logs pair.
pub mod orchestrator_core;
pub mod orchestrator_root;
pub mod project_identity;
// v0.2.47 — per-project read-only filesystem paths contributing entities
// to the project's codegraph collection. Backed by `vct-launcher-core::
// db::codegraph_extras` (migration 026). Tauri command surface for the
// launcher GUI's Identity-tab "Extra codegraph paths" panel; resolver
// field `code_graph_extra_paths` on `/api/v1/projects/{id}/config`.
// Plan: .claude/context/plans/v0.2.47-project-extra-codegraph-paths-2026-06-05.md.
pub mod project_codegraph_extras;
pub mod project_env_settings;
pub mod projects_v2;
// "Add several projects": the read-only, bounded search for project folders
// under a parent folder. Adding them goes through `create_project_v2`.
pub mod project_scan;
// Defect B (v0.2.68): detached async project-setup task. Owns the
// `tokio::spawn` + `project_setups` row lifecycle + `project://setup-progress`
// events for the heavy phase `create_project_v2` no longer awaits inline.
pub mod project_setup;
// v0.2.49 Phase 6 S-4 — boot sanity check that walks every project row,
// verifies the registered folder_path still exists on disk, and stamps
// the `folder_missing_at_last_boot` column. Exposes a Tauri read command
// (`read_project_folder_missing_flags`) the frontend consumes to render
// a non-blocking warning banner on each affected project card.
pub mod project_folder_health;
// v0.2.91 decision #27: hook enable/disable/register/unregister edit the
// project's `.claude/settings.json` hooks block — the file Claude Code's hook
// engine actually reads — through the single writer
// `python -m vco_lib.hooks_settings`. Before this the Hooks tab wrote only
// `project_hooks` rows, which nothing reads (review
// v0291-wave5-phase2-ux-completeness, P2-B2).
pub mod project_hooks_settings;
// v0.2.101 catalogue plan §3.6: opt-in agent/skill packs — the GUI's
// Packs tab. Python (vco_lib.packs / install-bundle --pack) is the SSOT;
// these commands only bridge and parse JSON.
pub mod packs_cmd;
pub mod project_state_cmd;
pub mod project_state_populate;
pub mod registry_module_retirement;
pub mod restart;
// v0.2.89 BUG 1 (Windows field audit): ONE home for the
// (program, prefix-args) resolution used to spawn bundled
// `.claude/scripts/*` wrappers. Windows cannot CreateProcess a `.ps1`
// (os error 193), so the spawn must route through `powershell.exe -File`.
// Extracted from the two previously-correct duplicates
// (`kg_sync::invocation_for`, `orchestrator_core::build_script_command`);
// `codegraph`'s direct spawn was the third call-site — the one that never
// gained the Windows branch (10/10 failed Windows codegraph builds).
pub mod script_invocation;
// v0.2.52 V52-AH: Windows binary lock fix via stage1 updater handoff.
// Companion to `commands::restart`. On Windows, the update pipeline's
// relaunch (`restart::relaunch`, phase 13 of `update_run::run_update`)
// writes a lock file describing pending binary swaps + spawns
// `vct-updater.exe` DETACHED, which performs the swap after the
// launcher exits. POSIX no-op (the rename pattern in installer.rs
// already handles binary swap there).
pub mod keychain_unlock;
pub mod retrieval_tuning;
pub mod rl_settings;
pub mod runtime_install;
pub mod secret_value_shape;
pub mod secrets_cmd;
pub mod secrets_import;
pub mod self_update;
pub mod update_handoff;
pub mod upstream_fetch;
// v0.2.95 (ruling R2): the Preferences → Startup switch for the session-start
// tray-only launch. A one-key preference this process WRITES and never reads —
// its reader is `vco_lib/launcher_ensure.py`, running when this process is by
// definition not.
pub mod session_autostart;
// v0.2.103 (review R19 F4): Preferences → Startup "Start the container
// engine automatically" — the launcher.db switch for the engine auto-start
// whose logic lives in `vco_lib/container_engine_start.py` and whose
// readers are the hub, the launcher setup and the session hooks.
pub mod engine_autostart_pref;
// v0.2.106: Preferences → Services "Restart stopped services automatically"
// — the GUI switch for the `launcher.services_watcher_enabled` app_state row
// that BOTH automatic restarters read (the launcher's services watcher and
// the hub's infra watchdog).
pub mod services_watcher_pref;
// v0.2.111 (PN-6): Preferences → Services "Allow other devices on my network to
// reach VCO's services" — the GUI switch for the `network.bind_host` app_state row
// that `vco_lib/compose_env.py` reads into `VCT_BIND_HOST` at install/update.
pub mod network_bind_host;
// v0.2.111 (PN-6): the Services page's read of the last "GPU used" verdict that
// `python -m vco_lib.gpu_verify --session` cached under the install root.
pub mod local_models_gpu_verdict;
// v0.2.91 decision #26: named process-wide single-flight guard. Refuses (does
// NOT queue) a second concurrent run of a long-running destructive command —
// `update_all_projects` and the orchestrator update (`run_orchestrator_update`
// and the conflict resolvers that hand it their claim). Lives in its own
// file rather than inside either 12k-line command module.
pub mod single_flight;
pub mod storage_models_guard;
pub mod storage_ux;
// v0.2.92: "a child's stdout is a machine contract" helpers — the STRICT
// parse's diagnostic, shared by every site that reads JSON off a subprocess
// (projects_v2's three migrate-schema parses, bundle_staleness's census).
pub mod subprocess_contract;
pub mod telemetry_cmd;
// V52-AI (v0.2.52): MCP fork-bomb mitigation. Lockfile at
// <vct_root>/.update-in-progress.json that MCP servers + ensure-containers
// hooks read to decide whether to skip startup during an active update.
// Without this gate, Windows users saw ~97 python + ~77 node MCP
// processes spawn in a respawn loop, requiring manual taskkill.
pub mod update_gate;
// v0.2.95 phase 1: the orchestrator-repo update SEQUENCE — in-progress
// pre-flight → sentinel clear → MCP gate → hub stop → pre-pull renames →
// fetch → A0 pre-merge → F1 → generated reconcile → pull plan → pull →
// classification → HEAD-advance. Extracted VERBATIM out of
// `installer::update_orchestrator`: every shared STEP of the two update
// surfaces had been extracted over six releases, but never the sequence, so
// the two commands still drifted in twelve places on the SAME git clone
// (`.claude/context/reviews/UPDATE-SURFACES-DUPLICATION-2026-09-18.md`).
// v0.2.100 WP-03b: both surfaces are gone; `update_run::run_update` is the
// one driver and this module holds its git operations.
pub mod update_pipeline;
// v0.2.100 WP-03a (AD-1): the ONE orchestrator-update pipeline — thirteen
// fixed phases with a phase ledger, one command (`run_orchestrator_update`),
// preflight before any mutation, install.py always, one version-guarded
// relaunch. `update_failure` is the one home for how its failures reach the
// user (`{kind, message, …}`, never empty, never "Update failed:"-prefixed).
pub mod update_failure;
pub mod update_run;
// v0.2.113: what a pull/merge/rebase `--autostash` could not put back.
pub mod update_autostash;
// v0.2.71 Track T-WT (modes extended v0.2.91): GUI-only per-project worktree-repo mode
// backing the subagent-git modal. NOT hub-resolved (config_api.rs untouched);
// the harness spawn pathway VCO would need to consume it cannot be
// intercepted. The generate_handler! entries for set_worktree_repo_mode / plan_project_git_repo
// are added to lib.rs by the integrator (T-D-launcher owns lib.rs).
pub mod worktree_repo_mode;
