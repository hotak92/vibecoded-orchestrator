// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Decisions behind the Code Graph page's two scopes ("This project" and
// "All projects"): which registered project a code graph belongs to, which
// projects have none, and what to say about each. Pure, so they are
// unit-tested (`codegraph-scope.test.ts`); the components only render.

import type { CodeGraphBuildView } from '$lib/types/launcher';
import type { ProjectCodegraphBinding, ProjectRef } from '$lib/types/project-state';
import {
  codeGraphMemoryState,
  codeGraphStats,
  codeGraphSummaryFor,
  lastRunText,
  type MemoryStat,
  type MemoryState,
} from '$lib/project-state/memory-status';
import { totalEntities, type CodegraphProjectSummary, type FilterableCodegraph } from './codegraph-view';

/** The registered project a code graph belongs to, or null when none claims
 *  it. The id decides. Only when the backend did not send the field at all
 *  is the name compared: `project_name` can be the class prefix there
 *  ("notes_api" for a project called notes-api). */
export function ownerOf(
  summary: Pick<CodegraphProjectSummary, 'owner_project_id' | 'project_name'>,
  projects: readonly ProjectRef[],
): ProjectRef | null {
  const id = summary.owner_project_id;
  if (id === undefined) {
    const named = projects.find((p) => p.name === summary.project_name);
    return named ? { id: named.id, name: named.name } : null;
  }
  if (id === null) return null;
  return { id, name: projects.find((p) => p.id === id)?.name ?? summary.project_name };
}

/** One row of "All projects": a code graph, or a project without one. */
export interface CodegraphRow extends FilterableCodegraph {
  /** Unique among the rows. */
  key: string;
  /** Null: no registered project claims this code graph. */
  owner: ProjectRef | null;
  /** The code graph; null when the project has none. */
  summary: CodegraphProjectSummary | null;
  counted_at: number | null;
}

/** Every code graph the backend lists plus every registered project that has
 *  none, so a project never goes missing from the page. */
export function mergeCodegraphRows(
  summaries: readonly CodegraphProjectSummary[],
  projects: readonly ProjectRef[],
): CodegraphRow[] {
  const covered = new Set<string>();
  const rows: CodegraphRow[] = summaries.map((s) => {
    const owner = ownerOf(s, projects);
    if (owner) covered.add(owner.id);
    return {
      key: `graph:${s.prefix}`,
      owner,
      summary: s,
      project_name: owner?.name ?? s.project_name,
      prefix: s.prefix,
      module_count: s.module_count,
      class_count: s.class_count,
      function_count: s.function_count,
      api_count: s.api_count,
      interaction_count: s.interaction_count,
      counted_at: s.counted_at,
      access: s.access,
    };
  });
  for (const p of projects) {
    if (covered.has(p.id)) continue;
    rows.push({
      key: `project:${p.id}`,
      owner: { id: p.id, name: p.name },
      summary: null,
      project_name: p.name,
      prefix: '',
      module_count: null,
      class_count: null,
      function_count: null,
      api_count: null,
      interaction_count: null,
      counted_at: null,
      access: null,
    });
  }
  return rows;
}

/** The selected project's own code graph: by owner id, then by the
 *  collections it is bound to, then (field missing) by name. */
export function summaryForProject(
  summaries: readonly CodegraphProjectSummary[],
  project: ProjectRef,
  binding: Pick<ProjectCodegraphBinding, 'collection_prefix'> | null,
): CodegraphProjectSummary | null {
  return (
    summaries.find((s) => s.owner_project_id === project.id) ??
    codeGraphSummaryFor(summaries, binding) ??
    summaries.find((s) => ownerOf(s, [project])?.id === project.id) ??
    null
  );
}

/** The state shown for one project, from its stored build row and from what
 *  is really stored (`undefined` = not known yet, `null` = nothing). The two
 *  can disagree: a walk run from the command line leaves no build row, and
 *  collections can be deleted after a good build. */
export function codegraphState(
  view: CodeGraphBuildView | null | undefined,
  summary: CodegraphProjectSummary | null | undefined,
  enabled: boolean | null = null,
): MemoryState {
  if (enabled === false) {
    return {
      ...codeGraphMemoryState(view, false),
      note: 'The code graph is turned off for this project. Turn it on in the project page, under Knowledge and code graph.',
    };
  }
  if (view === null) {
    if (summary === undefined) return codeGraphMemoryState(undefined, enabled);
    if (summary && totalEntities(summary) !== 0) {
      return {
        value: 'Built',
        tone: 'ok',
        note: 'It was not built from the launcher, so the time of the last build is not known.',
      };
    }
  }
  if (summary === null && (view?.status === 'success' || view?.status === 'partial')) {
    return {
      value: 'Nothing stored',
      tone: 'warn',
      note: 'The last build finished, but no code graph of this project is stored. "Re-build code graph" runs it again.',
    };
  }
  // A run is also skipped when another walk of the project was going on: with
  // a code graph stored, "Nothing to index" would be false.
  if (view?.status === 'skipped' && summary && totalEntities(summary) !== 0) {
    return {
      value: 'Built',
      tone: 'ok',
      note: `The last run was skipped${view.error_message ? `: ${view.error_message}` : '.'}`,
    };
  }
  return codeGraphMemoryState(view, enabled);
}

/** Whether a build is waiting or running. */
export function isBuilding(view: CodeGraphBuildView | null | undefined): boolean {
  return view?.status === 'pending' || view?.status === 'running';
}

/** When the last build finished; the placeholder when that is not known
 *  (also for a code graph the launcher has no build on record for). */
export function lastBuildText(
  view: CodeGraphBuildView | null | undefined,
  summary: CodegraphProjectSummary | null | undefined,
  now: number,
): string {
  if (view === undefined) return '—';
  if (view === null) return summary === null ? 'Never' : '—';
  // A running or waiting build has no end yet: "Never" would deny the
  // builds before it.
  if (!view.finished_at_iso) return '—';
  return lastRunText(view.finished_at_iso, now);
}

/** The row of numbers at the top of "This project". */
export function projectStats(
  state: MemoryState,
  summary: CodegraphProjectSummary | null | undefined,
  view: CodeGraphBuildView | null | undefined,
  now: number,
): MemoryStat[] {
  return codeGraphStats(state, summary ?? null, view, now).map((s) =>
    s.label === 'Last build' ? { ...s, value: lastBuildText(view, summary, now) } : s,
  );
}

/** What the page says where a project has no code graph. */
export function noCodegraphText(
  name: string,
  view: CodeGraphBuildView | null | undefined,
): { title: string; body: string } {
  switch (view?.status) {
    case 'pending':
      return {
        title: `The code graph of ${name} is waiting to be built`,
        body: 'It starts when the work ahead of it is done. You can leave this page, the work goes on.',
      };
    case 'running':
      return {
        title: `Reading the code of ${name}…`,
        body: 'It can take a while. You can leave this page, the work goes on.',
      };
    case 'failed':
      return {
        title: `The code graph of ${name} could not be built`,
        body: 'Press Re-build code graph to try again. Until then Claude cannot search its code by meaning.',
      };
    case 'skipped':
      return {
        title: `${name} has no code graph`,
        body: 'The last build was skipped. Press Re-build code graph to read this project\'s source folder again.',
      };
    default:
      return {
        title: `The code graph of ${name} is not built yet`,
        body: 'Press Re-build code graph to read this project\'s source folder. Until then Claude cannot search its code by meaning.',
      };
  }
}

/** The grants to write when the access dialog is saved: only the projects
 *  whose answer changed, so an untouched grant is never rewritten. */
export function accessChanges(
  before: ReadonlySet<string>,
  after: ReadonlySet<string>,
): Array<{ projectId: string; level: 'read' | 'none' }> {
  return [
    ...[...after].filter((id) => !before.has(id)).map((id) => ({ projectId: id, level: 'read' as const })),
    ...[...before].filter((id) => !after.has(id)).map((id) => ({ projectId: id, level: 'none' as const })),
  ];
}
