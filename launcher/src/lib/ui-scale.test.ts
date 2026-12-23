// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from 'vitest';
import { logicalWidth, uiScaleForWidth, UI_SCALE_STEPS } from './ui-scale';

describe('uiScaleForWidth (approved steps)', () => {
  it.each([
    [1366, 1],
    [1899, 1],
    [1900, 1.1],
    [1920, 1.1],
    [2399, 1.1],
    [2400, 1.15],
    [2560, 1.15],
    [3199, 1.15],
    [3200, 1.2],
    [3840, 1.2],
    [4399, 1.2],
    [4400, 1.6],
    [5599, 1.6],
    [5600, 2],
    [7680, 2],
  ])('%i px → %f', (w, z) => {
    expect(uiScaleForWidth(w)).toBe(z);
  });

  it('invalid widths fall back to 1', () => {
    for (const w of [0, -1, Number.NaN, Number.POSITIVE_INFINITY]) expect(uiScaleForWidth(w)).toBe(1);
  });

  it('steps are ordered widest first with growing zoom', () => {
    for (let i = 1; i < UI_SCALE_STEPS.length; i++) {
      expect(UI_SCALE_STEPS[i][0]).toBeLessThan(UI_SCALE_STEPS[i - 1][0]);
      expect(UI_SCALE_STEPS[i][1]).toBeLessThan(UI_SCALE_STEPS[i - 1][1]);
    }
  });
});

describe('logicalWidth', () => {
  it('divides the physical width by the OS scale', () => {
    expect(logicalWidth(3840, 1)).toBe(3840);
    expect(logicalWidth(3840, 2)).toBe(1920);
    expect(logicalWidth(2880, 1.5)).toBe(1920);
  });
  it('rejects unusable numbers', () => {
    expect(logicalWidth(0, 1)).toBeNull();
    expect(logicalWidth(3840, 0)).toBeNull();
    expect(logicalWidth(Number.NaN, 1)).toBeNull();
    expect(logicalWidth(3840, Number.NaN)).toBeNull();
  });
});
