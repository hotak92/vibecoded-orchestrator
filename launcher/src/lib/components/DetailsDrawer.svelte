<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // A details panel that slides in from the right edge of its page, only
  // while `open` (Home: after a click on a card's "Details"). It replaced
  // the always-visible right column (RightSidebar).
  //
  // Not modal: the cards stay usable behind it. Keyboard behaviour:
  //   - opening (or switching to another tool) moves focus to the X button;
  //   - Escape or X closes it;
  //   - on close, focus returns to the control that opened it (the card's
  //     Details button), when that control is still on the page.
  // The host must be `position: relative` (the panel is absolutely placed).

  import { tick, untrack, type Snippet } from 'svelte';
  import { fly } from 'svelte/transition';
  import { cubicOut } from 'svelte/easing';

  interface Props {
    open: boolean;
    /** Accessible name of the panel ("Details: VCT Launcher"). */
    label: string;
    /** Changes when the panel switches to another tool while open. */
    contentKey?: string | null;
    /** Escape closes the panel (default). Off while a dialog opened over
     *  the panel owns Escape (SecretsPanel's Remove confirmation). */
    closeOnEscape?: boolean;
    onClose: () => void;
    children: Snippet;
  }

  let { open, label, contentKey = null, closeOnEscape = true, onClose, children }: Props = $props();

  let panel: HTMLElement | undefined = $state();
  let closeBtn: HTMLButtonElement | undefined = $state();
  let returnTo: HTMLElement | null = null;
  let wasOpen = false;

  const reduceMotion =
    typeof window !== 'undefined' &&
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  $effect(() => {
    const isOpen = open;
    void contentKey; // re-run when the panel switches tool
    if (isOpen) {
      // `untrack`: binding `panel` must not re-run this effect.
      untrack(() => {
        const active = document.activeElement;
        if (active instanceof HTMLElement && !panel?.contains(active)) returnTo = active;
      });
      void tick().then(() => closeBtn?.focus({ preventScroll: true }));
    } else if (wasOpen) {
      const target = returnTo;
      returnTo = null;
      if (target && target.isConnected) target.focus({ preventScroll: true });
    }
    wasOpen = isOpen;
  });

  function onWindowKeydown(e: KeyboardEvent) {
    if (!open || !closeOnEscape || e.defaultPrevented || e.key !== 'Escape') return;
    e.preventDefault();
    onClose();
  }
</script>

<svelte:window onkeydown={onWindowKeydown} />

{#if open}
  <div
    class="drawer"
    role="dialog"
    aria-modal="false"
    aria-label={label}
    bind:this={panel}
    transition:fly={{ x: 380, opacity: 1, duration: reduceMotion ? 0 : 250, easing: cubicOut }}
  >
    <button
      type="button"
      class="drawer-x"
      aria-label="Close details"
      title="Close (Esc)"
      bind:this={closeBtn}
      onclick={onClose}
    >
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true">
        <path d="M6 6l12 12M18 6L6 18" />
      </svg>
    </button>
    {@render children()}
  </div>
{/if}

<style>
  .drawer {
    position: absolute;
    top: 0;
    right: 0;
    bottom: 0;
    width: 360px;
    max-width: 100%;
    z-index: 20;
    overflow-y: auto;
    padding: 22px;
    background: var(--color-bg3);
    border-left: 1px solid var(--color-border);
    box-shadow: -24px 0 60px rgba(0, 0, 0, 0.55);
  }

  .drawer-x {
    position: absolute;
    top: 12px;
    right: 12px;
    width: 36px;
    height: 36px;
    display: grid;
    place-items: center;
    background: none;
    border: 1px solid var(--color-border);
    border-radius: 8px;
    color: var(--color-text);
    cursor: pointer;
  }

  .drawer-x:hover {
    background: rgba(255, 255, 255, 0.06);
  }

  .drawer-x:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 2px;
  }
</style>
