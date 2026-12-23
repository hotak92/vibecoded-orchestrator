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
  networkBindHostSwitchDisabled,
  networkBindHostWarning,
  resolveBindAll,
  setNetworkBindHost,
  unreadableNetworkBindHost,
} from './network-bind-host';

type State = import('./network-bind-host').NetworkBindHostState;

const off: State = { stored: BIND_HOST_LOOPBACK, bind_all: false, stored_invalid: false };
const on: State = { ...off, stored: BIND_HOST_ALL, bind_all: true };
/** No row at all: the shipped default. */
const noRow: State = { ...off, stored: null };
/** A hand-edited row: the installer reads it as loopback. */
const broken: State = { stored: '::', bind_all: false, stored_invalid: true };
/** The read itself failed: the stored value is NOT known. */
const unreadable = unreadableNetworkBindHost('database is locked');

const UPDATE = /python install\.py --update/;

describe('network exposure switch (v0.2.111 PN-6)', () => {
  beforeEach(() => vi.mocked(invoke).mockReset());

  it('renders OFF, disabled, before the backend answers and when it cannot be reached', () => {
    // Loopback is the shipped default: a toggle that flashed ON would claim
    // the services are exposed while they are not.
    expect(resolveBindAll(null)).toBe(false);
    expect(resolveBindAll(undefined)).toBe(false);
    expect(DEFAULT_BIND_ALL).toBe(false);
    // …but "not read yet" is not "Off": nothing can be written over it.
    expect(networkBindHostSwitchDisabled(null)).toBe(true);
    expect(networkBindHostSwitchDisabled(undefined)).toBe(true);
  });

  it('honours the stored state in both directions', () => {
    expect(resolveBindAll(on)).toBe(true);
    expect(resolveBindAll(off)).toBe(false);
    expect(resolveBindAll(noRow)).toBe(false);
    // The backend answers bind_all=false for a broken (hand-edited) row.
    expect(resolveBindAll(broken)).toBe(false);
    // An unreadable setting is never rendered as ON.
    expect(resolveBindAll(unreadable)).toBe(false);
  });

  it('stores only the two values the backend accepts', () => {
    expect(bindHostValue(true)).toBe('0.0.0.0');
    expect(bindHostValue(false)).toBe('127.0.0.1');
  });

  it('always warns that the knowledge graph has no password', () => {
    expect(networkBindHostWarning()).toMatch(/knowledge graph .* has no password/i);
  });

  it('every state says when a change takes effect, and never claims what is live now', () => {
    // The launcher cannot read the RUNNING services: it only knows the stored
    // row, which install.py applies at the next update. So no hint may say
    // the services answer (or stop answering) other devices today.
    const hints = {
      loading: networkBindHostHint(null),
      on: networkBindHostHint(on),
      off: networkBindHostHint(off),
      noRow: networkBindHostHint(noRow),
      broken: networkBindHostHint(broken),
      unreadable: networkBindHostHint(unreadable),
    };
    for (const [name, hint] of Object.entries(hints)) {
      expect(hint, name).toMatch(UPDATE);
      expect(hint, name).not.toMatch(/^(On|Off): /);
    }
    // The four known states all say the running services do not move before
    // the update has run; the unreadable one says nothing about them at all.
    for (const name of ['on', 'off', 'noRow', 'broken'] as const) {
      expect(hints[name], name).toMatch(/Until then the running services are unchanged/);
    }
    expect(hints.unreadable).not.toMatch(/this computer only|other devices on your network/);
    expect(hints.loading).toMatch(/Reading the stored setting/);
  });

  it('ON: stored, and the running services are unchanged until the update', () => {
    const hint = networkBindHostHint(on);
    expect(hint).toMatch(/Stored: on/);
    expect(hint).toMatch(/after the next python install\.py --update \(or the launcher’s update\)/i);
    expect(hint).toMatch(/answer other devices on your network/);
    expect(hint).toMatch(/Until then the running services are unchanged/);
  });

  it('OFF after ON: still reachable by other devices until the update', () => {
    const hint = networkBindHostHint(off);
    expect(hint).toMatch(/Stored: off/);
    expect(hint).toMatch(/answer this computer only/);
    expect(hint).toMatch(/if they were allowed before, other devices can still reach them/);
    expect(networkBindHostHint(noRow)).toMatch(/Stored: off \(the default\)/);
  });

  it('an invalid stored value: named, and what the update will make of it', () => {
    const hint = networkBindHostHint(broken);
    expect(hint).toMatch(/stored value \(::\) is not one VCO wrote/);
    expect(hint).toMatch(UPDATE);
    expect(hint).toMatch(/answer this computer only/);
    expect(hint).toMatch(/Until then the running services are unchanged/);
    expect(hint).not.toMatch(/this computer only until you switch/);
  });

  it('an unreadable setting is an error state, never "Off"', () => {
    expect(networkBindHostSwitchDisabled(unreadable)).toBe(true);
    const hint = networkBindHostHint(unreadable);
    expect(hint).toMatch(/could not read the stored setting/);
    expect(hint).toContain('database is locked');
    expect(hint).not.toMatch(/this computer only/);
  });

  it('states the native server caveat on Windows and macOS only', () => {
    for (const [platform, os] of [['Win32', 'Windows'], ['MacIntel', 'macOS'], ['darwin', 'macOS']]) {
      const hint = networkBindHostHint(off, platform);
      expect(hint).toContain(`On ${os}, the native local model server binds 0.0.0.0`);
      expect(hint).toMatch(/API key gates access/);
    }
    expect(networkBindHostHint(off, 'Linux')).not.toMatch(/native local model server/);
  });

  it('the switch is enabled only once the stored value was read', () => {
    expect(networkBindHostSwitchDisabled(null)).toBe(true);
    expect(networkBindHostSwitchDisabled(unreadable)).toBe(true);
    expect(networkBindHostSwitchDisabled(off)).toBe(false);
    expect(networkBindHostSwitchDisabled(on)).toBe(false);
    // A broken row IS known (the installer reads it as loopback): the user
    // may replace it with one of the two values.
    expect(networkBindHostSwitchDisabled(broken)).toBe(false);
  });

  it('sends the value through set_network_bind_host and returns the stored state', async () => {
    vi.mocked(invoke).mockResolvedValueOnce(on);
    await expect(setNetworkBindHost(true)).resolves.toEqual(on);
    expect(invoke).toHaveBeenCalledWith('set_network_bind_host', { value: '0.0.0.0' });
  });
});
