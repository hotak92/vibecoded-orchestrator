# MCP Servers & Infrastructure Scripts

Two MCP servers are registered with VCO by default (v0.2.101):

- `weaviate-kg` — semantic + graph search over the knowledge graph, project docs, and code graph (Python, `claude_mcp_servers/weaviate_mcp/server.py`). **Enabled per project by default.**
- `playwright` — browser automation via `npx -y @playwright/mcp@<pin> --browser chromium` (pin: `vco_lib/bundled_mcp_versions.toml` `[npx.playwright_mcp]`). **Enabled** by default; opt out with `VCT_SKIP_PLAYWRIGHT=1`.

The `search` (paper-search) MCP was **deleted** in v0.2.101, and the `mermaid` / `excalidraw` diagram wrapper MCPs were **deleted entirely** in v0.2.102 together with the diagrams integration (the wrappers, the vendored excalidraw fork, the diagram indexer and the launcher's Diagrams tab are all gone). A leftover `search` or wrapper entry is **removed automatically by the ordinary install/update** (`[deprecated.search]`, `[deprecated.mermaid]` and `[deprecated.excalidraw]` all carry `auto_scrub = true` in `vco_lib/mcp_scan_rules.toml`), with one notice line and no consent prompt — the module it pointed at no longer exists, so a leftover entry would fail to spawn on every session. The scrub is shape-gated: a third-party same-name MCP the user installed themselves is left alone. The `mcp__mermaid__*` / `mcp__excalidraw__*` permission-allow patterns are dropped from existing projects' `.claude/settings.json` at the next bundle update.

Authoritative writer for the Python MCPs: `launcher/src-tauri/src/mcp_registration.rs::build_default_mcp_entries`. Pure-Python fallback for installs that bypass the launcher: `vco_lib/install_mcp.py::_build_python_mcp_entries`. Playwright is invoked separately via `_install_playwright_browsers` so users without npx still get the Python MCP.

### Per-project MCP enable/disable (v0.2.101)

`~/.claude.json mcpServers` is USER-scope — every entry spawns in every project's session. The documented per-project opt-out is `~/.claude.json → projects[<absolute project path>].disabledMcpServers`, and that is the ONLY channel Claude Code honours for a user-scope server. (The settings-file keys `disabledMcpjsonServers` / `enabledMcpjsonServers` govern only servers defined in the project's own `.mcp.json`, and are ignored in an untrusted folder — they are NOT the channel.) The launcher's project Permissions tab toggle writes it from the registration module (`mcp_registration.rs::set_project_disabled_mcps`, under the same lock/atomic-write discipline as `register_mcp`), recomputing the project's full disabled set from launcher.db on every flip so a re-enable never leaves a stale opt-out.

The Python MCPs run from the orchestrator install's shared venv — canonical `<install>/.venv`, with the legacy `claude_mcp_servers/.venv` accepted as a fallback (`mcp_registration.rs::resolve_venv_python`). The MCP servers of optional modules are not part of the default install — see `mcp_registration.rs:16` for the rationale.

### Per-project MCP rows and the convergence pass (v0.2.91)

`project_mcp_servers` in `launcher.db` is the per-project catalog behind the launcher's MCP surfaces. Two things keep it current:

- `populate_project_state_from_filesystem` stays a **pure disk mirror** of `.claude/settings.json::mcpServers` + `.mcp.json`. It does not know the default set — and must not, or it would re-mirror a stale legacy `settings.json` back in.
- The **convergence engine** (`launcher/src-tauri/src/commands/convergence.rs`) owns catalog alignment. It runs once per launcher boot (all projects) and again after each per-project bundle update (that project only — the other moment the shipped default set can move under a project). It seeds any missing entry from `[entries].default_names` (fresh inserts honouring `[bundled].default_disabled`), and retires rows whose MCP left the default set (`[deprecated.*]` in `vco_lib/mcp_scan_rules.toml`) by disabling them and stamping a "retired in vX.Y.Z: reason" badge into the row's `config_json`. It **never deletes** a row: actual removal stays behind install.py's consent-gated `--remove-deprecated-mcps`.

Two invariants bound every write: **provenance wins** (a `is_user_added = 1` / `source = "user"` row is never touched, and an explicit disable is never reverted — seeding is insert-if-absent, so existing rows are not even re-stamped), and **positive evidence only** (if a project's rows cannot be READ, the pass does nothing for that project — a failed read is not evidence of an empty catalog). The pass is idempotent, soft-fail, and writes audit rows; when it cannot finish it emits the registered `convergence_pending` deferral and clears it on the next clean pass.

This replaces the migration-010 follow-up backfill that ran at boot from 2026-05-10 to v0.2.90 and converged nothing: it was gated to projects with zero rows (so stale rows were unreachable) and its only action was to re-run the disk mirror (which inserts nothing once bundled MCPs live in the global `~/.claude.json`). `project_mcp_servers` is the engine's first write-enabled tenant; the other declared tenants (`project_backfill`, `codegraph_bindings`, `module_settings`) are report-only this cycle and keep their own reconcilers until v0.2.92.

**Deliberately NOT MCPs**: the local model server runs as infrastructure only (Weaviate text embeddings + code-embedding CPU fallback) — there is no local-model MCP; Claude's native reasoning, `Read` tool, and built-in vision serve chat, document-reading, and image use cases at higher quality. Web / academic retrieval is covered by Claude's built-in WebSearch / WebFetch, and no local search proxy runs in the default container stack.

For agents, skills, and hooks built on top of these MCPs → see [03-agents-skills-hooks.md](03-agents-skills-hooks.md). For the knowledge graph and code graph data layer → see [04-knowledge-and-code-graph.md](04-knowledge-and-code-graph.md).

---

## MCP: Weaviate-KG (`claude_mcp_servers/weaviate_mcp/server.py`)

Five MCP tools for semantic search over the knowledge graph, project docs, and code graph. Collections are resolved from env vars at call time, so agents never hard-code collection names and the same agent template works across projects.

### `hybrid_search`
Default search tool. Combines vector + BM25 search across project KG, shared KG, and development docs in one call.

<details>
<summary>Details</summary>

Params: `query` (natural language), `limit` (default 5), `node_type` (filter: project/concept/tool/model/hardware/research), `tags` (list filter), `days` (recency filter), `detail` (`"auto"` default | `"titles"` | `"summary"` | `"single_chunk"` | `"three_chunks"` | `"full"`).

The `detail` param controls token cost. `"auto"` picks a verbosity tier per result from its relevance score (higher-scoring results render richer detail — summary → single chunk → three chunks → full node); the explicit values apply one tier uniformly to every result. Summaries are pre-generated and stored in `knowledge/.node_formats.json`, so summary-tier renders are fast and cheap.

Collections searched: `KG_COLLECTION` + `SHARED_KG_COLLECTION` + `DEVELOPMENT_COLLECTION` (all resolved from env, set per-project in `.claude/settings.json` `env` — the canonical channel; `.vscode/settings.json` `claude-code.env` does not propagate to MCP subprocesses on Linux and is not used). Results are deduplicated across collections. RL reranking applies transparently when `RL_SERVER_URL` is reachable (no licence needed since v0.2.106 — see "RL Reranking" below).

</details>

### `semantic_graph_search`
GraphRAG-style search: finds concept matches and walks typed WikiLinks out to related nodes.

<details>
<summary>Details</summary>

Params: `query`, `limit` (default 5), `depth` (default 2, max 3). Returns `primary_results` + `connected_nodes` with relationship types (`uses`, `implements`, `extends`, `buildsOn`, `relatedTo`). Use when you want to understand the neighborhood of a concept, not just find it.

RL reranking applies to primary results (over-fetches by `_RL_OVERFETCH = 2` multiplier before passing to RL server). Falls through cleanly when RL server is absent.

</details>

### `store_knowledge_node`
Upserts a KG `.md` file on disk and syncs to Weaviate. Skips write if content hash matches existing.

<details>
<summary>Details</summary>

Params: `title`, `content`, `node_type`, `tags`, `file_path` (relative or absolute), `scope` (`"project"` default | `"shared"`), and optional temporal metadata (`valid_from`, `valid_until`, `status`).

File path resolution priority: (1) absolute path → written directly; (2) relative + `KG_BASE_DIR` set → `KG_BASE_DIR/file_path`; (3) relative fallback → inferred project root. Always check `file_written: true` and `absolute_path` in the response. Preferred workflow is writing `.md` directly and letting the `post-file-edit.sh` hook sync to Weaviate; this tool is for agents that cannot write files.

A `warning` field appears — on success and on failure alike — when the call came from a folder that VCO never installed into (no `VCT_PROJECT_ID` and no `.claude/.vco-manifest.json`). The MCPs are registered globally and stay callable from any folder, so such a write is allowed rather than refused; the warning names the collection it landed in and points at the launcher's Adopt flow (Projects → Add project → Adopt this folder), which creates the manifest and syncs the folder's existing `knowledge/**/*.md` during setup. Surface it to the user — it is the only signal that arrives before a later read comes back empty. It is logged once per session; the JSON field rides every call.

</details>

### `search_code_graph`
Semantic search over code entities (functions, classes, modules, APIs, cross-service interactions, and the sections of `.tweakers` / `.ini` / `.json` config files) by describing what they do in natural language.

<details>
<summary>Details</summary>

Params: `query`, `scope` (`"all"` | `"code"` | `"interaction"` | `"config"` — config files, sections and their code links only; `"all"` leaves the config link rows out), `limit` (default 8), `expand_hops` (0/1/2 — follow call/interaction edges from seed nodes), `layer` (architectural layer filter: API/Service/Data/UI/Utility), `project` (override workspace default).

Uses CodeSage-Large-v2 embeddings (2048-dim) via the code embedding service (port 11440 by default). Falls back to the local model server's jina-v2-base-code when `CODE_EMBED_BACKEND=ollama`. Top 4 results get full details (body + signature); the rest are compact refs. `expand_hops=1` follows outgoing call edges from seeds.

Collections searched: `CodeFunction`, `CodeClass`, `CodeModule`, `CodeAPI`, `CodeInteraction` — all prefixed with the project name (`CODE_GRAPH_PROJECT`).

`project` (this tool and `query_code_structure`, and `--project` of `code-graph-query`) can only name this project or one that granted it read access in the launcher (that project's page → **Cross-project access**); any other name is refused (`error_class: CodeGraphNotGranted`). Left out, a search covers this project and all granted ones, and a structure query this project alone; `""` means this project and all granted ones for both. The rule is in `vco_lib/codegraph_access.py`.

</details>

### `query_code_structure`
Precise structural queries on the code graph by known entity name. Returns exact relationships, not fuzzy matches.

<details>
<summary>Details</summary>

Params: `query_type`, `target`, `project`.

Supported query types:
- `dependencies` — what a module imports
- `imports` — who imports a given module (reverse)
- `callers` — what functions call a given function. The list is scoped to the callee's own source root: when the project's graph also holds an extra code folder's rows, only callers that share the callee's `project_source` are listed (two spellings of the same root — a symlinked root, a different Windows drive-letter case — count as one; rows written before source stamps existed are never hidden by the rule), and a caller in the callee's own class/module (or one confirmed by its resolved `calls` edge) is listed before a bare-name-only match. The answer keeps its usual 50-row cap; the wider background scan that displacement sometimes needs is paid only when the graph really holds another root's rows.
- `methods` — methods belonging to a class
- `extends` — inheritance chain for a class
- `interactions` — cross-service HTTP/gRPC calls from a module
- `path` — BFS shortest call path between two functions (`"source.func->dest.func"`, depth limit 6)
- `composes` / `composed_by` — composition relationships
- `type_users` — functions using a given type in annotations
- `config_users` — the code that reads a config key, `section/key`, section, config file or endpoint (`ini:GENERAL/ggv_file`), with the VALUE (plus default and description) next to each code site
- `config_of` — the config values a function or module reads

`config_users` / `config_of` share one implementation with `code-graph-query structure` (`vco_lib/codegraph_config_query.py`), and pair each code site only with values from its own source root (the project or one extra code folder).

Use `search_code_graph` first to discover entity names, then `query_code_structure` to navigate their exact relationships.

</details>

### RL Reranking (ambient; default follows the bundled weights)
When RL scoring is on for the project (the user's choice; with none, on only when a trained model is bundled for the active embedding profile — none ships yet, so off by default today) and `RL_SERVER_URL` is reachable, KG search results pass through a reinforcement-learning reranker before being returned. The reranker learns from the project's own citations and reorders its results only while the project's model beats plain cosine ordering on the project's own record of queries scored before the model trained on them (judged on anytime-valid evidence with a 10% total error budget however many checks are made, counting for the cited node only citations of nodes plain cosine ranks in its own top 10); otherwise, and when the reranker is not reachable, results stay in plain order — no error, no warning. The RL server is part of this repository since v0.2.106 (`claude_mcp_servers/rl_reranker`): the launcher builds its container image locally when you install the "RL Reranker" module. No licence is needed. Details: [Knowledge & Code Graph → Per-project online learning](04-knowledge-and-code-graph.md#per-project-online-learning-opt-in-v02106).

### v0.2.53: case-rebind for the dev-collection suffix swap (NEW-2)

When the hub derives `DEVELOPMENT_COLLECTION` (resp. `SHARED_KG_COLLECTION`, `DIAGRAMS_COLLECTION`) from the primary KG via suffix-swap (`_KnowledgeGraph` → `_Development` / `_Shared` / `_Diagrams`; the `_Diagrams` derivation is recognition of an existing `_Diagrams` class only — v0.2.102 removed the diagrams runtime and no longer creates it), the result historically followed the casing of the launcher.db binding row. On installs whose Weaviate on-disk class has a different casing (e.g. lowercase-c `Vibecodedorchestrator_Development` from a pre-canonical install), the hub's reply caused `sync_knowledge_graph.py` to call `.exists()` (case-sensitive) → False → `.create()` → Weaviate refused with "found similar class". The dev-collection case-mismatch symptom (Symptom B) on v0.2.52.

v0.2.53 Track F adds a case-insensitive resolver: `launcher/src-tauri/vct-hub/src/weaviate_schema_probe.rs::resolve_existing_casing_for_class()` probes `GET /v1/schema`, builds a `lowercased → actual` map, and returns the on-disk casing if a sibling exists. Cached for 5 s per `weaviate_url` to keep `/api/v1/projects/{id}/config` resolves flat under burst load. Fail-open: if Weaviate is unreachable the candidate name is returned unchanged. Wired at four config-resolver sites in `vct-hub/src/config_api.rs` (lines 726, 735, 757, 775). Two-layer port: install.py also gained `_resolve_existing_casing` for the install-time path; see [07-architecture.md](07-architecture.md#track-f-two-layer-case-rebind-pattern).

### v0.2.53: `claude_mcp_servers/_lib/update_gate.py` — MCP-side update gate

`claude_mcp_servers/_lib/update_gate.py` (v0.2.52, refreshed v0.2.53) is a deliberate mirror of `vco_lib.update_gate` for use from MCP-server processes. The MCPs cannot import `vco_lib` directly (separate venv, different `sys.path`); the mirror exposes the same `exit_if_update_in_progress()` and `LOCKFILE_BASENAME` constants. Constants are kept in lock-step manually with the comment block at the top calling out the invariant. The canonical implementation stays in `vco_lib.update_gate` (also mirrored in Rust at `launcher/src-tauri/src/commands/update_gate.rs`).

### Env Vars (Weaviate MCP)

| Variable | Default | Purpose |
|---|---|---|
| `KG_COLLECTION` | `ClaudeKnowledgeGraph` | Project KG collection |
| `SHARED_KG_COLLECTION` | `""` | Cross-project shared KG |
| `DEVELOPMENT_COLLECTION` | `""` | Project docs collection |
| `CODE_GRAPH_PROJECT` | `""` | Project name prefix for code collections |
| `ACTIVE_EMBEDDING` | `qwen3` | Which embedding model drives search vectors |
| `RL_SERVER_URL` | unset | Optional pin of the RL reranker endpoint (default: the port vct-hub reports, the global container on 11450) |
| `WEAVIATE_URL` | `http://127.0.0.1:8081` | Weaviate HTTP endpoint |
| `LOCAL_MODELS_URL` | `http://127.0.0.1:11435` | Local model server endpoint for embeddings (`OLLAMA_URL` before v0.2.111) |

---

## Local model server — infrastructure, not an MCP

The local model server runs as infrastructure, not as an MCP server: it serves `qwen3-embedding:0.6b` for Weaviate text embeddings and acts as a fallback backend for the code-embedding service. KG-summary generation (`generate-kg-summary.py`) can target the local model server directly when the Claude CLI is unavailable. There are no local-model chat/document/image MCP tools — Claude's own reasoning covers analysis and rewriting, the native `Read` tool with `offset`/`limit` covers large-file extraction, and Claude's built-in vision (pass an image path to `Read`) covers image analysis.

If you need local-LLM inference for a specific use case (e.g., privacy-sensitive processing, offline workflows), the local model server runs at `http://127.0.0.1:11435` — interact with it via its HTTP API or a custom MCP adapter outside of VCO's default stack.

---

## Code Embedding Service (`claude_mcp_servers/code_embedding_service/`)

FastAPI service that produces code embeddings via CodeSage-Large-v2 (1.3B params, 2048-dim, Apache 2.0) — preferentially on GPU, with a local-model fallback for CPU-only users. Used by the Weaviate MCP for `search_code_graph` queries.

<details>
<summary>Details</summary>

API: `POST /embed {"texts": [...], "is_query": false}` → `{"embeddings": [[...]], "dim": 2048}`. `GET /health` returns status, backend, model, and dim.

Two backends: `gpu` (default, sentence-transformers on CUDA/CPU) and `ollama` (delegates to the local model server, e.g. `jina-embeddings-v2-base-code` for CPU-only users). Backend controlled by `CODE_EMBED_BACKEND` env var. Default port: 11440 — the machine's `service_endpoints` row decides the actual host port, and project clients reach the service through the projected `CODE_EMBED_SERVICE_URL` / `CODE_EMBED_URL`.

The `ensure-code-embed-service.sh` SessionStart hook auto-starts this container if it exists. CPU-only users can leave the `code_embed` service commented out in `compose.yaml` — the MCP falls back to local-model code embeddings automatically.

Environment vars: `CODE_EMBED_BACKEND`, `CODE_EMBED_MODEL`, `CODE_EMBED_DEVICE`, `CODE_EMBED_DTYPE` (bfloat16 default), `CODE_EMBED_PORT`, `CODE_EMBED_BATCH_SIZE` (32 default), `CODE_EMBED_MAX_CONCURRENT` (4 default — concurrent execution slots; requests beyond them QUEUE FIFO rather than being shed), `CODE_EMBED_QUEUE_WAIT_SECS` (600 default — the queue-wait bound; past it a request gets 503 + `Retry-After`, and client request timeouts must exceed it), `CODE_EMBED_IDLE_UNLOAD_SECS` (300 default — idle window before the GPU weights are unloaded to free VRAM; 0 keeps them resident; the unload measures the freed bytes and keeps the model loaded if a live reference pins it), `CODE_EMBED_LOAD_OOM_RETRIES` / `CODE_EMBED_LOAD_OOM_BACKOFF_SECS` (12 / 30 defaults — a ~6-min CUDA-OOM model-load retry budget, then 503 + `Retry-After` with a fail-fast cooldown shared by queued loaders), `CODE_EMBED_UNLOAD_FREED_MIN_MB` (64 default — freed-VRAM floor for the unload check). Every knob is plumbed through `infrastructure/docker-compose.yml` as `${VAR:-default}`; the per-knob contract lives in the service's `server.py` module docstring and `docs/CONFIGURATION.md` §Embedding configuration.

</details>

---

## MCP: Playwright (`@playwright/mcp` via npx)

Browser automation MCP. Not in `claude_mcp_servers/` — registered against `~/.claude.json` and pre-cached at install time so first browser launch doesn't stall.

Registration: `npx -y @playwright/mcp@<pin> --browser chromium`, composed from the `[npx.playwright_mcp]` row of `vco_lib/bundled_mcp_versions.toml` by both writers (`vco_lib/playwright_mcp.py::registration_entry`, Rust `bundled_versions::playwright_mcp_launch_args`); `--browser chromium` makes the MCP launch Playwright's own Chromium instead of the default `chrome` channel (a system Google Chrome). Every install/update rewrites the entry, so a pre-v0.2.102 `@latest` registration moves to the pin on the next ordinary update. Install path: `install.py::_install_playwright_browsers` → `vco_lib/playwright_mcp.py::precache` runs `npx -y @playwright/mcp@<pin> --version` (caches the exact package) then `npx -y @playwright/mcp@<pin> install-browser chromium` — the pinned package's own playwright-core, so the Chromium revision is the one the MCP requests (`playwright@<its playwright-core version> install chromium` for a pin without that subcommand). Skip with `VCT_SKIP_PLAYWRIGHT=1`. Exposed to Claude Code as the `playwright` MCP server (tool prefix `mcp__playwright__browser_*`). Used by the `gui-tester` agent for visual regression / GUI smoke runs.

Failure modes: `npx` not on PATH → the install step skips with WARN **and the registered MCP cannot spawn at all** (its command string *is* `npx`, so there is nothing to invoke and nothing to lazy-install into — Claude Code reports only "Failed to connect"). Since v0.2.91 that case is no longer silent: the doctor phase at the end of every install/update probes the ladder in `vco_lib/npx_resolver.py`, defers `npx_missing_mcp_unspawnable` into `UPDATE_DEFERRED.md`, and the launcher's MCP-registration badge turns yellow with the same remediation. Browser not on disk after the pre-cache (download failed or timed out — per-step guards of 900 s / 3600 s, no global timeout) → the run defers `playwright_browser_missing` with the exact repair command, and the doctor's `playwright_browser` probe (install root, full scope) re-checks `<ms-playwright>/chromium-<rev>/INSTALLATION_COMPLETE` for the revision named in the pinned package's `playwright-core/browsers.json` on every run, clearing the entry once it is there. When the pinned package is not in the npx cache the revision cannot be read and the probe reports `unknown`, never a guess. The orchestrator works without Playwright; only `gui-tester` goes inert.

---

## Infrastructure Scripts

Shell wrappers under `.claude/scripts/` that resolve a dependency-gated venv via the shared ladder (`templates/scripts/vct_venv_ladder.sh` / `vct_venv_ladder.ps1`: `$VCT_VENV` → the `.claude/env` tier → the orchestrator install's `.venv` → a VCO-clone fallback, refusing loudly when no candidate imports the wrapper's required modules) before calling their Python backends. Most have a PowerShell `.ps1` sibling for Windows users.

### `kg-search` CLI
Fast keyword/metadata search over the KG without going through Weaviate MCP.

Usage: `.claude/scripts/kg-search search "<query>" [--type TYPE] [--tags TAGS] [--limit N]`. Also: `list`, `recent`, `created`. Backed by `search_knowledge.py`. Handles chunked nodes (reassembles all chunks from same source).

### `kg-info` CLI
Inspect a single KG node by title: show metadata + connections.

Usage: `.claude/scripts/kg-info info "Node Title"` / `connections "Node Title"`. Backed by `get_node_info.py`.

### `kg-sync` CLI
Manually sync one or all KG `.md` files to Weaviate.

Usage: `.claude/scripts/kg-sync FILE | --all`. Backed by `sync_knowledge_graph.py`. Called automatically by the `PostToolUse` hook on `Edit(knowledge/**/*.md)` and `Write(knowledge/**/*.md)`.

### `kg-duplicates` CLI
Detect near-duplicate KG nodes above a similarity threshold.

Usage: `.claude/scripts/kg-duplicates [--threshold 0.95]` (`kg-duplicates.ps1` on Windows). `--auto-merge` flag merges high-confidence duplicates. Backed by `detect_duplicates.py`. Triggered automatically every 10 edits by the `post-file-edit.sh` hook and, since v0.2.92, by its `post-file-edit.ps1` sibling — which calls the `.ps1` wrapper first and falls back to the bash one, so native-Windows machines without bash get the scan too.

### `kg-dedup` CLI

Different problem from `kg-duplicates`, despite the similar name. `kg-duplicates`
finds nodes whose *content* is semantically near-identical — two write-ups of the
same idea. `kg-dedup` reconciles **duplicate Weaviate objects for the same source
file**: one `.md` node stored two, three or four times, which retrieval then
surfaces repeatedly and which no content check would flag, because the content is
not merely similar, it is the same row written twice.

Usage: `.claude/scripts/kg-dedup` (dry run — reports, changes nothing) and
`.claude/scripts/kg-dedup --apply` to delete. Backed by `vco_lib/kg_dedup.py`;
the `.sh`/`.ps1` wrappers only forward.

Objects are grouped by `(canonical POSIX file_path, chunk_num)` and the newest
`updated_at` is kept. **`chunk_num` is part of the key on purpose**: a chunked
node legitimately has several objects for one path, and grouping on path alone
would delete every chunk after the first.

It refuses — non-zero, with a named reason, printing no report — when Weaviate is
unreachable, the collection is missing, or the collection is empty, so a run that
could not read anything can never be misread as "0 duplicates found".

Since v0.2.92 the sync path writes `file_path` canonically and deletes match both
path shapes, so newly-synced nodes reconcile themselves. `kg-dedup` exists for
the objects that predate that fix and would otherwise stay duplicated until their
node happens to be edited again.

### `kg-infer` CLI (roadmap — not shipped)
Removed from the bundle in v0.2.54 (Track G parity sweep): the wrapper shipped without its backing `infer_knowledge.py` module, so it was broken-on-arrival on every OS. The intent to infer typed WikiLink relationships with a local LLM remains roadmap; the wrapper returns together with `infer_knowledge.py` when that lands. Its other half, applying tag-propagation rules from `TAG_HIERARCHY.md`, is withdrawn: owner decision OD-1 (2026-10-07, re-confirmed 2026-10-13) rules that the KG is not hierarchical and a node's tags are exactly its frontmatter, so no tool propagates tags through links.

### `kg-migrate` CLI
Validate KG nodes against `VOCABULARY.md`; `--fix` normalises tag format and adds keyword-suggested tags (no tag hierarchy is involved). Flags: `--check`, `--fix`, `--interactive`, `--file <path>`. Backed by `migrate_to_vocabulary.py`.

### `code-graph-analyze` CLI
Analyze a repository and populate code graph collections in Weaviate.

<details>
<summary>Details</summary>

Usage: `.claude/scripts/code-graph-analyze /path/to/repo [--project NAME] [--incremental] [--language LANG] [--create-collections]`.

- `--incremental`: only re-analyze files changed since last run (tracked via content hash).
- `--language <lang>`: restricts analysis to one language (useful for polyglot repos).
- `--create-collections`: explicitly creates Weaviate collections before analysis; safe to call on existing collections (schema migration adds missing properties without data loss).

Windows users: `.claude/scripts/code-graph-analyze.ps1` PowerShell wrapper also ships.

</details>

### `code-graph-query` CLI
Query the code graph from the shell.

Usage: `.claude/scripts/code-graph-query search "<concept>"` / `similar "<full_name>"` / `structure dependencies|callers|methods|extends|interactions|config_users|config_of "<target>"`. Backed by `query_code_graph.py`.

### `add_temporal_metadata.py`
Backfill `valid_from` / `created` / `updated` fields in KG node YAML frontmatter from `git log` history. `--dry-run` previews changes; `--file PATH` scopes to one file.

### `query_temporal.py`
Point-in-time KG queries — "what did the knowledge graph look like on date X?" — using `valid_from` / `valid_until` Weaviate filters.

### `maintain_knowledge_graph.py`
Integrity checks: orphaned nodes, broken WikiLinks, node timestamps that disagree with the source file (frontmatter `updated:` → stored `updated` property; a file without frontmatter `updated:` is never a timestamp finding — file mtime churns on every checkout, the comparison `kg_metadata_repair` deliberately excludes), WikiLinks missing from the stored `links`/`typed_links`, and required frontmatter fields (the set defined in `sync_knowledge_graph.REQUIRED_FRONTMATTER_FIELDS`) — the last check is REPORT-ONLY in both `--check` and `--fix`: KG files are user data, so the script names the exact missing fields and never rewrites the `.md`. The timestamp and cross-reference checks key every comparison by the row's stored `file_path` (duplicate H1s across files cannot be cross-flagged or damaged); `--fix` repairs the flagged rows IN PLACE (`collection.data.update`) — no deletion (a failed update leaves the row as-is, so a down embedding backend cannot lose a node), no re-embed, never inventing nodes, and one failing row never aborts the rest. `--check` writes nothing. `--fix` / `--rebuild` are refused on the SHARED KG collection (other projects' nodes would read as orphans); `VCO_MAINTAIN_SHARED_KG_CONSENT=1` overrides, accepting that loss.

### `process_documents.py`
The KG summary node of a long document in `documents/` (summary, links to related nodes, backlinks). Since v0.2.111 the document itself is indexed by the ordinary sync into the project's Development collection (`doc_kind: document`, Markdown and PDF), on edit and in every `kg-sync --all`; the script's CLI (`<file>` / `--all`) runs that same sync. The old `DocumentChunks` class is retired (no search ever read it).

### `smart_file_ops.py`
Context-efficient file operations: `check`, `summary`, `find`, `section`. Avoids reading large files in full. Global script also available at `~/.claude/scripts/smart_file_ops.py`.

### `generate-kg-summary.py`
Generates LLM summaries (the summary backend ladder: Claude Sonnet at medium effort through the `claude` CLI, then the KG commit reviewer's fallbacks — Kimi K3.1 Pro, GLM-5.4, DeepSeek V4.1 Flash — then the local model) for KG nodes and stores them in `knowledge/.node_formats.json`. Called by `kg-summary-generator.sh` hook. Content hash prevents regeneration when content is unchanged.

### `bash_security.py`
Security scan backend for `pre-tool-use.sh`: SSRF guards, shell injection pattern matching.

### `detect-project.sh` / `detect-project.ps1`
Given a file path and the current project root, prints the name of the sibling folder (under the root's parent) that holds the file, or nothing. No shipped hook calls it since v0.2.107: its last consumer, the per-edit `code-graph-incremental` hook, was retired (the code graph follows commits), and the script is kept for standalone use. It is never used to choose a code graph to search: since v0.2.100 every hook search (pre-edit included) runs as the calling project, with its own prefix (which also holds its extra code-graph paths — the launcher's "Add code folder" folders, where isolated subagents may also get worktrees through lane reservations) and its own code-graph grants, because a folder name is not a grant. (Secrets scoping by a `.vct-project` marker is `vct detect-project`, a different tool.)

### `get_node_info.py`
Backend for `kg-info`. Loads a single KG node, parses its frontmatter, and prints metadata + connections.

### Windows PowerShell Wrappers
`.ps1` variants of `kg-search`, `kg-info`, `kg-sync`, `code-graph-analyze`, `code-graph-query` ship alongside the bash wrappers for Windows adopters.
