// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// The activity registry as the GUI receives it, plus the display helpers
// every view of it shares (the tray panel, `ProgressLines`, a module tile).
//
// The shapes mirror `vct_launcher_core::activity` (`Activity`,
// `ActivitySnapshot`) field for field — Rust serialises them, nothing here
// rebuilds them. Pure: no Svelte, no Tauri, so vitest covers it as is.
// How operations report: launcher/docs/ACTIVITY.md.

export type ActivityStatus = 'queued' | 'running' | 'done' | 'warning' | 'failed';

export interface Activity {
  id: string;
  /** Machine name of the operation type (`code_graph_build`, …). */
  kind: string;
  /** The project or module the operation works on. */
  subject: string;
  /** What the operation is, in a few words ("Code graph"). */
  title: string;
  status: ActivityStatus;
  /** The step (the purple line). */
  line1: string | null;
  /** What is happening now, from live output. Never carries elapsed time. */
  line2: string | null;
  done: number | null;
  /** A real total, or null: a bar is drawn only when it is there. */
  total: number | null;
  queued_at_ms: number;
  started_at_ms: number | null;
  finished_at_ms: number | null;
  /** Set on `failed` only. */
  error: string | null;
  /** Set on `warning` only: the run finished, and this is what to know. */
  warning: string | null;
}

export interface ActivitySnapshot {
  seq: number;
  generated_at_ms: number;
  running: Activity[];
  queued: Activity[];
  recent: Activity[];
  unseen_failures: number;
  /** Runs that finished with a warning since the panel was last opened. */
  unseen_warnings: number;
  /** "1 running, 3 queued"; null when idle. Built once, in Rust. */
  counts_label: string | null;
}

export const EMPTY_SNAPSHOT: ActivitySnapshot = {
  seq: 0,
  generated_at_ms: 0,
  running: [],
  queued: [],
  recent: [],
  unseen_failures: 0,
  unseen_warnings: 0,
  counts_label: null,
};

/**
 * Which of two snapshots to keep. The event and the fetch command race at
 * mount; `seq` grows with every snapshot the registry produces, so the
 * higher one is the newer state whatever order they arrive in.
 */
export function newerSnapshot(
  current: ActivitySnapshot,
  incoming: ActivitySnapshot | null | undefined,
): ActivitySnapshot {
  if (!incoming || typeof incoming.seq !== 'number') return current;
  return incoming.seq >= current.seq ? incoming : current;
}

/**
 * "under a minute" / "12 min": how long something has been running. The
 * ONE place elapsed time is put into words — callers pass a start time,
 * never a ready-made "12 min" string. `null` when there is no start time
 * (nothing is shown rather than a made-up duration).
 */
export function elapsedLabel(
  startedAtMs: number | null | undefined,
  nowMs: number,
): string | null {
  if (typeof startedAtMs !== 'number' || !Number.isFinite(startedAtMs)) return null;
  const minutes = Math.floor(Math.max(0, nowMs - startedAtMs) / 60_000);
  return minutes === 0 ? 'under a minute' : `${minutes} min`;
}

/**
 * Bar width in percent (0-100), or `null` when no bar may be drawn: a bar
 * needs a real total. A missing or zero total is not replaced by a guess.
 */
export function barPercent(
  done: number | null | undefined,
  total: number | null | undefined,
): number | null {
  if (typeof total !== 'number' || !Number.isFinite(total) || total <= 0) return null;
  const d = typeof done === 'number' && Number.isFinite(done) ? done : 0;
  return Math.min(100, Math.max(0, (d / total) * 100));
}

/** "Code graph, Transcrypt": an activity in the Recent list. */
export function activityName(a: Pick<Activity, 'title' | 'subject' | 'kind'>): string {
  const title = (a.title ?? '').trim();
  const subject = (a.subject ?? '').trim();
  if (title && subject) return `${title}, ${subject}`;
  return title || subject || a.kind;
}

function clock(ms: number): string {
  const d = new Date(ms);
  const two = (n: number) => String(n).padStart(2, '0');
  return `${two(d.getHours())}:${two(d.getMinutes())}`;
}

/** "45 s" / "1.5 min" / "12 min": how long a finished run took. */
export function durationLabel(ms: number): string {
  const seconds = Math.max(0, ms) / 1000;
  if (seconds < 60) return `${Math.max(1, Math.round(seconds))} s`;
  const minutes = seconds / 60;
  return minutes < 10 ? `${Math.round(minutes * 10) / 10} min` : `${Math.round(minutes)} min`;
}

/**
 * The right-hand text of a Recent row: "done in 1.5 min - 16:21",
 * "done with a warning - 16:30" or "failed - 16:05" (local time of day).
 * The duration is left out for a run that never started (it failed while
 * queued).
 */
export function recentLabel(a: Activity): string {
  const at = typeof a.finished_at_ms === 'number' ? ` - ${clock(a.finished_at_ms)}` : '';
  if (a.status === 'failed') return `failed${at}`;
  if (a.status === 'warning') return `done with a warning${at}`;
  if (typeof a.started_at_ms === 'number' && typeof a.finished_at_ms === 'number') {
    return `done in ${durationLabel(a.finished_at_ms - a.started_at_ms)}${at}`;
  }
  return `done${at}`;
}

/**
 * The text under a Recent row, or null for a run that simply finished: the
 * error of a failed run, the warning of a run that finished with one.
 */
export function recentNote(a: Pick<Activity, 'status' | 'error' | 'warning'>): string | null {
  if (a.status === 'failed') return a.error || null;
  if (a.status === 'warning') return a.warning || null;
  return null;
}
