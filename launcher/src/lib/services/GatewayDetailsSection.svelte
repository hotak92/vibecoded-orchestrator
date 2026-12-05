<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Model gateway — technical details, read-only: port, catalogue source,
  // context table, Claude login and accounts, vendor key scope, usage ledger,
  // upstream waits and the token file. Every line comes from a
  // `$lib/api/model_gateway` describer or straight from the health payload.
  import { describeUpstreamInFlight, describeUsageLedger } from '$lib/api/model_gateway';
  import { gatewayAccountLines } from '$lib/api/gateway_accounts';
  import type { ModelGatewayStatus } from '$lib/types/model-gateway';
  import { gatewayDetailWarnings } from './service-sections';

  let { gw }: { gw: ModelGatewayStatus | null } = $props();

  const gwUsageLedger = $derived(describeUsageLedger(gw));
  const gwUpstreamWait = $derived(describeUpstreamInFlight(gw));
  // Same rule as the menu entry's warn dot.
  const warnings = $derived(gatewayDetailWarnings(gw));
</script>

<section data-testid="gateway-details">
  <h2 class="sec-title">Gateway details</h2>
  <p class="sec-sub">Technical values, read-only.</p>

  {#if gw?.health}
    <dl class="gw-meta">
      <dt>port</dt>
      <dd>{gw.port} <span class="muted">(loopback only)</span></dd>
      <dt>catalog</dt>
      <dd>
        {#each Object.entries(gw.health.catalog_source) as [family, source]}
          <code class="src {source}">{family}: {source}</code>
        {/each}
        {#if warnings.catalogStatic}
          <span class="muted"
            >— a family reading <code>static</code> is being served from the shipped fallback list,
            so newly released models are missing from the picker until the live fetch succeeds.</span
          >
        {/if}
      </dd>
      <dt>context table</dt>
      <dd>
        {gw.health.context_table_source}
        {#if gw.health.context_table_path}
          <code>{gw.health.context_table_path}</code>
        {/if}
      </dd>
      <dt>Claude login</dt>
      <dd>
        {gw.health.oauth_state}
        {#if warnings.loginMissing}
          <span class="muted"
            >— run <code>claude</code> once in a terminal and log in; the gateway reads (never
            writes) the CLI's credentials file, and Claude-family models will 401 until it is
            valid.</span
          >
        {/if}
      </dd>
      {#if gatewayAccountLines(gw.health.accounts?.accounts).length > 0}
        <dt>Claude accounts</dt>
        <dd>
          {#each gatewayAccountLines(gw.health.accounts?.accounts) as line (line.id)}
            <div class="gw-account gw-account-{line.tone}">{line.text}</div>
          {/each}
        </dd>
      {/if}
      {#if gw.health.secret_scope}
        <dt>vendor key scope</dt>
        <dd>
          <code>{gw.health.secret_scope.project}</code>
          {gw.health.secret_scope.resolvable === true
            ? '— resolves'
            : gw.health.secret_scope.resolvable === false
              ? '— does NOT resolve'
              : '— not probed yet'}
        </dd>
      {/if}
      {#if gwUsageLedger}
        <dt>usage ledger</dt>
        <dd>{gwUsageLedger}</dd>
      {/if}
      {#if gwUpstreamWait}
        <dt>upstream waits</dt>
        <dd class="gw-upstream-wait gw-upstream-wait-{gwUpstreamWait.tone}">{gwUpstreamWait.text}</dd>
      {/if}
      <dt>token file</dt>
      <dd>
        {gw.health.token_file_permissions}
        {#if warnings.tokenNotOwnerOnly}
          <span class="muted"
            >— the gateway's token authorises proxying under your Claude login; anything but
            <code>owner_only</code> means another local account may be able to read it.</span
          >
        {/if}
      </dd>
    </dl>
  {:else}
    <p class="muted">
      The gateway is not answering, so it has no details to report. Start it from Status and
      controls.
    </p>
  {/if}
</section>
