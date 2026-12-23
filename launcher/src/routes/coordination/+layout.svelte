<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<!-- Copyright (c) 2026 VibeCoded Tools -->
<script lang="ts">
  // Coordination is an optional module that is not released yet: "coming
  // soon", except on a machine that already has it
  // (`commands/coordination.rs::coordination_available`, which every command
  // of the page checks too).
  import { invoke } from '$lib/tauri';
  import ComingSoonGate from '$lib/components/ComingSoonGate.svelte';
  import type { Snippet } from 'svelte';

  let { children }: { children: Snippet } = $props();
</script>

<ComingSoonGate feature="Team coordination" isAvailable={() => invoke<boolean>('coordination_available')}>
  {@render children()}
</ComingSoonGate>
