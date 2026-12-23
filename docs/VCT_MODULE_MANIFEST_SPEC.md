# VCT Module Manifest Specification

A **VCT module** is an independently-deployable unit the launcher can install,
configure, start, stop, update, and tier-gate. Every module ships a
`vct-module.json` at its repo root (or, for container modules, baked into the
image). The launcher reads that file, enforces the license gate, runs the
install method, registers any MCP with the consuming Claude Code client, renders
the module's GUI surfaces, and supervises its runtime — with **zero
launcher-side code changes** for the common cases.

## Source of truth

The manifest contract is defined by the Rust types in
`launcher/src-tauri/vct-launcher-core/src/manifest.rs` (`ModuleManifest` and its
sub-structs), which derive `schemars::JsonSchema`. The JSON Schema at
[`docs/schemas/vct-module.schema.json`](schemas/vct-module.schema.json) is
exported from those types and is the artifact publishers validate against.

The `manifest-validate` CI workflow keeps the two in lockstep:

- **schema-drift** — `export-schema --check` fails the build unless the committed
  `docs/schemas/vct-module.schema.json` byte-matches a fresh export from
  `manifest.rs`. Touching the Rust types without regenerating the schema is a red.
- **validate-manifest** — every committed paid-module fixture round-trips through
  `ModuleManifest::from_json` in strict mode.
- **integration tests** — `cargo test -p vct-launcher-core --test manifest_ci_gate`
  pins the parser invariants (a real fixture validates, garbage rejects, the
  schema includes/excludes the right variants).

**Strict in CI, lenient in production.** CI sets `VCT_LAUNCHER_STRICT_MANIFEST=1`
so unknown enum variants (e.g. a future GUI control kind) fail at PR time. A
shipped launcher instead maps unknown control kinds to an `Unsupported` variant
and renders a placeholder — forward-compat so an older launcher tolerates a
newer paid-module manifest rather than refusing to install it.

When this document and the schema disagree, the schema (and the Rust types
behind it) win. This spec describes the same contract in prose.

---

## 1. Top-level shape

```jsonc
{
  "manifest_version": 1,
  "id": "vct-example",                 // required — globally-unique module id
  "name": "Example Module",            // required — display name
  "version": "0.1.0",                  // required — strictly X.Y.Z (see below)
  "category": "paid-independent",      // required — see §2
  "install": { … },                    // required — see §5
  "runtime": { … },                    // required — see §6

  "description": "One-line summary.",
  "publisher": "VibeCoded Tools",
  "homepage": "https://…",
  "repository": "https://github.com/…",
  "icon": "icon.png",
  "tags": ["mcp", "team"],

  "compatibility": { … },              // §3
  "license": { … },                    // §4
  "requirements": { … },               // §4.1
  "secrets": [ … ],                    // §7
  "settings": [ … ],                   // §8
  "mcp_registration": { … },           // §9
  "gui": { … },                        // §10
  "db": { … },                         // §11
  "kg_collections": ["Some_Collection"], // §12
  "setup_wizard": { … },               // §13
  "upgrade": { … },                    // §13
  "uninstall": { … },                  // §13
  "telemetry": { … },                  // §14
  "provides": [ … ],
  "consumes": [ … ]
}
```

`provides` and `consumes` are opaque JSON arrays. Two `provides` shapes have a
reader:

- `{ "kind": "mcp_tools", "tool_prefix": "<mcp name>" }`, pinned against the
  MCPs VCO actually registers (§9);
- `{ "kind": "http_api", "base_url": "<url>", "description": "…" }` — the
  launcher shows it under the module in **Preferences → Modules**, with the
  URL's §15 placeholders RESOLVED (`PlaceholderCtx::resolve`), so a
  configurable port is written as a placeholder and shown as the live port
  (`vct-hub-api`: `http://127.0.0.1:{hub_port}/api/v1` is shown with the
  running hub's port). A URL still holding an unknown `{token}` after
  resolution is not shown.

The `http_api` entry is for people: programs locate the running hub through
`<VCT_ROOT>/hub.port`, never through a manifest. Other kinds are descriptive
only.

**Required fields**: `id`, `name`, `version`, `category`, `install`, `runtime`.
Everything else has a serde default. `manifest_version` defaults to `0` when
absent.

**Versions are strictly three numbers** (v0.2.100). `version` and
`compatibility.min_launcher_version` must be `X.Y.Z` — three non-negative
integers, optionally written with a leading `v` (`v1.2.0`). Pre-release or
build suffixes (`1.0.0-beta`, `1.0.0+build.5`), a fourth part (`1.0.0.1`) and
fewer than three parts (`0.2`) are **refused**: the manifest does not parse,
with an error naming the field, the value and the module
(`manifest.version: … — module '<id>'`). VCO compares versions to decide
upgrades, and a version it cannot order is rejected where it is written, not
guessed at later (`vct-launcher-core/src/version.rs` is the one parser).

**An already-installed manifest that no longer parses.** A module installed by
an older launcher (v0.2.99 or earlier) with a suffixed version keeps its files,
but its extracted `vct-module.json` stops parsing after the update. What that
does, as of v0.2.100:

- **Install / update of that module**: the launcher treats the module as having
  no usable on-disk manifest and resolves it from the module catalog (the L0
  entry, read from the launcher's cached catalog). If the catalog lists the
  module, the catalog's published version is installed — with the scope the
  catalog declares, since the unreadable on-disk manifest can no longer supply
  its own. If the catalog does not list it (a community module, or an empty
  cache while offline), the install stops with the catalog error ("visit the
  Modules tab or call refresh_module_catalog first").
- **Modules tab**: a module still installed but no longer in the catalog shows
  in the parse-error banner at the top of the tab, naming the module, the file
  and the parser's message (also logged to `launcher_errors.jsonl`). A module
  the catalog still lists renders from the catalog entry.
- **Per-module GUI panels and log paths** read from that manifest are skipped
  (logged as a parse error) until it parses again.

The fix is the module author's: publish the same release with a plain
`X.Y.Z` version (for example `1.0.1` instead of `1.0.0-beta`), or, for a
module you maintain locally, edit `version` in its `vct-module.json` to
`X.Y.Z` and reinstall it.

The parser is permissive about **unknown top-level fields** (forward
compatibility) but strict about **required ones** and about **enumerated values**
(category, install method, install scope) — an unrecognized enum value is
rejected early with a clear error rather than surfacing deep in the install flow.

**Author comment convention**: top-level keys starting with `_` (e.g.
`_notes`, `_gui_doc`) are ignored by the parser — use them for manifest-author
notes instead of JSON comments (which are not valid JSON). `CommandSpec` entries
accept a `_note` field for the same purpose.

---

## 2. `category`

One of (kebab-case on the wire):

| Value | Meaning |
|---|---|
| `core` | Ships with the orchestrator clone (KG MCP, Code Graph, etc.). |
| `paid-orchestrator` | Unlocked by the user's orchestrator tier. |
| `paid-independent` | Standalone product with its own license variants. |
| `community` | User-contributed. |

---

## 3. `compatibility`

```jsonc
"compatibility": {
  "hosts": ["base", "mao"],          // host types this module attaches to
  "min_launcher_version": "1.0.0"    // optional
}
```

`hosts` gates which project types can install the module. Both fields default
(empty `hosts`, `null` min version) when the block is omitted.
`min_launcher_version`, when present, follows the same strict `X.Y.Z` rule as
`version` (§1).

---

## 4. `license`

```jsonc
"license": {
  "required": false,                 // true → license gate enforced
  "type": "AGPL-3.0-or-later",       // SPDX identifier (optional)
  "variant_ids": [],                 // LemonSqueezy variant ids that unlock it
  "min_orchestrator_tier": "free",   // unlocked if orch tier >= this
  "trial_days": 0                    // N = first N days unlocked
}
```

A `paid-orchestrator` module typically leaves `variant_ids` empty and gates on
`min_orchestrator_tier: "pro"`. A `paid-independent` product lists its
`variant_ids`. Client-side gates are advisory — real enforcement is server-side:
for `container_pull` modules the pull-token gateway re-validates the user's
validated-tier JWT on every artifact request, so an un-licensed user cannot
obtain the image at all.

### 4.1 `requirements`

```jsonc
"requirements": {
  "os": ["linux", "macos", "windows"],
  "python": ">=3.11",                // null if no python component
  "node": null,
  "memory_mb": 128,
  "disk_mb": 50,
  "network": ["https://*.supabase.co"],
  "gpu": false,                      // true → GPU strictly required
  "depends_on": []                   // other module ids this one needs
}
```

All fields default; the whole block is optional.

`depends_on` is enforced (v0.2.97). The launcher refuses to **install**,
**update** or **enable** a module while any id it lists is missing for that
project. The error message names each missing module, and nothing is
installed on the user's behalf. A dependency counts as present when it is a
bundled core module (`launcher/bundled_manifests/`, always installed) or has
an install row — per-project or global — whose status is `installed`,
`running` or `stopped`. One home: `vct_launcher_core::module_deps`.
`validate-manifest` requires every listed id to be a **known** module: a
bundled one, another manifest validated in the same run, or one named with
`--known-module <id>` (a module published only in the catalog).

---

## 5. `install`

```jsonc
"install": {
  "method": "container_pull",        // required — see below
  "install_dir": "{VCT_MODULES}/{MODULE_ID}",
  "scope": "per_project",            // "per_project" (default) | "global"
  "source": "https://…",             // git url for git_clone
  "ref": "v0.1.0",                   // tag/branch/commit
  "post_install": [ { "cmd": "…", "cwd": "…", "timeout_s": 120 } ],
  "container": { … }                 // required when method = container_pull
}
```

### `method`

| Value | Behaviour |
|---|---|
| `git_clone` | Clone `source` at `ref` into `install_dir`. |
| `local` | Use an existing directory at `install_dir` (dev / orchestrator-core). |
| `container_pull` | Pull a private-registry image via a short-lived signed pull-token. Requires the `container` block. |

`tarball` / `pypi` / `npm` are **not** valid values — a manifest declaring one
fails to deserialize with a clean serde error.

### `scope`

- `per_project` (default) — one install row + one container **per project**. The
  container name follows `runtime.container_name_template` with `{project_slug}`
  substituted.
- `global` — exactly one install row per machine (`project_id IS NULL`) and one
  container named after the bare module id (no slug suffix). Per-project
  personalization happens inside the container via request headers (e.g. a
  global reranker reads `X-VCT-Project-ID`). Setting `kg_collections` (§12) on a
  global module grants every project a default KG-access row at install time.

### `container` (required for `container_pull`)

```jsonc
"container": {
  "image": "ghcr.io/publisher/vct-example",   // WITHOUT tag
  "tag_from_version": true,                    // tag = manifest.version
  "registry": "ghcr.io",                       // inferred from image if absent
  "pull_token_endpoint": "https://…/artifact-url",
  "pull_token_method": "POST",
  "rotate_weights": false,
  "rotate_weights_endpoint": "https://…/latest-weights"
}
```

The installer POSTs the user's validated-tier JWT to `pull_token_endpoint`,
receives `{ image, tag, pull_token, expires_at }` (TTL ~15 min, single-use),
then runs `podman pull` / `docker pull` with the token env-injected (never
written to disk). When `tag_from_version` is false, the tag comes from
`install.ref` (allows floating-tag pulls during early beta). `rotate_weights` +
`rotate_weights_endpoint` let the launcher's daily poller refresh model weights
independently of image-version pulls.

---

## 6. `runtime`

```jsonc
"runtime": {
  "type": "container",               // required — see below
  "command": "",                     // executable for mcp_stdio / cli; EMPTY for container/service
  "args": [],
  "platform_command": { "windows": "…" },
  "cwd": null,
  "env_from_secrets": ["SOME_TOKEN"],
  "env_from_settings": ["SOME_SETTING"],
  "env_fixed": { "MODE": "prod" },
  "health_check": { "type": "http_get", "url": "…", "timeout_s": 5, "interval_s": 30 },
  "auto_restart": true,
  "log_file": "{VCT_LOGS}/{MODULE_ID}.log"
}
```

`type` is one of `mcp_stdio` | `mcp_http` | `service` | `cli` | `container`.

`health_check` (`type`: `stdio_ping` | `http_get`, with `url` for `http_get`)
is polled by the hub (`vct-hub/src/module_health.rs`) for every module active
on the machine — the bundled core modules, enabled global installs, and enabled
per-project installs (one probe per project) — and shown as a status pill on
the module's tile in the launcher's module catalog (`Running` / `Down` /
`Status unknown`). The results are in memory and served on
`GET /api/v1/modules/catalog` (`health`, and `project_health` keyed by project
id) and `GET /api/v1/modules/{id}/status`.

- **States.** `up` — the last `GET url` answered 2xx. `down` — it ran and
  failed (refused, timed out, non-2xx; `last_error` names the URL and the
  failure). `unknown` — nothing observed: not probed yet, `stdio_ping` (the
  hub does not own an MCP's stdio — the process belongs to the Claude Code
  session), no `url`, an unresolved placeholder, or a refused URL, with the
  reason in `last_error`. Unknown is never shown as down. When the launcher
  cannot reach the hub, a tile that has already shown a status reads unknown
  ("could not be refreshed"); until the hub has answered once, the tiles show
  no status at all.
- **Schedule.** Every `interval_s` (clamped to 5 s – 1 h), each probe bounded
  by `timeout_s` (clamped to 1 – 30 s) and run on its own task, so a slow module
  never delays another. The target list is rebuilt from the manifests and
  `launcher.db` every minute. `VCT_HUB_MODULE_HEALTH=0` (or `false`, `no`,
  `off`) in the hub's environment turns the poller off
  (`docs/CONFIGURATION.md`).
- **Hosts.** Only loopback is contacted (`localhost`, `127.0.0.0/8`, `::1`),
  with no redirects and no proxy. A `container` / `service` module may name
  its container port on any host: the probe goes to the loopback port that
  `runtime.ports` maps it to. Anything else is refused (logged once, shown as
  unknown). A URL naming a core service's port (`{weaviate_port}`,
  `{ollama_port}`, `{code_embed_port}`) whose `service_endpoints` row is on
  another host (an adopted Weaviate on a LAN machine) is not probed
  and reads unknown ("runs on another host") — probing this machine's port
  would report a healthy remote service as down.
- **Placeholders.** `{RL_SERVER_PORT}` and `{project_slug}` resolve to the
  instance's allocated port and slug (a per-project URL), plus the §15 tokens.
  A `url` that names a port the user can change must use a placeholder, not
  the default spelled out: the bundled `vct-hub-api` writes
  `http://127.0.0.1:{hub_port}/api/v1/health` and `vct-code-embedding`
  `http://localhost:{code_embed_port}/health`, so a moved hub or service is
  probed where it is. A port with no placeholder is probed where the manifest
  says: if the service has moved, its pill reads down with that URL in the
  reason.

**Container / service modules must leave `command` empty** — a non-empty
`command` overrides the image's baked ENTRYPOINT and has historically caused the
CMD to argparse-fail (the container CMD landing appended to a `podman run …`
line). Empty `command` = declarative form: the image ENTRYPOINT runs unmolested.

### Container runtime fields

Meaningful only when `type == "container"` — the supervisor
(`vct-hub::module_supervisor`) ignores them for other runtime types:

```jsonc
"container_name_template": "vct-example-{project_slug}",   // {project_slug} only, or {module_id} for global singletons
"image_ref": "{install.container.image}:{install.container.tag}",
"ports": [ { "host": "{RL_SERVER_PORT}", "container": 8080, "bind": "127.0.0.1" } ],
"volumes": [ { "host": "…", "container": "…", "mode": "rw" } ],
"env_derived": { "PORT": "{RL_SERVER_PORT}" },             // placeholder-substituted at start; distinct from literal env_fixed
"log_path_template": "…",
"min_gpu_vram_gb": 4.0,             // per-module VRAM threshold for GPU-mode decision
"gpu_optional": true,              // true → runs on CPU (degraded) when no qualifying GPU
"gpu_image_variants": { "cpu": "0.1.0-cpu", "cuda": "0.1.0-cuda", "rocm": "0.1.0-rocm" },
"image_user": { "uid": 1000, "gid": 1000 }  // the image's non-root USER (v0.2.106)
```

`image_user` (v0.2.106) names the numeric user the image's process runs as.
When set, both start paths map the HOST user onto it, so the container can
write its bind-mounted `volumes` and the host user owns what it writes:

| Engine | Argument | Effect |
|---|---|---|
| podman ≥ 4.3 (Linux rootless, the podman machine on macOS / Windows) | `--userns=keep-id:uid=<uid>,gid=<gid>` | the host user becomes the image user; the process keeps the image's uid |
| podman < 4.3 (e.g. Ubuntu 22.04's 3.4), or a podman whose `--version` cannot be read | `--userns=keep-id` + `--user <host uid>:<host gid>` | `keep-id:uid=` does not exist before 4.3 (podman refuses the run), so the process runs as the host user, who owns the mounts; the image's own files must be world-readable, as for docker below |
| docker on Linux | `--user <host uid>:<host gid>` | same contract as the podman < 4.3 row |
| Docker Desktop (macOS / Windows) | nothing | its file sharing maps ownership |

The podman version is read once per launcher / hub process (`podman --version`,
the client only). An unknown version takes the < 4.3 row because it works on
every podman. Without `image_user` none of these arguments is added.

`ports[].bind` defaults to `127.0.0.1` so per-project containers are never
exposed to the LAN by accident. When `gpu_image_variants` is present, the
launcher reads the GPU-mode decision and picks the matching tag (Cuda → `cuda`,
Rocm → `rocm`, Cpu/Metal → `cpu`); when absent, the single tag from
`install.container` is used. A `gpu_optional: false` module refuses to install
without a qualifying GPU and surfaces a clear error.

`container_name_template` and `image_ref` are optional on the wire — the
launcher synthesizes sensible defaults (`{module_id_safe}-{project_slug}` and
the container image ref respectively) when they are absent, so a container
module is installable without declaring every structured field.

---

## 7. `secrets`

```jsonc
"secrets": [
  {
    "key": "SUPABASE_KEY",
    "prompt": "Supabase service-role key",
    "description": "…",
    "example": "eyJ…",
    "validation": "^(sb_secret_|eyJ).{20,}",
    "required": true,
    "scope": "per-project",          // "global" | "per-project" (default) | "shared"
    "sensitive": true                // redacted in logs, masked in UI
  }
]
```

The launcher's SecretsPanel collects declared secrets and stores them in the OS
keychain (namespace `vct.{scope}.{module_id}.{key}`). Modules never read
secrets from user-visible config files. `required` defaults to `true`; `scope`
defaults to `per-project`.

Every read of a declared secret goes through ONE permission gate,
`vct_launcher_core::module_secrets_env::resolve_module_secret`: the launcher's
per-(scope, key, requester) active flag (every launcher DB on the machine is
consulted; any pause wins), then a non-prompting keychain read. `shared` and
`global` secrets live at the `_user_shared_` / `_global_` keychain slots. How
a value reaches the module depends on who starts it:

- **`container` / `service` modules VCO spawns** (the hub's module supervisor,
  per-project and global, and the launcher's per-project start): the keys
  listed in `runtime.env_from_secrets` — and only those — are injected. The
  requester is the project the container serves. A machine-wide (global)
  container serves every project at once, so a per-project pause cannot be
  enforced inside it: it asks as `*`, and only a pause set for the whole
  machine withholds a secret from it. A pause set for one project holds for
  that project's own container and for its `/env` below, not for a global
  container that also serves it. A global container also cannot resolve a
  `per-project` secret. A secret that is paused, not set, unreadable (keychain
  locked or failing), listed without a `secrets[]` declaration, or named so no
  container can receive it (not an environment-variable name, or a name the
  runtime process or VCO itself sets: `PATH`, `HOME`, …, `VCT_MODULE_TOKEN`,
  `VCT_HUB_BASE_URL`) is skipped with a log line naming the key and the reason
  — never the value. If the declaration is `required`, the start is refused
  instead, with that reason, before the running container is touched (a
  restart included: its stop comes after this check). A value never
  appears in the `podman run` / `docker run` argv: the argv carries a bare
  `-e KEY`, and the value is placed only in the environment of the
  `podman`/`docker` process that VCO spawns, which copies it into the
  container. VCO writes it to no file. A global container's identity token
  (`VCT_MODULE_TOKEN`, minted by the hub at each start) is passed the same way.
  A value change applies at the module's next start.
- **`mcp_stdio` / `mcp_http` / `cli` modules**, which VCO does not spawn:
  `runtime.env_from_secrets` is not consulted. The hub's
  `GET /api/v1/projects/{id}/env` serves every declared secret of every module
  installed for the project — a per-project install, or a bundled module —
  through the same gate with that project as the requester (paused → omitted,
  never returned empty); the project's resolver
  (`vct_secrets_resolve`, `vco_lib.agent_secrets`) reads it at need. A module
  installed only MACHINE-WIDE serves the project its settings (§8) but not its
  secrets: installing a module for the whole machine does not hand its secrets
  to every project.

**A property of container env, not of VCO:** once a container runs, its
environment is part of the container's configuration. `podman inspect` /
`docker inspect` (`Config.Env`) print every env value, the injected secrets
included, to anyone who can talk to that container runtime as the user (or
root). The runtime also persists the container's configuration in its own
storage. Keeping the value out of the argv removes it from `ps` and from
command logs; it does not hide it from the runtime's owner.

---

## 8. `settings`

```jsonc
"settings": [
  {
    "key": "CHANNEL_WATCH",
    "prompt": "Channels to subscribe to",
    "description": "…",
    "type": "multiselect",           // "string" (default) | "integer" | "boolean" | "multiselect" | "path"
    "default": ["messages"],
    "default_by_platform": { "windows": "…" },
    "options": ["messages", "decisions", "work_items"],
    "validation": "^…$",
    "validation_cmd": "…",
    "required": false,
    "min": 0,
    "max": 100,
    "scope": "per-project"           // "per-project" (default) | "global"
  }
]
```

User-editable via the launcher GUI; persisted in the generic `module_settings`
KV store. How a value reaches the module depends on who starts the module:

- **`container` / `service` modules VCO spawns** (the hub's module supervisor,
  per-project and global, and the launcher's per-project start): the keys
  listed in `runtime.env_from_settings` — and only those — are put in the
  container's environment (`-e KEY=VALUE`, after `env_fixed` / `env_derived`,
  so a setting overrides an author default of the same name; a global
  container's identity env still comes last). Value: the project's row (a
  per-project spawn, unless the setting is `scope: "global"`), else the
  machine-wide row, else the declared `default`; nothing when all are empty.
  One resolver: `vct_launcher_core::module_settings_env`. A value change
  applies at the module's next start.
- **`mcp_stdio` / `mcp_http` / `cli` modules**, which VCO does not spawn (Claude
  Code starts an MCP from its registration; hooks and CLIs run in the user's
  session): `runtime.env_from_settings` is not consulted. Their settings reach
  them through the hub's `GET /api/v1/projects/{id}/env`, which serves EVERY
  declared setting of every module installed for the project, listed or not
  — a per-project install, or an ENABLED machine-wide install the project's
  enable setting leaves on. The value is the project's row, else (and always,
  for a `scope: "global"` setting) the machine-wide row — the spawns'
  precedence without the default (`module_settings_env::stored_setting_value`).
  A bundled module is served its per-project rows; each of its machine-wide
  settings has its own reader (the hub reads `VCT_HUB_PORT` itself; clients
  find the hub through `hub.port`). This is not a newer mechanism
  that superseded the list — `/env` has served every declared setting since
  the launcher's first commit (2026-04-25), the same commit that introduced
  `env_from_settings`, and its source comment claiming it followed the list was
  wrong until v0.2.97.
- **Bundled modules the orchestrator starts outside the launcher** —
  `vct-code-embedding` runs as the `code_embed` service of
  `infrastructure/docker-compose.yml` (started by the install, the
  SessionStart hook `ensure-containers`, the launcher's services start and
  the hub's infra watchdog). Compose takes `CODE_EMBED_BACKEND` and the host
  port from `infrastructure/.env` / the environment and fixes
  `CODE_EMBED_DEVICE` to `auto`; the manifest's list is descriptive there
  (see the settings' bindings in `vct_launcher_core::module_setting_bindings`).

- **Scope.** A `per-project` setting has one value per project (that project's
  `module_settings` row). A `global` setting has ONE machine-wide value (the
  row with no project) — for something there is only one of per machine, e.g.
  `vct-hub-api`'s `VCT_HUB_PORT`. The module reads a `global` value itself when
  it starts, so a change takes effect on its next start.
- **Where.** Settings are edited on **Preferences → Modules → Module
  settings**, which lists the modules bundled with the launcher
  (`launcher/bundled_manifests/`) and every installed module that declares
  settings. Machine-wide values are edited directly; the page says to restart
  the module after a change (the hub, for `VCT_HUB_PORT`). Per-project values
  are edited for a project picked on the page. An installed module's
  per-project settings are offered only for projects where that module is
  installed and enabled (a per-project install, or an enabled machine-wide
  one). A module the launcher did not install but finds present is listed too:
  a server in the user's `~/.claude.json` whose files sit in (or up to three
  folders below) a directory with a `vct-module.json` naming that server in
  `mcp_registration.mcp_name` (`vct_launcher_core::registered_modules`). Its
  settings are offered and served by `/env` in the projects its server is on
  in; its secrets are not served. A setting is offered only when a reader delivers it — keyed on
  `runtime.type`: a `container` / `service` module's listed keys reach its
  container and `/env`, everything else `/env` (the page shows which); a type
  no reader serves is neither offered nor stored. A module under development —
  a manifest in `<install root>/paid-modules/` the launcher shows because
  `VCT_LAUNCHER_DEV_CATALOG_PASSTHROUGH` is set — is listed for every project;
  it has no install row, so until it is installed only its config tab reads
  the values (`/env` serves the same rows once it is).
- **One value, one home (bundled modules).** A bundled setting whose live
  value is owned by something else is shown read-only with that live value,
  where it is set, and a link to its editor when there is one. It is never
  stored a second time. Examples: `vct-kg`'s collection names come from the
  project's KG binding (Identity tab), and the code-embedding settings come
  from the service configuration (its port is changed on the Services page
  with "Move to another port"). The table
  `vct_launcher_core::module_setting_bindings` names the reader or home of
  every bundled setting, and a test fails when a new one has neither.
- **Validation.** Every write goes through one gate,
  `module_settings_schema::write_module_setting` — reached by the launcher's
  `set_module_setting` command (the `set_setting_v2` twin was retired in
  v0.2.100, so there is one caller) — which checks
  the value against its declaration — `type` (an `integer` is a JSON integer:
  never a numeric string, never `7700.0` or `7.7e3`), `min`/`max`, `options`,
  `validation` (a regex search), `required` (refuses a blank string / empty
  list) — and refuses a `global` setting sent with a project or a
  `per-project` one without. It also refuses a setting bound elsewhere, a
  setting no reader delivers, and an installed module's per-project setting
  for a project that module is not installed / enabled in. The GUI applies
  the same rules first for immediate feedback. `validation_cmd` is never run
  by a write.
- **`validation` patterns: the portable subset.** The GUI checks with
  JavaScript `RegExp` and the gate with the Rust `regex` crate; they read a
  pattern the same way only within this subset: literal characters, `.`
  (matches any character, line breaks included), `^`, `$`, `|`, `(...)` and
  `(?:...)`, the quantifiers `* + ? {n} {n,} {n,m}` and their lazy forms, and
  bracket classes `[...]` / `[^...]` with ranges; escape only `\ ^ $ . | ? *
  + ( ) [ ] { } /` (and `-` inside a class). Not in it, because the engines
  disagree or only one has them: `\d \w \s \b` and every other letter or digit
  escape (write `[0-9]`, `[A-Za-z0-9_]`), lookaround, inline flags and named
  groups (`(?=` `(?<=` `(?i)` `(?<name>`), backreferences, nested classes and
  POSIX classes (`[[:alpha:]]`), class operators (`&&` `--` `~~`), `{,n}`, and
  an unescaped `{` `}` `]`. A pattern outside the subset refuses every value,
  in the GUI and at the gate alike, naming what it uses. The shared case table
  `launcher/src-tauri/vct-launcher-core/tests/fixtures/setting_validation_cases.json`
  runs both checks.

---

## 9. `mcp_registration`

```jsonc
"mcp_registration": {
  "enabled_by_default": true,        // defaults true
  "mcp_name": "vct-example",         // name under mcpServers.{…}
  "target_projects": "all",          // "all" (default) | "none" | ["path", …]
  "scope": "user",                   // "user" (default, ~/.claude.json) | "project" (.mcp.json)
  "tool_allowlist": [
    { "tool": "render", "default_enabled": true, "description": "…" }
  ]
}
```

When present, the launcher writes the MCP into the target scope(s). The optional
`tool_allowlist` seeds per-tool default-enabled state into
`module_mcp_tool_defaults`; the hub composes the resolved allowlist from these
defaults plus per-project overrides (per-project rows always win, absent rows
fall through to `default_enabled`). On update, added tools are inserted with
their declared default, removed tools are dropped, and per-project overrides are
left in place. `default_enabled` defaults to `true`.

Declare it only for an MCP the module itself serves (an `mcp_*` runtime):
`uninstall.deregister_mcp` removes the MCP it names. A module whose tools are
served by ANOTHER module's MCP has no `mcp_registration` — it names that MCP
in `provides[].tool_prefix` instead (the bundled `vct-codegraph`, whose tools
belong to `vct-kg`'s `weaviate-kg`). Pinned for the bundled set by
`tests/test_v0297_manifest_mcp_truth.py` and its Rust twin.

---

## 10. `gui`

```jsonc
"gui": {
  "config_tab": {
    "title": "Example",
    "icon": "box",
    "route": "/modules/example/config",   // optional custom route
    "description": "…",
    "show_in_sidebar": true,
    "sections": [
      {
        "title": "Section",
        "collapsible": false,
        "initially_collapsed": false,
        "controls": [ { "kind": "checkbox", "id": "…", "label": "…", … } ]
      }
    ]
  }
}
```

The launcher renders the config tab from a **fixed widget palette** — module
authors describe *what* to show, the launcher decides *how*. Modules ship no
Svelte. Twelve control `kind`s are supported: `checkbox`, `multi_select`,
`button`, `select`, `info`, `text_input`, `number_input`, `status_display`,
`file_picker`, `link`, `info_dynamic`, `date_picker`. Every control accepts an
optional `tooltip`.

Interactive controls reference actions via an **ActionRef**, which is either a
legacy Tauri command name (a bare string) or a structured **ActionDescriptor**
that the generic dispatcher executes with no per-module Rust:

- `http` — an HTTP request to the module's container (127.0.0.1-only), with an
  optional `polling` block that turns it into a long-running pollable job.
- `chained_action` — a serial sequence of step descriptors, each step's response
  threaded into the next via `{{previous_step.<field>}}`; optional `polling`
  attaches to the final step.
- `tauri_command` — an explicit named Tauri command (structured form).

`info_dynamic` controls read live values from a `module_db` source (a SELECT
against the module's own namespaced tables via the DB surface) and render a
`fallback` string when the source is unavailable.

The orchestrator core's own root `vct-module.json` uses this same `gui.config_tab`
schema (its "Clone integrity" tab) — proof that the schema generalizes beyond
paid modules; both go through `ModuleManifest::from_json` and
`get_module_nav_items`.

---

## 11. `db`

```jsonc
"db": {
  "migrations_dir": "db/",           // relative to install_dir
  "namespace": "example"             // [a-z][a-z0-9_]* — every module table MUST be example_*
}
```

When present, the launcher applies SQL files matching `[0-9]+_*.sql` (zero-pad to
4 digits so string sort == numeric sort) from
`{install_dir}/{migrations_dir}/` at install + update time. Application is
idempotent, SHA256-tracked in the launcher's `module_db_migrations` table.

**Namespace enforcement**: every table the module creates or alters MUST be
prefixed `{namespace}_`. The launcher refuses SQL that touches tables outside the
declared namespace. FOREIGN KEY references *into* launcher-owned tables (e.g.
`projects(id)`) are allowed — the constraint governs DDL subjects, not FK
targets. Module state lives in these namespaced tables inside the single
`launcher.db`, so dashboard widgets can read module state without waking a
stopped container. Keep the block additive: once a paid module ships a `db`
block, breaking changes to it break that module's installed users on every
subsequent update.

---

## 12. `kg_collections`

```jsonc
"kg_collections": ["Example_Shared_KG"]
```

KG collections a module writes to. On an `install.scope: "global"` module, every
project gains a default KG-access row at install time. Ignored for per-project
modules. Absent or empty is equivalent (no rows inserted).

---

## 13. `setup_wizard` / `upgrade` / `uninstall`

```jsonc
"setup_wizard": {                    // runs once after first install
  "command": "…", "args": ["…"],
  "platform_command": { "windows": "…" },
  "env_from_secrets": ["…"], "env_from_settings": ["…"],
  "success_marker": "{install_dir}/.setup_complete"
},
"upgrade": {                         // on version change
  "strategy": "git_pull",            // "git_pull" | "reinstall" | "migrate"
  "pre_upgrade": [], "post_upgrade": [ { "cmd": "…" } ],
  "migration_script": null
},
"uninstall": {
  "remove_install_dir": true,
  "preserve_paths": ["{VCT_DATA}/{MODULE_ID}/"],   // survive uninstall
  "deregister_mcp": true,
  "clear_secrets": false             // false → secrets stay in the vault for reinstall
}
```

All three blocks are optional.

---

## 14. `telemetry`

Parsed as an opaque JSON value. The launcher does not currently merge per-module
telemetry declarations into its own collector — the block is reserved. See
[`TELEMETRY.md`](TELEMETRY.md) for what the launcher and the RL retrieval
reranker actually collect.

---

## 15. Placeholder resolution

Strings in `install`, `runtime`, `setup_wizard`, and `uninstall` may contain
placeholders the launcher expands at runtime:

| Placeholder | Resolves to |
|---|---|
| `{VCT_ROOT}` | The VCT root dir (platform-appropriate). |
| `{VCT_MODULES}` | Module install root. |
| `{VCT_DATA}` | Module data root. |
| `{VCT_LOGS}` | Log root. |
| `{install_dir}` | Resolved `install.install_dir`. |
| `{MODULE_ID}` | The module's `id`. |
| `{project_slug}` | The active project's slug (container-name / port templates). |
| `{project_id}` | The active project's UUID. |
| `{hub_port}` | The port the running vct-hub listens on: `<VCT_ROOT>/hub.port` (written by the hub after binding), else `$VCT_HUB_PORT`, else `7700`. Resolved when the string is resolved (`vct_launcher_core::services::hub_port`), so a changed `VCT_HUB_PORT` setting — or a hub that walked past a taken port — is followed without editing the manifest. |
| `{weaviate_port}` / `{ollama_port}` / `{code_embed_port}` | The host port of that core service as the launcher resolves it for every project's env and the hub's `/config`: the service's row in the launcher.db `service_endpoints` table (v0.2.97; mode + endpoint + container identity, written only by `vco_lib/service_endpoints.py`), else the compiled defaults `8081` / `11435` / `11440`. Resolved when the string is resolved (`vct_launcher_core::services::service_endpoints`), so a service moved off its default port is probed where it is. Since v0.2.111 those ports are published on `127.0.0.1` only (unless the user opts in to `0.0.0.0`, launcher preference `network.bind_host`): a host-side probe (`http://localhost:{code_embed_port}/health`) is unaffected, but a module CONTAINER that dials `host.containers.internal:{weaviate_port}` / `{local_models_url}` reaches nothing on Linux until the user opts in, and the local model server answers 401 without its API key (only `/health` is public) — VCO does not hand that key to module containers. |
| `{active_embedding}` | The one global embedding profile (`qwen3`, `arctic`, `openai`, …): launcher.db `app_state[embedding.active_profile]`, else the profile of the hardware-picked text model, else `qwen3` (`vct_launcher_core::active_embedding`). Resolved when the container is spawned; the hub re-spawns a running global container whose resolved `env_fixed` / `env_derived` no longer match (checked every minute), so a profile changed in Preferences reaches the container without a manual restart. The RL reranker writes `"ACTIVE_EMBEDDING": "{active_embedding}"`. |
| `{RL_SERVER_PORT}` | The container's host port: the per-project allocation for a per-project install, the machine-wide `GLOBAL_RL_PORT` (11450) for a global one. A global module that the hub's `/config` reports as `rl_server_port` must publish on it (`runtime.ports[].host`). |

---

## 16. Validate a manifest locally

```bash
# Node.js (ajv)
npx ajv-cli validate -s docs/schemas/vct-module.schema.json -d path/to/vct-module.json

# Python (jsonschema)
python -c "
import json, jsonschema, pathlib
schema = json.loads(pathlib.Path('docs/schemas/vct-module.schema.json').read_text())
manifest = json.loads(pathlib.Path('path/to/vct-module.json').read_text())
jsonschema.validate(manifest, schema)
print('valid')
"
```

The install-time sanitizer `vco_lib/manifest_validation.py` adds a defence layer
on top of schema validation (required keys, container-as-CMD indicators,
scope/container-name coherence) and is CLI-invocable from the launcher.

See [`PAID_MODULE_DEV_CHECKLIST.md`](PAID_MODULE_DEV_CHECKLIST.md) for the
end-to-end publisher flow and `docs/publisher-ci/` for the reusable validators.
