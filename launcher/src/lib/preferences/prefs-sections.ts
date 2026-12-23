// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The Preferences page's left menu (pattern A of the approved GUI mockup,
// 2026-12-04): which sections exist, how they are grouped, and which ones
// are listed with the top bar's "Advanced settings" switch off. The page
// renders each id through `SectionLayout`'s `section` snippet; this file is
// the one list of ids, so a link (`/preferences?section=<id>`) and the old
// sub-page redirects name the same thing the menu shows.

import type { SectionGroup } from '$lib/layout/section-nav';
import type { PrefsHelpTopic } from './PrefsHelp.svelte';

export interface PrefsSectionGroup extends SectionGroup {
  /** In-app "Learn more" about the whole group, shown under each of its sections. */
  help?: PrefsHelpTopic;
}

/** Every group, basic ones first. Advanced groups (purple) are listed only
 *  while Advanced settings is on: see `prefsSectionGroups`. */
const GROUPS: readonly PrefsSectionGroup[] = [
  {
    label: 'General',
    items: [
      // One Updates entry (owner ruling 2026-12-04): the former short row and
      // the former /preferences/updates page were two entries for one thing.
      { id: 'update-options', label: 'Updates', keywords: ['version', 'check now', 'update now', 'automatic checks', 'protected paths', 'pending actions', 'deferral', 'detached head', 'retry module installs'] },
      { id: 'startup', label: 'Start with your computer', keywords: ['login', 'boot', 'autostart', 'hub', 'container engine'] },
      { id: 'window', label: 'Closing the window', keywords: ['tray', 'minimize', 'close button'] },
      { id: 'profile', label: 'Your name', keywords: ['profile', 'display name', 'email'] },
    ],
  },
  {
    label: 'Accounts and keys',
    items: [
      { id: 'github-token', label: 'GitHub access token', keywords: ['pat', 'GITHUB_TOKEN'] },
      { id: 'openai', label: 'OpenAI API key', keywords: ['embeddings consent', 'summaries'] },
      { id: 'secrets', label: 'Secrets', keywords: ['keychain', 'import'] },
    ],
  },
  {
    // Owner decision 2026-12-06: the telemetry consent and the installed
    // binary version used to be reachable only with Advanced settings on (in
    // "Local data collection" and "This computer → About"). They are basic
    // user-facing facts, so this group is NOT advanced and the section is
    // always listed.
    label: 'Privacy',
    items: [
      { id: 'privacy', label: 'Privacy & telemetry', keywords: ['telemetry', 'consent', 'upload', 'version', 'installed'] },
    ],
  },
  {
    label: 'Other AI providers',
    help: 'providers',
    items: [{ id: 'providers', label: 'Model providers', keywords: ['gateway', 'glm', 'qwen', 'zai'] }],
  },
  {
    label: 'Memory and search',
    advanced: true,
    help: 'memory',
    items: [
      { id: 'embedding-profile', label: 'Embedding profile (global)', keywords: ['qwen3', 'arctic', 'ACTIVE_EMBEDDING'] },
      { id: 'default-embeddings', label: 'Default embedding models', keywords: ['new projects', 'text', 'code'] },
      { id: 'retrieval', label: 'Retrieval tuning', keywords: ['score thresholds', 'tiers', 'codegraph floor'] },
      { id: 'kg-summaries', label: 'KG Summaries', keywords: ['claude cli', 'ollama', 'kimi', 'zai', 'qwen', 'local summary model'] },
      { id: 'kg-reviewer', label: 'KG commit reviewer', keywords: ['post-commit review', 'model'] },
      { id: 'code-embeddings', label: 'Code Graph Embeddings', keywords: ['codesage', 'jina', 'openai', 'fill progress'] },
      { id: 'codegraph-collections', label: 'Code Graph collections', keywords: ['legacy', 're-check', 'wizard'] },
      { id: 'local-data', label: 'Local data collection', keywords: ['rl', 'telemetry', 'upload consent', 'clear cache'] },
      { id: 'dual-flags', label: 'Embedding and logging defaults', keywords: ['dual write', 'host-wide', 'rl logging'] },
    ],
  },
  {
    label: 'AI usage',
    advanced: true,
    help: 'ai',
    items: [
      { id: 'api-key-fallback', label: 'Claude API key for background jobs', keywords: ['ANTHROPIC_API_KEY_GATEWAY', 'subscription out', 'retry'] },
      { id: 'chat-model-context', label: 'Chat-model context windows', keywords: ['1m', 'compact', 'gateway'] },
      { id: 'claude-accounts', label: 'Claude accounts', keywords: ['login', 'organisation', 'gateway'] },
      { id: 'ollama-unloading', label: 'Local model unloading', keywords: ['keep alive', 'idle', 'memory'] },
      { id: 'subscription-usage', label: 'Subscription usage', keywords: ['quota', 'who answered'] },
      { id: 'artifact-tool', label: 'Artifact tool', keywords: ['settings.json'] },
    ],
  },
  {
    label: 'This computer',
    advanced: true,
    help: 'computer',
    items: [
      { id: 'hardware', label: 'Hardware', keywords: ['gpu', 'vram', 'cpu', 're-detect'] },
      { id: 'storage', label: 'Storage', keywords: ['state directory', 'VCT_STATE_DIR'] },
      { id: 'container-storage', label: 'Container data location', keywords: ['volumes', 'bind path', 'weaviate', 'ollama', 'migration'] },
      { id: 'weaviate-untracked', label: 'Untracked Weaviate collections', keywords: ['leftovers', 'dead projects', 'prefix', 'delete'] },
      { id: 'volumes', label: 'Volume location', keywords: ['migrate', 'bind mount'] },
      { id: 'shared-services', label: 'Shared services', keywords: ['weaviate', 'ollama', 'code-embed', 'ports'] },
      { id: 'services', label: 'Services', keywords: ['watcher', 'owed work', 'queue'] },
      { id: 'module-updates', label: 'Module updates', keywords: ['auto check'] },
      { id: 'module-defaults', label: 'Module defaults', keywords: ['rl reranker', 'module settings', 'host-wide'] },
      { id: 'project-env', label: 'Project environment', keywords: ['re-render', '.claude/env', 'repair'] },
      { id: 'log-level', label: 'Diagnostic log level', keywords: ['logging', 'debug'] },
      { id: 'onboarding', label: 'Onboarding', keywords: ['wizard', 're-run'] },
      { id: 'about', label: 'About', keywords: ['version'] },
    ],
  },
];

/** Sections and their group headings for the left menu: the basic groups
 *  always, the advanced (purple) ones only when `advanced` is on. Advanced
 *  groups mark each of their entries `advanced` too, so the entries are
 *  purple as well. */
export function prefsSectionGroups(advanced: boolean): PrefsSectionGroup[] {
  return GROUPS.filter((g) => advanced || !g.advanced).map((g) => ({
    ...g,
    items: g.items.map((it) => (g.advanced ? { ...it, advanced: true } : { ...it })),
  }));
}

/** The label of an Advanced-only section, or null when `id` is a basic
 *  section or no section at all. A link to such a section while Advanced
 *  settings is off shows a notice naming it, instead of silently showing
 *  the first section. */
export function advancedOnlySectionLabel(id: string): string | null {
  for (const g of GROUPS) {
    if (!g.advanced) continue;
    const it = g.items.find((i) => i.id === id);
    if (it) return it.label;
  }
  return null;
}

/** The group "Learn more" shown under section `id`, if its group has one. */
export function prefsHelpFor(id: string): PrefsHelpTopic | null {
  return GROUPS.find((g) => g.items.some((it) => it.id === id))?.help ?? null;
}

/** Where each former Preferences sub-page now lives
 *  (`/preferences/<route>` → `/preferences?section=<id>`). */
export const PREFS_SUBPAGE_SECTIONS = {
  'chat-model-context': 'chat-model-context',
  accounts: 'claude-accounts',
  modules: 'module-defaults',
  retrieval: 'retrieval',
  storage: 'container-storage',
  updates: 'update-options',
  'weaviate-untracked': 'weaviate-untracked',
} as const;

export type PrefsSubpage = keyof typeof PREFS_SUBPAGE_SECTIONS;

/** The query string (no leading `?`) that opens Preferences on section
 *  `id`; other parameters of `search` (e.g. a redirected sub-page's own) are
 *  kept. Callers write the route literally — `goto(\`/preferences?${…}\`)` —
 *  so the route census (event-census.test.ts) can resolve it. */
export function prefsSectionQuery(id: string, search = ''): string {
  const params = new URLSearchParams(search);
  params.set('section', id);
  return params.toString();
}
