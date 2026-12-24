<script lang="ts">
  // Audit log surface. Reads from the launcher.db `audit_log` table via
  // `list_audit_events`. Mutating operations across the launcher already
  // call `Db::audit(...)` so this view is the existing log, not a new
  // one. NDA-bound consultant work needs a who-changed-what record;
  // this is it.

  import { untrack } from 'svelte';
  import { invoke, isTauriRuntime } from '$lib/tauri';
  import LoadError from '$lib/components/LoadError.svelte';
  import { selectedProject, projects } from '$lib/stores/projects';
  import Dropdown from '$lib/components/Dropdown.svelte';
  import NoProjectBanner from '$lib/components/NoProjectBanner.svelte';
  import ScopeSwitch from '$lib/layout/ScopeSwitch.svelte';
  import ScopeTitle from '$lib/layout/ScopeTitle.svelte';
  import { chooseScope, resolveScope, scopeSubject, type Scope, type ScopeChoice } from '$lib/scope';
  import {
    AUDIT_MAX_ROWS,
    AUDIT_ALL_FILTERS,
    SENTINEL_GLOBAL,
    SENTINEL_SHARED,
    auditProjectFilter,
    type AuditAllFilter,
  } from '$lib/audit-scope';
  import {
    classifyOperation,
    countByFamily,
    familyInfo,
    groupByDay,
    keptFamily,
    type AuditFamily,
  } from '$lib/audit-timeline';

  interface AuditEvent {
    id: number;
    operation: string;
    project_id: string | null;
    module_id: string | null;
    /** JSON-encoded string. */
    detail: string;
    /** OS user who performed the operation. */
    actor: string;
    /** epoch ms */
    created_at: number;
  }

  let events = $state<AuditEvent[]>([]);
  let loading = $state(false);
  let error = $state<string | null>(null);
  let filterText = $state('');
  let filterActor = $state('');

  // The "What is this page for?" explainer is one closed-by-default
  // banner line (approved mockup 2026-12-04); a native <details>, so it
  // needs no dismiss state.

  // Kind chips (client-side, over the rows the server filters returned)
  // and the Timeline / Table view switch.
  let filterKind = $state<AuditFamily | null>(null);
  let view = $state<'timeline' | 'table'>('timeline');

  // Time-range filter. 'custom' uses customFrom/customTo (epoch ms or
  // null = open). Bounds and the search/actor filters are pushed into
  // the SQL layer of `list_audit_events` so the wire payload only
  // carries matching rows. Earlier revisions filtered client-side over
  // a 500-event window and fell over for high-volume audit logs.
  type RangeKey = '24h' | '7d' | '30d' | 'all' | 'custom';
  let filterRange = $state<RangeKey>('all');
  // Hour-precision custom range — datetime-local format (yyyy-MM-ddTHH:mm).
  // Power-user verdict flagged calendar-day-only granularity as too coarse
  // for narrowing down a specific incident window.
  let customFrom = $state('');
  let customTo = $state('');

  const inTauri = isTauriRuntime();
  const allProjects = $derived($projects.projects);

  // "This project | All projects" follows the top bar (rule in `$lib/scope`).
  // The entries that belong to no project (shared, global) have their own
  // filter, shown under "All projects".
  let scopeChoice = $state<ScopeChoice | null>(null);
  let allFilter = $state<AuditAllFilter>('all');
  $effect.pre(() => {
    if (scopeChoice && scopeChoice.projectId !== $selectedProject?.id) scopeChoice = null;
  });
  const scope = $derived(resolveScope(scopeChoice, $selectedProject?.id));
  const filterProject = $derived(auditProjectFilter(scope, $selectedProject?.id, allFilter));

  function changeScope(next: Scope) {
    allFilter = 'all';
    scopeChoice = chooseScope(next, $selectedProject?.id);
  }

  // Only the newest request may fill the list: a slow answer for the previous
  // project must not land under the new project's title.
  let loadSeq = 0;

  async function load() {
    const seq = ++loadSeq;
    loading = true;
    error = null;
    try {
      const [from, to] = rangeBounds(filterRange);
      const actor = filterActor.trim() || undefined;
      const search = filterText.trim() || undefined;
      // `invoke`, not the soft read: a failed read must not look like an
      // empty log. In a browser preview there is nothing to read.
      if (!inTauri) return;
      const result = await invoke<AuditEvent[]>('list_audit_events', {
        projectId: filterProject,
        actor,
        sinceMs: from ?? undefined,
        untilMs: to ?? undefined,
        search,
        limit: AUDIT_MAX_ROWS,
      });
      if (seq === loadSeq) events = result ?? [];
    } catch (e) {
      if (seq === loadSeq) {
        events = [];
        error = `The audit log could not be read: ${e instanceof Error ? e.message : String(e)}`;
      }
    } finally {
      if (seq === loadSeq) loading = false;
    }
  }

  // Re-fetch when any server-side filter changes. Debounced for the
  // free-text inputs so we don't spam SQL on every keystroke.
  let textDebounce: ReturnType<typeof setTimeout> | null = null;
  function scheduleReload(immediate: boolean = false) {
    if (textDebounce) {
      clearTimeout(textDebounce);
      textDebounce = null;
    }
    if (immediate) {
      load();
      return;
    }
    textDebounce = setTimeout(() => {
      textDebounce = null;
      load();
    }, 250);
  }

  // First load, and again whenever the switch, the top bar or the shared /
  // global filter changes whose entries are shown. The old rows go first:
  // they belong to somebody else.
  $effect(() => {
    void filterProject;
    untrack(() => {
      events = [];
      scheduleReload(true);
    });
  });

  function fmtTime(ms: number): string {
    return new Date(ms).toLocaleString();
  }

  /** Plain text for CSV export only. */
  function projectName(id: string | null): string {
    if (!id) return '—';
    if (id === SENTINEL_GLOBAL) return 'global';
    if (id === SENTINEL_SHARED) return 'shared';
    const p = allProjects.find((x) => x.id === id);
    return p ? p.name : id.slice(0, 8);
  }

  /** Cell label + scope-chip class for the rendered table. */
  function projectCell(id: string | null): { label: string; chip: 'project' | 'global' | 'shared' | 'none' } {
    if (!id) return { label: '—', chip: 'none' };
    if (id === SENTINEL_GLOBAL) return { label: 'global', chip: 'global' };
    if (id === SENTINEL_SHARED) return { label: 'shared', chip: 'shared' };
    const p = allProjects.find((x) => x.id === id);
    return { label: p ? p.name : id.slice(0, 8), chip: 'project' };
  }

  function detailSummary(s: string): string {
    // Try to render a compact JSON summary; fall back to raw.
    try {
      const obj = JSON.parse(s);
      if (obj && typeof obj === 'object') {
        const keys = Object.keys(obj);
        if (keys.length === 0) return '{}';
        return keys
          .slice(0, 4)
          .map((k) => `${k}=${JSON.stringify(obj[k])}`)
          .join(', ');
      }
      return String(obj);
    } catch {
      return s;
    }
  }

  /** Returns [from, to] epoch ms (inclusive) or [null, null] for 'all'. */
  function rangeBounds(r: RangeKey): [number | null, number | null] {
    const now = Date.now();
    if (r === '24h') return [now - 24 * 3600 * 1000, null];
    if (r === '7d') return [now - 7 * 24 * 3600 * 1000, null];
    if (r === '30d') return [now - 30 * 24 * 3600 * 1000, null];
    if (r === 'custom') {
      // datetime-local format: yyyy-MM-ddTHH:mm — interpreted as local time.
      // new Date(s) on a missing-seconds string in local TZ is well-defined
      // in modern browsers (and the Tauri WebView).
      const from = customFrom ? new Date(customFrom).getTime() : null;
      const to = customTo ? new Date(customTo).getTime() : null;
      return [from, to];
    }
    return [null, null];
  }

  // The server-side filters (project, actor, time range, search) already
  // narrowed the rowset; we just expose `events` as `filtered` so the
  // table + CSV exporter keep their current callsite. Note the SQL
  // search matches operation OR detail; the previous JS pass also
  // matched against project_id / module_id / actor for the same query,
  // but those are now first-class filter inputs, so the loss is
  // intentional.
  const kindCounts = $derived(countByFamily(events));
  // The chosen kind is dropped once the results no longer hold it (not while
  // they are still being read: the list is empty then).
  $effect(() => {
    if (loading) return;
    const kept = keptFamily(filterKind, kindCounts);
    if (kept !== filterKind) filterKind = kept;
  });
  const filtered = $derived(
    filterKind ? events.filter((e) => classifyOperation(e.operation) === filterKind) : events,
  );
  const days = $derived(groupByDay(filtered));

  function dayHeading(ms: number): string {
    return new Date(ms).toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
  }
  function timeOnly(ms: number): string {
    return new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  // Render module column. Secrets carry a real `module_id` (sub-scope
  // for keychain key derivation), but it's not the user-meaningful
  // subject of the action — the secret key + scope already identify
  // what changed and live in the detail blob. The MODULE column is
  // reserved for module-install / module-license operations where the
  // module IS the subject. For everything else, render `—`. CSV export
  // keeps the raw `module_id` regardless.
  function moduleCell(e: AuditEvent): string {
    if (e.operation.startsWith('secret_')) return '—';
    return e.module_id ?? '—';
  }

  // Hide the column entirely when no row in the current view uses it
  // (every cell would render as `—`). Avoids the dead-column visual
  // noise on the common "secrets only" filter while keeping the column
  // for module-install / license / catalog operations.
  const showModuleCol = $derived(
    filtered.some((e) => moduleCell(e) !== '—')
  );

  /** RFC 4180-ish CSV cell escape: wrap in quotes, double inner quotes. */
  function csvCell(s: string | number | null | undefined): string {
    const raw = s == null ? '' : String(s);
    if (/[",\n\r]/.test(raw)) return `"${raw.replace(/"/g, '""')}"`;
    return raw;
  }

  function exportCsv() {
    const header = ['timestamp_iso', 'timestamp_ms', 'operation', 'actor', 'project_id', 'project_name', 'module_id', 'detail'];
    const lines = [header.join(',')];
    for (const e of filtered) {
      lines.push([
        csvCell(new Date(e.created_at).toISOString()),
        csvCell(e.created_at),
        csvCell(e.operation),
        csvCell(e.actor),
        csvCell(e.project_id),
        csvCell(projectName(e.project_id)),
        csvCell(e.module_id),
        csvCell(e.detail),
      ].join(','));
    }
    const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    const ts = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
    a.download = `audit-log-${ts}.csv`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }
</script>

<svelte:head>
  <title>Audit — VCT Launcher</title>
</svelte:head>

<div class="page">
  <header class="page-header">
    <ScopeTitle page="Audit log" subject={scopeSubject(scope, $selectedProject?.name)} />
    <p class="lede">
      Read-only history of every state-changing action. Stored locally in <code>~/.vct/launcher.db</code>.
    </p>
  </header>

  <div class="scope-row">
    <ScopeSwitch
      project={$selectedProject}
      total={allProjects.length}
      value={scope}
      onchange={changeScope}
    />
  </div>

  {#if inTauri && !$selectedProject}
    <NoProjectBanner section="only its changes" />
  {/if}

  <p class="scope-note">
    {#if scope === 'project'}
      Only changes made in {$selectedProject?.name}.
    {:else if allFilter === 'all'}
      Changes in every project, plus the ones that belong to no single project.
    {:else}
      Only {allFilter === SENTINEL_SHARED ? 'shared' : 'global'} changes, which belong to no single project.
    {/if}
  </p>

  <details class="intro">
    <summary><span aria-hidden="true">ℹ</span> <b>What is this page for?</b> <span class="intro-short">A read-only record of what changed, when, and by whom.</span></summary>
    <div class="intro-body">
      <p>
        Every state-changing action across your projects is logged here automatically: project
        create / rename / delete, secret rotations, license events, module installs, KG /
        codegraph access changes, hook + agent toggles. You can't change settings from here
        (use Settings → Secrets, /project/&lt;id&gt;, etc. for that).
      </p>
      <p>Most users won't need this tab. It's useful when:</p>
      <ul>
        <li>You're a freelance consultant proving to a client what changed in their project (export to CSV)</li>
        <li>Something broke after a configuration change and you want to see when/by whom</li>
        <li>You need a SOC2-style audit deliverable (NDA-bound consultant work, compliance)</li>
      </ul>
      <p>
        Tip: switch between this project and all projects, filter by actor, by date range, or search inside the operation/detail; the
        chips narrow the list to one kind of action. Hit Export CSV to send to a client. Full schema
        and operation list:
        <a href="https://github.com/VibeCoded-Tools/orchestrator/blob/main/launcher/docs/AUDIT.md" target="_blank" rel="noopener">docs/AUDIT.md</a>.
      </p>
    </div>
  </details>

  <div class="controls">
    {#if scope === 'all'}
      <div class="show-filter">
        <span>Show:</span>
        <div class="dd-shell">
          <Dropdown
            options={AUDIT_ALL_FILTERS}
            value={allFilter}
            ariaLabel="Which changes to show"
            onChange={(v: string) => { allFilter = v as AuditAllFilter; }}
          />
        </div>
      </div>
    {/if}
    <div class="range-pills" role="group" aria-label="Time range">
      <span class="range-label">When:</span>
      {#each [['24h', '24h'], ['7d', '7d'], ['30d', '30d'], ['all', 'All'], ['custom', 'Custom']] as [val, label]}
        <button
          type="button"
          class="range-pill"
          class:range-pill-active={filterRange === val}
          onclick={() => { filterRange = val as RangeKey; scheduleReload(true); }}
        >{label}</button>
      {/each}
    </div>
    {#if filterRange === 'custom'}
      <label class="custom-range">
        <span>From:</span>
        <input type="datetime-local" bind:value={customFrom} onchange={() => scheduleReload(true)} />
      </label>
      <label class="custom-range">
        <span>To:</span>
        <input type="datetime-local" bind:value={customTo} onchange={() => scheduleReload(true)} />
      </label>
    {/if}
    <label class="actor">
      <span>Actor:</span>
      <input
        type="text"
        bind:value={filterActor}
        placeholder="username"
        oninput={() => scheduleReload()}
      />
    </label>
    <label class="search">
      <span>Search:</span>
      <input
        type="text"
        bind:value={filterText}
        placeholder="operation, detail…"
        oninput={() => scheduleReload()}
      />
    </label>
    <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={load} disabled={loading}>
      {loading ? 'Loading…' : 'Refresh'}
    </button>
    <button
      class="btn-3d btn-3d-ghost btn-3d-sm"
      onclick={exportCsv}
      disabled={filtered.length === 0}
      title="Export the currently filtered table as CSV"
    >
      Export CSV ({filtered.length})
    </button>
    <div class="seg" role="group" aria-label="View">
      <button type="button" class:on={view === 'timeline'} aria-pressed={view === 'timeline'} onclick={() => (view = 'timeline')}>Timeline</button>
      <button type="button" class:on={view === 'table'} aria-pressed={view === 'table'} onclick={() => (view = 'table')}>Table</button>
    </div>
  </div>

  {#if kindCounts.length > 0}
    <div class="chips" role="group" aria-label="Kind of action">
      <button type="button" class="chip" class:on={filterKind === null} aria-pressed={filterKind === null} onclick={() => (filterKind = null)}>
        All <b>{events.length}</b>
      </button>
      {#each kindCounts as k (k.id)}
        <button
          type="button"
          class="chip"
          class:on={filterKind === k.id}
          aria-pressed={filterKind === k.id}
          onclick={() => (filterKind = filterKind === k.id ? null : k.id)}
        >
          <span style:color={k.color} aria-hidden="true">{k.icon}</span>{k.label} <b>{k.count}</b>
        </button>
      {/each}
    </div>
  {/if}

  {#if !inTauri}
    <p class="note">
      Audit log requires the Tauri desktop runtime. In browser preview the
      table will be empty.
    </p>
  {/if}

  {#if error}
    <LoadError what="the audit log" message={error} busy={loading} onRetry={() => void load()} />
  {:else if events.length >= AUDIT_MAX_ROWS}
    <p class="scope-note" role="status">
      Only the newest {AUDIT_MAX_ROWS.toLocaleString()} changes are listed, counted and exported. Choose a shorter time
      range to see older ones.
    </p>
  {/if}

  {#if view === 'timeline'}
    {#if !loading && !error && filtered.length === 0}
      <p class="tl-empty">No audit events match the current filter.</p>
    {:else}
      <div class="tl">
        {#each days as d (d.key)}
          <h4>{dayHeading(d.firstMs)}</h4>
          {#each d.events as e (e.id)}
            {@const fam = familyInfo(classifyOperation(e.operation))}
            {@const pc = projectCell(e.project_id)}
            {@const mod = moduleCell(e)}
            <div class="ev" style:--c={fam.color}>
              <div class="ic" title={fam.label} aria-hidden="true">{fam.icon}</div>
              <div class="bd">
                <div class="ev-top">
                  <code>{e.operation}</code>
                  {#if pc.chip !== 'none'}<span class="scope-chip scope-{pc.chip}">{pc.label}</span>{/if}
                  {#if mod !== '—'}<span class="mod-chip">{mod}</span>{/if}
                </div>
                <small title={e.detail}>{detailSummary(e.detail)} · by {e.actor ?? 'unknown'}</small>
              </div>
              <time class="tm" datetime={new Date(e.created_at).toISOString()} title={fmtTime(e.created_at)}>{timeOnly(e.created_at)}</time>
            </div>
          {/each}
        {/each}
      </div>
    {/if}
  {:else}
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th class="col-time">Time</th>
          <th class="col-op">Operation</th>
          <th class="col-actor">Actor</th>
          <th class="col-project">Project</th>
          {#if showModuleCol}<th class="col-module">Module</th>{/if}
          <th>Detail</th>
        </tr>
      </thead>
      <tbody>
        {#each filtered as e (e.id)}
          {@const pc = projectCell(e.project_id)}
          <tr>
            <td class="col-time">{fmtTime(e.created_at)}</td>
            <td class="col-op"><code>{e.operation}</code></td>
            <td class="col-actor"><code>{e.actor ?? 'unknown'}</code></td>
            <td class="col-project">
              {#if pc.chip === 'global' || pc.chip === 'shared'}
                <span class="scope-chip scope-{pc.chip}">{pc.label}</span>
              {:else}
                {pc.label}
              {/if}
            </td>
            {#if showModuleCol}<td class="col-module">{moduleCell(e)}</td>{/if}
            <td class="col-detail" title={e.detail}>{detailSummary(e.detail)}</td>
          </tr>
        {/each}
        {#if !loading && !error && filtered.length === 0}
          <tr>
            <td colspan={showModuleCol ? 6 : 5} class="empty">No audit events match the current filter.</td>
          </tr>
        {/if}
      </tbody>
    </table>
  </div>
  {/if}
</div>

<style>
  .page {
    padding: 24px 28px 60px;
  }

  .page-header {
    margin-bottom: 18px;
  }

  .scope-row {
    display: flex;
    margin-bottom: 10px;
  }
  .scope-note {
    margin: 0 0 14px;
    font-size: 13px;
    color: var(--color-mid);
    overflow-wrap: anywhere;
  }
  .lede {
    margin-top: 4px;
    font-size: 13px;
    color: var(--color-mid);
  }

  .lede code {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    font-size: 12px;
  }

  .intro {
    margin: 0 0 16px;
    padding: 0 14px;
    background: rgba(79, 168, 255, 0.07);
    border: 1px solid rgba(79, 168, 255, 0.3);
    border-radius: 10px;
    font-size: 13px;
  }
  .intro summary {
    cursor: pointer;
    padding: 10px 0;
    color: #cfe3ff;
    list-style: none;
    display: flex;
    gap: 8px;
    align-items: center;
  }
  .intro summary::-webkit-details-marker { display: none; }
  .intro summary::after { content: '▸'; margin-left: auto; color: var(--color-mid); }
  .intro[open] summary::after { content: '▾'; }
  .intro summary:focus-visible { outline: 2px solid rgba(141, 180, 255, 0.7); outline-offset: 2px; border-radius: 4px; }
  .intro-short { color: var(--color-mid); }
  .intro-body { padding: 0 0 12px; color: var(--color-mid); line-height: 1.55; }
  .intro-body p { margin: 0 0 8px; }
  .intro-body ul { margin: 0 0 8px; padding-left: 20px; font-size: 12.5px; list-style: disc; }
  .intro-body a { color: var(--color-teal); }

  .seg {
    display: inline-flex;
    border: 1px solid rgba(255, 255, 255, 0.1);
    border-radius: 8px;
    overflow: hidden;
  }
  .seg button {
    padding: 5px 12px;
    background: transparent;
    border: none;
    color: var(--color-mid);
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
  }
  .seg button.on {
    background: rgba(0, 191, 166, 0.16);
    color: var(--color-teal);
  }

  .chips {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin: 0 0 16px;
  }
  .chip {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 11px;
    border-radius: 999px;
    border: 1px solid rgba(255, 255, 255, 0.1);
    background: rgba(255, 255, 255, 0.03);
    color: var(--color-mid);
    font-size: 12px;
    cursor: pointer;
  }
  .chip b { color: var(--color-text); font-weight: 700; }
  .chip.on {
    border-color: rgba(0, 191, 166, 0.55);
    background: rgba(0, 191, 166, 0.12);
    color: var(--color-text);
  }

  .tl {
    position: relative;
    margin-left: 8px;
    padding-left: 22px;
    border-left: 2px solid rgba(255, 255, 255, 0.08);
  }
  .tl h4 {
    margin: 18px 0 8px -22px;
    padding-left: 22px;
    font-size: 11px;
    letter-spacing: 0.1em;
    text-transform: uppercase;
    color: #c9bcff;
  }
  .tl h4:first-child { margin-top: 4px; }
  .ev {
    position: relative;
    display: grid;
    grid-template-columns: 30px 1fr auto;
    gap: 12px;
    align-items: start;
    padding: 10px 12px;
    margin-bottom: 8px;
    border: 1px solid rgba(255, 255, 255, 0.06);
    border-left: 3px solid var(--c);
    border-radius: 10px;
    background: rgba(255, 255, 255, 0.025);
  }
  .ic {
    width: 30px;
    height: 30px;
    border-radius: 50%;
    display: grid;
    place-items: center;
    font-size: 13px;
    color: var(--c);
    background: color-mix(in srgb, var(--c) 16%, transparent);
  }
  .bd { min-width: 0; }
  .ev-top { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .ev code {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    font-size: 12px;
    color: var(--color-teal);
  }
  .ev small {
    display: block;
    margin-top: 3px;
    color: var(--color-mid);
    font-size: 11.5px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .mod-chip {
    font-size: 10.5px;
    padding: 1px 8px;
    border-radius: 999px;
    color: #8db4ff;
    border: 1px solid rgba(79, 168, 255, 0.4);
  }
  .tm {
    font-size: 11.5px;
    color: var(--color-muted);
    white-space: nowrap;
  }
  .tl-empty {
    text-align: center;
    padding: 28px 12px;
    color: var(--color-muted);
    font-size: 12px;
  }

  .controls {
    display: flex;
    align-items: center;
    gap: 14px;
    flex-wrap: wrap;
    margin-bottom: 16px;
    padding: 12px 14px;
    background: rgba(255, 255, 255, 0.03);
    border: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 12px;
  }
  .controls label,
  .show-filter {
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: 12px;
    color: var(--color-mid);
  }
  .controls input {
    padding: 5px 8px;
    background: rgba(255, 255, 255, 0.05);
    border: 1px solid rgba(255, 255, 255, 0.1);
    border-radius: 6px;
    color: var(--color-text);
    font-size: 12px;
  }
  .dd-shell { min-width: 180px; }
  .controls .search {
    flex: 1;
    min-width: 220px;
  }
  .controls .search input {
    flex: 1;
  }
  .range-pills {
    display: flex; align-items: center; gap: 4px; flex-wrap: wrap;
  }
  .range-label {
    font-size: 12px; color: var(--color-mid); margin-right: 4px;
  }
  .range-pill {
    padding: 4px 10px;
    background: rgba(255,255,255,0.04);
    border: 1px solid rgba(255,255,255,0.08);
    border-radius: 999px;
    color: var(--color-mid);
    font-size: 11px; font-weight: 600;
    cursor: pointer;
    transition: all 0.12s ease;
  }
  .range-pill:hover {
    background: rgba(255,255,255,0.08);
    color: var(--color-text);
  }
  .range-pill-active {
    background: rgba(0, 191, 166, 0.16);
    border-color: rgba(0, 191, 166, 0.5);
    color: var(--color-teal);
  }
  .custom-range {
    display: flex; align-items: center; gap: 4px;
  }
  .custom-range input[type="datetime-local"] {
    padding: 4px 6px;
    background: rgba(255,255,255,0.05);
    border: 1px solid rgba(255,255,255,0.1);
    border-radius: 6px;
    color: var(--color-text);
    font-size: 11px;
    color-scheme: dark;
  }
  .actor input {
    width: 130px;
  }

  .note {
    margin: 8px 0 12px;
    font-size: 12px;
    color: #ffb066;
    padding: 8px 12px;
    background: rgba(255, 159, 64, 0.08);
    border: 1px solid rgba(255, 159, 64, 0.2);
    border-radius: 8px;
  }
  .error {
    margin: 8px 0 12px;
    font-size: 12px;
    color: var(--color-pink);
    padding: 8px 12px;
    background: rgba(255, 79, 160, 0.08);
    border: 1px solid rgba(255, 79, 160, 0.2);
    border-radius: 8px;
  }

  .table-wrap {
    overflow-x: auto;
    background: rgba(255, 255, 255, 0.02);
    border: 1px solid rgba(255, 255, 255, 0.05);
    border-radius: 10px;
  }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 12px;
  }
  th, td {
    text-align: left;
    padding: 8px 10px;
    border-bottom: 1px solid rgba(255, 255, 255, 0.04);
    vertical-align: top;
  }
  th {
    font-size: 10px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.6px;
    color: var(--color-muted);
    background: rgba(255, 255, 255, 0.03);
  }
  td {
    color: var(--color-mid);
  }
  td code {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    font-size: 11px;
    color: var(--color-teal);
  }
  .col-time {
    white-space: nowrap;
    width: 170px;
    color: var(--color-muted);
  }
  .col-op {
    width: 200px;
  }
  .col-actor {
    width: 120px;
    white-space: nowrap;
  }
  .col-actor code {
    color: var(--color-purple, #c4b3ff);
  }
  .col-project, .col-module {
    width: 140px;
    color: var(--color-text);
  }
  .scope-chip {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 10px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.6px;
    line-height: 1.4;
  }
  .scope-project {
    color: var(--color-text);
    border: 1px solid rgba(255, 255, 255, 0.14);
    text-transform: none;
    letter-spacing: 0;
    font-weight: 600;
  }
  .scope-global {
    background: rgba(196, 179, 255, 0.14);
    color: #c4b3ff;
    border: 1px solid rgba(196, 179, 255, 0.35);
  }
  .scope-shared {
    background: rgba(0, 191, 166, 0.14);
    color: var(--color-teal);
    border: 1px solid rgba(0, 191, 166, 0.4);
  }
  .col-detail {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    font-size: 11px;
    color: var(--color-muted);
    /* Long JSON details (e.g. a Windows folder_path with doubled
       backslashes) previously used `word-break: break-all`, which wrapped
       into a tall multi-line cell and — because every other column is
       `vertical-align: top` — left those columns stranded at the top-left
       while the detail sprawled down the row. Clamp the column to a single
       truncated line instead; the full value is still available via the
       cell's `title` tooltip on hover. */
    max-width: 520px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  td.empty {
    text-align: center;
    padding: 28px 12px;
    color: var(--color-muted);
  }
</style>
