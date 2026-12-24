// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Drives the REAL Modules catalogue with the real stores; only the Tauri
// boundary is a double. Covers the "This project | All projects" switch.

// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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
vi.mock('$lib/window-activity', () => ({ pollWhileActive: vi.fn(() => () => {}) }));

vi.mock('@tauri-apps/api/event', () => ({ listen: vi.fn(async () => () => {}) }));

import ModuleCatalog from './ModuleCatalog.svelte';
import { modules } from '$lib/stores/modules';
import { projects } from '$lib/stores/projects';

const PROJECTS = [
  { id: 'a', name: 'my-shop', host: 'base' },
  { id: 'b', name: 'travel-app', host: 'base' },
];
const MODULE = {
  id: 'agents', name: 'Agents', version: '1.0.0', description: 'Runs agents.', category: 'tools',
  tags: [], license_required: false, license_variant_ids: [], min_orchestrator_tier: 'free',
  compatibility_hosts: [], is_licensed: true, manifest_source: '', kind: 'installed',
  parent_id: '', cta_route: '', install_scope: 'per_project',
};
const ROW = {
  id: 'r', project_id: 'b', module_id: 'agents', module_version: '1.0.0', install_path: '',
  status: 'installed', enabled: true, installed_at: 0, last_started_at: null, last_error: null,
};

async function settle() {
  for (let i = 0; i < 20; i++) await tick();
  flushSync();
}

let app: ReturnType<typeof mount> | null = null;

beforeEach(async () => {
  invokeMock.mockImplementation(async (cmd: string, args?: { projectId?: string }) => {
    if (cmd === 'list_projects_v2') return PROJECTS;
    if (cmd === 'list_module_catalog') {
      return { modules: [MODULE], l0_status: null, parse_errors: [], dev_affordance_hint: null };
    }
    if (cmd === 'list_installed_modules') return args?.projectId === 'b' ? [ROW] : [];
    if (cmd === 'list_module_db_migration_failures') return [];
    return null;
  });
  await projects.load();
});

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  projects.select(null);
  invokeMock.mockReset();
});

async function open(selected: string | null) {
  projects.select(selected);
  app = mount(ModuleCatalog, {
    target: document.body,
    props: { onOpenActivation: vi.fn(), onOpenSettings: vi.fn() },
  });
  await settle();
}
const title = () => document.querySelector('h1')!.textContent!.trim();
const text = () => document.body.textContent!.replace(/\s+/g, ' ');
const opens = () =>
  [...document.querySelectorAll<HTMLButtonElement>('button.open')].map((b) => b.textContent!.trim());

describe('Modules scope', () => {
  it('opens on the selected project, with its install action', async () => {
    await open('a');
    expect(title()).toBe('Modules of my-shop');
    expect(document.querySelector('[data-testid="btn-install"]')).not.toBeNull();
    expect(opens()).toEqual([]);
  });

  it('names where each module is on, without install actions, and opens that project', async () => {
    await open('a');
    document.querySelector<HTMLButtonElement>('[data-scope="all"]')!.click();
    await settle();
    expect(title()).toBe('Modules of all projects');
    expect(text()).toContain('Installed project by project.');
    expect(opens()).toEqual(['Open travel-app']);
    expect(document.querySelector('[data-testid="btn-install"]')).toBeNull();
    expect(document.querySelector('[data-testid="btn-uninstall"]')).toBeNull();

    document.querySelector<HTMLButtonElement>('button.open')!.click();
    await settle();
    expect(title()).toBe('Modules of travel-app');
    expect(document.querySelector('[data-testid="btn-uninstall"]')).not.toBeNull();
  });

  it('"Open" also works for the project already selected', async () => {
    await open('b');
    document.querySelector<HTMLButtonElement>('[data-scope="all"]')!.click();
    await settle();
    document.querySelector<HTMLButtonElement>('button.open')!.click();
    await settle();
    expect(title()).toBe('Modules of travel-app');
  });

  it('does not reopen on "All" when the project it was chosen for comes back', async () => {
    await open('a');
    document.querySelector<HTMLButtonElement>('[data-scope="all"]')!.click();
    await settle();
    projects.select('b');
    await settle();
    projects.select('a');
    await settle();
    expect(title()).toBe('Modules of my-shop');
  });

  it('never shows one project the modules of another', async () => {
    await open('a');
    // An install started in travel-app ends by reading travel-app's rows.
    await modules.loadInstalled('b');
    await settle();
    expect(title()).toBe('Modules of my-shop');
    expect(document.querySelector('[data-testid="btn-uninstall"]')).toBeNull();
    expect(document.querySelector('[data-testid="btn-install"]')).not.toBeNull();
  });

  it('says it could not read a project instead of showing the previous one', async () => {
    await open('b');
    const answer = invokeMock.getMockImplementation()!;
    invokeMock.mockImplementation(async (cmd: string, args?: { projectId?: string }) => {
      if (cmd === 'list_installed_modules') throw new Error('database is locked');
      return answer(cmd, args);
    });
    projects.select('a');
    await settle();
    expect(document.querySelector('[data-testid="installed-unknown"]')!.textContent).toContain('database is locked');
    expect(document.querySelector('[data-testid="btn-uninstall"]')).toBeNull();
  });

  it('lists the modules when no project is selected', async () => {
    await open(null);
    expect(title()).toBe('Modules of all projects');
    expect(text()).toContain('Select a project');
    expect(opens()).toEqual(['Open travel-app']);
  });
});
