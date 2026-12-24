// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// Wiring pins for the onboarding wizard's install progress. The folds are
// tested in `$lib/install-progress-lines.test.ts`; this file pins that the
// wizard RENDERS them while installing, and that the backend half exists:
// the first install runs through the streaming install.py runner (parsed /
// read from source — `vitest.config.ts` has no component runner).

import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'svelte/compiler';
import { describe, expect, it } from 'vitest';

type Node = Record<string, unknown>;
const here = dirname(fileURLToPath(import.meta.url));
const SRC = readFileSync(resolve(here, 'OnboardingWizard.svelte'), 'utf8');
const WIZARD = parse(SRC, { modern: true }) as unknown as Node;
const INSTALLER_RS = readFileSync(
  resolve(here, '../../../src-tauri/src/commands/installer.rs'),
  'utf8',
);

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

describe('OnboardingWizard: install progress', () => {
  const lines = [...walk(WIZARD.fragment)].find(
    (n) => n.type === 'Component' && n.name === 'ProgressLines',
  );
  const attr = (name: string) =>
    JSON.stringify((lines?.attributes as Node[] | undefined)?.find((a) => a.name === name) ?? null);

  it('renders the step, the live detail, the step clock and the install percentage', () => {
    expect(lines, '<ProgressLines> in the wizard').toBeDefined();
    expect(attr('line1')).toContain('"line1"');
    expect(attr('line2')).toContain('"line2"');
    expect(attr('startedAtMs')).toContain('"stepStartedAtMs"');
    expect(attr('done')).toContain('"installPct"');
    expect(attr('total')).toContain('"installPct"');
  });

  it('shows it only while installing, and starts each attempt from a clean snapshot', () => {
    const block = [...walk(WIZARD.fragment)].find(
      (n) =>
        n.type === 'IfBlock' &&
        (n.test as Node | undefined)?.type === 'Identifier' &&
        (n.test as Node).name === 'installing' &&
        [...walk(n.consequent)].some((c) => c.type === 'Component' && c.name === 'ProgressLines'),
    );
    expect(block, '{#if installing} around <ProgressLines>').toBeDefined();
    const run = SRC.slice(SRC.indexOf('installing = true;\n    installError = null;'));
    expect(run.indexOf('orchestrator.resetProgress();')).toBeGreaterThan(0);
    expect(run.indexOf('orchestrator.resetProgress();')).toBeLessThan(
      run.indexOf("await invoke('install_orchestrator'"),
    );
  });

  it('the first install runs install.py through the streaming runner, not a second spawn', () => {
    const start = INSTALLER_RS.indexOf('pub async fn install_orchestrator(');
    const end = INSTALLER_RS.indexOf('\n}\n', start);
    const body = INSTALLER_RS.slice(start, end);
    expect(body).toContain('crate::commands::update_pipeline::run_install_py(');
    expect(body).toContain('InstallPyMode::first_install(&install_args)');
    expect(body).toContain('Some(&window)');
    // No direct install.py spawn is left in the command.
    expect(body).not.toContain('install_py_command(');
  });
});
