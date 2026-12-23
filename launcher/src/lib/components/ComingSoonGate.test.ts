// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Coordination is not released yet: the page says so plainly, except on a
// machine that already has the module. And no launcher text sells a "Pro"
// tier: there is none (owner ruling 2026-11-17).

// @vitest-environment jsdom

import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { createRawSnippet, mount, tick, unmount } from 'svelte';
import { readdirSync, readFileSync } from 'node:fs';
import { join, resolve } from 'node:path';

const isAvailable = vi.fn<() => Promise<boolean>>();
vi.mock('$lib/tauri', () => ({ isTauriRuntime: () => true }));

const { default: Gate } = await import('./ComingSoonGate.svelte');
const children = createRawSnippet(() => ({ render: () => '<p id="page">the page</p>' }));

let app: ReturnType<typeof mount> | null = null;
beforeEach(() => isAvailable.mockReset());
afterEach(() => { if (app) unmount(app); app = null; document.body.innerHTML = ''; });
const open = () => {
  app = mount(Gate, {
    target: document.body,
    props: { feature: 'Team coordination', isAvailable, children },
  });
};
const page = () => document.querySelector('#page');

it('says "coming soon" where the module is not there, without selling a tier', async () => {
  isAvailable.mockResolvedValue(false);
  open();
  await vi.waitFor(() => expect(document.body.textContent).toContain('Team coordination is coming soon'));
  expect(page()).toBeNull();
  expect(document.body.textContent).not.toMatch(/\bPro\b|licen[cs]e|upgrade/i);
});

it('shows the page where it is', async () => {
  isAvailable.mockResolvedValue(true);
  open();
  await vi.waitFor(() => expect(page()).not.toBeNull());
});

it('a failed question is an error with Retry, not "coming soon"', async () => {
  isAvailable.mockRejectedValueOnce(new Error('database is locked')).mockResolvedValue(true);
  open();
  await vi.waitFor(() => expect(document.body.textContent).toContain('database is locked'));
  expect(document.querySelector('[data-testid="coming-soon"]')).toBeNull();
  document.querySelector('button')!.click();
  await tick();
  await vi.waitFor(() => expect(page()).not.toBeNull());
});

it('no launcher page or component mentions a Pro tier', () => {
  const root = resolve(process.cwd(), 'src');
  const files = (readdirSync(root, { recursive: true }) as string[]).filter(
    (f) => /\.(svelte|ts)$/.test(f) && !/\.test\.ts$/.test(f),
  );
  expect(files.length).toBeGreaterThan(200);
  const hits = files.flatMap((f) =>
    readFileSync(join(root, f), 'utf8')
      .split('\n')
      // "Kimi K3.1 Pro" is a model's name.
      .filter((line) => /\bP(ro|RO)\b/.test(line.replace(/K3\.1 Pro/g, '')))
      .map((line) => `${f}: ${line.trim()}`),
  );
  expect(hits).toEqual([]);
});
