// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

import { describe, expect, it } from 'vitest';
import type { Activity } from '$lib/activity/activity';
import type { KgSyncView } from '$lib/types/launcher';
import { bundleProgressLines, bundleUpdateActivityId } from './bundle-update-progress';

const job = (over: Partial<Activity> = {}): Activity => ({
  id: 'update_bundle:p1',
  kind: 'update_bundle',
  subject: 'My Project',
  title: 'Update bundle',
  status: 'running',
  line1: 'Update bundle: copying files',
  line2: null,
  done: null,
  total: null,
  queued_at_ms: 1,
  started_at_ms: 1000,
  finished_at_ms: null,
  error: null,
  warning: null,
  ...over,
});

const kg = (over: Partial<KgSyncView> = {}): KgSyncView =>
  ({
    project_id: 'p1',
    status: 'running',
    started_at_iso: '2026-12-22T10:00:00Z',
    finished_at_iso: null,
    duration_ms: null,
    kg_total: 127,
    kg_succeeded: 70,
    kg_failed: 0,
    kg_skipped: 4,
    docs_total: 40,
    docs_succeeded: 0,
    docs_failed: 0,
    docs_skipped: 0,
    error_message: null,
    log_tail: null,
    current_phase: 'knowledge',
    ...over,
  }) as KgSyncView;

const cg = (over = {}) => ({
  project_id: 'p1',
  status: 'running',
  files_analyzed: 1310,
  current_phase: 'python',
  ...over,
});

describe('bundleUpdateActivityId', () => {
  it('is the id the Rust command reports under', () => {
    expect(bundleUpdateActivityId('p1')).toBe('update_bundle:p1');
  });
});

describe('bundleProgressLines', () => {
  it('shows nothing when nothing started by the click is running', () => {
    expect(bundleProgressLines({ job: null, kg: null, codeGraph: null })).toBeNull();
    expect(
      bundleProgressLines({
        job: job({ status: 'done' }),
        kg: kg({ status: 'success' }),
        codeGraph: cg({ status: 'success' }),
      }),
    ).toBeNull();
  });

  it('the update itself: its step, no bar (no step of it has a total)', () => {
    expect(bundleProgressLines({ job: job(), kg: kg(), codeGraph: cg() })).toEqual({
      line1: 'Update bundle: copying files',
      line2: null,
      done: null,
      total: null,
      startedAtMs: 1000,
    });
  });

  it('falls back to the title before the first step arrives', () => {
    expect(bundleProgressLines({ job: job({ line1: null }), kg: null, codeGraph: null })?.line1).toBe(
      'Update bundle',
    );
  });

  it('knowledge sync: counts with a real total (skips count as done) and a bar', () => {
    const lines = bundleProgressLines({ job: null, kg: kg(), codeGraph: cg() });
    expect(lines).toEqual({
      line1: 'Syncing knowledge: 74 / 127 nodes',
      line2: null,
      done: 74,
      total: 127,
      startedAtMs: Date.parse('2026-12-22T10:00:00Z'),
    });
  });

  it('docs sync: its own counts', () => {
    const lines = bundleProgressLines({
      job: null,
      kg: kg({ current_phase: 'docs', docs_succeeded: 12 }),
      codeGraph: null,
    });
    expect(lines?.line1).toBe('Syncing docs: 12 / 40 files');
    expect([lines?.done, lines?.total]).toEqual([12, 40]);
  });

  it('phases without a count draw no bar', () => {
    for (const [phase, line1] of [
      ['scan', 'Syncing knowledge: scanning'],
      ['queued', 'Syncing knowledge: waiting for the embed lane'],
      ['finalize', 'Syncing knowledge: finalizing summaries'],
      ['some-new-stage', 'Syncing knowledge: some-new-stage'],
    ]) {
      const lines = bundleProgressLines({ job: null, kg: kg({ current_phase: phase }), codeGraph: null });
      expect(lines?.line1).toBe(line1);
      expect(lines?.total).toBeNull();
    }
    const noTotal = bundleProgressLines({ job: null, kg: kg({ kg_total: 0 }), codeGraph: null });
    expect(noTotal).toMatchObject({ line1: 'Syncing knowledge', total: null });
  });

  it('code graph: a counter without a total, so no bar and no invented duration', () => {
    expect(bundleProgressLines({ job: null, kg: null, codeGraph: cg() })).toEqual({
      line1: 'Code graph: 1,310 files analysed',
      line2: null,
      done: null,
      total: null,
      startedAtMs: null,
    });
    expect(
      bundleProgressLines({ job: null, kg: null, codeGraph: cg({ current_phase: 'weaviate-upload' }) })
        ?.line1,
    ).toBe('Code graph: uploading');
    expect(bundleProgressLines({ job: null, kg: null, codeGraph: cg({ files_analyzed: 0 }) })?.line1).toBe(
      'Code graph: indexing',
    );
  });

  it('a finished knowledge sync hands over to the code graph', () => {
    const lines = bundleProgressLines({
      job: null,
      kg: kg({ status: 'success' }),
      codeGraph: cg(),
    });
    expect(lines?.line1).toBe('Code graph: 1,310 files analysed');
  });
});
