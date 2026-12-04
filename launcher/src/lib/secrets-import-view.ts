// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Display rules of "Import existing secrets" (SecretsImportPanel). Pure, so
// they are unit-tested. The panel only ever holds key names and source
// descriptors, never a value.

export interface ImportRowLike {
  key: string;
  source: string;
}

/** `"env_file:<path>"` → `{ kind: '.env file', path }`. Display only; the
 *  raw descriptor is what goes back to the backend. */
export function sourceLabel(source: string): { kind: string; path: string } {
  const i = source.indexOf(':');
  const prefix = i < 0 ? source : source.slice(0, i);
  const path = i < 0 ? '' : source.slice(i + 1);
  const kind =
    prefix === 'env_file' ? '.env file' : prefix === 'vct_secrets_shared' ? '~/.vct-secrets/shared' : prefix;
  return { kind, path };
}

/** The last two parts of a path (`C:\work\projectA\.env` → `projectA/.env`):
 *  enough to tell two projects' `.env` files apart on one line, the full
 *  path stays in the tooltip (review F4: rows for the same key from
 *  different files looked identical). */
export function shortSourcePath(path: string): string {
  const parts = path.split(/[\\/]+/).filter(Boolean);
  return parts.slice(-2).join('/');
}

/** Keys ticked on more than one row. Every import writes the same Shared
 *  slot, so importing two of them keeps only the last one's value: the
 *  panel names them and does not import until one row per key is left. */
export function duplicateSelectedKeys<R extends ImportRowLike>(
  rows: readonly R[],
  selected: ReadonlySet<string>,
  rowId: (r: R) => string,
): string[] {
  const seen = new Map<string, number>();
  for (const r of rows) {
    if (selected.has(rowId(r))) seen.set(r.key, (seen.get(r.key) ?? 0) + 1);
  }
  return [...seen.entries()]
    .filter(([, n]) => n > 1)
    .map(([k]) => k)
    .sort((a, b) => a.localeCompare(b));
}
