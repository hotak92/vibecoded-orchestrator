// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
// v0.2.111 (PN-6) — the Services page's backend label and GPU verdict line.
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/tauri', () => ({ invoke: vi.fn() }));

import { invoke } from '$lib/tauri';
import {
  backendLabel,
  getLocalModelsGpuVerdict,
  gpuVerdictLine,
  type LocalModelsGpuVerdict,
} from './local_models_gpu';

const verdict = (kind: string, gpu: string | null = 'cuda'): LocalModelsGpuVerdict => ({
  kind: kind as LocalModelsGpuVerdict['kind'],
  detail: `L1: ${kind}`,
  gpu,
  backend: 'container',
  time: '2026-12-16T10:00:00+00:00',
});

describe('where the local model server runs', () => {
  it('names the backend the snapshot row records', () => {
    expect(backendLabel({ backend: 'container' })).toBe('Container');
    expect(backendLabel({ backend: 'native' })).toBe('Native process');
  });

  it('shows nothing for a snapshot without the backend column', () => {
    expect(backendLabel({ backend: undefined })).toBe('');
    expect(backendLabel(null)).toBe('');
    expect(backendLabel(undefined)).toBe('');
  });
});

describe('the last GPU verdict (v0.2.111 PN-6)', () => {
  beforeEach(() => vi.mocked(invoke).mockReset());

  // The cache holds L1 only (does `llama-server --list-devices` list a
  // hardware GPU?): the line may claim exactly that — never that a loaded
  // model put its layers on it (L2, `vco doctor` only, cached nowhere).
  it('ok: the GPU is VISIBLE to the local model server, naming its kind', () => {
    const line = gpuVerdictLine(verdict('ok'));
    expect(line).toMatchObject({ tone: 'ok', text: 'GPU visible to the local model server (CUDA)' });
    expect(line?.title).toBe('L1: ok');
    expect(gpuVerdictLine(verdict('ok', 'metal'))?.text).toBe('GPU visible to the local model server (Metal)');
    // An unknown kind string is dropped, never shown raw.
    expect(gpuVerdictLine(verdict('ok', 'quantum'))?.text).toBe('GPU visible to the local model server');
  });

  it('missing: a warning that says no GPU is visible, so it runs on the CPU', () => {
    const line = gpuVerdictLine(verdict('missing'));
    expect(line).toMatchObject({ tone: 'warn', text: 'No GPU visible to the local model server (CUDA) — it runs on the CPU' });
    expect(line?.title).toContain('vco doctor');
  });

  it('never claims offload: "in use" is L2, which the cache does not hold', () => {
    for (const v of [verdict('ok'), verdict('missing'), verdict('ok', null)]) {
      const text = gpuVerdictLine(v)?.text ?? '';
      expect(text).not.toMatch(/in use/i);
      expect(text).not.toMatch(/offload|layers/i);
    }
  });

  it('skip: a neutral fact, not a warning', () => {
    const line = gpuVerdictLine(verdict('skip', 'cpu'));
    expect(line).toMatchObject({ tone: 'neutral', text: 'No GPU expected for this install' });
  });

  it('unknown, absent and foreign kinds show nothing alarming', () => {
    expect(gpuVerdictLine(verdict('unknown'))).toBeNull();
    expect(gpuVerdictLine(null)).toBeNull();
    expect(gpuVerdictLine(undefined)).toBeNull();
    expect(gpuVerdictLine(verdict('not-offloading'))).toBeNull();
  });

  it('reads the launcher command, which answers null when no verdict exists', async () => {
    vi.mocked(invoke).mockResolvedValueOnce(null);
    await expect(getLocalModelsGpuVerdict()).resolves.toBeNull();
    expect(invoke).toHaveBeenCalledWith('get_local_models_gpu_verdict');
  });
});
