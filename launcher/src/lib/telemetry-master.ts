// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.111: the telemetry master switch `VCT_TELEMETRY` from the GUI — one
// home for the command every control calls and for what the user is told.
// The switch is the `VCT_TELEMETRY` line of the orchestrator's `.env`; the
// launcher command `telemetry_set_master` changes it through its one writer
// (`python -m vco_lib.telemetry_switch set`), and the Stop hook that uploads
// reads that same line. Used by Preferences (Privacy, Local data collection —
// `TelemetryMasterSwitch.svelte`) and the Telemetry page.
import { invoke } from '$lib/tauri';
import type { TelemetryMaster } from '$lib/types/project-state';

/** Turn the master switch on or off; resolves to the switch as read after. */
export function setTelemetryMaster(on: boolean): Promise<TelemetryMaster> {
  return invoke<TelemetryMaster>('telemetry_set_master', { on });
}

/** The toast after a change: what happens from now on. */
export function masterChangedMessage(state: TelemetryMaster): string {
  return state.on
    ? 'Telemetry on — the data you allowed is uploaded after each Claude reply'
    : 'Telemetry off — nothing is uploaded from the next Claude reply on; events already queued stay on this computer, unsent';
}

/** An upload is allowed but the master switch is off, so nothing leaves. */
export function uploadBlockedByMaster(uploadOn: boolean, master: TelemetryMaster | null): boolean {
  return uploadOn && master !== null && !master.on;
}
