// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// The stale-MCP rewrite, driven through the section that owns the modal: the
// report must still be on screen after the rewrite, because a field that keeps
// naming the old install is listed nowhere else in the launcher.

// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const { invoke } = vi.hoisted(() => ({ invoke: vi.fn() }));
vi.mock('$lib/tauri', () => ({
  invoke,
  safeInvoke: vi.fn(async () => null),
  tauriAvailable: () => false,
  listen: vi.fn(async () => () => {}),
}));

import McpMaintenanceSection from './McpMaintenanceSection.svelte';

let app: Record<string, unknown> | null = null;
afterEach(async () => {
  if (app) await unmount(app);
  app = null;
  document.body.innerHTML = '';
});

function button(label: string): HTMLButtonElement {
  const found = [...document.querySelectorAll('button')].find((b) =>
    b.textContent?.trim().startsWith(label),
  );
  if (!found) throw new Error(`no button "${label}" in ${document.body.textContent}`);
  return found;
}

async function settle() {
  for (let i = 0; i < 5; i++) {
    await Promise.resolve();
    await tick();
  }
}

describe('stale MCP rewrite report', () => {
  it('stays on screen, names the kept field and closes on request', async () => {
    let rewritten = false;
    invoke.mockImplementation(async (command: string) => {
      if (command === 'stale_mcp_entries') {
        return rewritten
          ? []
          : [{ name: 'old-mcp', current_path: '/old/vco/x', suggested_path: '/new/vco/x' }];
      }
      if (command === 'rewrite_stale_mcp_entries') {
        rewritten = true;
        return {
          claude_json_path: '/home/u/.claude.json',
          rewritten: ['old-mcp'],
          skipped: [],
          errors: [],
          leftovers: [{ mcp: 'old-mcp', field: 'env.VCT_ORCHESTRATOR_ROOT' }],
        };
      }
      return null;
    });

    app = mount(McpMaintenanceSection, { target: document.body });
    await settle();
    button('Review').click();
    await settle();
    document
      .querySelector<HTMLInputElement>('.smm-item input[type="checkbox"]')!
      .click();
    await settle();
    button('Rewrite Selected').click();
    await settle();

    expect(document.body.textContent).toContain('Rewrite report');
    expect(document.body.textContent).toContain('env.VCT_ORCHESTRATOR_ROOT');

    button('Close').click();
    await settle();
    expect(document.body.textContent).not.toContain('Rewrite report');
  });
});
