// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// Update all shows the run AS A WHOLE at the top of its modal: "Updating
// projects - k / N" with a real bar (k finished projects of N chosen), and
// the project and step in progress — from the `update_all` activity when the
// registry has it (the tray panel's own lines), from the modal's event rows
// until then.

// @vitest-environment jsdom

import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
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
import {
  minimizedRunsNow,
  openRun,
  resetMinimizedRunsForTests,
} from '$lib/activity/minimized-runs';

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

describe('UpdateAllProjectsModal: run in background', () => {
  beforeEach(() => {
    activityStore.set(EMPTY_SNAPSHOT);
    resetMinimizedRunsForTests();
    // The test DOM has no top layer: give <dialog> the two methods
    // DialogRoot drives, with the browser's observable behaviour.
    const proto = HTMLDialogElement.prototype;
    proto.showModal = function (this: HTMLDialogElement) {
      this.setAttribute('open', '');
    };
    proto.close = function (this: HTMLDialogElement) {
      if (!this.hasAttribute('open')) return;
      this.removeAttribute('open');
      this.dispatchEvent(new Event('close'));
    };
  });

  function dialogOpen(): boolean {
    return document.querySelector('dialog')?.hasAttribute('open') === true;
  }

  it('puts the dialog away without ending the run, and brings it back with its rows', async () => {
    await openRunning(['a', 'b', 'c']);
    emit('update_all_progress', boundary('started', 'a', 'Alpha', 1));
    expect(dialogOpen()).toBe(true);
    expect(minimizedRunsNow()).toEqual([]);

    document.querySelector<HTMLButtonElement>('[data-testid="update-all-minimize"]')!.click();
    await settle();
    expect(dialogOpen()).toBe(false);
    expect(minimizedRunsNow()).toEqual([{ id: 'update_all', label: 'Update all', running: true }]);

    // The run goes on while the dialog is away: its events still land.
    emit('update_all_progress', boundary('finished', 'a', 'Alpha', 1, 'succeeded'));
    emit('update_all_progress', boundary('started', 'b', 'Beta', 2));

    // The chip (or the activity panel's row) restores the SAME dialog.
    expect(openRun('update_all')).toBe('restored');
    await settle();
    expect(dialogOpen()).toBe(true);
    expect(minimizedRunsNow()).toEqual([]);
    expect(text('progress-line1')).toBe('Updating projects - 1 / 3');
    expect(text('progress-line2')).toBe('Beta');
    // One run only: putting the dialog away and back started nothing.
    expect(h.updateAll).toHaveBeenCalledTimes(1);
  });

  it('Escape while the run is in flight puts the dialog away instead of closing it', async () => {
    await openRunning(['a', 'b', 'c']);
    emit('update_all_progress', boundary('started', 'a', 'Alpha', 1));
    // What the browser does on Escape (and on a click outside): close().
    document.querySelector('dialog')!.close();
    await settle();
    expect(dialogOpen()).toBe(false);
    expect(minimizedRunsNow()).toEqual([{ id: 'update_all', label: 'Update all', running: true }]);
    // Not closed: restoring shows the same run, nothing was reset or restarted.
    openRun('update_all');
    await settle();
    expect(dialogOpen()).toBe(true);
    expect(text('progress-line2')).toBe('Alpha');
    expect(h.updateAll).toHaveBeenCalledTimes(1);
  });

  it('a run that ends while the dialog is away comes back on its report', async () => {
    let finish!: (report: unknown) => void;
    h.updateAll.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    app = mount(UpdateAllProjectsModal, {
      target: document.body,
      props: { open: true, autoStart: true, projectIds: ['a'] },
    });
    await settle();
    document.querySelector<HTMLButtonElement>('[data-testid="update-all-minimize"]')!.click();
    await settle();

    finish({ updated: [], total_succeeded: 1, total_failed: 0, total_skipped: 0 });
    await settle();
    expect(dialogOpen()).toBe(false);
    expect(minimizedRunsNow()).toEqual([{ id: 'update_all', label: 'Update all', running: false }]);

    openRun('update_all');
    await settle();
    expect(dialogOpen()).toBe(true);
    expect(document.querySelector('.ua-summary')?.textContent?.replace(/\s+/g, ' ')).toContain(
      '1 updated',
    );
  });

  it('opened while an Update all is already running, it follows that run and starts none', async () => {
    activityStore.set(
      runActivity({ line1: 'Updating projects - 2 / 5', line2: 'Gamma - copying files', done: 2, total: 5 }),
    );
    app = mount(UpdateAllProjectsModal, { target: document.body, props: { open: true } });
    await settle();
    expect(h.updateAll).not.toHaveBeenCalled();
    expect(text('progress-line1')).toBe('Updating projects - 2 / 5');
    expect(text('progress-line2')).toBe('Gamma - copying files');

    // The run ends with a warning: the dialog shows what the registry says.
    activityStore.set({
      ...EMPTY_SNAPSHOT,
      seq: 2,
      recent: [
        {
          ...runActivity({}).running[0],
          status: 'warning',
          warning: '1 of 5 projects failed: Beta',
        },
      ],
    });
    await settle();
    expect(
      document.querySelector('[data-testid="update-all-attached-note"]')?.textContent,
    ).toBe('1 of 5 projects failed: Beta');
    expect(h.updateAll).not.toHaveBeenCalled();
  });

  it('without a running Update all it still asks before starting one', async () => {
    app = mount(UpdateAllProjectsModal, { target: document.body, props: { open: true } });
    await settle();
    expect(h.updateAll).not.toHaveBeenCalled();
    expect(document.querySelector('[data-testid="update-all-minimize"]')).toBeNull();
    expect(document.querySelector('.ua-title')?.textContent).toContain('Update all projects');
  });
});

describe('UpdateAllProjectsModal: the report lists projects, their lines on demand', () => {
  function row(
    id: string,
    name: string,
    over: Record<string, unknown> = {},
  ): Record<string, unknown> {
    return {
      project_id: id,
      project_name: name,
      status: 'succeeded',
      error: null,
      warnings: [],
      notices: ['Code graph: nothing queued', 'Knowledge sync: nothing needed'],
      summary: null,
      ...over,
    };
  }

  async function openReport(rows: Record<string, unknown>[]) {
    h.updateAll.mockResolvedValue({
      updated: rows,
      total_succeeded: rows.filter((r) => r.status === 'succeeded').length,
      total_failed: rows.filter((r) => r.status === 'failed').length,
      total_skipped: rows.filter((r) => r.status === 'skipped').length,
    });
    app = mount(UpdateAllProjectsModal, {
      target: document.body,
      props: { open: true, autoStart: true, projectIds: rows.map((r) => String(r.project_id)) },
    });
    await settle();
  }

  const names = () =>
    [...document.querySelectorAll('.ua-rows .ua-row-name')].map((n) => n.textContent?.trim());
  const chip = (label: string) =>
    [...document.querySelectorAll<HTMLButtonElement>('.ua-filters .ua-chip')].find((c) =>
      c.textContent?.startsWith(label),
    )!;

  it('opens on the projects that need attention, with counts on every filter', async () => {
    await openReport([
      row('a', 'my-shop'),
      row('b', 'travel-app', { warnings: ['bundled skill x has no model'] }),
      row('c', 'notes-api', { status: 'skipped', skip_reason: 'bundle already current', notices: [] }),
    ]);
    expect(chip('Needs attention').getAttribute('aria-pressed')).toBe('true');
    expect(chip('Needs attention').textContent).toContain('1');
    expect(chip('All').textContent).toContain('3');
    expect(chip('Skipped').textContent).toContain('1');
    expect(names()).toEqual(['travel-app']);

    chip('All').click();
    flushSync();
    expect(names()).toEqual(['my-shop', 'travel-app', 'notes-api']);
  });

  it('a clean run opens on All, and a project lines stay closed until its name is clicked', async () => {
    await openReport([row('a', 'my-shop'), row('b', 'travel-app')]);
    expect(chip('All').getAttribute('aria-pressed')).toBe('true');
    expect(document.querySelectorAll('.ua-row-notice').length).toBe(0);

    const toggle = document.querySelector<HTMLButtonElement>('.ua-row-toggle')!;
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    toggle.click();
    flushSync();
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    const notices = [...document.querySelectorAll('.ua-row-notice')].map((n) => n.textContent);
    expect(notices).toEqual(['Code graph: nothing queued', 'Knowledge sync: nothing needed']);

    toggle.click();
    flushSync();
    expect(document.querySelectorAll('.ua-row-notice').length).toBe(0);
  });

  it('a filter with no project says so', async () => {
    await openReport([row('a', 'my-shop')]);
    chip('Failed').click();
    flushSync();
    expect(names()).toEqual([]);
    expect(document.querySelector('.ua-rows-empty')?.textContent).toContain('No project in this filter');
  });
});
