<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts" generics="T extends string">
  // Segmented control that picks how a page shows its data (Kanban, List,
  // Table, Timeline, Graph...). Shared by the Knowledge graph and Code graph
  // pages (approved GUI mockup, 2026-12-04). One button per view with
  // aria-pressed; Left/Right arrows move between views.

  interface Props {
    views: readonly { id: T; label: string }[];
    /** Bindable: the view on screen. */
    value: T;
    /** Accessible name of the group, e.g. "Knowledge graph view". */
    label: string;
    onchange?: (id: T) => void;
  }

  let { views, value = $bindable(), label, onchange }: Props = $props();

  let host: HTMLDivElement | undefined = $state();

  function pick(id: T) {
    if (id === value) return;
    value = id;
    onchange?.(id);
  }

  function onKey(e: KeyboardEvent, idx: number) {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
    e.preventDefault();
    const n = views.length;
    const next = views[(idx + (e.key === 'ArrowRight' ? 1 : n - 1)) % n];
    pick(next.id);
    (host?.querySelector(`[data-view="${next.id}"]`) as HTMLElement | null)?.focus();
  }
</script>

<div class="vs" role="group" aria-label={label} bind:this={host}>
  {#each views as v, i (v.id)}
    <button
      type="button"
      class="vs-btn"
      class:on={v.id === value}
      data-view={v.id}
      aria-pressed={v.id === value}
      tabindex={v.id === value ? 0 : -1}
      onclick={() => pick(v.id)}
      onkeydown={(e) => onKey(e, i)}
    >
      {v.label}
    </button>
  {/each}
</div>

<style>
  .vs {
    display: inline-flex;
    gap: 2px;
    padding: 3px;
    border: 1px solid var(--color-border);
    border-radius: 10px;
    background: rgba(0, 0, 0, 0.25);
    flex-wrap: wrap;
  }
  .vs-btn {
    padding: 6px 12px;
    border: none;
    border-radius: 7px;
    background: none;
    color: var(--color-mid);
    font: inherit;
    font-size: 12.5px;
    font-weight: 600;
    cursor: pointer;
  }
  .vs-btn:hover {
    color: var(--color-text);
    background: rgba(255, 255, 255, 0.05);
  }
  .vs-btn.on {
    background: rgba(var(--color-teal-rgb), 0.16);
    color: var(--color-text);
    box-shadow: inset 0 -2px 0 var(--color-teal);
  }
  .vs-btn:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 1px;
  }
</style>
