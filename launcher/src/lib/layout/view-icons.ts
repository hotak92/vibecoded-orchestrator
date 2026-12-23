// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Icons for the view switcher (owner request 2026-12-04: the familiar
// view icons most apps use, with the name on hover, instead of words).
// Each icon is a list of SVG path `d` strings drawn on a 24x24 grid with a
// 2 px stroke and no fill; drawn for VCO, no third-party icon set.

export type ViewIcon = 'kanban' | 'list' | 'table' | 'timeline' | 'graph' | 'cards';

export const VIEW_ICON_PATHS: Record<ViewIcon, string[]> = {
  // three columns of different heights
  kanban: ['M4 4h4v16H4z', 'M10 4h4v11h-4z', 'M16 4h4v7h-4z'],
  // bullets and lines
  list: ['M9 6h11', 'M9 12h11', 'M9 18h11', 'M4.5 6h.01', 'M4.5 12h.01', 'M4.5 18h.01'],
  // grid with a header row
  table: ['M3 5h18v14H3z', 'M3 10h18', 'M3 15h18', 'M9 5v14'],
  // vertical line with three events
  timeline: ['M6 3v18', 'M6 6h.01', 'M6 12h.01', 'M6 18h.01', 'M10 6h10', 'M10 12h7', 'M10 18h9'],
  // three connected nodes
  graph: ['M6 6m-2 0a2 2 0 1 0 4 0a2 2 0 1 0 -4 0', 'M18 8m-2 0a2 2 0 1 0 4 0a2 2 0 1 0 -4 0', 'M9 18m-2 0a2 2 0 1 0 4 0a2 2 0 1 0 -4 0', 'M8 6.6l8 1', 'M7 8l1.4 8', 'M16.4 9.4l-5.8 7.2'],
  // two by two tiles
  cards: ['M4 4h7v7H4z', 'M13 4h7v7h-7z', 'M4 13h7v7H4z', 'M13 13h7v7h-7z'],
};
