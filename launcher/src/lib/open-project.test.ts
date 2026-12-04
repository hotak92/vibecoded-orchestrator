// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import {
  LAST_LAUNCHED_KEY,
  launchLabel,
  launchTitle,
  planLaunch,
  readLastLaunched,
  rememberLastLaunched,
} from './open-project';

const P = [{ id: 'a' }, { id: 'b' }, { id: 'c' }];

function memoryStorage() {
  const m = new Map<string, string>();
  return {
    m,
    getItem: (k: string) => m.get(k) ?? null,
    setItem: (k: string, v: string) => void m.set(k, v),
  };
}

describe('planLaunch', () => {
  it('no projects: nothing to open', () => {
    expect(planLaunch([], 'a', 'b')).toEqual({ kind: 'none' });
  });

  it('one project: opens it directly, without a picker', () => {
    expect(planLaunch([{ id: 'only' }], null, null)).toEqual({ kind: 'direct', projectId: 'only' });
  });

  it('several projects: picker preselects the selected project first', () => {
    expect(planLaunch(P, 'b', 'c')).toEqual({ kind: 'pick', defaultId: 'b' });
  });

  it('then the last one opened, then the first', () => {
    expect(planLaunch(P, null, 'c')).toEqual({ kind: 'pick', defaultId: 'c' });
    expect(planLaunch(P, null, 'gone')).toEqual({ kind: 'pick', defaultId: 'a' });
    expect(planLaunch(P, 'deleted', '')).toEqual({ kind: 'pick', defaultId: 'a' });
  });
});

describe('labels', () => {
  it('names the state of the launch', () => {
    expect(launchLabel('idle')).toBe('Open project');
    expect(launchLabel('running')).toBe('Open project');
    expect(launchLabel('starting')).toBe('Starting…');
    expect(launchLabel('error')).toBe('Retry');
  });

  it('explains a disabled button', () => {
    expect(launchTitle(false)).toMatch(/Create a project first/);
    expect(launchTitle(true)).toMatch(/Open the selected project/);
  });
});

describe('last-launched memory', () => {
  it('round-trips through storage', () => {
    const s = memoryStorage();
    expect(readLastLaunched(s)).toBe('');
    rememberLastLaunched(s, 'b');
    expect(s.m.get(LAST_LAUNCHED_KEY)).toBe('b');
    expect(readLastLaunched(s)).toBe('b');
  });

  it('a missing or throwing storage is not an error', () => {
    const throwing = {
      getItem: () => {
        throw new Error('denied');
      },
      setItem: () => {
        throw new Error('denied');
      },
    };
    expect(readLastLaunched(throwing)).toBe('');
    expect(() => rememberLastLaunched(throwing, 'x')).not.toThrow();
    expect(readLastLaunched(null)).toBe('');
  });
});

describe('OpenProjectButton uses this helper and the real launch command', () => {
  const src = readFileSync(
    fileURLToPath(new URL('./components/OpenProjectButton.svelte', import.meta.url)),
    'utf8',
  );
  it('launches through launch_project_in_editor', () => {
    expect(src).toContain("'launch_project_in_editor'");
    expect(src).toContain('planLaunch(');
    expect(src).toContain('rememberLastLaunched(');
  });
});
