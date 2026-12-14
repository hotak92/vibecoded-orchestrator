// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.111 — the usage card's per-KEY blocks (`usageGroups`, `keyGroupLabel`):
// one block per key when a provider's key choice lists several, one per
// provider otherwise.

import { describe, it, expect } from 'vitest';
import { keyGroupLabel, usageGroups, type UsageVendor, type UsageWindow } from './subscription-usage';

function win(id: string, percent: number | null): UsageWindow {
  return {
    id,
    label: id,
    kind: 'percent',
    percent,
    resets_at: '2026-12-14T20:00:00Z',
    source: 'endpoint',
    fetched_at: '2026-12-14T18:00:00Z',
    unknown_reason: percent === null ? 'not_reported' : null,
  };
}

function vendor(over: Partial<UsageVendor> = {}): UsageVendor {
  return {
    id: 'zai',
    label: 'Z.ai',
    name: 'Z.ai',
    state: 'ok',
    problem: null,
    plan: 'pro',
    windows: [win('5h', 40), win('week', 12)],
    ...over,
  };
}

describe('usageGroups', () => {
  it('a provider with one key (no keys list) is one block, no key line', () => {
    const groups = usageGroups(vendor());
    expect(groups).toHaveLength(1);
    expect(groups[0].key).toBeNull();
    expect(groups[0].windows.map((w) => w.id)).toEqual(['5h', 'week']);
  });

  it('a keys list of one is still the single-block case', () => {
    const groups = usageGroups(
      vendor({ keys: [{ name: 'glm_api_key', in_use: true, state: 'checked', checked_at: null, plan: null, windows: [] }] }),
    );
    expect(groups).toHaveLength(1);
    expect(groups[0].key).toBeNull();
  });

  it('several keys: one block per key, the one in use first with the live windows', () => {
    const groups = usageGroups(
      vendor({
        keys: [
          { name: 'glm_api_key', in_use: false, state: 'checked', checked_at: '2026-12-14T16:00:00Z',
            plan: 'pro', windows: [win('5h', 100)] },
          { name: 'glm_api_key_2', in_use: true, state: 'checked', checked_at: '2026-12-14T18:00:00Z',
            plan: 'pro', windows: [win('5h', 1)] },
          { name: 'glm_api_key_3', in_use: false, state: 'not_checked', checked_at: null, plan: null, windows: [] },
        ],
      }),
    );
    expect(groups.map((g) => g.key)).toEqual(['glm_api_key_2', 'glm_api_key', 'glm_api_key_3']);
    // The key in use shows the provider's live windows, not its kept copy.
    expect(groups[0].windows.map((w) => w.percent)).toEqual([40, 12]);
    expect(groups[1].windows.map((w) => w.percent)).toEqual([100]);
    expect(groups[2]).toMatchObject({ checked: false, windows: [] });
  });
});

describe('keyGroupLabel', () => {
  const now = Date.parse('2026-12-14T18:00:00Z');

  it('names the key and its role', () => {
    expect(keyGroupLabel({ key: null, inUse: true, checked: true, checkedAt: null, windows: [] }, now)).toBe('');
    expect(keyGroupLabel({ key: 'k2', inUse: true, checked: true, checkedAt: null, windows: [] }, now)).toBe(
      'k2 · in use',
    );
    expect(keyGroupLabel({ key: 'k3', inUse: false, checked: false, checkedAt: null, windows: [] }, now)).toBe(
      'k3 · not checked',
    );
    expect(
      keyGroupLabel({ key: 'k1', inUse: false, checked: true, checkedAt: '2026-12-14T16:00:00Z', windows: [] }, now),
    ).toBe('k1 · last reading 2h ago');
  });
});
