// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Drives the REAL audit page with the real projects store; only the Tauri
// boundary is a double. The page must follow the project in the top bar.

// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));

vi.mock('$lib/tauri', () => ({
  invoke: invokeMock,
  safeInvoke: invokeMock,
  listen: vi.fn(async () => () => {}),
  tauriAvailable: () => true,
  isTauriRuntime: () => true,
}));

// A limit small enough to reach without drawing thousands of rows.
vi.mock('$lib/audit-scope', async (original) => ({
  ...(await original<typeof import('$lib/audit-scope')>()),
  AUDIT_MAX_ROWS: 3,
}));

import AuditPage from './+page.svelte';
import { projects } from '$lib/stores/projects';

const PROJECTS = [
  { id: 'a', name: 'my-shop' },
  { id: 'b', name: 'travel-app' },
];

function row(id: number, operation: string, project_id: string | null) {
  return { id, operation, project_id, module_id: null, detail: '{}', actor: 'me', created_at: 1000 };
}

/** Every `projectId` the page asked for, in order. */
function asked(): unknown[] {
  return invokeMock.mock.calls
    .filter(([cmd]) => cmd === 'list_audit_events')
    .map(([, args]) => (args as { projectId?: string }).projectId);
}

async function settle() {
  for (let i = 0; i < 5; i++) await tick();
  flushSync();
}

let app: ReturnType<typeof mount> | null = null;
let answer: (projectId: string | undefined) => Promise<unknown[]>;

beforeEach(async () => {
  answer = async (id) => [row(1, `op_${id ?? 'all'}`, id ?? null)];
  invokeMock.mockImplementation(async (cmd: string, args?: { projectId?: string }) =>
    cmd === 'list_projects_v2' ? PROJECTS : answer(args?.projectId),
  );
  await projects.load();
});

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  projects.select(null);
  invokeMock.mockReset();
});

async function open(selected: string | null) {
  projects.select(selected);
  app = mount(AuditPage, { target: document.body });
  await settle();
}
const scopeButton = (s: string) =>
  document.querySelector<HTMLButtonElement>(`[data-scope="${s}"]`)!;
const title = () => document.querySelector('h1')!.textContent!.trim();

describe('Audit log scope', () => {
  it('opens on the selected project and follows the top bar', async () => {
    await open('a');
    expect(asked()).toEqual(['a']);
    expect(title()).toBe('Audit log of my-shop');

    projects.select('b');
    await settle();
    expect(asked()).toEqual(['a', 'b']);
    expect(title()).toBe('Audit log of travel-app');
    expect(document.body.textContent).toContain('op_b');
    expect(document.body.textContent).not.toContain('op_a');
  });

  it('shows every project on "All projects", and goes to a newly selected one', async () => {
    await open('a');
    expect(document.querySelector('.show-filter')).toBeNull();
    scopeButton('all').click();
    await settle();
    expect(asked()).toEqual(['a', undefined]);
    expect(title()).toBe('Audit log of all projects');
    expect(document.querySelector('.show-filter')).not.toBeNull();

    projects.select('b');
    await settle();
    expect(asked()).toEqual(['a', undefined, 'b']);

    // Back to the first project: its own changes, not "All projects" again.
    projects.select('a');
    await settle();
    expect(asked()).toEqual(['a', undefined, 'b', 'a']);
  });

  it('says a read failed instead of showing an empty log', async () => {
    answer = async () => {
      throw new Error('database is locked');
    };
    await open('a');
    expect(document.querySelector('[role="alert"]')!.textContent).toContain('database is locked');
    expect(document.body.textContent).not.toContain('No audit events match');
  });

  it('says so when older changes are left out', async () => {
    answer = async () => [1, 2, 3].map((i) => row(i, 'secret_set', 'a'));
    await open('a');
    expect(document.body.textContent).toContain('Only the newest 3 changes');
  });

  it('can still show only the shared entries', async () => {
    await open(null);
    expect(scopeButton('project').disabled).toBe(true);
    document.querySelector<HTMLButtonElement>('.show-filter button')!.click();
    await settle();
    const option = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((o) =>
      o.textContent?.includes('shared'),
    )!;
    (option.querySelector('button') ?? option).click();
    await settle();
    expect(asked()).toEqual([undefined, '_user_shared_']);
  });

  it('keeps the chosen kind of action when the project changes', async () => {
    answer = async (id) => [row(1, 'secret_set', id ?? null), row(2, 'module_install', id ?? null)];
    await open('a');
    const chips = () => [...document.querySelectorAll<HTMLButtonElement>('.chip')];
    chips()[1].click();
    await settle();
    projects.select('b');
    await settle();
    expect(chips()[1].getAttribute('aria-pressed')).toBe('true');
  });

  it('drops a late answer for the previous project', async () => {
    let releaseA!: (rows: unknown[]) => void;
    answer = (id) =>
      id === 'a' ? new Promise((r) => (releaseA = r)) : Promise.resolve([row(2, 'op_b', 'b')]);
    await open('a');
    projects.select('b');
    await settle();
    releaseA([row(1, 'op_a', 'a')]);
    await settle();
    expect(document.body.textContent).toContain('op_b');
    expect(document.body.textContent).not.toContain('op_a');
  });
});
