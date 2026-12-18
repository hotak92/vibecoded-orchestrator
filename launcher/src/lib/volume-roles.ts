// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// The ONE home of the volume-role labels the launcher's storage surfaces
// show: the Storage card's "Detected pre-existing volumes" table and
// Preferences → Volume location (`VolumeLocationList.svelte`).

/** The display-only role of the local model files (v0.2.111 `/models`).
 *  MUST MATCH `storage_ux::LOCAL_MODELS_DISPLAY_ROLE` (pinned by
 *  `volume-roles.test.ts`). */
export const LOCAL_MODELS_ROLE = 'local_models';

/** What the local model files are called wherever they are listed. */
export const LOCAL_MODELS_LABEL = 'Local model files';

/** One row of Preferences → Volume location (`storage_ux::VolumeWithSize`). */
export interface VolumeWithSize {
  name: string;
  mountpoint: string;
  size_bytes: number | null;
  size_human: string | null;
  role: string;
  /** v0.2.111: shown for information only — the local model files (the
   *  host folder `/models` comes from, or the stand-in volume when that
   *  really is the mount). Real path and size, never movable. */
  display_only?: boolean;
}

/** The Storage card's label for a detected volume's role; an unrecognised
 *  role is "Other". The local model files are never "Other" and never the
 *  the local model store (role key `ollama`). */
export function storageRoleLabel(role: string): string {
  switch (role) {
    case 'weaviate': return 'Weaviate KG';
    case 'ollama': return 'Ollama models';
    case 'code_embed': return 'Code-embed cache';
    case LOCAL_MODELS_ROLE: return LOCAL_MODELS_LABEL;
    case 'searxng': return 'SearXNG';
    case 'neo4j': return 'Neo4j';
    case 'model_router': return 'Model router';
    default: return 'Other';
  }
}

/** The Volume location list's label: the service role as the backend names
 *  it, except the local model files, which get their clear label. */
export function volumeRowLabel(role: string): string {
  return role === LOCAL_MODELS_ROLE ? LOCAL_MODELS_LABEL : role;
}
