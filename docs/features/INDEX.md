# vibecoded-orchestrator — Extended Features Index

## What is this?

`vibecoded-orchestrator` is an AGPL-3.0 release that bundles three subsystems into one repository:

**VCT Launcher** — cross-platform desktop app (Tauri 2 + SvelteKit) for project management, module installs, secrets, the knowledge graph viewer, and Claude Code configuration. Writes per-project env files that the rest of the system reads at startup.

**VibeCoded Orchestrator (VCO)** — a workflow engine for Claude Code. Two MCP servers register in `~/.claude.json` on install: `weaviate-kg` (semantic + graph search) and `playwright` (browser automation, invoked via `npx -y @playwright/mcp@<pin> --browser chromium`, pinned in `vco_lib/bundled_mcp_versions.toml`), both enabled per project by default. (v0.2.101 removed the `search` paper MCP; v0.2.102 removed the `mermaid`/`excalidraw` diagram wrapper MCPs entirely — a leftover entry from an older install is scrubbed automatically by the ordinary install/update.) A per-project toggle in the launcher's Permissions tab writes `~/.claude.json` `projects[<project>].disabledMcpServers` — the channel Claude Code honours for user-scope servers. Backed by a Weaviate knowledge graph, an AST-extracted code graph, 11 free agents, 7 skills, and 52 hooks. Gives Claude Code persistent memory, free local inference, and a place to put automation that would otherwise live in shell aliases.

**vct-secrets** — zero-dependency Bash CLI (`tools/vct-secrets/vct`) for keeping API keys and tokens out of `.env` files, git history, and shell history. Handles per-project scoping, `exec`-time injection, and an append-only audit log.

The three are designed to compose — Launcher writes, Orchestrator reads, vct-secrets wraps child processes — but each is independently usable.

**Public release**: repo `hotak92/vibecoded-orchestrator`.

For the install architecture (entry-point shims, `--bootstrap` mode, the
ONE bundle engine, manifest-driven updates), see
[INSTALL_ARCHITECTURE_v2.md](../INSTALL_ARCHITECTURE_v2.md) and
[INSTALL_PARITY.md](../INSTALL_PARITY.md).

---

## Navigation

| Page | Description |
|---|---|
| [01-launcher.md](01-launcher.md) | Tauri 2 + SvelteKit desktop app: projects, modules, secrets, licensing, full Tauri command enumeration (~110), hub API routes, audit, CLI |
| [02-mcps-and-agents.md](02-mcps-and-agents.md) | Two MCP servers in `~/.claude.json` (`weaviate-kg` + `playwright` via npx, both enabled per project), per-project opt-out channel, code-embed service, KG/code-graph scripts |
| [03-agents-skills-hooks.md](03-agents-skills-hooks.md) | 11 free agents, 7 skills, 52 hooks, composition patterns |
| [04-knowledge-and-code-graph.md](04-knowledge-and-code-graph.md) | KG node format, Weaviate collections, code graph analysis, embeddings, maintenance scripts |
| [05-install-and-secrets.md](05-install-and-secrets.md) | Installers, container lifecycle, vct-secrets CLI, secrets architecture, infrastructure compose |
| [06-license-and-commercial.md](06-license-and-commercial.md) | Tier model, license validator, Vault-token + LS-variant admin paths, Lemon Squeezy integration, telemetry, AGPL compliance, CLA |
| [07-architecture.md](07-architecture.md) | Cross-cutting architecture, surface compatibility, security model, CI/CD, release process |

**Total documented features**: ~580 entries across the seven pages.

For the install architecture design (why `--bootstrap` is additive and
read-only, why the shims stay multi-language) see
[INSTALL_ARCHITECTURE_v2.md](../INSTALL_ARCHITECTURE_v2.md).

For the stable external-API contract — the three `vco_lib` modules guaranteed
to external importers, the hub's `api_contract_version` discovery field
(`GET /api/v1/health`), and the `wait_guard` / `bash_security` CLI oracles —
see [EXTERNAL_API_CONTRACT.md](../EXTERNAL_API_CONTRACT.md).

---

## Quickstart

- **Install from GitHub**: See [BOOTSTRAP.md](../../BOOTSTRAP.md) — Path B (manual clone).
- **Install via VCT Launcher**: See [BOOTSTRAP.md](../../BOOTSTRAP.md) — Path A (Launcher handles everything).
- **Python installer flags**: `python install.py --help` — or see [05-install-and-secrets.md](05-install-and-secrets.md#install-flags).

---

## Out-of-scope (paid-only, separate repos)

These exist but are **not** in the OSS bundle:

| Component | Description | Where |
|---|---|---|

---

## Terminology Glossary

| Term | Meaning |
|---|---|
| **MCP** | Model Context Protocol — Anthropic's standard for giving Claude Code tools via a server process |
| **KG** | Knowledge Graph — the Obsidian-style `.md` node store in `knowledge/`, backed by Weaviate |
| **MAO** | Tier-name and DB host value (`projects.host = "mao"`) for the multi-agent stack tier; the actual multi-agent runtime is not in the OSS bundle. |
| **Weaviate** | Open-source vector database used for semantic search over KG nodes, docs, and code |
| **Local model server** | llama.cpp's `llama-server` (Ollama before v0.2.111); runs as the container `vco_local_models` on Linux and as a native process on Windows/macOS; powers free inference (`qwen3`) and text embeddings |
| **CodeSage** | CodeSage-Large-v2 — 1.3B-parameter code embedding model (GPU service, Apache 2.0) |
| **RAG** | Retrieval-Augmented Generation — feeding search results into an LLM context |
| **GraphRAG** | Graph-augmented RAG — follows typed WikiLinks between KG nodes to expand context |
| **RL reranking** | Reinforcement-learning-trained search result reranker (`claude_mcp_servers/rl_reranker`, free since v0.2.106) |
| **AGPL-3.0** | GNU Affero General Public License v3 — copyleft applies to network use |
| **LS** | Lemon Squeezy — payment processor used for license key issuance |
| **Hub API** | Local HTTP server (`port 7700`) bundled in the Launcher for CLI and inter-app IPC |
| **vct-secrets** | Zero-dependency Bash secret manager at `tools/vct-secrets/vct` |
| **Worktree isolation** | Agent flag that runs the agent in a throwaway git branch; changes only merge on review |
| **Blackboard** | Coordination pattern where agents volunteer for tasks from a shared state file |
| **Slug** | URL-safe project identifier auto-generated from project name, used in `/p/<slug>` routes |
| **Tier cache** | SQLite table in the Launcher that caches the validated license tier for 72-hour offline use |
| **Typed WikiLinks** | KG link syntax: `[[relationshipType::Target]]` (e.g. `[[uses::Weaviate]]`) |
| **RLS** | Row-Level Security — Supabase policy that prevents clients from self-granting paid tiers |
