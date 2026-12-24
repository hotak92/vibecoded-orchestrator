<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // The part of the project's "Knowledge and code graph" section every user
  // sees: is the project's memory working, how much is in it, and the two
  // actions that refresh it. The technical controls (bindings, embedding
  // model, duplicate scan, re-analysis, retrieval floors) stay in
  // `KgCodegraphTab.svelte`, behind Advanced settings.
  //
  // Wording and tones are the pure rules in `memory-status.ts`; this
  // component loads the stored sync / build rows and the counts, and follows
  // the two progress events. The running progress itself is drawn once, by
  // the banners at the top of the project page.
  import { onDestroy, onMount } from 'svelte';
  import StatRow from '$lib/layout/StatRow.svelte';
  import { invoke, listen, safeInvoke } from '$lib/tauri';
  import type { CodegraphProjectSummary } from '$lib/codegraph/codegraph-view';
  import type { CodeGraphBuildView, KgSyncView } from '$lib/types/launcher';
  import type {
    KgCollectionAccess,
    ProjectCodegraphBinding,
    ProjectKgBinding,
  } from '$lib/types/project-state';
  import {
    codeGraphMemoryState,
    codeGraphStats,
    codeGraphSummaryFor,
    isTerminalStatus,
    kgMemoryState,
    kgNodeCount,
    kgStats,
    primaryKgCollection,
  } from './memory-status';

  interface Props {
    projectId: string;
    kgBindings: readonly ProjectKgBinding[];
    codegraphBinding: ProjectCodegraphBinding | null;
    /** The project page's "Re-sync KG" / "Re-build code graph" actions (one
     *  home: the page owns them and their toasts). Without them the
     *  buttons are not drawn. */
    onResyncKg?: () => void | Promise<void>;
    onRebuildCodeGraph?: () => void | Promise<void>;
    /** The page is starting that action right now. */
    resyncingKg?: boolean;
    rebuildingCodeGraph?: boolean;
  }

  let {
    projectId,
    kgBindings,
    codegraphBinding,
    onResyncKg,
    onRebuildCodeGraph,
    resyncingKg = false,
    rebuildingCodeGraph = false,
  }: Props = $props();

  // undefined = not known (not read yet, or the read failed): never shown
  // as "nothing was ever run", which is what null means.
  let kgView = $state<KgSyncView | null | undefined>(undefined);
  let cgView = $state<CodeGraphBuildView | null | undefined>(undefined);
  let readError = $state<string | null>(null);
  let collections = $state<KgCollectionAccess[]>([]);
  let summaries = $state<CodegraphProjectSummary[]>([]);
  let now = $state(Date.now());
  // A reply that arrives after the page moved to another project is dropped.
  let loadSeq = 0;

  async function loadViews(id: string, seq: number) {
    try {
      const [kg, cg] = await Promise.all([
        invoke<KgSyncView | null>('get_kg_sync_status', { projectId: id }),
        invoke<CodeGraphBuildView | null>('get_code_graph_build_status', { projectId: id }),
      ]);
      if (seq !== loadSeq) return;
      kgView = kg ?? null;
      cgView = cg ?? null;
      readError = null;
    } catch (e) {
      if (seq !== loadSeq) return;
      readError = e instanceof Error ? e.message : String(e);
    }
    now = Date.now();
  }

  async function loadCounts(id: string, seq: number) {
    const [cols, sums] = await Promise.all([
      safeInvoke<KgCollectionAccess[]>('kg_list_collections', { projectId: id }),
      safeInvoke<CodegraphProjectSummary[]>('codegraph_list_projects', {
        projectId: id,
        includeUntrackedProjects: false,
      }),
    ]);
    if (seq !== loadSeq) return;
    collections = cols ?? [];
    summaries = sums ?? [];
  }

  /** Reads everything again; what is on screen stays until the answer. */
  function refresh(id: string) {
    const seq = ++loadSeq;
    void loadViews(id, seq);
    void loadCounts(id, seq);
  }

  // Another project: its numbers, never the previous project's.
  $effect(() => {
    if (!projectId) return;
    kgView = undefined;
    cgView = undefined;
    readError = null;
    collections = [];
    summaries = [];
    refresh(projectId);
  });

  let unlisten: Array<() => void> = [];
  let destroyed = false;
  onMount(async () => {
    const kg = await listen<KgSyncView>('kg-sync-progress', (e) => {
      if (e.payload.project_id !== projectId) return;
      kgView = { ...(kgView ?? e.payload), status: e.payload.status };
      if (isTerminalStatus(e.payload.status)) refresh(projectId);
    });
    const cg = await listen<CodeGraphBuildView>('code-graph-build-progress', (e) => {
      if (e.payload.project_id !== projectId) return;
      cgView = { ...(cgView ?? e.payload), status: e.payload.status };
      if (isTerminalStatus(e.payload.status)) refresh(projectId);
    });
    unlisten = [kg, cg];
    if (destroyed) for (const stop of unlisten) stop();
  });
  onDestroy(() => {
    destroyed = true;
    for (const stop of unlisten) stop();
  });

  const kgState = $derived(kgMemoryState(kgView));
  const cgState = $derived(codeGraphMemoryState(cgView, codegraphBinding ? codegraphBinding.enabled : null));
  const kgRow = $derived(
    kgStats(kgState, kgNodeCount(collections, primaryKgCollection(kgBindings)), kgView, now),
  );
  const cgRow = $derived(
    codeGraphStats(cgState, codeGraphSummaryFor(summaries, codegraphBinding), cgView, now),
  );
</script>

{#if readError}
  <p class="pm-note err" role="alert" data-testid="memory-read-error">
    The launcher could not read this project's sync and build status: {readError}
  </p>
{/if}

<div class="pm-section" data-testid="memory-kg">
  <h4>Knowledge graph</h4>
  <p class="pm-what">
    The project's notes (the <code>knowledge/</code> and <code>docs/</code> folders), stored so Claude can
    search them by meaning.
  </p>
  <StatRow stats={kgRow} />
  {#if kgState.note}<p class="pm-note" class:err={kgState.tone === 'error'}>{kgState.note}</p>{/if}
  {#if onResyncKg}
    <button
      type="button"
      class="pm-btn"
      data-testid="memory-resync-kg"
      disabled={resyncingKg}
      title="Read this project's knowledge/ and docs/ folders again and store what changed"
      onclick={() => void onResyncKg()}
    >{resyncingKg ? 'Starting…' : 'Re-sync KG'}</button>
  {/if}
</div>

<div class="pm-section" data-testid="memory-code-graph">
  <h4>Code graph</h4>
  <p class="pm-what">
    An index of the project's source code (files, classes, functions and who calls what), so Claude can
    find code by what it does.
  </p>
  <StatRow stats={cgRow} />
  {#if cgState.note}<p class="pm-note" class:err={cgState.tone === 'error'}>{cgState.note}</p>{/if}
  {#if onRebuildCodeGraph}
    <button
      type="button"
      class="pm-btn"
      data-testid="memory-rebuild-code-graph"
      disabled={rebuildingCodeGraph}
      title="Read this project's source folder again and update the index"
      onclick={() => void onRebuildCodeGraph()}
    >{rebuildingCodeGraph ? 'Starting…' : 'Re-build code graph'}</button>
  {/if}
</div>

<style>
  /* Same card as the tab's other sections (`.ps-section`). */
  .pm-section { margin-bottom: 20px; padding: 12px; background: rgba(255,255,255,0.03); border-radius: 6px; }
  .pm-section h4 { font-size: 13px; margin: 0 0 6px; color: #c4b3ff; }
  .pm-what { margin: 0 0 12px; font-size: 12px; line-height: 1.5; color: var(--color-mid); }
  .pm-what code { background: rgba(255,255,255,0.05); padding: 1px 5px; border-radius: 3px; font-family: ui-monospace, monospace; }
  .pm-note { margin: 0 0 12px; font-size: 12px; line-height: 1.5; color: var(--color-mid); overflow-wrap: anywhere; }
  .pm-note.err { color: #ff9aa6; }
  .pm-btn {
    background: rgba(255,255,255,0.06);
    border: 1px solid rgba(255,255,255,0.14);
    color: inherit;
    padding: 6px 14px;
    border-radius: 4px;
    cursor: pointer;
    font-size: 13px;
  }
  .pm-btn:hover:not(:disabled) { background: rgba(255,255,255,0.10); }
  .pm-btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .pm-btn:focus-visible { outline: 2px solid #a391ff; outline-offset: 2px; }
</style>
