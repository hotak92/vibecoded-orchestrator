// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// A counter bumped when an "Update all" run started OUTSIDE the Projects page
// (the post-orchestrator-update prompt mounted in +layout.svelte) reaches its
// done phase. The Projects page feeds it to its census controller, so a run
// finished from the prompt re-takes the census exactly like a run started
// from the page's own button (which calls `updateAllFinished` directly).

import { writable } from 'svelte/store';

export const externalUpdateAllRuns = writable(0);

export function noteExternalUpdateAllFinished(): void {
  externalUpdateAllRuns.update((n) => n + 1);
}
