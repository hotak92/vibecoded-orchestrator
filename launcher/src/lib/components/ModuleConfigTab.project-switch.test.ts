// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Drives the REAL module settings tab: an answer for the previous project
// that arrives after a switch must not be shown as the new project's.

// @vitest-environment jsdom

import { afterEach, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));
vi.mock('$lib/tauri', () => ({
  invoke: invokeMock,
  safeInvoke: invokeMock,
  listen: vi.fn(async () => () => {}),
  tauriAvailable: () => true,
  isTauriRuntime: () => true,
}));
vi.mock('@tauri-apps/api/core', () => ({ invoke: invokeMock }));
vi.mock('@tauri-apps/api/event', () => ({ listen: vi.fn(async () => () => {}) }));

import ModuleConfigTab from './ModuleConfigTab.svelte';
import { projects } from '$lib/stores/projects';

let app: ReturnType<typeof mount> | null = null;
afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  projects.select(null);
});
async function settle() {
  for (let i = 0; i < 20; i++) await tick();
  flushSync();
}

it('drops a late value of the previous project', async () => {
  let releaseA!: (v: unknown) => void;
  invokeMock.mockImplementation(async (cmd: string, a?: { projectId?: string }) => {
    if (cmd === 'list_projects_v2') {
      return [{ id: 'a', name: 'my-shop' }, { id: 'b', name: 'travel-app' }];
    }
    if (cmd === 'get_module_setting') {
      return a?.projectId === 'a' ? new Promise((r) => (releaseA = r)) : null;
    }
    return null;
  });
  await projects.load();
  projects.select('a');
  const configTab = {
    title: 'Agents',
    sections: [
      { title: 'Main', controls: [{ kind: 'text_input', id: 'path', label: 'Path', default: '' }] },
    ],
  };
  app = mount(ModuleConfigTab, {
    target: document.body,
    props: { configTab, moduleId: 'agents' } as never,
  });
  await settle();
  expect(releaseA).toBeTypeOf('function');
  projects.select('b');
  await settle();
  releaseA('/only/my-shop');
  await settle();
  const values = [...document.querySelectorAll('input')].map((i) => i.value);
  expect(values.length).toBeGreaterThan(0);
  expect(values).not.toContain('/only/my-shop');
});
