// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import {
  BASIC_PROJECT_TABS,
  DEFAULT_PROJECT_TAB,
  isProjectTabVisible,
  resolveActiveProjectTab,
  visibleProjectTabs,
  type ProjectTabId,
} from './project-tabs';

const ALL: { id: ProjectTabId }[] = (
  [
    'identity',
    'secrets',
    'settings',
    'agents',
    'skills',
    'packs',
    'hooks',
    'permissions',
    'mcp',
    'access',
    'kg',
    'orchestrator_core',
  ] as ProjectTabId[]
).map((id) => ({ id }));

const basic = { advanced: false, isOrchestratorRoot: false };
const basicRoot = { advanced: false, isOrchestratorRoot: true };
const adv = { advanced: true, isOrchestratorRoot: false };
const advRoot = { advanced: true, isOrchestratorRoot: true };

describe('project tab visibility', () => {
  it('basic users see exactly Overview, Secrets and Settings', () => {
    expect(visibleProjectTabs(ALL, basic).map((t) => t.id)).toEqual(['identity', 'secrets', 'settings']);
    expect(BASIC_PROJECT_TABS).toEqual(['identity', 'secrets', 'settings']);
  });

  it('the orchestrator root adds nothing for a basic user', () => {
    expect(visibleProjectTabs(ALL, basicRoot).map((t) => t.id)).toEqual(['identity', 'secrets', 'settings']);
  });

  it('Advanced shows every tab except the root-only one on a normal project', () => {
    const ids = visibleProjectTabs(ALL, adv).map((t) => t.id);
    expect(ids).toHaveLength(ALL.length - 1);
    expect(ids).not.toContain('orchestrator_core');
  });

  it('Advanced on the orchestrator root shows every tab, in the declared order', () => {
    expect(visibleProjectTabs(ALL, advRoot)).toEqual(ALL);
  });

  it('a technical tab is hidden without Advanced and shown with it', () => {
    expect(isProjectTabVisible('hooks', basic)).toBe(false);
    expect(isProjectTabVisible('hooks', adv)).toBe(true);
  });
});

describe('resolveActiveProjectTab', () => {
  it('keeps a visible choice', () => {
    expect(resolveActiveProjectTab('settings', basic)).toBe('settings');
    expect(resolveActiveProjectTab('agents', adv)).toBe('agents');
  });

  it('falls back to Overview when Advanced is turned off on a technical tab', () => {
    expect(resolveActiveProjectTab('agents', basic)).toBe(DEFAULT_PROJECT_TAB);
    expect(DEFAULT_PROJECT_TAB).toBe('identity');
  });

  it('falls back to Overview for the root-only tab on a normal project', () => {
    expect(resolveActiveProjectTab('orchestrator_core', adv)).toBe('identity');
    expect(resolveActiveProjectTab('orchestrator_core', advRoot)).toBe('orchestrator_core');
  });
});
