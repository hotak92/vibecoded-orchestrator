<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // One Home page card: version, icon, name, a plain line of what it does,
  // status badge, one primary button and a "details" button.
  //
  // Presentational only. Every decision (which button, which wording, whether
  // the card is shown at all) is made by the page through
  // `$lib/home-catalog-view` and `resolveProjectScopedAction`; this component
  // renders it and reports clicks back through the callbacks.

  import { getColorRgb } from '$lib/color-rgb';
  import type { HomePrimary, HomeStatusTone } from '$lib/home-catalog-view';

  interface Props {
    name: string;
    /** Display version ("v0.2.109"), or null when the catalog has none. */
    version: string | null;
    icon: string;
    color: 'teal' | 'purple' | 'pink';
    summary: string;
    /** Full catalog description, offered as a tooltip on the summary. */
    description: string;
    statusLabel: string;
    statusTone: HomeStatusTone;
    /** Tier / target line for a coming-soon entry ("PRO · Q3 2026"). */
    comingSoonDetail: string | null;
    /** Shown only with Advanced settings on: an internal component. */
    advanced: boolean;
    selected: boolean;
    primary: HomePrimary;
    /** Label of the module action (Install / Update / Reinstall / Retry install). */
    actionLabel: string | null;
    /** Why the module action is disabled (no project, still checking), or null. */
    actionDisabledReason: string | null;
    /** In-flight install/update: the live stage label, or null when idle. */
    busyLabel: string | null;
    onPrimary: () => void;
    onDetails: () => void;
    onCardClick: () => void;
  }

  let {
    name,
    version,
    icon,
    color,
    summary,
    description,
    statusLabel,
    statusTone,
    comingSoonDetail,
    advanced,
    selected,
    primary,
    actionLabel,
    actionDisabledReason,
    busyLabel,
    onPrimary,
    onDetails,
    onCardClick,
  }: Props = $props();

  const rgb = $derived(getColorRgb(color));
  const colorVar = $derived(`var(--color-${color})`);

  const primaryLabel = $derived.by(() => {
    switch (primary) {
      case 'coming-soon':
        return 'Coming soon';
      case 'dashboard':
        return 'Dashboard';
      case 'open':
        return 'Open dashboard';
      case 'module-action':
        return actionLabel ?? 'Details';
      default:
        return 'Details';
    }
  });

  // A filled (teal) button only when it does something the user came here
  // for — install / update / repair. Opening a page is a quieter ghost button.
  const primaryIsStrong = $derived(primary === 'module-action');
  const primaryDisabled = $derived(
    primary === 'coming-soon' || (primary === 'module-action' && actionDisabledReason !== null),
  );
  const primaryTitle = $derived(
    primary === 'coming-soon'
      ? 'Not released yet, so it cannot be installed.'
      : primary === 'module-action'
        ? (actionDisabledReason ?? '')
        : '',
  );

  // Details has its own button unless the primary button already is Details.
  const showDetailsButton = $derived(primary !== 'details');

  function stop(e: Event, fn: () => void) {
    e.stopPropagation();
    fn();
  }
</script>

<!-- The card itself is a mouse shortcut for its main action; keyboard and
     screen-reader users get the same actions from the real buttons inside,
     so the article is deliberately NOT a role=button (a button containing
     buttons is invalid and confuses assistive technology). -->
<!-- svelte-ignore a11y_click_events_have_key_events -->
<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<article
  class="card glass-card"
  class:card-selected={selected}
  class:card-coming-soon={primary === 'coming-soon'}
  aria-label={name}
  onclick={onCardClick}
>
  <div class="card-glow" style:--glow-color="rgba({rgb}, 0.5)"></div>
  <div class="card-top-line" style:background="linear-gradient(90deg, transparent, {colorVar}, transparent)"></div>

  <div class="card-top">
    <span class="card-version">{version ?? ''}</span>
    {#if advanced}
      <span class="badge badge-advanced" title="Internal component, shown because Advanced settings is on">Advanced</span>
    {/if}
  </div>

  <div class="card-head">
    <div class="card-icon" style:background="rgba({rgb}, 0.12)" style:border-color="rgba({rgb}, 0.25)" aria-hidden="true">
      <span style:color={colorVar}>{icon}</span>
    </div>
    <h3 class="card-name">{name}</h3>
  </div>

  <div class="card-status">
    <span class="badge badge-{statusTone}">{statusLabel}</span>
    {#if comingSoonDetail}
      <span class="card-soon-detail">{comingSoonDetail}</span>
    {/if}
  </div>

  <p class="card-summary" title={description && description !== summary ? description : undefined}>
    {summary || 'No description provided.'}
  </p>

  <div class="card-actions">
    {#if busyLabel !== null}
      <span class="card-busy" role="status">
        <span class="spinner-sm" aria-hidden="true"></span>
        {busyLabel}
      </span>
    {:else}
      <button
        type="button"
        class="btn-3d btn-3d-sm card-primary"
        class:btn-3d-primary={primaryIsStrong}
        class:btn-3d-ghost={!primaryIsStrong}
        disabled={primaryDisabled}
        title={primaryTitle || undefined}
        onclick={(e) => stop(e, primary === 'details' ? onDetails : onPrimary)}
      >
        {primaryLabel}
      </button>
    {/if}
    {#if showDetailsButton}
      <button
        type="button"
        class="card-more"
        aria-label="Details for {name}"
        aria-pressed={selected}
        title="Details"
        onclick={(e) => stop(e, onDetails)}
      >
        <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <circle cx="5" cy="12" r="2" /><circle cx="12" cy="12" r="2" /><circle cx="19" cy="12" r="2" />
        </svg>
      </button>
    {/if}
  </div>
</article>

<style>
  .card {
    position: relative;
    display: flex;
    flex-direction: column;
    gap: 10px;
    /* Fixed width: the page lays cards out with flex-wrap + justify-content:
       center, so every card is the same size and a short last row is centred. */
    width: 256px;
    flex: 0 0 256px;
    min-height: 232px;
    padding: 18px 20px;
    text-align: left;
    cursor: pointer;
    overflow: hidden;
    border-radius: var(--radius-card, 16px);
  }

  .card-glow {
    position: absolute;
    top: -50%;
    left: -50%;
    width: 200%;
    height: 200%;
    background: radial-gradient(circle at center, var(--glow-color, transparent) 0%, transparent 60%);
    opacity: 0;
    transition: opacity 0.4s ease;
    pointer-events: none;
  }

  .card:hover .card-glow {
    opacity: 0.06;
  }

  .card-top-line {
    position: absolute;
    top: 0;
    left: 0;
    right: 0;
    height: 2px;
    opacity: 0;
    transition: opacity 0.3s ease;
  }

  .card:hover .card-top-line,
  .card-selected .card-top-line {
    opacity: 1;
  }

  .card-selected {
    border-color: rgba(0, 191, 166, 0.35);
    box-shadow:
      0 0 30px rgba(0, 191, 166, 0.08),
      0 8px 32px rgba(0, 0, 0, 0.2),
      inset 0 1px 0 rgba(255, 255, 255, 0.06);
  }

  .card-coming-soon {
    opacity: 0.85;
  }

  .card-coming-soon:hover {
    opacity: 1;
  }

  .card-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    height: 22px;
  }

  .card-top .badge {
    padding: 2px 7px;
    line-height: 1.4;
  }

  .card-version {
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.06em;
    color: var(--color-mid);
  }

  .card-head {
    display: flex;
    align-items: center;
    gap: 12px;
    min-width: 0;
  }

  .card-icon {
    width: 44px;
    height: 44px;
    flex: none;
    border-radius: 12px;
    display: grid;
    place-items: center;
    border: 1px solid;
    transition: transform 0.3s ease;
  }

  .card:hover .card-icon {
    transform: scale(1.06);
  }

  .card-icon span {
    font-size: 19px;
    font-weight: 800;
  }

  .card-name {
    margin: 0;
    font-size: 16px;
    font-weight: 700;
    line-height: 1.2;
    color: var(--color-text);
    overflow-wrap: anywhere;
  }

  .card-status {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
  }

  .badge {
    display: inline-block;
    font-size: 10.5px;
    font-weight: 600;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    padding: 3px 8px;
    border: 1px solid;
    border-radius: 4px;
    white-space: nowrap;
  }

  .badge-ok {
    color: var(--color-teal);
    border-color: rgba(var(--color-teal-rgb), 0.5);
    background: rgba(var(--color-teal-rgb), 0.08);
  }

  .badge-available {
    color: #7aa7ff;
    border-color: rgba(122, 167, 255, 0.5);
    background: rgba(122, 167, 255, 0.08);
  }

  .badge-warning {
    color: #ffc857;
    border-color: rgba(255, 200, 87, 0.5);
    background: rgba(255, 200, 87, 0.08);
  }

  .badge-danger {
    color: #ff6b6b;
    border-color: rgba(255, 107, 107, 0.5);
    background: rgba(255, 107, 107, 0.08);
  }

  .badge-muted {
    color: var(--color-mid);
    border-color: var(--color-border);
  }

  .badge-advanced {
    color: #b9a8ff;
    border-color: rgba(var(--color-purple-rgb), 0.5);
    background: rgba(var(--color-purple-rgb), 0.1);
  }

  .card-soon-detail {
    font-size: 11px;
    font-weight: 600;
    color: var(--color-mid);
  }

  .card-summary {
    margin: 0;
    font-size: 13px;
    line-height: 1.5;
    color: var(--color-mid);
    display: -webkit-box;
    -webkit-line-clamp: 3;
    line-clamp: 3;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }

  .card-actions {
    margin-top: auto;
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .card-primary {
    flex: 1;
    min-height: 36px;
  }

  .card-more {
    flex: none;
    width: 40px;
    height: 36px;
    display: grid;
    place-items: center;
    border-radius: 10px;
    border: 1px solid var(--color-border);
    background: transparent;
    color: var(--color-mid);
    cursor: pointer;
    transition: border-color 0.2s ease, color 0.2s ease, background 0.2s ease;
  }

  .card-more:hover,
  .card-more[aria-pressed='true'] {
    border-color: var(--color-teal);
    color: var(--color-text);
    background: var(--color-card);
  }

  /* `.btn-3d` drops the browser outline globally; give keyboard users a
     visible ring on every control of the card. */
  .card-primary:focus-visible,
  .card-more:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 2px;
  }

  /* In-flight install/update: same purple "working" vocabulary as
     ModuleCatalog.svelte's tile, so a module mid-install reads the same on
     Home and on the Modules page. */
  .card-busy {
    flex: 1;
    min-height: 36px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    padding: 0 10px;
    font-size: 12px;
    font-weight: 600;
    border-radius: 10px;
    color: var(--color-purple, #b29bff);
    background: rgba(123, 95, 255, 0.12);
    border: 1px solid rgba(123, 95, 255, 0.3);
    overflow: hidden;
    white-space: nowrap;
    text-overflow: ellipsis;
  }

  .spinner-sm {
    display: inline-block;
    width: 10px;
    height: 10px;
    flex-shrink: 0;
    border: 2px solid rgba(123, 95, 255, 0.25);
    border-top-color: var(--color-purple, #b29bff);
    border-radius: 50%;
    animation: card-spin 0.6s linear infinite;
  }

  @keyframes card-spin {
    to {
      transform: rotate(360deg);
    }
  }
</style>
