// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// Update all shows the run AS A WHOLE at the top of its modal: "Updating
// projects - k / N" with a real bar (k finished projects of N chosen), and
// the project and step in progress — from the `update_all` activity when the
// registry has it (the tray panel's own lines), from the modal's event rows
// until then.

// @vitest-environment jsdom

import { describe, it, expect, afterEach, vi } from 'vitest';
import { mount, unmount, flushSync, tick } from 'svelte';
import { writable } from 'svelte/store';
import { EMPTY_SNAPSHOT, type Activity, type ActivitySnapshot } from '$lib/activity/activity';

type Handler = (e: { payload: unknown }) => void;

const h = vi.hoisted(() => ({
  listeners: new Map<string, (e: { payload: unknown }) => void>(),
  updateAll: vi.fn(),
}));

vi.mock('$lib/tauri', () => ({
  invoke: vi.fn(async () => null),
  safeInvoke: vi.fn(async () => null),
  tauriAvailable: () => false,
  isTauriRuntime: () => false,
  listen: vi.fn(async (event: string, handler: Handler) => {
    h.listeners.set(event, handler);
    return () => h.listeners.delete(event);
  }),
}));

const activityStore = writable<ActivitySnapshot>(EMPTY_SNAPSHOT);
vi.mock('$lib/stores/activity', () => ({
  get activity() {
    return activityStore;
  },
  refreshActivity: vi.fn(async () => {}),
}));

vi.mock('$lib/stores/projects', async () => {
  const { writable: w } = await import('svelte/store');
  const store = w({ projects: [] });
  return { projects: { subscribe: store.subscribe, updateAll: h.updateAll } };
});

import UpdateAllProjectsModal from './UpdateAllProjectsModal.svelte';

let app: ReturnType<typeof mount> | null = null;

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  h.listeners.clear();
  h.updateAll.mockReset();
  activityStore.set(EMPTY_SNAPSHOT);
});

async function settle() {
  for (let i = 0; i < 6; i++) {
    await tick();
    await Promise.resolve();
  }
  flushSync();
}

function text(id: string): string | null {
  return (
    document
      .querySelector(`[data-testid="update-all-overall"] [data-testid="${id}"]`)
      ?.textContent?.replace(/\s+/g, ' ')
      .trim() ?? null
  );
}

function barWidth(): number | null {
  const fill = document.querySelector<HTMLElement>(
    '[data-testid="update-all-overall"] [data-testid="progress-bar"] i',
  );
  return fill ? parseFloat(fill.style.width) : null;
}

async function openRunning(projectIds: string[]) {
  // The run never resolves: the modal stays in its running phase.
  h.updateAll.mockReturnValue(new Promise(() => {}));
  app = mount(UpdateAllProjectsModal, {
    target: document.body,
    props: { open: true, autoStart: true, projectIds },
  });
  await settle();
}

function emit(event: string, payload: unknown) {
  const handler = h.listeners.get(event);
  if (!handler) throw new Error(`no listener for ${event}`);
  handler({ payload });
  flushSync();
}

function boundary(
  phase: 'started' | 'finished',
  id: string,
  name: string,
  index: number,
  status: 'succeeded' | 'failed' | 'skipped' | null = null,
) {
  return {
    phase,
    project_id: id,
    project_name: name,
    index,
    total: 3,
    status,
    warnings_count: status ? 0 : null,
  };
}

function runActivity(over: Partial<Activity>): ActivitySnapshot {
  const job: Activity = {
    id: 'update_all',
    kind: 'update_all',
    subject: 'Projects',
    title: 'Update all',
    status: 'running',
    line1: null,
    line2: null,
    done: null,
    total: null,
    queued_at_ms: 0,
    started_at_ms: null,
    finished_at_ms: null,
    error: null,
    warning: null,
    ...over,
  };
  return { ...EMPTY_SNAPSHOT, seq: 1, running: [job], counts_label: '1 running' };
}

describe('UpdateAllProjectsModal: the run as a whole', () => {
  it('starts at 0 of the chosen projects, with an empty bar', async () => {
    await openRunning(['a', 'b', 'c']);
    expect(h.updateAll).toHaveBeenCalledTimes(1);
    expect(text('progress-line1')).toBe('Updating projects - 0 / 3');
    expect(barWidth()).toBe(0);
  });

  it('advances as projects finish and names the project in progress', async () => {
    await openRunning(['a', 'b', 'c']);
    emit('update_all_progress', boundary('started', 'a', 'Alpha', 1));
    expect(text('progress-line1')).toBe('Updating projects - 0 / 3');
    expect(text('progress-line2')).toBe('Alpha');

    emit('update_all_progress', boundary('finished', 'a', 'Alpha', 1, 'succeeded'));
    emit('update_all_progress', boundary('started', 'b', 'Beta', 2));
    expect(text('progress-line1')).toBe('Updating projects - 1 / 3');
    expect(text('progress-line2')).toBe('Beta');
    expect(barWidth()).toBeCloseTo(100 / 3, 1);

    // A failed project is a finished one.
    emit('update_all_progress', boundary('finished', 'b', 'Beta', 2, 'failed'));
    expect(text('progress-line1')).toBe('Updating projects - 2 / 3');
    expect(barWidth()).toBeCloseTo(200 / 3, 1);
  });

  it('shows the lines of the update_all activity when the registry has it', async () => {
    await openRunning(['a', 'b', 'c']);
    emit('update_all_progress', boundary('started', 'a', 'Alpha', 1));
    activityStore.set(
      runActivity({
        line1: 'Updating projects - 1 / 3',
        line2: 'Beta - copying files',
        done: 1,
        total: 3,
      }),
    );
    flushSync();
    expect(text('progress-line1')).toBe('Updating projects - 1 / 3');
    expect(text('progress-line2')).toBe('Beta - copying files');
    expect(barWidth()).toBeCloseTo(100 / 3, 1);
  });

  it('keeps the per-project rows under the overall block', async () => {
    await openRunning(['a', 'b', 'c']);
    emit('update_all_progress', boundary('started', 'a', 'Alpha', 1));
    const rows = document.querySelectorAll('.ua-rows-live .ua-row');
    expect(rows.length).toBe(1);
    expect(rows[0].textContent).toContain('Alpha');
  });
});
