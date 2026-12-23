// SPDX-License-Identifier: AGPL-3.0-or-later
//
// When the "VCO isn't fully installed yet" gate (InstallHealthGate.svelte)
// shows, decided from one health probe and what started it.
//
// Rules (owner-approved):
//   * A healthy install never shows the gate, whatever started the probe —
//     the install finishing in a side window clears it on the next probe.
//   * "Not now" hides the gate for the rest of THIS launcher run: the
//     window-focus re-probe keeps running (so a finished install still
//     clears the gate) but it does not bring the gate back.
//   * The next launch starts with no dismissal, so an install that is still
//     incomplete shows the gate again. Nothing is persisted.
//   * Re-check is the user explicitly asking: it shows the result even after
//     "Not now", and clears the dismissal.

export type GateProbeTrigger = 'mount' | 'focus' | 'recheck';

export interface GateDecisionInput {
  /** `check_install_health().all_ok`. */
  healthy: boolean;
  trigger: GateProbeTrigger;
  /** The user pressed "Not now" earlier in this launcher run. */
  dismissedThisRun: boolean;
}

export interface GateDecision {
  visible: boolean;
  /** The dismissal state to keep after this probe. */
  dismissedThisRun: boolean;
}

export function decideInstallGate(i: GateDecisionInput): GateDecision {
  if (i.healthy) return { visible: false, dismissedThisRun: i.dismissedThisRun };
  if (i.trigger === 'recheck') return { visible: true, dismissedThisRun: false };
  if (i.dismissedThisRun) return { visible: false, dismissedThisRun: true };
  return { visible: true, dismissedThisRun: false };
}

/**
 * The "Not now" memory for one launcher run. Module scope, not component
 * state, so it survives the gate being re-mounted inside the same WebView
 * (it lives as long as the page's JavaScript does, i.e. until the launcher
 * quits or the window reloads), and is never written to storage.
 */
let dismissedThisRun = false;

export const installGateSession = {
  get dismissed(): boolean {
    return dismissedThisRun;
  },
  set dismissed(v: boolean) {
    dismissedThisRun = v;
  },
};
