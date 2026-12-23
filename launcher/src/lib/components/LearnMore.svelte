<script lang="ts">
  // SPDX-License-Identifier: AGPL-3.0-or-later
  //
  // In-app "Learn more": a native <details>/<summary> disclosure, so it is
  // keyboard- and screen-reader-operable with no script. Used where the
  // mockup points at a website guide that does not exist yet — the
  // explanation lives in the app instead of behind a dead link.

  import type { Snippet } from 'svelte';

  interface Props {
    /** The summary text; "Learn more" unless a row needs something more specific. */
    label?: string;
    children: Snippet;
  }

  let { label = 'Learn more', children }: Props = $props();
</script>

<details class="lm">
  <summary>{label}</summary>
  <div class="lm-body">{@render children()}</div>
</details>

<style>
  .lm {
    margin-top: 8px;
    font-size: 12.5px;
    color: var(--color-mid, #94a3b8);
  }
  .lm summary {
    cursor: pointer;
    color: #8db4ff;
    width: fit-content;
  }
  .lm summary:focus-visible {
    outline: 2px solid rgba(141, 180, 255, 0.7);
    outline-offset: 2px;
    border-radius: 4px;
  }
  .lm-body {
    margin-top: 6px;
    line-height: 1.6;
  }
  .lm-body :global(p) {
    margin: 0 0 8px;
  }
  .lm-body :global(ul) {
    margin: 0 0 8px;
    padding-left: 18px;
  }
  .lm-body :global(code) {
    background: rgba(255, 255, 255, 0.06);
    padding: 1px 4px;
    border-radius: 3px;
  }
</style>
