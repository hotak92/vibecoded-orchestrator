// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Owner decision 2026-12-06: the telemetry consent and the installed binary
// version must be reachable WITHOUT turning on Advanced settings. They live in
// a basic "Privacy" Preferences section; this test pins the wiring so a later
// edit cannot quietly move them back behind the Advanced switch.
import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { allSectionIds } from '$lib/layout/section-nav';
import { prefsSectionGroups } from './prefs-sections';

const PAGE = readFileSync(
  fileURLToPath(new URL('../../routes/preferences/+page.svelte', import.meta.url)),
  'utf8',
);

/** The `{:else if id === 'privacy'}` block, up to the next branch. */
function privacyBlock(): string {
  const start = PAGE.indexOf("{:else if id === 'privacy'}");
  expect(start).toBeGreaterThan(-1);
  const rest = PAGE.slice(start);
  const end = rest.indexOf('{:else if', 1);
  return end === -1 ? rest : rest.slice(0, end);
}

describe('Privacy Preferences section', () => {
  it('is listed with Advanced settings off', () => {
    expect(allSectionIds(prefsSectionGroups(false))).toContain('privacy');
  });

  it('shows the telemetry consent toggle and the installed version', () => {
    const block = privacyBlock();
    // The telemetry upload consent, with its toggle, shared with the Advanced
    // "Local data collection" section (same state, one action).
    expect(block).toContain('toggleRlUploadConsent');
    expect(block).toContain('rlUploadConsent');
    // v0.2.111: the telemetry master switch beside it, so turning uploads on
    // never needs Advanced settings or a hand edit of the .env.
    expect(block).toContain('<TelemetryMasterSwitch bind:master={telemetryMaster}');
    // The installed binary version (the same `appVersion` the About section shows).
    expect(block).toContain('appVersion');
    // Both lazy loaders are activated when the section is shown.
    expect(block).toContain("keys: ['rlUploadConsent', 'appVersion']");
  });
});
