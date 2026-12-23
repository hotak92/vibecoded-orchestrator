// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The Knowledge Graph page end to end over a fake backend: what it opens on,
// what it says when there is nothing, and the "All projects" switch.

// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { KgCollectionAccess } from '$lib/types/project-state';

const calls: { cmd: string; args: Record<string, unknown> }[] = [];
let answers: Record<string, (args: Record<string, unknown>) => unknown> = {};
let onSync: (e: { payload: unknown }) => void = () => {};
const viewed: string[] = [];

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
    listen: async (event: string, h: typeof onSync) => {
      if (event === 'kg-sync-progress') onSync = h;
      return () => {};
    },
  };
});
// The viewer draws with WebGL: here only what it was asked to open matters.
vi.mock('$lib/kg/CollectionViewer.svelte', () => ({
  default: (_anchor: unknown, props: { projectId: string; collection: string }) => {
    viewed.push(`${props.projectId}:${props.collection}`);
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
    expect(text()).toContain('Knowledge Graph of my-shop');
    expect(viewed).toEqual(['p1:My_shop_KnowledgeGraph']);
  });

  it('a project without notes gets the empty state and Re-sync KG, never the shared notes', async () => {
    await open('p3');
    expect(viewed).toEqual([]);
    const empty = document.querySelector('[data-testid="kg-empty"]')!;
    expect(empty.textContent).toContain('No notes stored for notes-api yet');
    empty.querySelector('button')!.click();
    await settle();
    expect(calls).toContainEqual({ cmd: 'retry_kg_sync', args: { projectId: 'p3' } });

    // The sync ends: the notes it stored are shown without a reload.
    answers.kg_list_collections = ({ projectId }) => [
      ...collectionsFor(projectId),
      col('Notes_api_KnowledgeGraph', { access: 'write', owner_project_id: 'p3', kind: 'knowledge' }),
    ];
    onSync({ payload: { project_id: 'p3', status: 'success' } });
    await settle();
    expect(viewed).toEqual(['p3:Notes_api_KnowledgeGraph']);
  });

  it('says that reading failed instead of claiming there are no notes', async () => {
    answers.kg_list_collections = () => {
      throw new Error('weaviate is down');
    };
    await open('p1');
    expect(document.querySelector('[role="alert"]')?.textContent).toContain('weaviate is down');
    expect(document.querySelector('[data-testid="kg-empty"]')).toBeNull();
  });

  it('All projects lists every project; Open selects it and shows its notes', async () => {
    await open('p3');
    document.querySelector<HTMLButtonElement>('[data-scope="all"]')!.click();
    await settle();
    expect(text()).toContain('Knowledge Graph of all projects');
    expect(document.querySelectorAll('[data-project]')).toHaveLength(2);
    expect(document.querySelector('[data-project="p3"]')?.textContent).toContain('Not synced yet');
    expect(document.querySelector('[data-unclaimed="Leftover_KnowledgeGraph"]')).not.toBeNull();

    button('Open my-shop').click();
    await settle();
    expect(text()).toContain('Knowledge Graph of my-shop');
    expect(viewed).toEqual(['p1:My_shop_KnowledgeGraph']);
  });

  it('Open on the selected project and on the shared notes goes back to This project', async () => {
    await open('p1');
    const all = () => document.querySelector<HTMLButtonElement>('[data-scope="all"]')!;
    all().click();
    await settle();
    document.querySelector<HTMLButtonElement>('[data-shared] button')!.click();
    await settle();
    expect(viewed.at(-1)).toBe('p1:Shared_KnowledgeGraph');
    all().click();
    await settle();
    button('Open my-shop').click();
    await settle();
    expect(viewed.at(-1)).toBe('p1:My_shop_KnowledgeGraph');
  });

  it('without a selected project shows only All projects, asking with no project id', async () => {
    await open(null);
    expect(text()).toContain('Knowledge Graph of all projects');
    expect(calls).toContainEqual({ cmd: 'kg_list_collections', args: { projectId: null } });
    expect(document.querySelector('[data-shared]')?.textContent).toContain('Select a project to open them');
    expect(viewed).toEqual([]);
  });

  it('Access on shared or granted notes keeps their real owner', async () => {
    answers.kg_list_collections = () => [
      col('Travel_app_KnowledgeGraph', { access: 'read', owner_project_id: 'p2', kind: 'knowledge' }),
    ];
    HTMLDialogElement.prototype.showModal ??= function (this: HTMLDialogElement) { this.open = true; };
    HTMLDialogElement.prototype.close ??= function (this: HTMLDialogElement) { this.open = false; };
    await open('p1');
    const select = document.querySelector<HTMLSelectElement>('.cl-pick select')!;
    select.value = 'Travel_app_KnowledgeGraph';
    select.dispatchEvent(new Event('change', { bubbles: true }));
    await settle();
    button('Access…').click();
    await settle();
    button('Save').click();
    await settle();
    const saved = calls.find((c) => c.cmd === 'kg_set_collection_access_mode');
    expect(saved?.args.req).toMatchObject({ owner_project_id: 'p2', collection: 'Travel_app_KnowledgeGraph' });
  });
});
