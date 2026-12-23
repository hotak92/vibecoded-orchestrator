<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "All projects" on the Knowledge Graph page (approved GUI mockup,
  // 2026-12-23): one row per registered project, the never-synced ones
  // included, then the shared notes, then the collections no project owns.
  // The rows are the rules in `kg-scope.ts`.
  import { projectColor } from '$lib/project-color';
  import { formatCount } from '$lib/kg/count-display';
  import type { KgProjectRow } from '$lib/kg/kg-scope';
  import type { KgCollectionAccess } from '$lib/types/project-state';

  interface Props {
    rows: readonly KgProjectRow[];
    shared: readonly KgCollectionAccess[];
    unclaimed: readonly KgCollectionAccess[];
    /** The project selected in the top bar: the one whose access decides
     *  what can be opened from here. */
    selected: { id: string; name: string } | null;
    /** The counts are known (the collections were read). */
    ready: boolean;
    loading: boolean;
    counting: boolean;
    onOpenProject: (id: string) => void;
    /** Show a collection the selected project can read. */
    onOpenCollection: (name: string) => void;
    /** Open the "Access…" dialog of a collection. */
    onAccess: (name: string) => void;
    onRefresh: () => void;
    onRefreshCounts: () => void;
  }

  let {
    rows,
    shared,
    unclaimed,
    selected,
    ready,
    loading,
    counting,
    onOpenProject,
    onOpenCollection,
    onAccess,
    onRefresh,
    onRefreshCounts,
  }: Props = $props();
</script>

{#snippet openCollection(c: KgCollectionAccess, what: string)}
  {#if selected && c.access !== 'none'}
    <button type="button" class="ka-btn" aria-label={`Open ${what}`} onclick={() => onOpenCollection(c.name)}>Open</button>
  {:else if selected}
    <span class="ka-why">{selected.name} cannot read them.</span>
    <button type="button" class="ka-btn" aria-label={`Change access to ${what}`} onclick={() => onAccess(c.name)}>Change access</button>
  {:else}
    <span class="ka-why">Select a project to open them.</span>
  {/if}
{/snippet}

<div class="ka-bar">
  <span>One row per project. Open one to read its notes.</span>
  <span class="ka-sp"></span>
  <button type="button" class="ka-btn" onclick={onRefresh} disabled={loading}>{loading ? 'Loading…' : 'Refresh'}</button>
  <button
    type="button"
    class="ka-btn"
    onclick={onRefreshCounts}
    disabled={counting}
    title="Count every collection once and refresh the cached counts — this loads every collection on this machine into Weaviate's memory (a page load only counts the selected project's own, the shared, and the granted collections)"
  >{counting ? 'Counting…' : 'Refresh counts'}</button>
</div>

<ul class="ka-rows" aria-label="Projects">
  {#each rows as r (r.id)}
    <li data-project={r.id}>
      <span class="ka-name">
        <span class="ka-dot" style:background={projectColor(r.id)} aria-hidden="true"></span>
        <span>{r.name}</span>
        {#if r.selected}<span class="ka-now">selected</span>{/if}
      </span>
      <span class="ka-desc">
        <b class="ka-state {r.state.tone ?? 'run'}">{r.state.value}</b>
        {#if r.notes !== null}<span>· <b>{r.notes}</b> notes</span>{/if}
        {#if r.docs !== null}<span>· <b>{r.docs}</b> docs</span>{/if}
        {#if r.lastSync !== null}<span>· last sync {r.lastSync}</span>{/if}
        {#if r.state.note && (r.state.tone === 'error' || r.state.tone === 'warn')}
          <small>{r.state.note}</small>
        {/if}
      </span>
      <span class="ka-act">
        <button type="button" class="ka-btn" onclick={() => onOpenProject(r.id)}>Open {r.name}</button>
      </span>
    </li>
  {:else}
    <li><span class="ka-desc">No projects yet. Add one from the Projects page.</span></li>
  {/each}
  {#each shared as c (c.name)}
    <li data-shared={c.name}>
      <span class="ka-name">Shared notes{shared.length > 1 ? `: ${c.name}` : ''}</span>
      <span class="ka-desc"><b>{formatCount(c.node_count)}</b> notes that every project can read</span>
      <span class="ka-act">{@render openCollection(c, 'the shared notes')}</span>
    </li>
  {/each}
</ul>

{#if ready && unclaimed.length > 0}
  <section class="ka-unclaimed" aria-labelledby="ka-unclaimed-title">
    <h2 id="ka-unclaimed-title">Collections that belong to no project</h2>
    <p>Stored in the database, but no registered project owns them. Usually a removed or renamed project left them.</p>
    <ul class="ka-rows">
      {#each unclaimed as c (c.name)}
        <li data-unclaimed={c.name}>
          <span class="ka-name"><code>{c.name}</code></span>
          <span class="ka-desc"><b>{formatCount(c.node_count)}</b> entries</span>
          <span class="ka-act">{@render openCollection(c, c.name)}</span>
        </li>
      {/each}
    </ul>
  </section>
{/if}

<style>
  .ka-bar {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
    font-size: 13px;
    color: var(--color-mid);
  }
  .ka-sp { flex: 1; }
  .ka-rows {
    list-style: none;
    margin: 0;
    padding: 0;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    background: rgba(255, 255, 255, 0.03);
  }
  li {
    display: grid;
    grid-template-columns: minmax(130px, 1.1fr) minmax(0, 2fr) minmax(0, 1.4fr);
    gap: 12px;
    align-items: center;
    padding: 12px 14px;
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
  }
  li:last-child { border-bottom: 0; }
  .ka-name {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
    min-width: 0;
    font-size: 14px;
    font-weight: 700;
    overflow-wrap: anywhere;
  }
  .ka-name code { font-size: 12.5px; }
  .ka-dot { width: 9px; height: 9px; flex-shrink: 0; border-radius: 50%; }
  .ka-now {
    padding: 1px 8px;
    border: 1px solid var(--color-border);
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    color: var(--color-mid);
  }
  .ka-desc { min-width: 0; font-size: 13px; color: var(--color-mid); overflow-wrap: anywhere; }
  .ka-desc b { color: var(--color-text); font-weight: 600; }
  .ka-desc small { display: block; margin-top: 3px; font-size: 12px; }
  .ka-desc b.ok { color: var(--color-teal); }
  .ka-desc b.run { color: #a391ff; }
  .ka-desc b.muted,
  .ka-desc b.warn { color: #ffc857; }
  .ka-desc b.error { color: #ff9aa6; }
  .ka-act {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: flex-end;
    gap: 8px;
    min-width: 0;
  }
  .ka-why { font-size: 12px; color: var(--color-mid); }
  .ka-btn {
    max-width: 100%;
    padding: 7px 14px;
    border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 8px;
    background: rgba(255, 255, 255, 0.06);
    color: var(--color-text);
    font: inherit;
    font-size: 13px;
    overflow-wrap: anywhere;
    cursor: pointer;
  }
  .ka-btn:hover:not(:disabled) { background: rgba(255, 255, 255, 0.1); }
  .ka-btn:disabled { opacity: 0.5; cursor: default; }
  .ka-btn:focus-visible { outline: 2px solid var(--color-teal); outline-offset: 2px; }
  .ka-unclaimed { margin-top: 8px; }
  .ka-unclaimed h2 { margin: 0 0 4px; font-size: 15px; }
  .ka-unclaimed p { margin: 0 0 10px; font-size: 13px; color: var(--color-mid); }
  @media (max-width: 700px) {
    li { grid-template-columns: minmax(0, 1fr); gap: 7px; }
    .ka-act { justify-content: flex-start; }
  }
</style>
