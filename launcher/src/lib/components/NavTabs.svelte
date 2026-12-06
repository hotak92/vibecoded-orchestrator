<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Primary navigation under the top bar. It replaced the left sidebar: same
  // entries and rules (`$lib/nav-items`), filtered by the "Advanced settings"
  // switch (`$lib/nav-visibility`).
  //
  // Two rows: the everyday pages are large tabs spread across the first one,
  // each with a line saying what it is for; the technical pages the switch adds
  // sit on a second, purple row of their own, so they never compete with the
  // first. The second row wraps rather than scroll or clip.

  import { onMount } from 'svelte';
  import { page } from '$app/stores';
  import { license } from '$lib/stores/license';
  import { hasProTier } from '$lib/license-gate';
  import { invoke, tauriAvailable } from '$lib/tauri';
  import { moduleUpdateCount } from '$lib/stores/modules';
  import { advancedMode } from '$lib/stores/advanced-mode';
  import { filterNavGroups, splitNavRows } from '$lib/nav-visibility';
  import {
    buildNavGroups,
    moduleUpdatesLabel,
    navLinkFor,
    type ModuleNavItem,
    type NavItem,
  } from '$lib/nav-items';

  let moduleNavItems = $state<ModuleNavItem[]>([]);

  onMount(async () => {
    if (!tauriAvailable()) return;
    try {
      moduleNavItems = await invoke<ModuleNavItem[]>('get_module_nav_items');
    } catch (e) {
      // Logged, not surfaced: a failed fetch only costs the module entries,
      // never the rest of the navigation.
      console.warn('[nav] get_module_nav_items failed:', e);
    }
  });

  // Server-classified admin tier unlocks the Admin group. The check is on the
  // cached tier string — patching it client-side reveals the links, not the
  // server-gated capabilities behind them.
  const isAdmin = $derived(($license.cache?.orchestrator_tier ?? 'free') === 'admin');
  // `pro`, `mao`, `enterprise` and `admin` unlock the Pro-gated links; the
  // predicate is shared with the route deny layouts (`$lib/license-gate`).
  // This gates the LINK only: a typed URL is refused by the routes' own
  // `routes/{coordination,hub}/+layout.svelte`, and every Tauri command those
  // pages call re-checks the tier server-side (`dashboard::require_tier`).
  const hasPro = $derived(hasProTier($license.cache?.orchestrator_tier));

  const rows = $derived(
    splitNavRows(filterNavGroups(buildNavGroups({ moduleNavItems, isAdmin }), $advancedMode)),
  );
  const currentPath = $derived($page.url.pathname);
</script>

{#snippet tab(item: NavItem, primary: boolean)}
  {@const active = item.match(currentPath)}
  {@const link = navLinkFor(item, hasPro)}
  <a
    class="tab"
    class:primary
    class:active
    class:locked={link.locked}
    class:advanced={item.advanced === true}
    href={link.href}
    title={link.title}
    aria-current={active ? 'page' : undefined}
  >
    <span class="tab-label">
      {item.label}
      {#if link.locked}
        <span class="tab-pro-badge">Pro</span>
      {/if}
      {#if item.badge === 'moduleUpdates' && $moduleUpdateCount > 0}
        <span
          class="tab-count-badge"
          data-testid="nav-module-updates-badge"
          title={moduleUpdatesLabel($moduleUpdateCount)}
          aria-label={moduleUpdatesLabel($moduleUpdateCount)}
        >{$moduleUpdateCount}</span>
      {/if}
    </span>
    {#if primary}
      <span class="tab-sub">{item.sub}</span>
    {/if}
  </a>
{/snippet}

<nav class="nav-tabs" aria-label="Main">
  <div class="tab-row primary-row">
    {#each rows.basic as item (item.href)}
      {@render tab(item, true)}
    {/each}
  </div>
  {#if rows.advanced.length > 0}
    <div class="tab-row advanced-row">
      <span class="row-title">Advanced</span>
      {#each rows.advanced as group (group.label)}
        <div class="tab-group" role="group" aria-label={group.label}>
          {#each group.items as item (item.href)}
            {@render tab(item, false)}
          {/each}
        </div>
      {/each}
    </div>
  {/if}
</nav>

<style>
  .nav-tabs {
    display: flex;
    flex-direction: column;
    flex-shrink: 0;
    background: rgba(8, 15, 40, 0.6);
    border-bottom: 1px solid var(--color-border);
  }

  .tab-row {
    display: flex;
    flex-wrap: wrap;
    align-items: stretch;
  }
  /* The everyday pages share the whole width, with air between them. */
  .primary-row {
    gap: 10px;
    padding: 12px 20px 0;
  }

  /* What the switch added: its own row, in the switch's purple. */
  /* One line, never wrapped (owner ruling, 2026-12-04): tighter tabs here,
     and on a window too narrow for them the row scrolls sideways instead. */
  .advanced-row {
    flex-wrap: nowrap;
    overflow-x: auto;
    scrollbar-width: none;
    align-items: center;
    justify-content: safe center;
    padding: 4px 16px;
    background: rgba(123, 95, 255, 0.14);
    border-top: 1px solid rgba(123, 95, 255, 0.45);
  }
  .row-title {
    margin-right: 14px;
    padding: 3px 9px;
    border-radius: 6px;
    font-size: 10.5px;
    font-weight: 800;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: #ffffff;
    background: var(--color-purple);
  }

  /* Groups sit side by side; a thin divider marks where one ends. */
  .tab-group {
    display: flex;
    flex-wrap: wrap;
    align-items: stretch;
  }
  .tab-group + .tab-group {
    border-left: 1px solid rgba(123, 95, 255, 0.35);
    margin-left: 8px;
    padding-left: 8px;
  }
  .advanced-row .tab-group {
    flex-wrap: nowrap;
    flex-shrink: 0;
  }
  .advanced-row .tab-group + .tab-group {
    margin-left: 4px;
    padding-left: 4px;
  }
  .advanced-row .tab {
    padding: 0 10px;
    letter-spacing: 0.05em;
  }
  .advanced-row .row-title {
    flex-shrink: 0;
    margin-right: 8px;
  }

  .tab {
    position: relative;
    display: inline-flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 2px;
    min-height: 36px;
    padding: 0 14px;
    font-size: 11.5px;
    font-weight: 700;
    letter-spacing: 0.08em;
    white-space: nowrap;
    color: var(--color-mid);
    text-decoration: none;
    transition: color 0.12s ease, background 0.12s ease, border-color 0.12s ease;
  }
  .tab-label {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    text-transform: uppercase;
  }
  .tab:hover {
    color: var(--color-text);
    background: var(--color-card);
  }
  .tab:focus-visible {
    outline: 2px solid rgba(0, 191, 166, 0.7);
    outline-offset: -2px;
    border-radius: 4px;
  }

  .tab.primary {
    flex: 1 1 160px;
    min-height: 62px;
    padding: 10px 16px 12px;
    font-size: 14.5px;
    letter-spacing: 0.12em;
    color: var(--color-text);
    border: 1px solid var(--color-border);
    border-bottom: 0;
    border-radius: 12px 12px 0 0;
    background: rgba(255, 255, 255, 0.02);
  }
  .tab.primary:hover {
    background: rgba(0, 191, 166, 0.08);
    border-color: rgba(0, 191, 166, 0.45);
  }
  .tab-sub {
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
    font-size: 11.5px;
    font-weight: 500;
    letter-spacing: 0.01em;
    color: var(--color-mid);
  }

  /* Technical pages carry the Advanced-settings purple so a user can tell
     what the switch added. */
  .tab.advanced {
    color: #d6ccff;
  }
  .tab.advanced:hover {
    color: var(--color-text);
    background: rgba(123, 95, 255, 0.22);
  }
  .tab.active {
    color: var(--color-text);
  }
  .tab.primary.active {
    background: rgba(0, 191, 166, 0.14);
    border-color: var(--color-teal);
  }
  .tab.active::after {
    content: '';
    position: absolute;
    left: 10px;
    right: 10px;
    bottom: 0;
    height: 3px;
    border-radius: 3px;
    background: var(--color-teal);
  }

  /* Pro-gated entries on the free tier: dimmed + Pro badge, still clickable
     (they lead to /store) so the upgrade path is discoverable. */
  .tab.locked {
    opacity: 0.55;
  }
  .tab.locked:hover {
    opacity: 0.85;
  }

  /* v0.2.100: module-update count (brand teal, same scale as the Pro pill). */
  .tab-count-badge {
    display: inline-block;
    min-width: 16px;
    text-align: center;
    font-size: 10px;
    font-weight: 700;
    padding: 1px 5px;
    border-radius: 8px;
    background: rgba(0, 191, 166, 0.18);
    color: var(--color-teal);
    border: 1px solid rgba(0, 191, 166, 0.3);
    line-height: 1.2;
  }

  .tab-pro-badge {
    display: inline-block;
    font-size: 9px;
    font-weight: 700;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    padding: 1px 5px;
    border-radius: 3px;
    background: rgba(241, 196, 15, 0.18);
    color: #f1c40f;
    line-height: 1;
  }
</style>
