// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { chooseScope, resolveScope, scopeSubject } from './scope';

describe('scope rule', () => {
  it('opens on the selected project', () => {
    expect(resolveScope(null, 'a')).toBe('project');
  });

  it('shows all projects when none is selected, whatever was chosen', () => {
    expect(resolveScope(null, null)).toBe('all');
    expect(resolveScope({ projectId: 'a', scope: 'project' }, undefined)).toBe('all');
    expect(chooseScope('project', null)).toBeNull();
  });

  it('keeps the choice while the same project is selected', () => {
    expect(resolveScope(chooseScope('all', 'a'), 'a')).toBe('all');
    expect(resolveScope(chooseScope('project', 'a'), 'a')).toBe('project');
  });

  it('goes to the new project when another one is selected', () => {
    expect(resolveScope(chooseScope('all', 'a'), 'b')).toBe('project');
  });

  it('names the subject of the title', () => {
    expect(scopeSubject('project', 'my-shop')).toBe('my-shop');
    expect(scopeSubject('all', 'my-shop')).toBe('all projects');
    expect(scopeSubject('project', null)).toBe('all projects');
  });
});
