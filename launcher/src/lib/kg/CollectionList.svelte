<script lang="ts">
  // The bar over one project's notes on the Knowledge Graph page (approved
  // GUI mockups, 2026-12-04 and 2026-12-23): what to show, in plain words,
  // the Access… dialog, and the two refresh buttons. The choices are the
  // rules in `kg-scope.ts`; the page loads the data and owns the actions.
  import { formatCountAge } from '$lib/kg/count-display';
  import type { KgShowOption } from '$lib/kg/kg-scope';

  let {
    options,
    current,
    onPick,
    onAccess,
    onRefresh,
    loading,
    onResync,
    syncing,
  }: {
    options: readonly KgShowOption[];
    current: KgShowOption;
    onPick: (key: string) => void;
    onAccess: (option: KgShowOption) => void;
    onRefresh: () => void;
    loading: boolean;
    onResync: () => void;
    /** A sync of this project is starting or running. */
    syncing: boolean;
  } = $props();

  const collection = $derived(current.collection);
</script>

<div class="cl-bar">
  <label class="cl-pick">
    <span>Show</span>
    <select value={current.key} onchange={(e) => onPick(e.currentTarget.value)}>
      {#each options as o (o.key)}<option value={o.key}>{o.label}</option>{/each}
    </select>
  </label>
  {#if collection?.counted_at}
    <span class="cl-meta" title={collection.name}>{formatCountAge(collection.counted_at)}</span>
  {/if}
  <span class="cl-sp"></span>
  {#if collection}
    <button class="cl-btn" onclick={() => onAccess(current)}>Access…</button>
  {/if}
  <button class="cl-btn" onclick={onRefresh} disabled={loading}>{loading ? 'Loading…' : 'Refresh'}</button>
  <button
    class="cl-btn"
    onclick={onResync}
    disabled={syncing}
    title="Read this project's knowledge/ and docs/ folders again and store what changed"
  >{syncing ? 'Syncing…' : 'Re-sync KG'}</button>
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
    min-width: 0;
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
  .cl-btn {
    background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.12);
    color: inherit; padding: 6px 12px; border-radius: 8px; cursor: pointer; font-size: 12px;
  }
  .cl-btn:hover:not(:disabled) { background: rgba(255,255,255,0.1); }
  .cl-btn:disabled { opacity: 0.5; cursor: default; }
  .cl-btn:focus-visible, .cl-pick select:focus-visible { outline: 2px solid var(--color-teal); outline-offset: 2px; }
</style>
