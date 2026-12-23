// SPDX-License-Identifier: AGPL-3.0-or-later
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import type { CodegraphProjectSummary } from '$lib/codegraph/codegraph-view';
import { ageText, formatCountAge } from '$lib/kg/count-display';
import type { CodeGraphBuildView, KgSyncView } from '$lib/types/launcher';
import type { KgCollectionAccess, ProjectKgBinding } from '$lib/types/project-state';
import {
  codeGraphMemoryState,
  codeGraphStats,
  codeGraphSummaryFor,
  isTerminalStatus,
  kgMemoryState,
  kgNodeCount,
  kgStats,
  lastRunText,
  primaryKgCollection,
} from './memory-status';

const NOW = Date.parse('2026-12-23T12:00:00Z');

function kg(over: Partial<KgSyncView> = {}): KgSyncView {
  return {
    project_id: 'p-1',
    status: 'success',
    started_at_iso: '2026-12-23T11:00:00Z',
    finished_at_iso: '2026-12-23T11:01:00Z',
    duration_ms: 60_000,
    kg_total: 10,
    kg_succeeded: 10,
    kg_failed: 0,
    docs_total: 2,
    docs_succeeded: 2,
    docs_failed: 0,
    error_message: null,
    log_tail: null,
    current_phase: null,
    ...over,
  };
}

function cg(over: Partial<CodeGraphBuildView> = {}): CodeGraphBuildView {
  return {
    project_id: 'p-1',
    status: 'success',
    started_at_iso: '2026-12-22T10:00:00Z',
    finished_at_iso: '2026-12-22T10:05:00Z',
    duration_ms: 300_000,
    files_analyzed: 40,
    languages: ['py'],
    joern_used: false,
    error_message: null,
    log_tail: null,
    current_phase: null,
    ...over,
  };
}

function summary(over: Partial<CodegraphProjectSummary> = {}): CodegraphProjectSummary {
  return {
    project_name: 'My Project',
    prefix: 'MyProject',
    module_count: 40,
    class_count: 12,
    function_count: 300,
    api_count: 3,
    interaction_count: 1,
    counted_at: NOW,
    access: 'write',
    ...over,
  };
}

describe('kgMemoryState', () => {
  it('a finished sync is "Synced", with nothing to explain', () => {
    expect(kgMemoryState(kg())).toEqual({ value: 'Synced', tone: 'ok', note: null });
  });
  it('files that failed in a finished sync are a warning that names how many', () => {
    const one = kgMemoryState(kg({ kg_failed: 1 }));
    expect(one.tone).toBe('warn');
    expect(one.note).toContain('1 file was not synced');
    expect(kgMemoryState(kg({ kg_failed: 2, docs_failed: 1 })).note).toContain('3 files were not synced');
  });
  it('a failed sync is an error and shows the first line of its message', () => {
    const s = kgMemoryState(kg({ status: 'failed', error_message: '\n  Weaviate is not reachable\ntraceback...' }));
    expect(s).toMatchObject({ value: 'Last sync failed', tone: 'error', note: 'Weaviate is not reachable' });
    expect(kgMemoryState(kg({ status: 'failed', error_message: null })).note).toContain('Re-sync KG');
  });
  it('queued and running are not coloured as good or bad', () => {
    expect(kgMemoryState(kg({ status: 'pending' }))).toMatchObject({ value: 'Queued', tone: null });
    expect(kgMemoryState(kg({ status: 'running' }))).toMatchObject({ value: 'Syncing', tone: null });
  });
  it('nothing to sync and never synced are muted, and say which', () => {
    expect(kgMemoryState(kg({ status: 'skipped' }))).toMatchObject({ value: 'Nothing to sync', tone: 'muted' });
    expect(kgMemoryState(null)).toMatchObject({ value: 'Not synced yet', tone: 'muted' });
  });
  it('an unknown status claims nothing', () => {
    expect(kgMemoryState(undefined)).toEqual({ value: '—', tone: 'muted', note: null });
  });
});

describe('codeGraphMemoryState', () => {
  it('maps every build status', () => {
    expect(codeGraphMemoryState(cg(), true)).toEqual({ value: 'Built', tone: 'ok', note: null });
    expect(codeGraphMemoryState(cg({ status: 'partial' }), true)).toMatchObject({ tone: 'warn' });
    expect(codeGraphMemoryState(cg({ status: 'failed', error_message: 'boom\nmore' }), true)).toMatchObject({
      value: 'Last build failed',
      tone: 'error',
      note: 'boom',
    });
    expect(codeGraphMemoryState(cg({ status: 'running' }), true)).toMatchObject({ value: 'Building', tone: null });
    expect(codeGraphMemoryState(cg({ status: 'pending' }), true)).toMatchObject({ value: 'Queued', tone: null });
    expect(codeGraphMemoryState(cg({ status: 'skipped' }), true)).toMatchObject({ tone: 'muted' });
    expect(codeGraphMemoryState(null, true)).toMatchObject({ value: 'Not built yet', tone: 'muted' });
  });
  it('a code graph that is turned off says so, whatever the last build was', () => {
    expect(codeGraphMemoryState(cg({ status: 'failed' }), false)).toMatchObject({ value: 'Off', tone: 'muted' });
    expect(codeGraphMemoryState(undefined, false)).toMatchObject({ value: 'Off' });
  });
  it('without a binding "off" is not claimed', () => {
    expect(codeGraphMemoryState(cg(), null).value).toBe('Built');
    expect(codeGraphMemoryState(undefined, null)).toEqual({ value: '—', tone: 'muted', note: null });
  });
});

describe('lastRunText / ageText', () => {
  it('words the age of a run', () => {
    expect(lastRunText('2026-12-23T11:59:30Z', NOW)).toBe('just now');
    expect(lastRunText('2026-12-23T11:01:00Z', NOW)).toBe('59 min ago');
    expect(lastRunText('2026-12-23T07:00:00Z', NOW)).toBe('5 h ago');
    expect(lastRunText('2026-12-20T12:00:00Z', NOW)).toBe('3 d ago');
  });
  it('says "Never" without a run and a dash for a date it cannot read', () => {
    expect(lastRunText(null, NOW)).toBe('Never');
    expect(lastRunText(undefined, NOW)).toBe('Never');
    expect(lastRunText('not a date', NOW)).toBe('—');
  });
  it('a moment in the future is "just now"', () => {
    expect(ageText(NOW + 5_000, NOW)).toBe('just now');
  });
  it('the count age keeps its wording on the shared helper', () => {
    expect(formatCountAge(null)).toBe('');
    expect(formatCountAge(NOW - 30_000, NOW)).toBe('counted just now');
    expect(formatCountAge(NOW - 5 * 60_000, NOW)).toBe('counted 5 min ago');
    expect(formatCountAge(NOW - 3 * 3_600_000, NOW)).toBe('counted 3 h ago');
    expect(formatCountAge(NOW - 2 * 86_400_000, NOW)).toBe('counted 2 d ago');
  });
});

describe('the project\'s own collections', () => {
  const bindings = [
    { role: 'shared', collection_name: 'Shared_KG' },
    { role: 'primary', collection_name: 'MyProject_KG' },
  ] as ProjectKgBinding[];
  const collections = [
    { name: 'Shared_KG', node_count: 900, counted_at: NOW, access: 'read', is_shared: true },
    { name: 'MyProject_KG', node_count: 42, counted_at: NOW, access: 'write', is_shared: false },
    { name: 'Other_KG', node_count: null, counted_at: null, access: 'none', is_shared: false },
  ] as KgCollectionAccess[];

  it('counts the primary collection, not the shared one', () => {
    expect(primaryKgCollection(bindings)).toBe('MyProject_KG');
    expect(kgNodeCount(collections, primaryKgCollection(bindings))).toBe(42);
  });
  it('has no count without a primary binding, for an unknown or a never-counted collection', () => {
    expect(primaryKgCollection([bindings[0]])).toBeNull();
    expect(kgNodeCount(collections, null)).toBeNull();
    expect(kgNodeCount(collections, 'Nope')).toBeNull();
    expect(kgNodeCount(collections, 'Other_KG')).toBeNull();
  });
  it('finds the code-graph summary by prefix, with or without the trailing underscore and in any case', () => {
    const rows = [summary({ prefix: 'Other' }), summary()];
    expect(codeGraphSummaryFor(rows, { collection_prefix: 'MyProject_' })?.prefix).toBe('MyProject');
    expect(codeGraphSummaryFor(rows, { collection_prefix: 'myproject' })?.prefix).toBe('MyProject');
  });
  it('finds no summary without a binding, for an empty prefix or another project', () => {
    const rows = [summary({ prefix: '' }), summary()];
    expect(codeGraphSummaryFor(rows, null)).toBeNull();
    expect(codeGraphSummaryFor(rows, { collection_prefix: '' })).toBeNull();
    expect(codeGraphSummaryFor(rows, { collection_prefix: '_' })).toBeNull();
    expect(codeGraphSummaryFor(rows, { collection_prefix: 'MyProj' })).toBeNull();
  });
});

describe('the rows of numbers', () => {
  it('knowledge graph: state, notes stored, last sync', () => {
    const view = kg();
    expect(kgStats(kgMemoryState(view), 42, view, NOW)).toEqual([
      { value: 'Synced', label: 'Knowledge graph', tone: 'ok' },
      { value: '42', label: 'Notes stored' },
      { value: '59 min ago', label: 'Last sync' },
    ]);
  });
  it('code graph: state, files, functions and classes, last build', () => {
    const view = cg();
    expect(codeGraphStats(codeGraphMemoryState(view, true), summary(), view, NOW)).toEqual([
      { value: 'Built', label: 'Code graph', tone: 'ok' },
      { value: '40', label: 'Files indexed' },
      { value: '312', label: 'Functions and classes' },
      { value: '1 d ago', label: 'Last build' },
    ]);
  });
  it('a number that was never counted is a dash, never a zero', () => {
    expect(kgStats(kgMemoryState(null), null, null, NOW).map((s) => s.value)).toEqual(['Not synced yet', '—', 'Never']);
    const half = summary({ class_count: null });
    expect(codeGraphStats(codeGraphMemoryState(null, true), half, null, NOW).map((s) => s.value)).toEqual([
      'Not built yet',
      '40',
      '—',
      'Never',
    ]);
    expect(codeGraphStats(codeGraphMemoryState(null, true), null, null, NOW)[1].value).toBe('—');
  });
});

describe('isTerminalStatus', () => {
  it('only queued and running are not final', () => {
    expect(['pending', 'running'].map(isTerminalStatus)).toEqual([false, false]);
    expect(['success', 'partial', 'failed', 'skipped'].map(isTerminalStatus)).toEqual([true, true, true, true]);
  });
});

describe('the tab shows the status to everyone and the technical controls with Advanced on', () => {
  const src = (name: string) => readFileSync(fileURLToPath(new URL(`./${name}`, import.meta.url)), 'utf8');
  const tab = src('KgCodegraphTab.svelte');
  const markup = tab.slice(tab.indexOf('<section class="ps-tab">'));
  const gateOpen = markup.indexOf('{#if $advancedMode}');
  // The block's own `{:else}` is the one right before the basic-user hint.
  const hint = markup.indexOf('data-testid="kg-advanced-hint"');
  const gateElse = markup.lastIndexOf('{:else}', hint);
  const status = markup.indexOf('<ProjectMemoryStatus');

  it('the memory status is rendered before, and outside, the Advanced block', () => {
    expect(tab).toContain("import { advancedMode } from '$lib/stores/advanced-mode';");
    expect(status).toBeGreaterThan(-1);
    expect(gateOpen).toBeGreaterThan(status);
    expect(gateElse).toBeGreaterThan(gateOpen);
    expect(hint).toBeGreaterThan(gateElse);
    // One block only: nothing technical is gated somewhere else in the tab.
    expect(markup.split('{#if $advancedMode}')).toHaveLength(2);
  });

  it('every technical control sits inside the Advanced block', () => {
    const advanced = markup.slice(gateOpen, gateElse);
    for (const needle of [
      'onclick={saveKg}',
      'data-testid="kg-binding-remove"',
      'data-testid="kg-check-duplicates"',
      'onclick={saveCg}',
      'ariaLabel="Codegraph embedding model"',
      'toggleIndexDotClaude(',
      'onclick={openReanalysisModal}',
      'data-testid="floors-moved"',
      'Snapshot summary',
    ]) {
      expect(advanced, needle).toContain(needle);
      expect(markup.slice(0, gateOpen), needle).not.toContain(needle);
    }
  });

  it('the two actions are the project page\'s own, passed down', () => {
    const page = readFileSync(
      fileURLToPath(new URL('../../routes/project/[id]/+page.svelte', import.meta.url)),
      'utf8',
    );
    expect(page).toContain('onResyncKg={resyncKg}');
    expect(page).toContain('onRebuildCodeGraph={rebuildCodeGraph}');
    const status = src('ProjectMemoryStatus.svelte');
    expect(status).toContain('onclick={() => void onResyncKg()}');
    expect(status).toContain('onclick={() => void onRebuildCodeGraph()}');
    // No second copy of the commands in the status block or the tab.
    for (const file of [status, tab]) {
      expect(file).not.toContain("'retry_kg_sync'");
      expect(file).not.toContain("'rebuild_code_graph'");
    }
  });
});
