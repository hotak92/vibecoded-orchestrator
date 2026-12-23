<script lang="ts">
  // Admin diagnostic page — license + cache state inspector (approved
  // mockup 2026-12-04): a readable summary row, the module licenses as a
  // table, and the raw store JSON closed at the bottom. Read-only; every
  // value comes from the existing `license` store (loaded by the MenuBar).
  import { license } from '$lib/stores/license';
  import StatRow from '$lib/layout/StatRow.svelte';
  import { diagnosticStats } from '$lib/dashboard-stats';

  const stats = $derived(diagnosticStats($license.cache));
  const raw = $derived(JSON.stringify($license, null, 2));

  let copied = $state(false);
  async function copyRaw() {
    try {
      await navigator.clipboard.writeText(raw);
      copied = true;
      setTimeout(() => (copied = false), 1500);
    } catch {
      copied = false;
    }
  }
</script>

<div class="page">
  <h1>Diagnostics</h1>
  <p class="hint">License + cache state. Read-only inspector for admins.</p>

  <StatRow {stats} />

  <div class="diag-grid">
    <section class="card">
      <h2>Module licenses <span class="count">{$license.moduleLicenses.length}</span></h2>
      {#if $license.moduleLicenses.length === 0}
        <p class="empty">No per-module licenses in the cache.</p>
      {:else}
        <table>
          <thead><tr><th>Module</th><th>Tier</th><th>Activated</th></tr></thead>
          <tbody>
            {#each $license.moduleLicenses as m (m.module_id)}
              <tr>
                <td>
                  <code>{m.module_id}</code>
                  {#if m.display_name && m.display_name !== m.module_id}<small>{m.display_name}</small>{/if}
                </td>
                <td><span class="pill">{m.tier}</span></td>
                <td>{m.activated_at ?? '-'}</td>
              </tr>
            {/each}
          </tbody>
        </table>
      {/if}
    </section>

    <section class="card">
      <h2>Store state</h2>
      <div class="row"><span>Loading</span><code>{String($license.loading)}</code></div>
      <div class="row"><span>Activating</span><code>{String($license.activating)}</code></div>
      <div class="row"><span>Rebinding</span><code>{String($license.rebinding)}</code></div>
      <div class="row"><span>Error</span><code class:err={!!$license.error}>{$license.error ?? 'null'}</code></div>
    </section>
  </div>

  <details class="raw">
    <summary>Raw JSON</summary>
    <button class="btn-3d btn-3d-ghost btn-3d-sm copy" onclick={copyRaw}>{copied ? 'Copied' : 'Copy'}</button>
    <pre class="json">{raw}</pre>
  </details>
</div>

<style>
  .page { padding: 24px 28px 60px; max-width: 1300px; margin: 0 auto; }
  h1 { margin: 0 0 6px; font-size: 22px; font-weight: 800; }
  .hint { color: var(--color-mid); font-size: 13px; margin: 0 0 16px; }
  .diag-grid { display: grid; grid-template-columns: 2fr 1fr; gap: 14px; }
  @media (max-width: 960px) { .diag-grid { grid-template-columns: 1fr; } }
  .card {
    padding: 16px;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    background: rgba(255, 255, 255, 0.03);
    min-width: 0;
  }
  .card h2 { margin: 0 0 10px; font-size: 14px; display: flex; align-items: center; gap: 8px; }
  .count, .pill {
    font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px;
    border: 1px solid var(--color-border); color: var(--color-mid);
  }
  .pill { color: #c9bcff; border-color: rgba(123, 95, 255, 0.45); }
  .empty { color: var(--color-mid); font-size: 13px; margin: 8px 0; }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th {
    text-align: left; color: var(--color-mid); font-weight: 600; font-size: 10.5px;
    text-transform: uppercase; letter-spacing: 0.05em; padding: 6px 8px; border-bottom: 1px solid var(--color-border);
  }
  td { padding: 8px; border-bottom: 1px solid rgba(255, 255, 255, 0.04); vertical-align: top; }
  td small { display: block; color: var(--color-mid); font-size: 11px; }
  code { font-family: ui-monospace, monospace; color: var(--color-teal); font-size: 12px; }
  .row { display: flex; justify-content: space-between; gap: 10px; padding: 7px 0; border-bottom: 1px solid rgba(255, 255, 255, 0.05); font-size: 13px; }
  .row code { color: var(--color-mid); }
  .row code.err { color: #ff8a8a; }
  .raw {
    margin-top: 14px;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    padding: 0 14px;
    background: rgba(255, 255, 255, 0.02);
    position: relative;
  }
  .raw summary { cursor: pointer; padding: 10px 0; font-size: 13px; font-weight: 600; }
  .copy { position: absolute; top: 6px; right: 10px; }
  .json {
    font-family: ui-monospace, monospace;
    font-size: 11px;
    background: rgba(0, 0, 0, 0.3);
    padding: 12px;
    border-radius: 6px;
    color: #c4b3ff;
    overflow: auto;
    max-height: 60vh;
    white-space: pre-wrap;
    word-break: break-all;
    margin: 0 0 14px;
  }
</style>
