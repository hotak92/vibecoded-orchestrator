// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The "turn RL scoring on?" offer: asked by the mounted page, shown through
// the REAL toast store and renderer, and answered once.

// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';
import Toast from '$lib/components/Toast.svelte';
import { toast } from '$lib/stores/toast';
import { offerRlAutoEnable } from './rl-auto-enable';

let app: ReturnType<typeof mount> | null = null;
const goto = vi.fn();

async function offer(reply: unknown) {
  const calls: string[] = [];
  const invoke = (async (cmd: string) => {
    calls.push(cmd);
    if (cmd === 'rl_auto_enable_available') {
      if (reply instanceof Error) throw reply;
      return reply;
    }
    return null;
  }) as <T>(cmd: string) => Promise<T>;
  app ??= mount(Toast, { target: document.body });
  await offerRlAutoEnable({ invoke, info: toast.info, goto });
  await tick();
  return calls;
}
const button = (sel: string) => document.querySelector<HTMLButtonElement>(sel);

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  goto.mockReset();
  vi.useRealTimers();
});

describe('offerRlAutoEnable', () => {
  it('closing the toast saves the answer', async () => {
    const calls = await offer({ event_count: 1200, threshold: 500 });
    expect(document.body.textContent).toContain('1200/500');
    button('.toast-x')!.click();
    await tick();
    expect(calls).toEqual(['rl_auto_enable_available', 'rl_auto_enable_dismiss']);
    expect(goto).not.toHaveBeenCalled();
    expect(button('.toast-x')).toBeNull();
  });

  it('its button opens the setting and saves the answer once', async () => {
    const calls = await offer({ event_count: 1200, threshold: 500 });
    button('.toast-action')!.click();
    await tick();
    expect(goto).toHaveBeenCalledWith('/preferences?section=module-defaults');
    expect(calls.filter((c) => c === 'rl_auto_enable_dismiss')).toHaveLength(1);
    expect(button('.toast')).toBeNull();
  });

  it('a toast that only times out is no answer', async () => {
    vi.useFakeTimers();
    const calls = await offer({ event_count: 1200, threshold: 500 });
    vi.advanceTimersByTime(120_000);
    await tick();
    expect(button('.toast')).toBeNull();
    expect(calls).toEqual(['rl_auto_enable_available']);
  });

  it('nothing to offer, or a failed read: no toast', async () => {
    await offer(null);
    await offer(new Error('browser mode'));
    expect(button('.toast')).toBeNull();
  });
});
