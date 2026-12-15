// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.106 (owner ruling 2026-11-11) — "the hub manages unloading": the
// Preferences field and the Services → Ollama models card. v0.2.111 (llama.cpp;
// owner 2026-12-11: "it is the keep-alive") adds the Never idle time, the
// Keep loaded list, and retires VCO_OLLAMA_KEEP_ALIVE (the four texts that
// promised it go with it).
//
// Three layers:
//   1. the helpers DRIVE the real commands (injected `invoke`) and phrase the
//      answers;
//   2. the TS mirrors carry exactly the Rust structs' fields;
//   3. AST wiring: the components call the helpers, and the pages mount them.
// WHAT IT DOES NOT PROVE: real-DOM click delivery (no DOM harness here), the
// Rust validation (`local_models_lifetime_prefs.rs` tests) or the hub's unloading
// (`vct-hub/src/local_models_lifetime.rs` tests, against a fake llama-server router).

import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'svelte/compiler';
import { isIdent, rustStructFields, tsInterfaceFields, walk } from '../test-support/wiring-ast';
import { loadRust, sourceFile } from '../test-support/source-census';
import {
  CUSTOM_PRESET,
  IDLE_PRESETS,
  NEVER_PRESET,
  holderLine,
  hubDownLine,
  humanDuration,
  idleSummary,
  keepLoadedSummary,
  keepOptionLabel,
  loadKeepLoaded,
  loadOllamaIdle,
  loadOllamaModels,
  memoryLine,
  notResidentKept,
  presetFor,
  saveKeepLoaded,
  saveOllamaIdle,
  toggleKeepLoaded,
  unloadOllamaModel,
  type KeepLoadedState,
  type LocalModelRow,
  type OllamaIdleState,
  type OllamaModelsStatus,
  type OllamaModelView,
} from './local_models_lifetime';

const here = dirname(fileURLToPath(import.meta.url));
type Node = Record<string, unknown>;

function recordingInvoke(result: unknown = {}) {
  const calls: Array<[string, Record<string, unknown> | undefined]> = [];
  const invoke = async <T>(cmd: string, args?: Record<string, unknown>): Promise<T> => {
    calls.push([cmd, args]);
    return result as T;
  };
  return { calls, invoke };
}

const unset: OllamaIdleState = {
  stored: null,
  effective: '10m',
  effective_secs: 600,
  stored_invalid: false,
  default_idle: '10m',
  max_idle: '30m',
};

const never: OllamaIdleState = { ...unset, stored: 'never', effective: 'never', effective_secs: null };

const row = (over: Partial<LocalModelRow>): LocalModelRow => ({
  id: 'qwen3-embedding:0.6b',
  served_as: 'qwen3-embedding-0.6b',
  role: 'embed',
  loads_on_pinned_build: true,
  size_bytes: 639150592,
  ...over,
});

const kept: KeepLoadedState = {
  models: ['qwen3-embedding:0.6b'],
  registry: [
    row({}),
    row({
      id: 'qwen3.5:9b',
      served_as: 'qwen3.5-9b',
      role: 'chat',
      size_bytes: 5680522464,
    }),
    row({ id: 'snowflake-arctic-embed2:latest', served_as: 'snowflake-arctic-embed2', loads_on_pinned_build: false }),
  ],
  unknown: [],
  stored_invalid: false,
};

describe('Preferences field: helpers drive the real commands', () => {
  it('load invokes get_ollama_idle_unload', async () => {
    const d = recordingInvoke(unset);
    expect(await loadOllamaIdle(d)).toEqual(unset);
    expect(d.calls).toEqual([['get_ollama_idle_unload', undefined]]);
  });

  it('save sends the trimmed value; empty or null restores the default', async () => {
    const d = recordingInvoke(unset);
    await saveOllamaIdle(d, ' 2m ');
    await saveOllamaIdle(d, '');
    await saveOllamaIdle(d, null);
    expect(d.calls).toEqual([
      ['set_ollama_idle_unload', { value: '2m' }],
      ['set_ollama_idle_unload', { value: null }],
      ['set_ollama_idle_unload', { value: null }],
    ]);
  });

  it('a backend refusal reaches the caller (the field shows it)', async () => {
    const invoke = async <T>(): Promise<T> => {
      throw new Error("'31m' is longer than the 30m the hub accepts");
    };
    await expect(saveOllamaIdle({ invoke }, '31m')).rejects.toThrow('30m');
  });
});

describe('Preferences field: presets and sentences', () => {
  it('offers the default, as-soon-as-idle, the longest duration and never', () => {
    const values = IDLE_PRESETS.map((p) => p.value);
    expect(values).toEqual(['0', '2m', '5m', '10m', '30m', 'never', CUSTOM_PRESET]);
    expect(NEVER_PRESET).toBe('never');
    expect(IDLE_PRESETS.find((p) => p.value === '10m')!.label).toContain('default');
    expect(IDLE_PRESETS.find((p) => p.value === '0')!.label).toContain('slow');
    expect(IDLE_PRESETS.find((p) => p.value === NEVER_PRESET)!.label).toContain('Never');
    expect(values).not.toContain('-1');
  });

  it('presetFor: unset → default preset; a stored preset → itself; anything else → custom', () => {
    expect(presetFor(unset)).toBe('10m');
    expect(presetFor({ ...unset, stored: '2m', effective: '2m', effective_secs: 120 })).toBe('2m');
    expect(presetFor({ ...unset, stored: '15m', effective: '15m', effective_secs: 900 })).toBe(CUSTOM_PRESET);
    expect(presetFor({ ...unset, stored: '45m', effective: '45m', effective_secs: 2700 })).toBe(CUSTOM_PRESET);
    expect(presetFor(never)).toBe('never');
  });

  it('the summary says what is in force and where it came from', () => {
    expect(idleSummary(unset)).toContain('after 10 min');
    expect(idleSummary(unset)).toContain('(default)');
    expect(idleSummary({ ...unset, stored: '0', effective: '0', effective_secs: 0 })).toContain('as soon as');
    expect(idleSummary({ ...unset, stored: 'sometime', stored_invalid: true })).toContain('not an idle time');
    expect(humanDuration('1m30s')).toBe('1 min 30 s');
  });

  it('"never" is a choice the field offers and the sentence says what it means', () => {
    expect(never.effective_secs).toBeNull();
    expect(presetFor(never)).toBe('never');
    const line = idleSummary(never);
    expect(line).toContain('never unloads a model for being idle');
    expect(line).not.toContain('(default)');
  });

  it('VCO_OLLAMA_KEEP_ALIVE is retired: the field and its helpers no longer promise it', () => {
    // The four texts that used to promise the variable: the IDLE_PRESETS
    // comment and envOverrideNote (local_models_lifetime.ts), the field's help
    // text (OllamaIdleUnload.svelte), and the Rust parser's doc (pinned in
    // Rust). The Keep loaded list replaced it.
    const api = readFileSync(resolve(here, 'local_models_lifetime.ts'), 'utf8');
    const field = readFileSync(resolve(here, '../preferences/OllamaIdleUnload.svelte'), 'utf8');
    for (const [name, text] of [
      ['local_models_lifetime.ts', api],
      ['OllamaIdleUnload.svelte', field],
    ] as const) {
      expect(text, name).not.toContain('VCO_OLLAMA_KEEP_ALIVE');
      expect(text, name).not.toContain('envOverrideNote');
    }
    expect(api).not.toContain('caller_keep_alive');
  });
});

describe('Preferences field: Keep loaded', () => {
  it('load and save go to the real commands with the list of VCO model ids', async () => {
    const d = recordingInvoke(kept);
    expect(await loadKeepLoaded(d)).toEqual(kept);
    await saveKeepLoaded(d, ['qwen3.5:9b']);
    await saveKeepLoaded(d, []);
    expect(d.calls).toEqual([
      ['get_local_models_keep_loaded', undefined],
      ['set_local_models_keep_loaded', { models: ['qwen3.5:9b'] }],
      ['set_local_models_keep_loaded', { models: [] }],
    ]);
  });

  it('a backend refusal reaches the caller (the field shows it)', async () => {
    const invoke = async <T>(): Promise<T> => {
      throw new Error("'snowflake-arctic-embed2:latest' cannot be loaded by the llama.cpp build VCO runs");
    };
    await expect(saveKeepLoaded({ invoke }, ['snowflake-arctic-embed2:latest'])).rejects.toThrow('cannot be loaded');
  });

  it('ticking a model adds it once or removes it', () => {
    expect(toggleKeepLoaded(kept, 'qwen3.5:9b')).toEqual(['qwen3-embedding:0.6b', 'qwen3.5:9b']);
    expect(toggleKeepLoaded(kept, 'qwen3-embedding:0.6b')).toEqual([]);
    expect(toggleKeepLoaded({ models: [] }, 'qwen3.5:9b')).toEqual(['qwen3.5:9b']);
  });

  it('the options are the model table, and one the build cannot load says so', () => {
    const labels = kept.registry.map(keepOptionLabel);
    expect(labels[0]).toContain('qwen3-embedding:0.6b');
    expect(labels[0]).toContain('embedding model');
    expect(labels[1]).toContain('summary model');
    expect(labels[2]).toContain('cannot load it');
  });

  it('the summary names the list, an unreadable row and ids the table dropped', () => {
    expect(keepLoadedSummary(kept)).toBe('Kept loaded until you unload them: qwen3-embedding:0.6b.');
    expect(keepLoadedSummary({ ...kept, models: [] })).toContain('No model is kept loaded');
    expect(keepLoadedSummary({ ...kept, stored_invalid: true })).toContain('could not be read');
    expect(keepLoadedSummary({ ...kept, unknown: ['gone'] })).toContain('ignored: gone.');
  });
});

describe('Services card: helpers and sentences', () => {
  const model: OllamaModelView = {
    name: 'qwen3-embedding-0.6b',
    status: 'loaded',
    holder: 'hub',
    last_use: '2026-11-11T15:00:00Z',
    unload_at: '2026-11-11T15:10:00Z',
    unload_requested: false,
  };

  it('load and unload go to the hub commands', async () => {
    const d = recordingInvoke({ models: [] });
    await loadOllamaModels(d);
    await unloadOllamaModel(d, 'arctic');
    expect(d.calls).toEqual([
      ['ollama_models_status', undefined],
      ['ollama_unload_model', { model: 'arctic' }],
    ]);
  });

  it('memory: the llama.cpp server reports a state, never a fake 0 MB (v0.2.111 L1-H2)', () => {
    expect(memoryLine(model)).toBe('Loaded (size not reported)');
    expect(memoryLine({ ...model, status: 'loading' })).toBe('Loading (size not reported)');
  });

  it('who decides when it goes', () => {
    const now = new Date('2026-11-11T15:05:00Z');
    expect(holderLine(model, now)).toContain('The hub unloads it');
    expect(holderLine(model, now)).toContain('in 5 min');
    expect(holderLine({ ...model, holder: 'busy' }, now)).toContain('request is running');
    const keptLine = holderLine({ ...model, holder: 'keep_loaded', unload_at: null }, now);
    expect(keptLine).toContain('Kept loaded');
    expect(keptLine).not.toContain('unloads it at');
  });

  it('a hub that does not answer says idle unloading is paused (round 3 B1-L2)', () => {
    const line = hubDownLine('connection refused');
    expect(line).toContain('Idle unloading is paused');
    expect(line).toContain('no model is unloaded');
    expect(line).toContain('connection refused');
    // A hub that answered with an error is running (and unloading): only the list failed.
    const answered = hubDownLine('hub returned 500');
    expect(answered).not.toContain('paused');
    expect(answered).toContain('hub returned 500');
  });

  it('the list and the listed models that are not in memory', () => {
    const status: Pick<OllamaModelsStatus, 'keep_loaded' | 'models'> = {
      keep_loaded: ['qwen3-embedding-0.6b', 'qwen3.5-9b', 'jina-embeddings-v2-base-code'],
      models: [{ ...model, name: 'qwen3.5-9b' }],
    };
    expect(notResidentKept(status)).toEqual(['qwen3-embedding-0.6b', 'jina-embeddings-v2-base-code']);
    expect(notResidentKept({ keep_loaded: [], models: [] })).toEqual([]);
  });
});

describe('TS mirrors carry the Rust fields', () => {
  const RUST = loadRust();
  const prefs = RUST.find((f) => f.rel === 'src/commands/local_models_lifetime_prefs.rs')!;
  const hubPath = resolve(here, '../../../src-tauri/vct-hub/src/local_models_lifetime.rs');
  const hub = sourceFile('vct-hub/src/local_models_lifetime.rs', readFileSync(hubPath, 'utf8'), 'rust');
  const ts = sourceFile('local_models_lifetime.ts', readFileSync(resolve(here, 'local_models_lifetime.ts'), 'utf8'), 'ts');

  it.each([
    [prefs, 'OllamaIdleState', 'OllamaIdleState'],
    [prefs, 'KeepLoadedState', 'KeepLoadedState'],
    [hub, 'ModelView', 'OllamaModelView'],
    [hub, 'ModelsStatus', 'OllamaModelsStatus'],
    [hub, 'UnloadEvent', 'OllamaUnloadEvent'],
    [hub, 'LoadEvent', 'KeepLoadFailure'],
    [
      sourceFile(
        'vct-launcher-core/src/services/local_models_keep_loaded.rs',
        readFileSync(resolve(here, '../../../src-tauri/vct-launcher-core/src/services/local_models_keep_loaded.rs'), 'utf8'),
        'rust',
      ),
      'RegistryModel',
      'LocalModelRow',
    ],
  ])('%#: %s', (src, rust, iface) => {
    expect(tsInterfaceFields(ts.text, iface as string).sort()).toEqual(
      rustStructFields((src as { text: string }).text, rust as string).sort(),
    );
  });
});

describe('component + page wiring (AST)', () => {
  const load = (rel: string) =>
    parse(readFileSync(resolve(here, rel), 'utf8'), { modern: true }) as unknown as Node;
  const calls = (root: unknown, name: string) =>
    [...walk(root)].filter((n) => n.type === 'CallExpression' && isIdent(n.callee, name));
  const mounted = (page: Node, name: string) =>
    [...walk(page.fragment)].filter(
      (n) => (n.type === 'Component' || n.type === 'InlineComponent') && n.name === name,
    );

  it('the field loads on mount and saves through the helper', () => {
    const ast = load('../preferences/OllamaIdleUnload.svelte');
    const instance = (ast.instance as Node).content as Node;
    const mounts = calls(instance, 'onMount');
    expect(mounts.length).toBe(1);
    expect(calls(mounts[0], 'loadOllamaIdle').length).toBe(1);
    expect(calls(mounts[0], 'loadKeepLoaded').length).toBe(1);
    expect(calls(instance, 'saveOllamaIdle').length).toBe(1);
    expect(calls(instance, 'saveKeepLoaded').length).toBe(1);
    expect(calls(instance, 'toggleKeepLoaded').length).toBe(1);
    expect(calls(instance, 'keepLoadedSummary').length + calls(ast.fragment, 'keepLoadedSummary').length).toBe(1);
    // The dropdown offers the presets; "Use the default" saves null.
    expect(mounted(ast, 'Dropdown').length).toBe(1);
    const fragmentCalls = calls(ast.fragment, 'save');
    expect(fragmentCalls.some((c) => (c.arguments as Node[])[0]?.type === 'Literal')).toBe(true);
    // The list is drawn from the model table the state carries, one checkbox per row.
    expect(calls(ast.fragment, 'keepOptionLabel').length).toBe(1);
    expect(calls(ast.fragment, 'tick').length).toBeGreaterThanOrEqual(1);
  });

  it('the card loads, polls and unloads through the helpers', () => {
    const ast = load('../components/OllamaModelsCard.svelte');
    const instance = (ast.instance as Node).content as Node;
    expect(calls(instance, 'loadOllamaModels').length).toBe(1);
    expect(calls(instance, 'unloadOllamaModel').length).toBe(1);
    expect(calls(instance, 'pollWhileActive').length).toBe(1);
    expect(calls(ast.fragment, 'unload').length).toBe(1);
    expect(calls(ast.fragment, 'holderLine').length).toBe(1);
    expect(calls(ast.fragment, 'memoryLine').length).toBe(1);
    // A hub that does not answer: the card says unloading is paused.
    expect(calls(ast.fragment, 'hubDownLine').length).toBe(1);
    // The Keep loaded list, the listed models that are not in memory, and
    // the ones the server could not load.
    expect(calls(ast.fragment, 'notResidentKept').length).toBeGreaterThanOrEqual(1);
    const cardText = readFileSync(resolve(here, '../components/OllamaModelsCard.svelte'), 'utf8');
    expect(cardText).toContain('status.keep_loaded');
    expect(cardText).toContain('status.recent_load_failures');
  });

  it('Preferences mounts the field and Services mounts the card', () => {
    expect(mounted(load('../../routes/preferences/+page.svelte'), 'OllamaIdleUnload').length).toBe(1);
    expect(mounted(load('../../routes/services/+page.svelte'), 'OllamaModelsCard').length).toBe(1);
  });
});
