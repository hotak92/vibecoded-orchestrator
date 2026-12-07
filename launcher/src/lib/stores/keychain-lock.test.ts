// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.110 (keychain-lock incident): the store behind the "Your keychain is
// locked" banner. Driven through its PRODUCTION entry points
// (`refreshKeychainLock` / `unlockKeychain`) over a mocked `invoke`, the same
// pattern as secrets-presence.test.ts.
//
// The contract these tests pin:
//   * a LOCKED probe answer surfaces state=locked + offerUnlock (the banner);
//   * an unlocked answer clears it — however the unlock happened;
//   * a failed unlock keeps the banner up and surfaces the error (never a
//     secret value — the command only ever returns state + a message);
//   * concurrent unlock clicks are guarded (one OS dialog at a time);
//   * browser mode is a no-op (no OS keychain behind a vite preview);
//   * a failed PROBE changes nothing (unknown must not cry "locked").

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

const calls: Array<{ cmd: string; args: Record<string, unknown> | undefined }> = [];
let handler: (cmd: string, args?: Record<string, unknown>) => unknown = () => undefined;
let inTauri = true;

vi.mock('$lib/tauri', () => ({
  invoke: (cmd: string, args?: Record<string, unknown>) => {
    calls.push({ cmd, args });
    try {
      return Promise.resolve(handler(cmd, args));
    } catch (e) {
      return Promise.reject(e);
    }
  },
  tauriAvailable: () => inTauri,
}));

async function freshStore() {
  vi.resetModules();
  return await import('./keychain-lock');
}

type Store = Awaited<ReturnType<typeof freshStore>>;

const LOCKED = { state: 'locked', offerUnlock: true, platform: 'linux' } as const;
const UNLOCKED = { state: 'unlocked', offerUnlock: false, platform: 'linux' } as const;

beforeEach(() => {
  inTauri = true;
});

afterEach(() => {
  calls.length = 0;
  handler = () => undefined;
});

describe('refreshKeychainLock — the probe drives the banner', () => {
  it('a locked answer surfaces state=locked + offerUnlock', async () => {
    const m = await freshStore();
    handler = () => LOCKED;
    await m.refreshKeychainLock();
    const view = get(m.keychainLock);
    expect(view.state).toBe('locked');
    expect(view.offerUnlock).toBe(true);
    expect(calls.map((c) => c.cmd)).toEqual(['keychain_lock_status']);
  });

  it('an unlocked answer clears the banner', async () => {
    const m = await freshStore();
    handler = () => LOCKED;
    await m.refreshKeychainLock();
    handler = () => UNLOCKED;
    await m.refreshKeychainLock();
    const view = get(m.keychainLock);
    expect(view.state).toBe('unlocked');
    expect(view.offerUnlock).toBe(false);
  });

  it('a still-locked poll preserves the unlock failure until a real unlock', async () => {
    const m = await freshStore();
    handler = (cmd) => {
      if (cmd === 'keychain_lock_status') return LOCKED;
      throw new Error('prompt dismissed');
    };
    await m.refreshKeychainLock();
    expect(await m.unlockKeychain()).toBe(false);
    expect(get(m.keychainLock).error).toContain('prompt dismissed');

    await m.refreshKeychainLock();
    expect(get(m.keychainLock).state).toBe('locked');
    expect(get(m.keychainLock).error).toContain('prompt dismissed');

    handler = () => UNLOCKED;
    await m.refreshKeychainLock();
    expect(get(m.keychainLock).state).toBe('unlocked');
    expect(get(m.keychainLock).error).toBeNull();
  });

  it('a failed probe keeps the last known state (never cries locked on unknown)', async () => {
    const m = await freshStore();
    handler = () => LOCKED;
    await m.refreshKeychainLock();
    handler = () => {
      throw new Error('ipc down');
    };
    await m.refreshKeychainLock();
    expect(get(m.keychainLock).state).toBe('locked');
  });

  it('browser mode is a no-op — no invoke, no state change', async () => {
    const m = await freshStore();
    inTauri = false;
    handler = () => LOCKED;
    await m.refreshKeychainLock();
    expect(calls).toHaveLength(0);
    expect(get(m.keychainLock).state).toBe('unknown');
  });
});

describe('unlockKeychain — the button asks the OS, then re-checks', () => {
  it('a successful unlock invokes keychain_unlock and clears the banner', async () => {
    const m = await freshStore();
    handler = (cmd) => (cmd === 'keychain_lock_status' ? LOCKED : UNLOCKED);
    await m.refreshKeychainLock();
    const ok = await m.unlockKeychain();
    expect(ok).toBe(true);
    const view = get(m.keychainLock);
    expect(view.state).toBe('unlocked');
    expect(view.unlocking).toBe(false);
    expect(view.error).toBeNull();
    expect(calls.map((c) => c.cmd)).toEqual(['keychain_lock_status', 'keychain_unlock']);
  });

  it('a failed unlock keeps the banner up and surfaces the error', async () => {
    const m = await freshStore();
    handler = (cmd) => {
      if (cmd === 'keychain_lock_status') return LOCKED;
      throw new Error('prompt dismissed');
    };
    await m.refreshKeychainLock();
    const ok = await m.unlockKeychain();
    expect(ok).toBe(false);
    const view = get(m.keychainLock);
    expect(view.state).toBe('locked');
    expect(view.unlocking).toBe(false);
    expect(view.error).toContain('prompt dismissed');
  });

  it('a still-locked post-action answer keeps the banner (unlock refused)', async () => {
    const m = await freshStore();
    handler = () => LOCKED;
    await m.refreshKeychainLock();
    const ok = await m.unlockKeychain();
    expect(ok).toBe(false);
    expect(get(m.keychainLock).state).toBe('locked');
  });

  it('a poll during unlock neither invokes the probe nor hides the banner', async () => {
    const m = await freshStore();
    let release: (v: unknown) => void = () => {};
    handler = (cmd) => {
      if (cmd === 'keychain_lock_status') return LOCKED;
      return new Promise((resolve) => {
        release = resolve;
      });
    };
    await m.refreshKeychainLock();
    const unlock = m.unlockKeychain();
    await m.refreshKeychainLock();

    expect(get(m.keychainLock).unlocking).toBe(true);
    expect(get(m.keychainLock).state).toBe('locked');
    expect(get(m.keychainLock).offerUnlock).toBe(true);
    expect(calls.filter((c) => c.cmd === 'keychain_lock_status')).toHaveLength(1);

    release(LOCKED);
    expect(await unlock).toBe(false);
  });

  it('a probe that started before unlock cannot overwrite the in-flight state', async () => {
    const m = await freshStore();
    let answerPoll: (v: unknown) => void = () => {};
    let releaseUnlock: (v: unknown) => void = () => {};
    // Seed the known locked state without using the deferred probe.
    handler = () => LOCKED;
    await m.refreshKeychainLock();
    handler = (cmd) => {
      if (cmd === 'keychain_lock_status') {
        return new Promise((resolve) => {
          answerPoll = resolve;
        });
      }
      return new Promise((resolve) => {
        releaseUnlock = resolve;
      });
    };

    const poll = m.refreshKeychainLock();
    const unlock = m.unlockKeychain();
    answerPoll({ state: 'unknown', offerUnlock: false, platform: 'linux' });
    await poll;
    expect(get(m.keychainLock).unlocking).toBe(true);
    expect(get(m.keychainLock).state).toBe('locked');
    expect(get(m.keychainLock).offerUnlock).toBe(true);

    releaseUnlock(LOCKED);
    expect(await unlock).toBe(false);
  });

  it('concurrent clicks are guarded — one OS dialog at a time', async () => {
    const m = await freshStore();
    let release: (v: unknown) => void = () => {};
    handler = (cmd) => {
      if (cmd === 'keychain_lock_status') return LOCKED;
      return new Promise((resolve) => {
        release = resolve;
      });
    };
    await m.refreshKeychainLock();
    const first = m.unlockKeychain();
    // While the first unlock is in flight a second click must not invoke.
    const second = await m.unlockKeychain();
    expect(second).toBe(false);
    expect(calls.filter((c) => c.cmd === 'keychain_unlock')).toHaveLength(1);
    expect(get(m.keychainLock).unlocking).toBe(true);
    release(UNLOCKED);
    expect(await first).toBe(true);
    expect(get(m.keychainLock).unlocking).toBe(false);
  });
});

describe('resetKeychainLockForTest', () => {
  it('returns the view to the initial unknown state', async () => {
    const m: Store = await freshStore();
    handler = () => LOCKED;
    await m.refreshKeychainLock();
    m.resetKeychainLockForTest();
    const view = get(m.keychainLock);
    expect(view.state).toBe('unknown');
    expect(view.offerUnlock).toBe(false);
    expect(view.unlocking).toBe(false);
    expect(view.error).toBeNull();
  });
});
