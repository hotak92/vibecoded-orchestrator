// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { allSectionIds } from '$lib/layout/section-nav';
import { advancedOnlySectionLabel, prefsSectionGroups, prefsHelpFor, prefsSectionQuery, PREFS_SUBPAGE_SECTIONS } from './prefs-sections';

describe('prefsSectionGroups', () => {
  it('Advanced settings off: only the basic groups, none purple', () => {
    const groups = prefsSectionGroups(false);
    expect(groups.map((g) => g.label)).toEqual(['General', 'Accounts and keys', 'Other AI providers']);
    expect(groups.some((g) => g.advanced || g.items.some((i) => i.advanced))).toBe(false);
    expect(allSectionIds(groups)).toContain('update-options');
    expect(allSectionIds(groups)).not.toContain('hardware');
  });

  it('Advanced settings on: the basic groups first, then the three purple groups', () => {
    const groups = prefsSectionGroups(true);
    expect(groups.map((g) => g.label)).toEqual([
      'General',
      'Accounts and keys',
      'Other AI providers',
      'Memory and search',
      'AI usage',
      'This computer',
    ]);
    for (const g of groups.slice(3)) {
      expect(g.advanced).toBe(true);
      expect(g.items.every((i) => i.advanced === true)).toBe(true);
    }
    expect(groups.slice(0, 3).some((g) => g.items.some((i) => i.advanced))).toBe(false);
  });

  it('every section id is unique', () => {
    const ids = allSectionIds(prefsSectionGroups(true));
    expect(new Set(ids).size).toBe(ids.length);
  });

  it('every former sub-page redirects to a section that exists', () => {
    const ids = allSectionIds(prefsSectionGroups(true));
    for (const id of Object.values(PREFS_SUBPAGE_SECTIONS)) expect(ids).toContain(id);
  });
});

describe('prefsHelpFor', () => {
  it("returns the section's group help, or null", () => {
    expect(prefsHelpFor('hardware')).toBe('computer');
    expect(prefsHelpFor('kg-summaries')).toBe('memory');
    expect(prefsHelpFor('chat-model-context')).toBe('ai');
    expect(prefsHelpFor('providers')).toBe('providers');
    expect(prefsHelpFor('update-options')).toBeNull();
    expect(prefsHelpFor('nope')).toBeNull();
  });
});

describe('advancedOnlySectionLabel', () => {
  it('names an Advanced-only section', () => {
    expect(advancedOnlySectionLabel('retrieval')).toBe('Retrieval tuning');
    expect(advancedOnlySectionLabel('claude-accounts')).toBe('Claude accounts');
  });
  it('is null for a basic section and for an unknown id', () => {
    expect(advancedOnlySectionLabel('update-options')).toBeNull();
    expect(advancedOnlySectionLabel('nope')).toBeNull();
  });
});

describe('prefsSectionQuery', () => {
  it('builds the section query and keeps other parameters', () => {
    expect(prefsSectionQuery('update-options')).toBe('section=update-options');
    expect(prefsSectionQuery('weaviate-untracked', '?project=a&section=old')).toBe(
      'project=a&section=weaviate-untracked',
    );
  });
});
