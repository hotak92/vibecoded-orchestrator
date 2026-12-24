<script lang="ts">
  // Code Graph page. The switch at the top ("This project | All projects",
  // rule in `$lib/scope`) picks between the selected project's own code graph
  // (`CodegraphProjectView`) and one entry per project, the ones never built
  // included (`CodegraphAllProjects`). This page owns the data and the
  // actions both views share; the decisions are the pure functions in
  // `$lib/codegraph/codegraph-scope.ts`.
  //
  // A force-directed graph of every entity was considered and rejected: it
  // doesn't scale past a few hundred nodes and doesn't answer the question
  // users actually have ("which projects have a code graph and how big is
  // each one").
  //
  // Sources: codegraph_list_projects (one row per <prefix>_Code* class group
  // with the five counts pre-aggregated in Rust) and the stored build row of
  // each registered project, kept current by `code-graph-build-progress`.

  import { onDestroy, onMount, untrack } from 'svelte';
  import { goto } from '$app/navigation';
  import { invoke, listen } from '$lib/tauri';
  import { selectedProject, projects } from '$lib/stores/projects';
  import { toast } from '$lib/stores/toast';
  import Toast from '$lib/components/Toast.svelte';
  import CodeGraphReanalysisModal from '$lib/components/CodeGraphReanalysisModal.svelte';
  import ScopeSwitch from '$lib/layout/ScopeSwitch.svelte';
  import ScopeTitle from '$lib/layout/ScopeTitle.svelte';
  import { chooseScope, resolveScope, scopeSubject, type ScopeChoice } from '$lib/scope';
  import { reanalyzeActivityId, restoreMounted } from '$lib/activity/minimized-runs';
  import { isTerminalStatus } from '$lib/project-state/memory-status';
  import type { CodeGraphBuildView } from '$lib/types/launcher';
  import type { ProjectRef } from '$lib/types/project-state';
  import CodegraphAccessDialog from '$lib/codegraph/CodegraphAccessDialog.svelte';
  import CodegraphAllProjects from '$lib/codegraph/CodegraphAllProjects.svelte';
  import CodegraphProjectView from '$lib/codegraph/CodegraphProjectView.svelte';
  import { mergeCodegraphRows } from '$lib/codegraph/codegraph-scope';
  import {
    EMPTY_CODEGRAPH_FILTERS,
    type CodegraphFilters,
    type CodegraphProjectSummary,
    type CodegraphViewId,
  } from '$lib/codegraph/codegraph-view';

  const acting = $derived($selectedProject);
  const registered = $derived($projects.projects);

  let choice = $state<ScopeChoice | null>(null);
  // It belongs to the project it was made for: coming back to that project
  // later opens on "This project" again.
  $effect.pre(() => {
    if (choice && choice.projectId !== acting?.id) choice = null;
  });
  const scope = $derived(resolveScope(choice, acting?.id));

  // Kept here so they survive a look at the other scope.
  let filters = $state<CodegraphFilters>({ ...EMPTY_CODEGRAPH_FILTERS });
  let view = $state<CodegraphViewId>('cards');

  // The access levels in the answer are those of the project that asked, so
  // an answer is used only while that project is the selected one.
  let answer = $state<{ projectId: string | null; list: CodegraphProjectSummary[] } | null>(null);
  /** Null until the list was read for this project: "no code graph" is
   *  never said before that. */
  const summaries = $derived(answer && answer.projectId === (acting?.id ?? null) ? answer.list : null);
  let listError = $state<string | null>(null);
  let loading = $state(false);
  let listSeq = 0;

  /** Stored build row per project id; a missing key = not known. */
  let builds = $state<Record<string, CodeGraphBuildView | null>>({});
  let buildsError = $state<string | null>(null);

  // v0.2.105 lazy-load counts: "Refresh counts" live-counts every
  // collection once (a page load only counts the acting project's own
  // codegraph and the ones it can read).
  let counting = $state(false);
  let starting = $state<ReadonlySet<string>>(new Set());
  /** Bumped to make "This project" read its settings and grants again. */
  let revision = $state(0);

  let accessFor = $state<ProjectRef | null>(null);
  let reanalysis = $state<{ projectId: string; identity: string } | null>(null);

  const rows = $derived(summaries ? mergeCodegraphRows(summaries, registered) : null);

  const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

  async function loadList() {
    const projectId = acting?.id ?? null;
    const seq = ++listSeq;
    loading = true;
    try {
      // v0.2.16 (W4 / 0.11): pass include_untracked_projects=false so
      // the dashboard hides collections whose prefix doesn't map to a
      // currently-tracked project (data from since-deleted projects
      // stays in Weaviate but isn't visually cluttering this view).
      // Preferences → Untracked Weaviate collections (advanced) surfaces
      // the full inventory.
      const list = await invoke<CodegraphProjectSummary[]>('codegraph_list_projects', {
        projectId,
        includeUntrackedProjects: false,
      });
      if (seq !== listSeq) return;
      answer = { projectId, list };
      listError = null;
    } catch (e) {
      if (seq === listSeq) listError = message(e);
    } finally {
      if (seq === listSeq) loading = false;
    }
  }

  /** Reads one stored build row; returns the error text, if any. */
  async function loadBuild(projectId: string): Promise<string | null> {
    try {
      const row = await invoke<CodeGraphBuildView | null>('get_code_graph_build_status', { projectId });
      builds[projectId] = row ?? null;
      return null;
    } catch (e) {
      return message(e);
    }
  }

  async function loadBuilds(ids: readonly string[]) {
    const errors = await Promise.all(ids.map(loadBuild));
    buildsError = errors.find((e) => e !== null) ?? null;
  }

  function refresh() {
    void loadList();
    void loadBuilds(registered.map((p) => p.id));
    revision += 1;
  }

  // The access levels and the live counts are the selected project's.
  const actingId = $derived(acting?.id ?? null);
  $effect(() => {
    void actingId;
    untrack(() => void loadList());
  });

  // Joined, so a store update that leaves the projects as they are (the
  // store replaces its array on every load) reads nothing again.
  const registeredIds = $derived(registered.map((p) => p.id).join('\n'));
  $effect(() => {
    const ids = registeredIds === '' ? [] : registeredIds.split('\n');
    untrack(() => void loadBuilds(ids));
  });

  let unlisten: (() => void) | null = null;
  let destroyed = false;
  onMount(async () => {
    const stop = await listen<CodeGraphBuildView>('code-graph-build-progress', (e) => {
      const { project_id: id, status } = e.payload;
      builds[id] = { ...(builds[id] ?? e.payload), status };
      // The event carries no times and no counts: both are read again.
      if (isTerminalStatus(status)) {
        void loadBuild(id);
        void loadList();
      }
    });
    if (destroyed) stop();
    else unlisten = stop;
  });
  onDestroy(() => {
    destroyed = true;
    unlisten?.();
  });

  async function refreshCounts() {
    counting = true;
    try {
      await invoke<number>('refresh_collection_counts');
      await loadList();
    } catch (e) {
      toast.error(e);
    } finally {
      counting = false;
    }
  }

  /** The project page's "Re-build code graph": same command, and a toast
   *  that names the project (here it need not be the selected one). */
  async function build(project: ProjectRef) {
    if (starting.has(project.id)) return;
    starting = new Set(starting).add(project.id);
    try {
      await invoke('rebuild_code_graph', { projectId: project.id });
      toast.success(`Code graph rebuild started for ${project.name}`);
      // The command stored the build as queued; its first event comes later.
      await loadBuild(project.id);
    } catch (e) {
      toast.error(e);
    } finally {
      const next = new Set(starting);
      next.delete(project.id);
      starting = next;
    }
  }

  function reanalyze(projectId: string, identity: string) {
    // A dialog of this project that was put away ("Run in background") comes
    // back instead of a second one being opened.
    if (restoreMounted(reanalyzeActivityId(projectId))) return;
    reanalysis = { projectId, identity };
  }

  function open(id: string) {
    // The choice too: on the project that is already selected, selecting it
    // again would leave "All projects" on screen.
    choice = null;
    projects.select(id);
  }
</script>

<svelte:head>
  <title>Code Graph — VCT Launcher</title>
</svelte:head>

<Toast />

<div class="cg-page">
  <header class="cg-header">
    <button type="button" class="cg-btn" onclick={() => goto('/')}>← Back</button>
    <div class="cg-title"><ScopeTitle page="Code Graph" subject={scopeSubject(scope, acting?.name)} /></div>
    {#if scope === 'all'}
      <button
        type="button"
        class="cg-btn"
        onclick={refreshCounts}
        disabled={counting}
        title="Count every collection once and refresh the cached counts — this loads every collection on this machine into Weaviate's memory (a page load only counts the selected project's own and granted code graphs)"
      >
        {counting ? 'Counting…' : 'Refresh counts'}
      </button>
    {/if}
    <button type="button" class="cg-btn" onclick={refresh} disabled={loading}>
      {loading ? 'Loading…' : 'Refresh'}
    </button>
  </header>

  <div class="cg-switch">
    <ScopeSwitch
      project={acting}
      total={registered.length > 0 ? registered.length : null}
      value={scope}
      onchange={(s) => (choice = chooseScope(s, acting?.id))}
    />
  </div>

  {#if listError}
    <p class="cg-error" role="alert" data-testid="cg-list-error">
      The list of code graphs could not be read{summaries ? ', the numbers below can be old' : ''}: {listError}
    </p>
  {/if}
  {#if buildsError}
    <p class="cg-error" role="alert">The build status could not be read: {buildsError}</p>
  {/if}

  {#if scope === 'project' && acting}
    {@const project = acting}
    <CodegraphProjectView
      {project}
      {summaries}
      build={builds[project.id]}
      starting={starting.has(project.id)}
      {revision}
      onBuild={() => void build(project)}
      onReanalyze={(identity) => reanalyze(project.id, identity)}
      onAssign={() => (accessFor = project)}
    />
  {:else if !rows}
    {#if !listError}<p class="cg-empty" role="status">Loading…</p>{/if}
  {:else if rows.length === 0}
    <div class="cg-empty">
      <p>No projects yet. Add one to build its code graph.</p>
      <button type="button" class="cg-btn" onclick={() => goto('/projects')}>Go to Projects</button>
    </div>
  {:else}
    <CodegraphAllProjects
      {rows}
      {builds}
      {starting}
      hasSelected={!!acting}
      bind:filters
      bind:view
      onOpen={open}
      onBuild={(p) => void build(p)}
      onAssign={(p) => (accessFor = p)}
    />
  {/if}
</div>

{#if accessFor}
  <CodegraphAccessDialog
    owner={accessFor}
    projects={registered}
    onClose={() => (accessFor = null)}
    onSaved={() => {
      revision += 1;
      void loadList();
    }}
  />
{/if}

<!-- Outside the scopes: switching view or project must not drop the dialog
     of a walk that is running. -->
{#if reanalysis}
  {#key reanalysis.projectId}
    <CodeGraphReanalysisModal
      projectId={reanalysis.projectId}
      projectName={reanalysis.identity}
      language={null}
      onClose={() => {
        reanalysis = null;
        void loadList();
      }}
    />
  {/key}
{/if}

<style>
  .cg-page { max-width: 1600px; margin: 0 auto; padding: 24px; }
  .cg-header { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin-bottom: 14px; }
  .cg-title { flex: 1 1 240px; min-width: 0; }
  .cg-switch { margin-bottom: 18px; }
  .cg-btn {
    padding: 6px 12px; border-radius: 8px; cursor: pointer;
    background: rgba(255, 255, 255, 0.06); border: 1px solid rgba(255, 255, 255, 0.12);
    color: inherit; font: inherit; font-size: 13px;
  }
  .cg-btn:hover:not(:disabled) { background: rgba(255, 255, 255, 0.1); }
  .cg-btn:disabled { opacity: 0.5; cursor: default; }
  .cg-btn:focus-visible { outline: 2px solid var(--color-teal); outline-offset: 2px; }
  .cg-empty { padding: 40px 16px; text-align: center; color: var(--color-mid); }
  .cg-error {
    margin: 0 0 14px; padding: 10px 12px; border-radius: 8px;
    border: 1px solid rgba(255, 93, 115, 0.35); background: rgba(255, 93, 115, 0.1);
    color: #ff9aa6; font-size: 13px; overflow-wrap: anywhere;
  }
  @media (max-width: 480px) {
    .cg-page { padding: 16px; }
  }
</style>
