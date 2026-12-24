// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The module settings editor, mounted: a module the launcher did not install
// but found registered with Claude Code shows its settings, with the value in
// effect, and saves them for the projects its server is on in only.

// @vitest-environment jsdom

import { afterEach, expect, it, vi } from 'vitest';
import { mount, unmount } from 'svelte';
import { readable, writable } from 'svelte/store';

const { invoke } = vi.hoisted(() => ({ invoke: vi.fn() }));
vi.mock('$lib/tauri', () => ({ invoke, tauriAvailable: () => true, isTauriRuntime: () => true }));
vi.mock('$lib/stores/projects', () => {
  const projects = [{ id: 'p-on', name: 'On' }, { id: 'p-off', name: 'Off' }];
  return {
    projects: { ...writable({ projects }), load: async () => {} },
    selectedProject: readable(projects[0]),
  };
});

const { default: Panel } = await import('./CoreModuleSettingsPanel.svelte');
let app: ReturnType<typeof mount> | null = null;
afterEach(() => { if (app) unmount(app); app = null; document.body.innerHTML = ''; });

it('shows and saves the settings of a present module, only where it is on', async () => {
  invoke.mockImplementation(async (cmd: string) => {
    if (cmd === 'list_module_settings') {
      return [{
        module_id: 'vct-team', name: 'Team notes', origin: 'registered', projects: ['p-on'], http_apis: [],
        settings: [{
          key: 'NOTICES', prompt: 'Receive team notifications', type: 'boolean', default: true,
          scope: 'per-project', binding: { kind: 'stored', reader: 'the hub' },
        }],
      }];
    }
    if (cmd === 'module_setting_live_values') return [];
    return null; // get_module_setting: nothing stored; set_module_setting: ok
  });
  app = mount(Panel, { target: document.body });
  const box = () => document.querySelector<HTMLInputElement>('input[type="checkbox"]');
  // Nothing stored: the declared default (on) is what is in effect.
  await vi.waitFor(() => expect(box()?.checked).toBe(true));
  expect(document.body.textContent).toContain('Receive team notifications');
  expect(document.body.textContent).toContain('Present module');

  box()!.click();
  await vi.waitFor(() =>
    expect(invoke).toHaveBeenCalledWith('set_module_setting', {
      moduleId: 'vct-team', controlId: 'NOTICES', projectId: 'p-on', value: false,
    }),
  );

  const picker = document.querySelector<HTMLSelectElement>('#cms-project')!;
  picker.value = 'p-off';
  picker.dispatchEvent(new Event('change', { bubbles: true }));
  await vi.waitFor(() => expect(document.body.textContent).toContain('not installed or enabled in Off'));
  expect(box()).toBeNull();
});
