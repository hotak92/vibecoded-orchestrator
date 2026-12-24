<script lang="ts">
  // Module catalog browser.
  //
  // - Lists modules from `list_module_catalog` (scans bundled_manifests +
  //   ~/.vct/modules).
  // - Cross-references with `list_installed_modules(project_id)` to mark
  //   "Installed" / "Enabled toggle" / "Uninstall".
  // - Tier-required modules with `is_licensed=false` show "Upgrade to Pro".
  // - Filter pills: All / Free / Pro / Installed. Search by name+description.
  // - "This project | All projects" (`$lib/scope`): the tiles below are the
  //   selected project's; "All projects" lists where each module is on
  //   (`ModuleAllProjects.svelte`) and installs or changes nothing.
  // - Install flow: clicking Install runs `install_module_for_project`. The
  //   Rust backend emits a single `module://install-complete` event; we
  //   currently render a busy spinner while waiting.

  import DialogRoot from '$lib/components/DialogRoot.svelte';
  import { onMount, onDestroy } from 'svelte';
  import { pollWhileActive } from '$lib/window-activity';
  import { invoke } from '@tauri-apps/api/core';
  import { goto } from '$app/navigation';
  import { modules, installedIds, loadProjectModuleReads } from '$lib/stores/modules';
  import { selectedProject, projects } from '$lib/stores/projects';
  import { license } from '$lib/stores/license';
  import { toast } from '$lib/stores/toast';
  import type { ModuleCatalogEntry } from '$lib/types/launcher';
  // v0.2.101 (Q4): the module tile's DB-migration repair action.
  import {
    loadModuleDbMigrationFailures,
    reapplyModuleDbMigrationsAction,
  } from '$lib/module-db-repair';
  import { getColorRgb, type BrandColor } from '$lib/color-rgb';
  import ModuleSecretsPrompt from '$lib/components/ModuleSecretsPrompt.svelte';
  import { startModuleInstall, type InstallOutcome, type RuntimeAvailability } from '$lib/module-install-flow';
  import { storeInstallDeps } from '$lib/module-install-deps';
  import DeprecationBanner from '$lib/components/DeprecationBanner.svelte';
  import ModuleAllProjects from '$lib/components/ModuleAllProjects.svelte';
  import NoProjectBanner from '$lib/components/NoProjectBanner.svelte';
  import ScopeSwitch from '$lib/layout/ScopeSwitch.svelte';
  import ScopeTitle from '$lib/layout/ScopeTitle.svelte';
  import { chooseScope, resolveScope, scopeSubject, type ScopeChoice } from '$lib/scope';
  // The launcher's two-line progress display (step / live detail / bar).
  import ProgressLines from '$lib/components/ProgressLines.svelte';
  // The activity registry: a catalog fetch that has to retry reports there.
  import { activity } from '$lib/stores/activity';
  // v0.2.33 (Agent E, 2026-05-25):
  //   - L9 banner+modal for aggregated manifest-parse errors.
  //   - L0 freshness indicator (stale / unavailable).
  //   - Dev-affordance toast (review §10.c).
  import ManifestParseErrorBanner from '$lib/components/ManifestParseErrorBanner.svelte';
  import ManifestParseErrorModal from '$lib/components/ManifestParseErrorModal.svelte';
  import L0StatusIndicator from '$lib/components/L0StatusIndicator.svelte';
  import DevAffordanceToast from '$lib/components/DevAffordanceToast.svelte';
  // v0.2.35 (Agent J): per-status display contract for the tile.
  // Replaces the previous inline gating (which conflated "row exists"
  // with "module healthy" and left status='error'/'broken' rows stuck
  // with only an Uninstall CTA — no retry path short of a full
  // Uninstall-then-Install loop).
  import {
    catalogRetryLines,
    installProgressLines,
    resolveTileDisplay,
    truncateLastError,
    statusBadgeLabel,
    detectModuleErrorAfterAction,
  } from '$lib/module-status-display';
  // v0.2.35 Agent M (2026-05-26): preflight modal shown when the
  // install-pipeline preflight (`check_container_runtime_available`)
  // returns `available: false`. Runs on every Install click — see the
  // handleInstall flow below for the gating logic.
  import InstallPreflightRuntimeModal from '$lib/components/InstallPreflightRuntimeModal.svelte';
  // v0.2.49 Stream D: license-gate helper. Used to gate the per-project
  // enable toggle on installed paid modules (so a user whose license
  // lapsed POST-install can't flip the enable bit until they re-activate)
  // and to add a hover tooltip on tiles for unlicensed paid modules.
  import { moduleIsLicenseGated, moduleNeedsLicense } from '$lib/license-gate';
  // Bug D (v0.2.49): per-project badge helper. Communicates the
  // per-project state ("installed here" / "installed elsewhere" /
  // "not installed") on every tile so a project switch no longer
  // makes modules look like they've disappeared — the row stays
  // visible, only the badge changes. See `module-per-project-display.ts`
  // for the resolution contract + why the catalog `kind` field is the
  // aggregate-install signal we discriminate against.
  import {
    resolvePerProjectBadge,
    perProjectBadgeClass,
    installedOnComputer,
    moduleIdsNeedingEnableState,
    type ProjectModuleReads,
  } from '$lib/module-per-project-display';
  // v0.2.91 decision #23 (F-3): the per-project enable control must drive
  // the mechanism that matches the module's install SCOPE. For a
  // global-scope module (one host-wide install row shared by every project)
  // the gate the MCP consults is `module_settings.enabled_for_project`,
  // resolved through a three-tier cascade — NOT `module_installs.enabled`,
  // which the checkbox below writes and which that gate never reads. So a
  // global-scope tile renders the tri-state cascade control instead, and
  // only project-scope tiles keep the checkbox. Decision logic + copy live
  // in `$lib/module-enable` (pure ⇒ unit-tested; this file is markup).
  import {
    MODULE_TRI_CHOICE_LABELS,
    moduleActiveChoice,
    moduleBadgeFor,
    moduleEffectiveLine,
    moduleLockReason,
    moduleTriChoiceToValue,
    installedTileUsesCascade,
    showsProjectSettingControl,
    type ModuleEnableState,
    type ModuleTriChoice,
  } from '$lib/module-enable';
  import { listen as tauriListen, tauriAvailable } from '$lib/tauri';
  // v0.2.106: what turning the RL reranker on does (opt-in, owner 2026-11-12).
  import { RL_RERANKER_MODULE_ID, rlOptInExplainer } from '$lib/rl-scoring-default';
  import RlRerankerStatusPanel from './RlRerankerStatusPanel.svelte';
  // v0.2.97 (lane V): the hub polls each module's `runtime.health_check`;
  // the tile shows the result as a pill (unknown is never shown as down).
  import {
    HEALTH_REFRESH_MS,
    resolveModuleHealthPill,
    type HealthSnapshot,
  } from '$lib/module-health';

  type Filter = 'all' | 'free' | 'pro' | 'installed';

  let filter = $state<Filter>('all');
  let search = $state('');
  let openActivation = $state(false);
  let openSecretsPrompt = $state<ModuleCatalogEntry | null>(null);

  // v0.2.35 Agent M (2026-05-26): preflight modal state. Opens when a
  // user clicks Install and the container-runtime preflight returns
  // `available: false`. The flow hands over a `resume` (kept in
  // `pendingInstallResume` below); the modal's "Detect again with success"
  // path calls it, so the user doesn't have to re-click the catalog button.
  let preflightModalOpen = $state(false);
  let preflightAvailability = $state<RuntimeAvailability | null>(null);
  // v0.2.33 (Agent E, L9): modal open state for the parse-error
  // detail view. Closed by default; opened from the banner click.
  let parseErrorModalOpen = $state(false);
  // v0.2.33 (Agent E): retry-in-flight flag for the L0 unavailable
  // banner. Local state — the store's `loading` flag is too coarse
  // (it gates initial render too).
  let l0Retrying = $state(false);
  // v0.2.33 (Agent E, L9): hash of parse-error payload last logged,
  // so a Modules-tab remount that returns the SAME errors doesn't
  // double-append the JSONL line on every re-render.
  let lastLoggedParseErrorsHash = $state('');

  let { onOpenActivation, onOpenSettings }: {
    onOpenActivation: () => void;
    onOpenSettings: () => void;
  } = $props();

  const project = $derived($selectedProject);
  const projectsState = $derived($projects);
  const mState = $derived($modules);
  // The store holds the rows of the project it read last. Until those are the
  // selected project's they say nothing about it: showing them would put
  // another project's modules, and its Uninstall, under this title.
  const installedKnown = $derived(
    !project || !tauriAvailable() || mState.installedProjectId === project.id,
  );
  const NONE_INSTALLED: ReadonlySet<string> = new Set();
  const installed = $derived<ReadonlySet<string>>(installedKnown ? $installedIds : NONE_INSTALLED);

  // ─── "This project | All projects" ────────────────────────────────────
  let scopeChoice = $state<ScopeChoice | null>(null);
  $effect.pre(() => {
    if (scopeChoice && scopeChoice.projectId !== project?.id) scopeChoice = null;
  });
  const scope = $derived(resolveScope(scopeChoice, project?.id));
  const allProjects = $derived(projectsState.projects);
  const catalogEntries = $derived(mState.catalog);

  // What each project has, read only while "All projects" is on screen.
  // Null = not read yet.
  let projectReads = $state<Record<string, ProjectModuleReads> | null>(null);
  let readsSeq = 0;
  async function loadProjectReads() {
    const seq = ++readsSeq;
    if (scope !== 'all') {
      // Things change in the project view: read again on the way back.
      projectReads = null;
      return;
    }
    const reads = await loadProjectModuleReads(
      invoke,
      allProjects.map((p) => p.id),
      moduleIdsNeedingEnableState(catalogEntries),
    );
    if (seq === readsSeq) projectReads = reads;
  }
  $effect(() => {
    // `installed` changes when an install started here finishes.
    void installed;
    void loadProjectReads();
  });

  /** "Open <name>": the project in the top bar, and this page on it (also
   *  when it is the one already selected). */
  function openProject(id: string) {
    scopeChoice = null;
    projects.select(id);
  }

  // Long descriptions are clamped to a few lines so one verbose module does
  // not stretch its whole row; "Show more" opens that module alone in a
  // centred dialog with the full text, leaving the grid untouched.
  let descModule = $state<ModuleCatalogEntry | null>(null);
  const tier = $derived($license.cache?.orchestrator_tier ?? 'free');

  // ─── v0.2.91 decision #23 — global-scope enable state, per project ────
  //
  // Resolved cascade state (explicit / host-wide / effective + provenance)
  // keyed by module_id, for the installed GLOBAL-scope modules only. Absent
  // key = not loaded (or the read failed); the control renders a disabled
  // placeholder rather than guessing a position, because guessing is what
  // makes an inherited value read as a local choice.
  let enableStates = $state<Record<string, ModuleEnableState>>({});
  let enableBusy = $state<string | null>(null);
  let unlistenEnable: (() => void) | undefined;
  /** The project `enableStates` belongs to, and the newest read of it. */
  let enableStatesFor: string | null = null;
  let enableSeq = 0;

  /**
   * The global-scope modules whose control needs cascade state.
   *
   * Keyed off the CATALOG (host-wide install signal), not off
   * `installedIds` — a global module's single install row has
   * `project_id IS NULL`, so it is absent from this project's installed
   * list even though it is installed and gateable. See
   * `showsProjectSettingControl`.
   */
  function globalScopeInstalledIds(): string[] {
    return mState.catalog
      .filter(
        (m) =>
          // Union of BOTH places the control can render: the "available"
          // tile of a host-wide install, and the "installed" tile of a
          // global-scope module that also has a per-project row. Loading
          // state for a superset is cheap; a control whose state never
          // loaded renders permanently disabled, which is worse.
          showsProjectSettingControl(m) ||
          (installedTileUsesCascade(m) && installed.has(m.id)),
      )
      .map((m) => m.id);
  }

  /**
   * Refresh the cascade state for every global-scope installed module.
   * Soft-fail per module: one failed read leaves that control in its
   * placeholder state instead of blanking the tile (the same posture as
   * `RlRerankerStatusPanel`'s independent reads).
   */
  async function loadEnableStates() {
    const seq = ++enableSeq;
    const id = project?.id ?? null;
    if (enableStatesFor !== id) {
      enableStatesFor = id;
      enableStates = {};
    }
    if (!id) return;
    const ids = globalScopeInstalledIds();
    const next: Record<string, ModuleEnableState> = {};
    await Promise.all(
      ids.map(async (moduleId) => {
        try {
          next[moduleId] = await invoke<ModuleEnableState>('module_enable_state', {
            projectId: id,
            moduleId,
          });
        } catch (e) {
          console.warn(`[ModuleCatalog] module_enable_state(${moduleId}) failed:`, e);
        }
      }),
    );
    if (seq === enableSeq) enableStates = next;
  }

  /**
   * Write (or CLEAR) this project's override. The backend returns the
   * RE-RESOLVED state; render from that, never from the requested value —
   * the requested value cannot say which tier ends up answering.
   */
  async function chooseEnable(moduleId: string, choice: ModuleTriChoice) {
    if (!project) return;
    const id = project.id;
    enableBusy = moduleId;
    try {
      const state = await invoke<ModuleEnableState>(
        'module_set_enabled_for_project_v2',
        {
          projectId: id,
          moduleId,
          value: moduleTriChoiceToValue(choice),
        },
      );
      if (enableStatesFor === id) enableStates = { ...enableStates, [moduleId]: state };
    } catch (e) {
      toast.error(
        `Failed to change enable state: ${e instanceof Error ? e.message : String(e)}`,
      );
      await loadEnableStates();
    } finally {
      enableBusy = null;
    }
  }

  onMount(async () => {
    await modules.loadCatalog();
    if (project) {
      await modules.loadInstalled(project.id);
    }
    await loadEnableStates();
    // v0.2.101 (Q4): which tiles owe a DB-migration repair.
    void loadDbMigrationFailures();
    // The host-wide panel (Preferences → Module defaults) writes the SAME cascade and
    // fires this event. Without the listener a tile left open in another view
    // would keep showing a provenance line that is no longer true.
    tauriListen<{ project_id: string; module_id: string; enabled: boolean }>(
      'module:enabled-for-project-changed',
      () => {
        void loadEnableStates();
        void loadProjectReads();
      },
    ).then((un) => {
      unlistenEnable = un;
    });
  });

  onDestroy(() => {
    unlistenEnable?.();
  });

  $effect(() => {
    // Reload installed list when project changes.
    if (project) {
      modules.loadInstalled(project.id);
    }
  });

  $effect(() => {
    // An install or update started in another project ends by reading THAT
    // project's rows: read the ones on screen again. Not after a failure,
    // which offers "Try again" instead.
    if (!project || installedKnown || mState.installedLoading || mState.installedLoadError) return;
    void modules.loadInstalled(project.id);
  });

  $effect(() => {
    // Re-resolve the cascade whenever the project or the installed set
    // changes — both change WHICH modules have a control and what it shows.
    void project;
    void installed;
    void loadEnableStates();
  });

  // v0.2.33 (Agent E, L9): persist every fresh batch of parse errors
  // to `<install>/state/logs/launcher_errors.jsonl` (or
  // `~/.vct/launcher_errors.jsonl` when no install root is resolvable).
  // The Rust command swallows write errors — this side effect is
  // purely "best-effort logging for postmortem". We guard against
  // double-logging the same payload by hashing module_id|source|error
  // tuples; a remount that re-reads the same store state won't re-write.
  $effect(() => {
    const errs = mState.parseErrors;
    if (errs.length === 0) {
      // Reset so the next non-empty batch logs.
      lastLoggedParseErrorsHash = '';
      return;
    }
    const hash = errs
      .map((e) => `${e.module_id}|${e.source}|${e.error}`)
      .join('\n');
    if (hash === lastLoggedParseErrorsHash) return;
    lastLoggedParseErrorsHash = hash;
    void invoke<string>('log_manifest_parse_errors', { errors: errs }).catch(
      (e) => {
        // Soft-fail: the Rust side already swallows write errors,
        // so the only way we land here is a transport / argument
        // error. Surface to console for the dev who's looking.
        console.warn('[ModuleCatalog] log_manifest_parse_errors failed:', e);
      },
    );
  });

  async function reloadCatalog() {
    l0Retrying = true;
    try {
      await modules.loadCatalog();
    } finally {
      l0Retrying = false;
    }
  }

  // v0.2.34 (Agent C): always-visible ↻ refresh button — additive
  // surface to L0StatusIndicator's stale/unavailable banners. The
  // existing reloadCatalog goes through `list_module_catalog` which
  // honours the 15-min DB-backed TTL; the manual refresh path here
  // calls `refresh_module_catalog` (via modules.forceRefresh) which
  // bypasses the cache. Why separate: clicking ↻ in the happy-path
  // must do something visible — going through the cached path would
  // be a silent no-op on second click within 15 minutes.
  let manualRefreshing = $state(false);

  async function handleManualRefresh() {
    if (manualRefreshing) return;
    manualRefreshing = true;
    try {
      const ok = await modules.forceRefresh();
      if (!ok) {
        // forceRefresh stores the error on the store; surface it
        // through the toast so the user sees something concrete
        // (the store-level `error` text is already rendered at the
        // bottom of the catalog as a fallback, but that's far from
        // the click target).
        const errText = mState.error || 'Refresh failed.';
        toast.error(`Catalog refresh failed: ${errText}`);
      }
    } finally {
      manualRefreshing = false;
    }
  }

  // v0.2.34 (Agent C): "Fetched 3m ago" display next to the refresh
  // button. Derives from `l0Status` (which carries either `fetched_at`
  // or `cached_fetched_at`). The `now` tick state forces re-evaluation
  // of the relative-time string once per minute so the user sees the
  // counter advance without having to re-trigger a fetch.
  let now = $state(Date.now());

  // v0.2.97 (lane V): module health from the hub (`module_health_snapshot`),
  // re-read every HEALTH_REFRESH_MS while the catalog is open. A failed read
  // keeps the last snapshot but every pill then reads "unknown".
  let healthSnapshot = $state<HealthSnapshot | null>(null);
  let healthError = $state<string | null>(null);
  async function loadHealth() {
    try {
      healthSnapshot = await invoke<HealthSnapshot>('module_health_snapshot');
      healthError = null;
    } catch (e) {
      healthError = e instanceof Error ? e.message : String(e);
    }
  }
  $effect(() => {
    void loadHealth();
    return pollWhileActive(loadHealth, HEALTH_REFRESH_MS);
  });

  // v0.2.101 (owner ruling Q4): modules whose last DB-migration apply
  // reported errors — recorded by the install/update engine, cleared by a
  // clean apply. Read once per catalog mount and after every repair click;
  // the tile's "Re-apply DB migrations" button renders ONLY for ids in
  // this map. A failed read keeps the last map (repair stays reachable;
  // the record is the source, not the network).
  let dbMigrationFailures = $state<Map<string, string>>(new Map());
  let reapplyingMigrationsId = $state<string | null>(null);
  async function loadDbMigrationFailures() {
    try {
      dbMigrationFailures = await loadModuleDbMigrationFailures({ invoke });
    } catch (e) {
      console.warn('list_module_db_migration_failures failed', e);
    }
  }
  async function handleReapplyDbMigrations(m: ModuleCatalogEntry) {
    reapplyingMigrationsId = m.id;
    try {
      const outcome = await reapplyModuleDbMigrationsAction(
        { invoke, toast },
        m.id,
      );
      if (outcome === 'ok') {
        // The backend cleared the record on the clean apply; re-read so
        // the button disappears without a catalog reload.
        await loadDbMigrationFailures();
      }
    } finally {
      reapplyingMigrationsId = null;
    }
  }

  $effect(() => {
    return pollWhileActive(() => {
      now = Date.now();
    }, 60 * 1000);
  });

  function fetchedAtIso(status: typeof mState.l0Status): string | null {
    if (!status) return null;
    if (status.kind === 'ok') return status.fetched_at;
    if (status.kind === 'stale') return status.cached_fetched_at;
    return null; // 'unavailable' has no timestamp surface
  }

  function relativeFetched(iso: string | null, _tick: number): string {
    if (!iso) return '';
    const t = Date.parse(iso);
    if (Number.isNaN(t)) return '';
    const deltaMs = Math.max(0, _tick - t);
    const sec = Math.floor(deltaMs / 1000);
    if (sec < 30) return 'just now';
    if (sec < 60) return `${sec}s ago`;
    const min = Math.floor(sec / 60);
    if (min < 60) return `${min}m ago`;
    const hr = Math.floor(min / 60);
    if (hr < 24) return `${hr}h ago`;
    const day = Math.floor(hr / 24);
    return `${day}d ago`;
  }

  const lastFetchedLabel = $derived(
    relativeFetched(fetchedAtIso(mState.l0Status), now),
  );

  async function dismissDevHint() {
    await modules.dismissDevAffordance();
  }

  // Bug 33: hide private-test modules from non-admin users. Admin
  // (server-classified via LS_ADMIN_VARIANT_IDS) sees ALL modules
  // including ones still in pre-release. Missing visibility field
  // defaults to public.
  const isAdminUser = $derived(tier === 'admin');

  function matchesVisibility(m: ModuleCatalogEntry): boolean {
    const v = m.visibility ?? 'public';
    if (v === 'public') return true;
    return isAdminUser;
  }

  function matchesFilter(m: ModuleCatalogEntry): boolean {
    const isInstalled = scope === 'all'
      ? installedOnComputer(m)
      : installed.has(m.id) || m.kind === 'bundled' || m.kind === 'installed' ||
        m.kind === 'subcomponent';
    if (filter === 'installed') return isInstalled;
    if (filter === 'free') return !m.license_required;
    if (filter === 'pro') return m.license_required;
    return true;
  }

  function matchesSearch(m: ModuleCatalogEntry): boolean {
    if (!search.trim()) return true;
    const q = search.toLowerCase();
    return (
      m.name.toLowerCase().includes(q) ||
      m.description.toLowerCase().includes(q) ||
      m.id.toLowerCase().includes(q)
    );
  }

  const visible = $derived(
    mState.catalog.filter((m) => matchesVisibility(m) && matchesFilter(m) && matchesSearch(m))
  );

  // The number on the "Installed" pill: this project's install rows, or under
  // "All projects" the entries that filter shows.
  const installedCount = $derived(
    scope === 'all'
      ? mState.catalog.filter((m) => matchesVisibility(m) && installedOnComputer(m)).length
      : installed.size,
  );

  // v0.2.31 Layer 1: surface a top-of-catalog banner for any INSTALLED
  // module that has been marked deprecated. We don't show banners for
  // available-but-uninstalled modules — the badge in the card is enough
  // there; the banner is reserved for "you're actually using something
  // that's going away" signal.
  const deprecatedInstalled = $derived(
    mState.catalog.filter(
      (m) => m.deprecated && (installed.has(m.id) || m.kind === 'installed'),
    ),
  );

  function initials(name: string): string {
    return name
      .split(/[\s-_]+/)
      .filter(Boolean)
      .slice(0, 2)
      .map((s) => s[0]?.toUpperCase() ?? '')
      .join('');
  }

  function colorFor(id: string): string {
    // Stable pseudo-random pick from the brand palette.
    let h = 0;
    for (let i = 0; i < id.length; i++) h = (h * 31 + id.charCodeAt(i)) >>> 0;
    const palette = ['teal', 'purple', 'pink'];
    return palette[h % palette.length];
  }

  // Install of a module that is not installed yet: the ONE shared flow
  // (`$lib/module-install-flow`, also used by the Home card and drawer):
  // project + licence gates, the container-runtime preflight on EVERY click
  // (v0.2.35 Agent M; an Err = broken install, surfaced and never bypassed,
  // v0.2.97 R12), install, reload + inspect, missing-secret prompt. This
  // tile only supplies its UI reactions.
  let pendingInstallResume: (() => Promise<InstallOutcome>) | null = null;

  const installDeps = storeInstallDeps<ModuleCatalogEntry>({
    onNeedsProject: () => alert('Select a project from the menu bar first.'),
    onNeedsActivation: () => onOpenActivation(),
    onRuntimeMissing: (availability, resume) => {
      // Open the modal and remember how to resume, so "Detect again →
      // available" continues the install without a second click. The
      // install only starts once the modal calls back via Proceed.
      preflightAvailability = availability;
      pendingInstallResume = resume;
      preflightModalOpen = true;
    },
    onNeedsSecret: (m) => (openSecretsPrompt = m),
  });

  async function handleInstall(m: ModuleCatalogEntry) {
    await startModuleInstall(m, project?.id, installDeps);
  }

  // v0.2.35 Agent M (2026-05-26): preflight modal callbacks.
  //
  // onProceed fires after a successful "Detect again" inside the modal
  // (the modal has already updated its own `available` state to true).
  // Resume the install against the originally-clicked module.
  //
  // onCancel fires for the Cancel button, the Escape key, or a backdrop
  // click. Discard the pending install — the user has explicitly aborted.
  function handlePreflightProceed() {
    const resume = pendingInstallResume;
    pendingInstallResume = null;
    preflightAvailability = null;
    if (resume) {
      void resume();
    }
  }

  function handlePreflightCancel() {
    pendingInstallResume = null;
    preflightAvailability = null;
  }

  async function handleUninstall(m: ModuleCatalogEntry) {
    if (!project) return;
    const sure = confirm(`Uninstall ${m.name}? Module data is preserved unless you check Purge.`);
    if (!sure) return;
    try {
      await modules.uninstall(project.id, m.id, false);
    } catch (e) {
      alert(`Uninstall failed: ${e instanceof Error ? e.message : String(e)}`);
    }
  }

  async function handleUpdate(m: ModuleCatalogEntry) {
    if (!project) {
      alert('Select a project from the menu bar first.');
      return;
    }
    const toastKey = `module:${m.id}:update`;
    const id = project.id;
    try {
      await modules.update(id, m.id);
      // Same caveat as the install flow: re-read catalog + installed and inspect
      // the recomputed kind — the resolved row can be misleadingly clean.
      await modules.loadCatalog();
      await modules.loadInstalled(id);
      const errMsg = detectModuleErrorAfterAction(m.id, $modules.catalog, $modules.installed);
      if (errMsg) {
        toast.error(`${m.name}: ${errMsg}`, { key: toastKey });
      } else {
        toast.success(`${m.name} updated`, { key: toastKey });
      }
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      toast.error(`Update failed: ${msg}`, { key: toastKey });
    }
  }

  // v0.2.35 (Agent J): the update gating lives in
  // `$lib/module-status-display` (`resolveTileDisplay`'s `can_update`), so
  // unit tests cover the full matrix without a Svelte runtime. v0.2.100:
  // the ordering there is `resolveCanUpdate` over the ONE strict X.Y.Z
  // comparator (`$lib/version-compare`); an unreadable version yields
  // `can_update: false` + `version_unreadable`, rendered in the title row.

  // v0.2.35 (Agent J): retry-install handler. Calls the SAME
  // `install_module_for_project` Tauri command as the first-time
  // install path — the v0.2.34 UPSERT contract (Agent A) means the
  // existing error/broken row is overwritten rather than triggering
  // a UNIQUE-constraint crash. Keeps `handleInstall`'s missing-secret
  // detection so the retry path can also surface the Open-Secrets prompt
  // if the previous failure was a secret omission and the user hasn't
  // fixed it yet.
  async function handleRetryInstall(m: ModuleCatalogEntry) {
    await handleInstall(m);
  }

  /** Centralized tier display label. Capitalizes "pro"/"mao"/"enterprise"/"admin". */
  function tierLabel(min: string | null | undefined): string {
    if (!min) return 'Free';
    return min.charAt(0).toUpperCase() + min.slice(1);
  }

  async function handleToggleEnabled(m: ModuleCatalogEntry, enabled: boolean) {
    if (!project) return;
    try {
      await modules.setEnabled(project.id, m.id, enabled);
    } catch (e) {
      alert(`Toggle failed: ${e instanceof Error ? e.message : String(e)}`);
    }
  }

  // NEW-3 (2026-05-28): "Start" affordance for service/container modules
  // whose container_name is NULL after install. Invokes the generic
  // `start_module_container` Tauri command which calls
  // `start_container_after_install` (already used by the Phase-1E
  // auto-start path — just wasn't reachable for `runtime.type="service"`
  // before the gate widening).
  let startingModuleId = $state<string | null>(null);

  async function handleStartContainer(m: ModuleCatalogEntry) {
    if (!project) {
      alert('Select a project from the menu bar first.');
      return;
    }
    const id = project.id;
    startingModuleId = m.id;
    try {
      await invoke('start_module_container', {
        projectId: id,
        moduleId: m.id,
      });
      await modules.loadInstalled(id);
    } catch (e) {
      alert(`Start failed: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      startingModuleId = null;
      // The start reported on the install-progress event (image rebuild or
      // pull, then the container); nothing else clears it for a start.
      modules.clearInstallProgress(m.id);
    }
  }

  function isLongRunningRuntime(runtimeType: string | undefined): boolean {
    return runtimeType === 'container' || runtimeType === 'service';
  }

  // v0.2.102 (W5-B, OD-11): the generic per-module Restart. Reuses the
  // same backend pipeline the retired RL-specific command used
  // (`restart_module_container` → stop + re-launch via the manifest).
  // Confirm-gated: restarting drops whatever the container is doing
  // mid-flight (e.g. an in-progress training run), so the user says so
  // first — the same gate Uninstall uses.
  let restartingModuleId = $state<string | null>(null);

  async function handleRestartContainer(m: ModuleCatalogEntry) {
    if (!project) {
      alert('Select a project from the menu bar first.');
      return;
    }
    const sure = confirm(
      `Restart ${m.name}? Its container is stopped and started again — ` +
        'anything it is doing right now (e.g. an in-flight training run) is dropped.',
    );
    if (!sure) return;
    const id = project.id;
    restartingModuleId = m.id;
    try {
      await invoke('restart_module_container', {
        projectId: id,
        moduleId: m.id,
      });
      toast.success(`${m.name} container restarted`);
      await modules.loadInstalled(id);
    } catch (e) {
      alert(`Restart failed: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      restartingModuleId = null;
    }
  }

  function getInstalledRow(m: ModuleCatalogEntry) {
    return installedKnown ? (mState.installed.find((r) => r.module_id === m.id) ?? null) : null;
  }

  // v0.2.31 — module-deprecation surface (Layer 1, GUI).
  //
  // Build a hover-tooltip string for the DEPRECATED badge. Mirrors the
  // dashboard banner content but condensed to fit a `title=` attribute.
  function deprecationTooltip(m: ModuleCatalogEntry): string {
    if (!m.deprecated) return '';
    const parts: string[] = [
      m.deprecation_message || 'This module has been marked deprecated.',
    ];
    if (m.deprecation_eol_date) parts.push(`EOL: ${m.deprecation_eol_date}.`);
    if (m.deprecation_migration_url) {
      parts.push(`Migration guide: ${m.deprecation_migration_url}`);
    }
    return parts.join(' ');
  }

  // One-shot desktop notification. Fires the FIRST time we see a deprecated
  // catalog entry for a given (project_id, module_id) pair; subsequent
  // sessions skip via the launcher.db `module_deprecation_seen` row.
  //
  // v0.2.31 graceful degradation: `@tauri-apps/plugin-notification` is NOT
  // in the launcher's deps yet (verified by reading package.json on
  // 2026-05-23). Instead we surface a console.warn that the launcher's dev
  // tools / GUI logs render; the row in `module_deprecation_seen` still
  // gets inserted so re-sessions don't re-spam the console.
  // TODO(v0.2.32): swap console.warn for the Tauri notification plugin
  // once the dep is added (`pnpm add @tauri-apps/plugin-notification` +
  // `cargo add tauri-plugin-notification`).
  async function maybeFireDeprecationToast(m: ModuleCatalogEntry): Promise<void> {
    if (!m.deprecated || !project) return;
    try {
      const seen = await invoke<boolean>('has_module_deprecation_been_seen', {
        projectId: project.id,
        moduleId: m.id,
      });
      if (seen) return;
      // Mark BEFORE rendering so a concurrent mount in another window
      // doesn't double-fire. INSERT OR IGNORE on the SQLite side
      // serialises this.
      const inserted = await invoke<boolean>('mark_module_deprecation_seen', {
        projectId: project.id,
        moduleId: m.id,
      });
      if (!inserted) return;
      // Console-log degradation path — see TODO above.
      console.warn(
        `[vct] Module "${m.name}" is deprecated. ${deprecationTooltip(m)}`,
      );
    } catch (e) {
      // Soft-fail — never block the catalog render on a notification path.
      console.debug('[vct] deprecation-toast check failed:', e);
    }
  }

  $effect(() => {
    // Side-effect: when the catalog or project changes, look for
    // newly-deprecated modules and fire the one-shot notification per
    // (project, module) pair. Bounded by `module_deprecation_seen`.
    if (!project) return;
    for (const m of mState.catalog) {
      if (m.deprecated) {
        // Fire-and-forget; per-call errors land in console.debug above.
        void maybeFireDeprecationToast(m);
      }
    }
  });
</script>

<!--
  v0.2.91 decision #23 (F-3 / F-4) — the per-project enable control for a
  GLOBAL-scope module.

  ONE snippet, rendered from TWO tile states, because a global-scope module
  reaches both and the control must exist in both:

    * `installed` — this project also has its own install row (a module that
      predates global scope, or was installed per-project once);
    * `available` — the ordinary case. The single install row has
      `project_id IS NULL`, so `list_installed_modules(project_id)` does not
      return it and the tile falls through to the "available" branch with an
      `Installed globally` badge. Rendering the control only in the first
      branch would leave it invisible exactly where it matters.

  Three positions, not a checkbox: the cascade has an explicit per-project
  row, a host-wide default, and a fail-open system default, so "no row" and
  "row = false" are different states — and only the third position can
  return to inheriting once a user has clicked (F-4).

  `enableState === undefined` means the read failed: render disabled and say
  so, rather than guessing a position (a guessed position is the lie).
-->
{#snippet enableCascadeControl(m: ModuleCatalogEntry, tileLicenseGated: boolean, inDialog = false)}
  {@const enableState = enableStates[m.id]}
  <!-- v0.2.100 W5R-02: while the module's effect is LOCKED (the RL scoring
       lock, served by the backend as `lock_reason`) no position is
       highlighted — the stored row is not the live state — every button is
       disabled, and the line below leads with "Off" and the reason. -->
  {@const lockReason = enableState === undefined ? null : moduleLockReason(enableState)}
  <div class="mc-enable" data-testid="mc-enable-cascade">
    <div class="mc-enable-seg" role="group" aria-label="{m.name} for this project">
      {#each ['inherit', 'on', 'off'] as const as choice (choice)}
        <button
          class="mc-enable-btn"
          class:mc-enable-active={enableState !== undefined &&
            moduleActiveChoice(enableState) === choice}
          aria-pressed={enableState !== undefined &&
            moduleActiveChoice(enableState) === choice}
          disabled={tileLicenseGated ||
            enableState === undefined ||
            lockReason !== null ||
            enableBusy !== null}
          title={lockReason !== null
            ? lockReason
            : tileLicenseGated
              ? 'License required to change enable state. Re-activate the license to manage this module.'
              : undefined}
          onclick={() => chooseEnable(m.id, choice)}
        >
          {MODULE_TRI_CHOICE_LABELS[choice]}
        </button>
      {/each}
      {#if !inDialog && rlOptInExplainer(m.id)}
        <!-- The long opt-in explanation used to sit in the card and made it
             several times taller than its neighbours; it lives in the
             Details dialog now, and its first words on hover. -->
        <button
          type="button"
          class="mc-enable-info"
          title={rlOptInExplainer(m.id)}
          aria-label="How {m.name} works for this project"
          onclick={() => (descModule = m)}
        >?</button>
      {/if}
    </div>
    <p class="mc-enable-line">
      {#if enableState === undefined}
        Enable state unavailable — could not read this project's setting.
      {:else}
        {moduleEffectiveLine(enableState)}
        {@const badge = moduleBadgeFor(enableState)}
        <span
          class="mc-enable-badge"
          class:mc-enable-badge-user={badge.kind === 'user'}
          class:mc-enable-badge-auto={badge.kind === 'auto'}>{badge.label}</span
        >
      {/if}
    </p>
    {#if inDialog && rlOptInExplainer(m.id)}
      <p class="mc-enable-line" data-testid="mc-enable-opt-in">{rlOptInExplainer(m.id)}</p>
    {/if}
  </div>
{/snippet}

<div class="catalog">
  <div class="catalog-header">
    <div>
      <ScopeTitle page="Modules" subject={scopeSubject(scope, project?.name)} />
      <p class="catalog-subtitle">
        {#if scope === 'project' && project}
          Installing into <span class="proj-name">{project.name}</span> ({project.host})
        {:else if allProjects.length === 0}
          Create a project first to install modules
        {:else}
          Where each module is on. Open a project to install a module or turn it on or off.
        {/if}
      </p>
    </div>
    <input
      type="text"
      class="search-input"
      placeholder="Search modules…"
      bind:value={search}
    />
  </div>

  <div class="scope-row">
    <ScopeSwitch
      {project}
      total={allProjects.length}
      value={scope}
      onchange={(next) => (scopeChoice = chooseScope(next, project?.id))}
    />
  </div>
  {#if !project && allProjects.length > 0}
    <NoProjectBanner section="only its modules, and to install new ones" />
  {/if}

  <!-- v0.2.35 (a11y, Agent O): the filter pills are toggle buttons whose
       "active" state was previously color-only. Adding aria-pressed makes
       the toggle state programmatically queryable; screen readers
       announce "pressed" / "not pressed" along with the label so users
       know which filter is active without relying on visual styling. -->
  <div class="filters" role="group" aria-label="Catalog filters">
    {#each ['all', 'free', 'pro', 'installed'] as f}
      <button
        type="button"
        class="filter-pill"
        class:active={filter === f}
        aria-pressed={filter === f}
        onclick={() => (filter = f as Filter)}
      >
        {f.charAt(0).toUpperCase() + f.slice(1)}
        {#if f === 'installed'}
          <span class="filter-count">{installedCount}</span>
        {/if}
      </button>
    {/each}
    <!-- v0.2.34 (Agent C): always-visible refresh button, mounted
         UNCONDITIONALLY (NOT inside L0StatusIndicator's status-gated
         render). Bypasses the 15-min DB-backed TTL via
         `refresh_module_catalog` so the user has a reliable manual
         force-refresh path — particularly important for the
         "publisher uploaded their L0 entry mid-session" case where
         the 15-min stale-empty cache would otherwise lock the user
         out of fresh data. -->
    <div class="refresh-cluster">
      {#if lastFetchedLabel}
        <span class="last-fetched" aria-label="Catalog last fetched">
          Fetched {lastFetchedLabel}
        </span>
      {/if}
      <button
        type="button"
        class="refresh-btn"
        onclick={handleManualRefresh}
        disabled={manualRefreshing}
        aria-label="Refresh module catalog"
        title="Refresh catalog (bypasses 15-min cache)"
      >
        {#if manualRefreshing}
          <span class="spinner-sm" aria-hidden="true"></span>
          <span class="refresh-label">Refreshing…</span>
        {:else}
          <span class="refresh-icon" aria-hidden="true">↻</span>
          <span class="refresh-label">Refresh</span>
        {/if}
      </button>
    </div>
  </div>

  <!-- v0.2.33 (Agent E): L0 freshness indicator + L9 parse-error
       banner. Banner is placed above DeprecationBanner so the user
       reads "catalog couldn't be parsed → deprecated modules →
       catalog body" top-to-bottom. -->
  <L0StatusIndicator
    status={mState.l0Status}
    onRetry={reloadCatalog}
    retrying={l0Retrying}
  />
  <ManifestParseErrorBanner
    errors={mState.parseErrors}
    onOpen={() => (parseErrorModalOpen = true)}
  />

  {#each deprecatedInstalled as m (m.id)}
    <DeprecationBanner module={m} />
  {/each}

  {#if mState.loading && visible.length === 0}
    <!-- A fetch that has to retry (up to 5 attempts, minutes of waiting)
         says which attempt is next and when; before that, the plain text. -->
    {@const retry = catalogRetryLines($activity.running)}
    {#if retry}
      <div class="catalog-empty" data-testid="catalog-retry">
        <ProgressLines line1={retry.line1} line2={retry.line2} fallback="Loading catalog" align="center" />
      </div>
    {:else}
      <div class="catalog-empty">Loading catalog…</div>
    {/if}
  {:else if allProjects.length === 0}
    <!-- v0.2.32 V2 (2026-05-23): with no project at all the subtitle above
         already says "Create a project first". Showing "No modules in
         catalog yet" in parallel is misleading (the catalog has plenty —
         it's the install target that's missing), so the body says what to
         do. With projects but none selected, "All projects" is shown. -->
    <div class="catalog-empty">
      <p>Modules install into a specific project.</p>
      <p class="hint">Create a project first using the menu bar above.</p>
    </div>
  {:else if visible.length === 0}
    <div class="catalog-empty">
      {#if mState.catalog.length === 0}
        <p>No modules in catalog yet.</p>
        <p class="hint">
          Bundled manifests live in <span class="mono">~/.vct/bundled_manifests</span>;
          installed modules live in <span class="mono">~/.vct/modules</span>.
        </p>
      {:else}
        <p>No modules match the current filter.</p>
      {/if}
    </div>
  {:else if scope === 'project' && project && !installedKnown}
    <div class="catalog-empty" data-testid="installed-unknown" role="status">
      {#if mState.installedLoadError}
        Could not read which modules {project.name} has: {mState.installedLoadError}
        <button type="button" class="refresh-btn" onclick={() => modules.loadInstalled(project.id)}>Try again</button>
      {:else}
        Reading the modules of {project.name}…
      {/if}
    </div>
  {:else if scope === 'all'}
    <ModuleAllProjects
      modules={visible}
      projects={allProjects}
      reads={projectReads}
      onopen={openProject}
    />
  {:else}
    <div class="card-grid">
      {#each visible as m (m.id)}
        {@const installRow = getInstalledRow(m)}
        {@const color = colorFor(m.id)}
        {@const installing = mState.installingId === m.id}
        {@const progress = mState.installProgress[m.id] ?? null}
        {@const display = resolveTileDisplay(m, installRow, installing, progress)}
        <!-- Bug D (v0.2.49): per-project badge resolved alongside the
             tile-display contract. Hoisted to the top of the {#each}
             so the inline `{@const}` is valid (Svelte 5 requires
             const tags to be the immediate child of a block). -->
        {@const ppBadge = resolvePerProjectBadge(m, installRow)}
        {@const healthPill = resolveModuleHealthPill(healthSnapshot, m.id, project?.id ?? null, healthError)}
        <div class="module-card glass-card" style:--accent="rgb({getColorRgb(color as BrandColor)})">
          <div class="card-head">
            <div class="card-icon" style:background="rgba({getColorRgb(color as BrandColor)}, 0.12)" style:border-color="rgba({getColorRgb(color as BrandColor)}, 0.25)">
              <span style:color="rgb({getColorRgb(color as BrandColor)})">{initials(m.name)}</span>
            </div>
            <div class="card-title-block">
              <div class="card-title-row">
                <h3 class="card-name">{m.name}</h3>
                {#if m.license_required}
                  <!-- v0.2.49 Stream D: enriched tier badge tooltip when
                       the module is paid AND the user lacks a valid
                       license. Catches the "I clicked Install and got a
                       weird Activate dialog" surprise by signalling the
                       gate before the user clicks. -->
                  {@const badgeGated = moduleNeedsLicense(m) && !m.is_licensed}
                  <span
                    class="tier-badge"
                    class:tier-gated={badgeGated}
                    title={badgeGated
                      ? `${tierLabel(m.min_orchestrator_tier === 'free' ? 'pro' : m.min_orchestrator_tier)} license required to install or configure this module.`
                      : `${tierLabel(m.min_orchestrator_tier === 'free' ? 'pro' : m.min_orchestrator_tier)} tier`}
                  >
                    {tierLabel(m.min_orchestrator_tier === 'free' ? 'pro' : m.min_orchestrator_tier)}
                  </span>
                {:else}
                  <span class="tier-badge tier-free">Free</span>
                {/if}
                {#if m.deprecated}
                  <!-- v0.2.31 Layer 1: deprecation badge. Hover tooltip
                       carries the full message + EOL date + migration URL. -->
                  <span class="tier-badge tier-deprecated" title={deprecationTooltip(m)}>
                    Deprecated
                  </span>
                {/if}
                <!-- V52-F (v0.2.52): "Update available" pip rendered at the
                     card-head level so users see pending updates BEFORE
                     scrolling to the card-footer button. The button below
                     remains the actionable surface (click → handleUpdate);
                     this badge is purely informational and only renders
                     for the `installed` branch with `can_update=true`.

                     Wording is the spec's "Update available: vX.Y.Z"
                     (full target version) so the user knows what they
                     would be moving to without expanding the card. -->
                {#if display.kind === 'installed' && display.can_update}
                  <span
                    class="tier-badge tier-update-available"
                    title="A newer version is available. Click 'Update' below to apply."
                    data-testid="badge-update-available"
                  >
                    Update available: v{m.version}
                  </span>
                {/if}
                <!-- v0.2.100 (WP-08, F-W1-03): an installed or catalog version
                     that is not X.Y.Z cannot be ordered, so the tile shows
                     that instead of a verdict (never "update available",
                     never silently "current"). -->
                {#if display.kind === 'installed' && display.version_unreadable}
                  <span
                    class="tier-badge tier-catalog-warning"
                    title="The installed or catalog version is not in X.Y.Z form, so the launcher cannot tell whether an update exists."
                    data-testid="badge-version-unreadable"
                  >
                    {display.version_unreadable}
                  </span>
                {/if}
                <!-- Bug D (v0.2.49): per-project status badge.
                     Resolved at the top of the {#each} (ppBadge const).
                     Always rendered so a project switch reads as
                     "same list, different per-row context" rather
                     than "modules disappeared". See
                     module-per-project-display.ts for the palette. -->
                <span
                  class="pp-badge {perProjectBadgeClass(ppBadge.kind)}"
                  title={ppBadge.tooltip}
                  data-testid="pp-badge"
                  data-pp-kind={ppBadge.kind}
                >
                  {ppBadge.label}
                </span>
                {#if healthPill}
                  <!-- v0.2.97 (lane V): runtime.health_check status. -->
                  <span
                    class="pp-badge pp-badge-health-{healthPill.state}"
                    title={healthPill.tooltip}
                    data-testid="module-health-pill"
                    data-health={healthPill.state}
                  >
                    {healthPill.label}
                  </span>
                {/if}
              </div>
              <p class="card-meta">
                <span class="mono">v{m.version}</span> · {m.category}
              </p>
            </div>
          </div>
          <p class="card-desc clamped">{m.description || 'No description provided.'}</p>
          <!-- v0.2.100 (WP-08, F-W1-03): the backend's catalog warning (module
               no longer in the catalog, or versions that cannot be ordered) —
               set by `modules.rs`, never rendered before. -->
          {#if m.catalog_warning}
            <p class="card-catalog-warning" data-testid="catalog-warning">{m.catalog_warning}</p>
          {/if}
          {#if display.kind === 'errored'}
            <!-- v0.2.35 (Agent J): error/broken tile — explicit
                 "Reason: …" label with click-to-expand for long
                 errors. The full `last_error` payload is still
                 available via the `<details>` element so triage
                 (especially in support / bug-report flows) doesn't
                 require copy-pasting from launcher.db. -->
            {@const truncated = truncateLastError(display.last_error)}
            <div class="card-error card-error-labelled" data-testid="card-error-labelled">
              <div class="card-error-head">
                <span class="card-error-label">
                  {statusBadgeLabel(display.status)}:
                </span>
                <span class="card-error-msg" data-testid="card-error-msg">
                  {truncated.display || 'no details recorded'}
                </span>
              </div>
              {#if truncated.truncated && display.last_error}
                <details class="card-error-details">
                  <summary>Show full error</summary>
                  <pre class="card-error-full">{display.last_error}</pre>
                </details>
              {/if}
            </div>
          {:else if installRow?.last_error}
            <!-- Historic last_error on a recovered row — kept
                 unlabelled to match the pre-v0.2.35 behavior so we
                 don't regress the happy path. The reconciler normally
                 clears this on a successful subsequent install. -->
            <div class="card-error">
              {installRow.last_error}
            </div>
          {/if}
          <div class="card-footer">
            {#if display.kind === 'bundled'}
              <!-- Bug 16: launcher itself — no Install/Uninstall. The head
                   badge already says "Bundled"; the footer says what that
                   means for the user. -->
              <span class="card-footer-note">Ships with VCO, nothing to set.</span>
            {:else if display.kind === 'included'}
              <!-- Bug 16: KG / Code Graph — shipped with orchestrator. The
                   head badge says "Included"; the parent is in Details. -->
              {#if display.cta_route}
                <button
                  class="btn-3d btn-3d-ghost btn-3d-sm"
                  onclick={() => goto(display.cta_route)}
                >
                  → Open dashboard
                </button>
              {/if}
            {:else if display.kind === 'installed'}
              <!-- Installed: toggle + (optional Update) + (optional Start) + Uninstall -->
              <!-- v0.2.49 Stream D: per-tile license gate for the enable
                   toggle. If the module is paid AND the orchestrator-tier
                   license is missing/expired, disable the toggle so a
                   user whose license lapsed POST-install can't flip the
                   enable bit until they re-activate. Update + Uninstall
                   buttons stay clickable — Update needs to be reachable
                   so a user can pull a fix that doesn't itself need the
                   license, and Uninstall is always a reversible exit. -->
              {@const tileLicenseGated = moduleIsLicenseGated(m, $license.cache)}
              {#if installedTileUsesCascade(m)}
                <!-- Global scope ⇒ cascade control, unconditionally. Keyed on
                     SCOPE, not on the catalog kind: if the two ever disagree
                     for a global-scope module, falling back to the checkbox
                     would restore the F-3 placebo (a control writing a column
                     the gate never reads). -->
                {@render enableCascadeControl(m, tileLicenseGated)}
              {:else}
                <!-- PROJECT-scope module: `module_installs.enabled` IS the
                     per-project gate (one install row per project), so the
                     checkbox is correct here and stays. -->
                <label
                  class="enabled-toggle"
                  class:license-gated={tileLicenseGated}
                  title={tileLicenseGated
                    ? 'License required to change enable state. Re-activate the license to manage this module.'
                    : undefined}
                >
                  <input
                    type="checkbox"
                    checked={display.install_row.enabled}
                    disabled={tileLicenseGated}
                    aria-disabled={tileLicenseGated ? 'true' : undefined}
                    onchange={(e) => handleToggleEnabled(m, (e.target as HTMLInputElement).checked)}
                    aria-label="Enable or disable {m.name}"
                  />
                  <span>Enabled</span>
                </label>
              {/if}
              {#if display.can_update}
                <button
                  class="btn-3d btn-3d-primary btn-3d-sm"
                  onclick={() => handleUpdate(m)}
                  disabled={installing}
                  aria-label="Update {m.name} from version {display.install_row.module_version} to version {m.version}"
                >
                  Update v{display.install_row.module_version} → v{m.version}
                </button>
              {/if}
              <!-- v0.2.101 (owner ruling Q4): DB-migration repair. Rendered
                   ONLY when this module's last apply reported errors (the
                   recorded state the install/update engine writes on a
                   soft-failed apply); a clean re-apply clears the record and
                   the button disappears on the next read. -->
              {#if dbMigrationFailures.has(m.id)}
                <button
                  class="btn-3d btn-3d-ghost btn-3d-sm"
                  data-testid="reapply-db-migrations"
                  onclick={() => void handleReapplyDbMigrations(m)}
                  disabled={reapplyingMigrationsId === m.id}
                  title={`The last DB-migration apply reported errors: ${dbMigrationFailures.get(m.id) ?? 'unknown'}`}
                >
                  {reapplyingMigrationsId === m.id ? 'Re-applying…' : 'Re-apply DB migrations'}
                </button>
              {/if}
              <!-- NEW-3 (2026-05-28): "Start" button — defence-in-depth for
                   service/container modules whose container was never created
                   (e.g. because the old gate excluded runtime.type="service").
                   Condition: no container_name recorded AND runtime is a
                   long-running type. -->
              {#if !display.install_row.container_name && isLongRunningRuntime(m.runtime_type)}
                <button
                  class="btn-3d btn-3d-primary btn-3d-sm"
                  onclick={() => handleStartContainer(m)}
                  disabled={startingModuleId === m.id || !project}
                  aria-label="Start {m.name} container"
                  data-testid="btn-start-container"
                >
                  {startingModuleId === m.id ? 'Starting…' : 'Start'}
                </button>
              {:else if display.install_row.container_name && isLongRunningRuntime(m.runtime_type)}
                <!-- v0.2.102 (W5-B, OD-11): the generic Restart — the tile
                     affordance that subsumes the retired RL-specific
                     command. Confirm-gated in the handler. -->
                <button
                  class="btn-3d btn-3d-secondary btn-3d-sm"
                  onclick={() => handleRestartContainer(m)}
                  disabled={restartingModuleId === m.id || !project}
                  aria-label="Restart {m.name} container"
                  data-testid="btn-restart-container"
                  title="Stop and start this module's container (in-flight work is dropped)"
                >
                  {restartingModuleId === m.id ? 'Restarting…' : 'Restart'}
                </button>
              {/if}
              <button
                class="btn-3d btn-3d-ghost btn-3d-sm"
                onclick={() => handleUninstall(m)}
                aria-label="Uninstall {m.name}"
                data-testid="btn-uninstall"
              >
                Uninstall
              </button>
              <!-- A start from this tile reports where it is: a missing
                   image is rebuilt or pulled first (minutes), so the two
                   lines appear under the buttons while Start says
                   "Starting…". Nothing before the first report. -->
              {#if startingModuleId === m.id}
                {@const startLines = installProgressLines(progress)}
                {#if startLines}
                  <div class="install-lines" data-testid="module-start-progress">
                    <ProgressLines
                      line1={startLines.line1}
                      line2={startLines.line2}
                      done={startLines.done}
                      total={startLines.total}
                      startedAtMs={startLines.startedAtMs}
                      fallback="Starting"
                    />
                  </div>
                {/if}
              {/if}
            {:else if display.kind === 'errored'}
              <!-- v0.2.35 (Agent J): retry + uninstall pair for
                   status='error' (install pipeline failed) and
                   status='broken' (reconciler found ~/.vct/modules/<id>
                   missing on startup). Same Tauri command for both —
                   `install_module_for_project` (UPSERT under v0.2.34
                   Agent A's contract) overwrites the existing row. -->
              <button
                class="btn-3d btn-3d-primary btn-3d-sm"
                onclick={() => handleRetryInstall(m)}
                disabled={installing || !project}
                aria-label="Retry installing {m.name}"
                data-testid="btn-retry"
              >
                Retry install
              </button>
              <button
                class="btn-3d btn-3d-ghost btn-3d-sm"
                onclick={() => handleUninstall(m)}
                aria-label="Uninstall {m.name}"
                data-testid="btn-uninstall"
              >
                Uninstall
              </button>
            {:else if display.kind === 'installing'}
              <!-- In-flight install/retry/update. Once a progress event has
                   arrived (v0.2.67) it is shown in the launcher's two-line
                   form: line 1 = the stage ("Building image - step 18/34"),
                   line 2 = what the step is doing + elapsed minutes, and a
                   bar when the step has a real total. Before the first
                   event: the static "Installing…" spinner. -->
              {#if display.lines}
                <div class="install-lines" data-testid="module-install-progress">
                  <ProgressLines
                    line1={display.lines.line1}
                    line2={display.lines.line2}
                    done={display.lines.done}
                    total={display.lines.total}
                    startedAtMs={display.lines.startedAtMs}
                    fallback="Installing"
                  />
                </div>
              {:else}
                <span class="status-badge status-badge-bundled">
                  <span class="spinner-sm" aria-hidden="true"></span>
                  Installing…
                </span>
              {/if}
            {:else if display.kind === 'available' && display.needs_license}
              <!-- Not installed + tier-required + unlicensed: activate, not "upgrade". -->
              <button
                class="btn-3d btn-3d-secondary btn-3d-sm"
                onclick={onOpenActivation}
                aria-label="Activate {tierLabel(m.min_orchestrator_tier)} license for {m.name}"
              >
                Activate license
              </button>
            {:else}
              <!-- display.kind === 'available' && !needs_license -->
              {@const repairOnly = showsProjectSettingControl(m)}
              <button
                class="btn-3d btn-3d-sm"
                class:btn-3d-primary={!repairOnly}
                class:btn-3d-ghost={repairOnly}
                onclick={() => handleInstall(m)}
                disabled={installing || !project}
                aria-label="{repairOnly ? 'Reinstall' : 'Install'} {m.name}"
                title={repairOnly
                  ? 'Already installed for every project. Reinstall repairs a damaged install; it does not turn the module on or off.'
                  : undefined}
                data-testid="btn-install"
              >
                {repairOnly ? 'Reinstall' : 'Install'}
              </button>
              {#if showsProjectSettingControl(m)}
                <!-- v0.2.91 decision #23 (F-3): a GLOBAL-scope module that IS
                     installed on this host lands here — its one install row
                     has `project_id IS NULL`, so this project has no row and
                     the tile reads as "available" (the badge says "Installed
                     globally"). The per-project gate is real and settable in
                     this state, so the control renders. Install stays as the
                     repair affordance for a damaged global install; it is
                     not the enable path and never was. -->
                {@render enableCascadeControl(m, moduleIsLicenseGated(m, $license.cache))}
              {/if}
            {/if}
            <button
              type="button"
              class="card-details-btn"
              onclick={() => (descModule = m)}
              aria-haspopup="dialog"
            >
              Details
            </button>
          </div>
        </div>
      {/each}
    </div>
  {/if}

  {#if mState.error}
    <div class="msg msg-error">{mState.error}</div>
  {/if}
</div>

<!-- v0.2.33 (Agent E): L9 parse-error detail modal, paired with the
     banner above. Reload calls back into the store. -->
<ManifestParseErrorModal
  open={parseErrorModalOpen}
  errors={mState.parseErrors}
  onClose={() => (parseErrorModalOpen = false)}
  onReload={async () => {
    await reloadCatalog();
    // If the reload cleared the parse errors, the user has nothing
    // left to inspect — close the modal so they see the clean catalog.
    if (mState.parseErrors.length === 0) {
      parseErrorModalOpen = false;
    }
  }}
/>

<!-- v0.2.33 (Agent E, review §10.c): dev-affordance toast. Mounted
     here so it surfaces over the entire Modules tab, not just the
     catalog grid. Render is gated on `devAffordanceHint != null`,
     which the Rust side already cross-references with the
     `paid-modules/` + env-var + dismissed checks. -->
<DevAffordanceToast
  hint={mState.devAffordanceHint}
  onDismiss={dismissDevHint}
/>

<!-- v0.2.35 Agent M (2026-05-26): install-pipeline preflight modal.
     Renders when `handleInstall` calls `check_container_runtime_available`
     and gets `available: false`. The modal owns its own "Detect again"
     retry loop; only the "available now" branch calls back into the
     install flow via `handlePreflightProceed`. -->
<InstallPreflightRuntimeModal
  bind:open={preflightModalOpen}
  availability={preflightAvailability}
  onProceed={handlePreflightProceed}
  onCancel={handlePreflightCancel}
/>

<!-- Missing-secret prompt (shared with the Home page). -->
<ModuleSecretsPrompt
  module={openSecretsPrompt}
  onClose={() => (openSecretsPrompt = null)}
  onOpenSecrets={onOpenSettings}
/>

{#if descModule}
  <DialogRoot open={true} onClose={() => (descModule = null)} width="560px" ariaLabel={descModule.name}>
    {#snippet header()}
      <h2 class="desc-dialog-title">{descModule?.name}</h2>
      <p class="card-meta"><span class="mono">v{descModule?.version}</span> · {descModule?.category}</p>
    {/snippet}
    {#snippet body()}
      {@const dm = descModule}
      {#if dm}
        <p class="desc-dialog-text">{dm.description || 'No description provided.'}</p>
        <dl class="desc-dialog-info">
          {#if dm.compatibility_hosts.length}
            <dt>Hosts</dt>
            <dd>{dm.compatibility_hosts.join(', ')}</dd>
          {/if}
          {#if dm.kind === 'subcomponent' && dm.parent_id}
            <dt>Included with</dt>
            <dd>{dm.parent_id}</dd>
          {/if}
        </dl>
        <!-- The same per-project control the card shows (a global module
             installed on this host, or one with its own install row here),
             with its full explanation, which the card no longer carries. -->
        {#if scope === 'project' && project && (showsProjectSettingControl(dm) || (getInstalledRow(dm) && installedTileUsesCascade(dm)))}
          <h3 class="desc-dialog-sub">For {project.name}</h3>
          {@render enableCascadeControl(dm, moduleIsLicenseGated(dm, $license.cache), true)}
        {/if}
        {#if scope === 'project' && project && dm.id === RL_RERANKER_MODULE_ID}
          <!-- The reranker's training status, the same panel its config page
               shows (weights, last training, data collected, the gate). -->
          <h3 class="desc-dialog-sub">Training</h3>
          <RlRerankerStatusPanel projectId={project.id} />
        {/if}
      {/if}
    {/snippet}
    {#snippet footer()}
      <button type="button" class="btn-3d btn-3d-sm" onclick={() => (descModule = null)}>Close</button>
    {/snippet}
  </DialogRoot>
{/if}

<style>
  .catalog {
    position: relative;
    z-index: 1;
  }

  /* v0.2.32 V1 (2026-05-23): align the search input vertically with the
     H1+subtitle block instead of pinning to the top edge. Previously
     `flex-start` placed the input at the H1's top, leaving a visual gap
     below it that read as "input disconnected from the title". */
  .catalog-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 12px 20px;
    margin-bottom: 14px;
  }

  .scope-row {
    display: flex;
    margin-bottom: 14px;
  }

  .catalog-subtitle {
    font-size: 13px;
    color: var(--color-mid);
    margin-top: 2px;
  }

  .proj-name {
    color: var(--color-teal);
    font-weight: 600;
  }

  .search-input {
    width: 240px;
    max-width: 100%;
    padding: 8px 14px;
    background: rgba(255, 255, 255, 0.04);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 10px;
    color: var(--color-text);
    font-size: 12px;
    outline: none;
  }
  .search-input:focus {
    border-color: rgba(0, 191, 166, 0.5);
  }

  .filters {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-bottom: 16px;
    align-items: center;
  }

  /* v0.2.34 (Agent C): refresh cluster on the right edge of the
     filter row. Uses `margin-left: auto` so the existing filter
     pills stay left-anchored regardless of how many fit. */
  .refresh-cluster {
    margin-left: auto;
    display: flex;
    align-items: center;
    gap: 10px;
  }

  .last-fetched {
    font-size: 11px;
    color: var(--color-muted);
    white-space: nowrap;
  }

  .refresh-btn {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 12px;
    background: rgba(255, 255, 255, 0.04);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 999px;
    color: var(--color-mid);
    font-size: 11px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.15s ease;
  }
  .refresh-btn:hover:not(:disabled) {
    color: var(--color-text);
    border-color: rgba(0, 191, 166, 0.3);
    background: rgba(0, 191, 166, 0.08);
  }
  .refresh-btn:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }
  .refresh-icon {
    font-size: 13px;
    line-height: 1;
  }
  .refresh-label {
    font-size: 11px;
  }

  .filter-pill {
    padding: 5px 12px;
    background: rgba(255, 255, 255, 0.04);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 999px;
    color: var(--color-mid);
    font-size: 11px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.15s ease;
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .filter-pill:hover {
    color: var(--color-text);
  }

  .filter-pill.active {
    background: rgba(0, 191, 166, 0.12);
    border-color: rgba(0, 191, 166, 0.3);
    color: var(--color-teal);
  }

  .filter-count {
    background: rgba(0, 191, 166, 0.2);
    border-radius: 999px;
    padding: 0 6px;
    font-size: 10px;
  }

  .catalog-empty {
    padding: 60px 20px;
    text-align: center;
    color: var(--color-mid);
    font-size: 13px;
  }

  .catalog-empty .hint {
    font-size: 11px;
    color: var(--color-muted);
    margin-top: 8px;
  }

  .card-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
    gap: 16px;
  }

  .module-card {
    padding: 18px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  .card-head {
    display: flex;
    align-items: flex-start;
    gap: 12px;
  }

  .card-icon {
    width: 44px;
    height: 44px;
    border-radius: 12px;
    border: 1px solid;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }

  .card-icon span {
    font-size: 14px;
    font-weight: 800;
    letter-spacing: 0.5px;
  }

  .card-title-block {
    flex: 1;
    min-width: 0;
  }

  .card-title-row {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }

  .card-name {
    font-size: 14px;
    font-weight: 800;
    color: var(--color-text);
  }

  .tier-badge {
    font-size: 9px;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 999px;
    background: rgba(123, 95, 255, 0.15);
    color: var(--color-purple);
    text-transform: uppercase;
    letter-spacing: 0.5px;
  }

  .tier-badge.tier-free {
    background: rgba(0, 191, 166, 0.12);
    color: var(--color-teal);
  }

  /* v0.2.31 Layer 1: deprecated badge. Amber to read as "warning, but
     not error" — the module keeps working until EOL. */
  .tier-badge.tier-deprecated {
    background: rgba(255, 159, 28, 0.14);
    color: rgb(255, 159, 28);
    cursor: help;
  }

  /* v0.2.100 (WP-08): version-unreadable / catalog-warning badges. The same
     amber as the deprecated badge — "warning, not error": the module keeps
     working, the launcher just cannot give an update verdict. */
  .tier-badge.tier-catalog-warning {
    background: rgba(255, 159, 28, 0.14);
    color: rgb(255, 159, 28);
    cursor: help;
  }
  .card-catalog-warning {
    margin: 0 0 8px;
    font-size: 12px;
    line-height: 1.45;
    color: rgb(255, 159, 28);
  }

  /* v0.2.49 Stream D: tier badge for unlicensed paid modules. Subtle
     red-tinted variant to signal "this is gated" without screaming —
     the actual blocking happens in the Install button → Activate
     license flow below. cursor:help cues the title-attribute
     tooltip is the next step. */
  .tier-badge.tier-gated {
    background: rgba(231, 76, 60, 0.16);
    color: #ff8a7e;
    cursor: help;
  }

  /* V52-F (v0.2.52): "Update available" badge. Pink-tinted (the brand
     accent for actionable-but-not-urgent surfaces — sits between the
     teal "Free" and amber "Deprecated"). cursor:help cues the
     tooltip; the actual click target is the Update button in the
     card-footer. Width is auto so longer version strings (1.10.0,
     0.2.10-rc1) don't truncate. */
  .tier-badge.tier-update-available {
    background: rgba(255, 79, 160, 0.16);
    color: var(--color-pink);
    cursor: help;
  }

  /* Bug D (v0.2.49): per-project status badge family. Shares the same
     pill geometry as the tier badge so they line up cleanly in the
     card title row. Colors map to semantic categories:
       - bundled / included → purple/teal (orchestrator-shipped)
       - enabled-here → green (active in this project)
       - disabled-here → muted grey-amber (installed, toggled off)
       - installed-here → teal (steady-state installed, non-toggleable)
       - installed-elsewhere → mid-grey (the headline Bug D fix —
                                          "this module IS installed but
                                          not in this project")
       - not-installed → muted (no install anywhere)
     cursor:help cues that hovering reveals the tooltip with longer
     copy explaining the badge meaning. */
  .pp-badge {
    font-size: 9px;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 999px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    cursor: help;
    white-space: nowrap;
  }

  .pp-badge.pp-badge-bundled {
    background: rgba(123, 95, 255, 0.12);
    color: var(--color-purple, #b29bff);
  }
  .pp-badge.pp-badge-included {
    background: rgba(0, 191, 166, 0.08);
    color: var(--color-teal);
  }
  .pp-badge.pp-badge-enabled {
    background: rgba(46, 204, 113, 0.16);
    color: rgb(76, 217, 134);
  }
  .pp-badge.pp-badge-disabled {
    background: rgba(255, 159, 28, 0.12);
    color: rgb(255, 159, 28);
  }
  .pp-badge.pp-badge-installed {
    background: rgba(0, 191, 166, 0.12);
    color: var(--color-teal);
  }
  .pp-badge.pp-badge-elsewhere {
    background: rgba(255, 255, 255, 0.06);
    color: var(--color-mid);
    border: 1px solid rgba(255, 255, 255, 0.12);
  }
  .pp-badge.pp-badge-none {
    background: rgba(255, 255, 255, 0.03);
    color: var(--color-muted);
  }
  /* v0.2.97 (lane V): health pills — brand teal (up), brand pink (down),
     neutral (unknown: nothing observed, never styled like a failure). */
  .pp-badge.pp-badge-health-up {
    background: rgba(0, 191, 166, 0.12);
    color: var(--color-teal);
  }
  .pp-badge.pp-badge-health-down {
    background: rgba(255, 79, 160, 0.12);
    color: var(--color-pink);
  }
  .pp-badge.pp-badge-health-unknown {
    background: rgba(255, 255, 255, 0.06);
    color: var(--color-mid);
    border: 1px dashed rgba(255, 255, 255, 0.16);
  }

  /* Bug 16: kind-aware status badges. */
  .status-badge {
    font-size: 10px;
    font-weight: 700;
    padding: 4px 10px;
    border-radius: 999px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
  }
  .status-badge-bundled {
    background: rgba(123, 95, 255, 0.12);
    color: var(--color-purple, #b29bff);
    border: 1px solid rgba(123, 95, 255, 0.3);
  }

  .card-meta {
    font-size: 11px;
    color: var(--color-muted);
    margin-top: 2px;
  }

  .card-desc {
    font-size: 12px;
    color: var(--color-mid);
    line-height: 1.5;
    flex: 1;
  }
  .card-desc.clamped {
    flex: 0 0 auto;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }
  .desc-dialog-title {
    margin: 0;
    font-size: 18px;
  }
  .desc-dialog-text {
    margin: 0;
    font-size: 14px;
    line-height: 1.6;
    color: var(--color-light, #e8ecf8);
    white-space: pre-line;
  }
  .desc-dialog-info {
    display: grid;
    grid-template-columns: max-content 1fr;
    gap: 4px 14px;
    margin: 14px 0 0;
    font-size: 12px;
  }
  .desc-dialog-info dt {
    color: var(--color-mid);
  }
  .desc-dialog-info dd {
    margin: 0;
  }
  .desc-dialog-sub {
    margin: 18px 0 8px;
    font-size: 11px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    color: var(--color-mid);
  }

  .card-error {
    padding: 6px 10px;
    background: rgba(255, 79, 160, 0.08);
    border: 1px solid rgba(255, 79, 160, 0.2);
    border-radius: 8px;
    color: var(--color-pink);
    font-size: 10px;
  }

  /* v0.2.35 (Agent J): labelled variant for error/broken tiles. The
     label tag ("Install failed:" / "Files missing:") goes in bold; the
     message body stays inline so a short error reads as one line. */
  .card-error-labelled {
    font-size: 11px;
    line-height: 1.4;
  }
  .card-error-head {
    display: flex;
    gap: 6px;
    align-items: baseline;
    flex-wrap: wrap;
  }
  .card-error-label {
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.4px;
    font-size: 10px;
    flex-shrink: 0;
  }
  .card-error-msg {
    word-break: break-word;
    flex: 1;
    min-width: 0;
  }
  .card-error-details {
    margin-top: 6px;
    font-size: 10px;
  }
  .card-error-details summary {
    cursor: pointer;
    color: var(--color-pink);
    text-decoration: underline;
    text-underline-offset: 2px;
  }
  .card-error-full {
    margin-top: 4px;
    padding: 6px 8px;
    background: rgba(0, 0, 0, 0.25);
    border-radius: 6px;
    color: var(--color-text);
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    font-size: 10px;
    white-space: pre-wrap;
    word-break: break-word;
    max-height: 200px;
    overflow-y: auto;
  }

  /* The footer sits at the bottom of every card (the description no longer
     grows), and wraps: the per-project control takes a whole line, which it
     could not do in a row that never wrapped. Details is always last. */
  .card-footer {
    margin-top: auto;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px 10px;
    padding-top: 10px;
    border-top: 1px solid rgba(255, 255, 255, 0.06);
  }
  .card-footer-note {
    font-size: 11px;
    color: var(--color-mid);
  }
  .card-details-btn {
    margin-left: auto;
    padding: 0;
    background: none;
    border: none;
    color: var(--color-teal);
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
  }
  .card-details-btn:focus-visible,
  .mc-enable-info:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 2px;
  }

  /* In-flight install: the two progress lines take the footer's width. */
  .install-lines {
    flex: 1 1 100%;
    min-width: 0;
  }

  .enabled-toggle {
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: 11px;
    color: var(--color-mid);
    cursor: pointer;
  }

  .enabled-toggle input {
    accent-color: var(--color-teal);
  }

  /* v0.2.49 Stream D: gated state for the per-project enable toggle on
     installed paid modules whose license has lapsed. cursor:help cues
     the tooltip; opacity + saturate match the Configure-tab body gating
     so the GUI feels consistent across surfaces. */
  .enabled-toggle.license-gated {
    opacity: 0.55;
    cursor: help;
    filter: saturate(0.6);
  }
  .enabled-toggle.license-gated input {
    cursor: not-allowed;
  }

  /* v0.2.91 decision #23: tri-state cascade control for global-scope
     modules. Segmented rather than a checkbox because there are three
     positions; the badge hues match `DualWriteFlagsPanel` (teal = chosen
     here, purple = inherited) so the two provenance surfaces read the
     same way. The block spans the card footer's full width — the footer
     is a flex row of small buttons and a three-segment control plus its
     explanation does not belong inline with them. */
  .mc-enable {
    flex-basis: 100%;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  .mc-enable-seg {
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }
  .mc-enable-info {
    width: 18px;
    height: 18px;
    margin-left: 4px;
    padding: 0;
    border: none;
    border-radius: 50%;
    background: rgba(255, 255, 255, 0.08);
    color: var(--color-mid);
    font-size: 11px;
    font-weight: 700;
    cursor: pointer;
  }
  .mc-enable-info:hover {
    color: var(--color-light);
  }
  .mc-enable-btn {
    background: rgba(255, 255, 255, 0.05);
    color: var(--color-light);
    border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 6px;
    padding: 3px 10px;
    font-size: 11px;
    cursor: pointer;
    transition:
      background 0.15s,
      border-color 0.15s;
  }
  .mc-enable-btn:hover:not(:disabled) {
    background: rgba(255, 255, 255, 0.1);
  }
  .mc-enable-btn.mc-enable-active {
    background: var(--color-teal);
    border-color: var(--color-teal);
    color: #052e29;
    font-weight: 600;
  }
  .mc-enable-btn:disabled {
    cursor: not-allowed;
    opacity: 0.55;
  }
  .mc-enable-line {
    margin: 0;
    font-size: 11px;
    color: var(--color-mid);
  }
  .mc-enable-badge {
    display: inline-block;
    margin-left: 6px;
    padding: 1px 6px;
    border-radius: 999px;
    font-size: 10px;
    line-height: 1.5;
  }
  .mc-enable-badge-user {
    background: rgba(0, 191, 166, 0.15);
    color: var(--color-teal);
  }
  .mc-enable-badge-auto {
    background: rgba(123, 95, 255, 0.15);
    color: var(--color-purple);
  }

  .mono {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
  }

  .msg {
    margin-top: 16px;
    padding: 10px 14px;
    border-radius: 10px;
    font-size: 12px;
  }

  .msg-error {
    background: rgba(255, 79, 160, 0.1);
    border: 1px solid rgba(255, 79, 160, 0.25);
    color: var(--color-pink);
  }

  .spinner-sm {
    display: inline-block;
    width: 12px;
    height: 12px;
    border: 2px solid rgba(0, 0, 0, 0.2);
    border-top-color: var(--color-bg);
    border-radius: 50%;
    animation: spin 0.6s linear infinite;
  }

  @keyframes spin {
    to { transform: rotate(360deg); }
  }

</style>
