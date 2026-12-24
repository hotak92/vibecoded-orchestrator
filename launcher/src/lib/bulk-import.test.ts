// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "Add several projects": what is ticked, and the one-after-the-other run.

import { describe, expect, it } from 'vitest';
import {
  chosenProjects,
  createBulkImport,
  initialSelection,
  MAX_SILENT_MS,
  MAX_UNREADABLE,
  scanNotes,
  selectAll,
  totalsLine,
  type ImportState,
  type ProjectScan,
  type ScannedProject,
} from './bulk-import';
import type { AddRequest } from '$lib/stores/project-setup';
import type { CreateProjectResult, ProjectSetupView } from '$lib/types/launcher';

function found(name: string, extra: Partial<ScannedProject> = {}): ScannedProject {
  return {
    folder_path: `/code/${name}`,
    name,
    signals: ['.git (git repository)'],
    existing_content: false,
    previously_set_up: false,
    linked_worktree: false,
    blocked: null,
    ...extra,
  };
}

function scanOf(projects: ScannedProject[], extra: Partial<ProjectScan> = {}): ProjectScan {
  return {
    root: '/code',
    root_is_project: false,
    projects,
    already_registered: 0,
    vco_clones: 0,
    unreadable: [],
    truncated: false,
    ...extra,
  };
}

const setup = (status: string, extra: Partial<ProjectSetupView> = {}) =>
  ({ project_id: 'x', status, phase: null, warnings: [], error_message: null, ...extra }) as ProjectSetupView;

/** A run against a scripted backend. `log` records the order of events. */
function harness(over: {
  add?: (req: AddRequest) => Promise<CreateProjectResult | null>;
  setupStatus?: (id: string) => Promise<ProjectSetupView | null>;
  onPause?: (ms: number) => void;
  retrySetup?: (id: string) => Promise<void>;
} = {}) {
  const log: string[] = [];
  const requests: AddRequest[] = [];
  let state: ImportState = { rows: [], running: false, stopping: false };
  const ctl = createBulkImport({
    add: async (req) => {
      log.push(`add ${req.name}`);
      requests.push(req);
      if (over.add) return over.add(req);
      return { project: { id: req.name }, warnings: [] } as unknown as CreateProjectResult;
    },
    setupStatus: async (id) => {
      const view = over.setupStatus ? await over.setupStatus(id) : setup('done');
      log.push(`status ${id} ${view?.status ?? 'none'}`);
      return view;
    },
    retrySetup: async (id) => {
      log.push(`retry ${id}`);
      await over.retrySetup?.(id);
    },
    pause: async (ms) => over.onPause?.(ms),
    onChange: (s) => (state = s),
  });
  return { ctl, log, requests, state: () => state };
}

describe('selection', () => {
  const scan = scanOf([
    found('a'),
    found('locked', { blocked: 'Your account cannot write to this folder.' }),
    found('wt', { linked_worktree: true }),
  ]);

  it('ticks what VCO can add, and leaves worktrees to the user', () => {
    expect([...initialSelection(scan)]).toEqual(['/code/a']);
    expect([...selectAll(scan)]).toEqual(['/code/a', '/code/wt']);
  });

  it('never returns a blocked folder, even when the set holds it', () => {
    const all = new Set(scan.projects.map((p) => p.folder_path));
    expect(chosenProjects(scan, all).map((p) => p.name)).toEqual(['a', 'wt']);
    expect(chosenProjects(scan, new Set())).toEqual([]);
  });

  it('says what was left out, and nothing when nothing was', () => {
    expect(scanNotes(scan)).toEqual([]);
    const notes = scanNotes(
      scanOf([], {
        root_is_project: true,
        already_registered: 2,
        vco_clones: 1,
        unreadable: ['/code/x'],
        truncated: true,
      }),
    ).join('\n');
    for (const part of ['is a project itself', '2 folders already', '1 copy of VCO', '1 folder could not', 'its limit']) {
      expect(notes).toContain(part);
    }
  });
});

describe('the run', () => {
  it('starts the next project only when the setup of the previous one ended', async () => {
    const polls: Record<string, string[]> = { a: ['pending', 'running', 'done'], b: ['deferred'] };
    const h = harness({ setupStatus: async (id) => setup(polls[id].shift()!) });
    const totals = await h.ctl.run([found('a'), found('b')], false);
    expect(h.log).toEqual([
      'add a',
      'status a pending',
      'status a running',
      'status a done',
      'add b',
      'status b deferred',
    ]);
    expect(totals).toEqual({ added: 2, failed: 0, notStarted: 0 });
    expect(h.state().running).toBe(false);
  });

  it('sends the same request "+ Add Project" sends, with the safe-add choice', async () => {
    const h = harness();
    await h.ctl.run([found('a')], true);
    expect(h.requests).toEqual([{ name: 'a', folder_path: '/code/a', host: 'base', safe_add: true }]);
  });

  it('goes on after a failure and keeps its reason', async () => {
    const h = harness({
      add: async (req) => {
        if (req.name === 'a') throw new Error('cannot create folder');
        return { project: { id: req.name }, warnings: [] } as unknown as CreateProjectResult;
      },
      setupStatus: async (id) =>
        id === 'b'
          ? setup('failed', { error_message: 'install-bundle: exit 2' })
          : setup('done', { warnings: [{ message: 'kept 1 file', severity: 'info' }] }),
    });
    const totals = await h.ctl.run([found('a'), found('b'), found('c')], false);
    expect(totals).toEqual({ added: 1, failed: 2, notStarted: 0 });
    expect(h.state().rows.map((r) => [r.status, r.error, r.projectId, r.warnings])).toEqual([
      ['failed', 'cannot create folder', null, []],
      ['failed', 'install-bundle: exit 2', 'b', []],
      ['added', null, 'c', ['kept 1 file']],
    ]);
  });

  it('a stop lets the current project finish and starts no other', async () => {
    const polls = ['running', 'running', 'done'];
    const h = harness({
      setupStatus: async () => setup(polls.shift() ?? 'done'),
      onPause: () => h.ctl.stop(),
    });
    const totals = await h.ctl.run([found('a'), found('b'), found('c')], false);
    expect(h.log.filter((l) => l.startsWith('add'))).toEqual(['add a']);
    expect(polls).toEqual([]);
    expect(h.state().rows.map((r) => r.status)).toEqual(['added', 'not-started', 'not-started']);
    expect(totalsLine(totals)).toBe('1 project added, 2 not started.');
  });

  it('an unreadable status is asked again, not taken as an end', async () => {
    let reads = 0;
    const h = harness({
      setupStatus: async () => {
        if (++reads < 3) throw new Error('launcher.db is busy');
        return setup('done');
      },
    });
    await h.ctl.run([found('a')], false);
    expect(reads).toBe(3);
    expect(h.state().rows[0]).toMatchObject({ status: 'added', warnings: [] });
  });

  it('a status that stays unreadable is asked less and less often, then the next project starts', async () => {
    const pauses: number[] = [];
    const h = harness({
      setupStatus: async (id) => {
        if (id === 'a') throw new Error('launcher.db is busy');
        return setup('done');
      },
      onPause: (ms) => pauses.push(ms),
    });
    const totals = await h.ctl.run([found('a'), found('b')], false);
    expect(totals).toEqual({ added: 2, failed: 0, notStarted: 0 });
    expect(pauses.slice(0, 7)).toEqual([1000, 2000, 4000, 8000, 16000, 30000, 30000]);
    expect(pauses).toHaveLength(MAX_UNREADABLE - 1);
    expect(h.state().rows[0].warnings[0]).toContain('launcher.db is busy');
    expect(h.state().rows[1].warnings).toEqual([]);
  });

  it('unreadable statuses count only in a row', async () => {
    let reads = 0;
    const h = harness({
      setupStatus: async () => {
        if (++reads % 2) throw new Error('busy');
        return setup(reads > 4 * MAX_UNREADABLE ? 'done' : 'running');
      },
    });
    await h.ctl.run([found('a')], false);
    expect(h.state().rows[0].warnings).toEqual([]);
  });

  it('a setup without any progress for hours does not hold the others back', async () => {
    let waited = 0;
    const h = harness({
      setupStatus: async (id) => setup(id === 'a' ? 'running' : 'done'),
      onPause: (ms) => (waited += ms),
    });
    await h.ctl.run([found('a'), found('b')], false);
    expect(waited).toBeGreaterThanOrEqual(MAX_SILENT_MS);
    expect(h.state().rows.map((r) => r.status)).toEqual(['added', 'added']);
    expect(h.state().rows[0].warnings[0]).toContain('no progress for six hours');
  });

  it('after a stop, an unreadable status ends the run instead of holding it open', async () => {
    const h = harness({
      setupStatus: async () => {
        throw new Error('gone');
      },
      onPause: () => h.ctl.stop(),
    });
    await h.ctl.run([found('a'), found('b')], false);
    expect(h.state().rows.map((r) => r.status)).toEqual(['added', 'not-started']);
    expect(h.state().rows[0].warnings[0]).toContain('gone');
  });

  it('a failed setup can be run again; a project that was not added cannot', async () => {
    const polls = ['failed', 'failed', 'running', 'done'];
    let refuse = false;
    const h = harness({
      add: async (req) => {
        if (req.name === 'b') throw new Error('no');
        return { project: { id: 'id-a' }, warnings: [] } as unknown as CreateProjectResult;
      },
      setupStatus: async () => setup(polls.shift() ?? 'done', { error_message: 'boom' }),
      retrySetup: async () => {
        if (refuse) throw new Error('a setup is already in progress');
      },
    });
    await h.ctl.run([found('a'), found('b')], false);
    await h.ctl.retry(1);
    expect(h.log).not.toContain('retry b');
    await h.ctl.retry(0);
    expect(h.state().rows[0]).toMatchObject({ status: 'failed', error: 'boom' });
    refuse = true;
    await h.ctl.retry(0);
    expect(h.state().rows[0]).toMatchObject({ status: 'failed', error: 'a setup is already in progress' });
    refuse = false;
    await h.ctl.retry(0);
    expect(h.state().rows[0]).toMatchObject({ status: 'added', error: null });
    expect(h.log.filter((l) => l === 'retry id-a')).toHaveLength(3);
    expect(h.state().running).toBe(false);
  });

  it('a second run while one is going does nothing', async () => {
    const h = harness();
    const first = h.ctl.run([found('a')], false);
    await h.ctl.run([found('b')], false);
    await first;
    expect(h.requests.map((r) => r.name)).toEqual(['a']);
  });

  it('a run after a stopped one starts normally', async () => {
    const h = harness();
    const first = h.ctl.run([found('a'), found('b')], false);
    h.ctl.stop();
    await first;
    await h.ctl.run([found('c')], false);
    expect(h.requests.map((r) => r.name)).toEqual(['a', 'c']);
  });
});
