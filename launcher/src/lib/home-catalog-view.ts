// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Home page card rules: which catalog entries a user sees, what the filter and
// search keep, and the plain-English wording of each card's status.
//
// Pure helper (no Svelte, no Tauri) so every rule is unit-tested on its own and
// `routes/+page.svelte` only binds it to the stores. Every decision reads the
// catalog's own `kind` (commands/modules.rs) — never a hardcoded list of ids —
// so a module the catalog adds tomorrow lands in the right bucket by itself.

/** Every `kind` the catalog can emit, plus the `error` kind that
 *  `moduleActionForKind` already handles for install rows. */
export type HomeCardKind =
  | 'bundled'
  | 'available'
  | 'installed'
  | 'update_available'
  | 'broken'
  | 'error'
  | 'subcomponent'
  | 'coming_soon';

export type HomeFilter = 'all' | 'installed' | 'available';

export const HOME_FILTERS: ReadonlyArray<{ id: HomeFilter; label: string }> = [
  { id: 'all', label: 'All' },
  { id: 'installed', label: 'Installed' },
  { id: 'available', label: 'Available' },
];

/**
 * An internal component: a part that ships inside a parent module and has no
 * install of its own (catalog `kind: 'subcomponent'`, e.g. the orchestrator's
 * Knowledge Graph and Code Graph). A non-technical user never needs to act on
 * one, so with "Advanced settings" off it is hidden — the same choice the
 * sidebar makes for their dashboards (`nav-visibility.ts`).
 */
export function isInternalComponent(kind: string | null | undefined): boolean {
  return kind === 'subcomponent';
}

/** Something the user should act on: files missing, a failed install, or a
 *  newer version waiting. These are never hidden by the advanced switch. */
export function needsAttention(kind: string | null | undefined): boolean {
  return kind === 'broken' || kind === 'error' || kind === 'update_available';
}

/** Whether a card is shown at all for the current "Advanced settings" state. */
export function isVisibleForMode(kind: string | null | undefined, showAdvanced: boolean): boolean {
  if (showAdvanced) return true;
  if (needsAttention(kind)) return true;
  return !isInternalComponent(kind);
}

/**
 * Filter bucket. "Installed" = already on this machine (built in, installed,
 * included, or installed but needing an update/repair). "Available" = can be
 * installed now. A coming-soon entry can't be installed yet, so it is in
 * neither bucket and appears only under "All".
 */
export function matchesFilter(kind: string | null | undefined, filter: HomeFilter): boolean {
  if (filter === 'all') return true;
  if (filter === 'available') return kind === 'available';
  return (
    kind === 'bundled' ||
    kind === 'installed' ||
    kind === 'subcomponent' ||
    needsAttention(kind)
  );
}

export interface SearchableEntry {
  id: string;
  name: string;
  description?: string | null;
  /** Extra text the card shows (e.g. the plain-English summary). */
  summary?: string | null;
}

/** Case-insensitive substring match on name, id, summary and description.
 *  An empty (or whitespace-only) query matches everything. */
export function matchesSearch(entry: SearchableEntry, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (q === '') return true;
  return [entry.name, entry.id, entry.summary ?? '', entry.description ?? '']
    .join('\n')
    .toLowerCase()
    .includes(q);
}

export interface HomeViewOptions {
  filter: HomeFilter;
  query: string;
  showAdvanced: boolean;
}

export interface HomeViewResult<T> {
  /** Cards to render: everyday tools first, then the internal (Advanced)
   *  components, each group in catalog order, so the Advanced cards sit
   *  together at the end instead of mixed into the rows. */
  visible: T[];
  /** Cards that match the filter and search but are hidden only because
   *  "Advanced settings" is off — lets the page say so instead of leaving
   *  the user wondering where they went. */
  hiddenInternal: number;
}

export function filterHomeCards<T>(
  items: readonly T[],
  options: HomeViewOptions,
  pick: (item: T) => SearchableEntry & { kind: string },
): HomeViewResult<T> {
  const everyday: T[] = [];
  const internal: T[] = [];
  let hiddenInternal = 0;
  for (const item of items) {
    const e = pick(item);
    if (!matchesFilter(e.kind, options.filter) || !matchesSearch(e, options.query)) continue;
    if (!isVisibleForMode(e.kind, options.showAdvanced)) hiddenInternal += 1;
    else if (isInternalComponent(e.kind)) internal.push(item);
    else everyday.push(item);
  }
  return { visible: [...everyday, ...internal], hiddenInternal };
}

/**
 * The one primary button a card shows, in the precedence the Home page has
 * always used:
 *   - 'coming-soon'   → a disabled "Coming soon" button; it cannot be installed.
 *   - 'dashboard'     → the orchestrator card, once it is running: open the MCP dashboard.
 *   - 'open'          → an included component with its own page (`cta_route`).
 *   - 'module-action' → Install / Update / Reinstall / Retry from
 *                       `resolveProjectScopedAction` (the caller passes `hasAction`).
 *   - 'details'       → nothing to do here: open the details panel.
 */
export type HomePrimary = 'coming-soon' | 'dashboard' | 'open' | 'module-action' | 'details';

export function homePrimaryAction(input: {
  id: string;
  /** Catalog kind (not the per-project override). */
  kind: string | null | undefined;
  ctaRoute?: string | null;
  hasAction: boolean;
  orchestratorInstalled: boolean;
}): HomePrimary {
  if (input.kind === 'coming_soon') return 'coming-soon';
  if (input.id === 'orchestrator' && input.orchestratorInstalled) return 'dashboard';
  if (input.kind === 'subcomponent' && input.ctaRoute) return 'open';
  if (input.hasAction) return 'module-action';
  return 'details';
}

/**
 * The action a Home card (and its details drawer) offers.
 *   - A project-scoped action from `resolveProjectScopedAction` (Update /
 *     Reinstall / Retry install, or the Install fallback when the catalog says
 *     "update" but this project has no row) wins and keeps its current path.
 *   - Otherwise a module that is not installed yet (catalog kind `available`)
 *     offers "Install" through the shared install flow
 *     (`$lib/module-install-flow`: licence gate, runtime preflight, secrets
 *     prompt), the same one the Modules page tile uses.
 *   - Anything else: no action.
 */
export interface HomeCardAction {
  action: { label: string; method: 'install' | 'update' } | null;
  /** Run through `startModuleInstall` instead of the plain install/update. */
  viaInstallFlow: boolean;
}

export function homeCardAction(
  catalogKind: string | null | undefined,
  scopedAction: { label: string; method: 'install' | 'update' } | null,
): HomeCardAction {
  if (scopedAction) return { action: scopedAction, viaInstallFlow: false };
  if (catalogKind === 'available') {
    return { action: { label: 'Install', method: 'install' }, viaInstallFlow: true };
  }
  return { action: null, viaInstallFlow: false };
}

/**
 * The buttons a card shows for its `HomePrimary` (the approved mockup):
 *   - `main`    → the one big button, or null when the card has none:
 *                 'action' (filled with the card's accent: install / update /
 *                 repair), 'open' (quiet: open the component's page) or
 *                 'coming-soon' (disabled).
 *   - `details` → 'full' (Details is the only button), 'compact' (a small
 *                 Details beside the main button) or 'none'.
 * The orchestrator's dashboard is opened from its details drawer, so its card
 * shows Details only.
 */
export interface CardButtons {
  main: 'action' | 'open' | 'coming-soon' | null;
  details: 'full' | 'compact' | 'none';
}

export function cardButtons(primary: HomePrimary): CardButtons {
  switch (primary) {
    case 'module-action':
      return { main: 'action', details: 'compact' };
    case 'open':
      return { main: 'open', details: 'none' };
    case 'coming-soon':
      return { main: 'coming-soon', details: 'none' };
    case 'dashboard':
    case 'details':
    default:
      return { main: null, details: 'full' };
  }
}

/** Plain status wording for a card badge. `kind` should already carry the
 *  per-project override from `resolveProjectScopedAction`. */
export function homeStatusLabel(kind: string | null | undefined): string {
  switch (kind) {
    case 'bundled':
      return 'Built in';
    case 'installed':
      return 'Installed';
    case 'update_available':
      return 'Update available';
    case 'broken':
      return 'Files missing';
    case 'error':
      return 'Install failed';
    case 'subcomponent':
      return 'Included';
    case 'coming_soon':
      return 'Coming soon';
    default:
      return 'Available';
  }
}

export type HomeStatusTone = 'ok' | 'available' | 'warning' | 'danger' | 'muted';

export function homeStatusTone(kind: string | null | undefined): HomeStatusTone {
  switch (kind) {
    case 'bundled':
    case 'installed':
    case 'subcomponent':
      return 'ok';
    case 'update_available':
      return 'warning';
    case 'broken':
    case 'error':
      return 'danger';
    case 'coming_soon':
      return 'muted';
    default:
      return 'available';
  }
}

/** Tier / target line for a coming-soon entry ("PRO · Q3 2026"), or null. */
export function comingSoonDetail(tier?: string | null, target?: string | null): string | null {
  const parts = [(tier ?? '').trim().toUpperCase(), (target ?? '').trim()].filter((p) => p !== '');
  return parts.length > 0 ? parts.join(' · ') : null;
}

/** "v1.2.3" for a numeric version, the raw text otherwise ("dev"), null when
 *  the catalog has none — the card then shows no version rather than "v". */
export function displayVersion(version: string | null | undefined): string | null {
  const v = (version ?? '').trim();
  if (v === '') return null;
  return /^\d/.test(v) ? `v${v}` : v;
}

/**
 * One plain-English line for the launcher's own built-in entries, whose
 * catalog descriptions are written for developers. Keyed by the catalog ids
 * the launcher itself emits (commands/modules.rs `builtin_catalog_entries`);
 * every other module keeps its publisher's description.
 */
const BUILTIN_SUMMARIES: Readonly<Record<string, string>> = {
  'vct-launcher': 'This app: runs your projects, secrets and add-ons.',
  orchestrator: 'The engine that gives Claude Code memory, code search and helpers.',
  'knowledge-graph': 'Lets Claude remember decisions and notes, project by project.',
  'code-graph': 'Lets Claude know where code is defined and what calls what.',
};

export function cardSummary(id: string, description: string | null | undefined): string {
  return BUILTIN_SUMMARIES[id] ?? (description ?? '').trim();
}
