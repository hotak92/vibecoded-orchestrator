// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// L6: mount the real native service row, click Stop and observe the action
// dispatched to the page. This is DOM behavior, not a source-text/AST pin.

// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';
import ServiceSection from './ServiceSection.svelte';
import type { ServiceRuntimeState } from '$lib/api/service_endpoints';

let app: ReturnType<typeof mount> | null = null;

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

function nativeService(): ServiceRuntimeState {
  return {
    name: 'local_models',
    running: true,
    port: 11435,
    url: 'http://localhost:11435/v1/models',
    externally_managed: false,
    mode: 'vco_managed',
    endpoint: {
      service: 'local_models',
      mode: 'vco_managed',
      backend: 'native',
      scheme: 'http',
      host: 'localhost',
      port: 11435,
      grpc_port: null,
      container_name: null,
      compose_project: null,
      data_mount_json: null,
      enabled: true,
      autostart: true,
      source: 'install_probe',
      confirmed_by_user: false,
      verified_at: null,
      updated_at: 0,
    },
    container_name: null,
    zombie: false,
    pending_choice: false,
    hand_to_vco_offered: false,
  };
}

describe('native local-models service controls', () => {
  it.each([
    ['Start', 'start'],
    ['Stop', 'stop'],
    ['Restart', 'restart'],
  ])('clicking %s dispatches the native row and action', async (label, action) => {
    const service = nativeService();
    const onRowAction = vi.fn();
    const target = document.createElement('div');
    document.body.appendChild(target);
    app = mount(ServiceSection, {
      target,
      props: {
        name: 'local_models',
        service,
        containerFacts: null,
        loading: false,
        onRowAction,
        openMove: vi.fn(),
        gpuVerdict: null,
      },
    });
    flushSync();

    const buttons = [...target.querySelectorAll('button')];
    const button = buttons.find((candidate) => candidate.textContent?.trim() === label);
    expect(button, `the native row renders ${label}`).toBeDefined();
    button!.click();
    await tick();
    expect(onRowAction).toHaveBeenCalledExactlyOnceWith(service, action);
  });
});
