<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<!-- Copyright (c) 2026 VibeCoded Tools -->
<!--
  The tray's activity panel: a small frameless window that a left click on
  the tray icon opens (`src-tauri/src/activity_panel.rs`). It shows the
  activity registry as it is — Running (two-line progress), Queued (in the
  order the work will start), Recent (finished in the last hour) — and one
  button back to the launcher.

  A BARE route (`$lib/layout/bare-routes`): the root layout renders it
  without the app shell and without the shell's startup work.
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import ProgressLines from '$lib/components/ProgressLines.svelte';
  import { activity, refreshActivity } from '$lib/stores/activity';
  import { activityName, recentLabel, recentNote } from '$lib/activity/activity';
  import { invoke, tauriAvailable } from '$lib/tauri';
  import { reopenableRun } from '$lib/activity/minimized-runs';

  const snap = $derived($activity);
  const idle = $derived(
    snap.running.length === 0 && snap.queued.length === 0 && snap.recent.length === 0,
  );

  async function openLauncher() {
    if (!tauriAvailable()) return;
    try {
      await invoke('activity_open_launcher');
    } catch (e) {
      console.error('activity_open_launcher', e);
    }
  }

  // An operation with a dialog that can be put away ("Run in background"):
  // the launcher comes forward and shows that dialog — live while it runs,
  // on its result once it ended.
  async function openItem(id: string) {
    if (!tauriAvailable()) return;
    try {
      await invoke('activity_open_item', { id });
    } catch (e) {
      console.error('activity_open_item', e);
    }
  }

  function onKeydown(e: KeyboardEvent) {
    if (e.key !== 'Escape' || !tauriAvailable()) return;
    void invoke('activity_panel_hide').catch((err) => console.error('activity_panel_hide', err));
  }

  onMount(() => {
    // The panel window is created once and then only hidden and shown, so
    // "opened again" is a focus event: re-read then, which also drops the
    // Recent items that expired while it was hidden.
    const onFocus = () => void refreshActivity();
    window.addEventListener('focus', onFocus);
    // The window stays hidden until this report: shown earlier it is a
    // blank rectangle (`panel_state.rs`). A lost report only delays the
    // first opening - the launcher shows the panel anyway after a timeout.
    if (tauriAvailable()) {
      void invoke('activity_panel_ready').catch((err) => console.error('activity_panel_ready', err));
    }
    return () => window.removeEventListener('focus', onFocus);
  });
</script>

<svelte:head>
  <title>VibeCoded Tools - Activity</title>
</svelte:head>

<svelte:window onkeydown={onKeydown} />

<div class="act" data-testid="activity-panel">
  <header class="act-head">
    <img src="/logo.png" alt="" />
    VibeCoded Tools
    <span class="sum" data-testid="activity-summary">{snap.counts_label ?? 'Idle'}</span>
  </header>

  <div class="act-body">
    {#if idle}
      <p class="act-empty" data-testid="activity-empty">Nothing is running. Recent work shows up here for an hour.</p>
    {/if}

    {#if snap.running.length > 0}
      <section class="act-sec">
        <h5>Running</h5>
        {#each snap.running as a (a.id)}
          <div class="act-job" data-testid="activity-running">
            <div class="who">
              <span class="who-subject">{a.subject || a.title}</span>
              {#if a.subject && a.title}<span class="who-title">{a.title}</span>{/if}
              {#if reopenableRun(a)}
                <button
                  type="button"
                  class="link who-show"
                  data-testid="activity-show"
                  title="Show this operation's dialog in the launcher"
                  onclick={() => openItem(a.id)}>Show</button>
              {/if}
            </div>
            <ProgressLines
              line1={a.line1}
              line2={a.line2}
              done={a.done}
              total={a.total}
              startedAtMs={a.started_at_ms}
              fallback={a.title || 'Working'}
            />
          </div>
        {/each}
      </section>
    {/if}

    {#if snap.queued.length > 0}
      <section class="act-sec">
        <h5>Queued</h5>
        <ol class="act-q">
          {#each snap.queued as a, i (a.id)}
            <li data-testid="activity-queued">
              <span class="pos">{i + 1}</span>
              <span class="what">{a.title || a.kind}</span>
              <span class="proj">{a.subject}</span>
            </li>
          {/each}
        </ol>
      </section>
    {/if}

    {#if snap.recent.length > 0}
      <section class="act-sec">
        <h5>Recent, last hour</h5>
        <ul class="act-q">
          {#each snap.recent as a (a.id)}
            {@const note = recentNote(a)}
            <li
              data-testid="activity-recent"
              data-status={a.status}
              class:failed={a.status === 'failed'}
              class:warned={a.status === 'warning'}
            >
              {#if a.status === 'failed'}
                <span class="pos ko" aria-label="Failed">✕</span>
              {:else if a.status === 'warning'}
                <span class="pos warn" aria-label="Done with a warning">!</span>
              {:else}
                <span class="pos ok" aria-label="Done">✓</span>
              {/if}
              <span class="what">{activityName(a)}</span>
              <span class="proj">
                {recentLabel(a)}
                {#if reopenableRun(a)}
                  - <button type="button" class="link" data-testid="activity-details" onclick={() => openItem(a.id)}>Details</button>
                {:else if a.status === 'failed'}
                  - <button type="button" class="link" onclick={openLauncher}>Details</button>
                {/if}
              </span>
              {#if note}
                <span class="err" class:warn-note={a.status === 'warning'} title={note}>{note}</span>
              {/if}
            </li>
          {/each}
        </ul>
      </section>
    {/if}
  </div>

  <footer class="act-foot">
    <button type="button" class="act-btn" onclick={openLauncher} data-testid="activity-open-launcher">
      Open Launcher
    </button>
  </footer>
</div>

<style>
  /* The panel IS the window: it fills it edge to edge. */
  :global(html),
  :global(body) {
    margin: 0;
    height: 100%;
    overflow: hidden;
    background: var(--color-bg3);
  }

  .act {
    display: flex;
    flex-direction: column;
    height: 100vh;
    box-sizing: border-box;
    text-align: left;
    color: var(--color-text);
    background: rgba(13, 23, 53, 0.98);
    border: 1px solid rgba(var(--color-teal-rgb), 0.3);
    user-select: none;
  }

  .act-head {
    display: flex;
    align-items: center;
    gap: 9px;
    flex-shrink: 0;
    padding: 11px 14px;
    border-bottom: 1px solid rgba(255, 255, 255, 0.07);
    font-size: 13px;
    font-weight: 700;
  }

  .act-head img {
    width: 20px;
    height: 20px;
  }

  .act-head .sum {
    margin-left: auto;
    font-size: 11px;
    font-weight: 600;
    color: var(--color-mid);
  }

  .act-body {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
  }

  .act-empty {
    margin: 0;
    padding: 28px 18px;
    font-size: 12.5px;
    line-height: 1.5;
    text-align: center;
    color: var(--color-mid);
  }

  .act-sec {
    padding: 10px 14px 4px;
  }

  .act-sec h5 {
    margin: 0 0 6px;
    font-size: 10.5px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 1.2px;
    color: var(--color-teal);
  }

  .act-job {
    padding: 8px 10px;
    margin-bottom: 6px;
    border-radius: 10px;
    background: rgba(255, 255, 255, 0.04);
  }

  .act-job .who {
    display: flex;
    align-items: baseline;
    gap: 8px;
    margin-bottom: 5px;
    font-size: 12.5px;
    font-weight: 600;
  }

  .who-subject {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .who-title {
    margin-left: auto;
    flex-shrink: 0;
    font-size: 11px;
    font-weight: 500;
    color: var(--color-mid);
  }

  .act-q {
    list-style: none;
    margin: 0;
    padding: 0;
  }

  .act-q li {
    display: grid;
    grid-template-columns: 20px minmax(0, 1fr) auto;
    gap: 2px 8px;
    align-items: baseline;
    padding: 5px 2px;
    font-size: 12.5px;
    border-bottom: 1px solid rgba(255, 255, 255, 0.05);
  }

  .act-q li:last-child {
    border-bottom: 0;
  }

  .act-q .pos {
    font-family: ui-monospace, 'Cascadia Code', Consolas, monospace;
    font-size: 11px;
    color: var(--color-muted);
  }

  .act-q .what {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .act-q .proj {
    color: var(--color-mid);
    font-size: 11.5px;
    white-space: nowrap;
  }

  .act-q .ok {
    color: var(--color-teal);
  }

  .act-q .ko {
    color: #ff6b7d;
  }

  /* Done with a warning: amber, never the red of a failure. */
  .act-q .warn {
    font-weight: 700;
    color: #fbbf24;
  }

  .act-q .err.warn-note {
    color: #fcd980;
  }

  /* The error of a failed run (or the warning of a warned one), one line
     under its row. */
  .act-q .err {
    grid-column: 2 / -1;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-size: 11px;
    color: #ff9aa6;
  }

  .link {
    padding: 0;
    border: 0;
    background: none;
    font: inherit;
    font-size: 11.5px;
    color: #a391ff;
    text-decoration: underline;
    cursor: pointer;
  }

  .act-foot {
    display: flex;
    justify-content: flex-end;
    gap: 8px;
    flex-shrink: 0;
    padding: 10px 14px 12px;
    border-top: 1px solid rgba(255, 255, 255, 0.07);
  }

  .act-btn {
    padding: 6px 14px;
    border: 0;
    border-radius: 8px;
    font: inherit;
    font-size: 12px;
    font-weight: 700;
    background: var(--color-teal);
    color: var(--color-bg);
    cursor: pointer;
  }

  .act-btn:hover {
    background: var(--color-teal-hover);
  }

  .act-btn:focus-visible,
  .link:focus-visible {
    outline: 2px solid #a391ff;
    outline-offset: 2px;
  }
</style>
