// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.111 — the pure model behind Preferences → Keys per provider, and the
// wire shape of the three Tauri commands.

import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('$lib/tauri', () => ({ invoke: vi.fn() }));

import { invoke } from '$lib/tauri';
import {
  addKeyHref,
  clearVendorKeys,
  keyBadge,
  planAfter,
  providerModel,
  providerStatus,
  saveNote,
  setVendorKeys,
  showVendorKeys,
  type GatewayVendorView,
  type VendorKeysRow,
} from './gateway_vendor_keys';

const invokeMock = vi.mocked(invoke);

function row(over: Partial<VendorKeysRow> = {}): VendorKeysRow {
  return {
    vendor: 'zai',
    display: 'Z.ai',
    declared: ['glm_api_key', 'ZAI_API_KEY'],
    entry: null,
    candidates: ['glm_api_key', 'ZAI_API_KEY'],
    fallback: false,
    ...over,
  };
}

const discovered = {
  keys: [
    { name: 'glm_api_key', state: 'present', declared: true },
    { name: 'ZAI_API_KEY', state: 'absent', declared: true },
    { name: 'glm_api_key_2', state: 'present', declared: false },
  ],
  present: ['glm_api_key', 'glm_api_key_2'],
  next_free_name: 'glm_api_key_3',
};

beforeEach(() => invokeMock.mockReset());

describe('commands', () => {
  it('send the names in order and one fallback flag', async () => {
    invokeMock.mockResolvedValue({ ok: true });
    await showVendorKeys(true);
    await setVendorKeys('zai', ['glm_api_key_2', 'glm_api_key'], true);
    await clearVendorKeys('zai');
    expect(invokeMock.mock.calls).toEqual([
      ['gateway_vendor_keys_show', { discover: true }],
      ['gateway_vendor_keys_set', { vendor: 'zai', keys: ['glm_api_key_2', 'glm_api_key'], fallback: true }],
      ['gateway_vendor_keys_clear', { vendor: 'zai' }],
    ]);
  });
});

describe('providerModel', () => {
  it('a provider with one key shows just that key, no controls', () => {
    const m = providerModel(row());
    expect(m.lines.map((l) => l.name)).toEqual(['glm_api_key']);
    expect(m.multi).toBe(false);
    expect(m.discovered).toBe(false);
  });

  it('without an entry: today\'s key is the one used, found others start ticked, fallback off', () => {
    const m = providerModel(row(discovered));
    expect(m.primary).toBe('glm_api_key');
    // The absent declared alias is not offered.
    expect(m.lines.map((l) => l.name)).toEqual(['glm_api_key', 'glm_api_key_2']);
    expect(m.fallbacks).toEqual(['glm_api_key_2']);
    expect(m.fallbackOn).toBe(false);
    expect(m.multi).toBe(true);
    expect(m.hasEntry).toBe(false);
  });

  it('with an entry: its order, its ticked fallbacks, its switch', () => {
    const m = providerModel(row({ ...discovered, entry: { keys: ['glm_api_key_2'], fallback: true } }));
    expect(m.primary).toBe('glm_api_key_2');
    expect(m.lines.map((l) => l.name)).toEqual(['glm_api_key_2', 'glm_api_key']);
    expect(m.fallbacks).toEqual([]);
    expect(m.fallbackOn).toBe(true);
    expect(m.hasEntry).toBe(true);
  });

  it('an entry naming a key the stores do not have still shows it, as not found', () => {
    const m = providerModel(
      row({ ...discovered, keys: [...discovered.keys, { name: 'glm_old', state: 'absent', declared: false }],
            entry: { keys: ['glm_old'], fallback: false } }),
    );
    expect(m.lines[0]).toMatchObject({ name: 'glm_old', found: 'absent' });
    expect(keyBadge(m.lines[0]).text).toBe('not found');
  });

  it('carries the gateway\'s in-use and cooling state per key', () => {
    const gw: GatewayVendorView = {
      fallback: true,
      in_use: 'glm_api_key_2',
      in_use_is_fallback: true,
      keys: [
        { name: 'glm_api_key', primary: true, state: 'cooling', cooling_until: '2026-12-14T18:00:00Z',
          reason: 'exhausted (HTTP 429)', in_use: false, used: true },
        { name: 'glm_api_key_2', primary: false, state: 'ok', cooling_until: null, reason: null,
          in_use: true, used: true },
      ],
    };
    const m = providerModel(row({ ...discovered, entry: { keys: ['glm_api_key', 'glm_api_key_2'], fallback: true } }), gw);
    expect(m.lines[0].coolingUntil).toBe('2026-12-14T18:00:00Z');
    expect(keyBadge(m.lines[0]).text).toMatch(/^cooling until /);
    expect(keyBadge(m.lines[1])).toEqual({ text: 'in use', tone: 'ok' });
    const status = providerStatus(m, gw, true);
    expect(status.text).toContain('In use: glm_api_key_2 (a fallback)');
    expect(status.text).toContain('glm_api_key is cooling until');
    expect(status.tone).toBe('warn');
  });
});

describe('planAfter', () => {
  const base = () =>
    providerModel(row({ ...discovered, keys: [...discovered.keys, { name: 'glm_api_key_3', state: 'present', declared: false }],
                        entry: { keys: ['glm_api_key', 'glm_api_key_2'], fallback: true } }));

  it('choosing a new key keeps the old one as a ticked fallback', () => {
    expect(planAfter(base(), { kind: 'primary', name: 'glm_api_key_2' })).toEqual({
      keys: ['glm_api_key_2', 'glm_api_key'],
      fallback: true,
    });
  });

  it('re-choosing the key in use changes nothing', () => {
    expect(planAfter(base(), { kind: 'primary', name: 'glm_api_key' })).toEqual({
      keys: ['glm_api_key', 'glm_api_key_2'],
      fallback: true,
    });
  });

  it('ticking and unticking a fallback, in the order shown', () => {
    expect(planAfter(base(), { kind: 'fallbackKey', name: 'glm_api_key_3', on: true }).keys).toEqual([
      'glm_api_key',
      'glm_api_key_2',
      'glm_api_key_3',
    ]);
    expect(planAfter(base(), { kind: 'fallbackKey', name: 'glm_api_key_2', on: false }).keys).toEqual([
      'glm_api_key',
    ]);
  });

  it('the provider switch keeps the ticked names (off = the chosen key only, at the gateway)', () => {
    expect(planAfter(base(), { kind: 'fallback', on: false })).toEqual({
      keys: ['glm_api_key', 'glm_api_key_2'],
      fallback: false,
    });
  });
});

describe('status and links', () => {
  it('without a gateway answer: what it WILL use', () => {
    const m = providerModel(row({ ...discovered, entry: { keys: ['glm_api_key', 'glm_api_key_2'], fallback: true } }));
    expect(providerStatus(m, null, false).text).toBe(
      'Uses glm_api_key, then glm_api_key_2 if it is refused when the gateway runs.',
    );
    const off = providerModel(row(discovered));
    expect(providerStatus(off, null, true).text).toBe('Uses glm_api_key.');
  });

  it('"Add another key" pre-fills the next free name, or is absent', () => {
    expect(addKeyHref({ nextFreeName: 'glm_api_key_3' })).toBe('/preferences/secrets?add=glm_api_key_3');
    expect(addKeyHref({ nextFreeName: null })).toBeNull();
  });

  it('the save note says when the change applies, or why it did not', () => {
    expect(saveNote('Z.ai', { ok: true }).text).toContain('next request');
    expect(saveNote('Z.ai', { ok: false, error: 'a key name is listed twice' })).toEqual({
      text: 'a key name is listed twice',
      tone: 'bad',
    });
    expect(saveNote('Z.ai', null).text).toContain('Nothing was changed');
  });
});
