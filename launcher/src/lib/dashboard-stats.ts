// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Pure builders for the StatRow headline numbers of the Hub-style advanced
// pages (Hub, Telemetry, Coordination, Diagnostics; approved mockup
// 2026-12-04). Each takes ONLY data the page already loads and never
// invents a value: anything not loaded renders as "-". Unit-tested in
// dashboard-stats.test.ts.

import type { ConnectionTestResult, ConsentFlags, TeamStatus, TelemetryEventView, TelemetryStatus } from '$lib/types/project-state';
import type { TierCacheView } from '$lib/types/launcher';
import { formatGrace } from '$lib/stores/license';

/** Same shape as StatRow.svelte's `Stat`. */
export interface Stat {
  value: string;
  label: string;
  tone?: 'ok' | 'warn' | 'error' | 'muted' | null;
}

export const NONE = '-';

/** Short local date + time, e.g. "4 Dec, 09:01". */
export function shortDateTime(ms: number): string {
  return new Date(ms).toLocaleString('en-GB', {
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  });
}

// ─── Hub ────────────────────────────────────────────────────────────────

export function hubStats(
  info: { port: number; reachable: boolean } | null,
  appsCount: number,
  messagesCount: number,
  catalogCount: number,
  loaded: boolean,
): Stat[] {
  const n = (v: number): string => (loaded ? String(v) : NONE);
  return [
    { value: n(appsCount), label: 'Apps connected' },
    { value: n(messagesCount), label: 'Messages (last poll)' },
    { value: n(catalogCount), label: 'Data sources' },
    info
      ? {
          value: info.reachable ? 'Running' : 'Unreachable',
          label: `Hub on port ${info.port}`,
          tone: info.reachable ? 'ok' : 'error',
        }
      : { value: NONE, label: 'Hub status', tone: 'muted' },
  ];
}

// ─── Telemetry ──────────────────────────────────────────────────────────

/** The five consent switches, in the order the page shows them. */
export const CONSENT_KEYS = ['always_on', 'rl_data', 'routing_data', 'instinct_data', 'hardware'] as const;
export type ConsentKey = (typeof CONSENT_KEYS)[number];

export function consentOnCount(consent: ConsentFlags): number {
  return CONSENT_KEYS.filter((k) => consent[k]).length;
}

export function telemetryStats(status: TelemetryStatus | null, events: readonly TelemetryEventView[]): Stat[] {
  if (!status) {
    return [
      { value: NONE, label: 'Consent', tone: 'muted' },
      { value: NONE, label: 'Queued events' },
      { value: NONE, label: 'Sent' },
      { value: NONE, label: 'Last send' },
    ];
  }
  const on = consentOnCount(status.consent);
  const sent = events.filter((e) => e.uploaded_at !== null && e.uploaded_at !== undefined).length;
  // The master switch (VCT_TELEMETRY) gates every category: while it is off,
  // the consent count would overstate what leaves the machine.
  let consent: Stat;
  if (!status.master) {
    consent = { value: NONE, label: 'Telemetry · state unknown', tone: 'warn' };
  } else if (!status.master.on) {
    consent = { value: 'Off', label: 'Telemetry · nothing is uploaded', tone: 'warn' };
  } else {
    consent = { value: `${on} of ${CONSENT_KEYS.length} on`, label: 'Consent · telemetry on', tone: 'ok' };
  }
  return [
    consent,
    { value: String(status.queue_size), label: 'Queued events', tone: status.queue_size > 0 ? 'warn' : null },
    {
      value: events.length ? String(sent) : NONE,
      label: events.length ? `Sent (last ${events.length} events)` : 'Sent',
    },
    {
      value: status.last_upload_at ? shortDateTime(status.last_upload_at * 1000) : NONE,
      label: status.last_upload_error ? 'Last send · failed' : 'Last send',
      tone: status.last_upload_error ? 'error' : null,
    },
  ];
}

// ─── Coordination ───────────────────────────────────────────────────────

export function coordinationStats(team: TeamStatus | null, test: ConnectionTestResult | null): Stat[] {
  let conn: Stat;
  if (!test) {
    conn = { value: NONE, label: 'Connection · not tested', tone: 'muted' };
  } else if (!test.reachable) {
    conn = { value: 'Unreachable', label: 'Connection', tone: 'error' };
  } else if (!test.auth_ok) {
    conn = { value: 'Auth failed', label: 'Connection', tone: 'error' };
  } else if (!test.schema_applied) {
    conn = { value: 'Schema missing', label: 'Connection', tone: 'warn' };
  } else {
    conn = {
      value: 'OK',
      label: test.latency_ms !== null ? `Connection · ${test.latency_ms} ms` : 'Connection',
      tone: 'ok',
    };
  }
  return [
    { value: team ? String(team.members.length) : NONE, label: 'Team members' },
    { value: team ? String(team.online_now) : NONE, label: 'Online now', tone: team && team.online_now > 0 ? 'ok' : null },
    { value: team ? String(team.recent_messages_count) : NONE, label: 'Recent messages' },
    conn,
  ];
}

// ─── Diagnostics ────────────────────────────────────────────────────────

/** Grace window text. `remaining` null with a past validation = window over. */
export function graceText(cache: TierCacheView): { value: string; tone: Stat['tone'] } {
  const ms = cache.grace_period_remaining_ms;
  if (ms !== null && ms > 0) return { value: formatGrace(ms), tone: 'ok' };
  if (cache.last_validated > 0) return { value: 'Expired', tone: 'warn' };
  return { value: NONE, tone: 'muted' };
}

export function diagnosticStats(cache: TierCacheView | null): Stat[] {
  if (!cache) {
    return [
      { value: NONE, label: 'Orchestrator tier', tone: 'muted' },
      { value: NONE, label: 'Last validated' },
      { value: NONE, label: 'Grace remaining' },
      { value: NONE, label: 'Last error' },
    ];
  }
  const grace = graceText(cache);
  return [
    { value: String(cache.orchestrator_tier || NONE), label: 'Orchestrator tier' },
    { value: cache.last_validated > 0 ? shortDateTime(cache.last_validated) : 'Never', label: 'Last validated' },
    { value: grace.value, label: 'Grace remaining', tone: grace.tone },
    cache.last_error
      ? { value: cache.last_error, label: 'Last error', tone: 'error' }
      : { value: 'None', label: 'Last error', tone: 'ok' },
  ];
}
