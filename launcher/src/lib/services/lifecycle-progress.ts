// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// What the Services page shows for the `vct-services-lifecycle` event
// stream (`src-tauri/src/commands/lifecycle.rs`, `LifecycleProgress`).
//
// A start is: `starting` (the step), any number of `output` (one line the
// start wrapper printed, e.g. a compose pull line), then `started` or
// `start_failed`. While it runs the page shows the two-line progress
// display — line 1 the step, line 2 the latest output line — and for every
// other phase the plain "phase: message" banner it always showed.

export interface LifecycleProgress {
  phase: string;
  message: string;
}

export interface LifecycleView {
  /** The last event that is not an `output` line; the banner's text. */
  progress: LifecycleProgress | null;
  /** The latest wrapper line of the running start (line 2), else null. */
  liveLine: string | null;
  /** Unix ms the running start began (for the elapsed time), else null. */
  startedAtMs: number | null;
}

export const EMPTY_LIFECYCLE_VIEW: LifecycleView = {
  progress: null,
  liveLine: null,
  startedAtMs: null,
};

/** Phases after which the services' state on the machine may have changed. */
export const TERMINAL_PHASES = ['started', 'stopped', 'start_failed', 'runtime_missing'];

/** Whether a start is running in `view` (the two-line display is shown). */
export function isStarting(view: LifecycleView): boolean {
  return view.progress?.phase === 'starting';
}

/**
 * Fold one event into the view. An `output` line only replaces line 2 of a
 * RUNNING start: one that arrives with no start running (the page opened
 * mid-start and missed `starting`) is dropped rather than shown as a banner
 * of its own. Every other phase replaces the banner and ends the live line.
 */
export function foldLifecycle(
  view: LifecycleView,
  event: LifecycleProgress,
  nowMs: number,
): LifecycleView {
  if (event.phase === 'output') {
    return isStarting(view) ? { ...view, liveLine: event.message } : view;
  }
  if (event.phase === 'starting') {
    return { progress: event, liveLine: null, startedAtMs: nowMs };
  }
  return { progress: event, liveLine: null, startedAtMs: null };
}
