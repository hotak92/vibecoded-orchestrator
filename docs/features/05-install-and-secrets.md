# Install & Secrets

From first clone to a running orchestrator: first-install shims (Linux / macOS / Windows), the Python installer with its new `--bootstrap` probe mode, container lifecycle, sanity checks, uninstall, and the `vct-secrets` primitive that keeps API keys out of `.env`. Code lives in `first-install.{sh,command,bat}`, `install.py`, `install.sh`, `install.ps1`, `uninstall.sh`, `scripts/post-install-launcher.{sh,ps1}`, `infrastructure/`, `scripts/`, `vco_lib/`, and `tools/vct-secrets/`.

For the install architecture design (why `--bootstrap` is additive and read-only, why the shims stay multi-language) see [INSTALL_ARCHITECTURE_v2.md](../INSTALL_ARCHITECTURE_v2.md).

---

## First-Install Shims (3-step sequence)

`first-install.{sh,command,bat}` are the user-facing entry points. Each is a thin Python-detect + dispatch wrapper that runs the same three-step sequence (`first-install.sh:1-106`, `first-install.command:1-131`, `first-install.bat:1-712`):

1. **Python detect** — OS-aware candidate cascade. macOS adds `/opt/homebrew/opt/python@3.13/bin/python3.13` + `/opt/homebrew/bin/python3.{13,12,11}` to PATH probes. Linux adds Linuxbrew (`/home/linuxbrew/.linuxbrew/bin/python3.{13,12,11}`). Windows uses the Python Launcher (`py -3.13` → `py -3.12` → `py -3.11` → `python.exe` → `python3.exe`). All shims verify `>= 3.11` via `python -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)'`.
2. **Bootstrap prepass** — `"$PYTHON" install.py --bootstrap --json > state/logs/bootstrap-prepass.json 2>/dev/null || true`. Read-only system-detection probe. Best-effort: failure does NOT block the full install (`|| true` on POSIX; `goto :continue` on Windows). The envelope's schema is at `docs/schemas/install-bootstrap-envelope-v1.json` (schema_version=1, see [INSTALL_ARCHITECTURE_v2.md §3](../INSTALL_ARCHITECTURE_v2.md#3-installpy---bootstrap-mode)).
3. **Full install** — `"$PYTHON" install.py <forwarded args>`. The canonical 10-step flow. ARGS array preserves quoting; `--non-interactive` is translated to `--yes` (legacy alias). `--no-auto-launch` is intercepted by the shim and used to gate step 4.
4. **Launcher post-install (auto-spawn)** — `scripts/post-install-launcher.{sh,ps1}` is invoked when install succeeded AND `--no-auto-launch` was NOT passed AND the post-install script is executable. Soft-fail: a broken launcher spawn does not mask a successful install.

**Shim sizes**: `first-install.sh` 106 LoC, `first-install.command` 131 LoC, `first-install.bat` 712 LoC (the `.bat` inline-implements the `post-install-launcher.sh` logic — CMD batch cannot call the POSIX script). The shims are larger than a bare forwarder because they carry the 3-step sequence (prepass + install + launcher post-install) and the per-OS install-hint blocks. Argv passthrough is verbatim via `"$@"` (POSIX) / `%*` (cmd.exe).

### Bootstrap envelope at `state/logs/bootstrap-prepass.json`

The envelope is a system-detection JSON document conforming to `docs/schemas/install-bootstrap-envelope-v1.json` (schema_version=1). Fields cover OS / arch / RAM, Python / Node / npm / pnpm / Podman / Docker / Git / Brew / lean-ctx / claude CLI presence + versions, GPU detection (vendor / VRAM), Linux distro + pkg_mgr / Windows features / macOS features, resolved paths (install_root, venv_python, launcher_binary, vct_root_dir), per-OS package-manager advice, Weaviate / local model server / code-embed / vct-hub endpoint URLs, missing_prereqs list, `ready_to_install` flag with `blocker_messages`.

Side-effect policy (`install.py:1523-1582`, `_run_bootstrap`):
- READ-ONLY by default. Spawns short read-only probes (`python3 --version`, `podman --version`, `nvidia-smi`, `getenforce`, `brew --prefix`, `podman machine list`). All probes timeout-bounded.
- Writes ONLY `state/logs/bootstrap-prepass.json` if `state/logs/` already exists. Does NOT create `state/` if absent — safe to call before install has ever run.
- No network calls; local TCP probes are best-effort and report failures in the envelope rather than blocking.
- `--bootstrap` is mutually exclusive with `--update`, `--lightweight`, `--uninstall`. Combining them returns exit 2 with a clear error. Unknown args are rejected with exit 2 (`install.py:1547-1552`).
- `--bootstrap --install-missing`: side-effectful. Runs `apt-get install -y <pkg>` / `brew install <pkg>` / `winget install --id <id>` flows for missing prereqs, plus `podman machine init` on macOS/Windows if Podman is installed but the daemon is unreachable. Re-detects after install. Returns exit 3 if any install command failed.

Exit codes: `0` detection succeeded; `1` exception (traceback on stderr); `2` bad invocation; `3` `--install-missing` failed.

### Doctor phase (`vco doctor`) — v0.2.91

The envelope above is a PRE-install snapshot. Until v0.2.91 nothing consumed it afterwards: `missing_prereqs` was computed, printed, and dropped, so an assumption that was false (or became false) stayed invisible. `vco_lib/doctor.py` closes that loop — ONE probe engine with three invocation points:

| Invocation | Scope | Where |
|---|---|---|
| End of every install/update | `full` | `install.py::_post_install_probe_phase` → `_run_doctor_phase` (runs on fresh installs too; the re-probe pass ahead of it stays `--update`-only) |
| Launcher boot | `boot` (cheap subset — no subprocess, no network) | launcher wiring |
| On demand | `full` | `vco doctor` / `python -m vco_lib.doctor` (`--json`, `--scope`, `--no-emit`, `--no-auto-fix`) |

It is deliberately **not a new detection codebase**: every probe composes a mechanism that already exists — the npx ladder (`vco_lib/npx_resolver.py`), the `--bootstrap` envelope's `missing_prereqs` (injected by install.py rather than re-derived), WP-A's binary-freshness probe via its Python leg, the deferral registry's own clear probes, and `vco verify-pins`' row collector — with ONE deliberate exception, `disk_space` (v0.2.91), which measures a resource nothing in VCO was watching at all. The exception is bounded on purpose: one `shutil.disk_usage` call per distinct filesystem across the install root and the vct state dir (`vco_lib.paths`), no new subsystem.

Each finding is `ok` / `problem` / `unknown`, and `unknown` never counts as `ok` — a probe that could not run must not read as "all good". Exit code is 1 only when a probe reports a real problem.

**Fix boundary** (§F decision #4): environment-level owed WORK may be re-attempted automatically (the WP-H retry dispatcher re-runs an owed KG seed or code-graph walk once its backend answers — work the user already asked for by installing, idempotent, precondition-gated, attempt-capped). Everything else is surface-only: findings that touch a RUNNING binary are reported, never repaired, per the standing no-auto-restart ruling. The hub's own boot auto-restart (`running_hub_is_stale`) predates that ruling, is the hub's documented contract, and stays grandfathered — the doctor itself restarts nothing.

Findings it defers become registry-classed deferral conditions with the exact remediation command (`npx_missing_mcp_unspawnable`, `disk_space_low`). When install.py drives the phase it passes its in-flight run report as the sink, so those entries ride the run's single authoritative write instead of a second writer behind `finalize()`'s back.

#### Disk-space probe

The doctor probes free disk space on **two** locations — the install root and the vct state dir (`$VCT_STATE_DIR`, else `~/.vct` via `vco_lib.paths.vct_root_dir`) — because they are frequently on different filesystems and either one filling up breaks a different half of the system: the install root starves clones, venvs and dist binaries; the state dir starves `launcher.db`, the hub's lockfiles, RL archives and logs. The two are deduplicated by `st_dev` (falling back to the resolved path string when `stat` fails), so a single-filesystem install reports one mount rather than the same mount twice.

It runs in **both** scopes — `boot` as well as `full` — so launcher boot, the end of every install/update, and `vco doctor` all check it. The dedupe happens *before* the measurement, not after, so the cost is one `shutil.disk_usage` call per distinct filesystem: two on a split install, one when the clone and the state dir share a filesystem. Deliberately cheap enough for the boot path.

| Free space | Severity |
|---|---|
| ≥ floor | `ok` |
| < floor (default **2 GiB**, override `VCT_DISK_SPACE_MIN_FREE_GB`) | warning |
| < 256 MiB | critical |

The comparison is strict: free space exactly *at* the floor is `ok`. A malformed or non-positive `VCT_DISK_SPACE_MIN_FREE_GB` falls back to the 2 GiB default rather than disabling the check (the same policy as `VCO_CG_INJECT_CAP`); fractional values such as `0.5` are legal.

Below the floor the probe emits the `disk_space_low` deferral condition through the locked emitter (`vco_lib.deferral_emit`, never a raw report write), classed **environmental** — a fact about the machine rather than a task — so it renders in the ledger panel's "Records / by-design" group and does not badge. Its `command_to_apply` names `df -h` on the affected mounts, VCO's own reclaimable space (podman prune, `~/.vct/logs`, unused local-model weights), and the env knob. It reaches the user on both surfaces the deferral system already owns: the session-start deferral surface (so Claude sees it at the top of a session, before starting a walk that will fail on write) and the launcher's deferral-ledger panel.

It **clears itself** on the next VCO run whose space check comes back above the floor — the boot doctor, `vco doctor`, the install/update re-probe pass, or a bundle update. Nothing to dismiss by hand. The doctor-side self-resolve exists because the boot doctor does *not* run the re-probe pass (`run_boot_doctor_and_retries` invokes `--scope boot --json`, which only emits), so a re-probe-only clear would have left the entry standing until the user's next `--update`. The one deliberate exception is install.py's sink path: a resolve landing while `InstallDeferralFlow.finalize()` is pending would be resurrected by that run's own write, so the self-resolve stands down there and the `--update` re-probe pass covers it.

A path the probe cannot **measure** (permission denied, IO error, an unstat-able path) reports `unknown`, never `ok` — the same tri-state rule as every other doctor probe. A not-yet-created state dir is not that case: it is measured on its nearest existing ancestor, whose filesystem is the one that would hold it, so a first run gets a real reading.

---

## Bootstrapper Scripts

Two thin shell wrappers (`install.sh` for POSIX, `install.ps1` for PowerShell) probe for a usable Python interpreter, then exec `python install.py "$@"`. The Python installer is the actual logic; the shells exist only because users run `./install.sh`, not `python -c "import urllib.request..."`.

### `install.sh` — Linux/macOS entry point
Probes `python3.13`, `python3.12`, `python3.11`, `python3`, `python` in order, verifies major≥3 AND minor≥11 using a Python-2-safe version probe (no f-strings to survive stray Python 2 on PATH), then delegates to `python install.py "$@"`. Prints per-distro install hints if no suitable Python found.

### `install.ps1` — Windows PowerShell bootstrapper
PowerShell 5.1+ script with the same interpreter probe (`python3.12`, …, `py -3.13/-3.12/-3.11` via Windows `py` launcher). Maps all `install.py` flags to PowerShell switch/string parameters.

<details>
<summary>Details</summary>

`install.ps1` supports the flags the Python installer accepts: `-NoContainers`, `-Gpu`, `-CpuOnly`, `-LowResource`, `-OpenaiKey`, `-Container`, `-Dev`, `-Update`, `-SkipModels`, `-Quiet`, `-NoAgents`, `-NoSkills`. The Windows `py` launcher with version pinning (`py -3.12`) is tried as a secondary probe to handle Windows Store Python stubs.

> `install.ps1` also carries a `-WithMaoAgents` switch that is **obsolete and ignored**: the MAO-tier specialist agents were folded into the standard agent set before v0.2.0 (commit 79c2635b) and install unconditionally unless `-NoAgents` is given. The switch prints a warning and is never forwarded to `install.py` (whose argparse would reject `--with-mao-agents`), so an old invocation keeps installing instead of aborting.
>

</details>

### Python version guard
Both `install.sh` and `install.py` enforce Python ≥ 3.11 (`MIN_PYTHON = (3, 11)` in `_check_python_version()`). On failure it prints OS-specific install hints (apt / dnf / Homebrew / winget).

### `venv` / `ensurepip` soft-prereq check
`_check_prerequisites()` probes `import venv` and `import ensurepip` before creating the venv. On Debian/Ubuntu these are split packages; the function warns and prints the apt fix rather than aborting.

---

## Install Flags

### `--gpu` / `--cpu-only` / `--low-resource`
Three embedding-mode overrides. `--gpu` forces CodeSage-Large-v2 (GPU) for code and qwen3-embedding for text. `--cpu-only` forces both via the local model server. `--low-resource` selects snowflake-arctic-embed2 text + Jina V2 code — both via the local model server. Without any flag: NVIDIA GPU detected → `gpu`; else → `cpu`.

### `--openai-key KEY`
Switches the entire embedding stack to OpenAI `text-embedding-3-small` (1536-dim). Skips GPU detection. The key is stored — never written to `.env` (v0.2.97) — in the launcher keychain's shared `openai_api_key` slot when the vct-hub answers (on a first install it does not yet, so the key lands in the file store `~/.vct-secrets/shared/openai_api_key`); every consumer resolves it from there (`vco_lib.openai_key`) — and from nowhere else: since v0.2.98 neither `$OPENAI_API_KEY` nor a per-project `openai_api_key` binding nor the consuming project's own `.env` is a source, because a project shell may export its own key under that name and a project's key must never be spent on VCO. A machine whose VCO embeddings were paid for by an exported `$OPENAI_API_KEY` gets a durable update-ledger entry naming the slot to fill, never a silent stop. Every run that accepts the flag stores it — install, re-install, `--update`, `--lightweight`; runs that store nothing (`--uninstall`, `--desktop-icon-only`, `--adopt-project-dry-run`, `--no-adopt-project`) refuse it with an error. A value given on the command line is visible to other local users and kept in shell history — setting it in the launcher (Preferences → Secrets) avoids that. An older root `.env` whose `OPENAI_API_KEY=` line VCO wrote (under `# OpenAI (for embeddings)`) has that line removed on the next install/update once the stored value provably equals it (the value is read with the one `.env` grammar — `export`, one quote pair, CRLF); a value that does not parse as one clean token, or differs from the store, is left and reported.

### `--no-containers`
Skips all Docker/Podman service setup. Useful for CI or when services are managed externally. `.env` is still written; agents/skills are still installed.

### `--container docker|podman`
Forces a specific container runtime instead of auto-detecting, and records it as your choice (`state/install/runtime.confirmed` — VCO never switches away from a runtime chosen this way). Without it, auto-detection prefers Podman on every OS; Docker is the fallback.

### `--skip-models`
Skips pulling local models after containers start. Models can be provisioned manually later with `python -m vco_lib.embedding_pull_plan ensure`.

### `--dev`
Installs `requirements-dev.txt` in addition to `requirements.txt` inside the venv.

### `--update`
Re-installs deps and restarts services, but skips `.env` and `settings.json` creation (preserves user edits).

### `--with-agents` / `--no-agents`
Default-on. Delivers the bundled agent templates from `templates/agents/free/` into the install root's own `.claude/agents/` through the bundle engine (the same hash-compare / adopt-with-backup rules as a project's bundle update); `--no-agents` skips the `agents` kind. Nothing is written to `~/.claude/agents/`.

### `--with-skills` / `--no-skills`
Default-on. Delivers the skill directories from `templates/skills/` into the install root's own `.claude/skills/` through the bundle engine; `--no-skills` skips the `skills` kind. `.md` files get placeholder substitution; other files are copied raw. Nothing is written to `~/.claude/skills/`.

### `--no-compile`
Skips Step 11b (bytecode pre-compile of orchestrator Python modules). Default is to run `python -m compileall` against `VCThelpers/`, `claude_mcp_servers/`, `tools/`, `vco_lib/`, and `.claude/scripts/` so first-import is ~50-200ms faster per cold module. Best-effort: per-directory failures warn but never abort. Cross-OS via stdlib `compileall`. Skip in dev/CI runs where the speedup doesn't matter.

### `--telemetry on|off`
Explicit telemetry consent for the generated `.env`. Default is prompt-on-TTY; non-interactive defaults to `off`. The generated `.env` always contains an explicit `VCT_TELEMETRY=true|false` line so consent state is auditable (`VIBECODED_TELEMETRY` is only a read-time alias in the telemetry module).

### `--yes`
Non-interactive mode: accept all defaults (telemetry=off, confirm all uninstall prompts).

### `--quiet`
Minimal output. Also suppresses interactive optional-companion prompts (e.g. lean-ctx detection).

### `--uninstall`
Switches the installer to uninstall mode. Pairs with `--keep-data`, `--remove-projects`, `--dry-run`.

---

## Installation Steps

### Step ordering (1/10 … 10/10)
install.py runs 10 numbered steps: (1) Python version, (2) system detection, (2b) optional companions, (3) venv creation, (4) dependency install (pip + editable `vco` CLI and `weaviate_mcp`), (5) container services, (5b) orchestrator-root `.claude/` install via the ONE bundle engine (`install-bundle`), (6) local-model wait, (7) model pull, (7b) Weaviate collection bootstrap, (8) `state/` creation + `vct-hub` deploy/start, (9) configuration write, (10) Claude CLI check. Followed by Step 11 (initial code graph analysis) and an optional Step 11b (bytecode pre-compile, opt-out via `--no-compile`).

### Idempotency
Each step checks before acting. Venv creation is skipped if `.venv/bin/python` exists. `.env` write is skipped if `.env` already exists. Agents/skills skip files already present. Weaviate collection creation is skipped per-collection if it already exists (tolerates 422 "already exists" race). Container start probes service ports first and skips services already running.

### Placeholder substitution in agent/skill templates
`_install_agents_and_skills()` replaces `{{ORCHESTRATOR_ROOT}}`, `{{PROJECTS_ROOT}}`, and `{{HOME}}` in all `.md` files before copying. This embeds absolute paths into agent definitions at install time so they work regardless of how the CLI invokes them.

### `.env` generation
`_write_env_config()` writes the orchestrator root's `.env` through the one `.env` writer (`vco_lib.install_env.write_orchestrator_env` → `vco_lib.env_template.apply_env_template`). A new file starts with the install-time keys (`WEAVIATE_GRPC_PORT`, `EMBEDDING_MODEL`, `EMBEDDING_DIMS`, `CODE_EMBED_BACKEND`, `CODE_EMBED_MODEL`, `CODE_EMBED_DIMS`, `CODE_EMBED_SERVICE_URL`, `EMBEDDING_PROVIDER`, `VCT_TELEMETRY` — the OpenAI key is never among them, see `--openai-key`), followed by the VCO-managed block with the canonical keys (`WEAVIATE_URL`, `LOCAL_MODELS_URL`, `ACTIVE_EMBEDDING`, `KG_COLLECTION`, `DEVELOPMENT_COLLECTION`, `SHARED_KG_*`, …). An existing file only gets keys ADDED to its block (fill-only); `--update` does the same through `_reconcile_env_keys`.

### `.claude/settings.json` generation
Step 9 (`_root_settings_step()`): on a fresh install, `_configure_claude_settings()`, a thin shim over `vco_lib.self_install.configure_root_settings()`, writes the root's `.claude/settings.json` — the shipped settings template plus VCO's defaults (base `permissions.allow` rules and an `env` block with the service URLs and embedding config) when the file is missing, a refresh of the keys listed in `_vco_managed_keys` when it carries that marker, and a `settings.json.vco-new` sibling plus a deferral when it is a file VCO does not manage. In both install and `--update`, `vco_lib.self_install.route_root_machine_env()` then moves this machine's service URLs and `GRPC_PORT` to `.claude/settings.local.json` (only values equal to VCO's defaults; a value you changed stays).

---

## Container Start

### Shared-service reuse
Before starting anything, install.py (through `vco_lib/service_detection.py` and `service_reconcile.py`) probes the VCO ports **and** the upstream defaults (Weaviate 8081/8080, local models 11435, foreign Ollama 11434), content-fingerprints what answers (VCO marker classes / models), and reconciles the launcher.db `service_endpoints` rows against the live evidence. A Weaviate that already holds VCO data is adopted. A third-party **Ollama** is only described and left running, untouched; VCO starts its own llama.cpp local model server instead. A third-party **Weaviate** with no VCO data is never adopted or duplicated unattended: the install waits for an explicit choice — the launcher's adoption dialog, the onboarding wizard, `python -m vco_lib.service_endpoints adopt|use-vco-copy`, or `install.py --service weaviate=…` — and records the `service_adoption_confirmation_required` deferral until then. Compose invocations name only the `vco_managed` container-backed services (`--no-deps`); adopted containers are started by name only and never removed or recreated. Multiple installs on the same machine share one Weaviate / local model server; isolation is by KG collection namespace, not separate containers.

### `VCT_FORCE_SEPARATE_CONTAINERS=1` escape hatch
Bypasses the service-reuse check and brings up every service under this install. Give each stack its own ports through the rows — `install.py --service <svc>=vco:<port>` or `python -m vco_lib.service_endpoints move` — not by hand-editing env files.

### compose command resolution
`_get_compose_command()` tries `podman-compose` → `podman compose` → falls back on Podman. For Docker it tries `docker compose` (v2 plugin) → `docker-compose` (standalone).

### GPU overlay
When `--gpu` / NVIDIA GPU detected, `docker-compose.gpu.yml` is passed as a second `-f` overlay and `--profile gpu` is added. Adds NVIDIA device reservations to both `local_models` and `code_embed` services.

### 15-minute container start timeout
`compose up -d` has a 900s subprocess timeout. On failure, stderr is scanned for "cannot connect" / "daemon" (→ systemd/Desktop hint) and "address already in use" / "bind" (→ VCT_FORCE_SEPARATE_CONTAINERS hint).

### Local-model health wait
`_wait_for_ollama()` polls `/v1/models` every 2s for up to `HEALTH_TIMEOUT=120s`. Timeout is non-fatal — installer continues and prints a warning.

### Native local model server runtime (step [2c/10], v0.2.111)
On Windows and macOS `vco_lib.local_model_server.native.install_step` places the native `llama-server` before anything is composed (Linux keeps the container and the step does nothing): it picks the backend ladder from the detected hardware (Windows NVIDIA `cuda` → `cpu`; Windows AMD `hip` → `vulkan` → `cpu`; Apple Silicon `metal`; otherwise `cpu`), asks consent once through `vco_lib.install_prompts` (a GPU runtime on Windows and every macOS download; `--yes` / `--quiet` / no TTY is not consent), downloads each pinned asset over HTTPS, refuses it past its pinned size, verifies its SHA-256, extracts it with `vco_lib.safe_extract` into `<runtime root>/.staging/<sha256>/`, and, once `llama-server --list-devices` run from staging has answered, promotes it by rename to `<vct_root>/local-models-runtime/<backend>/` as that list decides (`gpu_verify.l1_verdict`, the one L1 decision): the `cpu` build whatever it lists; `cuda` / `hip` / `vulkan` only when it lists a hardware device of their kind (otherwise the rung fails `no_device` and the ladder goes on); `metal` — the only macOS build — either way, recorded as `gpu: cpu` when it lists none (it then serves on the CPU); an Intel Mac's `cpu` build is recorded as `gpu: metal` when it lists a Metal device. A binary whose `--list-devices` does not answer is never placed. It then records `backend`, `release`, `asset`, `sha256`, `gpu`, `exe` in the install record and writes the launch descriptor the hub's supervisor executes (`vco_lib.local_model_server.launch`: `launch.json` beside the native preset). Every way of ending on the CPU while a GPU is present writes `local_models_runtime_missing` and/or `local_models_gpu_unavailable`; a "no" at the NVIDIA-driver question stops the install before anything changed.

### Is the GPU used? (v0.2.111)
`vco_lib.gpu_verify` is the one home of the check, in three layers: L0 (did the device reach the container — `vco_lib/install_services_up.py::_gpu_post_start_check`, after compose-up), L1 (does `llama-server --list-devices` list a hardware GPU of the row's `gpu` kind — a software renderer never counts) and L2 (did a loaded model offload layers: one short test load). Install runs L0 for the container and L1 from staging in step [2c]; every session start (`ensure-containers.{sh,ps1}` → `python -m vco_lib.gpu_verify --session`, detached) runs L1 plus L0 for a Linux container row and caches the verdict in `<install root>/.claude/state/local_models_gpu.json` for the Services page; only the on-demand `vco doctor` runs L2. `unknown` emits and resolves nothing, and replaces the cached verdict with its own kind (so the Services page shows no stale pill). The rows: `compose_gpu_device_missing` (L0), `local_models_gpu_unavailable` (L1), `local_models_gpu_not_offloading` (L2).

### Model provisioning
The installer provisions exactly the models in the selected configuration through `machine_provision`, reusing an existing model-store blob or trying the registry's ordered Hugging Face sources. Every file is checked against its pinned SHA-256 before use; the local model server is then reloaded and its `/v1/models` readiness is checked. No `/api/pull` call is used.

### Weaviate collection bootstrap
`_ensure_collections()` reads the existing schema, then POSTs only the missing collections (`KG_COLLECTION` and `DEVELOPMENT_COLLECTION`). Handles 422 "already exists" race gracefully. Code-graph collections are excluded — they are shared machine-wide and created lazily by the MCP server on first write.

---

## Existing Volume Detection

### Volume probe on start
`_detect_existing_volume_paths()` calls `<runtime> volume inspect <name>` (read-only) for all canonical and historical volume names. Prints mountpoints and sizes (best-effort `du -sk`). When found, no bind-mount override is generated.

### Destructive-op firewall
`install.py` never shells out to `volume rm` or `compose down --volumes`. The uninstaller prints the equivalent commands as manual steps but does not execute them. The Launcher's `migrate_volumes` function is the only allowed caller of `volume rm`.

---

## Sanity Checks

Three scripts at three different levels of cost. `check-install.sh` runs in seconds with no network or containers (CI default). `test-install.sh` does an end-to-end install in a clean Ubuntu container (~3-5 min, opt-in). `check-no-secrets.sh` is a pre-commit gate against historically-leaked tokens.

### `scripts/check-install.sh` — static CI gate
Runs without network or containers. Checks: `bash -n install.sh` syntax, `shellcheck` (optional), `python3 -m py_compile install.py`, `install.py --help` exit 0, PowerShell parse via `pwsh` (optional), `pip install --dry-run -r requirements.txt` resolver check, scan for hardcoded personal paths, scan for stale private-module refs, and image-tag pinning in compose files (warns on `:latest` but only fails on non-intentional tags).

### `scripts/test-install.sh` — container-based smoke test
Opt-in, requires Docker or Podman, takes ~3-5 minutes. Launches a clean `ubuntu:22.04` container, copies the repo in, runs `install.py --no-containers --skip-models --no-agents --no-skills`, then asserts: `.venv/bin/python` exists, `pip list` works, `.env` was created. Supports `RUNTIME=docker` and `IMAGE=ubuntu:24.04` overrides.

### `scripts/check-no-secrets.sh` — pre-commit token blocklist
Scans the git-tracked tree for historically-leaked secrets. Wire as a pre-commit hook: `ln -sf ../../scripts/check-no-secrets.sh .git/hooks/pre-commit`. Supports `--staged` and `--all` modes. Exits non-zero with instructions to replace with placeholders if any match is found.

---

## Uninstall

### `uninstall.sh` — shell wrapper
Same Python interpreter probe as `install.sh`, then `exec python install.py --uninstall "$@"`. Passes through `--keep-data`, `--remove-projects`, `--dry-run`, `--yes`.

### `python install.py --uninstall`
Each category is confirmed separately (or auto-yes with `--yes`), in this order: [1] stop containers via `compose down`; [1b] remove legacy VCO containers that `compose down` cannot reach because the current compose file no longer names them (e.g. `vct_code_embed` from an older install folder) — `vco_lib/uninstall_containers.py`, an exact `vco_*`/`vct_*` name list read from the container-naming SSOT (`vco_lib.containers.vco_prefixed_container_names`), removed with `<runtime> rm --force` only when the container's `com.docker.compose.service` label is the VCO service that name belongs to; never `--remove-orphans` (the project name `infrastructure` is generic) and never a volume; [2] print volume cleanup commands manually (never executes `volume rm` itself); [3] stop what holds the state dir open BEFORE any state is removed (`vco_lib/uninstall_quiesce.py`): the model gateway — only when the daemon's own `model-gateway.pid` names a live process whose command line is one of the argvs VCO starts it with (`boot_service.gateway_exec_candidates`: the install venv's `vct-model-gateway` script or `<venv python> -m model_router`); asked interactively, stopped with `--yes`, terminated after a re-check (it has no shutdown endpoint), re-checked again just before [8] in case its boot unit restarted it, and a pid file naming any other process is reported, never acted on — then `vct-hub --stop` (lockfile-driven, waits for the hub to exit) and the launcher GUI — a running launcher counts as VCO's only when its executable is one of the exact paths VCO installs it to (`uninstall_artifacts.launcher_exe_paths`: `%LOCALAPPDATA%\vct-launcher\`, `~/.local/share/vct-launcher/`, a VCO `VCT Launcher.app`, the clone's `launcher/dist/`, `~/.vct/bin`, `$VCT_LAUNCHER_BIN`); interactively you are asked to close it and a still-running one is stopped only on a yes, `--yes` stops it, and a process merely named like the launcher is reported and never touched; [4] scrub orchestrator MCP entries from `~/.claude.json` while preserving user's other MCP servers; [5] boot autostart entries (container stack, `vct-hub --unregister-boot`, model gateway); [6] per-project `.claude/` removal (opt-in, `--remove-projects`); [7] what install placed OUTSIDE the clone (`vco_lib/uninstall_artifacts.py`): the prebuilt launcher in `%LOCALAPPDATA%\vct-launcher\`, the `VCT Launcher.lnk` shortcuts, the macOS `VCT Launcher.app` (bundle id checked), the Linux flat binary and `vct-launcher.desktop` entries — exact VCO names only; [8] the WHOLE VCO state dir (`vco_lib/uninstall_state.py`, owner ruling 2026-10-16): `~/.vct` (`%USERPROFILE%\.vct`) or `$VCT_STATE_DIR`, resolved by `vco_lib.paths.vct_root_dir` — `launcher.db` with its `-wal`/`-shm`, the hub DB and tokens, the model-gateway state, logs, caches, `license.key` and the RL training data (`retrieval_rl_data/`); a `$VCT_LAUNCHER_DB_PATH` database outside it goes too, with its siblings. No link or junction inside is followed (the link itself is removed, never its target); a file that cannot be removed (in use) is reported and the walk continues; `backups/kg-reviewer-outside/` (copies of your own files) is kept. The step REFUSES a dir that is not plainly VCO's — a dir that is itself a symlink or junction (walking it would delete the target's contents; the plan names the target for you to remove by hand), a filesystem/drive root, your home directory or an ancestor of it, a dir that is or contains `~/.vct-secrets` or the orchestrator clone, a dir not named `.vct` without an explicit `VCT_STATE_DIR`, or an explicit `VCT_STATE_DIR` with another name that holds none of VCO's state files — and then removes only the exact VCO names there (`launcher.db` + siblings, the model-gateway state files, and step [7]'s state files `state/engine-start.lock`, `state/codegraph-walk-claims/*.lock`, `model-guidance.json`, `logs/engine-start*.log`). An explicit `VCT_STATE_DIR` with another name that does hold VCO's files is not removed whole either: only VCO's own top-level entries go (`vco_lib.uninstall_state.VCO_OWNED_NAMES` / `VCO_OWNED_PREFIXES` — `launcher.db*`, `hub.*`, `model-gateway*`, `retrieval_rl_data/`, …), the folder and everything else in it stay, entries with a generic name VCO also uses (`logs/`, `data/`, `state/` …) are listed as left in place, and step [7] still removes its exact-name state files inside them. The step [8] question names what it will actually remove (the whole dir, VCO's own entries, or the exact names after a refusal). Step [3] identifies the gateway's console script only as the executable, argv[0], or the script a Python interpreter runs — the script path anywhere else on a command line (`cp`, an editor) is not the gateway. Step [1b] leaves the current stack's canonical-named container to step [1] also when its `working_dir` label is blank (some podman-compose versions), matching it by its compose project instead. `--dry-run` lists the state dir with its size, file count and the RL-training-data note, and the processes step [3] would stop. Step [8] removes nothing while vct-hub, the VCO launcher or the VCO model gateway (same identification as step [3]) is still running — it is skipped with a line telling you to close it and re-run. Steps [3] and [8] are never auto-approved by a non-interactive stdin alone: without a terminal, or with `--quiet`, they need an explicit `--yes` (the other steps keep the existing auto-yes for non-interactive runs).

### `--dry-run` for uninstall
Prints the full plan and exits without touching anything.

### `--keep-data`
Suppresses the volume cleanup step ([2]) entirely: the container volumes — KG vectors, local-model weights, code embeddings — are preserved. It keeps nothing else: step [8] still removes the whole VCO state dir, the RL training data (`retrieval_rl_data/`) and `license.key` included, unless you decline that step (interactively) or run without `--yes` on a non-interactive stdin.

### `~/.vct-secrets/` is never touched
Both the installer and uninstaller explicitly state this. User's GitHub PAT, Supabase keys, etc. survive uninstall.

### Selective MCP entry removal
The uninstaller removes exactly the names in `vco_lib/mcp_scan_rules.toml` `[bundled].uninstall_scrub_names` from `~/.claude.json` — `weaviate-kg`, `playwright`, `vct-coordination` and the retired `ollama`, `search`, `code-embedding`, `mermaid`, `excalidraw` — leaving any user-added servers intact. `playwright`, `mermaid` and `excalidraw` are also common third-party MCP names, so those three are removed only when the entry is VCO-shaped (`uninstall_scrub_shape_gated`).

---

## vct-secrets CLI

The point of `vct-secrets` is that secrets stop ending up in `.env` files, in `ps` output, in shell history, and in `~/.claude.json`. They live as 600-mode files under `~/.vct-secrets/`, and they reach the consuming process via `exec env -i KEY=value CMD` rather than via the parent environment.

### Overview
Single Bash script at `tools/vct-secrets/vct` (~600 lines, zero deps beyond bash 4+ and GNU coreutils). Stores secrets in `~/.vct-secrets/` with a two-tier layout: `shared/<key>` for cross-project secrets, `projects/<NAME>/<key>` for project-scoped overrides. Resolution is project-first, then shared.

<details>
<summary>Details</summary>

Phase 1 is Bash for auditability and zero-dependency deployment. Phase 2 will replace the script with a Rust binary distributed by the VCT Launcher. The on-disk layout (`~/.vct-secrets/`) and CLI contract are stable — all consumers (git credential helper, MCP wrappers, hooks) keep working through the transition.

</details>

### `vct list [--project NAME]`
Lists secret key names (never values) for a project or for `shared/` if no `--project` given.

### `vct set --project NAME --key KEY`
Reads the secret value from stdin only — `--value` is explicitly forbidden to prevent shell-history capture. Refuses interactive TTY stdin unless `--confirm-tty` is given. Writes atomically: `mktemp` → `cat > tmp` → `mv tmp target` → `chmod 600`. Appends a `set` entry to `audit.log`.

### `vct get --project NAME --key KEY [--trusted]`
Prints secret value to stdout. Refuses unless `--trusted` is given when stdout is a TTY (a tripwire against accidental terminal scrollback / clipboard capture) or when `CLAUDECODE` is set (an agent's stdout is the chat). An agent's bare `vct get` is refused by the `pre-tool-use` hook either way; a captured or piped one passes. Prefer `vct exec` for most use cases.

### `vct exec --project NAME --secret KEY[=VAR_NAME]... -- CMD [ARGS...]`
Resolves secrets, validates all exist before running anything (fail-fast), then `exec env -i <safe-env> KEY=value CMD`. Secrets never appear in `ps` output, shell history, or `set -x` traces.

<details>
<summary>Details</summary>

`KEY=VAR_NAME` syntax lets you rename the secret when injecting: `--secret github_pat=GITHUB_TOKEN` injects the value of `github_pat` as `$GITHUB_TOKEN`. Multiple `--secret` flags are allowed. All secrets are resolved up-front before `exec`; if any are missing the command is not run (exit 2). Without `--preserve-env`, only a minimal safe env (`PATH HOME USER LOGNAME TERM LANG SHELL PWD TMPDIR`) is carried through.

</details>

### `vct revoke --project NAME --key KEY [--yes]`
Deletes the secret file for a project. Prompts for confirmation unless `--yes`. Returns exit 2 if not found.

### `vct copy --from-project SRC --to-project DST --key KEY [--yes]`
Explicit cross-project copy with confirmation prompt. Preserves `chmod 600`. Audits as `copy` op.

### `vct migrate-from-env FILE --project NAME [--dry-run]`
Parses a `.env` file (KEY=VALUE lines, `#` comments, quoted values, optional `export` prefix). Stores each valid key atomically. Dry-run shows what would import. On success, renames the source file to `FILE.migrated` to prevent accidental reuse.

### `vct doctor`
Audits `~/.vct-secrets/` permissions. Fixes any directory with mode ≠ 700 and any secret file with mode ≠ 600. Never reads secret contents.

### `vct detect-project`
Walks up from `$PWD` looking for a `.vct-project` file. Prints its first line (the project name). Used by the git credential helper and other consumers to auto-scope secrets.

### Key / project name validation
All key and project names are validated against `[A-Za-z0-9_.-]`, max 128 chars. Path-traversal patterns (`..`, `/`, leading `-`, control chars) are rejected at the `validate_name()` call site.

### `umask 077`
Set at script top-level. Ensures all files created by `vct` are created with restrictive permissions by default.

### Audit log format
Append-only JSONL at `~/.vct-secrets/audit.log` (mode 600). Each line: `{"ts":"…ISO8601…","op":"set|get|exec|revoke|copy","project":"…","secrets":[…],"caller_pid":12345,"caller_cmd":"…"}`. Secret values are never written; only key names are logged.

---

## Secrets Architecture

### `~/.vct-secrets/` directory layout
```
~/.vct-secrets/          (mode 700)
├── vct                  (mode 755) — CLI
├── git-credential-vct   (mode 755) — git credential helper
├── audit.log            (mode 600) — append-only JSONL
├── shared/              (mode 700)
│   └── github_pat       (mode 600)
└── projects/
    └── <NAME>/          (mode 700)
        └── <key>        (mode 600)
```

### Project-first resolution order
1. `~/.vct-secrets/projects/<NAME>/<key>` (project-scoped)
2. `~/.vct-secrets/shared/<key>` (shared fallback)
3. Exit 2 — no leak to environment

### Secrets never on argv or in `.env` files
The `vct exec` model ensures secrets are injected as env vars at process exec time. The git credential helper and the bundled hooks read secrets at runtime from the store, not from `~/.claude.json` or any checked-in file.

### `VCT_SECRETS_DIR` override
Set this env var to relocate the secrets root. Default: `~/.vct-secrets`. Useful for testing and multi-user setups.

### `.vct-project` marker file
A file placed at the project root (one line = project name) used by `vct detect-project` and the git credential helper to auto-scope to the correct project's secrets without requiring explicit `--project` flags.

---

## Git Credential Helper

> The `search` MCP and its `claude_mcp_servers/search_mcp/wrapper.sh` were
> deleted in v0.2.101. The wrapper's `GITHUB_TOKEN` resolution lived there;
> the `github_pat` secret is now consumed only by the git credential helper
> and the bundled hooks that talk to GitHub, through the same two-stage
> env-first → resolver-helper path.

### `git-credential-vct` — GitHub credential helper
At `tools/vct-secrets/git-credential-vct`. Registered via `git config --global credential.https://github.com.helper '!<path>'`. Only responds to the `get` operation (never stores). Resolution order for `github_pat`: (1) walk `$PWD` upward for `.vct-project` → use `projects/<name>/github_pat`; (2) fallback to `VCT_PROJECT_ROOT_PATTERN/<segment>/` heuristic; (3) `shared/github_pat`; (4) the token saved in the launcher (OS keychain), asked through the shipped resolver with the repo's project first, then the VCO checkout. Refuses to read files with perms other than 600 or 400. Names the store that answered on stderr, never the value. Runs on bash 3.2 (macOS). Register the script inside the VCO checkout: a copy is not updated and finds the launcher only through `VCT_ORCHESTRATOR_ROOT`.

---

## Migration Helpers

### `migrate-shared.sh` — flat → structured migration
Moves legacy flat `~/.vct-secrets/<key>` files (from pre-v0.1 layout) into `~/.vct-secrets/shared/<key>`. Refuses if destination already exists. Supports `--dry-run`.

### `tools/vct-secrets/MIGRATION.md`
Step-by-step guide for manual migration from flat secrets to the structured layout, plus the upgrade path from `.env` files.

---

## Infrastructure / Compose

### `infrastructure/docker-compose.yml` — base services
Three services: `weaviate` (pinned `cr.weaviate.io/semitechnologies/weaviate:1.37.18`, ports `8081:8080` + `50052:50051`, named volume `weaviate_data`, healthcheck via `wget --spider`, a host-sized memory limit — see "Weaviate memory and compression" below), `local_models` (pinned `ghcr.io/ggml-org/llama.cpp:server` by digest — llama.cpp's `llama-server`, port `11435:11434`, named volume `ollama_data` for the read-only Ollama model store at `/root/.ollama` plus the provisioned `/models` directory), and `code_embed` (custom-built from `claude_mcp_servers/code_embedding_service`, port `11440`, volume `code_embed_cache`, profile `gpu` — only started with `--profile gpu`).


### Weaviate memory and compression (v0.2.105)

- **Memory limit.** Install sizes a container memory limit from the host's RAM — 40% of it, at least 2 GiB, at most 32 GiB, rounded down to 256 MiB (8 GB host → 3 GiB, 16 GB → 6.25 GiB, 64 GB → 25.5 GiB) — and writes it to `infrastructure/.env` as `VCT_WEAVIATE_MEM_LIMIT`; the compose file reads it as `mem_limit`. The rest of the RAM is left for the local model server, the code-embedding service and the desktop. The formula lives in `vco_lib/weaviate_memory.py`. To choose your own value, export `VCT_WEAVIATE_MEM_LIMIT` (for example `12288m`, or `0` for no limit) before running the install/update; install then leaves it alone. Without the key (a compose run that never saw install's `.env`) there is no limit, as before.
- **Staying below the limit.** `LIMIT_RESOURCES=true` sets Go's soft memory limit to 80% of the container limit and `GOGC=50` collects garbage when the heap grows by half (Go's default lets it double). Near the soft limit Weaviate refuses a write batch with `not enough memory` instead of growing; that write fails and is reported, and because Weaviate never recorded the new content, the next sync of those files writes them again. Without a container limit the soft limit is effectively infinite — Weaviate's own guards never fire — which is why the limit is set. The read-only memory guard stays off (`MEMORY_READONLY_PERCENTAGE=0`): on this Weaviate version it loads every collection when it fires.
- **Restart after an out-of-memory kill.** `restart: unless-stopped` restarts the container if the kernel kills it at the limit (verified under rootless podman). Writes are on Weaviate's write-ahead log first, so a kill loses no acknowledged data.
- **Collections load on first use.** `LAZY_LOAD_SHARD_COUNT_THRESHOLD=0` keeps a project's collections out of memory until something reads them (from 1.36.6 Weaviate otherwise loads every collection at startup). Once loaded, a collection stays in memory until Weaviate restarts.
- **Compression.** Vectors are kept in memory with 8-bit rotational quantization (RQ-8): four times smaller, full vectors stay on disk for re-ranking the top results. Measured on VCO's own vectors before it shipped, recall@10 against exact search was 1.000 for text and 0.997–0.999 for CodeSage code vectors — the same as without compression. New collections get it from `DEFAULT_QUANTIZATION=rq-8`; existing ones are switched by install/update step 7e (`vco_lib/weaviate_vector_index.py`), which only changes index settings — nothing is dropped, copied or re-embedded. It reads one object of each collection it changes first: Weaviate applies the switch to a collection that is not loaded only on that collection's next write (verified on 1.37.18), so loading it makes the compression happen during the update. Those collections then stay loaded, compressed, until Weaviate restarts; the step runs again on later updates but changes, and so loads, nothing that already has the settings. It leaves alone any collection that is not VCO's and any vector that already uses another compression. On a Weaviate older than 1.32 — an adopted one, or VCO's own while its new image could not be downloaded and the old container was kept — the step changes nothing at all, the cache cap included, and the install log and summary say why (`skipped (Weaviate 1.28.4 is older than 1.32.0 …)`): those versions treat a collection's vector configuration as immutable, so VCO does not send them a schema update; the first update that runs on 1.32 or later does the work. If Weaviate cannot be reached or refuses, the run records `weaviate_vector_index_update_failed` and the next update retries. **The first update after the upgrade is the slow one:** it loads and compresses every VCO collection that is not compressed yet, one after another, so Weaviate's memory use rises during that step (bounded by the memory limit above) and, on a small machine with large collections, the step can take minutes or fail for a collection — which is then retried by the next update; later updates find the collections already compressed and load nothing.
- **Vector cache cap.** Each index keeps at most 500,000 (code collections) or 100,000 (knowledge/docs collections) vectors in memory — above the largest real collections seen, because Weaviate empties a full cache whole and refills it from disk. A cap you set yourself on a collection is kept. The values live in `vco_lib/weaviate_vector_index.toml`, read by both the Python side and the launcher.
- **Upgrading from 1.28.4.** An existing install's update recreates `vco_weaviate` with the new image, limit and settings on the same data (data-identity checked before the recreate, as for every recreate); a 1.28.4 data folder opens in place on 1.37.18 with objects, vectors and search results unchanged (verified before shipping). Weaviate cannot be downgraded afterwards. Before recreating Weaviate or the local model server the update downloads the pinned image (`vco_lib/compose_image_prepull.py`): a recreate whose download then fails would remove the running container with nothing to replace it, so when the download fails (a registry rate limit, no network) that service keeps running on its current image and the run records `service_image_pull_failed`; the next update retries.

<details>
<summary>Details</summary>

All three services use named volumes with default container-engine paths. Host ports come from the `service_endpoints` rows: `vco_lib/compose_env.py` writes them (plus the data-source knobs) into `infrastructure/.env`, which the compose file substitutes — the file is VCO-written, never hand-edited. Move a service with `python -m vco_lib.service_endpoints move` or the launcher's Services page. Image tags: Weaviate and local models are pinned for supply-chain reproducibility. `check-install.sh` warns on any `:latest` tags it finds in compose files.

</details>

### `infrastructure/docker-compose.gpu.yml` — GPU overlay
Compose override that adds NVIDIA device reservations to both `local_models` and `code_embed` services. Applied with `-f docker-compose.gpu.yml --profile gpu`. Requires NVIDIA Container Toolkit.

### Port assignments (defaults)

| Service | Host port | Container port |
|---|---|---|
| Weaviate HTTP | 8081 | 8080 |
| Weaviate gRPC | 50052 | 50051 |
| Local models | 11435 | 11434 |
| code_embed | 11440 | 11440 |

---

## Environment Configuration

### `.env` generated by installer
The repo does not ship a top-level `.env.example`. `install.py::_write_env_config` writes the `.env` at install time: the install-time keys (`WEAVIATE_GRPC_PORT`, `CODE_EMBED_SERVICE_URL`, `EMBEDDING_MODEL`, `CODE_EMBED_BACKEND`, `CODE_EMBED_DIMS`, `EMBEDDING_PROVIDER`, telemetry opt-in `VCT_TELEMETRY=false`; the OpenAI key is stored in the secrets store, never here), then the VCO-managed block with infrastructure URLs (`WEAVIATE_URL`, `LOCAL_MODELS_URL`), KG collection names (`KG_COLLECTION`, `SHARED_KG_COLLECTION`) and `ACTIVE_EMBEDDING`. See `docs/CONFIGURATION.md` → "`.env` template management". The launcher subtree ships its own `launcher/.env.example` for the SvelteKit / Supabase auth client.

### `VCT_TELEMETRY` env var
Explicit opt-in flag (default `false`): the telemetry master switch. Written first by `install.py` based on the telemetry consent prompt; afterwards changed only through `vco_lib/telemetry_switch.py` — the launcher's Telemetry toggle (Preferences → Privacy) and `vct-cli telemetry on|off`. `VIBECODED_TELEMETRY` is still read as an alias; nothing writes it.

### `ACTIVE_EMBEDDING` env var
Controls which named vector is used for KG searches. Recognized values in `claude_mcp_servers/weaviate_mcp/server.py`: `qwen3` (default → `qwen3_embed` slot), `openai` (→ `openai_embed`), and any other value (treated as legacy → `ollama_embed` for KG / `ollama_code_embed` for code). For the `--low-resource` install profile `install.py` writes `ACTIVE_EMBEDDING=arctic`; the MCP's branch-by-negation mapping routes it to the legacy slot. Switch without reindexing as long as the target slot is populated.

---

## Requirements

### `requirements.txt` — production dependencies
Pinned floors: `mcp>=1.0`, `fastmcp>=0.1`, `weaviate-client>=4.9`, `aiohttp>=3.9`, `httpx>=0.27`, `requests>=2.31`, `pydantic>=2.0`, `pyyaml>=6.0`, `watchdog>=4.0`, `asyncpg>=0.29`, `sentence-transformers>=3.0`, `transformers>=4.40.0,<5.0.0` (capped for CodeSage Conv1D compatibility), `torch>=2.0`, `fastapi>=0.111`, `uvicorn>=0.30`, `psutil>=5.9`. All licenses MIT, Apache 2.0, or BSD-3-Clause.

---

## BOOTSTRAP.md — Install Playbook

### Path A vs Path B
`BOOTSTRAP.md` is the first file read by AI assistants opening the repo. Cleanly separates "you came from VCT Launcher" (Path A — services already running, nothing to do) from "you cloned from GitHub" (Path B — manual install steps).

### Troubleshooting table
Documents common failure modes with causes and fixes: `hybrid_search` returns nothing, hooks don't fire (`VCT_DISABLE_HOOKS=1`), GitHub auth errors, code-graph returns nothing (run analyze first), slow/missing local models, container runtime not detected.

### vct-secrets manual setup snippet
BOOTSTRAP.md shows the exact commands to set up `~/.vct-secrets/` manually (for Path B users): `mkdir -p`, `chmod 700`, `cp vct`, `chmod 755`, `echo "ghp_…" | vct set --project SHARED --key github_pat`.

---

## vct-secrets Tests

### `tools/vct-secrets/tests/test_vct.sh`
18 tests covering: set/get/exec/revoke/copy round-trips, `migrate-from-env` with quoted values and comments, `doctor` permission fixing, and permission enforcement (refuses TTY get without `--trusted`, refuses set via argv). Run with `bash tools/vct-secrets/tests/test_vct.sh`.
