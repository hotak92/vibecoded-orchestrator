// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import type { KgCollectionAccess, KgNode } from '$lib/types/project-state';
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
  kanbanColumns,
  NO_TAGS,
  OTHER_TAGS,
  withDistinctTags,
  collectionForProject,
  kgServerTagFilter,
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
  type Col = Parameters<typeof defaultCollection>[0][number];
  const col = (name: string, over: Partial<Col> = {}): Col => ({
    name, access: 'write', is_shared: false, node_count: 1, counted_at: null, owner_project_id: null, kind: 'other', ...over,
  });
  const shared = col('Shared_KnowledgeGraph', { is_shared: true, kind: 'shared', owner_project_id: 'root' });
  const docs = col('My_shop_Development', { owner_project_id: 'p1', kind: 'docs' });
  const notes = col('My_shop_KnowledgeGraph', { owner_project_id: 'p1', kind: 'knowledge' });

  it('opens on the notes, not on the docs that sort before them', () => {
    // The backend's order: shared first, then by name.
    expect(defaultCollection([shared, docs, notes], 'p1')).toBe('My_shop_KnowledgeGraph');
  });
  it('never falls back to the shared notes, the docs or a granted collection', () => {
    const granted = col('Travel_app_KnowledgeGraph', { access: 'read', owner_project_id: 'p2', kind: 'knowledge' });
    expect(defaultCollection([shared, docs, granted], 'p1')).toBeNull();
    expect(defaultCollection([], 'p1')).toBeNull();
  });
  it("the orchestrator root's own notes are the shared ones", () => {
    expect(defaultCollection([shared, docs, notes], 'root')).toBe('Shared_KnowledgeGraph');
  });
});

describe('accessLabel', () => {
  it('names shared, per-project and private notes', () => {
    expect(accessLabel(A)).toBe('shared');
    expect(accessLabel(B)).toBe('1 project');
    expect(accessLabel(C)).toBe('private');
  });
});

describe('kanbanColumns', () => {
  const ns = [
    node({ title: 'a', node_type: 'concept', tags: ['kg', 'hooks'] }),
    node({ title: 'b', node_type: 'concept', tags: [] }),
    node({ title: 'c', node_type: 'tool', tags: ['kg'] }),
  ];
  it('by type: one column per type, the most used first', () => {
    expect(kanbanColumns(ns, 'type').map((c) => [c.key, c.nodes.length])).toEqual([['concept', 2], ['tool', 1]]);
  });
  it('by status keeps the fixed status board', () => {
    expect(kanbanColumns(ns, 'status').map((c) => c.key)).toEqual(['active', 'idea', 'deprecated', 'archived', NO_STATUS]);
  });
  it('by tag: a note sits in each of its tag columns; untagged notes get their own column', () => {
    const cols = kanbanColumns(ns, 'tag');
    expect(cols.map((c) => [c.key, c.nodes.map((n) => n.title)])).toEqual([
      ['kg', ['a', 'c']],
      ['hooks', ['a']],
      [NO_TAGS, ['b']],
    ]);
  });
  it('F1: a note repeating a tag counts once and sits once in that column', () => {
    const rep = [node({ title: 'r', tags: ['vco', 'hooks', 'vco'] }), node({ title: 's', tags: ['hooks'] })];
    const cols = kanbanColumns(rep, 'tag');
    expect(cols.map((c) => [c.key, c.nodes.map((n) => n.title)])).toEqual([
      ['hooks', ['r', 's']],
      ['vco', ['r']],
    ]);
  });
  it('by tag: tags beyond the top columns share one column', () => {
    const many = Array.from({ length: 10 }, (_, i) => node({ title: `n${i}`, tags: [`t${i}`] }));
    const cols = kanbanColumns(many, 'tag');
    expect(cols.length).toBe(9);
    expect(cols[8].key).toBe(OTHER_TAGS);
    expect(cols[8].nodes.length).toBe(2);
  });
});

describe('withDistinctTags (F1)', () => {
  it('drops repeated tags, keeping the first-seen order', () => {
    expect(withDistinctTags(node({ title: 'r', tags: ['vco', 'hooks', 'vco'] })).tags).toEqual(['vco', 'hooks']);
  });
  it('returns the same row when nothing repeats', () => {
    const n = node({ title: 'n', tags: ['a', 'b'] });
    expect(withDistinctTags(n)).toBe(n);
  });
  it('gives a row without tags an empty list', () => {
    expect(withDistinctTags({ ...node({ title: 'x' }), tags: undefined as unknown as string[] }).tags).toEqual([]);
  });
});

describe('collectionForProject (M6)', () => {
  const b = { projectId: 'p1', collection: 'P1_KG' };
  it('shows the browsed collection in the project it was picked in', () => {
    expect(collectionForProject(b, 'p1')).toBe('P1_KG');
  });
  it('shows nothing after a project switch, or with nothing browsed', () => {
    expect(collectionForProject(b, 'p2')).toBeNull();
    expect(collectionForProject(b, null)).toBeNull();
    expect(collectionForProject(null, 'p1')).toBeNull();
  });
});

describe('kgServerTagFilter (F5)', () => {
  it('sends the tag to the backend when the collection was truncated', () => {
    expect(kgServerTagFilter(true, 'vco')).toEqual(['vco']);
  });
  it('filters locally when everything is loaded or no tag is picked', () => {
    expect(kgServerTagFilter(false, 'vco')).toBeNull();
    expect(kgServerTagFilter(true, '')).toBeNull();
  });
});
