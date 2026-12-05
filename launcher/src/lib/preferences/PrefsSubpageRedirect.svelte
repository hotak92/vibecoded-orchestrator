<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // The former Preferences sub-pages (/preferences/updates, /accounts, …) are
  // sections of /preferences now (pattern A, 2026-12-04). Each old route
  // keeps working: it renders only this, which replaces the URL with
  // `/preferences?section=<id>` (its own query parameters kept), the same
  // goto-on-mount redirect `routes/project/+page.svelte` uses.
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { PREFS_SUBPAGE_SECTIONS, prefsSectionQuery, type PrefsSubpage } from './prefs-sections';

  let { from }: { from: PrefsSubpage } = $props();

  onMount(() => {
    void goto(`/preferences?${prefsSectionQuery(PREFS_SUBPAGE_SECTIONS[from], page.url.search)}`, { replaceState: true });
  });
</script>
