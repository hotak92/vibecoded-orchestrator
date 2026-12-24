// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

import { beforeEach, describe, expect, it } from 'vitest';
import { get } from 'svelte/store';
import { EMPTY_SNAPSHOT, type Activity, type ActivitySnapshot } from './activity';
import {
  attachedOutcome,
  chipLabel,
  closeOrphan,
  dismissAction,
  minimizedRuns,
  minimizedRunsNow,
  openRun,
  orphanRun,
  reanalyzeActivityId,
  reanalyzeProjectId,
  registerRun,
  reopenableRun,
  resetMinimizedRunsForTests,
  restoreMounted,
  runIsLive,
  setMinimized,
} from './minimized-runs';

function activity(over: Partial<Activity> = {}): Activity {
  return {
    id: 'update_all',
    kind: 'update_all',
    subject: 'Projects',
    title: 'Update all',
    status: 'running',
    line1: null,
    line2: null,
    done: null,
    total: null,
    queued_at_ms: 0,
    started_at_ms: 0,
    finished_at_ms: null,
    error: null,
    warning: null,
    ...over,
  };
}

function snapshot(over: Partial<ActivitySnapshot>): ActivitySnapshot {
  return { ...EMPTY_SNAPSHOT, ...over };
}

beforeEach(() => resetMinimizedRunsForTests());

describe('dismissAction', () => {
  it('puts a dialog away while its operation runs, and closes it otherwise', () => {
    expect(dismissAction(true)).toBe('minimize');
    expect(dismissAction(false)).toBe('close');
  });
});

describe('which activities have a dialog', () => {
  it('Update all and Re-analyze do; a build, a module install and the orchestrator update do not', () => {
    expect(reopenableRun({ kind: 'update_all' })).toBe(true);
    expect(reopenableRun({ kind: 'code_graph_reanalyze' })).toBe(true);
    for (const kind of ['code_graph_build', 'module_install', 'install_step', 'update_bundle', '']) {
      expect(reopenableRun({ kind })).toBe(false);
    }
  });

  it('a Re-analyze activity id carries its project id', () => {
    expect(reanalyzeActivityId('p-1')).toBe('code_graph_reanalyze:p-1');
    expect(reanalyzeProjectId('code_graph_reanalyze:p-1')).toBe('p-1');
    expect(reanalyzeProjectId('code_graph_reanalyze:a:b')).toBe('a:b');
    expect(reanalyzeProjectId('code_graph_reanalyze:')).toBeNull();
    expect(reanalyzeProjectId('code_graph:p-1')).toBeNull();
    expect(reanalyzeProjectId('update_all')).toBeNull();
  });
});

describe('minimise and reopen', () => {
  it('a minimised dialog is a chip, and opening its run restores it', () => {
    let shown = 0;
    registerRun('update_all', () => (shown += 1));
    setMinimized('update_all', { label: 'Update all', running: true });
    expect(minimizedRunsNow()).toEqual([{ id: 'update_all', label: 'Update all', running: true }]);
    expect(chipLabel(minimizedRunsNow()[0])).toBe('Update all - in progress');

    expect(openRun('update_all')).toBe('restored');
    expect(shown).toBe(1);
    expect(minimizedRunsNow()).toEqual([]);
    expect(get(orphanRun)).toBeNull();
  });

  it('the chip says finished once the run ended while minimised, and still reopens the result', () => {
    let shown = 0;
    registerRun('code_graph_reanalyze:p-1', () => (shown += 1));
    setMinimized('code_graph_reanalyze:p-1', { label: 'Re-analyze MyProject', running: true });
    // The run ends: the dialog updates its chip in place (no second chip).
    setMinimized('code_graph_reanalyze:p-1', { label: 'Re-analyze MyProject', running: false });
    expect(get(minimizedRuns)).toHaveLength(1);
    expect(chipLabel(get(minimizedRuns)[0])).toBe('Re-analyze MyProject - finished');
    expect(restoreMounted('code_graph_reanalyze:p-1')).toBe(true);
    expect(shown).toBe(1);
  });

  it('restoreMounted does nothing, and asks for nothing, when no dialog is mounted', () => {
    expect(restoreMounted('update_all')).toBe(false);
    expect(get(orphanRun)).toBeNull();
  });

  it('opening a run whose dialog is gone asks the layout host for an attached one', () => {
    expect(openRun('update_all')).toBe('orphan');
    expect(get(orphanRun)).toBe('update_all');
    // The host mounts the dialog, which registers itself: the request is served.
    let shown = 0;
    registerRun('update_all', () => (shown += 1));
    expect(get(orphanRun)).toBeNull();
    expect(shown).toBe(0);
    // From now on a click restores that dialog instead of asking again.
    expect(openRun('update_all')).toBe('restored');
    expect(shown).toBe(1);
  });

  it('closing the attached dialog withdraws only its own request', () => {
    openRun('code_graph_reanalyze:p-1');
    closeOrphan('update_all');
    expect(get(orphanRun)).toBe('code_graph_reanalyze:p-1');
    closeOrphan('code_graph_reanalyze:p-1');
    expect(get(orphanRun)).toBeNull();
  });

  it('a dialog that unmounts takes its chip with it, and its run is then an orphan', () => {
    const unregister = registerRun('update_all', () => {});
    setMinimized('update_all', { label: 'Update all', running: true });
    unregister();
    expect(minimizedRunsNow()).toEqual([]);
    expect(openRun('update_all')).toBe('orphan');
  });

  it('an old dialog unmounting does not unregister the one that replaced it', () => {
    let shown = '';
    const unregisterOld = registerRun('update_all', () => (shown = 'old'));
    registerRun('update_all', () => (shown = 'new'));
    setMinimized('update_all', { label: 'Update all', running: true });
    unregisterOld();
    expect(minimizedRunsNow()).toHaveLength(1);
    expect(openRun('update_all')).toBe('restored');
    expect(shown).toBe('new');
  });

  it('two different runs keep their own chips', () => {
    registerRun('update_all', () => {});
    registerRun('code_graph_reanalyze:p-1', () => {});
    setMinimized('update_all', { label: 'Update all', running: true });
    setMinimized('code_graph_reanalyze:p-1', { label: 'Re-analyze MyProject', running: true });
    expect(minimizedRunsNow().map((r) => r.id)).toEqual(['update_all', 'code_graph_reanalyze:p-1']);
    openRun('update_all');
    expect(minimizedRunsNow().map((r) => r.id)).toEqual(['code_graph_reanalyze:p-1']);
  });
});

describe('a dialog attached to a run it did not start', () => {
  it('knows whether the run is live', () => {
    expect(runIsLive('update_all', snapshot({ running: [activity()] }))).toBe(true);
    expect(runIsLive('update_all', snapshot({ queued: [activity({ status: 'queued' })] }))).toBe(true);
    expect(runIsLive('update_all', snapshot({ recent: [activity({ status: 'done' })] }))).toBe(false);
    expect(runIsLive('update_all', EMPTY_SNAPSHOT)).toBe(false);
  });

  it('has no outcome while the run is live', () => {
    expect(attachedOutcome('update_all', snapshot({ running: [activity()] }))).toBeNull();
    // A new run of the same id is live while the previous one is still in Recent.
    expect(
      attachedOutcome(
        'update_all',
        snapshot({ running: [activity()], recent: [activity({ status: 'failed', error: 'old' })] }),
      ),
    ).toBeNull();
  });

  it('reads done, done with a warning, and failed from the recent items', () => {
    expect(
      attachedOutcome('update_all', snapshot({ recent: [activity({ status: 'done' })] })),
    ).toEqual({ status: 'done', note: null });
    expect(
      attachedOutcome(
        'update_all',
        snapshot({ recent: [activity({ status: 'warning', warning: '1 of 3 projects failed: Beta' })] }),
      ),
    ).toEqual({ status: 'warning', note: '1 of 3 projects failed: Beta' });
    expect(
      attachedOutcome(
        'update_all',
        snapshot({ recent: [activity({ status: 'failed', error: 'interrupted' })] }),
      ),
    ).toEqual({ status: 'failed', note: 'interrupted' });
  });

  it('has no outcome for a run the registry no longer lists', () => {
    expect(attachedOutcome('update_all', EMPTY_SNAPSHOT)).toBeNull();
    expect(
      attachedOutcome('update_all', snapshot({ recent: [activity({ id: 'other', status: 'done' })] })),
    ).toBeNull();
  });
});
