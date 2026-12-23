// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The ONE read, and the one rule, behind "which MCP servers does Claude use
// in this project". McpServerList.svelte renders it on /mcp ("This project")
// and in the project page's MCP servers tab, so the two cannot disagree.
//
// Three inputs, joined by server id:
//   - `get_mcp_servers`: the servers of this computer, with the machine-wide
//     on/off flag;
//   - `list_project_mcp_servers`: the project's registry rows (what the
//     project's own files declare, plus the rows VCO seeds);
//   - `list_project_mcp_permissions`: on/off for THIS project, read from
//     `~/.claude.json` projects[<project>].disabledMcpServers, the list
//     Claude Code itself honours.

import { invoke } from '$lib/tauri';
import {
  isUserReEnabledAfterRetirement,
  retiredBadgeText,
  retiredRows,
} from '$lib/components/mcp-maintenance-logic';
import type { McpServer } from './mcp-view';

/** Mirrors `db::project_mcp_servers::ProjectMcpServer` (the fields used). */
export interface ProjectMcpRegistryRow {
  mcp_name: string;
  is_user_added: boolean;
  source_file: string | null;
  enabled: boolean;
  command: string | null;
  config: Record<string, unknown> | null;
}

/** Mirrors `project_state_cmd.rs::ProjectMcpPermission`. */
export interface ProjectMcpPermission {
  server_id: string;
  /** What Claude Code honours. */
  enabled: boolean;
  /** The launcher has its own "off" row for this server. */
  explicit: boolean;
}

/** `off-all`: off for the whole computer, so it cannot be changed here.
 *  `retired`: VCO stopped shipping it and switched the row off. */
export type ProjectMcpState = 'on' | 'off' | 'off-all' | 'retired';

export interface ProjectMcpRow {
  id: string;
  name: string;
  description: string;
  command: string | null;
  state: ProjectMcpState;
  origin: 'computer' | 'project' | 'vco';
  /** The project file that declares it, when `origin` is `project`. */
  declaredIn: string | null;
  /** Has a registry row for this project. */
  registered: boolean;
  /** The user added it to this project: it can be unregistered. */
  canUnregister: boolean;
  /** The retirement sentence, also kept after the user re-enabled it. */
  retiredNote: string | null;
  /** Claude Code's list and the launcher's own record say different things. */
  changedOutside: boolean;
}

/** The files a project declares servers in; the registry's `source_file`
 *  also names VCO's own seeding steps, which are not a declaration.
 *  Must match `project_state_populate.rs::populate_mcp_servers`. */
const PROJECT_FILES = ['.claude/settings.json', '.mcp.json'];

function stateOf(
  machine: McpServer | undefined,
  reg: ProjectMcpRegistryRow | undefined,
  declared: boolean,
  enabled: boolean,
): ProjectMcpState {
  // A project that declares the server itself does not depend on the
  // computer-wide registration.
  if (machine && !machine.enabled && !declared) return 'off-all';
  if (reg && !reg.enabled && retiredRows([reg]).length > 0) return 'retired';
  return enabled ? 'on' : 'off';
}

function retiredNoteOf(reg: ProjectMcpRegistryRow | undefined): string | null {
  if (!reg || retiredRows([reg]).length === 0) return null;
  const again = isUserReEnabledAfterRetirement(reg) ? ' (re-enabled by you)' : '';
  return retiredBadgeText(reg) + again;
}

/** One row per server, sorted by name so a toggle never moves a row. */
export function mergeProjectMcp(
  machine: readonly McpServer[],
  registry: readonly ProjectMcpRegistryRow[],
  permissions: readonly ProjectMcpPermission[],
): ProjectMcpRow[] {
  const machineById = new Map(machine.map((s) => [s.id, s]));
  const regById = new Map(registry.map((r) => [r.mcp_name, r]));
  const permById = new Map(permissions.map((p) => [p.server_id, p]));
  return projectMcpIds(machine, registry)
    .map((id): ProjectMcpRow => {
      const m = machineById.get(id);
      const reg = regById.get(id);
      const perm = permById.get(id);
      const enabled = perm?.enabled ?? true;
      const declared = !!reg?.source_file && PROJECT_FILES.includes(reg.source_file);
      return {
        id,
        name: m?.name || id,
        description: m?.description ?? '',
        command: reg?.command ?? null,
        state: stateOf(m, reg, declared, enabled),
        origin: declared ? 'project' : m ? 'computer' : 'vco',
        declaredIn: declared ? (reg?.source_file ?? null) : null,
        registered: !!reg,
        canUnregister: !!reg?.is_user_added,
        retiredNote: retiredNoteOf(reg),
        // `explicit` is only ever an "off" record, so it must be the
        // opposite of `enabled`.
        changedOutside: !!perm && perm.explicit === perm.enabled,
      };
    })
    .sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base' }));
}

/** Every server id to ask about: the computer's, then the project's own. */
export function projectMcpIds(
  machine: readonly Pick<McpServer, 'id'>[],
  registry: readonly Pick<ProjectMcpRegistryRow, 'mcp_name'>[],
): string[] {
  return [...new Set([...machine.map((s) => s.id), ...registry.map((r) => r.mcp_name)])];
}

function readPermissions(projectId: string, serverIds: string[]): Promise<ProjectMcpPermission[]> {
  return invoke<ProjectMcpPermission[]>('list_project_mcp_permissions', { projectId, serverIds });
}

export async function loadProjectMcp(projectId: string): Promise<ProjectMcpRow[]> {
  const [machine, registry] = await Promise.all([
    invoke<McpServer[]>('get_mcp_servers'),
    invoke<ProjectMcpRegistryRow[]>('list_project_mcp_servers', { projectId }),
  ]);
  const ids = projectMcpIds(machine, registry);
  const permissions = ids.length ? await readPermissions(projectId, ids) : [];
  return mergeProjectMcp(machine, registry, permissions);
}

/** Turn a server on or off for one project. Both commands reach the same
 *  writer of `disabledMcpServers`; the registry one refuses a server the
 *  project has no row for. */
export async function setProjectMcp(
  projectId: string,
  row: Pick<ProjectMcpRow, 'id' | 'registered'>,
  enabled: boolean,
): Promise<void> {
  if (row.registered) {
    await invoke('set_project_mcp_server_enabled', { projectId, mcpName: row.id, enabled });
  } else {
    await invoke('set_project_mcp_permission', { projectId, serverId: row.id, enabled });
  }
}

/** For "All projects": which projects turned each server off. `unread` names
 *  the projects whose answer is unknown; they are never counted as "on". */
export interface OffInProjects {
  byServer: Record<string, string[]>;
  unread: string[];
}

export async function loadOffInProjects(
  projects: readonly { id: string; name: string }[],
  serverIds: string[],
): Promise<OffInProjects> {
  const out: OffInProjects = { byServer: {}, unread: [] };
  if (serverIds.length === 0) return out;
  const reads = await Promise.allSettled(projects.map((p) => readPermissions(p.id, serverIds)));
  reads.forEach((read, i) => {
    if (read.status === 'rejected') {
      out.unread.push(projects[i].name);
      return;
    }
    for (const p of read.value) {
      if (!p.enabled) (out.byServer[p.server_id] ??= []).push(projects[i].name);
    }
  });
  return out;
}

/** The project-wide on/off records of the MCP list. The Permissions tab
 *  leaves them out: editing one there would skip `~/.claude.json`.
 *  The subject must match `project_state_cmd.rs::MCP_PERMISSION_SUBJECT`. */
export function isProjectMcpToggle(p: { subject: string; kind: string }): boolean {
  return p.kind === 'mcp_server' && p.subject === '@project';
}
