// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// The two progress lines under a project's "Update bundle" button.
//
// One click starts up to three things, one after the other:
//
//   1. the bundle update itself (`update_project_v2`), which reports its
//      steps to the activity registry under `update_bundle:<project id>`;
//   2. a knowledge / docs sync, when the update changed a node
//      (`kg-sync-progress` events, with real counts);
//   3. a code-graph pass, when one is owed (`code-graph-build-progress`).
//
// 2 and 3 run in the background AFTER the command returned, and take far
// longer than the copy. This module decides which of the three the two
// lines describe, and what they say. Pure: the component only listens and
// renders. A bar is drawn only for a phase that reports a real total.

import type { Activity } from '$lib/activity/activity';
import type { KgSyncView } from '$lib/types/launcher';
import { kgSyncPhaseKind } from '$lib/components/kg-sync-banner-logic';
import { sideDone, type CodeGraphBuildProgress } from '$lib/components/update-all-progress';

/** MUST MATCH `bundle_update_activity_id` in `src-tauri/src/commands/projects_v2.rs`. */
export function bundleUpdateActivityId(projectId: string): string {
  return `update_bundle:${projectId}`;
}

/** What `ProgressLines` is given. */
export interface BundleProgressLines {
  line1: string;
  line2: string | null;
  done: number | null;
  total: number | null;
  startedAtMs: number | null;
}

export interface BundleProgressInputs {
  /** The running `update_bundle:<id>` activity, if any. */
  job: Activity | null | undefined;
  /** This project's latest `kg-sync-progress` payload since the click. */
  kg: KgSyncView | null;
  /** This project's latest `code-graph-build-progress` payload since the click. */
  codeGraph: CodeGraphBuildProgress | null;
}

const count = (n: number) => n.toLocaleString('en-US');

function isoToMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? ms : null;
}

function kgLines(kg: KgSyncView): BundleProgressLines | null {
  if (kg.status !== 'running') return null;
  const startedAtMs = isoToMs(kg.started_at_iso);
  const plain = (line1: string): BundleProgressLines => ({
    line1,
    line2: null,
    done: null,
    total: null,
    startedAtMs,
  });
  const kind = kgSyncPhaseKind(kg.current_phase);
  if (kind === 'scan') return plain('Syncing knowledge: scanning');
  if (kind === 'queued') return plain('Syncing knowledge: waiting for the embed lane');
  if (kind === 'finalize') return plain('Syncing knowledge: finalizing summaries');
  if (kind === 'unknown') return plain(`Syncing knowledge: ${kg.current_phase}`);
  if (kind === 'docs' && kg.docs_total > 0) {
    const done = sideDone(kg.docs_succeeded, kg.docs_skipped);
    return {
      line1: `Syncing docs: ${count(done)} / ${count(kg.docs_total)} files`,
      line2: null,
      done,
      total: kg.docs_total,
      startedAtMs,
    };
  }
  if (kind === 'embed' && kg.kg_total > 0) {
    const done = sideDone(kg.kg_succeeded, kg.kg_skipped);
    return {
      line1: `Syncing knowledge: ${count(done)} / ${count(kg.kg_total)} nodes`,
      line2: null,
      done,
      total: kg.kg_total,
      startedAtMs,
    };
  }
  return plain(kind === 'docs' ? 'Syncing docs' : 'Syncing knowledge');
}

function codeGraphLines(cg: CodeGraphBuildProgress): BundleProgressLines | null {
  if (cg.status !== 'running') return null;
  let line1 = 'Code graph: indexing';
  if (cg.current_phase === 'weaviate-upload') line1 = 'Code graph: uploading';
  else if (cg.files_analyzed > 0) line1 = `Code graph: ${count(cg.files_analyzed)} files analysed`;
  // The event carries no total and no start time: no bar, no elapsed time.
  return { line1, line2: null, done: null, total: null, startedAtMs: null };
}

/**
 * The lines to show under the button, or `null` when nothing started by the
 * click is running. The update itself comes first (it runs first), then the
 * knowledge sync, then the code graph.
 */
export function bundleProgressLines(inputs: BundleProgressInputs): BundleProgressLines | null {
  const { job, kg, codeGraph } = inputs;
  if (job && job.status === 'running') {
    return {
      line1: (job.line1 ?? '').trim() || job.title || 'Update bundle',
      line2: job.line2,
      done: job.done,
      total: job.total,
      startedAtMs: job.started_at_ms,
    };
  }
  return (kg && kgLines(kg)) || (codeGraph && codeGraphLines(codeGraph)) || null;
}
