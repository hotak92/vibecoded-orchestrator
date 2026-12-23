// SPDX-License-Identifier: AGPL-3.0-or-later
// Review S4: the top bar needs ~1300 px in full while the window opens at
// 1200 and may shrink to 900. It keeps one row and sheds width in steps;
// this pins the steps and that every shortened control keeps its full name
// for screen readers. The rendered proof is the 900 / 1200 / 1280 px
// screenshots in the fix report.
import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const read = (rel: string) => readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8');
const bar = read('./MenuBar.svelte');
const open = read('./OpenProjectButton.svelte');
const upd = read('./UpdateStatusControl.svelte');

function mediaBlock(src: string, width: number): string {
  const i = src.indexOf(`@media (max-width: ${width}px) {`);
  expect(i, `@media (max-width: ${width}px)`).toBeGreaterThan(-1);
  return src.slice(i, src.indexOf('\n  }\n', i));
}

describe('MenuBar on narrow windows', () => {
  it('drops the chip, then the brand text, then the long labels, then the Open text', () => {
    expect(mediaBlock(bar, 1380)).toContain('.orch-chip');
    expect(mediaBlock(bar, 1320)).toContain('.brand-text');
    expect(mediaBlock(bar, 1180)).toMatch(/\.label-long \{\s*display: none;/);
    expect(mediaBlock(bar, 1000)).toContain(':global(.open-label)');
  });
  it('shortened controls keep their full accessible name', () => {
    expect(bar).toContain('aria-label="Advanced settings"');
    expect(bar).toContain("aria-label={tier === 'free' ? 'Activate license' : undefined}");
    expect(open).toContain('aria-label={launchLabel(launchState)}');
    expect(open).toContain('<span class="open-label">');
    expect(upd).toContain("aria-label={upd.checking ? 'Checking…' : 'Up to date'}");
    expect(mediaBlock(upd, 1180)).toContain('.label-long');
  });
});
