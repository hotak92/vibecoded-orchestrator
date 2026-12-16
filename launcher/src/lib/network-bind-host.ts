// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// v0.2.111 (PN-6, owner ruling 2026-12-16) — Preferences → Services: "Allow
// other devices on my network to reach VCO's services". The `app_state` row
// `network.bind_host` that `vco_lib/compose_env.py::network_bind_host` reads
// into `VCT_BIND_HOST` at install/update: loopback (`127.0.0.1`) unless the
// user opts in, then every interface (`0.0.0.0`).
//
// The launcher WRITES the row and never reads the running services: what it
// shows is the stored preference, applied by install.py at the next update.
//
// The pure half lives here so vitest can pin it (same shape as
// engine-autostart.ts): the value written for the switch, the checkbox
// state to render, when the switch is disabled (stored value not read), the
// lines under it — plus the two commands.

import { invoke } from '$lib/tauri';

/** What the `get_network_bind_host` command answers
 *  (`commands/network_bind_host.rs::NetworkBindHostState`). It describes the
 *  STORED preference only: the launcher cannot read the running services. */
export interface NetworkBindHostState {
  /** The stored value (`null` = no row: the default applies). */
  stored: string | null;
  /** Whether the stored preference asks for every interface. install.py
   *  applies it at the next update; this says nothing about what the running
   *  services do today. */
  bind_all: boolean;
  /** A stored value that is neither of the two: the installer reads it as
   *  loopback. */
  stored_invalid: boolean;
}

/** The read failed (the database could not be read): the stored value is NOT
 *  known. Neither "off" nor "on" may be shown or written for it. */
export interface NetworkBindHostUnreadable {
  unreadable: true;
  /** The command's error, shown to the user. */
  message: string;
}

export function unreadableNetworkBindHost(message: string): NetworkBindHostUnreadable {
  return { unreadable: true, message };
}

/** `null` / `undefined` = the command has not answered yet. */
export type NetworkBindHostRead = NetworkBindHostState | NetworkBindHostUnreadable | null | undefined;

function isUnreadable(loaded: NetworkBindHostRead): loaded is NetworkBindHostUnreadable {
  return typeof loaded === 'object' && loaded !== null && 'unreadable' in loaded && loaded.unreadable === true;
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
 * The checkbox state to render. Not answered yet, unreachable, unreadable:
 * the shipped default (unchecked) — a toggle that flashed ON would say the
 * services are exposed while they are not. In those states the checkbox is
 * also disabled (`networkBindHostSwitchDisabled`): unchecked there means
 * "not known", never "off".
 */
export function resolveBindAll(loaded: NetworkBindHostRead): boolean {
  return loaded && !isUnreadable(loaded) && typeof loaded.bind_all === 'boolean'
    ? loaded.bind_all
    : DEFAULT_BIND_ALL;
}

/**
 * The switch cannot be used until the stored value is known: while the read
 * is in flight, and after a failed one (writing over an unknown value would
 * replace a preference this page never showed). A broken row IS known — the
 * installer reads it as loopback — so the user may replace it.
 */
export function networkBindHostSwitchDisabled(loaded: NetworkBindHostRead): boolean {
  if (loaded === null || loaded === undefined) return true;
  return isUnreadable(loaded);
}

/** The warning shown beside the switch, in both states. */
export function networkBindHostWarning(): string {
  return "The knowledge graph (Weaviate) has no password: with this on, any device that can reach this computer can read and change it.";
}

/**
 * The one-line hint under the toggle. The launcher only knows the STORED
 * value; `install.py` reads the row and re-creates the services with it, so
 * every state says when a change takes effect and none claims what the
 * running services do today (OFF after ON: they stay reachable until the
 * update has run).
 */
function storedNetworkBindHostHint(loaded: NetworkBindHostRead): string {
  if (loaded === null || loaded === undefined) {
    return 'Reading the stored setting… A change here takes effect at the next python install.py --update (or the launcher’s update).';
  }
  if (isUnreadable(loaded)) {
    return `VCO could not read the stored setting, so this page cannot show whether it is on or off; the switch is disabled until it is read. (${loaded.message}) A change here takes effect at the next python install.py --update (or the launcher’s update).`;
  }
  const applies = 'After the next python install.py --update (or the launcher’s update)';
  if (loaded.stored_invalid) {
    return `The stored value (${loaded.stored ?? ''}) is not one VCO wrote. ${applies}, VCO’s services answer this computer only. Until then the running services are unchanged.`;
  }
  if (resolveBindAll(loaded)) {
    return `Stored: on. ${applies}, VCO’s services answer other devices on your network. Until then the running services are unchanged.`;
  }
  const noRow = loaded.stored === null ? ' (the default)' : '';
  return `Stored: off${noRow}. ${applies}, VCO’s services answer this computer only. Until then the running services are unchanged — if they were allowed before, other devices can still reach them.`;
}

function nativeServerBindCaveat(platform: string): string {
  const value = platform.toLowerCase();
  const os = value.includes('mac') || value.includes('darwin') ? 'macOS'
    : value.includes('win') ? 'Windows'
      : '';
  return os
    ? ` On ${os}, the native local model server binds 0.0.0.0 regardless of this setting; its API key gates access.`
    : '';
}

/** The stored-setting hint plus the native-host caveat. The optional platform
 * is a pure-test seam; the Preferences caller uses the browser's actual OS. */
export function networkBindHostHint(
  loaded: NetworkBindHostRead,
  platform = typeof navigator === 'undefined' ? '' : `${navigator.platform} ${navigator.userAgent}`,
): string {
  return storedNetworkBindHostHint(loaded) + nativeServerBindCaveat(platform);
}

/** The two commands (`commands/network_bind_host.rs`). The write sends one
 *  of the two values above; the backend refuses anything else and answers
 *  with the stored state. Call it only once the stored value was read
 *  (`networkBindHostSwitchDisabled`). */
export async function getNetworkBindHost(): Promise<NetworkBindHostState> {
  return invoke<NetworkBindHostState>('get_network_bind_host');
}

export async function setNetworkBindHost(enabled: boolean): Promise<NetworkBindHostState> {
  return invoke<NetworkBindHostState>('set_network_bind_host', { value: bindHostValue(enabled) });
}
