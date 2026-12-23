// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// v0.2.111: the Preferences local-model pickers list the server's names
// (`qwen3.5-9b`) while app_state holds VCO ids (`qwen3.5:9b`). Before the
// mapping, an option's value was the served name, so a stored id matched no
// option: the existing choice never showed as selected, and a new choice was
// saved under the server's name.

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

import { localModelOptions, modelIdFor, selectedModelValue } from './local_model_options';

const REGISTRY = [
  { id: 'qwen3.5:9b', served_as: 'qwen3.5-9b' },
  { id: 'gemma4:e4b', served_as: 'gemma4-e4b' },
  { id: 'unclemusclez/jina-embeddings-v2-base-code:latest', served_as: 'jina-embeddings-v2-base-code' },
];
const SERVED = ['gemma4-e4b', 'jina-embeddings-v2-base-code', 'qwen3.5-9b'];

describe('local model picker options', () => {
  it('values every option by VCO id, so a stored id selects its option', () => {
    const options = localModelOptions(SERVED, REGISTRY, 'qwen3.5:9b');
    expect(options.map((o) => o.value)).toEqual([
      'gemma4:e4b',
      'qwen3.5:9b',
      'unclemusclez/jina-embeddings-v2-base-code:latest',
    ]);
    const selected = selectedModelValue('qwen3.5:9b', REGISTRY);
    expect(options.filter((o) => o.value === selected)).toEqual([{ value: 'qwen3.5:9b', label: 'qwen3.5:9b' }]);
  });

  it('a value stored under the server name still selects the same option', () => {
    expect(selectedModelValue('qwen3.5-9b', REGISTRY)).toBe('qwen3.5:9b');
    expect(localModelOptions(SERVED, REGISTRY, 'qwen3.5-9b')).toHaveLength(3);
  });

  it('a stored choice the server does not list stays visible as the selection', () => {
    const options = localModelOptions(['gemma4-e4b'], REGISTRY, 'qwen3.5:9b');
    expect(options.at(-1)).toEqual({ value: 'qwen3.5:9b', label: 'qwen3.5:9b (not on the local model server)' });
    expect(localModelOptions(['gemma4-e4b'], REGISTRY, '')).toEqual([{ value: 'gemma4:e4b', label: 'gemma4:e4b' }]);
  });

  it('a name the table does not know is offered and saved as listed; no table, no mapping', () => {
    expect(modelIdFor('my-own-model', REGISTRY)).toBe('my-own-model');
    expect(localModelOptions(['my-own-model', 'qwen3.5-9b'], [])).toEqual([
      { value: 'my-own-model', label: 'my-own-model' },
      { value: 'qwen3.5-9b', label: 'qwen3.5-9b' },
    ]);
    expect(selectedModelValue('', REGISTRY)).toBe('');
  });

  it('an id listed by the server (an Ollama-shaped listing) maps to itself, once', () => {
    expect(localModelOptions(['qwen3.5:9b', 'qwen3.5-9b'], REGISTRY)).toEqual([
      { value: 'qwen3.5:9b', label: 'qwen3.5:9b' },
    ]);
  });
});

describe('wiring', () => {
  const PAGE = readFileSync(
    fileURLToPath(new URL('../../routes/preferences/+page.svelte', import.meta.url)),
    'utf8',
  );

  it('both pickers render the mapped options and select through the table', () => {
    for (const stored of ['kgSummaryOllamaModel', 'codeEmbedOllamaModel']) {
      expect(PAGE).toContain(`value={selectedModelValue(${stored}, localModelRegistry)}`);
      expect(PAGE).toContain(`localModelOptions(ollamaModels, localModelRegistry, ${stored})`);
    }
    expect(PAGE).not.toContain('{#each ollamaModels as name}');
    expect(PAGE).toContain('localModelRegistry = list.registry;');
  });
});
