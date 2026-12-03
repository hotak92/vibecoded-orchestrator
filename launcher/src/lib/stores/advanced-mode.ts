// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "Advanced settings" switch (top bar). OFF by default: a new user sees only
// the few pages they need; switching it on reveals the technical ones (see
// `$lib/nav-visibility`). A pure UI preference, so it lives in the WebView's
// localStorage like the sidebar's collapsed groups — no launcher.db schema.
//
// The storage access is split from the Svelte store so it can be tested with a
// plain fake `Storage`, and so a missing or throwing `localStorage` (private
// mode, unit tests, SSR) degrades to the default (OFF) instead of crashing the
// shell.

import { writable } from 'svelte/store';

export const ADVANCED_MODE_KEY = 'vct.advancedMode';

type StorageLike = Pick<Storage, 'getItem' | 'setItem'>;

function defaultStorage(): StorageLike | null {
  return typeof localStorage === 'undefined' ? null : localStorage;
}

/** Stored value → boolean. Anything but an explicit "1" is OFF. */
export function readAdvancedMode(storage: StorageLike | null): boolean {
  if (!storage) return false;
  try {
    return storage.getItem(ADVANCED_MODE_KEY) === '1';
  } catch {
    return false;
  }
}

/** Best-effort persist; a failed write only costs the user the remembered choice. */
export function writeAdvancedMode(storage: StorageLike | null, on: boolean): void {
  if (!storage) return;
  try {
    storage.setItem(ADVANCED_MODE_KEY, on ? '1' : '0');
  } catch {
    /* non-critical UI preference */
  }
}

export function createAdvancedModeStore(storage: StorageLike | null = defaultStorage()) {
  const { subscribe, set, update } = writable<boolean>(readAdvancedMode(storage));
  return {
    subscribe,
    set(on: boolean) {
      writeAdvancedMode(storage, on);
      set(on);
    },
    toggle() {
      update((on) => {
        writeAdvancedMode(storage, !on);
        return !on;
      });
    },
  };
}

export const advancedMode = createAdvancedModeStore();
