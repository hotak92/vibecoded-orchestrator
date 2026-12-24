<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Vitest-only stand-in for `$lib/layout/SectionLayout.svelte`, which needs
  // SvelteKit's `$app/state`: renders the selected section, no menu.
  import type { Snippet } from 'svelte';
  let {
    selected = $bindable(null),
    groups,
    section,
  }: {
    selected?: string | null;
    groups: { items: { id: string; label: string }[] }[];
    section: Snippet<[string]>;
  } = $props();
  const current = $derived(selected ?? groups[0].items[0].id);
</script>

{#each groups.flatMap((g) => g.items) as item (item.id)}
  <button type="button" data-section={item.id} onclick={() => (selected = item.id)}>{item.label}</button>
{/each}
{@render section(current)}
