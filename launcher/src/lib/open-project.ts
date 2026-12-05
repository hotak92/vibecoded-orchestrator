// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// "Open project" rules: the ONE home of the decisions behind the button that
// opens a project in the editor (`launch_project_in_editor`). Rendered by
// `components/OpenProjectButton.svelte`, which is mounted by the details
// drawer and is meant for the top bar, so both surfaces behave the same.
//
//   - No projects       → the button is disabled, the tooltip says why.
//   - One project       → a click opens it directly.
//   - A project selected (several projects) → a click opens it directly:
//                         the selector beside the button is the picker
//                         (review S2, 2026-12-04: it used to show a second
//                         picker, while the tooltip promised the selected
//                         project).
//   - Several projects, none selected → a click shows a picker, preselected
//                         with the last one opened, else the first;
//                         choosing one opens it.

/** localStorage key remembering the last project opened this way. */
export const LAST_LAUNCHED_KEY = 'vct.last_launched_project_id';

export type LaunchState = 'idle' | 'starting' | 'running' | 'error';

export function launchLabel(state: LaunchState): string {
  if (state === 'starting') return 'Starting…';
  if (state === 'error') return 'Retry';
  return 'Open project';
}

/** Tooltip; it describes what a click does, so it follows `planLaunch`. */
export function launchTitle(hasProjects: boolean, plan: LaunchPlan['kind'] = 'direct'): string {
  if (!hasProjects) return 'Create a project first to launch the orchestrator';
  return plan === 'pick'
    ? 'Pick a project to open (VS Code if installed, else terminal CLI)'
    : 'Open the selected project (VS Code if installed, else terminal CLI)';
}

export type LaunchPlan =
  | { kind: 'none' }
  | { kind: 'direct'; projectId: string }
  | { kind: 'pick'; defaultId: string };

export function planLaunch(
  projects: ReadonlyArray<{ id: string }>,
  currentId: string | null | undefined,
  lastLaunchedId: string | null | undefined,
): LaunchPlan {
  if (projects.length === 0) return { kind: 'none' };
  if (projects.length === 1) return { kind: 'direct', projectId: projects[0].id };
  if (currentId && projects.some((p) => p.id === currentId)) return { kind: 'direct', projectId: currentId };
  const defaultId = projects.find((p) => p.id === lastLaunchedId)?.id ?? projects[0].id;
  return { kind: 'pick', defaultId };
}

type KeyValueStore = Pick<Storage, 'getItem' | 'setItem'>;

/** Last project opened, or '' when unknown or storage is unavailable. */
export function readLastLaunched(storage: KeyValueStore | null | undefined): string {
  try {
    return storage?.getItem(LAST_LAUNCHED_KEY) ?? '';
  } catch {
    return '';
  }
}

/** Remember the project just opened; a storage failure is ignored. */
export function rememberLastLaunched(storage: KeyValueStore | null | undefined, projectId: string): void {
  try {
    storage?.setItem(LAST_LAUNCHED_KEY, projectId);
  } catch {
    // Private mode / quota: remembering is a convenience, not a requirement.
  }
}
