// SPDX-License-Identifier: AGPL-3.0-or-later
import { beforeEach, describe, expect, it, vi } from 'vitest';

const { invoke } = vi.hoisted(() => ({ invoke: vi.fn() }));
vi.mock('$lib/tauri', () => ({ invoke }));

import {
  isProjectMcpToggle,
  loadOffInProjects,
  loadProjectMcp,
  mergeProjectMcp,
  setProjectMcp,
  type ProjectMcpPermission,
  type ProjectMcpRegistryRow,
} from './project-mcp';
import type { McpServer } from './mcp-view';

const machine = (id: string, enabled = true): McpServer => ({
  id, name: id, description: '', enabled, command: 'node', args: [], env: {},
  min_tier: 'free', port: null, configurable: true,
});
const reg = (mcp_name: string, p: Partial<ProjectMcpRegistryRow> = {}): ProjectMcpRegistryRow => ({
  mcp_name, is_user_added: false, source_file: null, enabled: true, command: null, config: {}, ...p,
});
const perm = (server_id: string, enabled: boolean, explicit = !enabled): ProjectMcpPermission => ({
  server_id, enabled, explicit,
});
const retired = { _vct_retired: { badge: 'retired in v0.2.90: dropped' } };

beforeEach(() => {
  invoke.mockReset();
});

describe('mergeProjectMcp', () => {
  it('joins the servers of the computer and of the project, one row each', () => {
    const rows = mergeProjectMcp(
      [machine('playwright'), machine('search')],
      [reg('search'), reg('notes-api', { source_file: '.mcp.json', is_user_added: true })],
      [perm('playwright', true), perm('search', false), perm('notes-api', true)],
    );
    expect(rows.map((r) => [r.id, r.state, r.origin, r.registered])).toEqual([
      ['notes-api', 'on', 'project', true],
      ['playwright', 'on', 'computer', false],
      ['search', 'off', 'computer', true],
    ]);
    expect(rows[0].canUnregister).toBe(true);
  });

  it('takes on/off from what Claude Code honours, not from the registry row', () => {
    const [row] = mergeProjectMcp([], [reg('notes-api', { enabled: true })], [perm('notes-api', false)]);
    expect(row.state).toBe('off');
    const [other] = mergeProjectMcp([], [reg('notes-api', { enabled: false })], [perm('notes-api', true)]);
    expect(other.state).toBe('on');
  });

  it('says a server is off for all projects, unless the project declares it itself', () => {
    const off = [machine('search', false)];
    expect(mergeProjectMcp(off, [], [perm('search', true)])[0].state).toBe('off-all');
    // A row VCO seeded is not a declaration.
    expect(
      mergeProjectMcp(off, [reg('search', { source_file: 'convergence' })], [perm('search', true)])[0].state,
    ).toBe('off-all');
    expect(
      mergeProjectMcp(off, [reg('search', { source_file: '.mcp.json' })], [perm('search', true)])[0].state,
    ).toBe('on');
  });

  it('keeps the retirement note, and says when the user turned it back on', () => {
    const [gone] = mergeProjectMcp([], [reg('old', { enabled: false, config: retired })], [perm('old', true)]);
    expect([gone.state, gone.retiredNote]).toEqual(['retired', 'retired in v0.2.90: dropped']);
    const [back] = mergeProjectMcp([], [reg('old', { config: retired })], [perm('old', true)]);
    expect([back.state, back.retiredNote]).toEqual(['on', 'retired in v0.2.90: dropped (re-enabled by you)']);
  });

  it('flags a state changed outside the launcher', () => {
    const flag = (enabled: boolean, explicit: boolean) =>
      mergeProjectMcp([machine('a')], [], [perm('a', enabled, explicit)])[0].changedOutside;
    expect(flag(false, false)).toBe(true);
    expect(flag(true, true)).toBe(true);
    expect(flag(false, true)).toBe(false);
    expect(flag(true, false)).toBe(false);
  });
});

describe('loadProjectMcp / setProjectMcp', () => {
  it('asks for the state of every server of both sources, once', async () => {
    invoke.mockImplementation(async (cmd: string, args: { serverIds?: string[] }) => {
      if (cmd === 'get_mcp_servers') return [machine('search')];
      if (cmd === 'list_project_mcp_servers') return [reg('search'), reg('notes-api')];
      return args.serverIds!.map((id) => perm(id, true));
    });
    expect((await loadProjectMcp('p1')).map((r) => r.id)).toEqual(['notes-api', 'search']);
    expect(invoke).toHaveBeenCalledWith('list_project_mcp_permissions', {
      projectId: 'p1',
      serverIds: ['search', 'notes-api'],
    });
  });

  it('uses the registry command only for a server the project has a row for', async () => {
    await setProjectMcp('p1', { id: 'a', registered: true }, false);
    expect(invoke).toHaveBeenLastCalledWith('set_project_mcp_server_enabled', {
      projectId: 'p1', mcpName: 'a', enabled: false,
    });
    await setProjectMcp('p1', { id: 'b', registered: false }, true);
    expect(invoke).toHaveBeenLastCalledWith('set_project_mcp_permission', {
      projectId: 'p1', serverId: 'b', enabled: true,
    });
  });
});

describe('loadOffInProjects', () => {
  it('names the projects per server and keeps an unreadable project apart', async () => {
    invoke.mockImplementation(async (_cmd: string, { projectId }: { projectId: string }) => {
      if (projectId === 'p3') throw new Error('locked');
      return [perm('a', projectId !== 'p1'), perm('b', true)];
    });
    const projects = [
      { id: 'p1', name: 'my-shop' },
      { id: 'p2', name: 'travel-app' },
      { id: 'p3', name: 'notes-api' },
    ];
    expect(await loadOffInProjects(projects, ['a', 'b'])).toEqual({
      byServer: { a: ['my-shop'] },
      unread: ['notes-api'],
    });
  });
});

describe('isProjectMcpToggle', () => {
  it('is the project-wide record only, not one agent’s own scope', () => {
    expect(isProjectMcpToggle({ subject: '@project', kind: 'mcp_server' })).toBe(true);
    expect(isProjectMcpToggle({ subject: 'agent:planner', kind: 'mcp_server' })).toBe(false);
    expect(isProjectMcpToggle({ subject: '@project', kind: 'allowed_tool' })).toBe(false);
  });
});
