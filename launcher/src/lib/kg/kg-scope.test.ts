// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from 'vitest';
import type { KgSyncView } from '$lib/types/launcher';
import type { KgCollectionAccess } from '$lib/types/project-state';
import {
  currentOption,
  emptyState,
  optionBody,
  projectRows,
  sharedCollections,
  showOptions,
  statusNote,
  statusRow,
  unclaimedCollections,
} from './kg-scope';

const col = (name: string, over: Partial<KgCollectionAccess> = {}): KgCollectionAccess => ({
  name,
  access: 'none',
  is_shared: false,
  node_count: 1,
  counted_at: null,
  owner_project_id: null,
  kind: 'other',
  ...over,
});
const NOW = Date.parse('2026-12-23T12:00:00Z');
const sync = (over: Partial<KgSyncView> = {}): KgSyncView =>
  ({
    project_id: 'p1',
    status: 'success',
    finished_at_iso: '2026-12-23T10:00:00Z',
    kg_failed: 0,
    docs_failed: 0,
    error_message: null,
    ...over,
  }) as KgSyncView;

const shared = col('Shared_KnowledgeGraph', { access: 'write', is_shared: true, kind: 'shared', owner_project_id: 'root', node_count: 57 });
const shopDocs = col('My_shop_Development', { access: 'write', kind: 'docs', owner_project_id: 'p1', node_count: 34 });
const shopNotes = col('My_shop_KnowledgeGraph', { access: 'write', kind: 'knowledge', owner_project_id: 'p1', node_count: 128 });
const shopDiagrams = col('My_shop_Diagrams', { access: 'write', kind: 'diagrams', owner_project_id: 'p1' });
const travelNotes = col('Travel_app_KnowledgeGraph', { access: 'read', kind: 'knowledge', owner_project_id: 'p2', node_count: null });
const travelDocs = col('Travel_app_Development', { kind: 'docs', owner_project_id: 'p2' });
const leftover = col('Leftover_KnowledgeGraph');
const COLS = [shared, leftover, shopDocs, shopDiagrams, shopNotes, travelDocs, travelNotes];

const shop = { id: 'p1', name: 'my-shop' };
const travel = { id: 'p2', name: 'travel-app' };
const api = { id: 'p3', name: 'notes-api' };
const nameOf = (id: string) => [shop, travel, api].find((p) => p.id === id)?.name ?? id;

describe('showOptions', () => {
  it('lists own notes first, then docs, diagrams, shared and granted, in plain words', () => {
    expect(showOptions(COLS, shop, nameOf).map((o) => [o.key, o.label])).toEqual([
      ['notes', 'Notes of my-shop'],
      ['docs', 'Docs of my-shop'],
      ['My_shop_Diagrams', 'Diagrams of my-shop'],
      ['Shared_KnowledgeGraph', 'Shared notes (57, every project reads them)'],
      ['Travel_app_KnowledgeGraph', 'Notes of travel-app (my-shop can read them)'],
    ]);
  });
  it('a project with nothing stored opens on its own empty notes, not on the shared ones', () => {
    const options = showOptions(COLS, api, nameOf);
    const first = currentOption(options, null);
    expect(first).toMatchObject({ key: 'notes', label: 'Notes of notes-api', collection: null });
    expect(optionBody(first)).toBe('empty');
  });
  it('lists an unclaimed collection the project was granted, labelled as such', () => {
    const labels = showOptions([{ ...leftover, access: 'read' }], shop, nameOf).map((o) => o.label);
    expect(labels).toContain('Leftover_KnowledgeGraph (belongs to no project)');
  });
  it('the root project sees the shared notes once, as its own', () => {
    const options = showOptions([shared], { id: 'root', name: 'orchestrator' }, nameOf);
    expect(options.map((o) => o.collection?.name ?? null)).toEqual(['Shared_KnowledgeGraph', null]);
    expect(options[0].label).toContain('57, every project reads them');
  });
  it('does not write a count that was never measured', () => {
    expect(showOptions([{ ...shared, node_count: null }], shop, nameOf)[2].label).toBe(
      'Shared notes (every project reads them)',
    );
  });
});

describe('optionBody', () => {
  const body = (c: KgCollectionAccess | null, key = 'notes') => optionBody({ key, label: '', collection: c });
  it('tells stored, empty and unreadable apart', () => {
    expect(body(shopNotes)).toBe('notes');
    expect(body({ ...shopNotes, node_count: 0 })).toBe('empty');
    // Unknown is not zero.
    expect(body({ ...shopNotes, node_count: null })).toBe('notes');
    expect(body({ ...shopNotes, access: 'none' })).toBe('denied');
    // Re-sync KG cannot fill somebody else's collection.
    expect(body({ ...shared, node_count: 0 }, shared.name)).toBe('notes');
  });
});

describe('emptyState', () => {
  it('names the project and what is missing', () => {
    const o = (key: string) => ({ key, label: '', collection: null });
    expect(emptyState(o('notes'), 'notes-api', false).title).toBe('No notes stored for notes-api yet');
    expect(emptyState(o('docs'), 'notes-api', false).title).toBe('No docs stored for notes-api yet');
    expect(emptyState(o('notes'), 'notes-api', true).title).toBe('Reading the notes of notes-api…');
  });
});

describe('statusRow', () => {
  const values = (...a: Parameters<typeof statusRow>) => statusRow(...a).map((s) => s.value);
  it("counts the project's notes, not its docs", () => {
    expect(values(COLS, 'p1', sync(), NOW)).toEqual(['Synced', '128', '2 h ago']);
  });
  it('never synced, unknown and running', () => {
    expect(values(COLS, 'p3', null, NOW)).toEqual(['Not synced yet', '—', 'Never']);
    expect(values(null, 'p1', undefined, NOW)).toEqual(['—', '—', '—']);
    expect(values(COLS, 'p1', sync({ status: 'running', finished_at_iso: null }), NOW)).toEqual(['Syncing', '128', '—']);
  });
  it('explains a failure under the numbers, nothing else twice', () => {
    expect(statusNote(sync({ status: 'failed', error_message: 'boom' }))?.note).toBe('boom');
    expect(statusNote(sync())).toBeNull();
    expect(statusNote(null)).toBeNull();
  });
});

describe('All projects', () => {
  it('has one row per project, the never-synced one included', () => {
    const rows = projectRows([shop, travel, api], COLS, { p1: sync(), p2: undefined, p3: null }, 'p1', NOW);
    expect(rows.map((r) => [r.name, r.selected, r.state.value, r.notes, r.docs, r.lastSync])).toEqual([
      ['my-shop', true, 'Synced', '128', '34', '2 h ago'],
      ['travel-app', false, '—', '—', '1', null],
      ['notes-api', false, 'Not synced yet', null, null, null],
    ]);
  });
  it('keeps the shared notes and the unclaimed collections apart', () => {
    expect(sharedCollections(COLS)).toEqual([shared]);
    expect(unclaimedCollections(COLS)).toEqual([leftover]);
  });
});
