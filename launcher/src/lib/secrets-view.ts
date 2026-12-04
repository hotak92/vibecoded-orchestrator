// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Pure rules behind the Secrets panel layout (approved GUI mockup,
// 2026-12-04): the three steps, the left-menu entries built from them, the
// wide/narrow switch and the key filter. Tested in `secrets-view.test.ts`.
// Presence/badge rules stay in `stores/secrets.ts`.

import type { SectionGroup } from './layout/section-nav';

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
