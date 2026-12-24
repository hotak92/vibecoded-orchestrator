// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// Wiring pins for the update overlay's two progress lines: the fold is
// tested in `$lib/install-progress-lines.test.ts`; this file pins that the
// markup RENDERS it (parsed with the Svelte compiler — a name in a comment
// does not satisfy it; `vitest.config.ts` has no component runner).

import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'svelte/compiler';
import { describe, expect, it } from 'vitest';

type Node = Record<string, unknown>;
const here = dirname(fileURLToPath(import.meta.url));
const MODAL = parse(readFileSync(resolve(here, 'OrchestratorUpdateProgressModal.svelte'), 'utf8'), {
  modern: true,
}) as unknown as Node;

function* walk(node: unknown): Generator<Node> {
  if (node === null || typeof node !== 'object') return;
  if (Array.isArray(node)) {
    for (const child of node) yield* walk(child);
    return;
  }
  const obj = node as Node;
  if (typeof obj.type === 'string') yield obj;
  for (const [k, v] of Object.entries(obj)) {
    if (k === 'parent' || k === 'loc') continue;
    yield* walk(v);
  }
}

describe('OrchestratorUpdateProgressModal: two progress lines', () => {
  const lines = [...walk(MODAL.fragment)].find(
    (n) => n.type === 'Component' && n.name === 'ProgressLines',
  );
  const attr = (name: string) =>
    JSON.stringify((lines?.attributes as Node[] | undefined)?.find((a) => a.name === name) ?? null);

  it('renders the step, the live detail and the step start time from the store fold', () => {
    expect(lines, '<ProgressLines> in the modal').toBeDefined();
    expect(attr('line1')).toContain('"line1"');
    expect(attr('line2')).toContain('"line2"');
    expect(attr('startedAtMs')).toContain('"stepStartedAtMs"');
  });

  it('gives ProgressLines no total: the only bar is the update percentage, moved by numbered steps', () => {
    expect(attr('total')).toBe('null');
    expect(attr('done')).toBe('null');
  });
});
