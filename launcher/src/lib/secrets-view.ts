// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Pure rules behind the Secrets panel layout (approved GUI mockup,
// 2026-12-04): the three steps and the key filter. Tested in
// `secrets-view.test.ts`. Presence/badge rules stay in `stores/secrets.ts`.

export type SecretStep = 'keys' | 'cross' | 'import';

export const SECRET_STEPS: { id: SecretStep; title: string; hint: string }[] = [
  { id: 'keys', title: '1 · Keys', hint: 'View, add and edit secrets' },
  { id: 'cross', title: '2 · Cross-project access', hint: 'Let another project read a key' },
  { id: 'import', title: '3 · Import existing', hint: 'Bring in keys already on disk' },
];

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
