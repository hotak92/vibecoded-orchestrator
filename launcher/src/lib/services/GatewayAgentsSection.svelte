<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Model gateway — agent definitions and the per-project model-routing
  // guidance in CLAUDE.md. The routing-guidance list is read only here, so
  // its state lives here; it is (re)loaded when this section opens. The
  // agent-delivery verdict is the shared GatewayController's (the VS Code
  // panel's write can change it).
  import { onMount } from 'svelte';
  import {
    clearProjectRoutingGuidance,
    describeAgentDelivery,
    describeHeldVendors,
    describeRoutingGuidance,
    gatewayPanelReady,
    routingGuidance,
    routingGuidanceAll,
    setProjectRoutingGuidance,
    splitAgentIdProblems,
    type RoutingGuidanceState,
  } from '$lib/api/model_gateway';
  import { projects } from '$lib/stores/projects';
  import type { GatewayController } from './gateway-controller.svelte';

  let { ctl }: { ctl: GatewayController } = $props();

  const gwConfigured = $derived(gatewayPanelReady(ctl.gw));
  const agentDelivery = $derived(describeAgentDelivery(ctl.agentsGate));
  const heldVendors = $derived(describeHeldVendors(ctl.agentsGate));
  const idProblems = $derived(splitAgentIdProblems(ctl.agentsGate?.agent_id_problems));

  // Per-project CLAUDE.md routing-guidance state, keyed by project id — the
  // TRI-STATE the render follows (v0.2.101 G1): `null` = the Python gate
  // could not be asked for that project.
  let guidance = $state<Record<string, RoutingGuidanceState | null>>({});

  async function loadGuidanceFlags() {
    // ONE batched ask for every project (review S2): the machine signal is
    // per-machine, only the per-project row varies, so a single Python
    // spawn answers the whole list — the per-project loop this replaced
    // cost one sequential interpreter startup per project on every open.
    // The gate is the SAME one the CLAUDE.md render follows (one home,
    // Python); reading the `project_modules` row alone was the v0.2.101 G1
    // defect: no row is a tri-state ("follow the machine"), not "off".
    const next: Record<string, RoutingGuidanceState | null> = {};
    for (const p of $projects.projects) next[p.id] = null;
    try {
      const folders = [...new Set($projects.projects.map((p) => p.folder_path))];
      if (folders.length > 0) {
        const verdicts = await routingGuidanceAll(folders);
        for (const p of $projects.projects) {
          // Missing from the answer → stays null = "could not ask", per row.
          next[p.id] = verdicts[p.folder_path] ?? null;
        }
      }
    } catch {
      // The whole ask failed → every row keeps its "could not ask" line
      // and a disabled checkbox, rather than guessing a state the render
      // may contradict.
    }
    guidance = next;
  }

  /** Re-read the real verdict rather than synthesising one: the write
   *  re-rendered this project's CLAUDE.md, and the state below must say
   *  what that render actually did. */
  async function rereadGuidance(projectId: string, folder: string | undefined) {
    if (!folder) return;
    try {
      guidance = { ...guidance, [projectId]: await routingGuidance(folder) };
    } catch {
      guidance = { ...guidance, [projectId]: null };
    }
  }

  async function toggleGuidance(projectId: string, enabled: boolean) {
    const folder = $projects.projects.find((p) => p.id === projectId)?.folder_path;
    await ctl.gwAction(async () => {
      await setProjectRoutingGuidance(projectId, enabled);
      await rereadGuidance(projectId, folder);
      await ctl.refreshAgentsGate();
    });
  }

  async function clearGuidance(projectId: string) {
    // The way BACK to "follows the machine": delete the explicit row (the
    // generic module clear), then re-read the verdict the same way a toggle
    // does — the clear re-rendered the project's CLAUDE.md too.
    const folder = $projects.projects.find((p) => p.id === projectId)?.folder_path;
    await ctl.gwAction(async () => {
      await clearProjectRoutingGuidance(projectId);
      await rereadGuidance(projectId, folder);
      await ctl.refreshAgentsGate();
    });
  }

  onMount(async () => {
    // The per-project list needs the project rows; load them in case this
    // page was the entry point.
    await projects.load();
    await loadGuidanceFlags();
  });
</script>

<section data-testid="gateway-agents">
  <h2 class="sec-title">Agents and routing guidance</h2>
  <p class="sec-sub">
    Gateway agent definitions, and the model-routing section in each project's
    <code>CLAUDE.md</code>.
  </p>

  {#if ctl.gwError}
    <div class="banner error">{ctl.gwError}</div>
  {/if}

  <!-- Gateway agent definitions (v0.2.100, AD-7) -->
  {#if agentDelivery}
    <p class="gw-detail" data-testid="gw-agent-delivery">
      <strong>{agentDelivery.label}</strong> — {agentDelivery.detail}
    </p>
  {:else if ctl.agentsGateError}
    <p class="muted small">Agent definitions: could not ask ({ctl.agentsGateError}).</p>
  {/if}
  {#if heldVendors}
    <p class="gw-detail" data-testid="gw-agent-held-vendors">
      <strong>{heldVendors.label}</strong> — {heldVendors.detail}
    </p>
  {/if}
  {#if idProblems.unknown.length}
    <div class="banner warn" data-testid="gw-agent-id-problems">
      These agent definitions name a gateway model id the gateway does not know, so dispatching
      them fails:
      <ul>
        {#each idProblems.unknown as pr}
          <li>
            <code>{pr.path}</code>: <code>{pr.model}</code>{#if pr.suggestions.length}
              — did you mean <code>{pr.suggestions.join(' or ')}</code>?{/if}
          </li>
        {/each}
      </ul>
    </div>
  {/if}
  {#if idProblems.superseded.length}
    <div class="banner warn" data-testid="gw-agent-id-superseded">
      These agent definitions pin a model a newer one of its family replaces in the picker. They
      still work; edit the <code>model:</code> line to move them to the newest:
      <ul>
        {#each idProblems.superseded as pr}
          <li>
            <code>{pr.path}</code>: <code>{pr.model}</code> → <code>{pr.suggestions[0]}</code>
          </li>
        {/each}
      </ul>
    </div>
  {/if}

  {#if gwConfigured && $projects.projects.length > 0}
    <h3>Model-routing guidance in project CLAUDE.md</h3>
    <p class="muted small">
      Adds a model-routing section to a project's <code>CLAUDE.md</code> — which task classes to
      route to which model, and the rule that a model name must never be silently re-pointed. A
      project with no explicit choice here <strong>follows this machine</strong>: the section
      renders whenever the gateway is set up here, and stays hidden when it is not — a project on a
      machine with no gateway never reads advice about models it cannot reach. Switching a project
      on or off writes that project's explicit choice, which wins over the machine. Toggling
      re-renders only the VCO-managed region of that file; anything you wrote around it is
      untouched.
    </p>
    <p class="muted small">
      The gateway <strong>agent definitions</strong> (<code>@glm-implementer</code>,
      <code>@qwen-implementer</code> and the rest) do not depend on this switch: they follow this
      machine — delivered to every project on its next bundle update whenever the gateway is set up
      here and the panel points at it. A project switched ON here always receives them; one
      switched OFF has them removed. Each toggle runs that project's bundle update straight away.
    </p>
    <ul class="gw-projects">
      {#each $projects.projects as p}
        {@const g = guidance[p.id]}
        <li>
          <label class="gw-toggle">
            <input
              type="checkbox"
              checked={g?.mode === 'on'}
              indeterminate={g?.mode === 'follows_machine'}
              disabled={ctl.gwBusy || !g}
              onchange={(e) => toggleGuidance(p.id, e.currentTarget.checked)}
            />
            {p.name}
          </label>
          {#if g?.mode === 'follows_machine'}
            <span class="muted small" data-testid="gw-guidance-follows">
              {describeRoutingGuidance(g)}
            </span>
          {:else if g}
            <button
              class="gw-follow-btn"
              onclick={() => clearGuidance(p.id)}
              disabled={ctl.gwBusy}
              title="Delete this project's explicit choice — the machine decides again"
            >Follow this machine</button>
          {:else if !g}
            <span class="muted small">Could not ask the gate for this project.</span>
          {/if}
        </li>
      {/each}
    </ul>
  {:else if !gwConfigured}
    <p class="muted small">
      The per-project routing guidance appears here once the gateway has been started on this
      machine at least once.
    </p>
  {/if}
</section>
