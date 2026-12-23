// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The "left menu, one section at a time" layout (approved GUI mockup,
// 2026-12-04, pattern A) used by every text-heavy page: Preferences,
// Services, the project page, Secrets, the glossary wiki. This file holds the
// pure rules (search, which section is shown, URL round-trip) so they are
// unit-tested; `SectionLayout.svelte` only renders them.

/** `off`: grey, "not running" for something optional (a stopped model
 *  gateway is a choice, not a fault). */
export type SectionDot = 'ok' | 'warn' | 'error' | 'off' | null;

/** What a screen reader hears for a dot (the colour alone says nothing). */
export function dotLabel(dot: Exclude<SectionDot, null>): string {
  switch (dot) {
    case 'ok':
      return 'healthy';
    case 'warn':
      return 'needs attention';
    case 'error':
      return 'error';
    case 'off':
      return 'not running';
  }
}

export interface SectionItem {
  id: string;
  label: string;
  /** Extra words the search box also matches (e.g. the section's options). */
  keywords?: string[];
  /** Small status dot beside the entry: healthy, needs attention, error, not running. */
  dot?: SectionDot;
  /** Shown in purple: only listed while Advanced settings is on. */
  advanced?: boolean;
}

export interface SectionGroup {
  label: string;
  /** Group heading in purple (an Advanced-only group). */
  advanced?: boolean;
  items: SectionItem[];
}

function norm(s: string): string {
  return s.toLowerCase().normalize('NFKD').replace(/[\u0300-\u036f]/g, '').trim();
}

/** Groups whose entries match `query` (label or keywords, case- and
 *  accent-insensitive, every word must match). Empty groups are dropped; an
 *  empty query returns the groups unchanged. */
export function filterSections(groups: readonly SectionGroup[], query: string): SectionGroup[] {
  const words = norm(query).split(/\s+/).filter(Boolean);
  if (words.length === 0) return groups.map((g) => ({ ...g, items: [...g.items] }));
  const out: SectionGroup[] = [];
  for (const g of groups) {
    const items = g.items.filter((it) => {
      const hay = norm([it.label, g.label, ...(it.keywords ?? [])].join(' '));
      return words.every((w) => hay.includes(w));
    });
    if (items.length > 0) out.push({ ...g, items });
  }
  return out;
}

export function allSectionIds(groups: readonly SectionGroup[]): string[] {
  return groups.flatMap((g) => g.items.map((i) => i.id));
}

/** The section to show: `wanted` when it exists, else the first one, else
 *  null (no sections at all). A hidden or stale id never leaves the page
 *  blank. */
export function resolveSection(groups: readonly SectionGroup[], wanted: string | null | undefined): string | null {
  const ids = allSectionIds(groups);
  if (wanted && ids.includes(wanted)) return wanted;
  return ids[0] ?? null;
}

/** The section id carried by a URL (`?section=<id>`), so a link can open a
 *  page on one section ("Preferences > Embedding profile"). */
export function sectionFromUrl(url: URL): string | null {
  const v = url.searchParams.get('section');
  return v && v.trim() !== '' ? v : null;
}

/** `url` with `?section=<id>` set (other parameters kept). */
export function urlWithSection(url: URL, id: string): string {
  const next = new URL(url.href);
  next.searchParams.set('section', id);
  return `${next.pathname}${next.search}${next.hash}`;
}

/** The section a page already on screen should switch to after its URL
 *  changed (a link or `goto` to the same page with another `?section=`, e.g.
 *  the menu bar's "Preferences → Updates" while Preferences is open). `prev`
 *  is the `?section=` value last seen, `next` the current one: a new,
 *  non-empty value is adopted; anything else keeps the current selection. */
export function sectionToAdopt(prev: string | null, next: string | null): string | null {
  return next !== null && next !== prev ? next : null;
}

/** Where a section choice made ON the page should navigate: `url` with
 *  `?section=<id>`, or null when the URL already names that section (no
 *  navigation needed). The choice is a real (replaceState) navigation, not a
 *  shallow `history.replaceState`, so the router's `page.url` always names
 *  the section on screen. With the shallow form `page.url` kept the last
 *  REAL navigation's section, and a later link to that same section was
 *  ignored by `sectionToAdopt` (review findings S1 / F2, 2026-12-04). */
export function sectionNavTarget(url: URL, id: string): string | null {
  return sectionFromUrl(url) === id ? null : urlWithSection(url, id);
}

/** Key the in-page section switch puts in the navigation's page state, so
 *  the shell's scroll-to-top-on-navigation leaves it alone (a menu click is
 *  not a new page). */
export const SECTION_SWITCH_STATE_KEY = 'vcoSectionSwitch';

/** Whether the shell should reset its scroll after a navigation: not for an
 *  in-page anchor (`hash`), not for an in-page section switch (same path,
 *  marked in the page state); yes for everything else, links to another
 *  `?section=` of the same page included (the user asked to be taken
 *  somewhere) and a Back to a page whose history entry carries the mark. */
export function shouldResetScroll(toHash: string | null | undefined, state: unknown, samePath: boolean): boolean {
  if (toHash) return false;
  const marked =
    !!state && typeof state === 'object' && (state as Record<string, unknown>)[SECTION_SWITCH_STATE_KEY] === true;
  return !(samePath && marked);
}

/** A section the URL asks for that is not in the menu right now (e.g. an
 *  Advanced-only Preferences section while Advanced settings is off), or
 *  null. The page shows a notice for it instead of silently showing the
 *  fallback section. */
export function missingRequestedSection(groups: readonly SectionGroup[], requested: string | null): string | null {
  return requested !== null && !allSectionIds(groups).includes(requested) ? requested : null;
}

/** After the menu changed: the section to switch to because the URL asked
 *  for it while it was missing and it is now listed (the user turned
 *  Advanced settings on from the notice). `wasMissing` is the previous
 *  `missingRequestedSection`. Anything else keeps the selection. */
export function sectionToRestore(
  groups: readonly SectionGroup[],
  wasMissing: string | null,
  requested: string | null,
): string | null {
  if (wasMissing === null || requested !== wasMissing) return null;
  return allSectionIds(groups).includes(requested) ? requested : null;
}

export interface GroupOpenOptions {
  /** Purple (`advanced`) groups start open. Off by default: on a page with
   *  several such groups (Preferences) that would bring the long menu back.
   *  The project page turns it on for its one "Advanced" group. */
  advancedOpenByDefault?: boolean;
  /** Groups the user closed by hand: a group that starts open stays closed. */
  closed?: ReadonlySet<string>;
}

/** Whether a menu group shows its entries. The group holding the section on
 *  screen is always open, and every group is open while searching (a match
 *  must never hide in a closed group); otherwise the groups the user opened,
 *  and - with `advancedOpenByDefault` - the purple groups the user did not
 *  close. Keeps a long menu short (owner feedback 2026-12-04: "it looks
 *  like an endless scrolling list"). */
export function groupIsOpen(
  group: SectionGroup,
  current: string | null,
  query: string,
  opened: ReadonlySet<string>,
  options: GroupOpenOptions = {},
): boolean {
  if (query.trim() !== '') return true;
  if (current !== null && group.items.some((i) => i.id === current)) return true;
  if (opened.has(group.label)) return true;
  if (options.closed?.has(group.label)) return false;
  return options.advancedOpenByDefault === true && group.advanced === true;
}

/** The by-hand sets after a click on the heading of group `label`, which
 *  was showing as `isOpen`: the click closes an open group and opens a
 *  closed one, and the newer choice replaces the older. */
export function toggleGroupChoice(
  label: string,
  isOpen: boolean,
  opened: ReadonlySet<string>,
  closed: ReadonlySet<string>,
): { opened: Set<string>; closed: Set<string> } {
  const nextOpened = new Set(opened);
  const nextClosed = new Set(closed);
  if (isOpen) {
    nextOpened.delete(label);
    nextClosed.add(label);
  } else {
    nextClosed.delete(label);
    nextOpened.add(label);
  }
  return { opened: nextOpened, closed: nextClosed };
}

/** The dot a closed group shows: its most urgent entry (error > warn), so a
 *  problem inside a closed group stays visible. */
export function groupDot(group: SectionGroup): 'error' | 'warn' | null {
  if (group.items.some((i) => i.dot === 'error')) return 'error';
  if (group.items.some((i) => i.dot === 'warn')) return 'warn';
  return null;
}
