<script lang="ts">
  // Collection picker at the top of the Knowledge Graph page (approved GUI
  // mockup, 2026-12-04): one select over every KG collection this project
  // can see, its access level and note count, the collection's Access…
  // dialog, and the two refresh buttons. Collections the project cannot
  // read stay listed (disabled) so the user knows they exist.
  import { onMount } from 'svelte';
  import { invoke } from '$lib/tauri';
  import LoadError from '$lib/components/LoadError.svelte';
  import { toast } from '$lib/stores/toast';
  import type { KgCollectionAccess } from '$lib/types/project-state';
  import { formatCount, formatCountAge } from '$lib/kg/count-display';
  import { defaultCollection } from '$lib/kg/kg-view';

  let {
    projectId,
    selected,
    onBrowse,
    onAccess,
  }: {
    projectId: string;
    /** The collection on screen (null before the first pick). */
    selected: string | null;
    onBrowse: (collection: string) => void;
    onAccess: (collection: string) => void;
  } = $props();

  let collections = $state<KgCollectionAccess[]>([]);
  let loading = $state(true);
  let loadError = $state<unknown>(null);
  // v0.2.105 lazy-load counts: counts for this project's own/shared/
  // granted collections are fetched live; everything else shows the last
  // cached value ("—" when never counted). "Refresh counts" live-counts
  // every collection once and refills that cache.
  let counting = $state(false);

  const current = $derived(collections.find((c) => c.name === selected) ?? null);

  async function load() {
    loading = true;
    loadError = null;
    try {
      collections = await invoke<KgCollectionAccess[]>('kg_list_collections', { projectId });
      if (!selected || !collections.some((c) => c.name === selected && c.access !== 'none')) {
        const first = defaultCollection(collections, projectId);
        if (first) onBrowse(first);
      }
    } catch (e) {
      loadError = e;
    } finally {
      loading = false;
    }
  }

  async function refreshCounts() {
    counting = true;
    try {
      await invoke<number>('refresh_collection_counts');
      await load();
    } catch (e) {
      toast.error(e);
    } finally {
      counting = false;
    }
  }

  onMount(load);
</script>

{#if loadError !== null}
  <LoadError what="the knowledge-graph collections" message={loadError} busy={loading} onRetry={() => void load()} />
{/if}
<div class="cl-bar">
  <label class="cl-pick">
    <span>Collection</span>
    {#if loading && collections.length === 0}
      <select disabled><option>Loading…</option></select>
    {:else if collections.length === 0}
      <select disabled><option>{loadError !== null ? 'Not loaded' : 'No Weaviate collections found'}</option></select>
    {:else}
      <select
        value={selected ?? ''}
        onchange={(e) => onBrowse((e.target as HTMLSelectElement).value)}
      >
        {#each collections as col (col.name)}
          <option value={col.name} disabled={col.access === 'none'}>
            {col.name}{col.is_shared ? ' (shared)' : ''} · {col.access} · {formatCount(col.node_count)} notes
          </option>
        {/each}
      </select>
    {/if}
  </label>
  {#if current}
    <span class="cl-access cl-access-{current.access}">{current.access}</span>
    {#if current.is_shared}<span class="cl-badge">shared</span>{/if}
    <span class="cl-meta">
      {formatCount(current.node_count)} notes{current.counted_at ? ` · ${formatCountAge(current.counted_at)}` : ''}
    </span>
    <button class="cl-btn" onclick={() => onAccess(current.name)}>Access…</button>
  {/if}
  <span class="cl-sp"></span>
  <button
    class="cl-btn"
    onclick={refreshCounts}
    disabled={counting}
    title="Count every collection once and refresh the cached counts — this loads every collection on this machine into Weaviate's memory (a page load only counts this project's own, the shared, and the granted collections)"
  >
    {counting ? 'Counting…' : 'Refresh counts'}
  </button>
  <button class="cl-btn" onclick={load} disabled={loading}>{loading ? 'Loading…' : 'Refresh'}</button>
</div>

<style>
  .cl-bar {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }
  .cl-pick {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 12px;
    color: var(--color-mid);
    min-width: 0;
  }
  .cl-pick select {
    max-width: min(520px, 60vw);
    padding: 7px 10px;
    border-radius: 8px;
    border: 1px solid var(--color-border);
    background: rgba(0, 0, 0, 0.25);
    color: var(--color-text);
    font: inherit;
    font-size: 13px;
  }
  .cl-sp { flex: 1; }
  .cl-meta { font-size: 12px; color: var(--color-mid); }
  .cl-badge {
    font-size: 10.5px; padding: 2px 7px; border-radius: 8px;
    background: rgba(0,191,166,0.15); color: #0fc;
  }
  .cl-access {
    font-size: 10.5px; padding: 2px 7px; border-radius: 8px; text-transform: uppercase;
  }
  .cl-access-read { background: rgba(123,95,255,0.2); color: #c4b3ff; }
  .cl-access-write { background: rgba(0,191,166,0.2); color: #0fc; }
  .cl-access-none { background: rgba(255,99,99,0.15); color: #f99; }
  .cl-btn {
    background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.12);
    color: inherit; padding: 6px 12px; border-radius: 8px; cursor: pointer; font-size: 12px;
  }
  .cl-btn:hover:not(:disabled) { background: rgba(255,255,255,0.1); }
  .cl-btn:disabled { opacity: 0.5; cursor: default; }
</style>
