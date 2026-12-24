// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// v0.2.107 (A-003) — Preferences → Services → "Owed background work": the
// line's decisions (owed_work.ts) and its wiring (the component calls them,
// the page mounts it in the Services section, the command is registered).

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import {
  loadOwedWorkStatus,
  projectLabel,
  queueLine,
  queueRows,
  runningLines,
  shouldPoll,
  type OwedWorkRunning,
  type OwedWorkStatus,
} from './owed_work';

const here = dirname(fileURLToPath(import.meta.url));

function st(over: Partial<OwedWorkStatus> = {}): OwedWorkStatus {
  return { ok: true, queued: 0, worker_running: false, projects: [], ...over };
}

const two = [
  { key: 'a-1', folder: '/home/u/Projects/alpha', enqueued_at: 1, tries: 0 },
  { key: 'b-2', folder: 'C:\\Users\\u\\beta', enqueued_at: 2, tries: 1 },
];

describe('queueLine', () => {
  it('says nothing is waiting on an empty queue', () => {
    expect(queueLine(st())).toBe('Nothing queued — no skipped background work is waiting.');
  });

  it('names the queued projects and a running worker', () => {
    expect(queueLine(st({ queued: 2, worker_running: true, projects: two }))).toBe(
      '2 projects queued (alpha, beta) — the background worker is running them one at a time.',
    );
  });

  it('says when they will run while no worker runs', () => {
    expect(queueLine(st({ queued: 1, projects: [two[0]] }))).toContain(
      '1 project queued (alpha) — they run once Weaviate is ready',
    );
  });

  it('reports an unreadable queue instead of "nothing queued"', () => {
    expect(queueLine(st({ ok: false, error: 'boom' }))).toBe(
      'Could not read the owed-work queue: boom.',
    );
  });

  it('labels POSIX and Windows folders', () => {
    expect(projectLabel('/a/b/c/')).toBe('c');
    expect(projectLabel('C:\\x\\y')).toBe('y');
  });
});

function running(over: Partial<OwedWorkRunning> = {}): OwedWorkRunning {
  return {
    key: 'a-1',
    folder: '/home/u/Projects/alpha',
    started_at: 1_700_000_000,
    log: '/logs/owed-work-a-1.log',
    line1: 'working',
    line2: null,
    ...over,
  };
}

describe('runningLines — the job in progress', () => {
  it('nothing running → no lines', () => {
    expect(runningLines(st())).toBeNull();
    expect(runningLines(st({ running: null }))).toBeNull();
    // An unreadable status never shows a job.
    expect(runningLines(st({ ok: false, running: running() }))).toBeNull();
  });

  it('a code-graph walk: project + real file counter, the analyzer on line 2, a bar', () => {
    const lines = runningLines(
      st({
        queued: 1,
        worker_running: true,
        projects: [two[0]],
        running: running({
          line1: 'code graph: 410 / 3,310 files',
          line2: 'Analyzing src/app/page.tsx',
          done: 410,
          total: 3310,
        }),
      }),
    );
    expect(lines).toEqual({
      line1: 'alpha - code graph: 410 / 3,310 files',
      line2: 'Analyzing src/app/page.tsx',
      done: 410,
      total: 3310,
      startedAtMs: 1_700_000_000_000,
    });
  });

  it('any other job: the log\'s last line, and never a bar', () => {
    const lines = runningLines(
      st({ running: running({ line2: 'Syncing node: Brand voice (concept)' }) }),
    );
    expect(lines?.line1).toBe('alpha - working');
    expect(lines?.line2).toBe('Syncing node: Brand voice (concept)');
    expect(lines?.done).toBeNull();
    expect(lines?.total).toBeNull();
    // A total of 0, or a total without a counter, draws no bar either.
    expect(runningLines(st({ running: running({ total: 0, done: 0 }) }))?.total).toBeNull();
    expect(runningLines(st({ running: running({ total: 9 }) }))?.total).toBeNull();
    // No start time → no elapsed time (the display computes it, never the text).
    expect(runningLines(st({ running: running({ started_at: null }) }))?.startedAtMs).toBeNull();
  });
});

describe('queueRows — the queue in worker order', () => {
  it('one project (or none) adds nothing to the summary line', () => {
    expect(queueRows(st())).toEqual([]);
    expect(queueRows(st({ queued: 1, projects: [two[0]] }))).toEqual([]);
  });

  it('marks the running project and numbers the ones still waiting', () => {
    const three = [...two, { key: 'c-3', folder: '/p/gamma', enqueued_at: 3, tries: 0 }];
    const rows = queueRows(
      st({ queued: 3, worker_running: true, projects: three, running: running({ key: 'b-2' }) }),
    );
    expect(rows.map((r) => [r.label, r.running, r.position])).toEqual([
      ['alpha', false, 1],
      ['beta', true, null],
      ['gamma', false, 2],
    ]);
    expect(rows[1].tries).toBe(1);
    // Nothing running: every project is waiting, in order.
    expect(queueRows(st({ queued: 2, projects: two })).map((r) => r.position)).toEqual([1, 2]);
  });
});

describe('shouldPoll — a timer only while the worker runs jobs', () => {
  it('polls only for a running worker with a non-empty queue', () => {
    expect(shouldPoll(null)).toBe(false);
    expect(shouldPoll(st())).toBe(false);
    expect(shouldPoll(st({ queued: 2, projects: two }))).toBe(false);
    expect(shouldPoll(st({ queued: 0, worker_running: true }))).toBe(false);
    expect(shouldPoll(st({ queued: 2, worker_running: true, projects: two }))).toBe(true);
    expect(shouldPoll(st({ ok: false, queued: 2, worker_running: true }))).toBe(false);
  });
});

describe('the status shape matches vco_lib.owed_work', () => {
  const py = readFileSync(resolve(here, '../../../../vco_lib/owed_work.py'), 'utf-8');

  it('status() sends `running`, and running_job() the fields the lines read', () => {
    const status = py.slice(py.indexOf('def status() -> dict:'), py.indexOf('def main('));
    expect(status).toContain('"running": running_job()');
    const job = py.slice(py.indexOf('def running_job()'), py.indexOf('def _job_log('));
    for (const field of ['"key"', '"folder"', '"started_at"', '"log"', '"line1"', '"line2"']) {
      expect(job).toContain(field);
    }
  });
});

describe('wiring', () => {
  const component = readFileSync(resolve(here, '../preferences/OwedWorkQueue.svelte'), 'utf-8');
  const page = readFileSync(resolve(here, '../../routes/preferences/+page.svelte'), 'utf-8');
  const lib = readFileSync(resolve(here, '../../../src-tauri/src/lib.rs'), 'utf-8');

  it('the component reads through the tested functions', () => {
    expect(component).toContain('loadOwedWorkStatus({ invoke })');
    expect(component).toContain('queueLine(st)');
  });

  it('the component shows the running job with ProgressLines and the ordered queue', () => {
    expect(component).toContain('runningLines(st)');
    expect(component).toContain('queueRows(st)');
    expect(component).toMatch(/\{#if job\}[\s\S]*?<ProgressLines[\s\S]*?total=\{job\.total\}/);
    expect(component).toContain('{#each rows as r (r.key)}');
    // The timer follows shouldPoll: none while nothing runs.
    expect(component).toContain('shouldPoll(st)');
    expect(component).toContain('onDestroy(() => stopPolling?.())');
  });

  it('the page mounts it inside the Services section', () => {
    const section = page.slice(page.indexOf('id="pr-services-watcher-title"'));
    const end = section.indexOf('</section>');
    expect(section.slice(0, end)).toContain('<OwedWorkQueue />');
  });

  it('the command it invokes is registered', async () => {
    expect(lib).toContain('commands::owed_work::get_owed_work_status');
    const calls: string[] = [];
    await loadOwedWorkStatus({
      invoke: async <T>(cmd: string): Promise<T> => {
        calls.push(cmd);
        return st() as T;
      },
    });
    expect(calls).toEqual(['get_owed_work_status']);
  });
});
