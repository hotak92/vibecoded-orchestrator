// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import type { BundleStalenessCensus, BundleStalenessProject } from '$lib/types/launcher';
import {
  EMPTY_FILTERS,
  filterProjects,
  filtersActive,
  hostLabel,
  hostOptions,
  loadViewMode,
  saveViewMode,
} from './projects-list';

const P = [
  { id: 'a', name: 'Arzilli Ticketing', folder_path: 'C:/work/arzilli', host: 'base' },
  { id: 'b', name: 'Relais Villa', folder_path: '/home/me/sites/relais', host: 'base' },
  { id: 'c', name: 'Orchestrator', folder_path: '/opt/vco', host: 'orchestrator_root' },
  { id: 'd', name: 'Città Team', folder_path: '/srv/mao-team', host: 'mao' },
];

function row(id: string, verdict: BundleStalenessProject['verdict']): BundleStalenessProject {
  return {
    id,
    name: id,
    folder: id,
    verdict,
    reason: verdict === 'current' ? 'noop' : verdict === 'stale' ? 'files_changed' : 'engine_error',
    changed_files: verdict === 'stale' ? ['x'] : [],
    user_modified: 0,
  };
}

const CENSUS = {
  determined: true,
  error: null,
  registry: 'launcher.db',
  running_version: '0.2.106',
  projects: [row('a', 'current'), row('b', 'stale'), row('c', 'unknown')],
  summary: { current: 1, stale: 1, unknown: 1 },
  remedy_gui: null,
  remedy_cli: null,
} as unknown as BundleStalenessCensus;

const ids = (xs: { id: string }[]) => xs.map((x) => x.id);

describe('filterProjects', () => {
  it('no filter keeps every project in order', () => {
    expect(ids(filterProjects(P, EMPTY_FILTERS, CENSUS))).toEqual(['a', 'b', 'c', 'd']);
  });
  it('search matches name or path, every word, case- and accent-insensitive', () => {
    expect(ids(filterProjects(P, { ...EMPTY_FILTERS, query: 'relais' }, CENSUS))).toEqual(['b']);
    expect(ids(filterProjects(P, { ...EMPTY_FILTERS, query: 'SITES villa' }, CENSUS))).toEqual(['b']);
    expect(ids(filterProjects(P, { ...EMPTY_FILTERS, query: 'citta' }, CENSUS))).toEqual(['d']);
    expect(ids(filterProjects(P, { ...EMPTY_FILTERS, query: 'opt/vco' }, CENSUS))).toEqual(['c']);
    expect(filterProjects(P, { ...EMPTY_FILTERS, query: 'nothing' }, CENSUS)).toEqual([]);
  });
  it('host filter', () => {
    expect(ids(filterProjects(P, { ...EMPTY_FILTERS, host: 'base' }, CENSUS))).toEqual(['a', 'b']);
    expect(ids(filterProjects(P, { ...EMPTY_FILTERS, host: 'mao' }, CENSUS))).toEqual(['d']);
  });
  it('a project without a host counts as base', () => {
    const noHost = [{ id: 'z', name: 'Z', folder_path: '/z' }];
    expect(ids(filterProjects(noHost, { ...EMPTY_FILTERS, host: 'base' }, null))).toEqual(['z']);
  });
  it('bundle filter follows the chip verdict; a project missing from the census is "not checked"', () => {
    expect(ids(filterProjects(P, { ...EMPTY_FILTERS, bundle: 'current' }, CENSUS))).toEqual(['a']);
    expect(ids(filterProjects(P, { ...EMPTY_FILTERS, bundle: 'stale' }, CENSUS))).toEqual(['b']);
    expect(ids(filterProjects(P, { ...EMPTY_FILTERS, bundle: 'unknown' }, CENSUS))).toEqual(['c', 'd']);
  });
  it('with no census every project is "not checked", none current', () => {
    expect(filterProjects(P, { ...EMPTY_FILTERS, bundle: 'current' }, null)).toEqual([]);
    expect(ids(filterProjects(P, { ...EMPTY_FILTERS, bundle: 'unknown' }, null))).toEqual(['a', 'b', 'c', 'd']);
  });
  it('filters combine', () => {
    expect(ids(filterProjects(P, { query: 'a', host: 'base', bundle: 'stale' }, CENSUS))).toEqual(['b']);
  });
});

describe('filtersActive', () => {
  it('is false only for the empty filters', () => {
    expect(filtersActive(EMPTY_FILTERS)).toBe(false);
    expect(filtersActive({ ...EMPTY_FILTERS, query: '  ' })).toBe(false);
    expect(filtersActive({ ...EMPTY_FILTERS, query: 'x' })).toBe(true);
    expect(filtersActive({ ...EMPTY_FILTERS, host: 'mao' })).toBe(true);
    expect(filtersActive({ ...EMPTY_FILTERS, bundle: 'stale' })).toBe(true);
  });
});

describe('hosts', () => {
  it('labels the known host types in plain words', () => {
    expect(hostLabel('base')).toBe('Base');
    expect(hostLabel('orchestrator_root')).toBe('Orchestrator root');
    expect(hostLabel(undefined)).toBe('Base');
    expect(hostLabel('other')).toBe('other');
  });
  it('offers only the hosts present, known ones first', () => {
    expect(hostOptions(P)).toEqual(['base', 'mao', 'orchestrator_root']);
    expect(hostOptions([{ id: 'x', name: 'x', folder_path: 'x', host: 'zzz' }, P[0]])).toEqual(['base', 'zzz']);
  });
});

describe('view mode persistence', () => {
  it('defaults to the table and remembers cards', () => {
    const store = new Map<string, string>();
    const s = { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => void store.set(k, v) };
    expect(loadViewMode(s)).toBe('table');
    saveViewMode(s, 'cards');
    expect(loadViewMode(s)).toBe('cards');
    saveViewMode(s, 'table');
    expect(loadViewMode(s)).toBe('table');
  });
  it('a storage that throws or is missing falls back to the table without throwing', () => {
    const bad = {
      getItem: () => {
        throw new Error('denied');
      },
      setItem: () => {
        throw new Error('denied');
      },
    };
    expect(loadViewMode(bad)).toBe('table');
    expect(() => saveViewMode(bad, 'cards')).not.toThrow();
    expect(loadViewMode(null)).toBe('table');
  });
});
