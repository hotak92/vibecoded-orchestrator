<script lang="ts">
  // Shared keychain manager (PR-4 of v0.2.11).
  //
  // Mounts <SecretsPanel />, which carries the whole page on the shared
  // left-menu layout (approved GUI mockup, 2026-12-04): the steps Keys,
  // Cross-project access and Import existing, plus "How secrets are stored"
  // and "Model providers" (ModelGuidanceStatus), which used to be two boxes
  // above the panel in a narrow column and pushed it down. It writes to the
  // OS keychain via the `set_secret_v2` / `clear_secret_v2` /
  // `list_user_secret_keys_v2` Tauri commands. Toast is rendered globally by
  // `+layout.svelte`, so we don't double-mount it here.

  import { page } from '$app/state';
  import SecretsPanel from '$lib/components/SecretsPanel.svelte';

  // v0.2.111: `?add=<name>` — "Add another key" from Preferences → Keys per
  // provider opens the add form pre-filled with that NAME.
  const prefillKey = page.url.searchParams.get('add') ?? '';
</script>

<svelte:head>
  <title>Secrets — VCT Launcher</title>
</svelte:head>

<div class="sec-page">
  <h1 class="visually-hidden">Secrets</h1>
  <main class="sec-main">
    <SecretsPanel {prefillKey} />
  </main>
</div>

<style>
  .sec-page {
    color: var(--color-light, #e8e8ee);
  }
  .sec-main {
    max-width: 1400px;
    margin: 0 auto;
    padding: 20px 32px;
  }
  .visually-hidden {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip: rect(0 0 0 0);
    white-space: nowrap;
  }
</style>
