// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// Structural wiring for the post-orchestrator-update prompt (no component
// runner in this vitest config; the rules themselves are pinned in
// `post-update-projects.test.ts`): it is mounted once in the layout, it reuses
// the ONE Update-all modal with the chosen subset, and a run finished from it
// re-takes the Projects page census.

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { parse } from 'svelte/compiler';
import { walk, isIdent } from './test-support/wiring-ast';

type Node = Record<string, unknown>;

const here = dirname(fileURLToPath(import.meta.url));

function load(rel: string): Node {
  const src = readFileSync(resolve(here, rel), 'utf8');
  return parse(src, { modern: true }) as unknown as Node;
}

const LAYOUT = load('../routes/+layout.svelte');
const PROMPT = load('components/PostUpdateProjectsPrompt.svelte');
const MODAL = load('components/UpdateAllProjectsModal.svelte');
const PAGE = load('../routes/projects/+page.svelte');

function components(ast: Node, name: string): Node[] {
  return [...walk(ast.fragment)].filter((n) => n.type === 'Component' && n.name === name);
}

function attr(el: Node, name: string): Node | undefined {
  return (el.attributes as Node[]).find(
    (a) => (a.type === 'Attribute' || a.type === 'BindDirective') && a.name === name,
  );
}

function attrExpr(el: Node, name: string): Node | undefined {
  const a = attr(el, name);
  if (!a) return undefined;
  if (a.type === 'BindDirective') return a.expression as Node;
  const v = a.value as Node | Node[] | true;
  if (v === true) return undefined;
  const tag = Array.isArray(v) ? v.find((x) => x.type === 'ExpressionTag') : v;
  return tag?.type === 'ExpressionTag' ? (tag.expression as Node) : undefined;
}

describe('post-update prompt wiring', () => {
  it('is mounted exactly once, in the layout', () => {
    expect(components(LAYOUT, 'PostUpdateProjectsPrompt').length).toBe(1);
  });

  it('reuses UpdateAllProjectsModal with the chosen ids, auto-started, reporting back', () => {
    const modals = components(PROMPT, 'UpdateAllProjectsModal');
    expect(modals.length).toBe(1);
    const m = modals[0];
    expect(isIdent(attrExpr(m, 'projectIds'), 'updateIds')).toBe(true);
    expect(attr(m, 'autoStart')).toBeTruthy();
    expect(isIdent(attrExpr(m, 'onFinished'), 'noteExternalUpdateAllFinished')).toBe(true);
    // No second update path: the prompt never invokes the update command.
    const invokes = [...walk((PROMPT.instance as Node).content)].filter(
      (n) =>
        n.type === 'CallExpression' &&
        isIdent(n.callee, 'invoke') &&
        ((n.arguments as Node[])[0] as Node | undefined)?.value === 'update_all_projects',
    );
    expect(invokes.length).toBe(0);
  });

  it('the modal forwards projectIds as project_ids to the store call', () => {
    const calls = [...walk((MODAL.instance as Node).content)].filter(
      (n) =>
        n.type === 'CallExpression' &&
        (n.callee as Node).type === 'MemberExpression' &&
        isIdent((n.callee as Node).object, 'projects') &&
        isIdent((n.callee as Node).property, 'updateAll'),
    );
    expect(calls.length).toBe(1);
    const keys = [...walk(calls[0])]
      .filter((n) => n.type === 'Property')
      .map((p) => ((p.key as Node).name as string) ?? null);
    expect(keys).toContain('project_ids');
  });

  it("the Projects page keeps its own modal unchanged (no subset, no autoStart)", () => {
    const m = components(PAGE, 'UpdateAllProjectsModal');
    expect(m.length).toBe(1);
    expect(attr(m[0], 'projectIds')).toBeUndefined();
    expect(attr(m[0], 'autoStart')).toBeUndefined();
  });

  it('the Projects page re-takes its census when an external run finishes', () => {
    const script = (PAGE.instance as Node).content;
    const subscribes = [...walk(script)].some(
      (n) => n.type === 'Identifier' && n.name === '$externalUpdateAllRuns',
    );
    expect(subscribes).toBe(true);
  });
});
