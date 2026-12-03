<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Primary navigation as a horizontal tab row under the top bar. It replaced
  // the left sidebar: same entries and rules (`$lib/nav-items`), filtered by
  // the "Advanced settings" switch (`$lib/nav-visibility`).
  //
  // Tabs wrap onto a second line rather than scroll or clip, so every entry
  // stays visible at 1366 px even with Advanced settings on and module/admin
  // entries added. Each entry's plain-English description is its tooltip.

  import { onMount } from 'svelte';
  import { page } from '$app/stores';
  import { license } from '$lib/stores/license';
  import { hasProTier } from '$lib/license-gate';
  import { invoke, tauriAvailable } from '$lib/tauri';
  import { moduleUpdateCount } from '$lib/stores/modules';
  import { advancedMode } from '$lib/stores/advanced-mode';
  import { filterNavGroups } from '$lib/nav-visibility';
  import {
    buildNavGroups,
    moduleUpdatesLabel,
    navLinkFor,
    type ModuleNavItem,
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
  const hasPro = $derived(hasProTier($license.cache?.orchestrator_tier));

  const groups = $derived(
    filterNavGroups(buildNavGroups({ moduleNavItems, isAdmin }), $advancedMode),
  );
  const currentPath = $derived($page.url.pathname);
</script>

<nav class="nav-tabs" aria-label="Main">
  {#each groups as group (group.label)}
    <div class="tab-group" role="group" aria-label={group.label}>
      {#each group.items as item}
        {@const active = item.match(currentPath)}
        {@const link = navLinkFor(item, hasPro)}
        <a
          class="tab"
          class:active
          class:locked={link.locked}
          class:advanced={item.advanced === true}
          href={link.href}
          title={link.title}
          aria-current={active ? 'page' : undefined}
        >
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
        </a>
      {/each}
    </div>
  {/each}
</nav>

<style>
  .nav-tabs {
    display: flex;
    flex-wrap: wrap;
    align-items: stretch;
    row-gap: 0;
    padding: 0 12px;
    background: rgba(8, 15, 40, 0.6);
    border-bottom: 1px solid var(--color-border);
    flex-shrink: 0;
  }

  /* Groups sit side by side; a thin divider marks where one ends. */
  .tab-group {
    display: flex;
    flex-wrap: wrap;
    align-items: stretch;
  }
  .tab-group + .tab-group {
    border-left: 1px solid var(--color-border);
    margin-left: 6px;
    padding-left: 6px;
  }

  .tab {
    position: relative;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    min-height: 40px;
    padding: 0 12px;
    font-size: 12.5px;
    font-weight: 600;
    letter-spacing: 0.01em;
    white-space: nowrap;
    color: var(--color-mid);
    text-decoration: none;
    transition: color 0.12s ease, background 0.12s ease;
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
  /* Technical pages carry the Advanced-settings purple so a user can tell
     what the switch added. */
  .tab.advanced {
    color: #b9a8ff;
  }
  .tab.advanced:hover {
    color: var(--color-text);
  }
  .tab.active {
    color: var(--color-text);
  }
  .tab.active::after {
    content: '';
    position: absolute;
    left: 8px;
    right: 8px;
    bottom: 0;
    height: 2px;
    border-radius: 2px;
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
