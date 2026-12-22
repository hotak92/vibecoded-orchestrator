// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// The two progress lines of a volume migration (Preferences → Volume
// location), folded from `volumes://migrate-progress` events
// (`src-tauri/src/commands/storage_ux.rs`, `MigrateProgress`).
//
// The backend names the step (`message`), says where a copy is writing
// (`detail`) and — inside a volume's copy, when the source could be
// measured — how many bytes of the volume's size have landed. This fold
// keeps those and adds the one thing the events do not carry: when the
// current step began. Pure.

export type MigratePhase =
  | 'stopping_containers'
  | {
      copying_volume: {
        volume_role: string;
        index: number;
        total: number;
        /** Bytes at the destination / the volume's size; absent when unknown. */
        bytes_done?: number | null;
        bytes_total?: number | null;
      };
    }
  | 'writing_override'
  | 'starting_containers'
  | 'waiting_for_health'
  | 'removing_legacy_volumes'
  | 'done'
  | { rolling_back: { reason: string } };

export interface MigratePhaseEvent {
  phase: MigratePhase;
  /** The step (line 1). */
  message: string;
  /** What the step is doing now (line 2). */
  detail?: string | null;
}

export interface MigrationView {
  line1: string;
  line2: string | null;
  done: number | null;
  /** A real total (the volume's measured size), or null: no bar. */
  total: number | null;
  /** Unix ms the step identified by `stepKey` began. */
  startedAtMs: number;
  /** Which step this is: a phase name, or `copy:<index>` for one volume. */
  stepKey: string;
}

/** A step keeps its clock across its own progress events; a new one restarts it. */
export function stepKeyOf(phase: MigratePhase): string {
  if (typeof phase === 'string') return phase;
  if ('copying_volume' in phase) return `copy:${phase.copying_volume.index}`;
  return 'rolling_back';
}

export function foldMigration(
  view: MigrationView | null,
  event: MigratePhaseEvent,
  nowMs: number,
): MigrationView {
  const stepKey = stepKeyOf(event.phase);
  let done: number | null = null;
  let total: number | null = null;
  if (typeof event.phase === 'object' && 'copying_volume' in event.phase) {
    const copy = event.phase.copying_volume;
    if (typeof copy.bytes_total === 'number' && copy.bytes_total > 0) {
      total = copy.bytes_total;
      done = Math.min(Math.max(copy.bytes_done ?? 0, 0), total);
    }
  }
  return {
    line1: event.message,
    line2: (event.detail ?? '').trim() || null,
    done,
    total,
    startedAtMs: view && view.stepKey === stepKey ? view.startedAtMs : nowMs,
    stepKey,
  };
}
