// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The launcher's primary navigation: every top-level page, grouped, with a
// one-line plain-English description so non-technical users have a chance.
//
// Pure (no Svelte, no Tauri) so the list and the link rules are unit-tested on
// their own; `NavTabs.svelte` binds it to the stores and renders it as the tab
// row under the top bar. It replaced the left sidebar (same entries, same
// order, same rules) when the shell moved to horizontal tabs.

import type { AdvancedFlagged } from '$lib/nav-visibility';

export interface NavItem extends AdvancedFlagged {
  href: string;
  label: string;
  /** Plain-English description, shown as the tab's tooltip. */
  sub: string;
  /** Returns true when the route is "active" for this entry. */
  match: (path: string) => boolean;
  /** Requires an active Pro/MAO/admin license. Free-tier users still see it,
   *  greyed out with a "Pro" badge, and clicking it routes to /store instead
   *  of the gated page, so the upgrade path is discoverable before the
   *  section's full UI lands. */
  proOnly?: boolean;
  /** v0.2.100: count badge fed by a store. Only 'moduleUpdates' exists: the
   *  number of installed modules the 24h poll found behind the catalog. */
  badge?: 'moduleUpdates';
}

export interface NavGroup {
  label: string;
  items: NavItem[];
}

// Stream 2 (2026-05-19): module-contributed nav entries, fetched once by the
// shell through the `get_module_nav_items` Tauri command. Each entry carries
// the full ConfigTab schema; the renderer at /modules/[id]/config looks the
// schema up from the same command rather than refetching.
export interface ModuleConfigTab {
  title: string;
  icon: string | null;
  route: string | null;
  description: string | null;
  sections: unknown[];
  /** v0.2.23 F2 (2026-05-21): when `false`, the manifest opts the module out
   *  of the "Module configuration" nav group. The config tab is still
   *  discoverable via `get_module_nav_items` (e.g. for embedding inside the
   *  per-project Settings page), but the standalone nav entry is suppressed.
   *  The field keeps its historical wire name from when the navigation was a
   *  sidebar. Optional in the wire shape: Rust's serde default fills `true`
   *  when omitted, and `undefined` is tolerated in case an older host ever
   *  returns the field stripped. */
  show_in_sidebar?: boolean;
}

export interface ModuleNavItem {
  module_id: string;
  title: string;
  icon: string | null;
  route: string;
  config_tab: ModuleConfigTab;
}

export interface NavGroupsInput {
  moduleNavItems: readonly ModuleNavItem[];
  /** Server-classified admin tier (cached license tier === 'admin'). */
  isAdmin: boolean;
}

/** Every navigation group, before the "Advanced settings" filter
 *  (`filterNavGroups` in `$lib/nav-visibility`). */
export function buildNavGroups({ moduleNavItems, isAdmin }: NavGroupsInput): NavGroup[] {
  const groups: NavGroup[] = [
    {
      label: 'Workspace',
      items: [
        {
          href: '/',
          label: 'Home',
          sub: 'Your installed tools',
          match: (p) => p === '/',
        },
        {
          href: '/modules',
          label: 'Modules',
          advanced: true,
          sub: 'Install and manage Orchestrator modules',
          match: (p) => p.startsWith('/modules'),
          badge: 'moduleUpdates',
        },
        {
          // Bug 5: Store needs to be a discoverable route. Sits between
          // Modules and Projects so users browsing for tools find it before
          // they look at per-project state.
          href: '/store',
          label: 'Store',
          sub: 'Add-ons and other tools',
          match: (p) => p.startsWith('/store'),
        },
        {
          // #142 (v0.2.x): goes to the project LIST, not straight into the
          // selected project — jumping into the selected project hid the list
          // (and its "+ Add Project" / "Update all") behind a Back button. The
          // selected project stays one click away in the top-bar selector.
          // The prefix match keeps the entry lit on /project/<id> pages too.
          href: '/projects',
          label: 'Projects',
          sub: 'Your projects and their settings',
          match: (p) => p.startsWith('/project'),
        },
      ],
    },
    {
      label: 'Knowledge',
      items: [
        {
          href: '/kg',
          label: 'Knowledge Graph',
          advanced: true,
          sub: 'Browse what your project remembers',
          match: (p) => p.startsWith('/kg'),
        },
        {
          href: '/codegraph',
          label: 'Code Graph',
          advanced: true,
          sub: 'Browse what your code knows about itself',
          match: (p) => p.startsWith('/codegraph'),
        },
        // Bug 7: Glossary lives at the end of the System group so Knowledge
        // stays focused on actual knowledge surfaces.
      ],
    },
    {
      label: 'Team',
      items: [
        {
          href: '/coordination',
          label: 'Coordination',
          advanced: true,
          sub: 'Send and receive team messages',
          match: (p) => p.startsWith('/coordination'),
          proOnly: true,
        },
        {
          href: '/hub',
          label: 'Hub',
          advanced: true,
          sub: 'Cross-tool data and apps',
          match: (p) => p.startsWith('/hub'),
          proOnly: true,
        },
      ],
    },
    {
      label: 'System',
      items: [
        {
          href: '/services',
          label: 'Services',
          advanced: true,
          sub: 'Start/stop Weaviate, local models, code-embed',
          match: (p) => p.startsWith('/services'),
        },
        {
          href: '/mcp',
          label: 'Custom MCP servers',
          advanced: true,
          sub: 'Add Claude capabilities (web search, etc.)',
          match: (p) => p.startsWith('/mcp'),
        },
        {
          href: '/telemetry',
          label: 'Telemetry',
          advanced: true,
          sub: 'Anonymous usage stats and consent',
          match: (p) => p.startsWith('/telemetry'),
        },
        {
          href: '/preferences',
          label: 'Preferences',
          sub: 'App behaviour and updates',
          // Excludes /preferences/secrets so only the Secrets entry lights up
          // on the secrets pages.
          match: (p) => p.startsWith('/preferences') && !p.startsWith('/preferences/secrets'),
        },
        {
          // Wired in PR-4 of v0.2.11 — mounts SecretsPanel (v0.2.7) +
          // SecretsImportPanel (v0.2.8). The match covers both
          // /preferences/secrets and /preferences/secrets/import.
          href: '/preferences/secrets',
          label: 'Secrets',
          sub: 'Passwords and API keys',
          match: (p) => p.startsWith('/preferences/secrets'),
        },
        // Bug 9: Audit sits second-to-last. Most users never need it; it stays
        // visible but unobtrusive.
        {
          href: '/audit',
          label: 'Audit log',
          advanced: true,
          sub: 'History of every change to your projects — useful for compliance and rollback.',
          match: (p) => p.startsWith('/audit'),
        },
        // Bug 7: Glossary last — reference material, not a primary target.
        {
          href: '/glossary',
          label: 'Glossary',
          advanced: true,
          sub: 'Plain-English explanations of terms',
          match: (p) => p.startsWith('/glossary'),
        },
      ],
    },
  ];

  // Stream 2: module-contributed entries form their own "Module configuration"
  // group between System and Admin. Each tooltip is the manifest's
  // `gui.config_tab.description` (falls back to the title). The group is left
  // out entirely when no module contributes a visible config tab, so no empty
  // heading appears. The strict `!== false` matches both the legacy
  // (undefined) and explicit-true cases.
  const visibleModules = moduleNavItems.filter((mod) => mod.config_tab.show_in_sidebar !== false);
  if (visibleModules.length > 0) {
    groups.push({
      label: 'Module configuration',
      items: visibleModules.map((mod) => ({
        href: mod.route,
        label: mod.title,
        advanced: true,
        sub: mod.config_tab.description ?? mod.title,
        match: (p) => p === mod.route || p.startsWith(`${mod.route}/`),
      })),
    });
  }

  // Bug 33: Admin group — only when the cached tier is "admin". Dev-only
  // affordances. The routes re-check the tier server-side through the
  // validate-tier flow before exposing data, so a forged client tier reveals
  // the links and nothing behind them.
  if (isAdmin) {
    groups.push({
      label: 'Admin',
      items: [
        // Owner decision 2026-12-06: the "/admin/feature-flags" entry was
        // removed. The route only ever showed three placeholder flags with
        // their switches forced ON and no backend behind them — a promise
        // the code did not keep. The route stays reachable as an honest
        // empty state; it is no longer advertised in the navigation.
        {
          href: '/admin/diagnostic',
          label: 'Diagnostics',
          advanced: true,
          sub: 'License + container + KG state inspector',
          match: (p) => p.startsWith('/admin/diagnostic'),
        },
        // v0.2.54 Track H: the '/admin/license-issuance-test' link was removed
        // — the route was a "Backend hookup pending" placeholder that never
        // gained a backend. Test-license verification goes through the
        // ActivationModal (license_activate/license_refresh against the live
        // validate-tier endpoint) + Diagnostics.
      ],
    });
  }

  return groups;
}

export interface NavLink {
  href: string;
  locked: boolean;
  title: string;
}

/** Where an entry links and what its tooltip says.
 *
 *  `hasPro` gates the LINK only: a free user clicking a proOnly entry is sent
 *  to /store. Reaching the route another way (typed URL, bookmark, back
 *  button) lands on the route's own deny screen
 *  (`routes/{coordination,hub}/+layout.svelte`), and every Tauri command those
 *  pages invoke re-checks the tier server-side through
 *  `dashboard::require_tier` (v0.2.91, P2-B4). */
export function navLinkFor(item: NavItem, hasPro: boolean): NavLink {
  const locked = item.proOnly === true && !hasPro;
  return {
    href: locked ? '/store' : item.href,
    locked,
    title: locked ? `${item.label} is a Pro feature. Click to activate Pro.` : item.sub,
  };
}

/** Wording for the Modules count badge (tooltip and screen-reader label). */
export function moduleUpdatesLabel(count: number): string {
  return `${count} module update${count === 1 ? '' : 's'} available`;
}
