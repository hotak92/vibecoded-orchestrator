<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Overview section of the Services page: the runtime, every service with
  // its status at a glance (a row opens that service's section), the model
  // gateway's status, and the Start / Stop / Restart All + Detect actions.
  import { modeBadge, serviceLabel, type ServicesRuntimeSnapshot } from '$lib/api/service_endpoints';
  import type { StatusLine } from '$lib/api/model_gateway';
  import { GATEWAY_SECTIONS, overviewSummary, serviceSectionId, serviceStatusWord } from './service-sections';

  interface Props {
    snapshot: ServicesRuntimeSnapshot | null;
    gatewayLine: StatusLine;
    loading: boolean;
    startAll: () => void;
    stopAll: () => void;
    restartAll: () => void;
    detect: () => void;
    /** Open another section of the page. */
    open: (sectionId: string) => void;
  }

  let { snapshot, gatewayLine, loading, startAll, stopAll, restartAll, detect, open }: Props = $props();
</script>

<section data-testid="services-overview">
  <h2 class="sec-title">Overview</h2>
  <p class="sec-sub">
    {#if snapshot?.runtime}Runtime: <strong>{snapshot.runtime}</strong> ·{/if}
    {overviewSummary(snapshot)}
  </p>

  <!-- v0.2.106: Stop is the supported maintenance path. A stop from this
       page drops the shared pause marker, so BOTH automatic restarters
       (this launcher's services watcher and the hub's watchdog) leave the
       service down until you press Start. A stop done outside VCO
       (`docker stop` / `podman stop` in a terminal) cannot be told apart
       from a crash and WILL be auto-restarted. -->
  <div class="banner info stop-note">
    <strong>Stop pauses automatic restarts.</strong> A stop done from a terminal looks like a crash
    and is restarted.
    <details>
      <summary>Why?</summary>
      <p>
        A service stopped here stays down (for backup, maintenance, …) until you press Start —
        neither the launcher watcher nor the hub watchdog will bring it back. A stop from a
        terminal (<code>podman stop</code>) looks like a crash and is restarted automatically;
        use the buttons on this page instead. The auto-restart behaviour itself has a switch in
        Preferences → Services.
      </p>
    </details>
  </div>

  <div class="glance">
    {#each snapshot?.services ?? [] as svc (svc.name)}
      {@const badge = modeBadge(svc)}
      <button
        type="button"
        class="glance-row"
        onclick={() => open(serviceSectionId(svc.name))}
        title="Open {serviceLabel(svc.name)}"
      >
        <span class="glance-name">{serviceLabel(svc.name)}</span>
        <span class="mode-badge {badge.tone}" title={badge.title}>{badge.label}</span>
        <span class="status {svc.zombie ? 'warn' : svc.running ? 'up' : 'down'}">{serviceStatusWord(svc)}</span>
      </button>
    {/each}
    <button
      type="button"
      class="glance-row"
      onclick={() => open(GATEWAY_SECTIONS.status)}
      title="Open the model gateway"
    >
      <span class="glance-name">Model gateway</span>
      <span class="glance-note">Other vendors' models inside Claude Code</span>
      <span class="status {gatewayLine.tone}">{gatewayLine.label}</span>
    </button>
  </div>

  <div class="bulk-actions">
    <button class="primary" onclick={startAll} disabled={loading || !snapshot?.runtime}>Start All</button>
    <button onclick={stopAll} disabled={loading || !snapshot?.runtime}>Stop All</button>
    <button onclick={restartAll} disabled={loading || !snapshot?.runtime}>Restart All</button>
    <button onclick={detect} disabled={loading}>Detect services</button>
  </div>
</section>

<style>
  .stop-note details {
    margin-top: 0.35rem;
  }
  .stop-note summary {
    cursor: pointer;
    color: var(--color-teal);
    width: fit-content;
  }
  .stop-note details p {
    margin: 0.4rem 0 0;
    color: var(--color-mid);
  }
  .glance {
    display: flex;
    flex-direction: column;
    margin: 0.6rem 0;
    border: 1px solid var(--color-border);
    border-radius: 10px;
    overflow: hidden;
  }
  .glance-row {
    display: grid;
    grid-template-columns: minmax(9rem, 1fr) auto auto;
    align-items: center;
    gap: 0.8rem;
    padding: 0.7rem 0.9rem;
    border: none;
    border-bottom: 1px solid var(--color-border);
    border-radius: 0;
    background: none;
    text-align: left;
  }
  .glance-row:last-child {
    border-bottom: none;
  }
  .glance-row:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: -2px;
  }
  .glance-name {
    font-weight: 600;
  }
  .glance-note {
    color: var(--color-mid);
    font-size: 0.8rem;
  }
</style>
