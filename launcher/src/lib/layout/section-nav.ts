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
 *  the menu bar's "Preferences → Update options" while Preferences is open). `prev`
 *  is the `?section=` value last seen, `next` the current one: a new,
 *  non-empty value is adopted; anything else keeps the current selection. */
export function sectionToAdopt(prev: string | null, next: string | null): string | null {
  return next !== null && next !== prev ? next : null;
}
