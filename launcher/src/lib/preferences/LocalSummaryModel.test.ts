// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.111 review R1-L1: Preferences → KG Summaries → Local summary model,
// mounted for real; only the Tauri bridge is faked. When /models is a
// container volume (`store_unreachable` from
// `vco_lib.local_summary_model.status`), the row offers no Remove button and
// says why — the backend's `store_unreachable` refusal stays the second line
// (tests/test_v02106_local_summary_model.py).

// @vitest-environment jsdom

import { describe, it, expect, vi, afterEach } from 'vitest';
import { mount, unmount, tick } from 'svelte';
import type { LocalSummaryStatus } from '$lib/api/local_summary_model';

const { invoke, listen } = vi.hoisted(() => ({
  invoke: vi.fn(),
  listen: vi.fn(async () => () => {}),
}));
vi.mock('$lib/tauri', () => ({ invoke, listen }));

const { default: LocalSummaryModel } = await import('./LocalSummaryModel.svelte');

function status(over: Partial<LocalSummaryStatus> = {}): LocalSummaryStatus {
  return {
    ok: true,
    enabled: false,
    source: 'preferences',
    invalid_env: null,
    env_var: 'VCT_LOCAL_SUMMARY_MODEL',
    model: 'qwen3.5:9b',
    model_source: 'install-record',
    present: true,
    in_store: true,
    store_unreachable: null,
    size_bytes: 6 * 1024 ** 3,
    approx_size_bytes: 6 * 1024 ** 3,
    ollama_url: 'http://localhost:11435',
    store: 'file',
    vco_owns_ollama: true,
    owner_detail: "VCO's own container vco_local_models",
    ...over,
  };
}

let app: ReturnType<typeof mount> | null = null;

async function render(st: LocalSummaryStatus) {
  invoke.mockImplementation(async (cmd: string) => {
    if (cmd === 'get_local_summary_model_status') return st;
    throw new Error(`unexpected command ${cmd}`);
  });
  const target = document.createElement('div');
  document.body.appendChild(target);
  app = mount(LocalSummaryModel, { target });
  for (let i = 0; i < 5; i++) await tick();
}

const removeButton = () => document.querySelector('[data-testid="local-summary-model-remove"]');

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  invoke.mockReset();
});

describe('LocalSummaryModel removal offer', () => {
  it('offers Remove for a file in a host /models folder VCO runs', async () => {
    await render(status());
    expect(removeButton()).not.toBeNull();
  });

  it('offers no Remove for a /models container volume, and says why', async () => {
    await render(status({ store_unreachable: 'VCT_LOCAL_MODELS_SOURCE=vco_team_models names a container volume' }));
    expect(removeButton()).toBeNull();
    expect(document.body.textContent).toContain(
      'VCO cannot remove qwen3.5:9b from here: VCT_LOCAL_MODELS_SOURCE=vco_team_models names a container volume.',
    );
    expect(invoke.mock.calls.map((c) => c[0])).not.toContain('remove_local_summary_model');
  });
});
