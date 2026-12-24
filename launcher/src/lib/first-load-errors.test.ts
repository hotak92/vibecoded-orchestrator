// SPDX-License-Identifier: AGPL-3.0-or-later
//
// A failed FIRST load must say why and offer a Retry. These surfaces used to
// stay on "Loading…", go blank, or claim the opposite of what is true ("No
// MCP servers configured.") after a toast that disappears.
//
// Every surface is mounted for real; only the Tauri bridge is faked, and it
// refuses every command.

// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount, type Component } from 'svelte';
import { readable } from 'svelte/store';

const { invoke } = vi.hoisted(() => ({ invoke: vi.fn() }));
vi.mock('$lib/tauri', () => ({
  invoke,
  safeInvoke: async (cmd: string, args?: unknown) => {
    try { return await invoke(cmd, args); } catch { return null; }
  },
  listen: async () => () => {},
  isTauriRuntime: () => true,
  tauriAvailable: () => true,
}));
vi.mock('@tauri-apps/api/event', () => ({ listen: async () => () => {} }));
// SectionLayout needs SvelteKit's `$app/state`; this stub renders the sections.
vi.mock('$lib/layout/SectionLayout.svelte', () => import('./test-stubs/ServicesNativeSectionLayout.svelte'));
vi.mock('$lib/layout/section-url', () => ({ mirrorSectionInUrl: vi.fn() }));
vi.mock('$app/stores', () => ({ page: readable({ url: new URL('http://localhost/'), params: {} }) }));
vi.mock('$app/navigation', () => ({
  goto: vi.fn(), replaceState: vi.fn(), pushState: vi.fn(), afterNavigate: vi.fn(), beforeNavigate: vi.fn(),
}));

const PROJECT = { id: 'p1', name: 'P1', folder_path: '/w/p1', host: 'base', slug: 'p1' };
vi.mock('$lib/stores/projects', async (original) => {
  const real = await original<Record<string, unknown>>();
  return { ...real, selectedProject: readable(PROJECT) };
});

type Loader = () => Promise<{ default: unknown }>;
const tab = { projectId: 'p1' };
const SURFACES: Array<[string, Loader, Record<string, unknown>]> = [
  ['Services page', () => import('../routes/services/+page.svelte'), {}],
  ['Projects page', () => import('../routes/projects/+page.svelte'), {}],
  ['Custom MCP servers page', () => import('../routes/mcp/+page.svelte'), {}],
  ['Audit page', () => import('../routes/audit/+page.svelte'), {}],
  ['Hub page', () => import('../routes/hub/+page.svelte'), {}],
  ['Telemetry page', () => import('../routes/telemetry/+page.svelte'), {}],
  ['Coordination page', () => import('../routes/coordination/+page.svelte'), {}],
  ['Storage settings', () => import('./components/StorageSettingsCard.svelte'), {}],
  ['Schema status', () => import('./components/ServicesSchemaSection.svelte'), {}],
  ['Untracked collections', () => import('./preferences/WeaviateUntracked.svelte'), {}],
  // The collections are loaded by the page; CollectionList is only its bar.
  ['Knowledge Graph page', () => import('../routes/kg/+page.svelte'), {}],
  ['Project: MCP', () => import('./project-state/McpTab.svelte'), tab],
  ['Project: Hooks', () => import('./project-state/HooksTab.svelte'), tab],
  ['Project: Skills', () => import('./project-state/SkillsTab.svelte'), tab],
  ['Project: Agents', () => import('./project-state/AgentsTab.svelte'), tab],
  ['Project: Packs', () => import('./project-state/PacksTab.svelte'), tab],
  ['Project: Permissions', () => import('./project-state/PermissionsTab.svelte'), tab],
  ['Project: Identity', () => import('./project-state/IdentityTab.svelte'), tab],
  ['Project: code folders', () => import('./project-state/ExtraCodegraphPathsPanel.svelte'), tab],
  ['Project: access', () => import('./project-state/CrossProjectAccessTab.svelte'), tab],
];

let app: ReturnType<typeof mount> | null = null;
afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

describe('a failed first load shows the error with Retry', () => {
  it.each(SURFACES)('%s', async (_name, load, props) => {
    HTMLDialogElement.prototype.showModal ??= function (this: HTMLDialogElement) { this.open = true; };
    HTMLDialogElement.prototype.close ??= function (this: HTMLDialogElement) { this.open = false; };
    invoke.mockReset().mockImplementation(async (cmd: string) => {
      throw new Error(`refused: ${cmd}`);
    });
    const { default: Surface } = await load();
    app = mount(Surface as Component, { target: document.body, props });
    // Settled = shown with its button enabled (a page may load more than once).
    const box = await vi.waitFor(() => {
      const el = document.querySelector<HTMLElement>('[data-testid="load-error"]');
      expect(el?.querySelector('button')?.disabled).toBe(false);
      return el!;
    });
    const text = box.textContent ?? '';
    expect(text).toMatch(/Could not load .*refused: [a-z_]+/s);
    expect(document.body.textContent).not.toMatch(/No (MCP servers|agents|skills|packs|permissions|audit events)/);

    const failed = /refused: ([a-z0-9_]+)/.exec(text)![1];
    const before = invoke.mock.calls.filter(([c]) => c === failed).length;
    await vi.waitFor(() => {
      const retry = document.querySelector<HTMLButtonElement>('[data-testid="load-error"] button');
      expect(retry).not.toBeNull();
      retry!.click();
    });
    await tick();
    await vi.waitFor(() =>
      expect(invoke.mock.calls.filter(([c]) => c === failed).length).toBeGreaterThan(before),
    );
  });
});
