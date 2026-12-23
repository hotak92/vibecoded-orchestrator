// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Pure rules behind the Knowledge Graph page's five views (Kanban by
// status, List, Table, Timeline by update month, Graph) and its always-
// visible filters. Kept free of Svelte and Tauri so every rule is unit-
// tested (`kg-view.test.ts`); the page and `KgViews.svelte` only render.

import type { ViewIcon } from '$lib/layout/view-icons';
import type { KgCollectionAccess, KgNode } from '$lib/types/project-state';

/** The collection the page opens on: the project's own notes, by the owner
 *  and kind the backend reports (the orchestrator root's own notes are the
 *  shared ones). Null when the project has none stored: the page then says
 *  so, it never opens someone else's notes or the project's docs instead. */
export function defaultCollection(
  cols: readonly KgCollectionAccess[],
  projectId: string,
): string | null {
  const own = cols.filter((c) => c.owner_project_id === projectId);
  return (own.find((c) => c.kind === 'knowledge') ?? own.find((c) => c.kind === 'shared'))?.name ?? null;
}

/** What was picked in the KG page's "Show" selector (a `KgShowOption` key),
 *  and the project it was picked in. */
export interface BrowsedCollection {
  projectId: string;
  collection: string;
}

/** The pick to show for `projectId`: the browsed one only when it was
 *  picked in that project, so a project switch never loads the previous
 *  project's collection with the new project id (review M6). */
export function collectionForProject(
  browsing: BrowsedCollection | null,
  projectId: string | null | undefined,
): string | null {
  return browsing && projectId && browsing.projectId === projectId ? browsing.collection : null;
}

/** Whether the tag filter must be sent to the backend: only when the
 *  collection is larger than what was loaded (the loaded subset cannot
 *  answer a tag query for the whole collection; review F5). The value is
 *  the `tagFilter` argument of `kg_load_graph`. */
export function kgServerTagFilter(collectionTruncated: boolean, tag: string): string[] | null {
  return collectionTruncated && tag !== '' ? [tag] : null;
}

/** Colour per KG node type (cards, table, graph); other types get grey. */
export const KG_TYPE_COLORS: Record<string, string> = {
  concept: '#7b5fff',
  tool: '#00bfa6',
  project: '#3aa3ff',
  research: '#ff6f9e',
  model: '#ffc846',
  hardware: '#8fa0c8',
};

export function typeColor(type: string): string {
  return KG_TYPE_COLORS[type] ?? '#8fa0c8';
}

/** The four statuses the KG frontmatter uses, in Kanban column order. */
export const KG_STATUSES = ['active', 'idea', 'deprecated', 'archived'] as const;

/** Bucket for a note whose collection or frontmatter carries no status. */
export const NO_STATUS = 'no status';

/** Bucket for a note with no (or an unreadable) update date. */
export const NO_DATE = 'no-date';

export type KgViewId = 'kanban' | 'list' | 'table' | 'timeline' | 'graph';

export const KG_VIEWS: { id: KgViewId; label: string; icon: ViewIcon; hint: string }[] = [
  { id: 'kanban', label: 'Kanban', icon: 'kanban', hint: 'Kanban: notes in columns' },
  { id: 'list', label: 'List', icon: 'list', hint: 'List: one note per row' },
  { id: 'table', label: 'Table', icon: 'table', hint: 'Table: notes with their details' },
  { id: 'timeline', label: 'Timeline', icon: 'timeline', hint: 'Timeline: notes by month changed' },
  { id: 'graph', label: 'Graph', icon: 'graph', hint: 'Graph: how notes link to each other' },
];

export interface KgFilters {
  /** Plain-text narrowing over title, excerpt and tags (case-insensitive). */
  text: string;
  /** node_type, '' = all. */
  type: string;
  /** One tag, '' = all. */
  tag: string;
  /** A status or NO_STATUS, '' = all. */
  status: string;
  /** '' = all; '*' = shared with every project; otherwise a project id the
   *  note is shared with (explicitly, or through '*'). */
  project: string;
  /** Only notes shared with at least one other project. */
  sharedOnly: boolean;
}

export const EMPTY_KG_FILTERS: KgFilters = {
  text: '',
  type: '',
  tag: '',
  status: '',
  project: '',
  sharedOnly: false,
};

/** The status a note is filed under: its own (lower-cased) or NO_STATUS. */
export function statusOf(n: Pick<KgNode, 'status'>): string {
  const s = (n.status ?? '').trim().toLowerCase();
  return s === '' ? NO_STATUS : s;
}

function grantsOf(n: Pick<KgNode, 'cross_project_access'>): string[] {
  return n.cross_project_access ?? [];
}

export function isShared(n: Pick<KgNode, 'cross_project_access'>): boolean {
  return grantsOf(n).length > 0;
}

export function isSharedWithAll(n: Pick<KgNode, 'cross_project_access'>): boolean {
  return grantsOf(n).includes('*');
}

/** Notes matching every active filter. */
export function filterKgNodes<T extends KgNode>(nodes: readonly T[], f: KgFilters): T[] {
  const words = f.text.toLowerCase().split(/\s+/).filter(Boolean);
  return nodes.filter((n) => {
    if (f.type && n.node_type !== f.type) return false;
    if (f.tag && !(n.tags ?? []).includes(f.tag)) return false;
    if (f.status && statusOf(n) !== f.status) return false;
    if (f.sharedOnly && !isShared(n)) return false;
    if (f.project === '*' && !isSharedWithAll(n)) return false;
    if (f.project && f.project !== '*') {
      const g = grantsOf(n);
      if (!g.includes('*') && !g.includes(f.project)) return false;
    }
    if (words.length > 0) {
      const hay = [n.title, n.excerpt, ...(n.tags ?? [])].join(' ').toLowerCase();
      if (!words.every((w) => hay.includes(w))) return false;
    }
    return true;
  });
}

/** Sorted distinct node types / tags / statuses present in `nodes`. */
export function distinctTypes(nodes: readonly KgNode[]): string[] {
  return [...new Set(nodes.map((n) => n.node_type).filter(Boolean))].sort();
}

/** `n` with each tag once. Tags arrive exactly as stored, and a note can
 *  repeat one (`tags: [vco, hooks, vco]`); the views key their tag loops by
 *  the tag, and a repeated key throws `each_key_duplicate` in production
 *  (review F1, 2026-12-04). The page applies this to every row it loads. */
export function withDistinctTags<T extends KgNode>(n: T): T {
  const tags = n.tags ?? [];
  const once = [...new Set(tags)];
  return once.length === tags.length && n.tags ? n : { ...n, tags: once };
}

export function distinctTags(nodes: readonly KgNode[]): string[] {
  return [...new Set(nodes.flatMap((n) => n.tags ?? []))].sort((a, b) => a.localeCompare(b));
}

/** Statuses for the filter: the four known ones first, then any other value
 *  found in the data, then NO_STATUS when some note lacks one. */
export function distinctStatuses(nodes: readonly KgNode[]): string[] {
  const seen = new Set(nodes.map(statusOf));
  const known: string[] = KG_STATUSES.filter((s) => seen.has(s));
  const extra = [...seen].filter((s) => s !== NO_STATUS && !known.includes(s)).sort();
  return [...known, ...extra, ...(seen.has(NO_STATUS) ? [NO_STATUS] : [])];
}

/** Project ids notes are shared with (excluding '*'). */
export function distinctGrantees(nodes: readonly KgNode[]): string[] {
  return [...new Set(nodes.flatMap((n) => grantsOf(n)).filter((g) => g !== '*'))].sort();
}

export interface StatusColumn<T> {
  status: string;
  nodes: T[];
}

/** Kanban columns: always the four known statuses (empty ones included, so
 *  the board keeps its shape), then a column per unknown status and a
 *  NO_STATUS column only when some note needs it. Notes newest first. */
export function groupByStatus<T extends KgNode>(nodes: readonly T[]): StatusColumn<T>[] {
  const by = new Map<string, T[]>();
  for (const s of KG_STATUSES) by.set(s, []);
  for (const n of sortByUpdated(nodes)) {
    const s = statusOf(n);
    if (!by.has(s)) by.set(s, []);
    by.get(s)!.push(n);
  }
  const order = [...KG_STATUSES as readonly string[]];
  const extra = [...by.keys()].filter((s) => !order.includes(s) && s !== NO_STATUS).sort();
  const cols = [...order, ...extra];
  if ((by.get(NO_STATUS) ?? []).length > 0) cols.push(NO_STATUS);
  return cols.map((status) => ({ status, nodes: by.get(status) ?? [] }));
}

/** Milliseconds of `updated_at`, or null when absent or unparseable. */
export function updatedMs(n: Pick<KgNode, 'updated_at'>): number | null {
  if (!n.updated_at) return null;
  const t = Date.parse(n.updated_at);
  return Number.isNaN(t) ? null : t;
}

/** Newest first; undated notes last, then by title. */
export function sortByUpdated<T extends KgNode>(nodes: readonly T[]): T[] {
  return [...nodes].sort((a, b) => {
    const ta = updatedMs(a);
    const tb = updatedMs(b);
    if (ta !== null && tb !== null && ta !== tb) return tb - ta;
    if (ta === null && tb !== null) return 1;
    if (tb === null && ta !== null) return -1;
    return a.title.localeCompare(b.title);
  });
}

export interface MonthGroup<T> {
  /** `YYYY-MM` (UTC), or NO_DATE. */
  key: string;
  label: string;
  nodes: T[];
}

/** Timeline groups by update month (UTC), newest month first; undated notes
 *  in a final "No update date" group. */
export function groupByMonth<T extends KgNode>(nodes: readonly T[]): MonthGroup<T>[] {
  const groups = new Map<string, MonthGroup<T>>();
  for (const n of sortByUpdated(nodes)) {
    const t = updatedMs(n);
    let key = NO_DATE;
    let label = 'No update date';
    if (t !== null) {
      const d = new Date(t);
      key = `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, '0')}`;
      label = d.toLocaleDateString('en-GB', { month: 'long', year: 'numeric', timeZone: 'UTC' });
    }
    if (!groups.has(key)) groups.set(key, { key, label, nodes: [] });
    groups.get(key)!.nodes.push(n);
  }
  return [...groups.values()];
}

/** "28 Nov 2026", or '-' when there is no usable date. */
export function formatUpdated(n: Pick<KgNode, 'updated_at'>): string {
  const t = updatedMs(n);
  if (t === null) return '-';
  return new Date(t).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
}

/** Access label shown in the table: shared with everyone, with N projects,
 *  or private to the collection. */
export function accessLabel(n: Pick<KgNode, 'cross_project_access'>): string {
  if (isSharedWithAll(n)) return 'shared';
  const g = grantsOf(n).length;
  if (g > 0) return `${g} project${g === 1 ? '' : 's'}`;
  return 'private';
}

/** What the Kanban columns are: note type (default: every note has one),
 *  status (most project notes have none, field data 2026-12-04) or tag. */
export type KanbanBy = 'type' | 'status' | 'tag';
export const KANBAN_BY: { id: KanbanBy; label: string }[] = [
  { id: 'type', label: 'Type' },
  { id: 'status', label: 'Status' },
  { id: 'tag', label: 'Tag' },
];
export const NO_TAGS = 'no tags';
export const OTHER_TAGS = 'other tags';
/** Tag board: the most used tags get a column each, the rest share one. */
export const KANBAN_TAG_COLUMNS = 8;

export interface KanbanColumn<T> {
  key: string;
  nodes: T[];
}

/** Kanban columns for `by`. Status keeps `groupByStatus` (fixed four
 *  columns). Type: one column per type, the most used first. Tag: the
 *  `KANBAN_TAG_COLUMNS` most used tags, then OTHER_TAGS and NO_TAGS when
 *  needed; a note with several tags appears in each of its columns. Notes
 *  newest first everywhere. */
export function kanbanColumns<T extends KgNode>(nodes: readonly T[], by: KanbanBy): KanbanColumn<T>[] {
  if (by === 'status') return groupByStatus(nodes).map((c) => ({ key: c.status, nodes: c.nodes }));
  const sorted = sortByUpdated(nodes);
  const by_ = new Map<string, T[]>();
  const add = (k: string, n: T) => {
    if (!by_.has(k)) by_.set(k, []);
    by_.get(k)!.push(n);
  };
  if (by === 'type') {
    for (const n of sorted) add(n.node_type || 'concept', n);
    return [...by_.entries()]
      .sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]))
      .map(([key, ns]) => ({ key, nodes: ns }));
  }
  const counts = new Map<string, number>();
  // A note counts once per tag and lands once per column, even when its
  // tags repeat one (a duplicate note id in a column breaks the keyed loop).
  const tagsOf = (n: T) => [...new Set(n.tags ?? [])];
  for (const n of sorted) for (const t of tagsOf(n)) counts.set(t, (counts.get(t) ?? 0) + 1);
  const top = [...counts.entries()]
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .slice(0, KANBAN_TAG_COLUMNS)
    .map(([t]) => t);
  const topSet = new Set(top);
  for (const n of sorted) {
    const own = tagsOf(n);
    if (own.length === 0) {
      add(NO_TAGS, n);
      continue;
    }
    const hits = own.filter((t) => topSet.has(t));
    if (hits.length === 0) add(OTHER_TAGS, n);
    for (const t of hits) add(t, n);
  }
  const keys = [...top.filter((t) => by_.has(t)), ...[OTHER_TAGS, NO_TAGS].filter((k) => by_.has(k))];
  return keys.map((key) => ({ key, nodes: by_.get(key)! }));
}
