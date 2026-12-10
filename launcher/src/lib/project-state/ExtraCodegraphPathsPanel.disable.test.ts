// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// v0.2.111 M4 — BEHAVIOURAL: Disable deletes every code-graph entry of a
// code folder (re-enable = a full re-embed), so it asks first, like Remove.
// The real panel is mounted under jsdom; `$lib/tauri` is the only mock, so
// the assertions observe the very `invoke` calls the launcher would make.

// @vitest-environment jsdom

import { describe, it, expect, afterEach, vi } from 'vitest';
import { mount, unmount, tick } from 'svelte';

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));

vi.mock('$lib/tauri', () => ({
  invoke: invokeMock,
  safeInvoke: vi.fn(async () => null),
  listen: vi.fn(async () => () => {}),
  tauriAvailable: () => true,
  isTauriRuntime: () => true,
}));

import ExtraCodegraphPathsPanel from './ExtraCodegraphPathsPanel.svelte';
import { disableConfirm } from './code-folder-labels';

function row(enabled: boolean) {
  return {
    project_id: 'p1',
    path: '/srv/clone',
    label: null,
    added_at: 1,
    last_indexed_at: 2,
    last_indexed_commit: null,
    enabled,
    display_label: 'clone',
    head_commit: null,
    stale: false,
  };
}

let app: ReturnType<typeof mount> | null = null;

async function mountWith(enabled: boolean) {
  invokeMock.mockImplementation(async (cmd: string) => {
    if (cmd === 'list_project_codegraph_extra_paths') return [row(enabled)];
    return null;
  });
  const target = document.createElement('div');
  document.body.appendChild(target);
  app = mount(ExtraCodegraphPathsPanel, { target, props: { projectId: 'p1' } });
  for (let i = 0; i < 5; i++) await tick();
}

function toggle(): HTMLButtonElement {
  return document.querySelector(
    'button[aria-label$="indexing of /srv/clone"]',
  ) as HTMLButtonElement;
}

function mutations() {
  return invokeMock.mock.calls.filter((c) => c[0] !== 'list_project_codegraph_extra_paths');
}

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  invokeMock.mockReset();
  vi.restoreAllMocks();
});

describe('Disable code folder asks before deleting its code-graph entries', () => {
  it('the confirm states the deletion and the re-embed cost of re-enabling', () => {
    const text = disableConfirm('/srv/clone');
    expect(text).toMatch(/^Disable code folder '\/srv\/clone'\?/);
    expect(text).toContain("code-graph entries will be deleted");
    expect(text).toContain('Files on disk are untouched');
    expect(text).toContain('re-computes every embedding');
  });

  it('declining the confirm changes nothing (leave-alone)', async () => {
    await mountWith(true);
    const ask = vi.spyOn(window, 'confirm').mockReturnValue(false);
    toggle().click();
    for (let i = 0; i < 5; i++) await tick();
    expect(ask).toHaveBeenCalledWith(disableConfirm('/srv/clone'));
    expect(mutations()).toEqual([]);
  });

  it('accepting the confirm disables and re-indexes (act)', async () => {
    await mountWith(true);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    toggle().click();
    for (let i = 0; i < 10; i++) await tick();
    const names = mutations().map((c) => c[0]);
    expect(names[0]).toBe('set_project_codegraph_extra_path_enabled');
  });

  it('enabling never asks (it only adds)', async () => {
    await mountWith(false);
    const ask = vi.spyOn(window, 'confirm').mockReturnValue(false);
    toggle().click();
    for (let i = 0; i < 10; i++) await tick();
    expect(ask).not.toHaveBeenCalled();
    expect(mutations().map((c) => c[0])[0]).toBe('set_project_codegraph_extra_path_enabled');
  });
});
