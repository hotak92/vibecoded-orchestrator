<script lang="ts">
  // v0.2.110 (keychain-lock incident): global banner shown when the OS
  // keychain is LOCKED and secrets cannot be read. Mounted from the root
  // layout's shell-banners stack so it is visible on every page.
  //
  // The **Unlock keychain** button asks the OS to unlock through Secret
  // Service Unlock + Prompt on one D-Bus connection. The password is collected
  // by the OS dialog only — never by this app. After a successful unlock the
  // Rust command re-checks the lock state and the banner clears; the poll also
  // clears it when the user unlocks elsewhere (the desktop's Passwords app, a
  // re-login).
  //
  // This banner is Linux-only: macOS has no read-only lock probe here, so its
  // diagnostics direct the user to Keychain Access instead of an unreachable
  // button. Windows never sees it either: Credential Manager has no lock
  // concept, so `offerUnlock` is always false there (the Rust decision gates
  // both platforms).

  import { onMount, onDestroy } from 'svelte';
  import { keychainLock, refreshKeychainLock, unlockKeychain } from '$lib/stores/keychain-lock';
  import { pollWhileActive } from '$lib/window-activity';

  // Re-probe every 30s while the window is active (the probe is two pure
  // D-Bus reads on the shared session — cheap, and never prompts).
  const POLL_MS = 30_000;
  let stopPolling: (() => void) | null = null;

  onMount(() => {
    void refreshKeychainLock();
    stopPolling = pollWhileActive(() => void refreshKeychainLock(), POLL_MS);
  });

  onDestroy(() => {
    stopPolling?.();
    stopPolling = null;
  });

  const visible = $derived($keychainLock.state === 'locked' && $keychainLock.offerUnlock);
</script>

{#if visible}
  <div class="keychain-lock-banner" role="alert">
    <span class="dot" aria-hidden="true"></span>
    <span class="text">
      Your keychain is locked — secrets cannot be read.
    </span>
    <button
      class="unlock"
      onclick={() => void unlockKeychain()}
      disabled={$keychainLock.unlocking}
    >
      {$keychainLock.unlocking ? 'Waiting for the OS unlock dialog…' : 'Unlock keychain'}
    </button>
    {#if $keychainLock.error}
      <span class="error">
        Unlock did not complete: {$keychainLock.error}. You can also unlock it from your
        desktop's Passwords app (e.g. Seahorse) — this banner clears once the store
        is readable.
      </span>
    {/if}
  </div>
{/if}

<style>
  .keychain-lock-banner {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px;
    padding: 8px 16px;
    background: rgba(255, 159, 64, 0.10);
    border-bottom: 1px solid rgba(255, 159, 64, 0.25);
    color: #ffb066;
    font-size: 12px;
    line-height: 1.4;
  }
  .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #ffb066;
    flex-shrink: 0;
    box-shadow: 0 0 8px rgba(255, 176, 102, 0.6);
  }
  .text {
    flex: 1;
  }
  .unlock {
    flex-shrink: 0;
    padding: 4px 12px;
    border-radius: 6px;
    border: 1px solid rgba(255, 176, 102, 0.5);
    background: rgba(255, 159, 64, 0.18);
    color: #ffd0a8;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
  }
  .unlock:hover:not(:disabled) {
    background: rgba(255, 159, 64, 0.30);
  }
  .unlock:disabled {
    opacity: 0.6;
    cursor: wait;
  }
  .error {
    flex-basis: 100%;
    color: #ff9d9d;
  }
</style>
