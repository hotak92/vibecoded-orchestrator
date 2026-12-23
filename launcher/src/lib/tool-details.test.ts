// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from 'vitest';
import {
  detailsActions,
  moduleActionBusyFallback,
  moduleActionHint,
  moduleActionSuccessVerb,
} from './tool-details';

const UPDATE = { label: 'Update', method: 'update' as const };
const INSTALL = { label: 'Install', method: 'install' as const };
const REINSTALL = { label: 'Reinstall', method: 'install' as const };
const RETRY = { label: 'Retry install', method: 'install' as const };

describe('detailsActions: which action block the drawer shows', () => {
  it('the installed orchestrator gets the launch block, whatever its module state', () => {
    expect(detailsActions({ id: 'orchestrator', kind: 'bundled', hasAction: false })).toBe('orchestrator');
    expect(detailsActions({ id: 'orchestrator', kind: 'broken', hasAction: true })).toBe('orchestrator');
  });

  it('an orchestrator not installed yet gets Install Free, not the launch block', () => {
    expect(detailsActions({ id: 'orchestrator', kind: 'available', hasAction: false })).toBe('orchestrator-install');
  });

  it('an actionable module gets its module action', () => {
    expect(detailsActions({ id: 'vct-rl-reranker', kind: 'update_available', hasAction: true })).toBe('module-action');
    expect(detailsActions({ id: 'vct-rl-reranker', kind: 'available', hasAction: true })).toBe('module-action');
  });

  it('a coming-soon tool gets the note and no action', () => {
    expect(detailsActions({ id: 'mao', kind: 'coming_soon', hasAction: false })).toBe('coming-soon');
    expect(detailsActions({ id: 'orchestrator', kind: 'coming_soon', hasAction: false })).toBe('coming-soon');
  });

  it('anything else shows status and version only (no launch block for other tools)', () => {
    expect(detailsActions({ id: 'vct-launcher', kind: 'bundled', hasAction: false })).toBe('none');
    expect(detailsActions({ id: 'knowledge-graph', kind: 'subcomponent', hasAction: false })).toBe('none');
    expect(detailsActions({ id: 'x', kind: undefined, hasAction: false })).toBe('none');
  });
});

describe('module action wording', () => {
  it('hint: pending wins, then update, install, reinstall', () => {
    expect(moduleActionHint(UPDATE, true)).toMatch(/^Checking whether/);
    expect(moduleActionHint(UPDATE, false)).toBe('A newer version is available for this module.');
    expect(moduleActionHint(INSTALL, false)).toBe('This module is not installed for the selected project.');
    expect(moduleActionHint(REINSTALL, false)).toBe('This module needs to be reinstalled to work.');
    expect(moduleActionHint(RETRY, false)).toBe('This module needs to be reinstalled to work.');
  });

  it('success verb follows the label, not only the method', () => {
    expect(moduleActionSuccessVerb(UPDATE)).toBe('updated');
    expect(moduleActionSuccessVerb(INSTALL)).toBe('installed');
    expect(moduleActionSuccessVerb(REINSTALL)).toBe('reinstalled');
    expect(moduleActionSuccessVerb(RETRY)).toBe('reinstalled');
  });

  it('busy fallback before the first progress event', () => {
    expect(moduleActionBusyFallback(UPDATE)).toBe('Updating…');
    expect(moduleActionBusyFallback(INSTALL)).toBe('Installing…');
    expect(moduleActionBusyFallback(null)).toBe('Installing…');
  });
});
