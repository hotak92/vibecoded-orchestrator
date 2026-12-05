// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The one-line service summary in the status bar ("All good · 3 services
// running"). Pure, so the rule is unit-tested; StatusBar only feeds it the
// `services_status` snapshot the Services page also reads.
//
// It claims "All good" only from a snapshot that positively says so: every
// core service row (the ones with an endpoint mode) running, no missing
// endpoint, not degraded. The container runtime is NOT required for that:
// `runtime: null` only means none was detected (a stripped PATH, an engine
// that came up after the session's cached probe, adopted external
// endpoints), and running services are positive evidence that outranks it
// (review S3, 2026-12-04; `services_already_running` in lifecycle.rs makes
// the same call for the no-runtime modal). The engine line is shown only
// when something is actually down. No snapshot yet, or a
// failed read, renders nothing rather than a guess (an earlier always-on
// "Connected" dot was removed for exactly that reason).

import type { ServicesRuntimeSnapshot } from '$lib/api/service_endpoints';

export type ServiceHealth =
  | { tone: 'ok'; label: string; detail: string }
  | { tone: 'warn'; label: string; detail: string };

function plural(n: number): string {
  return n === 1 ? 'service' : 'services';
}

export function summarizeServiceHealth(
  snapshot: ServicesRuntimeSnapshot | null | undefined,
): ServiceHealth | null {
  if (!snapshot || !Array.isArray(snapshot.services)) return null;
  const core = snapshot.services.filter((s) => s.mode !== null);
  if (core.length === 0) return null;
  const running = core.filter((s) => s.running && !s.zombie).length;
  const allRunning = running === core.length;
  if (allRunning && !snapshot.endpoints_missing && !snapshot.degraded) {
    return { tone: 'ok', label: 'All good', detail: `${running} ${plural(running)} running` };
  }
  if (!allRunning && !snapshot.runtime) {
    return { tone: 'warn', label: 'No container engine', detail: 'Docker or Podman was not found' };
  }
  if (snapshot.endpoints_missing) {
    return { tone: 'warn', label: 'Setup not finished', detail: `${running} of ${core.length} ${plural(core.length)} running` };
  }
  return { tone: 'warn', label: 'Needs attention', detail: `${running} of ${core.length} ${plural(core.length)} running` };
}
