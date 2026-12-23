---
title: Project-extra codegraph paths
type: concept
tags:
  - codegraph
  - launcher
  - multi-codebase
  - mid-level-architecture
  - identity-tab
  - hub-resolver
  - low-level-implementation
created: 2026-06-05T00:00:00Z
updated: 2026-12-10T00:00:00Z
status: active
---

# Project-extra codegraph paths

## What it is

A way to index **additional filesystem folders** into a project's
codegraph collection from the launcher's Identity tab — without making
those folders launcher projects. Since v0.2.102 the launcher calls them
**code folders** ("Code folders" panel, "Add code folder" button); the
internal names (`project_codegraph_extra_paths` table, the hub's
`code_graph_extra_paths` field, the component file names) are unchanged.

A code folder is no longer a read-only reference: lane reservations
(`vco_lib/lane_reservation.py`) may create isolated subagent worktrees in
the project itself, in any of its ENABLED code folders, or in a git repository
of its own inside one of them.

**Canonical use case**: a user working in a private fork wants their `hybrid_search`
+ `search_code_graph` queries to see entries from a sibling
`vibecoded-orchestrator/` public-repo clone, but doesn't want to register
that clone as a launcher project (which would create `.claude/` state in it
and turn it into a write target).

## Architecture

Four surfaces co-evolve:

| Layer | Component | What it does |
|---|---|---|
| DB | `project_codegraph_extra_paths` (migration 026) | Persists `(project_id, path, label, added_at, last_indexed_at, last_indexed_commit, enabled)` per row, PK `(project_id, path)`, CASCADE on project delete |
| Launcher (Tauri) | `commands::project_codegraph_extras` | 6 commands: list / add / remove / set_enabled / sync / reindex. Per-project mutex serialises add→reindex sequences. Disambiguation response when path is an existing launcher project |
| Hub resolver | `code_graph_extra_paths: Vec<{path, enabled, last_indexed_commit}>` on `/api/v1/projects/{id}/config` | Additive field; older clients ignore. Only enabled rows projected |
| GUI (Svelte) | `ExtraCodegraphPathsPanel.svelte` + `ExtrasDisambiguationModal` + `ExtrasSyncProgressModal` | Per-row sync/disable/remove. Auto-sync on add. Remove/disable purges that folder's rows (see below). Hide-to-pill on long syncs |
| Hooks | `stop-codegraph-drain.sh` (+ `.ps1`) → `vco_lib.codegraph_extras_refresh` | Since v0.2.107 an edit queues nothing: an enabled code folder is re-indexed into the CURRENT project's prefix when ITS HEAD moves (commit-range refresh, throttled per folder). Since v0.2.111 a non-git extra is refreshed when the analyzer's own file-list fingerprint (path, size, mtime) changes; the same listing drives orphan reconciliation. `_lib/route-touched-path.sh` (+ `.ps1`) reads the enabled-folder list only to list such edits in the end-of-turn reminder |
| Analyzer CLI | `--extra-path <DIR>` (repeatable) + `--since-commit <SHA>` | Walks all source roots in ONE pass; `visited_uuids` is the UNION across primary repo + all extras. Schema adds `project_source` property to all 5 code collections |

## The critical invariant

**`--prune-stale` runs MUST visit every file currently meant to be in the
project's codegraph in ONE invocation.** Multi-pass with `--prune-stale`
would cause each pass to delete the OTHER passes' UUIDs.

Since v0.2.105 the prune is also SCOPED to what the run walked
(`vco_lib.codegraph_source_scope.prune_scope_for_walk`): it judges only rows
whose `project_source` is the walked root or an extra walked in the same run.
Rows of an extra folder the run did not walk are left alone, so a resync of
the primary root can no longer delete the extras' rows. An unstamped legacy
row is kept unless the project positively has no extra folder.

Locked in at TWO layers:

1. **Launcher** (`reindex_project_codegraph_after_extras_change` in `project_codegraph_extras.rs`): always builds a single `code-graph-analyze` invocation with the project's `folder_path` as primary path AND every enabled extra via `--extra-path`. Per-project mutex prevents a concurrent add/remove from racing the snapshot read.
2. **Analyzer** (`analyze_repository` in `analyze_code_graph.py`): `visited_uuids` is a single set re-initialised ONCE per run (`self.visited_uuids = set()` at the top of `analyze_repository`). The dispatcher loop iterates `[repo_path] + canonical_extras`, accumulating into the same set. `_prune_stale_objects()` runs ONCE at the end. Test `test_visited_uuids_is_single_shared_set` makes regression structurally impossible.

## Disambiguation flow

When the user picks a path that matches an existing launcher project's
`folder_path`, the Tauri command returns:

```json
{"action": "disambiguation_required",
 "existing_project": {"id": "...", "name": "...", "slug": "...", "folder_path": "..."},
 "path": "/canonical/input"}
```

The GUI shows a modal with three buttons:
- **"Add as project (grant access matrix)"** → calls existing
  `codegraph_grant_access` with `grantor=existing`, `grantee=current`,
  `access=read`. The current project gains read access on the
  existing project's already-maintained codegraph.
- **"Add as code folder anyway"** → re-calls `add_project_codegraph_extra_path`
  with `force: true`. Persists the row, triggers auto-sync.
- **"Cancel"** → no-op.

This pattern lets the user either re-use a sibling project's continuously-
maintained codegraph (cheaper, always-fresh) or add the folder as a code
folder of the current project (single-collection queries, no permission
management — and lane reservations may put isolated worktrees there).

## Path canonicalisation rules

Enforced at the Tauri-command boundary BEFORE INSERT (SQLite has no
path primitives):

- Reject empty / whitespace-only / relative / non-existent / non-directory
- `dunce::canonicalize` resolves symlinks, normalises segments (Windows
  drive-letter form rather than UNC `\\?\` form)
- Backslashes → forward slashes (cross-platform prefix-match storage form)
- Lowercase drive letter on Windows
- Trailing separator stripped (so SQL `WHERE ? LIKE path || '%'` is
  unambiguous)

The hub resolver returns the canonical form so hooks can substring-match
against `EDITED_FILE` directly.

## Hook ordering (retired)

The per-edit routing that decided "own repo / extra folder / sibling project"
for every edit (the queue + Stop drain, and the standalone
`code-graph-incremental.sh`) was retired in v0.2.107: the code graph follows
commits, so an extra folder is re-indexed by its own HEAD moves.

## What's NOT in scope

- KG syncing: extra paths' `knowledge/` subdirs are NOT auto-synced into
  the project's KG. Codegraph only.
- Treating code folders as read-only: since v0.2.102 lane reservations may
  create isolated subagent worktrees in an enabled code folder.
- Whole-collection destruction on row delete: NOT done by `--prune-stale`
  (since v0.2.105 it is scoped to the walked roots and never touches another
  folder's rows), and never by destroying the collection. A removed or
  disabled folder's rows are deleted by `vco_lib.codegraph_source_purge`. Since
  v0.2.111 Remove/Disable first runs that purge for the explicit source and
  mutates the launcher row only when every delete succeeded; failure leaves the
  row enabled/present. A background sweep handles older/manual DB changes, and
  the doctor's exact source census prints an explicit `--source` remedy for
  leftovers (`--source` refuses the project's own folder, and any still-enabled
  folder — compared in resolved form — unless the launcher's Disable/Remove
  passes `--for-disable`). Disable asks first (its confirmation names the
  re-embed cost), clears the old commit baseline; re-enable re-indexes.
- Since v0.2.111 `vco_lib.codegraph_path_reconcile` is the ONE orphan core for
  every root and all five code collections (`reconcile_core`: indexed paths
  of one root minus its present paths). Whole-root walks reconcile their own
  discovered files; the HEAD catch-up's daily sweep and the extras refresh use
  the analyzer's `--list-files` mode (the primary is listed WITH `.claude`, a
  superset, because the per-project `.claude` choice lives in the launcher).
  Missing/unreadable roots, zero/undeterminable listings, all-missing path
  sets and subfolders that exist but list nothing (empty mount point,
  unreadable directory) delete nothing; in a git root a still-committed file
  keeps its rows. `.claude/**` rows are judged only by a walk given an
  EXPLICIT `.claude` flag — every launcher walk passes the project's setting,
  extra syncs pass `--no-index-dot-claude`, and a flagless walk (HEAD
  catch-up, resync driver, bare CLI) keeps them. Unchanged files are not
  parsed or re-embedded.
- Filtered (narrowed) reads cannot use the cursor (Weaviate refuses `after`
  with `where`) and must keep `offset + limit` within QUERY_MAXIMUM_RESULTS
  (10,000): `codegraph_resync._fetch_narrowed_rows` stays inside that window
  and hands a larger match set to the whole-class cursor.

## Audit-log events

Every transition records to `audit_log`:

- `codegraph_extra_path_added` / `codegraph_extra_path_added_force` (user
  picked "Add as code folder anyway" after disambiguation)
- `codegraph_extra_path_removed`
- `codegraph_extra_path_enabled_toggled`
- `codegraph_extra_path_purged` (the successful explicit-source purge before a
  Remove/Disable row mutation, with its deleted-object count)
- `codegraph_extra_path_synced`
- `codegraph_reindex_after_extras_change` (with the full path list +
  prune flag + counts)

## Cross-references

- [[refines::Multi-codebase code graph detection]] — extends the existing
  sibling-detection pattern with a new explicit-path source
- [[refines::Pre-install catalog architecture — L0 public endpoint + post-install on-disk manifest]] — uses the same hub-resolver field-addition pattern (additive, default-empty, schema_version unchanged)

## Implementation files

- `launcher/src-tauri/vct-launcher-core/src/db/migrations/026_project_codegraph_extra_paths.sql`
- `launcher/src-tauri/vct-launcher-core/src/db/codegraph_extras.rs`
- `launcher/src-tauri/src/commands/project_codegraph_extras.rs`
- `launcher/src-tauri/vct-hub/src/config_api.rs` (additive field + struct)
- `launcher/src/lib/project-state/ExtraCodegraphPathsPanel.svelte`
- `launcher/src/lib/components/ExtrasDisambiguationModal.svelte`
- `launcher/src/lib/components/ExtrasSyncProgressModal.svelte`
- `launcher/src/lib/api/codegraph_extras.ts`
- `launcher/src/lib/types/codegraph-extras.ts`
- `launcher/src/lib/project-state/code-folder-labels.ts` (the user-visible "code folder" strings)
- `vco_lib/lane_reservation.py` (enabled code folders are allowed worktree targets)
- `templates/hooks/_lib/route-touched-path.sh` / `.ps1`, `templates/hooks/stop-codegraph-drain.sh` / `.ps1`, `vco_lib/codegraph_extras_refresh.py`
- `templates/scripts/analyze_code_graph.py` (+ `.claude/scripts/` mirror)
- `templates/scripts/vct_project_config.sh` / `.ps1` (+ `.claude/scripts/` mirrors)
- `vco_lib/project_config.py` (Python resolver client field)

## Tests

- `tests/test_analyze_code_graph_extras.py` — 12 tests, including the
  critical-invariant lock-in `test_visited_uuids_is_single_shared_set`
- `tests/test_vct_project_config_extras.sh` — 9 tests, bash resolver
  `--field code_graph_extra_paths` rendering
- `tests/test_project_config.py::CodeGraphExtraPathsTest` — 8 tests,
  Python `ProjectConfig.code_graph_extra_paths` parse/round-trip
- Rust DB layer: 20 tests in `vct-launcher-core::db::codegraph_extras::tests`
- Rust Tauri commands: 26 tests in `project_codegraph_extras::tests`
- Rust hub resolver: 4 tests in `config_api::tests`
- Svelte wrapper: 11 vitest tests in `codegraph_extras.test.ts`

**Total: +101 tests across all 5 surfaces** (Rust core + Rust hub +
Rust launcher + Python + Svelte/TS).
