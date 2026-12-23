// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The five sliders are saved to retrieval-tuning.toml, which no search and no
// hook reads. Until one does, the page must say so for all five and must not
// say anywhere that they change something. When a reader exists, change the
// text and this test together.

// @vitest-environment jsdom

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { mount, unmount, tick } from 'svelte';

const SAVED = {
  code_graph_score_floor: 0.35, kg_tier_min: 0.42, kg_tier_single_chunk: 0.55, kg_tier_three_chunks: 0.65,
  kg_tier_full: 0.75,
};
vi.mock('$lib/tauri', async (original) => ({
  ...(await original<typeof import('$lib/tauri')>()),
  invoke: async () => ({ ...SAVED }),
}));

import RetrievalTuningPanel from './RetrievalTuningPanel.svelte';

let app: ReturnType<typeof mount> | null = null;
async function open() {
  app = mount(RetrievalTuningPanel, { target: document.body });
  for (let i = 0; i < 4; i++) {
    await tick();
    await new Promise((r) => setTimeout(r, 0));
  }
}
afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  vi.restoreAllMocks();
});
const flat = (s: string) => s.replace(/\s+/g, ' ');

describe('sliders nothing reads yet', () => {
  it('the panel says so at the top and on each of the five', async () => {
    await open();
    expect(flat(document.querySelector('header')!.textContent!)).toContain('have no effect today');
    const rows = [...document.querySelectorAll('.rt-row')];
    expect(rows).toHaveLength(5);
    for (const row of rows) {
      expect(row.querySelector('.rt-row-desc')!.textContent).toContain('No effect today');
      expect(row.getAttribute('title')).toContain('No effect today');
    }
    expect(flat(document.body.textContent!)).not.toMatch(/hooks and headless MCPs see/);
  });

  it('Reset all does not promise that anything will pick the values up', async () => {
    await open();
    const ask = vi.fn(() => false);
    vi.stubGlobal('confirm', ask);
    [...document.querySelectorAll('button')].find((b) => b.textContent!.includes('Reset all'))!.click();
    vi.unstubAllGlobals();
    expect(ask).toHaveBeenCalledOnce();
    expect(String((ask.mock.calls as unknown[][])[0][0])).not.toMatch(/will see/);
  });

  it('nor does the text around the panel', () => {
    const page = flat(readFileSync(resolve('src/routes/preferences/+page.svelte'), 'utf8'));
    expect(page).not.toContain('tiers used by the pre-edit context hook');
    expect(page).not.toContain('see the same values shown here');
    const floors = flat(readFileSync(resolve('src/lib/preferences/CodeGraphFloors.svelte'), 'utf8'));
    expect(floors).toContain('None of the five sliders in the list above has an effect today');
  });
});
