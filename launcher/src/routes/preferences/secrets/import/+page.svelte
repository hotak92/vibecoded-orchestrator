<script lang="ts">
  // Former bulk-import page (PR-4 of v0.2.11). Import is now the "Import
  // existing" step of the Secrets page (SecretsPanel), so this URL keeps
  // working by landing there. Value-handling rule (INVIOLABLE) is unchanged
  // and lives in SecretsImportPanel: the frontend only holds the KEY and the
  // source descriptor, the backend reads each value off disk itself.
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';

  onMount(() => {
    void goto('/preferences/secrets?section=import', { replaceState: true });
  });
</script>

<svelte:head>
  <title>Import secrets — VCT Launcher</title>
</svelte:head>

<p class="sec-redirect">Opening Secrets → Import existing…</p>

<style>
  .sec-redirect {
    padding: 24px;
    color: var(--color-mid, #888);
    font-size: 13px;
  }
</style>
