// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// What the launcher's Store page (`routes/store/+page.svelte`) lists — the
// ONE home of that decision (owner ruling 2026-11-12, extended by the
// approved GUI mockup of 2026-12: MAO joins the announced products).
//
//   1. The announced products, declared below in `STORE_COMING_SOON`:
//      MAO ("In development"), Transcrypt and Coordination ("Coming soon").
//      None has an install, buy or activate action: their one button is
//      disabled.
//   2. Any PAID module the L0 catalog (`list_module_catalog`, entries whose
//      `manifest_source` is `L0:<id>`) lists that is not one of the above.
//      None is listed today; the path stays so a real paid module published
//      to L0 later renders here with no launcher change. Its card sends the
//      user to the Modules page, where install and licensing live.
//
// Never listed: free modules, bundled modules and subcomponents. The RL
// reranker is free and bundled since v0.2.106, so it is not a store item;
// it is managed from the Modules page tile and the project's RL panel.
//
// Pictures and accent colours come from `$lib/mascots` (keyed by `id`).

import type { HomePrimary, HomeStatusTone } from './home-catalog-view';
import type { ModuleCatalogEntry } from './types/launcher';

export type StoreAvailability = 'coming_soon' | 'catalog';

export interface StoreEntry {
  id: string;
  name: string;
  desc: string;
  /** Empty for coming-soon entries (nothing is released yet). */
  version: string;
  availability: StoreAvailability;
  /** The catalog `kind` for a catalog entry; `coming_soon` for the announced ones. */
  catalogKind: ModuleCatalogEntry['kind'];
  /** Badge text ("In development", "Coming soon", "Available"). */
  statusLabel: string;
}

/** The announced products, in display order. Edit HERE only. */
export const STORE_COMING_SOON: readonly StoreEntry[] = Object.freeze([
  {
    id: 'mao',
    name: 'MAO',
    desc: 'A goal in plain words, a team of agents that carries it out.',
    version: '',
    availability: 'coming_soon',
    catalogKind: 'coming_soon',
    statusLabel: 'In development',
  },
  {
    id: 'transcrypt',
    name: 'Transcrypt',
    desc: 'Work by voice, routed to the right project.',
    version: '',
    availability: 'coming_soon',
    catalogKind: 'coming_soon',
    statusLabel: 'Coming soon',
  },
  {
    id: 'vct-coordination',
    name: 'Coordination',
    desc: 'A team channel for people and AI sessions.',
    version: '',
    availability: 'coming_soon',
    catalogKind: 'coming_soon',
    statusLabel: 'Coming soon',
  },
]);

/** True for a catalog entry the Store lists: a paid module published to L0. */
export function isStoreCatalogModule(m: ModuleCatalogEntry): boolean {
  return (
    m.manifest_source.startsWith('L0:') &&
    m.license_required &&
    m.kind !== 'bundled' &&
    m.kind !== 'subcomponent'
  );
}

/**
 * The Store's entries: the declared coming-soon products first, then every
 * paid L0 module that is not one of them (a catalog record for an announced
 * id never replaces its coming-soon card).
 */
export function storeEntries(catalog: readonly ModuleCatalogEntry[]): StoreEntry[] {
  const declared = new Set(STORE_COMING_SOON.map((e) => e.id));
  const fromCatalog = catalog
    .filter((m) => isStoreCatalogModule(m) && !declared.has(m.id))
    .map<StoreEntry>((m) => ({
      id: m.id,
      name: m.name,
      desc: m.description,
      version: m.version,
      availability: 'catalog',
      catalogKind: m.kind,
      statusLabel: 'Available',
    }));
  return [...STORE_COMING_SOON.map((e) => ({ ...e })), ...fromCatalog];
}

/** How a store card is drawn with the shared tool card: announced products
 *  get the disabled "Coming soon" button; a paid catalog module gets one quiet
 *  button that opens the Modules page. */
export function storeCardView(entry: StoreEntry): {
  primary: HomePrimary;
  statusTone: HomeStatusTone;
  openLabel: string;
} {
  return entry.availability === 'coming_soon'
    ? { primary: 'coming-soon', statusTone: 'muted', openLabel: '' }
    : { primary: 'open', statusTone: 'available', openLabel: 'View in Modules' };
}
