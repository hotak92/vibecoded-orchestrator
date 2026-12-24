// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// "Add several projects": the selection rules and the one-after-the-other
// run behind BulkImportProjectsModal.svelte. No DOM and no Tauri import, so
// both are unit-tested directly (bulk-import.test.ts).
//
// The run adds each folder with the SAME call "+ Add Project" makes
// (`projectSetup.enqueueAdd`), then waits for that project's background setup
// to end before it starts the next one: `create_project_v2` returns while the
// bundle install is still running, so without the wait ten folders would be
// ten installs at once. The code-graph and knowledge-graph work each setup
// queues at its end is limited by the launcher's own queues (embed_admission.rs).

import type { AddRequest } from '$lib/stores/project-setup';
import type { CreateProjectResult, ProjectSetupPhase, ProjectSetupView } from '$lib/types/launcher';

/** Mirrors `ScannedProject` in commands/project_scan.rs. */
export interface ScannedProject {
  folder_path: string;
  name: string;
  signals: string[];
  existing_content: boolean;
  previously_set_up: boolean;
  linked_worktree: boolean;
  blocked: string | null;
}

/** Mirrors `ProjectScan` in commands/project_scan.rs. */
export interface ProjectScan {
  root: string;
  root_is_project: boolean;
  projects: ScannedProject[];
  already_registered: number;
  vco_clones: number;
  unreadable: string[];
  truncated: boolean;
}

// ─── Selection ─────────────────────────────────────────────────────────────

/** Ticked when the list opens: everything VCO can add, except worktrees of
 *  another repository, which are rarely a project of their own. */
export function initialSelection(scan: ProjectScan): Set<string> {
  return new Set(
    scan.projects.filter((p) => !p.blocked && !p.linked_worktree).map((p) => p.folder_path),
  );
}

/** Every folder VCO can add. */
export function selectAll(scan: ProjectScan): Set<string> {
  return new Set(scan.projects.filter((p) => !p.blocked).map((p) => p.folder_path));
}

/** The ticked folders in list order. A blocked folder is never returned,
 *  whatever the set says. */
export function chosenProjects(scan: ProjectScan, selected: ReadonlySet<string>): ScannedProject[] {
  return scan.projects.filter((p) => !p.blocked && selected.has(p.folder_path));
}

const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** What the scan left out, as plain sentences. */
export function scanNotes(scan: ProjectScan): string[] {
  const notes: string[] = [];
  if (scan.root_is_project) {
    notes.push(
      'The folder you chose is a project itself. To add it, use “+ Add Project”; below are only the projects inside it.',
    );
  }
  if (scan.already_registered > 0) {
    notes.push(`${count(scan.already_registered, 'folder')} already in VCO, not listed.`);
  }
  if (scan.vco_clones > 0) {
    notes.push(`${count(scan.vco_clones, 'copy', 'copies')} of VCO itself, not listed.`);
  }
  if (scan.unreadable.length > 0) {
    notes.push(`${count(scan.unreadable.length, 'folder')} could not be read.`);
  }
  if (scan.truncated) {
    notes.push('The search stopped at its limit. Choose a smaller folder to see the rest.');
  }
  return notes;
}

// ─── The run ───────────────────────────────────────────────────────────────

export type ImportStatus =
  | 'waiting'
  | 'adding'
  | 'setting-up'
  | 'added'
  | 'failed'
  | 'not-started';

export interface ImportRow {
  folder_path: string;
  name: string;
  status: ImportStatus;
  /** Setup phase while `setting-up`. */
  phase: ProjectSetupPhase | null;
  /** Why it failed. */
  error: string | null;
  /** Set once the project is registered; a failed setup can then be retried. */
  projectId: string | null;
  /** What the setup reported besides success. */
  warnings: string[];
}

export interface ImportState {
  rows: ImportRow[];
  running: boolean;
  /** A stop was asked for; the current project still finishes. */
  stopping: boolean;
}

export interface ImportDeps {
  add: (req: AddRequest) => Promise<CreateProjectResult | null>;
  setupStatus: (projectId: string) => Promise<ProjectSetupView | null>;
  /** Run a failed setup again (the setup banner's Retry). */
  retrySetup: (projectId: string) => Promise<void>;
  /** Pause between two status reads, in milliseconds. */
  pause: (ms: number) => Promise<void>;
  onChange: (state: ImportState) => void;
}

export interface ImportTotals {
  added: number;
  failed: number;
  notStarted: number;
}

export function importTotals(rows: ImportRow[]): ImportTotals {
  const n = (s: ImportStatus) => rows.filter((r) => r.status === s).length;
  return { added: n('added'), failed: n('failed'), notStarted: n('not-started') };
}

/** One sentence for the report and the closing toast. */
export function totalsLine(t: ImportTotals): string {
  const parts = [`${count(t.added, 'project')} added`];
  if (t.failed > 0) parts.push(`${t.failed} failed`);
  if (t.notStarted > 0) parts.push(`${t.notStarted} not started`);
  return `${parts.join(', ')}.`;
}

const SECOND = 1000;
/** Unreadable statuses in a row before the run goes on without this one: with
 *  the pauses below, about ten minutes. */
export const MAX_UNREADABLE = 24;
/** A setup that shows no progress for this long is left to run on its own.
 *  The same six hours after which the launcher itself no longer counts a setup
 *  as running (create_project_v2), so a slow first install is never cut off. */
export const MAX_SILENT_MS = 6 * 60 * 60 * SECOND;

/** Pause after the n-th unreadable status in a row: 1, 2, 4 … 30 seconds. */
export const errorPauseMs = (n: number) => Math.min(30, 2 ** (n - 1)) * SECOND;
/** Pause while a setup runs: every second for a minute, then every five. */
export const runningPauseMs = (silentMs: number) => (silentMs < 60 * SECOND ? 1 : 5) * SECOND;

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

export function createBulkImport(deps: ImportDeps) {
  let state: ImportState = { rows: [], running: false, stopping: false };

  function set(next: Partial<ImportState>) {
    state = { ...state, ...next };
    deps.onChange(state);
  }
  function patch(index: number, next: Partial<ImportRow>) {
    set({ rows: state.rows.map((r, i) => (i === index ? { ...r, ...next } : r)) });
  }

  /** Follow one project's background setup to its end. */
  async function followSetup(index: number, projectId: string): Promise<void> {
    let unreadable = 0;
    let silentMs = 0;
    let seen = '';
    const leave = (why: string) => patch(index, { status: 'added', phase: null, warnings: [why] });
    for (;;) {
      let view: ProjectSetupView | null;
      try {
        view = await deps.setupStatus(projectId);
      } catch (e) {
        // One unreadable status says nothing about the setup: ask again, less
        // and less often. Once a stop was asked for there is no next project to
        // hold back.
        unreadable += 1;
        if (state.stopping || unreadable >= MAX_UNREADABLE) {
          leave(`Added, but its setup status could not be read: ${message(e)}. The project's page shows it.`);
          return;
        }
        await deps.pause(errorPauseMs(unreadable));
        continue;
      }
      unreadable = 0;
      // No row: the project was removed again, or its setup was not recorded.
      if (!view) {
        patch(index, { status: 'added', phase: null });
        return;
      }
      const warnings = view.warnings.map((w) => w.message);
      if (view.status === 'failed') {
        const error = view.error_message ?? 'Setup failed.';
        patch(index, { status: 'failed', phase: null, error, warnings });
        return;
      }
      if (view.status === 'done' || view.status === 'deferred') {
        patch(index, { status: 'added', phase: null, warnings });
        return;
      }
      if (state.rows[index].phase !== view.phase) patch(index, { phase: view.phase });
      const now = `${view.status} ${view.phase} ${warnings.length}`;
      if (now !== seen) silentMs = 0;
      seen = now;
      if (silentMs >= MAX_SILENT_MS) {
        leave("Added, but its setup has shown no progress for six hours. The project's page shows its state.");
        return;
      }
      const wait = runningPauseMs(silentMs);
      silentMs += wait;
      await deps.pause(wait);
    }
  }

  return {
    /** Add `projects` one after the other. Never throws; a project that fails
     *  is recorded and the next one starts. */
    async run(projects: ScannedProject[], safeAdd: boolean): Promise<ImportTotals> {
      if (state.running) return importTotals(state.rows);
      set({
        running: true,
        stopping: false,
        rows: projects.map((p) => ({
          folder_path: p.folder_path,
          name: p.name,
          status: 'waiting',
          phase: null,
          error: null,
          projectId: null,
          warnings: [],
        })),
      });
      for (const [i, p] of projects.entries()) {
        if (state.stopping) {
          patch(i, { status: 'not-started' });
          continue;
        }
        patch(i, { status: 'adding' });
        try {
          const result = await deps.add({
            name: p.name,
            folder_path: p.folder_path,
            host: 'base',
            safe_add: safeAdd,
          });
          if (!result) throw new Error('The launcher backend is not available.');
          patch(i, { status: 'setting-up', projectId: result.project.id });
          await followSetup(i, result.project.id);
        } catch (e) {
          patch(i, { status: 'failed', phase: null, error: message(e) });
        }
      }
      set({ running: false, stopping: false });
      return importTotals(state.rows);
    },

    /** Run the failed setup of one added project again and follow it. */
    async retry(index: number): Promise<void> {
      const row = state.rows[index];
      if (state.running || row?.status !== 'failed' || !row.projectId) return;
      set({ running: true });
      patch(index, { status: 'setting-up', phase: null, error: null, warnings: [] });
      try {
        await deps.retrySetup(row.projectId);
        await followSetup(index, row.projectId);
      } catch (e) {
        patch(index, { status: 'failed', phase: null, error: message(e) });
      }
      set({ running: false, stopping: false });
    },

    /** Finish the current project, start no other. */
    stop() {
      if (state.running && !state.stopping) set({ stopping: true });
    },
  };
}
