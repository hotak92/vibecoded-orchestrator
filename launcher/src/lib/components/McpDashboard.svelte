<script lang="ts">
  import { invoke } from '$lib/tauri';
  import DialogRoot from '$lib/components/DialogRoot.svelte';
  import {
    RL_OPT_IN_EXPLAINER,
    rlDefaultLine,
    rlScoringSwitchView,
    type RlScoringDefault,
  } from '$lib/rl-scoring-default';
  import RlScoringSwitch from '$lib/components/RlScoringSwitch.svelte';
  import LoadError from '$lib/components/LoadError.svelte';
  import TelemetryConsent from '$lib/preferences/TelemetryConsent.svelte';
  import { goto } from '$app/navigation';
  import { toast } from '$lib/stores/toast';
  import type { TelemetryStatus } from '$lib/types/project-state';

  let { onClose }: { onClose: () => void } = $props();

  interface McpSetting {
    label: string;
    value: string;
    setting_type: string;
    description: string;
    editable: boolean;
  }

  interface McpServer {
    id: string;
    name: string;
    description: string;
    enabled: boolean;
    command: string;
    port: number | null;
    configurable: boolean;
    settings: Record<string, McpSetting>;
  }

  interface OrchestratorConfig {
    install_path: string;
    rl_retrieval_enabled: boolean;
    mcp_servers: McpServer[];
  }

  let config = $state<OrchestratorConfig | null>(null);
  // v0.2.100 W5R-02: the RL scoring lock, served by the backend from its one
  // home (`vco_lib/rl_scoring_lock.toml`). `undefined` = not loaded / read
  // failed — the switch then renders disabled + unchecked, never a guess.
  let rlLock = $state<string | null | undefined>(undefined);
  // v0.2.106 (owner 2026-11-12): RL scoring's served "nothing chosen" default
  // (on only with a trained model bundled for the active profile).
  let rlDefault = $state<RlScoringDefault | null | undefined>(undefined);
  // The one automatic-update-check preference (Preferences → Updates shows the
  // same one). `null` = not read: the switch is then disabled, never a guess.
  let autoCheck = $state<boolean | null>(null);
  let autoCheckSaving = $state(false);
  // Privacy tab: `telemetry_status`, read when the tab is first opened.
  let telemetry = $state<TelemetryStatus | null>(null);
  let telemetryError = $state<string | null>(null);
  let telemetryLoading = $state(false);
  let loading = $state(true);
  let error = $state<string | null>(null);
  let editingMcp = $state<string | null>(null);
  let activeTab = $state<'services' | 'features' | 'telemetry'>('services');

  async function loadConfig() {
    loading = true;
    error = null;
    try {
      const [cfg, auto, lock, rlDef] = await Promise.all([
        invoke<OrchestratorConfig>('get_orchestrator_config'),
        invoke<boolean>('get_auto_check_enabled').catch((e) => {
          console.warn('[McpDashboard] get_auto_check_enabled read failed:', e);
          return null;
        }),
        invoke<string | null>('rl_scoring_lock').catch((e) => {
          console.warn('[McpDashboard] rl_scoring_lock read failed:', e);
          return undefined;
        }),
        invoke<RlScoringDefault>('rl_scoring_default').catch((e) => {
          console.warn('[McpDashboard] rl_scoring_default read failed:', e);
          return null;
        }),
      ]);
      config = cfg;
      autoCheck = auto;
      rlLock = lock;
      rlDefault = rlDef;
    } catch (e) {
      error = e instanceof Error ? e.message : String(e);
    } finally {
      loading = false;
    }
  }

  async function loadTelemetry() {
    telemetryLoading = true;
    try {
      telemetry = await invoke<TelemetryStatus>('telemetry_status');
      telemetryError = null;
    } catch (e) {
      telemetryError = e instanceof Error ? e.message : String(e);
    } finally {
      telemetryLoading = false;
    }
  }

  function openPrivacyTab() {
    activeTab = 'telemetry';
    if (!telemetry && !telemetryLoading) void loadTelemetry();
  }

  function openPreferences(section: string) {
    onClose();
    void goto(`/preferences?section=${section}`);
  }

  async function toggleAutoCheck(e: Event) {
    const box = e.currentTarget as HTMLInputElement;
    const next = box.checked;
    autoCheckSaving = true;
    try {
      await invoke('set_auto_check_enabled', { enabled: next });
      autoCheck = next;
    } catch (err) {
      toast.error(err);
    } finally {
      autoCheckSaving = false;
      // A failed write leaves the switch as it was: show that, not the click.
      box.checked = autoCheck ?? false;
    }
  }

  async function toggleMcp(mcpId: string, enabled: boolean) {
    error = null;
    try {
      const servers = await invoke<McpServer[]>('toggle_mcp_server', { mcpId, enabled });
      if (config) config.mcp_servers = servers;
    } catch (e) {
      error = e instanceof Error ? e.message : String(e);
    }
  }

  async function updateMcpSetting(mcpId: string, key: string, value: string) {
    error = null;
    try {
      const updated = await invoke<McpServer>('update_mcp_setting', {
        mcpId, settingKey: key, settingValue: value,
      });
      if (config) {
        const idx = config.mcp_servers.findIndex(s => s.id === mcpId);
        if (idx >= 0) config.mcp_servers[idx] = updated;
      }
    } catch (e) {
      error = e instanceof Error ? e.message : String(e);
    }
  }

  async function updateSetting(key: string, value: string) {
    error = null;
    try {
      config = await invoke<OrchestratorConfig>('update_orchestrator_setting', { key, value });
    } catch (e) {
      error = e instanceof Error ? e.message : String(e);
    }
  }

  // v0.2.100: the RL-Scored Retrieval switch is the global default of the
  // per-project RL toggle. While the RL scoring lock holds it renders the
  // truth — unchecked, disabled, with the reason (see $lib/rl-scoring-default).
  const rlSwitch = $derived(
    config
      ? rlScoringSwitchView(config.rl_retrieval_enabled, rlLock)
      : null,
  );

  function isContainerService(cmd: string): boolean {
    return cmd.startsWith('container:');
  }

  // Load on mount
  $effect(() => { loadConfig(); });
</script>

<!-- Bug 26: native <dialog> top-layer rendering via DialogRoot. -->
<DialogRoot open={true} width="680px" onClose={onClose}>
  {#snippet header()}
    <div class="dashboard-header-row">
      <h2>Orchestrator Dashboard</h2>
      <button class="close-btn" onclick={onClose} aria-label="Close">&times;</button>
    </div>
    <!-- Tabs (rendered in header so they stay pinned above the scrolling body) -->
    <div class="tab-bar">
      <button class="tab" class:active={activeTab === 'services'} onclick={() => activeTab = 'services'}>
        Services
      </button>
      <button class="tab" class:active={activeTab === 'features'} onclick={() => activeTab = 'features'}>
        Features
      </button>
      <button class="tab" class:active={activeTab === 'telemetry'} onclick={openPrivacyTab}>
        Privacy
      </button>
    </div>
  {/snippet}
  {#snippet body()}
    {#if loading}
      <div class="spinner"></div>
    {:else if !config}
      <!-- A failed first load: the error and a Retry, never an empty dialog. -->
      <LoadError what="the dashboard" message={error ?? 'No answer from the launcher.'} onRetry={() => void loadConfig()} />
    {:else}
      <div class="dashboard-body-inner">

        {#if error}
          <div class="error-box">{error}</div>
        {/if}

        <!-- Tab: Services (MCP servers) -->
        {#if activeTab === 'services'}
          <div class="services-grid">
            {#each config.mcp_servers as server}
              <div class="service-card" class:disabled={!server.enabled}>
                <div class="service-header">
                  <div class="service-info">
                    <h3>{server.name}</h3>
                    <p class="service-desc">{server.description}</p>
                    {#if isContainerService(server.command)}
                      <span class="service-badge containerized">Container</span>
                    {:else}
                      <span class="service-badge process">Process</span>
                    {/if}
                    {#if server.port}
                      <span class="service-badge port">:{server.port}</span>
                    {/if}
                  </div>
                  {#if server.configurable}
                    <label class="toggle-switch">
                      <input type="checkbox" checked={server.enabled}
                        onchange={(e) => toggleMcp(server.id, (e.target as HTMLInputElement).checked)} />
                      <span class="toggle-slider"></span>
                    </label>
                  {:else}
                    <!-- SF-1 (v0.2.101): legacy wrapper rows get NO destructive
                         global switch — the global toggle's OFF deregisters the
                         entry (a one-way loss: ON is refused because registration
                         was retired), so the switch renders INERT (disabled, no
                         onchange) and the note names the channel that works: the
                         per-project Permissions toggle (disabledMcpServers). -->
                    <div class="legacy-mcp-wrap">
                      <label class="toggle-switch"
                        title="Global on/off is not available for this legacy entry">
                        <input type="checkbox" checked={server.enabled} disabled
                          data-testid={`mcp-legacy-switch-${server.id}`} />
                        <span class="toggle-slider"></span>
                      </label>
                      <span class="legacy-mcp-note">Per-project toggle only — each project's Permissions tab</span>
                    </div>
                  {/if}
                </div>

                <!-- Settings (expandable) -->
                {#if server.configurable && Object.keys(server.settings).length > 0}
                  <button class="settings-toggle"
                    onclick={() => editingMcp = editingMcp === server.id ? null : server.id}>
                    {editingMcp === server.id ? 'Hide settings' : 'Settings'}
                  </button>

                  {#if editingMcp === server.id}
                    <div class="settings-panel">
                      {#each Object.entries(server.settings) as [key, setting]}
                        {@const inputId = `mcp-setting-${server.id}-${key}`}
                        <div class="setting-row">
                          <label class="setting-label" title={setting.description} for={inputId}>
                            {setting.label}
                          </label>
                          {#if setting.setting_type === 'bool'}
                            <input id={inputId} type="checkbox" checked={setting.value === 'true'}
                              disabled={!setting.editable}
                              onchange={(e) => updateMcpSetting(server.id, key, String((e.target as HTMLInputElement).checked))} />
                          {:else if setting.setting_type === 'secret'}
                            <input id={inputId} type="password" value={setting.value}
                              disabled={!setting.editable}
                              onblur={(e) => updateMcpSetting(server.id, key, (e.target as HTMLInputElement).value)}
                              placeholder="Enter value..." />
                          {:else}
                            <input id={inputId} type="text" value={setting.value}
                              disabled={!setting.editable}
                              onblur={(e) => updateMcpSetting(server.id, key, (e.target as HTMLInputElement).value)} />
                          {/if}
                        </div>
                      {/each}
                    </div>
                  {/if}
                {/if}
              </div>
            {/each}
          </div>

        <!-- Tab: Features -->
        {:else if activeTab === 'features'}
          <div class="features-list">
            <!-- Automatic update check: the preference both update checks read
                 (Preferences → Updates shows the same switch). -->
            <div class="feature-row">
              <div class="feature-info">
                <h3>Check for updates automatically</h3>
                <p>
                  Hourly while the launcher is open, plus a daily background check. Updates are
                  installed only when you choose to.
                  <button class="link-btn" onclick={() => openPreferences('update-options')}>Update settings</button>
                </p>
                {#if autoCheck === null}
                  <p class="rl-locked-notice">This setting could not be read.</p>
                {/if}
              </div>
              <label class="toggle-switch">
                <input type="checkbox" data-testid="auto-check-switch" checked={autoCheck ?? false}
                  aria-label="Check for updates automatically"
                  disabled={autoCheck === null || autoCheckSaving}
                  onchange={toggleAutoCheck} />
                <span class="toggle-slider"></span>
              </label>
            </div>

            <!-- RL Retrieval -->
            <div class="feature-row">
              <div class="feature-info">
                <h3>RL-Scored Retrieval</h3>
                <p>Default for every project's RL reranker toggle — projects with no setting of their own follow it</p>
                <p class="rl-opt-in" data-testid="rl-opt-in-explainer">{RL_OPT_IN_EXPLAINER}</p>
                <p class="rl-opt-in" data-testid="rl-default-line">
                  With no host-wide choice stored: {rlDefaultLine(rlDefault)}
                </p>
                {#if rlSwitch?.notice}
                  <p class="rl-locked-notice" data-testid="rl-scoring-locked-notice">{rlSwitch.notice}</p>
                {/if}
                {#if rlSwitch?.storedNote}
                  <p class="rl-locked-notice">{rlSwitch.storedNote}</p>
                {/if}
              </div>
              <RlScoringSwitch
                view={rlSwitch}
                onToggle={(checked) => updateSetting('rl_retrieval_enabled', String(checked))}
              />
            </div>
          </div>

        <!-- Tab: Telemetry -->
        {:else if activeTab === 'telemetry'}
          <div class="features-list">
            <p class="telemetry-intro">
              What VCO may send off this computer. Nothing is uploaded unless both switches are on.
              They are the same switches as in
              <button class="link-btn" onclick={() => openPreferences('privacy')}>Preferences → Privacy</button>.
            </p>
            {#if telemetryError}
              <LoadError what="the telemetry settings" message={telemetryError} busy={telemetryLoading}
                onRetry={() => void loadTelemetry()} />
            {:else if telemetryLoading && !telemetry}
              <div class="spinner"></div>
            {/if}
            {#if telemetry}
              <TelemetryConsent bind:status={telemetry} />
            {/if}
          </div>
        {/if}
      </div>
    {/if}
  {/snippet}
</DialogRoot>

<style>
  /* Bug 26: backdrop / sizing / shell now handled by DialogRoot. */
  .dashboard-header-row {
    display: flex;
    align-items: center;
    gap: 12px;
  }
  .dashboard-header-row h2 { font-size: 18px; font-weight: 600; flex: 1; margin: 0; }
  .close-btn {
    background: none; border: none; color: var(--color-mid);
    font-size: 24px; cursor: pointer; padding: 0 4px;
  }
  .close-btn:hover { color: var(--color-text); }
  .dashboard-body-inner { padding-top: 4px; }

  /* Tabs (sit at the bottom of the dialog header). */
  .tab-bar {
    display: flex;
    border-bottom: 1px solid var(--color-border);
    margin: 12px -20px -16px;  /* counter dialog-header padding so tabs span full width */
    padding: 0 20px;
  }
  .tab {
    padding: 12px 20px;
    background: none;
    border: none;
    border-bottom: 2px solid transparent;
    color: var(--color-mid);
    font-size: 14px;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
  }
  .tab:hover { color: var(--color-text); }
  .tab.active { color: var(--color-teal); border-bottom-color: var(--color-teal); }

  /* Service cards */
  .services-grid { display: flex; flex-direction: column; gap: 12px; }
  .service-card {
    background: var(--color-card);
    border: 1px solid var(--color-border);
    border-radius: 12px;
    padding: 16px;
    transition: border-color 0.2s;
  }
  .service-card:hover { border-color: rgba(255, 255, 255, 0.12); }
  .service-card.disabled { opacity: 0.6; }
  .service-header { display: flex; justify-content: space-between; align-items: flex-start; }
  .service-info h3 { font-size: 15px; font-weight: 600; margin-bottom: 4px; }
  .service-desc { font-size: 12px; color: var(--color-muted); margin-bottom: 8px; }
  .service-badge {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 4px;
    font-size: 11px;
    font-weight: 500;
    margin-right: 6px;
  }
  .service-badge.containerized { background: rgba(0, 191, 166, 0.1); color: var(--color-teal); }
  .service-badge.process { background: rgba(123, 95, 255, 0.1); color: var(--color-purple); }
  .service-badge.port { background: rgba(255, 255, 255, 0.05); color: var(--color-mid); }

  /* Toggle switch */
  .toggle-switch { position: relative; display: inline-block; width: 44px; height: 24px; flex-shrink: 0; }
  .toggle-switch input { opacity: 0; width: 0; height: 0; }
  .toggle-slider {
    position: absolute; inset: 0;
    background: var(--color-muted);
    border-radius: 24px;
    cursor: pointer;
    transition: background 0.3s;
  }
  .toggle-slider::before {
    content: '';
    position: absolute;
    height: 18px; width: 18px;
    left: 3px; bottom: 3px;
    background: white;
    border-radius: 50%;
    transition: transform 0.3s;
  }
  .toggle-switch input:checked + .toggle-slider { background: var(--color-teal); }
  .toggle-switch input:checked + .toggle-slider::before { transform: translateX(20px); }
  .toggle-switch input:disabled + .toggle-slider { opacity: 0.4; cursor: not-allowed; }

  /* SF-1 (v0.2.101): legacy wrapper row — inert switch + note pointing at
     the per-project Permissions toggle (the non-destructive channel). */
  .legacy-mcp-wrap { display: flex; flex-direction: column; align-items: flex-end; gap: 4px; }
  .legacy-mcp-note {
    font-size: 11px;
    color: var(--color-muted);
    max-width: 240px;
    text-align: right;
    line-height: 1.4;
  }

  /* Settings panel */
  .settings-toggle {
    background: none;
    border: none;
    color: var(--color-teal);
    font-size: 12px;
    cursor: pointer;
    padding: 4px 0;
    margin-top: 8px;
  }
  .settings-toggle:hover { text-decoration: underline; }
  .settings-panel {
    margin-top: 12px;
    padding-top: 12px;
    border-top: 1px solid var(--color-border);
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .setting-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
  }
  .setting-label {
    font-size: 13px;
    color: var(--color-mid);
    flex-shrink: 0;
    cursor: help;
  }
  .setting-row input[type="text"],
  .setting-row input[type="password"] {
    flex: 1;
    padding: 6px 10px;
    background: var(--color-bg);
    border: 1px solid var(--color-border);
    border-radius: 6px;
    color: var(--color-text);
    font-size: 13px;
    font-family: 'JetBrains Mono', monospace;
  }
  .setting-row input:focus { outline: none; border-color: var(--color-teal); }
  .setting-row input:disabled { opacity: 0.5; }

  /* Features list */
  .features-list { display: flex; flex-direction: column; gap: 16px; }
  .feature-row {
    display: flex;
    align-items: center;
    gap: 16px;
    padding: 14px 16px;
    background: var(--color-card);
    border: 1px solid var(--color-border);
    border-radius: 12px;
  }
  .feature-info { flex: 1; }
  .feature-info h3 { font-size: 14px; font-weight: 600; margin-bottom: 2px; }
  .feature-info p { font-size: 12px; color: var(--color-muted); }
  .rl-locked-notice { margin-top: 4px; padding-left: 8px; border-left: 2px solid var(--color-purple, #7b5fff); }
  .rl-opt-in { margin-top: 4px; font-size: 0.85em; opacity: 0.85; }
  .link-btn {
    background: none;
    border: none;
    padding: 0;
    color: var(--color-teal);
    font: inherit;
    cursor: pointer;
    text-decoration: underline;
  }

  /* Telemetry */
  .telemetry-intro { margin: 0; font-size: 13px; color: var(--color-mid); line-height: 1.6; }

  /* Error */
  .error-box {
    padding: 10px 14px;
    background: rgba(255, 79, 79, 0.1);
    border: 1px solid rgba(255, 79, 79, 0.3);
    border-radius: 8px;
    font-size: 13px;
    margin-bottom: 16px;
  }

  /* Spinner */
  .spinner {
    width: 32px; height: 32px;
    border: 3px solid var(--color-border);
    border-top-color: var(--color-teal);
    border-radius: 50%;
    animation: spin 0.8s linear infinite;
    margin: 48px auto;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
</style>
