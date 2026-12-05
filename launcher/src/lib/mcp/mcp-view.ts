// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Pure rules behind the Custom MCP servers page (server rows + detail
// drawer). Tested in `mcp-view.test.ts`; the page only renders.

/** McpServerConfig — see launcher/src-tauri/src/types.rs */
export interface McpServer {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  command: string;
  args: string[];
  env: Record<string, string>;
  min_tier: string;
  port: number | null;
  configurable: boolean;
}

/** Args textarea → list: one argument per line, blank lines dropped. */
export function parseArgsText(text: string): string[] {
  return text.split('\n').map((s) => s.trim()).filter(Boolean);
}

/** Env textarea → map: `KEY=VALUE` per line; lines without `=` or with an
 *  empty KEY are skipped; the value keeps any further `=`. */
export function parseEnvText(text: string): Record<string, string> {
  const env: Record<string, string> = {};
  for (const line of text.split('\n').map((s) => s.trim()).filter(Boolean)) {
    const eq = line.indexOf('=');
    if (eq < 0) continue;
    const key = line.slice(0, eq).trim();
    if (!key) continue;
    env[key] = line.slice(eq + 1).trim();
  }
  return env;
}

/** Env variable NAMES only, sorted. Values may be credentials, so the page
 *  never renders them. */
export function envKeys(s: Pick<McpServer, 'env'>): string[] {
  return Object.keys(s.env ?? {}).sort();
}

/** Full command line for display. */
export function commandLine(s: Pick<McpServer, 'command' | 'args'>): string {
  return [s.command, ...(s.args ?? [])].join(' ').trim();
}

export type McpFilter = 'all' | 'enabled' | 'disabled' | 'custom' | 'system';

/** Servers matching the text (name, id, description, command) and filter,
 *  enabled first, then by name. */
export function filterMcpServers(list: readonly McpServer[], text: string, filter: McpFilter): McpServer[] {
  const q = text.trim().toLowerCase();
  return list
    .filter((s) => {
      if (filter === 'enabled' && !s.enabled) return false;
      if (filter === 'disabled' && s.enabled) return false;
      if (filter === 'custom' && !s.configurable) return false;
      if (filter === 'system' && s.configurable) return false;
      if (!q) return true;
      return [s.name, s.id, s.description, s.command].join(' ').toLowerCase().includes(q);
    })
    .sort((a, b) => Number(b.enabled) - Number(a.enabled) || a.name.localeCompare(b.name, undefined, { sensitivity: 'base' }));
}
