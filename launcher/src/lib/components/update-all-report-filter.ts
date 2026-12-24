// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// Update-all report filter: which per-project rows the done-phase list shows.
//
// Pure, dependency-free, so the rule is unit-testable in the pure-node vitest
// environment; `UpdateAllProjectsModal.svelte` owns the reactive state.
//
// A run over twenty-odd projects writes a few lines for EVERY project (most
// say "nothing to do"), so the list shows one line per project and a filter;
// the lines of a project open on demand.

import type { UpdateAllProjectEntry } from '$lib/types/launcher';

export type ReportFilter = 'attention' | 'all' | 'warnings' | 'skipped' | 'failed';

/** The chips, in display order. */
export const REPORT_FILTERS: ReadonlyArray<{ id: ReportFilter; label: string }> = [
  { id: 'attention', label: 'Needs attention' },
  { id: 'all', label: 'All' },
  { id: 'warnings', label: 'With warnings' },
  { id: 'skipped', label: 'Skipped' },
  { id: 'failed', label: 'Failed' },
];

/**
 * A row needs the user's attention when it failed, carries a warning, or has
 * a derived collection that needs re-syncing (`staleCount`, the Resolve
 * action). A skip alone does not: the most common one is the orchestrator
 * root whose bundle is already current, which would otherwise flag every run.
 */
export function needsAttention(entry: UpdateAllProjectEntry, staleCount = 0): boolean {
  return entry.status === 'failed' || entry.warnings.length > 0 || staleCount > 0;
}

export function matchesFilter(
  entry: UpdateAllProjectEntry,
  filter: ReportFilter,
  staleCount = 0,
): boolean {
  switch (filter) {
    case 'all':
      return true;
    case 'attention':
      return needsAttention(entry, staleCount);
    case 'warnings':
      return entry.warnings.length > 0;
    case 'skipped':
      return entry.status === 'skipped';
    case 'failed':
      return entry.status === 'failed';
  }
}

export function filterCounts(
  entries: UpdateAllProjectEntry[],
  staleCount: (projectId: string) => number = () => 0,
): Record<ReportFilter, number> {
  const counts: Record<ReportFilter, number> = {
    attention: 0,
    all: 0,
    warnings: 0,
    skipped: 0,
    failed: 0,
  };
  for (const e of entries) {
    for (const { id } of REPORT_FILTERS) {
      if (matchesFilter(e, id, staleCount(e.project_id))) counts[id] += 1;
    }
  }
  return counts;
}

/** The filter a report opens on: the problems when there are any, else all. */
export function defaultFilter(counts: Record<ReportFilter, number>): ReportFilter {
  return counts.attention > 0 ? 'attention' : 'all';
}

/** How many lines a row holds behind its disclosure (error, skip reason, warnings, notices). */
export function detailCount(entry: UpdateAllProjectEntry): number {
  return (
    (entry.error ? 1 : 0) +
    (entry.skip_reason ? 1 : 0) +
    entry.warnings.length +
    (entry.notices?.length ?? 0)
  );
}
