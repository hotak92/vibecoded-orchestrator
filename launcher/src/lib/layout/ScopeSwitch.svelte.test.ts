// SPDX-License-Identifier: AGPL-3.0-or-later
// @vitest-environment jsdom

import { describe, it, expect, afterEach, vi } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import ScopeSwitch from './ScopeSwitch.svelte';
import type { Scope } from '$lib/scope';

let app: ReturnType<typeof mount> | null = null;

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
});

function render(props: {
  project: { id: string; name: string } | null;
  total?: number | null;
  value: Scope;
}) {
  const onchange = vi.fn();
  app = mount(ScopeSwitch, { target: document.body, props: { ...props, onchange } });
  flushSync();
  const btn = (s: Scope) => document.querySelector<HTMLButtonElement>(`[data-scope="${s}"]`)!;
  return { onchange, btn };
}

describe('ScopeSwitch', () => {
  const project = { id: 'p1', name: 'my-shop' };

  it('names the project and marks the scope on screen', () => {
    const { btn } = render({ project, total: 3, value: 'project' });
    expect(btn('project').textContent).toContain('This project: my-shop');
    expect(btn('project').getAttribute('aria-pressed')).toBe('true');
    expect(btn('all').textContent).toContain('All projects (3)');
    expect(btn('all').getAttribute('aria-pressed')).toBe('false');
  });

  it('reports a change only when the other scope is clicked', () => {
    const { btn, onchange } = render({ project, value: 'project' });
    btn('project').click();
    expect(onchange).not.toHaveBeenCalled();
    btn('all').click();
    expect(onchange).toHaveBeenCalledExactlyOnceWith('all');
  });

  it('cannot pick a project when none is selected', () => {
    const { btn } = render({ project: null, value: 'all' });
    expect(btn('project').disabled).toBe(true);
    expect(btn('project').textContent).toContain('select one in the top bar');
  });
});
