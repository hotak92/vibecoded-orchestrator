<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // One column of a dashboard board (Hub style of the approved mockup,
  // 2026-12-04). Put several inside `.board` (BoardColumns.svelte) so they sit
  // side by side at the same height. When `empty` is set the column shows a
  // centred hint that says what to do, instead of a bare "No items".
  import type { Snippet } from 'svelte';
  interface Props {
    title: string;
    /** Count pill beside the title; omit to hide it. */
    count?: number | null;
    /** Controls on the right of the title (selects, buttons). */
    actions?: Snippet;
    /** When set, the body is replaced by this centred hint. */
    empty?: { title: string; hint?: string; icon?: string } | null;
    children?: Snippet;
  }
  let { title, count = null, actions, empty = null, children }: Props = $props();
</script>

<section class="board-col">
  <header>
    <h2>{title}{#if count !== null}<span class="count">{count}</span>{/if}</h2>
    {#if actions}<div class="actions">{@render actions()}</div>{/if}
  </header>
  {#if empty}
    <div class="empty">
      {#if empty.icon}<span class="icon" aria-hidden="true">{empty.icon}</span>{/if}
      <p class="et">{empty.title}</p>
      {#if empty.hint}<p class="eh">{empty.hint}</p>{/if}
    </div>
  {:else if children}
    <div class="body">{@render children()}</div>
  {/if}
</section>

<style>
  .board-col {
    display: flex;
    flex-direction: column;
    min-width: 0;
    min-height: 260px;
    padding: 16px;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    background: rgba(255, 255, 255, 0.03);
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 10px;
  }
  h2 {
    margin: 0;
    font-size: 14px;
    font-weight: 700;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .count {
    font-size: 11px;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 999px;
    border: 1px solid var(--color-border);
    color: var(--color-mid);
  }
  .actions {
    display: flex;
    gap: 6px;
    align-items: center;
  }
  .body {
    min-width: 0;
    overflow: auto;
  }
  .empty {
    margin: auto;
    text-align: center;
    color: var(--color-mid);
    font-size: 13px;
    line-height: 1.5;
    padding: 16px;
  }
  .icon {
    display: block;
    font-size: 26px;
    opacity: 0.6;
    margin-bottom: 4px;
  }
  .et, .eh { margin: 0; }
  .et { color: var(--color-text); }
</style>
