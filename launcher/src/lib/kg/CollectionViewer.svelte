<script lang="ts">
  // Every note of one KG collection, with always-visible filters and five
  // views (approved GUI mockup, 2026-12-04): Kanban by status, List, Table,
  // Timeline by update month, and the Sigma graph. "Search by meaning"
  // runs the semantic search (kg_search) and the filters then narrow its
  // results; clearing it goes back to the whole collection. The grouping
  // and filter rules live in `kg-view.ts` (unit-tested).
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import type { KgNode, KgNodeFull, KgGraph, KgEdge } from '$lib/types/project-state';
  import SigmaGraph from './SigmaGraph.svelte';
  import type { VizNode, VizEdge } from './graph-types';
  import ViewSwitcher from '$lib/layout/ViewSwitcher.svelte';
  import {
    EMPTY_KG_FILTERS,
    KG_TYPE_COLORS,
    KG_VIEWS,
    NO_STATUS,
    accessLabel,
    distinctGrantees,
    distinctStatuses,
    distinctTags,
    distinctTypes,
    filterKgNodes,
    formatUpdated,
    groupByMonth,
    kanbanColumns,
    kgServerTagFilter,
    KANBAN_BY,
    NO_TAGS,
    OTHER_TAGS,
    type KanbanBy,
    sortByUpdated,
    statusOf,
    typeColor,
    type KgFilters,
    type KgViewId,
    withDistinctTags,
  } from './kg-view';

  let {
    projectId,
    collection,
    projectName,
    onShareNode,
    onBulkShareNodes,
  }: {
    projectId: string;
    collection: string;
    /** Display name for a project id (falls back to the id). */
    projectName: (id: string) => string;
    onShareNode: (node: KgNode) => void;
    /** Open the bulk-access modal for a set of selected node IDs. */
    onBulkShareNodes?: (nodeIds: string[]) => void;
  } = $props();

  // ── Data ──────────────────────────────────────────────────────────────
  let allNodes = $state<KgNode[]>([]);
  let edges = $state<KgEdge[]>([]);
  let total = $state(0);
  let truncated = $state(false);
  let loading = $state(false);
  let loadError = $state<string | null>(null);
  let maxNodes = $state(500);
  // The collection is larger than an unfiltered load (review F5): a tag
  // filter then goes to the backend, which searches the whole collection,
  // and the Tag list keeps the tags of the unfiltered load.
  let collectionTruncated = $state(false);
  let unfilteredTags = $state<string[]>([]);

  async function load() {
    const tagFilter = serverTagFilter;
    loading = true;
    loadError = null;
    try {
      const graph = await invoke<KgGraph>('kg_load_graph', {
        projectId,
        collection,
        tagFilter,
        maxNodes,
      });
      // Each tag once per note: the views key their tag loops by the tag.
      allNodes = graph.nodes.map(withDistinctTags);
      edges = graph.edges;
      total = graph.total_nodes_in_collection;
      truncated = graph.truncated;
      if (tagFilter === null) {
        collectionTruncated = graph.truncated;
        unfilteredTags = distinctTags(allNodes);
      }
    } catch (e) {
      loadError = e instanceof Error ? e.message : String(e);
      allNodes = [];
      edges = [];
    } finally {
      loading = false;
    }
  }

  $effect(() => {
    void collection;
    void maxNodes;
    void serverTagKey;
    void load();
  });

  // ── Search by meaning ─────────────────────────────────────────────────
  let query = $state('');
  let semantic = $state<KgNode[] | null>(null);
  let searching = $state(false);

  async function runSearch() {
    const q = query.trim();
    if (!q) {
      semantic = null;
      return;
    }
    searching = true;
    try {
      semantic = (
        await invoke<KgNode[]>('kg_search', {
          projectId,
          collections: [collection],
          query: q,
          limit: 100,
        })
      ).map(withDistinctTags);
    } catch (e) {
      toast.error(e);
    } finally {
      searching = false;
    }
  }

  function clearSearch() {
    query = '';
    semantic = null;
  }

  // ── Filters + view ────────────────────────────────────────────────────
  let filters = $state<KgFilters>({ ...EMPTY_KG_FILTERS });
  let view = $state<KgViewId>('kanban');
  // Kanban columns by type by default: most project notes carry no status
  // (field data 2026-12-04), so a status board put nearly everything in
  // "No status".
  let kanbanBy = $state<KanbanBy>('type');

  const source = $derived(semantic ?? allNodes);
  const shown = $derived(semantic ? filterKgNodes(semantic, filters) : sortByUpdated(filterKgNodes(allNodes, filters)));
  const types = $derived(distinctTypes(source));
  // The backend sorts newest first when the collection records update dates.
  const newestFirst = $derived(allNodes.some((n) => !!n.updated_at));
  const serverTagFilter = $derived(kgServerTagFilter(collectionTruncated, filters.tag));
  const serverTagKey = $derived(serverTagFilter?.[0] ?? '');
  // While the backend filters by tag, the loaded notes all carry that tag:
  // the list offers the tags of the unfiltered load instead.
  const tags = $derived(
    !semantic && serverTagFilter ? [...new Set([...unfilteredTags, ...distinctTags(source)])].sort((a, b) => a.localeCompare(b)) : distinctTags(source),
  );
  const statuses = $derived(distinctStatuses(source));
  const grantees = $derived(distinctGrantees(source));
  const anyFilter = $derived(
    filters.type !== '' || filters.tag !== '' || filters.status !== '' || filters.project !== '' || filters.sharedOnly || filters.text !== '',
  );

  // Status, Project and Shared only live behind "More filters" (owner
  // feedback 2026-12-04: too many filters in one row); the row stays open
  // while any of them is set, and the button counts them.
  let moreOpen = $state(false);
  const moreActive = $derived(
    (filters.status !== '' ? 1 : 0) + (filters.project !== '' ? 1 : 0) + (filters.sharedOnly ? 1 : 0),
  );

  function resetFilters() {
    filters = { ...EMPTY_KG_FILTERS };
  }

  // ── Selection (bulk access) ───────────────────────────────────────────
  let selectedNodeIds = $state<Set<string>>(new Set());
  function toggleSelect(id: string) {
    const next = new Set(selectedNodeIds);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    selectedNodeIds = next;
  }
  function selectAllVisible() {
    selectedNodeIds = new Set(shown.map((n) => n.id));
  }
  function clearSelection() {
    selectedNodeIds = new Set();
  }
  function openBulkModal() {
    if (!onBulkShareNodes || selectedNodeIds.size === 0) return;
    onBulkShareNodes([...selectedNodeIds]);
  }

  // ── Detail ────────────────────────────────────────────────────────────
  let openNode = $state<KgNodeFull | null>(null);
  async function openDetail(id: string) {
    try {
      openNode = await invoke<KgNodeFull>('kg_get_node', { projectId, collection, nodeId: id });
    } catch (e) {
      toast.error(e);
    }
  }

  // ── Graph view ────────────────────────────────────────────────────────
  const byId = $derived(new Map(source.map((n) => [n.id, n])));
  const vizNodes = $derived<VizNode[]>(
    shown.map((n) => ({
      id: n.id,
      label: n.title,
      type: n.node_type,
      tags: n.tags,
      meta: { excerpt: n.excerpt, file_path: n.file_path },
    })),
  );
  const vizEdges = $derived.by<VizEdge[]>(() => {
    const keep = new Set(shown.map((n) => n.id));
    return edges
      .filter((e) => keep.has(e.from_id) && keep.has(e.to_id))
      .map((e) => ({ from: e.from_id, to: e.to_id, type: e.relationship_type }));
  });
  let pinnedId = $state<string | null>(null);
  const pinned = $derived(pinnedId ? (byId.get(pinnedId) ?? null) : null);

  let ctxId = $state<string | null>(null);
  let ctxX = $state(0);
  let ctxY = $state(0);
  function onCtx(node: VizNode, x: number, y: number) {
    ctxId = node.id;
    ctxX = x;
    ctxY = y;
  }

  async function promoteShared(id: string) {
    try {
      await invoke('kg_promote_to_shared', {
        req: {
          project_id: projectId,
          source_collection: collection,
          node_id: id,
          shared_collection: null,
        },
      });
      toast.success('Promoted to shared');
    } catch (e) {
      toast.error(e);
    }
    ctxId = null;
  }

  function shareById(id: string) {
    const n = byId.get(id);
    if (n) onShareNode(n);
    ctxId = null;
  }

  function statusLabel(s: string): string {
    return s === NO_STATUS ? 'No status' : s;
  }
  function columnLabel(key: string): string {
    if (kanbanBy === 'status') return statusLabel(key);
    if (kanbanBy === 'tag') return key === NO_TAGS ? 'No tags' : key === OTHER_TAGS ? 'Other tags' : `#${key}`;
    return key;
  }
</script>

<div class="cv">
  <div class="cv-filters" role="search">
    <form class="cv-search" onsubmit={(e) => { e.preventDefault(); void runSearch(); }}>
      <input
        class="cv-input"
        type="search"
        bind:value={query}
        placeholder="Search by meaning…"
        aria-label="Search notes by meaning"
      />
      <button type="submit" class="cv-btn" disabled={searching || !query.trim()}>
        {searching ? 'Searching…' : 'Search'}
      </button>
      {#if semantic}
        <button type="button" class="cv-btn" onclick={clearSearch}>Show all</button>
      {/if}
    </form>
    <input class="cv-input cv-narrow" type="search" bind:value={filters.text} placeholder="Filter by words" aria-label="Filter by words" />
    <label>Type
      <select bind:value={filters.type}>
        <option value="">All</option>
        {#each types as t (t)}<option value={t}>{t}</option>{/each}
      </select>
    </label>
    <label>Tag
      <select bind:value={filters.tag}>
        <option value="">All</option>
        {#each tags as t (t)}<option value={t}>{t}</option>{/each}
      </select>
    </label>
    <button
      type="button"
      class="cv-btn cv-more"
      aria-expanded={moreOpen}
      onclick={() => (moreOpen = !moreOpen)}
    >More filters{#if moreActive > 0} <span class="cv-badge">{moreActive}</span>{/if}</button>
    {#if anyFilter}
      <button class="cv-link" onclick={resetFilters}>Reset filters</button>
    {/if}
    {#if moreOpen || moreActive > 0}
      <div class="cv-more-row">
        <label>Status
          <select bind:value={filters.status}>
            <option value="">All</option>
            {#each statuses as s (s)}<option value={s}>{statusLabel(s)}</option>{/each}
          </select>
        </label>
        <label title="Notes shared per-node with other projects">Project
          <select bind:value={filters.project}>
            <option value="">All visible</option>
            <option value="*">Shared with every project</option>
            {#each grantees as g (g)}<option value={g}>Shared with {projectName(g)}</option>{/each}
          </select>
        </label>
        <label class="cv-check"><input type="checkbox" bind:checked={filters.sharedOnly} /> Shared only</label>
      </div>
    {/if}
  </div>

  <!-- View bar: the switcher always at the same place (left), the Kanban's
       column choice beside it, so changing view never moves the bar
       (owner report 2026-12-04). -->
  <div class="cv-viewbar">
    <ViewSwitcher views={KG_VIEWS} bind:value={view} label="Knowledge graph view" />
    {#if view === 'kanban'}
      <label class="cv-groupby">Columns by
        <select bind:value={kanbanBy}>
          {#each KANBAN_BY as o (o.id)}<option value={o.id}>{o.label}</option>{/each}
        </select>
      </label>
    {/if}
  </div>

  <p class="cv-meta">
    {#if semantic}
      {shown.length} of {semantic.length} closest matches for “{query.trim()}”
    {:else}
      {shown.length} shown · {allNodes.length} loaded of {total} in <code>{collection}</code>
    {/if}
    · Load up to
    <select bind:value={maxNodes} aria-label="Maximum notes to load">
      <option value={500}>500</option>
      <option value={1000}>1000</option>
      <option value={2000}>2000</option>
    </select>
    <button class="cv-link" onclick={load} disabled={loading}>Reload</button>
  </p>

  {#if !semantic && truncated && !loadError}
    <p class="cv-truncated" role="status" data-testid="kg-truncated-notice">
      {#if serverTagFilter}
        More than {allNodes.length} notes carry #{serverTagFilter[0]}: showing {allNodes.length}{newestFirst ? ', the most recently changed' : ''}.
      {:else}
        Showing {newestFirst ? `the ${allNodes.length} most recently changed` : `${allNodes.length}`} of {total} notes. Views, counts and the Type and
        Status filters cover only these; the Tag filter and “Search by meaning” search the whole collection.
      {/if}
      {#if maxNodes < 2000}<button class="cv-link" onclick={() => (maxNodes = 2000)}>Load up to 2000</button>{/if}
    </p>
  {/if}

  {#if loadError}
    <p class="cv-error" role="alert">Could not load this collection: {loadError}</p>
  {:else if loading && allNodes.length === 0}
    <p class="cv-empty">Loading notes…</p>
  {:else if source.length === 0}
    <p class="cv-empty">{semantic ? 'No notes match this search.' : 'This collection has no notes yet.'}</p>
  {:else if shown.length === 0}
    <p class="cv-empty">No notes match these filters. <button class="cv-link" onclick={resetFilters}>Reset filters</button></p>
  {:else if view === 'kanban'}
    <div class="kb">
      {#each kanbanColumns(shown, kanbanBy) as col (col.key)}
        <section class="kb-col" aria-label={`${columnLabel(col.key)}: ${col.nodes.length}`}>
          <h3>{columnLabel(col.key)} <span class="pill">{col.nodes.length}</span></h3>
          {#each col.nodes as n (n.id)}
            <article class="kb-card" style="--c:{typeColor(n.node_type)}" class:sel={selectedNodeIds.has(n.id)}>
              <div class="kb-head">
                <input type="checkbox" checked={selectedNodeIds.has(n.id)} onchange={() => toggleSelect(n.id)} aria-label={`Select ${n.title}`} />
                <button class="kb-title" onclick={() => openDetail(n.id)}>{n.title}</button>
              </div>
              {#if n.excerpt}<p>{n.excerpt}</p>{/if}
              {#if n.tags.length > 0}
                <div class="tags">{#each n.tags as t (t)}<span class="tag">{t}</span>{/each}</div>
              {/if}
              <div class="kb-foot">
                <span style="color:{typeColor(n.node_type)}">● {n.node_type}</span>
                <span>{formatUpdated(n)}</span>
              </div>
            </article>
          {:else}
            <p class="kb-empty">Nothing here.</p>
          {/each}
        </section>
      {/each}
    </div>
  {:else if view === 'list'}
    <div class="panel">
      {#each shown as n (n.id)}
        <div class="li" class:sel={selectedNodeIds.has(n.id)}>
          <input type="checkbox" checked={selectedNodeIds.has(n.id)} onchange={() => toggleSelect(n.id)} aria-label={`Select ${n.title}`} />
          <div class="li-body">
            <button class="kb-title" onclick={() => openDetail(n.id)}>{n.title}</button>
            {#if n.excerpt}<p>{n.excerpt}</p>{/if}
            {#if n.tags.length > 0}
              <div class="tags">{#each n.tags as t (t)}<span class="tag">{t}</span>{/each}</div>
            {/if}
          </div>
          <div class="li-side">
            <span class="pill" style="color:{typeColor(n.node_type)}">{n.node_type}</span>
            <small>{statusLabel(statusOf(n))} · {formatUpdated(n)}</small>
            <button class="cv-row-share" onclick={() => onShareNode(n)} title="Set access for this note">Access…</button>
          </div>
        </div>
      {/each}
    </div>
  {:else if view === 'table'}
    <div class="panel cv-scroll">
      <table class="tb">
        <thead>
          <tr>
            <th class="tb-check">
              <input
                type="checkbox"
                checked={shown.every((n) => selectedNodeIds.has(n.id))}
                onchange={(e) => ((e.target as HTMLInputElement).checked ? selectAllVisible() : clearSelection())}
                aria-label="Select all visible"
              />
            </th>
            <th>Title</th><th>Type</th><th>Status</th><th>Tags</th><th>Access</th><th>Updated</th><th></th>
          </tr>
        </thead>
        <tbody>
          {#each shown as n (n.id)}
            <tr class:sel={selectedNodeIds.has(n.id)}>
              <td class="tb-check"><input type="checkbox" checked={selectedNodeIds.has(n.id)} onchange={() => toggleSelect(n.id)} aria-label={`Select ${n.title}`} /></td>
              <td><button class="kb-title" onclick={() => openDetail(n.id)}>{n.title}</button></td>
              <td style="color:{typeColor(n.node_type)}">{n.node_type}</td>
              <td>{statusLabel(statusOf(n))}</td>
              <td>{n.tags.join(', ')}</td>
              <td><span class="pill" class:ok={accessLabel(n) === 'shared'}>{accessLabel(n)}</span></td>
              <td class="nowrap">{formatUpdated(n)}</td>
              <td><button class="cv-row-share" onclick={() => onShareNode(n)} title="Set access for this note">⋯</button></td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {:else if view === 'timeline'}
    <div class="tl">
      {#each groupByMonth(shown) as g (g.key)}
        <h4>{g.label}</h4>
        {#each g.nodes as n (n.id)}
          <div class="ev" style="--c:{typeColor(n.node_type)}" class:sel={selectedNodeIds.has(n.id)}>
            <input type="checkbox" checked={selectedNodeIds.has(n.id)} onchange={() => toggleSelect(n.id)} aria-label={`Select ${n.title}`} />
            <div class="ev-body">
              <button class="kb-title" onclick={() => openDetail(n.id)}>{n.title}</button>
              <span class="pill" style="color:{typeColor(n.node_type)}">{n.node_type}</span>
              <span class="pill">{statusLabel(statusOf(n))}</span>
              {#if n.excerpt}<small>{n.excerpt}</small>{/if}
            </div>
            <span class="ev-time">{formatUpdated(n)}</span>
          </div>
        {/each}
      {/each}
    </div>
  {:else}
    <div class="graph">
      <div class="graph-canvas">
        <SigmaGraph
          nodes={vizNodes}
          edges={vizEdges}
          typeColors={KG_TYPE_COLORS}
          onNodeClick={(n) => (pinnedId = n.id)}
          onNodeContextMenu={onCtx}
          onSelectionToggle={toggleSelect}
          selectedIds={selectedNodeIds}
        />
      </div>
      <aside class="graph-side">
        {#if pinned}
          <div class="grp">Selected note</div>
          <b>{pinned.title}</b>
          <p class="cv-meta">{pinned.node_type} · {statusLabel(statusOf(pinned))} · updated {formatUpdated(pinned)}</p>
          {#if pinned.tags.length > 0}
            <div class="tags">{#each pinned.tags as t (t)}<span class="tag">{t}</span>{/each}</div>
          {/if}
          {#if pinned.excerpt}<p class="graph-excerpt">{pinned.excerpt}</p>{/if}
          <div class="graph-actions">
            <button class="cv-btn" onclick={() => openDetail(pinned.id)}>Open</button>
            <button class="cv-btn" onclick={() => onShareNode(pinned)}>Access…</button>
            <button class="cv-btn" onclick={() => toggleSelect(pinned.id)}>{selectedNodeIds.has(pinned.id) ? 'Unselect' : 'Select'}</button>
          </div>
        {:else}
          <p class="cv-meta">Click a note to see it here. Shift-click selects it; right-click opens more actions (including Promote to shared).</p>
        {/if}
        <p class="cv-meta">{vizNodes.length} notes · {vizEdges.length} links</p>
      </aside>
    </div>
  {/if}

  <div class="cv-selbar" role="toolbar" aria-label="Selection">
    <span>Selected: <b>{selectedNodeIds.size}</b></span>
    <button class="cv-link" onclick={selectAllVisible} disabled={shown.length === 0}>Select all visible</button>
    {#if selectedNodeIds.size > 0}
      <button class="cv-link" onclick={clearSelection}>Clear</button>
      {#if onBulkShareNodes}
        <button class="cv-btn cv-primary" onclick={openBulkModal}>
          Set access for {selectedNodeIds.size} note{selectedNodeIds.size === 1 ? '' : 's'}…
        </button>
      {/if}
    {/if}
  </div>

  {#if ctxId}
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <!-- svelte-ignore a11y_click_events_have_key_events -->
    <div class="cv-ctx-back" onclick={() => (ctxId = null)}>
      <ul class="cv-ctx" style="left:{ctxX}px; top:{ctxY}px;">
        <li><button onclick={() => shareById(ctxId!)}>Share node…</button></li>
        <li><button onclick={() => { const id = ctxId!; ctxId = null; void openDetail(id); }}>Get full</button></li>
        <li><button onclick={() => promoteShared(ctxId!)}>Promote to shared</button></li>
      </ul>
    </div>
  {/if}

  {#if openNode}
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <!-- svelte-ignore a11y_click_events_have_key_events -->
    <div class="cv-modal-back" onclick={() => (openNode = null)}>
      <div class="cv-modal" role="dialog" tabindex="-1" aria-modal="true" aria-label={openNode.title} onclick={(e) => e.stopPropagation()}>
        <header><strong>{openNode.title}</strong>
          <button onclick={() => (openNode = null)} aria-label="Close">×</button>
        </header>
        <p class="cv-modal-meta">{openNode.node_type} · {(openNode.tags ?? []).join(', ')}</p>
        {#if openNode.file_path}<p class="cv-modal-path"><code>{openNode.file_path}</code></p>{/if}
        <pre class="cv-modal-body">{openNode.content}</pre>
      </div>
    </div>
  {/if}
</div>

<svelte:window onkeydown={(e) => { if (e.key === 'Escape') { if (openNode) openNode = null; else if (ctxId) ctxId = null; } }} />

<style>
  .cv-groupby {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    margin-right: 8px;
    font-size: 12px;
    color: var(--color-mid);
  }
  .cv-groupby select {
    padding: 5px 8px;
    border-radius: 8px;
    border: 1px solid var(--color-border);
    background: rgba(0, 0, 0, 0.25);
    color: var(--color-text);
    font: inherit;
  }
  .cv { display: flex; flex-direction: column; gap: 10px; }
  .cv-filters {
    display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
    padding: 10px 12px;
    border: 1px solid var(--color-border); border-radius: 12px;
    background: rgba(255,255,255,0.03);
  }
  .cv-more-row {
    flex-basis: 100%;
    display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
    padding-top: 8px;
    border-top: 1px solid var(--color-border);
  }
  .cv-badge {
    display: inline-block; min-width: 16px; padding: 0 5px; margin-left: 4px;
    border-radius: 999px; background: var(--color-teal); color: #032; font-size: 11px; font-weight: 800;
  }
  .cv-viewbar {
    display: flex; align-items: center; gap: 12px;
    margin-top: 10px;
  }
  .cv-filters label { display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--color-mid); }
  .cv-filters select, .cv-meta select {
    padding: 6px 8px; border-radius: 8px; border: 1px solid var(--color-border);
    background: rgba(0,0,0,0.25); color: var(--color-text); font: inherit; font-size: 12.5px;
    max-width: 200px;
  }
  .cv-check { cursor: pointer; }
  .cv-search { display: flex; gap: 6px; }
  .cv-input {
    width: 220px; padding: 7px 10px; border-radius: 8px; border: 1px solid var(--color-border);
    background: rgba(0,0,0,0.25); color: var(--color-text); font: inherit; font-size: 13px;
  }
  .cv-narrow { width: 150px; }
  .cv-btn {
    background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.12);
    color: inherit; padding: 6px 12px; border-radius: 8px; cursor: pointer; font-size: 12px;
  }
  .cv-btn:hover:not(:disabled) { background: rgba(255,255,255,0.1); }
  .cv-btn:disabled { opacity: 0.5; cursor: default; }
  .cv-primary { background: var(--color-teal); border-color: var(--color-teal); color: #001a17; font-weight: 700; }
  .cv-primary:hover:not(:disabled) { background: rgb(0,210,180); }
  .cv-link { background: none; border: none; padding: 0; color: var(--color-teal); cursor: pointer; font: inherit; font-size: 12px; }
  .cv-link:disabled { opacity: 0.5; cursor: default; }
  .cv-meta { margin: 0; font-size: 12px; color: var(--color-mid); display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
  .cv-meta code { color: #c4b3ff; }
  .cv-empty { color: var(--color-mid); padding: 40px 16px; text-align: center; }
  .cv-truncated { margin: 0; font-size: 12px; color: #ffc846; padding: 8px 12px; border: 1px solid rgba(255,200,70,0.35); border-radius: 10px; background: rgba(255,200,70,0.07); }
  .cv-error { color: #ff8fa3; padding: 14px; border: 1px solid rgba(255,93,115,0.35); border-radius: 10px; background: rgba(255,93,115,0.08); margin: 0; }

  .pill { font-size: 10.5px; padding: 2px 7px; border-radius: 8px; background: rgba(255,255,255,0.07); color: #c8cfe6; white-space: nowrap; }
  .pill.ok { background: rgba(0,191,166,0.15); color: #0fc; }
  .tags { display: flex; gap: 4px; flex-wrap: wrap; }
  .tag { font-size: 10.5px; padding: 2px 6px; border-radius: 5px; background: #17224b; color: #aab6dc; }
  .kb-title { background: none; border: none; padding: 0; color: var(--color-text); font: inherit; font-weight: 700; font-size: 13px; text-align: left; cursor: pointer; }
  .kb-title:hover { color: var(--color-teal); }
  .sel { outline: 1px solid rgba(0,191,166,0.55); }

  .kb { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 12px; align-items: start; }
  .kb-col { border: 1px solid var(--color-border); border-radius: 12px; padding: 10px; background: rgba(255,255,255,0.03); min-height: 200px; }
  .kb-col h3 { margin: 2px 4px 10px; font-size: 12px; text-transform: uppercase; letter-spacing: 0.08em; color: #c9bcff; display: flex; justify-content: space-between; align-items: center; }
  .kb-card { background: rgba(255,255,255,0.04); border: 1px solid var(--color-border); border-left: 3px solid var(--c); border-radius: 10px; padding: 9px 10px; margin-bottom: 8px; }
  .kb-card p { margin: 5px 0 7px; color: var(--color-mid); font-size: 12px; line-height: 1.4; display: -webkit-box; -webkit-line-clamp: 3; line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
  .kb-head { display: flex; gap: 7px; align-items: flex-start; }
  .kb-head input { margin-top: 2px; }
  .kb-foot { display: flex; justify-content: space-between; margin-top: 7px; font-size: 11px; color: var(--color-mid); }
  .kb-empty { font-size: 12px; color: var(--color-mid); margin: 6px 4px; }

  .panel { border: 1px solid var(--color-border); border-radius: 12px; background: rgba(255,255,255,0.03); padding: 4px 10px; }
  .cv-scroll { overflow-x: auto; }
  .li { display: grid; grid-template-columns: 22px minmax(0,1fr) auto; gap: 12px; padding: 11px 4px; border-bottom: 1px solid rgba(255,255,255,0.05); align-items: start; }
  .li:last-child { border-bottom: none; }
  .li-body p { margin: 3px 0 6px; color: var(--color-mid); font-size: 12.5px; display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .li-side { display: flex; flex-direction: column; align-items: flex-end; gap: 6px; font-size: 11.5px; color: var(--color-mid); }

  .tb { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  .tb th { text-align: left; color: var(--color-mid); font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; padding: 8px; border-bottom: 1px solid var(--color-border); }
  .tb td { padding: 8px; border-bottom: 1px solid rgba(255,255,255,0.05); vertical-align: top; }
  .tb tr:hover td { background: rgba(255,255,255,0.03); }
  .tb-check { width: 24px; }
  .nowrap { white-space: nowrap; }
  .cv-row-share { background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1); color: inherit; padding: 2px 8px; border-radius: 6px; cursor: pointer; font-size: 11.5px; }

  .tl { margin-left: 8px; padding-left: 22px; border-left: 2px solid #22305e; }
  .tl h4 { margin: 16px 0 8px -22px; padding-left: 22px; font-size: 11px; letter-spacing: 0.1em; text-transform: uppercase; color: #c9bcff; }
  .ev { position: relative; display: flex; gap: 10px; align-items: flex-start; padding: 9px 12px; margin-bottom: 8px; border: 1px solid var(--color-border); border-radius: 10px; background: rgba(255,255,255,0.03); }
  .ev::before { content: ''; position: absolute; left: -30px; top: 13px; width: 12px; height: 12px; border-radius: 50%; background: var(--c); border: 2px solid var(--color-bg, #0b1330); }
  .ev-body { flex: 1; min-width: 0; display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .ev-body small { flex-basis: 100%; color: var(--color-mid); font-size: 12px; display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .ev-time { font-size: 12px; color: var(--color-mid); white-space: nowrap; }

  .graph { display: grid; grid-template-columns: minmax(0,1fr) 280px; gap: 10px; border: 1px solid var(--color-border); border-radius: 12px; padding: 10px; background: rgba(255,255,255,0.03); }
  .graph-canvas { position: relative; height: min(70vh, 640px); min-height: 380px; }
  .graph-side { display: flex; flex-direction: column; gap: 8px; font-size: 12.5px; }
  .grp { font-size: 10.5px; font-weight: 800; letter-spacing: 0.12em; text-transform: uppercase; color: var(--color-mid); }
  .graph-excerpt { color: var(--color-mid); line-height: 1.5; margin: 0; }
  .graph-actions { display: flex; gap: 6px; flex-wrap: wrap; }

  .cv-selbar { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; font-size: 12px; color: var(--color-mid); }

  .cv-ctx-back { position: fixed; inset: 0; z-index: 1500; }
  .cv-ctx { position: fixed; list-style: none; margin: 0; padding: 4px; background: #1a1a22; border: 1px solid rgba(255,255,255,0.1); border-radius: 6px; min-width: 160px; box-shadow: 0 8px 24px rgba(0,0,0,0.6); }
  .cv-ctx li button { width: 100%; text-align: left; padding: 6px 10px; background: none; border: none; color: inherit; font-size: 12px; cursor: pointer; border-radius: 3px; }
  .cv-ctx li button:hover { background: rgba(255,255,255,0.08); }
  .cv-modal-back { position: fixed; inset: 0; z-index: 9999; background: rgba(0,0,0,0.6); display: flex; align-items: center; justify-content: center; padding: 2rem; overflow: hidden; }
  .cv-modal { background: #1a1a22; border-radius: 10px; width: 720px; max-width: min(90vw, 900px); max-height: calc(100vh - 4rem); padding: 16px; overflow-y: auto; border: 1px solid rgba(255,255,255,0.08); }
  .cv-modal header { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; margin-bottom: 6px; }
  .cv-modal header button { background: none; border: none; color: #888; cursor: pointer; font-size: 18px; line-height: 1; padding: 0 4px; }
  .cv-modal-meta { color: #888; font-size: 12px; margin: 0 0 4px; }
  .cv-modal-path { color: #888; font-size: 11px; margin: 0 0 8px; }
  .cv-modal-body { background: rgba(0,0,0,0.3); padding: 10px; border-radius: 4px; font-size: 12px; line-height: 1.5; white-space: pre-wrap; word-break: break-word; font-family: ui-monospace, monospace; }

  @media (max-width: 900px) {
    .graph { grid-template-columns: 1fr; }
    .cv-input { width: 100%; }
  }
</style>
