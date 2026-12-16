// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/tauri', () => ({ invoke: vi.fn() }));

import { invoke } from '$lib/tauri';
import {
  BIND_HOST_ALL,
  BIND_HOST_LOOPBACK,
  DEFAULT_BIND_ALL,
  bindHostValue,
  networkBindHostHint,
  networkBindHostWarning,
  resolveBindAll,
  setNetworkBindHost,
} from './network-bind-host';

const off: import('./network-bind-host').NetworkBindHostState = {
  stored: BIND_HOST_LOOPBACK,
  bind_all: false,
  stored_invalid: false,
};
const on = { ...off, stored: BIND_HOST_ALL, bind_all: true };

describe('network exposure switch (v0.2.111 PN-6)', () => {
  beforeEach(() => vi.mocked(invoke).mockReset());

  it('renders OFF before the backend answers and when it cannot be reached', () => {
    // Loopback is the shipped default: a toggle that flashed ON would claim
    // the services are exposed while they are not.
    expect(resolveBindAll(null)).toBe(false);
    expect(resolveBindAll(undefined)).toBe(false);
    expect(DEFAULT_BIND_ALL).toBe(false);
  });

  it('honours the stored state in both directions', () => {
    expect(resolveBindAll(on)).toBe(true);
    expect(resolveBindAll(off)).toBe(false);
    // The backend answers bind_all=false for a broken (hand-edited) row.
    expect(resolveBindAll({ stored: '::', bind_all: false, stored_invalid: true })).toBe(false);
  });

  it('stores only the two values the backend accepts', () => {
    expect(bindHostValue(true)).toBe('0.0.0.0');
    expect(bindHostValue(false)).toBe('127.0.0.1');
  });

  it('always warns that the knowledge graph has no password', () => {
    expect(networkBindHostWarning()).toMatch(/knowledge graph .* has no password/i);
  });

  it('says when the switch takes effect, and what a broken row means', () => {
    expect(networkBindHostHint(on)).toMatch(/python install\.py --update/);
    expect(networkBindHostHint(off)).toMatch(/this computer only/i);
    expect(networkBindHostHint(null)).toEqual(networkBindHostHint(off));
    const broken = networkBindHostHint({ stored: '::', bind_all: false, stored_invalid: true });
    expect(broken).toMatch(/not one VCO wrote/);
    expect(broken).toMatch(/this computer only/);
  });

  it('sends the value through set_network_bind_host and returns the stored state', async () => {
    vi.mocked(invoke).mockResolvedValueOnce(on);
    await expect(setNetworkBindHost(true)).resolves.toEqual(on);
    expect(invoke).toHaveBeenCalledWith('set_network_bind_host', { value: '0.0.0.0' });
  });
});
