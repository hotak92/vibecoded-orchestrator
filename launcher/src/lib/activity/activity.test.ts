// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

import { describe, it, expect } from 'vitest';
import {
  EMPTY_SNAPSHOT,
  activityName,
  barPercent,
  durationLabel,
  elapsedLabel,
  newerSnapshot,
  recentLabel,
  recentNote,
  type Activity,
  type ActivitySnapshot,
} from './activity';

function activity(over: Partial<Activity> = {}): Activity {
  return {
    id: 'a',
    kind: 'code_graph_build',
    subject: 'Transcrypt',
    title: 'Code graph',
    status: 'running',
    line1: null,
    line2: null,
    done: null,
    total: null,
    queued_at_ms: 0,
    started_at_ms: 0,
    finished_at_ms: null,
    error: null,
    warning: null,
    ...over,
  };
}

describe('elapsedLabel', () => {
  it('says "under a minute" for the first 59 seconds', () => {
    expect(elapsedLabel(1_000, 1_000)).toBe('under a minute');
    expect(elapsedLabel(1_000, 60_999)).toBe('under a minute');
  });

  it('counts whole minutes after that', () => {
    expect(elapsedLabel(1_000, 61_000)).toBe('1 min');
    expect(elapsedLabel(0, 12 * 60_000 + 59_000)).toBe('12 min');
    expect(elapsedLabel(0, 95 * 60_000)).toBe('95 min');
  });

  it('shows nothing without a start time rather than inventing one', () => {
    expect(elapsedLabel(null, 5_000)).toBeNull();
    expect(elapsedLabel(undefined, 5_000)).toBeNull();
    expect(elapsedLabel(Number.NaN, 5_000)).toBeNull();
  });

  it('never goes negative when the clocks disagree', () => {
    expect(elapsedLabel(10_000, 5_000)).toBe('under a minute');
  });
});

describe('barPercent', () => {
  it('needs a real total', () => {
    expect(barPercent(5, null)).toBeNull();
    expect(barPercent(5, undefined)).toBeNull();
    expect(barPercent(5, 0)).toBeNull();
    expect(barPercent(5, -3)).toBeNull();
    expect(barPercent(null, null)).toBeNull();
  });

  it('is done over total, kept inside 0-100', () => {
    expect(barPercent(18, 34)).toBeCloseTo(52.94, 1);
    expect(barPercent(0, 10)).toBe(0);
    expect(barPercent(null, 10)).toBe(0);
    expect(barPercent(10, 10)).toBe(100);
    expect(barPercent(15, 10)).toBe(100);
    expect(barPercent(-2, 10)).toBe(0);
  });
});

describe('newerSnapshot', () => {
  const snap = (seq: number): ActivitySnapshot => ({ ...EMPTY_SNAPSHOT, seq });

  it('keeps the higher sequence number whatever the arrival order', () => {
    expect(newerSnapshot(snap(3), snap(5)).seq).toBe(5);
    expect(newerSnapshot(snap(5), snap(3)).seq).toBe(5);
  });

  it('ignores a missing or malformed payload', () => {
    const current = snap(4);
    expect(newerSnapshot(current, null)).toBe(current);
    expect(newerSnapshot(current, undefined)).toBe(current);
    expect(newerSnapshot(current, {} as ActivitySnapshot)).toBe(current);
  });
});

describe('activityName', () => {
  it('joins what the activity has', () => {
    expect(activityName(activity())).toBe('Code graph, Transcrypt');
    expect(activityName(activity({ subject: '' }))).toBe('Code graph');
    expect(activityName(activity({ title: ' ' }))).toBe('Transcrypt');
    expect(activityName(activity({ title: '', subject: '' }))).toBe('code_graph_build');
  });
});

describe('durationLabel', () => {
  it('uses seconds under a minute, one decimal under ten minutes', () => {
    expect(durationLabel(400)).toBe('1 s');
    expect(durationLabel(45_000)).toBe('45 s');
    expect(durationLabel(90_000)).toBe('1.5 min');
    expect(durationLabel(120_000)).toBe('2 min');
    expect(durationLabel(12.4 * 60_000)).toBe('12 min');
  });
});

describe('recentLabel', () => {
  const at = new Date(2026, 11, 22, 16, 21, 5).getTime();

  it('says how long a finished run took and when it ended', () => {
    expect(
      recentLabel(activity({ status: 'done', started_at_ms: at - 90_000, finished_at_ms: at })),
    ).toBe('done in 1.5 min - 16:21');
  });

  it('says when a failed run ended', () => {
    expect(
      recentLabel(
        activity({ status: 'failed', started_at_ms: at - 5_000, finished_at_ms: at, error: 'x' }),
      ),
    ).toBe('failed - 16:21');
  });

  it('has no duration for a run that never started', () => {
    expect(
      recentLabel(activity({ status: 'done', started_at_ms: null, finished_at_ms: at })),
    ).toBe('done - 16:21');
  });

  it('says that a run finished with a warning, not that it failed', () => {
    expect(
      recentLabel(
        activity({
          status: 'warning',
          started_at_ms: at - 5_000,
          finished_at_ms: at,
          warning: 'catalog not refreshed',
        }),
      ),
    ).toBe('done with a warning - 16:21');
  });
});

describe('recentNote', () => {
  it('is the error of a failed run and the warning of a warned one', () => {
    expect(recentNote(activity({ status: 'failed', error: 'exit 1' }))).toBe('exit 1');
    expect(recentNote(activity({ status: 'warning', warning: 'weights not downloaded' }))).toBe(
      'weights not downloaded',
    );
  });

  it('is nothing for a run that simply finished, or without a text', () => {
    expect(recentNote(activity({ status: 'done', error: 'stale', warning: 'stale' }))).toBeNull();
    expect(recentNote(activity({ status: 'failed', error: null }))).toBeNull();
    expect(recentNote(activity({ status: 'warning', warning: '' }))).toBeNull();
  });
});

describe('EMPTY_SNAPSHOT', () => {
  it('has no unseen failures or warnings', () => {
    expect(EMPTY_SNAPSHOT.unseen_failures).toBe(0);
    expect(EMPTY_SNAPSHOT.unseen_warnings).toBe(0);
  });
});
