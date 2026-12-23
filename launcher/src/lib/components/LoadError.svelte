<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // The one "this could not be loaded" box: what failed, the real error and a
  // Retry. Render it OUTSIDE the branch that needs the data, so a failed first
  // load never leaves "Loading…" or an empty page.
  import { messageText } from '$lib/message-text';

  let {
    what,
    message,
    busy = false,
    onRetry,
  }: {
    /** What could not be loaded, e.g. "the services". */
    what: string;
    /** The error as caught. */
    message: unknown;
    busy?: boolean;
    onRetry: () => void;
  } = $props();

  const text = $derived(messageText(message));
</script>

<div class="load-error" role="alert" data-testid="load-error">
  <div>
    <strong>Could not load {what}.</strong>
    <p>{text}</p>
  </div>
  <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={onRetry} disabled={busy}>
    {busy ? 'Retrying…' : 'Retry'}
  </button>
</div>

<style>
  .load-error {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    margin: 0 0 14px;
    padding: 12px 16px;
    border: 1px solid var(--color-pink);
    border-radius: 12px;
    background: var(--color-card);
    color: var(--color-text);
    font-size: 13px;
  }
  .load-error p {
    margin: 4px 0 0;
    color: var(--color-mid);
    font-size: 12px;
    overflow-wrap: anywhere;
  }
  .load-error button { flex-shrink: 0; }
</style>
