// SPDX-License-Identifier: AGPL-3.0-or-later
// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const { invoke } = vi.hoisted(() => ({ invoke: vi.fn() }));
vi.mock('$lib/tauri', () => ({ invoke }));

import McpServerList from './McpServerList.svelte';

let app: Record<string, unknown> | null = null;
let off: Set<string>;
/** Off in Claude Code's list with no record of the launcher's own. */
let offOutside: Set<string>;
let failRead: boolean;

beforeEach(() => {
  off = new Set();
  offOutside = new Set();
  failRead = false;
  invoke.mockReset();
  invoke.mockImplementation(async (cmd: string, a: Record<string, unknown>) => {
    const m = { description: '', command: 'x', args: [], env: {}, min_tier: 'free', port: null, configurable: true };
    switch (cmd) {
      case 'get_mcp_servers':
        return [
          { ...m, id: 'playwright', name: 'Playwright', enabled: true },
          { ...m, id: 'search', name: 'Search', enabled: false },
        ];
      case 'list_project_mcp_servers':
        return [
          { mcp_name: 'notes-api', is_user_added: true, source_file: '.mcp.json', enabled: true, command: 'node', config: {} },
        ];
      case 'list_project_mcp_permissions':
        if (failRead) throw new Error('not valid JSON');
        return (a.serverIds as string[]).map((id) => ({
          server_id: id, enabled: !off.has(id) && !offOutside.has(id), explicit: off.has(id),
        }));
      case 'set_project_mcp_permission':
        off.add(a.serverId as string);
    }
    return null;
  });
});

afterEach(async () => {
  if (app) await unmount(app);
  app = null;
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
});

async function settle() {
  for (let i = 0; i < 8; i++) {
    await Promise.resolve();
    await tick();
  }
}
async function render() {
  const onShowAll = vi.fn();
  app = mount(McpServerList, {
    target: document.body,
    props: { projectId: 'p1', projectName: 'my-shop', onShowAll },
  });
  await settle();
  return onShowAll;
}
const row = (id: string) => document.querySelector<HTMLElement>(`[data-mcp="${id}"]`)!;

describe('McpServerList', () => {
  it('turns a server off and shows the state it reads back', async () => {
    await render();
    const input = row('playwright').querySelector('input')!;
    expect(input.checked).toBe(true);
    input.click();
    await settle();
    expect(row('playwright').dataset.state).toBe('off');
    expect(row('playwright').textContent).toContain('Off in my-shop');
  });

  it('says a server was turned off outside, and threatens no side effect', async () => {
    offOutside.add('playwright');
    await render();
    const text = row('playwright').textContent!;
    expect(text).toContain('Turned off outside the launcher.');
    expect(text).not.toContain('another server');
  });

  it('goes back to the real state when the write fails', async () => {
    await render();
    const real = invoke.getMockImplementation()!;
    invoke.mockImplementation(async (cmd: string, a: Record<string, unknown>) => {
      if (cmd === 'set_project_mcp_permission') throw new Error('file is locked');
      return real(cmd, a);
    });
    const input = row('playwright').querySelector('input')!;
    input.click();
    await settle();
    expect(row('playwright').dataset.state).toBe('on');
    expect(row('playwright').querySelector('input')!.checked).toBe(true);
  });

  it('has no switch for a server that is off for all projects, only the way there', async () => {
    const onShowAll = await render();
    expect(row('search').textContent).toContain('Off for all projects');
    expect(row('search').querySelector('input')).toBeNull();
    row('search').querySelector('button')!.click();
    expect(onShowAll).toHaveBeenCalledOnce();
  });

  it('unregisters only after a yes, and only a server the user added', async () => {
    await render();
    expect(row('playwright').querySelector('button')).toBeNull();
    const calls = () => invoke.mock.calls.filter(([c]) => c === 'unregister_project_mcp_server');
    vi.stubGlobal('confirm', () => false);
    row('notes-api').querySelector('button')!.click();
    await settle();
    expect(calls()).toHaveLength(0);
    vi.stubGlobal('confirm', () => true);
    row('notes-api').querySelector('button')!.click();
    await settle();
    expect(calls()).toEqual([
      ['unregister_project_mcp_server', { projectId: 'p1', mcpName: 'notes-api' }],
    ]);
  });

  it('says it could not read instead of showing servers as on', async () => {
    failRead = true;
    await render();
    expect(document.querySelector('[role="alert"]')!.textContent).toContain('not valid JSON');
    expect(document.querySelector('[data-mcp]')).toBeNull();
  });
});
