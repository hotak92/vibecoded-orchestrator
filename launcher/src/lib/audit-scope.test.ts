// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import {
  AUDIT_ALL_FILTERS,
  SENTINEL_GLOBAL,
  SENTINEL_SHARED,
  auditProjectFilter,
} from './audit-scope';

describe('auditProjectFilter', () => {
  it('asks only for the selected project, whatever the "all" filter says', () => {
    expect(auditProjectFilter('project', 'a', 'all')).toBe('a');
    expect(auditProjectFilter('project', 'a', SENTINEL_SHARED)).toBe('a');
  });

  it('asks for every entry, or only shared / global ones, under All projects', () => {
    expect(auditProjectFilter('all', 'a', 'all')).toBeUndefined();
    expect(auditProjectFilter('all', 'a', SENTINEL_SHARED)).toBe('_user_shared_');
    expect(auditProjectFilter('all', null, SENTINEL_GLOBAL)).toBe('_global_');
  });

  it('keeps the shared and global filters reachable', () => {
    expect(AUDIT_ALL_FILTERS.map((f) => f.value)).toEqual(['all', SENTINEL_SHARED, SENTINEL_GLOBAL]);
  });
});
