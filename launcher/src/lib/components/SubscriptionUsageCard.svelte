<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<!--
  v0.2.97 — subscription usage on the home page: bars + reset countdowns per
  vendor, from the model gateway's cache (`GET /usage/windows`, via
  `model_gateway_usage_windows`). Every presentation decision lives in
  `$lib/subscription-usage.ts` (vitest-covered); this file is markup, a poll
  and a clock. Renders nothing on a machine where the gateway is not running.

  Mounted on Home (back since 2026-12-14, owner) AND in Preferences →
  Subscription usage. v0.2.111: a provider with several keys gets one block
  of bars per KEY (`usageGroups`); one block per provider otherwise. `load`
  is injectable so the component test drives the real card.
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import { isWindowActive, onWindowActivityChange, pollWhileActive } from '$lib/window-activity';
  import {
    agentAnswer,
    agentIdentity,
    barTone,
    barWidth,
    cardVisible,
    describeCountdown,
    estimateNote,
    fetchUsage,
    INITIAL_CARD_STATE,
    keyGroupLabel,
    nextPollMs,
    percentText,
    restartOffered,
    settle,
    unknownLabel,
    usageGroups,
    vendorStatus,
    visibleAgents,
    visibleVendors,
    type UsageBridgeResult,
    type UsageCardState,
  } from '$lib/subscription-usage';

  let { load = fetchUsage }: { load?: () => Promise<UsageBridgeResult | null> } = $props();
  // v0.2.101 (P299-A2): the "Restart gateway…" affordance for an outdated
  // gateway. offer() re-asks the backend ignoring any stored dismissal and
  // opens the (layout-mounted) GatewayRestartModal only when the gateway is
  // proven stale; the modal's Continue stays the ONLY restart path. A click
  // whose fresh verdict is NOT stale (e.g. the gateway restarted between
  // polls) shows the backend's summary instead of doing nothing — review
  // nit 2; `offerNote` is the one home of that rule, shared with Services.
  import { gatewayFreshness } from '$lib/stores/gateway-freshness';
  import { offerNote } from '$lib/gateway-freshness';

  let card = $state<UsageCardState>(INITIAL_CARD_STATE);
  let result = $derived(card.result);
  let now = $state(Date.now());
  let freshnessNote = $state<string | null>(null);

  async function offerGatewayRestart() {
    freshnessNote = null;
    freshnessNote = offerNote(await gatewayFreshness.offer());
  }

  onMount(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    // v0.2.106: a poll due while the window is minimised or hidden waits
    // for it to be shown again, then runs at once.
    let deferred = false;
    const poll = async () => {
      if (!isWindowActive()) {
        deferred = true;
        return;
      }
      const next = await load();
      if (stopped) return;
      card = settle(card, next);
      now = Date.now();
      timer = setTimeout(poll, nextPollMs(next));
    };
    void poll();
    const unsubActivity = onWindowActivityChange((active) => {
      if (active && deferred && !stopped) {
        deferred = false;
        void poll();
      }
    });
    // Countdowns move between polls.
    const stopClock = pollWhileActive(() => (now = Date.now()), 30_000);
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
      stopClock();
      unsubActivity();
    };
  });
</script>

{#if result && cardVisible(result)}
  <section class="usage-card glass-card" aria-label="Subscription usage">
    <div class="usage-head">
      <h2 class="usage-title">Subscription usage</h2>
      <span class="usage-tag">via model gateway</span>
    </div>

    {#if !result.ok}
      <p class="usage-problem" role="alert">{result.message}</p>
      {#if restartOffered(result)}
        <button
          class="btn-3d btn-3d-primary btn-3d-sm usage-restart"
          onclick={() => void offerGatewayRestart()}
        >
          Restart gateway…
        </button>
        {#if freshnessNote}
          <p class="usage-muted usage-note">{freshnessNote}</p>
        {/if}
      {/if}
    {:else}
      {#if card.warning}
        <p class="usage-warning">{card.warning}</p>
      {/if}
      {@const vendors = visibleVendors(result.snapshot)}
      {#if vendors.length === 0}
        <p class="usage-muted">No subscription is configured on the gateway.</p>
      {/if}
      <div class="usage-vendors">
        {#each vendors as vendor (vendor.id)}
          <div class="usage-vendor">
            <div class="usage-vendor-head">
              <span class="usage-vendor-name">{vendor.name}</span>
              {#if vendor.plan}<span class="usage-plan">{vendor.plan}</span>{/if}
              {#if vendorStatus(vendor)}
                <span class="usage-muted usage-status">{vendorStatus(vendor)}</span>
              {/if}
            </div>
            {#each usageGroups(vendor) as g (g.key ?? '')}
              <div class="usage-key-block" data-usage-key={g.key ?? undefined}>
                {#if g.key !== null}
                  <div class="usage-key" class:usage-key-active={g.inUse}>{keyGroupLabel(g, now)}</div>
                {/if}
                {#each g.windows as w (w.id)}
                  <div class="usage-row">
                    <span class="usage-label">{w.label}</span>
                    {#if w.percent !== null}
                      <div class="usage-track" role="progressbar"
                           aria-label="{vendor.label}{g.key ? ` ${g.key}` : ''} {w.label}"
                           aria-valuemin="0" aria-valuemax="100" aria-valuenow={Math.round(w.percent)}>
                        <div class="usage-fill tone-{barTone(w.percent)}" style:width={barWidth(w.percent)}></div>
                      </div>
                      <span class="usage-pct" title={estimateNote(w) ?? undefined}>{percentText({ ...w, percent: w.percent })}</span>
                      <span class="usage-reset">{describeCountdown(w.resets_at, now)}</span>
                      {#if estimateNote(w)}
                        <span class="usage-estimate">{estimateNote(w)}</span>
                      {/if}
                    {:else}
                      <span class="usage-unknown">{unknownLabel(w.unknown_reason)}</span>
                    {/if}
                  </div>
                {/each}
              </div>
            {/each}
          </div>
        {/each}
      </div>
      <!-- v0.2.102 (G3): which model actually answered each (session, agent)
           identity — the attribution the harness's agents GUI cannot show
           (its row displays the session model for every lane,
           anthropics/claude-code#93324). -->
      {@const agents = visibleAgents(result.snapshot)}
      {#if agents.length > 0}
        <div class="usage-agents">
          <h3 class="usage-agents-title">Who answered</h3>
          {#each agents as a (`${a.session ?? ''}|${a.agent ?? ''}`)}
            <div class="usage-agent-row">
              <span class="usage-agent-name">{agentIdentity(a)}</span>
              <span class="usage-agent-model">{agentAnswer(a)}</span>
            </div>
          {/each}
        </div>
      {/if}
    {/if}
  </section>
{/if}

<style>
  .usage-card {
    padding: 18px 20px;
    margin-bottom: 20px;
    border-radius: 20px;
  }
  .usage-head {
    display: flex;
    align-items: baseline;
    gap: 12px;
    margin-bottom: 12px;
  }
  .usage-title {
    font-size: 15px;
    font-weight: 700;
    color: var(--color-text, #f1f5f9);
    margin: 0;
  }
  .usage-tag {
    font-size: 11px;
    letter-spacing: 1.5px;
    text-transform: uppercase;
    color: var(--color-teal, #00bfa6);
  }
  .usage-vendors {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 16px;
  }
  .usage-vendor-head {
    display: flex;
    align-items: baseline;
    gap: 8px;
    margin-bottom: 6px;
  }
  .usage-vendor-name {
    font-weight: 600;
    color: var(--color-text, #f1f5f9);
  }
  .usage-plan {
    font-size: 11px;
    padding: 1px 8px;
    border-radius: 999px;
    border: 1px solid rgba(123, 95, 255, 0.4);
    color: var(--color-purple, #7b5fff);
  }
  .usage-row {
    display: grid;
    grid-template-columns: 44px 1fr 40px;
    align-items: center;
    column-gap: 10px;
    row-gap: 2px;
    font-size: 12px;
    margin: 4px 0;
  }
  .usage-key-block + .usage-key-block {
    margin-top: 8px;
  }
  .usage-key {
    font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
    font-size: 11px;
    color: var(--color-muted, #475569);
    margin: 2px 0;
  }
  .usage-key-active {
    color: var(--color-teal, #00bfa6);
  }
  .usage-label {
    color: var(--color-mid, #94a3b8);
    font-weight: 600;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .usage-track {
    height: 5px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.06);
    overflow: hidden;
  }
  .usage-fill {
    height: 100%;
    border-radius: 999px;
    transition: width 0.2s ease;
  }
  .tone-teal {
    background: linear-gradient(90deg, rgba(0, 191, 166, 0.8), #00bfa6);
  }
  .tone-purple {
    background: linear-gradient(90deg, rgba(123, 95, 255, 0.8), #7b5fff);
  }
  .tone-pink {
    background: linear-gradient(90deg, rgba(255, 79, 160, 0.8), #ff4fa0);
  }
  .usage-pct {
    font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
    color: var(--color-text, #f1f5f9);
    text-align: right;
  }
  .usage-reset {
    grid-column: 2 / 4;
    font-size: 11px;
    color: var(--color-muted, #475569);
  }
  .usage-estimate {
    grid-column: 2 / 4;
    font-size: 11px;
    font-style: italic;
    color: var(--color-mid, #94a3b8);
  }
  .usage-unknown {
    grid-column: 2 / 4;
    color: var(--color-mid, #94a3b8);
  }
  .usage-muted {
    color: var(--color-muted, #475569);
    font-size: 12px;
  }
  .usage-status {
    margin-left: auto;
  }
  .usage-warning {
    color: var(--color-mid, #94a3b8);
    font-size: 11px;
    font-style: italic;
    margin: 0 0 8px;
  }
  .usage-problem {
    color: var(--color-pink, #ff4fa0);
    font-size: 12px;
    margin: 0;
  }
  .usage-restart {
    margin-top: 10px;
  }
  .usage-note {
    margin: 8px 0 0;
    font-size: 11px;
  }
  .usage-agents {
    margin-top: 14px;
  }
  .usage-agents-title {
    font-size: 12px;
    font-weight: 700;
    color: var(--color-mid, #94a3b8);
    text-transform: uppercase;
    letter-spacing: 1px;
    margin: 0 0 6px;
  }
  .usage-agent-row {
    display: flex;
    justify-content: space-between;
    gap: 12px;
    font-size: 12px;
    margin: 2px 0;
  }
  .usage-agent-name {
    color: var(--color-mid, #94a3b8);
    font-weight: 600;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .usage-agent-model {
    font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
    color: var(--color-text, #f1f5f9);
  }
</style>
