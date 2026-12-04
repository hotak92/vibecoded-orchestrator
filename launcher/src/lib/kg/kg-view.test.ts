// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import type { KgNode } from '$lib/types/project-state';
import {
  EMPTY_KG_FILTERS,
  NO_DATE,
  NO_STATUS,
  accessLabel,
  defaultCollection,
  distinctGrantees,
  distinctStatuses,
  distinctTags,
  filterKgNodes,
  formatUpdated,
  groupByMonth,
  groupByStatus,
  sortByUpdated,
  statusOf,
} from './kg-view';

function node(p: Partial<KgNode> & { title: string }): KgNode {
  return {
    id: p.title,
    node_type: 'concept',
    tags: [],
    collection: 'C',
    excerpt: '',
    file_path: null,
    ...p,
  };
}

const A = node({ title: 'Alpha', status: 'active', tags: ['kg', 'search'], updated_at: '2026-11-28T10:00:00Z', cross_project_access: ['*'] });
const B = node({ title: 'Beta', node_type: 'tool', status: 'Idea', tags: ['hub'], updated_at: '2026-12-02T09:00:00Z', cross_project_access: ['p2'] });
const C = node({ title: 'Gamma', status: null, excerpt: 'raft workaround', updated_at: '2026-11-11T00:00:00Z' });
const D = node({ title: 'Delta', status: 'archived' });
const ALL = [A, B, C, D];

describe('statusOf', () => {
  it('lower-cases a status and files a missing one under NO_STATUS', () => {
    expect(statusOf(B)).toBe('idea');
    expect(statusOf(C)).toBe(NO_STATUS);
    expect(statusOf(node({ title: 'x', status: '  ' }))).toBe(NO_STATUS);
    expect(statusOf(node({ title: 'x' }))).toBe(NO_STATUS);
  });
});

describe('filterKgNodes', () => {
  it('returns everything with no filter', () => {
    expect(filterKgNodes(ALL, EMPTY_KG_FILTERS)).toHaveLength(4);
  });
  it('filters by type, tag and status', () => {
    expect(filterKgNodes(ALL, { ...EMPTY_KG_FILTERS, type: 'tool' })).toEqual([B]);
    expect(filterKgNodes(ALL, { ...EMPTY_KG_FILTERS, tag: 'kg' })).toEqual([A]);
    expect(filterKgNodes(ALL, { ...EMPTY_KG_FILTERS, status: 'idea' })).toEqual([B]);
    expect(filterKgNodes(ALL, { ...EMPTY_KG_FILTERS, status: NO_STATUS })).toEqual([C]);
  });
  it('matches every text word against title, excerpt and tags', () => {
    expect(filterKgNodes(ALL, { ...EMPTY_KG_FILTERS, text: 'RAFT gamma' })).toEqual([C]);
    expect(filterKgNodes(ALL, { ...EMPTY_KG_FILTERS, text: 'search' })).toEqual([A]);
    expect(filterKgNodes(ALL, { ...EMPTY_KG_FILTERS, text: 'nothing-like-this' })).toEqual([]);
  });
  it('shared only keeps notes with any grant', () => {
    expect(filterKgNodes(ALL, { ...EMPTY_KG_FILTERS, sharedOnly: true })).toEqual([A, B]);
  });
  it('project filter: * means shared with all; an id also matches *', () => {
    expect(filterKgNodes(ALL, { ...EMPTY_KG_FILTERS, project: '*' })).toEqual([A]);
    expect(filterKgNodes(ALL, { ...EMPTY_KG_FILTERS, project: 'p2' })).toEqual([A, B]);
    expect(filterKgNodes(ALL, { ...EMPTY_KG_FILTERS, project: 'p9' })).toEqual([A]);
  });
});

describe('distinct values', () => {
  it('statuses list the known ones in order, then NO_STATUS', () => {
    expect(distinctStatuses(ALL)).toEqual(['active', 'idea', 'archived', NO_STATUS]);
  });
  it('tags are sorted and unique; grantees exclude *', () => {
    expect(distinctTags(ALL)).toEqual(['hub', 'kg', 'search']);
    expect(distinctGrantees(ALL)).toEqual(['p2']);
  });
});

describe('groupByStatus', () => {
  it('always shows the four known columns and adds NO_STATUS only when needed', () => {
    const cols = groupByStatus(ALL);
    expect(cols.map((c) => c.status)).toEqual(['active', 'idea', 'deprecated', 'archived', NO_STATUS]);
    expect(cols[2].nodes).toEqual([]);
    expect(groupByStatus([A]).map((c) => c.status)).toEqual(['active', 'idea', 'deprecated', 'archived']);
  });
  it('keeps an unknown status as its own column', () => {
    const cols = groupByStatus([node({ title: 'x', status: 'draft' })]);
    expect(cols.map((c) => c.status)).toContain('draft');
  });
  it('handles an empty list', () => {
    expect(groupByStatus([]).every((c) => c.nodes.length === 0)).toBe(true);
  });
});

describe('dates', () => {
  it('sorts newest first with undated notes last', () => {
    expect(sortByUpdated(ALL).map((n) => n.title)).toEqual(['Beta', 'Alpha', 'Gamma', 'Delta']);
  });
  it('groups by month, newest first, undated in a final group', () => {
    const g = groupByMonth(ALL);
    expect(g.map((x) => x.key)).toEqual(['2026-12', '2026-11', NO_DATE]);
    expect(g[1].nodes.map((n) => n.title)).toEqual(['Alpha', 'Gamma']);
    expect(g[0].label).toBe('December 2026');
  });
  it('treats an unparseable date as undated', () => {
    const bad = node({ title: 'bad', updated_at: 'not a date' });
    expect(formatUpdated(bad)).toBe('-');
    expect(groupByMonth([bad])[0].key).toBe(NO_DATE);
    expect(formatUpdated(A)).toBe('28 Nov 2026');
  });
});

describe('defaultCollection', () => {
  const col = (name: string, access: string, is_shared = false) => ({ name, access, is_shared, node_count: 1, counted_at: null });
  it('prefers the writable non-shared collection, then any readable one', () => {
    expect(defaultCollection([col('S', 'write', true), col('Own', 'write'), col('R', 'read')])).toBe('Own');
    expect(defaultCollection([col('N', 'none'), col('R', 'read')])).toBe('R');
    expect(defaultCollection([col('N', 'none')])).toBeNull();
    expect(defaultCollection([])).toBeNull();
  });
});

describe('accessLabel', () => {
  it('names shared, per-project and private notes', () => {
    expect(accessLabel(A)).toBe('shared');
    expect(accessLabel(B)).toBe('1 project');
    expect(accessLabel(C)).toBe('private');
  });
});
