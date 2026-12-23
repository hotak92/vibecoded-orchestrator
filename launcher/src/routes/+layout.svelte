<script lang="ts">
  import '../app.css';
  import { isAuthenticated, authLoading } from '$lib/stores/auth';
  import { goto, afterNavigate } from '$app/navigation';
  import { page } from '$app/stores';
  import { page as appPage } from '$app/state';
  import { shouldResetScroll } from '$lib/layout/section-nav';
  import { ui, registerShellListeners } from '$lib/stores/ui';
  import { orchestrator, startStatusPolling } from '$lib/stores/orchestrator';
  import { toast } from '$lib/stores/toast';
  import { isOnboardingComplete, clearOnboardingComplete } from '$lib/onboarding';
  import { onMount } from 'svelte';

  import MenuBar from '$lib/components/MenuBar.svelte';
  // Primary navigation: a horizontal tab row under the MenuBar (it replaced
  // the left Sidebar). Entries and rules live in `$lib/nav-items`.
  import NavTabs from '$lib/components/NavTabs.svelte';
  // Large-screen zoom steps (native webview zoom; see `$lib/ui-scale`).
  import { startUiScale } from '$lib/ui-scale';
  import StatusBar from '$lib/components/StatusBar.svelte';
  import BrowserModeBanner from '$lib/components/BrowserModeBanner.svelte';
  // v0.2.23 F2 wave 2b (2026-05-21): SettingsPanel popover deleted.
  // The user-icon Settings popover was merged into /preferences (which
  // already hosted ~8 sections; the popover's unique sections — Profile,
  // Downloads, Shared services, Embedding profile, Volume location,
  // About — were appended as new sections). All callers now navigate
  // to /preferences via goto(). The Secrets sub-tab dropped entirely
  // because it duplicated /preferences/secrets.
  import ActivationModal from '$lib/components/ActivationModal.svelte';
  // v0.2.40 L1: per-paid-module license manager modal. Opened via
  // `ui.openLicenseManager()`. Mount + close pattern mirrors
  // `InstallWizard` (the wiring guide we sent to a contributor). Namespacing
  // discipline per the v0.2.40 A3 store-flag collision audit: the store flag is
  // `showLicenseManager` (NOT `showLicense` / `showModal`) so another contributor's
  // parallel orchestrator-update-progress branch doesn't collide on
  // rebase.
  import LicenseManagerModal from '$lib/components/LicenseManagerModal.svelte';
  // v0.2.43 (contributor branch feat/orchestrator-update-progress-modal): full-
  // screen blocking overlay for the orchestrator self-update flow. Mount +
  // close pattern mirrors `InstallWizard` and the L1 `LicenseManagerModal`
  // sibling above. Opened by `ui.openOrchestratorUpdateProgress()` inside
  // `updater.beginOp()` (every update action, from every surface); the modal self-closes after the
  // hold+fade completion lifecycle (1.8 s + 400 ms) or on user-dismiss in
  // the error path. Namespacing reserved by A3 collision audit.
  import OrchestratorUpdateProgressModal from '$lib/components/OrchestratorUpdateProgressModal.svelte';
  // v0.2.93 (field incident 2026-09-07): the orchestrator-update DECISION
  // modals are mounted HERE, in the root stacking context, keyed on the
  // updater store — not inside MenuBar → UpdateBadge. Two reasons:
  //   1. `.menu-bar` has `backdrop-filter` + z-index 100, which makes it a
  //      containing block for `position:fixed` descendants (the modals were
  //      sized to the 52px bar and could vanish behind other chrome).
  //   2. UpdateBadge's `{#if upd.nonFf}` unmounted an in-flight modal the
  //      moment any store change cleared the flag mid-operation.
  // UpdateBadge stays the TRIGGER only.
  import OrchestratorUpdateDivergenceModal from '$lib/components/OrchestratorUpdateDivergenceModal.svelte';
  import OrchestratorUpdateConflictModal from '$lib/components/OrchestratorUpdateConflictModal.svelte';
  import OrchestratorUntrackedCollisionModal from '$lib/components/OrchestratorUntrackedCollisionModal.svelte';
  import OrchestratorAutostashPopModal from '$lib/components/OrchestratorAutostashPopModal.svelte';
  import { updater } from '$lib/stores/updater';
  // After an orchestrator update: "N projects still use the previous VCO
  // files" + one-click update of the stale ones (reuses Update all).
  import PostUpdateProjectsPrompt from '$lib/components/PostUpdateProjectsPrompt.svelte';
  import MinimizedRunsHost from '$lib/components/MinimizedRunsHost.svelte';
  import InstallWizard from '$lib/components/InstallWizard.svelte';
  import McpDashboard from '$lib/components/McpDashboard.svelte';
  import OnboardingWizard from '$lib/components/OnboardingWizard.svelte';
  import ChangelogModal from '$lib/components/ChangelogModal.svelte';
  import CdiDriftModal from '$lib/components/CdiDriftModal.svelte';
  import ExternalServicesDialog from '$lib/components/ExternalServicesDialog.svelte';
  import NoContainerRuntimeDialog from '$lib/components/NoContainerRuntimeDialog.svelte';
  import InstallHealthGate from '$lib/components/InstallHealthGate.svelte';
  // v0.2.15 (Agent D, 2026-05-17): launcher self-restart banner. Renders
  // when install.py wrote a `launcher_restart_required` or
  // `launcher_binary_swap_failed_locked` entry to UPDATE_DEFERRED.md.
  // Polls every 5s so it picks up entries from background install runs.
  import LauncherRestartBanner from '$lib/components/LauncherRestartBanner.svelte';
  // Defect B (v0.2.68): global async project-setup progress banner. Mounted
  // in the shell (not in ProjectSelector) so it survives the post-add route
  // change — `create_project_v2` returns FAST and the heavy phase (bootstrap +
  // bundle + post-bundle) finishes in the background while the user has
  // already navigated to the new project. Adapter feeds the shared
  // OperationProgressBanner from the project-setup store singleton.
  //
  // v0.2.95 R7 (field report, repeat): it renders in `.shell-banners`, BELOW
  // the MenuBar — see the markup note there. It used to sit above MenuBar,
  // which put it at the window's top edge, glued to the titlebar.
  import ProjectSetupBanner from '$lib/components/ProjectSetupBanner.svelte';
  // v0.2.100: interrupted-project-move banner (`list_live_project_moves_v2`).
  import ProjectMoveBanner from '$lib/components/ProjectMoveBanner.svelte';
  // v0.2.110: locked-keychain banner + Unlock keychain button.
  import KeychainLockBanner from '$lib/components/KeychainLockBanner.svelte';
  // PR-8 (v0.2.11 / 2026-05-15): one-time legacy-collection notice. Auto-
  // shown when (a) Weaviate has at least one ClaudeOrchestrator_<Suffix>
  // class with objects AND (b) at least one user project has a different
  // code-graph prefix (= victim of the PR-7 hardcoded-name bug) AND
  // (c) the user hasn't dismissed it before. Hidden silently otherwise.
  import LegacyCollectionsModal from '$lib/components/LegacyCollectionsModal.svelte';
  import WeightsUpdatePrompt from '$lib/components/WeightsUpdatePrompt.svelte';
  import Toast from '$lib/components/Toast.svelte';
  import UpdateToast from '$lib/components/UpdateToast.svelte';
  // v0.2.97: "the model gateway needs restarting" — asked once per launcher
  // start, because both update surfaces end in a launcher restart. Shown only
  // for a gateway PROVEN to run older code than the checkout; never restarts
  // anything unless the user presses Continue.
  import GatewayRestartModal from '$lib/components/GatewayRestartModal.svelte';
  import { gatewayFreshness } from '$lib/stores/gateway-freshness';
  import { scheduleStartupCheck } from '$lib/gateway-freshness';
  // v0.2.102 W6-L: code-graph parsers on demand — when a registered project
  // contains a language whose parser is missing, ask (modal) before installing.
  import CodegraphParsersModal from '$lib/components/CodegraphParsersModal.svelte';
  import { codegraphParsers } from '$lib/stores/codegraph-parsers';
  // v0.2.102 W6-J: the KG duplicate re-scan alert (the bell; see
  // kg-rescan-alerts.ts for the candidacy rule).
  import { syncKgRescanAlert } from '$lib/kg-rescan-alerts';
  import { notifications } from '$lib/stores/notifications';
  import { invoke, listen } from '$lib/tauri';
  // M-P1-5: per-install-root scoping for localStorage flags. See
  // `install-state-store.ts` for the migration rationale (two clones
  // on the same machine share localStorage; unscoped keys leaked
  // dismissal state cross-clone). The helper migrates legacy unscoped
  // values on first scoped read, so existing users do not lose their
  // suppressions.
  import {
    getInstallScopedFlag,
    setInstallScopedFlag,
    clearInstallScopedFlag,
  } from '$lib/stores/install-state-store';
  import type { InstallHealth } from '$lib/types/launcher';
  import { selectedProject, projects } from '$lib/stores/projects';
  import { startChangePoller, onChange } from '$lib/stores/changes';
  import { startWindowActivity } from '$lib/window-activity';
  import type { LegacyCodegraphReport } from '$lib/types/identity';
  // Routes shown in their own small window (the tray's activity panel):
  // no shell, no auth redirect, none of the startup work below.
  import { isBareRoute } from '$lib/layout/bare-routes';

  let { children } = $props();

  const bare = $derived(isBareRoute($page.url.pathname));

  const uiState = $derived($ui);

  // Scroll-reset on navigation. The chrome shell keeps a single scrolling
  // container (`.main-content`); SvelteKit's client-side router does NOT
  // reset its scrollTop between routes (the element persists across
  // navigations), so arriving on a new page inherited the previous page's
  // scroll offset — e.g. landing mid-way down /preferences/secrets.
  // afterNavigate fires after the new page's DOM is committed; we snap the
  // container back to the top. Hash links (in-page anchors) are left alone.
  let mainEl = $state<HTMLElement | null>(null);
  // A section chosen inside a page (SectionLayout menu) is also a navigation
  // now, marked in the page state; it keeps the scroll (`shouldResetScroll`).
  afterNavigate((nav) => {
    const samePath = !!nav.from && nav.from.url.pathname === nav.to?.url.pathname;
    if (!shouldResetScroll(nav.to?.url.hash, appPage.state, samePath)) return;
    if (mainEl) mainEl.scrollTop = 0;
  });

  // Local mirrors so the modals can keep their `bind:open` ergonomics. We
  // reflect ui-store state into these and propagate user-driven closes
  // back into the store.
  // v0.2.23 F2 wave 2b: showSettings + back-sync removed — the popover
  // was deleted in favour of the /preferences page. The `ui.openSettings`
  // store action is kept as a thin compatibility shim that routes to
  // /preferences (see $lib/stores/ui.ts) so any leftover callers in
  // off-limits files (e.g. modules/+page.svelte, owned by the F2a
  // Orchestrator Core agent) keep working without coordination churn.
  let showActivation = $state(false);
  $effect(() => {
    showActivation = uiState.showActivation;
  });
  $effect(() => {
    if (!showActivation && uiState.showActivation) ui.closeActivation();
  });

  let showChangelog = $state(false);

  // PR-8 (v0.2.11 / 2026-05-15): one-shot legacy-code-graph-collections
  // notice. Mounted only when (a) the detect command finds at least one
  // stale `ClaudeOrchestrator_*` Weaviate class with objects + at least
  // one user project with a non-legacy code-graph prefix AND (b) the
  // user has not dismissed the notice before. Dismissal is persisted
  // via `set_legacy_codegraph_notice_dismissed` so subsequent launches
  // stay quiet.
  let showLegacyCollections = $state(false);

  // 2026-04-28 fix (Bug A): the OnboardingWizard is driven directly by
  // the ui store now — no more local mirror + two-effect bridge. The
  // previous pattern raced on Svelte 5's effect ordering: when the
  // wizard set open=false, the back-sync effect tried to call
  // ui.closeOnboarding() AFTER the forward effect had already
  // re-flipped showOnboarding back to true (because $ui.showOnboarding
  // was still true at that microtask), so the wizard closed for one
  // frame and immediately reopened. The wizard now exposes onClose;
  // we gate its mount with `{#if $ui.showOnboarding}` and the wizard
  // calls onClose() when the user dismisses it. Same pattern used by
  // InstallWizard and McpDashboard above. Single source of truth.

  $effect(() => {
    if (bare) return;
    if ($authLoading) return; // Wait for session check

    const onAuthPage = $page.url.pathname.startsWith('/auth');

    if (!$isAuthenticated && !onAuthPage) {
      goto('/auth');
    } else if ($isAuthenticated && onAuthPage) {
      goto('/');
    }
  });

  function hideSplash() {
    const splash = document.getElementById('vct-splash');
    if (splash) {
      splash.classList.add('vct-splash-hide');
      setTimeout(() => splash.remove(), 320);
    }
  }

  onMount(() => {
    // A bare route (the tray's activity panel) is not the app shell: it
    // only needs the boot splash gone. The main window polls, listens and
    // gates; a second window doing the same would double all of it.
    if (bare) {
      hideSplash();
      return;
    }
    // v0.2.100 (WP-08, L3-F13): the update-status polling is registered
    // FIRST — before the splash code, the freshness check and the change
    // poller — so a synchronous throw in any of those can never skip it.
    // `startStatusPolling` runs the immediate check and arms the hourly one
    // (which honours the auto-check preference, L3-F09).
    const stopStatusPolling = startStatusPolling();
    // v0.2.106: minimised / hidden → CSS animations paused, polls skipped
    // (`lib/window-activity.ts`).
    void startWindowActivity();
    // Large screens (4K and wider): zoom the whole webview by an approved
    // step for the window width; re-evaluated on resize. No-op in browser mode.
    const stopUiScale = startUiScale();

    // v0.2.100 (WP-08, L3-F04 / L2-F05): ONE `vct-tray-action` listener plus
    // the backend notice events that had no listener at all. Routing lives
    // in `stores/ui.ts` (`routeTrayAction`, `SHELL_NOTICE_EVENTS`).
    let stopShellListeners: (() => void) | null = null;
    let unmounted = false;
    void registerShellListeners(listen, {
      goto: (path) => goto(path),
      manualCheck: () => updater.manualCheck(),
      showAbout: () => {
        showChangelog = true;
      },
      refreshUpdateStatus: () => orchestrator.checkStatus(),
      notifyInfo: (m) => toast.info(m),
      notifyError: (m, key) => toast.error(m, { key }),
    }).then((stop) => {
      if (unmounted) stop();
      else stopShellListeners = stop;
    });

    // Hide the boot splash (#vct-splash in app.html) now that the Svelte app
    // has mounted. The splash is plain inline HTML/CSS rendered by the WebView
    // before this code runs, so cold-start reads as "Avvio in corso…" instead
    // of a black/frozen WebView while the backend's blocking boot probes run.
    // We add `.vct-splash-hide` (opacity→0 over 280ms) then remove the node
    // after the fade so it never intercepts pointer events. Wrapped in a guard
    // because the element is absent in unit/SSR contexts.
    hideSplash();

    // v0.2.97: after the boot probes have settled, ask whether the running
    // model gateway is behind the checkout (read-only; see the import note).
    // Cancelled on teardown (review R1 F15) so a remount never stacks checks.
    const cancelFreshnessCheck = scheduleStartupCheck(() => gatewayFreshness.check());

    // v0.2.102 W6-J: after boot settles, list the projects whose KG may need
    // a duplicate re-scan into the notification bell (read-only; a failed
    // status read changes nothing). Same cancel-on-teardown discipline as
    // the freshness check above.
    const cancelKgRescanCheck = scheduleStartupCheck(() =>
      syncKgRescanAlert({ invoke, store: notifications }),
    );

    // Check onboarding / changelog gates once per app load.
    //
    // Bug 14 fix (2026-05-05): the `onboarding_complete` flag now lives in
    // launcher.db (via crate::paths::vct_root_dir) instead of WebView
    // localStorage, so VCT_STATE_DIR isolation actually works. The
    // `onboarding_force` flag stays in localStorage — it's a one-shot
    // signal from the Settings page that gets consumed on the very next
    // mount, never crosses launcher instances.
    //
    // The async wrapper handles a one-shot localStorage→DB upgrade for
    // existing users so they don't see the wizard again after this fix
    // ships.
    (async () => {
      try {
        // M-P1-5: resolve install_root so the one-shot flags are
        // scoped to THIS clone. A check_install_health failure is
        // soft-fail — we proceed with `null` install_root, which the
        // store maps to the "unknown" bucket (preserves the
        // pre-v0.2.53 unscoped behaviour for that single launcher).
        let installRoot: string | null = null;
        try {
          const h = await invoke<InstallHealth>('check_install_health');
          installRoot = h.install_root ?? null;
        } catch {
          /* dev / browser mode — fall through with null */
        }
        const forced = getInstallScopedFlag('vct.onboarding_force', installRoot) === '1';
        if (forced) {
          clearInstallScopedFlag('vct.onboarding_force', installRoot);
          await clearOnboardingComplete();
          ui.openOnboarding(); // sets onboardingForced=true in the store
        } else {
          const complete = await isOnboardingComplete();
          if (!complete) {
            ui.autoOpenOnboarding(); // first-launch auto-open; preflight may auto-close
          }
        }
        if (getInstallScopedFlag('vct.show_changelog_after_update', installRoot) === '1') {
          clearInstallScopedFlag('vct.show_changelog_after_update', installRoot);
          showChangelog = true;
        }
      } catch (e) {
        console.warn('[layout] onboarding gate failed:', e);
      }
    })();

    // Start the change-log poller (P7). Re-fetches the project list
    // whenever any window mutates `projects`. Other stores subscribe to
    // their own tables via `onChange(...)` in their own modules.
    void startChangePoller();
    const unsub = onChange('projects', () => {
      void projects.load();
    });

    // PR-8 (v0.2.11 / 2026-05-15): one-shot legacy-collections check.
    // Runs in parallel with onboarding so a fresh install isn't blocked
    // on Weaviate's HTTP `/v1/schema` round-trip. Silent on every
    // negative outcome (no legacy data, all projects use the legacy
    // prefix intentionally, Weaviate unreachable, already-dismissed,
    // running in browser mode without Tauri). The Rust command itself
    // soft-fails to an empty report so we never error here.
    (async () => {
      try {
        const dismissed = await invoke<boolean>('get_legacy_codegraph_notice_dismissed');
        if (dismissed) return;
        const report = await invoke<LegacyCodegraphReport>('list_legacy_codegraph_collections');
        if (report.action_recommended) {
          showLegacyCollections = true;
        }
      } catch (e) {
        // Browser mode + Tauri-command-unavailable lands here; not a real failure.
        console.debug('[layout] legacy-collections check skipped:', e);
      }
    })();

    // v0.2.52 V52-AD: subscribe to the boot-time auto-enable probe.
    // The Rust side emits `vct-rl-auto-enable-available` ONCE per
    // launcher boot when rl_events has >= 500 rows AND the global RL
    // reranker toggle is still `false` (the install-time default).
    // We surface a toast with a navigate-CTA; the user clicks through
    // to Preferences → Module defaults to flip the toggle. The toast is one-
    // shot (Toast store dedupes on `key`) so re-firing across boots
    // doesn't spam. Suppressed when the user has dismissed via
    // localStorage flag (set when they navigate from the toast).
    (async () => {
      try {
        const { listen: rlListen } = await import('$lib/tauri');
        const { toast: rlToast } = await import('$lib/stores/toast');
        const { rlAutoEnableToast } = await import('$lib/rl-scoring-default');
        rlListen<{ event_count: number; threshold: number; module_id: string }>(
          'vct-rl-auto-enable-available',
          (e) => {
            const dismissed = localStorage.getItem('vct.rl_auto_enable_dismissed') === '1';
            if (dismissed) return;
            const { event_count, threshold } = e.payload;
            rlToast.info(rlAutoEnableToast(event_count, threshold));
          },
        );
      } catch (e) {
        // Browser mode or transient hiccup — silent skip; the user can
        // still open Preferences → Module defaults manually.
        console.debug('[layout] rl-auto-enable subscription skipped:', e);
      }
    })();

    // v0.2.32 UB2 (2026-05-23): periodic orchestrator-status refresh.
    // The status badge previously updated only on home-page mount, so a
    // user who installed/uninstalled the orchestrator from another
    // process (CLI, launcher in a second window) never saw the badge
    // refresh until they restarted the launcher. We now run an initial
    // check on layout mount (regardless of which route the launcher
    // opened to) and re-poll once an hour. Cheap: each check is a
    // single file-existence probe + manifest read.
    //
    // v0.2.83 (WP-A2 / D3): this hourly poll is the SLOW backstop. When a
    // `checkStatus()` lands `remote_check.state === 'unknown'` (the remote probe
    // couldn't determine whether an update exists — the historical
    // first-start-after-release miss), the orchestrator store now schedules
    // its OWN short-burst retries (30s / 90s / 300s, capped) instead of
    // waiting up to an hour here. So this interval stays a plain hourly
    // refresh; the fast recovery lives in the store, not in this component.
    // v0.2.100: registered at the TOP of this onMount (`startStatusPolling`).

    return () => {
      unmounted = true;
      unsub();
      stopStatusPolling();
      stopUiScale();
      stopShellListeners?.();
      cancelFreshnessCheck();
      cancelKgRescanCheck();
    };
  });

  // Routes that render outside the chrome shell (no MenuBar / NavTabs /
  // StatusBar). Auth pages are the only such case today.
  const fullBleed = $derived($page.url.pathname.startsWith('/auth'));

  // v0.2.102 W6-L: code-graph parser offers, asked at PROJECT STARTUP — (a)
  // when the registered project list loads or changes (launcher start, a
  // newly added project): every project; (b) when a project is opened: that
  // project, re-detected (a blank project may have gained a language since).
  // Each ask is cheap (Python caches languages by a directory-mtime
  // signature) and never installs anything; the modal asks first.
  const registeredPathsKey = $derived(
    $projects.projects.map((p) => p.folder_path).join('\n'),
  );
  $effect(() => {
    if (bare) return;
    const key = registeredPathsKey;
    if (!key) return;
    void codegraphParsers.check(key.split('\n'));
  });
  $effect(() => {
    const sel = $selectedProject;
    if (!sel?.folder_path) return;
    void codegraphParsers.check([sel.folder_path]);
  });

  // Remember the last "section" (top-level path segment) the user visited
  // while a project was selected. /p/<slug>/+page.svelte reads this on
  // arrival to redirect deep-link visitors to the most recent view of
  // that project. Documented in docs/MULTI_TENANT_URLS.md.
  const REMEMBER = new Set(['kg', 'codegraph', 'coordination', 'audit', 'project', 'hub', 'mcp', 'telemetry']);
  $effect(() => {
    if (typeof localStorage === 'undefined') return;
    const sel = $selectedProject;
    if (!sel) return;
    const segs = $page.url.pathname.split('/').filter(Boolean);
    const top = segs[0];
    if (top && REMEMBER.has(top)) {
      try {
        localStorage.setItem('vct.last_section.' + sel.id, '/' + top);
      } catch {}
    }
  });
</script>

{#if bare}
  {@render children()}
{:else if $authLoading}
  <div class="loading-screen">
    <div class="loading-logo">
      <div class="loading-icon">
        <span>V</span>
      </div>
      <p>Loading...</p>
    </div>
  </div>
{:else if fullBleed}
  {@render children()}
{:else}
  <div class="app-shell">
    <BrowserModeBanner />
    <!-- v0.2.15 (Agent D): post-update launcher-restart prompt. Mounted
         above MenuBar so it's the first thing the user sees regardless
         of which page they're on when install.py finishes. -->
    <LauncherRestartBanner />
    <MenuBar />
    <NavTabs />
    <!-- v0.2.95 R7 (field report, repeat): the shell's BELOW-HEADER banner
         stack. Long-running background operations report here, in the same
         visual family as the project page's KG-sync / code-graph banners —
         NOT pinned above the chrome where the previous mount put the setup
         progress bar (top edge of the window, glued to the titlebar,
         detached from the content it describes). `.menu-bar` is the
         window's drag region, so anything rendered before it reads as part
         of the titlebar.
         Banners stack in a flex column and never overlap; add future
         global operation banners here rather than above MenuBar.
         Defect B (v0.2.68): ProjectSetupBanner survives the post-add route
         change because it lives in the shell, not in the (now-closed) New
         Project modal. -->
    <div class="shell-banners">
      <ProjectSetupBanner />
      <ProjectMoveBanner />
      <!-- v0.2.110: locked-keychain banner + Unlock keychain button (the
           remedy every locked-keychain hint now names). Self-polls the
           read-only lock probe; clears on a successful unlock. -->
      <KeychainLockBanner />
    </div>
    <div class="app-body">
      <main class="main-content" bind:this={mainEl}>
        {@render children()}
      </main>
    </div>
    <StatusBar />
  </div>

  <!-- Global modals — any route can open them via the `ui` store.
       (v0.2.23 F2 wave 2b: SettingsPanel removed; ui.openSettings()
       now routes to /preferences.) -->
  <ActivationModal bind:open={showActivation} />

  {#if uiState.showInstallWizard}
    <InstallWizard
      onClose={() => {
        ui.closeInstallWizard();
        orchestrator.checkStatus();
      }}
    />
  {/if}

  {#if uiState.showMcpDashboard}
    <McpDashboard onClose={() => ui.closeMcpDashboard()} />
  {/if}

  {#if uiState.showOnboarding}
    <OnboardingWizard
      force={uiState.onboardingForced}
      onClose={() => ui.closeOnboarding()}
    />
  {/if}

  <!-- v0.2.40 L1: per-paid-module license manager. Opened via
       `ui.openLicenseManager()`. The flag name is `showLicenseManager`
       per the A3 collision-audit guidance (avoids overlap with another contributor's
       in-progress orchestrator-update-progress modal flag). Same
       open/close shape as InstallWizard above. -->
  {#if uiState.showLicenseManager}
    <LicenseManagerModal onClose={() => ui.closeLicenseManager()} />
  {/if}
  <!-- v0.2.43 (contributor): full-screen blocking overlay during self-update.
       Opened by `updater.beginOp()` inside every update action
       (`updater.run(kind)` / `runRestart`, from any surface — v0.2.100).
       The modal subscribes
       to `$orchestrator.progress` directly (no dup listener) and self-
       closes after the completion hold+fade timer expires. -->
  {#if uiState.showOrchestratorUpdateProgress}
    <OrchestratorUpdateProgressModal />
  {/if}
  <!-- v0.2.93 (field incident 2026-09-07): orchestrator-update decision
       modals, hoisted out of MenuBar → UpdateBadge (see the import note).
       Keyed on the updater store so they survive badge state changes.
       `conflict` wins over `nonFf` (setConflict clears nonFf anyway) so the
       two are never stacked. The progress overlay above closes itself on
       the falling edge of `updating` when any of these is set. -->
  {#if $updater.conflict}
    <OrchestratorUpdateConflictModal
      payload={$updater.conflict}
      installPath={$orchestrator.installPath}
      onClose={() => updater.dismissConflict()}
    />
  {:else if $updater.nonFf}
    <OrchestratorUpdateDivergenceModal
      payload={$updater.nonFf}
      installPath={$orchestrator.installPath}
      onClose={() => updater.dismissNonFf()}
    />
  {/if}
  {#if $updater.untrackedCollision}
    <OrchestratorUntrackedCollisionModal
      payload={$updater.untrackedCollision}
      installPath={$orchestrator.installPath}
      onClose={() => updater.dismissUntrackedCollision()}
    />
  {/if}
  {#if $updater.autostashPop}
    <OrchestratorAutostashPopModal
      payload={$updater.autostashPop}
      installPath={$orchestrator.installPath}
      onClose={() => updater.dismissAutostashPop()}
    />
  {/if}
  <!-- Shown once after an orchestrator update completes (also on the next
       launch after an update that relaunched the launcher) when the bundle
       census proves projects stale. Rules: `$lib/post-update-projects.ts`. -->
  <PostUpdateProjectsPrompt />
  <!-- "Run in background": the chips of dialogs that were put away, and the
       dialog itself when the page that hosted it was left. -->
  <MinimizedRunsHost />
  <ChangelogModal bind:open={showChangelog} />
  <ExternalServicesDialog />
  <NoContainerRuntimeDialog />
  <!-- PR-8 (v0.2.11 / 2026-05-15): legacy code-graph collections notice.
       Self-dismisses by flipping `showLegacyCollections` to false when the
       user clicks Dismiss / completes cleanup / closes the dialog. -->
  {#if showLegacyCollections}
    <LegacyCollectionsModal onClose={() => (showLegacyCollections = false)} />
  {/if}
  <!-- CDI / NVIDIA driver-version drift detector. Runs once at app
       startup; auto-opens a blocking modal only when it finds drift
       (Linux + NVIDIA + stale CDI spec). Silent on macOS, Windows, or
       hosts without nvidia-smi. See gpu.rs for forensics. -->
  <CdiDriftModal />
  <WeightsUpdatePrompt />
  <!-- Highest-priority gate: blocks the UI when the launcher binary is
       running from inside an install root that never had first-install
       executed. Self-bypasses in developer mode; after "Not now" it stays
       closed for the rest of this launcher run (it returns on the next
       launch or after Re-check). Mounted last so it stacks above every other modal. -->
  <InstallHealthGate />
  <Toast />
  <!-- v0.2.53 V52-AH-FE — listens for `vct-update-recovered` /
       `vct-update-failed` Tauri events emitted by the boot probe in
       `launcher/src-tauri/src/lib.rs` and routes them through the
       toast store. Renders nothing on its own (pure side-effect mount). -->
  <UpdateToast />
  <GatewayRestartModal />
  <CodegraphParsersModal />
{/if}

<style>
  .app-shell {
    display: flex;
    flex-direction: column;
    height: 100vh;
    overflow: hidden;
  }

  /* Below-header banner stack. `flex-shrink: 0` so a banner is never
     squeezed to nothing by the scrolling body, and a column so several
     banners stack instead of overlapping. Empty (zero-height) when no
     operation is in flight — it costs nothing when idle. */
  .shell-banners {
    display: flex;
    flex-direction: column;
    flex-shrink: 0;
  }

  .app-body {
    flex: 1;
    display: flex;
    overflow: hidden;
    min-height: 0;
  }

  .main-content {
    flex: 1;
    overflow-y: auto;
    overflow-x: hidden;
    position: relative;
  }

  .loading-screen {
    width: 100%;
    height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    background: var(--color-bg);
  }

  .loading-logo {
    text-align: center;
  }

  .loading-icon {
    width: 56px;
    height: 56px;
    border-radius: 16px;
    display: flex;
    align-items: center;
    justify-content: center;
    background: linear-gradient(135deg, var(--color-teal), var(--color-purple));
    margin: 0 auto 16px;
    animation: pulse-glow 1.5s ease-in-out infinite;
  }

  .loading-icon span {
    color: var(--color-bg);
    font-weight: 900;
    font-size: 22px;
  }

  .loading-logo p {
    color: var(--color-mid);
    font-size: 13px;
  }

  @keyframes pulse-glow {
    0%, 100% { box-shadow: 0 0 20px rgba(0, 191, 166, 0.2); }
    50% { box-shadow: 0 0 40px rgba(0, 191, 166, 0.5); }
  }
</style>
