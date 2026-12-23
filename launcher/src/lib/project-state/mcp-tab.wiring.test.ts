// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Wiring guard for the per-project MCP list (v0.2.102 W5-B C4, reworked with
// the "This project | All projects" switch, 2026-12-23).
//
// THE DEFECT IT PINS: a project had two MCP lists with two different reads,
// and they could disagree. Every surface must mount the ONE list; the
// Permissions tab must hold no MCP switch of its own. What the list does is
// tested by driving it (McpServerList.svelte.test.ts); the ~/.claude.json
// side is pinned in Rust (project_state_cmd.rs).
//
// Parsed with the Svelte compiler so a mention in a comment or a string
// cannot satisfy it.

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { parse } from 'svelte/compiler';
import { walk, isIdent } from '../test-support/wiring-ast';

type Node = Record<string, unknown>;

const here = dirname(fileURLToPath(import.meta.url));
const source = (rel: string) => readFileSync(resolve(here, rel), 'utf8');
const ast = (rel: string) => parse(source(rel), { modern: true }) as unknown as Node;

const PROJECT_PAGE = '../../routes/project/[id]/+page.svelte';

const mounts = (tree: Node, name: string) =>
  [...walk(tree.fragment)].some((n) => n.type === 'Component' && (n as Node).name === name);

const invoked = (tree: Node) =>
  [...walk(tree)]
    .filter((n) => n.type === 'CallExpression' && isIdent(n.callee, 'invoke'))
    .map((n) => ((n.arguments as Node[])[0] as Node).value);

describe('one MCP list for a project, on every surface', () => {
  it('is mounted by the MCP servers tab and by /mcp', () => {
    expect(mounts(ast('McpTab.svelte'), 'McpServerList')).toBe(true);
    expect(mounts(ast('../../routes/mcp/+page.svelte'), 'McpServerList')).toBe(true);
  });

  it('the project page offers the tab', () => {
    expect(mounts(ast(PROJECT_PAGE), 'McpTab')).toBe(true);
    expect(source(PROJECT_PAGE)).toContain("{ id: 'mcp', label: 'MCP servers' }");
  });

  it('the Permissions tab has no MCP switch of its own, and links to the list', () => {
    const names = invoked(ast('PermissionsTab.svelte'));
    expect(names).toContain('list_project_permissions'); // not vacuous
    expect(names.filter((n) => String(n).includes('mcp'))).toEqual([]);
    expect(source('PermissionsTab.svelte')).toContain('href="?section=mcp"');
  });
});
