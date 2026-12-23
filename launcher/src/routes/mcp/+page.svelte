<script lang="ts">
  // Custom MCP servers, with the "This project | All projects" switch
  // (approved GUI mockup, 2026-12-23). "This project" is McpServerList, the
  // same list the project page shows. "All projects" is the configuration of
  // this computer (approved GUI mockup, 2026-12-04): one row per server with
  // its status, and a slide-in drawer (DetailsDrawer) for the selected
  // server's details and actions, or for the "Add custom MCP server" form. Env
  // VALUES are never rendered (they can be credentials); the drawer lists the
  // variable names only. Rules: `$lib/mcp/mcp-view.ts`.
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { invoke, safeInvoke, isTauriRuntime } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import Toast from '$lib/components/Toast.svelte';
  import Term from '$lib/components/Term.svelte';
  import ScopeSwitch from '$lib/layout/ScopeSwitch.svelte';
  import ScopeTitle from '$lib/layout/ScopeTitle.svelte';
  import { chooseScope, resolveScope, scopeSubject, type ScopeChoice } from '$lib/scope';
  import { projects, selectedProject, getSelectedProjectId } from '$lib/stores/projects';
  import McpServerList from '$lib/mcp/McpServerList.svelte';
  import { loadOffInProjects, type OffInProjects } from '$lib/mcp/project-mcp';
  import DetailsDrawer from '$lib/components/DetailsDrawer.svelte';
  // PR-37 (v0.2.12 / 2026-05-16): MCP-page maintenance section.
  // Surfaces re-register + stale-entry rewrite. Backed by
  // commands::maintenance::* Tauri commands.
  import McpMaintenanceSection from '$lib/components/McpMaintenanceSection.svelte';
  import {
    commandLine,
    envKeys,
    filterMcpServers,
    parseArgsText,
    parseEnvText,
    type McpFilter,
    type McpServer,
  } from '$lib/mcp/mcp-view';

  // `?view=all` is the link from a project's own MCP list to the computer's.
  let choice = $state<ScopeChoice | null>(
    typeof window !== 'undefined' &&
      new URLSearchParams(window.location.search).get('view') === 'all'
      ? chooseScope('all', getSelectedProjectId())
      : null,
  );
  // A choice ends with the selection it was made for (rule in `$lib/scope`).
  $effect.pre(() => {
    if (choice && choice.projectId !== $selectedProject?.id) choice = null;
  });
  const scope = $derived(resolveScope(choice, $selectedProject?.id));

  let servers = $state<McpServer[]>([]);
  let loading = $state(true);

  let query = $state('');
  let filter = $state<McpFilter>('all');
  const shown = $derived(filterMcpServers(servers, query, filter));

  // Drawer: a server's details, or the add form.
  let drawerId = $state<string | null>(null);
  let adding = $state(false);
  const drawerServer = $derived(drawerId ? (servers.find((s) => s.id === drawerId) ?? null) : null);
  const drawerOpen = $derived(adding || drawerServer !== null);

  let nId = $state('');
  let nName = $state('');
  let nDescription = $state('');
  let nCommand = $state('');
  let nArgs = $state('');
  let nEnv = $state('');
  let saving = $state(false);
  let addError = $state<string | null>(null);

  const inTauri = isTauriRuntime();

  // Which projects turned a server off for themselves. Read each time "All
  // projects" opens: "This project" may just have changed it.
  let offIn = $state<OffInProjects>({ byServer: {}, unread: [] });
  let offInRequest = 0;
  const serverIds = $derived(servers.map((s) => s.id).join('\n'));
  $effect(() => {
    if (!inTauri || scope !== 'all' || !serverIds) return;
    const ids = serverIds.split('\n');
    const list = $projects.projects;
    const mine = ++offInRequest;
    void loadOffInProjects(list, ids).then((next) => {
      if (mine === offInRequest) offIn = next;
    });
  });

  function showScope(next: 'project' | 'all') {
    closeDrawer();
    choice = chooseScope(next, $selectedProject?.id);
  }

  async function load() {
    loading = true;
    try {
      // Soft read — null means browser preview, render placeholder.
      const result = await safeInvoke<McpServer[]>('get_mcp_servers');
      servers = result ?? [];
    } catch (e) {
      toast.error(e);
    } finally {
      loading = false;
    }
  }

  function openDetails(id: string) {
    adding = false;
    drawerId = id;
  }

  function openAdd() {
    drawerId = null;
    addError = null;
    adding = true;
  }

  function closeDrawer() {
    adding = false;
    drawerId = null;
  }

  async function add() {
    addError = null;
    if (!nId.trim() || !nCommand.trim()) {
      addError = 'ID and command are required';
      return;
    }
    saving = true;
    try {
      const updated = await invoke<McpServer[]>('add_custom_mcp_server', {
        server: {
          id: nId.trim(),
          name: nName.trim() || nId.trim(),
          description: nDescription.trim(),
          enabled: true,
          command: nCommand.trim(),
          args: parseArgsText(nArgs),
          env: parseEnvText(nEnv),
          min_tier: 'free',
          port: null,
          configurable: true,
          settings: {},
        },
      });
      servers = updated;
      toast.success('Server added');
      const id = nId.trim();
      nId = nName = nDescription = nCommand = nArgs = nEnv = '';
      openDetails(id);
    } catch (e) {
      addError = e instanceof Error ? e.message : String(e);
    } finally {
      saving = false;
    }
  }

  async function remove(id: string) {
    if (!confirm(`Remove MCP server "${id}"?`)) return;
    try {
      const updated = await invoke<McpServer[]>('remove_mcp_server', { mcpId: id });
      servers = updated;
      if (drawerId === id) closeDrawer();
    } catch (e) { toast.error(e); }
  }

  async function toggle(id: string, enabled: boolean) {
    try {
      const updated = await invoke<McpServer[]>('toggle_mcp_server', {
        mcpId: id,
        enabled,
      });
      servers = updated;
    } catch (e) { toast.error(e); }
  }

  onMount(load);
</script>

<svelte:head>
  <title>MCP — VCT Launcher</title>
</svelte:head>

<div class="mcp-page">
  <header class="mcp-header">
    <button class="mcp-back" onclick={() => goto('/')}>← Back</button>
    <ScopeTitle page="MCP servers" subject={scopeSubject(scope, $selectedProject?.name)} />
  </header>
  <div class="mcp-scope">
    <ScopeSwitch
      project={$selectedProject}
      total={$projects.projects.length}
      value={scope}
      onchange={showScope}
    />
  </div>

  {#if !inTauri}
    <p class="mcp-placeholder">
      Custom MCP servers require the desktop app. Run
      <code>npm run tauri:dev</code> from <code>launcher/</code> to add,
      remove, or toggle servers.
    </p>
  {/if}

  {#if scope === 'project' && $selectedProject}
    <div class="mcp-lead">
      <p>
        Which <Term key="mcp-server">MCP servers</Term> Claude can use when it works in
        {$selectedProject.name}.
      </p>
    </div>
    {#if inTauri}
      <div class="mcp-project">
        <McpServerList
          projectId={$selectedProject.id}
          projectName={$selectedProject.name}
          onShowAll={() => showScope('all')}
        />
      </div>
    {/if}
  {:else}
  <div class="mcp-lead">
    <p>
      <Term key="mcp-server">MCP servers</Term> registered on this computer. Off here means off
      in every project.
    </p>
    <button class="mcp-btn-primary" onclick={openAdd} disabled={!inTauri} title={inTauri ? '' : 'Needs the desktop app'}>
      + Add custom MCP server
    </button>
  </div>
  {#if offIn.unread.length > 0}
    <p class="mcp-unread" role="status">
      Could not read which servers are off in: {offIn.unread.join(', ')}.
    </p>
  {/if}

  {#if inTauri}
    <div class="mcp-maint"><McpMaintenanceSection /></div>
  {/if}

  <div class="mcp-host">
    <div class="mcp-toolbar" role="search">
      <input class="mcp-input" type="search" bind:value={query} placeholder="Filter servers" aria-label="Filter servers" />
      <label>Show
        <select bind:value={filter}>
          <option value="all">All</option>
          <option value="enabled">Enabled</option>
          <option value="disabled">Disabled</option>
          <option value="custom">Custom (yours)</option>
          <option value="system">System-managed</option>
        </select>
      </label>
      <span class="mcp-count">{shown.length} of {servers.length}</span>
    </div>

    {#if loading}
      <p class="mcp-empty">Loading…</p>
    {:else if servers.length === 0}
      <p class="mcp-empty">No MCP servers configured.</p>
    {:else if shown.length === 0}
      <p class="mcp-empty">No server matches this filter.</p>
    {:else}
      <div class="mcp-list" role="list">
        {#each shown as s (s.id)}
          <div class="mcp-row" class:on={drawerId === s.id} class:off={!s.enabled} role="listitem">
            <span class="mcp-dot" class:enabled={s.enabled} aria-hidden="true"></span>
            <button class="mcp-row-main" onclick={() => openDetails(s.id)} aria-label={`Details: ${s.name}`}>
              <strong>{s.name}</strong>
              <code class="mcp-id">{s.id}</code>
              {#if s.description}<small>{s.description}</small>{/if}
              {#if s.enabled && offIn.byServer[s.id]}
                <small class="mcp-off-in">off in {offIn.byServer[s.id].join(', ')}</small>
              {/if}
            </button>
            <span class="pill" class:ok={s.enabled}>{s.enabled ? 'enabled' : 'disabled'}</span>
            <span class="mcp-tier mcp-tier-{s.min_tier}">{s.min_tier}</span>
            <span class="pill">{s.configurable ? 'custom' : 'system'}</span>
            <label class="mcp-toggle" title={s.enabled ? 'Disable' : 'Enable'}>
              <input
                type="checkbox"
                checked={s.enabled}
                onchange={(e) => toggle(s.id, (e.target as HTMLInputElement).checked)}
                aria-label={`${s.enabled ? 'Disable' : 'Enable'} ${s.name}`}
              />
            </label>
            <button class="mcp-btn" onclick={() => openDetails(s.id)}>Details</button>
          </div>
        {/each}
      </div>
    {/if}

    <DetailsDrawer
      open={drawerOpen}
      label={adding ? 'Add custom MCP server' : `Details: ${drawerServer?.name ?? ''}`}
      contentKey={adding ? '__add__' : drawerId}
      onClose={closeDrawer}
    >
      {#if adding}
        <h2 class="dr-title">Add custom MCP server</h2>
        <p class="dr-sub">Runs on this machine and is registered for Claude Code.</p>
        <form class="dr-form" onsubmit={(e) => { e.preventDefault(); void add(); }}>
          <label><span>ID *</span><input bind:value={nId} placeholder="my-mcp" required /></label>
          <label><span>Name</span><input bind:value={nName} placeholder="My MCP" /></label>
          <label><span>Description</span><input bind:value={nDescription} placeholder="What this MCP does" /></label>
          <label><span>Command *</span><input bind:value={nCommand} placeholder="/path/to/server.py or 'node'" required /></label>
          <label><span>Args (one per line)</span>
            <textarea bind:value={nArgs} rows="3" placeholder="--port&#10;8080"></textarea>
          </label>
          <label><span>Env (KEY=VALUE per line)</span>
            <textarea bind:value={nEnv} rows="3" placeholder="API_KEY=secret"></textarea>
          </label>
          {#if addError}<p class="dr-error" role="alert">{addError}</p>{/if}
          <div class="dr-actions">
            <button type="submit" class="mcp-btn-primary" disabled={saving}>{saving ? 'Saving…' : 'Save server'}</button>
            <button type="button" class="mcp-btn" onclick={closeDrawer} disabled={saving}>Cancel</button>
          </div>
        </form>
      {:else if drawerServer}
        {@const s = drawerServer}
        <h2 class="dr-title">{s.name}</h2>
        <p class="dr-sub"><code>{s.id}</code></p>
        <div class="dr-badges">
          <span class="pill" class:ok={s.enabled}>{s.enabled ? 'enabled' : 'disabled'}</span>
          <span class="mcp-tier mcp-tier-{s.min_tier}">{s.min_tier}</span>
          <span class="pill">{s.configurable ? 'custom' : 'system-managed'}</span>
        </div>
        {#if s.description}<p class="dr-desc">{s.description}</p>{/if}
        <dl class="dr-dl">
          <dt>Command</dt>
          <dd><code class="dr-code">{commandLine(s)}</code></dd>
          {#if s.port !== null}
            <dt>Port</dt>
            <dd><code>{s.port}</code></dd>
          {/if}
          <dt>Environment</dt>
          <dd>
            {#if envKeys(s).length > 0}
              <div class="dr-env">{#each envKeys(s) as k (k)}<code>{k}</code>{/each}</div>
              <small class="dr-note">Names only: values are not shown here.</small>
            {:else}
              <span class="dr-note">No variables.</span>
            {/if}
          </dd>
        </dl>
        <div class="dr-actions">
          <button class="mcp-btn" onclick={() => toggle(s.id, !s.enabled)}>{s.enabled ? 'Disable' : 'Enable'}</button>
          {#if s.configurable}
            <button class="mcp-btn danger" onclick={() => remove(s.id)}>Remove</button>
          {:else}
            <small class="dr-note">System-managed: installed and updated by the orchestrator, so it cannot be removed here.</small>
          {/if}
        </div>
      {/if}
    </DetailsDrawer>
  </div>
  {/if}
</div>

<Toast />

<style>
  .mcp-page { min-height: 100vh; background: var(--color-bg, #0e0e16); color: var(--color-light, #e8e8ee); }
  .mcp-header { display: flex; align-items: center; gap: 12px; padding: 14px 24px 10px; }
  .mcp-scope { display: flex; padding: 0 24px 12px; }
  .mcp-lead { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 0 24px; }
  .mcp-lead p { margin: 0; font-size: 13px; color: var(--color-mid); overflow-wrap: anywhere; }
  .mcp-unread { margin: 8px 24px 0; font-size: 12px; color: #ffb066; overflow-wrap: anywhere; }
  .mcp-project { margin: 12px 24px 24px; }
  .mcp-back { flex-shrink: 0; white-space: nowrap; }
  .mcp-back, .mcp-btn-primary, .mcp-btn {
    padding: 6px 12px; border-radius: 8px; cursor: pointer; font-size: 12px; font-weight: 500;
    border: 1px solid rgba(255,255,255,0.12); background: rgba(255,255,255,0.05); color: inherit;
  }
  .mcp-btn:hover:not(:disabled) { background: rgba(255,255,255,0.1); }
  .mcp-btn-primary { background: rgb(0,191,166); border-color: rgb(0,191,166); color: #001a17; font-weight: 700; }
  .mcp-btn-primary:disabled, .mcp-btn:disabled { opacity: 0.5; cursor: default; }
  .mcp-btn.danger { color: #ff8fa3; border-color: rgba(255,93,115,0.4); }
  .mcp-maint { padding: 0 24px; }
  .mcp-placeholder {
    margin: 4px 24px 12px; padding: 12px 14px;
    background: rgba(255,159,64,0.08);
    border: 1px solid rgba(255,159,64,0.2);
    border-radius: 8px;
    color: #ffb066; font-size: 12px;
  }
  .mcp-placeholder code {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    color: #c4b3ff; font-size: 11px;
  }
  .mcp-host { position: relative; margin: 12px 24px 24px; min-height: 480px; }
  .mcp-toolbar { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
  .mcp-toolbar label { display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--color-mid); }
  .mcp-toolbar select, .mcp-input {
    padding: 7px 10px; border-radius: 8px; border: 1px solid var(--color-border);
    background: rgba(0,0,0,0.25); color: var(--color-text); font: inherit; font-size: 13px;
  }
  .mcp-input { width: 240px; }
  .mcp-count { font-size: 12px; color: var(--color-mid); }
  .mcp-empty { padding: 40px; text-align: center; color: #888; }
  .mcp-list { display: flex; flex-direction: column; gap: 8px; }
  .mcp-row {
    display: grid;
    grid-template-columns: 10px minmax(0, 1fr) auto auto auto auto auto;
    gap: 12px; align-items: center;
    padding: 10px 12px;
    border: 1px solid var(--color-border); border-radius: 10px;
    background: rgba(255,255,255,0.03);
  }
  .mcp-row.on { border-color: var(--color-teal); }
  .mcp-row.off { opacity: 0.75; }
  .mcp-dot { width: 9px; height: 9px; border-radius: 50%; background: #56618a; }
  .mcp-dot.enabled { background: var(--color-teal); }
  .mcp-row-main {
    display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px;
    min-width: 0; background: none; border: none; padding: 0;
    color: inherit; font: inherit; text-align: left; cursor: pointer;
  }
  .mcp-row-main strong { font-size: 13.5px; }
  .mcp-row-main small { flex-basis: 100%; color: var(--color-mid); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .mcp-row-main small.mcp-off-in { white-space: normal; overflow-wrap: anywhere; color: #ffb066; }
  .mcp-id { font-family: ui-monospace, monospace; font-size: 11px; color: #888; }
  .pill { font-size: 10.5px; padding: 2px 8px; border-radius: 8px; background: rgba(255,255,255,0.07); color: #c8cfe6; white-space: nowrap; }
  .pill.ok { background: rgba(0,191,166,0.15); color: #0fc; }
  .mcp-tier { font-size: 10.5px; padding: 2px 8px; border-radius: 8px; background: rgba(255,255,255,0.08); color: #ccc; }
  .mcp-tier-free { background: rgba(0,191,166,0.15); color: #0fc; }
  .mcp-tier-pro { background: rgba(123,95,255,0.15); color: #c4b3ff; }
  .mcp-toggle { display: flex; align-items: center; cursor: pointer; }

  .dr-title { margin: 0 44px 4px 0; font-size: 18px; }
  .dr-sub { margin: 0 0 12px; font-size: 12px; color: var(--color-mid); }
  .dr-sub code, .dr-dl code { font-family: ui-monospace, monospace; }
  .dr-badges { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 10px; }
  .dr-desc { font-size: 13px; color: #d3daf0; line-height: 1.5; }
  .dr-dl { margin: 12px 0; display: grid; gap: 6px; }
  .dr-dl dt { font-size: 10.5px; font-weight: 800; letter-spacing: 0.12em; text-transform: uppercase; color: var(--color-mid); margin-top: 6px; }
  .dr-dl dd { margin: 0; font-size: 12.5px; }
  .dr-code { display: block; padding: 8px; border-radius: 6px; background: rgba(0,0,0,0.3); word-break: break-all; font-size: 11.5px; }
  .dr-env { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 4px; }
  .dr-env code { padding: 2px 6px; border-radius: 5px; background: #17224b; color: #aab6dc; font-size: 11px; }
  .dr-note { color: var(--color-mid); font-size: 11.5px; }
  .dr-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-top: 14px; }
  .dr-form { display: flex; flex-direction: column; gap: 10px; }
  .dr-form label { display: flex; flex-direction: column; gap: 4px; font-size: 11.5px; color: var(--color-mid); }
  .dr-form input, .dr-form textarea {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.12); color: inherit;
    padding: 7px 9px; border-radius: 6px; font-size: 12.5px; font-family: inherit;
  }
  .dr-form textarea { font-family: ui-monospace, monospace; resize: vertical; }
  .dr-error { margin: 0; color: #ff8fa3; font-size: 12px; }
  @media (max-width: 760px) {
    .mcp-row { grid-template-columns: 10px minmax(0, 1fr) auto; }
    .mcp-row > .pill, .mcp-row > .mcp-tier { display: none; }
  }
</style>
