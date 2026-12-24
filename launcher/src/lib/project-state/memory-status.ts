// SPDX-License-Identifier: AGPL-3.0-or-later
//
// What the project page's "Knowledge and code graph" section tells every
// user about the project's memory: is the knowledge graph synced, is the
// code graph built, how much is in each, when was the last run.
//
// Pure, so the wording and the tones are unit-tested without mounting the
// component (`ProjectMemoryStatus.svelte` only loads the data and renders
// these answers). Everything is read from data the launcher already has:
// the stored sync / build rows, the collection counts, the bindings.

import type { CodegraphProjectSummary } from '$lib/codegraph/codegraph-view';
import { ageText, formatCount, sumCounts } from '$lib/kg/count-display';
import type { CodeGraphBuildView, KgSyncView } from '$lib/types/launcher';
import type {
  KgCollectionAccess,
  ProjectCodegraphBinding,
  ProjectKgBinding,
} from '$lib/types/project-state';

/** The tones `StatRow` draws. */
export type MemoryTone = 'ok' | 'warn' | 'error' | 'muted' | null;

export interface MemoryState {
  /** One or two words: "Synced", "Last sync failed". */
  value: string;
  tone: MemoryTone;
  /** A sentence under the numbers, when there is something to explain. */
  note: string | null;
}

function firstLine(text: string | null | undefined): string | null {
  const line = (text ?? '').split('\n').map((l) => l.trim()).find((l) => l !== '');
  return line ?? null;
}

/** Shown while a status is not known: not read yet, or the read failed
 *  (the component says so). Never worded as "nothing was ever run". */
const UNKNOWN: MemoryState = { value: '—', tone: 'muted', note: null };

/** The knowledge graph's state, from the project's stored sync row (null =
 *  no sync was ever recorded, undefined = not known). */
export function kgMemoryState(view: KgSyncView | null | undefined): MemoryState {
  if (view === undefined) return UNKNOWN;
  if (!view) {
    return {
      value: 'Not synced yet',
      tone: 'muted',
      note: 'No sync of this project\'s knowledge/ and docs/ folders is on record. "Re-sync KG" runs one.',
    };
  }
  switch (view.status) {
    case 'pending':
      return { value: 'Queued', tone: null, note: 'The sync starts when the work ahead of it is done.' };
    case 'running':
      return { value: 'Syncing', tone: null, note: 'Progress is shown at the top of this page.' };
    case 'success': {
      const failed = view.kg_failed + view.docs_failed;
      if (failed > 0) {
        return {
          value: 'Synced with errors',
          tone: 'warn',
          note: `${failed} ${failed === 1 ? 'file was' : 'files were'} not synced in the last run. "Re-sync KG" tries them again.`,
        };
      }
      return { value: 'Synced', tone: 'ok', note: null };
    }
    case 'skipped':
      return {
        value: 'Nothing to sync',
        tone: 'muted',
        note: 'The last run found no notes in knowledge/ or docs/.',
      };
    case 'failed':
      return {
        value: 'Last sync failed',
        tone: 'error',
        note: firstLine(view.error_message) ?? 'The last sync did not finish. "Re-sync KG" runs it again.',
      };
  }
}

/** The code graph's state, from the stored build row (null = no build was
 *  ever recorded, undefined = not known) and the binding's on/off switch
 *  (`enabled` null = no binding, so "off" is not claimed). */
export function codeGraphMemoryState(
  view: CodeGraphBuildView | null | undefined,
  enabled: boolean | null,
): MemoryState {
  if (enabled === false) {
    return {
      value: 'Off',
      tone: 'muted',
      note: 'The code graph is turned off for this project ("Enabled" under Code graph settings, with Advanced settings on).',
    };
  }
  if (view === undefined) return UNKNOWN;
  if (!view) {
    return {
      value: 'Not built yet',
      tone: 'muted',
      note: 'No build of this project\'s code graph is on record. "Re-build code graph" runs one.',
    };
  }
  switch (view.status) {
    case 'pending':
      return { value: 'Queued', tone: null, note: 'The build starts when the work ahead of it is done.' };
    case 'running':
      return { value: 'Building', tone: null, note: 'Progress is shown at the top of this page.' };
    case 'success':
      return { value: 'Built', tone: 'ok', note: null };
    case 'partial':
      return {
        value: 'Built, cleanup incomplete',
        tone: 'warn',
        note: 'The code was indexed; removing entries of deleted code did not finish. "Re-build code graph" repeats it.',
      };
    case 'skipped':
      return { value: 'Nothing to index', tone: 'muted', note: 'The last run found no source files it can read.' };
    case 'failed':
      return {
        value: 'Last build failed',
        tone: 'error',
        note: firstLine(view.error_message) ?? 'The last build did not finish. "Re-build code graph" runs it again.',
      };
  }
}

/** When a run last finished, in words; "Never" without one. */
export function lastRunText(finishedAtIso: string | null | undefined, now: number = Date.now()): string {
  if (!finishedAtIso) return 'Never';
  const at = Date.parse(finishedAtIso);
  return Number.isNaN(at) ? '—' : ageText(at, now);
}

/** The collection the project's own notes are stored in. */
export function primaryKgCollection(bindings: readonly ProjectKgBinding[]): string | null {
  return bindings.find((b) => b.role === 'primary')?.collection_name ?? null;
}

/** Notes stored in `collection`; null when it is unknown or never counted. */
export function kgNodeCount(collections: readonly KgCollectionAccess[], collection: string | null): number | null {
  if (!collection) return null;
  return collections.find((c) => c.name === collection)?.node_count ?? null;
}

function barePrefix(prefix: string): string {
  // Weaviate capitalises class names, so the two sides can differ in case.
  return prefix.replace(/_+$/, '').toLowerCase();
}

/** The code-graph summary of the project's own collections. */
export function codeGraphSummaryFor(
  summaries: readonly CodegraphProjectSummary[],
  binding: Pick<ProjectCodegraphBinding, 'collection_prefix'> | null,
): CodegraphProjectSummary | null {
  if (!binding || barePrefix(binding.collection_prefix) === '') return null;
  const wanted = barePrefix(binding.collection_prefix);
  return summaries.find((s) => barePrefix(s.prefix) === wanted) ?? null;
}

export interface MemoryStat {
  value: string;
  label: string;
  tone?: MemoryTone;
}

/** The knowledge graph's row of numbers. */
export function kgStats(
  state: MemoryState,
  nodeCount: number | null,
  view: KgSyncView | null | undefined,
  now: number = Date.now(),
): MemoryStat[] {
  return [
    { value: state.value, label: 'Knowledge graph', tone: state.tone },
    { value: formatCount(nodeCount), label: 'Notes stored' },
    { value: lastRunText(view?.finished_at_iso, now), label: 'Last sync' },
  ];
}

/** The code graph's row of numbers. */
export function codeGraphStats(
  state: MemoryState,
  summary: CodegraphProjectSummary | null,
  view: CodeGraphBuildView | null | undefined,
  now: number = Date.now(),
): MemoryStat[] {
  return [
    { value: state.value, label: 'Code graph', tone: state.tone },
    { value: formatCount(summary?.module_count), label: 'Files indexed' },
    {
      value: formatCount(summary ? sumCounts([summary.function_count, summary.class_count]) : null),
      label: 'Functions and classes',
    },
    { value: lastRunText(view?.finished_at_iso, now), label: 'Last build' },
  ];
}

/** Whether a sync / build status is final (the stored row is then read
 *  again, for its timestamps and the new counts). */
export function isTerminalStatus(status: string): boolean {
  return status !== 'pending' && status !== 'running';
}
