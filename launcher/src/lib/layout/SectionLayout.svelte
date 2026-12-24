<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts" module>
  // Groups closed by hand, per menu (its `label`), for as long as the
  // launcher runs: a group that starts open and that the user closed is
  // still closed when the page is opened again.
  const closedByHand = new Map<string, ReadonlySet<string>>();
</script>

<script lang="ts">
  // Pattern A of the approved GUI mockup (2026-12-04): a left menu of
  // grouped sections with a search box, and ONE section shown on the right.
  // Used by every text-heavy page (Preferences, Services, project page,
  // Secrets, glossary wiki) so they look and behave the same.
  //
  // The page owns the content: it renders the selected section through the
  // `section` snippet (`{#snippet section(id)}{#if id === 'x'}...{/if}{/snippet}`).
  // The selection is mirrored in the URL (`?section=<id>`, a replaceState
  // navigation, no history spam) so a link can open the page on one section,
  // a reload keeps it, and `page.url` always names the section on screen.
  // Search, fallback and URL rules live in `section-nav.ts`.
  import type { Snippet } from 'svelte';
  import { page } from '$app/state';
  import { mirrorSectionInUrl } from './section-url';
  import { dotLabel, filterSections, groupDot, groupIsOpen, toggleGroupChoice, missingRequestedSection, resolveSection, sectionFromUrl, sectionToAdopt, sectionToRestore, type SectionGroup } from './section-nav';

  interface Props {
    groups: SectionGroup[];
    /** Accessible name of the menu, e.g. "Preferences sections". */
    label: string;
    /** Placeholder of the search box; omit to hide the search. */
    searchPlaceholder?: string;
    /** Bindable: the section on screen. */
    selected?: string | null;
    /** Mirror the selection in `?section=` (default true). */
    syncUrl?: boolean;
    /** The purple (Advanced) groups start open instead of closed; one the
     *  user closes stays closed (default false: see `GroupOpenOptions`). */
    advancedOpenByDefault?: boolean;
    section: Snippet<[string]>;
    /** Optional content above the menu (e.g. a mascot or a summary). */
    menuTop?: Snippet;
    /** Shown above the section when the URL asks for a section that is not
     *  in the menu right now (e.g. an Advanced-only one with Advanced off);
     *  receives the requested id. Without it the fallback section is shown
     *  silently. */
    missingNotice?: Snippet<[string]>;
  }

  let {
    groups,
    label,
    searchPlaceholder,
    selected = $bindable(null),
    syncUrl = true,
    advancedOpenByDefault = false,
    section,
    menuTop,
    missingNotice,
  }: Props = $props();

  let query = $state('');
  // Groups the user opened or closed by hand; the group of the section on
  // screen is always open (rule in `groupIsOpen`).
  let opened = $state<ReadonlySet<string>>(new Set());
  // svelte-ignore state_referenced_locally
  let closed = $state<ReadonlySet<string>>(closedByHand.get(label) ?? new Set());
  const openOptions = $derived({ advancedOpenByDefault, closed });
  function toggleGroup(groupLabel: string, isOpen: boolean) {
    const next = toggleGroupChoice(groupLabel, isOpen, opened, closed);
    opened = next.opened;
    closed = next.closed;
    closedByHand.set(label, next.closed);
  }
  const shown = $derived(filterSections(groups, query));
  const current = $derived(resolveSection(groups, selected ?? (syncUrl ? sectionFromUrl(page.url) : null)));

  // Keep the bindable in step with what is actually on screen (fallback
  // included), so a parent reading `selected` never sees a stale id.
  $effect(() => {
    if (current !== selected) selected = current;
  });

  // A link or `goto` to this same page with another `?section=` (the page
  // stays mounted) switches the section shown.
  let lastUrlSection: string | null = null;
  $effect(() => {
    const fromUrl = syncUrl ? sectionFromUrl(page.url) : null;
    const adopt = sectionToAdopt(lastUrlSection, fromUrl);
    lastUrlSection = fromUrl;
    if (adopt) selected = adopt;
  });

  // A section the URL asks for but the menu does not list (Advanced off):
  // the notice says so, and once the menu lists it (Advanced turned on) it
  // is shown, instead of the fallback the page fell back to meanwhile.
  const missing = $derived(syncUrl ? missingRequestedSection(groups, sectionFromUrl(page.url)) : null);
  let wasMissing: string | null = null;
  $effect(() => {
    const requested = syncUrl ? sectionFromUrl(page.url) : null;
    const restore = sectionToRestore(groups, wasMissing, requested);
    wasMissing = missingRequestedSection(groups, requested);
    if (restore) selected = restore;
  });

  function choose(id: string) {
    selected = id;
    if (syncUrl) mirrorSectionInUrl(id);
  }

  function onKey(e: KeyboardEvent, ids: string[], idx: number) {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    e.preventDefault();
    const next = ids[(idx + (e.key === 'ArrowDown' ? 1 : ids.length - 1)) % ids.length];
    choose(next);
    (document.getElementById(`secnav-${next}`) as HTMLElement | null)?.focus();
  }

  const flatIds = $derived(
    shown.filter((g) => groupIsOpen(g, current, query, opened, openOptions)).flatMap((g) => g.items.map((i) => i.id)),
  );
</script>

<div class="section-layout">
  <nav class="sl-menu" aria-label={label}>
    {#if menuTop}{@render menuTop()}{/if}
    {#if searchPlaceholder}
      <input class="sl-search" type="search" placeholder={searchPlaceholder} bind:value={query} aria-label={searchPlaceholder} />
    {/if}
    {#each shown as group (group.label)}
      {@const isOpen = groupIsOpen(group, current, query, opened, openOptions)}
      {@const gDot = isOpen ? null : groupDot(group)}
      <div class="sl-block" class:open={isOpen}>
      <button
        type="button"
        class="sl-group"
        class:advanced={group.advanced}
        aria-expanded={isOpen}
        onclick={() => toggleGroup(group.label, isOpen)}
      >
        <span class="sl-chev" aria-hidden="true">{isOpen ? '▾' : '▸'}</span>
        <span class="sl-group-label">{group.label}</span>
        {#if gDot}<span class="sl-dot {gDot}" role="img" aria-label={dotLabel(gDot)}></span>{/if}
        <span class="sl-count">{group.items.length}</span>
      </button>
      {#if isOpen}
      {#each group.items as item (item.id)}
        <button
          id={`secnav-${item.id}`}
          type="button"
          class="sl-item"
          class:on={item.id === current}
          class:advanced={item.advanced}
          aria-current={item.id === current ? 'page' : undefined}
          onclick={() => choose(item.id)}
          onkeydown={(e) => onKey(e, flatIds, flatIds.indexOf(item.id))}
        >
          <span class="sl-label">{item.label}</span>
          {#if item.dot}<span class="sl-dot {item.dot}" role="img" aria-label={dotLabel(item.dot)}></span>{/if}
        </button>
      {/each}
      {/if}
      </div>
    {:else}
      <p class="sl-empty">Nothing matches “{query}”.</p>
    {/each}
  </nav>
  <div class="sl-detail">
    {#if missing && missingNotice}{@render missingNotice(missing)}{/if}
    {#if current}{@render section(current)}{/if}
  </div>
</div>

<style>
  .section-layout {
    display: grid;
    grid-template-columns: minmax(220px, 270px) minmax(0, 1fr);
    gap: 18px;
    align-items: start;
  }
  .sl-menu {
    position: sticky;
    top: 12px;
    max-height: calc(100vh - 220px);
    overflow-y: auto;
    padding: 10px;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    background: rgba(255, 255, 255, 0.03);
  }
  .sl-search {
    width: 100%;
    box-sizing: border-box;
    margin-bottom: 6px;
    padding: 8px 10px;
    border-radius: 8px;
    border: 1px solid var(--color-border);
    background: rgba(0, 0, 0, 0.25);
    color: var(--color-text);
    font: inherit;
    font-size: 13px;
  }
  .sl-block {
    margin-top: 6px;
    border-radius: 10px;
  }
  .sl-block.open {
    padding-bottom: 4px;
    background: rgba(255, 255, 255, 0.025);
    border: 1px solid var(--color-border);
  }
  .sl-group {
    width: 100%;
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 9px 10px;
    border: none;
    border-radius: 10px;
    background: none;
    font: inherit;
    font-size: 10.5px;
    font-weight: 800;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: var(--color-mid);
    text-align: left;
    cursor: pointer;
  }
  .sl-group:hover {
    color: var(--color-text);
    background: rgba(255, 255, 255, 0.04);
  }
  .sl-group.advanced {
    color: #c9bcff;
  }
  .sl-group-label {
    flex: 1;
  }
  .sl-chev {
    width: 10px;
    font-size: 11px;
  }
  .sl-count {
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0;
    padding: 1px 7px;
    border-radius: 999px;
    border: 1px solid var(--color-border);
  }
  .sl-block .sl-item {
    padding-left: 28px;
  }
  .sl-item {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 7px 10px;
    border: none;
    border-radius: 8px;
    background: none;
    color: var(--color-mid);
    font: inherit;
    font-size: 13px;
    text-align: left;
    cursor: pointer;
  }
  .sl-item:hover {
    background: rgba(255, 255, 255, 0.05);
    color: var(--color-text);
  }
  .sl-item.on {
    background: rgba(var(--color-teal-rgb), 0.12);
    color: var(--color-text);
    box-shadow: inset 3px 0 0 var(--color-teal);
  }
  .sl-item.advanced .sl-label {
    color: #c9bcff;
  }
  .sl-dot {
    flex: none;
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--color-teal);
  }
  .sl-dot.warn {
    background: #ffc857;
  }
  .sl-dot.error {
    background: #ff5d73;
  }
  .sl-dot.off {
    background: #4a5478;
  }
  .sl-empty {
    margin: 10px 8px;
    font-size: 12px;
    color: var(--color-mid);
  }
  .sl-detail {
    min-width: 0;
    padding: 20px;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    background: rgba(255, 255, 255, 0.03);
  }
  @media (max-width: 860px) {
    .section-layout {
      grid-template-columns: 1fr;
    }
    .sl-menu {
      position: static;
      max-height: none;
    }
  }
</style>
