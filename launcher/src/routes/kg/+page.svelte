<script lang="ts">
  // Knowledge Graph page (approved GUI mockup, 2026-12-04): the collection
  // picker on top, then every note of that collection with always-visible
  // filters and five views (Kanban / List / Table / Timeline / Graph). The
  // access dialogs (collection, one note, many notes) are owned here.
  import { selectedProject, projects } from '$lib/stores/projects';
  import { goto } from '$app/navigation';
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import Toast from '$lib/components/Toast.svelte';
  import Term from '$lib/components/Term.svelte';
  import NoProjectBanner from '$lib/components/NoProjectBanner.svelte';
  import CollectionList from '$lib/kg/CollectionList.svelte';
  import CollectionViewer from '$lib/kg/CollectionViewer.svelte';
  import KgAccessDialog from '$lib/kg/KgAccessDialog.svelte';
  import type { KgAccessChange, KgAccessTarget } from '$lib/kg/kg-access';
  import { accessNoticeFor } from '$lib/kg/node-access-notice';
  import { collectionForProject, type BrowsedCollection } from '$lib/kg/kg-view';
  import type { KgNode } from '$lib/types/project-state';

  // The collection being browsed belongs to the project it was picked in:
  // after a project switch it is not opened for the new project (review M6:
  // it was, once, before the list picked that project's default).
  let browsing = $state<BrowsedCollection | null>(null);

  // What the access dialog was opened on, and for which project: both stay
  // fixed until it is closed.
  let access = $state<{ target: KgAccessTarget; projectId: string } | null>(null);

  const project = $derived($selectedProject);
  const activeCollection = $derived(collectionForProject(browsing, project?.id));

  function projectName(id: string): string {
    return $projects.projects.find((p) => p.id === id)?.name ?? id;
  }

  function onBrowse(c: string) {
    if (project) browsing = { projectId: project.id, collection: c };
  }

  function openAccess(target: KgAccessTarget) {
    if (project) access = { target, projectId: project.id };
  }

  function onAccessCollection(collection: string) {
    openAccess({ kind: 'collection', collection, label: collection });
  }

  function onShareNode(node: KgNode) {
    openAccess({ kind: 'node', collection: node.collection, nodeId: node.id, label: `Note: ${node.title}` });
  }

  function onBulkShareNodes(nodeIds: string[]) {
    if (!activeCollection || nodeIds.length === 0) return;
    openAccess({
      kind: 'node-bulk',
      collection: activeCollection,
      nodeIds,
      label: `${nodeIds.length} notes in ${activeCollection}`,
    });
  }

  /** Writes to the target the dialog was opened on: every value comes from
   *  the arguments, nothing is read from the page after an await. */
  async function saveAccess(target: KgAccessTarget, projectId: string, change: KgAccessChange) {
    if ('changes' in change) {
      await invoke('kg_set_collection_access_mode', {
        req: {
          owner_project_id: projectId,
          collection: target.collection,
          mode: 'changes',
          changes: change.changes,
        },
      });
      return;
    }
    // Ensure schema first (best effort).
    try {
      await invoke('kg_ensure_node_access_schema', { collection: target.collection });
    } catch (e) {
      console.warn('[kg_ensure_node_access_schema]', e);
    }
    const req = { project_id: projectId, collection: target.collection, ...change };
    if (target.kind === 'node') {
      await invoke('kg_set_node_access', { req: { ...req, node_id: target.nodeId } });
    } else if (target.kind === 'node-bulk') {
      const result = await invoke<{ succeeded: number; failed: number; failures: { id: string; error: string }[] }>(
        'kg_set_node_access_bulk',
        { req: { ...req, node_ids: target.nodeIds } },
      );
      if (result.failed !== 0) {
        throw new Error(
          `${result.succeeded} updated, ${result.failed} failed (first: ${result.failures[0]?.error ?? 'unknown'})`,
        );
      }
    }
  }
</script>

<svelte:head>
  <title>Knowledge Graph — VCT Launcher</title>
</svelte:head>

<div class="kg-page">
  <header class="kg-pageheader">
    <button class="kg-back" onclick={() => goto('/')}>← Back</button>
    <h1><Term key="kg">Knowledge Graph</Term></h1>
    {#if project}
      <span class="kg-project">acting as <code>{project.name}</code></span>
    {:else}
      <span class="kg-warn">No project selected — select one to manage access settings.</span>
    {/if}
  </header>

  <main class="kg-main">
    {#if !project}
      <NoProjectBanner section="this project's Knowledge Graph" />
    {:else}
      {#key project.id}
        <CollectionList
          projectId={project.id}
          selected={activeCollection}
          onBrowse={onBrowse}
          onAccess={onAccessCollection}
        />
        {#if activeCollection}
          {#key activeCollection}
            <CollectionViewer
              projectId={project.id}
              collection={activeCollection}
              {projectName}
              onShareNode={onShareNode}
              onBulkShareNodes={onBulkShareNodes}
            />
          {/key}
        {:else}
          <p class="kg-empty">Pick a collection above to see its notes.</p>
        {/if}
      {/key}
    {/if}
  </main>

  {#if access}
    {@const { target, projectId } = access}
    <KgAccessDialog
      {target}
      actingId={projectId}
      projects={$projects.projects}
      notice={accessNoticeFor(target.kind)}
      onSave={(change) => saveAccess(target, projectId, change)}
      onClose={() => (access = null)}
    />
  {/if}
</div>

<Toast />

<style>
  .kg-page { min-height: 100vh; background: var(--color-bg, #0e0e16); color: var(--color-light, #e8e8ee); display: flex; flex-direction: column; }
  .kg-pageheader {
    display: flex; align-items: center; gap: 12px;
    padding: 14px 24px 10px;
  }
  .kg-pageheader h1 { font-size: 22px; margin: 0; }
  .kg-back {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1);
    color: inherit; padding: 4px 10px; border-radius: 4px; cursor: pointer; font-size: 12px;
  }
  .kg-project { color: #888; font-size: 12px; }
  .kg-project code { color: #c4b3ff; font-family: ui-monospace, monospace; }
  .kg-warn { color: #fa8; font-size: 12px; }
  .kg-main { flex: 1; min-height: 0; padding: 4px 24px 24px; display: flex; flex-direction: column; gap: 12px; }
  .kg-empty { color: #888; padding: 40px; text-align: center; }
</style>
