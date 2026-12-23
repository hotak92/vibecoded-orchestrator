<script lang="ts">
  // Telemetry & Privacy in the Hub style of the approved mockup
  // (2026-12-04): headline numbers, then Consent / Queue / Recent events
  // side by side. Same data and actions as before: five consent flags (the
  // first locked), the queue with Clear queue, the last 50 events.
  import { onMount } from 'svelte';
  import { invoke, safeInvoke, isTauriRuntime } from '$lib/tauri';
  import LoadError from '$lib/components/LoadError.svelte';
  import { selectedProject } from '$lib/stores/projects';
  import { toast } from '$lib/stores/toast';
  import Toast from '$lib/components/Toast.svelte';
  import NoProjectBanner from '$lib/components/NoProjectBanner.svelte';
  import StatRow from '$lib/layout/StatRow.svelte';
  import BoardColumns from '$lib/layout/BoardColumns.svelte';
  import BoardColumn from '$lib/layout/BoardColumn.svelte';
  import Switch from '$lib/layout/Switch.svelte';
  import { telemetryStats } from '$lib/dashboard-stats';
  import {
    masterChangedMessage,
    RL_UPLOAD_CONTENTS,
    setTelemetryMaster,
    turnedOffByEnvironment,
  } from '$lib/telemetry-master';
  import type { TelemetryStatus, TelemetryEventView, ConsentFlags } from '$lib/types/project-state';

  const project = $derived($selectedProject);

  let status = $state<TelemetryStatus | null>(null);
  let events = $state<TelemetryEventView[]>([]);
  let loading = $state(true);
  let loadError = $state<unknown>(null);

  const inTauri = isTauriRuntime();

  type OptInFlag = 'rl_data' | 'routing_data' | 'instinct_data' | 'hardware';
  const OPT_IN: { key: OptInFlag; name: string; hint: string }[] = [
    { key: 'rl_data', name: 'RL training data', hint: RL_UPLOAD_CONTENTS },
    { key: 'routing_data', name: 'Routing logs', hint: 'Per-request model selection + latency.' },
    { key: 'instinct_data', name: 'Instinct pipeline', hint: 'Tool-usage patterns for the instinct learner.' },
    { key: 'hardware', name: 'Hardware fingerprint', hint: 'OS / CPU / RAM / GPU class — for compatibility stats.' },
  ];

  async function loadStatus() {
    loading = true;
    loadError = null;
    try {
      if (inTauri) status = await invoke<TelemetryStatus>('telemetry_status');
    } catch (e) {
      loadError = e;
    } finally {
      loading = false;
    }
  }

  async function loadEvents() {
    try {
      const result = await safeInvoke<TelemetryEventView[]>('telemetry_recent_events', { limit: 50 });
      events = result ?? [];
    } catch (e) {
      toast.error(e);
    }
  }

  async function setConsent(flag: keyof ConsentFlags, value: boolean) {
    if (!status) return;
    const next: ConsentFlags = { ...status.consent, [flag]: value };
    try {
      const updated = await invoke<ConsentFlags>('telemetry_set_consent', { flags: next });
      status = { ...status, consent: updated };
      toast.success('Saved');
    } catch (e) {
      toast.error(e);
    }
  }

  // v0.2.111: the master switch (VCT_TELEMETRY in the orchestrator's .env,
  // what the upload hook reads), through its one writer.
  let masterSaving = $state(false);
  async function setMaster(on: boolean) {
    if (!status) return;
    masterSaving = true;
    try {
      const next = await setTelemetryMaster(on);
      status = { ...status, master: next, master_error: null };
      toast.success(masterChangedMessage(next));
    } catch (e) {
      toast.error(e);
    } finally {
      masterSaving = false;
    }
  }

  async function clearQueue() {
    if (!confirm('Clear queued telemetry events? They will be deleted before being sent.')) return;
    try {
      await invoke('telemetry_clear_queue');
      toast.success('Queue cleared');
      await Promise.all([loadStatus(), loadEvents()]);
    } catch (e) {
      toast.error(e);
    }
  }

  const stats = $derived(telemetryStats(status, events));

  onMount(async () => {
    await Promise.all([loadStatus(), loadEvents()]);
  });
</script>

<svelte:head>
  <title>Telemetry — VCT Launcher</title>
</svelte:head>

<div class="dash">
  <header class="dash-head">
    <h1>Telemetry &amp; Privacy</h1>
    <p class="sub">What this launcher may send, and what is waiting to be sent.</p>
  </header>

  {#if !inTauri}
    <p class="placeholder">
      Telemetry settings require the desktop app. Run
      <code>npm run tauri:dev</code> from <code>launcher/</code> to view
      consent flags and queued events.
    </p>
  {:else if !project}
    <NoProjectBanner section="Telemetry consent" />
  {:else if loading && !status}
    <p class="loading">Loading…</p>
  {:else if loadError !== null}
    <LoadError what="the telemetry settings" message={loadError} busy={loading} onRetry={() => void loadStatus()} />
  {/if}

  {#if status?.master && !status.master.on}
    <div class="warn with-action" data-testid="telemetry-off-banner">
      <span>
        Telemetry is off — nothing is uploaded. Turning it on uploads only the data
        allowed under Consent.
      </span>
      <button class="btn-3d btn-3d-sm" onclick={() => setMaster(true)} disabled={masterSaving}>
        Turn telemetry on
      </button>
    </div>
  {:else if status && !status.master && status.master_error}
    <div class="warn">Telemetry state unknown: {status.master_error}</div>
  {:else if status && turnedOffByEnvironment(status.master, status.environment_off)}
    <div class="warn" data-testid="telemetry-environment-off-banner">
      {turnedOffByEnvironment(status.master, status.environment_off)}
    </div>
  {/if}

  <StatRow {stats} />

  <BoardColumns columns={3}>
    <BoardColumn
      title="Consent"
      empty={status ? null : { icon: '◔', title: 'Consent not loaded.', hint: 'Open this page in the desktop app with a project selected.' }}
    >
      <p class="hint">
        The <em>always-on</em> channel is locked: it carries license validation pings + opaque error
        rates and cannot be disabled. Everything else below is opt-in.
      </p>
      {#if status}
        <div class="row" title="The master switch: the VCT_TELEMETRY line of the orchestrator's .env, read by the upload hook after each Claude reply. Off: nothing is uploaded. Turning it off leaves events already queued on this computer, unsent.">
          <div><strong>Telemetry (master switch)</strong><small>Off: nothing is uploaded. On: the data allowed below is uploaded.</small></div>
          <Switch
            checked={status.master?.on ?? false}
            disabled={!status.master || masterSaving}
            label="Telemetry (master switch)"
            onChange={(v) => setMaster(v)}
          />
        </div>
        <div class="row" title="Always-on: license + error rates. Cannot be disabled.">
          <div><strong>Always-on (locked)</strong><small>License + error rates.</small></div>
          <Switch checked={status.consent.always_on} disabled label="Always-on (locked)" />
        </div>
        {#each OPT_IN as f (f.key)}
          <div class="row">
            <div><strong>{f.name}</strong><small>{f.hint}</small></div>
            <Switch checked={status.consent[f.key]} label={f.name} onChange={(v) => setConsent(f.key, v)} />
          </div>
        {/each}
        {#if status.consent.granted_at}
          <p class="meta">Last updated {status.consent.granted_at}</p>
        {/if}
      {/if}
    </BoardColumn>

    <BoardColumn
      title="Queue"
      empty={status ? null : { icon: '⇪', title: 'Queue not loaded.' }}
    >
      {#snippet actions()}
        <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={loadStatus} disabled={!inTauri}>Refresh</button>
        <button class="btn-3d btn-3d-ghost btn-3d-sm danger" onclick={clearQueue} disabled={!status || status.queue_size === 0}>
          Clear queue
        </button>
      {/snippet}
      {#if status}
        <div class="big">
          <b>{status.queue_size}</b>
          <span>event{status.queue_size === 1 ? '' : 's'} waiting to be sent</span>
        </div>
        <div class="row">
          <div>Last upload</div>
          <span>{status.last_upload_at ? new Date(status.last_upload_at * 1000).toLocaleString() : '-'}</span>
        </div>
        <div class="row">
          <div>Last upload error</div>
          {#if status.last_upload_error}
            <span class="err">{status.last_upload_error}</span>
          {:else}
            <span class="pill ok">none</span>
          {/if}
        </div>
      {/if}
    </BoardColumn>

    <BoardColumn
      title="Recent events"
      count={events.length}
      empty={events.length === 0 ? { icon: '☰', title: 'No events captured.', hint: 'Events appear here as the launcher records them, before and after they are sent.' } : null}
    >
      <table class="t">
        <thead><tr><th>Type</th><th>Created</th><th>Sent</th></tr></thead>
        <tbody>
          {#each events as e (e.id)}
            <tr>
              <td>
                <code>{e.event_type}</code>
                {#if e.payload_summary}<small class="payload" title={e.payload_summary}>{e.payload_summary}</small>{/if}
              </td>
              <td class="nowrap">{new Date(e.created_at * 1000).toLocaleString()}</td>
              <td>
                {#if e.uploaded_at}<span class="pill ok">sent</span>
                {:else}<span class="pill warn">queued</span>{/if}
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    </BoardColumn>
  </BoardColumns>
</div>

<Toast />

<style>
  .dash { padding: 24px 28px 60px; max-width: 1500px; margin: 0 auto; }
  .dash-head { margin-bottom: 16px; }
  h1 { font-size: 22px; font-weight: 800; margin: 0 0 4px; }
  .sub { margin: 0; font-size: 13px; color: var(--color-mid); }
  .placeholder {
    margin: 0 0 14px; padding: 10px 14px;
    background: rgba(255,159,64,0.08); border: 1px solid rgba(255,159,64,0.2);
    border-radius: 10px; color: #ffb066; font-size: 12px;
  }
  .placeholder code { font-family: ui-monospace, monospace; color: #c4b3ff; font-size: 11px; }
  .loading { color: var(--color-mid); font-size: 13px; }
  .warn {
    margin: 0 0 14px; padding: 10px 14px;
    background: rgba(255,170,68,0.1); border: 1px solid rgba(255,170,68,0.3);
    border-radius: 10px; color: #fc6; font-size: 12px;
  }
  .warn.with-action { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
  .hint { font-size: 12px; color: var(--color-mid); margin: 0 0 8px; line-height: 1.5; }
  .row {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 9px 0; border-bottom: 1px solid rgba(255,255,255,0.05); font-size: 13px;
  }
  .row strong { display: block; font-weight: 600; color: var(--color-text); }
  .row small { display: block; color: var(--color-mid); font-size: 11.5px; margin-top: 2px; }
  .row > span { color: var(--color-mid); font-size: 12px; text-align: right; }
  .row .err { color: #ff8a8a; }
  .meta { font-size: 11.5px; color: var(--color-mid); margin: 10px 0 0; }
  .big { text-align: center; margin: 22px 0 14px; }
  .big b { display: block; font-size: 46px; font-weight: 800; line-height: 1.1; }
  .big span { font-size: 12.5px; color: var(--color-mid); }
  .danger { color: #fc6 !important; border-color: rgba(255,170,68,0.4) !important; }
  .t { width: 100%; border-collapse: collapse; font-size: 12px; }
  .t th {
    text-align: left; color: var(--color-mid); font-weight: 600; font-size: 10.5px;
    text-transform: uppercase; letter-spacing: 0.05em; padding: 6px 8px; border-bottom: 1px solid var(--color-border);
  }
  .t td { padding: 7px 8px; border-bottom: 1px solid rgba(255,255,255,0.04); vertical-align: top; }
  .t code { font-family: ui-monospace, monospace; color: var(--color-teal); font-size: 11.5px; }
  .payload {
    display: block; color: var(--color-mid); font-size: 10.5px; max-width: 220px;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .nowrap { white-space: nowrap; color: var(--color-mid); }
  .pill { font-size: 10.5px; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--color-border); color: var(--color-mid); }
  .pill.ok { color: var(--color-teal); border-color: rgba(0,191,166,0.4); }
  .pill.warn { color: #ffc857; border-color: rgba(255,200,87,0.4); }
</style>
