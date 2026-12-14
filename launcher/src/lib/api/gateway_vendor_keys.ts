// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// v0.2.111 — which key NAMES the model gateway uses per provider, and whether
// the others serve as fallbacks. Thin wrappers over the Tauri commands in
// `launcher/src-tauri/src/commands/gateway_vendor_keys.rs` (which spawn
// `python -m vco_lib.gateway_vendor_keys`, the one home of the rules), plus
// the pure model the Preferences card renders, so vitest reaches every
// decision without a component renderer.
//
// Names only: nothing here ever holds a key. Discovery reports presence by
// NAME, the running gateway reports which NAME serves and which are cooling.

import { invoke } from '$lib/tauri';

export interface VendorKeyEntry {
  keys: string[];
  fallback: boolean;
}

/** One name `show --discover` asked about. */
export interface DiscoveredKey {
  name: string;
  state: 'present' | 'absent' | 'unavailable' | string;
  declared: boolean;
}

/** The running gateway's per-key row (`/health` `vendor_key_choice`). */
export interface GatewayKeyState {
  name: string;
  primary: boolean;
  state: 'ok' | 'cooling' | string;
  cooling_until: string | null;
  reason: string | null;
  in_use: boolean;
  used: boolean;
}

export interface GatewayVendorView {
  fallback: boolean;
  in_use: string | null;
  in_use_is_fallback: boolean;
  keys: GatewayKeyState[];
}

export interface VendorKeysRow {
  vendor: string;
  display: string;
  declared: string[];
  entry: VendorKeyEntry | null;
  candidates: string[];
  fallback: boolean;
  /** Present after `show --discover` only. */
  keys?: DiscoveredKey[];
  present?: string[];
  next_free_name?: string | null;
}

export interface VendorKeysListing {
  ok: boolean;
  vendors: VendorKeysRow[];
  unknown_entries: string[];
  path: string;
  gateway: {
    ok: boolean;
    reason?: string;
    message?: string | null;
    vendors?: Record<string, GatewayVendorView>;
  };
  error?: string;
}

export interface VendorKeysAnswer {
  ok: boolean;
  error?: string;
  vendor?: string;
  entry?: VendorKeyEntry | null;
  exported?: string;
}

export const showVendorKeys = (discover: boolean) =>
  invoke<VendorKeysListing>('gateway_vendor_keys_show', { discover });

/** `keys`: NAMES, primary first. */
export const setVendorKeys = (vendor: string, keys: string[], fallback: boolean) =>
  invoke<VendorKeysAnswer>('gateway_vendor_keys_set', { vendor, keys, fallback });

export const clearVendorKeys = (vendor: string) =>
  invoke<VendorKeysAnswer>('gateway_vendor_keys_clear', { vendor });

// ── the pure model ───────────────────────────────────────────────────────

export type Found = 'present' | 'absent' | 'unavailable' | 'unknown';

export interface KeyLine {
  name: string;
  found: Found;
  /** ISO time the gateway will try this key again, or `null`. */
  coolingUntil: string | null;
  inUse: boolean;
}

export interface ProviderKeysModel {
  vendor: string;
  display: string;
  /** Primary first, then the others in the order they are tried. */
  lines: KeyLine[];
  primary: string;
  /** The other names ticked "Fallback". */
  fallbacks: string[];
  /** The provider switch "Use other keys as fallback". */
  fallbackOn: boolean;
  /** More than one key: the radio / checkbox / switch controls appear. */
  multi: boolean;
  hasEntry: boolean;
  nextFreeName: string | null;
  discovered: boolean;
}

/** The provider's model: which names to show, which one is used, which
 *  others are fallbacks. Without an entry this is what the gateway does
 *  today — the first declared name that resolves, no fallback — and the other
 *  found keys start ticked, so turning the switch on uses them all. */
export function providerModel(
  row: VendorKeysRow,
  gateway?: GatewayVendorView | null,
): ProviderKeysModel {
  const found = new Map<string, Found>();
  for (const k of row.keys ?? []) {
    found.set(k.name, (['present', 'absent', 'unavailable'].includes(k.state) ? k.state : 'unknown') as Found);
  }
  const names: string[] = [];
  const add = (n: string) => {
    if (n && !names.includes(n)) names.push(n);
  };
  for (const n of row.entry?.keys ?? []) add(n);
  for (const k of row.keys ?? []) if (k.state !== 'absent') add(k.name);
  let primary: string;
  if (row.entry) {
    primary = row.entry.keys[0];
  } else {
    primary = row.declared.find((n) => found.get(n) === 'present') ?? row.declared[0] ?? '';
  }
  if (!names.includes(primary)) names.unshift(primary);
  const ordered = [primary, ...names.filter((n) => n !== primary)].filter(Boolean);
  const fallbacks = row.entry
    ? row.entry.keys.slice(1)
    : ordered.filter((n) => n !== primary);
  const states = new Map((gateway?.keys ?? []).map((k) => [k.name, k]));
  const lines = ordered.map((name) => {
    const gw = states.get(name);
    return {
      name,
      found: found.get(name) ?? 'unknown',
      coolingUntil: gw && gw.state === 'cooling' ? gw.cooling_until : null,
      inUse: gateway?.in_use === name,
    };
  });
  return {
    vendor: row.vendor,
    display: row.display || row.vendor,
    lines,
    primary,
    fallbacks,
    fallbackOn: row.entry?.fallback ?? false,
    multi: lines.length > 1,
    hasEntry: row.entry !== null,
    nextFreeName: row.next_free_name ?? null,
    discovered: row.keys !== undefined,
  };
}

export type KeysAction =
  | { kind: 'primary'; name: string }
  | { kind: 'fallbackKey'; name: string; on: boolean }
  | { kind: 'fallback'; on: boolean };

/** The `(keys, fallback)` to save after one control changed. Choosing a new
 *  primary keeps the old one as a ticked fallback; the order of the others is
 *  the order shown. */
export function planAfter(
  model: ProviderKeysModel,
  action: KeysAction,
): { keys: string[]; fallback: boolean } {
  const shown = model.lines.map((l) => l.name);
  let primary = model.primary;
  const ticked = new Set(model.fallbacks);
  let fallback = model.fallbackOn;
  if (action.kind === 'primary') {
    if (action.name !== primary) ticked.add(primary);
    primary = action.name;
    ticked.delete(primary);
  } else if (action.kind === 'fallbackKey') {
    if (action.on) ticked.add(action.name);
    else ticked.delete(action.name);
  } else {
    fallback = action.on;
  }
  return { keys: [primary, ...shown.filter((n) => n !== primary && ticked.has(n))], fallback };
}

export type Tone = 'ok' | 'warn' | 'bad' | 'muted';

/** "14:05" in the user's locale, or the raw text when it does not parse. */
export function untilText(iso: string): string {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return iso;
  return new Date(t).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' });
}

/** The badge after a key's name. */
export function keyBadge(line: KeyLine): { text: string; tone: Tone } {
  if (line.coolingUntil) return { text: `cooling until ${untilText(line.coolingUntil)}`, tone: 'warn' };
  if (line.inUse) return { text: 'in use', tone: 'ok' };
  switch (line.found) {
    case 'present':
      return { text: 'found', tone: 'ok' };
    case 'absent':
      return { text: 'not found', tone: 'bad' };
    case 'unavailable':
      return { text: 'could not check', tone: 'warn' };
    default:
      return { text: '', tone: 'muted' };
  }
}

/** The provider's status line: which key the running gateway uses and any
 *  that are cooling — or, with no gateway answer, what it WILL use. */
export function providerStatus(
  model: ProviderKeysModel,
  gateway: GatewayVendorView | null | undefined,
  gatewayUp: boolean,
): { text: string; tone: Tone } {
  const cooling = model.lines.filter((l) => l.coolingUntil);
  const coolingText = cooling.length
    ? ` ${cooling.map((l) => `${l.name} is cooling until ${untilText(l.coolingUntil as string)}`).join('; ')}.`
    : '';
  if (gateway?.in_use) {
    const role = gateway.in_use_is_fallback ? ' (a fallback)' : '';
    return {
      text: `In use: ${gateway.in_use}${role}.${coolingText}`,
      tone: gateway.in_use_is_fallback || cooling.length ? 'warn' : 'ok',
    };
  }
  const others = model.fallbackOn && model.fallbacks.length
    ? `, then ${model.fallbacks.join(', ')} if it is refused`
    : '';
  const when = gatewayUp ? '' : ' when the gateway runs';
  return { text: `Uses ${model.primary}${others}${when}.${coolingText}`, tone: 'muted' };
}

/** Where "Add another key" goes: the Secrets panel's add form, pre-filled
 *  with the next free name for this provider (shared scope — the gateway
 *  reads the shared scope). */
export function addKeyHref(model: Pick<ProviderKeysModel, 'nextFreeName'>): string | null {
  return model.nextFreeName
    ? `/preferences/secrets?add=${encodeURIComponent(model.nextFreeName)}`
    : null;
}

/** The note after a save. */
export function saveNote(display: string, answer: VendorKeysAnswer | null): { text: string; tone: Tone } {
  if (!answer) return { text: `Could not save the key choice for ${display}. Nothing was changed.`, tone: 'bad' };
  if (!answer.ok) return { text: answer.error ?? `The key choice for ${display} was not saved.`, tone: 'bad' };
  return { text: `Saved — the gateway uses the new choice for ${display} from its next request.`, tone: 'ok' };
}
