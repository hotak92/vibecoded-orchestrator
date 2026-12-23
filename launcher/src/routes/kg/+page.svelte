<script lang="ts">
  // Knowledge Graph page (approved GUI mockups, 2026-12-04 and 2026-12-23),
  // with the "This project | All projects" switch (`$lib/scope`).
  //   - This project: is its knowledge graph synced, then its own notes with
  //     always-visible filters and five views (Kanban / List / Table /
  //     Timeline / Graph). "Show" also lists its docs, the shared notes and
  //     what other projects let it read. Nothing stored = said so, never
  //     somebody else's notes in their place.
  //   - All projects: one row per registered project.
  // The rules are in `$lib/kg/kg-scope`; the data, the sync action and the
  // access dialogs (collection, one note, many notes) are owned here.
  import { onDestroy, onMount, untrack } from 'svelte';
  import { selectedProject, projects } from '$lib/stores/projects';
  import { goto } from '$app/navigation';
  import { invoke, listen } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import Toast from '$lib/components/Toast.svelte';
  import Term from '$lib/components/Term.svelte';
  import NoProjectBanner from '$lib/components/NoProjectBanner.svelte';
  import ScopeSwitch from '$lib/layout/ScopeSwitch.svelte';
  import ScopeTitle from '$lib/layout/ScopeTitle.svelte';
  import StatRow from '$lib/layout/StatRow.svelte';
  import CollectionList from '$lib/kg/CollectionList.svelte';
  import CollectionViewer from '$lib/kg/CollectionViewer.svelte';
  import KgAllProjects from '$lib/kg/KgAllProjects.svelte';
  import AccessModal from '$lib/access/AccessModal.svelte';
  import { accessNoticeFor } from '$lib/kg/node-access-notice';
  import { collectionForProject, type BrowsedCollection } from '$lib/kg/kg-view';
  import {
    currentOption,
    emptyState,
    isSyncing,
    optionBody,
    projectRows,
    sharedCollections,
    showOptions,
    statusNote,
    statusRow,
    unclaimedCollections,
    type KgShowOption,
    type SyncRow,
  } from '$lib/kg/kg-scope';
  import { isTerminalStatus } from '$lib/project-state/memory-status';
  import { chooseScope, resolveScope, scopeSubject, type ScopeChoice } from '$lib/scope';
  import type { KgSyncView } from '$lib/types/launcher';
  import type { AccessMode, KgCollectionAccess, KgNode } from '$lib/types/project-state';

  const project = $derived($selectedProject);
  const allProjects = $derived($projects.projects);

  let choice = $state<ScopeChoice | null>(null);
  const scope = $derived(resolveScope(choice, project?.id));

  // ── Data ──────────────────────────────────────────────────────────────
  // The access levels in the answer are those of the project that asked, so
  // an answer is used only while that project is the selected one.
  let answer = $state<{ projectId: string | null; cols: KgCollectionAccess[] } | null>(null);
  let loadError = $state<string | null>(null);
  let loading = $state(false);
  let counting = $state(false);
  let syncs = $state<Record<string, SyncRow>>({});
  let now = $state(Date.now());
  let loadSeq = 0;

  const collections = $derived(answer && answer.projectId === (project?.id ?? null) ? answer.cols : null);

  async function loadCollections() {
    const projectId = project?.id ?? null;
    const seq = ++loadSeq;
    loading = true;
    try {
      const cols = await invoke<KgCollectionAccess[]>('kg_list_collections', { projectId });
      if (seq !== loadSeq) return;
      answer = { projectId, cols };
      loadError = null;
    } catch (e) {
      if (seq !== loadSeq) return;
      answer = null;
      loadError = e instanceof Error ? e.message : String(e);
    } finally {
      if (seq === loadSeq) loading = false;
    }
  }

  async function loadSync(projectId: string) {
    let row: SyncRow;
    try {
      row = (await invoke<KgSyncView | null>('get_kg_sync_status', { projectId })) ?? null;
    } catch (e) {
      // Shown as "—" (not known), never as "Not synced yet".
      console.warn('[get_kg_sync_status]', e);
      row = undefined;
    }
    syncs[projectId] = row;
    now = Date.now();
  }

  function refresh() {
    void loadCollections();
    for (const p of allProjects) void loadSync(p.id);
  }

  $effect(() => {
    void project?.id;
    untrack(() => void loadCollections());
  });
  const projectIds = $derived(allProjects.map((p) => p.id).join('\n'));
  $effect(() => {
    const ids = projectIds.split('\n').filter(Boolean);
    untrack(() => {
      for (const id of ids) if (!(id in syncs)) void loadSync(id);
    });
  });

  async function refreshCounts() {
    counting = true;
    try {
      await invoke<number>('refresh_collection_counts');
      await loadCollections();
    } catch (e) {
      toast.error(e);
    } finally {
      counting = false;
    }
  }

  // ── Re-sync KG ────────────────────────────────────────────────────────
  let starting = $state<string | null>(null);
  // Syncs asked for on this page: when one ends, the notes on screen are read
  // again. Any other sync only refreshes the numbers, so it never resets the
  // filters of someone who is reading.
  const askedHere = new Set<string>();
  let viewerRev = $state(0);

  async function resync() {
    if (!project) return;
    const id = project.id;
    starting = id;
    askedHere.add(id);
    try {
      await invoke('retry_kg_sync', { projectId: id });
      toast.success('KG sync started');
      await loadSync(id);
    } catch (e) {
      askedHere.delete(id);
      toast.error(e);
    } finally {
      starting = null;
    }
  }

  let unlisten: (() => void) | null = null;
  let destroyed = false;
  onMount(async () => {
    const stop = await listen<KgSyncView>('kg-sync-progress', (e) => {
      const { project_id: id, status } = e.payload;
      syncs[id] = { ...(syncs[id] ?? e.payload), status };
      if (!isTerminalStatus(status)) return;
      if (askedHere.delete(id) && id === project?.id) viewerRev += 1;
      void loadSync(id);
      void loadCollections();
    });
    if (destroyed) stop();
    else unlisten = stop;
  });
  onDestroy(() => {
    destroyed = true;
    unlisten?.();
  });

  // ── This project ──────────────────────────────────────────────────────
  // What is shown belongs to the project it was picked in: after a project
  // switch it is not opened for the new project (review M6: it was, once,
  // before the list picked that project's default).
  let browsing = $state<BrowsedCollection | null>(null);

  const options = $derived(project && collections ? showOptions(collections, project, projectName) : null);
  const current = $derived(options ? currentOption(options, collectionForProject(browsing, project?.id)) : null);
  const activeCollection = $derived(current?.collection?.name ?? null);
  const syncRow = $derived(project ? syncs[project.id] : undefined);
  const syncing = $derived(!!project && (starting === project.id || isSyncing(syncRow)));
  const note = $derived(statusNote(syncRow));

  function projectName(id: string): string {
    return allProjects.find((p) => p.id === id)?.name ?? id;
  }

  function onPick(key: string) {
    if (project) browsing = { projectId: project.id, collection: key };
  }

  // ── All projects ──────────────────────────────────────────────────────
  function openProject(id: string) {
    choice = null;
    browsing = null;
    projects.select(id);
  }

  function openCollection(name: string) {
    choice = null;
    onPick(name);
  }

  // Access modal state
  let modalOpen = $state(false);
  let modalLabel = $state('');
  let modalInitial = $state<AccessMode | null>(null);
  let modalKind = $state<'collection' | 'node' | 'node-bulk'>('collection');
  let modalCollection = $state('');
  let modalNodeId = $state<string | null>(null);
  let modalNodeIds = $state<string[]>([]);

  function onAccessCollection(option: KgShowOption) {
    const c = option.collection;
    if (!project || !c) return;
    modalKind = 'collection';
    modalCollection = c.name;
    modalNodeId = null;
    modalLabel = `${option.label} (${c.name})`;
    // The real owner: "This project only" set from a project that merely
    // reads the collection must not take it away from the one it belongs to.
    modalInitial = {
      mode: 'private',
      project_ids: [],
      owner_project_id: c.owner_project_id ?? project.id,
    };
    modalOpen = true;
  }

  function onShareNode(node: KgNode) {
    if (!project) return;
    modalKind = 'node';
    modalCollection = node.collection;
    modalNodeId = node.id;
    modalNodeIds = [];
    modalLabel = `Node: ${node.title}`;
    modalInitial = { mode: 'private', project_ids: [], owner_project_id: project.id };
    modalOpen = true;
  }

  function onBulkShareNodes(nodeIds: string[]) {
    if (!project || !activeCollection || nodeIds.length === 0) return;
    modalKind = 'node-bulk';
    modalCollection = activeCollection;
    modalNodeId = null;
    modalNodeIds = nodeIds;
    modalLabel = `${nodeIds.length} nodes in ${activeCollection}`;
    modalInitial = { mode: 'private', project_ids: [], owner_project_id: project.id };
    modalOpen = true;
  }

  async function handleSave(mode: AccessMode) {
    if (!project) throw new Error('no project selected');
    if (modalKind === 'collection') {
      await invoke('kg_set_collection_access_mode', {
        req: {
          owner_project_id: mode.owner_project_id ?? project.id,
          collection: modalCollection,
          mode: mode.mode,
          project_ids: mode.project_ids,
        },
      });
      void loadCollections();
    } else if (modalKind === 'node-bulk' && modalNodeIds.length > 0) {
      // Ensure schema first (best effort).
      try {
        await invoke('kg_ensure_node_access_schema', { collection: modalCollection });
      } catch (e) {
        console.warn('[kg_ensure_node_access_schema]', e);
      }
      const result = await invoke<{ succeeded: number; failed: number; failures: { id: string; error: string }[] }>(
        'kg_set_node_access_bulk',
        {
          req: {
            project_id: project.id,
            collection: modalCollection,
            node_ids: modalNodeIds,
            mode: mode.mode,
            project_ids: mode.project_ids,
          },
        },
      );
      if (result.failed > 0) {
        toast.error(`${result.succeeded} updated, ${result.failed} failed (first: ${result.failures[0]?.error ?? 'unknown'})`);
      } else {
        toast.success(`${result.succeeded} node${result.succeeded === 1 ? '' : 's'} updated`);
      }
    } else if (modalNodeId) {
      // Ensure schema first (best effort, ignore "already exists")
      try {
        await invoke('kg_ensure_node_access_schema', { collection: modalCollection });
      } catch (e) {
        console.warn('[kg_ensure_node_access_schema]', e);
      }
      await invoke('kg_set_node_access', {
        req: {
          project_id: project.id,
          collection: modalCollection,
          node_id: modalNodeId,
          mode: mode.mode,
          project_ids: mode.project_ids,
        },
      });
    }
  }

</script>

<svelte:head>
  <title>Knowledge Graph — VCT Launcher</title>
</svelte:head>

<div class="kg-page">
  <header class="kg-pageheader">
    <button class="kg-back" onclick={() => goto('/')}>← Back</button>
    <ScopeTitle page="Knowledge Graph" subject={scopeSubject(scope, project?.name)} />
    <span class="kg-help"><Term key="kg">What is this?</Term></span>
  </header>

  <main class="kg-main">
    <ScopeSwitch
      {project}
      total={allProjects.length}
      value={scope}
      onchange={(s) => (choice = chooseScope(s, project?.id))}
    />
    {#if !project}
      <NoProjectBanner section="only its notes" />
    {/if}
    {#if loadError}
      <p class="kg-error" role="alert">
        The launcher could not read the stored notes: {loadError}
        <button type="button" class="kg-btn" onclick={refresh} disabled={loading}>Try again</button>
      </p>
    {/if}

    {#if scope === 'all' || !project}
      <KgAllProjects
        rows={projectRows(allProjects, collections ?? [], syncs, project?.id ?? null, now)}
        shared={sharedCollections(collections ?? [])}
        unclaimed={unclaimedCollections(collections ?? [])}
        selected={project}
        ready={collections !== null}
        {loading}
        {counting}
        onOpenProject={openProject}
        onOpenCollection={openCollection}
        onRefresh={refresh}
        onRefreshCounts={refreshCounts}
      />
    {:else}
      <div class="kg-status">
        <StatRow stats={statusRow(collections, project.id, syncRow, now)} />
        {#if note}<p class="kg-note" class:err={note.tone === 'error'}>{note.note}</p>{/if}
      </div>
      {#if options && current}
        <CollectionList
          {options}
          {current}
          {onPick}
          onAccess={onAccessCollection}
          onRefresh={refresh}
          {loading}
          onResync={resync}
          {syncing}
        />
        {@const body = optionBody(current)}
        {#if body === 'empty'}
          {@const empty = emptyState(current, project.name, syncing)}
          <div class="kg-empty" role="status" data-testid="kg-empty">
            <strong>{empty.title}</strong>
            <p>{empty.text}</p>
            <button type="button" class="kg-btn go" onclick={resync} disabled={syncing}>
              {syncing ? 'Syncing…' : 'Re-sync KG'}
            </button>
          </div>
        {:else if body === 'denied'}
          <div class="kg-empty" role="status" data-testid="kg-denied">
            <strong>{project.name} has no permission to read this</strong>
            <p>{current.label}. "Access…" above, or the project's Cross-project access section, decides who can read it.</p>
          </div>
        {:else if activeCollection}
          {#key `${project.id}|${activeCollection}|${viewerRev}`}
            <CollectionViewer
              projectId={project.id}
              collection={activeCollection}
              {projectName}
              onShareNode={onShareNode}
              onBulkShareNodes={onBulkShareNodes}
            />
          {/key}
        {/if}
      {:else if !loadError}
        <p class="kg-loading">Loading…</p>
      {/if}
    {/if}
  </main>

  {#if modalOpen}
    <AccessModal
      targetLabel={modalLabel}
      initial={modalInitial}
      notice={accessNoticeFor(modalKind)}
      onSave={handleSave}
      onClose={() => (modalOpen = false)}
    />
  {/if}
</div>

<Toast />

<style>
  .kg-page { min-height: 100vh; background: var(--color-bg, #0e0e16); color: var(--color-light, #e8e8ee); display: flex; flex-direction: column; }
  .kg-pageheader {
    display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px;
    padding: 14px 24px 10px;
  }
  .kg-back {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1);
    color: inherit; padding: 4px 10px; border-radius: 4px; cursor: pointer; font-size: 12px;
  }
  .kg-help { font-size: 12px; color: var(--color-mid); }
  .kg-main { flex: 1; min-width: 0; min-height: 0; padding: 4px 24px 24px; display: flex; flex-direction: column; gap: 12px; }
  .kg-main :global(.np-banner) { margin: 0; flex-wrap: wrap; }
  /* StatRow brings its own bottom margin. */
  .kg-status { margin-bottom: -14px; }
  .kg-note { margin: 0 0 14px; font-size: 12.5px; line-height: 1.5; color: var(--color-mid); overflow-wrap: anywhere; }
  .kg-note.err, .kg-error { color: #ff9aa6; }
  .kg-error { margin: 0; font-size: 13px; overflow-wrap: anywhere; }
  .kg-loading { color: var(--color-mid); padding: 40px; text-align: center; }
  .kg-empty {
    display: flex; flex-direction: column; align-items: center; gap: 12px;
    padding: 30px 18px; text-align: center;
    border: 1px solid var(--color-border); border-radius: 12px; background: rgba(255,255,255,0.03);
  }
  .kg-empty strong { font-size: 16px; overflow-wrap: anywhere; }
  .kg-empty p { margin: 0; max-width: 520px; font-size: 13px; line-height: 1.5; color: var(--color-mid); }
  .kg-btn {
    padding: 7px 14px; border-radius: 8px; border: 1px solid rgba(255,255,255,0.12);
    background: rgba(255,255,255,0.06); color: inherit; font: inherit; font-size: 13px; cursor: pointer;
  }
  .kg-btn.go { background: var(--color-teal); border-color: var(--color-teal); color: var(--color-bg); font-weight: 700; }
  .kg-btn:disabled { opacity: 0.5; cursor: default; }
  .kg-btn:focus-visible, .kg-back:focus-visible { outline: 2px solid var(--color-teal); outline-offset: 2px; }
  @media (max-width: 480px) {
    .kg-pageheader { padding: 12px 14px 8px; }
    .kg-main { padding: 4px 14px 20px; }
    /* Two columns cut "Not synced yet". */
    .kg-status :global(.stat-row) { grid-template-columns: minmax(0, 1fr); gap: 8px; }
  }
</style>
