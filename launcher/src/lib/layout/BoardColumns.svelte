<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Lays BoardColumn children side by side at the same height (2-4 columns),
  // stacking them on a narrow window.
  import type { Snippet } from 'svelte';
  let { columns = 3, children }: { columns?: number; children: Snippet } = $props();
</script>

<div class="board" style:--cols={columns}>{@render children()}</div>

<style>
  .board {
    display: grid;
    grid-template-columns: repeat(var(--cols), minmax(0, 1fr));
    gap: 14px;
    align-items: stretch;
  }
  @media (max-width: 960px) {
    .board { grid-template-columns: 1fr; }
  }
</style>
