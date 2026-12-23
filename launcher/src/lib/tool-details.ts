// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// Rules of the Home page's details drawer (`components/ToolDetails.svelte`),
// which replaced the always-visible right column (RightSidebar) and keeps
// what its per-tool part did: status, version, and the same actions under the
// same conditions. Pure, so every branch is unit-tested.

import type { ModuleCatalogAction } from './module-status-display';

/**
 * Which action block the drawer shows for a tool, in the precedence the right
 * column always used:
 *   - 'orchestrator'         → the orchestrator, installed: Open project,
 *                              Open dashboard (when running), Check Update.
 *   - 'orchestrator-install' → the orchestrator, not installed: Install Free.
 *   - 'module-action'        → Install / Update / Reinstall / Retry install
 *                              (from `resolveProjectScopedAction`).
 *   - 'coming-soon'          → not released: a note, no action.
 *   - 'none'                 → nothing to do: status and version only.
 * `kind` is the catalog kind with the per-project override already applied.
 */
export type DetailsActions = 'orchestrator' | 'orchestrator-install' | 'module-action' | 'coming-soon' | 'none';

export function detailsActions(input: {
  id: string;
  kind: string | null | undefined;
  hasAction: boolean;
}): DetailsActions {
  if (input.id === 'orchestrator') {
    if (input.kind === 'available') return 'orchestrator-install';
    if (input.kind !== 'coming_soon') return 'orchestrator';
  }
  if (input.hasAction) return 'module-action';
  if (input.kind === 'coming_soon') return 'coming-soon';
  return 'none';
}

/** One line under the module action explaining why it is offered. */
export function moduleActionHint(action: ModuleCatalogAction, pending: boolean): string {
  if (pending) return 'Checking whether this module is installed for the selected project…';
  if (action.method === 'update') return 'A newer version is available for this module.';
  if (action.label === 'Install') return 'This module is not installed for the selected project.';
  return 'This module needs to be reinstalled to work.';
}

/**
 * Verb of the success toast. Worded off the label, not just the method: the
 * fresh-install fallback and the broken/error Reinstall/Retry paths all share
 * method 'install', but only the latter two are re-installs for this project.
 */
export function moduleActionSuccessVerb(action: ModuleCatalogAction): 'updated' | 'installed' | 'reinstalled' {
  if (action.method === 'update') return 'updated';
  return action.label === 'Install' ? 'installed' : 'reinstalled';
}

/** Placeholder label while an action runs, before the first progress event. */
export function moduleActionBusyFallback(action: ModuleCatalogAction | null): string {
  return action?.method === 'update' ? 'Updating…' : 'Installing…';
}
