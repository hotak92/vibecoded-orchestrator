// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "Assign access..." on the Code Graph page: who may read one project's code
// graph, and what to write when that choice changes. The Tauri call is passed
// in, so both are unit-tested (`codegraph-access.test.ts`).

import type { CodegraphAccessMatrix } from '$lib/types/project-state';

export type Invoke = <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>;

/** Ids of the projects that can read the owner's code graph now. Throws when
 *  that cannot be read: an empty answer would look like "nobody". */
export async function readersOf(invoke: Invoke, ownerId: string): Promise<Set<string>> {
  const matrix = await invoke<CodegraphAccessMatrix>('codegraph_list_access', { projectId: ownerId });
  return new Set(matrix.readable_by.map((p) => p.id));
}

/** Write only what the user changed; every other grant is left alone. */
export async function saveReaders(
  invoke: Invoke,
  ownerId: string,
  before: ReadonlySet<string>,
  after: ReadonlySet<string>,
): Promise<void> {
  const changed = [...new Set([...before, ...after])].filter((id) => before.has(id) !== after.has(id));
  await Promise.all(
    changed.map((id) =>
      invoke('codegraph_grant_access', {
        req: {
          grantor_project_id: ownerId,
          grantee_project_id: id,
          access_level: after.has(id) ? 'read' : 'none',
        },
      }),
    ),
  );
}
