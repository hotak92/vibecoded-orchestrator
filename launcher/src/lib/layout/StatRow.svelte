<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Row of headline numbers at the top of a dashboard page (Hub style of the
  // approved mockup, 2026-12-04): Hub, Telemetry, Coordination, Diagnostics.
  export interface Stat {
    /** The big value ("12", "Running", "On"). */
    value: string;
    /** What it counts, in plain words. */
    label: string;
    tone?: 'ok' | 'warn' | 'error' | 'muted' | null;
  }
  let { stats }: { stats: Stat[] } = $props();
</script>

<div class="stat-row" style:--n={Math.max(1, stats.length)}>
  {#each stats as s (s.label)}
    <div class="stat">
      <b class:ok={s.tone === 'ok'} class:warn={s.tone === 'warn'} class:error={s.tone === 'error'} class:muted={s.tone === 'muted'}>{s.value}</b>
      <span>{s.label}</span>
    </div>
  {/each}
</div>

<style>
  .stat-row {
    display: grid;
    grid-template-columns: repeat(var(--n), minmax(0, 1fr));
    gap: 12px;
    margin-bottom: 14px;
  }
  .stat {
    padding: 12px 14px;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    background: rgba(255, 255, 255, 0.03);
    min-width: 0;
  }
  b {
    display: block;
    font-size: 22px;
    font-weight: 800;
    color: var(--color-text);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  b.ok { color: var(--color-teal); }
  b.warn { color: #ffc857; }
  b.error { color: #ff5d73; }
  b.muted { color: var(--color-mid); }
  span {
    font-size: 12px;
    color: var(--color-mid);
  }
  @media (max-width: 860px) {
    .stat-row { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
</style>
