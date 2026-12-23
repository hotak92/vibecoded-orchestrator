// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { parse } from 'svelte/compiler';
import { isIdent, registeredCommands, walk } from '../test-support/wiring-ast';
import { loadRustFile } from '../test-support/source-census';
import { ignoreFileText, loadIgnoreFileStatus, type IgnoreFileStatus } from './codegraph-ignore-file';

vi.setConfig({ testTimeout: 20000 });

const here = dirname(fileURLToPath(import.meta.url));
const base: IgnoreFileStatus = JSON.parse(
  readFileSync(resolve(here, '../../../../tests/fixtures/codegraph_ignore_file_status.json'), 'utf8'),
);

describe('ignoreFileText', () => {
  it('names the file and both counts', () => {
    expect(ignoreFileText(base)).toContain('in force: it leaves out 2 source files and brings back 1 source file.');
  });
  it('says a cut count is a lower bound', () => {
    expect(ignoreFileText({ ...base, complete: false })).toContain('at least 2 source files');
  });
  it('says why a broken file is not used', () => {
    const t = ignoreFileText({ ...base, problem: 'it is not UTF-8 text' });
    expect(t).toContain('not used: it is not UTF-8 text');
    expect(t).not.toContain('in force');
  });
  it('explains the file when there is none', () => {
    expect(ignoreFileText({ ...base, present: false })).toContain('add a .vcoignore file');
  });
});

describe('wiring', () => {
  it('asks the registered command for this project', async () => {
    const invoke = vi.fn().mockResolvedValue(base);
    await loadIgnoreFileStatus('p1', { invoke });
    expect(invoke).toHaveBeenCalledWith('codegraph_ignore_file_status', { projectId: 'p1' });
    expect(registeredCommands(loadRustFile('src/lib.rs')!)).toContain('codegraph_ignore_file_status');
  });

  it('the Codegraph tab loads the status and renders its text', () => {
    const ast = parse(readFileSync(resolve(here, 'KgCodegraphTab.svelte'), 'utf8'), {
      modern: true,
    }) as unknown as { instance: unknown; fragment: unknown };
    const calls = (part: unknown, name: string) =>
      [...walk(part)].filter((n) => n.type === 'CallExpression' && isIdent(n.callee, name));
    expect(calls(ast.instance, 'loadIgnoreFileStatus')).toHaveLength(1);
    expect(calls(ast.fragment, 'ignoreFileText')).toHaveLength(1);
  });
});
