// SPDX-License-Identifier: AGPL-3.0-or-later

import { describe, expect, it } from 'vitest';
import { collectionChanges, noteRule, pickedRule, readersOf, sameRule } from './kg-access';

describe('a collection', () => {
  const grants = [
    { project_id: 'p1', level: 'write' },
    { project_id: 'p2', level: 'read' },
    { project_id: 'p3', level: 'none' },
  ];

  it('readers are the projects with read or write', () => {
    expect([...readersOf(grants)]).toEqual(['p1', 'p2']);
  });

  it('writes the changed boxes only; the owner gets write back, the others read', () => {
    const before = readersOf(grants);
    expect(collectionChanges(before, new Set(before), 'p1')).toEqual([]);
    expect(collectionChanges(before, new Set(['p1', 'p3']), 'p1')).toEqual([
      { project_id: 'p3', level: 'read' },
      { project_id: 'p2', level: 'none' },
    ]);
    expect(collectionChanges(new Set(), new Set(['p1']), 'p1')).toEqual([{ project_id: 'p1', level: 'write' }]);
    expect(collectionChanges(new Set(), new Set(['p1']), null)).toEqual([{ project_id: 'p1', level: 'read' }]);
  });
});

describe('the rule of a note', () => {
  it('no rule is not the private rule', () => {
    expect(noteRule(null)).toBeNull();
    expect(noteRule(undefined)).toBeNull();
    expect(noteRule([])).toEqual({ mode: 'private', project_ids: [] });
    expect(noteRule(['*', 'p1'])).toEqual({ mode: 'shared', project_ids: [] });
    expect(noteRule(['p1'])).toEqual({ mode: 'projects', project_ids: ['p1'] });
  });

  it('a choice is complete with a mode and, for specific projects, at least one', () => {
    expect(pickedRule(null, new Set(['p1']))).toBeNull();
    expect(pickedRule('projects', new Set())).toBeNull();
    expect(pickedRule('projects', new Set(['p1']))).toEqual({ mode: 'projects', project_ids: ['p1'] });
    // Ticks left from another option are not sent.
    expect(pickedRule('private', new Set(['p1']))).toEqual({ mode: 'private', project_ids: [] });
  });

  it('compares rules whatever the order of the projects', () => {
    const rule = (...project_ids: string[]) => ({ mode: 'projects' as const, project_ids });
    expect(sameRule(rule('p1', 'p2'), rule('p2', 'p1'))).toBe(true);
    expect(sameRule(rule('p1'), rule('p1', 'p2'))).toBe(false);
    expect(sameRule(rule('p1'), { mode: 'shared', project_ids: [] })).toBe(false);
    expect(sameRule(null, { mode: 'private', project_ids: [] })).toBe(false);
    expect(sameRule(null, null)).toBe(true);
  });
});
