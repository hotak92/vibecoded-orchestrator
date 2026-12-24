# External API Contract

This page is the single, authoritative declaration of what
`vibecoded-orchestrator` guarantees to **external importers** — code that lives
outside this repository (a MAO runtime, a partner integration, a private module)
and imports or invokes VCO surfaces. Anything not declared here is internal and
may change without notice.

## Contract version — discover it at hub `/api/v1/health`

The contract version is published as the additive JSON key
`api_contract_version` on the hub's unauthenticated health route:

```
GET http://127.0.0.1:<hub-port>/api/v1/health
→ {"status":"ok","service":"vct-hub","version":"<x.y.z>",
   "build_fingerprint":"<x.y.z>+<sha>"|null,
   "api_contract_version":1}
```

- The number is an **integer**. It is currently `1`.
- It covers **exactly** the surface declared on this page.
- A **backward-incompatible change to ANY declared surface bumps it**, and the
  new value is discovered at the route above. Consumers that need compatibility
  should read it before relying on a declared surface.
- The route keeps its pre-existing keys (`status`, `service`, `version`,
  `build_fingerprint`) and stays unauthenticated; `api_contract_version` is an
  addition, never a replacement.
- It is **independent of** `RESOLVER_PROTOCOL_VERSION` (which versions only the
  `/config` JSON schema — see below) and of the access-check protocol. Those
  are separate contracts with their own version numbers; this page's version is
  the umbrella for external importers.

## Stable for external importers (Python: `vco_lib`)

Three `vco_lib` modules are stable for external importers. Their documented
public names — the module docstring, the `__all__` list, public functions and
CLIs, and the documented JSON fields — are the contract. **Semantic stability
applies to those documented public names only; private names (a leading
underscore) are not part of the contract** and may change at any time.

### `vco_lib.project_config` — per-project config resolver client

Talks to the hub's `GET /api/v1/projects/{id}/config` and returns a typed
`ProjectConfig`. Stable public surface (`__all__`):

- `resolve(project_root) -> ProjectConfig` and
  `resolve_field(project_root, key)` — the two entry points.
- `ProjectConfig` and its public attributes (`project_id`, `project_path`,
  `project_slug`, `project_display_name`, `code_graph_project`,
  `code_graph_collection_prefix`, `kg_collection`, `shared_kg_collection`,
  `development_collection`, `active_embedding`, `embedding_models`,
  `kg_access_list`, `codegraph_access_list`, `weaviate_url`, `ollama_url`,
  `grpc_port`, `shared_kg_write_disabled`, `shared_kg_read_disabled`,
  `retrieval_tuning`, `schema_version`, …); the nested `EmbeddingModels`,
  `RetrievalTuning` and `ExtraCodegraphPath` dataclasses.
  `RetrievalTuning` gained `kg_tier_min_arctic` / `kg_tier_single_chunk_arctic` /
  `kg_tier_three_chunks_arctic` / `kg_tier_full_arctic` in v0.2.114 (additive,
  after the original five fields, with defaults). Its `code_graph_score_floor`
  is deprecated and inert since v0.2.114: superseded by the code-graph
  post-rerank floor (`VCO_CODE_GRAPH_POST_RERANK_FLOOR`), always `0.35`, kept
  so this contract does not break.
- The exception hierarchy rooted at `ResolverError`: `HubUnreachable`
  (`HubNotRunning`, `HubNotResponding`), `Unauthorized`, `ServiceMisconfigured`,
  `ProjectNotFound`, `FieldNotFound`, `Forbidden`.
- `claude_session_dir_for(workspace_path)` and `hub_post_json(...)`.
- Constants: `DEFAULT_HUB_PORT`, `HUB_DISCOVERY_TTL_SECONDS`,
  `SECRET_READ_TIMEOUT_SECONDS`, and `RESOLVER_PROTOCOL_VERSION`.
- `RESOLVER_PROTOCOL_VERSION` versions the `/config` JSON schema, mirrored in
  `launcher/src-tauri/vct-hub/src/config_api.rs`. It is a **separate**
  protocol from `api_contract_version`; do not use it as the umbrella version.
  A change to the `/config` schema that breaks a `ProjectConfig` field is still
  a backward-incompatible change to a surface declared here, so it also bumps
  `api_contract_version`.

### `vco_lib.service_endpoints` — service endpoint registry

Reads and writes the launcher DB `service_endpoints` table and resolves the
Weaviate / local-models / code-embed URLs. Stable public surface (`__all__`),
by role:

- **Readers / resolvers**: `read_rows`, `read_row`, `load_rows`, the
  `machine_*` resolvers (`machine_url`, `machine_weaviate_url`,
  `machine_local_models_url` (with `machine_ollama_url` kept as a permanent
  alias), `machine_code_embed_url`, `machine_port`,
  `machine_grpc_port`, `machine_service_urls`), `urls_from_rows`,
  `transport_env`, `pin_process_env`, `port_of_url`, `weaviate_port_for_url`,
  `render_url`, `render_port`, `render_grpc_port`, `describe`.
- **Writers / change chain**: `write_rows`, `commit_rows`, `apply_change`,
  `keep_recorded_mount`, `rows_digest`, `propagated_digest`,
  `mark_rows_pending`.
- **Types / constants**: `EndpointRow`, `WriteResult`, `ApplyChangeReport`,
  `InvalidEndpointRow`, `ServiceRegistryUnavailable`, `DEFAULT_HOST`,
  `DEFAULT_SCHEME`, `DEFAULT_PORTS`, `DEFAULT_WEAVIATE_GRPC_PORT`, `SERVICES`,
  `MODES`, `SOURCES`, `SERVICE_INPUT_ALIASES`, `RETIRED_*`, `ROWS_PENDING_ENV`,
  `PROPAGATED_DIGEST_KEY`, `current_service_name`, `awaits_choice`, `plan`,
  `plan_shell_lines`, `validate_row`, `warn_absent`.
- The **CLI** `python -m vco_lib.service_endpoints <subcommand>` is stable:
  `show`, `resolve`, `plan`, `candidates`, `adopt`, `use-vco-copy`, `move`,
  `hand-to-vco`, `reconcile`.

### `vco_lib.gateway_client` — model-gateway GET client

One home for "GET a JSON route of the running model gateway". Stable public
surface (`__all__`):

- `get_json(route, *, timeout_s, query=None) -> dict` — never raises; returns
  `{"ok": True, "port": <int>, "payload": <decoded JSON>}` or
  `{"ok": False, "reason": <word>, "message": <text>}`.
- `failure(reason, message) -> dict` — the failure-envelope builder.
- The reason words: `REASON_NO_TOKEN`, `REASON_UNREACHABLE`,
  `REASON_UNAUTHORISED`, `REASON_BAD_ANSWER`, `REASON_OUTDATED`,
  `REASON_BROKEN_INSTALL`.
- `REINSTALL_HINT`.

### Everything else in `vco_lib` is internal

All other `vco_lib` modules — **including `vco_lib.local_model_server`** — are
internal unless a future revision of this page separately declares them. An
external importer that reaches into an undeclared module is unsupported and its
changes are not gated by `api_contract_version`.

## Stable CLI oracles

Two command-line tools are stable observables for external callers. Their
invocation, I/O channels and exit codes are the contract; their internal rule
text (reason prose) is **not** pinned.

### `python -m vco_lib.wait_guard [mode]`

The wait-loop / polling guard, run as a Claude Code hook wrapper.

- **Invocation**: `python -m vco_lib.wait_guard [mode]`. `mode` defaults to
  `pretooluse`; the other documented mode is `record-expansion`.
- **stdin**: a JSON hook payload. Empty/whitespace stdin is treated as `{}`.
- **stdout**: nothing when the call is allowed. On a positive deny, exactly one
  JSON object:
  `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "<reason>"}}`.
- **stderr**: one `[wait-guard] …` line per deny (so the denial is visible in
  the transcript), and `[wait-guard] internal error (allowing): …` when the
  guard itself fails.
- **exit code**: **always `0`** — allow, deny, empty stdin and unreadable input
  alike (`main()` returns `0` on every path). The guard denies through the JSON
  envelope, never through the process exit code.

### `.claude/scripts/bash_security.py` (source `templates/scripts/bash_security.py`)

The Bash/PowerShell command security scanner.

- **Invocation**:
  - `python bash_security.py "<command>"` — the argv after the script is joined
    with single spaces into the command string.
  - `echo "<command>" | python bash_security.py` — read from stdin.
  - `python bash_security.py --shell powershell "<command>"` (or stdin) — runs
    the PowerShell rule set first, then the Bash set.
- **stdout**: normally empty. Two informational options write to stdout:
  - `--credential-file-globs` — one glob per line, then exit `0`.
  - `--data-heredoc` — when stdin is a pure data here-doc write, prints the
    opener line (no trailing newline); otherwise prints nothing and exits `1`.
- **stderr**: on a block, `BLOCKED: <reason>` followed by
  `Command: <command[:120]>`.
- **exit codes**:
  - `0` — safe / allowed (also the success code of both informational
    options). An empty command is `0`.
  - `2` — blocked (reason on stderr).
  - `1` — `--data-heredoc` and the stdin is not a pure data here-doc write (or
    stdin is not decodable UTF-8).
- The command is scanned as **text**; it is never executed.

## What is intentionally not in this contract

- `x-vco-tag` and other candidate hub headers are not part of the contract.
- MAO security-rule ports, licence grants, native-GPU paths and GUI surfaces are
  not declared here.
- The private (`_`-prefixed) names of any module, and any module absent from the
  "Stable for external importers" list above.