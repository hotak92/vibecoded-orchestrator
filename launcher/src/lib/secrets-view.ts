// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Pure rules behind the Secrets panel layout (approved GUI mockup,
// 2026-12-04): the three steps, the left-menu entries built from them, the
// wide/narrow switch and the key filter. Tested in `secrets-view.test.ts`.
// Presence/badge rules stay in `stores/secrets.ts`.

import type { SectionGroup } from './layout/section-nav';
import type { Scope } from './scope';
import type { SecretBadge, SecretEntry, SecretScope } from './stores/secrets';

export type SecretStep = 'keys' | 'cross' | 'import';

export const SECRET_STEPS: { id: SecretStep; label: string; title: string; hint: string }[] = [
  { id: 'keys', label: 'Keys', title: '1 · Keys', hint: 'View, add and edit secrets' },
  { id: 'cross', label: 'Cross-project access', title: '2 · Cross-project access', hint: 'Let another project read a key' },
  { id: 'import', label: 'Import existing', title: '3 · Import existing', hint: 'Bring in keys already on disk' },
];

/** Read-only info sections listed under the steps. */
export type SecretInfo = 'about' | 'providers';
export const SECRET_INFO: { id: SecretInfo; label: string; hint: string }[] = [
  { id: 'about', label: 'How secrets are stored', hint: 'keychain scopes per-project shared global' },
  { id: 'providers', label: 'Model providers', hint: 'kimi qwen glm keys model guidance claude.md' },
];

export function isSecretStep(v: unknown): v is SecretStep {
  return SECRET_STEPS.some((s) => s.id === v);
}

/** Viewport width (px) from which the panel widens past the page column and
 *  shows the add/edit form as a column beside the key list. Below it the
 *  panel stays in the page column and the form opens in a drawer. */
export const SECRETS_WIDE_MIN_PX = 1100;

export function isWideSecretsLayout(viewportWidth: number): boolean {
  return viewportWidth >= SECRETS_WIDE_MIN_PX;
}

/** `Keys (3)`; the bare label when the count is not known. */
export function labelWithCount(label: string, count: number | null | undefined): string {
  return typeof count === 'number' && count >= 0 ? `${label} (${count})` : label;
}

export interface SecretSectionCounts {
  /** Keys listed for the scope (and project) on screen; null = not loaded. */
  keys?: number | null;
  /** Grants issued + received by the picked project; null = not loaded. */
  grants?: number | null;
  /** A key on screen needs a look (store unreadable, copies differ). */
  keysAttention?: boolean;
}

/** The left-menu entries of the Secrets page (SectionLayout groups): the
 *  three steps in order, with a count where the panel already has it. */
export function secretSectionGroups(counts: SecretSectionCounts = {}): SectionGroup[] {
  return [
    {
      label: 'Secrets',
      items: SECRET_STEPS.map((s) => ({
        id: s.id,
        label:
          s.id === 'keys'
            ? labelWithCount(s.label, counts.keys)
            : s.id === 'cross'
              ? labelWithCount(s.label, counts.grants)
              : s.label,
        keywords: [s.hint],
        dot: s.id === 'keys' && counts.keysAttention ? ('warn' as const) : null,
      })),
    },
    {
      // What used to be two boxes above the panel on the Secrets page
      // (owner feedback 2026-12-04: they pushed the panel down).
      label: 'About',
      items: SECRET_INFO.map((s) => ({ id: s.id, label: s.label, keywords: [s.hint] })),
    },
  ];
}

/** Rows whose KEY name contains every word of `query` (case-insensitive).
 *  Only the name is matched: values are never part of a filter. */
export function filterSecretsByKey<T extends { key: string }>(rows: readonly T[], query: string): T[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (words.length === 0) return [...rows];
  return rows.filter((r) => {
    const k = r.key.toLowerCase();
    return words.every((w) => k.includes(w));
  });
}

/** What Escape closes in the Secrets panel: the top layer only. The Remove
 *  confirmation first, on every width (review M3: on narrow windows the
 *  drawer under it closed instead); then, on wide windows, the form column
 *  (on narrow windows the drawer owns Escape and is told not to act while
 *  the confirmation is open). */
export function secretsEscapeTarget(removeOpen: boolean, wide: boolean, formOpen: boolean): 'remove' | 'form' | null {
  if (removeOpen) return 'remove';
  return wide && formOpen ? 'form' : null;
}

// ─── "This project | All projects" on the Secrets page (2026-12-23) ───────
// "This project" = the keys only that project can use. "All projects" = the
// keys saved for every project (Shared + Global), NOT each project's own keys.

/** The two places a key for all projects can be saved in. */
export type AllProjectsScope = Extract<SecretScope, 'shared' | 'global'>;

/** One plain sentence each. The names are the ones other surfaces point the
 *  user at ("Secrets, Shared (this user)"). */
export const ALL_PROJECTS_SCOPES: { id: AllProjectsScope; label: string; sentence: string }[] = [
  {
    id: 'shared',
    label: 'Shared (this user)',
    sentence: 'Every project of yours can use it, except a project where you turned shared secrets off.',
  },
  {
    id: 'global',
    label: 'Global (this machine)',
    sentence:
      'Every project can use it, even one with shared secrets turned off; a Shared key with the same name wins over it.',
  },
];

/** What the page shows: the scope on screen and the top bar's project. */
export interface SecretsView {
  scope: Scope;
  projectId: string | null;
}

/** Same string = same set of keys on screen. */
export function secretsViewKey(view: SecretsView): string {
  return view.scope === 'project' ? `project:${view.projectId ?? ''}` : 'all';
}

/** Where a new key is written: the `scope` + `project_id` of its entry. */
export interface SaveTarget {
  scope: SecretScope;
  project_id: string;
}

/** Where a key added on this view is saved. Null when there is nowhere: "This
 *  project" without a project. Never falls back to a wider scope. */
export function saveTarget(view: SecretsView, allScope: AllProjectsScope): SaveTarget | null {
  if (view.scope === 'project') {
    return view.projectId ? { scope: 'per_project', project_id: view.projectId } : null;
  }
  return allScope === 'global'
    ? { scope: 'global', project_id: '_global_' }
    : { scope: 'shared', project_id: '_user_shared_' };
}

/** `saveTarget` for a form opened on `openedOn` and submitted on `onScreen`.
 *  Null when the page moved to other keys meanwhile: a value typed for one
 *  project is never saved to another project, nor to all of them. */
export function formSaveTarget(
  openedOn: SecretsView | null,
  onScreen: SecretsView,
  allScope: AllProjectsScope,
): SaveTarget | null {
  if (!openedOn || secretsViewKey(openedOn) !== secretsViewKey(onScreen)) return null;
  return saveTarget(onScreen, allScope);
}

/** Is this key one of those on screen? Also what an edit must pass to be
 *  saved. */
export function entryInView(entry: Pick<SecretEntry, 'scope' | 'project_id'>, view: SecretsView): boolean {
  if (view.scope === 'all') return entry.scope !== 'per_project';
  return entry.scope === 'per_project' && view.projectId !== null && entry.project_id === view.projectId;
}

/** How many of the keys saved for all projects the project really gets:
 *  readable there, and not replaced by a key of the same name that wins over
 *  them. Null when a store could not be read, so no number is claimed. */
export function countKeysFromAll(
  rows: readonly (Pick<SecretEntry, 'scope' | 'is_shadowed' | 'winning_scope'> & { badge: SecretBadge })[],
): number | null {
  const all = rows.filter((r) => r.scope !== 'per_project');
  if (all.some((r) => r.badge === 'unknown')) return null;
  return all.filter(
    (r) =>
      (r.badge === 'set' || r.badge === 'file-store' || r.badge === 'shared-file-store') &&
      !(r.is_shadowed && r.winning_scope !== r.scope),
  ).length;
}

/** "my-shop also uses 3 keys saved for all projects." */
export function keysFromAllLine(projectName: string, count: number | null): string {
  if (count === null) return `${projectName} also uses the keys saved for all projects.`;
  if (count === 0) return `${projectName} uses no key saved for all projects.`;
  return `${projectName} also uses ${count} ${count === 1 ? 'key' : 'keys'} saved for all projects.`;
}
