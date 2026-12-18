// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import {
  NONE,
  consentOnCount,
  coordinationStats,
  diagnosticStats,
  graceText,
  hubStats,
  telemetryStats,
} from './dashboard-stats';
import type { ConsentFlags, TelemetryStatus, TelemetryEventView, TeamStatus } from '$lib/types/project-state';
import type { TierCacheView } from '$lib/types/launcher';

const consent = (over: Partial<ConsentFlags> = {}): ConsentFlags => ({
  consent_version: '1',
  granted_at: null,
  always_on: true,
  rl_data: false,
  routing_data: false,
  instinct_data: false,
  hardware: false,
  ...over,
});

const status = (over: Partial<TelemetryStatus> = {}): TelemetryStatus => ({
  consent: consent(),
  queue_size: 0,
  last_upload_at: null,
  last_upload_error: null,
  master: { on: true, source: 'env_file', env_file: '/opt/vco/.env' },
  master_error: null,
  environment_off: null,
  ...over,
});

const ev = (id: number, uploaded: number | null): TelemetryEventView => ({
  id,
  event_type: 'x',
  created_at: 1,
  uploaded_at: uploaded,
  payload_summary: '',
});

describe('hubStats', () => {
  it('shows dashes before anything loaded', () => {
    const s = hubStats(null, 0, 0, 0, false);
    expect(s.map((x) => x.value)).toEqual([NONE, NONE, NONE, NONE]);
  });
  it('shows counts and a running hub', () => {
    const s = hubStats({ port: 7700, reachable: true }, 2, 5, 1, true);
    expect(s.map((x) => x.value)).toEqual(['2', '5', '1', 'Running']);
    expect(s[3].label).toBe('Hub on port 7700');
    expect(s[3].tone).toBe('ok');
  });
  it('flags an unreachable hub', () => {
    const s = hubStats({ port: 7701, reachable: false }, 0, 0, 0, true);
    expect(s[3]).toMatchObject({ value: 'Unreachable', tone: 'error' });
  });
});

describe('telemetryStats', () => {
  it('all dashes when status is not loaded', () => {
    expect(telemetryStats(null, []).every((s) => s.value === NONE)).toBe(true);
  });
  it('counts consent, queue, sent and last send', () => {
    const s = telemetryStats(
      status({ consent: consent({ rl_data: true }), queue_size: 3, last_upload_at: 1_700_000_000 }),
      [ev(1, null), ev(2, 5), ev(3, 6)],
    );
    expect(s[0].value).toBe('2 of 5 on');
    expect(s[1]).toMatchObject({ value: '3', tone: 'warn' });
    expect(s[2]).toMatchObject({ value: '2', label: 'Sent (last 3 events)' });
    expect(s[3].value).not.toBe(NONE);
    expect(s[3].tone).toBeNull();
  });
  it('no events -> sent is a dash; never uploaded -> last send dash', () => {
    const s = telemetryStats(status(), []);
    expect(s[1]).toMatchObject({ value: '0', tone: null });
    expect(s[2].value).toBe(NONE);
    expect(s[3].value).toBe(NONE);
  });
  it('the master switch off and an upload error are surfaced', () => {
    const s = telemetryStats(
      status({
        consent: consent({ rl_data: true }),
        master: { on: false, source: 'env_file', env_file: '/opt/vco/.env' },
        last_upload_error: 'boom',
        last_upload_at: 1,
      }),
      [],
    );
    expect(s[0]).toMatchObject({ value: 'Off', label: 'Telemetry · nothing is uploaded', tone: 'warn' });
    expect(s[3]).toMatchObject({ label: 'Last send · failed', tone: 'error' });
  });
  it('a master switch that could not be read is unknown, not on', () => {
    const s = telemetryStats(status({ master: null, master_error: 'no python' }), []);
    expect(s[0]).toMatchObject({ value: NONE, label: 'Telemetry · state unknown', tone: 'warn' });
  });
  it('consentOnCount counts every true flag', () => {
    expect(consentOnCount(consent({ hardware: true, routing_data: true }))).toBe(3);
    expect(consentOnCount(consent({ always_on: false }))).toBe(0);
  });
});

describe('coordinationStats', () => {
  const team: TeamStatus = {
    members: [
      { username: 'a', display_name: 'A', role: 'dev' },
      { username: 'b', display_name: 'B', role: 'dev' },
    ],
    presence: [],
    recent_messages_count: 7,
    online_now: 1,
    connection_ok: true,
  };
  it('dashes before team/test are loaded', () => {
    const s = coordinationStats(null, null);
    expect(s.map((x) => x.value)).toEqual([NONE, NONE, NONE, NONE]);
  });
  it('team numbers and an OK connection with latency', () => {
    const s = coordinationStats(team, { reachable: true, auth_ok: true, schema_applied: true, latency_ms: 42, error: null });
    expect(s.map((x) => x.value)).toEqual(['2', '1', '7', 'OK']);
    expect(s[3].label).toContain('42 ms');
  });
  it.each([
    [{ reachable: false, auth_ok: false, schema_applied: false }, 'Unreachable'],
    [{ reachable: true, auth_ok: false, schema_applied: false }, 'Auth failed'],
    [{ reachable: true, auth_ok: true, schema_applied: false }, 'Schema missing'],
  ])('connection state %o -> %s', (t, v) => {
    const s = coordinationStats(null, { latency_ms: null, error: null, ...t });
    expect(s[3].value).toBe(v);
  });
});

describe('diagnosticStats', () => {
  const cache = (over: Partial<TierCacheView> = {}): TierCacheView => ({
    orchestrator_tier: 'admin',
    module_licenses: {},
    last_validated: 1_700_000_000_000,
    last_error: null,
    grace_period_remaining_ms: 2 * 86_400_000 + 3 * 3_600_000,
    ...over,
  });
  it('dashes without a cache', () => {
    expect(diagnosticStats(null).every((s) => s.value === NONE)).toBe(true);
  });
  it('tier, validation, grace and no error', () => {
    const s = diagnosticStats(cache());
    expect(s[0].value).toBe('admin');
    expect(s[1].value).not.toBe('Never');
    expect(s[2]).toMatchObject({ value: '2d 3h', tone: 'ok' });
    expect(s[3]).toMatchObject({ value: 'None', tone: 'ok' });
  });
  it('never validated, grace dash, error shown', () => {
    const s = diagnosticStats(cache({ last_validated: 0, grace_period_remaining_ms: null, last_error: 'offline' }));
    expect(s[1].value).toBe('Never');
    expect(s[2].value).toBe(NONE);
    expect(s[3]).toMatchObject({ value: 'offline', tone: 'error' });
  });
  it('grace over after a past validation reads Expired', () => {
    expect(graceText(cache({ grace_period_remaining_ms: null })).value).toBe('Expired');
  });
});
