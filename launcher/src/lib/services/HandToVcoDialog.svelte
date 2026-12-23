<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "Let VCO manage it" confirmation (v0.2.97): the opt-in ownership
  // transfer of an adopted Weaviate/Ollama container, behind a confirmation
  // that names the data mount. Moved out of the Services page unchanged when
  // the page became a left-menu layout; the verb is the rows' one writer,
  // `runEndpointAction({ action: 'hand_to_vco' })`.
  import DialogRoot from '$lib/components/DialogRoot.svelte';
  import { toast } from '$lib/stores/toast';
  import {
    describeDataMount,
    isCoreService,
    parseDataMount,
    runEndpointAction,
    serviceLabel,
    type ServiceRuntimeState,
  } from '$lib/api/service_endpoints';

  interface Props {
    open?: boolean;
    /** The service the confirmation is about. */
    target: ServiceRuntimeState | null;
    /** Called after a successful hand-over (the page re-reads the status). */
    ondone: () => Promise<void> | void;
    /** Called with the failure text so the page banner can carry it too. */
    onerror?: (message: string) => void;
  }

  let { open = $bindable(false), target, ondone, onerror }: Props = $props();

  let busy = $state(false);

  async function confirmHandToVco() {
    if (!target || !isCoreService(target.name)) return;
    busy = true;
    try {
      await runEndpointAction({ action: 'hand_to_vco', service: target.name });
      open = false;
      await ondone();
    } catch (e) {
      onerror?.(String(e));
      // v0.2.106: the confirmation stays open on a failure, and the page
      // banner sits behind its backdrop — the toast layer renders above any
      // open modal (`top-layer-host.ts`), so the failure is seen.
      toast.error(`Handing the service to VCO failed: ${String(e)}`);
    } finally {
      busy = false;
    }
  }
</script>

<DialogRoot bind:open ariaLabelledBy="hand-to-vco-title" width="560px">
  {#snippet header()}
    <h2 id="hand-to-vco-title">Let VCO manage {target ? serviceLabel(target.name) : ''}?</h2>
  {/snippet}
  {#snippet body()}
    {#if target}
      {@const handMount = parseDataMount(target.endpoint?.data_mount_json)}
      <p>
        VCO will take over your container <code>{target.container_name}</code>: stop it,
        remove the container (never its data), and recreate it from VCO’s compose file with
        VCO’s settings — keeping the SAME data:
      </p>
      <p class="hand-mount"><code>{describeDataMount(handMount)}</code></p>
      <p class="muted">
        VCO checks the new container mounts exactly that data before it starts, and again
        after; on any mismatch it puts your original container back. From then on VCO
        starts, stops and heals it.
      </p>
    {/if}
  {/snippet}
  {#snippet footer()}
    <div class="actions">
      <button onclick={() => (open = false)} disabled={busy}>Cancel</button>
      <button class="primary" onclick={confirmHandToVco} disabled={busy || !target?.endpoint?.data_mount_json}>
        {busy ? 'Handing over…' : 'Let VCO manage it'}
      </button>
    </div>
  {/snippet}
</DialogRoot>

<style>
  .hand-mount {
    margin: 0.25rem 0 0.75rem;
  }
  .muted {
    color: var(--color-mid);
    font-size: 0.82rem;
  }
  .actions {
    display: flex;
    justify-content: flex-end;
    gap: 0.5rem;
  }
  button {
    padding: 0.4rem 0.9rem;
    border: 1px solid var(--color-border);
    border-radius: 8px;
    background: rgba(255, 255, 255, 0.06);
    color: inherit;
    cursor: pointer;
    font: inherit;
    font-size: 0.88rem;
  }
  button.primary {
    background: rgba(var(--color-teal-rgb), 0.16);
    border-color: rgba(var(--color-teal-rgb), 0.5);
    color: var(--color-teal);
  }
  button:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
</style>
