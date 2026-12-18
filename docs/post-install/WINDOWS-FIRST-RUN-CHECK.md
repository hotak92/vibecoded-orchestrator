# Windows First-Run Check — native-Windows (no WSL2) specifics

> **Audience**: anyone installing on Windows without WSL2. WSL2 users
> follow the Linux paths in the other recovery docs and most of this
> page doesn't apply to them.

The orchestrator supports native Windows. Some moving parts diverge
from the `*.sh` shipped to Linux/macOS — this page collects the gotchas
that bite first-run users.

---

## PowerShell version expectations

The shipped `.ps1` hooks and scripts target **PowerShell 5.1** (the one
that ships with every Windows install since Win10) AND **PowerShell 7+**.
Two practical implications:

1. **`.ps1` files MUST be saved as UTF-8 with BOM** (or US-ASCII).
   PowerShell 5.1's default encoding is UTF-16-LE; if your editor
   accidentally re-saved a hook in UTF-8 *without* BOM, PS 5.1 will
   misparse non-ASCII characters in the file. Symptom: hooks fire but
   silently corrupt their output.
2. **Execution policy**: `Get-ExecutionPolicy -List` should show at
   least `RemoteSigned` or `Bypass` for `CurrentUser`. Default
   `Restricted` blocks every `.ps1` hook. Fix:
   ```powershell
   Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
   ```

---

## `.bat` vs `.sh` for first-install

The Windows first-install path is `first-install.bat` (NOT
`first-install.sh`). It internally calls PowerShell for the actual
work — the `.bat` exists because double-clicking it from File Explorer
works in cmd.exe, where `.ps1` would prompt for "what to open with".

Common cmd.exe parse traps the `.bat` works around but you may hit
directly:

- Paths with spaces: always quote (`"C:\Program Files\foo\..."`).
- `%` in literal strings: escape as `%%` inside `.bat`, single `%` in
  PowerShell.
- Long paths (>260 chars): enable `LongPathsEnabled` in registry OR
  install to a short path like `C:\vco\`.

---

## Hook parity: every `.sh` has a `.ps1` sibling

The shipped `.claude/hooks/` directory contains both `.sh` and `.ps1`
versions of every hook. On Windows without WSL2, only the `.ps1`
versions fire. To verify the parity is intact after a bundle update:

```powershell
Get-ChildItem .claude\hooks\*.sh | ForEach-Object {
    $ps = $_.FullName -replace '\.sh$', '.ps1'
    if (-not (Test-Path $ps)) { "MISSING: $ps" }
}
```

If this prints any "MISSING" lines, re-run the bundle update from the
install root:

```cmd
python install.py --update
```

(Or from PowerShell: `python install.py --update`.) The bundle's
manifest-driven install will recreate any missing siblings.

---

## Boot service (Scheduled Task)

On Linux this is a systemd-user unit; on macOS a LaunchAgent; on
Windows a Scheduled Task named **`ClaudeMcpContainers`**.

**Inspect**:

```cmd
schtasks /Query /TN ClaudeMcpContainers /V /FO LIST
```

Look for `Status: Ready` (not `Disabled`) and a `Next Run Time`
populated.

**Common failures**:

- Task absent → install never ran the boot-registration step. Re-run
  `python install.py --update` (creates the task idempotently — skipped
  only when `VCT_DISABLE_BOOT_SERVICE=1` or `--no-containers` is set).
- Task present but `Last Result: 0x80070002` → the script path it
  references is wrong (typically because the install root moved).
  Re-run `python install.py --update` to repair.

---

## Uninstall path

Double-click `uninstall.bat` in the install root (v0.2.54 Track G — the
Windows sibling of `uninstall.sh`), or run the Python entry point
directly:

```cmd
uninstall.bat --dry-run     REM print the plan first
python install.py --uninstall
```

> ⚠️ **Data-loss warning — read before running.** Container-volume
> removal (your Weaviate KG vectors + code embeddings; local model files live in
> `~/.vct/local-models`, and the Windows native runtime in
> `~/.vct/local-models-runtime`)
> is the DEFAULT in the uninstall plan. You must pass **`--keep-data`**
> to preserve the volumes. If you want to keep your KG vectors, back up
> the Weaviate volume (`vco_weaviate_data`) BEFORE uninstalling, or run
> with `--keep-data`.

What it does, step by step:

- Stops the orchestrator-owned containers (`compose down` — this step
  alone preserves volumes).
- **Volume removal (default unless `--keep-data`)**: the uninstaller
  prints the exact destructive commands
  (`<runtime> compose down --volumes`, or per-volume `volume rm`) for
  you to run — it deliberately does not invoke `volume rm` itself
  (defense-in-depth audit rule). Treat the printed commands as the
  intended cleanup: running them deletes your KG data.
- Stops the model gateway, vct-hub and the VCO launcher, then removes the
  WHOLE VCO state folder (`%USERPROFILE%\.vct`): `launcher.db`, logs,
  caches, `license.key` and the RL training data (`retrieval_rl_data\`).
  It is skipped while any of those processes is still running. A state
  folder that is a junction (or a `VCT_STATE_DIR` not named `.vct`) is not
  removed whole: only VCO's own files in it go, the rest stays.
- Removes orchestrator MCP registrations from `~/.claude.json` (your
  other MCP servers are preserved).
- Removes boot autostart entries (closed in v0.2.54 Track G — this used
  to be a known gap): the `ClaudeMcpContainers` Scheduled Task registered
  at install time is deleted via `schtasks /Delete`, and the opt-in
  vct-hub boot task (`VCT-Hub`) is removed via `vct-hub
  --unregister-boot`. If you uninstalled with an older orchestrator and
  the task lingers, remove it manually:
  `schtasks /Delete /TN ClaudeMcpContainers /F`
- Never touches `~/.vct-secrets/` or your source code.

Flags that change confirmation behavior — be explicit about these:

- **`--yes`** **skips every confirmation prompt** — all steps proceed as
  `[auto-yes]` with no chance to back out. A piped / non-interactive stdin
  (or `--quiet`) auto-approves the other steps too, but never the process
  stops or the state-folder removal: those two need an explicit `--yes`. Combine `--yes` WITHOUT `--keep-data` only if you
  have already backed up or deliberately want the data gone.
- **`--dry-run`** prints the full plan and exits without removing
  anything. Run this first if unsure.
- **`--keep-data`** skips the volume-removal step entirely — it keeps the
  container volumes ONLY. The state folder (RL training data,
  `license.key`) is still removed unless you decline that step.

To finish the cleanup manually after uninstall (only if you're sure —
this deletes your KG vectors; the `rmdir` is needed only if the state
folder step was skipped or declined):

```cmd
rmdir /s /q "%USERPROFILE%\.vct"
podman volume rm vco_weaviate_data    REM destroys KG vectors — back up first
```

---

## Quick links

- 6-item audit: [`POST-INSTALL-HEALTH-AUDIT.md`](./POST-INSTALL-HEALTH-AUDIT.md)
- Container troubleshooting: [`CONTAINER-RECOVERY.md`](./CONTAINER-RECOVERY.md)
- Update / lockfile / sentinel issues: [`UPDATE-RECOVERY.md`](./UPDATE-RECOVERY.md)
- Diagnostic flow with Claude: [`CLAUDE-DIAGNOSTIC-PROMPT.md`](./CLAUDE-DIAGNOSTIC-PROMPT.md)
- Configuration env vars: `docs/CONFIGURATION.md`
