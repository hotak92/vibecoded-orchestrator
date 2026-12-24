<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "This project" on the Code Graph page: is the code graph built, when,
  // how much is in it, who can read it, and the actions of the project page.
  // The page owns the data and the actions; this component reads only what
  // no other view needs (the binding and the grants). A running build and
  // its end are drawn by the project page's own banner.
  import { untrack } from 'svelte';
  import StatRow from '$lib/layout/StatRow.svelte';
  import CodeGraphBuildBanner from '$lib/components/CodeGraphBuildBanner.svelte';
  import { invoke } from '$lib/tauri';
  import { now } from '$lib/activity/clock';
  import { formatCount, formatCountAge } from '$lib/kg/count-display';
  import type { CodeGraphBuildView } from '$lib/types/launcher';
  import type {
    CodegraphAccessMatrix,
    ProjectCodegraphBinding,
    ProjectRef,
    ProjectStateSnapshot,
  } from '$lib/types/project-state';
  import CodegraphCounts from './CodegraphCounts.svelte';
  import { totalEntities, type CodegraphProjectSummary } from './codegraph-view';
  import {
    codegraphState,
    isBuilding,
    noCodegraphText,
    projectStats,
    summaryForProject,
  } from './codegraph-scope';

  interface Props {
    project: ProjectRef;
    /** Null while the list was not read (yet). */
    summaries: readonly CodegraphProjectSummary[] | null;
    /** undefined = not known, null = no build on record. */
    build: CodeGraphBuildView | null | undefined;
    /** The page is starting a build of this project right now. */
    starting: boolean;
    /** Changes when grants were written or "Refresh" was pressed. */
    revision: number;
    onBuild: () => void;
    /** `identity`: the name the analyzer reports its progress under. */
    onReanalyze: (identity: string) => void;
    onAssign: () => void;
  }

  let { project, summaries, build, starting, revision, onBuild, onReanalyze, onAssign }: Props = $props();

  // undefined = not known (not read yet, or the read failed).
  let binding = $state<ProjectCodegraphBinding | null | undefined>(undefined);
  let bindingError = $state<string | null>(null);
  let readers = $state<ProjectRef[] | undefined>(undefined);
  let readersError = $state<string | null>(null);
  let shownId = '';
  let seq = 0;

  const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

  async function load(id: string) {
    const mine = ++seq;
    if (id !== shownId) {
      // Another project: never the previous one's answers.
      shownId = id;
      binding = undefined;
      bindingError = null;
      readers = undefined;
      readersError = null;
    }
    const [snap, matrix] = await Promise.allSettled([
      invoke<ProjectStateSnapshot>('get_project_state_snapshot', { projectId: id }),
      invoke<CodegraphAccessMatrix>('codegraph_list_access', { projectId: id }),
    ]);
    if (mine !== seq) return;
    if (snap.status === 'fulfilled') {
      binding = snap.value.codegraph_binding;
      bindingError = null;
    } else {
      bindingError = message(snap.reason);
    }
    if (matrix.status === 'fulfilled') {
      readers = matrix.value.readable_by;
      readersError = null;
    } else {
      readers = undefined;
      readersError = message(matrix.reason);
    }
  }

  $effect(() => {
    void revision;
    const id = project.id;
    untrack(() => void load(id));
  });

  const summary = $derived(summaries ? summaryForProject(summaries, project, binding ?? null) : undefined);
  const enabled = $derived(binding ? binding.enabled : null);
  const status = $derived(codegraphState(build, summary, enabled));
  const stats = $derived(projectStats(status, summary, build, $now));
  const building = $derived(isBuilding(build));
  const empty = $derived(noCodegraphText(project.name, build));
  /** The empty state already tells it (never built, waiting, running). */
  const emptySaysIt = $derived(summary === null && enabled !== false && (!build || building));
  const buildLabel = $derived(starting ? 'Starting…' : building ? 'Building…' : 'Re-build code graph');
</script>

{#key project.id}
  <CodeGraphBuildBanner projectId={project.id} projectName={project.name} />
{/key}

<StatRow {stats} />
{#if status.note && !emptySaysIt}<p class="note" class:err={status.tone === 'error'}>{status.note}</p>{/if}
{#if bindingError}
  <p class="note err" role="alert">The code graph settings of this project could not be read: {bindingError}</p>
{/if}

{#if summary}
  <section class="box" data-testid="cg-found">
    <h2>What was found in the code of {project.name}</h2>
    <CodegraphCounts counts={summary} />
    <p class="small">
      {formatCount(totalEntities(summary))} in total{summary.counted_at
        ? ` · ${formatCountAge(summary.counted_at, $now)}`
        : ''} · stored as <code>{summary.prefix}_*</code>
    </p>
    <div class="actions">
      <button type="button" class="btn" data-testid="cg-build" disabled={starting || building} onclick={onBuild}>
        {buildLabel}
      </button>
      <button
        type="button"
        class="btn"
        data-testid="cg-reanalyze"
        disabled={enabled === false}
        title={enabled === false
          ? 'The code graph is turned off for this project'
          : 'Force a full re-analysis: walks every supported language and prunes orphan rows.'}
        onclick={() => onReanalyze(binding?.collection_prefix || summary.prefix)}
      >Re-analyze code graph</button>
    </div>
  </section>
{:else if summary === null}
  <section class="box empty" data-testid="cg-empty">
    <h2>{empty.title}</h2>
    <p>{empty.body}</p>
    <button type="button" class="btn go" data-testid="cg-build" disabled={starting || building} onclick={onBuild}>
      {buildLabel}
    </button>
  </section>
{/if}

<section class="box" data-testid="cg-readers">
  <h2>Who can read it</h2>
  {#if readersError}
    <p class="note err" role="alert">The access of other projects could not be read: {readersError}</p>
  {:else if readers === undefined}
    <p class="small">Loading…</p>
  {:else if readers.length === 0}
    <p class="small">Only {project.name}. No other project can search in this code graph.</p>
  {:else}
    <p class="small">{project.name}, and these projects:</p>
    <ul>
      {#each readers as r (r.id)}<li>{r.name}</li>{/each}
    </ul>
  {/if}
  <div class="actions">
    <button type="button" class="btn" data-testid="cg-assign" onclick={onAssign}>Assign access…</button>
  </div>
</section>

<style>
  .box {
    margin-bottom: 14px; padding: 16px;
    border: 1px solid var(--color-border); border-radius: 12px; background: rgba(255, 255, 255, 0.03);
  }
  h2 { margin: 0 0 10px; font-size: 14px; font-weight: 700; overflow-wrap: anywhere; }
  .empty { padding: 32px 20px; text-align: center; }
  .empty h2 { font-size: 17px; }
  .empty p { max-width: 520px; margin: 0 auto 18px; font-size: 13.5px; line-height: 1.5; color: var(--color-mid); overflow-wrap: anywhere; }
  .small { margin: 10px 0 0; font-size: 12.5px; line-height: 1.5; color: var(--color-mid); overflow-wrap: anywhere; }
  code { font-family: ui-monospace, monospace; font-size: 11.5px; }
  .note { margin: 0 0 14px; font-size: 12.5px; line-height: 1.5; color: var(--color-mid); overflow-wrap: anywhere; }
  .note.err { color: #ff9aa6; }
  ul { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0 0; padding: 0; list-style: none; }
  li { max-width: 100%; padding: 3px 10px; border-radius: 10px; border: 1px solid var(--color-border); font-size: 12.5px; overflow-wrap: anywhere; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
  .btn {
    padding: 8px 16px; border-radius: 8px; border: 1px solid rgba(255, 255, 255, 0.16);
    background: rgba(255, 255, 255, 0.06); color: inherit; font: inherit; font-size: 13px; cursor: pointer;
  }
  .btn:hover:not(:disabled) { background: rgba(255, 255, 255, 0.12); }
  .btn.go { background: var(--color-teal); border-color: var(--color-teal); color: #001a17; font-weight: 600; }
  .btn.go:hover:not(:disabled) { background: var(--color-teal-hover); }
  .btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn:focus-visible { outline: 2px solid var(--color-teal); outline-offset: 2px; }
</style>
