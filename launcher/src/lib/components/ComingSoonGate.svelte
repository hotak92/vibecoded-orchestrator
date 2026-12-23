<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Shown in place of a page whose module is not released yet. `isAvailable`
  // asks the backend whether THIS machine already has it (the
  // module is present, or licensed); every command of the page asks the same
  // question itself, so this screen is only the plain explanation.
  import { onMount, type Snippet } from 'svelte';
  import { isTauriRuntime } from '$lib/tauri';
  import LoadError from '$lib/components/LoadError.svelte';

  let {
    feature,
    isAvailable,
    children,
  }: {
    /** Noun phrase naming the page, e.g. "Team coordination". */
    feature: string;
    isAvailable: () => Promise<boolean>;
    children: Snippet;
  } = $props();

  let has = $state<boolean | null>(null);
  let loadError = $state<unknown>(null);

  async function ask() {
    loadError = null;
    try {
      // Browser preview: the page itself says it needs the app.
      has = isTauriRuntime() ? await isAvailable() : true;
    } catch (e) {
      loadError = e;
    }
  }
  onMount(ask);
</script>

{#if has}
  {@render children()}
{:else if loadError !== null}
  <div class="soon-error"><LoadError what={feature} message={loadError} onRetry={() => void ask()} /></div>
{:else if has === false}
  <div class="soon" data-testid="coming-soon">
    <h2>{feature} is coming soon</h2>
    <p>It will be an optional module. Nothing to do now: it appears in the Store when it is released.</p>
    <a href="/store">Open the Store</a>
  </div>
{/if}

<style>
  .soon-error { margin: 24px 28px; }
  .soon {
    margin: 40px auto;
    max-width: 640px;
    padding: 24px 28px;
    border: 1px solid var(--color-border);
    background: var(--color-card);
    border-radius: var(--radius-card);
  }
  .soon h2 { margin: 0 0 12px; font-size: 18px; }
  .soon p { margin: 0 0 12px; font-size: 13px; line-height: 1.5; color: var(--color-mid); }
  .soon a { font-size: 13px; color: var(--color-teal); }
  .soon a:hover { color: var(--color-teal-hover); }
</style>
