# macOS install — best-effort

This doc covers the macOS install walkthrough, first-launch user experience, auto-start setup, troubleshooting, and uninstall. It is the canonical reference linked from the README, release notes, and the `release.yml` workflow header comment.

## TL;DR

- **Apple Silicon (M1/M2/M3/M4) is the supported Mac. Intel Macs are best effort** (since v0.2.113) — see "Intel Macs" below.
- Binaries are **ad-hoc codesigned** (`codesign --force --deep --sign -`) but NOT signed with an Apple Developer ID. Gatekeeper warns on first launch; you bypass it once and the binary runs normally afterwards.
- Full Developer ID + notarization is **deferred** to a follow-up patch once Apple credentials are provisioned. Until then, you'll see the "can't be verified by Apple" dialog the first time.
- The dist binary lives at [`launcher/dist/macos-arm64/vct-launcher`](../launcher/dist/macos-arm64/). `launcher/dist/experimental_macOS/` is retained as a legacy fallback in the binary-discovery search order on Apple Silicon (`start-launcher.command` and `scripts/post-install-launcher.sh` check it after `macos-arm64/`). An Intel Mac uses `launcher/dist/macos-x64/` only; that folder is not in git.

## Install walkthrough

The supported path is:

```bash
git clone https://github.com/hotak92/vibecoded-orchestrator.git
cd vibecoded-orchestrator
# Double-click first-install.command in Finder, OR run from Terminal:
bash first-install.command
```

Or download `vibecoded-orchestrator-<version>-macos-arm64.zip` from the GitHub Release, extract it and run `first-install.command` from the extracted folder: the zip is the same tree as a clone (minus `tests/` and `.github/`), with the binaries already in `launcher/dist/macos-arm64/`. Strip the quarantine flag from the extracted folder first (`xattr -dr com.apple.quarantine <folder>`, see below); if Finder will not run the `.command`, `bash first-install.command` from Terminal does the same.

`first-install.command` is the macOS shim (~130 LoC; see [`first-install.command:1-131`](../first-install.command)). It runs three steps in order, all forwarding your argv verbatim to `install.py`:

1. **Python detect** — Apple Silicon Homebrew cascade first (`/opt/homebrew/opt/python@3.13/bin/python3.13`, `/opt/homebrew/opt/python@3.12/bin/python3.12`, `/opt/homebrew/opt/python@3.11/bin/python3.11`, then `/opt/homebrew/bin/python3.{13,12,11}`), then PATH (`python3.13`, `python3.12`, `python3.11`, `python3`, `python`). Each candidate is version-probed (`sys.version_info >= (3, 11)`); the first match wins. Intel Homebrew under `/usr/local/bin/` is reached via PATH probes. If no usable Python is found and Homebrew is installed, the shim prompts to run `brew install python@3.13` and re-probes.

2. **Bootstrap prepass** — `install.py --bootstrap --json` writes a system-detection envelope to `state/logs/bootstrap-prepass.json`. Read-only; no network, no prompts. Optional — a failure does not stop the install — but not silent: its error goes to `state/logs/bootstrap-prepass.stderr` and the shim prints the exit code and the end of that error. The envelope's `system.podman.machine_running` field is the cue for the next step.

3. **Full install** — `install.py <forwarded args>` runs the canonical 10-step flow (Python check → system detection → optional companions → venv → dependencies → containers → local models → Weaviate collections + KG seed → MCP server registration in `~/.claude.json` → Claude CLI check).

On `install.py` exit 0 and unless `--no-auto-launch` was passed, the shim then runs `scripts/post-install-launcher.sh`, which probes for a launcher binary, offers download / build / skip, strips `com.apple.quarantine` from any downloaded binary, and detaches the GUI process. The shim keeps the Terminal window open if `install.py` exits non-zero so you can read the error.

### Podman prereq

`podman` itself is auto-installed via `brew install podman` only if Homebrew is present; the daemon (Podman Machine) is NOT auto-initialized — initializing carries platform-specific assumptions about disk space and CPU/memory allocation that should be an explicit user choice. Initialize before re-running the installer (on an Intel Mac Homebrew has no Podman: see "Intel Macs" below):

```bash
brew install podman podman-compose   # if not already on PATH
podman machine init      # one-time
podman machine start
```

`podman-compose` is the compose provider install step 5 starts the services with (`podman compose` alone only delegates to one and fails with "looking up compose provider failed"). Without a provider the installer stops right after detecting podman, naming `brew install podman-compose`; the bootstrap prepass lists it as the blocking `compose_provider` prereq.

The bootstrap prepass detects `podman.machine_running == false` and surfaces this in the envelope's `missing_prereqs` array; `install.py` writes an `UPDATE_DEFERRED.md` entry with the exact commands if it reaches the container step before the machine is up.

### Hook exec bits

`install.py` explicitly `os.chmod(0o755)`s every hook script it materializes into `.claude/hooks/`, so hooks never go silently dead due to a missing POSIX exec bit. If a hook seems inert (registered in `.claude/settings.json` but never fires), re-run `python install.py --update` from the install root — the chmod pass reactivates any non-executable hook script.

## Supported targets

| Target | Status | Why |
|---|---|---|
| `aarch64-apple-darwin` (Apple Silicon) | **Shipped** | GitHub-hosted `macos-latest` runner produces this natively. |
| `x86_64-apple-darwin` (Intel) | **Best effort** (since v0.2.113) | Built on GitHub's `macos-15-intel` runner in a job of its own; a release whose Intel build failed ships without that zip. See "Intel Macs" below. |

## First launch (Gatekeeper bypass)

VCT was not signed with an Apple Developer ID; the build is ad-hoc signed for structural integrity but has no trust anchor in Apple's PKI. On first launch Gatekeeper will show one of two dialogs depending on your macOS version:

- macOS 14 (Sonoma) and earlier: **"vct-launcher cannot be opened because Apple cannot check it for malicious software."**
- macOS 15 (Sequoia) and later: **"vct-launcher Not Opened" / "Apple could not verify ..."**

Both dialogs are routine for ad-hoc-signed binaries. Before you allow it, make sure the zip came from this
repository's Releases page and that its checksum matches (see "Check the download" below).

### Method 1 — System Settings → Privacy & Security (every macOS version; the only GUI route on macOS 15+)

Since macOS 15 (Sequoia), right-click → Open no longer offers a bypass: the dialog only has **Done** and
**Move to Trash**. Use System Settings instead:

1. Double-click the file you want to run (the first time, `first-install.command`; later possibly
   `start-launcher.command` or `vct-launcher`). macOS refuses it: click **Done** — not "Move to Trash".
2. Open the Apple menu → **System Settings** → **Privacy & Security**, scroll down to **Security**: the line
   "\"first-install.command\" was blocked to protect your Mac" has an **Open Anyway** button. It stays there for about an
   hour after step 1.
3. Click **Open Anyway**, then **Open Anyway** again in the confirmation dialog, and authenticate with your password or
   Touch ID (an administrator account is required).
4. macOS records the approval; later launches of that same file run without the warning. Each other downloaded file
   may need the same steps the first time.

On a Mac managed by an organization the button can be disabled by policy — ask your IT department.

### Method 2 — `xattr` (terminal, scriptable)

If you've downloaded the binary outside Finder (curl, wget, scp) it may or may not carry the `com.apple.quarantine` extended attribute. Strip it explicitly:

```bash
xattr -d com.apple.quarantine /path/to/vct-launcher
xattr -d com.apple.quarantine /path/to/vct-hub
```

This is idempotent (an `xattr: ... No such xattr` error means the quarantine flag wasn't set — safe to ignore).

### Method 3 — Right-click → Open (macOS 14 Sonoma and earlier only)

1. In Finder, **right-click** (or Control-click) the file → **Open**.
2. The dialog now offers an explicit **Open** button. Click it; later launches skip the warning.

On macOS 15 and later this route no longer works — use Method 1.

### Check the download

In Terminal type `shasum -a 256 ` (with the trailing space), drag the `.zip` into the window and press Return. The
result must equal the content of the `.zip.sha256` file published next to the zip on the same Releases page.

## Auto-start (vct-hub LaunchAgent)

`vct-hub` is the detached background service that resolves per-project configuration for Claude Code hooks and MCP servers. On Linux it runs as a systemd-user unit; on Windows it's a Scheduled Task; on macOS it's a per-user LaunchAgent.

### Preferred install — launcher-driven (recommended)

```bash
vct-hub --register-boot
```

This renders the canonical plist template baked into the binary and writes it to `~/Library/LaunchAgents/com.vibecodedtools.vct-hub.plist`, then enables-and-starts the agent via `launchctl bootstrap` + `launchctl kickstart`. Re-running is idempotent.

Verify status:

```bash
vct-hub --boot-status
# Exit 0 = enabled, 1 = disabled, 2 = not installed, 3 = inspection error.

launchctl list | grep vct
# Should show: PID  status  com.vibecodedtools.vct-hub
```

To unregister:

```bash
vct-hub --unregister-boot
```

### Fallback install — manual (no launcher available)

If you can't run `vct-hub --register-boot` (no launcher binary, permissions issue, custom layout, etc.), use the template at `templates/scripts/launchctl-plist.template`. Substitute the two placeholders:

| Placeholder | Replace with |
|---|---|
| `__VCT_HUB_BIN__` | Absolute path to `vct-hub` (e.g. `/usr/local/bin/vct-hub` or `$HOME/.vct/bin/vct-hub`) |
| `__VCT_STATE_DIR__` | Absolute path to your VCT state directory (default `$HOME/.vct`) |

Then:

```bash
# Substitute placeholders (example with sed; adjust paths to your install).
VCT_HUB_BIN="$HOME/.vct/bin/vct-hub"
VCT_STATE_DIR="$HOME/.vct"
sed -e "s|__VCT_HUB_BIN__|$VCT_HUB_BIN|g" \
    -e "s|__VCT_STATE_DIR__|$VCT_STATE_DIR|g" \
    templates/scripts/launchctl-plist.template \
  > ~/Library/LaunchAgents/com.vibecodedtools.vct-hub.plist

# Load + start.
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.vibecodedtools.vct-hub.plist
launchctl kickstart -k gui/$(id -u)/com.vibecodedtools.vct-hub

# Verify.
launchctl print gui/$(id -u)/com.vibecodedtools.vct-hub | head -20
```

The plist's `KeepAlive { SuccessfulExit = false }` means launchd restarts the hub on abnormal exit but NOT on a clean `vct-hub --stop`, so you can shut down the hub without launchd respawning it.

## Troubleshooting

### "vct-launcher won't open" / Gatekeeper dialog keeps appearing

1. Confirm the binary is ad-hoc signed: `codesign --verify --verbose=2 /path/to/vct-launcher`. Exit 0 = signature parses. If this fails, your download is corrupted — re-download from the GitHub Release sidebar.
2. Strip the quarantine attribute explicitly: `xattr -d com.apple.quarantine /path/to/vct-launcher`. The "approve once" UI flow doesn't always persist on older macOS versions; this is the reliable path.
3. If you've already approved it once but it still warns, check **System Settings → Privacy & Security** for a residual block entry and clear it.

### "Hub doesn't auto-start at login"

1. `vct-hub --boot-status` — confirms whether the LaunchAgent is registered. Exit 2 = "not installed" (run `--register-boot`); exit 1 = "disabled" (the plist is there but `launchctl` won't run it; usually means a manual `launchctl bootout` happened); exit 3 = inspection error (check stderr).
2. `launchctl list | grep vct` — confirms whether the agent is loaded into your user's launchd session. Empty result = agent file present but not loaded; re-run `vct-hub --register-boot`.
3. Check the LaunchAgent's stderr log: `tail -50 $HOME/.vct/logs/vct-hub.launchd.err`. The path comes from `__VCT_STATE_DIR__` in the plist — substituted at registration time.
4. Verify the plist's `__VCT_HUB_BIN__` path still resolves. If you moved the binary after registering, the plist's embedded path is stale. Re-register (`--unregister-boot` then `--register-boot`).

### "Container runtime not found"

LaunchAgents do NOT inherit your shell's `PATH`. The plist sets a baseline of `/usr/local/bin:/opt/homebrew/bin:/opt/podman/bin:/usr/bin:/bin:/usr/sbin:/sbin`. If your `podman` or `docker` lives elsewhere (e.g. you installed Podman via a custom prefix), edit the plist's `EnvironmentVariables → PATH` and `launchctl bootout` / `bootstrap` the agent to reload it.

If neither Podman nor Docker Desktop is installed, install one:

- Podman (recommended, open-source): `brew install podman podman-compose && podman machine init && podman machine start` (Apple Silicon; for an Intel Mac see "Intel Macs" below)
- Docker Desktop: download from <https://www.docker.com/products/docker-desktop/>.

### "GPU passthrough doesn't work"

Apple Silicon Macs cannot pass the Metal GPU through to containers. The orchestrator's compose files detect this and degrade to CPU-only — same as the Linux fallback when CDI is absent. Workloads that need GPU (local-model embeddings, the optional code-embed service) will run on CPU at degraded speed. This is a platform limitation, not a VCT bug.

### "The `vct-hub` LaunchAgent crashes in a loop"

The plist's `ThrottleInterval = 10` cap means launchd won't restart faster than once per 10s. If the agent is crashlooping:

1. `tail -100 $HOME/.vct/logs/vct-hub.launchd.err` — read the crash message.
2. Common causes: port 7700 already in use (another `vct-hub` left running from a previous session), `~/.vct/launcher.db` corrupted (rename it; `vct-hub` will recreate on next start), state-dir permissions wrong.
3. To stop the loop while debugging: `launchctl bootout gui/$(id -u)/com.vibecodedtools.vct-hub`. To resume: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.vibecodedtools.vct-hub.plist`.

## Uninstall

```bash
# 1. Unregister the LaunchAgent (preferred).
vct-hub --unregister-boot
# OR manually:
launchctl bootout gui/$(id -u)/com.vibecodedtools.vct-hub
rm ~/Library/LaunchAgents/com.vibecodedtools.vct-hub.plist

# 2. Remove the binaries (paths depend on where you put them).
rm -f /usr/local/bin/vct-launcher /usr/local/bin/vct-hub /usr/local/bin/vco
rm -f "$HOME/.vct/bin/vct-launcher" "$HOME/.vct/bin/vct-hub" "$HOME/.vct/bin/vco"

# 3. Remove the state directory (KG/code-graph embeddings, launcher.db, logs).
#    WARNING: this drops all per-project KG state. Skip if you might reinstall.
rm -rf "$HOME/.vct"

# 4. (Optional) Remove the per-user Claude Code config registrations.
#    Use the launcher's "Uninstall" flow before purging this if possible —
#    it knows which MCP entries to remove without breaking other tools.
#    Manual edit if needed: ~/.claude.json (mcpServers section).
```

## Intel Macs

Best effort: CI builds the Intel launcher and installs from its zip on a real Intel Mac, but a failure there does not hold
back a release, and an Intel problem may stay open longer than one on a supported platform.

**The launcher.** When the release has `vibecoded-orchestrator-<version>-macos-x64.zip`, use it like the Apple Silicon zip,
or install from a git clone: the installer downloads the Intel launcher, hub and updater from that zip (checked against its
`.sha256`) into `launcher/dist/macos-x64/`, and every update does the same. A clone also carries the Apple Silicon binaries;
VCO never starts those on an Intel Mac. If a release has no Intel zip, the installer builds the launcher from source, and an
update keeps the launcher you have and says so. To build it yourself:

```bash
# Needs the Rust toolchain (https://rustup.rs) and Node.js 20+ (npm).
bash scripts/build-bundled-launcher.sh
# Lands in launcher/dist/macos-x64/. If macOS blocks it: System Settings → Privacy & Security (Method 1 above).
```

**Python.** Any Python 3.11+ works. The last PyTorch with a macOS x86_64 wheel is
[2.2.2](https://pypi.org/project/torch/2.2.2/#files), for Python up to 3.12, so on 3.13 and newer `torch` and
`sentence-transformers` are not installed. Nothing VCO runs outside its containers uses them. Code search uses a model
served by the local model server, picked for the machine's CPU and RAM.

**Podman.** Podman 6 does not run on Intel Macs: its
[release notes](https://github.com/podman-container-tools/podman/blob/main/RELEASE_NOTES.md) say for 6.0.0 "Support for
running on Intel Macs has been removed." The [5.8.x releases](https://github.com/podman-container-tools/podman/releases) still carry
`podman-installer-macos-amd64.pkg`: install the newest 5.8.x one, then run `podman machine init` and
`podman machine start`. The Podman maintainers describe Intel Macs on 5.x as best effort too. `brew install podman` cannot
work: the [Homebrew formula](https://formulae.brew.sh/formula/podman) requires Apple Silicon, and `podman-compose` from
Homebrew depends on it. Install `podman-compose` with Python instead:

```bash
python3 -m venv ~/.podman-compose && ~/.podman-compose/bin/pip install podman-compose
mkdir -p ~/.local/bin && ln -sf ~/.podman-compose/bin/podman-compose ~/.local/bin/podman-compose
```

Not tested on an Intel Mac by CI: the containers themselves (`podman machine` with the VCO services).

## Related references

- Canonical plist template (rendered by `vct-hub --register-boot`): `launcher/src-tauri/vct-hub/templates/com.vibecodedtools.vct-hub.plist.template`
- Linux systemd-user equivalent: `launcher/src-tauri/vct-hub/templates/vct-hub.service.template`
- Windows Scheduled Task equivalent: `launcher/src-tauri/vct-hub/templates/vct-hub-task.xml.template`
- Manual-fallback macOS template (this doc's `templates/scripts/launchctl-plist.template` companion)
- Release workflow header (codesign rationale): `.github/workflows/release.yml` (top comment block, lines ~38-48)
- Boot module source (`vct-hub::boot::macos`): `launcher/src-tauri/vct-hub/src/boot.rs`
