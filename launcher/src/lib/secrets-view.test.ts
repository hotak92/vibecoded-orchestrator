// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import {
  SECRET_STEPS,
  SECRETS_WIDE_MIN_PX,
  filterSecretsByKey,
  isSecretStep,
  isWideSecretsLayout,
  labelWithCount,
  secretSectionGroups,
  secretsEscapeTarget,
} from './secrets-view';

describe('SECRET_STEPS', () => {
  it('lists the three steps in order', () => {
    expect(SECRET_STEPS.map((s) => s.id)).toEqual(['keys', 'cross', 'import']);
  });
});

describe('isSecretStep', () => {
  it('accepts the three step ids', () => {
    for (const id of ['keys', 'cross', 'import']) expect(isSecretStep(id)).toBe(true);
  });
  it('rejects anything else (stale ?section= values, null)', () => {
    for (const v of ['Keys', 'grants', '', null, undefined, 3]) expect(isSecretStep(v)).toBe(false);
  });
});

describe('isWideSecretsLayout', () => {
  it('is wide from the threshold up', () => {
    expect(isWideSecretsLayout(SECRETS_WIDE_MIN_PX)).toBe(true);
    expect(isWideSecretsLayout(1600)).toBe(true);
  });
  it('is narrow below it (and before the width is known)', () => {
    expect(isWideSecretsLayout(SECRETS_WIDE_MIN_PX - 1)).toBe(false);
    expect(isWideSecretsLayout(0)).toBe(false);
  });
});

describe('labelWithCount', () => {
  it('appends a known count, zero included', () => {
    expect(labelWithCount('Keys', 4)).toBe('Keys (4)');
    expect(labelWithCount('Keys', 0)).toBe('Keys (0)');
  });
  it('keeps the bare label when the count is unknown', () => {
    expect(labelWithCount('Keys', null)).toBe('Keys');
    expect(labelWithCount('Keys', undefined)).toBe('Keys');
  });
});

describe('secretSectionGroups', () => {
  it('the three steps, bare labels when nothing is loaded, then the About group', () => {
    const g = secretSectionGroups();
    expect(g).toHaveLength(2);
    expect(g[1].label).toBe('About');
    expect(g[1].items.map((i) => i.id)).toEqual(['about', 'providers']);
    expect(g[0].items.map((i) => [i.id, i.label, i.dot])).toEqual([
      ['keys', 'Keys', null],
      ['cross', 'Cross-project access', null],
      ['import', 'Import existing', null],
    ]);
  });
  it('shows the counts it is given and a warn dot on Keys only when asked', () => {
    const g = secretSectionGroups({ keys: 7, grants: 2, keysAttention: true });
    expect(g[0].items.map((i) => [i.id, i.label, i.dot])).toEqual([
      ['keys', 'Keys (7)', 'warn'],
      ['cross', 'Cross-project access (2)', null],
      ['import', 'Import existing', null],
    ]);
  });
});

describe('filterSecretsByKey', () => {
  const rows = [{ key: 'OPENAI_API_KEY' }, { key: 'github_pat' }, { key: 'DEMO_JIRA_TOKEN' }];
  it('returns everything for an empty query', () => {
    expect(filterSecretsByKey(rows, '  ')).toEqual(rows);
  });
  it('matches every word against the key name, ignoring case', () => {
    expect(filterSecretsByKey(rows, 'api')).toEqual([rows[0]]);
    expect(filterSecretsByKey(rows, 'GITHUB pat')).toEqual([rows[1]]);
    expect(filterSecretsByKey(rows, 'jira openai')).toEqual([]);
  });
  it('does not mutate the input', () => {
    const copy = [...rows];
    filterSecretsByKey(rows, 'x');
    expect(rows).toEqual(copy);
  });
});

describe('secretsEscapeTarget (M3)', () => {
  it('closes the Remove confirmation first, on every width', () => {
    expect(secretsEscapeTarget(true, false, true)).toBe('remove');
    expect(secretsEscapeTarget(true, true, true)).toBe('remove');
  });
  it('then the wide form column; on narrow windows the drawer handles it', () => {
    expect(secretsEscapeTarget(false, true, true)).toBe('form');
    expect(secretsEscapeTarget(false, false, true)).toBeNull();
    expect(secretsEscapeTarget(false, true, false)).toBeNull();
  });
});

describe('SecretsPanel wiring (M2, M3)', () => {
  const src = readFileSync(fileURLToPath(new URL('./components/SecretsPanel.svelte', import.meta.url)), 'utf8');
  it('a failed Save is shown inside the edit form', () => {
    expect(src).toMatch(/editError = err instanceof Error \? err\.message : String\(err\)/);
    expect(src).toContain('data-testid="secret-edit-error"');
  });
  it('the drawer does not take Escape while the Remove confirmation is open', () => {
    expect(src).toContain('closeOnEscape={!removeConfirm}');
  });
});
