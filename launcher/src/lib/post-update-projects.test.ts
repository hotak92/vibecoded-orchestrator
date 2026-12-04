// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

import { describe, expect, it } from 'vitest';
import type { BundleStalenessCensus, BundleStalenessProject } from '$lib/types/launcher';
import { progressTick } from '$lib/components/update-progress-phase';
import { undeterminedCensus } from '$lib/bundle-staleness';
import {
  POST_UPDATE_MARKER_KEY,
  POST_UPDATE_MARKER_MAX_AGE_MS,
  type MarkerStorage,
  type PostUpdateMarker,
  applyMarkerAction,
  decidePostUpdatePrompt,
  markerActionForTick,
  opChangesOrchestrator,
  promoteMarkerOnBoot,
  readMarker,
  selectedIds,
  staleProjects,
  toggleSelection,
} from './post-update-projects';

function memStorage(init: Record<string, string> = {}): MarkerStorage & { data: Record<string, string> } {
  const data = { ...init };
  return {
    data,
    getItem: (k) => (k in data ? data[k] : null),
    setItem: (k, v) => {
      data[k] = v;
    },
    removeItem: (k) => {
      delete data[k];
    },
  };
}

function row(id: string, verdict: BundleStalenessProject['verdict'], files = 0): BundleStalenessProject {
  return {
    id,
    name: `Project ${id}`,
    folder: `/p/${id}`,
    verdict,
    reason: verdict === 'stale' ? 'files_changed' : verdict === 'current' ? 'noop' : 'engine_error',
    changed_files: Array.from({ length: files }, (_, i) => `f${i}`),
    user_modified: 0,
  };
}

function census(rows: BundleStalenessProject[]): BundleStalenessCensus {
  return {
    determined: true,
    error: null,
    registry: 'launcher.db',
    running_version: '0.2.107',
    projects: rows,
    summary: {
      current: rows.filter((r) => r.verdict === 'current').length,
      stale: rows.filter((r) => r.verdict === 'stale').length,
      unknown: rows.filter((r) => r.verdict === 'unknown').length,
    },
    remedy_gui: null,
    remedy_cli: null,
  };
}

const NOW = 1_800_000_000_000;
const completed: PostUpdateMarker = { state: 'completed', op: 'update', at: NOW - 1000 };

/** Drive the tracker exactly like the component: one tick per store value. */
function drive(
  storage: MarkerStorage,
  states: { updating: boolean; failed?: boolean; handover?: boolean; op: Parameters<typeof markerActionForTick>[2] }[],
) {
  let prev = false;
  for (const s of states) {
    const tick = progressTick({
      updating: s.updating,
      failed: !!s.failed,
      handover: !!s.handover,
      prevUpdating: prev,
    });
    const rising = s.updating && !prev;
    prev = s.updating;
    applyMarkerAction(storage, markerActionForTick(tick, rising, s.op), s.op, NOW);
  }
}

describe('decidePostUpdatePrompt', () => {
  const base = { now: NOW, updating: false, overlayOpen: false };

  it('shows when the update finished and the census proves projects stale', () => {
    const d = decidePostUpdatePrompt({
      ...base,
      marker: completed,
      census: census([row('a', 'stale', 3), row('b', 'current'), row('c', 'stale', 1)]),
    });
    expect(d).toEqual({
      kind: 'show',
      projects: [
        { id: 'a', name: 'Project a', changedFiles: 3 },
        { id: 'c', name: 'Project c', changedFiles: 1 },
      ],
    });
  });

  it('asks the census first, and waits while an update or the overlay is up', () => {
    expect(decidePostUpdatePrompt({ ...base, marker: completed, census: undefined }).kind).toBe('fetch_census');
    expect(decidePostUpdatePrompt({ ...base, updating: true, marker: completed, census: undefined }).kind).toBe('wait');
    expect(decidePostUpdatePrompt({ ...base, overlayOpen: true, marker: completed, census: undefined }).kind).toBe('wait');
  });

  it('never shows for an undetermined census (unknown is not stale)', () => {
    expect(
      decidePostUpdatePrompt({ ...base, marker: completed, census: undeterminedCensus('boom') }),
    ).toEqual({ kind: 'consume', reason: 'census_unknown' });
    expect(decidePostUpdatePrompt({ ...base, marker: completed, census: null })).toEqual({
      kind: 'consume',
      reason: 'census_unknown',
    });
  });

  it('never shows with zero stale projects, even when some are unknown', () => {
    expect(
      decidePostUpdatePrompt({
        ...base,
        marker: completed,
        census: census([row('a', 'current'), row('b', 'unknown')]),
      }),
    ).toEqual({ kind: 'consume', reason: 'none_stale' });
  });

  it('does nothing without a completed marker (no update, or one still running)', () => {
    const c = census([row('a', 'stale', 2)]);
    expect(decidePostUpdatePrompt({ ...base, marker: null, census: c }).kind).toBe('wait');
    expect(
      decidePostUpdatePrompt({ ...base, marker: { ...completed, state: 'running' }, census: c }).kind,
    ).toBe('wait');
  });

  it('drops an expired marker silently', () => {
    const old = { ...completed, at: NOW - POST_UPDATE_MARKER_MAX_AGE_MS - 1 };
    expect(decidePostUpdatePrompt({ ...base, marker: old, census: census([row('a', 'stale')]) })).toEqual({
      kind: 'consume',
      reason: 'expired',
    });
  });
});

describe('marker lifecycle', () => {
  it('in-session update: arms on the rising edge, completes on the falling edge', () => {
    const s = memStorage();
    drive(s, [{ updating: true, op: 'update' }]);
    expect(readMarker(s)?.state).toBe('running');
    drive(s, [
      { updating: true, op: 'update' },
      { updating: false, op: 'update' },
    ]);
    expect(readMarker(s)?.state).toBe('completed');
  });

  it('restarting update: the marker stays running, and the NEXT process promotes it', () => {
    const s = memStorage();
    drive(s, [{ updating: true, op: 'update' }]);
    // The launcher relaunches here: no falling edge is ever observed.
    const fresh = memStorage({ ...s.data });
    const m = promoteMarkerOnBoot(fresh);
    expect(m?.state).toBe('completed');
    expect(readMarker(fresh)?.state).toBe('completed');
    expect(
      decidePostUpdatePrompt({
        marker: readMarker(fresh),
        now: NOW,
        updating: false,
        overlayOpen: false,
        census: census([row('a', 'stale', 4)]),
      }).kind,
    ).toBe('show');
  });

  it('a failed or handed-over update removes the marker (nothing shows on the next launch)', () => {
    const failed = memStorage();
    drive(failed, [
      { updating: true, op: 'update' },
      { updating: false, failed: true, op: 'update' },
    ]);
    expect(readMarker(failed)).toBeNull();
    expect(promoteMarkerOnBoot(failed)).toBeNull();

    const paused = memStorage();
    drive(paused, [
      { updating: true, op: 'merge' },
      { updating: false, handover: true, op: 'merge' },
    ]);
    expect(readMarker(paused)).toBeNull();
  });

  it('a conflict resolved by keep_local re-arms; an abort does not complete it', () => {
    const s = memStorage();
    drive(s, [
      { updating: true, op: 'keep_local' },
      { updating: false, op: 'keep_local' },
    ]);
    expect(readMarker(s)?.state).toBe('completed');

    const aborted = memStorage();
    drive(aborted, [
      { updating: true, op: 'merge' },
      { updating: false, handover: true, op: 'merge' },
      { updating: true, op: 'abort' },
      { updating: false, op: 'abort' },
    ]);
    expect(readMarker(aborted)).toBeNull();
  });

  it('restart / abort never arm (no second prompt for one update)', () => {
    expect(opChangesOrchestrator('restart')).toBe(false);
    expect(opChangesOrchestrator('abort')).toBe(false);
    expect(opChangesOrchestrator(null)).toBe(false);
    expect(opChangesOrchestrator('update')).toBe(true);
    const s = memStorage();
    drive(s, [{ updating: true, op: 'restart' }]);
    expect(readMarker(s)).toBeNull();
  });

  it('the marker is consumed once: after removal the decision waits forever', () => {
    const s = memStorage();
    s.setItem(POST_UPDATE_MARKER_KEY, JSON.stringify(completed));
    const c = census([row('a', 'stale', 1)]);
    const first = decidePostUpdatePrompt({ marker: readMarker(s), now: NOW, updating: false, overlayOpen: false, census: c });
    expect(first.kind).toBe('show');
    s.removeItem(POST_UPDATE_MARKER_KEY); // what the component does on show/consume
    expect(promoteMarkerOnBoot(s)).toBeNull();
    const second = decidePostUpdatePrompt({ marker: readMarker(s), now: NOW, updating: false, overlayOpen: false, census: c });
    expect(second.kind).toBe('wait');
  });

  it('an unreadable marker is removed, not trusted', () => {
    const s = memStorage({ [POST_UPDATE_MARKER_KEY]: '{not json' });
    expect(readMarker(s)).toBeNull();
    expect(s.data[POST_UPDATE_MARKER_KEY]).toBeUndefined();
    const s2 = memStorage({ [POST_UPDATE_MARKER_KEY]: JSON.stringify({ state: 'weird', op: 'update', at: 1 }) });
    expect(readMarker(s2)).toBeNull();
  });

  it('no storage (private mode / SSR) is a silent no-op', () => {
    expect(readMarker(null)).toBeNull();
    expect(promoteMarkerOnBoot(null)).toBeNull();
    expect(() => applyMarkerAction(null, 'arm', 'update', NOW)).not.toThrow();
  });
});

describe('selection helpers', () => {
  const rows = staleProjects(census([row('a', 'stale', 1), row('b', 'stale', 2), row('c', 'stale', 0)]));

  it('toggles and keeps census order', () => {
    let sel = new Set(['a', 'b', 'c']);
    sel = toggleSelection(rows, sel, 'b');
    expect(selectedIds(rows, sel)).toEqual(['a', 'c']);
    sel = toggleSelection(rows, sel, 'b');
    expect(selectedIds(rows, sel)).toEqual(['a', 'b', 'c']);
  });

  it('ignores ids that are not stale rows', () => {
    expect(selectedIds(rows, new Set(['zz', 'c']))).toEqual(['c']);
  });

  it('staleProjects is empty for an undetermined census', () => {
    expect(staleProjects(undeterminedCensus('x'))).toEqual([]);
    expect(staleProjects(null)).toEqual([]);
  });
});
