// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

import { describe, expect, it } from 'vitest';
import {
  EMPTY_LIFECYCLE_VIEW,
  foldLifecycle,
  isStarting,
  type LifecycleView,
} from './lifecycle-progress';

const starting = { phase: 'starting', message: 'Starting VCT services via Docker' };

describe('foldLifecycle', () => {
  it('a start opens the two-line display with its start time and no line 2 yet', () => {
    const view = foldLifecycle(EMPTY_LIFECYCLE_VIEW, starting, 1000);
    expect(isStarting(view)).toBe(true);
    expect(view).toEqual({ progress: starting, liveLine: null, startedAtMs: 1000 });
  });

  it('wrapper output becomes line 2 and leaves the step and the start time alone', () => {
    let view = foldLifecycle(EMPTY_LIFECYCLE_VIEW, starting, 1000);
    view = foldLifecycle(view, { phase: 'output', message: 'weaviate Pulling' }, 2000);
    view = foldLifecycle(view, { phase: 'output', message: 'Container vct-weaviate Started' }, 3000);
    expect(view.progress).toEqual(starting);
    expect(view.liveLine).toBe('Container vct-weaviate Started');
    expect(view.startedAtMs).toBe(1000);
  });

  it('an output line with no start running is dropped, not shown as a banner', () => {
    const idle: LifecycleView = {
      progress: { phase: 'started', message: 'Services up.' },
      liveLine: null,
      startedAtMs: null,
    };
    expect(foldLifecycle(idle, { phase: 'output', message: 'late line' }, 5)).toBe(idle);
    expect(foldLifecycle(EMPTY_LIFECYCLE_VIEW, { phase: 'output', message: 'x' }, 5)).toBe(
      EMPTY_LIFECYCLE_VIEW,
    );
  });

  it('the outcome ends the live display', () => {
    let view = foldLifecycle(EMPTY_LIFECYCLE_VIEW, starting, 1000);
    view = foldLifecycle(view, { phase: 'output', message: 'weaviate Pulling' }, 2000);
    const failed = { phase: 'start_failed', message: 'compose up failed: no space left' };
    view = foldLifecycle(view, failed, 3000);
    expect(isStarting(view)).toBe(false);
    expect(view).toEqual({ progress: failed, liveLine: null, startedAtMs: null });
  });

  it('a second start begins its own clock', () => {
    let view = foldLifecycle(EMPTY_LIFECYCLE_VIEW, starting, 1000);
    view = foldLifecycle(view, { phase: 'started', message: 'Services up.' }, 2000);
    view = foldLifecycle(view, starting, 9000);
    expect(view.startedAtMs).toBe(9000);
  });
});
