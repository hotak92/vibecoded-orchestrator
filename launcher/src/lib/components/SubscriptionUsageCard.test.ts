// SPDX-License-Identifier: AGPL-3.0-or-later
//
// BEHAVIOURAL test of the subscription-usage card (v0.2.111 per-key rows):
// mounts the REAL `SubscriptionUsageCard.svelte` under jsdom with an injected
// `load`, and reads the bars it renders — one block per KEY for a provider
// with several keys, one block (and no key line) for a provider with one.

// @vitest-environment jsdom

import { describe, it, expect, afterEach } from 'vitest';
import { mount, unmount, tick } from 'svelte';
import SubscriptionUsageCard from './SubscriptionUsageCard.svelte';
import type { UsageBridgeResult, UsageVendor, UsageWindow } from '$lib/subscription-usage';

let app: ReturnType<typeof mount> | null = null;

function win(id: string, percent: number): UsageWindow {
  return {
    id,
    label: id,
    kind: 'percent',
    percent,
    resets_at: null,
    source: 'endpoint',
    fetched_at: '2026-12-14T18:00:00Z',
    unknown_reason: null,
  };
}

const zai: UsageVendor = {
  id: 'zai',
  label: 'Z.ai',
  name: 'Z.ai',
  state: 'ok',
  problem: null,
  plan: 'pro',
  windows: [win('5h', 40)],
  keys: [
    { name: 'glm_api_key', in_use: false, state: 'checked', checked_at: '2026-12-14T16:00:00Z',
      plan: 'pro', windows: [win('5h', 100)] },
    { name: 'glm_api_key_2', in_use: true, state: 'checked', checked_at: '2026-12-14T18:00:00Z',
      plan: 'pro', windows: [win('5h', 40)] },
  ],
};

const kimi: UsageVendor = {
  id: 'kimi',
  label: 'Kimi',
  name: 'Kimi Code',
  state: 'ok',
  problem: null,
  plan: null,
  windows: [win('5h', 10), win('week', 3)],
};

function answer(vendors: UsageVendor[]): UsageBridgeResult {
  return {
    ok: true,
    port: 8765,
    snapshot: {
      generated_at: '2026-12-14T18:00:00Z',
      last_refresh_at: '2026-12-14T18:00:00Z',
      refreshing: false,
      refresh_interval_s: 300,
      vendors,
    },
  };
}

async function mountCard(load: () => Promise<UsageBridgeResult | null>) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  app = mount(SubscriptionUsageCard, { target, props: { load } });
  for (let i = 0; i < 3; i++) {
    await tick();
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

describe('SubscriptionUsageCard.svelte', () => {
  it('one block of bars per key for a provider with several keys', async () => {
    await mountCard(async () => answer([zai, kimi]));
    const blocks = [...document.querySelectorAll('[data-usage-key]')].map((b) => b.getAttribute('data-usage-key'));
    expect(blocks).toEqual(['glm_api_key_2', 'glm_api_key']);
    const bars = [...document.querySelectorAll('[role="progressbar"]')].map((b) => b.getAttribute('aria-label'));
    expect(bars).toContain('Z.ai glm_api_key_2 5h');
    expect(bars).toContain('Z.ai glm_api_key 5h');
    expect(document.body.textContent).toContain('glm_api_key_2 · in use');
  });

  it('one block per provider otherwise, with no key line', async () => {
    await mountCard(async () => answer([kimi]));
    expect(document.querySelectorAll('[data-usage-key]').length).toBe(0);
    const bars = [...document.querySelectorAll('[role="progressbar"]')].map((b) => b.getAttribute('aria-label'));
    expect(bars).toEqual(['Kimi 5h', 'Kimi week']);
    expect(document.body.textContent).not.toContain('in use');
  });

  it('shows the bars only: the per-agent rows a gateway sends are not listed (owner 2026-12-23)', async () => {
    const withAgents = answer([kimi]);
    if (withAgents?.ok) Object.assign(withAgents.snapshot, { agents: [{ session: 's', agent: 'agent-aaa', model: 'glm-5.4' }] });
    await mountCard(async () => withAgents);
    expect(document.querySelectorAll('[role="progressbar"]').length).toBe(2);
    expect(document.body.textContent).not.toMatch(/who answered|agent-aaa|glm-5\.4/i);
  });

  it('renders nothing where the gateway is not running', async () => {
    await mountCard(async () => ({ ok: false, reason: 'not_running', message: 'no gateway' }));
    expect(document.querySelector('.usage-card')).toBeNull();
  });
});
