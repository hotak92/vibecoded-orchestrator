# Troubleshooting

Common issues during install and first-run. If none of these help, open an issue on [GitHub](https://github.com/hotak92/vibecoded-orchestrator/issues) with the output of `python install.py --help` and your OS/Python version.

## First-install issues

Issues specific to `first-install.sh` / `first-install.command` / `first-install.bat` / `first-install.desktop`.

### macOS: "VCT Launcher is damaged and can't be opened" (Gatekeeper)

Gatekeeper blocks unsigned binaries downloaded from the internet. `first-install.command` strips the quarantine xattr automatically on binaries it downloads. If the warning appears anyway (e.g. you downloaded the `.dmg` manually):

```bash
xattr -cr /Applications/VCT\ Launcher.app
```

Then open the app from `/Applications`. This is the standard macOS procedure for unsigned third-party software; it does not bypass Gatekeeper, it tells Gatekeeper you trust this specific app.

Code signing and Apple Developer notarization are on the post-0.2.0 backlog.

### Windows: "Windows protected your PC" (SmartScreen)

The first run of an unsigned Windows executable shows SmartScreen's blue dialog. This is expected for v0.2.x — the build is not yet code-signed.

1. Click **More info**.
2. Click **Run anyway**.

SmartScreen remembers the choice per binary hash; subsequent runs on the same machine open without the dialog. Code signing is on the post-0.2.0 backlog.

### Windows: Update orchestrator binary handoff (V52-AH — FIXED in v0.2.52)

**Symptom (pre-v0.2.52 only)**: on Windows, after clicking "Update orchestrator" from the launcher GUI, the banner showed "newer binary on disk v0.2.5X, running v0.2.5X-1, Restart" and the restart relaunched the SAME old version, looping forever. On-disk `dist/windows-x64/vct-launcher.exe` was the OLD version even though `git pull` succeeded.

**Root cause**: Windows mandatory file locks prevented overwriting the running `.exe`. Linux/macOS advisory locks allowed the pre-pull rename pattern to work; Windows did not.

**Fix (v0.2.52)**: Velopack/Squirrel-style stage1 updater pattern. The launcher spawns `vct-updater.exe` (small statically-linked Rust binary) DETACHED before exiting; the updater polls the parent PID, waits for the launcher to exit (releasing file handles), performs `MoveFileExW(REPLACE_EXISTING|WRITE_THROUGH)` for each staged `<target>.new` sibling, then spawns the new launcher. Hand-off contract via `~/.vct/update.lock.json`.

**If you hit this on v0.2.52+**: the stage1 updater usually handles it automatically. If it fails for any reason, the legacy `restart_launcher` path still runs as a fallback (= same UX as v0.2.51, which is the existing `launcher_binary_swap_failed_locked` deferral with manual `git checkout` recovery instructions).

> **Corrected in v0.2.91** — this section used to end with "Either way, the update completes." **That claim was false and the field disproved it.** A failed swap could leave the SOURCE updated and the running `.exe` old *and git-dirty*, and until v0.2.91 no code path ever re-examined the on-disk binary outside the tail of a successful pull. Every subsequent update then reported "Already up to date" and changed nothing, so an install could sit frozen on an old binary indefinitely while its source tracked upstream perfectly. See the next section for how v0.2.91 detects and repairs that state.

### Windows: the launcher keeps running an OLD version even though updates succeed (FIXED in v0.2.91)

**Symptom**: "Update orchestrator" reports success (often "Already up to date"), `git log` shows your clone is current, but the launcher's About/version stays on an older release — and bugs that were fixed releases ago keep reproducing. `git status --porcelain -- launcher/dist/windows-x64/` shows ` M` rows.

**Root causes** (both fixed in v0.2.91):

1. **Abort paths clobbered a freshly-pulled binary.** When a pull's merge LANDED but its `--autostash` pop conflicted, the abort tail renamed the old running `.exe` back over the new bytes git had just written. The source advanced, the binary went backwards, and the binary was left diverged from HEAD — which fed the same loop on every later update.
2. **Nothing repaired the binary at rest.** "Already up to date" returned before the staging/handoff machinery, the self-update check compared git SHAs only (blind to the binary), and boot recovery inspected updater lock files only.

**What v0.2.91 does**:

- The abort tail compares the backup against the canonical file and **keeps the newer bytes** instead of restoring over them.
- The launcher reconciles the dist binaries **at rest** — at boot and at update-check time, and on the "Already up to date" branch — by comparing the running version against `launcher/dist/<arch>/<binary>.metadata.json` and against `git status -- launcher/dist/<arch>/`.
- When they disagree, HEAD's binary is staged as `<target>.new` and a swap is armed for **your next quit**. The launcher never restarts or quits itself; a `launcher_binary_stale` entry in `.claude/context/UPDATE_DEFERRED.md` names the running version, the on-disk version, and the one manual action.
- `python install.py --update` gained a real restore leg (`git checkout -- launcher/dist/<arch>/…`, falling back to `.new` staging plus the stage1 updater when the file is locked), so the repair works even with **no functioning launcher binary**.

**Manual recovery** (works on any version; also the fastest fix if you are on a pre-0.2.91 build):

```powershell
# 1. Fully quit the launcher (tray -> Quit) and stop the hub.
vct-hub --stop
# Confirm in Task Manager: no vct-launcher.exe / vct-hub.exe / vct-updater.exe.

cd C:\path\to\vibecoded-orchestrator
git status --porcelain -- launcher/dist/windows-x64/   # expect ` M` rows
git pull                                               # if the tree is behind
git checkout -- launcher/dist/windows-x64/             # HEAD's binaries land

# 2. Clear leftovers from the failed swap (safe only while nothing is running):
del launcher\dist\windows-x64\*.exe.new
del launcher\dist\windows-x64\vct-*.exe.old-*
del "$env:USERPROFILE\.vct\update.lock.json"
del "$env:USERPROFILE\.vct\update.result.json"

# 3. Verify, then reconcile hooks / MCP registrations, then relaunch.
(Get-Item .\launcher\dist\windows-x64\vct-launcher.exe).VersionInfo.FileVersion
python install.py --update
```

Before deleting anything, copy these aside:

- `%USERPROFILE%\.vct\logs\launcher.*.log` — the launcher's own diagnostics (v0.2.92+). **Always present**; this is the one to send.
- `<install>\state\logs\install.jsonl` — every `install.py` run.
- `%USERPROFILE%\.vct\update.log` — **only if it exists.** It is written by `vct-updater` during a binary-swap handoff, so an install where no update ever completed legitimately has none. Its absence means "no swap has run here", not "your diagnostics are broken".

On builds before v0.2.92 there is no launcher log at all: the launcher wrote to stderr, and a release Windows build has neither a console nor a stderr sink, so its warnings went nowhere. On those builds `install.jsonl` is the only always-present record, and it does not cover launcher-side update *checks*.

### Windows: MCP fork-bomb during update (V52-AI — FIXED in v0.2.52)

**Symptom (pre-v0.2.52 only)**: during or after `Update orchestrator`, the system slowed to a crawl. Task Manager showed dozens of `python.exe` processes (typically 50–100) OR `node.exe` processes (typically `npx @upstash/context7` / `@modelcontextprotocol/*`). CPU pinned at 100% for hours.

**Root cause**: during the update window, the launcher restart + MCP supervisor restart + Claude Code's reconnection attempts overlapped. On Windows mandatory locks, every MCP-spawn-against-an-updating-binary failed → supervisor retried → respawn loop.

**Fix (v0.2.52)**: 3-layer lockfile gate at `<vct_root>/.update-in-progress.json`. (1) Pre-update kill sweep terminates currently-running MCP-shaped processes; (2) every shipped MCP server reads the lockfile at startup and exits cleanly with exit code 75 when active — so every Claude Code respawn dies immediately, breaking the loop; (3) Rust RAII `Drop` impl deletes the lockfile on every exit path. Boot-time stale-cleanup removes lockfiles whose 15-min deadline passed.

**On v0.2.52+**: no action needed; the gate handles it. The kill sweep is strictly scoped to MCP-shaped processes (pattern: `claude_mcp_servers/` / `@modelcontextprotocol/` / `@upstash/context7`) — other Python/Node processes are unaffected.

**Emergency manual workaround** (only if the gate fails):

```powershell
Get-CimInstance Win32_Process | Where-Object {
    ($_.Name -eq "python.exe" -or $_.Name -eq "node.exe") -and
    ($_.CommandLine -match "mcp|claude_mcp_servers|@modelcontextprotocol|@upstash")
} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
```

### Windows: `install.py --update` step 7c "seeding Weaviate" hangs at 40-50% (V52-AJ — FIXED in v0.2.52)

**Symptom** (Windows + CPU-only, reported in v0.2.51 by users who configured `arctic` as their embedding in the launcher — then the Identity tab's embedding selector, since v0.2.102 Preferences → **Embedding profile (global)**): `install.py --update` reaches step `7c/10 seeding Weaviate` and hangs for hours at 40-50% completion. The log shows `CI-10: full sync (context change: embedding=None→'qwen3', ...)` — using qwen3 (slow on CPU: ~30s/chunk) instead of the user-selected arctic.

**Why it happened** (v0.2.51 root cause): `install.py` spawned `python sync_knowledge_graph.py` as a subprocess. The subprocess called `EmbeddingService.for_project()`, which read ONLY from `os.environ` (`ACTIVE_EMBEDDING` env var). It did NOT read `app_state.embedding.active_profile` from `launcher.db`, nor `.claude/settings.json`, nor `.claude/env`. Setting `ACTIVE_EMBEDDING=arctic` in `.claude/settings.json` had no effect — that file is read by Claude Code's MCP subprocesses, not by `install.py`'s sync subprocess.

**v0.2.52 fix (V52-AJ)**: 3-layer resolution chain now closes the disconnect:

1. `install.py` reads `launcher.db app_state[embedding.active_profile]` and threads `ACTIVE_EMBEDDING` + `EMBEDDING_MODEL` into the subprocess env before spawning `sync_knowledge_graph.py`.
2. `EmbeddingService.for_project()` reads `launcher.db` as fallback when env unset (single canonical chain: env → launcher.db → `"qwen3"` default).
3. This `docs/TROUBLESHOOTING.md` entry + `templates/ORCHESTRATOR-CLAUDE.md.template` documents the resolution chain so users + future Claude know which channel to use.

**On v0.2.52+**: no action needed. Whatever you selected in the launcher's Preferences → **Embedding profile (global)** (the only embedding selector since v0.2.102 — one value for every project) is what `install.py --update` will use. Setting `$env:ACTIVE_EMBEDDING` in PowerShell before running install.py still works as an override.

**Pre-v0.2.52 workaround** (if you're still on v0.2.51 and stuck): set the env var in your shell BEFORE running install.py:

```powershell
$env:ACTIVE_EMBEDDING = "arctic"
$env:EMBEDDING_MODEL = "snowflake-arctic-embed2:latest"
# Verify arctic2 is on Ollama:
ollama list | Select-String arctic
ollama pull snowflake-arctic-embed2:latest   # if missing

cd C:\path\to\vibecoded-orchestrator
python install.py --update
```

Speed expectation on CPU + 24GB RAM: ~1-2 s/chunk (arctic2) vs ~30 s/chunk (qwen3). Full sync of ~200 nodes completes in 5-10 minutes instead of "hours".

### Windows: `first-install.bat` crashes with `UnicodeEncodeError` (v0.2.25 / v0.2.26)

If you downloaded a v0.2.25 or v0.2.26 release zip and `first-install.bat` crashes at step `[5b/10]` with a message like:

```
UnicodeEncodeError: 'charmap' codec can't encode character '→' (U+2192)
  File "install.py", line 6205, in _resolve_service_safety
    print(f"  [{name}] not running ...")
```

…you've hit a Windows-only encoding bug in those releases. **Two fixes shipped in v0.2.27 (commits `97eceaf` + `a5b2971`)**: install.py now reconfigures its stdout/stderr to UTF-8 on Windows, and every `.ps1` script in the repo carries a UTF-8 BOM so PowerShell 5.1 (the OS default on Windows 10/11) can parse them. The release artifacts for v0.2.25 / v0.2.26 don't contain these fixes because they shipped post-tag.

**Recovery on stock Windows 10/11** — pick one:

1. **Recommended — upgrade to v0.2.27+ via git**. Open a terminal (any of PowerShell, cmd, Git Bash) in the directory where you extracted the zip:

   ```cmd
   git pull origin main
   first-install.bat
   ```

   The `git pull` brings in the two fixes; the second `first-install.bat` run completes normally. This works even though the **on-disk** install.py from the zip is still the broken one — the `git pull` overwrites it with the fixed version before any installation step runs.

2. **Run install.py with a forced UTF-8 environment** (no git needed). From cmd:

   ```cmd
   set PYTHONIOENCODING=utf-8
   set PYTHONUTF8=1
   python install.py --update
   ```

   Or from PowerShell:

   ```powershell
   $env:PYTHONIOENCODING = "utf-8"
   $env:PYTHONUTF8 = "1"
   python install.py --update
   ```

   This forces the legacy v0.2.25 / v0.2.26 install.py to use UTF-8 for stdout, sidestepping the `cp1252` codec entirely. Equivalent to the in-Python fix that landed in v0.2.27.

3. **Download the v0.2.27+ release zip directly** (the simplest if you don't have git installed): delete your old install and re-extract the new zip. Both fixes are baked into v0.2.27's `install.py` + `.ps1` files.

The fix is also belt-and-braces inside the launcher: when you click **Update orchestrator** from the launcher GUI (instead of running `install.py` from a terminal), the launcher binary itself sets `PYTHONIOENCODING=utf-8` + `PYTHONUTF8=1` on the Python subprocess — so the in-GUI update path works even on a v0.2.25 install where the on-disk install.py is still the broken version. This protection landed in launcher v0.2.27 commit `046e1dc`.

### Linux: `.desktop` file doesn't open on double-click

Some file managers require enabling executable-text activation before `.desktop` files open as programs rather than text.

**GNOME Files (Nautilus)**: Preferences → Behavior → Executable Text Files → "Run executable text files when they are opened".

**Thunar (XFCE)**: Edit → Preferences → Misc → "Run executable scripts by default".

**Dolphin (KDE)**: right-click → Properties → Permissions → Is executable, then double-click again.

Alternatively, run from a terminal:

```bash
bash first-install.sh
```

### Browse button doesn't open a folder picker

Resolved in commit `2c3429d`. Earlier wizard builds dynamically imported `@tauri-apps/plugin-dialog`, which Vite couldn't bundle — clicking Browse silently failed. Static imports were the fix.

If you still see this on a build older than `2c3429d`, pull the latest:

```bash
git pull
bash first-install.sh --lightweight
```

(`--lightweight` skips model pulls and KG seeding; only re-resolves the launcher build.)

### Project tabs (Hooks / MCP / Agents / Skills) appear empty after registration

Resolved in commit `03eb485`. Earlier launcher builds registered projects without populating the per-project state DB; the tabs read from that DB and showed "no entries" until the next launcher session triggered a manual refresh.

Click the **Refresh** button on the affected tab if you're on a build before `03eb485` and don't want to re-clone. New registrations on current builds populate immediately.

(Custom MCP servers added via `.claude/settings.json` outside the launcher's "Add MCP" flow are still skipped by the initial populate — known gap on the v0.2.x backlog. Workaround: re-add via the launcher's "Add MCP" button, or click **Refresh** on the project's Hooks/Agents tabs for the parts they cover. There is no per-project MCP tab yet; one is scheduled for v0.2.102 by the owner.)

### Bundled launcher binary is stale (built from a different launcher source)

`first-install.*` ships a prebuilt Linux x64 launcher binary at `launcher/dist/linux-x64/vct-launcher` (~30 MB). The installer compares its `source_hash` (in `vct-launcher.metadata.json` alongside it) against the live `launcher/` subtree — if they differ, the binary is treated as stale and the installer falls through to the download / build menu.

If you see "Bundled binary is stale, will try download/build" the bundled binary is older than the `launcher/` source you cloned. This is the expected behavior — your cloned `launcher/` is ahead of the bundled snapshot. Either:

- **Build from source** (option 2 in the menu): clean, ~5-15 min, requires Node + Tauri toolchain.
- **Download from Releases** (option 1, default): fast, but won't include uncommitted launcher source changes.
- **Rebuild the bundle locally** (contributors): `bash scripts/build-bundled-launcher.sh` rebuilds the bundled binary + metadata at the current HEAD.

### Shell-function wrappers shadow `node` / `npm` / `pnpm`

Tools like `lean-ctx`, `asdf`, `fnm`, `nvm`, and `corepack` install shell functions that wrap `node` / `npm` / `pnpm`. `command -v node` reports them as present, but `node --version` may fail (the wrapper resolves to a non-binary, or the underlying binary doesn't exist).

`first-install.sh` / `first-install.bat` now detect this — `_resolves_to_binary` rejects function/builtin shadows, `_ensure_path_for_tool` probes known-binary locations (`~/.local/bin`, `~/.fnm/aliases/default/bin`, `~/.nvm/versions/node/*/bin`, `/usr/local/bin`, `/usr/bin`) and prepends them to PATH while unsetting the shell function. If the loud-stop prompt still says a tool is missing after recheck, no real binary exists anywhere — install the tool via your OS package manager:

```bash
# Linux
sudo apt install -y nodejs npm     # Debian/Ubuntu
sudo dnf install -y nodejs npm     # Fedora/RHEL
sudo pacman -S nodejs npm          # Arch

# macOS
brew install node

# Windows
winget install OpenJS.NodeJS
```

If a build still fails because of a wrapper that bypasses our detection, the recovery guide at [docs/INSTALL_RECOVERY.md](INSTALL_RECOVERY.md) walks Claude Code through finishing the install.

### No container runtime found

`first-install.*` prints a URL and exits if it cannot install a container runtime automatically (macOS and Windows require manual install; Linux uses pkexec to attempt it interactively).

- **Linux**: `sudo apt install podman` (Debian/Ubuntu) or `sudo dnf install podman` (Fedora/RHEL) or `sudo pacman -S podman` (Arch), then re-run `bash first-install.sh`.
- **macOS**: install [Podman Desktop](https://podman-desktop.io/) or [Docker Desktop](https://www.docker.com/products/docker-desktop), then re-run `bash first-install.sh`.
- **Windows**: install [Docker Desktop](https://www.docker.com/products/docker-desktop) or [Podman Desktop](https://podman-desktop.io/), then double-click `first-install.bat` again.

### No compose provider ("looking up compose provider failed")

Install step 5 starts the services with compose. `podman compose` is only a delegator: it needs `podman-compose` or `docker-compose` installed. Since v0.2.106 the installer checks this right after detecting the runtime — a fresh install stops there (before the venv) with the command for your OS, an `--update` warns, and `install.py --bootstrap` lists the blocking `compose_provider` prereq (`vco doctor` too).

- **macOS**: `brew install podman-compose` (Docker Desktop ships `docker compose`). Not on an Intel Mac: see [macos-install.md](macos-install.md#intel-macs).
- **Linux**: your distribution's `podman-compose` package (`sudo apt-get install -y podman-compose`, `sudo dnf install -y podman-compose`, …); for Docker, `docker-compose-plugin`.
- **Windows**: `winget install --id Docker.DockerCompose` (podman compose delegates to it); Docker Desktop ships compose.

Check with `podman-compose version` / `docker compose version`, then re-run the installer.

### Docker Hub rate limit on an image pull ("toomanyrequests")

Docker Hub (which also serves `cr.weaviate.io`) refuses anonymous pulls past a quota. Since v0.2.106 install step 5 pulls the Weaviate / local models image itself before `compose up` (`vco_lib/compose_image_prepull.py`, `ensure_image`), and a pull refused with `toomanyrequests` / HTTP 429 / "pull rate limit" is retried from Google's official Docker Hub mirror with the same path and tag (`cr.weaviate.io/semitechnologies/weaviate:<tag>` → `mirror.gcr.io/semitechnologies/weaviate:<tag>`; `docker.io/<ns>/<img>` → `mirror.gcr.io/<ns>/<img>`; library images → `mirror.gcr.io/library/<img>`), then tagged under the original name. When the engine can read the original registry's digests (`<engine> manifest inspect`), the mirror image must match one of them or it is removed and refused; when it cannot (the registry is refusing), the mirror is accepted and the install prints and logs that it is unverified. Any other pull failure is reported as before (`service_image_pull_failed` for a service being recreated). By hand: `podman pull mirror.gcr.io/semitechnologies/weaviate:<tag> && podman tag mirror.gcr.io/semitechnologies/weaviate:<tag> cr.weaviate.io/semitechnologies/weaviate:<tag>`, or log in (`podman login docker.io`) for a higher quota.

### GPU hardware detected but no driver installed

`first-install.*` detects NVIDIA and AMD GPU hardware but does not attempt driver installation — driver installs require a reboot and carry risk. If it prints a GPU URL:

- **NVIDIA**: install the driver from <https://www.nvidia.com/drivers>, then install the NVIDIA Container Toolkit from <https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html>. Re-run `bash first-install.sh` after.
- **AMD (ROCm)**: install ROCm from <https://rocm.docs.amd.com/en/latest/deploy/linux/quick_start.html>. Re-run after.

Without a driver, `first-install.*` continues with CPU-only mode automatically.

### GPU mode flaps between CUDA and CPU across reboots (exactly-8GB-VRAM hosts)

If you have exactly 8 GB of VRAM on the NVIDIA card and `install.py --update` decides "CPU mode" some boots and "CUDA mode" other boots, the auto-tier-up to `qwen3-embedding` is hitting the boundary case. The threshold check uses `>= 8GB` (inclusive) which is correct in theory, but **NVIDIA drivers reserve some VRAM at boot for the framebuffer + compositor**, so `nvidia-smi` reports anywhere from 7.6 GB to 8.0 GB depending on whether a display is connected, whether the compositor is running, and whether you booted with a different kernel module.

Symptoms: services come up in CUDA mode after one reboot but CPU mode after the next; you see `code-embed` switching between `:11440-codesage` and `:11440-ollama` backends in logs. To pin to CPU and stop the flap:

```bash
python install.py --update --gpu-vram-threshold-gb 9
```

This raises the threshold above 8.0 GB so the host falls into the CPU tier deterministically. Alternative: `--cpu-only` skips the GPU probe entirely.

### Python 3.14 detected at install step 1/10 with a wheel-coverage error

On v0.2.53+, `_check_python_version` (install.py:6979) detects Python ≥ 3.14 and probes wheel coverage via `pip install --dry-run --only-binary=:all:` against a representative set of binary-heavy deps (`weaviate-client`, `pydantic`, `httpx`). When the probe reports the install would fall back to source build, step 1/10 fails fast with:

```
FAIL
  Python 3.14.X is too new — wheels are not yet published for VCO's binary deps.
  pip would try to build from source, which typically fails without a C/C++ toolchain installed.

  Workaround: install Python 3.12 or 3.13 and re-run first-install with that interpreter:
    # macOS / Homebrew:
    brew install python@3.13
    /opt/homebrew/bin/python3.13 install.py
    # Linux / apt:
    sudo apt install python3.13
    python3.13 install.py
    # Windows / py launcher:
    py -3.13 install.py
```

This is a fail-fast rather than a wait-for-pip-to-fail-15-minutes-deep. The same probe runs in the bootstrap envelope (`_bootstrap_python_wheel_support`, install.py:716) so the `system.python.wheel_support_ok` field in `state/logs/bootstrap-prepass.json` indicates the same condition without running the full install. The check is gated on Python ≥ 3.14 because wheel coverage for 3.12 / 3.13 is universal in practice.

If you already created a venv on 3.14, delete `.venv/` and re-run install with a 3.13 / 3.12 interpreter — install.py won't rebuild the venv just to downgrade. Verify the venv came up on the right interpreter: `cat .venv/pyvenv.cfg | grep version` should show 3.12.x or 3.13.x.

### `install.py` looks hung mid-step (pip / npm / playwright)

Through v0.2.52, several install steps (`pip install -r`, `pip install -e`, `npm install -g`, `npx playwright install`) blocked on long-running subprocesses with no output, making the install indistinguishable from a hang. v0.2.53 routes these through `_run_logged_subprocess` (install.py:10844) with two changes:

1. **Dot-cycle animation** after 3 s of subprocess silence — you see `[12s] pip-install ...` with cycling dots, refreshed once per second. The leading second-count is monotonic from subprocess start. As long as the seconds are advancing, the subprocess is alive.
2. **Finite per-request pip timeout**: pip is now invoked with `--timeout 60 --retries 5 --prefer-binary` (`_pip_install_flags`, install.py:10777). Previously pip used its default 15-second timeout but install.py wrapped pip in an unbounded outer subprocess — so a stuck pip call could block install.py indefinitely. The new shape gives pip 60 s per HTTP request and surfaces a clean failure (with stderr tail) if the subprocess's outer timeout fires.

What changed for you: if your network is so slow pip is making real progress but slowly, you may now hit the outer subprocess timeout where you previously did not. Check the elapsed-seconds counter — if it stops advancing, the subprocess genuinely hung. If it keeps advancing past the timeout, file an issue with the bootstrap envelope + step log.

### Podman: "machine not initialized" on macOS / Windows

The first time you run install on macOS or Windows with Podman selected, the Podman daemon needs a one-time `machine init`. v0.2.51+ install.py auto-runs `podman machine start` if the machine exists but is stopped — but it deliberately does NOT auto-run `podman machine init` (which writes a several-GB VM image to your home directory; should be a user-explicit step). Symptom: `install.py` exits with a `UPDATE_DEFERRED.md` entry naming the `podman machine init` command.

Recovery (one-time setup):

```bash
podman machine init --memory 4096 --cpus 2 --disk-size 30
podman machine start
podman info                          # sanity-check; should print the connection URI
python install.py --update           # re-run install — the deferral self-clears once Podman responds
```

The `--memory 4096 --cpus 2 --disk-size 30` flags are a sensible default for VCO (Weaviate plus local models + code-embed comfortably fit). Without them, Podman's machine defaults are smaller and the Weaviate container can run out of memory under embedding load.

If `podman machine init` fails with "out of disk", clear `~/.local/share/containers/podman/machine/` and retry — the partial download blocks the next init attempt.

### V52-M: bundled hooks shipped without exec bit (FIXED in v0.2.53)

**Symptom (pre-v0.2.53 only)**: hooks dropped into a fresh project by `install.py` (e.g. `bash-context-inject.sh`, `pre-edit-context-inject.sh`) never fired. `claude mcp list` was healthy, the hook registrations in `.claude/settings.json` looked correct, but the hook script behaviour was silently absent. Cause: a subset of `templates/hooks/*.sh` shipped with mode `0644` (no exec bit), and on POSIX Claude Code refuses to invoke a non-executable hook.

**Root cause**: `shutil.copy2` (used by install.py's hook copier) preserves the source file's mode. Any contributor who committed a 664-mode hook silently disabled it for every fresh install. The pre-existing test `test_install_into_fresh_target_linux` caught three such hooks in v0.2.52.

**Fix (v0.2.53)**: belt-and-braces — `install.py:11299` now force-chmods every copied `*.sh` hook target to `0o755` after `copy2`. Source mode is no longer trusted. Same pass also fixed a UTF-8 BOM regression on a couple of `.ps1` siblings that made PowerShell 5.1 refuse to parse them.

**Recovery on v0.2.52 → v0.2.53**: re-run `python install.py --update` from the install root. The chmod-0755 defence runs against every copied hook target, activating any hook that was silently dead before. No data-side work required.

### Bundled binary path drift on in-place upgrade

If you upgrade VCO in place (e.g. `python install.py --update` on top of an existing install where the launcher binary was previously copied to a non-default location), the launcher may keep launching from the OLD path while the new bundled binary lives at the new path. Symptom: launcher UI reports the OLD version after an update; the new `vct-launcher` and `vct-hub` binaries are present in the install root but nothing picks them up.

Workaround:

1. From the install root, locate both binaries: `find . -name 'vct-launcher*' -o -name 'vct-hub*'` (expect 2-4 hits).
2. The canonical paths are `launcher/dist/<os>-<arch>/vct-launcher{,.exe}` and `launcher/dist/<os>-<arch>/vct-hub{,.exe}` (both binaries live in the same folder). Any binaries at non-canonical paths are stale.
3. Delete the stale copies (NOT the canonical ones).
4. Quit + relaunch the launcher. If the shortcut still opens the old binary, run `python install.py --desktop-icon-only` from the install root: it writes the desktop and application-menu entries again, pointing at the canonical binary.

This is rare — most installs stay on the canonical paths. It happens when an earlier version's installer placed binaries in `~/bin/`, `~/.local/bin/`, or `/usr/local/bin/` and a manual upgrade left the symlinks behind.

---

## Bypass permissions mode

By default, Claude Code prompts for approval on every tool call. With 30+ approvals per setup session, this gets painful fast. The orchestrator ships with `"defaultMode": "bypassPermissions"` in `.claude/settings.json`. How you opt in depends on which Claude Code client you use (the primary target is **VS Code with the [Claude Code extension](https://docs.anthropic.com/en/docs/claude-code/ide-integrations)**; any client that reads `.claude/` works):

**VS Code extension** (primary target): the extension wraps the underlying Claude Code engine and gates bypass mode behind an extra setting:

1. Open VS Code Settings (`Ctrl+,` on Windows/Linux, `Cmd+,` on macOS)
2. Search for **"claude bypass"**
3. Enable **"Claude Code: Allow Bypass Permissions Mode"**
4. Restart the VS Code window

When active, you'll see **"Bypass permissions"** in the Claude Code status bar at the bottom of VS Code. Claude will not prompt for individual tool approvals.

**Claude Code CLI** (optional, or Claude Desktop app): pass the flag directly, no extra config:

```bash
claude --dangerously-skip-permissions
```

The CLI/Desktop app honour `.claude/settings.json` directly, so this flag is the only thing you usually need.

You can disable bypass permissions again later by removing the `"defaultMode"` line from `.claude/settings.json`.

## Weaviate container won't start

**Port 8081 already in use**:

```bash
# Linux / macOS
sudo lsof -i :8081
# Or on Linux
sudo netstat -tulpn | grep 8081

# Windows
netstat -ano | findstr :8081
```

Stop whatever is using the port, or move VCO's Weaviate with `python -m vco_lib.service_endpoints move --service weaviate --port <free-port>` (the row is the source of truth since v0.2.97; every surface is re-projected by the move).

**Container runtime not running**:

```bash
# Linux (Podman)
systemctl --user start podman.socket

# Linux / macOS (Docker)
sudo systemctl start docker              # Linux
open -a Docker                           # macOS (Docker Desktop)

# Windows
# Start Docker Desktop from the Start menu
```

**Insufficient memory**: Weaviate needs ~512 MB RAM minimum, 1-2 GB to run comfortably. On Docker Desktop, raise the memory limit under Settings → Resources.

## Backing up the Weaviate volume

VCO has TWO automatic restarters that can bring a stopped service back mid-copy: the launcher's services watcher (a ~30 s poll) and the hub's infra watchdog. Since v0.2.106 both honor the same pause marker, and **Stop on the launcher's Services page is the supported way to hold them off**:

1. In the launcher, open **Services** and press **Stop** on Weaviate (or **Stop All**). That writes the shared pause marker, so BOTH restarters leave the service down until you press Start again. A stop done outside VCO (`podman stop` / `docker stop` in a terminal) cannot be told apart from a crash and WILL be auto-restarted — use the buttons, not the terminal.
2. Copy the volume while the service is down, e.g. `podman volume export vco_weaviate_data -o weaviate-backup.tar` (or copy the volume directory under the runtime's volume root).
3. Press **Start** on Weaviate — that clears the pause and supervision resumes.

Keep the launcher running (not restarted) while the pause must hold: on launcher start the boot auto-start deliberately brings the stack back up. If you need automatic restarts off for longer, Preferences → Services has a **"Restart stopped services automatically"** switch that stands down both restarters.

## Weaviate collections lose their data at every restart (Weaviate 1.37)

**Symptom**: a collection is still listed in the schema, but every search or listing fails with
`tried to browse non-existing index` / `cannot get shards status for a non-existing index`. Rebuilding it helps
until the next restart of the Weaviate container. `vco doctor` reports `weaviate_collection_index_missing`.

**Cause** (an upstream Weaviate defect, read in the 1.37.18 source): Weaviate keeps its schema in a raft log and,
on a small install, never takes a raft snapshot (its default threshold is 8192 entries), so every start replays the
whole log. From 1.37 a replayed collection delete is recorded as an "orphan" whose data is dropped at the end of the
start, unless a later create used the EXACT same name. The data folder, however, is named by the lower-cased class
name. So a delete of `ProjectX_KnowledgeGraph` followed by a create of `ProjectX_Knowledgegraph` drops the live
collection's data at every start. VCO's v0.2.88 re-spelling of the orchestrator's own collections
(`VibecodedOrchestrator_*` → `VibeCodedOrchestrator_*`) left exactly that history on some machines.

**What VCO does since v0.2.106**:

- the shipped compose has Weaviate snapshot its schema within a minute of any change (`RAFT_SNAPSHOT_THRESHOLD`,
  `RAFT_SNAPSHOT_INTERVAL`); once a snapshot holds the history, a start replays nothing dangerous;
- before VCO moves data from Weaviate 1.28 or older to a newer release (`python install.py --update`,
  `python -m vco_lib.service_endpoints hand-to-vco --service weaviate`, the session restart of a stopped container,
  a port move, the launcher's volume migration), it runs the OLD image once on the same data until a snapshot
  holds the whole history, then starts the old container again. If it cannot, the container is left as it is and
  `weaviate_upgrade_snapshot_refused` explains why — VCO never starts a newer Weaviate on data whose snapshot
  state it does not know;
- VCO does not create a collection while a delete of the same name in other letter case can still be replayed;
- `vco doctor` reports the damage (`weaviate_collection_index_missing`) and the risk
  (`weaviate_raft_replay_exposed`).

**Check**: `python -m vco_lib.weaviate_raft_guard status` prints the Weaviate version, the raft log and snapshot
indexes (`covered: yes` when the latest snapshot holds the whole log) and, for every collection whose name differs only in case from one VCO derived or deleted (the collections the defect can hit), whether its data index is gone.

**Repair a damaged collection — in this order** (rebuilding before step 1 is wiped again at the next restart):

1. Make sure the running Weaviate takes snapshots: a VCO-managed container is recreated with the settings by
   `python install.py --update`; for one you run yourself, add the two variables above.
2. Drop each broken collection (its data is already gone) and create it again:
   `curl -X DELETE <weaviate-url>/v1/schema/<Collection>`, then `python install.py --update` (the orchestrator
   root re-creates its missing collections) or, for another project,
   `python -m vco_lib.project_init bootstrap-collections --name "<project name>" --project-folder <project folder>`.
3. Re-fill it from its sources: `.claude/scripts/kg-sync --all` (knowledge graph from `knowledge/`, docs from
   `docs/`).
4. Before any restart, wait until `python -m vco_lib.weaviate_raft_guard status` prints `covered: yes`.

**Moving Weaviate by hand**: before you start a newer Weaviate on data an older one wrote, take the snapshot with
the old container's own image: `python -m vco_lib.weaviate_raft_guard snapshot --container <name>`.

## Local models container won't start

**GPU not detected**:

```bash
nvidia-smi                                                # verify NVIDIA driver
docker run --rm --gpus all nvidia/cuda:12.0-base nvidia-smi   # verify Docker GPU access
```

If the second command fails, install the NVIDIA Container Toolkit: <https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html>

**Port 11435 in use**: same pattern as Weaviate — check with `lsof` / `netstat`, stop the conflicting process, or move VCO's local model server with `python -m vco_lib.service_endpoints move --service local_models --port <free-port>`.

**A model is missing or does not load** (v0.2.111+): the container runs llama.cpp's `llama-server`, not Ollama, so `ollama pull` / `ollama list` do not exist inside it. The server reads every model file from the host directory mounted at `/models` — `~/.vct/local-models` by default (`VCT_LOCAL_MODELS_SOURCE` in `infrastructure/.env` when install set another one). Install places each file there by sha256: an Ollama blob already on this machine is reused (hardlinked or copied), otherwise it is downloaded from Hugging Face.

```bash
df -h ~/.vct/local-models          # check disk space (need ~10-15 GB free)
curl -I https://huggingface.co     # check network (downloads come from Hugging Face)
```

See what the server can serve, and why a model does not answer:

```bash
LM_KEY_FILE="$(python -m vco_lib.local_model_server.api_key path)"
curl -s -H @<(printf 'Authorization: Bearer %s\n' "$(cat "$LM_KEY_FILE")") http://127.0.0.1:11435/v1/models
# Every model it serves; one without a readable file has no "context_length".
python -m vco_lib.local_models_ops ollama-health    # one real embed probe: names the cause (missing file, unloadable, busy, ...)
```

PowerShell sends the header over stdin too, so the key is neither printed nor placed in argv:

```powershell
"Authorization: Bearer $((Get-Content -Raw (python -m vco_lib.local_model_server.api_key path)).Trim())" | curl.exe -s -H @- http://127.0.0.1:11435/v1/models
```

If a file is missing, place it again — each file is checked against the sha256 VCO's model table pins, and a file with the wrong digest is never overwritten unless you pass `--replace`:

```bash
python -m vco_lib.embedding_pull_plan show     # the models this machine uses
python -m vco_lib.embedding_pull_plan ensure   # place what is missing, then reload VCO's container
# or one model by hand (its id or an alias; --dry-run first shows what would happen):
python -m vco_lib.local_model_server.provision --model qwen3-embedding:0.6b --dest ~/.vct/local-models --dry-run
python -m vco_lib.local_model_server.provision --model qwen3-embedding:0.6b --dest ~/.vct/local-models
```

The by-hand route places the file only; the server reads it at its next start. On a container row use `podman restart vco_local_models` or `docker restart vco_local_models`; on a native row use the launcher's **Services → Local models → Restart** (it restarts only the native server child, not the hub). A model the health probe reports as unloadable is the file's problem as a rule — the probe's text says when one restart is worth trying.

> The canonical container name is `vco_local_models` since v0.2.111 (per `vco_lib/containers.py::CANONICAL_CONTAINERS`). The older names `vco_ollama` and `ollama_claude` are kept as aliases in `HISTORICAL_ALIASES` so an existing container is still found — docs and tooling use the canonical form.

## The local model server does not use the GPU (v0.2.111)

A GPU can be detected, handed to the server and still sit idle: llama.cpp loads each backend best-effort and falls back to the CPU without a word when a runtime is missing, and a model can be listed on a GPU and still load with every layer on the CPU. Since v0.2.111 VCO checks the result in three layers:

| Layer | Question | How | Where it runs |
|---|---|---|---|
| Device | did the GPU device reach the container `vco_local_models`? | the container runtime's own inspect | install (after `compose up`, when the GPU overlay was used) and every session start; Linux container rows only |
| Backend | does `llama-server` see a hardware GPU of the kind this install uses (CUDA, ROCm/HIP, Vulkan, Metal)? | `llama-server --list-devices` — inside the container, or the native binary on Windows/macOS. A software renderer (llvmpipe, lavapipe, SwiftShader) never counts | install step `[2c]` on Windows/macOS (from the staging folder, before the runtime is placed), every session start, `vco doctor` |
| Model | does a loaded model put its layers on the GPU? | ONE short test load beside the running server (the smallest model file already on disk), reading its `offloaded N/M layers to GPU` line, then stopped | `vco doctor` only — never install or session start |

An install recorded as CPU expects no GPU and is not checked. A check that cannot tell is **unknown** and writes no entry: only a positive reading is a verdict, and a CPU run is never silent — each failed layer writes the entry below that names the fix. The last session-start verdict is cached in `<install root>/.claude/state/local_models_gpu.json` and shown on the launcher's **Services → Local models** page as the device check it is: "GPU visible to the local model server (<kind>)", or the warning "No GPU visible to the local model server (<kind>) — it runs on the CPU" (a CPU install shows "No GPU expected for this install"). It says nothing about whether a loaded model puts its layers on the GPU — that is `vco doctor`'s test load. A check that could not tell replaces the cached verdict with `unknown`, which shows no pill; no file means no session has checked yet.

```bash
vco doctor                                          # all three layers, including the short test load
python -m vco_lib.gpu_verify --session --json       # the session-start check by hand: {"kind": "ok" | "missing" | "skip" | "unknown", ...}
```

| Entry | Written when | What to do |
|---|---|---|
| `compose_gpu_device_missing` | The device did not reach the container (Linux). | The entry's recipe recreates the stack with a CDI-capable compose tool (podman-compose) and regenerates the nvidia-ctk CDI spec; then `python install.py --update`. |
| `local_models_gpu_unavailable` | The GPU build in use lists no hardware GPU of its kind: the NVIDIA driver is missing or older than 528.33 (the CUDA 12.4 build's minimum), or `--list-devices` lists nothing, only devices of another kind, or only a software renderer. Written by install step `[2c]` on Windows/macOS and by the session-start check on every OS. | Install or update the graphics driver (VCO never does: <https://www.nvidia.com/drivers> or <https://www.amd.com/en/support>), then `python install.py --update`. The server runs on the CPU meanwhile. The entry clears only when a check really sees the GPU. |
| `local_models_gpu_not_offloading` | The GPU is listed, but a model loaded with every layer requested on it places none there (not enough free GPU memory, or a driver problem). Written by `vco doctor` only. | Free GPU memory or close what holds it (or pick a smaller chat model), then run `vco doctor` again: a test load that offloads clears the entry. A test load that cannot tell writes nothing. |

## Native local model server on Windows and macOS (v0.2.111)

Linux runs the local model server in its container (the image carries the GPU runtime). Windows and macOS run the same `llama-server` build (llama.cpp release `b13043`, the build the container images use) as a native process that the hub starts and supervises. `install.py` places it at step `[2c/10]`, on a first install and at every `--update`:

| Machine | What is downloaded (from the upstream llama.cpp release on GitHub) | Size |
|---|---|---|
| Windows, NVIDIA (driver 528.33 or newer) | CUDA 12.4 build of `llama-server` + NVIDIA's CUDA runtime libraries | ~376 MB + ~391 MB |
| Windows, AMD | ROCm build, which includes AMD's HIP runtime libraries; the Vulkan build if that one cannot use the GPU | ~315 MB; ~39 MB |
| Windows, no supported GPU | CPU build | ~26 MB |
| macOS, Apple Silicon | Metal build | ~17 MB |
| macOS, Intel | x64 build (CPU; used through Metal when it lists a Metal device) | ~13 MB |

- **Consent.** A GPU runtime on Windows and every macOS download need an interactive **yes** — `--yes`, `--quiet` or a run without a terminal is not consent. Windows then runs the CPU build; macOS has no local model server until the Metal build is accepted. Either way `local_models_runtime_missing` is written. The Windows CPU build is downloaded without a question. To accept later: `python install.py --update` in a terminal.
- **NVIDIA driver missing or too old.** An interactive install opens <https://www.nvidia.com/drivers> and asks whether to continue on the CPU for now; answering **no** stops the install before anything changed (update the driver, then `python install.py --update`). VCO never downloads or installs graphics drivers.
- **Checked before anything runs.** Each file is streamed over HTTPS, refused past its pinned size, and its SHA-256 checked against the pins in `vco_lib/local_model_server/native_assets.toml` before it is extracted or run. It is unpacked with a path-safe extractor into a staging folder, and a GPU build is placed only when `llama-server --list-devices`, run from staging, lists a hardware GPU of its kind — otherwise the next build in the table's order is tried, ending on the CPU build. A GPU build that cannot see the GPU writes `local_models_gpu_unavailable`.
- **macOS.** After the consent line, VCO removes the download-quarantine flag from the verified files only. If macOS still refuses to run it, allow it in System Settings → Privacy & Security → Open Anyway.
- **Licences.** llama.cpp is MIT; NVIDIA's CUDA runtime libraries are under the NVIDIA CUDA Toolkit EULA (Attachment A); the AMD HIP libraries are under the AMD HIP SDK terms. VCO downloads them from the llama.cpp release and never re-hosts them. Details: [`THIRD_PARTY.md`](../THIRD_PARTY.md).

Where it lives (`<vct_root>` is `~/.vct`, or `VCT_STATE_DIR`):

| Path | What |
|---|---|
| `~/.vct/local-models-runtime/<backend>/` | The placed runtime, one folder per backend (`cuda`, `hip`, `vulkan`, `metal`, `cpu`). Removed by the uninstaller together with VCO's state. |
| `~/.vct/local-models/` | The model files, and `launch.json` — the launch descriptor the hub executes (no flag list of its own). |
| `<vct_root>/state/local-models.pid` | The pid record of the server the hub holds. |
| `<vct_root>/logs/local-models-native.log` | The server's output (the previous run is kept as `.1`). Read this first when the server does not come up. |

The hub supervises it like the model gateway: a `/health` check every 10 s, and a server that died is started again **once** per hub session. The automatic-restart switch (Preferences → Services) switches respawns off. **Services → Local models → Stop** writes the shared pause marker and immediately stops only the native server child; it stays stopped until **Start**. **Start** clears the marker and has the hub start the child. **Restart** stops and starts that child only — it never stops or restarts the hub. All three actions report an error if the hub or its native supervisor is not running; they never claim success in that case. The status pill is the local model server's own health probe, refreshed after the action. The server binds all interfaces there because a container in the engine's VM reaches the host only that way; it is protected by the local model server's API key, so a firewall prompt for `llama-server` is expected.

| Entry | Written when | What to do |
|---|---|---|
| `local_models_runtime_missing` | The native runtime was not placed for this machine's GPU: the consent question was declined or could not be asked (`--yes`, `--quiet`, no terminal), the NVIDIA driver is missing or older than 528.33, or a download, size check, SHA-256 check, extraction or placement failed. The entry's text says which. | Run `python install.py --update` in a terminal (without `--yes` / `--quiet`) and answer Y. Windows runs the CPU build meanwhile; macOS has no local model server until then. Every update asks again and drops the entry once the runtime is in place. |
| `local_models_native_unsupervised` | The native server died twice in one hub session; the hub no longer restarts it automatically. | Read `<vct_root>/logs/local-models-native.log`, fix the cause (a model file, the driver, the GPU memory), then use **Services → Local models → Restart** to start a fresh child and reset its supervision budget. The entry clears when the hub's health check sees the server answer. |

## MCP connection failures in Claude Code

Symptom: Claude says "MCP server weaviate-kg is not connected" or tool calls like `hybrid_search` fail.

**Check MCP status**:

```bash
claude mcp list
# Expected: weaviate-kg ✓ Connected, playwright ✓ Connected
# playwright appears only when npx resolves on PATH; see "npx is not on
# PATH" below. (v0.2.101 deleted the search MCP; v0.2.102 deleted the
# mermaid/excalidraw diagram wrapper MCPs — a legacy entry is scrubbed
# automatically by the ordinary install/update. The launcher's Permissions
# tab disables a server per project via
# ~/.claude.json projects[<project>].disabledMcpServers.)
# (lean-ctx or the MCP server of an optional module may also appear if installed.)
```

> **"Where is the `ollama` MCP / `chat` / `read_image` tool?"** There is no MCP server for the local model server. Claude's native reasoning and the built-in `Read` tool (which handles images via vision) cover those use cases at higher quality. The local model server runs as infrastructure on `:11435` — it powers Weaviate's text embeddings and the code-embedding service CPU fallback — and is not exposed as an MCP tool.

**Common causes**:

1. **Editor opened before containers started**: restart your Claude Code session (VS Code window reload, restart the CLI, or reopen Claude Desktop) once `docker ps` / `podman ps` shows Weaviate + local models running.
2. **Wrong Python in MCP config**: `MCP_PYTHON` must point at the `install.py`-created venv, not system Python — check `.claude/settings.json` → `env` (the canonical channel; CLI / Desktop app / VS Code extension all read it, and MCP subprocesses inherit from it). Do NOT put these keys in `.vscode/settings.json` `claude-code.env` — that block does not propagate to MCP subprocesses on Linux (empirical sentinel testing confirmed). If your project has keys there, copy them into `.claude/settings.json` `env` — same shape, different file.
3. **Embedding model mismatch**: `ACTIVE_EMBEDDING` must match a model the local model server can serve. Default is `qwen3` with model `qwen3-embedding:0.6b` (served as `qwen3-embedding-0.6b`). Verify with the authenticated model-listing command under "A model is missing or does not load" above — a model listed without `context_length` has no readable file — and `python -m vco_lib.embedding_pull_plan show` for the models this machine should have.
4. **`npx` is not on PATH** (v0.2.91): `playwright` is registered as the bare command `npx`, which Claude Code resolves from the spawn PATH at MCP-launch time. With no Node.js installed there is nothing to resolve, so the server never starts and `claude mcp list` shows only "Failed to connect". This was silent for months in the field; it is now surfaced in three places:

   ```bash
   vco doctor                 # names the unspawnable entries + the fix
   python -m vco_lib.npx_resolver --json   # just the resolution verdict
   ```

   The launcher's MCP-registration badge turns **yellow** with the same remediation, and every install/update leaves an `npx_missing_mcp_unspawnable` entry in `.claude/context/UPDATE_DEFERRED.md` that clears itself on the first run after Node is installed.

## vct-hub troubleshooting

The launcher's HTTP hub is a detached binary (`vct-hub`) shipped alongside `vct-launcher` in `launcher/dist/<arch>/`. It outlives the launcher GUI: close the GUI and hooks, MCP servers, and resolver clients can still reach the hub on `http://127.0.0.1:7700`. It is started by `install.py`'s post-install step, by the `session-start-ensure-hub.sh` Claude Code hook, by `.vscode/tasks.json` on `folderOpen`, and by the launcher itself on GUI start. See `launcher/src-tauri/vct-hub/src/{lifecycle,lockfile,auth,boot}.rs` for the implementation.

### Quick health check

```bash
vct-hub --status
# Possible outputs (exit codes in parentheses):
#   running pid=12345   (exit 0) — hub is up
#   not-running         (exit 1) — no hub started
#   stale pid=12345     (exit 2) — pid file present but owner is dead

curl -s http://127.0.0.1:7700/api/v1/health
# Expected: HTTP 200 with a JSON body. /api/v1/health is the ONLY route
# that doesn't require the bearer token (a bare /health answers 401).
```

If `--status` says `stale`, run `vct-hub --start-if-not-running` — it cleans up the dead lockfile and spawns a fresh detached instance (idempotent; safe to run any time).

### Hub bind posture: loopback vs all interfaces (`VCT_HUB_BIND_ALL`, module widen)

The hub binds `127.0.0.1` (loopback-only) by default, so a leaked `hub.token` cannot be used from another machine on your LAN. Two things widen the bind to `0.0.0.0` (all interfaces):

1. **A hub-consuming module is installed** (v0.2.75+, automatic). Global container modules — the RL reranker is the canonical one — read their data from the hub via `host.containers.internal`, which **never** resolves to the host's own `127.0.0.1` on **any** OS: on Linux (native podman/docker) it maps to a bridge-gateway or host LAN IP; on macOS and Windows the container runtime runs inside a VM whose view of "the host" is the VM boundary. A loopback-only hub is therefore unreachable from containers everywhere, and `0.0.0.0` is the only runtime-agnostic bind that works on all three OSes. The widen state is derived from the launcher DB's global module install rows: it is set by installing such a module, dropped when the last one is uninstalled, not set by a module whose install failed or that is disabled (v0.2.113), and re-evaluated on **every** hub start (install.py post-step, the SessionStart hook, the launcher GUI, and the CLI all just start the same binary). No flag file to manage.
2. **You set `VCT_HUB_BIND_ALL=1`** (or `true`) — the manual opt-in.

An explicit `VCT_HUB_BIND_ALL` setting wins in **both** directions: `VCT_HUB_BIND_ALL=0` (or any non-truthy value) forces loopback even while a module is installed — the hub logs a loud warning because that module's container cannot reach it.

**Security posture while widened**: every `/api/v1/*` route stays gated by the 256-bit `hub.token` bearer (module routes by the per-module ephemeral token). A LAN peer that reaches the port without the token gets 401. The widen is logged loudly at hub start, and the bind narrows back automatically on the first hub start after the last hub-consuming module is uninstalled.

**Check what the running hub is actually bound to**: the hub writes its bind IP to `<vct_root_dir>/hub.bind` at startup (`127.0.0.1` or `0.0.0.0`). If the file is absent, the hub predates v0.2.75 and is loopback-bound unless you set the env var.

**"My module's container can't read from the hub"** — the module-start log prints a `container→hub reachability` line; a failure names the cause (also recorded as a `module_hub_reachability_failed` audit row). The usual fix is a hub restart so the widened bind takes effect (the module install/start path does this automatically; do it manually after e.g. unsetting a stray `VCT_HUB_BIND_ALL=0`):

```bash
# POSIX shells                          # PowerShell
unset VCT_HUB_BIND_ALL                  # Remove-Item Env:VCT_HUB_BIND_ALL
vct-hub --stop                          # vct-hub --stop
vct-hub --start-if-not-running          # vct-hub --start-if-not-running
```

### Service ports bind loopback; the local model server needs its key (v0.2.111)

Since v0.2.111 every port VCO's compose publishes — Weaviate (`8081` and gRPC `50052`), the local model server (`11435`)
and code-embed (`11440`) — binds **`127.0.0.1`**: the services answer this machine only, never the LAN (Weaviate runs
with anonymous access). Containers on VCO's compose network still reach each other by service name (code-embed →
`vco_local_models:11434`), whatever the bind. An existing install picks this up at its next `python install.py
--update`: the update re-creates each VCO-managed service from the current compose file (`--force-recreate`).

**Opting in to every interface.** One launcher preference decides it: `app_state` key `network.bind_host`, `127.0.0.1`
(default) or `0.0.0.0`. Install writes it into `infrastructure/.env` as `VCT_BIND_HOST` (do not edit that line — it is
rewritten from the preference) and the next update re-creates the services with it. Widen only when something off this
machine, or a container that reaches a service through `host.containers.internal` on Linux (a third-party module
whose manifest uses `{weaviate_port}` / `{local_models_url}`), must reach the port.

**The local model server's API key.** `llama-server` (the container, and the native server on Windows/macOS) runs with
`--api-key-file`: every route except `/health` answers `401 Invalid API Key` without `Authorization: Bearer <key>`.
The key is generated once per machine by install, in `<vct_root>/keys/local-models.key` (owner-only: `0600` in a `0700`
folder; an owner-only ACL on Windows). Every VCO client reads it from there; compose mounts the FILE read-only into the
`local_models` and `code_embed` containers (`infrastructure/.env` holds its path as `VCT_LOCAL_MODELS_KEY_FILE`,
never the key). To see the path: `python -m vco_lib.local_model_server.api_key path`.

* **"the local model server key … is missing — run python install.py --update"** — the key file was deleted or never
  created. Run the update; it creates a new key and re-creates the services that read it.
* **"… is not a key VCO wrote (empty or malformed)"** — the file exists but is broken. VCO never replaces it on its
  own: delete it, then run `python install.py --update`.
* **compose stops with "the local model server key path is not set - run python install.py --update"** —
  `infrastructure/.env` predates v0.2.111 (or was written without a key). Run the update.
* **A curl by hand answers 401** — use the authenticated process-substitution header file under "A model is missing
  or does not load" above. It reads the owner-only key file without putting the key in argv or printing it.
* **Native server (Windows/macOS) and a firewall prompt** — the native server binds `0.0.0.0` there, because a
  container in the engine's VM reaches the host only through a non-loopback address; it is key-gated, so only
  `/health` answers without the key.

**Another device cannot reach Weaviate, the local model server or code-embed** — they bind `127.0.0.1` by default. In the launcher switch on **Preferences → Services → "Allow other devices on my network to reach VCO's services"**, then run `python install.py --update` (or the launcher's update). Weaviate has no password: only do this on a network you trust. Switching it off again has the same delay: the services stay reachable from other devices until that update has re-created them.

### `vct-hub` won't start

State files live under `<vct_root_dir>` (defaults to `~/.vct/`; override with `VCT_STATE_DIR`):

| File | Purpose | Expected mode (Unix) |
|---|---|---|
| `hub.pid` | Lockfile; first line is the running PID | `0o600` |
| `hub.port` | Bound TCP port (default 7700) | `0o644` |
| `hub.token` | Global bearer token for `/api/v1/*` routes; regenerated on every startup | `0o600` |
| `hub.token.<project_id>` | Per-project bearer for `/projects/{id}/env` + `/config` (v0.2.76); minted at startup per registered project, rotated each start, removed for deleted projects | `0o600` |

**Lockfile won't release after a hard kill**:

```bash
cat ~/.vct/hub.pid          # see which PID it thinks owns the lock
ps -p $(cat ~/.vct/hub.pid) # verify the owner is actually alive
rm ~/.vct/hub.pid           # only if the PID is dead — vct-hub does this for you on next --start-if-not-running
vct-hub --start-if-not-running
```

The implementation (see `lockfile.rs`) reclaims a stale lockfile automatically when the recorded PID is no longer alive — manual `rm` is the workaround only if the file is corrupt (zero-byte, unparseable content).

**Port 7700 already in use**: the lockfile lookup succeeded but `TcpListener::bind` fails. Find the conflict and either stop it or move the hub:

```bash
# Linux / macOS
sudo lsof -i :7700
# Windows
netstat -ano | findstr :7700

# Move the hub to a different port (writes <vct_root_dir>/hub.port):
VCT_HUB_PORT=7701 vct-hub --start-if-not-running
```

Resolver clients (`vco_lib/project_config.py`, the bash/PowerShell helpers under `templates/scripts/vct_project_config.*`) auto-discover via `$VCT_HUB_PORT` → `<vct_root_dir>/hub.port` → `7700` default, so a moved port is picked up without further config.

**Token file permissions wrong**: vct-hub creates `hub.token` with mode `0o600` on Unix in a single open call (no chmod-after-create TOCTOU). If you see `Permission denied` reading it from a script, you likely launched the hub as a different user (e.g. root via sudo) than the script's caller. Fix: stop the hub, delete the file, restart as the right user — `vct-hub --stop && rm ~/.vct/hub.token && vct-hub --start-if-not-running`.

### Resolver returns 401 Unauthorized

Symptom: a script or wrapper calling `http://127.0.0.1:7700/api/v1/...` gets `401 Unauthorized` with `{"error":{"code":"unauthorized",...}}`.

Every `/api/v1/*` route (except `/api/v1/health`) requires `Authorization: Bearer <token>` where the token lives in `<vct_root_dir>/hub.token`. The token is **regenerated on every hub startup** — so any client that cached an old token will 401 after a `vct-hub --stop` + restart.

- **Python clients** (`vco_lib.project_config`): auto-recover. The internal `_get_with_401_retry` wrapper catches a single 401, invalidates the 5-second discovery cache, re-reads `hub.token` + `hub.port` from disk, and re-issues the request. Subsequent 401s after the retry are surfaced as `HubUnreachable`. You don't need to do anything in calling code.
- **In-tree wrappers** (the `vct-cli` launcher CLI, the `vct_secrets_resolve.{sh,ps1}` helpers): read the token per-call automatically — no extra config — but they don't auto-retry. If they 401, re-source / re-invoke them.
- **Custom bash / PowerShell scripts**: re-read `<vct_root_dir>/hub.token` per call (or per failure-and-retry). Don't cache the token across hub restarts. See `templates/scripts/vct_project_config.sh` and `templates/scripts/vct_project_config.ps1` for reference implementations of the discover-and-call pattern.
- **`hub.token` missing**: the hub hasn't started, or `VCT_STATE_DIR` differs between the hub and your client. `vct-hub --status` first; if `not-running`, start it with `vct-hub --start-if-not-running`.

### Per-project resolver tokens + the 403 on `/env` / `/config` (v0.2.76)

The two per-project routes — `GET /api/v1/projects/{id}/env` and `GET /api/v1/projects/{id}/config` — accept a **project-scoped** bearer (`hub.token.<project_id>`) in addition to the global `hub.token`. The hub mints one scoped token per registered project at startup (mode `0o600` on Unix; default same-user ACL on Windows), rotates them each start, and removes the file for a deleted project. The bundled resolvers already prefer the scoped token — they read `hub.token.<id>` first and fall back to `hub.token` when it is absent (a project added while the hub runs, or a pre-v0.2.76 hub). `VCT_HUB_TOKEN` (env) overrides both.

- **`403 forbidden` with `"a token minted for project A cannot read project B"`**: you presented one project's scoped token on a DIFFERENT project's route. A scoped token never crosses the project boundary — use the token for the project in the URL (`hub.token.<that-id>`). The global `hub.token` is never accepted on these two routes (removed in v0.2.97).

  ```bash
  # POSIX: read a scoped token for the exact project in the URL
  cat ~/.vct/hub.token.<project_id>
  ```
  ```powershell
  # PowerShell
  Get-Content "$env:VCT_STATE_DIR\hub.token.<project_id>" -Raw
  ```

- **`403 forbidden` naming the global `hub.token`**: the hub refuses the coarse global token on `/env` + `/config` — **unconditionally since v0.2.97 removed the `VCT_HUB_LEGACY_GLOBAL_ENV` opt-in** (it existed from v0.2.77 to v0.2.96 as an escape hatch; a hub started with it still set logs one removal notice at startup). Present the per-project token instead (the bundled resolvers do this automatically; the hub also lazy-mints a scoped token for a project added mid-session).

### Boot autostart not firing

`vct-hub --register-boot` installs a per-user autostart unit. Default-OFF in v0.2.21 — users opt in via the launcher Preferences tab (or by running the CLI directly).

| OS | Mechanism | Location | Status check |
|---|---|---|---|
| Linux | systemd user unit | `$XDG_CONFIG_HOME/systemd/user/vct-hub.service` | `systemctl --user status vct-hub.service` |
| macOS | launchd LaunchAgent | `~/Library/LaunchAgents/com.vibecodedtools.vct-hub.plist` | `launchctl list \| grep vct-hub` |
| Windows | Scheduled Task `VCT-Hub` | (Task Scheduler library) | `Get-ScheduledTask -TaskName "VCT-Hub"` (PowerShell) or `schtasks /Query /TN "VCT-Hub" /V /FO LIST` |

```bash
vct-hub --register-boot     # idempotent; safe to re-run
vct-hub --boot-status       # 0=enabled, 1=disabled, 2=not-installed, 3=inspection error
vct-hub --unregister-boot   # removes the unit; idempotent
```

**Linux**: requires `systemctl` on PATH. On non-systemd distros (some musl-based, some container images) registration fails with `ToolNotFound`. Workaround: schedule via your init system manually with the binary path printed by `which vct-hub`.

**macOS — Gatekeeper rejects the boot agent**: `vct-hub` ships **UNSIGNED in v0.2.21** (code-signing + notarization is on the post-0.2.x backlog). launchd will load the plist, but Gatekeeper rejects the binary, leaving the agent in a permanent restart loop. The fix is the same as for any unsigned binary downloaded from the internet:

```bash
xattr -d com.apple.quarantine "$(which vct-hub)"
# or
xattr -dr com.apple.quarantine launcher/dist/macos-arm64/vct-hub
```

Then re-run `vct-hub --register-boot`. The `--register-boot` path emits a stderr warning when it detects an unsigned binary (`warn_if_unsigned`) — it does not refuse to register, because you may have signed it locally.

**Windows — Scheduled Task created but never fires**: check the task's last-run state:

```powershell
Get-ScheduledTask -TaskName "VCT-Hub" | Get-ScheduledTaskInfo
```

If `LastTaskResult` is non-zero, the boot shim (`vct-hub-boot.cmd` next to the binary) couldn't locate `vct-hub.exe`. Common cause: you moved the launcher install tree after registration. Re-register from the new location: `vct-hub --unregister-boot && vct-hub --register-boot`.

### Cutover sentinel stuck after a failed install

When `install.py` upgrades a v0.2.20 install to v0.2.21, it writes a sentinel at `<vct_root_dir>/v0.2.21-cutover.flag` **before** starting `vct-hub`. The v0.2.21 launcher reads this sentinel on startup and **skips** spawning its embedded `services::watcher` — the assumption is that `vct-hub` will take over supervision. `install.py` deletes the sentinel after `vct-hub` responds to `/api/v1/health`.

If `install.py` is killed mid-cutover (Ctrl-C, OOM, power loss), the sentinel persists and the v0.2.21 launcher refuses to start its services watcher indefinitely — symptom: Weaviate/the model server not auto-restarting when they crash.

**Auto-recovery (launcher startup)**: when the sentinel is older than **60 seconds AND** `vct-hub` is already reachable, the launcher deletes the sentinel itself and starts the embedded watcher (see `launcher/src-tauri/src/lib.rs` around the `cutover_sentinel_present` check). So in most cases, restarting the launcher fixes it.

**Manual recovery** (if auto-delete doesn't kick in — sentinel is fresh, or `vct-hub` is also down):

```bash
ls -la ~/.vct/v0.2.21-cutover.flag       # confirm presence
rm ~/.vct/v0.2.21-cutover.flag
vct-hub --start-if-not-running           # bring the hub back up
# Now restart the launcher GUI — the embedded watcher will spawn.
```

### Contributor: `cargo build --release --bin vct-hub` fails

Symptom: `error: no bin target named vct-hub in default-run packages` when building from the launcher workspace root.

The workspace root (`launcher/src-tauri/`) defines the `vct-launcher` binary; `vct-hub` is a workspace **member** at `launcher/src-tauri/vct-hub/`. Add `-p vct-hub` to select the right package:

```bash
cd launcher/src-tauri
cargo build --release -p vct-hub --bin vct-hub
```

Fixed in `scripts/build-bundled-launcher.sh` at commit `fe345a0` — pull/rebase if you're on an older clone.

## Embedding service / OpenAI key validation failures

Since v0.2.18 (`refactor(EmbeddingService) + OpenAI integration`, see `CHANGELOG.md`), the orchestrator can route text embeddings through either the local model server (llama.cpp, default; Ollama before v0.2.111) or OpenAI (paid). The provider abstraction lives under `vco_lib/embedding_providers/`.

**"OpenAI key validation failed"** in the launcher Settings tab: validation hits `GET https://api.openai.com/v1/models/text-embedding-3-small` — a **free** endpoint per OpenAI's docs (no token billing for `GET /v1/models/<model>`). The probe accepts HTTP 200 (key works) and HTTP 429 (rate-limited but key is valid). Anything else — 401, 403, 404, network error — means the key really is bad.

- **401 / 403**: check the key prefix (`sk-…`) and project scope. Project-scoped keys (`sk-proj-…`) need the `text-embedding-3-small` model enabled in the project's model permissions.
- **404 on the model**: your account hasn't been granted access to `text-embedding-3-small`. Pick a different model in the launcher's Embeddings panel (e.g. `text-embedding-3-large`).
- **No billing involved in validation**: the call is `GET /v1/models/<model>`, not an embedding call. If your bank flags activity at activation time it's the launcher's separate seed embed-call against your first project — that one is billable (~1 cent).

The free local path (`qwen3-embedding:0.6b`) is unaffected; switch back in the Embeddings panel if you want to disable the OpenAI route entirely.

## Code-embedding service runs an image older than its source (`code_embed_image_stale`)

`code_embed` is the only VCO service that ships as a container image **built
from the orchestrator checkout** rather than pulled from a registry. Both
`docker compose up` and `podman-compose up` build an image only when it is
**missing** — a changed build context is not a rebuild trigger, and
`--force-recreate` replaces the *container* from the *same* image. So before
v0.2.92 a source fix could stay live in git and absent from the running
service through every update. Measured on a maintainer machine: image built
2026-05-16, container force-recreated 2026-07-12, service still answering
over-window input with a silently truncated leading window at HTTP 200.

**How to check.** The service publishes the digest of the source files it is
actually running:

```bash
curl -s http://127.0.0.1:11440/health | python -m json.tool   # look for source_sha
python -m vco_lib.code_embed_image --json                      # compare with the checkout
```

Exit code: `0` current, `1` stale, `2` unknown (service down, or this tree has
no service source — normal for a per-project install). A `/health` with **no**
`source_sha` field at all is a pre-v0.2.92 image.

**How to fix.** `python install.py --update` from the orchestrator root now
adds `--build` to its compose invocation whenever the image is not provably
current, and names `code_embed` so the rebuilt image reaches the running
container. If your compose is too old to accept `--build` on `up` (the
installer says so and falls back), rebuild explicitly:

```bash
cd <orchestrator-root>/infrastructure
docker compose --profile gpu up -d --build --force-recreate code_embed
```

**Order matters — and since v0.2.96 it is enforced, not just advised.** The
freshness verdict is taken inside the code-graph re-sync driver itself, so
every path through it passes the check: the install trigger, the deferral
auto-retry, and a manual `--run-resync`. A stale verdict records the deferral
(rebuild first, then re-run) instead of embedding, rather than re-walking
every entity through the truncating service and reporting success. A verdict
that cannot be established positively never gates. A persistently stale image
also no longer quietly burns the auto-retry budget: the dispatcher blocks
before it counts an attempt, so the retry fires on the first pass after your
rebuild instead of having been retired three passes earlier.

**Vectors already written through such an image do not fix themselves, and
before v0.2.96 the printed remedy wrongly implied they would.** They carry
*correct* content hashes, so every skip gate passes over them forever — a
plain re-sync after the rebuild re-embeds nothing, because as far as the
hashes are concerned nothing changed. From v0.2.96 an update that finds BOTH
completion evidence (rows stored at the current embed revision) AND evidence
of the truncating image (a live probe, an observation recorded at rebuild
time, or a surviving `code_embed_image_stale` ledger entry) queues a one-time
re-embed; the next re-sync under a current image demotes exactly those rows,
re-embeds them, and records that project as healed. The record is per project,
so a machine running several heals each of them once. **An install with no
such evidence is unchanged and re-embeds nothing.**

The unconditional manual escape is still the analyzer's `--force-recreate`,
which DROPS the five code-graph collections and rebuilds them from scratch
(see [`INSTALL_ARCHITECTURE_v2.md`](INSTALL_ARCHITECTURE_v2.md)) — reach for
it only when the evidence-gated path does not apply to your install.

CPU-tier installs are unaffected: they route code embeddings through the local model server
and do not run this container at all.

## Shared KG looks empty after upgrading from <v0.2.12

The bundled shared collection is named `VibeCodedOrchestrator_KnowledgeGraph`; some older installs have data under the previous name `VibeCodedTools_KnowledgeGraph`. Fresh installs land on the current name; an older install with data under the previous name will find `hybrid_search` querying the current (empty) one.

Two paths:

1. **Designate the legacy class as canonical (recommended)**: launcher → Identity tab → "Manage shared KG collection" picker. It scans Weaviate for orchestrator-shaped classes and lets you point `SHARED_KG_COLLECTION` at the old one without renaming the underlying Weaviate class.
2. **Override the env directly**: edit `.claude/settings.json` `env` and set `SHARED_KG_COLLECTION=VibeCodedTools_KnowledgeGraph`. Restart Claude Code so MCP subprocesses see the new value.

See `docs/CONFIGURATION.md` → "Shared KG collection" for the full migration matrix.

## A stale KG binding is healed, asked about, or diagnosed — never guessed

On every install/update, the evidence heal (`kg_binding_heal`) re-points a
primary KG binding at the Weaviate class that demonstrably holds the
project's data — the doctor's file-backed ownership verdict, never a
name-derived guess. It never moves or deletes Weaviate data; a repoint is
recorded as an informational `kg_binding_evidence_repointed` ledger entry.
Three outcomes, by design:

1. **Healed** — exactly one class holds the data, or one class's evidence is
   decisive (its matched-path count exceeds the runner-up's by more than 2x
   AND by more than 10 paths; a sample window that cannot tell two classes
   apart reads as a tie, not a verdict).
2. **Asked** — a near-tie raises `kg_binding_ambiguous_evidence` (an
   action-required ledger entry listing every candidate with its counts and
   how far short of the margin the leader fell). Pick the class in the
   launcher's project KG tab — saving a DIFFERENT collection records your
   pick (`config_json` `manual_override`) and the next update drops the
   entry — or use the printed SQL stanza (no launcher needed).
3. **Diagnosed only** — below the doctor's evidence bar (fewer than 2 of the
   first 100 sampled `file_path`s under the project folder, or under 80%
   ownership): `vco doctor`'s `kg_binding_evidence_mismatch` names it; repair
   by picking the right class in the launcher.

Never healed, on purpose: a row carrying `manual_override` (a human's
deliberate pick is never overwritten by automation), a target class already
named by another binding row, and any run where Weaviate or `launcher.db`
could not be read — probe failure is not evidence. To merge leftover objects
into the class you kept: `python -m vco_lib.project_init migrate-collections
--help`.

## A project runs its own Weaviate / Ollama next to VCO's (infrastructure declarations)

A project may run its own Weaviate or Ollama for its own runtime while VCO
keeps its development KG on VCO's Weaviate. VCO classifies collections and
containers partly by NAME SHAPE, so a runtime collection called
`Something_KnowledgeGraph` can read as an "unclaimed" leftover
(`kg_unclaimed_populated_classes`), and a stopped runtime container can look
like a service to adopt. Declare what the project owns instead — launcher →
the project's page → **Identity** tab → **Infrastructure this project owns**:

- **External collections** — never reported as unclaimed or fixture-shaped,
  never evidence for a KG binding repoint. `vco doctor` names each skipped
  class and who declared it.
- **Unmanaged containers** — the hub watchdog never inspects, starts or
  re-creates them; compose recovery refuses to touch them; service detection
  never offers them for adoption (and never takes their ports).
- **Local ports** — WebFetch may reach them from that project (the SSRF guard
  reads `VCT_SSRF_EXTRA_LOCAL_PORTS`), and service detection never probes them.

A container or a collection is one object on the machine, so a declaration
protects it everywhere; the WebFetch allowance is per-project. If the
declarations cannot be read (a damaged `launcher.db`), every heal of a VCO
container refuses until they can — an unreadable "do not touch" list is not
an empty one.

## The two compose override files disagree (`compose_override_pair_diverged`)

`infrastructure/compose.override.yaml` (read by podman-compose) and
`infrastructure/docker-compose.override.yml` (read by docker compose v1) are
meant to be one configuration written twice. When they differ — typically one
was fixed by hand and the other was not — the two runtimes start different
stacks. `vco doctor` reports it with a read-only compare command (`diff`, or
`fc` on Windows). VCO overwrites neither file while they differ: decide which
half is right, make the other identical (or delete the stale one), then run
`vco doctor` again — the entry clears itself once they agree. The install-time
rename pass reports the same state under the same id (it covers the legacy
`claude_mcp_servers/` location too); its former `compose_override_filename_conflict`
id is retired, and an old entry of it clears on the next install or update.

## The hub watchdog gave up on a service (`watchdog_gave_up`)

The hub restarts a stopped VCO service with an exponential backoff and stops
after 5 failed heals in a row, rather than thrash the runtime. The ledger entry
names the service, its container, the attempts and the last error. Look at the
container's logs (`docker logs <name>` / `podman logs <name>`), fix the cause
(image, port, memory, compose file), then start it — or run
`python install.py --update`. The entry clears itself as soon as the service is
seen running, whoever starts it. A service you stopped on purpose from the
launcher's Services page is not supervised (the Stop drops the watchdog's pause
marker), and a container a project declared **unmanaged** is never supervised.

## The update badge never lights on v0.2.97/0.2.98 (fixed in v0.2.99)

Two defects shipped in v0.2.97/0.2.98 hid updates from the launcher without any error anywhere:

- the startup code that registers the update badge threw `TypeError: Illegal invocation`
  inside the webview (an invisible frontend error), so the badge, its hourly re-check,
  and the "Open" links on the Preferences page were silently dead;
- the tag-warming fetch (`git fetch --quiet --tags`) exits 1 **silently** whenever a
  local tag differs from upstream's — which the release flow's tag re-point makes common —
  logging only `(no stderr)` and starving other checks behind its retry ladder.

On those builds no launcher surface can be relied on to start an update, so update
**from a terminal** — it needs no GUI. In the install root (the folder holding
`install.py`):

```bash
git fetch --tags --force vco_upstream
git pull --ff-only vco_upstream main
python install.py --update
```

On Windows, quit the launcher and stop the hub first
(`launcher\dist\windows-x64\vct-hub.exe --stop`): Windows cannot replace a running
executable, so the pull would fail on the binaries in `launcher\dist\`. If
`git remote get-url vco_upstream` reports no such remote, add it once:
`git remote add vco_upstream https://github.com/hotak92/vibecoded-orchestrator.git`
(the launcher adds the same remote itself; `origin` is never touched).

Then quit any running launcher and start the one the pull delivered:

| OS | launcher binary (relative to the install root) |
|---|---|
| Linux | `launcher/dist/linux-x64/vct-launcher` |
| macOS (Apple Silicon) | `launcher/dist/macos-arm64/vct-launcher` |
| macOS (Intel) | `launcher/dist/macos-x64/vct-launcher` (not in git: `install.py --update` downloads it) |
| Windows | `launcher\dist\windows-x64\vct-launcher.exe` |

`--tags --force` is needed because release tags are re-pointed after the binaries are
committed, so a plain `git fetch --tags` refuses to move a local tag (the second defect
above). `install.py --update` never pulls: it applies whatever tree is checked out.

**If `git pull --ff-only` refuses** ("Not possible to fast-forward" — the clone has local
commits or uncommitted edits to shipped files), do not force it: follow
[INSTALL_RECOVERY.md → Update from the shell](INSTALL_RECOVERY.md#update-from-the-shell-no-launcher-gui),
which covers keeping local work (merge / rebase) and starting over from a backup branch.
Once you are on a working launcher, its divergence dialog offers the same choices (merge
and rebase; from v0.2.100 also a reset that saves your work first).

## Your uncommitted changes disappeared after an update (`update_local_changes_in_stash`)

An orchestrator update sets the uncommitted changes in the clone aside (`git --autostash`), merges, and puts them back.
When git cannot put them back (another git command holds `.git/index.lock`, or a file was written in between) it keeps
them as a stash entry named `autostash`, prints a line, and reports success. **Nothing is lost.** Up to v0.2.112 the
launcher took that for a clean restore and said nothing.

Since v0.2.113 the update looks for its own entry in the stash, applies exactly that commit with a few retries, and then
file by file, which also works while the index is locked. It removes the entry only after it read every file again and
no other git command is running; otherwise the changes are back and a spare copy stays, with a command that checks and
removes it. A file that
was edited on the same lines meanwhile is left as it is; the update's final message and an `update_local_changes_in_stash`
entry (Preferences → Updates, and `UPDATE_DEFERRED.md`) then name it, together with the command:

```bash
git stash show -p <commit>                                                                # look first
python -m vco_lib.update_autostash restore --folder <orchestrator root> --sha <commit>    # put them back
```

If git could not even list the changes in the stash (another process held it), the update stores them itself. When that
fails too, it keeps the commit under `refs/vco/autostash/`, where git's cleanup cannot remove it, and the message gives
the full commit id; the same `restore` command takes it.

`restore` changes only files where your edit fits, names the others, and can be run again. An entry an **earlier** update
left is reported at launcher start, at the end of an update and by `vco doctor`, never applied: it may be old. When HEAD's
reflog does not tie the entry to a VCO update, the text says that VCO cannot tell whose it is. If you do
not need the changes, dismiss the entry; the stash is not touched.

**Continue update** after you finished the merge in a terminal works the same way: it says what is kept and applies
nothing. It adds a stash entry in one case only: no file holds any of the changes, the stash does not list them, and
they would have gone in without a conflict, so git probably lost them.

## Update Bundle deferrals: `UPDATE_DEFERRED.md`

When you click "Update bundle" in the per-project Settings page (or run `python -m vco_lib.project_init install-bundle --update`), the orchestrator writes `<project>/.claude/context/UPDATE_DEFERRED.md` whenever an update step needs explicit user consent before continuing. The launcher toast surfaces the count ("5 files updated, 2 deferrals"); the file lists each deferral entry with the exact command to clear it.

The two deferral types you'll encounter most often:

**`bundle_user_modified_preserved`** — Update Bundle found one of your project files differing from the orchestrator's prior-shipped hash in `.claude/.vco-manifest.json`, **and could not write the backup it takes before adopting it**. Since v0.2.84 a divergent shipped file is normally *adopted*: your current bytes are copied to `.claude/backups/bundle-adoptions/<timestamp>/` and the new shipped version is written, with a one-time NOTICE rather than a deferral. A file only reaches this entry when that backup write fails — no free space, no write permission on the backup path, or a symlink under it. From v0.2.96 the entry names the failed write and quotes the per-file error instead of describing a "preserve" policy that has not been the behaviour for many releases.

The remedies are ordered, and the order matters: **(1)** fix the backup destination (`df -h`, check the write permission and that no ancestor of `.claude/backups/` is a symlink) and re-run the ordinary update — the files are then adopted with their backups captured and the entry clears itself; **(2)** dismiss the deferral to keep your customizations (`python -m vco_lib.project_init dismiss-deferral --folder <project> --condition-id bundle_user_modified_preserved`); **(3)** `diff -u` each file before deciding; **(4)** last resort, `--force`, which takes the shipped versions **with no backup at all** — on the machine that just proved it cannot take one. Copy the files aside yourself before reaching for (4). `knowledge/**` is never overwritten on any of these paths, `--force` included.

**`schema_migration_required`** — Update Bundle detected drift between the Weaviate target schema and the schema currently on disk for one of your project's collections. Because schema migration is destructive (it can re-embed or recreate collection objects), the bundle path never auto-applies it. The deferral entry shows the explicit consent command: `cd "$VCT_ORCHESTRATOR_ROOT" && .venv/bin/python -m vco_lib.project_init migrate-collections --name '<project>'` (the v0.2.19 fix made this work correctly from project venvs — previously it produced `ModuleNotFoundError`). Run it once you have a Weaviate backup or are comfortable with the migration's destructive scope. Two env knobs tune that run: `VCT_CODEGRAPH_INDEX_TYPE=hfresh` opts the project's five code-graph collections into the vector-preserving index-type migration (default `hnsw` keeps them out of the plan; the CLI `--index-type` flag takes precedence when given), and `VCT_EDGE_TIMEOUT_SECS` (default `3600`; `0` disables the cap) bounds each migration edge subprocess — raise it on I/O-degraded machines rather than letting a long purge be killed mid-run.

**`stale_mcp_json_shadow_quarantined`** — an orphan `<project>/.mcp.json` weaviate-kg block whose env disagrees with the migrated `.claude/settings.json` was moved aside to `.claude/context/.mcp.json.bak-<date>` so it can no longer shadow the real config. If the divergence is deliberate — you point this project's weaviate-kg at a different Weaviate on purpose — set `VCO_SKIP_MCP_JSON_QUARANTINE=1` (truthy: `1`/`true`/`yes`/`on`) in the project env and the quarantine step becomes a no-op. Restoring a backup byte-identically is also detected and left alone (reported as `stale_mcp_json_restore_detected` instead of re-quarantining).

The file lives at `<project>/.claude/context/UPDATE_DEFERRED.md` and is regenerated on each Update Bundle / `install.py --update` run.

### What each entry owes you — the lifecycle classes (v0.2.91)

Every entry carries a `**Disposition**:` line naming what the reader owes it. The four classes are declared once, per condition, in `vco_lib/deferral_conditions.toml`:

| Disposition | Meaning | How it goes away |
|---|---|---|
| `action_required` | A human (or their Claude) has to do something. | Doing it — then the next update's read-only re-probe confirms and clears the entry. |
| `auto_retryable` | A transient failure (a backend was down when a seed ran). Work is still owed, but VCO can do it itself. | The next successful run of the thing that failed. |
| `environmental` | A true, live description of your machine (e.g. two Ollama daemons). Nothing is broken. | Changing the environment — or dismissing it, which holds until that state actually changes. |
| `informational_record` | A record of something VCO already did, or a by-design skip. Nothing is pending. | Automatically, on the next update. |

Earlier releases claimed every entry "disappears automatically when the underlying condition resolves". That was true only for some of them: a handful of conditions had no clear mechanism at all and survived forever even after the user did exactly what the entry asked. If you are on an install from before v0.2.91 and an entry will not go away, the honest answer is that nothing in that version could remove it — update, or dismiss it explicitly:

```bash
python -m vco_lib.project_init dismiss-deferral \
  --folder /path/to/project --condition-id <condition_id>
```

Since v0.2.91 a dismissal has a MEMORY: for conditions that declare one, it holds until the underlying state genuinely changes (the Ollama port pair, the shipped reference templates, the parked upstream sidecars) — rewording the message does not re-fire it.

You never need to delete the file by hand. Entries whose condition is provably over are removed by the read-only re-probe pass that now runs on **every** `install.py --update` and every bundle update — not only under `--apply-deferred`, which is what it required before v0.2.91 and which the launcher's own update path never passed. Since v0.2.95 that update pass runs *after* the hub-restart step (so an entry like `hub_restart_failed_after_abort` — an abort-path hub restart whose health poll failed — clears in the very run that brings the hub back), and `vco doctor` runs the same reconcile at the start of every standalone pass: a row whose condition is provably over (the hub answering `/api/v1/health` on the resolved port) is removed from the ledger, leaving an audit line in `.claude/logs/auto-resolutions.jsonl` naming the probe that decided it. Only positive evidence clears — a hub that is still down keeps its row.

**Reading `vco doctor` when it cannot check something.** A standalone `vco doctor` obtains its install-time facts (the `--bootstrap` prerequisite envelope, the launcher dist-binary mapping) itself, from the install root — you do not need to run anything first. When even that cannot be produced, the affected probe prints `unknown` together with the exact command that would produce the facts (`python install.py --bootstrap --json`). `unknown` means *not answered* — never *fine*, and never *absent*.

## Scripts in `.claude/scripts/` don't run

**Not executable**:

```bash
chmod +x .claude/scripts/*
```

(On Windows, use the `.ps1` variants — they're shipped alongside shell scripts.)

**Venv not found**: the scripts resolve the orchestrator's venv through one ladder (`.claude/scripts/vct_venv_ladder.sh` / `.ps1`): `$VCT_VENV`, then the install root (`VCT_INSTALL_ROOT` / `VCT_ORCHESTRATOR_ROOT`), then the orchestrator clone's own `.venv`. If your venv lives elsewhere, export `VCT_VENV` pointing at the venv's root (or at its interpreter).

## Post-install, Claude doesn't read the knowledge graph

The most common cause: the editor was opened in a different directory than the orchestrator's project root. `KG_BASE_DIR` resolves relative to the working directory of the Claude Code session, so the VS Code workspace root, the CLI's `cwd`, or the folder Claude Desktop has open must match the orchestrator install dir (or the project dir you configured with the orchestrator).

Verify what Claude sees:

```
In Claude Code: run the skill /context
```

It prints the active workspace path, KG collection name, and recent state.

## A hook isn't firing or is misbehaving

`.claude/hooks/*.sh` shell hooks fire on Claude Code lifecycle events (file edits, session start, prompt submit, etc.). If one is hanging, eating tokens, or silently failing:

**Quickest diagnosis — disable everything**:

```bash
VCT_DISABLE_HOOKS=1 claude
```

Every hook respects this and exits 0 cleanly. If the issue goes away, you've narrowed it to a hook. If the issue persists, look elsewhere.

**Per-hook debugging**: the hooks are plain Bash. Run one directly with `bash -x .claude/hooks/<name>.sh` to see line-by-line execution.

**TMPDIR / scratch space failures** (sometimes seen on macOS sandboxed apps): hooks use `${TMPDIR:-${XDG_RUNTIME_DIR:-/tmp}}` for scratch dirs. If your shell or app has a non-writable `TMPDIR`, hooks may fail to write state. Verify with:

```bash
echo "$TMPDIR"
test -w "${TMPDIR:-/tmp}" && echo "writable" || echo "NOT writable"
```

**syntax-check on edit**: if you've edited a hook locally, run `bash -n .claude/hooks/<name>.sh` to syntax-check before saving. CI does this on every PR.

**The session's working directory moved into a subagent's worktree.** After a "worktree KEPT" notice, one `cd` into that worktree can leave the main chat working there: Claude Code then tells the model the new primary working directory and to run all commands from it. That is Claude Code's own working-directory tracking, not a VCO hook. In the main session, a Bash `cd` that succeeds and ends inside the session's working directories carries over to the next command. No VCO hook prints that notice, sets a working directory or writes `CLAUDE_ENV_FILE`; the kept-worktree notice is plain text. It can arrive while the agent is still running (a subagent waiting on its own background work resumes and reports later), and it is sent once per worktree per session, so treat it as "this worktree exists", not as "the agent is done". To review a kept worktree without moving the session, use absolute paths or `git -C <worktree> …`. If the session has already moved, `cd` back to the project root.

## Contributor: `cargo test` flakes on shared-state tests

Since v0.2.21 (Step 23), `launcher/src-tauri/.cargo/config.toml` pins `RUST_TEST_THREADS = "1"` workspace-wide. Background: a subset of tests across `auth`, `lockfile`, `boot`, `hub_status`, `hub_launcher`, `commands::installer::hub_stop_tests`, and `commands::self_update::state_roundtrip` mutate process-wide env vars (`VCT_STATE_DIR`, `HOME`, `VCT_HUB_PORT`). Even with the workspace-wide serialisation `Mutex` in `vct_launcher_core::test_env`, parallel runs can recycle PIDs under load and break "definitely-dead PID" assumptions.

**Cost**: ~2× wall time on `cargo test` (~80 s single-threaded vs ~40 s multi-threaded on a mid-tier laptop).

**Override for local parallel runs** (accepting the flake risk):

```bash
cd launcher/src-tauri
cargo test -- --test-threads=4
```

CI overrides explicitly via the `--test-threads` flag — see `.github/workflows/`. If you see a fresh flake on a test that doesn't touch global state, it's likely a real bug; file an issue.

### Contributor: `db::access::adopt_populated_tests` flaky on parallel runs (known issue PRE-2)

Three tests in `launcher/src-tauri/vct-launcher-core/src/db/access.rs` flake with ~20-30% probability regardless of `--test-threads`:

- `t2_vco_dev_shape_single_populated_candidate_adopted`
- `t3_multiple_populated_candidates_defer`
- `t5_idempotent_after_adoption`

Failure mode: the assertion compares `AdoptionReport { adopted, deferred, no_change }` and the observed report has counts off by one — typically `adopted: 0, no_change: 1` instead of `adopted: 1, no_change: 0`, or `adopted: 1` instead of `deferred: 1`.

**Root cause** (Track E investigation, 2026-06-10): the test fixture's hand-rolled `MockWeaviate` HTTP server does a single non-async `read()` on each accepted TCP stream. On heavily loaded systems the kernel can return BEFORE the full HTTP request body has arrived, the GraphQL class-name extraction returns empty, the count probe returns 0, and the production code takes a different branch than the test asserts. Full notes in `tests/KNOWN_FAILURES.md` § PRE-2.

**Recommended retry policy**: re-run the failing test up to 3× before treating it as a real regression. The tests pass reliably in isolation (`cargo test -p vct-launcher-core --lib t5_idempotent_after_adoption`) — the race only manifests under suite-level pressure.

**Real fix** is queued for v0.2.54: replace the hand-rolled mock with `httpmock` or wiremock-rs, or migrate the mock listener to async / tokio-aware TcpListener so it co-schedules cooperatively with the test's tokio runtime.

## Code embedding service on Apple Silicon / Intel macOS

The CodeSage-Large-v2 GPU build is shipped through `claude_mcp_servers/code_embedding_service/Dockerfile.cuda` (CUDA 12.6) and `Dockerfile.cuda128` (CUDA 12.8, for the RTX 50 series and newer; `python -m vco_lib.cuda_build` prints which one the GPU needs) and is selected automatically on hosts where the bootstrap envelope reports `gpu.vendor == "nvidia"` AND the NVIDIA Container Toolkit is reachable. The plain `Dockerfile` is the CPU-only image (sentence-transformers on CPU, slow).

Apple Silicon (`gpu.vendor == "metal"`) and Intel macOS do NOT have a Metal-accelerated build of the code-embedding service in v0.2.53. The fallback path is `qwen3-embedding:0.6b` on the local model server (llama.cpp) for code embeddings (CPU). Configure by setting `CODE_EMBED_BACKEND=ollama` in `.claude/settings.json env` (see `docs/CONFIGURATION.md` → "Embedding configuration"). Code-graph search quality is lower than CodeSage on a CUDA host, but the system stays functional. Metal-backed code embeddings are on the v0.2.5x backlog; track via the `code-embed-metal` label on GitHub.

## SELinux: bind-mount layouts need a `:Z` flag

The bootstrap envelope's `package_manager_advice.selinux_volume_flag_needed` is true when the host is Fedora/RHEL/CentOS Stream with SELinux in enforcing mode (probed via `getenforce` then `/sys/fs/selinux/enforce`). On installs that use **named volumes** (the orchestrator's default), this is informational only — Podman / Docker manage the SELinux relabeling automatically. On installs that **swap in bind mounts** for any container (custom infrastructure layout, dev work, mounting a host directory into the Weaviate container), the bind-mount source needs the `:Z` flag added to the volume argument, or SELinux will deny the container's read/write attempts and the container will fail to start.

The install prints the hint when this condition is detected (see `install.py:7192` → `_print_selinux_bind_mount_hint`). The hint is NOT auto-applied — it is the user's call which mount to relabel and which to leave alone. Typical fix for a custom bind mount in `compose.yaml`:

```yaml
volumes:
  - ./mydir:/data:Z       # `:Z` tells Podman/Docker to relabel for private container access
```

Or, for shared access across multiple containers: `:z` (lowercase, shared label).

## RL retrieval reranking looks off — run rl-doctor

If retrieval reranking (the bundled RL reranker) seems to be underperforming, not
learning, or silently falling back to plain cosine order, run the built-in
diagnostic:

```bash
python claude_mcp_servers/scripts/rl_doctor.py     # from the orchestrator root
```

`rl-doctor` (v0.2.73, RL-12) reports RL retrieval health: whether the feature
gate is on for the project, whether telemetry (`rl_events`) is being written,
recent retrieval/citation rates, and the fallback counter (how often a rerank RPC
fell back to cosine). It reads the same state the pipeline writes, so a healthy
report means the loop is wired end-to-end; a fallback-heavy report points at the
reranker container or the license gate. Free-tier installs (no RL license) will
see the gate reported closed — that is expected, retrieval uses plain cosine.

## Remote Control: "Remote Control initialization failed" in a panel pointed at the gateway

**Symptom**: in the VS Code Claude Code panel, `/remote-control` (or the
mobile-app flow) fails with "Remote Control initialization failed" —
including when the session's selected model is a Claude model routed
through the gateway.

**Root cause — the gate is the ENDPOINT, not the auth.** Claude Code
enables Remote Control only in sessions talking directly to
`api.anthropic.com`. Pointing the panel at the VCO model gateway sets
`ANTHROPIC_BASE_URL` to the gateway, so Remote Control is refused there —
*even when you are signed in with claude.ai* (OAuth does not bypass the
endpoint gate; verified against Claude Code 2.1.258; the gate shipped in
v2.1.196). A second, independent gate also applies: API keys,
`claude setup-token`, and `CLAUDE_CODE_OAUTH_TOKEN` all fail with "Remote
Control requires a full-scope login token".

What does NOT work:

- **Any gateway or panel configuration.** The session must reach
  `api.anthropic.com` directly; no proxy setting changes that.
- **A per-workspace `.vscode/settings.json` override** to give one
  workspace a native panel: `claudeCode.environmentVariables` has VS Code
  setting scope `machine`, so the key cannot be set per workspace.
- **Downgrading Claude Code below v2.1.196** to re-enable Remote Control
  through a custom `ANTHROPIC_BASE_URL` — do not do this: auto-update
  reverts the downgrade and a month of fixes goes with it.

What DOES work — the supported coexistence pattern: Remote Control
sessions and gateway sessions are independent processes and run alongside
each other on one machine. Keep the panel on the gateway, and start a
**native-auth Remote Control server** in the background:

```bash
bash .claude/scripts/rc-native.sh start        # POSIX (Linux/macOS)
powershell -NoProfile -ExecutionPolicy Bypass -File .claude/scripts/rc-native.ps1 start   # Windows (5.1)
```

When Claude runs these for you (the `rc-native` skill), it runs them with
the tool's `run_in_background: true`: the scripts hold a 25-second
readiness loop, and the wait guard refuses a script that can wait that long
in the foreground. Typed in your own terminal they run as usual.

The server is detached (survives the terminal closing; not a boot service —
it does not survive a reboot, just start it again), prints the
`https://claude.ai/code?environment=...` join URL, and answers sessions
opened from the Claude mobile app or claude.ai/code on the Anthropic
subscription. It requires a full-scope claude.ai login, and the working
directory must be trusted by the CLI — if `start` reports "Workspace not
trusted", run `claude` in that directory once (interactively) and accept
the trust dialog; VS Code panel usage does not record CLI trust. The
`rc-native` skill (`.claude/skills/rc-native/`) automates the start/status/
stop/logs lifecycle.

## When asking for help

Attach `state/logs/bootstrap-prepass.json` from your install root to any issue or support request. The envelope captures OS / arch / GPU / RAM / tool versions / package-manager advice in a single file (schema at `docs/schemas/install-bootstrap-envelope-v1.json`); maintainers can read the host shape without an unstructured back-and-forth. The file contains no PII — every probe writes only the public-facing data (`pip --version`, `nvidia-smi -L`, etc.). It is regenerated on every `first-install.{sh,command,bat}` invocation.

For a deeper failure, also attach `state/logs/install.jsonl` (the structured per-step install log). `INSTALL_RECOVERY.md` documents its schema for AI-assisted recovery.

## Getting more help

- GitHub Issues: <https://github.com/hotak92/vibecoded-orchestrator/issues>
- Community channel: (TBD — linked from vibecodedtools.com at launch)

### "API Error: 400 messages.N.content.1.server_tool_use.id: String should match pattern '^srvtoolu_…'"

A session that ran on a vendor model through the gateway used the vendor's
built-in tool (Z.ai `analyze_image`, web search); the vendor's ids and tool
names are not Anthropic's, and every later request that carries that history
to Anthropic is rejected. From v0.2.94 the gateway repairs such a history in
flight; for a session you run natively, repair the saved transcript once:

```bash
vco fix-transcript ~/.claude/projects/<project-dir>/<session-id>.jsonl --dry-run
vco fix-transcript ~/.claude/projects/<project-dir>/<session-id>.jsonl   # backup written first
```

Compaction fails with the same error for the same reason and works again
after the repair.
