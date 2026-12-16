// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// v0.2.111 (PN-6, owner ruling 2026-12-16) — Preferences → Services: "Allow
// other devices on my network to reach VCO's services". The `app_state` row
// `network.bind_host` that `vco_lib/compose_env.py::network_bind_host` reads
// into `VCT_BIND_HOST` at install/update: loopback (`127.0.0.1`) unless the
// user opts in, then every interface (`0.0.0.0`).
//
// The pure half lives here so vitest can pin it (same shape as
// engine-autostart.ts): the value written for the switch, the checkbox
// state to render, and the lines under it — plus the two commands.

import { invoke } from '$lib/tauri';

/** What the `get_network_bind_host` command answers
 *  (`commands/network_bind_host.rs::NetworkBindHostState`). */
export interface NetworkBindHostState {
  /** The stored value (`null` = no row: the default applies). */
  stored: string | null;
  /** Whether the services are published on every interface. */
  bind_all: boolean;
  /** A stored value that is neither of the two: the default applies. */
  stored_invalid: boolean;
}

/** MUST MATCH `commands/network_bind_host.rs::BIND_HOST_ALL`
 *  and `vco_lib/compose_env.py::BIND_HOST_ALL`. */
export const BIND_HOST_ALL = '0.0.0.0';

/** MUST MATCH `commands/network_bind_host.rs::BIND_HOST_LOOPBACK`
 *  and `vco_lib/compose_env.py::BIND_HOST_LOOPBACK`. */
export const BIND_HOST_LOOPBACK = '127.0.0.1';

/** Shipped default: OFF — the services answer this machine only. */
export const DEFAULT_BIND_ALL = false;

/**
 * The value the switch stores: `enabled` = every interface. Only these two
 * strings are ever sent — the backend refuses anything else.
 */
export function bindHostValue(enabled: boolean): string {
  return enabled ? BIND_HOST_ALL : BIND_HOST_LOOPBACK;
}

/**
 * The checkbox state to render. `null` (not answered yet, command
 * unreachable) is the shipped default, never "on": a toggle that flashed ON
 * would say the services are exposed while they are not.
 */
export function resolveBindAll(loaded: NetworkBindHostState | null | undefined): boolean {
  return typeof loaded?.bind_all === 'boolean' ? loaded.bind_all : DEFAULT_BIND_ALL;
}

/** The warning shown beside the switch, in both states. */
export function networkBindHostWarning(): string {
  return "The knowledge graph (Weaviate) has no password: with this on, any device that can reach this computer can read and change it.";
}

/**
 * The one-line hint under the toggle: what the state means and when it takes
 * effect — the installer reads the row, so nothing changes until the next
 * update.
 */
export function networkBindHostHint(loaded: NetworkBindHostState | null | undefined): string {
  if (loaded?.stored_invalid) {
    return `The stored value is not one VCO wrote (${loaded.stored ?? ''}). VCO keeps the services on this computer only until you switch this.`;
  }
  return resolveBindAll(loaded)
    ? 'On: after the next python install.py --update (or the launcher’s update), VCO’s services answer other devices on your network.'
    : 'Off: VCO’s services answer this computer only (the default).';
}

/** The two commands (`commands/network_bind_host.rs`). The write sends one
 *  of the two values above; the backend refuses anything else and answers
 *  with the stored state. */
export async function getNetworkBindHost(): Promise<NetworkBindHostState> {
  return invoke<NetworkBindHostState>('get_network_bind_host');
}

export async function setNetworkBindHost(enabled: boolean): Promise<NetworkBindHostState> {
  return invoke<NetworkBindHostState>('set_network_bind_host', { value: bindHostValue(enabled) });
}
