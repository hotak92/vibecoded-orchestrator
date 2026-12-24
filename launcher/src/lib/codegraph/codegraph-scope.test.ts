// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import type { CodeGraphBuildView } from '$lib/types/launcher';
import { EMPTY_CODEGRAPH_FILTERS, filterCodegraphs, type CodegraphProjectSummary } from './codegraph-view';
import { accessChanges } from './codegraph-access';
import {
  codegraphState,
  isBuilding,
  lastBuildText,
  mergeCodegraphRows,
  noCodegraphText,
  ownerOf,
  projectStats,
  summaryForProject,
} from './codegraph-scope';

const shop = { id: 'p-shop', name: 'my-shop' };
const travel = { id: 'p-travel', name: 'travel-app' };
const notes = { id: 'p-notes', name: 'notes-api' };
const PROJECTS = [shop, travel, notes];
const NOW = Date.parse('2026-12-23T12:00:00Z');

function graph(p: Partial<CodegraphProjectSummary>): CodegraphProjectSummary {
  return {
    project_name: 'my-shop',
    prefix: 'My_shop',
    module_count: 2,
    class_count: 1,
    function_count: 5,
    api_count: 0,
    interaction_count: 0,
    counted_at: null,
    access: 'none',
    ...p,
  };
}

function build(p: Partial<CodeGraphBuildView>): CodeGraphBuildView {
  return {
    project_id: 'p-shop',
    status: 'success',
    started_at_iso: null,
    finished_at_iso: '2026-12-23T11:00:00Z',
    duration_ms: null,
    files_analyzed: 2,
    languages: [],
    joern_used: false,
    error_message: null,
    log_tail: null,
    current_phase: null,
    ...p,
  };
}

const EMPTIED = graph({
  module_count: 0,
  class_count: 0,
  function_count: 0,
  api_count: 0,
  interaction_count: 0,
});

describe('ownerOf', () => {
  // Regression: "Assign access..." compared names, and the name of another
  // project's code graph was its class prefix, where a dash becomes "_".
  it('finds a project with a dash in its name by id, whatever name was sent', () => {
    expect(ownerOf({ project_name: 'Notes_api', owner_project_id: 'p-notes' }, PROJECTS)).toEqual(notes);
  });
  it('compares the name only when the field is missing', () => {
    expect(ownerOf({ project_name: 'notes-api' }, PROJECTS)).toEqual(notes);
    expect(ownerOf({ project_name: 'Notes_api' }, PROJECTS)).toBeNull();
    expect(ownerOf({ project_name: 'notes-api', owner_project_id: null }, PROJECTS)).toBeNull();
  });
  it('trusts the id also before the project list is there', () => {
    expect(ownerOf({ project_name: 'notes-api', owner_project_id: 'p-notes' }, [])).toEqual(notes);
  });
});

describe('mergeCodegraphRows', () => {
  const rows = mergeCodegraphRows(
    [
      graph({ owner_project_id: 'p-shop', access: 'write' }),
      graph({ project_name: 'Notes_api', prefix: 'Notes_api', owner_project_id: 'p-notes' }),
      graph({ project_name: 'Old_demo', prefix: 'Old_demo', owner_project_id: null }),
    ],
    PROJECTS,
  );

  it('lists every registered project once and keeps unclaimed code graphs', () => {
    expect(rows.map((r) => [r.project_name, r.owner?.id ?? null, r.summary !== null])).toEqual([
      ['my-shop', 'p-shop', true],
      ['notes-api', 'p-notes', true],
      ['Old_demo', null, true],
      ['travel-app', 'p-travel', false],
    ]);
    expect(new Set(rows.map((r) => r.key)).size).toBe(rows.length);
  });
  it('gives a project without a code graph no counts and no access, never 0', () => {
    const row = rows.find((r) => r.owner?.id === 'p-travel')!;
    expect(row.module_count).toBeNull();
    expect(row.access).toBeNull();
  });
  it('works with the filters: by name, and never under an access level', () => {
    expect(filterCodegraphs(rows, { ...EMPTY_CODEGRAPH_FILTERS, text: 'travel' })).toHaveLength(1);
    expect(
      filterCodegraphs(rows, { ...EMPTY_CODEGRAPH_FILTERS, access: 'none' }).map((r) => r.project_name),
    ).toEqual(['notes-api', 'Old_demo']);
  });
  it('handles empty inputs', () => {
    expect(mergeCodegraphRows([], [])).toEqual([]);
    expect(mergeCodegraphRows([], [travel])).toHaveLength(1);
  });
});

describe('summaryForProject', () => {
  const own = graph({ owner_project_id: 'p-shop' });
  it('uses the id, then the binding, then the name when the field is missing', () => {
    expect(summaryForProject([own], shop, null)).toBe(own);
    const bound = graph({ project_name: 'Custom', prefix: 'Custom' });
    expect(summaryForProject([bound], shop, { collection_prefix: 'custom_' })).toBe(bound);
    const named = graph({ prefix: 'Other' });
    expect(summaryForProject([named], shop, null)).toBe(named);
  });
  it("never returns another project's code graph", () => {
    expect(summaryForProject([own], travel, null)).toBeNull();
    expect(summaryForProject([own], travel, { collection_prefix: 'Travel_app' })).toBeNull();
  });
});

describe('codegraphState', () => {
  it('says "Not built yet" only when nothing is stored either', () => {
    expect(codegraphState(null, null).value).toBe('Not built yet');
    expect(codegraphState(null, EMPTIED).value).toBe('Not built yet');
    expect(codegraphState(null, graph({})).value).toBe('Built');
    expect(codegraphState(null, undefined).value).toBe('—');
    expect(codegraphState(undefined, null).value).toBe('—');
  });
  it('does not say "Built" when the collections are gone', () => {
    expect(codegraphState(build({}), null)).toMatchObject({ value: 'Nothing stored', tone: 'warn' });
    expect(codegraphState(build({}), graph({})).value).toBe('Built');
    expect(codegraphState(build({}), undefined).value).toBe('Built');
  });
  it('keeps "Built" after a skipped run, with the reason', () => {
    const s = codegraphState(build({ status: 'skipped', error_message: 'another walk is running' }), graph({}));
    expect(s.value).toBe('Built');
    expect(s.note).toContain('another walk is running');
    expect(codegraphState(build({ status: 'skipped' }), null).value).toBe('Nothing to index');
  });
  it('shows a failure, a running build and a turned off code graph', () => {
    expect(codegraphState(build({ status: 'failed', error_message: 'no backend' }), graph({}))).toEqual({
      value: 'Last build failed',
      tone: 'error',
      note: 'no backend',
    });
    expect(codegraphState(build({ status: 'running' }), null).value).toBe('Building');
    expect(codegraphState(null, null, false).value).toBe('Off');
  });
});

describe('build times and texts', () => {
  it('says "Never" only when no build and no code graph exist', () => {
    expect(lastBuildText(build({}), graph({}), NOW)).toBe('1 h ago');
    expect(lastBuildText(null, null, NOW)).toBe('Never');
    expect(lastBuildText(null, graph({}), NOW)).toBe('—');
    expect(lastBuildText(undefined, null, NOW)).toBe('—');
    expect(lastBuildText(build({ status: 'running', finished_at_iso: null }), null, NOW)).toBe('—');
  });
  it('puts that time in the row of numbers', () => {
    const stats = projectStats(codegraphState(null, graph({})), graph({}), null, NOW);
    expect(stats.map((s) => s.value)).toEqual(['Built', '2', '6', '—']);
  });
  it('names the project in the empty state', () => {
    expect(noCodegraphText('travel-app', null).title).toBe('The code graph of travel-app is not built yet');
    expect(noCodegraphText('travel-app', build({ status: 'running' })).title).toContain('Reading the code');
    expect(noCodegraphText('travel-app', build({ status: 'failed' })).title).toContain('could not be built');
  });
  it('knows a waiting or running build', () => {
    expect(isBuilding(build({ status: 'pending' }))).toBe(true);
    expect(isBuilding(build({ status: 'running' }))).toBe(true);
    expect(isBuilding(build({}))).toBe(false);
    expect(isBuilding(null)).toBe(false);
  });
});

describe('accessChanges', () => {
  it('writes only what changed', () => {
    expect(accessChanges(new Set(['a', 'b']), new Set(['b', 'c']))).toEqual([
      { projectId: 'c', level: 'read' },
      { projectId: 'a', level: 'none' },
    ]);
    expect(accessChanges(new Set(['a']), new Set(['a']))).toEqual([]);
  });
});
