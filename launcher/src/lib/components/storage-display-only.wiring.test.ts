// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// Wiring guard for the v0.2.111 display-only `/models` volume
// (`vco_local_models_data`). The Rust side (`storage_ux`) maps it to the
// `local_models` role and flags it `display_only`; the UI must therefore:
//   - never label it "Other" (Storage card role label), and
//   - never offer the "Use this for <service>" adoption action for it, and
//   - show it in Preferences → Volume location as display-only/non-movable.
// The display-only volume is deliberately OUTSIDE every migrate/adopt/delete
// set; these guards keep the UI from re-introducing an action for it.

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { parse } from 'svelte/compiler';
import { isIdent } from '../test-support/wiring-ast';

type Node = Record<string, unknown>;

const here = dirname(fileURLToPath(import.meta.url));
const CARD_SRC = readFileSync(resolve(here, 'StorageSettingsCard.svelte'), 'utf8');
const PREFS_SRC = readFileSync(
  resolve(here, '../../routes/preferences/+page.svelte'),
  'utf8',
);
const CARD = parse(CARD_SRC, { modern: true }) as unknown as Node;
const PREFS = parse(PREFS_SRC, { modern: true }) as unknown as Node;

/** Every node matching `pred`, with its ancestor chain (nearest last). */
function findWithAncestors(
  root: unknown,
  pred: (n: Node) => boolean,
): { node: Node; ancestors: Node[] }[] {
  const out: { node: Node; ancestors: Node[] }[] = [];
  const visit = (node: unknown, ancestors: Node[]) => {
    if (node === null || typeof node !== 'object') return;
    if (Array.isArray(node)) {
      for (const child of node) visit(child, ancestors);
      return;
    }
    const obj = node as Node;
    const typed = typeof obj.type === 'string';
    if (typed && pred(obj)) out.push({ node: obj, ancestors });
    const next = typed ? [...ancestors, obj] : ancestors;
    for (const [k, v] of Object.entries(obj)) {
      if (k === 'parent' || k === 'loc') continue;
      visit(v, next);
    }
  };
  visit(root, []);
  return out;
}

/** `<vol|v>.display_only` as an expression? */
function isDisplayOnlyMember(n: unknown): boolean {
  const e = n as Node | undefined;
  if (e?.type !== 'MemberExpression') return false;
  return (
    (isIdent(e.object, 'vol') || isIdent(e.object, 'v')) &&
    (isIdent(e.property, 'display_only') ||
      (e.property as Node | undefined)?.value === 'display_only')
  );
}

/** An `{#if …}` / `if (…)` block whose test reads `<vol|v>.display_only`. */
function isDisplayOnlyIf(n: Node): boolean {
  if (n.type !== 'IfBlock' && n.type !== 'IfStatement') return false;
  return isDisplayOnlyMember(n.test);
}

describe('display-only /models volume — Storage card', () => {
  it('parses both the card and the preferences page', () => {
    expect(CARD.fragment).toBeTruthy();
    expect(PREFS.fragment).toBeTruthy();
  });

  it('labels the local_models role "Local model files" — never falls through to Other', () => {
    expect(CARD_SRC).toMatch(
      /case 'local_models':\s*return 'Local model files';/,
    );
  });

  it('the "Use this for <service>" action is gated OFF for a display-only volume', () => {
    // The adoption arm still exists exactly once (the change did not delete
    // the feature for real data volumes)…
    const adopt = findWithAncestors(
      CARD.fragment,
      (n) => n.type === 'CallExpression' && isIdent(n.callee, 'useVolumeForService'),
    );
    expect(adopt.length, 'the Use-this-for action is missing').toBe(1);
    // …and it is reachable only inside the `{:else}` of a `vol.display_only`
    // branch (an `{#if vol.display_only}` must enclose it).
    expect(
      adopt[0].ancestors.some(isDisplayOnlyIf),
      'useVolumeForService is not gated on vol.display_only',
    ).toBe(true);
  });
});

describe('display-only /models volume — Preferences → Volume location', () => {
  it('declares the display_only flag on the volume row type', () => {
    expect(PREFS_SRC).toMatch(/display_only\?: boolean;/);
  });

  it('renders a display-only / non-movable presentation for that row', () => {
    const blocks = findWithAncestors(PREFS, isDisplayOnlyIf);
    expect(
      blocks.length,
      'no {#if v.display_only} block in the Volume location list',
    ).toBeGreaterThanOrEqual(1);
    expect(PREFS_SRC).toMatch(/display only — not movable/);
  });

  it('shows the local_models role under its clear label', () => {
    expect(PREFS_SRC).toContain("v.role === 'local_models'");
    expect(PREFS_SRC).toContain("'Local model files'");
  });
});