<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts" module>
  import type { MovableService } from '$lib/api/service-endpoint-move';
  export interface MoveTarget {
    service: MovableService;
    label: string;
    port: number;
  }
</script>

<script lang="ts">
  // "Move to another port" for VCO's own services (v0.2.97, R7b F22). Moved
  // out of the Services page unchanged when the page became a left-menu
  // layout. The decisions live in `$lib/api/service-endpoint-move`
  // (vitest-pinned); this is markup and the one send.
  import DialogRoot from '$lib/components/DialogRoot.svelte';
  import {
    checkGrpcPort,
    checkMovePort,
    moveRequest,
    moveService,
    resultLines,
  } from '$lib/api/service-endpoint-move';

  interface Props {
    open?: boolean;
    target: MoveTarget | null;
    /** The page's status re-read, run after every attempt. */
    refresh: () => Promise<void> | void;
  }

  let { open = $bindable(false), target, refresh }: Props = $props();

  let movePort = $state('');
  let moveGrpc = $state('');
  let moveBusy = $state(false);
  let moveLines = $state<string[]>([]);
  let moveFailed = $state(false);
  const movePortError = $derived(target ? checkMovePort(movePort, target.port) : null);
  const moveGrpcError = $derived(target?.service === 'weaviate' ? checkGrpcPort(moveGrpc, movePort) : null);

  // A new target (the dialog opened for a service) starts from empty fields.
  let lastTarget: MoveTarget | null = null;
  $effect(() => {
    if (open && target !== lastTarget) {
      lastTarget = target;
      movePort = '';
      moveGrpc = '';
      moveLines = [];
      moveFailed = false;
    }
    if (!open) lastTarget = null;
  });

  async function confirmMove() {
    if (!target || movePortError || moveGrpcError) return;
    moveBusy = true;
    moveLines = [];
    moveFailed = false;
    try {
      const out = await moveService(moveRequest(target.service, movePort, moveGrpc));
      moveLines = resultLines(out.output);
    } catch (e) {
      moveFailed = true;
      moveLines = resultLines(String(e));
    } finally {
      moveBusy = false;
      await refresh();
    }
  }
</script>

<DialogRoot bind:open ariaLabelledBy="move-service-title" width="560px">
  {#snippet header()}
    <h2 id="move-service-title">Move {target?.label ?? ''} to another port</h2>
  {/snippet}
  {#snippet body()}
    {#if target}
      <p>
        VCO re-creates its {target.label} container on the new port with the SAME data, checks
        that it answers there, and puts it back on port {target.port} if it does not. Every
        project's settings and the MCP registration follow.
      </p>
      <label class="move-field">
        New port
        <input
          class:invalid={movePort !== '' && movePortError !== null}
          inputmode="numeric"
          bind:value={movePort}
          placeholder={String(target.port + 1)}
          disabled={moveBusy}
        />
      </label>
      {#if movePort !== '' && movePortError}
        <p class="field-error">{movePortError}</p>
      {/if}
      {#if target.service === 'weaviate'}
        <label class="move-field">
          gRPC port (optional — empty keeps its distance from the HTTP port)
          <input
            class:invalid={moveGrpcError !== null}
            inputmode="numeric"
            bind:value={moveGrpc}
            disabled={moveBusy}
          />
        </label>
        {#if moveGrpcError}
          <p class="field-error">{moveGrpcError}</p>
        {/if}
      {/if}
      {#if moveLines.length > 0}
        <div class="result {moveFailed ? 'error' : 'info'}">
          {#each moveLines as line, i (i)}
            <div>{line}</div>
          {/each}
        </div>
      {/if}
    {/if}
  {/snippet}
  {#snippet footer()}
    <div class="actions">
      <button onclick={() => (open = false)} disabled={moveBusy}>Close</button>
      <button class="primary" onclick={confirmMove} disabled={moveBusy || movePortError !== null || moveGrpcError !== null}>
        {moveBusy ? 'Moving…' : 'Move'}
      </button>
    </div>
  {/snippet}
</DialogRoot>

<style>
  .move-field {
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
    margin: 0.6rem 0 0.2rem;
    color: var(--color-mid);
    font-size: 0.85rem;
  }
  .move-field input {
    max-width: 10rem;
    padding: 0.35rem 0.5rem;
    border: 1px solid var(--color-border);
    border-radius: 6px;
    background: rgba(0, 0, 0, 0.25);
    color: inherit;
    font-size: 0.85rem;
  }
  .move-field input.invalid {
    border-color: var(--color-pink);
  }
  .field-error {
    margin: 0.2rem 0;
    color: var(--color-pink);
    font-size: 0.8rem;
  }
  .result {
    padding: 0.6rem 0.8rem;
    border-radius: 8px;
    margin-top: 0.8rem;
    font-family: ui-monospace, monospace;
    font-size: 0.8rem;
  }
  .result.info {
    background: rgba(59, 130, 246, 0.12);
    border: 1px solid rgba(59, 130, 246, 0.4);
  }
  .result.error {
    background: rgba(239, 68, 68, 0.12);
    border: 1px solid rgba(239, 68, 68, 0.4);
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
