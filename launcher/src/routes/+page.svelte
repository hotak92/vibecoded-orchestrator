<script lang="ts">
  // Home / Library — renders the current orchestrator install's module catalog.
  //
  // Source of truth: `list_module_catalog` (commands::modules in Rust). The
  // built-in entries are launcher + orchestrator + the orchestrator's
  // components (KG, Code Graph); every other card (available, installed,
  // coming soon) comes from the module catalog itself. The home page does
  // not advertise modules that don't exist yet and never adds sample cards.
  //
  // Which cards show (the "Advanced settings" switch hides internal
  // components), the All / Installed / Available filter, search, status
  // wording and the primary button are decided in `$lib/home-catalog-view`;
  // each card is rendered by `HomeToolCard.svelte`.
  //
  // Layout chrome (MenuBar, Sidebar, StatusBar, modals) lives in
  // +layout.svelte so it persists across every route. This page is just
  // the home content.

  import { onMount } from 'svelte';
  import RightSidebar from '$lib/components/RightSidebar.svelte';
  // v0.2.22 — Item #12: first-class banner when neither Podman nor
  // Docker is detected. Renders nothing when at least one runtime is
  // present, so the home page is unchanged in the happy-path case.
  import RuntimeMissingBanner from '$lib/components/RuntimeMissingBanner.svelte';
  import SubscriptionUsageCard from '$lib/components/SubscriptionUsageCard.svelte';
  // v0.2.105: the machine-wide per-provider switch (turn off a subscription
  // you no longer have — its agents are parked and its model rows hidden).
  // Self-hides on a machine with no model gateway.
  import ModelProvidersCard from '$lib/components/ModelProvidersCard.svelte';
  import { auth } from '$lib/stores/auth';
  import { orchestrator } from '$lib/stores/orchestrator';
  import { modules, installedIds } from '$lib/stores/modules';
  import { ui } from '$lib/stores/ui';
  import { selectedProject } from '$lib/stores/projects';
  import { toast } from '$lib/stores/toast';
  import {
    detectModuleErrorAfterAction,
    installProgressLabel,
    resolveProjectScopedAction,
  } from '$lib/module-status-display';
  import type { ModuleCatalogAction } from '$lib/module-status-display';
  import type { ModuleCatalogEntry } from '$lib/types/launcher';
  import HomeToolCard from '$lib/components/HomeToolCard.svelte';
  import { advancedMode } from '$lib/stores/advanced-mode';
  // Every card rule (advanced visibility, filter, search, wording, which
  // button) lives in this pure, unit-tested helper; the page only binds it.
  import {
    HOME_FILTERS,
    cardSummary,
    comingSoonDetail,
    displayVersion,
    filterHomeCards,
    homePrimaryAction,
    homeStatusLabel,
    homeStatusTone,
    isInternalComponent,
  } from '$lib/home-catalog-view';
  import type { HomeFilter, HomePrimary, HomeStatusTone } from '$lib/home-catalog-view';

  onMount(() => {
    // v0.2.32 UB2 (2026-05-23): orchestrator.checkStatus() moved up to
    // +layout.svelte's onMount + periodic refresh (so the status badge
    // refreshes regardless of which route the launcher opens to, and
    // doesn't go stale after install/uninstall from another process).
    // We DON'T re-call it here — the layout already did.
    //
    // Populate `system` (has_podman / has_docker) so RuntimeMissingBanner
    // can decide whether to render. The banner self-triggers detection
    // too as a fallback, but the home page is the first surface a user
    // sees so triggering here avoids the brief "no banner yet" window.
    void orchestrator.detectSystem();
    modules.loadCatalog();
    // v0.2.92: proactively load the per-project install rows (not just
    // after an action resolves) so `resolveProjectScopedAction` can gate
    // the card's button correctly BEFORE the user ever clicks it — see
    // the `$effect` below for the project-change case (mirrors the same
    // onMount + $effect pattern ModuleCatalog.svelte already uses).
    // `loadInstalledSpeculative` (not the plain `loadInstalled`) — this
    // call isn't part of a user action that already narrates its own
    // outcome, so a failure needs its own one-shot toast (see the
    // store's docstring); until it resolves (or if it fails),
    // `hasInstallRowForProject` below reads `null` (unknown) rather than
    // guessing `false`.
    if ($selectedProject) {
      void modules.loadInstalledSpeculative($selectedProject.id);
    }
    const handleFocus = () => auth.refreshProfile();
    window.addEventListener('focus', handleFocus);
    return () => window.removeEventListener('focus', handleFocus);
  });

  // v0.2.92: reload the per-project install rows whenever the selected
  // project changes, so switching projects doesn't leave a stale
  // "Update"/"Retry" button pointed at a project that has no row for
  // this module (see `resolveProjectScopedAction`).
  $effect(() => {
    const project = $selectedProject;
    if (project) {
      void modules.loadInstalledSpeculative(project.id);
    }
  });

  const orchState = $derived($orchestrator);
  const modulesState = $derived($modules);

  // Card view-model derived from the catalog. Pure presentation — colour,
  // icon glyph, click target. No business logic, no hardcoded ids beyond
  // mapping known categories to a colour scheme.
  interface AppCard {
    entry: ModuleCatalogEntry;
    color: 'teal' | 'purple' | 'pink';
    icon: string;
    /** Catalog kind with the per-project override applied (what the badge,
     *  the filter and the advanced rule read). */
    effectiveKind: string;
    statusLabel: string;
    statusTone: HomeStatusTone;
    summary: string;
    primary: HomePrimary;
    // v0.2.92: the project-aware action for this card, resolved once
    // here so the template and `handleCardModuleAction` agree on exactly
    // what clicking the button does (see `resolveProjectScopedAction`).
    action: ModuleCatalogAction | null;
    // v0.2.92: true while we don't yet know whether the selected project
    // has an install row for this module (store still loading / errored
    // / not yet requested). The template renders `action` DISABLED while
    // this is true, rather than guessing which operation is correct.
    pending: boolean;
  }

  function colorFor(e: ModuleCatalogEntry): 'teal' | 'purple' | 'pink' {
    if (e.id === 'vct-launcher') return 'pink';
    if (e.id === 'orchestrator') return 'teal';
    if (e.kind === 'subcomponent') return 'purple';
    if (e.kind === 'coming_soon') return 'pink';
    return 'teal';
  }

  function iconFor(e: ModuleCatalogEntry): string {
    // First letter of the name; specific overrides for clarity.
    if (e.id === 'vct-launcher') return 'L';
    if (e.id === 'orchestrator') return 'O';
    if (e.id === 'knowledge-graph') return 'K';
    if (e.id === 'code-graph') return 'C';
    if (e.id === 'rl-reranker') return 'R';
    return e.name.charAt(0).toUpperCase();
  }

  // v0.2.92: tri-state signal for "does the SELECTED project have an
  // install row for module X" — `null` (unknown) unless the store's
  // `installed` array demonstrably reflects THIS project (matched by id)
  // from a load that actually succeeded. Computed once per render rather
  // than per-card so every card in the same render agrees on whether the
  // project's state is known yet.
  //
  // CLAUDE.md "Conservative defaults on best-effort paths": a project
  // switch racing ahead of `loadInstalledSpeculative`'s resolve, or that
  // load failing outright, must NOT be read as "loaded and empty" — both
  // leave `modulesState.installedProjectId` NOT matching the selected
  // project, which is exactly what this check guards against.
  let installedKnownForSelectedProject = $derived(
    $selectedProject !== null && modulesState.installedProjectId === $selectedProject.id,
  );

  let cards = $derived<AppCard[]>(
    modulesState.catalog.map((entry) => {
      // v0.2.92: cross-check the catalog's (cross-project) `kind` against
      // this project's actual install rows before deciding what the
      // button does — see `resolveProjectScopedAction` for the full rationale.
      const hasRowForProject: boolean | null = installedKnownForSelectedProject
        ? $installedIds.has(entry.id)
        : null;
      const { kindOverride, action, pending } = resolveProjectScopedAction(
        entry.kind,
        hasRowForProject,
      );
      // `homeStatusLabel` owns every kind → text mapping (including
      // 'available' → 'Available'); route the override THROUGH it rather
      // than hardcoding the override's display text a second time here.
      const effectiveKind = kindOverride ?? entry.kind;
      return {
        entry,
        color: colorFor(entry),
        icon: iconFor(entry),
        effectiveKind,
        statusLabel: homeStatusLabel(effectiveKind),
        statusTone: homeStatusTone(effectiveKind),
        summary: cardSummary(entry.id, entry.description),
        primary: homePrimaryAction({
          id: entry.id,
          kind: entry.kind,
          ctaRoute: entry.cta_route,
          hasAction: action !== null,
          orchestratorInstalled: orchState.status === 'installed',
        }),
        action,
        pending,
      };
    })
  );

  let selectedCard = $state<AppCard | null>(null);

  // Toolbar state: filter (All / Installed / Available) and search. Both are
  // view-only — they never touch the catalog or the stores.
  let filter = $state<HomeFilter>('all');
  let query = $state('');

  // With "Advanced settings" off, internal components (catalog kind
  // 'subcomponent') are hidden unless they need attention; see
  // `filterHomeCards` / `isVisibleForMode`.
  const view = $derived(
    filterHomeCards(cards, { filter, query, showAdvanced: $advancedMode }, (c) => ({
      id: c.entry.id,
      name: c.entry.name,
      description: c.entry.description,
      summary: c.summary,
      kind: c.effectiveKind,
    })),
  );
  const internalCount = $derived(cards.filter((c) => isInternalComponent(c.effectiveKind)).length);
  const filtersActive = $derived(filter !== 'all' || query.trim() !== '');

  function clearFilters() {
    filter = 'all';
    query = '';
  }

  // ↻ — bypass the catalog's 15-minute cache (same `forceRefresh` the
  // Modules page's ↻ uses), then re-read this project's install rows so the
  // Install/Update buttons are re-resolved against fresh data.
  let refreshing = $state(false);

  async function handleRefresh() {
    if (refreshing) return;
    refreshing = true;
    try {
      const ok = await modules.forceRefresh();
      const project = $selectedProject;
      if (project) await modules.loadInstalledSpeculative(project.id);
      if (ok) {
        toast.success('Catalog checked for updates');
      } else {
        toast.error(`Catalog refresh failed: ${$modules.error || 'the launcher could not reach the catalog.'}`);
      }
    } finally {
      refreshing = false;
    }
  }

  function selectCard(c: AppCard) {
    selectedCard = selectedCard?.entry.id === c.entry.id ? null : c;
  }

  // Primary button for the 'dashboard' and 'open' cases (the module-action
  // case goes through `handleCardModuleAction`, 'details' through selectCard).
  function handlePrimary(c: AppCard) {
    if (c.primary === 'dashboard') {
      ui.openMcpDashboard();
    } else if (c.primary === 'open' && c.entry.cta_route) {
      window.location.assign(c.entry.cta_route);
    } else if (c.primary === 'module-action') {
      void handleCardModuleAction(c);
    } else {
      selectCard(c);
    }
  }

  // Click anywhere on the card (mouse shortcut; the buttons are the
  // keyboard path).
  function handleCardAction(c: AppCard) {
    // 1. Orchestrator MCP dashboard if running.
    if (c.entry.id === 'orchestrator' && orchState.status === 'installed') {
      ui.openMcpDashboard();
      return;
    }
    // 2. Subcomponent CTA (e.g. KG → /kg).
    if (c.entry.kind === 'subcomponent' && c.entry.cta_route) {
      window.location.assign(c.entry.cta_route);
      return;
    }
    // 3. Coming-soon: open the right sidebar with the description; the
    //    Learn-more CTA over there can later link to a roadmap page or
    //    waitlist form. We do NOT advance to install.
    selectCard(c);
  }

  // Per-card action (Reinstall / Retry / Update / Install) for actionable
  // kinds. The catalog `kind` → {label, method} mapping is centralised in
  // `resolveProjectScopedAction` (which itself wraps `moduleActionForKind` with
  // a project-scoped override — see its docstring) so Home, RightSidebar,
  // and ModuleCatalog stay in lockstep. install/update are per-project, so
  // a project must be selected (the button is disabled + tooltipped
  // otherwise). UPSERT-safe commands, so a double-click can't corrupt the
  // row. `c.action` (not a fresh `moduleActionForKind` call) is used here
  // so the dispatched command always matches what the button rendered.
  let cardActionBusyId = $state<string | null>(null);

  async function handleCardModuleAction(c: AppCard) {
    // The card component stops the click from also toggling the right
    // sidebar (HomeToolCard's button handlers call stopPropagation).
    const action = c.action;
    if (!action) return;
    // v0.2.92: backstop — the button is already rendered `disabled` while
    // `c.pending` is true (see the template), but a click that somehow
    // slips through (e.g. a queued event from just before the disabled
    // attribute landed) must not fire a guessed operation.
    if (c.pending) return;
    const project = $selectedProject;
    if (!project) {
      toast.error('Select a project first to install or update modules.');
      return;
    }
    cardActionBusyId = c.entry.id;
    // Toast key for the bell inbox: an error and a later success for the
    // SAME module action cancel out (auto-resolve).
    const toastKey = `module:${c.entry.id}:${action.method}`;
    console.info('[home] module action start', {
      module: c.entry.id,
      method: action.method,
      project: project.id,
    });
    try {
      const row =
        action.method === 'install'
          ? await modules.install(project.id, c.entry.id)
          : await modules.update(project.id, c.entry.id);

      // CRITICAL: install_module_for_project / update_module_for_project
      // resolve even when the CONTAINER START failed — but the resolved row
      // can be misleadingly clean (status='installed', last_error=null);
      // the real failure only surfaces once the catalog recomputes `kind`
      // to 'error'/'broken' (verified via live test 2026-06-06, RL docker
      // exit 125). So reload BOTH surfaces and inspect them together rather
      // than trusting the immediate row (see detectModuleErrorAfterAction).
      await modules.loadCatalog();
      await modules.loadInstalled(project.id);
      console.info('[home] module action returned row', {
        module: c.entry.id,
        status: row?.status,
        last_error: row?.last_error,
        container_name: row?.container_name,
      });
      const errMsg = detectModuleErrorAfterAction(
        c.entry.id,
        $modules.catalog,
        $modules.installed,
      );
      if (errMsg) {
        toast.error(`${c.entry.name}: ${errMsg}`, { key: toastKey });
      } else {
        // v0.2.92: word the success toast off `action.label`, not just
        // `action.method` — the fresh-install fallback (no row for this
        // project) and the broken/error Reinstall/Retry paths all share
        // method:'install', but only the latter two are actually
        // "re"-installs from this project's point of view.
        const successVerb =
          action.method === 'update'
            ? 'updated'
            : action.label === 'Install'
              ? 'installed'
              : 'reinstalled';
        toast.success(`${c.entry.name} ${successVerb}`, { key: toastKey });
      }
    } catch (err) {
      console.error('[home] module action threw', { module: c.entry.id, err });
      toast.error(err, { key: toastKey });
    } finally {
      cardActionBusyId = null;
    }
  }
</script>

<!-- v0.2.32 M1 (2026-05-23): per-route document title for browser/OS
     window-title consistency. -->
<svelte:head>
  <title>Home — VCT Launcher</title>
</svelte:head>

<div class="page">
  <div class="content">
    <div class="main-aurora">
      <div class="aurora-subtle aurora-subtle-1"></div>
      <div class="aurora-subtle aurora-subtle-2"></div>
    </div>

    <div class="main-inner">
      <!-- v0.2.22 Item #12: runtime-missing banner. Self-mounts/unmounts
           based on `system.has_podman` / `system.has_docker` in the
           orchestrator store. No-op when at least one runtime exists. -->
      <RuntimeMissingBanner />

      <!-- v0.2.97: subscription usage windows from the model gateway.
           Self-hides when the gateway is not running. -->
      <SubscriptionUsageCard />

      <!-- v0.2.105: machine-wide per-provider on/off switch. Self-hides when
           no model gateway (and so no vendor) is configured. -->
      <ModelProvidersCard />

      <div class="content-header">
        <div>
          <h1 class="content-title">Your Library</h1>
          <p class="content-subtitle">
            {#if cards.length === 0}
              No components yet
            {:else if view.visible.length === cards.length}
              {cards.length} component{cards.length !== 1 ? 's' : ''}
            {:else}
              Showing {view.visible.length} of {cards.length} components
            {/if}
          </p>
        </div>
      </div>

      <!-- One toolbar: filter, refresh, search. -->
      <div class="toolbar">
        <div class="seg" role="group" aria-label="Show">
          {#each HOME_FILTERS as f (f.id)}
            <button
              type="button"
              class="seg-btn"
              class:seg-on={filter === f.id}
              aria-pressed={filter === f.id}
              onclick={() => (filter = f.id)}
            >
              {f.label}
            </button>
          {/each}
        </div>
        <button
          type="button"
          class="tool-btn"
          aria-label="Check for updates"
          title="Check the catalog for new versions"
          disabled={refreshing}
          onclick={handleRefresh}
        >
          <svg class:spinning={refreshing} width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M21 12a9 9 0 1 1-2.64-6.36" />
            <path d="M21 3v6h-6" />
          </svg>
        </button>
        <div class="toolbar-spacer"></div>
        <label class="search">
          <span class="visually-hidden">Search components</span>
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="11" cy="11" r="7" />
            <path d="m20 20-3.5-3.5" />
          </svg>
          <input type="search" placeholder="Search components" bind:value={query} />
        </label>
      </div>

      {#if $advancedMode && internalCount > 0}
        <p class="mode-note">
          Advanced settings are on: internal components are shown too, marked “Advanced”.
        </p>
      {/if}

      {#if modulesState.loading && cards.length === 0}
        <div class="empty-state" role="status">
          <span class="spinner-lg" aria-hidden="true"></span>
          <p class="empty-text">Loading catalog…</p>
        </div>
      {:else if cards.length === 0}
        <div class="empty-state">
          <div class="empty-icon">
            <svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/>
              <path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>
            </svg>
          </div>
          <h2 class="empty-title">Catalog unavailable</h2>
          <p class="empty-text">
            Couldn't load the module catalog. Make sure the launcher is running
            and the orchestrator is reachable.
          </p>
          {#if modulesState.error}
            <p class="empty-error">{modulesState.error}</p>
          {/if}
          <button type="button" class="btn-3d btn-3d-ghost btn-3d-sm" disabled={refreshing} onclick={handleRefresh}>
            Try again
          </button>
        </div>
      {:else if view.visible.length === 0}
        <div class="empty-state">
          <h2 class="empty-title">Nothing matches</h2>
          <p class="empty-text">
            {#if view.hiddenInternal > 0}
              {view.hiddenInternal} internal component{view.hiddenInternal !== 1 ? 's match' : ' matches'}, but
              {view.hiddenInternal !== 1 ? 'they are' : 'it is'} hidden. Turn on Advanced settings in the top bar to see
              {view.hiddenInternal !== 1 ? 'them' : 'it'}.
            {:else}
              No component matches this filter or search.
            {/if}
          </p>
          {#if filtersActive}
            <button type="button" class="btn-3d btn-3d-ghost btn-3d-sm" onclick={clearFilters}>Clear filters</button>
          {/if}
        </div>
      {:else}
        <div class="card-grid">
          {#each view.visible as c (c.entry.id)}
            <!-- v0.2.92: while an install/retry/update is in flight the card
                 shows a spinner with the live stage, fed by the SAME
                 `module://install-progress` events the backend emits for
                 both `run_install` and `run_upgrade` (installer_engine.rs):
                 real phases, not an invented progress sequence. Falls back
                 to a plain "Installing…"/"Updating…" before the first event
                 arrives. The module action is rendered DISABLED (with the
                 reason as tooltip) when no project is selected — install/
                 update are per-project — or while `c.pending` is true: we
                 don't yet know whether this project has an install row, so
                 rather than guess Update vs Install we wait (CLAUDE.md
                 "Conservative defaults on best-effort paths"). -->
            <HomeToolCard
              name={c.entry.name}
              version={displayVersion(c.entry.version)}
              icon={c.icon}
              color={c.color}
              summary={c.summary}
              description={c.entry.description}
              statusLabel={c.statusLabel}
              statusTone={c.statusTone}
              comingSoonDetail={c.entry.kind === 'coming_soon'
                ? comingSoonDetail(c.entry.coming_soon_tier, c.entry.coming_soon_target)
                : null}
              advanced={isInternalComponent(c.effectiveKind)}
              selected={selectedCard?.entry.id === c.entry.id}
              primary={c.primary}
              actionLabel={c.action?.label ?? null}
              actionDisabledReason={!$selectedProject
                ? 'Select a project first'
                : c.pending
                  ? "Checking this project's install status…"
                  : null}
              busyLabel={cardActionBusyId === c.entry.id
                ? (installProgressLabel(modulesState.installProgress[c.entry.id] ?? null) ??
                  (c.action?.method === 'update' ? 'Updating…' : 'Installing…'))
                : null}
              onPrimary={() => handlePrimary(c)}
              onDetails={() => selectCard(c)}
              onCardClick={() => handleCardAction(c)}
            />
          {/each}
        </div>
        {#if view.hiddenInternal > 0}
          <p class="hidden-note">
            {view.hiddenInternal} internal component{view.hiddenInternal !== 1 ? 's are' : ' is'} hidden.
            Turn on Advanced settings in the top bar to show {view.hiddenInternal !== 1 ? 'them' : 'it'}.
          </p>
        {/if}
      {/if}
    </div>
  </div>

  <!-- v0.2.33 (Agent E, L11): pass the catalog entry's `kind` straight
       through so the right-rail Status row reads from the same source
       as the tile badge. Pre-v0.2.33 the right-rail inferred status
       from a static COMING_SOON_IDS lookup, which fell through to
       "Installed" for any module not in that list — leading to the
       user-reported drift on `vct-rl-reranker` (tile said Available,
       right-rail said Installed). -->
  <RightSidebar
    selectedApp={selectedCard ? {
      id: selectedCard.entry.id,
      name: selectedCard.entry.name,
      color: selectedCard.color,
      version: selectedCard.entry.version,
      catalogKind: selectedCard.entry.kind,
    } : null}
    onOpenActivation={() => ui.openActivation()}
  />
</div>

<style>
  .page {
    display: flex;
    height: 100%;
    overflow: hidden;
  }

  .content {
    flex: 1;
    position: relative;
    overflow-y: auto;
    overflow-x: hidden;
  }

  .main-aurora {
    position: absolute;
    inset: 0;
    pointer-events: none;
    overflow: hidden;
  }

  /* The aurora drifts while someone is using the window and holds still
     otherwise. Every frame of the drift re-renders two 120 px blurs and
     re-blurs every glass card above them (their backdrop-filter samples what
     is behind), so an endless drift kept an IDLE window busy at full frame
     rate — a field report measured ~17% of a 20-core machine (v0.2.106).
     It pauses after a minute without input (`data-user-idle`, set by
     lib/window-activity.ts) and whenever the window is hidden or minimised
     (`data-window-inactive`, app.css); the next input resumes it. */
  .aurora-subtle {
    position: absolute;
    border-radius: 50%;
    filter: blur(120px);
    opacity: 0.07;
    will-change: transform;
  }

  :global(:root[data-user-idle]) .aurora-subtle {
    animation-play-state: paused;
  }

  .aurora-subtle-1 {
    width: 600px;
    height: 400px;
    background: var(--color-teal);
    top: -100px;
    right: -150px;
    animation: aurora-drift 12s ease-in-out infinite;
  }

  .aurora-subtle-2 {
    width: 500px;
    height: 350px;
    background: var(--color-purple);
    bottom: -80px;
    left: -100px;
    animation: aurora-drift 12s ease-in-out infinite reverse;
  }

  @keyframes aurora-drift {
    0%, 100% { transform: translate(0, 0); }
    50% { transform: translate(40px, -30px); }
  }

  .main-inner {
    position: relative;
    z-index: 1;
    padding: 28px 32px;
  }

  .content-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 16px;
  }

  .content-title {
    font-size: 22px;
    font-weight: 800;
    color: var(--color-text);
    letter-spacing: -0.5px;
  }

  .content-subtitle {
    font-size: 13px;
    color: var(--color-mid);
    margin-top: 2px;
  }

  .empty-state {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    text-align: center;
    padding: 80px 20px;
  }

  .empty-icon {
    width: 72px;
    height: 72px;
    border-radius: 20px;
    display: flex;
    align-items: center;
    justify-content: center;
    background: rgba(255, 255, 255, 0.04);
    border: 1px solid rgba(255, 255, 255, 0.08);
    color: var(--color-muted);
    margin-bottom: 20px;
  }

  .empty-title {
    font-size: 18px;
    font-weight: 700;
    color: var(--color-text);
    margin-bottom: 8px;
  }

  .empty-text {
    font-size: 13px;
    color: var(--color-mid);
    max-width: 300px;
    margin-bottom: 24px;
  }

  .empty-error {
    font-size: 12px;
    color: #ff6b6b;
    max-width: 420px;
    margin: -12px 0 20px;
    overflow-wrap: anywhere;
  }

  .spinner-lg {
    width: 28px;
    height: 28px;
    margin-bottom: 14px;
    border: 3px solid rgba(var(--color-teal-rgb), 0.2);
    border-top-color: var(--color-teal);
    border-radius: 50%;
    animation: home-spin 0.8s linear infinite;
  }

  /* ─── Toolbar ─── */
  .toolbar {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px;
    margin-bottom: 18px;
  }

  .toolbar-spacer {
    flex: 1;
  }

  .seg {
    display: flex;
    border: 1px solid var(--color-border);
    border-radius: 8px;
    overflow: hidden;
  }

  .seg-btn {
    background: none;
    border: 0;
    color: var(--color-mid);
    padding: 9px 16px;
    min-height: 38px;
    cursor: pointer;
    font-family: inherit;
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.1em;
    text-transform: uppercase;
    transition: color 0.15s ease, background 0.15s ease;
  }

  .seg-btn + .seg-btn {
    border-left: 1px solid var(--color-border);
  }

  .seg-btn:hover {
    color: var(--color-text);
    background: var(--color-card);
  }

  .seg-btn.seg-on {
    background: var(--color-text);
    color: var(--color-bg);
    font-weight: 700;
  }

  .tool-btn {
    width: 38px;
    height: 38px;
    display: grid;
    place-items: center;
    border-radius: 8px;
    border: 1px solid var(--color-border);
    background: transparent;
    color: var(--color-mid);
    cursor: pointer;
  }

  .tool-btn:hover:not(:disabled) {
    border-color: var(--color-teal);
    color: var(--color-text);
  }

  .tool-btn:disabled {
    cursor: progress;
  }

  .spinning {
    animation: home-spin 0.9s linear infinite;
  }

  .search {
    position: relative;
    display: flex;
    align-items: center;
    color: var(--color-mid);
  }

  .search svg {
    position: absolute;
    left: 11px;
    pointer-events: none;
  }

  .search input {
    width: 250px;
    max-width: 100%;
    min-height: 38px;
    padding: 8px 12px 8px 33px;
    background: var(--color-bg2);
    border: 1px solid var(--color-border);
    border-radius: 8px;
    color: var(--color-text);
    font: inherit;
    font-size: 13px;
  }

  .search input::placeholder {
    color: var(--color-mid);
  }

  .search input:focus {
    border-color: rgba(var(--color-teal-rgb), 0.6);
  }

  .seg-btn:focus-visible,
  .tool-btn:focus-visible,
  .search input:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 2px;
  }

  .visually-hidden {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
  }

  .mode-note {
    font-size: 13px;
    color: #cdc3ff;
    background: rgba(var(--color-purple-rgb), 0.07);
    border: 1px dashed rgba(var(--color-purple-rgb), 0.5);
    border-radius: 8px;
    padding: 10px 14px;
    margin-bottom: 18px;
  }

  .hidden-note {
    text-align: center;
    font-size: 12.5px;
    color: var(--color-mid);
    margin-top: 18px;
  }

  /* ─── Card grid ─── */
  /* Equal fixed-width cards (HomeToolCard sets the width) that wrap and are
     centred, the last row included. A flex row has no grid tracks, so there
     is no filler behind the empty cells of a short last row. */
  .card-grid {
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    gap: 16px;
  }

  @keyframes home-spin {
    to {
      transform: rotate(360deg);
    }
  }
</style>
