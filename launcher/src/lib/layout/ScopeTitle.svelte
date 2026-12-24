<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Page title that says whose data the page shows: "Knowledge Graph of
  // my-shop". Used with ScopeSwitch, and alone on pages that only ever show
  // the selected project (approved GUI mockup, 2026-12-23).
  interface Props {
    /** The page's name, as in the menu. */
    page: string;
    /** `scopeSubject(...)`, or the project name. Omit it for the bare name. */
    subject?: string | null;
  }

  let { page, subject = null }: Props = $props();
</script>

<h1 class="st">
  {page}{#if subject}{' '}<span class="of">of</span>{' '}<span class="who">{subject}</span>{/if}
</h1>

<style>
  .st {
    margin: 0;
    font-size: 22px;
    line-height: 1.25;
    overflow-wrap: anywhere;
  }
  .of {
    color: var(--color-mid);
    font-weight: 600;
  }
  .who {
    font-weight: 800;
  }
</style>
