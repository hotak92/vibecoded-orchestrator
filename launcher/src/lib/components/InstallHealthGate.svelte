<script lang="ts">
  // SPDX-License-Identifier: AGPL-3.0-or-later
  //
  // InstallHealthGate — blocking modal that fires when the launcher binary
  // is running from inside an orchestrator install root, but the install
  // never actually completed (no .venv/, no state/, no .env with
  // KG_COLLECTION, or no claude_mcp_servers/.venv/).
  //
  // Concern this guards: a user downloads the launcher .exe directly from
  // a GitHub Release asset and skips first-install.{bat,sh,command}. The
  // .exe alone has no Python, no Docker stack, no MCP registration — the
  // app would silently fail. This modal explains the situation in plain
  // words and offers to open the installer.
  //
  // Source of truth for detection: `check_install_health` in
  // src-tauri/src/commands/installer.rs. All probes happen in Rust; when the
  // gate shows is decided by `decideInstallGate` ($lib/install-gate-decision,
  // unit-tested). Developer mode (no install root found by walking up from
  // current_exe()) returns `all_ok: true`, so the modal never fires for
  // `cargo run` / `pnpm tauri dev`.
  //
  // Dismissal ("Not now"): hides the gate for the rest of THIS launcher run.
  // The window-focus re-probe keeps running so a finished install still
  // clears the gate, but it no longer brings a dismissed gate back. Nothing
  // is persisted, so the next launch shows the gate again while the install
  // is still incomplete. Re-check (inside "Learn more") always shows the
  // fresh result and clears the dismissal.

  import { onMount, onDestroy } from 'svelte';
  import { invoke, tauriAvailable } from '$lib/tauri';
  import type { InstallHealth } from '$lib/types/launcher';
  import {
    decideInstallGate,
    installGateSession,
    type GateProbeTrigger,
  } from '$lib/install-gate-decision';

  const README_URL =
    'https://github.com/hotak92/vibecoded-orchestrator/blob/main/README.md#tldr--install--launch';

  let health = $state<InstallHealth | null>(null);
  let visible = $state(false);
  let opening = $state(false);
  // M-P0-8: track an in-flight probe so the Re-check button + focus
  // listener can guard against rapid re-entry.
  let rechecking = $state(false);
  // Install root from the latest check_install_health response; the
  // installer is opened there.
  let installRoot = $state<string | null>(null);
  // M-P1-6: state for the "Run the installer" button. `launchError` is
  // surfaced inline so the user gets immediate feedback if no terminal
  // emulator is available (e.g. headless Linux box).
  let launchingInstaller = $state(false);
  let launchError = $state<string | null>(null);

  async function openReadme() {
    opening = true;
    try {
      const { openUrl } = await import('@tauri-apps/plugin-opener');
      await openUrl(README_URL);
    } catch (err) {
      // Fallback: try a plain window.open. In a Tauri webview this is
      // usually intercepted by the runtime; harmless if it fails.
      try {
        window.open(README_URL, '_blank');
      } catch {}
      console.error('[install-health-gate] openUrl failed:', err);
    } finally {
      opening = false;
    }
  }

  function notNow() {
    installGateSession.dismissed = true;
    visible = false;
  }

  /// M-P0-8: run the backend health probe — at mount, on window focus and
  /// from the Re-check button — and let `decideInstallGate` say whether
  /// the gate shows.
  async function runHealthCheck(trigger: GateProbeTrigger) {
    if (!tauriAvailable()) return;
    if (rechecking) return;
    rechecking = true;
    try {
      const result = await invoke<InstallHealth>('check_install_health');
      health = result;
      installRoot = result.install_root ?? null;
      const decision = decideInstallGate({
        healthy: result.all_ok,
        trigger,
        dismissedThisRun: installGateSession.dismissed,
      });
      installGateSession.dismissed = decision.dismissedThisRun;
      visible = decision.visible;
    } catch (err) {
      // Probe failure is non-fatal: don't gate the app on a backend bug.
      console.error('[install-health-gate] check_install_health failed:', err);
    } finally {
      rechecking = false;
    }
  }

  /// M-P1-6: open a terminal at the install_root with the right
  /// `python install.py` command pre-loaded so the user does NOT have
  /// to copy/paste the path. The Rust side handles OS detection +
  /// terminal selection (Terminal.app on macOS, gnome-terminal /
  /// konsole / xfce4-terminal / xterm fallback chain on Linux,
  /// cmd.exe on Windows).
  async function runInstallerNow() {
    if (!installRoot) {
      launchError = 'Install root not detected — please open a terminal manually.';
      return;
    }
    launchError = null;
    launchingInstaller = true;
    try {
      await invoke('launch_installer_terminal', { installRoot });
    } catch (err) {
      console.error('[install-health-gate] launch_installer_terminal failed:', err);
      launchError =
        typeof err === 'string'
          ? err
          : 'Could not launch a terminal automatically. Open one and run `python3 install.py` from the install root.';
    } finally {
      launchingInstaller = false;
    }
  }

  function handleFocus() {
    // Window-regains-focus signal: the user often comes back from the
    // installer window. Re-probe so a finished install clears the gate
    // without a restart. A gate dismissed with "Not now" stays hidden.
    void runHealthCheck('focus');
  }

  onMount(async () => {
    // Browser-mode dev preview: nothing to gate.
    if (!tauriAvailable()) return;
    await runHealthCheck('mount');
    if (typeof window !== 'undefined') {
      window.addEventListener('focus', handleFocus);
    }
  });

  onDestroy(() => {
    if (typeof window !== 'undefined') {
      window.removeEventListener('focus', handleFocus);
    }
  });
</script>

{#if visible && health}
  <!-- Backdrop: full-viewport, click-through disabled so this is truly
       blocking. The Z-index is intentionally above every other modal so
       the gate cannot be dismissed by stacking. -->
  <div
    class="install-gate-backdrop"
    role="dialog"
    aria-modal="true"
    aria-labelledby="install-gate-title"
    aria-describedby="install-gate-lead"
  >
    <div class="install-gate-card">
      <div class="mascot" aria-hidden="true">
        <img src="/mascot/launcher.webp" alt="" width="104" height="104" />
      </div>
      <h2 id="install-gate-title">VCO isn't fully installed yet</h2>
      <p class="lead" id="install-gate-lead">
        You opened the app before running its installer, so memory, search
        and some tools won't work.
      </p>

      <div class="rec">
        <strong>Recommended:</strong> press "Run the installer". A terminal
        window opens, shows each step and asks before installing anything
        that is missing on your system. It usually takes 5 to 10 minutes.
        When it finishes, come back here: this message closes by itself.
      </div>

      <details class="more">
        <summary>Learn more</summary>
        <p>
          The app on its own doesn't include Python, the local database
          (Weaviate, which keeps the memory and search data) or the
          connection with Claude Code (the MCP servers). The installer adds
          them. If you prefer to run it yourself, open a terminal in the
          folder below and run the installer for your system:
        </p>
        <ul class="cmds">
          <li><code>first-install.bat</code> <span class="dim">(Windows)</span></li>
          <li><code>./first-install.sh</code> <span class="dim">(Linux)</span></li>
          <li><code>./first-install.command</code> <span class="dim">(macOS)</span></li>
        </ul>
        <p class="sub">What is missing</p>
        <ul class="diag">
          <li>Python venv (<code>.venv/</code>): {health.has_venv ? 'OK' : 'missing'}</li>
          <li>State directory (<code>state/</code>): {health.has_state_dir ? 'OK' : 'missing'}</li>
          <li>
            <code>.env</code> with <code>KG_COLLECTION</code>: {health.has_env_with_kg ? 'OK' : 'missing'}
          </li>
          <li>
            MCP servers (<code>claude_mcp_servers/.venv</code>): {health.mcp_servers_ok ? 'OK' : 'missing'}
          </li>
          {#if health.install_root}
            <li class="dim">Install folder: <code>{health.install_root}</code></li>
          {/if}
        </ul>
        <div class="more-actions">
          <button
            class="secondary small"
            onclick={() => void runHealthCheck('recheck')}
            disabled={rechecking}
            data-testid="install-gate-recheck"
          >
            {rechecking ? 'Re-checking…' : 'Re-check'}
          </button>
          <button class="secondary small" onclick={openReadme} disabled={opening}>
            {opening ? 'Opening…' : 'Install instructions (README on GitHub)'}
          </button>
        </div>
      </details>

      {#if launchError}
        <p class="error" role="alert" data-testid="install-gate-launch-error">
          {launchError}
        </p>
      {/if}

      <div class="actions">
        <button
          class="primary"
          onclick={runInstallerNow}
          disabled={launchingInstaller || !installRoot}
          data-testid="install-gate-run-installer"
        >
          {launchingInstaller ? 'Opening the installer…' : 'Run the installer'}
        </button>
        <button class="secondary" onclick={notNow} data-testid="install-gate-not-now">
          Not now
        </button>
      </div>
    </div>
  </div>
{/if}

<style>
  .install-gate-backdrop {
    position: fixed;
    inset: 0;
    /* Above every other modal in the layout (OnboardingWizard, etc).
       z-index ladder in this app tops out around 1000; we deliberately
       outrank it so the gate cannot be obscured. */
    z-index: 9999;
    background: rgba(0, 0, 0, 0.72);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
    overflow-y: auto;
  }

  .install-gate-card {
    width: 100%;
    max-width: 560px;
    max-height: calc(100vh - 48px);
    overflow-y: auto;
    background: var(--color-bg3, #0d1735);
    border: 1px solid var(--color-border, rgba(255, 255, 255, 0.08));
    border-radius: 18px;
    padding: 26px;
    color: var(--color-text, #f1f5f9);
    text-align: center;
    box-shadow: 0 30px 80px rgba(0, 0, 0, 0.6);
  }

  .mascot {
    width: 120px;
    height: 120px;
    margin: 0 auto 10px;
    border-radius: 50%;
    display: grid;
    place-items: center;
    background: radial-gradient(circle, rgba(var(--color-teal-rgb, 0, 191, 166), 0.22), rgba(var(--color-purple-rgb, 123, 95, 255), 0.12) 70%, transparent);
  }
  /* The picture has its own square backdrop: clip it to the circle. */
  .mascot img {
    width: 104px;
    height: 104px;
    border-radius: 50%;
    object-fit: cover;
  }

  h2 {
    margin: 0 0 8px;
    font-size: 20px;
    font-weight: 700;
  }

  .lead {
    margin: 0 0 14px;
    font-size: 14px;
    line-height: 1.55;
    color: var(--color-mid, #94a3b8);
  }

  .rec {
    text-align: left;
    background: rgba(var(--color-teal-rgb, 0, 191, 166), 0.1);
    border: 1px solid rgba(var(--color-teal-rgb, 0, 191, 166), 0.4);
    border-radius: 10px;
    padding: 12px 14px;
    font-size: 13.5px;
    line-height: 1.55;
  }

  .more {
    margin: 12px 0 0;
    text-align: left;
    font-size: 13px;
    color: var(--color-mid, #94a3b8);
  }
  .more summary {
    cursor: pointer;
    color: #8db4ff;
    text-align: center;
  }
  .more summary:focus-visible {
    outline: 2px solid rgba(141, 180, 255, 0.7);
    outline-offset: 2px;
    border-radius: 4px;
  }
  .more p {
    margin: 8px 0;
    line-height: 1.55;
  }
  .more .sub {
    margin-top: 12px;
    font-weight: 600;
    color: var(--color-text, #f1f5f9);
  }
  ul.cmds,
  ul.diag {
    margin: 6px 0 0 8px;
    padding-left: 16px;
  }
  ul.cmds li,
  ul.diag li {
    margin: 3px 0;
  }
  .more-actions {
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
    margin-top: 12px;
  }

  code {
    background: rgba(255, 255, 255, 0.06);
    padding: 2px 6px;
    border-radius: 4px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12.5px;
    word-break: break-all;
  }

  .dim {
    color: var(--color-mid, #94a3b8);
    font-size: 12px;
  }

  .actions {
    display: flex;
    gap: 8px;
    margin-top: 16px;
  }
  .actions button {
    flex: 1;
  }

  .error {
    margin: 12px 0 0;
    padding: 8px 12px;
    text-align: left;
    background: rgba(var(--color-pink-rgb, 255, 79, 160), 0.08);
    border: 1px solid rgba(var(--color-pink-rgb, 255, 79, 160), 0.32);
    border-radius: 6px;
    color: var(--color-pink, #ff4fa0);
    font-size: 13px;
  }

  button {
    border: none;
    min-height: 44px;
    padding: 11px 16px;
    border-radius: 9px;
    font-size: 13px;
    font-weight: 700;
    cursor: pointer;
    font-family: inherit;
  }
  button.small {
    min-height: 36px;
    padding: 7px 12px;
    font-weight: 600;
  }

  button:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }
  button:focus-visible {
    outline: 2px solid rgba(var(--color-teal-rgb, 0, 191, 166), 0.8);
    outline-offset: 2px;
  }

  button.primary {
    background: var(--color-teal, #00bfa6);
    color: #04201c;
  }

  button.primary:hover:not(:disabled) {
    background: var(--color-teal-hover, #00d4b8);
  }

  button.secondary {
    background: rgba(255, 255, 255, 0.05);
    border: 1px solid var(--color-border, rgba(255, 255, 255, 0.08));
    color: var(--color-text, #f1f5f9);
  }

  button.secondary:hover:not(:disabled) {
    background: rgba(255, 255, 255, 0.09);
  }
</style>
