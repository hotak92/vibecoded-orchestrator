<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "All projects" on the Modules page (approved GUI mockup, 2026-12-23):
  // one row per module that names the projects it is on in. Read-only: a
  // module is installed or switched in a project, one click away.
  import { projectColor } from '$lib/project-color';
  import { resolveModuleUsage, type ProjectModuleReads } from '$lib/module-per-project-display';
  import type { ModuleCatalogEntry } from '$lib/types/launcher';

  interface Props {
    modules: ModuleCatalogEntry[];
    projects: { id: string; name: string }[];
    /** What each project has, by project id; null = not read yet. */
    reads: Record<string, ProjectModuleReads> | null;
    onopen: (projectId: string) => void;
  }

  let { modules, projects, reads, onopen }: Props = $props();
</script>

<ul class="rows" aria-busy={reads === null}>
  {#each modules as m (m.id)}
    <li data-module={m.id}>
      <div class="name">
        <h2>{m.name}</h2>
        <p class="meta">v{m.version} · {m.category}</p>
      </div>
      <div class="where">
        {#if reads === null}
          <p>Checking your projects…</p>
        {:else}
          {@const usage = resolveModuleUsage(m, projects, reads)}
          <p>
            {usage.summary}
            {#if usage.onNowhere}<b>On in:</b> no project.{/if}
          </p>
          {#if usage.lockReason}<p>{usage.lockReason}</p>{/if}
          {#each usage.groups as g (g.state)}
            <div class="group" role="group" aria-label="{g.label}: {m.name}">
              <span class="label">{g.label}:</span>
              {#each g.projects as p (p.id)}
                <button type="button" class="open {g.state}" onclick={() => onopen(p.id)}>
                  <span class="dot" style:background={projectColor(p.id)} aria-hidden="true"></span>
                  <span>Open {p.name}</span>
                </button>
              {/each}
            </div>
          {/each}
        {/if}
        {#if m.catalog_warning}<p class="warning">{m.catalog_warning}</p>{/if}
      </div>
    </li>
  {/each}
</ul>

<style>
  .rows {
    list-style: none;
    margin: 0;
    padding: 0;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    background: rgba(255, 255, 255, 0.02);
  }
  li {
    display: grid;
    grid-template-columns: minmax(180px, 280px) minmax(0, 1fr);
    gap: 6px 20px;
    padding: 14px 16px;
  }
  li + li {
    border-top: 1px solid var(--color-border);
  }
  @media (max-width: 760px) {
    li {
      grid-template-columns: minmax(0, 1fr);
    }
  }
  h2 {
    margin: 0;
    font-size: 14px;
    font-weight: 700;
    color: var(--color-text);
    overflow-wrap: anywhere;
  }
  p {
    margin: 0;
    font-size: 13px;
    line-height: 1.5;
    color: var(--color-mid);
    overflow-wrap: anywhere;
  }
  .meta {
    font-size: 11.5px;
  }
  b,
  .label {
    font-weight: 700;
    color: var(--color-text);
  }
  .where {
    display: flex;
    flex-direction: column;
    gap: 8px;
    min-width: 0;
  }
  .group {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    font-size: 13px;
  }
  .open {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    min-width: 0;
    max-width: 100%;
    min-height: 32px;
    padding: 4px 12px;
    border: 1px solid var(--color-border);
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.04);
    color: var(--color-mid);
    font: inherit;
    font-size: 12px;
    font-weight: 600;
    text-align: left;
    overflow-wrap: anywhere;
    cursor: pointer;
  }
  .open.on {
    color: var(--color-teal);
    border-color: rgba(var(--color-teal-rgb), 0.4);
    background: rgba(var(--color-teal-rgb), 0.12);
  }
  .open.broken {
    color: #ff8a8a;
    border-color: rgba(255, 138, 138, 0.4);
  }
  .open:hover {
    color: var(--color-text);
    border-color: var(--color-teal);
  }
  .open:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 1px;
  }
  .dot {
    width: 8px;
    height: 8px;
    flex-shrink: 0;
    border-radius: 50%;
  }
  .warning {
    color: #ffb066;
  }
</style>
