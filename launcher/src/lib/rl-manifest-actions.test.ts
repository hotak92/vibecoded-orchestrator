// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// Round-3 review B4-M3: the RL manifest's Global Model buttons. Before the
// fix, "Shipped weights + offline pass on top" was a chained action whose
// FIRST step reset the project's model (POST /reset strategy=bundled) and
// whose second (/global/retrain) always answered 409, so a click destroyed
// the model and then failed; "Offline training pass on current model"
// always answered 409. The owner's product shape (2026-12-13: keep the
// distributed global model, train it from your own projects, or tune per
// project) makes /global/retrain the "train it from your own projects"
// choice, and the shipped-weights variant is ONE request
// (`base: "bundled"`) that is refused before any change when nothing ships.

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

type Json = Record<string, unknown>;

const manifest = JSON.parse(
  readFileSync(
    fileURLToPath(new URL('../../../claude_mcp_servers/rl_reranker/vct-module.json', import.meta.url)),
    'utf8',
  ),
) as Json;

function* walk(o: unknown): Generator<Json> {
  if (Array.isArray(o)) {
    for (const v of o) yield* walk(v);
  } else if (o && typeof o === 'object') {
    yield o as Json;
    for (const v of Object.values(o as Json)) yield* walk(v);
  }
}

const controls = [...walk(manifest)].filter((o) => o.kind === 'button' && typeof o.id === 'string');
const byId = (id: string) => {
  const c = controls.find((o) => o.id === id);
  expect(c, id).toBeDefined();
  return c as Json;
};

/** An HTTP step that replaces a model (the destructive half of a chain). */
const isDestructive = (step: Json) =>
  step.kind === 'http' && step.method === 'POST' && step.path === '/reset';

describe('RL manifest: no button destroys a model and then fails', () => {
  it('no chained action runs a model reset before a later step', () => {
    for (const o of walk(manifest)) {
      if (o.kind !== 'chained_action') continue;
      const steps = (o.steps as Json[]) ?? [];
      steps.slice(0, -1).forEach((s, i) => {
        expect(isDestructive(s), `chained step ${i} resets a model before another step`).toBe(false);
      });
    }
  });

  it('"Shipped weights + offline pass on top" is one global-retrain request on the shipped base', () => {
    const action = byId('download_default_and_specialize').action as Json;
    expect(action.kind).toBe('http');
    expect(action.method).toBe('POST');
    expect(action.path).toBe('/global/retrain');
    expect((action.body as Json).base).toBe('bundled');
    expect((action.body as Json).mode).toBe('offline');
    expect((action.polling as Json).endpoint).toBe('/finetune_status');
  });

  it('"Offline training pass on current model" trains the current global model', () => {
    const action = byId('offline_pass_on_current').action as Json;
    expect(action.kind).toBe('http');
    expect(action.path).toBe('/global/retrain');
    expect((action.body as Json).base ?? 'current').toBe('current');
  });

  it('no tooltip still promises a refusal the server no longer gives', () => {
    for (const id of ['download_default_and_specialize', 'offline_pass_on_current']) {
      expect(String(byId(id).tooltip)).not.toMatch(/Refused until data from at least 3 users/);
    }
  });
});
