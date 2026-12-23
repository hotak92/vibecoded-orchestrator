<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // One tool card (Home page and Store page): mascot circle, name, status
  // badge, a plain line of what it does, and its buttons.
  //
  // Presentational only. Every decision (which buttons, which wording,
  // whether the card is shown at all, which picture and colour) is made by
  // the page through `$lib/home-catalog-view`, `$lib/store-catalog`,
  // `$lib/mascots` and `resolveProjectScopedAction`; this component renders
  // it and reports clicks back through the callbacks.

  import MascotCircle from '$lib/components/MascotCircle.svelte';
  import { cardButtons } from '$lib/home-catalog-view';
  import type { HomePrimary, HomeStatusTone } from '$lib/home-catalog-view';
  import { DEFAULT_ACCENT } from '$lib/mascots';

  interface Props {
    name: string;
    /** Mascot picture URL, or null for the neutral fallback circle. */
    image: string | null;
    /** Accent colour (hex) of the mascot, or null when there is none. */
    accent: string | null;
    /** Text colour readable on the accent (`inkOn`). */
    ink: string;
    summary: string;
    /** Full catalog description, offered as a tooltip on the summary. */
    description: string;
    statusLabel: string;
    statusTone: HomeStatusTone;
    /** Tier / target line for a coming-soon entry ("PRO · Q3 2026"). */
    comingSoonDetail?: string | null;
    /** Shown only with Advanced settings on: an internal component. */
    advanced?: boolean;
    /** The details drawer is open on this card. */
    selected?: boolean;
    primary: HomePrimary;
    /** Label of the module action (Install / Update / Reinstall / Retry install). */
    actionLabel?: string | null;
    /** Why the module action is disabled (no project, still checking), or null. */
    actionDisabledReason?: string | null;
    /** In-flight install/update: the live stage label, or null when idle. */
    busyLabel?: string | null;
    /** Label of the 'open' button. */
    openLabel?: string;
    onPrimary?: () => void;
    onDetails?: () => void;
    /** Mouse shortcut for a click anywhere on the card. */
    onCardClick?: () => void;
  }

  let {
    name,
    image,
    accent,
    ink,
    summary,
    description,
    statusLabel,
    statusTone,
    comingSoonDetail = null,
    advanced = false,
    selected = false,
    primary,
    actionLabel = null,
    actionDisabledReason = null,
    busyLabel = null,
    openLabel = 'Open dashboard',
    onPrimary,
    onDetails,
    onCardClick,
  }: Props = $props();

  const buttons = $derived(cardButtons(primary));
  const fill = $derived(accent ?? DEFAULT_ACCENT);

  function stop(e: Event, fn: (() => void) | undefined) {
    e.stopPropagation();
    fn?.();
  }
</script>

<!-- The card itself is a mouse shortcut for its main action; keyboard and
     screen-reader users get the same actions from the real buttons inside,
     so the article is deliberately NOT a role=button (a button containing
     buttons is invalid and confuses assistive technology). -->
<!-- svelte-ignore a11y_click_events_have_key_events -->
<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<article
  class="card"
  class:card-selected={selected}
  class:card-clickable={!!onCardClick}
  class:card-neutral={!accent}
  style:--card-accent={accent ?? 'rgba(255, 255, 255, 0.12)'}
  style:--card-fill={fill}
  style:--card-ink={ink}
  aria-label={name}
  onclick={onCardClick}
>
  {#if advanced}
    <span class="badge badge-advanced" title="Internal component, shown because Advanced settings is on">Advanced</span>
  {/if}

  <MascotCircle {image} {accent} {name} size={132} />

  <h3 class="card-name">{name}</h3>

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
    {#if buttons.main === 'action'}
      {#if busyLabel !== null}
        <span class="card-busy" role="status">
          <span class="spinner-sm" aria-hidden="true"></span>
          {busyLabel}
        </span>
      {:else}
        <button
          type="button"
          class="btn btn-fill"
          disabled={actionDisabledReason !== null}
          title={actionDisabledReason ?? undefined}
          onclick={(e) => stop(e, onPrimary)}
        >
          {actionLabel ?? 'Install'}
        </button>
      {/if}
    {:else if buttons.main === 'open'}
      <button type="button" class="btn btn-ghost" onclick={(e) => stop(e, onPrimary)}>
        {openLabel}
      </button>
    {:else if buttons.main === 'coming-soon'}
      <button
        type="button"
        class="btn btn-off"
        disabled={buttons.main === 'coming-soon'}
        title="Not released yet, so it cannot be installed."
      >
        Coming soon
      </button>
    {/if}

    {#if buttons.details !== 'none'}
      <button
        type="button"
        class="btn btn-ghost"
        class:btn-compact={buttons.details === 'compact'}
        aria-label="Details for {name}"
        aria-expanded={selected}
        onclick={(e) => stop(e, onDetails)}
      >
        Details
      </button>
    {/if}
  </div>
</article>

<style>
  .card {
    position: relative;
    /* Fixed width: the page lays cards out with flex-wrap + justify-content:
       center, so every card is the same size and a short last row is centred. */
    width: 300px;
    flex: 0 0 300px;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 9px;
    padding: 18px;
    text-align: center;
    background: var(--color-card);
    border: 1px solid var(--color-border);
    border-top: 3px solid var(--card-accent);
    border-radius: var(--radius-card, 16px);
    transition: border-color 0.2s ease, background 0.2s ease, box-shadow 0.2s ease;
  }

  .card-clickable {
    cursor: pointer;
  }

  .card:hover {
    border-color: color-mix(in srgb, var(--card-accent) 45%, transparent);
    border-top-color: var(--card-accent);
    background: color-mix(in srgb, var(--card-accent) 5%, transparent);
  }

  .card-neutral:hover {
    border-color: rgba(255, 255, 255, 0.16);
    background: rgba(255, 255, 255, 0.05);
  }

  .card-selected,
  .card-selected:hover {
    border-color: color-mix(in srgb, var(--card-fill) 70%, transparent);
    border-top-color: var(--card-fill);
    box-shadow: 0 0 28px color-mix(in srgb, var(--card-fill) 18%, transparent);
  }

  .card-name {
    margin: 4px 0 0;
    font-size: 17px;
    font-weight: 700;
    line-height: 1.25;
    color: var(--color-text);
    overflow-wrap: anywhere;
  }

  .card-status {
    display: flex;
    align-items: center;
    justify-content: center;
    flex-wrap: wrap;
    gap: 8px;
  }

  .badge {
    display: inline-block;
    font-size: 10.5px;
    font-weight: 700;
    letter-spacing: 0.09em;
    text-transform: uppercase;
    padding: 2px 8px;
    border: 1px solid;
    border-radius: 5px;
    white-space: nowrap;
  }

  .badge-ok {
    color: var(--color-teal);
    border-color: rgba(var(--color-teal-rgb), 0.5);
  }

  .badge-available {
    color: #8db4ff;
    border-color: rgba(141, 180, 255, 0.5);
  }

  .badge-warning {
    color: #ffc857;
    border-color: rgba(255, 200, 87, 0.5);
  }

  .badge-danger {
    color: #ff6b6b;
    border-color: rgba(255, 107, 107, 0.5);
  }

  .badge-muted {
    color: var(--color-mid);
    border-color: var(--color-border);
  }

  .badge-advanced {
    color: #c9bcff;
    border-color: rgba(var(--color-purple-rgb), 0.6);
    /* In the corner, out of the flow: an Advanced card keeps its picture,
       title and text at the same height as every other card. */
    position: absolute;
    top: 12px;
    left: 12px;
  }

  .card-soon-detail {
    font-size: 11px;
    font-weight: 600;
    color: var(--color-mid);
  }

  .card-summary {
    margin: 0;
    min-height: 42px;
    font-size: 13px;
    line-height: 1.55;
    color: var(--color-mid);
    display: -webkit-box;
    -webkit-line-clamp: 3;
    line-clamp: 3;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }

  .card-actions {
    margin-top: auto;
    padding-top: 4px;
    display: flex;
    gap: 8px;
    width: 100%;
  }

  .btn {
    flex: 1;
    min-height: 40px;
    padding: 10px 12px;
    border-radius: 9px;
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 800;
    cursor: pointer;
    transition: filter 0.15s ease, background 0.15s ease, border-color 0.15s ease;
  }

  .btn-fill {
    border: 0;
    background: var(--card-fill);
    color: var(--card-ink);
  }

  .btn-fill:hover:not(:disabled) {
    filter: brightness(1.08);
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

  .btn-compact {
    flex: none;
    padding: 10px 14px;
  }

  .btn-off {
    background: none;
    color: var(--color-mid);
    border: 1px solid var(--color-border);
  }

  .btn:disabled {
    cursor: not-allowed;
  }

  .btn-fill:disabled {
    opacity: 0.5;
  }

  .btn:focus-visible {
    outline: 2px solid var(--card-fill);
    outline-offset: 2px;
  }

  /* In-flight install/update: same purple "working" vocabulary as
     ModuleCatalog.svelte's tile, so a module mid-install reads the same on
     Home and on the Modules page. */
  .card-busy {
    flex: 1;
    min-height: 40px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    padding: 0 10px;
    font-size: 12px;
    font-weight: 600;
    border-radius: 9px;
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
