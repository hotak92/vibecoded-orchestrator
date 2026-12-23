// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { get } from 'svelte/store';
import {
  ADVANCED_MODE_KEY,
  createAdvancedModeStore,
  readAdvancedMode,
  writeAdvancedMode,
} from './advanced-mode';
import { filterNavGroups, splitNavRows } from '../nav-visibility';

function fakeStorage(initial: Record<string, string> = {}) {
  const data = { ...initial };
  return {
    data,
    getItem: (k: string) => (k in data ? data[k] : null),
    setItem: (k: string, v: string) => {
      data[k] = v;
    },
  };
}

describe('advanced-mode store', () => {
  it('is OFF by default (nothing stored)', () => {
    expect(readAdvancedMode(fakeStorage())).toBe(false);
    expect(get(createAdvancedModeStore(fakeStorage()))).toBe(false);
  });

  it('is OFF when there is no storage at all', () => {
    expect(readAdvancedMode(null)).toBe(false);
    const store = createAdvancedModeStore(null);
    store.set(true); // must not throw
    expect(get(store)).toBe(true);
  });

  it('treats anything but an explicit "1" as OFF', () => {
    for (const v of ['0', 'true', '', 'yes', '2']) {
      expect(readAdvancedMode(fakeStorage({ [ADVANCED_MODE_KEY]: v }))).toBe(false);
    }
    expect(readAdvancedMode(fakeStorage({ [ADVANCED_MODE_KEY]: '1' }))).toBe(true);
  });

  it('does not crash when storage throws', () => {
    const boom = {
      getItem: () => {
        throw new Error('denied');
      },
      setItem: () => {
        throw new Error('denied');
      },
    };
    expect(readAdvancedMode(boom)).toBe(false);
    expect(() => writeAdvancedMode(boom, true)).not.toThrow();
  });

  it('persists set() and toggle(), and a new store reads the saved choice back', () => {
    const storage = fakeStorage();
    const store = createAdvancedModeStore(storage);
    store.set(true);
    expect(storage.data[ADVANCED_MODE_KEY]).toBe('1');
    expect(get(createAdvancedModeStore(storage))).toBe(true);
    store.toggle();
    expect(get(store)).toBe(false);
    expect(storage.data[ADVANCED_MODE_KEY]).toBe('0');
    expect(get(createAdvancedModeStore(storage))).toBe(false);
  });
});

describe('filterNavGroups', () => {
  const groups = [
    { label: 'Workspace', items: [{ id: 'home' }, { id: 'modules', advanced: true }] },
    { label: 'Knowledge', items: [{ id: 'kg', advanced: true }] },
    { label: 'System', items: [{ id: 'prefs' }, { id: 'hub', advanced: true }] },
  ];

  it('keeps only basic entries when advanced is OFF and drops emptied groups', () => {
    const out = filterNavGroups(groups, false);
    expect(out.map((g) => g.label)).toEqual(['Workspace', 'System']);
    expect(out[0].items.map((i) => i.id)).toEqual(['home']);
    expect(out[1].items.map((i) => i.id)).toEqual(['prefs']);
  });

  it('shows everything when advanced is ON', () => {
    const out = filterNavGroups(groups, true);
    expect(out.map((g) => g.items.length)).toEqual([2, 1, 2]);
  });

  it('does not mutate its input', () => {
    filterNavGroups(groups, false);
    expect(groups[0].items).toHaveLength(2);
  });
});

describe('splitNavRows', () => {
  const groups = [
    { label: 'Workspace', items: [{ id: 'home' }, { id: 'modules', advanced: true }, { id: 'store' }] },
    { label: 'Knowledge', items: [{ id: 'kg', advanced: true }] },
    { label: 'System', items: [{ id: 'prefs' }] },
  ];

  it('puts the everyday entries on the first row, in order, and the technical ones by group', () => {
    const { basic, advanced } = splitNavRows(groups);
    expect(basic.map((i) => i.id)).toEqual(['home', 'store', 'prefs']);
    expect(advanced.map((g) => g.label)).toEqual(['Workspace', 'Knowledge']);
    expect(advanced[0].items.map((i) => i.id)).toEqual(['modules']);
  });

  it('has no second row when Advanced settings is off', () => {
    const { basic, advanced } = splitNavRows(filterNavGroups(groups, false));
    expect(basic.map((i) => i.id)).toEqual(['home', 'store', 'prefs']);
    expect(advanced).toEqual([]);
  });
});
