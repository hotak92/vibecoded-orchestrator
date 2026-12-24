// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The Knowledge Graph page end to end over a fake backend: what it opens on,
// and what its "Access…" dialog reads and writes.

// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { KgCollectionAccess } from '$lib/types/project-state';

const calls: { cmd: string; args: Record<string, unknown> }[] = [];
let answers: Record<string, (args: Record<string, unknown>) => unknown> = {};
const viewed: string[] = [];
/** What the notes on screen offer: "Access…" on one note and on many. */
let viewer: {
  onShareNode: (n: Record<string, unknown>) => void;
  onBulkShareNodes: (ids: string[]) => void;
};

vi.mock('$lib/tauri', () => {
  const invoke = async (cmd: string, args: Record<string, unknown> = {}) => {
    calls.push({ cmd, args });
    return answers[cmd]?.(args) ?? null;
  };
  return {
    tauriAvailable: () => true,
    isTauriRuntime: () => true,
    invoke,
    safeInvoke: invoke,
    listen: async () => () => {},
  };
});
// The viewer draws with WebGL: here only what it was asked to open matters.
vi.mock('$lib/kg/CollectionViewer.svelte', () => ({
  default: (_anchor: unknown, props: { projectId: string; collection: string } & typeof viewer) => {
    viewed.push(`${props.projectId}:${props.collection}`);
    viewer = props;
  },
}));

const { projects } = await import('$lib/stores/projects');
const { default: KgPage } = await import('../../routes/kg/+page.svelte');

const col = (name: string, over: Partial<KgCollectionAccess>): KgCollectionAccess => ({
  name,
  access: 'none',
  is_shared: false,
  node_count: 5,
  counted_at: null,
  owner_project_id: null,
  kind: 'other',
  ...over,
});

/** What the backend returns: shared first, then by name. */
function collectionsFor(projectId: unknown): KgCollectionAccess[] {
  const access = (owner: string) => (owner === projectId ? 'write' : 'none');
  return [
    col('Shared_KnowledgeGraph', { access: projectId ? 'write' : 'none', is_shared: true, kind: 'shared', node_count: 57 }),
    col('Leftover_KnowledgeGraph', {}),
    col('My_shop_Development', { access: access('p1'), owner_project_id: 'p1', kind: 'docs' }),
    col('My_shop_KnowledgeGraph', { access: access('p1'), owner_project_id: 'p1', kind: 'knowledge', node_count: 128 }),
  ];
}

let app: ReturnType<typeof mount> | null = null;

async function settle() {
  for (let i = 0; i < 5; i++) {
    await new Promise((r) => setTimeout(r));
    flushSync();
  }
}

async function open(selected: string | null) {
  await projects.load();
  projects.select(selected);
  app = mount(KgPage, { target: document.body });
  await settle();
}

const text = () => document.body.textContent?.replace(/\s+/g, ' ') ?? '';
const button = (label: string) =>
  [...document.querySelectorAll('button')].find((b) => b.textContent?.trim() === label)!;

beforeEach(() => {
  calls.length = 0;
  viewed.length = 0;
  localStorage.clear();
  HTMLDialogElement.prototype.showModal ??= function (this: HTMLDialogElement) { this.open = true; };
  HTMLDialogElement.prototype.close ??= function (this: HTMLDialogElement) { this.open = false; };
  answers = {
    list_projects_v2: () => [
      { id: 'p1', name: 'my-shop' },
      { id: 'p3', name: 'notes-api' },
    ],
    kg_list_collections: ({ projectId }) => collectionsFor(projectId),
  };
});
afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

describe('Knowledge Graph page', () => {
  it("opens on the selected project's notes, not on its docs", async () => {
    await open('p1');
    expect(viewed).toEqual(['p1:My_shop_KnowledgeGraph']);
  });
});

describe('Access… on a collection', () => {
  const NOTES = 'Travel_app_KnowledgeGraph';
  const box = (id: string) => document.querySelector<HTMLInputElement>(`dialog [data-project="${id}"]`)!;
  const saved = () => calls.filter((c) => c.cmd === 'kg_set_collection_access_mode').map((c) => c.args.req);
  const stored = (grants: Record<string, string>, over: Partial<KgCollectionAccess> = {}) => {
    answers.kg_list_collections = ({ projectId }) => [
      {
        ...col(NOTES, { owner_project_id: 'p2', kind: 'knowledge', ...over }),
        access: grants[projectId as string] ?? 'none',
        grants: Object.entries(grants).map(([project_id, level]) => ({ project_id, level })),
      } as KgCollectionAccess,
    ];
  };

  beforeEach(() => {
    answers.list_projects_v2 = () => [
      { id: 'p1', name: 'my-shop' },
      { id: 'p2', name: 'travel-app' },
      { id: 'p3', name: 'notes-api' },
      { id: 'p4', name: 'blog-site' },
    ];
  });

  async function openDialog() {
    await open('p1');
    const select = document.querySelector<HTMLSelectElement>('.cl-pick select')!;
    select.value = NOTES;
    select.dispatchEvent(new Event('change', { bubbles: true }));
    await settle();
    button('Access…').click();
    await settle();
  }

  // Regression: the dialog opened empty, and Save revoked every grant it
  // had not shown.
  it('shows the stored grants and writes only what was changed', async () => {
    stored({ p1: 'read', p2: 'write', p3: 'read' });
    await openDialog();
    expect([box('p1').checked, box('p2').checked, box('p3').checked, box('p4').checked]).toEqual([true, true, true, false]);
    expect(box('p2').disabled).toBe(true);
    box('p4').click();
    box('p3').click();
    await settle();
    button('Save').click();
    await settle();
    expect(saved()).toEqual([
      {
        owner_project_id: 'p1',
        collection: NOTES,
        mode: 'changes',
        changes: [
          { project_id: 'p4', level: 'read' },
          { project_id: 'p3', level: 'none' },
        ],
      },
    ]);
    expect(document.querySelector('dialog')).toBeNull();
  });

  it('Save without a change writes nothing', async () => {
    stored({ p1: 'read', p2: 'write' });
    await openDialog();
    button('Save').click();
    await settle();
    expect(saved()).toEqual([]);
    expect(document.querySelector('dialog')).toBeNull();
  });

  it('cannot save when the stored grants could not be read', async () => {
    stored({ p1: 'read', p2: 'write' });
    const list = answers.kg_list_collections;
    answers.kg_list_collections = (a) => {
      if (a.projectId === null) throw new Error('weaviate is down');
      return list(a);
    };
    await openDialog();
    expect(document.querySelector('dialog [role="alert"]')?.textContent).toContain('weaviate is down');
    expect(button('Save').disabled).toBe(true);
  });

  it('stays open with the reason when the change was not written', async () => {
    stored({ p1: 'read', p2: 'write' });
    answers.kg_set_collection_access_mode = () => {
      throw new Error('database is locked');
    };
    await openDialog();
    box('p4').click();
    await settle();
    button('Save').click();
    await settle();
    expect(document.querySelector('dialog [role="alert"]')?.textContent).toContain('database is locked');
    expect(box('p4').checked).toBe(true);
    button('Save').click();
    await settle();
    expect(saved()).toHaveLength(2);
  });
});

describe('Access… on notes', () => {
  const NOTES = 'My_shop_KnowledgeGraph';
  const note = (id: string) => ({ id, title: `Note ${id}`, collection: NOTES, cross_project_access: [] });
  const radio = (mode: string) => document.querySelector<HTMLInputElement>(`dialog input[value="${mode}"]`)!;
  const box = (id: string) => document.querySelector<HTMLInputElement>(`dialog [data-project="${id}"]`)!;
  const save = async () => {
    button('Save').click();
    await settle();
  };
  const saved = () => calls.filter((c) => c.cmd.startsWith('kg_set_node_access')).map((c) => c.args.req);

  async function openNote(rule: string[] | null) {
    answers.kg_get_node = () => ({ ...note('n1'), cross_project_access: rule });
    await open('p1');
    viewer.onShareNode(note('n1'));
    await settle();
  }

  it('starts from the rule stored for the note and keeps it', async () => {
    await openNote(['p3', 'p-removed']);
    expect(radio('projects').checked).toBe(true);
    expect(box('p3').checked).toBe(true);
    box('p1').click();
    await settle();
    await save();
    expect(saved()).toEqual([
      {
        project_id: 'p1',
        collection: NOTES,
        node_id: 'n1',
        mode: 'projects',
        project_ids: ['p3', 'p-removed', 'p1'],
      },
    ]);
  });

  it('a note shared with every project stays shared when nothing is changed', async () => {
    await openNote(['*']);
    expect(radio('shared').checked).toBe(true);
    await save();
    expect(saved()).toEqual([]);
  });

  it('a note without a rule has nothing preselected and nothing to save', async () => {
    await openNote(null);
    expect(document.querySelector('dialog input:checked')).toBeNull();
    expect(button('Save').disabled).toBe(true);
  });

  it('many notes need an explicit choice', async () => {
    answers.kg_set_node_access_bulk = () => ({ succeeded: 2, failed: 0, failures: [] });
    await open('p1');
    viewer.onBulkShareNodes(['n1', 'n2']);
    await settle();
    expect(document.querySelector('dialog input:checked')).toBeNull();
    expect(button('Save').disabled).toBe(true);
    radio('projects').click();
    await settle();
    expect(button('Save').disabled).toBe(true);
    radio('private').click();
    await settle();
    await save();
    expect(saved()).toEqual([
      { project_id: 'p1', collection: NOTES, node_ids: ['n1', 'n2'], mode: 'private', project_ids: [] },
    ]);
  });

  // Regression: after an await the save read the page again, and the dialog
  // could be closed and opened on something else in the meantime.
  it('a save in progress cannot be closed and lands on the note it was made for', async () => {
    await openNote(null);
    let proceed = () => {};
    answers.kg_ensure_node_access_schema = () => new Promise<void>((done) => (proceed = done));
    radio('shared').click();
    await settle();
    await save();
    const dialog = document.querySelector('dialog')!;
    expect(dialog.dispatchEvent(new Event('cancel', { cancelable: true }))).toBe(false);
    dialog.dispatchEvent(new MouseEvent('click'));
    dialog.querySelector<HTMLButtonElement>('[aria-label="Close"]')!.click();
    await settle();
    expect(document.querySelector('dialog')).not.toBeNull();

    viewer.onShareNode(note('n2'));
    projects.select('p3');
    await settle();
    proceed();
    await settle();
    expect(saved()).toEqual([
      { project_id: 'p1', collection: NOTES, node_id: 'n1', mode: 'shared', project_ids: [] },
    ]);
  });
});
