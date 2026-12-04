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
//   - Several projects  → a click shows a picker, preselected with the
//                         selected project, else the last one opened, else
//                         the first; choosing one opens it.

/** localStorage key remembering the last project opened this way. */
export const LAST_LAUNCHED_KEY = 'vct.last_launched_project_id';

export type LaunchState = 'idle' | 'starting' | 'running' | 'error';

export function launchLabel(state: LaunchState): string {
  if (state === 'starting') return 'Starting…';
  if (state === 'error') return 'Retry';
  return 'Open project';
}

export function launchTitle(hasProjects: boolean): string {
  return hasProjects
    ? 'Open the selected project (VS Code if installed, else terminal CLI)'
    : 'Create a project first to launch the orchestrator';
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
  const defaultId =
    (currentId && projects.some((p) => p.id === currentId) ? currentId : null) ??
    projects.find((p) => p.id === lastLaunchedId)?.id ??
    projects[0].id;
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
