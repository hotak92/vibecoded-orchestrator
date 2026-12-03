// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.110 (keychain-lock incident): the store behind the "Your keychain is
// locked" banner and its **Unlock keychain** button.
//
// The promise this fulfils: every locked-keychain hint used to say "unlock
// the login keychain or open the launcher to restore secret resolution" —
// but an open launcher does NOT unlock anything. This store drives the one
// mechanism that actually unlocks on Linux: the Rust `keychain_unlock` command
// asks Secret Service for Unlock + Prompt on one D-Bus connection. macOS has no
// read-only lock probe here, so its hints name Keychain Access instead of an
// unreachable launcher button. The password is collected by the OS dialog only
// — it never passes through this store, the IPC boundary or any log.
//
// Detection is the SAME probe the hub's `/env` route gates on
// (`secrets::probe_default_collection_locked`), asked via the read-only
// `keychain_lock_status` command — so the banner and the hub's 503
// `keychain_locked` agree by construction. The banner component polls it
// (window-active only) and clears itself once the store reads unlocked,
// however the unlock happened (button, Passwords app, re-login).

import { writable, get } from 'svelte/store';
import { invoke, tauriAvailable } from '$lib/tauri';

/** The Rust `KeychainLockStatus` payload (camelCase over IPC). */
export interface KeychainLockStatus {
  state: 'locked' | 'unlocked' | 'unknown';
  offerUnlock: boolean;
  platform: string;
}

/** The banner's view: the status plus the in-flight unlock UI state. */
export interface KeychainLockView extends KeychainLockStatus {
  /** True while `keychain_unlock` is waiting on the OS dialog (a human may
   *  take up to ~2 minutes to type a passphrase). */
  unlocking: boolean;
  /** The last unlock failure's message (never a secret value), or null. */
  error: string | null;
}

const INITIAL: KeychainLockView = {
  state: 'unknown',
  offerUnlock: false,
  platform: 'other',
  unlocking: false,
  error: null,
};

export const keychainLock = writable<KeychainLockView>(INITIAL);

/** Re-probe the lock state (read-only, never prompts). Soft-fail: a failed
 *  probe changes nothing — an unknown answer must not cry "locked", and a
 *  known one must not be cleared by a transient IPC error. Browser mode is a
 *  no-op (no OS keychain behind a vite preview). */
export async function refreshKeychainLock(): Promise<void> {
  // A probe can queue behind the interactive OS prompt and time out to
  // `unknown`. Never start one during unlock; also ignore one that was already
  // in flight when the button was clicked.
  if (!tauriAvailable() || get(keychainLock).unlocking) return;
  try {
    const status = await invoke<KeychainLockStatus>('keychain_lock_status');
    keychainLock.update((cur) => {
      if (cur.unlocking) return cur;
      return {
        ...cur,
        ...status,
        // A cancel/failure remains visible while the store is still locked or
        // unknown. Only a positive unlocked answer retires the error.
        error: status.state === 'unlocked' ? null : cur.error,
      };
    });
  } catch {
    // Keep the last known state; the next poll retries.
  }
}

/** Ask the OS to unlock the keychain (the banner's button). Returns true iff
 *  the post-action state is unlocked. Concurrent clicks are guarded — one
 *  OS dialog at a time. On failure the banner stays up with the error and
 *  the manual remedy (the desktop's Passwords app). */
export async function unlockKeychain(): Promise<boolean> {
  if (get(keychainLock).unlocking) return false;
  keychainLock.update((cur) => ({ ...cur, unlocking: true, error: null }));
  try {
    const status = await invoke<KeychainLockStatus>('keychain_unlock');
    keychainLock.update((cur) => ({ ...cur, ...status, unlocking: false, error: null }));
    return status.state === 'unlocked';
  } catch (e) {
    const message = e instanceof Error ? e.message : String(e);
    keychainLock.update((cur) => ({ ...cur, unlocking: false, error: message }));
    return false;
  }
}

/** Test seam: reset to the initial view between tests. */
export function resetKeychainLockForTest(): void {
  keychainLock.set(INITIAL);
}
