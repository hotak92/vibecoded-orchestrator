// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

import { describe, expect, it } from 'vitest';
import type { UpdateAllProjectEntry } from '$lib/types/launcher';
import {
  defaultFilter,
  detailCount,
  filterCounts,
  matchesFilter,
  needsAttention,
} from './update-all-report-filter';

function entry(over: Partial<UpdateAllProjectEntry> = {}): UpdateAllProjectEntry {
  return {
    project_id: over.project_id ?? 'p',
    project_name: over.project_name ?? 'my-shop',
    status: 'succeeded',
    error: null,
    warnings: [],
    notices: ['Code graph: nothing queued', 'Knowledge sync: nothing needed'],
    summary: null,
    ...over,
  };
}

describe('update-all report filter', () => {
  it('a clean success with only notices needs no attention', () => {
    expect(needsAttention(entry())).toBe(false);
  });

  it('a failure, a warning or a stale collection needs attention', () => {
    expect(needsAttention(entry({ status: 'failed', error: 'boom' }))).toBe(true);
    expect(needsAttention(entry({ warnings: ['w'] }))).toBe(true);
    expect(needsAttention(entry(), 1)).toBe(true);
  });

  it('a skip alone does not need attention, but the Skipped filter shows it', () => {
    const skipped = entry({ status: 'skipped', skip_reason: 'bundle already current' });
    expect(needsAttention(skipped)).toBe(false);
    expect(matchesFilter(skipped, 'skipped')).toBe(true);
    expect(matchesFilter(skipped, 'all')).toBe(true);
  });

  it('counts every chip and opens on the problems only when there are some', () => {
    const rows = [
      entry({ project_id: 'a' }),
      entry({ project_id: 'b', warnings: ['w1', 'w2'] }),
      entry({ project_id: 'c', status: 'failed', error: 'x' }),
      entry({ project_id: 'd', status: 'skipped' }),
      entry({ project_id: 'e' }),
    ];
    const counts = filterCounts(rows, (id) => (id === 'e' ? 2 : 0));
    expect(counts).toEqual({ attention: 3, all: 5, warnings: 1, skipped: 1, failed: 1 });
    expect(defaultFilter(counts)).toBe('attention');

    const clean = filterCounts([entry({ project_id: 'a' }), entry({ project_id: 'b' })]);
    expect(clean.attention).toBe(0);
    expect(defaultFilter(clean)).toBe('all');
  });

  it('detailCount counts error, skip reason, warnings and notices', () => {
    expect(detailCount(entry())).toBe(2);
    expect(detailCount(entry({ error: 'e', warnings: ['w'], notices: [] }))).toBe(2);
    expect(detailCount(entry({ status: 'skipped', skip_reason: 'r', notices: undefined }))).toBe(1);
  });
});
