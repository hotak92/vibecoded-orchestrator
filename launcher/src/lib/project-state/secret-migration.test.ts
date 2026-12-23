// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// v0.2.113 (A-083): a failed `.env` migration printed an install.py command
// that migrates no secret, and hid the real error behind "Tauri command
// unavailable". The text is tested here; that SecretsTab shows it is checked
// on the compiled AST (no component runner in this vitest setup).

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { parse } from 'svelte/compiler';
import { migrationFailureText } from './secret-migration';

const SOURCE = readFileSync(
  resolve(dirname(fileURLToPath(import.meta.url)), 'SecretsTab.svelte'),
  'utf8',
);

function* walk(node: unknown): Generator<Record<string, unknown>> {
  if (node === null || typeof node !== 'object') return;
  if (Array.isArray(node)) {
    for (const child of node) yield* walk(child);
    return;
  }
  const obj = node as Record<string, unknown>;
  if (typeof obj.type === 'string') yield obj;
  for (const [k, v] of Object.entries(obj)) if (k !== 'parent' && k !== 'loc') yield* walk(v);
}

describe('migrationFailureText', () => {
  it('shows the real error and a remedy that exists', () => {
    for (const e of [new Error('read /p/.env: Permission denied'), 'read /p/.env: Permission denied']) {
      const text = migrationFailureText(e);
      expect(text.startsWith('read /p/.env: Permission denied. ')).toBe(true);
      // The two buttons it names are the tab's own.
      for (const label of ['Migrate from .env', 'Open secrets panel']) {
        expect(text).toContain(`"${label}"`);
        expect(SOURCE).toContain(label);
      }
      expect(text).not.toContain('install.py');
    }
  });

  it('never ends up empty', () => {
    expect(migrationFailureText('')).toContain('unknown error');
  });
});

describe('SecretsTab wiring', () => {
  const nodes = [...walk(parse(SOURCE, { modern: true }))];
  it('the catch of the migration calls migrationFailureText', () => {
    const fn = nodes.find(
      (n) =>
        n.type === 'FunctionDeclaration' &&
        (n.id as Record<string, unknown> | undefined)?.name === 'migrateFromDotEnv',
    );
    const handler = [...walk(fn)].find((n) => n.type === 'CatchClause');
    const calls = [...walk(handler)].filter(
      (n) =>
        n.type === 'CallExpression' &&
        (n.callee as Record<string, unknown>).name === 'migrationFailureText',
    );
    expect(calls).toHaveLength(1);
  });
  it('names no install.py command anywhere', () => {
    expect(SOURCE).not.toContain('--apply-deferred');
  });
});
