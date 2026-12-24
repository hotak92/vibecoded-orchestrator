// SPDX-License-Identifier: AGPL-3.0-or-later
//
// /mcp driven with its real switch: which of the two views is on screen, and
// that "All projects" keeps the computer-wide list.
// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const { invoke } = vi.hoisted(() => ({ invoke: vi.fn() }));
vi.mock('$lib/tauri', () => ({
  invoke,
  safeInvoke: invoke,
  isTauriRuntime: () => true,
  tauriAvailable: () => true,
  listen: vi.fn(async () => () => {}),
}));

import Page from '../../routes/mcp/+page.svelte';
import { projects } from '$lib/stores/projects';

const PROJECTS = [
  { id: 'p1', name: 'my-shop', folder_path: '/w/my-shop', host: 'base' },
  { id: 'p2', name: 'travel-app', folder_path: '/w/travel-app', host: 'base' },
];

let app: Record<string, unknown> | null = null;

beforeEach(async () => {
  history.replaceState(null, '', '/mcp');
  invoke.mockReset();
  invoke.mockImplementation(async (cmd: string, a?: Record<string, unknown>) => {
    if (cmd === 'list_projects_v2') return PROJECTS;
    if (cmd === 'get_mcp_servers')
      return [
        { id: 'playwright', name: 'Playwright', description: '', enabled: true, command: 'npx', args: [], env: {}, min_tier: 'free', port: null, configurable: false },
      ];
    if (cmd === 'list_project_mcp_permissions')
      return (a!.serverIds as string[]).map((server_id) => {
        const enabled = a!.projectId !== 'p2';
        return { server_id, enabled, explicit: !enabled };
      });
    if (cmd === 'list_project_mcp_servers' || cmd === 'stale_mcp_entries') return [];
    return null;
  });
  await projects.load();
  projects.select('p1');
});

afterEach(async () => {
  if (app) await unmount(app);
  app = null;
  document.body.innerHTML = '';
});

async function settle() {
  for (let i = 0; i < 12; i++) {
    await Promise.resolve();
    await tick();
  }
}
async function open() {
  app = mount(Page, { target: document.body });
  await settle();
}
const title = () => document.querySelector('h1')!.textContent!.trim();
const pick = async (scope: string) => {
  document.querySelector<HTMLButtonElement>(`[data-scope="${scope}"]`)!.click();
  await settle();
};

describe('/mcp', () => {
  it('opens on the selected project, and follows the top bar back from "All"', async () => {
    await open();
    expect(title()).toBe('MCP servers of my-shop');
    expect(document.querySelector('[data-mcp="playwright"]')).not.toBeNull();
    expect(document.body.textContent).not.toContain('Add custom MCP server');

    await pick('all');
    expect(title()).toBe('MCP servers of all projects');
    projects.select('p2');
    await settle();
    expect(title()).toBe('MCP servers of travel-app');
    expect(document.querySelector<HTMLElement>('[data-mcp="playwright"]')!.dataset.state).toBe('off');
  });

  it('does not reopen on "All" when the project it was chosen for comes back', async () => {
    await open();
    await pick('all');
    projects.select('p2');
    await settle();
    projects.select('p1');
    await settle();
    expect(title()).toBe('MCP servers of my-shop');
  });

  it('"All projects" is the computer list, with who turned a server off', async () => {
    await open();
    await pick('all');
    const text = document.body.textContent!;
    expect(text).toContain('Add custom MCP server');
    expect(text).toContain('Maintenance');
    expect(text).toContain('off in travel-app');
  });

  it('?view=all opens the computer list; with no project it is the only one', async () => {
    history.replaceState(null, '', '/mcp?view=all');
    await open();
    expect(title()).toBe('MCP servers of all projects');
    projects.select(null);
    await settle();
    expect(title()).toBe('MCP servers of all projects');
    expect(document.querySelector<HTMLButtonElement>('[data-scope="project"]')!.disabled).toBe(true);
  });
});
