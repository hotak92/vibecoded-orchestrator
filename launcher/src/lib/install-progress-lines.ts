// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// The two progress lines of an orchestrator install / update, as the GUI
// shows them (the update overlay, the onboarding wizard).
//
// The backend sends `install_progress` events: `message` is the STEP,
// `detail` what is happening inside it now (a pip line, a download's bytes,
// a KG-sync tick), `percentage` the position in the whole operation. This
// fold adds the one thing the events do not carry: WHEN the current step
// began, so the display can say how long it has been running. Pure.

/** The `install_progress` payload fields this fold reads. */
export interface InstallProgressLike {
  message: string;
  detail?: string | null;
}

export interface InstallLinesView {
  /** The step, without a trailing ellipsis (the display draws a spinner). */
  line1: string | null;
  /** What is happening inside the step now. */
  line2: string | null;
  /** Unix ms the step in `line1` was first seen. */
  stepStartedAtMs: number | null;
}

export const EMPTY_INSTALL_LINES: InstallLinesView = {
  line1: null,
  line2: null,
  stepStartedAtMs: null,
};

/** `Copying files...` / `Copying files…` → `Copying files`. */
export function stepText(message: string): string {
  return message.trim().replace(/(\s*(…|\.{3}))+$/u, '');
}

/**
 * Fold the latest `install_progress` payload (null = no event yet, or the
 * snapshot was reset for a new operation) into the view. The step's clock
 * starts when its text first appears and keeps running while only the
 * detail or the percentage changes.
 */
export function foldInstallLines(
  view: InstallLinesView,
  progress: InstallProgressLike | null | undefined,
  nowMs: number,
): InstallLinesView {
  if (!progress) return EMPTY_INSTALL_LINES;
  const line1 = stepText(progress.message ?? '') || null;
  const line2 = (progress.detail ?? '').trim() || null;
  const sameStep = line1 !== null && line1 === view.line1;
  if (sameStep && line2 === view.line2) return view;
  return {
    line1,
    line2,
    stepStartedAtMs: sameStep ? view.stepStartedAtMs : line1 === null ? null : nowMs,
  };
}

/**
 * An install's own percentage as the pair a progress bar draws, or `null`
 * before the first event. The percentage is real: it follows the install's
 * phases and, inside install.py, its numbered steps — never a timer.
 */
export function installBar(
  progress: { percentage: number } | null | undefined,
): { done: number; total: number } | null {
  if (!progress || !Number.isFinite(progress.percentage)) return null;
  return { done: Math.round(Math.max(0, Math.min(100, progress.percentage))), total: 100 };
}
