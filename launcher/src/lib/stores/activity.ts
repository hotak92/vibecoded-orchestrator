// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// The activity store: what the launcher is doing right now, as one
// snapshot (running / queued / recent). Any view may subscribe — the tray
// panel does, and a page that wants to show an operation's two lines can
// look its activity up here by id.
//
// The backend pushes the FULL snapshot on `activity://changed` (at most 4
// per second) and answers `activity_snapshot` on demand. The store fetches
// once when its first subscriber arrives, then follows the event; with no
// subscriber it holds no listener. Outside Tauri (vite dev in a browser) it
// stays at the empty snapshot.

import { writable, type Readable } from 'svelte/store';
import { listen, safeInvoke } from '$lib/tauri';
import { EMPTY_SNAPSHOT, newerSnapshot, type ActivitySnapshot } from '$lib/activity/activity';

/** Must match `ACTIVITY_EVENT` in `src-tauri/src/activity_panel.rs`. */
export const ACTIVITY_EVENT = 'activity://changed';

const inner = writable<ActivitySnapshot>(EMPTY_SNAPSHOT, () => {
  let stopped = false;
  let unlisten: (() => void) | null = null;
  void listen<ActivitySnapshot>(ACTIVITY_EVENT, (e) => {
    inner.update((current) => newerSnapshot(current, e.payload));
  }).then((stop) => {
    if (stopped) stop();
    else unlisten = stop;
  });
  void refreshActivity();
  return () => {
    stopped = true;
    unlisten?.();
  };
});

/** Reads the current snapshot from the backend (also drops expired items). */
export async function refreshActivity(): Promise<void> {
  const snapshot = await safeInvoke<ActivitySnapshot>('activity_snapshot');
  inner.update((current) => newerSnapshot(current, snapshot));
}

export const activity: Readable<ActivitySnapshot> = { subscribe: inner.subscribe };
