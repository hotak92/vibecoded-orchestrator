// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { duplicateSelectedKeys, shortSourcePath, sourceLabel } from './secrets-import-view';

const rowId = (r: { key: string; source: string }) => `${r.source}::${r.key}`;

describe('sourceLabel', () => {
  it('names the kind and keeps the path', () => {
    expect(sourceLabel('env_file:C:\\w\\a\\.env')).toEqual({ kind: '.env file', path: 'C:\\w\\a\\.env' });
    expect(sourceLabel('vct_secrets_shared:/h/.vct-secrets/shared/K').kind).toBe('~/.vct-secrets/shared');
    expect(sourceLabel('other')).toEqual({ kind: 'other', path: '' });
  });
});

describe('shortSourcePath (F4)', () => {
  it('keeps the folder and the file name, on either separator', () => {
    expect(shortSourcePath('C:\\work\\projectA\\.env')).toBe('projectA/.env');
    expect(shortSourcePath('/home/u/projectB/.env')).toBe('projectB/.env');
    expect(shortSourcePath('.env')).toBe('.env');
    expect(shortSourcePath('')).toBe('');
  });
});

describe('duplicateSelectedKeys (F4)', () => {
  const rows = [
    { key: 'DATABASE_URL', source: 'env_file:/a/.env' },
    { key: 'DATABASE_URL', source: 'env_file:/b/.env' },
    { key: 'OPENAI_API_KEY', source: 'env_file:/a/.env' },
  ];
  it('names a key ticked on two rows', () => {
    expect(duplicateSelectedKeys(rows, new Set(rows.map(rowId)), rowId)).toEqual(['DATABASE_URL']);
  });
  it('is empty when each ticked key appears once', () => {
    expect(duplicateSelectedKeys(rows, new Set([rowId(rows[0]), rowId(rows[2])]), rowId)).toEqual([]);
    expect(duplicateSelectedKeys(rows, new Set(), rowId)).toEqual([]);
  });
});

describe('SecretsImportPanel wiring', () => {
  const src = readFileSync(fileURLToPath(new URL('./components/SecretsImportPanel.svelte', import.meta.url)), 'utf8');
  it('shows the short path beside the kind and blocks import on a duplicate key', () => {
    expect(src).toContain('shortSourcePath(src.path)');
    expect(src).toContain('disabled={importing || selected.size === 0 || duplicateKeys.length > 0}');
    expect(src).toContain('if (duplicateKeys.length > 0) return;');
  });
});
