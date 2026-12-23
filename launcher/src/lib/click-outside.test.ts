// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { isOutsideClick } from './click-outside';

const wrapper = { id: 'wrap' } as unknown as Element;
const other = { id: 'other' } as unknown as Element;
const ev = (path: unknown[]) => ({ composedPath: () => path as EventTarget[] });

describe('isOutsideClick', () => {
  it('is inside when the wrapper is on the composed path', () => {
    expect(isOutsideClick(ev([other, wrapper]), wrapper)).toBe(false);
  });
  it('is outside when the wrapper is not on the path', () => {
    expect(isOutsideClick(ev([other]), wrapper)).toBe(true);
  });
  it('never closes when the wrapper is not mounted', () => {
    expect(isOutsideClick(ev([other]), null)).toBe(false);
    expect(isOutsideClick(ev([other]), undefined)).toBe(false);
  });
});
