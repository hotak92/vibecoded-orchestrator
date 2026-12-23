// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// "Your projects still use the previous VCO files" — the prompt shown once
// after an orchestrator update completes, when the bundle census proves that
// some projects are stale.
//
// Why it exists: updating the orchestrator does NOT update the bundle each
// project carries, and the only signal used to be a ledger / doctor line. On
// 2026-11-01 the owner had 20 of 21 projects stale without noticing.
//
// Pure (no DOM, no Svelte) so the show / not-show contract is unit-tested in
// the plain-node vitest env; `PostUpdateProjectsPrompt.svelte` only feeds it.
//
// ─── The marker: surviving a restarting update ───────────────────────────
//
// Most successful updates relaunch the launcher mid-call
// (`updateOpRestartsOnSuccess`), so the webview that started the update never
// sees it finish. The prompt therefore persists a small marker in
// localStorage (which survives the relaunch: same webview data dir):
//
//   rising edge of an update op that changes the orchestrator → `running`
//   in-session completion (overlay's 'completed' tick)        → `completed`
//   failure, or hand-over to a decision modal                 → removed
//   a NEW launcher process finding `running`                  → `completed`
//     (the only way a process ends mid-update while the marker survives is
//      the success relaunch: a failure or a hand-over removed it first)
//
// The marker is CONSUMED (removed) the first time a census answers for it,
// whatever the answer — so the prompt can never show twice for one update.

import type { BundleStalenessCensus } from '$lib/types/launcher';
import type { ProgressTick } from '$lib/components/update-progress-phase';
import type { UpdateOpKind } from '$lib/stores/updater';

/** localStorage key holding the marker. */
export const POST_UPDATE_MARKER_KEY = 'vct.postUpdateProjects.marker.v1';

/** A marker older than this is dropped unused: a prompt about an update from
 *  days ago would be noise (the Projects page notice still tells the state). */
export const POST_UPDATE_MARKER_MAX_AGE_MS = 24 * 60 * 60 * 1000;

export interface PostUpdateMarker {
  state: 'running' | 'completed';
  /** The op that armed it (diagnostics only). */
  op: UpdateOpKind;
  /** Epoch ms when it was armed. */
  at: number;
}

/** The slice of `Storage` used here, so tests pass a plain object. */
export interface MarkerStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

/**
 * Does this op change the orchestrator, so that projects can fall behind it?
 *
 * `abort` restores the previous tree (nothing new to propagate) and `restart`
 * only re-execs the launcher binary after an update that already happened —
 * counting it would prompt twice for the same update.
 */
export function opChangesOrchestrator(op: UpdateOpKind | null): op is UpdateOpKind {
  return op !== null && op !== 'abort' && op !== 'restart';
}

export function readMarker(storage: MarkerStorage | null): PostUpdateMarker | null {
  if (!storage) return null;
  let raw: string | null;
  try {
    raw = storage.getItem(POST_UPDATE_MARKER_KEY);
  } catch {
    return null;
  }
  if (!raw) return null;
  try {
    const m = JSON.parse(raw) as Partial<PostUpdateMarker>;
    if (
      (m.state === 'running' || m.state === 'completed') &&
      typeof m.op === 'string' &&
      typeof m.at === 'number' &&
      Number.isFinite(m.at)
    ) {
      return { state: m.state, op: m.op as UpdateOpKind, at: m.at };
    }
  } catch {
    // fall through: an unreadable marker is removed below
  }
  clearMarker(storage);
  return null;
}

export function writeMarker(storage: MarkerStorage | null, marker: PostUpdateMarker): void {
  if (!storage) return;
  try {
    storage.setItem(POST_UPDATE_MARKER_KEY, JSON.stringify(marker));
  } catch {
    // Storage full / disabled: the prompt is a convenience, never fatal.
  }
}

export function clearMarker(storage: MarkerStorage | null): void {
  if (!storage) return;
  try {
    storage.removeItem(POST_UPDATE_MARKER_KEY);
  } catch {
    // see writeMarker
  }
}

/** What an updater tick does to the marker. */
export type MarkerAction = 'arm' | 'complete' | 'clear' | 'none';

/**
 * Map one progress-overlay tick (the SAME `progressTick` decision the overlay
 * uses, so "completed" means exactly what the overlay celebrates) to a marker
 * action.
 *
 * `rising` is true on the tick where `updating` went false → true.
 */
export function markerActionForTick(
  tick: ProgressTick,
  rising: boolean,
  op: UpdateOpKind | null,
): MarkerAction {
  switch (tick) {
    case 'running':
      return rising && opChangesOrchestrator(op) ? 'arm' : 'none';
    case 'completed':
      // An `abort` that completes ends a paused update WITHOUT applying it.
      return opChangesOrchestrator(op) ? 'complete' : 'clear';
    case 'failed':
    case 'handover':
      // Paused or failed: not finished. The op that resumes it re-arms.
      return 'clear';
    default:
      return 'none';
  }
}

/** Apply a marker action. `complete` only promotes an existing marker. */
export function applyMarkerAction(
  storage: MarkerStorage | null,
  action: MarkerAction,
  op: UpdateOpKind | null,
  now: number,
): void {
  if (action === 'arm' && op) {
    writeMarker(storage, { state: 'running', op, at: now });
  } else if (action === 'complete') {
    const m = readMarker(storage);
    if (m) writeMarker(storage, { ...m, state: 'completed' });
  } else if (action === 'clear') {
    clearMarker(storage);
  }
}

/**
 * Launcher start: a `running` marker left by the PREVIOUS process means the
 * update relaunched the launcher on success (see the header). Promote it.
 * Call once per process, before any updater tick is observed.
 */
export function promoteMarkerOnBoot(storage: MarkerStorage | null): PostUpdateMarker | null {
  const m = readMarker(storage);
  if (m && m.state === 'running') {
    const promoted: PostUpdateMarker = { ...m, state: 'completed' };
    writeMarker(storage, promoted);
    return promoted;
  }
  return m;
}

/** One stale project, as the prompt lists it. */
export interface StaleProjectRow {
  id: string;
  name: string;
  /** Files a bundle update would change (census `changed_files.length`). */
  changedFiles: number;
}

/** Projects the census PROVED stale. Unknown is never stale. */
export function staleProjects(census: BundleStalenessCensus | null | undefined): StaleProjectRow[] {
  if (!census || !census.determined) return [];
  return (census.projects ?? [])
    .filter((p) => p.verdict === 'stale')
    .map((p) => ({ id: p.id, name: p.name, changedFiles: (p.changed_files ?? []).length }));
}

export type PromptDecision =
  /** Not decidable yet (no marker to act on, update in flight, census not
   *  taken): do nothing, keep the marker. */
  | { kind: 'wait' }
  /** Ask the census now; the marker stays until it answers. */
  | { kind: 'fetch_census' }
  /** Consume the marker and stay silent. */
  | { kind: 'consume'; reason: 'expired' | 'census_unknown' | 'none_stale' }
  /** Consume the marker and show the prompt for these projects. */
  | { kind: 'show'; projects: StaleProjectRow[] };

export interface PromptDecisionInput {
  marker: PostUpdateMarker | null;
  now: number;
  /** `updater.updating`. */
  updating: boolean;
  /** The progress overlay is still on screen (its completion hold). */
  overlayOpen: boolean;
  /** `undefined` = not asked yet for this marker; otherwise the answer
   *  (an undetermined census included). */
  census: BundleStalenessCensus | null | undefined;
}

/**
 * The whole show / not-show rule.
 *
 * Shows ONLY for a completed update (in-session, or promoted on boot after a
 * restarting update) whose census was determined AND proved at least one
 * project stale. An undetermined census is "could not tell", never "stale".
 */
export function decidePostUpdatePrompt(i: PromptDecisionInput): PromptDecision {
  const m = i.marker;
  if (!m || m.state !== 'completed') return { kind: 'wait' };
  if (i.now - m.at > POST_UPDATE_MARKER_MAX_AGE_MS) return { kind: 'consume', reason: 'expired' };
  if (i.updating || i.overlayOpen) return { kind: 'wait' };
  if (i.census === undefined) return { kind: 'fetch_census' };
  if (!i.census || !i.census.determined || !i.census.summary) {
    return { kind: 'consume', reason: 'census_unknown' };
  }
  const projects = staleProjects(i.census);
  if (projects.length === 0) return { kind: 'consume', reason: 'none_stale' };
  return { kind: 'show', projects };
}

/** Select-all / none / toggle over the chosen ids, kept in census order. */
export function toggleSelection(
  all: readonly StaleProjectRow[],
  selected: ReadonlySet<string>,
  id: string,
): Set<string> {
  const next = new Set(selected);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  return new Set(all.filter((p) => next.has(p.id)).map((p) => p.id));
}

/** The ids to send to the update, in census order. */
export function selectedIds(all: readonly StaleProjectRow[], selected: ReadonlySet<string>): string[] {
  return all.filter((p) => selected.has(p.id)).map((p) => p.id);
}
