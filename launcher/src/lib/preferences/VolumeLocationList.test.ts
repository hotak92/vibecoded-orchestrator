// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// Preferences → Volume location, mounted for real (review L2-L3): the local
// model files row (the host folder `/models` comes from) shows its clear
// label, its real path and size, and the display-only note; the movable
// volumes keep their role and carry no such note; a failed lookup is said.

// @vitest-environment jsdom

import { describe, it, expect, afterEach } from 'vitest';
import { mount, unmount, tick } from 'svelte';
import type { VolumeWithSize } from '$lib/volume-roles';

const { default: VolumeLocationList } = await import('./VolumeLocationList.svelte');

let app: ReturnType<typeof mount> | null = null;

async function render(props: { volumes: VolumeWithSize[]; localModelsError?: string | null }) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  app = mount(VolumeLocationList, { target, props });
  await tick();
}

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

const rows = () => [...document.querySelectorAll('[data-testid="volume-row"]')];

const weaviate: VolumeWithSize = {
  name: 'vco_weaviate_data',
  mountpoint: '/var/lib/containers/storage/volumes/vco_weaviate_data/_data',
  size_bytes: 4096,
  size_human: '4.0 KB',
  role: 'weaviate',
  display_only: false,
};
const modelFiles: VolumeWithSize = {
  name: '/home/u/.vct/local-models',
  mountpoint: '/home/u/.vct/local-models',
  size_bytes: 3_200_000_000,
  size_human: '3.0 GB',
  role: 'local_models',
  display_only: true,
};

describe('VolumeLocationList', () => {
  it('shows where the model files are, with their size, as display only', async () => {
    await render({ volumes: [weaviate, modelFiles] });
    const [data, models] = rows();
    expect(models.textContent).toContain('Local model files');
    expect(models.textContent).toContain('/home/u/.vct/local-models');
    expect(models.textContent).toContain('3.0 GB');
    expect(models.querySelector('[data-testid="volume-display-only"]')?.textContent).toBe(
      '(display only — not movable)',
    );
    // The movable volume keeps its role and has no display-only note.
    expect(data.querySelector('.pr-volumes-role')?.textContent).toBe('weaviate');
    expect(data.querySelector('[data-testid="volume-display-only"]')).toBeNull();
    expect(document.querySelector('[data-testid="local-models-error"]')).toBeNull();
  });

  it('says so when the model files could not be located', async () => {
    await render({ volumes: [weaviate], localModelsError: 'vco_lib failed' });
    expect(rows()).toHaveLength(1);
    expect(document.querySelector('[data-testid="local-models-error"]')?.textContent).toContain(
      'vco_lib failed',
    );
  });
});
