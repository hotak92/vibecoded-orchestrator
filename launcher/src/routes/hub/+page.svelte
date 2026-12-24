<script lang="ts">
  // Hub page in the "Hub: three columns" style of the approved mockup
  // (2026-12-04): headline numbers, then Apps / Messages / Data catalog side
  // by side at the same height. Empty columns say what to do.
  import { onMount } from 'svelte';
  import { invoke, isTauriRuntime } from '$lib/tauri';
  import LoadError from '$lib/components/LoadError.svelte';
  import { selectedProject } from '$lib/stores/projects';
  import { toast } from '$lib/stores/toast';
  import Toast from '$lib/components/Toast.svelte';
  import NoProjectBanner from '$lib/components/NoProjectBanner.svelte';
  import Dropdown from '$lib/components/Dropdown.svelte';
  import StatRow from '$lib/layout/StatRow.svelte';
  import BoardColumns from '$lib/layout/BoardColumns.svelte';
  import BoardColumn from '$lib/layout/BoardColumn.svelte';
  import { hubStats } from '$lib/dashboard-stats';

  const project = $derived($selectedProject);
  let info = $state<{ port: number; reachable: boolean } | null>(null);
  let apps = $state<any[]>([]);
  let catalog = $state<any[]>([]);
  let recipient = $state('');
  let messages = $state<any[]>([]);
  let loaded = $state(false);
  let loading = $state(false);
  let loadError = $state<unknown>(null);

  const inTauri = isTauriRuntime();

  async function load() {
    if (!inTauri) return; // Browser mode: render placeholder, no toast spam.
    loading = true;
    loadError = null;
    try {
      info = await invoke<{ port: number; reachable: boolean }>('hub_info');
      const [a, c] = await Promise.all([
        invoke<any>('hub_list_apps'),
        invoke<any>('hub_data_catalog'),
      ]);
      apps = Array.isArray(a) ? a : (a?.apps ?? []);
      catalog = Array.isArray(c) ? c : (c?.entries ?? []);
      loaded = true;
    } catch (e) {
      loadError = e;
    }
    loading = false;
  }

  async function pollMessages() {
    if (!recipient.trim()) {
      toast.error('Pick a recipient first');
      return;
    }
    // Strict invoke here — user-initiated action, surface real errors.
    try {
      const result = await invoke<any>('hub_poll_messages', { recipient: recipient.trim() });
      messages = Array.isArray(result) ? result : (result.messages ?? []);
    } catch (e) { toast.error(e); }
  }

  const stats = $derived(hubStats(info, apps.length, messages.length, catalog.length, loaded));

  onMount(load);
</script>

<svelte:head>
  <title>Hub — VCT Launcher</title>
</svelte:head>

<div class="dash">
  <header class="dash-head">
    <div>
      <h1>Hub <span class="soon" title="The pieces below are early plumbing; the full hub experience lands in a future release.">Coming soon</span></h1>
      <p class="sub">The coordinator your VibeCoded Tools apps talk through: register apps, send cross-app messages, share data catalogs.</p>
    </div>
    <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={load} disabled={!inTauri || loading}>
      {loading ? 'Loading…' : 'Refresh'}
    </button>
  </header>

  {#if !inTauri}
    <p class="placeholder">
      The Orchestrator Hub requires the desktop app. Run
      <code>npm run tauri:dev</code> from <code>launcher/</code> to interact
      with apps, messages, and the data catalog.
    </p>
  {:else if !project}
    <NoProjectBanner section="the Orchestrator Hub" />
  {/if}
  {#if loadError !== null}
    <LoadError what="the hub's data" message={loadError} busy={loading} onRetry={() => void load()} />
  {/if}

  <StatRow {stats} />

  <BoardColumns columns={3}>
    <BoardColumn
      title="Apps"
      count={apps.length}
      empty={apps.length === 0
        ? { icon: '⬡', title: 'No apps yet.', hint: 'Apps appear here when you install one from the Store.' }
        : null}
    >
      <ul class="items">
        {#each apps as a}
          <li>
            <div class="row1">
              <code>{a.app_id ?? a.name ?? '?'}</code>
              {#if a.status}<span class="pill" class:ok={a.status === 'online' || a.status === 'running'}>{a.status}</span>{/if}
            </div>
            <small>{a.app_type ?? '-'} · last seen {a.last_heartbeat_at ?? a.last_seen ?? '-'}</small>
          </li>
        {/each}
      </ul>
    </BoardColumn>

    <BoardColumn
      title="Messages"
      empty={messages.length === 0
        ? { icon: '✉', title: 'No messages.', hint: 'Apps send messages to each other through the hub. Pick a recipient and press Poll.' }
        : null}
    >
      {#snippet actions()}
        <div class="dd">
          <Dropdown
            options={[
              { value: '', label: 'Pick recipient' },
              ...apps.map((a) => ({
                value: String(a.app_id ?? a.name),
                label: String(a.app_id ?? a.name),
              })),
            ]}
            bind:value={recipient}
          />
        </div>
        <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={pollMessages}>Poll</button>
      {/snippet}
      <ul class="items">
        {#each messages as m}
          <li>
            <div class="row1">
              <code>{m.sender ?? '?'}</code>
              <span class="pill">{m.message_type ?? '-'}</span>
            </div>
            <small>{m.created_at ?? '-'}</small>
            <code class="body">{JSON.stringify(m.body ?? m.payload ?? {}).slice(0, 120)}</code>
          </li>
        {/each}
      </ul>
    </BoardColumn>

    <BoardColumn
      title="Data catalog"
      count={catalog.length}
      empty={catalog.length === 0
        ? { icon: '▤', title: 'No data sources.', hint: 'Apps register what data they share here.' }
        : null}
    >
      <ul class="items">
        {#each catalog as c}
          <li>
            <strong>{c.source_id ?? c.name ?? '?'}</strong>
            {#if c.description}<small>{c.description}</small>{/if}
          </li>
        {/each}
      </ul>
    </BoardColumn>
  </BoardColumns>
</div>

<Toast />

<style>
  .dash { padding: 24px 28px 60px; max-width: 1500px; margin: 0 auto; }
  .dash-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; margin-bottom: 16px; }
  h1 { font-size: 22px; font-weight: 800; margin: 0 0 4px; display: flex; align-items: center; gap: 10px; }
  .sub { margin: 0; font-size: 13px; color: var(--color-mid); }
  .soon {
    font-size: 10px; font-weight: 700; letter-spacing: 0.06em; text-transform: uppercase;
    padding: 2px 8px; border-radius: 999px;
    background: rgba(241, 196, 15, 0.16); color: #f1c40f; border: 1px solid rgba(241, 196, 15, 0.35);
  }
  .placeholder {
    margin: 0 0 14px; padding: 10px 14px;
    background: rgba(255,159,64,0.08); border: 1px solid rgba(255,159,64,0.2);
    border-radius: 10px; color: #ffb066; font-size: 12px;
  }
  .placeholder code { font-family: ui-monospace, monospace; color: #c4b3ff; font-size: 11px; }
  .dd { min-width: 150px; }
  .items { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
  .items li {
    padding: 9px 10px; border: 1px solid var(--color-border); border-radius: 10px;
    background: rgba(255,255,255,0.02); font-size: 12.5px; display: flex; flex-direction: column; gap: 3px; min-width: 0;
  }
  .row1 { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .items code { font-family: ui-monospace, monospace; color: var(--color-teal); }
  .items small { color: var(--color-mid); font-size: 11.5px; }
  .items .body { color: var(--color-mid); font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .pill {
    font-size: 10.5px; padding: 2px 8px; border-radius: 999px;
    border: 1px solid var(--color-border); color: var(--color-mid);
  }
  .pill.ok { color: var(--color-teal); border-color: rgba(0,191,166,0.4); }
</style>
