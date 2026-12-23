<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Model gateway — status and controls (v0.2.92 WP-12). The gateway is a
  // process, not a container, so it has its own sections rather than a
  // service entry: no image, no adoption mode, nothing to "re-detect", and
  // the container watchdog deliberately does not supervise it. Every
  // decision lives in `$lib/api/model_gateway`; this is markup and wiring.
  import {
    canStop,
    checkModelGateway,
    describeDogfood,
    describeHubCondition,
    describeOAuthExpiry,
    describeRegistration,
    describeSecretScope,
    describeStatus,
    describeSupervision,
    setModelGatewayBoot,
    startModelGateway,
    stopDisabledReason,
    stopModelGateway,
  } from '$lib/api/model_gateway';
  // v0.2.101 (P299-A2): the user-initiated gateway-freshness ask. The store
  // is the same one the layout-mounted GatewayRestartModal reads; this
  // section only calls `offer()`, renders the store's `error` when a check
  // fails, and shows `offerNote`'s one-liner when the fresh verdict is not
  // stale.
  import { gatewayFreshness } from '$lib/stores/gateway-freshness';
  import { offerNote } from '$lib/gateway-freshness';
  import type { GatewayController } from './gateway-controller.svelte';

  let { ctl }: { ctl: GatewayController } = $props();

  const gw = $derived(ctl.gw);
  const gwLine = $derived(describeStatus(gw));
  // Two facts the status line deliberately does not fold in: who (if
  // anyone) supervises the process, and how long the Claude login it proxies
  // has left. Both `null` when there is nothing worth saying.
  const gwSupervision = $derived(describeSupervision(gw));
  const gwOAuth = $derived(describeOAuthExpiry(gw));
  // v0.2.95 (R5c): the login registration's THIRD state — present but unable
  // to run — and what the detached hub supervisor concluded when it stopped
  // retrying. Neither is ever folded into the "Start at login" checkbox,
  // which answers a different (binary) question.
  const gwRegistration = $derived(describeRegistration(gw));
  const gwHubCondition = $derived(describeHubCondition(gw));
  // Why a gateway that is UP may still serve nothing: its secret scope.
  const gwSecretScope = $derived(describeSecretScope(gw));
  // Only ever set by a START, and only shown when the proof REFUSED.
  const gwDogfood = $derived(describeDogfood(gw));

  // "Restart gateway…" re-asks the backend IGNORING any stored dismissal and
  // opens the GatewayRestartModal when the running gateway is proven stale —
  // its Continue stays the only restart path, so this button never restarts
  // anything itself. A FAILED check is visible: the store records it in
  // `error` and the banner below renders it.
  const gwFreshness = $derived($gatewayFreshness);
  let freshnessNote = $state<string | null>(null);

  async function offerGatewayRestart() {
    freshnessNote = null;
    // The modal opens only for a proven-stale gateway; any other verdict
    // gets a one-line answer here so the button is never a silent no-op.
    freshnessNote = offerNote(await gatewayFreshness.offer());
  }
</script>

<section data-testid="gateway-status">
  <h2 class="sec-title">Model gateway <span class="status {gwLine.tone}">{gwLine.label}</span></h2>
  <p class="sec-sub">
    A local, loopback-only endpoint that serves your Claude subscription and any configured
    vendor subscription in ONE Claude Code model picker. Each entry names the model that
    answers: vendor models appear under a <code>claude-gw/</code> prefix and are forwarded under
    their real id.
  </p>
  <p class="gw-detail">{gwLine.detail}</p>

  {#if gwSupervision}
    <p class="gw-detail {gwSupervision.tone}"><strong>{gwSupervision.label}.</strong> {gwSupervision.detail}</p>
  {/if}
  {#if gwOAuth}
    <p class="gw-detail {gwOAuth.tone}"><strong>{gwOAuth.label}.</strong> {gwOAuth.detail}</p>
  {/if}
  {#if gwRegistration}
    <p class="gw-detail {gwRegistration.tone}">
      <strong>{gwRegistration.label}.</strong>
      {gwRegistration.detail}
      {#if gwRegistration.tone === 'down'}
        Re-run <code>python install.py --update</code> from the orchestrator root — it re-renders
        this registration from the install venv and verifies it before writing.
      {/if}
    </p>
  {/if}
  {#if gwHubCondition}
    <div class="banner error"><strong>{gwHubCondition.label}.</strong> {gwHubCondition.detail}</div>
  {/if}
  {#if gwSecretScope}
    <p class="gw-detail {gwSecretScope.tone}"><strong>{gwSecretScope.label}.</strong> {gwSecretScope.detail}</p>
  {/if}
  {#if gwDogfood}
    <div class="banner error"><strong>{gwDogfood.label}.</strong> {gwDogfood.detail}</div>
  {/if}

  {#if ctl.gwError}
    <div class="banner error">{ctl.gwError}</div>
  {/if}

  <!-- v0.2.101 (P299-A2): a freshness check that FAILED (background or
       user-initiated) is a visible state, not a console.warn nobody sees. -->
  {#if gwFreshness.error}
    <div class="banner error" role="alert">{gwFreshness.error}</div>
  {/if}

  <div class="bulk-actions">
    <button class="primary" onclick={() => ctl.gwAction(() => startModelGateway())} disabled={ctl.gwBusy || gw?.reachable === true}>
      Start
    </button>
    <button
      onclick={() =>
        ctl.gwAction(async () => {
          const out = await stopModelGateway();
          if (!out.stopped) ctl.gwError = out.message;
        })}
      disabled={ctl.gwBusy || !canStop(gw)}
      title={stopDisabledReason(gw)}
    >
      Stop
    </button>
    <label class="gw-toggle">
      <input
        type="checkbox"
        checked={gw?.boot === 'enabled'}
        disabled={ctl.gwBusy || gw?.boot === 'unsupported'}
        onchange={(e) => ctl.gwAction(() => setModelGatewayBoot(e.currentTarget.checked))}
      />
      Start at login
    </label>
    <button
      onclick={() =>
        ctl.gwAction(async () => {
          try {
            ctl.gwCheck = await checkModelGateway();
          } catch (e) {
            ctl.gwCheck = String(e);
          }
        })}
      disabled={ctl.gwBusy}
      title="Run the gateway's configuration self-test"
    >
      Diagnose
    </button>
    <button
      onclick={() => void offerGatewayRestart()}
      disabled={ctl.gwBusy}
      title="Re-check the running gateway against the checkout; if it is serving older code, offer the restart (its Continue is the only restart path)"
    >
      Restart gateway…
    </button>
  </div>

  {#if freshnessNote}
    <p class="gw-detail">{freshnessNote}</p>
  {/if}

  {#if gw?.boot === 'unsupported'}
    <p class="muted small">
      This machine's init system could not be inspected, so login autostart is unavailable here —
      not off. Nothing was changed.
    </p>
  {:else}
    <p class="muted small">
      Turning login autostart off also stops a running gateway on Linux and macOS. On Windows it
      removes the scheduled task but leaves an already-running gateway running.
    </p>
  {/if}

  {#if !canStop(gw) && gw?.process === 'running'}
    <div class="banner warn">{stopDisabledReason(gw)}</div>
  {/if}

  {#if gw && !gw.python}
    <div class="banner error">
      No Python interpreter could be resolved for the gateway. Re-run <code>install.py</code> to
      rebuild the orchestrator venv — Start, Diagnose and the panel actions all need one.
    </div>
  {:else if gw?.python && ctl.gwCheck}
    <p class="muted small">Interpreter: <code>{gw.python}</code></p>
  {/if}

  {#if ctl.gwCheck}
    <pre class="gw-check">{ctl.gwCheck}</pre>
  {/if}
</section>
