// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// Long-running dialogs that can be put away while their operation runs.
//
// "Re-analyze code graph" and "Update all" used to hold the user behind a
// modal backdrop for as long as the operation took. Each of them can now be
// MINIMISED: the dialog hides, the operation keeps running, and it stays
// visible in the tray's activity panel and as a chip in the main window.
// A click on either brings the dialog back with its live state; when the
// run ended meanwhile, the dialog comes back on its result.
//
// This module is the state those pieces share:
//
// - the decisions, as pure functions (`dismissAction`, `reopenableRun`,
//   `chipLabel`, `attachedOutcome`);
// - a registry of the dialogs that are mounted right now (`registerRun`),
//   each with the function that shows it again;
// - `openRun(id)`: show the dialog of activity `id`. A mounted dialog is
//   restored; when none is mounted (the page that hosted it was left) the
//   request goes to `orphanRun`, and the layout's host mounts a dialog that
//   ATTACHES to the running operation through the activity registry.
//
// The orchestrator's own update dialog is deliberately not part of this: the
// launcher restarts at its end, so it stays blocking.

import { get, writable, type Readable } from 'svelte/store';
import type { Activity } from './activity';

/** Activity kinds whose operation has a dialog that can be reopened. MUST
 *  MATCH `ACTIVITY_KIND` in `vct-launcher-core/src/activity/update_all.rs`
 *  and `WalkEntry::Reanalyze.kind()` in
 *  `src-tauri/src/commands/codegraph_build_progress.rs`. */
export const KIND_UPDATE_ALL = 'update_all';
export const KIND_REANALYZE = 'code_graph_reanalyze';

/** The Re-analyze activity id of a project. MUST MATCH
 *  `WalkEntry::Reanalyze.activity_id` (same Rust file). */
export function reanalyzeActivityId(projectId: string): string {
  return `${KIND_REANALYZE}:${projectId}`;
}

/** The project id inside a Re-analyze activity id; null for any other id. */
export function reanalyzeProjectId(activityId: string): string | null {
  const prefix = `${KIND_REANALYZE}:`;
  if (!activityId.startsWith(prefix)) return null;
  const projectId = activityId.slice(prefix.length);
  return projectId.length > 0 ? projectId : null;
}

/** Tauri event the activity panel's window sends to the main window when a
 *  row is clicked. MUST MATCH `ACTIVITY_OPEN_EVENT` in
 *  `src-tauri/src/activity_panel.rs`. */
export const ACTIVITY_OPEN_EVENT = 'vct-activity-open';

/** What Escape, a click outside, or the dialog's own close control does.
 *  While the operation runs the dialog is only put away — closing it would
 *  lose the live view and, later, the result. Once it is over (or before it
 *  started) the dialog really closes. Pure. */
export function dismissAction(running: boolean): 'minimize' | 'close' {
  return running ? 'minimize' : 'close';
}

/** Whether a click on this activity's row can show a dialog: its kind has
 *  one. Pure. */
export function reopenableRun(a: Pick<Activity, 'kind'>): boolean {
  return a.kind === KIND_UPDATE_ALL || a.kind === KIND_REANALYZE;
}

/** One dialog that is put away. */
export interface MinimizedRun {
  /** The activity id of its operation. */
  id: string;
  /** What it is, for the chip ("Update all", "Re-analyze MyProject"). */
  label: string;
  /** Whether the operation is still running. */
  running: boolean;
}

/** The chip's text. Pure. */
export function chipLabel(run: MinimizedRun): string {
  return run.running ? `${run.label} - in progress` : `${run.label} - finished`;
}

/** How an operation this dialog did not start itself ended, read from the
 *  activity registry's recent items. `null` while it is still running or
 *  when the registry no longer knows it. Pure. */
export function attachedOutcome(
  activityId: string,
  snapshot: { running: Activity[]; queued: Activity[]; recent: Activity[] },
): { status: 'done' | 'warning' | 'failed'; note: string | null } | null {
  const live = [...snapshot.running, ...snapshot.queued].some((a) => a.id === activityId);
  if (live) return null;
  const ended = snapshot.recent.find((a) => a.id === activityId);
  if (!ended) return null;
  if (ended.status === 'failed') return { status: 'failed', note: ended.error ?? null };
  if (ended.status === 'warning') return { status: 'warning', note: ended.warning ?? null };
  return { status: 'done', note: null };
}

/** Whether the operation `activityId` is running or queued right now. Pure. */
export function runIsLive(
  activityId: string,
  snapshot: { running: Activity[]; queued: Activity[] },
): boolean {
  return [...snapshot.running, ...snapshot.queued].some((a) => a.id === activityId);
}

// ─── the dialogs that are mounted ─────────────────────────────────────────

/** A mounted dialog: how to show it again. */
interface MountedRun {
  restore: () => void;
}

const mounted = new Map<string, MountedRun>();
const minimizedInner = writable<MinimizedRun[]>([]);
const orphanInner = writable<string | null>(null);

/** The dialogs that are put away right now (the chips). */
export const minimizedRuns: Readable<MinimizedRun[]> = { subscribe: minimizedInner.subscribe };

/** An activity whose dialog was asked for while none was mounted: the
 *  layout's host mounts one that attaches to it. */
export const orphanRun: Readable<string | null> = { subscribe: orphanInner.subscribe };

/** A dialog for activity `id` is mounted; `restore` shows it again. Returns
 *  the function to call when it unmounts (which also removes its chip). A
 *  second dialog for the same id replaces the first. */
export function registerRun(id: string, restore: () => void): () => void {
  const entry: MountedRun = { restore };
  mounted.set(id, entry);
  // A dialog is there now: a pending orphan request for it is served.
  orphanInner.update((pending) => (pending === id ? null : pending));
  return () => {
    if (mounted.get(id) === entry) {
      mounted.delete(id);
      setMinimized(id, null);
    }
  };
}

/** Put the dialog of `id` away (`run`) or note that it is shown again
 *  (`null`). */
export function setMinimized(id: string, run: Omit<MinimizedRun, 'id'> | null): void {
  minimizedInner.update((list) => {
    const rest = list.filter((r) => r.id !== id);
    return run ? [...rest, { id, ...run }] : rest;
  });
}

/** Show the dialog of activity `id` again when one is mounted. Returns
 *  whether there was one — a caller that would otherwise open a NEW dialog
 *  for the same operation asks this first. */
export function restoreMounted(id: string): boolean {
  const entry = mounted.get(id);
  if (!entry) return false;
  setMinimized(id, null);
  entry.restore();
  return true;
}

/** Show the dialog of activity `id`: restore the mounted one, or ask the
 *  layout's host for one. Returns which of the two happened. */
export function openRun(id: string): 'restored' | 'orphan' {
  if (restoreMounted(id)) return 'restored';
  orphanInner.set(id);
  return 'orphan';
}

/** The host's attached dialog for `id` was closed. */
export function closeOrphan(id: string): void {
  orphanInner.update((pending) => (pending === id ? null : pending));
}

/** Test seam: forget every mounted dialog, chip and request. */
export function resetMinimizedRunsForTests(): void {
  mounted.clear();
  minimizedInner.set([]);
  orphanInner.set(null);
}

/** Test seam: the chips right now. */
export function minimizedRunsNow(): MinimizedRun[] {
  return get(minimizedInner);
}
