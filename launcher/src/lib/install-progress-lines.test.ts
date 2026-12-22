// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

import { describe, expect, it } from 'vitest';
import { EMPTY_INSTALL_LINES, foldInstallLines, installBar, stepText } from './install-progress-lines';

describe('stepText', () => {
  it('drops a trailing ellipsis in either spelling, and nothing else', () => {
    expect(stepText('Copying orchestrator files...')).toBe('Copying orchestrator files');
    expect(stepText('Installing Python dependencies…')).toBe('Installing Python dependencies');
    expect(stepText('Source: C:\\vco v0.2.111')).toBe('Source: C:\\vco v0.2.111');
    expect(stepText('  Done.  ')).toBe('Done.');
  });
});

describe('foldInstallLines', () => {
  const step = { message: 'Install - step 4/10: Installing Python dependencies' };

  it('a new step starts its own clock', () => {
    const view = foldInstallLines(EMPTY_INSTALL_LINES, step, 1000);
    expect(view).toEqual({ line1: step.message, line2: null, stepStartedAtMs: 1000 });
  });

  it('a detail inside the step changes line 2 and keeps the step and its clock', () => {
    let view = foldInstallLines(EMPTY_INSTALL_LINES, step, 1000);
    view = foldInstallLines(view, { ...step, detail: 'Downloading torch-2.11.0 (2.4 GB)' }, 5000);
    expect(view).toEqual({
      line1: step.message,
      line2: 'Downloading torch-2.11.0 (2.4 GB)',
      stepStartedAtMs: 1000,
    });
  });

  it('the next step clears the detail and restarts the clock', () => {
    let view = foldInstallLines(EMPTY_INSTALL_LINES, { ...step, detail: 'Collecting torch' }, 1000);
    view = foldInstallLines(view, { message: 'Install - step 5/10: Starting containers' }, 9000);
    expect(view).toEqual({
      line1: 'Install - step 5/10: Starting containers',
      line2: null,
      stepStartedAtMs: 9000,
    });
  });

  it('an identical event returns the same view (no re-render, no clock change)', () => {
    const view = foldInstallLines(EMPTY_INSTALL_LINES, { ...step, detail: 'x' }, 1000);
    expect(foldInstallLines(view, { ...step, detail: 'x' }, 2000)).toBe(view);
  });

  it('a reset snapshot empties the view', () => {
    const view = foldInstallLines(EMPTY_INSTALL_LINES, step, 1000);
    expect(foldInstallLines(view, null, 2000)).toBe(EMPTY_INSTALL_LINES);
  });

  it('an empty message shows no step and starts no clock', () => {
    expect(foldInstallLines(EMPTY_INSTALL_LINES, { message: '' }, 1000)).toEqual(EMPTY_INSTALL_LINES);
  });
});

describe('installBar', () => {
  it('no event yet: no bar', () => {
    expect(installBar(null)).toBeNull();
    expect(installBar({ percentage: Number.NaN })).toBeNull();
  });

  it('the install percentage, clamped to 0..100', () => {
    expect(installBar({ percentage: 79.6 })).toEqual({ done: 80, total: 100 });
    expect(installBar({ percentage: 140 })).toEqual({ done: 100, total: 100 });
    expect(installBar({ percentage: -3 })).toEqual({ done: 0, total: 100 });
  });
});
