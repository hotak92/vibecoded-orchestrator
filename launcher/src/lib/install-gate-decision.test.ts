// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { decideInstallGate, installGateSession } from './install-gate-decision';

describe('decideInstallGate', () => {
  it('shows the gate at launch for an incomplete install', () => {
    expect(decideInstallGate({ healthy: false, trigger: 'mount', dismissedThisRun: false })).toEqual({
      visible: true,
      dismissedThisRun: false,
    });
  });

  it('after "Not now", a window-focus probe keeps the gate hidden for the rest of the run', () => {
    expect(decideInstallGate({ healthy: false, trigger: 'focus', dismissedThisRun: true })).toEqual({
      visible: false,
      dismissedThisRun: true,
    });
  });

  it('without "Not now", a window-focus probe still shows an incomplete install', () => {
    expect(decideInstallGate({ healthy: false, trigger: 'focus', dismissedThisRun: false }).visible).toBe(true);
  });

  it('Re-check shows the gate immediately even after "Not now", and clears the dismissal', () => {
    expect(decideInstallGate({ healthy: false, trigger: 'recheck', dismissedThisRun: true })).toEqual({
      visible: true,
      dismissedThisRun: false,
    });
  });

  it('a healthy install hides the gate on every trigger (self-dismiss)', () => {
    for (const trigger of ['mount', 'focus', 'recheck'] as const) {
      for (const dismissedThisRun of [false, true]) {
        expect(decideInstallGate({ healthy: true, trigger, dismissedThisRun }).visible).toBe(false);
      }
    }
  });

  it('a new launch starts undismissed: nothing is persisted', () => {
    // The run memory is module state with no storage behind it; its initial
    // value is what every launch starts from.
    expect(installGateSession.dismissed).toBe(false);
    installGateSession.dismissed = true;
    expect(installGateSession.dismissed).toBe(true);
    installGateSession.dismissed = false;
  });
});
