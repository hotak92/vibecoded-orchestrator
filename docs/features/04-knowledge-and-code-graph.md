# Knowledge Graph & Code Graph

The semantic memory layer: an Obsidian-style knowledge graph (`knowledge/`), a five-collection AST-based code graph (Python `ast` + tree-sitter for the thirteen other languages it indexes; PowerShell and proto through optional parsers VCO offers on demand), the Weaviate schemas behind both, the embedding pipeline (text and code), and the shell scripts that let Claude — and human adopters — drive all of it from the CLI. Source mostly in `claude_mcp_servers/weaviate_mcp/`, `.claude/scripts/`, and `knowledge/`.

The OSS bundle ships seven canonical node types (`project`, `concept`, `tool`, `model`, `hardware`, `research`, `coordination`), but seed content only populates four folders (`concepts/`, `models/`, `tools/`, `patterns/`) — the rest ship empty for adopters to fill in as they author. `patterns/` is a content category, not a node type; pattern nodes carry `type: concept` in frontmatter. See the full reconciliation in [Bundled Seed Content](#knowledge-graph-bundled-seed-content) below.

For MCP tools that query this layer → see [02-mcps-and-agents.md](02-mcps-and-agents.md). For CLI scripts → also [02-mcps-and-agents.md](02-mcps-and-agents.md#infrastructure-scripts).

---

## Knowledge Graph: Node Format

KG nodes are plain Markdown — no proprietary database, no special editor required. Anything that reads `.md` reads them; anything that writes `.md` writes them. Weaviate is the search index, not the source of truth.

### Obsidian-style Markdown with YAML frontmatter
Every KG node is a plain `.md` file with a YAML frontmatter block. Fields: `title`, `type`, `tags`, `created`, `updated`, `valid_from`, `valid_until`, `status`. Readable and editable without any tooling.

### Node types (seven canonical)
`project`, `concept`, `tool`, `model`, `hardware`, `research`, `coordination` — each mapped to a `knowledge/` subfolder by `_NODE_TYPE_TO_FOLDER` in `server.py`. When `store_knowledge_node` is called without a `file_path`, the path is auto-derived from `node_type` + title slug (logic in `_normalize_kg_file_path`).

### Typed WikiLinks
Relationships expressed inline as `[[relationshipType::Target]]`. Supported types: `uses`, `implements`, `extends`, `buildsOn`, `relatedTo` (default for untyped `[[Target]]`). Parsed by `sync_knowledge_graph.py` and stored in the `typed_links` property in Weaviate.

### `valid_from` / `valid_until` temporal metadata
Optional frontmatter fields for point-in-time validity. Parsed from ISO 8601 or `YYYY-MM-DD` strings. Stored as `DataType.DATE` in Weaviate; queryable via `query_temporal.py`.

### `status` field lifecycle
Four values: `active`, `archived`, `deprecated`, `idea`. Queryable as a Weaviate filter. Deprecated nodes can carry a `replacedBy::` WikiLink.

### Node size conventions
Three tiers: high-level (broad overviews, <300 lines), mid-level (specific domains, <200 lines), low-level (individual tools/models, <150 lines). Convention only — not enforced by tooling.

### Large-node chunking
Nodes exceeding ~2500 tokens are automatically split into chunks by `Chunker` (`chunking.py`) before embedding. Chunks share a `source_id` and are reassembled at search time.

<details>
<summary>Details</summary>

The chunk plan — the single-vs-multi gate AND the boundaries — is ONE shared computation, `weaviate_mcp/kg_chunk_plan.py::plan_node_chunks` (v0.2.92 W8), called by `sync_knowledge_graph.py`, the MCP `store_knowledge_node` write, the `--rechunk` plan comparison and the shipped-sidecar generator. The threshold is the ACTIVE model's own preset max (8 192 counter-units for qwen3), not a hardcoded constant; `kg_chunk_plan.LEGACY_FALLBACK_MAX_TOKENS = 2500` is the fallback when no model id resolves. `TokenCounter` counts in ONE deterministic conservative unit — `len(text) // CHARS_PER_TOKEN_TEXT`, no chat-model tokenizer (D16, v0.2.92); chunk budgets derive from the embedding model's own `num_ctx` window (see `MODEL_TOKEN_LIMITS` in `chunking.py`). Chunks are stored as separate Weaviate objects; `search_knowledge.py` deduplicates them by `source_id` on retrieval.

</details>

---

## Knowledge Graph: Bundled Seed Content

### 115 seed nodes — 96 concepts / 6 models / 12 tools / 1 pattern (v0.2.106)
A new install ships with pre-authored `.md` nodes under `templates/knowledge/`. Adopters get a semantic retrieval base on day one rather than an empty graph. The set grows by curation, so count it rather than trusting this line: `ls templates/knowledge/concepts | wc -l` → 96, `templates/knowledge/models` → 6, `templates/knowledge/tools` → 12, `templates/knowledge/patterns` → 1 at v0.2.106 (64 at v0.1.0). The other three canonical node-type folders (`hardware/`, `research/`, `coordination/`) ship empty for the adopter to populate.

### Root-only materialization (v0.2.81)
The curated seed set lives in `templates/knowledge/`. As of **v0.2.81** it is materialized **once** — into the orchestrator root's `knowledge/` (which **is** the shared collection, by adopt-and-route) via `install.py` Step 4d → the Step 7c KG-sync. **Non-root projects no longer receive per-project copies** of the curated nodes; they reach them for free through the shared-read fan-out (`server.py:_kg_search_collections`), which merges `SHARED_KG_COLLECTION` into every `hybrid_search` by default. This removes ~115 duplicated `.md` files + ~115 duplicated embeddings **per added project** (the pre-.81 model copied the whole set into each project's own collection). Only four top-level files still ship per-project (the `_PER_PROJECT_KNOWLEDGE_FILES` allowlist: `TAG_HIERARCHY.md`, `VOCABULARY.md` — both sync-excluded authoring conventions — plus the regenerated `.node_formats.json` cache seed and its README sidecar). **Accept-loss opt-out**: a project with `SHARED_KG_READ_DISABLED=true` gets neither a per-project copy nor shared reads, so it does not see the bundled curated nodes — deliberate, documented, no fallback copy. Existing pre-.81 per-project copies are left on disk forever (never-delete-user-data) and their manifest entries are quietly retired on the first post-.81 bundle update (`knowledge-retired` action bucket — no disk op, no deferral, no re-embed).

### 96 concept nodes
`knowledge/concepts/` covers AI/ML and orchestration topics; the groups below are representative, not the full list:
- **RL & alignment** — actor-critic, DPO, PPO, reward shaping, reinforcement learning, constitutional AI, LLM alignment.
- **Retrieval & inference** — RAG, GraphRAG, hybrid search, semantic search, chunking strategies for LLM RAG, structured output, speculative decoding, LLM inference optimization, model quantization.
- **Architecture topics** — transformer architecture, FlashAttention, LoRA, RoPE, sparse activation, fine-tuning techniques.
- **Reasoning & multimodal** — tree-of-thought, agentic LLM workflows, vision-language models, neurosymbolic AI, Bayesian inference.
- **Coordination & infrastructure** — agent orchestration, MCP architecture, blackboard coordination, RAFT consensus, AI infrastructure budget configurations.

### 6 model nodes
`knowledge/models/` covers the models the orchestrator actually uses: `qwen3.5` (text + vision), `gemma4-e4b` (low-VRAM fallback), `qwen3-embedding` (text embeddings, primary), `snowflake-arctic-embed2` (legacy text embeddings), `codesage-large-v2` (code embeddings, GPU), `jina-embeddings-v2-base-code` (code embeddings, CPU fallback).

### 12 tool nodes
`knowledge/tools/` covers: `weaviate` (vector DB), `weaviate-usage-patterns` (collection design), `ollama` (local LLM server), `fastapi` (Python web framework), `fastmcp` (MCP boilerplate), `llama-cpp` (GGUF inference), `claude-code-cli-headless` (programmatic CLI), `claude-code-mcp-configuration` (MCP config patterns), `comfyui` (node-based image-generation UI), `crm-and-revops-stack-2026` (CRM and revenue-operations tooling), `scientific-python-stack-2026` (scientific Python libraries), `terraform-opentofu` (infrastructure as code).

### 1 pattern node
`knowledge/patterns/` ships `prompt-engineering-2026` (Claude 4.x-era prompt patterns).

### TAG_HIERARCHY.md
Formal 5-level tag taxonomy at `knowledge/TAG_HIERARCHY.md`: domain tags (`#AI`, `#database`, `#workflow`, …), abstraction level tags (`#high-level-plan`, `#mid-level-architecture`, `#low-level-implementation`, `#function-description`), technology tags, status tags (`#idea → #in-progress → #implemented → #tested → #deployed → #archived → #deprecated`), and pattern tags (`#RAG`, `#MCP`, etc.).

It is a reference document for authors, not configuration: no sync or search logic reads it, and the sync never stores it as a node. A node's stored `tags` are exactly its frontmatter `tags` — the KG is not hierarchical, so nothing propagates through typed links (owner decision OD-1, v0.2.102). Collections synced by earlier versions, which copied link targets' tags onto linking nodes, are rewritten to the frontmatter by the zero-embed metadata repair pass at the next update.

### VOCABULARY.md
Formal RDF-inspired vocabulary at `knowledge/VOCABULARY.md` defining namespaces (`co:`, `rdf:`, `skos:`, etc.) and canonical class definitions (`co:Project`, `co:Concept`, `co:Tool`, `co:Model`, etc.) for consistent node authoring.

---

## Weaviate Collections: Knowledge Graph

The Weaviate side is intentionally simple: one main KG collection per project, plus optional `SHARED_KG_COLLECTION` and `DEVELOPMENT_COLLECTION` collections that `hybrid_search` fans out to automatically. Per-project routing happens through env vars (`KG_COLLECTION`, etc.), so the same MCP server config works across every project on the machine.

### `ClaudeKnowledgeGraph` collection
Main KG collection. Properties: `title`, `content`, `file_path`, `node_type`, `tags` (text array), `links` (text array, untyped WikiLinks), `typed_links` (nested objects: `{relation, target}`), `created_at`, `updated_at`, `valid_from`, `valid_until`, `status`. Named vectors: `qwen3_embed` (1024d, active default), `ollama_embed` (1024d, legacy snowflake-arctic-embed2, preserved), `openai_embed` (1536d).

### `SHARED_KG_COLLECTION` (optional)
Second KG collection searched transparently alongside `KG_COLLECTION`. Set via env var. Used for cross-project shared knowledge when running multiple VCO instances.

### `DEVELOPMENT_COLLECTION` (project docs)
Per-project verbose documentation collection (e.g. `ClaudeOrchestrator_development`). Set via env var. `hybrid_search` fans out to it automatically alongside the KG collections — agents don't need to specify which collection to search.

**Schema-paired with KG**: same chunker, same three named-vector slots (`qwen3_embed` / `ollama_embed` / `openai_embed`), same `inverted_index_config(index_null_state=True)`. Schema is a strict subset — drops the KG-specific fields (`tags`, `links`, `typed_links`, `external_links`, `node_type`, `status`) since docs typically have no frontmatter. The launcher auto-pairs KG and dev collections per project: assigning KG access on a project automatically assigns dev access.

**`semantic_graph_search` excludes the dev collection** since docs have no WikiLinks — graph traversal can't find useful neighbours there. `hybrid_search` does include it.

**Sync behaviour** (`.claude/scripts/sync_knowledge_graph.py`):
- Edits under the three indexed folders route to `sync_doc()` (dev collection), each row tagged with `doc_kind` (shown as the result's type in searches): `docs/**/*.md` → `doc`, `documents/**/*.{md,pdf}` → `document` (PDF text through `pypdf`), `.claude/context/**/*.md` → `context` — minus the files VCO itself writes there (`UPDATE_DEFERRED*`, `CONTEXT_STATE_*`, `pre-compact-snapshot.md`, `EMBEDDING_FAILURES.md`, `pruned-context-summary.md`, `templates/`). One home decides: `vco_lib/dev_doc_index.py`; the edit hooks read its rendered table `_lib/dev-doc-roots.txt`.
- `knowledge/*.md` edits route to `sync_node()` (KG collection)
- Files under any `archive/` (`.archive/`, `_archive/`) directory or with frontmatter `status: archived`/`deprecated`/`superseded` are skipped on sync AND removed from Weaviate if they were previously indexed. A file MOVED into an archive folder also loses the rows stored under its old path (the archive folder must sit in the old path's own folder, under the same name or that name behind a `-`/`_` date prefix, and the old path must be gone from disk). An archived `scope: shared` node's rows also leave the shared collection — only rows whose `content_hash` matches the node (its archived text, or that text before its archiving `status:` line), so a sibling project's row at the same path stays.
- Every docs walk (`--all`, `--all-docs`) ends with an orphan sweep of the dev collection: rows of files deleted, moved out of the indexed folders or archived are removed (`vco_lib/doc_row_reconcile.py`, through the shared orphan core). A docs folder renamed with `DEV_DOCS_ROOT` is read from the project's settings `env` (`.claude/settings.json` + `.claude/settings.local.json`) by every caller; when the running process's own value differs from it, or a settings file cannot be read, the sweep deletes nothing and logs why.
- The `--all-docs` CLI flag bootstraps the dev collection in one pass (used at install time).

### `DocumentChunks` collection (retired v0.2.111)
`process_documents.py` used to write `documents/` into this class; no search read it. `documents/` now goes to the Development collection. An existing class is never dropped by VCO: `vco doctor` (`legacy_document_chunks`) names it with the exact delete command (`curl.exe` on Windows), and only when its schema has the old script's properties — a `DocumentChunks` class of another application is reported as not VCO's, with no command.

### Multi-collection fan-out in `hybrid_search`
`hybrid_search` searches `KG_COLLECTION`, `SHARED_KG_COLLECTION` (if set), and `DEVELOPMENT_COLLECTION` (if set) in parallel, merges results, and deduplicates by `file_path`. Agent callers never need to manage routing.

### Per-project KG routing via `KG_COLLECTION` env var
Each project sets `KG_COLLECTION` in `.claude/settings.json` `env` — the canonical per-project MCP env channel. Opening a different project workspace redirects all KG reads/writes to that project's collection without code changes. The launcher does not write `.vscode/settings.json` `claude-code.env` for this: empirical sentinel testing on Linux showed that block does not propagate to MCP subprocesses.

**A project's own collection is never the shared one (v0.2.105).** Only the orchestrator root uses one class for both roles. The update-time cross-prefix adoption (`vco_lib.kg_binding_heal`) never adopts, as a project's PRIMARY, the shared class or a class another project binds, and the launcher's binding writers (Identity tab KG field, KG tab picker, re-detect from disk) refuse it through `python -m vco_lib.kg_primary_shared status --candidate`. Projects an older update already bound that way are listed by the doctor as `kg_primary_bound_to_shared` and get a banner with "Repair primary KG binding" on their Identity tab (re-points the binding to the name-derived class; nothing is moved or deleted).

---

## Weaviate Collections: Code Graph

Five collections, populated by `analyze_code_graph.py`: modules, classes, functions, API endpoints, and cross-service interactions. UUIDs are deterministic (`uuid5(NAMESPACE_DNS, f"{project}::{full_name}")`), so re-analyzing a file upserts cleanly rather than producing duplicates. Collection names are prefixed with the project name, so multiple projects can share one Weaviate instance without collision.

### `CodeModule` collection
One object per source file. Properties: `path`, `language`, `module_summary`, `imports` (text array), `import_names` (text array, added via schema migration if missing), `loc` (line count), `complexity`. Prefixed per project: e.g. `MyProject_CodeModule`.

### `CodeClass` collection
One object per class/struct. Properties: `name`, `full_name`, `class_body`, `methods` (text array), `extends` (text array, base class names), `field_types` (text array), `composes` (text array, composition relationships).

### `CodeFunction` collection
One object per function/method. Properties: `name`, `full_name`, `function_body`, `signature`, `calls` (text array, resolved to other `full_name`s), `type_uses` (text array).

The `calls` edge is built by the cross-reference post-pass (`create_cross_references`), which re-parses each stored body via the one facade `vco_lib/codegraph_calls.py::extract_call_names(language, body)`. Python uses the built-in `ast` (dependency-free, always on); every other language uses a per-grammar tree-sitter query when the `codegraph-ts` extra is installed (the installer adds it by default; opt out with `VCT_SKIP_CODEGRAPH_TS=1`, add it later with `pip install -e '.[codegraph-ts]'`). Grammars ship for rust, go, javascript, typescript, java, c#, c/c++, ruby, lua, and bash; `proto`/`powershell` are excluded, and `svelte` routes its `<script>` content through the js grammar. Without the extra, non-Python rows simply get no `calls` edges (the facade returns `None` and the row is skipped, exactly as before). `type_uses` stays Python-only this release.

### `CodeAPI` collection
One object per inbound API endpoint. Properties: `endpoint`, `method` (HTTP verb), `api_description`, `handler` (function full_name). Populated for Flask, FastAPI, Express, ASP.NET (HTTP attribute annotations), gRPC service RPC methods, and Fastify routes.

### `CodeInteraction` collection
One object per detected outbound cross-service call, or per config key / section / file a code entity names. Properties: `interaction_type` (http/grpc/mq/websocket/config), `protocol`, `endpoint`, `direction`, `confidence` (high/medium), `raw_target`, plus references to source `CodeModule` and `CodeFunction` UUIDs.

### Per-project collection prefixing
All five code collections are prefixed with a per-project class prefix (e.g. `VibeCodedOrchestrator_CodeFunction`). The prefix is the stored `project_codegraph_bindings.collection_prefix` (the SSOT) when a binding exists, else it is derived from the project name via `canonical_class_prefix` (see below). Bare base names (no prefix) are used as fallback when `project_name` is empty.

**Python callers resolve the prefix in one place** (v0.2.105): `vco_lib/codegraph_project_prefix.py::resolve_codegraph_prefix(folder)` — the hub's `code_graph_collection_prefix`, then `CODE_GRAPH_PROJECT` from the project's `.claude/settings.json` / `settings.local.json` `env`, then the `launcher.db` binding row, and a project NAME only when no binding exists (never when `launcher.db` exists but cannot be read). The owed-work retries, the summary backfill, the update's resync spawn, the bundle update's re-index and the project-move rebuild command all go through it. The hub's other field, `code_graph_project`, is the launcher SLUG (kept for the access-matrix joins and telemetry stamping, `vco_lib.paths.resolve_project_name`); it is never a class prefix — the orchestrator root's slug `orchestrator-root` sanitizes to `Orchestrator_root`, a class set nothing reads. Every bundle update also runs `heal_slug_prefix_divergence` for its folder: a pending `codegraph_embed_resync_pending` entry that names a slug-derived prefix is re-targeted at the binding, and live `<sanitized slug or name>_Code*` classes that no project is bound to are reported in the `codegraph_slug_prefix_zombie_classes` deferral with their row counts and a consented `drop-orphan-code-collections --prefix <p> --confirm` (re-validated at run time; nothing is dropped automatically).

### Class-prefix naming SSOT (X-1, v0.2.76 — supersedes the v0.2.53 two-SSOT split)
`vco_lib/codegraph_naming.py` is now the **single home** for both project-name sanitizers, distinguished by their semantic contract:

- **Underscore-PRESERVING** — `codegraph_naming.py::canonical_class_prefix`. Canonical for the code-graph class prefix (`<Prefix>_CodeFunction`, `<Prefix>_CodeClass`, …) and the value written to `CODE_GRAPH_PROJECT`. `"My_Project"` → `"My_Project"` (underscore kept). This is what the analyzer, the vct-hub resolver, and the `project_codegraph_bindings` seed all use, so the env value and the stored binding agree.
- **Underscore-DROPPING** — `codegraph_naming.py::sanitize_for_weaviate_class`. Canonical for the KG / Development collection basenames (`<Basename>_KnowledgeGraph`, `<Basename>_Development`). `"My_Project"` → `"MyProject"` (underscore dropped). Out-of-domain fallback (empty or leading-digit) is the sentinel `"vct"`.

Historical import paths are kept as **deprecation re-exports** — `vco_lib/project_naming.py::canonical_class_prefix` and `vco_lib/project_init.py::sanitize_for_weaviate_class` both re-export from `codegraph_naming`; `vco_lib/config_projection.py::_sanitize_kg_collection` is a thin wrapper around `sanitize_for_weaviate_class`. New call-sites should import from `codegraph_naming` directly.

The two rules are intentionally NOT collapsed — they encode two real Weaviate naming behaviours (the code-graph `<Prefix>_CodeFunction` shape requires the underscore; the KG `<Basename>_KnowledgeGraph` shape drops it). Guard tests: `tests/test_codegraph_naming.py` (rules + fallbacks) and `tests/test_canonical_class_prefix_parity.py` (the call sites converge on the right SSOT). The env writers that render `CODE_GRAPH_PROJECT` (Python `project_env_from_db` and the standalone bundle writer; the Rust writer was retired in v0.2.97) resolve **binding-first, canonical fallback** so an underscore-containing name never split-brains the analyzer against the stored binding.

### Deterministic UUIDs for upserts
Entity UUIDs are generated as `uuid5(NAMESPACE_DNS, f"{project}::{full_name}")`. Re-analyzing the same file produces the same UUID, turning all inserts into Weaviate upserts and preventing duplicates.

---

## Code Graph Analysis

### `analyze_code_graph.py` — main analysis script
Full AST code extraction engine (regex only as the per-language fallback) at `.claude/scripts/analyze_code_graph.py`. Accepts a repo path and populates all five code graph collections. Since P2f (v0.2.76) the analyzer is walk + orchestration only: the per-language extractors were lifted out into the `vco_lib/codegraph_lang/` package (one module per language — `python.py`, `javascript.py`, `svelte.py`, `powershell.py`, `go.py`, `rust.py`, `java.py`, `ruby.py`, `shell.py`, `lua.py`, `cpp.py`, `csharp.py`, `proto.py`, `config.py` for `.tweakers`/`.ini`/`.json` since v0.2.105, plus shared helpers in `_shared.py`), dispatched through the `codegraph_lang.EXTRACTORS` registry. Each `_analyze_<lang>_file` method in the analyzer is a one-line delegator into that registry.

**What is left out (v0.2.113).** Dependency, build and third-party folders and bundled file names are left out by default (`CODEGRAPH_IGNORE_PARTS`, `CODEGRAPH_SKIP_SUFFIXES` in `vco_lib/codegraph_row_classify.py`); a project adds to that, or brings something back, with a `.vcoignore` file ([syntax](../CONFIGURATION.md#what-the-code-graph-leaves-out-vcoignore)). One function decides, `vco_lib/codegraph_source_filter.py::exclusion_reason`: full, incremental and scoped walks, `--list-files`, the row checks and the purge, the parser offer and the launcher's count all ask it. The rules a graph was built with are recorded per root (`<state>/codegraph_ignore/`); when they differ from the file, the commit catch-up and the code-folder refresh run one incremental walk that removes the rows of newly ignored files (committed or not) and indexes the files no longer ignored; unchanged files are not embedded again. A walk reads the file once and records what it read; a brought-back file with an insert error stays pending by name (three tries), and a clean-up that does not finish in two walks starts no third one, because every later walk and the daily check remove what is left. Rows removed because of a folder name added in v0.2.113 (`ADDED_PARTS`) are noted by `vco_lib/codegraph_left_out.py`, which tells the project once.

**A walk that indexes nothing says why (v0.2.105).** Ignored directory names (`build`, `dist`, `out`, `env`, `venv`, `node_modules`, `bin`, `vendor`, `third_party`, `target`, `worktrees`, `.wt`, …, plus `.claude/state`) are judged only BELOW the walked root (`vco_lib/codegraph_source_filter.py`): a project that itself lives under a folder with such a name keeps every file (before, every file was excluded and the walk ended with exit 0 and zero modules). `--incremental` applies its changed-files gate only to a root that already has indexed rows; a never-indexed root is walked in full. A whole-tree walk that dispatched no file prints one `code-graph walk:` line on stderr naming the reason (`vco_lib/codegraph_walk_diagnosis.py`): every source file excluded (each rule with its count, exit 3 — the launcher's "No files indexed" warning), the incremental gate saw no change on an indexed root (exit 0), or no file with a supported extension (exit 0). A refused twin walk (exit 75) names the pid holding the claim.

### Language support
Python (full fidelity via `ast` module). Since v0.2.102 the DEFINITIONS of TypeScript, JavaScript/JSX, Svelte `<script>` blocks, Rust, Go, Java, C#, C++/C, Ruby, Lua and Shell come from tree-sitter (`vco_lib/codegraph_defs.py`, grammars loaded once through `vco_lib/codegraph_grammars.py` from the `codegraph-ts` extra the installer adds by default); each extractor keeps its regex discovery only as the fallback — when the grammar cannot load (logged once per language) or when a file has a parse error (logged once per file: tree-sitter's error recovery can swallow every declaration after a half-edited line, so that file takes the regex path whole). PowerShell and Protocol Buffers (indexed since v0.2.53) use tree-sitter too, through two OPTIONAL parsers outside the default extra — `tree-sitter-powershell` and the `proto` grammar of `tree-sitter-language-pack` (pins in the `codegraph-ts-powershell` / `codegraph-ts-proto` extras). VCO does not install them by default: `vco_lib/codegraph_parsers.py` detects the languages each registered project contains (the code graph's own extension table and ignore rules, re-checked at every project startup and cached by a directory-mtime signature) and the launcher asks in a dialog — one checkbox per missing parser, Install / Not now — before installing the checked ones once into VCO's venv. "Not now" is remembered per parser until its language appears in a project that did not contain it. Missing default grammars (an opted-out or failed install) are offered the same way. The language pack downloads its parser bundle (~22 MB, sha256-checked) at INSTALL time only; a walk never downloads. After an install the next walk re-extracts exactly that language's files: a file extracted by the regex fallback carries a salted module `file_hash` (`codegraph_defs.regex_fallback_hash_salt`), so the unchanged-file gate lets it through once the grammar loads. PowerShell: functions and filters, PowerShell 5 classes, enums, methods and constructors; proto: messages and enums at any depth (`<pkg>.<Outer>.<Inner>`), services as classes whose methods are their rpcs, and every rpc (streaming included) as a `CodeAPI` row. Rust test code is not indexed: `#[test]`-family items, test-only `cfg` gates on an item or an enclosing module, and whole files loaded only through a test-gated `mod x;` in another file (`#[cfg(test)] mod tests;` → `tests.rs`), which the per-crate pre-pass `vco_lib/codegraph_rust_modules.py` resolves; a gate added or removed in the declaring file re-walks the target on the next run that walks the declaring file (the HEAD catch-up of the commit that changed it, or `--incremental`). A file reached through both a gated and an ungated declaration stays production. The pre-pass costs one cold scan per Rust package per analyzer process (measured: about 5 ms per `.rs` file, 1.45 s for this repository's 286), and nothing for a project without Rust. Each language maps to a module in `vco_lib/codegraph_lang/`; the stored record shapes are the same on either path. Correctness is gated by `tests/test_codegraph_definitions_truth.py`: committed, hand-reviewed ground-truth symbol lists (`tests/fixtures/codegraph_truth/`), >= 95% precision and recall per language.

**Names (v0.2.113).** A symbol is identified by its file and `full_name`, so two symbols of one file never share a name. A symbol with a namesake in its file gets its real qualified name (`models.User.Config`, `secrets.MemoGuard.drop`), read off what encloses it; namesakes in the same place (overloads, per-system variants) are numbered in source order (`Svc.valueOf`, `Svc.valueOf#2`), never by line. A symbol without a namesake keeps the short form (`<module>.<Class>.<method>`). The rule is `codegraph_guards.file_entity_identities`; `codegraph_guards.symbol_leaf` gives the bare name a caller writes. Python functions have a row wherever they are defined, inside another function or under `if` / `try` / `with` included; lambdas have none.

**Encodings (v0.2.113).** `vco_lib/codegraph_source_text.py` is the one source reader: UTF-8, UTF-16 / UTF-32 (with a byte-order mark, or recognised by their NUL pattern), then the declared or the Windows encoding. A file that is not text is left out; every file that could not be read cleanly is counted and named at the end of the run (`Files not read cleanly: …`) and in the catch-up log.

**Existing graphs.** A release that extracts more from unchanged files adds a rung to `codegraph_extractor_generation.EXTRACTOR_GENERATION_BUMPS`, and the next update runs one forced walk in the background. When the only rungs a graph owes are in `SELECTIVE_REWALK_BUMPS`, that walk extracts every file but writes only the files that gain something; the others keep their unchanged-file skip.

### Config files: `.tweakers`, `.ini`, `.json` (v0.2.105)
Config files hold the values a program reads at run time, so the code graph indexes them beside the code (on by default, no per-project setting) and links each key to the code that names it. Exactly three extensions; `bin/` stays ignored for every file type, config files included.

- **Rows** (no new collection or property). One `CodeModule` per file, `language` = the format (`tweakers` / `ini` / `json`), `module_summary` = sections + the first 40 keys. One `CodeClass` per SECTION: a `.tweakers` `======` group, an INI `[section]`, or a JSON top-level key whose value is an object. A synthetic `(root)` section holds top-level scalars and section-less INI keys. `full_name` = `<path>::<section>`, `methods` = the section's key paths, `class_body` = one line per key, `key = value [(default)]  // description`. Every key's VALUE is therefore searchable and part of the section's embedding. A JSON array of numbers is stored as a preview of its first 8 items plus `(len=N)`.
- **Parsers** (`vco_lib/codegraph_lang/config.py`, pure): the `.tweakers` line grammar (`>key:default[v]` or `>key:v`, `//` description; keys may contain spaces and parentheses); a line-numbered INI parser (`=`/`:`, `;`/`#` comments, indented continuation lines, duplicate keys kept); JSON/JSONC through `vco_lib/jsonc_edit` (objects descend, arrays of objects descend into the union of their keys as `a[].k`, depth cap 6).
- **Limits.** `VCO_CODEGRAPH_CONFIG_MAX_BYTES` (default 1 MiB) skips a larger file. `VCO_CODEGRAPH_CONFIG_MAX_KEYS` (default 2000) truncates, and the module summary says so. The minified-content gate does not apply to config files: a one-line JSON config is legitimate.
- **Skipped.** A file that does not parse is not indexed. The walk logs one line, counts it in `config_skipped_invalid`, and prunes the file's earlier rows like a minified file's. npm lockfiles (`package-lock.json`, `npm-shrinkwrap.json`, `*.lock.json`), `*.min.json` and `.vco-manifest.json` are never walked.
- **Links** (`vco_lib/codegraph_config_refs.py`). After a code file's entities are written, the ONE writer adds one `CodeInteraction` per (entity, config target) its string literals name: `interaction_type` = `config`, `protocol` = the format, `raw_target` = the literal. `source_function` is set for a function's literals; top-level code links with the module only. The endpoint is logical, so a key repeated in several variant folders is one endpoint: `<fmt>:<section>/<key>`, `<fmt>:<section>` or `<fmt>:file:<basename>`. The literals come from the per-language lexer, so comments never link. The rules favour precision:
  - a key links `high` when its section name or its file's basename is also a literal in the same code file, provided the key itself is at least 3 characters and not a generic name (`name`, `type`, `x`, …);
  - otherwise a key links `medium` when it is distinctive (≥ 5 characters, not a generic name, and contains `_`, a space, a digit or a camel hump), and not at all when it is not;
  - a key defined in more than 5 sections is never linked;
  - a literal equal to a section name links to the section: `high` when the name is distinctive, `medium` when it is a plain word (at least 3 characters, not a generic name). A plain section name therefore links from every code file that spells it: with a `package.json` indexed, each file containing the literal `"dependencies"` gets a `medium` link to `json:dependencies`. Such a link is a `CodeInteraction` edge whose `confidence` says how much to trust it;
  - a literal equal to an indexed config file's basename links `high` to the file.

  The index is built per source root from disk, never from Weaviate, so code in an extra folder links only to that folder's config files.
- **Staying current.** A linked code file's module `file_hash` is salted with its link set. An unchanged code file therefore re-walks, and relinks, exactly when a config edit adds, moves or removes a key it names. An `--incremental` walk whose git range touched a config file offers the root's code files to that gate. The per-file reconcile covers `CodeInteraction` rows too, so a link to a removed key is deleted when its code file re-walks. Per-edit runs of a config file re-index that file only; the code files that name its keys relink on the next incremental walk. Extractor generation `0.2.105` makes each existing graph re-walk once on its next bundle update. Only the new config and link rows embed.
- **Queries** (`vco_lib/codegraph_config_query.py`, the ONE implementation behind both `query_code_structure` and `code-graph-query structure`):
  - `config_users <target>` — the target is a key (`AimPID_P`), `section/key`, a section, a config file path, or a logical endpoint (`ini:GENERAL/ggv_file`). It returns every code site that reads it (function `full_name`, file and line, or the module for top-level code), the endpoint and the literal it was matched on, and the **value** next to each site: `value`, plus `default` and `description` where the format has them. A JSON array shows its preview and its length (`[0.1, 0.2, …] (len=10)`). A section target also covers its keys; a file target covers its sections and keys. The `definitions` list says where the target is defined.
  - `config_of <function or module>` — the reverse: every config value that code reads, with the same value fields.
  - Values are read back from the section rows (`class_body`, every chunk of a chunked section), never copied onto the links. A site is paired only with definitions from its OWN source root (`project_source`, compared exactly): the project's code never shows an extra folder's value or the other way round, and a link whose root defines nothing it reads is not listed.
- **Search scopes and ranking** (`claude_mcp_servers/weaviate_mcp/code_ranking.py`, shared by the MCP and the CLI). `search_code_graph(scope="config")` searches only config rows: file (`CodeModule`) and section (`CodeClass`) rows whose `language` is a config format, plus the link rows. Scope `all` keeps the file and section rows but leaves the link rows out (they are edges, about one per use, and would crowd every list); scope `interaction` keeps them. Each scope's Weaviate clause only narrows the read; the exact rule is applied to every row in Python. Outside the `config` scope a config row's score is lowered by `PENALTY_CONFIG_ENTITY` (0.02, additive like the test penalty; override `VCO_CODE_GRAPH_CONFIG_PENALTY`, `0` = off), unless the anchor is itself a config row. The value was measured on a real game-AI tree (20 code-intent and 10 config-intent queries, top-5): code-result contamination 0.03 → 0.02 with config recall unchanged at 7/10, while 0.08 drops config recall to 3/10. Byte-identical sections in copied config folders show once.

### Svelte parser (`vco_lib/codegraph_lang/svelte.py`)
The parser splits a Svelte component into its logical blocks (`<script>`, `<style>`, `<template>`), feeds the `<script>` block through the JS/TS extraction path, and surfaces top-level functions, reactive declarations (`$: name = ...` treated as function-shaped), and `export let`/`export const` props. Component name is extracted from the file stem. Multi-block tolerance: a Svelte file may have at most one default `<script>` and one `<script context="module">`; both are concatenated for analysis. Helpers `_extract_svelte_script_blocks` / `_parse_svelte_functions` live in the module and are unit-tested in isolation.

Why it matters: the orchestrator's launcher SvelteKit frontend (hundreds of `.svelte` files in `launcher/src/`) was invisible to the code graph pre-v0.2.53 — `search_code_graph` queries for Svelte component names returned no results. Test: `tests/test_svelte_parser.py`.

### PowerShell parser (`vco_lib/codegraph_lang/powershell.py`)
`_parse_powershell_functions` handles top-level `function Name { ... }` and `function Name([Type]$Arg) { ... }` shapes; `analyze_powershell_file` routes them through the standard module/function emission pipeline.

Why: the orchestrator's PowerShell scripts under `templates/scripts/`, `templates/hooks/`, and `scripts/` (Windows-native siblings of the bash tooling) were invisible to the code graph. Test: `tests/test_powershell_parser.py`.

### Cross-service interaction extraction
`_extract_external_calls` (shared helper in `vco_lib/codegraph_lang/_shared.py`, called by each per-language extractor) detects outbound HTTP (requests, httpx, aiohttp, axios, curl/wget), gRPC, message queue (Kafka, RabbitMQ, Redis pub/sub), and WebSocket calls. Three-gate false-positive filter: (1) import gate — only triggers if relevant library is imported; (2) literal gate — only extracts calls with a string literal target; (3) scope gate — strips triple-quoted strings to ignore URLs in docstrings.

### Schema migration for `CodeModule.import_names`
`ensure_schema_migration` adds the `import_names` property to `CodeModule` if created before this property was introduced. Non-destructive; skips if already present.

### `query_code_graph.py` — structural + semantic queries
Backend for code graph queries. Subcommands: `search "<concept>"`, `similar "<full_name>"`, `structure dependencies|callers|methods|extends|interactions "<target>"`. `callers` is scoped to the callee's `project_source` (an extra code folder's same-named functions are never listed as its callers; two spellings of one root count as one, and rows written before source stamps existed are never hidden by the rule) and lists qualified matches first; the MCP's `query_code_structure` runs the same shared helpers.

### Keeping the graph current: the committed state of the main checkout

The code graph follows the COMMITTED state of the main checkout's current branch, and of each enabled extra code folder at its own HEAD (v0.2.107). It is updated when HEAD moves — a commit, a merge of a lane branch, a pull — and at no other time. An Edit/Write queues nothing for it; an edit in a linked git worktree (a lane) is never indexed, not under the project and not into a collection of its own, and reaches the graph when it is merged into the main checkout's branch. Uncommitted edits are not indexed until they are committed, so a hook lookup can show the committed version of code edited minutes ago — accepted in exchange for a graph that does not bounce between worktrees. A folder that is not a git repository is updated by **Re-analyze** only. The one writer runs from `templates/hooks/stop-codegraph-drain.{sh,ps1}` (registered on `Stop` and on `SessionStart`, so a pull made outside a session is picked up at the next session start) — never from a git hook inside the user's repository. (The v0.2.73 per-turn edit queue and its worktree gate were retired in v0.2.107.)

**The HEAD-diff catch-up (v0.2.105).** Added when a 2026-10-29 field report found a project's binding six days and 1,070 commits behind (only Edit-tool edits were indexed then). The hook spawns `python -m vco_lib.codegraph_head_catchup`, detached and at most once per 600 s per project (`VCO_CODEGRAPH_HEAD_CATCHUP_INTERVAL_SECONDS`); one analyzer run per HEAD move, and ten commits between two runs are one range:

1. it reads the project's recorded `last_analyzed_commit` and its `code_graph_bound` flag (an ENABLED `project_codegraph_bindings` row exists) from the hub's `/config`; a project that is not bound — or whose binding is disabled — is skipped entirely: the hub serves a name-derived fallback prefix even for an unbound project, and the catch-up must never create collections on an unbound project's behalf;
2. recorded commit equal to `HEAD` → nothing happens (the leave-alone case);
3. behind, with the recorded commit an ancestor of HEAD → the files in `git diff --name-only <recorded>..HEAD` are filtered (`vco_lib/codegraph_head_catchup.py`: the hooks' code-extension set, no `.claude/state` scratch, existing files only) and analyzed in ONE scoped `--only-files-from` batch. A git diff that FAILS (timeout, git error) is distinct from an empty one: nothing runs and nothing is recorded, so the next eligible catch-up retries the same range instead of silently advancing the baseline over a diff it could not read;
4. a huge diff (more than 2,000 changed files) **or** a code file deleted in the range → the analyzer's own `--incremental --since-commit <recorded>` walk instead, which also prunes the entities of deleted and renamed files;
5. the recorded commit is missing or is NOT an ancestor (a rewritten history, an unknown object) → ONE full (non-incremental) analyzer walk, then HEAD is recorded — the converging fallback. (The pre-fix shape ran an `--incremental HEAD~1..HEAD` walk and recorded nothing, so such a project re-walked one commit every 600 s forever while falling further behind; a baseline that cannot be diffed is re-proven, not advanced blind.);
6. only after a successful run does it record HEAD, through the hub route `POST /api/v1/projects/{id}/codegraph/analyzed` — an advance-only stamp of `last_analyzed_commit` / `last_analyzed_at` that never touches the collection prefix, the embedding model or `config_json`, and never seeds a binding. A failed run records nothing, so the next eligible catch-up retries the same diff.

Every analyzer run over a checkout (the catch-up, the extras refresh, the daily reconciliation below) serialises on ONE per-checkout lock (`vco_lib/codegraph_root_lock.py`), keyed on the repository's canonical (git-resolved) root, so a checkout reached through a symlink cannot run two at once; a lock whose recorded holder is provably dead is broken.

The scoped run's cross-reference pass reads only what its files need (v0.2.107): the rows of the changed files, the rows each callee / base-class name they use can resolve to, and the module rows of resolved import targets (resolved against `git ls-files`; without git, a `path`-only listing of the module class); `n_callers` is updated as a delta. Only a whole-repo walk loads every class, and a load that fails skips the cross-reference pass instead of re-adding every edge.

**The daily path reconciliation (v0.2.107).** Rows of code deleted outside any diffed range (a folder removed before the catch-up existed, a file deleted by a tool the hooks never saw) used to survive. Once a day per project, after a catch-up, `vco_lib/codegraph_path_reconcile.py` lists the three file-anchored classes by cursor (path and `project_source` only), `stat`s each distinct path once and deletes, by id, the rows whose file is determinately gone. It deletes nothing when the root directory is missing or empty, when every listed path is missing, or in a class whose listing could not be read; rows of extra code folders are never judged here. It takes a free machine-wide bulk slot or waits for the next catch-up, and logs one `path-reconcile:` line with its counts.

Sessions opened in a linked worktree skip the catch-up before reading HEAD: worktrees are never indexed, and a worktree HEAD would advance the binding to a commit the main checkout does not have. Every decision is one line in `.claude/logs/codegraph_head_catchup.log`, including the count of code files a diff deleted, so a graph that is not tracking HEAD is visible rather than silent. Deleting the catch-up's throttle stamp (`.claude/state/codegraph_head_catchup.ts`) forces the next Stop to check immediately.

---

## Embeddings

Two embedding stacks: text (KG, docs) and code (code-graph entities). Each has a primary, a legacy fallback for older installs that haven't re-indexed, and an optional OpenAI path. Switching between primary and legacy is a one-env-var change (`ACTIVE_EMBEDDING`) — no re-indexing required as long as both named vectors are populated.

### Primary text embedding: `qwen3-embedding:0.6b` via the local model server
1024-dimensional vectors stored under named vector `qwen3_embed`. Default for all KG and development collection searches. Model served by the local model server (llama.cpp) at `http://localhost:11435` (`LOCAL_MODELS_URL`). The embedding window is not a request option: it is the server preset's `c`, resolved per model from the registry `context` and the same chunk-sizing table (10 240 here). An input longer than the window is refused by the server, never silently truncated — the same contract Ollama's `truncate: false` gave before v0.2.111.

### Legacy text embedding: `snowflake-arctic-embed2` (preserved)
1024-dimensional vectors under named vector `ollama_embed`. Kept populated for backward compatibility; allows switching `ACTIVE_EMBEDDING` back to `"ollama"` without re-indexing.

### OpenAI text embedding: `text-embedding-3-small` (optional)
1536-dimensional vectors under named vector `openai_embed`. Only populated when the write-all-slots fan-out is on and a key resolves from VCO's own shared slot `openai_api_key` — not from `$OPENAI_API_KEY` (v0.2.98), so the admission test and the key the write path actually embeds with are the same one.

### Primary code embedding: `CodeSage-Large-v2` via FastAPI service
2048-dimensional vectors under named vector `codesage_embed`. GPU-accelerated via the code embedding service at `http://localhost:11440` (`CODE_EMBED_SERVICE_URL`). Default for all code graph searches.

### Legacy code embedding: `jina-embeddings-v2-base-code` via the local model server (preserved)
768-dimensional vectors under named vector `ollama_code_embed`. Preserved for backward compatibility; CPU fallback path.

### `ACTIVE_EMBEDDING` env var
Selects the KG text model — the TARGET (`vco_lib.embedding_service.resolve_active_text_model_id`: `EMBEDDING_MODEL` → `ACTIVE_EMBEDDING` → launcher `embedding.active_profile` → hardware pick → qwen3). It does NOT choose the code slot (see below). The launcher projects ONE value into every project's `.claude/settings.json` / `.claude/env`: the global profile (Preferences → Embedding profile, `app_state[embedding.active_profile]`), for every project and the shared KG — there is no per-project selection since v0.2.102 (the v0.2.71 Settings-tab picker's stored rows are retired, kept but unread). A project whose stored pick differed converges on its next env projection; its collections keep searching their recorded model while the global one fills in.

### Which text model a KG collection uses (v0.2.102)
`vco_lib/kg_embed_model.py`, the KG half of the code graph's design (shared Weaviate core: `vco_lib/embed_slot_fill.py`). Each KG collection (project KG, shared KG, development collection) has a RECORD — the model its named vector is complete in, launcher.db `app_state[kg_embed_record:<Collection>]` (read off a sample of stored objects until stamped). Searches use the record per collection (MCP `hybrid_search` / `semantic_graph_search`, the hook router's KG leg, `kg-search`, the duplicate scan's `near_object`); in the steady state record == target and every path is unchanged. A target that differs is filled automatically and additively: writes (`kg-sync`, `store_knowledge_node`) embed the target and carry the recorded model's vector meanwhile; every whole-tree `kg-sync --all` runs the UPDATE-only slot enrichment before its walk (only missing vectors embed, nothing is dropped); a cursor scan then flips the record when the slot is complete (progress in `app_state[kg_embed_fill:<Collection>]`). Scoped runs and the bundle update leave the auto-retryable `kg_embed_fill_pending` row (retry = `kg-sync --all`). A KG write whose target vector did not come back fails loudly — never a row holding only another model's vector; a down target backend is never replaced by another model. Status: Preferences → Embedding profile (`python -m vco_lib.kg_embed_model status`).

### Which code model a code graph uses (v0.2.102)
ONE resolver, `vco_lib/code_embed_model.py`, called through `EmbeddingService.for_project` by the analyzer, the MCP, `code-graph-query`, the hook router's code leg and the slot enrichment. The TARGET is `CODE_EMBED_MODEL` env → the project's Codegraph-tab selection (`config_json.code_model_target`) → the Preferences → Code Graph Embeddings pin → the install default `default_code_embedding` → the install record's `code_model` (`<orchestrator>/.claude/state/local_models_profile.json`; the pre-v0.2.111 `ollama_pull_profile.json` is read while the new file does not exist, until v0.2.112) → `CODE_EMBED_BACKEND` (a default only: `openai` its default model, `gpu` honoured only when the ladder agrees, `ollama` ignored — it names a backend, not a model) → the hardware ladder (`vco_lib.embedding_selection.select_code_model_for_host`, the same selector install's profile choice uses, AMD→qwen3 included; v0.2.103: the builtin CodeSage default is gone — CodeSage is never selected below the 12 GB VRAM rung). The RECORD is what the graph's complete slot holds (`project_codegraph_bindings.embedding_model` / `embedding_dim`, read once off a stored object for graphs indexed earlier). Searches use the record. A target that differs is applied automatically (owner ruling 2026-10-10): every whole-graph analyzer run — the launcher build, the bundle update's resync-driver walk (owed as `code_model_fill`), a scoped run handing off to that walk — adds the target's named vector (additive, vector-preserving), embeds the rows that lack it while carrying the recorded model's vector on rewritten rows, measures the slot, and flips the record when it is complete (progress in `config_json.code_model_fill`). Existing vectors are re-embedded only when stale per `embed_revision` / content hash. The v0.2.82 "configured profile changed → --force-recreate" branch is superseded. A recorded slot the collections do not declare is refused (exit 6). OpenAI embeddings (KG text and code) need the embeddings consent, separate from the summaries consent. Where a model is SERVED from follows the model (`vco_lib/code_embed_serving.py`): CodeSage → the code_embed container (refused if that container serves another model), jina / qwen3 / any local-model → the local model server directly, OpenAI → OpenAI; the container's backend/model pair written to `infrastructure/.env` comes from the same map. Fill completeness comes from the fill walk's own counters (the fingerprint reads against the target slot), stamped as `config_json.code_model_fill`; the full vector scan is only the fallback.

### `DUAL_EMBEDDING_ENABLED` env var
When `true` (default for fresh installs), objects are stored with all named vectors populated simultaneously. Existing collections need migration before enabling.

### Smart code truncation (`code_truncation.py`)
Truncates code before embedding using priority order: (1) signature always included, (2) docstring/leading comment always included, (3) method/field names for classes, (4) body truncated at statement boundaries. Model-aware token budgets, derived from the ONE SSOT (`chunking.MODEL_TOKEN_LIMITS`): CodeSage-Large-v2 = 1024 tokens (~3584 chars) — the window `sentence_bert_config.json` actually SERVES, not the 2048 `max_position_embeddings` architectural cap (v0.2.92 wiring-audit W1); jina-v2-base-code = 2048 tokens (~7168 chars). A budgeted entity that still overflows is REFUSED by the backend (HTTP 400) and the caller shrinks and tags it — never a silent tail loss.

### Text chunking (`chunking.py`)
`Chunker` and `TokenCounter` classes. ONE deterministic conservative counting unit (`len(text) // CHARS_PER_TOKEN_TEXT` — no chat-model tokenizer, D16 v0.2.92); chunk budgets clamp the tier preset to the embedding model's own `num_ctx` window (`MODEL_TOKEN_LIMITS`), unknown models under-fill to the small tier. Produces `Chunk` / `DocumentChunk` dataclasses with `chunk_number`, `total_chunks`, `token_count`, `source_id`, `metadata`. Chunk target size: 800–2000 tokens.

---

## Knowledge Graph: Maintenance Scripts

### `sync_knowledge_graph.py`
Core sync backend: parses YAML frontmatter, extracts WikiLinks (typed and untyped), generates embeddings, upserts to Weaviate. Handles schema migration (adds `typed_links` property if missing on existing collections).

### `maintain_knowledge_graph.py`
Integrity checks: orphaned nodes, broken WikiLinks, node timestamps that disagree with the source file (frontmatter `updated:` → stored `updated` property; a file without frontmatter `updated:` is never a timestamp finding — file mtime churns on every checkout, the comparison `kg_metadata_repair` deliberately excludes), WikiLinks missing from the stored `links`/`typed_links`, and required frontmatter fields (the set defined in `sync_knowledge_graph.REQUIRED_FRONTMATTER_FIELDS`) — the last check is REPORT-ONLY in both `--check` and `--fix`: KG files are user data, so the script names the exact missing fields and never rewrites the `.md`. The timestamp and cross-reference checks key every comparison by the row's stored `file_path` (duplicate H1s across files cannot be cross-flagged or damaged); `--fix` repairs the flagged rows IN PLACE (`collection.data.update`) — no deletion (a failed update leaves the row as-is, so a down embedding backend cannot lose a node), no re-embed, never inventing nodes (broken links whose target does not exist stay the broken-link report), and one failing row never aborts the rest. `--fix` / `--rebuild` are REFUSED when the resolved collection is the SHARED KG (nodes other projects contributed look like orphans from any single project root and would be deleted); `--check` stays available and writes nothing. Override — accepting that loss — with `VCO_MAINTAIN_SHARED_KG_CONSENT=1`.

### `add_temporal_metadata.py`
Backfills `valid_from` / `created` / `updated` fields in YAML frontmatter from `git log` history. Falls back to filesystem timestamps for files not in git.

### `query_temporal.py`
Point-in-time KG queries: retrieve nodes that were `active` at a given timestamp using `valid_from` / `valid_until` Weaviate filters.

### `generate-kg-summary.py`
Generates LLM summaries (Claude Sonnet through the `claude` CLI, then the KG commit reviewer's fallbacks — Kimi K3.1 Pro, GLM-5.4, DeepSeek V4.1 Flash, each only with its key — then the local model, OpenAI with your consent, the Anthropic API) for KG nodes and stores them in `knowledge/.node_formats.json`. For multi-chunk nodes, generates both whole-node and per-chunk summaries. The whole note is summarized, every stored text is strictly shorter than the note, and a note below 600 characters gets no model call (see [CONFIGURATION.md](../CONFIGURATION.md#length-and-coverage-of-a-summary)). Content hash prevents regeneration when content is unchanged.

Since v0.2.70 the orchestrator's curated seed nodes ship a **pre-built** `templates/knowledge/.node_formats.json`, materialized into a fresh project's `knowledge/.node_formats.json` on install. Because seed nodes are materialized verbatim (no install-time substitution), their `content_hash` matches the shipped sidecar, so the per-node summary call is **skipped** on first install — a fresh install no longer pays the per-node LLM cost for the shipped KG. The user's own authored nodes still generate normally; the sidecar is `keep-regenerated` so the user's local additions survive bundle updates.

### `.node_formats.json` sidecar
JSON file at `knowledge/.node_formats.json`. Maps `file_path → {title, description, summary, chunk_summaries, total_chunks, generated_at, content_hash}`; `omitted` names a text that is deliberately absent, with the reason (`source_too_short` / `answer_not_shorter`), and readers then show the note's own text. Used by `hybrid_search`'s `detail` parameter: `"titles"` skips it, `"descriptions"` returns the 3-4 sentence description, `"full"` returns up to 300 chars of raw content.

A sibling **`.node_embeddings.<slot>.json`** sidecar format (per named-vector slot, e.g. `qwen3_embed` / `arctic2_embed`) is defined to let `sync_knowledge_graph.py` ingest a pre-computed node vector instead of computing one at install time — gated on a content-hash staleness check AND an active-slot match (never ingests a vector from a different embedding model). The ingest plumbing ships inert: no `.node_embeddings.*.json` is shipped yet, so installs compute embeddings as before until a future update populates the vector files.

### `detect_duplicates.py`
Semantic duplicate detection with configurable threshold (`DEFAULT_SIMILARITY_THRESHOLD = 0.95`). Three detection methods: semantic similarity (Weaviate vector distance), Levenshtein distance on filenames, title substring matching. `--auto-merge` for high-confidence cases. GUI surfaces (v0.2.102): the project page's **KG / Codegraph bindings** tab has the **Check for duplicates** action (its result lists objects the scan could not compare — `objects_missing_vector` — with the slots each does carry), and the launcher's notification bell alerts on projects whose KG may need a re-scan (a fill running/owed, or a non-empty collection with no recorded model), each with a button that runs the scan.

### `migrate_to_vocabulary.py`
Validates and auto-corrects node frontmatter against the formal vocabulary: canonical `type` values, required fields, tag format (hyphens, lowercase, UPPERCASE acronyms). Invoked by `kg-migrate` wrapper.

---

## Document Ingestion

### `documents/` folder
Files placed in `documents/` (Markdown or PDF) are indexed like `docs/`: on Edit/Write, from a CLI write (`post-bash-file-sync`), and in every `kg-sync --all` / `--all-docs`, into the Development collection with `doc_kind: document`. `python .claude/scripts/process_documents.py <file>` / `--all` run the same sync by hand.

### `process_documents.py`
Fed by that sync: a document longer than one chunk also gets a KG summary node under `knowledge/{research,concepts,tools}/` (by its `documents/<paper|reference|…>/` folder) with a generated summary, `relatedTo` links to the nearest existing nodes, and a backlink in each of them. Only the part between the `<!-- vco-document-summary -->` markers is ever rewritten; a node at that path without the markers is left alone. The summary comes from the shared summary ladder (`summary_backends.call_llm`, the one `generate-kg-summary.py` uses); the whole document is sent and the summary is shorter than it, by the same rules as a note's; when no tier answers, no node is written or refreshed. A locked summary node is not refreshed, and no backlink goes into a locked, `scope: shared` or curated (shipped) node.

---

## Cross-Cutting Notes

### RL reranking integration (transparent)
`hybrid_search` and `semantic_graph_search` optionally rerank results via the RL server (`claude_mcp_servers/rl_reranker`, a container the launcher builds from the checkout) resolved from `RL_SERVER_URL` / `RL_SERVER_PORT`. When neither is set or the server is unreachable, the RL client is in disabled mode and Weaviate-order top-k is returned unchanged (`rl_used: false` on the event). The over-fetch multiplier fetches more than the requested limit from Weaviate before passing candidates to the RL ranker.

#### Per-project online learning, opt-in (v0.2.106)

RL scoring's default **follows the bundled weights** (owner ruling 2026-11-12): with nothing chosen it is on only when a trained model is bundled for the active embedding profile, and off otherwise; none ships yet, so it is **off by default** today. The user's choice always wins, on or off: **per project** (launcher → Modules → RL Reranker) or the host-wide default on the MCP dashboard. The one decision is `vco_lib/rl_scoring_default.py`; an unreadable bundled-weights manifest or an unknown profile counts as off. Off means no call to the container at all: no rerank and no citation event sent to it; the search order is unchanged. When the project's toggle cannot be read (hub down, no project config), it is treated as off. **Global model — three choices per user** (owner ruling 2026-12-13): VCO distributes ONE global model per embedding profile (the bundled checkpoint; none ships yet), and each user may (1) keep it as it is ("Use the shipped weights" with online training off, or "Use global model" while they have no global model of their own — the container then seeds this machine's global slot from the shipped checkpoint), (2) train it from all their own projects (`/global/retrain` — "Offline training pass on current model", or "Shipped weights + offline pass on top", ONE request with `base: "bundled"` that is refused before any change when nothing ships), or (3) tune per project (online learning, the default). Every project reranks only while its own gate passes on whatever model it uses, and a global model trained on a machine never leaves it. The global weights VCO SHIPS are a separate rule: they need events from at least 3 distinct users (`ranking_metrics.MIN_GLOBAL_USERS`) and a passing leave-one-user-out evaluation (`training/transfer.py louo`), and the offline `ship` step refuses without both. (From 2026-12-11 to the 2026-12-13 ruling `/global/retrain` refused with 409 on that rule, and the chained GUI button reset the project's model before failing.)

When it is on, each project trains its **own** model online from its own citation events (`claude_mcp_servers/rl_reranker/online_learning.py`):

- **Start.** A new project starts at exactly its plain search order: the container answers `/cache_nodes` with `serving: "search_order"` and the client keeps its order (a healthy answer, not a fallback; the client then skips the call for a minute). The project's own network starts as exact cosine (the `v2r` architecture: cosine plus a learned residual whose last layer starts at zero), so training moves away from cosine only as far as the citations push it.
- **Training.** Every 32 citation events a round runs off the event loop: up to 16 AdamW steps of 8 queries with the offline trainer's objective (`objective.batch_loss`: a listwise loss within one query; the arctic linked-slot mask applied as at serving). Only queries with a literal citation train, and only two kinds of candidate get a label: a node the agent was SHOWN (1 if cited, 0 if not) and a candidate that was NOT shown but was cited anyway (its own, weaker label kind, 0.5). A candidate neither shown nor cited was never observable and is never treated as a negative; the answer-cosine score only breaks ties. The project's model is saved under `<state>/projects/<project_id>/`, never over the base checkpoint other projects start from. A model swapped in by `/rotate_weights`, `/reset` or the global-model switch restarts the project's check.
- **Prequential record.** Each round first scores the events that arrived since the last round with the model in place — the model, plain cosine and the client's search order, NDCG@10 and the cited node's MRR@10 per query — and only then trains on them. The scores go into the project's cumulative record (six numbers, the query's exposure weight and a served flag per query, no vectors), so every query in it was scored by a model that had not trained on it. A model swap clears the record.
- **Serving gate** (owner rulings 2026-11-12 and 2026-12-11). No verdict before the record holds 300 queries and 50 whose answer names a node that plain cosine ranks in its own top 10 of the candidates (chosen a priori: below that, neither half of the evidence says much). That is when the first check happens, not when a model is served: a model that keeps the cited node where cosine does needs several hundred citing queries before its evidence can reach 10 (about 460 when it ties cosine on every one, a median of about 600 to 3,800 when the difference varies from query to query). The cut is explicit (`ranking_metrics.GATE_EXPOSURE_TOP_K` = 10), not the 3-item hook injection: while the model serves, the agent cites what the MODEL surfaced, and a citation of a node only the model put in front is the model confirming its own order, not beating cosine. From then on every round is a check of the WHOLE record. Each half of the bar has its own anytime-valid betting e-process (`ranking_metrics.gate_evidence`): for NDCG the per-query statistic is the model's NDCG@10 minus 1.02 × cosine's, for the cited node the model's MRR@10 minus cosine's plus a margin of 0.01 — the MRR half is a NON-INFERIORITY test (owner ruling 2026-12-13: the cited node may sit below cosine's by at most `ranking_metrics.MRR_NONINFERIORITY_MARGIN`, shown with confidence; a tie with an NDCG gain is served, and the offline ship decision applies the same e-value). Queries the model SERVED are weighted by an inverse-propensity correction (owner ruling 2026-12-13; per observation since the round-4 review; the rule's one home is the `exposure` module, used offline too): the served model showed each node it showed with probability 1, so each such node at plain cosine rank r, on a query showing n candidates, weighs `p_plain(n, r)` — how often the plain order shows a candidate there (`online_learning.ExposureTable`, from the plain-order queries' shown flags, floored at 0.05). A citation the model's own exposure produced therefore counts for little on every query it happens, however rarely and from however many ranks the model promotes (a shown-rate averaged over all served queries, the round-3 estimator, came out at about 1 in that common case); every other candidate and every plain-order query weighs 1, the table a round reads is the one before that round, and every weight is at most 1, so each served observation keeps the same a-priori bound as a plain one and the e-process stays a supermartingale. The model reranks its searches while BOTH e-processes are at least 1 / 0.10 = 10, and stops at the first check where one is not; otherwise the project keeps its own search order, exactly as with RL scoring off. By Ville's inequality the chance that a model which never meets a half is EVER served is at most 10%, however many checks are made — the guarantee holds exactly, not by a normal approximation (the per-check confidence bounds this replaced, 2026-12-11, could be passed by a model with rare heavy losses). The lower bounds the evidence implies and the point estimates are reported beside it but never decide. Why not a held-out window re-tested every round (the gate before that): the rlgate2 study found its passes were lucky windows — the next 2 000 queries after a passing window showed the model losing the cited node on the projects it was served for.
- **Known limits** (from the study; not addressed here). A project whose model only becomes good late is judged on its whole history, so it qualifies slowly or not at all; a long good history keeps the cumulative evidence high for a while after the model degrades. The rate of serving on the 2026-11-11 export is low (one project/profile of eight) — the honest consequence of the bar on that data.
- **Where to see it.** `GET /project_status` on the container (the routed project: `record`, `checks`, `last_check`, `served_searches`, `bar`), `/health` (`online_learning` summary), `python claude_mcp_servers/scripts/rl_doctor.py` ("per-project online learning" line, and the scoring state names a project whose model is not served), and the launcher's RL Reranker panel (the `rl_online_state` row, migrations `db/0007_rl_online_state.sql`, `db/0008_rl_online_state_bounds.sql` and `db/0009_rl_online_state_prequential.sql`: the record's size and point estimates, the last check's two lower bounds, its number and confidence, and what the served searches got).
- **Replay.** `python -m claude_mcp_servers.rl_reranker.training.transfer replay --data <export> --profile qwen3 --out <dir>` replays each project's exported citation events in time order through this same learner and reports how many events each project needs before it is served, what served searches gained (and how many cite a node), whether they meet the bar, and how often the gate stopped serving.

### Retrieval telemetry for RL training
Every ranked-retrieval path (MCP `hybrid_search` / `semantic_graph_search` / `search_code_graph`, the pre-edit / pre-bash / subagent hook KG searches, and the `kg-search` / `code-graph-query` CLIs) emits an RL telemetry event through one chokepoint and POSTs it to the local `vct-hub`, which is the single writer of the `rl_events` table in `launcher.db`. The legacy JSONL sink under `~/.claude/retrieval_rl_data/` is frozen and no longer written. What each event carries, the dual-embedding gates, and the privacy posture are documented in [`TELEMETRY.md`](../TELEMETRY.md#rl-retrieval-telemetry--what-is-collected-and-what-it-means).

#### Retention: archive-then-delete (v0.2.91)

`rl_events` rows older than `RL_EVENTS_RETENTION_MAX_AGE_DAYS` (default 90) are pruned by `claude_mcp_servers/rl_client/rl_retention.py`, executed hub-side. Until v0.2.91 that prune deleted permanently; it now **archives before it deletes**, and there is no no-archive code path:

1. Victim rows are selected, completing whole `task_id` groups so a retrieval and its citation never separate, oldest-first and capped at `RL_EVENTS_PRUNE_MAX_TASKS_PER_PASS` groups (default 500) per batch — which is what keeps a batch from becoming a single gigabyte-scale materialization.
2. They are written to a gzip-JSONL sidecar, fsynced, and re-read to verify before anything is deleted: the row count and the SHA-256 of the bytes read back must equal what was written (v0.2.107). A failed archive of any kind aborts the batch with an error and deletes nothing.
3. Only then does the `DELETE` run — by the ids that were archived, never by a re-run of the selection — and the sidecar is published (renamed off its `.pending` suffix). Readers skip `.pending` files by construction.
4. One prune request runs up to `RL_EVENTS_PRUNE_MAX_BATCHES_PER_PASS` batches (default 20, so up to 10,000 groups a pass; v0.2.107) on the hub's blocking pool, so the hourly prune keeps up with tens of thousands of rows a day. A pass that deleted rows then hands the freed pages back to the file system when `launcher.db` uses incremental auto-vacuum — every `launcher.db` created since v0.2.107. An older file keeps its size and reuses the freed pages for new rows until one full `VACUUM` switches its mode.

Archives land in `$RL_EVENTS_ARCHIVE_DIR`, else `<VCT_STATE_DIR or ~/.vct>/rl_archive` — resolved hub-side, never from a request body, because a caller-supplied path would be an arbitrary-write surface on an authenticated localhost route and deletion authority must not depend on a caller remembering to name an archive.

Each line is in **hub-row shape**: field-for-field the `RlEventOut` the hub's `GET` returns, with `payload_json` carried verbatim as a string, so an archived row round-trips byte-for-byte. Read archives back with `python -m vco_lib.rl_archive` (or `vco_lib.rl_archive.iter_archived_rows` in-process). It **excludes quarantined rows by default** — `include_quarantined=False`, CLI flag `--include-quarantined` — mirroring the trainer's `GET` (`rl_events_api.rs::list_events`' `include_quarantined.unwrap_or(false)`, pinned by a parity test). Archiving a quarantined row is correct, since nothing is ever dropped; serving one to a trainer by default is not, and the oldest slice archived first is exactly where a poisoned era lives. `archive_report()` reports `quarantined_rows` alongside the totals, so an operator can see both what was preserved and what a default training read actually sees.

### `KG_BASE_DIR` env var
When set, all path resolution (node writes, `kg-sync`, hook auto-sync) uses this as the project root. Enables using the same MCP server config across multiple projects — the KG collection in Weaviate is still distinguished by `KG_COLLECTION`.

### `query_logger.py`
Optional query usage logger imported by `search_knowledge.py` and `sync_knowledge_graph.py`. Logs tool invocations to JSONL. Silently skipped if import fails. Files land under `<VCT_STATE_DIR or ~/.vct>/logs/weaviate_mcp/`; set `VCT_QUERY_LOG_DIR` to relocate them (primarily a test / diagnostic override).

### Schema-Creation Gotchas (Weaviate ≤ 1.30)

These collection settings MUST be set at create time — `Reconfigure` cannot toggle them later:

- **`inverted_index_config=Configure.inverted_index(index_null_state=True)`** — required for `Filter.by_property("foo").is_none(True)` queries. Without it, Weaviate rejects with `"Nullstate must be indexed to be filterable!"`. The MCP `_stale_filter` (which excludes nodes whose `valid_until` is past) relies on this.
- **Named-vector slots: declare upfront**. Weaviate ≥ 1.31 supports `Reconfigure.NamedVectors.add()`; ≤ 1.30 does NOT. VCO ships 1.37.18 since v0.2.105 (1.28.4 before) and, from v0.2.107, supports only that pinned version: a slot missing from an existing collection is added in place (one schema `PUT`; nothing is dropped, copied or re-embedded), and a server too old to do that gets a refusal that says to update Weaviate — never a drop. VCO still declares every slot up front. Strategy: every collection declares **all three slots** (`qwen3_embed`, `ollama_embed`, `openai_embed` for KG; `codesage_embed`, `ollama_code_embed`, `openai_embed` for code-graph). Only the slot matching the active embedding profile is populated; the other two stay empty until the user switches profiles or runs a re-embed pass.
- **Date-property filters**: pass `datetime` objects (not ISO strings) to `Filter.by_property("foo").greater_than()`. The Python client serializes `datetime` to `valueDate`; ISO strings get serialized as `valueText` and Weaviate rejects.

### Embedding-Slot Discipline

Vectors emitted by model X must be stored under the slot whose name maps to X. Never cross-write — the slot name is its semantic contract. A vector produced by qwen3-embedding stored under `ollama_embed` (which is labelled for arctic) leads to silent retrieval-quality regressions when the user switches `ACTIVE_EMBEDDING`.

Enforcement: `_active_named_vector_for_kg()` in `sync_knowledge_graph.py` asserts `ACTIVE_EMBEDDING in ("qwen3", "codesage")` and refuses to run otherwise. For multi-slot writes (e.g. populating arctic + qwen3 + openai simultaneously), use the `store_knowledge_node` MCP tool — it dispatches to the right model per slot via `_get_all_kg_embeddings`.

### Cross-OS install support

`install.py` selects an embedding profile based on detected hardware:
- **GPU profile** (≥ 7.5 GB VRAM, AMD ROCm or NVIDIA CUDA detected): `qwen3-embedding:0.6b` (text) + CodeSage-Large-v2 (code, GPU service)
- **CPU profile** (no GPU): `qwen3-embedding:0.6b` (text) + jina-embeddings-v2-base-code (code, CPU via the local model server)
- **OpenAI profile** (`--openai-key`): `text-embedding-3-small` for both text and code
- **Low-resource profile** (`--low-resource` opt-in): snowflake-arctic-embed2 (text) + jina-v2-base-code (code)

Each profile sets `ACTIVE_EMBEDDING` to the corresponding identifier (`qwen3` / `qwen3` / `openai` / `arctic`). The MCP server reads `ACTIVE_EMBEDDING` to pick the named-vector slot for queries — automatic per-machine selection. (`arctic` is not a directly-recognized branch in the MCP — it routes via the negation branch to `ollama_embed`; see [§ACTIVE_EMBEDDING env var](#active_embedding-env-var).)

To switch profile post-install: drop the affected collections and re-ingest with the new profile, OR upgrade Weaviate to ≥ 1.31 and use `Reconfigure.NamedVectors.add()`.
