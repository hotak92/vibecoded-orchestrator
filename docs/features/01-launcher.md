# VCT Launcher

Desktop control plane for `vibecoded-orchestrator`. Tauri 2 (Rust) backend, SvelteKit frontend, single native window on Windows / macOS / Linux. Manages project lifecycle, module catalog, secrets, licensing, and Claude Code surface configuration. Rust source in `launcher/src-tauri/src/`; SvelteKit UI in `launcher/src/`.

Pre-built binaries ship under `launcher/dist/<os-arch>/` per release: `linux-x64/`, `macos-arm64/` (Apple Silicon — the legacy `experimental_macOS/` path was removed from all consumers in v0.2.53 M-P0-2; `start-launcher.command`, `post-install-launcher.sh`, and `rebuild-dist-binary.sh` now consume `macos-arm64/`), `windows-x64/`. Each dist subdir ships three artefacts (`vct-launcher`, `vct-hub`, `vct-updater`) plus a per-binary `<name>.metadata.json` sidecar (CI-written; consumed at runtime by `start-launcher.*`).

---

## Project Lifecycle

Projects are the launcher's primary unit. Each one has a stable UUID, a slug for URLs, an assigned host (`base` or `mao`), and three env files written in lockstep so VS Code, the Claude Code CLI, and the Desktop app all see the same per-project configuration. Deletion never touches user code on disk — it only removes the launcher's DB row.

### Project Creation
`create_project_v2` in `commands/projects_v2.rs` creates a folder (`mkdir -p` if absent), generates a UUID v4 id, derives a URL slug, inserts a DB row, writes per-project env files to three surfaces, and records an audit event — all in one command.

### Add Several Projects at Once
`scan_projects_under_root` in `commands/project_scan.rs` finds the project folders under a parent folder. It is read-only and bounded (three levels, 5,000 folders, 200 projects), follows no links, and leaves out registered folders, VCO clones and `*.vco-lanes`. `BulkImportProjectsModal.svelte` adds the ticked folders one after the other through the same queue as **+ Add Project** (`projectSetup.enqueueAdd` → `create_project_v2`), waiting for each project's setup to end before the next. The run logic is in `src/lib/bulk-import.ts`. User guide: [Add several projects at once](../GETTING_STARTED.md#add-several-projects-at-once).

### Project Host Assignment
Each project is assigned one host at creation: `"base"` (VCO) or `"mao"`. Enforced at the DB level (`CHECK (host IN ('base','mao'))`); cannot be changed without `switch_project_host_v2`.

### Host Switch with Module Pruning
`switch_project_host_v2` transitions between `base` and `mao` hosts, automatically removing MAO-only modules (suffix `-mao` or known MAO-only IDs). Returns `{project, modules_removed, modules_preserved}`.

### Project Rename with Slug Regen
`rename_project_v2` regenerates the URL slug from the new name. Old `/p/<old-slug>` URLs return 404 with a friendly message — they do not silently redirect.

### Project Deletion (Zero-Destruction)
`delete_project_v2` removes the DB row (cascading to `module_installs`, `project_agents`, etc.) but never touches the user's folder on disk. The `delete_folder` parameter is accepted for API parity but is intentionally a no-op.


### Auto-select Single Project
The `projects` store auto-selects a project when exactly one exists, so a freshly-onboarded user never lands on an empty state.

### Stale Selection Recovery
On `projects.load()`, if the previously selected project id no longer exists, the selection is cleared gracefully rather than leaving the UI broken.

### Per-project Env File Tri-write
On project create (and update), the env projection (`python -m vco_lib.config_projection apply`, spawned by `apply_project_env_via_python`) writes `KG_COLLECTION`, `PROJECT_NAME`, `DEVELOPMENT_COLLECTION` to `.claude/settings.json` `env` and `.claude/env`. (`CONVERSATION_COLLECTION` removed 2026-04-30 — capture flow deprecated.)

<details>
<summary>Details</summary>

Two surfaces written:
1. `.claude/env` → POSIX `export` file sourced by `tools/claude` wrapper or shell rc (CLI users)
2. `.claude/settings.json` → `env` block (canonical path: read by CLI, Desktop app, and VS Code extension, AND propagated to MCP subprocesses on every platform we've tested)

Both use **read-merge-write** semantics: existing keys in the file are preserved. Only the specific keys being written are replaced. Corrupted JSON is handled with a warning and safe overwrite. Covered by unit tests in `commands/projects_v2.rs`.

v0.2.12 (PR-27, 2026-05-16) removed a historical third surface (`.vscode/settings.json` `claude-code.env`). Empirical sentinel testing on Linux Claude Code 2.1.143 confirmed that block did NOT propagate to MCP subprocesses, so the launcher no longer writes it. The Pylance/file-watcher exclude block in `.vscode/settings.json` is still managed by the Python-side `_backfill_vscode_excludes_in_project` (a separate code path). See `docs/CLAUDE_CODE_COMPATIBILITY.md` → "Per-project env files" for the empirical-trace reference.

</details>

### KG Collection Name Sanitization
`sanitize_kg_collection` converts any project display name into a Weaviate-safe collection name (TitleCase, alphanumeric only, leading-digit guard). `"my-project"` → `"MyProject"`, `"123-foo"` → `"P123Foo"`.

### Launch in Editor / Terminal
`launch_project_in_editor` opens the project folder in VS Code (`code <folder>`) or spawns a system terminal running `claude`. The `surface` parameter accepts `"vscode"`, `"cli"`, or `"auto"` (prefers `code` on PATH, falls back to `claude`). Covers gnome-terminal, konsole, xterm (Linux), Terminal.app (macOS), Windows Terminal / PowerShell (Windows).

---

## Onboarding Flow

A four-step wizard at first launch: welcome, infrastructure detection (probe ports, offer to reuse running services), install configuration (path, container sharing, volume location), and an optional GitHub PAT. Completion is gated by a regression-test invariant: the wizard must always finish with at least one project row in the DB.

### 4-Step Onboarding Wizard
`OnboardingWizard.svelte` guides new users through: welcome → infrastructure detection → install configuration (path, container sharing, volume location) → GitHub PAT (optional). Completion persists `vct.onboarding_complete` to localStorage.

### Shared Container Detection
Step 3 probes the three default service ports (Weaviate, local models, code-embed). If all are already running, the wizard shows "Reusing existing services." The `useSeparateContainers` checkbox maps to `VCT_FORCE_SEPARATE_CONTAINERS=1` for advanced isolation.

### Volume Location Picker
On first install with no existing named volumes, the user can choose between the runtime default (`~/.local/share/containers/storage/volumes/`) and a custom path. A `docker-compose.override.yml` with bind-mount overrides is written to `infrastructure/`. When existing volumes are detected, the picker is replaced by a read-only info panel — no override is generated to avoid masking existing data.

### Optional GitHub PAT
Step 3 offers an optional GitHub PAT input (`githubPat`). Saved to the OS keychain for future auto-update flows. Skipping does not block onboarding completion.

### Onboarding Finish Regression Guard
A unit test (`onboarding_finish_inserts_project_row`) verifies that completing the wizard always produces at least one DB project row — guards against a regression where the flow ended with zero projects.

---

## Catalog & Modules

The Catalog is where projects pick up new capabilities. Module manifests are the unit of distribution — bundled core manifests ship with the launcher; user-added or paid modules live under `~/.vct/modules/`. The installer engine refuses to run shell metacharacters inside post-install commands, so a malicious manifest cannot inject `&&` or `$(..)` even if a user trusts the wrong source.

### Module Catalog Browser (`/modules`)
`ModuleCatalog.svelte` lists modules from `list_module_catalog` (scans bundled manifests + `~/.vct/modules`). Cross-references `list_installed_modules(project_id)` for install state. Filter pills: All / Free / Paid / Installed. Full-text search on name + description.

### Module Kinds
Catalog entries carry a `kind` field controlling how the card renders: `bundled` (always installed, cannot be uninstalled), `available` (installable), `installed` (has Reconfigure / Uninstall), `subcomponent` (ships with a parent module), `coming_soon` (announced, no Install button).

### Coming Soon Tier + Target
`coming_soon_tier` and `coming_soon_target` fields display the planned tier (e.g. `"pro"`) and shipping window (e.g. `"Q3 2026"`). Reserved for roadmap-committed items only.

### Bundled Core Manifests
Six manifest JSON files under `launcher/bundled_manifests/` are embedded in the launcher and hub binaries (`vct_launcher_core::bundled_manifests`) and written to `~/.vct/bundled_manifests/` on every launcher and hub start, so an update refreshes them: `vct-kg`, `vct-codegraph`, `vct-search`, `vct-code-embedding`, `vct-hub-api`, `vct-session-state`. All free/AGPL-3.0. They are installed for every project (the catalog's `bundled` kind): the hub's `/env` serves their settings and secrets with no per-project install row. CI validates each with the real parser (`manifest-validate.yml`), and so does `cargo test` (`every_bundled_manifest_parses_strictly`).

<details>
<summary>Details</summary>

Manifests contain metadata, settings and install instructions. The components themselves ship with the orchestrator (MCP servers, hooks, the hub); a bundled module's settings reach its consumer through the hub's `/env` — e.g. `vct-session-state`'s `CONTEXT_STATE_MAX_LINES` / `MEMORY_MAX_LINES`, which the `context-size-check` hook resolves (env var → `/env` via `.claude/scripts/vct_secrets_resolve.sh` → default). See `launcher/bundled_manifests/README.md`.

</details>

### Module Manifest Schema (`vct-module.json`)
`manifest.rs` parses the full module manifest format: `id`, `name`, `version`, `description`, `category`, `tags`, `compatibility` (hosts), `license` (required, variant_ids, min_orchestrator_tier), `requirements` (RAM, OS), `install` (method + post_install commands), `secrets`, `settings`, `runtime`, `mcp_registration`, `setup_wizard`, `upgrade`, `uninstall`, `provides/consumes`. Unknown top-level fields are silently ignored for forward compatibility.

### Installation Engine (`installer_engine.rs`)
`run_install` walks the install steps: git clone / tarball / pypi / npm fetch, then `post_install` commands. Commands are tokenized via `shlex` and spawned directly — never through a shell — so manifests can't smuggle `&&`, `;`, or `$(..)`. Install paths are validated to stay under `~/.vct/modules/` (path traversal guard). Progress emits as `module://install-progress` Tauri events with stage + percent.

### Admin Visibility Filter
Modules with `visibility: "private"` or `"test"` are hidden from non-admin users. The `isAdminUser` derived store gates this filter on `tier === 'admin'`.

### License-Gated Install
Modules with `license_required: true` and `is_licensed: false` show "Activate license" instead of Install. The license check reads from the `tier_cache` table (offline-safe, 3-day grace). → See [06-license-and-commercial.md](06-license-and-commercial.md#tier-cache-launcher) for the full tier cache spec.

### Module Enable/Disable Toggle
Installed modules have an `enabled` column in `module_installs`. Toggle without uninstalling; the Hub API and MCP registration respect `enabled=false` to skip starting the module.

### Module Tauri commands (`commands/modules.rs`)
Six commands cover the module catalog + lifecycle surface: `list_module_catalog()` (full catalog), `install_module_for_project(project_id, module_id, settings)` (drives the installer engine + audits), `uninstall_module_v2(project_id, module_id)` (removes the install row + the on-disk module copy), `list_installed_modules(project_id)` (per-project install state), `module_status_v2(project_id, module_id)` (single-module status: installed/enabled/version), `set_module_enabled_v2(install_id, enabled)` (enable/disable toggle without uninstall). Every mutating call audits.

---

## Settings & Preferences

Settings split cleanly between global (one row per key in `db::settings`) and per-project (one row per `(project, module, key)` in `module_settings`). Secrets never live here — see [Secrets Management](#secrets-management).

### Settings Panel (`SettingsPanel.svelte`)
Global settings: profile, about. Backed by `db::settings` table (key/value JSON store).

### Preferences → Startup: two switches, two different events
`/preferences` carries a **Startup** section with two toggles. They are deliberately separate: the events, the stores and the failure modes all differ, and one generalised "startup" control would have to branch internally on which service it meant.

**"Start background service on login"** (default OFF) registers/unregisters the `vct-hub` boot-autostart unit (cross-OS: systemd-user / launchd / Windows Scheduled Task) via `get_hub_boot_autostart` / `set_hub_boot_autostart`, wrapping `hub_status::{boot_status, register_boot, unregister_boot}`. It starts the background hub (not the launcher GUI) on login, so hooks / MCPs / scripts reach a resolver even before the GUI is opened. Tri-state: **enabled** / **disabled** / **unsupported** — when the host's init system can't be inspected the toggle is disabled with a hint rather than claiming a state it can't honor.

**"Start the launcher with a Claude Code session"** (v0.2.95, ruling R2 — default **ON**) is the launcher GUI's own switch, and it fires when you open a project rather than when you log in: the `session-start-ensure-hub` hook (Claude Code's `SessionStart`, and `.vscode/tasks.json` on VS Code's `folderOpen`) calls `python -m vco_lib.launcher_ensure ensure`, which starts this binary with `--start-hidden` if no launcher is running. Backed by `commands::session_autostart::{get,set}_launcher_session_autostart` over the `app_state` key `launcher.session_autostart` — a row the launcher WRITES and never reads, because its reader is a different process at a moment when this one is by definition not running. Binary rather than tri-state: unlike boot registration there is no host capability to inspect. No row means ON, which is how an existing install picks the behaviour up after an update without a migration. Details, including the per-OS "created hidden" mechanism and the `VCT_DISABLE_LAUNCHER_AUTOSTART` kill switch, are in `docs/CONFIGURATION.md`.

### Preferences → Services: automatic restarts (v0.2.106)
A **Services** section on `/preferences` carries one switch, **"Restart stopped services automatically"** (`commands/services_watcher_pref.rs`: `get_services_watcher_enabled` / `set_services_watcher_enabled`; field logic `lib/services-watcher.ts`). It writes the `app_state` row `launcher.services_watcher_enabled` — ONE row that BOTH automatic restarters read on every tick: the launcher's services watcher (`services/watcher.rs`, whose module doc had promised this toggle since v0.2.6) and the hub's infra watchdog (`vct-hub/src/infra_watchdog.rs::watcher_enabled`). Default ON (no row = self-healing, no migration). Flipping it needs no restart of either process. It disables automatic restarts only — it stops nothing, and a service stopped from the Services page stays down regardless of this switch (see the pause-marker bullet above). The same switch also governs the hub's one automatic END of a process (v0.2.107, `vct-hub/src/mcp_liveness.rs`, run inside the infra watchdog's tick): a VCO stdio MCP server that is alive but whose liveness heartbeat (`<vct_root>/run/mcp/<pid>.json`) has been stale for 10 minutes on two consecutive ticks, identity checked by pid + process start token + cmdline, is terminated so Claude Code starts a fresh one; with the switch off, a hung server is left as it is. The heartbeat file is named after the pid of the Python interpreter that runs the server (the record's `pid` field holds the same number). On Windows that is not the pid Claude Code started: a venv's `python.exe` is a launcher stub that starts the real interpreter as its child, so the file carries the child's pid and the stub has none. The hub's watchdog starts from the files and takes the pid from the record, so it checks and ends the right process; anything that starts from the client's spawned pid has to look at its descendants too (`vct_launcher_core::mcp_heartbeat::fresh_heartbeat_in_tree`, the one home of the heartbeat's location and 10-minute stale bound).

**Boot orphan-MCP reaper (v0.2.71; conservative since v0.2.108).** After the launcher wins its instance lock and has primed its install-root cache from launcher.db (so a binary outside the clone — the Windows / macOS first-install layout — resolves the root the DB names, as every other launcher path does; no resolvable root spares everything), `commands/update_gate.rs::steady_state_orphaned_mcp_reap` looks for VCO stdio MCP servers left behind by a closed session. It ends a process only when all of these hold: it runs one of THIS install's own server scripts by exact path (`<orchestrator root>/claude_mcp_servers/weaviate_mcp/server.py` or `…/vct_coordination_mcp/server.py` — another checkout, a `-m` module run, a relative path or an npm MCP is never matched); it is orphaned (its parent is dead, or on Linux/macOS it was reparented to a subreaper such as `systemd --user`) and older than 60 s; and neither it nor any of its child processes has a fresh heartbeat (a server still beating is alive, and on Windows the kill is a `taskkill /T /F` tree kill, which is why its children count). Every MCP-shaped process it looks at gets one log line in the launcher log: terminated, with the reason, or spared, with the reason. `VCT_LAUNCHER_ORPHAN_MCP_REAP=0` turns it off (see `docs/CONFIGURATION.md`). Since v0.2.106 a server ends itself when its client goes and since v0.2.107 the hub ends one that hangs, so for `weaviate-kg` the reaper is a backstop for when the hub is not running; it still matters for a server that writes no heartbeat.

### Preferences → Local model unloading and Keep loaded; Services → Local models (v0.2.106; v0.2.111)
One machine-wide idle time — how long the local model server keeps a model loaded after the last VCO request that used it — stored in `app_state` `local_models.idle_unload` (`ollama.idle_unload` before v0.2.111's migration 055), or `never` (`commands/local_models_lifetime_prefs.rs`: `get_ollama_idle_unload` / `set_ollama_idle_unload`; field `lib/preferences/OllamaIdleUnload.svelte`, logic `lib/api/local_models_lifetime.ts`). Beside it, the **Keep loaded** list — the models the hub never unloads for being idle and loads once the server is up — stored in `app_state` `local_models.keep_loaded` as a JSON array of VCO model ids (`get_local_models_keep_loaded` / `set_local_models_keep_loaded`; the options are the rows of `vco_lib/local_model_server/model_registry.toml`, which the Rust core compiles in through `vct-launcher-core/src/services/local_models_keep_loaded.rs` for the id → served-name mapping; it replaced `VCO_OLLAMA_KEEP_ALIVE`, retired in v0.2.111). The background hub owns unloading (`vct-hub/src/local_models_lifetime.rs`) and is the only one that does: the server's own idle timer is off (the router preset sets `sleep-idle-seconds = -1`). It reads both values on every check of the server's `GET /models` (every 5–30 s), so a change applies on its next check with nothing to restart. The parser, bounds (`0`–`30m` or `never`, `10m` when unset) and keys live in `vct_launcher_core::services::local_models_lifetime`, over the table `vco_lib/ollama_model_lifetime.toml`. The Services page's **Local models** card (`lib/components/OllamaModelsCard.svelte`) shows the hub's view — each loaded model, who decides when it goes and when, the recent unloads, the Keep loaded models that are not in memory and the ones the server could not load — and an **Unload now** button, through the hub routes `GET /api/v1/ollama/models` and `POST /api/v1/ollama/models/unload` (Tauri `ollama_models_status` / `ollama_unload_model`). Behaviour, limits and precedence: `docs/CONFIGURATION.md` → "Local model unloading".

### Services → Local models: backend and GPU verdict; Preferences → Services: network exposure (v0.2.111)
The Local models section of the Services page shows where the local model server runs — `Container` (Linux), or `Native process` (the `llama-server` the hub supervises on Windows/macOS), from the `service_endpoints` row's `backend` column — and the last session-start device check as one pill: `GPU VISIBLE TO THE LOCAL MODEL SERVER (<kind>)`, `NO GPU VISIBLE TO THE LOCAL MODEL SERVER (<kind>) — IT RUNS ON THE CPU` (a warning) or `NO GPU EXPECTED FOR THIS INSTALL`. The check is L1 only (does `llama-server --list-devices` list a hardware GPU): the pill never says a model is "in use" or offloaded — that is `vco doctor`'s L2, cached nowhere. The verdict is only read: the launcher command `get_local_models_gpu_verdict` (`commands/local_models_gpu_verdict.rs`) returns the cache file the session-start check writes (`<install root>/.claude/state/local_models_gpu.json`, `vco_lib/gpu_verify.py`); no file, an unknown check (which the session check caches as `unknown`, replacing an earlier verdict) or an unreadable file shows no pill. The decisions live in `$lib/api/local_models_gpu.ts` (`backendLabel`, `gpuVerdictLine`; vitest-pinned), the read happens once per page mount (no probe, no poll).

Preferences → Services has the switch **"Allow other devices on my network to reach VCO's services"** (v0.2.111, owner ruling 2026-12-16): off (default) = the published ports bind `127.0.0.1`; on = `0.0.0.0`. It writes the `app_state` row `network.bind_host` through `get/set_network_bind_host` (`commands/network_bind_host.rs`; the key and the two values mirror `vco_lib/launcher_db_reader.py` / `vco_lib/compose_env.py`, pinned by `tests/test_v02111_pn6_gui_parity.py`), with the one-line warning that the knowledge graph has no password and that the change takes effect at the next `python install.py --update` — the installer reads the row into `VCT_BIND_HOST`. Only the two values are accepted; a row holding anything else is shown as invalid and read as loopback. The pure half is `$lib/network-bind-host.ts`.

### Per-project Settings
`module_settings` table stores per-(project, module) non-secret settings as JSON-encoded values. Unique constraint on `(project_id, module_id, setting_key)`.

### Claude accounts (v0.2.105)
**Preferences → Claude accounts** (`lib/preferences/ClaudeAccounts.svelte`, a section of `/preferences`; the old `/preferences/accounts` route redirects there) lists every Claude login the model gateway can serve — the original one (`primary`) and any added by configuration directory — with its login state by name and expiry only, the gateway's fallback count and last reason, and its last automatic renewal; it adds an account (showing the `CLAUDE_CONFIG_DIR=… claude auth login` command for the user to run — the launcher never runs a login), removes one (refused while a project or the default uses it) and sets the default. **Project → Identity → Claude account** (`GatewayAccountPicker.svelte`, hidden while only `primary` exists) picks the account per project and states when the project is being billed to the fallback account. Every action goes through `python -m vco_lib.gateway_accounts` (Tauri commands in `commands/gateway_accounts.rs`); the registry lives in `app_state` `model_gateway.accounts` and is exported to the gateway at every change and once at boot. Behaviour and the fallback rules: `docs/CONFIGURATION.md` → "More than one Claude account".

### Per-project KG Binding
`project_kg_bindings` table maps a project to its primary Weaviate collection name, embedding dim, `knowledge/` dir path, and optional Weaviate URL override. Role can be `primary`, `shared`, or `archive`. (The `embedding_model` column survives in the schema with its historical values but is retired — v0.2.102 removed the per-binding KG model pick; the KG embeds with the one global embedding profile (Preferences → Embedding profile), for every project and the shared KG.)

### Per-project Code Graph Binding
`project_codegraph_bindings` tracks collection prefix, embedding model, last analyzed git SHA, and an `enabled` toggle. Used by the `/codegraph` UI to show analysis currency.

### Global Settings Store
Global settings persist immediately to SQLite via `invoke('get_setting')` / `invoke('set_setting')`. Each setting reads its value back from the backend on load and reverts the control on a failed write — there is no localStorage-only settings store.

---

## Deferral Ledger Panel (v0.2.91)

`UPDATE_DEFERRED` used to be a file the user found out about from a CLAUDE.md reminder. The **Pending actions** panel renders it in the launcher — grouped, dispositioned, dismissible — so a deferred condition is something you read and clear where you already are.

### Two scopes, two surfaces, never merged
A deferral belongs to a folder, and the panel never blurs which one:

| Scope | Renders on | Reads | Badge |
|---|---|---|---|
| **Project** | that project's **Settings** tab (`SettingsTab.svelte`) | `deferral_ledger_for_project(projectId)` → `<project>/.claude/context/UPDATE_DEFERRED.json` | in-panel, counts that project only |
| **Orchestrator root** | **Preferences → Updates** | `deferral_ledger_for_root()` → `<clone>/.claude/context/UPDATE_DEFERRED.json` | in-panel **and** the MenuBar `DeferralBadge`, both counting the root only |

The MenuBar badge is global chrome, so it counts the orchestrator root and says so in its title, its aria-label and its popover — it never sums in the selected project's entries. Every Dismiss confirmation names the entry, the scope, and the exact folder it will touch, and `dismiss_deferral_entry` takes the scope as an argument rather than inferring it, so a dismissal cannot act on the wrong ledger even if the UI were wired wrong.

### The JSON sidecar is the source of truth
`commands/deferral_ledger.rs` reads `UPDATE_DEFERRED.json` and **never parses the Markdown**. The `.md` is a lossy human render; the sidecar preserves multi-line `command_to_apply` blocks (with their `#` comment lines) verbatim and carries the machine-only `disposition` / `dismiss_fields`. An unknown `schema_version` is refused outright — the panel reports "could not read this ledger" rather than half-reading an unfamiliar shape, because a ledger that renders as "all clear" when it is actually unreadable is worse than one that admits it.

### Grouping is by DISPOSITION, not severity
Two groups: **Action needed** (open) and **Records / by-design** (collapsed). The split uses the WP-B disposition tier, resolved per entry as *explicit sidecar field → `deferral_registry::disposition_for(cid)` → `action_required`* — the same chain `DeferralEntry.resolved_disposition` applies. `action_required + auto_retryable` is the actionable partition, matching `deferral_registry::is_actionable` and Python's `split_by_disposition`, and it is what the **group** renders. Severity still renders as a chip (it says how loud; the disposition says what you owe) but does not decide the split — conflating the two is exactly what made a completed repair record and genuinely pending work look identical.

An entry whose condition id is not in the registry is shown as `action_required` **and labelled as such** ("not in the deferral registry, so VCO is being conservative") — the default is a posture, not a verdict.

### The badge counts `action_required` only
Group membership and badging are two questions, answered differently (user decision 2026-08-27).

- **The group** holds the whole actionable partition. An `auto_retryable` condition is open work and stays visible, with its "VCO retries this itself" line and its retry trail.
- **The badge** — `deferral-ledger.ts::badgeCount`, mirrored by the Rust `action_required_count` — counts `action_required` alone. Badging a condition VCO is already retrying makes chrome nag about something the reader cannot usefully act on.

When the two differ the panel says so under the group heading ("*N* of these are conditions VCO retries itself — shown here, not counted in the badge"), so a group of three under a badge of one reads as tiering rather than as a counting bug. The MenuBar popover carries the same sentence. `actionable_count` (the wider partition — what the CLAUDE.md reminder and `vco doctor` count) is unchanged on the wire and still agrees with `is_actionable` across Rust, Python and the panel; `tests/test_v0291_deferral_ledger_parity.py` pins both numbers against both languages.

### Retry visibility
For `auto_retryable` conditions the panel reads `<folder>/.claude/logs/deferral-retries.jsonl` and renders what VCO already tried: attempt count (the `started` rows — the same rows `deferral_retry.attempt_count` counts, so the panel's cap engages exactly when the driver's does), the per-attempt outcome rows, and the attempt cap once reached. **`inconclusive` is a first-class outcome**, coloured and worded apart from `failed`: it means a handler ran, exited 0, and the condition is still in the ledger — "ran, nothing proven". The driver refuses to call that a failure and the panel must not either.

### Boot doctor + retry dispatch
`lib.rs::setup()` spawns one `tauri::async_runtime::spawn` beside the binary-freshness probe that runs `python -m vco_lib.doctor --folder <root> --scope boot --json` and then fires `python -m vco_lib.deferral_retry --folder <root>` detached. Three deliberate properties: exit 0 and exit 1 are both valid outcomes (exit 1 means a probe found a problem — the doctor working); the launcher emits **nothing** of its own (the doctor writes its findings into the ledger and the panel renders them, so there is one channel for these facts, not two); and the retry dispatch fires unconditionally because `deferral_retry` self-gates on positive backend evidence plus a per-folder pidfile. Nothing here blocks the `[vct] setup complete` marker.

### MCP maintenance cross-links
The `/mcp` page's maintenance section carries these v0.2.91 additions, because that is where a user looks when MCP rows seem wrong:
- **npx presence is tri-state** — `present` / `missing` / `unknown`. "The probe could not run" is rendered as its own sentence and never as "npx is missing"; only the latter is actionable. The one-line `remediation` from `mcp_registration_status` renders under it.
- **"cannot spawn"** tags a registered entry whose bare command provably does not resolve (`command_resolvable === false`). `null` — not applicable, or the probe could not run — tags nothing, matching the badge's positive-evidence-only rule.
- **`convergence_pending`** (from the orchestrator-root ledger) surfaces here with its scope named. **Retired MCP rows** (`$._vct_retired` in `config_json`, read via `list_project_mcp_servers`) are a note on the server's row in the project's own list ("This project" on `/mcp`, and the project's MCP servers section). A retired row is disabled and badged, never deleted; one the user has re-enabled is labelled as such, because the convergence engine's idempotence leaves it alone.

Decision logic lives in `$lib/deferral-ledger.ts` and `$lib/components/mcp-maintenance-logic.ts` (unit-tested with vitest); the Rust half is unit-tested on fixtures in `deferral_ledger.rs`, and `tests/test_v0291_deferral_ledger_parity.py` pins the cross-language mirrors (sidecar schema version, retry cap, retry status vocabulary, the actionable partition, and the badge's narrower `action_required`-only count on both sides).

---

## Secrets Management

Secrets are kept out of the launcher's SQLite database entirely. Storage is the OS keychain; the DB only records *which* secrets a project needs (not their values), and even the secret-preview command returns first-4 + last-4 chars rather than the full value.

### OS Keychain Storage
`secrets.rs` stores all secrets in the OS native keychain (macOS Keychain, Windows Credential Manager, Linux libsecret/GNOME Keyring). Secrets never touch the SQLite DB or any file on disk.

### Secret Scopes
Three scopes with distinct keychain service namespaces: `PerProject { project_id }` → `vct.<project_id>.<module_id>`, `Global` → `vct.global.<module_id>`, `Shared { project_id }` → `vct.<project_id>.shared.<module_id>`.

### Secrets Panel UI
`SecretsPanel.svelte` provides scope toggle (per-project / shared / global), list of known keys with Set / Update / Clear, masked preview for sensitive entries, and an add-new form. Secret values never leave the Rust process memory.

### Secret References (No Values in DB)
`project_secret_refs` table records which secrets a project requires and how to resolve them (`keychain-per-project`, `keychain-shared`, `keychain-global`, `file`, `env`) — never the values. The `is_set` flag is updated by a presence check at runtime.

### Secrets Tab in Project State
`project-state/SecretsTab.svelte` shows the secret refs for the active project, with resolution source per key. Backed by the `list_project_secret_refs` command.

The "Set?" column is a **live two-store probe**, not the row's stored `is_set` column. That column is a snapshot the ref's writer left behind (the hub's `.env` migration registers rows with `is_set = true` and nothing revises it), so rendering it reported "set" for keys the user had since deleted and "missing" for keys that resolve from the tier-2 file store. The tab now asks `get_secret_status_v2` per ref — the same command the Preferences → Secrets panel uses — and renders the shared `badgeOf` verdict: `set` / `paused` / `set — file store` / `unknown` / `not set`. `unknown` is a distinct state on purpose: a store that could not be read is never reported as an absence. Derivation + tests: `launcher/src/lib/project-state/secret-ref-status.ts`.

### Secrets / settings Tauri commands (`commands/secrets_cmd.rs`)
These commands cover the GUI keychain surface:
- `set_secret_v2(scope, module_id, key, value)` — write a secret to the OS keychain. The plaintext value never reaches SQLite.
- `clear_secret_v2(scope, module_id, key)` — delete a keychain entry.
- `get_secret_status_v2(scope, module_id, key, requester_project_id?)` — presence check (no read). Its `is_set` answers the launcher's **permission** question — true ⇔ the OS keychain holds a value AND the per-`(secret, requester)` active flag is set — so it deliberately ignores the tier-2 file store, which that matrix does not govern; it also returns the two-store `StoreReport` the GUI badges render from. (The boolean-only `is_secret_set` command was retired in v0.2.100; this is its replacement.) **Do not widen `is_set` to consult the file store** — that would silently extend a permission decision over a store the matrix has no authority over; render presence from `StoreReport` instead.
- `get_secret_preview(scope, module_id, key)` — first 4 + last 4 chars (never the full value); used for "currently set" display.
- Module settings are served by `module_gui.rs`, not this file: `get_module_setting`, `set_module_setting` (the one settings write gate, `module_settings_schema::write_module_setting`: a declared setting is validated against its manifest declaration, a setting whose value lives elsewhere is refused, and an installed module's setting is stored only for a project it is enabled in — v0.2.97) and `list_module_settings`. The `get_setting_v2` / `set_setting_v2` / `list_module_settings_v2` commands were retired in v0.2.100 in their favour.

---

## License & Tier

The launcher's role here is narrow: cache the validated tier so the rest of the UI knows what to show, store the license key in the OS keychain, and audit activation. All actual tier classification happens server-side in the `validate-tier` Supabase edge function.

For the full tier model, see [06-license-and-commercial.md](06-license-and-commercial.md).

### Tier Cache (Offline-Safe, 3-Day Grace)
`tier_cache` table holds exactly one row: `orchestrator_tier`, `module_licenses` (JSON), `last_validated`, `last_error`. On network failure, cached tier remains authoritative for up to 72 hours. Seeded with `free` on first run.

### License Tiers
Five tiers: `free`, `pro`, `mao`, `enterprise`, `admin`. The `admin` tier was added in migration 005 via SQLite table-recreate (SQLite cannot drop CHECK constraints in place).

### license_refresh Command
POSTs `{license_key, machine_id_hash}` to the configured `validate-tier` endpoint (8s timeout). On 401 drops immediately to `free`; on other errors keeps existing cached tier and records the error.

### Machine ID Binding
`machine_id_hash()` returns SHA-256 of a platform-stable host identifier as a 64-char lowercase hex string. Source by OS: Windows `HKLM\SOFTWARE\Microsoft\Cryptography\MachineGuid`; macOS `IOPlatformUUID` via `ioreg -rd1 -c IOPlatformExpertDevice`; Linux `/etc/machine-id` (fallback `/var/lib/dbus/machine-id`). Same algorithm as `VCThelpers/license/validator.py::_machine_id_hash`. The MAC-based algorithm (`uuid.getnode()`) was retired in v0.2.36 because laptops with shifting NICs broke the binding; see `docs/license/MACHINE_BINDING.md` for the rationale. Only the hash is sent to the validation endpoint; the raw host id never leaves the process.

### License Activate / Deactivate
`license_activate` writes the key to the OS keychain under `vct.global.licensing.VIBECODED_LICENSE_KEY`, audits the action (key prefix only), then calls `license_refresh`. `license_deactivate` deletes the keychain entry and resets tier to `free`.

### `VCT_VALIDATE_TIER_URL` Override
Operators can set `VCT_VALIDATE_TIER_URL` to point at a staging or dev validate-tier endpoint without modifying source. The compiled-in default lives in `commands/licensing.rs::DEFAULT_VALIDATE_TIER_URL`.

### Security Audit Tests
`licensing.rs` includes source-level audit tests: (1) default validate URL must not contain `supabase.co`, (2) production source must not contain bypass symbols (`MAINTAINER_TOKEN`, `ed25519_dalek`, etc.). Run as Rust unit tests to prevent accidental regression.

### Admin-only Routes
`/admin/diagnostic`, `/admin/feature-flags`. Gated by `tier === 'admin'` in `+layout.svelte`. Client-side check is UX only; each admin tab re-validates server-side.

### Dev-Time License Testing
Dev-time license testing goes through the ActivationModal against a staging `VCT_VALIDATE_TIER_URL` endpoint — there are no client-side test activation codes.

---

## VS Code & Claude Code Surface Integration

The launcher edits `~/.claude.json` and the project's `.claude/settings.json` to register MCP servers and per-project env. All writes are atomic (`write→rename`) and preserve unrelated keys — the launcher is one of several writers to these files, never the only one. As of v0.2.12 (PR-27, 2026-05-16) the launcher no longer writes `claude-code.env` into `.vscode/settings.json` — that block did not propagate to MCP subprocesses on Linux. The Pylance/file-watcher exclude block in `.vscode/settings.json` is still managed by the Python-side `_backfill_vscode_excludes_in_project`.

### MCP Registration (`mcp_registration.rs`)
`register_mcp` patches `~/.claude.json` at `mcpServers.<id>` via atomic `write→rename` with an OS pidfile lock (prevents concurrent-session corruption). All other top-level keys are preserved — verified by unit test.

### MCP Deregistration
`deregister_mcp` drops only the named `mcpServers.<id>` key; sibling servers are untouched.

### MCP servers (`/mcp`)
The page opens on the project selected in the top bar. **This project** (`McpServerList.svelte`, also the project's own MCP servers section) has one switch per server, read from `~/.claude.json` `projects[<path>].disabledMcpServers`, the list Claude Code honours. A switch adds or removes only its own server's name, so one turned off in Claude Code itself keeps its state. On Windows Claude Code writes the `<path>` key with forward slashes and either drive-letter case; every such spelling of the folder is read and written (`mcp_registration.rs::matching_project_keys`). **All projects** is the computer's configuration, and names the projects that turned a server off for themselves.

`McpDashboard.svelte` lists all registered MCP servers (built-in + custom), shows enabled/disabled toggle. Built-in servers cannot be removed — only toggled. "Built-in" is every name in `vco_lib/mcp_scan_rules.toml` `[bundled].all_names`; the two that a current install registers are `weaviate-kg` and `playwright` (`[entries].default_names`) — the other names (`ollama`, `search`, `code-embedding`, `mermaid`, `excalidraw`, `vct-coordination`) are retired or module-provided entries the launcher still recognises as VCO's.

### Custom MCP Server Addition
"+ Add custom MCP server" form writes to three locations: `~/.vct/orchestrator.json` (launcher config), `~/.claude.json` (Claude Code reads this), `.claude/settings.json` env block (orchestrator subprocess). Documented in `launcher/docs/MCP_INTEGRATION.md`.

### Dashboard Tauri commands (`commands/dashboard.rs`)
These commands back the orchestrator-config and MCP-management surfaces in the launcher dashboard:
- `get_orchestrator_config()` — read `~/.vct/orchestrator.json` (the launcher's orchestrator settings). Writes go through the per-field commands below (`update_orchestrator_setting`, `toggle_mcp_server`, `add_custom_mcp_server`, `remove_mcp_server`); the whole-config `save_orchestrator_config` was retired in v0.2.100 because it bypassed their guards.
- `update_orchestrator_setting(key, value)` — patch a single setting and return the updated config. The dashboard's update-check and telemetry switches do not go through it: they use the same commands as Preferences (`set_auto_check_enabled`, `telemetry_set_master`, `telemetry_set_consent`). A telemetry switch saved as OFF by an older launcher in `orchestrator.json` turns the real master switch off once at start-up; one saved as ON changes nothing.
- `get_mcp_servers()` — list MCP servers known to the launcher (built-in + custom) with enabled state.
- `toggle_mcp_server(mcp_id, enabled, user_apps)` — flip the enabled flag for one server.
- `update_mcp_setting(...)` — change a per-server setting (e.g. backend, model).
- `add_custom_mcp_server(server)` — append a user-defined MCP server to the registry.
- `remove_mcp_server(mcp_id)` — remove a custom MCP server (built-ins refuse).

### `tools/claude` Wrapper
A thin shell wrapper that sources `.claude/env` before exec'ing the real `claude` binary, so CLI users without VS Code get per-project KG routing automatically.

---

## Container Management

A user with several VCT projects shouldn't end up with one Weaviate per project. The launcher probes default ports first and offers to reuse anything already running; only if reuse is declined (or impossible) does it spawn fresh containers. Volume migration goes through a single audited code path with rollback.

### Shared Services Detection
Before spawning new containers, the installer (via `vco_lib/service_detection.py`) probes Weaviate, the local model server and code-embed — VCO ports and the upstream defaults — and content-fingerprints what answers. A Weaviate holding VCO data is adopted; a third-party Weaviate goes through the adoption choice (a third-party model server is never adopted since v0.2.111). → See [05-install-and-secrets.md](05-install-and-secrets.md#shared-service-reuse) for the full detection flow.

### Volume Configuration Commands (`storage_ux.rs`)
Four Tauri commands govern volume layout: `get_volumes_config` (current bind-mount paths or named-volume mode), `set_volumes_config_for_install` (persist new paths and write the compose override), `set_volumes_config_dry_run` (preview the override without writing), `migrate_volumes` (the only function permitted to call `podman volume rm` / `docker volume rm`).

### Volume Migration Flow (`migrate_volumes`)
`compose down` (no `--volumes`) → `cp -a` each volume → write `docker-compose.override.yml` → `up -d` → wait for health → only then remove old volumes. Any failure triggers rollback.

<details>
<summary>Details</summary>

Migration emits phase-level `volumes://migrate-progress` Tauri events so the UI renders a real progress bar: `StoppingContainers`, `CopyingVolume {volume_role, index, total}`, `WritingOverride`, `StartingContainers`, `WaitingForHealth`, `RemovingLegacyVolumes`, `Done`, `RollingBack {reason}`. This addresses the dead-spinner UX for users with multi-GB Weaviate volumes (5+ min `cp -a`).

</details>

### Zero-Destruction Install Guard
An audit test (`test_no_destructive_subprocess_calls_in_install_path` in `tests/test_v02102_rust_source_scan_gates.py`) scans the production code of the install-path files (`install.py`, `install.sh`, `installer.rs`, `projects_v2.rs`) for banned commands: `podman`/`docker volume rm`, `podman`/`docker volume prune`, `compose down --volumes` / `-v`, `podman-compose down` and `docker-compose down`. Test-gated Rust items are blanked one by one, so every production line is scanned. Prevents accidental destructive commands from slipping into the install path.

### Service Lifecycle on Launcher Start/Stop
`commands/lifecycle.rs` ties the backing services (Weaviate, local models, code-embed) to the launcher's own lifecycle:

- **Auto-start on boot**: `services_start_all()` brings up the stack at launcher startup — compose is invoked with the **explicit `vco_managed` service list** from the `service_endpoints` rows (`--no-deps`; there is no bare `up -d` anywhere), and adopted containers are started **by name only**. Failure does not block the launcher window — the Services route surfaces the error.
- **Per-service controls**: `service_start`, `service_stop`, `service_restart` Tauri commands surface to the Services page's **Start**, **Stop** and **Restart** buttons. Service names are validated against a hardcoded allowlist (`weaviate`, `local_models`, `code_embed`; `ollama` is accepted as an input alias of `local_models`); arbitrary names refuse.
- **Native local models controls** (v0.2.111): for an enabled `local_models` row whose backend is `native`, the same three buttons use the hub's existing `POST /api/v1/services/local_models/{start|stop|restart}` routes and need no container runtime. **Stop** creates the shared pause marker and immediately stops only the identity-proven child the hub holds; it remains stopped until **Start**. **Start** removes the marker and starts the child. **Restart** performs that verified child stop followed by a fresh child start, resetting its automatic-respawn budget; it never restarts the hub. A foreign listener is left alone, an unproved stop is an error, and an unreachable hub or unavailable native supervisor is reported rather than treated as success. The page refreshes the server's own health status after every action. Container rows keep their existing guarded runtime paths. The launcher watcher delegates every AUTOMATIC native restart to the hub's supervisor: it neither races that supervisor nor clears a pause marker written after the watcher's paused check.
- **Runtime decision** (`services/runtime.rs`): one verdict, asked from Python (`python -m vco_lib.runtime_reconcile decide --json` — the same answer the session hooks and the boot service use): `VCT_CONTAINER_RUNTIME` if set, else the runtime the install recorded (`state/install/runtime.txt`), else podman-first auto-detection; a pinned runtime that is down is refused with Python's refusal text shown as is. The macOS/Windows Podman-Machine check (`podman machine list`) is kept as a prompt hint only.
- **Service endpoints rows** (v0.2.97): the launcher.db `service_endpoints` table (migration 047) is the one source of truth for where each service runs — mode (`vco_managed` / `adopted_container` / `adopted_external`), host/port, container identity and data mount. When detection finds a foreign Weaviate, `ExternalServicesDialog.svelte` prompts with the candidates from `python -m vco_lib.service_endpoints candidates --json` (name, compose project, image, port, whether VCO data was found, compatibility verdict); the actions are **Use this one** and **Run VCO's own copy**, landing in the row via `service_endpoints adopt` / `use-vco-copy`. The Services page shows a "Where it runs" column with the mode badge, a **Change…** action, and — for adopted containers — the opt-in **Let VCO manage it** transfer (`hand-to-vco`, with the data mount named and verified).
- **Frontend events**: `vct-services-lifecycle` (start/stop/restart progress) and `vct-external-services-detected` (adoption prompt trigger). Lets the UI render real-time state without polling.
- **Zombie recovery**: when a service's runtime state reports `zombie: true` (a container stuck in a wedged state), the Services route renders a **"stuck"** badge in the Status cell and a **Recover** button (shown only when the service is zombie and has a container name). Recover calls `recover_zombie`; on failure it surfaces a page banner and refreshes the services snapshot. Recover removes and re-creates a stuck container only when its own labels prove it is VCO's (and its data guard passes); any other stuck container is only **started**, by name, with a message naming why VCO will not remove it. The per-service Stop and Restart buttons act on the container **by the name its row records** without consulting its labels — they are your explicit action on whatever container carries that name (the label check is the hub watchdog's rule, which only ever acts on containers it can prove are VCO's).
- **What the watchdog never heals** (v0.2.102): a stopped container whose compose labels name another project — **including a legacy VCO compose project** (an older install's home): by design it is recorded as `watchdog_foreign_container` and left alone, and `python install.py --update` is what takes such a container over, through its compose-identity guard. A container a project **declared unmanaged** on its Identity tab ("Infrastructure this project owns") is the explicit form of the same rule: the watchdog does not even inspect it. When the watchdog gives up on a VCO service after repeated failed heals, it writes the `watchdog_gave_up` ledger entry (service, attempts, last error, remedy), cleared once the service is seen running.
- **Adopted services the watchdog does heal** (v0.2.105): an `adopted_container` row with autostart — the row the session hooks already start by name — is started BY NAME by the watchdog too, but only when its live container carries the installer's own compose project label (VCO's own stack container that the reconcile recorded as adopted). It is never created, composed or removed, and a container adopted from anyone else is still left alone. Before this, such a row was skipped entirely, so VCO's own Weaviate / Ollama recorded as adopted were restarted only at the next session start.
- **One pause rule for every automatic restarter** (v0.2.106): the shared watchdog-pause marker (`vct_launcher_core::services::watchdog_pause`, `<vct_root>/state/watchdog-paused/<service>`) binds BOTH automatic restarters — the hub's infra watchdog and the launcher's own services watcher (`services/watcher.rs`, which previously ignored it: ~30 s after a Services-page Stop it restarted the service AND cleared the marker, ruining in-flight volume copies). Both now skip a paused service (the launcher watcher logs a `skipped_paused` row to `services-watcher.jsonl`) and neither ever clears a marker: an AUTOMATIC restart goes through `service_restart_automatic`, which performs no marker write at all; only an explicit user action (Start / Restart from the GUI or CLI — `service_start` / `service_restart` / `services_start_all` / `services_restart_all`) clears one. The launcher's boot auto-start (`auto_start_on_boot` → `services_start_all`) is the one deliberate non-user caller that still clears markers: the owner ruling "all VCO services up as soon as any VCO project opens" makes launcher start an explicit bring-up, so keep the launcher running while a maintenance pause must hold.

### Model Gateway Supervision (hub-side, v0.2.95)

The gateway is a **process**, not a container, so the hub supervises it in its own task (`vct-hub/src/gateway_watchdog.rs`) rather than through the infra-container watchdog — whose service list is an allowlist where every name reaches a `compose up`. It probes `/health` on the resolved port (env pin → the daemon's port file → the launcher's last-started-port record → 11436) every 30 s, and on a miss spends one of **3 attempts per 10 minutes** on `python -m vco_lib.gateway_ensure ensure --json` — the same entry point the SessionStart hook calls, so the per-OS start sequence (systemd-user / launchd / Scheduled Task) exists once, in Python. The budget is tighter than the shipped systemd unit's own `StartLimitBurst`, because the heal path calls `reset-failed` and would otherwise clear it forever; when it is spent the hub stops, records the reason in launcher.db (`app_state` + an `audit_log` row) and the Services card renders it, since a detached hub's stderr reaches nobody. It leaves alone: a gateway that is not registered (the opt-in is the user's), one whose registration cannot RUN (reported, never restart-looped), a process its own pid guard reports alive (nothing this supervisor did not start is ever signalled), and a port answering with a foreign service. Opt out with `VCT_HUB_GATEWAY_WATCHDOG=0`; there is nothing to register — the supervisor ships inside the hub binary that `install.py --update` refreshes.

The Services card reads the registration from the same Python home and renders three states rather than two: **not registered** / **registered but unrunnable** (with the reason, the artefact path and the repair command) / **running**. That third state is what a machine sat in for eight hours on 2026-09-10 while the toggle said "registered".

---

## Hub API

The Hub is the launcher's local HTTP face — used by the headless `vct-cli` CLI, by ecosystem apps (Ecosystem App 1, Ecosystem App 2), and by other VCT processes that need to talk to the launcher without going through Tauri IPC. It runs on `127.0.0.1` only, gates every request on a Bearer token, and writes its bound port to `~/.vct/hub.port` so consumers don't have to guess.

### Local HTTP Server (port 7700)
`hub/server.rs` starts an Axum HTTP server on `127.0.0.1:7700` (or the hub process's `VCT_HUB_PORT`, else the `vct-hub-api` module's global `VCT_HUB_PORT` setting) as a background tokio task at launcher startup. Uses WAL mode for the SQLite connection so it coexists with the Tauri-side DB handle.

### Port Discovery (`~/.vct/hub.port`)
After binding, the hub writes the actual port to `~/.vct/hub.port`. Consumers (CLI, MCP servers, other apps) read this file to discover the hub — especially useful when the default 7700 is taken.

### Auth Token (`~/.vct/hub.token`)
On every startup the hub generates a fresh 32-byte CSPRNG token and writes it to `<vct_root_dir>/hub.token` (mode `0o600` on Unix). Every `/api/v1/*` request must carry `Authorization: Bearer <token>` — same-user processes that can read `hub.token` authenticate transparently; other-user processes get 401. The token is regenerated on every launcher start to bound the leak window. **v0.2.77:** the two per-project routes `GET /api/v1/projects/{id}/env` and `.../config` require a project-SCOPED token `hub.token.<project_id>` — the global `hub.token` is REFUSED (403) there by default (bundled resolvers prefer the scoped token; the hub lazy-mints one for a mid-session project; the v0.2.76–v0.2.77 one-release compat window that accepted the global `hub.token` here was removed in v0.2.97 together with its `VCT_HUB_LEGACY_GLOBAL_ENV` opt-in — the global token is refused unconditionally on these two routes, and a hub started with the variable still set logs one removal notice at startup). Every other route still accepts the global token. See `launcher/src-tauri/vct-hub/src/auth.rs` for the threat model.

### Port Retry
`try_bind` tries the base port and up to 5 increments before failing. Actual bound port is written to `hub.port` regardless of which offset was chosen.

### Hub API Routes
Four sub-routers nested under `/api/v1`, each in its own file under `launcher/src-tauri/vct-hub/src/`:
- `api.rs` — core operations: health, app catalog (register/deregister/heartbeat), cross-app messaging (send/poll/ack), data catalog (register/query). 10 routes.
- `modules_api.rs` — module catalog + installed list + install + project list + project env + project lookup by slug/path. 9 routes.
- `project_state_api.rs` — full per-project agent/skill/hook/permission/secret-ref/KG-binding/codegraph-binding registry. ~16 method+path combos.
- `cli_api.rs` — mirror of Tauri commands for headless `vct-cli` access (project CRUD, audit list, license, hooks toggle, telemetry consent, KG/codegraph search). 14 routes.

For the full route enumeration → see [Hub HTTP API — Routes](#hub-http-api--routes) below.

### CORS Wildcard
Hub server has `CorsLayer` with `allow_origin(Any)` — permissive at the CORS layer because the auth boundary is the Bearer token gate (see [Auth Token](#auth-token-vcthubtoken)), not the origin header.

### Hub Proxy Tauri Commands
`commands/hub_proxy.rs` exposes `hub_info`, `hub_list_apps`, `hub_poll_messages`, `hub_data_catalog` for the SvelteKit UI to talk to the same hub API its CLI consumers use, without re-implementing every endpoint as a Tauri command.

### Cross-app message passing (`hub_poll_messages`)
The hub maintains a per-app message queue so other VCT-ecosystem apps (Ecosystem App 1, Ecosystem App 2, future plugins) can drop notifications for the orchestrator. Polled via `hub_poll_messages` from the UI; consumed-or-dropped semantics, not a durable queue.

---

## Data Layer

One SQLite file (`~/.vct/launcher.db`) is the entire persistent state of the launcher. No server process, no network dependency. Schema evolution goes through numbered migrations; an in-memory variant is used for tests so no run touches the user's real database.

### SQLite Database (`~/.vct/launcher.db`)
All persistent launcher state lives in a single SQLite file. No server process, no network dependency.

### Migration System
`db/migrations.rs` runs numbered SQL migrations at startup. As of v0.2.49 the schema is at migration **032**, with major beats including: `001_initial.sql` (projects, module_installs, tier_cache, audit_log), `002_project_state.sql` (agents/skills/hooks/permissions/secrets/KG/codegraph bindings), `003_project_slug.sql` (slug column), `004_audit_actor.sql` (OS `$USER` actor column), `005_tier_cache_admin.sql` (extends tier CHECK to include `'admin'`), `010_project_mcp_servers.sql` (per-project MCP server registry), `011_kg_syncs.sql` + `012_kg_summaries.sql` (KG sync + summary state), `019_module_db_migrations.sql` (per-module DB migration registry), `024_license_keys.sql` (per-paid-module license keys), `025_rl_events.sql` (RL retrieval telemetry), `029_kg_collection_access_audit_columns.sql` + `031_force_upgrade_shared_kg_read_to_write.sql` (KG access matrix), `032_module_installs_kg_collections.sql` (per-module KG collection bindings). Each migration is idempotent and gated on schema version.

### In-Memory DB for Tests
`Db::open_in_memory()` provides an in-memory SQLite instance used by unit tests without touching the user's real database.

### KG Collection Access Matrix
`kg_collection_access` table: per-(project, collection) read/write/none access level. Governs which Weaviate collections a project is allowed to query.

### Code Graph Access Matrix
`codegraph_access` table: per-(grantor_project, grantee_project) read/none access. Default is no access (missing row = no access).

---

## KG Dashboard Commands (`commands/kg.rs`)

Ten Tauri commands proxy the user's local Weaviate so the SvelteKit `/kg` view can render an Obsidian-style graph, search nodes, and manage per-project collection access without bundling a Weaviate JS client. Access policy is enforced launcher-side via the `kg_collection_access` table — Weaviate itself stays unauthenticated (localhost-only).

### `kg_list_collections(project_id)`
Lists all Weaviate collections plus this project's access level (`read` / `write` / `none`) and node count. A collection appears if Weaviate has it AND the project has an access row OR it's the declared shared collection.

Node counts are **lazy-load** (v0.2.105): Weaviate loads a collection into RAM the first time anything queries it and (through 1.28) never unloads it, so a page render counts LIVE only the acting project's own collections (primary KG plus its `_Development` / `_Diagrams` siblings, resolved from launcher.db by `Db::own_kg_access_collections`), its granted collections and the shared root — everything else carries the last cached count from the `collection_count_cache` table (`node_count: null` = never counted, rendered "—" with the cached age when a count exists). A Weaviate answer that failed to produce a count (a GraphQL `errors` array, or a reply with no number in it) is "unknown": nothing is written to the cache for it, so a failed count can never surface as a fresh 0. The count policy, the live Aggregate fetch and the cache have one home: `vct_launcher_core::weaviate_counts` (used by the launcher commands and the hub's `/cli/kg|codegraph/collections` twins; the hub twins serve cached counts only, since they have no acting project).

### `refresh_collection_counts()`
The GUI's "Refresh counts" button (KG collections view and `/codegraph` page): live-counts EVERY class on the machine once and refills the count cache — which also loads every class into Weaviate's memory (the button's tooltip says so). This is the only count path besides the explicit legacy/orphan wizard that may Aggregate-count collections outside the acting project's scope. Cache entries are invalidated (row deleted → "—") whenever the launcher knows a collection changed: a successful KG sync, a finalized code-graph build, and the legacy/orphan cleanup deletes. The legacy/orphan wizard itself shows ONLY counts it measured live: a class whose live count failed is skipped, never served from the cache (`weaviate_counts::wizard_display_count`).

### `kg_set_collection_access(project_id, collection, access)`
Sets the per-(project, collection) access level. Writes a row to `kg_collection_access` and audits the change.

### `kg_set_collection_access_mode(owner_project_id, collection, mode, project_ids, changes)`
Writes `kg_collection_access` rows for one collection. `mode: changes` is what the "Access…" dialog of the `/kg` page sends: exactly the levels listed in `changes`, one per project whose box changed, and no other row. The dialog first reads the stored levels (`grants` in the `kg_list_collections` answer), and Save stays disabled until it has them. `shared` / `projects` / `private` / `none` set the owner's row and every other project's at once, skipping the rows that were changed by hand before; the project page's access section uses them.

### `kg_load_graph(project_id, collection, limit)`
Returns nodes + edges for the SigmaGraph viz: title, type, tags, typed_links resolved into edge records.

### `kg_search(project_id, collection, query, limit)`
Hybrid keyword + semantic search proxied to Weaviate, scoped to one collection. Used by the `/kg` search bar.

### `kg_get_node(project_id, collection, file_path)`
Fetches a single KG node's full content + metadata for the side-panel detail view.

### `kg_promote_to_shared(project_id, source_collection, node_id, shared_collection)`
Copies a node from a project-local collection to the shared collection so other projects can read it. Without `shared_collection` the target is the orchestrator root's shared collection (`Db::get_orchestrator_root_kg_collection`), an error when none is set. Audits the promotion.

### `kg_set_node_access(project_id, collection, file_path, access)`
Per-node access override (v1.1) — finer-grained than collection-level access.

### `kg_set_node_access_bulk(project_id, collection, entries)`
Batch version of `kg_set_node_access` for multi-select operations in the UI.

### `kg_ensure_node_access_schema(collection)`
Ensures the Weaviate collection has the `vct_access_*` properties needed for per-node access. Idempotent; safe to call on existing collections.

---

## Code Graph Commands (`commands/codegraph.rs`)

Six Tauri commands back the `/codegraph` view (graph viz + access matrix between projects).

### `codegraph_list_access(project_id)`
Lists which other projects can read this project's code graph (or none).

### `codegraph_grant_access(grantor_project, grantee_project, access)`
Sets the access level (`read` / `none`) between two projects. Audits the grant.

### Reading access and counts
`codegraph_list_projects` returns every project card with its per-class counts and the acting project's access level (read / none), and drives the `/codegraph` dashboard. Per-class counts follow the same lazy-load policy as the KG view (v0.2.105): only the acting project's own codegraph (`write`) and the ones it was granted `read` access to are counted live; other prefixes carry cached counts (`null` = never counted, "—" in the GUI), refreshed by the page's "Refresh counts" button. There is no per-call access-check command: cross-project code-graph reads are enforced by the weaviate-kg MCP through `VCT_CODE_GRAPH_ACCESS_LIST`, which the launcher projects from the `codegraph_access` table. The retired v0.2.100 commands `codegraph_check_access`, `codegraph_summary`, `codegraph_load_graph` (the in-launcher force-layout graph) and `codegraph_set_entity_access_bulk` (per-entity access was project-level by design, and nothing read the property it wrote) are gone.

---

## Coordination Commands (`commands/coordination.rs`)

Five Tauri commands manage the Coordination tab in the launcher (Supabase-backed team coordination, an optional module: the tab says "coming soon" until the module is present). The launcher writes config to `~/.vct/orchestrator.json` and tests connectivity; the actual coordination MCP runs separately and is not bundled in OSS.

### `coordination_get_config()`
Reads current Supabase URL + service-role key reference from launcher config.

### `coordination_set_config(config)`
Writes the config and audits the change. The service-role key reference points at a `vct-secrets` entry — the key value never enters the launcher DB.

### `coordination_test_connection(config)`
Runs a smoke probe against Supabase to confirm reachability before saving.

### `coordination_apply_schema()`
Idempotent SQL deploy of the `team_*` tables to the configured Supabase project (used by maintainers; gated to admin tier in the UI).

### `coordination_team_status(project_id)`
Returns online team members + recent activity for the Coordination tab.

---

## Telemetry Dashboard (`commands/telemetry_cmd.rs`)

Five Tauri commands back the `/telemetry` consent + dashboard view and the Preferences telemetry toggles, mirroring the Python telemetry primitives in `VCThelpers/telemetry/`.

### `telemetry_status()`
Returns `{consent, queue_size, last_upload_at, last_upload_error, master, master_error, environment_off}`. `master` is the telemetry master switch `VCT_TELEMETRY` — `{on, source, env_file}`, read from the orchestrator's `.env` by `python -m vco_lib.telemetry_switch status`; `null` with `master_error` when it could not be read. `environment_off` is `VCT_TELEMETRY` / `VIBECODED_TELEMETRY` when the last Stop hook found that variable turning telemetry off in the user's shell while the `.env` turns it on (`~/.vibecoded/telemetry_upload.status`; an explicit off anywhere wins, and the launcher cannot see a shell's environment), else `null` — the Telemetry page and Preferences then say "Telemetry is turned off by your shell environment".

### `telemetry_set_consent(flags)`
Grants or withdraws the per-category consent flags through their one writer, `python -m VCThelpers.telemetry consent set` (`services::vco_lib_bridge::telemetry_consent`), which keeps every other key of `~/.vibecoded/config.json`. A grant records its time (the uploader never sends an event queued before it); a withdrawal discards that category's queued events before the command returns. Returns the consent as written; audits the change with the discarded counts.

### `telemetry_set_master(on)`
Turns the master switch on or off — the `VCT_TELEMETRY` line of the orchestrator's `.env`, through its one writer (`python -m vco_lib.telemetry_switch set`). Returns the switch as resolved afterwards. Audits the change (`telemetry_master_set`).

### `telemetry_recent_events(limit)`
Returns the most recent N events from `~/.vibecoded/telemetry.db` for the audit-style table view.

### `telemetry_clear_queue()`
Empties the local queue without uploading. Audits the action.

---

## Installer Commands (`commands/installer.rs`)

Twenty-one commands wired in `lib.rs` cover the orchestrator-install surface used by the install screen and the GitHub-PAT keychain UI.

### Detection
- `detect_system()` — OS, Python version, container runtime, GPU.
- `detect_existing_services()` — probes Weaviate / local models / code-embed ports for shared-service reuse.
- `detect_existing_install_root()` — best-effort lookup of an existing orchestrator install root.
- `get_default_install_path()` — platform-appropriate default install directory.
- `get_local_repo_source()` — returns the path to the bundled OSS repo source if running in a launcher with embedded source.

### State / version
- `check_install_status(path)` — true/false: is an orchestrator installed at that path?
- `check_install_health(path)` — runs the lightweight health probe (containers up, schema seeded).
- `read_install_log()` — returns the parsed install log (`state/logs/install.jsonl`). The diagnostics panel that would render it is deferred by the owner to v0.2.102; no launcher screen calls it yet.
- `get_installed_version(path)` — reads version from installed `.env` or repo state.
- `check_for_updates(path)` — compares installed vs latest available.
- `inspect_orchestrator_at(path)` — full state probe of an existing install at a given path.
- `inspect_project_leftovers(path)` — checks for residual `.claude/` artefacts after uninstall.

### Install / update flow
- `preflight_install_safety_check(target)` — read-only report of what an install would overwrite, preserve and add. It does not itself refuse anything (the refusal is `install_orchestrator`'s `diff_install` conflict check); its preflight panel is deferred by the owner to v0.2.102.
- `install_orchestrator(config, window)` — runs the install, emits `installer://progress` events. It runs the same `diff_install` a preview would and, on an existing install, returns `InstallConflictError` to the 4-option conflict modal (the standalone `preview_install` command was retired in v0.2.100).
- `run_orchestrator_update(window, kind)` — THE orchestrator update (v0.2.100): one thirteen-phase pipeline for every kind (`PullFf`, `Merge`, `Rebase`, `Resume`, `ApplyOnly`, `ResetHard`) — git operation, `install.py --update`, version-guarded relaunch. It replaced `update_orchestrator` and the other per-surface update commands. The v0.2.99 file-copy update of a second orchestrator clone (the MenuBar "Update N orchestrator clones" button) was retired with no replacement command: a second install updates through its own launcher or `python install.py --update` in its own folder.

### GitHub PAT (OS keychain)
- `has_github_pat()` — boolean: is a PAT stored in the OS keychain under `vct.global.github`?
- `get_github_pat_preview()` — returns first 4 + last 4 chars (never the full token).
- `register_github_pat(token)` — writes to keychain. Audited (only the prefix).
- `clear_github_pat()` — removes the keychain entry. Audited.

---

## App Lifecycle Commands (`commands/lifecycle.rs`)

Six commands manage external app processes (Ecosystem App 1, Ecosystem App 2, future plugins) registered with the launcher's `AppManager`.

### `launch_app(app_id, command, args, working_dir)`
Spawn an external app as a child process, register it with `AppManager`, and stream stdout/stderr back to the UI via Tauri events.

### `kill_app(app_id)`
Terminate a registered app's process. SIGTERM with SIGKILL fallback.

### `get_app_status(app_id)`
Returns one app's `ServiceEntry` (pid, start time, last heartbeat).

### `get_all_app_statuses()`
Bulk read for the dashboard's running-services widget.

### `check_app_health(app_id, health_url)`
Probes a configured health endpoint. Returns `{ok, status_code, latency_ms}` or an error variant.

### `check_all_health()`
Iterates all registered apps' health URLs in parallel.

---

## Concurrency / Polling Commands (`commands/changes_cmd.rs`)

Two commands back the launcher's optimistic-concurrency primitive (P7 design): when two launcher windows or the CLI mutate state simultaneously, the UI polls a `change_log` table to know it needs to refresh.

### `poll_changes(since_seq)`
Returns all `change_log` rows with `seq > since_seq`. The UI polls this every few seconds; clients only re-fetch the affected entity types. See `launcher/docs/CHANGE_LOG_POLLING.md`.

### `current_change_seq()`
Returns the current high-water sequence number. The UI calls this once at load to seed its baseline.

---

## Hub HTTP API — Routes

The hub HTTP server (`hub/server.rs`, port 7700) nests four sub-routers under `/api/v1`. All routes bind to `127.0.0.1` only and require `Authorization: Bearer <token>` (token at `~/.vct/hub.token`) — except the two per-project `/env` + `/config` routes, which require the project-SCOPED `hub.token.<project_id>` and refuse the global token by default (see [Auth Token](#auth-token-vcthubtoken)). CORS is permissive because the auth gate is on the bearer token, not the origin (see also [CORS Wildcard](#cors-wildcard)). Routes by source module:

### Core operations (`hub/api.rs`)
- `GET /api/v1/health` — liveness probe; returns `{ok: true, version}`.
- `GET /api/v1/apps` — list registered VCT-ecosystem apps with last-heartbeat timestamps.
- `POST /api/v1/apps/register` — register a new app (Ecosystem App 1, Ecosystem App 2, custom). Body: `{app_id, name, version}`.
- `DELETE /api/v1/apps/{app_id}` — deregister an app.
- `POST /api/v1/apps/{app_id}/heartbeat` — keepalive ping; advances the app's `last_seen_at`.
- `POST /api/v1/messages` — drop a message into another app's inbox. Body: `{recipient, sender, payload}`.
- `GET /api/v1/messages/{recipient}` — poll an app's inbox; messages are consumed-or-dropped, not durable.
- `POST /api/v1/messages/{id}/ack` — acknowledge a message (clears it from the queue).
- `POST /api/v1/data/register` — register a discoverable dataset for the cross-app data catalog. Body includes path + schema hint.
- `GET /api/v1/data/catalog` — query the data catalog for datasets registered by other apps.

### Module API (`hub/modules_api.rs`)
- `GET /api/v1/modules/catalog` — full module catalog (mirror of `list_module_catalog`).
- `GET /api/v1/modules/installed` — installed modules across projects.
- `GET /api/v1/modules/{module_id}/status` — install state + version + enabled flag for one module.
- `POST /api/v1/modules/install` — install a module into a project. Body: `{module_id, project_id, settings}`.
- `GET /api/v1/projects` — list projects (mirror of `list_projects_v2`).
- `GET /api/v1/projects/{project_id}` — single project detail.
- `GET /api/v1/projects/{project_id}/env` — resolved per-project env (KG_COLLECTION, etc.) for shells / CI.
- `GET /api/v1/projects/by-slug/{slug}` — project lookup by URL slug.
- `GET /api/v1/projects/by-path` — project lookup by absolute filesystem path (used by the `tools/claude` wrapper to resolve the project context from `$PWD`).

### Per-project state (`hub/project_state_api.rs`)
- `GET /api/v1/projects/{project_id}/state` — full snapshot (agents/skills/hooks/permissions/secrets/bindings).
- `GET, POST /api/v1/projects/{project_id}/agents` — list / register agents.
- `PATCH, DELETE /api/v1/projects/{project_id}/agents/{agent_name}` — toggle / unregister.
- `GET, POST /api/v1/projects/{project_id}/skills` — list / register skills.
- `PATCH, DELETE /api/v1/projects/{project_id}/skills/{skill_name}` — toggle / unregister.
- `GET, POST /api/v1/projects/{project_id}/hooks` — list / register hooks.
- `PATCH, DELETE /api/v1/projects/{project_id}/hooks/{hook_id}` — toggle / unregister. The GET lists the raw mirror rows (one per registration, shape kept stable), while a PATCH toggle acts on the whole hook UNIT: a hook registered under two SessionStart matchers (the hub ensure-hook's `startup` and `resume|clear|compact` groups) parks and restores both, whichever row id is given. `vct-cli hooks list` shows the folded one-row-per-unit view.
- `GET, POST /api/v1/projects/{project_id}/permissions` — list / add permission entries.
- `DELETE /api/v1/projects/{project_id}/permissions/{perm_id}` — remove a permission.
- `GET, POST /api/v1/projects/{project_id}/secrets` — list secret refs / set a secret ref.
- `DELETE /api/v1/projects/{project_id}/secrets/{secret_key}` — clear a secret ref.
- `POST /api/v1/projects/{project_id}/kg-binding` — set the project's primary KG binding.
- `POST /api/v1/projects/{project_id}/codegraph-binding` — set the code graph binding.
- `POST /api/v1/projects/{project_id}/codegraph/extras/indexed` — record that an extra code-graph path (a folder from the Identity tab's **Add code folder** list) was re-indexed at a commit (`{path, commit, files_analyzed?, entities_indexed?, duration_ms?}`; 404 unknown path, 409 disabled path). Written by the Stop hook's automatic extra-path refresh so the hook never opens launcher.db.

### CLI-facing endpoints (`hub/cli_api.rs`)
Mirror of Tauri commands so the headless `vct-cli` can drive the launcher without IPC into the Tauri app. All actions audit with `via: "cli"` tagged in the detail JSON.
- `POST /api/v1/cli/projects` — create a project.
- `PATCH /api/v1/cli/projects/{id_or_slug}` — rename.
- `DELETE /api/v1/cli/projects/{id_or_slug}[?keep_collections=true&leave_unremovable=true&confirm=true]` — **Remove from VCO**, not a row delete: the hub runs `vct-launcher --remove-project <id> --yes` beside it (the launcher's own removal — VCO's files and settings entries leave the folder and, without `keep_collections`, the project's own collections are dropped; the folder and the user's files stay). Unless `keep_collections` is set (nothing is dropped), the request must carry `confirm=true` — the caller's proof it asked first (`vct-cli` sends it after the y/N answer or `--yes`); without it the hub answers 400 `confirm_required: true` and changes nothing, so a script holding the hub token cannot drop a project's collections by accident. The hub answers when the removal ends (bounded at 30 minutes), so `vct-cli` waits that long; a second DELETE of the same project while one runs answers 409 `busy: true`. 200 only with the launcher's report for that project; 409 `stopped: true` when it stopped on a value it could not remove (retry with `leave_unremovable`); 500 for any other failure; 502 when the launcher beside the hub is too old to know `--remove-project` or exited 0 without a report for that project; 503 when there is no launcher beside the hub (nothing is changed). The `project_delete` audit row is written after the outcome, with it. `vct-cli project delete` asks y/N in a terminal before it sends this (see `launcher/docs/CLI.md`).
- `GET /api/v1/cli/projects/{id_or_slug}/removal-preview[?keep_collections=true]` — what that DELETE would remove (files, settings files, collections), from the same dry-run rules; changes nothing.
- `GET /api/v1/cli/audit` — read audit log (mirrors `list_audit_events`).
- `GET /api/v1/cli/license` — current tier + cache status.
- `POST /api/v1/cli/license/activate` — activate a license key (writes to keychain).
- `POST /api/v1/cli/license/deactivate` — clear license.
- `GET /api/v1/cli/hooks/{project_id}` — list hooks for a project, one row per hook as the Hooks tab shows them: a hook registered under several matchers (the hub's session-start hook: `startup` and `resume|clear|compact`) is one row whose `unit_matchers` names the other registrations.
- `PATCH /api/v1/cli/hooks/{hook_id}/enabled` — toggle hook enabled (edits `.claude/settings.json`); on either id of such a hook it turns the whole hook off or on.
- `GET /api/v1/cli/telemetry` — the telemetry master switch (`VCT_TELEMETRY` in the orchestrator's `.env`): `{on, source, env_file}`.
- `POST /api/v1/cli/telemetry/consent` — turn the master switch on/off (`{"consent": bool}`), through `vco_lib.telemetry_switch`.
- `GET /api/v1/cli/kg/collections` — list KG collections + per-project access for CLI consumers.
- `POST /api/v1/cli/kg/search` — KG hybrid search (mirrors `kg_search` Tauri command).
- `GET /api/v1/cli/codegraph/collections` — list code-graph collections per project.
- `POST /api/v1/cli/codegraph/search` — code-graph search (mirrors `search_code_graph`).

---

## Audit Log

Every mutating Tauri command audits. The log is plain SQLite — append-only, no automatic pruning, no cryptographic signing — so it's straightforward to inspect with `sqlite3` and good enough for SOC2 / NDA review, but it isn't legal-grade non-repudiation.

### Mutation Logging
Every state-changing Tauri command calls `db.audit(operation, project_id, module_id, detail_json)`. Covers: project CRUD, module install/uninstall/enable/disable, secret set/clear, license activate/deactivate, MCP register/deregister, telemetry consent, per-project agent/skill/hook mutations.

### Audit Actor Column
`actor TEXT NOT NULL` records OS `$USER` for each event. Legacy rows before migration 004 carry `"system"` as the actor.

### Audit Log UI (`/audit`)
`/audit` route renders the `audit_log` table with server-side filtering: project, actor, time range (epoch ms), free-text substring on `operation` or `detail`. Capped at 10,000 rows server-side.

<details>
<summary>Details</summary>

Secret values are never written to `detail`. Only key names are recorded (e.g. `{"key_name": "OPENAI_API_KEY"}`). The log is append-only plain SQLite with no automatic pruning and no cryptographic signing. Suitable for SOC2 / NDA use cases; not for legal-grade non-repudiation. Direct access: `sqlite3 ~/.vct/launcher.db "SELECT * FROM audit_log ORDER BY created_at DESC LIMIT 50"`.

</details>

### CLI Audit Mirror
Hub `cli_api.rs` mirrors audit operations with `via: "cli"` tagged in detail JSON, so CLI-initiated actions appear in the same audit trail as GUI-initiated ones.

### Audit Log Read API (`list_audit_events`)
`commands/audit.rs` exposes `list_audit_events(filter)` for the `/audit` route — server-side filter pushdown by project, actor, time range, and free-text substring. Cap of 10,000 rows per call.

### UI-pattern Audit Tooling
`launcher/scripts/audit-ui-patterns.sh` runs an internal lint over the SvelteKit components (DialogRoot usage, Term.svelte coverage, button accessibility patterns). Maintainer-facing only; not called from runtime.

---

## Updates

### Update Badge
`UpdateBadge.svelte` signals when a new launcher version is available. Check triggered from the system tray "Check for updates" menu item.

### Changelog Modal
`ChangelogModal.svelte` presents release notes when an update is available or on manual "What's new" trigger.

### Updater Store
`stores/updater.ts` manages update state (available version, download progress, install). Backed by Tauri's built-in updater plugin.

### Self-Update via Git Pull
`commands/self_update.rs` provides an in-app self-update path independent of the Tauri updater plugin. Tray surfaces an "Update available" state when remote `HEAD` has new commits. Manual "Update now" runs `git pull --ff-only` (conflict-aware), rebuilds (Cargo OR npm based on which directories changed), and restarts the launcher.

- **Daily check cadence**: 24-hour timer with state persisted in `~/.vct/launcher-update-state.json` (last_check, last_remote_sha).
- **User-owned-paths protection**: a hard-coded never-overwrite manifest covers `.claude/CONTEXT_STATE.md`, `.claude/context/**`, `state/**`, etc. The pull validates these paths are untouched in the incoming commit; if they would change, the update fails closed with a clear message.
- **Rebuild gating**: diff between current and target SHA is inspected. If only `launcher/src-tauri/**` changed → cargo build. If only `launcher/src/**` changed → npm build. Both → both. Saves 2-5 minutes when the change is frontend-only.
- **Restart sequence**: writes `force_quit=true` to a transient state file, exec's the new binary, parent exits. The Quit confirmation dialog reads `force_quit` and skips the prompt.

UI surface: Preferences → Update options (`/preferences?section=update-options`, `lib/preferences/UpdateOptions.svelte`; the old `/preferences/updates` route redirects there) with a manual check button + last-check timestamp + pending-pull preview. Its Settings section carries two toggles that read back from the backend on load and toast + revert on a failed write: the **auto-check** toggle (`get/set_auto_check_enabled`) and an **auto-retry failed module installs** opt-out (`get/set_auto_retry_failed_installs_setting`). The auto-retry behavior — retrying a failed module install on the next orchestrator update — runs by default; the toggle lets the user opt out.

### Re-Run Onboarding from Preferences
`/preferences` includes a "Re-run onboarding" button that clears the `vct.onboarding_complete` localStorage flag and reloads. The 4-step wizard fires again; existing projects, settings, and secrets are unaffected. Useful after a hardware change (GPU added, RAM upgraded) when the user wants to re-run the infrastructure-detection step.

### `UpdateToast.svelte` — V52-AH-FE update-recovery toasts
`launcher/src/lib/components/UpdateToast.svelte` (v0.2.53 Track E) subscribes to two Tauri events fired once per boot by the `poll_update_lock_on_boot` probe in `launcher/src-tauri/src/lib.rs`:

- `vct-update-recovered` — the Windows stage-1 updater finished a binary swap and the current process is the freshly-relaunched binary; render a one-shot "Updated to v0.2.X" success toast.
- `vct-update-failed` — a lock file was found but is stale or malformed (the updater crashed mid-swap); render a diagnostic toast pointing at `update.log` with the rejection reason.

POSIX hosts no-op: the V52-AH backend probe is Windows-specific; the lock file is never written elsewhere. Browser mode (no Tauri runtime) also no-ops because `listen()` short-circuits. Payload shape mirrors `UpdateRecoveryReport { recovered, stale_or_invalid, lock_path, reason }`. The component renders nothing of its own — it calls `toast.success(...)` / `toast.error(...)` against the existing toast root mounted in `+layout.svelte`. Handler logic lives in `launcher/src/lib/update-toast-handlers.ts` for unit-testability.

---

## InstallHealthGate (v0.2.53 hardening)

`launcher/src/lib/components/InstallHealthGate.svelte` blocks the UI when the launcher is running from inside an orchestrator install root but the install never completed (no `.venv/`, no `state/`, no `.env` with `KG_COLLECTION`, or no `claude_mcp_servers/` directory — the latter counts as satisfied when it coexists with either the modern `.venv/` or the legacy `claude_mcp_servers/.venv/`). Backend probe is `check_install_health` in `installer.rs`; developer mode (no install root walked-up from `current_exe()`) returns `all_ok: true` so `cargo run` / `pnpm tauri dev` never trigger the modal.

### M-P0-8: refresh on focus + Re-check button
The gate now re-runs the backend probe whenever the launcher window regains focus AND exposes an explicit "Re-check" button. When the probe is triggered from focus or the manual button, a prior dismissal is IGNORED for an unhealthy install — the user explicitly came back to the launcher, so they want to know if the install is still broken. At mount-time (no `fromFocus`) a prior dismissal still suppresses the modal so the user is not re-prompted on every relaunch. Re-entry is guarded with a `rechecking` flag.

### M-P1-5: localStorage scoping by install root
Per-clone flags (`vct.onboarding_force`, `vct.show_changelog_after_update`, `vct.update.seen_version`) are scoped by `install_root` via `getInstallScopedFlag` / `setInstallScopedFlag` from `lib/stores/install-state-store`. Two clones of the orchestrator on the same machine no longer share them. Pre-v0.2.53 unscoped values are migrated transparently on first read.

The gate's own dismissal is no longer stored: its "Not now" lasts one launcher run (`lib/install-gate-decision.ts`), so `vct.install_check_dismissed` is retired and nothing reads it.

### M-P1-6: "Run installer now" button
Inline button on the gate spawns `first-install.{sh,command,bat}` in a terminal emulator. `launchError` is surfaced inline if no terminal is available (e.g. headless Linux). State: `launchingInstaller` flag disables the button during spawn; resets in `finally`.

---

## Graphical-launch PATH augmentation (M-P0-7 / L-P0-4)

`vct_launcher_core::services::runtime::augment_path_for_graphical_launch()` (`launcher/src-tauri/vct-launcher-core/src/services/runtime.rs:221`) prepends user-installed CLI tooling directories to `PATH` at launcher startup. Called from `launcher/src-tauri/src/lib.rs:639` BEFORE any subprocess spawn.

**Why**: `.app` double-click on macOS Finder, and `.desktop` activation on GNOME/KDE, both inherit a minimal LaunchServices / systemd-user PATH (`/usr/bin:/bin:/usr/sbin:/sbin`). Tooling installed via Homebrew, cargo, pipx, linuxbrew, snap, flatpak is missing, so every subsequent `python3`, `cargo`, `podman`, `git` spawn failed with "command not found" until the user re-launched from a terminal. Cross-OS triage finding `cross-os-triage-2026-06-10.md` §P0-7 confirms macOS + Linux are the same root cause.

**Candidates** — since v0.2.97 one table, `vco_lib/tool_search_dirs.toml`, shared with the Python side and also applied by the hub at startup; each entry is added only when `PATH` lacks it, per its `placement` (see [CONFIGURATION.md](../CONFIGURATION.md#where-vco-looks-for-the-runtime-v0297)):
- `prepend-when-missing` (the v0.2.53 list above, a login shell's order; first wins): macOS `/opt/homebrew/bin`, `/opt/homebrew/sbin`, `$HOME/.cargo/bin`, `$HOME/.local/bin`; Linux `$HOME/.local/bin`, `$HOME/.cargo/bin`, `/home/linuxbrew/.linuxbrew/bin`, `/snap/bin`, `/var/lib/flatpak/exports/bin`.
- `append` (the v0.2.97 container-runtime locations — reach only, never shadow): `~/bin`, `/usr/local/bin`, `/usr/bin`, and on macOS `/opt/podman/bin`, Docker Desktop, `~/.docker/bin`, MacPorts; on Windows (where Explorer-launched apps otherwise inherit the registry PATH) the Docker Desktop (machine-wide and per-user) / Podman installer directories.

Properties: idempotent (`HashSet` dedup), order-preserving (the inherited PATH stays contiguous and in its original order; an entry already on it is never moved), soft-fail (`HOME` unset → `$HOME`-relative candidates silently dropped), `~` expanded to a real path. Tests: the `augment_path_*` / `a_graphical_launch_still_prefers_homebrew_over_the_system_stub` / `tool_search_order_matches_the_shared_fixture` tests in `launcher/src-tauri/vct-launcher-core/src/services/runtime.rs`, and `tests/fixtures/tool_search_dirs_cases.json` (run by both languages).

---

## URL Routing

Each project has a stable URL slug; `/p/<slug>` is the entry point that remembers which sub-section the user last visited (KG, code graph, modules, etc.). Slug collisions get a numeric suffix; renamed projects don't redirect from old slugs (404 with a friendly message instead of silent rewriting).

### Per-project Slug URLs (`/p/<slug>`)
Every project has a stable URL slug generated at creation from its name (lowercase ASCII alphanumeric + dashes, collision-resolved with numeric suffix). `/p/<slug>` redirects to the last-visited section for that project. See `launcher/docs/MULTI_TENANT_URLS.md`.

### Last Section Memory
Per-project last-visited section tracked in `localStorage` as `vct.last_section.<id>`. Whitelisted sections: `/kg`, `/codegraph`, `/coordination`, `/audit`, `/project`, `/hub`, `/mcp`, `/telemetry`.

### Route Structure
Top-level SvelteKit routes: `/` (home), `/auth`, `/project`, `/project/[id]`, `/modules`, `/kg`, `/codegraph`, `/coordination`, `/hub`, `/mcp`, `/audit`, `/telemetry`, `/preferences`, `/glossary`, `/store`, `/admin/*`.

---

## UX Patterns

### DialogRoot — Native `<dialog>` Modal
All modals use `DialogRoot.svelte`, a wrapper around the native HTML `<dialog>` element opened via `showModal()`. Renders in the browser top layer (above Tauri's GTK title bar), with native `::backdrop`, native Escape-to-close, native focus trapping, and native accessibility tree treatment.

### Toast Notifications
`Toast.svelte` + `stores/toast.ts` — lightweight toast system (success, error, info). Used across the UI for async operation feedback.

### Glossary Tooltip (`Term.svelte`)
Wrap any jargon in `<Term key="...">` to get a hover tooltip with a short ELI5 definition from `lib/glossary.ts`. Links to `/glossary` for full detail.

### Sigma.js Knowledge Graph Visualization
`SigmaGraph.svelte` is a generic Obsidian-style force graph component used by both `/kg` and `/codegraph` views. Accepts normalized `VizNode[]` / `VizEdge[]` shapes. Supports click, context-menu, shift-click multi-select, and per-type color palettes.

### BrowserModeBanner
`BrowserModeBanner.svelte` detects non-Tauri browser context (dev mode via `npm run dev`) and renders a notice that Tauri APIs are unavailable.

---

## Project State Dashboard

### Per-project State Matrix
`/project/[id]` shows a tabbed view of the active project's Claude Code configuration, backed by the `project_*` tables from migration 002.

### Agents / Skills / Hooks / Permissions Tabs
`AgentsTab.svelte`, `SkillsTab.svelte`, `HooksTab.svelte`, `PermissionsTab.svelte` — each shows the respective project configuration with enable/disable toggles.

Every toggle edits what the harness actually reads, never just a DB row:

- **Agents / skills** — the `.md` file (or the whole skill directory) is moved between `.claude/agents/` and `.claude/agents.disabled/`, the globs Claude Code discovers them by (the v0.2.53 FS-disable contract).
- **Hooks** — the entry is added to or removed from `.claude/settings.json`'s `hooks` block, the file Claude Code's hook engine reads, through the single writer `python -m vco_lib.hooks_settings` (v0.2.91, decision #27). A disabled hook's entry is parked in `project_hooks.disabled_entry_json` so re-enabling restores it byte-for-byte; unregistering never deletes the hook script file. Before v0.2.91 these controls wrote only `project_hooks` rows, which nothing reads — the toggle was inert.

The Hooks tab shows event, matcher, command, timeout, source, and a three-way state: **Running** (declared in `settings.json`), **Disabled** (removed by VCO, entry parked, restorable), **Not in settings.json** (a stale mirror row — it does not run and there is nothing to restore). When `settings.json` is missing or unparseable the tab refuses to edit it, says so, and disables its controls rather than showing DB rows as if they were the truth.

### Knowledge and code graph section
A basic section of the project page (`BASIC_PROJECT_TABS` in `launcher/src/lib/project-tabs.ts`: Overview, Knowledge and code graph, Secrets, Settings), listed for every user: whether the project's memory works is not an advanced matter.

`KgCodegraphTab.svelte` renders it in two parts:

- **For everyone** (`ProjectMemoryStatus.svelte`, wording in `memory-status.ts`): the knowledge graph's state (synced / syncing / failed / never synced), the notes stored in the project's primary collection and when the last sync finished; the code graph's state, the files and the functions and classes indexed, and when the last build finished; and the two actions **Re-sync KG** and **Re-build code graph**. The actions are the project page's own (`retry_kg_sync`, `rebuild_code_graph`), the same ones as the header buttons; running progress is drawn by the banners at the top of the page. A number that was never counted shows as "—", and a status the launcher could not read is not shown as "never run".
- **With Advanced settings on**: the KG collection bindings (role, collection, Weaviate URL, remove), the duplicate scan, the code graph's collection prefix, embedding model, on/off switch and `.claude/` indexing, the last-analyzed commit, **Re-analyze code graph**, a link to the machine-global retrieval floors (Preferences > Retrieval tuning) and the snapshot counts. The switch only hides these controls; nothing is removed.

### Project State Snapshot
`get_project_state_snapshot` returns a complete snapshot of all project state tables in one call for the dashboard initial load.

### Per-project Registry Commands (`commands/project_state_cmd.rs`)
Twenty-one Tauri commands mutate or read the per-project Claude Code registry. Each maps to a row in one of the migration-002 tables. Every mutating command writes an audit_log row.

#### Listing commands (read-only)
- `list_project_agents(project_id)` — all agents registered for a project with `enabled` flag.
- `list_project_skills(project_id)` — all skills registered for a project.
- The hooks the launcher has MIRRORED are not exposed raw (rendering enable/disable state from the mirror was the v0.2.91 placebo); the `list_project_hooks` command was retired in v0.2.100 in favour of `list_project_hooks_effective` below.
- `list_project_hooks_effective(project_id)` (`commands/project_hooks_settings.rs`) — reads `.claude/settings.json` and joins the mirror rows only for metadata. Returns each hook's state (`active` / `disabled` / `orphan`), the settings.json path, and an honest `settings_readable` + `error_code` when the file cannot be parsed.
- `list_project_permissions(project_id)` — entries from `permissions.allow` / `permissions.ask` / `permissions.deny`.
- `list_project_secret_refs(project_id)` — secret references with `is_set` presence flag.
- `get_project_state_snapshot(project_id)` — single-call full snapshot of all six tables for the dashboard initial load.

#### Agent / skill / hook mutations
- `register_project_agent(project_id, name, source)` / `set_project_agent_enabled(agent_id, enabled)` / `unregister_project_agent(agent_id)`.
- `register_project_skill(project_id, name, source)` / `set_project_skill_enabled(skill_id, enabled)` / `unregister_project_skill(skill_id)`.
- `register_project_hook(project_id, req)` / `set_project_hook_enabled(project_id, event, matcher, command, enabled)` / `unregister_project_hook(project_id, event, matcher, command)` — these live in `commands/project_hooks_settings.rs` (not `project_state_cmd.rs`) and edit `.claude/settings.json`. Identity is the natural key `(event, matcher, command)`, not a row id, because a hook can exist in `settings.json` with no mirror row at all. `register` optionally seeds the hook script when the command points at one that does not exist, never overwriting an existing file.

#### Permissions / secrets / bindings
- `add_project_permission(project_id, kind, pattern)` / `delete_project_permission(perm_id)`.
- `set_project_secret_ref(project_id, key_name, resolution)` / `delete_project_secret_ref(ref_id)`.
- `set_project_kg_binding(project_id, collection, ...)`.
- `set_project_codegraph_binding(project_id, collection_prefix, embedding_model, last_sha, enabled)`.

### change_log Polling for Concurrency Invalidation
`commands/changes_cmd.rs` exposes `poll_changes(since_seq)` and `current_change_seq()`. The launcher writes a row to a `change_log` table whenever any project, module, or registry entry is mutated; the UI polls for changes every few seconds so two concurrent launcher windows (or the CLI mutating in parallel) stay in sync without page reload. Lightweight optimistic-concurrency primitive. See `launcher/docs/CHANGE_LOG_POLLING.md` (P7 design).

---

## System Tray

### Tray Menu
`tray.rs` builds a tray icon with: Open Launcher, Activity (live counts; opens the activity panel), Running services count (live label), Recent Projects sub-menu (top 5 by `updated_at`), Check for updates, About, Quit.

### Tray Click Policy
**Left click opens the activity panel, right click opens the menu** (owner decision 2026-12-22; from v0.2.91 until then the left click restored the main window). Only the `Left` + `Up` pair acts — `Down` is the other half of the same physical click, and `Right` / `Middle` never act. The launcher window is one step further: the panel's **Open Launcher** button, or the menu item of the same name.

Before v0.2.91 the handler matched `TrayIconEvent::Click { .. }`, i.e. *every* button in *both* states, while the builder also had `show_menu_on_left_click` enabled — so one physical left click both opened the menu and restored the window, and a right click restored it too. One constant (`TRAY_MENU_ON_LEFT_CLICK`) now feeds both the builder flag and the extracted decision fn `tray_click_action(button, state, menu_on_left)`, so the two cannot drift; the decision is unit-tested as a matrix rather than exercised through Tauri.

### Tray Activity (icon dot, tooltip, panel)
The tray icon reports what the launcher is doing: a dot at its bottom-right (red = a failure not looked at yet, blue = work running or queued, amber = an orchestrator update is waiting), a one-line tooltip (`VCT: 1 running, 3 queued - Code graph MyProject 1,120/3,310`), and a small frameless panel listing Running / Queued / Recent (last hour). All three read the activity registry (`vct_launcher_core::activity`), the one place long-running operations report into. How to wire an operation: [`launcher/docs/ACTIVITY.md`](../../launcher/docs/ACTIVITY.md).

### Live Service Status Pill
The "Running services" line is refreshed by one background loop (one read of the service rows and one set of long-lived HTTP clients per pass): every 5 s on Linux, where the desktop does not report the pointer reaching the icon; every 30 s on Windows and macOS, plus at once when the pointer reaches the icon, so the menu opens with a fresh status. It is updated in-place (`MenuItem::set_text` rather than full menu rebuild — avoids flicker and OS-level menu re-grab). States: `Services: N/M running`, `No services running`, `managed externally`. The probe reads the endpoints from the `service_endpoints` rows (same resolution as install.py); foreign services on those endpoints are counted as "running" for the headline count, with the externally-managed case surfaced when a service's row is `adopted_*`.

### Hidden idle launcher self-relaunch on a stale binary (v0.2.102)
A standalone background loop (its own task, deliberately not tied to the system tray so it keeps running when the tray failed to build — e.g. a session with no StatusNotifier host) runs a periodic check (default every 10 minutes, `VCT_LAUNCHER_STALE_IDLE_CHECK_SECS` to tune): when a `launcher_binary_stale` deferral record exists AND this process was started `--start-hidden` AND no launcher window is visible AND no update pipeline/apply is running (the update-gate lockfile) AND no modal-pending file exists (an unconsumed update-handoff outcome), the launcher relaunches itself into the dist binary through the restart modal's own guarded path (`commands/restart.rs`), passing `--start-hidden` so a tray-only launcher never flashes a window. This is what heals the tray-only launcher the session-start hook starts with `--start-hidden`, which previously kept running yesterday's binary until reboot because the `binary_stale` restart modal is only ever seen when a window opens; the hook itself never kills GUI processes. Any guard failing leaves the running launcher alone (a visible-mode launcher the user merely hid to the tray keeps the modal path), and the `launcher_binary_stale` record itself clears through its existing boot probe once the relaunched process sees a fresh binary. Two race hardenings: the guards are RE-VALIDATED immediately before the process exit (a window that opened while the child was spawning aborts the exit — the spawned child then gives up its bounded wait and exits cleanly), and every relaunch child (modal Continue and idle tick alike) is started with `--vct-relaunch-parent=<pid>`, under which it waits — bounded, `VCT_LAUNCHER_RELAUNCH_LOCK_WAIT_SECS` (default 30 s) — for the exiting parent to release the single-instance lock instead of handing its argv to a process about to exit. A normal second launch keeps the immediate hand-off.

### Window-button semantics (changed in v0.2.91)
**The X / Cmd+W button reduces the launcher to the tray by default** — it no longer prompts. This is a user-visible behavior change (user decision #2): the `tray_close_to_tray` preference had shipped with default `true` and a Preferences label saying exactly that for months, while nothing consumed the value, so the label was false. Wiring the pref honors the shipped default rather than inventing a new one. Real exit is **tray → Quit**. A one-time native notice fires the first time the window hides this way, so the default is discoverable rather than surprising.

Two events are interpreted, and the decision is the pure `quit_dialog::window_event_action` (unit-tested matrix) — the `on_window_event` closure only acts on its verdict:

| Event | Preference | Action |
|---|---|---|
| `CloseRequested` (X / Cmd+W) | `tray_close_to_tray` ON (shipped default) | hide to tray |
| `CloseRequested` | `tray_close_to_tray` OFF | 3-button quit dialog |
| `Resized` where `is_minimized()` | `tray_minimize_to_tray` ON | hide to tray, then `unminimize()` so the next restore is a normal window |
| `Resized` where `is_minimized()` | `tray_minimize_to_tray` OFF (shipped default) | normal taskbar minimize |

Tauri 2 has no `WindowEvent::Minimized`, which is why a minimize is observed as a `Resized` whose window reports `is_minimized()`.

### 3-Button Quit Confirmation
Tray → Quit (and window-close when `tray_close_to_tray` is OFF) prompts with three options:

- **Quit and stop services** — full shutdown cascade. The services VCO manages (`vco_managed` rows) are stopped, never removed: the hub's watchdog is paused for each first, then each container is stopped (`stop --time`) **by the name its `service_endpoints` row records** and verified stopped; anything not verified is reported as `services_stop_incomplete` with a non-destructive command. Adopted services (rows you pointed at someone else's container or endpoint) keep running. The container's labels are not consulted here — the row's name is the target — so a row whose recorded name now belongs to another compose project's container stops that container too.
- **Reduce to tray** — minimize-to-background convenience (services keep running)
- **Cancel** — keep window open

Backed by `quit_dialog.rs` and `tauri-plugin-dialog` (native dialog on each OS). Programmatic quits — the self-update relaunch sequence among them — latch a `force_quit` flag that `window_event_action` honors ahead of every preference, so a programmatic quit can never be converted into a hide and the update apply never double-prompts.

### Tray / window preference storage
`tray_close_to_tray`, `tray_minimize_to_tray` and `tray_start_minimized` are launcher-**global** and live in the `app_state` table (`launcher.tray_*` keys). Until v0.2.91 they were persisted as per-project rows via `set_setting_v2` — a window-level setting that silently differed per selected project, and that nothing read. Adoption of the legacy per-project value is lossless and happens once. A dedicated command writes them and refreshes the running window handler's cache, so a toggle takes effect immediately instead of on next launch.

v0.2.95 removed `StateFlags::VISIBLE` from `tauri-plugin-window-state`'s flag set, which changes how those preferences behave in two ways worth knowing. That plugin ends its restore with `show()` **and** `set_focus()` whenever VISIBLE is set — so `tray_start_minimized` could previously only hide a window the plugin had just put in front of the user, and every ordinary launch grabbed focus on its own account. It also persisted the last visibility, so quitting from the tray while hidden made the next launch open no window at all. Window visibility now has one home — the window configuration, as amended by `--start-hidden` — while size, position, maximized, decorations and fullscreen still restore.

`tests/test_v0291_pref_keys_have_consumers.py` asserts that every key rendered on the Preferences page names a Rust symbol that actually reads it — a toggle persisting a value nobody consumes is a shipped lie, and the invariant is what stops the next one being added. Three zero-consumer keys were removed from the page under the same wire-or-delete ruling: `auto_update_enabled` (the real toggle is one click away on Preferences → Updates, and this copy could visibly contradict it), `logging_level` (no logging subsystem ever read it), and `default_embedding_mode` (superseded by the "Default embedding models" pickers further down the same page).

### Bundled Tauri Plugins
`tauri_plugin_opener` (open URLs and file paths in the OS default app) and `tauri_plugin_dialog` (native open/save dialogs) are bundled. Registered in `lib.rs` `Builder::default().plugin(...)`.

---

## Headless CLI (`vct-cli`)

The launcher CLI binary is named `vct-cli`, after its crate. It was `vco` until v0.2.96 — the name of the orchestrator's Python CLI (`vco doctor`, `vco project move`, …), so whichever of the two came first on `PATH` hid the other — and `vct` before v0.1.0, which is the bash secrets tool. `tests/test_v0297_cli_program_names.py` fails if two shipped programs share a command name, or if shipped text runs a verb through the wrong program. Full reference: [`launcher/docs/CLI.md`](../../launcher/docs/CLI.md).

### Build & Install
`launcher/tools/vct-cli/install.sh` runs `cargo build --release` and copies the binary to `~/.local/bin/vct-cli`. It first removes a `~/.local/bin/vco` (or pre-v0.1.0 `~/.local/bin/vct`) that an earlier run installed, but only when that file identifies itself as this CLI (`--version` + `-h`); a Python `vco`, a secrets `vct` or an unknown file is left alone, and an old copy elsewhere on `PATH` is reported with the command to remove it. Built independently from the Tauri app.

### Hub Port Discovery Order
CLI resolves the hub port: `--port <N>` flag → `VCT_HUB_PORT` env → `~/.vct/hub.port` file → 7700 default.

### JSON Output
Every `vct-cli` command outputs JSON for machine consumption. Pipe through `jq` for human-readable formatting.

### `vct-cli project` Commands
`list`, `show <id_or_slug>`, `create --name <name> --path <dir> [--host base|mao]`, `rename <id_or_slug> <new_name>`, `delete <id_or_slug>`.

### `vct-cli module` Commands
`list` (full catalog), `installed <project_id_or_slug>`.

### `vct-cli audit list`
`--project <id|slug>`, `--since <epoch_ms>`, `--limit <N>`. Suitable for CI audit-pull jobs.

### `vct-cli license` Commands
`status` (reads tier cache), `activate <key>` (persists to keychain + audits), `deactivate`.

### `vct-cli hooks` Commands
`list <project_id_or_slug>`, `enable <hook_id> --project <id|slug>`, `disable <hook_id> --project <id|slug>` (`--project` is required: the toggle edits that project's `.claude/settings.json`).

### `vct-cli hub` Commands
`health` (ping hub), `url` (print hub URL).

### `vct-cli kg` / `vct-cli codegraph` Commands
`kg collections`, `kg search <query> --project <id|slug> [--collections c1,c2] [--limit N]`. Same shape for `codegraph`, plus `--scope all|code|interaction`. Wired through the hub at `/cli/kg/{collections,search}` and `/cli/codegraph/{collections,search}` with strict auto-detection of orchestrator-shaped Weaviate collections (must have `title` text + `node_type` text + `tags` text[] + `typed_links` object[]).

### CLI Limitations
Module install/uninstall requires the GUI (installer engine uses Tauri app handle). License activation persists the key but remote re-validation happens on next GUI refresh.

---

## Auth & Supabase

### Supabase Auth Integration
`lib/supabase.ts` initializes the Supabase client for email/password auth. Session persists across restarts. Auth store in `stores/auth.ts`.

### Auth Guard
`routes/+layout.ts` / `routes/+layout.svelte` guards the app behind authentication, redirecting unauthenticated users to `/auth`.

### Profiles Table + RLS
`20260418020000_profiles_schema.sql` creates the `profiles` table with RLS policies. Auto-create profile trigger fires on signup. → See [06-license-and-commercial.md](06-license-and-commercial.md#supabase-schema--rls) for RLS details.

### Store Route (`/store`)
`routes/store/+page.svelte` shows purchasable modules/apps. "Get" button opens the Lemon Squeezy checkout with the user's email pre-filled.

---

## Build & Distribution

### Cross-platform Bundles
`npm run tauri build` produces: `.msi` + `.exe` (Windows NSIS), `.deb` + `.AppImage` (Linux), `.dmg` + `.app` (macOS). Output in `src-tauri/target/release/bundle/`.

### Dev Mode (`npm run tauri dev`)
Single command starts the Vite dev server (port 1420, hot reload) + Rust/Tauri native window. First compile ~2-5 min; subsequent runs are fast.

### Frontend-only Dev (`npm run dev`)
Opens SvelteKit in the browser at `http://localhost:1420`. Tauri APIs unavailable; `BrowserModeBanner` renders a notice.
