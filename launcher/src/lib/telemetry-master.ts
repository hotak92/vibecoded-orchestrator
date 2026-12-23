// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.111: the telemetry master switch `VCT_TELEMETRY` from the GUI — one
// home for the command every control calls and for what the user is told.
// The switch is the `VCT_TELEMETRY` line of the orchestrator's `.env`; the
// launcher command `telemetry_set_master` changes it through its one writer
// (`python -m vco_lib.telemetry_switch set`), and the Stop hook that uploads
// reads that same line. Used by `TelemetryConsent.svelte` (Preferences → Privacy
// and Local data collection, and the dashboard's Privacy tab) and the Telemetry page.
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

/** Everything an RL-data upload carries — the one consent text for that
 *  toggle (Preferences → Privacy, → Local data collection, and the Telemetry
 *  page). The same list as the installer question, README and
 *  docs/TELEMETRY.md. */
export const RL_UPLOAD_CONTENTS =
  'Per knowledge-graph search: the query embedding, the titles, embeddings and scores of the ' +
  'entries found, the query length, the project name and session / task ids. Per answer: the ' +
  'cited titles, the answer-chunk embeddings and an unsalted hash of each answer chunk. Every ' +
  'upload also carries a keyed hash of a hardware identifier and your OS / Python / VCO versions. ' +
  'Query and answer text are never uploaded; code searches are never uploaded.';

/** The .env turns telemetry on, but the last Claude reply's upload hook found
 *  `variable` turning it off in the user's shell (an explicit off anywhere
 *  wins; the launcher cannot see a shell's environment itself). `null` when
 *  that is not the case. */
export function turnedOffByEnvironment(
  master: TelemetryMaster | null,
  environmentOff: string | null | undefined,
): string | null {
  if (!master?.on || !environmentOff) return null;
  return (
    `Telemetry is turned off by your shell environment (${environmentOff}), so nothing is ` +
    `uploaded. Remove ${environmentOff} from your shell profile, or set it to true, to upload.`
  );
}
