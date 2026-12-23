// SPDX-License-Identifier: AGPL-3.0-or-later
//
// What the Codegraph tab says about the project's `.vcoignore`. The rules and
// the counts come from `vco_lib.codegraph_ignore_file` through the
// `codegraph_ignore_file_status` command; this only words them.

export interface IgnoreFileStatus {
  present: boolean;
  path: string;
  rules: number;
  problem: string;
  excluded_files: number;
  brought_back_files: number;
  complete: boolean;
}

export interface InvokeDeps {
  invoke: <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>;
}

export function loadIgnoreFileStatus(projectId: string, deps: InvokeDeps): Promise<IgnoreFileStatus> {
  return deps.invoke<IgnoreFileStatus>('codegraph_ignore_file_status', { projectId });
}

function files(n: number, atLeast: boolean): string {
  return `${atLeast ? 'at least ' : ''}${n} source file${n === 1 ? '' : 's'}`;
}

export function ignoreFileText(s: IgnoreFileStatus): string {
  if (!s.present) {
    return 'Dependency, build and third-party folders are left out by default. To leave out more, or bring one back, add a .vcoignore file (.gitignore syntax) to the project folder.';
  }
  if (s.problem) {
    return `.vcoignore is not used: ${s.problem}. The code graph keeps the rules it was last built with.`;
  }
  if (s.rules === 0) return '.vcoignore has no rules: only the default exclusions apply.';
  const back = s.brought_back_files > 0
    ? ` and brings back ${files(s.brought_back_files, !s.complete)}`
    : '';
  return `.vcoignore is in force: it leaves out ${files(s.excluded_files, !s.complete)}${back}. A change to it is applied by the next code graph update.`;
}
