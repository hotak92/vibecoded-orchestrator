# Getting Started

This guide walks you through installing the orchestrator, configuring your first project, and understanding what runs during a normal Claude Code session.

## Prerequisites

The `first-install.{sh,command,bat}` shims and `install.sh` / `install.ps1` auto-install missing prerequisites (Python 3.11+, Node.js 18+, Podman) via the platform package manager. They prompt before invoking sudo / brew / winget — pass `--yes` or `--non-interactive` to skip prompts (auto-install is disabled in that mode; missing tools just get logged and `install.py` skips the dependent feature). GPU drivers are NEVER auto-installed (out of scope for an unattended installer).

What gets auto-installed when missing:

- **Python 3.11, 3.12, or 3.13.** Older versions are rejected at the shim's version probe — `install.py` uses stdlib `tomllib` (3.11+). Python 3.14 is rejected when wheel coverage is incomplete: the bootstrap prepass dry-runs `pip install --only-binary=:all:` against the dependency set and downgrades the recommendation if any dep would need to build from source. If `first-install.{sh,command,bat}` shows "Python 3.11+ required but not found" or refuses your interpreter, install 3.13 explicitly:
  - Linux: `sudo apt install python3.13 python3.13-venv` (or `sudo dnf install python3.13`, `sudo pacman -S python`, `sudo zypper install python313`, `sudo apk add python3`)
  - macOS: `brew install python@3.13`
  - Windows: `winget install Python.Python.3.13`
  - Or: <https://python.org/downloads/>
- **Node.js 18+** (needed by Playwright MCP and the Tauri launcher build path)
  - Linux: `sudo apt install nodejs npm` (Ubuntu/Debian), `sudo dnf install nodejs npm` (Fedora), `sudo pacman -S nodejs npm` (Arch)
  - macOS: `brew install node`
  - Windows: `winget install OpenJS.NodeJS.LTS`
  - Or: <https://nodejs.org/>
  - Note: on fnm/nvm setups where you've hand-symlinked just `npm` to `~/.local/bin/`, the installer finds `npx` via `dirname(realpath(npm))/npx` automatically — no manual PATH fiddling needed. The ladder lives in `vco_lib/npx_resolver.py` and is shared by the installer, `vco doctor`, and the launcher badge.
  - If npx is genuinely absent (Node not installed at all), the npx-based MCPs **cannot spawn** — `vco doctor` reports it and the install leaves an `npx_missing_mcp_unspawnable` entry in `UPDATE_DEFERRED.md` that clears itself once Node is installed.
- **Podman** (preferred — no commercial license, native on Linux/macOS/Windows). Docker is accepted as an alternative if already installed.
  - Linux: `sudo apt install podman podman-compose` (Ubuntu/Debian), `sudo dnf install podman podman-compose` (Fedora), `sudo pacman -S podman podman-compose` (Arch), `sudo zypper install podman podman-compose` (openSUSE), `sudo apk add podman podman-compose` (Alpine)
  - macOS: `brew install podman podman-compose`, then `podman machine init && podman machine start` (one-time prereq — both commands must complete before re-running the installer). Intel Macs need Podman 5.8.x from its installer package: see [macos-install.md](macos-install.md#intel-macs)
  - Windows: `winget install RedHat.Podman` plus `winget install --id Docker.DockerCompose` (the compose provider `podman compose` delegates to; requires WSL2: `wsl --install`)
- **A compose provider** — install step 5 starts the services with compose. Podman: `podman-compose` (or a `docker-compose` that `podman compose` delegates to); Docker: the `docker compose` plugin (Docker Desktop ships it; Linux: `docker-compose-plugin`) or `docker-compose`. The install checks this right after detecting the runtime: a fresh install without one stops there with the per-OS command (before creating the venv), an `--update` warns; `install.py --bootstrap` lists it as the blocking `compose_provider` prereq and `vco doctor` reports it.

Auto-start behaviour for the Podman daemon: if Podman is installed but the daemon/socket is not responding, `install.py` attempts `systemctl --user start podman.socket` (Linux) or `podman machine start` (macOS/Windows) before giving up. If the start fails (e.g. machine not yet initialized), a deferral entry is written to `.claude/context/UPDATE_DEFERRED.md` with the exact manual command to run — no destructive auto-init.

On Linux (Fedora/RHEL/CentOS) with SELinux in `Enforcing` mode, the bootstrap prepass detects this and the install adds `:Z` to bind-mount volume args automatically. On hosts with an NVIDIA GPU, the install prints the distro-specific install hint for `nvidia-container-toolkit` when missing — the GPU itself is detected, the toolkit is not auto-installed.

Other prerequisites (not auto-installed; you need them yourself):

- Claude Code CLI (`npm install -g @anthropic-ai/claude-code`) with a Claude Max subscription

## Install

### Recommended: entry-point scripts (Linux / macOS / Windows)

The quickest path from zero to running:

```bash
git clone https://github.com/hotak92/vibecoded-orchestrator.git && cd vibecoded-orchestrator && bash first-install.sh
```

Or, after cloning, double-click the file for your OS:

| OS | File to double-click |
|---|---|
| Linux | `first-install.desktop` |
| macOS | `first-install.command` |
| Windows | `first-install.bat` |

`first-install.{sh,command,bat}` is a thin OS shim (~100 LoC each) — see [`first-install.sh`](../first-install.sh) and [`first-install.command`](../first-install.command). The three steps it runs in sequence:

1. **Python detect** — OS-aware candidate cascade. macOS tries Apple Silicon Homebrew under `/opt/homebrew/opt/python@3.13/` first, then PATH; Linux tries PATH then `/home/linuxbrew/.linuxbrew/bin/`; Windows uses the Python Launcher (`py -3.13` first) then PATH. Each candidate is version-probed (`>= 3.11` required). If none qualifies, the shim prints the distro-specific install hint (apt/dnf/pacman/zypper/apk on Linux, `brew install python@3.13` on macOS, `winget install Python.Python.3.13` on Windows) and on interactive runs offers to install via the package manager.

2. **Bootstrap prepass** — `install.py --bootstrap --json` runs as a read-only system-detection probe, writing a versioned JSON envelope to `state/logs/bootstrap-prepass.json`. The envelope contains detected Python/Node/Podman/Docker versions, GPU vendor + VRAM, RAM, OS / distro / package manager, resolved paths (install root, launcher binary, dist subdir), Weaviate / local model server / code-embed / vct-hub endpoints, and a `missing_prereqs` list with per-tool install hints. Side-effect policy: no file writes, no network, no prompts; every probe has a timeout. Failure here is logged and ignored — the full install runs regardless. Schema: [`docs/INSTALL_ARCHITECTURE_v2.md` §3](INSTALL_ARCHITECTURE_v2.md#3-installpy---bootstrap-mode). The `--bootstrap` flag is mutually exclusive with `--update` / `--lightweight` / `--uninstall` and is invoked alone in its own process by the shim.

3. **Full install** — `install.py <forwarded args>` runs the canonical 10-step flow: Python check, system detection, optional companions (lean-ctx), venv, dependencies, containers, local models, Weaviate collections + KG seeding, MCP server registration in `~/.claude.json`, and Claude CLI check. The shim forwards every user-supplied flag verbatim (so `bash first-install.sh --update`, `--gpu`, `--cpu-only`, etc. all work).

On `install.py` exit 0 and unless `--no-auto-launch` was passed, the shim then runs [`scripts/post-install-launcher.sh`](../scripts/post-install-launcher.sh) (Linux/macOS) or its inline equivalent in `first-install.bat` (Windows). That step probes for an existing launcher binary, downloads the prebuilt one from GitHub Releases if absent, or offers to build from source. macOS additionally strips `com.apple.quarantine` from any downloaded binary to preempt Gatekeeper. The launcher is then spawned as a detached process.

Flags the shim itself consumes: `--no-auto-launch` (skip the post-install launcher spawn), `--non-interactive` (translated to `install.py --yes`). Every other flag is forwarded to `install.py` verbatim.

After install, double-click `start-launcher.<ext>` for your OS to start the launcher GUI.

> **Where prebuilt binaries come from (and which clone ref to track).** The launcher/hub/updater binaries that the post-install step downloads come from the **GitHub Release `.zip` assets**, and the in-GUI "Update orchestrator" button updates by **pulling `main`**. Both of those paths are always correct. The in-repo prebuilt binaries under `launcher/dist/` are committed by CI *after* a tag is cut (a `chore(binary): refresh ... [skip ci]` commit); the release workflow **re-points each tag onto that refresh commit**, so a `git checkout <tag>` is self-consistent. Still, the recommended dev-clone posture is to **track `main`** (or use the Release `.zip` assets) rather than pinning to a tag and expecting matching prebuilt binaries — `main` always carries the freshest binaries.

**Time budget**: ~5 min of interactive prompts, then 10–30 min for container images and model downloads (~5 GB; GPU mode pulls an additional ~2.5 GB). Re-runs reuse cached images.

#### Diagnosing a failed install

`state/logs/bootstrap-prepass.json` is the first thing to read when an install fails — it captures what the system looked like at the moment the shim ran, before anything mutated. The companion file `state/logs/install.jsonl` records every step `install.py` and `post-install-launcher.sh` attempted (one JSON event per line, schema in [`docs/INSTALL_RECOVERY.md`](INSTALL_RECOVERY.md)). Pasting both into a Claude Code session gets you a working diagnosis without re-running the install.

#### CI smoke

`install-smoke-tri-os.yml` runs the actual shims end-to-end on ubuntu-22.04, ubuntu-24.04, macos-15, windows-latest, and fedora-40 on every PR that touches an install surface, on every push to `main`, on manual `workflow_dispatch`, and — since v0.2.91 — as a `workflow_call` prerequisite of the Release workflow's `build` job, so a red smoke means no assets are built and no release is published. There is **no cron**: the daily 06:00 UTC schedule was removed on 2026-07-23 and must not be re-added. The Fedora job exercises SELinux `:Z` mount handling; the Ubuntu jobs exercise libwebkit2gtk-4.0/4.1 fallback; macOS exercises the Apple Silicon Homebrew cascade and bash 3.2; Windows exercises `first-install.bat` in real `cmd.exe` (the separate `installer-smoke.yml` Windows job runs under `shell: bash`, which never reaches the BAT code path). Pre-ship gate 22 blocks release tags when this workflow is red on main — and, since v0.2.91, also when its newest all-green run on `main` is older than 24 h, because without a cron a stale green is a likely state rather than a rare outage. The fix the gate asks for is a `workflow_dispatch` run (free on the public repo); the release-time `workflow_call` is a release blocker, not a freshness source (a `uses:`-called run executes inside the caller's run and never appears in `gh run list` for this workflow, and the gate reads before the tag exists).

### For advanced users: run install.py directly

If you already have Python 3.11+ and a container runtime, you can call `install.py` directly (skipping the shim — you lose only the Python-detect cascade and the auto-spawn of the launcher GUI):

```bash
cd vibecoded-orchestrator
python3 install.py
```

To preview what the bootstrap prepass would detect without running the install, invoke it standalone:

```bash
python3 install.py --bootstrap --json > /tmp/probe.json   # machine-readable envelope
python3 install.py --bootstrap                            # human-readable summary table
```

`--bootstrap` is read-only — it emits to stdout, performs no file writes, no network calls, and no prompts. It is mutually exclusive with `--update`, `--lightweight`, and `--uninstall`. The shim captures the `--json` output to `state/logs/bootstrap-prepass.json` itself; `install.py --bootstrap` invoked by hand prints to stdout instead.

`install.py` (without `--bootstrap`) does the following:

1. Creates a Python venv at `.venv/` (project root)
2. Detects your hardware (NVIDIA / AMD / CPU / Apple Silicon) and chooses the embedding backend. AMD/ROCm layers `infrastructure/docker-compose.rocm.yml` on top; the precedence order is user override → Apple Silicon → NVIDIA+VRAM → AMD+VRAM → CPU
3. Starts Weaviate in a container (and the local model server in one too on Linux; on Windows and macOS the local model server runs natively — see below) and waits for them to be ready
4. Pulls embedding models (`qwen3-embedding:0.6b` by default; CodeSage-Large-v2 on GPU installs; the code backend's fallback chain is CodeSage → qwen3 → Jina, picked at construction time), plus ONE local text-generation model as the fallback KG-summary tier (`qwen3.5:0.8b` on a small host, up to `qwen3.5:9b` ≈ 6 GB). Short on disk? Set `VCT_LOCAL_SUMMARY_MODEL=off` before running the installer (or turn off Preferences → KG Summaries → "Local summary model" in the launcher) and that model is never downloaded; summaries then use Claude / cloud tiers only
5. Writes `.env`, `.claude/settings.json` (canonical MCP-env channel — propagates to MCP subprocesses on every Claude Code surface), and `.claude/env` (POSIX shell-sourceable copy). `.vscode/settings.json` is touched only for VS Code editor preferences (Pylance/watcher excludes); `.vscode/tasks.json` is written so that opening the folder in VS Code runs the same `session-start-ensure-hub` hook Claude Code runs on `SessionStart` — which ensures `vct-hub`, the model gateway (when one is registered) and the launcher GUI (when session-autostart is on)
6. Copies the default agent templates into `.claude/agents/` and the default skill templates into `.claude/skills/` (the lists are in [`templates/README.md`](../templates/README.md)); renders 53 hooks (both `.sh` and `.ps1` per hook on every OS — cross-OS workflows don't get stale orphans) into `.claude/hooks/`
7. Registers two MCP servers in `~/.claude.json`: `weaviate-kg` (semantic + graph search) is **enabled by default per project**, and `playwright` (browser automation) is **enabled by default** and invoked separately via `npx -y @playwright/mcp@<pin> --browser chromium` (pinned in `vco_lib/bundled_mcp_versions.toml`); install.py pre-caches the pinned package and the Chromium revision it requests at `_install_playwright_browsers`, deferring `playwright_browser_missing` if the browser is still absent. Opt out with `VCT_SKIP_PLAYWRIGHT=1`. Being registered as a bare `npx` command, it is only spawnable when `npx` resolves on PATH — the doctor phase at the end of every install/update checks exactly that and defers `npx_missing_mcp_unspawnable` when it does not. Disable either server for a single project in the launcher's Permissions tab: it writes `~/.claude.json` `projects[<project>].disabledMcpServers`, the channel Claude Code honours for user-scope servers. (v0.2.101 removed the `search` paper MCP; v0.2.102 removed the `mermaid`/`excalidraw` diagram wrapper MCPs entirely — a leftover entry from an older install is scrubbed automatically by the ordinary install/update, with one notice line.) The code-embedding service is a backend HTTP service on `:11440`, not an MCP — it's started in step 3 alongside Weaviate/the local model server.
8. Deploys the detached `vct-hub` binary alongside the launcher, invokes `vct-hub --start-if-not-running`, probes `/api/v1/health`. The hub listens on `127.0.0.1:7700` by default (`VCT_HUB_PORT` to override); auth via fresh-per-startup bearer token at `<vct_root>/hub.token` (mode `0o600`)

### The local model server on Windows and macOS (v0.2.111)

On Linux the local model server is the container `vco_local_models`. On Windows and macOS it is a native `llama-server` (llama.cpp) that `install.py` downloads at step `[2c/10]` — on a first install and at every `--update` — from the official llama.cpp release on GitHub, after checking each file's size and SHA-256 against the pins in `vco_lib/local_model_server/native_assets.toml`. To use a GPU it asks once, in the terminal, and only an interactive **yes** counts: `--yes`, `--quiet` or a run without a terminal gets the CPU path (on macOS, no local model server until the build is accepted) and a `local_models_runtime_missing` entry. To accept later, run `python install.py --update` in a terminal. An NVIDIA GPU on Windows needs driver 528.33 or newer; VCO never installs graphics drivers itself. Sizes per machine, what is stored where, and the entries to expect: [TROUBLESHOOTING.md](TROUBLESHOOTING.md) ("Native local model server on Windows and macOS").

### Code-embedding backend by host

The code-graph subsystem embeds source code into Weaviate for semantic search. Two backends ship:

- **CodeSage-Large-v2** (2048-dim, Apache 2.0) — the default on NVIDIA hosts with ≥12 GB VRAM. Runs inside a CUDA image the installer builds from `claude_mcp_servers/code_embedding_service/` and listens on `:11440`. The installer picks the build from the GPU: `Dockerfile.cuda` (CUDA 12.6) for cards up to the RTX 40 series, `Dockerfile.cuda128` (CUDA 12.8) for the RTX 50 series and newer. After you replace the GPU, the next `python install.py --update` moves the service to the right build.
- **Local-model fallback** — for hosts without a workstation-class NVIDIA GPU. The code-embed service exposes the same `:11440` HTTP API but routes embed requests through the local model server on `:11435`. The stock fallback model is `unclemusclez/jina-embeddings-v2-base-code:latest` (768-dim, code-specialized, the universal CPU / low-VRAM floor); hosts with 6-12 GB of GPU VRAM are tiered up to `qwen3-embedding:0.6b` (1024-dim) instead. Lower quality than CodeSage but works on every CPU and on Apple Silicon. AMD/ROCm hosts also use this path regardless of VRAM — CodeSage has no ROCm build, while the local model server is ROCm-accelerated via the rocm compose overlay, so the embedding still runs on the GPU.

Apple Silicon + macOS Intel users get the local-model-based code embedding via the standard install — no extra flags, no manual Dockerfile swap. The hardware detection step (step 2) classifies the host as "Apple Silicon" and the embedding-backend resolver picks the local model server automatically; the CodeSage Dockerfile is skipped entirely (it would not build on the host's image-pull architecture anyway). A native Metal-accelerated CodeSage variant is on the roadmap — `code_embedding_service/server.py` already auto-probes `mps` for native non-container runs; the remaining gap is an arm64 container image with stock torch.

### Common install flags

```
python install.py --gpu               # Enable NVIDIA GPU acceleration
python install.py --cpu-only          # Force CPU-only mode
python install.py --low-resource      # Lightest models for low-RAM machines
python install.py --no-containers     # Skip container management (bring your own)
python install.py --update            # Re-apply the checked-out tree to an existing install (preserves .env; does NOT pull)
```

`--update` never fetches or pulls: it applies whatever release is checked out. To
move to a newer release, use the launcher's update (the MenuBar badge, the tray's
"Check for updates", or Preferences → Updates — all three run the same update), or
from a terminal in the install root (the launcher creates the `vco_upstream` remote; if `git remote get-url vco_upstream` fails, add it as INSTALL_RECOVERY.md shows): `git fetch --tags --force vco_upstream`,
`git pull --ff-only vco_upstream main`, then `python install.py --update`
([INSTALL_RECOVERY.md → Update from the shell](INSTALL_RECOVERY.md#update-from-the-shell-no-launcher-gui)
covers a pull that is not a fast-forward).

**A second VCO install on the same machine** (another clone of this repository) is
updated on its own, from a terminal in THAT clone's folder with the same three
commands. The launcher updates one install — the one recorded as its install root —
and since v0.2.100 no launcher button copies one install over another: the
"Update N orchestrator clones" button of earlier releases file-copied the running
install into the other clones without git and without `install.py`, which left them
half-updated, so it was retired.

For CI or non-interactive installs:

```bash
python install.py --quiet --no-containers
```

If anything goes wrong during install, see the troubleshooting table in [README.md](../README.md) and [docs/TROUBLESHOOTING.md](TROUBLESHOOTING.md).

### Coexisting with other Weaviate or Ollama installs

The installer is safe by default if you already have a Weaviate, Ollama, or other vco-managed service running on the canonical ports (`8081`, `11435`, `11440`) — regardless of who started it.

Before bringing up its own containers, `install.py` probes each port and content-fingerprints the response (it does not rely on container names; the probe inspects the `/v1/schema` and `/v1/models` payloads; `/api/tags` before v0.2.111):

- **Nothing on the port** → start our service on the default port.
- **A service holding VCO data** (a prior vco install, or a Weaviate with VCO's marker classes) → adopt it. No new container, no re-prompt; the running service is recorded as an adopted row in the launcher.db `service_endpoints` table.
- **A third-party Ollama on the port** → left alone (since v0.2.111): it is only described, never adopted, stopped or written to. VCO's local model server (llama.cpp) is never an adopted Ollama; VCO starts its own on the next free port when the Ollama keeps `11435`, and the record names both. (Before v0.2.111 a third-party Ollama was adopted without asking.)
- **A third-party Weaviate with no VCO data** → VCO neither adopts nor duplicates it unattended. Interactive runs prompt (default **Use it**); unattended runs record an `action_required` deferral (`service_adoption_confirmation_required`) naming both choices — adopt this instance, or let VCO run its own on another port — until you answer via the launcher dialog, `python -m vco_lib.service_endpoints adopt|use-vco-copy`, or `install.py --service weaviate=…`.
- **A foreign service you choose not to adopt** → **alt-port**: VCO's own copy runs on the next free port, next to the existing service. Your service is never stopped, modified, or written to.

Override the default with `--on-conflict`:

```
python install.py --on-conflict alt-port   # default — run our copy on a free port
python install.py --on-conflict adopt      # advanced — reuse the foreign service IN PLACE
                                           #   (will write our collections into it)
python install.py --on-conflict abort      # bail if any conflict is detected
```

The chosen action per service is recorded in its `service_endpoints` row (mode, endpoint, container identity) and read by install.py, the hub, the launcher and the MCP registration alike, so subsequent runs do not re-prompt.

A related but distinct case: the service on our port is one VCO would manage, but the *container* was created by a different compose project. An install refuses to recreate it and says so in the deferral ledger; from v0.2.96 that entry carries a `python -m vco_lib.service_adoption adopt-services` command that brings it under this install without touching its volumes. See [`post-install/CONTAINER-RECOVERY.md`](post-install/CONTAINER-RECOVERY.md).

#### Collection naming in adopt mode

When install adopts an existing Weaviate, it must not pollute the host with bare top-level `KnowledgeGraph` / `Development` collections — many users run Weaviate with per-project namespacing (`MyProject_KnowledgeGraph`, etc.). Adopt mode therefore:

1. **Derives the per-install KG name from the project basename** — installing in `~/projects/myapp/` writes to `Myapp_KnowledgeGraph` and `Myapp_Development`. Hyphens / underscores in the basename are PascalCased; pure-punctuation basenames fall back to `vct_KnowledgeGraph`.
2. **Honors `KG_COLLECTION` / `DEVELOPMENT_COLLECTION` env vars** if set (typically via `.claude/settings.json` `env` — the canonical channel; `.vscode/settings.json` `claude-code.env` does not propagate to MCP subprocesses) — explicit override wins over the basename derivation.
3. **Skips creation of any collection that already exists** under the resolved name.
4. **Skips a `Development` collection entirely** if the host already has any `<X>_development` (the host's namespacing wins).
5. **Announces every proposed creation and waits for confirmation** in interactive mode. Pass `--yes` for non-interactive runs.
6. **Does not auto-adopt cross-project shared KGs** like an existing `ClaudeKnowledgeGraph`. The orchestrator runs an orphan-prune sync that deletes entries whose `file_path` no longer exists in the active project, so two installs sharing one collection would silently delete each other's entries. vco always creates its own `VibeCodedOrchestrator_KnowledgeGraph` (installs whose shared collection carries a different name can use the launcher's Identity tab picker to designate that existing class as canonical).

When install starts its own Weaviate (no adoption), bare `KnowledgeGraph` / `Development` defaults are kept — there's nothing else in the instance to namespace against.

#### Skipping collection creation

`--skip-seed` skips both the seed step and the schema bootstrap (no content to seed into anyway). The MCP server creates collections lazily on first write, so subsequent operations still work:

```
python install.py --skip-seed             # skip seed + collection bootstrap
python install.py --skip-collections      # bootstrap-only opt-out (still seeds)
```

#### Gating writes to the shared cross-project KG

Set `SHARED_KG_WRITE_DISABLED=true` in `.env` (or in the install environment) to refuse `store_knowledge_node(scope="shared")` calls from this project. Reads of `VibeCodedOrchestrator_KnowledgeGraph` remain on (asymmetric model: every project always reads the shared KG; the gate is write-only). `SHARED_KG_OPT_OUT` is accepted as a legacy alias.

#### Service endpoints: the `service_endpoints` rows (v0.2.97)

Each service's resolved state — mode (`vco_managed` / `adopted_container` / `adopted_external`), endpoint, container identity, data mount — lives in the `launcher.db` `service_endpoints` table, written only by `vco_lib/service_endpoints.py` and read by everything else. Inspect and change it with:

```bash
python -m vco_lib.service_endpoints show         # every service's endpoint (and its row)
python -m vco_lib.service_endpoints candidates   # every Weaviate/local-models/code-embed found
python -m vco_lib.service_endpoints adopt --service weaviate --url http://localhost:8081
python -m vco_lib.service_endpoints use-vco-copy --service local_models
```

(Since v0.2.111 the local model server's service key is `local_models`; `ollama` is still accepted as an alias.)

(The predecessor of these rows, the `~/.vct/services.toml` lock file with its `unresolved | adopt | parallel | refuse` modes, was retired in v0.2.97: its content was imported into the rows on the first update and the file renamed `services.toml.migrated-v0297`.)

#### Manual cleanup of stray collections

If an older install left orphaned collections behind (e.g. a bare `KnowledgeGraph` from before this fix), inspect them via the Weaviate REST API and delete with `curl`:

```
curl -s http://127.0.0.1:8081/v1/schema | python -m json.tool
curl -X DELETE http://127.0.0.1:8081/v1/schema/KnowledgeGraph
```

The MCP server recreates any collection it actively uses on next write, so deleting an unused one is safe.

## Open the orchestrator in Claude Code

After install, open the `vibecoded-orchestrator` directory in one of the three supported surfaces:

- **CLI**: `cd vibecoded-orchestrator && claude --dangerously-skip-permissions`
- **VS Code extension**: open the folder as a workspace; the extension reads `.claude/settings.json` for MCP env vars (the canonical channel that also propagates to MCP subprocesses). `.vscode/settings.json` is only used for editor preferences
- **Claude Desktop app**: point it at the install directory

On session start, the following hooks fire automatically (`SessionStart` matcher: `startup`):

1. `ensure-containers.sh` — checks that Weaviate, the local model server, and the code-embedding service are running; starts them if not
2. `session-start-ensure-hub.sh` — also registered for `resume|clear|compact` (v0.2.104), so a chat restored after a reboot brings the services back too — three idempotent legs, each a call into its own `vco_lib.*_ensure` module: **hub** (`vco_lib.hub_ensure` — probes `vct-hub /api/v1/health`, starts it if not running; the hub outlives the launcher GUI, so projects opened directly via the CLI or VS Code still get the resolver), **model gateway** (`vco_lib.gateway_ensure`, v0.2.95 — only when one is registered for this project) and **launcher GUI** (`vco_lib.launcher_ensure`, v0.2.95 — only when session-autostart is enabled, started hidden so it never steals focus). A leg that can do nothing reports and moves on; none of them can block the session
3. `session-start-kg-loader.sh` — displays KG resource paths
4. `context-size-check.sh` — warns if `.claude/CONTEXT_STATE.md` is over 500 lines
5. `embedding-failures-surface.sh` — if `.claude/context/EMBEDDING_FAILURES.md` exists (written by `vco_lib.embedding_service` when a backend was unreachable), surfaces a Claude-readable hint on the next chat start. Auto-clears on the next successful embed
6. `session-start-deferral-surface.sh` — lists any pending `UPDATE_DEFERRED` entries in one line each, and (v0.2.91) performs the **owed-work check**: if the ledger carries an `auto_retryable` condition — a KG seed or code-graph walk that was skipped because the embedding backend was down — it puts the project in the machine's owed-work queue (v0.2.107: one queue file per project, ONE worker per machine — `python -m vco_lib.owed_work`). The worker runs a job only when Weaviate answers ready and a bulk-writer slot is free, re-probes the embedding backend itself and leaves the work queued (no attempt consumed) while either is not ready, so the hook never waits and never guesses; a skipped secondary-vector backfill embeds only the rows that lack the vector and a failed sync re-syncs only the failed files; the retry is idempotent (content-hash-gated sync / revision-gated walk), capped at 3 attempts per condition, and resolves the ledger entry only on a proven success. Attempts are logged to `.claude/logs/deferral-retries.jsonl`
7. `compact-context-reinject.sh` (on resume after compaction) — reinjects `CONTEXT_STATE.md`, recent commits, and any active plan
8. `merged-worktree-reminder.sh` — lists git worktrees whose work is already merged, with the exact commands to remove them; it never deletes anything, names ignored files such as `.env` without giving a remove command for them, and never touches the network

Verify MCP servers connected:

```bash
claude mcp list
# Expected: weaviate-kg ✓, playwright ✓
# Both register as Connected and are enabled per project. Disable one for a
# single project in the launcher's Permissions tab — it writes
# ~/.claude.json projects[<project>].disabledMcpServers, the channel Claude Code
# honours. (v0.2.101 deleted the search MCP; v0.2.102 deleted the mermaid/
# excalidraw diagram wrapper MCPs — a legacy entry is scrubbed automatically
# by the ordinary install/update.)
# The local model server runs as embedding infrastructure (Weaviate vectorizer + code-embed CPU
# fallback) — visible in `podman ps` / `docker ps`, no MCP wrapper. The MCP
# servers of optional modules are not part of the default install.
```

Verify the hub is up:

```bash
launcher/dist/<os>-<arch>/vct-hub --status      # CLI helper (the binary is not on PATH; run it from the install root)
curl -s http://127.0.0.1:7700/api/v1/health     # raw probe (the one route that needs no token; a bare /health answers 401)
```

## Set up a project

The orchestrator can configure another codebase to use its knowledge graph and code graph. From inside the orchestrator session:

```
You: "Set up my FastAPI project at ~/dev/my-api"
```

Claude will analyze the codebase and write these files into the target project:

- `~/dev/my-api/.claude/settings.json` — permissions, hook registrations, and the canonical per-project MCP env block (`KG_COLLECTION=MyAPI`, etc.) that propagates to MCP subprocesses
- `~/dev/my-api/.claude/env` — POSIX shell-sourceable copy of the same env values, for shell-wrapper users
- `~/dev/my-api/CLAUDE.md` — project instructions tailored to the detected stack
- `~/dev/my-api/.claude/CONTEXT_STATE.md` — initial session state

It also queues a background code graph analysis of the target project.

Alternatively, use the VCT Launcher GUI: it runs the same configuration wizard visually and writes both env files (`.claude/settings.json` env + `.claude/env`) in lockstep so the CLI, VS Code extension, and Claude Desktop app all see the same MCP environment. The launcher does not write `.vscode/settings.json` `claude-code.env` — that block does not propagate to MCP subprocesses on Linux.

### Add several projects at once

On the launcher's **Projects** page, **+ Add several…** adds the projects you already have in one folder:

1. Choose the parent folder (for example `~/code` or `C:\code`). VCO looks for projects in it, up to three levels down. The search only reads: nothing is added or changed.
2. Tick the projects you want. A folder is recognised by git, `.claude/`, `CLAUDE.md`, a `knowledge/` folder, a `.env`, a virtual environment, or a build file such as `package.json`, `pyproject.toml`, `Cargo.toml` or a `.sln`. Everything VCO can add is ticked at the start, except git worktrees of another repository. A folder you cannot write to is listed with the reason and cannot be ticked.
3. Decide on **Safe add** (one choice for all of them) and press **Add**.

Each folder is added exactly as with **+ Add Project**, one after the other: the next one starts when the setup of the previous one has ended. The list shows the state of each project. If one fails, its reason is shown and the others go on; when only its setup failed, **Retry setup** in the final report runs it again. A project whose setup state cannot be read for ten minutes, or whose setup shows no progress for six hours, is marked so and the next one starts. **Stop after this project**, closing the window or leaving the page lets the current project finish and starts no other. The code-graph and knowledge-graph work described below is queued as usual, so only a few projects are indexed at the same time.

Not listed: projects already in VCO, copies of VCO itself, hidden folders, `node_modules`, virtual environments, VCO's own worktrees (`*.vco-lanes`), and anything behind a symbolic link or junction. The search does not look inside a project it has found, and it stops at 200 projects or 5,000 folders and says so. When two folders have the same name, the second is named after its parent too (`client-b-api`), because projects with the same name would share one knowledge graph. **+ Add Project** refuses such a name and suggests a free one. A name that does not start with a Latin letter or has none (`2048`) gets its parent's name or a number in front, for the same reason.

### Background tasks the launcher fans out on Add project

The `create_project_v2` Tauri command returns the moment bundle install finishes; three background tasks then run in parallel so a project with pre-existing content lands fully indexed without you running CLI commands by hand:

1. **Code graph build** (`commands::codegraph::spawn_build`) — runs `code-graph-analyze` over the project root.
2. **KG sync** (`commands::kg_sync::spawn_initial_sync`) — runs `.claude/scripts/kg-sync --all` against `knowledge/**/*.md` and `docs/**/*.md`. Idempotent at the Weaviate layer (UUIDs derived from node title); safe to re-run.
3. **KG summaries** (`commands::kg_summary::spawn_initial_summary`) — runs `.claude/scripts/generate-kg-summary.py` per file. Picks the first available backend: `claude` CLI on PATH → the local model server at `KG_SUMMARY_OLLAMA_URL` (default `http://127.0.0.1:11435`, model `KG_SUMMARY_OLLAMA_MODEL`, default: the machine's generation model — the launcher Preferences pick, else the one install pulled for the hardware tier) → `ANTHROPIC_API_KEY` direct → silent skip. Content-hashes each node, so re-runs are a cheap no-op for unchanged nodes.

Each task surfaces its progress in the GUI:

- A **full-width banner** under the project header for the active project. The three banners stack `KgSummaryBanner` → `KgSyncBanner` → `CodeGraphBuildBanner` (newest task on top, matching the add-project spawn order). Banners stay visible in `pending` / `running` / `failed` states; `success` / `skipped` auto-hide 30 s after `finished_at_iso`. Failure detail is inline behind a `Show details` toggle, with a `Retry` button.
- A **compact pill** in the project list row (`/project`). Read-only mirror — the project page is where you click Retry.
- A **header retry button** on the project page: `Re-build code graph`, `Re-sync KG`, `Re-build KG summaries`. Each calls the same Tauri command the banner's Retry button uses (`rebuild_code_graph`, `retry_kg_sync`, `retry_kg_summary`).

The three lifecycles share a `pending → running → (success | failed | skipped)` state machine, persisted to the per-task SQLite table in `~/.vct/launcher.db` (`code_graph_builds`, `kg_syncs`, `kg_summaries`).

#### Crash recovery

If the launcher exits while a task is still running, the row stays in `running` until the next launcher boot, when `lib.rs::setup()` runs a two-phase sweep across all three task types: phase 1 marks any `running` row as `failed` with `"launcher crashed mid-run; click Retry to re-run"` (silent re-spawn would mask the crash, so the broken lifecycle stays visible), and phase 2 re-spawns any `pending` rows. The boot log line reports the counts:

```
[vct] resume-sweep: code-graph (running→failed: N, pending respawned: M); \
                    kg-sync (running→failed: N, pending respawned: M); \
                    kg-summary (running→failed: N, pending respawned: M)
```

#### When the summariser has no backend

If none of `claude` CLI / the local model server / `ANTHROPIC_API_KEY` is reachable when the KG-summary task runs, the launcher detects the script's `KG-summary: no backend available` log line on the first node and hard-stops the walk; the banner goes yellow `skipped` with the install hint under `Show details`. Summaries then backfill incrementally as you edit nodes in Claude Code sessions — the `PostToolUse` hook `kg-summary-generator.{sh,ps1}` runs the same script per file.

## What runs during a session

Once a project is configured, here is what fires on normal use:

**On every prompt** (`UserPromptSubmit` hook):
- Searches the Knowledge Graph for nodes relevant to your query
- Injects matches into the context window before Claude generates a response

**On every file edit** (`PostToolUse` hook on `Edit`/`Write`):
- Files under `knowledge/` sync to Weaviate (per-project `<KG_COLLECTION>`; content-hash skip on unchanged nodes)
- Files under `docs/` sync to the development collection (per-project `<DEVELOPMENT_COLLECTION>`; same content-hash + status handling as the KG — unchanged content is a cheap no-op)
- Code files are NOT queued for the code graph: it follows the main checkout's commits. When HEAD moves (a commit, merge or pull), the `Stop`/`SessionStart` hook `stop-codegraph-drain.{sh,ps1}` runs the analyzer over the changed files; edits in git worktrees reach it when they are merged
- A credential scan runs on the text the edit introduced (`post-tool-security.sh`; it reports path, line and shape, never the value)

**On every explicit retrieval** (`PostToolUse` hook on `mcp__weaviate-kg__hybrid_search` / `semantic_graph_search` / `search_code_graph`, v0.2.91):
- `post-mcp-retrieval-record.{sh,ps1}` records what the retrieval already put in the context window into the same per-session stores the injecting hooks consult, so a node or entity you deliberately fetched is not re-injected minutes later by the pre-edit hook
- It records only what is provably in context byte-for-byte: a KG result's per-chunk key (and, for a `coverage: complete` result, the node's source path), and a code entity's `full_name` only when the result carried the untruncated `function_body` / `class_body`. A `titles`-detail search or a truncated entry records nothing

**On session end** (`Stop` hook):
- Desktop notification fires

## Knowledge Graph

The Knowledge Graph stores notes, decisions, and patterns as Markdown files under `knowledge/`. Nodes use YAML frontmatter and Obsidian-style typed WikiLinks:

```markdown
---
title: JWT Middleware Pattern
type: concept
tags: [auth, python]
status: active
---

Pattern used in my-api for stateless auth.

[[uses::FastAPI]] [[implements::JWT]]
```

Nodes are indexed in Weaviate with 1024-dim embeddings. `hybrid_search` in the MCP finds them by meaning, not just keyword match.

Cross-project reuse works via `SHARED_KG_COLLECTION`: a knowledge node written in one project is available when Claude is working in another. You don't need to re-explain context you've already captured.

## Code Graph

Run `code-graph-analyze` to index a codebase:

```bash
.claude/scripts/code-graph-analyze ~/dev/my-api --project "MyAPI"
```

This extracts `CodeModule`, `CodeClass`, `CodeFunction`, `CodeAPI`, and `CodeInteraction` entities (per-language structural analysis) and stores them in Weaviate. Definitions and call edges are AST-parsed — Python with `ast`, and rust, go, javascript/typescript (incl. Svelte scripts), java, c#, c/c++, ruby, lua and bash with the tree-sitter grammars of the `codegraph-ts` extra, which the installer adds by default. Without the extra (`VCT_SKIP_CODEGRAPH_TS=1`, or a failed install — add it with `pip install -e '.[codegraph-ts]'`) those languages fall back to regex definitions and get no call edges. PowerShell and proto use two optional tree-sitter parsers that are not installed by default: when a registered project contains those languages the launcher offers them (Install / Not now), and until then they are regex-parsed. Claude can then answer structural questions without reading every file:

```bash
.claude/scripts/code-graph-query search "auth middleware"
```

## Pre-installed assumptions

The installer fails clearly (no auto-install path) if any of these are missing — most desktop OSes have them by default, but minimal images (Alpine, NixOS minimal, stripped-down WSL distros) may not.

- **`bash`** (Linux / macOS) or **`cmd.exe`** + **`PowerShell 5.1+`** (Windows) — POSIX / Windows guarantees

> **Windows: install PowerShell 7+ for the native-Windows script path.** VCO's `.ps1` hooks and scripts target **PowerShell 7+**, not the PowerShell 5.1 that ships by default on Windows 10/11 — install it with `winget install Microsoft.PowerShell`. Without PowerShell 7, use WSL2 or Git Bash instead so the `.sh` (bash) hooks run.
- **`curl` OR `wget`** — needed for downloading (when not bundled) the launcher binary from GitHub Releases. macOS always has `curl`; Linux Alpine / NixOS minimal may have neither and need `apk add curl` / `nix-env -iA curl` first
- **`hdiutil`** (macOS only, for mounting `.dmg`) — ships with macOS
- **`pkexec`** (Linux only, for graphical sudo prompts during Podman / apt installs) — present on most desktop distros, missing on minimal server images

## Recommended companions

Tools the installer detects and integrates with when present, but doesn't require:

### lean-ctx — CLI output compression

[lean-ctx](https://github.com/yvgude/lean-ctx) (MIT license, zero telemetry) compresses noisy CLI output by 90–97% by stripping boilerplate, progress bars, and redundant lines. This translates directly to:

- shorter Claude context windows
- lower token costs per session
- faster response time on commands that produce verbose output

The orchestrator's installer detects lean-ctx automatically. The wiring is a PreToolUse hook (`.claude/hooks/lean-ctx-rewrite.{sh,ps1}`) that compresses ONLY the commands on one committed allow-list (`.claude/hooks/_lib/lean-ctx-allowlist.txt`): package installs, image pulls, downloads, and test/build runners. Everything else runs raw — loops, pipes, chains, redirects, `git`, unknown commands, and anything carrying a credential. The hook is a no-op if lean-ctx isn't on `PATH`.

Compression is lossless: an allow-listed command is rewritten to a small tee wrapper that saves the FULL raw output to `<project>/.claude/state/lean-ctx-tee/<timestamp>.log` (auto-cleaned after 7 days by default; `VCO_LEAN_CTX_TEE_TTL_HOURS` in `.claude/env` tunes it, `0` keeps forever; dir 0700 / files 0600 on POSIX — raw output can carry credentials) and ends the compressed output with a pointer line:

```
[lean-ctx-tee] 204 raw lines -> 26 shown; full output: /abs/path/.claude/state/lean-ctx-tee/<ts>.log (kept 168h)
```

Need a line the compression dropped? Read the file the pointer names — never re-run the command.

Bypass / override matrix:

| Scope | Mechanism |
|---|---|
| Per-call raw output (one command) | `lean-ctx bypass "<cmd>"` |
| Force-compress one command when project default is off | `lean-ctx -c "<cmd>"` |
| Per-project default = off | Add `VCO_LEAN_CTX_DEFAULT=off` to `.claude/env` |
| Disable all VCO hooks (debug only) | `export VCT_DISABLE_HOOKS=1` |

Footgun note: lean-ctx in default mode can swallow stderr from failing commands. Under the allow-list rule the historical victims (`git commit`/`git push`, read-only `git` inspection, loops, pipes) are never wrapped at all, and a wrapped command's full output — stderr included — is always on disk behind the pointer line. For the rare case a pointer is missing, retry under `lean-ctx bypass "..."`.

Install:
```bash
cargo install lean-ctx
# or
curl -fsSL https://leanctx.com/install.sh | sh
```

Skip with `--no-lean-ctx` if you don't want the auto-detection prompt.

## vct-hub: project + secrets resolver

`vct-hub` is a small detached `axum` HTTP service that the launcher, the MCP servers, and the bundled scripts all hit instead of reading process-scoped env vars directly. It exists because `os.getenv("KG_COLLECTION")` (and the like) tended to drift between surfaces — different Claude Code surfaces, different shells, different subagent contexts could each end up with a slightly different snapshot of the per-project config.

| Surface | URL / file | Notes |
|---|---|---|
| HTTP listener | `http://127.0.0.1:7700` (default; `VCT_HUB_PORT` to override; falls back to `<vct_root>/hub.port`) | All `/api/v1/*` routes require `Authorization: Bearer <token>`, except `/api/v1/health` |
| Token | `<vct_root>/hub.token` (mode `0o600`) | Regenerated on every hub startup. Read by every resolver client |
| Lockfile | `<vct_root>/hub.pid` | Single-instance per user |
| CLI | `vct-hub --start-if-not-running` / `--status` / `--stop` / `--foreground` | Also `--register-boot` / `--unregister-boot` / `--boot-status` for the OS auto-start (systemd-user / launchd / Windows Scheduled Task; **default off**, user opts in via launcher Preferences) |

Key endpoints (auth required):

- `GET /api/v1/projects/{id-or-slug}/config` — resolves KG collection, codegraph prefix, embedding model id, and access-matrix lists for the named project. Use this instead of trusting an inherited env var.
- `GET /api/v1/projects/{id}/env` — resolves secrets from the OS keychain (e.g. shared `github_pat`, `openai_api_key`).
- `GET /api/v1/services/status` — services snapshot.

Resolver client libraries ship in the install bundle: `templates/scripts/vct_project_config.sh` (bash), `templates/scripts/vct_project_config.ps1` (PowerShell 7+), and `vco_lib/project_config.py` (Python). They each discover the hub via `$VCT_HUB_PORT` → `<vct_root>/hub.port` → `7700`, and the token via `$VCT_HUB_TOKEN` → `<vct_root>/hub.token`. The Python client retries on `401` with cache invalidation (so a token rotation mid-session doesn't strand a long-running script).

## Common next steps

- Read [docs/CONFIGURATION.md](CONFIGURATION.md) to understand where each config file lives and why
- To verify which KG collection a session uses, look for the `weaviate-kg: resolved collections (...)` line in the weaviate-kg MCP startup log (`/context` shows context usage, not KG routing)
- Add `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` to `~/.claude/settings.json` to enable parallel agents (3–5x speedup on multi-file tasks)
- If you have an OpenAI key and want it as the default embedding provider, run the OnboardingWizard (Identity → Onboarding) or set it via Preferences → Secrets. The orchestrator validates via the free `GET /v1/models/text-embedding-3-small` endpoint — no billing entry created
- Check [docs/TROUBLESHOOTING.md](TROUBLESHOOTING.md) for container, MCP, hub, and hook issues
