// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from 'vitest';
import { existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { DARK_INK, LIGHT_INK, contrastRatio, inkOn, mascotFor, relativeLuminance } from './mascots';

const STATIC = fileURLToPath(new URL('../../static', import.meta.url));

describe('mascotFor', () => {
  it('maps catalog ids to their picture and accent', () => {
    expect(mascotFor('orchestrator')).toEqual({ image: '/mascot/orchestrator.webp', accent: '#00BFA6' });
    expect(mascotFor('vct-launcher')).toEqual({ image: '/mascot/launcher.webp', accent: '#7B5FFF' });
    expect(mascotFor('knowledge-graph')?.accent).toBe('#FF4FA0');
    expect(mascotFor('code-graph')?.accent).toBe('#4FA8FF');
  });

  it('shows the RL reranker as the "search" mascot under both ids', () => {
    expect(mascotFor('vct-rl-reranker')).toEqual({ image: '/mascot/search.webp', accent: '#FFC857' });
    expect(mascotFor('rl-reranker')?.image).toBe('/mascot/search.webp');
  });

  it('maps store ids and page keys', () => {
    expect(mascotFor('mao')?.accent).toBe('#7ED957');
    expect(mascotFor('transcrypt')?.accent).toBe('#FF7A59');
    expect(mascotFor('vct-coordination')?.image).toBe('/mascot/coordination.webp');
    expect(mascotFor('store')?.accent).toBe('#C084FC');
    expect(mascotFor('secrets')?.accent).toBe('#E8B923');
    expect(mascotFor('projects')?.accent).toBe('#6C7BFF');
  });

  it('returns null for an unknown id (neutral fallback, no invented art)', () => {
    expect(mascotFor('vct-future-paid')).toBeNull();
    expect(mascotFor('')).toBeNull();
    expect(mascotFor(null)).toBeNull();
    expect(mascotFor(undefined)).toBeNull();
    expect(mascotFor('toString')).toBeNull();
  });

  it('every mapped picture exists in static/mascot', () => {
    const ids = ['orchestrator', 'vct-launcher', 'vct-rl-reranker', 'knowledge-graph', 'code-graph', 'mao', 'transcrypt', 'vct-coordination', 'secrets', 'projects', 'store'];
    for (const id of ids) {
      const m = mascotFor(id);
      expect(m, id).not.toBeNull();
      expect(existsSync(`${STATIC}${m!.image}`), m!.image).toBe(true);
    }
  });
});

describe('inkOn: readable text on a filled accent button', () => {
  it('computes WCAG luminance and contrast', () => {
    expect(relativeLuminance('#000000')).toBe(0);
    expect(relativeLuminance('#ffffff')).toBeCloseTo(1, 5);
    expect(relativeLuminance('nope')).toBeNull();
    expect(contrastRatio('#000000', '#ffffff')).toBeCloseTo(21, 1);
    expect(contrastRatio('bad', '#ffffff')).toBe(1);
  });

  it('uses dark ink on light accents and white ink on dark ones', () => {
    expect(inkOn('#FFC857')).toBe(DARK_INK);
    expect(inkOn('#00BFA6')).toBe(DARK_INK);
    expect(inkOn('#1E1B4B')).toBe(LIGHT_INK);
  });

  it('every mascot accent reaches 4.5:1 with the ink it gets', () => {
    for (const id of ['orchestrator', 'vct-launcher', 'search', 'knowledge-graph', 'code-graph', 'mao', 'transcrypt', 'coordination', 'secrets', 'projects', 'store']) {
      const accent = mascotFor(id)!.accent;
      expect(contrastRatio(accent, inkOn(accent)), id).toBeGreaterThanOrEqual(4.5);
    }
  });
});
