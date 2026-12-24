// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The rules of the "Access…" dialog on the Knowledge Graph page
// (`KgAccessDialog.svelte`). One promise behind all of them: what was not
// changed in the dialog is never written, and what was chosen always is.
//
//   - A collection: who can read it, one box per project. Only the boxes
//     that changed are sent.
//   - One note: its rule as stored. No rule at all is not "private", so
//     nothing is preselected for it.
//   - Many notes: they may all differ, so nothing is preselected and one
//     answer replaces the rule of each.

import { accessChanges } from '$lib/codegraph/codegraph-access';

export type KgAccessTarget =
  | { kind: 'collection'; label: string; collection: string }
  | { kind: 'node'; label: string; collection: string; nodeId: string }
  | { kind: 'node-bulk'; label: string; collection: string; nodeIds: readonly string[] };

export interface KgGrant {
  project_id: string;
  level: string; // read | write | none
}

/** What the dialog reads from `kg_list_collections`. */
export interface KgStoredAccess {
  name: string;
  owner_project_id: string | null;
  grants: readonly KgGrant[];
}

export type NoteMode = 'shared' | 'projects' | 'private';
export interface NoteRule {
  mode: NoteMode;
  project_ids: string[];
}

export type KgAccessChange = { changes: KgGrant[] } | NoteRule;

/** The projects that can read the collection now. */
export function readersOf(grants: readonly KgGrant[]): ReadonlySet<string> {
  return new Set(grants.filter((g) => g.level === 'read' || g.level === 'write').map((g) => g.project_id));
}

/** The levels to write: only for the boxes that changed. The project the
 *  collection belongs to writes its notes, the others read them. */
export function collectionChanges(
  before: ReadonlySet<string>,
  after: ReadonlySet<string>,
  ownerId: string | null,
): KgGrant[] {
  return accessChanges(before, after).map((c) => ({
    project_id: c.projectId,
    level: c.level === 'read' && c.projectId === ownerId ? 'write' : c.level,
  }));
}

/** The stored `cross_project_access` as a choice; null = the note has no
 *  rule, so everyone who can read its collection can read it. */
export function noteRule(stored: readonly string[] | null | undefined): NoteRule | null {
  if (!stored) return null;
  if (stored.includes('*')) return { mode: 'shared', project_ids: [] };
  return { mode: stored.length === 0 ? 'private' : 'projects', project_ids: [...stored] };
}

/** The rule picked in the dialog; null while the choice is not complete. */
export function pickedRule(mode: NoteMode | null, picked: ReadonlySet<string>): NoteRule | null {
  if (mode === null) return null;
  if (mode !== 'projects') return { mode, project_ids: [] };
  return picked.size === 0 ? null : { mode, project_ids: [...picked] };
}

export function sameRule(a: NoteRule | null, b: NoteRule | null): boolean {
  if (!a || !b || a.mode !== b.mode) return a === b;
  const ids = new Set(a.project_ids);
  return ids.size === new Set(b.project_ids).size && b.project_ids.every((id) => ids.has(id));
}
