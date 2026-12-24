<script lang="ts">
  // Coordination in the Hub style of the approved mockup (2026-12-04):
  // headline numbers, then Team status / Identity + Supabase / Telegram side
  // by side. Same fields and actions as before (Save, Test connection,
  // Apply schema with its confirmation dialog, Refresh team status).
  import { keyPlaceholder, keyHint } from '$lib/secret-presence-copy';
  import { onMount } from 'svelte';
  import { invoke, isTauriRuntime } from '$lib/tauri';
  import LoadError from '$lib/components/LoadError.svelte';
  import { selectedProject } from '$lib/stores/projects';
  import { toast } from '$lib/stores/toast';
  import Toast from '$lib/components/Toast.svelte';
  import NoProjectBanner from '$lib/components/NoProjectBanner.svelte';
  import StatRow from '$lib/layout/StatRow.svelte';
  import ScopeTitle from '$lib/layout/ScopeTitle.svelte';
  import BoardColumns from '$lib/layout/BoardColumns.svelte';
  import BoardColumn from '$lib/layout/BoardColumn.svelte';
  import { coordinationStats } from '$lib/dashboard-stats';
  import type {
    CoordinationConfig,
    ConnectionTestResult,
    TeamStatus,
  } from '$lib/types/project-state';

  let config = $state<CoordinationConfig | null>(null);
  let loading = $state(true);
  let loadError = $state<unknown>(null);
  let testing = $state(false);
  let test = $state<ConnectionTestResult | null>(null);
  let team = $state<TeamStatus | null>(null);
  let refreshingTeam = $state(false);
  let confirmingSchema = $state(false);

  // Form fields
  let supabaseUrl = $state('');
  let supabaseKey = $state(''); // write-only, never displayed
  let telegramToken = $state('');
  let username = $state('');
  let aliasesRaw = $state('');
  let telegramGroup = $state('');

  const project = $derived($selectedProject);
  const inTauri = isTauriRuntime();

  // The title names the project, so nothing of the previous one may stay on
  // screen (or in a key field that Save would write) after a switch.
  let shownFor: string | null = null;
  function clearShown() {
    config = null;
    test = null;
    team = null;
    confirmingSchema = false;
    supabaseUrl = '';
    supabaseKey = '';
    telegramToken = '';
    username = '';
    aliasesRaw = '';
    telegramGroup = '';
  }
  /** False for an answer that arrives after another project was selected. */
  const stillOn = (id: string) => project?.id === id;

  async function load() {
    if (!project) return;
    const id = project.id;
    loading = true;
    loadError = null;
    try {
      if (!inTauri) return; // browser preview: nothing to read
      const result = await invoke<CoordinationConfig>('coordination_get_config', { projectId: id });
      if (!stillOn(id)) return;
      config = result;
      if (result) {
        supabaseUrl = result.supabase_url ?? '';
        username = result.username ?? '';
        aliasesRaw = (result.user_aliases ?? []).join(', ');
        telegramGroup = result.telegram_group_id ?? '';
      }
    } catch (e) {
      loadError = e;
    } finally {
      if (stillOn(id)) loading = false;
    }
  }

  async function save() {
    if (!project) return;
    try {
      await invoke('coordination_set_config', {
        projectId: project.id,
        update: {
          supabase_url: supabaseUrl || null,
          supabase_key: supabaseKey || null,
          telegram_bot_token: telegramToken || null,
          username: username || null,
          user_aliases: aliasesRaw.split(',').map((s) => s.trim()).filter(Boolean),
          telegram_group_id: telegramGroup || null,
        },
      });
      supabaseKey = '';
      telegramToken = '';
      toast.success('Saved');
      await load();
    } catch (e) {
      toast.error(e);
    }
  }

  async function runTest() {
    if (!project) return;
    const id = project.id;
    testing = true;
    test = null;
    try {
      const result = await invoke<ConnectionTestResult>('coordination_test_connection', { projectId: id });
      if (stillOn(id)) test = result;
    } catch (e) {
      toast.error(e);
    } finally {
      testing = false;
    }
  }

  async function applySchema() {
    if (!project) return;
    confirmingSchema = false;
    try {
      await invoke('coordination_apply_schema', { projectId: project.id });
      toast.success('Schema applied');
      await runTest();
    } catch (e) {
      toast.error(e);
    }
  }

  async function refreshTeam() {
    if (!project) return;
    const id = project.id;
    refreshingTeam = true;
    try {
      const result = await invoke<TeamStatus>('coordination_team_status', { projectId: id });
      if (stillOn(id)) team = result;
    } catch (e) {
      toast.error(e);
    } finally {
      refreshingTeam = false;
    }
  }

  const stats = $derived(coordinationStats(team, test));
  const ready = $derived(inTauri && !!project && !loading && loadError === null);
  // Save writes every field, so it waits for the stored ones: after a failed
  // read the empty form would erase them.
  const canSave = $derived(ready && config !== null);

  onMount(load);
  $effect(() => {
    const id = project?.id ?? null;
    if (id !== shownFor) {
      shownFor = id;
      clearShown();
    }
    if (project) void load();
  });
</script>

<svelte:head>
  <title>Coordination — VCT Launcher</title>
</svelte:head>

<div class="dash">
  <header class="dash-head">
    <div>
      <ScopeTitle page="Coordination" subject={project?.name} />
      <p class="sub">Your team channel: who is on the team and online, the Supabase backend it runs on, and an optional Telegram bridge.</p>
    </div>
    <div class="head-actions">
      <button class="btn-3d btn-3d-primary btn-3d-sm" onclick={save} disabled={!canSave}>Save</button>
      <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={runTest} disabled={!ready || testing}>
        {testing ? 'Testing…' : 'Test connection'}
      </button>
      <button class="btn-3d btn-3d-ghost btn-3d-sm warn-btn" onclick={() => (confirmingSchema = true)} disabled={!ready}>
        Apply schema
      </button>
    </div>
  </header>

  {#if !inTauri}
    <p class="placeholder">
      Coordination requires the desktop app. Run <code>npm run tauri:dev</code>
      from <code>launcher/</code> to configure Supabase and Telegram.
    </p>
  {:else if !project}
    <NoProjectBanner section="Coordination" />
  {:else if loading}
    <p class="loading">Loading…</p>
  {:else if loadError !== null}
    <!-- The form stays disabled: saving it now would overwrite settings
         nobody could read. -->
    <LoadError what="the coordination settings" message={loadError} onRetry={() => void load()} />
  {/if}

  <StatRow {stats} />

  {#if test}
    <div class="test" class:ok={test.reachable && test.auth_ok && test.schema_applied}>
      <strong>{test.reachable ? 'Reachable' : 'Unreachable'}</strong>
      {#if test.latency_ms !== null}<span>· {test.latency_ms}ms</span>{/if}
      <span>· auth {test.auth_ok ? 'OK' : 'failed'}</span>
      <span>· schema {test.schema_applied ? 'applied' : 'missing'}</span>
      {#if test.error}<p class="test-err">{test.error}</p>{/if}
    </div>
  {/if}

  <BoardColumns columns={3}>
    <BoardColumn
      title="Team status"
      count={team ? team.members.length : null}
      empty={team
        ? (team.members.length === 0 ? { icon: '☺', title: 'No team members yet.', hint: 'Members appear once they connect with the same Supabase backend.' } : null)
        : { icon: '☺', title: 'Team status not loaded.', hint: 'Save your Supabase details, then press Refresh to see who is on the team and online.' }}
    >
      {#snippet actions()}
        <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={refreshTeam} disabled={!ready || refreshingTeam}>
          {refreshingTeam ? 'Loading…' : 'Refresh'}
        </button>
      {/snippet}
      {#if team}
        <ul class="members">
          {#each team.members as m}
            {@const online = team.presence.some((p) => p.username === m.username && p.status === 'online')}
            <li class:online>
              <span class="dot" aria-hidden="true"></span>
              <div>
                <strong>{m.display_name || m.username}</strong>
                <small>@{m.username} · {m.role}</small>
              </div>
              <span class="pill" class:ok={online}>{online ? 'online' : 'offline'}</span>
            </li>
          {/each}
        </ul>
      {/if}
    </BoardColumn>

    <BoardColumn title="Identity and Supabase">
      <div class="form">
        <label><span>Supabase URL</span>
          <input bind:value={supabaseUrl} placeholder="https://xyz.supabase.co" disabled={!canSave} />
        </label>
        <label><span>Supabase service key</span>
          <input type="password" bind:value={supabaseKey} disabled={!canSave}
            placeholder={keyPlaceholder(config?.supabase_key_presence, 'paste service key')} />
          <small>{keyHint(config?.supabase_key_presence, 'Required.')}</small>
        </label>
        <label><span>Team username</span>
          <input bind:value={username} placeholder="your-github-handle" disabled={!canSave} />
        </label>
        <label><span>User aliases (comma)</span>
          <input bind:value={aliasesRaw} placeholder="alice, a" disabled={!canSave} />
        </label>
      </div>
    </BoardColumn>

    <BoardColumn title="Telegram (optional)">
      <div class="form">
        <label><span>Bot token</span>
          <input type="password" bind:value={telegramToken} disabled={!canSave}
            placeholder={keyPlaceholder(config?.telegram_bot_token_presence, 'optional')} />
        </label>
        <label><span>Group chat ID</span>
          <input bind:value={telegramGroup} placeholder="-100…" disabled={!canSave} />
        </label>
        <p class="hint">Leave both empty to keep the team channel inside the launcher only. Save applies every field on this page.</p>
      </div>
    </BoardColumn>
  </BoardColumns>

  {#if confirmingSchema}
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <!-- svelte-ignore a11y_click_events_have_key_events -->
    <div class="modal-back" onclick={() => (confirmingSchema = false)}>
      <div class="modal" role="dialog" tabindex="-1" aria-modal="true" aria-labelledby="co-schema-title" onclick={(e) => e.stopPropagation()}>
        <h3 id="co-schema-title">Apply coordination schema?</h3>
        <p>
          Runs <code>setup.py --non-interactive</code> against your Supabase. This is destructive
          if conflicting tables already exist with different shape — make a backup first.
        </p>
        <div class="modal-actions">
          <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={() => (confirmingSchema = false)}>Cancel</button>
          <button class="btn-3d btn-3d-ghost btn-3d-sm warn-btn" onclick={applySchema}>Apply</button>
        </div>
      </div>
    </div>
  {/if}
</div>

<svelte:window onkeydown={(e) => { if (confirmingSchema && e.key === 'Escape') confirmingSchema = false; }} />

<Toast />

<style>
  .dash { padding: 24px 28px 60px; max-width: 1500px; margin: 0 auto; }
  .dash-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; margin-bottom: 16px; flex-wrap: wrap; }
  .sub { margin: 4px 0 0; font-size: 13px; color: var(--color-mid); max-width: 720px; }
  .head-actions { display: flex; gap: 8px; flex-wrap: wrap; }
  .warn-btn { color: #fc6 !important; border-color: rgba(255,170,68,0.45) !important; }
  .placeholder {
    margin: 0 0 14px; padding: 10px 14px;
    background: rgba(255,159,64,0.08); border: 1px solid rgba(255,159,64,0.2);
    border-radius: 10px; color: #ffb066; font-size: 12px;
  }
  .placeholder code { font-family: ui-monospace, monospace; color: #c4b3ff; font-size: 11px; }
  .loading { color: var(--color-mid); font-size: 13px; }
  .test {
    padding: 10px 14px; border-radius: 10px; margin: 0 0 14px;
    background: rgba(255,170,68,0.1); border: 1px solid rgba(255,170,68,0.3);
    color: #fc6; font-size: 12px;
  }
  .test.ok { background: rgba(0,191,166,0.1); border-color: rgba(0,191,166,0.4); color: var(--color-teal); }
  .test span { margin-left: 6px; }
  .test-err { font-size: 11px; color: #fa8; margin: 6px 0 0; }
  .form { display: flex; flex-direction: column; gap: 10px; }
  .form label { display: flex; flex-direction: column; gap: 4px; font-size: 11.5px; color: var(--color-mid); }
  .form input {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.12); color: var(--color-text);
    padding: 7px 9px; border-radius: 8px; font-size: 12.5px;
  }
  .form input:disabled { opacity: 0.55; }
  .form small { font-size: 10.5px; color: var(--color-mid); }
  .hint { font-size: 11.5px; color: var(--color-mid); margin: 4px 0 0; line-height: 1.5; }
  .members { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
  .members li {
    display: grid; grid-template-columns: 10px 1fr auto; align-items: center; gap: 10px;
    padding: 8px 10px; border: 1px solid var(--color-border); border-radius: 10px; font-size: 12.5px;
  }
  .members li.online { border-color: rgba(0,191,166,0.45); }
  .members strong { display: block; }
  .members small { display: block; color: var(--color-mid); font-size: 11px; }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--color-muted); }
  .members li.online .dot { background: var(--color-teal); }
  .pill { font-size: 10.5px; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--color-border); color: var(--color-mid); }
  .pill.ok { color: var(--color-teal); border-color: rgba(0,191,166,0.4); }
  .modal-back { position: fixed; inset: 0; background: rgba(0,0,0,0.6); display: flex; align-items: center; justify-content: center; z-index: 9999; padding: 2rem; overflow: hidden; }
  .modal { background: #1a1a22; border-radius: 10px; padding: 16px; width: 420px; max-width: min(90vw, 600px); max-height: calc(100vh - 4rem); display: flex; flex-direction: column; overflow-y: auto; border: 1px solid rgba(255,255,255,0.08); }
  .modal h3 { font-size: 14px; margin: 0 0 8px; }
  .modal p { font-size: 12px; color: #ccc; line-height: 1.5; }
  .modal code { font-family: ui-monospace, monospace; }
  .modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 12px; }
</style>
