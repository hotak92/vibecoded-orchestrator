// SPDX-License-Identifier: AGPL-3.0-or-later
// The Store lists the announced products (MAO in development, Transcrypt and
// Coordination coming soon), none with an enabled action, plus any paid
// module the L0 catalog publishes later (owner ruling 2026-11-12, extended by
// the approved GUI mockup).
import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { STORE_COMING_SOON, isStoreCatalogModule, storeCardView, storeEntries } from './store-catalog';
import { cardButtons } from './home-catalog-view';
import { mascotFor } from './mascots';
import type { ModuleCatalogEntry } from './types/launcher';

function entry(over: Partial<ModuleCatalogEntry>): ModuleCatalogEntry {
  return {
    id: 'x',
    name: 'X',
    version: '1.0.0',
    description: 'desc',
    category: '',
    tags: [],
    license_required: false,
    license_variant_ids: [],
    min_orchestrator_tier: 'free',
    compatibility_hosts: [],
    is_licensed: false,
    manifest_source: 'builtin',
    kind: 'available',
    parent_id: '',
    cta_route: '',
    ...over,
  } as ModuleCatalogEntry;
}

// What `list_module_catalog` returns today: the launcher, the orchestrator
// and its subcomponents, and the bundled (free) RL reranker.
const TODAY: ModuleCatalogEntry[] = [
  entry({ id: 'vct-launcher', kind: 'bundled' }),
  entry({ id: 'orchestrator', kind: 'bundled' }),
  entry({ id: 'knowledge-graph', kind: 'subcomponent' }),
  entry({ id: 'vct-rl-reranker', name: 'RL Reranker', kind: 'installed', manifest_source: '/repo/claude_mcp_servers/rl_reranker/vct-module.json' }),
];

const PAID_L0 = entry({
  id: 'vct-future-paid',
  name: 'Future Paid',
  version: '2.1.0',
  license_required: true,
  manifest_source: 'L0:vct-future-paid',
  kind: 'available',
});

const ANNOUNCED = ['mao', 'transcrypt', 'vct-coordination'];

describe('store catalog', () => {
  it('today the store lists exactly MAO, Transcrypt and Coordination, none released', () => {
    const got = storeEntries(TODAY);
    expect(got.map((e) => e.id)).toEqual(ANNOUNCED);
    expect(got.map((e) => e.name)).toEqual(['MAO', 'Transcrypt', 'Coordination']);
    expect(got.map((e) => e.statusLabel)).toEqual(['In development', 'Coming soon', 'Coming soon']);
    for (const e of got) {
      expect(e.availability).toBe('coming_soon');
      expect(e.catalogKind).toBe('coming_soon');
      expect(e.version).toBe('');
    }
    expect(STORE_COMING_SOON.map((e) => e.id)).toEqual(ANNOUNCED);
  });

  it('every announced product has its mascot; a paid catalog module falls back to neutral', () => {
    for (const id of ANNOUNCED) expect(mascotFor(id), id).not.toBeNull();
    expect(mascotFor(PAID_L0.id)).toBeNull();
  });

  it('the RL reranker is not a store item, even if an old paid L0 record lists it as bundled/free', () => {
    expect(storeEntries(TODAY).some((e) => e.id === 'vct-rl-reranker')).toBe(false);
    const freeL0 = entry({ id: 'vct-rl-reranker', manifest_source: 'L0:vct-rl-reranker', license_required: false });
    expect(isStoreCatalogModule(freeL0)).toBe(false);
  });

  it('a paid module published to L0 later still renders, after the announced ones', () => {
    const got = storeEntries([...TODAY, PAID_L0]);
    expect(got.map((e) => e.id)).toEqual([...ANNOUNCED, 'vct-future-paid']);
    const paid = got[3];
    expect(paid.availability).toBe('catalog');
    expect(paid.catalogKind).toBe('available');
    expect(paid.version).toBe('2.1.0');
    expect(paid.statusLabel).toBe('Available');
  });

  it('a catalog record for an announced id never replaces its coming-soon card', () => {
    const l0Transcrypt = entry({ id: 'transcrypt', license_required: true, manifest_source: 'L0:transcrypt' });
    const got = storeEntries([l0Transcrypt]);
    expect(got.map((e) => e.id)).toEqual(ANNOUNCED);
    expect(got[1].availability).toBe('coming_soon');
  });

  it('free, bundled and subcomponent records are never listed', () => {
    expect(isStoreCatalogModule(entry({ manifest_source: 'L0:a', license_required: true, kind: 'bundled' }))).toBe(false);
    expect(isStoreCatalogModule(entry({ manifest_source: 'L0:a', license_required: true, kind: 'subcomponent' }))).toBe(false);
    expect(isStoreCatalogModule(entry({ manifest_source: 'builtin', license_required: true }))).toBe(false);
    expect(isStoreCatalogModule(entry({ manifest_source: 'L0:a', license_required: true }))).toBe(true);
  });
});

describe('store cards', () => {
  it('announced products get only the disabled "Coming soon" button', () => {
    for (const e of storeEntries(TODAY)) {
      const view = storeCardView(e);
      expect(view.primary).toBe('coming-soon');
      expect(view.statusTone).toBe('muted');
      expect(cardButtons(view.primary)).toEqual({ main: 'coming-soon', details: 'none' });
    }
  });

  it('a paid L0 card gets one quiet button that opens the Modules page', () => {
    const view = storeCardView(storeEntries([PAID_L0])[3]);
    expect(view).toEqual({ primary: 'open', statusTone: 'available', openLabel: 'View in Modules' });
    expect(cardButtons(view.primary)).toEqual({ main: 'open', details: 'none' });
  });

  it('the card renders "coming-soon" as a disabled button and never a buy/install verb', () => {
    const card = readFileSync(
      fileURLToPath(new URL('./components/HomeToolCard.svelte', import.meta.url)),
      'utf8',
    );
    expect(card).toMatch(/disabled=\{buttons\.main === 'coming-soon'/);
    const page = readFileSync(
      fileURLToPath(new URL('../routes/store/+page.svelte', import.meta.url)),
      'utf8',
    );
    expect(page).toContain('storeCardView(');
    expect(page).not.toMatch(/\b(Buy|Activate)\b/);
  });
});
