// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { allSectionIds } from '$lib/layout/section-nav';
import { advancedOnlySectionLabel, prefsSectionGroups, prefsHelpFor, prefsSectionQuery, PREFS_SUBPAGE_SECTIONS } from './prefs-sections';

describe('prefsSectionGroups', () => {
  it('Advanced settings off: only the basic groups, none purple', () => {
    const groups = prefsSectionGroups(false);
    expect(groups.map((g) => g.label)).toEqual(['General', 'Accounts and keys', 'Privacy', 'Other AI providers']);
    expect(groups.some((g) => g.advanced || g.items.some((i) => i.advanced))).toBe(false);
    expect(allSectionIds(groups)).toContain('update-options');
    expect(allSectionIds(groups)).not.toContain('hardware');
  });

  it('Advanced settings on: the basic groups first, then the three purple groups', () => {
    const groups = prefsSectionGroups(true);
    expect(groups.map((g) => g.label)).toEqual([
      'General',
      'Accounts and keys',
      'Privacy',
      'Other AI providers',
      'Memory and search',
      'AI usage',
      'This computer',
    ]);
    for (const g of groups.slice(4)) {
      expect(g.advanced).toBe(true);
      expect(g.items.every((i) => i.advanced === true)).toBe(true);
    }
    expect(groups.slice(0, 4).some((g) => g.items.some((i) => i.advanced))).toBe(false);
  });

  it('Privacy is a basic section, visible with Advanced settings off', () => {
    const groups = prefsSectionGroups(false);
    const privacy = groups.find((g) => g.label === 'Privacy');
    expect(privacy).toBeTruthy();
    expect(privacy!.advanced).toBeFalsy();
    expect(privacy!.items.map((i) => i.id)).toContain('privacy');
    expect(advancedOnlySectionLabel('privacy')).toBeNull();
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

describe('shipped texts name Preferences sections that exist (review M7)', () => {
  const read = (rel: string) => readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8').replace(/\\\s*\n\s*/g, '').replace(/\s+/g, ' ');
  const groups = prefsSectionGroups(true);
  const has = (group: string, section: string) =>
    groups.some((g) => g.label === group && g.items.some((i) => i.label === section));
  it.each([
    ['../components/OnboardingWizard.svelte', 'This computer', 'Volume location'],
    ['../glossary.ts', 'Memory and search', 'Embedding profile (global)'],
    ['../../../src-tauri/src/quit_dialog.rs', 'General', 'Closing the window'],
  ])('%s → %s → %s', (file, group, section) => {
    expect(read(file)).toContain(`Preferences → ${group} → ${section}`);
    expect(has(group, section)).toBe(true);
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
