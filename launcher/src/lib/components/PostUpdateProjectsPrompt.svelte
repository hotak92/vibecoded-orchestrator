<!--
  SPDX-License-Identifier: AGPL-3.0-or-later
  Copyright (c) 2026 VibeCoded Tools

  "N projects still use the previous VCO files" — shown once after an
  orchestrator update completes, when the bundle census PROVES some projects
  stale. Mounted once in `+layout.svelte`.

  Every rule (when to arm / complete / drop the persisted marker, when to
  show) lives in `$lib/post-update-projects.ts` and is unit-tested there;
  this component only feeds it the updater ticks, the overlay state and the
  census answer. The update itself is the EXISTING Update-all flow
  (`UpdateAllProjectsModal`, limited to the chosen projects) — no second
  update path.

  Works across a restarting update: the marker is written to localStorage on
  the update's rising edge, so the NEXT launcher process finds it on mount
  (`promoteMarkerOnBoot`) and asks the census then.
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import { updater } from '$lib/stores/updater';
  import { ui } from '$lib/stores/ui';
  import { invoke, tauriAvailable } from '$lib/tauri';
  import { undeterminedCensus } from '$lib/bundle-staleness';
  import type { BundleStalenessCensus } from '$lib/types/launcher';
  import { progressTick } from './update-progress-phase';
  import DialogRoot from './DialogRoot.svelte';
  import UpdateAllProjectsModal from './UpdateAllProjectsModal.svelte';
  import { noteExternalUpdateAllFinished } from '$lib/stores/bundle-runs';
  import {
    type MarkerStorage,
    type StaleProjectRow,
    applyMarkerAction,
    clearMarker,
    decidePostUpdatePrompt,
    markerActionForTick,
    promoteMarkerOnBoot,
    readMarker,
    selectedIds,
    toggleSelection,
  } from '$lib/post-update-projects';

  function storage(): MarkerStorage | null {
    try {
      return typeof localStorage === 'undefined' ? null : localStorage;
    } catch {
      return null;
    }
  }

  const upd = $derived($updater);
  const overlayOpen = $derived($ui.showOrchestratorUpdateProgress);

  // Non-reactive edge memory (same pattern as the progress overlay).
  let prevUpdating = false;
  let booted = $state(false);

  // The census answer for the marker armed at `censusFor` (its `at`). An
  // answer for an older marker is discarded, never reused.
  let census = $state<BundleStalenessCensus | null | undefined>(undefined);
  let censusFor = $state<number | null>(null);
  let fetching = false;

  // Prompt state.
  let open = $state(false);
  let rows = $state<StaleProjectRow[]>([]);
  let selected = $state<Set<string>>(new Set());
  let choosing = $state(false);

  // The Update-all run launched from here.
  let updateOpen = $state(false);
  let updateIds = $state<string[]>([]);

  onMount(() => {
    promoteMarkerOnBoot(storage());
    booted = true;
  });

  // Updater ticks → marker actions, then (re)evaluate.
  $effect(() => {
    if (!booted) return;
    const updating = upd.updating;
    const tick = progressTick({
      updating,
      failed: upd.failed,
      handover: !!(upd.nonFf || upd.conflict || upd.untrackedCollision || upd.autostashPop),
      prevUpdating,
    });
    const rising = updating && !prevUpdating;
    prevUpdating = updating;
    applyMarkerAction(storage(), markerActionForTick(tick, rising, upd.op), upd.op, Date.now());
    evaluate(updating, overlayOpen, census, censusFor);
  });

  function evaluate(
    updating: boolean,
    overlay: boolean,
    answer: BundleStalenessCensus | null | undefined,
    answerFor: number | null,
  ) {
    const st = storage();
    const marker = readMarker(st);
    const forThisMarker = marker !== null && answerFor === marker.at ? answer : undefined;
    const decision = decidePostUpdatePrompt({
      marker,
      now: Date.now(),
      updating,
      overlayOpen: overlay,
      census: forThisMarker,
    });
    switch (decision.kind) {
      case 'wait':
        return;
      case 'fetch_census':
        if (marker) void fetchCensus(marker.at);
        return;
      case 'consume':
        clearMarker(st);
        census = undefined;
        censusFor = null;
        return;
      case 'show':
        clearMarker(st);
        census = undefined;
        censusFor = null;
        rows = decision.projects;
        selected = new Set(decision.projects.map((p) => p.id));
        choosing = false;
        open = true;
        return;
    }
  }

  async function fetchCensus(markerAt: number) {
    if (fetching) return;
    fetching = true;
    let answer: BundleStalenessCensus;
    try {
      answer = tauriAvailable()
        ? await invoke<BundleStalenessCensus>('bundle_staleness_census')
        : undeterminedCensus('The launcher backend is not available.');
    } catch (e) {
      // Contracted never to reject: a rejection means the command is absent,
      // which is "could not tell", never "nothing is stale".
      answer = undeterminedCensus(e instanceof Error ? e.message : String(e));
    } finally {
      fetching = false;
    }
    // Assigning re-runs the effect above, which evaluates with the answer.
    censusFor = markerAt;
    census = answer;
  }

  const total = $derived(rows.length);
  const chosen = $derived(selectedIds(rows, selected));
  const primaryLabel = $derived(
    chosen.length === total
      ? `Update all (${total})`
      : `Update ${chosen.length} project${chosen.length === 1 ? '' : 's'}`,
  );

  function toggle(id: string) {
    selected = toggleSelection(rows, selected, id);
  }

  function selectAll() {
    selected = new Set(rows.map((p) => p.id));
  }

  function selectNone() {
    selected = new Set();
  }

  function later() {
    open = false;
  }

  function startUpdate() {
    if (chosen.length === 0) return;
    updateIds = chosen;
    open = false;
    updateOpen = true;
  }
</script>

<DialogRoot bind:open width="600px" ariaLabelledBy="pup-title">
  {#snippet header()}
    <div class="pup-head">
      <img class="pup-mascot" src="/mascot/projects.webp" alt="" aria-hidden="true" />
      <h3 id="pup-title" class="pup-title">
        {total} project{total === 1 ? '' : 's'} still use{total === 1 ? 's' : ''} the previous VCO files
      </h3>
    </div>
  {/snippet}

  {#snippet body()}
    <p class="pup-desc">
      VCO was just updated, but each project keeps its own copy of VCO's files
      (hooks, scripts, agents, skills) until you update it.
    </p>
    <p class="pup-desc">
      Updating rewrites only VCO's own files in each project. Your
      <code>knowledge/</code> notes are never touched, and any VCO file you edited is
      backed up first.
    </p>

    <button
      type="button"
      class="pup-link"
      aria-expanded={choosing}
      aria-controls="pup-list"
      onclick={() => (choosing = !choosing)}
    >
      <span class="pup-caret" class:open={choosing} aria-hidden="true">▸</span>
      Choose projects
    </button>

    {#if choosing}
      <div class="pup-choose" id="pup-list">
        <div class="pup-bulk">
          <span class="pup-count">{chosen.length} of {total} selected</span>
          <button type="button" class="pup-mini" onclick={selectAll} disabled={chosen.length === total}>
            Select all
          </button>
          <button type="button" class="pup-mini" onclick={selectNone} disabled={chosen.length === 0}>
            Select none
          </button>
        </div>
        <ul class="pup-rows">
          {#each rows as p (p.id)}
            <li>
              <label class="pup-row">
                <input type="checkbox" checked={selected.has(p.id)} onchange={() => toggle(p.id)} />
                <span class="pup-name" title={p.name}>{p.name}</span>
                {#if p.changedFiles > 0}
                  <span class="pup-files">{p.changedFiles} file{p.changedFiles === 1 ? '' : 's'} to update</span>
                {/if}
              </label>
            </li>
          {/each}
        </ul>
      </div>
    {/if}
  {/snippet}

  {#snippet footer()}
    <button type="button" class="pup-btn pup-btn-ghost" onclick={later}>Later</button>
    <button
      type="button"
      class="pup-btn pup-btn-primary"
      onclick={startUpdate}
      disabled={chosen.length === 0}
    >
      {primaryLabel}
    </button>
  {/snippet}
</DialogRoot>

<!-- `onFinished` lets a mounted Projects page re-take its census. -->
<UpdateAllProjectsModal
  bind:open={updateOpen}
  projectIds={updateIds}
  autoStart
  onFinished={noteExternalUpdateAllFinished}
/>

<style>
  .pup-head {
    display: flex;
    align-items: center;
    gap: 14px;
  }
  .pup-mascot {
    width: 56px;
    height: 56px;
    border-radius: 50%;
    object-fit: cover;
    flex-shrink: 0;
    background: var(--color-bg3);
    border: 2px solid rgba(108, 123, 255, 0.55);
    box-shadow: 0 0 18px rgba(108, 123, 255, 0.25);
  }
  .pup-title {
    margin: 0;
    font-size: 1.1rem;
    font-weight: 600;
    color: var(--color-text);
    line-height: 1.3;
  }
  .pup-desc {
    margin: 0 0 10px;
    color: var(--color-mid);
    font-size: 0.92rem;
    line-height: 1.5;
  }
  .pup-desc code {
    font-size: 0.85em;
    color: var(--color-text);
    background: var(--color-card);
    padding: 1px 5px;
    border-radius: 4px;
  }
  .pup-link {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    margin-top: 4px;
    padding: 4px 0;
    background: none;
    border: none;
    color: var(--color-teal);
    font-size: 0.9rem;
    cursor: pointer;
  }
  .pup-link:hover {
    color: var(--color-teal-hover);
    text-decoration: underline;
  }
  .pup-link:focus-visible,
  .pup-mini:focus-visible,
  .pup-btn:focus-visible,
  .pup-row input:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 2px;
  }
  .pup-caret {
    display: inline-block;
    transition: transform 0.15s ease;
  }
  .pup-caret.open {
    transform: rotate(90deg);
  }
  .pup-choose {
    margin-top: 8px;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    background: var(--color-card);
    padding: 10px 12px;
  }
  .pup-bulk {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    margin-bottom: 8px;
  }
  .pup-count {
    flex: 1;
    min-width: 120px;
    color: var(--color-mid);
    font-size: 0.85rem;
  }
  .pup-mini {
    background: transparent;
    border: 1px solid var(--color-border);
    color: var(--color-text);
    border-radius: 8px;
    padding: 3px 10px;
    font-size: 0.82rem;
    cursor: pointer;
  }
  .pup-mini:hover:not(:disabled) {
    border-color: rgba(var(--color-teal-rgb), 0.6);
  }
  .pup-mini:disabled {
    opacity: 0.45;
    cursor: default;
  }
  .pup-rows {
    list-style: none;
    margin: 0;
    padding: 0;
    max-height: 260px;
    overflow-y: auto;
  }
  .pup-row {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 6px 4px;
    border-radius: 8px;
    cursor: pointer;
  }
  .pup-row:hover {
    background: rgba(255, 255, 255, 0.04);
  }
  .pup-row input {
    accent-color: var(--color-teal);
    width: 16px;
    height: 16px;
    flex-shrink: 0;
  }
  .pup-name {
    flex: 1;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    color: var(--color-text);
    font-size: 0.9rem;
  }
  .pup-files {
    color: var(--color-mid);
    font-size: 0.8rem;
    white-space: nowrap;
  }
  .pup-btn {
    border-radius: 10px;
    padding: 8px 18px;
    font-size: 0.9rem;
    font-weight: 600;
    cursor: pointer;
    border: 1px solid transparent;
  }
  .pup-btn-ghost {
    background: transparent;
    border-color: var(--color-border);
    color: var(--color-text);
  }
  .pup-btn-ghost:hover {
    border-color: rgba(255, 255, 255, 0.2);
  }
  .pup-btn-primary {
    background: var(--color-teal);
    color: var(--color-bg);
  }
  .pup-btn-primary:hover:not(:disabled) {
    background: var(--color-teal-hover);
  }
  .pup-btn-primary:disabled {
    opacity: 0.45;
    cursor: default;
  }
  @media (max-width: 520px) {
    .pup-files {
      display: none;
    }
  }
</style>
