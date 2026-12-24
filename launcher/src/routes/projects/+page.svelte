<script lang="ts">
  // Projects list — top-level page that just enumerates every registered
  // project as a clickable card. Used as the canonical Back target from
  // per-project routes (`/project/[id]/...`) and from cross-project
  // dashboards like `/kg` and `/codegraph`. The home page (`/`) renders
  // the module catalog, not a project list — they're different concepts
  // (modules = "what tools are installed" vs projects = "which workspaces
  // do they manage"). The per-project Back button targets this page so
  // users land somewhere meaningful instead of the module catalog.

  import LoadError from '$lib/components/LoadError.svelte';
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { projects, selectedProject } from '$lib/stores/projects';
  import { toast } from '$lib/stores/toast';
  import { ui } from '$lib/stores/ui';
  import { invoke, tauriAvailable } from '$lib/tauri';
  import Toast from '$lib/components/Toast.svelte';
  import ProjectCard from '$lib/components/ProjectCard.svelte';
  // v0.2.106: the ONE shared Remove flow — opened from each card's Remove
  // button. Rendered once at page level, so there is exactly one dialog no
  // matter how many cards are on screen.
  import ProjectRemoveFlow from '$lib/components/ProjectRemoveFlow.svelte';
  import type { RemoveTarget } from '$lib/components/ProjectRemoveFlow.svelte';
  import UpdateAllProjectsModal from '$lib/components/UpdateAllProjectsModal.svelte';
  import { restoreMounted } from '$lib/activity/minimized-runs';
  import { UPDATE_ALL_ACTIVITY_ID } from '$lib/components/update-all-progress';
  import BulkImportProjectsModal from '$lib/components/BulkImportProjectsModal.svelte';
  import {
    buildFolderMissingMap,
    type ProjectFolderFlag,
  } from '$lib/project-folder-health';
  // v0.2.92 WP-D (GUI half): per-project bundle-staleness chip + the count
  // surfaced when an orchestrator update completes.
  import BundleStalenessChip from '$lib/components/BundleStalenessChip.svelte';
  import UncheckedProjectsNotice from '$lib/components/UncheckedProjectsNotice.svelte';
  import {
    summaryLine,
    uncheckedNotice,
    createCensusController,
    type CensusView,
  } from '$lib/bundle-staleness';
  import type { BundleStalenessCensus } from '$lib/types/launcher';
  import { updater } from '$lib/stores/updater';
  import { externalUpdateAllRuns } from '$lib/stores/bundle-runs';
  import { projectSetup } from '$lib/stores/project-setup';
  import { projectSettingsUrl } from '$lib/project-tabs';
  import { isRemovableProject } from '$lib/unregister-escape';
  import ViewSwitcher from '$lib/layout/ViewSwitcher.svelte';
  import type { ViewIcon } from '$lib/layout/view-icons';
  import {
    BUNDLE_FILTER_OPTIONS,
    EMPTY_FILTERS,
    filterProjects,
    filtersActive,
    hostLabel,
    hostOptions,
    loadViewMode,
    saveViewMode,
    type ProjectListFilters,
    type ProjectsViewMode,
  } from '$lib/projects-list';

  // Declared BEFORE the effects below on purpose: `projects.load()` flips the
  // store to `loading` synchronously, so the projects-set effect's first
  // settled observation is the loaded list (its baseline), not an empty
  // pre-load list that would read as "projects were added" and cost a
  // second census on every mount.
  onMount(() => {
    void projects.load();
    void loadFolderHealth();
    void censusCtl.load();
  });

  const store = $derived($projects);
  const active = $derived($selectedProject);

  // 0.2.x backlog #4 (2026-05-10): "Update all" modal state. Driven by
  // a $state boolean — see UpdateAllProjectsModal for the lifecycle.
  let updateAllOpen = $state(false);
  // "Add several": find the projects under a parent folder and add the ticked
  // ones. New rows and bundles reach the census through the effects below.
  let bulkImportOpen = $state(false);

  // v0.2.49 Phase 6 S-4 — boot-probe verdict per project. Populated on
  // mount via `read_project_folder_missing_flags`. The boot probe itself
  // runs once per launcher boot in lib.rs setup, so this is just a
  // cheap one-shot read; we don't poll. Soft-fail: when the command
  // is unavailable (CLI / pre-v0.2.49 launcher) we render every card
  // as healthy and skip the banner.
  let folderMissingMap = $state<Record<string, boolean>>({});

  async function loadFolderHealth() {
    if (!tauriAvailable()) return;
    try {
      const flags = await invoke<ProjectFolderFlag[]>('read_project_folder_missing_flags');
      folderMissingMap = buildFolderMissingMap(flags);
    } catch {
      // Soft-fail: no banner is correct fallback when the command
      // is missing or the DB read fails. The eprintln side of the
      // probe will surface the issue server-side.
      folderMissingMap = {};
    }
  }

  // ─── Bundle-staleness census (v0.2.92 WP-D) ────────────────────────
  //
  // Updating the ORCHESTRATOR does not update the bundles installed into
  // each project — that gap is exactly what let 12 of one user's 13
  // projects sit on June bundles while the launcher said "up to date".
  // So the census is re-taken after EVERY action that changes a bundle:
  // page mount, an orchestrator update completing (the moment the gap is
  // created), "Update all" finishing (success, partial or failed), the
  // Refresh button, a project added or removed from any surface, a new
  // project's background bundle install finishing, and — since v0.2.101 —
  // a per-row Update on this page finishing (see `runRowUpdate`). A
  // per-project "Update bundle" on /project/[id]/settings is still a
  // different route: coming back here re-mounts this page and the mount
  // census covers it.
  //
  // Every trigger — and the rule that an OLDER census response never
  // overwrites a newer one — lives in `createCensusController`, where each
  // is unit-tested. This page only feeds it and renders its view.
  //
  // `null` census means "not determined" — never "all fine". The helpers in
  // `$lib/bundle-staleness` hold that distinction; this page just renders
  // whatever they return. `attempted` stays false until the FIRST census
  // resolves, so "not yet asked" never renders as "asked and could not
  // tell". `postUpdateNotice` promotes the summary to a call-out from the
  // completion of an orchestrator update, because that is the moment the
  // projects fell behind.
  const censusCtl = createCensusController({
    fetchCensus: () => invoke<BundleStalenessCensus>('bundle_staleness_census'),
    onChange: (v) => (censusView = v),
    enabled: tauriAvailable,
  });
  let censusView = $state<CensusView>(censusCtl.view());

  // Falling edge of the orchestrator updater only — the controller holds
  // the previous tick, so the naive `!updating` form (true on every tick →
  // a subprocess poll loop) cannot creep back in here.
  const upd = $derived($updater);
  $effect(() => {
    censusCtl.updaterTick(upd.updating);
  });

  // Adds and deletes happen from the MenuBar project selector while this
  // page is mounted. The controller fires only when the SET of ids changes.
  $effect(() => {
    censusCtl.projectsChanged(
      store.projects.map((p) => p.id),
      store.loading,
    );
  });

  // A new project's bundle is installed by a detached background phase
  // AFTER `create_project_v2` returns; its row only becomes readable when
  // that phase reaches a terminal status.
  const setup = $derived($projectSetup.active);
  $effect(() => {
    censusCtl.setupObserved(setup);
  });

  // An "Update all" run finished from the post-orchestrator-update prompt
  // (mounted in the layout) changes bundles like the page's own run does.
  // The first observation is the baseline (the mount census covers it).
  let seenExternalRuns: number | null = null;
  $effect(() => {
    const n = $externalUpdateAllRuns;
    if (seenExternalRuns !== null && n !== seenExternalRuns) {
      void censusCtl.updateAllFinished('completed');
    }
    seenExternalRuns = n;
  });

  function refreshAll() {
    void projects.load();
    void censusCtl.refresh();
  }

  const census = $derived(censusView.census);
  const censusSummary = $derived(summaryLine(census));
  // Projects the census could not check (or a census that could not run):
  // told in plain words with "Check again", never folded into the summary.
  const unchecked = $derived(uncheckedNotice(census));
  const staleCount = $derived(census?.determined ? (census.summary?.stale ?? 0) : 0);

  // v0.2.103 (owner ruling 2026-10-15, reversing the v0.2.101 P299-C3
  // routing): a plain project open — the card body — lands on the
  // PROJECT page `/project/<id>` (its default tab), never on settings.
  // The v0.2.101 routing sent every card click to
  // `/project/<id>/settings`, which the owner found neither expected nor
  // wanted (and which stuck on "Loading…" while the v0.2.102 Settings-tab
  // render bug was live). The explicit ⚙ Settings row action opens the
  // Settings section through `openSettings` below.
  function open(id: string) {
    projects.select(id);
    goto(`/project/${id}`);
  }

  // The EXPLICIT settings entry point (the per-row ⚙ Settings button) —
  // the only projects-list click that lands on the project's Settings
  // section (`/project/<id>?section=settings`; the old
  // `/project/<id>/settings` URL redirects there too).
  function openSettings(id: string) {
    projects.select(id);
    goto(projectSettingsUrl(id));
  }

  // ─── List view: filters + table / cards switch (GUI redesign 2026-12-04)
  // The rules are pure in `$lib/projects-list` (unit-tested); the bundle
  // filter reads the same `chipFor` verdict the chip shows.
  let view = $state<ProjectsViewMode>(loadViewMode(typeof localStorage === 'undefined' ? null : localStorage));
  let filters = $state<ProjectListFilters>({ ...EMPTY_FILTERS });
  const shown = $derived(filterProjects(store.projects, filters, census));
  const hosts = $derived(hostOptions(store.projects));

  // The shared view switcher (icons with their name on hover).
  const PROJECT_VIEWS: { id: ProjectsViewMode; label: string; icon: ViewIcon; hint: string }[] = [
    { id: 'table', label: 'List', icon: 'list', hint: 'List: one project per row' },
    { id: 'cards', label: 'Cards', icon: 'cards', hint: 'Cards: one tile per project' },
  ];

  function setView(mode: ProjectsViewMode) {
    view = mode;
    saveViewMode(typeof localStorage === 'undefined' ? null : localStorage, mode);
  }

  function clearFilters() {
    filters = { ...EMPTY_FILTERS };
  }

  // ─── Per-row bundle update (v0.2.101, P299-C4) ─────────────────────────
  //
  // The per-project Update row action, rebuilt on the ONE existing engine:
  // `projects.update(id)` in the store — the same call the per-project
  // Settings page's "Update bundle" button makes, which invokes
  // `update_project_v2` (projects_v2.rs → the single `run_install_bundle_core`
  // spawn, serialized per project folder by `single_flight::bundle_engine_turn`).
  // No direct invoke here on purpose: the store owns the summary toast,
  // the warning-severity routing and the store-row refresh, and a second
  // call-site would fork that logic.
  //
  // Busy state: `updatingId` is the page's one running-row marker. While an
  // update runs, every row's Update button AND the header "Update all" are
  // disabled — consistent with the existing flows (SettingsTab locks its
  // button while in flight; UpdateAllProjectsModal blocks the page behind a
  // non-dismissable overlay while it runs). The engine is 5–15 s, so the
  // button itself shows the busy label.
  let updatingId = $state<string | null>(null);

  // ─── Remove project (v0.2.106, shared flow) ────────────────────────────
  //
  // The card's Remove button only opens the ONE shared confirm flow
  // (ProjectRemoveFlow) — it never unregisters on its own. The flow clears
  // `removingProject` itself on No / completion; the store update it
  // performs on success makes the projects-set effect above re-take the
  // census, so a removed project's chip cannot linger.
  let removingProject = $state<RemoveTarget | null>(null);

  async function runRowUpdate(id: string) {
    if (updatingId !== null) return;
    updatingId = id;
    try {
      await projects.update(id);
    } catch (e) {
      // Hard env failure (project not in DB, folder gone) — the invoke
      // threw. Soft-fail conditions flow through result.warnings and are
      // toasted by the store; this mirrors SettingsTab's catch.
      toast.error(`Update bundle failed: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      updatingId = null;
      // A row Update changes bundle state exactly like "Update all" does,
      // so the census is re-taken — the trigger list in the comment above
      // the controller is the promise, and this action is now on it.
      void censusCtl.refresh();
    }
  }
</script>

<svelte:head>
  <title>Projects — VCT Launcher</title>
</svelte:head>

<Toast />
<!-- `onFinished` fires when a run reaches its done phase (success, partial or
     failure) and never for a dialog cancelled before running: a run changes
     bundle state, so the census on this page is re-taken. -->
<UpdateAllProjectsModal bind:open={updateAllOpen} onFinished={censusCtl.updateAllFinished} />
<BulkImportProjectsModal bind:open={bulkImportOpen} />

<div class="pl-page">
  <div class="pl-mascot" aria-hidden="true">
    <img src="/mascot/projects.webp" alt="" width="112" height="112" />
  </div>
  <header class="pl-header">
    <button class="pl-back" onclick={() => goto('/')}>← Home</button>
    <h1>Projects</h1>
    <button class="pl-add" onclick={() => ui.openCreateProject()}>
      + Add Project
    </button>
    <button
      class="pl-add"
      data-testid="projects-add-several"
      onclick={() => (bulkImportOpen = true)}
      title="Find the projects inside a folder and add the ones you choose"
    >
      + Add several…
    </button>
    <!-- Refreshes the project list AND re-takes the bundle census: a
         Refresh that left the chips as they were would repeat the stale
         "Bundle stale" lie this button is the user's remedy for. -->
    <button
      class="pl-refresh"
      onclick={refreshAll}
      disabled={store.loading}
      title="Reload the project list and re-check every project's bundle"
    >
      {store.loading ? 'Loading…' : 'Refresh'}
    </button>
    <!-- 0.2.x backlog #4: "Update all". Sequential iteration; the modal
         shows per-project status. The header's primary action (GUI
         redesign 2026-12-04), with the stale count when the census proved
         some. Disabled when no projects are registered (nothing to update),
         and — v0.2.101 — while a per-row Update is in flight (one engine
         turn at a time from this page; the row button shows the busy
         state). -->
    <button
      class="pl-update-all"
      onclick={() => {
        // A run that was put away ("Run in background") comes back.
        if (!restoreMounted(UPDATE_ALL_ACTIVITY_ID)) updateAllOpen = true;
      }}
      disabled={store.loading || store.projects.length === 0 || updatingId !== null}
      title="Re-run bundle install on every registered project, sequentially"
    >
      ⟳ Update all
      {#if staleCount > 0}<span class="pl-update-all-count">{staleCount} stale</span>{/if}
    </button>
  </header>

  <!-- v0.2.92 WP-D: population-level bundle-staleness line — what the
       census PROVED (current / stale). Promoted to a call-out right after
       an orchestrator update completes, because that is when the projects
       fell behind the orchestrator. Informational only — the remedy for
       stale bundles is the user choosing "Update all". Projects the census
       could NOT check get their own plain-words notice below.
       `role="status"` makes the re-taken summary reach a screen reader
       politely; `aria-busy` marks the shown figures as about to change. -->
  {#if censusView.attempted}
    {#if censusSummary || censusView.postUpdateNotice}
      <div
        class="pl-census"
        class:notice={censusView.postUpdateNotice}
        class:attention={staleCount > 0}
        data-testid="bundle-census-summary"
        role="status"
        aria-busy={censusView.checking}
      >
        {#if censusView.postUpdateNotice}
          <strong>Orchestrator updated.</strong>
          Project bundles are not updated with it.
        {/if}
        {#if censusSummary}<span>{censusSummary}</span>{/if}
        {#if staleCount > 0}
          <span class="pl-census-remedy">Use “Update all” to bring them forward.</span>
        {/if}
        {#if censusView.checking}
          <span class="pl-census-checking">Re-checking…</span>
        {/if}
        {#if censusView.postUpdateNotice}
          <button class="pl-census-dismiss" onclick={censusCtl.dismissNotice}>
            Dismiss
          </button>
        {/if}
      </div>
    {/if}
    {#if unchecked}
      <!-- "Check again" re-runs the same census + list reload as Refresh. -->
      <UncheckedProjectsNotice
        notice={unchecked}
        checking={censusView.checking || store.loading}
        onCheckAgain={refreshAll}
      />
    {/if}
  {:else if censusView.checking}
    <!-- First census still running: say so, rather than rendering nothing
         (or, worse, "couldn't check" for a question not yet answered). -->
    <div class="pl-census" role="status" aria-busy="true" data-testid="bundle-census-summary">
      <span class="pl-census-checking">Checking project bundles…</span>
    </div>
  {/if}

  {#if store.loading && store.projects.length === 0}
    <p class="pl-empty">Loading…</p>
  {:else if store.error && store.projects.length === 0}
    <LoadError what="your projects" message={store.error} onRetry={() => void projects.load()} />
  {:else if store.projects.length === 0}
    <div class="pl-empty">
      <p>No projects registered yet.</p>
      <button class="pl-add" onclick={() => ui.openCreateProject()}>
        + Add your first project
      </button>
      <button class="pl-add" onclick={() => (bulkImportOpen = true)}>
        + Add several from a folder
      </button>
    </div>
  {:else}
    <div class="pl-toolbar" role="search">
      <input
        class="pl-search"
        type="search"
        placeholder="Search by name or folder"
        aria-label="Search projects by name or folder"
        bind:value={filters.query}
      />
      <select class="pl-select" aria-label="Filter by host type" bind:value={filters.host}>
        <option value="all">Any host type</option>
        {#each hosts as h (h)}
          <option value={h}>{hostLabel(h)}</option>
        {/each}
      </select>
      <select class="pl-select" aria-label="Filter by bundle status" bind:value={filters.bundle}>
        {#each BUNDLE_FILTER_OPTIONS as o (o.value)}
          <option value={o.value}>{o.label}</option>
        {/each}
      </select>
      {#if filtersActive(filters)}
        <button class="pl-clear" onclick={clearFilters}>Clear filters</button>
      {/if}
      <span class="pl-count" aria-live="polite">
        {shown.length === store.projects.length
          ? `${store.projects.length} project${store.projects.length === 1 ? '' : 's'}`
          : `Showing ${shown.length} of ${store.projects.length}`}
      </span>
      <ViewSwitcher
        views={PROJECT_VIEWS}
        value={view}
        label="Projects view"
        onchange={(id) => setView(id)}
      />
    </div>

    {#if shown.length === 0}
      <div class="pl-empty">
        <p>No project matches these filters.</p>
        <button class="pl-clear" onclick={clearFilters}>Clear filters</button>
      </div>
    {:else if view === 'table'}
      <div class="pl-table-wrap">
        <table class="pl-table">
          <thead>
            <tr>
              <th scope="col">Name</th>
              <th scope="col">Folder</th>
              <th scope="col">Host</th>
              <th scope="col">Bundle</th>
              <th scope="col"><span class="sr-only">Actions</span></th>
            </tr>
          </thead>
          <tbody>
            {#each shown as p (p.id)}
              <tr class:active={active?.id === p.id} class:warn={folderMissingMap[p.id] === true}>
                <td>
                  <button class="pl-name" onclick={() => open(p.id)} title="Open {p.name}">{p.name}</button>
                  {#if active?.id === p.id}<span class="pl-badge">Active</span>{/if}
                  {#if folderMissingMap[p.id] === true}
                    <span class="pl-missing" role="alert" title="Folder not found at {p.folder_path}. Did you move or delete it?">
                      ⚠ Folder not found
                    </span>
                  {/if}
                </td>
                <td class="pl-path"><code title={p.folder_path}>{p.folder_path}</code></td>
                <td class="pl-host">{hostLabel(p.host)}</td>
                <td><BundleStalenessChip {census} projectId={p.id} /></td>
                <td>
                  <span class="pl-cell-actions">
                    <button
                      class="pl-row-update"
                      data-testid="project-row-update"
                      onclick={() => runRowUpdate(p.id)}
                      disabled={updatingId !== null || updateAllOpen}
                      title="Re-run install-bundle --update for this project (the same engine its Settings section uses)"
                    >
                      {updatingId === p.id ? 'Updating…' : '⟳ Update'}
                    </button>
                    <button
                      class="pl-row-settings"
                      data-testid="project-row-settings"
                      onclick={() => openSettings(p.id)}
                      title="Open this project's settings"
                    >
                      ⚙ Settings
                    </button>
                    {#if isRemovableProject(p)}
                      <!-- v0.2.106: the same shared Remove flow the cards open. -->
                      <button
                        class="pl-row-remove"
                        data-testid="project-row-remove"
                        aria-label="Remove {p.name} from VCO"
                        title="Remove {p.name} from VCO — the folder and your files stay on disk"
                        onclick={() => (removingProject = p)}
                      >
                        Remove
                      </button>
                    {/if}
                  </span>
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    {:else}
    <div class="pl-grid">
      {#each shown as p (p.id)}
        <!-- The chip AND the row actions live in the grid CELL rather than
             inside ProjectCard so the card component keeps a single
             responsibility (and so every other ProjectCard call-site is
             unaffected). The cell's flex column makes them read as a footer
             strip attached to the card. -->
        <div class="pl-cell">
          <ProjectCard
            project={p}
            active={active?.id === p.id}
            folderMissing={folderMissingMap[p.id] === true}
            onOpen={open}
            onRemove={(proj) => (removingProject = proj)}
          />
          <div class="pl-cell-chips">
            <BundleStalenessChip {census} projectId={p.id} />
            <!-- v0.2.101 (P299-C4): per-project Update row action, back
                 beside "Update all" + the per-project settings button.
                 Same engine as the Settings page's "Update bundle"
                 (projects.update → update_project_v2 → the single
                 run_install_bundle_core spawn, per-folder single-flight).
                 Outside the card's clickable div, so these clicks never
                 trigger the card's open route. -->
            <span class="pl-cell-actions">
              <button
                class="pl-row-update"
                data-testid="project-row-update"
                onclick={() => runRowUpdate(p.id)}
                disabled={updatingId !== null || updateAllOpen}
                title="Re-run install-bundle --update for this project (the same engine its Settings section uses)"
              >
                {updatingId === p.id ? 'Updating…' : '⟳ Update'}
              </button>
              <button
                class="pl-row-settings"
                data-testid="project-row-settings"
                onclick={() => openSettings(p.id)}
                title="Open this project's settings"
              >
                ⚙ Settings
              </button>
            </span>
          </div>
        </div>
      {/each}
    </div>
    {/if}
  {/if}
</div>

<!-- v0.2.106: the ONE shared Remove flow for every card and row on this page. -->
<ProjectRemoveFlow bind:project={removingProject} />

<style>
  .pl-page { padding: 24px; max-width: 1200px; margin: 0 auto; }
  /* Page mascot: the projects illustration in a 132 px circle with the
     projects accent (#6C7BFF) as glow, like the Home tool cards. */
  .pl-mascot {
    width: 132px;
    height: 132px;
    margin: 0 auto 16px;
    border-radius: 50%;
    display: grid;
    place-items: center;
    background: radial-gradient(circle, rgba(108, 123, 255, 0.28), rgba(108, 123, 255, 0.08) 70%, transparent);
    box-shadow: 0 0 36px rgba(108, 123, 255, 0.35);
  }
  .pl-mascot img { width: 112px; height: 112px; object-fit: contain; }
  .pl-header {
    display: flex; align-items: center; gap: 12px; margin-bottom: 24px;
  }
  .pl-header h1 { margin: 0; font-size: 22px; flex: 1; }
  .pl-back, .pl-refresh, .pl-add, .pl-update-all {
    padding: 6px 12px; border-radius: 4px; cursor: pointer;
    background: rgba(255,255,255,0.06);
    border: 1px solid rgba(255,255,255,0.12);
    color: inherit; font-size: 13px;
  }
  .pl-back:hover, .pl-refresh:hover:not(:disabled), .pl-add:hover,
  .pl-update-all:hover:not(:disabled) {
    background: rgba(255,255,255,0.1);
  }
  /* "Update all" is the header's primary action (GUI redesign 2026-12-04):
   * filled teal, last in the row, with the stale count when there is one. */
  .pl-update-all {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 7px 16px;
    font-weight: 700;
    background: var(--color-teal);
    border-color: var(--color-teal);
    color: #001a17;
  }
  .pl-update-all:hover:not(:disabled) {
    background: var(--color-teal-hover);
  }
  .pl-update-all-count {
    padding: 1px 8px;
    border-radius: 999px;
    background: rgba(0, 26, 23, 0.2);
    font-size: 11px;
  }
  .pl-update-all:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }
  .pl-add {
    border-color: rgba(0,191,166,0.4);
    color: rgb(0,191,166);
  }
  .pl-add:hover {
    background: rgba(0,191,166,0.08);
    border-color: rgba(0,191,166,0.6);
  }
  .pl-refresh:disabled { opacity: 0.5; cursor: default; }
  .pl-empty { color: #888; padding: 40px; text-align: center; }
  .pl-empty p { margin: 0 0 16px; }

  /* v0.2.92 WP-D: population summary line. Two visual weights — quiet
     (all current) and amber (stale bundles need "Update all"). Projects
     that could not be checked are never shown here: they get their own
     notice (UncheckedProjectsNotice), so "could not check" can never wear
     the healthy treatment. */
  .pl-census {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    margin: -8px 0 20px;
    padding: 8px 12px;
    border-radius: 6px;
    font-size: 12px;
    color: #aaa;
    background: rgba(255, 255, 255, 0.03);
    border: 1px solid rgba(255, 255, 255, 0.08);
  }
  .pl-census.attention {
    color: rgb(255, 190, 80);
    background: rgba(255, 176, 32, 0.08);
    border-color: rgba(255, 176, 32, 0.28);
  }
  .pl-census.notice {
    border-width: 1px;
    box-shadow: 0 0 0 1px rgba(123, 95, 255, 0.25);
  }
  .pl-census strong { color: inherit; font-style: normal; }
  .pl-census-remedy { opacity: 0.85; }
  .pl-census-checking { opacity: 0.75; font-style: italic; }
  .pl-census-dismiss {
    margin-left: auto;
    padding: 2px 10px;
    border-radius: 4px;
    background: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(255, 255, 255, 0.14);
    color: inherit;
    font-size: 11px;
    cursor: pointer;
  }
  .pl-cell { display: flex; flex-direction: column; }
  .pl-cell-chips {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 6px 16px 0;
  }
  /* v0.2.101 (P299-C4): per-row actions pushed to the right end of the
     footer strip; the staleness chip keeps the left side. Update wears the
     same teal accent as the header "Update all" (it is the same operation,
     scoped to one row); Settings stays neutral chrome. */
  .pl-cell-actions {
    margin-left: auto;
    display: flex;
    gap: 6px;
  }
  .pl-row-update, .pl-row-settings {
    padding: 2px 10px;
    border-radius: 4px;
    cursor: pointer;
    font-size: 11px;
    background: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(255, 255, 255, 0.12);
    color: inherit;
  }
  .pl-row-update {
    border-color: rgba(0, 191, 166, 0.3);
    color: rgb(0, 191, 166);
  }
  .pl-row-update:hover:not(:disabled) {
    background: rgba(0, 191, 166, 0.08);
    border-color: rgba(0, 191, 166, 0.6);
  }
  .pl-row-settings:hover {
    background: rgba(255, 255, 255, 0.1);
  }
  .pl-row-update:disabled {
    opacity: 0.4;
    cursor: not-allowed;
    color: var(--color-mid, #aaa);
  }

  /* List view toolbar: search, host and bundle filters, view switch. */
  .pl-toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    margin-bottom: 14px;
  }
  .pl-search {
    flex: 1 1 240px;
    min-width: 180px;
    padding: 7px 10px;
    border-radius: 8px;
    border: 1px solid var(--color-border);
    background: rgba(0, 0, 0, 0.25);
    color: var(--color-text);
    font: inherit;
    font-size: 13px;
  }
  .pl-select {
    padding: 7px 8px;
    border-radius: 8px;
    border: 1px solid var(--color-border);
    background: var(--color-bg2);
    color: var(--color-text);
    font: inherit;
    font-size: 13px;
  }
  .pl-clear {
    padding: 6px 10px;
    border-radius: 6px;
    border: 1px solid var(--color-border);
    background: none;
    color: var(--color-teal);
    font-size: 12px;
    cursor: pointer;
  }
  .pl-count {
    margin-left: auto;
    color: var(--color-mid);
    font-size: 12px;
  }
  .pl-name:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: -2px;
  }

  /* List view table. */
  .pl-table-wrap {
    overflow-x: auto;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    background: rgba(255, 255, 255, 0.03);
  }
  .pl-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 13px;
  }
  .pl-table th {
    text-align: left;
    padding: 10px 12px;
    font-size: 10.5px;
    font-weight: 800;
    letter-spacing: 0.1em;
    text-transform: uppercase;
    color: var(--color-mid);
    border-bottom: 1px solid var(--color-border);
  }
  .pl-table td {
    padding: 9px 12px;
    border-bottom: 1px solid var(--color-border);
    vertical-align: middle;
  }
  .pl-table tbody tr:last-child td { border-bottom: none; }
  .pl-table tbody tr:hover { background: rgba(255, 255, 255, 0.03); }
  .pl-table tr.active td:first-child { box-shadow: inset 3px 0 0 var(--color-teal); }
  .pl-table tr.warn td:first-child { box-shadow: inset 3px 0 0 var(--color-pink); }
  .pl-name {
    padding: 0;
    border: none;
    background: none;
    color: var(--color-text);
    font: inherit;
    font-weight: 600;
    cursor: pointer;
    text-align: left;
  }
  .pl-name:hover { color: var(--color-teal); text-decoration: underline; }
  .pl-badge {
    margin-left: 6px;
    padding: 1px 7px;
    border-radius: 999px;
    font-size: 10px;
    font-weight: 700;
    color: var(--color-teal);
    border: 1px solid rgba(var(--color-teal-rgb), 0.4);
  }
  .pl-missing {
    display: block;
    margin-top: 3px;
    font-size: 11px;
    color: var(--color-pink);
  }
  .pl-path code {
    display: inline-block;
    max-width: 360px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    vertical-align: bottom;
    font-size: 12px;
    color: var(--color-mid);
  }
  .pl-host { color: var(--color-mid); white-space: nowrap; }
  .pl-row-remove {
    padding: 2px 10px;
    border-radius: 4px;
    cursor: pointer;
    font-size: 11px;
    background: none;
    border: 1px solid rgba(var(--color-pink-rgb), 0.35);
    color: var(--color-pink);
  }
  .pl-row-remove:hover { background: rgba(var(--color-pink-rgb), 0.08); }
  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip: rect(0 0 0 0);
    white-space: nowrap;
  }

  .pl-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
    gap: 12px;
  }
  /* v0.2.49 Phase 6 S-4: card chrome moved into ProjectCard.svelte
     (component scope, with the folder-missing warning banner). The
     .pl-card* selectors that used to live here are gone — the page
     just provides the grid layout now. */
</style>
