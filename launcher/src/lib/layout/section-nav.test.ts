// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { dotLabel, filterSections, resolveSection, sectionFromUrl, sectionToAdopt, urlWithSection, type SectionGroup } from './section-nav';

const G: SectionGroup[] = [
  { label: 'Memory and search', items: [{ id: 'embed', label: 'Embedding profile', keywords: ['qwen3', 'arctic'] }, { id: 'retr', label: 'Retrieval tuning' }] },
  { label: 'This computer', advanced: true, items: [{ id: 'store', label: 'Storage', dot: 'warn' }] },
];

describe('filterSections', () => {
  it('returns everything for an empty query', () => {
    expect(filterSections(G, '  ').map((g) => g.items.length)).toEqual([2, 1]);
  });
  it('matches label, keywords and group label, every word, ignoring case and accents', () => {
    expect(filterSections(G, 'QWEN3')[0].items.map((i) => i.id)).toEqual(['embed']);
    expect(filterSections(G, 'computer stor')[0].items.map((i) => i.id)).toEqual(['store']);
    expect(filterSections(G, 'retrieval tunìng')[0].items.map((i) => i.id)).toEqual(['retr']);
  });
  it('drops groups with no match', () => {
    expect(filterSections(G, 'storage').map((g) => g.label)).toEqual(['This computer']);
    expect(filterSections(G, 'nothing here')).toEqual([]);
  });
});

describe('resolveSection', () => {
  it('keeps a known id', () => expect(resolveSection(G, 'store')).toBe('store'));
  it('falls back to the first section for an unknown or missing id', () => {
    expect(resolveSection(G, 'gone')).toBe('embed');
    expect(resolveSection(G, null)).toBe('embed');
  });
  it('is null when there are no sections', () => expect(resolveSection([], 'x')).toBeNull());
});

describe('section URL', () => {
  it('reads ?section=', () => {
    expect(sectionFromUrl(new URL('http://x/preferences?section=embed'))).toBe('embed');
    expect(sectionFromUrl(new URL('http://x/preferences'))).toBeNull();
    expect(sectionFromUrl(new URL('http://x/preferences?section='))).toBeNull();
  });
  it('writes ?section= keeping other parameters', () => {
    expect(urlWithSection(new URL('http://x/p?tab=a#h'), 'embed')).toBe('/p?tab=a&section=embed#h');
  });
});

describe('dotLabel', () => {
  it('names every dot in words, including the grey "not running" one', () => {
    expect(dotLabel('ok')).toBe('healthy');
    expect(dotLabel('warn')).toBe('needs attention');
    expect(dotLabel('error')).toBe('error');
    expect(dotLabel('off')).toBe('not running');
  });
});

describe('sectionToAdopt', () => {
  it('adopts a new ?section= value', () => {
    expect(sectionToAdopt('embed', 'store')).toBe('store');
    expect(sectionToAdopt(null, 'store')).toBe('store');
  });
  it('keeps the selection when the value did not change or was removed', () => {
    expect(sectionToAdopt('store', 'store')).toBeNull();
    expect(sectionToAdopt('store', null)).toBeNull();
  });
});
