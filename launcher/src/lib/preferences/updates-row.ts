// SPDX-License-Identifier: AGPL-3.0-or-later
//
// What the "Updates" row at the top of Preferences says and offers.
//
// It reads the SAME state the top-bar update control reads: the slot from
// `updateControlState` ($lib/update-control) and the wording of
// `badgeCopyFor` ($lib/stores/updater). No second check, no second rule:
// this helper only turns those into one plain status line and the one
// action that fits.

import type { UpdateControlState } from '$lib/update-control';

export type UpdatesRowAction = 'update' | 'check' | null;

export interface UpdatesRowInput {
  /** Installed orchestrator version (no leading "v"), or null when unknown. */
  installedVersion: string | null;
  slot: UpdateControlState;
  /** A pending update the user can apply (`badgeCopyFor(...).action !== null`). */
  hasAction: boolean;
  /** `badgeCopyFor(...).title` for the pending kind, e.g. "Update available". */
  pendingTitle: string;
  /** The last remote check failed and nothing is pending (the amber badge). */
  remoteCheckFailed: boolean;
}

export interface UpdatesRowView {
  status: string;
  action: UpdatesRowAction;
}

export function updatesRowView(i: UpdatesRowInput): UpdatesRowView {
  const installed = i.installedVersion ? `Installed v${i.installedVersion}` : 'Installed version not known yet';
  const line = (s: string) => `${installed} · ${s}`;

  if (i.slot === 'none') return { status: installed, action: null };
  if (i.hasAction) {
    // "Update available", "Restart Launcher", "Finish Update"… — the badge's
    // own title for the pending kind, so both places say the same thing.
    return { status: line(i.pendingTitle), action: 'update' };
  }
  if (i.remoteCheckFailed) return { status: line("couldn't check for updates"), action: 'check' };
  if (i.slot === 'up_to_date') return { status: line('up to date'), action: 'check' };
  return { status: line('not checked yet'), action: 'check' };
}
