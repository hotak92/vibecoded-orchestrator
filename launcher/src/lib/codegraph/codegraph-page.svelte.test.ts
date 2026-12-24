// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The Code Graph page mounted for real over a fake backend: the switch, the
// projects that were never built, a build started from a card, and "Assign
// access..." on a project whose name has a dash.

// @vitest-environment jsdom

import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { mount, unmount, flushSync, tick } from 'svelte';
import { EMPTY_SNAPSHOT } from '$lib/activity/activity';

type Args = Record<string, unknown> | undefined;

const h = vi.hoisted(() => ({
  handlers: {} as Record<string, (args: Args) => unknown>,
  calls: [] as Array<{ cmd: string; args: Args }>,
  listeners: new Map<string, Set<(e: { payload: unknown }) => void>>(),
}));

vi.mock('$lib/tauri', () => {
  const invoke = vi.fn(async (cmd: string, args: Args) => {
    h.calls.push({ cmd, args });
    return h.handlers[cmd]?.(args) ?? null;
  });
  return {
    invoke,
    safeInvoke: async (cmd: string, args: Args) => invoke(cmd, args).catch(() => null),
    tauriAvailable: () => false,
    isTauriRuntime: () => false,
    listen: async (event: string, handler: (e: { payload: unknown }) => void) => {
      const set = h.listeners.get(event) ?? new Set();
      h.listeners.set(event, set.add(handler));
      return () => set.delete(handler);
    },
  };
});

vi.mock('$lib/stores/projects', async () => {
  const { writable, derived } = await import('svelte/store');
  const list = [
    { id: 'p-shop', name: 'my-shop' },
    { id: 'p-travel', name: 'travel-app' },
    { id: 'p-notes', name: 'notes-api' },
  ];
  const store = writable<{ projects: typeof list; selectedId: string | null }>({ projects: list, selectedId: null });
  return {
    projects: {
      subscribe: store.subscribe,
      select: (id: string | null) => store.update((s) => ({ ...s, selectedId: id })),
    },
    selectedProject: derived(store, (s) => s.projects.find((p) => p.id === s.selectedId) ?? null),
  };
});

import { projects } from '$lib/stores/projects';
import Page from '../../routes/codegraph/+page.svelte';

const counts = {
  module_count: 37,
  class_count: 14,
  function_count: 260,
  api_count: null,
  interaction_count: 4,
  counted_at: null,
};

let app: ReturnType<typeof mount> | null = null;
let builds: Record<string, unknown>;

beforeEach(() => {
  builds = {};
  h.calls.length = 0;
  h.listeners.clear();
  h.handlers = {
    activity_snapshot: () => EMPTY_SNAPSHOT,
    codegraph_list_projects: () => [
      { ...counts, project_name: 'my-shop', prefix: 'My_shop', access: 'write', owner_project_id: 'p-shop' },
      // The name is the prefix: only the id tells whose it is.
      { ...counts, project_name: 'Notes_api', prefix: 'Notes_api', access: 'none', owner_project_id: 'p-notes' },
      { ...counts, project_name: 'Old_demo', prefix: 'Old_demo', access: 'none', owner_project_id: null },
    ],
    get_code_graph_build_status: (a) => builds[a!.projectId as string] ?? null,
    get_project_state_snapshot: () => ({ codegraph_binding: null }),
    codegraph_list_access: () => ({
      project_id: '',
      can_read_from: [],
      readable_by: [{ id: 'p-shop', name: 'my-shop' }],
    }),
  };
});

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

async function settle() {
  for (let i = 0; i < 20; i++) {
    await tick();
    await Promise.resolve();
  }
  flushSync();
}

async function open(selected: string | null) {
  projects.select(selected);
  app = mount(Page, { target: document.body });
  await settle();
}

const text = (el: Element | null | undefined) => el?.textContent?.replace(/\s+/g, ' ').trim() ?? '';
const title = () => text(document.querySelector('h1'));
const rows = () => [...document.querySelectorAll('[data-testid="cg-row"]')];
const row = (name: string) => rows().find((r) => text(r.querySelector('h2')) === name)!;
const button = (root: ParentNode, label: string) =>
  [...root.querySelectorAll('button')].find((b) => text(b).startsWith(label))!;
const calls = (cmd: string) => h.calls.filter((c) => c.cmd === cmd).map((c) => c.args);

async function click(el: HTMLElement) {
  el.click();
  await settle();
}

const showAll = () => click(document.querySelector<HTMLElement>('[data-scope="all"]')!);

describe('This project', () => {
  it('opens on the selected project with its counts and its readers', async () => {
    await open('p-notes');
    expect(title()).toBe('Code Graph of notes-api');
    const found = text(document.querySelector('[data-testid="cg-found"]'));
    expect(found).toContain('37 modules');
    expect(found).toContain('— APIs');
    expect(text(document.querySelector('[data-testid="cg-readers"]'))).toContain('my-shop');
  });

  it('says a project was never built and builds it', async () => {
    await open('p-travel');
    const empty = document.querySelector('[data-testid="cg-empty"]')!;
    expect(text(empty)).toContain('The code graph of travel-app is not built yet');
    builds['p-travel'] = { project_id: 'p-travel', status: 'pending', languages: [], files_analyzed: 0 };
    await click(button(empty, 'Re-build code graph'));
    expect(calls('rebuild_code_graph')).toEqual([{ projectId: 'p-travel' }]);
    const after = document.querySelector('[data-testid="cg-empty"]')!;
    expect(text(after)).toContain('waiting to be built');
    expect(button(after, 'Building…').disabled).toBe(true);
  });

  it('does not claim "not built" when the list could not be read', async () => {
    h.handlers.codegraph_list_projects = () => {
      throw new Error('weaviate is down');
    };
    await open('p-travel');
    expect(text(document.querySelector('[data-testid="cg-list-error"]'))).toContain('weaviate is down');
    expect(document.querySelector('[data-testid="cg-empty"]')).toBeNull();
    expect(document.body.textContent).not.toContain('Not built yet');
  });
});

describe('All projects', () => {
  it('is the only scope without a selected project, and asks for no project', async () => {
    await open(null);
    expect(title()).toBe('Code Graph of all projects');
    expect(calls('codegraph_list_projects')).toEqual([{ projectId: null, includeUntrackedProjects: false }]);
    expect(rows()).toHaveLength(4);
  });

  it('shows never-built projects and labels unclaimed code graphs', async () => {
    await open('p-shop');
    await showAll();
    expect(text(row('travel-app').querySelector('[data-testid="cg-state"]'))).toBe('Not built yet');
    expect(button(row('travel-app'), 'Re-build code graph')).toBeTruthy();
    expect(text(row('Old_demo').querySelector('[data-testid="cg-state"]'))).toBe('No project');
    expect(row('Old_demo').querySelector('button')).toBeNull();
  });

  it('"Open" shows that project, the selected one included', async () => {
    await open('p-shop');
    await showAll();
    await click(button(row('my-shop'), 'Open my-shop'));
    expect(title()).toBe('Code Graph of my-shop');
    await showAll();
    await click(button(row('notes-api'), 'Open notes-api'));
    expect(title()).toBe('Code Graph of notes-api');
  });

  it('coming back to a project opens on "This project", not on the old choice', async () => {
    await open('p-shop');
    await showAll();
    expect(title()).toBe('Code Graph of all projects');
    projects.select('p-notes');
    await settle();
    expect(title()).toBe('Code Graph of notes-api');
    projects.select('p-shop');
    await settle();
    expect(title()).toBe('Code Graph of my-shop');
  });

  // Regression: until the new answer came, the access labels were those of
  // the project selected before.
  it("never shows another project's list as this project's", async () => {
    await open('p-shop');
    await showAll();
    expect(rows()).toHaveLength(4);
    const list = h.handlers.codegraph_list_projects;
    let answer = () => {};
    h.handlers.codegraph_list_projects = (a) => new Promise((done) => (answer = () => done(list(a))));
    projects.select('p-notes');
    await settle();
    await showAll();
    expect(rows()).toHaveLength(0);
    expect(document.body.textContent).toContain('Loading…');
    answer();
    await settle();
    expect(rows()).toHaveLength(4);
  });

  it('follows a build started from a card to its end', async () => {
    await open('p-shop');
    await showAll();
    builds['p-travel'] = { project_id: 'p-travel', status: 'pending', languages: [], files_analyzed: 0 };
    await click(button(row('travel-app'), 'Re-build code graph'));
    const state = () => text(row('travel-app').querySelector('[data-testid="cg-state"]'));
    expect(state()).toBe('Queued');

    const emit = async (payload: Record<string, unknown>) => {
      for (const handler of h.listeners.get('code-graph-build-progress')!) handler({ payload });
      await settle();
    };
    await emit({ project_id: 'p-travel', status: 'running', languages: [] });
    expect(state()).toBe('Building');

    builds['p-travel'] = {
      project_id: 'p-travel',
      status: 'failed',
      languages: [],
      files_analyzed: 0,
      error_message: 'no embedding backend',
    };
    await emit({ project_id: 'p-travel', status: 'failed', languages: [] });
    expect(state()).toBe('Last build failed');
    expect(text(row('travel-app'))).toContain('no embedding backend');
    expect(button(row('travel-app'), 'Re-build code graph').disabled).toBe(false);
  });
});

describe('Assign access...', () => {
  const box = (id: string) => document.querySelector<HTMLInputElement>(`dialog [data-project="${id}"]`)!;
  const save = () => document.querySelector<HTMLButtonElement>('[data-testid="access-save"]')!;

  async function openDialog() {
    await open('p-shop');
    await showAll();
    await click(button(row('notes-api'), 'Assign access…'));
  }

  // Regression: the owner was looked up by name, and "Notes_api" is not
  // "notes-api"; and the stored grants were read from a field the backend
  // does not send, so Save revoked every one of them.
  it('works on a project with a dash in its name and keeps its grants', async () => {
    await openDialog();
    expect(calls('codegraph_list_access').at(-1)).toEqual({ projectId: 'p-notes' });
    expect(box('p-notes')).toBeNull();
    expect(box('p-shop').checked).toBe(true);
    expect(box('p-travel').checked).toBe(false);

    await click(box('p-travel'));
    await click(save());
    expect(calls('codegraph_grant_access')).toEqual([
      { req: { grantor_project_id: 'p-notes', grantee_project_id: 'p-travel', access_level: 'read' } },
    ]);
    expect(document.querySelector('dialog')).toBeNull();
  });

  it('cannot save when the current grants could not be read', async () => {
    h.handlers.codegraph_list_access = () => {
      throw new Error('locked');
    };
    await openDialog();
    expect(text(document.querySelector('dialog [role="alert"]'))).toContain('locked');
    expect(save().disabled).toBe(true);
  });

  it('stays open and names the project whose grant was not written', async () => {
    h.handlers.codegraph_grant_access = () => {
      throw new Error('busy');
    };
    await openDialog();
    await click(box('p-travel'));
    await click(save());
    expect(text(document.querySelector('dialog [role="alert"]'))).toContain('travel-app: busy');
    expect(box('p-travel').checked).toBe(true);
  });

  // Regression: closed during a save, it hid what could not be written.
  it('cannot be closed while saving, and then shows the failure', async () => {
    HTMLDialogElement.prototype.close ??= function (this: HTMLDialogElement) { this.open = false; };
    let fail = () => {};
    h.handlers.codegraph_grant_access = () =>
      new Promise((_, reject) => (fail = () => reject(new Error('busy'))));
    await openDialog();
    await click(box('p-travel'));
    await click(save());
    const dialog = document.querySelector('dialog')!;
    expect(dialog.dispatchEvent(new Event('cancel', { cancelable: true }))).toBe(false);
    await click(dialog.querySelector<HTMLElement>('[aria-label="Close"]')!);
    expect(document.querySelector('dialog')).not.toBeNull();
    fail();
    await settle();
    expect(text(document.querySelector('dialog [role="alert"]'))).toContain('travel-app: busy');
    expect(dialog.querySelector<HTMLButtonElement>('[aria-label="Close"]')!.disabled).toBe(false);
  });

  it('dismissed by the browser during a save, it closes and reports the failure', async () => {
    let fail = () => {};
    h.handlers.codegraph_grant_access = () =>
      new Promise((_, reject) => (fail = () => reject(new Error('busy'))));
    await openDialog();
    await click(box('p-travel'));
    await click(save());
    document.querySelector('dialog')!.dispatchEvent(new Event('close'));
    await settle();
    fail();
    await settle();
    expect(document.querySelector('dialog')).toBeNull();
    expect(document.body.textContent).toContain('travel-app: busy');
  });
});
