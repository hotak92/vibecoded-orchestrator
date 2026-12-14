// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Owner 2026-12-14: the HOME page shows subscription usage again. The GUI
// redesign of 2026-12-05 (414928ab) moved `SubscriptionUsageCard` to
// Preferences only; it is back on Home, rendered unconditionally by the page
// (the card hides itself where the gateway is not running), and Preferences
// keeps its own. Parsed with the Svelte compiler, so a comment naming the
// card cannot satisfy it.

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { parse } from 'svelte/compiler';
import { walk } from './test-support/wiring-ast';

const here = dirname(fileURLToPath(import.meta.url));
type Node = Record<string, unknown>;

function ast(rel: string): Node {
  const src = readFileSync(resolve(here, rel), 'utf8');
  return parse(src, { modern: true }) as unknown as Node;
}

const HOME = ast('../routes/+page.svelte');
const PREFS = ast('../routes/preferences/+page.svelte');

function imports(root: Node, from: string): string[] {
  return [...walk((root.instance as Node).content)]
    .filter((n) => n.type === 'ImportDeclaration' && (n.source as Node).value === from)
    .flatMap((n) => (n.specifiers as Node[]).map((s) => (s.local as Node).name as string));
}

/** The `<SubscriptionUsageCard>` component nodes of a page, each with the
 *  chain of block nodes above it. */
function cardUses(root: Node): Node[][] {
  const out: Node[][] = [];
  const visit = (node: unknown, chain: Node[]) => {
    if (node === null || typeof node !== 'object') return;
    if (Array.isArray(node)) {
      for (const c of node) visit(c, chain);
      return;
    }
    const n = node as Node;
    if (n.type === 'Component' && n.name === 'SubscriptionUsageCard') out.push(chain);
    const next = typeof n.type === 'string' && n.type.endsWith('Block') ? [...chain, n] : chain;
    for (const [k, v] of Object.entries(n)) {
      if (k !== 'parent' && k !== 'loc') visit(v, next);
    }
  };
  visit(root.fragment, []);
  return out;
}

describe('subscription usage on Home (owner 2026-12-14)', () => {
  it('Home imports the card and renders it once, outside every {#if}/{#each}', () => {
    expect(imports(HOME, '$lib/components/SubscriptionUsageCard.svelte')).toEqual(['SubscriptionUsageCard']);
    const uses = cardUses(HOME);
    expect(uses).toHaveLength(1);
    // Not behind the catalog's loading / empty / filter branches: usage is
    // shown whatever the module catalog says.
    expect(uses[0]).toEqual([]);
  });

  it('Home places it in a .wrap column of the redesign, before the catalog toolbar', () => {
    const src = readFileSync(resolve(here, '../routes/+page.svelte'), 'utf8');
    const markup = src.slice(src.indexOf('</script>'));
    const card = markup.indexOf('<SubscriptionUsageCard');
    expect(card).toBeGreaterThan(0);
    expect(markup.lastIndexOf('class="wrap', card)).toBeGreaterThan(markup.lastIndexOf('</div>', card));
    expect(card).toBeLessThan(markup.indexOf('class="toolbar wrap"'));
  });

  it('Preferences keeps its card', () => {
    expect(imports(PREFS, '$lib/components/SubscriptionUsageCard.svelte')).toEqual(['SubscriptionUsageCard']);
    expect(cardUses(PREFS).length).toBeGreaterThanOrEqual(1);
  });
});
