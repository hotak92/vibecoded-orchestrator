// Plain-English explanations for jargon scattered across the launcher
// (KG dashboard, Code Graph, project permissions, MCP page, etc.).
//
// Used by:
//   - <Term>            — inline tooltip wrapper (`short` only)
//   - /glossary route   — the glossary wiki: categories, search, A-Z index,
//                         one article per term (approved GUI mockup,
//                         2026-12-04)
//
// Add new entries when you find a new piece of jargon a non-tech user
// would not understand. Keep entries short and use plain English. `body`
// is written only from facts the codebase or the project docs state; an
// entry without one shows "To be expanded" on its article.

export interface GlossaryLink {
  label: string;
  /** In-app route, e.g. '/kg'. */
  href: string;
}

export interface GlossaryEntry {
  /** Stable lookup key — kebab-case, lowercase. */
  key: string;
  /** Display label (the word as it appears in the UI). */
  label: string;
  /** One-sentence ELI5. */
  short: string;
  /** Optional longer article text for the glossary page. */
  body?: string;
  /** Wiki category the term is filed under. */
  category?: string;
  /** Keys of related glossary entries. */
  related?: string[];
  /** App pages where the term appears. */
  usedIn?: GlossaryLink[];
  /** Optional "learn more" link. */
  learnMore?: { label: string; href: string };
}

/** Category shown for an entry without one. */
export const UNCATEGORISED = 'Other';

/** Category order in the glossary menu (unknown categories follow, A-Z). */
export const GLOSSARY_CATEGORIES = [
  'Memory and search',
  'Code Graph entities',
  'Tools and hosts',
  'Permissions',
  'Plans',
];

const PAGE = {
  kg: { label: 'Knowledge Graph', href: '/kg' },
  codegraph: { label: 'Code Graph', href: '/codegraph' },
  preferences: { label: 'Preferences', href: '/preferences' },
  mcp: { label: 'Custom MCP servers', href: '/mcp' },
  projects: { label: 'Projects', href: '/projects' },
  store: { label: 'Store', href: '/store' },
  home: { label: 'Home', href: '/' },
} satisfies Record<string, GlossaryLink>;

const entries: GlossaryEntry[] = [
  {
    key: 'kg',
    label: 'Knowledge Graph',
    category: 'Memory and search',
    short:
      "A searchable memory of notes, decisions, and patterns the project has accumulated.",
    body:
      "The Knowledge Graph is where Claude stores reusable knowledge across sessions: design decisions, recurring bug fixes, conventions, references. It's a folder of Markdown files plus a vector index so search can find things by meaning, not just keywords.",
    related: ['embedding', 'access-mode', 'code-graph'],
    usedIn: [PAGE.kg, PAGE.preferences],
  },
  {
    key: 'code-graph',
    label: 'Code Graph',
    category: 'Memory and search',
    short:
      "A searchable index of your code's structure — modules, classes, functions, and how they call each other.",
    body:
      "The Code Graph is built by parsing your source tree. It lets you ask 'what calls this function?' or 'find all auth middleware' and get answers without reading file by file.",
    related: ['code-module', 'code-class', 'code-function', 'code-api', 'code-interaction', 'access-mode'],
    usedIn: [PAGE.codegraph, PAGE.projects],
  },
  {
    key: 'code-function',
    label: 'CodeFunction',
    category: 'Code Graph entities',
    short:
      "A function in your code, indexed by the Code Graph so you can search and inspect it.",
    body:
      "CodeFunction is one of five entity types the Code Graph stores (the others: CodeModule, CodeClass, CodeAPI, CodeInteraction). Each entry has a name, signature, body, and lists of calls/types/imports.",
    related: ['code-graph', 'code-class', 'code-module'],
    usedIn: [PAGE.codegraph],
  },
  {
    key: 'code-class',
    label: 'CodeClass',
    category: 'Code Graph entities',
    short:
      "A class in your code, with its methods, parent classes, and fields recorded.",
    body:
      "Each CodeClass entry records the class name and full name, its body, its methods, the classes it extends, the types of its fields and the classes it is composed of. The Code Graph analyzer writes these entries from your source; nobody writes them by hand.",
    related: ['code-graph', 'code-function', 'code-module'],
    usedIn: [PAGE.codegraph],
  },
  {
    key: 'code-module',
    label: 'CodeModule',
    category: 'Code Graph entities',
    short:
      "A source file in your project, with its imports and a summary recorded.",
    body:
      "Each CodeModule entry is one source file: its path, its language, a short summary of the module, its imports and two size measures (lines of code and complexity).",
    related: ['code-graph', 'code-class', 'code-function'],
    usedIn: [PAGE.codegraph],
  },
  {
    key: 'code-api',
    label: 'CodeAPI',
    category: 'Code Graph entities',
    short:
      "An HTTP/RPC endpoint exposed by your code — its path, method, and handler function.",
    body:
      "Each CodeAPI entry records the endpoint, its method, a short description of what it does and the handler function that serves it.",
    related: ['code-graph', 'code-interaction'],
    usedIn: [PAGE.codegraph],
  },
  {
    key: 'code-interaction',
    label: 'CodeInteraction',
    category: 'Code Graph entities',
    short:
      "A cross-service call your code makes — for example, an HTTP request to another service or a queue publish.",
    body:
      "Each CodeInteraction entry records the kind of interaction, the protocol, the endpoint it reaches, its direction and a confidence score, because these calls are detected in the code rather than declared. Claude can list the interactions of one file with the query_code_structure tool.",
    related: ['code-graph', 'code-api'],
    usedIn: [PAGE.codegraph],
  },
  {
    key: 'mcp-server',
    label: 'MCP server',
    category: 'Tools and hosts',
    short:
      "A small program that gives Claude additional capabilities — like searching the web or reading databases.",
    body:
      "MCP (Model Context Protocol) is an open standard for plugging tools into Claude. An MCP server runs on your machine and exposes a set of tools or resources Claude can call.",
    related: ['orchestrator', 'host-base'],
    usedIn: [PAGE.mcp, PAGE.preferences, PAGE.projects],
    learnMore: {
      label: 'modelcontextprotocol.io',
      href: 'https://modelcontextprotocol.io',
    },
  },
  {
    key: 'host-base',
    label: 'Standard host (base)',
    category: 'Tools and hosts',
    short:
      "The standard Orchestrator install: Knowledge Graph, Code Graph, and 16 hooks. Pick this if unsure.",
    related: ['host-mao', 'orchestrator'],
    usedIn: [PAGE.projects],
  },
  {
    key: 'host-mao',
    label: 'MAO host',
    category: 'Tools and hosts',
    short:
      "Multi-Agent Orchestrator — adds 10 specialist agents and a Maestro coordinator on top of Standard. Beta.",
    related: ['host-base', 'tier-pro'],
    usedIn: [PAGE.projects, PAGE.store],
  },
  {
    key: 'embedding',
    label: 'Embedding',
    category: 'Memory and search',
    short:
      "A list of numbers that captures the meaning of a piece of text or code, so a search can find it by similarity.",
    body:
      "Embeddings are how the KG and Code Graph search by meaning. The model 'qwen3-embedding:0.6b' converts text to a 1024-dim vector; closer vectors mean closer meaning.",
    related: ['embedding-mode', 'kg', 'code-graph'],
    usedIn: [PAGE.preferences],
  },
  {
    key: 'embedding-mode',
    label: 'Embedding mode',
    category: 'Memory and search',
    short:
      "Which embedding backend the Knowledge Graph uses — local Ollama (free) or a cloud provider.",
    body:
      "It is chosen once for the whole machine, in Preferences → Memory and search → Embedding profile (global), listed once “Advanced settings” is on in the top bar: the same choice applies to every project and to the shared Knowledge Graph. There is no per-project setting.",
    related: ['embedding', 'kg'],
    usedIn: [PAGE.preferences],
  },
  {
    key: 'permission-write-scope',
    label: 'Permission write scope',
    category: 'Permissions',
    short:
      "Where a permission rule applies — to this project, to all your projects, or only at runtime.",
    body:
      "Write scope decides where the permission setting is saved. 'Project' means it lives in the project's settings file; 'user' means it applies to every project; 'session' means it lasts only until you restart.",
    related: ['access-mode'],
    usedIn: [PAGE.projects],
  },
  {
    key: 'access-mode',
    label: 'Access mode',
    category: 'Permissions',
    short:
      "Who can see a KG or Code Graph entry — only this project, a chosen list of projects, or everyone (shared).",
    body:
      "The Knowledge Graph and the Code Graph share differently on purpose. Notes in the shared Knowledge Graph are read by every project on this machine by default. A project's Code Graph stays visible to that project only until you grant another project read access (Code Graph → Assign access…), so one client's source code never shows up in another client's searches.",
    related: ['kg', 'code-graph', 'permission-write-scope'],
    usedIn: [PAGE.kg, PAGE.codegraph],
  },
  {
    key: 'tier-free',
    label: 'Free tier',
    category: 'Plans',
    short:
      "The Orchestrator with all open-source features: KG, Code Graph, hooks. No license needed.",
    related: ['tier-pro'],
    usedIn: [PAGE.store],
  },
  {
    key: 'tier-pro',
    label: 'Pro tier',
    category: 'Plans',
    short:
      "Adds RL-scored retrieval (search results re-ranked by what's worked before), curated agent packs, and auto-updates.",
    related: ['tier-free', 'host-mao'],
    usedIn: [PAGE.store],
  },
  {
    key: 'orchestrator',
    label: 'Orchestrator',
    category: 'Tools and hosts',
    short:
      "The infrastructure layer this launcher installs into a project — KG, Code Graph, hooks, MCP servers.",
    body:
      "It adds a persistent memory (the Knowledge Graph), search over your code by meaning (the Code Graph) and a set of hooks that run automatically. You keep using Claude Code the way you already do; the orchestrator works in the background through those hooks and its MCP servers, with the search database and the embedding models running locally on this machine.",
    related: ['kg', 'code-graph', 'mcp-server', 'host-base'],
    usedIn: [PAGE.home, PAGE.preferences],
  },
];

const byKey = new Map<string, GlossaryEntry>();
for (const e of entries) byKey.set(e.key, e);

export function getEntry(key: string): GlossaryEntry | undefined {
  return byKey.get(key);
}

export function allEntries(): GlossaryEntry[] {
  return [...entries].sort((a, b) =>
    a.label.localeCompare(b.label, undefined, { sensitivity: 'base' }),
  );
}

// ── Wiki helpers (pure; tested in glossary.test.ts) ─────────────────────

export function categoryOf(e: GlossaryEntry): string {
  return e.category ?? UNCATEGORISED;
}

/** First letter used by the A-Z index (A-Z, or '#' for anything else). */
export function initialOf(e: GlossaryEntry): string {
  const c = e.label.trim().charAt(0).toUpperCase();
  return c >= 'A' && c <= 'Z' ? c : '#';
}

/** Letters that have at least one entry. */
export function lettersInUse(list: readonly GlossaryEntry[]): Set<string> {
  return new Set(list.map(initialOf));
}

/** Entries grouped by category in GLOSSARY_CATEGORIES order (others after,
 *  A-Z), entries A-Z inside each group; `letter` keeps only entries whose
 *  label starts with it (null = all). Empty groups are dropped. */
export function groupGlossary(
  list: readonly GlossaryEntry[],
  letter: string | null = null,
): { category: string; entries: GlossaryEntry[] }[] {
  const by = new Map<string, GlossaryEntry[]>();
  for (const e of list) {
    if (letter && initialOf(e) !== letter) continue;
    const c = categoryOf(e);
    if (!by.has(c)) by.set(c, []);
    by.get(c)!.push(e);
  }
  const known = GLOSSARY_CATEGORIES.filter((c) => by.has(c));
  const extra = [...by.keys()].filter((c) => !GLOSSARY_CATEGORIES.includes(c)).sort();
  return [...known, ...extra].map((category) => ({
    category,
    entries: by.get(category)!.sort((a, b) => a.label.localeCompare(b.label, undefined, { sensitivity: 'base' })),
  }));
}

/** Related entries that exist (unknown keys are skipped, never rendered as
 *  dead links). */
export function relatedEntries(e: GlossaryEntry): GlossaryEntry[] {
  return (e.related ?? []).map((k) => byKey.get(k)).filter((x): x is GlossaryEntry => x !== undefined && x.key !== e.key);
}
