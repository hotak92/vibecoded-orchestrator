// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Drives the REAL Coordination page with the real projects store; only the
// Tauri boundary is a double. The title names the project, so what is shown
// must be that project's.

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

vi.mock('@tauri-apps/api/event', () => ({ listen: vi.fn(async () => () => {}) }));

import CoordinationPage from './+page.svelte';
import { projects } from '$lib/stores/projects';

let app: ReturnType<typeof mount> | null = null;

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  projects.select(null);
  invokeMock.mockReset();
});

async function settle() {
  for (let i = 0; i < 10; i++) await tick();
  flushSync();
}
const title = () => document.querySelector('h1')!.textContent!.trim();
const fields = () => [...document.querySelectorAll<HTMLInputElement>('.form input')];

it('names the project and carries nothing over to the next one', async () => {
  let releaseA!: (v: unknown) => void;
  invokeMock.mockImplementation(async (cmd: string, args?: { projectId?: string }) => {
    if (cmd === 'list_projects_v2') {
      return [{ id: 'a', name: 'my-shop' }, { id: 'b', name: 'travel-app' }];
    }
    if (cmd === 'coordination_get_config') return { username: `user-${args?.projectId}` };
    if (cmd === 'coordination_test_connection') return new Promise((r) => (releaseA = r));
    return null;
  });
  await projects.load();
  projects.select('a');
  app = mount(CoordinationPage, { target: document.body });
  await settle();
  expect(title()).toBe('Coordination of my-shop');
  expect(fields().map((f) => f.value)).toContain('user-a');

  const key = fields().find((f) => f.type === 'password')!;
  key.value = 'typed-for-my-shop';
  key.dispatchEvent(new Event('input', { bubbles: true }));
  [...document.querySelectorAll('button')].find((b) => b.textContent!.includes('Test connection'))!.click();

  projects.select('b');
  await settle();
  releaseA({ reachable: true, auth_ok: true, schema_applied: true, latency_ms: 1, error: null });
  await settle();
  expect(title()).toBe('Coordination of travel-app');
  const values = fields().map((f) => f.value);
  expect(values).toContain('user-b');
  expect(values).not.toContain('user-a');
  expect(values).not.toContain('typed-for-my-shop');
  expect(document.querySelector('.test')).toBeNull();
});

it('cannot save an empty form over settings it could not read', async () => {
  invokeMock.mockImplementation(async (cmd: string) => {
    if (cmd === 'list_projects_v2') return [{ id: 'a', name: 'my-shop' }];
    if (cmd === 'coordination_get_config') throw new Error('database is locked');
    return null;
  });
  await projects.load();
  projects.select('a');
  app = mount(CoordinationPage, { target: document.body });
  await settle();
  const save = [...document.querySelectorAll('button')].find((b) => b.textContent!.trim() === 'Save')!;
  expect(save.disabled).toBe(true);
  save.click();
  await settle();
  expect(invokeMock.mock.calls.map(([cmd]) => cmd)).not.toContain('coordination_set_config');
});
