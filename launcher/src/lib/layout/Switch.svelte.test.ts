// SPDX-License-Identifier: AGPL-3.0-or-later
// Review M4: the switch shows what the parent holds once the change settles,
// so a failed save does not leave it looking toggled.

// @vitest-environment jsdom

import { describe, it, expect, afterEach } from 'vitest';
import { mount, unmount, tick, flushSync } from 'svelte';
import Switch from './Switch.svelte';

let app: ReturnType<typeof mount> | null = null;

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

function render(props: { checked: boolean; onChange: (v: boolean) => void | Promise<unknown> }) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const p = $state(props);
  app = mount(Switch, { target, props: p });
  flushSync();
  return { input: target.querySelector('input')!, props: p };
}

async function settle() {
  for (let i = 0; i < 5; i++) await tick();
}

describe('Switch', () => {
  it('goes back to off when the save fails', async () => {
    const { input } = render({ checked: false, onChange: () => Promise.reject(new Error('refused')) });
    input.click();
    expect(input.checked).toBe(true); // the native toggle
    await settle();
    expect(input.checked).toBe(false);
  });

  it('stays on when the parent applied the change', async () => {
    const r = render({
      checked: false,
      onChange: async (v) => {
        r.props.checked = v;
      },
    });
    r.input.click();
    await settle();
    expect(r.input.checked).toBe(true);
  });
});
