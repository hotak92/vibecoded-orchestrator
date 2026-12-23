<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "Set required secret": shown when a module install fails because a
  // secret is missing (`isMissingSecretError` in the shared install flow).
  // Moved out of ModuleCatalog.svelte unchanged so the Modules page and the
  // Home page show the same prompt. Bug 26: native <dialog> top-layer via
  // DialogRoot.
  import DialogRoot from '$lib/components/DialogRoot.svelte';

  interface Props {
    /** The module that needs a secret, or null when the prompt is closed. */
    module: { name: string } | null;
    onClose: () => void;
    /** Open Settings → Secrets. */
    onOpenSecrets: () => void;
  }

  let { module, onClose, onOpenSecrets }: Props = $props();
</script>

{#if module}
  {@const promptModule = module}
  <DialogRoot open={true} width="440px" {onClose}>
    {#snippet header()}
      <h2 class="secret-prompt-title">Set required secret</h2>
    {/snippet}
    {#snippet body()}
      <p class="modal-desc">
        <strong>{promptModule.name}</strong> needs a secret to be set
        before it can run. Open Settings → Secrets to add the required key.
      </p>
      <div class="modal-actions">
        <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={onClose}>
          Cancel
        </button>
        <button
          class="btn-3d btn-3d-primary btn-3d-sm"
          onclick={() => {
            onClose();
            onOpenSecrets();
          }}
        >
          Open Secrets
        </button>
      </div>
    {/snippet}
  </DialogRoot>
{/if}

<style>
  .secret-prompt-title {
    font-size: 15px;
    font-weight: 700;
    color: var(--color-text);
    margin: 0;
  }
  .modal-desc {
    font-size: 13px;
    color: var(--color-mid);
    line-height: 1.5;
    margin-bottom: 14px;
  }
  .modal-actions {
    display: flex;
    justify-content: flex-end;
    gap: 8px;
  }
</style>
