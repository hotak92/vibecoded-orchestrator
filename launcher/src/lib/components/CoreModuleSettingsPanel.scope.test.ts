// SPDX-License-Identifier: AGPL-3.0-or-later
//
// BEHAVIOURAL test of which project "Module settings" edits: the top bar's,
// unless another one was picked in the panel, and only until the top bar
// changes. These controls save on change, so the wrong project is written.

// @vitest-environment jsdom

import { describe, it, expect, afterEach, vi } from 'vitest';
import { mount, unmount, tick } from 'svelte';

const PROJECTS = ['my-shop', 'travel-app', 'notes-api'].map((name, i) => ({
  id: `p${i + 1}`, name, folder_path: `/x/${name}`, host: 'base', slug: name,
  created_at: 0, updated_at: 0, module_count: 0,
}));

const MODULE = {
  module_id: 'demo', name: 'Demo', origin: 'bundled', http_apis: [], projects: null,
  settings: [
    {
      key: 'mode', type: 'string', scope: 'per-project', options: ['fast', 'safe'],
      binding: { kind: 'stored', reader: 'demo' },
    },
  ],
};

async function answer(cmd: string): Promise<unknown> {
  if (cmd === 'list_projects_v2') return PROJECTS;
  if (cmd === 'list_module_settings') return [MODULE];
  return cmd === 'module_setting_live_values' ? [] : null;
}
vi.mock('$lib/tauri', async (original) => ({
  ...(await original<typeof import('$lib/tauri')>()),
  tauriAvailable: () => true,
  invoke: answer,
  safeInvoke: answer,
}));

import CoreModuleSettingsPanel from './CoreModuleSettingsPanel.svelte';
import { projects } from '$lib/stores/projects';

let app: ReturnType<typeof mount> | null = null;
async function flush() {
  for (let i = 0; i < 8; i++) {
    await tick();
    await new Promise((r) => setTimeout(r, 0));
  }
}
async function select(id: string) {
  projects.select(id);
  await flush();
}
const picker = () => document.querySelector<HTMLSelectElement>('#cms-project')!;

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

describe('the project being edited', () => {
  it('a pick lasts until the top bar changes, and does not come back', async () => {
    await projects.load();
    projects.select('p1');
    app = mount(CoreModuleSettingsPanel, { target: document.body });
    await flush();
    expect(picker().value).toBe('p1');

    picker().value = 'p3';
    picker().dispatchEvent(new Event('change', { bubbles: true }));
    await flush();
    expect(picker().value).toBe('p3');

    await select('p2');
    expect(picker().value).toBe('p2');
    await select('p1');
    expect(picker().value).toBe('p1');
  });
});
