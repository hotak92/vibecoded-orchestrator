// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Which tabs of the project page (`/project/[id]`) a user sees.
//
// Basic users get four tabs: Overview (the Identity tab), Knowledge and
// code graph, Secrets and Settings. A working project memory is a basic
// thing (owner, 2026-12-23), so its tab is listed for everyone; the tab
// itself keeps its technical controls behind Advanced. Every other tab is a
// technical one and appears only with the "Advanced settings" switch ON
// (`$lib/stores/advanced-mode`). The
// orchestrator-root-only "Clone integrity" tab is technical too, and also
// needs the project to BE the orchestrator root.
//
// Pure so the rule is unit-tested without mounting the page; the page keeps
// the tab labels and only asks this module which ids to show.

import type { SectionGroup } from '$lib/layout/section-nav';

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

/** The tabs every user sees, Advanced on or off, in the order the menu
 *  lists them. */
export const BASIC_PROJECT_TABS: readonly ProjectTabId[] = ['identity', 'kg', 'secrets', 'settings'];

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

/**
 * Where the project's Settings live: the "Settings" section of the project
 * page. The old `/project/<id>/settings` route redirects here; any other
 * query parameter of the old URL is kept.
 */
export function projectSettingsUrl(projectId: string, search = ''): string {
  const params = new URLSearchParams(search);
  params.set('section', 'settings');
  return `/project/${encodeURIComponent(projectId)}?${params.toString()}`;
}

/**
 * The project page's left menu (approved GUI mockup 2026-12-04, pattern A):
 * the visible tabs as section groups. Basic tabs first under "Project", in
 * the order of {@link BASIC_PROJECT_TABS}; the
 * technical ones, listed only with Advanced on, in a purple "Advanced"
 * group. A hidden tab has no entry, so `resolveSection` in
 * `$lib/layout/section-nav` falls a stale `?section=` back to the first
 * entry, Overview — the same rule as {@link resolveActiveProjectTab}.
 */
export function projectSectionGroups<T extends { id: ProjectTabId; label: string; keywords?: string[] }>(
  tabs: readonly T[],
  ctx: TabVisibilityContext,
): SectionGroup[] {
  const shown = visibleProjectTabs(tabs, ctx);
  const basic = shown.filter((t) => BASIC_PROJECT_TABS.includes(t.id));
  // The basic entries follow `BASIC_PROJECT_TABS` whatever order the page
  // declares: Overview leads, so the fallback target is always the first
  // entry.
  basic.sort((a, b) => BASIC_PROJECT_TABS.indexOf(a.id) - BASIC_PROJECT_TABS.indexOf(b.id));
  const advanced = shown.filter((t) => !BASIC_PROJECT_TABS.includes(t.id));
  const groups: SectionGroup[] = [
    { label: 'Project', items: basic.map((t) => ({ id: t.id, label: t.label, keywords: t.keywords })) },
  ];
  if (advanced.length > 0) {
    groups.push({
      label: 'Advanced',
      advanced: true,
      items: advanced.map((t) => ({ id: t.id, label: t.label, keywords: t.keywords, advanced: true })),
    });
  }
  return groups;
}
