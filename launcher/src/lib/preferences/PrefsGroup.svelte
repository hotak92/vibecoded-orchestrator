<script lang="ts">
  // SPDX-License-Identifier: AGPL-3.0-or-later
  //
  // One group of the Preferences page ("General", "Accounts and keys",
  // "Advanced · Memory and search", …): a heading, an optional one-line
  // intro and an optional in-app "Learn more" (PrefsHelp), then the group's
  // sections.
  // `advanced` groups wear the purple of the top bar's "Advanced settings"
  // switch, which is what reveals them.

  import type { Snippet } from 'svelte';
  import PrefsHelp, { type PrefsHelpTopic } from './PrefsHelp.svelte';

  interface Props {
    id: string;
    title: string;
    advanced?: boolean;
    intro?: string;
    help?: PrefsHelpTopic;
    children: Snippet;
  }

  let { id, title, advanced = false, intro, help, children }: Props = $props();
</script>

<section class="pg" class:pg-adv={advanced} aria-labelledby={id}>
  <h2 class="pg-title" {id}>{title}</h2>
  <div class="pg-panel">
    {#if intro}<p class="pg-intro">{intro}</p>{/if}
    {#if help}<PrefsHelp topic={help} />{/if}
    {@render children()}
  </div>
</section>

<style>
  .pg {
    margin-top: 26px;
  }
  .pg-title {
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: var(--color-mid, #94a3b8);
    margin: 0 0 8px;
  }
  .pg-panel {
    background: var(--color-card, rgba(255, 255, 255, 0.04));
    border: 1px solid var(--color-border, rgba(255, 255, 255, 0.08));
    border-radius: 14px;
    padding: 6px 18px 18px;
  }
  .pg-intro {
    margin: 12px 0 0;
    font-size: 12.5px;
    line-height: 1.55;
    color: var(--color-mid, #94a3b8);
  }
  .pg-adv .pg-title {
    color: #c9bcff;
  }
  .pg-adv .pg-panel {
    border-color: rgba(var(--color-purple-rgb, 123, 95, 255), 0.45);
    background: rgba(var(--color-purple-rgb, 123, 95, 255), 0.07);
  }
</style>
