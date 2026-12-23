// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.102 W6-AA (owner naming, 2026-10-13): the user-visible wording of the
// extra code-graph paths panel (ExtraCodegraphPathsPanel.svelte). The option
// is "Add code folder" because a folder added there now governs TWO things:
// it is indexed into the project's code graph, AND isolated subagents may get
// worktrees there through lane reservations (vco_lib/lane_reservation.py
// allow-lists the project plus its ENABLED code folders).
//
// Internal names are unchanged — the `project_codegraph_extra_paths` table,
// the hub's `code_graph_extra_paths` field and the component file names — so
// no migration is involved. One home for the strings, so the panel, its
// modals' titles and the tests cannot drift apart.

export const CODE_FOLDER = {
  heading: 'Code folders',
  addButton: 'Add code folder',
  addButtonBusy: 'Picking…',
  addAria: 'Add a code folder',
  help: "Indexed in this project's code graph, and subagents may get isolated worktrees there.",
  details:
    'Use it for folders that are not launcher projects themselves, e.g. a sibling git repo ' +
    'you want to query alongside your own code. Edits to files in these folders are ' +
    'auto-indexed. Symlinks are resolved on add — folders show their real on-disk location.',
  empty: 'No code folders added. Click "Add code folder" to index a folder.',
  listAria: 'Code folders',
  pickerTitle: 'Select a code folder',
  disabledAria: 'This code folder is currently disabled',
  disableHelp: 'Disable removes this folder’s entries from the code graph; re-enable to re-index them.',
} as const;

/** ExtrasDisambiguationModal: the picked folder is itself a launcher
 *  project. The "anyway" choice adds it as a code folder of THIS project
 *  (indexed here, and lane reservations may put worktrees there); the other
 *  choice grants access-matrix reads instead. Not "read-only path": a code
 *  folder is where isolated subagents may now write. */
export const CODE_FOLDER_DISAMBIG = {
  addAnywayButton: 'Add as code folder anyway',
  addAnywayBusy: 'Adding code folder...',
  addAnywayAria: 'Add this folder as a code folder anyway',
  grantAria: 'Grant access matrix instead of adding a code folder',
  insteadLead: 'Instead of adding it as a code folder, you can grant',
  hint:
    'Picking "Add as code folder anyway" indexes the folder into this ' +
    "project's own codegraph collection, and isolated subagents may get " +
    'worktrees there. Both choices show results in this project\'s',
} as const;

/** Sync-modal title after a folder is enabled again. */
export function reenabledTitle(): string {
  return 'Re-syncing after re-enabling code folder';
}

/** Sync-modal title after a folder is disabled. */
export function disabledTitle(projectName: string): string {
  return `Re-syncing ${projectName} codegraph after disabling code folder`;
}

/** Sync-modal title after a folder is removed. */
export function removedTitle(projectName: string): string {
  return `Re-syncing ${projectName} codegraph after code folder removal`;
}

/** The confirm() text before removing a folder. */
export function removeConfirm(path: string): string {
  return (
    `Remove code folder '${path}' from this project?\n\n` +
    "This folder's code-graph entries will be deleted from every code " +
    'collection. Files on disk are untouched. Re-adding the folder ' +
    're-indexes it. Isolated subagents can no longer get worktrees there.'
  );
}

/** v0.2.111 M4: the confirm() text before DISABLING a folder. Disable deletes
 *  every code-graph entry of the folder (embeddings are costly to rebuild),
 *  so it says so and names the re-embed cost of re-enabling. */
export function disableConfirm(path: string): string {
  return (
    `Disable code folder '${path}'?\n\n` +
    "This folder's code-graph entries will be deleted from every code " +
    'collection. Files on disk are untouched. Re-enabling re-indexes the ' +
    'folder and re-computes every embedding, which can take a long time ' +
    'on a large folder.'
  );
}

/** v0.2.105: the success toast after Remove / Disable. The removed-extras
 *  purge deletes rows only when the hub positively knows the folder was
 *  removed or disabled; when it could not (or only partly), the toast says
 *  the rows were KEPT — never "pruned" for rows that are still there. */
export function purgedToast(
  label: string,
  outcome: { purged_rows?: number; purge_note?: string | null },
): string {
  const rows = outcome.purged_rows ?? 0;
  if (outcome.purge_note) {
    return (
      `Re-synced; ${rows} entries from ${label} removed — the rest are kept for now: ` +
      outcome.purge_note
    );
  }
  return `Re-synced; ${rows} entries from ${label} removed`;
}
