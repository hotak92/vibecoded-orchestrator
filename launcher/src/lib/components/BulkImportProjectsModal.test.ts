// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// BEHAVIOURAL test of "Add several projects": the real dialog, the real add
// queue and the real projects store, driven through DOM events. Only the
// Tauri host and the native folder picker are replaced, so a click on "Add"
// must reach `create_project_v2` the way "+ Add Project" does.

// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, unmount, tick } from 'svelte';

const { invokeMock, pickMock } = vi.hoisted(() => ({ invokeMock: vi.fn(), pickMock: vi.fn() }));

vi.mock('$lib/tauri', () => ({
  invoke: invokeMock,
  safeInvoke: vi.fn(async () => null),
  listen: vi.fn(async () => () => {}),
  tauriAvailable: () => true,
  isTauriRuntime: () => true,
}));
vi.mock('$lib/dialog', () => ({ pickDirectory: pickMock }));

import BulkImportProjectsModal from './BulkImportProjectsModal.svelte';

const project = (name: string, extra = {}) => ({
  folder_path: `C:\\code\\${name}`,
  name,
  signals: ['.git (git repository)'],
  existing_content: false,
  previously_set_up: false,
  linked_worktree: false,
  blocked: null,
  ...extra,
});
const scan = {
  root: 'C:\\code',
  root_is_project: false,
  projects: [
    project('alpha'),
    project('beta'),
    project('gamma'),
    project('locked', { blocked: 'Your account cannot write to this folder.' }),
  ],
  already_registered: 1,
  vco_clones: 0,
  unreadable: [],
  truncated: false,
};

/** Setup status served per project id; tests change it to end a setup. */
let setupStatus: Record<string, { status: string; error_message?: string }> = {};
let app: ReturnType<typeof mount> | null = null;

const creates = () =>
  invokeMock.mock.calls.filter((c) => c[0] === 'create_project_v2').map((c) => c[1].req);
const text = () => (document.body.textContent ?? '').replace(/\s+/g, ' ');
const boxes = () =>
  [...document.querySelectorAll<HTMLInputElement>('.bi-row input[type=checkbox]')];
function button(label: string): HTMLButtonElement {
  const b = [...document.querySelectorAll('button')].find((x) => x.textContent?.trim().startsWith(label));
  if (!b) throw new Error(`no button "${label}" in: ${text()}`);
  return b as HTMLButtonElement;
}
/** Let queued promises and one status poll run. */
async function settle() {
  await vi.advanceTimersByTimeAsync(1100);
  await tick();
}

beforeEach(async () => {
  vi.useFakeTimers();
  setupStatus = {};
  pickMock.mockResolvedValue('C:\\code');
  invokeMock.mockImplementation(async (cmd: string, args: Record<string, never>) => {
    if (cmd === 'scan_projects_under_root') return scan;
    if (cmd === 'create_project_v2') {
      const req = args.req as { name: string; folder_path: string };
      if (req.name === 'alpha' && setupStatus.alpha?.status === 'refuse') throw new Error('disk full');
      return { project: { id: req.name, ...req }, warnings: [], notices: [] };
    }
    if (cmd === 'get_project_setup_status') {
      const s = setupStatus[args.projectId as string] ?? { status: 'done' };
      return { phase: null, warnings: [], error_message: null, ...s };
    }
    return null;
  });
  const target = document.createElement('div');
  document.body.appendChild(target);
  app = mount(BulkImportProjectsModal, { target, props: { open: true } });
  await tick();
});

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  invokeMock.mockReset();
  vi.useRealTimers();
});

async function toReview() {
  button('Choose folder').click();
  await settle();
}

describe('BulkImportProjectsModal', () => {
  it('ticks only what VCO can add; the blocked folder is disabled with its reason', async () => {
    await toReview();
    expect(invokeMock).toHaveBeenCalledWith('scan_projects_under_root', { root: 'C:\\code' });
    expect(boxes().map((b) => [b.checked, b.disabled])).toEqual([
      [true, false],
      [true, false],
      [true, false],
      [false, true],
    ]);
    expect(text()).toContain('Cannot be added: Your account cannot write');
    expect(text()).toContain('1 folder already in VCO');
    button('Select none').click();
    await tick();
    expect(button('Add 0').disabled).toBe(true);
    button('Select all').click();
    await tick();
    expect(button('Add 3').disabled).toBe(false);
  });

  it('adds the ticked folders one by one, with the safe-add choice', async () => {
    setupStatus = { alpha: { status: 'running' } };
    await toReview();
    boxes()[1].click();
    [...document.querySelectorAll<HTMLInputElement>('.safe-add-row input')][0].click();
    await tick();
    button('Add 2').click();
    await settle();
    await settle();
    expect(creates().map((r) => r.name)).toEqual(['alpha']);
    setupStatus.alpha.status = 'done';
    await settle();
    expect(creates()).toEqual([
      { name: 'alpha', folder_path: 'C:\\code\\alpha', host: 'base', safe_add: true },
      { name: 'gamma', folder_path: 'C:\\code\\gamma', host: 'base', safe_add: true },
    ]);
    expect(text()).toContain('2 projects added.');
  });

  it('shows a failure with its reason and goes on', async () => {
    setupStatus = {
      alpha: { status: 'refuse' },
      beta: { status: 'failed', error_message: 'bundle exit 2' },
    };
    await toReview();
    button('Add 3').click();
    await settle();
    expect(creates().map((r) => r.name)).toEqual(['alpha', 'beta', 'gamma']);
    expect(text()).toContain('disk full');
    expect(text()).toContain('bundle exit 2');
    expect(text()).toContain('1 project added, 2 failed.');
    // Only the project that was registered offers a retry of its setup.
    expect(text().match(/Retry setup/g)).toHaveLength(1);
    setupStatus.beta.status = 'done';
    button('Retry setup').click();
    await settle();
    expect(invokeMock).toHaveBeenCalledWith('retry_project_setup', { projectId: 'beta' });
    expect(text()).toContain('2 projects added, 1 failed.');
  });

  it('"Stop after this project" finishes the current one and starts no other', async () => {
    setupStatus = { alpha: { status: 'running' } };
    await toReview();
    button('Add 3').click();
    await settle();
    button('Stop after').click();
    await settle();
    expect(text()).toContain('Stopping after the current project');
    setupStatus.alpha.status = 'done';
    await settle();
    expect(creates().map((r) => r.name)).toEqual(['alpha']);
    expect(text()).toContain('1 project added, 2 not started.');
  });

  it('leaving the page during a run stops it the same way', async () => {
    setupStatus = { alpha: { status: 'running' } };
    await toReview();
    button('Add 3').click();
    await settle();
    unmount(app!);
    app = null;
    setupStatus.alpha.status = 'done';
    await settle();
    await settle();
    expect(creates().map((r) => r.name)).toEqual(['alpha']);
  });

  it('closing the window during a run stops it the same way', async () => {
    setupStatus = { alpha: { status: 'running' } };
    await toReview();
    button('Add 3').click();
    await settle();
    // What the browser fires on Esc and on a programmatic close.
    document.querySelector('dialog')!.dispatchEvent(new Event('close'));
    await tick();
    setupStatus.alpha.status = 'done';
    await settle();
    await settle();
    expect(creates().map((r) => r.name)).toEqual(['alpha']);
  });

  it('a search that fails says why', async () => {
    invokeMock.mockRejectedValueOnce('Cannot read C:\\code: denied');
    await toReview();
    expect(text()).toContain('The search failed. Cannot read C:\\code: denied');
  });
});
