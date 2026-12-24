<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "This project: my-shop | All projects (3)" (approved GUI mockup,
  // 2026-12-23). The rule behind it lives in `$lib/scope`. Without a selected
  // project the first button is disabled and says what to do.
  import { projectColor } from '$lib/project-color';
  import type { Scope } from '$lib/scope';

  interface Props {
    /** The project selected in the top bar. */
    project: { id: string; name: string } | null;
    /** How many projects "All projects" covers; omit it where the second
     *  view is not a list of projects. */
    total?: number | null;
    value: Scope;
    onchange: (scope: Scope) => void;
  }

  let { project, total = null, value, onchange }: Props = $props();

  function pick(scope: Scope) {
    if (scope !== value) onchange(scope);
  }
</script>

<div class="scope" role="group" aria-label="Which projects to show">
  <button
    type="button"
    data-scope="project"
    aria-pressed={value === 'project'}
    disabled={!project}
    onclick={() => pick('project')}
  >
    {#if value === 'project'}<span class="tick" aria-hidden="true">✓</span>{/if}
    {#if project}
      <span class="dot" style:background={projectColor(project.id)} aria-hidden="true"></span>
      <span>This project: <b>{project.name}</b></span>
    {:else}
      <span>This project: select one in the top bar</span>
    {/if}
  </button>
  <button
    type="button"
    data-scope="all"
    aria-pressed={value === 'all'}
    onclick={() => pick('all')}
  >
    {#if value === 'all'}<span class="tick" aria-hidden="true">✓</span>{/if}
    <span>All projects{#if total !== null}{' '}<b>({total})</b>{/if}</span>
  </button>
</div>

<style>
  .scope {
    display: inline-flex;
    flex-wrap: wrap;
    align-self: flex-start;
    gap: 4px;
    padding: 4px;
    max-width: 100%;
    border-radius: 14px;
    border: 1px solid rgba(255, 255, 255, 0.16);
    background: rgba(0, 0, 0, 0.3);
  }
  button {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
    min-height: 44px;
    padding: 8px 16px;
    border: 1.5px solid transparent;
    border-radius: 10px;
    background: none;
    color: var(--color-mid);
    font: inherit;
    font-size: 14px;
    font-weight: 600;
    text-align: left;
    cursor: pointer;
  }
  button:hover:not(:disabled) {
    color: var(--color-text);
    background: rgba(255, 255, 255, 0.05);
  }
  button[aria-pressed='true'] {
    color: var(--color-text);
    background: rgba(var(--color-teal-rgb), 0.16);
    border-color: var(--color-teal);
  }
  button:disabled {
    cursor: not-allowed;
    opacity: 0.6;
  }
  button:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 1px;
  }
  .tick {
    color: var(--color-teal);
    font-weight: 800;
  }
  .dot {
    width: 9px;
    height: 9px;
    flex-shrink: 0;
    border-radius: 50%;
  }
  b {
    font-weight: 800;
    overflow-wrap: anywhere;
  }
</style>
