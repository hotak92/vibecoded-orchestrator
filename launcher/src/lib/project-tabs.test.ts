// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import {
  BASIC_PROJECT_TABS,
  DEFAULT_PROJECT_TAB,
  isProjectTabVisible,
  projectSectionGroups,
  projectSettingsUrl,
  resolveActiveProjectTab,
  visibleProjectTabs,
  type ProjectTabId,
} from './project-tabs';
import { resolveSection } from './layout/section-nav';

const ALL: { id: ProjectTabId }[] = (
  [
    'identity',
    'secrets',
    'settings',
    'agents',
    'skills',
    'packs',
    'hooks',
    'permissions',
    'mcp',
    'access',
    'kg',
    'orchestrator_core',
  ] as ProjectTabId[]
).map((id) => ({ id }));

const basic = { advanced: false, isOrchestratorRoot: false };
const basicRoot = { advanced: false, isOrchestratorRoot: true };
const adv = { advanced: true, isOrchestratorRoot: false };
const advRoot = { advanced: true, isOrchestratorRoot: true };

describe('project tab visibility', () => {
  it('basic users see exactly Overview, Knowledge and code graph, Secrets and Settings', () => {
    expect(visibleProjectTabs(ALL, basic).map((t) => t.id).sort()).toEqual(['identity', 'kg', 'secrets', 'settings']);
    expect(BASIC_PROJECT_TABS).toEqual(['identity', 'kg', 'secrets', 'settings']);
    // Overview is where the page lands and falls back to: it leads.
    expect(BASIC_PROJECT_TABS[0]).toBe(DEFAULT_PROJECT_TAB);
  });

  it('the project memory tab is basic: visible with Advanced off and on', () => {
    expect(isProjectTabVisible('kg', basic)).toBe(true);
    expect(isProjectTabVisible('kg', basicRoot)).toBe(true);
    expect(isProjectTabVisible('kg', adv)).toBe(true);
    expect(resolveActiveProjectTab('kg', basic)).toBe('kg');
  });

  it('the orchestrator root adds nothing for a basic user', () => {
    expect(visibleProjectTabs(ALL, basicRoot).map((t) => t.id).sort()).toEqual(['identity', 'kg', 'secrets', 'settings']);
  });

  it('Advanced shows every tab except the root-only one on a normal project', () => {
    const ids = visibleProjectTabs(ALL, adv).map((t) => t.id);
    expect(ids).toHaveLength(ALL.length - 1);
    expect(ids).not.toContain('orchestrator_core');
  });

  it('Advanced on the orchestrator root shows every tab, in the declared order', () => {
    expect(visibleProjectTabs(ALL, advRoot)).toEqual(ALL);
  });

  it('a technical tab is hidden without Advanced and shown with it', () => {
    expect(isProjectTabVisible('hooks', basic)).toBe(false);
    expect(isProjectTabVisible('hooks', adv)).toBe(true);
  });
});

describe('resolveActiveProjectTab', () => {
  it('keeps a visible choice', () => {
    expect(resolveActiveProjectTab('settings', basic)).toBe('settings');
    expect(resolveActiveProjectTab('agents', adv)).toBe('agents');
  });

  it('falls back to Overview when Advanced is turned off on a technical tab', () => {
    expect(resolveActiveProjectTab('agents', basic)).toBe(DEFAULT_PROJECT_TAB);
    expect(DEFAULT_PROJECT_TAB).toBe('identity');
  });

  it('falls back to Overview for the root-only tab on a normal project', () => {
    expect(resolveActiveProjectTab('orchestrator_core', adv)).toBe('identity');
    expect(resolveActiveProjectTab('orchestrator_core', advRoot)).toBe('orchestrator_core');
  });
});

describe('projectSettingsUrl (old /project/<id>/settings redirect target)', () => {
  it('opens the Settings section of the project page', () => {
    expect(projectSettingsUrl('abc123')).toBe('/project/abc123?section=settings');
  });
  it('keeps other query parameters and overrides a stale section', () => {
    expect(projectSettingsUrl('abc', '?from=docs&section=agents')).toBe('/project/abc?from=docs&section=settings');
  });
  it('encodes an id with unsafe characters', () => {
    expect(projectSettingsUrl('a b/c')).toBe('/project/a%20b%2Fc?section=settings');
  });
});

describe('projectSectionGroups (left menu)', () => {
  const LABELLED = ALL.map((t) => ({ ...t, label: t.id.toUpperCase() }));
  const ids = (g: ReturnType<typeof projectSectionGroups>) => g.map((x) => x.items.map((i) => i.id));

  it('basic: one "Project" group with Overview, Knowledge, Secrets, Settings and no Advanced group', () => {
    const g = projectSectionGroups(LABELLED, basic);
    expect(g.map((x) => x.label)).toEqual(['Project']);
    expect(ids(g)).toEqual([['identity', 'kg', 'secrets', 'settings']]);
  });

  it('the basic entries keep their order whatever order the page declares', () => {
    const g = projectSectionGroups([...LABELLED].reverse(), adv);
    expect(g[0].items.map((i) => i.id)).toEqual(['identity', 'kg', 'secrets', 'settings']);
  });

  it('Advanced: the technical tabs in a purple group, each entry marked advanced', () => {
    const g = projectSectionGroups(LABELLED, adv);
    expect(g[1].label).toBe('Advanced');
    expect(g[1].advanced).toBe(true);
    expect(g[1].items.every((i) => i.advanced === true)).toBe(true);
    expect(g[1].items.map((i) => i.id)).toEqual(['agents', 'skills', 'packs', 'hooks', 'permissions', 'mcp', 'access']);
    // The project memory is not a technical section: it stays under "Project".
    expect(g[0].items.map((i) => i.id)).toContain('kg');
    expect(g[0].items.some((i) => i.advanced)).toBe(false);
  });

  it('the root-only tab is listed only on the orchestrator root with Advanced on', () => {
    expect(ids(projectSectionGroups(LABELLED, adv)).flat()).not.toContain('orchestrator_core');
    expect(ids(projectSectionGroups(LABELLED, advRoot)).flat()).toContain('orchestrator_core');
    expect(ids(projectSectionGroups(LABELLED, basicRoot)).flat()).not.toContain('orchestrator_core');
  });

  it('a hidden section falls back to Overview, the first entry, whatever order the page declares', () => {
    const reversed = [...LABELLED].reverse();
    const g = projectSectionGroups(reversed, basic);
    expect(g[0].items[0].id).toBe(DEFAULT_PROJECT_TAB);
    expect(resolveSection(g, 'agents')).toBe(DEFAULT_PROJECT_TAB);
    expect(resolveSection(g, 'secrets')).toBe('secrets');
    expect(resolveSection(projectSectionGroups(LABELLED, adv), 'orchestrator_core')).toBe(DEFAULT_PROJECT_TAB);
  });
});
