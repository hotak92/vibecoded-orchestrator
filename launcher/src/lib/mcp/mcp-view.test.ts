// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { commandLine, envKeys, filterMcpServers, parseArgsText, parseEnvText, type McpServer } from './mcp-view';

function srv(p: Partial<McpServer> & { id: string }): McpServer {
  return {
    name: p.id,
    description: '',
    enabled: true,
    command: 'node',
    args: [],
    env: {},
    min_tier: 'free',
    port: null,
    configurable: true,
    ...p,
  };
}

describe('parseArgsText / parseEnvText', () => {
  it('splits args by line and drops blanks', () => {
    expect(parseArgsText(' --port \n\n 8080\n')).toEqual(['--port', '8080']);
    expect(parseArgsText('')).toEqual([]);
  });
  it('reads KEY=VALUE lines, keeps later = in the value, skips bad lines', () => {
    expect(parseEnvText('A=1\nB = x=y \nnoequals\n=novalue\n')).toEqual({ A: '1', B: 'x=y' });
  });
});

describe('envKeys / commandLine', () => {
  it('lists only the env names, sorted', () => {
    expect(envKeys(srv({ id: 'a', env: { Z: 'secret', A: 'x' } }))).toEqual(['A', 'Z']);
  });
  it('joins the command and args', () => {
    expect(commandLine(srv({ id: 'a', command: 'npx', args: ['-y', 'pkg'] }))).toBe('npx -y pkg');
  });
});

describe('filterMcpServers', () => {
  const list = [
    srv({ id: 'weaviate-kg', name: 'Weaviate KG', configurable: false }),
    srv({ id: 'my', name: 'alpha', enabled: false, description: 'reads databases' }),
    srv({ id: 'b', name: 'Beta' }),
  ];
  it('puts enabled servers first, then by name', () => {
    expect(filterMcpServers(list, '', 'all').map((s) => s.id)).toEqual(['b', 'weaviate-kg', 'my']);
  });
  it('filters by state and kind', () => {
    expect(filterMcpServers(list, '', 'disabled').map((s) => s.id)).toEqual(['my']);
    expect(filterMcpServers(list, '', 'system').map((s) => s.id)).toEqual(['weaviate-kg']);
    expect(filterMcpServers(list, '', 'custom').map((s) => s.id)).toEqual(['b', 'my']);
  });
  it('matches text in the description too', () => {
    expect(filterMcpServers(list, 'DATABASE', 'all').map((s) => s.id)).toEqual(['my']);
  });
});
