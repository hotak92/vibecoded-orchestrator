// SPDX-License-Identifier: AGPL-3.0-or-later
// @vitest-environment jsdom

import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { mount, unmount, tick } from 'svelte';
import { floorsProblem } from './code-graph-floors';

const invoke = vi.hoisted(() => vi.fn());
vi.mock('$lib/tauri', async (original) => ({ ...(await original<typeof import('$lib/tauri')>()), invoke }));

import CodeGraphFloors from './CodeGraphFloors.svelte';

let app: ReturnType<typeof mount> | null = null;
async function flush() {
  for (let i = 0; i < 4; i++) {
    await tick();
    await new Promise((r) => setTimeout(r, 0));
  }
}
beforeEach(() => {
  // In braces: a returned function would be run as this hook's cleanup.
  invoke.mockReset();
});
afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});
const saveButton = () => [...document.querySelectorAll('button')].find((b) => b.textContent!.includes('Save floors'));

describe('floorsProblem', () => {
  it('accepts 0 to 1, both ends included', () => {
    expect(floorsProblem({ retrieval: 0, post_rerank: 1 })).toBeNull();
    expect(floorsProblem({ retrieval: 0.16, post_rerank: 0.22 })).toBeNull();
  });
  it('refuses anything else, an emptied field included', () => {
    for (const bad of [-0.01, 1.01, NaN, Infinity, null]) {
      expect(floorsProblem({ retrieval: bad, post_rerank: 0.2 })).toMatch(/between 0 and 1/);
      expect(floorsProblem({ retrieval: 0.2, post_rerank: bad })).toMatch(/between 0 and 1/);
    }
  });
});

describe('CodeGraphFloors', () => {
  it('shows the stored values and saves both', async () => {
    invoke.mockResolvedValueOnce({ retrieval: 0.2, post_rerank: 0.3 }).mockResolvedValue(null);
    app = mount(CodeGraphFloors, { target: document.body });
    await flush();
    const first = document.querySelector<HTMLInputElement>('#cgf-retrieval')!;
    expect(first.value).toBe('0.2');
    first.value = '0.25';
    first.dispatchEvent(new Event('input', { bubbles: true }));
    await flush();
    saveButton()!.click();
    await flush();
    expect(invoke).toHaveBeenLastCalledWith('set_codegraph_floors', { retrieval: 0.25, postRerank: 0.3 });
  });

  it('offers no Save when the stored values could not be read', async () => {
    invoke.mockRejectedValue(new Error('db locked'));
    app = mount(CodeGraphFloors, { target: document.body });
    await flush();
    expect(document.body.textContent).toContain('Could not read the floors: db locked');
    expect(saveButton()).toBeUndefined();
  });
});
