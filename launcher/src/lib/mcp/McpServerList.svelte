<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // The one list of MCP servers of a project, with an on/off switch each:
  // /mcp ("This project") and the project page's MCP servers tab both render
  // it. State and rules: `project-mcp.ts`.
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import {
    loadProjectMcp,
    setProjectMcp,
    type ProjectMcpRow,
  } from '$lib/mcp/project-mcp';

  interface Props {
    projectId: string;
    projectName: string;
    /** Show the servers of the whole computer ("All projects"). */
    onShowAll: () => void;
  }

  let { projectId, projectName, onShowAll }: Props = $props();

  let rows = $state<ProjectMcpRow[]>([]);
  let loading = $state(true);
  let error = $state<string | null>(null);
  let busy = $state<string | null>(null);

  const ORIGIN = { computer: 'this computer', project: 'this project', vco: 'VCO' } as const;

  // Two project switches can overlap: only the answer for the project on
  // screen may land.
  let request = 0;
  async function load(id: string) {
    const mine = ++request;
    try {
      const next = await loadProjectMcp(id);
      if (mine !== request) return;
      rows = next;
      error = null;
    } catch (e) {
      if (mine !== request) return;
      rows = [];
      error = e instanceof Error ? e.message : String(e);
    } finally {
      if (mine === request) loading = false;
    }
  }

  $effect(() => {
    const id = projectId;
    rows = [];
    loading = true;
    void load(id);
  });

  // Every action re-reads the list, also after a failure: the switch shows
  // what Claude Code will do, not what was clicked.
  async function toggleMcp(row: ProjectMcpRow, enabled: boolean) {
    const id = projectId;
    busy = row.id;
    try {
      await setProjectMcp(id, row, enabled);
    } catch (e) {
      toast.error(e);
    } finally {
      if (id === projectId) await load(id);
      busy = null;
    }
  }

  // Put the switch back until the re-read says it moved: after a failed write
  // the state is unchanged, so Svelte would leave the clicked position.
  function onSwitch(input: HTMLInputElement, row: ProjectMcpRow) {
    const next = input.checked;
    input.checked = !next;
    void toggleMcp(row, next);
  }

  // User-added rows only, confirm-gated, THIS project's row only. The row
  // comes back on the next re-scan if the entry is still declared.
  async function unregisterMcp(row: ProjectMcpRow) {
    const sure = confirm(
      `Remove the "${row.id}" registration from this project's MCP list? ` +
        'This removes the launcher row for THIS project only — other projects are ' +
        'not affected and nothing is deleted from your settings files; the next ' +
        're-scan re-adds the entry if it is still declared there.',
    );
    if (!sure) return;
    const id = projectId;
    busy = row.id;
    try {
      await invoke('unregister_project_mcp_server', { projectId: id, mcpName: row.id });
      toast.success(`Unregistered ${row.id} from this project`);
    } catch (e) {
      toast.error(e);
    } finally {
      if (id === projectId) await load(id);
      busy = null;
    }
  }
</script>

{#if loading}
  <p class="ml-empty">Loading…</p>
{:else if error}
  <div class="ml-empty" role="alert">
    <p>Could not read the MCP servers of {projectName}: {error}</p>
    <button class="ml-btn" onclick={() => void load(projectId)}>Try again</button>
  </div>
{:else if rows.length === 0}
  <div class="ml-empty">
    <p>{projectName} has no MCP servers.</p>
    <button class="ml-btn" onclick={onShowAll}>Add one for all projects</button>
  </div>
{:else}
  <ul class="ml-list">
    {#each rows as row (row.id)}
      <li class="ml-row" class:off={row.state !== 'on'} data-mcp={row.id} data-state={row.state}>
        <div class="ml-main">
          <div class="ml-head">
            <strong>{row.name}</strong>
            {#if row.name !== row.id}<code>{row.id}</code>{/if}
            <span class="ml-pill" title={row.declaredIn ? `Declared in ${row.declaredIn}` : undefined}>
              {ORIGIN[row.origin]}
            </span>
          </div>
          {#if row.description}<small>{row.description}</small>{/if}
          {#if row.command}<small class="ml-cmd" title={row.command}>{row.command}</small>{/if}
          {#if row.declaredIn === '.mcp.json'}
            <small>Declared in this project's .mcp.json: Claude Code applies its own project rules to it.</small>
          {/if}
          {#if row.retiredNote}
            <small class="ml-warn">{row.retiredNote}</small>
          {/if}
          {#if row.changedOutside && row.state !== 'off-all'}
            <small class="ml-warn">
              {row.state === 'on'
                ? 'Turned on outside the launcher. Changing another server here turns it off again.'
                : 'Turned off outside the launcher. Changing another server here turns it on again.'}
            </small>
          {/if}
        </div>
        <div class="ml-actions">
          {#if row.canUnregister}
            <button
              class="ml-btn"
              onclick={() => unregisterMcp(row)}
              disabled={busy !== null}
              aria-label={`Unregister ${row.name} from ${projectName}`}
              title="Remove this project's registry row for this server (asks first)"
            >Unregister</button>
          {/if}
          {#if row.state === 'off-all'}
            <span class="ml-pill">Off for all projects</span>
            <button class="ml-btn" onclick={onShowAll} aria-label={`Change ${row.name} for all projects`}>
              Change
            </button>
          {:else}
            <label class="ml-switch">
              <input
                type="checkbox"
                role="switch"
                checked={row.state === 'on'}
                disabled={busy !== null}
                onchange={(e) => onSwitch(e.currentTarget, row)}
                aria-label={`${row.name} in ${projectName}`}
              />
              <span>{row.state === 'on' ? 'On' : 'Off'} in {projectName}</span>
            </label>
          {/if}
        </div>
      </li>
    {/each}
  </ul>
{/if}

<style>
  .ml-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
  .ml-row {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px 16px;
    padding: 10px 12px;
    border: 1px solid var(--color-border); border-radius: 10px;
    background: rgba(255,255,255,0.03);
  }
  .ml-main { flex: 1 1 260px; min-width: 0; display: flex; flex-direction: column; gap: 3px; }
  .ml-row.off .ml-head { opacity: 0.75; }
  .ml-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; }
  .ml-head strong { font-size: 13.5px; overflow-wrap: anywhere; }
  .ml-head code { font-family: ui-monospace, monospace; font-size: 11px; color: var(--color-mid); overflow-wrap: anywhere; }
  .ml-main small { font-size: 12px; line-height: 1.4; color: var(--color-mid); overflow-wrap: anywhere; }
  .ml-main .ml-cmd { font-family: ui-monospace, monospace; font-size: 11px; }
  .ml-main .ml-warn { color: #ffb066; }
  .ml-pill {
    font-size: 10.5px; padding: 2px 8px; border-radius: 8px;
    background: rgba(255,255,255,0.07); color: #c8cfe6;
  }
  .ml-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
  .ml-switch { display: inline-flex; align-items: center; gap: 8px; min-height: 32px; font-size: 12.5px; cursor: pointer; overflow-wrap: anywhere; }
  .ml-switch input { width: 18px; height: 18px; flex-shrink: 0; accent-color: var(--color-teal); }
  .ml-btn {
    padding: 6px 12px; border-radius: 8px; cursor: pointer; font-size: 12px; font-weight: 500;
    border: 1px solid rgba(255,255,255,0.12); background: rgba(255,255,255,0.05); color: inherit;
  }
  .ml-btn:hover:not(:disabled) { background: rgba(255,255,255,0.1); }
  .ml-btn:disabled { opacity: 0.5; cursor: default; }
  .ml-btn:focus-visible, .ml-switch input:focus-visible { outline: 2px solid var(--color-teal); outline-offset: 2px; }
  .ml-empty { padding: 32px 16px; text-align: center; color: var(--color-mid); overflow-wrap: anywhere; }
</style>
