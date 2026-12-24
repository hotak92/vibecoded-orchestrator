<script lang="ts">
  // SPDX-License-Identifier: AGPL-3.0-or-later
  //
  // The project page's MCP servers tab: the same list /mcp shows under "This
  // project" (`McpServerList`), so a server has one state everywhere. It
  // holds both the servers of this computer and those the project declares.
  import { goto } from '$app/navigation';
  import McpServerList from '$lib/mcp/McpServerList.svelte';
  import { projects } from '$lib/stores/projects';

  let { projectId }: { projectId: string } = $props();

  const projectName = $derived(
    $projects.projects.find((p) => p.id === projectId)?.name ?? 'this project',
  );
</script>

<section class="ps-tab">
  <h3>MCP servers</h3>
  <p class="ps-mcp-hint">
    Which servers Claude can use when it works in {projectName}. Off is saved in
    <code>~/.claude.json</code>
    (<code>projects[&lt;this project&gt;].disabledMcpServers</code>), the list Claude Code reads.
  </p>
  <McpServerList {projectId} {projectName} onShowAll={() => void goto('/mcp?view=all')} />
</section>

<style>
  .ps-tab { padding: 16px; }
  .ps-tab h3 { font-size: 16px; margin: 0 0 8px; }
  .ps-mcp-hint { font-size: 12px; color: var(--color-mid); margin: 0 0 14px; line-height: 1.5; overflow-wrap: anywhere; }
  .ps-mcp-hint code { font-family: ui-monospace, monospace; font-size: 11px; background: rgba(255,255,255,0.05); padding: 0 4px; border-radius: 2px; }
</style>
