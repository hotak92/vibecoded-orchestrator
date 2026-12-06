// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// The ONE home of "which mascot picture and accent colour belong to which
// tool or page". Home cards, Store cards, the details drawer and the page
// header circles all read it, so a new picture or a colour change is made
// here once.
//
// Pictures live in `launcher/static/mascot/<file>.webp` (served as
// `/mascot/<file>.webp`). An id with no entry here gets `null`: the caller
// draws a neutral circle, never invented art.

export interface Mascot {
  /** Public URL of the picture. */
  image: string;
  /** Accent colour (hex) for the ring, glow, card top border and main button. */
  accent: string;
}

/** Picture file (without extension) and accent, keyed by picture name. */
const MASCOTS: Readonly<Record<string, { file: string; accent: string }>> = {
  orchestrator: { file: 'orchestrator', accent: '#00BFA6' },
  launcher: { file: 'launcher', accent: '#7B5FFF' },
  search: { file: 'search', accent: '#FFC857' },
  'knowledge-graph': { file: 'knowledge-graph', accent: '#FF4FA0' },
  'code-graph': { file: 'code-graph', accent: '#4FA8FF' },
  mao: { file: 'mao', accent: '#7ED957' },
  transcrypt: { file: 'transcrypt', accent: '#FF7A59' },
  coordination: { file: 'coordination', accent: '#4FE3E3' },
  secrets: { file: 'secrets', accent: '#E8B923' },
  projects: { file: 'projects', accent: '#6C7BFF' },
  store: { file: 'store', accent: '#C084FC' },
};

/** Catalog / store ids whose picture has a different name. */
const ALIASES: Readonly<Record<string, string>> = {
  'vct-launcher': 'launcher',
  // The RL reranker is shown to users as "Smarter search".
  'vct-rl-reranker': 'search',
  'rl-reranker': 'search',
  'vct-coordination': 'coordination',
};

/** Mascot for a catalog id, store id or page key; `null` when there is none. */
export function mascotFor(id: string | null | undefined): Mascot | null {
  if (!id) return null;
  const key = ALIASES[id] ?? id;
  const m = Object.prototype.hasOwnProperty.call(MASCOTS, key) ? MASCOTS[key] : undefined;
  return m ? { image: `/mascot/${m.file}.webp`, accent: m.accent } : null;
}

/** Brand teal: the main-button colour of a card that has no mascot. */
export const DEFAULT_ACCENT = '#00BFA6';

/** Dark ink used on light accents (the app background). */
export const DARK_INK = '#050B1F';
export const LIGHT_INK = '#FFFFFF';

function channel(c: number): number {
  const s = c / 255;
  return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
}

/** WCAG relative luminance of a `#rrggbb` colour; `null` if it can't be parsed. */
export function relativeLuminance(hex: string): number | null {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex.trim());
  if (!m) return null;
  const n = parseInt(m[1], 16);
  return 0.2126 * channel((n >> 16) & 255) + 0.7152 * channel((n >> 8) & 255) + 0.0722 * channel(n & 255);
}

/** WCAG contrast ratio between two `#rrggbb` colours (1 when unparseable). */
export function contrastRatio(a: string, b: string): number {
  const la = relativeLuminance(a);
  const lb = relativeLuminance(b);
  if (la === null || lb === null) return 1;
  const [hi, lo] = la > lb ? [la, lb] : [lb, la];
  return (hi + 0.05) / (lo + 0.05);
}

/** Text colour for a button filled with `accent`: whichever of dark / white
 *  reads better (higher WCAG contrast). */
export function inkOn(accent: string): string {
  return contrastRatio(accent, DARK_INK) >= contrastRatio(accent, LIGHT_INK) ? DARK_INK : LIGHT_INK;
}
