// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import {
  GLOSSARY_CATEGORIES,
  UNCATEGORISED,
  allEntries,
  getEntry,
  groupGlossary,
  initialOf,
  lettersInUse,
  relatedEntries,
  type GlossaryEntry,
} from './glossary';

const e = (key: string, label: string, category?: string, related?: string[]): GlossaryEntry => ({
  key,
  label,
  short: label,
  category,
  related,
});

describe('glossary data', () => {
  const all = allEntries();

  it('has the 16 terms, each in a known category', () => {
    expect(all).toHaveLength(16);
    for (const x of all) expect(GLOSSARY_CATEGORIES).toContain(x.category);
  });

  it('every related key and every page link resolves', () => {
    for (const x of all) {
      for (const k of x.related ?? []) expect(getEntry(k), `${x.key} -> ${k}`).toBeTruthy();
      for (const u of x.usedIn ?? []) expect(u.href.startsWith('/')).toBe(true);
      expect(relatedEntries(x)).toHaveLength((x.related ?? []).length);
    }
  });

  it('keys are unique', () => {
    expect(new Set(all.map((x) => x.key)).size).toBe(all.length);
  });
});

describe('groupGlossary', () => {
  const list = [
    e('b', 'Beta', 'Licenses'),
    e('a', 'alpha', 'Licenses'),
    e('k', 'Kappa', 'Memory and search'),
    e('z', 'Zeta', 'Zzz custom'),
    e('n', 'Nothing'),
  ];

  it('orders categories as listed, then unknown ones, entries A-Z', () => {
    const g = groupGlossary(list);
    expect(g.map((x) => x.category)).toEqual(['Memory and search', 'Licenses', UNCATEGORISED, 'Zzz custom']);
    expect(g[1].entries.map((x) => x.label)).toEqual(['alpha', 'Beta']);
  });

  it('keeps only one letter when asked, dropping empty groups', () => {
    const g = groupGlossary(list, 'A');
    expect(g).toEqual([{ category: 'Licenses', entries: [list[1]] }]);
    expect(groupGlossary(list, 'Q')).toEqual([]);
  });

  it('handles an empty list', () => {
    expect(groupGlossary([])).toEqual([]);
  });
});

describe('letters', () => {
  it('upper-cases initials and files non-letters under #', () => {
    expect(initialOf(e('x', 'embedding'))).toBe('E');
    expect(initialOf(e('x', '3D model'))).toBe('#');
    expect([...lettersInUse([e('a', 'alpha'), e('b', 'Apple'), e('c', 'Code')])].sort()).toEqual(['A', 'C']);
  });
});

describe('relatedEntries', () => {
  it('skips unknown keys and the entry itself', () => {
    const x = e('kg', 'Knowledge Graph', 'Licenses', ['kg', 'no-such-term', 'embedding']);
    expect(relatedEntries(x).map((r) => r.key)).toEqual(['embedding']);
  });
});
