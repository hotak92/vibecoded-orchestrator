// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import {
  buildNavGroups,
  moduleUpdatesLabel,
  navLinkFor,
  type ModuleNavItem,
  type NavItem,
} from './nav-items';
import { filterNavGroups } from './nav-visibility';

const FEATURE_FLAGS_PAGE = readFileSync(
  fileURLToPath(new URL('../routes/admin/feature-flags/+page.svelte', import.meta.url)),
  'utf8',
);

const mod = (id: string, show?: boolean, description: string | null = null): ModuleNavItem => ({
  module_id: id,
  title: `Mod ${id}`,
  icon: null,
  route: `/modules/${id}/config`,
  config_tab: {
    title: id,
    icon: null,
    route: null,
    description,
    sections: [],
    ...(show === undefined ? {} : { show_in_sidebar: show }),
  },
});

const labels = (groups: { items: NavItem[] }[]) => groups.flatMap((g) => g.items.map((i) => i.label));
const find = (groups: { items: NavItem[] }[], href: string) =>
  groups.flatMap((g) => g.items).find((i) => i.href === href)!;

describe('buildNavGroups', () => {
  it('basic users see only the basic entries, in order', () => {
    const groups = filterNavGroups(buildNavGroups({ moduleNavItems: [], isAdmin: false }), false);
    expect(labels(groups)).toEqual(['Home', 'Store', 'Projects', 'Preferences', 'Secrets']);
    expect(groups.map((g) => g.label)).toEqual(['Workspace', 'System']);
  });

  it('advanced users see every static entry', () => {
    const groups = filterNavGroups(buildNavGroups({ moduleNavItems: [], isAdmin: false }), true);
    expect(labels(groups)).toEqual([
      'Home', 'Modules', 'Store', 'Projects',
      'Knowledge Graph', 'Code Graph',
      'Coordination', 'Hub',
      'Services', 'Custom MCP servers', 'Telemetry', 'Preferences', 'Secrets', 'Audit log', 'Glossary',
    ]);
  });

  it('adds module entries as an advanced group, honouring show_in_sidebar: false', () => {
    const all = buildNavGroups({
      moduleNavItems: [mod('a'), mod('b', false), mod('c', true, 'Configure C')],
      isAdmin: false,
    });
    const group = all.find((g) => g.label === 'Module configuration')!;
    expect(group.items.map((i) => i.href)).toEqual(['/modules/a/config', '/modules/c/config']);
    expect(group.items.every((i) => i.advanced)).toBe(true);
    expect(group.items[0].sub).toBe('Mod a');
    expect(group.items[1].sub).toBe('Configure C');
    expect(group.items[0].match('/modules/a/config')).toBe(true);
    expect(group.items[0].match('/modules/a/config/x')).toBe(true);
    expect(group.items[0].match('/modules/a/configx')).toBe(false);
  });

  it('omits the module group when nothing is visible', () => {
    const all = buildNavGroups({ moduleNavItems: [mod('b', false)], isAdmin: false });
    expect(all.some((g) => g.label === 'Module configuration')).toBe(false);
  });

  it('shows the Admin group only to the admin tier, and only in advanced mode', () => {
    expect(buildNavGroups({ moduleNavItems: [], isAdmin: false }).some((g) => g.label === 'Admin')).toBe(false);
    const admin = buildNavGroups({ moduleNavItems: [], isAdmin: true });
    expect(admin.at(-1)!.label).toBe('Admin');
    expect(filterNavGroups(admin, false).some((g) => g.label === 'Admin')).toBe(false);
  });

  it('does not link the placeholder feature-flags page (owner decision 2026-12-06)', () => {
    const admin = buildNavGroups({ moduleNavItems: [], isAdmin: true });
    const hrefs = admin.find((g) => g.label === 'Admin')!.items.map((i) => i.href);
    expect(hrefs).not.toContain('/admin/feature-flags');
    expect(hrefs).toContain('/admin/diagnostic');
  });

  it('active-state rules', () => {
    const g = buildNavGroups({ moduleNavItems: [], isAdmin: false });
    expect(find(g, '/').match('/')).toBe(true);
    expect(find(g, '/').match('/store')).toBe(false);
    expect(find(g, '/projects').match('/project/abc')).toBe(true);
    expect(find(g, '/projects').match('/projects')).toBe(true);
    expect(find(g, '/preferences').match('/preferences/updates')).toBe(true);
    expect(find(g, '/preferences').match('/preferences/secrets')).toBe(false);
    expect(find(g, '/preferences/secrets').match('/preferences/secrets/import')).toBe(true);
  });

  it('the Modules entry carries the update-count badge', () => {
    expect(find(buildNavGroups({ moduleNavItems: [], isAdmin: false }), '/modules').badge).toBe('moduleUpdates');
  });
});

describe('navLinkFor', () => {
  const g = buildNavGroups({ moduleNavItems: [], isAdmin: false });
  it('sends free users clicking a Pro entry to /store', () => {
    expect(navLinkFor(find(g, '/hub'), false)).toEqual({
      href: '/store',
      locked: true,
      title: 'Hub is a Pro feature. Click to activate Pro.',
    });
  });
  it('links Pro users to the page itself, with the description as tooltip', () => {
    expect(navLinkFor(find(g, '/coordination'), true)).toEqual({
      href: '/coordination',
      locked: false,
      title: 'Send and receive team messages',
    });
  });
  it('never locks a non-Pro entry', () => {
    expect(navLinkFor(find(g, '/store'), false).locked).toBe(false);
  });
});

describe('moduleUpdatesLabel', () => {
  it('pluralises', () => {
    expect(moduleUpdatesLabel(1)).toBe('1 module update available');
    expect(moduleUpdatesLabel(3)).toBe('3 module updates available');
  });
});

describe('feature-flags page is an honest empty state (owner decision 2026-12-06)', () => {
  it('does not render the three placeholder flags or their always-on switches', () => {
    expect(FEATURE_FLAGS_PAGE).not.toContain('Pre-release modules in catalog');
    expect(FEATURE_FLAGS_PAGE).not.toContain('Dev console in MCP dashboard');
    expect(FEATURE_FLAGS_PAGE).not.toContain('License issuance test routes');
    expect(FEATURE_FLAGS_PAGE).not.toContain('<Switch');
  });

  it('says no feature flags are available', () => {
    expect(FEATURE_FLAGS_PAGE).toContain('No feature flags available');
  });
});
