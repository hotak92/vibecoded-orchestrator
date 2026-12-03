// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.110 (keychain-lock incident): BEHAVIOURAL test of the locked-keychain
// banner — mounts the REAL KeychainLockBanner.svelte under jsdom (the
// Toast.test.ts pattern) and drives the actual DOM: the banner appears only
// for a DEFINITE lock on a platform that can unlock, the button invokes the
// Rust `keychain_unlock` command, a successful unlock clears the banner, and
// a failed one keeps it up with the manual remedy.
//
// The window-activity poll is stubbed to a no-op so no timer runs; the
// store's production entry points still drive every state change.

// @vitest-environment jsdom

import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { mount, unmount, tick } from 'svelte';
import { get } from 'svelte/store';

const calls: Array<{ cmd: string }> = [];
let handler: (cmd: string) => unknown = () => undefined;

vi.mock('$lib/tauri', () => ({
  invoke: (cmd: string) => {
    calls.push({ cmd });
    try {
      return Promise.resolve(handler(cmd));
    } catch (e) {
      return Promise.reject(e);
    }
  },
  tauriAvailable: () => true,
}));

vi.mock('$lib/window-activity', () => ({
  pollWhileActive: () => () => {},
}));

import KeychainLockBanner from './KeychainLockBanner.svelte';
import { keychainLock, resetKeychainLockForTest } from '$lib/stores/keychain-lock';

const LOCKED = { state: 'locked', offerUnlock: true, platform: 'linux' } as const;
const UNLOCKED = { state: 'unlocked', offerUnlock: false, platform: 'linux' } as const;

let app: ReturnType<typeof mount> | null = null;
let target: HTMLElement | null = null;

async function mountBanner() {
  target = document.createElement('div');
  document.body.appendChild(target);
  app = mount(KeychainLockBanner, { target });
  await tick();
}

function bannerEl(): HTMLElement | null {
  return target?.querySelector('.keychain-lock-banner') ?? null;
}

function unlockButton(): HTMLButtonElement | null {
  return target?.querySelector('button.unlock') ?? null;
}

beforeEach(() => {
  resetKeychainLockForTest();
  handler = () => LOCKED;
});

afterEach(() => {
  if (app) unmount(app);
  app = null;
  target = null;
  document.body.innerHTML = '';
  calls.length = 0;
});

describe('KeychainLockBanner.svelte — the locked-keychain remedy', () => {
  it('a definite lock renders the alert and the Unlock keychain button', async () => {
    await mountBanner();
    const el = bannerEl();
    expect(el).not.toBeNull();
    expect(el?.getAttribute('role')).toBe('alert');
    expect(el?.textContent).toContain('Your keychain is locked');
    expect(el?.textContent).toContain('secrets cannot be read');
    expect(unlockButton()?.textContent?.trim()).toBe('Unlock keychain');
  });

  it('an unlocked store renders nothing', async () => {
    handler = () => UNLOCKED;
    await mountBanner();
    expect(bannerEl()).toBeNull();
  });

  it('Windows (offerUnlock=false) never renders the banner even if locked', async () => {
    handler = () => ({ state: 'locked', offerUnlock: false, platform: 'windows' });
    await mountBanner();
    expect(bannerEl()).toBeNull();
  });

  it('clicking Unlock keychain invokes the Rust command and clears on success', async () => {
    await mountBanner();
    handler = (cmd) => (cmd === 'keychain_unlock' ? UNLOCKED : LOCKED);
    unlockButton()?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    await tick();
    await tick();
    expect(calls.some((c) => c.cmd === 'keychain_unlock')).toBe(true);
    expect(get(keychainLock).state).toBe('unlocked');
    expect(bannerEl()).toBeNull();
  });

  it('a failed unlock keeps the banner and shows the manual remedy', async () => {
    await mountBanner();
    handler = (cmd) => {
      if (cmd === 'keychain_unlock') throw new Error('prompt dismissed');
      return LOCKED;
    };
    unlockButton()?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    await tick();
    await tick();
    const el = bannerEl();
    expect(el).not.toBeNull();
    expect(el?.textContent).toContain('prompt dismissed');
    expect(el?.textContent).toContain('Passwords app');
  });

  it('while the OS dialog is open the button is disabled and says so', async () => {
    await mountBanner();
    let release: (v: unknown) => void = () => {};
    handler = (cmd) => {
      if (cmd === 'keychain_unlock') {
        return new Promise((resolve) => {
          release = resolve;
        });
      }
      return LOCKED;
    };
    unlockButton()?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    await tick();
    const btn = unlockButton();
    expect(btn?.disabled).toBe(true);
    expect(btn?.textContent).toContain('Waiting for the OS unlock dialog');
    release(UNLOCKED);
    await tick();
    await tick();
    expect(bannerEl()).toBeNull();
  });
});
