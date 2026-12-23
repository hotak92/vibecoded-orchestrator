// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// v0.2.111 (PN-6) — Services → Local models: WHERE the local model server
// runs (a container, or the native `llama-server` the hub supervises on
// Windows/macOS) and the last "is the GPU used?" verdict.
//
// The verdict is not this page's to make. The session-start check
// (`python -m vco_lib.gpu_verify --session`) caches it under the install root
// (`.claude/state/local_models_gpu.json`); the launcher reads that file
// (`commands/local_models_gpu_verdict.rs::get_local_models_gpu_verdict`).
// Every word the page shows about it comes from here, so "unknown" and
// "no verdict yet" can never be rendered as a problem — the check's own rule.

import { invoke } from '$lib/tauri';
import type { ServiceEndpointRow } from './service_endpoints';

/** The kinds `vco_lib/gpu_verify.py` caches (`GPU_OK` … `GPU_SKIP`). */
export type GpuVerdictKind = 'ok' | 'missing' | 'unknown' | 'skip';

/** The cache file's shape, as the launcher serializes it. */
export interface LocalModelsGpuVerdict {
  kind: GpuVerdictKind;
  detail: string;
  gpu: string | null;
  backend: string | null;
  /** ISO-8601 UTC stamp of the check that wrote the file. */
  time: string;
}

export type GpuVerdictTone = 'ok' | 'warn' | 'neutral';

/** One line for the Local models section. */
export interface GpuVerdictLine {
  tone: GpuVerdictTone;
  text: string;
  /** The check's own words (the `detail`), for the tooltip. */
  title: string;
}

/** MUST MATCH `commands/local_models_gpu_verdict.rs::get_local_models_gpu_verdict`:
 *  `null` = no verdict on this machine. */
export function getLocalModelsGpuVerdict(): Promise<LocalModelsGpuVerdict | null> {
  return invoke<LocalModelsGpuVerdict | null>('get_local_models_gpu_verdict');
}

/** Where the service runs: "Container", "Native process", or "" when the
 *  snapshot predates the `backend` column (nothing is shown). */
export function backendLabel(row: Pick<ServiceEndpointRow, 'backend'> | null | undefined): string {
  if (row?.backend === 'native') return 'Native process';
  if (row?.backend === 'container') return 'Container';
  return '';
}

const GPU_NAMES: Record<string, string> = {
  cuda: 'CUDA',
  hip: 'ROCm/HIP',
  vulkan: 'Vulkan',
  metal: 'Metal',
  cpu: 'CPU',
};

/**
 * The verdict as one line, or `null` when there is nothing to say: no verdict
 * yet (no session check has run), a check that could not tell (`unknown` —
 * which the session check caches in its own right, so it REPLACES an earlier
 * verdict instead of leaving a stale one), or an unknown kind. `ok` and
 * `skip` are facts; only `missing` is a warning.
 *
 * What the cache holds is L1 and only L1: does `llama-server --list-devices`
 * list a hardware GPU of the install's kind. That a LOADED model put its
 * layers on it is L2 (`vco doctor` only, cached nowhere), so no line here
 * says "in use" or "offloaded".
 */
export function gpuVerdictLine(v: LocalModelsGpuVerdict | null | undefined): GpuVerdictLine | null {
  if (!v || typeof v.kind !== 'string') return null;
  const gpu = v.gpu && GPU_NAMES[v.gpu] ? ` (${GPU_NAMES[v.gpu]})` : '';
  const title = v.detail || '';
  switch (v.kind) {
    case 'ok':
      return { tone: 'ok', text: `GPU visible to the local model server${gpu}`, title };
    case 'missing':
      return {
        tone: 'warn',
        text: `No GPU visible to the local model server${gpu} — it runs on the CPU`,
        title: title ? `${title} Run vco doctor, or see docs/TROUBLESHOOTING.md.` : '',
      };
    case 'skip':
      return { tone: 'neutral', text: 'No GPU expected for this install', title };
    default:
      return null;
  }
}
