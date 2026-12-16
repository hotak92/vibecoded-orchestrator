// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// N5: drive the REAL Services +page.svelte. Only its unrelated children and
// external stores are doubles; the page's own onRowAction/runServiceAction
// calls the mocked Tauri invoke boundary.

// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';
import type { ServicesRuntimeSnapshot } from '$lib/api/service_endpoints';

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));

vi.mock('$lib/tauri', () => ({
  invoke: invokeMock,
  safeInvoke: vi.fn(async () => null),
  listen: vi.fn(async () => () => {}),
  tauriAvailable: () => true,
  isTauriRuntime: () => true,
}));
vi.mock('$lib/layout/SectionLayout.svelte', async () => ({
  default: (await import('$lib/test-stubs/ServicesNativeSectionLayout.svelte')).default,
}));
vi.mock('$lib/components/OllamaModelsCard.svelte', async () => ({
  default: (await import('$lib/test-stubs/Empty.svelte')).default,
}));
vi.mock('$lib/components/RuntimeMissingBanner.svelte', async () => ({
  default: (await import('$lib/test-stubs/Empty.svelte')).default,
}));
vi.mock('$lib/services/gateway-controller.svelte', () => ({
  GatewayController: class {
    gw = null;
    async refreshGateway() {}
    async refreshAgentsGate() {}
    async refreshVSCodeTargets() {}
  },
}));
vi.mock('$lib/stores/orchestrator', () => ({
  orchestrator: { detectSystem: vi.fn(async () => null) },
}));
vi.mock('$lib/stores/projects', () => ({
  projects: { load: vi.fn(async () => null) },
}));
vi.mock('$lib/window-activity', () => ({
  pollWhileActive: vi.fn(() => () => {}),
}));
vi.mock('$lib/layout/section-url', () => ({
  mirrorSectionInUrl: vi.fn(),
}));

import ServicesPage from './+page.svelte';

let app: ReturnType<typeof mount> | null = null;

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  invokeMock.mockReset();
});

function snapshot(): ServicesRuntimeSnapshot {
  return {
    services: [{
      name: 'local_models',
      running: true,
      port: 11435,
      url: 'http://localhost:11435/v1/models',
      externally_managed: false,
      mode: 'vco_managed',
      endpoint: {
        service: 'local_models', mode: 'vco_managed', backend: 'native', scheme: 'http',
        host: 'localhost', port: 11435, grpc_port: null, container_name: null,
        compose_project: null, data_mount_json: null, enabled: true, autostart: true,
        source: 'install_probe', confirmed_by_user: false, verified_at: null, updated_at: 0,
      },
      container_name: null,
      zombie: false,
      pending_choice: false,
      hand_to_vco_offered: false,
    }],
    runtime: null,
    needs_podman_machine_start: false,
    endpoints_missing: false,
    degraded: false,
  };
}

async function settle() {
  for (let i = 0; i < 12; i++) await tick();
}

describe('Services page native lifecycle commands', () => {
  it.each([
    ['Start', 'service_start'],
    ['Stop', 'service_stop'],
    ['Restart', 'service_restart'],
  ])('%s reaches invoke through the page onRowAction', async (label, command) => {
    invokeMock.mockImplementation(async (cmd: string) => {
      if (cmd === 'services_status') return snapshot();
      if (cmd === 'services_endpoint_candidates') return { schema: 1, candidates: {} };
      return null;
    });
    const target = document.createElement('div');
    document.body.appendChild(target);
    app = mount(ServicesPage, { target });
    flushSync();
    await settle();

    const section = target.querySelector('[data-testid="service-section-local_models"]')!;
    const button = [...section.querySelectorAll('button')].find(
      (candidate) => candidate.textContent?.trim() === label,
    );
    expect(button, `native ${label} button`).toBeDefined();
    button!.click();
    await settle();
    expect(invokeMock).toHaveBeenCalledWith(command, { name: 'local_models' });
  });
});
