<script lang="ts">
  // SPDX-License-Identifier: AGPL-3.0-or-later
  //
  // Preferences → General → Updates. Shows the installed version and
  // whether an update is pending, and runs the SAME store actions as the
  // top-bar badge and Update options (`updater.manualCheck()`,
  // `updater.perform(badgeCopyFor(...).action)`); no update logic lives here.
  // Applying an update asks first, with Update options' own wording,
  // because it restarts the launcher. Everything else about updates stays
  // one click away in Preferences → Update options.

  import { goto } from '$app/navigation';
  import { orchestrator, renderCheck } from '$lib/stores/orchestrator';
  import { updater, badgeCopyFor } from '$lib/stores/updater';
  import { updateControlState } from '$lib/update-control';
  import { updatesRowView } from './updates-row';  import LearnMore from '$lib/components/LearnMore.svelte';

  const orch = $derived($orchestrator);
  const upd = $derived($updater);
  const us = $derived(orch.updateStatus);
  const copy = $derived(badgeCopyFor(upd.kind, us, orch.version));
  const slot = $derived(
    updateControlState({
      installed: orch.status === 'installed' || orch.status === 'updating',
      hasStatus: us !== null,
      remoteCheck: us ? renderCheck(us.remote_check) : null,
      lastCheckFailed: orch.lastCheckFailed,
      available: upd.available,
      dismissed: upd.dismissed,
      kind: upd.kind,
      remoteCheckFailed: upd.remoteCheckFailed,
    }),
  );
  const view = $derived(
    updatesRowView({
      installedVersion: us?.installed_version || orch.version || null,
      slot,
      hasAction: copy.action !== null,
      pendingTitle: copy.title,
      remoteCheckFailed: upd.remoteCheckFailed,
    }),
  );
  const busy = $derived(upd.updating || upd.checking);
  // The plain label for the common case; the badge's own label for the
  // other pending kinds (restart, finish, resolve conflict).
  const updateLabel = $derived(upd.kind === 'remote_ahead' ? 'Update now' : copy.buttonLabel || 'Update now');

  let confirming = $state(false);

  function requestUpdate() {
    if (!copy.action) return;
    // Same rule as the Updates page: an update run is confirmed; a restart
    // or a conflict reopen is not an update run and needs no second click.
    if (copy.action.type === 'run') confirming = true;
    else void updater.perform(copy.action);
  }

  async function confirmUpdate() {
    confirming = false;
    await updater.perform(copy.action);
  }
</script>

<div class="ur">
  <div class="ur-row">
    <div class="ur-text">
      <strong>Updates</strong>
      <span class="ur-status" data-testid="prefs-updates-status">{view.status}</span>
    </div>
    <div class="ur-actions">
      {#if view.action === 'update'}
        <button class="ur-btn ur-primary" disabled={busy || confirming} onclick={requestUpdate}>
          {upd.updating ? 'Updating…' : updateLabel}
        </button>
      {:else if view.action === 'check'}
        <button class="ur-btn" disabled={busy} onclick={() => void updater.manualCheck()}>
          {upd.checking ? 'Checking…' : 'Check now'}
        </button>
      {/if}
      <button class="ur-btn" onclick={() => goto('/preferences?section=update-options', { replaceState: true, noScroll: true })}>All update options</button>
    </div>
  </div>

  {#if confirming}
    <div class="ur-confirm" role="group" aria-labelledby="ur-confirm-title">
      <p id="ur-confirm-title"><strong>{copy.buttonLabel || 'Update'}?</strong></p>
      <p>
        This runs the orchestrator update (<code>install.py --update</code> and the
        launcher binary refresh) and restarts the launcher. Any unsaved work in the
        launcher window will be lost. Your <code>.claude/CONTEXT_STATE.md</code>, logs and
        runtime state are protected and will not be touched.
      </p>
      <div class="ur-actions">
        <button class="ur-btn" onclick={() => (confirming = false)}>Cancel</button>
        <button class="ur-btn ur-primary" onclick={confirmUpdate}>Continue</button>
      </div>
    </div>
  {/if}

  <LearnMore>
    <p>
      VCO checks for new versions by itself; installing one is always your choice.
      An update brings the orchestrator (its source, its install and this launcher)
      to the newest version from the upstream repository. Your own files, such as
      <code>CONTEXT_STATE.md</code>, logs and runtime state, are never overwritten.
    </p>
    <p>
      Updating VCO does not update the VCO files inside each project: the Projects
      page tells you which projects are behind and updates them.
      "All update options" has the version details, automatic checks and the
      paths an update never touches.
    </p>
  </LearnMore>
</div>

<style>
  .ur-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    flex-wrap: wrap;
  }
  .ur-text {
    display: flex;
    flex-direction: column;
    gap: 3px;
    min-width: 0;
  }
  .ur-text strong {
    font-size: 13.5px;
    color: var(--color-text, #f1f5f9);
    font-weight: 600;
  }
  .ur-status {
    font-size: 12.5px;
    color: var(--color-mid, #94a3b8);
  }
  .ur-actions {
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
  }
  .ur-btn {
    min-height: 36px;
    padding: 7px 14px;
    border-radius: 9px;
    border: 1px solid var(--color-border, rgba(255, 255, 255, 0.08));
    background: rgba(255, 255, 255, 0.05);
    color: var(--color-text, #f1f5f9);
    font: inherit;
    font-size: 12.5px;
    font-weight: 600;
    cursor: pointer;
    white-space: nowrap;
  }
  .ur-btn:hover:not(:disabled) {
    background: rgba(255, 255, 255, 0.09);
  }
  .ur-btn:focus-visible {
    outline: 2px solid rgba(0, 191, 166, 0.8);
    outline-offset: 2px;
  }
  .ur-btn:disabled {
    opacity: 0.6;
    cursor: progress;
  }
  .ur-primary {
    border: 0;
    background: var(--color-teal, #00bfa6);
    color: #04201c;
    font-weight: 800;
  }
  .ur-primary:hover:not(:disabled) {
    background: var(--color-teal-hover, #00d4b8);
  }
  .ur-confirm {
    margin-top: 12px;
    padding: 12px 14px;
    border-radius: 10px;
    border: 1px solid rgba(0, 191, 166, 0.4);
    background: rgba(0, 191, 166, 0.08);
    font-size: 12.5px;
    line-height: 1.55;
  }
  .ur-confirm p {
    margin: 0 0 8px;
  }
  code {
    background: rgba(255, 255, 255, 0.06);
    padding: 1px 4px;
    border-radius: 3px;
  }
</style>
