// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// The one home of the storage surfaces' role labels (review L2-L3): the
// local model files have ONE label wherever they are listed, and the role
// string matches the one the Rust side emits.

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import {
  LOCAL_MODELS_LABEL,
  LOCAL_MODELS_ROLE,
  storageRoleLabel,
  volumeRowLabel,
} from './volume-roles';

describe('volume role labels', () => {
  it('the local model files carry the same label on both surfaces', () => {
    expect(LOCAL_MODELS_LABEL).toBe('Local model files');
    expect(storageRoleLabel(LOCAL_MODELS_ROLE)).toBe(LOCAL_MODELS_LABEL);
    expect(volumeRowLabel(LOCAL_MODELS_ROLE)).toBe(LOCAL_MODELS_LABEL);
  });

  it('the Storage card never calls the local model files "Other" or the Ollama store', () => {
    expect(storageRoleLabel(LOCAL_MODELS_ROLE)).not.toBe('Other');
    expect(storageRoleLabel(LOCAL_MODELS_ROLE)).not.toBe(storageRoleLabel('ollama'));
    expect(storageRoleLabel('weaviate')).toBe('Weaviate KG');
    expect(storageRoleLabel('ollama')).toBe('Ollama models');
    expect(storageRoleLabel('code_embed')).toBe('Code-embed cache');
    expect(storageRoleLabel('something_else')).toBe('Other');
  });

  it('the Volume location list keeps the backend role for the movable volumes', () => {
    expect(volumeRowLabel('weaviate')).toBe('weaviate');
    expect(volumeRowLabel('ollama')).toBe('ollama');
  });

  it('LOCAL_MODELS_ROLE matches storage_ux::LOCAL_MODELS_DISPLAY_ROLE', () => {
    const here = dirname(fileURLToPath(import.meta.url));
    const rust = readFileSync(
      resolve(here, '../../src-tauri/src/commands/storage_ux.rs'),
      'utf8',
    );
    const m = rust.match(/pub const LOCAL_MODELS_DISPLAY_ROLE: &str = "([^"]+)";/);
    expect(m, 'LOCAL_MODELS_DISPLAY_ROLE not found in storage_ux.rs').not.toBeNull();
    expect(m![1]).toBe(LOCAL_MODELS_ROLE);
  });
});
