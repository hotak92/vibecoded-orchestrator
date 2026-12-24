<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // The five counts of one code graph, as coloured chips. A count that was
  // never measured shows the placeholder, never 0.
  import { formatCount } from '$lib/kg/count-display';
  import type { CodegraphCounts } from './codegraph-view';

  let { counts }: { counts: CodegraphCounts } = $props();

  const chips = $derived([
    { label: 'modules', value: counts.module_count, color: '#3aa3ff' },
    { label: 'classes', value: counts.class_count, color: '#b77fd1' },
    { label: 'functions', value: counts.function_count, color: '#1abc9c' },
    { label: 'APIs', value: counts.api_count, color: '#ff9b3d' },
    { label: 'interactions', value: counts.interaction_count, color: '#ff6f9e' },
  ]);
</script>

<div class="chips">
  {#each chips as c (c.label)}
    <span class="chip" style:--c={c.color}><strong>{formatCount(c.value)}</strong> {c.label}</span>
  {/each}
</div>

<style>
  .chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip {
    padding: 2px 9px; border-radius: 10px; font-size: 12px;
    border: 1px solid var(--c);
    background: color-mix(in srgb, var(--c) 8%, transparent);
    color: var(--c);
  }
  .chip strong { font-weight: 700; color: #fff; }
</style>
