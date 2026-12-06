<script lang="ts">
  import { isOutsideClick } from '$lib/click-outside';
  import { auth, currentUser } from '$lib/stores/auth';
  import { license } from '$lib/stores/license';
  import { orchestrator } from '$lib/stores/orchestrator';
  import { installedVersionLabel } from '$lib/update-control';
  import { ui } from '$lib/stores/ui';
  import { advancedMode } from '$lib/stores/advanced-mode';
  import { selectedProject } from '$lib/stores/projects';
  import { projectColor } from '$lib/project-color';
  import { goto } from '$app/navigation';
  import { onMount } from 'svelte';
  import ProjectSelector from './ProjectSelector.svelte';
  import OpenProjectButton from './OpenProjectButton.svelte';
  // The update slot: UpdateBadge (pending update / couldn't check) or a
  // quiet "Up to date" / "Check for updates" when the badge is idle.
  import UpdateStatusControl from './UpdateStatusControl.svelte';
  import NotificationBell from './NotificationBell.svelte';
  // v0.2.91 WP-I: the orchestrator-ROOT deferral badge. Global chrome, so it
  // counts the global ledger only — a project's own deferrals are badged on
  // that project's Settings tab, never here (decision #6 UX rider).
  import DeferralBadge from './DeferralBadge.svelte';
  // v0.2.106: always-visible background-work pill (hidden while idle).
  import BackgroundWorkIndicator from './BackgroundWorkIndicator.svelte';

  // MenuBar is mounted from the root layout, so it renders on every route.
  // Top-level navigation lives in the tab row right below it
  // (`NavTabs.svelte`); MenuBar hosts:
  //   - brand (logo, product name, installed version) + project selector
  //     (project context, never disappears) + the ORCHESTRATOR chip
  //   - the Advanced-settings switch, background work, notifications,
  //     deferrals, the update slot, tier pill and user menu

  let showUserMenu = $state(false);
  let menuWrapperEl: HTMLDivElement;

  const licenseState = $derived($license);
  const tier = $derived(licenseState.cache?.orchestrator_tier ?? 'free');
  const accent = $derived(projectColor($selectedProject?.id));
  // PR-5 (v0.2.11): an ORCHESTRATOR chip beside the project selector when the
  // selected project is the Orchestrator Project itself.
  const isOrchestratorSelected = $derived($selectedProject?.host === 'orchestrator_root');
  // Installed orchestrator version, or nothing (never a guessed value); see
  // `installedVersionLabel` for the source.
  const versionLabel = $derived(
    installedVersionLabel(
      $orchestrator.status === 'installed' || $orchestrator.status === 'updating',
      $orchestrator.updateStatus?.installed_version,
    ),
  );

  onMount(() => {
    license.load();
  });

  function handleLogout() {
    showUserMenu = false;
    auth.logout();
    goto('/auth');
  }

  function handleClickOutside(e: MouseEvent) {
    if (showUserMenu && isOutsideClick(e, menuWrapperEl)) {
      showUserMenu = false;
    }
  }

  function tierLabel(t: string): string {
    return t.charAt(0).toUpperCase() + t.slice(1);
  }

  // v0.2.100 (WP-08, owner Q1): the "Update N orchestrator clones" item and
  // its outdated-clone scan are retired with `update_orchestrator_at` (a
  // file-copy of the running install over another clone — a partial install
  // by construction). A second VCO install is updated from ITS OWN launcher
  // or with `python install.py --update` in that clone. Project BUNDLES are
  // still updated in bulk from the Projects page ("Update all").
</script>

<svelte:window onclick={handleClickOutside} />

<header class="menu-bar" style:--project-accent={accent}>
  <div class="accent-strip" aria-hidden="true"></div>
  <!-- Left: brand + project selector -->
  <div class="menu-left">
    <!-- The brand returned to the top-left with the tab navigation: it names
         the product and the installed version in the one place every page
         shares. logo-512 (not the 64 px logo.png) so it stays crisp at the
         large-screen zoom steps. -->
    <a class="brand" href="/" title="Home">
      <img class="brand-logo" src="/logo-512.png" alt="" width="34" height="34" />
      <span class="brand-text">
        <span class="brand-name">VibeCoded Orchestrator</span>
        {#if versionLabel}
          <span class="brand-version">Version {versionLabel}</span>
        {/if}
      </span>
    </a>
    <!-- Project selector with "Open project" attached on its right (mockup):
         the selector's right corners are squared so the two read as one. -->
    <span class="project-combo">
      <ProjectSelector />
      <OpenProjectButton variant="attached" />
    </span>
    {#if isOrchestratorSelected}
      <span class="orch-chip" aria-label="Orchestrator Project active">ORCHESTRATOR</span>
    {/if}
  </div>

  <!-- Right: Notification bell + Deferral badge + Tier badge + Update badge + Avatar -->
  <div class="menu-right">
    <!-- OFF by default: the tab row then lists only the pages a new user
         needs. Switching it on adds the technical ones (see
         `$lib/nav-visibility`). The choice is remembered. -->
    <label
      class="advanced-toggle"
      class:on={$advancedMode}
      title="Show the technical pages (knowledge graph, services, hub, ...)"
    >
      <input
        type="checkbox"
        checked={$advancedMode}
        aria-label="Advanced settings"
        onchange={(e) => advancedMode.set(e.currentTarget.checked)}
      />
      <span class="label-long" aria-hidden="true">Advanced settings</span>
      <span class="label-short" aria-hidden="true">Advanced</span>
    </label>
    <BackgroundWorkIndicator />
    <NotificationBell />
    <DeferralBadge />
    <UpdateStatusControl />

    <button
      class="tier-pill"
      class:tier-free={tier === 'free'}
      class:tier-paid={tier !== 'free'}
      onclick={() => ui.openActivation()}
      title={tier === 'free' ? 'Enter a license code for an add-on or a commercial licence' : `Tier: ${tierLabel(tier)}`}
      aria-label={tier === 'free' ? 'Activate license' : undefined}
    >
      {#if tier === 'free'}
        <span class="label-long">Activate license</span>
        <span class="label-short">Activate</span>
      {:else}
        {tierLabel(tier)}
      {/if}
    </button>

    <div class="menu-user-wrapper" bind:this={menuWrapperEl}>
      <button class="menu-avatar" onclick={(e) => { e.stopPropagation(); showUserMenu = !showUserMenu; }}>
        <span>{$currentUser?.name?.charAt(0).toUpperCase() ?? '?'}</span>
      </button>

      {#if showUserMenu}
        <div class="user-menu">
          <div class="user-menu-header">
            <p class="user-menu-name">{$currentUser?.name}</p>
            <p class="user-menu-email">{$currentUser?.email}</p>
          </div>
          <div class="user-menu-divider"></div>
          <!-- v0.2.23 F2 wave 2b (2026-05-21): the Settings popover was
               merged into /preferences. This menu item navigates there
               directly instead of mounting a modal. -->
          <button class="user-menu-item" onclick={() => { showUserMenu = false; goto('/preferences'); }}>
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>
            </svg>
            Settings
          </button>
          <button class="user-menu-item" onclick={() => { showUserMenu = false; ui.openActivation(); }}>
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>
            </svg>
            Activation Codes
          </button>
          <!-- v0.2.40 L1: per-paid-module License Manager. Lives next
               to the legacy Activation Codes item; the two surfaces
               write to the same keychain underneath (the orchestrator-
               root slot in the new modal is the same secret the
               Activation Codes flow manages). -->
          <button class="user-menu-item" onclick={() => { showUserMenu = false; ui.openLicenseManager(); }}>
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"/>
            </svg>
            License Keys
          </button>
          <div class="user-menu-divider"></div>
          <button class="user-menu-item user-menu-logout" onclick={handleLogout}>
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/>
            </svg>
            Sign Out
          </button>
        </div>
      {/if}
    </div>
  </div>
</header>

<style>
  .project-combo {
    display: inline-flex;
    align-items: stretch;
    min-width: 0;
  }
  .project-combo :global(.project-trigger) {
    min-height: 40px;
    border-top-right-radius: 0;
    border-bottom-right-radius: 0;
  }
  .menu-bar {
    position: relative;
    z-index: 100;
    height: var(--menu-bar-height);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    /* The extra top padding keeps the content clear of the project accent strip. */
    padding: 8px 20px 0;
    background: rgba(8, 15, 40, 0.85);
    backdrop-filter: blur(20px);
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    flex-shrink: 0;
    -webkit-app-region: drag;
  }

  .menu-bar :global(*) {
    -webkit-app-region: no-drag;
  }
  .accent-strip {
    position: absolute;
    top: 0;
    left: 0;
    right: 0;
    /* Bumped from 3px → 5px after the multi-tenant power-user flagged
       the original strip as too thin for safety-critical "which project
       am I in?" recognition. Paired with the tinted project-name pill
       below, this gives two reinforcing accent surfaces. */
    height: 5px;
    background: var(--project-accent, transparent);
    box-shadow: 0 1px 8px var(--project-accent, transparent);
    transition: background 0.3s ease, box-shadow 0.3s ease;
    pointer-events: none;
    opacity: 0.95;
  }

  .menu-left {
    display: flex;
    align-items: center;
    gap: 16px;
    min-width: 0;
  }

  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
    padding-right: 16px;
    border-right: 1px solid var(--color-border);
    color: var(--color-text);
    text-decoration: none;
    flex-shrink: 0;
  }
  .brand:focus-visible {
    outline: 2px solid rgba(0, 191, 166, 0.7);
    outline-offset: 2px;
    border-radius: 6px;
  }
  .brand-logo {
    width: 34px;
    height: 34px;
    display: block;
  }
  .brand-text {
    display: flex;
    flex-direction: column;
    line-height: 1.2;
  }
  .brand-name {
    font-size: 14px;
    font-weight: 700;
    letter-spacing: 0.01em;
    white-space: nowrap;
  }
  .brand-version {
    font-size: 11px;
    font-weight: 500;
    color: var(--color-mid);
    white-space: nowrap;
  }

  /* PR-5 (v0.2.11): Orchestrator Project indicator. */
  .orch-chip {
    display: inline-block;
    font-size: 9px;
    font-weight: 700;
    letter-spacing: 0.06em;
    padding: 2px 7px;
    border-radius: 4px;
    background: rgba(0, 191, 166, 0.12);
    color: var(--color-teal);
    border: 1px solid rgba(0, 191, 166, 0.3);
    line-height: 1.5;
    flex-shrink: 0;
  }

  .menu-right {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-shrink: 0;
  }

  /* Deliberately prominent: it decides which half of the app is visible, so it
     must be found without looking for it. Purple outline when off, filled when
     on; the checkbox stays a real checkbox for keyboard and screen readers. */
  .advanced-toggle {
    display: flex;
    align-items: center;
    gap: 9px;
    height: 36px;
    padding: 0 14px;
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    white-space: nowrap;
    color: var(--color-text);
    background: rgba(123, 95, 255, 0.16);
    border: 1.5px solid var(--color-purple);
    border-radius: 10px;
    cursor: pointer;
    user-select: none;
    transition: background 0.15s ease, box-shadow 0.15s ease;
  }
  .advanced-toggle:hover {
    background: rgba(123, 95, 255, 0.28);
    box-shadow: 0 0 16px rgba(123, 95, 255, 0.35);
  }
  .advanced-toggle:focus-within {
    outline: 2px solid var(--color-purple-hover);
    outline-offset: 2px;
  }
  .advanced-toggle input {
    accent-color: var(--color-purple);
    width: 17px;
    height: 17px;
    margin: 0;
    cursor: pointer;
  }
  .advanced-toggle.on {
    background: var(--color-purple);
    box-shadow: 0 0 18px rgba(123, 95, 255, 0.45);
  }
  .advanced-toggle.on input {
    accent-color: #ffffff;
  }

  .tier-pill {
    padding: 4px 12px;
    font-size: 11px;
    font-weight: 700;
    border-radius: 999px;
    border: 1px solid;
    background: none;
    cursor: pointer;
    transition: all 0.15s ease;
    text-transform: capitalize;
  }
  /* The call to action: filled brand teal with the 3D bottom shade. */
  .tier-free {
    height: 36px;
    padding: 0 16px;
    font-size: 12.5px;
    white-space: nowrap;
    border: none;
    border-radius: 10px;
    color: var(--color-bg);
    background: var(--color-teal);
    box-shadow: 0 3px 0 0 #009982, 0 0 18px rgba(0, 191, 166, 0.35);
  }
  .tier-free:hover {
    background: var(--color-teal-hover);
    transform: translateY(-1px);
    box-shadow: 0 4px 0 0 #009982, 0 0 24px rgba(0, 191, 166, 0.5);
  }
  .tier-free:active {
    transform: translateY(2px);
    box-shadow: 0 1px 0 0 #009982;
  }
  .tier-paid {
    border-color: rgba(0, 191, 166, 0.4);
    color: var(--color-teal);
    background: rgba(0, 191, 166, 0.08);
  }
  .tier-paid:hover {
    background: rgba(0, 191, 166, 0.14);
  }

  .menu-user-wrapper {
    position: relative;
  }

  .menu-avatar {
    width: 32px;
    height: 32px;
    border-radius: 10px;
    display: flex;
    align-items: center;
    justify-content: center;
    background: linear-gradient(135deg, var(--color-purple), var(--color-pink));
    color: white;
    font-weight: 700;
    font-size: 13px;
    border: 2px solid transparent;
    cursor: pointer;
    transition: all 0.25s ease;
  }

  /* Narrow windows (review S4: the bar needs ~1300 px in full, the window
     opens at 1200 and may shrink to 900). The bar keeps one row (popovers
     hang from --menu-bar-height), so it sheds width in steps instead of
     wrapping: the ORCHESTRATOR chip (the selector already names the
     project), the brand text, the long labels, then the Open project text. The short labels keep every control reachable. */
  .label-short {
    display: none;
  }
  @media (max-width: 1380px) {
    .orch-chip {
      display: none;
    }
  }
  @media (max-width: 1320px) {
    .brand-text {
      display: none;
    }
    .brand {
      padding-right: 12px;
    }
  }
  @media (max-width: 1180px) {
    .menu-bar {
      padding: 8px 14px 0;
      gap: 10px;
    }
    .menu-left {
      gap: 10px;
    }
    .menu-right {
      gap: 8px;
    }
    .label-long {
      display: none;
    }
    .label-short {
      display: inline;
    }
    .advanced-toggle {
      padding: 0 10px;
      gap: 7px;
    }
    .tier-free {
      padding: 0 12px;
    }
  }
  @media (max-width: 1000px) {
    .project-combo :global(.open-label) {
      display: none;
    }
    .project-combo :global(.open-project-attached .open-btn) {
      padding: 0 12px;
    }
    .project-combo :global(.project-name) {
      max-width: 110px;
    }
  }

  .menu-avatar:hover {
    border-color: rgba(255, 255, 255, 0.2);
    transform: translateY(-1px) scale(1.05);
    box-shadow: 0 4px 16px rgba(123, 95, 255, 0.3);
  }

  .user-menu {
    position: fixed;
    top: var(--menu-bar-height);
    right: 16px;
    width: 220px;
    background: rgba(13, 23, 53, 0.95);
    backdrop-filter: blur(24px);
    border: 1px solid rgba(255, 255, 255, 0.1);
    border-radius: 14px;
    padding: 6px;
    z-index: 200;
    box-shadow: 0 20px 60px rgba(0, 0, 0, 0.5);
    animation: menu-appear 0.15s ease-out;
  }

  @keyframes menu-appear {
    from { opacity: 0; transform: translateY(-8px) scale(0.96); }
    to { opacity: 1; transform: translateY(0) scale(1); }
  }

  .user-menu-header {
    padding: 10px 12px;
  }

  .user-menu-name {
    font-size: 13px;
    font-weight: 700;
    color: var(--color-text);
  }

  .user-menu-email {
    font-size: 11px;
    color: var(--color-mid);
    margin-top: 2px;
  }

  .user-menu-divider {
    height: 1px;
    background: rgba(255, 255, 255, 0.06);
    margin: 4px 8px;
  }

  .user-menu-item {
    display: flex;
    align-items: center;
    gap: 10px;
    width: 100%;
    padding: 8px 12px;
    font-size: 13px;
    font-weight: 500;
    color: var(--color-mid);
    background: none;
    border: none;
    border-radius: 8px;
    cursor: pointer;
    text-align: left;
    transition: all 0.15s ease;
  }

  .user-menu-item:hover {
    color: var(--color-text);
    background: rgba(255, 255, 255, 0.06);
  }

  .user-menu-logout:hover {
    color: var(--color-pink);
    background: rgba(255, 79, 160, 0.08);
  }
</style>
