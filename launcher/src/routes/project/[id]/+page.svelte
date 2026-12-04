<script lang="ts">
  import { page } from '$app/stores';
  import { goto } from '$app/navigation';
  import { onMount } from 'svelte';
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import Toast from '$lib/components/Toast.svelte';
  import AgentsTab from '$lib/project-state/AgentsTab.svelte';
  import SkillsTab from '$lib/project-state/SkillsTab.svelte';
  // v0.2.101 (catalogue plan §3.6): opt-in agent/skill packs. Sits right
  // after Skills — the three tabs are one "what is installed" story.
  import PacksTab from '$lib/project-state/PacksTab.svelte';
  import HooksTab from '$lib/project-state/HooksTab.svelte';
  import PermissionsTab from '$lib/project-state/PermissionsTab.svelte';
  // v0.2.102 (W5-B C4): the per-project MCP REGISTRY tab — the rows the
  // populate step mirrors from the project's .claude/settings.json and
  // .mcp.json, with the registry toggle (mirrored into ~/.claude.json's
  // disabledMcpServers by the backend through the one existing writer)
  // and the user-added Unregister action. Sits after Permissions, which
  // hosts the complementary per-project gate over the orchestrator's
  // configured servers.
  import McpTab from '$lib/project-state/McpTab.svelte';
  import SecretsTab from '$lib/project-state/SecretsTab.svelte';
  import KgCodegraphTab from '$lib/project-state/KgCodegraphTab.svelte';
  // PR-8 (v0.2.11 / 2026-05-15): per-project Identity tab + cross-project
  // access matrix tab. The existing PermissionsTab handles in-project
  // permissions (write scopes, tool allowlists, MCP toggles); these two
  // new tabs surface the cross-project access model (KG collections this
  // project can read, code-graph grants to/from other projects) and the
  // collection-identity fields (KG_COLLECTION / CODE_GRAPH_PROJECT) that
  // were previously only editable by hand-patching settings.json.
  import IdentityTab from '$lib/project-state/IdentityTab.svelte';
  import CrossProjectAccessTab from '$lib/project-state/CrossProjectAccessTab.svelte';
  // v0.2.22 — Item #14: Settings is now an inline tab body (extracted
  // from /project/[id]/settings into a reusable component). One click
  // from the tab strip to the settings form, no intermediate link page.
  // The /project/[id]/settings route still exists for direct URLs and
  // delegates to the same component.
  import SettingsTab from '$lib/project-state/SettingsTab.svelte';
  // v0.2.23 F2 (2026-05-21): when the active project is the
  // orchestrator-root row, the per-project tab strip surfaces an extra
  // "Orchestrator core" tab that renders the schema declared in the
  // repo-root vct-module.json. This consolidates the previously
  // duplicated "Orchestrator Core" sidebar entry — orchestrator-root
  // is treated as a special project rather than a separate sidebar
  // surface. See OrchestratorCoreTab.svelte for the rationale.
  import OrchestratorCoreTab from '$lib/project-state/OrchestratorCoreTab.svelte';
  import CodeGraphBuildBanner from '$lib/components/CodeGraphBuildBanner.svelte';
  import KgSyncBanner from '$lib/components/KgSyncBanner.svelte';
  import KgSummaryBanner from '$lib/components/KgSummaryBanner.svelte';
  // v0.2.71 Track T-WT — subagent-git modal. Mounted here (the project
  // page) because this is the surface a user opens BEFORE running subagent
  // work in that project, and it already has `project.folder_path` +
  // `project.id`. It self-gates: only shows when the workspace root is NOT
  // inside any git repo, HOLDS nested repos (the one real choice — v0.2.103
  // plan item 17), and the user has not already recorded a choice —
  // decided by `plan_project_git_repo`, persistence via
  // `set_worktree_repo_mode`. See the modal's docstring for the
  // auto-use-vs-show rule.
  import SubagentGitRepoModal from '$lib/components/SubagentGitRepoModal.svelte';
  import {
    shouldOfferSubagentGitModal,
    type GitRepoPlan,
  } from '$lib/components/subagent-git-repo-logic';
  import type { ProjectView } from '$lib/types/launcher';
  // v0.2.91 WP-F3 (BUG 4, UI half): the header must not be a one-shot
  // snapshot. `project` below is loaded ONCE by `loadProject()` (onMount +
  // when the route id changes); a rename does not change the id, so nothing
  // re-ran and `<h1>` kept the old name until a full reload while the
  // top-left selector — a store subscriber — already showed the new one.
  import { projects, liveProjectFor } from '$lib/stores/projects';
  // Basic users see Overview / Secrets / Settings; the technical tabs appear
  // with the top bar's "Advanced settings" switch. The rule lives in
  // `$lib/project-tabs` (unit-tested); this page keeps the labels.
  import { advancedMode } from '$lib/stores/advanced-mode';
  import {
    visibleProjectTabs,
    resolveActiveProjectTab,
    BASIC_PROJECT_TABS,
    DEFAULT_PROJECT_TAB,
    type ProjectTabId,
  } from '$lib/project-tabs';

  let projectId = $derived($page.params.id);
  let project = $state<ProjectView | null>(null);

  /**
   * The row the header / meta / banners RENDER: the store row when the store
   * knows this project (so a rename anywhere — selector, Settings tab, any
   * future surface — repaints immediately), falling back to the page's own
   * loaded copy for the window before `projects.load()` has resolved.
   *
   * `project` stays the loader for everything else on the page (orchState,
   * module gates, tab bodies) — this only fixes what is DISPLAYED.
   */
  const liveProject = $derived(liveProjectFor($projects.projects, projectId, project));
  // The page opens on Overview (the Identity tab), the first tab every user
  // sees. `shownTab` is what actually renders: the user's choice while that
  // tab is visible, Overview once it is hidden (Advanced switched off).
  let activeTab = $state<ProjectTabId>(DEFAULT_PROJECT_TAB);

  // v0.2.23 F2: the orchestrator-root project is treated as a special
  // project — same tab template, plus one extra "Orchestrator core"
  // tab. Normal projects don't see this tab. Derive from `project`
  // (not the global selectedProject store) so the comparison is
  // stable while a different project is loading.
  const isOrchestratorProject = $derived(project?.host === 'orchestrator_root');

  // Orchestrator-clone notice. Loads inspect_orchestrator_at on mount; if
  // this project's folder is an outdated VCO clone, an informational banner
  // says how to update it (v0.2.100, owner Q1: no in-launcher action).
  type ConfigHealth = { file: string; ok: boolean; error: string | null };
  type OrchestratorState = {
    installed: boolean;
    version: string | null;
    version_status: 'current' | 'outdated' | 'unknown';
    bundled_version: string | null;
    config_health: ConfigHealth[];
  };
  let orchState = $state<OrchestratorState | null>(null);
  let rebuilding = $state(false);
  let resyncingKg = $state(false);
  let rebuildingSummaries = $state(false);

  // v0.2.71 Track T-WT — subagent-git modal state. `showSubagentGitModal`
  // is set true only after `maybeOfferSubagentGitRepo` finds the project
  // root is repo-less AND no choice was recorded. `use_existing` is
  // auto-recorded (never shown) when an enclosing repo is detected.
  let showSubagentGitModal = $state(false);

  /**
   * v0.2.71 Track T-WT: decide whether to surface the subagent-git modal.
   *
   * Subagents that use `isolation: worktree` need a git repo at/above the
   * workspace root (the harness's `git worktree add`). This runs once per
   * project load:
   *   1. If the root is INSIDE a repo (self or parent) → isolation already
   *      works. Auto-record `use_existing` (idempotent) and never prompt.
   *   2. If the root is NOT inside a repo, HOLDS nested repos, AND no choice
   *      is recorded yet → surface the modal so the user picks create-local /
   *      connect-existing (v0.2.91 #30) / opt-out. A repo-less root with
   *      nothing nested is NOT prompted: VCO creates its local repo at add /
   *      the next bundle update (v0.2.103, owner ruling 2026-10-14).
   *   3. If a choice is already recorded (`local_init` / `no_repo` /
   *      `use_existing` / `use_existing_at` / `use_existing_remote`) →
   *      respect it, never re-prompt.
   * Entirely best-effort: any probe failure leaves the modal closed (never
   * blocks the page).
   */
  async function maybeOfferSubagentGitRepo(id: string, folderPath: string) {
    try {
      // v0.2.103 (plan item 17): the decision lives in ONE place, the Rust
      // `plan_project_git_repo` (shared with the add/update-time automatic
      // local repo). It respects a recorded mode, records `use_existing`
      // for an enclosing repo, and answers `needs_choice` ONLY for a
      // repo-less folder that holds nested repos — the one real choice. A
      // repo-less folder with nothing nested gets its local repo from VCO
      // at add / the next bundle update, so it is never prompted here.
      const plan = await invoke<GitRepoPlan>('plan_project_git_repo', {
        projectId: id,
        projectRoot: folderPath,
      });
      showSubagentGitModal = shouldOfferSubagentGitModal(plan);
    } catch (e) {
      // Never block the page on this best-effort probe.
      console.warn('[project-page] maybeOfferSubagentGitRepo failed:', e);
    }
  }

  function onSubagentGitChoose(
    _mode: 'use_existing' | 'local_init' | 'no_repo' | 'use_existing_at' | 'use_existing_remote',
  ) {
    // The modal already persisted the choice + ran the side effect
    // (git-init for local_init; init+remote+fetch for use_existing_remote;
    // record-only for use_existing_at — v0.2.91 #30). Nothing more to do
    // here — close is handled by the modal's bindable `open`. The `no_repo`
    // choice has no filesystem side effect; it's honoured at runtime by the
    // SubagentStart/Stop hooks that warn/flag on a shared-tree spawn.
    showSubagentGitModal = false;
  }
  function onSubagentGitDismiss() {
    // "Decide later" — records NOTHING (so we prompt again next load until
    // the user picks). Matches the modal's never-silently-mutate contract.
    showSubagentGitModal = false;
  }

  async function rebuildCodeGraph() {
    if (!project) return;
    rebuilding = true;
    try {
      await invoke('rebuild_code_graph', { projectId: project.id });
      toast.success('Code graph rebuild started');
    } catch (e) {
      toast.error(e);
    } finally {
      rebuilding = false;
    }
  }

  // Mirror of `rebuildCodeGraph` for the new KG-sync header button
  // (Decision 2026-05-12 — option B: keep both buttons in the project
  // header, smallest diff). `retry_kg_sync` already exists as a Tauri
  // command and is the same one invoked from the failure-state banner.
  async function resyncKg() {
    if (!project) return;
    resyncingKg = true;
    try {
      await invoke('retry_kg_sync', { projectId: project.id });
      toast.success('KG sync started');
    } catch (e) {
      toast.error(e);
    } finally {
      resyncingKg = false;
    }
  }

  // v0.2.3 (2026-05-12): third header button alongside "Re-build code
  // graph" / "Re-sync KG". Mirrors `resyncKg` end-to-end — same
  // `.rebuild-btn` style, same loading state, same `retry_kg_summary`
  // Tauri command the banner's Retry button calls. Triggers a full
  // re-walk of `knowledge/**/*.md` through `generate-kg-summary.py`
  // (which content-hashes nodes internally, so unchanged nodes are a
  // cheap no-op even on repeated clicks).
  async function rebuildKgSummaries() {
    if (!project) return;
    rebuildingSummaries = true;
    try {
      await invoke('retry_kg_summary', { projectId: project.id });
      toast.success('KG summaries rebuild started');
    } catch (e) {
      toast.error(e);
    } finally {
      rebuildingSummaries = false;
    }
  }

  async function loadProject() {
    try {
      project = await invoke<ProjectView | null>('get_project_v2', { id: projectId });
      if (!project) {
        toast.error(`Project ${projectId} not found`);
        return;
      }
      try {
        orchState = await invoke<OrchestratorState>('inspect_orchestrator_at', {
          path: project.folder_path,
        });
      } catch (e) {
        console.error('inspect_orchestrator_at failed', e);
      }
      // v0.2.71 Track T-WT: surface the subagent-git modal if this
      // project's root is repo-less + undecided (best-effort, non-blocking).
      void maybeOfferSubagentGitRepo(project.id, project.folder_path);
    } catch (e) {
      toast.error(e);
    }
  }

  onMount(loadProject);
  $effect(() => {
    if (projectId) void loadProject();
  });

  // Every tab the page can show, in strip order: the three basic tabs first,
  // then the technical ones. Which of them are visible is decided by
  // `visibleProjectTabs` (Advanced switch + orchestrator-root host); the
  // root-only "Clone integrity" tab stays pinned to the end.
  type TabDef = { id: ProjectTabId; label: string };
  const ALL_TABS: TabDef[] = [
    // PR-8 (v0.2.11): Identity — the project's KG_COLLECTION /
    // CODE_GRAPH_PROJECT identity, its name and folder. Labelled "Overview"
    // because it is the page a basic user lands on.
    { id: 'identity', label: 'Overview' },
    { id: 'secrets', label: 'Secrets' },
    { id: 'settings', label: 'Settings' },
    { id: 'agents', label: 'Agents' },
    { id: 'skills', label: 'Skills' },
    // v0.2.101: Packs — the opt-in catalogue members (install/remove
    // through the ordinary bundle engine; members show in Agents/Skills).
    { id: 'packs', label: 'Packs' },
    { id: 'hooks', label: 'Hooks' },
    { id: 'permissions', label: 'Permissions' },
    { id: 'mcp', label: 'MCP servers' },
    // Cross-project counterpart to the intra-project Permissions tab.
    { id: 'access', label: 'Cross-project access' },
    { id: 'kg', label: 'KG / Codegraph' },
    // Orchestrator-root-only — hosts the schema-rendered controls from the
    // repo-root vct-module.json (v0.2.23 F2).
    { id: 'orchestrator_core', label: 'Clone integrity' },
  ];
  const tabCtx = $derived({ advanced: $advancedMode, isOrchestratorRoot: isOrchestratorProject });
  const tabs = $derived(visibleProjectTabs(ALL_TABS, tabCtx));
  const shownTab = $derived(resolveActiveProjectTab(activeTab, tabCtx));
  /** Basic tabs keep the teal treatment; the technical ones are purple. */
  const isAdvancedTab = (id: ProjectTabId) => !BASIC_PROJECT_TABS.includes(id);
</script>

<div class="project-page">
  <header class="project-header">
    <button
      class="back-btn"
      onclick={() => goto('/projects')}
      aria-label="Back to projects list"
    >
      ← Back
    </button>
    <div class="project-title">
      <!-- WP-F3: renders the LIVE row (store-derived), not the one-shot load. -->
      <h1>{liveProject?.name ?? 'Project'}</h1>
      {#if liveProject}
        <p class="project-meta">
          <code>{liveProject.folder_path}</code>
          <span class="host-badge host-{liveProject.host}">{liveProject.host}</span>
        </p>
      {/if}
    </div>
    {#if project}
      <button
        class="rebuild-btn"
        onclick={rebuildCodeGraph}
        disabled={rebuilding}
        title="Re-run code-graph-analyze on this project's source folder"
      >
        {rebuilding ? 'Starting…' : 'Re-build code graph'}
      </button>
      <button
        class="rebuild-btn"
        onclick={resyncKg}
        disabled={resyncingKg}
        title="Re-run kg-sync --all on this project's knowledge/ and docs/ folders"
      >
        {resyncingKg ? 'Starting…' : 'Re-sync KG'}
      </button>
      <button
        class="rebuild-btn"
        onclick={rebuildKgSummaries}
        disabled={rebuildingSummaries}
        title="Re-run generate-kg-summary.py over knowledge/**/*.md for this project (regenerates .node_formats.json summaries)"
      >
        {rebuildingSummaries ? 'Starting…' : 'Re-build KG summaries'}
      </button>
    {/if}
  </header>

  {#if project}
    <!-- Background-task banners (KG summary v0.2.3; KG sync 2026-05-12;
         code-graph Gap 2). Stacked vertically below the header. Each
         banner self-manages its visibility: idle/old-terminal states
         unmount themselves so this region collapses to zero height when
         nothing's happening. Order: KG summary on top — newest task,
         per the v0.2.2 sort rule ("most recently started"; add-project
         spawns code-graph FIRST, then KG-sync, then KG-summary, so the
         summary banner is the newest one and renders above the older
         two). For the launcher-boot resume path the relative ordering
         is arbitrary since all three are re-spawned in the same setup()
         pass; keeping the spawn-order-on-add-project sort is the cheap
         rule. -->
    <KgSummaryBanner projectId={project.id} />
    <KgSyncBanner projectId={project.id} />
    <!-- WP-F3: the banner prints the project NAME, so it takes the live row
         too — otherwise it kept announcing the pre-rename name. -->
    <CodeGraphBuildBanner
      projectId={project.id}
      projectName={liveProject?.name ?? project.name}
    />
  {/if}

  <!--
    Orchestrator-clone notice (informational only).

    `inspect_orchestrator_at` returns `installed: true` only for actual VCO
    clones (gated by `vct-module.json`), so normal project folders never see
    this. v0.2.100 (owner Q1): the "Update orchestrator clone" button and its
    `update_orchestrator_at` file-copy are retired — copying the running
    install over another clone was a partial install by construction (no
    git, no install.py). A VCO install is updated by its own launcher.
  -->
  {#if orchState && orchState.installed && orchState.version_status === 'outdated' && orchState.bundled_version}
    <div class="orch-banner">
      <span class="orch-banner-text">
        Orchestrator clone at this path
        {#if orchState.version}v{orchState.version}{/if}
        — this launcher ships v{orchState.bundled_version}. Update it from the
        launcher that runs from that clone (for this launcher's own install:
        the update badge in the top bar), or run
        <code>python install.py --update</code> in that folder.
      </span>
    </div>
  {/if}

  <nav class="tab-nav">
    {#each tabs as tab (tab.id)}
      <button
        class="tab-btn"
        class:active={shownTab === tab.id}
        class:tab-adv={isAdvancedTab(tab.id)}
        aria-current={shownTab === tab.id ? 'page' : undefined}
        onclick={() => (activeTab = tab.id)}
      >{tab.label}</button>
    {/each}
  </nav>

  <main class="tab-content">
    {#if !project}
      <p class="loading">Loading…</p>
    {:else if shownTab === 'identity'}
      <IdentityTab projectId={project.id} />
    {:else if shownTab === 'agents'}
      <AgentsTab projectId={project.id} />
    {:else if shownTab === 'skills'}
      <SkillsTab projectId={project.id} />
    {:else if shownTab === 'packs'}
      <PacksTab projectId={project.id} />
    {:else if shownTab === 'hooks'}
      <HooksTab projectId={project.id} />
    {:else if shownTab === 'permissions'}
      <PermissionsTab projectId={project.id} />
    {:else if shownTab === 'mcp'}
      <McpTab projectId={project.id} />
    {:else if shownTab === 'access'}
      <CrossProjectAccessTab projectId={project.id} />
    {:else if shownTab === 'secrets'}
      <SecretsTab projectId={project.id} />
    {:else if shownTab === 'kg'}
      <KgCodegraphTab projectId={project.id} />
    {:else if shownTab === 'settings'}
      <!-- v0.2.22 Item #14: inlined. SettingsTab is the extracted body of
           the /project/[id]/settings route, mounted directly so users
           reach the form on a single click. The standalone route is
           still valid and delegates to the same component. -->
      <SettingsTab projectId={project.id} />
    {:else if shownTab === 'orchestrator_core'}
      <!-- v0.2.23 F2 (2026-05-21): the previously-separate "Orchestrator
           Core" sidebar surface now lives here, as a tab on the
           orchestrator-root project. Reuses ModuleConfigTab.svelte —
           the same renderer paid modules go through — so the controls,
           tooltips, confirm prompts, and Tauri-command wiring stay
           single-sourced from vct-module.json. `shownTab` can only be
           `orchestrator_core` on the orchestrator root with Advanced on
           (`resolveActiveProjectTab` falls a stale choice back to
           Overview), so a non-root project never renders it. -->
      <OrchestratorCoreTab />
    {/if}
  </main>
</div>

<!-- v0.2.71 Track T-WT: subagent-git modal. Self-gated by
     `maybeOfferSubagentGitRepo` (only shows when the root is repo-less +
     undecided). Persists the choice + runs the git-init side effect
     internally; this page just tracks open/closed. -->
{#if project && showSubagentGitModal}
  <SubagentGitRepoModal
    bind:open={showSubagentGitModal}
    projectId={project.id}
    projectPath={project.folder_path}
    onChoose={onSubagentGitChoose}
    onDismiss={onSubagentGitDismiss}
  />
{/if}

<Toast />

<style>
  .project-page { min-height: 100vh; background: var(--color-bg, #0e0e16); color: var(--color-light, #e8e8ee); }
  .project-header {
    display: flex; align-items: center; gap: 16px;
    padding: 14px 24px; border-bottom: 1px solid rgba(255,255,255,0.06);
  }
  .project-title { flex: 1; }
  .rebuild-btn {
    background: rgba(255,255,255,0.05);
    border: 1px solid rgba(255,255,255,0.1);
    color: inherit; padding: 6px 12px; border-radius: 4px;
    cursor: pointer; font-size: 12px;
    flex-shrink: 0;
  }
  .rebuild-btn:hover:not(:disabled) {
    background: rgba(0,191,166,0.10);
    border-color: rgba(0,191,166,0.3);
    color: rgb(0,191,166);
  }
  .rebuild-btn:disabled { opacity: 0.6; cursor: not-allowed; }
  .back-btn {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1);
    color: inherit; padding: 6px 12px; border-radius: 4px; cursor: pointer; font-size: 13px;
  }
  .back-btn:hover { background: rgba(255,255,255,0.1); }
  .project-title h1 { margin: 0; font-size: 18px; }
  .project-meta {
    margin: 4px 0 0; font-size: 12px; color: #888;
    display: flex; align-items: center; gap: 8px;
    flex-wrap: wrap;
  }
  .project-meta code { font-family: ui-monospace, monospace; }
  .host-badge {
    display: inline-block; padding: 1px 8px; border-radius: 10px;
    font-size: 10px; text-transform: uppercase; font-weight: 600;
    margin-left: 8px;
  }
  .host-base { background: rgba(0,191,166,0.15); color: #0fc; }
  .host-mao { background: rgba(123,95,255,0.15); color: #c4b3ff; }

  /* Bug 21: outdated-orchestrator banner */
  .orch-banner {
    display: flex; align-items: center; justify-content: space-between;
    gap: 12px;
    padding: 10px 24px;
    background: rgba(245,179,66,0.1);
    border-bottom: 1px solid rgba(245,179,66,0.25);
    color: #f5b342;
    font-size: 13px;
  }
  .orch-banner-text { line-height: 1.4; }
  .tab-nav { display: flex; flex-wrap: wrap; padding: 0 24px; border-bottom: 1px solid rgba(255,255,255,0.06); }
  .tab-btn {
    background: none; border: none; color: #888; padding: 12px 16px;
    cursor: pointer; font-size: 13px;
    border-bottom: 2px solid transparent;
  }
  .tab-btn:hover { color: #ccc; }
  .tab-btn.active {
    color: #fff;
    border-bottom-color: rgb(0,191,166);
  }
  .tab-btn:focus-visible { outline: 2px solid rgba(0,191,166,0.7); outline-offset: -2px; }
  /* Technical tabs (shown only with "Advanced settings" on): purple, the
     top bar's Advanced colour, so basic and technical read apart. */
  .tab-btn.tab-adv { color: #d6ccff; }
  .tab-btn.tab-adv:hover { color: #fff; background: rgba(123,95,255,0.12); }
  .tab-btn.tab-adv.active { color: #fff; border-bottom-color: var(--color-purple, #7B5FFF); background: rgba(123,95,255,0.18); }
  .tab-content { max-width: 1200px; margin: 0 auto; }
  .loading { padding: 40px; text-align: center; color: #888; }
</style>
