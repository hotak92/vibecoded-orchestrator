// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Which audit entries the page asks for: the "This project | All projects"
// switch (`$lib/scope`) plus, under "All projects", the entries that belong
// to no single project.

import type { Scope } from '$lib/scope';

// Sentinels used by the secrets layer (and any future scope-level
// operation) when an audit row isn't tied to a single project. See
// `commands/secrets_cmd.rs` SENTINEL_GLOBAL / SENTINEL_SHARED.
export const SENTINEL_GLOBAL = '_global_';
export const SENTINEL_SHARED = '_user_shared_';

/** The newest entries one read returns; the page says so when it is reached. */
export const AUDIT_MAX_ROWS = 5000;

/** What "All projects" shows: every entry, or only one kind of
 *  project-less entry. */
export type AuditAllFilter = 'all' | typeof SENTINEL_SHARED | typeof SENTINEL_GLOBAL;

export const AUDIT_ALL_FILTERS: { value: AuditAllFilter; label: string }[] = [
  { value: 'all', label: 'All changes' },
  { value: SENTINEL_SHARED, label: 'shared (cross-project)' },
  { value: SENTINEL_GLOBAL, label: 'global' },
];

/** The `projectId` to pass to `list_audit_events`; undefined = no filter. */
export function auditProjectFilter(
  scope: Scope,
  selectedProjectId: string | null | undefined,
  allFilter: AuditAllFilter,
): string | undefined {
  if (scope === 'project' && selectedProjectId) return selectedProjectId;
  return allFilter === 'all' ? undefined : allFilter;
}
