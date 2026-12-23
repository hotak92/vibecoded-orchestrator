<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts" generics="T extends string">
  // Segmented control that picks how a page shows its data (Kanban, List,
  // Table, Timeline, Graph...). Shared by the Knowledge graph and Code graph
  // pages (approved GUI mockup, 2026-12-04). One button per view with
  // aria-pressed; Left/Right arrows move between views. A view with an
  // `icon` shows the icon only, its name in a tooltip on hover/focus and as
  // the button's accessible name (owner request 2026-12-04).
  import { VIEW_ICON_PATHS, type ViewIcon } from './view-icons';

  interface Props {
    /** `hint`: tooltip text (defaults to the label). */
    views: readonly { id: T; label: string; icon?: ViewIcon; hint?: string }[];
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
      class:icon={!!v.icon}
      aria-label={v.icon ? v.label : undefined}
      data-tip={v.icon ? (v.hint ?? v.label) : undefined}
    >
      {#if v.icon}
        <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          {#each VIEW_ICON_PATHS[v.icon] as d (d)}<path {d} />{/each}
        </svg>
      {:else}
        {v.label}
      {/if}
    </button>
  {/each}
</div>

<style>
  .vs {
    display: inline-flex;
    gap: 4px;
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
  /* Icon buttons are drawn as visible buttons (owner feedback 2026-12-04:
     the bare icons were easy to miss): a light tile behind each, a
     brighter stroke, and a filled teal tile for the view on screen. */
  .vs-btn.icon {
    position: relative;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 7px 10px;
    color: #c3cbe0;
    background: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(255, 255, 255, 0.1);
  }
  .vs-btn.icon:hover {
    color: #ffffff;
    background: rgba(255, 255, 255, 0.12);
    border-color: rgba(255, 255, 255, 0.22);
  }
  .vs-btn.icon.on {
    color: #ffffff;
    background: rgba(var(--color-teal-rgb), 0.28);
    border-color: var(--color-teal);
    box-shadow: 0 0 10px rgba(var(--color-teal-rgb), 0.35);
  }
  /* Name of an icon-only view, on hover and keyboard focus. */
  .vs-btn.icon[data-tip]:hover::after,
  .vs-btn.icon[data-tip]:focus-visible::after {
    content: attr(data-tip);
    position: absolute;
    top: calc(100% + 6px);
    /* Centred under the icon, except the first (opens rightward) and the
       last (opens leftward), so the tip never pokes past the switcher's
       edges where a toolbar or page border cuts it (owner report
       2026-12-04). */
    left: 50%;
    transform: translateX(-50%);
    z-index: 50;
    padding: 4px 8px;
    border-radius: 6px;
    border: 1px solid var(--color-border);
    background: #0b1330;
    color: var(--color-text);
    font-size: 11.5px;
    font-weight: 600;
    white-space: nowrap;
    pointer-events: none;
  }
  .vs-btn.icon:first-child:hover::after,
  .vs-btn.icon:first-child:focus-visible::after {
    left: 0;
    transform: none;
  }
  .vs-btn.icon:last-child:hover::after,
  .vs-btn.icon:last-child:focus-visible::after {
    left: auto;
    right: 0;
    transform: none;
  }
  .vs-btn:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 1px;
  }
</style>
