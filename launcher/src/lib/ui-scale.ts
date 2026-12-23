// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Large-screen scaling. On a 4K (or wider) desktop at 100% OS scaling the
// launcher's px-sized UI renders tiny, so the whole page is zoomed by a step
// chosen from the window's width in CSS pixels at zoom 1:
//
//   >= 1900 → 1.1   >= 2400 → 1.15   >= 3200 → 1.2   >= 4400 → 1.6   >= 5600 → 2
//
// Mechanism: the webview's NATIVE page zoom (Tauri `Webview.setZoom` → WebView2
// `ZoomFactor` on Windows, `webkit_web_view_set_zoom_level` on Linux), the same
// engine path as a browser's Ctrl/+. It was chosen over CSS `zoom` and
// `transform: scale` because native zoom keeps every coordinate system
// consistent: `100vh`, `vw`-sized modals, `position: fixed` popovers and
// `getBoundingClientRect` all stay in one CSS-pixel space. CSS `zoom` scales
// viewport units differently across engines (Chromium's standardised zoom vs
// WebKit's legacy one) and would need every `100vh` / `92vw` rule compensated;
// `transform` makes the shell a containing block for fixed descendants.
//
// The width is read from the native window (physical size / OS scale factor),
// which page zoom does not change — so applying a zoom can never feed back into
// the next decision. Browser mode (`vite dev`) has no webview to zoom: no-op.

import { tauriAvailable } from '$lib/tauri';

/** Approved steps, widest first: [minimum CSS width at zoom 1, zoom]. */
export const UI_SCALE_STEPS: ReadonlyArray<readonly [number, number]> = [
  [5600, 2],
  [4400, 1.6],
  [3200, 1.2],
  [2400, 1.15],
  [1900, 1.1],
];

/** Zoom for a window `width` CSS px wide at zoom 1. Invalid input → 1. */
export function uiScaleForWidth(width: number): number {
  if (!Number.isFinite(width) || width <= 0) return 1;
  for (const [min, zoom] of UI_SCALE_STEPS) {
    if (width >= min) return zoom;
  }
  return 1;
}

/** Physical window width / OS scale factor → CSS width at zoom 1, or null
 *  when either number is unusable (minimised window, failed IPC). */
export function logicalWidth(physicalWidth: number, osScale: number): number | null {
  if (!Number.isFinite(physicalWidth) || physicalWidth <= 0) return null;
  if (!Number.isFinite(osScale) || osScale <= 0) return null;
  return physicalWidth / osScale;
}

const RESIZE_DEBOUNCE_MS = 150;

/** Applies the step for the current window and re-applies on resize.
 *  Returns the teardown. Best-effort: a failed read or zoom leaves the
 *  current zoom alone and logs once per failure. */
export function startUiScale(): () => void {
  if (!tauriAvailable() || typeof window === 'undefined') return () => {};

  // NaN, not 1: the first pass always sets the zoom, so a webview left zoomed
  // by an earlier mount (dev hot-reload) is corrected even when the step is 1.
  let applied = Number.NaN;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let stopped = false;

  async function apply() {
    try {
      const [{ getCurrentWindow }, { getCurrentWebview }] = await Promise.all([
        import('@tauri-apps/api/window'),
        import('@tauri-apps/api/webview'),
      ]);
      const win = getCurrentWindow();
      const [size, osScale] = await Promise.all([win.innerSize(), win.scaleFactor()]);
      const width = logicalWidth(size.width, osScale);
      if (width === null || stopped) return;
      const next = uiScaleForWidth(width);
      if (next === applied) return;
      await getCurrentWebview().setZoom(next);
      applied = next;
    } catch (e) {
      console.warn('[ui-scale] could not apply the large-screen zoom:', e);
    }
  }

  function onResize() {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => void apply(), RESIZE_DEBOUNCE_MS);
  }

  void apply();
  window.addEventListener('resize', onResize);
  return () => {
    stopped = true;
    if (timer) clearTimeout(timer);
    window.removeEventListener('resize', onResize);
  };
}
