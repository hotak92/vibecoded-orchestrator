// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// The two-line progress display: line 1 = the step, line 2 = live detail +
// elapsed minutes computed from the start time, bar only with a real total.

// @vitest-environment jsdom

import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import ProgressLines from './ProgressLines.svelte';

// Every mount of a test: all are unmounted, so none keeps the shared clock
// store subscribed (and its timer alive) into the next test.
let apps: ReturnType<typeof mount>[] = [];

const NOW = new Date(2026, 11, 22, 16, 42, 0).getTime();

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(NOW);
});

afterEach(() => {
  for (const app of apps) unmount(app);
  apps = [];
  document.body.innerHTML = '';
  vi.useRealTimers();
});

function render(props: Record<string, unknown>) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  apps.push(mount(ProgressLines, { target, props }));
  flushSync();
  const text = (id: string) =>
    target.querySelector(`[data-testid="${id}"]`)?.textContent?.replace(/\s+/g, ' ').trim() ?? null;
  return {
    target,
    line1: () => text('progress-line1'),
    line2: () => text('progress-line2'),
    bar: () => target.querySelector<HTMLElement>('[data-testid="progress-bar"]'),
  };
}

describe('ProgressLines', () => {
  it('shows the step, the live detail with the elapsed minutes, and a real bar', () => {
    const v = render({
      line1: 'Building image - step 18/34',
      line2: 'Installing collected packages: transformers',
      done: 18,
      total: 34,
      startedAtMs: NOW - 6 * 60_000 - 5_000,
    });
    expect(v.line1()).toBe('Building image - step 18/34');
    expect(v.line2()).toBe('Installing collected packages: transformers - 6 min');
    const fill = v.bar()!.querySelector('i')!;
    expect(parseFloat(fill.style.width)).toBeCloseTo((18 / 34) * 100, 1);
  });

  it('draws no bar without a total', () => {
    expect(render({ line1: 'Pulling image', done: 7 }).bar()).toBeNull();
    expect(render({ line1: 'Pulling image', done: 7, total: 0 }).bar()).toBeNull();
    expect(render({ line1: 'Pulling image' }).bar()).toBeNull();
  });

  it('shows the elapsed time alone when there is no live detail', () => {
    const v = render({ line1: 'Pulling image', startedAtMs: NOW - 20_000 });
    expect(v.line2()).toBe('under a minute');
  });

  it('has no second line without detail and without a start time', () => {
    const v = render({ line1: 'Fetching source' });
    expect(v.line2()).toBeNull();
  });

  it('falls back to a neutral step until the first one arrives', () => {
    expect(render({}).line1()).toBe('Working');
    expect(render({ line1: '  ', fallback: 'Installing' }).line1()).toBe('Installing');
  });

  it('moves the minutes forward on its own as time passes', () => {
    const v = render({ line1: 'Indexing', line2: 'src/a.rs', startedAtMs: NOW - 50_000 });
    expect(v.line2()).toBe('src/a.rs - under a minute');
    vi.advanceTimersByTime(3 * 60_000);
    flushSync();
    expect(v.line2()).toBe('src/a.rs - 3 min');
  });

  it('has no spinner for a step that is only waiting', () => {
    expect(render({ line1: 'Queued', spinning: false }).target.querySelector('.tl-spin')).toBeNull();
    expect(render({ line1: 'Indexing' }).target.querySelector('.tl-spin')).not.toBeNull();
  });
});
