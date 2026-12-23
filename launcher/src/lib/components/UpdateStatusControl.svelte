<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // The top bar's update slot, always present for an installed orchestrator.
  // `UpdateBadge` stays the trigger for every pending-update and
  // couldn't-check state (its decision modals live in `+layout.svelte`); this
  // component only fills the slot when the badge has nothing to show. Which
  // of the two renders is decided by `$lib/update-control`, from the same
  // predicates the badge itself uses.

  import { goto } from '$app/navigation';
  import { orchestrator, renderCheck } from '$lib/stores/orchestrator';
  import { updater } from '$lib/stores/updater';
  import { updateControlState } from '$lib/update-control';
  import UpdateBadge from './UpdateBadge.svelte';

  const orchState = $derived($orchestrator);
  const upd = $derived($updater);

  const slot = $derived(
    updateControlState({
      installed: orchState.status === 'installed' || orchState.status === 'updating',
      hasStatus: orchState.updateStatus !== null,
      remoteCheck: orchState.updateStatus ? renderCheck(orchState.updateStatus.remote_check) : null,
      lastCheckFailed: orchState.lastCheckFailed,
      available: upd.available,
      dismissed: upd.dismissed,
      kind: upd.kind,
      remoteCheckFailed: upd.remoteCheckFailed,
    }),
  );

  async function checkNow() {
    // The ONE real check entry point (same as the badge's "Retry now"); the
    // stores re-render this slot with whatever the check found.
    await updater.manualCheck();
  }
</script>

<UpdateBadge />

{#if slot === 'up_to_date'}
  <button
    type="button"
    class="update-quiet"
    onclick={checkNow}
    disabled={upd.checking}
    title="The last check found no update. Click to check again."
    aria-label={upd.checking ? 'Checking…' : 'Up to date'}
  >
    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <polyline points="20 6 9 17 4 12" />
    </svg>
    {#if upd.checking}Checking…{:else}<span class="label-long">Up to date</span>{/if}
  </button>
{:else if slot === 'postponed'}
  <button
    type="button"
    class="update-quiet update-postponed"
    onclick={() => goto('/preferences?section=update-options')}
    title="An update is available and you chose Later. Open Preferences → Updates to install it."
  >
    <span class="label-long">Update postponed</span><span class="label-short">Postponed</span>
  </button>
{:else if slot === 'check'}
  <button
    type="button"
    class="update-quiet"
    onclick={checkNow}
    disabled={upd.checking}
    title="Not checked yet, or the result is not known. Click to check for updates now."
  >
    {#if upd.checking}Checking…{:else}<span class="label-long">Check for updates</span><span class="label-short">Updates</span>{/if}
  </button>
{/if}

<style>
  /* Narrow windows (review S4): shorter labels; "Up to date" keeps its tick
     and its tooltip. Same breakpoint as the MenuBar's short labels. */
  .label-short {
    display: none;
  }
  @media (max-width: 1180px) {
    .label-long {
      display: none;
    }
    .label-short {
      display: inline;
    }
  }
  .update-quiet {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    height: 32px;
    padding: 0 10px;
    font: inherit;
    font-size: 11.5px;
    font-weight: 600;
    white-space: nowrap;
    color: var(--color-mid);
    background: none;
    border: 1px solid var(--color-border);
    border-radius: 8px;
    cursor: pointer;
    transition: color 0.15s ease, border-color 0.15s ease;
  }
  .update-quiet:hover:not(:disabled) {
    color: var(--color-text);
    border-color: rgba(255, 255, 255, 0.2);
  }
  .update-quiet:focus-visible {
    outline: 2px solid rgba(0, 191, 166, 0.7);
    outline-offset: 1px;
  }
  .update-quiet:disabled {
    cursor: progress;
    opacity: 0.7;
  }
  .update-postponed {
    border-color: rgba(0, 191, 166, 0.3);
  }
</style>
