// SPDX-License-Identifier: AGPL-3.0-or-later
//
// BEHAVIOURAL test of "This project | All projects" on the Secrets page:
// mounts the REAL panel over the REAL stores and records what reaches the
// backend. The rule that matters: a value goes to the keys on screen, and a
// half-typed one never follows the user to another project.

// @vitest-environment jsdom

import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { mount, unmount, tick } from 'svelte';

const PROJECTS = ['my-shop', 'travel-app'].map((name, i) => ({
  id: `p${i + 1}`, name, folder_path: `/x/${name}`, host: 'base', slug: name,
  created_at: 0, updated_at: 0, module_count: 0,
}));

const backend = vi.hoisted(() => ({
  saved: [] as Record<string, unknown>[],
  listFails: false,
  /** Resolvers of held `list_user_secret_keys_v2` calls; null = answer now. */
  held: null as null | (() => void)[],
  /** Same, for `list_grants_for_project` and for pausing a grant. */
  grantsHeld: null as null | (() => void)[],
  grantsFailFor: '',
  pauseHeld: null as null | (() => void)[],
}));

/** my-shop shares a key with travel-app and may read one of notes-api's. */
function grantsOf(id: string) {
  const g = (owner: string, key: string, grantee: string) => ({
    id: key, owner_project_id: owner, module_id: 'user', key, grantee_project_id: grantee, note: null, created_at: 0,
  });
  return id === 'p1'
    ? { issued: [g('p1', 'SHOP_ISSUED', 'p2')], received: [g('p9', 'SHOP_RECEIVED', 'p1')] }
    : { issued: [], received: [] };
}

function keyRow(scope: string, project_id: string, key: string) {
  return {
    scope, project_id, module_id: 'user', key, is_set: true, is_active: true, has_saved_value: true,
    is_shadowed: false, winning_scope: scope, keychain: 'present', file_store: 'absent', values_diverge: null,
    file_store_path: null, shared_file_store: 'absent', shared_file_store_path: null, winning_store: 'keychain',
    has_launcher_row: true, shared_read_disabled: false, shared_file_fallback_disabled: false,
  };
}

async function answer(cmd: string, args: Record<string, unknown> = {}): Promise<unknown> {
  switch (cmd) {
    case 'list_projects_v2':
      return PROJECTS;
    case 'list_user_secret_keys_v2':
      if (backend.held) await new Promise<void>((done) => backend.held!.push(done));
      if (backend.listFails) throw new Error('db locked');
      return [
        // The same name in both projects: the edit form must not cross over.
        keyRow('per_project', String(args.projectId), 'STRIPE_KEY'),
        ...(args.projectId === 'p1' ? [keyRow('per_project', 'p1', 'ONLY_SHOP')] : []),
        keyRow('shared', '_user_shared_', 'SHARED_ONE'),
        keyRow('global', '_global_', 'GLOBAL_ONE'),
      ];
    case 'get_secret_status_v2':
      return args.key === 'license_key____orchestrator__'
        ? { ...keyRow('global', '_global_', 'x'), is_set: false, has_saved_value: false, keychain: 'absent' }
        : keyRow(String(args.scope), String(args.projectId), String(args.key));
    case 'set_secret_v2':
      backend.saved.push(args);
      return null;
    case 'list_grants_for_project':
      if (backend.grantsHeld) await new Promise<void>((done) => backend.grantsHeld!.push(done));
      if (backend.grantsFailFor === args.projectId) throw new Error('grants unreadable');
      return grantsOf(String(args.projectId));
    case 'pause_secret_for_project':
      if (backend.pauseHeld) await new Promise<void>((done) => backend.pauseHeld!.push(done));
      throw new Error('pause refused');
    default:
      return [];
  }
}

vi.mock('$lib/tauri', async (original) => ({
  ...(await original<typeof import('$lib/tauri')>()),
  tauriAvailable: () => true,
  invoke: answer,
  safeInvoke: answer,
}));
vi.mock('$lib/layout/SectionLayout.svelte', () => import('$lib/test-stubs/SectionLayoutOne.svelte'));
vi.mock('./SecretsImportPanel.svelte', () => import('$lib/test-stubs/Empty.svelte'));
vi.mock('./ModelGuidanceStatus.svelte', () => import('$lib/test-stubs/Empty.svelte'));

import SecretsPanel from './SecretsPanel.svelte';
import { get } from 'svelte/store';
import { projects } from '$lib/stores/projects';
import { secrets } from '$lib/stores/secrets';

let app: ReturnType<typeof mount> | null = null;

async function flush() {
  for (let i = 0; i < 12; i++) {
    await tick();
    await new Promise((r) => setTimeout(r, 0));
  }
}

async function open(projectId: string | null, props: { prefillKey?: string } = {}) {
  await projects.load();
  projects.select(projectId);
  app = mount(SecretsPanel, { target: document.body, props });
  await flush();
}

const text = () => document.body.textContent!.replace(/\s+/g, ' ');
const keys = () => [...document.querySelectorAll('.entry-key')].map((e) => e.textContent);
function button(label: string | RegExp, within: ParentNode = document): HTMLButtonElement {
  const b = [...within.querySelectorAll('button')].find((x) => {
    const t = x.textContent!.replace(/\s+/g, ' ').trim();
    return typeof label === 'string' ? t === label : label.test(t);
  });
  if (!b) throw new Error(`no button ${label}`);
  return b;
}
async function click(b: HTMLElement) {
  b.click();
  await flush();
}
async function type(selector: string, value: string) {
  const el = document.querySelector<HTMLInputElement>(selector)!;
  el.value = value;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  await flush();
}
const switchTo = (s: string) => click(document.querySelector<HTMLElement>(`[data-scope="${s}"]`)!);
const section = (id: string) => click(document.querySelector<HTMLElement>(`[data-section="${id}"]`)!);
const title = () => document.querySelector('h1')!.textContent;
async function select(id: string) {
  projects.select(id);
  await flush();
}
/** Answer every held call, the newest first, until none is left. */
async function releaseAll(held: (() => void)[]) {
  while (held.length) {
    held.pop()!();
    await flush();
  }
}
const KEY = 'input[placeholder^="KEY (e.g."]';
const VALUE = 'input[placeholder="value"]';

beforeEach(() => {
  // Wide layout: the form is a column, not the animated drawer (jsdom has no
  // Web Animations).
  window.innerWidth = 1400;
  backend.saved = [];
  backend.listFails = false;
  backend.held = null;
  backend.grantsHeld = null;
  backend.grantsFailFor = '';
  backend.pauseHeld = null;
});
afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

describe('what is on screen', () => {
  it('opens on the top bar project, says how many other keys it uses, and follows the top bar', async () => {
    await open('p1');
    expect(document.querySelector('h1')!.textContent).toBe('Secrets of my-shop');
    expect(keys()).toEqual(['ONLY_SHOP', 'STRIPE_KEY']);
    expect(text()).toContain('my-shop also uses 2 keys saved for all projects.');

    projects.select('p2');
    await flush();
    expect(document.querySelector('h1')!.textContent).toBe('Secrets of travel-app');
    expect(keys()).toEqual(['STRIPE_KEY']);
  });

  it('"See them" shows the Shared and Global keys, not those of a project', async () => {
    await open('p1');
    await click(button('See them'));
    expect(document.querySelector('h1')!.textContent).toBe('Secrets of all projects');
    expect(keys()).toEqual(['SHARED_ONE', 'GLOBAL_ONE', 'license_key____orchestrator__']);
  });

  it('without a project it lists the keys for all projects', async () => {
    await open(null);
    expect(document.querySelector('h1')!.textContent).toBe('Secrets of all projects');
    expect(keys()).toContain('SHARED_ONE');
    expect(keys()).not.toContain('STRIPE_KEY');
  });

  it('a failed read is said, never shown as "no keys"', async () => {
    backend.listFails = true;
    PROJECTS.push({ ...PROJECTS[0], id: 'p3', name: 'notes-api' });
    try {
      await open('p3');
      expect(text()).toContain('The saved keys could not be read');
      expect(text()).not.toContain('No keys only for notes-api');
    } finally {
      PROJECTS.pop();
    }
  });

  it('a slow answer for the project just left does not replace the current one', async () => {
    await open('p1');
    backend.held = [];
    projects.select('p2');
    await flush();
    projects.select('p1');
    await flush();
    expect(backend.held).toHaveLength(1);
    const release = backend.held;
    backend.held = null;
    release.forEach((done) => done());
    await flush();
    expect(keys()).toEqual(['ONLY_SHOP', 'STRIPE_KEY']);
    expect(text()).toContain('my-shop also uses 2 keys');
  });

  it('"All projects" does not come back after visiting another project', async () => {
    await open('p1');
    await switchTo('all');
    await select('p2');
    await select('p1');
    expect(title()).toBe('Secrets of my-shop');
  });

  it('the refresh after a save does not land on top of the next project', async () => {
    await open('p1');
    await click(button('+ Add secret for my-shop'));
    await type(KEY, 'NEW_KEY');
    await type(VALUE, 'typed');
    const held: (() => void)[] = (backend.held = []);
    await click(button('Add'));
    expect(held).toHaveLength(1);
    await select('p2');
    await releaseAll(held);
    expect(get(secrets).requesterProjectId).toBe('p2');
  });

  it('the error of a failed read goes away with the next good one', async () => {
    await open('p1');
    backend.listFails = true;
    await select('p2');
    expect(text()).toContain('db locked');
    backend.listFails = false;
    await select('p1');
    expect(text()).not.toContain('db locked');
  });
});

describe('importing', () => {
  it('says the keys go to every project, and does not name one', async () => {
    await open('p1');
    await section('import');
    expect(title()).toBe('Secrets');
    expect(document.querySelector('[data-scope]')).toBeNull();
    expect(text()).toContain('Imported keys are saved as Shared: every project can use them.');
    await section('keys');
    expect(title()).toBe('Secrets of my-shop');
  });
});

describe('where a new key goes', () => {
  async function add(value = 'typed') {
    await type(KEY, 'NEW_KEY');
    await type(VALUE, value);
    await click(button('Add'));
  }

  it('this project: only that project', async () => {
    await open('p2');
    await click(button('+ Add secret for travel-app'));
    await add();
    expect(backend.saved).toHaveLength(1);
    expect(backend.saved[0]).toMatchObject({ scope: 'per_project', projectId: 'p2', key: 'NEW_KEY', value: 'typed' });
  });

  it.each([
    ['shared', '_user_shared_'],
    ['global', '_global_'],
  ])('all projects, %s', async (scope, projectId) => {
    await open('p1');
    await switchTo('all');
    await click(button('+ Add secret for all projects'));
    await click(document.querySelector<HTMLElement>(`input[type="radio"][value="${scope}"]`)!);
    await add();
    expect(backend.saved).toHaveLength(1);
    expect(backend.saved[0]).toMatchObject({ scope, projectId });
  });

  it('changing project drops a half-typed add form, even one closed before', async () => {
    await open('p1');
    await click(button('+ Add secret for my-shop'));
    await type(KEY, 'NEW_KEY');
    await type(VALUE, 'half');
    projects.select('p2');
    await flush();
    expect(document.querySelector(VALUE)).toBeNull();
    expect(document.querySelector('[data-testid="secret-form-dropped"]')).not.toBeNull();
    await click(button('+ Add secret for travel-app'));
    expect(document.querySelector<HTMLInputElement>(VALUE)!.value).toBe('');
    expect(document.querySelector<HTMLInputElement>(KEY)!.value).toBe('');
    expect(backend.saved).toEqual([]);
  });

  it('submitting in the same instant the project changes saves nothing', async () => {
    await open('p1');
    await click(button('+ Add secret for my-shop'));
    await type(KEY, 'NEW_KEY');
    await type(VALUE, 'half');
    const submit = button('Add');
    projects.select('p2');
    submit.click(); // before the page had a chance to redraw
    await flush();
    expect(backend.saved).toEqual([]);
  });

  it('switching to All projects drops it too', async () => {
    await open('p1');
    await click(button('+ Add secret for my-shop'));
    await type(VALUE, 'half');
    await switchTo('all');
    await click(button('+ Add secret for all projects'));
    expect(document.querySelector<HTMLInputElement>(VALUE)!.value).toBe('');
  });

  it('an open edit does not move to the key of the same name in the other project', async () => {
    await open('p1');
    const row = [...document.querySelectorAll('.entry-row')].find((r) => r.textContent!.includes('STRIPE_KEY'))!;
    await click(button('Update', row));
    await type('#secret-edit-value', 'half');
    const save = button('Save');
    projects.select('p2');
    save.click();
    await flush();
    expect(document.querySelector('#secret-edit-value')).toBeNull();
    expect(backend.saved).toEqual([]);
  });

  it('closing the form forgets what was typed', async () => {
    await open('p1');
    await click(button('+ Add secret for my-shop'));
    await type(KEY, 'NEW_KEY');
    await type(VALUE, 'half');
    await click(document.querySelector<HTMLElement>('[aria-label="Close the form"]')!);
    await select('p2');
    // Nothing was open, so nothing was "closed".
    expect(document.querySelector('[data-testid="secret-form-dropped"]')).toBeNull();
    await select('p1');
    await click(button('+ Add secret for my-shop'));
    expect(document.querySelector<HTMLInputElement>(VALUE)!.value).toBe('');
    expect(document.querySelector<HTMLInputElement>(KEY)!.value).toBe('');
  });

  it('a form opened again while the first one is saving keeps its text', async () => {
    await open('p1');
    await click(button('+ Add secret for my-shop'));
    await type(KEY, 'FIRST_KEY');
    await type(VALUE, 'one');
    const held: (() => void)[] = (backend.held = []);
    await click(button('Add'));
    await click(document.querySelector<HTMLElement>('[aria-label="Close the form"]')!);
    await click(button('+ Add secret for my-shop'));
    await type(KEY, 'SECOND_KEY');
    await type(VALUE, 'two');
    await releaseAll(held);
    expect(document.querySelector<HTMLInputElement>(KEY)?.value).toBe('SECOND_KEY');
    expect(document.querySelector<HTMLInputElement>(VALUE)?.value).toBe('two');
  });

  it('"Add another key" opens the Shared form with the name filled in', async () => {
    await open('p1', { prefillKey: 'glm_api_key_3' });
    expect(document.querySelector('h1')!.textContent).toBe('Secrets of all projects');
    expect(document.querySelector<HTMLInputElement>(KEY)!.value).toBe('glm_api_key_3');
    await type(VALUE, 'typed');
    await click(button('Add'));
    expect(backend.saved[0]).toMatchObject({ scope: 'shared', key: 'glm_api_key_3' });
  });
});

describe('cross-project access', () => {
  it('belongs to one project: All projects offers to go back to it', async () => {
    await open('p1');
    await switchTo('all');
    await click(document.querySelector<HTMLElement>('[data-section="cross"]')!);
    await click(button('Show my-shop'));
    expect(text()).toContain('SHOP_ISSUED');
  });

  it("while the next project's grants load, those of the last one are gone", async () => {
    await open('p1');
    await section('cross');
    expect(text()).toContain('SHOP_ISSUED');
    expect(text()).toContain('SHOP_RECEIVED');
    const held: (() => void)[] = (backend.grantsHeld = []);
    await select('p2');
    expect(text()).not.toContain('SHOP_ISSUED');
    expect(text()).not.toContain('SHOP_RECEIVED');
    await releaseAll(held);
    expect(text()).toContain('No secrets granted to other projects yet.');
  });

  it('a failed read lists nothing, and does not claim there are none', async () => {
    await open('p1');
    await section('cross');
    backend.grantsFailFor = 'p2';
    await select('p2');
    expect(text()).toContain('grants unreadable');
    expect(text()).not.toContain('SHOP_ISSUED');
    expect(text()).not.toContain('SHOP_RECEIVED');
    expect(text()).not.toContain('No secrets granted to other projects yet.');
  });

  it('a pause that ends after a switch says nothing about the new project', async () => {
    await open('p1');
    await section('cross');
    const held: (() => void)[] = (backend.pauseHeld = []);
    await click(button('Pause'));
    expect(held).toHaveLength(1);
    await select('p2');
    await releaseAll(held);
    expect(text()).not.toContain('pause refused');
  });
});
