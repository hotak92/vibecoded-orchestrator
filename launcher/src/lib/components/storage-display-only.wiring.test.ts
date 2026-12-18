// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// The v0.2.111 display-only local model files on the storage surfaces.
//
// Storage card (mounted for real; only the Tauri bridge, the folder picker
// and the toast store are faked): the `/models` stand-in volume, when the
// runtime has it, is labelled "Local model files" (never "Other") and offers
// NO "Use this for <service>" action, while every other detected volume
// still offers one per service. (The backend refuses it as well:
// `storage_ux::refuse_display_only_volume`.)
//
// Preferences → Volume location: the page renders the list through
// `VolumeLocationList.svelte` (its behaviour is pinned by
// `VolumeLocationList.test.ts`); mounting the whole preferences page is not
// practical, so the page's wiring is checked on its parsed AST.

// @vitest-environment jsdom

import { describe, it, expect, vi, afterEach } from 'vitest';
import { mount, unmount, tick } from 'svelte';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { parse } from 'svelte/compiler';
import { isIdent, walk } from '../test-support/wiring-ast';

const { invoke, toast } = vi.hoisted(() => ({
  invoke: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
}));
vi.mock('$lib/tauri', () => ({ invoke }));
vi.mock('$lib/stores/toast', () => ({ toast }));
vi.mock('$lib/dialog', () => ({ pickDirectory: vi.fn() }));

const { default: StorageSettingsCard } = await import('./StorageSettingsCard.svelte');

let app: ReturnType<typeof mount> | null = null;

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  invoke.mockReset();
});

const view = {
  config: { mode: 'named', bind_root: '', per_service_paths: {}, external_aliases: {} },
  config_path: '/home/u/.vct/storage.toml',
  synthesized_from_defaults: false,
  legacy_volumes: [
    {
      name: 'vco_ollama_data',
      mountpoint: '/v/vco_ollama_data/_data',
      driver: 'local',
      role: 'ollama',
      display_only: false,
    },
    {
      name: 'vco_local_models_data',
      mountpoint: '/v/vco_local_models_data/_data',
      driver: 'local',
      role: 'local_models',
      display_only: true,
    },
  ],
};

async function renderCard(shown: Record<string, unknown> = view) {
  invoke.mockImplementation(async (cmd: string) => {
    if (cmd === 'get_storage_config') return shown;
    throw new Error(`unexpected command ${cmd}`);
  });
  const target = document.createElement('div');
  document.body.appendChild(target);
  app = mount(StorageSettingsCard, { target, props: {} });
  for (let i = 0; i < 5; i++) await tick();
}

function legacyRow(name: string): HTMLTableRowElement {
  const row = [...document.querySelectorAll<HTMLTableRowElement>('tr')].find(
    (tr) => tr.querySelector('td code')?.textContent === name,
  );
  expect(row, `no detected-volume row for ${name}`).toBeTruthy();
  return row!;
}

describe('Storage card — the /models stand-in volume', () => {
  it('labels it "Local model files" and offers no Use-this-for action', async () => {
    await renderCard();
    const row = legacyRow('vco_local_models_data');
    expect(row.cells[1].textContent).toBe('Local model files');
    expect(row.querySelectorAll('button')).toHaveLength(0);
    expect(row.querySelector('[data-testid="legacy-display-only"]')).not.toBeNull();
  });

  it('still offers every service for a real data volume', async () => {
    await renderCard();
    const row = legacyRow('vco_ollama_data');
    expect(row.cells[1].textContent).toBe('Ollama models');
    const buttons = [...row.querySelectorAll('button')].map((b) => b.textContent?.trim());
    expect(buttons).toEqual(['weaviate', 'ollama', 'code_embed']);
    expect(row.querySelector('[data-testid="legacy-display-only"]')).toBeNull();
  });
});

// Review R2-L3: a /models mount the backend could not resolve no longer
// blocks the card. It loads, says why, and every row is display-only (the
// backend sends `display_only: true` for all of them).
describe('Storage card — local model files location unknown', () => {
  it('loads, shows the reason and offers no reuse action', async () => {
    toast.error.mockClear();
    await renderCard({
      ...view,
      local_models_error: 'VCT_LOCAL_MODELS_SOURCE names an undeclared volume',
      legacy_volumes: view.legacy_volumes.map((v) => ({ ...v, display_only: true })),
    });
    expect(toast.error).not.toHaveBeenCalled();
    const notice = document.querySelector('[data-testid="legacy-models-unknown"]');
    expect(notice?.textContent).toContain('undeclared volume');
    const row = legacyRow('vco_ollama_data');
    expect(row.querySelectorAll('button')).toHaveLength(0);
    expect(row.querySelector('[data-testid="legacy-display-only-unknown"]')).not.toBeNull();
  });
});

describe('Preferences → Volume location wiring', () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const PREFS = parse(
    readFileSync(resolve(here, '../../routes/preferences/+page.svelte'), 'utf8'),
    { modern: true },
  ) as unknown as Record<string, unknown>;

  it('renders the volume list through VolumeLocationList with the backend rows', () => {
    const uses = [...walk(PREFS.fragment)].filter(
      (n) => n.type === 'Component' && n.name === 'VolumeLocationList',
    );
    expect(uses, 'the page does not render VolumeLocationList').toHaveLength(1);
    const attrs = (uses[0].attributes as Record<string, unknown>[]) ?? [];
    const volumes = attrs.find((a) => a.name === 'volumes') as
      | { value: { expression: Record<string, unknown> } }
      | undefined;
    expect(volumes, 'VolumeLocationList gets no volumes').toBeTruthy();
    const expr = volumes!.value.expression;
    expect(expr.type).toBe('MemberExpression');
    expect(isIdent(expr.object, 'volumesConfig')).toBe(true);
    expect(isIdent(expr.property, 'volumes')).toBe(true);
    expect(attrs.some((a) => a.name === 'localModelsError')).toBe(true);
  });
});
