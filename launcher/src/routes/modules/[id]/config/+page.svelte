<script lang="ts">
  // Stream 2 (2026-05-19): module-contributed config tab landing.
  //
  // URL: /modules/<module_id>/config
  //
  // Reads the URL's `[id]` param, fetches the module's full ConfigTab
  // schema via the same `get_module_nav_items` command the nav tabs
  // use (no second-source — one source of truth for "what does this
  // tab look like"), and hands it off to ModuleConfigTab.svelte for
  // rendering.
  //
  // Soft-fail across the board: unknown module id, schema load
  // failure, or browser-mode runtime → friendly "not available" page
  // (NOT a crash).

  import { onMount } from 'svelte';
  import { page } from '$app/stores';
  import { invoke, tauriAvailable } from '$lib/tauri';
  import ModuleConfigTab from '$lib/components/ModuleConfigTab.svelte';
  // v0.2.40 H2: re-wire the orphan dashboard widget. Mounted only for
  // the RL Reranker module — other modules show only the generic
  // schema-rendered config tab. See `RlRerankerStatusPanel.svelte`.
  import RlRerankerStatusPanel from '$lib/components/RlRerankerStatusPanel.svelte';
  import { selectedProject } from '$lib/stores/projects';
  import { modules } from '$lib/stores/modules';
  // v0.2.42 W6 (UX-1): paid-modules-agnostic gate. The status panel +
  // Reset button are only shown when the RL module is both installed AND
  // its container is running.
  import { moduleIsActive, RL_RERANKER_MODULE_ID } from '$lib/module-active-gate';
  // v0.2.49 Stream D: license-gate for the per-route "Reset to global
  // weights" button. Reuses the same gate predicate that gates the
  // schema-rendered controls inside `ModuleConfigTab.svelte` so the
  // user experience is consistent — when the license lapses, BOTH the
  // schema controls AND this destructive reset button are inert at
  // the same time. The banner inside `ModuleConfigTab` is the only
  // visible affordance; the wrapper here just defensively disables
  // the reset button so a click can't slip through.
  import { license } from '$lib/stores/license';
  import { moduleIsLicenseGated } from '$lib/license-gate';

  const RL_MODULE_ID = RL_RERANKER_MODULE_ID;

  // The renderer (ModuleConfigTab.svelte) owns the canonical ConfigTab
  // type. We type the wire response as `unknown` here and hand it to
  // the renderer as `any` — the Rust manifest layer is the schema
  // source of truth, and TypeScript can't second-guess a JSON blob
  // crossing the IPC boundary. Re-declaring the discriminated union
  // here just doubles the maintenance burden.
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  type ConfigTab = any;

  interface ModuleNavItem {
    module_id: string;
    title: string;
    icon: string | null;
    route: string;
    config_tab: ConfigTab;
  }

  const moduleId = $derived($page.params.id ?? '');
  // v0.2.40 H2: status panel binds to the globally selected project.
  // Renders placeholders ("—") when no project is picked yet.
  const activeProjectId = $derived($selectedProject?.id ?? '');

  // v0.2.42 W6 (UX-1): show RL-specific UI only when the module is
  // both installed AND its container is actively running. This keeps
  // the launcher agnostic about paid modules — Store/Modules tabs stay
  // fully browsable, but operational controls are hidden when the module
  // isn't running (no inference available, flags have no effect).
  const rlIsActive = $derived(moduleIsActive(RL_MODULE_ID, $modules.installed));
  const showStatusPanel = $derived(moduleId === RL_MODULE_ID && rlIsActive);

  // v0.2.49 Stream D: license-gate for THIS route's controls (the
  // "Reset to global weights" button below). Looks up the catalog
  // entry by moduleId; if it's a paid module + the license is
  // missing/expired, the reset button is disabled (visually grayed
  // by CSS, functionally inert via the native disabled attribute).
  const catalogEntry = $derived(
    $modules.catalog.find((m) => m.id === moduleId) ?? null,
  );
  const licenseGated = $derived(
    moduleIsLicenseGated(catalogEntry, $license.cache),
  );

  let configTab = $state<ConfigTab | null>(null);
  // The settings below are the selected project's, so the title names it
  // ("RL Reranker of my-shop"). ModuleConfigTab renders the page's one h1
  // from `title`, hence the name goes in there.
  const titledTab = $derived(
    configTab && $selectedProject
      ? { ...configTab, title: `${configTab.title} of ${$selectedProject.name}` }
      : configTab,
  );
  let loadError = $state<string | null>(null);
  let loading = $state<boolean>(true);

  // v0.2.42 RT-4 / D3: "Reset to global weights" button state.
  // Wires `module_reset_weights_to_global` (registered in v0.2.42 RT-4).
  // Button is only rendered when the RL module is active (rlIsActive gate)
  // AND a prior successful download exists (weights_last_version not null).
  let resettingWeights = $state(false);
  let resetWeightsError = $state<string | null>(null);
  // Success message: shows the version that was reset to.
  let resetWeightsSuccess = $state<string | null>(null);
  // Whether a prior weights download has been recorded for this project.
  // Null = not yet checked; false = no download on record; string = version.
  let weightsLastVersion = $state<string | null | undefined>(undefined);

  interface ResetWeightsResult {
    local_path: string;
    embedding_source: string;
    version: string;
  }

  // Load whether a prior download exists so we can hide the button when
  // there's nothing to reset to (matches the spec in the TODO comments).
  async function loadWeightsLastVersion() {
    if (!tauriAvailable() || !activeProjectId || moduleId !== RL_MODULE_ID) {
      weightsLastVersion = null;
      return;
    }
    try {
      const val = await invoke<string | null>('get_module_setting', {
        moduleId,
        controlId: 'weights_last_version',
        projectId: activeProjectId,
      });
      weightsLastVersion = typeof val === 'string' && val.length > 0 ? val : null;
    } catch {
      // Soft-fail: if the read errors, default to showing the button
      // (the command itself will surface a clear error if nothing is recorded).
      weightsLastVersion = null;
    }
  }

  // Re-check whenever active project or module changes.
  $effect(() => {
    void loadWeightsLastVersion();
  });

  async function handleResetWeights() {
    if (!tauriAvailable() || !activeProjectId) return;
    // v0.2.42 P5-P3-1: confirm before resetting — this discards any
    // project-specific fine-tuning AND any uploaded override file at
    // the per-project bind-mount slot. Matches the destructive-action
    // pattern used by LicenseManagerModal (window.confirm before
    // clearing a license key).
    const confirmed = window.confirm(
      'Reset weights to the current global model?\n\n' +
        'This will discard any project-specific fine-tuning AND any uploaded ' +
        'override file at this project\'s weights slot. The global download is ' +
        'preserved and will be re-symlinked into this project.\n\n' +
        'This cannot be undone.',
    );
    if (!confirmed) return;
    resettingWeights = true;
    resetWeightsError = null;
    resetWeightsSuccess = null;
    try {
      const result = await invoke<ResetWeightsResult>('module_reset_weights_to_global', {
        moduleId,
        projectId: activeProjectId,
      });
      resetWeightsSuccess = `Reset to ${result.embedding_source} v${result.version}`;
    } catch (e) {
      resetWeightsError = e instanceof Error ? e.message : String(e);
    } finally {
      resettingWeights = false;
    }
  }

  onMount(async () => {
    if (!tauriAvailable()) {
      loadError = 'Module configuration tabs require the desktop launcher.';
      loading = false;
      return;
    }
    try {
      const items = await invoke<ModuleNavItem[]>('get_module_nav_items');
      const match = items.find((m) => m.module_id === moduleId);
      if (!match) {
        loadError = `Module "${moduleId}" not found, or it does not contribute a config tab.`;
      } else {
        configTab = match.config_tab;
      }
    } catch (e) {
      loadError = e instanceof Error ? e.message : String(e);
    } finally {
      loading = false;
    }
  });
</script>

<div class="page">
  {#if loading}
    <p class="loading">Loading…</p>
  {:else if loadError}
    <div class="error-card">
      <h2>Unable to load configuration</h2>
      <p>{loadError}</p>
    </div>
  {:else if configTab}
    {#if showStatusPanel}
      <!-- v0.2.40 H2: dashboard widget + flag-state summary above the
           schema-rendered controls. Re-wires the v0.2.31 orphan widget.
           v0.2.42 W6 (UX-1): only rendered when RL module is running. -->
      <div class="status-panel-wrapper">
        <RlRerankerStatusPanel projectId={activeProjectId} />

        <!-- v0.2.42 RT-4 / D3: Reset to global weights. Calls
             `module_reset_weights_to_global`. Hidden when no prior download
             has been recorded (weightsLastVersion null = nothing to reset to).
             Surfaces the version in a success message on completion. -->
        {#if weightsLastVersion !== null}
          <div class="weights-reset-row">
            <button
              class="weights-reset-btn"
              class:license-gated={licenseGated}
              disabled={resettingWeights || licenseGated}
              aria-disabled={licenseGated ? 'true' : undefined}
              title={licenseGated
                ? 'License required to reset weights.'
                : 'Discard project-specific fine-tuning and revert to the current global weights model.'}
              onclick={() => void handleResetWeights()}
            >
              {resettingWeights ? 'Resetting…' : 'Reset to global weights'}
            </button>
            {#if resetWeightsSuccess}
              <p class="weights-reset-success" role="status">{resetWeightsSuccess}</p>
            {/if}
            {#if resetWeightsError}
              <p class="weights-reset-error" role="alert">{resetWeightsError}</p>
            {/if}
          </div>
        {/if}
      </div>
    {/if}
    <ModuleConfigTab configTab={titledTab} {moduleId} />
  {/if}
</div>

<style>
  .page {
    height: 100%;
    overflow-y: auto;
  }
  .loading {
    padding: 32px;
    color: var(--color-muted);
    font-size: 13px;
  }
  .error-card {
    margin: 32px auto;
    max-width: 560px;
    padding: 20px 24px;
    border-radius: 10px;
    border: 1px solid rgba(231, 76, 60, 0.3);
    background: rgba(231, 76, 60, 0.06);
    color: #e74c3c;
  }
  .error-card h2 {
    margin: 0 0 8px 0;
    font-size: 16px;
  }
  .error-card p {
    margin: 0;
    font-size: 13px;
    color: var(--color-text);
  }
  /* v0.2.40 H2: keeps the status panel padded the same as the tab body
     beneath it. ModuleConfigTab.svelte has its own .tab padding so we
     can't share — we mirror the 24px gutter instead. */
  .status-panel-wrapper {
    padding: 24px 24px 0 24px;
    max-width: 920px;
    margin: 0 auto;
  }

  /* v0.2.42 RT-4: Reset weights row sits below the status panel. */
  .weights-reset-row {
    margin-top: 12px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }

  .weights-reset-btn {
    align-self: flex-start;
    padding: 6px 14px;
    border-radius: 6px;
    border: 1px solid var(--color-border, #2a2f3a);
    background: var(--color-bg, #11141c);
    color: var(--color-fg, #e8edf6);
    font-size: 13px;
    cursor: pointer;
  }

  .weights-reset-btn:hover:not(:disabled) {
    border-color: var(--color-teal, #00bfa6);
    color: var(--color-teal, #00bfa6);
  }

  .weights-reset-btn:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  /* v0.2.49 Stream D: explicit gated affordance. The disabled
     attribute already greys the button; this rule layers a
     `not-allowed` cursor + a slightly more saturated grey so
     hovering tells the user "this is intentionally inert", not
     "transient busy state". */
  .weights-reset-btn.license-gated {
    opacity: 0.45;
    cursor: not-allowed;
    filter: saturate(0.6);
  }

  .weights-reset-success {
    margin: 0;
    font-size: 12px;
    color: var(--color-teal, #00bfa6);
  }

  .weights-reset-error {
    margin: 0;
    font-size: 12px;
    color: #ff8a8a;
  }
</style>
