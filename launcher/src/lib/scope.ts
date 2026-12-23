// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "This project | All projects": the one home of the scope rule shared by
// every page that makes sense both ways (approved GUI mockup, 2026-12-23).
//
// The rule:
//   - a page opens on the project selected in the top bar;
//   - "All projects" is a choice made while looking at one project: it is not
//     stored, and selecting another project goes back to "This project";
//   - with no project selected, only "All projects" can be shown.
//
// A page keeps `let choice = $state<ScopeChoice | null>(null)`, derives its
// scope with `resolveScope(choice, $selectedProject?.id)` and stores
// `chooseScope(...)` when the switch changes. A choice made for another project
// does not apply, and the page also drops it when the selection changes, or it
// would come back with that project:
//   $effect.pre(() => { if (choice && choice.projectId !== id) choice = null; });

export type Scope = 'project' | 'all';

/** What the user picked, and the project that was selected at that moment. */
export interface ScopeChoice {
  projectId: string;
  scope: Scope;
}

export function resolveScope(
  choice: ScopeChoice | null,
  selectedProjectId: string | null | undefined,
): Scope {
  if (!selectedProjectId) return 'all';
  return choice?.projectId === selectedProjectId ? choice.scope : 'project';
}

/** The choice to store for a click on the switch. Null without a project:
 *  there is nothing to choose then. */
export function chooseScope(
  scope: Scope,
  selectedProjectId: string | null | undefined,
): ScopeChoice | null {
  return selectedProjectId ? { projectId: selectedProjectId, scope } : null;
}

/** Who a page title is about: "Knowledge Graph of <this>". */
export function scopeSubject(scope: Scope, projectName: string | null | undefined): string {
  return scope === 'project' && projectName ? projectName : 'all projects';
}
