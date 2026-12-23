// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The Projects page's list view (GUI redesign 2026-12-04): a table with
// filters (name/path search, host type, bundle status) and a switch back to
// the cards. The filter rules are pure so they are unit-tested
// (`projects-list.test.ts`); the bundle verdict comes from `chipFor`, the
// same function the per-project chip renders, so the filter and the chip
// can never disagree.

import { chipFor, type BundleChip } from '$lib/bundle-staleness';
import type { BundleStalenessCensus } from '$lib/types/launcher';

export type ProjectsViewMode = 'table' | 'cards';
export type BundleFilter = 'all' | BundleChip['verdict'];

export interface ProjectListFilters {
  /** Matches the name or the folder path, case-insensitive, every word. */
  query: string;
  /** A host type (`base`, `mao`, `orchestrator_root`) or `all`. */
  host: string;
  bundle: BundleFilter;
}

export const EMPTY_FILTERS: ProjectListFilters = { query: '', host: 'all', bundle: 'all' };

export interface ListedProject {
  id: string;
  name: string;
  folder_path: string;
  host?: string;
}

export const BUNDLE_FILTER_OPTIONS: { value: BundleFilter; label: string }[] = [
  { value: 'all', label: 'Any bundle status' },
  { value: 'current', label: 'Bundle current' },
  { value: 'stale', label: 'Bundle stale' },
  { value: 'unknown', label: 'Not checked yet' },
];

const HOST_LABELS: Record<string, string> = {
  base: 'Base',
  mao: 'MAO',
  orchestrator_root: 'Orchestrator root',
};

/** Plain label of a host type; an unknown one is shown as it is. */
export function hostLabel(host: string | undefined): string {
  const h = host ?? 'base';
  return HOST_LABELS[h] ?? h;
}

/** The host types present in the list, in a stable order (known ones
 *  first), for the host filter's options. */
export function hostOptions(projects: readonly ListedProject[]): string[] {
  const present = new Set(projects.map((p) => p.host ?? 'base'));
  const known = Object.keys(HOST_LABELS).filter((h) => present.has(h));
  const other = [...present].filter((h) => !(h in HOST_LABELS)).sort();
  return [...known, ...other];
}

function norm(s: string): string {
  return s.toLowerCase().normalize('NFKD').replace(/[̀-ͯ]/g, '');
}

/** The projects that pass every filter, in their original order. */
export function filterProjects<T extends ListedProject>(
  projects: readonly T[],
  filters: ProjectListFilters,
  census: BundleStalenessCensus | null,
): T[] {
  const words = norm(filters.query).split(/\s+/).filter(Boolean);
  return projects.filter((p) => {
    if (words.length > 0) {
      const hay = norm(`${p.name} ${p.folder_path}`);
      if (!words.every((w) => hay.includes(w))) return false;
    }
    if (filters.host !== 'all' && (p.host ?? 'base') !== filters.host) return false;
    if (filters.bundle !== 'all' && chipFor(census, p.id).verdict !== filters.bundle) return false;
    return true;
  });
}

export function filtersActive(filters: ProjectListFilters): boolean {
  return filters.query.trim() !== '' || filters.host !== 'all' || filters.bundle !== 'all';
}

const VIEW_KEY = 'vct.projects.view';

/** The view the user last chose; the table by default. Storage errors
 *  (private mode, no window) fall back to the default. */
export function loadViewMode(storage: Pick<Storage, 'getItem'> | null | undefined): ProjectsViewMode {
  try {
    return storage?.getItem(VIEW_KEY) === 'cards' ? 'cards' : 'table';
  } catch {
    return 'table';
  }
}

export function saveViewMode(storage: Pick<Storage, 'setItem'> | null | undefined, mode: ProjectsViewMode): void {
  try {
    storage?.setItem(VIEW_KEY, mode);
  } catch {
    // Not persisted; the choice still holds for this visit.
  }
}
