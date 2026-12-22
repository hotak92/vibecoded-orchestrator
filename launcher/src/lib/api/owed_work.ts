// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// v0.2.107 (A-003) — Preferences → Services → "Owed background work": the
// machine's one owed-work queue (projects whose skipped KG seed, secondary
// backfill or code-graph walk waits for Weaviate and a free slot) and its one
// worker. Every decision the line makes lives here (vitest-pinned, injected
// `invoke`); `OwedWorkQueue.svelte` is markup over it. The queue itself is
// `vco_lib.owed_work`, read through `get_owed_work_status`.

export interface InvokeDeps {
  invoke: <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>;
}

/** Mirror of `vco_lib.owed_work.status` JSON. */
export interface OwedWorkStatus {
  ok: boolean;
  queued: number;
  worker_running: boolean;
  /** Queued projects, in the order the worker takes them. */
  projects: Array<{ key: string; folder: string; enqueued_at: number; tries: number }>;
  /** The job the worker is running now, or null/absent (an older vco_lib
   *  does not send the key). */
  running?: OwedWorkRunning | null;
  error?: string;
}

/** Mirror of `vco_lib.owed_work.running_job`. */
export interface OwedWorkRunning {
  key: string;
  folder: string;
  /** Unix SECONDS the job started (Python `time.time()`), or null. */
  started_at: number | null;
  log: string | null;
  /** The step ("code graph: 410 / 3,310 files", or "working"). */
  line1: string;
  /** What the job is doing now: the analyzer's words, or its log's last line. */
  line2: string | null;
  /** Present only with a real total (the code-graph walk's file counter). */
  done?: number;
  total?: number;
}

/** The two-line display of the running job, in `ProgressLines`' props. */
export interface OwedWorkLines {
  line1: string;
  line2: string | null;
  done: number | null;
  total: number | null;
  startedAtMs: number | null;
}

export function loadOwedWorkStatus(deps: InvokeDeps): Promise<OwedWorkStatus> {
  return deps.invoke<OwedWorkStatus>('get_owed_work_status');
}

/** The folder's last path segment (either separator). */
export function projectLabel(folder: string): string {
  const parts = folder.split(/[\\/]+/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : folder;
}

/** The one-line state under "Owed background work". */
export function queueLine(st: OwedWorkStatus): string {
  if (!st.ok) return `Could not read the owed-work queue${st.error ? `: ${st.error}` : ''}.`;
  if (st.queued === 0) return 'Nothing queued — no skipped background work is waiting.';
  const names = st.projects.map((p) => projectLabel(p.folder)).join(', ');
  const n = st.queued === 1 ? '1 project' : `${st.queued} projects`;
  const state = st.worker_running
    ? 'the background worker is running them one at a time'
    : 'they run once Weaviate is ready (the worker starts with the next session or prompt)';
  return `${n} queued (${names}) — ${state}.`;
}

/**
 * The running job as two lines: line 1 names the project and the step
 * ("SerataPerfetta - code graph: 410 / 3,310 files"), line 2 is what the job
 * is doing now. A bar only when the job reports a real total. `null` when
 * nothing runs (or the status could not be read).
 */
export function runningLines(st: OwedWorkStatus): OwedWorkLines | null {
  const job = st.ok ? st.running : null;
  if (!job) return null;
  const hasTotal = typeof job.total === 'number' && job.total > 0 && typeof job.done === 'number';
  return {
    line1: `${projectLabel(job.folder)} - ${job.line1}`,
    line2: job.line2 ?? null,
    done: hasTotal ? (job.done as number) : null,
    total: hasTotal ? (job.total as number) : null,
    startedAtMs: typeof job.started_at === 'number' ? Math.round(job.started_at * 1000) : null,
  };
}

/** One row of the queue list. */
export interface OwedWorkQueueRow {
  key: string;
  label: string;
  /** This is the project the worker is on right now. */
  running: boolean;
  /** Its position among the projects still waiting (1-based); null if running. */
  position: number | null;
  tries: number;
}

/**
 * The queued projects in worker order, the one in progress marked. Shown
 * only when it adds something to the one-line summary — two or more projects.
 */
export function queueRows(st: OwedWorkStatus): OwedWorkQueueRow[] {
  if (!st.ok || st.projects.length < 2) return [];
  const runningKey = st.running?.key ?? null;
  let waiting = 0;
  return st.projects.map((p) => {
    const running = p.key === runningKey;
    if (!running) waiting += 1;
    return {
      key: p.key,
      label: projectLabel(p.folder),
      running,
      position: running ? null : waiting,
      tries: p.tries,
    };
  });
}

/** Re-read the status on a timer only while a worker is running jobs. */
export function shouldPoll(st: OwedWorkStatus | null): boolean {
  return !!st && st.ok && st.worker_running && st.queued > 0;
}

/** Seconds between two status reads while the worker runs (each read is one
 *  short Python process — the queue lives in `vco_lib.owed_work`). */
export const OWED_WORK_POLL_MS = 10_000;
