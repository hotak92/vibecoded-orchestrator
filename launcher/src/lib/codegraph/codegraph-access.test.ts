// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { readersOf, saveReaders, type Invoke } from './codegraph-access';

/** The answer `codegraph_list_access` gives (`CodegraphAccessMatrix` in Rust). */
const MATRIX = {
  project_id: 'owner',
  can_read_from: [{ id: 'other', name: 'Other' }],
  readable_by: [{ id: 'a', name: 'A' }, { id: 'b', name: 'B' }],
};

function backend(answer: () => unknown) {
  const grants: Array<[string, string]> = [];
  const invoke = (async (cmd: string, args?: Record<string, any>) => {
    if (cmd === 'codegraph_list_access') return answer();
    grants.push([args!.req.grantee_project_id, args!.req.access_level]);
    return null;
  }) as Invoke;
  return { invoke, grants };
}

describe('code graph access', () => {
  it('starts from the projects that can read this code graph', async () => {
    const { invoke } = backend(() => MATRIX);
    expect(await readersOf(invoke, 'owner')).toEqual(new Set(['a', 'b']));
  });

  it('saving without a change revokes nothing', async () => {
    const { invoke, grants } = backend(() => MATRIX);
    const now = await readersOf(invoke, 'owner');
    await saveReaders(invoke, 'owner', now, new Set(now));
    expect(grants).toEqual([]);
  });

  it('writes only what changed', async () => {
    const { invoke, grants } = backend(() => MATRIX);
    await saveReaders(invoke, 'owner', new Set(['a', 'b']), new Set(['b', 'c']));
    expect(grants.sort()).toEqual([['a', 'none'], ['c', 'read']]);
  });

  it('a failed read is an error, not "nobody"', async () => {
    const failing = backend(() => {
      throw new Error('database is locked');
    });
    await expect(readersOf(failing.invoke, 'owner')).rejects.toThrow('locked');
    await expect(readersOf(backend(() => ({})).invoke, 'owner')).rejects.toThrow();
  });
});
