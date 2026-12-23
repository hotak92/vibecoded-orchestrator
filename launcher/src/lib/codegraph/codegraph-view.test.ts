// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import {
  EMPTY_CODEGRAPH_FILTERS,
  filterCodegraphs,
  totalEntities,
  type CodegraphProjectSummary,
} from './codegraph-view';

function row(p: Partial<CodegraphProjectSummary> & { project_name: string }): CodegraphProjectSummary {
  return {
    prefix: p.project_name.replace(/\W/g, ''),
    module_count: 1,
    class_count: 1,
    function_count: 1,
    api_count: 0,
    interaction_count: 0,
    counted_at: null,
    access: 'read',
    ...p,
  };
}

const shop = row({ project_name: 'demo-shop', access: 'write', function_count: 50, api_count: 4 });
const portal = row({ project_name: 'Client portal', prefix: 'ClientPortal', interaction_count: 2 });
const old = row({ project_name: 'archive', access: 'none', module_count: null });
const ALL = [shop, portal, old];

describe('totalEntities', () => {
  it('sums the five counts, or null when one was never counted', () => {
    expect(totalEntities(shop)).toBe(1 + 1 + 50 + 4 + 0);
    expect(totalEntities(old)).toBeNull();
  });
});

describe('filterCodegraphs', () => {
  it('sorts by name by default, case-insensitively', () => {
    expect(filterCodegraphs(ALL, EMPTY_CODEGRAPH_FILTERS).map((r) => r.project_name)).toEqual([
      'archive',
      'Client portal',
      'demo-shop',
    ]);
  });
  it('matches the text against the name or the prefix', () => {
    expect(filterCodegraphs(ALL, { ...EMPTY_CODEGRAPH_FILTERS, text: 'clientpor' })).toEqual([portal]);
    expect(filterCodegraphs(ALL, { ...EMPTY_CODEGRAPH_FILTERS, text: 'SHOP' })).toEqual([shop]);
  });
  it('filters by access, APIs and interactions', () => {
    expect(filterCodegraphs(ALL, { ...EMPTY_CODEGRAPH_FILTERS, access: 'write' })).toEqual([shop]);
    expect(filterCodegraphs(ALL, { ...EMPTY_CODEGRAPH_FILTERS, withApis: true })).toEqual([shop]);
    expect(filterCodegraphs(ALL, { ...EMPTY_CODEGRAPH_FILTERS, withInteractions: true })).toEqual([portal]);
  });
  it('size sort puts the largest first and uncounted last', () => {
    expect(filterCodegraphs(ALL, { ...EMPTY_CODEGRAPH_FILTERS, sort: 'size' }).map((r) => r.project_name)).toEqual([
      'demo-shop',
      'Client portal',
      'archive',
    ]);
  });
  it('does not mutate its input and handles an empty list', () => {
    const copy = [...ALL];
    filterCodegraphs(ALL, { ...EMPTY_CODEGRAPH_FILTERS, sort: 'size' });
    expect(ALL).toEqual(copy);
    expect(filterCodegraphs([], EMPTY_CODEGRAPH_FILTERS)).toEqual([]);
  });
});
