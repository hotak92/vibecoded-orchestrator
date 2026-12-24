# VCT Secrets Primitive — Design

A unified primitive for per-project secrets, replacing ad-hoc mixes of
per-service wrapper scripts, flat global token files, and `.env` files
scattered across multiple projects on one machine.

This doc covers the whole primitive: the **canonical three-tier
resolution chain** (hub → file store → project `.env`, below), the bash
`vct` CLI shipped under `tools/vct-secrets/` (the file-store tier's
management surface), and the integration patterns around them.

---

## Motivation

Secret handling in a multi-project setup tends to fragment:

| Pattern | Example | Problem |
|---|---|---|
| Per-service wrapper script | `~/.secrets/search-mcp-wrapper.sh`, `git-credential-vct` | One script per service, hand-rolled. Doesn't scale. |
| Flat global secret file | `~/.secrets/openai_api_key`, `~/.secrets/github_pat` | No project isolation — one OpenAI key for every project on the box. |
| Per-project `.env` files | `proj/.env`, `proj/.env.secrets` | Risk of accidental git commit. Duplicated across projects. No rotation workflow. |
| Shell-substituted inline secret | `curl -H "Authorization: Bearer $(cat ~/.secrets/token)"` | Blocked by some sandboxes (e.g. Claude Code) that treat `$(...)` substitution as exfiltration. |

Project-scoped isolation is the goal: each project sees only the secrets
it owns; shared secrets (e.g. one GitHub PAT for all of your repos) are
explicitly opt-in via a `shared/` namespace.

---

## Canonical resolution chain — three tiers

Every sanctioned resolver walks the SAME chain, in this order:

1. **vct-hub (tier 1, keychain-backed)** — `GET
   /api/v1/projects/{id}/env?key=NAME` against the launcher's hub.
   Values live in the OS keychain; reads are gated by the launcher's
   per-`(secret × requester)` active-flag matrix. An ungranted or
   undeclared key answers `key_not_active` — respect it, don't route
   around. A key that EXISTS but is paused for this requester answers
   the distinct code `key_paused` (v0.2.101, same 404 status and the
   same tier-1 exit 3 from `vct_secrets_resolve.sh`): the pause is a
   deliberate owner decision, so never "fix" it by storing a second
   copy — resume it in the launcher instead.
   When the hub cannot read the keychain it answers **503**, never a
   404, with one of three codes: `keychain_locked` (the login keychain
   is locked — on Linux, click **Unlock keychain** in the launcher's banner or
   use your desktop's Passwords app; on macOS, unlock it in Keychain Access;
   then retry),
   `keychain_error` (a per-key read failed),
   or `keychain_unavailable` (v0.2.102: a keychain operation timed out
   or the hub's keychain worker is stuck on an unresponsive Secret
   Service — nothing to unlock, retry after the `Retry-After` seconds
   the response carries). `keychain_locked` and `keychain_error` are
   tier-1 exit 6 from `vct_secrets_resolve.sh` / `.ps1` (each with its
   own message) and `KeychainLocked` from `vco_lib.agent_secrets`;
   `keychain_unavailable` is the retryable case below. The chain still
   falls through to tiers 2 and 3. A full-env response that hit one of
   them carries `X-VCT-Secrets-Degraded: keychain_error` or
   `keychain_unavailable`. A temporarily unavailable keychain says
   nothing about whether the key exists, so `vct get` withholds its
   `vct set` hint on it.

   **Secret store unavailable — retry, never "add the key" (v0.2.102).**
   A hub that is RUNNING but cannot answer yet is not evidence that a key
   is absent. Three shapes count as "unavailable": the hub accepted the
   connection but did not answer within the secret read timeout (or
   dropped the connection), it answered any 5xx other than
   `keychain_locked`/`keychain_error`, or it answered
   `503 keychain_unavailable`. Every resolver retries tier 1 exactly ONCE
   on these (after the hub's `Retry-After`, capped at 5 s, for
   `keychain_unavailable`), then falls through to tiers 2 and 3. When
   those miss too, the answer is the retryable "store unavailable": the
   exception `SecretStoreUnavailable` from `vco_lib.agent_secrets`
   (`KeychainUnavailable` is a subclass), exit **7** from
   `vct_secrets_resolve.sh` / `.ps1`. Neither is ever `SecretNotFound` /
   exit 3-4, and neither message tells anyone to add the key. A REFUSED
   connection (no hub running) is different: it falls through to tiers 2
   and 3 at once, without waiting or retrying, and a full miss stays
   `SecretNotFound` / exit 1. The not-found message then says the
   launcher hub is not running, so the OS keychain was not checked.

   **Timeouts.** Secret reads (`/env` and the `by-path` lookup before it)
   use a **30 s** read timeout and a 2 s connect timeout. The hub answers
   from the OS keychain, whose own per-operation wait is 10 s and which
   may run a lock probe plus one read per bucket, so a slow but working
   hub can take well over the 5 s that config reads keep. A refused
   connection still fails in milliseconds. The value lives once per
   language: `vco_lib.project_config.SECRET_READ_TIMEOUT_SECONDS`,
   `_SECRET_READ_TIMEOUT_S` in `vct_secrets_resolve.sh` (and
   `_VCT_HUB_PROBE_READ_TIMEOUT_S` in the `vct` CLI's miss probe),
   `$script:SecretReadTimeoutMs` in `vct_secrets_resolve.ps1`.
   `tests/test_secret_read_timeout_parity.py` keeps them equal.
   `VCT_RESOLVE_MAX_TIME` still caps the total time a shell/PS resolver
   invocation spends on the hub. On the hub side, a Background keychain
   read that completes after its caller stopped waiting stores its value
   in the hub's value cache, so the client's retry is answered from there.
   The model gateway serves its last good key through an unavailable
   store, whatever the key's age, and refreshes an expired key in the
   background instead of making the request wait. With no key at all it
   answers 503 with `Retry-After` and "secret store busy … retrying is
   safe".
   Hub discovery: `$VCT_HUB_PORT` / `$VCT_HUB_TOKEN` env →
   `<vct_root>/hub.port` + `hub.token` → defaults (a PROVABLY-stale
   `$VCT_HUB_TOKEN` is retried once against the on-disk token — see
   [Per-project resolver tokens](#per-project-resolver-tokens-tier-1-v0276)).
   Canonical for
   launcher-managed slots (`github_pat`, `openai_api_key`, module
   secrets, and every GUI-saved user secret).
2. **File store (tier 2)** — when the hub is unreachable, the project
   isn't registered, or the key isn't active there: `$VCT_SECRETS_DIR`
   (default `~/.vct-secrets`), `projects/<NAME>/<key>` first, then
   `shared/<key>` (see [Storage layout](#storage-layout) below — the
   `vct` CLI manages this tier). The `shared/<key>` leg is SKIPPED for a
   project holding the `.no-shared-fallback` marker
   ([Design choices](#design-choices) #1).
3. **Project `.env` (tier 3, READ-ONLY, lowest priority)** — the
   requesting project's own root `.env`. Line-oriented parse: `KEY=VALUE`
   and `export KEY=VALUE`, one matching pair of quotes stripped, NO
   variable expansion, NO command substitution, first match wins. VCO
   only ever READS this file for resolution — see the invariant below.

**Must-match triplet**: the chain is implemented three times — the bash
resolver `templates/scripts/vct_secrets_resolve.sh`, its PowerShell
sibling `templates/scripts/vct_secrets_resolve.ps1`, and the Python
helper `vco_lib/agent_secrets.py` (`get` / `exec_with_secrets`). Tier
order, fall-through rules, and the tier-3 parsing rule MUST stay
identical across all three; each carries a must-match comment naming
the other two. Change one → change all three.

**Write invariant**: VCO never writes secret values into the project tree.
Resolution is read-at-need only — no resolver, projection writer, or
bundle step persists a secret VALUE into `.claude/settings.json`,
`.claude/env`, `.vscode/settings.json`, `.env`, or any other file under
the project folder (the tree-wide invariant tests in
`launcher/src-tauri/src/commands/projects_v2.rs` and
`tests/test_config_projection_byte_identical.py` enforce this).

### Hub network posture (tier 1)

The hub binds `127.0.0.1` (loopback-only) by default, so a leaked
`hub.token` is useless from the LAN. The bind widens to `0.0.0.0`
only (a) while a hub-consuming module (a global container module such
as the RL reranker) is installed — its container reaches the hub via
`host.containers.internal`, which never maps to the host's own loopback
on any OS — or (b) when the user sets `VCT_HUB_BIND_ALL=1` explicitly.
An explicit `VCT_HUB_BIND_ALL` value wins in both directions. Every
`/api/v1/*` route stays bearer-token gated while widened. Full runbook:
`docs/TROUBLESHOOTING.md` § "Hub bind posture".

### Several keys, and a bound on the hub wait (v0.2.97)

`vct_secrets_resolve.{sh,ps1} resolve-many <project> KEY [KEY...]` resolves
several keys in ONE process, each through the same three tiers: the project is
looked up once, the hub is not asked again once it has stopped answering, and
the output is one `KEY=VALUE` line per resolved key (keys must be env-var
shaped; a value holding a line break is reported and left to the single-key
form). The exit code is 0 when every key resolved, else the single-key code of
the first that did not. `VCT_RESOLVE_MAX_TIME=<seconds>` bounds the TOTAL time
one invocation spends on the hub (connect + read, across all its requests);
unset, each request keeps its 5 s cap. The `context-size-check` hook uses both,
with a 1 s budget, so a hub that accepts and then hangs costs a session start
about a second. The single-key form and its exit codes are unchanged.

### Per-project resolver tokens (tier 1, v0.2.76)

The two per-project routes — `GET /api/v1/projects/{id}/env` and
`GET /api/v1/projects/{id}/config` — accept a **project-scoped** bearer
in addition to the global `hub.token`. On startup the hub mints one
`hub.token.<project_id>` (mode `0o600` on Unix — POSIX; on Windows the
default same-user ACL) per registered project, rotating them each start
like `hub.token` and removing files for deleted projects. A resolver
that knows its project id (it is the lookup key) presents the scoped
token, so a credential that leaks to a different local user/process reads
only that ONE project's env + config, not every project's.

The bundled resolvers already prefer the scoped token: each reads
`hub.token.<id>` first and falls back to `hub.token` when the scoped file
is absent (a project added while the hub is running, or a pre-v0.2.76
hub). `VCT_HUB_TOKEN` (env) still overrides both, so a test/dev harness
that pins it keeps a single token across every route.

**Stale env pin (v0.2.91)** — the hub rotates `hub.token` on every start,
so a shell that exported `VCT_HUB_TOKEN` before an update presents a
token the hub refuses, and the env pin wins over the (fresh) file. Since
v0.2.91 every hub client — `vct_secrets_resolve.{sh,ps1}`,
`vct_project_config.{sh,ps1}`, `vct_access_check.{sh,ps1}` +
`vco_lib/access_resolver.py` (the access-matrix gate trio, whose
fail-open-to-`write` contract is untouched — it is just reached less
often), `vco_lib/project_config.py`, the weaviate MCP's
writable-collections probe, the codegraph-resync
spawn registration, `vct-cli` (`launcher/tools/vct-cli`) and `vct`
(`tools/vct-secrets`) — reacts to a
**provable** refusal (401/403) by retrying **once** with the on-disk
token when the two provably differ, preserving each call site's
scoped-vs-global choice, and printing exactly one stderr line:

```
stale VCT_HUB_TOKEN in env overridden by on-disk hub.token — run `unset VCT_HUB_TOKEN` or open a new shell
```

This is bounded correct-resolution, not auto-heal: one extra request per
invocation, nothing restarts or loops, and the retry's answer is adopted
ONLY when it proves the on-disk token was accepted (a `2xx`, or a `404` —
which the hub answers only after its auth middleware accepted the bearer).
Any other outcome — another refusal, a `5xx`, a transport failure — leaves
the original error path, and every exit code in the contracts below,
byte-identical. `VCT_HUB_TOKEN_STRICT=1` disables the fallback so
a harness that pins a deliberately-wrong token still observes the
refusal. The decision function is
`vco_lib/project_config.py::_stale_env_token_fallback` (SSOT); the other
thirteen surfaces are mirrors, locked by
`tests/test_stale_env_token_parity_v0291.py`.

Since **v0.2.97 the global `hub.token` is REFUSED unconditionally** on
these two routes (`/env` + `/config`). A per-project scoped token is
required; a wrong-project token is always a hard `403`. (From v0.2.77 to
v0.2.96 the opt-in env flag `VCT_HUB_LEGACY_GLOBAL_ENV` re-opened the
global-token path for bespoke callers; it was removed in v0.2.97 — a hub
started with it still set logs one removal notice at startup.) The
hub lazy-mints a scoped token on the first request for a project added
while it was running, so standard installs need nothing. POSIX and
PowerShell resolvers behave identically — see the must-match triplet
above.

---

## Architecture — secret-injecting `exec` wrapper

### Core primitive

```
vct exec --project <NAME> [--secret KEY[=VAR_NAME]]... -- <command...>
```

Behaviour:

1. Look up each requested secret in the project scope, fall back to shared scope.
2. Inject resolved values into the child process environment.
3. `exec` the child command — the secret never appears in the parent shell's
   command line, history, or environment.
4. If any requested secret is missing, fail fast with exit code 2 before
   running the child.

Example:

```bash
vct exec --project myproj --secret VERCEL_TOKEN -- \
  curl -sS -H "Authorization: Bearer $VERCEL_TOKEN" \
  https://api.vercel.com/v6/deployments?limit=10
```

The `curl` subprocess sees `$VERCEL_TOKEN`. The parent shell does not.
The file `~/.vct-secrets/projects/myproj/vercel_token` is opened only by
`vct exec`, which appends a single audit-log line.

### Rename on inject

```bash
vct exec --project myproj --secret github_pat=GH_TOKEN -- gh pr list
```

Reads `~/.vct-secrets/projects/myproj/github_pat`, exposes it to the child
as `$GH_TOKEN`. Different tools expect different env var names for the
same concept (`GITHUB_TOKEN` vs `GH_TOKEN` vs `GITHUB_PERSONAL_ACCESS_TOKEN`).

### Multiple secrets

```bash
vct exec --project myproj \
  --secret VERCEL_TOKEN \
  --secret SUPABASE_SERVICE_ROLE_KEY=SUPABASE_KEY \
  -- ./deploy.sh
```

Declare each needed secret once. Missing ones fail fast before the script runs.

---

## CLI surface (complete)

```
vct list [--project NAME]
    List secret keys for a project (names only, never values).
    Omit --project to list shared secrets.

vct set (--project NAME | --shared) --key KEY  (reads value from stdin)
    Store a secret. Never takes the value on the command line.
    --project NAME writes ~/.vct-secrets/projects/<NAME>/<KEY>;
    --shared     writes ~/.vct-secrets/shared/<KEY>  — the cross-project
                 fallback tier 2 reads at step 2, and the home for a
                 machine-level credential such as a model-gateway vendor
                 key (see CONFIGURATION.md, VCT_MODEL_GATEWAY_SECRET_PROJECT).
    Both chmod 600. `--project shared` is ALIASED to --shared with a
    warning: it used to create a project literally NAMED "shared" at
    projects/shared/<KEY>, which no reader of the shared namespace
    consults — `vct doctor --fix-shared-scope` migrates such orphans.

vct get --key KEY [--project NAME] [--trusted]
    Print a secret to stdout. Requires --trusted in a TTY (tripwire
    against accidental shell-history capture) and inside Claude Code
    (CLAUDECODE set), where stdout is the chat. Use sparingly; prefer exec.
    Omit --project to resolve from the shared scope (v0.2.54).

vct exec [--project NAME] [--secret KEY[=VAR]]... [--preserve-env] -- <cmd>
    Inject + exec. Primary workflow. Never taints parent shell.
    Without --preserve-env, runs with a minimal scrubbed env.
    Omit --project to resolve from the shared scope (v0.2.54).

vct readme                                                    (v0.2.113)
    Print shared/_README.md, the doc that says what each key is for.

vct can-read --key KEY [--project NAME]                       (v0.2.54)
    Exit 0 if KEY resolves (project scope first, then shared), 1 if
    not. Prints nothing — for scripts/agents probing availability.

vct resolve --key KEY [--project NAME]                        (v0.2.54)
    Print the file path the resolver would read (project wins over
    shared). Never prints the value. Exit 2 when unresolvable.

vct revoke --project NAME --key KEY [--yes]
    Delete a secret file. Confirmation prompt unless --yes.

vct copy --from-project SRC --to-project DST --key KEY [--yes]
    Explicit cross-project copy. Audit log entry. Prompts unless --yes.

vct migrate-from-env FILE --project NAME [--dry-run]
    Read a `.env` file, import each KEY=VALUE into the project store,
    rename source to <FILE>.migrated on success.

vct doctor
    Audit dir/file permissions, fix where needed (700/600). Also
    shape-checks github_pat/github_pat.* keys (classic ghp_ 40 chars /
    fine-grained github_pat_ / App ghs_; warns on corrupted blobs and
    embedded whitespace — never prints values) (v0.2.54).

vct detect-project
    Walk up from PWD looking for a `.vct-project` marker file;
    print its content (the project name).

vct help | version
```

---

## Storage layout

```
~/.vct-secrets/
├── vct                                 # The CLI (phase 1: bash)
├── git-credential-vct                  # Git credential helper
├── projects/
│   ├── <project-name>/
│   │   ├── <key>                       (chmod 600)
│   │   └── …
│   └── …
├── shared/                             # Secrets that span projects
│   ├── github_pat
│   └── …
└── audit.log                           # Append-only JSON-lines log
```

### Resolution order (within tier 2)

This is the order INSIDE the file store — the second tier of the
[canonical three-tier chain](#canonical-resolution-chain--three-tiers)
above. For each requested `--secret KEY`, the `vct` CLI resolves:

1. `~/.vct-secrets/projects/<PROJECT>/<KEY>` — project-specific (first priority)
2. `~/.vct-secrets/shared/<KEY>` — cross-project fallback, **unless**
   `~/.vct-secrets/projects/<PROJECT>/.no-shared-fallback` exists, in which
   case step 2 is skipped entirely ([Design choices](#design-choices) #1)
3. Fail fast (exit 2, clear error message)

Project always wins, so e.g. one project's `openai_api_key` is its own,
period. (The hub-first resolvers — `vct_secrets_resolve.sh` / `.ps1` /
`agent_secrets.py` — consult the hub before this tier and the project
`.env` after it.)

### The OpenAI embedding key is per-project too (v0.2.102, OD-4 + refinement)

VCO's OpenAI embedding slot resolves TWO names, in order (owner decision
OD-4 and its 2026-10-09 refinement):

1. **`vco_openai_api_key`, project scope** — the DEDICATED name for a
   project that wants VCO to embed with its own key. Add it from the
   project's Secrets panel (the per-project tab suggests it as "VCO
   OpenAI key"); it lands in the OS keychain and answers through the
   hub's user-declared per-project bucket — or, file-store-only, via
   `vct set --project <NAME> --key vco_openai_api_key` (value on stdin).
2. **`openai_api_key`, shared scope only** — VCO's own slot (the bundled
   declaration every install resolves). A per-project `openai_api_key`
   under this name is NEVER read for VCO: the hub keeps that name
   slot-exclusive, and the 2026-09-26 ruling stands for it.

`key_paused` on either name turns the slot OFF for that requester with
one WARNING naming the Secrets panel and how to resume there (never a
route-around, never a second copy). A paused DEDICATED key keeps the slot
off even when the shared key is healthy — falling back would route around
the deliberate pause; resume the key in the panel instead. `key_not_active`
for the dedicated name falls through to the shared slot (silently — the
project simply has no dedicated key); a READ failure on the dedicated leg
(hub error, timeout, degraded keychain) also falls through, but with one
WARNING naming the failure — a read failure is not an absence. `$OPENAI_API_KEY` stays unread (no new env name) and the
project's `.env` is not a source for either name (tier 3 is excluded for
them).

### What the launcher's Secrets panel shows (v0.2.92)

The panel reads BOTH launcher-managed stores and labels each key with the
one that actually answers:

| badge | meaning |
|---|---|
| `set` | the OS keychain (tier 1) holds it and readers are ungated |
| `unset` | the keychain holds it but the launcher has it paused |
| `set — file store` | no keychain entry; `$VCT_SECRETS_DIR` (tier 2) holds it, so `vct`, `agent_secrets.get` and `vct_secrets_resolve.sh` all resolve it |
| `unknown` | a store could not be read (locked keychain, unreadable directory) — **not** the same as absent |
| `not set` | neither store has it |

The per-project **Secret refs** tab renders the same five badges from the
same probe (`get_secret_status_v2` → `badgeOf`). Before v0.2.92 it rendered
the `project_secret_refs.is_set` COLUMN instead — a snapshot written once
at registration and never revised — so it reported "set" for deleted keys
and "missing" for keys that resolve from the file store. One probe, two
surfaces: if you change the badge vocabulary, change it in `badgeOf` and
both follow.

A per-project ref's file-store probe looks in `projects/<NAME>/`, which is
that ref's own home. A key held ONLY in `shared/` therefore badges as
`not set` on that tab even though tier-2 fallback would resolve it — the
tab reports where the ref's own value is, not the full fallback chain.

Two extra badges cover the overlap: `⚠ also in file store` when both
stores hold the key and agree, and `⚠ copies differ` when they hold
DIFFERENT values. That second one is the fork this document's stores are
designed to avoid — the keychain copy wins at runtime and the file copy
becomes dead weight that misleads the next reader.

Before v0.2.92 the badge came from a keychain-only probe, so a key that
lived only in the file store displayed as **not set** while every consumer
resolved it. The panel was, in effect, inviting the user to re-type a
working key into the *other* store and create the fork.

Two consequences worth stating outright:

- **Saving from the panel writes the keychain, never the file store.** If
  a file-store copy exists, saving here creates the second copy.
- **Remove does not delete a file-store copy.** It removes the keychain
  entry and the launcher's own record; the file at
  `~/.vct-secrets/**` is yours. The confirmation dialog says so, the row
  stays visible afterwards (because the key still resolves), and a row
  that exists ONLY as a file gets no Remove button at all — use
  `vct revoke`.

### Permissions

- `~/.vct-secrets/` → `chmod 700`
- All files under it → `chmod 600`
- `vct set` enforces these on write
- `vct doctor` audits and auto-fixes

### Audit log

Every `exec` / `get` / `set` / `revoke` writes one JSON line to `audit.log`:

```json
{"ts":"2026-04-24T14:32:01Z","op":"exec","project":"myproj","secrets":["VERCEL_TOKEN"],"caller_pid":12345,"caller_cmd":"…"}
```

Never logs the value. Purpose: forensics — if a secret is suspected
leaked, who requested it recently?

### Secret value shape — the single-line write invariant

Each file in the store holds **one secret**, and the resolver reads the
**whole file** (stripping one trailing newline). So a file that holds a
MULTI-LINE BLOB — several secrets glued together, e.g. a classic PAT on line 0
plus `KEY=value` continuation lines — is read as a single multi-line
"password", which `git push` / `gh` reject silently. To prevent that, every
write boundary shape-checks the value first.

The predicate lives in ONE place — `vco_lib/secret_value_shape.py`
(`is_single_line_secret`, `classify_secret_value`) — the Python source of truth
under the A>B>C cross-language rule. The bash `vct` CLI
(`_is_single_line_secret`) and the Rust import path (`secrets_import.rs`) mirror
it, all three locked to the canonical fixture
`tests/fixtures/secret_value_shape_parity.json`.

**Accepted** (write proceeds):

- a **single-line** value (after stripping trailing whitespace/newlines, no
  interior `\n` / `\r`), OR
- a recognised **legitimate multi-line secret** — currently the PEM / OpenSSH
  family: first non-empty line `-----BEGIN … (PRIVATE KEY|CERTIFICATE|PUBLIC
  KEY)-----` and last non-empty line the matching `-----END …-----`. This
  allowlist is a named, extensible set; a PEM key is accepted WITHOUT needing
  any opt-in flag.

**Rejected** (the write is refused; `vct set` points at `--allow-multiline` or
`vct recover-blob`):

- a multi-line value that is NOT an allowlisted format and has a **blob
  signature** — any post-first-line matching `(export )?KEY=` anchored at
  **column 0** (reason `blob_key_eq_continuation`). The column-0 anchor
  deliberately does not fire on indented JSON/YAML continuations or PEM base64
  body lines;
- any other multi-line value (reason `embedded_newline`);
- a value containing an embedded control character (reason `control_char`);
- a `github_pat`-named value of length ≥ 200 (reason `github_pat_over_200`) —
  the "concatenated writes" heuristic.

`vct set --allow-multiline` is an explicit escape hatch for a multi-line format
the allowlist does not yet recognise; it still refuses control chars and
over-long `github_pat` values.

**Corruption taxonomy** (`classify_secret_value` → the doctor + recovery branch
on it):

| Tag | Meaning | Fix |
|---|---|---|
| `ok` | single well-formed value | none |
| `legit_multiline` | PEM / cert / OpenSSH key | none — never flagged |
| `blob` | multi-secret concatenation (multi-line / column-0 `KEY=` lines) | `vct recover-blob` splits it (backs up first, recovers **every** embedded line, collision-safe) |
| `length_corruption` | a single-line malformed token (e.g. a `ghp_` value whose length ≠ 40, no embedded newline) | **manual** — nothing to split; re-issue or delete the token |

`length_corruption` is classified DISTINCTLY from `blob` so the doctor never
tells you to "split" a key that has nothing to split. Recovering a `blob` is a
mechanical split; a `length_corruption` needs a human to re-issue the credential.

---

## Integration patterns

### For humans using a shell

Direct CLI calls as shown above.

### For MCP servers and other long-lived processes

A thin wrapper script that `exec`s into `vct exec`:

```bash
#!/usr/bin/env bash
exec vct exec --project <name> \
  --secret github_pat=GITHUB_TOKEN \
  -- "$0.real" "$@"
```

Or, if you control the launcher config, point it directly at
`vct exec --project NAME --secret KEY -- python /path/to/server.py`.

### For `git push` / `gh` CLI

Use the `git-credential-vct` helper shipped in this repo:

```bash
git config --global credential.https://github.com.helper "!'/path/to/vco-checkout/tools/vct-secrets/git-credential-vct'"
```

It walks up from `$PWD` looking for a `.vct-project` marker, falls back
to matching against `$VCT_PROJECT_ROOT_PATTERN` (default
`$HOME/dev`), and reads the per-project or shared
`github_pat`; when the file store has none it asks the launcher's
keychain through `vct_secrets_resolve.sh`. It says on stderr which
store answered, never the value. No PAT in `~/.git-credentials`.

### For CI / deploy scripts

Scripts can declare required secrets at the top:

```bash
#!/usr/bin/env bash
# Required secrets: VERCEL_TOKEN, SUPABASE_SERVICE_ROLE_KEY
set -euo pipefail
: "${VERCEL_TOKEN:?Run via: vct exec --project NAME --secret VERCEL_TOKEN -- $0}"
# …
```

And get invoked as:

```bash
vct exec --project myproj \
  --secret VERCEL_TOKEN \
  --secret SUPABASE_SERVICE_ROLE_KEY=SUPABASE_KEY \
  -- ./scripts/deploy.sh
```

---

## Migration

If you already have a flat `~/.vct-secrets/<key>` layout (no `shared/`,
no `projects/`), use the bundled migration helper:

```bash
bash tools/vct-secrets/migrate-shared.sh --dry-run
bash tools/vct-secrets/migrate-shared.sh
```

To pull a project's `.env` file into the per-project store:

```bash
vct migrate-from-env path/to/.env --project myproj --dry-run
vct migrate-from-env path/to/.env --project myproj
```

The source file is renamed to `<file>.migrated` on success — review and
delete it once you've confirmed nothing references the old path.

---

## Security properties

| Property | Guarantee |
|---|---|
| Secrets never appear in shell history | `vct set` reads from stdin; `exec` injects into child env not parent |
| Secrets never appear in parent process env | Child process env is constructed fresh, parent unchanged |
| Project isolation | Resolution order + file path separation; one project cannot read another's directory by default |
| File perms enforced | `vct set` forces chmod 600; `vct doctor` audits |
| Audit log append-only | File mode 600, owned by user; written with `O_APPEND` |
| No network | Everything is local disk. No phone-home. |

**Keychain connection posture (Linux, tier 1).** On Linux the launcher and hub
hold a single, process-wide Secret Service (D-Bus) connection for keychain reads
and writes, mutex-guarded and reconnected on a broken session, rather than
opening and closing a session per operation. It is closed gracefully on hub
shutdown and launcher exit (bounded, so it never stalls exit — if the connection
is in use past the deadline, teardown is left to normal process exit). The
established pacing, memoization, and locked-collection probe guards are unchanged
around it, and the on-disk attribute/label scheme is byte-identical to the
`keyring`-crate format so entries written either way are interchangeable.
Windows and macOS keychain access is unchanged.

---

## What this primitive does NOT do

- **Not a password manager for humans.** No master-password unlock flow.
- **Not a secret scanner.** Detecting leaked secrets in source code is
  a separate concern (see `.claude/hooks/`).
- **Not a team sync layer.** Secrets stay local. If teammates need the
  same key, they each `vct set` it locally.
- **Not a KMS.** Values at rest are plaintext files (chmod 600). Enough
  for a developer workstation trust boundary; not enough for production
  server secrets.

---

## Design choices

1. **Shared secret fallback is on by default.** Projects can opt out
   by placing a `~/.vct-secrets/projects/<NAME>/.no-shared-fallback`
   marker file. All four file-store readers honour it — `vct`
   (`get` / `exec` / `can-read` / `resolve`),
   `vco_lib.agent_secrets.get`, `vct_secrets_resolve.sh` and its `.ps1`
   sibling — so an opted-out project resolves ONLY its own
   `projects/<NAME>/<key>` files from the file store.

   The launcher's status surfaces honour it too, and must: the
   SecretsPanel and the per-project Secret-refs tab report a key
   satisfied only by `shared/<key>` as **"set — shared file store"**
   (because every resolver above would find it), and an opted-out
   project is shown **"not set"** for that same key — the file exists,
   but nothing this project runs will read it. A badge that ignored the
   marker would be describing another project's resolution.

   Scope, precisely, because it differs from the keychain-side gate:

   * It covers the **whole** `shared/` namespace for that project,
     `github_pat` included. The file store has one flat shared directory
     with no "user" vs "infrastructure" distinction to honour, and a
     privacy control with a carve-out is not one.
   * It gates **reads**. `vct revoke` resolves its write scope
     separately, so an opted-out project can still delete its own keys.
   * It does **not** apply to the shared scope itself. `vct` defaults to
     `--project shared` when the flag is omitted, so a stray
     `projects/shared/.no-shared-fallback` would otherwise disable every
     shared read on the machine; that pseudo-name is excluded.
   * `git push` is unaffected either way: `git-credential-vct` reads
     `~/.vct-secrets/shared/github_pat` directly, and asks the resolver
     only when no file holds the token.

   The launcher writes and removes the marker from the per-project
   "Disable shared secrets for this project" toggle
   (`secrets_cmd.rs::set_shared_secrets_read_disabled`), alongside the
   keychain-side `SHARED_SECRETS_READ_DISABLED` gate. The two tiers have
   deliberately different reach — the keychain gate drops only the
   user-shared bucket, leaving module-declared secrets alone, because
   there the two are distinguishable. Absent the marker, resolution is
   byte-identical to a store that never had one, so nothing changes for
   a project that has not opted in.
2. **Cross-project copy requires confirmation.** `vct copy`
   prompts unless `--yes`. Prevents accidental token leaks.
3. **`vct get --trusted` is required in a TTY** (interactive
   shell, where scrollback / history capture are the risk) and whenever
   `CLAUDECODE` is set, where the output would land in the chat. In
   other scripts the choice is already explicit.
4. **An agent's command may not print a stored secret.** The
   `pre-tool-use` hook (`bash_security.py`, rule
   `secret_value_to_stdout`, decided by `vco_lib/secret_read_guard.py`)
   refuses the bare resolver, `vct get`, a file of the store given to
   `cat` / `head` / `grep` / `Get-Content` / …, a dump of the hub's
   `/env`, the answer of `git credential fill` or of the credential
   helper run by hand, and python that prints `agent_secrets.get(…)`, in
   Bash and PowerShell. Whatever receives the names of the store's files
   (a loop, `find -exec`, `xargs`, `mapfile`, `gci | gc`) counts as
   reading them, and so does printing a copy the same command made. A
   program that prints its environment is refused under `vct exec`, and
   `env | grep -v …` unless it leaves out the names with KEY, TOKEN,
   SECRET and PASS. A command nested too deeply to follow is refused when
   the unread part could read a secret. It follows the value: capturing
   it in a variable, piping it into a program that does not echo it, or
   sending it to a file or `/dev/null` passes; echoing the captured
   variable does not, nor does printing the environment (`env`,
   `export -p`, `gci env:`, `/proc/self/environ`) once the same command
   exported it. Printing the whole environment is refused too (rule
   `env_dump`: `env`, `set`, `gci env:`, `/proc/self/environ`,
   `print(os.environ)`, `console.log(process.env)` and the like): it
   holds the keys the user's shell exported. This stops the ordinary
   ways, by accident; it is no sandbox. The
   message names what to use: the names alone (`env | cut -d= -f1`,
   `(gci env:).Name`), one variable (`printenv NAME`), or the key given
   to the program that needs it. `env | grep PATH` passes. The
   settings templates also deny the Read tool `~/.vct-secrets/**`; print
   the key-purpose doc with `vct readme`.
5. **Audit log is unbounded.** Hundreds of bytes per call, years before
   rotation matters.

The on-disk layout (`~/.vct-secrets/`) and CLI contract are stable, so
all callers (git credential helper, MCP wrappers, project hooks) keep
working across implementations.
