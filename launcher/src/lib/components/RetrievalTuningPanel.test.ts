// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.114: the four KG tiers saved here reach search (the save re-projects
// KG_TIER_* / KG_TIER_*_ARCTIC into every project's env). The panel edits the
// set of the ACTIVE embedding profile and says which one; the retired
// "Codegraph score floor" slider (superseded by the post-rerank floor of
// "Code graph search floors") is gone, and no text may still say the values
// have no effect.

// @vitest-environment jsdom

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { mount, unmount, tick } from 'svelte';

const TUNING = {
  kg_tier_min: 0.42, kg_tier_single_chunk: 0.55, kg_tier_three_chunks: 0.65, kg_tier_full: 0.75,
  kg_tier_min_arctic: 0.3, kg_tier_single_chunk_arctic: 0.45, kg_tier_three_chunks_arctic: 0.56,
  kg_tier_full_arctic: 0.68,
};
let view: { active_embedding: string; profile: 'default' | 'arctic'; tuning: typeof TUNING };
const calls: Array<[string, unknown]> = [];
vi.mock('$lib/tauri', async (original) => ({
  ...(await original<typeof import('$lib/tauri')>()),
  invoke: async (cmd: string, args?: unknown) => {
    calls.push([cmd, args]);
    if (cmd === 'retrieval_tuning_set') return null;
    return { ...view, tuning: { ...view.tuning } };
  },
}));

import RetrievalTuningPanel from './RetrievalTuningPanel.svelte';

let app: ReturnType<typeof mount> | null = null;
async function settle() {
  for (let i = 0; i < 4; i++) {
    await tick();
    await new Promise((r) => setTimeout(r, 0));
  }
}
async function open(profile: 'default' | 'arctic', tuning = TUNING) {
  view = { active_embedding: profile === 'arctic' ? 'arctic' : 'qwen3', profile, tuning: { ...tuning } };
  app = mount(RetrievalTuningPanel, { target: document.body });
  await settle();
}
afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  calls.length = 0;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
const flat = (s: string) => s.replace(/\s+/g, ' ');
const numberInputs = () => [...document.querySelectorAll<HTMLInputElement>('input.rt-number')];
const button = (label: string) =>
  [...document.querySelectorAll('button')].find((b) => b.textContent!.includes(label))!;

describe('the four KG tiers of the active profile', () => {
  it('shows four rows of the default set and names the profile', async () => {
    await open('default');
    const rows = [...document.querySelectorAll('.rt-row')];
    expect(rows).toHaveLength(4);
    const envs = rows.map((r) => r.querySelector('.rt-row-env code')!.textContent);
    expect(envs).toEqual(['KG_TIER_MIN', 'KG_TIER_SINGLE_CHUNK', 'KG_TIER_THREE_CHUNKS', 'KG_TIER_FULL']);
    expect(numberInputs().map((i) => Number(i.value))).toEqual([0.42, 0.55, 0.65, 0.75]);
    const profile = document.querySelector('.rt-profile')!;
    expect(profile.getAttribute('data-profile')).toBe('default');
    expect(flat(profile.textContent!)).toContain('the default set');
    expect(flat(profile.textContent!)).toContain('qwen3');
  });

  it('shows the arctic set when the arctic profile is active', async () => {
    await open('arctic');
    const envs = [...document.querySelectorAll('.rt-row-env code:first-child')].map((c) => c.textContent);
    expect(envs).toEqual([
      'KG_TIER_MIN_ARCTIC', 'KG_TIER_SINGLE_CHUNK_ARCTIC', 'KG_TIER_THREE_CHUNKS_ARCTIC', 'KG_TIER_FULL_ARCTIC',
    ]);
    expect(numberInputs().map((i) => Number(i.value))).toEqual([0.3, 0.45, 0.56, 0.68]);
    expect(flat(document.querySelector('.rt-profile')!.textContent!)).toContain('the arctic model set');
  });

  it('the codegraph score floor slider is gone', async () => {
    await open('default');
    expect(flat(document.body.textContent!)).not.toMatch(/Codegraph score floor/i);
    expect(document.body.innerHTML).not.toContain('VCO_CODE_GRAPH_SCORE_FLOOR');
  });

  it('an edit changes the active set only and is sent whole', async () => {
    await open('arctic');
    const first = numberInputs()[0];
    first.value = '0.25';
    first.dispatchEvent(new Event('input', { bubbles: true }));
    await settle();
    button('Save').click();
    await settle();
    const set = calls.find(([c]) => c === 'retrieval_tuning_set');
    expect(set).toBeTruthy();
    const sent = (set![1] as { tuning: typeof TUNING }).tuning;
    expect(sent.kg_tier_min_arctic).toBe(0.25);
    expect(sent.kg_tier_min).toBe(0.42);
    expect(sent).not.toHaveProperty('code_graph_score_floor');
  });

  it('an out-of-order value in the shown set blocks the save', async () => {
    await open('default');
    const first = numberInputs()[0];
    first.value = '0.9';
    first.dispatchEvent(new Event('input', { bubbles: true }));
    await settle();
    expect(document.querySelector('.rt-error')!.textContent).toContain('kg_tier_min');
    expect((button('Save') as HTMLButtonElement).disabled).toBe(true);
  });

  it('Reset asks about the active set and takes the answer from the backend', async () => {
    await open('arctic', { ...TUNING, kg_tier_min_arctic: 0.2 });
    const ask = vi.fn(() => true);
    vi.stubGlobal('confirm', ask);
    view = { ...view, tuning: { ...TUNING } };
    button('Reset all').click();
    await settle();
    expect(String((ask.mock.calls as unknown[][])[0][0])).toContain('the arctic model set');
    expect(calls.some(([c]) => c === 'retrieval_tuning_reset')).toBe(true);
    expect(Number(numberInputs()[0].value)).toBe(0.3);
  });
});

describe('no text still says the values do nothing', () => {
  it('not in the panel', async () => {
    await open('default');
    const text = flat(document.body.textContent!);
    expect(text).not.toMatch(/no effect today/i);
    expect(text).not.toMatch(/nothing reads/i);
    for (const row of document.querySelectorAll('.rt-row')) {
      expect(row.getAttribute('title')).not.toMatch(/no effect/i);
    }
  });

  it('nor in the source around it', () => {
    const panel = flat(readFileSync(resolve('src/lib/components/RetrievalTuningPanel.svelte'), 'utf8'));
    expect(panel).not.toMatch(/NONE of them has a reader/);
    const page = flat(readFileSync(resolve('src/routes/preferences/+page.svelte'), 'utf8'));
    expect(page).not.toContain('no search or hook reads today');
    const floors = flat(readFileSync(resolve('src/lib/preferences/CodeGraphFloors.svelte'), 'utf8'));
    expect(floors).not.toContain('has an effect today');
    expect(floors).toContain('supersedes the retired "Codegraph score floor"');
  });
});
