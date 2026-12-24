// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import {
  ALL_PROJECTS_SCOPES,
  SECRET_STEPS,
  SECRETS_WIDE_MIN_PX,
  countKeysFromAll,
  entryInView,
  filterSecretsByKey,
  formSaveTarget,
  isSecretStep,
  isWideSecretsLayout,
  keysFromAllLine,
  labelWithCount,
  saveTarget,
  secretSectionGroups,
  secretsEscapeTarget,
  type SecretsView,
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

describe('where a key is saved', () => {
  const shop: SecretsView = { scope: 'project', projectId: 'my-shop' };
  const travel: SecretsView = { scope: 'project', projectId: 'travel-app' };
  const none: SecretsView = { scope: 'project', projectId: null };
  const allFromShop: SecretsView = { scope: 'all', projectId: 'my-shop' };
  const allNoProject: SecretsView = { scope: 'all', projectId: null };
  const own = (project_id: string) => ({ scope: 'per_project', project_id });
  const shared = { scope: 'shared', project_id: '_user_shared_' };
  const global = { scope: 'global', project_id: '_global_' };

  it.each([
    ['this project, shared last picked', shop, 'shared', own('my-shop')],
    ['this project, global last picked', shop, 'global', own('my-shop')],
    ['this project without a project, shared', none, 'shared', null],
    ['this project without a project, global', none, 'global', null],
    ['all projects, shared', allFromShop, 'shared', shared],
    ['all projects, global', allFromShop, 'global', global],
    ['all projects, no project, shared', allNoProject, 'shared', shared],
    ['all projects, no project, global', allNoProject, 'global', global],
  ] as const)('%s', (_name, view, allScope, expected) => {
    expect(saveTarget(view, allScope)).toEqual(expected);
    // A form submitted on the view it was opened on saves to the same place.
    expect(formSaveTarget({ ...view }, view, allScope)).toEqual(expected);
  });

  it('a form opened on other keys saves nowhere, for every pair of views', () => {
    const views = [shop, travel, allFromShop];
    for (const openedOn of views) {
      for (const onScreen of views) {
        if (openedOn === onScreen) continue;
        for (const allScope of ['shared', 'global'] as const) {
          expect(formSaveTarget(openedOn, onScreen, allScope)).toBeNull();
        }
      }
    }
    expect(formSaveTarget(shop, allNoProject, 'shared')).toBeNull();
    expect(formSaveTarget(allNoProject, travel, 'shared')).toBeNull();
    expect(formSaveTarget(null, shop, 'shared')).toBeNull();
  });

  it('only the keys of the view are on it', () => {
    expect(entryInView({ scope: 'per_project', project_id: 'my-shop' }, shop)).toBe(true);
    expect(entryInView({ scope: 'per_project', project_id: 'my-shop' }, travel)).toBe(false);
    expect(entryInView({ scope: 'per_project', project_id: 'my-shop' }, allFromShop)).toBe(false);
    expect(entryInView({ scope: 'per_project', project_id: '' }, none)).toBe(false);
    for (const e of [shared, global] as const) {
      expect(entryInView(e as Parameters<typeof entryInView>[0], shop)).toBe(false);
      expect(entryInView(e as Parameters<typeof entryInView>[0], allNoProject)).toBe(true);
    }
  });

  it('Shared and Global each have one sentence', () => {
    expect(ALL_PROJECTS_SCOPES.map((s) => s.id)).toEqual(['shared', 'global']);
    for (const s of ALL_PROJECTS_SCOPES) expect(s.sentence.match(/\./g)).toHaveLength(1);
  });
});

describe('the keys a project gets from "All projects"', () => {
  const row = (over: Partial<Parameters<typeof countKeysFromAll>[0][number]> = {}) => ({
    scope: 'shared' as const, is_shadowed: false, winning_scope: 'shared' as const, badge: 'set' as const, ...over,
  });

  it('counts the ones that reach the project', () => {
    expect(countKeysFromAll([
      row(),
      row({ badge: 'file-store' }),
      row({ scope: 'global', winning_scope: 'global' }),
      row({ badge: 'not-set' }),
      row({ badge: 'unset' }),
      row({ badge: 'shared-opted-out' }),
      row({ scope: 'per_project', winning_scope: 'per_project' }),
    ])).toBe(3);
  });

  it('leaves out a key replaced by one of the same name', () => {
    expect(countKeysFromAll([row({ is_shadowed: true, winning_scope: 'per_project' })])).toBe(0);
    expect(countKeysFromAll([
      row({ is_shadowed: true }),
      row({ scope: 'global', is_shadowed: true }),
    ])).toBe(1);
  });

  it('claims no number when a store could not be read', () => {
    expect(countKeysFromAll([row(), row({ badge: 'unknown' })])).toBeNull();
  });

  it('words the line for none, one, many and not known', () => {
    expect(keysFromAllLine('my-shop', 0)).toBe('my-shop uses no key saved for all projects.');
    expect(keysFromAllLine('my-shop', 1)).toBe('my-shop also uses 1 key saved for all projects.');
    expect(keysFromAllLine('my-shop', 3)).toBe('my-shop also uses 3 keys saved for all projects.');
    expect(keysFromAllLine('my-shop', null)).toBe('my-shop also uses the keys saved for all projects.');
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
