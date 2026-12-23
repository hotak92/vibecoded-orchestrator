// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "All projects" on the Modules page: which projects a module is on in.

import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  installedOnComputer,
  moduleIdsNeedingEnableState,
  resolveModuleUsage,
  type ProjectModuleReads,
} from '$lib/module-per-project-display';
import { loadProjectModuleReads } from '$lib/stores/modules';
import type { ModuleEnableState } from '$lib/module-enable';
import type { ModuleCatalogEntry, ModuleInstallRow } from '$lib/types/launcher';

const PROJECTS = [
  { id: 'a', name: 'my-shop' },
  { id: 'b', name: 'travel-app' },
  { id: 'c', name: 'notes-api' },
];

function entry(over: Record<string, unknown> = {}): ModuleCatalogEntry {
  return { id: 'm', name: 'M', kind: 'installed', install_scope: 'per_project', ...over } as ModuleCatalogEntry;
}
function row(over: Partial<ModuleInstallRow> = {}): ModuleInstallRow {
  return { module_id: 'm', status: 'installed', enabled: true, ...over } as ModuleInstallRow;
}
function cascade(effective: boolean, lock_reason: string | null = null): ModuleEnableState {
  return { explicit: null, global_default: null, effective, source: 'system_default', lock_reason };
}
function reads(rows: ModuleInstallRow[] | null, enable: ProjectModuleReads['enable'] = {}): ProjectModuleReads {
  return { rows, enable };
}
/** `{ on: ['my-shop'], ... }` */
function named(u: ReturnType<typeof resolveModuleUsage>) {
  return Object.fromEntries(u.groups.map((g) => [g.state, g.projects.map((p) => p.name)]));
}

afterEach(() => vi.restoreAllMocks());

describe('resolveModuleUsage', () => {
  it('names the projects of a module installed project by project', () => {
    const u = resolveModuleUsage(entry(), PROJECTS, {
      a: reads([row()]),
      b: reads([row({ enabled: false })]),
      c: reads([]),
    });
    expect(u.summary).toBe('Installed project by project.');
    expect(named(u)).toEqual({ on: ['my-shop'], off: ['travel-app'] });
    expect(u.onNowhere).toBe(false);
  });

  it('separates installs that are running from those that need repair', () => {
    const u = resolveModuleUsage(entry(), PROJECTS, {
      a: reads([row({ status: 'error' })]),
      b: reads([row({ status: 'installing' })]),
      c: reads([row({ status: 'broken' })]),
    });
    expect(named(u)).toEqual({ installing: ['travel-app'], broken: ['my-shop', 'notes-api'] });
  });

  it('reads a global module from the enable cascade, never from install rows', () => {
    const u = resolveModuleUsage(entry({ install_scope: 'global' }), PROJECTS, {
      a: reads([row({ enabled: false })], { m: cascade(true) }),
      b: reads([row()], { m: cascade(false) }),
      c: reads([], { m: cascade(true) }),
    });
    expect(u.summary).toBe('Installed once for this computer.');
    expect(named(u)).toEqual({ on: ['my-shop', 'notes-api'], off: ['travel-app'] });
  });

  it('shows a locked module as off, with the reason', () => {
    const u = resolveModuleUsage(entry({ install_scope: 'global' }), [PROJECTS[0]], {
      a: reads([], { m: cascade(true, 'Locked for now.') }),
    });
    expect(named(u)).toEqual({ off: ['my-shop'] });
    expect(u.lockReason).toBe('Locked for now.');
    expect(u.onNowhere).toBe(true);
  });

  it('says "could not check" for a failed read, never "not installed" or "off"', () => {
    const one = resolveModuleUsage(entry(), PROJECTS, { a: reads([row()]), b: reads(null) });
    expect(named(one)).toEqual({ on: ['my-shop'], unknown: ['travel-app', 'notes-api'] });
    const none = resolveModuleUsage(entry({ kind: 'available' }), [PROJECTS[0]], { a: reads(null) });
    expect(none.summary).toBe('Not installed in the projects that could be checked.');
    const global = resolveModuleUsage(entry({ install_scope: 'global' }), [PROJECTS[0]], { a: reads([]) });
    expect(named(global)).toEqual({ unknown: ['my-shop'] });
  });

  it('has a plain sentence where there are no projects to name', () => {
    const summary = (over: Record<string, unknown>) =>
      resolveModuleUsage(entry(over), PROJECTS, { a: reads([]), b: reads([]), c: reads([]) }).summary;
    expect(summary({ kind: 'available' })).toBe('Not installed in any project.');
    expect(summary({ kind: 'available', install_scope: 'global' })).toBe('Not installed on this computer.');
    expect(summary({ kind: 'broken', install_scope: 'global' })).toContain('needs repair');
    expect(summary({ kind: 'bundled' })).toContain('every project');
    expect(summary({ kind: 'subcomponent' })).toContain('every project');
    expect(summary({ kind: 'coming_soon' })).toContain('not released yet');
  });
});

describe('catalog helpers', () => {
  it('asks for the cascade only of global modules that are installed', () => {
    expect(
      moduleIdsNeedingEnableState([
        entry({ id: 'g', install_scope: 'global' }),
        entry({ id: 'g-none', install_scope: 'global', kind: 'available' }),
        entry({ id: 'p' }),
        entry({ id: 'shipped', install_scope: 'global', kind: 'bundled' }),
      ]),
    ).toEqual(['g']);
  });

  it('counts a broken install as installed, an available module not', () => {
    expect(installedOnComputer(entry({ kind: 'broken' }))).toBe(true);
    expect(installedOnComputer(entry({ kind: 'available' }))).toBe(false);
  });
});

describe('loadProjectModuleReads', () => {
  it('keeps the other projects when one read fails', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const call = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'list_installed_modules') {
        if (args?.projectId === 'b') throw new Error('locked');
        return [row()];
      }
      if (args?.projectId === 'a') throw new Error('locked');
      return cascade(true);
    });
    const out = await loadProjectModuleReads(call as never, ['a', 'b'], ['g']);
    expect(out.a).toEqual({ rows: [row()], enable: {} });
    expect(out.b).toEqual({ rows: null, enable: { g: cascade(true) } });
    expect(call).toHaveBeenCalledTimes(4);
  });
});
