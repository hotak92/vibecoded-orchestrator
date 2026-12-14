// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.111 — BEHAVIOURAL test of Preferences → "Keys per provider".
//
// Mounts the REAL `ProviderKeys.svelte` under jsdom against fake load / save /
// clear seams: a provider with several keys gets the radio, the per-key
// "Fallback" boxes and the provider switch, and each control saves the
// planned `(vendor, keys, fallback)` and re-reads; a provider with one key
// shows just that key; "Add another key" goes to the pre-filled Secrets form.

// @vitest-environment jsdom

import { describe, it, expect, afterEach, vi } from 'vitest';
import { mount, unmount, tick, type ComponentProps } from 'svelte';
import ProviderKeys from './ProviderKeys.svelte';
import type { VendorKeysAnswer, VendorKeysListing, VendorKeysRow } from '$lib/api/gateway_vendor_keys';

let app: ReturnType<typeof mount> | null = null;

function zai(over: Partial<VendorKeysRow> = {}): VendorKeysRow {
  return {
    vendor: 'zai',
    display: 'Z.ai',
    declared: ['glm_api_key'],
    entry: null,
    candidates: ['glm_api_key'],
    fallback: false,
    keys: [
      { name: 'glm_api_key', state: 'present', declared: true },
      { name: 'glm_api_key_2', state: 'present', declared: false },
    ],
    present: ['glm_api_key', 'glm_api_key_2'],
    next_free_name: 'glm_api_key_3',
    ...over,
  };
}

const kimi: VendorKeysRow = {
  vendor: 'kimi',
  display: 'Kimi Code',
  declared: ['kimi_api_key'],
  entry: null,
  candidates: ['kimi_api_key'],
  fallback: false,
  keys: [{ name: 'kimi_api_key', state: 'present', declared: true }],
  present: ['kimi_api_key'],
  next_free_name: 'kimi_api_key_2',
};

function listing(rows: VendorKeysRow[]): VendorKeysListing {
  return { ok: true, vendors: rows, unknown_entries: [], path: '/x/vendor-keys.json', gateway: { ok: false } };
}

async function flush() {
  for (let i = 0; i < 3; i++) {
    await tick();
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  await tick();
}

async function mountCard(props: ComponentProps<typeof ProviderKeys>) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  app = mount(ProviderKeys, { target, props });
  await flush();
}

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

const q = (id: string) => document.querySelector(`[data-testid="${id}"]`) as HTMLInputElement | null;

function fire(input: HTMLInputElement, checked: boolean) {
  input.checked = checked;
  input.dispatchEvent(new Event('change', { bubbles: true }));
}

describe('ProviderKeys.svelte', () => {
  it('several keys: radio, fallback boxes and switch; one key: just the key', async () => {
    const load = vi.fn(async (_discover: boolean) => listing([zai(), kimi]));
    await mountCard({ load, save: vi.fn(), clear: vi.fn() });
    // The fast read, then the discovery read.
    expect(load.mock.calls.map((c) => c[0])).toEqual([false, true]);
    expect(q('keys-use-zai-glm_api_key')?.checked).toBe(true);
    expect(q('keys-use-zai-glm_api_key_2')?.checked).toBe(false);
    expect(q('keys-fallback-zai-glm_api_key_2')?.checked).toBe(true);
    expect(q('keys-fallback-switch-zai')?.checked).toBe(false);
    expect(q('keys-use-kimi-kimi_api_key')).toBeNull();
    expect(q('keys-single-kimi')?.textContent).toContain('kimi_api_key');
    // No entry yet: no reset.
    expect(q('keys-reset-zai')).toBeNull();
  });

  it('choosing the other key saves it first, the old one as a fallback, then re-reads', async () => {
    let entry: VendorKeysRow['entry'] = null;
    const load = vi.fn(async (_discover: boolean) => listing([zai({ entry })]));
    const save = vi.fn(async (vendor: string, keys: string[], fallback: boolean): Promise<VendorKeysAnswer> => {
      entry = { keys, fallback };
      return { ok: true, vendor, entry };
    });
    await mountCard({ load, save, clear: vi.fn() });
    fire(q('keys-use-zai-glm_api_key_2')!, true);
    await flush();
    expect(save).toHaveBeenCalledWith('zai', ['glm_api_key_2', 'glm_api_key'], false);
    expect(load).toHaveBeenCalledTimes(3);
    expect(q('keys-use-zai-glm_api_key_2')?.checked).toBe(true);
    expect(q('keys-note-zai')?.textContent).toContain('next request');
    expect(q('keys-reset-zai')).not.toBeNull();
  });

  it('the provider switch saves the fallback flag', async () => {
    const save = vi.fn(async (): Promise<VendorKeysAnswer> => ({ ok: true }));
    await mountCard({ load: async () => listing([zai()]), save, clear: vi.fn() });
    fire(q('keys-fallback-switch-zai')!, true);
    await flush();
    expect(save).toHaveBeenCalledWith('zai', ['glm_api_key', 'glm_api_key_2'], true);
  });

  it('a refused save is reported and the stored state is shown again', async () => {
    const save = vi.fn(async (): Promise<VendorKeysAnswer> => ({ ok: false, error: 'a key name is not valid' }));
    await mountCard({ load: async () => listing([zai()]), save, clear: vi.fn() });
    fire(q('keys-use-zai-glm_api_key_2')!, true);
    await flush();
    expect(q('keys-note-zai')?.textContent).toContain('a key name is not valid');
    expect(q('keys-use-zai-glm_api_key')?.checked).toBe(true);
  });

  it('"Add another key" opens the Secrets form pre-filled with the next free name', async () => {
    const navigate = vi.fn();
    await mountCard({ load: async () => listing([zai()]), save: vi.fn(), clear: vi.fn(), navigate });
    (document.querySelector('[data-testid="keys-add-zai"]') as HTMLButtonElement).click();
    expect(navigate).toHaveBeenCalledWith('/preferences/secrets?add=glm_api_key_3');
  });

  it('"Back to the default key" clears the entry', async () => {
    const clear = vi.fn(async (): Promise<VendorKeysAnswer> => ({ ok: true, entry: null }));
    await mountCard({
      load: async () => listing([zai({ entry: { keys: ['glm_api_key_2'], fallback: false } })]),
      save: vi.fn(),
      clear,
    });
    (document.querySelector('[data-testid="keys-reset-zai"]') as HTMLButtonElement).click();
    await flush();
    expect(clear).toHaveBeenCalledWith('zai');
  });

  it('a failed read is surfaced, never an empty card', async () => {
    await mountCard({
      load: async () => {
        throw new Error('vco_lib.gateway_vendor_keys exited 1');
      },
      save: vi.fn(),
      clear: vi.fn(),
    });
    expect(document.querySelector('[role="alert"]')?.textContent).toContain('exited 1');
  });
});
