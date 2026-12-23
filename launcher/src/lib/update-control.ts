// SPDX-License-Identifier: AGPL-3.0-or-later
//
// What the top bar's update control shows. The control is always present for
// an installed orchestrator; it is one of:
//
//   - 'badge'      — `UpdateBadge` renders (a pending update kind, or the amber
//                    "couldn't check" state). Nothing else is drawn beside it.
//   - 'up_to_date' — a quiet "Up to date", ONLY when the last completed check
//                    positively established it: a status was returned, the
//                    remote probe answered `ok`, and no update kind is pending.
//   - 'postponed'  — an update exists but the user pressed "Later" on it; a
//                    quiet entry that leads to Preferences → Updates.
//   - 'check'      — anything else we cannot vouch for (no completed check
//                    yet, a non-git install with no remote, ...): a quiet
//                    "Check for updates" button. Never "up to date".
//   - 'none'       — no installed orchestrator, so there is nothing to update.
//
// Pure (no Svelte, no Tauri) so every branch is unit-tested. The two badge
// predicates are the ones `UpdateBadge.svelte` renders from, so the quiet
// control and the badge can never both claim the slot or both leave it empty.

export type CheckRenderingLike = 'ok' | 'not_applicable' | 'unknown';

/** The slice of the updater store the badge decides from. */
export interface BadgeSignals {
  available: boolean;
  dismissed: boolean;
  kind: string | null;
  remoteCheckFailed: boolean;
}

/** A pending update kind the user has not dismissed. */
export function updateBadgeVisible(u: BadgeSignals): boolean {
  return u.available && !u.dismissed && u.kind !== null;
}

/** v0.2.83 (WP-A2 / D3): the amber "couldn't check for updates" state. Only
 *  when the remote check failed AND no real update kind is active — a stale
 *  failed check must never paint amber over a genuine update badge. */
export function amberBadgeVisible(u: BadgeSignals): boolean {
  return u.remoteCheckFailed && u.kind === null;
}

export type UpdateControlState = 'none' | 'badge' | 'up_to_date' | 'postponed' | 'check';

export interface UpdateControlInput extends BadgeSignals {
  /** The orchestrator is installed (or mid-update). */
  installed: boolean;
  /** `check_for_updates` returned a status on its last completed run. */
  hasStatus: boolean;
  /** `renderCheck(updateStatus.remote_check)`, or null without a status. */
  remoteCheck: CheckRenderingLike | null;
  /** Orchestrator store's explicit last-check outcome (null = none yet). */
  lastCheckFailed: boolean | null;
}

export function updateControlState(i: UpdateControlInput): UpdateControlState {
  if (!i.installed) return 'none';
  if (updateBadgeVisible(i) || amberBadgeVisible(i)) return 'badge';
  if (i.available && i.dismissed) return 'postponed';
  if (
    i.hasStatus &&
    i.lastCheckFailed === false &&
    i.remoteCheck === 'ok' &&
    i.kind === null &&
    !i.available
  ) {
    return 'up_to_date';
  }
  return 'check';
}

/** The installed orchestrator version for the brand block, or null.
 *
 *  Source: `UpdateStatus.installed_version`, i.e. what the last COMPLETED
 *  `install.py` wrote to `state/install-manifest.json`. Deliberately not the
 *  store's `version` field, whose fallback chain ends at the source tree's
 *  `vct-module.json` or a git tag/hash — a value that can differ from what is
 *  installed. No manifest → no label (never a guess). A leading "v" is
 *  dropped so the label reads "Version 0.2.109" either way. */
export function installedVersionLabel(
  installed: boolean,
  installedVersion: string | null | undefined,
): string | null {
  if (!installed) return null;
  const v = (installedVersion ?? '').trim().replace(/^v(?=\d)/i, '');
  return v === '' ? null : v;
}
