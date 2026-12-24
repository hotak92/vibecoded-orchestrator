<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<!-- Copyright (c) 2026 VibeCoded Tools -->
<!--
  The main window's side of "Run in background" (`$lib/activity/minimized-runs`):

  - a chip for every long-running dialog that was put away ("Update all - in
    progress"); a click brings the dialog back with its live state, or with
    its result when the run ended meanwhile;
  - the listener for a click on a row of the tray's activity panel
    (`ACTIVITY_OPEN_EVENT`, sent by `activity_open_item`);
  - the dialog itself when none is mounted any more — the page that hosted
    it was left — in ATTACH mode: it follows the running operation through
    the activity registry and never starts a second one.

  Mounted once, in the root layout's shell (never in a bare route).
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import { listen } from '$lib/tauri';
  import { get } from 'svelte/store';
  import { activity } from '$lib/stores/activity';
  import {
    ACTIVITY_OPEN_EVENT,
    chipLabel,
    closeOrphan,
    minimizedRuns,
    openRun,
    orphanRun,
    reanalyzeProjectId,
  } from '$lib/activity/minimized-runs';
  import { UPDATE_ALL_ACTIVITY_ID } from './update-all-progress';
  import UpdateAllProjectsModal from './UpdateAllProjectsModal.svelte';
  import CodeGraphReanalysisModal from './CodeGraphReanalysisModal.svelte';
  import { noteExternalUpdateAllFinished } from '$lib/stores/bundle-runs';

  onMount(() => {
    let stopped = false;
    let unlisten: (() => void) | null = null;
    void listen<{ id?: string }>(ACTIVITY_OPEN_EVENT, (e) => {
      const id = e.payload?.id;
      if (typeof id === 'string' && id.length > 0) openRun(id);
    })
      .then((stop) => {
        if (stopped) stop();
        else unlisten = stop;
      })
      .catch((err) => console.warn('[vct] activity-open listener failed', err));
    return () => {
      stopped = true;
      unlisten?.();
    };
  });

  // The dialog asked for while none was mounted. The request (`orphanRun`)
  // is cleared as soon as the dialog mounts and registers itself, so what is
  // shown is held HERE, until the user closes it.
  let updateAllOpen = $state(false);
  let reanalysis = $state<{ projectId: string; projectName: string } | null>(null);

  function subjectOf(id: string, fallback: string): string {
    const snap = get(activity);
    const known = [...snap.running, ...snap.queued, ...snap.recent].find((a) => a.id === id);
    return known?.subject || fallback;
  }

  $effect(() => {
    const id = $orphanRun;
    if (!id) return;
    if (id === UPDATE_ALL_ACTIVITY_ID) {
      updateAllOpen = true;
      return;
    }
    const projectId = reanalyzeProjectId(id);
    if (projectId) {
      reanalysis = { projectId, projectName: subjectOf(id, projectId) };
      return;
    }
    // No dialog for this activity: nothing to show.
    closeOrphan(id);
  });
</script>

{#if $minimizedRuns.length > 0}
  <div class="mrh" role="group" aria-label="Running in the background">
    {#each $minimizedRuns as run (run.id)}
      <button
        type="button"
        class="mrh-chip"
        class:done={!run.running}
        data-testid="minimized-run-chip"
        title="Show this dialog again"
        onclick={() => openRun(run.id)}
      >
        {#if run.running}
          <span class="mrh-ring" aria-hidden="true"></span>
        {:else}
          <span class="mrh-ok" aria-hidden="true">✓</span>
        {/if}
        <span>{chipLabel(run)}</span>
        <span class="mrh-show">Show</span>
      </button>
    {/each}
  </div>
{/if}

{#if updateAllOpen}
  <UpdateAllProjectsModal
    bind:open={updateAllOpen}
    attach
    onFinished={noteExternalUpdateAllFinished}
  />
{/if}

{#if reanalysis}
  {#key reanalysis.projectId}
    <CodeGraphReanalysisModal
      projectId={reanalysis.projectId}
      projectName={reanalysis.projectName}
      attach
      onClose={() => (reanalysis = null)}
    />
  {/key}
{/if}

<style>
  .mrh {
    position: fixed;
    right: 16px;
    bottom: 16px;
    z-index: 40;
    display: flex;
    flex-direction: column;
    gap: 6px;
    align-items: flex-end;
  }
  .mrh-chip {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 6px 12px 6px 8px;
    border-radius: 999px;
    border: 1px solid rgba(0, 191, 166, 0.45);
    background: #16161d;
    color: #ddd;
    font-size: 12px;
    cursor: pointer;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.45);
  }
  .mrh-chip:hover { border-color: rgb(0, 191, 166); }
  .mrh-chip.done { border-color: rgba(255, 255, 255, 0.25); }
  .mrh-ring {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    border: 2px solid rgba(0, 191, 166, 0.3);
    border-top-color: rgb(0, 191, 166);
    animation: mrh-spin 0.9s linear infinite;
  }
  .mrh-ok { color: rgb(0, 191, 166); font-weight: 700; }
  .mrh-show { color: #c4b3ff; font-weight: 600; }
  @keyframes mrh-spin { to { transform: rotate(360deg); } }
  @media (prefers-reduced-motion: reduce) {
    .mrh-ring { animation: none; }
  }
</style>
