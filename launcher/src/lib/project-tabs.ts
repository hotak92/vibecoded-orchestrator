// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Which tabs of the project page (`/project/[id]`) a user sees.
//
// Basic users get three tabs: Overview (the Identity tab), Secrets and
// Settings. Every other tab is a technical one and appears only with the
// "Advanced settings" switch ON (`$lib/stores/advanced-mode`). The
// orchestrator-root-only "Clone integrity" tab is technical too, and also
// needs the project to BE the orchestrator root.
//
// Pure so the rule is unit-tested without mounting the page; the page keeps
// the tab labels and only asks this module which ids to show.

export type ProjectTabId =
  | 'identity'
  | 'agents'
  | 'skills'
  | 'packs'
  | 'hooks'
  | 'permissions'
  | 'mcp'
  | 'access'
  | 'secrets'
  | 'kg'
  | 'settings'
  | 'orchestrator_core';

/** The tabs every user sees, Advanced on or off. */
export const BASIC_PROJECT_TABS: readonly ProjectTabId[] = ['identity', 'secrets', 'settings'];

/** Where the page lands, and where it falls back to when the open tab is hidden. */
export const DEFAULT_PROJECT_TAB: ProjectTabId = 'identity';

export interface TabVisibilityContext {
  /** The "Advanced settings" switch. */
  advanced: boolean;
  /** The project is the orchestrator root (`host === 'orchestrator_root'`). */
  isOrchestratorRoot: boolean;
}

export function isProjectTabVisible(id: ProjectTabId, ctx: TabVisibilityContext): boolean {
  if (id === 'orchestrator_core') return ctx.advanced && ctx.isOrchestratorRoot;
  if (BASIC_PROJECT_TABS.includes(id)) return true;
  return ctx.advanced;
}

/** Keep the definitions the page declares, in its order, minus the hidden ones. */
export function visibleProjectTabs<T extends { id: ProjectTabId }>(
  tabs: readonly T[],
  ctx: TabVisibilityContext,
): T[] {
  return tabs.filter((t) => isProjectTabVisible(t.id, ctx));
}

/**
 * The tab to show. The user's choice stands while it is visible; once it is
 * hidden (Advanced switched off, or a non-root project with the root-only tab
 * selected) the page falls back to Overview instead of rendering a body for a
 * tab the strip no longer offers.
 */
export function resolveActiveProjectTab(
  active: ProjectTabId,
  ctx: TabVisibilityContext,
): ProjectTabId {
  return isProjectTabVisible(active, ctx) ? active : DEFAULT_PROJECT_TAB;
}
