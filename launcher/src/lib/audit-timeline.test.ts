// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import {
  AUDIT_FAMILIES,
  classifyOperation,
  countByFamily,
  keptFamily,
  dayKey,
  familyInfo,
  groupByDay,
} from './audit-timeline';

describe('classifyOperation', () => {
  it.each([
    ['project_create', 'project'],
    ['project_rename', 'project'],
    ['project_delete', 'project'],
    ['orchestrator_root_register', 'project'],
    ['secret_set', 'secret'],
    ['project_secret_ref_set', 'secret'],
    ['openai_api_key_register', 'secret'],
    ['pull_token_failed', 'secret'],
    ['module_install_done', 'module'],
    ['module_uninstall', 'module'],
    ['license_activate', 'license'],
    ['set_module_license_key', 'license'],
    ['kg_set_collection_access_mode', 'access'],
    ['kg_collection_access_mode_set', 'access'],
    ['codegraph_grant_access', 'access'],
    ['kg_promote_to_shared', 'access'],
    ['project_shared_kg_write_disabled', 'access'],
    ['hook_disable', 'toggle'],
    ['project_agent_set_enabled', 'toggle'],
    ['project_skill_register', 'toggle'],
    ['project_mcp_server_unregister', 'toggle'],
    ['project_permission_add', 'toggle'],
    ['project_kg_binding_set', 'graph'],
    ['code_graph_rebuild', 'graph'],
    ['codegraph_orphan_cleanup', 'graph'],
    ['telemetry_set_consent', 'telemetry'],
    ['telemetry_clear_queue', 'telemetry'],
    ['update_orchestrator_start', 'system'],
    ['maintenance_run_schema_migrations', 'system'],
    ['coordination_apply_schema', 'system'],
    ['cli.kg.search', 'cli'],
    ['cli_project_create', 'cli'],
    ['something_brand_new', 'other'],
    ['', 'other'],
  ])('%s -> %s', (op, fam) => {
    expect(classifyOperation(op)).toBe(fam);
  });

  it('every family has a label, icon and colour', () => {
    for (const f of AUDIT_FAMILIES) {
      expect(familyInfo(f.id)).toBe(f);
      expect(f.label && f.icon && f.color).toBeTruthy();
    }
  });
});

describe('countByFamily', () => {
  it('counts only present families, in legend order', () => {
    const out = countByFamily([
      { operation: 'secret_set' },
      { operation: 'project_create' },
      { operation: 'secret_unset' },
      { operation: 'weird_op' },
    ]);
    expect(out.map((f) => [f.id, f.count])).toEqual([
      ['project', 1],
      ['secret', 2],
      ['other', 1],
    ]);
  });

  it('is empty for no events', () => {
    expect(countByFamily([])).toEqual([]);
  });
});

describe('groupByDay', () => {
  const at = (y: number, mo: number, d: number, h: number) => new Date(y, mo - 1, d, h, 0).getTime();

  it('groups by local day, keeping input order', () => {
    const evs = [
      { id: 1, created_at: at(2026, 12, 4, 11) },
      { id: 2, created_at: at(2026, 12, 4, 9) },
      { id: 3, created_at: at(2026, 12, 3, 23) },
      { id: 4, created_at: at(2026, 12, 2, 0) },
    ];
    const g = groupByDay(evs);
    expect(g.map((x) => x.key)).toEqual(['2026-12-04', '2026-12-03', '2026-12-02']);
    expect(g[0].events.map((e) => e.id)).toEqual([1, 2]);
    expect(g[0].firstMs).toBe(evs[0].created_at);
  });

  it('merges a day that reappears later into its first group', () => {
    const evs = [
      { id: 1, created_at: at(2026, 1, 5, 10) },
      { id: 2, created_at: at(2026, 1, 4, 10) },
      { id: 3, created_at: at(2026, 1, 5, 8) },
    ];
    const g = groupByDay(evs);
    expect(g).toHaveLength(2);
    expect(g[0].events.map((e) => e.id)).toEqual([1, 3]);
  });

  it('returns no groups for no events', () => {
    expect(groupByDay([])).toEqual([]);
  });

  it('dayKey pads month and day', () => {
    expect(dayKey(at(2026, 3, 7, 12))).toBe('2026-03-07');
  });
});

describe('keptFamily (M5)', () => {
  const counts = countByFamily([{ operation: 'secret_set' }]);
  it('keeps a kind the results still hold', () => {
    expect(keptFamily(counts[0].id, counts)).toBe(counts[0].id);
  });
  it('drops a kind that is gone, and keeps All', () => {
    expect(keptFamily(counts[0].id, [])).toBeNull();
    expect(keptFamily(null, counts)).toBeNull();
  });
});
