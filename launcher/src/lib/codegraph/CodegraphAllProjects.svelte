<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "All projects" on the Code Graph page: filters always visible and a view
  // switcher (Cards / List / Table) over one row per project, the projects
  // without a code graph included, plus the code graphs no project claims.
  // Rules: `codegraph-scope.ts` (rows, states) and `codegraph-view.ts`
  // (filters). The page owns the data and the actions.
  import ViewSwitcher from '$lib/layout/ViewSwitcher.svelte';
  import ProgressLines from '$lib/components/ProgressLines.svelte';
  import { codeGraphActivityId } from '$lib/components/codegraph-build-banner-logic';
  import { activity } from '$lib/stores/activity';
  import { now } from '$lib/activity/clock';
  import { projectColor } from '$lib/project-color';
  import { formatCount, formatCountAge } from '$lib/kg/count-display';
  import type { CodeGraphBuildView } from '$lib/types/launcher';
  import type { ProjectRef } from '$lib/types/project-state';
  import CodegraphCounts from './CodegraphCounts.svelte';
  import {
    CODEGRAPH_VIEWS,
    EMPTY_CODEGRAPH_FILTERS,
    filterCodegraphs,
    totalEntities,
    type CodegraphFilters,
    type CodegraphViewId,
  } from './codegraph-view';
  import { codegraphState, isBuilding, lastBuildText, type CodegraphRow } from './codegraph-scope';

  interface Props {
    rows: readonly CodegraphRow[];
    /** Build row per project id; a missing key = not known. */
    builds: Readonly<Record<string, CodeGraphBuildView | null>>;
    /** Projects whose build the page is starting right now. */
    starting: ReadonlySet<string>;
    /** A project is selected: "access" is what THAT project may do. */
    hasSelected: boolean;
    filters: CodegraphFilters;
    view: CodegraphViewId;
    onOpen: (id: string) => void;
    onBuild: (project: ProjectRef) => void;
    onAssign: (project: ProjectRef) => void;
  }

  let {
    rows,
    builds,
    starting,
    hasSelected,
    filters = $bindable(),
    view = $bindable(),
    onOpen,
    onBuild,
    onAssign,
  }: Props = $props();

  // Without a selected project there is no access to filter on.
  const shown = $derived(filterCodegraphs(rows, hasSelected ? filters : { ...filters, access: '' }));
  const anyFilter = $derived(
    filters.text.trim() !== '' ||
      (hasSelected && filters.access !== '') ||
      filters.withApis ||
      filters.withInteractions,
  );

  const buildOf = (r: CodegraphRow) => (r.owner ? builds[r.owner.id] : undefined);
  const jobOf = (r: CodegraphRow) => {
    if (!r.owner) return undefined;
    const id = codeGraphActivityId(r.owner.id);
    return $activity.running.find((a) => a.id === id);
  };
</script>

{#snippet statePill(r: CodegraphRow)}
  {#if r.owner}
    {@const s = codegraphState(buildOf(r), r.summary)}
    <span class="pill {s.tone ?? ''}" data-testid="cg-state">{s.value}</span>
  {:else}
    <span class="pill warn" data-testid="cg-state" title="No registered project uses this code graph">No project</span>
  {/if}
{/snippet}

{#snippet access(r: CodegraphRow)}
  {#if hasSelected && r.access}
    <span class="pill acc-{r.access}" title="What the selected project can do with this code graph">{r.access.toUpperCase()}</span>
  {/if}
{/snippet}

{#snippet progress(r: CodegraphRow)}
  {@const job = jobOf(r)}
  {#if job}
    <ProgressLines
      line1={job.line1}
      line2={job.line2}
      done={job.done}
      total={job.total}
      startedAtMs={job.started_at_ms}
      fallback={job.title}
    />
  {/if}
{/snippet}

<!-- Why the last build did not end well: the pill alone would hide it. -->
{#snippet problem(r: CodegraphRow)}
  {@const s = codegraphState(buildOf(r), r.summary)}
  {#if r.owner && s.note && (s.tone === 'error' || s.tone === 'warn')}
    <p class="problem" class:err={s.tone === 'error'}>{s.note}</p>
  {/if}
{/snippet}

{#snippet actions(r: CodegraphRow)}
  {#if r.owner}
    {@const owner = r.owner}
    {@const busy = starting.has(owner.id) || isBuilding(buildOf(r))}
    <div class="actions">
      <button type="button" class="btn" onclick={() => onOpen(owner.id)}>Open {owner.name}</button>
      {#if r.summary}
        <button
          type="button"
          class="btn"
          aria-label={`Assign access… to the code graph of ${owner.name}`}
          onclick={() => onAssign(owner)}
        >Assign access…</button>
      {:else}
        <button
          type="button"
          class="btn go"
          data-testid="cg-build"
          disabled={busy}
          onclick={() => onBuild(owner)}
        >{starting.has(owner.id) ? 'Starting…' : busy ? 'Building…' : 'Re-build code graph'}<span class="sr">{' '}of {owner.name}</span></button>
      {/if}
    </div>
  {/if}
{/snippet}

<div class="filters" role="search">
  <input
    class="input"
    type="search"
    bind:value={filters.text}
    placeholder="Filter by project or prefix"
    aria-label="Filter code graphs by project or prefix"
  />
  {#if hasSelected}
    <label>Access
      <select bind:value={filters.access}>
        <option value="">All</option>
        <option value="write">Write (own)</option>
        <option value="read">Read (granted)</option>
        <option value="none">None</option>
      </select>
    </label>
  {/if}
  <label>Sort
    <select bind:value={filters.sort}>
      <option value="name">Name</option>
      <option value="size">Size (entities)</option>
    </select>
  </label>
  <label class="check"><input type="checkbox" bind:checked={filters.withApis} /> Has APIs</label>
  <label class="check"><input type="checkbox" bind:checked={filters.withInteractions} /> Has interactions</label>
  {#if anyFilter}
    <button type="button" class="linkbtn" onclick={() => (filters = { ...EMPTY_CODEGRAPH_FILTERS, sort: filters.sort })}>Reset filters</button>
  {/if}
  <span class="sp"></span>
  <ViewSwitcher views={CODEGRAPH_VIEWS} bind:value={view} label="Code graph view" />
</div>
<p class="count">
  {anyFilter ? `${shown.length} of ${rows.length} shown.` : 'One entry per project, also the ones not built yet.'}
</p>

{#if shown.length === 0}
  <p class="none">No code graph matches these filters.</p>
{:else if view === 'list'}
  <div class="panel">
    {#each shown as r (r.key)}
      <div class="li" data-testid="cg-row">
        <div class="li-main">
          {#if r.owner}<span class="dot" style:background={projectColor(r.owner.id)} aria-hidden="true"></span>{/if}
          <strong>{r.project_name}</strong>
          {@render statePill(r)}
          {@render access(r)}
          {#if r.prefix}<code>{r.prefix}_*</code>{/if}
        </div>
        <div class="li-meta">
          {#if r.summary}
            {formatCount(r.module_count)} modules · {formatCount(r.class_count)} classes · {formatCount(r.function_count)} functions · {formatCount(r.api_count)} APIs · {formatCount(r.interaction_count)} interactions · {formatCount(totalEntities(r))} total{r.counted_at ? ` · ${formatCountAge(r.counted_at, $now)}` : ''}
          {:else}
            No code graph is stored for this project.
          {/if}
          {#if r.owner}<br />Last build: {lastBuildText(buildOf(r), r.summary, $now)}{/if}
          {@render progress(r)}
          {@render problem(r)}
        </div>
        {@render actions(r)}
      </div>
    {/each}
  </div>
{:else if view === 'table'}
  <!-- Focusable, so the columns can be scrolled with the keyboard. -->
  <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
  <div class="panel scroll" role="region" aria-label="Code graphs table" tabindex="0">
    <table>
      <thead>
        <tr>
          <th>Project</th><th>State</th><th>Last build</th><th>Prefix</th>
          {#if hasSelected}<th>Access</th>{/if}
          <th class="num">Modules</th><th class="num">Classes</th><th class="num">Functions</th>
          <th class="num">APIs</th><th class="num">Interactions</th><th class="num">Total</th><th>Counted</th>
          <th>Actions</th>
        </tr>
      </thead>
      <tbody>
        {#each shown as r (r.key)}
          <tr data-testid="cg-row">
            <td class="wrap"><strong>{r.project_name}</strong></td>
            <td class="wrap">{@render statePill(r)}{@render progress(r)}{@render problem(r)}</td>
            <td>{r.owner ? lastBuildText(buildOf(r), r.summary, $now) : '—'}</td>
            <td>{#if r.prefix}<code>{r.prefix}_*</code>{:else}—{/if}</td>
            {#if hasSelected}<td>{@render access(r)}</td>{/if}
            <td class="num">{formatCount(r.module_count)}</td>
            <td class="num">{formatCount(r.class_count)}</td>
            <td class="num">{formatCount(r.function_count)}</td>
            <td class="num">{formatCount(r.api_count)}</td>
            <td class="num">{formatCount(r.interaction_count)}</td>
            <td class="num"><strong>{formatCount(totalEntities(r))}</strong></td>
            <td class="muted">{r.counted_at ? formatCountAge(r.counted_at, $now) : '—'}</td>
            <td>{@render actions(r)}</td>
          </tr>
        {/each}
      </tbody>
    </table>
  </div>
{:else}
  <div class="cg-grid">
    {#each shown as r (r.key)}
      <article class="card" class:owned={r.access === 'write'} data-testid="cg-row">
        <header>
          {#if r.owner}<span class="dot" style:background={projectColor(r.owner.id)} aria-hidden="true"></span>{/if}
          <h2 title={r.project_name}>{r.project_name}</h2>
          {@render statePill(r)}
        </header>
        {#if r.summary}
          <p class="meta"><code>{r.prefix}_*</code> {@render access(r)}</p>
          <CodegraphCounts counts={r} />
          <p class="meta">
            {formatCount(totalEntities(r))} entities total{r.counted_at ? ` · ${formatCountAge(r.counted_at, $now)}` : ''}
          </p>
          <p class="meta">
            {#if r.owner}
              Last build: {lastBuildText(buildOf(r), r.summary, $now)}
            {:else}
              No registered project uses this code graph.
            {/if}
          </p>
        {:else}
          <p class="meta">No code graph is stored for this project.</p>
        {/if}
        {@render progress(r)}
        {@render problem(r)}
        <footer>{@render actions(r)}</footer>
      </article>
    {/each}
  </div>
{/if}

<style>
  .filters {
    display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
    padding: 10px 12px; margin-bottom: 8px;
    border: 1px solid var(--color-border); border-radius: 12px; background: rgba(255, 255, 255, 0.03);
  }
  .filters label { display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--color-mid); }
  .filters select {
    padding: 6px 8px; border-radius: 8px; border: 1px solid var(--color-border);
    background: rgba(0, 0, 0, 0.25); color: var(--color-text); font: inherit; font-size: 12.5px;
  }
  .input {
    width: 240px; max-width: 100%; padding: 7px 10px; border-radius: 8px; border: 1px solid var(--color-border);
    background: rgba(0, 0, 0, 0.25); color: var(--color-text); font: inherit; font-size: 13px;
  }
  .filters .check { cursor: pointer; }
  .sp { flex: 1; }
  .linkbtn { padding: 0; border: none; background: none; color: var(--color-teal); font: inherit; font-size: 12px; cursor: pointer; }
  .count { margin: 0 0 10px; font-size: 12.5px; color: var(--color-mid); }
  .none { padding: 40px 16px; text-align: center; color: var(--color-mid); }

  .panel { padding: 4px 12px; border: 1px solid var(--color-border); border-radius: 12px; background: rgba(255, 255, 255, 0.03); }
  .scroll { position: relative; overflow-x: auto; }
  .li {
    display: grid; grid-template-columns: minmax(200px, 1.2fr) minmax(0, 2fr) 320px;
    gap: 14px; align-items: center; padding: 12px 2px; border-bottom: 1px solid rgba(255, 255, 255, 0.05);
  }
  .li:last-child { border-bottom: none; }
  .li-main { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-width: 0; }
  .li-main strong { max-width: calc(100% - 17px); overflow-wrap: anywhere; }
  .li .actions { justify-content: flex-end; }
  .li-meta { min-width: 0; font-size: 12px; line-height: 1.6; color: var(--color-mid); }
  code { font-family: ui-monospace, monospace; font-size: 11px; color: var(--color-mid); overflow-wrap: anywhere; }

  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th {
    padding: 8px; border-bottom: 1px solid var(--color-border); text-align: left; white-space: nowrap;
    color: var(--color-mid); font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em;
  }
  td { padding: 8px; border-bottom: 1px solid rgba(255, 255, 255, 0.05); white-space: nowrap; }
  td.wrap { min-width: 170px; white-space: normal; overflow-wrap: anywhere; }
  th.num, td.num { text-align: right; }
  .muted { color: var(--color-mid); }
  /* Stacked, so the last column stays on screen at desktop width. */
  table .actions { flex-direction: column; align-items: stretch; width: 170px; white-space: normal; }

  .cg-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(280px, 100%), 1fr)); gap: 12px; }
  .card {
    display: flex; flex-direction: column; gap: 10px; min-width: 0; padding: 14px 16px;
    border: 1px solid var(--color-border); border-radius: 12px; background: rgba(255, 255, 255, 0.04);
  }
  .card.owned { border-color: rgba(var(--color-teal-rgb), 0.35); background: rgba(var(--color-teal-rgb), 0.05); }
  .card header { display: flex; align-items: center; gap: 8px; }
  /* Truncate long project names so the state can't overlap the title. */
  .card h2 { flex: 1 1 auto; min-width: 0; margin: 0; font-size: 15px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .card footer { margin-top: auto; padding-top: 4px; }
  .meta { margin: 0; font-size: 12px; line-height: 1.5; color: var(--color-mid); }
  .problem { margin: 0; font-size: 12px; line-height: 1.5; color: #ffc857; overflow-wrap: anywhere; }
  .problem.err { color: #ff9aa6; }
  .dot { width: 9px; height: 9px; flex-shrink: 0; border-radius: 50%; }

  .pill {
    display: inline-block; flex-shrink: 0; padding: 2px 9px; border-radius: 10px; font-size: 11px; font-weight: 600;
    border: 1px solid rgba(255, 255, 255, 0.14); background: rgba(255, 255, 255, 0.06); color: #c3cbe0;
  }
  .pill.ok, .pill.acc-write { color: var(--color-teal); border-color: rgba(var(--color-teal-rgb), 0.3); background: rgba(var(--color-teal-rgb), 0.15); }
  .pill.warn { color: #ffc857; border-color: rgba(255, 200, 87, 0.3); background: rgba(255, 200, 87, 0.1); }
  .pill.error { color: #ff9aa6; border-color: rgba(255, 93, 115, 0.35); background: rgba(255, 93, 115, 0.12); }
  .pill.acc-read { color: #c08bd8; border-color: rgba(155, 89, 182, 0.4); background: rgba(155, 89, 182, 0.15); }

  .actions { display: flex; flex-wrap: wrap; gap: 8px; }
  .btn {
    position: relative; max-width: 100%; padding: 6px 12px; border-radius: 8px;
    border: 1px solid rgba(255, 255, 255, 0.16); background: rgba(255, 255, 255, 0.06);
    color: inherit; font: inherit; font-size: 12.5px; cursor: pointer; overflow-wrap: anywhere;
  }
  .btn:hover:not(:disabled) { background: rgba(255, 255, 255, 0.12); }
  .btn.go { background: var(--color-teal); border-color: var(--color-teal); color: #001a17; font-weight: 600; }
  .btn.go:hover:not(:disabled) { background: var(--color-teal-hover); }
  .btn:disabled { opacity: 0.5; cursor: not-allowed; }
  /* For screen readers: which project the button builds. */
  .sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
  .btn:focus-visible, .linkbtn:focus-visible, .scroll:focus-visible,
  select:focus-visible, input:focus-visible { outline: 2px solid var(--color-teal); outline-offset: 2px; }

  @media (max-width: 900px) {
    .li { grid-template-columns: minmax(0, 1fr); gap: 8px; }
    .li .actions { justify-content: flex-start; }
    .input { width: 100%; }
  }
</style>
