<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // v0.2.107 (A-003) — Preferences → Services → "Owed background work".
  // Every decision lives in `$lib/api/owed_work` (vitest-pinned); this is
  // markup over it. Read-only: the queue drains by itself.
  //
  // Under the one-line summary the job in progress shows its two lines
  // (project + step, then what it is doing now; a bar only for the code-graph
  // walk's real file counter) and, with two or more projects, the queue in
  // worker order. While a worker runs the status is re-read every
  // `OWED_WORK_POLL_MS`; with nothing running there is no timer.
  import { onDestroy, onMount } from 'svelte';
  import { invoke } from '$lib/tauri';
  import { pollWhileActive } from '$lib/window-activity';
  import ProgressLines from '$lib/components/ProgressLines.svelte';
  import {
    loadOwedWorkStatus,
    OWED_WORK_POLL_MS,
    queueLine,
    queueRows,
    runningLines,
    shouldPoll,
    type OwedWorkStatus,
  } from '$lib/api/owed_work';

  let st = $state<OwedWorkStatus | null>(null);
  let error = $state<string | null>(null);
  let stopPolling: (() => void) | null = null;

  const job = $derived(st ? runningLines(st) : null);
  const rows = $derived(st ? queueRows(st) : []);

  async function refresh() {
    try {
      st = await loadOwedWorkStatus({ invoke });
      error = null;
    } catch (e) {
      error = String(e);
    }
    syncPolling();
  }

  // The timer exists only while the worker is running jobs.
  function syncPolling() {
    const wanted = shouldPoll(st);
    if (wanted && stopPolling === null) {
      stopPolling = pollWhileActive(refresh, OWED_WORK_POLL_MS);
    } else if (!wanted && stopPolling !== null) {
      stopPolling();
      stopPolling = null;
    }
  }

  onMount(refresh);
  onDestroy(() => stopPolling?.());
</script>

<div class="pr-onboarding-row" data-testid="owed-work-queue">
  <div class="pr-onboarding-text owq-text">
    <strong>Owed background work</strong>
    {#if error}
      <span class="pr-onboarding-hint pr-startup-error">{error}</span>
    {:else if st}
      <span class="pr-onboarding-hint">{queueLine(st)}</span>
      {#if job}
        <div class="owq-job" data-testid="owed-work-running">
          <ProgressLines
            line1={job.line1}
            line2={job.line2}
            done={job.done}
            total={job.total}
            startedAtMs={job.startedAtMs}
          />
        </div>
      {/if}
      {#if rows.length > 0}
        <ol class="owq-rows" data-testid="owed-work-rows">
          {#each rows as r (r.key)}
            <li class:owq-row-running={r.running}>
              <span class="owq-row-pos">{r.running ? 'now' : `${r.position}.`}</span>
              <span class="owq-row-name">{r.label}</span>
              {#if r.tries > 0}<span class="owq-row-tries">tried {r.tries}×</span>{/if}
            </li>
          {/each}
        </ol>
      {/if}
    {:else}
      <span class="pr-onboarding-hint">Reading the queue…</span>
    {/if}
  </div>
  <button type="button" class="owq-btn" data-testid="owed-work-refresh" onclick={() => void refresh()}>Refresh</button>
</div>

<style>
  .owq-text { flex: 1; min-width: 0; }
  .owq-job { margin-top: 6px; }
  .owq-rows {
    list-style: none; margin: 8px 0 0; padding: 0;
    display: flex; flex-direction: column; gap: 2px;
    font-size: 11px; color: #94a3b8;
  }
  .owq-rows li { display: flex; align-items: baseline; gap: 8px; }
  .owq-row-pos { min-width: 28px; color: #64748b; font-variant-numeric: tabular-nums; }
  .owq-row-running .owq-row-pos { color: #00bfa6; font-weight: 600; }
  .owq-row-running .owq-row-name { color: #f1f5f9; }
  .owq-row-tries { color: #64748b; }
  .owq-btn {
    margin-left: 8px;
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1);
    color: inherit; padding: 4px 12px; border-radius: 4px; cursor: pointer;
    font-size: 11px; font-weight: 500;
  }
  .owq-btn:hover { background: rgba(255,255,255,0.09); }
</style>
