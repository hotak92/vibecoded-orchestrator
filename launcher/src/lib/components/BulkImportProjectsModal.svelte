<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "Add several projects": choose a parent folder, tick the projects found
  // under it, and add them one after the other.
  //
  // The search is Rust (`scan_projects_under_root`; the frontend cannot read
  // folders). Each add goes through `projectSetup.enqueueAdd`, the queue
  // behind "+ Add Project", so requests, warnings and notices are the same.
  // The selection rules and the run live in `$lib/bulk-import`.
  //
  // Closing the dialog (or leaving the page) during a run asks it to stop:
  // the project being added finishes, no other starts.

  import { onDestroy } from 'svelte';
  import { invoke, tauriAvailable } from '$lib/tauri';
  import { pickDirectory } from '$lib/dialog';
  import { toast } from '$lib/stores/toast';
  import { projectSetup } from '$lib/stores/project-setup';
  // Loading this store registers the create call the queue above runs.
  import '$lib/stores/projects';
  import DialogRoot from '$lib/components/DialogRoot.svelte';
  import SafeAddOption from '$lib/components/SafeAddOption.svelte';
  import { setupPhaseLabel } from '$lib/components/project-setup-banner-logic';
  import type { ProjectSetupView } from '$lib/types/launcher';
  import {
    chosenProjects,
    createBulkImport,
    importTotals,
    initialSelection,
    scanNotes,
    selectAll,
    totalsLine,
    type ImportRow,
    type ImportState,
    type ProjectScan,
  } from '$lib/bulk-import';

  let { open = $bindable(false) }: { open?: boolean } = $props();

  const STATUS_POLL_MS = 1000;
  const inApp = tauriAvailable();

  type Phase = 'pick' | 'scanning' | 'review' | 'importing' | 'done';
  let phase = $state<Phase>('pick');
  let root = $state('');
  let scan = $state<ProjectScan | null>(null);
  let scanError = $state<string | null>(null);
  let selected = $state<Set<string>>(new Set());
  let safeAdd = $state(false);
  let progress = $state<ImportState>({ rows: [], running: false, stopping: false });

  const importer = createBulkImport({
    add: (req) => projectSetup.enqueueAdd(req),
    setupStatus: (projectId) =>
      invoke<ProjectSetupView | null>('get_project_setup_status', { projectId }),
    retrySetup: (projectId) => invoke<void>('retry_project_setup', { projectId }),
    pause: () => new Promise((r) => setTimeout(r, STATUS_POLL_MS)),
    onChange: (s) => (progress = s),
  });

  const chosen = $derived(scan ? chosenProjects(scan, selected) : []);
  const notes = $derived(scan ? scanNotes(scan) : []);
  const position = $derived(
    progress.rows.filter((r) => r.status !== 'waiting' && r.status !== 'not-started').length,
  );

  // A fresh start on every open, except while a stopped run is still
  // finishing its project: then the dialog shows that run again.
  let wasOpen = false;
  $effect(() => {
    if (open && !wasOpen && !progress.running) reset();
    wasOpen = open;
  });

  function reset() {
    phase = 'pick';
    root = '';
    scan = null;
    scanError = null;
    selected = new Set();
    safeAdd = false;
  }

  onDestroy(() => importer.stop());

  function onClose() {
    const current = progress.rows.find((r) => r.status === 'adding' || r.status === 'setting-up');
    if (progress.running && !progress.stopping && current) {
      toast.info(`Adding projects stops after “${current.name}”.`);
    }
    importer.stop();
  }

  function close() {
    open = false;
    onClose();
  }

  async function chooseFolder() {
    const picked = await pickDirectory({ title: 'Select the folder that holds your projects' });
    if (!picked) return;
    root = picked;
    scan = null;
    scanError = null;
    phase = 'scanning';
    try {
      const result = await invoke<ProjectScan>('scan_projects_under_root', { root: picked });
      // The dialog was closed (and maybe opened again) while searching.
      if (phase !== 'scanning' || root !== picked) return;
      scan = result;
      selected = initialSelection(result);
    } catch (e) {
      if (phase !== 'scanning' || root !== picked) return;
      scanError = e instanceof Error ? e.message : String(e);
    }
    phase = 'review';
  }

  function toggle(path: string) {
    const next = new Set(selected);
    if (!next.delete(path)) next.add(path);
    selected = next;
  }

  async function addChosen() {
    if (chosen.length === 0) return;
    phase = 'importing';
    const totals = await importer.run(chosen, safeAdd);
    phase = 'done';
    const line = totalsLine(totals);
    if (totals.failed > 0) toast.error(line);
    else toast.success(line);
  }

  function statusLabel(r: ImportRow): string {
    switch (r.status) {
      case 'waiting':
        return 'Waiting';
      case 'adding':
        return 'Adding…';
      case 'setting-up':
        return setupPhaseLabel('running', r.phase);
      case 'added':
        return 'Added';
      case 'failed':
        return r.projectId ? 'Added, setup failed' : 'Not added';
      case 'not-started':
        return 'Not started';
    }
  }

  const ICONS: Record<ImportRow['status'], string> = {
    waiting: '–',
    adding: '…',
    'setting-up': '…',
    added: '✓',
    failed: '✗',
    'not-started': '–',
  };
</script>

<DialogRoot
  bind:open
  {onClose}
  width="680px"
  closeOnBackdrop={phase !== 'importing'}
  ariaLabelledBy="bulk-import-title"
>
  {#snippet header()}
    <h3 class="bi-title" id="bulk-import-title">
      {#if phase === 'review'}Choose the projects to add
      {:else if phase === 'importing'}Adding projects…
      {:else if phase === 'done'}Finished
      {:else}Add several projects{/if}
    </h3>
  {/snippet}

  {#snippet body()}
    {#if phase === 'pick'}
      <p class="bi-text">
        Choose a folder that contains several projects, for example your
        <code>code</code> folder. VCO looks for projects in it, up to three levels down,
        and you tick the ones you want. Nothing is added or changed by the search.
      </p>
      {#if !inApp}
        <p class="bi-hint">Choosing a folder requires the desktop app.</p>
      {/if}
    {:else if phase === 'scanning'}
      <div class="bi-scanning" role="status">
        <div class="bi-spinner" aria-hidden="true"></div>
        <p>Looking for projects in <code>{root}</code>…</p>
      </div>
    {:else if phase === 'review'}
      {#if scanError}
        <div class="bi-error" role="alert"><strong>The search failed.</strong> {scanError}</div>
      {:else if scan}
        <p class="bi-text">
          {scan.projects.length === 0 ? 'No new project found' : `Found ${scan.projects.length}`} in
          <code>{scan.root}</code>
        </p>
        {#each notes as note (note)}<p class="bi-hint">{note}</p>{/each}

        {#if scan.projects.length === 0}
          <p class="bi-hint">
            VCO recognises a project by git, <code>.claude/</code>, <code>CLAUDE.md</code> or a build file such as
            <code>package.json</code>. Use “+ Add Project” to add any other folder.
          </p>
        {:else}
          <div class="bi-selbar">
            <button class="bi-link" onclick={() => (selected = selectAll(scan!))}>Select all</button>
            <button class="bi-link" onclick={() => (selected = new Set())}>Select none</button>
            <span class="bi-selcount" aria-live="polite">{chosen.length} selected</span>
          </div>
          <ul class="bi-rows">
            {#each scan.projects as p (p.folder_path)}
              <li>
                <label class="bi-row" class:bi-row-blocked={p.blocked}>
                  <input
                    type="checkbox"
                    checked={!p.blocked && selected.has(p.folder_path)}
                    disabled={!!p.blocked}
                    onchange={() => toggle(p.folder_path)}
                  />
                  <span class="bi-main">
                    <span class="bi-name">
                      {p.name}
                      {#if p.previously_set_up}<span class="bi-tag">set up before</span>{/if}
                      {#if p.linked_worktree}<span class="bi-tag">git worktree</span>{/if}
                    </span>
                    <span class="bi-path" title={p.folder_path}>{p.folder_path}</span>
                    {#if p.blocked}
                      <span class="bi-blocked">Cannot be added: {p.blocked}</span>
                    {:else if p.signals.length > 0}
                      <span class="bi-signals">{p.signals.join(' · ')}</span>
                    {/if}
                  </span>
                </label>
              </li>
            {/each}
          </ul>
          {#if chosen.some((p) => p.existing_content || p.previously_set_up)}
            <p class="bi-hint bi-gap">
              Some of these folders already hold files VCO works with (listed under each path). Your own files are kept.
            </p>
          {/if}
          <div class="bi-gap"><SafeAddOption bind:checked={safeAdd} id="bulk-safe-add-hint" /></div>
          <p class="bi-hint">
            Projects are added one at a time. Indexing continues in the background afterwards, a few projects at once.
          </p>
        {/if}
      {/if}
    {:else}
      <p class="bi-text" role="status">
        {#if phase === 'done'}
          {totalsLine(importTotals(progress.rows))}
        {:else if progress.stopping}
          Stopping after the current project…
        {:else}
          Project {position} of {progress.rows.length}
        {/if}
      </p>
      <ul class="bi-rows">
        {#each progress.rows as r, i (r.folder_path)}
          <li class="bi-row" data-status={r.status}>
            <span class="bi-icon" aria-hidden="true">{ICONS[r.status]}</span>
            <span class="bi-main">
              <span class="bi-name">{r.name} <span class="bi-status">{statusLabel(r)}</span></span>
              <span class="bi-path" title={r.folder_path}>{r.folder_path}</span>
              {#if r.error}<span class="bi-blocked">{r.error}</span>{/if}
              {#if phase === 'done' && r.status === 'failed' && r.projectId}
                <span>
                  <button class="bi-link" onclick={() => importer.retry(i)} disabled={progress.running}>
                    Retry setup
                  </button>
                </span>
              {/if}
              {#if r.warnings.length > 0}
                <details class="bi-warnings">
                  <summary>{r.warnings.length} note{r.warnings.length === 1 ? '' : 's'} from the setup</summary>
                  <ul>
                    {#each r.warnings as w, n (n)}<li>{w}</li>{/each}
                  </ul>
                </details>
              {/if}
            </span>
          </li>
        {/each}
      </ul>
    {/if}
  {/snippet}

  {#snippet footer()}
    <div class="bi-footer">
      {#if phase === 'importing'}
        <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={() => importer.stop()} disabled={progress.stopping}>
          {progress.stopping ? 'Stopping…' : 'Stop after this project'}
        </button>
      {:else if phase === 'done'}
        <button class="btn-3d btn-3d-primary btn-3d-sm" onclick={close}>Close</button>
      {:else}
        <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={close}>Cancel</button>
        {#if phase === 'review' && scan && scan.projects.length > 0}
          <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={chooseFolder}>Another folder…</button>
          <button class="btn-3d btn-3d-primary btn-3d-sm" onclick={addChosen} disabled={chosen.length === 0}>
            Add {chosen.length} project{chosen.length === 1 ? '' : 's'}
          </button>
        {:else}
          <button
            class="btn-3d btn-3d-primary btn-3d-sm"
            onclick={chooseFolder}
            disabled={!inApp || phase === 'scanning'}
          >
            {phase === 'review' ? 'Another folder…' : 'Choose folder…'}
          </button>
        {/if}
      {/if}
    </div>
  {/snippet}
</DialogRoot>

<style>
  .bi-title {
    margin: 0;
    font-size: 16px;
    font-weight: 700;
  }
  .bi-text {
    margin: 0 0 10px;
    font-size: 13px;
    color: var(--color-text);
    overflow-wrap: anywhere;
  }
  .bi-hint {
    margin: 0 0 6px;
    font-size: 12px;
    color: var(--color-mid);
  }
  .bi-gap {
    margin-top: 12px;
  }
  code {
    font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
    font-size: 0.92em;
  }
  .bi-scanning {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 12px;
    padding: 24px 16px;
    text-align: center;
    font-size: 13px;
    overflow-wrap: anywhere;
  }
  .bi-scanning p {
    margin: 0;
  }
  .bi-spinner {
    width: 28px;
    height: 28px;
    border: 3px solid rgba(0, 191, 166, 0.2);
    border-top-color: var(--color-teal);
    border-radius: 50%;
    animation: bi-spin 0.8s linear infinite;
  }
  @keyframes bi-spin {
    to {
      transform: rotate(360deg);
    }
  }
  .bi-error {
    padding: 12px;
    border: 1px solid rgba(255, 79, 160, 0.3);
    border-radius: 8px;
    background: rgba(255, 79, 160, 0.1);
    font-size: 12px;
    overflow-wrap: anywhere;
  }
  .bi-selbar {
    display: flex;
    align-items: center;
    gap: 14px;
    margin: 10px 0 8px;
  }
  .bi-link {
    padding: 0;
    border: none;
    background: none;
    color: var(--color-teal);
    font: inherit;
    font-size: 12px;
    text-decoration: underline;
    cursor: pointer;
  }
  .bi-link:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
  .bi-selcount {
    margin-left: auto;
    font-size: 12px;
    color: var(--color-mid);
  }
  .bi-rows {
    list-style: none;
    margin: 0;
    padding: 0;
    max-height: 340px;
    overflow-y: auto;
    border: 1px solid var(--color-border);
    border-radius: 10px;
  }
  .bi-rows > li + li {
    border-top: 1px solid var(--color-border);
  }
  .bi-row {
    display: flex;
    align-items: flex-start;
    gap: 10px;
    padding: 8px 12px;
    font-size: 13px;
  }
  label.bi-row {
    cursor: pointer;
  }
  label.bi-row:hover {
    background: var(--color-card);
  }
  label.bi-row-blocked {
    cursor: not-allowed;
  }
  .bi-row input {
    margin-top: 4px;
    accent-color: var(--color-teal);
  }
  .bi-main {
    display: flex;
    flex-direction: column;
    flex: 1 1 auto;
    min-width: 0;
  }
  .bi-name {
    font-weight: 600;
    overflow-wrap: anywhere;
  }
  .bi-row-blocked .bi-name {
    color: var(--color-mid);
  }
  .bi-path {
    font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
    font-size: 11px;
    color: var(--color-mid);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .bi-signals {
    font-size: 11px;
    color: var(--color-mid);
  }
  .bi-blocked {
    font-size: 11px;
    color: var(--color-pink-hover);
    overflow-wrap: anywhere;
  }
  .bi-tag {
    margin-left: 6px;
    padding: 1px 7px;
    border-radius: 999px;
    background: rgba(123, 95, 255, 0.2);
    color: var(--color-text);
    font-size: 10px;
    font-weight: 600;
  }
  .bi-status {
    margin-left: 6px;
    font-size: 11px;
    font-weight: 400;
    color: var(--color-mid);
  }
  .bi-icon {
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    width: 20px;
    height: 20px;
    border-radius: 50%;
    background: var(--color-border);
    color: var(--color-mid);
    font-size: 11px;
    font-weight: 700;
  }
  [data-status='added'] .bi-icon {
    background: rgba(0, 191, 166, 0.15);
    color: var(--color-teal);
  }
  [data-status='failed'] .bi-icon {
    background: rgba(255, 79, 160, 0.15);
    color: var(--color-pink);
  }
  [data-status='adding'] .bi-icon,
  [data-status='setting-up'] .bi-icon {
    background: rgba(123, 95, 255, 0.2);
    color: var(--color-purple-hover);
  }
  .bi-warnings {
    font-size: 11px;
    color: var(--color-mid);
  }
  .bi-warnings summary {
    cursor: pointer;
  }
  .bi-warnings ul {
    margin: 4px 0 0;
    padding-left: 16px;
    overflow-wrap: anywhere;
  }
  .bi-footer {
    display: flex;
    justify-content: flex-end;
    gap: 10px;
  }
</style>
