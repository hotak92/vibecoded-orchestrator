// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Pure rules behind the Code Graph page's views (Cards, List, Table) and
// its always-visible filters. Kept free of Svelte and Tauri so they are
// unit-tested (`codegraph-view.test.ts`); the page only renders.

import type { ViewIcon } from '$lib/layout/view-icons';
import { sumCounts } from '$lib/kg/count-display';

/** One project's code graph, as `codegraph_list_projects` returns it. */
export interface CodegraphProjectSummary {
  project_name: string;
  prefix: string;
  /** v0.2.105 lazy-load counts: null = never counted (render "—"). */
  module_count: number | null;
  class_count: number | null;
  function_count: number | null;
  api_count: number | null;
  interaction_count: number | null;
  /** Epoch-ms moment the newest count was measured. */
  counted_at: number | null;
  access: 'read' | 'write' | 'none';
  /** The registered project this code graph belongs to; `project_name` is
   *  then its real name. Null when no project claims the prefix. */
  owner_project_id?: string | null;
}

export type CodegraphViewId = 'cards' | 'list' | 'table';

export const CODEGRAPH_VIEWS: { id: CodegraphViewId; label: string; icon: ViewIcon; hint: string }[] = [
  { id: 'cards', label: 'Cards', icon: 'cards', hint: 'Cards: one tile per project' },
  { id: 'list', label: 'List', icon: 'list', hint: 'List: one project per row' },
  { id: 'table', label: 'Table', icon: 'table', hint: 'Table: projects with their numbers' },
];

export type CodegraphSort = 'name' | 'size';

export interface CodegraphFilters {
  /** Matches the project name or the class prefix (case-insensitive). */
  text: string;
  /** '' = all; otherwise only this access level. */
  access: '' | 'read' | 'write' | 'none';
  /** Only code graphs with at least one API endpoint. */
  withApis: boolean;
  /** Only code graphs with at least one cross-service interaction. */
  withInteractions: boolean;
  sort: CodegraphSort;
}

export const EMPTY_CODEGRAPH_FILTERS: CodegraphFilters = {
  text: '',
  access: '',
  withApis: false,
  withInteractions: false,
  sort: 'name',
};

/** The five counts of one code graph. */
export type CodegraphCounts = Pick<
  CodegraphProjectSummary,
  'module_count' | 'class_count' | 'function_count' | 'api_count' | 'interaction_count'
>;

/** What the filters look at. `access` is null on a project without a code
 *  graph: there is nothing to have access to. */
export type FilterableCodegraph = CodegraphCounts &
  Pick<CodegraphProjectSummary, 'project_name' | 'prefix'> & {
    access: CodegraphProjectSummary['access'] | null;
  };

/** Total entities of one code graph; null when any class was never counted. */
export function totalEntities(s: CodegraphCounts): number | null {
  return sumCounts([s.module_count, s.class_count, s.function_count, s.api_count, s.interaction_count]);
}

/** Summaries matching the filters, sorted by name or by size (largest
 *  first; uncounted ones last, then by name). */
export function filterCodegraphs<T extends FilterableCodegraph>(
  rows: readonly T[],
  f: CodegraphFilters,
): T[] {
  const q = f.text.trim().toLowerCase();
  const out = rows.filter((s) => {
    if (f.access && s.access !== f.access) return false;
    if (f.withApis && !((s.api_count ?? 0) > 0)) return false;
    if (f.withInteractions && !((s.interaction_count ?? 0) > 0)) return false;
    if (q && !s.project_name.toLowerCase().includes(q) && !s.prefix.toLowerCase().includes(q)) return false;
    return true;
  });
  const byName = (a: T, b: T) =>
    a.project_name.localeCompare(b.project_name, undefined, { sensitivity: 'base' });
  if (f.sort === 'size') {
    return out.sort((a, b) => {
      const ta = totalEntities(a);
      const tb = totalEntities(b);
      if (ta !== null && tb !== null && ta !== tb) return tb - ta;
      if (ta === null && tb !== null) return 1;
      if (tb === null && ta !== null) return -1;
      return byName(a, b);
    });
  }
  return out.sort(byName);
}
