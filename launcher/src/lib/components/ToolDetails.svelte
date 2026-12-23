<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Content of the Home page's details drawer for one tool: picture, name,
  // version, status, what it does, and its actions. It keeps what the
  // per-tool part of the retired RightSidebar did, under the same rules
  // (which block shows is decided by `detailsActions` in `$lib/tool-details`).
  //
  // The module action (Install / Update / Reinstall / Retry install) is run
  // by the page through `onAction`, the SAME handler the card button uses,
  // so the card and the drawer share one busy state and one toast flow.

  import MascotCircle from '$lib/components/MascotCircle.svelte';
  import OpenProjectButton from '$lib/components/OpenProjectButton.svelte';
  import CheckUpdateButton from '$lib/components/CheckUpdateButton.svelte';
  import { DEFAULT_ACCENT } from '$lib/mascots';
  import { moduleActionHint, type DetailsActions } from '$lib/tool-details';
  import type { HomeStatusTone } from '$lib/home-catalog-view';
  import type { ModuleCatalogAction } from '$lib/module-status-display';

  interface Props {
    name: string;
    image: string | null;
    accent: string | null;
    ink: string;
    /** Display version ("v0.2.109"), or null when the catalog has none. */
    version: string | null;
    statusLabel: string;
    statusTone: HomeStatusTone;
    summary: string;
    actions: DetailsActions;
    action: ModuleCatalogAction | null;
    actionPending: boolean;
    /** Why the module action is disabled (no project, still checking), or null. */
    actionDisabledReason: string | null;
    /** In-flight install/update label, or null when idle. */
    busyLabel: string | null;
    /** The orchestrator is running, so its MCP dashboard can open. */
    orchestratorRunning: boolean;
    onAction: () => void;
    onOpenDashboard: () => void;
    onInstallOrchestrator: () => void;
  }

  let {
    name,
    image,
    accent,
    ink,
    version,
    statusLabel,
    statusTone,
    summary,
    actions,
    action,
    actionPending,
    actionDisabledReason,
    busyLabel,
    orchestratorRunning,
    onAction,
    onOpenDashboard,
    onInstallOrchestrator,
  }: Props = $props();

  const fill = $derived(accent ?? DEFAULT_ACCENT);
</script>

<div class="details" style:--d-fill={fill} style:--d-ink={ink}>
  <div class="details-head">
    <MascotCircle {image} {accent} {name} size={104} />
    <h2 class="details-name">{name}</h2>
  </div>

  <dl class="details-kv">
    {#if version}
      <div class="kv">
        <dt>Version</dt>
        <dd>{version}</dd>
      </div>
    {/if}
    <div class="kv">
      <dt>Status</dt>
      <dd><span class="status status-{statusTone}">{statusLabel}</span></dd>
    </div>
  </dl>

  {#if summary}
    <p class="details-summary">{summary}</p>
  {/if}

  {#if actions !== 'none'}
    <section class="details-actions" aria-label="Actions">
      {#if actions === 'orchestrator'}
        <OpenProjectButton variant="block" />
        {#if orchestratorRunning}
          <button type="button" class="btn btn-ghost" onclick={onOpenDashboard}>Open dashboard</button>
        {/if}
        <CheckUpdateButton />
      {:else if actions === 'orchestrator-install'}
        <button type="button" class="btn btn-fill" onclick={onInstallOrchestrator}>Install Free</button>
        <p class="details-note">
          VCO isn't installed yet on this machine. Install Free runs the wizard with sensible defaults.
        </p>
      {:else if actions === 'module-action' && action}
        {#if busyLabel !== null}
          <span class="details-busy" role="status">
            <span class="spinner-sm" aria-hidden="true"></span>
            {busyLabel}
          </span>
        {:else}
          <button
            type="button"
            class="btn btn-fill"
            disabled={actionDisabledReason !== null}
            title={actionDisabledReason ?? undefined}
            onclick={onAction}
          >
            {action.label}
          </button>
        {/if}
        <p class="details-note">{moduleActionHint(action, actionPending)}</p>
      {:else if actions === 'coming-soon'}
        <p class="details-note">Not yet shippable. No install or launch actions until release.</p>
      {/if}
    </section>
  {/if}
</div>

<style>
  .details {
    display: flex;
    flex-direction: column;
  }

  .details-head {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 12px;
    margin: 6px 0 16px;
  }

  .details-name {
    margin: 0;
    padding: 0 36px;
    text-align: center;
    font-size: 18px;
    font-weight: 700;
    color: var(--color-text);
    overflow-wrap: anywhere;
  }

  .details-kv {
    margin: 0;
  }

  .kv {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    padding: 9px 0;
    border-bottom: 1px solid var(--color-border);
    font-size: 13px;
  }

  .kv dt {
    color: var(--color-mid);
  }

  .kv dd {
    margin: 0;
    font-weight: 700;
    color: var(--color-text);
  }

  .status {
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.06em;
    text-transform: uppercase;
  }

  .status-ok {
    color: var(--color-teal);
  }
  .status-available {
    color: #8db4ff;
  }
  .status-warning {
    color: #ffc857;
  }
  .status-danger {
    color: #ff6b6b;
  }
  .status-muted {
    color: var(--color-mid);
  }

  .details-summary {
    margin: 14px 0 0;
    font-size: 13px;
    line-height: 1.55;
    color: var(--color-mid);
  }

  .details-actions {
    display: flex;
    flex-direction: column;
    gap: 8px;
    margin-top: 18px;
  }

  .details-note {
    margin: 0;
    font-size: 12px;
    line-height: 1.5;
    color: var(--color-mid);
  }

  .btn {
    width: 100%;
    min-height: 40px;
    padding: 10px 14px;
    border-radius: 9px;
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 800;
    cursor: pointer;
  }

  .btn-fill {
    border: 0;
    background: var(--d-fill);
    color: var(--d-ink);
  }

  .btn-fill:hover:not(:disabled) {
    filter: brightness(1.08);
  }

  .btn-fill:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  .btn-ghost {
    background: rgba(255, 255, 255, 0.05);
    color: var(--color-text);
    border: 1px solid var(--color-border);
  }

  .btn-ghost:hover {
    background: rgba(255, 255, 255, 0.09);
    border-color: rgba(255, 255, 255, 0.2);
  }

  .btn:focus-visible {
    outline: 2px solid var(--d-fill);
    outline-offset: 2px;
  }

  /* Same purple "working" vocabulary as the card and the Modules page. */
  .details-busy {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    min-height: 40px;
    font-size: 12px;
    font-weight: 600;
    border-radius: 9px;
    color: var(--color-purple, #b29bff);
    background: rgba(123, 95, 255, 0.12);
    border: 1px solid rgba(123, 95, 255, 0.3);
  }

  .spinner-sm {
    display: inline-block;
    width: 10px;
    height: 10px;
    flex-shrink: 0;
    border: 2px solid rgba(123, 95, 255, 0.25);
    border-top-color: var(--color-purple, #b29bff);
    border-radius: 50%;
    animation: details-spin 0.6s linear infinite;
  }

  @keyframes details-spin {
    to {
      transform: rotate(360deg);
    }
  }
</style>
