// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Home card rules (home-catalog-view.ts): advanced-mode visibility, filter,
// search, and plain status wording. Each rule is pinned for both the show and
// the hide case.

import { describe, expect, it } from 'vitest';
import {
  cardButtons,
  homeCardAction,
  cardSummary,
  comingSoonDetail,
  displayVersion,
  filterHomeCards,
  homePrimaryAction,
  homeStatusLabel,
  homeStatusTone,
  isInternalComponent,
  isVisibleForMode,
  matchesFilter,
  matchesSearch,
  needsAttention,
} from './home-catalog-view';

interface Item {
  id: string;
  name: string;
  description: string;
  kind: string;
}

const item = (id: string, kind: string, name = id, description = ''): Item => ({
  id,
  name,
  description,
  kind,
});

const CATALOG: Item[] = [
  item('app', 'bundled', 'Launcher', 'Desktop app'),
  item('core', 'bundled', 'Core', 'The engine'),
  item('memory', 'subcomponent', 'Memory', 'Remembers notes'),
  item('search', 'subcomponent', 'Search', 'Finds code'),
  item('addon', 'available', 'Add-on', 'Installable extra'),
  item('old', 'update_available', 'Old add-on', 'Needs an update'),
  item('gone', 'broken', 'Broken add-on', 'Files missing'),
  item('later', 'coming_soon', 'Later', 'Not shipped yet'),
];

const pick = (i: Item) => i;
const ids = (items: Item[]) => items.map((i) => i.id);

describe('advanced-mode visibility', () => {
  it('an internal component (subcomponent) is hidden in basic mode', () => {
    expect(isInternalComponent('subcomponent')).toBe(true);
    expect(isVisibleForMode('subcomponent', false)).toBe(false);
  });

  it('an internal component is shown with Advanced settings on', () => {
    expect(isVisibleForMode('subcomponent', true)).toBe(true);
  });

  it('user-facing kinds are shown in basic mode', () => {
    for (const kind of ['bundled', 'available', 'installed', 'coming_soon']) {
      expect(isInternalComponent(kind)).toBe(false);
      expect(isVisibleForMode(kind, false)).toBe(true);
    }
  });

  it('entries needing attention stay visible in basic mode', () => {
    for (const kind of ['broken', 'error', 'update_available']) {
      expect(needsAttention(kind)).toBe(true);
      expect(isVisibleForMode(kind, false)).toBe(true);
    }
    expect(needsAttention('installed')).toBe(false);
    expect(needsAttention(undefined)).toBe(false);
  });
});

describe('filter', () => {
  it('"all" keeps every kind', () => {
    for (const i of CATALOG) expect(matchesFilter(i.kind, 'all')).toBe(true);
  });

  it('"installed" keeps what is on the machine and drops the rest', () => {
    for (const kind of ['bundled', 'installed', 'subcomponent', 'update_available', 'broken', 'error']) {
      expect(matchesFilter(kind, 'installed')).toBe(true);
    }
    expect(matchesFilter('available', 'installed')).toBe(false);
    expect(matchesFilter('coming_soon', 'installed')).toBe(false);
  });

  it('"available" keeps only what can be installed now (not coming soon)', () => {
    expect(matchesFilter('available', 'available')).toBe(true);
    expect(matchesFilter('coming_soon', 'available')).toBe(false);
    expect(matchesFilter('installed', 'available')).toBe(false);
  });
});

describe('search', () => {
  const e = { id: 'code-graph', name: 'Code Graph', description: 'AST analysis', summary: 'Knows what calls what' };

  it('matches name, id, summary and description, case-insensitively', () => {
    expect(matchesSearch(e, 'code')).toBe(true);
    expect(matchesSearch(e, 'GRAPH')).toBe(true);
    expect(matchesSearch(e, 'ast ana')).toBe(true);
    expect(matchesSearch(e, 'calls what')).toBe(true);
  });

  it('drops an entry that matches nothing', () => {
    expect(matchesSearch(e, 'reranker')).toBe(false);
  });

  it('an empty or blank query matches everything', () => {
    expect(matchesSearch(e, '')).toBe(true);
    expect(matchesSearch(e, '   ')).toBe(true);
  });

  it('tolerates a missing description', () => {
    expect(matchesSearch({ id: 'x', name: 'X', description: null }, 'x')).toBe(true);
  });
});

describe('filterHomeCards', () => {
  it('basic mode hides internal components and counts them', () => {
    const r = filterHomeCards(CATALOG, { filter: 'all', query: '', showAdvanced: false }, pick);
    expect(ids(r.visible)).toEqual(['app', 'core', 'addon', 'old', 'gone', 'later']);
    expect(r.hiddenInternal).toBe(2);
  });

  it('advanced mode shows everything, the internal components grouped last', () => {
    const r = filterHomeCards(CATALOG, { filter: 'all', query: '', showAdvanced: true }, pick);
    expect(ids(r.visible)).toEqual(['app', 'core', 'addon', 'old', 'gone', 'later', 'memory', 'search']);
    expect(r.hiddenInternal).toBe(0);
  });

  it('only counts hidden entries that the filter and search would have kept', () => {
    const r = filterHomeCards(CATALOG, { filter: 'all', query: 'memory', showAdvanced: false }, pick);
    expect(r.visible).toEqual([]);
    expect(r.hiddenInternal).toBe(1);
    const none = filterHomeCards(CATALOG, { filter: 'available', query: '', showAdvanced: false }, pick);
    expect(ids(none.visible)).toEqual(['addon']);
    expect(none.hiddenInternal).toBe(0);
  });

  it('combines filter and search', () => {
    const r = filterHomeCards(CATALOG, { filter: 'installed', query: 'add-on', showAdvanced: false }, pick);
    expect(ids(r.visible)).toEqual(['old', 'gone']);
  });

  it('an empty catalog stays empty', () => {
    const r = filterHomeCards([] as Item[], { filter: 'all', query: '', showAdvanced: false }, pick);
    expect(r).toEqual({ visible: [], hiddenInternal: 0 });
  });
});

describe('status wording', () => {
  it('has a plain label for every kind', () => {
    expect(homeStatusLabel('bundled')).toBe('Built in');
    expect(homeStatusLabel('installed')).toBe('Installed');
    expect(homeStatusLabel('update_available')).toBe('Update available');
    expect(homeStatusLabel('broken')).toBe('Files missing');
    expect(homeStatusLabel('error')).toBe('Install failed');
    expect(homeStatusLabel('subcomponent')).toBe('Included');
    expect(homeStatusLabel('coming_soon')).toBe('Coming soon');
    expect(homeStatusLabel('available')).toBe('Available');
  });

  it('tones attention kinds as warning / danger', () => {
    expect(homeStatusTone('update_available')).toBe('warning');
    expect(homeStatusTone('broken')).toBe('danger');
    expect(homeStatusTone('error')).toBe('danger');
    expect(homeStatusTone('installed')).toBe('ok');
    expect(homeStatusTone('coming_soon')).toBe('muted');
    expect(homeStatusTone('available')).toBe('available');
  });

  it('coming-soon detail joins tier and target, or is null', () => {
    expect(comingSoonDetail('pro', 'Q3 2026')).toBe('PRO · Q3 2026');
    expect(comingSoonDetail('pro', '')).toBe('PRO');
    expect(comingSoonDetail(undefined, undefined)).toBeNull();
  });
});

describe('primary button', () => {
  const base = { id: 'x', kind: 'installed', ctaRoute: '', hasAction: false, orchestratorInstalled: false };

  it('coming soon can never be installed, even with an action', () => {
    expect(homePrimaryAction({ ...base, kind: 'coming_soon', hasAction: true })).toBe('coming-soon');
  });

  it('the orchestrator opens its dashboard only once it is running', () => {
    expect(homePrimaryAction({ ...base, id: 'orchestrator', kind: 'bundled', orchestratorInstalled: true })).toBe('dashboard');
    expect(homePrimaryAction({ ...base, id: 'orchestrator', kind: 'bundled' })).toBe('details');
  });

  it('an included component opens its page only when it has one', () => {
    expect(homePrimaryAction({ ...base, kind: 'subcomponent', ctaRoute: '/kg' })).toBe('open');
    expect(homePrimaryAction({ ...base, kind: 'subcomponent' })).toBe('details');
  });

  it('a module with a resolved action shows it, otherwise details', () => {
    expect(homePrimaryAction({ ...base, kind: 'update_available', hasAction: true })).toBe('module-action');
    expect(homePrimaryAction({ ...base, kind: 'installed' })).toBe('details');
  });
});

describe('version and summary', () => {
  it('prefixes numeric versions, keeps text ones, hides missing ones', () => {
    expect(displayVersion('0.2.109')).toBe('v0.2.109');
    expect(displayVersion('dev')).toBe('dev');
    expect(displayVersion('')).toBeNull();
    expect(displayVersion(undefined)).toBeNull();
  });

  it('uses a plain line for built-in ids and the catalog text otherwise', () => {
    expect(cardSummary('orchestrator', 'hooks, agents, skills')).not.toBe('hooks, agents, skills');
    expect(cardSummary('some-module', '  Does a thing.  ')).toBe('Does a thing.');
    expect(cardSummary('some-module', undefined)).toBe('');
  });
});

describe('cardButtons: the buttons each card shows (approved mockup)', () => {
  it('a module action is the filled main button, with a compact Details beside it', () => {
    expect(cardButtons('module-action')).toEqual({ main: 'action', details: 'compact' });
  });

  it('an included component opens its page and has no Details', () => {
    expect(cardButtons('open')).toEqual({ main: 'open', details: 'none' });
  });

  it('a coming-soon entry has only its disabled button', () => {
    expect(cardButtons('coming-soon')).toEqual({ main: 'coming-soon', details: 'none' });
  });

  it('the orchestrator (dashboard) and plain cards show Details only', () => {
    expect(cardButtons('dashboard')).toEqual({ main: null, details: 'full' });
    expect(cardButtons('details')).toEqual({ main: null, details: 'full' });
  });
});

describe('homeCardAction: an available module offers Install (approved mockup)', () => {
  const UPDATE = { label: 'Update', method: 'update' as const };
  const REINSTALL = { label: 'Reinstall', method: 'install' as const };
  const FALLBACK_INSTALL = { label: 'Install', method: 'install' as const };

  it('available → Install through the shared install flow, shown as Install + compact Details', () => {
    const got = homeCardAction('available', null);
    expect(got).toEqual({ action: { label: 'Install', method: 'install' }, viaInstallFlow: true });
    const primary = homePrimaryAction({
      id: 'vct-rl-reranker',
      kind: 'available',
      hasAction: got.action !== null,
      orchestratorInstalled: true,
    });
    expect(primary).toBe('module-action');
    expect(cardButtons(primary)).toEqual({ main: 'action', details: 'compact' });
  });

  it('broken / error / update_available keep their project-scoped action and path', () => {
    expect(homeCardAction('update_available', UPDATE)).toEqual({ action: UPDATE, viaInstallFlow: false });
    expect(homeCardAction('broken', REINSTALL)).toEqual({ action: REINSTALL, viaInstallFlow: false });
    // update_available with no row for this project: the existing Install fallback, not the flow.
    expect(homeCardAction('update_available', FALLBACK_INSTALL)).toEqual({ action: FALLBACK_INSTALL, viaInstallFlow: false });
  });

  it('no action for built-in, installed, included or coming-soon entries', () => {
    for (const kind of ['bundled', 'installed', 'subcomponent', 'coming_soon', undefined]) {
      expect(homeCardAction(kind, null)).toEqual({ action: null, viaInstallFlow: false });
    }
  });
});
