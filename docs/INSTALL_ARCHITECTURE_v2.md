<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<!-- Copyright (c) 2026 VibeCoded Tools -->

# Install Architecture

How VibeCoded Orchestrator installs itself and configures projects. This is the
reference for the install *machinery*; the user-facing walkthrough lives in
[`GETTING_STARTED.md`](GETTING_STARTED.md), failure diagnosis in
[`INSTALL_RECOVERY.md`](INSTALL_RECOVERY.md), and the root/project install
parity contract in [`INSTALL_PARITY.md`](INSTALL_PARITY.md).

---

## 1. Overview — three layers

```
┌──────────────────────────────────────────────────────────────────┐
│ first-install.{sh,command,bat}    — thin OS shims                │
│   Python detect → bootstrap prepass → full install → launcher    │
└──────────────────────────┬───────────────────────────────────────┘
                           ▼
┌──────────────────────────────────────────────────────────────────┐
│ install.py                        — the install orchestrator     │
│   --bootstrap: read-only system-detection probe (JSON envelope)  │
│   default: the 10-step install (venv, containers, models,        │
│   collections, MCP registration, hub, launcher binaries)         │
└──────────────────────────┬───────────────────────────────────────┘
                           ▼
┌──────────────────────────────────────────────────────────────────┐
│ vco_lib.project_init install-bundle — the ONE bundle engine      │
│   installs/updates every `.claude/` bundle: user projects AND    │
│   the orchestrator root itself (via vco_lib/self_install.py)     │
└──────────────────────────────────────────────────────────────────┘
```

Design principles:

- **Python is the single source of truth for OS-aware facts** (paths, binary
  locations, package-manager advice). Shell and Rust consumers read them from
  the versioned bootstrap JSON envelope instead of re-deriving them — same
  fact, one implementation, parity-tested.
- **Shims stay multi-language and thin.** Detecting Python cannot itself be
  done in Python (chicken-and-egg), and `start-launcher.*` must work even when
  `.venv/` is corrupt — so those stay autonomous shell/BAT with parity tests
  guarding against drift.
- **One bundle engine.** Every installer of `.claude/` content — launcher
  add-project, launcher update, and `install.py` installing the orchestrator
  root into itself — is a subprocess client of the same
  `install-bundle` CLI with the same argv shape and the same `--json` stdout
  contract. See §5.

---

## 2. Entry-point shims

`first-install.sh` (Linux), `first-install.command` (macOS), and
`first-install.bat` (Windows) each run the same three-step sequence,
forwarding every user-supplied flag to `install.py` verbatim
(`"$@"` on POSIX, `%*` in cmd.exe):

1. **Python detect** — OS-aware candidate cascade, each candidate
   version-probed (`>= 3.11` required). macOS tries Apple Silicon Homebrew
   paths first, then PATH; Linux tries PATH then Linuxbrew; Windows uses the
   Python Launcher (`py -3.13` …) then PATH. If none qualifies, the shim
   prints the distro-specific install hint and (interactively) offers to
   install via the platform package manager.
2. **Bootstrap prepass** — `install.py --bootstrap --json` writes the
   system-detection envelope to `state/logs/bootstrap-prepass.json` (§3).
   Best-effort: a prepass failure is logged and the full install still runs.
3. **Full install** — `install.py <forwarded args>` runs the 10-step flow
   (§4).

On `install.py` exit 0 (and unless `--no-auto-launch` was passed) the shim
runs `scripts/post-install-launcher.sh` (or the inline equivalent in
`first-install.bat`), which probes for a launcher binary, downloads the
prebuilt one from GitHub Releases if absent or offers to build from source,
strips `com.apple.quarantine` on macOS, and spawns the launcher GUI detached.

Flags the shims themselves consume: `--no-auto-launch` and
`--non-interactive` (translated to `install.py --yes`). Everything else is
forwarded.

---

## 3. `install.py --bootstrap` mode

A read-only system-detection probe, exclusive with
`--update` / `--lightweight` / `--uninstall`.

```
install.py --bootstrap [--json] [--install-missing] [--no-prompt]
```

**Side-effect policy** (without `--install-missing`):

- Reads files and runs short read-only probe subprocesses
  (`python3 --version`, `podman machine list`, `nvidia-smi`, `getenforce`, …),
  every probe timeout-bounded.
- Writes nothing except an append to `state/logs/install.jsonl` — and only
  if `state/logs/` already exists. Bootstrap never creates `state/`, never
  writes `.env`, never touches `~/.claude.json`, never pulls models.
- No network calls. Local TCP probes (Weaviate readiness etc.) are
  best-effort; failures are reported in the envelope, never blocking.
- Never prompts.

**With `--install-missing`**: runs the package-manager install flows
(apt/dnf/brew/winget) for missing prereqs, plus `podman machine init` +
`podman machine start` on macOS/Windows when the Podman binary is present but
the daemon is not running; then re-detects so the final envelope reflects
post-install state. Prompts once before installing unless `--no-prompt`.

**Exit codes**: `0` detection completed (check `ready_to_install` in the
envelope — exit 0 does NOT mean all prereqs are present); `1` detection
crashed; `2` bad invocation (e.g. combined with `--update`); `3` an
`--install-missing` remediation command failed.

**The envelope** (`schema_version: 1`, schema at
[`docs/schemas/install-bootstrap-envelope-v1.json`](schemas/install-bootstrap-envelope-v1.json)):

- `system.*` — OS/arch/RAM, per-tool `{cmd, version, ok}` blocks for
  Python/Node/npm/pnpm/Podman/Docker/git/brew/lean-ctx/Claude CLI,
  `compose` (the compose provider for the runtime, from
  `vco_lib.compose_prereq.probe`; `ok: false` raises the blocking
  `compose_provider` prereq), `gpu` (vendor/VRAM/driver/container-toolkit), `linux_distro` /
  `windows_features` / `macos_features`. `system.python.wheel_support_ok`
  reports whether pip can satisfy the dependency set with wheels only
  (a dry-run `pip install --only-binary=:all:` probe).
- `paths.*` — install root + kind (`orchestrator_clone` /
  `completed_install` / `git_repo`), venv pythons, `launcher_dist_subdir`
  (the single source of truth for the per-OS binary directory:
  `macos-arm64` / `linux-x64` / `windows-x64`), binary existence flags,
  state dir, `~/.vct` paths.
- `package_manager_advice.*` — primary package manager, per-tool install
  commands, Linux Tauri build deps, `selinux_volume_flag_needed` (Enforcing
  SELinux → `:Z` bind-mount flag), NVIDIA container-toolkit hint.
- `weaviate_endpoints` / `ollama_endpoints` / `code_embed_endpoints` /
  `vct_hub_endpoints` — canonical service URLs (Weaviate health is
  `/v1/.well-known/ready`).
- `missing_prereqs[]` — `{name, human, severity, install_hint}` with
  severity `blocking` / `warning` / `optional`; `ready_to_install` is true
  iff no blocking entries; `blocker_messages` / `warnings`.

The envelope is additive within a schema version: consumers ignore unknown
keys and must refuse (fall back gracefully) on a `schema_version` they don't
recognise. The envelope contains no secrets by construction, plus a
defense-in-depth scrub pass before emit.

---

## 4. The full install flow

`install.py` (no mode flag) runs 10 steps, each logged to
`state/logs/install.jsonl` with step IDs `1/10` … `10/10` (sub-steps carry a
letter suffix, e.g. `5b/10`):

1. Python version check
2. System detection (hardware, GPU vendor, embedding-backend choice; `2b` —
   optional companions like lean-ctx)
3. Venv creation
4. Dependency install (editable installs of the `vco` CLI + MCP servers)
5. Containers (Weaviate, local models, code-embed) — probe/adopt/alt-port conflict
   handling, then compose-up. **Step 5b** installs the orchestrator root's
   own `.claude/` via the ONE bundle engine (§5)
6. Local-model pulls
7. Weaviate collections (`7b` bootstrap) + KG seeding (`7c`)
8. vct-hub binary deployment + hub start
9. `.env` and config writes
10. Claude CLI check

Alongside the numbered steps, `install.py` registers the bundled MCP servers
into `~/.claude.json` (soft-fail — the install completes even if registration
fails; opt out with `--skip-mcp-registration`) and deploys/refreshes the
launcher binary.

**Resume** (v0.2.100, `vco_lib/install_resume.py`): on re-run, a step is
skipped only when the most recent session (younger than 24 hours) recorded
it as completed AND a verifier proves its side effect — steps 1/10 (same
interpreter), 3/10 (the venv interpreter runs), 4/10 (dependency
fingerprint unchanged, `pip check` clean, `vco_lib` imports from the
checkout) and 7/10 (`/api/tags` lists every planned model). Each prints
`verified, skipped`. Steps 2, 5/5b and 6 always run (they reconcile live
state). `--no-resume` forces every step. Detail:
[`INSTALL_RECOVERY.md`](INSTALL_RECOVERY.md).
`--lightweight` is the fast path for re-installs on a hot system (path
rewrite + venv triage + container ensure, no model pulls or seeding) — see
[`INSTALL_RECOVERY.md`](INSTALL_RECOVERY.md).

---

## 5. The ONE bundle engine

`python -m vco_lib.project_init install-bundle` is the only code path that
installs or updates a `.claude/` bundle (hooks, scripts, agents, skills,
knowledge, settings). Three clients invoke it as a subprocess with the same
argv shape:

| Client                         | Where                                                   | Mode       | Folder vs root                |
|--------------------------------|---------------------------------------------------------|------------|-------------------------------|
| Launcher add-project (create)  | `projects_v2.rs::run_install_bundle`                    | `--json` (+ optional `--safe-add`) | folder = project, root = orchestrator |
| Launcher update                | `projects_v2.rs::run_install_bundle_update_with_root`   | `--update --json` | folder = project, root = orchestrator |
| `install.py` root self-install | `vco_lib/self_install.py::run_root_bundle_install`      | `--update --json` | folder = root = orchestrator clone |

The root passes `--folder`, `--orchestrator-root`, and `--project-folder`
all pointing at the install root — the orchestrator clone is both the source
of truth and the install target. There is no separate root-install
implementation: enumeration, the file-action classifier, the atomic file
writer, the manifest writer, and the settings merge each have exactly ONE
home in `vco_lib/project_init.py` (the "five ONE-home invariants" — see
[`INSTALL_PARITY.md`](INSTALL_PARITY.md) for the full contract and its
pinning tests).

**`--json` stdout is a machine contract.** Under `--json`, stdout carries
exactly one JSON document; every human-facing line (adoption notices, audit
rows, progress) goes to stderr. The envelope schema is declared once in
`project_init` — `BUNDLE_RESULT_TOP_KEYS` (the always-present floor;
consumers assert superset) and `BUNDLE_ACTION_KEYS` (an ordered tuple, so
`json.dumps` emits deterministic byte order) — and imported by the clients
and the parity tests.

**The classifier** assigns each shipped file an action: `create`,
`overwrite` (user-untouched, refreshed), `always-overwrite`, `noop`,
`preserve` (user-modified, kept), `adopt` (drifted runtime artifact converged
onto the rendered template, with a timestamped backup under
`.claude/backups/bundle-adoptions/<ts>/`), `skip-existing`, `skip-disabled`,
`keep-regenerated`, and the orphan/retirement actions (`orphan-deleted`,
`orphan-preserved`, `orphan-retired`, `knowledge-retired`).

**Root adoption policy**: the root's `.claude/{hooks,scripts}` are rendered
runtime artifacts — the maintainer's supported edit home is `templates/`
(git-tracked, ships to everyone), and no install flow ever writes under
`<root>/templates/`. A drifted runtime copy is adopted (with backup);
`knowledge/**` divergence is always **preserved** — user knowledge is never
adopted or overwritten, even under `--force`; `settings.json` flows through
the merge path, never the classifier; CLAUDE.md / CONTEXT_STATE / MEMORY /
`.env` are outside the bundle's ops set entirely.

**Why a subprocess and not an in-process call**: the subprocess boundary IS
the parity mechanism. All three clients exercise the exact same argv +
stdout contract, so stdout pollution or envelope drift breaks all three
surfaces identically and is caught by one test family
(`tests/test_v0285_install_parity.py`, `tests/test_v0284_json_stdout_contract.py`).

---

## 6. Manifest-driven updates + deferrals

Updates are driven by `<project>/.claude/.vco-manifest.json`, which records
the shipped hash of every bundled file:

- New shipped file → created.
- Installed file matches the prior-shipped hash (user untouched) →
  overwritten with the new shipped version.
- Installed file differs (user-modified) → **adopted** (v0.2.84): the current
  bytes are backed up to
  `<project>/.claude/backups/bundle-adoptions/<timestamp>/<path>`, the shipped
  version is written, and a one-time NOTICE lists what moved and where the
  backup landed. Backups are kept indefinitely and are yours to prune.
- Adoption backup could NOT be written (no free space, no write permission, a
  symlink under the backup path) → the file is left untouched and a
  `bundle_user_modified_preserved` deferral entry is written to
  `<project>/.claude/context/UPDATE_DEFERRED.md`. This is the **only** way a
  divergent file still reaches that entry. Since v0.2.96 the entry names the
  failed backup write and quotes its per-file error, and leads with the
  remedy that actually resolves it — fix the backup destination and re-run the
  ordinary update, which adopts the files and clears the entry by itself.
  `--force` is listed last and labelled as what it is: the shipped version
  with no backup at all.
- Weaviate schema drift → a `schema_migration_required` deferral; the
  destructive migration is never auto-applied (explicit consent via
  `python -m vco_lib.project_init migrate-collections --name <project>`).

`--force` accepts shipped defaults for preserved files but **never**
overwrites user `knowledge/**` (the preserve carve-out is unconditional).
Soft-fail throughout: subprocess errors surface as warnings, never abort the
install.

### 6.0 Rendered root files (v0.2.95)

Some tracked paths at the install root are **rendered**, not delivered:
`install.py` writes their body from a template and preserves whatever the user
wrote outside the AUTO markers. The set lives in
`vco_lib/rendered_root_files.toml` (one table, two parsers — the renderer
iterates it, and the launcher's pre-pull reconcile in
`launcher/src-tauri/src/commands/git_user_editable_merge.rs` classifies against
it), because a rendered path needs the OPPOSITE handling of both other bias
classes at update time: upstream owns the tracked blob, the user owns the
working-tree file.

The reconcile therefore takes upstream's blob into HEAD and puts the user's
bytes straight back, so the pull cannot conflict on the path and the renderer
refreshes the AUTO block right after. One `rendered_file_upstream_changed`
record (class `informational_record`) is written per update that did it. See
`docs/post-install/UPDATE-RECOVERY.md` for the user-facing version, including
the hand-run-`git pull` caveat.

### 6.1 The deferral lifecycle contract (v0.2.91)

"Deferral entries self-clear on the next run once their condition no longer
holds" was the pre-v0.2.91 claim, and it was overbroad. It held for
install-owned conditions and for producer-cleared bundle conditions; it was
FALSE for a family that had no clear mechanism at all — no owner, no reconcile
entry, no `resolve_conditions` call site anywhere — so the entry survived even
after the user did exactly what it asked. Four such conditions were live in the
field at v0.2.90.

The lifecycle is now DECLARED, not implied. `vco_lib/deferral_conditions.toml`
is the single registry; every `condition_id` VCO can emit has a row naming:

- **`class`** — the disposition tier: `action_required` (a human must act) ·
  `auto_retryable` (transient; VCO can retry once the precondition returns) ·
  `environmental` (a true description of the machine; persists while true) ·
  `informational_record` (already done, or a by-design skip — nothing pending).
- **`owner`** — the module that emits it.
- **`clear_probe`** — HOW it stops being listed:
  `owned-drop-when-absent` (install.py re-detects it every run; not re-detected
  ⇒ dropped by the single end-of-run write — which for a condition install.py
  never emits yields one-shot auto-expiry) · `bundle-reconciled` (recomputed on
  every bundle update) · `paired-resolution` (a success path resolves the exact
  cid) · `probe:py:<name>` / `probe:rs:<name>` (a named read-only probe) ·
  `manual-dismiss` (no automatic clear — an honest admission, never an
  aspiration).
- **`emit_surfaces`** — where it renders besides the ledger.
- **`dismiss_key`** — the stable state fields forming its dismissal identity.

Two properties make this a contract rather than documentation:

1. **A cid cannot ship unclassified.** `tests/test_deferral_registry_completeness_v0291.py`
   source-scans every emit site across Python and Rust and hard-fails on any
   condition absent from the table.
2. **A declared probe cannot be fictional.** Every `probe:py:<name>` must
   resolve to a real callable, which turns the recurring
   "documented-protocol-never-implemented" failure into a test failure.

The read-only re-probe/clear pass runs on **every** `install.py --update` and
every bundle update. Before v0.2.91 it was gated behind `--apply-deferred`, a
flag the launcher's GUI update path never passed — so the auto-resolution
machinery existed but never ran for GUI users. Remediations WITH side effects
(starting a container) still require the flag.

Rust reads a compile-time mirror of the same table
(`vct-launcher-core::deferral_registry`), drift-locked by parity tests in both
languages — the same tier-(B) shared-config discipline as `mcp_scan_rules.toml`.

A re-run of `install.py` over an installed root is an update by
construction: the presence of `.vco-manifest.json` is the installed marker.

### Stale systemd-unit reconcile (Linux, update path only)

On the update path, the installer reconciles user-level systemd units
(`$HOME/.config/systemd/user/*.service`) whose entrypoint no longer resolves —
the class that leaves a crash-looping unit behind after a module's runtime is
repackaged. It runs only when `systemctl` is present and there is a user unit
directory; it is a pure no-op on a fresh install and on non-Linux hosts.

A unit is retired **only when it is provably broken**:

- Its `ExecStart` is `<python> -m <module>`, references this install root, the
  configured interpreter exists, and the module is **cleanly, provably not
  importable** — verified by running `importlib.util.find_spec` in a subprocess
  of the unit's *own* configured interpreter with the unit's `PYTHONPATH` (never
  this process). A probe that errors, times out, or can't run (missing
  interpreter, `-c`/`env -S` forms, PATH-relative interpreter) leaves the unit
  alone.
- Its `ExecStart` runs a script under this install root that is missing (or, for
  a direct-exec head, not executable).

**Leave-alone guarantees.** The reconcile is conservative on every ambiguity:
importable modules, resolvable exec paths, foreign units (not referencing this
root), unparseable `ExecStart` lines, symlinked units, unreadable units, and any
probe that can't positively confirm the break are all left untouched. It
**never deletes** — retirement is `systemctl --user disable --now` followed by a
**backup-move** of the unit file. It never touches system-level units.

**Backup location + restore sidecar.** The retired unit file is moved to
`.claude/state/retired-units/` under the install root. A durable
`<backup>.RESTORE.txt` sidecar is written next to the `.bak`, containing the
exact restore command
(`cp <backup> ~/.config/systemd/user/<unit> && systemctl --user daemon-reload &&
systemctl --user enable --now <unit>`), shell-quoted for paths with spaces. An
`append:` log for a retired unit that has grown past 10 MiB is rotated into the
same backup directory; a smaller log is left in place.

**Deferral record.** Each retirement writes a one-time record into
`<root>/.claude/context/UPDATE_DEFERRED.md` (condition prefix
`stale_unit_retired_`), naming the unit, the reason, and the restore command; it
self-clears on the next run once the unit is gone. If `disable --now` succeeds
but the backup-move fails, a warning-severity record still fires so the state
change is never invisible.

### Chunker-revision resync deferral

The KG chunker carries a revision sentinel (`_CHUNKER_REVISION`) in
`claude_mcp_servers/weaviate_mcp/chunking.py`. When a release changes chunk
boundaries (chunk boundaries always follow the active model's preset; secondary
slots absorb any context-window difference via tagged bounded sub-windows) —
the revision is bumped. On the
next update the launcher (and the Python emitter) compares the live revision
against the persisted `chunker.last_seen_revision` marker and, on a change,
writes a resync deferral to `UPDATE_DEFERRED.md` naming both revisions plus the
commands that re-chunk and re-embed:

```
<folder>/.claude/scripts/kg-sync --all
<folder>/.claude/scripts/code-graph-analyze <folder> --from-resolver --force-rewalk
```

Since v0.2.106 the update runs both halves itself: the KG half is the update's
own KG pass (the launcher's bundle update spawns `kg-sync --all` when
`kg-sync --check-drift` reports `rechunk_owed`; `install.py` takes seed leg (e)
for the root — both ask `vco_lib.chunker_revision.kg_rechunk_owed`), and the
code-graph half is the extractor-generation rung's background `--force-rewalk`.
Each re-embeds only what re-planned (content-hash gated), writes the new vectors
before it deletes a node's old rows, and stamps its half in
`.claude/state/chunker-resync.json`; the entry clears once both halves name the
current revision. The printed commands are the same two passes, for a half that
did not complete. `--force-rewalk` replaced `--force-recreate` there: the
latter dropped the five `<prefix>_Code*` classes before rebuilding them.
`--from-resolver` keeps the walk on this project's bound collections instead of
a family derived from the folder BASENAME (`.claude/env` is sourced for hooks,
not for the terminal a user pastes this into).

It fires **once per revision** (the marker advances after the write; first boot
seeds the marker without a deferral) and is independent of the file-hash bundle
flow above — a revision change with no file changes still surfaces the resync
prompt.

---

## 7. `start-launcher.*` autonomy + dist metadata

`start-launcher.{sh,command,bat}` never route through Python — they must
work when `.venv/` is corrupt or Python is uninstalled. Their view of "where
does the launcher binary live" comes from a CI-emitted fixture:

- The release CI writes `launcher/dist/<os-arch>/metadata.json` next to each
  bundled binary (binary name, version, build time, frontend-asset marker,
  per-OS candidate paths).
- The scripts read it via `scripts/lib/launcher-metadata.sh`, falling back
  to a shared hardcoded candidate list when the metadata is missing (e.g. a
  dev build straight from `cargo tauri build`).
- The frontend-asset sanity check (is this binary a real bundled build?) is
  shared via `scripts/lib/asset-ref-count.{sh,ps1}`.

The canonical macOS dist subdir is `macos-arm64/` on Apple Silicon and
`macos-x64/` on an Intel Mac (one shell home: `scripts/lib/launcher-arch.sh`).
`macos-x64/` is never committed: `vco_lib/intel_mac_launcher.py` fills it from
the release's `-macos-x64.zip` at install and update.
`launcher/dist/experimental_macOS/` remains in the fallback candidate list
as a legacy location only — releases never populate it.

---

## 8. The install log

`state/logs/install.jsonl` is an append-only JSONL log written by four
writers in their own languages — the POSIX shims/scripts (bash),
`first-install.bat` (cmd.exe), `install.py` (Python), and the launcher
(Rust) — all emitting one parity-tested schema:

```json
{"ts": "…", "actor": "install.py", "step": "5b/10",
 "phase": "start|ok|skip|warn|error", "detail": "human string, never PII",
 "data": { }}
```

The writers stay multi-language on purpose: the shim and BAT writers must
work before `install.py` is reachable. What is unified is the schema, locked
by `tests/test_jsonl_log_schema_parity.py`. Reading guidance (phase
patterns, step IDs, the `read_install_log` Tauri command) is in
[`INSTALL_RECOVERY.md`](INSTALL_RECOVERY.md).

---

## 9. Tri-OS CI smoke

`.github/workflows/install-smoke-tri-os.yml` runs the actual entry-point
shims end-to-end on every PR touching install files, every push to `main`,
on manual `workflow_dispatch`, and — since v0.2.91 — as a `workflow_call`
prerequisite of the Release workflow's `build` job. It has **no cron**: the
daily 06:00 UTC schedule was removed on 2026-07-23 and must not be re-added
(the workflow header says so, and the private mirror billed real minutes
for it).

- **Matrix**: `ubuntu-22.04`, `ubuntu-24.04` (libwebkit2gtk 4.0/4.1
  fallback), `macos-15` (Apple Silicon, bash 3.2, Homebrew cascade),
  `windows-latest` (`first-install.bat` under real `cmd.exe`), `fedora-40`
  (SELinux `:Z`, dnf).
- **Fresh `git clone`**, not `actions/checkout` — the smoke exercises the
  exact code path a third-party user hits, including the bootstrap prepass
  before and after install (asserting `ready_to_install` flips to true).
- **Release gating (v0.2.91)**: `release.yml`'s `tri-os-smoke` job calls
  this workflow and `build` needs that job, so a red smoke means no assets
  are built and no release is published. The job is skipped on
  binary-refresh (tag-repoint) runs, whose build is skipped anyway.
- **Mirror guard (v0.2.91)**: the `install-smoke` job carries
  `if: github.repository == 'hotak92/vibecoded-orchestrator'`. The "Clone
  fresh" step clones anonymously, which cannot succeed against a private
  mirror — so on the mirror the job now skips at zero cost instead of
  burning billed minutes to fail. The trade-off is documented in the
  workflow header: a third-party public fork is skipped too, and the
  sanctioned relaxation (a visibility probe) is named there.
- Pre-ship **Gate 22** blocks release tags while this workflow is red on
  `main`, and — since v0.2.91 — also when its newest all-green run on
  `main` is older than 24 h (previously a WARN). Without a cron a stale
  green is a likely state rather than a rare outage, and the house rule is
  that gates block. A no-run-at-all stays WARN so a fresh fork can
  bootstrap. Freshness comes from exactly two sources: push-to-`main` runs
  and manual `workflow_dispatch`. The release-time `workflow_call` is
  **not** one of them — a `uses:`-called workflow executes inside the
  caller's run and never appears in `gh run list` for this workflow, and
  the gate reads before the tag is pushed. The remedy the gate prints is a
  `workflow_dispatch` run, which is free on the public repo.

**Launcher GUI wiring (v0.2.100).** The launcher frontend's wiring is guarded
in-repo by two vitest census tests, which run with the rest of
`cd launcher && npx vitest run` and need no browser:
`launcher/src/lib/event-census.test.ts` (every event the Rust side emits has
a frontend listener and vice versa; every `goto`/`href` target and every
backend-supplied route resolves to a `+page.svelte`) and
`launcher/src/lib/invoke-names.test.ts` (every literal `invoke` names a
command registered in `generate_handler!`; every registered command is
invoked, manifest-dispatchable, or classified in an allowlist with a reason).
Runtime-named sites and deliberate exceptions are declared in the tests
themselves, each with a one-line reason, and a stale declaration fails. A
real-browser harness (Chromium, Tauri IPC mocked, loading the launcher pages
and asserting no uncaught error — the class of the v0.2.97 `Illegal
invocation` mount failure, which unit tests with fake timers cannot see) is
maintained outside this repository by the maintainers and is not part of CI
or of the shipped artefacts; the census is the in-repo guard.

---

## 10. Related references

- [`INSTALL_PARITY.md`](INSTALL_PARITY.md) — the root/project one-engine
  contract, argv pins, and parity-test inventory.
- [`INSTALL_RECOVERY.md`](INSTALL_RECOVERY.md) — reading the install log +
  bootstrap envelope, failure playbooks, conflict-resolution strategies.
- [`GETTING_STARTED.md`](GETTING_STARTED.md) — user-facing install
  walkthrough, flags, service coexistence.
- [`macos-install.md`](macos-install.md) — macOS specifics (Gatekeeper,
  LaunchAgent, Podman machine).
- [`schemas/install-bootstrap-envelope-v1.json`](schemas/install-bootstrap-envelope-v1.json)
  — the bootstrap envelope schema.
- `vco_lib/project_init.py` (`install-bundle` CLI), `vco_lib/self_install.py`
  (root delegation) — the code.
