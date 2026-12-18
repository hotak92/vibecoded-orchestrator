<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  import type { Snippet } from 'svelte';
  let { section }: { section: Snippet<[string]> } = $props();
</script>

{@render section('svc-local_models')}
