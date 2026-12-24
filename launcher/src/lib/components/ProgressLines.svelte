<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<!-- Copyright (c) 2026 VibeCoded Tools -->
<!--
  The launcher's two-line progress display, used wherever an operation that
  takes a while shows where it is (the tray's activity panel, a module tile,
  a banner):

    line 1  the STEP, in the purple pill      "Building image - step 18/34"
    line 2  what is happening now, live       "Downloading torch-2.11.0 (2.4 GB) - 6 min"
    bar     only when there is a real total   (done / total)

  The elapsed minutes on line 2 are computed HERE from `startedAtMs`:
  callers pass a start time, never a ready-made "6 min" in their text. No
  `total` means no bar — the component never draws an invented one.

  Props mirror an activity (`$lib/activity/activity.ts`), so a registry
  entry can be spread in, but nothing here depends on the registry.
-->
<script lang="ts">
  import { barPercent, elapsedLabel } from '$lib/activity/activity';
  import { now } from '$lib/activity/clock';

  interface Props {
    /** The step. Falls back to `fallback` while there is none yet. */
    line1?: string | null;
    /** What is happening now. The elapsed time is appended to it. */
    line2?: string | null;
    done?: number | null;
    total?: number | null;
    /** Unix ms the operation started; omit to show no elapsed time. */
    startedAtMs?: number | null;
    /** Shown in the pill before the first step arrives. */
    fallback?: string;
    /** `start` (default) left-aligns; `center` for a centred card. */
    align?: 'start' | 'center';
    /** `false` for a step that is waiting, not working (no spinner). */
    spinning?: boolean;
  }

  let {
    line1 = null,
    line2 = null,
    done = null,
    total = null,
    startedAtMs = null,
    fallback = 'Working',
    align = 'start',
    spinning = true,
  }: Props = $props();

  const step = $derived((line1 ?? '').trim() || fallback);
  const live = $derived((line2 ?? '').trim());
  const elapsed = $derived(elapsedLabel(startedAtMs, $now));
  const percent = $derived(barPercent(done, total));
</script>

<div class="tl" class:tl-center={align === 'center'} data-testid="progress-lines">
  <span class="tl-step" data-testid="progress-line1">
    {#if spinning}<i class="tl-spin" aria-hidden="true"></i>{/if}
    <span>{step}</span>
  </span>
  {#if live || elapsed}
    <span class="tl-live" data-testid="progress-line2">
      {#if live}{live}{/if}
      {#if elapsed}<span class="tl-time">{live ? '- ' : ''}{elapsed}</span>{/if}
    </span>
  {/if}
  {#if percent !== null}
    <div
      class="tl-bar"
      role="progressbar"
      aria-valuemin="0"
      aria-valuemax={total ?? undefined}
      aria-valuenow={done ?? 0}
      aria-label={step}
      data-testid="progress-bar"
    >
      <i style="width: {percent}%"></i>
    </div>
  {/if}
</div>

<style>
  .tl {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 5px;
    min-width: 0;
    width: 100%;
  }

  .tl-step {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    max-width: 100%;
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 10px;
    font-weight: 700;
    line-height: 1.5;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    text-align: left;
    background: rgba(var(--color-purple-rgb), 0.12);
    color: #a391ff;
    border: 1px solid rgba(var(--color-purple-rgb), 0.3);
  }

  .tl-step > span {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .tl-spin {
    flex-shrink: 0;
    width: 11px;
    height: 11px;
    border-radius: 50%;
    border: 2px solid rgba(var(--color-purple-rgb), 0.3);
    border-top-color: #a391ff;
    animation: tl-spin 0.8s linear infinite;
  }

  .tl-live {
    padding-left: 11px;
    font-family: ui-monospace, 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
    font-size: 11.5px;
    line-height: 1.45;
    color: var(--color-mid);
    overflow-wrap: anywhere;
    text-align: left;
  }

  .tl-time {
    color: #c8d1de;
    white-space: nowrap;
  }

  .tl-bar {
    width: 100%;
    max-width: 440px;
    height: 3px;
    margin-left: 11px;
    border-radius: 3px;
    background: rgba(255, 255, 255, 0.08);
    overflow: hidden;
  }

  /* The bar starts under the text of line 2, so it is 11px narrower. */
  .tl:not(.tl-center) .tl-bar {
    width: calc(100% - 11px);
  }

  .tl-bar > i {
    display: block;
    height: 100%;
    border-radius: 3px;
    background: linear-gradient(90deg, var(--color-purple), #a391ff);
    transition: width 0.4s ease;
  }

  .tl-center {
    align-items: center;
  }

  .tl-center .tl-live {
    padding-left: 0;
    text-align: center;
  }

  .tl-center .tl-bar {
    margin-left: 0;
  }

  @keyframes tl-spin {
    to {
      transform: rotate(360deg);
    }
  }

  @media (prefers-reduced-motion: reduce) {
    .tl-spin {
      animation: none;
    }
    .tl-bar > i {
      transition: none;
    }
  }
</style>
