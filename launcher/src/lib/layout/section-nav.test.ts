// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import {
  dotLabel,
  filterSections,
  groupDot,
  groupIsOpen,
  missingRequestedSection,
  resolveSection,
  SECTION_SWITCH_STATE_KEY,
  sectionFromUrl,
  sectionNavTarget,
  sectionToAdopt,
  sectionToRestore,
  shouldResetScroll,
  toggleGroupChoice,
  urlWithSection,
  type SectionGroup,
} from './section-nav';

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

describe('sectionNavTarget (a menu choice is a real navigation)', () => {
  it('navigates to the chosen section, keeping other parameters', () => {
    expect(sectionNavTarget(new URL('http://x/preferences?a=1&section=embed'), 'store')).toBe('/preferences?a=1&section=store');
    expect(sectionNavTarget(new URL('http://x/preferences'), 'store')).toBe('/preferences?section=store');
  });
  it('does not navigate when the URL already names the section', () => {
    expect(sectionNavTarget(new URL('http://x/preferences?section=store'), 'store')).toBeNull();
  });
  it('S1/F2: after a menu choice, a link back to the previously linked section is adopted', () => {
    // A link opened `store`; the user then picked `embed` in the menu.
    let url = new URL('http://x/preferences?section=store');
    let last = sectionFromUrl(url);
    const target = sectionNavTarget(url, 'embed');
    expect(target).not.toBeNull();
    url = new URL(target!, 'http://x');
    // The navigation updates page.url, so the adopt effect records `embed`...
    expect(sectionToAdopt(last, sectionFromUrl(url))).toBe('embed');
    last = sectionFromUrl(url);
    // ...and the same `store` link again switches the section (it did nothing
    // with the shallow replaceState, which left page.url on `store`).
    expect(sectionToAdopt(last, 'store')).toBe('store');
  });
});

describe('shouldResetScroll', () => {
  const mark = { [SECTION_SWITCH_STATE_KEY]: true };
  it('keeps the scroll for an anchor and for an in-page section switch', () => {
    expect(shouldResetScroll('#x', {}, false)).toBe(false);
    expect(shouldResetScroll('', mark, true)).toBe(false);
  });
  it('resets it for any other navigation', () => {
    expect(shouldResetScroll('', {}, true)).toBe(true); // a link to another ?section= of this page
    expect(shouldResetScroll(null, mark, false)).toBe(true); // Back to an entry that carries the mark
    expect(shouldResetScroll(undefined, null, false)).toBe(true);
  });
});

describe('missingRequestedSection / sectionToRestore', () => {
  const basic = [G[0]];
  it('names a requested section the menu does not list, nothing otherwise', () => {
    expect(missingRequestedSection(basic, 'store')).toBe('store');
    expect(missingRequestedSection(G, 'store')).toBeNull();
    expect(missingRequestedSection(basic, null)).toBeNull();
  });
  it('restores the requested section once the menu lists it', () => {
    expect(sectionToRestore(G, 'store', 'store')).toBe('store');
  });
  it('restores nothing when it is still missing, was never missing, or the URL moved on', () => {
    expect(sectionToRestore(basic, 'store', 'store')).toBeNull();
    expect(sectionToRestore(G, null, 'store')).toBeNull();
    expect(sectionToRestore(G, 'store', 'embed')).toBeNull();
  });
});

describe('groupIsOpen / groupDot', () => {
  const mem = G[0];
  const comp = G[1];
  it('opens the group of the section on screen, and every group while searching', () => {
    expect(groupIsOpen(comp, 'store', '', new Set())).toBe(true);
    expect(groupIsOpen(mem, 'store', '', new Set())).toBe(false);
    expect(groupIsOpen(mem, 'store', 'emb', new Set())).toBe(true);
  });
  it('keeps a group the user opened open', () => {
    expect(groupIsOpen(mem, 'store', '', new Set(['Memory and search']))).toBe(true);
  });
  it('keeps purple groups closed by default unless the page asks for them open', () => {
    expect(groupIsOpen(comp, 'embed', '', new Set())).toBe(false);
    expect(groupIsOpen(comp, 'embed', '', new Set(), {})).toBe(false);
    expect(groupIsOpen(comp, 'embed', '', new Set(), { advancedOpenByDefault: false })).toBe(false);
    expect(groupIsOpen(comp, 'embed', '', new Set(), { advancedOpenByDefault: true })).toBe(true);
    // Only the purple groups: a plain one still starts closed.
    expect(groupIsOpen(mem, 'store', '', new Set(), { advancedOpenByDefault: true })).toBe(false);
  });
  it('keeps a purple group the user closed by hand closed', () => {
    const closed = new Set(['This computer']);
    expect(groupIsOpen(comp, 'embed', '', new Set(), { advancedOpenByDefault: true, closed })).toBe(false);
    // A closed set without the default changes nothing.
    expect(groupIsOpen(comp, 'embed', '', new Set(), { closed })).toBe(false);
  });
  it('leaves the current-section and search rules above a group closed by hand', () => {
    const options = { advancedOpenByDefault: true, closed: new Set(['This computer', 'Memory and search']) };
    expect(groupIsOpen(comp, 'store', '', new Set(), options)).toBe(true);
    expect(groupIsOpen(comp, 'embed', 'stor', new Set(), options)).toBe(true);
    expect(groupIsOpen(mem, 'store', 'emb', new Set(), options)).toBe(true);
    expect(groupIsOpen(mem, 'store', '', new Set(), options)).toBe(false);
  });
  it('records a click on a group heading as the newer choice', () => {
    // Closing a group that starts open...
    let sets = toggleGroupChoice('This computer', true, new Set(), new Set());
    expect([...sets.opened]).toEqual([]);
    expect([...sets.closed]).toEqual(['This computer']);
    expect(groupIsOpen(comp, 'embed', '', sets.opened, { advancedOpenByDefault: true, closed: sets.closed })).toBe(false);
    // ...and opening it again.
    sets = toggleGroupChoice('This computer', false, sets.opened, sets.closed);
    expect([...sets.opened]).toEqual(['This computer']);
    expect([...sets.closed]).toEqual([]);
    expect(groupIsOpen(comp, 'embed', '', sets.opened, { advancedOpenByDefault: true, closed: sets.closed })).toBe(true);
    // A plain group opened by hand closes again on the next click.
    sets = toggleGroupChoice('Memory and search', false, new Set(), new Set());
    expect(groupIsOpen(mem, 'store', '', sets.opened, { closed: sets.closed })).toBe(true);
    sets = toggleGroupChoice('Memory and search', true, sets.opened, sets.closed);
    expect(groupIsOpen(mem, 'store', '', sets.opened, { closed: sets.closed })).toBe(false);
  });
  it('does not change the sets it is given', () => {
    const opened = new Set(['a']);
    const closed = new Set(['b']);
    toggleGroupChoice('a', true, opened, closed);
    toggleGroupChoice('b', false, opened, closed);
    expect([...opened]).toEqual(['a']);
    expect([...closed]).toEqual(['b']);
  });
  it('shows the most urgent dot of a group', () => {
    expect(groupDot(comp)).toBe('warn');
    expect(groupDot(mem)).toBeNull();
    expect(groupDot({ label: 'x', items: [{ id: 'a', label: 'a', dot: 'warn' }, { id: 'b', label: 'b', dot: 'error' }] })).toBe('error');
  });
});
