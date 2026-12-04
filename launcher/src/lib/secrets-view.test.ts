// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { SECRET_STEPS, filterSecretsByKey } from './secrets-view';

describe('SECRET_STEPS', () => {
  it('lists the three steps in order', () => {
    expect(SECRET_STEPS.map((s) => s.id)).toEqual(['keys', 'cross', 'import']);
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
