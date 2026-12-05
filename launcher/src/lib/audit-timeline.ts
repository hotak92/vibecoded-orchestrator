// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Pure helpers for the Audit log timeline (approved mockup 2026-12-04):
// sort an audit operation into one family (icon + colour + chip label),
// count events per family for the kind chips, and group events by local
// calendar day for the timeline headings. No DOM, no store: unit-tested in
// audit-timeline.test.ts.

export type AuditFamily =
  | 'project'
  | 'secret'
  | 'module'
  | 'license'
  | 'access'
  | 'toggle'
  | 'graph'
  | 'telemetry'
  | 'system'
  | 'cli'
  | 'other';

export interface AuditFamilyInfo {
  id: AuditFamily;
  label: string;
  icon: string;
  color: string;
}

/** Chip / legend order. `other` last so unknown operations never vanish. */
export const AUDIT_FAMILIES: readonly AuditFamilyInfo[] = [
  { id: 'project', label: 'Projects', icon: '▣', color: '#4FA8FF' },
  { id: 'secret', label: 'Secrets', icon: '🔑', color: '#E8B923' },
  { id: 'module', label: 'Modules', icon: '⬡', color: '#7B5FFF' },
  { id: 'license', label: 'Licenses', icon: '★', color: '#FF4FA0' },
  { id: 'access', label: 'KG / code graph access', icon: '⇄', color: '#00BFA6' },
  { id: 'toggle', label: 'Hooks, agents, skills, MCP', icon: '⚙', color: '#8FA0C8' },
  { id: 'graph', label: 'KG / code graph upkeep', icon: '◎', color: '#5EC8E5' },
  { id: 'telemetry', label: 'Telemetry', icon: '◔', color: '#FFC857' },
  { id: 'system', label: 'Updates and maintenance', icon: '↻', color: '#A0AEC0' },
  { id: 'cli', label: 'CLI calls', icon: '›_', color: '#6F7FB0' },
  { id: 'other', label: 'Other', icon: '•', color: '#64748B' },
];

const BY_ID: Record<AuditFamily, AuditFamilyInfo> = Object.fromEntries(
  AUDIT_FAMILIES.map((f) => [f.id, f]),
) as Record<AuditFamily, AuditFamilyInfo>;

export function familyInfo(id: AuditFamily): AuditFamilyInfo {
  return BY_ID[id];
}

/**
 * Family of one audit `operation` string. Rules are checked in order; the
 * first match wins. Names come from the `db.audit(...)` call sites in
 * `src-tauri/src` (see launcher/docs/AUDIT.md).
 */
export function classifyOperation(operation: string): AuditFamily {
  const op = (operation ?? '').toLowerCase();
  if (op.startsWith('cli.') || op.startsWith('cli_')) return 'cli';
  if (/secret|api_key|pull_token|github_pat/.test(op)) return 'secret';
  if (op.includes('license')) return 'license';
  if (/_access|access_|grant|promote_to_shared|shared_kg_(read|write)_disabled/.test(op)) return 'access';
  if (op.startsWith('telemetry')) return 'telemetry';
  if (op.includes('module')) return 'module';
  if (/(^|_)(agent|skill|hook|mcp|permission|pack)(_|$)/.test(op)) return 'toggle';
  if (/(^|_)kg(_|$)|codegraph|code_graph/.test(op)) return 'graph';
  if (op.startsWith('project_') || op.startsWith('orchestrator_root')) return 'project';
  if (/update_orchestrator|maintenance|convergence|settings_json|^env_|summary|coordination|embedding/.test(op)) {
    return 'system';
  }
  return 'other';
}

export interface FamilyCount extends AuditFamilyInfo {
  count: number;
}

/** Families that occur in `ops`, in AUDIT_FAMILIES order, with their counts. */
export function countByFamily(ops: readonly { operation: string }[]): FamilyCount[] {
  const counts = new Map<AuditFamily, number>();
  for (const e of ops) {
    const f = classifyOperation(e.operation);
    counts.set(f, (counts.get(f) ?? 0) + 1);
  }
  return AUDIT_FAMILIES.filter((f) => counts.has(f.id)).map((f) => ({ ...f, count: counts.get(f.id)! }));
}

/** The kind chip that stays active: `kind` while the results still hold
 *  that kind, else null ("All"). A new time range or search can drop every
 *  event of the chosen kind; the chip must not stay on with an empty list
 *  and no chip highlighted (review M5). */
export function keptFamily(kind: AuditFamily | null, counts: readonly FamilyCount[]): AuditFamily | null {
  return kind !== null && counts.some((c) => c.id === kind) ? kind : null;
}

/** Local calendar-day key `YYYY-MM-DD` for an epoch-ms timestamp. */
export function dayKey(ms: number): string {
  const d = new Date(ms);
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${d.getFullYear()}-${m}-${day}`;
}

export interface DayGroup<T> {
  key: string;
  /** Epoch ms of the first event of the group (for the heading). */
  firstMs: number;
  events: T[];
}

/**
 * Group events by local day, keeping the input order inside each group and
 * the order in which each day first appears (the server returns newest
 * first, so the timeline reads newest day first).
 */
export function groupByDay<T extends { created_at: number }>(events: readonly T[]): DayGroup<T>[] {
  const groups: DayGroup<T>[] = [];
  const index = new Map<string, DayGroup<T>>();
  for (const e of events) {
    const key = dayKey(e.created_at);
    let g = index.get(key);
    if (!g) {
      g = { key, firstMs: e.created_at, events: [] };
      index.set(key, g);
      groups.push(g);
    }
    g.events.push(e);
  }
  return groups;
}
