<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "Check Update" (details drawer of the orchestrator). Moved here from the
  // retired RightSidebar with its behaviour unchanged.
  //
  // v0.2.83 (WP-A2 / D6, A-RC5): this button used to be a pure setTimeout
  // fake that ALWAYS rendered "Checking… → Up to date" with no backend call.
  // It delegates to `updater.manualCheck()`, the ONE real update-check entry
  // point (shared with the UpdateBadge amber "Retry now" button), and renders
  // the ACTUAL outcome. "Up to date" is reachable only when the backend
  // reports no pending update AND a successful remote check.

  import { get } from 'svelte/store';
  import { onDestroy } from 'svelte';
  import { updater } from '$lib/stores/updater';

  let updateStatus = $state<string | null>(null);
  // When a manual check fails, the concise error goes in the button's
  // `title` so the user can hover for detail without opening the badge.
  let updateCheckError = $state<string | null>(null);
  // Guards the 4s auto-clear timer so back-to-back clicks don't leak timers.
  let updateCheckClearTimer: ReturnType<typeof setTimeout> | null = null;

  async function handleCheckUpdate() {
    // Clear any pending auto-clear from a previous click so the label from
    // THIS check isn't wiped early.
    if (updateCheckClearTimer !== null) {
      clearTimeout(updateCheckClearTimer);
      updateCheckClearTimer = null;
    }
    updateCheckError = null;
    updateStatus = 'Checking…';
    const outcome = await updater.manualCheck();
    switch (outcome) {
      case 'available':
        updateStatus = 'Update available — see badge';
        break;
      case 'up_to_date':
        updateStatus = 'Up to date';
        break;
      case 'check_failed':
        updateStatus = 'Check failed';
        // Surface the concise remote-check error (if any) via the title attr.
        updateCheckError = get(updater).remoteCheckError;
        break;
    }
    updateCheckClearTimer = setTimeout(() => {
      updateStatus = null;
      updateCheckError = null;
      updateCheckClearTimer = null;
    }, 4000);
  }

  onDestroy(() => {
    if (updateCheckClearTimer !== null) clearTimeout(updateCheckClearTimer);
  });
</script>

<button
  type="button"
  class="check-btn"
  onclick={handleCheckUpdate}
  disabled={updateStatus === 'Checking…'}
  title={updateCheckError ?? undefined}
  aria-live="polite"
>
  {updateStatus ?? 'Check Update'}
</button>

<style>
  .check-btn {
    width: 100%;
    min-height: 40px;
    padding: 10px 14px;
    border-radius: 9px;
    background: rgba(255, 255, 255, 0.05);
    color: var(--color-text);
    border: 1px solid var(--color-border);
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 800;
    cursor: pointer;
  }

  .check-btn:hover:not(:disabled) {
    background: rgba(255, 255, 255, 0.09);
    border-color: rgba(255, 255, 255, 0.2);
  }

  .check-btn:disabled {
    cursor: progress;
    opacity: 0.7;
  }

  .check-btn:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 2px;
  }
</style>
