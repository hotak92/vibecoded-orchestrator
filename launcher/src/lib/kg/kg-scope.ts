// SPDX-License-Identifier: AGPL-3.0-or-later
//
// What the Knowledge Graph page shows for one project and for all of them
// (approved GUI mockup, 2026-12-23): the choices of the "Show" selector, the
// one row per project, the shared notes and the collections no project owns.
//
// Who owns a collection and what it holds comes from the backend
// (`owner_project_id`, `kind`), never from its name. Pure, so every rule is
// unit-tested (`kg-scope.test.ts`); the page and its components only render.

import { formatCount } from '$lib/kg/count-display';
import { defaultCollection } from '$lib/kg/kg-view';
import {
  isTerminalStatus,
  kgMemoryState,
  kgStats,
  lastRunText,
  type MemoryStat,
  type MemoryState,
} from '$lib/project-state/memory-status';
import type { KgSyncView } from '$lib/types/launcher';
import type { KgCollectionAccess } from '$lib/types/project-state';

/** A stored sync row: null = never synced, undefined = not known. */
export type SyncRow = KgSyncView | null | undefined;

export interface NamedProject {
  id: string;
  name: string;
}

// ─── "This project": the Show selector ──────────────────────────────────

export interface KgShowOption {
  /** `notes` and `docs` for the project's own (they exist as a choice even
   *  before the first sync), the collection name for anything else. */
  key: string;
  label: string;
  /** Null: the project has nothing stored there yet. */
  collection: KgCollectionAccess | null;
}

const KIND_WORD: Record<string, string> = {
  knowledge: 'Notes',
  docs: 'Docs',
  diagrams: 'Diagrams',
};

function kindWord(c: KgCollectionAccess): string {
  return KIND_WORD[c.kind ?? 'other'] ?? 'Other notes';
}

function sharedLabel(c: KgCollectionAccess, base = 'Shared notes'): string {
  const count = c.node_count === null ? '' : `${c.node_count}, `;
  return `${base} (${count}every project reads them)`;
}

/** The choices for `project`, its own notes always first: that is what the
 *  page opens on. Then its docs, its other collections, the shared notes and
 *  whatever other projects let it read. */
export function showOptions(
  cols: readonly KgCollectionAccess[],
  project: NamedProject,
  nameOf: (projectId: string) => string,
): KgShowOption[] {
  const own = cols.filter((c) => c.owner_project_id === project.id);
  const notesName = defaultCollection(cols, project.id);
  const notes = cols.find((c) => c.name === notesName) ?? null;
  const docs = own.find((c) => c.kind === 'docs') ?? null;
  const notesLabel = `Notes of ${project.name}`;

  const options: KgShowOption[] = [
    {
      key: 'notes',
      // The orchestrator root's own notes ARE the shared ones.
      label: notes?.kind === 'shared' ? sharedLabel(notes, `${notesLabel} = shared notes`) : notesLabel,
      collection: notes,
    },
    { key: 'docs', label: `Docs of ${project.name}`, collection: docs },
  ];
  const add = (c: KgCollectionAccess, label: string) =>
    options.push({ key: c.name, label, collection: c });

  for (const c of own) {
    if (c === notes || c === docs) continue;
    const name = c.kind === 'diagrams' ? '' : `: ${c.name}`;
    add(c, `${kindWord(c)} of ${project.name}${name}`);
  }
  for (const c of cols) {
    if (c.kind === 'shared' && c !== notes) add(c, sharedLabel(c));
  }
  for (const c of cols) {
    if (c.kind === 'shared' || c.owner_project_id === project.id || c.access === 'none') continue;
    add(
      c,
      c.owner_project_id
        ? `${kindWord(c)} of ${nameOf(c.owner_project_id)} (${project.name} can read them)`
        : `${c.name} (belongs to no project)`,
    );
  }
  return options;
}

/** The option on screen: the picked one while it exists, else the project's
 *  own notes. */
export function currentOption(options: readonly KgShowOption[], key: string | null): KgShowOption {
  return options.find((o) => o.key === key) ?? options[0];
}

/** What goes under the selector: the notes, "nothing stored yet" (only for
 *  the project's own notes and docs, which Re-sync KG fills), or "this
 *  project cannot read it". */
export function optionBody(option: KgShowOption): 'notes' | 'empty' | 'denied' {
  const c = option.collection;
  if (!c) return 'empty';
  if ((option.key === 'notes' || option.key === 'docs') && c.node_count === 0) return 'empty';
  return c.access === 'none' ? 'denied' : 'notes';
}

export function isSyncing(view: SyncRow): boolean {
  return !!view && !isTerminalStatus(view.status);
}

/** Title and text of the empty state. Nothing from other projects is ever
 *  shown in its place. */
export function emptyState(
  option: KgShowOption,
  projectName: string,
  syncing: boolean,
): { title: string; text: string } {
  const what = option.key === 'docs' ? 'docs' : 'notes';
  return syncing
    ? { title: `Reading the ${what} of ${projectName}…`, text: 'You can leave this page, the work goes on.' }
    : {
        title: `No ${what} stored for ${projectName} yet`,
        text: 'Press Re-sync KG to read the knowledge/ and docs/ folders of this project. Nothing from other projects is shown here.',
      };
}

/** When the last sync finished. A sync in progress has cleared the date of
 *  the one before: that is unknown, not "Never". */
function lastSync(view: SyncRow, now: number): string {
  if (view === undefined || (isSyncing(view) && !view?.finished_at_iso)) return '—';
  return lastRunText(view?.finished_at_iso, now);
}

/** The three numbers on top of "This project". */
export function statusRow(
  cols: readonly KgCollectionAccess[] | null,
  projectId: string,
  view: SyncRow,
  now: number = Date.now(),
): MemoryStat[] {
  const name = cols ? defaultCollection(cols, projectId) : null;
  const count = cols?.find((c) => c.name === name)?.node_count ?? null;
  return kgStats(kgMemoryState(view), count, view, now).map((s) =>
    s.label === 'Last sync' ? { ...s, value: lastSync(view, now) } : s,
  );
}

/** The sentence under the numbers. Without a sync on record the empty state
 *  already says it, and a running one is on screen as "Syncing". */
export function statusNote(view: SyncRow): MemoryState | null {
  if (!view || view.status === 'running') return null;
  const state = kgMemoryState(view);
  return state.note ? state : null;
}

// ─── "All projects" ─────────────────────────────────────────────────────

export interface KgProjectRow {
  id: string;
  name: string;
  selected: boolean;
  state: MemoryState;
  /** Null = nothing stored there (not listed); "—" = never counted. */
  notes: string | null;
  docs: string | null;
  /** Null when no sync was ever recorded. */
  lastSync: string | null;
}

/** One row per registered project, the never-synced ones included. */
export function projectRows(
  projects: readonly NamedProject[],
  cols: readonly KgCollectionAccess[],
  syncs: Readonly<Record<string, SyncRow>>,
  selectedId: string | null,
  now: number = Date.now(),
): KgProjectRow[] {
  return projects.map((p) => {
    const notes = defaultCollection(cols, p.id);
    const docs = cols.find((c) => c.owner_project_id === p.id && c.kind === 'docs');
    const view = syncs[p.id];
    return {
      id: p.id,
      name: p.name,
      selected: p.id === selectedId,
      state: kgMemoryState(view),
      notes: notes ? formatCount(cols.find((c) => c.name === notes)?.node_count) : null,
      docs: docs ? formatCount(docs.node_count) : null,
      lastSync: view ? lastSync(view, now) : null,
    };
  });
}

/** The notes every project can read. */
export function sharedCollections(cols: readonly KgCollectionAccess[]): KgCollectionAccess[] {
  return cols.filter((c) => c.kind === 'shared');
}

/** Collections in the database that no registered project owns, usually left
 *  by a project that was removed or renamed. */
export function unclaimedCollections(cols: readonly KgCollectionAccess[]): KgCollectionAccess[] {
  return cols.filter((c) => c.kind !== 'shared' && !c.owner_project_id);
}
